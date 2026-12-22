"""Generation the bridge does not show must not look like a dead stream (#3300).

A turn is released after a silence. Claude can think, or write one large tool
input, for many minutes without a single visible character. The adapter reports
that generation as ``StreamActivityEvent``. These tests run the real adapter,
turn consumer and event applier together, at the default bounds.

Module name: like ``test_runtime_unsolicited``, this module drives real SDK frame
types and must collect after ``test_runtime_conformance`` (see its docstring).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
import uuid

import pytest

# Imported first: it drops the SDK stubs that some project_chat tests leave behind.
from test_runtime_unsolicited import ManualClaudeSdkClient

from claude_agent_sdk import ClaudeAgentOptions, StreamEvent

from telegram_bot.core.agent_runtime import AgentEvent, SessionRequest
from telegram_bot.core.claude_runtime import ClaudeRuntime, ClaudeSession
from telegram_bot.core.project_chat_output import TurnOutputBuffer
from telegram_bot.core.project_chat_process import ProjectChatProcessMixin
from telegram_bot.core.project_chat_turn_consumer import (
    TurnEventDirective,
    TurnStreamOutcome,
    consume_turn_stream,
)
from telegram_bot.core.project_chat_turn_state import TurnEventState
from telegram_bot.core.project_chat_types import _PendingRequest


# The default of each bound, and how a turn that it releases ends.
BOUNDS = {
    "admission": (300.0, TurnStreamOutcome.ADMISSION_TIMEOUT),
    "silent": (900.0, TurnStreamOutcome.SILENT_STALL),
    "terminal": (300.0, TurnStreamOutcome.TERMINAL_STALL),
}
# The whole-turn timeout (CLAUDE_PROCESS_TIMEOUT), as in the bridge. A bound that
# never fires then fails the test instead of running it forever.
TURN_TIMEOUT = 21660.0
# Slower than the longest gap measured between two frames of one thought.
FRAME_GAP = 2.0

PING = {"type": "ping"}


def _delta(kind: str, **fields: str) -> dict[str, Any]:
    return {"type": "content_block_delta", "index": 0, "delta": {"type": kind, **fields}}


THINKING = _delta("thinking_delta", thinking="")
TOOL_INPUT = _delta("input_json_delta", partial_json="{")


class VirtualTimeLoop(asyncio.SelectorEventLoop):
    """Jump to the next timer instead of waiting for it.

    The bounds are minutes long. Virtual time runs them at their real values,
    and a loaded CI runner cannot make one of them expire early.
    """

    def __init__(self) -> None:
        super().__init__()
        self._skipped = 0.0

    def time(self) -> float:
        return super().time() + self._skipped

    def _run_once(self) -> None:
        timers = [timer.when() for timer in self._scheduled if not timer.cancelled()]
        if timers and not self._ready:
            self._skipped += max(0.0, min(timers) - self.time())
        super()._run_once()


class _Host(ProjectChatProcessMixin):
    """The bridge's own event applier, without metering or a chat channel."""

    _config = SimpleNamespace(agent_provider="claude")
    _agent_session_registry = SimpleNamespace(admit_if_same=lambda _token: None)
    record_claude_adapter_attempt = None
    record_claude_adapter_result = None

    async def _project_request_phase(self, _request: object) -> None:
        return None

    async def _run_usage_write(self, *_args: object, **_kwargs: object) -> None:
        return None

    def _clean_response(self, text: str) -> str:
        return text


@dataclass(frozen=True)
class TurnReport:
    outcome: TurnStreamOutcome
    kinds: list[str]
    text: str
    interrupts: int
    seconds: float
    quiet_seconds: float


Script = Callable[[ManualClaudeSdkClient], Awaitable[None]]


def run_turn(script: Script) -> TurnReport:
    """Run one scripted turn the way the bridge does, in virtual time."""

    async def drive() -> TurnReport:
        loop = asyncio.get_running_loop()
        clients: list[ManualClaudeSdkClient] = []

        def factory(options: ClaudeAgentOptions) -> ManualClaudeSdkClient:
            clients.append(ManualClaudeSdkClient(options))
            return clients[-1]

        runtime = ClaudeRuntime(sdk_client_factory=factory)
        session = await runtime.start_or_resume(SessionRequest(working_directory="/workspace"))
        client = clients[-1]
        client.turn_scripts.append("hang")  # the script emits every frame

        host = _Host()
        state = TurnEventState()
        output = TurnOutputBuffer()
        request = _PendingRequest(
            user_id=1,
            chat_id=2,
            model=None,
            requested_session_id=None,
            permission_callback=None,
            typing_callback=None,
            future=loop.create_future(),
        )
        apply = host._make_event_applier(
            turn_token=None,
            session=session,
            progress_request=request,
            output=output,
            turn_state=state,
            streaming_handler=None,
            deliver_pending_interim=host._make_interim_deliverer(
                output=output, streaming_handler=None, interim_message_callback=None
            ),
            usage_mode="interactive",
        )
        kinds: list[str] = []

        async def on_event(event: AgentEvent, now: float) -> TurnEventDirective:
            kinds.append(event.kind)
            return await apply(event, now)

        async def interrupt(_outcome: TurnStreamOutcome) -> None:
            await session.interrupt()

        started = loop.time()
        frames = asyncio.ensure_future(script(client))
        try:
            outcome = await asyncio.wait_for(
                consume_turn_stream(
                    session.send_turn("question"),
                    state=state,
                    has_text=lambda: output.has_text,
                    on_event=on_event,
                    interrupt=interrupt,
                    abort_stalled_turn=None,
                    admission_timeout_seconds=BOUNDS["admission"][0],
                    approval_stall_seconds=120.0,
                    terminal_stall_seconds=BOUNDS["terminal"][0],
                    silent_stall_seconds=BOUNDS["silent"][0],
                    interrupt_timeout_seconds=1.0,
                    pending_run_probe=session.pending_run_progress,
                ),
                timeout=TURN_TIMEOUT,
            )
            ended = loop.time()
        finally:
            frames.cancel()
            await asyncio.gather(frames, return_exceptions=True)
            await runtime.close()
        return TurnReport(
            outcome=outcome,
            kinds=kinds,
            text=output.render(lambda text: text),
            interrupts=client.interrupts,
            seconds=ended - started,
            quiet_seconds=ended - (request.last_event_at or started),
        )

    # The adapter's rate limit reads time.monotonic(); give it the same clock.
    # Patched through the method's own globals: sibling test modules re-import
    # telegram_bot.core modules, so a dotted name can reach another copy.
    clock = SimpleNamespace(monotonic=lambda: asyncio.get_running_loop().time())
    with patch.dict(ClaudeSession._route_stream_event.__globals__, {"time": clock}):
        with asyncio.Runner(loop_factory=VirtualTimeLoop) as runner:
            return runner.run(drive())


def _emit(client: ManualClaudeSdkClient, event: Any, *, parent: str | None = None) -> None:
    client.emit(
        StreamEvent(
            uuid=str(uuid.uuid4()),
            session_id=client.session_id,
            event=event,
            parent_tool_use_id=parent,
        )
    )


async def _reach(client: ManualClaudeSdkClient, bound: str) -> None:
    """Bring the turn into the state in which ``bound`` is the one that applies."""

    await asyncio.sleep(1)  # the turn owns the stream by now
    if bound == "silent":  # a tool ran, but no answer text yet
        client.emit_tool_use("tool-1")
        client.emit_tool_result("tool-1")
    elif bound == "terminal":  # some answer text is out
        client.emit_assistant("Writing the file now. ")


async def _generate(client: ManualClaudeSdkClient, event: dict[str, Any], seconds: float) -> None:
    for _ in range(int(seconds / FRAME_GAP)):
        _emit(client, event)
        await asyncio.sleep(FRAME_GAP)


def _finish(client: ManualClaudeSdkClient) -> None:
    client.emit_assistant("done")
    client.emit_result(result="done")


@pytest.mark.parametrize("hidden", [THINKING, TOOL_INPUT], ids=["thinking", "tool-input"])
@pytest.mark.parametrize("bound", list(BOUNDS))
def test_generation_longer_than_every_bound_is_not_cut(
    bound: str, hidden: dict[str, Any]
) -> None:
    async def script(client: ManualClaudeSdkClient) -> None:
        await _reach(client, bound)
        await _generate(client, hidden, 1800)
        _finish(client)

    report = run_turn(script)

    assert report.outcome is TurnStreamOutcome.COMPLETED
    assert report.interrupts == 0
    assert report.seconds > 1800
    assert report.text.endswith("done")


@pytest.mark.parametrize("bound", list(BOUNDS))
def test_a_stream_that_stops_is_released_after_the_same_bound(bound: str) -> None:
    """The bound counts from the last generated frame; pings do not extend it."""

    seconds, outcome = BOUNDS[bound]

    async def script(client: ManualClaudeSdkClient) -> None:
        await _reach(client, bound)
        await _generate(client, THINKING, 600)
        while True:
            _emit(client, PING)
            await asyncio.sleep(5)

    report = run_turn(script)

    assert report.outcome is outcome
    assert report.interrupts == 1
    assert report.seconds == pytest.approx(600 + seconds, abs=5)
    # The stall notice and the "Waiting for progress" line read this clock.
    assert report.quiet_seconds == pytest.approx(seconds, abs=5)


@pytest.mark.parametrize(
    "frame_type",
    [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ],
)
def test_every_part_of_a_response_is_activity(frame_type: str) -> None:
    async def script(client: ManualClaudeSdkClient) -> None:
        await asyncio.sleep(1)
        _emit(client, {"type": frame_type})
        await asyncio.sleep(1)
        _finish(client)

    assert run_turn(script).kinds.count("stream_activity") == 1


@pytest.mark.parametrize(
    "event",
    [PING, {"type": "error", "error": {}}, {"type": "not_known_yet"}, {}, None, "text"],
    ids=["ping", "error", "unknown", "untyped", "null", "string"],
)
def test_a_frame_without_generation_is_not_activity(event: object) -> None:
    async def script(client: ManualClaudeSdkClient) -> None:
        await asyncio.sleep(1)
        _emit(client, event)
        await asyncio.sleep(1)
        _finish(client)

    report = run_turn(script)

    assert "stream_activity" not in report.kinds
    # A malformed frame must not take the connection down either.
    assert report.outcome is TurnStreamOutcome.COMPLETED
    assert report.text == "done"


def test_subagent_frames_are_not_activity_of_the_main_turn() -> None:
    async def script(client: ManualClaudeSdkClient) -> None:
        await asyncio.sleep(1)
        _emit(client, THINKING, parent="tool-1")
        await asyncio.sleep(1)
        _finish(client)

    assert "stream_activity" not in run_turn(script).kinds


def test_answer_text_is_reported_once_and_only_as_text() -> None:
    async def script(client: ManualClaudeSdkClient) -> None:
        await asyncio.sleep(1)
        for word in ("a ", "b ", "c"):
            client.emit_stream_delta(word)
            await asyncio.sleep(FRAME_GAP)
        client.emit_result(result="a b c")

    report = run_turn(script)

    assert report.kinds.count("text_delta") == 3
    assert "stream_activity" not in report.kinds
    assert report.text == "a b c"


def test_activity_is_limited_to_one_signal_a_second() -> None:
    async def script(client: ManualClaudeSdkClient) -> None:
        await asyncio.sleep(1)
        for _ in range(600):  # one minute at ten frames a second
            _emit(client, THINKING)
            await asyncio.sleep(0.1)
        _finish(client)

    assert 50 <= run_turn(script).kinds.count("stream_activity") <= 61
