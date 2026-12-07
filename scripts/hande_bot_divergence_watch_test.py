#!/usr/bin/env python3
"""Tests for hande_bot_divergence_watch.py (family-messenger#942 B1/C1)."""
from __future__ import annotations

import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


watch = _load("hande_bot_divergence_watch", HERE / "hande_bot_divergence_watch.py")
outbox = _load("fleet_alerts_outbox", HERE / "fleet-alerts" / "fleet_alerts_outbox.py")


def health(*rooms: tuple[str, dict | None]) -> dict:
    return {"version": 1, "rooms": [{"room": name, "joined": True, "relay_diverged": div} for name, div in rooms]}


class WatchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.health = self.tmp / "rooms" / "health.json"
        self.health.parent.mkdir()
        self.state = self.tmp / "state" / "state.json"
        self.spool = self.tmp / "spool"

    def write_health(self, data: object) -> None:
        self.health.write_text(json.dumps(data) if not isinstance(data, str) else data, encoding="utf-8")

    def tick(self, *paths: Path, dry_run: bool = False) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        rc = watch.run(list(paths) or [self.health], self.state, self.spool, "node-a", dry_run, out=out, err=err)
        return rc, out.getvalue(), err.getvalue()

    def records(self) -> list[dict]:
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(self.spool.glob("*.json"))] if self.spool.exists() else []

    def test_no_health_file_is_quiet(self) -> None:
        rc, out, err = self.tick()
        self.assertEqual(rc, 0)
        self.assertEqual(self.records(), [])
        self.assertFalse(self.state.exists())
        self.assertEqual(err, "")

    def test_a_divergence_pages_once_at_action_and_clears_at_info(self) -> None:
        div = {"reason": "undecryptable_run", "relay_epoch": 3, "local_epoch": 3}
        self.write_health(health(("family", div), ("work", None)))
        self.assertEqual(self.tick()[0], 0)
        recs = self.records()
        self.assertEqual(len(recs), 1)
        rec = recs[0]
        self.assertEqual(rec["tier"], "action")
        self.assertEqual(rec["event"], "HandeRelayDiverged")
        self.assertEqual(rec["node"], "node-a")
        key = "relay_diverged:family:undecryptable_run:3"
        display, opens, resolves = outbox.extract_conditions(rec["text"])
        self.assertEqual((opens, resolves), ([key], []))
        self.assertIn("`family`", display)
        self.assertIn("undecryptable_run", display)
        # Persisting divergence: no second page.
        self.tick()
        self.tick()
        self.assertEqual(len(self.records()), 1)
        # Back in step: one info record that resolves the same key.
        self.write_health(health(("family", None), ("work", None)))
        self.tick()
        recs = self.records()
        self.assertEqual(len(recs), 2)
        cleared = [r for r in recs if r["tier"] == "info"]
        self.assertEqual(len(cleared), 1)
        self.assertEqual(outbox.extract_conditions(cleared[0]["text"])[1:], ([], [key]))
        self.assertEqual(json.loads(self.state.read_text())["open"], {})
        for path in self.spool.glob("*.json"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_a_new_reason_or_epoch_resolves_the_old_key_and_opens_a_new_one(self) -> None:
        self.write_health(health(("family", {"reason": "epoch_regressed", "relay_epoch": 2, "local_epoch": 3})))
        self.tick()
        self.write_health(health(("family", {"reason": "undecryptable_run", "relay_epoch": 3, "local_epoch": 3})))
        self.tick()
        recs = self.records()
        self.assertEqual(sorted(r["tier"] for r in recs), ["action", "action", "info"])
        opened = {k for r in recs for k in outbox.extract_conditions(r["text"])[1]}
        resolved = {k for r in recs for k in outbox.extract_conditions(r["text"])[2]}
        self.assertEqual(opened, {"relay_diverged:family:epoch_regressed:2", "relay_diverged:family:undecryptable_run:3"})
        self.assertEqual(resolved, {"relay_diverged:family:epoch_regressed:2"})

    def test_an_unreadable_health_file_never_resolves(self) -> None:
        self.write_health(health(("family", {"reason": "not_a_member", "relay_epoch": 1, "local_epoch": 1})))
        self.tick()
        self.write_health("{not json")
        rc, _, err = self.tick()
        self.assertEqual(rc, 0)
        self.assertIn("not JSON", err)
        self.assertEqual(len(self.records()), 1, "no resolve for what could not be seen")
        self.assertEqual(len(json.loads(self.state.read_text())["open"]), 1)

    def test_dry_run_writes_nothing(self) -> None:
        self.write_health(health(("family", {"reason": "epoch_regressed", "relay_epoch": 2, "local_epoch": 3})))
        rc, out, _ = self.tick(dry_run=True)
        self.assertEqual(rc, 0)
        self.assertIn("would page (action): relay_diverged:family:epoch_regressed:2", out)
        self.assertEqual(self.records(), [])
        self.assertFalse(self.state.exists())

    def test_several_bots_on_one_host_are_read_together(self) -> None:
        other = self.tmp / "other" / "health.json"
        other.parent.mkdir()
        self.write_health(health(("family", None)))
        other.write_text(json.dumps(health(("alerts", {"reason": "epoch_regressed", "relay_epoch": 5, "local_epoch": 6}))), encoding="utf-8")
        self.tick(self.health, other)
        recs = self.records()
        self.assertEqual(len(recs), 1)
        self.assertIn(str(other), recs[0]["text"])

    def test_keys_stay_receiver_safe_and_short(self) -> None:
        long_room = "a-very-long-room-name-that-would-be-masked"
        key = watch.condition_key(long_room, "undecryptable_run", 12)
        self.assertRegex(key, r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
        parts = key.split(":")
        self.assertEqual(len(parts[1]), 8)
        self.assertTrue(all(len(p) < 24 for p in parts))
        self.assertEqual(watch.condition_key("가족방", "x", None).split(":")[1], watch.key_part("가족방"))
        self.assertRegex(watch.condition_key("가족방", "x", None), r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

    def test_a_damaged_state_file_re_pages(self) -> None:
        self.write_health(health(("family", {"reason": "epoch_regressed", "relay_epoch": 2, "local_epoch": 3})))
        self.tick()
        self.state.write_text("garbage", encoding="utf-8")
        _, out, _ = self.tick()
        self.assertIn("paged (action): relay_diverged:family:epoch_regressed:2", out)
        self.assertEqual(list(json.loads(self.state.read_text())["open"]), ["relay_diverged:family:epoch_regressed:2"])


if __name__ == "__main__":
    unittest.main()
