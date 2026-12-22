"""A finished Danso turn leaves one body-free turn span, like a Claude turn."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from telegram_bot.core.agent_runtime import (
    CompletionEvent,
    ErrorEvent,
    MessageCompletedEvent,
    ResultEvent,
    TextDeltaEvent,
)
from telegram_bot.core.project_chat import ProjectChatHandler
from telegram_bot.core.span_ledger import (
    conversation_ref,
    iter_spans,
    sanitize_span,
    turn_span_from_danso_event,
)

USAGE = {"requests": 2, "inputTokens": 10, "outputTokens": 3, "cacheReadTokens": 4,
         "cacheWriteTokens": 1, "totalTokens": 18}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _span(event) -> dict:
    span = sanitize_span(turn_span_from_danso_event(
        event, session_id="danso-1", model="glm-5.2", duration_s=2.5, end_ts=1_000.0))
    assert span is not None
    return span


def test_a_result_carries_tokens_and_no_price() -> None:
    assert _span(ResultEvent(result={"text": "private answer", "usage": USAGE})) == {
        "kind": "turn", "status": "ok", "start_ts": 997.5, "duration_ms": 2500,
        "gen_ai.operation.name": "invoke_agent", "gen_ai.request.model": "glm-5.2",
        "gen_ai.conversation.id": conversation_ref("danso-1"), "ccc.outcome": "success",
        "gen_ai.usage.input_tokens": 15, "gen_ai.usage.output_tokens": 3,
        "ccc.usage.cache_read_tokens": 4, "ccc.usage.cache_creation_tokens": 1,
    }


def test_an_error_carries_its_code_and_no_tokens_or_message() -> None:
    span = _span(ErrorEvent(code="danso_provider", message="private failure text"))
    assert (span["status"], span["error.type"], span["ccc.outcome"]) == (
        "error", "danso_provider", "danso_provider")
    assert not any(key.startswith(("gen_ai.usage", "ccc.usage", "ccc.cost")) for key in span)
    assert "private" not in str(span)


@pytest.mark.parametrize("result", [{}, {"usage": None}, {"usage": {"inputTokens": "10"}}])
def test_unreadable_usage_still_counts_the_turn(result: dict) -> None:
    span = _span(ResultEvent(result=result))
    assert span["status"] == "ok" and "gen_ai.usage.input_tokens" not in span


class _Runtime:
    supports_session_browsing = False

    def __init__(self, *events) -> None:
        self.events = events

    async def start_or_resume(self, request):
        async def stream():
            for event in self.events:
                yield event

        async def nothing() -> None:
            return None

        return SimpleNamespace(session_id="danso-1", interrupt=nothing, close=nothing,
                               send_turn=lambda message, **_kwargs: stream())

    async def close(self) -> None:
        return None

    async def recycle(self) -> bool:
        return True


async def _turn(tmp_path: Path, provider: str, *events) -> list[dict]:
    handler = ProjectChatHandler(
        settings=SimpleNamespace(
            agent_provider=provider, danso_model="glm-5.2", project_root=tmp_path,
            execution_profile="strict-project", bash_policy="disabled", allowed_user_ids=[7],
            require_allowlist=True, claude_cli_path=None,
            claude_settings_path=tmp_path / "settings.json", enable_streaming=False,
            enable_partial_streaming=False, bot_data_dir=None, task_ledger_path=None,
            session_guard_enabled=False,
        ),
        agent_runtime=_Runtime(*events),
    )
    handler._task_ledger_cache = False
    await handler.process_message("hi", user_id=7, chat_id=9)
    files = sorted((tmp_path.resolve() / ".telegram_bot" / "spans").glob("*.jsonl"))
    return [span for path in files for span in iter_spans(path)]


@pytest.mark.anyio
async def test_a_danso_turn_writes_one_span(tmp_path: Path) -> None:
    (span,) = await _turn(
        tmp_path, "danso", TextDeltaEvent(text="ok"), MessageCompletedEvent(),
        ResultEvent(result={"text": "ok", "usage": USAGE}), CompletionEvent(stop_reason="stop"))
    assert span["status"] == "ok" and span["gen_ai.usage.input_tokens"] == 15
    assert span["gen_ai.request.model"] == "glm-5.2"
    assert 0 <= span["duration_ms"] < 60_000


@pytest.mark.anyio
async def test_a_failed_danso_turn_writes_one_error_span(tmp_path: Path) -> None:
    (span,) = await _turn(tmp_path, "danso", ErrorEvent(code="danso_provider", message="x"))
    assert span["status"] == "error" and span["error.type"] == "danso_provider"


@pytest.mark.anyio
async def test_other_providers_keep_their_own_path(tmp_path: Path) -> None:
    spans = await _turn(
        tmp_path, "piri", TextDeltaEvent(text="ok"), MessageCompletedEvent(),
        ResultEvent(result={"text": "ok", "usage": USAGE}), CompletionEvent(stop_reason="stop"))
    assert spans == []
