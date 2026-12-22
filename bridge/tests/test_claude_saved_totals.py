"""A resumed Claude session continues from the totals its transcript saved.

The first result after a bridge restart therefore carries every earlier turn;
the ledger and the turn span must record only the new one.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from telegram_bot.core.agent_runtime import CompletionEvent, MessageCompletedEvent
from telegram_bot.core.claude_saved_totals import (
    NO_SAVED_TOTALS,
    delta_from_saved_totals,
    load_saved_claude_totals,
)
from telegram_bot.core.project_chat import ProjectChatHandler
from telegram_bot.core.usage import parse_claude_result

SID = "0341f8a1-0000-4000-8000-000000000001"
MODEL = "claude-opus-5-5"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _model(cost: float, cache_read: int) -> dict:
    return {"inputTokens": 10, "outputTokens": 20, "cacheReadInputTokens": cache_read,
            "cacheCreationInputTokens": 30, "costUSD": cost}


def _cost_state(cost: float, cache_read: int) -> str:
    return json.dumps(
        {"type": "cost-state", "sessionId": SID, "totalCostUSD": cost,
         "modelUsage": {MODEL: _model(cost, cache_read)}},
        separators=(",", ":"),
    )


def _transcript(root: Path, *lines: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{SID}.jsonl"
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def _result(cost: float, cache_read: int, *, model: str = MODEL) -> SimpleNamespace:
    return SimpleNamespace(
        subtype="success", duration_ms=1000, is_error=False, session_id=SID, uuid=None,
        usage={}, model_usage={model: _model(cost, cache_read)}, total_cost_usd=cost,
    )


# ---- reading the transcript --------------------------------------------------


def test_reads_the_last_saved_entry(tmp_path: Path) -> None:
    _transcript(
        tmp_path,
        _cost_state(13.87, 1_000),
        '{"type":"user","message":{"content":"hi"}}',
        _cost_state(127.84, 9_000),
        '{"type":"assistant","message":{"content":"later turns, unclean exit"}}',
    )
    saved = load_saved_claude_totals(tmp_path, SID)
    assert saved.total_cost_usd == 127.84
    assert [(m.model, m.cache_read_input_tokens) for m in saved.models] == [(MODEL, 9_000)]
    # Never a /usage reading: get_usage requires an observation time.
    assert saved.observed_at is None


def test_message_text_quoting_an_entry_is_not_an_entry(tmp_path: Path) -> None:
    quoted = json.dumps({"type": "user", "message": {"content": _cost_state(999.0, 1)}})
    _transcript(tmp_path, _cost_state(5.0, 500), quoted)
    assert load_saved_claude_totals(tmp_path, SID).total_cost_usd == 5.0


def test_a_damaged_newer_entry_falls_back_to_the_older_one(tmp_path: Path) -> None:
    _transcript(tmp_path, _cost_state(5.0, 500), _cost_state(6.0, 600)[:-9])
    assert load_saved_claude_totals(tmp_path, SID).total_cost_usd == 5.0


@pytest.mark.parametrize("content", [None, "", '{"type":"user"}\n'])
def test_nothing_saved_reads_as_zero(tmp_path: Path, content: str | None) -> None:
    if content is not None:
        (tmp_path / f"{SID}.jsonl").write_text(content, encoding="utf-8")
    assert load_saved_claude_totals(tmp_path, SID) == NO_SAVED_TOTALS


def test_a_session_id_cannot_leave_the_transcript_directory(tmp_path: Path) -> None:
    _transcript(tmp_path, _cost_state(5.0, 500))
    assert load_saved_claude_totals(tmp_path / "sub", f"../{SID}") == NO_SAVED_TOTALS


# ---- the first turn's share --------------------------------------------------


def test_only_what_was_added_since_the_saved_totals_counts(tmp_path: Path) -> None:
    _transcript(tmp_path, _cost_state(127.84, 9_000))
    saved = load_saved_claude_totals(tmp_path, SID)
    delta = delta_from_saved_totals(saved, parse_claude_result(_result(130.0, 9_700)))
    assert delta.total_cost_usd == pytest.approx(2.16)
    assert delta.models[0].cache_read_input_tokens == 700


@pytest.mark.parametrize(
    "current",
    [_result(0.8, 100), _result(9.0, 100), _result(9.0, 9_000, model="claude-other")],
    ids=["lower-total", "costlier-first-turn", "other-model"],
)
def test_a_cli_that_started_over_is_taken_as_is(tmp_path: Path, current: SimpleNamespace) -> None:
    _transcript(tmp_path, _cost_state(5.0, 500))
    snapshot = parse_claude_result(current)
    assert delta_from_saved_totals(load_saved_claude_totals(tmp_path, SID), snapshot) is snapshot


# ---- the bridge call sites ---------------------------------------------------


class _Ledger:
    def __init__(self) -> None:
        self.costs: list[float] = []

    def record_snapshot(self, snapshot, **_kwargs) -> None:
        self.costs.append(round(snapshot.total_cost_usd, 2))


class _Session:
    session_id = SID

    async def _events(self):
        yield MessageCompletedEvent("ok")
        yield CompletionEvent()

    def send_turn(self, message, **_kwargs):
        return self._events()

    async def interrupt(self) -> None:
        return None

    async def close(self) -> None:
        return None


class _Runtime:
    supports_session_browsing = False

    def __init__(self, on_start=lambda: None) -> None:
        self.on_start = on_start

    async def start_or_resume(self, request):
        self.on_start()
        return _Session()

    async def close(self) -> None:
        return None

    async def recycle(self) -> bool:
        return True


def _handler(tmp_path: Path, runtime: _Runtime, provider: str = "claude") -> ProjectChatHandler:
    handler = ProjectChatHandler(
        settings=SimpleNamespace(
            agent_provider=provider, project_root=tmp_path, execution_profile="strict-project",
            bash_policy="disabled", allowed_user_ids=[7], require_allowlist=True,
            claude_cli_path=None, claude_settings_path=tmp_path / "settings.json",
            enable_streaming=False, enable_partial_streaming=False, bot_data_dir=None,
            task_ledger_path=None, session_guard_enabled=False,
        ),
        agent_runtime=runtime,
    )
    handler._task_ledger_cache = False
    handler.conversations_dir = tmp_path / "transcripts"
    handler._cost_ledger = _Ledger()
    handler._span_ledger = None
    return handler


@pytest.mark.anyio
async def test_a_restarted_bridge_records_the_turn_not_the_session(tmp_path: Path) -> None:
    path = _transcript(tmp_path / "transcripts", _cost_state(127.84, 9_000))

    def saves_newer_totals() -> None:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(_cost_state(500.0, 99_000) + "\n")

    # The entry is read before the CLI starts, so one it writes later is not
    # mistaken for the totals it continued from.
    handler = _handler(tmp_path, _Runtime(on_start=saves_newer_totals))
    await handler.process_message("hi", user_id=7, chat_id=9, session_id=SID)

    for cost, cache_read in ((130.0, 9_700), (130.5, 9_900)):
        handler.record_claude_result_snapshot(7, 9, _result(cost, cache_read))
    assert handler._cost_ledger.costs == [2.16, 0.5]


@pytest.mark.anyio
async def test_an_unclean_exit_falls_back_below_what_the_bridge_last_saw(tmp_path: Path) -> None:
    """The CLI died without saving, so its successor starts from the older entry
    and reports less than the bridge's own last snapshot."""

    _transcript(tmp_path / "transcripts", _cost_state(127.84, 9_000))
    handler = _handler(tmp_path, _Runtime())
    handler.record_claude_result_snapshot(7, 9, _result(141.0, 12_000))
    handler._cost_ledger.costs.clear()

    await handler.process_message("hi", user_id=7, chat_id=9, session_id=SID)
    handler.record_claude_result_snapshot(7, 9, _result(130.0, 9_700))
    assert handler._cost_ledger.costs == [2.16]


@pytest.mark.anyio
async def test_a_zeroed_error_result_does_not_use_up_the_baseline(tmp_path: Path) -> None:
    _transcript(tmp_path / "transcripts", _cost_state(127.84, 9_000))
    handler = _handler(tmp_path, _Runtime())
    await handler.process_message("hi", user_id=7, chat_id=9, session_id=SID)

    zeroed = SimpleNamespace(
        subtype="error_during_execution", duration_ms=0, is_error=True, session_id=SID,
        uuid=None, usage={}, model_usage={}, total_cost_usd=0.0,
    )
    handler.record_claude_result_snapshot(7, 9, zeroed)
    handler.record_claude_result_snapshot(7, 9, _result(130.0, 9_700))
    assert handler._cost_ledger.costs == [0.0, 2.16]


@pytest.mark.anyio
async def test_a_new_session_counts_from_zero(tmp_path: Path) -> None:
    _transcript(tmp_path / "transcripts", _cost_state(127.84, 9_000))
    handler = _handler(tmp_path, _Runtime())
    await handler.process_message("hi", user_id=7, chat_id=9, session_id=SID, new_session=True)
    handler.record_claude_result_snapshot(7, 9, _result(128.0, 9_100))
    assert handler._cost_ledger.costs == [128.0]


@pytest.mark.anyio
async def test_other_providers_never_read_the_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from telegram_bot.core import project_chat

    monkeypatch.setattr(project_chat, "load_saved_claude_totals", lambda *_: pytest.fail("read"))
    handler = _handler(tmp_path, _Runtime(), provider="piri")
    await handler.process_message("hi", user_id=7, chat_id=9, session_id=SID)
    assert handler._claude_usage_baselines == {}
