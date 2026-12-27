"""Bounded Danso subprocess adapter.

Imported from jinwon-int/danso dac88d49 integrations/ccc_node.py.
Telegram composition and configuration live in danso_runtime.py.
"""
import asyncio
from dataclasses import dataclass
import json
import hashlib
import logging
import math
import os
from pathlib import Path
import re
import signal
import stat
from typing import (
    Any, AsyncIterator, Awaitable, Callable, Coroutine, Literal, Mapping, Sequence, TypeVar, cast, get_args,
)
import uuid

from telegram_bot.core.agent_runtime import (
    AgentEvent, ApprovalHandler, CompletionEvent, ErrorEvent, MessageCompletedEvent, ModelInfo,
    ResultEvent, SessionRequest, TaskProgressEvent, TextDeltaEvent, deny_approval,
)
from telegram_bot.core.danso_capacity import (
    SESSION_CAPACITY_CODE, SESSION_NOTICE_KEY, capacity_message, journal_notice,
)
from telegram_bot.core.danso_progress import read_progress
from telegram_bot.core.danso_skill_usage import DansoSkillReads
from telegram_bot.core.skill_usage import SkillUsageSink

logger = logging.getLogger(__name__)
_T = TypeVar('_T')

# #2157: failures that interrupt a long task are logged with the last body-free
# DANSO_TASK checkpoint so an operator can tell "died after 193 requests at stage 0"
# from "died before the first request" without opening the journal.
DIAGNOSED_FAILURES = ('danso_timeout', 'danso_compaction', 'danso_provider',
                      'danso_provider_timeout', 'danso_adapter_error')


def _failure_context(code: str, progress: TaskProgressEvent | None) -> str:
    if progress is None:
        return f'code={code} last_task_progress=none'
    return (f'code={code} last_task_progress=state:{progress.state} stage:{progress.stage} '
            f'requests:{progress.requests} tokens:{progress.reported_tokens} '
            f'elapsed_s:{progress.elapsed_seconds}')

CAP = 1024 * 1024
# A checkpoint may be emitted at stage start and after each request, with a
# terminal record as well.  Keep a finite margin above the native 1024-request
# cumulative limit without buffering arbitrary stderr.
TASK_PROGRESS_CAP = 4096
TASK_PROGRESS_LINE_CAP = 64 * 1024
TASK_RESUME_CONTROL = "__CCC_DANSO_TASK_RESUME_V1__"
PROVIDERS = {
    'glm': ('ZAI_API_KEY', 'DANSO_GLM_BASE_URL', 'DANSO_GLM_ENDPOINT', 'DANSO_GLM_THINKING'),
    'openai': ('OPENAI_API_KEY', 'DANSO_OPENAI_BASE_URL'),
    'openai-codex': ('DANSO_CHATGPT_AUTH_FILE', 'DANSO_CHATGPT_BASE_URL'),
    'anthropic': ('ANTHROPIC_API_KEY', 'DANSO_ANTHROPIC_BASE_URL'),
}
# Provider-neutral native runtime switches the bridge may forward (#1913).
# danso #109: DANSO_PROVIDER_STREAM=1 opts the adapters into SSE.
RUNTIME_ENV = ('DANSO_PROVIDER_STREAM',)
EFFORTS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')
# One native model request is silent on the bridge's event stream until it
# answers: danso emits nothing while a non-streaming provider call is in
# flight. The bridge never passes --provider-retries and RUNTIME_ENV does not
# forward DANSO_PROVIDER_RETRIES, so danso's default of 3 wire retries applies
# (danso #67 B): at most 4 attempts, each bounded by --provider-timeout-seconds,
# separated by a ~1s/4s/16s jittered backoff (<= ~24s in total).
PROVIDER_WIRE_ATTEMPTS = 4
PROVIDER_RETRY_BACKOFF_SECONDS = 30
TERMINAL_STALL_MARGIN_SECONDS = 60


def terminal_stall_floor_seconds(provider_timeout_seconds: float) -> float:
    """Shortest missing-terminal grace that cannot cut a live model request.

    The generic terminal-stall guard releases a turn after N seconds of stream
    silence following answer text. Under danso that silence is normally one
    model request still thinking, which the subprocess already bounds with its
    own provider timeout and retries. A guard shorter than that budget kills a
    healthy request (seen in production: 300s guard == 300s provider timeout,
    so a long GLM reasoning call was terminated before danso could answer or
    retry), and the auto-resumed task repeats the same cut (#1913).
    """
    timeout = max(0.0, float(provider_timeout_seconds))
    return (timeout * PROVIDER_WIRE_ATTEMPTS
            + PROVIDER_RETRY_BACKOFF_SECONDS + TERMINAL_STALL_MARGIN_SECONDS)


def _piped(stream: asyncio.StreamReader | None) -> asyncio.StreamReader:
    """A stream opened with ``asyncio.subprocess.PIPE`` is never None."""
    return cast(asyncio.StreamReader, stream)


async def _read(stream: asyncio.StreamReader) -> bytes:
    data = bytearray()
    while chunk := await stream.read(65536):
        if len(data) + len(chunk) > CAP:
            raise ValueError('output limit')
        data.extend(chunk)
    return bytes(data)


async def _read_limited(stream: asyncio.StreamReader, limit: int) -> bytes:
    data = bytearray()
    while chunk := await stream.read(min(8192, limit + 1)):
        if len(data) + len(chunk) > limit:
            raise ValueError('output limit')
        data.extend(chunk)
    return bytes(data)


async def _stop(process: asyncio.subprocess.Process) -> None:
    # Signal the owned process group even if the group leader has already exited.
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            break
        if sig == signal.SIGTERM:
            await asyncio.sleep(0.2)
    await process.wait()


async def _wait_owned(task: asyncio.Task[_T]) -> tuple[_T, bool]:
    """Drain owned work despite repeated caller cancellation, then report it."""
    cancelled = False
    while True:
        try:
            return await asyncio.shield(task), cancelled
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True


def _usage(stderr: str, *, allow_zero: bool = False) -> dict[str, int]:
    groups = [[line.split('=', 1)[1] for line in stderr.splitlines()
               if line.startswith(prefix + '=')] for prefix in ('DANSO_USAGE', 'PIRI_USAGE')]
    if any(len(group) != 1 for group in groups):
        raise ValueError('usage missing')
    a, b = (json.loads(group[0]) for group in groups)
    if not isinstance(a, dict) or a != b:
        raise ValueError('usage mismatch')
    keys = ('requests', 'inputTokens', 'outputTokens', 'cacheReadTokens', 'cacheWriteTokens', 'totalTokens')
    if any(type(a.get(k)) is not int or not 0 <= a[k] <= 2**64 - 1 for k in keys):
        raise ValueError('invalid usage')
    if (a['requests'] < 1 and not allow_zero) or a['totalTokens'] != sum(a[k] for k in keys[1:-1]):
        raise ValueError('invalid usage totals')
    if a['requests'] == 0 and a['totalTokens'] != 0:
        raise ValueError('invalid zero-request usage')
    # Do not relay arbitrary fields, model strings, or the zero cost placeholder.
    return {k: a[k] for k in keys}


FAILURE_CATEGORIES = {
    'configuration', 'session', 'sandbox', 'provider', 'provider_timeout',
    'compaction', 'request_budget', 'output', 'runtime', 'run_timeout', 'interrupted',
}
TRANSPORT_PHASES = {'connect', 'before_response_headers', 'response_body'}
# danso (#67 B) reports the bounded wire-retry attempt count: 1 on the first
# try, more when bounded retries ran.
TRANSPORT_KEYS = {'version', 'phase', 'elapsed_ms', 'request_bytes', 'attempts'}
# Z.AI 429 quota codes rendered for users (#2090). Groups follow the danso
# `HttpDiagnostic::quota_exhausted` contract and its docs/providers.md operator
# table; transient 429s (1302, 1305, no code) keep the previous rendering. The
# wire records stay body-free, so only this code-derived reset class is shown
# and a reset *time* is never claimed.
ZAI_QUOTA_HINTS = {
    1308: 'usage window limit reached; wait for the window reset',
    1310: 'weekly/monthly limit reached; wait for the cycle reset or move the lane',
    1316: '5-hour window limit reached; wait for the window reset',
    1317: '7-day window limit reached; usually move the lane instead of waiting',
    1318: '5-hour window limit reached; wait for the window reset',
    1319: '7-day window limit reached; usually move the lane instead of waiting',
    1320: '5-hour window limit reached; wait for the window reset',
    1321: '7-day window limit reached; usually move the lane instead of waiting',
    1113: 'account action required: recharge or buy a resource package; waiting will not clear it',
    1309: 'account action required: renew the expired subscription; waiting will not clear it',
    1311: 'account action required: use a model the plan covers or upgrade the plan; waiting will not clear it',
    1313: 'account action required: submit the fair-usage restore request; waiting will not clear it',
    1314: 'account action required: contact the enterprise administrator about the expired package; waiting will not clear it',
    1315: 'account action required: use a key that matches the product type; waiting will not clear it',
}
# danso #252: the optional DANSO_HTTP_LIMITS record carries the allowlisted
# numeric x-ratelimit-* headers of a GLM-lane HTTP failure and the 429 scope
# danso derived from them, so a Venice-style 429 (prose-only body, no code)
# can be told apart: our key's limit vs. provider overload. Only these fixed
# phrases are rendered; `unknown` carries no hint.
HTTP_LIMITS_KEYS = {
    'version', 'provider', 'http_status', 'rate_limit_scope', 'remaining_requests',
    'remaining_tokens', 'reset_requests', 'remaining_error_budget',
}
HTTP_LIMITS_PROVIDERS = frozenset({'zai', 'glm-compatible'})
HTTP_LIMITS_COUNTERS = ('remaining_requests', 'remaining_tokens', 'remaining_error_budget')
RATE_LIMIT_SCOPE_HINTS = {
    'key': 'our key or account limit is used up; lower the request rate or wait for the window',
    'provider': 'the provider refused while our key still had room; provider overload and not our limit',
    'unknown': None,
}
PROVIDER_REASONS = {
    'http_status', 'invalid_json', 'response_too_large', 'stream_ended',
    'invalid_stream', 'unsupported_stream_event', 'response_failed',
    'response_incomplete', 'response_error', 'max_tokens',
}
PROVIDER_KEYS = {'version', 'reason', 'http_status'}
# #3194: Z.AI 429 codes that are a short-term rate limit, not an exhausted
# quota (see ZAI_QUOTA_HINTS for the codes that waiting minutes will not clear).
TRANSIENT_ZAI_429_CODES = frozenset({1302, 1305})
_RATE_LIMIT_PREFIX = 'Worker failed: category=provider, exit_code=3'
_RATE_LIMIT_STATUS = re.compile(r', reason=http_status, http_status=429[,.]')
_RATE_LIMIT_ZAI_CODE = re.compile(r', zai_code=(\d+)[,.]')
_RATE_LIMIT_DELAY = re.compile(r', retry_after_seconds=(\d+)[,.]')


def provider_rate_limit_retry_after(message: str | None) -> int | None:
    """Seconds the provider asked to wait when a failure is a short-term 429.

    Reads the message :func:`_failure` itself builds (never provider text):
    ``category=provider, exit_code=3`` with ``reason=http_status,
    http_status=429``. A Z.AI quota or account code (anything but
    TRANSIENT_ZAI_429_CODES) is not a rate limit — waiting minutes does not
    clear it. Returns ``None`` for every other failure, the provider's
    ``retry_after_seconds`` when it sent one, else ``0``. Danso already
    retried the request itself (danso #67 B) before this failure surfaced.
    """
    if not isinstance(message, str) or not message.startswith(_RATE_LIMIT_PREFIX):
        return None
    if _RATE_LIMIT_STATUS.search(message) is None:
        return None
    code = _RATE_LIMIT_ZAI_CODE.search(message)
    if code is not None and int(code.group(1)) not in TRANSIENT_ZAI_429_CODES:
        return None
    delay = _RATE_LIMIT_DELAY.search(message)
    return 0 if delay is None else int(delay.group(1))


# Mirrors TaskProgressEvent.state in the agent-runtime contract.
_TaskProgressState = Literal['checkpoint', 'paused', 'completed', 'blocked']
TASK_PROGRESS_STATES = set(get_args(_TaskProgressState))
TASK_PROGRESS_KEYS = {
    'version', 'state', 'stage', 'requests', 'reported_tokens', 'elapsed_seconds',
}
TASK_STATUS_STATES = {
    'ready', 'pending_provider', 'pending_tools', 'final_pending',
    'paused', 'completed', 'failed', 'not_long_task', 'blocked',
}
TASK_STATUS_KEYS = {
    'version', 'kind', 'state', 'session_id', 'stage', 'elapsed_ms',
    'limits', 'usage', 'pending', 'resume_allowed',
}
TASK_STATUS_LIMIT_KEYS = {
    'wall_seconds', 'stage_requests', 'max_requests', 'max_tokens', 'repeat_limit',
}
TASK_STATUS_USAGE_KEYS = {'requests', 'reported_tokens'}


@dataclass(frozen=True)
class _TaskStatus:
    session_id: str
    state: str
    stage: int
    wall_seconds: int
    stage_requests: int
    max_requests: int
    max_tokens: int
    repeat_limit: int
    elapsed_ms: int
    requests: int
    reported_tokens: int
    resume_allowed: bool
    unknown_usage_requests: int = 0
    interruption_reason: str | None = None


def _task_status(data: Any) -> _TaskStatus:  # noqa: C901 -- strict nested protocol validation
    """Parse the provider-free native status projection without relaying data."""
    if (type(data) is not dict or set(data) not in (TASK_STATUS_KEYS, TASK_STATUS_KEYS | {'recovery'})
            or type(data.get('version')) is not int or data['version'] != 1
            or data.get('kind') != 'long_task_status'
            or type(data.get('session_id')) is not str
            or not isinstance(data.get('state'), str)
            or data['state'] not in TASK_STATUS_STATES
            or type(data.get('stage')) is not int
            or not 0 <= data['stage'] <= 2**64 - 1
            or type(data.get('elapsed_ms')) is not int
            or not 0 <= data['elapsed_ms'] <= 2**64 - 1
            or type(data.get('resume_allowed')) is not bool):
        raise ValueError('invalid task status')
    try:
        if str(uuid.UUID(data['session_id'])) != data['session_id']:
            raise ValueError('invalid task status session id')
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError('invalid task status session id') from exc
    limits = data['limits']
    usage = data['usage']
    if (type(limits) is not dict or set(limits) != TASK_STATUS_LIMIT_KEYS
            or type(usage) is not dict or set(usage) != (TASK_STATUS_USAGE_KEYS | ({'unknown_usage_requests'} if 'recovery' in data else set()))):
        raise ValueError('invalid task status')
    values: dict[str, int] = {}
    for key, maximum in (
        ('wall_seconds', 21600), ('stage_requests', 1024),
        ('max_requests', 2048), ('max_tokens', 25_000_000), ('repeat_limit', 8),
    ):
        value = limits[key]
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError('invalid task status limits')
        values[key] = value
    usage_values: dict[str, int] = {}
    for key, maximum in (('requests', values['max_requests']),
                         ('reported_tokens', 2**64 - 1)):
        value = usage[key]
        if type(value) is not int or not 0 <= value <= maximum:
            raise ValueError('invalid task status usage')
        usage_values[key] = value
    unknown = 0
    reason = None
    if 'recovery' in data:
        recovery = data['recovery']
        unknown = usage['unknown_usage_requests']
        if (type(recovery) is not dict
                or set(recovery) != {'interruption_reason', 'interrupted_requests',
                                     'max_interrupted_requests', 'automatic_resume_allowed'}
                or type(unknown) is not int or not 0 <= unknown <= 3
                or unknown > usage_values['requests']
                or type(recovery['interrupted_requests']) is not int
                or recovery['interrupted_requests'] != unknown
                or type(recovery['max_interrupted_requests']) is not int
                or recovery['max_interrupted_requests'] != 3
                or recovery['automatic_resume_allowed'] is not False):
            raise ValueError('invalid task recovery assessment')
        reason = recovery['interruption_reason']
        if (reason is not None and (type(reason) is not str or reason not in
                {'user_stop', 'signal_termination', 'run_deadline', 'unknown'})):
            raise ValueError('invalid task interruption reason')
        if (unknown == 0) != (reason is None) or (unknown == 3 and data['resume_allowed']):
            raise ValueError('inconsistent task recovery assessment')
    pending = data['pending']
    state = data['state']
    if state == 'pending_provider':
        if (type(pending) is not dict or set(pending) != {'kind', 'sequence'}
                or pending['kind'] != 'provider' or type(pending['sequence']) is not int
                or pending['sequence'] != usage_values['requests'] + 1
                or pending['sequence'] > values['max_requests']):
            raise ValueError('inconsistent provider pending status')
    elif state in {'pending_tools', 'blocked'}:
        if pending != {'kind': 'tool' if state == 'blocked' else 'tools'}:
            raise ValueError('inconsistent tool pending status')
    elif pending is not None:
        raise ValueError('unexpected pending task status')
    if data['resume_allowed'] and (
            data['state'] not in {'ready', 'paused'} or pending is not None
            or data['elapsed_ms'] >= values['wall_seconds'] * 1000
            or usage_values['requests'] >= values['max_requests']
            or usage_values['reported_tokens'] >= values['max_tokens']):
        raise ValueError('inconsistent task resume assessment')
    return _TaskStatus(
        session_id=data['session_id'],
        state=data['state'], stage=data['stage'], elapsed_ms=data['elapsed_ms'],
        resume_allowed=data['resume_allowed'], unknown_usage_requests=unknown,
        interruption_reason=reason, **values, **usage_values,
    )


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate diagnostic key')
        result[key] = value
    return result


def _provider_detail(text: str, category: str, code: int) -> str:
    """Accept only one native, bounded diagnostic; never relay provider text."""
    if category != 'provider' or code != 3:
        return ''
    lines = [line[len('DANSO_PROVIDER='):] for line in text.splitlines()
             if line.startswith('DANSO_PROVIDER=')]
    if len(lines) != 1:
        return ''
    try:
        value = json.loads(lines[0], object_pairs_hook=_unique_object)
        if (type(value) is not dict or set(value) not in (PROVIDER_KEYS, PROVIDER_KEYS | {'output_tokens_max'})
                or type(value['version']) is not int or value['version'] != 1
                or type(value['reason']) is not str or value['reason'] not in PROVIDER_REASONS):
            return ''
        status = value['http_status']
        cap = value.get('output_tokens_max')
        if value['reason'] == 'max_tokens':
            if (status is not None or type(cap) is not int
                    or not 1 <= cap <= 2**32 - 1):
                return ''
            return f", reason=max_tokens, output_tokens_max={cap}"
        if cap is not None:
            return ''
        if value['reason'] == 'http_status':
            # reqwest StatusCode accepts all three-digit codes, including extensions.
            if type(status) is not int or not 100 <= status <= 999 or 200 <= status <= 299:
                return ''
            return f", reason=http_status, http_status={status}"
        if status is not None:
            return ''
        return f", reason={value['reason']}"
    except (ValueError, TypeError, RecursionError):
        return ''


def _http_detail(text: str, category: str, code: int, provider_detail: str) -> str:
    """Optional Z.AI metadata; cross-check the independently valid HTTP record.
Quota-exhaustion codes gain a fixed user hint from ZAI_QUOTA_HINTS.
"""
    if category != 'provider' or code != 3 or not provider_detail.startswith(', reason=http_status, http_status='):
        return ''
    lines = [line[len('DANSO_HTTP='):] for line in text.splitlines() if line.startswith('DANSO_HTTP=')]
    if len(lines) != 1:
        return ''
    try:
        value = json.loads(lines[0], object_pairs_hook=_unique_object)
        keys = {'version', 'provider', 'http_status', 'provider_code', 'retry_after_seconds'}
        if (type(value) is not dict or set(value) != keys
                or type(value['version']) is not int or value['version'] != 1
                or value['provider'] != 'zai'
                or type(value['http_status']) is not int
                or provider_detail != f", reason=http_status, http_status={value['http_status']}"):
            return ''
        provider_code = value['provider_code']
        delay = value['retry_after_seconds']
        allowed = {1113, 1302, 1305, 1308, 1309, 1310, 1311, 1313, 1314, 1315, 1316, 1317, 1318, 1319, 1320, 1321}
        if provider_code is not None and (type(provider_code) is not int or provider_code not in allowed):
            return ''
        if delay is not None and (type(delay) is not int or not 0 <= delay <= 86400):
            return ''
        result = '' if provider_code is None else f', zai_code={provider_code}'
        if delay is not None:
            result += f', retry_after_seconds={delay}'
        if provider_code is not None:
            hint = ZAI_QUOTA_HINTS.get(provider_code)
            if hint is not None:
                result += f', zai_hint={hint}'
        return result
    except (ValueError, TypeError, RecursionError):
        return ''


def _http_limits_detail(text: str, category: str, code: int, provider_detail: str) -> str:
    """Optional danso #252 rate-limit evidence; cross-check the primary HTTP record.

    Counters are bounded integers and the scope is a closed enum present only
    for a 429. Anything else ignores the whole record; ``reset_requests`` is
    validated but not rendered (an uninterpreted provider timestamp).
    """
    if category != 'provider' or code != 3 or not provider_detail.startswith(', reason=http_status, http_status='):
        return ''
    lines = [line[len('DANSO_HTTP_LIMITS='):] for line in text.splitlines()
             if line.startswith('DANSO_HTTP_LIMITS=')]
    if len(lines) != 1:
        return ''
    try:
        value = json.loads(lines[0], object_pairs_hook=_unique_object)
        if (type(value) is not dict or set(value) != HTTP_LIMITS_KEYS
                or type(value['version']) is not int or value['version'] != 1
                or value['provider'] not in HTTP_LIMITS_PROVIDERS
                or type(value['http_status']) is not int
                or provider_detail != f", reason=http_status, http_status={value['http_status']}"):
            return ''
        scope = value['rate_limit_scope']
        if (scope is None) != (value['http_status'] != 429) or (
                scope is not None and scope not in RATE_LIMIT_SCOPE_HINTS):
            return ''
        bounds = [(value[name], 10**12) for name in HTTP_LIMITS_COUNTERS]
        bounds.append((value['reset_requests'], 10**14))
        if any(n is not None and (type(n) is not int or not 0 <= n <= cap) for n, cap in bounds):
            return ''
        result = f", glm_host={value['provider']}"
        if scope is not None:
            result += f', rate_limit_scope={scope}'
        result += ''.join(f', {name}={value[name]}' for name in HTTP_LIMITS_COUNTERS
                          if value[name] is not None)
        hint = RATE_LIMIT_SCOPE_HINTS.get(scope)
        if hint is not None:
            result += f', rate_limit_hint={hint}'
        return result
    except (ValueError, TypeError, RecursionError):
        return ''


def _transport(text: str, category: str, code: int) -> tuple[str, int, int, int] | None:
    """Return trusted native transport facts, or ignore the optional record."""
    if category not in {'provider', 'provider_timeout'}:
        return None
    # A native HTTP transport failure has already marked the request attempted,
    # so both provider categories must carry the normal attempted exit code.
    if code != 3:
        return None
    lines = [line[len('DANSO_TRANSPORT='):] for line in text.splitlines()
             if line.startswith('DANSO_TRANSPORT=')]
    if len(lines) != 1:
        return None
    try:
        diagnostic = json.loads(lines[0], object_pairs_hook=_unique_object)
        if (type(diagnostic) is not dict or set(diagnostic) != TRANSPORT_KEYS
                or type(diagnostic['version']) is not int or diagnostic['version'] != 1
                or not isinstance(diagnostic['phase'], str)
                or diagnostic['phase'] not in TRANSPORT_PHASES
                or type(diagnostic['elapsed_ms']) is not int
                or not 0 <= diagnostic['elapsed_ms'] <= 2**64 - 1
                or type(diagnostic['request_bytes']) is not int
                or not 0 <= diagnostic['request_bytes'] <= 512 * 1024
                or type(diagnostic['attempts']) is not int
                or not 1 <= diagnostic['attempts'] <= 2**64 - 1):
            raise ValueError('invalid transport diagnostic')
        return (diagnostic['phase'], diagnostic['elapsed_ms'], diagnostic['request_bytes'],
                diagnostic['attempts'])
    except (ValueError, TypeError, RecursionError):
        return None


def _task_progress(line: str) -> TaskProgressEvent | None:
    """Parse one strict, body-free native long-task progress record."""
    if not line.startswith('DANSO_TASK='):
        return None
    try:
        diagnostic = json.loads(line[len('DANSO_TASK='):], object_pairs_hook=_unique_object)
        if (type(diagnostic) is not dict or set(diagnostic) != TASK_PROGRESS_KEYS
                or type(diagnostic['version']) is not int or diagnostic['version'] != 1
                or not isinstance(diagnostic['state'], str)
                or diagnostic['state'] not in TASK_PROGRESS_STATES):
            raise ValueError('invalid task progress')
        values: dict[str, int] = {}
        for key in ('stage', 'requests', 'reported_tokens', 'elapsed_seconds'):
            value = diagnostic[key]
            if type(value) is not int or not 0 <= value <= 2**64 - 1:
                raise ValueError('invalid task progress')
            values[key] = value
        # state was checked against TASK_PROGRESS_STATES above.
        return TaskProgressEvent(
            state=cast(_TaskProgressState, diagnostic['state']),
            stage=values['stage'], requests=values['requests'],
            reported_tokens=values['reported_tokens'], elapsed_seconds=values['elapsed_seconds'],
        )
    except (ValueError, TypeError, RecursionError):
        return None


async def _read_stderr(
    stream: asyncio.StreamReader,
    progress_queue: asyncio.Queue[TaskProgressEvent | None],
    *,
    parse_progress: bool,
) -> bytes:
    """Retain only bounded diagnostics while yielding native progress records."""
    retained = bytearray()
    pending = bytearray()
    progress_count = 0

    async def consume(line: bytes | bytearray) -> None:
        nonlocal progress_count
        if parse_progress and line.startswith(b'DANSO_TASK='):
            if len(line) > TASK_PROGRESS_LINE_CAP:
                # Reserved protocol lines are never allowed to bypass the
                # adapter's bounded stderr contract by being discarded as
                # malformed progress.  Fail closed so the owned process is
                # reaped immediately.
                raise ValueError('stderr line limit')
            if len(retained) + len(line) + 1 > CAP:
                # Malformed reserved records are still untrusted stderr bytes;
                # counting them prevents an arbitrary stream of records from
                # bypassing the retained-output bound.
                raise ValueError('output limit')
            retained.extend(line)
            retained.extend(b'\n')
            if progress_count < TASK_PROGRESS_CAP:
                event = _task_progress(line.decode('utf-8', errors='replace'))
                if event is not None:
                    progress_count += 1
                    await progress_queue.put(event)
            return
        if len(retained) + len(line) + 1 > CAP:
            raise ValueError('output limit')
        retained.extend(line)
        retained.extend(b'\n')

    try:
        while chunk := await stream.read(65536):
            pending.extend(chunk)
            if len(pending) > TASK_PROGRESS_LINE_CAP and b'\n' not in pending:
                raise ValueError('stderr line limit')
            while b'\n' in pending:
                line, _, pending = pending.partition(b'\n')
                if line.endswith(b'\r'):
                    line = line[:-1]
                await consume(line)
                if len(pending) > TASK_PROGRESS_LINE_CAP and b'\n' not in pending:
                    raise ValueError('stderr line limit')
        if pending:
            await consume(bytes(pending))
        return bytes(retained)
    finally:
        await progress_queue.put(None)


def _failure(stderr: bytes, code: int) -> ErrorEvent:
    # Native enums only: error text, URLs and provider response bodies are never
    # used to guess a category or included in the event.
    text = stderr.decode('utf-8', errors='replace')
    lines = [line[len('DANSO_ERROR='):] for line in text.splitlines()
             if line.startswith('DANSO_ERROR=')]
    category = 'run_timeout' if code == 124 else 'failed'
    if len(lines) == 1:
        try:
            diagnostic = json.loads(lines[0], object_pairs_hook=_unique_object)
            if (type(diagnostic) is not dict or set(diagnostic) != {'version', 'category', 'exit_code'}
                    or type(diagnostic['version']) is not int or diagnostic['version'] != 1
                    or type(diagnostic['exit_code']) is not int or diagnostic['exit_code'] != code
                    or not isinstance(diagnostic['category'], str)
                    or diagnostic['category'] not in FAILURE_CATEGORIES):
                raise ValueError('invalid diagnostic')
            candidate = diagnostic['category']
            expected = (124,) if candidate == 'run_timeout' else (
                (129, 130, 143) if candidate == 'interrupted' else (2, 3))
            if code not in expected:
                raise ValueError('inconsistent diagnostic')
            category = candidate
        except (ValueError, TypeError, RecursionError):
            pass
    full = capacity_message(text, category, code, _unique_object)
    if full is not None:
        return ErrorEvent(code=SESSION_CAPACITY_CODE, message=full)
    counts = ''
    try:
        usage = _usage(text, allow_zero=True)
        counts = f", reported_requests={usage['requests']}, reported_tokens={usage['totalTokens']}"
    except (ValueError, TypeError, RecursionError):
        pass
    transport = _transport(text, category, code)
    transport_detail = '' if transport is None else (
        f', phase={transport[0]}, elapsed_ms={transport[1]}, request_bytes={transport[2]}, '
        f'attempts={transport[3]}')
    provider_detail = _provider_detail(text, category, code)
    http_detail = _http_detail(text, category, code, provider_detail)
    http_detail += _http_limits_detail(text, category, code, provider_detail)
    from telegram_bot.core.danso_recovery import recovery_detail
    recovery = recovery_detail(text, category, code, _unique_object)
    label = 'timeout' if category == 'run_timeout' else category
    return ErrorEvent(code='danso_' + label, message=(
        f'Worker failed: category={category}, exit_code={code}{counts}{transport_detail}{provider_detail}{http_detail}. '
        'Reported usage may omit failed requests; not a total attempt count. No automatic replay.' + recovery))


class DansoRuntime:
    """One configured model; explicit credentials and private journal directory."""
    def __init__(self, *, binary: str | Path, state_directory: str | Path,  # noqa: C901 -- bounded worker configuration validation
                 provider: str, model: str, environment: Mapping[str, str],
                 timeout_seconds: int = 300, provider_timeout_seconds: int = 180, max_turns: int = 16,
                 max_output_tokens: int = 16384,
                 compact_at_bytes: int | None = None, sandbox: str = "host",
                 system_context_loader: Callable[[str], Awaitable[Path | None]] | None = None,
                 outer_timeout_seconds: float | None = None,
                 tool_home: str | Path | None = None, mcp_config: Path | None = None,
                 long_task: bool = False, task_stage_requests: int = 16, task_max_requests: int = 1024,
                 task_max_tokens: int = 10_000_000, task_repeat_limit: int = 3,
                 task_pause_after_stage: int | None = None, native_memory_args: Sequence[str] | None = None,
                 progress_jsonl: bool = False, task_followup: bool = False,
                 skill_usage_sink: SkillUsageSink | None = None) -> None:
        if provider not in PROVIDERS or not model or not isinstance(model, str):
            raise ValueError('invalid provider/model')
        if type(long_task) is not bool:
            raise ValueError('invalid long-task setting')
        if (outer_timeout_seconds is not None
                and (type(outer_timeout_seconds) not in (int, float)
                     or not math.isfinite(outer_timeout_seconds)
                     or outer_timeout_seconds <= 0)):
            raise ValueError('invalid outer timeout')
        timeout_maximum = 21600 if long_task else 3600
        for value, maximum in ((timeout_seconds, timeout_maximum), (provider_timeout_seconds, 300), (max_turns, 128),
                               (max_output_tokens, 131072),
                               (task_stage_requests, 1024), (task_max_requests, 2048),
                               (task_max_tokens, 25_000_000), (task_repeat_limit, 8)):
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError('invalid worker limit')
        if task_stage_requests > task_max_requests:
            raise ValueError('invalid task request budgets')
        if task_pause_after_stage is not None and (
                type(task_pause_after_stage) is not int or not 1 <= task_pause_after_stage <= 2048):
            raise ValueError('invalid task pause point')
        if task_pause_after_stage is not None and task_pause_after_stage > task_max_requests:
            raise ValueError('invalid task pause point')
        if compact_at_bytes is not None and (type(compact_at_bytes) is not int
                or not 8192 <= compact_at_bytes <= 393216):
            raise ValueError('invalid compaction threshold')
        if sandbox not in {"host", "bubblewrap"}:
            raise ValueError("invalid execution backend")
        if tool_home is not None:
            if sandbox != "host":
                raise ValueError("tool HOME requires the host execution backend")
            raw_tool_home = str(tool_home)
            if not isinstance(tool_home, (str, Path)) or not Path(raw_tool_home).is_absolute():
                raise ValueError("tool HOME must be an absolute path")
            if "\x00" in raw_tool_home or os.pathsep in raw_tool_home:
                raise ValueError("tool HOME contains an invalid PATH component")
        self.system_context_loader = system_context_loader
        # Flag-gated native memory (danso #52 §9): extra CLI flags injected
        # verbatim; when present the materializer context loader is skipped.
        self.native_memory_args = list(native_memory_args or [])
        self.sandbox = sandbox
        self.tool_home = None if tool_home is None else str(tool_home)
        self.mcp_config = mcp_config
        self.compact_at_bytes = compact_at_bytes
        self.binary = str(Path(binary).resolve(strict=True))
        root = Path(state_directory).absolute()
        if root.resolve() != root:
            raise ValueError('state path must not contain symlinks')
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = root.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
            raise ValueError('state directory must be private and owner-controlled')
        self.root, self.provider, self.model = root, provider, model
        names = ('PATH', 'HOME', *RUNTIME_ENV, *PROVIDERS[provider])
        self.environment = {k: environment[k] for k in names if k in environment}
        if not self.environment.get('HOME') or not self.environment.get(PROVIDERS[provider][0]):
            raise ValueError('explicit HOME and provider credential required')
        self.timeout, self.provider_timeout, self.max_turns = timeout_seconds, provider_timeout_seconds, max_turns
        self.max_output_tokens = max_output_tokens
        self.outer_timeout = outer_timeout_seconds
        if type(task_followup) is not bool:
            raise ValueError('invalid task followup setting')
        self.task_followup = task_followup
        self.long_task = long_task
        self.task_stage_requests = task_stage_requests
        self.task_max_requests = task_max_requests
        self.task_max_tokens = task_max_tokens
        self.task_repeat_limit = task_repeat_limit
        self.task_pause_after_stage = task_pause_after_stage
        if type(progress_jsonl) is not bool:
            raise ValueError('invalid progress setting')
        self.progress_jsonl = progress_jsonl
        self.skill_usage_sink = skill_usage_sink

    async def list_models(self) -> list[ModelInfo]:
        return [ModelInfo(id=self.model, display_name=self.model, is_default=True,
                          supported_reasoning_efforts=() if self.provider == 'anthropic' else EFFORTS)]

    async def start_or_resume(self, request: SessionRequest) -> 'DansoSession':
        if (request.memory_environment is not None or request.sandbox_policy is not None
                or request.approvals_reviewer is not None or request.approval_policy not in (None, 'never')):
            raise ValueError('unsupported worker policy or memory route')
        if request.model not in (None, self.model) or (request.effort is not None and
                (self.provider == 'anthropic' or request.effort not in EFFORTS)):
            raise ValueError('unsupported worker model/effort')
        cwd = Path(request.working_directory).resolve(strict=True)
        if not cwd.is_dir() or self.root.is_relative_to(cwd):
            raise ValueError('journal directory must be outside workspace')
        ident = request.session_id or str(uuid.uuid4())
        if str(uuid.UUID(ident)) != ident:
            raise ValueError('invalid session id')
        journal = self.root / (ident + '.jsonl')
        if request.session_id:
            st = journal.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
                raise ValueError('invalid stored session')
        return DansoSession(self, ident, cwd, request.effort, fresh=not request.session_id)


class DansoSession:
    def __init__(self, runtime: DansoRuntime, ident: str, cwd: Path, effort: str | None,
                 *, fresh: bool = False) -> None:
        self.runtime, self.session_id, self.cwd, self.effort = runtime, ident, cwd, effort
        # Created by this bridge rather than resumed, and no journal seen yet (#3238).
        self._fresh = fresh
        self._lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        self._active = False
        self._stop_task: asyncio.Task[None] | None = None
        self._interrupted = False
        self._bootstrap_task: asyncio.Task[Any] | None = None
        self._resume_task_authorized = False
        self._followup_task_authorized = False
        self._dispatch_guard: Callable[[], bool] | None = None
        self._task_progress_ready = False
        self._task_progress_seen = False
        self._last_task_progress: TaskProgressEvent | None = None
        self._task_pause_requested = False

    def set_dispatch_guard(self, guard: Callable[[], bool] | None) -> None:
        self._dispatch_guard = guard

    def _journal_path(self) -> Path:
        return self.runtime.root / (self.session_id + '.jsonl')

    def never_journaled(self) -> bool:
        """True only for an idle session this bridge created whose journal never appeared.

        Danso creates the journal when it opens the session, before any
        provider request or tool call. A run that ended earlier (for example a
        context-budget configuration refusal) therefore left no work behind and
        nothing to resume (#3238). A turn in flight, a resumed session, or one
        whose journal was ever seen is never reported.
        """
        return (self._fresh and not self._active and self._process is None
                and not self._lock.locked() and not os.path.lexists(self._journal_path()))

    def authorize_task_resume(self) -> None:
        """Arm exactly one bridge-authorized no-prompt resume dispatch."""
        self._resume_task_authorized = True

    def authorize_task_followup(self) -> None:
        """Arm one interactive user message, never a background wake or retry."""
        self._followup_task_authorized = True

    def clear_task_followup_authorization(self) -> None:
        self._followup_task_authorized = False

    def clear_task_resume_authorization(self) -> None:
        self._resume_task_authorized = False

    def request_task_pause(self) -> bool:
        """Ask only the native parent to pause at its next settled boundary."""
        if (
            not self.runtime.long_task
            or not self._active
            or not self._task_progress_ready
            or self._task_pause_requested
            or self._process is None
            or self._process.returncode is not None
        ):
            return False
        try:
            os.kill(self._process.pid, signal.SIGUSR1)
        except ProcessLookupError:
            return False
        self._task_pause_requested = True
        return True

    async def interrupt(self) -> None:
        if self._active:
            self._interrupted = True
            if self._bootstrap_task is not None:
                self._bootstrap_task.cancel()
                await asyncio.gather(self._bootstrap_task, return_exceptions=True)
            if self._process is not None:
                await self._terminate()

    async def _terminate(self) -> None:
        if self._stop_task is None:
            # Callers reach this only while self._process is set.
            self._stop_task = asyncio.create_task(
                _stop(cast(asyncio.subprocess.Process, self._process)))
        await asyncio.shield(self._stop_task)

    async def _status_journal_binding(self) -> tuple[str, int, int, bytes]:
        from telegram_bot.memory.danso_snapshot import _read_locked
        from telegram_bot.memory.distill_types import SnapshotUnavailableError
        try:
            payload, metadata = await asyncio.to_thread(
                _read_locked, self.runtime.root, self.session_id)
            header = json.loads(payload.split(b'\n', 1)[0], object_pairs_hook=_unique_object)
            if (not payload.endswith(b'\n') or type(header) is not dict
                    or header.get('type') != 'session' or type(header.get('version')) is not int
                    or header['version'] != 3 or header.get('cwd') != str(self.cwd)
                    or type(header.get('id')) is not str
                    or str(uuid.UUID(header['id'])) != header['id']):
                raise ValueError('invalid task journal binding')
            return header['id'], metadata.st_dev, metadata.st_ino, hashlib.sha256(payload).digest()
        except (SnapshotUnavailableError, OSError, ValueError, UnicodeError, RecursionError) as exc:
            raise ValueError('task journal binding unavailable') from exc

    async def _read_task_status(self) -> _TaskStatus:
        """Read the saved native task state without credentials or mutation."""
        r = self.runtime
        binding = await self._status_journal_binding()
        journal = r.root / (self.session_id + '.jsonl')
        command = [r.binary, '--task-status', '--session', str(journal)]
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            *command, cwd=self.cwd,
            env={'PATH': os.defpath, 'HOME': r.environment['HOME']},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        ))
        process, cancelled = await _wait_owned(spawn)
        if cancelled:
            stop_task = asyncio.create_task(_stop(process))
            await _wait_owned(stop_task)
            raise asyncio.CancelledError
        stdout_task = asyncio.create_task(_read_limited(_piped(process.stdout), 64 * 1024))
        stderr_task = asyncio.create_task(_read_limited(_piped(process.stderr), 64 * 1024))
        try:
            async with asyncio.timeout(2):
                stdout, stderr = await asyncio.gather(stdout_task, stderr_task)
                code = await process.wait()
            stop_task = asyncio.create_task(_stop(process))
            _, stop_cancelled = await _wait_owned(stop_task)
            if stop_cancelled:
                raise asyncio.CancelledError
        except BaseException:
            stop_task = asyncio.create_task(_stop(process))
            _, stop_cancelled = await _wait_owned(stop_task)
            for task in (stdout_task, stderr_task):
                task.cancel()
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
            if stop_cancelled:
                raise asyncio.CancelledError
            raise
        if code != 0 or stderr.strip() or len(stdout) > 64 * 1024:
            raise ValueError('task status unavailable')
        try:
            data = json.loads(stdout.decode('utf-8'), object_pairs_hook=_unique_object)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
            raise ValueError('invalid task status') from exc
        status = _task_status(data)
        if status.session_id != binding[0]:
            raise ValueError('task status session mismatch')
        if await self._status_journal_binding() != binding:
            raise ValueError('task journal changed during status inspection')
        return status

    async def send_turn(  # noqa: C901 -- subprocess lifecycle and terminal event mapping
        self, message: str, *, approval_handler: ApprovalHandler = deny_approval,
    ) -> AsyncIterator[AgentEvent]:
        async with self._lock:
            followup_authorized, self._followup_task_authorized = self._followup_task_authorized, False
            dispatch_guard, self._dispatch_guard = self._dispatch_guard, None
            if dispatch_guard is not None and not dispatch_guard():
                self._resume_task_authorized = False
                yield ErrorEvent(code='danso_recovery_stale', message='Recovery selection expired; use /task_recover.')
                return
            if not isinstance(message, str) or not message.strip() or len(message.encode()) > 65536:
                yield ErrorEvent(code='danso_input', message='Invalid worker input.')
                return
            r = self.runtime
            resume_task = message == TASK_RESUME_CONTROL and self._resume_task_authorized
            self._resume_task_authorized = False
            if message == TASK_RESUME_CONTROL and not resume_task:
                yield ErrorEvent(code='danso_input', message='Invalid worker input.')
                return
            if resume_task and not r.long_task:
                yield ErrorEvent(code='danso_task_resume_disabled', message='Long-task resume is disabled.')
                return
            self._active, self._interrupted = True, False
            self._task_progress_ready = False
            self._task_progress_seen = False
            self._task_pause_requested = False
            self._last_task_progress = None
            readers: list[asyncio.Task[Any]] = []
            events: list[AgentEvent] = []
            self._stop_task = None
            effective_timeout: float = r.timeout
            effective_wall = r.timeout
            effective_max_requests = r.task_max_requests
            effective_max_tokens = r.task_max_tokens
            resume_stage = None
            followup_task = False
            if resume_task or (r.long_task and os.path.lexists(r.root / (self.session_id + '.jsonl'))):
                status_task = asyncio.create_task(self._read_task_status())
                self._bootstrap_task = status_task
                try:
                    status = await status_task
                except asyncio.CancelledError:
                    if not self._interrupted:
                        self._active = False
                        self._bootstrap_task = None
                        raise
                    events.append(ErrorEvent(
                        code='danso_cancelled',
                        message='Worker interrupted before dispatch.',
                    ))
                    status = None
                except (OSError, asyncio.TimeoutError, ValueError):
                    if self._interrupted:
                        events.append(ErrorEvent(
                            code='danso_cancelled',
                            message='Worker interrupted before dispatch.',
                        ))
                    else:
                        events.append(ErrorEvent(
                            code='danso_task_resume_unavailable',
                            message=(
                                'Saved Danso task cannot be resumed safely; its checkpoint '
                                'or remaining deadline is unavailable.'
                            ),
                        ))
                    status = None
                finally:
                    self._bootstrap_task = None
                if status is None:
                    self._active = False
                    self._task_progress_ready = False
                    self._task_progress_seen = False
                    self._task_pause_requested = False
                    for event in events:
                        yield event
                    return
                if (not resume_task and followup_authorized and r.task_followup
                        and status.state in {'ready', 'paused'} and status.resume_allowed):
                    # The new user message is preserved; no keyword guessing or
                    # no-prompt replay. Native revalidates under its writer lock.
                    followup_task = True
                    resume_task = True
                if not resume_task and status.state not in {'completed', 'failed', 'not_long_task'}:
                    self._active = False
                    yield ErrorEvent(
                        code='danso_task_recovery_required',
                        message=('저장된 작업이 있어 사용자 확인이 필요합니다. 자동으로 재개되지 않습니다. '
                                 '먼저 /task_recover 를 보내 상태와 선택지를 확인해 주세요. '
                                 '새 작업을 시작하려면 /new 를 보내 주세요.'),
                    )
                    return
                if resume_task:
                    try:
                        if status.state not in {'ready', 'paused'} or not status.resume_allowed:
                            raise ValueError('task is not resumable')
                        remaining = status.wall_seconds - (status.elapsed_ms / 1000)
                        if remaining <= 0:
                            raise ValueError('task has no remaining wall time')
                        if (r.outer_timeout is not None
                                and r.outer_timeout < remaining + 10):
                            raise ValueError('outer deadline is too short for saved task')
                    except (OSError, asyncio.TimeoutError, ValueError):
                        self._active = False
                        events.append(ErrorEvent(
                            code='danso_task_resume_unavailable',
                            message=(
                                'Saved Danso task cannot be resumed safely; its checkpoint '
                                'or remaining deadline is unavailable.'
                            ),
                        ))
                        for event in events:
                            yield event
                        return
                    effective_timeout = remaining
                    effective_wall = status.wall_seconds
                    effective_max_requests = status.max_requests
                    effective_max_tokens = status.max_tokens
                    resume_stage = status.stage
            command = [r.binary, '--sandbox', r.sandbox, '--cwd', str(self.cwd), '--session', str(r.root / (self.session_id + '.jsonl')),
                       '--provider', r.provider, '--model', r.model, '--max-turns', str(r.max_turns),
                       '--max-output-tokens', str(r.max_output_tokens),
                       '--provider-timeout-seconds', str(r.provider_timeout),
                       '--progress-jsonl' if r.progress_jsonl else '-p']
            if r.tool_home is not None:
                command += ['--tool-home', r.tool_home]
            if r.mcp_config is not None:
                command += ['--mcp-config', str(r.mcp_config)]
            if not resume_task:
                command += ['--timeout-seconds', str(r.timeout)]
            if r.long_task:
                command += [
                    '--long-task',
                    '--task-progress',
                ]
                if not resume_task:
                    command += [
                        '--task-stage-requests', str(r.task_stage_requests),
                        '--task-max-requests', str(r.task_max_requests),
                        '--task-max-tokens', str(r.task_max_tokens),
                        '--task-repeat-limit', str(r.task_repeat_limit),
                    ]
                if not resume_task and r.task_pause_after_stage is not None:
                    command += ['--task-pause-after-stage', str(r.task_pause_after_stage)]
            if self.effort is not None:
                command += ['--reasoning-effort', self.effort]
            if r.compact_at_bytes is not None:
                command += ['--compact-at-bytes', str(r.compact_at_bytes)]
            try:
                if r.native_memory_args:
                    command += list(r.native_memory_args)
                if r.system_context_loader is not None:
                    # The loader sees the owner's words, never the resume control token.
                    owner_message = '' if message == TASK_RESUME_CONTROL else message
                    self._bootstrap_task = asyncio.create_task(cast(
                        Coroutine[Any, Any, Path | None], r.system_context_loader(owner_message)))
                    context_file = await self._bootstrap_task
                    self._bootstrap_task = None
                    if context_file is not None:
                        command += ['--system-context-file', str(context_file)]
                if self._interrupted:
                    events.append(ErrorEvent(code='danso_cancelled', message='Worker interrupted before dispatch.'))
                else:
                    if resume_task:
                        command += ['--resume-task']
                        if followup_task:
                            command += ['--task-followup', '--', message]
                    else:
                        command += ['--', message]
                    async for event in self._execute(
                        command, readers, events, resume_task=resume_task, dispatch_guard=dispatch_guard,
                        resume_stage=resume_stage,
                        timeout_seconds=effective_timeout,
                        wall_seconds=effective_wall,
                        max_requests=effective_max_requests,
                        max_tokens=effective_max_tokens,
                    ):
                        # Only nonterminal events are yielded by _execute;
                        # final/error events stay buffered until cleanup.
                        yield event
            except asyncio.CancelledError:
                if not self._interrupted or cast(asyncio.Task[Any], asyncio.current_task()).cancelling():
                    raise
                events.append(ErrorEvent(code='danso_cancelled', message='Worker interrupted before dispatch.'))
            except asyncio.TimeoutError:
                events.append(ErrorEvent(code='danso_timeout', message='Worker deadline exceeded; journal retained.'))
            except (OSError, ValueError):
                events.append(ErrorEvent(code='danso_adapter_error', message='Worker output or startup failed validation.'))
            finally:
                for event in events:
                    if isinstance(event, ErrorEvent) and event.code in DIAGNOSED_FAILURES:
                        logger.warning('Danso long task failed: %s', _failure_context(event.code, self._last_task_progress))
                _, cancelled = await _wait_owned(asyncio.create_task(self._cleanup(readers)))
                if cancelled:
                    raise asyncio.CancelledError

            for event in events:
                yield event

    async def _execute(  # noqa: C901 -- bounded concurrent stdout/stderr/progress lifecycle
        self, command: list[str], readers: list[asyncio.Task[Any]], events: list[AgentEvent], *,
        resume_task: bool = False, resume_stage: int | None = None,
        timeout_seconds: float | None = None, wall_seconds: int | None = None,
        max_requests: int | None = None, max_tokens: int | None = None,
        dispatch_guard: Callable[[], bool] | None = None,
    ) -> AsyncIterator[AgentEvent]:
        if dispatch_guard is not None and not dispatch_guard():
            events.append(ErrorEvent(code='danso_recovery_stale', message='Recovery selection expired; use /task_recover.'))
            return
        r = self.runtime
        timeout_seconds = r.timeout if timeout_seconds is None else timeout_seconds
        wall_seconds = r.timeout if wall_seconds is None else wall_seconds
        max_requests = r.task_max_requests if max_requests is None else max_requests
        max_tokens = r.task_max_tokens if max_tokens is None else max_tokens
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            *command, cwd=self.cwd, env=r.environment, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True))
        process, cancelled = await _wait_owned(spawn)
        self._process = process
        if cancelled:
            raise asyncio.CancelledError
        if self._interrupted:
            await self.interrupt()
        progress_queue: asyncio.Queue[TaskProgressEvent | None] = asyncio.Queue()
        tool_queue: asyncio.Queue[AgentEvent] = asyncio.Queue(maxsize=128)
        use_jsonl = r.progress_jsonl
        skill_reads = DansoSkillReads(r.skill_usage_sink, str(self.cwd)) if r.skill_usage_sink is not None else None
        stdout_task = asyncio.create_task(
            read_progress(_piped(process.stdout), tool_queue, skill_reads) if use_jsonl
            else _read(_piped(process.stdout)))
        if r.long_task:
            stderr_task = asyncio.create_task(
                _read_stderr(_piped(process.stderr), progress_queue, parse_progress=True))
        else:
            # Preserve the established normal-mode stderr contract exactly;
            # long-task progress records are only a long-mode protocol.
            stderr_task = asyncio.create_task(_read(_piped(process.stderr)))
        readers.extend([stdout_task, stderr_task])
        progress_task = (asyncio.create_task(progress_queue.get()) if r.long_task else None)
        tool_task = asyncio.create_task(tool_queue.get()) if use_jsonl else None
        stdout: Any = None  # bytes, or the ProgressDecoder when use_jsonl
        stderr: bytes | None = None
        stdout_done = stderr_done = False
        last_progress: TaskProgressEvent | None = None
        prefer_task_progress = True
        try:
            async with asyncio.timeout(timeout_seconds + 5):
                while True:
                    # A caller can pause an async-generator consumer after a
                    # progress event.  Drain every task that finished during
                    # that pause before constructing the next wait set; a
                    # completed future must never be silently dropped.
                    if not stdout_done and stdout_task.done():
                        stdout = stdout_task.result()
                        stdout_done = True
                    if not stderr_done and stderr_task.done():
                        stderr = stderr_task.result()
                        stderr_done = True
                    if (tool_task is not None and tool_task.done()
                            and (not prefer_task_progress or progress_task is None or not progress_task.done())):
                        prefer_task_progress = True
                        item = tool_task.result()
                        tool_task = (asyncio.create_task(tool_queue.get())
                                     if not stdout_done or not tool_queue.empty() else None)
                        yield item
                        continue
                    if (stdout_done and tool_task is not None and not tool_task.done()
                            and tool_queue.empty()):
                        tool_task.cancel()
                        await asyncio.gather(tool_task, return_exceptions=True)
                        tool_task = None
                    if progress_task is not None and progress_task.done():
                        progress = progress_task.result()
                        if progress is None:
                            progress_task = None
                        else:
                            last_progress = progress
                            self._last_task_progress = progress
                            prefer_task_progress = False
                            if progress.state == 'checkpoint' and not self._task_progress_seen:
                                self._task_progress_seen = True
                                # New tasks must prove native readiness with
                                # the stage-zero record.  A resumed task's
                                # first record legitimately carries its
                                # persisted nonzero stage/cumulative usage.
                                if ((resume_task and (
                                        resume_stage is None or progress.stage >= resume_stage))
                                        or (
                                        progress.stage == 0 and progress.requests == 0
                                        and progress.reported_tokens == 0
                                        and progress.elapsed_seconds == 0)):
                                    self._task_progress_ready = True
                            progress_task = asyncio.create_task(progress_queue.get())
                            yield progress
                        continue
                    wait_for = {task for task in (stdout_task, stderr_task, progress_task, tool_task)
                                if task is not None and not task.done()}
                    if not wait_for:
                        break
                    # Waiting only on unfinished tasks avoids the old
                    # completed-reader busy loop.  Results are propagated on
                    # the next loop iteration, before any further wait.
                    await asyncio.wait(wait_for, return_when=asyncio.FIRST_COMPLETED)
                if not stdout_done:
                    stdout = stdout_task.result()
                if not stderr_done:
                    stderr = stderr_task.result()
                code = await process.wait()
        finally:
            if tool_task is not None:
                tool_task.cancel()
                await asyncio.gather(tool_task, return_exceptions=True)
            if progress_task is not None and not progress_task.done():
                progress_task.cancel()
            if progress_task is not None:
                await asyncio.gather(progress_task, return_exceptions=True)
        # Both readers have finished once the timeout block exits normally.
        stderr_bytes = cast(bytes, stderr)
        if self._interrupted:
            events.append(ErrorEvent(code='danso_cancelled', message='Worker interrupted; journal retained. No automatic replay.'))
        elif code != 0:
            failure = _failure(stderr_bytes, code)
            if (code in (2, 3) and failure.code == 'danso_request_budget'
                    and last_progress is not None and last_progress.state == 'paused'):
                has_remaining_budget = (
                    last_progress.requests < max_requests
                    and last_progress.reported_tokens < max_tokens
                    and last_progress.elapsed_seconds < wall_seconds
                )
                failure = ErrorEvent(
                    code='danso_task_paused',
                    message=(
                        ('작업을 저장하고 멈췄습니다. 자동으로 재개되지 않습니다. '
                         + ('계속하려면 “계속해”를, 방향을 바꾸려면 새 지시를 보내 주세요. '
                            if r.task_followup else '')
                         + '저장된 작업을 계속하려면 /task_resume 을 보내 주세요.')
                        if has_remaining_budget
                        else ('작업 기록은 저장했지만 남은 실행 한도가 없어 재개할 수 없습니다. '
                              '/task_recover 로 상태를 확인하거나 /new 로 새 작업을 시작해 주세요.')
                    ),
                )
            events.append(failure)
        else:
            if any(line.startswith(prefix) for line in stderr_bytes.splitlines()
                   for prefix in (b'DANSO_ERROR=', b'DANSO_TRANSPORT=', b'DANSO_PROVIDER=', b'DANSO_HTTP=')):
                raise ValueError('failure diagnostic on successful exit')
            text = (stdout.finish() if use_jsonl else stdout).decode('utf-8').strip()
            diagnostics = stderr_bytes.decode('utf-8')
            usage = _usage(diagnostics)
            if not text:
                raise ValueError('empty result')
            events.append(TextDeltaEvent(text=text))
            events.append(MessageCompletedEvent())
            result: dict[str, Any] = {'text': text, 'usage': usage}
            notice = journal_notice(diagnostics, _unique_object)
            if notice is not None:
                result[SESSION_NOTICE_KEY] = notice
            events.append(ResultEvent(result=result))
            events.append(CompletionEvent(stop_reason='stop'))

    async def _cleanup(self, readers: list[asyncio.Task[Any]]) -> None:
        try:
            if self._process is not None:
                await self._terminate()
        finally:
            for task in readers:
                task.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
            self._process, self._active, self._bootstrap_task = None, False, None
            if self._fresh and os.path.lexists(self._journal_path()):
                # Once a journal exists the session may hold work; a later loss
                # of that file keeps the explicit /new recovery.
                self._fresh = False
            self._task_progress_ready = False
            self._task_progress_seen = False
            self._task_pause_requested = False
            if self.runtime.skill_usage_sink is not None:
                await self.runtime.skill_usage_sink.drain()
