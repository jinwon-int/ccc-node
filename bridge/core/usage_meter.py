"""Durable node-local model-usage metering and budget caps (#388).

Records body-free spend counters (tokens and request counts — never prompts,
responses, or credentials) per KST day × provider × mode, where mode is
``interactive`` (an ordinary conversation turn), ``autonomous`` or
``autonomous_recovery`` (background spend such as distill extraction), or
``autonomous_continuation`` (a continuation turn the bridge started). A
configurable per-provider daily token budget adds a warn threshold (early
alarm) and an enforce threshold that is evaluated against and blocks
**autonomous** and recovery spend only: that work asks the meter before it
starts. Interactive and continuation turns never ask, so they remain recorded
but never consume that allowance or get blocked.

The meter itself must never take down the conversation path: persistence
failures degrade to in-memory counting with a logged warning, and alert-sink
failures are swallowed.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import secrets
import tempfile
import threading
import time
from typing import Literal

from .usage import UsageSnapshot
from telegram_bot.utils.secure_fs import (
    SecureFsError, ensure_private_directory, open_lock_descriptor, read_owner_only_bytes,
)

logger = logging.getLogger(__name__)

MODE_INTERACTIVE = "interactive"
MODE_AUTONOMOUS = "autonomous"
MODE_RECOVERY = "autonomous_recovery"
# A conversation turn the bridge starts by itself: the next continuation bundle
# and, on Telegram, the resume after an external wait (the room frontends meter
# that resume as interactive). It carries the whole context, so one turn can
# record tens of millions of tokens, and it never asks the cap (#3319).
MODE_CONTINUATION = "autonomous_continuation"
_MODES = (MODE_INTERACTIVE, MODE_AUTONOMOUS, MODE_RECOVERY, MODE_CONTINUATION)
# The daily autonomous cap counts exactly the spend that asks it first.
# Counting spend it cannot stop would only block the work that does ask.
_CAPPED_MODES = (MODE_AUTONOMOUS, MODE_RECOVERY)
# Continuation counters are stored beside ``days``, not in it. A bridge without
# this mode treats an unknown mode in ``days`` as damage: it then neither saves
# its own counters nor admits autonomous work, until someone repairs the file.
# That bridge can be a second one on the same node that has not restarted yet,
# or a rollback. It ignores this key and drops it on its next write.
_CONTINUATION_DAYS_KEY = "continuation_days"
# day -> provider -> mode -> counter key -> count
_DayCounters = dict[str, dict[str, dict[str, dict[str, int]]]]

# KST day buckets match the repo-wide reporting convention (fixed offset, no
# DST, deterministic in tests).
_KST = timezone(timedelta(hours=9))

_PROVIDER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_MAX_COUNT = 10**12
_DEFAULT_RETENTION_DAYS = 35
_COUNTER_KEYS = ("input_tokens", "output_tokens", "requests")

# Rolling-window event ring for quota-style displays (e.g. Kimi Code's 5-hour
# rolling window). Body-free entries ``[ts, provider, mode, requests, tokens]``;
# best-effort telemetry, never billing-relevant, so a failed save may drop
# recent events (unlike the durable daily counters).
_MAX_EVENTS = 1024
_EVENT_RETENTION_SECONDS = 26 * 3600
DEFAULT_ROLLING_WINDOW_SECONDS = 5 * 3600

BudgetState = Literal["ok", "warn", "blocked"]
AlertKind = Literal["warn", "enforce"]
_AUTONOMOUS_ALERT_MARKERS = {
    "warn": "autonomous_warn",
    "enforce": "autonomous_enforce",
}


@dataclass(frozen=True, slots=True)
class BudgetDecision:
    """Body-free outcome of a budget check for one provider's current day."""

    provider: str
    day: str
    state: BudgetState
    allowed: bool
    used_tokens: int
    budget_tokens: int

    def reason(self) -> str:
        if self.budget_tokens <= 0:
            return f"{self.provider} daily autonomous token budget disabled"
        return (
            f"{self.provider} autonomous used {self.used_tokens} of "
            f"{self.budget_tokens} budget tokens on {self.day} ({self.state})"
        )


@dataclass(frozen=True, slots=True)
class UsageReservation:
    """Opaque handle for one admitted (or rejected) autonomous reservation.

    It pins the accounting day and the exact charged dimensions at admission
    time, so a later refund always unwinds the same bucket even across a
    KST midnight rollover.
    """

    provider: str
    day: str
    input_tokens: int
    output_tokens: int
    requests: int
    decision: BudgetDecision
    # Opaque ID of the persisted reservation record; empty for blocked
    # reservations and for handles constructed outside the meter, both of
    # which refund as no-ops.
    reservation_id: str = ""

    @property
    def allowed(self) -> bool:
        return self.decision.allowed

    @property
    def state(self) -> BudgetState:
        return self.decision.state

    def reason(self) -> str:
        return self.decision.reason()


@dataclass(frozen=True, slots=True)
class UsageAlert:
    """One first-time budget threshold crossing for a provider-day."""

    provider: str
    day: str
    kind: AlertKind
    used_tokens: int
    budget_tokens: int

    def render(self) -> str:
        percent = min(999, round(self.used_tokens * 100 / self.budget_tokens))
        marker = "🛑 enforce" if self.kind == "enforce" else "⚠️ warn"
        detail = (
            "autonomous spend is now blocked"
            if self.kind == "enforce"
            else "approaching the daily cap"
        )
        return (
            f"{marker}: {self.provider} autonomous used {self.used_tokens} of "
            f"{self.budget_tokens} daily autonomous budget tokens ({percent}%) "
            f"on {self.day} — {detail}"
        )


def _rolling_label(seconds: int) -> str:
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def _mode_total(label: str, counters: Mapping[str, int]) -> str:
    tokens = counters["input_tokens"] + counters["output_tokens"]
    return f"{label} {tokens} tok/{counters['requests']} req"


def _clamped_count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, min(value, _MAX_COUNT))


class UsageMeter:
    """Durable daily usage counters with warn/enforce token budgets."""

    def __init__(
        self,
        path: Path,
        *,
        budgets: Mapping[str, int] | None = None,
        warn_percent: int = 80,
        alert_sink: Callable[[str], None] | None = None,
        retention_days: int = _DEFAULT_RETENTION_DAYS,
        clock: Callable[[], float] = time.time,
        recovery_reserve_percent: int = 0,
    ) -> None:
        if not (1 <= warn_percent <= 99):
            raise ValueError("warn_percent must be within [1, 99]")
        if retention_days <= 0:
            raise ValueError("retention_days must be positive")
        if type(recovery_reserve_percent) is not int or not 0 <= recovery_reserve_percent <= 50:
            raise ValueError("recovery reserve must be within [0, 50]")
        self._recovery_percent = recovery_reserve_percent
        self._path = Path(path)
        self._warn_percent = warn_percent
        self._alert_sink = alert_sink
        self._retention_days = retention_days
        self._clock = clock
        # Thread lock for in-process atomicity; every mutation additionally
        # takes an exclusive interprocess file lock and re-reads the on-disk
        # state before applying its delta, so overlapping meter instances or
        # bridge processes merge spend instead of last-writer-wins losing it.
        self._lock = threading.Lock()
        self._lock_path = self._path.with_name(self._path.name + ".lock")
        self._flock_warned = False
        self._admission_safe = True
        self._storage_safe = True
        # Signed counter deltas applied since the last successful save
        # (day -> provider -> mode -> key). While non-empty, every locked
        # mutation reloads the authoritative on-disk state and replays these
        # on top, so a transient save failure neither loses our spend nor
        # clobbers spend other writers persisted meanwhile.
        self._pending_deltas: dict[str, dict[str, dict[str, dict[str, int]]]] = {}
        # Durable open-reservation records (id -> day/provider/dimensions) and
        # their unpersisted create/consume ops, replayed like counter deltas.
        self._reservations: dict[str, dict] = {}
        self._pending_reservation_ops: dict[str, dict | None] = {}
        self._budgets: dict[str, int] = {}
        for provider, budget in dict(budgets or {}).items():
            self._validate_provider(provider)
            self._budgets[provider] = _clamped_count(budget)
        # Cumulative per-thread baselines for delta-based provider counters.
        self._thread_baselines: dict[str, tuple[int, int]] = {}
        self._days: dict[str, dict[str, dict[str, dict[str, int]]]] = {}
        self._alerted: dict[str, dict[str, list[str]]] = {}
        self._events: list[list] = []
        self._load()

    # -- persistence ---------------------------------------------------------

    def _load(self) -> None:
        try:
            self._path.lstat()  # Read-only composition must not create directories.
            ensure_private_directory(self._path.parent)
            payload, _ = read_owner_only_bytes(self._path, max_bytes=32 * 1024 * 1024)
            raw = json.loads(payload)
        except FileNotFoundError:
            return
        except (OSError, UnicodeDecodeError, ValueError, SecureFsError):
            self._admission_safe = False
            self._storage_safe = False
            logger.warning(
                "Usage meter state at %s is unreadable; starting from empty counters",
                self._path,
            )
            return
        if not isinstance(raw, Mapping):
            self._admission_safe = False
            self._storage_safe = False
            return
        self._storage_safe = self._valid_financial_state(raw)
        self._admission_safe = self._admission_safe and self._storage_safe
        self._load_days(raw.get("days"))
        self._load_days(raw.get(_CONTINUATION_DAYS_KEY), accepted=(MODE_CONTINUATION,))
        self._load_alerted(raw.get("alerted"))
        self._load_reservations(raw.get("reservations"))
        self._load_events(raw.get("events"))

    @staticmethod
    def _valid_counters(value: object) -> bool:
        return isinstance(value, dict) and all(
            type(value.get(key)) is int and 0 <= value[key] <= _MAX_COUNT
            for key in _COUNTER_KEYS
        )

    @classmethod
    def _valid_modes(cls, providers: object) -> bool:
        if not isinstance(providers, dict):
            return False
        for provider, modes in providers.items():
            if not isinstance(provider, str) or not _PROVIDER_RE.fullmatch(provider) or not isinstance(modes, dict):
                return False
            if any(mode not in _MODES or not cls._valid_counters(counts) for mode, counts in modes.items()):
                return False
        return True

    @classmethod
    def _valid_financial_state(cls, raw: Mapping) -> bool:
        days, reservations = raw.get("days"), raw.get("reservations", {})
        if raw.get("version", 1) != 1 or not isinstance(days, dict) or not isinstance(reservations, dict):
            return False
        if any(not cls._is_day_key(day) or not cls._valid_modes(providers) for day, providers in days.items()):
            return False
        for ident, record in reservations.items():
            if not isinstance(ident, str) or not ident or not cls._valid_counters(record):
                return False
            if not cls._is_day_key(record.get("day")) or not _PROVIDER_RE.fullmatch(str(record.get("provider", ""))):
                return False
            if record.get("mode", MODE_AUTONOMOUS) not in _CAPPED_MODES:
                return False
        return True

    def _load_events(self, events: object) -> None:
        if not isinstance(events, list):
            return
        now = self._clock()
        cutoff = now - _EVENT_RETENTION_SECONDS
        for entry in tuple(events)[-_MAX_EVENTS:]:
            if not isinstance(entry, (list, tuple)) or len(entry) != 5:
                continue
            ts, provider, mode, requests, tokens = entry
            if (
                isinstance(ts, bool)
                or not isinstance(ts, (int, float))
                or ts < cutoff
                or ts > now + 300
            ):
                continue
            if not isinstance(provider, str) or not _PROVIDER_RE.match(provider):
                continue
            if mode not in _MODES:
                continue
            self._events.append(
                [
                    float(ts),
                    provider,
                    mode,
                    _clamped_count(requests),
                    _clamped_count(tokens),
                ]
            )

    def _load_reservations(self, reservations: object) -> None:
        if not isinstance(reservations, Mapping):
            return
        for reservation_id, record in tuple(reservations.items())[:512]:
            if not isinstance(reservation_id, str) or not reservation_id:
                continue
            if not isinstance(record, Mapping):
                continue
            day = record.get("day")
            provider = record.get("provider")
            if not self._is_day_key(day):
                continue
            if not isinstance(provider, str) or not _PROVIDER_RE.match(provider):
                continue
            self._reservations[reservation_id] = {
                "day": day,
                "provider": provider,
                "mode": MODE_RECOVERY if record.get("mode") == MODE_RECOVERY else MODE_AUTONOMOUS,
                **{key: _clamped_count(record.get(key)) for key in _COUNTER_KEYS},
            }

    def _load_days(self, days: object, *, accepted: tuple[str, ...] = _MODES) -> None:
        if not isinstance(days, Mapping):
            return
        for day, providers in days.items():
            if not self._is_day_key(day) or not isinstance(providers, Mapping):
                continue
            for provider, modes in providers.items():
                if not isinstance(provider, str) or not _PROVIDER_RE.match(provider):
                    continue
                if not isinstance(modes, Mapping):
                    continue
                for mode, counters in modes.items():
                    if mode not in accepted or not isinstance(counters, Mapping):
                        continue
                    bucket = self._bucket(day, provider, mode)
                    for key in _COUNTER_KEYS:
                        bucket[key] = _clamped_count(counters.get(key))

    def _load_alerted(self, alerted: object) -> None:
        if not isinstance(alerted, Mapping):
            return
        for day, providers in alerted.items():
            if not self._is_day_key(day) or not isinstance(providers, Mapping):
                continue
            for provider, kinds in providers.items():
                if not isinstance(provider, str) or not _PROVIDER_RE.match(provider):
                    continue
                if not isinstance(kinds, list):
                    continue
                safe_kinds = [
                    kind
                    for kind in kinds
                    if kind
                    in (
                        "warn",
                        "enforce",
                        "autonomous_warn",
                        "autonomous_enforce",
                    )
                ]
                if safe_kinds:
                    self._alerted.setdefault(day, {})[provider] = safe_kinds

    def _stored_days(self) -> tuple[_DayCounters, _DayCounters]:
        """Split the counters into ``days`` and the continuation map beside it."""

        days: _DayCounters = {}
        continuation: _DayCounters = {}
        for day, providers in self._days.items():
            for provider, modes in providers.items():
                for mode, counters in modes.items():
                    target = continuation if mode == MODE_CONTINUATION else days
                    target.setdefault(day, {}).setdefault(provider, {})[mode] = counters
        return days, continuation

    def _save(self) -> None:
        if not self._storage_safe or not self._admission_safe:
            logger.warning("Usage meter state or lock is unsafe; preserving disk state and pending telemetry")
            return
        days, continuation_days = self._stored_days()
        payload = json.dumps(
            {
                "version": 1,
                "days": days,
                _CONTINUATION_DAYS_KEY: continuation_days,
                "alerted": self._alerted,
                "reservations": self._reservations,
                "events": self._events,
            },
            ensure_ascii=True,
            sort_keys=True,
        )
        try:
            ensure_private_directory(self._path.parent)
            if self._path.is_symlink():
                raise OSError("unsafe usage state destination")
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{self._path.name}.", dir=str(self._path.parent)
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                os.chmod(tmp_name, 0o600)
                os.replace(tmp_name, self._path)
                self._pending_deltas.clear()
                self._pending_reservation_ops.clear()
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except (OSError, SecureFsError):
            logger.warning(
                "Usage meter state could not be persisted to %s; keeping "
                "in-memory counters",
                self._path,
            )

    @contextmanager
    def _locked_state(self, *, save: bool = True, require_safe: bool = False) -> Iterator[None]:
        """Hold the thread + interprocess lock around one reload/apply/write.

        The on-disk state is authoritative: it is re-read under the lock so
        the caller's delta lands on top of every other writer's spend. If the
        lock file cannot be used the meter degrades to thread-only locking
        (logged once) rather than breaking the turn.
        """

        with self._lock:
            self._admission_safe = True
            self._storage_safe = True
            handle = None
            try:
                ensure_private_directory(self._path.parent)
                fd = open_lock_descriptor(self._lock_path)
                handle = os.fdopen(fd, "r+b")
                fcntl.flock(handle, fcntl.LOCK_EX)
            except (OSError, SecureFsError):
                self._admission_safe = False
                if handle is not None:
                    handle.close()
                    handle = None
                if not self._flock_warned:
                    self._flock_warned = True
                    logger.warning(
                        "Usage meter interprocess lock unavailable at %s; "
                        "falling back to thread-level locking only",
                        self._lock_path,
                    )
            try:
                self._days.clear()
                self._alerted.clear()
                self._reservations.clear()
                self._events.clear()
                self._load()
                self._replay_pending_deltas()
                yield
                if save and (not require_safe or self._admission_safe):
                    self._save()
            finally:
                if handle is not None:
                    handle.close()

    # -- helpers -------------------------------------------------------------

    def _note_pending_delta(
        self, day: str, provider: str, mode: str, changes: Mapping[str, int], sign: int
    ) -> None:
        bucket = (
            self._pending_deltas.setdefault(day, {})
            .setdefault(provider, {})
            .setdefault(mode, {key: 0 for key in _COUNTER_KEYS})
        )
        for key, value in changes.items():
            bucket[key] += sign * value

    def _replay_pending_deltas(self) -> None:
        for day, providers in self._pending_deltas.items():
            for provider, modes in providers.items():
                for mode, changes in modes.items():
                    bucket = self._bucket(day, provider, mode)
                    for key, value in changes.items():
                        bucket[key] = max(0, min(bucket[key] + value, _MAX_COUNT))
        for reservation_id, record in self._pending_reservation_ops.items():
            if record is not None and "settlement" in record:
                consumed = self._reservations.pop(reservation_id, None)
                if consumed is not None:
                    self._replace_reserved_counts(consumed, record["settlement"])
            elif record is None:
                # Unpersisted refund: replay it only by consuming the
                # authoritative record. If another process already consumed
                # it (and persisted that), the record is absent and nothing
                # is subtracted — the refund must never apply twice.
                consumed = self._reservations.pop(reservation_id, None)
                if consumed is not None:
                    bucket = self._bucket(
                        str(consumed["day"]), str(consumed["provider"]), consumed.get("mode", MODE_AUTONOMOUS)
                    )
                    for key in _COUNTER_KEYS:
                        bucket[key] = max(
                            0, bucket[key] - _clamped_count(consumed.get(key))
                        )
            else:
                self._reservations[reservation_id] = dict(record)

    @staticmethod
    def _is_day_key(value: object) -> bool:
        return isinstance(value, str) and bool(re.match(r"^\d{4}-\d{2}-\d{2}$", value))

    @staticmethod
    def _validate_provider(provider: str) -> None:
        if not isinstance(provider, str) or not _PROVIDER_RE.match(provider):
            raise ValueError(f"invalid provider label: {provider!r}")

    def current_day(self) -> str:
        return datetime.fromtimestamp(self._clock(), tz=_KST).strftime("%Y-%m-%d")

    def _bucket(self, day: str, provider: str, mode: str) -> dict[str, int]:
        return (
            self._days.setdefault(day, {})
            .setdefault(provider, {})
            .setdefault(mode, {key: 0 for key in _COUNTER_KEYS})
        )

    def _prune(self, today: str) -> None:
        horizon = datetime.strptime(today, "%Y-%m-%d").replace(tzinfo=_KST) - timedelta(
            days=self._retention_days
        )
        for store in (self._days, self._alerted):
            for day in [key for key in store if key < horizon.strftime("%Y-%m-%d")]:
                del store[day]

    def used_tokens(self, provider: str, day: str | None = None) -> int:
        """Total input+output tokens recorded for one provider on one day."""

        target_day = day or self.current_day()
        providers = self._days.get(target_day, {})
        modes = providers.get(provider, {})
        return sum(
            _clamped_count(counters.get("input_tokens"))
            + _clamped_count(counters.get("output_tokens"))
            for counters in modes.values()
        )

    def _autonomous_used_tokens(self, provider: str, day: str) -> int:
        """Input+output tokens charged to one provider's autonomous allowance."""

        return sum(self._mode_used_tokens(provider, day, mode) for mode in _CAPPED_MODES)

    def _mode_used_tokens(self, provider: str, day: str, mode: str) -> int:
        counters = self._days.get(day, {}).get(provider, {}).get(mode, {})
        return _clamped_count(counters.get("input_tokens")) + _clamped_count(
            counters.get("output_tokens")
        )

    def period_usage(self, *, days: int = 7) -> dict[str, dict[str, int]]:
        """Body-free per-provider totals across the trailing ``days`` buckets.

        Complements rolling_usage (sub-day event ring) with the durable daily
        counters so week-scale quota windows can be estimated locally.
        """

        if days <= 0:
            raise ValueError("days must be positive")
        today = datetime.strptime(self.current_day(), "%Y-%m-%d").replace(tzinfo=_KST)
        totals: dict[str, dict[str, int]] = {}
        for offset in range(days):
            day = (today - timedelta(days=offset)).strftime("%Y-%m-%d")
            for provider, modes in self._days.get(day, {}).items():
                bucket = totals.setdefault(provider, {"requests": 0, "tokens": 0})
                for counters in modes.values():
                    bucket["requests"] += _clamped_count(counters.get("requests"))
                    bucket["tokens"] += _clamped_count(
                        counters.get("input_tokens")
                    ) + _clamped_count(counters.get("output_tokens"))
        return totals

    # -- recording -----------------------------------------------------------

    def record(
        self,
        provider: str,
        mode: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        requests: int = 0,
    ) -> tuple[UsageAlert, ...]:
        """Add one body-free usage record and return new threshold alerts."""

        self._validate_provider(provider)
        if mode not in _MODES:
            raise ValueError(f"invalid usage mode: {mode!r}")
        added = {
            "input_tokens": _clamped_count(input_tokens),
            "output_tokens": _clamped_count(output_tokens),
            "requests": _clamped_count(requests),
        }
        if not any(added.values()):
            return ()
        with self._locked_state():
            alerts = self._apply_record(provider, mode, added, self.current_day())
            self._append_event(provider, mode, added)
        for alert in alerts:
            self._emit(alert)
        return alerts

    def _append_event(self, provider: str, mode: str, added: Mapping[str, int]) -> None:
        """Append one rolling-window event under the meter lock (caller holds it)."""

        now = self._clock()
        tokens = added["input_tokens"] + added["output_tokens"]
        self._events.append([now, provider, mode, added["requests"], tokens])
        cutoff = now - _EVENT_RETENTION_SECONDS
        self._events = [event for event in self._events if event[0] >= cutoff][
            -_MAX_EVENTS:
        ]

    def rolling_usage(
        self, *, window_seconds: int = DEFAULT_ROLLING_WINDOW_SECONDS
    ) -> dict[str, dict[str, int]]:
        """Body-free per-provider totals over the trailing window.

        This is a local estimate from bridge-side turn records, not the
        provider's own quota accounting (which some providers, e.g. Kimi
        Code, do not expose over their API at all).
        """

        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        cutoff = self._clock() - window_seconds
        totals: dict[str, dict[str, int]] = {}
        for ts, provider, _mode, requests, tokens in self._events:
            if ts < cutoff:
                continue
            bucket = totals.setdefault(provider, {"requests": 0, "tokens": 0})
            bucket["requests"] += requests
            bucket["tokens"] += tokens
        return totals

    def _apply_record(
        self, provider: str, mode: str, added: Mapping[str, int], day: str
    ) -> tuple[UsageAlert, ...]:
        """Apply one pre-validated record to ``day`` under the meter lock."""

        if not any(added.values()):
            return ()
        bucket = self._bucket(day, provider, mode)
        for key, value in added.items():
            bucket[key] = min(bucket[key] + value, _MAX_COUNT)
        self._note_pending_delta(day, provider, mode, added, 1)
        alerts = self._collect_alerts(provider, day) if mode in _CAPPED_MODES else ()
        self._prune(day)
        return alerts

    def reserve_autonomous_spend(
        self,
        provider: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        requests: int = 0,
        purpose: Literal["routine", "recovery"] = "routine",
    ) -> UsageReservation:
        """Atomically admit-and-charge one autonomous attempt, prospectively.

        Admission requires the *whole* requested reservation to fit under the
        provider's daily cap (``used + reservation <= budget``), and the
        admission check and the charge happen under one lock (thread and
        interprocess) against freshly re-read on-disk state, pinned to one
        accounting day. Concurrent attempts cannot jointly overrun the cap, a
        single oversized attempt is rejected outright (a blocked reservation
        charges nothing), and the returned handle carries the captured day
        and exact dimensions so a refund always unwinds the same bucket.
        Callers must size the budget to fit at least one maximal attempt, or
        such work stays deferred by design.
        """

        self._validate_provider(provider)
        if purpose not in ("routine", "recovery"):
            raise ValueError("invalid autonomous purpose")
        mode = MODE_RECOVERY if purpose == "recovery" else MODE_AUTONOMOUS
        added = {
            "input_tokens": _clamped_count(input_tokens),
            "output_tokens": _clamped_count(output_tokens),
            "requests": _clamped_count(requests),
        }
        reserved_tokens = added["input_tokens"] + added["output_tokens"]
        with self._locked_state(require_safe=True):
            day = self.current_day()
            budget = self._budgets.get(provider, 0)
            used = self._autonomous_used_tokens(provider, day)
            recovery_limit = budget * self._recovery_percent // 100
            purpose_limit = recovery_limit if purpose == "recovery" else budget - recovery_limit
            purpose_used = self._mode_used_tokens(provider, day, mode)
            if (not self._admission_safe or (purpose == "recovery" and recovery_limit <= 0)
                    or (budget > 0 and (used + reserved_tokens > budget
                        or purpose_used + reserved_tokens > purpose_limit))):
                decision = BudgetDecision(provider, day, "blocked", False, used, budget)
                return UsageReservation(
                    provider, day, added["input_tokens"], added["output_tokens"],
                    added["requests"], decision,
                )
            alerts = self._apply_record(provider, mode, added, day)
            state: BudgetState = "ok"
            if budget > 0 and used >= self._warn_threshold(budget):
                state = "warn"
            decision = BudgetDecision(provider, day, state, True, used, budget)
            reservation_id = secrets.token_hex(16)
            record = {"day": day, "provider": provider, "mode": mode, **added}
            self._reservations[reservation_id] = record
            self._reservations = dict(tuple(self._reservations.items())[-512:])
            self._pending_reservation_ops[reservation_id] = dict(record)
        for alert in alerts:
            self._emit(alert)
        if reservation_id in self._pending_reservation_ops:
            # An admission must be visible to the other channel before the
            # caller starts spending. Interactive telemetry still degrades
            # gracefully; autonomous work waits for durable state recovery.
            decision = BudgetDecision(provider, day, "blocked", False, used, budget)
        return UsageReservation(
            provider, day, added["input_tokens"], added["output_tokens"],
            added["requests"], decision, reservation_id,
        )

    def refund_reservation(self, reservation: UsageReservation) -> None:
        """Unwind one admitted reservation whose attempt never started.

        Only for the caller that just reserved and then lost the work (for
        example a distill claim race or an already-finished job): the
        persisted record's authoritative dimensions are subtracted from its
        own accounting day, clamped at zero, and the record is consumed
        atomically exactly once: duplicate, forged, or caller-mutated handles
        refund nothing, and a refund after midnight cannot touch another
        day's spend. Blocked reservations charged nothing and refund as a
        no-op. Alerts already fired are intentionally not
        retracted, and crashes between reserve and refund leave the charge
        in place — both err toward over-counting, never under-counting.
        """

        if not reservation.allowed or not reservation.reservation_id:
            return
        with self._locked_state(require_safe=True):
            record = self._reservations.pop(reservation.reservation_id, None)
            if record is None:
                # Unknown, forged, or already-consumed handle: refunding it
                # must never erase real spend.
                logger.warning(
                    "Ignoring unknown or already-consumed usage reservation refund"
                )
                return
            self._pending_reservation_ops[reservation.reservation_id] = None
            day = str(record["day"])
            provider = str(record["provider"])
            bucket = self._bucket(day, provider, record.get("mode", MODE_AUTONOMOUS))
            # The subtraction is deliberately NOT a pending counter delta: if
            # this save fails, the consume op above replays the refund
            # conditionally on the authoritative record still existing, so a
            # refund another process persisted meanwhile is never reapplied.
            for key in _COUNTER_KEYS:
                bucket[key] = max(0, bucket[key] - _clamped_count(record.get(key)))

    def _replace_reserved_counts(self, record: dict, actual: Mapping[str, int]) -> None:
        bucket = self._bucket(str(record["day"]), str(record["provider"]), record.get("mode", MODE_AUTONOMOUS))
        for key in _COUNTER_KEYS:
            bucket[key] = min(_MAX_COUNT, max(0, bucket[key] - record[key]) + actual[key])

    def settle_reservation(
        self, reservation: UsageReservation, *, input_tokens: int,
        output_tokens: int, requests: int,
    ) -> bool:
        """Replace a reservation with trusted, out-of-band provider usage once.

        Unknown usage must never call this method. The authoritative record
        pins the original day and provider, including across midnight. A
        failed write replays only while that record still exists, so another
        process settling/refunding the handle cannot cause a second discount.
        Actual overages are recorded in full, even above the admission cap.
        """
        actual = dict(input_tokens=input_tokens, output_tokens=output_tokens, requests=requests)
        if any(type(v) is not int or not 0 <= v <= _MAX_COUNT for v in actual.values()) or requests < 1:
            raise ValueError("invalid trusted provider usage")
        if not reservation.allowed or not reservation.reservation_id:
            return False
        with self._locked_state(require_safe=True):
            record = self._reservations.pop(reservation.reservation_id, None)
            if record is None:
                return False
            self._replace_reserved_counts(record, actual)
            self._pending_reservation_ops[reservation.reservation_id] = {"settlement": actual}
            alerts = self._collect_alerts(str(record["provider"]), str(record["day"]))
        for alert in alerts:
            self._emit(alert)
        return True

    def record_codex_thread_usage(
        self,
        thread_id: str,
        previous: UsageSnapshot | None,
        current: UsageSnapshot,
    ) -> tuple[UsageAlert, ...]:
        """Record interactive Codex spend from cumulative per-thread totals.

        ``thread/tokenUsage/updated`` carries thread-lifetime totals, so the
        first observation of a thread (which may include history from before
        this process) only sets a baseline; later observations record the
        positive delta. A shrinking total re-baselines instead of recording.
        """

        if not thread_id:
            return ()
        current_totals = (
            _clamped_count(current.input_tokens),
            _clamped_count(current.output_tokens),
        )
        baseline = self._thread_baselines.get(thread_id)
        if baseline is None and previous is not None:
            baseline = (
                _clamped_count(previous.input_tokens),
                _clamped_count(previous.output_tokens),
            )
        self._thread_baselines[thread_id] = current_totals
        self._thread_baselines = dict(tuple(self._thread_baselines.items())[-256:])
        if baseline is None:
            return ()
        delta_input = current_totals[0] - baseline[0]
        delta_output = current_totals[1] - baseline[1]
        if delta_input < 0 or delta_output < 0:
            return ()
        return self.record(
            "codex",
            MODE_INTERACTIVE,
            input_tokens=delta_input,
            output_tokens=delta_output,
        )

    # -- budgets / alerts ------------------------------------------------------

    def _warn_threshold(self, budget: int) -> int:
        # Floor at one token so a tiny valid budget cannot warn at zero usage.
        return max(1, budget * self._warn_percent // 100)

    def _collect_alerts(self, provider: str, day: str) -> tuple[UsageAlert, ...]:
        budget = self._budgets.get(provider, 0)
        if budget <= 0:
            return ()
        used = self._autonomous_used_tokens(provider, day)
        fired = self._alerted.setdefault(day, {}).setdefault(provider, [])
        alerts: list[UsageAlert] = []
        warn_at = self._warn_threshold(budget)
        warn_marker = _AUTONOMOUS_ALERT_MARKERS["warn"]
        enforce_marker = _AUTONOMOUS_ALERT_MARKERS["enforce"]
        if used >= warn_at and warn_marker not in fired:
            fired.append(warn_marker)
            alerts.append(UsageAlert(provider, day, "warn", used, budget))
        if used >= budget and enforce_marker not in fired:
            fired.append(enforce_marker)
            alerts.append(UsageAlert(provider, day, "enforce", used, budget))
        return tuple(alerts)

    def _emit(self, alert: UsageAlert) -> None:
        message = alert.render()
        logger.warning("Usage budget alert: %s", message)
        if self._alert_sink is None:
            return
        try:
            self._alert_sink(message)
        except Exception:
            logger.exception("Usage alert sink failed; alert already logged")

    def check_autonomous_spend(self, provider: str) -> BudgetDecision:
        """Gate autonomous spend only; interactive turns are never blocked."""

        self._validate_provider(provider)
        with self._locked_state(save=False):
            day = self.current_day()
            budget = self._budgets.get(provider, 0)
            used = self._autonomous_used_tokens(provider, day)
            safe = self._admission_safe
        if not safe:
            return BudgetDecision(provider, day, "blocked", False, used, budget)
        if budget <= 0:
            return BudgetDecision(provider, day, "ok", True, used, budget)
        if used >= budget:
            return BudgetDecision(provider, day, "blocked", False, used, budget)
        if used >= self._warn_threshold(budget):
            return BudgetDecision(provider, day, "warn", True, used, budget)
        return BudgetDecision(provider, day, "ok", True, used, budget)

    # -- reporting -------------------------------------------------------------

    def render_report(
        self, *, days: int = 7, rolling_seconds: int = DEFAULT_ROLLING_WINDOW_SECONDS
    ) -> str:
        """Render a compact body-free usage summary for the last ``days``.

        ``rolling_seconds`` adds a per-provider trailing-window line (local
        estimate for providers with rolling quota windows, e.g. Kimi Code's
        5-hour window); pass 0 to omit it.
        """

        if days <= 0:
            raise ValueError("days must be positive")
        if rolling_seconds < 0:
            raise ValueError("rolling_seconds must not be negative")
        today = datetime.strptime(self.current_day(), "%Y-%m-%d").replace(tzinfo=_KST)
        window = [
            (today - timedelta(days=offset)).strftime("%Y-%m-%d")
            for offset in range(days)
        ]
        providers = sorted(
            {provider for day in window for provider in self._days.get(day, {})}
            | {provider for provider, budget in self._budgets.items() if budget > 0}
        )
        lines = [f"📊 Local usage meter (KST, last {days}d)"]
        if not providers:
            lines.append("no recorded usage")
            return "\n".join(lines)
        for provider in providers:
            totals = {mode: {key: 0 for key in _COUNTER_KEYS} for mode in _MODES}
            for day in window:
                modes = self._days.get(day, {}).get(provider, {})
                for mode in _MODES:
                    for key in _COUNTER_KEYS:
                        totals[mode][key] += _clamped_count(modes.get(mode, {}).get(key))
            today_key = window[0]
            decision = self.check_autonomous_spend(provider)
            autonomous = {key: totals[MODE_AUTONOMOUS][key] + totals[MODE_RECOVERY][key]
                          for key in _COUNTER_KEYS}
            parts = [
                f"{provider} · today {self.used_tokens(provider, today_key)} tok",
                f"{days}d {_mode_total('interactive', totals[MODE_INTERACTIVE])}",
                _mode_total("autonomous", autonomous),
            ]
            if any(totals[MODE_CONTINUATION].values()):
                parts.append(_mode_total("continuation", totals[MODE_CONTINUATION]))
            lines.append(" · ".join(parts))
            if rolling_seconds > 0:
                rolling = self.rolling_usage(window_seconds=rolling_seconds).get(
                    provider
                )
                if rolling is not None:
                    lines.append(
                        f"  last {_rolling_label(rolling_seconds)} (local): "
                        f"{rolling['requests']} req · {rolling['tokens']} tok"
                    )
            if decision.budget_tokens > 0:
                percent = min(
                    999, round(decision.used_tokens * 100 / decision.budget_tokens)
                )
                lines.append(
                    f"  autonomous budget "
                    f"{decision.used_tokens}/{decision.budget_tokens} tok "
                    f"({percent}%, {decision.state}; enforce blocks autonomous only)"
                )
        return "\n".join(lines)


__all__ = [
    "DEFAULT_ROLLING_WINDOW_SECONDS",
    "MODE_AUTONOMOUS",
    "MODE_CONTINUATION",
    "MODE_INTERACTIVE",
    "BudgetDecision",
    "UsageAlert",
    "UsageMeter",
    "UsageReservation",
]
