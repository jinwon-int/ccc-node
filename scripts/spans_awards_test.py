"""Hermetic tests for scripts/spans-awards.py (#3125).

Fixtures are synthetic hub record folders written through the same helpers as
spans_weekly_test.py (spans-view.py's own normalizer), so the assertions are
about the awards contract — winners, eligibility, ties, the digest line
budget, no attention wording, the spool record and its once-per-week gate —
never about this host's spans.
"""

from __future__ import annotations

import importlib.util
import json
import stat
import sys
from datetime import date
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


awards = _load("spans_awards", HERE / "spans-awards.py")
helpers = _load("spans_weekly_test_helpers", HERE / "spans_weekly_test.py")
sys.path.insert(0, str(HERE / "fleet-alerts"))  # fleet_alerts_policy imports its siblings by name
policy = _load("fleet_alerts_policy_for_awards", HERE / "fleet-alerts" / "fleet_alerts_policy.py")
summary, put_week, BODY = helpers.summary, helpers.put_week, helpers.BODY

NOW = "2026-11-23T05:00:00+09:00"  # Monday; the last complete week is 2026-W47
W47 = date(2026, 11, 16)
W46 = date(2026, 11, 9)
NODES = "node-a node-b node-c node-d"


def bash(calls, errors):
    return {"calls": calls, "errors": errors, "error_rate_pct": 0.0, "p50_ms": 10.0, "p95_ms": 500.0}


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("CCC_SPANS_VIEW_NOW", NOW)
    for name in ("CCC_FLEET_NODES", "CCC_SPANS_WEEKLY_TURNS_LOW", "CCC_SPANS_WEEKLY_TURNS_HIGH",
                 "CCC_PUSH_SPOOL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CCC_NODE", "hub-node")
    folder = tmp_path / "state"
    (folder / "spans-view" / "data").mkdir(parents=True)
    return folder


def fleet(state: Path):
    """node-a busy and improving, node-b precise and pricey, node-c quiet, node-d 3 days only."""
    data = state / "spans-view" / "data"

    def w46(day, i):
        return {"node-a": summary("node-a", day, turns=10, calls=100, errors=3, cost=1.0),
                "node-b": summary("node-b", day, turns=10, calls=60, errors=0, cost=2.0),
                "node-c": summary("node-c", day, turns=10, calls=50, errors=2),
                "node-d": summary("node-d", day)}

    def w47(day, i):
        nodes = {
            "node-a": summary("node-a", day, turns=20, calls=100, errors=1, cost=1.0),
            "node-b": summary("node-b", day, turns=10, calls=60, errors=0, cost=2.0,
                              a2a={"spans": 5, "ok": 5, "failed": 0}),
            "node-c": summary("node-c", day, turns=4, calls=50, errors=2,
                              tools={"Bash": bash(49, 1), "mcp__steward__room_create": bash(1, 1)}),
        }
        if i < 3:
            nodes["node-d"] = summary("node-d", day, turns=99, calls=999, errors=0)
        return nodes

    put_week(data, W46, w46)
    put_week(data, W47, w47)


def run(state: Path, capsys, *extra) -> tuple[int, str]:
    rc = awards.main(["--state-dir", str(state), *extra])
    return rc, capsys.readouterr().out


def test_dry_run_names_the_winners_and_is_stable(state, capsys):
    fleet(state)
    rc, out = run(state, capsys, "--nodes", NODES)
    assert rc == 0
    assert out.startswith("🏆 플릿 시상식 2026-W47 — ")
    flat = " · ".join(out.splitlines())
    for chip in ("🏃 최다 출근 node-a 140턴", "🎯 정밀 손놀림 node-b 오류율 0.0%", "🪙 알뜰 node-a 턴당 $0.05",
                 "💸 큰손 node-b 턴당 $0.20(비용 54%) → 모델·캐시 확인", "🤝 A2A 일꾼 node-b 35건",
                 "📈 급성장 node-a 2.0배", "😴 휴식 node-c 0.40배", "🔧 개선 node-a 오류율 -2.0%p",
                 "🐛 말썽 도구 steward.room_create 7/7회 → 이슈 확인"):
        assert chip in flat, chip
    assert "node-d" not in out  # 3 collected days: does not compete
    assert BODY not in out
    assert "2026-11-16 ~ 2026-11-22 KST" in out
    rc2, again = run(state, capsys, "--nodes", NODES)
    assert rc2 == 0 and again == out
    assert not (state / "telegram-spool").exists()


def test_lines_fit_the_digest_and_carry_no_attention_wording(state, capsys):
    fleet(state)
    _rc, out = run(state, capsys, "--nodes", NODES)
    lines = out.splitlines()
    assert len(lines.pop(0).encode()) <= policy.DIGEST_LINE_CHARS
    assert all(len(line.encode()) <= policy.DIGEST_DETAIL_CHARS for line in lines[:-1])
    assert len(out.splitlines()) <= awards.MAX_LINES
    assert not any(policy.is_attention(line) for line in out.splitlines())
    head, details, attention = policy.digest_item("abc123", out)
    assert head.startswith("🏆 플릿 시상식 2026-W47") and not attention
    assert "🏃 최다 출근" in head


def test_ties_share_the_award(state, capsys):
    data = state / "spans-view" / "data"
    put_week(data, W47, lambda day, i: {n: summary(n, day, turns=10) for n in ("node-x", "node-y")})
    _rc, out = run(state, capsys, "--nodes", "node-x node-y")
    assert "🏃 최다 출근 node-x·node-y 70턴" in out
    assert "💸" not in out  # cheapest and priciest are the same pair: no big-spender award


def test_no_eligible_node_is_one_line(state, capsys):
    data = state / "spans-view" / "data"
    put_week(data, W47, lambda day, i: {"node-x": summary("node-x", day) if i < 2 else ("missing", "no-folder")})
    rc, out = run(state, capsys, "--nodes", "node-x")
    assert rc == 0
    assert out == "🏆 플릿 시상식 2026-W47 — 이번 주 수상 없음(수집일 5일 이상인 노드 없음)\n"


def test_apply_writes_one_owner_only_info_record_once_per_week(state, capsys):
    fleet(state)
    rc, out = run(state, capsys, "--nodes", NODES, "--apply")
    assert rc == 0
    result = json.loads(out)
    assert result["ok"] and result["week"] == "2026-W47"
    files = list((state / "telegram-spool").iterdir())
    assert len(files) == 1 and files[0].name == result["spool"]
    assert stat.S_IMODE(files[0].stat().st_mode) == 0o600
    record = json.loads(files[0].read_text(encoding="utf-8"))
    assert record["event"] == "FleetAwards" and record["tier"] == "info"
    assert record["dedup"] == "FleetAwards:2026-W47" and record["node"] == "hub-node"
    assert record["text"].startswith("🏆 플릿 시상식 2026-W47")
    assert BODY not in record["text"]

    rc, out = run(state, capsys, "--nodes", NODES, "--apply")
    assert rc == 0 and json.loads(out)["skipped"] == "already-sent"
    assert len(list((state / "telegram-spool").iterdir())) == 1

    rc, out = run(state, capsys, "--nodes", NODES, "--apply", "--force")
    assert rc == 0 and len(list((state / "telegram-spool").iterdir())) == 2


def test_push_spool_env_overrides_the_folder(state, capsys, monkeypatch, tmp_path):
    fleet(state)
    spool = tmp_path / "elsewhere"
    monkeypatch.setenv("CCC_PUSH_SPOOL", str(spool))
    rc, _out = run(state, capsys, "--nodes", NODES, "--apply")
    assert rc == 0 and len(list(spool.iterdir())) == 1


def test_usage_errors_exit_2(state, capsys):
    rc, out = run(state, capsys, "--week", "2026-W99")
    assert rc == 2 and json.loads(out)["ok"] is False
    rc, out = run(state, capsys, "--week", "2026-W48")  # not complete yet
    assert rc == 2


def test_tool_label():
    assert awards._tool_label("mcp__steward__room_create") == "steward.room_create"
    assert awards._tool_label("Bash") == "Bash"


def test_pack_moves_a_short_chip_up_past_a_long_one():
    long_chip = "💸 " + "가" * 30   # 4 + 1 + 90 bytes: a line of its own
    lines = awards.pack("🏆 H", ["🪙 짧은 상 1", long_chip, "🤝 짧은 상 2"])
    assert lines == ["🏆 H — 🪙 짧은 상 1 · 🤝 짧은 상 2", long_chip]
    assert all(len(line.encode()) <= awards.DETAIL_BYTES for line in lines[1:])
