"""Owner-question format help for providers that do not get the node output style (#3244).

Hande turns an agent message into a tap card only when a ``[답변 필요]`` header line
sits directly above a ``1.`` ``2.`` … list (``core/hande/question_ledger.py`` and the
Hande clients apply the same rule). Claude receives that rule as its output style;
Danso receives it only inside a long operator-rules file and often asks in prose or
drops the header. This module holds:

- ``question_rule``: a short rule placed first in Danso's per-turn system context.
- ``ensure_choice_header``: a narrow bridge-side repair for a final answer that ends
  with a numbered ``(권장)`` list but no header line.
"""
from __future__ import annotations

import os
import re
from typing import Mapping

# Kept short on purpose: it is paid for out of Danso's shared 64 KiB context budget.
DANSO_QUESTION_RULE = """# Owner questions — mandatory format (Hande tap cards)
When the owner must choose or approve something, end the message with this block:

**[답변 필요]** 하나만 선택
1. (권장) <one action with its exact target>
2. <another action>

- Use `**[답변 필요]** 여러 개 선택 가능` when the items are independent.
- The header line goes directly above item 1, with no blank line between them.
- Put `(권장)` at the start of each recommended item. One block per message, at the end.
- A question that has no options: one line `**[직접 답변]** <question>`.
- Never ask in prose instead ("할까요?"); a question without this block gets no card."""

_FENCE = re.compile(r"^ {0,3}(```|~~~)")
_ITEM = re.compile(r"^ {0,3}([0-9]{1,2})[.)][ \t]+(\S.*)$")
_EMPHASIS = re.compile(r"^[*_~`]+")
_HEADERS = ("[답변 필요]", "[answer needed]")
_MIN_ITEMS = 2
_MAX_ITEMS = 9


def _flag(environ: Mapping[str, str], name: str, default: str) -> str:
    return (environ.get(name) or default).strip().lower()


def question_rule(environ: Mapping[str, str] = os.environ) -> str:
    """The Danso question rule, or "" when ``CCC_DANSO_QUESTION_RULE`` turns it off."""
    if _flag(environ, "CCC_DANSO_QUESTION_RULE", "1") in {"0", "false", "off", "no"}:
        return ""
    return DANSO_QUESTION_RULE


def choice_header_fallback_enabled(environ: Mapping[str, str] = os.environ) -> bool:
    """``CCC_HANDE_CHOICE_HEADER_FALLBACK``: ``on``, ``off`` or ``auto`` (default: Danso only)."""
    value = _flag(environ, "CCC_HANDE_CHOICE_HEADER_FALLBACK", "auto")
    if value in {"1", "true", "on", "yes"}:
        return True
    if value in {"0", "false", "off", "no"}:
        return False
    return _flag(environ, "CCC_AGENT_PROVIDER", "") == "danso"


def _recommended(label: str) -> bool:
    return _EMPHASIS.sub("", label.strip()).startswith("(권장)")


def ensure_choice_header(text: str) -> str:
    """Add the missing ``[답변 필요]`` header above a trailing ``(권장)`` list.

    Changes ``text`` only when all of these hold, otherwise returns it unchanged:
    no ``[답변 필요]`` header anywhere; the message ends (blank lines aside) with
    consecutive items numbered 1..N, 2 <= N <= 9, outside a code fence; at least one
    item starts with ``(권장)``. Two or more recommended items mean independent
    choices (``여러 개 선택 가능``), otherwise ``하나만 선택``.
    """
    if not isinstance(text, str) or not text:
        return text
    if any(header in text.lower() for header in _HEADERS):
        return text
    lines = text.replace("\r\n", "\n").split("\n")
    end = len(lines)
    while end > 0 and not lines[end - 1].strip():
        end -= 1
    start = end
    while start > 0 and _ITEM.match(lines[start - 1]):
        start -= 1
    items: list[re.Match[str]] = []
    for line in lines[start:end]:
        match = _ITEM.match(line)
        if match is None:  # unreachable: the scan above stopped at the first non-item
            return text
        items.append(match)
    if not _MIN_ITEMS <= len(items) <= _MAX_ITEMS:
        return text
    if [int(m.group(1)) for m in items] != list(range(1, len(items) + 1)):
        return text
    fenced = False
    for line in lines[:start]:
        if _FENCE.match(line):
            fenced = not fenced
    if fenced:
        return text
    picks = len([m for m in items if _recommended(m.group(2))])
    if picks == 0:
        return text
    header = "**[답변 필요]** " + ("여러 개 선택 가능" if picks >= 2 else "하나만 선택")
    return "\n".join([*lines[:start], header, *lines[start:]])
