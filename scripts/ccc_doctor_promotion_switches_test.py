#!/usr/bin/env python3
"""Hermetic verdict tests for doctor's publisher switch and auto-approve rows (#3149).

Field case, 2026-11-28 → 2026-12-14. The publisher's `skill-promotion.dispatch`
and `.revise` flags were missing for weeks while every collect reported
`publisher_enabled: true`; two intake PRs then sat 36 hours unreviewed and
doctor's dispatch-gap row blamed a weeks-old `dispatch_ci_not_green` skip.
The first promote-PR auto-approval afterwards failed with `approve_exit_65`
and nothing reported it. These tests pin:

- `skill-promotion switches`: absence is not drift; an ordinary node's
  publisher-off collect is fine; a node that published recently but ran its
  last collect with the publisher off warns; publisher on with dispatch/revise
  off or an auto-approve blocker warns and names the flag files;
- `skill-promotion auto-approve`: only the newest row in the window decides;
  a later success clears an earlier failure;
- `skill-promotion dispatch gap`: a skip outside the window no longer names
  the cause, and a dispatch-off collect is reported as `dispatch_disabled`.
"""

from __future__ import annotations

import json
import os
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ccc_doctor import Doctor  # noqa: E402

HOUR = 3600
DAY = 86400


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def run(check: str, *, rows: list[dict] | None = None, last_collect: dict | None = None) -> Doctor:
    with TemporaryDirectory() as temp:
        claude_dir = Path(temp) / ".claude"
        state = claude_dir / "state"
        prom = state / "skill-promotion"
        prom.mkdir(parents=True)
        if rows is not None:
            (prom / "ledger.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        if last_collect is not None:
            (prom / "last-collect.json").write_text(json.dumps(last_collect), encoding="utf-8")
        doctor = Doctor.__new__(Doctor)
        doctor.claude_dir = claude_dir
        doctor.rows = []
        doctor.counts = {"정상": 0, "경고": 0, "수동필요": 0, "자동수정가능": 0}
        with patch.dict(os.environ, {"CCC_STATE_DIR": str(state)}):
            getattr(doctor, check)()
        return doctor


def only_row(doctor: Doctor):
    assert len(doctor.rows) == 1, doctor.rows
    return doctor.rows[0]


ON = {"dispatch": True, "revise": True, "auto_approve": "true", "auto_approve_blocker": None}


class SwitchesCheck(unittest.TestCase):
    check = "check_skill_promotion_switches"

    def test_absent_last_collect_is_not_drift(self) -> None:
        row = only_row(run(self.check))
        self.assertEqual((row.klass, row.status), ("정상", "last-collect=absent"))

    def test_ordinary_node_publisher_off_is_fine(self) -> None:
        now = time.time()
        row = only_row(run(
            self.check,
            rows=[{"ts": iso(now - DAY), "kind": "staged", "name": "alpha"}],
            last_collect={"ok": True, "publisher_enabled": False, "switches": {**ON, "dispatch": False}},
        ))
        self.assertEqual(row.klass, "정상")
        self.assertIn("not a publisher", row.status)

    def test_recent_publisher_with_publisher_off_warns(self) -> None:
        now = time.time()
        row = only_row(run(
            self.check,
            rows=[{"ts": iso(now - 6 * DAY), "outcome": "pr-opened", "transport_id": "x"}],
            last_collect={"ok": True, "publisher_enabled": False},
        ))
        self.assertEqual(row.klass, "경고")
        self.assertEqual(row.status, "publisher=off; published 6d ago")
        self.assertIn("skill-promotion.publisher", row.action)

    def test_old_publish_history_is_not_drift(self) -> None:
        now = time.time()
        row = only_row(run(
            self.check,
            rows=[{"ts": iso(now - 45 * DAY), "kind": "a2a-dispatch", "head_sha": "a" * 40}],
            last_collect={"ok": True, "publisher_enabled": False},
        ))
        self.assertEqual(row.klass, "정상")

    def test_switches_unreported_by_old_promoter(self) -> None:
        row = only_row(run(self.check, last_collect={"ok": True, "publisher_enabled": True}))
        self.assertEqual((row.klass, row.status), ("정상", "publisher=on; switches=unreported"))

    def test_all_on_is_fine(self) -> None:
        row = only_row(run(self.check, last_collect={"ok": True, "publisher_enabled": True, "switches": ON}))
        self.assertEqual(row.klass, "정상")
        self.assertEqual(row.status, "publisher=on; dispatch=on; revise=on; auto_approve=true")

    def test_dispatch_and_revise_off_warn_with_flag_files(self) -> None:
        row = only_row(run(self.check, last_collect={
            "ok": True, "publisher_enabled": True, "switches": {**ON, "dispatch": False, "revise": False},
        }))
        self.assertEqual(row.klass, "경고")
        self.assertEqual(row.status, "publisher=on; off=dispatch,revise")
        self.assertIn("skill-promotion.dispatch", row.action)
        self.assertIn("skill-promotion.revise", row.action)

    def test_auto_approve_blocker_warns(self) -> None:
        row = only_row(run(self.check, last_collect={
            "ok": True, "publisher_enabled": True, "switches": {**ON, "auto_approve_blocker": "approve_cmd_missing"},
        }))
        self.assertEqual(row.klass, "경고")
        self.assertEqual(row.status, "publisher=on; auto_approve_blocker=approve_cmd_missing")

    def test_unsafe_blocker_text_is_not_echoed(self) -> None:
        row = only_row(run(self.check, last_collect={
            "ok": True, "publisher_enabled": True, "switches": {**ON, "auto_approve_blocker": "x; rm -rf /"},
        }))
        self.assertEqual(row.klass, "정상")
        self.assertNotIn("rm -rf", row.status + row.action)


class AutoApproveCheck(unittest.TestCase):
    check = "check_skill_promotion_auto_approve"

    def row(self, ts: float, mode: str, *, pr: str = "864", code: str | None = None) -> dict:
        out = {"ts": iso(ts), "kind": "a2a-promote-autoapprove", "pr": pr, "head_sha": "a" * 40, "mode": mode}
        if code:
            out["code"] = code
        return out

    def test_absent_ledger_is_not_drift(self) -> None:
        row = only_row(run(self.check))
        self.assertEqual((row.klass, row.status), ("정상", "ledger=absent"))

    def test_no_attempt_in_window(self) -> None:
        now = time.time()
        row = only_row(run(self.check, rows=[self.row(now - 20 * DAY, "approve-failed", code="approve_exit_65")]))
        self.assertEqual(row.klass, "정상")
        self.assertIn("attempts=0", row.status)

    def test_latest_failure_warns(self) -> None:
        now = time.time()
        row = only_row(run(self.check, rows=[
            self.row(now - 3 * DAY, "approved", pr="841"),
            self.row(now - 2 * HOUR, "approve-failed", code="approve_exit_65"),
        ]))
        self.assertEqual(row.klass, "경고")
        self.assertEqual(row.status, "latest=approve-failed; code=approve_exit_65; pr=#864; age=2h; failures=1")
        self.assertIn("CCC_SKILL_PROMOTION_APPROVE_SSH_TARGET", row.action)

    def test_later_success_clears_failure(self) -> None:
        now = time.time()
        row = only_row(run(self.check, rows=[
            self.row(now - 2 * HOUR, "approve-failed", code="approve_exit_65"),
            self.row(now - HOUR, "approved", pr="866"),
        ]))
        self.assertEqual(row.klass, "정상")
        self.assertEqual(row.status, "latest=approved; failures=1 (window 14d)")

    def test_missing_configuration_warns(self) -> None:
        now = time.time()
        row = only_row(run(self.check, rows=[self.row(now - HOUR, "not-configured", code="approve_ssh_target_unset")]))
        self.assertEqual(row.klass, "경고")
        self.assertIn("code=approve_ssh_target_unset", row.status)


class DispatchGapCause(unittest.TestCase):
    check = "check_skill_promotion_dispatch_gap"
    BRANCH = "skill-intake/nodea/alpha-claude-" + "a" * 12

    def opened(self, ts: float) -> dict:
        return {"ts": iso(ts), "outcome": "pr-opened", "branch": self.BRANCH, "transport_id": "x"}

    def test_stale_skip_does_not_name_the_cause(self) -> None:
        now = time.time()
        row = only_row(run(self.check, rows=[
            {"ts": iso(now - 39 * DAY), "kind": "a2a-dispatch-skipped", "code": "dispatch_ci_not_green"},
            self.opened(now - 36 * HOUR),
        ]))
        self.assertEqual(row.klass, "경고")
        self.assertIn("last_skip=unrecorded", row.status)

    def test_dispatch_off_is_named(self) -> None:
        now = time.time()
        row = only_row(run(
            self.check,
            rows=[self.opened(now - 36 * HOUR)],
            last_collect={"ok": True, "publisher_enabled": True, "switches": {**ON, "dispatch": False}},
        ))
        self.assertEqual(row.klass, "경고")
        self.assertIn("last_skip=dispatch_disabled", row.status)
        self.assertIn("skill-promotion.dispatch", row.action)

    def test_recent_skip_still_names_the_cause(self) -> None:
        now = time.time()
        row = only_row(run(self.check, rows=[
            self.opened(now - 36 * HOUR),
            {"ts": iso(now - 30 * HOUR), "kind": "a2a-dispatch-skipped", "code": "dispatch_secret_missing"},
        ]))
        self.assertIn("last_skip=dispatch_secret_missing", row.status)


if __name__ == "__main__":
    unittest.main()
