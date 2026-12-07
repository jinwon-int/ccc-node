"""Node material for opinion-only turns (ccc-node#3059): card, topic recall, fences, fail-open."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from telegram_bot.core.hande import opinion, opinion_context as oc
from telegram_bot.core.hande.state import HandeConfigError, validate_config

ON = {"opinion_context": {"enabled": True}}
BODY = "[그룹방 최근 대화 — 참고 데이터]\n#1 owner: hi\n[대화 끝]\n\n[지금 받은 메시지]\n[mod:r1] agent-b, should weekly backup checks be automated?"


def _fake_nunchi(tmp_path: Path, body: str) -> tuple[Path, Path]:
    script = tmp_path / "nunchi.py"
    script.write_text(body, encoding="utf-8")
    db = tmp_path / "facts.db"
    db.write_bytes(b"")
    return script, db


def _build(config: dict, tmp_path: Path, *, card: str | None = None, nunchi: str | None = None, body: str = BODY) -> oc.ContextResult:
    card_path = tmp_path / "debate-card.md"
    if card is not None:
        card_path.write_text(card, encoding="utf-8")
    script, db = _fake_nunchi(tmp_path, nunchi) if nunchi is not None else (tmp_path / "none.py", tmp_path / "none.db")
    return asyncio.run(oc.build_context(config, body, card_path=card_path, nunchi_script=script, nunchi_db=db))


def test_topic_is_the_moderator_question_without_headers() -> None:
    assert oc.topic_of(BODY) == "agent-b, should weekly backup checks be automated?"
    assert oc.topic_of("[mod:r2] [mod:r1]   a\n b") == "a b"
    assert oc.topic_of("--limit 99") == "limit 99", "cannot start like a flag"
    assert len(oc.topic_of("x" * 1000)) == oc.TOPIC_MAX_CHARS


def test_off_by_default_and_when_disabled(tmp_path: Path) -> None:
    assert _build({}, tmp_path, card="role").text is None
    assert _build({"opinion_context": {"enabled": False}}, tmp_path, card="role").text is None


def test_card_and_recall_are_fenced_in_order(tmp_path: Path) -> None:
    nunchi = "import sys\nprint('Q=' + sys.argv[2] + ' L=' + sys.argv[4])\n"
    result = _build(ON, tmp_path, card="Runs the backup receiver.", nunchi=nunchi)
    assert result.text is not None
    assert result.text.startswith(oc.OPEN) and result.text.rstrip().endswith(oc.CLOSE)
    assert result.text.index("Runs the backup receiver.") < result.text.index("Q=agent-b, should weekly")
    assert "L=6" in result.text
    assert result.meta["card"] == "ok" and result.meta["recall"] == "ok" and "recall_ms" in result.meta


def test_switches_turn_blocks_off(tmp_path: Path) -> None:
    nunchi = "print('memory line')\n"
    only_recall = _build({"opinion_context": {"enabled": True, "card": False}}, tmp_path, card="CARD", nunchi=nunchi)
    assert only_recall.text is not None and "CARD" not in only_recall.text and "memory line" in only_recall.text
    only_card = _build({"opinion_context": {"enabled": True, "recall": False}}, tmp_path, card="CARD", nunchi=nunchi)
    assert only_card.text is not None and "memory line" not in only_card.text and "recall" not in only_card.meta


@pytest.mark.parametrize(
    ("nunchi", "reason"),
    [
        ("import sys\nsys.exit(3)\n", "exit:3"),
        ("print('(검색 결과 없음)')\n", "empty"),
        ("import time\ntime.sleep(5)\n", "timeout"),
        ("print('token: ghp_' + 'a' * 30)\n", "credential"),
    ],
)
def test_recall_failures_drop_only_that_block(tmp_path: Path, nunchi: str, reason: str) -> None:
    config = {"opinion_context": {"enabled": True, "recall_timeout_s": 0.5}}
    result = _build(config, tmp_path, card="CARD", nunchi=nunchi)
    assert result.meta["recall"] == reason
    assert result.text is not None and "CARD" in result.text and "ghp_" not in result.text


def test_missing_nunchi_or_db_is_skipped_without_creating_a_db(tmp_path: Path) -> None:
    result = _build(ON, tmp_path, card=None)
    assert result.text is None and result.meta["card"] == "absent" and result.meta["recall"] == "no-nunchi"
    script, db = _fake_nunchi(tmp_path, "print('x')\n")
    db.unlink()
    out = asyncio.run(oc.build_context(ON, BODY, card_path=tmp_path / "c.md", nunchi_script=script, nunchi_db=db))
    assert out.meta["recall"] == "no-db" and not db.exists()


def test_credential_card_is_dropped_and_sizes_are_capped(tmp_path: Path) -> None:
    assert _build(ON, tmp_path, card="password: hunter2hunter2hunter2").meta["card"] == "credential"
    big = _build({"opinion_context": {"enabled": True, "recall": False, "max_bytes": 512}}, tmp_path, card="가" * 5000)
    assert big.text is not None and len(big.text.encode()) < 512 + 400


def test_prompt_puts_node_block_between_preface_and_body() -> None:
    text = opinion.build_prompt("BODY", agent="a", room="r", context="[NODE]\n")
    assert text.index("No tools") < text.index("[NODE]") < text.index("BODY")
    big = opinion.build_prompt("x" * (opinion.PROMPT_MAX_BYTES * 2) + "TAIL", agent="a", room="r", context="[NODE]\n")
    assert "[NODE]" in big and big.endswith("TAIL") and len(big.encode()) <= opinion.PROMPT_MAX_BYTES


def test_config_validates_opinion_context() -> None:
    base = {
        "account": "@bridgenode:hande",
        "owner": "@owner:hande",
        "rooms": ["me", "team1"],
        "family_rooms": [],
        "socket_path": "/run/ccc-hande/responder.sock",
    }
    assert "opinion_context" not in validate_config(base)
    cfg = validate_config({**base, "opinion_context": {"enabled": True, "max_bytes": 4096, "recall_timeout_s": 2.5}})
    assert cfg["opinion_context"] == {"enabled": True, "max_bytes": 4096, "recall_timeout_s": 2.5}
    for bad in (
        {"opinion_context": True},
        {"opinion_context": {"enabled": "yes"}},
        {"opinion_context": {"enabled": True, "path": "/etc/shadow"}},
        {"opinion_context": {"max_bytes": 100}},
        {"opinion_context": {"recall_timeout_s": 60}},
    ):
        with pytest.raises(HandeConfigError):
            validate_config({**base, **bad})
