"""Channel-neutral fakes for the room frontend bot core (#3138 PR 5).

``RoomFrontendBot`` (``core/frontend/room_bot.py``) is the bot core both room
frontends run: 「한데」 (``HandeBot``) and Matrix (``MatrixBot``). Its shared
behaviour used to be tested only through ``MatrixBot`` and the Matrix test
fakes, so deleting ``core/matrix/`` would have taken most of 「한데」's coverage
with it. These fakes drive the core with no channel at all:

* :class:`FakeTransport` implements exactly the transport seam the core
  requires: ``contracts.transport.TransportPort`` (``open``/``run``/``close``/
  ``enqueue_notice``/``room_kind``). The optional capabilities the core probes
  with ``getattr`` — ``enqueue_self_job`` (continuation, external-wait resume,
  Danso auto-resume), ``active``, ``bot_reply_max_bytes``, ``turn_timed_out``
  — are absent on purpose, so the core's "transport without it" branch is the
  default; so is ``policy.rooms``, which only the spool notifier reads. A test
  that needs one subclasses :class:`FakeTransport` and adds it. (A frontend's
  own probes, such as the ``health_signals`` its transport verdict reads, are
  tested with that frontend.)
* :class:`FakeRoomBot` is the smallest ``RoomFrontendBot`` subclass: it
  implements only the per-frontend hooks the core leaves abstract (config
  file, config loader, runtime-path validation, transport construction).
* :func:`install_room_config` / the ``room_config`` fixture stand in for a
  frontend's private config file, as ``test_matrix_bot.matrix_config`` does
  for the Matrix one: the loader returns a copy of the dict and records each
  path it was asked for in ``config["loaded_from"]``.

Nothing here imports ``telegram_bot.core.matrix`` or ``telegram_bot.core.hande``
(``tests/test_room_frontend_test_boundary.py`` keeps it that way). A test module
registers the fixture by importing its function (pytest keys it by its
``name``, so test parameters called ``room_config`` do not shadow an import)::

    from room_frontend_fakes import room_config_fixture  # noqa: F401 - registers "room_config"
"""

from __future__ import annotations

from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any, Callable, Mapping

import pytest

from telegram_bot.contracts.agent_runtime import ModelInfo
from telegram_bot.core.frontend.room_bot import MatrixConfigError, RoomFrontendBot
from telegram_bot.core.project_chat_types import ChatResponse
from telegram_bot.core.usage import UsageSnapshot

# Room and user identifiers in the ``MatrixIdMap`` shape the core maps to ints
# (``@user:server``, ``!room:server``); 「한데」 uses the same shapes.
OWNER = "@owner:example.org"
KID = "@kid:example.org"
DM_ROOM = "!dm:example.org"
FAMILY_ROOM = "!family:example.org"

ROOM_CONFIG_FILENAME = "room.json"

# The frontend config loader FakeRoomBot calls; ``install_room_config`` sets it.
_room_config_loader: Callable[[Path], Mapping[str, Any]] | None = None


def install_room_config(monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]) -> dict[str, Any]:
    """Serve ``config`` (a fresh copy per load) as every FakeRoomBot's config file.

    Each load appends the requested path to ``config["loaded_from"]``.
    """

    def load(path: Path) -> dict[str, Any]:
        config.setdefault("loaded_from", []).append(Path(path))
        return dict(config)

    monkeypatch.setattr(sys.modules[__name__], "_room_config_loader", load)
    return config


@pytest.fixture(name="room_config")
def room_config_fixture(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Owner DM plus one family room the owner and the kid share."""

    return install_room_config(
        monkeypatch,
        {
            "owner": OWNER,
            "rooms": [DM_ROOM],
            "family_rooms": [FAMILY_ROOM],
            "family_users": [KID, OWNER],
            "loaded_from": [],
        },
    )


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
        room_config_path=tmp_path / ROOM_CONFIG_FILENAME,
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
    """``contracts.transport.TurnSink``: records what a running turn posts."""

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
    """``contracts.transport.TransportPort`` and nothing else (see the module notes)."""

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


class FakeRoomBot(RoomFrontendBot):
    """``RoomFrontendBot`` with only the per-frontend hooks a test needs.

    Config: ``Settings.room_config_path`` served by :func:`install_room_config`.
    Transport: ``_transport_factory`` when a test sets one, else a
    :class:`FakeTransport`. Everything else is the shared core, unchanged.
    """

    def config_path(self) -> Path:
        raw = getattr(self._settings, "room_config_path", None)
        if not raw:
            raise MatrixConfigError("Settings.room_config_path is not set")
        return Path(str(raw)).expanduser()

    def load_config(self) -> Mapping[str, Any]:
        config = self._config
        if config is None:
            loader = _room_config_loader
            if loader is None:
                raise MatrixConfigError(f"no room config installed for {self.config_path()}")
            config = loader(self.config_path())
            self._config = config
        return config

    def validate_runtime_paths(self) -> None:
        self.load_config()
        self._data_dir()
        self.ids
        self._direct_room_map()

    def _build_transport(self, config: Mapping[str, Any]) -> Any:
        runner = self.runner
        if self._transport_factory is not None:
            return self._transport_factory(config, runner)
        return FakeTransport(config, runner)


def _job(body: str, *, sender: str = OWNER, room: str = DM_ROOM, event_id: str = "$e1") -> dict[str, Any]:
    return {"event_id": event_id, "room_id": room, "sender": sender, "scope": "ab" * 32, "body": body}


def _bot(tmp_path: Path, **overrides: Any) -> tuple[FakeRoomBot, FakeProjectChat, FakeSessionManager]:
    settings = _settings(tmp_path, **overrides)
    chat = FakeProjectChat()
    manager = FakeSessionManager(provider=settings.agent_provider)
    bot = FakeRoomBot(settings, project_chat=chat, session_manager=manager, clock=SimpleNamespace(time=lambda: 1_700_000_000.0))
    return bot, chat, manager


def _resume_existing_session(bot: RoomFrontendBot, manager: FakeSessionManager, session_id: str = "s-0") -> None:
    """Seed a resumable session for the owner's DM so no session-start banner is posted."""

    manager.rows[bot.ids.user_id(OWNER)] = {"provider": manager.provider, "session_id": session_id}


async def _attach(bot: RoomFrontendBot, transport_cls: type[FakeTransport] = FakeTransport) -> FakeTransport:
    """Run the lifecycle with a transport whose ``run`` hands control back to the test."""

    holder: dict[str, Any] = {}

    async def script(transport: FakeTransport) -> None:
        holder["transport"] = transport
        await holder["body"](transport)

    bot._transport_factory = lambda config, runner: transport_cls(config, runner, script=script)
    return holder  # type: ignore[return-value]
