"""Owner-question format help for Danso (#3244): the rule text and the header repair."""
import pytest

from telegram_bot.core.answer_format import (
    DANSO_QUESTION_RULE,
    choice_header_fallback_enabled,
    ensure_choice_header,
    question_rule,
)
from telegram_bot.core.hande.question_ledger import scan_question

ONE = "**[답변 필요]** 하나만 선택"
MANY = "**[답변 필요]** 여러 개 선택 가능"


def test_question_rule_is_on_by_default_and_can_be_turned_off():
    assert question_rule({}) == DANSO_QUESTION_RULE
    for off in ("0", "false", "off", "no", "OFF"):
        assert question_rule({"CCC_DANSO_QUESTION_RULE": off}) == ""
    assert question_rule({"CCC_DANSO_QUESTION_RULE": "1"}) == DANSO_QUESTION_RULE


def test_question_rule_shows_the_exact_card_shape():
    lines = DANSO_QUESTION_RULE.splitlines()
    header = lines.index(ONE)
    assert lines[header + 1].startswith("1. (권장) ")
    assert lines[header + 2].startswith("2. ")
    assert scan_question(DANSO_QUESTION_RULE)["kind"] == "choice"
    assert len(DANSO_QUESTION_RULE.encode("utf-8")) < 1200  # paid from Danso's shared context budget


@pytest.mark.parametrize("environ, expected", [
    ({}, False),
    ({"CCC_AGENT_PROVIDER": "danso"}, True),
    ({"CCC_AGENT_PROVIDER": "claude"}, False),
    ({"CCC_AGENT_PROVIDER": "danso", "CCC_HANDE_CHOICE_HEADER_FALLBACK": "off"}, False),
    ({"CCC_AGENT_PROVIDER": "claude", "CCC_HANDE_CHOICE_HEADER_FALLBACK": "on"}, True),
    ({"CCC_AGENT_PROVIDER": "danso", "CCC_HANDE_CHOICE_HEADER_FALLBACK": "auto"}, True),
])
def test_fallback_defaults_to_danso_only(environ, expected):
    assert choice_header_fallback_enabled(environ) is expected


def test_header_added_directly_above_a_trailing_recommended_list():
    text = "결과입니다.\n\n다음 중 골라 주세요.\n1. (권장) 그대로 두기\n2. 지금 다시 시작\n3. 보류"
    out = ensure_choice_header(text)
    assert out == "결과입니다.\n\n다음 중 골라 주세요.\n" + ONE + "\n1. (권장) 그대로 두기\n2. 지금 다시 시작\n3. 보류"
    q = scan_question(out)
    assert q["kind"] == "choice" and q["mode"] == "one" and q["count"] == 3


def test_two_recommended_items_mean_independent_choices():
    out = ensure_choice_header("항목:\n1. (권장) A 승인\n2. (권장) B 승인\n3. C 보류\n")
    assert MANY in out
    q = scan_question(out)
    assert q["mode"] == "many" and q["count"] == 3


def test_emphasised_recommendation_and_trailing_blank_lines():
    out = ensure_choice_header("고르세요\n\n1. **(권장)** 진행\n2) 중지\n\n\n")
    assert out.split("\n")[2] == ONE
    assert scan_question(out)["count"] == 2


@pytest.mark.parametrize("text", [
    "",                                                         # empty
    "1. (권장) 하나뿐",                                           # one item is not a choice
    "\n".join(f"{n}. (권장) 항목" for n in range(1, 11)),          # more than nine
    "1. (권장) 가\n3. 나",                                        # numbering gap
    "2. (권장) 가\n3. 나",                                        # does not start at 1
    "1. 가\n2. 나",                                               # nothing recommended
    "1. (권장) 가\n2. 나\n\n그 뒤 설명이 이어진다.",                 # list is not the end
    "```\n1. (권장) 가\n2. 나",                                    # inside an open code fence
    ONE + "\n1. (권장) 가\n2. 나",                                 # header already there
    "**[답변 필요]** 하나만 선택\n1. 가\n\n다른 목록\n1. (권장) x\n2. y",  # any header blocks the repair
    "2단계 정리: 1. 끝 (권장) 2. 남음",                              # one prose line, not a list
])
def test_left_unchanged(text):
    assert ensure_choice_header(text) == text


def test_non_string_passes_through():
    assert ensure_choice_header(None) is None


def test_direct_answer_line_does_not_block_the_card():
    text = "**[직접 답변]** 처리 상태를 알려 주세요.\n\n1. (권장) 기다리기\n2. 지금 확인"
    out = ensure_choice_header(text)
    assert ONE in out and scan_question(out)["kind"] == "choice"


def test_transport_applies_the_repair_only_where_enabled(monkeypatch):
    from telegram_bot.core.hande import transport
    text = "고르세요\n1. (권장) 진행\n2. 중지"
    monkeypatch.setenv("CCC_AGENT_PROVIDER", "claude")
    monkeypatch.delenv("CCC_HANDE_CHOICE_HEADER_FALLBACK", raising=False)
    assert transport._with_choice_header(text) == text
    monkeypatch.setenv("CCC_AGENT_PROVIDER", "danso")
    assert ONE in transport._with_choice_header(text)


def test_transport_repair_failure_keeps_the_answer(monkeypatch):
    from telegram_bot.core.hande import transport
    monkeypatch.setenv("CCC_HANDE_CHOICE_HEADER_FALLBACK", "on")

    def boom(_text):
        raise RuntimeError("synthetic")
    monkeypatch.setattr(transport, "ensure_choice_header", boom)
    assert transport._with_choice_header("1. (권장) a\n2. b") == "1. (권장) a\n2. b"
