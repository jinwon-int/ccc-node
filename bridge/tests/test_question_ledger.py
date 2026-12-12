"""#3120: open-question ledger (family-messenger#1039 §10 — method 2, no bot change)."""

from __future__ import annotations

import json
import os
import stat

import pytest

from telegram_bot.core.hande import question_ledger as ql
from telegram_bot.core.hande.question_ledger import QuestionLedger

CARD = "결과를 정리했습니다.\n\n**[답변 필요]** 하나만 선택\n1. (권장) PR #12 머지 승인\n2. 보류\n3. 다시 확인"
CARD_B = "배포 시점을 정해 주세요.\n\n**[답변 필요]** 여러 개 선택 가능\n1. (권장) 웹\n2. iOS"
ASK = "조사했습니다.\n\n**[직접 답변]** 처리 상태를 알려 주세요."


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def ledger(tmp_path):
    return QuestionLedger(tmp_path / "state" / "question-ledger.json", clock=Clock())


def states(ledger: QuestionLedger) -> list[tuple]:
    return [(row["turn_id"], row["state"], row.get("seq")) for row in ledger.load()]


# ---- parsing ---------------------------------------------------------------


def test_scan_question_kinds() -> None:
    card = ql.scan_question(CARD)
    assert card["kind"] == "choice" and card["mode"] == "one" and card["count"] == 3
    many = ql.scan_question(CARD_B)
    assert many["mode"] == "many" and many["count"] == 2
    ask = ql.scan_question(ASK)
    assert ask["kind"] == "ask"
    assert ql.scan_question(f"{ASK}\n\n{CARD}")["kind"] == "choice"  # the card comes first
    assert ql.scan_question("보고드립니다.\n1. 첫째\n2. 둘째") is None  # no header, no card
    assert ql.scan_question("```\n**[답변 필요]** 하나만 선택\n1. A\n```") is None  # fenced
    assert ql.scan_question("**[답변 필요]** 하나만 선택\n이어지는 글") is None  # header without items
    assert ql.scan_question(None) is None
    # the same block gives the same fingerprint wherever it sits
    assert ql.scan_question(CARD)["fp"] == ql.scan_question("다른 머리말\n\n" + CARD.split("\n\n", 1)[1])["fp"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("대체: Q4821", {"seqs": [4821], "previous": False}),
        ("대체: 직전", {"seqs": [], "previous": True}),
        ("대체: Q12, Q7", {"seqs": [7, 12], "previous": False}),
        ("**대체:** Q12\n대체: 직전", {"seqs": [12], "previous": True}),
        ("대체 : Q12", {"seqs": [12], "previous": False}),
        ("대체: Q12 그리고", None),
        ("대체: q12", None),
        ("대체: Q0", None),
        ("대체:", None),
        ("앞 질문 대체: Q12", None),
        ("```\n대체: Q12\n```", None),
        ("보통 글", None),
        (None, None),
    ],
)
def test_supersede_of(text, expected) -> None:
    assert ql.supersede_of(text) == expected


def test_parse_reply_forms() -> None:
    expanded = ql.parse_reply(f"[답장 대상 #4821 · 에이전트]\n{CARD}\n\n2. 보류")
    assert expanded["seq"] == 4821 and expanded["body"] == "2. 보류"
    assert expanded["fps"] == [ql.scan_question(CARD)["fp"]]
    quoted = ql.parse_reply("> 에이전트 #4821: [답변 필요] 하나만 선택 · 3개\n\n답변 안 함")
    assert quoted["seq"] == 4821 and quoted["summary"] == "[답변 필요] 하나만 선택 · 3개"
    assert quoted["body"] == "답변 안 함"
    old = ql.parse_reply("> [답변 필요] 하나만 선택 · 3개\n답변 안 함")
    assert old["seq"] is None and old["body"] == "답변 안 함"
    assert ql.parse_reply("> 에이전트: 요약\n\n2")["seq"] is None
    assert ql.parse_reply("> 에이전트 #0: x\n\n1")["seq"] is None
    assert ql.parse_reply("2") == {"seq": None, "body": "2", "fps": [], "summary": None}
    assert ql.parse_reply(None)["seq"] is None


@pytest.mark.parametrize(
    ("body", "count", "mode", "expected"),
    [
        ("2", 3, "one", [2]),
        ("2번", 3, "one", [2]),
        ("1. (권장) PR #12 머지 승인", 3, "one", [1]),
        ("1, 3", 3, "many", [1, 3]),
        ("1. A\n3. C", 3, "many", [1, 3]),
        ("1 → 2", 3, "many", [1, 2]),
        ("1, 3", 3, "one", None),
        ("4", 3, "one", None),
        ("2번으로 하되 내일", 3, "one", None),
        ("", 3, "one", None),
    ],
)
def test_answer_numbers(body, count, mode, expected) -> None:
    assert ql.answer_numbers(body, count, mode) == expected


def test_is_dismiss() -> None:
    assert ql.is_dismiss("답변 안 함")
    assert ql.is_dismiss("> [답변 필요] 하나만 선택 · 3개\n답변 안 함")
    assert ql.is_dismiss("No answer.")
    assert not ql.is_dismiss("답변 안 함 — 나중에")


# ---- ledger events -----------------------------------------------------------


def test_records_questions_and_keeps_no_text(ledger) -> None:
    added = ledger.on_agent_text("agent", "t-1", CARD)
    assert added["state"] == "open" and added["seq"] is None and added["count"] == 3
    assert ledger.on_agent_text("agent", "t-2", "그냥 보고입니다.") is None
    raw = ledger.path.read_text(encoding="utf-8")
    for leak in ("PR #12", "머지 승인", "결과를 정리"):
        assert leak not in raw
    assert stat.S_IMODE(os.stat(ledger.path).st_mode) == 0o600
    assert json.loads(raw)["version"] == 1


def test_unnumbered_answer_goes_to_latest_open(ledger) -> None:
    ledger.on_agent_text("agent", "t-1", CARD)
    ledger.on_agent_text("agent", "t-2", CARD_B)
    closed = ledger.on_owner_text("agent", "o-1", "1")
    assert closed["turn_id"] == "t-2"
    assert states(ledger) == [("t-1", "open", None), ("t-2", "answered", None)]
    ledger.on_owner_text("agent", "o-2", "3")  # now the older one is the latest open
    assert states(ledger)[0] == ("t-1", "answered", None)


def test_numbered_answer_by_expansion_fills_seq(ledger) -> None:
    ledger.on_agent_text("agent", "t-1", CARD)
    ledger.on_agent_text("agent", "t-2", CARD_B)
    ledger.on_owner_text("agent", "o-1", f"[답장 대상 #4821 · 에이전트]\n{CARD}\n\n2. 보류")
    assert states(ledger) == [("t-1", "answered", 4821), ("t-2", "open", None)]


def test_numbered_answer_by_summary_when_the_bot_missed(ledger) -> None:
    ledger.on_agent_text("agent", "t-1", CARD)
    ledger.on_agent_text("agent", "t-2", CARD_B)
    ledger.on_owner_text("agent", "o-1", "> 에이전트 #4821: [답변 필요] 하나만 선택 · 3개\n\n답변 안 함")
    assert states(ledger) == [("t-1", "dismissed", 4821), ("t-2", "open", None)]


def test_numbered_prose_keeps_the_question_open_but_learns_its_number(ledger) -> None:
    ledger.on_agent_text("agent", "t-1", CARD)
    ledger.on_agent_text("agent", "t-2", CARD_B)
    assert ledger.on_owner_text("agent", "o-1", f"[답장 대상 #4821 · 에이전트]\n{CARD}\n\n이건 왜 그래요?") is None
    assert states(ledger) == [("t-1", "open", 4821), ("t-2", "open", None)]
    # a later numbered answer finds it by seq
    ledger.on_owner_text("agent", "o-2", "> #4821: [답변 필요] 하나만 선택 · 3개\n\n3. 다시 확인")
    assert states(ledger)[0] == ("t-1", "answered", 4821)


def test_number_of_a_closed_or_unknown_question_does_nothing(ledger) -> None:
    ledger.on_agent_text("agent", "t-1", CARD)
    ledger.on_owner_text("agent", "o-1", f"[답장 대상 #4821 · 에이전트]\n{CARD}\n\n1")
    ledger.on_agent_text("agent", "t-2", CARD_B)
    assert ledger.on_owner_text("agent", "o-2", f"[답장 대상 #4821 · 에이전트]\n{CARD}\n\n2. 보류") is None
    assert ledger.on_owner_text("agent", "o-3", "[답장 대상 #9999 · 에이전트]\n보고입니다.\n\n1") is None
    assert states(ledger) == [("t-1", "answered", 4821), ("t-2", "open", None)]


def test_ask_is_answered_by_any_owner_text(ledger) -> None:
    ledger.on_agent_text("agent", "t-1", ASK)
    ledger.on_owner_text("agent", "o-1", "접수 완료로 나옵니다")
    assert states(ledger) == [("t-1", "answered", None)]


def test_rooms_are_separate(ledger) -> None:
    ledger.on_agent_text("agent", "t-1", CARD)
    assert ledger.on_owner_text("family", "o-1", "1") is None
    assert states(ledger) == [("t-1", "open", None)]


def test_supersede_by_number_and_previous(ledger) -> None:
    ledger.on_agent_text("agent", "t-1", CARD)
    ledger.on_owner_text("agent", "o-1", f"[답장 대상 #4821 · 에이전트]\n{CARD}\n\n질문 있어요")  # learns 4821
    ledger.on_agent_text("agent", "t-2", ASK)
    ledger.on_agent_text("agent", "t-3", f"대체: Q4821\n\n{CARD_B}")
    assert states(ledger) == [("t-1", "superseded", 4821), ("t-2", "open", None), ("t-3", "open", None)]
    ledger.on_agent_text("agent", "t-4", "이 질문은 더 필요 없습니다.\n대체: 직전")
    assert states(ledger)[2] == ("t-3", "superseded", None)
    assert states(ledger)[1] == ("t-2", "open", None)


def test_closed_rows_are_pruned_after_retention(tmp_path) -> None:
    clock = Clock()
    ledger = QuestionLedger(tmp_path / "q.json", clock=clock)
    ledger.on_agent_text("agent", "t-1", CARD)
    ledger.on_owner_text("agent", "o-1", "1")
    ledger.on_agent_text("agent", "t-2", ASK)
    clock.now += ql.CLOSED_RETENTION_S + 1
    ledger.on_agent_text("agent", "t-3", CARD_B)  # any save prunes
    assert [row["turn_id"] for row in ledger.load()] == ["t-2", "t-3"]  # open rows never age out


def test_row_cap_drops_closed_rows_first(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(ql, "MAX_ROWS", 3)
    ledger = QuestionLedger(tmp_path / "q.json", clock=Clock())
    ledger.on_agent_text("agent", "t-1", CARD)
    ledger.on_owner_text("agent", "o-1", "1")
    for n in (2, 3, 4):
        ledger.on_agent_text("agent", f"t-{n}", ASK)
    assert [row["turn_id"] for row in ledger.load()] == ["t-2", "t-3", "t-4"]


def test_broken_file_reads_as_empty(tmp_path) -> None:
    path = tmp_path / "q.json"
    path.write_text("not json", encoding="utf-8")
    ledger = QuestionLedger(path, clock=Clock())
    assert ledger.load() == []
    path.write_text('{"questions": "nope"}', encoding="utf-8")
    assert ledger.load() == []
    assert ledger.on_owner_text("agent", "o-1", "1") is None


def test_open_questions_oldest_first() -> None:
    rows = [{"ts": 3, "state": "open"}, {"ts": 1, "state": "open"}, {"ts": 2, "state": "answered"}]
    assert [row["ts"] for row in ql.open_questions(rows)] == [1, 3]


@pytest.mark.parametrize(
    ("value", "enabled"),
    [(None, True), ("1", True), ("true", True), ("0", False), ("false", False), (" OFF ", False), ("no", False)],
)
def test_ccc_question_ledger_env(monkeypatch, value, enabled) -> None:
    from telegram_bot.core.hande import bot as hande_bot

    if value is None:
        monkeypatch.delenv("CCC_QUESTION_LEDGER", raising=False)
    else:
        monkeypatch.setenv("CCC_QUESTION_LEDGER", value)
    assert hande_bot._question_ledger_enabled() is enabled
