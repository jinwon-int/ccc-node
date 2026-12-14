"""Channel-neutral names in the room bot core (#3138 PR 6): switches and loggers.

The shared switches get ``CCC_ROOM_*`` names and keep their ``CCC_MATRIX_*``
ones: the room name wins when it is set anywhere (process environment or a
bridge ``.env`` layer, #2841), the Matrix name applies when it alone is set,
and with neither the default holds. Driven through the neutral
``FakeRoomBot``, so nothing here needs ``core.matrix``.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

from telegram_bot.core.frontend import lifecycle
from telegram_bot.core.frontend import switches
from telegram_bot.utils import dotenv_fallback
from room_frontend_fakes import (  # noqa: F401 - room_config_fixture registers the fixture
    DM_ROOM,
    FakeRoomBot,
    FakeSink,
    FakeTransport,
    _bot,
    room_config_fixture,
)

STREAMING = ("CCC_ROOM_STREAMING", "CCC_MATRIX_STREAMING")
REAPER = ("CCC_ROOM_ORPHAN_REAPER", "CCC_MATRIX_ORPHAN_REAPER")
INTERVAL = ("CCC_ROOM_DRAFT_EDIT_INTERVAL_S", "CCC_MATRIX_DRAFT_EDIT_INTERVAL_S")
NUDGE_ON = {"CCC_WEBHOOK_NUDGE_ENABLED": "1", "CCC_WEBHOOK_NUDGE_SECRET": "synthetic"}


@pytest.fixture(autouse=True)
def _no_dotenv_layers(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Start every test with no ``.env`` fallback and none of the switch names set."""

    for switch in switches.ROOM_SWITCHES:
        monkeypatch.delenv(switches.room_name(switch), raising=False)
        monkeypatch.delenv(switches.matrix_name(switch), raising=False)
    dotenv_fallback.clear()
    try:
        yield
    finally:
        dotenv_fallback.clear()


def _set(monkeypatch: pytest.MonkeyPatch, values: dict[str, str]) -> None:
    for name, value in values.items():
        monkeypatch.setenv(name, value)


# --- the name rule ---------------------------------------------------------------


def test_every_room_switch_keeps_its_matrix_name() -> None:
    assert [switches.room_name(s) for s in switches.ROOM_SWITCHES] == [
        "CCC_ROOM_STARTUP_BANNER",
        "CCC_ROOM_STREAMING",
        "CCC_ROOM_DRAFT_EDIT_INTERVAL_S",
        "CCC_ROOM_ORPHAN_REAPER",
        "CCC_ROOM_WEBHOOK_NUDGE_PORT",
    ]
    assert [switches.matrix_name(s) for s in switches.ROOM_SWITCHES] == [
        "CCC_MATRIX_STARTUP_BANNER",
        "CCC_MATRIX_STREAMING",
        "CCC_MATRIX_DRAFT_EDIT_INTERVAL_S",
        "CCC_MATRIX_ORPHAN_REAPER",
        "CCC_MATRIX_WEBHOOK_NUDGE_PORT",
    ]
    assert (lifecycle.ROOM_NUDGE_PORT_ENV, lifecycle.MATRIX_NUDGE_PORT_ENV) == (
        "CCC_ROOM_WEBHOOK_NUDGE_PORT",
        "CCC_MATRIX_WEBHOOK_NUDGE_PORT",
    )


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, "CCC_ROOM_STREAMING"),  # unset: the default applies under the current name
        ({"CCC_MATRIX_STREAMING": "1"}, "CCC_MATRIX_STREAMING"),  # old name alone still works
        ({"CCC_ROOM_STREAMING": "1"}, "CCC_ROOM_STREAMING"),
        ({"CCC_ROOM_STREAMING": "0", "CCC_MATRIX_STREAMING": "1"}, "CCC_ROOM_STREAMING"),  # new beats old
        ({"CCC_ROOM_STREAMING": "", "CCC_MATRIX_STREAMING": "1"}, "CCC_ROOM_STREAMING"),  # present = set
    ],
)
def test_name_in_effect_over_a_mapping(environ: dict[str, str], expected: str) -> None:
    assert switches.name_in_effect(switches.STREAMING, environ) == expected


def test_the_room_name_wins_across_process_and_dotenv_layers(monkeypatch: pytest.MonkeyPatch) -> None:
    # Old name in .env alone: still read (#2841 path kept).
    dotenv_fallback.install({"CCC_MATRIX_STREAMING": "1"})
    assert switches.name_in_effect(switches.STREAMING) == "CCC_MATRIX_STREAMING"
    # New name in .env beats the old name in the process environment.
    dotenv_fallback.install({"CCC_ROOM_STREAMING": "0"})
    monkeypatch.setenv("CCC_MATRIX_STREAMING", "1")
    assert switches.name_in_effect(switches.STREAMING) == "CCC_ROOM_STREAMING"
    # New name in the process environment beats the old name in .env.
    dotenv_fallback.install({"CCC_MATRIX_STREAMING": "1"})
    monkeypatch.delenv("CCC_MATRIX_STREAMING")
    monkeypatch.setenv("CCC_ROOM_STREAMING", "0")
    assert switches.name_in_effect(switches.STREAMING) == "CCC_ROOM_STREAMING"


# --- startup banner (a settings field) --------------------------------------------


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, True),
        ({"matrix_startup_banner": False}, False),
        ({"matrix_startup_banner": False, "room_startup_banner": None}, False),
        ({"matrix_startup_banner": False, "room_startup_banner": True}, True),
        ({"matrix_startup_banner": True, "room_startup_banner": False}, False),
    ],
)
def test_startup_banner_enabled_prefers_the_room_field(fields: dict[str, Any], expected: bool) -> None:
    assert switches.startup_banner_enabled(SimpleNamespace(**fields)) is expected


@pytest.mark.parametrize(
    ("process", "project_env", "expected"),
    [
        ({}, "", True),
        ({"CCC_MATRIX_STARTUP_BANNER": "false"}, "", False),
        ({}, "CCC_MATRIX_STARTUP_BANNER=false\n", False),
        ({"CCC_ROOM_STARTUP_BANNER": "false", "CCC_MATRIX_STARTUP_BANNER": "true"}, "", False),
        ({"CCC_MATRIX_STARTUP_BANNER": "false"}, "CCC_ROOM_STARTUP_BANNER=true\n", True),
    ],
)
def test_startup_banner_settings_load_both_names(
    tmp_path: Path, process: dict[str, str], project_env: str, expected: bool
) -> None:
    from telegram_bot.utils.config import Settings

    project = tmp_path / "project"
    (project / ".telegram_bot").mkdir(parents=True)
    (project / ".telegram_bot" / ".env").write_text(project_env, encoding="utf-8")
    settings = Settings.load(
        project_root=project,
        environ={"HOME": str(tmp_path / "home"), "TELEGRAM_BOT_TOKEN": "123456:test", **process},
        bot_env_file=tmp_path / "missing-package.env",
    )
    assert switches.startup_banner_enabled(settings) is expected


@pytest.mark.parametrize(
    ("fields", "posted"),
    [
        ({"matrix_startup_banner": True}, True),
        ({"matrix_startup_banner": True, "room_startup_banner": False}, False),
        ({"matrix_startup_banner": False, "room_startup_banner": True}, True),
    ],
)
def test_the_bot_core_posts_the_banner_by_the_room_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, room_config: dict[str, Any], fields: dict[str, Any], posted: bool
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "nowhere"))
    monkeypatch.setattr(FakeRoomBot, "_bridge_revision", staticmethod(lambda: None))
    bot, _chat, _manager = _bot(tmp_path, **fields)
    transport = FakeTransport({}, bot)
    bot._post_startup_banner(room_config, transport)
    assert [room for room, _text in transport.notices] == ([DM_ROOM] if posted else [])


# --- streaming preview and its edit interval ----------------------------------------


@pytest.mark.parametrize(
    ("environ", "preview"),
    [
        ({}, False),
        ({"CCC_MATRIX_STREAMING": "1"}, True),
        ({"CCC_ROOM_STREAMING": "1"}, True),
        ({"CCC_ROOM_STREAMING": "0", "CCC_MATRIX_STREAMING": "1"}, False),
        ({"CCC_ROOM_STREAMING": "1", "CCC_MATRIX_STREAMING": "0"}, True),
    ],
)
@pytest.mark.usefixtures("room_config")
def test_streaming_switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environ: dict[str, str], preview: bool) -> None:
    _set(monkeypatch, environ)
    bot, _chat, _manager = _bot(tmp_path)
    assert ("streaming_sink" in bot._progress_callbacks(FakeSink(), DM_ROOM)) is preview


@pytest.mark.usefixtures("room_config")
def test_streaming_room_name_in_dotenv_still_counts(tmp_path: Path) -> None:
    dotenv_fallback.install({"CCC_ROOM_STREAMING": "1"})
    bot, _chat, _manager = _bot(tmp_path)
    assert "streaming_sink" in bot._progress_callbacks(FakeSink(), DM_ROOM)


@pytest.mark.parametrize(
    ("environ", "dotenv", "interval"),
    [
        ({"CCC_MATRIX_DRAFT_EDIT_INTERVAL_S": "3"}, {}, 3.0),
        ({"CCC_ROOM_DRAFT_EDIT_INTERVAL_S": "5", "CCC_MATRIX_DRAFT_EDIT_INTERVAL_S": "3"}, {}, 5.0),
        # Process environment only, as before: a .env value is not read.
        ({"CCC_MATRIX_DRAFT_EDIT_INTERVAL_S": "3"}, {"CCC_ROOM_DRAFT_EDIT_INTERVAL_S": "5"}, 3.0),
    ],
)
@pytest.mark.usefixtures("room_config")
def test_draft_edit_interval_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environ: dict[str, str], dotenv: dict[str, str], interval: float
) -> None:
    _set(monkeypatch, {"CCC_ROOM_STREAMING": "1", **environ})
    dotenv_fallback.install(dotenv)
    bot, _chat, _manager = _bot(tmp_path)
    assert bot._progress_callbacks(FakeSink(), DM_ROOM)["streaming_sink"]._interval == interval


# --- orphan reaper kill switch -------------------------------------------------------


@pytest.mark.parametrize(
    ("environ", "enabled"),
    [
        ({}, True),
        ({"CCC_MATRIX_ORPHAN_REAPER": "0"}, False),
        ({"CCC_ROOM_ORPHAN_REAPER": "0"}, False),
        ({"CCC_ROOM_ORPHAN_REAPER": "0", "CCC_MATRIX_ORPHAN_REAPER": "1"}, False),
        ({"CCC_ROOM_ORPHAN_REAPER": "1", "CCC_MATRIX_ORPHAN_REAPER": "0"}, True),
    ],
)
def test_orphan_reaper_switch(monkeypatch: pytest.MonkeyPatch, environ: dict[str, str], enabled: bool) -> None:
    _set(monkeypatch, environ)
    assert FakeRoomBot._orphan_reaper_enabled() is enabled


def test_orphan_reaper_old_name_in_dotenv_still_counts() -> None:
    dotenv_fallback.install({"CCC_MATRIX_ORPHAN_REAPER": "0"})
    assert FakeRoomBot._orphan_reaper_enabled() is False


# --- webhook nudge port ----------------------------------------------------------------


def test_nudge_room_port_beats_the_matrix_port(tmp_path: Path) -> None:
    env = {**NUDGE_ON, lifecycle.ROOM_NUDGE_PORT_ENV: "8793", lifecycle.MATRIX_NUDGE_PORT_ENV: "8792"}
    server = lifecycle.build_webhook_nudge_server(tmp_path, environ=env)
    assert server is not None and server._port == 8793
    old_only = {**NUDGE_ON, lifecycle.MATRIX_NUDGE_PORT_ENV: "8792"}
    server = lifecycle.build_webhook_nudge_server(tmp_path, environ=old_only)
    assert server is not None and server._port == 8792


def test_nudge_log_names_the_variable_in_effect(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=lifecycle.logger.name)
    assert lifecycle.build_webhook_nudge_server(tmp_path, environ=dict(NUDGE_ON), label="hande") is None
    assert "hande webhook nudge not started: set CCC_ROOM_WEBHOOK_NUDGE_PORT" in caplog.text
    caplog.clear()
    bad = {**NUDGE_ON, lifecycle.MATRIX_NUDGE_PORT_ENV: "not-a-port"}
    assert lifecycle.build_webhook_nudge_server(tmp_path, environ=bad, label="Matrix") is None
    assert "Matrix webhook nudge not started: CCC_MATRIX_WEBHOOK_NUDGE_PORT is not a port number" in caplog.text


def test_nudge_room_port_in_dotenv_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, NUDGE_ON)
    monkeypatch.setenv(lifecycle.MATRIX_NUDGE_PORT_ENV, "8792")
    dotenv_fallback.install({lifecycle.ROOM_NUDGE_PORT_ENV: "8794"})
    server = lifecycle.build_webhook_nudge_server(tmp_path)
    assert server is not None and server._port == 8794


# --- the neutral core's names -------------------------------------------------------------


def test_the_neutral_core_never_says_matrix(tmp_path: Path) -> None:
    from telegram_bot.core.frontend.room_bot import RoomFrontendBot

    assert (RoomFrontendBot.channel_name, RoomFrontendBot.channel_label, RoomFrontendBot.banner_label) == (
        "room",
        "room",
        "room",
    )
    code, recovered = lifecycle.crash_loop_alert_codes("hande")
    assert (code, recovered) == ("hande_crash_loop", "hande_crash_loop_recovered")
    assert lifecycle.crash_loop_alert_codes("matrix") == (
        lifecycle.CRASH_LOOP_ALERT_CODE,
        lifecycle.CRASH_LOOP_RECOVERED_ALERT_CODE,
    )
    alert = lifecycle.crash_loop_alert(
        lifecycle.CrashDecision(streak=5, delay_seconds=30, alert=True, last_error="RuntimeError"),
        channel="hande",
        label="hande",
    )
    assert alert.code == "hande_crash_loop" and alert.message.startswith("hande frontend exited uncleanly 5 times")
    notice = lifecycle.crash_loop_recovered_alert(
        lifecycle.CrashRecovery(streak=5, outage_seconds=None, last_error=None), channel="hande", label="hande"
    )
    assert notice.code == "hande_crash_loop_recovered" and notice.message.startswith("hande frontend recovered")
    assert "Matrix" not in alert.message + notice.message


def test_the_room_modules_log_under_their_own_names() -> None:
    from telegram_bot.core.frontend import room_bot, spool_notifier, streaming, wait_status

    for module in (room_bot, spool_notifier, streaming, wait_status, lifecycle):
        assert module.logger.name == module.__name__
        assert not module.logger.name.startswith("telegram_bot.core.matrix")
