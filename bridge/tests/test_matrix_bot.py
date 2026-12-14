"""MatrixBot frontend over ProjectChatHandler (#1780 PR-2b): the Matrix-only part.

The shared room bot core (``RoomFrontendBot``) is tested without a channel in
``test_room_frontend_bot.py`` (#3138 PR 5). What stays here is what only
``MatrixBot`` does: its private config file and runtime-path checks, the
first-run device initialisation, and Matrix media input (encrypted ``mxc``
attachments, reply originals). ``telegram_bot.core.matrix.state`` is replaced
by a stub module so ``load_config`` can be exercised lazily.

The neutral fakes are re-exported from :mod:`room_frontend_fakes` so the other
Matrix-only test modules keep importing them from here.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import types
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from telegram_bot.core.matrix.bot import (
    IDS_FILENAME,
    MatrixBot,
    MatrixConfigError,
)
from telegram_bot.core.matrix.state import Request
from telegram_bot.core.matrix.transport import MatrixTransport, ReplyParent
import room_frontend_fakes
from room_frontend_fakes import (  # noqa: F401 (re-exported for the Matrix-only test modules)
    DM_ROOM,
    FAMILY_ROOM,
    KID,
    OWNER,
    FakeProjectChat,
    FakeSessionManager,
    FakeSink,
    FakeTransport,
    _attach,
    _job,
    _resume_existing_session,
)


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
    """The neutral settings plus the Matrix config file path."""

    return room_frontend_fakes._settings(tmp_path, **{"matrix_config_path": tmp_path / "matrix.json", **overrides})


def _bot(tmp_path: Path, **overrides: Any) -> tuple[MatrixBot, FakeProjectChat, FakeSessionManager]:
    settings = _settings(tmp_path, **overrides)
    chat = FakeProjectChat()
    manager = FakeSessionManager(provider=settings.agent_provider)
    bot = MatrixBot(settings, project_chat=chat, session_manager=manager, clock=SimpleNamespace(time=lambda: 1_700_000_000.0))
    return bot, chat, manager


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


# --- the non-owner gate before Matrix attachment staging (#1955) --------------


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


# --- first-run device initialisation (CCC_MATRIX_INITIALIZE) ------------------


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


# --- channel naming (#3138 PR 6) -------------------------------------------------


@pytest.mark.anyio
async def test_matrix_keeps_its_banner_and_crash_loop_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import json

    from telegram_bot.core.frontend import lifecycle

    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "nowhere"))
    monkeypatch.setattr(MatrixBot, "_bridge_revision", staticmethod(lambda: "abc1234"))
    spool = tmp_path / "spool"
    bot, _chat, _manager = _bot(tmp_path, push_enabled=True, push_spool_dir=spool)
    assert bot.startup_banner().endswith(" ccc-node Matrix 프론트엔드 기동 · codex · abc1234")
    recovered = lifecycle.CrashRecovery(streak=5, outage_seconds=120.0, last_error="RuntimeError")
    caplog.set_level("INFO")
    await bot._crash_backoff(
        lifecycle.CrashDecision(streak=5, delay_seconds=0.0, alert=True, last_error=None, recovered=recovered)
    )
    records = [json.loads(p.read_text(encoding="utf-8")) for p in spool.glob("*.json")]
    assert sorted(r["dedup"] for r in records) == [
        f"health-alert:{lifecycle.CRASH_LOOP_ALERT_CODE}",
        f"health-alert:{lifecycle.CRASH_LOOP_RECOVERED_ALERT_CODE}",
    ] == ["health-alert:matrix_crash_loop", "health-alert:matrix_crash_loop_recovered"]
    assert all(r["text"].startswith("Matrix frontend ") for r in records)
    assert "Matrix frontend: 5 rapid unclean exit(s) in a row" in caplog.text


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
