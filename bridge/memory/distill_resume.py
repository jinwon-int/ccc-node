"""Where the next distill job of a thread starts reading (#3402).

The position is not stored anywhere of its own: it is derived from the distill
journal, so it moves only when an extraction has succeeded. Jobs of one thread
run one after another; a range whose extraction ended for good is read again by
the next job, and is skipped once it has failed ``MAX_RANGE_FAILURES`` times so
that one bad range cannot stop the thread.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import logging

from .distill_types import (
    CodexTranscriptSnapshot,
    DistillJob,
    DistillJobStatus,
    SnapshotResume,
)

logger = logging.getLogger(__name__)

MAX_RANGE_FAILURES = 2

_UNFINISHED = frozenset(
    {
        DistillJobStatus.RUNNING_SNAPSHOT,
        DistillJobStatus.SNAPSHOT_DONE,
        DistillJobStatus.RUNNING_EXTRACTION,
        DistillJobStatus.EXTRACTION_RETRYABLE_FAILED,
    }
)


@dataclass(frozen=True, slots=True)
class ResumePlan:
    """``wait``: an earlier job of this thread has not finished extraction yet."""

    wait: bool
    resume: SnapshotResume


def _captured(snapshot: CodexTranscriptSnapshot) -> datetime:
    parsed = datetime.fromisoformat(snapshot.captured_at.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def plan_resume(job: DistillJob, jobs: Iterable[DistillJob]) -> ResumePlan:
    """Derive the start of ``job`` from the other jobs of its thread and route."""

    siblings = [
        other
        for other in jobs
        if other.job_id != job.job_id
        and other.provider == job.provider
        and other.thread_id == job.thread_id
        and other.memory_scope == job.memory_scope
    ]
    if any(other.status in _UNFINISHED for other in siblings):
        return ResumePlan(True, SnapshotResume())

    done = [
        other.snapshot
        for other in siblings
        if other.status is DistillJobStatus.EXTRACTION_DONE and other.snapshot is not None
    ]
    # Jobs written before the switch was on have no span. They still say up to
    # when the thread was read, so switching on re-reads nothing.
    since = max(done, key=_captured).captured_at if done else None
    spans = [snapshot.span for snapshot in done if snapshot.span is not None]
    last = max(spans, key=lambda span: span.end) if spans else None

    failed = [
        other.snapshot.span
        for other in siblings
        if other.status is DistillJobStatus.EXTRACTION_TERMINAL_FAILED
        and other.snapshot is not None
        and other.snapshot.span is not None
    ]
    while True:
        # Before the first success a thread has no position of its own, so its
        # failed ranges are recognised by where they themselves started.
        start = last.end if last is not None else min((s.start for s in failed), default=0)
        stuck = [span for span in failed if span.start == start and span.end > start]
        if len(stuck) < MAX_RANGE_FAILURES:
            break
        last = min(stuck, key=lambda span: span.end)
        logger.warning(
            "distill range skipped after %d failed extractions: thread %s bytes %d-%d",
            len(stuck),
            job.thread_hash[:12],
            last.start,
            last.end,
        )
    if last is None:
        return ResumePlan(False, SnapshotResume(since=since))
    return ResumePlan(False, SnapshotResume(last.end, last.anchor, since))


def continuation_discriminator(job: DistillJob) -> str:
    """Stable id of the job that reads what ``job`` had to leave behind."""

    digest = hashlib.sha256(job.job_id.encode("ascii")).hexdigest()
    return f"continue-v1-{digest}"


__all__ = [
    "MAX_RANGE_FAILURES",
    "ResumePlan",
    "continuation_discriminator",
    "plan_resume",
]
