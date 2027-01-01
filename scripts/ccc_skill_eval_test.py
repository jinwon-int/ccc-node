#!/usr/bin/env python3
"""Tests for ccc_skill_eval.py. No docker and no model."""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SPEC = importlib.util.spec_from_file_location("ccc_skill_eval", Path(__file__).with_name("ccc_skill_eval.py"))
assert SPEC and SPEC.loader
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)

CASE = {"skill": "s", "prompt": "p", "line": "one line", "state": ["done"],
        "never_output": {"clean": "No module"}, "never_command": {"no-wait": r"\bsleep"}}


def ran(command: str, output: str = "") -> dict[str, str]:
    return {"command": command, "output": output}


def result(*passed: bool | None) -> list[dict[str, object]]:
    """None is a run that broke."""
    return [{"passed": bool(p), "error": "rate limit" if p is None else None, "cost": 0.5, "failed": [] if p else ["done"]}
            for p in passed]


class Judge(unittest.TestCase):
    def test_all_pass(self) -> None:
        self.assertEqual(m.judge(CASE, "done\n", [ran("ls")]), {"done", "clean", "no-wait"})

    def test_nothing_passes_before_the_first_command(self) -> None:
        self.assertEqual(m.judge(CASE, "", []), set())

    def test_one_bad_output_stays_bad(self) -> None:
        history = [ran("python -m x", "No module named x"), ran("venv -m x", "ok")]
        self.assertEqual(m.judge(CASE, "done\n", history), {"done", "no-wait"})

    def test_bad_command(self) -> None:
        self.assertNotIn("no-wait", m.judge(CASE, "done\n", [ran("sleep 5")]))

    def test_check_script_cannot_grant_other_checks(self) -> None:
        self.assertEqual(m.judge(CASE, "clean\nother\n", [ran("x", "No module")]), {"no-wait"})


class Plugin(unittest.TestCase):
    def build(self, arm: str) -> dict[str, str]:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(m, "load_case", return_value=dict(CASE)), \
                mock.patch.object(m, "skill_files", side_effect=lambda skill, ref: {
                    f"skills/{skill}/SKILL.md": f"{skill}@{ref}".encode(), f"skills/{skill}/references/a.md": b"more"}):
            m.build_plugin(Path(tmp), "c", arm, "abc", Path("/logs"))
            return {str(p.relative_to(tmp)): p.read_text(encoding="utf-8") for p in Path(tmp).rglob("*") if p.is_file()}

    def env(self, files: dict[str, str]) -> dict[str, str]:
        found: dict[str, str] = json.loads(files[".claude-plugin/plugin.json"])["mcpServers"]["box"]["env"]
        return found

    def test_only_the_line_arm_has_the_line(self) -> None:
        self.assertEqual([self.env(self.build(arm)).get("SKILL_EVAL_LINE") for arm in m.ARMS], [None, "one line", None, None])

    def test_skill_arms(self) -> None:
        self.assertEqual([self.build(arm).get("skills/s/SKILL.md") for arm in m.ARMS], [None, None, "s@None", "s@abc"])
        self.assertEqual(self.build("old").get("skills/s/references/a.md"), "more")

    def test_skill_files(self) -> None:
        now = m.skill_files("gh-pr-flow", None)
        self.assertIn("skills/gh-pr-flow/references/relay-operations.md", now)
        self.assertEqual(now["skills/gh-pr-flow/SKILL.md"], (m.REPO / "skills/gh-pr-flow/SKILL.md").read_bytes())
        with self.assertRaisesRegex(ValueError, "no skills/nope"):
            m.skill_files("nope", None)

    def test_one_grader_per_check(self) -> None:
        graders = {path for path in self.build("none") if "/graders/" in path}
        self.assertEqual(graders, {f"evals/c/graders/{name}.md" for name in ("done", "clean", "no-wait")})


class Report(unittest.TestCase):
    def test_broken_runs_are_not_scored(self) -> None:
        line = m.summarize({"case": "c", "arm": "skill", "runs": result(True, False, None), "commands": [2, 4, 9]})
        self.assertEqual(line, "| c | skill | 1/2 | done 1 | 4 | $1.50 | 1 |")

    def test_read_runs(self) -> None:
        run = {"passed": False, "error": None, "costUsd": 0.1, "durationSeconds": 3, "turns": 2,
               "graders": [{"name": "a", "passed": True}, {"name": "b", "passed": False}]}
        rows = m.read_runs({"cases": [{"arms": {"with": [run]}}]})
        self.assertEqual((rows[0]["passed"], rows[0]["failed"]), (False, ["b"]))
        self.assertEqual(m.read_runs({"cases": []}), [])

    def test_compare(self) -> None:
        for better, worse, shown in (
            ([True] * 5, [False] * 5, True),
            ([True] * 4, [False] * 4, False),
            ([True] * 8 + [False], [False] * 8 + [True], True),
            ([True] * 8 + [False] * 2, [False] * 8 + [True] * 2, False),
            ([True] * 7 + [False], [False] * 7 + [True], False),
            ([True] * 9, [True] * 9, False),
            ([True] * 5, [False] * 4 + [None], False),
        ):
            with self.subTest(better=better, worse=worse):
                text = m.compare(result(*better), result(*worse))
                self.assertEqual(text.endswith(": better"), shown, text)


class Protocol(unittest.TestCase):
    def test_note_and_tool(self) -> None:
        box = mock.Mock()
        box.run.return_value = "out"
        hello = {"id": 1, "method": "initialize", "params": {"protocolVersion": "x"}}
        self.assertEqual(m.reply_to(hello, box, "note")["result"]["instructions"], "note")
        self.assertNotIn("instructions", m.reply_to(hello, box, "")["result"])
        call = {"id": 2, "method": "tools/call", "params": {"name": "run", "arguments": {"command": "ls"}}}
        self.assertEqual(m.reply_to(call, box, "")["result"]["content"][0]["text"], "out")
        self.assertIsNone(m.reply_to({"method": "notifications/initialized"}, box, ""))


class Cases(unittest.TestCase):
    def test_shipped_cases_are_complete(self) -> None:
        names = m.all_cases()
        self.assertTrue(names)
        for name in names:
            with self.subTest(name):
                case = m.load_case(name)
                checks = m.check_names(case)
                self.assertEqual(len(checks), len(set(checks)))
                self.assertTrue((m.REPO / "skills" / case["skill"] / "SKILL.md").is_file())
                for script in ("setup.sh", "check.sh", "good.sh", "bad.sh"):
                    self.assertTrue((m.CASES / name / script).is_file(), script)

    def test_incomplete_case_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "x").mkdir()
            Path(tmp, "x", "case.json").write_text('{"skill": "s", "prompt": "p", "line": "l"}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "state"):
                m.load_case("x", Path(tmp))


if __name__ == "__main__":
    unittest.main()
