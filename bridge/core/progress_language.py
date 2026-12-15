"""Expected-language check for Claude progress-update notes (#3109).

On Claude Fable 5.x / Mythos 5.x / Opus 5.5 the narration between tool calls
arrives as a progress-update ``thinking`` block (#2161). That text is a summary
written by a different model from the one the request targets, so the node's
output style ("owner-facing text in Korean", #3035) does not reach it, and an
occasional block arrives in English. The API offers no way to pick its language
or to get the original note back, so the bridge withholds such a block instead
of showing it; the ``⏳ Working`` line keeps running and only the count is
recorded.

The check is deliberately narrow and deterministic:

* Code, URLs, paths and identifier-like tokens are removed first, so a block
  that is mostly ``bridge/core/x.py`` or ``feat/3109-…`` is not judged at all.
* Fewer than :data:`MIN_FOREIGN_LETTERS` letters left -> not judged (kept).
* Korean is expected: the block is foreign only when Hangul carries less than
  :data:`MIN_EXPECTED_SHARE` of the remaining letters, with Hangul and other
  East Asian characters weighted :data:`DENSE_SCRIPT_WEIGHT` against Latin
  letters. A Korean sentence full of English terms keeps a large share and
  passes; an English paragraph with one Korean name does not.
"""

from __future__ import annotations

import re
from typing import Final

#: Values of ``CCC_CLAUDE_PROGRESS_LANGUAGE``. ``off`` keeps today's behaviour.
SUPPORTED_LANGUAGES: Final = frozenset({"ko"})
OFF: Final = "off"

MIN_FOREIGN_LETTERS: Final = 20
MIN_EXPECTED_SHARE: Final = 0.15
#: A Hangul syllable or CJK character carries roughly a short word's worth of
#: letters; weighting keeps the share comparable with Latin text.
DENSE_SCRIPT_WEIGHT: Final = 3

_FENCED = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE)
# Tokens that are paths, identifiers, versions, refs or flags rather than prose:
# anything with a slash, or an underscore, dot, colon, hash, at-sign or equals
# *between* word characters (so a sentence-final period is not one), a leading
# flag/ref sigil, a digit, an inner hyphen, or camelCase.
_IDENTIFIER = re.compile(
    r"(?<![\w])(?:"
    r"\S*[/\\]\S*"
    r"|[\w-]*\w(?:[_.:#@=][\w/-]+)+"
    r"|[#@-]{1,2}[\w-]+"
    r"|\w*\d\w*"
    r"|\w+(?:-\w+)+"
    r"|[a-z]+[A-Z]\w*"
    r")(?![\w])"
)


def _is_hangul(char: str) -> bool:
    code = ord(char)
    return (
        0xAC00 <= code <= 0xD7A3  # syllables
        or 0x1100 <= code <= 0x11FF  # jamo
        or 0x3130 <= code <= 0x318F  # compatibility jamo
        or 0xA960 <= code <= 0xA97F
        or 0xD7B0 <= code <= 0xD7FF
    )


def _prose(text: str) -> str:
    for pattern in (_FENCED, _INLINE_CODE, _URL, _IDENTIFIER):
        text = pattern.sub(" ", text)
    return text


def normalized_language(value: object) -> str:
    """``CCC_CLAUDE_PROGRESS_LANGUAGE`` as a supported code, else ``off``."""

    code = str(value or "").strip().lower()
    return code if code in SUPPORTED_LANGUAGES else OFF


def is_other_language(text: str, expected: object) -> bool:
    """True when ``text`` is clearly not written in ``expected``.

    Returns False when the check is off, the text is too short to judge after
    code/identifiers are removed, or the expected script carries enough of it.
    Never raises on odd input.
    """

    language = normalized_language(expected)
    if language == OFF or not isinstance(text, str):
        return False
    expected_weight = 0
    other_weight = 0
    other_letters = 0
    for char in _prose(text):
        if not char.isalpha():
            continue
        if _is_hangul(char):
            expected_weight += DENSE_SCRIPT_WEIGHT
        elif ord(char) >= 0x2E80:  # CJK, kana and other dense East Asian scripts
            other_weight += DENSE_SCRIPT_WEIGHT
            other_letters += DENSE_SCRIPT_WEIGHT
        else:
            other_weight += 1
            other_letters += 1
    if other_letters < MIN_FOREIGN_LETTERS:
        return False
    total = expected_weight + other_weight
    return total > 0 and expected_weight / total < MIN_EXPECTED_SHARE
