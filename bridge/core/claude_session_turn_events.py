"""Translate Claude SDK frames into events for one active turn."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging
import re
import time
from typing import TYPE_CHECKING, cast

from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    ServerToolResultBlock,
    ServerToolUseBlock,
    StreamEvent,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from .agent_runtime import (
    CompletionEvent,
    ErrorEvent,
    JsonValue,
    MessageCompletedEvent,
    ReasoningDeltaEvent,
    ResultEvent,
    StreamActivityEvent,
    TextDeltaEvent,
    ToolCompletedEvent,
    ToolStartedEvent,
)
from .progress_language import is_other_language
from .sdk_text import _extract_stream_text_delta, is_edge_block_message

if TYPE_CHECKING:
    from .claude_runtime import _ActiveTurn


logger = logging.getLogger("telegram_bot.core.claude_runtime")

INTERRUPTED_ERROR_CODE = "interrupted"

# #2161: on Claude Fable 5 / 5.1, Mythos 5.x and Opus 5.5 / 5.6 the text the model
# writes *between tool calls* no longer arrives as ``text`` blocks — the API
# returns it as a signed progress-update ``thinking`` block placed right before
# the ``tool_use`` it introduces (``thinking.display: "updates"``; reasoning
# itself stays an empty block). Routing every ThinkingBlock to the private
# reasoning channel therefore silenced the whole turn: no interim narration,
# and the "⏳ Working" bubble was never buried, so it never moved to the room
# bottom. For these models a non-empty thinking block *is* the user-facing
# progress note, so it takes the same interim path a text block did on Opus 5.
PROGRESS_THINKING_MODEL_PREFIXES: tuple[str, ...] = (
    "claude-fable-5",
    "claude-mythos-5",
    "claude-opus-5-5",
    "claude-opus-5-6",
)
# The API's stand-in text for a progress block cut off by max_tokens / context
# window / stop_sequence: not a note the user should read.
PROGRESS_INTERRUPTED_SENTINEL = "This part of the response was interrupted before it finished."


def progress_thinking_model_prefixes(raw: object) -> tuple[str, ...]:
    """Parse the ``CCC_CLAUDE_PROGRESS_THINKING_MODELS`` csv; default list when unset/blank."""
    if raw is None:
        return PROGRESS_THINKING_MODEL_PREFIXES
    prefixes = tuple(
        part.strip().lower() for part in str(raw).split(",") if part.strip()
    )
    return prefixes or PROGRESS_THINKING_MODEL_PREFIXES


def is_progress_thinking_model(model: object, prefixes: tuple[str, ...]) -> bool:
    """Whether ``model`` returns between-tool narration as progress thinking blocks."""
    name = str(model or "").strip().lower()
    return bool(name) and any(name.startswith(prefix) for prefix in prefixes)


# #3300: stream frames that exist only because the model is generating. A
# keep-alive ``ping`` arrives without generation, so it is left out, and so is
# any frame type this adapter does not know: counting one of those would keep a
# dead response alive.
_GENERATION_FRAME_TYPES = frozenset(
    {
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    }
)
# Thinking and tool input arrive as many frames a second. The silence bounds are
# a minute or longer, so one signal a second is precise enough and keeps the
# rest out of the turn queue.
STREAM_ACTIVITY_MIN_INTERVAL_SECONDS = 1.0


def _is_generation_frame(event: object) -> bool:
    """Whether a raw stream frame proves that the model is generating (#3300)."""
    return isinstance(event, Mapping) and event.get("type") in _GENERATION_FRAME_TYPES


_SNAKE_CASE_CODE = re.compile(r"^[a-z][a-z0-9_]*$")
_RETRYABLE_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504, 529})


class ClaudeSessionTurnEventsMixin:
    """Route active-turn Claude frames into provider-neutral events."""

    _active_turn: _ActiveTurn | None
    _observe_background_task_result: Callable[[JsonValue], None]

    @staticmethod
    def _route_stream_event(active: _ActiveTurn, message: StreamEvent) -> None:
        # Only top-level assistant text streams; nested subagent deltas carry
        # parent_tool_use_id and must not pollute the turn's answer text.
        if message.parent_tool_use_id is not None:
            return
        delta = _extract_stream_text_delta(message.event)
        if delta:
            active.streamed_current_message = True
            active.emitted_text = True
            active.queue.put_nowait(TextDeltaEvent(delta))
            return
        # #3300: thinking, tool input and block boundaries show nothing to the
        # user, but they prove the model is generating. Dropping them made a
        # long thought look like a dead stream, and the silence bounds
        # interrupted a healthy turn.
        if not _is_generation_frame(message.event):
            return
        now = time.monotonic()
        last = active.stream_activity_at
        if last is None or now - last >= STREAM_ACTIVITY_MIN_INTERVAL_SECONDS:
            active.stream_activity_at = now
            active.queue.put_nowait(StreamActivityEvent())

    def _route_assistant_message(self, active: _ActiveTurn, message: AssistantMessage) -> None:
        for block in message.content:
            if isinstance(block, TextBlock):
                # Whole-block fallback only when token deltas did not already
                # stream this message; otherwise the text would be doubled.
                if block.text and not active.streamed_current_message:
                    active.emitted_text = True
                    active.queue.put_nowait(TextDeltaEvent(block.text))
            elif isinstance(block, ThinkingBlock):
                progress = self._progress_update_text(message, block)
                if progress is not None and self._progress_in_other_language(progress):
                    # #3109: the note is written by a summarizer that does not
                    # follow the node's output language. Withhold it; the
                    # Working line keeps running and only the count is kept.
                    self._progress_language_dropped = (
                        getattr(self, "_progress_language_dropped", 0) + 1
                    )
                    logger.info(
                        "Withheld progress note in another language: chars=%d",
                        len(progress),
                    )
                elif progress is not None:
                    # A progress note is its own user-visible message: close
                    # any text already streamed for this SDK message, emit the
                    # note, and close it again so the next tool start delivers
                    # it as an interim bubble (#2161). Nothing here streamed
                    # as a text delta, so there is no doubling to guard.
                    self._flush_message_boundary(active)
                    active.emitted_text = True
                    active.queue.put_nowait(TextDeltaEvent(progress))
                    self._flush_message_boundary(active)
                elif block.thinking:
                    active.queue.put_nowait(ReasoningDeltaEvent(block.thinking))
            elif isinstance(block, (ToolUseBlock, ServerToolUseBlock)):
                # A tool in the same assistant message proves any preceding
                # user-visible text was interim; close that message first.
                self._flush_message_boundary(active)
                active.open_tools[block.id] = block.name
                active.queue.put_nowait(
                    ToolStartedEvent(
                        block.id,
                        block.name,
                        cast(Mapping[str, JsonValue], block.input),
                    )
                )
            elif isinstance(block, ServerToolResultBlock):
                self._emit_tool_completed(
                    active,
                    block.tool_use_id,
                    cast(JsonValue, block.content),
                    success=True,
                )
        # Each completed SDK assistant message is a message boundary.
        self._flush_message_boundary(active)
        active.streamed_current_message = False

    def _route_tool_results(self, active: _ActiveTurn, message: UserMessage) -> None:
        content = message.content
        if not isinstance(content, list):
            return
        for block in content:
            if isinstance(block, ToolResultBlock):
                self._emit_tool_completed(
                    active,
                    block.tool_use_id,
                    cast(JsonValue, block.content),
                    success=block.is_error is not True,
                )

    def _emit_tool_completed(
        self,
        active: _ActiveTurn,
        tool_call_id: str,
        result: JsonValue,
        *,
        success: bool,
    ) -> None:
        # Pair by call id: a completion without a recorded start (or a second
        # completion for the same id) never reaches the stream.
        tool_name = active.open_tools.pop(tool_call_id, None)
        if tool_name is None:
            return
        if tool_name == "Bash" and success:
            self._observe_background_task_result(result)
        active.queue.put_nowait(
            ToolCompletedEvent(tool_call_id, tool_name, result, success)
        )

    def _progress_update_text(self, message: AssistantMessage, block: ThinkingBlock) -> str | None:
        """The user-facing progress note carried by ``block``, or None (private reasoning).

        Gated three ways (#2161): the ``claude_progress_thinking`` kill switch,
        the model-prefix allowlist (only generations whose between-tool text is
        documented to arrive as progress-update thinking blocks), and the
        API's interrupted-response sentinel. Settings-free adapters (unit
        tests, the conformance harness) use the defaults.
        """
        settings = getattr(self, "_settings", None)
        if not getattr(settings, "claude_progress_thinking", True):
            return None
        prefixes = progress_thinking_model_prefixes(
            getattr(settings, "claude_progress_thinking_models", None)
        )
        if not is_progress_thinking_model(getattr(message, "model", None), prefixes):
            return None
        text = str(block.thinking or "").strip()
        if not text or text == PROGRESS_INTERRUPTED_SENTINEL:
            return None
        return text

    def _progress_in_other_language(self, text: str) -> bool:
        """Whether a progress note is not in ``CCC_CLAUDE_PROGRESS_LANGUAGE`` (#3109).

        Settings-free adapters use the default (``ko``). Judging must never
        break the turn, so any failure keeps the note.
        """
        settings = getattr(self, "_settings", None)
        try:
            return is_other_language(
                text, getattr(settings, "claude_progress_language", "ko")
            )
        except Exception:
            logger.debug("Progress language check failed", exc_info=True)
            return False

    def take_progress_language_drops(self) -> int:
        """Return and reset the count of withheld progress notes (#3109)."""
        count = int(getattr(self, "_progress_language_dropped", 0) or 0)
        self._progress_language_dropped = 0
        return count

    @staticmethod
    def _flush_message_boundary(active: _ActiveTurn) -> None:
        if active.emitted_text:
            active.queue.put_nowait(MessageCompletedEvent())
            active.emitted_text = False

    def _complete_turn(self, active: _ActiveTurn, message: ResultMessage) -> None:
        if active.interrupt_requested:
            active.queue.put_nowait(
                ErrorEvent(INTERRUPTED_ERROR_CODE, "Claude turn was interrupted")
            )
        elif message.is_error:
            # Include diagnostic fields (subtype/api_error_status/terminal_reason)
            # in the user-facing message when result is empty, per #901.
            text = (message.result or "").strip()
            if not text:
                parts = ["Claude turn failed"]
                if message.subtype and message.subtype != "success":
                    parts.append(f"(subtype: {message.subtype})")
                if message.api_error_status:
                    parts.append(f"(HTTP status: {message.api_error_status})")
                if message.terminal_reason:
                    parts.append(f"(reason: {message.terminal_reason})")
                text = " ".join(parts)
            active.queue.put_nowait(
                ErrorEvent(
                    self._error_code(message.subtype),
                    text,
                    retryable=(
                        message.api_error_status in _RETRYABLE_HTTP_STATUSES
                        or is_edge_block_message(text)  # #2808 Cloudflare 403 block page
                    ),
                )
            )
        else:
            self._flush_message_boundary(active)
            active.queue.put_nowait(self._result_event(message))
            active.queue.put_nowait(CompletionEvent(message.stop_reason or "end_turn"))
        active.finished = True

    @staticmethod
    def _error_code(subtype: str) -> str:
        if subtype and subtype != "success" and _SNAKE_CASE_CODE.match(subtype):
            return subtype
        return "claude_turn_failed"

    @staticmethod
    def _result_event(message: ResultMessage) -> ResultEvent:
        payload: dict[str, JsonValue] = {
            "subtype": message.subtype,
            "result": message.result,
            "session_id": message.session_id,
            "duration_ms": message.duration_ms,
            "num_turns": message.num_turns,
            "total_cost_usd": message.total_cost_usd,
            "usage": cast(JsonValue, message.usage),
        }
        try:
            return ResultEvent(payload)
        except (TypeError, ValueError):
            # Never let a non-JSON usage payload swallow the terminal event.
            return ResultEvent({"subtype": message.subtype, "result": message.result})

    def _fail_active_turn(self, code: str, message: str) -> None:
        active = self._active_turn
        if active is None or active.finished:
            return
        active.queue.put_nowait(ErrorEvent(code, message or "Claude connection failed"))
        active.finished = True
