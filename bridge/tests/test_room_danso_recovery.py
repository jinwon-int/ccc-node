"""Room frontends: Danso long-task commands and recovery offers (#1895 PR-A).

The Telegram ``DansoRecoveryMixin`` discipline is reused unchanged; these tests
pin the room bot core's channel ports around it: numbered text menus over the
notice queue, owner-only choices, typed ``1/2/3`` answered inside the served
turn, and a restart scan that *offers* but never dispatches. Driven through the
neutral ``FakeRoomBot`` (#3138 PR 5). Recovery replies (``_send_smart``) and
the turn answer take the production paths — a room notice and the turn result —
since the formatted direct-send test seam is gone.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from telegram_bot.core import danso_recovery_flow as flow
from telegram_bot.core.danso_recovery_flow import (
    AUTO_RESUME_FAILURE_NOTICE,
    AUTO_RESUME_NOTICE,
    OFFER,
    RATE_LIMIT_FAILURE_CODE,
    RECOVERY_TEXT_MENU,
)
from telegram_bot.core.danso_worker import TASK_RESUME_CONTROL
from telegram_bot.core.project_chat_types import ChatResponse
from test_danso_rate_limit_resume import worker_message
from test_danso_recovery import snapshot
from room_frontend_fakes import DM_ROOM, FakeProjectChat, FakeRoomBot, FakeSink, FakeTransport, KID, OWNER, _job, _settings, install_room_config
from test_session_provider import make_manager

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def room_config(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The owner's DM, no family room (the shared fixture has one)."""

    config = {
        "owner": OWNER,
        "rooms": [DM_ROOM],
        "family_rooms": [],
        "family_users": [KID, OWNER],
        "loaded_from": [],
    }
    return install_room_config(monkeypatch, config)


class RecoveryProjectChat(FakeProjectChat):
    def __init__(self, state: str = "paused", allowed: bool = True) -> None:
        super().__init__()
        self._memory_route = "matrix"
        self.inspect_danso_recovery = AsyncMock(return_value=snapshot(state, allowed))
        self.request_danso_task_pause = AsyncMock(return_value="requested")


async def _danso_bot(
    tmp_path: Path, *, state: str = "paused", allowed: bool = True, stored_session: str | None = "sid"
) -> tuple[FakeRoomBot, RecoveryProjectChat, Any, FakeTransport]:
    settings = _settings(
        tmp_path, agent_provider="danso", danso_long_task_enabled=True, bash_policy="auto-approve"
    )
    chat = RecoveryProjectChat(state, allowed)
    manager = make_manager(tmp_path, "danso")
    bot = FakeRoomBot(settings, project_chat=chat, session_manager=manager, clock=SimpleNamespace(time=lambda: 1_700_000_000.0))
    transport = FakeTransport({}, bot.runner)
    bot._transport = transport
    user_id, chat_id, _room = bot._job_identity(_job("hello"), "direct")  # registers the DM room mapping
    if stored_session:
        await manager.patch_session(
            bot._conversation_key(user_id, chat_id),
            updates={"provider": "danso", "session_id": stored_session},
        )
        bot._runtime_active_sessions.add(bot._conversation_key(user_id, chat_id))
    return bot, chat, manager, transport


async def _turn(bot: FakeRoomBot, body: str, *, sender: str = OWNER) -> Any:
    return await bot.runner.run(_job(body, sender=sender), sink=FakeSink(), session_id=None, room_kind="direct")


def _session(bot: FakeRoomBot, manager: Any, sender: str = OWNER):
    user_id, chat_id, _ = bot._job_identity(_job("x", sender=sender), "direct")
    return manager.get_session(bot._conversation_key(user_id, chat_id))


@pytest.mark.anyio
async def test_task_pause_maps_native_status_to_reply(tmp_path: Path, room_config: dict[str, Any]) -> None:
    bot, chat, _manager, _transport = await _danso_bot(tmp_path)
    result = await _turn(bot, "/task_pause")
    chat.request_danso_task_pause.assert_awaited_once()
    assert result.text.startswith("⏸ Graceful pause requested")
    chat.request_danso_task_pause.return_value = "not_active"
    assert (await _turn(bot, "/task_pause")).text.startswith("ℹ️ No active Danso long task")
    assert (await _turn(bot, "/task_pause now")).text == "Usage: /task_pause"


@pytest.mark.anyio
async def test_task_commands_refuse_without_long_task_mode(tmp_path: Path, room_config: dict[str, Any]) -> None:
    bot, chat, _manager, _transport = await _danso_bot(tmp_path)
    bot._settings.danso_long_task_enabled = False
    for command in ("/task_pause", "/task_recover", "/task_resume"):
        assert (await _turn(bot, command)).text == "❌ Danso long-task mode is disabled."
    chat.request_danso_task_pause.assert_not_awaited()
    assert chat.calls == []


@pytest.mark.anyio
async def test_task_recover_offers_numbered_text_menu_over_outbox(tmp_path: Path, room_config: dict[str, Any]) -> None:
    bot, chat, manager, transport = await _danso_bot(tmp_path)
    result = await _turn(bot, "/task_recover")
    assert result.text == ""  # the offer itself was delivered as a notice
    assert len(transport.notices) == 1
    room, text = transport.notices[0]
    assert room == DM_ROOM
    assert "중단 상태: 일시 정지" in text and RECOVERY_TEXT_MENU in text
    assert (await _session(bot, manager))[OFFER]["token"]
    assert chat.calls == []  # offering never dispatches


@pytest.mark.anyio
async def test_typed_one_resumes_through_explicit_path_inside_the_turn(tmp_path: Path, room_config: dict[str, Any]) -> None:
    bot, chat, manager, transport = await _danso_bot(tmp_path)
    await _turn(bot, "/task_recover")
    chat.response = ChatResponse(content="resumed answer", session_id="sid")
    result = await _turn(bot, "1")
    assert result.streamed is True and result.text == ""
    assert len(chat.calls) == 1
    call = chat.calls[0]
    assert call["user_message"] == TASK_RESUME_CONTROL
    assert call["resume_task"] is True and call["new_session"] is False and call["session_id"] == "sid"
    assert callable(call["dispatch_guard"]) and call["dispatch_guard"]()
    assert OFFER not in await _session(bot, manager)  # one-shot claim consumed
    assert (DM_ROOM, "resumed answer") in transport.notices
    # A second "1" has nothing to claim and is an ordinary message again.
    await _turn(bot, "1")
    assert len(chat.calls) == 2 and chat.calls[1]["user_message"] == "1"


@pytest.mark.anyio
async def test_typed_one_without_resume_allowed_starts_evidence_first_new_session(tmp_path: Path, room_config: dict[str, Any]) -> None:
    bot, chat, _manager, _transport = await _danso_bot(tmp_path, state="pending_provider", allowed=False)
    await _turn(bot, "/task_recover")
    await _turn(bot, "1")
    call = chat.calls[0]
    assert call["new_session"] is True and call["session_id"] is None
    assert "resume_task" not in call and "First inspect" in call["user_message"]


@pytest.mark.anyio
async def test_offer_is_a_card_and_its_line_answers_like_the_number(tmp_path: Path, room_config: dict[str, Any]) -> None:
    """#2676: answer-needed header above `1. 이어서 진행`; the card's `3. 상태만 확인` line answers like `3`."""
    bot, chat, _manager, transport = await _danso_bot(tmp_path)
    await _turn(bot, "/task_recover")
    assert "[Answer needed] choose one\n1. 이어서 진행\n2. 새 작업 시작\n3. 상태만 확인" in transport.notices[0][1]
    await _turn(bot, "3. 상태만 확인")
    assert chat.calls == [] and len(transport.notices) == 2 and "중단 상태" in transport.notices[1][1]


@pytest.mark.anyio
async def test_typed_two_and_three_never_call_the_provider(tmp_path: Path, room_config: dict[str, Any]) -> None:
    bot, chat, manager, transport = await _danso_bot(tmp_path)
    await _turn(bot, "/task_recover")
    await _turn(bot, "3")
    assert chat.calls == [] and len(transport.notices) == 2 and "중단 상태" in transport.notices[1][1]
    await _turn(bot, "2")
    assert chat.calls == []
    session = await _session(bot, manager)
    assert session.get("session_id") is None and session.get("new_session") is True and OFFER not in session


@pytest.mark.anyio
async def test_non_owner_cannot_see_or_answer_offers(tmp_path: Path, room_config: dict[str, Any]) -> None:
    from telegram_bot.core.frontend.room_bot import NON_OWNER_TURN_REFUSED, OWNER_ONLY_COMMAND

    bot, chat, manager, transport = await _danso_bot(tmp_path)
    await _turn(bot, "/task_recover")  # owner creates the offer
    assert len(transport.notices) == 1
    # owner-operator refuses every non-owner turn before any work (#1955).
    for body in ("/task_recover", "1"):
        assert (await _turn(bot, body, sender=KID)).text == NON_OWNER_TURN_REFUSED
    assert chat.calls == []
    # Off owner-operator the kid still cannot see or answer the owner's offer.
    bot._settings.execution_profile = "strict-project"
    assert (await _turn(bot, "/task_recover", sender=KID)).text == OWNER_ONLY_COMMAND
    assert len(transport.notices) == 1
    await _turn(bot, "1", sender=KID)  # falls through to an ordinary message for the kid's own conversation
    assert chat.calls and chat.calls[-1]["user_message"] == "1"
    assert (await _session(bot, manager))[OFFER]["token"]  # owner's offer untouched


@pytest.mark.anyio
async def test_failed_turn_is_followed_by_the_offer_after_the_failure_text(tmp_path: Path, room_config: dict[str, Any]) -> None:
    bot, chat, manager, transport = await _danso_bot(tmp_path, state="failed", allowed=False)
    chat.response = ChatResponse(content="❌ Processing failed: boom", success=False, session_id="sid")
    result = await _turn(bot, "do the thing")
    assert result.status == "error"
    assert "boom" in result.text  # the turn's own reply, delivered by the transport
    assert len(transport.notices) == 1 and RECOVERY_TEXT_MENU in transport.notices[0][1]
    assert (await _session(bot, manager))[OFFER]["token"]


@pytest.mark.anyio
async def test_task_resume_dispatches_explicit_resume_and_reports_missing_task(tmp_path: Path, room_config: dict[str, Any]) -> None:
    bot, chat, _manager, transport = await _danso_bot(tmp_path)
    chat.response = ChatResponse(content="continued", session_id="sid")
    result = await _turn(bot, "/task_resume")
    assert chat.calls[0]["user_message"] == TASK_RESUME_CONTROL and chat.calls[0]["resume_task"] is True
    assert result.streamed is False and result.text == "continued"
    fresh, chat2, _m, _t = await _danso_bot(tmp_path / "fresh", stored_session=None)
    assert (await _turn(fresh, "/task_resume")).text.startswith("📭 No paused Danso long task")
    assert chat2.calls == []


@pytest.mark.anyio
async def test_startup_scan_offers_but_never_dispatches(tmp_path: Path, room_config: dict[str, Any]) -> None:
    bot, chat, manager, transport = await _danso_bot(tmp_path)
    await bot._startup_danso_recovery_scan()
    assert len(transport.notices) == 1 and RECOVERY_TEXT_MENU in transport.notices[0][1]
    assert chat.calls == []
    assert (await _session(bot, manager))[OFFER]["token"]
    await bot._startup_danso_recovery_scan()  # unchanged journal: deduplicated
    assert len(transport.notices) == 1


@pytest.mark.anyio
async def test_claude_provider_never_scans_or_offers(tmp_path: Path, room_config: dict[str, Any]) -> None:
    bot, chat, _manager, transport = await _danso_bot(tmp_path)
    bot._settings.agent_provider = "claude"
    await bot._startup_danso_recovery_scan()
    chat.response = ChatResponse(content="❌ failed", success=False, session_id="s2")
    await _turn(bot, "hi")
    assert transport.notices == []


# ---- PR-A2: restart automatic resume runs as a transport self-job

class SelfJobTransport(FakeTransport):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.self_jobs: list[tuple[str, str, str]] = []

    def enqueue_self_job(self, room_id: str, body: str, *, key: str) -> str:
        self.self_jobs.append((room_id, body, key))
        return "$self-" + key


async def _auto_bot(tmp_path: Path, **kw: Any):
    bot, chat, manager, _transport = await _danso_bot(tmp_path, **kw)
    bot._settings.danso_recovery_auto_resume = True
    transport = SelfJobTransport({}, bot.runner)
    bot._transport = transport
    return bot, chat, manager, transport


async def _run_self_job(bot: FakeRoomBot, transport: SelfJobTransport) -> Any:
    room, body, key = transport.self_jobs[-1]
    job = _job(body, room=room, event_id="$self-" + key)
    return await bot.runner.run(job, sink=FakeSink(), session_id=None, room_kind="direct")


@pytest.mark.anyio
async def test_restart_scan_queues_a_self_job_instead_of_dispatching(tmp_path: Path, room_config: dict[str, Any]) -> None:
    bot, chat, manager, transport = await _auto_bot(tmp_path)
    await bot._startup_danso_recovery_scan()
    assert chat.calls == [] and transport.notices == []  # no dispatch, no menu
    assert len(transport.self_jobs) == 1
    room, body, key = transport.self_jobs[0]
    assert room == DM_ROOM and key.startswith("danso-auto-resume:")
    assert '"kind": "danso-auto-resume"' in body
    session = await _session(bot, manager)
    assert session[OFFER]["token"] and "danso_recovery_notified" not in session
    await bot._startup_danso_recovery_scan()  # idempotent key while the job is pending
    assert transport.self_jobs[1][2] == key and chat.calls == []


@pytest.mark.anyio
async def test_self_job_turn_performs_the_automatic_resume_with_the_room_sink(tmp_path: Path, room_config: dict[str, Any]) -> None:
    bot, chat, manager, transport = await _auto_bot(tmp_path)
    await bot._startup_danso_recovery_scan()
    chat.response = ChatResponse(content="resumed", session_id="sid")
    result = await _run_self_job(bot, transport)
    assert result.streamed is True
    assert len(chat.calls) == 1
    call = chat.calls[0]
    assert call["user_message"] == TASK_RESUME_CONTROL and call["resume_task"] is True and call["session_id"] == "sid"
    assert call["dispatch_guard"]()
    session = await _session(bot, manager)
    assert session["danso_recovery_auto_resumed"] == snapshot("paused", True).fingerprint
    assert OFFER not in session
    assert any(AUTO_RESUME_NOTICE.split("{")[0] in text for _room, text in transport.notices)
    assert (DM_ROOM, "resumed") in transport.notices
    # Unchanged journal after the attempt: the next scan offers the menu, never a second self-job.
    await bot._startup_danso_recovery_scan()
    assert len(transport.self_jobs) == 1
    assert any(RECOVERY_TEXT_MENU in text for _room, text in transport.notices)


@pytest.mark.anyio
async def test_self_job_retries_once_after_a_stale_lock_refusal(tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    bot, chat, manager, transport = await _auto_bot(tmp_path)
    bot._settings.danso_recovery_auto_resume_retry_delay_seconds = 5
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
    monkeypatch.setattr("telegram_bot.core.danso_recovery_flow.asyncio.sleep", fake_sleep)
    await bot._startup_danso_recovery_scan()
    failure = ChatResponse(content="❌ Processing failed: session", success=False, session_id="sid", failure_code="danso_session")
    responses = iter([failure, ChatResponse(content="continued", session_id="sid")])

    async def process_message(**kwargs: Any) -> ChatResponse:
        chat.calls.append(kwargs)
        return next(responses)
    chat.process_message = process_message  # type: ignore[method-assign]
    await _run_self_job(bot, transport)
    assert len(chat.calls) == 2 and slept == [5]
    assert (DM_ROOM, "continued") in transport.notices
    assert OFFER not in await _session(bot, manager)


@pytest.mark.anyio
@pytest.mark.parametrize("why", ["not_resumable", "opt_in_off"])
async def test_scan_offers_menu_when_auto_resume_is_not_eligible(tmp_path: Path, room_config: dict[str, Any], why: str) -> None:
    kw = {"state": "pending_provider", "allowed": False} if why == "not_resumable" else {}
    bot, chat, manager, transport = await _auto_bot(tmp_path, **kw)
    if why == "opt_in_off":
        bot._settings.danso_recovery_auto_resume = False
    await bot._startup_danso_recovery_scan()
    assert transport.self_jobs == [] and chat.calls == []
    assert len(transport.notices) == 1 and RECOVERY_TEXT_MENU in transport.notices[0][1]


@pytest.mark.anyio
async def test_foreign_or_malformed_self_jobs_never_dispatch(tmp_path: Path, room_config: dict[str, Any]) -> None:
    bot, chat, manager, transport = await _auto_bot(tmp_path)
    await bot._startup_danso_recovery_scan()
    room, body, key = transport.self_jobs[0]
    kid_job = _job(body, room=room, sender=KID, event_id="$self-" + key)
    from telegram_bot.core.frontend.room_bot import NON_OWNER_TURN_REFUSED

    result = await bot.runner.run(kid_job, sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.text == NON_OWNER_TURN_REFUSED and chat.calls == []  # owner-operator (#1955)
    bot._settings.execution_profile = "strict-project"
    result = await bot.runner.run(kid_job, sink=FakeSink(), session_id=None, room_kind="direct")
    assert result.streamed is True and chat.calls == []
    bot._settings.execution_profile = "owner-operator"
    bad = _job('{"kind":"something-else"}', room=room, event_id="$self-other")
    await bot.runner.run(bad, sink=FakeSink(), session_id=None, room_kind="direct")
    assert chat.calls == []
    assert (await _session(bot, manager))[OFFER]["token"]  # owner's offer still pending


# ---- #3171: post-failure automatic resume inside the failed room turn


async def _failing_then_ok(chat: RecoveryProjectChat, code: str = "danso_compaction") -> None:
    chat.response = ChatResponse(content="❌ Processing failed: compaction", success=False, session_id="sid", failure_code=code)

    async def on_process(kwargs: dict[str, Any]) -> None:
        if len(chat.calls) >= 2:
            chat.response = ChatResponse(content="continued", session_id="sid")

    chat.on_process = on_process


@pytest.mark.anyio
async def test_self_stopped_failure_resumes_in_the_same_turn_when_opted_in(tmp_path: Path, room_config: dict[str, Any]) -> None:
    bot, chat, manager, transport = await _danso_bot(tmp_path, state="ready", allowed=True)
    bot._settings.danso_recovery_auto_resume_on_failure = True
    await _failing_then_ok(chat)
    await _turn(bot, "do the long thing")
    assert len(chat.calls) == 2
    assert chat.calls[1]["user_message"] == TASK_RESUME_CONTROL and chat.calls[1]["resume_task"] is True
    texts = [text for _room, text in transport.notices]
    assert any(text.startswith(AUTO_RESUME_FAILURE_NOTICE.split("(")[0]) and "danso_compaction" in text for text in texts)
    assert all(RECOVERY_TEXT_MENU not in text for text in texts)
    assert any("continued" in text for text in texts)
    assert OFFER not in await _session(bot, manager)


@pytest.mark.anyio
@pytest.mark.parametrize("why", ["opt_in_off", "user_stop", "not_resumable"])
async def test_post_failure_menu_is_kept_when_not_eligible(tmp_path: Path, room_config: dict[str, Any], why: str) -> None:
    bot, chat, manager, transport = await _danso_bot(
        tmp_path, state="pending_provider" if why == "not_resumable" else "ready",
        allowed=why != "not_resumable")
    bot._settings.danso_recovery_auto_resume_on_failure = why != "opt_in_off"
    await _failing_then_ok(chat, "danso_cancelled" if why == "user_stop" else "danso_compaction")
    await _turn(bot, "do the long thing")
    assert len(chat.calls) == 1
    assert len(transport.notices) == 1 and RECOVERY_TEXT_MENU in transport.notices[0][1]
    assert (await _session(bot, manager))[OFFER]["token"]


# ---- #3194: a rate-limited long task resumes after a cooldown, as a self-job

async def _rate_limit_bot(tmp_path: Path):
    bot, chat, manager, _transport = await _danso_bot(tmp_path, state="ready", allowed=True)
    bot._settings.danso_recovery_auto_resume_on_failure = True
    transport = SelfJobTransport({}, bot.runner)
    bot._transport = transport
    message = worker_message(zai={"provider_code": None, "retry_after_seconds": 30})
    chat.response = ChatResponse(
        content="❌ Processing failed: " + message, success=False, error=message,
        session_id="sid", failure_code="danso_provider")

    async def on_process(kwargs: dict[str, Any]) -> None:
        if len(chat.calls) >= 2:
            chat.response = ChatResponse(content="continued", session_id="sid")

    chat.on_process = on_process
    user_id, chat_id, _room = bot._job_identity(_job("x"), "direct")
    return bot, chat, manager, transport, bot._conversation_key(user_id, chat_id)


@pytest.mark.anyio
async def test_rate_limited_failure_resumes_after_the_cooldown_as_a_self_job(
        tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flow, "rate_limit_cooldown_seconds", lambda retry_after: 0.01)
    bot, chat, manager, transport, key = await _rate_limit_bot(tmp_path)
    await _turn(bot, "do the long thing")
    assert len(chat.calls) == 1  # no immediate resume into the same limit
    menus = [text for _room, text in transport.notices if RECOVERY_TEXT_MENU in text]
    assert len(menus) == 1 and "공급자 속도 제한(HTTP 429)" in menus[0]
    await bot._danso_cooldown_resumes()[key]
    assert len(chat.calls) == 1  # the timer never dispatches outside a served turn
    assert len(transport.self_jobs) == 1
    room, body, job_key = transport.self_jobs[0]
    assert room == DM_ROOM and job_key.startswith("danso-auto-resume:rate-limit:")
    assert json.loads(body)["failure_code"] == RATE_LIMIT_FAILURE_CODE
    await _run_self_job(bot, transport)
    assert len(chat.calls) == 2
    assert chat.calls[1]["user_message"] == TASK_RESUME_CONTROL and chat.calls[1]["resume_task"] is True
    texts = [text for _room, text in transport.notices]
    assert any(text.startswith(AUTO_RESUME_FAILURE_NOTICE.split("(")[0]) and RATE_LIMIT_FAILURE_CODE in text
               for text in texts)
    assert any("continued" in text for text in texts)
    assert OFFER not in await _session(bot, manager)


@pytest.mark.anyio
@pytest.mark.parametrize("body", ["/stop", "/new", "1", "something else"])
async def test_a_command_choice_or_message_cancels_the_room_resume(
        tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    monkeypatch.setattr(flow, "rate_limit_cooldown_seconds", lambda retry_after: 30)
    bot, chat, manager, transport, key = await _rate_limit_bot(tmp_path)
    await _turn(bot, "do the long thing")
    task = bot._danso_cooldown_resumes()[key]
    await _turn(bot, body)
    await asyncio.sleep(0)
    assert task.cancelled() and key not in bot._danso_cooldown_resumes()
    assert transport.self_jobs == []
