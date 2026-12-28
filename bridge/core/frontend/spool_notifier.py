"""Push-spool notifier of the room frontends (Hande, Matrix) (#3138).

:class:`MatrixSpoolNotifier` drains the channel-neutral push spool into the
owner's room or the fleet alert relay; ``RoomFrontendBot.serve`` starts it, so
both the Hande and the Matrix bot run it. It moved here unchanged from
``core/matrix/bot.py`` together with the helpers it needs (#3138 PR 1); that
module re-exports every name defined here, so existing import paths keep
working. The logger has this module's name since #3138 PR 6.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any, Optional

from telegram_bot.core import owner_context
from telegram_bot.core.fleet_alert_relay import (
    FleetAlertRelay,
    RelayError,
    RelayRejected,
    build_payload,
    relay_from_settings,
)
from telegram_bot.core.push_notifier import (
    _DEDUP_WINDOW_SECONDS,
    _SENT_RETENTION_SECONDS,
    PushNotifier,
    fan_out_pending,
    mirror_dirs_from,
)

logger = logging.getLogger(__name__)

# #2242: matches the `push_fleet_relay_direct_events` config default.
DEFAULT_FLEET_RELAY_DIRECT_EVENTS = "SelfUpdate"


def spool_write_dir(settings: Any) -> Path:
    """The push spool this process's writers use (``CCC_PUSH_SPOOL`` or the default)."""

    return Path(
        getattr(settings, "push_spool_dir", None)
        or (Path.home() / ".claude" / "state" / "telegram-spool")
    )


def _record_room(data: dict) -> Optional[str]:
    """A spool record's optional ``room`` target (room-id shape only), else None."""
    room = data.get("room")
    if not isinstance(room, str):
        return None
    room = room.strip()
    if not room or len(room) > 255 or any(ch.isspace() for ch in room):
        return None
    return room


def _for_owner_room(data: dict) -> bool:
    """True for a record its writer addressed to this node's owner room (a question to the owner).

    The writer does not know the room's name, so it cannot use ``room``.
    """
    return data.get("ownerRoom") is True


def _record_expiry(data: dict) -> Optional[float]:
    """The record's ``expires`` (ISO 8601 with an offset) as epoch seconds, else None."""
    raw = data.get("expires")
    if not isinstance(raw, str):
        return None
    try:
        when = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return when.timestamp() if when.tzinfo is not None else None


def _notice_only_line(room: str, event: str, outcome: str) -> str:
    # The names come from a local record, not from this process: keep them short and inert.
    name = re.sub(r"[^A-Za-z0-9_-]", "?", event)[:64] or "?"
    what = f"`{room}` 방 알림({name})"
    if outcome == "posted":
        return f"✅ {what}을 올렸습니다."
    if outcome == "expired":
        return f"⌛ {what}은 시간이 지나 올리지 않았습니다."
    if outcome == "unknown":
        return f"❔ {what}이 올라갔는지 확인하지 못했습니다. 두 번 올라가지 않도록 다시 보내지 않습니다."
    return f"⚠️ {what}을 올리지 않았습니다. 이유: {outcome.partition(':')[2]}"


class MatrixSpoolNotifier:
    """Polls the channel-neutral push spool and delivers records to the owner room.

    Record handling mirrors core.push_notifier (Telegram) byte for byte — same
    spool dir default, sent/ archive, dedup window and rate limit, and the
    same record format via ``PushNotifier._format``. The enabling flag is
    per-service (``CCC_PUSH_ENABLED``): on a node running both frontends
    exactly one process may consume the spool, or every notice is delivered
    twice. Records have no Matrix room of their own, so they land in the
    owner's direct room, falling back to the family room. To reach Telegram
    as well, set ``CCC_PUSH_MIRROR_DIRS`` here and point the telegram unit's
    ``CCC_PUSH_CONSUME_SPOOL`` (not ``CCC_PUSH_SPOOL``, which its own writers
    keep using) at that mirror dir (see ``push_notifier.fan_out_pending``).
    """

    def __init__(self, settings: Any, transport: Any) -> None:
        # ``transport`` is a MatrixTransport; imported lazily in _build_transport
        # (bot/transport import cycle), so the annotation stays Any here. In
        # relay mode it may be ``None`` (#2207): relay delivery never touches
        # Matrix, so the notifier can run before the transport exists.
        self._transport = transport
        # Set by MatrixBot.serve() when this notifier was started ahead of the
        # transport; serve() then must not register it as a task-group leg too.
        self.running_early: bool = False
        self.enabled: bool = bool(getattr(settings, "push_enabled", False))
        write_dir = spool_write_dir(settings)
        consume = getattr(settings, "push_consume_spool_dir", None)
        self.spool_dir = Path(consume).expanduser() if consume else write_dir
        # Where this process's own writers (health alerts) queue records.
        self.write_spool_dir = write_dir
        self.interval: float = float(getattr(settings, "push_poll_interval", 3.0))
        self.max_per_minute: int = int(getattr(settings, "push_max_per_minute", 10))
        self.mirror_dirs: list[Path] = mirror_dirs_from(settings, self.spool_dir, write_dir)
        self._recent: dict[str, float] = {}
        self._sent_times: list[float] = []
        # Fleet alert relay (#2182). ``relay_mode`` is true whenever the URL is
        # set — even when building the client failed (missing/unsafe secret
        # file): the records are then *kept*, not posted into the agent room,
        # and the misconfiguration is logged each cycle until fixed.
        self.relay_mode: bool = bool((getattr(settings, "push_fleet_relay_url", None) or "").strip())
        self._relay: Optional[FleetAlertRelay] = None
        self._relay_error: Optional[str] = None
        self._relay_fail_streak: int = 0
        if self.relay_mode:
            try:
                self._relay = relay_from_settings(settings)
            except (OSError, ValueError) as e:
                self._relay_error = str(e)
        # #2227: events that stay in the owner room even in relay mode
        # (owner-personal notices such as important mail). Ignored outside
        # relay mode, where every record already goes to the owner room.
        # #2242: the fallback follows the config default (`SelfUpdate`); an
        # explicit empty value still means "everything to the relay".
        self.direct_events: frozenset[str] = frozenset(
            e.strip()
            for e in str(
                getattr(settings, "push_fleet_relay_direct_events", DEFAULT_FLEET_RELAY_DIRECT_EVENTS) or ""
            ).split(",")
            if e.strip()
        )
        # Owner-context gate (iphone-agent-cast context-server): None unless
        # CCC_OWNER_CONTEXT_FILE is set, so by default nothing below changes.
        self._owner_context: Optional[owner_context.OwnerContextGate] = owner_context.gate_from_env()

    def attach_transport(self, transport: Any) -> None:
        """Give an early-started relay notifier (#2207) the opened transport.

        Until this runs, direct-event records (#2227) wait in the spool while
        relay records keep flowing.
        """

        self._transport = transport

    def _is_direct(self, data: dict) -> bool:
        # A record that names a room is personal by construction (it was written
        # for that room), so in relay mode it never goes to the fleet room. The same
        # holds for a question to the owner: the fleet room closes an unanswered one.
        return self.relay_mode and (
            str(data.get("event") or "") in self.direct_events
            or _record_room(data) is not None
            or _for_owner_room(data)
        )

    def _held_for_owner(self, p: Path, data: dict) -> bool:
        """True when the owner-context gate (off unless CCC_OWNER_CONTEXT_FILE) keeps this record."""
        gate = self._owner_context
        return gate is not None and gate.should_hold(p, data)

    def _named_room(self, data: dict) -> Optional[str]:
        """The record's own ``room`` when this transport already serves it.

        A local writer (cron job, script) can target one of the bridge's
        configured rooms — e.g. a 「한데」 alert room next to the owner room —
        instead of the owner room. Only rooms in ``policy.rooms`` qualify; any
        other name falls back to the normal routing (owner room / relay), so a
        record can never open a new destination.
        """
        named = _record_room(data)
        if named is None or self._transport is None:
            return None
        try:
            rooms = self._transport.policy.rooms
        except Exception:
            return None
        if named in rooms:
            return named
        logger.warning("Matrix spool record names a room this bridge does not serve; using the default route")
        return None

    def pending_count(self, relay_only: bool = False) -> int:
        """Records still waiting in the consumed spool (0 when the dir is absent).

        ``relay_only`` skips direct-event records (#2227): they need the Matrix
        session, so the transport-failed exit drain must not wait on them.
        """
        try:
            files = [p for p in self.spool_dir.glob("*.json") if p.is_file()]
        except OSError:
            return 0
        if not (relay_only and self.relay_mode):
            return len(files)
        count = 0
        for p in files:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = None
            if not (isinstance(data, dict) and self._is_direct(data)):
                if self._owner_context is not None and self._owner_context.holding(p.name):
                    continue  # kept for the owner's context; it cannot leave on exit either
                count += 1
        return count

    def _owner_room(self) -> Optional[str]:
        if self._transport is None:
            return None
        rooms = self._transport.policy.rooms
        direct: list[str] = [r for r, mode in rooms.items() if mode == "direct"]
        if direct:
            return direct[0]
        family = [r for r, mode in rooms.items() if mode == "mention"]
        return family[0] if family else None

    async def run(self) -> None:
        if not self.enabled:
            logger.info("Matrix spool notifier disabled (push_enabled is false)")
            return
        if self.relay_mode:
            # Relay mode never uses this value; direct events (#2227) resolve
            # the owner room per record, once the transport is attached. Not
            # looked up here: the early task may start after attach, and a
            # failed lookup must not take the relay drain down with it.
            room: Optional[str] = ""
        else:
            room = self._owner_room()
        if room is None:
            logger.warning(
                "Matrix spool notifier enabled but no direct/family room is configured; not sending"
            )
            return
        sent_dir = self.spool_dir / "sent"
        try:
            self.spool_dir.mkdir(parents=True, exist_ok=True)
            sent_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            logger.warning("Matrix spool notifier cannot create spool dir %s: %s", self.spool_dir, e)
            return
        self._prune_sent(sent_dir)
        logger.info(
            "Matrix spool notifier active → %s, spool %s, fan-out %s, direct events %s",
            f"fleet relay {self._relay.url} as {self._relay.node}" if self._relay else
            ("fleet relay MISCONFIGURED (records kept)" if self.relay_mode else f"room {room}"),
            self.spool_dir,
            [str(d) for d in self.mirror_dirs] or "none",
            (sorted(self.direct_events) if self.relay_mode else None) or "none",
        )
        while True:
            try:
                await self._drain(room, sent_dir)
            except Exception:
                logger.warning("Matrix spool drain error (continuing)", exc_info=True)
            await asyncio.sleep(self.interval)

    async def _drain(self, room: str, sent_dir: Path) -> None:
        ready = fan_out_pending(self.spool_dir, self.mirror_dirs) if self.mirror_dirs else None
        # #2227: once a direct-event record defers (no session yet / transient
        # room failure), later direct records wait too — their order holds —
        # while relay records keep draining (#2207 outage alerts never queue
        # behind a personal notice).
        direct_deferred = False
        for p in sorted(self.spool_dir.glob("*.json")):
            if not p.is_file():
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._archive(p, sent_dir)  # malformed → don't retry forever
                continue
            if not isinstance(data, dict):
                self._archive(p, sent_dir)  # #1959: valid JSON, not a record
                continue
            text = (data.get("text") or "").strip()
            if not text:
                self._archive(p, sent_dir)
                continue
            if ready is not None and p.name not in ready:
                return  # not mirrored yet; keep file, preserve order
            direct = self._is_direct(data)
            if (
                await self._took_notice_only(p, data, text, sent_dir)
                or (direct and direct_deferred)
                or self._held_for_owner(p, data)
            ):
                # keep file: an earlier direct record is still waiting, or the
                # owner's context holds this one; records behind it still drain
                continue
            now = time.time()
            key = data.get("dedup") or text
            if key in self._recent and now - self._recent[key] < _DEDUP_WINDOW_SECONDS:
                self._archive(p, sent_dir)
                continue
            self._sent_times = [t for t in self._sent_times if now - t < 60]
            self._recent = {
                k: t for k, t in self._recent.items() if now - t < _DEDUP_WINDOW_SECONDS
            }
            if len(self._sent_times) >= self.max_per_minute:
                logger.warning("Matrix spool rate limit reached (%d/min); deferring", self.max_per_minute)
                return
            if direct:
                outcome = await self._deliver_direct(p, data)
                if outcome == "defer":
                    direct_deferred = True
                    continue  # keep file; relay records behind it still drain
            elif self.relay_mode:
                outcome = await self._deliver_relay(p, data)
            else:
                named = self._named_room(data)
                outcome = await self._deliver_room(
                    named or room, data, raw=named is not None or _for_owner_room(data)
                )
            if outcome == "stop":
                return  # keep file; stop this cycle to preserve order
            if outcome == "sent":
                self._recent[key] = now
                self._sent_times.append(now)
            self._archive(p, sent_dir)  # "sent" or "archive" (poison)

    # -- notice-only rooms (#3334) ---------------------------------------------

    def _notice_only_events(self, data: dict) -> Optional[frozenset[str]]:
        """The allowed events when the record names a notice-only room, else None."""
        only = getattr(self._transport, "notice_only_rooms", None)
        return only.get(_record_room(data)) if isinstance(only, dict) else None

    async def _took_notice_only(self, p: Path, data: dict, text: str, sent_dir: Path) -> bool:
        """Handle a record for a notice-only room; False for every other record.

        Asked before the owner-context gate: the text is not for the owner, and its
        own ``expires`` decides how late is too late.
        """
        if self._notice_only_events(data) is None:
            return False
        await self._deliver_notice_only(p, data, text, sent_dir)
        return True

    async def _deliver_notice_only(self, p: Path, data: dict, text: str, sent_dir: Path) -> None:
        """Post one record to its notice-only room, at most once.

        Other people read that room, so every doubt ends in "not posted": an event
        that is not listed, a missing or past ``expires``. The record leaves the spool
        before the send, so a restart while waiting for the bot cannot post it twice;
        only a send that never left (no bot) puts it back, until it expires. The
        owner's room gets one line about each outcome, never the text.
        """
        room, event = _record_room(data) or "", str(data.get("event") or "")
        key = f"notice-only:{room}:{data.get('dedup') or text}"
        now = time.time()
        expires = _record_expiry(data)
        if event not in (self._notice_only_events(data) or ()):
            outcome = "refused:event-not-allowed"
        elif expires is None:
            outcome = "refused:no-expiry"
        elif now >= expires:
            outcome = "expired"
        elif key in self._recent and now - self._recent[key] < _DEDUP_WINDOW_SECONDS:
            self._archive(p, sent_dir)
            return
        else:
            self._archive(p, sent_dir)
            if p.exists():
                logger.warning("notice-only record could not be archived; not posting it")
                return
            try:
                outcome = await self._transport.post_notice_only(room, event, text)
            except Exception:
                logger.warning("notice-only post failed", exc_info=True)
                outcome = "unknown"
            if outcome == "offline":
                try:
                    os.replace(sent_dir / p.name, p)
                    return
                except OSError:
                    outcome = "refused:offline"
            self._recent[key] = now
        if p.exists():
            self._archive(p, sent_dir)
        line = _notice_only_line(room, event, outcome)
        logger.info("notice-only record: %s", line)
        self._tell_owner(line)

    def _tell_owner(self, line: str) -> None:
        try:
            room = self._owner_room()
            if room is not None:
                self._transport.enqueue_notice(room, line)
        except Exception:
            logger.warning("notice-only outcome not reported to the owner room", exc_info=True)

    async def _deliver_room(self, room: str, data: dict, raw: bool = False) -> str:
        """Owner-room delivery as the agent (pre-#2182 behaviour).

        ``raw`` (a record that named its room, or a question to the owner) posts
        the text without the ``🔔 ccc-node [event]`` header — the room is that
        writer's own channel, and a question reads like the agent's own.
        """
        try:
            text = (data.get("text") or "").strip() if raw else PushNotifier._format(data)
            notice_id = self._transport.enqueue_notice(room, text)
            if _for_owner_room(data):
                note = getattr(self._transport, "note_question", None)
                if note is not None:
                    note(room, str(notice_id), text)
        except ValueError as e:
            # A room this process may never write (not-allowed/too long)
            # stays failing forever — archive instead of looping on it.
            logger.warning("Matrix spool record undeliverable, archived: %s", e)
            return "archive"
        except Exception:
            logger.warning("Matrix spool send failed (will retry next cycle)", exc_info=True)
            return "stop"
        return "sent"

    async def _deliver_direct(self, p: Path, data: dict) -> str:
        """Relay mode, listed event (#2227): the owner room as the agent.

        ``"defer"`` keeps the record for a later cycle without blocking relay
        records — before the transport is attached (early start, #2207) and on
        a transient room failure. With no owner room configured at all the
        notice goes to the fleet relay rather than nowhere.
        """
        if self._transport is None:
            return "defer"
        named = self._named_room(data)
        if named is not None:
            outcome = await self._deliver_room(named, data, raw=True)
            return "defer" if outcome == "stop" else outcome
        try:
            room = self._owner_room()
        except Exception:
            # A lookup failure must not abort the drain cycle — relay records
            # (outage alerts) queue behind this one otherwise.
            logger.warning("Matrix spool owner-room lookup failed; treating as no owner room", exc_info=True)
            room = None
        if room is None:
            logger.warning(
                "Matrix spool direct event %r has no owner room; sending via the fleet relay",
                data.get("event"),
            )
            return await self._deliver_relay(p, data)
        outcome = await self._deliver_room(room, data, raw=_for_owner_room(data))
        return "defer" if outcome == "stop" else outcome

    async def _deliver_relay(self, p: Path, data: dict) -> str:
        """Relay mode (#2182): never post into the agent room.

        A misconfigured relay keeps the records (logged once per cycle); a
        refused record is poison and is archived; a transient failure stops
        this cycle, preserving order.
        """
        if self._relay is None:
            logger.error("Matrix spool fleet relay misconfigured; records kept: %s", self._relay_error)
            return "stop"
        payload = build_payload(self._relay.node, p.name, data, PushNotifier._format(data))
        try:
            await asyncio.to_thread(self._relay.post, payload)
        except RelayRejected as e:
            logger.warning("fleet relay refused spool record %s, archived: %s", p.name, e)
            return "archive"
        except RelayError as e:
            self._relay_fail_streak += 1
            if self._relay_fail_streak in (1, 10) or self._relay_fail_streak % 100 == 0:
                logger.warning(
                    "fleet relay delivery failed (streak %d, will retry): %s",
                    self._relay_fail_streak, e,
                )
            return "stop"
        self._relay_fail_streak = 0
        return "sent"

    @staticmethod
    def _archive(p: Path, sent_dir: Path) -> None:
        try:
            p.rename(sent_dir / p.name)
        except OSError:
            try:
                p.unlink()
            except OSError:
                pass

    @staticmethod
    def _prune_sent(sent_dir: Path) -> None:
        cutoff = time.time() - _SENT_RETENTION_SECONDS
        try:
            for p in sent_dir.glob("*.json"):
                try:
                    if p.stat().st_mtime < cutoff:
                        p.unlink()
                except OSError:
                    pass
        except OSError:
            pass
