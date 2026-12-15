"""#3171: opt-in automatic resume right after a self-stopped Danso failure.

Only `danso_compaction` / `danso_timeout` / `danso_provider_timeout` with a
re-read ready/paused + resume_allowed journal resume through the explicit
/task_resume path; one attempt per journal fingerprint, at most
AUTO_RESUME_FAILURE_LIMIT in a row without a successful turn. Everything else
keeps the menu.
"""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from telegram_bot.core.bot_danso_recovery import OFFER
from telegram_bot.core.danso_recovery_flow import (
    AUTO_RESUME_FAILURE_CODES, AUTO_RESUME_FAILURE_LIMIT, AUTO_RESUME_FAILURE_NOTICE)
from telegram_bot.core.danso_worker import TASK_RESUME_CONTROL
from test_danso_recovery import setup_bot, snapshot
from test_danso_recovery_auto_resume import assert_last_is_menu, assert_no_menu_sends, sent_texts

pytestmark = pytest.mark.anyio

NOTICE_PREFIX = AUTO_RESUME_FAILURE_NOTICE.split('(')[0]


@pytest.fixture
def anyio_backend():
    return 'asyncio'


async def failure_bot(tmp_path, state='ready', allowed=True, enabled=True):
    bot, manager, handler = await setup_bot(tmp_path, state, allowed)
    bot._config.danso_recovery_auto_resume = False  # restart-only opt-in stays independent
    bot._config.danso_recovery_auto_resume_on_failure = enabled
    return bot, manager, handler


def failed(code='danso_compaction'):
    return SimpleNamespace(success=False, content='❌ Processing failed', session_id='sid', failure_code=code)


def ok():
    return SimpleNamespace(success=True, content='done', session_id='sid')


def moving_journal(handler, state='ready'):
    """Each resume appends to the journal: the fingerprint follows the dispatch count."""
    base = snapshot(state, True)

    async def inspect(*args, **kwargs):
        return replace(base, fingerprint=str(handler.process_message.await_count % 10) * 64)
    handler.inspect_danso_recovery = AsyncMock(side_effect=inspect)


@pytest.mark.parametrize('code', sorted(AUTO_RESUME_FAILURE_CODES))
@pytest.mark.parametrize('state', ['ready', 'paused'])
async def test_self_stopped_failure_resumes_through_explicit_path(tmp_path, code, state):
    bot, manager, handler = await failure_bot(tmp_path, state)
    await bot._offer_danso_recovery_if_failed(failed(code), '7:9', 7, 9)
    handler.process_message.assert_awaited_once()
    kwargs = handler.process_message.call_args.kwargs
    assert kwargs['user_message'] == TASK_RESUME_CONTROL
    assert kwargs['resume_task'] is True and kwargs['new_session'] is False and kwargs['session_id'] == 'sid'
    texts = sent_texts(bot)
    assert texts[0].startswith(NOTICE_PREFIX)
    assert code in texts[0] and state in texts[0] and f'1/{AUTO_RESUME_FAILURE_LIMIT}' in texts[0]
    assert 'Fix the test' in texts[0]
    assert_no_menu_sends(bot)
    assert OFFER not in await manager.get_session('7:9')  # one-shot claim consumed
    assert bot._danso_failure_auto_resumes() == {}  # the resumed turn succeeded


async def test_opt_in_off_keeps_menu(tmp_path):
    bot, manager, handler = await failure_bot(tmp_path, enabled=False)
    await bot._offer_danso_recovery_if_failed(failed(), '7:9', 7, 9)
    handler.process_message.assert_not_awaited()
    assert_last_is_menu(bot)
    assert (await manager.get_session('7:9'))[OFFER]['token']


async def test_restart_only_opt_in_does_not_enable_post_failure_resume(tmp_path):
    bot, manager, handler = await failure_bot(tmp_path, enabled=False)
    bot._config.danso_recovery_auto_resume = True
    await bot._offer_danso_recovery_if_failed(failed(), '7:9', 7, 9)
    handler.process_message.assert_not_awaited()
    assert_last_is_menu(bot)


@pytest.mark.parametrize('code', [
    'danso_cancelled',      # user /stop
    'danso_task_paused',    # cooperative /task_pause
    'danso_session', 'danso_provider', 'danso_request_budget', 'danso_runtime', None,
])
async def test_user_stops_pauses_and_other_failures_keep_menu(tmp_path, code):
    bot, manager, handler = await failure_bot(tmp_path)
    await bot._offer_danso_recovery_if_failed(failed(code), '7:9', 7, 9)
    handler.process_message.assert_not_awaited()
    assert_last_is_menu(bot)


async def test_failure_without_code_attribute_keeps_menu(tmp_path):
    bot, manager, handler = await failure_bot(tmp_path)
    await bot._offer_danso_recovery_if_failed(SimpleNamespace(success=False), '7:9', 7, 9)
    handler.process_message.assert_not_awaited()
    assert_last_is_menu(bot)


@pytest.mark.parametrize(('state', 'allowed'), [
    ('ready', False), ('paused', False), ('pending_provider', False),
    ('pending_tools', False), ('final_pending', False), ('failed', False), ('blocked', False),
])
async def test_non_resumable_journal_keeps_menu(tmp_path, state, allowed):
    bot, manager, handler = await failure_bot(tmp_path, state, allowed)
    await bot._offer_danso_recovery_if_failed(failed(), '7:9', 7, 9)
    handler.process_message.assert_not_awaited()
    assert_last_is_menu(bot)


async def test_unchanged_journal_after_failed_resume_falls_back_to_menu(tmp_path):
    bot, manager, handler = await failure_bot(tmp_path)
    handler.process_message.return_value = failed()
    await bot._offer_danso_recovery_if_failed(failed(), '7:9', 7, 9)
    # Byte-identical journal: no second automatic attempt for the same fingerprint.
    handler.process_message.assert_awaited_once()
    assert_last_is_menu(bot)
    assert (await manager.get_session('7:9'))[OFFER]['token']


async def test_consecutive_automatic_resumes_stop_at_the_limit(tmp_path):
    bot, manager, handler = await failure_bot(tmp_path)
    moving_journal(handler)
    handler.process_message.return_value = failed()
    await bot._offer_danso_recovery_if_failed(failed(), '7:9', 7, 9)
    assert handler.process_message.await_count == AUTO_RESUME_FAILURE_LIMIT
    notices = [t for t in sent_texts(bot) if t.startswith(NOTICE_PREFIX)]
    assert [n.split('회')[0].rsplit('(', 1)[-1] for n in notices] == [
        f'{i}/{AUTO_RESUME_FAILURE_LIMIT}' for i in range(1, AUTO_RESUME_FAILURE_LIMIT + 1)]
    assert_last_is_menu(bot)
    assert (await manager.get_session('7:9'))[OFFER]['token']


async def test_successful_turn_resets_the_consecutive_count(tmp_path):
    bot, manager, handler = await failure_bot(tmp_path)
    moving_journal(handler)
    bot._danso_failure_auto_resumes()['7:9'] = AUTO_RESUME_FAILURE_LIMIT
    await bot._offer_danso_recovery_if_failed(failed(), '7:9', 7, 9)
    handler.process_message.assert_not_awaited()  # limit reached: menu
    assert_last_is_menu(bot)
    await bot._offer_danso_recovery_if_failed(ok(), '7:9', 7, 9)  # a later successful turn
    assert bot._danso_failure_auto_resumes() == {}
    handler.process_message.return_value = ok()
    await bot._offer_danso_recovery_if_failed(failed(), '7:9', 7, 9)
    handler.process_message.assert_awaited_once()
    assert f'1/{AUTO_RESUME_FAILURE_LIMIT}' in [t for t in sent_texts(bot) if t.startswith(NOTICE_PREFIX)][-1]


async def test_notice_failure_never_resumes_silently(tmp_path):
    bot, manager, handler = await failure_bot(tmp_path)
    bot.application.bot.send_message = AsyncMock(side_effect=RuntimeError('synthetic'))
    await bot._offer_danso_recovery_if_failed(failed(), '7:9', 7, 9)
    handler.process_message.assert_not_awaited()
    assert bot._danso_failure_auto_resumes() == {}


async def test_continue_path_failure_uses_the_same_entry(tmp_path):
    """A user-chosen continue that fails again with a self-stopped code resumes
    automatically when opted in (it used to always re-offer the menu)."""
    from test_danso_recovery import callback
    bot, manager, handler = await failure_bot(tmp_path)
    moving_journal(handler)
    handler.process_message.side_effect = [failed(), ok()]
    assert await bot._offer_danso_recovery('7:9', 7, 9, force=True)  # /task_recover menu
    update, data = callback((await manager.get_session('7:9'))[OFFER]['token'])
    await bot._handle_danso_recovery(update, data)
    assert handler.process_message.await_count == 2
    assert any(t.startswith(NOTICE_PREFIX) for t in sent_texts(bot))
    assert bot._danso_failure_auto_resumes() == {}
