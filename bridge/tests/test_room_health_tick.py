"""Room frontends' health.json reporting (#1895 follow-up, #1820): bound to the
frontend's data dir, marked at startup/shutdown, refreshed by a workload tick
so an idle frontend no longer looks dead to fleet freshness checks, and marked
per agent turn.

This is the room bot core both room frontends run, driven through the neutral
``FakeRoomBot`` (#3138 PR 5). Each frontend's transport verdict (Matrix: the
sync loop and outbox, ``test_matrix_health_tick.py``; 「한데」: the socket,
``test_hande_bot.py``) is tested with that frontend.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

# #3138 PR 2: the bot core looks these names up in core.frontend.room_bot, so
# that is the module to patch.
from telegram_bot.core.frontend import room_bot
from room_frontend_fakes import FakeTransport, _attach, _bot
from room_frontend_fakes import room_config_fixture  # noqa: F401 - registers the room_config fixture

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class RecordingReporter:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def __getattr__(self, name: str):
        def record(*args: Any, **kwargs: Any) -> None:
            self.calls.append((name, args, kwargs))
        return record

    def names(self) -> list[str]:
        return [name for name, _a, _k in self.calls]


async def _until_calls(reporter: RecordingReporter, minimums: dict[str, int], timeout: float = 5.0) -> None:
    """Keep the transport leg alive until the health loop has ticked enough (#2008).

    A fixed sleep window assumed the first ticks land within tens of
    milliseconds; on a loaded CI runner the startup path can take most of
    that window and only one tick lands. Polling to a count, bounded by a
    generous deadline, keeps the assertion meaning without the race.
    """

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        names = reporter.names()
        if all(names.count(name) >= count for name, count in minimums.items()):
            return
        await asyncio.sleep(0.005)


@pytest.mark.anyio
async def test_startup_records_missing_provider_env_instead_of_healthy(tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """#1771: a room frontend unit bypasses start.sh; a provider env that never
    reached it must show up at startup (names only), not as a healthy agent."""
    reporter = RecordingReporter()
    monkeypatch.setattr(room_bot, "health_reporter", reporter)
    monkeypatch.setattr(room_bot, "_HEALTH_INTERVAL_S", 0.01)
    seen: list[Any] = []

    def problem(settings: Any, environ: Any = None) -> str:
        seen.append(settings)
        return "required provider environment missing: provider=codex missing=CCC_CODEX_REAL_CLI_PATH"

    monkeypatch.setattr(room_bot, "provider_environment_problem", problem)
    bot, _chat, _manager = _bot(tmp_path)
    holder = await _attach(bot)

    async def body(transport: FakeTransport) -> None:
        await _until_calls(reporter, {"record_workload": 1})
    holder["body"] = body
    await bot.serve()

    names = reporter.names()
    assert names[:4] == ["bind", "initialize_process", "mark_starting", "record_agent_error"]
    assert "record_agent_ok" not in names
    assert reporter.calls[3][1] == (
        "required provider environment missing: provider=codex missing=CCC_CODEX_REAL_CLI_PATH",
    )
    assert seen == [bot._settings]


@pytest.mark.anyio
async def test_health_tick_survives_reporter_errors_and_missing_snapshots(tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    class ExplodingReporter(RecordingReporter):
        def __getattr__(self, name: str):
            if name == "record_workload":
                def boom(*a: Any, **k: Any) -> None:
                    self.calls.append(("record_workload", a, k))
                    raise RuntimeError("disk full")
                return boom
            return super().__getattr__(name)

    reporter = ExplodingReporter()
    monkeypatch.setattr(room_bot, "health_reporter", reporter)
    monkeypatch.setattr(room_bot, "_HEALTH_INTERVAL_S", 0.01)
    bot, _chat, _manager = _bot(tmp_path)  # FakeProjectChat has no workload_snapshot
    holder = await _attach(bot)

    async def body(transport: FakeTransport) -> None:
        await _until_calls(reporter, {"record_workload": 2})
    holder["body"] = body
    await bot.serve()  # a failing tick never stops the transport leg

    ticks = [c for c in reporter.calls if c[0] == "record_workload"]
    assert len(ticks) >= 2 and ticks[0][1] == (0, 0.0)  # idle: no active transport job
    assert holder["transport"].events == ["open", "run", "close"]
    assert reporter.names()[-1] == "mark_unavailable"


# --- #1820: per-turn agent marks ---------------------------------------------


def _bound_reporter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from telegram_bot.utils.health import DeferredHealthReporter

    reporter = DeferredHealthReporter()
    reporter.bind(tmp_path / "data", agent_provider="codex")
    monkeypatch.setattr(room_bot, "health_reporter", reporter)
    return reporter


def _agent(tmp_path: Path) -> dict[str, Any]:
    import json

    return json.loads((tmp_path / "data" / "health.json").read_text())["agent"]


@pytest.mark.anyio
async def test_completed_turn_updates_agent_last_ok_at(tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from room_frontend_fakes import FakeSink, _job

    reporter = _bound_reporter(tmp_path, monkeypatch)
    reporter.record_agent_error("synthetic earlier failure")
    bot, _chat, _manager = _bot(tmp_path)
    bot._health_active = True
    await bot.run_turn(_job("hello"), sink=FakeSink(), session_id=None, room_kind="direct")
    agent = _agent(tmp_path)
    assert agent["state"] == "healthy" and agent["last_ok_at"] and agent["last_error"] == ""


@pytest.mark.anyio
async def test_failed_turn_records_agent_error(tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from telegram_bot.core.project_chat_types import ChatResponse
    from room_frontend_fakes import FakeSink, _job

    _bound_reporter(tmp_path, monkeypatch)
    bot, chat, _manager = _bot(tmp_path)
    bot._health_active = True
    chat.response = ChatResponse(
        content="x", success=False, error="request timed out", failure_class="admission-timeout/none"
    )
    await bot.run_turn(_job("hello"), sink=FakeSink(), session_id=None, room_kind="direct")
    agent = _agent(tmp_path)
    assert agent["state"] == "degraded"
    assert agent["last_error"] == "agent turn failed: admission-timeout/none / request timed out"


@pytest.mark.anyio
async def test_non_agent_outcomes_and_inactive_reporter_leave_agent_untouched(tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from telegram_bot.core.project_chat_types import ChatResponse
    from room_frontend_fakes import FakeSink, _job

    reporter = RecordingReporter()
    monkeypatch.setattr(room_bot, "health_reporter", reporter)
    bot, chat, _manager = _bot(tmp_path)
    bot._health_active = True
    for response in (
        ChatResponse(content="x", success=False, error="bridge_draining"),
        ChatResponse(content="x", success=False, error="coalesced_turn", failure_class="coalesced-turn"),
        ChatResponse(content="x", success=False, error="paused", failure_class="danso_task_paused"),
        ChatResponse(content="Recovery selection expired; use /task_recover.", success=False),
    ):
        chat.response = response
        await bot.run_turn(_job("hello"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert not [c for c in reporter.calls if c[0].startswith("record_agent")]
    # Outside serve() (health not bound) a completed turn records nothing.
    bot._health_active = False
    chat.response = ChatResponse(content="ok", session_id="s-1")
    await bot.run_turn(_job("hello"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert not [c for c in reporter.calls if c[0].startswith("record_agent")]


@pytest.mark.anyio
async def test_turn_exception_is_recorded_by_type_and_reraised(tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    reporter = RecordingReporter()
    monkeypatch.setattr(room_bot, "health_reporter", reporter)
    bot, _chat, _manager = _bot(tmp_path)
    bot._health_active = True

    async def boom() -> Any:
        raise RuntimeError("secret-looking detail")

    with pytest.raises(RuntimeError):
        await bot._record_turn_health(boom())
    assert reporter.calls == [("record_agent_error", ("agent turn failed: RuntimeError",), {})]

    async def cancelled() -> Any:
        raise asyncio.CancelledError

    reporter.calls.clear()
    with pytest.raises(asyncio.CancelledError):
        await bot._record_turn_health(cancelled())
    assert reporter.calls == []


@pytest.mark.anyio
async def test_skills_turn_records_agent_health(tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from telegram_bot.core.project_chat_types import ChatResponse
    from room_frontend_fakes import FakeSink, _job

    reporter = RecordingReporter()
    monkeypatch.setattr(room_bot, "health_reporter", reporter)
    bot, chat, _manager = _bot(tmp_path)
    bot._health_active = True
    await bot.run_turn(_job("/skills"), sink=FakeSink(), session_id=None, room_kind="direct")
    chat.response = ChatResponse(content="x", success=False, error="provider exploded")
    await bot.run_turn(_job("/skills"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert [c for c in reporter.calls if c[0].startswith("record_agent")] == [
        ("record_agent_ok", (), {}),
        ("record_agent_error", ("agent turn failed: provider exploded",), {}),
    ]


@pytest.mark.anyio
async def test_turn_timeout_cancellation_records_agent_error_but_stop_does_not(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reporter = RecordingReporter()
    monkeypatch.setattr(room_bot, "health_reporter", reporter)
    bot, _chat, _manager = _bot(tmp_path)
    bot._health_active = True
    bot._transport = FakeTransport({}, None)

    async def cancelled() -> Any:
        raise asyncio.CancelledError

    bot._transport.turn_timed_out = False  # /stop or shutdown
    with pytest.raises(asyncio.CancelledError):
        await bot._record_turn_health(cancelled())
    assert reporter.calls == []
    bot._transport.turn_timed_out = True  # transport turn_timeout expired
    with pytest.raises(asyncio.CancelledError):
        await bot._record_turn_health(cancelled())
    assert reporter.calls == [("record_agent_error", ("turn-timeout",), {})]


# --- #2305: provider autonomous turns keep the room health tick busy ----------


def test_workload_snapshot_counts_provider_autonomous_turn(tmp_path: Path) -> None:
    """A task-notification continuation owns no registry turn and no transport
    job, yet the room health tick must publish it as in-flight work so a
    restart that trusts ``turn_occupancy`` does not kill it. Runs the real
    ``ProjectChatHandler`` aggregation, not a fake ``workload_snapshot``."""
    from types import SimpleNamespace

    from telegram_bot.core.agent_session_registry import AgentSessionEntry
    from test_project_chat_codex import FakeRuntime, _handler

    bot, _chat, _manager = _bot(tmp_path)
    handler = _handler(tmp_path / "chat", FakeRuntime())
    bot._project_chat = handler
    assert bot._workload_snapshot(100.0) == (0, 0.0, 0)

    handler._agent_session_registry.put_cached(
        (7, 70),
        AgentSessionEntry(
            session=SimpleNamespace(autonomous_workload_snapshot=lambda now: (1, 42.0)),
            last_used_at=1.0,
        ),
    )
    assert bot._workload_snapshot(100.0) == (1, 42.0, 0)
