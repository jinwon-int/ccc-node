"""Matrix frontend robustness P2 bundle (#1959): the Matrix part.

Retry backoff that never reset and ignored a 429's requested wait, and the
matrix sub-package missing from the wheel. The room bot core part (id/room map
fsync, the transport log filter, /skills dispatch) is in
``test_room_p2_robustness.py`` (#3138 PR 5).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
import tomllib
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from telegram_bot.core.matrix import transport as t
from telegram_bot.core.matrix.transport import MatrixTemporaryError, MatrixTransport
from test_matrix_transport import fake_aiohttp

BRIDGE = Path(__file__).resolve().parents[1]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# --- retry: backoff reset + server-requested wait ------------------------------------


def _retry_self() -> Any:
    store = SimpleNamespace(set_meta=lambda *a, **k: None)
    return SimpleNamespace(store=store, leg_failures={"receive": 0}, leg_error={"receive": ""})


@pytest.mark.anyio
async def test_retry_resets_after_a_healthy_run_and_honours_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(t, "_HEALTHY_RUN_S", 0.05)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    attempts = {"n": 0}

    async def operation() -> None:
        attempts["n"] += 1
        n = attempts["n"]
        if n <= 3:
            raise ConnectionError("matrix-temporary-error")  # fast failures: 1, 2, 4
        if n == 4:
            # A long healthy run (the sync loop) that eventually drops.
            try:
                await asyncio.wait_for(asyncio.Event().wait(), 0.08)
            except TimeoutError:
                pass
            raise ConnectionError("matrix-temporary-error")
        if n == 5:
            raise MatrixTemporaryError(retry_after=7.0)  # server asks for more than the backoff
        return None

    monkeypatch.setattr(t.asyncio, "sleep", fake_sleep)
    # retry() imports aiohttp lazily; CI installs the bridge without the Matrix
    # extra, so stand in the same fake module the transport tests use.
    with patch.dict(sys.modules, {"aiohttp": fake_aiohttp()}):
        await MatrixTransport.retry(_retry_self(), operation, leg="receive")
    assert sleeps == [1.0, 2.0, 4.0, 1.0, 7.0]


class _Content:
    def __init__(self, body: bytes) -> None:
        self._body = body

    async def iter_chunked(self, size: int):
        yield self._body[:size]


def _response(status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> Any:
    return SimpleNamespace(status=status, headers=headers or {}, content=_Content(body))


@pytest.mark.anyio
async def test_retry_after_parsing_is_bounded_and_fail_soft() -> None:
    parse = MatrixTransport._retry_after
    assert await parse(_response(429, json.dumps({"retry_after_ms": 2500}).encode())) == 2.5
    assert await parse(_response(503, headers={"Retry-After": "12"})) == 12.0
    assert await parse(_response(429, json.dumps({"retry_after_ms": 10_000_000}).encode())) == t._RETRY_AFTER_CAP_S
    assert await parse(_response(429, b"{not json")) is None
    assert await parse(_response(429, json.dumps({"retry_after_ms": True}).encode())) is None
    assert await parse(_response(429, json.dumps({"retry_after_ms": -5}).encode())) is None
    assert await parse(_response(502)) is None
    err = MatrixTemporaryError(3.0)
    assert isinstance(err, ConnectionError) and str(err) == "matrix-temporary-error" and err.retry_after == 3.0
    assert t.retry_label(err) == "matrix-temporary-error"  # health label unchanged


# --- packaging -----------------------------------------------------------------------------


def test_every_core_subpackage_is_listed_for_the_wheel() -> None:
    packages = set(tomllib.loads((BRIDGE / "pyproject.toml").read_text())["tool"]["setuptools"]["packages"])
    subpackages = {
        "telegram_bot.core." + init.parent.name
        for init in (BRIDGE / "core").glob("*/__init__.py")
        if init.parent.name != "__pycache__"
    }
    assert "telegram_bot.core.matrix" in subpackages
    assert subpackages <= packages
