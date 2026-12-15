"""#3109: deterministic expected-language check for progress-update notes."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from telegram_bot.core.progress_language import (
    MIN_FOREIGN_LETTERS,
    is_other_language,
    normalized_language,
)


@pytest.mark.parametrize(
    "text",
    [
        "I'm checking the config file and then I'll run the tests to confirm the fix works.",
        "Let me look at the span ledger allowlist before adding the new key.",
        "Now checking the merge queue state and the required checks on this head commit.",
        # One Korean name does not make an English paragraph Korean.
        "Checking 서울 office state before restarting the bridge service on this host machine.",
        # Other dense scripts are foreign too.
        "現在、設定ファイルを確認してからテストを実行します。",
    ],
)
def test_other_language_is_detected(text: str) -> None:
    assert is_other_language(text, "ko") is True


@pytest.mark.parametrize(
    "text",
    [
        "설정 파일을 확인한 뒤 테스트를 돌려 고친 것이 맞는지 보겠습니다.",
        "span ledger의 ALLOWED_TYPES에 새 key를 추가하고 pytest로 확인합니다.",
        "PR #3109 head를 다시 읽고 CI wait를 등록합니다.",
        "이 함수는 retry backoff jitter timeout을 모두 처리하는 wrapper입니다.",
        # Code, paths and identifiers are removed before judging.
        "bridge/core/progress_language.py",
        "`git diff --stat` 후 ruff check",
        "feat/3109-progress-language-filter",
        "```\nfor item in items: print(item.name, item.value)\n```",
        "https://example.com/some/long/path/that/looks/like/english/words",
        "x=1 a.b.c foo:bar user@host v1.2.3 --flag #3109 camelCase re-run",
        # Too short to judge after stripping.
        "Running ruff and mypy.",
        "Reading test_claude_progress_thinking.py now",
        "",
        "   ",
    ],
)
def test_expected_language_short_or_code_is_kept(text: str) -> None:
    assert is_other_language(text, "ko") is False


def test_threshold_boundary() -> None:
    assert is_other_language("a" * (MIN_FOREIGN_LETTERS - 1), "ko") is False
    assert is_other_language(" ".join(["word"] * MIN_FOREIGN_LETTERS), "ko") is True


@pytest.mark.parametrize("value", ["off", "OFF", "", None, "en", "fr", 0])
def test_off_or_unknown_setting_never_judges(value: object) -> None:
    english = "I'm checking the config file and then I'll run the tests to confirm the fix works."
    assert normalized_language(value) == "off"
    assert is_other_language(english, value) is False


def test_setting_is_case_insensitive() -> None:
    assert normalized_language(" KO ") == "ko"
    assert is_other_language("Let me look at the span ledger allowlist now.", "KO") is True


def test_non_string_text_is_kept() -> None:
    assert is_other_language(None, "ko") is False  # type: ignore[arg-type]
    assert is_other_language(123, "ko") is False  # type: ignore[arg-type]


def test_adversarial_input_is_judged_in_linear_time() -> None:
    # CodeQL py/redos on the first draft: '0#' followed by many '-_' made a
    # nested-quantifier regex backtrack exponentially. The token pass has no
    # backtracking, so even very long hostile notes return immediately.
    import time

    hostile = [
        "0#" + "-_" * 50_000,
        "a." * 100_000,
        "```" * 50_000,
        "`" + "x" * 200_000,
        ("word " * 40_000) + "0#" + "-_" * 10_000,
    ]
    started = time.monotonic()
    for text in hostile:
        is_other_language(text, "ko")
    assert time.monotonic() - started < 2.0
