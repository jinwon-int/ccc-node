#!/usr/bin/env python3
"""Pure schedule + retry helpers for the ccc-node agent-cron CLI.

Extracted from ``agent_cron.py`` so the deterministic cron-matching, schedule
parsing, and retry-backoff math can be imported and unit tested directly. This
module has no side effects: it only defines constants and pure functions over
their arguments. The import-safe ``agent_cron.py`` composition root imports these
names and dispatches only from ``main()``.
"""

import re
from collections import deque
from datetime import datetime, timedelta, timezone

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

OCCURRENCE_SCAN_LIMIT = 1000
# One comma-separated term: `*`, `N`, `N-M`, or any of those with a `/S` step.
# Ranges (`1-5`, `9-17`, `9-17/2`) are standard cron and were previously
# rejected outright, so the most common business-hours/weekday schedules could
# not be expressed at all.
_CRON_TERM = r'(?:\*|[0-9]+(?:-[0-9]+)?)(?:/[1-9][0-9]*)?'
CRON_FIELD_RX = re.compile(rf'^{_CRON_TERM}(,{_CRON_TERM})*$')
INTERVAL_RX = re.compile(r'^every\s+([1-9][0-9]*)\s*(m|h|d)$')
INTERVAL_UNIT_SECONDS = {'m': 60, 'h': 3600, 'd': 86400}
MAX_INTERVAL_SECONDS = 366 * 86400
SHORTHAND = {
    '@hourly': '0 * * * *',
    '@daily': '0 0 * * *',
    '@weekly': '0 0 * * 0',
    '@monthly': '0 0 1 * *',
    '@yearly': '0 0 1 1 *',
    '@annually': '0 0 1 1 *',
}


# A zone every IANA database carries. `resolve_timezone` probes it to tell "this
# name is wrong" from "this node has no time zone database at all" (#2815).
TZ_DATABASE_PROBE = 'Etc/UTC'
NO_TZ_DATABASE_REMEDY = 'install the Python `tzdata` package (python3 -m pip install tzdata) or use UTC'


def tz_database_available():
    """True when this interpreter can resolve IANA zone names.

    Python reads zones from the OS database (``zoneinfo.TZPATH``) and falls back
    to the ``tzdata`` package. A node with neither — Termux ships none — resolves
    only UTC, which `resolve_timezone` handles without the database.
    """
    try:
        ZoneInfo(TZ_DATABASE_PROBE)
    except Exception:
        return False
    return True


def resolve_timezone(name):
    """Resolve a task timezone name to a tzinfo, fail-closed on unknown names.

    Both failures stay `ValueError` (callers report `invalid-schedule`), but the
    message says which one it is: a valid name such as ``Asia/Seoul`` on a node
    without a time zone database is not a typo, and the remedy differs (#2815).
    """
    label = (name or 'UTC').strip() or 'UTC'
    if label.upper() == 'UTC':
        return timezone.utc, 'UTC'
    try:
        return ZoneInfo(label), label
    except ZoneInfoNotFoundError as e:
        if not tz_database_available():
            raise ValueError(
                f'no time zone database on this node (cannot resolve {label}): {NO_TZ_DATABASE_REMEDY}'
            ) from e
        raise ValueError(f'unknown timezone: {label}') from e
    except Exception as e:
        raise ValueError(f'unknown timezone: {label}') from e


def parse_dt(value, field='timestamp'):
    if value is None or value == '':
        return None
    if not isinstance(value, str):
        raise ValueError(f'{field} must be an ISO8601 string')
    text = value.strip()
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as e:
        raise ValueError(f'{field} is not valid ISO8601: {value}') from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(second=0, microsecond=0)


def expand_field(raw, min_v, max_v):
    """Expand one cron field into the set of values it matches.

    Supports `*`, `N`, `N-M`, and a `/S` step on any of those (`*/15`, `9-17/2`,
    `5/10`). A bare `N/S` is read the same way Vixie cron does: from N to the
    field maximum.
    """
    vals = set()
    for part in raw.split(','):
        body, sep, step_raw = part.partition('/')
        step = 1
        if sep:
            step = int(step_raw)
            if step <= 0:
                raise ValueError('step must be positive')
        if body == '*':
            low, high = min_v, max_v
        elif '-' in body:
            low_raw, _, high_raw = body.partition('-')
            low, high = int(low_raw), int(high_raw)
            if low > high:
                raise ValueError(f'range {body} is inverted')
        else:
            low = int(body)
            # `N/S` counts up from N to the field maximum; a bare `N` is a
            # single value.
            high = max_v if sep else low
        if low < min_v or high > max_v:
            raise ValueError(f'value {body} outside {min_v}-{max_v}')
        vals.update(range(low, high + 1, step))
    return vals


def parse_local_dt(value, tz, field='schedule'):
    """Parse an ISO8601 timestamp; naive values are anchored to ``tz``."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field} requires an ISO8601 timestamp')
    text = value.strip()
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as e:
        raise ValueError(f'{field} is not valid ISO8601: {value}') from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(timezone.utc).replace(second=0, microsecond=0)


def parse_schedule(expr, tz_name='UTC'):
    """Parse a schedule into a kind-aware spec.

    Supported forms:
    - 5-field cron / @shorthand  -> kind 'cron' (matched in the task timezone)
      Each field takes `*`, `N`, `N-M`, a comma list of those, and an optional
      `/S` step (`0 9 * * 1-5`, `*/30 9-17 * * *`). Alphabetic names (MON, JAN)
      are not supported.
    - ``every <N>m|h|d``         -> kind 'interval' (fixed period)
    - ``at <ISO8601>`` or a bare ISO8601 timestamp -> kind 'once'
      (naive timestamps are anchored to the task timezone)
    """
    expr = (expr or '').strip()
    tz, tz_label = resolve_timezone(tz_name)
    if expr == '@reboot':
        raise ValueError('@reboot is not supported by dry-run due resolver')
    m = INTERVAL_RX.match(expr)
    if m:
        seconds = int(m.group(1)) * INTERVAL_UNIT_SECONDS[m.group(2)]
        if seconds < 60:
            raise ValueError('interval must be at least 1 minute')
        if seconds > MAX_INTERVAL_SECONDS:
            raise ValueError('interval must be at most 366 days')
        return {'kind': 'interval', 'seconds': seconds, 'expr': expr,
                'tz': tz, 'tzName': tz_label}
    if expr.startswith('at '):
        run_at = parse_local_dt(expr[3:], tz)
        return {'kind': 'once', 'runAt': run_at, 'expr': expr,
                'tz': tz, 'tzName': tz_label}
    if 'T' in expr and ' ' not in expr:
        run_at = parse_local_dt(expr, tz)
        return {'kind': 'once', 'runAt': run_at, 'expr': expr,
                'tz': tz, 'tzName': tz_label}
    expr = SHORTHAND.get(expr, expr)
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError(
            'schedule must be a supported @shorthand, 5-field cron, '
            '"every <N>m|h|d", or "at <ISO8601>"'
        )
    for p in parts:
        if not CRON_FIELD_RX.match(p):
            raise ValueError(f'unsupported cron field: {p}')
    return {
        'kind': 'cron',
        'minute': expand_field(parts[0], 0, 59),
        'hour': expand_field(parts[1], 0, 23),
        'dom': expand_field(parts[2], 1, 31),
        'month': expand_field(parts[3], 1, 12),
        'dow': expand_field(parts[4], 0, 7),
        'dom_any': parts[2] == '*',
        'dow_any': parts[4] == '*',
        'expr': expr,
        'tz': tz,
        'tzName': tz_label,
    }


def success_exit_codes(task):
    """Exit codes considered success for a task (default ``{0}``).

    Per #911: watch-type tasks may exit non-zero to *signal* findings (e.g. a
    fleet node is DOWN). Such a run is a success-with-findings, not a failure.
    Only codes outside this set (e.g. 2+, 127 command-missing, 124 timeout)
    count as ``failed``.
    """
    raw = task.get('successExitCodes') if isinstance(task, dict) else None
    if not isinstance(raw, list) or not raw:
        return {0}
    codes = {c for c in raw if isinstance(c, int) and 0 <= c <= 255}
    return codes or {0}


def retry_policy(task):
    raw = task.get('retryPolicy') if isinstance(task, dict) else None
    if not isinstance(raw, dict):
        raw = {}
    max_attempts = raw.get('maxAttempts', 1)
    backoff_sec = raw.get('backoffSec', 60)
    multiplier = raw.get('backoffMultiplier', 2)
    max_backoff = raw.get('maxBackoffSec', 3600)
    def clamp_int(value, default, low, high):
        return value if isinstance(value, int) and low <= value <= high else default
    return {
        'maxAttempts': clamp_int(max_attempts, 1, 1, 10),
        'backoffSec': clamp_int(backoff_sec, 60, 0, 86400),
        'backoffMultiplier': clamp_int(multiplier, 2, 1, 10),
        'maxBackoffSec': clamp_int(max_backoff, 3600, 0, 86400),
    }


def retry_delay(policy, attempt):
    attempt_index = max(0, int(attempt or 1) - 1)
    delay = policy['backoffSec'] * (policy['backoffMultiplier'] ** attempt_index)
    return min(delay, policy['maxBackoffSec'])


def retry_view(task, at):
    state = task.get('retryState') if isinstance(task, dict) else None
    if not isinstance(state, dict):
        return None
    policy = retry_policy(task)
    attempt = state.get('attempt')
    if not isinstance(attempt, int) or attempt < 1:
        return None
    eligible_raw = state.get('retryEligibleAt')
    eligible = None
    if eligible_raw:
        try:
            eligible = parse_dt(eligible_raw, 'retryEligibleAt')
        except Exception:
            return {'state': state, 'policy': policy, 'valid': False, 'error': 'invalid retryEligibleAt'}
    ready = bool(eligible is not None and eligible <= at and attempt < policy['maxAttempts'])
    waiting = bool(eligible is not None and eligible > at and attempt < policy['maxAttempts'])
    exhausted = bool(attempt >= policy['maxAttempts'] or eligible is None)
    return {
        'state': state,
        'policy': policy,
        'valid': True,
        'retryEligibleAt': fmt_dt(eligible),
        'retryAttempt': attempt + 1 if ready else attempt,
        'ready': ready,
        'waiting': waiting,
        'exhausted': exhausted,
    }


# Failure classes a timed retry cannot fix (#1821): a rejected credential or a
# missing/non-executable CLI fails the same way minutes later, so retrying only
# burns attempts and delays the consecutive-failure alarm. The next regular
# schedule occurrence still runs; only the backoff retry is skipped.
#
# `lingering_background` (#3076) is the opposite case with the same answer: the
# run finished its work and reported its result, and only the process did not
# exit. A retry cannot improve on that; it repeats work that was already done
# (a second post, a second message).
NON_RETRYABLE_FAILURE_CLASSES = frozenset({'auth_failed', 'cli_missing', 'lingering_background'})
# The non-retryable classes whose task does no work until someone repairs it.
# Skipping their retry must not delay the alarm, so their first failure alerts
# at once. `lingering_background` is left out on purpose: its work was done,
# so it waits for the ordinary consecutive-failure threshold like any other
# failure instead of paging on a run that succeeded in substance.
IMMEDIATE_ALERT_FAILURE_CLASSES = frozenset({'auth_failed', 'cli_missing'})


def apply_retry_transition(task, scheduled_at, attempt, run_id, status, at, failure_class=None):
    if status == 'success':
        existed = 'retryState' in task
        task.pop('retryState', None)
        return {'cleared': existed, 'attempt': attempt, 'retryEligibleAt': None, 'exhausted': False}
    # Per #911: a task that declared no retryPolicy has no retry concept, so it
    # must never be labelled retry-exhausted. Clear any stale retryState and
    # return without recording one. retry_view() yields None without a
    # retryState, so the "retry-exhausted" status and health label disappear for
    # no-policy tasks. (A task that explicitly declares retryPolicy, even
    # {maxAttempts: 1}, opted into the retry framework and is unaffected.)
    declared = isinstance(task, dict) and isinstance(task.get('retryPolicy'), dict) and bool(task['retryPolicy'])
    if not declared:
        existed = 'retryState' in task
        task.pop('retryState', None)
        return {'cleared': existed, 'attempt': attempt, 'retryEligibleAt': None, 'exhausted': False, 'noPolicy': True}
    policy = retry_policy(task)
    if failure_class in NON_RETRYABLE_FAILURE_CLASSES:
        # Same shape as exhaustion (retryEligibleAt=None) so every reader --
        # retry_view, due, health -- already treats it as "no retry pending";
        # lastStatus records why. The store schema forbids extra retryState keys.
        task['retryState'] = {
            'scheduledAt': scheduled_at,
            'attempt': attempt,
            'retryEligibleAt': None,
            'lastStatus': 'not-retryable',
            'lastRunId': run_id,
        }
        return {'cleared': False, 'attempt': attempt, 'retryEligibleAt': None, 'exhausted': True,
                'notRetryable': failure_class, 'policy': policy}
    if attempt >= policy['maxAttempts']:
        task['retryState'] = {
            'scheduledAt': scheduled_at,
            'attempt': attempt,
            'retryEligibleAt': None,
            'lastStatus': 'exhausted',
            'lastRunId': run_id,
        }
        return {'cleared': False, 'attempt': attempt, 'retryEligibleAt': None, 'exhausted': True, 'policy': policy}
    delay = retry_delay(policy, attempt)
    eligible = at + timedelta(seconds=delay)
    eligible = eligible.replace(second=0, microsecond=0)
    task['retryState'] = {
        'scheduledAt': scheduled_at,
        'attempt': attempt,
        'retryEligibleAt': fmt_dt(eligible),
        'lastStatus': status,
        'lastRunId': run_id,
    }
    return {'cleared': False, 'attempt': attempt, 'retryEligibleAt': fmt_dt(eligible), 'exhausted': False, 'policy': policy}


def _day_matches(dt, spec):
    dow = (dt.weekday() + 1) % 7  # Python Mon=0; cron Sun=0
    dows = spec['dow']
    dom_match = dt.day in spec['dom']
    dow_match = dow in dows or (dow == 0 and 7 in dows)
    # Standard cron semantics: when both day-of-month and day-of-week are
    # restricted, either field may match. If one is '*', the restricted field
    # controls the day match.
    if not spec.get('dom_any') and not spec.get('dow_any'):
        return dom_match or dow_match
    return dom_match and dow_match


def cron_matches(dt, spec):
    return (
        dt.minute in spec['minute'] and
        dt.hour in spec['hour'] and
        _day_matches(dt, spec) and
        dt.month in spec['month']
    )


def _local(dt, spec):
    tz = spec.get('tz') or timezone.utc
    return dt if tz is timezone.utc else dt.astimezone(tz)


_ONE_MINUTE = timedelta(minutes=1)


def _next_local_midnight(naive):
    return datetime(naive.year, naive.month, naive.day) + timedelta(days=1)


def _next_candidate_local(spec, naive, month_jump):
    """Earliest naive wall-clock minute after ``naive`` that could match ``spec``.

    Field-aware jump target on the local calendar: by construction, every
    wall-clock minute strictly between ``naive`` and the returned value fails
    ``cron_matches``, so a scan may skip straight to it. ``month_jump=False``
    caps a month mismatch at the next local midnight so zone-aware callers can
    verify each hop against a constant UTC offset (see ``_first_match_zone``).
    """
    if naive.month not in spec['month']:
        if not month_jump:
            return _next_local_midnight(naive)
        month = min((m for m in spec['month'] if m > naive.month), default=None)
        if month is None:
            return datetime(naive.year + 1, min(spec['month']), 1)
        return datetime(naive.year, month, 1)
    if not _day_matches(naive, spec):
        return _next_local_midnight(naive)
    if naive.hour not in spec['hour']:
        hour = min((h for h in spec['hour'] if h > naive.hour), default=None)
        if hour is None:
            return _next_local_midnight(naive)
        return naive.replace(hour=hour, minute=0)
    minute = min((m for m in spec['minute'] if m > naive.minute), default=None)
    if minute is None:
        return naive.replace(minute=0) + timedelta(hours=1)
    return naive.replace(minute=minute)


def _first_match_fixed(spec, cur, end):
    """Scan when ``_local`` is the identity (spec tz is UTC).

    The matched fields are ``cur``'s own calendar fields, offsets never change,
    and timedelta arithmetic is exact, so jumps need no verification.
    """
    tzinfo = cur.tzinfo
    while cur <= end:
        if cron_matches(cur, spec):
            return cur
        target = _next_candidate_local(spec, cur.replace(tzinfo=None), True)
        cur = target.replace(tzinfo=tzinfo)
    return None


def _first_match_walk(spec, cur, end):
    """Legacy minute walk, kept for naive iteration against a zone-aware spec
    (``astimezone`` would anchor naive datetimes to the system timezone, so
    wall-clock jump targets cannot be converted back faithfully)."""
    while cur <= end:
        if cron_matches(_local(cur, spec), spec):
            return cur
        cur += _ONE_MINUTE
    return None


def _first_match_zone(spec, cur, end, tz):
    """Zone-aware scan: jump on the local calendar, verify each hop in UTC.

    A hop is trusted only when the UTC offset is unchanged across it, the
    elapsed time equals the wall-clock delta, and the landing instant shows
    exactly the targeted wall time; otherwise (a DST or other offset change
    inside the hop, an ambiguous or nonexistent target) fall back to minute
    stepping so no matching minute can be skipped. Hops are capped at one
    local day (``month_jump=False``), and tzdata has no two offset changes
    within one such window, so the endpoint checks see every transition.
    fold=0 resolves an ambiguous jump target to its earliest UTC instant, so a
    repeated local hour is entered on its first pass and re-scanned minute by
    minute on its second.
    """
    frame = cur.tzinfo
    while cur <= end:
        loc = cur.astimezone(tz)
        if cron_matches(loc, spec):
            return cur
        naive = loc.replace(tzinfo=None)
        target = _next_candidate_local(spec, naive, False)
        cand = target.replace(tzinfo=tz).astimezone(frame).replace(second=0, microsecond=0)
        cand_loc = cand.astimezone(tz)
        if (cand <= cur
                or cand - cur != target - naive
                or cand_loc.replace(tzinfo=None) != target
                or cand_loc.utcoffset() != loc.utcoffset()):
            cur += _ONE_MINUTE
            continue
        cur = cand
    return None


def _first_match(spec, cur, end):
    """First minute in [``cur``, ``end``] whose local view matches ``spec``.

    Equivalent to walking minute by minute and returning the first hit, but
    skips over stretches whose month/day/hour fields cannot match.
    """
    if cur > end:
        return None
    tz = spec.get('tz') or timezone.utc
    if tz is timezone.utc:
        return _first_match_fixed(spec, cur, end)
    if cur.tzinfo is None:
        return _first_match_walk(spec, cur, end)
    return _first_match_zone(spec, cur, end, tz)


def iter_occurrences(spec, start_exclusive, end_inclusive, cap=OCCURRENCE_SCAN_LIMIT):
    cur = (start_exclusive + timedelta(minutes=1)).replace(second=0, microsecond=0)
    end = end_inclusive.replace(second=0, microsecond=0)
    out = []
    truncated = False
    while True:
        hit = _first_match(spec, cur, end)
        if hit is None:
            break
        if len(out) >= cap:
            truncated = True
            break
        out.append(hit)
        cur = hit + _ONE_MINUTE
    return out, truncated


def next_occurrence(spec, after, max_minutes=366 * 24 * 60):
    cur = (after + timedelta(minutes=1)).replace(second=0, microsecond=0)
    # Same horizon as checking max_minutes candidates one minute apart; the
    # jumps merely skip candidates that provably cannot match.
    return _first_match(spec, cur, cur + timedelta(minutes=max_minutes - 1))


def _interval_next_after(spec, floor, anchor):
    """First phase-aligned occurrence strictly after ``floor`` (UTC)."""
    step = spec['seconds']
    if anchor is None:
        return floor + timedelta(seconds=step)
    delta = (floor - anchor).total_seconds()
    k = int(delta // step) + 1 if delta >= 0 else 0
    candidate = anchor + timedelta(seconds=k * step)
    while candidate <= floor:
        candidate += timedelta(seconds=step)
    return candidate


def schedule_occurrences(spec, last, at, anchor=None, cap=OCCURRENCE_SCAN_LIMIT):
    """Due occurrences (UTC, ascending) up to ``at``, plus a truncation flag.

    - once: due exactly when runAt <= at and it has not yet run at/after runAt.
    - interval: phase-anchored to ``anchor`` (or free-running from ``last``);
      a never-run task without an anchor is due once immediately.
    - cron: minute-scan matched in the task timezone (existing behavior).
    """
    kind = spec.get('kind', 'cron')
    if kind == 'once':
        run_at = spec['runAt']
        if run_at <= at and (last is None or last < run_at):
            return [run_at], False
        return [], False
    if kind == 'interval':
        if anchor is None and last is None:
            return [at], False
        floor = last if (anchor is None or (last is not None and last > anchor)) else anchor
        first = _interval_next_after(spec, floor, anchor)
        if first > at:
            return [], False
        step = timedelta(seconds=spec['seconds'])
        count = (at - first) // step + 1
        # Keep the NEWEST ``cap`` occurrences (#2119): the caller schedules
        # occurrences[-1], so dropping the recent end would replay a stale
        # window and pin lastRunAt in the past.
        skip = max(0, count - cap)
        return [first + step * i for i in range(skip, count)], skip > 0
    horizon = last or (at - timedelta(days=366))
    out, truncated = iter_occurrences(spec, horizon, at, cap)
    if truncated:
        out = _latest_occurrences(spec, horizon, at, cap, out)
    return out, truncated


def _latest_occurrences(spec, start_exclusive, end_inclusive, cap, first_batch):
    """Newest ``cap`` cron occurrences in (``start_exclusive``, ``end_inclusive``].

    ``iter_occurrences`` truncates from the old end, which is right for an
    exhaustive listing but wrong for scheduling: ``due_plan`` takes the last
    element as ``scheduledAt``. Before #2119 a never-run ``*/15`` task got a
    window from a year ago, ran, recorded that as ``lastRunAt``, and so ran
    again on every scheduler tick until it caught up. Scan backwards in
    widening windows (seeded by the span the first ``cap`` hits covered) so a
    dense schedule stays a few thousand jumps instead of a full-year walk.
    """
    end = end_inclusive.replace(second=0, microsecond=0)
    span = max(first_batch[-1] - first_batch[0], _ONE_MINUTE)
    while True:
        lo = end_inclusive - span
        if lo <= start_exclusive:
            lo = start_exclusive
        window = deque(maxlen=cap)
        cur = (lo + _ONE_MINUTE).replace(second=0, microsecond=0)
        while True:
            hit = _first_match(spec, cur, end)
            if hit is None:
                break
            window.append(hit)
            cur = hit + _ONE_MINUTE
        if len(window) >= cap or lo == start_exclusive:
            return list(window)
        span *= 2


def next_after(spec, at, anchor=None):
    """Next scheduled occurrence strictly after ``at`` (UTC), or None."""
    kind = spec.get('kind', 'cron')
    if kind == 'once':
        return spec['runAt'] if spec['runAt'] > at else None
    if kind == 'interval':
        return _interval_next_after(spec, at, anchor)
    return next_occurrence(spec, at)


def fmt_dt(dt):
    return None if dt is None else dt.isoformat().replace('+00:00', 'Z')


# Task deadline + tracking issue (#3102). A deadline is an absolute instant, so
# the UTC offset is mandatory: `parse_dt` reads a naive timestamp as UTC, which
# for a deadline written in local time would end the task nine hours off. The
# shape is deliberately narrow (`T` separator, minutes required, `Z` or
# `±HH:MM`) and every field is range-checked by the pattern itself, so every
# supported Python parses it the same way: `datetime.fromisoformat` accepts
# hour 24 (end of day) from Python 3.14 on and rejects it before. The schema carries
# the same two patterns; agent_cron_schema_test pins that they stay equal.
DEADLINE_PATTERN = (
    r'^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])T([01][0-9]|2[0-3]):[0-5][0-9](:[0-5][0-9])?(Z|[+-]([01][0-9]|2[0-3]):[0-5][0-9])$'
)
_ISSUE_OWNER = r'[A-Za-z0-9][A-Za-z0-9-]{0,38}'
_ISSUE_REPO = r'[A-Za-z0-9._-]{1,100}'
_ISSUE_NUMBER = r'[1-9][0-9]{0,9}'
TRACKING_ISSUE_PATTERN = f'^{_ISSUE_OWNER}/{_ISSUE_REPO}#{_ISSUE_NUMBER}$'
_DEADLINE_RX = re.compile(DEADLINE_PATTERN[1:-1])
_TRACKING_ISSUE_RX = re.compile(f'({_ISSUE_OWNER})/({_ISSUE_REPO})#({_ISSUE_NUMBER})')


def parse_deadline(value, field='deadline'):
    """Parse a task deadline into an aware UTC datetime (None when unset).

    Fail-closed: anything but ``YYYY-MM-DDTHH:MM[:SS]`` followed by ``Z`` or an
    explicit ``±HH:MM`` offset raises ``ValueError`` — including a naive
    timestamp and a calendar date that does not exist.
    """
    if value is None:
        return None
    if not isinstance(value, str) or _DEADLINE_RX.fullmatch(value) is None:
        raise ValueError(
            f'{field} must be an ISO8601 timestamp with an explicit UTC offset or Z '
            f'(YYYY-MM-DDTHH:MM[:SS]+HH:MM): {value!r}'
        )
    text = value[:-1] + '+00:00' if value.endswith('Z') else value
    try:
        return datetime.fromisoformat(text).astimezone(timezone.utc)
    except (ValueError, OverflowError) as e:
        raise ValueError(f'{field} is not a valid timestamp: {value!r}') from e


def parse_tracking_issue(value, field='trackingIssue'):
    """Split ``owner/repo#N`` into ``(owner/repo, N)``; ``ValueError`` otherwise."""
    match = _TRACKING_ISSUE_RX.fullmatch(value) if isinstance(value, str) else None
    # `.`/`..` are not repository names and would rewrite the API path.
    if match is None or match.group(2) in ('.', '..'):
        raise ValueError(f'{field} must look like owner/repo#N: {value!r}')
    return f'{match.group(1)}/{match.group(2)}', int(match.group(3))
