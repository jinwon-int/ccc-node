"""Overlapping recovery offers for one conversation send one menu (#3331)."""
import asyncio

import pytest

from telegram_bot.core.bot_danso_recovery import NOTIFIED, OFFER
from test_danso_recovery import callback, setup_bot, snapshot

KEY = '7:9'


@pytest.fixture
def anyio_backend():
    return 'asyncio'


def hold_first_send(bot, *, fail=False):
    """Park the first menu inside ``send_message``; later ones go straight out."""
    sending, release = asyncio.Event(), asyncio.Event()

    async def send(*args, **kwargs):
        if sending.is_set():
            return
        sending.set()
        await release.wait()
        if fail:
            raise RuntimeError('synthetic')

    bot.application.bot.send_message.side_effect = send
    return sending, release


def signal_inspection(handler):
    """An event set once the next offer has read the session and inspected its journal."""
    inspected = asyncio.Event()

    async def inspect(*args, **kwargs):
        inspected.set()
        return snapshot()

    handler.inspect_danso_recovery.side_effect = inspect
    return inspected


async def overlap(bot, handler, *, fail=False, **second):
    """The second offer reads the session after the first saved OFFER and before it wrote NOTIFIED."""
    sending, release = hold_first_send(bot, fail=fail)
    first = asyncio.create_task(bot._offer_danso_recovery(KEY, 7, 9))
    await sending.wait()
    inspected = signal_inspection(handler)
    other = asyncio.create_task(bot._offer_danso_recovery(KEY, 7, 9, **second))
    await inspected.wait()
    release.set()
    return await asyncio.wait_for(asyncio.gather(first, other), 10)


@pytest.mark.anyio
async def test_offer_during_an_unfinished_send_does_not_send_a_second_menu(tmp_path):
    bot, manager, handler = await setup_bot(tmp_path)
    bot._config.danso_recovery_text_mode = False
    assert await overlap(bot, handler) == [True, False]
    assert bot.application.bot.send_message.await_count == 1
    # The buttons of the menu that went out are the ones the store accepts.
    markup = bot.application.bot.send_message.await_args.kwargs['reply_markup']
    token = (await manager.get_session(KEY))[OFFER]['token']
    assert token in markup.inline_keyboard[0][0].callback_data
    update, data = callback(token)
    await bot._handle_danso_recovery(update, data)
    handler.process_message.assert_awaited_once()


@pytest.mark.anyio
async def test_offer_waiting_on_a_failed_send_still_sends_the_menu(tmp_path):
    bot, manager, handler = await setup_bot(tmp_path)
    assert await overlap(bot, handler, fail=True) == [False, True]
    assert bot.application.bot.send_message.await_count == 2
    assert (await manager.get_session(KEY))[NOTIFIED] == snapshot().fingerprint


@pytest.mark.anyio
async def test_failed_menu_is_offered_again_later(tmp_path):
    bot, manager, handler = await setup_bot(tmp_path)
    bot.application.bot.send_message.side_effect = RuntimeError('synthetic')
    assert not await bot._offer_danso_recovery(KEY, 7, 9)
    assert NOTIFIED not in await manager.get_session(KEY)
    bot.application.bot.send_message.side_effect = None
    assert await bot._offer_danso_recovery(KEY, 7, 9)
    assert not await bot._offer_danso_recovery(KEY, 7, 9)
    assert bot.application.bot.send_message.await_count == 2


@pytest.mark.anyio
async def test_forced_offer_during_a_send_still_sends_its_own_menu(tmp_path):
    bot, manager, handler = await setup_bot(tmp_path)
    assert await overlap(bot, handler, force=True) == [True, True]
    assert bot.application.bot.send_message.await_count == 2


@pytest.mark.anyio
async def test_forced_offers_that_read_the_same_session_send_one_menu(tmp_path):
    bot, manager, handler = await setup_bot(tmp_path)
    both = asyncio.Barrier(2)

    async def inspect(*args, **kwargs):
        await both.wait()
        return snapshot()

    handler.inspect_danso_recovery.side_effect = inspect
    results = await asyncio.wait_for(asyncio.gather(
        *(bot._offer_danso_recovery(KEY, 7, 9, force=True) for _ in range(2))), 10)
    assert sorted(results) == [False, True]
    assert bot.application.bot.send_message.await_count == 1


@pytest.mark.anyio
async def test_a_slow_send_does_not_block_another_conversation(tmp_path):
    bot, manager, handler = await setup_bot(tmp_path)
    await manager.patch_session('7:10', updates={'provider': 'danso', 'session_id': 'sid2'})
    sending, release = hold_first_send(bot)
    first = asyncio.create_task(bot._offer_danso_recovery(KEY, 7, 9))
    await sending.wait()
    assert await asyncio.wait_for(bot._offer_danso_recovery('7:10', 7, 10), 10)
    assert not first.done()
    release.set()
    assert await first


@pytest.mark.anyio
async def test_automatic_resume_whose_turn_fails_can_offer_the_menu_from_inside(tmp_path):
    """The resumed turn runs inside the offer call; its own failure offer must not wait for it."""
    bot, manager, handler = await setup_bot(tmp_path, 'paused', True)
    bot._config.danso_recovery_auto_resume = True

    async def failing_turn(*args, **kwargs):
        assert await bot._offer_danso_recovery(KEY, 7, 9, force=True, failure_code='')
        return handler.process_message.return_value

    handler.process_message.side_effect = failing_turn
    assert await asyncio.wait_for(bot._offer_danso_recovery(KEY, 7, 9, auto=True), 10)
    handler.process_message.assert_awaited_once()
    assert '/task_recover' in bot.application.bot.send_message.await_args.kwargs['text']  # the menu came last
