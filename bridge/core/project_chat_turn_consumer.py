"""Typed event-stream consumption for one provider-neutral agent turn."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from functools import partial
from typing import Protocol

from telegram_bot.core.agent_runtime import AgentEvent
from telegram_bot.core.pending_run import PendingRunProbe, PendingRunProgress
from telegram_bot.core.project_chat_event_stream import (
    EventWaitTimeout,
    TimeoutPreservingEventReader,
)
from telegram_bot.core.project_chat_turn_state import TurnEventState


logger = logging.getLogger(__name__)


class ClosableAgentEventStream(Protocol):
    """The normalized turn stream consumed and then explicitly closed."""

    def __aiter__(self) -> ClosableAgentEventStream: ...

    async def __anext__(self) -> AgentEvent: ...

    async def aclose(self) -> None: ...


class TurnEventDirective(str, Enum):
    """Tell the consumer whether the caller still accepts stream events."""

    CONTINUE = "continue"
    STOP = "stop"


class TurnStreamOutcome(str, Enum):
    """Why the event consumer returned to the request orchestrator."""

    COMPLETED = "completed"
    ADMISSION_TIMEOUT = "admission-timeout"
    APPROVAL_STALL = "approval-stall"
    TERMINAL_STALL = "terminal-stall"
    DELEGATED_TASK_STALL = "delegated-task-stall"
    SILENT_STALL = "silent-stall"


TurnEventEffect = Callable[[AgentEvent, float], Awaitable[TurnEventDirective]]
AsyncAction = Callable[[], Awaitable[None]]
TimeoutAction = Callable[[TurnStreamOutcome], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class _TimeoutSelection:
    seconds: float
    outcome: TurnStreamOutcome


@dataclass(frozen=True, slots=True)
class _BoundedRead:
    event: AgentEvent | None
    timed_out: bool


def _select_timeout(
    *,
    state: TurnEventState,
    has_text: bool,
    now: float,
    admission_timeout_seconds: float,
    approval_stall_seconds: float,
    terminal_stall_seconds: float,
    delegated_task_stall_seconds: float,
    silent_stall_seconds: float = 0.0,
) -> _TimeoutSelection | None:
    if not state.admitted and admission_timeout_seconds > 0:
        return _TimeoutSelection(
            admission_timeout_seconds,
            TurnStreamOutcome.ADMISSION_TIMEOUT,
        )
    candidates: list[_TimeoutSelection] = []
    if state.approval_pending and approval_stall_seconds > 0:
        pending_since = state.approval_pending_since
        elapsed = max(0.0, now - pending_since) if pending_since is not None else 0.0
        candidates.append(
            _TimeoutSelection(
                max(0.0, approval_stall_seconds - elapsed),
                TurnStreamOutcome.APPROVAL_STALL,
            )
        )
    if state.delegated_tasks_active > 0 and delegated_task_stall_seconds > 0:
        oldest_started_at = state.delegated_tasks_oldest_started_at
        elapsed = max(0.0, now - oldest_started_at) if oldest_started_at is not None else 0.0
        candidates.append(
            _TimeoutSelection(
                max(0.0, delegated_task_stall_seconds - elapsed),
                TurnStreamOutcome.DELEGATED_TASK_STALL,
            )
        )
    if (
        terminal_stall_seconds > 0
        and has_text
        and state.busy_depth <= 0
        and not state.approval_pending
        and state.delegated_tasks_active <= 0
    ):
        started_at = state.terminal_stall_started_at
        elapsed = max(0.0, now - started_at) if started_at is not None else 0.0
        candidates.append(
            _TimeoutSelection(
                max(0.0, terminal_stall_seconds - elapsed),
                TurnStreamOutcome.TERMINAL_STALL,
            )
        )
    if (
        silent_stall_seconds > 0
        and not has_text
        and state.busy_depth <= 0
        and not state.approval_pending
        and state.delegated_tasks_active <= 0
    ):
        # Admitted (an approval request or tool frame reached the turn) but
        # the agent has never spoken and nothing is running or pending: the
        # terminal guard cannot arm without text and the admission guard is
        # already satisfied, so without this bound the read waits for the
        # whole process timeout (#2442). Same silence clock as the terminal
        # guard — every accepted event re-arms it.
        started_at = state.terminal_stall_started_at
        elapsed = max(0.0, now - started_at) if started_at is not None else 0.0
        candidates.append(
            _TimeoutSelection(
                max(0.0, silent_stall_seconds - elapsed),
                TurnStreamOutcome.SILENT_STALL,
            )
        )
    if not candidates:
        return None
    return min(candidates, key=lambda candidate: candidate.seconds)


def _admission_extension(
    probe: PendingRunProbe | None,
    *,
    admission_timeout_seconds: float,
    silent_stall_seconds: float,
) -> float:
    """Return how much longer to wait for a first event; 0.0 = the bound stands.

    A prompt submitted during an autonomous provider run is worked on inside
    that run, and no event reaches the user turn until the run ends (#3274).
    Interrupting then kills the very work the user asked for. While the run
    shows progress the wait goes on; once it is silent with no tool running it
    gets the silent-turn bound (0 leaves only the process timeout, as for an
    admitted turn). After the run ended, the admission bound counts from there.
    """

    if probe is None:
        return 0.0
    try:
        progress = probe()
    except Exception:
        logger.exception("Pending provider run probe failed; admission bound stands")
        return 0.0
    if not isinstance(progress, PendingRunProgress):
        return 0.0
    remaining = admission_timeout_seconds - progress.quiet_seconds
    if progress.running:
        if silent_stall_seconds <= 0:
            remaining = admission_timeout_seconds
        else:
            remaining = max(remaining, silent_stall_seconds - progress.quiet_seconds)
    if remaining <= 0:
        return 0.0
    # Re-check at least once per admission bound: the run may end meanwhile.
    extension = min(remaining, admission_timeout_seconds)
    logger.info(
        "Turn admission extended by %.0fs behind an autonomous run "
        "(running=%s quiet=%.0fs)",
        extension,
        progress.running,
        progress.quiet_seconds,
    )
    return extension


async def _abort_stalled_owner(
    abort_stalled_turn: AsyncAction | None,
    *,
    timeout_seconds: float,
) -> None:
    if abort_stalled_turn is None:
        return
    try:
        await asyncio.wait_for(
            abort_stalled_turn(),
            timeout=timeout_seconds,
        )
    except TimeoutError:
        logger.warning(
            "Agent stalled-turn abort timed out after %.1fs",
            timeout_seconds,
        )
    except Exception:
        logger.exception("Failed to abort stalled agent turn owner")


async def _read_bounded_event(
    reader: TimeoutPreservingEventReader[AgentEvent],
    *,
    timeout_seconds: float,
    timeout_outcome: TurnStreamOutcome,
    interrupt: TimeoutAction,
    abort_stalled_turn: AsyncAction | None,
    interrupt_timeout_seconds: float,
    extend: Callable[[], float] | None = None,
) -> _BoundedRead:
    if timeout_seconds <= 0:
        # The bound already elapsed before this read was scheduled —
        # _select_timeout clamps an overrun grace to max(0.0, ...) and on a
        # busy loop that is exactly 0.0. EventStream.read rejects non-positive
        # timeouts with a ValueError, which surfaced the expired bound as an
        # unrelated "timeout_seconds must be positive" turn error instead of
        # the stall path (observed as the 3.12-only CI flake in
        # test_codex_approval_pending_uses_distinct_stall_bound, approval
        # grace 0.05s on a loaded runner). An expired bound IS the timeout:
        # take the same interrupt/abort path without scheduling a read.
        await interrupt(timeout_outcome)
        await reader.cancel_pending()
        await _abort_stalled_owner(
            abort_stalled_turn,
            timeout_seconds=interrupt_timeout_seconds,
        )
        return _BoundedRead(event=None, timed_out=True)
    while True:
        try:
            event = await reader.read(timeout_seconds)
        except EventWaitTimeout:
            # The reader retained the provider read, so an extended wait
            # resumes the same read.
            timeout_seconds = extend() if extend is not None else 0.0
            if timeout_seconds > 0:
                continue
            # The provider owns the blocked turn. Interrupt it before cancelling
            # the retained read that may be holding the provider's shared lock.
            await interrupt(timeout_outcome)
            await reader.cancel_pending()
            await _abort_stalled_owner(
                abort_stalled_turn,
                timeout_seconds=interrupt_timeout_seconds,
            )
            return _BoundedRead(event=None, timed_out=True)
        return _BoundedRead(event=event, timed_out=False)


async def consume_turn_stream(
    events: ClosableAgentEventStream,
    *,
    state: TurnEventState,
    has_text: Callable[[], bool],
    on_event: TurnEventEffect,
    interrupt: TimeoutAction,
    abort_stalled_turn: AsyncAction | None,
    admission_timeout_seconds: float,
    approval_stall_seconds: float,
    terminal_stall_seconds: float,
    interrupt_timeout_seconds: float,
    delegated_task_stall_seconds: float = 7200.0,
    silent_stall_seconds: float = 0.0,
    pending_run_probe: PendingRunProbe | None = None,
) -> TurnStreamOutcome:
    """Consume a turn without acquiring lifecycle, ledger, or delivery authority.

    A completed retained read wins over its timeout sample inside
    :class:`TimeoutPreservingEventReader`. Event effects stay serialized in the
    caller-provided callback. Exceptions, including cancellation, propagate and
    are never converted into a stream outcome.
    """

    reader = TimeoutPreservingEventReader[AgentEvent](events)
    extend_admission = partial(
        _admission_extension,
        pending_run_probe,
        admission_timeout_seconds=admission_timeout_seconds,
        silent_stall_seconds=silent_stall_seconds,
    )
    try:
        while True:
            timeout = _select_timeout(
                state=state,
                has_text=has_text(),
                now=asyncio.get_running_loop().time(),
                admission_timeout_seconds=admission_timeout_seconds,
                approval_stall_seconds=approval_stall_seconds,
                terminal_stall_seconds=terminal_stall_seconds,
                delegated_task_stall_seconds=delegated_task_stall_seconds,
                silent_stall_seconds=silent_stall_seconds,
            )
            try:
                if timeout is None:
                    event = await events.__anext__()
                else:
                    read = await _read_bounded_event(
                        reader,
                        timeout_seconds=timeout.seconds,
                        timeout_outcome=timeout.outcome,
                        interrupt=interrupt,
                        abort_stalled_turn=abort_stalled_turn,
                        interrupt_timeout_seconds=interrupt_timeout_seconds,
                        extend=(
                            extend_admission
                            if timeout.outcome is TurnStreamOutcome.ADMISSION_TIMEOUT
                            else None
                        ),
                    )
                    if read.timed_out:
                        return timeout.outcome
                    assert read.event is not None
                    event = read.event
            except StopAsyncIteration:
                return TurnStreamOutcome.COMPLETED

            directive = await on_event(
                event,
                asyncio.get_running_loop().time(),
            )
            if directive is TurnEventDirective.STOP:
                return TurnStreamOutcome.COMPLETED
    finally:
        await reader.cancel_pending()
        try:
            await events.aclose()
        except Exception:
            pass


__all__ = [
    "AsyncAction",
    "ClosableAgentEventStream",
    "TurnEventDirective",
    "TurnEventEffect",
    "TimeoutAction",
    "TurnStreamOutcome",
    "consume_turn_stream",
]
