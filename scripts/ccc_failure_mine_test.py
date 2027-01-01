#!/usr/bin/env python3
"""Hermetic tests for ccc_failure_mine.py (#2907): made-up session logs in a temporary home."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import ccc_failure_mine as mine

NOW = datetime(2026, 6, 20, 3, 0, tzinfo=timezone.utc)
WRONG = "python3 /x/tool.py show --repo org/secret-repo 12"
RIGHT = "python3 /x/tool.py show --repo org/secret-repo --issue 12"
REFUSED = "usage: tool.py [-h]\ntool.py: error: unrecognized arguments: 12"


class MineTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "projects"
        self.root.mkdir()
        self.serial = 0

    def log(self, session: str, calls: list, days_ago: float = 1, name: str = "") -> None:
        """calls: (command, failed, output) or (tool, command, failed, output)."""
        start = NOW - timedelta(days=days_ago)
        with open(self.root / f"{name or session}.jsonl", "a", encoding="utf-8") as out:
            for i, call in enumerate(calls):
                tool, command, failed, text = call if len(call) == 4 else ("Bash", *call)
                self.serial += 1
                stamp = (start + timedelta(seconds=i)).isoformat().replace("+00:00", "Z")
                for kind, block in (
                        ("assistant", {"type": "tool_use", "id": f"t{self.serial}", "name": tool, "input": {"command": command}}),
                        ("user", {"type": "tool_result", "tool_use_id": f"t{self.serial}", "is_error": failed, "content": text})):
                    out.write(json.dumps({"type": kind, "sessionId": session, "timestamp": stamp,
                                          "message": {"content": [block]}}) + "\n")
        os.utime(self.root / f"{name or session}.jsonl", (NOW.timestamp(), NOW.timestamp()))

    def report(self, node: str = "n1", days: int = 30) -> dict:
        return mine.node_report(self.root, node, days, NOW.timestamp())

    def packed(self, node: str = "n1") -> dict:
        return mine.read_reports([io.StringIO(mine.pack(self.report(node)))])[0]

    def test_failure_is_paired_with_the_call_that_worked(self) -> None:
        self.log("s1", [(WRONG, True, REFUSED), ("ls", False, ""), (RIGHT, False, "ok")])
        (row,) = self.report()["rows"]
        self.assertEqual((row["target"], row["fails"], row["paired"]), ("tool.py", 1, 1))
        self.assertEqual(row["changes"], {"+--issue": 1})

    def test_pair_stays_in_the_session_and_the_window(self) -> None:
        self.log("s1", [(WRONG, True, REFUSED), *[("ls", False, "")] * mine.PAIR_WINDOW, (RIGHT, False, "ok")])
        self.log("s2", [(WRONG, True, REFUSED)])
        self.log("s3", [(RIGHT, False, "ok")])
        self.assertEqual(self.report()["rows"][0]["paired"], 0)

    def test_another_session_in_the_same_log_is_not_a_pair(self) -> None:
        self.log("s1", [(WRONG, True, REFUSED)], name="mixed")
        self.log("s2", [(RIGHT, False, "ok")], name="mixed", days_ago=0.9)
        self.assertEqual(self.report()["rows"][0]["paired"], 0)

    def test_a_failed_retry_is_not_a_pair(self) -> None:
        self.log("s1", [(WRONG, True, REFUSED), (WRONG, True, REFUSED)])
        self.assertEqual(self.report()["rows"][0]["paired"], 0)

    def test_failure_without_error_text_is_only_counted(self) -> None:
        self.log("s1", [("grep -q x file", True, "Exit code 1")])
        report = self.report()
        self.assertEqual((report["rows"], report["counts"]["no_error_text"]), ([], 1))

    def test_error_hidden_by_exit_zero_is_found_but_not_in_a_log_reader(self) -> None:
        text = "bash: line 1: python: command not found\ndone"
        self.log("s1", [("python x.py; echo done", False, text), ("cat run.log", False, text)])
        (row,) = self.report()["rows"]
        self.assertEqual((row["target"], row["error"], row["fails"]), ("python", "python: command not found", 1))

    def test_error_names_its_command_among_several(self) -> None:
        self.assertEqual(mine.attribute("fatal: bad revision", ["gh pr view", "git log"]), "git log")
        self.assertEqual(mine.attribute("something: broke", ["gh pr view", "git log"]), mine.SEVERAL)

    def test_resumed_copy_is_counted_once(self) -> None:
        self.log("s1", [(WRONG, True, REFUSED)])
        copied = (self.root / "s1.jsonl").read_text(encoding="utf-8")
        (self.root / "s1-resumed.jsonl").write_text(copied, encoding="utf-8")
        os.utime(self.root / "s1-resumed.jsonl", (NOW.timestamp(), NOW.timestamp()))
        self.assertEqual(self.report()["rows"][0]["fails"], 1)

    def test_old_calls_and_broken_lines_are_skipped(self) -> None:
        self.log("s1", [(WRONG, True, REFUSED)], days_ago=40)
        with open(self.root / "s1.jsonl", "a", encoding="utf-8") as out:
            out.write('{"tool_use": broken\n["tool_use"]\n')
        os.utime(self.root / "s1.jsonl", (NOW.timestamp(), NOW.timestamp()))
        self.assertEqual(self.report()["rows"], [])

    def test_report_carries_no_values(self) -> None:
        bad = ("fatal: token=hunter2 'quoted-name' https://example.com/abc me@example.com /root/private/file "
               "deadbeef1234567 비밀 이야기 host nodename Bearer abc.def")
        self.log("s1", [(f"git push {bad}", True, bad), ("git push --force-with-lease=hunter2", False, "")])
        text = mine.pack(self.report())
        for secret in ("hunter2", "quoted-name", "example.com", "private", "deadbeef", "비밀", "nodename", "abc.def"):
            self.assertNotIn(secret, text)
        self.assertIn("+--force-with-lease", text)

    def test_pack_fits_and_says_what_it_dropped(self) -> None:
        for i in range(60):
            self.log("s1", [(f"prog{chr(97 + i % 26)}{chr(97 + i // 26)} x", True, f"error: {'word ' * 15}{chr(97 + i % 26)}{i // 26 * 'z'}")])
        line = mine.pack(self.report(), limit=3000)
        self.assertLessEqual(len(line), 3000)
        self.assertEqual(json.loads(line)["rows_dropped"] + len(json.loads(line)["rows"]), 60)

    def test_days_survive_packing(self) -> None:
        self.log("s1", [(WRONG, True, REFUSED)], days_ago=3)
        plain, packed = self.report(), self.packed()
        self.assertEqual(packed["rows"][0]["days"], plain["rows"][0]["days"])
        self.assertEqual(packed["uses"], plain["uses"])

    def fleet(self, nodes: int = 1, fixes: tuple = (), expect: tuple = ()) -> dict:
        return mine.fleet_report([self.packed(f"n{i}") for i in range(nodes)], list(fixes), list(expect))

    def test_threshold_needs_fails_and_sessions(self) -> None:
        self.log("s1", [(WRONG, True, REFUSED)] * 5)
        self.assertEqual(self.fleet()["candidates"], [])
        self.log("s2", [(WRONG, True, REFUSED)])
        (found,) = self.fleet()["candidates"]
        self.assertEqual((found["fails"], found["sessions"], found["look_at"]), (6, 2, "tool message or documented command"))

    def test_probes_and_ad_hoc_scripts_are_set_aside_but_counted(self) -> None:
        for session in ("s1", "s2"):
            self.log(session, [("ls /x", True, "ls: cannot access '/x': No such file or directory"),
                               ("python3 - <<'E'\nx\nE", True, "KeyError: 'a'")] * 2)
        report = self.fleet()
        self.assertEqual(report["candidates"], [])
        self.assertEqual(report["set_aside"], {"ad-hoc script errors": 1, "looked for a file that is not there": 1})

    def check(self, after_calls: list) -> dict:
        self.log("s1", [(WRONG, True, REFUSED), (RIGHT, False, "ok")] * 5, days_ago=15)
        self.log("s2", after_calls, days_ago=2)
        fix = {"id": "f", "target": "tool.py", "error": "unrecognized", "since": "2026-06-10", "where": "tool", "ref": "r"}
        return self.fleet(fixes=(fix,))["fixes"][0]

    def test_fix_states(self) -> None:
        for after, state in (([(RIGHT, False, "ok")] * 4, "too early"), ([(RIGHT, False, "ok")] * 10, "held"),
                             ([(WRONG, True, REFUSED)] + [(RIGHT, False, "ok")] * 9, "fewer"),
                             ([(WRONG, True, REFUSED)] * 5 + [(RIGHT, False, "ok")] * 5, "came back")):
            with self.subTest(state):
                for path in self.root.iterdir():
                    path.unlink()
                self.assertEqual(self.check(after)["state"], state)

    def test_fix_without_a_command_is_measured_against_all_calls(self) -> None:
        getcwd = "shell-init: error retrieving current directory: getcwd: cannot access parent directories: No such file"
        self.log("s1", [("git log; gh pr view", True, getcwd), ("true", False, "")] * 4, days_ago=15)
        self.log("s2", [("true", False, "")] * 8, days_ago=2)
        fix = {"id": "f", "target": "*", "error": "getcwd", "since": "2026-06-10", "where": "skill", "ref": "r"}
        (found,) = self.fleet(fixes=(fix,))["fixes"]
        self.assertEqual((found["before"], found["expected_after"], found["state"]), (4, 4.0, "held"))

    def test_missing_node_is_named_and_fails(self) -> None:
        self.log("s1", [(WRONG, True, REFUSED)])
        source = self.root.parent / "raw.txt"
        source.write_text("## n1 [성공]\n" + mine.pack(self.report()) + "\n## n2 [연결 실패]\n", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = mine.main(["fleet", str(source), "--expect", "n1,n2"])
        self.assertEqual(code, 1)
        self.assertIn("NOT READ: n2", out.getvalue())

    def test_same_node_twice_is_refused(self) -> None:
        self.log("s1", [(WRONG, True, REFUSED)])
        line = mine.pack(self.report())
        with self.assertRaisesRegex(ValueError, "two reports name the node"):
            mine.read_reports([io.StringIO(line + "\n" + line)])

    def test_node_command_reads_the_given_home_and_writes_nothing(self) -> None:
        self.log("s1", [(WRONG, True, REFUSED)])
        before = sorted((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in self.root.iterdir())
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"CLAUDE_HOME": str(self.root.parent)}), contextlib.redirect_stdout(out):
            self.assertEqual(mine.main(["node", "--json", "--node", "n1", "--days", "36500"]), 0)
        self.assertEqual(json.loads(out.getvalue())["rows"][0]["target"], "tool.py")
        self.assertEqual(before, sorted((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in self.root.iterdir()))

    def test_shipped_fixes_are_readable(self) -> None:
        fixes = mine.load_fixes(mine.DEFAULT_FIXES)
        self.assertEqual(len({f["id"] for f in fixes}), len(fixes))


if __name__ == "__main__":
    unittest.main()
