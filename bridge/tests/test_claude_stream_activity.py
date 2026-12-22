"""Text-free Claude stream frames count as activity, at a bounded rate.

The CLI streams a frame about once a second while the model thinks or writes a
tool call. The adapter used to drop all of them, so one long response looked
like silence and the turn was cut at the silence limits (300 s by default).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from claude_agent_sdk import StreamEvent

from telegram_bot.core import claude_session_turn_events as turn_events
from telegram_bot.core.agent_runtime import AgentEvent, StreamActivityEvent, TextDeltaEvent, deny_approval
from telegram_bot.core.claude_runtime import _ActiveTurn


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(turn_events.time, "monotonic", fake.monotonic)
    return fake


def _turn() -> _ActiveTurn:
    return _ActiveTurn(queue=asyncio.Queue(), approval_handler=deny_approval, generation=1)


def _route(turn: _ActiveTurn, event: dict[str, Any], *, parent: str | None = None) -> list[AgentEvent]:
    turn_events.ClaudeSessionTurnEventsMixin._route_stream_event(
        turn,
        StreamEvent(uuid="u", session_id="s", event=event, parent_tool_use_id=parent),
    )
    out: list[AgentEvent] = []
    while not turn.queue.empty():
        out.append(turn.queue.get_nowait())
    return out


def _delta(kind: str, **fields: str) -> dict[str, Any]:
    return {"type": "content_block_delta", "delta": {"type": kind, **fields}}


@pytest.mark.parametrize(
    "event",
    [
        {"type": "message_start", "message": {}},
        # Opus 5.6 withholds reasoning text: the delta arrives empty.
        _delta("thinking_delta", thinking=""),
        _delta("signature_delta", signature="x"),
        _delta("input_json_delta", partial_json='{"content": "long file'),
    ],
)
def test_a_text_free_frame_is_activity(clock: Clock, event: dict[str, Any]) -> None:
    turn = _turn()

    assert _route(turn, event) == [StreamActivityEvent()]
    # It is not text: no draft, and the whole-block fallback stays available.
    assert turn.emitted_text is False
    assert turn.streamed_current_message is False


def test_activity_is_throttled_not_one_event_per_frame(clock: Clock) -> None:
    turn = _turn()
    frame = _delta("thinking_delta", thinking="")
    produced = 0
    for _ in range(600):  # ten minutes at one frame per second
        produced += len(_route(turn, frame))
        clock.now += 1.0

    assert produced == 600 / turn_events.STREAM_ACTIVITY_INTERVAL_SECONDS


def test_text_still_streams_and_does_not_add_activity(clock: Clock) -> None:
    turn = _turn()

    assert _route(turn, _delta("text_delta", text="hi")) == [TextDeltaEvent("hi")]
    assert turn.streamed_current_message is True


def test_subagent_frames_are_left_to_the_delegated_task_limits(clock: Clock) -> None:
    turn = _turn()

    assert _route(turn, _delta("thinking_delta", thinking=""), parent="toolu_1") == []
