#!/usr/bin/env python3
# agent_cron.py — Python implementation for the ccc-node agent-cron CLI.
#
# scripts/agent-cron.sh is intentionally kept as a compatibility wrapper for
# existing docs, commands, and systemd units. New code should target this Python
# entrypoint directly when possible.
import os as _os
import contextlib
import shlex as _shlex
import sys as _sys
from pathlib import Path as _Path

_USAGE = "Usage: agent-cron.sh [list|validate|status] [--store PATH] [--json]\n       agent-cron.sh add [--at ISO8601] <task-id> --schedule EXPR --prompt TEXT [--name N] [--timezone IANA] [--notify none|owner|owner-on-failure|telegram-chat|telegram-chat-on-failure] [--notify-chat-id ID] [--allowed-tools a,b] [--success-exit-codes 0,1] [--permission-mode M] [--catch-up-policy P] [--max-catchup N] [--lock-timeout-sec N] [--anchor-at ISO] [--not-before ISO] [--max-runs N] [--deadline ISO8601-with-offset] [--tracking-issue OWNER/REPO#N] [--on-end report|none] [--failure-alert-after N] [--failure-tier action|info|notice] [--keep-after-run] [--disabled] [--argv WORD ...] [--cwd DIR] [--model M] [--timeout-sec N] [--output-max-bytes N] [--json]\n       agent-cron.sh edit <task-id> [same flags as add; set-only partial update] [--json]\n       agent-cron.sh remove|enable|disable <task-id> [--json]\n       agent-cron.sh due [--store PATH] [--at ISO8601] [--json]\n       agent-cron.sh lock <task-id> --action acquire|release|probe --run-id ID [--scheduled-at ISO8601] [--at ISO8601] [--json]\n       agent-cron.sh run <task-id> --dry-run [--at ISO8601] [--json]\n       agent-cron.sh scheduler --dry-run|--execute [--at ISO8601] [--max-runs N] [--json]\n\nImplemented slices:\n- list/validate: inspect and validate the task definition store.\n- due: read-only dry-run schedule resolver. It reports due tasks, missed windows,\n  catch-up policy, retryEligibleAt state, and lock paths, but never executes\n  prompts or writes state.\n- lock: local atomic task-lock acquire/release/probe primitives only. It writes\n  lock files under the task store's sibling locks/ directory, but never executes\n  prompts, sends notifications, installs schedulers, or updates task history.\n- run --dry-run: read-only execution-plan preview. It combines due, lock probe,\n  task policy, and headless command metadata, but never acquires locks, executes\n  prompts, sends notifications, installs schedulers, or updates task history.\n- scheduler --dry-run: read-only single-tick scheduler plan. It reports which\n  tasks would run or skip, including retry-due tasks, but never installs timers,\n  acquires locks, executes prompts, writes task state, or sends notifications.\n- scheduler --execute: explicit one-shot scheduler executor for approved live/systemd\n  use. It runs at most --max-runs due/retry-due tasks through the existing run path;\n  it never installs timers or edits crontab/systemd. Each tick also ends the tasks whose\n  deadline has passed: it disables them and, for onEnd=report, posts one end-report\n  comment (counts, ids and timestamps only) on the task's trackingIssue through gh.\n  A task registered (add/edit) with a deadline that is still ahead and a trackingIssue\n  also gets one reservation comment there, posted by the next tick: the end date/time,\n  what happens at the end and how a failure is classified.\n- run: explicit manual execution for due enabled tasks. It acquires the task lock,\n  invokes ccc-headless, records lastRunAt/lastStatus/lastRunId, writes a\n  redacted owner-only bridge spool entry when notify=owner (alias: telegram-owner), appends a\n  bounded runHistory entry, records retryState/retryEligibleAt on failure (a prompt task's\n  auth_failed/cli_missing skips the retry and alerts at once), clears retryState on success, and releases the lock in all normal failure/success\n  paths. Failed runs get a bounded failureClass\n  (auth_failed|cli_missing|timeout|other) in failure-alarm.json next to the\n  store (never in tasks.json); after N consecutive failures (failureAlertAfter,\n  default 3, 0 disables) one owner alarm is spooled regardless of notify;\n  a failing prompt run with no prompt success for more than 7 days (CCC_AGENT_CRON_PROMPT_STALE_DAYS,\n  0 disables) spools one node stale alarm per stale stretch. It still does not call Telegram\n  or provider APIs, install schedulers, mutate crontab/systemd, or touch remotes.\n\nNo direct Telegram/API send, scheduler bootstrap, systemd/crontab writes,\nprovider sends, or remote-node actions are performed by agent-cron itself. The one\nexception is opt-in per task and made only by scheduler --execute, through gh, on the\ntask's trackingIssue: the reservation comment after a task is registered with a\ndeadline and a trackingIssue, and the onEnd=report end-report comment once that\ndeadline has passed. add/edit themselves stay store-only.\n"


def _die(message, code=2):
    print(message, file=_sys.stderr)
    raise SystemExit(code)


def _bootstrap_cli(argv=None):
    argv = list(_sys.argv[1:] if argv is None else argv)
    home = _Path(_os.environ.get('HOME', str(_Path.home()))).expanduser()
    store_value = _os.environ.get('CCC_AGENT_CRON_STORE') or str(home / '.claude' / 'state' / 'agent-cron' / 'tasks.json')
    cmd_value = argv.pop(0) if argv else 'list'
    json_value = False
    at_value = ''
    extra = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == '--json':
            json_value = True
        elif arg == '--store':
            i += 1
            if i >= len(argv) or not argv[i]:
                _die('--store requires a path')
            store_value = argv[i]
        elif arg == '--at':
            i += 1
            if i >= len(argv) or not argv[i]:
                _die('--at requires an ISO8601 timestamp')
            at_value = argv[i]
        elif arg in ('-h', '--help'):
            print(_USAGE, end='')
            raise SystemExit(0)
        else:
            extra = argv[i:]
            break
        i += 1

    if cmd_value not in (
        'list', 'validate', 'status', 'due', 'lock', 'run', 'scheduler',
        'add', 'edit', 'remove', 'enable', 'disable',
    ):
        if cmd_value in ('execute', 'install'):
            _die(f'agent-cron {cmd_value} is not implemented in this read-only slice; no filesystem changes were made.', 2)
        _die(f'Unknown command: {cmd_value}', 2)

    return {
        'store': store_value,
        'json': json_value,
        'command': cmd_value,
        'at': at_value,
        'script_root': str(_Path(__file__).resolve().parents[1]),
        'extra_args': ' '.join(_shlex.quote(x) for x in extra),
    }

import hashlib
import json
import importlib.util
import os
import re
import shlex
import signal
import socket
import stat as _stat
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Pure schedule + retry helpers live in agent_cron_lib (no side effects, unit
# tested directly). This composition root is also import-safe; only main()
# parses arguments and dispatches commands.
from agent_cron_lib import (  # noqa: E402
    OCCURRENCE_SCAN_LIMIT,
    parse_dt,
    parse_schedule,
    retry_view,
    apply_retry_transition,
    IMMEDIATE_ALERT_FAILURE_CLASSES,
    success_exit_codes,
    schedule_occurrences,
    next_after,
    fmt_dt,
    parse_deadline,
    parse_tracking_issue,
)
from agent_cron_schema import validate_store  # noqa: E402
from agent_cron_alarm import (  # noqa: E402
    alarm_text,
    classify_failure,
    condition_marker,
    lingering_result,
    dead_lock_text,
    dead_lock_transition,
    node_transition,
    resolve_dead_lock_seconds,
    resolve_stale_days,
    resolve_threshold,
    stale_transition,
    task_transition,
    trailing_failures,
    with_condition_markers,
)
from agent_cron_model import normalize, task_by_id  # noqa: E402
from agent_cron_repository import (  # noqa: E402
    load_doc as load_store,
    write_doc as write_store,
)
from agent_cron_question import (  # noqa: E402
    QUESTION_EVENT,
    load_scanner,
    question_text,
)
import ccc_secure_fs as _secure_fs  # noqa: E402

script_root = Path(__file__).resolve().parents[1]
_canonical_redaction = None
_redaction_source = script_root / 'bridge' / 'utils' / 'redaction.py'
if _redaction_source.is_file():
    try:
        # Load the canonical file from this exact checkout.  The bridge uses a
        # setuptools package-dir mapping, so an unpackaged checkout cannot be
        # imported as ``telegram_bot`` merely by changing PYTHONPATH.
        _redaction_spec = importlib.util.spec_from_file_location(
            '_ccc_agent_cron_redaction', _redaction_source
        )
        if _redaction_spec is not None and _redaction_spec.loader is not None:
            _candidate_redaction = importlib.util.module_from_spec(_redaction_spec)
            _redaction_spec.loader.exec_module(_candidate_redaction)
            _canonical_redaction = _candidate_redaction
    except Exception:
        # A scheduled run may continue, but owner notification must fail closed
        # below when redaction cannot be guaranteed.
        _canonical_redaction = None
_scan_question = load_scanner(script_root)
store = Path(
    os.environ.get('CCC_AGENT_CRON_STORE')
    or Path.home() / '.claude' / 'state' / 'agent-cron' / 'tasks.json'
).expanduser()
json_out = False
cmd = 'list'
at_raw = ''
extra_args = ''


def load_doc():
    return load_store(store)


def store_lock_path():
    base = store.parent if str(store.parent) != '.' else Path.cwd()
    return base / 'locks' / 'store.lock'


@contextlib.contextmanager
def store_lock():
    """Serialize the whole read-modify-write of the task store.

    write_doc replaces the file atomically, so the store is never torn — but
    every writer previously did load -> mutate -> write with no mutual
    exclusion, so two writers could interleave and the later write would drop
    the earlier one's change entirely (a lost update, not corruption). Observed
    on sogyo: `add` printed OK while a scheduler tick, holding a doc it had read
    beforehand, wrote it back over the new task.

    flock is used rather than the O_EXCL run locks: the kernel releases it when
    the process exits, so a crash cannot leave a stale lock that wedges every
    later mutation.
    """
    path = store_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _secure_fs.flock_guard(path, blocking=True):
        yield


# Fields a run owns. Everything else on the task (schedule, prompt, enabled,
# payload) belongs to whoever edits it, and must survive a concurrent run.
RUN_STATE_FIELDS = (
    'runHistory', 'retryState', 'lastRunAt', 'lastStatus', 'lastRunId', 'runCount',
)


def commit_run_state(task_id, task, disable=False):
    """Persist one run's outcome without clobbering concurrent edits.

    The scheduler executes headless work between reading the store and writing
    it back — often for minutes — so it cannot hold the lock across that window.
    Instead it re-reads under the lock at write time and projects only the run
    fields onto the fresh task, leaving any edit made meanwhile intact. Returns
    False only when the task was removed while the run was in flight. Store
    load failures raise so run_execute quarantines the completed occurrence
    instead of releasing it for duplicate execution.
    """
    with store_lock():
        fresh, errors = load_doc()
        if errors:
            detail = '; '.join(str(error) for error in errors)
            raise RuntimeError(f'task store load failed during run-state commit: {detail[:2000]}')
        if not isinstance(fresh, dict):
            raise RuntimeError('task store load failed during run-state commit: root is not an object')
        target = task_by_id(fresh, task_id)
        if target is None:
            return False
        for field in RUN_STATE_FIELDS:
            if field in task:
                target[field] = task[field]
            else:
                target.pop(field, None)
        # A run may only ever disable a task (one-shot completion, run limit
        # reached) — never re-enable one — so this cannot revive something an
        # operator disabled while the run was in flight.
        if disable:
            target['enabled'] = False
        write_store(store, fresh)
        return True


def lock_path(task_id):
    base = store.parent if str(store.parent) != '.' else Path.cwd()
    return base / 'locks' / f'{task_id}.lock'


def lock_guard_path(task_id):
    return lock_path(task_id).with_suffix('.guard')


@contextlib.contextmanager
def task_lock_guard(task_id):
    """Serialize ownership checks and mutations for one task lock."""
    path = lock_guard_path(task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _secure_fs.flock_guard(path, blocking=True):
        yield


_boot_id_cache = None


def boot_id():
    # Process-invariant, so read /proc once: lock_status() consults it for
    # every task on every plan, which used to re-read the file each time.
    global _boot_id_cache
    if _boot_id_cache is None:
        try:
            _boot_id_cache = Path('/proc/sys/kernel/random/boot_id').read_text(encoding='utf-8').strip()
        except OSError:
            _boot_id_cache = ''
    return _boot_id_cache


def read_lock(task_id):
    path = lock_path(task_id)
    if not path.exists():
        return None, None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            data = {'raw': data}
    except Exception as e:
        data = {'error': f'invalid lock JSON: {e}'}
    return path, data


def lock_age(lock, at):
    try:
        acquired = parse_dt(lock.get('acquiredAt'), 'acquiredAt')
    except Exception:
        return None
    if acquired is None:
        return None
    return max(0, int((at - acquired).total_seconds()))


def _holder_process_gone(pid):
    """True only when the recorded holder pid provably no longer exists.

    Observability only: the tested lock contract makes bootId change and the
    opt-in lockTimeoutSec the ONLY staleness sources (a same-boot lock is
    never stolen, even from a SIGKILL'd holder — a wrong liveness guess must
    not double-run a task). This surfaces the dead-holder condition in
    lock_status output so an operator/doctor can release deliberately.
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def lock_status(task_id, task, at):
    path, lock = read_lock(task_id)
    base = {'lockPath': str(lock_path(task_id)), 'lockState': 'free'}
    if lock is None:
        return base
    timeout = task.get('lockTimeoutSec', 0) if isinstance(task, dict) else 0
    age = lock_age(lock, at)
    current_boot = boot_id()
    quarantined = lock.get('state') == 'persist-failed'
    stale = bool(lock.get('error'))
    if not stale and not quarantined and lock.get('bootId') and current_boot and lock.get('bootId') != current_boot:
        stale = True
    if not stale and not quarantined and timeout and age is not None and age > timeout:
        stale = True
    holder_alive = None
    if lock.get('bootId') and current_boot and lock.get('bootId') == current_boot:
        holder_alive = not _holder_process_gone(lock.get('pid'))
    state = 'stale' if stale else ('persist-failed' if quarantined else 'held')
    base.update({'lockState': state, 'holder': lock, 'lockAgeSec': age, 'lockTimeoutSec': timeout})
    if holder_alive is not None:
        # A held lock whose same-boot holder pid no longer exists will never
        # be released by that holder; surface it so `lock --action release`
        # or a lockTimeoutSec can be applied deliberately.
        base['holderAlive'] = holder_alive
    return base


def write_lock(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(str(path), flags, 0o600)
    try:
        os.write(fd, (json.dumps(payload, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8'))
    finally:
        os.close(fd)


def replace_lock(path, payload):
    """Atomically replace an owned lock record without a torn JSON window."""
    _secure_fs.atomic_write_text(
        path,
        json.dumps(payload, ensure_ascii=False, sort_keys=True) + '\n',
        mode=0o600,
        durable=False,
    )


def parse_lock_args():
    args = shlex.split(extra_args)
    if not args:
        raise ValueError('lock requires a task id')
    task_id = args[0]
    action = 'probe'
    run_id = ''
    scheduled_at = ''
    at_value = at_raw
    local_json = json_out
    i = 1
    while i < len(args):
        a = args[i]
        if a == '--json':
            local_json = True
        elif a == '--action':
            i += 1
            if i >= len(args):
                raise ValueError('--action requires a value')
            action = args[i]
        elif a == '--run-id':
            i += 1
            if i >= len(args):
                raise ValueError('--run-id requires a value')
            run_id = args[i]
        elif a == '--scheduled-at':
            i += 1
            if i >= len(args):
                raise ValueError('--scheduled-at requires a value')
            scheduled_at = args[i]
        elif a == '--at':
            i += 1
            if i >= len(args):
                raise ValueError('--at requires a value')
            at_value = args[i]
        else:
            raise ValueError(f'unsupported lock argument: {a}')
        i += 1
    if action not in {'probe', 'acquire', 'release'}:
        raise ValueError('--action must be one of acquire, release, probe')
    if action in {'acquire', 'release'} and not run_id:
        raise ValueError('--run-id is required for acquire/release')
    return task_id, action, run_id, scheduled_at, at_value, local_json


def emit_lock(result, as_json):
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"agent-cron lock {result.get('taskId')}: {result.get('lockState')} ok={str(result.get('ok')).lower()}")


def lock_command_guarded(task_id, action, run_id, scheduled_at, at, as_json, task):
    """Apply one CLI lock operation while task_lock_guard is held."""
    path = lock_path(task_id)
    status = lock_status(task_id, task, at)
    result = {'ok': True, 'taskId': task_id, 'action': action, **status}
    if action == 'probe':
        return result, as_json, 0
    if action == 'release':
        holder = status.get('holder') or {}
        if status['lockState'] == 'free':
            result.update({'lockState': 'free', 'ok': True})
            return result, as_json, 0
        if holder.get('runId') != run_id:
            result.update({'ok': False, 'lockState': 'release-mismatch', 'runId': run_id})
            return result, as_json, 1
        path.unlink()
        result.update({'ok': True, 'lockState': 'released', 'runId': run_id})
        return result, as_json, 0
    # acquire
    reclaimed = False
    if status['lockState'] in {'held', 'persist-failed'}:
        result.update({'ok': False, 'lockState': status['lockState'], 'runId': run_id})
        return result, as_json, 1
    if status['lockState'] == 'stale':
        stale_path = path.with_name(f'{path.name}.stale.{int(at.timestamp())}.{os.getpid()}')
        try:
            path.rename(stale_path)
        except FileNotFoundError:
            # Another reclaimer won the same stale lock between lock_status()
            # above and this rename.  acquire_for_run_guarded() has always
            # handled that race; the operator CLI did not, so it fell through
            # to the top-level `except Exception` and reported a bare error
            # with no taskId/lockState for the operator to act on.
            after = lock_status(task_id, task, at)
            return {'ok': False, 'taskId': task_id, 'action': action, **after, 'runId': run_id}, as_json, 1
        except OSError as e:
            return {'ok': False, 'taskId': task_id, 'action': action, 'lockState': 'error',
                    'error': str(e), 'runId': run_id}, as_json, 1
        reclaimed = True
    payload = {
        'taskId': task_id,
        'runId': run_id,
        'pid': os.getpid(),
        'host': socket.gethostname(),
        'bootId': boot_id(),
        'acquiredAt': fmt_dt(at),
        'scheduledAt': scheduled_at or fmt_dt(at),
    }
    try:
        write_lock(path, payload)
    except FileExistsError:
        after = lock_status(task_id, task, at)
        return {'ok': False, 'taskId': task_id, 'action': action, **after, 'runId': run_id}, as_json, 1
    result = {
        'ok': True,
        'taskId': task_id,
        'action': action,
        'lockPath': str(path),
        'lockState': 'acquired',
        'runId': run_id,
        'reclaimedStale': reclaimed,
        'holder': payload,
    }
    return result, as_json, 0


def lock_command(data):
    try:
        task_id, action, run_id, scheduled_at, at_value, as_json = parse_lock_args()
        at = parse_dt(at_value, '--at') if at_value else datetime.now(timezone.utc).replace(second=0, microsecond=0)
        task = task_by_id(data, task_id)
        if not task:
            return {'ok': False, 'taskId': task_id, 'lockState': 'unknown-task', 'error': 'task id not found'}, as_json, 1
        with task_lock_guard(task_id):
            return lock_command_guarded(task_id, action, run_id, scheduled_at, at, as_json, task)
    except Exception as e:
        return {'ok': False, 'taskId': None, 'lockState': 'error', 'error': str(e)}, json_out, 1


def due_plan(data):  # noqa: C901 -- #348 baseline hotspot
    try:
        at = parse_dt(at_raw, '--at') if at_raw else datetime.now(timezone.utc).replace(second=0, microsecond=0)
    except Exception as e:
        return {
            'ok': False,
            'store': str(store),
            'at': at_raw,
            'mode': 'dry-run-read-only',
            'tasks': [],
            'errors': [str(e)],
        }
    rows = []
    errors = []
    for idx, task in enumerate(data.get('tasks', [])):
        tid = task.get('id')
        lock = lock_status(tid or f'task-{idx}', task, at)
        run_limit = run_limit_metadata(task)
        configured_enabled = bool(task.get('enabled'))
        # #3102: past its deadline a task never runs again, whether or not a
        # tick has ended it yet. A deadline that cannot be read fails closed.
        try:
            deadline, deadline_error = task_deadline(task), None
        except ValueError as e:
            deadline, deadline_error = None, e
        deadline_passed = deadline is not None and at > deadline
        effective_enabled = (configured_enabled and not run_limit['reached']
                             and not deadline_passed and deadline_error is None)
        row = {
            'id': tid,
            'enabled': effective_enabled,
            'configuredEnabled': configured_enabled,
            'schedule': task.get('schedule'),
            'timezone': task.get('timezone', 'UTC'),
            'catchUpPolicy': task.get('catchUpPolicy', 'skip'),
            'maxCatchup': task.get('maxCatchup', 1),
            'lastRunAt': task.get('lastRunAt'),
            'notBefore': task.get('notBefore'),
            'maxRuns': task.get('maxRuns'),
            'runCount': task.get('runCount', 0),
            'deadline': task.get('deadline'),
            'trackingIssue': task.get('trackingIssue'),
            'onEnd': task.get('onEnd'),
            'end': end_view(task),
            'reservation': reservation_view(task, at),
            'retryEligibleAt': None,
            'retryAttempt': None,
            'due': False,
            'dueCount': 0,
            'missedRuns': 0,
            'missedRunsTruncated': False,
            'occurrenceScanLimit': OCCURRENCE_SCAN_LIMIT,
            'scheduledAt': None,
            'nextDueAt': None,
            'lockPath': lock['lockPath'],
            'lockState': lock['lockState'],
            'runLimit': run_limit,
            'status': 'run-limit-reached' if run_limit['reached'] else (
                'disabled' if not configured_enabled else (
                    'deadline-passed' if deadline_passed else 'idle')),
        }
        for k in ('holder', 'lockAgeSec', 'lockTimeoutSec', 'holderAlive'):
            if k in lock:
                row[k] = lock[k]
        try:
            if deadline_error is not None:
                raise deadline_error
            spec = parse_schedule(task.get('schedule') or '', task.get('timezone', 'UTC'))
            row['scheduleKind'] = spec.get('kind', 'cron')
            last = parse_dt(task.get('lastRunAt'), f'tasks[{idx}].lastRunAt')
            not_before = parse_dt(task.get('notBefore'), f'tasks[{idx}].notBefore')
            anchor = parse_dt(task.get('anchorAt'), f'tasks[{idx}].anchorAt')
            if not_before is not None and at < not_before:
                row['status'] = 'not-before' if effective_enabled else row['status']
                if spec.get('kind') == 'interval' and anchor is None:
                    row['nextDueAt'] = fmt_dt(not_before)
                else:
                    row['nextDueAt'] = fmt_dt(next_after(spec, not_before - timedelta(seconds=1), anchor))
                rows.append(row)
                continue
            occurrence_floor = last
            free_interval = spec.get('kind') == 'interval' and anchor is None and last is None
            if not_before is not None and not free_interval:
                activation_floor = not_before - timedelta(seconds=1)
                if occurrence_floor is None or occurrence_floor < activation_floor:
                    occurrence_floor = activation_floor
            occurrences, truncated = schedule_occurrences(spec, occurrence_floor, at, anchor)
            raw_missed = len(occurrences)
            row['missedRunsTruncated'] = truncated
            policy = task.get('catchUpPolicy', 'skip')
            max_catch = task.get('maxCatchup', 1)
            if effective_enabled and raw_missed > 0:
                row['due'] = True
                row['scheduledAt'] = fmt_dt(occurrences[-1])
                if policy == 'all':
                    row['dueCount'] = min(raw_missed, max_catch)
                else:
                    row['dueCount'] = 1
                row['missedRuns'] = max(0, raw_missed - row['dueCount'])
                if row['lockState'] == 'persist-failed':
                    row['status'] = 'persist-failed'
                elif row['lockState'] == 'held':
                    row['status'] = 'locked'
                elif row['lockState'] == 'stale':
                    row['status'] = 'stale-lock'
                else:
                    row['status'] = 'due'
            retry = retry_view(task, at)
            if retry:
                row['retryEligibleAt'] = retry.get('retryEligibleAt')
                row['retryAttempt'] = retry.get('retryAttempt')
                if not retry.get('valid', True):
                    row['retryError'] = retry.get('error')
                elif effective_enabled and not row['due']:
                    if retry.get('ready'):
                        row['due'] = True
                        row['dueCount'] = 1
                        row['scheduledAt'] = retry['state'].get('scheduledAt')
                        row['status'] = 'retry-due'
                        if row['lockState'] == 'persist-failed':
                            row['status'] = 'persist-failed'
                        elif row['lockState'] == 'held':
                            row['status'] = 'locked'
                        elif row['lockState'] == 'stale':
                            row['status'] = 'stale-lock'
                    elif retry.get('waiting'):
                        row['status'] = 'retry-wait'
                    elif retry.get('exhausted'):
                        row['status'] = 'retry-exhausted'
            row['nextDueAt'] = fmt_dt(next_after(spec, at, anchor))
        except Exception as e:
            row['status'] = 'invalid-schedule'
            row['error'] = str(e)
            errors.append(f'{tid}: {e}')
        rows.append(row)
    return {'ok': not errors, 'store': str(store), 'at': fmt_dt(at), 'mode': 'dry-run-read-only', 'tasks': rows, 'errors': errors}




def parse_scheduler_args():
    args = shlex.split(extra_args)
    dry_run = False
    execute = False
    at_value = at_raw
    local_json = json_out
    max_runs = 10
    i = 0
    while i < len(args):
        a = args[i]
        if a == '--dry-run':
            dry_run = True
        elif a == '--execute':
            execute = True
        elif a == '--json':
            local_json = True
        elif a == '--max-runs':
            i += 1
            if i >= len(args):
                raise ValueError('--max-runs requires a value')
            max_runs = int(args[i])
        elif a == '--at':
            i += 1
            if i >= len(args):
                raise ValueError('--at requires a value')
            at_value = args[i]
        else:
            raise ValueError(f'unsupported scheduler argument: {a}')
        i += 1
    if dry_run and execute:
        raise ValueError('scheduler accepts only one of --dry-run or --execute')
    if max_runs < 1 or max_runs > 100:
        raise ValueError('--max-runs must be an integer from 1 to 100')
    return dry_run, execute, at_value, local_json, max_runs


def _status_health(status, row, last_status):
    if status == 'disabled':
        return 'disabled'
    if status in {'run-limit-reached', 'deadline-passed'}:
        return 'completed'
    if status in {'locked', 'stale-lock'}:
        return 'locked'
    if status == 'persist-failed':
        return 'failed'
    if status == 'retry-exhausted':
        return 'retry-exhausted'
    if status == 'retry-wait':
        return 'retry-wait'
    if status in {'due', 'retry-due'}:
        return 'due'
    if status == 'invalid-schedule' or row.get('error'):
        return 'invalid'
    if last_status in {'failed', 'error'}:
        return 'failed'
    return 'healthy'


def agent_cron_status(data):
    plan = due_plan(data)
    # One pass instead of a task_by_id() linear scan per plan row; first task
    # wins on a duplicate id, mirroring task_by_id().
    tasks_by_id = {}
    for candidate in data.get('tasks', []):
        if isinstance(candidate, dict):
            tasks_by_id.setdefault(candidate.get('id'), candidate)
    tasks = []
    counts = {
        'total': 0,
        'healthy': 0,
        'due': 0,
        'retry_wait': 0,
        'retry_exhausted': 0,
        'failed': 0,
        'locked': 0,
        'disabled': 0,
        'invalid': 0,
        'completed': 0,
    }
    for row in plan.get('tasks', []):
        status = row.get('status') or 'unknown'
        task_id = row.get('id')
        task = tasks_by_id.get(task_id) if task_id else None
        last_status = task.get('lastStatus') if isinstance(task, dict) else None
        last_exit = None
        if isinstance(task, dict):
            history = task.get('runHistory')
            if isinstance(history, list) and history and isinstance(history[-1], dict):
                last_exit = history[-1].get('exitCode')
        health = _status_health(status, row, last_status)
        counts['total'] += 1
        if health == 'retry-wait':
            counts['retry_wait'] += 1
        elif health == 'retry-exhausted':
            counts['retry_exhausted'] += 1
        else:
            counts[health] = counts.get(health, 0) + 1
        tasks.append({
            'id': task_id,
            'node': node_name(),
            'health': health,
            'status': status,
            'enabled': row.get('enabled'),
            'lastStatus': last_status,
            'lastExitCode': last_exit,
            'lastRunAt': task.get('lastRunAt') if isinstance(task, dict) else None,
            'lastRunId': task.get('lastRunId') if isinstance(task, dict) else None,
            'scheduledAt': row.get('scheduledAt'),
            'nextDueAt': row.get('nextDueAt'),
            'retryEligibleAt': row.get('retryEligibleAt'),
            'retryAttempt': row.get('retryAttempt'),
            'retryExhausted': health == 'retry-exhausted',
            'lockState': row.get('lockState'),
            'lockPath': row.get('lockPath'),
            'deadline': row.get('deadline'),
            'end': row.get('end'),
            'reservation': row.get('reservation'),
            'error': row.get('error'),
        })
    return {
        'ok': plan.get('ok', False) and counts['invalid'] == 0,
        'mode': 'status-read-only',
        'store': str(store),
        'at': plan.get('at'),
        'summary': counts,
        'tasks': tasks,
        'errors': plan.get('errors', []),
        'mutations': mutation_flags(False, False, False),
    }


def emit_status(result, as_json):
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    print('# agent-cron status\n')
    print(f"- store: `{result.get('store')}`")
    print(f"- at: `{result.get('at') or ''}`")
    print('- mode: read-only; no task execution, lock acquire, spool write, scheduler install, or state writes\n')
    print('| id | health | last status | exit | retry | next due | lock |')
    print('|---|---|---|---|---|---|---|')
    for t in result.get('tasks', []):
        retry = t.get('retryEligibleAt') or ('exhausted' if t.get('retryExhausted') else '')
        exit_code = t.get('lastExitCode')
        exit_str = '' if exit_code is None else str(exit_code)
        print(f"| `{t.get('id')}` | `{t.get('health')}` | `{t.get('lastStatus') or ''}` | `{exit_str}` | `{retry}` | `{t.get('nextDueAt') or ''}` | `{t.get('lockState')}` |")


def scheduler_actions(plan):
    actions = []
    for row in plan.get('tasks', []):
        status = row.get('status')
        lock_state = row.get('lockState')
        action = 'skip'
        reason = status or 'unknown'
        if not row.get('enabled'):
            reason = status if status in {'run-limit-reached', 'deadline-passed'} else 'disabled'
        elif row.get('due') and lock_state in {'held', 'persist-failed'}:
            reason = 'persist-failed' if lock_state == 'persist-failed' else 'locked'
        elif row.get('due'):
            action = 'would-run'
            reason = status or 'due'
        elif status == 'retry-wait':
            reason = 'retry-wait'
        elif status == 'retry-exhausted':
            reason = 'retry-exhausted'
        else:
            reason = 'not-due'
        actions.append({
            'taskId': row.get('id'),
            'action': action,
            'reason': reason,
            'status': status,
            'scheduledAt': row.get('scheduledAt'),
            'dueCount': row.get('dueCount', 0),
            'missedRuns': row.get('missedRuns', 0),
            'retryEligibleAt': row.get('retryEligibleAt'),
            'retryAttempt': row.get('retryAttempt'),
            'lockState': lock_state,
            'lockPath': row.get('lockPath'),
            # False only for a same-boot holder pid that provably no longer exists (#2669).
            'holderAlive': row.get('holderAlive'),
            'holder': row.get('holder'),
        })
    return actions


def scheduler_plan(data):
    global at_raw
    try:
        dry_run, execute, at_value, as_json, max_runs = parse_scheduler_args()
        if not dry_run and not execute:
            return {
                'ok': False,
                'mode': 'scheduler-blocked',
                'store': str(store),
                'at': at_value or at_raw,
                'error': 'scheduler requires --dry-run or --execute; no filesystem changes were made',
                'mutations': mutation_flags(False, False, False),
            }, as_json, 2
        old_at = at_raw
        at_raw = at_value or at_raw
        try:
            plan = due_plan(data)
        finally:
            at_raw = old_at
        actions = scheduler_actions(plan)
        if dry_run:
            return {
                'ok': plan.get('ok', False),
                'mode': 'scheduler-dry-run-read-only',
                'store': str(store),
                'at': plan.get('at'),
                'actions': actions,
                'deadlineEnd': deadline_end_preview(data, plan.get('at')),
                'reservation': reservation_preview(data, plan.get('at')),
                'errors': plan.get('errors', []),
                'mutations': mutation_flags(False, False, False),
            }, as_json, 0 if plan.get('ok', False) else 1
        return scheduler_execute(data, plan, actions, at_value, as_json, max_runs)
    except Exception as e:
        return {
            'ok': False,
            'mode': 'scheduler-error',
            'store': str(store),
            'error': str(e),
            'mutations': mutation_flags(False, False, False),
        }, json_out, 1


def scheduler_execute(data, plan, actions, at_value, as_json, max_runs):
    runnable = [a for a in actions if a.get('action') == 'would-run' and a.get('taskId')]
    selected = runnable[:max_runs]
    # Hand each run its already-computed plan row so run_execute does not
    # replan every task per execution; first row wins, mirroring run_plan_for.
    rows_by_id = {}
    for row in plan.get('tasks', []):
        rows_by_id.setdefault(row.get('id'), row)
    results = []
    any_headless = False
    any_spool = False
    any_history = False
    any_lock = False
    any_task_write = False
    # #3102: end the tasks whose deadline has passed before anything runs. The
    # plan above already refuses to run them; this makes the end durable and
    # settles the end report, so an interrupted tick still closed them.
    deadline_end = process_deadlines(data, plan.get('at') or at_value)
    any_task_write = bool(deadline_end.get('ended')) or any(
        report.get('attempt') for report in deadline_end.get('reports') or [])
    # #3102 stage 2: the reservation comments that add/edit left to this tick.
    reservation = process_reservations(data, plan.get('at') or at_value)
    posts = (deadline_end.get('reports') or []) + reservation['comments']
    any_task_write = any_task_write or any(post.get('attempt') for post in reservation['comments'])
    any_spool = any((post.get('alarm') or {}).get('delivery') == 'spooled' for post in posts)
    for action in selected:
        if _TERMINATION['signum'] is not None:
            break  # #2741: asked to stop; the remaining tasks stay due
        result, _json, _rc = run_execute(
            data, action['taskId'], at_value or plan.get('at'), True,
            plan_row=rows_by_id.get(action['taskId']), plan_at=plan.get('at'),
        )
        results.append(result)
        m = result.get('mutations') or {}
        any_headless = any_headless or bool(m.get('headlessExecute'))
        any_spool = any_spool or bool(m.get('pushSpoolWrite'))
        any_history = any_history or bool(m.get('historyAppend'))
        any_lock = any_lock or bool(m.get('lockAcquire'))
        any_task_write = any_task_write or bool(m.get('taskStoreWrite'))
    dead_lock = record_dead_lock_skips(data, actions, plan.get('at') or at_value)
    any_spool = any_spool or bool(dead_lock.get('spooled'))
    terminated = _TERMINATION['signum']
    return {
        'ok': terminated is None,
        'mode': 'scheduler-execute-one-shot',
        **({'terminatedBySignal': terminated} if terminated is not None else {}),
        'deadLockAlarm': dead_lock,
        'deadlineEnd': deadline_end,
        'reservation': reservation,
        'store': str(store),
        'at': plan.get('at'),
        'plannedActions': len(actions),
        'runnableActions': len(runnable),
        'executedActions': len(results),
        'maxRuns': max_runs,
        'truncated': len(runnable) > len(selected),
        'results': results,
        'errors': plan.get('errors', []),
        'mutations': mutation_flags(any_lock, any_task_write, any_headless, any_spool, any_history),
    }, as_json, 0 if terminated is None else 128 + terminated


def emit_scheduler(result, as_json):
    if as_json:
        # One line per --execute tick: the installed timer fires every minute
        # and journald stores every stdout line as its own record, so the
        # indented form cost ~67 records a tick. Same JSON, same fields; the
        # previews a person reads (--dry-run, errors) stay indented.
        ticked = result.get('mode') == 'scheduler-execute-one-shot'
        print(json.dumps(result, ensure_ascii=False, indent=None if ticked else 2))
    else:
        print('# agent-cron scheduler dry-run plan\n')
        print(f"- store: `{result.get('store')}`")
        print(f"- at: `{result.get('at') or ''}`")
        print('- mode: dry-run/read-only; no lock acquire, execution, spool write, scheduler install, systemd/crontab, or state writes\n')
        if result.get('error'):
            print(f"error: {result['error']}")
        else:
            print('| task | action | reason | scheduled at | lock |')
            print('|---|---|---|---|---|')
            for a in result.get('actions', []):
                print(f"| `{a.get('taskId')}` | `{a.get('action')}` | `{a.get('reason')}` | `{a.get('scheduledAt') or ''}` | `{a.get('lockState')}` |")

def parse_run_args():
    args = shlex.split(extra_args)
    if not args:
        raise ValueError('run requires a task id')
    task_id = args[0]
    dry_run = False
    at_value = at_raw
    local_json = json_out
    i = 1
    while i < len(args):
        a = args[i]
        if a == '--dry-run':
            dry_run = True
        elif a == '--json':
            local_json = True
        elif a == '--at':
            i += 1
            if i >= len(args):
                raise ValueError('--at requires a value')
            at_value = args[i]
        else:
            raise ValueError(f'unsupported run argument: {a}')
        i += 1
    return task_id, dry_run, at_value, local_json


def run_plan_for(data, task_id, at_value):
    global at_raw
    old_at = at_raw
    at_raw = at_value or at_raw
    try:
        plan = due_plan(data)
    finally:
        at_raw = old_at
    row = next((t for t in plan.get('tasks', []) if t.get('id') == task_id), None)
    return plan, row


def run_dry_plan(data):
    try:
        task_id, dry_run, at_value, as_json = parse_run_args()
        if not dry_run:
            return run_execute(data, task_id, at_value, as_json)
        task = task_by_id(data, task_id)
        if not task:
            return {'ok': False, 'mode': 'run-dry-run-read-only', 'taskId': task_id, 'error': 'task id not found'}, as_json, 1
        plan, row = run_plan_for(data, task_id, at_value)
        if row is None:
            return {'ok': False, 'mode': 'run-dry-run-read-only', 'taskId': task_id, 'error': 'task id not found in due plan'}, as_json, 1
        notify = task.get('notify', 'none')
        result = {
            'ok': plan.get('ok', False),
            'mode': 'run-dry-run-read-only',
            'store': str(store),
            'at': plan.get('at'),
            'taskId': task_id,
            'due': bool(row.get('due')),
            'status': row.get('status'),
            'scheduledAt': row.get('scheduledAt'),
            'dueCount': row.get('dueCount', 0),
            'missedRuns': row.get('missedRuns', 0),
            'lock': {
                'state': row.get('lockState'),
                'path': row.get('lockPath'),
                'holder': row.get('holder'),
                'probeOnly': True,
            },
            'headless': headless_metadata(task, execute=False),
            'runLimit': run_limit_metadata(task),
            'end': end_metadata(task, plan.get('at')),
            'reservation': reservation_view(task, _as_dt(plan.get('at'))),
            'notification': {
                'policy': notify,
                'canonicalPolicy': canonical_notify(notify),
                'delivery': 'preview-only' if canonical_notify(notify) == 'owner' else 'none',
                'redactProfile': task.get('redactProfile', 'default'),
                'send': False,
            },
            'mutations': mutation_flags(False, False, False),
            'errors': plan.get('errors', []),
        }
        return result, as_json, 0 if result['ok'] else 1
    except Exception as e:
        return {'ok': False, 'mode': 'run-dry-run-read-only', 'taskId': None, 'error': str(e)}, json_out, 1


DEFAULT_PROMPT_TIMEOUT_SEC = 3600
DEFAULT_COMMAND_TIMEOUT_SEC = 600
# Extra seconds the prompt path waits beyond timeoutSec so ccc-headless's own
# `timeout -k 30` fires first and the run is reported as the runner's 124 (#2156).
HEADLESS_TIMEOUT_GRACE_SEC = 60
DEFAULT_OUTPUT_MAX_BYTES = 65536


def task_payload(task):
    payload = task.get('payload') if isinstance(task, dict) else None
    if not isinstance(payload, dict):
        payload = {}
    kind = payload.get('kind') or 'prompt'
    default_timeout = (
        DEFAULT_COMMAND_TIMEOUT_SEC if kind == 'command' else DEFAULT_PROMPT_TIMEOUT_SEC
    )
    timeout = payload.get('timeoutSec')
    if not isinstance(timeout, int) or timeout < 1:
        timeout = default_timeout
    output_cap = payload.get('outputMaxBytes')
    if not isinstance(output_cap, int) or output_cap < 1024:
        output_cap = DEFAULT_OUTPUT_MAX_BYTES
    return {
        'kind': kind,
        'argv': payload.get('argv') or [],
        'cwd': payload.get('cwd'),
        'model': payload.get('model'),
        'timeoutSec': timeout,
        'outputMaxBytes': output_cap,
    }


def headless_metadata(task, execute):
    payload = task_payload(task)
    headless_cmd = os.environ.get('CCC_HEADLESS_CMD') or str(script_root / 'claude' / 'headless.sh')
    meta = {
        'payloadKind': payload['kind'],
        'timeoutSec': payload['timeoutSec'],
        'permissionMode': task.get('permissionMode') or 'default',
        'allowedTools': task.get('allowedTools', []),
        'attachMemory': task.get('attachMemory', []),
        'attachSkills': task.get('attachSkills', []),
        'execute': bool(execute),
    }
    if payload['kind'] == 'command':
        meta['command'] = ' '.join(payload['argv'])
        meta['argvLen'] = len(payload['argv'])
        meta['cwd'] = payload['cwd']
        meta['outputMaxBytes'] = payload['outputMaxBytes']
    else:
        meta['command'] = headless_cmd
        meta['promptBytes'] = len((task.get('prompt') or '').encode('utf-8'))
        if payload['model']:
            meta['model'] = payload['model']
    return meta


def mutation_flags(lock_acquire, task_write, headless_execute, push_spool_write=False, history_append=False):
    return {
        'lockAcquire': bool(lock_acquire),
        'taskStoreWrite': bool(task_write),
        'historyAppend': bool(history_append),
        'pushSpoolWrite': bool(push_spool_write),
        'schedulerInstall': False,
        'headlessExecute': bool(headless_execute),
    }


def write_doc(data):
    write_store(store, data)


def history_attempt(task, scheduled_at):
    attempts = 0
    retry_state = task.get('retryState') if isinstance(task, dict) else None
    if isinstance(retry_state, dict) and retry_state.get('scheduledAt') == scheduled_at:
        attempts = max(attempts, int(retry_state.get('attempt') or 0))
    history = task.get('runHistory', [])
    if isinstance(history, list):
        for item in history:
            if isinstance(item, dict) and item.get('scheduledAt') == scheduled_at:
                attempts = max(attempts, int(item.get('attempt') or 0))
    return attempts + 1


def append_run_history(task, entry):
    history = task.get('runHistory')
    if not isinstance(history, list):
        history = []
    history.append(entry)
    max_history = task.get('maxRunHistory', 20)
    if not isinstance(max_history, int) or max_history < 1:
        max_history = 20
    if max_history > 500:
        max_history = 500
    task['runHistory'] = history[-max_history:]


def run_limit_metadata(task):
    maximum = task.get('maxRuns')
    count = task.get('runCount', 0)
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        count = 0
    return {
        'maxRuns': maximum,
        'runCount': count,
        'remainingRuns': max(0, maximum - count) if isinstance(maximum, int) and not isinstance(maximum, bool) else None,
        'reached': isinstance(maximum, int) and not isinstance(maximum, bool) and count >= maximum,
    }


def apply_run_limit(task):
    if not isinstance(task.get('maxRuns'), int) or isinstance(task.get('maxRuns'), bool):
        if task.get('deadline'):
            # #3102: the end report states how often the task ran, and
            # runHistory keeps only the newest maxRunHistory entries. Count
            # every run of a deadline task too; without maxRuns the count
            # limits nothing. Capped at the schema maximum so a long watch
            # can never make its own store invalid.
            task['runCount'] = min(run_limit_metadata(task)['runCount'] + 1, RUN_COUNT_MAX)
        return run_limit_metadata(task)
    task['runCount'] = run_limit_metadata(task)['runCount'] + 1
    limit = run_limit_metadata(task)
    if limit['reached']:
        task['enabled'] = False
        task.pop('retryState', None)
    return limit


def acquire_for_run_guarded(task_id, task, run_id, scheduled_at, at):
    """Acquire a run lock while task_lock_guard is held."""
    path = lock_path(task_id)
    status = lock_status(task_id, task, at)
    if status['lockState'] in {'held', 'persist-failed'}:
        return False, {'state': status['lockState'], 'path': str(path), 'holder': status.get('holder')}
    if status['lockState'] == 'stale':
        stale_path = path.with_name(f'{path.name}.stale.{int(at.timestamp())}.{os.getpid()}')
        try:
            path.rename(stale_path)
        except FileNotFoundError:
            after = lock_status(task_id, task, at)
            return False, {'state': after.get('lockState', 'held'), 'path': str(path), 'holder': after.get('holder')}
        except OSError as e:
            return False, {'state': 'error', 'path': str(path), 'error': str(e)}
    payload = {
        'taskId': task_id,
        'runId': run_id,
        'pid': os.getpid(),
        'host': socket.gethostname(),
        'bootId': boot_id(),
        'acquiredAt': fmt_dt(at),
        'scheduledAt': scheduled_at or fmt_dt(at),
    }
    try:
        write_lock(path, payload)
    except FileExistsError:
        after = lock_status(task_id, task, at)
        return False, {'state': after.get('lockState', 'held'), 'path': str(path), 'holder': after.get('holder')}
    return True, {'state': 'acquired', 'path': str(path), 'holder': payload}


def acquire_for_run(task_id, task, run_id, scheduled_at, at):
    with task_lock_guard(task_id):
        return acquire_for_run_guarded(task_id, task, run_id, scheduled_at, at)


def release_for_run(task_id, run_id):
    with task_lock_guard(task_id):
        path, lock = read_lock(task_id)
        if lock is None:
            return {'ok': True, 'state': 'free'}
        if lock.get('runId') != run_id:
            return {'ok': False, 'state': 'release-mismatch', 'holder': lock}
        path.unlink()
        return {'ok': True, 'state': 'released'}


def quarantine_persist_failure(task_id, run_id, at):
    """Retain a non-expiring lock after a run-state write failure.

    The headless work and notification have already happened.  Releasing the
    ordinary run lock would let the next scheduler tick execute the same
    occurrence again, while its timeout would eventually reclaim a merely
    retained lock.  Mark this exact run as persist-failed so only an explicit
    matching `agent-cron lock ... --action release --run-id ...` can unblock it.
    """
    with task_lock_guard(task_id):
        path, lock = read_lock(task_id)
        if lock is None:
            return {'ok': False, 'state': 'persist-quarantine-missing', 'path': str(lock_path(task_id))}
        if lock.get('runId') != run_id:
            return {'ok': False, 'state': 'persist-quarantine-mismatch', 'path': str(path), 'holder': lock}
        quarantined = {
            **lock,
            'state': 'persist-failed',
            'persistFailedAt': fmt_dt(at),
        }
        try:
            replace_lock(path, quarantined)
        except Exception as error:
            return {
                'ok': False,
                'state': 'persist-quarantine-error',
                'path': str(path),
                'error': short_text(str(error)),
            }
        return {'ok': True, 'state': 'persist-failed', 'path': str(path), 'holder': quarantined}


def short_text(text, limit=4000):
    if text is None:
        return ''
    text = str(text)
    return text if len(text) <= limit else text[:limit] + f'\n[truncated {len(text)-limit} chars]'


def _cap_bytes(text, cap):
    raw = (text or '').encode('utf-8', errors='replace')
    if len(raw) <= cap:
        return text or ''
    return raw[:cap].decode('utf-8', errors='ignore') + '\n… [truncated by outputMaxBytes]'


class RunTerminated(BaseException):
    """A termination signal arrived while a task's headless work was running (#2741).

    A BaseException on purpose: the blanket ``except Exception`` handlers around
    a run must not mistake it for a runner error.
    """

    def __init__(self, signum):
        super().__init__(f'terminated by signal {signum}')
        self.signum = signum


# Sticky for the process: once a termination signal was seen no further task
# is started. ``interruptible`` is True only while run_headless waits on its
# child — the one place where waiting can outlive the service manager's stop
# timeout; everywhere else (store commit, lock release, spool write) the signal
# is only noted, so those writes finish instead of being torn in half.
_TERMINATION = {'signum': None, 'interruptible': False}


def _on_terminate(signum, _frame):
    first = _TERMINATION['signum'] is None
    _TERMINATION['signum'] = signum
    if first and _TERMINATION['interruptible']:
        raise RunTerminated(signum)


def install_termination_handler():
    """Handle SIGTERM for the span of one run; returns a restore callable (#2741).

    Without it SIGTERM's default action killed the scheduler between
    ``acquire_for_run`` and the ``finally`` that releases the lock. The unit's
    ``TimeoutStartSec`` (1800 s by default, shorter than a prompt task's 3600 s
    default) and a package upgrade restarting services both send exactly that,
    and each left a dead run lock with no history entry and no notice — the
    2026-11-05 incident (#2669). Installed only around a run, so every other
    subcommand keeps the default action.
    """
    try:
        previous = signal.signal(signal.SIGTERM, _on_terminate)
    except (ValueError, OSError):  # not the main thread / no SIGTERM here
        return lambda: None

    def restore():
        try:
            signal.signal(signal.SIGTERM, previous)
        except (ValueError, OSError, TypeError):
            pass
    return restore


def run_headless_interruptible(task):
    """run_headless, abandoned with RunTerminated when SIGTERM arrives during it."""
    _TERMINATION['interruptible'] = True
    try:
        if _TERMINATION['signum'] is not None:
            raise RunTerminated(_TERMINATION['signum'])
        return run_headless(task)
    finally:
        _TERMINATION['interruptible'] = False


def run_headless(task):
    """Execute the task payload: an agent prompt run or a deterministic command."""
    meta = headless_metadata(task, execute=True)
    payload = task_payload(task)
    if payload['kind'] == 'command':
        argv = payload['argv']
        if not argv:
            raise ValueError("payload kind 'command' requires argv")
        try:
            proc = subprocess.run(
                argv, text=True, input='', capture_output=True,
                cwd=payload['cwd'] or None, timeout=payload['timeoutSec'],
            )
        except subprocess.TimeoutExpired:
            return {**meta, 'exitCode': 124, 'stdout': '',
                    'stderr': f"command timed out after {payload['timeoutSec']}s",
                    'timedOut': True}
        cap = payload['outputMaxBytes']
        captured_stdout = _cap_bytes(proc.stdout, cap)
        captured_stderr = _cap_bytes(proc.stderr, cap)
        # Keep only the fixed-token fleet title from the full captured output.
        # The ordinary headless fields stay at their existing 4000-char cap.
        safe_stdout = redact_for_owner(captured_stdout, len(captured_stdout) + 1024)
        safe_stderr = redact_for_owner(captured_stderr, len(captured_stderr) + 1024)
        diagnostic_title = (
            fleet_diagnostic_title(task.get('id'), 'failed', safe_stdout, safe_stderr)
            if safe_stdout is not None and safe_stderr is not None else None
        )
        return {
            **meta,
            'exitCode': proc.returncode,
            'stdout': short_text(captured_stdout),
            'stderr': short_text(captured_stderr),
            'fleetDiagnosticTitle': diagnostic_title,
        }
    cmd = shlex.split(meta['command'])
    if not cmd:
        raise ValueError('CCC_HEADLESS_CMD resolved to an empty command')
    env = os.environ.copy()
    allowed = task.get('allowedTools', [])
    if allowed:
        env['CCC_ALLOWED_TOOLS'] = ','.join(allowed)
    perm = task.get('permissionMode') or 'default'
    if perm != 'default':
        env['CCC_PERMISSION_MODE'] = perm
    if payload['model']:
        env['CCC_MODEL'] = payload['model']
    # The headless runner wraps the provider CLI in its own `timeout` with a
    # 1500s default (CCC_HEADLESS_TIMEOUT). Without this hand-off a task with
    # timeoutSec > 1500 was killed at 25 minutes regardless (#2156). An
    # explicit CCC_HEADLESS_TIMEOUT in the environment still wins; the outer
    # wait leaves room for the runner's own kill grace (-k 30) so the runner,
    # not this process, reports the timeout with exit 124.
    env.setdefault('CCC_HEADLESS_TIMEOUT', str(payload['timeoutSec']))
    prompt = task.get('prompt') or ''
    try:
        proc = subprocess.run(
            cmd + [prompt], text=True, input='', capture_output=True, env=env,
            timeout=payload['timeoutSec'] + HEADLESS_TIMEOUT_GRACE_SEC,
        )
    except subprocess.TimeoutExpired:
        return {**meta, 'exitCode': 124, 'stdout': '',
                'stderr': f"prompt run timed out after {payload['timeoutSec']}s",
                'timedOut': True}
    return {
        **meta,
        'exitCode': proc.returncode,
        'stdout': short_text(proc.stdout),
        'stderr': short_text(proc.stderr),
    }


def push_spool_dir():
    raw = (
        os.environ.get('CCC_AGENT_CRON_PUSH_SPOOL') or
        os.environ.get('CCC_PUSH_SPOOL') or
        str(Path.home() / '.claude' / 'state' / 'telegram-spool')
    )
    return Path(raw).expanduser()


def safe_name(value):
    return re.sub(r'[^A-Za-z0-9_.-]+', '-', str(value or 'unknown'))[:120] or 'unknown'


_OWNER_REDACTION_HARDENING = (
    # These deliberately remain broader than the canonical credential shapes:
    # the owner spool historically masks short/near-token values and arbitrary
    # long runs even at the cost of false positives.
    re.compile(r'(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}'),
    re.compile(
        r'(?i)\b(?:token|secret|password|passwd|api[_-]?key|authorization)'
        r'\s*[:=]\s*[^\s,;]+'
    ),
    re.compile(
        r'(?i)\b(?:ghp|gho|ghu|ghs|github_pat|sk|xox[baprs])'
        r'-?[A-Za-z0-9_./+=-]{8,}'
    ),
)

# The catch-all: any long run of token-alphabet characters is masked. It stays a
# fail-safe backstop for credential shapes nobody enumerated yet, but it is
# applied through _mask_long_token_run so that filesystem paths inside the run
# survive. Masking paths costs real diagnostics: the 2026-07-30 fleet-doctor
# sweep reported `DRIFT gongmyoung doctor_exit=1 [REDACTED_CREDENTIAL]`, where
# the marker had eaten `runtime=/home/gongmyoung/ccc-node` — the one field that
# identified why those nodes differed. `runtime=/root/ccc-node` (22 chars)
# survived only because it fell under the threshold, so the notification hid
# exactly the non-canonical nodes it was reporting on.
_OWNER_LONG_RUN_MIN = 24
_OWNER_LONG_TOKEN_RUN = re.compile(r'[A-Za-z0-9_./+=-]{%d,}' % _OWNER_LONG_RUN_MIN)
# Fixed public diagnostic vocabulary only; never exempt arbitrary snake_case.
# Credential/assignment redaction still runs before this exact-token exception.
_OWNER_DIAGNOSTIC_CODES = frozenset({"description_trigger_missing"})

# Absolute paths anchored at a real filesystem root. Three constraints keep this
# from becoming a smuggling channel:
#   * the root allowlist — a base64/hex secret would have to begin with exactly
#     `/root/`, `/home/`, `/data/` … to be preserved, rather than merely happening
#     to contain slashes. A URL path (`/v1/<token>`) matches no root either.
#   * `+` and `=` are excluded from segments: they are base64 alphabet/padding
#     characters and never appear in these paths.
#   * every segment must itself stay under the run threshold, and the lookahead
#     forces the match to end on a separator so an over-long segment cannot be
#     partially consumed to sneak under the bound. An over-long leaf therefore
#     falls into the leftover stretch and is masked, keeping the directory
#     structure (the diagnostic part) while masking the high-entropy leaf.
# This yields the invariant worth reviewing against: no stretch of
# _OWNER_LONG_RUN_MIN or more token-alphabet characters survives unmasked, and
# every preserved path segment is shorter than that threshold on its own — so
# nothing survives here that would not already survive as a standalone run.
# If the root list goes stale the path is masked, not leaked; the failure
# direction is safe. Add a root only when a node actually serves from one.
_OWNER_SAFE_PATH = re.compile(
    r'/(?:root|home|opt|data|usr|var|etc|tmp|srv|mnt|run|sbin|bin|lib64|lib'
    r'|proc|sys|dev|media|boot)'
    r'(?:/[A-Za-z0-9_.-]{1,%d}(?=/|$))+' % (_OWNER_LONG_RUN_MIN - 1)
)


# GitHub web links (issue/PR/commit/run pages) in owner notifications are the
# one URL shape worth keeping: the external-PR watch alert read
# `url: https:[REDACTED_CREDENTIAL]` because `//github.com/<org>/<repo>/pull/<n>`
# is a long token run (2026-10-24). Same three constraints as the path rule —
# a fixed host (`//github.com` exactly, the `:` of the scheme already ends the
# run), no `+`/`=` in segments, and every segment shorter than the run
# threshold — so the invariant above holds: a 40-hex commit SHA or any token-
# like segment still falls into a leftover stretch and is masked. Any other
# host (`//api.example.com/v1/...`) matches nothing and stays masked.
_OWNER_SAFE_GITHUB_URL = re.compile(
    r'//github\.com(?:/[A-Za-z0-9_.-]{1,%d}(?=/|$))+' % (_OWNER_LONG_RUN_MIN - 1)
)
# `name=version` pairs (#2620): a CVE recheck alert lost every node's
# `libbrotli1=1.1.0-2ubuntu0.1` — the one field saying whether the patch had
# landed — because `=`, `.` and `-` are token-alphabet characters, so the pair
# is one 27-character run. Same invariant as the two spans above, applied to
# the two sides of the `=`:
#   * the name is a lowercase package/key word, the value starts with a digit
#     and contains a `.` — the shape of a version, not of a random token;
#   * each side is shorter than the run threshold on its own, and the
#     lookbehind/lookahead force both sides to span a whole sub-run (start of
#     the run or after `/`·`=`, end of the run or before `/`·`=`), so an
#     over-long side can never be partially consumed to sneak under the bound.
#     An over-long value therefore matches nothing and the run stays masked.
# Credential assignments (`token=`, `password=` …) are masked earlier by
# _OWNER_REDACTION_HARDENING, before this span is ever consulted.
_OWNER_SAFE_NAME_VERSION = re.compile(
    r'(?<![A-Za-z0-9._+-])[a-z0-9][a-z0-9._+-]{0,%d}='
    r'(?=[A-Za-z0-9._+-]{1,%d}(?![A-Za-z0-9._+-]))'
    r'[0-9][A-Za-z0-9_+-]*\.[A-Za-z0-9._+-]*'
    % (_OWNER_LONG_RUN_MIN - 2, _OWNER_LONG_RUN_MIN - 1)
)
# Container image references (#2624): image drift/deploy alerts read
# `[REDACTED_CREDENTIAL]:1.2.3` because `ghcr.io/<org>/<repo>` is one long run
# (the `:` of the tag and the `@` of a digest already end the run). Same
# invariant as the spans above:
#   * a fixed registry host allowlist, matched as a whole sub-run — the
#     lookbehind admits only the start of the run or an `=` (`image=`), so
#     `evil.ghcr.io/…`, `x/ghcr.io/…` and `ghcr.io.evil.example/…` match nothing;
#   * lowercase `[a-z0-9._-]` segments only (no uppercase, `+` or `=`), each
#     shorter than the run threshold, and the whole span is anchored to the end
#     of the run — i.e. the reference must end at its `:` tag, `@` digest or
#     the run boundary. Anything trailing (`…/runnerABC`, `…/repo=…`) makes the
#     span match nothing, so the run is masked as a whole rather than kept up
#     to the last clean segment.
# A `@sha256:<64hex>` digest is a separate run and stays masked: 64 hex
# characters are indistinguishable from a token, and the path plus tag is
# what the alert needs. Add a host only when the fleet actually pulls from it.
_OWNER_SAFE_IMAGE_REF = re.compile(
    r'(?<![A-Za-z0-9_./+-])'
    r'(?:ghcr\.io|docker\.io|quay\.io|registry\.k8s\.io|gcr\.io|public\.ecr\.aws)'
    r'(?:/[a-z0-9._-]{1,%d})+$' % (_OWNER_LONG_RUN_MIN - 1)
)
_OWNER_SAFE_SPANS = re.compile(
    '%s|%s|%s|%s' % (
        _OWNER_SAFE_PATH.pattern,
        _OWNER_SAFE_GITHUB_URL.pattern,
        _OWNER_SAFE_NAME_VERSION.pattern,
        _OWNER_SAFE_IMAGE_REF.pattern,
    )
)


def _mask_long_token_run(match, marker):
    """Mask a long token run, preserving filesystem paths and GitHub page links.

    Every stretch that is not an allowlisted path is still masked whenever it
    reaches the same length threshold the whole run had to reach, so this is no
    weaker than masking the run outright except for the paths themselves. Short
    leftovers (a `runtime=` key, a `dir=` prefix) pass through because a run that
    short would never have been masked on its own.
    """
    run = match.group(0)
    if run in _OWNER_DIAGNOSTIC_CODES:
        return run
    pieces = []
    cursor = 0
    for path in _OWNER_SAFE_SPANS.finditer(run):
        head = run[cursor:path.start()]
        pieces.append(marker if len(head) >= _OWNER_LONG_RUN_MIN else head)
        pieces.append(path.group(0))
        cursor = path.end()
    tail = run[cursor:]
    pieces.append(marker if len(tail) >= _OWNER_LONG_RUN_MIN else tail)
    return ''.join(pieces)


def redact_for_owner(text, limit=1200):
    """Canonical credential redaction plus conservative owner-spool hardening.

    Return ``None`` when the checkout's canonical implementation cannot be
    loaded or applied.  Callers must then suppress captured output instead of
    risking a stale/fail-open redaction path.
    """
    if _canonical_redaction is None:
        return None
    try:
        redacted = _canonical_redaction.redact_credentials(
            '' if text is None else str(text)
        )
        marker = _canonical_redaction.REDACTION_MARKER
        for pattern in _OWNER_REDACTION_HARDENING:
            redacted = pattern.sub(marker, redacted)
        redacted = _OWNER_LONG_TOKEN_RUN.sub(
            lambda m: _mask_long_token_run(m, marker), redacted
        )
        # Defense in depth: canonical matches must never survive into a spool.
        if _canonical_redaction.contains_credential(redacted):
            redacted = marker
        return short_text(redacted, limit)
    except Exception:
        return None


def notification_base(task):
    notify = task.get('notify', 'none')
    return {
        'policy': notify,
        'canonicalPolicy': canonical_notify(notify),
        'send': False,
        'delivery': 'none' if notify == 'none' else 'not-attempted',
        'redactProfile': task.get('redactProfile', 'default'),
    }


# Fleet command payloads emit one diagnostic row per affected node.  Only these
# exact line-start tokens are counted into a notification title.  Keep the order
# fixed and counts capped so the title shape and length are deterministic even
# if a future output cap is raised.
_FLEET_DIAGNOSTIC_TOKENS = ('DOWN', 'UNREACHABLE', 'DRIFT', 'BOOTPATH',
                            'DUALDOMAIN', 'NONCANONICAL', 'DEGRADED', 'UNVERIFIED')
# Change-mode rows (`fleet-bridge-watch.sh --state-file`, #2086) prefix a
# verdict with NEW or STILL, and report `RECOVERED <node>`.  Their PENDING,
# KNOWN and RECOVERING context rows do not page and are not counted, so a
# chronic issue does not inflate the title of an alert about a new one.
_FLEET_CHANGE_PREFIXES = ('NEW', 'STILL')
_FLEET_RECOVERED = 'RECOVERED'
_FLEET_TITLE_KEYS = (
    tuple(f'{prefix}-{token}' for prefix in _FLEET_CHANGE_PREFIXES
          for token in _FLEET_DIAGNOSTIC_TOKENS)
    + _FLEET_DIAGNOSTIC_TOKENS + (_FLEET_RECOVERED,)
)
_FLEET_DIAGNOSTIC_LINE = re.compile(
    r'^(?:(?:(?P<change>' + '|'.join(_FLEET_CHANGE_PREFIXES) + r')[ \t]+)?'
    r'(?P<token>' + '|'.join(_FLEET_DIAGNOSTIC_TOKENS) + r')'
    r'|(?P<recovered>' + _FLEET_RECOVERED + r'))'
    r'(?=[ \t]|$)(?:[ \t]+(?P<node>[^ \t\r\n]+))?',
    re.MULTILINE,
)
_FLEET_OK_LINE = re.compile(r'^OK(?=[ \t]|$)')
_FLEET_DIAGNOSTIC_COUNT_MAX = 999
# Affected node names make an alert readable at a glance (#2086: a ten-hour
# outage hid behind `DEGRADED=2 UNVERIFIED=1`).  A name is the field right after
# the token of a counted row, taken from already-redacted output, and is
# promoted only when it is a short hostname-shaped word: no path, dot,
# separator or redaction marker can pass.  At most _FLEET_TITLE_NAMES_MAX names
# are listed, then `+N more`, so the title stays bounded.
_FLEET_NODE_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,31}')
_FLEET_TITLE_NAMES_MAX = 6
_FLEET_MORE_NAMES = re.compile(r'\+([1-9][0-9]{0,2}) more')
_VALID_TASK_ID = re.compile(r'^[A-Za-z0-9_.-]{1,96}$')


def _fleet_signals(outputs):
    """Count title keys and collect validated node names, in output order."""
    counts = {key: 0 for key in _FLEET_TITLE_KEYS}
    names = []
    for output in outputs:
        for match in _FLEET_DIAGNOSTIC_LINE.finditer(output or ''):
            if match.group('recovered'):
                key = _FLEET_RECOVERED
            elif match.group('change'):
                key = f"{match.group('change')}-{match.group('token')}"
            else:
                key = match.group('token')
            counts[key] = min(counts[key] + 1, _FLEET_DIAGNOSTIC_COUNT_MAX)
            node = match.group('node') or ''
            if _FLEET_NODE_NAME.fullmatch(node) and node not in names:
                names.append(node)
    return counts, names


def _fleet_names_suffix(names):
    if not names:
        return ''
    shown = names[:_FLEET_TITLE_NAMES_MAX]
    extra = min(len(names) - len(shown), _FLEET_DIAGNOSTIC_COUNT_MAX)
    return ' (' + ', '.join(shown + ([f'+{extra} more'] if extra else [])) + ')'


def fleet_diagnostic_title(task_id, status, stdout, stderr):
    """Return a bounded fleet alert title for a non-success run.

    ``stdout`` and ``stderr`` must already have passed through
    ``redact_for_owner``.  Only fixed token names, bounded occurrence counts
    and a bounded list of hostname-shaped node names leave this classifier;
    paths and the rest of each row stay in the body.
    """
    if status == 'success' or _VALID_TASK_ID.fullmatch(str(task_id or '')) is None:
        return None
    counts, names = _fleet_signals((stdout, stderr))
    signals = [f'{key}={counts[key]}' for key in _FLEET_TITLE_KEYS if counts[key]]
    if not signals:
        return None
    return (f"agent-cron fleet alert for task {task_id}: {' '.join(signals)}"
            + _fleet_names_suffix(names))


def _safe_fleet_names(raw):
    """Validate the `a, b, +N more` list of a precomputed title."""
    items = raw.split(', ')
    if items and _FLEET_MORE_NAMES.fullmatch(items[-1]):
        if len(items) != _FLEET_TITLE_NAMES_MAX + 1:
            return False
        items = items[:-1]
    if not 1 <= len(items) <= _FLEET_TITLE_NAMES_MAX or len(set(items)) != len(items):
        return False
    return all(_FLEET_NODE_NAME.fullmatch(item) for item in items)


def safe_fleet_diagnostic_title(task_id, candidate):
    """Accept a precomputed title only when it has the exact generated shape."""
    if not isinstance(candidate, str) or _VALID_TASK_ID.fullmatch(str(task_id or '')) is None:
        return None
    prefix = f'agent-cron fleet alert for task {task_id}: '
    if not candidate.startswith(prefix):
        return None
    body, sep, names = candidate[len(prefix):].partition(' (')
    if sep and (not names.endswith(')') or not _safe_fleet_names(names[:-1])):
        return None
    positions = []
    for field in body.split(' '):
        name, sep, count = field.partition('=')
        if (not sep or name not in _FLEET_TITLE_KEYS
                or not count.isdigit() or len(count) > 3):
            return None
        if not 1 <= int(count) <= _FLEET_DIAGNOSTIC_COUNT_MAX:
            return None
        positions.append(_FLEET_TITLE_KEYS.index(name))
    if not positions or positions != sorted(set(positions)):
        return None
    return candidate


def fleet_rows_first(text):
    """Reorder fleet output: counted rows, then context, then OK rows.

    The owner body is cut at ~900 characters.  A plain watch prints one row per
    node in fleet order, so on 2026-10-01 the OK rows filled the body and one
    abnormal row was cut off (#2086).  The order within each group is kept.
    """
    lines = (text or '').splitlines()
    counted = [line for line in lines if _FLEET_DIAGNOSTIC_LINE.match(line)]
    rest = [line for line in lines if not _FLEET_DIAGNOSTIC_LINE.match(line)]
    ok = [line for line in rest if _FLEET_OK_LINE.match(line)]
    other = [line for line in rest if not _FLEET_OK_LINE.match(line)]
    return '\n'.join(counted + other + ok)


# The owner body keeps at most this many characters per stream.
OWNER_BODY_STREAM_LIMIT = 900


def build_owner_text(task_id, run_id, scheduled_at, status, headless):
    return _owner_text_parts(task_id, run_id, scheduled_at, status, headless)[0]


def _owner_text_parts(task_id, run_id, scheduled_at, status, headless):
    """Return ``(text, full_text)`` for the owner notice.

    ``full_text`` is the same notice with every shown stream untruncated (same
    redaction), or ``None`` when nothing was cut. ``(None, None)`` means the
    canonical redactor is unavailable and nothing may be written (#2324 (3)).
    """
    limit = OWNER_BODY_STREAM_LIMIT
    raw_stdout = (headless or {}).get('stdout', '')
    raw_stderr = (headless or {}).get('stderr', '')
    # A fleet watch can emit two channel rows per node. Classify all captured
    # rows before shortening the notification body, or late failures vanish.
    title_stdout = redact_for_owner(raw_stdout, len(str(raw_stdout)) + 1024)
    title_stderr = redact_for_owner(raw_stderr, len(str(raw_stderr)) + 1024)
    stdout = redact_for_owner(raw_stdout, limit)
    stderr = redact_for_owner(raw_stderr, limit)
    if None in (title_stdout, title_stderr, stdout, stderr):
        return None, None
    title = (safe_fleet_diagnostic_title(
        task_id, (headless or {}).get('fleetDiagnosticTitle')) if status != 'success' else None)
    title = title or fleet_diagnostic_title(task_id, status, title_stdout, title_stderr)
    full_stdout = title_stdout
    if title and title.startswith('agent-cron fleet alert '):
        # Re-redact after reordering: the masks are line-local, and this keeps
        # the canonical defence-in-depth check on the exact text that ships.
        full_stdout = redact_for_owner(fleet_rows_first(title_stdout), len(title_stdout) + 1024)
        stdout = redact_for_owner(fleet_rows_first(title_stdout), limit)
        if stdout is None or full_stdout is None:
            return None, None
    stdout = stdout.strip()
    stderr = stderr.strip()
    full_stdout = full_stdout.strip()
    full_stderr = title_stderr.strip()
    headline = f"agent-cron task {task_id} finished with execution status={status}"
    # #3076: say on the first line that the work itself finished, so the owner
    # does not have to re-check whether a killed run did its job. The standard
    # wording stays in front: alert consumers read "execution status=".
    if status != 'success' and lingering_result((headless or {}).get('exitCode'), raw_stderr):
        headline += (' (result was complete; the process did not exit and was killed '
                     'at the timeout)')
    lines = [
        title or headline,
        f"scheduledAt={scheduled_at or ''}",
        f"runId={run_id}",
        f"exitCode={(headless or {}).get('exitCode', '')}",
    ]
    full_lines = list(lines)
    cut = False
    if stdout:
        lines.append('stdout:\n' + stdout[:limit])
        full_lines.append('stdout:\n' + full_stdout)
        cut = cut or len(full_stdout) > limit
    # Successful CLI runs may emit their banner and full input prompt to stderr.
    # Keep diagnostics for failures (or a run with no report), not beside a
    # successful report where they obscure the application-level audit result.
    if stderr and (status != 'success' or not stdout):
        lines.append('stderr:\n' + stderr[:limit])
        full_lines.append('stderr:\n' + full_stderr)
        cut = cut or len(full_stderr) > limit
    return '\n'.join(lines), ('\n'.join(full_lines) + '\n' if cut else None)


# #2324 (3), owner decision 2026-10-23 (option B): a cut notice body keeps a
# full copy in a local owner-only file and names it in the notice, instead of
# losing the rest silently (the 2026-10 verdicts had to be rebuilt from the
# journal). Local only: agent-cron never writes the result anywhere remote.
# Retention is by count: the newest FULL_OUTPUT_KEEP files stay.
FULL_OUTPUT_KEEP = 200


def full_output_dir():
    raw = os.environ.get('CCC_AGENT_CRON_FULL_OUTPUT_DIR')
    if raw:
        return Path(raw).expanduser()
    base = store.parent if str(store.parent) != '.' else Path.cwd()
    return base / 'full-output'


def _open_private_dir(path):
    """Open (creating 0700) a directory without following a symlink at it."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(str(path), flags)
    try:
        info = os.fstat(fd)
        if not _stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise PermissionError(f'full-output directory is not owner-private: {path}')
        if _stat.S_IMODE(info.st_mode) != 0o700:
            os.fchmod(fd, 0o700)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _prune_full_outputs(fd, keep):
    entries = []
    for entry in os.scandir(fd):
        if entry.name.startswith('.') or not entry.name.endswith('.txt'):
            continue
        if not entry.is_file(follow_symlinks=False):
            continue
        entries.append((entry.stat(follow_symlinks=False).st_mtime, entry.name))
    entries.sort(reverse=True)
    for _, name in entries[keep:]:
        try:
            os.unlink(name, dir_fd=fd)
        except OSError:
            pass


def write_full_output(run_id, text):
    """Atomically write the full redacted notice body as an owner-only file."""
    path = full_output_dir()
    fd = _open_private_dir(path)
    try:
        name = f"{safe_name(run_id)}.txt"
        _secure_fs.atomic_write_bytes_at(fd, name, text.encode('utf-8'))
        _prune_full_outputs(fd, FULL_OUTPUT_KEEP)
    finally:
        os.close(fd)
    return path / name


def notify_allowed_chats():
    """Allowlisted group/channel chat ids for notify=telegram-chat* (#665).

    Fail-closed: an empty/unset allowlist means no chat delivery is permitted.
    Chat ids are compared as trimmed strings so numeric group ids
    (e.g. -1001234567890) and @channel usernames both work.
    """
    raw = os.environ.get('CCC_AGENT_CRON_NOTIFY_ALLOWED_CHATS', '') or ''
    return {part for part in re.split(r'[,\s]+', raw.strip()) if part}


# #2426: owner notification is channel-neutral. agent-cron never talks to
# Telegram itself; it writes a spool record that whichever bridge is active on
# the node (Telegram, or Matrix via the fleet relay) delivers to the owner. The
# canonical names are therefore `owner` / `owner-on-failure`; the historical
# `telegram-owner*` spellings stay accepted as aliases so no stored task has to
# be rewritten. Stored values are never mutated — normalization happens on read.
NOTIFY_ALIASES = {
    'telegram-owner': 'owner',
    'telegram-owner-on-failure': 'owner-on-failure',
}
OWNER_NOTIFY = ('owner', 'owner-on-failure') + tuple(NOTIFY_ALIASES)
CHAT_NOTIFY = ('telegram-chat', 'telegram-chat-on-failure')
ON_FAILURE_NOTIFY = ('owner-on-failure', 'telegram-chat-on-failure')
# #2559: tier of a task's non-success run notice. The schema enum pins the
# values; this helper only applies the default and fails closed to `action`
# on anything the schema would have rejected (an edited store bypassing
# validation must never silence a page).
# #2559 `info` = joins the 09:00 digest; #2654 `notice` = delivered at once to both rooms, no digest,
# never re-notified, not an ok/hold target (fleet-alerts #2628) — for an edge-triggered watch whose event
# a person should see now but has nothing to decide about (laptop-online-watch).
FAILURE_TIERS = ('action', 'info', 'notice')


def run_failure_tier(task):
    value = str((task or {}).get('failureTier') or 'action').strip()
    return value if value in FAILURE_TIERS else 'action'


def canonical_notify(value):
    """Map a stored notify policy to its canonical name (aliases -> canonical)."""
    notify = value or 'none'
    return NOTIFY_ALIASES.get(notify, notify)


def owner_question(task_id, status, recipient, headless):
    """Text of the question a successful run leaves for the owner, else ``None``.

    A non-success run keeps its ordinary notice: that one is delivered at once
    and its failure must stay visible to the fleet room.
    """
    if status != 'success' or recipient != 'owner':
        return None
    raw = str((headless or {}).get('stdout') or '')
    return question_text(redact_for_owner(raw, len(raw) + 1024), task_id, _scan_question)


# ccc-side-effect: agent_cron.spool_notify
def write_owner_spool(task, task_id, run_id, scheduled_at, status, headless, at):
    # `at` is when the run finished (#3076): it becomes the notice's `ts`, the
    # time the owner sees. The scheduled tick travels separately as scheduledAt.
    base = notification_base(task)
    notify = canonical_notify(task.get('notify', 'none'))
    if notify not in OWNER_NOTIFY + CHAT_NOTIFY:
        return base
    if notify in ON_FAILURE_NOTIFY and status == 'success':
        return {**base, 'delivery': 'skipped-success'}
    recipient = 'owner'
    chat_id = None
    if notify in CHAT_NOTIFY:
        chat_id = str(task.get('notifyChatId') or '').strip()
        if not chat_id:
            return {**base, 'delivery': 'blocked-missing-chat'}
        # Gate at write time; the bridge re-validates on read (defense in depth).
        if chat_id not in notify_allowed_chats():
            return {**base, 'delivery': 'blocked-not-allowlisted'}
        recipient = 'chat'
    spool = push_spool_dir()
    text, full_text = _owner_text_parts(task_id, run_id, scheduled_at, status, headless)
    if text is None:
        return {
            **base,
            'delivery': 'blocked-redaction-unavailable',
            'redacted': False,
            'reason': 'canonical-redaction-unavailable',
        }
    full_output = {}
    # Owner recipients only: a group chat gets no local filesystem path.
    if full_text is not None and recipient == 'owner':
        try:
            full_path = write_full_output(run_id, full_text)
            text += f"\n[body cut at {OWNER_BODY_STREAM_LIMIT} chars per stream; full redacted copy (local, owner-only): {full_path}]"
            full_output = {'fullOutputPath': str(full_path)}
        except Exception as e:
            text += f"\n[body cut at {OWNER_BODY_STREAM_LIMIT} chars per stream; local full copy not saved: {type(e).__name__}]"
            full_output = {'fullOutputError': short_text(str(e), 600)}
    ts = fmt_dt(at) or _secure_fs.utc_now_iso()
    question = owner_question(task_id, status, recipient, headless)
    payload = {
        'version': 1,
        'ts': ts,
        'event': 'AgentCronRun',
        'node': socket.gethostname(),
        'text': text,
        'dedup': f'agent-cron:{task_id}:{run_id}:{status}',
        # Fleet alert contract v2 (#2413): a non-success run needs a person; a success notice is informational.
        # `failureTier: info` (#2559) opts an edge-triggered watch out of paging: its
        # non-zero exit IS the notice (laptop-online-watch, fleet-bridge-watch), so it
        # joins the digest instead of re-notifying and waiting for an `ok`; `notice`
        # (#2654) delivers that event at once instead, still without re-notify. The
        # consecutive-failure alarm (write_failure_alarm_spool) stays `action` while
        # it fires; its all-`recovered` ("cleared") notice is `info` (#2565).
        'tier': 'info' if status == 'success' else run_failure_tier(task),
        'recipient': recipient,
        'taskId': task_id,
        'runId': run_id,
        'scheduledAt': scheduled_at,
        'status': status,
        'redactProfile': task.get('redactProfile', 'default'),
        'redacted': True,
        'send': False,
        'delivery': 'spooled',
        **full_output,
    }
    if chat_id is not None:
        payload['chatId'] = chat_id
    if question is not None:
        # `ownerRoom`: the bridge posts it in this node's owner room as is. `notice` only
        # matters where there is no such room and the record falls back to the relay.
        payload.update({'event': QUESTION_EVENT, 'text': question, 'tier': 'notice', 'ownerRoom': True})
    try:
        spool.mkdir(parents=True, exist_ok=True)
        name = f"{safe_name(ts)}-{safe_name(task_id)}-{safe_name(run_id)}.json"
        path = spool / name
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        fd = os.open(str(path), flags, 0o600)
        try:
            os.write(fd, (json.dumps(payload, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8'))
        finally:
            os.close(fd)
        payload['path'] = str(path)
        return {**base, 'delivery': 'spooled', 'redacted': True, 'spoolPath': str(path), **full_output}
    except Exception as e:
        return {**base, 'delivery': 'spool-error', 'redacted': True, 'error': short_text(str(e), 600), **full_output}


FAILURE_ALARM_STATE_VERSION = 2
FAILURE_ALARM_RUNS_MAX = 50


def failure_alarm_path():
    base = store.parent if str(store.parent) != '.' else Path.cwd()
    return base / 'failure-alarm.json'


def _empty_alarm_state():
    return {'version': FAILURE_ALARM_STATE_VERSION, 'tasks': {}, 'node': {}}


def load_failure_alarm_state():
    """Read the alarm state; anything unreadable restarts from empty state.

    Losing this state can only cost one repeated alert (counters re-seed from
    runHistory), never a missed one, so it fails open rather than closed.
    """
    path = failure_alarm_path()
    try:
        if path.is_symlink():
            return _empty_alarm_state()
        doc = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return _empty_alarm_state()
    if not isinstance(doc, dict) or doc.get('version') != FAILURE_ALARM_STATE_VERSION:
        return _empty_alarm_state()
    tasks = doc.get('tasks') if isinstance(doc.get('tasks'), dict) else {}
    node = doc.get('node') if isinstance(doc.get('node'), dict) else {}
    out = {'version': FAILURE_ALARM_STATE_VERSION,
           'tasks': {k: v for k, v in tasks.items() if isinstance(k, str) and isinstance(v, dict)},
           'node': node}
    # Dead-holder skip counters (#2669) ride in the same file; an older writer
    # simply drops the key, which costs at most one repeated alert.
    dead = doc.get('deadLocks')
    if isinstance(dead, dict):
        out['deadLocks'] = {k: v for k, v in dead.items() if isinstance(k, str) and isinstance(v, dict)}
    return out


def _node_eligible(item, env_threshold):
    """Prompt tasks feed the node counter unless opted out (failureAlertAfter=0)."""
    return (isinstance(item, dict) and task_payload(item)['kind'] == 'prompt'
            and resolve_threshold(item.get('failureAlertAfter'), env_threshold) != 0)


def _one_shot_finished(item):
    """A one-shot that already ran at/after its runAt and has no retry pending."""
    try:
        spec = parse_schedule(item.get('schedule') or '', item.get('timezone', 'UTC'))
        last = parse_dt(item.get('lastRunAt'), 'lastRunAt')
    except Exception:
        return False
    if spec.get('kind') != 'once' or last is None or last < spec['runAt']:
        return False
    retry = item.get('retryState')
    return not (isinstance(retry, dict) and retry.get('retryEligibleAt'))


def _node_runnable_ids(tasks, env_threshold):
    """Node-eligible prompt tasks that can still run (and so still recover)."""
    return {
        str(item.get('id')) for item in tasks
        if _node_eligible(item, env_threshold) and item.get('enabled') is True
        and not run_limit_metadata(item)['reached'] and not _one_shot_finished(item)
    }


def _prompt_history_seed(tasks, env_threshold):
    """(trailing node-wide prompt failures, distinct task ids in them)."""
    merged = []
    for item in tasks:
        if not _node_eligible(item, env_threshold):
            continue
        for entry in item.get('runHistory') or []:
            if isinstance(entry, dict) and isinstance(entry.get('startedAt'), str):
                merged.append((entry['startedAt'], str(item.get('id')), entry))
    merged.sort(key=lambda row: row[0])
    count = trailing_failures([entry for _stamp, _id, entry in merged])
    ids = []
    for _stamp, task_id, _entry in merged[len(merged) - count:] if count else []:
        if task_id not in ids:
            ids.append(task_id)
    return count, ids


def _prompt_last_success(tasks, state):
    """Newest recorded prompt-task success, for the node alarm text."""
    stamps = [state.get('node', {}).get('lastSuccessAt')]
    for item in tasks:
        if not isinstance(item, dict) or task_payload(item)['kind'] != 'prompt':
            continue
        stamps.append((state['tasks'].get(str(item.get('id'))) or {}).get('lastSuccessAt'))
        stamps.extend(entry.get('startedAt') for entry in item.get('runHistory') or []
                      if isinstance(entry, dict) and entry.get('status') == 'success')
    valid = [stamp for stamp in stamps if isinstance(stamp, str)]
    return max(valid) if valid else None


def _prompt_first_run(tasks, state):
    """Oldest recorded prompt-task run, the stale alarm's basis with no success."""
    stamps = []
    for item in tasks:
        if not isinstance(item, dict) or task_payload(item)['kind'] != 'prompt':
            continue
        stamps.extend(entry.get('startedAt') for entry in item.get('runHistory') or []
                      if isinstance(entry, dict))
        stamps.extend(row.get('startedAt') for row in
                      (state['tasks'].get(str(item.get('id'))) or {}).get('runs') or []
                      if isinstance(row, dict))
    valid = [stamp for stamp in stamps if isinstance(stamp, str)]
    return min(valid) if valid else None


def failure_alarm_tier(reasons):
    """Fleet alert tier of a failure-alarm notice (#2565).

    A firing alarm (threshold / class-change / stale) needs a person → ``action``
    (15-min re-notify until ``ok``/``hold``). A notice whose every event is
    ``recovered`` only says the streak ended — there is no decision to make, so it
    joins the ``info`` digest instead of paging and asking for a reply (the
    2026-10-28 ``jrucdx``/``yh07ja`` pair). A mixed notice (one alarm clears while
    another fires) stays ``action``.
    """
    reasons = [str(r) for r in (reasons or [])]
    if reasons and all(r.endswith('=recovered') for r in reasons):
        return 'info'
    return 'action'


def write_failure_alarm_spool(task_id, run_id, text, reasons, at):
    spool = push_spool_dir()
    ts = fmt_dt(at) or _secure_fs.utc_now_iso()
    payload = {
        'version': 1,
        'ts': ts,
        'event': 'AgentCronFailureAlarm',
        'node': socket.gethostname(),
        'text': text,
        'dedup': f"agent-cron-alarm:{task_id}:{run_id}:{','.join(reasons)}",
        'tier': failure_alarm_tier(reasons),
        'recipient': 'owner',
        'taskId': task_id,
        'runId': run_id,
        'reasons': reasons,
        'redacted': True,
        'send': False,
        'delivery': 'spooled',
    }
    try:
        spool.mkdir(parents=True, exist_ok=True)
        path = spool / f"{safe_name(ts)}-{safe_name(task_id)}-{safe_name(run_id)}-alarm.json"
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, (json.dumps(payload, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8'))
        finally:
            os.close(fd)
        return {'delivery': 'spooled', 'spoolPath': str(path)}
    except Exception as e:
        return {'delivery': 'spool-error', 'error': short_text(str(e), 600)}


def _alarm_context(task_id, task):
    """Fresh task + all tasks for the alarm; falls back to the in-memory task."""
    fresh, errors = load_doc()
    fresh_tasks = fresh.get('tasks') if isinstance(fresh, dict) and not errors else None
    if not isinstance(fresh_tasks, list):
        return task, [task], None
    live = {str(t.get('id')) for t in fresh_tasks if isinstance(t, dict)}
    return task_by_id(fresh, task_id) or task, fresh_tasks, live


def _record_task_run(task_state, run_id, at_s, status, failure_class):
    """Per-run failure class ledger (acceptance (a) of #1821), bounded."""
    runs = [r for r in task_state.get('runs') or [] if isinstance(r, dict)]
    row = {'runId': run_id, 'startedAt': at_s, 'status': status}
    if failure_class is not None:
        row['failureClass'] = failure_class
    task_state['runs'] = (runs + [row])[-FAILURE_ALARM_RUNS_MAX:]


def _write_failure_alarm_state(state):
    path = failure_alarm_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _secure_fs.atomic_write_text(
        path, json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + '\n',
        mode=0o600, durable=False,
    )


def _advance_failure_alarm(state, task_id, current, tasks, run_id, status, failure_class, at_s,
                           live_store=True, immediate=False):
    env_threshold = os.environ.get('CCC_AGENT_CRON_FAILURE_ALERT_AFTER', '')
    failed = status != 'success'
    threshold = resolve_threshold(current.get('failureAlertAfter'), env_threshold)
    if immediate and failed and threshold > 0:
        # The run skipped its backoff retry as not-retryable (#1821). Retries
        # were what reached the threshold within minutes; without them a daily
        # task would alert days later and a one-shot never. Alert on this run
        # instead (opt-out 0 still wins; alertedClass dedupe still applies).
        threshold = 1
    task_state, task_event = task_transition(
        state['tasks'].get(task_id), failed=failed, failure_class=failure_class,
        threshold=threshold, at=at_s, seed_streak=trailing_failures(current.get('runHistory')),
    )
    _record_task_run(task_state, run_id, at_s, status, failure_class)
    state['tasks'][task_id] = task_state
    node_event = stale_event = None
    result = {'failureClass': failure_class, 'threshold': threshold,
              'consecutiveFailures': task_state['consecutiveFailures']}
    if _node_eligible(current, env_threshold):
        seed, seed_ids = _prompt_history_seed(tasks, env_threshold)
        state['node'], node_event = node_transition(
            state['node'], task_id=task_id, failed=failed, failure_class=failure_class,
            threshold=resolve_threshold(None, env_threshold), at=at_s,
            seed_streak=seed, seed_ids=seed_ids,
            # Without a trustworthy fresh store, never prune the alerted streak.
            runnable_ids=_node_runnable_ids(tasks, env_threshold) if live_store else None,
        )
        result['nodeConsecutiveFailures'] = state['node']['consecutiveFailures']
        state['node'], stale_event = stale_transition(
            state['node'], failed=failed, at=at_s,
            last_success=_prompt_last_success(tasks, state),
            first_run=_prompt_first_run(tasks, state),
            days=resolve_stale_days(os.environ.get('CCC_AGENT_CRON_PROMPT_STALE_DAYS', '')),
        )
    return task_event, node_event, stale_event, result


def _is_dead_lock_skip(action):
    return (isinstance(action, dict) and action.get('action') == 'skip'
            and action.get('reason') == 'locked' and action.get('holderAlive') is False)


# ccc-side-effect: agent_cron.dead_lock_alarm
def record_dead_lock_skips(data, actions, at):
    """Owner alarm when a due task keeps skipping on a dead holder's lock (#2669).

    Runs once per ``scheduler --execute`` tick, after the tick's runs. A same-boot
    lock is never stolen (a wrong liveness guess must not double-run a task), so
    this only makes the stuck state visible: after N (default 3) skipped due runs
    — or once the lock has been dead for ``CCC_AGENT_CRON_DEAD_LOCK_ALERT_AFTER_SEC``
    (default 1800 s, 0 disables that trigger; #2741: a one-shot task has a single
    due run and never reaches N) — one alarm is spooled regardless of ``notify``,
    and one "cleared" notice follows when the task stops being dead-locked. N is node-wide
    ``CCC_AGENT_CRON_DEAD_LOCK_ALERT_AFTER`` (0 disables) and deliberately NOT the
    task's ``failureAlertAfter``: the periodic watches set that to 0 because their
    own non-zero exit is the page, and they are exactly the tasks this catches. Counters live
    in failure-alarm.json (``deadLocks``), never in the task store. State is saved
    before the spool write, like record_failure_alarm. Never raises.
    """
    try:
        tasks = data.get('tasks') if isinstance(data, dict) else None
        tasks = [t for t in tasks if isinstance(t, dict)] if isinstance(tasks, list) else []
        by_id = {str(t.get('id')): t for t in tasks}
        by_action = {str(a.get('taskId')): a for a in actions or [] if isinstance(a, dict)}
        at_s = fmt_dt(at) if not isinstance(at, str) else at
        at_s = at_s or _secure_fs.utc_now_iso()
        threshold = resolve_threshold(None, os.environ.get('CCC_AGENT_CRON_DEAD_LOCK_ALERT_AFTER', ''))
        max_blocked = resolve_dead_lock_seconds(
            os.environ.get('CCC_AGENT_CRON_DEAD_LOCK_ALERT_AFTER_SEC', ''))
        events = []
        with store_lock():
            state = load_failure_alarm_state()
            dead_state = dict(state.get('deadLocks') or {})
            candidates = set(dead_state) | {tid for tid, a in by_action.items() if _is_dead_lock_skip(a)}
            for task_id in sorted(candidates):
                task = by_id.get(task_id)
                if task is None or _VALID_TASK_ID.fullmatch(task_id) is None:
                    dead_state.pop(task_id, None)
                    continue
                action = by_action.get(task_id) or {}
                holder = action.get('holder') if isinstance(action.get('holder'), dict) else {}
                new, event = dead_lock_transition(
                    dead_state.get(task_id), dead=_is_dead_lock_skip(action),
                    scheduled_at=action.get('scheduledAt'), holder_run_id=holder.get('runId'),
                    threshold=threshold, at=at_s, max_blocked_seconds=max_blocked)
                if new:
                    dead_state[task_id] = new
                else:
                    dead_state.pop(task_id, None)
                if event:
                    events.append((task_id, event, holder))
            if not candidates:
                return {'state': 'none'}
            if dead_state:
                state['deadLocks'] = dead_state
            else:
                state.pop('deadLocks', None)
            try:
                _write_failure_alarm_state(state)
            except Exception as e:
                print(f'agent-cron: dead-lock alarm state not persisted; '
                      f'{"alert suppressed" if events else "counters not advanced"}: '
                      f'{short_text(str(e), 200)}', file=sys.stderr)
                return {'state': 'state-write-failed', 'alertSuppressed': bool(events)}
        out = {'state': 'alerted' if events else 'counting',
               'tasks': sorted(dead_state), 'spooled': 0, 'events': []}
        for task_id, event, holder in events:
            reasons = [f'dead-lock={event["reason"]}']
            run_id = 'dead-lock-' + safe_name(str(event.get('holderRunId') or 'unknown'))
            try:
                at_dt = parse_dt(at_s, 'at')
            except Exception:
                at_dt = None
            text = with_condition_markers(dead_lock_text(task_id, event, holder),
                                          [condition_marker('dead', task_id, event)])
            spooled = write_failure_alarm_spool(task_id, run_id, text, reasons, at_dt)
            out['events'].append({'taskId': task_id, 'reason': event['reason'],
                                  'trigger': event.get('trigger'),
                                  'skippedRuns': event.get('skippedRuns'),
                                  'blockedSeconds': event.get('blockedSeconds'),
                                  'delivery': spooled.get('delivery')})
            if spooled.get('delivery') == 'spooled':
                out['spooled'] += 1
        return out
    except Exception as e:
        return {'state': 'error', 'error': short_text(str(e), 300)}


# ccc-side-effect: agent_cron.failure_alarm
def record_failure_alarm(task_id, task, run_id, status, failure_class, at, immediate=False):
    """Deduplicated owner alarm for consecutive failures (#1821).

    Two counters advance per run (see agent_cron_alarm): the task's own streak
    and, for prompt tasks not opted out, the node-wide prompt streak. Both
    firing on one run produce a single message.

    State is persisted BEFORE the spool write, with the alert already marked as
    sent. If the state cannot be written the alert is suppressed (and a warning
    printed to stderr): failing quiet beats alerting on every run. If the spool
    write fails after the state was saved, that one alert is lost.

    This alarm deliberately ignores the task ``notify`` setting: the incident
    being fixed is precisely a notify=none task failing in silence. Opt out per
    task with ``failureAlertAfter: 0`` or node-wide with
    ``CCC_AGENT_CRON_FAILURE_ALERT_AFTER=0``. ``immediate`` (a prompt run whose
    auth_failed/cli_missing failure skipped its backoff retry) alerts the task
    on this run instead of waiting for the threshold; a ``lingering_background``
    run also skips its retry but keeps the threshold (#3076: its work was
    done). Nothing is written to the
    task store. Never raises: the run itself has already happened and been
    recorded.
    """
    if _VALID_TASK_ID.fullmatch(str(task_id or '')) is None:
        return {'state': 'skipped-invalid-task-id'}
    at_s = fmt_dt(at) or _secure_fs.utc_now_iso()
    try:
        with store_lock():
            current, tasks, live = _alarm_context(task_id, task)
            state = load_failure_alarm_state()
            if live is not None:
                for key in [k for k in state['tasks'] if k not in live]:
                    del state['tasks'][key]
            task_event, node_event, stale_event, result = _advance_failure_alarm(
                state, task_id, current, tasks, run_id, status, failure_class, at_s,
                live_store=live is not None, immediate=immediate)
            last_success = _prompt_last_success(tasks, state) if node_event else None
            try:
                _write_failure_alarm_state(state)
            except Exception as e:
                suppressed = bool(task_event or node_event or stale_event)
                print(f'agent-cron: failure-alarm state not persisted; '
                      f'{"alert suppressed" if suppressed else "counters not advanced"}: '
                      f'{short_text(str(e), 200)}', file=sys.stderr)
                return {**result, 'state': 'state-write-failed', 'alertSuppressed': suppressed}
        if not (task_event or node_event or stale_event):
            return {**result, 'state': 'no-alert'}
        reasons = sorted(f'{name}={event["reason"]}' for name, event in
                         (('task', task_event), ('node', node_event), ('node', stale_event))
                         if event)
        text = alarm_text(task_id, task_event, node_event, last_success,
                          stale_event=stale_event, failure_class=failure_class)
        # #2674: let the fleet alert relay stop re-notifying an alarm once it cleared.
        text = with_condition_markers(text, [condition_marker('task', task_id, task_event),
                                             condition_marker('node', 'node', node_event)])
        spooled = write_failure_alarm_spool(task_id, run_id, text, reasons, at)
        state_name = 'alerted' if spooled.get('delivery') == 'spooled' else 'alert-lost'
        return {**result, 'state': state_name, 'reasons': reasons, **spooled}
    except Exception as e:
        return {'state': 'error', 'error': short_text(str(e), 300)}


# ---------------------------------------------------------------------------
# Deadline end handling (#3102)
#
# A task may declare an absolute `deadline`. From the first scheduler tick with
# `at > deadline` the task never runs again: the tick disables it and stamps
# `endedAt`; with `onEnd: report` it also posts one end-report comment on the
# task's `trackingIssue` through `gh`. Before this, ending a watch was up to
# each one-off script; one with a 2026-12-08 deadline removed its own schedule
# on time but never wrote the end report it had promised (found 2026-12-10).
#
# This is the one place agent-cron itself sends something off the node, so it
# is opt-in per task and carries numbers, ids and timestamps only.
END_ACTIONS = ('report', 'none')
# Fields this code owns on a task; `edit --deadline <new>` clears them.
END_STATE_FIELDS = ('endedAt', 'endReportedAt', 'endReportAttempts')
# Posting attempt n (1-based) is made no earlier than
# END_REPORT_RETRY_BASE_SEC * (2**(n-1) - 1) after `endedAt`: at once, then
# 5, 15, 35, 75, 155, 315 and 635 minutes later — eight attempts over about
# 10.5 hours. The owner alarm fires on the 3rd failed attempt (the same count
# as the default consecutive-failure alarm) and again when the last one fails.
END_REPORT_MAX_ATTEMPTS = 8
END_REPORT_RETRY_BASE_SEC = 300
END_REPORT_ALERT_AFTER = 3
END_REPORT_GH_TIMEOUT_SEC = 30
RUN_COUNT_MAX = 100000  # schema maximum of runCount
# The report is read in Korean by the owner and by the fleet deadline scanner
# (timed_test_deadline_scan.py), so its times are KST. A fixed offset: nodes
# without a time zone database (#2815) must still be able to write it.
_KST = timezone(timedelta(hours=9))


def node_name():
    return os.environ.get('CCC_NODE') or socket.gethostname()


def gh_bin():
    """The `gh` binary for the end report; CCC_AGENT_CRON_GH_BIN overrides it."""
    return os.environ.get('CCC_AGENT_CRON_GH_BIN') or 'gh'


def end_action(task):
    """`report` or `none`. Absent, or anything the schema would reject, is `none`."""
    value = task.get('onEnd') if isinstance(task, dict) else None
    return value if value in END_ACTIONS else 'none'


def task_deadline(task):
    """The task's deadline as an aware UTC datetime, or None. May raise ValueError."""
    return parse_deadline(task.get('deadline')) if isinstance(task, dict) else None


def _attempt_count(task, field):
    value = task.get(field)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _end_attempts(task):
    return _attempt_count(task, 'endReportAttempts')


def _post_attempt_due(anchor, attempts, at):
    """True when posting attempt `attempts + 1` may be made at `at` (see END_REPORT_RETRY_BASE_SEC)."""
    return at >= anchor + timedelta(seconds=END_REPORT_RETRY_BASE_SEC * (2 ** attempts - 1))


def end_view(task):
    """How a task's deadline end stands — ids, counts and timestamps only."""
    if not isinstance(task, dict) or not task.get('endedAt'):
        return None
    attempts = _end_attempts(task)
    if end_action(task) != 'report':
        report = 'not-requested'
    elif task.get('endReportedAt'):
        report = 'posted'
    elif attempts >= END_REPORT_MAX_ATTEMPTS:
        report = 'gave-up'
    else:
        report = 'pending'
    return {'endedAt': task.get('endedAt'), 'report': report,
            'reportedAt': task.get('endReportedAt'),
            'attempts': attempts, 'maxAttempts': END_REPORT_MAX_ATTEMPTS}


def _as_dt(at):
    return parse_dt(at, 'at') if isinstance(at, str) else at


def end_metadata(task, at):
    """Read-only deadline block for `run` output."""
    at = _as_dt(at)
    try:
        deadline = task_deadline(task)
    except ValueError:
        deadline = None
    return {
        'deadline': task.get('deadline'),
        'trackingIssue': task.get('trackingIssue'),
        'onEnd': task.get('onEnd'),
        'deadlinePassed': deadline is not None and at is not None and at > deadline,
        'state': end_view(task),
    }


def end_report_due(task, at):
    """True when a posting attempt for this ended task is due at `at`."""
    if end_action(task) != 'report' or not task.get('endedAt') or task.get('endReportedAt'):
        return False
    attempts = _end_attempts(task)
    if attempts >= END_REPORT_MAX_ATTEMPTS:
        return False
    try:
        ended = parse_dt(task.get('endedAt'), 'endedAt')
    except ValueError:
        return True  # an unreadable stamp must not strand the report
    return _post_attempt_due(ended, attempts, at)


def _past_deadline(tasks, at):
    """Yield `(task, deadline)` for every task whose deadline has passed at `at`."""
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        try:
            deadline = task_deadline(task)
        except ValueError:
            continue
        if deadline is not None and at > deadline:
            yield task, deadline


def _end_needed(task):
    """True when a task past its deadline still has to be ended.

    An enabled task always: it must stop running. A task that is already
    disabled — by hand, by `maxRuns`, or as a finished one-shot — only when it
    promised a report and has not been ended yet. A watch that stops early is
    the common case, and its tracking issue is owed the end report just the
    same; a disabled `onEnd: none` task has nothing to stamp and nothing to
    post, so it is left alone. `endedAt` is what stops this from repeating.
    """
    if task.get('enabled'):
        return True
    return end_action(task) == 'report' and not task.get('endedAt')


def _end_step(task, deadline, at):
    """Apply, on `task` itself, what a tick at `at` does to a task past its deadline.

    Returns `(verdict, report_due)`: verdict is `ended`, `deferred` or None
    (nothing to end), and report_due says whether a posting attempt is due on
    this tick. The engine runs it on the stored task and the dry-run preview
    on a copy, so the two cannot disagree.
    """
    if not _end_needed(task):
        return None, end_report_due(task, at)
    if _end_deferred_by_run(task.get('id'), task, deadline, at):
        return 'deferred', False
    task['enabled'] = False
    # The first end is the real one: re-enabling an ended task and letting it
    # end again keeps that stamp. It only re-arms a report that was given up
    # on, by winding the attempt count back to the alarm threshold — the
    # attempts after it are made again, the alarm before it is not repeated,
    # and a success is still announced as "cleared".
    if not task.get('endedAt'):
        task['endedAt'] = fmt_dt(at)
    if not task.get('endReportedAt') and _end_attempts(task) > END_REPORT_ALERT_AFTER:
        task['endReportAttempts'] = END_REPORT_ALERT_AFTER
    return 'ended', end_report_due(task, at)


def deadline_end_preview(data, at):
    """Read-only: what a `scheduler --execute` tick at `at` would end and report."""
    at = _as_dt(at)
    out = {'wouldEnd': [], 'wouldReport': [], 'deferred': []}
    if at is None:
        return out
    for task, deadline in _past_deadline(data.get('tasks') if isinstance(data, dict) else None, at):
        verdict, report_due = _end_step(dict(task), deadline, at)
        if verdict == 'ended':
            out['wouldEnd'].append(task.get('id'))
        elif verdict == 'deferred':
            out['deferred'].append(task.get('id'))
        if report_due:
            out['wouldReport'].append(task.get('id'))
    return out


def _end_deferred_by_run(task_id, task, deadline, at):
    """True while a live run of the task still holds its run lock.

    A run that started just before the deadline is still writing its history,
    and a report posted now would count one run too few. Wait for it — but
    only as long as that run can last (its timeout plus the runner grace). A
    holder that is gone, a stale or quarantined lock, or a holder past that
    bound never delays the end.
    """
    try:
        lock = lock_status(task_id, task, at)
    except Exception:
        return False
    if lock.get('lockState') != 'held' or lock.get('holderAlive') is False:
        return False
    grace = task_payload(task)['timeoutSec'] + HEADLESS_TIMEOUT_GRACE_SEC
    return at <= deadline + timedelta(seconds=grace)


def _fmt_kst(value):
    return value.astimezone(_KST).strftime('%Y-%m-%d %H:%M KST')


def end_report_stats(task):
    """Run counts for the end report, from runCount and the retained runHistory."""
    history = task.get('runHistory')
    history = [e for e in history if isinstance(e, dict)] if isinstance(history, list) else []
    success = sum(1 for e in history if e.get('status') == 'success')
    count = task.get('runCount')
    total = count if isinstance(count, int) and not isinstance(count, bool) else 0
    last = None
    if history:
        try:
            last = parse_dt(history[-1].get('finishedAt') or history[-1].get('startedAt'), 'runHistory')
        except ValueError:
            last = None
    return {'runs': max(total, len(history)), 'retained': len(history),
            'success': success, 'failure': len(history) - success, 'lastRunAt': last}


def end_report_origin():
    """Short one-way digest of this node's name, for the end-report marker.

    The tracking issue may be public, so the node name itself never goes into
    the comment. The digest only keeps two nodes that run a task with the same
    id and deadline against the same issue from taking each other's report for
    their own.
    """
    return hashlib.sha256(node_name().encode('utf-8')).hexdigest()[:12]


def end_report_marker(task, deadline):
    """Hidden line that identifies this task's report for this deadline.

    It is how a later attempt recognises a comment an earlier one already
    posted — after a `gh` timeout whose request did arrive, or a crash before
    `endReportedAt` was written.
    """
    return (f"<!-- agent-cron:end-report task={task.get('id')} "
            f"origin={end_report_origin()} deadline={fmt_dt(deadline)} -->")


def build_end_report(task):
    """`(body, marker)` of the end-report comment. Raises ValueError.

    Numbers, ids and timestamps only: never the prompt, the payload argv or
    cwd, anything a run printed, or the node name (the issue may be public;
    the marker carries a digest of it instead). The first line is a heading that says
    `종료 보고`, which is what timed_test_deadline_scan.py reads as the verdict
    of a booked deadline.
    """
    task_id = str(task.get('id') or '')
    if _VALID_TASK_ID.fullmatch(task_id) is None:
        raise ValueError('task id is not valid')
    deadline = task_deadline(task)
    ended = parse_dt(task.get('endedAt'), 'endedAt')
    if deadline is None or ended is None:
        raise ValueError('task has no deadline or has not ended')
    stats = end_report_stats(task)
    window = ''
    if stats['runs'] > stats['retained']:
        window = f" (보관된 최근 {stats['retained']}회 기준)"
    last = _fmt_kst(stats['lastRunAt']) if stats['lastRunAt'] is not None else '없음'
    marker = end_report_marker(task, deadline)
    lines = [
        f'## 감시 종료 보고 — {task_id} (실제 종료 {_fmt_kst(ended)})',
        '',
        f'- 선언 기한: {_fmt_kst(deadline)}',
        f'- 실제 종료: {_fmt_kst(ended)}',
        f"- 실행 횟수: {stats['runs']}회",
        f"- 성공 / 실패: {stats['success']}회 / {stats['failure']}회{window}",
        f'- 마지막 실행: {last}',
        '',
        'agent-cron이 기한이 지난 작업을 비활성화하고 남긴 자동 보고입니다. '
        '작업 지시문 · 명령 · 실행 출력은 싣지 않습니다.',
        '',
        marker,
    ]
    return '\n'.join(lines) + '\n', marker


class EndReportError(Exception):
    """A posting attempt that did not put the report on the issue."""

    def __init__(self, error_class, detail=''):
        super().__init__(error_class)
        self.error_class = error_class
        self.detail = detail


def _gh(args, stdin_text=''):
    env = os.environ.copy()
    env.setdefault('GH_PROMPT_DISABLED', '1')
    env.setdefault('NO_COLOR', '1')
    try:
        proc = subprocess.run(
            [gh_bin(), *args], input=stdin_text, capture_output=True,
            encoding='utf-8', errors='replace', env=env, timeout=END_REPORT_GH_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired:
        raise EndReportError('gh-timeout', f'no answer within {END_REPORT_GH_TIMEOUT_SEC}s') from None
    except (FileNotFoundError, PermissionError) as e:
        raise EndReportError('gh-missing', type(e).__name__) from None
    except OSError as e:
        raise EndReportError('gh-failed', short_text(str(e), 300)) from None
    if proc.returncode != 0:
        raise EndReportError('gh-failed', f'rc={proc.returncode}: {(proc.stderr or "").strip()[:300]}')
    return proc.stdout or ''


def _require_publishable(body):
    """Raise EndReportError unless `body` may leave the node.

    Same stance as the owner spool: without the canonical redactor nothing
    leaves the node, and a body that looks like a credential is not sent.
    """
    if _canonical_redaction is None:
        raise EndReportError('redaction-unavailable')
    try:
        blocked = bool(_canonical_redaction.contains_credential(body))
    except Exception:
        blocked = True
    if blocked:
        raise EndReportError('body-blocked')


def _issue_comment_bodies(repo, number):
    return _gh(['api', '--paginate', f'repos/{repo}/issues/{number}/comments',
                '--jq', '.[].body'])


def _post_issue_comment(repo, number, body):
    _gh(['issue', 'comment', str(number), '--repo', repo, '--body-file', '-'], body)


# ccc-side-effect: agent_cron.end_report
def post_end_report(task):
    """Put the task's end report on its tracking issue; `posted` or `already-posted`.

    The issue is read first: when it already carries this task's marker for
    this deadline nothing is posted. Raises EndReportError when the report is
    not known to be on the issue.
    """
    try:
        repo, number = parse_tracking_issue(task.get('trackingIssue'))
        body, marker = build_end_report(task)
    except ValueError as e:
        raise EndReportError('invalid-task', short_text(str(e), 300)) from None
    _require_publishable(body)
    if marker in _issue_comment_bodies(repo, number):
        return 'already-posted'
    _post_issue_comment(repo, number, body)
    return 'posted'


def _update_end_state(task_id, mutate):
    """Run `mutate(task)` on the stored task under the store lock.

    Returns a detached copy of the task after the write, or None when the task
    is gone or `mutate` returned False (nothing is written then). A store that
    cannot be read or written raises.
    """
    with store_lock():
        fresh, errors = load_doc()
        if errors or not isinstance(fresh, dict):
            detail = '; '.join(str(error) for error in errors or ['root is not an object'])
            raise RuntimeError(f'task store load failed during end handling: {detail[:2000]}')
        target = task_by_id(fresh, task_id)
        if target is None or mutate(target) is False:
            return None
        write_store(store, fresh)
        return json.loads(json.dumps(target))


# ccc-side-effect: agent_cron.end_report_alarm
def record_end_report_alarm(task, attempt, reason, at, error=None):
    """Owner alarm for a report that cannot be posted, through the failure-alarm spool."""
    task_id = str(task.get('id'))
    issue = task.get('trackingIssue')
    if reason == 'recovered':
        text = (f'agent-cron end-report alarm cleared: the end report of task {task_id} is on '
                f'{issue} (attempt {attempt}/{END_REPORT_MAX_ATTEMPTS})')
    else:
        lines = [
            f"agent-cron end-report alarm: task {task_id} ended at {task.get('endedAt')} "
            f"(deadline {task.get('deadline')}) but its end report could not be posted to "
            f"{issue} (attempt {attempt}/{END_REPORT_MAX_ATTEMPTS}, "
            f"{getattr(error, 'error_class', 'error')})"]
        # gh's own stderr is the only free text here; it goes through the
        # owner redaction, and is dropped when that cannot be guaranteed.
        detail = redact_for_owner(getattr(error, 'detail', ''), 300)
        if detail:
            lines.append(f'detail: {detail}')
        if reason == 'gave-up':
            lines.append(
                'no further attempt is made; post the report by hand, or re-arm with: '
                f'agent-cron.sh enable {task_id} (the next tick ends the task again and '
                'retries; a report already on the issue is not repeated)')
        else:
            lines.append(
                f'the task stays disabled and the post is retried with backoff until attempt '
                f'{END_REPORT_MAX_ATTEMPTS}, about 10.5 h after the end; check that gh is '
                'installed and authenticated for the scheduler account')
        text = '\n'.join(lines)
    # One relay condition per ended task (#2674), keyed by its endedAt, so the
    # "cleared" notice stops the re-notify chain of the alarm before it.
    text = with_condition_markers(text, [condition_marker(
        'end', task_id, {'alertedAt': task.get('endedAt'), 'reason': reason})])
    return write_failure_alarm_spool(
        task_id, f'end-report-{attempt}', text, [f'end-report={reason}'], at)


def _settle_issue_post(task_id, at, kind):
    """One posting attempt for one tracking-issue comment of one task. Never raises.

    `kind` names what differs between the end report and the reservation
    comment: the due test, the two state fields, the poster and the alarm.

    Order matters: the attempt is counted in the store BEFORE anything is sent,
    so a crash or a kill between the two can cost an attempt but never produce
    an unbounded series of comments; the posted stamp is written only after
    the comment is known to be on the issue. If that last write fails, the next
    attempt finds the comment by its marker and records it without posting.
    """
    attempts_field, posted_field = kind['attemptsField'], kind['postedField']

    def claim(task):
        if not kind['due'](task, at):
            return False  # another tick got here first, or the task changed
        task[attempts_field] = _attempt_count(task, attempts_field) + 1
        return True

    try:
        task = _update_end_state(task_id, claim)
    except Exception as e:
        return {'taskId': task_id, 'state': 'store-error', 'error': short_text(str(e), 300)}
    if task is None:
        return {'taskId': task_id, 'state': 'skipped'}
    attempt = _attempt_count(task, attempts_field)
    result = {'taskId': task_id, 'trackingIssue': task.get('trackingIssue'),
              'attempt': attempt, 'maxAttempts': END_REPORT_MAX_ATTEMPTS}
    try:
        outcome = kind['post'](task)
    except Exception as e:
        error = e if isinstance(e, EndReportError) else EndReportError('error', short_text(str(e), 300))
        gave_up = attempt >= END_REPORT_MAX_ATTEMPTS
        result.update({'state': 'gave-up' if gave_up else 'pending',
                       'errorClass': error.error_class})
        detail = redact_for_owner(error.detail, 300)
        if detail:
            result['error'] = detail
        if gave_up or attempt == END_REPORT_ALERT_AFTER:
            result['alarm'] = kind['alarm'](
                task, attempt, 'gave-up' if gave_up else 'failed', at, error)
        return result

    same = kind.get('same')

    def mark(stored):
        if same is not None and not same(task, stored):
            return False  # registered for something else while gh was running
        stored[posted_field] = fmt_dt(at)
        return True

    try:
        marked = _update_end_state(task_id, mark)
    except Exception as e:
        result.update({'state': 'posted-unrecorded', 'outcome': outcome,
                       'error': short_text(str(e), 300)})
        return result
    if marked is None and same is not None:
        # The comment is on the issue, but the stored task no longer asks for
        # it (removed, or its deadline / issue changed meanwhile).
        result.update({'state': 'superseded', 'outcome': outcome})
        return result
    result.update({'state': outcome, kind['stampKey']: fmt_dt(at)})
    if attempt > END_REPORT_ALERT_AFTER:
        result['alarm'] = kind['alarm'](task, attempt, 'recovered', at)
    return result


def _settle_end_report(task_id, at):
    """One posting attempt for one ended task's end report. Never raises."""
    return _settle_issue_post(task_id, at, {
        'due': end_report_due, 'post': post_end_report, 'alarm': record_end_report_alarm,
        'attemptsField': 'endReportAttempts', 'postedField': 'endReportedAt',
        'stampKey': 'reportedAt',
    })


def _end_passed_deadlines(at):
    """End every task past its deadline that still has to be ended (`_end_needed`).

    Returns `(ended, deferred, pending)` task-id lists; `pending` are the ended
    tasks with a posting attempt due now. Raises when the store cannot be read
    or written — nothing is posted for an end that is not on disk.
    """
    ended = []
    deferred = []
    pending = []
    with store_lock():
        fresh, errors = load_doc()
        if errors or not isinstance(fresh, dict):
            detail = '; '.join(str(error) for error in errors or ['root is not an object'])
            raise RuntimeError(f'task store load failed during end handling: {detail[:2000]}')
        for task, deadline in _past_deadline(fresh.get('tasks'), at):
            verdict, report_due = _end_step(task, deadline, at)
            if verdict == 'ended':
                ended.append(task.get('id'))
            elif verdict == 'deferred':
                deferred.append(task.get('id'))
            if report_due:
                pending.append(task.get('id'))
        if ended:
            write_store(store, fresh)
    return ended, deferred, pending


def end_sweep_lock_path():
    base = store.parent if str(store.parent) != '.' else Path.cwd()
    return base / 'locks' / 'deadline-end.flock'


def process_deadlines(data, at):
    """Deadline end handling for one `scheduler --execute` tick. Never raises.

    `data` (the store as this process read it) is only a cheap guard so a node
    with no deadline task pays nothing per tick; every decision is taken from
    a fresh read under the store lock. The network calls run outside that lock
    — `gh` can take seconds — under a non-blocking sweep lock instead, so two
    overlapping ticks cannot both post; the kernel drops it if this process dies.
    """
    out = {'state': 'none', 'ended': [], 'deferred': [], 'reports': []}
    try:
        tasks = data.get('tasks') if isinstance(data, dict) else None
        if not any(isinstance(task, dict) and task.get('deadline') for task in tasks or []):
            return out
        at = _as_dt(at) or datetime.now(timezone.utc).replace(second=0, microsecond=0)
        path = end_sweep_lock_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with _secure_fs.flock_guard(path, blocking=False) as acquired:
            if not acquired:
                return {**out, 'state': 'busy'}
            out['ended'], out['deferred'], pending = _end_passed_deadlines(at)
            for task_id in pending:
                out['reports'].append(_settle_end_report(task_id, at))
    except Exception as e:
        return {**out, 'state': 'error', 'error': short_text(str(e), 300)}
    if out['ended'] or out['deferred'] or out['reports']:
        out['state'] = 'handled'
    return out


# ---------------------------------------------------------------------------
# Reservation comment (#3102 stage 2)
#
# The owner rule asks every future-ending test to carry its absolute KST end
# in the tracking issue, and timed_test_deadline_scan.py tracks an issue only
# from such a booking. Stage 1 made agent-cron write the end; this writes the
# booking: a task registered with a `deadline` that is still ahead and a
# `trackingIssue` gets one comment on that issue stating the end date/time,
# what happens then and how a failure is classified.
#
# `add`/`edit` only record that the comment is owed (in the same store write
# as the registration, so they stay store-only and cannot fail or hang on
# GitHub); the next `scheduler --execute` tick posts it, with the same gh
# account, marker check, bounded retry and owner alarm as the end report.
# A task that carries no request — every task stored before this, and every
# task without both fields — is never touched.
RESERVATION_STATE_FIELDS = (
    'reservationDeadline', 'reservationRequestedAt', 'reservationPostedAt', 'reservationAttempts',
)


def reservation_target(task):
    """`(deadline, issue)` a reservation comment of this task is for, or None.

    The deadline is the UTC instant as text, so the same moment written with
    another offset is the same booking.
    """
    if not isinstance(task, dict):
        return None
    issue = task.get('trackingIssue')
    try:
        deadline = task_deadline(task)
        if deadline is None or not issue:
            return None
        parse_tracking_issue(issue)
    except ValueError:
        return None
    return fmt_dt(deadline), issue


def _reservation_open(task, at=None):
    """True while the recorded request still describes the task and its deadline is ahead."""
    target = reservation_target(task)
    if target is None or target[0] != task.get('reservationDeadline') or task.get('endedAt'):
        return False
    return at is None or task_deadline(task) > at


def request_reservation(task, previous, at, renew):
    """Record on `task`, about to be stored by add/edit, the reservation comment it owes.

    `previous` is the task as it was stored (None on `add`); `renew` says the
    command named `--deadline` or `--tracking-issue`. A request is recorded
    when the booking is new or changed, and when one of the two flags is
    given again while the current booking is not on the issue yet — that is
    how a booking that was given up on, or a task stored before this
    existed, is (re-)armed. Nothing is owed for a deadline that is not ahead
    or a task that has ended; a booking that changed to one of those forgets
    its state. Returns True when a request was recorded.
    """
    target = reservation_target(task)
    changed = previous is None or reservation_target(previous) != target
    if target is None or task.get('endedAt') or task_deadline(task) <= at:
        if changed:
            for field in RESERVATION_STATE_FIELDS:
                task.pop(field, None)
        return False
    posted = bool(task.get('reservationPostedAt')) and task.get('reservationDeadline') == target[0]
    if not changed and (posted or not renew):
        return False
    # A request whose alarm is open (the 3rd attempt failed, nothing posted)
    # keeps its stamp and continues from the alarm threshold, like a re-armed
    # end report: the alarm before it is not repeated, the attempts after it
    # are made again, and a success is still announced as "cleared" for the
    # same relay condition. Any other request starts from nothing.
    alarmed = (not task.get('reservationPostedAt') and task.get('reservationRequestedAt')
               and _attempt_count(task, 'reservationAttempts') >= END_REPORT_ALERT_AFTER)
    requested_at = task.get('reservationRequestedAt') if alarmed else fmt_dt(at)
    for field in RESERVATION_STATE_FIELDS:
        task.pop(field, None)
    task['reservationDeadline'] = target[0]
    task['reservationRequestedAt'] = requested_at
    if alarmed:
        task['reservationAttempts'] = END_REPORT_ALERT_AFTER
    return True


def reservation_view(task, at=None):
    """How a task's reservation comment stands — ids, counts and timestamps only."""
    if not isinstance(task, dict) or not task.get('reservationDeadline'):
        return None
    attempts = _attempt_count(task, 'reservationAttempts')
    if task.get('reservationPostedAt'):
        state = 'posted'
    elif attempts >= END_REPORT_MAX_ATTEMPTS:
        state = 'gave-up'
    elif not _reservation_open(task, at):
        state = 'lapsed'  # ended, past its deadline, or no longer the task's deadline
    else:
        state = 'pending'
    return {'deadline': task.get('reservationDeadline'), 'state': state,
            'requestedAt': task.get('reservationRequestedAt'),
            'postedAt': task.get('reservationPostedAt'),
            'attempts': attempts, 'maxAttempts': END_REPORT_MAX_ATTEMPTS}


def reservation_due(task, at):
    """True when a posting attempt for this task's reservation comment is due at `at`.

    Never past the deadline: a booking posted after the end it announces is
    not a booking (the deadline scanner reads it as a record, too).
    """
    if not isinstance(task, dict) or not task.get('reservationDeadline'):
        return False
    attempts = _attempt_count(task, 'reservationAttempts')
    if task.get('reservationPostedAt') or attempts >= END_REPORT_MAX_ATTEMPTS:
        return False
    if not _reservation_open(task, at):
        return False
    try:
        requested = parse_dt(task.get('reservationRequestedAt'), 'reservationRequestedAt')
    except ValueError:
        requested = None
    # An unreadable or missing stamp must not strand the comment.
    return requested is None or _post_attempt_due(requested, attempts, at)


def reservation_preview(data, at):
    """Read-only: the reservation comments a `scheduler --execute` tick at `at` would try."""
    at = _as_dt(at)
    tasks = data.get('tasks') if isinstance(data, dict) else None
    return {'wouldPost': [task.get('id') for task in tasks or []
                          if at is not None and reservation_due(task, at)]}


def _reservation_marker_prefix(task):
    return f"<!-- agent-cron:reservation task={task.get('id')} origin={end_report_origin()} until="


def reservation_marker(task, deadline):
    """Hidden line that identifies this task's reservation for this deadline.

    Same job as the end-report marker: a later attempt, a re-registration
    (`remove` + `add`) or a retry after an ambiguous failure recognises the
    comment that is already on the issue. The key is `until`, not `deadline`:
    the deadline scanner takes a line with the bare word `deadline` and a date
    for a booking of its own, and a task id may well contain a date.
    """
    return f'{_reservation_marker_prefix(task)}{fmt_dt(deadline)} -->'


def _retry_span_text():
    minutes = END_REPORT_RETRY_BASE_SEC * (2 ** (END_REPORT_MAX_ATTEMPTS - 1) - 1) // 60
    return f'{minutes // 60}시간 {minutes % 60}분' if minutes % 60 else f'{minutes // 60}시간'


def build_reservation(task, replaces=False):
    """`(body, marker)` of the reservation comment. Raises ValueError.

    Like the end report: numbers, ids and timestamps only — never the prompt,
    the payload argv or cwd, the schedule or the node name. It is written to
    be read by timed_test_deadline_scan.py as a booking and as nothing else:

    - exactly one line carries both a deadline keyword (`종료 일시`) and a
      date, and that line holds nothing but the deadline. The task id stays
      on lines without such a keyword, because an id may contain a date;
    - no word the scanner takes for a verdict or a finished test appears
      anywhere: not the end report's own heading words, not `판정` (hence
      `확인 기준`), not `완료`, `통과`, `합격`, `연장`, `재관측`;
    - no duration is written as an offset the scanner would take for a
      relative-only test (`N시간 후/뒤`).

    `replaces` adds a line saying this booking takes the place of an earlier
    one of the same task.
    """
    task_id = str(task.get('id') or '')
    if _VALID_TASK_ID.fullmatch(task_id) is None:
        raise ValueError('task id is not valid')
    deadline = task_deadline(task)
    if deadline is None:
        raise ValueError('task has no deadline')
    marker = reservation_marker(task, deadline)
    check = (f'- 확인 방법: 작업이 등록된 곳에서 `agent-cron.sh list`의 Deadlines 표, 또는 '
             f'`agent-cron.sh run {task_id} --dry-run --json`의 `end` 항목을 봅니다(둘 다 읽기 전용).')
    if end_action(task) == 'report':
        lines = [
            '- 종료 시 동작: 종료 일시가 지난 뒤 첫 스케줄러 틱에 agent-cron이 작업을 비활성화하고, '
            '이 이슈에 자동 보고 코멘트(실행 횟수 · 성공/실패 횟수 · 마지막 실행 시각)를 남깁니다.',
            check,
            '- 확인 기준: 종료 일시 뒤 이 이슈에 자동 보고 코멘트가 올라오면 정상입니다.',
            '- 실패 분류:',
            '  - 게시 실패: 종료 일시 뒤 첫 틱에 자동 보고 코멘트가 올라오지 않은 경우입니다. agent-cron이 '
            f'간격을 늘려 가며 최대 {END_REPORT_MAX_ATTEMPTS}회까지(약 {_retry_span_text()}에 걸쳐) '
            f'게시를 시도하고, {END_REPORT_ALERT_AFTER}회째 실패와 마지막 실패 때 오너에게 경보를 보냅니다.',
            '  - 조기 삭제: 종료 일시 전에 작업이 저장소에서 삭제되면 자동 보고 코멘트는 없습니다. '
            '이때는 사람이 이 이슈에 결과를 직접 적어야 합니다.',
            '  - 저장소 읽기 실패: 작업 저장소를 읽지 못하는 동안에는 비활성화도 게시도 하지 않습니다. '
            '저장소를 고친 뒤 첫 틱에 처리합니다.',
        ]
    else:
        lines = [
            '- 종료 시 동작: 종료 일시가 지난 뒤 첫 스케줄러 틱에 agent-cron이 작업을 비활성화합니다. '
            '자동 보고 코멘트는 남기지 않습니다(`onEnd: none`).',
            check,
            '- 확인 기준: 종료 일시 뒤 사람이 이 이슈에 결과를 직접 적어야 마무리됩니다.',
            '- 실패 분류:',
            '  - 기록 누락: 종료 일시가 지났는데 이 이슈에 사람이 적은 결과가 없는 경우입니다. '
            'agent-cron은 이를 알리지 않습니다.',
            '  - 조기 삭제: 종료 일시 전에 작업이 저장소에서 삭제되면 비활성화 기록(`endedAt`)도 남지 않습니다.',
            '  - 저장소 읽기 실패: 작업 저장소를 읽지 못하는 동안에는 비활성화하지 않습니다. '
            '저장소를 고친 뒤 첫 틱에 처리합니다.',
        ]
    body = [f'## 감시 예약 — `{task_id}`', '', f'- 종료 일시: {_fmt_kst(deadline)}', *lines, '']
    if replaces:
        body += ['같은 작업의 이전 예약 코멘트를 대신합니다(종료 일시가 바뀌었습니다).', '']
    body += ['agent-cron이 작업 등록 때 남긴 자동 예약 코멘트입니다. '
             '작업 지시문 · 명령 · 실행 출력은 싣지 않습니다.', '', marker]
    return '\n'.join(body) + '\n', marker


# ccc-side-effect: agent_cron.reservation_comment
def post_reservation(task):
    """Put the task's reservation comment on its tracking issue; `posted` or `already-posted`.

    The issue is read first: when it already carries this task's marker for
    this deadline nothing is posted — whether an earlier attempt, an earlier
    registration of the same task or a crash before the stamp left it there.
    A marker of the same task for another deadline makes the new comment say
    that it replaces the earlier booking. Raises EndReportError when the
    comment is not known to be on the issue.
    """
    try:
        repo, number = parse_tracking_issue(task.get('trackingIssue'))
        body, marker = build_reservation(task)
    except ValueError as e:
        raise EndReportError('invalid-task', short_text(str(e), 300)) from None
    _require_publishable(body)
    existing = _issue_comment_bodies(repo, number)
    if marker in existing:
        return 'already-posted'
    if _reservation_marker_prefix(task) in existing:
        body, _marker = build_reservation(task, replaces=True)
        _require_publishable(body)
    _post_issue_comment(repo, number, body)
    return 'posted'


# ccc-side-effect: agent_cron.reservation_alarm
def record_reservation_alarm(task, attempt, reason, at, error=None):
    """Owner alarm for a reservation comment that cannot be posted, through the failure-alarm spool."""
    task_id = str(task.get('id'))
    issue = task.get('trackingIssue')
    if reason == 'recovered':
        text = (f'agent-cron reservation alarm cleared: the reservation comment of task {task_id} '
                f'is on {issue} (attempt {attempt}/{END_REPORT_MAX_ATTEMPTS})')
    else:
        lines = [
            f"agent-cron reservation alarm: task {task_id} was registered with deadline "
            f"{task.get('deadline')} but its reservation comment could not be posted to "
            f"{issue} (attempt {attempt}/{END_REPORT_MAX_ATTEMPTS}, "
            f"{getattr(error, 'error_class', 'error')})"]
        # gh's own stderr is the only free text here; it goes through the
        # owner redaction, and is dropped when that cannot be guaranteed.
        detail = redact_for_owner(getattr(error, 'detail', ''), 300)
        if detail:
            lines.append(f'detail: {detail}')
        if reason == 'gave-up':
            lines.append(
                'no further attempt is made; write the end date/time on the issue by hand, or '
                f"re-arm with: agent-cron.sh edit {task_id} --deadline {task.get('deadline')} "
                '(a comment already on the issue is not repeated)')
        else:
            lines.append(
                f'the task itself is not affected; the post is retried with backoff until attempt '
                f'{END_REPORT_MAX_ATTEMPTS} or until the deadline passes; check that gh is '
                'installed and authenticated for the scheduler account')
        text = '\n'.join(lines)
    # One relay condition per request, keyed by its reservationRequestedAt, so
    # the "cleared" notice stops the re-notify chain of the alarm before it.
    text = with_condition_markers(text, [condition_marker(
        'book', task_id, {'alertedAt': task.get('reservationRequestedAt'), 'reason': reason})])
    return write_failure_alarm_spool(
        task_id, f'reservation-{attempt}', text, [f'reservation={reason}'], at)


def _settle_reservation(task_id, at):
    """One posting attempt for one task's reservation comment. Never raises."""
    return _settle_issue_post(task_id, at, {
        'due': reservation_due, 'post': post_reservation, 'alarm': record_reservation_alarm,
        'attemptsField': 'reservationAttempts', 'postedField': 'reservationPostedAt',
        'stampKey': 'postedAt',
        # The comment that went out is for the claimed booking; stamp only a
        # task that still asks for exactly that one.
        'same': lambda claimed, stored: (
            reservation_target(stored) == reservation_target(claimed)
            and stored.get('reservationDeadline') == claimed.get('reservationDeadline')),
    })


def process_reservations(data, at):
    """Reservation comments for one `scheduler --execute` tick. Never raises.

    `data` (the store as this process read it) only selects the candidates, so
    a node with no open request pays nothing per tick and takes no lock; each
    attempt is then claimed on a fresh read under the store lock. The network
    calls run outside that lock, under the same non-blocking sweep lock as the
    end reports, so two overlapping ticks cannot both post.
    """
    out = {'state': 'none', 'comments': []}
    try:
        at = _as_dt(at) or datetime.now(timezone.utc).replace(second=0, microsecond=0)
        tasks = data.get('tasks') if isinstance(data, dict) else None
        due = [task.get('id') for task in tasks or [] if reservation_due(task, at)]
        if not due:
            return out
        path = end_sweep_lock_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with _secure_fs.flock_guard(path, blocking=False) as acquired:
            if not acquired:
                return {**out, 'state': 'busy'}
            for task_id in due:
                out['comments'].append(_settle_reservation(task_id, at))
    except Exception as e:
        return {**out, 'state': 'error', 'error': short_text(str(e), 300)}
    out['state'] = 'handled'
    return out


def _refresh_locked_task(task_id, plan_at):
    """Re-read one task under its held run lock and re-plan only it (#2741).

    Returns {'task': None} when the task is gone, otherwise the fresh task with
    its due verdict, status and scheduledAt at the tick's `at`. Planning only
    this task keeps the per-run cost flat (scheduler_execute already avoided an
    all-tasks replan per run). A store that cannot be read raises.
    """
    with store_lock():
        fresh, errors = load_doc()
    if errors:
        raise RuntimeError('task store load failed before run: ' + '; '.join(str(e) for e in errors)[:2000])
    if not isinstance(fresh, dict):
        raise RuntimeError('task store load failed before run: root is not an object')
    task = task_by_id(fresh, task_id)
    if task is None:
        return {'task': None}
    _plan, row = run_plan_for({'tasks': [task]}, task_id, plan_at)
    row = row or {}
    return {'task': task, 'due': bool(row.get('due')), 'status': row.get('status'),
            'scheduledAt': row.get('scheduledAt')}


def run_execute(data, task_id, at_value, as_json, plan_row=None, plan_at=None):  # noqa: C901 -- #348 baseline hotspot
    task = task_by_id(data, task_id)
    if not task:
        return {'ok': False, 'mode': 'run-execute', 'taskId': task_id, 'error': 'task id not found'}, as_json, 1
    # scheduler_execute already holds the due plan; when it hands this task's
    # row (and the plan's at) over, skip the per-task all-tasks replan. The
    # manual `run` path keeps the defaults and plans for itself.
    if plan_row is None or plan_at is None:
        plan, plan_row = run_plan_for(data, task_id, at_value)
        if plan_row is None:
            return {'ok': False, 'mode': 'run-execute', 'taskId': task_id, 'error': 'task id not found in due plan'}, as_json, 1
        plan_at = plan.get('at')
    row = plan_row
    base = {
        'mode': 'run-execute',
        'store': str(store),
        'at': plan_at,
        'taskId': task_id,
        'scheduledAt': row.get('scheduledAt'),
        'due': bool(row.get('due')),
        'notification': notification_base(task),
    }
    current_limit = run_limit_metadata(task)
    if current_limit['reached']:
        return {**base, 'ok': True, 'status': 'run-limit-reached', 'runLimit': current_limit, 'mutations': mutation_flags(False, False, False)}, as_json, 0
    if not task.get('enabled'):
        return {**base, 'ok': True, 'status': 'disabled', 'mutations': mutation_flags(False, False, False)}, as_json, 0
    if row.get('status') == 'deadline-passed':
        # #3102: never run past the deadline. The end itself (disable + end
        # report) belongs to the scheduler tick, not to a manual run.
        return {**base, 'ok': True, 'status': 'deadline-passed', 'end': end_metadata(task, plan_at),
                'mutations': mutation_flags(False, False, False)}, as_json, 0
    if not row.get('due'):
        return {**base, 'ok': True, 'status': 'not-due', 'mutations': mutation_flags(False, False, False)}, as_json, 0
    at = parse_dt(plan_at, '--at')
    scheduled_at = row.get('scheduledAt') or fmt_dt(at)
    run_id = f'{task_id}-{int(at.timestamp())}-{os.getpid()}'
    # #2741: from here until the lock is released SIGTERM must not kill the
    # process outright — that is what left dead run locks behind.
    restore_term = install_termination_handler()
    try:
        acquired, lock = acquire_for_run(task_id, task, run_id, scheduled_at, at)
    except Exception as e:
        # #2741: one task's unusable lock (guard/lock file permissions, a
        # directory in its place, a full disk) is that task's failure. Raised
        # out of here it reached scheduler_plan's blanket handler, which
        # reported the whole tick as `scheduler-error`, dropped the results of
        # tasks already run and never started the rest. Nothing was acquired,
        # so nothing needs releasing; the occurrence stays due.
        restore_term()
        return {**base, 'ok': False, 'status': 'lock-error', 'runId': run_id,
                'lock': {'state': 'error', 'path': str(lock_path(task_id)), 'error': short_text(str(e))},
                'mutations': mutation_flags(False, False, False)}, as_json, 1
    except BaseException:
        restore_term()
        raise
    if not acquired:
        restore_term()
        return {**base, 'ok': False, 'status': 'locked' if lock.get('state') in {'held','stale'} else lock.get('state','lock-error'), 'runId': run_id, 'lock': lock, 'mutations': mutation_flags(False, False, False)}, as_json, 1
    # #2741: `data` is the store as this process read it — for a scheduler
    # tick, before the earlier due tasks ran, which can take many minutes. In
    # that window the task may have been disabled, removed, rescheduled or run
    # by a manual `run` (which committed its own runCount/runHistory). Only now,
    # holding the lock that every run of this task takes, is its definition and
    # run state stable, so decide and run from a fresh read.
    try:
        refreshed = _refresh_locked_task(task_id, plan_at)
    except Exception as e:
        refreshed = {'error': short_text(str(e))}
    if refreshed.get('task') is None or not refreshed.get('due'):
        early_release = release_for_run(task_id, run_id)
        restore_term()
        if refreshed.get('error'):
            skip = {'ok': False, 'status': 'store-error', 'error': refreshed['error']}
        elif refreshed.get('task') is None:
            skip = {'ok': True, 'status': 'removed'}
        else:
            # disabled / run-limit-reached say why; anything else (already
            # run, rescheduled, waiting on retry backoff) is simply not due.
            planned = refreshed.get('status')
            skip = {'ok': True, 'status': planned if planned in {
                'disabled', 'run-limit-reached', 'deadline-passed'} else 'not-due'}
        return {**base, **skip, 'runId': run_id, 'staleDefinition': True,
                'lock': {'state': lock.get('state'), 'path': lock.get('path'), 'release': early_release},
                'mutations': mutation_flags(True, False, False)}, as_json, 0 if skip['ok'] and early_release.get('ok') else 1
    task = refreshed['task']
    if refreshed.get('scheduledAt'):
        scheduled_at = refreshed['scheduledAt']
    base = {**base, 'scheduledAt': scheduled_at, 'notification': notification_base(task)}
    if _TERMINATION['signum'] is not None:
        # Asked to stop before this run started: nothing ran, so nothing is
        # recorded and the occurrence stays due for the next tick.
        early_release = release_for_run(task_id, run_id)
        restore_term()
        return {**base, 'ok': False, 'status': 'terminated', 'runId': run_id,
                'terminatedBySignal': _TERMINATION['signum'],
                'lock': {'state': lock.get('state'), 'path': lock.get('path'), 'release': early_release},
                'mutations': mutation_flags(True, False, False)}, as_json, 1
    headless = None
    release = {'ok': False, 'state': 'not-attempted'}
    notification = notification_base(task)
    failure_alarm = {'state': 'not-evaluated'}
    status = 'failed'
    ok = False
    rc = 1
    one_shot_disabled = False
    persist_error = None
    persisted = False
    terminated = None
    # #3076: `at` is the tick the run was started for. A notice stamped with it
    # read as if a run that took 50 minutes had been reported 50 minutes late.
    # The elapsed time is measured on the monotonic clock and added to `at`, so
    # an explicit --at (tests, replays) still yields deterministic stamps.
    work_started = time.monotonic()
    try:
        try:
            headless = run_headless_interruptible(task)
            exit_code = headless.get('exitCode')
            ok = exit_code in success_exit_codes(task)
            # A timed-out run is never a success even if 124 were listed.
            if ok and headless.get('timedOut'):
                ok = False
            if ok:
                status = 'success'
            elif headless.get('timedOut'):
                status = 'timeout'
            else:
                status = 'failed'
            rc = 0 if ok else 1
        except RunTerminated as e:
            # The run was cut short. Record it as the failed run it is (exit
            # 128+signal, like a shell) so history, the owner notice, retry
            # backoff and the run limit all apply, then release the lock in
            # the finally below instead of dying with it held (#2741).
            terminated = e.signum
            headless = {
                **headless_metadata(task, execute=True),
                'exitCode': 128 + e.signum,
                'stdout': '',
                'stderr': (f'run terminated by signal {e.signum} before it finished '
                           '(the scheduler was stopped mid-run)'),
                'failureClassHint': 'other',
            }
            ok = False
            status = 'failed'
            rc = 1
        except Exception as e:
            headless = {
                **headless_metadata(task, execute=True),
                'exitCode': 127,
                'stdout': '',
                'stderr': short_text(str(e)),
                # A runner that cannot be spawned is a missing CLI; any other
                # pre-spawn error (bad payload) is not.
                'failureClassHint': (
                    'cli_missing' if isinstance(e, (FileNotFoundError, PermissionError))
                    else 'other'
                ),
            }
            ok = False
            status = 'failed'
            rc = 1
        finished_at = at + timedelta(seconds=int(max(0.0, time.monotonic() - work_started)))
        notification = write_owner_spool(task, task_id, run_id, scheduled_at, status, headless,
                                         finished_at)
        notify_state = notification.get('delivery') or 'none'
        if task.get('notify', 'none') == 'none':
            notify_state = 'none'
        attempt = history_attempt(task, scheduled_at)
        entry = {
            'runId': run_id,
            'scheduledAt': scheduled_at,
            'startedAt': fmt_dt(at),
            'finishedAt': fmt_dt(finished_at),
            'status': status,
            'exitCode': headless.get('exitCode') if isinstance(headless, dict) else None,
            'attempt': attempt,
            'notifyState': notify_state,
        }
        # Bounded enum from exit code + stderr only (#1821). It is kept in the
        # alarm state file, not the task store, so tasks.json stays valid
        # under the pre-#1821 schema and a revert cannot brick the scheduler.
        failure_class = classify_failure(
            status,
            entry['exitCode'],
            (headless or {}).get('stderr', ''),
            (headless or {}).get('failureClassHint'),
        )
        append_run_history(task, entry)
        # Only a prompt task's auth/CLI class is trusted to be permanent: a
        # command task's own stderr (a 401 from a restarting service) or a
        # momentarily missing cwd also maps to auth_failed/cli_missing and
        # must keep its backoff retry (#1821 review F2). The same gate keeps
        # `lingering_background` (#3076, the run's work was done) from a
        # retry that would repeat it, for prompt tasks only.
        is_prompt = task_payload(task)['kind'] == 'prompt'
        retry = apply_retry_transition(task, scheduled_at, attempt, run_id, status, at,
                                       failure_class=failure_class if is_prompt else None)
        run_limit = apply_run_limit(task)
        if run_limit['reached'] and retry.get('retryEligibleAt'):
            retry = {**retry, 'retryEligibleAt': None, 'cancelledByRunLimit': True}
        task['lastRunAt'] = scheduled_at
        task['lastStatus'] = status
        task['lastRunId'] = run_id
        if status == 'success' and not task.get('keepAfterRun'):
            try:
                spec = parse_schedule(task.get('schedule') or '', task.get('timezone', 'UTC'))
                if spec.get('kind') == 'once':
                    task['enabled'] = False
                    one_shot_disabled = True
            except Exception:
                pass
        # Not write_doc(data): `data` was read before the headless work ran and
        # is stale by now, so writing it whole would silently revert anything
        # added or edited in the meantime.
        # `enabled` may also have been cleared by apply_run_limit, not just by
        # one-shot completion; both are the run's own decision.
        #
        # A throw here must NOT escape run_execute. The headless work and the
        # owner notification have already happened; letting the exception reach
        # run_dry_plan's blanket handler reported the whole call as
        # {'mode': 'run-dry-run-read-only', 'taskId': None} -- an executed,
        # notified run recorded as a read-only dry run. Worse, lastRunAt/
        # runCount stay unwritten, so the next scheduler tick sees the same
        # occurrence as never-run and executes (and notifies) it again.
        # Report the persist failure against the real mode instead.
        try:
            persisted = bool(commit_run_state(task_id, task, disable=task.get('enabled') is False))
        except Exception as e:
            persist_error = short_text(str(e))
        failure_alarm = record_failure_alarm(
            task_id, task, run_id, status, failure_class, at,
            immediate=retry.get('notRetryable') in IMMEDIATE_ALERT_FAILURE_CLASSES)
    finally:
        if persist_error is None:
            release = release_for_run(task_id, run_id)
        else:
            release = quarantine_persist_failure(task_id, run_id, at)
        restore_term()
    result = {
        **base,
        'ok': ok,
        'status': status,
        'runId': run_id,
        'lock': {'state': lock.get('state'), 'path': lock.get('path'), 'release': release},
        'headless': headless or headless_metadata(task, execute=True),
        'notification': notification,
        'failureAlarm': failure_alarm,
        'oneShotDisabled': one_shot_disabled,
        'retry': retry,
        'runLimit': run_limit,
        'mutations': mutation_flags(
            True,
            persisted,
            headless is not None,
            notification.get('delivery') == 'spooled' or failure_alarm.get('delivery') == 'spooled',
            persisted,
        ),
    }
    if terminated is not None:
        result['terminatedBySignal'] = terminated
    if persist_error is not None:
        # The run really happened; only its durable record failed. Surface it
        # loudly (non-zero rc) so the operator repairs the store instead of
        # letting the next tick re-execute this occurrence.
        result['ok'] = False
        result['persistError'] = persist_error
        result['status'] = 'persist-failed'
        rc = 1
    if not release.get('ok'):
        result['ok'] = False
        result['releaseError'] = release
        rc = 1
    return result, as_json, rc


def emit_run(result, as_json):
    if result is None:
        print('agent-cron run returned no result', file=sys.stderr)
        return
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        title = '# agent-cron run dry-run plan' if result.get('mode') == 'run-dry-run-read-only' else '# agent-cron run result'
        print(title + '\n')
        print(f"- task: `{result.get('taskId')}`")
        # Failure shapes (unknown task id, not in due plan) carry only
        # ok/mode/taskId/error. Reading 'at' from them raised KeyError, so an
        # unknown task id produced a traceback instead of the reason — and the
        # reason was never printed in text mode even when it survived.
        if result.get('error'):
            print(f"- error: `{result['error']}`")
            return
        print(f"- at: `{result.get('at')}`")
        print(f"- due: `{str(result.get('due')).lower()}` status=`{result.get('status')}` scheduledAt=`{result.get('scheduledAt') or ''}`")
        if result.get('lock'):
            print(f"- lock: `{result['lock'].get('state')}` `{result['lock'].get('path')}`")
        if result.get('headless'):
            print(f"- headless: `{result['headless'].get('command')}` execute=`{str(result['headless'].get('execute')).lower()}` exit=`{result['headless'].get('exitCode', '')}`")
        print(f"- mutations: `{json.dumps(result.get('mutations', {}), ensure_ascii=False, sort_keys=True)}`")


def emit_due(plan, as_json):
    if as_json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return
    print('# agent-cron due plan\n')
    print(f"- store: `{plan['store']}`")
    print(f"- at: `{plan['at']}`")
    print('- mode: dry-run/read-only; no execution, push, scheduler, systemd, crontab, or state writes\n')
    if not plan['tasks']:
        print('No agent-cron tasks are defined.')
    else:
        print('| id | status | schedule | due | due count | missed | scheduled at | next due | lock |')
        print('|---|---|---|---:|---:|---:|---|---|---|')
        for task in plan['tasks']:
            print(f"| `{task['id']}` | `{task['status']}` | `{task['schedule']}` | {str(task['due']).lower()} | {task['dueCount']} | {task['missedRuns']} | `{task['scheduledAt'] or ''}` | `{task['nextDueAt'] or ''}` | `{task['lockState']}` |")
    if plan['errors']:
        print('\n## Errors')
        for error in plan['errors']:
            print(f'- {error}')


def emit_list(data, as_json):
    norm = normalize(data)
    if as_json:
        print(json.dumps(norm, ensure_ascii=False, indent=2))
        return
    print('# agent-cron tasks\n')
    print(f'- store: `{store}`')
    print('- mode: store/list/due only; no execution, push, scheduler, systemd, crontab, or state writes\n')
    if not norm['tasks']:
        print('No agent-cron tasks are defined.')
        return
    print('| id | schedule | enabled | notify | catch-up | tools | last status |')
    print('|---|---|---:|---|---|---|---|')
    for task in norm['tasks']:
        tools = ','.join(task['allowedTools']) if task['allowedTools'] else '(default)'
        print(f"| `{task['id']}` | `{task['schedule']}` | {str(task['enabled']).lower()} | `{task['notify']}` | `{task['catchUpPolicy']}` | `{tools}` | `{task.get('lastStatus') or 'unknown'}` |")
    with_deadline = [task for task in norm['tasks'] if task.get('deadline')]
    if with_deadline:
        # #3102: a separate table so the main one keeps its columns.
        print('\n## Deadlines\n')
        print('| id | deadline | tracking issue | on end | ended at | end report | reservation |')
        print('|---|---|---|---|---|---|---|')
        for task in with_deadline:
            view = end_view(task) or {}
            booked = reservation_view(task) or {}
            print(f"| `{task['id']}` | `{task['deadline']}` | `{task.get('trackingIssue') or ''}` | `{end_action(task)}` | `{view.get('endedAt') or ''}` | `{view.get('report') or ''}` | `{booked.get('state') or ''}` |")


def _crud_str(value, flag):
    return value


def _crud_int(value, flag):
    try:
        return int(value)
    except ValueError:
        raise ValueError(f'{flag} requires an integer') from None


def _crud_csv(value, flag):
    return [item for item in value.split(',') if item]


def _crud_int_csv(value, flag):
    out = []
    for item in value.split(','):
        item = item.strip()
        if not item:
            continue
        try:
            out.append(int(item))
        except ValueError:
            raise ValueError(f'{flag} requires a comma-separated integer list') from None
    if not out:
        raise ValueError(f'{flag} requires at least one value') from None
    return out


# flag -> (bucket, field key, cast). bucket 'argv' appends command words.
CRUD_VALUE_FLAGS = {
    '--schedule': ('fields', 'schedule', _crud_str),
    '--prompt': ('fields', 'prompt', _crud_str),
    '--name': ('fields', 'name', _crud_str),
    '--timezone': ('fields', 'timezone', _crud_str),
    '--notify': ('fields', 'notify', _crud_str),
    '--notify-chat-id': ('fields', 'notifyChatId', _crud_str),
    '--permission-mode': ('fields', 'permissionMode', _crud_str),
    '--catch-up-policy': ('fields', 'catchUpPolicy', _crud_str),
    '--anchor-at': ('fields', 'anchorAt', _crud_str),
    '--not-before': ('fields', 'notBefore', _crud_str),
    '--deadline': ('fields', 'deadline', _crud_str),
    '--tracking-issue': ('fields', 'trackingIssue', _crud_str),
    '--on-end': ('fields', 'onEnd', _crud_str),
    '--redact-profile': ('fields', 'redactProfile', _crud_str),
    '--allowed-tools': ('fields', 'allowedTools', _crud_csv),
    '--success-exit-codes': ('fields', 'successExitCodes', _crud_int_csv),
    '--max-catchup': ('fields', 'maxCatchup', _crud_int),
    '--lock-timeout-sec': ('fields', 'lockTimeoutSec', _crud_int),
    '--max-run-history': ('fields', 'maxRunHistory', _crud_int),
    '--max-runs': ('fields', 'maxRuns', _crud_int),
    '--failure-alert-after': ('fields', 'failureAlertAfter', _crud_int),
    '--failure-tier': ('fields', 'failureTier', _crud_str),
    '--cwd': ('payload', 'cwd', _crud_str),
    '--model': ('payload', 'model', _crud_str),
    '--timeout-sec': ('payload', 'timeoutSec', _crud_int),
    '--output-max-bytes': ('payload', 'outputMaxBytes', _crud_int),
    '--argv': ('argv', None, _crud_str),
}
CRUD_BOOL_FLAGS = ('--keep-after-run', '--disabled', '--json')


def parse_crud_args(raw):
    """Parse `<task-id> [flags]` for add/remove/enable/disable."""
    args = shlex.split(raw or '')
    if not args or args[0].startswith('-'):
        raise ValueError('a task id is required')
    task_id = args[0]
    buckets = {'fields': {}, 'payload': {}}
    argv = []
    bools = {flag: False for flag in CRUD_BOOL_FLAGS}
    i = 1
    while i < len(args):
        arg = args[i]
        if arg in bools:
            bools[arg] = True
            i += 1
            continue
        spec = CRUD_VALUE_FLAGS.get(arg)
        if spec is None:
            raise ValueError(f'unknown flag: {arg}')
        i += 1
        if i >= len(args):
            raise ValueError(f'{arg} requires a value')
        bucket, key, cast = spec
        value = cast(args[i], arg)
        if bucket == 'argv':
            argv.append(value)
        else:
            buckets[bucket][key] = value
        i += 1
    fields = buckets['fields']
    if bools['--keep-after-run']:
        fields['keepAfterRun'] = True
    return (task_id, fields, buckets['payload'], argv,
            bools['--disabled'], bools['--json'])


def _crud_add(data, base, as_json, task_id, fields, payload, argv, disabled):
    tasks = data.setdefault('tasks', [])
    if task_by_id(data, task_id):
        return {**base, 'ok': False, 'error': 'task id already exists'}, as_json, 1
    task = {'id': task_id, 'enabled': not disabled, 'prompt': '', 'schedule': ''}
    task.update(fields)
    if argv:
        payload = {'kind': 'command', 'argv': argv, **payload}
    elif payload:
        payload = {'kind': 'prompt', **payload}
    if payload:
        task['payload'] = payload
    if not task.get('schedule'):
        return {**base, 'ok': False, 'error': '--schedule is required'}, as_json, 2
    if not task.get('prompt'):
        return {**base, 'ok': False, 'error': '--prompt is required (for command payloads it is the human description)'}, as_json, 2
    task.setdefault('notify', 'none')
    try:
        spec = parse_schedule(task['schedule'], task.get('timezone', 'UTC'))
        parse_dt(task.get('notBefore'), 'notBefore')
        # #2314: --at overrides the creation clock, as it does for due/run.
        created = parse_dt(at_raw, '--at') if at_raw else datetime.now(timezone.utc).replace(microsecond=0)
        # #3102: a deadline that is already over would end the task on the
        # next tick, and with onEnd=report post a comment for a task that
        # never ran. On `add` that is a typo; `edit` may set one to end early.
        deadline = parse_deadline(task.get('deadline'), 'deadline')
        if deadline is not None and deadline <= created:
            raise ValueError(f"deadline {task['deadline']} is not in the future")
        # #3102 stage 2: recorded here, posted by the next scheduler tick.
        requested = request_reservation(task, None, created, True)
    except ValueError as e:
        return {**base, 'ok': False, 'error': f'invalid schedule bounds: {e}'}, as_json, 2
    # #2314: a never-run cron task scans occurrences from 366 days back, so a
    # date-pinned one-shot ("0 9 15 10 *") added the day before would fire
    # last year's occurrence at once. Default notBefore to the creation time
    # (creation minute inclusive via due_plan's notBefore floor). notBefore is
    # already in the schema, so older builds can still read the store.
    # Interval/at kinds keep their own never-run rules and are not stamped.
    if spec.get('kind', 'cron') == 'cron' and 'notBefore' not in fields:
        task['notBefore'] = fmt_dt(created)
    candidate = {**data, 'tasks': tasks + [task]}
    errors = validate_store(candidate)
    if errors:
        return {**base, 'ok': False, 'error': errors[0], 'errors': errors}, as_json, 1
    tasks.append(task)
    write_doc(data)
    return {**base, 'ok': True, 'task': {k: v for k, v in task.items() if k != 'prompt'},
            **_crud_reservation(task, created, requested),
            'mutations': {'taskStoreWrite': True}}, as_json, 0


def _crud_reservation(task, at, requested):
    """`reservation` block of an add/edit result (absent when the task has none)."""
    view = reservation_view(task, at)
    return {} if view is None else {'reservation': {**view, 'requested': requested}}


def _crud_edit(data, base, as_json, task_id, fields, payload, argv, disabled):
    """Set-only partial update: provided flags overwrite; payload flags merge."""
    tasks = data.setdefault('tasks', [])
    task = task_by_id(data, task_id)
    if not task:
        return {**base, 'ok': False, 'error': 'task id not found'}, as_json, 1
    if not (fields or payload or argv or disabled):
        return {**base, 'ok': False, 'error': 'edit requires at least one field flag'}, as_json, 2
    updated = {**task}
    updated.update(fields)
    if disabled:
        updated['enabled'] = False
    if argv or payload:
        merged_payload = dict(task.get('payload') or {})
        if argv:
            merged_payload['kind'] = 'command'
            merged_payload['argv'] = argv
        merged_payload.update(payload)
        merged_payload.setdefault('kind', 'prompt')
        updated['payload'] = merged_payload
    if 'deadline' in fields and fields['deadline'] != task.get('deadline'):
        # #3102: a new deadline is a new window — forget how the old one ended,
        # so the task can end (and report) again once it is enabled.
        for field in END_STATE_FIELDS:
            updated.pop(field, None)
    try:
        parse_schedule(updated.get('schedule') or '', updated.get('timezone', 'UTC'))
        parse_dt(updated.get('notBefore'), 'notBefore')
        parse_deadline(updated.get('deadline'), 'deadline')
        # #3102 stage 2: a booking that is new, changed or named again while it
        # is not on the issue yet is owed a reservation comment; --at overrides
        # the clock as it does for add.
        edited = parse_dt(at_raw, '--at') if at_raw else datetime.now(timezone.utc).replace(microsecond=0)
        requested = request_reservation(
            updated, task, edited, 'deadline' in fields or 'trackingIssue' in fields)
    except ValueError as e:
        return {**base, 'ok': False, 'error': f'invalid schedule bounds: {e}'}, as_json, 2
    candidate = {**data, 'tasks': [updated if t is task else t for t in tasks]}
    errors = validate_store(candidate)
    if errors:
        return {**base, 'ok': False, 'error': errors[0], 'errors': errors}, as_json, 1
    task.clear()
    task.update(updated)
    write_doc(data)
    return {**base, 'ok': True, 'task': {k: v for k, v in task.items() if k != 'prompt'},
            **_crud_reservation(task, edited, requested),
            'mutations': {'taskStoreWrite': True}}, as_json, 0


def crud_command(data):
    try:
        task_id, fields, payload, argv, disabled, crud_json = parse_crud_args(extra_args)
    except ValueError as e:
        return {'ok': False, 'mode': cmd, 'error': str(e)}, json_out, 2
    as_json = json_out or crud_json
    base = {'mode': cmd, 'store': str(store), 'taskId': task_id}
    tasks = data.setdefault('tasks', [])
    if cmd == 'add':
        return _crud_add(data, base, as_json, task_id, fields, payload, argv, disabled)
    if cmd == 'edit':
        return _crud_edit(data, base, as_json, task_id, fields, payload, argv, disabled)
    if fields or payload or argv or disabled:
        return {**base, 'ok': False, 'error': f'{cmd} accepts no flags'}, as_json, 2
    task = task_by_id(data, task_id)
    if not task:
        return {**base, 'ok': False, 'error': 'task id not found'}, as_json, 1
    if cmd == 'remove':
        data['tasks'] = [t for t in tasks if t is not task]
        write_doc(data)
        return {**base, 'ok': True, 'mutations': {'taskStoreWrite': True}}, as_json, 0
    desired = cmd == 'enable'
    changed = bool(task.get('enabled')) != desired
    task['enabled'] = desired
    if changed:
        write_doc(data)
    return {**base, 'ok': True, 'enabled': desired, 'changed': changed,
            'mutations': {'taskStoreWrite': changed}}, as_json, 0


def emit_crud(result, as_json):
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if result.get('ok'):
        print(f"agent-cron {result['mode']} OK: {result.get('taskId')}")
        if (result.get('reservation') or {}).get('requested'):
            print('reservation comment requested: the next scheduler --execute tick posts it on '
                  f"{(result.get('task') or {}).get('trackingIssue')}")
    else:
        print(f"agent-cron {result['mode']} failed: {result.get('error')}", file=sys.stderr)


def _dispatch(data):
    if cmd in ('add', 'edit', 'remove', 'enable', 'disable'):
        # Re-read inside the lock: the copy loaded at startup may already be
        # stale, and writing a mutation derived from it would drop whatever
        # landed in between. These commands do no long-running work, so holding
        # the lock across read+write costs nothing.
        with store_lock():
            fresh, errors = load_doc()
            if errors:
                for error in errors:
                    print(f'agent-cron: {error}', file=sys.stderr)
                return 1
            result, as_json, rc = crud_command(fresh)
        emit_crud(result, as_json)
        return rc
    if cmd == 'lock':
        result, as_json, rc = lock_command(data)
        emit_lock(result, as_json)
        return rc
    if cmd == 'scheduler':
        result, as_json, rc = scheduler_plan(data)
        emit_scheduler(result, as_json)
        return rc
    if cmd == 'run':
        result, as_json, rc = run_dry_plan(data)
        emit_run(result, as_json)
        return rc
    if cmd == 'status':
        result = agent_cron_status(data)
        emit_status(result, json_out)
        return 0 if result.get('ok') else 1
    if cmd == 'validate':
        if json_out:
            print(json.dumps({'ok': True, 'store': str(store), 'tasks': len(data.get('tasks', []))}, ensure_ascii=False, indent=2))
        else:
            print(f'agent-cron store OK: {store} ({len(data.get("tasks", []))} task(s))')
        return 0
    if cmd == 'due':
        plan = due_plan(data)
        emit_due(plan, json_out)
        return 0 if plan['ok'] else 1
    emit_list(data, json_out)
    return 0


def main(argv=None):
    global at_raw, cmd, extra_args, json_out, script_root, store
    config = _bootstrap_cli(argv)
    store = Path(config['store']).expanduser()
    json_out = bool(config['json'])
    cmd = config['command']
    at_raw = config['at']
    script_root = Path(config['script_root'])
    extra_args = config['extra_args']

    data, errors = load_doc()
    if errors:
        for error in errors:
            print(f'agent-cron: {error}', file=sys.stderr)
        return 1
    return _dispatch(data)


if __name__ == '__main__':
    raise SystemExit(main())
