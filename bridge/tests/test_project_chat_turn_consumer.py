"""Unit tests for the typed provider-neutral turn stream consumer."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from telegram_bot.core.agent_runtime import (
    AgentEvent,
    ApprovalDecision,
    ApprovalRequestEvent,
    ApprovalResolvedEvent,
    DelegatedTaskLifecycleEvent,
    StreamActivityEvent,
    TextDeltaEvent,
    ToolCompletedEvent,
    ToolStartedEvent,
)
from telegram_bot.core.pending_run import PendingRunProgress
from telegram_bot.core.project_chat_turn_consumer import (
    TurnEventDirective,
    TurnStreamOutcome,
    consume_turn_stream,
)
from telegram_bot.core.project_chat_turn_state import TurnEventState


_END = object()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class ScriptedStream:
    def __init__(
        self,
        items: list[AgentEvent | object],
        *,
        order: list[str] | None = None,
    ) -> None:
        self.items = items
        self.order = order if order is not None else []
        self.closed = 0
        self.reads = 0

    def __aiter__(self) -> ScriptedStream:
        return self

    async def __anext__(self) -> AgentEvent:
        self.reads += 1
        if self.items:
            item = self.items.pop(0)
            if item is _END:
                raise StopAsyncIteration
            assert isinstance(
                item,
                (
                    ApprovalRequestEvent,
                    ApprovalResolvedEvent,
                    DelegatedTaskLifecycleEvent,
                    TextDeltaEvent,
                    ToolCompletedEvent,
                    ToolStartedEvent,
                ),
            )
            return item
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.order.append("pending-cancel")
            raise
        raise AssertionError("unreachable")

    async def aclose(self) -> None:
        self.closed += 1
        self.order.append("aclose")


class DelayedCancellationStream(ScriptedStream):
    def __init__(self, order: list[str]) -> None:
        super().__init__([], order=order)
        self.cancel_started = asyncio.Event()
        self.cancel_release = asyncio.Event()

    async def __anext__(self) -> AgentEvent:
        self.reads += 1
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.order.append("pending-cancel-start")
            self.cancel_started.set()
            await self.cancel_release.wait()
            self.order.append("pending-cancel-done")
            raise
        raise AssertionError("unreachable")


def _no_action(_outcome: TurnStreamOutcome) -> Awaitable[None]:
    async def run() -> None:
        return None

    return run()


def _record_action(
    order: list[str],
    name: str,
) -> Callable[..., Awaitable[None]]:
    async def run(_outcome: TurnStreamOutcome | None = None) -> None:
        order.append(name)

    return run


def _observer(
    state: TurnEventState,
    seen: list[AgentEvent] | None = None,
) -> Callable[[AgentEvent, float], Awaitable[TurnEventDirective]]:
    async def observe(event: AgentEvent, now: float) -> TurnEventDirective:
        assert now >= 0
        if not state.admitted:
            state.mark_admitted()
        state.observe(event, observed_at=now)
        if seen is not None:
            seen.append(event)
        return TurnEventDirective.CONTINUE

    return observe


@pytest.mark.anyio
async def test_normal_eof_serializes_event_effects_and_closes() -> None:
    first = TextDeltaEvent("first")
    second = TextDeltaEvent("second")
    stream = ScriptedStream([first, second, _END])
    state = TurnEventState()
    seen: list[AgentEvent] = []

    outcome = await consume_turn_stream(
        stream,
        state=state,
        has_text=lambda: False,
        on_event=_observer(state, seen),
        interrupt=_no_action,
        abort_stalled_turn=None,
        admission_timeout_seconds=1.0,
        approval_stall_seconds=1.0,
        terminal_stall_seconds=1.0,
        interrupt_timeout_seconds=1.0,
    )

    assert outcome is TurnStreamOutcome.COMPLETED
    assert seen == [first, second]
    assert stream.closed == 1
    assert stream.order == ["aclose"]


@pytest.mark.anyio
async def test_completed_read_wins_before_admission_timeout_sample() -> None:
    event = TextDeltaEvent("ready")
    stream = ScriptedStream([event, _END])
    state = TurnEventState()
    seen: list[AgentEvent] = []
    interrupted = 0

    async def interrupt() -> None:
        nonlocal interrupted
        interrupted += 1

    outcome = await consume_turn_stream(
        stream,
        state=state,
        has_text=lambda: False,
        on_event=_observer(state, seen),
        interrupt=interrupt,
        abort_stalled_turn=None,
        admission_timeout_seconds=0.001,
        approval_stall_seconds=0.001,
        terminal_stall_seconds=0.001,
        interrupt_timeout_seconds=0.001,
    )

    assert outcome is TurnStreamOutcome.COMPLETED
    assert seen == [event]
    assert interrupted == 0


@pytest.mark.anyio
async def test_admission_timeout_preserves_interrupt_drain_abort_close_order() -> None:
    order: list[str] = []
    stream = ScriptedStream([], order=order)
    state = TurnEventState()

    outcome = await consume_turn_stream(
        stream,
        state=state,
        has_text=lambda: False,
        on_event=_observer(state),
        interrupt=_record_action(order, "interrupt"),
        abort_stalled_turn=_record_action(order, "abort"),
        admission_timeout_seconds=0.001,
        approval_stall_seconds=0.001,
        terminal_stall_seconds=0.001,
        interrupt_timeout_seconds=1.0,
    )

    assert outcome is TurnStreamOutcome.ADMISSION_TIMEOUT
    assert order == ["interrupt", "pending-cancel", "abort", "aclose"]


async def _consume_with_probe(
    stream: ScriptedStream,
    probe: Callable[[], object] | None,
    *,
    silent_stall_seconds: float = 0.0,
) -> TurnStreamOutcome:
    state = TurnEventState()
    return await asyncio.wait_for(
        consume_turn_stream(
            stream,
            state=state,
            has_text=lambda: False,
            on_event=_observer(state),
            interrupt=_record_action(stream.order, "interrupt"),
            abort_stalled_turn=None,
            admission_timeout_seconds=0.02,
            approval_stall_seconds=0.0,
            terminal_stall_seconds=0.0,
            silent_stall_seconds=silent_stall_seconds,
            interrupt_timeout_seconds=1.0,
            pending_run_probe=probe,  # type: ignore[arg-type]
        ),
        timeout=2.0,
    )


@pytest.mark.anyio
async def test_admission_wait_resumes_the_same_read_while_a_run_is_ahead() -> None:
    # #3274: the turn's request is being worked on inside an autonomous run.
    stream = ScriptedStream([])
    asked = 0

    def probe() -> PendingRunProgress:
        nonlocal asked
        asked += 1
        # Working for three bounds, then the run is over for good.
        return PendingRunProgress(running=asked <= 3, quiet_seconds=0.0 if asked <= 3 else 9.0)

    outcome = await _consume_with_probe(stream, probe)

    assert outcome is TurnStreamOutcome.ADMISSION_TIMEOUT
    assert asked == 4
    assert stream.reads == 1
    assert stream.order == ["interrupt", "pending-cancel", "aclose"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("progress", "silent_stall_seconds", "extended"),
    [
        # Silent run without a tool: the silent-turn bound, not the admission one.
        (PendingRunProgress(running=True, quiet_seconds=0.03), 0.05, True),
        (PendingRunProgress(running=True, quiet_seconds=0.06), 0.05, False),
        # Asked again within one admission bound, however long the silent one is.
        (PendingRunProgress(running=True, quiet_seconds=0.0), 60.0, True),
        # Silent-turn bound disabled: only the process timeout is left.
        (PendingRunProgress(running=True, quiet_seconds=60.0), 0.0, True),
        # Ended run: the admission bound counts from its end.
        (PendingRunProgress(running=False, quiet_seconds=0.01), 0.05, True),
        (PendingRunProgress(running=False, quiet_seconds=0.03), 0.05, False),
    ],
)
async def test_admission_bound_depends_on_the_run_ahead(
    progress: PendingRunProgress, silent_stall_seconds: float, extended: bool
) -> None:
    asked = 0

    def probe() -> PendingRunProgress | None:
        nonlocal asked
        asked += 1
        return progress if asked == 1 else None

    outcome = await _consume_with_probe(
        ScriptedStream([]), probe, silent_stall_seconds=silent_stall_seconds
    )

    assert outcome is TurnStreamOutcome.ADMISSION_TIMEOUT
    assert asked == (2 if extended else 1)


def _broken_probe() -> object:
    raise RuntimeError("session gone")


@pytest.mark.anyio
@pytest.mark.parametrize("probe", [None, lambda: None, lambda: object(), _broken_probe])
async def test_admission_bound_stands_without_a_usable_probe(
    probe: Callable[[], object] | None,
) -> None:
    stream = ScriptedStream([])

    assert await _consume_with_probe(stream, probe) is TurnStreamOutcome.ADMISSION_TIMEOUT
    assert stream.order == ["interrupt", "pending-cancel", "aclose"]


@pytest.mark.anyio
async def test_expired_approval_bound_takes_the_stall_path_without_a_read() -> None:
    # A grace that already elapsed before the read is scheduled clamps to
    # exactly 0.0 in _select_timeout; the expired bound must take the stall
    # path, not crash into EventStream.read's positivity guard (the py3.12
    # CI flake: approval grace 0.05s on a loaded runner surfaced as
    # "timeout_seconds must be positive" instead of the stall outcome).
    order: list[str] = []
    stream = ScriptedStream([], order=order)
    state = TurnEventState()
    state.mark_admitted()
    state.approval_pending = True
    state.approval_pending_since = 0.0  # far in the past vs the loop clock

    outcome = await consume_turn_stream(
        stream,
        state=state,
        has_text=lambda: False,
        on_event=_observer(state),
        interrupt=_record_action(order, "interrupt"),
        abort_stalled_turn=_record_action(order, "abort"),
        admission_timeout_seconds=0.001,
        approval_stall_seconds=0.001,
        terminal_stall_seconds=0.0,
        interrupt_timeout_seconds=1.0,
    )

    assert outcome is TurnStreamOutcome.APPROVAL_STALL
    assert order == ["interrupt", "abort", "aclose"]
    assert stream.reads == 0



@pytest.mark.anyio
async def test_terminal_stall_uses_the_same_order_after_admission() -> None:
    order: list[str] = []
    stream = ScriptedStream([], order=order)
    state = TurnEventState()
    state.mark_admitted()

    outcome = await consume_turn_stream(
        stream,
        state=state,
        has_text=lambda: True,
        on_event=_observer(state),
        interrupt=_record_action(order, "interrupt"),
        abort_stalled_turn=_record_action(order, "abort"),
        admission_timeout_seconds=0.001,
        approval_stall_seconds=0.001,
        terminal_stall_seconds=0.001,
        interrupt_timeout_seconds=1.0,
    )

    assert outcome is TurnStreamOutcome.TERMINAL_STALL
    assert order == ["interrupt", "pending-cancel", "abort", "aclose"]


@pytest.mark.anyio
@pytest.mark.parametrize("suppression", ["tool", "approval"])
async def test_busy_or_approval_state_suppresses_terminal_stall(
    suppression: str,
) -> None:
    order: list[str] = []
    stream = ScriptedStream([], order=order)
    state = TurnEventState()
    state.mark_admitted()
    if suppression == "tool":
        state.observe(ToolStartedEvent("tool-1", "Bash", {"command": "sleep 1"}))
    else:
        state.observe(
            ApprovalRequestEvent(
                "approval-1",
                "Bash",
                {"command": "true"},
                "run command",
            ),
            observed_at=asyncio.get_running_loop().time(),
        )

    consumer = asyncio.create_task(
        consume_turn_stream(
            stream,
            state=state,
            has_text=lambda: True,
            on_event=_observer(state),
            interrupt=_record_action(order, "interrupt"),
            abort_stalled_turn=_record_action(order, "abort"),
            admission_timeout_seconds=0.001,
            approval_stall_seconds=0.005,
            terminal_stall_seconds=0.001,
            interrupt_timeout_seconds=1.0,
        )
    )

    if suppression == "approval":
        assert await consumer is TurnStreamOutcome.APPROVAL_STALL
        assert order == ["interrupt", "pending-cancel", "abort", "aclose"]
        return

    # A running tool still suppresses the short terminal-text guard and is not
    # subject to the approval deadline. It remains owned by the outer process
    # timeout (or /stop), which is deliberately a separate, longer contract.
    await asyncio.sleep(0.01)
    assert not consumer.done()
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer
    assert order == ["pending-cancel", "aclose"]


@pytest.mark.anyio
async def test_stall_arms_after_active_tool_is_released() -> None:
    order: list[str] = []
    stream = ScriptedStream(
        [ToolCompletedEvent("tool-1", "Bash", result=None, success=True)],
        order=order,
    )
    state = TurnEventState()
    state.mark_admitted()
    state.observe(ToolStartedEvent("tool-1", "Bash", {"command": "true"}))

    outcome = await consume_turn_stream(
        stream,
        state=state,
        has_text=lambda: True,
        on_event=_observer(state),
        interrupt=_record_action(order, "interrupt"),
        abort_stalled_turn=_record_action(order, "abort"),
        admission_timeout_seconds=0.001,
        approval_stall_seconds=0.001,
        terminal_stall_seconds=0.001,
        interrupt_timeout_seconds=1.0,
    )

    assert outcome is TurnStreamOutcome.TERMINAL_STALL
    assert order == ["interrupt", "pending-cancel", "abort", "aclose"]


@pytest.mark.anyio
async def test_delegated_work_suppresses_short_terminal_guard_until_hard_limit() -> None:
    order: list[str] = []
    stream = ScriptedStream(
        [DelegatedTaskLifecycleEvent(4, 0.0, "started")],
        order=order,
    )
    state = TurnEventState()
    state.mark_admitted()

    outcome = await consume_turn_stream(
        stream,
        state=state,
        has_text=lambda: True,
        on_event=_observer(state),
        interrupt=_record_action(order, "interrupt"),
        abort_stalled_turn=_record_action(order, "abort"),
        admission_timeout_seconds=1.0,
        approval_stall_seconds=1.0,
        terminal_stall_seconds=0.001,
        delegated_task_stall_seconds=0.02,
        interrupt_timeout_seconds=1.0,
    )

    assert outcome is TurnStreamOutcome.DELEGATED_TASK_STALL
    assert state.delegated_tasks_active == 4
    assert order == ["interrupt", "pending-cancel", "abort", "aclose"]


@pytest.mark.anyio
async def test_last_delegated_terminal_event_starts_a_fresh_terminal_grace() -> None:
    order: list[str] = []
    stream = ScriptedStream(
        [
            DelegatedTaskLifecycleEvent(1, 15.0, "started"),
            DelegatedTaskLifecycleEvent(0, None, "terminal"),
        ],
        order=order,
    )
    state = TurnEventState()
    state.mark_admitted()

    outcome = await consume_turn_stream(
        stream,
        state=state,
        has_text=lambda: True,
        on_event=_observer(state),
        interrupt=_record_action(order, "interrupt"),
        abort_stalled_turn=_record_action(order, "abort"),
        admission_timeout_seconds=1.0,
        approval_stall_seconds=1.0,
        terminal_stall_seconds=0.005,
        delegated_task_stall_seconds=60.0,
        interrupt_timeout_seconds=1.0,
    )

    assert outcome is TurnStreamOutcome.TERMINAL_STALL
    assert state.delegated_tasks_active == 0
    assert order == ["interrupt", "pending-cancel", "abort", "aclose"]


@pytest.mark.anyio
async def test_earlier_delegated_deadline_wins_over_pending_approval() -> None:
    order: list[str] = []
    stream = ScriptedStream([], order=order)
    state = TurnEventState()
    state.mark_admitted()
    now = asyncio.get_running_loop().time()
    state.observe(
        DelegatedTaskLifecycleEvent(1, 10.0, "started"),
        observed_at=now,
    )
    state.observe(
        ApprovalRequestEvent("approval-1", "Bash", {"command": "true"}, "run"),
        observed_at=now,
    )

    outcome = await consume_turn_stream(
        stream,
        state=state,
        has_text=lambda: True,
        on_event=_observer(state),
        interrupt=_record_action(order, "interrupt"),
        abort_stalled_turn=_record_action(order, "abort"),
        admission_timeout_seconds=1.0,
        approval_stall_seconds=60.0,
        terminal_stall_seconds=0.001,
        delegated_task_stall_seconds=10.001,
        interrupt_timeout_seconds=1.0,
    )

    assert outcome is TurnStreamOutcome.DELEGATED_TASK_STALL


@pytest.mark.anyio
async def test_event_effect_exception_is_not_converted_to_an_outcome() -> None:
    stream = ScriptedStream([TextDeltaEvent("boom")])
    state = TurnEventState()

    async def fail(_event: AgentEvent, _now: float) -> TurnEventDirective:
        raise RuntimeError("effect failed")

    with pytest.raises(RuntimeError, match="effect failed"):
        await consume_turn_stream(
            stream,
            state=state,
            has_text=lambda: False,
            on_event=fail,
            interrupt=_no_action,
            abort_stalled_turn=None,
            admission_timeout_seconds=1.0,
            approval_stall_seconds=1.0,
            terminal_stall_seconds=1.0,
            interrupt_timeout_seconds=1.0,
        )

    assert stream.closed == 1


@pytest.mark.anyio
async def test_event_effect_cancellation_propagates_and_closes() -> None:
    stream = ScriptedStream([TextDeltaEvent("cancel")])
    state = TurnEventState()

    async def cancel(_event: AgentEvent, _now: float) -> TurnEventDirective:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await consume_turn_stream(
            stream,
            state=state,
            has_text=lambda: False,
            on_event=cancel,
            interrupt=_no_action,
            abort_stalled_turn=None,
            admission_timeout_seconds=1.0,
            approval_stall_seconds=1.0,
            terminal_stall_seconds=1.0,
            interrupt_timeout_seconds=1.0,
        )

    assert stream.closed == 1


@pytest.mark.anyio
async def test_stop_directive_completes_and_closes_without_reading_again() -> None:
    stream = ScriptedStream([TextDeltaEvent("stop")])
    state = TurnEventState()

    async def stop(_event: AgentEvent, _now: float) -> TurnEventDirective:
        return TurnEventDirective.STOP

    outcome = await consume_turn_stream(
        stream,
        state=state,
        has_text=lambda: False,
        on_event=stop,
        interrupt=_no_action,
        abort_stalled_turn=None,
        admission_timeout_seconds=1.0,
        approval_stall_seconds=1.0,
        terminal_stall_seconds=1.0,
        interrupt_timeout_seconds=1.0,
    )

    assert outcome is TurnStreamOutcome.COMPLETED
    assert stream.reads == 1
    assert stream.closed == 1


@pytest.mark.anyio
async def test_abort_failure_is_logged_and_iterator_still_closes() -> None:
    order: list[str] = []
    stream = ScriptedStream([], order=order)
    state = TurnEventState()

    async def abort() -> None:
        order.append("abort")
        raise RuntimeError("abort failed")

    outcome = await consume_turn_stream(
        stream,
        state=state,
        has_text=lambda: False,
        on_event=_observer(state),
        interrupt=_record_action(order, "interrupt"),
        abort_stalled_turn=abort,
        admission_timeout_seconds=0.001,
        approval_stall_seconds=0.001,
        terminal_stall_seconds=0.001,
        interrupt_timeout_seconds=1.0,
    )

    assert outcome is TurnStreamOutcome.ADMISSION_TIMEOUT
    assert order == ["interrupt", "pending-cancel", "abort", "aclose"]


@pytest.mark.anyio
async def test_repeated_consumer_cancellation_reaps_read_before_close() -> None:
    order: list[str] = []
    stream = DelayedCancellationStream(order)
    state = TurnEventState()
    consumer = asyncio.create_task(
        consume_turn_stream(
            stream,
            state=state,
            has_text=lambda: False,
            on_event=_observer(state),
            interrupt=_record_action(order, "interrupt"),
            abort_stalled_turn=_record_action(order, "abort"),
            admission_timeout_seconds=60.0,
            approval_stall_seconds=60.0,
            terminal_stall_seconds=60.0,
            interrupt_timeout_seconds=1.0,
        )
    )
    while stream.reads == 0:
        await asyncio.sleep(0)

    consumer.cancel()
    await stream.cancel_started.wait()
    consumer.cancel()
    await asyncio.sleep(0)
    assert "aclose" not in order

    stream.cancel_release.set()
    with pytest.raises(asyncio.CancelledError):
        await consumer

    assert order == [
        "pending-cancel-start",
        "pending-cancel-done",
        "aclose",
    ]
    assert stream.closed == 1


@pytest.mark.anyio
async def test_resolved_delegated_approval_never_trips_the_approval_stall() -> None:
    # #1555 reproduction: a delegated (sub-agent) Write is requested, the
    # bridge allows it, and the provider then stays busy on delegated work
    # without any further main-session frame. The approval grace must not
    # release the turn — the delegated bound is the only live limit.
    order: list[str] = []
    stream = ScriptedStream(
        [
            TextDeltaEvent("delegating"),
            DelegatedTaskLifecycleEvent(1, 0.0, "started"),
            ApprovalRequestEvent(
                "toolu_01", "Write", {"file_path": "/x/lane.md", "content": "c"}, "write"
            ),
            ApprovalResolvedEvent("toolu_01", "Write", ApprovalDecision.ALLOW),
        ],
        order=order,
    )
    state = TurnEventState()

    outcome = await consume_turn_stream(
        stream,
        state=state,
        has_text=lambda: True,
        on_event=_observer(state),
        interrupt=_record_action(order, "interrupt"),
        abort_stalled_turn=_record_action(order, "abort"),
        admission_timeout_seconds=1.0,
        approval_stall_seconds=0.01,
        terminal_stall_seconds=60.0,
        delegated_task_stall_seconds=0.08,
        interrupt_timeout_seconds=1.0,
    )

    assert outcome is TurnStreamOutcome.DELEGATED_TASK_STALL
    assert state.approval_pending is False
    assert state.approval_pending_label is None


@pytest.mark.anyio
async def test_unresolved_delegated_approval_still_trips_the_approval_stall() -> None:
    # The guard keeps its purpose: a request with no decision still stalls.
    order: list[str] = []
    stream = ScriptedStream(
        [
            TextDeltaEvent("delegating"),
            DelegatedTaskLifecycleEvent(1, 0.0, "started"),
            ApprovalRequestEvent("toolu_02", "Bash", {"command": "true"}, "run"),
        ],
        order=order,
    )
    state = TurnEventState()

    outcome = await consume_turn_stream(
        stream,
        state=state,
        has_text=lambda: True,
        on_event=_observer(state),
        interrupt=_record_action(order, "interrupt"),
        abort_stalled_turn=_record_action(order, "abort"),
        admission_timeout_seconds=1.0,
        approval_stall_seconds=0.01,
        terminal_stall_seconds=60.0,
        delegated_task_stall_seconds=60.0,
        interrupt_timeout_seconds=1.0,
    )

    assert outcome is TurnStreamOutcome.APPROVAL_STALL
    assert state.approval_pending_label == "Bash command"


# -- silent stall (#2442) ------------------------------------------------------


@pytest.mark.anyio
async def test_silent_stall_releases_an_admitted_turn_that_never_spoke() -> None:
    """Admitted by a tool frame, then nothing: no text, nothing running."""

    order: list[str] = []
    stream = ScriptedStream(
        [
            ToolStartedEvent(tool_call_id="t1", tool_name="Bash", arguments={}),
            ToolCompletedEvent(tool_call_id="t1", tool_name="Bash", result=None, success=True),
        ],
        order=order,
    )
    state = TurnEventState()

    outcome = await consume_turn_stream(
        stream,
        state=state,
        has_text=lambda: False,
        on_event=_observer(state),
        interrupt=_record_action(order, "interrupt"),
        abort_stalled_turn=_record_action(order, "abort"),
        admission_timeout_seconds=5.0,
        approval_stall_seconds=5.0,
        terminal_stall_seconds=0.001,
        interrupt_timeout_seconds=1.0,
        silent_stall_seconds=0.02,
    )

    assert outcome is TurnStreamOutcome.SILENT_STALL
    assert state.admitted
    assert order == ["interrupt", "pending-cancel", "abort", "aclose"]


def test_silent_stall_is_not_selected_before_admission_or_once_text_exists() -> None:
    from telegram_bot.core.project_chat_turn_consumer import _select_timeout

    common = dict(
        admission_timeout_seconds=0.0,
        approval_stall_seconds=0.0,
        terminal_stall_seconds=7.0,
        delegated_task_stall_seconds=0.0,
        silent_stall_seconds=9.0,
    )
    # Not admitted and no admission bound: the silent guard is the only
    # candidate, so a turn that never sees its first event is bounded too.
    fresh = TurnEventState()
    selection = _select_timeout(state=fresh, has_text=False, now=0.0, **common)
    assert selection is not None
    assert selection.outcome is TurnStreamOutcome.SILENT_STALL

    # Once text exists the terminal guard owns the silence clock.
    admitted = TurnEventState()
    admitted.mark_admitted()
    admitted.terminal_stall_started_at = 0.0
    selection = _select_timeout(state=admitted, has_text=True, now=1.0, **common)
    assert selection is not None
    assert selection.outcome is TurnStreamOutcome.TERMINAL_STALL
    assert selection.seconds == pytest.approx(6.0)

    # Disabled (0) leaves the previous unbounded behaviour.
    disabled = dict(common, silent_stall_seconds=0.0)
    assert _select_timeout(state=admitted, has_text=False, now=1.0, **disabled) is None


@pytest.mark.parametrize("suppression", ["tool", "approval", "delegated"])
def test_silent_stall_is_suppressed_while_work_or_approval_is_outstanding(
    suppression: str,
) -> None:
    from telegram_bot.core.project_chat_turn_consumer import _select_timeout

    state = TurnEventState()
    state.mark_admitted()
    state.terminal_stall_started_at = 0.0
    if suppression == "tool":
        state.observe(
            ToolStartedEvent(tool_call_id="t1", tool_name="Bash", arguments={}),
            observed_at=0.0,
        )
    elif suppression == "approval":
        state.observe(
            ApprovalRequestEvent(
                request_id="r1",
                action="Bash",
                arguments={},
                description="run a command",
            ),
            observed_at=0.0,
        )
    else:
        state.observe(
            DelegatedTaskLifecycleEvent(active_count=1, oldest_age_seconds=0.0, activity="started"),
            observed_at=0.0,
        )

    selection = _select_timeout(
        state=state,
        has_text=False,
        now=1.0,
        admission_timeout_seconds=0.0,
        approval_stall_seconds=0.0,
        terminal_stall_seconds=0.0,
        delegated_task_stall_seconds=0.0,
        silent_stall_seconds=9.0,
    )
    assert selection is None


@pytest.mark.anyio
async def test_silent_stall_clock_rearms_on_every_accepted_event() -> None:
    """A turn that keeps emitting non-text frames is never silent."""

    order: list[str] = []
    stream = ScriptedStream(
        [
            ToolStartedEvent(tool_call_id="t1", tool_name="Bash", arguments={}),
            ToolCompletedEvent(tool_call_id="t1", tool_name="Bash", result=None, success=True),
            ToolStartedEvent(tool_call_id="t2", tool_name="Read", arguments={}),
            ToolCompletedEvent(tool_call_id="t2", tool_name="Read", result=None, success=True),
            TextDeltaEvent("done"),
            _END,
        ],
        order=order,
    )
    state = TurnEventState()
    seen: list[AgentEvent] = []

    outcome = await consume_turn_stream(
        stream,
        state=state,
        has_text=lambda: any(isinstance(event, TextDeltaEvent) for event in seen),
        on_event=_observer(state, seen),
        interrupt=_record_action(order, "interrupt"),
        abort_stalled_turn=_record_action(order, "abort"),
        admission_timeout_seconds=5.0,
        approval_stall_seconds=5.0,
        terminal_stall_seconds=5.0,
        interrupt_timeout_seconds=1.0,
        silent_stall_seconds=1.0,
    )

    assert outcome is TurnStreamOutcome.COMPLETED
    assert len(seen) == 5
    assert order == ["aclose"]


class PacedStream:
    """Yield each event after a real delay, like a model that thinks for a while."""

    def __init__(self, items: list[AgentEvent], *, delay: float) -> None:
        self.items = items
        self.delay = delay

    def __aiter__(self) -> PacedStream:
        return self

    async def __anext__(self) -> AgentEvent:
        if not self.items:
            raise StopAsyncIteration
        await asyncio.sleep(self.delay)
        return self.items.pop(0)

    async def aclose(self) -> None:
        return None


@pytest.mark.anyio
@pytest.mark.parametrize("spoken_first", [False, True])
async def test_long_thinking_is_not_silence(spoken_first: bool) -> None:
    """Every limit is 0.2 s; the model works for about 0.6 s without any text."""

    head: list[AgentEvent] = [TextDeltaEvent("one moment")] if spoken_first else []
    stream = PacedStream(
        [*head, *[StreamActivityEvent() for _ in range(6)], TextDeltaEvent("answer")],
        delay=0.1,
    )
    state = TurnEventState()
    seen: list[AgentEvent] = []

    outcome = await consume_turn_stream(
        stream,
        state=state,
        has_text=lambda: any(isinstance(event, TextDeltaEvent) for event in seen),
        on_event=_observer(state, seen),
        interrupt=_no_action,
        abort_stalled_turn=None,
        admission_timeout_seconds=0.2,
        approval_stall_seconds=0.2,
        terminal_stall_seconds=0.2,
        interrupt_timeout_seconds=1.0,
        silent_stall_seconds=0.2,
    )

    assert outcome is TurnStreamOutcome.COMPLETED
    assert seen[-1] == TextDeltaEvent("answer")
