#!/usr/bin/env python3
"""Direct unit tests for agent_cron_lib (pure schedule + retry helpers).

Run standalone: python3 scripts/agent_cron_lib_test.py
These exercise the deterministic cron/retry math that previously lived inline in
agent_cron.py and had only indirect CLI-level coverage via agent-cron.test.sh.
"""

import importlib.util
import os
import random
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import agent_cron_lib as lib

HERE = os.path.dirname(os.path.abspath(__file__))


def _dt(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)


class ParseDtTest(unittest.TestCase):
    def test_none_and_empty(self):
        self.assertIsNone(lib.parse_dt(None))
        self.assertIsNone(lib.parse_dt(''))

    def test_z_suffix_normalized_to_utc(self):
        self.assertEqual(lib.parse_dt('2026-06-28T10:30:45Z'), _dt(2026, 6, 28, 10, 30))

    def test_naive_assumed_utc_and_truncates_seconds(self):
        self.assertEqual(lib.parse_dt('2026-06-28T10:30:45'), _dt(2026, 6, 28, 10, 30))

    def test_offset_converted_to_utc(self):
        self.assertEqual(lib.parse_dt('2026-06-28T12:30:00+02:00'), _dt(2026, 6, 28, 10, 30))

    def test_non_string_raises(self):
        with self.assertRaises(ValueError):
            lib.parse_dt(12345)

    def test_invalid_raises(self):
        with self.assertRaises(ValueError):
            lib.parse_dt('not-a-date')


class ExpandFieldTest(unittest.TestCase):
    def test_star(self):
        self.assertEqual(lib.expand_field('*', 0, 3), {0, 1, 2, 3})

    def test_step(self):
        self.assertEqual(lib.expand_field('*/15', 0, 59), {0, 15, 30, 45})

    def test_list(self):
        self.assertEqual(lib.expand_field('1,3,5', 0, 10), {1, 3, 5})

    def test_out_of_range_raises(self):
        with self.assertRaises(ValueError):
            lib.expand_field('99', 0, 59)

    def test_zero_step_raises(self):
        with self.assertRaises(ValueError):
            lib.expand_field('*/0', 0, 59)

    def test_range(self):
        self.assertEqual(lib.expand_field('1-5', 0, 7), {1, 2, 3, 4, 5})

    def test_range_with_step(self):
        self.assertEqual(lib.expand_field('9-17/4', 0, 23), {9, 13, 17})

    def test_range_mixed_with_list(self):
        self.assertEqual(lib.expand_field('1-3,7', 0, 10), {1, 2, 3, 7})

    def test_bare_value_with_step_runs_to_max(self):
        # Vixie semantics: `N/S` counts up from N to the field maximum.
        self.assertEqual(lib.expand_field('50/5', 0, 59), {50, 55})

    def test_inverted_range_raises(self):
        with self.assertRaises(ValueError):
            lib.expand_field('5-1', 0, 7)

    def test_range_out_of_bounds_raises(self):
        with self.assertRaises(ValueError):
            lib.expand_field('20-30', 0, 23)


class ParseScheduleTest(unittest.TestCase):
    def test_shorthand_daily(self):
        spec = lib.parse_schedule('@daily')
        self.assertEqual(spec['minute'], {0})
        self.assertEqual(spec['hour'], {0})
        self.assertEqual(spec['expr'], '0 0 * * *')

    def test_five_field(self):
        spec = lib.parse_schedule('30 9 * * 1')
        self.assertEqual(spec['minute'], {30})
        self.assertEqual(spec['hour'], {9})
        self.assertEqual(spec['dow'], {1})

    def test_weekday_range(self):
        # `0 9 * * 1-5` (weekdays at 09:00) is the most common cron shape and
        # was rejected as an unsupported field before ranges were accepted.
        spec = lib.parse_schedule('0 9 * * 1-5')
        self.assertEqual(spec['dow'], {1, 2, 3, 4, 5})
        self.assertFalse(spec['dow_any'])
        self.assertTrue(spec['dom_any'])
        self.assertTrue(lib.cron_matches(_dt(2026, 9, 4, 9, 0), spec))   # Friday
        self.assertFalse(lib.cron_matches(_dt(2026, 9, 5, 9, 0), spec))  # Saturday

    def test_business_hours_range_with_step(self):
        spec = lib.parse_schedule('*/30 9-17 * * *')
        self.assertEqual(spec['minute'], {0, 30})
        self.assertEqual(spec['hour'], set(range(9, 18)))
        self.assertTrue(lib.cron_matches(_dt(2026, 9, 4, 17, 30), spec))
        self.assertFalse(lib.cron_matches(_dt(2026, 9, 4, 18, 30), spec))

    def test_inverted_range_rejected(self):
        with self.assertRaises(ValueError):
            lib.parse_schedule('0 9 * * 5-1')

    def test_named_day_still_rejected(self):
        # Alphabetic names (MON/JAN) remain unsupported; the error must stay
        # explicit rather than silently matching nothing.
        with self.assertRaises(ValueError):
            lib.parse_schedule('0 9 * * MON')

    def test_reboot_rejected(self):
        with self.assertRaises(ValueError):
            lib.parse_schedule('@reboot')

    def test_wrong_field_count(self):
        with self.assertRaises(ValueError):
            lib.parse_schedule('* * *')

    def test_bad_field(self):
        with self.assertRaises(ValueError):
            lib.parse_schedule('60 * * * x')


class CronMatchesTest(unittest.TestCase):
    def test_minute_hour_match(self):
        spec = lib.parse_schedule('30 9 * * *')
        self.assertTrue(lib.cron_matches(_dt(2026, 6, 28, 9, 30), spec))
        self.assertFalse(lib.cron_matches(_dt(2026, 6, 28, 9, 31), spec))

    def test_sunday_zero_or_seven(self):
        # 2026-06-28 is a Sunday.
        spec7 = lib.parse_schedule('0 0 * * 7')
        spec0 = lib.parse_schedule('0 0 * * 0')
        self.assertTrue(lib.cron_matches(_dt(2026, 6, 28, 0, 0), spec7))
        self.assertTrue(lib.cron_matches(_dt(2026, 6, 28, 0, 0), spec0))

    def test_dom_or_dow_when_both_restricted(self):
        # Either field may match when both DOM and DOW are restricted.
        spec = lib.parse_schedule('0 0 1 * 1')  # 1st of month OR Monday
        self.assertTrue(lib.cron_matches(_dt(2026, 6, 1, 0, 0), spec))   # 1st (Monday too)
        self.assertTrue(lib.cron_matches(_dt(2026, 6, 8, 0, 0), spec))   # Monday, not 1st
        self.assertTrue(lib.cron_matches(_dt(2026, 6, 15, 0, 0), spec))  # Monday
        self.assertFalse(lib.cron_matches(_dt(2026, 6, 9, 0, 0), spec))  # Tuesday, not 1st


class OccurrenceTest(unittest.TestCase):
    def test_next_occurrence_hourly(self):
        spec = lib.parse_schedule('0 * * * *')
        nxt = lib.next_occurrence(spec, _dt(2026, 6, 28, 9, 15))
        self.assertEqual(nxt, _dt(2026, 6, 28, 10, 0))

    def test_iter_occurrences_inclusive_window(self):
        spec = lib.parse_schedule('0 * * * *')
        out, truncated = lib.iter_occurrences(
            spec, _dt(2026, 6, 28, 8, 30), _dt(2026, 6, 28, 11, 0)
        )
        self.assertEqual(out, [_dt(2026, 6, 28, 9, 0), _dt(2026, 6, 28, 10, 0), _dt(2026, 6, 28, 11, 0)])
        self.assertFalse(truncated)

    def test_iter_occurrences_cap_truncates(self):
        spec = lib.parse_schedule('* * * * *')  # every minute
        out, truncated = lib.iter_occurrences(
            spec, _dt(2026, 6, 28, 0, 0), _dt(2026, 6, 28, 1, 0), cap=5
        )
        self.assertEqual(len(out), 5)
        self.assertTrue(truncated)


class LatestWindowOnTruncationTest(unittest.TestCase):
    """#2119: a truncated scan must keep the NEWEST windows, not the oldest."""

    AT = _dt(2026, 10, 2, 11, 3)

    def test_new_cron_step_task_is_due_at_its_latest_window(self):
        for expr, minutes in (('*/5 * * * *', 5), ('*/15 * * * *', 15)):
            for tz in ('UTC', 'Asia/Seoul'):
                spec = lib.parse_schedule(expr, tz)
                occ, truncated = lib.schedule_occurrences(spec, None, self.AT)
                self.assertTrue(truncated, (expr, tz))
                self.assertEqual(len(occ), lib.OCCURRENCE_SCAN_LIMIT, (expr, tz))
                self.assertLessEqual(occ[-1], self.AT)
                self.assertLess(self.AT - occ[-1], timedelta(minutes=minutes), (expr, tz))
                self.assertEqual(occ, sorted(set(occ)))

    def test_stale_last_run_converges_in_one_run(self):
        # The observed poison: lastRunAt pinned months in the past by the bug.
        spec = lib.parse_schedule('*/15 * * * *')
        occ, truncated = lib.schedule_occurrences(spec, _dt(2026, 5, 18, 14, 30), self.AT)
        self.assertTrue(truncated)
        self.assertEqual(occ[-1], _dt(2026, 10, 2, 11, 0))
        # Running occ[-1] records it as lastRunAt; the next tick has nothing due.
        nxt, _ = lib.schedule_occurrences(spec, occ[-1], self.AT + timedelta(minutes=1))
        self.assertEqual(nxt, [])

    def test_matches_tail_of_exhaustive_reference(self):
        for expr in ('*/5 * * * *', '0,30 8,20 * * 1,3,5', '* * * * *'):
            spec = lib.parse_schedule(expr, 'America/New_York')
            start, end = _dt(2026, 10, 25, 0, 0), _dt(2026, 11, 3, 0, 0)  # spans fall-back
            want, _ = _slow_iter_occurrences(spec, start, end, cap=10 ** 7)
            for cap in (1, 5, 37):
                if len(want) <= cap:
                    continue
                first, truncated = lib.iter_occurrences(spec, start, end, cap)
                self.assertTrue(truncated)
                got = lib._latest_occurrences(spec, start, end, cap, first)
                self.assertEqual(got, want[-cap:], (expr, cap))

    def test_wide_cron_window_unaffected(self):
        spec = lib.parse_schedule('0 6 * * *')
        occ, truncated = lib.schedule_occurrences(spec, None, self.AT)
        self.assertFalse(truncated)
        self.assertEqual(occ[-1], _dt(2026, 10, 2, 6, 0))

    def test_interval_with_stale_last_keeps_newest_phase_aligned(self):
        spec = lib.parse_schedule('every 15m')
        last = _dt(2026, 5, 18, 14, 30)
        occ, truncated = lib.schedule_occurrences(spec, last, self.AT)
        self.assertTrue(truncated)
        self.assertEqual(len(occ), lib.OCCURRENCE_SCAN_LIMIT)
        self.assertLessEqual(occ[-1], self.AT)
        self.assertLess(self.AT - occ[-1], timedelta(minutes=15))
        self.assertEqual((occ[-1] - last) % timedelta(minutes=15), timedelta(0))
        self.assertEqual(occ[1] - occ[0], timedelta(minutes=15))

    def test_interval_untruncated_matches_step_loop(self):
        spec = lib.parse_schedule('every 30m')
        anchor = _dt(2026, 8, 1, 0, 10)
        occ, truncated = lib.schedule_occurrences(spec, None, _dt(2026, 8, 1, 2, 0), anchor)
        self.assertFalse(truncated)
        self.assertEqual(occ, [_dt(2026, 8, 1, 0, 40), _dt(2026, 8, 1, 1, 10), _dt(2026, 8, 1, 1, 40)])


class RetryPolicyTest(unittest.TestCase):
    def test_defaults(self):
        p = lib.retry_policy({})
        self.assertEqual(p, {'maxAttempts': 1, 'backoffSec': 60, 'backoffMultiplier': 2, 'maxBackoffSec': 3600})

    def test_clamps_out_of_range(self):
        p = lib.retry_policy({'retryPolicy': {'maxAttempts': 999, 'backoffSec': -5}})
        self.assertEqual(p['maxAttempts'], 1)   # out of [1,10] -> default
        self.assertEqual(p['backoffSec'], 60)   # out of [0,86400] -> default

    def test_honors_valid(self):
        p = lib.retry_policy({'retryPolicy': {'maxAttempts': 3, 'backoffSec': 30, 'backoffMultiplier': 3}})
        self.assertEqual(p['maxAttempts'], 3)
        self.assertEqual(p['backoffSec'], 30)
        self.assertEqual(p['backoffMultiplier'], 3)


class SuccessExitCodesTest(unittest.TestCase):
    def test_default_is_zero(self):
        self.assertEqual(lib.success_exit_codes({}), {0})
        self.assertEqual(lib.success_exit_codes({'successExitCodes': None}), {0})
        self.assertEqual(lib.success_exit_codes({'successExitCodes': []}), {0})

    def test_honors_declared_codes(self):
        self.assertEqual(lib.success_exit_codes({'successExitCodes': [0, 1]}), {0, 1})

    def test_ignores_invalid_entries(self):
        self.assertEqual(lib.success_exit_codes({'successExitCodes': [0, 1, 300, -1, 'x']}), {0, 1})

    def test_all_invalid_falls_back_to_zero(self):
        self.assertEqual(lib.success_exit_codes({'successExitCodes': [300, -1]}), {0})


class RetryDelayTest(unittest.TestCase):
    def test_exponential_backoff(self):
        policy = {'backoffSec': 60, 'backoffMultiplier': 2, 'maxBackoffSec': 3600}
        self.assertEqual(lib.retry_delay(policy, 1), 60)    # 60 * 2^0
        self.assertEqual(lib.retry_delay(policy, 2), 120)   # 60 * 2^1
        self.assertEqual(lib.retry_delay(policy, 3), 240)   # 60 * 2^2

    def test_capped_at_max(self):
        policy = {'backoffSec': 1000, 'backoffMultiplier': 10, 'maxBackoffSec': 3600}
        self.assertEqual(lib.retry_delay(policy, 5), 3600)


class ApplyRetryTransitionTest(unittest.TestCase):
    def test_success_clears_state(self):
        task = {'retryState': {'attempt': 2}}
        res = lib.apply_retry_transition(task, '2026-06-28T00:00:00Z', 2, 'run1', 'success', _dt(2026, 6, 28, 0, 0))
        self.assertTrue(res['cleared'])
        self.assertNotIn('retryState', task)

    def test_failure_schedules_retry(self):
        task = {'retryPolicy': {'maxAttempts': 3, 'backoffSec': 60, 'backoffMultiplier': 2}}
        res = lib.apply_retry_transition(task, '2026-06-28T00:00:00Z', 1, 'run1', 'failure', _dt(2026, 6, 28, 0, 0))
        self.assertFalse(res['exhausted'])
        self.assertEqual(task['retryState']['retryEligibleAt'], '2026-06-28T00:01:00Z')  # +60s

    def test_failure_exhausts_at_max(self):
        task = {'retryPolicy': {'maxAttempts': 2}}
        res = lib.apply_retry_transition(task, '2026-06-28T00:00:00Z', 2, 'run1', 'failure', _dt(2026, 6, 28, 0, 0))
        self.assertTrue(res['exhausted'])
        self.assertIsNone(task['retryState']['retryEligibleAt'])
        self.assertEqual(task['retryState']['lastStatus'], 'exhausted')

    def test_no_policy_failure_does_not_record_retry_state(self):
        # Per #911: a task that declared no retryPolicy has no retry concept,
        # so failure must never be labelled retry-exhausted.
        task = {}
        res = lib.apply_retry_transition(task, '2026-06-28T00:00:00Z', 1, 'run1', 'failed', _dt(2026, 6, 28, 0, 0))
        self.assertFalse(res['exhausted'])
        self.assertNotIn('retryState', task)

    def test_no_policy_failure_clears_stale_retry_state(self):
        task = {'retryState': {'attempt': 5, 'lastStatus': 'exhausted'}}
        res = lib.apply_retry_transition(task, '2026-06-28T00:00:00Z', 1, 'run1', 'failed', _dt(2026, 6, 28, 0, 0))
        self.assertFalse(res['exhausted'])
        self.assertNotIn('retryState', task)

    def test_explicit_policy_still_records_retry_state(self):
        # A task that explicitly declared retryPolicy (even maxAttempts: 1) opted
        # into the retry framework and exhaustion remains valid.
        task = {'retryPolicy': {'maxAttempts': 1}}
        res = lib.apply_retry_transition(task, '2026-06-28T00:00:00Z', 1, 'run1', 'failed', _dt(2026, 6, 28, 0, 0))
        self.assertTrue(res['exhausted'])
        self.assertEqual(task['retryState']['lastStatus'], 'exhausted')


    def test_auth_and_cli_failures_never_schedule_a_retry(self):
        # #1821: a rejected credential or a missing CLI fails the same way on a
        # backoff retry, so no retry is scheduled even with attempts left.
        for klass in ('auth_failed', 'cli_missing'):
            task = {'retryPolicy': {'maxAttempts': 3, 'backoffSec': 60}}
            res = lib.apply_retry_transition(task, '2026-06-28T00:00:00Z', 1, 'run1', 'failed',
                                             _dt(2026, 6, 28, 0, 0), failure_class=klass)
            self.assertTrue(res['exhausted'], klass)
            self.assertEqual(res['notRetryable'], klass)
            self.assertIsNone(res['retryEligibleAt'])
            self.assertEqual(task['retryState']['lastStatus'], 'not-retryable')
            self.assertIsNone(task['retryState']['retryEligibleAt'])
            view = lib.retry_view(task, _dt(2026, 6, 28, 0, 5))
            self.assertFalse(view['ready'])
            self.assertTrue(view['exhausted'])

    def test_a_finished_run_that_never_exited_schedules_no_retry(self):
        # #3076: the work was done and reported; a retry would only repeat it.
        task = {'retryPolicy': {'maxAttempts': 3, 'backoffSec': 60}}
        res = lib.apply_retry_transition(task, '2026-06-28T00:00:00Z', 1, 'run1', 'failed',
                                         _dt(2026, 6, 28, 0, 0),
                                         failure_class='lingering_background')
        self.assertTrue(res['exhausted'])
        self.assertEqual(res['notRetryable'], 'lingering_background')
        self.assertIsNone(res['retryEligibleAt'])
        self.assertEqual(task['retryState']['lastStatus'], 'not-retryable')
        view = lib.retry_view(task, _dt(2026, 6, 28, 0, 5))
        self.assertFalse(view['ready'])
        # It does not page on the first run: only classes whose task does no
        # work until repaired do.
        self.assertIn('lingering_background', lib.NON_RETRYABLE_FAILURE_CLASSES)
        self.assertNotIn('lingering_background', lib.IMMEDIATE_ALERT_FAILURE_CLASSES)
        self.assertEqual(lib.IMMEDIATE_ALERT_FAILURE_CLASSES, {'auth_failed', 'cli_missing'})
        self.assertLessEqual(lib.IMMEDIATE_ALERT_FAILURE_CLASSES, lib.NON_RETRYABLE_FAILURE_CLASSES)

    def test_timeout_and_other_failures_still_retry(self):
        for klass in ('timeout', 'other', None):
            task = {'retryPolicy': {'maxAttempts': 3, 'backoffSec': 60}}
            res = lib.apply_retry_transition(task, '2026-06-28T00:00:00Z', 1, 'run1', 'failed',
                                             _dt(2026, 6, 28, 0, 0), failure_class=klass)
            self.assertFalse(res['exhausted'], klass)
            self.assertEqual(task['retryState']['retryEligibleAt'], '2026-06-28T00:01:00Z')

    def test_non_retryable_class_without_policy_records_nothing(self):
        # #911 still wins: no declared retryPolicy means no retry state at all.
        task = {}
        res = lib.apply_retry_transition(task, '2026-06-28T00:00:00Z', 1, 'run1', 'failed',
                                         _dt(2026, 6, 28, 0, 0), failure_class='auth_failed')
        self.assertFalse(res['exhausted'])
        self.assertNotIn('retryState', task)

    def test_success_clears_state_whatever_the_class(self):
        task = {'retryPolicy': {'maxAttempts': 3}, 'retryState': {'attempt': 1, 'lastStatus': 'not-retryable'}}
        res = lib.apply_retry_transition(task, '2026-06-28T00:00:00Z', 1, 'run1', 'success',
                                         _dt(2026, 6, 28, 0, 0), failure_class=None)
        self.assertTrue(res['cleared'])
        self.assertNotIn('retryState', task)


class RetryViewTest(unittest.TestCase):
    def test_no_state_returns_none(self):
        self.assertIsNone(lib.retry_view({}, _dt(2026, 6, 28, 0, 0)))

    def test_ready_when_eligible_passed(self):
        task = {
            'retryPolicy': {'maxAttempts': 3},
            'retryState': {'attempt': 1, 'retryEligibleAt': '2026-06-28T00:00:00Z'},
        }
        view = lib.retry_view(task, _dt(2026, 6, 28, 1, 0))
        self.assertTrue(view['ready'])
        self.assertFalse(view['waiting'])

    def test_waiting_when_eligible_future(self):
        task = {
            'retryPolicy': {'maxAttempts': 3},
            'retryState': {'attempt': 1, 'retryEligibleAt': '2026-06-28T02:00:00Z'},
        }
        view = lib.retry_view(task, _dt(2026, 6, 28, 1, 0))
        self.assertTrue(view['waiting'])
        self.assertFalse(view['ready'])


class ScheduleKindsTest(unittest.TestCase):
    def test_interval_parse(self):
        spec = lib.parse_schedule('every 30m')
        self.assertEqual(spec['kind'], 'interval')
        self.assertEqual(spec['seconds'], 1800)
        self.assertEqual(lib.parse_schedule('every 2h')['seconds'], 7200)
        self.assertEqual(lib.parse_schedule('every 1d')['seconds'], 86400)

    def test_interval_bounds(self):
        with self.assertRaises(ValueError):
            lib.parse_schedule('every 400d')
        with self.assertRaises(ValueError):
            lib.parse_schedule('every 0m')

    def test_once_parse_forms(self):
        spec = lib.parse_schedule('at 2026-08-01T09:00:00Z')
        self.assertEqual(spec['kind'], 'once')
        self.assertEqual(spec['runAt'], _dt(2026, 8, 1, 9, 0))
        bare = lib.parse_schedule('2026-08-01T09:00:00Z')
        self.assertEqual(bare['kind'], 'once')
        self.assertEqual(bare['runAt'], _dt(2026, 8, 1, 9, 0))

    def test_once_naive_anchored_to_task_timezone(self):
        spec = lib.parse_schedule('at 2026-08-01T09:00', 'Asia/Seoul')
        self.assertEqual(spec['runAt'], _dt(2026, 8, 1, 0, 0))  # KST-9

    def test_unknown_timezone_fails_closed(self):
        with self.assertRaises(ValueError):
            lib.parse_schedule('@daily', 'Mars/OlympusMons')

    def test_unknown_timezone_message_names_the_bad_name(self):
        # A wrong name on a node that has a database is still "unknown timezone".
        with self.assertRaisesRegex(ValueError, r'^unknown timezone: Mars/OlympusMons$'):
            lib.resolve_timezone('Mars/OlympusMons')
        with self.assertRaisesRegex(ValueError, r'^unknown timezone: \.\./etc/passwd$'):
            lib.resolve_timezone('../etc/passwd')

    def test_missing_tz_database_is_not_reported_as_a_typo(self):
        # #2815: on a node with no time zone database a valid name was rejected
        # as "unknown timezone". PYTHONTZPATH='' is Python's documented way to
        # ignore the OS database; without the tzdata package nothing resolves.
        if importlib.util.find_spec('tzdata') is not None:
            self.skipTest('the tzdata package is installed; cannot simulate a node without a database')
        code = (
            'import sys\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'import agent_cron_lib as lib\n'
            'print(lib.tz_database_available())\n'
            'print(lib.resolve_timezone("utc")[1], lib.resolve_timezone(None)[1])\n'
            'for name in ("Asia/Seoul", "Mars/OlympusMons"):\n'
            '    try:\n'
            '        lib.resolve_timezone(name)\n'
            '    except ValueError as error:\n'
            '        print(error)\n'
            'print(lib.parse_schedule("every 10m")["kind"])\n'
            'try:\n'
            '    lib.parse_schedule("every 10m", "Asia/Seoul")\n'
            'except ValueError as error:\n'
            '    print("interval:", error)\n'
        )
        env = {**os.environ, 'PYTHONTZPATH': ''}
        result = subprocess.run([sys.executable, '-c', code, HERE], env=env,
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(lines[0], 'False')
        self.assertEqual(lines[1], 'UTC UTC')  # UTC never needs the database
        for line, name in ((lines[2], 'Asia/Seoul'), (lines[3], 'Mars/OlympusMons')):
            self.assertIn('no time zone database on this node', line)
            self.assertIn(f'cannot resolve {name}', line)
            self.assertIn('tzdata', line)
            self.assertNotIn('unknown timezone', line)
        self.assertEqual(lines[4], 'interval')  # no timezone given -> still schedulable
        self.assertIn('no time zone database on this node', lines[5])

    def test_tz_database_available_on_a_normal_node(self):
        if not lib.tz_database_available():
            self.skipTest('this interpreter has no time zone database')
        self.assertEqual(lib.resolve_timezone('Asia/Seoul')[1], 'Asia/Seoul')

    def test_cron_kind_marked(self):
        self.assertEqual(lib.parse_schedule('@daily')['kind'], 'cron')


class TimezoneCronTest(unittest.TestCase):
    def test_kst_daily_9am_matches_midnight_utc(self):
        spec = lib.parse_schedule('0 9 * * *', 'Asia/Seoul')
        occ, truncated = lib.schedule_occurrences(
            spec, _dt(2026, 8, 1, 0, 0), _dt(2026, 8, 2, 0, 0))
        self.assertFalse(truncated)
        self.assertEqual(occ, [_dt(2026, 8, 2, 0, 0)])  # 09:00 KST == 00:00 UTC

    def test_next_after_in_task_timezone(self):
        spec = lib.parse_schedule('0 9 * * *', 'Asia/Seoul')
        self.assertEqual(lib.next_after(spec, _dt(2026, 8, 1, 1, 0)),
                         _dt(2026, 8, 2, 0, 0))


class IntervalOccurrenceTest(unittest.TestCase):
    def test_never_run_is_due_once_now(self):
        spec = lib.parse_schedule('every 30m')
        occ, truncated = lib.schedule_occurrences(spec, None, _dt(2026, 8, 1, 12, 0))
        self.assertEqual(occ, [_dt(2026, 8, 1, 12, 0)])
        self.assertFalse(truncated)

    def test_free_running_from_last_run(self):
        spec = lib.parse_schedule('every 30m')
        occ, _ = lib.schedule_occurrences(
            spec, _dt(2026, 8, 1, 10, 0), _dt(2026, 8, 1, 11, 30))
        self.assertEqual(occ, [_dt(2026, 8, 1, 10, 30),
                               _dt(2026, 8, 1, 11, 0),
                               _dt(2026, 8, 1, 11, 30)])

    def test_anchor_keeps_phase(self):
        spec = lib.parse_schedule('every 1h')
        anchor = _dt(2026, 8, 1, 0, 15)
        occ, _ = lib.schedule_occurrences(
            spec, _dt(2026, 8, 1, 1, 15), _dt(2026, 8, 1, 3, 20), anchor=anchor)
        self.assertEqual(occ, [_dt(2026, 8, 1, 2, 15), _dt(2026, 8, 1, 3, 15)])

    def test_next_after_phase_aligned(self):
        spec = lib.parse_schedule('every 1h')
        anchor = _dt(2026, 8, 1, 0, 15)
        self.assertEqual(lib.next_after(spec, _dt(2026, 8, 1, 2, 30), anchor=anchor),
                         _dt(2026, 8, 1, 3, 15))


class OnceOccurrenceTest(unittest.TestCase):
    def test_due_when_reached_and_not_run(self):
        spec = lib.parse_schedule('at 2026-08-01T09:00:00Z')
        occ, _ = lib.schedule_occurrences(spec, None, _dt(2026, 8, 1, 9, 5))
        self.assertEqual(occ, [_dt(2026, 8, 1, 9, 0)])

    def test_not_due_after_it_already_ran(self):
        spec = lib.parse_schedule('at 2026-08-01T09:00:00Z')
        occ, _ = lib.schedule_occurrences(
            spec, _dt(2026, 8, 1, 9, 0), _dt(2026, 8, 1, 10, 0))
        self.assertEqual(occ, [])

    def test_not_due_before_run_at(self):
        spec = lib.parse_schedule('at 2026-08-01T09:00:00Z')
        occ, _ = lib.schedule_occurrences(spec, None, _dt(2026, 8, 1, 8, 59))
        self.assertEqual(occ, [])
        self.assertEqual(lib.next_after(spec, _dt(2026, 8, 1, 8, 59)),
                         _dt(2026, 8, 1, 9, 0))
        self.assertIsNone(lib.next_after(spec, _dt(2026, 8, 1, 9, 0)))


def _slow_next_occurrence(spec, after, max_minutes=366 * 24 * 60):
    """Reference minute walk: the pre-fast-path next_occurrence implementation."""
    cur = (after + timedelta(minutes=1)).replace(second=0, microsecond=0)
    for _ in range(max_minutes):
        if lib.cron_matches(lib._local(cur, spec), spec):
            return cur
        cur += timedelta(minutes=1)
    return None


def _slow_iter_occurrences(spec, start_exclusive, end_inclusive, cap=lib.OCCURRENCE_SCAN_LIMIT):
    """Reference minute walk: the pre-fast-path iter_occurrences implementation."""
    cur = (start_exclusive + timedelta(minutes=1)).replace(second=0, microsecond=0)
    end = end_inclusive.replace(second=0, microsecond=0)
    out = []
    truncated = False
    while cur <= end:
        if lib.cron_matches(lib._local(cur, spec), spec):
            if len(out) >= cap:
                truncated = True
                break
            out.append(cur)
        cur += timedelta(minutes=1)
    return out, truncated


JUMP_SPECS = (
    '* * * * *',
    '*/5 * * * *',
    '0 * * * *',
    '30 9 * * *',
    '0,30 8,20 * * 1,3,5',
    '0 0 * * 0',
    '15 14 1 * *',
    '59 23 31 12 *',
    '0 0 13 * 5',        # DOM/DOW union rule: 13th of the month OR Friday
    '30 2 * * *',        # sits inside the America/New_York spring-forward gap
    '30 1 * * *',        # repeated during the America/New_York fall-back hour
    '0 0 1 1 *',
)
JUMP_TZS = ('UTC', 'Asia/Seoul', 'America/New_York')


class FieldJumpEquivalenceTest(unittest.TestCase):
    """The field-jump fast path must return exactly what the minute walk did."""

    def assert_next_equal(self, expr, tz, after, max_minutes):
        spec = lib.parse_schedule(expr, tz)
        want = _slow_next_occurrence(spec, after, max_minutes)
        got = lib.next_occurrence(spec, after, max_minutes)
        self.assertEqual(want, got, f'{expr} tz={tz} after={after} max={max_minutes}')

    def assert_iter_equal(self, expr, tz, start, end, cap=lib.OCCURRENCE_SCAN_LIMIT):
        spec = lib.parse_schedule(expr, tz)
        want = _slow_iter_occurrences(spec, start, end, cap)
        got = lib.iter_occurrences(spec, start, end, cap)
        self.assertEqual(want, got, f'{expr} tz={tz} start={start} end={end} cap={cap}')

    def test_matrix_over_calendar_edges(self):
        afters = [
            _dt(2026, 1, 1, 0, 0),        # year start
            _dt(2026, 2, 28, 23, 59),     # non-leap February end
            _dt(2028, 2, 28, 12, 0),      # leap-year February
            _dt(2026, 12, 31, 23, 30),    # year end
            _dt(2026, 6, 30, 23, 59),     # month boundary
            _dt(2026, 8, 1, 14, 59),      # plain mid-year point
        ]
        for expr in JUMP_SPECS:
            for tz in JUMP_TZS:
                for after in afters:
                    self.assert_next_equal(expr, tz, after, 2 * 1440)

    def test_matrix_around_new_york_dst_transitions(self):
        # 2026: spring forward Mar 8 02:00 EST (07:00Z), fall back Nov 1
        # 02:00 EDT (06:00Z). Probe minutes before, at, and after both.
        afters = [
            _dt(2026, 3, 8, 6, 15), _dt(2026, 3, 8, 6, 59),
            _dt(2026, 3, 8, 7, 0), _dt(2026, 3, 8, 7, 1),
            _dt(2026, 11, 1, 4, 30), _dt(2026, 11, 1, 5, 15),
            _dt(2026, 11, 1, 5, 59), _dt(2026, 11, 1, 6, 0),
            _dt(2026, 11, 1, 6, 30),
        ]
        for expr in JUMP_SPECS:
            for after in afters:
                self.assert_next_equal(expr, 'America/New_York', after, 2 * 1440)

    def test_sparse_specs_over_long_horizons(self):
        for expr in ('0 0 1 1 *', '59 23 31 12 *', '15 14 1 * *'):
            for tz in JUMP_TZS:
                self.assert_next_equal(expr, tz, _dt(2026, 12, 30, 3, 7), 5 * 1440)

    def test_no_match_within_horizon_is_none_for_both(self):
        for tz in JUMP_TZS:
            spec = lib.parse_schedule('0 0 1 1 *', tz)
            after = _dt(2026, 1, 2, 0, 0)
            self.assertIsNone(_slow_next_occurrence(spec, after, 1440))
            self.assertIsNone(lib.next_occurrence(spec, after, 1440))

    def test_horizon_endpoints_match_the_walk(self):
        # The walk checked exactly max_minutes candidates starting at after+1m;
        # a match on the last candidate is found, one candidate later is not.
        spec = lib.parse_schedule('0 * * * *')
        self.assertEqual(lib.next_occurrence(spec, _dt(2026, 6, 28, 9, 0), 60),
                         _dt(2026, 6, 28, 10, 0))
        self.assertIsNone(lib.next_occurrence(spec, _dt(2026, 6, 28, 9, 0), 59))

    def test_iter_windows_and_caps(self):
        windows = [
            (_dt(2026, 11, 1, 0, 0), _dt(2026, 11, 2, 0, 0)),   # NY fall-back day
            (_dt(2026, 3, 8, 0, 0), _dt(2026, 3, 9, 12, 0)),    # NY spring-forward day
            (_dt(2026, 7, 31, 12, 0), _dt(2026, 8, 2, 12, 0)),  # month boundary
        ]
        for expr in ('*/5 * * * *', '0 * * * *', '30 1 * * *', '30 2 * * *', '30 9 * * *'):
            for tz in JUMP_TZS:
                for start, end in windows:
                    self.assert_iter_equal(expr, tz, start, end)
                    self.assert_iter_equal(expr, tz, start, end, cap=3)

    def test_random_probes_match_the_walk(self):
        rng = random.Random(20260826)
        base = _dt(2025, 1, 1, 0, 0)
        for _ in range(40):
            expr = rng.choice(JUMP_SPECS)
            tz = rng.choice(JUMP_TZS)
            after = base + timedelta(minutes=rng.randrange(4 * 366 * 1440))
            self.assert_next_equal(expr, tz, after, 1440)


class DstBehaviorTest(unittest.TestCase):
    """Pinned expectations at the 2026 America/New_York transitions."""

    def test_fall_back_runs_both_passes_of_the_repeated_hour(self):
        spec = lib.parse_schedule('30 1 * * *', 'America/New_York')
        out, truncated = lib.iter_occurrences(
            spec, _dt(2026, 11, 1, 0, 0), _dt(2026, 11, 1, 12, 0))
        self.assertFalse(truncated)
        self.assertEqual(out, [_dt(2026, 11, 1, 5, 30),   # 01:30 EDT
                               _dt(2026, 11, 1, 6, 30)])  # 01:30 EST

    def test_spring_forward_skips_the_nonexistent_local_time(self):
        spec = lib.parse_schedule('30 2 * * *', 'America/New_York')
        # 2026-03-08 02:30 never exists locally; the next match is Mar 9 02:30 EDT.
        self.assertEqual(lib.next_occurrence(spec, _dt(2026, 3, 8, 0, 0)),
                         _dt(2026, 3, 9, 6, 30))


class FmtDtTest(unittest.TestCase):
    def test_none(self):
        self.assertIsNone(lib.fmt_dt(None))

    def test_z_suffix(self):
        self.assertEqual(lib.fmt_dt(_dt(2026, 6, 28, 10, 30)), '2026-06-28T10:30:00Z')


class ParseDeadlineTest(unittest.TestCase):
    """#3102: a deadline is an absolute instant — unlike parse_dt, no offset is no deadline."""

    def test_unset(self):
        self.assertIsNone(lib.parse_deadline(None))

    def test_offset_and_z_become_utc_and_keep_seconds(self):
        self.assertEqual(lib.parse_deadline('2026-12-08T23:59:00+09:00'), _dt(2026, 12, 8, 14, 59))
        self.assertEqual(lib.parse_deadline('2026-12-08T14:59Z'), _dt(2026, 12, 8, 14, 59))
        self.assertEqual(lib.parse_deadline('2026-12-08T09:59:30-05:00'),
                         _dt(2026, 12, 8, 14, 59) + timedelta(seconds=30))

    def test_naive_timestamp_is_rejected_where_parse_dt_assumes_utc(self):
        self.assertEqual(lib.parse_dt('2026-12-08T23:59:00'), _dt(2026, 12, 8, 23, 59))
        with self.assertRaisesRegex(ValueError, 'explicit UTC offset'):
            lib.parse_deadline('2026-12-08T23:59:00')

    def test_everything_else_fails_closed_as_value_error(self):
        for value in ('', '2026-12-08', '2026-12-08 23:59:00+09:00', '2026-12-08T23:59:00+0900',
                      '2026-12-08T23:59:00Z\n', '2026-02-30T00:00:00Z', '2026-12-08T24:00:00Z',
                      '2026-12-08T23:59:00+25:00', '9999-12-31T23:59:59-23:59',
                      '0001-01-01T00:00:00+23:59', 20261208, True):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as caught:
                    lib.parse_deadline(value, 'tasks[0].deadline')
                self.assertIn('tasks[0].deadline', str(caught.exception))


class ParseTrackingIssueTest(unittest.TestCase):
    def test_owner_repo_number(self):
        self.assertEqual(lib.parse_tracking_issue('example-org/example-repo#12'),
                         ('example-org/example-repo', 12))
        self.assertEqual(lib.parse_tracking_issue('o/r.name_x#1'), ('o/r.name_x', 1))

    def test_rejects_everything_else(self):
        for value in (None, 12, '', 'example-org/example-repo', 'example-repo#12',
                      'example-org/example-repo#0', 'example-org/example-repo#012',
                      'example-org/example-repo#12\n', ' example-org/example-repo#12',
                      'example-org/.#1', 'example-org/..#1', 'a/b/c#1', '-org/repo#1',
                      'https://github.com/example-org/example-repo/issues/12'):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, 'trackingIssue'):
                    lib.parse_tracking_issue(value)


if __name__ == '__main__':
    unittest.main()
