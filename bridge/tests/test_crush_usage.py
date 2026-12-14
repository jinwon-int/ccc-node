"""Crush ``/usage`` returns a UsageSnapshot (#3137 A4).

``ProjectChatHandler.get_usage`` hands whatever the runtime's ``get_usage``
returns straight to ``render_usage``, which reads attributes. The crush adapter
used to return a plain mapping, so ``/usage`` raised ``AttributeError`` on a
crush node. All fixtures are synthetic; no crush server is started.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any

import pytest

from telegram_bot.core.agent_runtime import SessionRequest
from telegram_bot.core.crush_runtime import CrushEvent, CrushRuntime
from telegram_bot.core.usage import UsageSnapshot, render_usage


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class _UsageClient:
    """Minimal CrushClient double whose only interesting answer is usage."""

    def __init__(self, usage: Mapping[str, Any]) -> None:
        self.usage = dict(usage)
        self.events: asyncio.Queue[CrushEvent] = asyncio.Queue()

    async def start(self) -> None:
        return None

    async def workspace_ensure(self, *, cwd: str, model: str | None) -> str:
        return "ws-1"

    async def session_create(self, workspace_id: str) -> str:
        return "sess-crush-1"

    async def session_exists(self, workspace_id: str, session_id: str) -> bool:
        return session_id == "sess-crush-1"

    async def session_list(
        self, workspace_id: str, *, limit: int
    ) -> Sequence[Mapping[str, Any]]:
        return []

    async def session_messages(
        self, workspace_id: str, session_id: str
    ) -> Sequence[Mapping[str, Any]]:
        return []

    async def session_usage(self, workspace_id: str, session_id: str) -> Mapping[str, Any]:
        return self.usage

    async def list_models(self, workspace_id: str) -> Sequence[Mapping[str, Any]]:
        return []

    async def next_event(self) -> CrushEvent:
        return await self.events.get()

    async def close(self) -> None:
        return None


async def _usage_after_start(usage: Mapping[str, Any]) -> UsageSnapshot:
    runtime = CrushRuntime(client_factory=lambda: _UsageClient(usage))  # type: ignore[arg-type,return-value]
    try:
        await runtime.start_or_resume(
            SessionRequest(working_directory=".", session_id="sess-crush-1")
        )
        return await runtime.get_usage("sess-crush-1")
    finally:
        await runtime.close()


@pytest.mark.anyio
async def test_usage_is_a_snapshot_that_renders() -> None:
    snapshot = await _usage_after_start(
        {"prompt_tokens": 1200, "completion_tokens": 300, "cost": 0.25}
    )

    assert isinstance(snapshot, UsageSnapshot)
    assert snapshot.provider == "crush"
    assert (snapshot.input_tokens, snapshot.output_tokens, snapshot.total_tokens) == (
        1200,
        300,
        1500,
    )
    assert snapshot.total_cost_usd == 0.25
    text = render_usage(snapshot)
    assert text.startswith("📊 Usage · Crush")
    assert "Session tokens:" in text


@pytest.mark.anyio
async def test_usage_without_a_session_is_an_empty_crush_snapshot() -> None:
    runtime = CrushRuntime(client_factory=lambda: _UsageClient({}))  # type: ignore[arg-type,return-value]
    try:
        snapshot = await runtime.get_usage(None)
    finally:
        await runtime.close()

    assert snapshot == UsageSnapshot(provider="crush")
    assert render_usage(snapshot).startswith("📊 Usage · Crush")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": True, "completion_tokens": 3, "cost": False},
        {"prompt_tokens": -1, "completion_tokens": 3, "cost": "0.25"},
        {"prompt_tokens": "12", "completion_tokens": None},
        {},
    ],
)
async def test_malformed_usage_fields_are_dropped_not_rendered(
    usage: Mapping[str, Any],
) -> None:
    snapshot = await _usage_after_start(usage)

    assert snapshot.input_tokens is None
    assert snapshot.output_tokens is None
    assert snapshot.total_tokens is None
    assert snapshot.total_cost_usd is None
    render_usage(snapshot)
