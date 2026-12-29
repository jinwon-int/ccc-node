#!/usr/bin/env python3
"""Hermetic tests for ccc_ci_fail.py (#3288): `gh` is a table of canned answers."""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from unittest import mock

import ccc_ci_fail as ci

REPO = "o/r"
PYTEST = "FAILED tests/test_a.py::test_x - AssertionError"


def stamp(second: int, text: str) -> str:
    return f"2026-12-30T00:00:{second:02d}.1234567Z {text}"


def step(name: str, conclusion: str, start: int, end: int) -> dict:
    return {
        "name": name,
        "conclusion": conclusion,
        "started_at": f"2026-12-30T00:00:{start:02d}Z",
        "completed_at": f"2026-12-30T00:00:{end:02d}Z",
    }


def job(number: int, conclusion: str = "failure", name: str = "tests") -> dict:
    steps = [step("Set up", "success", 0, 5), step("Run tests", conclusion, 10, 20), step("Clean", "success", 30, 31)]
    return {"id": number, "name": name, "conclusion": conclusion, "steps": steps}


def log(*lines: str) -> str:
    head = [stamp(1, "error: noise of an earlier step"), stamp(10, "##[group]Run make test"), stamp(10, "echo error: in the script"), stamp(10, "##[endgroup]")]
    tail = [stamp(20, "##[error]Process completed with exit code 1."), stamp(30, "error: noise of a later step")]
    return "\n".join(["\ufeff" + head[0], *head[1:], *(stamp(15, line) for line in lines), *tail])


class Gh:
    """Answers by path suffix; unknown calls fail the test."""

    def __init__(self, table: dict[str, object], *, refuse_colour: bool = False) -> None:
        self.table, self.refuse_colour, self.calls = table, refuse_colour, []

    def __call__(self, *args: str) -> tuple[int, str, str]:
        self.calls.append(args)
        key = "pr" if args[0] == "pr" else args[-1].split("repos/o/r/actions/")[1]
        answer = self.table[key]
        if isinstance(answer, tuple):
            return answer
        if isinstance(answer, str):
            if self.refuse_colour and "--allow-escape-sequences" not in args:
                return 1, "", "the response contains terminal escape sequences; pass --allow-escape-sequences"
            return 0, answer, ""
        return 0, json.dumps(answer), ""


def run_info(number: int, branch: str = "feat/x") -> dict:
    return {"id": number, "name": "ci", "head_branch": branch, "head_sha": "a" * 40, "run_attempt": 1, "workflow_id": 9, "status": "completed"}


def jobs(*rows: dict) -> dict:
    return {"total_count": len(rows), "jobs": list(rows)}


PAGE = "jobs?per_page=100&page=1"


class CiFailTest(unittest.TestCase):
    def call(self, gh: Gh, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.object(ci, "gh", gh), contextlib.redirect_stdout(out):
            code = ci.main([REPO, *argv])
        return code, out.getvalue()

    def table(self, *lines: str) -> dict[str, object]:
        return {"runs/1": run_info(1), f"runs/1/{PAGE}": jobs(job(11), job(12, "success")), "jobs/11/logs": log(*lines)}

    def test_reads_only_the_failed_step(self) -> None:
        code, out = self.call(Gh(self.table(PYTEST, "E   AssertionError: 1 != 2")), "--run", "1", "--history", "0")
        self.assertEqual(code, 0)
        self.assertIn("실패 작업: tests · 단계: Run tests", out)
        self.assertIn("실패 시험: tests/test_a.py::test_x", out)
        self.assertIn("오류: E   AssertionError: 1 != 2", out)
        self.assertNotIn("noise", out)
        self.assertNotIn("in the script", out)

    def test_shows_the_stop_point_without_a_test_name(self) -> None:
        code, out = self.call(Gh(self.table("\x1b[31mcontent process broke\x1b[0m")), "--run", "1", "--history", "0")
        self.assertEqual(code, 0)
        self.assertIn("| content process broke", out)
        self.assertNotIn("\x1b", out)

    def test_retries_when_gh_refuses_colour_codes(self) -> None:
        gh = Gh(self.table(PYTEST), refuse_colour=True)
        code, out = self.call(gh, "--run", "1", "--history", "0")
        self.assertEqual(code, 0)
        self.assertIn("test_x", out)

    def test_an_unreadable_or_empty_log_is_not_no_cause(self) -> None:
        for answer in ((1, "", "HTTP 410: Gone"), (0, "", "")):
            with self.subTest(answer=answer):
                table = self.table()
                table["jobs/11/logs"] = answer
                code, out = self.call(Gh(table), "--run", "1")
                self.assertEqual(code, 3)
                self.assertIn("로그를 읽지 못함", out)

    def test_a_run_that_cannot_be_read_exits_3(self) -> None:
        code, out = self.call(Gh({"runs/1": (1, "", "HTTP 404: Not Found")}), "--run", "1")
        self.assertEqual((code, "HTTP 404" in out), (3, True))

    def test_no_failed_job_exits_1(self) -> None:
        table = {"runs/1": run_info(1), f"runs/1/{PAGE}": jobs(job(11, "success"), job(12, "cancelled"))}
        code, out = self.call(Gh(table), "--run", "1")
        self.assertEqual(code, 1)
        self.assertIn("취소된 작업 1개", out)

    def test_compares_with_other_branches_but_not_with_itself(self) -> None:
        rows = [run_info(1), run_info(2, "other"), run_info(3, "gh-readonly-queue/main/pr-7-abc"), run_info(4, "gone")]
        table = self.table(PYTEST) | {
            "pr": {
                "headRefName": "feat/x",
                "statusCheckRollup": [
                    {"name": "tests", "conclusion": "FAILURE", "detailsUrl": "https://github.com/o/r/actions/runs/1/job/11"},
                    {"context": "outside", "state": "FAILURE"},
                    {"name": "slow", "conclusion": "", "detailsUrl": "https://github.com/o/r/actions/runs/5/job/1"},
                ],
            },
            "workflows/9/runs?status=failure&per_page=24": {"workflow_runs": rows},
            f"runs/2/{PAGE}": jobs(job(21)),
            "jobs/21/logs": log(PYTEST),
            f"runs/4/{PAGE}": (1, "", "HTTP 404"),
        }
        code, out = self.call(Gh(table), "--pr", "7")
        self.assertEqual(code, 0)
        self.assertIn("다른 브랜치에서도 실패: tests/test_a.py::test_x · 1/1건 (2), 1건은 읽지 못함", out)
        self.assertIn("Actions가 아닌 실패 검사: outside", out)
        self.assertIn("아직 끝나지 않은 검사 1개", out)

    def test_names_of_each_test_runner(self) -> None:
        cases = {
            PYTEST: "tests/test_a.py::test_x",
            "--- FAIL: TestWait (10.03s)": "TestWait",
            "\tSwipeUITests.testLate()": "SwipeUITests.testLate()",
            "test parse::empty ... FAILED": "parse::empty",
            "not ok 3 - parses a date": "parses a date",
            "FAIL: test_x (test_mod.Case)": "test_x (test_mod.Case",
        }
        for line, name in cases.items():
            with self.subTest(line=line):
                self.assertEqual(ci.test_names([line]), [name])

    def test_only_reads(self) -> None:
        gh = Gh(self.table(PYTEST))
        self.call(gh, "--run", "1", "--history", "0")
        for args in gh.calls:
            self.assertEqual(args[0], "api")
            self.assertFalse({"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input"} & set(args))

    def test_rejects_bad_arguments(self) -> None:
        for argv in (["bad repo", "--run", "1"], [REPO, "--run", "x"], [REPO]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                ci.main(argv)
            self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
