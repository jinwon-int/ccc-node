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

* Code spans, URLs, paths and identifier-like tokens are removed first, so a
  block that is mostly ``bridge/core/x.py`` or ``feat/3109-…`` is not judged
  at all. This is a linear token pass, not a regular expression.
* Fewer than :data:`MIN_FOREIGN_LETTERS` letters left -> not judged (kept).
* Korean is expected: the block is foreign only when Hangul carries less than
  :data:`MIN_EXPECTED_SHARE` of the remaining letters, with Hangul and other
  East Asian characters weighted :data:`DENSE_SCRIPT_WEIGHT` against Latin
  letters. A Korean sentence full of English terms keeps a large share and
  passes; an English paragraph with one Korean name does not.
"""

from __future__ import annotations

from typing import Final

#: Values of ``CCC_CLAUDE_PROGRESS_LANGUAGE``. ``off`` keeps today's behaviour.
SUPPORTED_LANGUAGES: Final = frozenset({"ko"})
OFF: Final = "off"

MIN_FOREIGN_LETTERS: Final = 20
MIN_EXPECTED_SHARE: Final = 0.15
#: A Hangul syllable or CJK character carries roughly a short word's worth of
#: letters; weighting keeps the share comparable with Latin text.
DENSE_SCRIPT_WEIGHT: Final = 3

#: Characters that make a whitespace-separated token a path, identifier,
#: version, ref, flag or assignment rather than a prose word.
_IDENTIFIER_CHARS: Final = frozenset("/\\_=@#<>{}[]|$%^*~+")
#: Punctuation that may wrap a prose word ("(see", "works.", "'done',").
_WRAPPING_PUNCTUATION: Final = "\"'`()[]{}<>.,;:!?…“”‘’「」『』《》"


def _is_hangul(char: str) -> bool:
    code = ord(char)
    return (
        0xAC00 <= code <= 0xD7A3  # syllables
        or 0x1100 <= code <= 0x11FF  # jamo
        or 0x3130 <= code <= 0x318F  # compatibility jamo
        or 0xA960 <= code <= 0xA97F
        or 0xD7B0 <= code <= 0xD7FF
    )


def _without_code(text: str, fence: str) -> str:
    """Drop every ``fence``-delimited span; an unclosed fence drops the rest."""

    return " ".join(text.split(fence)[0::2])


def _is_identifier(token: str) -> bool:
    if any(char in _IDENTIFIER_CHARS or char.isdigit() for char in token):
        return True
    # A dot, colon or hyphen *inside* the word (a.b.c, foo:bar, re-run,
    # --flag); wrapping punctuation such as a sentence-final period is
    # already stripped.
    if any(char in ".:-" for char in token):
        return True
    # camelCase / PascalCase-with-inner-capital.
    return any(a.islower() and b.isupper() for a, b in zip(token, token[1:]))


def _prose(text: str) -> str:
    """``text`` without code spans, URLs, paths and identifier-like tokens.

    Linear in the input: plain string splits and per-token character checks,
    no backtracking regular expressions (CodeQL py/redos).
    """

    text = _without_code(_without_code(text, "```"), "`")
    words: list[str] = []
    for raw in text.split():
        token = raw.strip(_WRAPPING_PUNCTUATION)
        if token and not _is_identifier(token):
            words.append(token)
    return " ".join(words)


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
