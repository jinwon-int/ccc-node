"""Unit tests for the durable yield-and-continue queue (#1113)."""

from __future__ import annotations

import fcntl
import logging
import multiprocessing
import os
import stat
import sys
from pathlib import Path

import pytest

from telegram_bot.core import continuation
from telegram_bot.core.continuation import (
    MAX_CONSECUTIVE_FAILURES,
    STATE_CANCELLED,
    STATE_CAP_HOLD,
    STATE_PENDING,
    STATE_RUNNING,
    ContinuationQueue,
    ContinuationValidationError,
    default_queue_path,
    validate_prompt,
)


class Clock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _queue(tmp_path: Path, clock: Clock) -> ContinuationQueue:
    return ContinuationQueue(default_queue_path(tmp_path), clock=clock)


def _register(queue: ContinuationQueue, **overrides) -> tuple[str, list[str]]:
    params = {
        "user_id": 7,
        "chat_id": 70,
        "session_id": "sess-1",
        "prompt": "open the content PR next",
    }
    params.update(overrides)
    return queue.register(**params)


def test_prompt_validation_is_bounded() -> None:
    with pytest.raises(ContinuationValidationError):
        validate_prompt("   ")
    with pytest.raises(ContinuationValidationError):
        validate_prompt("x" * 4001)
    assert validate_prompt("  many\n\nspaces   here ") == "many spaces here"


def test_first_write_creates_private_parent_under_umask_0002(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "continuation"
    queue = ContinuationQueue(default_queue_path(parent), clock=Clock())
    previous_umask = os.umask(0o002)
    try:
        _register(queue)
    finally:
        os.umask(previous_umask)

    assert stat.S_IMODE(parent.stat().st_mode) == 0o700
    assert stat.S_IMODE((parent / "queue.json").stat().st_mode) == 0o600


def test_register_replaces_pending_but_never_the_running_turn(
    tmp_path: Path,
) -> None:
    clock = Clock()
    queue = _queue(tmp_path, clock)
    first, _ = _register(queue)
    queue.mark_running(first)

    # A second registration inside the same turn replaces nothing running...
    second, replaced = _register(queue)
    assert replaced == []
    assert queue.get(first)["state"] == STATE_RUNNING
    assert queue.get(second)["state"] == STATE_PENDING

    # ...and a third replaces only the still-pending one.
    third, replaced = _register(queue)
    assert replaced == [second]
    assert queue.get(second)["state"] == STATE_CANCELLED
    assert queue.get(first)["state"] == STATE_RUNNING
    assert queue.get(third)["state"] == STATE_PENDING


def test_register_preserves_the_failure_counter_until_success_or_owner_action(
    tmp_path: Path,
) -> None:
    """A register-then-crash loop also registers — registration must not re-arm."""
    clock = Clock()
    queue = _queue(tmp_path, clock)
    cid, _ = _register(queue)
    queue.mark_running(cid)
    assert queue.mark_failed(cid, "boom") == 1
    cid2, _ = _register(queue)
    queue.mark_running(cid2)
    assert queue.mark_failed(cid2, "boom") == 2

    _register(queue)  # a new bundle alone does not reset the loop-guard
    assert queue.counter_for(7, 70)["consecutive_failures"] == 2

    queue.cancel_for(7, 70)  # /stop is the owner's reset
    assert queue.counter_for(7, 70)["consecutive_failures"] == 0


def test_mark_running_counts_daily_starts_and_rolls_over(tmp_path: Path) -> None:
    clock = Clock()
    queue = _queue(tmp_path, clock)
    cid, _ = _register(queue)
    assert queue.mark_running(cid) is True
    counter = queue.counter_for(7, 70)
    assert counter["count"] == 1
    day = counter["day"]

    queue.mark_done(cid)
    clock.advance(25 * 60 * 60)  # next UTC day
    cid2, _ = _register(queue)
    queue.mark_running(cid2)
    counter = queue.counter_for(7, 70)
    assert counter["day"] != day
    assert counter["count"] == 1


def test_done_resets_consecutive_failures(tmp_path: Path) -> None:
    clock = Clock()
    queue = _queue(tmp_path, clock)
    cid, _ = _register(queue)
    queue.mark_running(cid)
    queue.mark_failed(cid, "boom")
    cid2, _ = _register(queue)
    queue.mark_running(cid2)
    queue.mark_failed(cid2, "boom")
    assert queue.counter_for(7, 70)["consecutive_failures"] == 2

    cid3, _ = _register(queue)
    queue.mark_running(cid3)
    queue.mark_done(cid3)
    assert queue.counter_for(7, 70)["consecutive_failures"] == 0


def test_cap_hold_repend_rearms_pending_and_the_daily_counter(
    tmp_path: Path,
) -> None:
    clock = Clock()
    queue = _queue(tmp_path, clock)
    cid, _ = _register(queue)
    queue.mark_running(cid)
    queue.mark_done(cid)
    pending, _ = _register(queue)

    assert queue.mark_cap_hold(pending) is True
    assert queue.get(pending)["state"] == STATE_CAP_HOLD
    assert queue.pending() == []

    repended = queue.repend_cap_holds(7, 70)
    assert repended == [pending]
    assert queue.get(pending)["state"] == STATE_PENDING
    counter = queue.counter_for(7, 70)
    assert counter["count"] == 0
    assert counter["consecutive_failures"] == 0


def test_cap_hold_with_reason_names_it_without_touching_the_counter(
    tmp_path: Path,
) -> None:
    clock = Clock()
    queue = _queue(tmp_path, clock)
    cid, _ = _register(queue)
    queue.mark_running(cid)
    failures = queue.mark_failed(cid, "boom")
    assert failures == 1

    pending, _ = _register(queue)
    assert queue.mark_cap_hold(pending, reason="consecutive-failure-limit") is True
    rec = queue.get(pending)
    assert rec["state"] == STATE_CAP_HOLD
    assert rec["last_error"] == "consecutive-failure-limit"
    # The guard parks the chain; re-arming is /continue, not a side effect.
    assert queue.counter_for(7, 70)["consecutive_failures"] == 1


def test_cancel_for_clears_pending_and_running_and_resets_failures(
    tmp_path: Path,
) -> None:
    clock = Clock()
    queue = _queue(tmp_path, clock)
    running, _ = _register(queue)
    queue.mark_running(running)
    pending, _ = _register(queue)
    other, _ = _register(queue, user_id=9, chat_id=90)

    cancelled = queue.cancel_for(7, 70, include_running=True)

    assert set(cancelled) == {running, pending}
    assert queue.get(running)["state"] == STATE_CANCELLED
    assert queue.get(pending)["state"] == STATE_CANCELLED
    # Another conversation's queue is never touched.
    assert queue.get(other)["state"] == STATE_PENDING


def test_cancel_for_without_running_keeps_the_in_flight_turn(tmp_path: Path) -> None:
    clock = Clock()
    queue = _queue(tmp_path, clock)
    running, _ = _register(queue)
    queue.mark_running(running)

    cancelled = queue.cancel_for(7, 70)

    assert cancelled == []
    assert queue.get(running)["state"] == STATE_RUNNING


def test_terminal_records_prune_after_retention(tmp_path: Path) -> None:
    clock = Clock()
    queue = _queue(tmp_path, clock)
    cid, _ = _register(queue)
    queue.mark_running(cid)
    queue.mark_done(cid)
    clock.advance(25 * 60 * 60)

    _register(queue)  # triggers the prune on the next mutation
    assert queue.get(cid) is None


def test_max_consecutive_failures_constant_is_three() -> None:
    assert MAX_CONSECUTIVE_FAILURES == 3


# --- cross-process lock (#3137) ------------------------------------------------


def _register_many(path: str, worker: int, count: int) -> None:
    # A distinct conversation per registration, so no register replaces
    # another and every one of them must survive in the file.
    queue = ContinuationQueue(Path(path))
    for i in range(count):
        queue.register(
            user_id=7,
            chat_id=worker * 1000 + i,
            session_id=None,
            prompt=f"bundle {worker}-{i}",
        )


@pytest.mark.skipif(
    sys.platform == "win32" or "fork" not in multiprocessing.get_all_start_methods(),
    reason="needs POSIX flock and fork",
)
def test_concurrent_writers_in_separate_processes_lose_nothing(tmp_path: Path) -> None:
    # continuation_cli registers/cancels from the agent's process while the
    # bridge's monitor mutates the same queue.json; a per-object
    # threading.Lock let the later os.replace drop the earlier change.
    path = default_queue_path(tmp_path)
    ctx = multiprocessing.get_context("fork")
    workers, count = 4, 15
    procs = [ctx.Process(target=_register_many, args=(str(path), w, count)) for w in range(workers)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(60)
        assert proc.exitcode == 0

    records = ContinuationQueue(path).records()
    assert len(records) == workers * count
    assert {rec["state"] for rec in records} == {STATE_PENDING}
    lock = path.with_name(path.name + ".lock")
    assert stat.S_IMODE(os.stat(lock).st_mode) == 0o600


def test_a_held_lock_times_out_fail_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(continuation, "_FILE_LOCK_TIMEOUT_SECONDS", 0.1)
    path = default_queue_path(tmp_path)
    queue = ContinuationQueue(path)
    _register(queue, chat_id=1)
    lock = path.with_name(path.name + ".lock")
    fd = os.open(lock, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with caplog.at_level(logging.WARNING, logger=continuation.logger.name):
            cid, _ = _register(queue, chat_id=2)
    finally:
        os.close(fd)
    assert "lock timed out" in caplog.text
    assert queue.get(cid)["state"] == STATE_PENDING


def test_an_unusable_lock_file_does_not_block_the_write(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = default_queue_path(tmp_path)
    lock = path.with_name(path.name + ".lock")
    lock.symlink_to(tmp_path / "elsewhere")
    queue = ContinuationQueue(path)
    with caplog.at_level(logging.WARNING, logger=continuation.logger.name):
        cid, _ = _register(queue, chat_id=3)
    assert "lock unavailable" in caplog.text
    assert queue.get(cid)["state"] == STATE_PENDING
    assert not (tmp_path / "elsewhere").exists()
