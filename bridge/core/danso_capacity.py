"""Session-journal capacity: Danso's size-only records and what the user reads (#3365).

Danso (jinwon-int/danso#262) stops a turn before its 16 MiB session journal is
full and names the cause in ``DANSO_SESSION``; every run also ends with the
journal size in ``DANSO_JOURNAL``. Both are read strictly: anything unexpected
is ignored, and the failure keeps its plain ``danso_session`` code.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Mapping

SESSION_CAPACITY_CODE = 'danso_session_capacity'
# ResultEvent payload key carrying the notice for the turn's response.
SESSION_NOTICE_KEY = 'danso_session_notice'
# Session-record field: the session id whose notice was already delivered.
JOURNAL_NOTIFIED = 'danso_journal_notified'

SESSION_KEYS = {'version', 'reason', 'stage', 'journal_bytes', 'limit'}
JOURNAL_KEYS = {'version', 'bytes', 'limit', 'warn_at', 'warning'}
# Stages that end a turn already under way; the others refuse before it starts.
MID_TURN_STAGES = {'next_request', 'response', 'append'}
STAGES = MID_TURN_STAGES | {'open', 'turn_start'}

CAPACITY_MESSAGE = (
    '대화 기록이 가득 차서 이 대화에서는 더 진행할 수 없습니다. /new 를 보내 새 대화를 시작해 주세요. '
    '지금까지의 기록은 그대로 보존됩니다. 새 대화는 이전 대화 전체를 이어받지 않으니, 필요한 내용은 다시 적어 주세요.'
)
CAPACITY_MID_TURN = '이번 요청은 끝까지 처리하지 못했습니다. '
JOURNAL_NOTICE = (
    '📦 이 대화의 기록이 {percent}% 찼습니다. 가득 차면 이 대화에서는 더 진행할 수 없습니다. '
    '하던 일을 마무리한 뒤 /new 로 새 대화를 시작해 주세요.'
)

UniqueObject = Callable[[list[tuple[str, Any]]], dict[str, Any]]


def _record(text: str, name: str, keys: set[str], unique_object: UniqueObject) -> dict[str, Any] | None:
    prefix = name + '='
    lines = [line[len(prefix):] for line in text.splitlines() if line.startswith(prefix)]
    if len(lines) != 1 or len(lines[0]) > 1024:
        return None
    try:
        data = json.loads(lines[0], object_pairs_hook=unique_object)
    except (ValueError, TypeError, RecursionError):
        return None
    if type(data) is not dict or set(data) != keys or type(data['version']) is not int or data['version'] != 1:
        return None
    return data


def _sizes(*values: Any) -> bool:
    return all(type(value) is int and value >= 0 for value in values)


def capacity_message(text: str, category: str, code: int, unique_object: UniqueObject) -> str | None:
    """The user's message when a failure is a full journal, else ``None``.

    A held lock (``session_in_use``) stays ``danso_session``: that one clears on
    its own and keeps the delayed resume retry (#1880).
    """
    if category != 'session' or code not in (2, 3):
        return None
    data = _record(text, 'DANSO_SESSION', SESSION_KEYS, unique_object)
    if (data is None or data['reason'] != 'session_capacity' or type(data['stage']) is not str
            or data['stage'] not in STAGES or not _sizes(data['journal_bytes'], data['limit'])):
        return None
    return (CAPACITY_MID_TURN if data['stage'] in MID_TURN_STAGES else '') + CAPACITY_MESSAGE


def journal_notice(text: str, unique_object: UniqueObject) -> str | None:
    """The early notice once Danso reports its warning threshold as passed."""
    data = _record(text, 'DANSO_JOURNAL', JOURNAL_KEYS, unique_object)
    if (data is None or data['warning'] is not True
            or not _sizes(data['bytes'], data['limit'], data['warn_at']) or data['limit'] == 0):
        return None
    return JOURNAL_NOTICE.format(percent=min(data['bytes'] * 100 // data['limit'], 100))


def carried_notice(payload: Mapping[str, Any]) -> str | None:
    """The notice a ResultEvent payload carries for the turn's response."""
    notice = payload.get(SESSION_NOTICE_KEY)
    return notice if isinstance(notice, str) and notice else None
