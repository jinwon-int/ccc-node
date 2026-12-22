"""Recover terminal Claude task notifications from dead persisted sessions.

The Claude CLI persists an internal FIFO as ``queue-operation`` JSONL rows.
When no live SDK stream owns a Telegram conversation, completed task wrappers
can otherwise remain on disk forever.  This module replays the FIFO without
mutating the transcript and sends only remaining terminal task notifications.

Only Claude-owned persisted sessions are eligible. Provider-less legacy
records retain their historical Claude meaning, while Codex sessions are a
strict no-op even when the Claude transcript root is absent. Keeping this
decision inside the shared scanner makes startup and periodic recovery use the
same provider boundary.

Delivery is intentionally *at least once*: the durable marker is written after
Telegram confirms ``send_message``.  A process crash between those two steps can
produce one duplicate, but cannot silently mark an unsent notification done.
Per-scan caps and bounded marker retention prevent replay storms.

A transcript that fails safety validation (``TranscriptRejected``) is
*quarantined* instead of being rescanned every tick (issue #411 B): a stable
fingerprint — session id, reason code, and the file's identity/size/mtime — is
persisted in the conversation's session record, the owner is notified once with
a redacted reason, and the file is not parsed again until its identity changes
or the session rotates.  Retention is bounded by construction: one quarantine
record per conversation, replaced on re-evaluation and cleared when the
transcript parses again.  "Once" means until the quarantine lifts: a live
conversation changes its file on every turn, and telling the owner again after
each change repeated the same news (#3305).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import stat
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Dict, Iterator, Mapping, Optional
from xml.etree import ElementTree

logger = logging.getLogger(__name__)

ENV_FLAG = "CCC_DEAD_SESSION_RECOVERY"
INTERVAL_ENV = "CCC_DEAD_SESSION_RECOVERY_INTERVAL_SECONDS"
_FALSE_VALUES = {"false", "0", "no", "off"}
MARKER_KEY = "delivered_background_notifications"
QUARANTINE_KEY = "rejected_transcript_quarantine"
TERMINAL_STATUSES = frozenset(
    {"completed", "failed", "canceled", "cancelled", "timeout", "timed_out"}
)
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")

#: Images sit in the transcript as base64, several copies each, so one
#: image-heavy day reached 139 MiB (#3305). A full pass over that file took
#: 0.6 s on a 2-vCPU node; it runs in a worker thread, once per file change.
DEFAULT_MAX_FILE_BYTES = 512 * 1024 * 1024
#: Rows above this are never parsed: see ``_skip_oversized_row``.
DEFAULT_MAX_LINE_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_LINES = 100_000
DEFAULT_MAX_QUEUE_DEPTH = 1_024
DEFAULT_MAX_SESSIONS = 100
DEFAULT_MAX_NOTIFICATIONS_PER_CONVERSATION = 3
DEFAULT_MAX_DELIVERY_ATTEMPTS_PER_SCAN = 10
DEFAULT_MAX_TRANSCRIPT_REJECTS = 3
DEFAULT_MARKER_RETENTION = DEFAULT_MAX_QUEUE_DEPTH
DEFAULT_SEND_TIMEOUT = 15.0
DEFAULT_LOCK_TIMEOUT = 0.05
DEFAULT_SCAN_INTERVAL = 60.0
#: Bounded retry for a transient "conversation root unavailable" (the
#: conversations_dir stat fails) at scan time. On Android/Termux, app-private
#: storage is not always immediately stat-able in the first instants after
#: the bridge process starts, so the startup-time scan can otherwise lose
#: that race and quarantine a perfectly healthy conversation. A root that
#: genuinely never appears still raises after the budget is exhausted, so the
#: quarantine safety net is unchanged for a real removal/corruption.
DEFAULT_ROOT_RETRY_ATTEMPTS = 3
DEFAULT_ROOT_RETRY_BACKOFF_SECONDS = 0.1

#: Every FIFO row holds this quoted value. Text that merely mentions it is
#: escaped inside its JSON string (``\"queue-operation\"``) and does not match.
_QUEUE_ROW_MARKER = b'"queue-operation"'


class TranscriptRejected(ValueError):
    """The transcript cannot be replayed safely and must be skipped as a unit."""


@dataclass(frozen=True)
class TaskNotification:
    task_id: str
    status: str
    summary: str


@dataclass
class RecoveryStats:
    scanned: int = 0
    delivered: int = 0
    duplicate: int = 0
    failed: int = 0
    rejected: int = 0
    # "Busy conversation" is expressed via the per-conversation lock timeout
    # (skipped_locked); there is no separate is-active probe, so the old
    # always-zero skipped_active field was removed rather than logged forever.
    skipped_locked: int = 0
    quarantined: int = 0
    #: Give-up transitions: a conversation reaching the consecutive-reject bound
    #: and becoming ``hard`` (counted once per transition), separate from
    #: ``quarantined`` so the every-event health metric stays continuous (#423).
    hard_quarantined: int = 0
    quarantine_skipped: int = 0
    #: Conversations whose raw replay was handed off to the #620 wakeup-first
    #: flow this scan (opt-in wakeup on + the wakeup can still claim them).
    #: The notifications stay pending in the transcript FIFO, so a wakeup
    #: that never consumes them falls back to raw delivery on a later scan.
    deferred_wakeup: int = 0
    #: Conversations skipped because a prior scan fully handled an identical
    #: transcript (same dev/ino/size/mtime identity): an unchanged append-only
    #: file cannot yield new notifications, so the per-tick full JSONL parse
    #: is skipped until the file changes.
    skipped_unchanged: int = 0


def recovery_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    env = os.environ if environ is None else environ
    return str(env.get(ENV_FLAG, "true")).strip().lower() not in _FALSE_VALUES


def recovery_interval(environ: Optional[Mapping[str, str]] = None) -> float:
    env = os.environ if environ is None else environ
    try:
        value = float(env.get(INTERVAL_ENV, DEFAULT_SCAN_INTERVAL))
    except (TypeError, ValueError):
        return DEFAULT_SCAN_INTERVAL
    return min(max(value, 5.0), 3600.0)


def recovery_max_rejects(environ: Optional[Mapping[str, str]] = None) -> int:
    """Consecutive content-deterministic rejects before a hard quarantine.

    Bounded below at 1 so a single reject can never be configured away; an
    unparseable value falls back to the built-in default.
    """
    env = os.environ if environ is None else environ
    try:
        value = int(env.get("CCC_DEAD_SESSION_MAX_REJECTS", DEFAULT_MAX_TRANSCRIPT_REJECTS))
    except (TypeError, ValueError):
        return DEFAULT_MAX_TRANSCRIPT_REJECTS
    return max(value, 1)


def parse_conversation_route(value: Any) -> tuple[Any, int, int]:
    """Decode a persisted SessionStore suffix into storage key, user and chat."""
    raw = str(value)
    parts = raw.split(":")
    if len(parts) not in {1, 2} or any(not part for part in parts):
        raise ValueError("invalid Telegram conversation key")
    try:
        numbers = [int(part) for part in parts]
    except ValueError as error:
        raise ValueError("invalid Telegram conversation key") from error
    if len(numbers) == 1:
        user_id = numbers[0]
        return user_id, user_id, user_id
    return raw, numbers[0], numbers[1]


def _validated_session_id(value: Any) -> str:
    session_id = str(value or "")
    if not _SESSION_ID_RE.fullmatch(session_id):
        raise TranscriptRejected("invalid persisted session id")
    return session_id


def _uses_claude_transcript(session: Mapping[str, Any]) -> bool:
    """Return whether a persisted session owns a Claude JSONL transcript."""
    provider = session.get("provider")
    if provider is None:
        return True
    if not isinstance(provider, str) or provider not in {
        "claude",
        "codex",
        "crush",
        "piri",
    }:
        raise ValueError("invalid session provider")
    return provider == "claude"


def _task_notification(content: Any) -> Optional[TaskNotification]:
    if not isinstance(content, str) or not content.startswith("<task-notification>"):
        return None
    if not content.endswith("</task-notification>"):
        return None
    if "<!DOCTYPE" in content.upper() or "<!ENTITY" in content.upper():
        return None
    try:
        root = ElementTree.fromstring(content)
    except ElementTree.ParseError:
        return None
    if root.tag != "task-notification" or root.attrib:
        return None

    task_nodes = root.findall("task-id")
    status_nodes = root.findall("status")
    summary_nodes = root.findall("summary")
    if len(task_nodes) != 1 or len(status_nodes) != 1 or len(summary_nodes) != 1:
        return None

    task_id = "".join(task_nodes[0].itertext()).strip()
    status_value = "".join(status_nodes[0].itertext()).strip().lower()
    summary = "".join(summary_nodes[0].itertext()).strip()
    if not task_id or len(task_id) > 256 or any(ord(char) < 32 for char in task_id):
        return None
    if status_value not in TERMINAL_STATUSES or not summary:
        return None
    return TaskNotification(task_id=task_id, status=status_value, summary=summary)


def _open_validated_transcript(path: Path, *, max_file_bytes: int) -> BinaryIO:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        raise
    except OSError as error:
        raise TranscriptRejected("transcript metadata unavailable") from error
    if path.is_symlink() or not stat.S_ISREG(metadata.st_mode):
        raise TranscriptRejected("transcript is not a regular file")
    if metadata.st_nlink != 1:
        raise TranscriptRejected("transcript has multiple hard links")
    if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
        raise TranscriptRejected("transcript is not owned by the bridge user")
    if metadata.st_size > max_file_bytes:
        raise TranscriptRejected("transcript exceeds file-size limit")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        raise TranscriptRejected("transcript open failed") from error
    try:
        opened = os.fstat(descriptor)
        if (
            opened.st_dev != metadata.st_dev
            or opened.st_ino != metadata.st_ino
            or not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
        ):
            raise TranscriptRejected("transcript changed during validation")
        return os.fdopen(descriptor, "rb")
    except Exception:
        os.close(descriptor)
        raise


@dataclass(frozen=True)
class TranscriptQueueReplay:
    """One safety-validated FIFO replay of a Claude transcript.

    ``pending`` holds the remaining ``(content, enqueue_timestamp)`` pairs in
    FIFO order (timestamp is the raw ISO-8601 row value, or ``None`` when the
    row carried none). ``last_assistant_timestamp`` is the raw timestamp of
    the last ``type == "assistant"`` row, so callers (the #364 P2 wakeup
    scanner) can decide whether a remaining notification is newer than the
    last assistant output without a second transcript pass.
    """

    pending: tuple[tuple[Any, Optional[str]], ...]
    last_assistant_timestamp: Optional[str]


def _apply_queue_operation(
    pending: deque[tuple[Any, Optional[str]]], row: dict, max_queue_depth: int
) -> None:
    """Apply one validated queue-operation row to the replayed FIFO."""
    operation = row.get("operation")
    if operation == "enqueue":
        timestamp = row.get("timestamp")
        pending.append(
            (
                row.get("content"),
                timestamp if isinstance(timestamp, str) and timestamp else None,
            )
        )
        if len(pending) > max_queue_depth:
            raise TranscriptRejected("transcript queue exceeds depth limit")
    elif operation in {"dequeue", "remove"}:
        if pending:
            pending.popleft()
    else:
        raise TranscriptRejected("unknown queue operation")


def _skip_oversized_row(stream: BinaryIO, head: bytes, piece_bytes: int) -> int:
    """Read past one row above the line limit; return the bytes read after ``head``.

    Such rows hold pasted images or whole API requests.  They are read in
    pieces, so a huge row never sits in memory, and are skipped only when the
    replay cannot need them: one complete JSON object without the FIFO marker.
    A row that could be an enqueue or a consume, or a torn one, still rejects
    the transcript.  Assistant rows, the only other type the replay reads, hold
    one block of model output and stay far below the limit.
    """
    read = 0
    window = head
    while True:
        if _QUEUE_ROW_MARKER in window:
            raise TranscriptRejected("transcript line exceeds size limit")
        piece = b"" if window.endswith(b"\n") else stream.readline(piece_bytes)
        if not piece:
            break
        read += len(piece)
        # Carry the previous piece's end over: the marker may span two pieces.
        window = window[-len(_QUEUE_ROW_MARKER) :] + piece
    if not head.startswith(b"{") or not window.rstrip().endswith(b"}"):
        raise TranscriptRejected("transcript line exceeds size limit")
    return read


def _rows_within_limits(
    stream: BinaryIO, *, max_file_bytes: int, max_line_bytes: int, max_lines: int
) -> Iterator[bytes]:
    """Yield the rows to parse; reject the transcript when a limit is broken."""
    bytes_seen = 0
    line_number = 0
    while raw_line := stream.readline(max_line_bytes + 1):
        line_number += 1
        bytes_seen += len(raw_line)
        oversized = len(raw_line) > max_line_bytes
        if oversized:
            bytes_seen += _skip_oversized_row(stream, raw_line, max_line_bytes)
        if bytes_seen > max_file_bytes:
            raise TranscriptRejected("transcript exceeds file-size limit")
        if line_number > max_lines:
            raise TranscriptRejected("transcript exceeds line-count limit")
        if not oversized:
            yield raw_line


def replay_transcript_queue(
    path: Path,
    expected_session_id: str,
    *,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
    max_lines: int = DEFAULT_MAX_LINES,
    max_queue_depth: int = DEFAULT_MAX_QUEUE_DEPTH,
) -> TranscriptQueueReplay:
    """Replay one transcript FIFO under the module's safety limits."""
    expected = _validated_session_id(expected_session_id)
    pending: deque[tuple[Any, Optional[str]]] = deque()
    last_assistant_timestamp: Optional[str] = None
    try:
        stream = _open_validated_transcript(Path(path), max_file_bytes=max_file_bytes)
    except FileNotFoundError:
        return TranscriptQueueReplay(pending=(), last_assistant_timestamp=None)

    with stream:
        for raw_line in _rows_within_limits(
            stream,
            max_file_bytes=max_file_bytes,
            max_line_bytes=max_line_bytes,
            max_lines=max_lines,
        ):
            try:
                row = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise TranscriptRejected(
                    "transcript contains a malformed line"
                ) from error
            if not isinstance(row, dict):
                continue
            row_type = row.get("type")
            if row_type == "assistant":
                timestamp = row.get("timestamp")
                if isinstance(timestamp, str) and timestamp:
                    last_assistant_timestamp = timestamp
                continue
            if row_type != "queue-operation":
                continue
            if row.get("sessionId") != expected:
                raise TranscriptRejected("queue row session id does not match owner")
            _apply_queue_operation(pending, row, max_queue_depth)

    return TranscriptQueueReplay(
        pending=tuple(pending), last_assistant_timestamp=last_assistant_timestamp
    )


def scan_transcript(
    path: Path,
    expected_session_id: str,
    *,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
    max_lines: int = DEFAULT_MAX_LINES,
    max_queue_depth: int = DEFAULT_MAX_QUEUE_DEPTH,
) -> list[TaskNotification]:
    """Replay one transcript FIFO and return remaining terminal task wrappers."""
    replay = replay_transcript_queue(
        path,
        expected_session_id,
        max_file_bytes=max_file_bytes,
        max_line_bytes=max_line_bytes,
        max_lines=max_lines,
        max_queue_depth=max_queue_depth,
    )
    return [
        item for content, _ts in replay.pending if (item := _task_notification(content))
    ]


def notification_marker(session_id: str, item: TaskNotification) -> str:
    payload = "\0".join(
        (
            _validated_session_id(session_id),
            item.task_id,
            item.status,
            hashlib.sha256(item.summary.encode("utf-8")).hexdigest(),
        )
    )
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _utf16_truncate(text: str, limit: int) -> str:
    encoded = text.encode("utf-16-le")
    if len(encoded) // 2 <= limit:
        return text
    suffix = "\n\n… (background result truncated)"
    suffix_units = len(suffix.encode("utf-16-le")) // 2
    raw = encoded[: max(0, limit - suffix_units) * 2]
    while raw:
        try:
            prefix = raw.decode("utf-16-le")
            break
        except UnicodeDecodeError:
            raw = raw[:-2]
    else:
        prefix = ""
    return prefix + suffix


def format_notification(item: TaskNotification) -> str:
    if item.status == "completed":
        prefix = "✅ Background task completed"
    elif item.status in {"canceled", "cancelled"}:
        prefix = "🛑 Background task canceled"
    elif item.status in {"timeout", "timed_out"}:
        prefix = "⏱️ Background task timed out"
    else:
        prefix = "❌ Background task failed"
    return _utf16_truncate(f"{prefix}\n\n{item.summary}", 4000)


def _safe_transcript_path(conversations_dir: Path, session_id: str) -> Path:
    session = _validated_session_id(session_id)
    try:
        root = Path(conversations_dir).resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as error:
        raise TranscriptRejected("conversation root unavailable") from error
    raw = root / f"{session}.jsonl"
    try:
        resolved = raw.resolve(strict=False)
        resolved.relative_to(root)
    except (OSError, RuntimeError, ValueError) as error:
        raise TranscriptRejected("unsafe transcript path") from error
    return raw


async def _resolve_transcript_path_with_retry(
    conversations_dir: Path,
    session_id: str,
    *,
    retry_attempts: int = DEFAULT_ROOT_RETRY_ATTEMPTS,
    retry_backoff_seconds: float = DEFAULT_ROOT_RETRY_BACKOFF_SECONDS,
) -> Path:
    """``_safe_transcript_path`` with bounded retry for a transient root miss.

    Only the "conversation root unavailable" reason is retried — that is the
    one caused by a stat racing storage settle time. "unsafe transcript path"
    is a content-independent safety rejection (path escapes the root) and
    must still fail immediately; retrying it would only delay a real
    rejection without changing the outcome.
    """
    attempts = max(int(retry_attempts), 1)
    last_error: Optional[TranscriptRejected] = None
    for attempt in range(attempts):
        try:
            return _safe_transcript_path(conversations_dir, session_id)
        except TranscriptRejected as error:
            if str(error) != "conversation root unavailable":
                raise
            last_error = error
            if attempt < attempts - 1:
                await asyncio.sleep(max(retry_backoff_seconds, 0.0))
    assert last_error is not None
    raise last_error


def _transcript_file_identity(path: Optional[Path]) -> Optional[dict[str, int]]:
    """Cheap lstat-based identity used to detect transcript change without parsing."""
    if path is None:
        return None
    try:
        meta = os.lstat(path)
    except OSError:
        return None
    return {
        "dev": meta.st_dev,
        "ino": meta.st_ino,
        "size": meta.st_size,
        "mtime_ns": meta.st_mtime_ns,
    }


def transcript_quarantine_record(
    session_id: str, reason: str, path: Optional[Path]
) -> dict[str, Any]:
    """Build a persistable quarantine record for one rejected transcript.

    The fingerprint binds the exact rejection: same session, same reason code,
    same file identity.  Reason strings are the module's own constant messages
    (never transcript content), so the record is redaction-safe by
    construction.
    """
    identity = _transcript_file_identity(path)
    payload = json.dumps([session_id, reason, identity], sort_keys=True, separators=(",", ":"))
    return {
        "fingerprint": "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        "identity": identity,
        "session_id": session_id,
        "reason": reason,
        "quarantined_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "notified": False,
        "reject_count": 1,
        "hard": False,
    }


def _valid_quarantine(record: Any, session_id: str) -> Optional[dict[str, Any]]:
    if not isinstance(record, dict):
        return None
    if record.get("session_id") != session_id:
        return None
    if not isinstance(record.get("fingerprint"), str):
        return None
    if not isinstance(record.get("reason"), str):
        return None
    return record


def quarantine_blocks_scan(record: Any, session_id: str, path: Path) -> bool:
    """True when the persisted quarantine still matches the unchanged file.

    Any identity drift — new inode, different size, newer mtime — re-enables a
    bounded re-evaluation; an operator can force one by touching or replacing
    the transcript, or by rotating the session.  An unknown identity never
    blocks: it cannot prove the file is unchanged.
    """
    valid = _valid_quarantine(record, session_id)
    if valid is None:
        return False
    identity = valid.get("identity")
    if not isinstance(identity, dict):
        return False
    return _transcript_file_identity(path) == identity


def format_quarantine_notice(reason: str) -> str:
    """Owner-facing quarantine notice; carries only the constant reason code.

    Korean by owner decision (#3305), unlike the other preset strings here.
    """
    # Every size reject names the limit it broke; the others are unreadable files.
    cause = "기록이 너무 커서" if reason.endswith("limit") else "기록을 읽을 수 없어서"
    return (
        f"⚠️ 이 대화의 {cause}, 전달되지 않은 백그라운드 작업 결과가 있는지 "
        "확인할 수 없습니다. 있어도 자동으로 다시 보내 드리지 못합니다.\n\n"
        "대화는 평소처럼 이어 가시면 됩니다. 기다리던 결과가 있으면 물어봐 주세요. "
        "새 대화(/new)를 시작하면 대개 풀립니다.\n\n"
        f"원인 코드: {reason}"
    )


async def _send_quarantine_notice(
    bot: Any, chat_id: int, reason: str, send_timeout: float
) -> bool:
    try:
        await asyncio.wait_for(
            bot.send_message(chat_id=chat_id, text=format_quarantine_notice(reason)),
            timeout=send_timeout,
        )
    except Exception as error:
        logger.warning(
            "Quarantine notice delivery failed for chat %s: %s",
            chat_id,
            type(error).__name__,
        )
        return False
    return True


async def _persist_quarantine(session_manager: Any, storage_key: Any, record: Any) -> bool:
    try:
        await session_manager.update_session(storage_key, {QUARANTINE_KEY: record})
    except Exception as error:
        logger.warning(
            "Quarantine persistence failed for conversation %s: %s",
            storage_key,
            type(error).__name__,
        )
        return False
    return True


async def _quarantine_transcript(
    *,
    bot: Any,
    session_manager: Any,
    storage_key: Any,
    chat_id: int,
    session_id: str,
    reason: str,
    path: Optional[Path],
    existing: Optional[dict[str, Any]],
    stats: RecoveryStats,
    can_notify: bool,
    send_timeout: float,
    max_rejects: int,
) -> bool:
    """Quarantine one rejected transcript; True when a send attempt was consumed.

    The first rejection notifies the owner and persists the record; later ones
    stay silent until the quarantine lifts, whether or not the file changed in
    between.  A failed notice leaves ``notified=False`` in the persisted record
    so later ticks retry only the cheap send, never the parse.

    A consecutive-reject counter is layered on the record (#423): every reject
    tick for a conversation that already has a quarantine record increments
    ``reject_count``.  Once it reaches ``max_rejects`` the record is marked
    ``hard`` so the pre-scan gate blocks re-parsing regardless of file identity
    drift, closing the re-parse/re-quarantine churn loop.

    ``stats.quarantined`` keeps its original meaning — every quarantine *event*
    (a fresh quarantine or a drift re-quarantine; a silent same-fingerprint
    dedupe is not an event) — so the health metric stays continuous. The
    give-up transition is surfaced separately as ``stats.hard_quarantined``,
    counted exactly once when the record first becomes ``hard``.
    """
    stats.rejected += 1
    logger.warning(
        "Dead-session transcript rejected for conversation %s: %s",
        storage_key,
        reason,
    )
    record = transcript_quarantine_record(session_id, reason, path)
    if existing is not None:
        # A quarantine record already exists for this conversation. Increment
        # the consecutive-reject counter regardless of whether the fingerprint
        # matches — identity churn keeps producing fresh fingerprints, and
        # #423 is precisely that churn loop we must bound.
        reject_count = existing.get("reject_count", 0) + 1
        record["reject_count"] = reject_count
        became_hard = reject_count >= max_rejects
        record["hard"] = became_hard
        already_hard = bool(existing.get("hard"))
        if existing.get("fingerprint") == record["fingerprint"]:
            # Identical rejection already quarantined. Preserve the pending
            # notice/hard transition on the existing record; records without a
            # file identity never take the pre-scan skip, so the notice retry
            # must stay reachable here — send only, never re-parse.
            updated = dict(
                existing, reject_count=reject_count, hard=became_hard
            )
            consumed = False
            if not existing.get("notified") and can_notify:
                consumed = True
                if await _send_quarantine_notice(bot, chat_id, reason, send_timeout):
                    updated["notified"] = True
                else:
                    stats.failed += 1
            if await _persist_quarantine(session_manager, storage_key, updated):
                # Same-fingerprint dedupe is not a new quarantine event, so it
                # does not bump ``quarantined``; only the give-up transition is
                # surfaced.
                if became_hard and not already_hard:
                    stats.hard_quarantined += 1
                    logger.warning(
                        "conversation %s hard-quarantined after %d "
                        "TranscriptRejected: %s",
                        storage_key,
                        reject_count,
                        reason,
                    )
            return consumed
        # Fingerprint drifted (new identity or reason) but the conversation is
        # still rejecting: carry the incremented counter onto the fresh record,
        # and with it whether the owner already heard about this quarantine.
        record["notified"] = bool(existing.get("notified"))
        consumed = False
        if can_notify and not record["notified"]:
            consumed = True
            record["notified"] = await _send_quarantine_notice(
                bot, chat_id, reason, send_timeout
            )
            if not record["notified"]:
                stats.failed += 1
        if await _persist_quarantine(session_manager, storage_key, record):
            stats.quarantined += 1
            if became_hard and not already_hard:
                stats.hard_quarantined += 1
                logger.warning(
                    "conversation %s hard-quarantined after %d "
                    "TranscriptRejected: %s",
                    storage_key,
                    reject_count,
                    reason,
                )
        return consumed
    became_hard = record["reject_count"] >= max_rejects
    record["hard"] = became_hard
    consumed = False
    if can_notify:
        consumed = True
        record["notified"] = await _send_quarantine_notice(bot, chat_id, reason, send_timeout)
        if not record["notified"]:
            stats.failed += 1
    if await _persist_quarantine(session_manager, storage_key, record):
        stats.quarantined += 1
        if became_hard:
            stats.hard_quarantined += 1
            logger.warning(
                "conversation %s hard-quarantined after %d TranscriptRejected: %s",
                storage_key,
                record["reject_count"],
                reason,
            )
    return consumed


def _wakeup_claims(
    wakeup_defer: Any,
    current: Mapping[str, Any],
    session_id: str,
    replay: TranscriptQueueReplay,
    user_id: int,
    chat_id: int,
    storage_key: Any,
) -> bool:
    """Fail-safe wrapper around the #620 wakeup-first deferral predicate.

    A predicate failure gives no evidence the wakeup will actually claim the
    notifications, so the only safe answer is False: deliver the raw replay
    now rather than risk a permanently undelivered notification.
    """
    try:
        return bool(wakeup_defer(current, session_id, replay, user_id, chat_id))
    except Exception as error:
        logger.warning(
            "Dead-session wakeup deferral check failed for conversation %s: %s; "
            "delivering raw replay",
            storage_key,
            type(error).__name__,
        )
        return False


async def recover_dead_session_notifications(  # noqa: C901 -- #348 baseline hotspot
    bot: Any,
    session_manager: Any,
    project_handler: Any,
    conversations_dir: Optional[Path],
    *,
    max_sessions: int = DEFAULT_MAX_SESSIONS,
    max_notifications_per_conversation: int = DEFAULT_MAX_NOTIFICATIONS_PER_CONVERSATION,
    max_delivery_attempts_per_scan: int = DEFAULT_MAX_DELIVERY_ATTEMPTS_PER_SCAN,
    marker_retention: int = DEFAULT_MARKER_RETENTION,
    send_timeout: float = DEFAULT_SEND_TIMEOUT,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
    max_rejects: Optional[int] = None,
    root_retry_attempts: int = DEFAULT_ROOT_RETRY_ATTEMPTS,
    root_retry_backoff_seconds: float = DEFAULT_ROOT_RETRY_BACKOFF_SECONDS,
    wakeup_defer: Optional[Any] = None,
    scan_cache: Optional[Dict[str, Any]] = None,
) -> RecoveryStats:
    """Scan persisted dead sessions once and deliver bounded terminal notices.

    ``wakeup_defer`` (#620, optional sync callable
    ``(current_session, session_id, replay, user_id, chat_id) -> bool``) is
    the wakeup-first hand-off: when it returns True for a conversation with
    pending notifications, this scan skips that conversation's raw replay and
    lets the opt-in dead-session wakeup claim it. ``None`` (the default, and
    always when ``CCC_DEAD_SESSION_WAKEUP`` is off) keeps behavior exactly as
    before. Deferral never consumes anything — the notifications stay in the
    transcript FIFO, so unless a wakeup turn dequeues them a later scan
    delivers them raw; a predicate error also falls back to raw delivery.

    ``scan_cache`` (optional mutable mapping owned by the periodic caller)
    remembers, per conversation, the transcript file identity a fully handled
    scan last saw. An unchanged append-only transcript cannot produce new
    notifications, so matching identities skip the full JSONL parse — this
    scan runs every interval over up to ``max_sessions`` transcripts forever,
    and re-parsing megabytes of unchanged history dominated its cost. Entries
    are only written after a pass that left nothing behind (no failed
    delivery, no per-scan budget cut, no quarantine, no wakeup deferral), so
    any incomplete pass keeps rescanning until it completes.

    ``max_rejects`` bounds the consecutive content rejects before a hard
    quarantine (#423). ``None`` (the default; no bridge caller passes a
    value) reads ``recovery_max_rejects()`` on each scan, the same way
    ``CCC_DEAD_SESSION_RECOVERY`` is read, so ``CCC_DEAD_SESSION_MAX_REJECTS``
    takes effect; unset, it is ``DEFAULT_MAX_TRANSCRIPT_REJECTS`` (#3137).
    """
    stats = RecoveryStats()
    if not recovery_enabled() or not conversations_dir:
        return stats
    reject_bound = recovery_max_rejects() if max_rejects is None else max_rejects
    try:
        sessions = await session_manager.list_sessions()
    except Exception as error:
        logger.warning("Dead-session recovery could not enumerate sessions: %s", type(error).__name__)
        stats.rejected += 1
        return stats
    if not isinstance(sessions, dict):
        stats.rejected += 1
        return stats

    delivery_attempts = 0
    for raw_key, snapshot in sorted(sessions.items(), key=lambda item: str(item[0]))[
        :max_sessions
    ]:
        try:
            storage_key, user_id, chat_id = parse_conversation_route(raw_key)
            if not isinstance(snapshot, dict):
                raise ValueError("invalid session entry")
            if not _uses_claude_transcript(snapshot):
                continue
            session_id = _validated_session_id(snapshot.get("session_id"))
        except (ValueError, TranscriptRejected):
            stats.rejected += 1
            continue

        lock = project_handler._get_conversation_lock(user_id, chat_id)
        try:
            await asyncio.wait_for(lock.acquire(), timeout=lock_timeout)
        except asyncio.TimeoutError:
            stats.skipped_locked += 1
            continue
        try:
            try:
                current = await session_manager.get_session(storage_key)
            except Exception:
                stats.rejected += 1
                continue
            try:
                if not _uses_claude_transcript(current):
                    continue
            except ValueError:
                stats.rejected += 1
                continue
            if current.get("session_id") != session_id:
                continue
            markers_value = current.get(MARKER_KEY, [])
            if not isinstance(markers_value, list) or any(
                not isinstance(value, str) for value in markers_value
            ):
                stats.rejected += 1
                continue
            markers = list(markers_value[-marker_retention:])
            quarantine = _valid_quarantine(current.get(QUARANTINE_KEY), session_id)
            path: Optional[Path] = None
            try:
                path = await _resolve_transcript_path_with_retry(
                    Path(conversations_dir),
                    session_id,
                    retry_attempts=root_retry_attempts,
                    retry_backoff_seconds=root_retry_backoff_seconds,
                )
                blocked_hard = quarantine is not None and quarantine.get("hard") is True
                if quarantine is not None and (
                    blocked_hard or quarantine_blocks_scan(quarantine, session_id, path)
                ):
                    # Rejected transcript: never parse it again. A hard
                    # quarantine (#423) blocks regardless of file-identity drift;
                    # an identity match blocks the unchanged file. Only the
                    # identity-match path retries a pending owner notice within
                    # the send budget — a hard quarantine has already notified
                    # and must never re-notify.
                    stats.quarantine_skipped += 1
                    if (
                        not blocked_hard
                        and not quarantine.get("notified")
                        and delivery_attempts < max_delivery_attempts_per_scan
                    ):
                        delivery_attempts += 1
                        if await _send_quarantine_notice(
                            bot, chat_id, str(quarantine["reason"]), send_timeout
                        ):
                            await _persist_quarantine(
                                session_manager,
                                storage_key,
                                dict(quarantine, notified=True),
                            )
                        else:
                            stats.failed += 1
                    continue
                identity = _transcript_file_identity(path)
                if (
                    scan_cache is not None
                    and quarantine is None
                    and identity is not None
                    and scan_cache.get(storage_key) == (session_id, identity)
                ):
                    stats.skipped_unchanged += 1
                    continue
                if wakeup_defer is None:
                    replay = None
                    notifications = await asyncio.to_thread(
                        scan_transcript, path, session_id
                    )
                else:
                    # Wakeup-first (#620): a single parse still, but expose the
                    # replayed FIFO to the deferral predicate, which needs the
                    # enqueue/assistant timestamps scan_transcript discards.
                    replay = await asyncio.to_thread(
                        replay_transcript_queue, path, session_id
                    )
                    notifications = [
                        item
                        for content, _ts in replay.pending
                        if (item := _task_notification(content))
                    ]
            except TranscriptRejected as error:
                if await _quarantine_transcript(
                    bot=bot,
                    session_manager=session_manager,
                    storage_key=storage_key,
                    chat_id=chat_id,
                    session_id=session_id,
                    reason=str(error) or type(error).__name__,
                    path=path,
                    existing=quarantine,
                    stats=stats,
                    can_notify=delivery_attempts < max_delivery_attempts_per_scan,
                    send_timeout=send_timeout,
                    max_rejects=reject_bound,
                ):
                    delivery_attempts += 1
                continue
            quarantine_lifted = True
            if quarantine is not None:
                # The transcript changed and parses again — lift the stale
                # quarantine so this conversation resumes normal recovery.
                quarantine_lifted = await _persist_quarantine(
                    session_manager, storage_key, None
                )
            stats.scanned += 1
            if (
                replay is not None
                and notifications
                # A lift that failed to persist leaves the stale quarantine
                # record visible to the wakeup scan, which would skip the
                # conversation; deferring would then strand the notification.
                and quarantine_lifted
                and _wakeup_claims(
                    wakeup_defer,
                    current,
                    session_id,
                    replay,
                    user_id,
                    chat_id,
                    storage_key,
                )
            ):
                stats.deferred_wakeup += 1
                logger.info(
                    "Dead-session recovery deferred raw replay to wakeup for "
                    "conversation %s: session=%s pending=%d",
                    storage_key,
                    session_id,
                    len(notifications),
                )
                continue
            sent_here = 0
            for item in notifications:
                marker = notification_marker(session_id, item)
                if marker in markers:
                    stats.duplicate += 1
                    continue
                if sent_here >= max_notifications_per_conversation:
                    break
                if delivery_attempts >= max_delivery_attempts_per_scan:
                    return stats
                delivery_attempts += 1
                try:
                    await asyncio.wait_for(
                        bot.send_message(chat_id=chat_id, text=format_notification(item)),
                        timeout=send_timeout,
                    )
                except Exception as error:
                    logger.warning(
                        "Dead-session Telegram delivery failed for conversation %s: %s",
                        storage_key,
                        type(error).__name__,
                    )
                    stats.failed += 1
                    break
                markers.append(marker)
                markers = markers[-marker_retention:]
                try:
                    await session_manager.update_session(
                        storage_key, {MARKER_KEY: list(markers)}
                    )
                except Exception as error:
                    logger.warning(
                        "Dead-session marker persistence failed for conversation %s: %s",
                        storage_key,
                        type(error).__name__,
                    )
                    stats.failed += 1
                    break
                stats.delivered += 1
                sent_here += 1
            else:
                # The pass handled everything this transcript holds (every
                # break path above skips this else): until the file identity
                # changes, a rescan can only rediscover markered duplicates.
                if (
                    scan_cache is not None
                    and quarantine is None
                    and identity is not None
                ):
                    scan_cache[storage_key] = (session_id, identity)
        finally:
            lock.release()
    return stats


async def run_periodic_dead_session_recovery(
    bot: Any,
    session_manager: Any,
    project_handler: Any,
    conversations_dir: Optional[Path],
    stop_event: asyncio.Event,
    on_stats: Optional[Any] = None,
    wakeup_tick: Optional[Any] = None,
    wakeup_defer: Optional[Any] = None,
) -> None:
    """Run one bounded scan per interval until the lifecycle stop event is set.

    ``on_stats`` (optional sync callable) receives each tick's ``RecoveryStats``
    so the caller can surface counters (e.g. quarantined transcripts) in health
    reporting without this module importing bridge internals.

    ``wakeup_tick`` (optional async callable) runs after each recovery scan on
    the same cadence — the #364 P2 dead-session wakeup reuses this loop instead
    of adding a second periodic scanner. ``None`` (the default, and whenever the
    opt-in wakeup flag is off) keeps this loop's behavior unchanged.

    ``wakeup_defer`` (optional sync callable, see
    ``recover_dead_session_notifications``) is the #620 wakeup-first hand-off,
    forwarded to every scan; recovery runs before ``wakeup_tick`` within each
    interval, so a deferred conversation can be claimed by the wakeup on the
    same tick.
    """
    interval = recovery_interval()
    # Per-conversation transcript identity of the last fully handled scan;
    # lives for the loop's lifetime so unchanged transcripts stop being
    # re-parsed every tick (see recover_dead_session_notifications).
    scan_cache: Dict[str, Any] = {}
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
            continue
        except asyncio.TimeoutError:
            pass
        try:
            stats = await recover_dead_session_notifications(
                bot,
                session_manager,
                project_handler,
                conversations_dir,
                wakeup_defer=wakeup_defer,
                scan_cache=scan_cache,
            )
            if on_stats is not None:
                on_stats(stats)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # pragma: no cover - final fail-open boundary
            logger.warning("Dead-session recovery tick failed: %s", type(error).__name__)
        if wakeup_tick is None:
            continue
        try:
            await wakeup_tick()
        except asyncio.CancelledError:
            raise
        except Exception as error:  # pragma: no cover - final fail-open boundary
            logger.warning("Dead-session wakeup tick failed: %s", type(error).__name__)
