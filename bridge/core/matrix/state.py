"""Admission policy, private state and configuration for the Matrix transport.

Port of the ``family-messenger`` pilot's ``fleet_core`` and
``fleet_matrix_state`` modules (plus ``fleet_matrix.family_config``). No
network, provider invocation, or device-trust decisions live here; the
transport must authenticate/decrypt events before setting ``decrypted=True``.
Each account owns one private directory and one process for the lifetime of
:class:`Store`.

Differences from the pilot (#1780 PR-2a):

* There is no subprocess worker, so ``worker_argv`` / ``worker_argv_family`` /
  ``remote_worker`` are neither required nor part of the saved policy. A saved
  policy written by the pilot that still carries those keys is upgraded
  silently (the keys are ignored); every other policy difference still fails
  closed with ``saved-policy-changed``.
* The pilot's ``worker_cleanup_unconfirmed`` / ``worker_cleanup_in_progress``
  meta flags are gone with the subprocess. The only block that survives a
  restart is *uncertain work*: a turn whose outcome could not be confirmed
  (crash, timeout, cancellation, runner exception). Uncertain jobs are never
  re-run automatically; the transport pauses all new work until each one is
  acknowledged with ``/ack <turn id>`` in its room, or cleared by an operator
  through :meth:`MatrixStore.unblock`, which records who/when/why in
  ``operator_audit``. :data:`BLOCK_KEYS` therefore names the fields of
  :meth:`MatrixStore.block` rather than meta keys.
* The saved policy (``meta.policy``) is fail-closed against config edits. The
  one sanctioned way to change the trust pins it carries (``devices``,
  ``family_devices``, ``identities``) is :meth:`MatrixStore.repin`, which is
  audited in ``operator_audit`` like ``unblock`` (#1958).
* :meth:`Store.finish` accepts an empty reply: the turn is recorded as done
  without an outbox delivery (the runner already streamed or had nothing to
  say).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import fcntl
import getpass
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, Self
from urllib.parse import urlsplit

from telegram_bot.core.matrix.attachments import (  # noqa: F401 - re-exported
    ATTACHMENT_PLACEHOLDER,
    MEDIA_MSGTYPES,
    decode_attachment,
    encode_attachment,
    encrypted_file,
    media_attachment,
    media_caption,
    parse_mxc,
)

logger = logging.getLogger(__name__)

MAX_TEXT_BYTES = 16_384
# Outbox rows whose ``reply`` is an outbound-file payload, not text (#2001).
FILE_JOB_BODY = "file"
# ``jobs.body`` of a ``$notice-`` row delivered as ``m.notice`` instead of
# ``m.text`` (#2088): a bot status line clients should not notify on. Every
# other notice row keeps ``"notice"`` and still goes out as ``m.text``.
NOTICE_JOB_BODY = "notice"
QUIET_NOTICE_JOB_BODY = "notice:m.notice"
# Refusals the sender is told about (#2002) — see Policy.rejection.
REJECT_TEXT_TOO_LARGE = "text-too-large"
REJECT_EDIT = "edit"
REJECT_THREAD = "thread"
# Notices, status bubbles and operator texts. Agent replies are not bound by
# it: the outbox splits a reply into as many events as it needs (#1957).
MAX_REPLY_BYTES = 65_536
# Storage ceiling for one agent reply (~340k Korean characters, ~90 events).
# Anything longer is cut with REPLY_TRUNCATED_NOTICE instead of being lost.
MAX_STORED_REPLY_BYTES = 1_048_576
REPLY_TRUNCATED_NOTICE = "⚠️ 답변이 너무 길어(1 MiB 초과) 여기까지만 전달합니다. 나머지가 필요하면 이어서 요청해 주세요."

BLOCK_KEYS: tuple[str, ...] = ("blocked_scopes", "uncertain_scopes")
SCOPE_PATTERN = re.compile(r"[0-9a-f]{64}")
ACCOUNT_PATTERN = re.compile(r"@[a-zA-Z0-9._=-]+:[a-zA-Z0-9.:-]+")
DEVICE_PATTERN = re.compile(r"[a-zA-Z0-9_-]{1,64}")
KEY_PATTERN = re.compile(r"[A-Za-z0-9+/]{43}")

OPERATOR_ACK_TEXT = "운영자가 이전 작업의 결과 확인을 완료한 것으로 기록했습니다. 자동 재실행은 하지 않습니다."

#: Every fail-closed reason the state module and the transport can raise.
SAFETY_STOP_REASONS: frozenset[str] = frozenset(
    {
        # configuration
        "private-config-required",
        "invalid-config",
        "missing-config-fields",
        "invalid-homeserver",
        "invalid-account",
        "distinct-bot-required",
        "invalid-device",
        "strong-pickle-key-required",
        "invalid-state-path",
        "invalid-room-list",
        "pin-owner-devices",
        "invalid-device-pin",
        "invalid-key-pin",
        "invalid-family_rooms",
        "invalid-family_users",
        "invalid-family-rooms",
        "invalid-family-users",
        "invalid-family-devices",
        "invalid-family-device-pin",
        "invalid-family-notice-text",
        "invalid-mention-aliases",
        "invalid-wake-words",
        "invalid-turn-timeout",
        "invalid-conversation-hold",
        "invalid-identities",
        "owner-identity-changed",
        "family-identity-changed",
        "cross-signing-missing",
        "cross-signing-invalid",
        "saved-policy-changed",
        # state
        "pilot-storage-limit",
        "pending-sync-not-finished",
        "invalid-sync",
        "sync-too-large",
        "sync-identity-mismatch",
        "control-identity-conflict",
        "notice-identity-conflict",
        "self-job-identity-conflict",
        # transport
        "matrix-http-",  # prefix; the HTTP status is appended
        "matrix-response-too-large",
        "unsafe-crypto-store",
        "explicit-new-device-initialization-required",
        "credential-device-mismatch",
        "crypto-identity-or-token-drift",
        "key-upload-failed",
        "device-query-failed",
        "owner-device-set-changed",
        "unexpected-agent-device",
        "published-agent-key-changed",
        "owner-device-key-changed",
        # "pinned-device-missing" is gone (#1958): a missing pinned family
        # device is contained like an unpinned one (owner: set-changed).
        "pinned-device-key-changed",
        "private-room-membership-changed",
        "encrypted-room-required",
        "sdk-encryption-state-missing",
        "sdk-room-membership-changed",
        "timeline-gap-requires-backfill",
        "invalid-sync-response",
        "unverified-owner-event",
        # "unverified-family-event" is gone (#1958): a pin-mode family
        # member's unpinned device is ignored with a one-time notice.
        "plaintext-output-refused",
    }
)


class SafetyStop(RuntimeError):
    """Needs operator reconciliation; do not hide gaps or reset cryptographic identity."""


class QueueFull(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# Admission
# --------------------------------------------------------------------------- #


def handle_pattern(name: str) -> re.Pattern[str]:
    """Whole-token ``@name`` in message text, case-insensitive."""
    return re.compile(r"(?<![\w.@-])@" + re.escape(name) + r"(?![\w.:-])", re.IGNORECASE)


def HANDLE_RE(account: str) -> re.Pattern[str]:  # name kept from the pilot
    """Whole-token @localpart of a Matrix account, case-insensitive (e.g. @fambot for @fambot:hs)."""
    return handle_pattern(account[1:].split(":", 1)[0])


# Korean particles (longest first) that may be glued to a wake word without a
# space — "서서야뭐해" is 서서 + 야 + rest. A trailing character that is Hangul
# but not one of these particles still blocks the match, so "서서히" stays inert.
WAKE_JOSA = (
    "에게서", "한테서", "부터", "까지", "에서", "에게", "한테", "이랑", "처럼", "만큼",
    "보다", "조차", "라도", "으로", "님", "은", "는", "이", "가", "을",
    "를", "와", "과", "도", "만", "랑", "에", "게", "로", "야", "아", "여",
)


def wake_word_pattern(word: str) -> re.Pattern[str]:
    """Whole-token bare ``word`` (no leading @) in message text, case-insensitive.

    Matches the word alone (followed by a space, punctuation, or end), or the
    word glued to a Korean particle with the rest unconstrained — no-space
    typing like "서서야뭐해" still addresses the bot.
    """
    josa = "|".join(WAKE_JOSA)
    return re.compile(
        r"(?<!\w)" + re.escape(word) + r"(?:(?![가-힣])|(?:" + josa + r"))",
        re.IGNORECASE,
    )


ALIAS_PATTERN = re.compile(r"[a-z0-9._=-]{1,64}")
MAX_MENTION_ALIASES = 8
WAKE_WORD_PATTERN = re.compile(r"[0-9A-Za-z가-힣]{1,64}")
MAX_WAKE_WORDS = 8


def mention_aliases(config: Mapping[str, Any]) -> frozenset[str]:
    """Optional ``mention_aliases``: extra typed handles (e.g. ``@seoseo``) that address the bot.

    Aliases only widen the family-room *mention* gate; sender/room admission
    is unchanged. Matrix user ids cannot be renamed, so this is how a bot
    account keeps its id while the family calls it by its display name.
    """
    raw = config.get("mention_aliases", [])
    if (
        not isinstance(raw, list)
        or len(raw) > MAX_MENTION_ALIASES
        or any(not isinstance(a, str) or not ALIAS_PATTERN.fullmatch(a) for a in raw)
        or len(set(raw)) != len(raw)
    ):
        raise SafetyStop("invalid-mention-aliases")
    return frozenset(raw)


def wake_words(config: Mapping[str, Any]) -> frozenset[str]:
    """Optional ``wake_words``: bare nickname tokens (e.g. 서서, 서서야) that address the bot.

    Like ``mention_aliases`` this only widens the family-room *mention* gate;
    sender and room admission are unchanged. Wake words match as whole tokens
    **without** a leading ``@`` — Korean nicknames have no romanized handle,
    so this is how a family calls the bot by name (owner request 2026-09-18).
    """
    raw = config.get("wake_words", [])
    if (
        not isinstance(raw, list)
        or len(raw) > MAX_WAKE_WORDS
        or any(not isinstance(w, str) or not WAKE_WORD_PATTERN.fullmatch(w) for w in raw)
        or len(set(raw)) != len(raw)
    ):
        raise SafetyStop("invalid-wake-words")
    return frozenset(raw)


def turn_timeout_minutes(config: Mapping[str, Any]) -> float:
    """Optional ``turn_timeout_minutes``: per-turn ceiling in minutes.

    Defaults to 360 (6 h) — fleet default since 2026-09-18; long agent work
    is normal in family rooms and the ceiling only exists to bound a truly
    runaway turn. 5..360; a timed-out turn still resolves uncertain exactly
    as before — only the ceiling moves.
    """
    raw = config.get("turn_timeout_minutes", 360)
    if (
        isinstance(raw, bool)
        or not isinstance(raw, (int, float))
        or not 5 <= raw <= 360
    ):
        raise SafetyStop("invalid-turn-timeout")
    return float(raw)


CONVERSATION_HOLD_DEFAULT_MINUTES = 10
CONVERSATION_HOLD_MAX_MINUTES = 120


def conversation_hold_minutes(config: Mapping[str, Any]) -> float:
    """Optional ``conversation_hold_minutes`` (#1808 B): same-sender follow-up window.

    Default 10; ``0`` turns the hold off. A value above the hard cap (120) is
    clamped to it and logged instead of refused: the knob only sizes a
    convenience window and is not a trust boundary. A bool, a non-number, a
    non-finite or a negative value is a config error like the other knobs.
    """
    raw = config.get("conversation_hold_minutes", CONVERSATION_HOLD_DEFAULT_MINUTES)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw < 0:
        raise SafetyStop("invalid-conversation-hold")
    if raw > CONVERSATION_HOLD_MAX_MINUTES:
        logger.warning(
            "matrix conversation_hold_minutes=%s above the %d-minute cap; clamped",
            raw,
            CONVERSATION_HOLD_MAX_MINUTES,
        )
        return float(CONVERSATION_HOLD_MAX_MINUTES)
    return float(raw)


def identifier(value: Any, prefix: str) -> bool:
    return (
        isinstance(value, str)
        and value.startswith(prefix)
        and 1 < len(value) <= 255
        and not any(ord(c) < 33 for c in value)
    )


def bounded_text(value: Any, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError("invalid text")
    try:
        if len(value.encode("utf-8")) > limit:
            raise ValueError("text too large")
    except UnicodeError:
        raise ValueError("invalid text encoding") from None
    return value


def scope_of(account: str, room_id: str, sender: str) -> str:
    return hashlib.sha256(json.dumps([account, room_id, sender]).encode()).hexdigest()


@dataclass(frozen=True)
class Request:
    event_id: str
    room_id: str
    sender: str
    body: str
    scope: str
    reply_to: str | None = None  # m.in_reply_to parent event id (#1943)
    # Canonical JSON of an encrypted media attachment (#1795); None for text.
    attachment: str | None = None
    # The trusted encrypted file/image being replied to, distinct from new media.
    reply_attachment: str | None = None


def job_digest(
    room_id: str, sender: str, body: str, attachment: str | None, reply_attachment: str | None = None,
) -> str:
    """Identity digest of an admitted job; text jobs keep their pre-#1795 digest."""
    fields: list[str | None] = [room_id, sender, body] if attachment is None else [room_id, sender, body, attachment]
    if reply_attachment is not None:
        fields = [room_id, sender, body, attachment, reply_attachment]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def outbox_msgtype(job: Mapping[str, Any]) -> str:
    """``m.notice`` for a quiet bot notice row (#2088), else ``m.text``.

    Keyed on the row prefix as well as the body: a reply row's ``body`` is the
    user's own text, which could be anything.
    """
    if job.get("body") == QUIET_NOTICE_JOB_BODY and str(job.get("event_id") or "").startswith("$notice-"):
        return "m.notice"
    return "m.text"


REPLY_CONTEXT_MAX_CHARS = 2000


def reply_target(content: Mapping[str, Any]) -> str | None:
    """The ``m.in_reply_to`` parent event id of a plain (non-``rel_type``) reply."""
    relation = content.get("m.relates_to")
    if not isinstance(relation, dict) or "rel_type" in relation:
        return None
    parent = relation.get("m.in_reply_to")
    event_id = parent.get("event_id") if isinstance(parent, dict) else None
    return event_id if identifier(event_id, "$") else None


SENT_EVENTS_CAP = 512  # bot-sent event ids remembered for the reply-to-bot gate (#1808)


def addressing_reply_target(content: Mapping[str, Any]) -> str | None:
    """The ``m.in_reply_to`` event id that may address the bot (#1808); ``None`` for edits.

    A plain reply qualifies, and so does a thread event's ``m.in_reply_to``
    (``rel_type: m.thread``, fallback or not): threads are still never
    admitted (#2002), but one started on the bot's message is then answered
    with the thread notice instead of silence. An edit (``m.replace``) or any
    other relation never addresses the bot through its reply target.
    """
    relation = content.get("m.relates_to")
    if not isinstance(relation, dict) or relation.get("rel_type") not in (None, "m.thread"):
        return None
    parent = relation.get("m.in_reply_to")
    event_id = parent.get("event_id") if isinstance(parent, dict) else None
    return event_id if identifier(event_id, "$") else None


class SentEvents:
    """Bounded in-memory ring of ``event id -> room`` for events the bot sent (#1808).

    Never persisted: a restart starts empty, so a reply to a message sent
    before the restart is not addressed by this rule (fail closed). The
    oldest id is evicted once ``cap`` is exceeded. The room is kept so a
    reply only counts in the room the bot's message was sent to — a crafted
    ``m.in_reply_to`` naming a direct-room event cannot address a family room.
    """

    def __init__(self, cap: int = SENT_EVENTS_CAP) -> None:
        if type(cap) is not int or cap < 1:
            raise ValueError("invalid sent-events cap")
        self.cap = cap
        self._rooms: dict[str, str] = {}

    def add(self, room_id: str, event_id: Any) -> None:
        if not identifier(event_id, "$") or not identifier(room_id, "!"):
            return
        self._rooms.pop(event_id, None)
        self._rooms[event_id] = room_id
        while len(self._rooms) > self.cap:
            del self._rooms[next(iter(self._rooms))]

    def sent_in(self, room_id: str, event_id: str) -> bool:
        return self._rooms.get(event_id) == room_id

    def __len__(self) -> int:
        return len(self._rooms)


class ConversationHold:
    """In-memory ``scope -> hold deadline`` for same-sender follow-ups (#1808 B).

    :meth:`open` runs when the bot completes a turn for a family-room scope
    ``sha(account, room, sender)``; until the deadline that sender's next
    messages in that room count as addressed. The deadline is
    ``min(turn end + seconds, turn start + reset_seconds)``: ``reset_seconds``
    is the agent's idle-session reset, measured by the runner from the user
    message that started the turn, so a held follow-up never lands in a
    session that is about to be reset. Never persisted — a restart starts
    empty (fail closed). Expired scopes are pruned lazily on access; ``cap``
    bounds the table (least recently opened scope evicted) even though family scopes are
    few. ``clock`` is monotonic seconds (tests inject a fake one).
    """

    def __init__(
        self,
        seconds: float,
        *,
        reset_seconds: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        cap: int = 256,
    ) -> None:
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 <= seconds < math.inf:
            raise ValueError("invalid conversation hold")
        if reset_seconds is not None and (
            isinstance(reset_seconds, bool)
            or not isinstance(reset_seconds, (int, float))
            or not 0 < reset_seconds < math.inf
        ):
            raise ValueError("invalid session reset")
        if type(cap) is not int or cap < 1:
            raise ValueError("invalid conversation hold cap")
        self.seconds = float(seconds)
        self.reset_seconds = None if reset_seconds is None else float(reset_seconds)
        self.clock = clock
        self.cap = cap
        self._until: dict[str, float] = {}

    def now(self) -> float:
        return self.clock()

    def open(self, scope: str, *, started: float) -> None:
        """Hold ``scope`` from now: called once its turn completed (``started`` = turn start)."""
        if self.seconds <= 0:
            return
        now = self.clock()
        until = now + self.seconds
        if self.reset_seconds is not None:
            until = min(until, started + self.reset_seconds)
        self._prune(now)
        self._until.pop(scope, None)
        if until > now:
            self._until[scope] = until
        while len(self._until) > self.cap:
            del self._until[next(iter(self._until))]

    def holds(self, scope: str) -> bool:
        until = self._until.get(scope)
        if until is None:
            return False
        if self.clock() < until:
            return True
        del self._until[scope]
        return False

    def _prune(self, now: float) -> None:
        for scope in [s for s, until in self._until.items() if until <= now]:
            del self._until[scope]

    def __len__(self) -> int:
        return len(self._until)


def addresses_someone_else(content: Mapping[str, Any], account: str) -> bool:
    """``m.mentions.user_ids`` names someone, but not the bot (#1808 B: no hold hijack)."""
    mentions = content.get("m.mentions")
    ids = mentions.get("user_ids") if isinstance(mentions, dict) else None
    return isinstance(ids, list) and any(isinstance(u, str) and u != account for u in ids) and account not in ids


def strip_reply_fallback(body: str) -> str:
    """Drop a legacy ``> <@user> quoted`` reply fallback prefix (Matrix spec §rich replies).

    Returns ``body`` unchanged when there is no fallback or nothing would remain.
    """
    lines = body.split("\n")
    if not lines or not lines[0].startswith("> <"):
        return body
    index = 0
    while index < len(lines) and lines[index].startswith(">"):
        index += 1
    if index < len(lines) and not lines[index].strip():
        index += 1
    rest = "\n".join(lines[index:])
    return rest if rest.strip() else body


def reply_context_body(
    body: str,
    *,
    parent_sender: str,
    parent_body: str,
    account: str,
    sender: str,
    limit_bytes: int,
) -> str:
    """Prefix ``body`` with a quoted excerpt of the message it replies to.

    The excerpt is capped at :data:`REPLY_CONTEXT_MAX_CHARS` and shrunk until
    the whole text fits ``limit_bytes``; if even an empty excerpt cannot fit,
    the reply is returned unchanged.
    """
    if parent_sender == account:
        who = "your (the assistant's) earlier message"
    elif parent_sender == sender:
        who = "their own earlier message"
    else:
        who = "an earlier message from " + parent_sender
    excerpt = strip_reply_fallback(parent_body).strip()
    budget = REPLY_CONTEXT_MAX_CHARS
    while True:
        cut = excerpt if len(excerpt) <= budget else excerpt[:budget].rstrip() + " …(truncated)"
        quoted = "\n".join("> " + line for line in cut.split("\n"))
        text = f"[Reply context: the user is replying to {who}]\n{quoted}\n\n{body}"
        if len(text.encode("utf-8")) <= limit_bytes:
            return text
        if budget == 0:
            return body
        budget //= 2


@dataclass(frozen=True)
class Policy:
    account: str
    users: frozenset[str]
    bots: frozenset[str]
    rooms: Mapping[str, str]
    not_before_ms: int
    aliases: frozenset[str] = frozenset()  # extra typed @handles that address the bot
    wake_words: frozenset[str] = frozenset()  # extra bare nickname tokens that address the bot
    # Events the bot sent (the transport's live ring); a reply to one addresses the bot (#1808).
    own_events: SentEvents | None = field(default=None, compare=False)
    # Same-sender follow-up windows (the transport's live table, #1808 B).
    hold: ConversationHold | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        users = frozenset(self.users)
        bots = frozenset(self.bots)
        rooms = dict(self.rooms)
        aliases = frozenset(self.aliases)
        wake = frozenset(self.wake_words)
        invalid = (
            not identifier(self.account, "@")
            or not users
            or not rooms
            or self.account not in bots
            or bool(users & bots)
            or any(not identifier(u, "@") for u in users | bots)
            or any(
                not identifier(r, "!") or mode not in {"direct", "mention"}
                for r, mode in rooms.items()
            )
            or type(self.not_before_ms) is not int
            or self.not_before_ms < 0
            or any(not isinstance(a, str) or not ALIAS_PATTERN.fullmatch(a) for a in aliases)
            or any(not isinstance(w, str) or not WAKE_WORD_PATTERN.fullmatch(w) for w in wake)
        )
        if invalid:
            raise ValueError("invalid route policy")
        object.__setattr__(self, "users", users)
        object.__setattr__(self, "bots", bots)
        object.__setattr__(self, "rooms", MappingProxyType(rooms))
        object.__setattr__(self, "aliases", aliases)
        object.__setattr__(self, "wake_words", wake)

    def _eligible(
        self, room_id: str, event: Any, *, decrypted: bool, now_ms: int
    ) -> tuple[str, dict[str, Any]] | None:
        """``(sender, content)`` of a decrypted, recent ``m.room.message`` from an allowed user."""
        if decrypted is not True or room_id not in self.rooms or not isinstance(event, dict):
            return None
        sender = event.get("sender")
        if not isinstance(sender, str) or sender not in self.users or sender in self.bots:
            return None
        stamp = event.get("origin_server_ts")
        if (
            event.get("type") != "m.room.message"
            or not identifier(event.get("event_id"), "$")
            or type(stamp) is not int
            or type(now_ms) is not int
            or stamp < max(self.not_before_ms, now_ms - 86_400_000)
            or stamp > now_ms + 60_000
        ):
            return None
        content = event.get("content")
        if not isinstance(content, dict):
            return None
        return sender, content

    def rejection(self, room_id: str, event: Any, *, decrypted: bool, now_ms: int) -> str | None:
        """Why an eligible message :meth:`admit` refused should be *told* to its sender (#2002).

        ``admit`` answers only "run it or not", so an oversize text, an edit or
        a thread reply used to vanish without a word. This names the refusals
        the sender can act on; everything else (bots, stale events, family
        chatter that does not address the bot) stays silent by design. A family
        room still needs the message to address the bot before it is answered.
        """
        eligible = self._eligible(room_id, event, decrypted=decrypted, now_ms=now_ms)
        if eligible is None:
            return None
        _sender, content = eligible
        relation = content.get("m.relates_to")
        rel_type = relation.get("rel_type") if isinstance(relation, dict) else None
        gate: Any = content
        if rel_type == "m.replace":
            reason = REJECT_EDIT
            new_content = content.get("m.new_content")
            if isinstance(new_content, dict):
                gate = new_content
        elif rel_type == "m.thread":
            reason = REJECT_THREAD
        elif rel_type is None and content.get("msgtype") == "m.text":
            body = content.get("body")
            if not isinstance(body, str) or not body.strip():
                return None
            try:
                if len(body.encode("utf-8")) <= MAX_TEXT_BYTES:
                    return None
            except UnicodeError:
                return None
            reason = REJECT_TEXT_TOO_LARGE
        else:
            return None
        if self.rooms[room_id] == "mention":
            gate_body = gate.get("body") if isinstance(gate.get("body"), str) else ""
            if not self.addressed(gate, gate_body, room_id):
                return None
        return reason

    def admit(self, room_id: str, event: Any, *, decrypted: bool, now_ms: int) -> Request | None:
        """Reject plaintext, edits, bots, old events and unaddressed group messages."""
        eligible = self._eligible(room_id, event, decrypted=decrypted, now_ms=now_ms)
        if eligible is None:
            return None
        sender, content = eligible
        relation = content.get("m.relates_to", {})
        if not isinstance(relation, dict) or "rel_type" in relation:
            return None
        if content.get("msgtype") in MEDIA_MSGTYPES:
            return self._admit_media(room_id, event, sender, content)
        if content.get("msgtype") != "m.text":
            return None
        try:
            body = bounded_text(content.get("body"), MAX_TEXT_BYTES)
        except ValueError:
            return None
        # The mention gate still sees the original body (fallback included),
        # so replies are admitted exactly as before (#1943).
        if self.rooms[room_id] == "mention" and not (
            self.addressed(content, body, room_id) or self.held(room_id, sender, content)
        ):
            return None
        parent = reply_target(content)
        if parent is not None:
            body = strip_reply_fallback(body)
        return Request(event["event_id"], room_id, sender, body, scope_of(self.account, room_id, sender), parent)

    def _admit_media(
        self, room_id: str, event: Mapping[str, Any], sender: str, content: Mapping[str, Any]
    ) -> Request | None:
        """Admit an encrypted photo/file (#1795); plaintext ``url`` media never runs.

        A family room still needs an explicit address, so a caption-less photo
        there is ignored; direct rooms accept one without a caption.
        """
        attachment = media_attachment(content)
        if attachment is None:
            return None
        parent = reply_target(content)
        caption = media_caption(content)
        try:
            if caption:
                bounded_text(caption, MAX_TEXT_BYTES)
            encoded = encode_attachment(attachment)
        except ValueError:
            return None
        if self.rooms[room_id] == "mention" and not (
            self.addressed(content, caption, room_id) or self.held(room_id, sender, content)
        ):
            return None
        body = (strip_reply_fallback(caption) if parent is not None else caption) or ATTACHMENT_PLACEHOLDER
        return Request(
            event["event_id"], room_id, sender, body, scope_of(self.account, room_id, sender), parent, encoded
        )

    def addressed(self, content: Mapping[str, Any], body: str, room_id: str | None = None) -> bool:
        """Family-room gate: spec'd m.mentions, a reply to the bot, or a typed handle in the body.

        Element X only emits m.mentions for pill mentions; family members on
        the phone type "@fambot" as plain text (owner request 2026-09-17).
        The handle must match the bot's own localpart as a whole token —
        display names and partial matches still do not count. A reply in
        ``room_id`` whose ``m.in_reply_to`` names an event the bot sent to
        that room since it started (``own_events``, #1808) is addressed too;
        clients that already put the replied-to sender in ``m.mentions``
        pass the first check anyway.
        """
        mentions = content.get("m.mentions", {})
        if isinstance(mentions, dict):
            ids = mentions.get("user_ids", [])
            if isinstance(ids, list) and self.account in ids:
                return True
        target = addressing_reply_target(content)
        if target is not None and room_id is not None and self.own_events is not None:
            if self.own_events.sent_in(room_id, target):
                return True
        if HANDLE_RE(self.account).search(body):
            return True
        if any(handle_pattern(alias).search(body) for alias in self.aliases):
            return True
        return any(wake_word_pattern(word).search(body) for word in self.wake_words)

    def held(self, room_id: str, sender: str, content: Mapping[str, Any]) -> bool:
        """Family-room conversation hold (#1808 B): a same-sender follow-up counts as addressed.

        Only :meth:`admit` consults it — edits and threads never reach this
        point, and :meth:`rejection` stays exactly as before. The hold never
        admits a message aimed at someone else: one whose ``m.mentions``
        names other users but not the bot, or a reply to an event the bot did
        not send (a reply to the bot is addressed on its own, see
        :meth:`addressed`).
        """
        if self.hold is None or self.rooms.get(room_id) != "mention":
            return False
        if addresses_someone_else(content, self.account) or addressing_reply_target(content) is not None:
            return False
        return self.hold.holds(scope_of(self.account, room_id, sender))


# --------------------------------------------------------------------------- #
# Private files
# --------------------------------------------------------------------------- #


def private_directory(path: Path | str) -> int:
    """Open every component without following links; return a pinned directory fd."""
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("state directory must be an absolute path without traversal")
    # Android permits traversal of / and /data but denies directory reads.
    # Pin ancestors without reading them; the leaf must remain readable for
    # crypto-store enumeration. O_DIRECTORY | O_NOFOLLOW still rejects links.
    ancestor_access = getattr(os, "O_PATH", os.O_RDONLY)
    fd = os.open("/", (ancestor_access if len(path.parts) > 1 else os.O_RDONLY) | os.O_DIRECTORY)
    try:
        for i, part in enumerate(path.parts[1:]):
            if i == len(path.parts) - 2:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            access = os.O_RDONLY if i == len(path.parts) - 2 else ancestor_access
            next_fd = os.open(part, access | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        st = os.fstat(fd)
        if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
            raise ValueError("state directory must be owned by this user with mode 0700")
        return fd
    except BaseException:
        os.close(fd)
        raise


def private_file(directory_fd: int, name: str) -> int:
    fd = os.open(
        name,
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
        dir_fd=directory_fd,
    )
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
            raise ValueError("invalid state file")
        os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        os.close(fd)
        raise


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

REQUIRED_CONFIG_FIELDS = frozenset(
    {
        "homeserver",
        "account",
        "device_id",
        "access_token",
        "pickle_key",
        "state_directory",
        "owner",
        "rooms",
        "devices",
        "not_before_ms",
    }
)
#: Configuration keys that shaped the pilot's saved policy but have no meaning here.
LEGACY_POLICY_KEYS = ("worker_argv", "worker_argv_family", "remote_worker")
POLICY_KEYS = ("owner", "rooms", "devices", "not_before_ms")
#: Saved-policy keys an audited :meth:`MatrixStore.repin` may change (#1958).
#: Everything else (owner, rooms, family membership, not_before_ms) reroutes
#: saved jobs and stays a hard ``saved-policy-changed``.
REPIN_KEYS = ("devices", "family_devices", "identities")


def load_config(path: Path | str) -> dict[str, Any]:
    path = Path(path)
    directory = private_directory(path.parent)
    fd = None
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or st.st_nlink != 1
            or stat.S_IMODE(st.st_mode) != 0o600
            or st.st_size > 65_536
        ):
            raise SafetyStop("private-config-required")
        data = os.read(fd, 65_537)
        return validate_config(json.loads(data))
    finally:
        if fd is not None:
            os.close(fd)
        os.close(directory)


def _valid_homeserver(config: Mapping[str, Any]) -> bool:
    url = urlsplit(config["homeserver"])
    if url.username or url.password or url.query or url.fragment or url.path not in ("", "/"):
        return False
    if not url.hostname:
        return False
    if url.scheme == "https":
        return True
    return bool(
        config.get("preview") is True
        and url.scheme == "http"
        and url.hostname in ("127.0.0.1", "localhost")
    )


def identities(config: Mapping[str, Any]) -> dict[str, str]:
    """Optional ``identities``: ``{user_id: {"master": <ed25519 master key>}}`` (#149).

    A user listed here is trusted by **cross-signing** instead of a pinned
    device set: the master key is the only pinned value, and every device the
    user's self-signing key has signed is trusted automatically. Logging in,
    logging out or deleting a device therefore never stops the service; only
    a changed master key (account reset) does. Users without an identity keep
    the pinned-device rule.
    """
    raw = config.get("identities", {})
    if not isinstance(raw, dict) or len(raw) > 13:
        raise SafetyStop("invalid-identities")
    allowed = {config.get("owner")} | set(config.get("family_users") or [])
    cleaned: dict[str, str] = {}
    for user, entry in raw.items():
        if (
            not isinstance(user, str)
            or user not in allowed
            or not isinstance(entry, dict)
            or not isinstance(entry.get("master"), str)
            or not KEY_PATTERN.fullmatch(entry["master"])
        ):
            raise SafetyStop("invalid-identities")
        cleaned[user] = entry["master"]
    return cleaned


def _validate_device_pins(pins: Any, *, missing: str, bad_device: str, bad_key: str) -> None:
    if not isinstance(pins, dict) or not 1 <= len(pins) <= 10:
        raise SafetyStop(missing)
    for device, keys in pins.items():
        if not isinstance(device, str) or not DEVICE_PATTERN.fullmatch(device) or not isinstance(keys, dict):
            raise SafetyStop(bad_device)
        for kind in ("ed25519", "curve25519"):
            if not isinstance(keys.get(kind), str) or not KEY_PATTERN.fullmatch(keys[kind]):
                raise SafetyStop(bad_key)


def validate_config(c: Any) -> dict[str, Any]:
    if not isinstance(c, dict):
        raise SafetyStop("invalid-config")
    if REQUIRED_CONFIG_FIELDS - c.keys():
        raise SafetyStop("missing-config-fields")
    if not isinstance(c["homeserver"], str) or not _valid_homeserver(c):
        raise SafetyStop("invalid-homeserver")
    for key in ("account", "owner"):
        if not isinstance(c[key], str) or not ACCOUNT_PATTERN.fullmatch(c[key]):
            raise SafetyStop("invalid-account")
    if c["account"] == c["owner"]:
        raise SafetyStop("distinct-bot-required")
    if not isinstance(c["device_id"], str) or not DEVICE_PATTERN.fullmatch(c["device_id"]):
        raise SafetyStop("invalid-device")
    for key in ("access_token", "pickle_key"):
        bounded_text(c[key], 8192)
    if len(c["pickle_key"]) < 24:
        raise SafetyStop("strong-pickle-key-required")
    if not isinstance(c["state_directory"], str):
        raise SafetyStop("invalid-state-path")
    directory = Path(c["state_directory"])
    if not directory.is_absolute() or ".." in directory.parts:
        raise SafetyStop("invalid-state-path")
    if not isinstance(c["rooms"], list) or not 1 <= len(c["rooms"]) <= 12:
        raise SafetyStop("invalid-room-list")
    Policy(
        c["account"],
        frozenset([c["owner"]]),
        frozenset([c["account"]]),
        {r: "direct" for r in c["rooms"]},
        c["not_before_ms"],
    )
    owner_identity = c["owner"] in identities(c)
    if not (owner_identity and c["devices"] == {}):
        _validate_device_pins(
            c["devices"],
            missing="pin-owner-devices",
            bad_device="invalid-device-pin",
            bad_key="invalid-key-pin",
        )
    return c


def family_config(
    config: Mapping[str, Any],
) -> tuple[frozenset[str], frozenset[str], dict[str, dict[str, dict[str, str]]]]:
    """Validate optional family-room settings; absent settings stay direct-only."""
    for key in ("family_rooms", "family_users"):
        value = config.get(key, [])
        if (
            not isinstance(value, list)
            or len(value) > 12
            or any(not isinstance(entry, str) or not entry for entry in value)
            or len(set(value)) != len(value)
        ):
            raise SafetyStop("invalid-" + key)
    rooms = config.get("family_rooms", [])
    if any(room not in config["rooms"] for room in rooms):
        raise SafetyStop("invalid-family-rooms")
    users = config.get("family_users", [])
    if (
        config["account"] in users
        or (rooms and not users)
        or any(not ACCOUNT_PATTERN.fullmatch(user) for user in users)
    ):
        raise SafetyStop("invalid-family-users")
    pins = config.get("family_devices", {})
    if not isinstance(pins, dict) or config["owner"] in pins or any(user not in users for user in pins):
        raise SafetyStop("invalid-family-devices")
    total = 0
    cleaned: dict[str, dict[str, dict[str, str]]] = {}
    for user, devices in pins.items():
        _validate_device_pins(
            devices,
            missing="invalid-family-devices",
            bad_device="invalid-family-device-pin",
            bad_key="invalid-family-device-pin",
        )
        entries = {
            device: {"ed25519": keys["ed25519"], "curve25519": keys["curve25519"]}
            for device, keys in devices.items()
        }
        total += len(entries)
        cleaned[user] = entries
    if total > 32:
        raise SafetyStop("invalid-family-devices")
    text = config.get("family_notice_text")
    if text is not None:
        try:
            bounded_text(text, 512)
        except ValueError:
            raise SafetyStop("invalid-family-notice-text") from None
    return frozenset(rooms), frozenset(users), cleaned


def saved_policy(config: Mapping[str, Any]) -> dict[str, Any]:
    """The routing facts a saved inbox is bound to; editing them is a SafetyStop."""
    family_rooms, family_users, family_devices = family_config(config)
    policy: dict[str, Any] = {key: config[key] for key in POLICY_KEYS}
    policy["family_rooms"] = sorted(family_rooms)
    policy["family_users"] = sorted(family_users)
    policy["family_devices"] = family_devices
    policy["identities"] = identities(config)
    return policy


def key_fingerprint(*keys: Any) -> str:
    """Short, stable fingerprint of public key material for audit records."""
    return hashlib.sha256(json.dumps([str(key) for key in keys]).encode()).hexdigest()[:16]


def pin_summary(policy: Mapping[str, Any]) -> dict[str, Any]:
    """Trust pins of a saved policy as device ids + key fingerprints only (#1958)."""

    def devices(pins: Any) -> dict[str, str]:
        if not isinstance(pins, dict):
            return {}
        return {
            str(device): key_fingerprint(keys.get("ed25519"), keys.get("curve25519"))
            for device, keys in sorted(pins.items())
            if isinstance(keys, dict)
        }

    family = policy.get("family_devices")
    ids = policy.get("identities")
    return {
        "devices": devices(policy.get("devices")),
        "family_devices": {str(u): devices(p) for u, p in sorted(family.items())} if isinstance(family, dict) else {},
        "identities": {str(u): key_fingerprint(k) for u, k in sorted(ids.items())} if isinstance(ids, dict) else {},
    }


def upgrade_saved_policy(old: Mapping[str, Any]) -> dict[str, Any]:
    """Normalise a policy saved by an earlier release before comparison.

    Stage-1 predecessors had no family settings (empty is the safe upgrade)
    and the pilot recorded its worker command / remote flag, which no longer
    exist. Neither difference reroutes saved jobs, so both upgrade silently.
    """
    upgraded = {key: value for key, value in old.items() if key not in LEGACY_POLICY_KEYS}
    upgraded.setdefault("family_rooms", [])
    upgraded.setdefault("family_users", [])
    upgraded.setdefault("family_devices", {})
    upgraded.setdefault("identities", {})
    return upgraded


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def turn_id(event_id: str) -> str:
    return hashlib.sha256(event_id.encode()).hexdigest()[:32]


def stored_reply(reply: str) -> str:
    """Validate an agent reply for the outbox; never reject it for its length (#1957).

    Up to :data:`MAX_STORED_REPLY_BYTES` the reply is stored as is and the
    outbox sends it as several events. Beyond that it is cut at a character
    boundary (an open code fence is closed) and :data:`REPLY_TRUNCATED_NOTICE`
    is appended, so the user always sees the answer and knows it was cut —
    the agent work and the session are already done at this point, so a
    ``ValueError`` here used to replace the whole answer with a turn-error
    notice. Empty/NUL/unencodable text is still refused.
    """
    try:
        return bounded_text(reply, MAX_STORED_REPLY_BYTES)
    except ValueError as exc:
        if str(exc) != "text too large":
            raise
    from telegram_bot.core.matrix.render import close_open_fence

    tail = "\n\n" + REPLY_TRUNCATED_NOTICE
    budget = MAX_STORED_REPLY_BYTES - len(tail.encode()) - len("\n```")
    head = reply.encode("utf-8")[:budget].decode("utf-8", errors="ignore").rstrip()
    return close_open_fence(head) + tail


def parts(text: str, limit: int = 12_000) -> list[str]:
    result: list[str] = []
    current: list[str] = []
    size = 0
    for char in text:
        n = len(char.encode())
        if size + n > limit:
            result.append("".join(current))
            current = []
            size = 0
        current.append(char)
        size += n
    if current:
        result.append("".join(current))
    return result


def operator_name(environ: Mapping[str, str] | None = None) -> str:
    environ = os.environ if environ is None else environ
    try:
        name = environ.get("SUDO_USER") or getpass.getuser()
    except (KeyError, OSError):
        name = "uid" + str(os.getuid())
    return name + "#" + str(os.getuid())


# --------------------------------------------------------------------------- #
# Store
# --------------------------------------------------------------------------- #

_SCHEMA = """
    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS jobs (
        seq INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE,
        room_id TEXT NOT NULL, sender TEXT NOT NULL, scope TEXT NOT NULL,
        body TEXT NOT NULL, digest TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('queued','running','uncertain','ready','done')),
        reply TEXT, txn_id TEXT NOT NULL UNIQUE);
    CREATE TABLE IF NOT EXISTS sessions (scope TEXT PRIMARY KEY, session_id TEXT NOT NULL);
    -- #1959: body-free tombstone of a pruned 'done' job. Keeps the event id
    -- dedupe (and the digest identity check) and the sent event id after the
    -- row's body and reply are gone.
    CREATE TABLE IF NOT EXISTS pruned_jobs(event_id TEXT PRIMARY KEY, digest TEXT NOT NULL,
        sent_event TEXT, done_at REAL NOT NULL);
"""

# #1959: a 'done' job row is pruned (to a tombstone) this long after it
# completed — well outside the 24 h admission window, so the row can no
# longer be needed for anything but its identity, which the tombstone keeps.
PRUNE_AFTER_S = 2 * 86_400.0

_MATRIX_SCHEMA = """
    CREATE TABLE IF NOT EXISTS deliveries(event_id TEXT PRIMARY KEY, part INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS controls(event_id TEXT PRIMARY KEY, digest TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS operator_audit(seq INTEGER PRIMARY KEY, at REAL NOT NULL,
        actor TEXT NOT NULL, action TEXT NOT NULL, scope TEXT NOT NULL,
        reason TEXT NOT NULL, before TEXT NOT NULL);
    -- #1956: outbox parts the homeserver rejected (4xx), skipped for good.
    -- A separate table, not a job state: jobs.state has a CHECK constraint
    -- that CREATE TABLE IF NOT EXISTS would never migrate on existing stores.
    CREATE TABLE IF NOT EXISTS delivery_failures(event_id TEXT NOT NULL, part INTEGER NOT NULL,
        status INTEGER NOT NULL, errcode TEXT NOT NULL, at REAL NOT NULL,
        PRIMARY KEY(event_id, part));
    -- notice event id -> the outbox row whose failed parts it reports.
    CREATE TABLE IF NOT EXISTS delivery_failure_notices(event_id TEXT PRIMARY KEY, source TEXT NOT NULL);
    -- #2001: files a turn named, held until that turn's answer is recorded
    -- (then they become outbox rows behind it) or dropped if it never is.
    CREATE TABLE IF NOT EXISTS held_files(parent TEXT NOT NULL, key TEXT NOT NULL,
        room_id TEXT NOT NULL, sender TEXT NOT NULL, scope TEXT NOT NULL, payload TEXT NOT NULL,
        seq INTEGER PRIMARY KEY AUTOINCREMENT, UNIQUE(parent, key));
    -- #2257: turns whose answer ``finish`` recorded, so a file that arrives
    -- after the turn (a voice reply synthesized outside it) can tell an
    -- answered parent from one an interrupt notice resolved. Body-free,
    -- trimmed by ``finish`` and cleared on open (no late filer outlives the
    -- process that started it).
    CREATE TABLE IF NOT EXISTS answered_turns(event_id TEXT PRIMARY KEY, at REAL NOT NULL);
"""

# #2257: how long ``answered_turns`` remembers a finished turn — far beyond the
# voice synthesis ceiling (VOICE_TIMEOUT_S, 120 s), the only late filer.
ANSWERED_TURN_TTL_S = 3_600.0

_STATE_FILES = ("inbox.sqlite3", "inbox.sqlite3-journal", "inbox.sqlite3-wal", "inbox.sqlite3-shm")


class Store:
    """Single-process inbox/outbox; uncertain execution is never automatically replayed."""

    def __init__(self, directory: Path | str, account: str, *, total_cap: int = 128, scope_cap: int = 32) -> None:
        self._db: sqlite3.Connection | None = None
        self.directory_fd: int | None = None
        self.lock_fd: int | None = None
        if (
            not identifier(account, "@")
            or type(total_cap) is not int
            or type(scope_cap) is not int
            or not 1 <= scope_cap <= total_cap <= 1000
        ):
            raise ValueError("invalid store settings")
        self.account = account
        self.total_cap = total_cap
        self.scope_cap = scope_cap
        try:
            self.directory_fd = private_directory(directory)
            self.lock_fd = private_file(self.directory_fd, "inbox.lock")
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # SQLite may recover a rollback journal. Reject unsafe preexisting
            # journal/sidecar files before SQLite sees any of their paths.
            for name in _STATE_FILES:
                try:
                    os.stat(name, dir_fd=self.directory_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                os.close(private_file(self.directory_fd, name))
            os.close(private_file(self.directory_fd, "inbox.sqlite3"))
            self._db = sqlite3.connect(f"/proc/self/fd/{self.directory_fd}/inbox.sqlite3")
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA journal_mode=DELETE")
            self._db.execute("PRAGMA synchronous=FULL")
            # DOC-3956: zero freed content so a pruned tombstone (#1959) is
            # body-free on disk too, not just logically. The compile-time
            # default differs by build (Termux: off) and a login code pasted
            # in chat survived on a free page after its row was pruned.
            self._db.execute("PRAGMA secure_delete=ON")
            self._db.executescript(_SCHEMA)
            with self._db:
                for key, value in (("account", account), ("schema", "1")):
                    old = self._db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
                    if old and old[0] != value:
                        raise ValueError("state identity/schema mismatch")
                    self._db.execute("INSERT OR IGNORE INTO meta VALUES (?,?)", (key, value))
                # #1795: idempotent additive migration; old rows stay text jobs.
                columns = {row[1] for row in self._db.execute("PRAGMA table_info(jobs)")}
                if "attachment" not in columns:
                    self._db.execute("ALTER TABLE jobs ADD COLUMN attachment TEXT")
                if "reply_attachment" not in columns:
                    self._db.execute("ALTER TABLE jobs ADD COLUMN reply_attachment TEXT")
                # #2088: the Matrix event id an outbox row's first part became,
                # so a bot-authored notice can be edited/redacted later. Older
                # rows (and rows never sent) keep NULL.
                if "sent_event" not in columns:
                    self._db.execute("ALTER TABLE jobs ADD COLUMN sent_event TEXT")
                # #1959: when a row became 'done', so it can be pruned later.
                # Rows done before this column existed start their clock now.
                if "done_at" not in columns:
                    self._db.execute("ALTER TABLE jobs ADD COLUMN done_at REAL")
                self._db.execute("UPDATE jobs SET done_at=? WHERE state='done' AND done_at IS NULL", (time.time(),))
                # A crashed attachment turn also forgets its decryption keys.
                self._db.execute("UPDATE jobs SET state='uncertain',attachment=NULL,reply_attachment=NULL WHERE state='running'")
        except BaseException:
            self.close()
            raise

    @property
    def db(self) -> sqlite3.Connection:
        if self._db is None:
            raise ValueError("store is closed")
        return self._db

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None
        for name in ("lock_fd", "directory_fd"):
            fd = getattr(self, name)
            if fd is not None:
                os.close(fd)
                setattr(self, name, None)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def token(self) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key='sync_token'").fetchone()
        return row[0] if row else None

    def accept_batch(self, requests: Iterable[Request], next_token: str | None) -> None:
        """Commit admitted input and the /sync token together, or neither."""
        if next_token is not None:
            bounded_text(next_token, 4096)
        with self.db:
            for req in requests:
                if (
                    not isinstance(req, Request)
                    or not identifier(req.event_id, "$")
                    or not identifier(req.room_id, "!")
                    or not identifier(req.sender, "@")
                ):
                    raise ValueError("invalid request")
                bounded_text(req.body, MAX_TEXT_BYTES)
                if req.scope != scope_of(self.account, req.room_id, req.sender):
                    raise ValueError("request belongs to another scope/account")
                if req.attachment is not None and decode_attachment(req.attachment) is None:
                    raise ValueError("invalid attachment")
                if req.reply_attachment is not None and decode_attachment(req.reply_attachment) is None:
                    raise ValueError("invalid reply attachment")
                digest = job_digest(req.room_id, req.sender, req.body, req.attachment, req.reply_attachment)
                old = self._known_digest(req.event_id)
                if old is not None:
                    if old != digest:
                        raise ValueError("event identity conflict")
                    continue
                count, scoped = self.db.execute(
                    "SELECT count(*), coalesce(sum(scope=?),0) FROM jobs WHERE state!='done'",
                    (req.scope,),
                ).fetchone()
                if count >= self.total_cap or scoped >= self.scope_cap:
                    raise QueueFull("inbox capacity reached; sync token unchanged")
                txn = hashlib.sha256(json.dumps([self.account, req.event_id, "reply-v1"]).encode()).hexdigest()
                self.db.execute(
                    "INSERT INTO jobs(event_id,room_id,sender,scope,body,digest,state,txn_id,attachment,reply_attachment) "
                    "VALUES (?,?,?,?,?,?,'queued',?,?,?)",
                    (req.event_id, req.room_id, req.sender, req.scope, req.body, digest, txn, req.attachment, req.reply_attachment),
                )
            if next_token is not None:
                self.db.execute("INSERT OR REPLACE INTO meta VALUES ('sync_token',?)", (next_token,))

    def _known_digest(self, event_id: str) -> str | None:
        """Digest of a stored or pruned job (#1959), or None for an unseen event."""
        for table in ("jobs", "pruned_jobs"):
            row = self.db.execute(f"SELECT digest FROM {table} WHERE event_id=?", (event_id,)).fetchone()
            if row:
                return str(row[0])
        return None

    def job_exists(self, event_id: str) -> bool:
        return self._known_digest(event_id) is not None

    def pending_before(self, event_id: str) -> int:
        """Real (non-notice) undelivered jobs of the same scope queued earlier."""
        row = self.db.execute(
            "SELECT COUNT(*) FROM jobs q WHERE q.scope=(SELECT scope FROM jobs WHERE event_id=?) "
            "AND q.state!='done' AND q.seq<(SELECT seq FROM jobs WHERE event_id=?) "
            "AND q.event_id NOT LIKE '$notice-%'",
            (event_id, event_id),
        ).fetchone()
        return int(row[0]) if row else 0

    def claim(self) -> dict[str, Any] | None:
        with self.db:
            row = self.db.execute(
                "SELECT * FROM jobs q WHERE state='queued' AND NOT EXISTS "
                "(SELECT 1 FROM jobs p WHERE p.scope=q.scope AND p.seq<q.seq AND p.state!='done') "
                "ORDER BY seq LIMIT 1"
            ).fetchone()
            if row:
                self.db.execute("UPDATE jobs SET state='running' WHERE event_id=?", (row["event_id"],))
        return dict(row) if row else None

    def finish(self, event_id: str, reply: str, session_id: str | None = None) -> None:
        """Record a confirmed result. An empty reply completes the job without delivery."""
        if not isinstance(reply, str):
            raise ValueError("invalid text")
        deliver = bool(reply.strip())
        if deliver:
            reply = stored_reply(reply)
        if session_id is not None:
            bounded_text(session_id, 255)
        with self.db:
            row = self.db.execute("SELECT scope,state FROM jobs WHERE event_id=?", (event_id,)).fetchone()
            if row is None or row["state"] != "running":
                raise ValueError("only running work can finish")
            # The attachment carries the media decryption key; drop it once the
            # turn has a result (the digest still pins the event identity).
            self.db.execute(
                "UPDATE jobs SET state=?,reply=?,attachment=NULL,reply_attachment=NULL,done_at=? WHERE event_id=?",
                ("ready" if deliver else "done", reply, None if deliver else time.time(), event_id),
            )
            if session_id is not None:
                self.db.execute("INSERT OR REPLACE INTO sessions VALUES (?,?)", (row["scope"], session_id))

    def session(self, scope: str) -> str | None:
        row = self.db.execute("SELECT session_id FROM sessions WHERE scope=?", (scope,)).fetchone()
        return row[0] if row else None

    def outbox(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.execute("SELECT * FROM jobs WHERE state='ready' ORDER BY seq")]

    def delivered(self, event_id: str) -> None:
        with self.db:
            changed = self.db.execute(
                "UPDATE jobs SET state='done',done_at=? WHERE event_id=? AND state='ready'", (time.time(), event_id)
            ).rowcount
            if changed != 1:
                raise ValueError("only a pending reply can be acknowledged")

    def self_job(self, room_id: str, sender: str, body: str, *, key: str) -> str:
        """Queue work the frontend gives *itself* on behalf of ``sender`` (#1895 PR-A2).

        A self-job is an ordinary queued job — same scope serialisation, caps,
        claim/finish/uncertain lifecycle and room sink — whose event id is
        ``$self-…`` so the runner can tell it from a Matrix message. Idempotent
        on ``key``: re-queuing the same key with the same body is a no-op, a
        different body is an identity conflict.
        """
        bounded_text(body, MAX_TEXT_BYTES)
        if not identifier(sender, "@") or not identifier(room_id, "!"):
            raise ValueError("invalid self-job route")
        event = "$self-" + hashlib.sha256(json.dumps([self.account, room_id, sender, key]).encode()).hexdigest()[:40]
        scope = scope_of(self.account, room_id, sender)
        digest = hashlib.sha256(json.dumps([room_id, sender, body]).encode()).hexdigest()
        txn = hashlib.sha256(json.dumps([self.account, event, "reply-v1"]).encode()).hexdigest()
        with self.db:
            old = self._known_digest(event)
            if old is not None:
                if old != digest:
                    raise SafetyStop("self-job-identity-conflict")
                return event
            count, scoped = self.db.execute(
                "SELECT count(*), coalesce(sum(scope=?),0) FROM jobs WHERE state!='done'", (scope,)
            ).fetchone()
            if count >= self.total_cap or scoped >= self.scope_cap:
                raise QueueFull("inbox capacity reached")
            self.db.execute(
                "INSERT INTO jobs(event_id,room_id,sender,scope,body,digest,state,txn_id) "
                "VALUES (?,?,?,?,?,?,'queued',?)",
                (event, room_id, sender, scope, body, digest, txn),
            )
        return event

    def uncertain(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.execute("SELECT * FROM jobs WHERE state='uncertain' ORDER BY seq")]

    def resolve_uncertain(self, event_id: str, reply: str) -> None:
        """Operator reconciliation result; never rerun an uncertain operation."""
        bounded_text(reply, MAX_REPLY_BYTES)
        with self.db:
            changed = self.db.execute(
                "UPDATE jobs SET state='ready',reply=?,attachment=NULL,reply_attachment=NULL WHERE event_id=? AND state='uncertain'",
                (reply, event_id),
            ).rowcount
            if changed != 1:
                raise ValueError("no uncertain work to resolve")


class MatrixStore(Store):
    """Store plus sync replay, chunked-delivery progress, control dedup and operator audit."""

    def __init__(self, directory: Path | str, account: str) -> None:
        self.directory = Path(directory)
        super().__init__(directory, account)
        try:
            self.db.executescript(_MATRIX_SCHEMA)
            with self.db:
                self.db.execute("DELETE FROM answered_turns")
            self._settle_held_files()
            self._cleanup_voice_replies()
        except BaseException:
            self.close()
            raise

    # -- held outbound files (#2001) ------------------------------------------

    def hold_file(self, parent: str, req: Request, key: str, payload: str) -> None:
        """Hold one outbound file until ``parent``'s answer is recorded; idempotent per key."""
        bounded_text(payload, 4096)
        with self.db:
            self._insert_held(parent, req, key, payload)

    def _insert_held(self, parent: str, req: Request, key: str, payload: str) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO held_files(parent,key,room_id,sender,scope,payload) VALUES (?,?,?,?,?,?)",
            (parent, key, req.room_id, req.sender, req.scope, payload),
        )

    def file_for_turn(self, parent: str, req: Request, key: str, payload: str) -> str:
        """File one outbound file by ``parent``'s state now; ``held``, ``queued`` or ``discarded`` (#2257).

        For a file that may arrive *after* its turn (a voice reply
        synthesized outside it). A running parent holds it as
        :meth:`hold_file` does, so :meth:`finish` releases it; a parent whose
        answer :meth:`finish` recorded (pending or delivered) queues it at
        once behind that answer; any other parent — uncertain, resolved by an
        interrupt notice or operator ack, unknown — discards it, and the
        caller removes the file. Deciding and writing in one transaction of
        this single-process store (``inbox.lock``), whose methods run
        synchronously on the event loop, means :meth:`finish` and its
        ``_release_files`` cannot run in between, so no held row outlives an
        already-finished parent.
        """
        bounded_text(payload, 4096)
        with self.db:
            row = self.db.execute("SELECT state FROM jobs WHERE event_id=?", (parent,)).fetchone()
            state = row["state"] if row is not None else None
            if state == "running":
                self._insert_held(parent, req, key, payload)
                return "held"
            answered = self.db.execute("SELECT 1 FROM answered_turns WHERE event_id=?", (parent,)).fetchone()
            if state in ("ready", "done") and answered is not None:
                # Same identity a released held file gets, so the key stays
                # idempotent across both paths (a repeat is not re-queued).
                event = "$file-" + hashlib.sha256(json.dumps([parent, key]).encode()).hexdigest()
                if self._known_digest(event) is None:
                    self._insert_ready_row(
                        Request(parent, req.room_id, req.sender, FILE_JOB_BODY, req.scope),
                        key, payload, prefix="$file-", body=FILE_JOB_BODY,
                    )
                return "queued"
            return "discarded"

    def _release_files(self, parent: str) -> int:
        rows = self.db.execute(
            "SELECT * FROM held_files WHERE parent=? ORDER BY seq", (parent,)
        ).fetchall()
        for row in rows:
            req = Request(parent, row["room_id"], row["sender"], FILE_JOB_BODY, row["scope"])
            self.file_job(req, row["key"], row["payload"])
        with self.db:
            self.db.execute("DELETE FROM held_files WHERE parent=?", (parent,))
        return len(rows)

    def _discard_files(self, parent: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM held_files WHERE parent=?", (parent,))
        self._cleanup_voice_replies()

    def _cleanup_voice_replies(self) -> None:
        """Keep speech referenced by held/ready files; remove settled and crash orphans."""
        from telegram_bot.core.matrix.voice import REPLY_DIRNAME, cleanup_replies, reply_name

        if not (self.directory / REPLY_DIRNAME).exists():
            return
        rows = self.db.execute(
            "SELECT payload FROM held_files UNION ALL "
            "SELECT reply FROM jobs WHERE state='ready' AND body=?", (FILE_JOB_BODY,)
        )
        retained = {name for row in rows if (name := reply_name(row[0])) is not None}
        cleanup_replies(self.directory, retained)

    def delivered(self, event_id: str) -> None:
        row = self.db.execute("SELECT body FROM jobs WHERE event_id=?", (event_id,)).fetchone()
        super().delivered(event_id)
        if row is not None and row[0] == FILE_JOB_BODY:
            self._cleanup_voice_replies()

    def _settle_held_files(self) -> None:
        """After a crash: release files of answered turns, drop the rest (never re-run a turn)."""
        parents = [row[0] for row in self.db.execute("SELECT DISTINCT parent FROM held_files")]
        for parent in parents:
            row = self.db.execute("SELECT state FROM jobs WHERE event_id=?", (parent,)).fetchone()
            if row is not None and row["state"] in ("ready", "done"):
                self._release_files(parent)
            elif row is None or row["state"] != "running":
                self._discard_files(parent)

    def finish(self, event_id: str, reply: str, session_id: str | None = None) -> None:
        super().finish(event_id, reply, session_id)
        now = time.time()
        with self.db:
            # #2257: a file filed after this turn may follow its answer.
            self.db.execute("DELETE FROM answered_turns WHERE at<?", (now - ANSWERED_TURN_TTL_S,))
            self.db.execute("INSERT OR REPLACE INTO answered_turns VALUES (?,?)", (event_id, now))
        # After the answer row exists, so a released file sorts behind it.
        self._release_files(event_id)

    def resolve_uncertain(self, event_id: str, reply: str) -> None:
        super().resolve_uncertain(event_id, reply)
        # A cancelled, timed-out or interrupted turn sends none of its files.
        self._discard_files(event_id)

    # -- operator block -------------------------------------------------------

    def block(self) -> dict[str, Any] | None:
        """Describe uncertain work that pauses the transport, without message bodies, or None."""
        jobs = self.uncertain()
        if not jobs:
            return None
        scopes = sorted({row["scope"] for row in jobs})
        turns = [{"turn_id": turn_id(row["event_id"]), "scope": row["scope"], "room_id": row["room_id"]} for row in jobs]
        return {"blocked_scopes": scopes, "uncertain_scopes": scopes, "uncertain_turns": turns}

    def unblock(self, scope: str, reason: str, actor: str) -> dict[str, Any]:
        """Operator decision: acknowledge every uncertain job of one scope and audit who/when/why.

        Like ``/ack``, this records the reconciliation as a reply and never
        re-runs the work.
        """
        if not isinstance(scope, str) or not SCOPE_PATTERN.fullmatch(scope):
            raise ValueError("invalid-scope")
        bounded_text(reason, 1024)
        bounded_text(actor, 255)
        before = self.block()
        if before is None:
            raise ValueError("no-block")
        if scope not in before["blocked_scopes"]:
            raise ValueError("scope-not-blocked")
        at = time.time()
        cleared = [row["event_id"] for row in self.uncertain() if row["scope"] == scope]
        with self.db:
            for event_id in cleared:
                self.db.execute(
                    "UPDATE jobs SET state='ready',reply=?,attachment=NULL,reply_attachment=NULL WHERE event_id=? AND state='uncertain'",
                    (OPERATOR_ACK_TEXT, event_id),
                )
                # An interrupted turn sends none of its held files (#2001).
                self.db.execute("DELETE FROM held_files WHERE parent=?", (event_id,))
            seq = self.db.execute(
                "INSERT INTO operator_audit(at,actor,action,scope,reason,before) VALUES (?,?,?,?,?,?)",
                (at, actor, "unblock", scope, reason, json.dumps(before)),
            ).lastrowid
        return {
            "cleared": cleared,
            "scope": scope,
            "actor": actor,
            "at": at,
            "audit_seq": seq,
            "before": before,
        }

    def repin(self, config: Mapping[str, Any], reason: str, actor: str) -> dict[str, Any]:
        """Operator decision: adopt the edited config's trust pins and audit who/when/why (#1958).

        ``config`` is the already edited configuration. Only the trust pins
        (:data:`REPIN_KEYS`) may differ from the saved policy; any other
        difference would reroute saved jobs and is refused, as is a no-op.
        The new ``meta.policy`` and the ``operator_audit`` row are written in
        one transaction. The audit keeps device ids and short key
        fingerprints only (see :func:`pin_summary`).
        """
        bounded_text(reason, 1024)
        bounded_text(actor, 255)
        config = validate_config(dict(config))
        if config["account"] != self.account:
            raise ValueError("account-mismatch")
        new = saved_policy(config)
        saved = self.get_meta("policy")
        if not isinstance(saved, dict):
            raise ValueError("no-saved-policy")
        old = upgrade_saved_policy(saved)
        fixed = sorted(key for key in set(old) | set(new) if key not in REPIN_KEYS and old.get(key) != new.get(key))
        if fixed:
            raise ValueError("not-a-pin-change: " + ",".join(fixed))
        changed = [key for key in REPIN_KEYS if old.get(key) != new.get(key)]
        if not changed:
            raise ValueError("no-pin-change")
        record = {"changed": changed, "before": pin_summary(old), "after": pin_summary(new)}
        at = time.time()
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('policy',?)", (json.dumps(new),))
            seq = self.db.execute(
                "INSERT INTO operator_audit(at,actor,action,scope,reason,before) VALUES (?,?,?,?,?,?)",
                (at, actor, "repin", "policy", reason, json.dumps(record, sort_keys=True)),
            ).lastrowid
        return {"actor": actor, "at": at, "audit_seq": seq, **record}

    def audit(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.execute("SELECT * FROM operator_audit ORDER BY seq")]

    # -- meta -----------------------------------------------------------------

    def get_meta(self, key: str) -> Any:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def set_meta(self, key: str, value: Any) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, json.dumps(value)))

    def storage_gate(self) -> None:
        assert self.directory_fd is not None
        fs = os.fstatvfs(self.directory_fd)
        size = os.stat("inbox.sqlite3", dir_fd=self.directory_fd, follow_symlinks=False).st_size
        if fs.f_bavail * fs.f_frsize < 268_435_456 or size > 134_217_728:
            raise SafetyStop("pilot-storage-limit")

    def prune(self, *, now: float | None = None, after: float = PRUNE_AFTER_S) -> int:
        """Replace 'done' jobs finished more than ``after`` seconds ago by tombstones (#1959).

        Only completed rows go: queued, running, uncertain and ready work is
        never touched. The tombstone keeps the event id, digest and sent event
        id, so a replayed sync, a re-queued self-job or notice key and a
        status-message lookup behave exactly as with the full row. Their
        delivery bookkeeping goes with them. Freed pages are reused by SQLite,
        which stops the file growing; it is not VACUUMed. Returns the number
        of rows pruned.
        """
        cutoff = (time.time() if now is None else now) - after
        old = "SELECT event_id FROM jobs WHERE state='done' AND done_at IS NOT NULL AND done_at<?"
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO pruned_jobs(event_id,digest,sent_event,done_at) "
                "SELECT event_id,digest,sent_event,done_at FROM jobs WHERE event_id IN (" + old + ")",
                (cutoff,),
            )
            for table in ("deliveries", "delivery_failures", "delivery_failure_notices"):
                self.db.execute(f"DELETE FROM {table} WHERE event_id IN (" + old + ")", (cutoff,))
            return int(self.db.execute("DELETE FROM jobs WHERE event_id IN (" + old + ")", (cutoff,)).rowcount)

    # -- sync replay ----------------------------------------------------------

    def stage_sync(self, raw: Any) -> None:
        if self.get_meta("pending_sync") is not None:
            raise SafetyStop("pending-sync-not-finished")
        if not isinstance(raw, dict):
            raise SafetyStop("invalid-sync")
        bounded_text(raw.get("next_batch"), 4096)
        if len(json.dumps(raw).encode()) > 4_194_304:
            raise SafetyStop("sync-too-large")
        self.set_meta("pending_sync", raw)

    def commit_sync(self, token: str) -> None:
        pending = self.get_meta("pending_sync")
        if not pending or pending.get("next_batch") != token:
            raise SafetyStop("sync-identity-mismatch")
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('sync_token',?)", (token,))
            self.db.execute("UPDATE meta SET value='null' WHERE key='pending_sync'")

    # -- controls, notices, deliveries ---------------------------------------

    def seen_control(self, req: Request, *, record: bool = True) -> bool:
        digest = hashlib.sha256(json.dumps([req.room_id, req.sender, req.body]).encode()).hexdigest()
        with self.db:
            row = self.db.execute("SELECT digest FROM controls WHERE event_id=?", (req.event_id,)).fetchone()
            if row:
                if row[0] != digest:
                    raise SafetyStop("control-identity-conflict")
                return True
            if record:
                self.db.execute("INSERT INTO controls VALUES (?,?)", (req.event_id, digest))
        return False

    def has_notice(self, event_id: str, key: str) -> bool:
        """Whether :meth:`notice` already queued ``key`` for ``event_id``."""
        event = "$notice-" + hashlib.sha256(json.dumps([event_id, key]).encode()).hexdigest()
        return self.job_exists(event)

    def notice(self, req: Request, key: str, text: str, *, msgtype: str = "m.text") -> str:
        """Queue a durable, idempotent notice for ``req``'s room; returns its outbox event id.

        ``msgtype="m.notice"`` (#2088) marks the row so the sender delivers it
        as an ``m.notice`` (see :func:`outbox_msgtype`).
        """
        bounded_text(text, MAX_REPLY_BYTES)
        if msgtype == "m.text":
            body = NOTICE_JOB_BODY
        elif msgtype == "m.notice":
            body = QUIET_NOTICE_JOB_BODY
        else:
            raise ValueError("unsupported-msgtype")
        return self._ready_row(req, key, text, prefix="$notice-", body=body)

    def file_job(self, req: Request, key: str, payload: str) -> str:
        """Queue one outbound file (#2001) as a durable, idempotent outbox row.

        ``payload`` is the JSON the transport's file delivery reads (path, name,
        size); the row rides the same ``ready`` → ``done`` lifecycle and seq
        ordering as replies, so a file follows the answer that named it.
        """
        bounded_text(payload, 4096)
        return self._ready_row(req, key, payload, prefix="$file-", body=FILE_JOB_BODY)

    def _ready_row(self, req: Request, key: str, reply: str, *, prefix: str, body: str) -> str:
        with self.db:
            return self._insert_ready_row(req, key, reply, prefix=prefix, body=body)

    def _insert_ready_row(self, req: Request, key: str, reply: str, *, prefix: str, body: str) -> str:
        """:meth:`_ready_row` inside the caller's transaction."""
        event = prefix + hashlib.sha256(json.dumps([req.event_id, key]).encode()).hexdigest()
        txn = hashlib.sha256(json.dumps([self.account, event, "reply-v1"]).encode()).hexdigest()
        digest = hashlib.sha256(reply.encode()).hexdigest()
        old = self._known_digest(event)
        if old is not None:
            if old != digest:
                raise SafetyStop("notice-identity-conflict")
            return event
        self.db.execute(
            "INSERT INTO jobs(event_id,room_id,sender,scope,body,digest,state,reply,txn_id) "
            "VALUES (?,?,?,?,?,?,'ready',?,?)",
            (event, req.room_id, req.sender, req.scope, body, digest, reply, txn),
        )
        return event

    def delivered_parts(self, event: str) -> int:
        row = self.db.execute("SELECT part FROM deliveries WHERE event_id=?", (event,)).fetchone()
        return int(row[0]) if row else 0

    def mark_part(self, event: str, part: int, sent_event: str | None = None) -> None:
        """Advance ``event``'s delivered part count; remember the first sent event id.

        ``sent_event`` (#2088) is recorded in the same transaction as the part
        acknowledgement and only while the row has none yet, so the row keeps
        the id of the event that starts it. A crash before this commit resends
        the part under the same transaction id, which the homeserver answers
        with the same event id.
        """
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO deliveries VALUES (?,?)", (event, part))
            if sent_event:
                self.db.execute(
                    "UPDATE jobs SET sent_event=? WHERE event_id=? AND sent_event IS NULL",
                    (bounded_text(sent_event, 255), event),
                )

    def sent_event(self, event: str) -> tuple[str | None, str | None]:
        """``(state, matrix event id)`` of one outbox row; ``(None, None)`` if unknown (#2088)."""
        row = self.db.execute("SELECT state,sent_event FROM jobs WHERE event_id=?", (event,)).fetchone()
        if row is None:
            # A pruned row (#1959) was 'done'; its tombstone keeps the event id.
            row = self.db.execute(
                "SELECT 'done' AS state,sent_event FROM pruned_jobs WHERE event_id=?", (event,)
            ).fetchone()
        if row is None:
            return None, None
        return str(row["state"]), (str(row["sent_event"]) if row["sent_event"] else None)

    def skip_part(self, event: str, index: int, status: int, errcode: str) -> None:
        """Record part ``index`` (0-based) as rejected and move past it in one transaction."""
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO delivery_failures VALUES (?,?,?,?,?)",
                (event, index, int(status), str(errcode or "")[:64], time.time()),
            )
            self.db.execute("INSERT OR REPLACE INTO deliveries VALUES (?,?)", (event, index + 1))

    def failed_parts(self, event: str) -> list[dict[str, Any]]:
        """Body-free records of the rejected parts of one outbox row."""
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT part,status,errcode,at FROM delivery_failures WHERE event_id=? ORDER BY part", (event,)
            )
        ]

    def is_failure_notice(self, event: str) -> bool:
        return (
            self.db.execute("SELECT 1 FROM delivery_failure_notices WHERE event_id=?", (event,)).fetchone()
            is not None
        )

    def failure_notice(self, req: Request, text: str) -> str:
        """Queue the one undelivered-parts notice for ``req``'s row (idempotent)."""
        event = self.notice(req, "delivery-failed", text)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO delivery_failure_notices VALUES (?,?)", (event, req.event_id))
        return event

    def uncertain_job(self, event: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE jobs SET state='uncertain',attachment=NULL,reply_attachment=NULL WHERE event_id=? AND state='running'", (event,)
            )
