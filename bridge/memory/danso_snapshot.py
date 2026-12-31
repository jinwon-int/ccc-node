"""Read a locked, exact native journal; never search another audience's files."""

from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import uuid

from .distill_types import (
    CodexTranscriptSnapshot,
    SnapshotResume,
    SnapshotSpan,
    SnapshotUnavailableError,
    TranscriptBounds,
    TranscriptMessage,
)
from .piri_snapshot import _collect_messages, _parse_candidate, _timestamp

MAX_JOURNAL_BYTES = 16 * 1024 * 1024


def _read_locked(directory: Path, session_id: str):
    if str(uuid.UUID(session_id)) != session_id:
        raise ValueError("invalid Danso session id")
    if not directory.is_absolute() or ".." in directory.parts:
        raise ValueError("invalid Danso journal directory")
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in directory.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        parent = os.fstat(descriptor)
        if parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) != 0o700:
            raise ValueError("unsafe Danso journal directory")
        file = os.open(
            session_id + ".jsonl", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor
        )
        try:
            metadata = os.fstat(file)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.getuid()
                or metadata.st_nlink != 1
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or not 0 < metadata.st_size <= MAX_JOURNAL_BYTES
            ):
                raise ValueError("unsafe Danso journal")
            # Native Session::open holds the same flock through the whole run.
            fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
            payload = os.pread(file, metadata.st_size + 1, 0)
            if (
                len(payload) != metadata.st_size
                or os.fstat(file).st_mtime_ns != metadata.st_mtime_ns
            ):
                raise SnapshotUnavailableError("Danso journal changed")
        finally:
            os.close(file)
    except FileNotFoundError:
        raise SnapshotUnavailableError("Danso journal unavailable") from None
    finally:
        os.close(descriptor)
    return payload, metadata


def _validate_payload(payload, cwd):
    """Validate the whole journal; return the offset after its last settled row.

    A row is settled when no tool call or operation is open. Calls left open
    when a new user message arrives belong to a turn that is over: they never
    settle, and must not hide everything said after them.
    """
    if not payload.endswith(b"\n"):
        raise SnapshotUnavailableError("Danso journal is incomplete")
    try:
        lines = payload.splitlines(keepends=True)
        rows = [json.loads(line) for line in lines]
        if (
            rows[0].get("type") != "session"
            or rows[0].get("version") != 3
            or rows[0].get("cwd") != str(cwd)
        ):
            raise ValueError("Danso journal identity mismatch")
        # Native header UUID is independent of the bridge filename UUID.
        native_id = rows[0].get("id")
        if not isinstance(native_id, str) or str(uuid.UUID(native_id)) != native_id:
            raise ValueError("invalid native journal identity")
        calls, results, started, settled = set(), set(), set(), set()
        abandoned_calls, abandoned_starts = 0, 0
        offset = settled_end = len(lines[0])
        for line, row in zip(lines[1:], rows[1:]):
            _recovery_row(row, calls, results, started, settled)
            offset += len(line)
            # results is a subset of calls, so the sizes tell how many are open.
            open_calls = len(calls) - len(results)
            if row.get("type") == "message" and row["message"].get("role") == "user":
                abandoned_calls, abandoned_starts = open_calls, len(started)
            abandoned_calls = min(abandoned_calls, open_calls)
            abandoned_starts = min(abandoned_starts, len(started))
            if open_calls == abandoned_calls and len(started) == abandoned_starts:
                settled_end = offset
        return settled_end, bool(started or calls != results)
    except (KeyError, TypeError, AttributeError, json.JSONDecodeError, UnicodeError):
        raise ValueError("invalid Danso journal") from None


def _recovery_row(row, calls, results, started, settled):
    if row.get("type") == "message":
        message = row["message"]
        if message.get("role") == "assistant" and isinstance(message.get("content"), list):
            for block in message["content"]:
                if block.get("type") == "toolCall":
                    ident = block["id"]
                    if not isinstance(ident, str) or not ident or ident in calls:
                        raise ValueError("invalid tool call identity")
                    calls.add(ident)
        if message.get("role") == "toolResult":
            ident = message["toolCallId"]
            if ident not in calls or ident in results:
                raise ValueError("invalid tool result")
            results.add(ident)
    if row.get("type") == "custom" and row.get("customType") == "danso.operation.v1":
        _operation(row["data"], calls, results, started, settled)


def _operation(data, calls, results, started, settled):
    ident, state = data["toolCallId"], data["state"]
    if ident not in calls:
        raise ValueError("orphan operation")
    if state == "started":
        if ident in results or ident in started or ident in settled:
            raise ValueError("invalid operation start")
        started.add(ident)
    elif state == "settled":
        if ident not in results or ident not in started or ident in settled:
            raise ValueError("invalid operation settlement")
        started.remove(ident)
        settled.add(ident)
    else:
        raise ValueError("invalid operation state")


def _resume_offset(payload, resume, *, fallback):
    """Offset of the first row this thread has not had extracted yet."""
    start, anchor = resume.offset, resume.anchor
    if (
        start is not None
        and 0 < start <= len(payload)
        and payload[start - 1 : start] == b"\n"
        and _row_anchor(payload, start) == anchor
    ):
        return start
    offset = len(payload.split(b"\n", 1)[0]) + 1  # the session header
    if resume.since is None:
        return offset
    # No usable position: jobs from before resuming, or a rewritten journal.
    _, since = _timestamp(resume.since, fallback=fallback)
    position = offset
    for line in payload[offset:].splitlines(keepends=True):
        position += len(line)
        stamp = json.loads(line).get("timestamp")
        if stamp is not None and _timestamp(stamp, fallback=fallback)[1] <= since:
            offset = position
    return offset


def _row_anchor(payload, end):
    begin = payload.rfind(b"\n", 0, end - 1) + 1
    return hashlib.sha256(payload[begin:end]).hexdigest()


def _serialized_bytes(message):
    """Bytes this message takes in the extraction input, separator included."""
    value = {"role": message.role, "text": message.text}
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()) + 1


def _collect_forward(payload, start, stop, *, metadata, limits, captured, max_serialized_bytes):
    """Oldest-first messages from ``start`` that fit one extraction input.

    Whole messages only: the first one that does not fit starts the next chunk.
    ``max_turns`` and ``max_items`` do not apply, because nothing is left out by
    stopping early; the message and age bounds are the same as for a tail read.
    """
    fallback = datetime.fromtimestamp(metadata.st_mtime, tz=timezone.utc)
    messages: list[TranscriptMessage] = []
    count = serialized = 0
    truncated = False
    end = start
    for line in payload[start:stop].splitlines(keepends=True):
        candidate, was_truncated = _parse_candidate(
            line, fallback=fallback, captured=captured, limits=limits
        )
        if candidate is not None:
            message = TranscriptMessage(candidate.role, candidate.text, candidate.timestamp)
            size = len(message.text.encode())
            encoded = _serialized_bytes(message)
            if messages and (
                len(messages) >= limits.max_messages
                or count + size > limits.max_bytes
                or serialized + encoded > max_serialized_bytes
            ):
                return tuple(messages), count, end, True, truncated
            messages.append(message)
            count += size
            serialized += encoded
        truncated = truncated or was_truncated
        end += len(line)
    return tuple(messages), count, end, False, truncated


def read_danso_snapshot(
    directory: Path,
    session_id: str,
    *,
    bounds: TranscriptBounds,
    cwd: Path,
    resume: SnapshotResume | None = None,
    max_serialized_bytes: int | None = None,
) -> CodexTranscriptSnapshot:
    """Read the newest bounded window, or with ``resume`` the next unread range.

    A resumed read stops at the last settled row instead of refusing a journal
    whose final tool call never finished.
    """
    payload, metadata = _read_locked(directory, session_id)
    settled_end, unresolved = _validate_payload(payload, cwd)
    captured = datetime.now(timezone.utc)
    thread_hash = hashlib.sha256(session_id.encode()).hexdigest()
    if resume is None:
        if unresolved:
            raise SnapshotUnavailableError("Danso journal has unresolved operations")
        messages, count, last, truncated = _collect_messages(
            payload, metadata=metadata, limits=bounds, captured=captured
        )
        return CodexTranscriptSnapshot(
            thread_hash, last, messages, count, truncated, captured.isoformat()
        )
    start = _resume_offset(
        payload, resume, fallback=datetime.fromtimestamp(metadata.st_mtime, tz=timezone.utc)
    )
    messages, count, end, more, truncated = _collect_forward(
        payload,
        start,
        max(start, settled_end),
        metadata=metadata,
        limits=bounds,
        captured=captured,
        max_serialized_bytes=max_serialized_bytes or bounds.max_bytes,
    )
    return CodexTranscriptSnapshot(
        thread_hash,
        None,
        messages,
        count,
        truncated,
        captured.isoformat(),
        SnapshotSpan(start, end, _row_anchor(payload, end), more),
    )
