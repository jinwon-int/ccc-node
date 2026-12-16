"""#3194: a provider rate limit resumes a Danso long task after a cooldown.

A provider HTTP 429 that Danso already retried (danso #67 B) and that carries
no quota-exhaustion code is a short-term limit: with the #3171 opt-in on, the
post-failure offer shows the menu with a scheduled time and resumes through the
same explicit /task_resume path after a cooldown. Quota codes, other provider
failures, the opt-in off and the consecutive limit keep the plain menu; a
choice, /stop, /new or a new message cancels the timer.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from telegram_bot.core import danso_recovery_flow as flow
from telegram_bot.core.bot_danso_recovery import OFFER
from telegram_bot.core.danso_recovery_flow import (
    AUTO_RESUME_FAILURE_LIMIT, AUTO_RESUME_FAILURE_NOTICE, RATE_LIMIT_FAILURE_CODE,
    rate_limit_cooldown_seconds)
from telegram_bot.core.danso_worker import TASK_RESUME_CONTROL, _failure, provider_rate_limit_retry_after
from test_danso_recovery import setup_bot
from test_danso_recovery_auto_resume import assert_last_is_menu, sent_texts

NOTICE_PREFIX = AUTO_RESUME_FAILURE_NOTICE.split('(')[0]
KEY = '7:9'


def worker_message(status=429, zai=None, category='provider', code=3):
    """The failure message the bridge's own formatter builds from Danso's records."""
    primary = {'version': 1, 'reason': 'http_status', 'http_status': status}
    text = ('DANSO_ERROR=' + json.dumps({'version': 1, 'category': category, 'exit_code': code})
            + '\nDANSO_PROVIDER=' + json.dumps(primary))
    if zai is not None:
        text += '\nDANSO_HTTP=' + json.dumps(
            {'version': 1, 'provider': 'zai', 'http_status': status, **zai})
    return _failure(text.encode(), code).message


@pytest.mark.parametrize(('zai', 'expected'), [
    ({'provider_code': None, 'retry_after_seconds': 30}, 30),
    ({'provider_code': 1305, 'retry_after_seconds': 120}, 120),
    ({'provider_code': 1302, 'retry_after_seconds': None}, 0),
    (None, 0),                                                  # 429 without the Z.AI record
    ({'provider_code': 1308, 'retry_after_seconds': 30}, None),  # usage window exhausted
    ({'provider_code': 1310, 'retry_after_seconds': None}, None),
    ({'provider_code': 1113, 'retry_after_seconds': None}, None),  # account action required
])
def test_classifier_reads_the_bridge_formatted_429(zai, expected):
    assert provider_rate_limit_retry_after(worker_message(zai=zai)) == expected


@pytest.mark.parametrize('message', [
    worker_message(status=401), worker_message(status=503), worker_message(status=500),
    worker_message(category='runtime', code=2),
    'reason=http_status, http_status=429.',            # not the worker's own format
    'Provider said: Worker failed: category=provider, exit_code=3, reason=http_status, http_status=429.',
    '', None,
])
def test_classifier_rejects_everything_else(message):
    assert provider_rate_limit_retry_after(message) is None


def test_cooldown_is_a_few_retry_afters_between_five_and_fifteen_minutes():
    assert [rate_limit_cooldown_seconds(v) for v in (None, 0, -5, 30, 75, 100, 500)] == [
        300, 300, 300, 300, 300, 400, 900]


@pytest.fixture
def anyio_backend():
    return 'asyncio'


async def rl_bot(tmp_path, enabled=True, state='ready', allowed=True):
    bot, manager, handler = await setup_bot(tmp_path, state, allowed)
    bot._config.danso_recovery_auto_resume = False  # restart-only opt-in stays independent
    bot._config.danso_recovery_auto_resume_on_failure = enabled
    return bot, manager, handler


def rate_limited(zai=None):
    zai = {'provider_code': None, 'retry_after_seconds': 30} if zai is None else zai
    message = worker_message(zai=zai)
    return SimpleNamespace(success=False, content='❌ Processing failed: ' + message, error=message,
                           session_id='sid', failure_code='danso_provider')


@pytest.mark.anyio
async def test_rate_limit_shows_the_menu_with_its_time_and_schedules_a_resume(tmp_path):
    bot, manager, handler = await rl_bot(tmp_path)
    await bot._offer_danso_recovery_if_failed(rate_limited(), KEY, 7, 9)
    handler.process_message.assert_not_awaited()
    assert_last_is_menu(bot)
    text = sent_texts(bot)[-1]
    assert '공급자 속도 제한(HTTP 429)' in text and '약 5분 뒤(' in text and ' KST)' in text
    assert text.index('공급자 속도 제한') < text.index('번호로 답해')
    task = bot._danso_cooldown_resumes()[KEY]
    assert not task.done()
    assert (await manager.get_session(KEY))[OFFER]['token']
    bot._cancel_danso_cooldown_resume(KEY)
    await asyncio.sleep(0)
    assert task.cancelled() and bot._danso_cooldown_resumes() == {}


@pytest.mark.anyio
async def test_cooldown_resumes_through_the_explicit_path(tmp_path, monkeypatch):
    monkeypatch.setattr(flow, 'rate_limit_cooldown_seconds', lambda retry_after: 0.01)
    bot, manager, handler = await rl_bot(tmp_path)
    await bot._offer_danso_recovery_if_failed(rate_limited(), KEY, 7, 9)
    await bot._danso_cooldown_resumes()[KEY]
    handler.process_message.assert_awaited_once()
    kwargs = handler.process_message.call_args.kwargs
    assert kwargs['user_message'] == TASK_RESUME_CONTROL
    assert kwargs['resume_task'] is True and kwargs['session_id'] == 'sid'
    notices = [t for t in sent_texts(bot) if t.startswith(NOTICE_PREFIX)]
    assert len(notices) == 1
    notice = notices[0]
    assert RATE_LIMIT_FAILURE_CODE in notice and f'1/{AUTO_RESUME_FAILURE_LIMIT}' in notice
    assert OFFER not in await manager.get_session(KEY)
    assert bot._danso_cooldown_resumes() == {}
    assert bot._danso_failure_auto_resumes() == {}  # the resumed turn succeeded


@pytest.mark.anyio
@pytest.mark.parametrize('why', ['stop_or_new', 'answered', 'new_message'])
async def test_anything_first_cancels_the_resume(tmp_path, monkeypatch, why):
    monkeypatch.setattr(flow, 'rate_limit_cooldown_seconds', lambda retry_after: 0.05)
    bot, manager, handler = await rl_bot(tmp_path)
    await bot._offer_danso_recovery_if_failed(rate_limited(), KEY, 7, 9)
    task = bot._danso_cooldown_resumes()[KEY]
    if why == 'stop_or_new':
        bot._cancel_danso_cooldown_resume(KEY)  # what /stop and /new call
    elif why == 'answered':
        await manager.patch_session(KEY, remove_fields={OFFER})  # the one-shot claim
    else:
        bot._bump_task_resume_generation(KEY)  # what every new Telegram turn does
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)
    handler.process_message.assert_not_awaited()
    assert bot._danso_cooldown_resumes() == {}


@pytest.mark.anyio
@pytest.mark.parametrize('case', ['quota_code', 'opt_in_off', 'limit_reached', 'not_resumable'])
async def test_plain_menu_without_a_timer(tmp_path, case):
    bot, manager, handler = await rl_bot(
        tmp_path, enabled=case != 'opt_in_off',
        state='pending_provider' if case == 'not_resumable' else 'ready',
        allowed=case != 'not_resumable')
    if case == 'limit_reached':
        bot._danso_failure_auto_resumes()[KEY] = AUTO_RESUME_FAILURE_LIMIT
    response = rate_limited({'provider_code': 1308, 'retry_after_seconds': 30}) if case == 'quota_code' \
        else rate_limited()
    await bot._offer_danso_recovery_if_failed(response, KEY, 7, 9)
    handler.process_message.assert_not_awaited()
    assert_last_is_menu(bot)
    assert '공급자 속도 제한' not in sent_texts(bot)[-1]
    assert bot._danso_cooldown_resumes() == {}


@pytest.mark.anyio
async def test_a_later_failure_replaces_the_pending_timer(tmp_path):
    bot, manager, handler = await rl_bot(tmp_path)
    await bot._offer_danso_recovery_if_failed(rate_limited(), KEY, 7, 9)
    first = bot._danso_cooldown_resumes()[KEY]
    await bot._offer_danso_recovery_if_failed(
        SimpleNamespace(success=False, content='x', session_id='sid', failure_code='danso_runtime'), KEY, 7, 9)
    await asyncio.sleep(0)
    assert first.cancelled() and bot._danso_cooldown_resumes() == {}
    handler.process_message.assert_not_awaited()
