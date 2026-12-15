#!/usr/bin/env python3
"""The promotion usage gate counts loads of runtimes without a Skill tool (#3169).

Field case 2026-12-15: a fleet node's main session moved from Claude to danso.
danso (like codex and piri) has no Skill tool; its bridge records a skill load
as a usage.jsonl row ``{"tool": "Read", "runtime": "danso"}``. The gate
(`_skill_tool_uses`) counted Skill rows only, so nothing that node's main
session used could ever prove value. These tests pin:

- a codex/piri/danso draft counts same-runtime Read rows (and Skill rows);
- a Claude draft still counts Skill rows only — Claude Read/Bash rows are views
  (#2881) — and other runtimes' Read rows never count for it;
- Read rows inside an audit burst (the curator's audit_burst_indices) and Read
  rows without a parsable timestamp do not count;
- a curator without READ_LOAD_RUNTIMES keeps the Skill-only behaviour.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

SPEC = importlib.util.spec_from_file_location(
    "promotion_read_load_test", Path(__file__).with_name("ccc-skill-promotion.py")
)
promotion = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = promotion
SPEC.loader.exec_module(promotion)


def row(skill: str, tool: str, runtime: str | None, ts: str) -> dict:
    out = {"ts": ts, "skill": skill, "tool": tool}
    if runtime is not None:
        out["runtime"] = runtime
    return out


class ReadLoadGate(unittest.TestCase):
    def counts(self, rows: list[dict], provider: str, *, curator=None) -> dict[str, int]:
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            state = home / ".claude" / "state"
            (state / "skill-usage").mkdir(parents=True)
            skills = home / f"skills-{provider}"
            skills.mkdir()
            ledger = state / "skill-usage" / "usage.jsonl"
            ledger.write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n", encoding="utf-8")
            for path in [home, *home.rglob("*")]:
                os.chmod(path, 0o700 if path.is_dir() else 0o600)
            config = types.SimpleNamespace(provider_roots={provider: str(skills)}, state_dir=state)
            module = curator or promotion._load_curator_module()
            return promotion._skill_tool_uses(module, config, provider)

    def test_danso_read_rows_count_for_a_danso_draft(self) -> None:
        rows = [
            row("alpha", "Read", "danso", "2026-12-15T01:00:00Z"),
            row("alpha", "Read", "danso", "2026-12-15T05:00:00Z"),
            row("alpha", "Skill", "claude", "2026-12-14T01:00:00Z"),
            row("beta", "Read", "claude", "2026-12-15T02:00:00Z"),
            row("beta", "Read", None, "2026-12-15T03:00:00Z"),
        ]
        self.assertEqual(self.counts(rows, "danso"), {"alpha": 3})

    def test_claude_draft_still_counts_skill_rows_only(self) -> None:
        rows = [
            row("alpha", "Read", "danso", "2026-12-15T01:00:00Z"),
            row("alpha", "Read", "claude", "2026-12-15T02:00:00Z"),
            row("alpha", "Bash", "claude", "2026-12-15T03:00:00Z"),
            row("gamma", "Skill", "claude", "2026-12-15T04:00:00Z"),
        ]
        self.assertEqual(self.counts(rows, "claude"), {"gamma": 1})

    def test_other_runtime_reads_do_not_count(self) -> None:
        rows = [
            row("alpha", "Read", "danso", "2026-12-15T01:00:00Z"),
            row("delta", "Read", "codex", "2026-12-15T02:00:00Z"),
        ]
        self.assertEqual(self.counts(rows, "codex"), {"delta": 1})
        self.assertEqual(self.counts(rows, "piri"), {})

    def test_audit_burst_and_unparsable_reads_do_not_count(self) -> None:
        burst = [row(f"s{i}", "Read", "danso", f"2026-12-15T01:0{i}:00Z") for i in range(5)]
        rows = [
            *burst,
            row("s0", "Read", "danso", "2026-12-15T09:00:00Z"),
            row("late", "Read", "danso", "not-a-time"),
        ]
        self.assertEqual(self.counts(rows, "danso"), {"s0": 1})

    def test_curator_without_read_load_runtimes_keeps_skill_only(self) -> None:
        real = promotion._load_curator_module()
        legacy = types.SimpleNamespace(**{k: getattr(real, k) for k in dir(real) if not k.startswith("__")})
        del legacy.READ_LOAD_RUNTIMES
        rows = [
            row("alpha", "Read", "danso", "2026-12-15T01:00:00Z"),
            row("alpha", "Skill", "danso", "2026-12-15T02:00:00Z"),
        ]
        self.assertEqual(self.counts(rows, "danso", curator=legacy), {"alpha": 1})

    def test_shared_predicate(self) -> None:
        curator = promotion._load_curator_module()
        self.assertTrue(curator.is_skill_load("Skill", "claude"))
        self.assertTrue(curator.is_skill_load("Read", "danso"))
        self.assertTrue(curator.is_skill_load("Read", "piri"))
        self.assertTrue(curator.is_skill_load("Read", "codex"))
        self.assertFalse(curator.is_skill_load("Read", "claude"))
        self.assertFalse(curator.is_skill_load("Bash", "danso"))
        self.assertFalse(curator.is_skill_load("Read", None))


if __name__ == "__main__":
    unittest.main()
