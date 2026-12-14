"""Matrix /cancelwait refreshes the external-wait status message (#2004, #2088).

The /waits and /cancelwait commands themselves are the shared room bot core
and are tested without a channel in ``test_room_waits.py`` (#3138 PR 5). What
stays here is the Matrix projection: an owner cancellation has no wake, so the
command itself edits the room's status message.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from telegram_bot.core.external_wait import (
    ExternalWaitRegistry,
    default_registry_path,
)
from telegram_bot.core.matrix.bot import MatrixBot
from test_matrix_bot import (
    DM_ROOM,
    OWNER,
    FakeSink,
    _bot,
    _job,
)
from test_matrix_bot import matrix_config as _shared  # noqa: F401 - fixture registration below

pytestmark = pytest.mark.anyio

SHA_A = "a" * 40


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def matrix_config(_shared: dict[str, Any]) -> dict[str, Any]:  # noqa: F811 - re-exposed under its own name
    return _shared


def _registry(bot: MatrixBot) -> ExternalWaitRegistry:
    return ExternalWaitRegistry(default_registry_path(bot._data_dir() / "external-wait"))


def _register(bot: MatrixBot, *, user: str, sha: str, summary: str) -> str:
    user_id = bot.ids.user_id(user)
    return _registry(bot).register(
        repo="jinwon-int/ccc-node",
        pr_number=1998,
        head_sha=sha,
        user_id=user_id,
        chat_id=user_id,
        session_id="s-1",
        summary=summary,
        timeout_seconds=3600,
        poll_interval_seconds=30,
    )


async def _say(bot: MatrixBot, body: str, *, sender: str = OWNER, room: str = DM_ROOM, kind: str = "direct") -> str:
    result = await bot.run_turn(_job(body, sender=sender, room=room), sink=FakeSink(), session_id=None, room_kind=kind)
    return result.text


async def test_cancelwait_refreshes_the_waits_status_message(tmp_path: Path, matrix_config: dict[str, Any]) -> None:
    """Owner cancellation has no wake: the command itself edits the status (#2088)."""
    from telegram_bot.core.matrix.bot import MatrixTurnRunner
    from test_matrix_wait_status import StatusTransport

    bot, _chat, _manager = _bot(tmp_path)
    transport = StatusTransport()
    bot._transport = transport
    bot._job_identity(_job("hi"), "direct")
    owner = bot.ids.user_id(OWNER)
    mine = _register(bot, user=OWNER, sha=SHA_A, summary="mine")
    await bot._sync_external_wait_status(owner, owner)
    event = transport.deliver("$notice-1")
    await MatrixTurnRunner(bot).delivered({"event_id": "$notice-1"})

    assert await _say(bot, f"/cancelwait {mine}") == f"Cancelled external wait `{mine}`."
    assert transport.edits[-1][:2] == (DM_ROOM, event)
    assert transport.edits[-1][2].startswith("🚫 cancelled by owner · PR #1998 CI")
    # A refused cancel touches nothing.
    assert await _say(bot, f"/cancelwait {mine}") == f"No active external wait with id `{mine}`."
    assert len(transport.edits) == 1
