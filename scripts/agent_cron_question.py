"""Owner questions in an agent-cron report: find the card and shape its record text.

A successful run's owner notice is ``info`` and waits for the 09:00 digest in
the fleet alert room, where the next question closes an unanswered card. A
report that asks the owner something therefore travels as its own record to the
node's owner room, where a question stays open until it is answered.

The question grammar is the bridge's (``bridge/core/hande/question_ledger.py``,
standard library only), loaded from this checkout like the redactor.
"""

import importlib.util
from pathlib import Path

QUESTION_EVENT = 'AgentCronQuestion'
# One chat message. A longer report keeps its beginning and the whole card.
QUESTION_TEXT_LIMIT = 3500
CUT_MARK = '\n\n[보고가 길어 가운데를 줄였습니다]\n\n'
_MARKS = ('[답변 필요]', '[answer needed]', '[직접 답변]', '[direct answer]')


def load_scanner(root):
    """``scan_question`` of this checkout, or ``None`` (the notice then goes out as before)."""
    source = Path(root) / 'bridge' / 'core' / 'hande' / 'question_ledger.py'
    try:
        spec = importlib.util.spec_from_file_location('_ccc_agent_cron_question_ledger', source)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.scan_question
    except Exception:
        return None


def question_text(report, task_id, scan, limit=QUESTION_TEXT_LIMIT):
    """The text to post for the question in ``report``, or ``None`` when it asks nothing.

    ``report`` must already be redacted. The card is never cut: when no text
    within ``limit`` still holds the same question, the result is ``None`` and
    the caller falls back to the ordinary notice.
    """
    report = (report or '').strip()
    question = scan(report) if scan is not None and report else None
    if question is None:
        return None
    footer = f'\n\n예약 작업: `{task_id}`'
    room = limit - len(footer)
    if len(report) <= room:
        return report + footer
    lines = report.split('\n')
    for i in range(len(lines) - 1, -1, -1):
        if not any(mark in lines[i].lower() for mark in _MARKS):
            continue
        tail = '\n'.join(lines[i:])
        if (scan(tail) or {}).get('fp') != question['fp']:
            continue
        head = max(0, room - len(tail) - len(CUT_MARK))
        text = (report[:head].rstrip() + CUT_MARK if head else '') + tail
        text = text[:room].rstrip()
        # An open code fence in the kept beginning would swallow the card.
        if (scan(text) or {}).get('fp') != question['fp']:
            text = tail[:room].rstrip()
        return text + footer if (scan(text) or {}).get('fp') == question['fp'] else None
    return None
