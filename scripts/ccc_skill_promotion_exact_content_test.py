#!/usr/bin/env python3
"""Promotion stages exactly the reviewed files, and only once their receipt
gate is `success`.

Runs `_promote_stage` / `_promote_stage_batch` against a real local git remote
so the fetched commit, its file list and the recomputed hash are all genuine;
only the GitHub status call is answered by the test.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import types
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "promotion_exact_content_test", Path(__file__).with_name("ccc-skill-promotion.py")
)
promotion = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = promotion
SPEC.loader.exec_module(promotion)

NAME = "demo-skill"
BRANCH = "skill-intake/node-a/demo"
SKILL = f"---\nname: {NAME}\ndescription: Use when checking a demo change.\n---\n# {NAME}\n\nStep one.\nStep two.\n".encode()
FILES = {"SKILL.md": SKILL, "references/notes.md": b"notes\n", "scripts/run.sh": b"echo ok\n"}


def git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd, env=env, check=True, capture_output=True, text=True,
    ).stdout.strip()


class ExactContentTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.origin = Path(temporary.name) / "origin"
        self.work = Path(temporary.name) / "work"
        self.origin.mkdir()
        git(self.origin, "init", "--quiet", "--initial-branch=main")
        (self.origin / "README.md").write_text("base\n", encoding="utf-8")
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "--quiet", "-m", "base")
        git(self.origin.parent, "clone", "--quiet", str(self.origin), str(self.work))
        self.tree = promotion._files_tree_sha256(FILES)
        self.item = {
            "pr": "140", "name": NAME, "node": "node-a", "provider": "claude",
            "tree_sha256": self.tree, "branch": BRANCH, "approved_at": "2026-12-01T00:00:00Z",
        }
        git(self.origin, "switch", "--quiet", "-c", BRANCH)
        self.commit(FILES)

    def commit(self, files: dict[str, bytes]) -> None:
        root = self.origin / f"intake/node-a/claude/{NAME}-{self.tree[:12]}/skill"
        for relative, content in files.items():
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            (root / relative).write_bytes(content)
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "--quiet", "-m", "intake")

    @property
    def head(self) -> str:
        return git(self.origin, "rev-parse", BRANCH)

    def stage(self) -> tuple[Path, str]:
        return promotion._promote_stage(self.work, self.item, audience="shared")

    def assert_nothing_staged(self) -> None:
        self.assertFalse((self.work / "approved" / "shared" / NAME).exists())

    def batch(self, statuses: object) -> tuple[list, list, list, list[str]]:
        """Stage a one-item batch; `statuses` answers the GitHub status call."""
        staged: list = []
        errors: list = []
        waiting: list = []
        asked: list[str] = []
        real_run = promotion._run

        def run(args, **kwargs):
            if args[:2] == ["gh", "api"]:
                asked.append(args[2])
                if isinstance(statuses, Exception):
                    raise statuses
                return types.SimpleNamespace(stdout=json.dumps(statuses).encode())
            return real_run(args, **kwargs)

        config = types.SimpleNamespace(repo="example/skills")
        with patch.object(promotion, "_run", side_effect=run):
            promotion._promote_stage_batch(
                config, [], self.work, [self.item], [], generalize=False,
                staged=staged, errors=errors, held=[], waiting=waiting)
        return staged, errors, waiting, asked

    # --- tree hash ---------------------------------------------------------

    def test_reviewed_files_stage_unchanged(self) -> None:
        target, primary = self.stage()
        self.assertEqual(primary.encode(), SKILL)
        copied = {
            path.relative_to(target).as_posix(): path.read_bytes()
            for path in target.rglob("*") if path.is_file() and path.name != "approval.json"
        }
        self.assertEqual(copied, FILES)
        approval = json.loads((target / "approval.json").read_text(encoding="utf-8"))
        self.assertEqual(approval["source_tree_sha256"], promotion._files_tree_sha256(copied))

    def test_any_difference_from_the_reviewed_tree_stops_before_writing(self) -> None:
        for change in (
            {"SKILL.md": SKILL + b"one more line\n"},
            {"scripts/run.sh": b"echo changed\n"},
            {"references/extra.md": b"extra\n"},
        ):
            with self.subTest(change=sorted(change)):
                self.commit({**FILES, **change})
                with self.assertRaises(promotion.PromotionError) as caught:
                    self.stage()
                self.assertEqual(caught.exception.code, "promote_tree_mismatch")
                self.assert_nothing_staged()

    def test_a_mismatch_is_reported_per_candidate(self) -> None:
        self.commit({**FILES, "SKILL.md": SKILL + b"x\n"})
        staged, errors, waiting, asked = self.batch({"statuses": []})
        self.assertEqual((staged, waiting, asked), ([], [], []))
        self.assertEqual(errors, [{"pr": "140", "name": NAME, "code": "promote_tree_mismatch"}])

    # --- receipt gate --------------------------------------------------------

    def test_success_on_the_fetched_commit_stages(self) -> None:
        staged, errors, waiting, asked = self.batch(
            {"statuses": [{"context": "other", "state": "failure"},
                          {"context": "a2a/receipts", "state": "success"}]})
        self.assertEqual([row["pr"] for row in staged], ["140"])
        self.assertEqual((errors, waiting), ([], []))
        self.assertEqual(asked, [f"repos/example/skills/commits/{self.head}/status?per_page=100"])

    def test_an_unreported_gate_waits_for_the_next_run(self) -> None:
        for statuses, code in (
            ([], "receipt_gate_missing"),
            ([{"context": "a2a/receipts", "state": "pending"}], "receipt_gate_pending"),
        ):
            with self.subTest(code=code):
                staged, errors, waiting, _ = self.batch({"statuses": statuses})
                self.assertEqual((staged, errors), ([], []))
                self.assertEqual(waiting, [{"pr": "140", "name": NAME, "code": code}])
                self.assert_nothing_staged()

    def test_a_closed_or_unreadable_gate_is_an_error(self) -> None:
        for statuses, code in (
            ({"statuses": [{"context": "a2a/receipts", "state": "failure"}]}, "receipt_gate_closed"),
            ({"statuses": [{"context": "a2a/receipts", "state": "error"}]}, "receipt_gate_closed"),
            ({"message": "no"}, "receipt_gate_unreadable"),
            (promotion.PromotionError("command_failed"), "receipt_gate_unreadable"),
        ):
            with self.subTest(statuses=str(statuses)):
                staged, errors, waiting, _ = self.batch(statuses)
                self.assertEqual((staged, waiting), ([], []))
                self.assertEqual(errors, [{"pr": "140", "name": NAME, "code": code}])
                self.assert_nothing_staged()


if __name__ == "__main__":
    unittest.main()
