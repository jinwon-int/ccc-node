"""Room frontend robustness P2 bundle (#1959): the room bot core part.

Id/room map writes without fsync, HTTP-client log records unfiltered on the
default frontend, and a duplicated /skills dispatch path. These are the room
bot core both room frontends run, driven through the neutral ``FakeRoomBot``
(#3138 PR 5); the Matrix transport's retry backoff and the wheel listing stay in
``test_matrix_p2_robustness.py``.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from telegram_bot.core import matrix_ids
# #3138 PR 2: _DirectRoomMap looks _fsync_directory up in core.frontend.room_bot.
from telegram_bot.core.frontend import room_bot
from room_frontend_fakes import OWNER, FakeSink, _bot, _job
from room_frontend_fakes import room_config_fixture  # noqa: F401 - registers the room_config fixture


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# --- durable id / direct-room maps -----------------------------------------------------


def test_id_and_direct_room_maps_fsync_before_publishing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    real_fsync = matrix_ids.os.fsync

    def fsync(fd: int) -> None:
        calls.append("file")
        real_fsync(fd)

    monkeypatch.setattr(matrix_ids.os, "fsync", fsync)
    monkeypatch.setattr(matrix_ids, "_fsync_directory", lambda path: calls.append("dir:" + Path(path).name))
    monkeypatch.setattr(room_bot, "_fsync_directory", lambda path: calls.append("dir:" + Path(path).name))

    ids = matrix_ids.MatrixIdMap(tmp_path / "ids" / "matrix-ids.json")
    ids.user_id("@owner:example.org")
    assert calls == ["file", "dir:ids"]
    assert json.loads((tmp_path / "ids" / "matrix-ids.json").read_text())["ids"]

    calls.clear()
    rooms = room_bot._DirectRoomMap(tmp_path / "rooms" / "matrix-direct-rooms.json")
    rooms.remember("@owner:example.org", "!dm:example.org")
    assert calls == ["file", "dir:rooms"]
    assert rooms.room_for("@owner:example.org") == "!dm:example.org"


# --- transport log filter on the default frontend ------------------------------------------


def test_transport_log_filter_withholds_client_records_once(monkeypatch: pytest.MonkeyPatch) -> None:
    root = logging.getLogger()
    handler = logging.StreamHandler()
    monkeypatch.setattr(root, "handlers", [handler])
    room_bot._install_transport_log_filter()
    room_bot._install_transport_log_filter()  # idempotent
    filters = [f for f in handler.filters if isinstance(f, room_bot._TransportLogFilter)]
    assert len(filters) == 1

    leaky = logging.LogRecord("nio.client", logging.WARNING, __file__, 1, "GET %s", ("https://hs/?access_token=SECRET",), None)
    assert filters[0].filter(leaky) is True
    assert leaky.getMessage() == room_bot._TRANSPORT_LOG_WITHHELD
    own = logging.LogRecord("telegram_bot.core.matrix.bot", logging.INFO, __file__, 1, "turn %s", ("ok",), None)
    filters[0].filter(own)
    assert own.getMessage() == "turn ok"


# --- /skills uses the shared dispatch path, still on provider defaults ----------------------


@pytest.mark.anyio
async def test_skills_ignores_the_stored_model_and_starts_fresh(tmp_path: Path, room_config: dict[str, Any]) -> None:
    bot, chat, manager = _bot(tmp_path)
    manager.rows[bot.ids.user_id(OWNER)] = {
        "provider": manager.provider, "session_id": "s-old", "model": "gpt-5-mini", "effort": "high",
    }
    await bot.run_turn(_job("/skills"), sink=FakeSink(), session_id=None, room_kind="direct")
    (call,) = chat.calls
    assert call["new_session"] is True and call["session_id"] is None
    assert call["model"] is None and call["effort"] is None
    assert call["usage_mode"] == "interactive"
