import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from telegram.error import RetryAfter, TimedOut, NetworkError, BadRequest

from telegram_bot.utils.tg_robust import (
    retry_after_seconds,
    send_with_retry,
    looks_like_connect_timeout,
    looks_like_pool_timeout,
)


def _run(coro):
    return asyncio.run(coro)


class TimeoutDiscriminationTest(unittest.TestCase):
    def test_connect_timeout_via_cause(self):
        class ConnectTimeout(Exception):
            pass

        err = TimedOut()
        err.__cause__ = ConnectTimeout("connection timed out")
        self.assertTrue(looks_like_connect_timeout(err))
        self.assertFalse(looks_like_pool_timeout(err))

    def test_pool_timeout_via_message(self):
        err = TimedOut(
            "Pool timeout: All connections in the connection pool are "
            "occupied. Request was not sent to Telegram."
        )
        self.assertTrue(looks_like_pool_timeout(err))

    def test_generic_timeout_is_neither(self):
        err = TimedOut()
        self.assertFalse(looks_like_connect_timeout(err))
        self.assertFalse(looks_like_pool_timeout(err))


class SendWithRetryTest(unittest.TestCase):
    def setUp(self):
        # Patch sleep so retries don't actually wait.
        self._sleep = patch("telegram_bot.utils.tg_robust.asyncio.sleep", AsyncMock())
        self._sleep.start()

    def tearDown(self):
        self._sleep.stop()

    def test_success_first_try(self):
        calls = {"n": 0}

        async def op():
            calls["n"] += 1
            return "ok"

        self.assertEqual(_run(send_with_retry(op)), "ok")
        self.assertEqual(calls["n"], 1)

    def test_retry_after_then_success(self):
        calls = {"n": 0}

        async def op():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RetryAfter(2)
            return "ok"

        self.assertEqual(_run(send_with_retry(op)), "ok")
        self.assertEqual(calls["n"], 2)

    def test_generic_timeout_not_retried(self):
        calls = {"n": 0}

        async def op():
            calls["n"] += 1
            raise TimedOut()

        with self.assertRaises(TimedOut):
            _run(send_with_retry(op))
        # Must NOT re-send — a generic timeout may have reached Telegram.
        self.assertEqual(calls["n"], 1)

    def test_pool_timeout_retried(self):
        calls = {"n": 0}

        async def op():
            calls["n"] += 1
            if calls["n"] < 2:
                raise TimedOut(
                    "Pool timeout: connection pool occupied. Not sent to Telegram."
                )
            return "ok"

        self.assertEqual(_run(send_with_retry(op)), "ok")
        self.assertEqual(calls["n"], 2)

    def test_bad_request_raises_immediately(self):
        calls = {"n": 0}

        async def op():
            calls["n"] += 1
            raise BadRequest("can't parse entities")

        with self.assertRaises(BadRequest):
            _run(send_with_retry(op))
        self.assertEqual(calls["n"], 1)

    def test_network_error_exhausts_attempts(self):
        calls = {"n": 0}

        async def op():
            calls["n"] += 1
            raise NetworkError("boom")

        with self.assertRaises(NetworkError):
            _run(send_with_retry(op, max_attempts=3))
        self.assertEqual(calls["n"], 3)


class _TimedeltaRetryAfter(RetryAfter):
    """A RetryAfter whose retry_after is a timedelta, as under PTB_TIMEDELTA."""

    def __init__(self, seconds: float):
        # Set first: RetryAfter.__init__ reads retry_after for its message.
        self._td = __import__("datetime").timedelta(seconds=seconds)
        super().__init__(int(seconds))

    @property
    def retry_after(self):  # type: ignore[override]
        return self._td


class _FloodWorded(Exception):
    """A non-PTB error carrying retry_after, handled by the generic branch."""

    def __init__(self, retry_after):
        super().__init__("Too Many Requests: retry after")
        self.retry_after = retry_after


class RetryAfterShapesTest(unittest.TestCase):
    """#2969: both RetryAfter.retry_after shapes wait instead of raising."""

    def setUp(self):
        self._sleep_mock = AsyncMock()
        self._sleep = patch("telegram_bot.utils.tg_robust.asyncio.sleep", self._sleep_mock)
        self._sleep.start()

    def tearDown(self):
        self._sleep.stop()

    def _first_fails_with(self, error):
        calls = {"n": 0}

        async def op():
            calls["n"] += 1
            if calls["n"] == 1:
                raise error
            return "ok"

        return _run(send_with_retry(op)), calls["n"]

    def test_timedelta_retry_after_waits_its_seconds(self):
        self.assertEqual(self._first_fails_with(_TimedeltaRetryAfter(3)), ("ok", 2))
        self._sleep_mock.assert_awaited_once_with(3.0)

    def test_zero_timedelta_keeps_the_one_second_default(self):
        self.assertEqual(self._first_fails_with(_TimedeltaRetryAfter(0)), ("ok", 2))
        self._sleep_mock.assert_awaited_once_with(1.0)

    def test_int_retry_after_unchanged(self):
        self.assertEqual(self._first_fails_with(RetryAfter(2)), ("ok", 2))
        self._sleep_mock.assert_awaited_once_with(2.0)

    def test_generic_branch_timedelta_waits_its_seconds(self):
        td = __import__("datetime").timedelta(seconds=4)
        self.assertEqual(self._first_fails_with(_FloodWorded(td)), ("ok", 2))
        self._sleep_mock.assert_awaited_once_with(4.0)

    def test_generic_branch_unparsable_value_waits_one_second(self):
        self.assertEqual(self._first_fails_with(_FloodWorded("soon")), ("ok", 2))
        self._sleep_mock.assert_awaited_once_with(1.0)

    def test_retry_after_seconds_helper(self):
        td = __import__("datetime").timedelta
        self.assertIsNone(retry_after_seconds(None))
        self.assertIsNone(retry_after_seconds("soon"))
        self.assertEqual(retry_after_seconds(5), 5.0)
        self.assertEqual(retry_after_seconds("2.5"), 2.5)
        self.assertEqual(retry_after_seconds(td(milliseconds=1500)), 1.5)


if __name__ == "__main__":
    unittest.main()
