"""Durable external-wait registry for GitHub CI monitoring (#740).

Why this exists
---------------
When an agent promises "I will continue once CI finishes", nothing durable
used to back that promise: the turn ended, nobody watched GitHub, and the
conversation only resumed when the user spoke first. This module is the
small, typed foundation that makes the promise real:

- :class:`ExternalWaitRegistry` persists one record per wait (repo + PR +
  exact head SHA + terminal condition + conversation route) with the same
  durability contract as the task ledger (atomic writes + previous-good
  backup + fail-open).
- Terminal transitions are journaled in the record *before* any wake-up,
  so a bridge restart cannot lose or duplicate the pending wake
  (exactly-once equivalent).
- The active-turn helpers let a provider-neutral turn publish *which*
  conversation it is serving right now, so the agent-side CLI can bind a
  registration to the correct route without per-session env plumbing —
  fail-closed when the route is absent or ambiguous.

Body-free by contract: records never store prompts, tokens, or check logs.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, TypeVar

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX hosts keep the in-process lock only
    fcntl = None  # type: ignore[assignment]

from telegram_bot.utils.secure_fs import (
    SessionStoreDurabilityError,
    _atomic_write_bytes,
    _ensure_storage_directory,
)

logger = logging.getLogger(__name__)

SOURCE_GITHUB_PR_CHECKS = "github_pr_checks"
#: Merge-queue landing watch (#2118): a queued PR is dropped silently when its
#: speculative group run fails — no check rollup or PR state changes — so the
#: check-rollup source can never wake on it.
SOURCE_GITHUB_MERGE_QUEUE = "github_merge_queue"
#: A single GitHub Actions workflow run (#2590): a build, a release upload, a
#: dispatched job — anything the agent started and would otherwise watch with
#: an ad-hoc polling loop that ends with the turn. Keyed by run id, not PR.
SOURCE_GITHUB_ACTIONS_RUN = "github_actions_run"
#: A run-in-background task of the conversation's own provider session
#: (#2605, the #2081 §3 follow-up). Nothing polls it: the harness continues
#: the session itself when the task ends, and the bridge's task tracker
#: (``claude_session_task_tracking``) closes the record from that frame. The
#: registry entry only carries the agent's label and deadline so the route's
#: status message can name the work; a finish never journals a wake.
SOURCE_LOCAL_TASK = "local_task"
#: A detached systemd transient unit (#2605 layer 3, the
#: ``bridge-safe-detached-run`` recipe): the job appends ``EXIT=<n>`` to its
#: log when it ends. The monitor polls that marker locally — no GitHub, no
#: provider session — and wakes the conversation like a CI wait would, which
#: is the point: this is the one background path that survives a bridge
#: restart, and nothing else continues the conversation for it.
SOURCE_DETACHED_JOB = "detached_job"
SOURCES = frozenset(
    {
        SOURCE_GITHUB_PR_CHECKS,
        SOURCE_GITHUB_MERGE_QUEUE,
        SOURCE_GITHUB_ACTIONS_RUN,
        SOURCE_LOCAL_TASK,
        SOURCE_DETACHED_JOB,
    }
)
#: Sources the monitor never asks a transport about.
UNPOLLED_SOURCES = frozenset({SOURCE_LOCAL_TASK})

#: Non-terminal registry state.
STATE_MONITORING = "monitoring"

#: Terminal statuses (also the normalized check-rollups a monitor may report).
TERMINAL_SUCCESS = "success"
TERMINAL_FAILURE = "failure"
TERMINAL_CANCELLED = "cancelled"
#: The registered head SHA no longer matches the PR head — a newer push makes
#: the watched CI run meaningless for the promised next step.
TERMINAL_SUPERSEDED = "superseded"
#: GitHub transport could not be read after bounded retries (auth, rate
#: limit, malformed payload) — fail-closed, owner is told.
TERMINAL_MONITOR_ERROR = "monitor-error"
TERMINAL_EXPIRED = "expired"
TERMINAL_OWNER_CANCEL = "owner-cancel"
#: Merge-queue outcomes (#2118).
TERMINAL_MERGED = "merged"
TERMINAL_EVICTED = "evicted"
TERMINAL_CLOSED = "closed"
#: A local-task watch whose provider session went away before the task
#: reported a terminal frame (#2605): the outcome is unknown, not failed.
TERMINAL_LOST = "lost"

TERMINAL_STATUSES = frozenset(
    {
        TERMINAL_SUCCESS,
        TERMINAL_FAILURE,
        TERMINAL_CANCELLED,
        TERMINAL_SUPERSEDED,
        TERMINAL_MONITOR_ERROR,
        TERMINAL_EXPIRED,
        TERMINAL_OWNER_CANCEL,
        TERMINAL_MERGED,
        TERMINAL_EVICTED,
        TERMINAL_CLOSED,
        TERMINAL_LOST,
    }
)

#: Terminal records stay visible to /waits for this long, then are pruned.
TERMINAL_RETENTION_SECONDS = 24 * 60 * 60
#: Give up delivering a wake after this many attempts (Telegram outages must
#: not pin a record forever; the wait itself already terminated).
MAX_WAKE_ATTEMPTS = 10
#: Delay before retrying a wake whose notification did not land: doubles from
#: the base up to the cap (#2740). The monitor drains wakes on every 5 s tick,
#: so without a delay the ten attempts above were spent in under a minute and
#: a one-minute network outage silently dropped the wake. With it they span
#: about 36 minutes (5+10+…+640+900 s).
WAKE_RETRY_BASE_SECONDS = 5.0
WAKE_RETRY_MAX_DELAY_SECONDS = 900.0
#: ``wake.skip_reason`` recorded when delivery gave up (unless the wake already
#: carried one): the owner was never told and nothing continued.
SKIP_NOTIFY_FAILED = "notify_failed"
#: ``wake.state`` while the continuation turn runs (#2740). Journaled after
#: the notification landed and before the resumer is awaited, so a bridge that
#: dies mid-turn leaves this state rather than ``pending``: ``pending`` would
#: make the next process send the same notice and run the same continuation a
#: second time.
WAKE_STATE_RESUMING = "resuming"
#: ``wake.skip_reason`` for a continuation that started but whose process
#: ended before the turn reported back (#2740). It is not re-run; it surfaces
#: as a dropped promise so the owner can check what the turn got done.
SKIP_RESUME_INTERRUPTED = "resume_interrupted"
#: An active-turn route entry older than this is stale. Turns clear their
#: entry on exit; the TTL is only a crash backstop.
ACTIVE_ROUTE_TTL_SECONDS = 6 * 60 * 60

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
#: Same bound as the task tracker's id filter: opaque, body-free, ≤256 chars.
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,255}$")
#: systemd unit names as the detached-run skill picks them (``--unit <job>``).
_UNIT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,200}$")
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_MAX_SUMMARY_CHARS = 200
_MAX_RUN_LABEL_CHARS = 80
#: Live run status kept on an Actions-run record for display only (#2590).
_RUN_STATUS_RE = re.compile(r"^[a-z_]{1,24}$")
#: Cross-process registry lock (#2730). A read-modify-write holds it for
#: milliseconds; the bound only keeps a stopped holder from wedging the bridge.
_FILE_LOCK_TIMEOUT_SECONDS = 5.0
_FILE_LOCK_POLL_SECONDS = 0.02

#: ``acknowledge`` outcomes (#2730).
# The registry file: wait id -> its record (JSON object).
_Records = Dict[str, Dict[str, Any]]

ACK_ACKED = "acked"
ACK_ALREADY = "already-acked"
ACK_NOT_FOUND = "not-found"
ACK_MONITORING = "monitoring"
ACK_WAKE_PENDING = "wake-pending"
ACK_NO_WAKE = "no-wake"
ACK_ERROR = "registry-error"


@contextlib.contextmanager
def _registry_file_lock(path: Path) -> Iterator[bool]:
    """Exclusive ``flock`` on ``<registry>.lock`` shared by every process (#2730).

    The in-process ``threading.Lock`` only serialized one registry object, yet
    the bridge builds several objects for the same file and the agent-side CLI
    writes from its own process: two read-modify-writes could interleave and
    the later ``os.replace`` silently dropped the earlier change. Yields
    whether the lock is held; on timeout or a lock-file error it proceeds
    unlocked (the registry's fail-open contract) and logs once.
    """
    if fcntl is None:
        yield False
        return
    lock_path = path.with_name(path.name + ".lock")
    try:
        _ensure_storage_directory(lock_path.parent)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    except Exception as exc:  # noqa: BLE001 - lock setup must never break the fail-open write
        logger.warning("External-wait registry lock unavailable: %s", type(exc).__name__)
        yield False
        return
    locked = False
    try:
        deadline = time.monotonic() + _FILE_LOCK_TIMEOUT_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                pass
            except OSError as exc:
                logger.warning("External-wait registry lock failed: %s", type(exc).__name__)
                break
            if time.monotonic() >= deadline:
                logger.warning("External-wait registry lock timed out; writing unlocked")
                break
            time.sleep(_FILE_LOCK_POLL_SECONDS)
        yield locked
    finally:
        if locked:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


_T = TypeVar("_T")

class ExternalWaitValidationError(ValueError):
    """A registration field failed the bounded, body-free contract."""


def _utc_now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def validate_repo(repo: str) -> str:
    value = str(repo or "").strip()
    if not _REPO_RE.match(value):
        raise ExternalWaitValidationError("repo must look like 'owner/name'")
    return value


def validate_pr_number(pr_number: Any) -> int:
    try:
        value = int(pr_number)
    except (TypeError, ValueError):
        raise ExternalWaitValidationError("pr must be a positive integer")
    if value <= 0:
        raise ExternalWaitValidationError("pr must be a positive integer")
    return value


def validate_run_id(run_id: Any) -> int:
    """GitHub Actions run id (``databaseId``) — a positive integer (#2590)."""
    try:
        value = int(str(run_id).strip())
    except (TypeError, ValueError):
        raise ExternalWaitValidationError("run id must be a positive integer")
    if value <= 0 or value >= 10**15:
        raise ExternalWaitValidationError("run id must be a positive integer")
    return value


def validate_run_label(label: Optional[str]) -> str:
    """Bounded single-line workflow display name (may be empty, #2590)."""
    text = " ".join(str(label or "").split())[:_MAX_RUN_LABEL_CHARS]
    return text.strip()


def validate_task_id(task_id: Any) -> str:
    """One opaque background-task id (#2605); never a command or output body."""
    candidate = str(task_id or "").strip()
    if not _TASK_ID_RE.fullmatch(candidate):
        raise ExternalWaitValidationError("task id must be 1-256 chars of [A-Za-z0-9_.-]")
    return candidate


def validate_unit_name(unit: Any) -> str:
    """One systemd transient-unit name (#2605 layer 3); ``.service`` is stripped."""
    candidate = str(unit or "").strip()
    if candidate.endswith(".service"):
        candidate = candidate[: -len(".service")]
    if not _UNIT_RE.fullmatch(candidate):
        raise ExternalWaitValidationError("unit must be 1-200 chars of [A-Za-z0-9_.:@-]")
    return candidate


#: Which systemd manager owns a detached unit (#2728). ``user`` is a
#: ``systemd-run --user`` unit, invisible to the system manager.
UNIT_SCOPE_SYSTEM = "system"
UNIT_SCOPE_USER = "user"
_SCHEDULED_AT_MAX_CHARS = 80


def validate_unit_scope(scope: Any) -> str:
    """``system`` (default, also for None/empty) or ``user`` (#2728)."""
    candidate = str(scope or "").strip().lower() or UNIT_SCOPE_SYSTEM
    if candidate not in (UNIT_SCOPE_SYSTEM, UNIT_SCOPE_USER):
        raise ExternalWaitValidationError("scope must be 'system' or 'user'")
    return candidate


def validate_scheduled_at(scheduled_at: Any) -> str:
    """When a timer-launched job is due (#2728): free text, kept for display.

    A non-empty value marks the wait as *scheduled*: until its ``.timer`` is
    gone the job has simply not started. The text is never parsed — the timer
    unit is the source of truth — so any systemd calendar spec is accepted;
    whitespace is collapsed and the length is capped like the hooks-side
    registry does.
    """
    candidate = " ".join(str(scheduled_at or "").split())
    if len(candidate) > _SCHEDULED_AT_MAX_CHARS or any(ord(ch) < 32 for ch in candidate):
        raise ExternalWaitValidationError(
            f"scheduled_at must be at most {_SCHEDULED_AT_MAX_CHARS} printable characters"
        )
    return candidate


def detached_liveness_fields(unit_scope: Any, scheduled_at: Any) -> Dict[str, Any]:
    """Record fields saying how to tell a detached unit is alive (#2728).

    ``scope`` only for a user unit and ``scheduled_at`` only when given, so a
    plain registration keeps the record shape it had before.
    """
    fields: Dict[str, Any] = {}
    if validate_unit_scope(unit_scope) == UNIT_SCOPE_USER:
        fields["scope"] = UNIT_SCOPE_USER
    scheduled_text = validate_scheduled_at(scheduled_at)
    if scheduled_text:
        fields["scheduled_at"] = scheduled_text
    return fields


def _no_resume_fields(source: str, no_resume: bool) -> Dict[str, Any]:
    """``{"no_resume": True}`` for a GitHub wait that must not resume (#3247).

    Local tasks never resume and detached jobs have their own notify-only
    mode, so the flag is refused there instead of being silently ignored.
    """
    if not no_resume:
        return {}
    if source in (SOURCE_LOCAL_TASK, SOURCE_DETACHED_JOB):
        raise ExternalWaitValidationError("no_resume applies to GitHub waits only")
    return {"no_resume": True}


def _adopt_missing_summary(rec: Dict[str, Any], summary: str, no_resume: bool) -> None:
    """Fill in the next step of an open wait that was armed without one (#3247).

    Registering the same wait again used to return its id unchanged, so a
    wait armed with no summary could not be mended. A recorded promise is
    never rewritten; adopting one without ``no_resume`` lets the wait resume.
    """
    if not summary or str(rec.get("summary") or "").strip():
        return
    rec["summary"] = summary
    if not no_resume:
        rec.pop("no_resume", None)
    rec["updated_at"] = _utc_now_iso()


def _adopt_notify_only(rec: Dict[str, Any], requested: bool, now: float, timeout_seconds: float) -> None:
    """An open wait registered again with a budget the conversation cannot wait on (#3079).

    The caller is told "notify-only", so the open wait must become one: before
    this the old record stayed wake-capable and kept its ⏳ line. Idempotent.
    """
    if not requested or rec.get("notify_only"):
        return
    rec["notify_only"] = True
    rec["notify_only_since"] = now
    rec["expires_epoch"] = now + max(60.0, float(timeout_seconds))
    rec["updated_at"] = _utc_now_iso()


def _adopt_liveness_fields(rec: Dict[str, Any], fields: Dict[str, Any]) -> None:
    """Give an open wait the liveness fields a repeated registration carries (#2728)."""
    if fields:
        # Without them the open wait would keep asking the wrong manager, or
        # only the ``.service``, and still go lost.
        rec.update(fields)
        rec["updated_at"] = _utc_now_iso()


def validate_log_offset(log_offset: Any) -> int:
    """A detached wait's marker baseline (#2740): a non-negative byte count, None = 0."""
    if log_offset is None:
        return 0
    try:
        offset = int(log_offset)
    except (TypeError, ValueError):
        raise ExternalWaitValidationError("log_offset must be a non-negative integer") from None
    if isinstance(log_offset, bool) or offset < 0:
        raise ExternalWaitValidationError("log_offset must be a non-negative integer")
    return offset


def validate_log_path(log_path: Any) -> str:
    """An absolute, normalized log path with no ``..`` segments (#2605 layer 3).

    Only the path travels: the monitor reads the file's ``EXIT=`` tail and
    nothing else, and the resume prompt names the path so the agent can read
    the log itself — never its content.
    """
    raw = str(log_path or "").strip()
    if not raw or len(raw) > 1024:
        raise ExternalWaitValidationError("log path is required (absolute, at most 1024 chars)")
    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded) or ".." in expanded.split(os.sep) or "\x00" in expanded:
        raise ExternalWaitValidationError("log path must be absolute without '..' segments")
    return os.path.normpath(expanded)


def validate_head_sha(head_sha: str) -> str:
    value = str(head_sha or "").strip().lower()
    if not _SHA_RE.match(value):
        raise ExternalWaitValidationError("head SHA must be 7-40 hex chars")
    return value


def validate_summary(summary: Optional[str]) -> str:
    """Bounded, single-line, body-free next-action summary (may be empty)."""
    text = " ".join(str(summary or "").split())[:_MAX_SUMMARY_CHARS]
    return text.strip()


def default_registry_path(home: Path) -> Path:
    return Path(home) / "waits.json"


def default_active_turns_path(home: Path) -> Path:
    return Path(home) / "active-turns.json"


_DETAIL_KEY_RE = re.compile(r"^[a-z_]{1,32}$")
_DETAIL_TEXT_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}$")


def _same_route(rec: Dict[str, Any], user_id: int, chat_id: int) -> bool:
    try:
        return int(rec.get("user_id")) == int(user_id) and int(rec.get("chat_id")) == int(chat_id)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False


def _bounded_detail(detail: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Keep only short identifier-shaped values (ids, reason codes)."""
    out: Dict[str, Any] = {}
    for key, value in (detail or {}).items():
        if not isinstance(key, str) or not _DETAIL_KEY_RE.match(key) or len(out) >= 4:
            continue
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and 0 <= value < 10**15:
            out[key] = value
        elif isinstance(value, str) and _DETAIL_TEXT_RE.match(value):
            out[key] = value
    return out


class ExternalWaitRegistry:
    """Small durable registry of external waits (task-ledger durability).

    Only monitoring records and recently terminal ones are kept; wake
    delivery is journaled on the record so restart recovery is a drain, not
    a guess. All methods are fail-open and idempotent. Time is injectable so
    retention/reaping never mixes wall-clock with a caller's test clock.
    """

    def __init__(self, path: Path, *, clock: Callable[[], float] = lambda: time.time()) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self._clock = clock
        # Exact bytes of the last payload this process wrote; reused as the
        # previous-good backup source (see TaskLedger._write).
        self._last_payload: Optional[bytes] = None

    @property
    def _backup_path(self) -> Path:
        return self._path.with_name(self._path.name + ".bak")

    # --- persistence (mirrors TaskLedger) -------------------------------------
    def _read_path(self, path: Path) -> Optional[Dict[str, Dict[str, Any]]]:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except Exception as exc:  # pragma: no cover - deliberately fail-open
            logger.warning("External-wait registry read failed: %s", type(exc).__name__)
            return None
        try:
            data = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None
        return {k: v for k, v in data.items() if isinstance(v, dict)}

    def _read(self) -> Dict[str, Dict[str, Any]]:
        primary = self._read_path(self._path)
        if primary is not None:
            return primary
        backup = self._read_path(self._backup_path)
        if backup is not None:
            logger.warning("External-wait registry recovered from previous-good backup")
            return backup
        return {}

    def _write(self, records: Dict[str, Dict[str, Any]]) -> None:
        payload = json.dumps(records, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            if self._path.exists():
                previous = self._last_payload
                if previous is None:
                    previous = self._path.read_bytes()
                    if previous.strip():
                        json.loads(previous)
                    else:
                        previous = b""
                if previous.strip():
                    _atomic_write_bytes(self._backup_path, previous)
        except Exception:
            pass
        try:
            _atomic_write_bytes(self._path, payload)
        except SessionStoreDurabilityError:
            logger.warning("External-wait registry dir-fsync unconfirmed; state written")
        self._last_payload = payload

    def _mutate(self, fn: Callable[[_Records], _T]) -> Optional[_T]:
        with self._lock, _registry_file_lock(self._path):
            try:
                records = self._read()
                result = fn(records)
                self._write(records)
                return result
            except Exception as exc:  # pragma: no cover - deliberately fail-open
                logger.warning("External-wait registry update failed: %s", type(exc).__name__)
                return None

    @staticmethod
    def _prune(records: Dict[str, Dict[str, Any]], *, now: float) -> None:
        cutoff = now - TERMINAL_RETENTION_SECONDS
        for wait_id in list(records.keys()):
            rec = records[wait_id]
            if rec.get("state") != STATE_MONITORING:
                completed = float(rec.get("completed_epoch") or 0)
                if completed and completed < cutoff:
                    records.pop(wait_id, None)

    # --- lifecycle -------------------------------------------------------------
    def register(
        self,
        *,
        repo: str,
        pr_number: Any,
        head_sha: str,
        user_id: int,
        chat_id: int,
        session_id: Optional[str],
        summary: Optional[str],
        timeout_seconds: float,
        poll_interval_seconds: float,
        now: Optional[float] = None,
        source: str = SOURCE_GITHUB_PR_CHECKS,
        run_id: Any = None,
        run_label: Optional[str] = None,
        run_number: Any = None,
        task_id: Any = None,
        unit: Any = None,
        log_path: Any = None,
        notify_only: bool = False,
        log_offset: Any = None,
        unit_scope: Any = None,
        scheduled_at: Any = None,
        no_resume: bool = False,
    ) -> Optional[str]:  # None when the fail-open registry write failed
        """Register one wait; returns its id (idempotent per natural key).

        ``no_resume`` (#3247, GitHub sources) records a wait whose terminal
        result is announced to the conversation but never resumes it: the
        agent said up front that nothing continues automatically. Stored as
        ``no_resume: true`` only when set, so other records keep their shape.

        ``unit_scope`` and ``scheduled_at`` (#2728, detached jobs) tell the
        monitor which systemd manager owns the unit and that a ``.timer``
        launches it, so an armed timer or a ``--user`` unit counts as alive.
        Stored as ``scope`` (only when ``user``) and ``scheduled_at`` (only
        when given), the hooks-side registry's field names; a record without
        them is judged exactly as before. Registering an open wait again with
        either one updates that wait instead of being ignored.

        ``log_offset`` (#2740, detached jobs) is the log size below which an
        ``EXIT=`` marker belongs to an earlier run of the same unit and log;
        the monitor only accepts markers written after it.

        ``notify_only`` (#2636, detached jobs) records a watch that never
        wakes the conversation and never shows on the ⏳ status line: its
        outcome is delivered to the owner as one notice instead.

        An Actions-run wait (#2590) is keyed by ``run_id`` instead of a PR:
        ``pr_number`` is stored as ``None`` and ``head_sha`` is optional
        (the run's head, kept for display and webhook acceleration).

        A local-task wait (#2605) is keyed by ``task_id``; ``repo`` is unused
        (stored empty) and the record is never due for polling — its
        ``next_poll_epoch`` is the deadline, so the monitor only ever sees it
        to expire it.
        """
        if source not in SOURCES:
            raise ExternalWaitValidationError(f"unknown wait source: {source}")
        extra: Dict[str, Any] = {}
        liveness: Dict[str, Any] = {}
        natural: tuple
        if source == SOURCE_LOCAL_TASK:
            repo = ""
            pr_number = None
            head_sha = ""
            task_id = validate_task_id(task_id)
            extra = {"task_id": task_id}
            natural = (source, task_id, int(user_id), int(chat_id))
        elif source == SOURCE_DETACHED_JOB:
            repo = ""
            pr_number = None
            head_sha = ""
            unit = validate_unit_name(unit)
            log_path = validate_log_path(log_path)
            extra = {"unit": unit, "log_path": log_path}
            if notify_only:
                extra["notify_only"] = True
            offset = validate_log_offset(log_offset)
            # Stored only when there is history to skip, so records without it
            # keep their pre-#2740 shape.
            extra.update({"log_offset": offset} if offset else {})
            liveness = detached_liveness_fields(unit_scope, scheduled_at)
            extra.update(liveness)
            natural = (source, unit, log_path, int(user_id), int(chat_id))
        elif source == SOURCE_GITHUB_ACTIONS_RUN:
            repo = validate_repo(repo)
            run_id = validate_run_id(run_id)
            pr_number = None
            head_sha = validate_head_sha(head_sha) if str(head_sha or "").strip() else ""
            try:
                number = int(run_number) if run_number is not None and str(run_number).strip() else None
            except (TypeError, ValueError):
                number = None
            extra = {
                "run_id": run_id,
                "run_label": validate_run_label(run_label),
                "run_number": number if number is not None and 0 < number < 10**9 else None,
                "run_status": None,
            }
            natural = (source, repo, run_id, int(user_id), int(chat_id))
        else:
            repo = validate_repo(repo)
            pr_number = validate_pr_number(pr_number)
            head_sha = validate_head_sha(head_sha)
            natural = (source, repo, pr_number, head_sha, int(user_id), int(chat_id))
        extra.update(_no_resume_fields(source, no_resume))
        summary = validate_summary(summary)
        now = self._clock() if now is None else float(now)

        def _natural_of(rec: Dict[str, Any]) -> tuple:
            if rec.get("source") == SOURCE_LOCAL_TASK:
                return (rec.get("source"), rec.get("task_id"), rec.get("user_id"), rec.get("chat_id"))
            if rec.get("source") == SOURCE_DETACHED_JOB:
                return (rec.get("source"), rec.get("unit"), rec.get("log_path"), rec.get("user_id"), rec.get("chat_id"))
            if rec.get("source") == SOURCE_GITHUB_ACTIONS_RUN:
                return (rec.get("source"), rec.get("repo"), rec.get("run_id"), rec.get("user_id"), rec.get("chat_id"))
            return (
                rec.get("source"),
                rec.get("repo"),
                rec.get("pr_number"),
                rec.get("head_sha"),
                rec.get("user_id"),
                rec.get("chat_id"),
            )

        def _do(records: _Records) -> str:
            self._prune(records, now=now)
            for wait_id, rec in records.items():
                if rec.get("state") != STATE_MONITORING:
                    continue
                if _natural_of(rec) == natural:
                    _adopt_liveness_fields(rec, liveness)
                    _adopt_notify_only(rec, notify_only, now, timeout_seconds)
                    _adopt_missing_summary(rec, summary, no_resume)
                    return wait_id
            wait_id = uuid.uuid4().hex[:12]
            records[wait_id] = {
                "wait_id": wait_id,
                "source": source,
                "repo": repo,
                "pr_number": pr_number,
                "head_sha": head_sha,
                "user_id": int(user_id),
                "chat_id": int(chat_id),
                "session_id": session_id or None,
                "summary": summary,
                "state": STATE_MONITORING,
                "created_at": _utc_now_iso(),
                "created_epoch": now,
                "updated_at": _utc_now_iso(),
                "expires_epoch": now + max(60.0, float(timeout_seconds)),
                # Unpolled sources surface to the monitor only at their deadline.
                "next_poll_epoch": (
                    now + max(60.0, float(timeout_seconds)) if source in UNPOLLED_SOURCES else now
                ),
                "poll_interval_seconds": max(5.0, float(poll_interval_seconds)),
                "terminal_status": None,
                "wake": None,
                **extra,
            }
            return wait_id

        return self._mutate(_do)

    def cancel(self, wait_id: str, *, now: Optional[float] = None) -> bool:
        """Owner cancellation; idempotent. Returns True when it transitioned."""

        def _do(records: _Records) -> bool:
            rec = records.get(wait_id)
            if rec is None or rec.get("state") != STATE_MONITORING:
                return False
            rec["state"] = TERMINAL_OWNER_CANCEL
            rec["terminal_status"] = TERMINAL_OWNER_CANCEL
            rec["completed_epoch"] = self._clock() if now is None else float(now)
            rec["updated_at"] = _utc_now_iso()
            return True

        return bool(self._mutate(_do))

    def reschedule(self, wait_id: str, *, next_poll_epoch: float, poll_interval_seconds: float) -> None:
        def _do(records: _Records) -> None:
            rec = records.get(wait_id)
            if rec is None or rec.get("state") != STATE_MONITORING:
                return
            rec["next_poll_epoch"] = float(next_poll_epoch)
            rec["poll_interval_seconds"] = max(5.0, float(poll_interval_seconds))
            rec["updated_at"] = _utc_now_iso()

        self._mutate(_do)

    def downgrade_to_notify_only(
        self,
        wait_id: str,
        *,
        now: Optional[float] = None,
        extend_seconds: float,
        poll_interval_seconds: float,
    ) -> bool:
        """Deadline reached while the detached unit is still alive (#2636).

        The watch is not over, it was under-estimated: keep polling (slowly,
        for ``extend_seconds`` more) but drop the conversation-facing side —
        no ⏳ line, and the eventual outcome is a notice, not a wake. Returns
        True on the monitoring → notify-only transition; idempotent.
        """

        def _do(records: _Records) -> bool:
            rec = records.get(wait_id)
            if rec is None or rec.get("state") != STATE_MONITORING or rec.get("notify_only"):
                return False
            now_value = self._clock() if now is None else float(now)
            rec["notify_only"] = True
            rec["notify_only_since"] = now_value
            rec["expires_epoch"] = now_value + max(60.0, float(extend_seconds))
            rec["poll_interval_seconds"] = max(5.0, float(poll_interval_seconds))
            rec["next_poll_epoch"] = now_value + rec["poll_interval_seconds"]
            rec["updated_at"] = _utc_now_iso()
            return True

        return bool(self._mutate(_do))

    def correct_head_sha(self, wait_id: str, full_sha: str) -> bool:
        """Heal a legacy short-SHA registration to the full 40-char head.

        Registration now normalizes short SHAs to the full head via ``gh``
        (#961), but records written before that fix may hold 7-39 hex chars
        that can never equal GitHub's 40-char ``headRefOid``. The monitor
        calls this when the live head *starts with* the recorded short form;
        a genuine head change still supersedes. Returns True only when the
        record was monitoring and actually healed.
        """
        full_sha = validate_head_sha(full_sha)
        if len(full_sha) != 40:
            return False

        def _do(records: _Records) -> bool:
            rec = records.get(wait_id)
            if rec is None or rec.get("state") != STATE_MONITORING:
                return False
            recorded = str(rec.get("head_sha") or "")
            if not recorded or len(recorded) >= 40 or not full_sha.startswith(recorded):
                return False
            rec["head_sha"] = full_sha
            rec["updated_at"] = _utc_now_iso()
            return True

        return bool(self._mutate(_do))

    def mark_delivery_failed(self, wait_id: str, reason: str) -> bool:
        """Record that an outbound send for this wait ultimately failed.

        The wake journal tracks the terminal *notification*; the continuation
        content is sent separately, and a raw-send failure there used to leave
        no durable trace — the owner simply never saw the message (2026-08-14:
        ``External-wait resume delivery failed: BadRequest``). Stamp the record
        so the silent-chat risk stays auditable and a later drain can see the
        send did not land.
        """

        def _do(records: _Records) -> bool:
            rec = records.get(wait_id)
            if rec is None:
                return False
            rec["delivery_failed"] = {
                "at": _utc_now_iso(),
                "reason": str(reason)[:64],
            }
            rec["updated_at"] = _utc_now_iso()
            return True

        return bool(self._mutate(_do))

    def mark_queue_seen(self, wait_id: str) -> bool:
        """Remember a merge-queue wait's PR was observed in the queue (#2118).

        Leaving the queue only means eviction after the PR was seen in it;
        before that it may simply not be enqueued yet.
        """

        def _do(records: _Records) -> bool:
            rec = records.get(wait_id)
            if rec is None or rec.get("state") != STATE_MONITORING or rec.get("queue_seen"):
                return False
            rec["queue_seen"] = True
            rec["updated_at"] = _utc_now_iso()
            return True

        return bool(self._mutate(_do))

    def note_queue_empty_polls(self, wait_id: str, count: int) -> bool:
        """Persist how many consecutive reads saw no merge-queue entry (#2640).

        An empty entry on a still-OPEN PR is only an eviction once it has
        settled; the count lives on the record so a bridge restart mid-settle
        neither forgets nor skips confirmations. Returns True on a change.
        """
        value = max(0, int(count))

        def _do(records: _Records) -> bool:
            rec = records.get(wait_id)
            if rec is None or rec.get("state") != STATE_MONITORING:
                return False
            if int(rec.get("queue_empty_polls") or 0) == value:
                return False
            rec["queue_empty_polls"] = value
            rec["updated_at"] = _utc_now_iso()
            return True

        return bool(self._mutate(_do))

    def note_run_status(self, wait_id: str, run_status: str) -> bool:
        """Remember an Actions run's live status for display (#2590).

        Only short GitHub status tokens (``queued``, ``in_progress``,
        ``waiting`` …) are kept; the record is rewritten only on a change so
        a long build does not churn the registry every poll. Returns True when
        the stored value changed.
        """
        value = str(run_status or "").strip().lower()
        if not _RUN_STATUS_RE.match(value):
            return False

        def _do(records: _Records) -> bool:
            rec = records.get(wait_id)
            if rec is None or rec.get("state") != STATE_MONITORING:
                return False
            if rec.get("run_status") == value:
                return False
            rec["run_status"] = value
            rec["updated_at"] = _utc_now_iso()
            return True

        return bool(self._mutate(_do))

    def finish(
        self,
        wait_id: str,
        terminal_status: str,
        *,
        now: Optional[float] = None,
        detail: Optional[Dict[str, Any]] = None,
        wake: bool = True,
    ) -> bool:
        """Terminal transition, journaled before any wake. First write wins.

        Returns True only for the monitoring -> terminal transition; the wake
        is marked pending in the same durable write (exactly-once journal).
        ``detail`` carries bounded, body-free facts about the outcome (#2118:
        the failed merge-group run id, or ``reason``), never log content.
        ``wake=False`` (#2605) records the outcome without a wake: the
        conversation is already being continued by something else (the
        harness after a local task), so the monitor must not resume it again.
        """
        if terminal_status not in TERMINAL_STATUSES or terminal_status == TERMINAL_OWNER_CANCEL:
            raise ValueError(f"invalid terminal status: {terminal_status}")
        clean_detail = _bounded_detail(detail)

        def _do(records: _Records) -> bool:
            rec = records.get(wait_id)
            if rec is None or rec.get("state") != STATE_MONITORING:
                return False
            now_value = self._clock() if now is None else float(now)
            rec["state"] = terminal_status
            rec["terminal_status"] = terminal_status
            rec["completed_epoch"] = now_value
            rec["updated_at"] = _utc_now_iso()
            rec["wake"] = (
                {"state": "pending", "attempts": 0}
                if wake
                else {"state": "skipped", "attempts": 0, "reason": "no-wake"}
            )
            if clean_detail:
                rec["terminal_detail"] = clean_detail
            return True

        return bool(self._mutate(_do))

    def finish_local_tasks(
        self,
        *,
        user_id: int,
        chat_id: int,
        task_id: Optional[str],
        terminal_status: str,
        now: Optional[float] = None,
    ) -> List[str]:
        """Close this route's monitoring local-task waits without a wake (#2605).

        ``task_id=None`` closes every local-task wait of the route (the
        session went away: ``TERMINAL_LOST``). Returns the wait ids that made
        the monitoring -> terminal transition; a route with none is a no-op
        that never touches the file.
        """
        wanted = validate_task_id(task_id) if task_id is not None else None
        with self._lock:
            records = self._read()
        matches = [
            str(rec.get("wait_id") or "")
            for rec in records.values()
            if rec.get("source") == SOURCE_LOCAL_TASK
            and rec.get("state") == STATE_MONITORING
            and _same_route(rec, user_id, chat_id)
            and (wanted is None or rec.get("task_id") == wanted)
        ]
        return [wait_id for wait_id in matches if self.finish(wait_id, terminal_status, now=now, wake=False)]

    # --- wake journal -------------------------------------------------------------
    def pending_wakes(self) -> List[Dict[str, Any]]:
        with self._lock:
            records = self._read()
        return [
            rec
            for rec in records.values()
            if isinstance(rec.get("wake"), dict) and rec["wake"].get("state") == "pending"
        ]

    def due_wakes(self, *, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """Pending wakes whose retry delay has passed (#2740).

        A wake that has not been attempted yet carries no ``next_attempt_epoch``
        and is always due; a failed attempt schedules the next one (see
        ``mark_wake``).
        """
        now_value = self._clock() if now is None else float(now)
        due = []
        for rec in self.pending_wakes():
            try:
                next_attempt = float(rec["wake"].get("next_attempt_epoch") or 0)
            except (TypeError, ValueError):
                next_attempt = 0.0
            if next_attempt <= now_value:
                due.append(rec)
        return due

    @staticmethod
    def wake_retry_delay(attempts: int) -> float:
        """Seconds to wait after the ``attempts``-th failed delivery."""
        exponent = max(0, int(attempts) - 1)
        return float(min(WAKE_RETRY_MAX_DELAY_SECONDS, WAKE_RETRY_BASE_SECONDS * (2 ** min(exponent, 30))))

    def mark_wake(
        self,
        wait_id: str,
        *,
        delivered: bool,
        resumed: Optional[bool] = None,
        skip_reason: Optional[str] = None,
        now: Optional[float] = None,
    ) -> None:
        """Record one wake outcome; retry-bounded, purges only the journal.

        ``delivered`` is about the notification. ``resumed``/``skip_reason`` are
        about the promise: a wake whose notification landed but whose
        continuation was skipped used to be indistinguishable from a fulfilled
        one (both ``wake.state == "done"``), so a dropped promise left no trace
        for the owner or for a later drain. Recording them separately is what
        makes ``dropped_promises`` possible.

        An undelivered attempt schedules the next one ``wake_retry_delay``
        later (``next_attempt_epoch``, read by ``due_wakes``). When the attempts
        run out the wake ends ``failed`` with ``resumed: False`` and a
        ``skip_reason`` (``notify_failed`` unless one was already recorded), so
        it is a dropped promise like any other instead of a state nobody reads
        (#2740).
        """
        now_value = self._clock() if now is None else float(now)

        def _do(records: _Records) -> None:
            rec = records.get(wait_id)
            if rec is None or not isinstance(rec.get("wake"), dict):
                return
            outcome: Dict[str, Any] = {}
            if resumed is not None:
                outcome["resumed"] = bool(resumed)
            if skip_reason:
                outcome["skip_reason"] = str(skip_reason)[:64]
            if delivered:
                rec["wake"] = {
                    "state": "done",
                    "attempts": int(rec["wake"].get("attempts") or 0),
                    **outcome,
                }
            else:
                attempts = int(rec["wake"].get("attempts") or 0) + 1
                if attempts >= MAX_WAKE_ATTEMPTS:
                    logger.warning(
                        "External-wait wake delivery gave up after %d attempts: wait=%s",
                        attempts,
                        wait_id,
                    )
                    prior_reason = rec["wake"].get("skip_reason")
                    rec["wake"] = {
                        "state": "failed",
                        "attempts": attempts,
                        **outcome,
                        "resumed": False,
                        "skip_reason": outcome.get("skip_reason") or prior_reason or SKIP_NOTIFY_FAILED,
                    }
                else:
                    rec["wake"] = {
                        "state": "pending",
                        "attempts": attempts,
                        "next_attempt_epoch": now_value + self.wake_retry_delay(attempts),
                        **outcome,
                    }
            rec["updated_at"] = _utc_now_iso()

        self._mutate(_do)

    def mark_resume_started(self, wait_id: str, *, now: Optional[float] = None) -> Optional[bool]:
        """Journal that this wake's continuation is about to run (#2740).

        Moves a ``pending`` wake to ``resuming`` in one durable write, so a
        restart during the continuation turn does not replay it (see
        ``reconcile_on_start``). Returns True for that transition, False when
        the wake is gone or no longer ``pending`` (someone else already owns
        it: do not run the continuation), and None when the registry write
        failed (fail-open: the caller may still run it, as before #2740).
        """
        now_value = self._clock() if now is None else float(now)

        def _do(records: _Records) -> bool:
            rec = records.get(wait_id)
            if rec is None:
                return False
            wake = rec.get("wake")
            if not isinstance(wake, dict) or wake.get("state") != "pending":
                return False
            rec["wake"] = {
                "state": WAKE_STATE_RESUMING,
                "attempts": int(wake.get("attempts") or 0),
                "resume_started_epoch": now_value,
            }
            rec["updated_at"] = _utc_now_iso()
            return True

        return self._mutate(_do)

    def dropped_promises(self) -> List[Dict[str, Any]]:
        """Terminal records whose promise never continued.

        A promise is dropped when the notification was delivered (``wake.state``
        is ``done``) while the continuation did not run, or when delivery gave
        up altogether (``failed``, #2740: the owner was not even told). These
        are the ones an owner still has to act on by hand, so they must be
        enumerable rather than merely inferable from a missing notification
        line.
        """
        with self._lock:
            records = self._read()
        out = []
        for rec in records.values():
            wake = rec.get("wake")
            if not isinstance(wake, dict) or wake.get("state") not in ("done", "failed"):
                continue
            if wake.get("resumed") is False:
                out.append(rec)
        return out

    def acknowledge(self, wait_id: str, *, note: Optional[str] = None) -> str:
        """Operator ack: the promise of a finished wait was fulfilled by hand (#2730).

        A dropped promise (``wake.resumed is False``) used to have no closing
        path: ``cancel`` only touches monitoring records and ``mark_wake`` is
        the bridge's own journal call, so a promise someone already carried
        out by hand resurfaced at every SessionStart until retention pruned
        it. This records ``wake.resumed = True`` plus a body-free
        ``wake.manual_ack`` (time, prior ``resumed``, optional bounded note);
        ``state``, ``terminal_status`` and ``skip_reason`` stay as they were,
        so the record still says how it ended and why it was not resumed.

        Returns one of the ``ACK_*`` outcomes. Monitoring waits are refused
        (use ``cancel``), as are pending wakes (the bridge is still delivering
        them) and records that never journaled a wake (nothing was owed).
        Repeating an ack is a no-op that reports ``already-acked``.
        """
        note_text = validate_summary(note)

        def _do(records: _Records) -> str:
            rec = records.get(wait_id)
            if rec is None:
                return ACK_NOT_FOUND
            if rec.get("state") == STATE_MONITORING:
                return ACK_MONITORING
            wake = rec.get("wake")
            if not isinstance(wake, dict):
                return ACK_NO_WAKE
            if wake.get("state") in ("pending", WAKE_STATE_RESUMING):
                return ACK_WAKE_PENDING
            if isinstance(wake.get("manual_ack"), dict):
                return ACK_ALREADY
            ack: Dict[str, Any] = {"at": _utc_now_iso(), "prior_resumed": wake.get("resumed")}
            if note_text:
                ack["note"] = note_text
            rec["wake"] = {**wake, "resumed": True, "manual_ack": ack}
            rec["updated_at"] = _utc_now_iso()
            return ACK_ACKED

        result = self._mutate(_do)
        return str(result) if result else ACK_ERROR

    # --- startup / introspection ---------------------------------------------------
    def reconcile_on_start(self, *, now: Optional[float] = None) -> int:
        """Re-arm monitoring records after a restart; wakes stay journaled.

        Returns how many monitoring records were scheduled for an immediate
        re-poll so no terminal transition is missed across the restart.
        """
        now_value = self._clock() if now is None else float(now)

        def _do(records: _Records) -> int:
            count = 0
            for rec in records.values():
                if rec.get("state") != STATE_MONITORING:
                    # A wake still owed is retried at once by the new process
                    # rather than sitting out a delay the old one scheduled
                    # (#2740): a restart is often what fixes delivery.
                    wake = rec.get("wake")
                    if isinstance(wake, dict) and wake.get("state") == "pending":
                        wake.pop("next_attempt_epoch", None)
                    elif isinstance(wake, dict) and wake.get("state") == WAKE_STATE_RESUMING:
                        # The previous process died inside the continuation
                        # turn (#2740). Its notice already went out and the
                        # turn may have done part of the work, so running it
                        # again would duplicate both. Close it as a dropped
                        # promise instead; the owner checks and acks it.
                        rec["wake"] = {
                            **wake,
                            "state": "done",
                            "resumed": False,
                            "skip_reason": SKIP_RESUME_INTERRUPTED,
                        }
                        rec["updated_at"] = _utc_now_iso()
                    continue
                if rec.get("source") == SOURCE_LOCAL_TASK:
                    # No provider session survives a restart, so the task's
                    # terminal frame can never arrive: close the label as
                    # ``lost`` without a wake (#2605). The harness itself
                    # resumes nothing here either.
                    rec["state"] = TERMINAL_LOST
                    rec["terminal_status"] = TERMINAL_LOST
                    rec["completed_epoch"] = now_value
                    rec["updated_at"] = _utc_now_iso()
                    rec["wake"] = {"state": "skipped", "attempts": 0, "reason": "no-wake"}
                    continue
                rec["next_poll_epoch"] = now_value
                count += 1
            self._prune(records, now=now_value)
            return count

        return int(self._mutate(_do) or 0)

    def due(self, *, now: Optional[float] = None) -> List[Dict[str, Any]]:
        now_value = self._clock() if now is None else float(now)
        with self._lock:
            records = self._read()
        return [
            rec
            for rec in records.values()
            if rec.get("state") == STATE_MONITORING
            and float(rec.get("next_poll_epoch") or 0) <= now_value
        ]

    _MISSING_STATE_IDENTITY = ("missing",)

    def state_file_identity(self) -> Optional[tuple]:
        """Cheap stat-based identity of the registry file (no read/parse).

        A missing file is a stable sentinel (empty registry); an unreadable
        one is None so callers never treat it as unchanged.
        """
        try:
            info = os.stat(self._path)
        except FileNotFoundError:
            return self._MISSING_STATE_IDENTITY
        except OSError:
            return None
        return (info.st_mtime_ns, info.st_size, info.st_ino)

    def idle_snapshot_identity(self) -> Optional[tuple]:
        """Identity of the state file iff it holds no actionable work.

        Returns the current ``state_file_identity`` only when there is no
        monitoring record and no pending wake — the one situation where time
        alone cannot create work, so a caller may skip re-reading until the
        file identity changes. Any other state returns None.
        """
        identity = self.state_file_identity()
        if identity is None:
            return None
        with self._lock:
            records = self._read()
        for rec in records.values():
            if rec.get("state") == STATE_MONITORING:
                return None
            wake = rec.get("wake")
            if isinstance(wake, dict) and wake.get("state") == "pending":
                return None
        return identity

    def records(self) -> List[Dict[str, Any]]:
        with self._lock:
            records = self._read()
        self._prune(records, now=self._clock())
        return list(records.values())

    def records_for_route(self, user_id: int, chat_id: int) -> List[Dict[str, Any]]:
        """Records bound to one conversation route, oldest first (#2081)."""
        out = [
            rec
            for rec in self.records()
            if rec.get("user_id") == int(user_id) and rec.get("chat_id") == int(chat_id)
        ]
        out.sort(key=lambda rec: (float(rec.get("created_epoch") or 0), str(rec.get("wait_id") or "")))
        return out

    def get(self, wait_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._read().get(wait_id)


def render_waits(records: List[Dict[str, Any]]) -> str:
    """Channel-neutral listing for ``/waits`` (Telegram and Matrix, #2004)."""

    if not records:
        return "No external waits registered."
    lines = []
    for rec in records:
        state = rec.get("state")
        marker = "⏳" if state == STATE_MONITORING else "🏁"
        if rec.get("source") == SOURCE_LOCAL_TASK:
            lines.append(
                f"{marker} `{rec.get('wait_id')}` — background task {rec.get('task_id')}"
                f" (this session) · {state}"
            )
        elif rec.get("source") == SOURCE_DETACHED_JOB:
            detail = rec.get("terminal_detail") if isinstance(rec.get("terminal_detail"), dict) else {}
            code = detail.get("exit_code") if isinstance(detail, dict) else None
            lines.append(
                f"{marker} `{rec.get('wait_id')}` — detached job {rec.get('unit')}"
                f" · {state}{f' (exit {code})' if code is not None else ''}"
                f"{' · notify-only' if rec.get('notify_only') else ''}"
            )
        elif rec.get("source") == SOURCE_GITHUB_ACTIONS_RUN:
            label = str(rec.get("run_label") or "").strip() or "workflow"
            sha = str(rec.get("head_sha") or "")[:8]
            lines.append(
                f"{marker} `{rec.get('wait_id')}` — {rec.get('repo')} Actions run {rec.get('run_id')}"
                f" ({label}){f' @ {sha}' if sha else ''} · {state}"
                f"{' · no-resume' if rec.get('no_resume') else ''}"
            )
        else:
            kind = " (merge queue)" if rec.get("source") == SOURCE_GITHUB_MERGE_QUEUE else ""
            lines.append(
                f"{marker} `{rec.get('wait_id')}` — {rec.get('repo')}#{rec.get('pr_number')}"
                f"{kind} @ {str(rec.get('head_sha') or '')[:8]} · {state}"
                f"{' · no-resume' if rec.get('no_resume') else ''}"
            )
        summary = str(rec.get("summary") or "").strip()
        if summary:
            lines.append(f"   ↳ {summary}")
    return "External waits (GitHub CI):\n" + "\n".join(lines)


# --- active-turn route publication ----------------------------------------------

_active_turns_lock = threading.Lock()


def _read_active_turns(path: Path) -> Dict[str, Dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw) if raw.strip() else {}
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)}


def _write_active_turns(path: Path, entries: Dict[str, Dict[str, Any]]) -> None:
    payload = json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    try:
        _atomic_write_bytes(path, payload)
    except SessionStoreDurabilityError:
        logger.warning("External-wait active-turn dir-fsync unconfirmed; state written")


def conversation_key_of(user_id: Any, chat_id: Any) -> str:
    return f"{int(user_id)}:{int(chat_id)}"


def publish_active_turn(
    home: Path,
    *,
    user_id: int,
    chat_id: int,
    session_id: Optional[str],
    now: Optional[float] = None,
    owner: Optional[str] = None,
) -> None:
    """Publish which conversation this turn serves (provider-neutral).

    The agent-side CLI binds registrations to this route. Best-effort: a
    hiccup must never break the turn itself. ``owner`` names the publisher
    (a user turn's generation, or the between-turns autonomous turn) so only
    that publisher's ``clear_active_turn`` removes the entry (#2122).
    """
    path = default_active_turns_path(home)
    now_value = time.time() if now is None else float(now)
    try:
        with _active_turns_lock:
            entries = _read_active_turns(path)
            entry: Dict[str, Any] = {
                "user_id": int(user_id),
                "chat_id": int(chat_id),
                "session_id": session_id or None,
                "heartbeat_epoch": now_value,
            }
            if owner:
                entry["owner"] = str(owner)
            entries[conversation_key_of(user_id, chat_id)] = entry
            _write_active_turns(path, entries)
    except Exception as exc:  # pragma: no cover - deliberately fail-open
        logger.warning("External-wait active-turn publish failed: %s", type(exc).__name__)


def clear_active_turn(
    home: Path,
    *,
    user_id: int,
    chat_id: int,
    session_id: Optional[str] = None,
    owner: Optional[str] = None,
) -> None:
    """Clear the route at turn end, only when this publisher still owns it.

    Same-session matching alone let one turn's ``finally`` erase a route
    another turn of the same conversation had re-published (#2122): an
    autonomous between-turns continuation and the next user turn share the
    session id. With ``owner`` set, an entry stamped by a different owner is
    left in place.
    """
    path = default_active_turns_path(home)
    try:
        with _active_turns_lock:
            entries = _read_active_turns(path)
            key = conversation_key_of(user_id, chat_id)
            entry = entries.get(key)
            if entry is None:
                return
            if session_id is not None and entry.get("session_id") not in (None, session_id):
                return  # a newer turn already owns this conversation entry
            if owner is not None and entry.get("owner") not in (None, str(owner)):
                return  # another turn of this conversation re-published it
            entries.pop(key, None)
            _write_active_turns(path, entries)
    except Exception as exc:  # pragma: no cover - deliberately fail-open
        logger.warning("External-wait active-turn clear failed: %s", type(exc).__name__)


def resolve_active_route(
    home: Path, *, now: Optional[float] = None
) -> Optional[Dict[str, Any]]:
    """Return the single fresh active route, or None when absent/ambiguous.

    Fail-closed by contract (#740): when no turn is active or more than one
    conversation is mid-turn, the CLI must refuse to register rather than
    bind a wait to a guessed conversation.
    """
    fresh = _fresh_active_routes(home, now=now)
    if len(fresh) != 1:
        return None
    return fresh[0]


def _fresh_active_routes(home: Path, *, now: Optional[float] = None) -> List[Dict[str, Any]]:
    path = default_active_turns_path(home)
    now_value = time.time() if now is None else float(now)
    with _active_turns_lock:
        entries = _read_active_turns(path)
    return [
        entry
        for entry in entries.values()
        if now_value - float(entry.get("heartbeat_epoch") or 0) <= ACTIVE_ROUTE_TTL_SECONDS
    ]


def describe_route_unavailable(home: Path, *, now: Optional[float] = None) -> Dict[str, Any]:
    """Body-free diagnosis for a ``route-unavailable`` refusal (#2122).

    ``none`` and ``ambiguous`` need different fixes (no turn published vs. a
    stale or concurrent route), so the CLI reports which one it saw and the
    file it scanned. Only counts and the path — never conversation ids.
    """
    path = default_active_turns_path(home)
    fresh = _fresh_active_routes(home, now=now)
    return {
        "fresh_routes": len(fresh),
        "reason": "none" if not fresh else "ambiguous",
        "routes_path": str(path),
    }


__all__ = [
    "render_waits",
    "ACTIVE_ROUTE_TTL_SECONDS",
    "ExternalWaitRegistry",
    "ExternalWaitValidationError",
    "SOURCE_GITHUB_ACTIONS_RUN",
    "SOURCE_GITHUB_MERGE_QUEUE",
    "SOURCE_GITHUB_PR_CHECKS",
    "SOURCES",
    "STATE_MONITORING",
    "TERMINAL_CANCELLED",
    "TERMINAL_CLOSED",
    "TERMINAL_EVICTED",
    "TERMINAL_MERGED",
    "TERMINAL_EXPIRED",
    "TERMINAL_FAILURE",
    "TERMINAL_MONITOR_ERROR",
    "TERMINAL_OWNER_CANCEL",
    "TERMINAL_STATUSES",
    "TERMINAL_SUPERSEDED",
    "TERMINAL_SUCCESS",
    "clear_active_turn",
    "conversation_key_of",
    "default_active_turns_path",
    "default_registry_path",
    "describe_route_unavailable",
    "publish_active_turn",
    "resolve_active_route",
    "validate_head_sha",
    "validate_pr_number",
    "validate_repo",
    "validate_run_id",
    "validate_run_label",
    "validate_summary",
]
