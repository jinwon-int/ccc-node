"""A full Danso session journal and its early notice (#3365)."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from telegram_bot.core.agent_runtime import SessionRequest
from telegram_bot.core.danso_capacity import (
    CAPACITY_MESSAGE, CAPACITY_MID_TURN, JOURNAL_NOTIFIED, SESSION_CAPACITY_CODE, journal_notice,
)
from telegram_bot.core.danso_runtime import build_danso_runtime
from telegram_bot.core.danso_worker import _failure, _unique_object
from telegram_bot.core.project_chat import ProjectChatHandler
from telegram_bot.core.project_chat_types import ChatResponse
from room_frontend_fakes import DM_ROOM, FakeSink, _job
from test_danso_recovery import setup_bot
from test_danso_recovery_auto_resume import assert_no_menu_sends, auto_bot, no_sleep, sent_texts, session_failure
from test_danso_runtime import _settings, configured  # noqa: F401 -- fixture
from test_room_danso_recovery import _danso_bot, _session, _turn, room_config  # noqa: F401 -- fixture

pytestmark = pytest.mark.anyio

LIMIT = 16 * 1024 * 1024
WARN_AT = 12 * 1024 * 1024
NOTICE = '📦 이 대화의 기록이 75% 찼습니다.'


@pytest.fixture
def anyio_backend():
    return 'asyncio'


def session_line(**changes):
    data = {'version': 1, 'reason': 'session_capacity', 'stage': 'turn_start',
            'journal_bytes': LIMIT - 1000, 'limit': LIMIT}
    return 'DANSO_SESSION=' + json.dumps(data | changes)


def journal_line(**changes):
    data = {'version': 1, 'bytes': WARN_AT, 'limit': LIMIT, 'warn_at': WARN_AT, 'warning': True}
    return 'DANSO_JOURNAL=' + json.dumps(data | changes)


def failure(*lines, category='session', code=2):
    error = 'DANSO_ERROR=' + json.dumps({'version': 1, 'category': category, 'exit_code': code})
    return _failure('\n'.join([error, *lines]).encode(), code)


@pytest.mark.parametrize('stage', ['open', 'turn_start', 'next_request', 'response', 'append'])
async def test_full_journal_has_its_own_code_and_plain_message(stage):
    event = failure(session_line(stage=stage), journal_line())
    assert event.code == SESSION_CAPACITY_CODE and not event.retryable
    assert event.message.endswith(CAPACITY_MESSAGE) and '/new' in event.message
    assert event.message.startswith(CAPACITY_MID_TURN) is (stage in {'next_request', 'response', 'append'})


async def test_lines_as_danso_documents_them():
    full = ('DANSO_SESSION={"version":1,"reason":"session_capacity","stage":"turn_start",'
            '"journal_bytes":16777020,"limit":16777216}')
    held = ('DANSO_SESSION={"version":1,"reason":"session_in_use","stage":"open",'
            '"journal_bytes":null,"limit":null}')
    size = 'DANSO_JOURNAL={"version":1,"bytes":12990211,"limit":16777216,"warn_at":12582912,"warning":true}'
    assert failure(full).code == failure(full, code=3).code == SESSION_CAPACITY_CODE
    assert failure(held).code == 'danso_session'
    assert ' 77% ' in journal_notice(size, _unique_object)


@pytest.mark.parametrize('lines', [
    [],  # a Danso without the diagnostic line
    [session_line(reason='session_in_use', stage='open', journal_bytes=None, limit=None)],
    [session_line(reason='session_in_use', stage='open')],
    [session_line(), session_line()],
    [session_line(version=2)],
    [session_line(version=True)],
    [session_line(extra=1)],
    [session_line(stage='elsewhere')],
    [session_line(stage=['open'])],
    [session_line(journal_bytes='16')],
    [session_line(limit=None)],
    [session_line(limit=-1)],
    ['DANSO_SESSION={"version":1,"version":1}'],
    ['DANSO_SESSION=[]'],
    ['DANSO_SESSION=not json'],
    [session_line() + ' ' * 1024],
])
async def test_lock_and_unexpected_lines_keep_the_plain_session_code(lines):
    assert failure(*lines).code == 'danso_session'


async def test_session_line_never_relabels_another_failure():
    assert failure(session_line(), category='provider').code == 'danso_provider'


@pytest.mark.parametrize(('changes', 'percent'), [
    ({}, 75), ({'bytes': LIMIT - 1}, 99), ({'bytes': LIMIT * 2}, 100)])
async def test_early_notice_reports_the_fill(changes, percent):
    assert f' {percent}% ' in journal_notice(journal_line(**changes), _unique_object)


@pytest.mark.parametrize('line', [
    '', journal_line(warning=False), journal_line(warning=1), journal_line(limit=0), journal_line(bytes=-1),
    journal_line(bytes=True), journal_line(version=2), journal_line(extra=1), journal_line() + '\n' + journal_line(),
    'DANSO_JOURNAL={'])
async def test_no_notice_below_the_threshold_or_from_an_unexpected_line(line):
    assert journal_notice(line, _unique_object) is None


def fake_danso(configured, line, *, fail=False):  # noqa: F811
    """Make the fixture CLI also report ``line`` (and optionally fail)."""
    binary = Path(configured.danso_cli_path)
    source = binary.read_text()
    extra = f'print({line!r},file=sys.stderr)\n'
    if fail:
        error = 'DANSO_ERROR=' + json.dumps({'version': 1, 'category': 'session', 'exit_code': 2})
        extra += f'print({error!r},file=sys.stderr)\nsys.exit(2)\n'
    assert source.endswith("print('completed')\n")
    binary.write_text(source.removesuffix("print('completed')\n") + extra + "print('completed')\n")


async def run_turn(configured):  # noqa: F811
    handler = ProjectChatHandler(settings=_settings(Path(configured.danso_workspace), 'danso'),
                                 agent_runtime=build_danso_runtime(configured))
    try:
        return await handler.process_message('hello', 7, 9)
    finally:
        await handler.close()


async def test_notice_travels_beside_the_answer(configured):  # noqa: F811
    fake_danso(configured, journal_line())
    response = await run_turn(configured)
    assert response.success and response.content == 'completed'
    assert response.session_notice.startswith(NOTICE)


async def test_turn_below_the_threshold_has_no_notice(configured):  # noqa: F811
    fake_danso(configured, journal_line(bytes=10, warning=False))
    response = await run_turn(configured)
    assert response.success and response.session_notice is None


async def test_full_journal_reaches_the_user_in_plain_words(configured):  # noqa: F811
    fake_danso(configured, session_line(), fail=True)
    response = await run_turn(configured)
    assert not response.success and response.content == '📦 ' + CAPACITY_MESSAGE
    assert response.failure_code == response.failure_class == SESSION_CAPACITY_CODE
    session = await build_danso_runtime(configured).start_or_resume(
        SessionRequest(working_directory=str(configured.danso_workspace)))
    assert [e.code async for e in session.send_turn('again')] == [SESSION_CAPACITY_CODE]


def answered(sid='sid', notice=NOTICE):
    return ChatResponse(content='done', session_id=sid, session_notice=notice)


@pytest.mark.parametrize('long_task', [True, False])
async def test_notice_is_sent_once_per_session(tmp_path, long_task):
    bot, manager, _ = await setup_bot(tmp_path)
    bot._config.danso_long_task_enabled = long_task
    for _turn_number in range(2):
        await bot._offer_danso_recovery_if_failed(answered(), '7:9', 7, 9)
    assert sent_texts(bot) == [NOTICE]
    assert (await manager.get_session('7:9'))[JOURNAL_NOTIFIED] == 'sid'
    await manager.patch_session('7:9', updates={'session_id': 'next'})
    await bot._offer_danso_recovery_if_failed(answered('next'), '7:9', 7, 9)
    assert sent_texts(bot) == [NOTICE, NOTICE]


async def test_failed_delivery_is_tried_again_next_turn(tmp_path):
    bot, manager, _ = await setup_bot(tmp_path)
    send = bot.application.bot.send_message
    send.side_effect = RuntimeError('synthetic')
    await bot._offer_danso_recovery_if_failed(answered(), '7:9', 7, 9)
    assert JOURNAL_NOTIFIED not in await manager.get_session('7:9')
    send.side_effect = None
    await bot._offer_danso_recovery_if_failed(answered(), '7:9', 7, 9)
    assert (await manager.get_session('7:9'))[JOURNAL_NOTIFIED] == 'sid'


@pytest.mark.parametrize('response', [answered(notice=None), answered('replaced')])
async def test_nothing_is_sent_without_a_notice_or_for_a_replaced_session(tmp_path, response):
    bot, _, _ = await setup_bot(tmp_path)
    await bot._offer_danso_recovery_if_failed(response, '7:9', 7, 9)
    assert sent_texts(bot) == []


async def test_full_journal_offers_no_menu_and_no_automatic_resume(tmp_path):
    bot, _, handler = await auto_bot(tmp_path, 'paused', True)
    bot._config.danso_recovery_auto_resume_on_failure = True
    await bot._offer_danso_recovery_if_failed(session_failure(SESSION_CAPACITY_CODE), '7:9', 7, 9)
    assert sent_texts(bot) == []
    handler.process_message.assert_not_awaited()


async def test_full_journal_is_not_retried_like_a_held_lock(tmp_path, monkeypatch):
    bot, _, handler = await auto_bot(tmp_path, 'paused', True)
    slept = no_sleep(bot, monkeypatch)
    handler.process_message = AsyncMock(return_value=session_failure(SESSION_CAPACITY_CODE))
    await bot._recover_danso_tasks(bot.application)
    assert handler.process_message.await_count == 1 and slept == []
    assert_no_menu_sends(bot)


async def test_room_sends_the_notice_beside_the_answer_once(tmp_path, room_config):  # noqa: F811
    bot, chat, manager, transport = await _danso_bot(tmp_path)
    chat.response = answered()
    for _turn_number in range(2):
        assert (await _turn(bot, 'hello')).text == 'done'
    assert transport.notices == [(DM_ROOM, NOTICE)]
    assert (await _session(bot, manager))[JOURNAL_NOTIFIED] == 'sid'


async def test_room_full_journal_is_neither_a_menu_nor_an_agent_fault(tmp_path, room_config, monkeypatch):  # noqa: F811
    from telegram_bot.core.frontend import room_bot
    calls = []
    monkeypatch.setattr(room_bot, 'health_reporter', SimpleNamespace(
        record_agent_error=lambda *a, **k: calls.append(a), record_agent_ok=lambda *a, **k: calls.append(a)))
    bot, chat, _, transport = await _danso_bot(tmp_path)
    bot._health_active = True
    chat.response = ChatResponse(content='📦 ' + CAPACITY_MESSAGE, success=False, session_id='sid',
                                 failure_class=SESSION_CAPACITY_CODE, failure_code=SESSION_CAPACITY_CODE)
    result = await bot.runner.run(_job('hello'), sink=FakeSink(), session_id=None, room_kind='direct')
    assert CAPACITY_MESSAGE in result.text
    assert transport.notices == [] and calls == []
