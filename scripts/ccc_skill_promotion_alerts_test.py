#!/usr/bin/env python3
"""Publisher switches and stalls must reach the owner once, not never (#3149).

Field case, 2026-11-28 → 2026-12-14. `skill-promotion.publisher`,
`.dispatch` and `.revise` vanished from the publisher; only the publisher
flag was restored on 12-03. Two intake PRs then waited 36 hours with no
review round, and the first promote-PR auto-approval afterwards failed with
`approve_exit_65` (the review profile had been removed from the configured
ssh target). Every one of these left at most a ledger row and no notice.
These tests pin:

- every collect result carries the effective `switches` (booleans/codes);
- a publisher-off collect on a node that published within 30 days spools one
  `SkillPublisherOff` notice per UTC day, and nothing on an ordinary node;
- with dispatch off, the redispatch sweep spools one `SkillIntakeDispatchOff`
  notice per set of owed intake PRs and still dispatches nothing;
- the first auto-approve failure (or missing configuration) of a head is
  flagged for one `SkillPromoteAutoApproveFailed` notice; repeats are not.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "promotion_alerts_test", Path(__file__).with_name("ccc-skill-promotion.py")
)
promotion = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = promotion
SPEC.loader.exec_module(promotion)

NOW = 1_800_000_000.0
DAY = 86_400
HOUR = 3_600
HEAD_A = "a" * 40
HEAD_B = "b" * 40
HEAD_C = "c" * 40
URL = "https://github.com/jinwon-int/fleet-skills/pull/{}"
BRANCH = "skill-intake/nodea/alpha-claude-" + "a" * 12


def iso(offset_sec: float) -> str:
    return datetime.fromtimestamp(NOW + offset_sec, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ticker():
    """Distinct `_utc_now` values: spool file names have one-second resolution,
    so two notices from one test process in the same second would collide."""
    count = 0

    def tick() -> str:
        nonlocal count
        count += 1
        return iso(count)

    return tick


def open_pr(number: str, head: str, age_sec: float) -> dict:
    return {"number": number, "url": URL.format(number), "branch": BRANCH, "head": head, "created_at": NOW - age_sec}


class Workspace:
    def __init__(self, temp: str, **config) -> None:
        root = Path(temp)
        self.state = root / "skill-promotion"
        self.state.mkdir(mode=0o700)
        self.spool = root / "spool"
        self.config = types.SimpleNamespace(
            promotion_state_dir=self.state, push_spool=self.spool, node="nodea",
            repo="jinwon-int/fleet-skills", **config,
        )

    def seed(self, rows: list[dict]) -> None:
        ledger = self.state / "ledger.jsonl"
        ledger.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        ledger.chmod(0o600)

    def ledger(self) -> list[dict]:
        path = self.state / "ledger.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def notices(self, event: str) -> list[dict]:
        if not self.spool.is_dir():
            return []
        out = []
        for path in sorted(self.spool.glob("*.json")):
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("event") == event:
                out.append(record)
        return out


class SwitchSummary(unittest.TestCase):
    def test_reports_effective_switches(self) -> None:
        config = types.SimpleNamespace(
            dispatch_enabled=False, revise_enabled=True, auto_approve_mode="true",
            approve_cmd=(), approve_cmd_present=False, approve_ssh_target="",
        )
        self.assertEqual(
            promotion._switch_summary(config),
            {"dispatch": False, "revise": True, "auto_approve": "true", "auto_approve_blocker": "approve_cmd_missing"},
        )

    def test_auto_approve_off_has_no_blocker(self) -> None:
        config = types.SimpleNamespace(dispatch_enabled=True, revise_enabled=True, auto_approve_mode="off")
        self.assertIsNone(promotion._switch_summary(config)["auto_approve_blocker"])

    def test_publisher_off_collect_result_carries_switches(self) -> None:
        with TemporaryDirectory() as temp:
            ws = Workspace(
                temp, publisher_enabled=False, autonomy="active", dispatch_enabled=False,
                revise_enabled=False, auto_approve_mode="off",
            )
            result = promotion._collect(ws.config, dry_run=True)
        self.assertFalse(result["publisher_enabled"])
        self.assertEqual(result["switches"]["dispatch"], False)
        self.assertEqual(result["switches"]["revise"], False)


class PublisherOffNotice(unittest.TestCase):
    def test_recent_publisher_notifies_once_per_day(self) -> None:
        with TemporaryDirectory() as temp, patch.object(promotion, "_utc_now", side_effect=ticker()):
            ws = Workspace(temp, publisher_enabled=False)
            ws.seed([{"ts": iso(-5 * DAY), "outcome": "pr-opened", "transport_id": "x"}])
            self.assertTrue(promotion._notify_publisher_off(ws.config, dry_run=False, now=NOW))
            self.assertFalse(promotion._notify_publisher_off(ws.config, dry_run=False, now=NOW + HOUR))
            self.assertTrue(promotion._notify_publisher_off(ws.config, dry_run=False, now=NOW + DAY))
            notices = ws.notices("SkillPublisherOff")
            self.assertEqual(len(notices), 2)
            self.assertIn("skill-promotion.publisher", notices[0]["text"])
            kinds = [row.get("kind") for row in ws.ledger()]
            self.assertEqual(kinds.count("publisher-off-notice"), 2)

    def test_ordinary_node_is_silent(self) -> None:
        with TemporaryDirectory() as temp:
            ws = Workspace(temp, publisher_enabled=False)
            ws.seed([{"ts": iso(-1 * DAY), "kind": "staged", "name": "alpha"}])
            self.assertFalse(promotion._notify_publisher_off(ws.config, dry_run=False, now=NOW))
            self.assertEqual(ws.notices("SkillPublisherOff"), [])

    def test_old_history_and_dry_run_are_silent(self) -> None:
        with TemporaryDirectory() as temp:
            ws = Workspace(temp, publisher_enabled=False)
            ws.seed([{"ts": iso(-40 * DAY), "kind": "a2a-dispatch", "head_sha": HEAD_A}])
            self.assertFalse(promotion._notify_publisher_off(ws.config, dry_run=False, now=NOW))
            ws.seed([{"ts": iso(-1 * DAY), "kind": "a2a-dispatch", "head_sha": HEAD_A}])
            self.assertFalse(promotion._notify_publisher_off(ws.config, dry_run=True, now=NOW))
            self.assertEqual(ws.notices("SkillPublisherOff"), [])


class DispatchOffNotice(unittest.TestCase):
    def run_sweep(self, ws: Workspace, prs: list[dict], *, dry_run: bool = False, now: float = NOW) -> list:
        with patch.object(promotion, "_open_intake_prs", return_value=prs):
            return promotion._sweep_missing_dispatch(ws.config, dry_run=dry_run, now=now)

    def test_one_notice_per_owed_set(self) -> None:
        with TemporaryDirectory() as temp, patch.object(promotion, "_utc_now", side_effect=ticker()):
            ws = Workspace(temp, publisher_enabled=True, dispatch_enabled=False)
            ws.seed([{"ts": iso(-3 * HOUR), "outcome": "pr-opened", "transport_id": "x"}])
            prs = [open_pr("859", HEAD_B, 3 * HOUR), open_pr("858", HEAD_A, 3 * HOUR)]
            self.assertEqual(self.run_sweep(ws, prs), [])
            self.assertEqual(self.run_sweep(ws, prs, now=NOW + 900), [])
            notices = ws.notices("SkillIntakeDispatchOff")
            self.assertEqual(len(notices), 1)
            self.assertIn("#858, #859", notices[0]["text"])
            self.assertIn("skill-promotion.dispatch", notices[0]["text"])
            self.run_sweep(ws, [*prs, open_pr("860", HEAD_C, 2 * HOUR)], now=NOW + 1800)
            self.assertEqual(len(ws.notices("SkillIntakeDispatchOff")), 2)
            self.assertEqual(
                [row.get("prs") for row in ws.ledger() if row.get("kind") == "dispatch-off-notice"],
                ["858,859", "858,859,860"],
            )

    def test_dispatched_young_or_dry_run_is_silent(self) -> None:
        with TemporaryDirectory() as temp:
            ws = Workspace(temp, publisher_enabled=True, dispatch_enabled=False)
            ws.seed([{"ts": iso(-2 * HOUR), "kind": "a2a-dispatch", "head_sha": HEAD_A, "dispatched_task": "t"}])
            self.run_sweep(ws, [open_pr("858", HEAD_A, 3 * HOUR), open_pr("861", HEAD_B, 60)])
            self.run_sweep(ws, [open_pr("862", HEAD_C, 3 * HOUR)], dry_run=True)
            self.assertEqual(ws.notices("SkillIntakeDispatchOff"), [])

    def test_dispatch_on_never_notices(self) -> None:
        with TemporaryDirectory() as temp:
            ws = Workspace(temp, publisher_enabled=True, dispatch_enabled=False)
            ws.config.dispatch_enabled = True
            with patch.object(promotion, "_missing_dispatch_prs", return_value=[]), \
                    patch.object(promotion, "_open_intake_prs", return_value=[]):
                promotion._sweep_missing_dispatch(ws.config, dry_run=False, now=NOW)
            self.assertEqual(ws.notices("SkillIntakeDispatchOff"), [])


class AutoApproveFailureNotice(unittest.TestCase):
    def attempt(self, ws: Workspace, *, relay_code: str | None = "approve_exit_65", blocker: str | None = None) -> dict:
        with patch.object(promotion, "_auto_approve_blocker", return_value=blocker), \
                patch.object(promotion, "_autoapprove_scan", return_value=[]), \
                patch.object(promotion, "_run_relay_approval", return_value=relay_code):
            return promotion._promote_autoapprove(
                ws.config, {"pr": "864"}, {"headRefOid": HEAD_A}, mode="true", was_draft=False
            )

    def test_first_failure_per_code_is_flagged(self) -> None:
        with TemporaryDirectory() as temp:
            ws = Workspace(temp, approve_profile="seoseo-ai")
            first = self.attempt(ws)
            second = self.attempt(ws)
            self.assertEqual(first["outcome"], "approve-failed")
            self.assertTrue(first["notify_failure"])
            self.assertFalse(second["notify_failure"])
            self.assertNotIn("new", first)
            other = self.attempt(ws, relay_code="approve_exit_66")
            self.assertTrue(other["notify_failure"])

    def test_missing_configuration_is_flagged_once(self) -> None:
        with TemporaryDirectory() as temp:
            ws = Workspace(temp, approve_profile="seoseo-ai")
            first = self.attempt(ws, blocker="approve_ssh_target_unset")
            second = self.attempt(ws, blocker="approve_ssh_target_unset")
            self.assertEqual(first["outcome"], "approve-not-configured")
            self.assertTrue(first["notify_failure"])
            self.assertFalse(second["notify_failure"])
            rows = [row for row in ws.ledger() if row.get("mode") == "not-configured"]
            self.assertEqual(len(rows), 1)

    def test_failure_notice_is_spooled(self) -> None:
        with TemporaryDirectory() as temp:
            ws = Workspace(temp)
            promotion._notify_promote_autoapprove(
                ws.config, {"approved": [], "dry-run": [], "failed": ["864:approve_exit_65"]}
            )
            notices = ws.notices("SkillPromoteAutoApproveFailed")
            self.assertEqual(len(notices), 1)
            self.assertIn("#864 approve_exit_65", notices[0]["text"])
            self.assertEqual(ws.notices("SkillPromoteAutoApprove"), [])

    def test_failure_feeds_notify_list(self) -> None:
        notify = {"approved": [], "dry-run": [], "failed": []}
        payload = {"headRefOid": HEAD_A, "isDraft": False}
        approval = {"outcome": "approve-failed", "pr": "864", "code": "approve_exit_65", "notify_failure": True}
        config = types.SimpleNamespace(repo="jinwon-int/fleet-skills")
        with patch.object(promotion, "_promote_autoapprove", return_value=approval), \
                patch.object(promotion, "_run", side_effect=promotion.PromotionError("merge_blocked")):
            promotion._approve_and_merge_promote_pr(
                config, {"pr": "864"}, payload, mode="true", notify=notify, require_approval=False
            )
        self.assertEqual(notify["failed"], ["864:approve_exit_65"])
        self.assertEqual(notify["approved"], [])


if __name__ == "__main__":
    unittest.main()
