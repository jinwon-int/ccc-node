"""MatrixBot frontend over ProjectChatHandler (#1780 PR-2b).

Everything the bot touches is faked at the handler / session-manager /
transport seam; ``telegram_bot.core.matrix.state`` (written in parallel) is
replaced by a stub module so ``load_config`` can be exercised lazily.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import time
import types
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import anyio
import pytest

from telegram_bot.core import restart_handoff
from telegram_bot.contracts.agent_runtime import ModelInfo
from telegram_bot.core.approval_contract import build_approval_snapshot
from telegram_bot.core.agent_runtime import ApprovalDecision, ApprovalRequestEvent
from telegram_bot.core.matrix.bot import (
    DIRECT_ROOMS_FILENAME,
    IDS_FILENAME,
    MatrixBot,
    MatrixConfigError,
    MatrixTurnRunner,
)
from telegram_bot.core.matrix.state import Request
from telegram_bot.core.matrix.transport import MatrixTransport, ReplyParent
from telegram_bot.core.matrix_ids import MatrixIdMap
from telegram_bot.core.project_chat_types import ChatResponse
from telegram_bot.core.session_scope import is_group_conversation
from telegram_bot.core.usage import UsageSnapshot

OWNER = "@owner:example.org"
KID = "@kid:example.org"
DM_ROOM = "!dm:example.org"
FAMILY_ROOM = "!family:example.org"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def matrix_config(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    config = {
        "homeserver": "https://matrix.example.org",
        "account": "@bridge:example.org",
        "device_id": "DEV",
        "owner": OWNER,
        "rooms": [DM_ROOM],
        "family_rooms": [FAMILY_ROOM],
        "family_users": [KID, OWNER],
        "not_before_ms": 0,
        "loaded_from": [],
    }
    module = types.ModuleType("telegram_bot.core.matrix.state")

    def load_config(path: Path) -> dict[str, Any]:
        config["loaded_from"].append(Path(path))
        return dict(config)

    module.load_config = load_config  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "telegram_bot.core.matrix.state", module)
    return config


def _settings(tmp_path: Path, **overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = dict(
        agent_provider="codex",
        project_root=tmp_path,
        execution_profile="owner-operator",
        bash_policy="approve-each",
        allowed_user_ids=[7],
        require_allowlist=True,
        claude_settings_path=tmp_path / "claude" / "settings.json",
        bot_data_dir=tmp_path / "data",
        matrix_config_path=tmp_path / "matrix.json",
        telegram_session_scope="per-user-chat",
        danso_model="gpt-6-astra",
        bridge_memory_mode="off",
        auto_new_session_after_hours=None,
        matrix_startup_banner=False,  # lifecycle tests assert exact notice lists
    )
    values.update(overrides)
    return SimpleNamespace(**values)


class FakeProjectChat:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.response = ChatResponse(content="answer", session_id="s-new")
        self.models = [
            ModelInfo(
                id="gpt-5",
                display_name="GPT-5",
                default_reasoning_effort="medium",
                supported_reasoning_efforts=("low", "medium", "high"),
                is_default=True,
            ),
            ModelInfo(id="gpt-5-mini", display_name="GPT-5 mini"),
        ]
        self.models_error: Exception | None = None
        self.usage_calls: list[tuple[int, int, str | None]] = []
        self.stop_calls: list[tuple[int, int | None]] = []
        self.stop_result = True
        self.invalidated: list[tuple[int, int | None]] = []
        self.streaming_cancelled: list[tuple[int, int | None]] = []
        self.sender: Any = None
        self.usage_meter = None
        self.approval_active = True
        self.conversations_dir = None
        self._memory_route = "matrix"
        self.on_process: Any = None

    async def process_message(self, **kwargs: Any) -> ChatResponse:
        self.calls.append(kwargs)
        if self.on_process is not None:
            await self.on_process(kwargs)
        return self.response

    async def get_usage(self, user_id: int, chat_id: int, session_id: str | None) -> UsageSnapshot:
        self.usage_calls.append((user_id, chat_id, session_id))
        return UsageSnapshot(provider="codex")

    async def list_runtime_models(self) -> list[ModelInfo]:
        if self.models_error is not None:
            raise self.models_error
        return list(self.models)

    async def stop(self, user_id: int, chat_id: int | None = None) -> bool:
        self.stop_calls.append((user_id, chat_id))
        return self.stop_result

    async def cancel_user_streaming(self, user_id: int, chat_id: int | None = None) -> bool:
        self.streaming_cancelled.append((user_id, chat_id))
        return False

    def invalidate_agent_approvals(self, user_id: int, chat_id: int | None = None) -> None:
        self.invalidated.append((user_id, chat_id))

    def is_agent_approval_active(self, user_id: int, chat_id: int, generation: int) -> bool:
        return self.approval_active

    def set_async_completion_sender(self, sender: Any) -> None:
        self.sender = sender

    def render_cost_report(self, *, days: int = 7) -> str:
        return f"cost report {days}d"


class FakeSessionManager:
    def __init__(self, provider: str = "codex") -> None:
        self.provider = provider
        self.rows: dict[Any, dict[str, Any]] = {}
        self.patches: list[tuple[Any, dict[str, Any], set[str]]] = []
        self.auto_new = False
        self.last_user_message_at: list[tuple[Any, Any]] = []

    def _row(self, key: Any) -> dict[str, Any]:
        return self.rows.setdefault(key, {"provider": self.provider, "reply_mode": "text"})

    async def get_session(self, key: Any) -> dict[str, Any]:
        return dict(self._row(key))

    async def align_active_provider(self, key: Any) -> tuple[dict[str, Any], bool]:
        row = self._row(key)
        if row["provider"] == self.provider:
            return dict(row), False
        await self.patch_session(
            key,
            updates={"provider": self.provider, "session_id": None, "new_session": True},
            remove_fields={"model", "effort"},
        )
        return dict(row), True

    async def patch_session(
        self, key: Any, *, updates: Any = None, remove_fields: Any = ()
    ) -> None:
        row = self._row(key)
        row.update(dict(updates or {}))
        for field in remove_fields:
            row.pop(field, None)
        self.patches.append((key, dict(updates or {}), set(remove_fields)))

    async def patch_session_if(self, key: Any, *, expected: Any, updates: Any) -> bool:
        row = self._row(key)
        if all(row.get(k) == v for k, v in expected.items()):
            row.update(updates)
            return True
        return False

    async def should_start_new_session(self, key: Any, now: Any = None) -> bool:
        return self.auto_new

    async def set_last_user_message_at(self, key: Any, at: Any = None) -> None:
        self.last_user_message_at.append((key, at))


class FakeSink:
    def __init__(self, approve: Any = True) -> None:
        self.typing_calls = 0
        self.interims: list[str] = []
        self.statuses: list[str | None] = []
        self.approvals: list[tuple[str, Any]] = []
        self.approve = approve

    async def typing(self) -> None:
        self.typing_calls += 1

    async def interim(self, text: str) -> None:
        self.interims.append(text)

    async def status(self, text: str | None) -> None:
        self.statuses.append(text)

    async def approval(self, description: str, arguments: Any) -> bool:
        self.approvals.append((description, arguments))
        if isinstance(self.approve, Exception):
            raise self.approve
        return bool(self.approve)


class FakeTransport:
    def __init__(self, config: Any, runner: Any, *, script: Any = None, fail_run: bool = False) -> None:
        self.config = config
        self.runner = runner
        self.script = script
        self.fail_run = fail_run
        self.events: list[str] = []
        self.notices: list[tuple[str, str]] = []
        self.notice_keys: list[str | None] = []
        self.kinds: dict[str, str] = {DM_ROOM: "direct", FAMILY_ROOM: "family"}

    async def open(self, initialize: bool = False) -> None:
        self.events.append("open")

    async def run(self) -> None:
        self.events.append("run")
        if self.script is not None:
            await self.script(self)
        if self.fail_run:
            raise RuntimeError("sync loop died")

    async def close(self) -> None:
        self.events.append("close")

    def enqueue_notice(self, room_id: str, text: str, *, key: str | None = None) -> None:
        self.notices.append((room_id, text))
        self.notice_keys.append(key)

    def room_kind(self, room_id: str) -> str:
        return self.kinds.get(room_id, "family")


class FormattedTransport(FakeTransport):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.formatted: list[tuple[str, str, str | None]] = []

    async def send_formatted(self, room_id: str, body: str, formatted_body: str | None) -> None:
        self.formatted.append((room_id, body, formatted_body))


def _job(body: str, *, sender: str = OWNER, room: str = DM_ROOM, event_id: str = "$e1") -> dict[str, Any]:
    return {"event_id": event_id, "room_id": room, "sender": sender, "scope": "ab" * 32, "body": body}


def _bot(tmp_path: Path, **overrides: Any) -> tuple[MatrixBot, FakeProjectChat, FakeSessionManager]:
    settings = _settings(tmp_path, **overrides)
    chat = FakeProjectChat()
    manager = FakeSessionManager(provider=settings.agent_provider)
    bot = MatrixBot(settings, project_chat=chat, session_manager=manager, clock=SimpleNamespace(time=lambda: 1_700_000_000.0))
    return bot, chat, manager


def _resume_existing_session(bot: MatrixBot, manager: FakeSessionManager, session_id: str = "s-0") -> None:
    """Seed a resumable session for the owner's DM so no session-start banner is posted."""

    manager.rows[bot.ids.user_id(OWNER)] = {"provider": manager.provider, "session_id": session_id}


async def _attach(bot: MatrixBot, transport_cls: type[FakeTransport] = FakeTransport) -> FakeTransport:
    """Run the lifecycle with a transport whose ``run`` hands control back to the test."""

    holder: dict[str, Any] = {}

    async def script(transport: FakeTransport) -> None:
        holder["transport"] = transport
        await holder["body"](transport)

    bot._transport_factory = lambda config, runner: transport_cls(config, runner, script=script)
    return holder  # type: ignore[return-value]


# --- configuration -----------------------------------------------------------


def test_missing_matrix_config_path_is_a_clear_error(tmp_path: Path) -> None:
    bot, _chat, _manager = _bot(tmp_path, matrix_config_path=None)
    with pytest.raises(MatrixConfigError, match="matrix_config_path"):
        bot.config_path()
    with pytest.raises(MatrixConfigError, match="matrix_config_path"):
        bot.validate_runtime_paths()
    settings = _settings(tmp_path)
    del settings.matrix_config_path
    bot = MatrixBot(settings, project_chat=FakeProjectChat(), session_manager=FakeSessionManager())
    with pytest.raises(MatrixConfigError, match="matrix_config_path"):
        bot.validate_runtime_paths()


def test_validate_runtime_paths(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, _chat, _manager = _bot(tmp_path)
    with pytest.raises(MatrixConfigError, match="not found"):
        bot.validate_runtime_paths()
    (tmp_path / "matrix.json").write_text("{}")
    bot.validate_runtime_paths()
    # A corrupt persisted id map fails closed instead of renumbering rooms.
    ids_path = tmp_path / "data" / IDS_FILENAME
    ids_path.parent.mkdir(parents=True)
    ids_path.write_text("{not json")
    bot, _chat, _manager = _bot(tmp_path)
    with pytest.raises(ValueError, match="matrix id map"):
        bot.validate_runtime_paths()


def test_load_config_is_lazy_and_cached(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, _chat, _manager = _bot(tmp_path)
    assert matrix_config["loaded_from"] == []
    assert bot.load_config()["owner"] == OWNER
    bot.load_config()
    assert matrix_config["loaded_from"] == [tmp_path / "matrix.json"]


def test_allowed_user_ints_covers_owner_and_family(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, _chat, _manager = _bot(tmp_path)
    ints = bot.allowed_user_ints()
    assert ints == [bot.ids.user_id(OWNER), bot.ids.user_id(KID)]  # deduped, owner first
    assert all(i > 1_000_000_000_000 for i in ints)
    # Persisted 0600 next to the other bot data.
    ids_path = tmp_path / "data" / IDS_FILENAME
    assert ids_path.exists()
    assert MatrixIdMap(ids_path).user_id(OWNER) == ints[0]


# --- identity mapping --------------------------------------------------------


@pytest.mark.anyio
async def test_direct_room_reports_sender_int_as_chat_id(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, _manager = _bot(tmp_path)
    result = await bot.run_turn(_job("hello"), sink=FakeSink(), session_id=None, room_kind="direct")
    call = chat.calls[0]
    assert call["user_message"] == "hello"
    assert call["user_id"] == call["chat_id"] == bot.ids.user_id(OWNER)
    assert not is_group_conversation(call["user_id"], call["chat_id"])
    assert result.text == "answer"
    assert result.session_id == "s-new"
    assert result.streamed is False
    assert result.status == "complete"
    # The DM room is remembered (persisted) for outbound routing.
    assert bot.room_for_chat(call["chat_id"]) == DM_ROOM
    rooms_path = tmp_path / "data" / DIRECT_ROOMS_FILENAME
    assert json.loads(rooms_path.read_text())["rooms"] == {OWNER: DM_ROOM}
    fresh, _c, _m = _bot(tmp_path)
    assert fresh.room_for_chat(call["chat_id"]) == DM_ROOM


@pytest.mark.anyio
async def test_family_room_reports_room_int_shared_by_senders(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, _manager = _bot(tmp_path, execution_profile="strict-project")  # owner-operator refuses the kid (#1955)
    await bot.run_turn(_job("a", sender=OWNER, room=FAMILY_ROOM), sink=FakeSink(), session_id=None, room_kind="family")
    await bot.run_turn(_job("b", sender=KID, room=FAMILY_ROOM), sink=FakeSink(), session_id=None, room_kind="family")
    first, second = chat.calls
    assert first["chat_id"] == second["chat_id"] == bot.ids.room_id(FAMILY_ROOM)
    assert first["user_id"] != second["user_id"]
    assert is_group_conversation(first["user_id"], first["chat_id"])
    assert bot.room_for_chat(first["chat_id"]) == FAMILY_ROOM
    assert bot.room_for_chat(123) is None


# --- session resolution ------------------------------------------------------


@pytest.mark.anyio
async def test_session_comes_from_session_manager_not_transport_hint(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, manager = _bot(tmp_path)
    user = bot.ids.user_id(OWNER)
    manager.rows[user] = {"provider": "codex", "session_id": "s-9", "model": "gpt-5", "effort": "high"}
    result = await bot.run_turn(_job("hi"), sink=FakeSink(), session_id="stale-transport-id", room_kind="direct")
    call = chat.calls[0]
    assert call["session_id"] == "s-9"
    assert call["new_session"] is False
    assert call["model"] == "gpt-5"
    assert call["effort"] == "high"
    assert call["usage_mode"] == "interactive"
    assert call["approval_policy"] == "untrusted"
    assert call["sandbox_policy"] is None
    # The handler's answer session is persisted and echoed back to the transport.
    assert manager.rows[user]["session_id"] == "s-new"
    assert result.session_id == "s-new"
    assert manager.last_user_message_at and manager.last_user_message_at[0][0] == user


@pytest.mark.anyio
async def test_new_session_flag_is_consumed_once(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, manager = _bot(tmp_path)
    user = bot.ids.user_id(OWNER)
    manager.rows[user] = {"provider": "codex", "new_session": True}
    await bot.run_turn(_job("one"), sink=FakeSink(), session_id=None, room_kind="direct")
    await bot.run_turn(_job("two"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert [c["new_session"] for c in chat.calls] == [True, False]
    assert manager.rows[user]["new_session"] is False


@pytest.mark.anyio
async def test_auto_new_session_resets_the_row(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, manager = _bot(tmp_path)
    user = bot.ids.user_id(OWNER)
    manager.rows[user] = {"provider": "codex", "session_id": "old"}
    manager.auto_new = True
    await bot.run_turn(_job("x"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert chat.calls[0]["new_session"] is True
    assert chat.calls[0]["session_id"] is None


@pytest.mark.parametrize(
    ("hours", "seconds"),
    [(24.0, 86_400.0), (0.5, 1800.0), (2, 7200.0), (None, None), (0, None), (True, None), ("24", None),
     (float("inf"), None), (float("nan"), None)],
)
def test_session_reset_seconds_follows_auto_new_session(tmp_path: Path, hours: Any, seconds: Any) -> None:
    # #1808 B: the transport keeps the family conversation hold within this reset.
    bot, _chat, _manager = _bot(tmp_path, auto_new_session_after_hours=hours)
    assert bot.session_reset_seconds() == seconds
    assert MatrixTurnRunner(bot).session_reset_seconds() == seconds


# --- session-start banner (parity with the Telegram bridge) ------------------


@pytest.mark.anyio
async def test_fresh_stream_posts_session_start_notice_before_the_turn(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CCC_MODEL_LABEL", raising=False)
    bot, chat, manager = _bot(tmp_path)
    user = bot.ids.user_id(OWNER)
    manager.rows[user] = {"provider": "codex", "model": "gpt-5"}
    sink = FakeSink()
    seen: dict[str, Any] = {}

    async def drive(kwargs: dict[str, Any]) -> None:
        seen["interims_at_dispatch"] = list(sink.interims)

    chat.on_process = drive
    await bot.run_turn(_job("hello"), sink=sink, session_id=None, room_kind="direct")
    assert len(sink.interims) == 1
    notice = sink.interims[0]
    assert notice.startswith(
        "◐ CCC session started (no active session). Conversation history is on a fresh Codex stream."
    )
    assert "Use /resume to browse and restore a previous session." in notice
    assert "◆ Model: gpt-5" in notice
    assert "◆ Provider: Codex" in notice
    assert "◆ Context: new stream" in notice
    assert "Previous session" not in notice
    # The banner is posted before the turn runs, as on Telegram.
    assert seen["interims_at_dispatch"] == [notice]


@pytest.mark.anyio
async def test_auto_reset_notice_names_the_previous_session(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, manager = _bot(tmp_path)
    user = bot.ids.user_id(OWNER)
    manager.rows[user] = {"provider": "codex", "session_id": "5d346a06-aaaa-bbbb"}
    manager.auto_new = True
    sink = FakeSink()
    await bot.run_turn(_job("x"), sink=sink, session_id=None, room_kind="direct")
    assert len(sink.interims) == 1
    assert "◐ CCC session started (automatic reset)." in sink.interims[0]
    assert "◆ Previous session: 5d346a06… (not resumed)" in sink.interims[0]
    assert chat.calls[0]["session_id"] is None and chat.calls[0]["new_session"] is True


@pytest.mark.anyio
async def test_new_requested_notice(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, _chat, manager = _bot(tmp_path)
    user = bot.ids.user_id(OWNER)
    manager.rows[user] = {"provider": "codex", "new_session": True}
    sink = FakeSink()
    await bot.run_turn(_job("one"), sink=sink, session_id=None, room_kind="direct")
    assert len(sink.interims) == 1
    assert "◐ CCC session started (/new requested)." in sink.interims[0]


@pytest.mark.anyio
async def test_resumed_session_posts_no_session_start_notice(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, manager = _bot(tmp_path)
    user = bot.ids.user_id(OWNER)
    manager.rows[user] = {"provider": "codex", "session_id": "s-9"}
    sink = FakeSink()
    await bot.run_turn(_job("hi"), sink=sink, session_id=None, room_kind="direct")
    assert chat.calls[0]["session_id"] == "s-9"
    assert sink.interims == []
    # The follow-up turn on the persisted session stays silent too.
    await bot.run_turn(_job("again"), sink=sink, session_id=None, room_kind="direct")
    assert sink.interims == []


@pytest.mark.anyio
async def test_session_start_notice_uses_the_formatted_room_path(
    tmp_path: Path, matrix_config: dict[str, Any]
) -> None:
    bot, chat, _manager = _bot(tmp_path)
    holder = await _attach(bot, FormattedTransport)
    chat.response = ChatResponse(content="ok", session_id="s-1")
    sink = FakeSink()

    async def body(transport: FakeTransport) -> None:
        await bot.run_turn(_job("go"), sink=sink, session_id=None, room_kind="direct")

    holder["body"] = body
    await bot.serve()
    transport = holder["transport"]
    room, plain, formatted = transport.formatted[0]
    assert room == DM_ROOM
    assert plain.startswith("◐ CCC session started (no active session).")
    assert "◆ Context: new stream" in plain
    assert formatted is None  # plain banner: no markdown, so no HTML formatted_body
    assert transport.formatted[-1] == (DM_ROOM, "ok", None)
    assert sink.interims == []  # delivered through the transport, not the plain sink


@pytest.mark.anyio
async def test_session_start_notice_delivery_failure_does_not_block_the_turn(
    tmp_path: Path, matrix_config: dict[str, Any]
) -> None:
    bot, chat, _manager = _bot(tmp_path)

    class BrokenSink(FakeSink):
        async def interim(self, text: str) -> None:
            raise RuntimeError("room gone")

    result = await bot.run_turn(_job("go"), sink=BrokenSink(), session_id=None, room_kind="direct")
    assert chat.calls and chat.calls[0]["user_message"] == "go"
    assert result.text == "answer"


@pytest.mark.anyio
async def test_failed_turn_does_not_persist_session(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, manager = _bot(tmp_path)
    chat.response = ChatResponse(content="boom", success=False, error="x", session_id="s-err")
    result = await bot.run_turn(_job("x"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.status == "error"
    assert "session_id" not in manager.rows[bot.ids.user_id(OWNER)]


@pytest.mark.anyio
async def test_failed_turn_carries_the_error_apart_from_partial_text(
    tmp_path: Path, matrix_config: dict[str, Any]
) -> None:
    """#2813: the cause travels in ``error_detail``; ``text`` may hold a partial answer."""

    bot, _chat, _manager = _bot(tmp_path)
    response = ChatResponse(
        content="partial answer\n\n⚠️ stalled",
        success=False,
        error="You've reached your Fable limit. Switch to another model, or manage usage",
        session_id="s-err",
    )
    result = await bot._finish(response, DM_ROOM)
    assert result.status == "error"
    assert result.text == "partial answer\n\n⚠️ stalled"
    assert result.error_detail == (
        "You've reached your Fable limit. Switch to another model, or manage usage"
    )


@pytest.mark.anyio
async def test_completed_or_causeless_turn_has_no_error_detail(
    tmp_path: Path, matrix_config: dict[str, Any]
) -> None:
    bot, _chat, _manager = _bot(tmp_path)
    done = await bot._finish(ChatResponse(content="ok", error="stale", session_id="s"), DM_ROOM)
    assert done.status == "complete" and done.error_detail is None
    causeless = await bot._finish(ChatResponse(content="expired", success=False), DM_ROOM)
    assert causeless.status == "error" and causeless.error_detail is None


# --- commands ----------------------------------------------------------------


@pytest.mark.anyio
async def test_cmd_new(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, manager = _bot(tmp_path)
    user = bot.ids.user_id(OWNER)
    manager.rows[user] = {"provider": "codex", "session_id": "s-9", "effort": "high"}
    result = await bot.run_turn(_job("/new"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.text.startswith("🆕 Switched to new session mode")
    assert "Codex" in result.text
    assert chat.calls == []
    row = manager.rows[user]
    assert row["session_id"] is None and row["new_session"] is True
    assert row["effort"] == "high"  # same provider: effort kept, as on Telegram
    assert chat.stop_calls == [(user, user)]  # running turn interrupted through the handler
    assert chat.invalidated == [(user, user)]


@pytest.mark.anyio
async def test_cmd_new_claude_syncs_settings_model(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)  # unit env would win over settings
    bot, _chat, manager = _bot(tmp_path, agent_provider="claude")
    settings_path = tmp_path / "claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(json.dumps({"model": "opus"}))
    result = await bot.run_turn(_job("/new"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert "Claude Code" in result.text
    assert manager.rows[bot.ids.user_id(OWNER)]["model"] == "opus"


@pytest.mark.anyio
async def test_cmd_new_and_model_follow_env_routed_claude_model(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The unit env (main-session drop-in) says Fable while settings.json still
    # says Opus: the CLI runs Fable, so /new must persist Fable and /model must
    # mark Fable current — not the stale settings value.
    bot, _chat, manager = _bot(tmp_path, agent_provider="claude")
    settings_path = tmp_path / "claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(json.dumps({"model": "opus"}))
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-fable-5-1")
    listing = await bot.run_turn(_job("/model"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert "• claude-fable-5-1 — claude-fable-5-1 (current)" in listing.text
    assert "(current)" not in listing.text.split("claude-fable-5-1 (current)")[0]
    await bot.run_turn(_job("/new"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert manager.rows[bot.ids.user_id(OWNER)]["model"] == "claude-fable-5-1"
    # A blank env value is "unset": settings.json is the default again.
    monkeypatch.setenv("ANTHROPIC_MODEL", "  ")
    await bot.run_turn(_job("/new"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert manager.rows[bot.ids.user_id(OWNER)]["model"] == "opus"


@pytest.mark.anyio
async def test_cmd_model_list_and_select(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, manager = _bot(tmp_path)
    user = bot.ids.user_id(OWNER)
    listing = await bot.run_turn(_job("/model"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert "gpt-5 — GPT-5 (default)" in listing.text
    assert "gpt-5-mini — GPT-5 mini" in listing.text
    selected = await bot.run_turn(_job("/model gpt-5-mini"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert selected.text == "✅ Switched to gpt-5-mini"
    assert manager.rows[user]["model"] == "gpt-5-mini"
    listing = await bot.run_turn(_job("/model"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert "gpt-5-mini — GPT-5 mini (current)" in listing.text
    # Switching to a model that lacks the current effort resets it with a note.
    manager.rows[user]["effort"] = "high"
    selected = await bot.run_turn(_job("/model gpt-5-mini"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert selected.text.startswith("✅ Switched to gpt-5-mini\nℹ️ Reasoning effort high is unsupported")
    assert "effort" not in manager.rows[user]
    chat.models_error = RuntimeError("down")
    listing = await bot.run_turn(_job("/model"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert listing.text.startswith("⚠️ Codex model list is unavailable")
    assert chat.calls == []


@pytest.mark.anyio
async def test_cmd_model_claude_table_and_provider_guards(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)  # unit env would mark itself current
    bot, _chat, manager = _bot(tmp_path, agent_provider="claude")
    listing = await bot.run_turn(_job("/model"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert "• sonnet — Claude Sonnet (current)" in listing.text
    assert "• opus — Claude Opus" in listing.text
    selected = await bot.run_turn(_job("/model opus"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert selected.text == "✅ Switched to Claude Opus"
    assert manager.rows[bot.ids.user_id(OWNER)]["model"] == "opus"
    bot, _chat, _manager = _bot(tmp_path, agent_provider="danso")
    result = await bot.run_turn(_job("/model other"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.text.startswith("❌ Danso uses the model configured by the operator")
    bot, _chat, _manager = _bot(tmp_path, agent_provider="piri")
    result = await bot.run_turn(_job("/model bad!id"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.text.startswith("❌ Invalid Piri model id")


@pytest.mark.anyio
async def test_cmd_effort(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, manager = _bot(tmp_path)
    user = bot.ids.user_id(OWNER)
    listing = await bot.run_turn(_job("/effort"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert listing.text.startswith("🧠 Reasoning effort for GPT-5")
    assert "• medium (model default)" in listing.text
    assert "• default — use the model default" in listing.text
    result = await bot.run_turn(_job("/effort high"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.text == "✅ Reasoning effort set to high for GPT-5"
    assert manager.rows[user]["effort"] == "high"
    result = await bot.run_turn(_job("/effort bogus"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.text.startswith("❌ Unsupported effort for GPT-5: bogus")
    result = await bot.run_turn(_job("/effort default"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.text.startswith("✅ Reasoning effort reset to model default (medium)")
    assert "effort" not in manager.rows[user]
    chat.models_error = RuntimeError("down")
    result = await bot.run_turn(_job("/effort"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.text == "⚠️ Codex effort options are unavailable."
    bot, _chat, _manager = _bot(tmp_path, agent_provider="claude")
    result = await bot.run_turn(_job("/effort high"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.text == "⚠️ /effort is available for Codex, Piri, or Danso."


@pytest.mark.anyio
async def test_cmd_usage(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, manager = _bot(tmp_path)
    user = bot.ids.user_id(OWNER)
    manager.rows[user] = {"provider": "codex", "session_id": "s-9"}
    result = await bot.run_turn(_job("/usage"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert chat.usage_calls == [(user, user, "s-9")]
    assert result.text.startswith("📊 Usage")
    assert result.text.endswith("cost report 7d")
    assert chat.calls == []


@pytest.mark.anyio
async def test_cmd_skills_runs_a_fresh_turn(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, manager = _bot(tmp_path)
    sink = FakeSink()
    result = await bot.run_turn(_job("/skills"), sink=sink, session_id=None, room_kind="direct")
    call = chat.calls[0]
    assert call["new_session"] is True
    assert "List all installed skills" in call["user_message"]
    assert "HTML" in call["user_message"] and "Telegram" not in call["user_message"]
    assert call["typing_callback"] == sink.typing
    assert result.text == "answer"
    assert manager.rows[bot.ids.user_id(OWNER)]["session_id"] == "s-new"


@pytest.mark.anyio
async def test_cmd_stop_and_cancel_use_the_handler_stop_path(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, _manager = _bot(tmp_path)
    user = bot.ids.user_id(OWNER)
    result = await bot.run_turn(_job("/stop"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.text == "⏸️ Paused"
    assert chat.stop_calls == [(user, user)]
    assert chat.invalidated == [(user, user)]
    assert chat.streaming_cancelled == [(user, user)]
    chat.stop_result = False
    result = await bot.run_turn(_job("/STOP"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.text == "ℹ️ Nothing running"
    assert chat.calls == []
    # cancel(job) without a transport falls back to the remembered DM room kind.
    chat.stop_result = True
    assert await bot.cancel(_job("ignored")) is True
    assert chat.stop_calls[-1] == (user, user)
    family = bot.ids.room_id(FAMILY_ROOM)
    assert await bot.cancel(_job("ignored", room=FAMILY_ROOM, sender=KID)) is True
    assert chat.stop_calls[-1] == (bot.ids.user_id(KID), family)


@pytest.mark.anyio
async def test_unknown_slash_command_is_forwarded_as_text(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, _manager = _bot(tmp_path)
    await bot.run_turn(_job("/commit now"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert chat.calls[0]["user_message"] == "/commit now"


# --- callback adapters -------------------------------------------------------


def _event() -> ApprovalRequestEvent:
    return ApprovalRequestEvent(request_id="r1", action="bash", arguments={"cmd": "ls"}, description="Run ls")


@pytest.mark.anyio
async def test_typing_status_and_interim_adapters(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, manager = _bot(tmp_path)
    _resume_existing_session(bot, manager)  # no session-start banner: exact interim list below
    sink = FakeSink()
    seen: dict[str, Any] = {}

    async def drive(kwargs: dict[str, Any]) -> None:
        await kwargs["typing_callback"]()
        seen["h1"] = await kwargs["status_callback"]("⏳ Working", None)
        # Same text again and a different text inside the throttle window are
        # both swallowed: heartbeats must not become a room message every 4 s.
        seen["h1b"] = await kwargs["status_callback"]("⏳ Working", seen["h1"])
        seen["h2"] = await kwargs["status_callback"]("⏳ Still working", seen["h1"])
        seen["deleted"] = await kwargs["status_callback"](None, seen["h2"])
        await kwargs["interim_message_callback"]("first part")

    chat.on_process = drive
    await bot.run_turn(_job("go"), sink=sink, session_id=None, room_kind="direct")
    assert sink.typing_calls == 1
    assert isinstance(seen["h1"], int) and seen["h1"] == seen["h2"] == seen["h1b"]
    assert seen["deleted"] is None
    assert sink.statuses == ["⏳ Working", None]  # same-window texts swallowed; None redacts
    assert sink.interims == ["first part"]


@pytest.mark.anyio
async def test_status_callback_forwards_new_text_after_interval(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # #3138 PR 2: the bot core looks the interval up in core.frontend.room_bot.
    from telegram_bot.core.frontend import room_bot

    bot, chat, _manager = _bot(tmp_path)
    sink = FakeSink()
    monkeypatch.setattr(room_bot, "STATUS_MIN_INTERVAL_S", 0.0)

    async def drive(kwargs: dict[str, Any]) -> None:
        await kwargs["status_callback"]("⏳ Working", None)
        await kwargs["status_callback"]("⏳ Working", None)  # identical text: still deduped
        await kwargs["status_callback"]("🔧 Running tests", None)

    chat.on_process = drive
    await bot.run_turn(_job("go"), sink=sink, session_id=None, room_kind="direct")
    assert sink.statuses == ["⏳ Working", "🔧 Running tests"]


def test_status_min_interval_matches_telegram_heartbeat() -> None:
    from telegram_bot.core.matrix import bot as bot_module

    assert bot_module.STATUS_MIN_INTERVAL_S == 5.0


@pytest.mark.anyio
async def test_status_callback_is_fail_open(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, _manager = _bot(tmp_path)

    class BrokenSink(FakeSink):
        async def status(self, text: str | None) -> None:
            raise RuntimeError("room gone")

    seen: dict[str, Any] = {}

    async def drive(kwargs: dict[str, Any]) -> None:
        seen["handle"] = await kwargs["status_callback"]("⏳", None)

    chat.on_process = drive
    await bot.run_turn(_job("go"), sink=BrokenSink(), session_id=None, room_kind="direct")
    assert isinstance(seen["handle"], int)


@pytest.mark.parametrize(
    ("approve", "active", "sender", "expected", "prompted"),
    [
        (True, True, OWNER, ApprovalDecision.ALLOW, True),
        (False, True, OWNER, ApprovalDecision.DENY, True),
        (RuntimeError("ui"), True, OWNER, ApprovalDecision.DENY, True),
        (True, False, OWNER, ApprovalDecision.DENY, False),  # stale generation: fail closed
        (True, True, KID, ApprovalDecision.DENY, False),  # only the owner approves
    ],
)
@pytest.mark.anyio
async def test_approval_adapter(
    tmp_path: Path,
    matrix_config: dict[str, Any],
    approve: Any,
    active: bool,
    sender: str,
    expected: ApprovalDecision,
    prompted: bool,
) -> None:
    # strict-project: the kid's turn reaches the callback (owner-operator
    # refuses it before any agent run, #1955).
    bot, chat, _manager = _bot(tmp_path, execution_profile="strict-project")
    chat.approval_active = active
    sink = FakeSink(approve=approve)
    seen: dict[str, Any] = {}

    async def drive(kwargs: dict[str, Any]) -> None:
        seen["decision"] = await kwargs["approval_callback"](kwargs["chat_id"], kwargs["user_id"], _event(), 3)

    chat.on_process = drive
    await bot.run_turn(_job("go", sender=sender, room=FAMILY_ROOM), sink=sink, session_id=None, room_kind="family")
    assert seen["decision"] is expected
    assert bool(sink.approvals) is prompted
    if prompted:
        # #1959: the redacted provider-neutral snapshot, never the raw arguments.
        expected_text = build_approval_snapshot(_event(), reply_hint=None).prompt_text
        assert sink.approvals == [(expected_text, None)]


@pytest.mark.parametrize(
    ("bash_policy", "expected"),
    [("auto-approve", ApprovalDecision.ALLOW), ("disabled", ApprovalDecision.DENY)],
)
@pytest.mark.anyio
async def test_approval_adapter_honours_bash_policy_without_prompting(
    tmp_path: Path, matrix_config: dict[str, Any], bash_policy: str, expected: ApprovalDecision
) -> None:
    bot, chat, _manager = _bot(tmp_path, bash_policy=bash_policy)
    sink = FakeSink()
    seen: dict[str, Any] = {}

    async def drive(kwargs: dict[str, Any]) -> None:
        seen["decision"] = await kwargs["approval_callback"](kwargs["chat_id"], kwargs["user_id"], _event(), 1)

    chat.on_process = drive
    await bot.run_turn(_job("go"), sink=sink, session_id=None, room_kind="direct")
    assert seen["decision"] is expected
    assert sink.approvals == []


# --- #1955: non-owner turns fail closed ----------------------------------------


@pytest.mark.parametrize("profile", ["owner-operator", "strict-project"])
@pytest.mark.parametrize(
    ("sender", "expected"),
    [(OWNER, ApprovalDecision.ALLOW), (KID, ApprovalDecision.DENY)],
)
@pytest.mark.anyio
async def test_auto_approve_checks_the_sender_first(
    tmp_path: Path, matrix_config: dict[str, Any], profile: str, sender: str, expected: ApprovalDecision
) -> None:
    # A family member never inherits the owner's automatic ALLOW (#1955).
    bot, _chat, _manager = _bot(tmp_path, bash_policy="auto-approve", execution_profile=profile)
    sink = FakeSink()
    callback = bot._make_approval_callback(sink)
    user_id = bot.ids.user_id(sender)
    decision = await callback(bot.ids.room_id(FAMILY_ROOM), user_id, _event(), 1)
    assert decision is expected
    assert sink.approvals == []


@pytest.mark.anyio
async def test_non_owner_codex_turn_is_reduced_off_owner_operator(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    # strict-project only: owner-operator refuses the turn outright. The
    # reduction keeps a family turn off never + dangerFullAccess; it is not a
    # read boundary (#1960).
    bot, chat, _manager = _bot(tmp_path, bash_policy="auto-approve", execution_profile="strict-project")
    await bot.run_turn(_job("hi", sender=OWNER, room=FAMILY_ROOM), sink=FakeSink(), session_id=None, room_kind="family")
    await bot.run_turn(_job("hi", sender=KID, room=FAMILY_ROOM), sink=FakeSink(), session_id=None, room_kind="family")
    await bot.run_turn(_job("/skills", sender=KID, room=FAMILY_ROOM), sink=FakeSink(), session_id=None, room_kind="family")
    owner, kid, kid_skills = chat.calls
    assert (owner["approval_policy"], owner["approvals_reviewer"], owner["sandbox_policy"]) == (
        "never", None, {"type": "dangerFullAccess"}
    )
    narrowed = ("untrusted", None, {"type": "workspaceWrite", "networkAccess": False})
    for call in (kid, kid_skills):
        assert call["user_id"] == bot.ids.user_id(KID)
        assert (call["approval_policy"], call["approvals_reviewer"], call["sandbox_policy"]) == narrowed
    # auto-review: the owner keeps the reviewer, the kid does not.
    bot, chat, _manager = _bot(tmp_path, bash_policy="auto-review", execution_profile="strict-project")
    await bot.run_turn(_job("hi", sender=OWNER, room=FAMILY_ROOM), sink=FakeSink(), session_id=None, room_kind="family")
    await bot.run_turn(_job("hi", sender=KID, room=FAMILY_ROOM), sink=FakeSink(), session_id=None, room_kind="family")
    assert chat.calls[0]["approvals_reviewer"] == "auto_review"
    assert (chat.calls[1]["approval_policy"], chat.calls[1]["approvals_reviewer"]) == ("untrusted", None)
    # Owner-only callers without a user id keep the configured policy.
    assert bot._codex_approval_policy() == "on-request"


@pytest.mark.parametrize("provider", ["codex", "claude", "danso", "piri", "crush"])
@pytest.mark.anyio
async def test_every_non_owner_turn_is_refused_on_owner_operator(
    tmp_path: Path, matrix_config: dict[str, Any], provider: str
) -> None:
    from telegram_bot.core.matrix.bot import NON_OWNER_TURN_REFUSED

    bot, chat, _manager = _bot(tmp_path, agent_provider=provider, bash_policy="auto-approve")
    for body in ("hi", "/skills", "/new", "/stop", "/resume"):
        result = await bot.run_turn(
            _job(body, sender=KID, room=FAMILY_ROOM), sink=FakeSink(), session_id=None, room_kind="family"
        )
        assert result.text == NON_OWNER_TURN_REFUSED, body
    assert chat.calls == [] and chat.stop_calls == []  # no agent run, no cancel
    await bot.run_turn(_job("hi", sender=OWNER, room=FAMILY_ROOM), sink=FakeSink(), session_id=None, room_kind="family")
    assert [call["user_id"] for call in chat.calls] == [bot.ids.user_id(OWNER)]


@pytest.mark.anyio
async def test_refused_non_owner_attachment_is_never_staged(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from telegram_bot.core.matrix import media as matrix_media
    from telegram_bot.core.matrix.bot import NON_OWNER_TURN_REFUSED

    staged: list[Any] = []

    async def stage(*args: Any, **kwargs: Any) -> Any:
        staged.append(args)
        raise AssertionError("a refused attachment must not be downloaded")

    monkeypatch.setattr(matrix_media, "stage", stage)
    bot, chat, _manager = _bot(tmp_path)
    job = _job("(attachment)", sender=KID, room=FAMILY_ROOM)
    job["attachment"] = {"kind": "image", "name": "p.jpg", "mimetype": "image/jpeg"}
    result = await bot.run_turn(job, sink=FakeSink(), session_id=None, room_kind="family")
    assert result.text == NON_OWNER_TURN_REFUSED
    assert staged == [] and chat.calls == []


@pytest.mark.anyio
async def test_non_owner_gate_is_scoped_to_owner_operator(
    tmp_path: Path, matrix_config: dict[str, Any]
) -> None:
    bot, chat, _manager = _bot(tmp_path, agent_provider="claude", execution_profile="strict-project")
    await bot.run_turn(_job("hi", sender=KID, room=FAMILY_ROOM), sink=FakeSink(), session_id=None, room_kind="family")
    assert [call["user_id"] for call in chat.calls] == [bot.ids.user_id(KID)]


# --- outbound routing: notification_bot + async completion sender -------------


@pytest.mark.anyio
async def test_notification_bot_reverse_maps_chat_id_to_room(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, _manager = _bot(tmp_path, execution_profile="strict-project")  # owner-operator refuses the kid (#1955)
    holder = await _attach(bot)

    async def body(transport: FakeTransport) -> None:
        # DM: chat_id is the *user* int, so the remembered DM room is used.
        await bot.run_turn(_job("hi"), sink=FakeSink(), session_id=None, room_kind="direct")
        route = chat.calls[-1]["notification_bot"]
        await route.send_message(chat_id=chat.calls[-1]["chat_id"], text="dm notice")
        await bot.run_turn(_job("hi", room=FAMILY_ROOM, sender=KID), sink=FakeSink(), session_id=None, room_kind="family")
        route = chat.calls[-1]["notification_bot"]
        await route.send_message(chat_id=chat.calls[-1]["chat_id"], text="family notice")
        with pytest.raises(RuntimeError, match="no Matrix route"):
            await route.send_message(chat_id=42, text="nowhere")

    holder["body"] = body
    await bot.serve()
    assert holder["transport"].notices == [(DM_ROOM, "dm notice"), (FAMILY_ROOM, "family notice")]


@pytest.mark.anyio
async def test_async_completion_sender(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, _manager = _bot(tmp_path)
    holder = await _attach(bot)
    results: list[bool] = []

    async def body(transport: FakeTransport) -> None:
        assert chat.sender == bot.async_completion_sender  # wired before open/run
        await bot.run_turn(_job("hi"), sink=FakeSink(), session_id=None, room_kind="direct")
        user = bot.ids.user_id(OWNER)
        results.append(await chat.sender(user, user, "done: PR merged"))
        results.append(await chat.sender(user, 999, "unknown chat"))

    holder["body"] = body
    await bot.serve()
    assert results == [True, False]
    assert holder["transport"].notices == [(DM_ROOM, "done: PR merged")]
    # After the transport is closed there is no delivery path.
    user = bot.ids.user_id(OWNER)
    assert await chat.sender(user, user, "late") is False


# --- streaming / formatted delivery ------------------------------------------


@pytest.mark.anyio
async def test_streamed_response_passes_through(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, _manager = _bot(tmp_path)
    chat.response = ChatResponse(content="", session_id="s-2", streamed=True)
    result = await bot.run_turn(_job("go"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.streamed is True
    assert result.text == ""
    assert result.session_id == "s-2"


@pytest.mark.anyio
async def test_plain_transport_gets_plain_text(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, manager = _bot(tmp_path)
    _resume_existing_session(bot, manager)
    holder = await _attach(bot)
    chat.response = ChatResponse(content="**bold**", session_id="s-1")
    sink = FakeSink()

    async def drive(kwargs: dict[str, Any]) -> None:
        await kwargs["interim_message_callback"]("*part*")

    chat.on_process = drive
    seen: dict[str, Any] = {}

    async def body(transport: FakeTransport) -> None:
        seen["result"] = await bot.run_turn(_job("go"), sink=sink, session_id=None, room_kind="direct")

    holder["body"] = body
    await bot.serve()
    assert seen["result"].text == "**bold**"
    assert seen["result"].streamed is False
    assert sink.interims == ["*part*"]


@pytest.mark.anyio
async def test_formatted_transport_gets_rendered_html(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, manager = _bot(tmp_path)
    _resume_existing_session(bot, manager)
    holder = await _attach(bot, FormattedTransport)
    chat.response = ChatResponse(content="**bold** <x>", session_id="s-1")
    sink = FakeSink()

    async def drive(kwargs: dict[str, Any]) -> None:
        await kwargs["interim_message_callback"]("*part*")
        await kwargs["interim_message_callback"]("plain")

    chat.on_process = drive
    seen: dict[str, Any] = {}

    async def body(transport: FakeTransport) -> None:
        seen["result"] = await bot.run_turn(_job("go"), sink=sink, session_id=None, room_kind="direct")

    holder["body"] = body
    await bot.serve()
    transport = holder["transport"]
    assert transport.formatted == [
        (DM_ROOM, "*part*", "<p><em>part</em></p>"),
        (DM_ROOM, "plain", None),
        (DM_ROOM, "**bold** <x>", "<p><strong>bold</strong> &lt;x&gt;</p>"),
    ]
    assert sink.interims == []
    assert seen["result"].text == "**bold** <x>"
    assert seen["result"].streamed is True  # already delivered; transport must not resend


@pytest.mark.anyio
async def test_formatted_send_failure_falls_back_to_plain(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    class Flaky(FormattedTransport):
        async def send_formatted(self, room_id: str, body: str, formatted_body: str | None) -> None:
            raise RuntimeError("encrypt failed")

    bot, chat, manager = _bot(tmp_path)
    _resume_existing_session(bot, manager)
    holder = await _attach(bot, Flaky)
    chat.response = ChatResponse(content="**bold**", session_id="s-1")
    sink = FakeSink()

    async def drive(kwargs: dict[str, Any]) -> None:
        await kwargs["interim_message_callback"]("*part*")

    chat.on_process = drive
    seen: dict[str, Any] = {}

    async def body(transport: FakeTransport) -> None:
        seen["result"] = await bot.run_turn(_job("go"), sink=sink, session_id=None, room_kind="direct")

    holder["body"] = body
    await bot.serve()
    assert sink.interims == ["*part*"]
    assert seen["result"].streamed is False
    assert seen["result"].text == "**bold**"


# --- lifecycle ---------------------------------------------------------------


@pytest.mark.anyio
async def test_run_lifecycle_with_transport_factory(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, _manager = _bot(tmp_path)
    built: list[tuple[Any, Any]] = []

    def factory(config: Any, runner: Any) -> FakeTransport:
        built.append((config, runner))
        return FakeTransport(config, runner)

    bot._transport_factory = factory
    await bot.serve()
    (config, runner), = built
    assert config["owner"] == OWNER
    assert isinstance(runner, MatrixTurnRunner)
    assert callable(runner.run) and callable(runner.cancel)
    assert chat.sender == bot.async_completion_sender
    assert built[0][1] is not None


@pytest.mark.anyio
async def test_run_closes_transport_when_run_fails(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, _chat, _manager = _bot(tmp_path)
    transports: list[FakeTransport] = []

    def factory(config: Any, runner: Any) -> FakeTransport:
        transport = FakeTransport(config, runner, fail_run=True)
        transports.append(transport)
        return transport

    bot._transport_factory = factory
    with pytest.raises(RuntimeError, match="sync loop died"):
        await bot.serve()
    assert transports[0].events == ["open", "run", "close"]


@pytest.mark.anyio
async def test_turn_runner_delegates_to_bot(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, _manager = _bot(tmp_path)
    runner = bot.runner
    result = await runner.run(_job("via runner"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.text == "answer"
    assert chat.calls[0]["user_message"] == "via runner"
    assert await runner.cancel(_job("x")) is True


def test_run_is_the_blocking_entry_main_expects(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    """``__main__.main()`` calls ``bot.run()`` synchronously; it must drive ``serve``."""

    bot, chat, manager = _bot(tmp_path)
    transports: list[FakeTransport] = []
    initialised: list[bool] = []
    manager.initialize = lambda: initialised.append(True)  # type: ignore[attr-defined]

    async def script(transport: FakeTransport) -> None:
        transports.append(transport)

    bot._transport_factory = lambda config, runner: FakeTransport(config, runner, script=script)
    result = bot.run()  # blocks until the fake transport's run() returns
    assert result is None
    assert initialised == [True]
    assert transports and transports[0].events == ["open", "run", "close"]
    assert chat.sender == bot.async_completion_sender


@pytest.mark.anyio
async def test_startup_banner_is_posted_to_direct_rooms_only(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "gpt-6-astra"\nmodel_reasoning_effort = "high"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    bot, _chat, _manager = _bot(tmp_path, matrix_startup_banner=True)
    monkeypatch.setattr(type(bot), "_bridge_revision", staticmethod(lambda: "abc1234"))
    holder = await _attach(bot)

    async def body(transport: FakeTransport) -> None:
        return None

    holder["body"] = body
    await bot.serve()
    notices = holder["transport"].notices
    assert [room for room, _ in notices] == [DM_ROOM], "family rooms never get the banner"
    text = notices[0][1]
    assert text.startswith("🟢 ") and "ccc-node Matrix 프론트엔드 기동" in text
    assert " · codex · gpt-6-astra · high · abc1234" in text
    # Missing codex config just drops the model/effort parts.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "nowhere"))
    assert bot.startup_banner().endswith(" · codex · abc1234")


@pytest.mark.anyio
async def test_initialize_flag_opens_the_store_once_and_does_not_serve(
    tmp_path: Path, matrix_config: dict[str, Any]
) -> None:
    bot, _chat, _manager = _bot(tmp_path, matrix_initialize=True, matrix_startup_banner=True)
    opened: list[bool] = []

    class InitTransport(FakeTransport):
        async def open(self, initialize: bool = False) -> None:
            opened.append(initialize)
            self.events.append("open")

    transports: list[FakeTransport] = []

    def factory(config: Any, runner: Any) -> FakeTransport:
        transport = InitTransport(config, runner, fail_run=True)  # run() must never be reached
        transports.append(transport)
        return transport

    bot._transport_factory = factory
    await bot.serve()
    transport = transports[0]
    assert opened == [True]
    assert transport.events == ["open", "close"], "initialize exits before run() and posts no banner"
    assert transport.notices == []


@pytest.mark.anyio
async def test_startup_banner_key_is_stable_across_restarts(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash-looping unit must not queue one banner per restart: same key within the hour."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "nowhere"))
    bot, _chat, _manager = _bot(tmp_path, matrix_startup_banner=True)
    monkeypatch.setattr(type(bot), "_bridge_revision", staticmethod(lambda: "abc1234"))
    keys: list[str | None] = []
    for _ in range(2):
        holder = await _attach(bot)

        async def body(transport: FakeTransport) -> None:
            return None

        holder["body"] = body
        await bot.serve()
        keys.extend(holder["transport"].notice_keys)
    assert len(keys) == 2 and keys[0] == keys[1] and keys[0].startswith("startup-")


# --- turn-age watchdog wiring (#1825) ----------------------------------------


@pytest.mark.anyio
async def test_turn_age_watchdog_notifies_the_room_through_the_matrix_sender(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale Matrix turn produces an age notice (#1825).

    Telegram gets this from BotLifecycleMixin, which MatrixBot does not inherit,
    so before this wiring a Matrix turn that went quiet emitted no signal at all.
    """

    monkeypatch.setenv("CCC_TURN_AGE_NOTIFY_MIN", "30")
    bot, chat, _manager = _bot(tmp_path)
    holder = await _attach(bot)
    user = bot.ids.user_id(OWNER)
    # One turn, registered 45 monotonic minutes ago. The stamp is frozen here
    # rather than recomputed per call: the watchdog reads its clock *before*
    # the provider, so a live `time.monotonic()` inside the lambda would make
    # the turn look a second younger than intended and round down to 44.
    started = time.monotonic() - 45 * 60.0
    chat._agent_session_registry = SimpleNamespace(
        active_turn_ages=lambda: (((user, user), started),)
    )

    async def body(transport: FakeTransport) -> None:
        # One real turn first: that is what registers the chat_id -> room
        # mapping the notice path resolves against.
        await bot.run_turn(_job("hi"), sink=FakeSink(), session_id=None, room_kind="direct")
        watchdog = bot._build_turn_age_watchdog()
        assert watchdog is not None
        await watchdog._tick()

    holder["body"] = body
    await bot.serve()
    assert len(holder["transport"].notices) == 1
    room, text = holder["transport"].notices[0]
    assert room == DM_ROOM
    assert "45 min" in text


@pytest.mark.anyio
async def test_turn_age_watchdog_is_disabled_by_zero_and_without_a_registry(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, chat, _manager = _bot(tmp_path)
    chat._agent_session_registry = SimpleNamespace(active_turn_ages=tuple)

    monkeypatch.setenv("CCC_TURN_AGE_NOTIFY_MIN", "0")
    assert bot._build_turn_age_watchdog() is None

    monkeypatch.setenv("CCC_TURN_AGE_NOTIFY_MIN", "30")
    assert bot._build_turn_age_watchdog() is not None
    # A handler without the registry seam must degrade, not crash the frontend.
    del chat._agent_session_registry
    assert bot._build_turn_age_watchdog() is None


@pytest.mark.anyio
async def test_serve_actually_launches_the_turn_age_watchdog(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """serve() must run the watchdog, not merely be able to build one (#1825).

    Driving ``_tick()`` by hand proves the builder and the delivery seam but
    still passes if serve() never launches the leg — this test fails when the
    ``group.create_task(watchdog.run(...))`` wiring is removed.
    """

    monkeypatch.setenv("CCC_TURN_AGE_NOTIFY_MIN", "30")
    bot, chat, _manager = _bot(tmp_path)
    holder = await _attach(bot)
    user = bot.ids.user_id(OWNER)
    started = time.monotonic() - 45 * 60.0
    chat._agent_session_registry = SimpleNamespace(
        active_turn_ages=lambda: (((user, user), started),)
    )

    build = bot._build_turn_age_watchdog

    def fast_watchdog() -> Any:
        watchdog = build()
        if watchdog is not None:
            watchdog._tick_seconds = 0.01  # keep the test off the 60s cadence
        return watchdog

    bot._build_turn_age_watchdog = fast_watchdog  # type: ignore[method-assign]

    async def body(transport: FakeTransport) -> None:
        # Registers the chat_id -> room mapping; until it exists the notice
        # cannot be delivered and the watchdog keeps retrying.
        await bot.run_turn(_job("hi"), sink=FakeSink(), session_id=None, room_kind="direct")
        with anyio.fail_after(5):
            while not transport.notices:
                await anyio.sleep(0.01)

    holder["body"] = body
    await bot.serve()
    assert holder["transport"].notices
    assert "Turn has been active" in holder["transport"].notices[0][1]


@pytest.mark.anyio
async def test_serve_stops_the_watchdog_when_the_transport_returns(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """serve() must terminate even though the watchdog loops forever (#1825).

    A TaskGroup only cancels siblings when a leg *raises*, so a transport that
    returns cleanly would hang the group on the watchdog without the stop event.
    """

    monkeypatch.setenv("CCC_TURN_AGE_NOTIFY_MIN", "30")
    bot, chat, _manager = _bot(tmp_path)
    holder = await _attach(bot)
    chat._agent_session_registry = SimpleNamespace(active_turn_ages=tuple)

    async def body(transport: FakeTransport) -> None:
        return  # transport.run() returns normally

    holder["body"] = body
    with anyio.fail_after(5):
        await bot.serve()


# --- media input (#1795) -----------------------------------------------------


def _encrypted(data: bytes) -> tuple[bytes, dict[str, Any]]:
    import base64
    import hashlib
    import os

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    key, iv = os.urandom(32), os.urandom(8) + b"\x00" * 8
    encryptor = Cipher(algorithms.AES(key), modes.CTR(iv)).encryptor()
    ciphertext = encryptor.update(data) + encryptor.finalize()

    def b64(raw: bytes, urlsafe: bool = False) -> str:
        return (base64.urlsafe_b64encode if urlsafe else base64.b64encode)(raw).decode().rstrip("=")

    return ciphertext, {
        "url": "mxc://example.org/Media1",
        "key": {"kty": "oct", "alg": "A256CTR", "ext": True, "k": b64(key, True), "key_ops": ["encrypt", "decrypt"]},
        "iv": b64(iv),
        "hashes": {"sha256": b64(hashlib.sha256(ciphertext).digest())},
        "v": "v2",
    }


class _MediaTransport:
    def __init__(self, ciphertext: bytes) -> None:
        self.ciphertext = ciphertext
        self.downloads = 0

    async def download_media(self, mxc: str, *, max_bytes: int) -> bytes:
        self.downloads += 1
        return self.ciphertext

    def room_kind(self, room: str) -> str:
        return "direct"


def _media_job(content: dict[str, Any], *, event_id: str = "$m1") -> dict[str, Any]:
    from telegram_bot.core.matrix.attachments import (
        ATTACHMENT_PLACEHOLDER,
        encode_attachment,
        media_attachment,
        media_caption,
    )

    attachment = media_attachment(content)
    assert attachment is not None
    job = _job(media_caption(content) or ATTACHMENT_PLACEHOLDER, event_id=event_id)
    job["attachment"] = encode_attachment(attachment)
    return job


@pytest.mark.anyio
async def test_matrix_photo_runs_with_the_telegram_image_prompt_and_is_deleted(
    tmp_path: Path, matrix_config: dict[str, Any]
) -> None:
    bot, chat, manager = _bot(tmp_path, max_document_size_mb=10, image_context_guard=False)
    _resume_existing_session(bot, manager)
    ciphertext, file = _encrypted(b"\x89PNG fake image")
    bot._transport = _MediaTransport(ciphertext)
    seen: dict[str, Any] = {}

    async def on_process(kwargs: dict[str, Any]) -> None:
        path = Path(kwargs["user_message"].split("Local image path: ", 1)[1].split("\n", 1)[0])
        seen["bytes"], seen["mode"] = path.read_bytes(), path.stat().st_mode & 0o777

    chat.on_process = on_process
    content = {"msgtype": "m.image", "body": "IMG.png", "info": {"mimetype": "image/png"}, "file": file}
    result = await bot.run_turn(_media_job(content), sink=FakeSink(), session_id=None, room_kind="direct")
    prompt = chat.calls[0]["user_message"]
    assert prompt.startswith("The user sent an inbound Matrix image.")
    assert "Telegram" not in prompt and ".png" in prompt
    assert "Please describe what is in the image" in prompt  # caption-less default instruction
    assert seen == {"bytes": b"\x89PNG fake image", "mode": 0o600}
    assert result.text == "answer"
    assert list((tmp_path / "data" / "matrix-media").iterdir()) == []  # no residue after the turn


@pytest.mark.anyio
async def test_matrix_file_caption_is_an_instruction_not_a_command(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, manager = _bot(tmp_path, max_document_size_mb=10, image_context_guard=False)
    _resume_existing_session(bot, manager)
    ciphertext, file = _encrypted(b"%PDF-1.7 fake")
    bot._transport = _MediaTransport(ciphertext)
    content = {"msgtype": "m.file", "body": "/new", "filename": "report.pdf",
               "info": {"mimetype": "application/pdf"}, "file": file}
    await bot.run_turn(_media_job(content), sink=FakeSink(), session_id=None, room_kind="direct")
    prompt = chat.calls[0]["user_message"]
    assert prompt.startswith("The user sent an inbound Matrix document.")
    assert '"report.pdf"' in prompt and "MIME type: application/pdf" in prompt
    assert "Caption / user instruction: /new" in prompt
    assert f"File size: {len(b'%PDF-1.7 fake')} bytes" in prompt


@pytest.mark.anyio
async def test_matrix_attachment_failures_answer_once_without_running_the_agent(
    tmp_path: Path, matrix_config: dict[str, Any]
) -> None:
    from telegram_bot.core.matrix.bot import ATTACHMENT_FAILED

    bot, chat, _manager = _bot(tmp_path, max_document_size_mb=1, image_context_guard=False)
    ciphertext, file = _encrypted(b"payload")
    bot._transport = _MediaTransport(ciphertext + b"tampered")
    photo = {"msgtype": "m.image", "body": "IMG.jpg", "info": {"mimetype": "image/jpeg"}, "file": file}
    result = await bot.run_turn(_media_job(photo), sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.text == ATTACHMENT_FAILED["integrity"]
    big = {**photo, "info": {"mimetype": "image/jpeg", "size": 1_000_001}}
    result = await bot.run_turn(_media_job(big), sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.text == ATTACHMENT_FAILED["oversize"]
    corrupt = {**_job("(attachment)"), "attachment": "{not json"}
    result = await bot.run_turn(corrupt, sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.text == ATTACHMENT_FAILED["invalid"]
    assert chat.calls == []


@pytest.mark.anyio
async def test_matrix_attachment_is_deleted_when_the_turn_fails(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    bot, chat, manager = _bot(tmp_path, max_document_size_mb=10, image_context_guard=False)
    _resume_existing_session(bot, manager)
    ciphertext, file = _encrypted(b"jpeg")
    bot._transport = _MediaTransport(ciphertext)

    async def boom(kwargs: dict[str, Any]) -> None:
        raise RuntimeError("provider failed")

    chat.on_process = boom
    photo = {"msgtype": "m.image", "body": "IMG.jpg", "info": {"mimetype": "image/jpeg"}, "file": file}
    with pytest.raises(RuntimeError, match="provider failed"):
        await bot.run_turn(_media_job(photo), sink=FakeSink(), session_id=None, room_kind="direct")
    assert list((tmp_path / "data" / "matrix-media").iterdir()) == []


# --- #2003: /restart command + restart receipt ---------------------------------

_RESTART_TEXT = "♻️ Restart scheduled (deadbeef). I will report when the replacement bridge is healthy."
_UNAVAILABLE_TEXT = (
    "⛔ Safe restart is unavailable. It requires systemd opt-in and "
    "a private chat with the sole allowlisted owner."
)


def _patch_schedule(
    monkeypatch: pytest.MonkeyPatch, *, outcome: Any = None, error: str | None = None
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def fake(**kwargs: Any) -> Any:
        calls.append(kwargs)
        if error is not None:
            raise restart_handoff.RestartHandoffError(error)
        return outcome

    monkeypatch.setattr(restart_handoff, "schedule_restart", fake)
    return calls


@pytest.mark.anyio
async def test_restart_schedules_systemd_handoff_for_owner_dm(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, chat, _manager = _bot(
        tmp_path,
        restart_handoff="systemd",
        restart_service_unit="ccc-matrix-bridge-test.service",
        restart_delay_seconds=7,
    )
    calls = _patch_schedule(monkeypatch, outcome=SimpleNamespace(request_id="deadbeef" + "cafe" * 4))
    result = await bot.run_turn(_job("/restart"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.text == _RESTART_TEXT
    assert len(calls) == 1
    assert calls[0]["data_dir"] == tmp_path / "data"
    assert calls[0]["chat_id"] == bot.ids.user_id(OWNER)
    assert calls[0]["unit"] == "ccc-matrix-bridge-test.service"
    assert calls[0]["delay_seconds"] == 7
    assert chat.calls == []  # the restart command never runs the agent


@pytest.mark.anyio
async def test_restart_is_refused_for_non_owner(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from telegram_bot.core.matrix.bot import NON_OWNER_TURN_REFUSED

    bot, chat, _manager = _bot(tmp_path, restart_handoff="systemd")
    calls = _patch_schedule(monkeypatch, outcome=SimpleNamespace(request_id="x"))
    result = await bot.run_turn(
        _job("/restart", sender=KID, room=FAMILY_ROOM), sink=FakeSink(), session_id=None, room_kind="family"
    )
    assert result.text == NON_OWNER_TURN_REFUSED
    assert calls == []
    assert chat.calls == []


@pytest.mark.anyio
async def test_restart_requires_direct_room_and_systemd_optin(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _chat, _manager = _bot(tmp_path, restart_handoff="systemd")
    calls = _patch_schedule(monkeypatch, outcome=SimpleNamespace(request_id="x"))
    family = await bot.run_turn(
        _job("/restart", room=FAMILY_ROOM), sink=FakeSink(), session_id=None, room_kind="family"
    )
    off_bot, _off_chat, _off_manager = _bot(tmp_path)  # default restart_handoff='off'
    dm_without_optin = await off_bot.run_turn(_job("/restart"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert family.text == _UNAVAILABLE_TEXT
    assert dm_without_optin.text == _UNAVAILABLE_TEXT
    assert calls == []


@pytest.mark.anyio
async def test_restart_reports_handoff_error(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _chat, _manager = _bot(tmp_path, restart_handoff="systemd")
    _patch_schedule(monkeypatch, error="restart_already_pending")
    result = await bot.run_turn(_job("/restart"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.text == "❌ Restart was not scheduled (restart_already_pending). The bridge is still running."


def _receipt_record(rid: str, chat_id: int, **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "schema_version": 1,
        "request_id": rid,
        "state": "completed",
        "new_pid": 4242,
        "unit": "ccc-matrix-bridge-test.service",
        "chat_id": chat_id,
        "origin_pid": 111,
        "created_at": 1.0,
        "updated_at": 1.0,
        "user_scope": False,
    }
    record.update(overrides)
    return record


async def _run_receipt_once(bot: MatrixBot, transport: FakeTransport | None) -> None:
    bot._transport = transport
    stop = asyncio.Event()
    task = asyncio.create_task(bot._restart_receipt_loop(stop))
    try:
        for _ in range(200):
            if transport is not None and transport.notices:
                break
            await asyncio.sleep(0.02)
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=5)


@pytest.mark.anyio
async def test_restart_receipt_loop_delivers_then_archives_terminal_receipt(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # MatrixBot.run pins umask 0o077 before any state is written; this test
    # drives run_turn directly, so pin it here instead of inheriting whatever
    # an earlier test on the same xdist worker left behind (the private data
    # directory check refuses a 0o755 directory under the runner's 022).
    previous_umask = os.umask(0o077)
    try:
        await _restart_receipt_loop_body(tmp_path, matrix_config, monkeypatch)
    finally:
        os.umask(previous_umask)


async def _restart_receipt_loop_body(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    rid = "1234567890abcdef" * 2
    bot, chat, _manager = _bot(tmp_path, restart_handoff="systemd")
    _patch_schedule(monkeypatch, outcome=SimpleNamespace(request_id=rid))
    # One direct turn remembers the owner DM in the direct-room map so the
    # receipt's handler chat_id reverse-maps back to the room.
    scheduled = await bot.run_turn(_job("/restart"), sink=FakeSink(), session_id=None, room_kind="direct")
    assert scheduled.text == f"♻️ Restart scheduled ({rid[:8]}). I will report when the replacement bridge is healthy."
    assert chat.calls == []
    restart_handoff._write_at(data_dir, restart_handoff.RECEIPT_NAME, _receipt_record(rid, bot.ids.user_id(OWNER)))

    # Undeliverable (no transport): the receipt must stay pending.
    await _run_receipt_once(bot, None)
    pending = restart_handoff.read_receipt(data_dir)
    assert pending is not None and pending["request_id"] == rid
    assert not (data_dir / restart_handoff.ARCHIVE_NAME).exists()

    # Completed receipt: delivered once with the enqueue key, then archived.
    transport = FakeTransport(None, None)
    await _run_receipt_once(bot, transport)
    assert transport.notices == [
        (DM_ROOM, f"✅ Bridge restart completed ({rid[:8]}). New PID: 4242.")
    ]
    assert transport.notice_keys == [f"restart-receipt-{rid}"]
    assert restart_handoff.read_receipt(data_dir) is None
    assert (data_dir / restart_handoff.ARCHIVE_NAME).is_file()

    # Failed receipt: the ❌ body carries the body-free reason code.
    failed_rid = "fedcba0987654321" * 2
    restart_handoff._write_at(
        data_dir,
        restart_handoff.RECEIPT_NAME,
        _receipt_record(failed_rid, bot.ids.user_id(OWNER), state="failed", reason_code="systemd_run_rejected"),
    )
    transport.notices.clear()
    transport.notice_keys.clear()
    await _run_receipt_once(bot, transport)
    assert transport.notices == [
        (DM_ROOM, f"❌ Bridge restart failed ({failed_rid[:8]}): systemd_run_rejected.")
    ]
    assert transport.notice_keys == [f"restart-receipt-{failed_rid}"]
    assert restart_handoff.read_receipt(data_dir) is None
    assert (data_dir / restart_handoff.ARCHIVE_NAME).is_file()


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ["codex", "claude", "piri", "danso"])
async def test_reply_report_is_available_in_provider_prompt_and_removed(
    tmp_path: Path, matrix_config: dict[str, Any], provider: str,
) -> None:
    bot, chat, manager = _bot(tmp_path, agent_provider=provider, max_document_size_mb=10, image_context_guard=False)
    _resume_existing_session(bot, manager)
    payload = b"# Report\nRecommended: include reply originals."
    ciphertext, file = _encrypted(payload)
    bot._transport = _MediaTransport(ciphertext)
    parent = _media_job({"msgtype": "m.file", "body": "report.md", "info": {"mimetype": "text/markdown"}, "file": file})
    job = {**_job("What should we fix here?"), "reply_attachment": parent["attachment"]}
    seen: list[Path] = []

    async def on_process(kwargs: dict[str, Any]) -> None:
        prompt = kwargs["user_message"]
        paths = list((tmp_path / "data" / "matrix-media").iterdir())
        assert len(paths) == 1 and paths[0].read_bytes() == payload
        assert paths[0].stat().st_mode & 0o777 == 0o600
        assert str(paths[0]) in prompt and '"report.md"' in prompt
        assert "earlier message being replied to" in prompt
        assert "What should we fix here?" in prompt
        seen.extend(paths)

    chat.on_process = on_process
    await bot.run_turn(job, sink=FakeSink(), session_id=None, room_kind="direct")
    assert len(chat.calls) == 1 and seen and not seen[0].exists()


@pytest.mark.anyio
async def test_reply_parent_failure_keeps_current_question_without_guessing(
    tmp_path: Path, matrix_config: dict[str, Any],
) -> None:
    bot, chat, manager = _bot(tmp_path, max_document_size_mb=1, image_context_guard=False)
    _resume_existing_session(bot, manager)
    ciphertext, file = _encrypted(b"report")
    bot._transport = _MediaTransport(ciphertext + b"tampered")
    parent = _media_job({"msgtype": "m.file", "body": "report.md", "file": file})
    await bot.run_turn({**_job("Explain the recommendations"), "reply_attachment": parent["attachment"]},
                       sink=FakeSink(), session_id=None, room_kind="direct")
    assert len(chat.calls) == 1
    assert chat.calls[0]["user_message"] == "[Reply attachment unavailable: do not infer its contents.]\n\nExplain the recommendations"
    assert not list((tmp_path / "data" / "matrix-media").glob("*"))


@pytest.mark.anyio
async def test_reply_and_current_media_are_both_staged_and_cleaned_on_cancellation(
    tmp_path: Path, matrix_config: dict[str, Any],
) -> None:
    bot, chat, manager = _bot(tmp_path, max_document_size_mb=10, image_context_guard=False)
    _resume_existing_session(bot, manager)
    current_cipher, current_file = _encrypted(b"current report")
    parent_cipher, parent_file = _encrypted(b"earlier report")
    current_file["url"], parent_file["url"] = "mxc://example.org/current", "mxc://example.org/parent"

    class TwoFiles(_MediaTransport):
        async def download_media(self, mxc: str, *, max_bytes: int) -> bytes:
            return current_cipher if mxc.endswith("/current") else parent_cipher

    bot._transport = TwoFiles(current_cipher)
    current = _media_job({"msgtype": "m.file", "body": "Compare them", "filename": "current.md", "file": current_file})
    parent = _media_job({"msgtype": "m.file", "body": "earlier.md", "file": parent_file})
    current["reply_attachment"] = parent["attachment"]

    async def cancel(kwargs: dict[str, Any]) -> None:
        prompt = kwargs["user_message"]
        paths = list((tmp_path / "data" / "matrix-media").iterdir())
        assert {p.read_bytes() for p in paths} == {b"current report", b"earlier report"}
        assert all(str(p) in prompt for p in paths)
        assert '"current.md"' in prompt and '"earlier.md"' in prompt and "Compare them" in prompt
        raise asyncio.CancelledError()

    chat.on_process = cancel
    with pytest.raises(asyncio.CancelledError):
        await bot.run_turn(current, sink=FakeSink(), session_id=None, room_kind="direct")
    assert not list((tmp_path / "data" / "matrix-media").iterdir())


@pytest.mark.anyio
@pytest.mark.parametrize("media_parent", [False, True])
async def test_captionless_media_reply_keeps_original_caption_in_provider_prompt(
    tmp_path: Path, matrix_config: dict[str, Any], media_parent: bool,
) -> None:
    bot, chat, manager = _bot(tmp_path, max_document_size_mb=10, image_context_guard=False)
    _resume_existing_session(bot, manager)
    current_cipher, current_file = _encrypted(b"current screenshot")
    parent_cipher, parent_file = _encrypted(b"report payload")
    current_file["url"], parent_file["url"] = "mxc://example.org/current", "mxc://example.org/parent"

    class TwoFiles(_MediaTransport):
        async def download_media(self, mxc: str, *, max_bytes: int) -> bytes:
            return current_cipher if mxc.endswith("/current") else parent_cipher

    bot._transport = TwoFiles(current_cipher)
    current = _media_job({"msgtype": "m.image", "body": "IMG.png", "info": {"mimetype": "image/png"}, "file": current_file})
    caption = "Apply only recommendations 2 and 4"
    parent = _media_job({"msgtype": "m.file", "body": caption, "filename": "report.md", "file": parent_file})
    frontend = object.__new__(MatrixTransport)
    frontend.c = {"account": "@bot:test.invalid"}
    frontend.recent_text = {}
    frontend._fetch_parent = AsyncMock(return_value=ReplyParent(OWNER, caption, parent["attachment"] if media_parent else None))
    req = Request(current["event_id"], DM_ROOM, OWNER, current["body"], "direct", "$parent", current["attachment"])
    enriched = await frontend.with_reply_context(req)
    current.update(body=enriched.body, attachment=enriched.attachment, reply_attachment=enriched.reply_attachment)
    await bot.run_turn(current, sink=FakeSink(), session_id=None, room_kind="direct")
    assert caption in chat.calls[0]["user_message"]
    assert not list((tmp_path / "data" / "matrix-media").iterdir())


@pytest.mark.anyio
async def test_startup_banner_stays_in_the_agent_room_in_fleet_relay_mode(
    tmp_path: Path, matrix_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owner decision 2026-10-09: the banner is per-agent, so it is posted in the agent's own room even when spool records go to the fleet relay."""
    spool = tmp_path / "spool"
    bot, _chat, _manager = _bot(
        tmp_path,
        matrix_startup_banner=True,
        push_fleet_relay_url="http://relay.ts:8795/v1/alerts",
        push_fleet_node="node-a",
        push_spool_dir=spool,
    )
    monkeypatch.setattr(type(bot), "_bridge_revision", staticmethod(lambda: "abc1234"))
    holder = await _attach(bot)

    async def body(transport: FakeTransport) -> None:
        return None

    holder["body"] = body
    await bot.serve()
    notices = holder["transport"].notices
    assert [room for room, _ in notices] == [DM_ROOM]
    assert notices[0][1] == bot.startup_banner()
    assert not list(spool.glob("Startup-*.json")), "the banner never goes through the fleet spool"
