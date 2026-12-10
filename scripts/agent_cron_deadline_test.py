#!/usr/bin/env python3
"""Task deadline, tracking issue and end report (#3102 stage 1).

A one-off watch script with a 2026-12-08 deadline removed its own schedule on
time, but never wrote the end report it had promised on its tracking issue; on
2026-12-10 the fleet deadline scanner reported the issue as past its deadline
with no verdict. agent-cron now owns that end: a task declares `deadline`,
`trackingIssue` and `onEnd`, and the first scheduler tick after the deadline
disables the task and posts one end-report comment.

Black box on purpose: every tick is a real `agent_cron.py scheduler --execute`
against a store in a temp dir, with a fake `gh` that records its argv and
stdin. Nothing here touches the real state dir, the real owner spool or GitHub.

Run standalone: python3 scripts/agent_cron_deadline_test.py
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import agent_cron  # noqa: E402
import timed_test_deadline_scan as scanner  # noqa: E402

CLI = HERE / "agent_cron.py"
TASK_ID = "mail-watch"
ISSUE = "example-org/example-repo#12"
DEADLINE = "2026-12-08T23:59:00+09:00"  # 14:59 UTC
PROMPT = "PROMPT-TEXT-THAT-MUST-NOT-LEAVE-THE-NODE"
PAYLOAD_OUTPUT = "PAYLOAD-OUTPUT-THAT-MUST-NOT-LEAVE-THE-NODE"
# The tracking issue may be public: the node name must never reach the comment.
# Distinctive on purpose, so a leak cannot hide inside another word.
NODE = "zq7-distinct-node-name"
ORIGIN = hashlib.sha256(NODE.encode("utf-8")).hexdigest()[:12]

# Records every call; `mode` decides the outcome:
#   ok              list + post both work
#   fail            every call exits 1 (stderr carries a token-shaped string)
#   post-then-fail  the comment is stored but gh still exits 1 — a request
#                   that arrived although the client saw a failure
FAKE_GH = r'''#!{python}
import json, os, sys
root = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
stdin = sys.stdin.read()
with open(os.path.join(root, "calls.jsonl"), "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": args, "stdin": stdin}}, ensure_ascii=False) + "\n")
mode = open(os.path.join(root, "mode"), encoding="utf-8").read().strip()
comments = os.path.join(root, "comments.txt")
if mode == "fail":
    sys.stderr.write("HTTP 401: Bad credentials token=ghp_" + "Z" * 36 + "\n")
    sys.exit(1)
if args[:2] == ["api", "--paginate"]:
    if os.path.exists(comments):
        sys.stdout.write(open(comments, encoding="utf-8").read())
    sys.exit(0)
if args[:2] == ["issue", "comment"]:
    with open(comments, "a", encoding="utf-8") as fh:
        fh.write(stdin)
    sys.exit(1 if mode == "post-then-fail" else 0)
sys.exit(2)
'''


def utc(text: str) -> str:
    return text + "Z"


class DeadlineHarness(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent-cron-deadline-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = self.tmp / "state" / "agent-cron" / "tasks.json"
        self.store.parent.mkdir(parents=True)
        self.spool = self.tmp / "spool"
        self.ran = self.tmp / "payload-ran.log"
        self.gh_dir = self.tmp / "fake-gh"
        self.gh_dir.mkdir()
        self.gh = self.gh_dir / "gh"
        self.gh.write_text(FAKE_GH.format(python=sys.executable), encoding="utf-8")
        self.gh.chmod(0o700)
        self.gh_mode("ok")
        self.env = {
            "HOME": str(self.tmp),
            "PATH": os.environ.get("PATH", ""),
            "CCC_AGENT_CRON_STORE": str(self.store),
            "CCC_PUSH_SPOOL": str(self.spool),
            "CCC_AGENT_CRON_FULL_OUTPUT_DIR": str(self.tmp / "full-output"),
            "CCC_AGENT_CRON_GH_BIN": str(self.gh),
            "CCC_NODE": NODE,
            # No test here runs a prompt task; if one ever did, it must not
            # reach a real headless runner.
            "CCC_HEADLESS_CMD": f"{sys.executable} -c pass",
        }

    # -- helpers -----------------------------------------------------------

    def payload_argv(self) -> list[str]:
        code = (
            "import sys; open(sys.argv[1], 'a').write('ran\\n'); "
            f"print('{PAYLOAD_OUTPUT}')"
        )
        return [sys.executable, "-c", code, str(self.ran)]

    def task(self, **overrides: object) -> dict[str, object]:
        task: dict[str, object] = {
            "id": TASK_ID,
            "schedule": "* * * * *",
            "prompt": PROMPT,
            "enabled": True,
            "notify": "none",
            "notBefore": "2026-12-08T14:00:00Z",
            "payload": {"kind": "command", "argv": self.payload_argv(), "timeoutSec": 60},
            "deadline": DEADLINE,
            "trackingIssue": ISSUE,
            "onEnd": "report",
        }
        task.update(overrides)
        return {key: value for key, value in task.items() if value is not None}

    def write_store(self, *tasks: dict[str, object]) -> None:
        self.store.write_text(
            json.dumps({"version": 1, "tasks": list(tasks)}, ensure_ascii=False), encoding="utf-8")

    def stored(self, task_id: str = TASK_ID) -> dict[str, object]:
        doc = json.loads(self.store.read_text(encoding="utf-8"))
        return next(task for task in doc["tasks"] if task["id"] == task_id)

    def cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(CLI), *args], env=self.env, text=True,
            capture_output=True, check=False, timeout=120)

    def cli_json(self, *args: str) -> dict[str, object]:
        done = self.cli(*args)
        try:
            return json.loads(done.stdout)
        except ValueError:
            self.fail(f"not JSON (rc={done.returncode}): {done.stdout!r} {done.stderr!r}")

    def tick(self, at: str) -> dict[str, object]:
        return self.cli_json("scheduler", "--execute", "--at", utc(at), "--json")

    def gh_mode(self, mode: str) -> None:
        (self.gh_dir / "mode").write_text(mode, encoding="utf-8")

    def gh_calls(self) -> list[dict[str, object]]:
        path = self.gh_dir / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def posts(self) -> list[dict[str, object]]:
        return [call for call in self.gh_calls() if call["argv"][:2] == ["issue", "comment"]]

    def payload_runs(self) -> int:
        return len(self.ran.read_text().splitlines()) if self.ran.exists() else 0

    def alarms(self) -> list[dict[str, object]]:
        return [json.loads(path.read_text(encoding="utf-8"))
                for path in sorted(self.spool.glob("*-alarm.json"))]


class DeadlineEndTests(DeadlineHarness):
    def test_before_the_deadline_the_task_runs_normally(self) -> None:
        self.write_store(self.task())
        result = self.tick("2026-12-08T14:55:00")
        self.assertEqual(self.payload_runs(), 1)
        self.assertEqual(result["deadlineEnd"]["state"], "none")
        # `at == deadline` is not past it yet.
        self.tick("2026-12-08T14:59:00")
        self.assertEqual(self.payload_runs(), 2)
        task = self.stored()
        self.assertTrue(task["enabled"])
        self.assertNotIn("endedAt", task)
        self.assertEqual(self.gh_calls(), [])

    def test_after_the_deadline_the_task_is_disabled_and_reported_once(self) -> None:
        self.write_store(self.task())
        self.tick("2026-12-08T14:55:00")
        self.tick("2026-12-08T14:56:00")
        result = self.tick("2026-12-08T15:00:00")

        self.assertEqual(self.payload_runs(), 2, "the payload must not run past the deadline")
        self.assertEqual(result["executedActions"], 0)
        self.assertEqual(
            [(a["action"], a["reason"]) for a in self.cli_json(
                "scheduler", "--dry-run", "--at", "2026-12-08T15:00:00Z", "--json")["actions"]],
            [("skip", "disabled")])
        end = result["deadlineEnd"]
        self.assertEqual(end["ended"], [TASK_ID])
        self.assertEqual(end["reports"][0]["state"], "posted")
        task = self.stored()
        self.assertFalse(task["enabled"])
        self.assertEqual(task["endedAt"], "2026-12-08T15:00:00Z")
        self.assertEqual(task["endReportedAt"], "2026-12-08T15:00:00Z")
        self.assertEqual(task["endReportAttempts"], 1)

        calls = self.gh_calls()
        self.assertEqual(
            [call["argv"] for call in calls],
            [["api", "--paginate", "repos/example-org/example-repo/issues/12/comments",
              "--jq", ".[].body"],
             ["issue", "comment", "12", "--repo", "example-org/example-repo", "--body-file", "-"]])
        self.assertEqual(len(self.posts()), 1)

        # A second tick — and a third, hours later — posts nothing.
        before = self.store.read_text(encoding="utf-8")
        self.assertEqual(self.tick("2026-12-08T15:01:00")["deadlineEnd"]["reports"], [])
        self.tick("2026-12-09T03:00:00")
        self.assertEqual(len(self.gh_calls()), 2)
        self.assertEqual(self.store.read_text(encoding="utf-8"), before)
        self.assertEqual(self.payload_runs(), 2)

    def test_report_body_is_counts_ids_and_timestamps_only(self) -> None:
        self.write_store(self.task())
        self.tick("2026-12-08T14:55:00")
        self.tick("2026-12-08T14:56:00")
        self.tick("2026-12-08T15:00:00")
        (post,) = self.posts()
        body = post["stdin"]
        lines = body.splitlines()
        self.assertEqual(
            lines[0], f"## 감시 종료 보고 — {TASK_ID} (실제 종료 2026-12-09 00:00 KST)")
        self.assertIn("종료 보고", lines[0])
        for expected in (
            "- 선언 기한: 2026-12-08 23:59 KST",
            "- 실제 종료: 2026-12-09 00:00 KST",
            "- 실행 횟수: 2회",
            "- 성공 / 실패: 2회 / 0회",
            "- 마지막 실행: 2026-12-08 23:56 KST",
        ):
            self.assertIn(expected, lines)
        self.assertEqual(
            lines[-1],
            f"<!-- agent-cron:end-report task={TASK_ID} origin={ORIGIN} "
            "deadline=2026-12-08T14:59:00Z -->")
        # Nothing of what the task was told to do, how, or what it printed —
        # neither in the comment nor on gh's command line.
        sent = body + json.dumps([call["argv"] for call in self.gh_calls()])
        for forbidden in (PROMPT, PAYLOAD_OUTPUT, str(self.ran), sys.executable,
                          "import sys", str(self.tmp), NODE, "노드"):
            self.assertNotIn(forbidden, sent)

    def test_failed_post_keeps_the_task_disabled_and_retries_with_backoff(self) -> None:
        self.write_store(self.task())
        self.gh_mode("fail")
        result = self.tick("2026-12-08T15:00:00")
        report = result["deadlineEnd"]["reports"][0]
        self.assertEqual((report["state"], report["errorClass"], report["attempt"]),
                         ("pending", "gh-failed", 1))
        self.assertNotIn("ghp_", json.dumps(result), "gh stderr must be redacted")
        task = self.stored()
        self.assertFalse(task["enabled"])
        self.assertEqual(task["endedAt"], "2026-12-08T15:00:00Z")
        self.assertNotIn("endReportedAt", task)
        self.assertEqual(task["endReportAttempts"], 1)
        self.assertEqual(self.payload_runs(), 0)
        self.assertEqual(self.posts(), [])

        # Not yet: the second attempt waits five minutes, even with gh fixed.
        self.gh_mode("ok")
        dry = ("scheduler", "--dry-run", "--json", "--at")
        self.assertEqual(self.cli_json(*dry, "2026-12-08T15:04:00Z")["deadlineEnd"],
                         {"wouldEnd": [], "wouldReport": [], "deferred": []})
        self.assertEqual(self.cli_json(*dry, "2026-12-08T15:05:00Z")["deadlineEnd"],
                         {"wouldEnd": [], "wouldReport": [TASK_ID], "deferred": []})
        self.tick("2026-12-08T15:04:00")
        self.assertEqual(len(self.gh_calls()), 1)
        self.assertEqual(self.stored()["endReportAttempts"], 1)

        result = self.tick("2026-12-08T15:05:00")
        self.assertEqual(result["deadlineEnd"]["reports"][0]["state"], "posted")
        task = self.stored()
        self.assertFalse(task["enabled"])
        self.assertEqual(task["endedAt"], "2026-12-08T15:00:00Z")
        self.assertEqual(task["endReportedAt"], "2026-12-08T15:05:00Z")
        self.assertEqual(task["endReportAttempts"], 2)
        (post,) = self.posts()
        # The report states when the task ended, not when the retry got through.
        self.assertIn("(실제 종료 2026-12-09 00:00 KST)", post["stdin"].splitlines()[0])

        self.tick("2026-12-08T15:06:00")
        self.tick("2026-12-08T16:00:00")
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.alarms(), [], "two failures stay under the alarm threshold")

    def test_post_that_arrived_despite_an_error_is_not_repeated(self) -> None:
        # gh timed out / exited non-zero, but GitHub has the comment.
        self.write_store(self.task())
        self.gh_mode("post-then-fail")
        result = self.tick("2026-12-08T15:00:00")
        self.assertEqual(result["deadlineEnd"]["reports"][0]["state"], "pending")
        self.assertNotIn("endReportedAt", self.stored())
        self.assertEqual(len(self.posts()), 1)

        self.gh_mode("ok")
        result = self.tick("2026-12-08T15:05:00")
        self.assertEqual(result["deadlineEnd"]["reports"][0]["state"], "already-posted")
        self.assertEqual(self.stored()["endReportedAt"], "2026-12-08T15:05:00Z")
        self.assertEqual(len(self.posts()), 1, "the marker on the issue must stop a second post")

    def test_alarm_on_third_failure_then_gives_up_after_the_last_attempt(self) -> None:
        self.write_store(self.task())
        self.gh_mode("fail")
        ticks = ("2026-12-08T15:00:00", "2026-12-08T15:05:00", "2026-12-08T15:15:00",
                 "2026-12-08T15:35:00", "2026-12-08T16:15:00", "2026-12-08T17:35:00",
                 "2026-12-08T20:15:00", "2026-12-09T01:35:00")
        self.assertEqual(len(ticks), agent_cron.END_REPORT_MAX_ATTEMPTS)
        for index, at in enumerate(ticks, start=1):
            # One minute early is too early for every attempt after the first.
            if index > 1:
                early = dt.datetime.fromisoformat(at) - dt.timedelta(minutes=1)
                self.tick(early.isoformat())
                self.assertEqual(self.stored()["endReportAttempts"], index - 1)
            self.tick(at)
            self.assertEqual(self.stored()["endReportAttempts"], index)
            if index == 2:
                self.assertEqual(self.alarms(), [])
            if index == agent_cron.END_REPORT_ALERT_AFTER:
                (alarm,) = self.alarms()
                self.assertEqual(alarm["event"], "AgentCronFailureAlarm")
                self.assertEqual(alarm["reasons"], ["end-report=failed"])
                self.assertEqual(alarm["tier"], "action")
                self.assertEqual(alarm["recipient"], "owner")
                self.assertIn(f"task {TASK_ID}", alarm["text"])
                self.assertIn(ISSUE, alarm["text"])
                self.assertIn("attempt 3/8, gh-failed", alarm["text"])
                self.assertRegex(alarm["text"], r"\n@fleet-alert opens=ac:end:[0-9a-f]{8}:20261208T150000Z$")
        first, last = self.alarms()
        self.assertEqual(last["reasons"], ["end-report=gave-up"])
        self.assertEqual(last["tier"], "action")
        self.assertIn(f"agent-cron.sh enable {TASK_ID}", last["text"])
        for alarm in (first, last):
            self.assertNotIn("ghp_", alarm["text"])
            for forbidden in (PROMPT, PAYLOAD_OUTPUT, str(self.ran)):
                self.assertNotIn(forbidden, alarm["text"])

        # Given up: nothing more is tried, even with gh working again.
        self.gh_mode("ok")
        calls = len(self.gh_calls())
        self.tick("2026-12-10T00:00:00")
        self.assertEqual(len(self.gh_calls()), calls)
        task = self.stored()
        self.assertFalse(task["enabled"])
        self.assertNotIn("endReportedAt", task)
        row = self.cli_json("due", "--at", "2026-12-10T00:00:00Z", "--json")["tasks"][0]
        self.assertEqual(row["end"]["report"], "gave-up")
        self.assertEqual(row["status"], "disabled")

        # Re-arm: enable, and the next tick ends the task again and retries.
        self.assertEqual(self.cli("enable", TASK_ID).returncode, 0)
        result = self.tick("2026-12-10T00:01:00")
        self.assertEqual(result["deadlineEnd"]["ended"], [TASK_ID])
        self.assertEqual(result["deadlineEnd"]["reports"][0]["state"], "posted")
        task = self.stored()
        self.assertFalse(task["enabled"])
        self.assertEqual(task["endedAt"], "2026-12-08T15:00:00Z", "the first end is the real one")
        self.assertEqual(task["endReportedAt"], "2026-12-10T00:01:00Z")
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.payload_runs(), 0)
        cleared = self.alarms()[-1]
        self.assertEqual(len(self.alarms()), 3)
        self.assertEqual(cleared["reasons"], ["end-report=recovered"])
        self.assertEqual(cleared["tier"], "info")
        self.assertRegex(cleared["text"], r"\n@fleet-alert resolves=ac:end:[0-9a-f]{8}:20261208T150000Z$")

    def test_re_enabling_a_reported_task_never_posts_again(self) -> None:
        self.write_store(self.task())
        self.tick("2026-12-08T15:00:00")
        self.assertEqual(self.cli("enable", TASK_ID).returncode, 0)
        result = self.tick("2026-12-08T15:10:00")
        self.assertEqual(result["deadlineEnd"]["ended"], [TASK_ID])
        self.assertEqual(result["deadlineEnd"]["reports"], [])
        self.assertFalse(self.stored()["enabled"])
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.payload_runs(), 0)

    def test_deadline_without_a_report_only_disables(self) -> None:
        self.write_store(
            self.task(trackingIssue=None, onEnd=None),
            self.task(id="quiet-watch", onEnd="none"))
        result = self.tick("2026-12-08T15:00:00")
        self.assertEqual(result["deadlineEnd"]["ended"], [TASK_ID, "quiet-watch"])
        self.assertEqual(result["deadlineEnd"]["reports"], [])
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(self.payload_runs(), 0)
        for task_id in (TASK_ID, "quiet-watch"):
            task = self.stored(task_id)
            self.assertFalse(task["enabled"])
            self.assertEqual(task["endedAt"], "2026-12-08T15:00:00Z")
            self.assertNotIn("endReportedAt", task)
        rows = self.cli_json("due", "--at", "2026-12-08T15:01:00Z", "--json")["tasks"]
        self.assertEqual({row["end"]["report"] for row in rows}, {"not-requested"})

    def preview(self, at: str) -> dict[str, object]:
        return self.cli_json("scheduler", "--dry-run", "--at", utc(at), "--json")["deadlineEnd"]

    def test_task_disabled_by_hand_still_gets_its_end_report(self) -> None:
        # The tracking issue is owed the report once the deadline passes,
        # whether or not the task was still running by then.
        self.write_store(self.task())
        self.tick("2026-12-08T14:55:00")
        self.assertEqual(self.cli("disable", TASK_ID).returncode, 0)

        # Before the deadline: nothing, however often the scheduler looks.
        result = self.tick("2026-12-08T14:58:00")
        self.assertEqual(result["deadlineEnd"]["state"], "none")
        self.assertEqual(self.preview("2026-12-08T14:59:00"),
                         {"wouldEnd": [], "wouldReport": [], "deferred": []})
        self.assertNotIn("endedAt", self.stored())
        self.assertEqual(self.gh_calls(), [])

        self.assertEqual(self.preview("2026-12-08T15:00:00"),
                         {"wouldEnd": [TASK_ID], "wouldReport": [TASK_ID], "deferred": []})
        result = self.tick("2026-12-08T15:00:00")
        self.assertEqual(result["deadlineEnd"]["ended"], [TASK_ID])
        self.assertEqual(result["deadlineEnd"]["reports"][0]["state"], "posted")
        task = self.stored()
        self.assertFalse(task["enabled"])
        # endedAt is the tick that noticed; the report says when it last ran.
        self.assertEqual(task["endedAt"], "2026-12-08T15:00:00Z")
        self.assertEqual(task["endReportedAt"], "2026-12-08T15:00:00Z")
        (post,) = self.posts()
        self.assertIn("- 실행 횟수: 1회", post["stdin"])
        self.assertIn("- 마지막 실행: 2026-12-08 23:55 KST", post["stdin"])

        # Stamped once, so it cannot loop.
        self.assertEqual(self.preview("2026-12-08T15:01:00"),
                         {"wouldEnd": [], "wouldReport": [], "deferred": []})
        for at in ("2026-12-08T15:01:00", "2026-12-08T15:05:00", "2026-12-09T03:00:00"):
            result = self.tick(at)
            self.assertEqual((result["deadlineEnd"]["ended"], result["deadlineEnd"]["reports"]),
                             ([], []))
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.payload_runs(), 1)

    def test_watch_that_used_up_max_runs_is_reported_after_the_deadline_not_before(self) -> None:
        self.write_store(self.task(maxRuns=2))
        self.tick("2026-12-08T14:55:00")
        self.tick("2026-12-08T14:56:00")
        task = self.stored()
        self.assertEqual((task["enabled"], task["runCount"]), (False, 2))

        result = self.tick("2026-12-08T14:57:00")
        self.assertEqual(result["deadlineEnd"]["state"], "none")
        self.tick("2026-12-08T14:59:00")  # at the deadline is not past it
        self.assertNotIn("endedAt", self.stored())
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(self.payload_runs(), 2)

        self.assertEqual(self.preview("2026-12-08T15:00:00"),
                         {"wouldEnd": [TASK_ID], "wouldReport": [TASK_ID], "deferred": []})
        result = self.tick("2026-12-08T15:00:00")
        self.assertEqual(result["deadlineEnd"]["ended"], [TASK_ID])
        self.assertEqual(result["deadlineEnd"]["reports"][0]["state"], "posted")
        (post,) = self.posts()
        self.assertIn("- 실행 횟수: 2회", post["stdin"])
        self.assertIn("- 마지막 실행: 2026-12-08 23:56 KST", post["stdin"])
        self.assertEqual(self.stored()["endedAt"], "2026-12-08T15:00:00Z")

        self.tick("2026-12-08T15:01:00")
        self.tick("2026-12-08T15:05:00")
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.payload_runs(), 2)

    def test_finished_one_shot_is_reported_after_its_deadline(self) -> None:
        # A one-shot is disabled, not removed, by its successful run — so it
        # is still in the store when the deadline passes.
        self.write_store(self.task(schedule="at 2026-12-08T14:50:00Z", notBefore=None))
        result = self.tick("2026-12-08T14:50:00")
        self.assertTrue(result["results"][0]["oneShotDisabled"])
        self.assertFalse(self.stored()["enabled"])
        self.tick("2026-12-08T14:58:00")
        self.assertEqual(self.gh_calls(), [])

        result = self.tick("2026-12-08T15:00:00")
        self.assertEqual(result["deadlineEnd"]["reports"][0]["state"], "posted")
        self.tick("2026-12-08T15:01:00")
        self.assertEqual(len(self.posts()), 1)
        self.assertIn("- 실행 횟수: 1회", self.posts()[0]["stdin"])
        self.assertEqual(self.payload_runs(), 1)

    def test_disabled_task_without_a_report_is_left_alone(self) -> None:
        # Nothing to stamp, nothing to post: disabled + `onEnd: none` (or no
        # onEnd at all) is not touched when its deadline passes.
        self.write_store(
            self.task(enabled=False, onEnd="none"),
            self.task(id="plain", enabled=False, trackingIssue=None, onEnd=None))
        before = self.store.read_text(encoding="utf-8")
        self.assertEqual(self.preview("2026-12-08T15:00:00"),
                         {"wouldEnd": [], "wouldReport": [], "deferred": []})
        result = self.tick("2026-12-08T15:00:00")
        self.assertEqual((result["deadlineEnd"]["state"], result["deadlineEnd"]["ended"],
                          result["deadlineEnd"]["reports"]), ("none", [], []))
        self.assertEqual(self.store.read_text(encoding="utf-8"), before)
        self.assertNotIn("endedAt", self.stored())
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(self.payload_runs(), 0)

    def test_removed_task_cannot_report(self) -> None:
        # Documented limitation: the report is built from the stored task.
        self.write_store(self.task(), self.task(id="other", deadline=None,
                                                trackingIssue=None, onEnd=None))
        self.assertEqual(self.cli("remove", TASK_ID).returncode, 0)
        result = self.tick("2026-12-08T15:00:00")
        self.assertEqual(result["deadlineEnd"]["reports"], [])
        self.assertEqual(self.gh_calls(), [])

    def test_task_without_a_deadline_is_untouched(self) -> None:
        self.write_store(self.task(deadline=None, trackingIssue=None, onEnd=None))
        result = self.tick("2026-12-08T15:00:00")
        self.assertEqual(result["deadlineEnd"],
                         {"state": "none", "ended": [], "deferred": [], "reports": []})
        self.assertEqual(self.payload_runs(), 1)
        task = self.stored()
        self.assertTrue(task["enabled"])
        self.assertNotIn("runCount", task, "runs are counted only for maxRuns / deadline tasks")
        self.assertFalse((self.store.parent / "locks" / "deadline-end.flock").exists())

    def test_manual_run_refuses_past_the_deadline_without_ending_the_task(self) -> None:
        self.write_store(self.task())
        result = self.cli_json("run", TASK_ID, "--at", "2026-12-08T15:00:00Z", "--json")
        self.assertEqual(result["status"], "deadline-passed")
        self.assertTrue(result["end"]["deadlinePassed"])
        self.assertEqual(self.payload_runs(), 0)
        self.assertTrue(self.stored()["enabled"])
        self.assertEqual(self.gh_calls(), [])

    def test_end_waits_for_a_live_run_but_only_as_long_as_it_can_last(self) -> None:
        self.write_store(self.task())
        try:
            boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        except OSError:
            boot_id = ""
        locks = self.store.parent / "locks"
        locks.mkdir()
        (locks / f"{TASK_ID}.lock").write_text(json.dumps({
            "taskId": TASK_ID, "runId": "live-run", "pid": os.getpid(), "bootId": boot_id,
            "acquiredAt": "2026-12-08T14:58:00Z", "scheduledAt": "2026-12-08T14:58:00Z",
        }), encoding="utf-8")
        preview = self.cli_json(
            "scheduler", "--dry-run", "--at", "2026-12-08T15:00:00Z", "--json")["deadlineEnd"]
        self.assertEqual(preview, {"wouldEnd": [], "wouldReport": [], "deferred": [TASK_ID]})
        result = self.tick("2026-12-08T15:00:00")
        self.assertEqual(result["deadlineEnd"]["deferred"], [TASK_ID])
        self.assertEqual(result["deadlineEnd"]["ended"], [])
        self.assertTrue(self.stored()["enabled"])
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(self.payload_runs(), 0, "deferred is still past the deadline")
        # timeoutSec 60 + the 60 s runner grace: by 15:02 that run cannot be alive.
        result = self.tick("2026-12-08T15:02:00")
        self.assertEqual(result["deadlineEnd"]["ended"], [TASK_ID])
        self.assertEqual(self.stored()["endedAt"], "2026-12-08T15:02:00Z")
        self.assertEqual(len(self.posts()), 1)

    def test_overlapping_sweep_is_skipped(self) -> None:
        self.write_store(self.task())
        locks = self.store.parent / "locks"
        locks.mkdir()
        with open(locks / "deadline-end.flock", "w", encoding="utf-8") as held:
            os.chmod(held.name, 0o600)
            fcntl.flock(held, fcntl.LOCK_EX)
            result = self.tick("2026-12-08T15:00:00")
        self.assertEqual(result["deadlineEnd"]["state"], "busy")
        self.assertTrue(self.stored()["enabled"])
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(self.payload_runs(), 0)
        self.assertEqual(self.tick("2026-12-08T15:01:00")["deadlineEnd"]["ended"], [TASK_ID])

    def test_missing_gh_is_a_visible_failure_not_a_crash(self) -> None:
        self.write_store(self.task())
        self.env["CCC_AGENT_CRON_GH_BIN"] = str(self.tmp / "no-such-gh")
        done = self.cli("scheduler", "--execute", "--at", "2026-12-08T15:00:00Z", "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        report = json.loads(done.stdout)["deadlineEnd"]["reports"][0]
        self.assertEqual((report["state"], report["errorClass"]), ("pending", "gh-missing"))
        self.assertFalse(self.stored()["enabled"])

    def test_runs_of_a_deadline_task_are_counted_beyond_the_kept_history(self) -> None:
        self.write_store(self.task(maxRunHistory=2))
        for minute in (55, 56, 57):
            self.tick(f"2026-12-08T14:{minute}:00")
        task = self.stored()
        self.assertEqual(task["runCount"], 3)
        self.assertEqual(len(task["runHistory"]), 2)
        self.tick("2026-12-08T15:00:00")
        body = self.posts()[0]["stdin"]
        self.assertIn("- 실행 횟수: 3회", body)
        self.assertIn("- 성공 / 실패: 2회 / 0회 (보관된 최근 2회 기준)", body)


class DeadlineCliTests(DeadlineHarness):
    ADD = ("add", "--at", "2026-12-01T00:00:00Z", "watch", "--schedule", "*/30 * * * *",
           "--prompt", "watch something")

    def add(self, *flags: str) -> subprocess.CompletedProcess[str]:
        return self.cli(*self.ADD, *flags, "--json")

    def test_add_stores_the_three_fields_and_listings_show_them(self) -> None:
        done = self.add("--deadline", DEADLINE, "--tracking-issue", ISSUE, "--on-end", "report")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        task = self.stored("watch")
        self.assertEqual((task["deadline"], task["trackingIssue"], task["onEnd"]),
                         (DEADLINE, ISSUE, "report"))

        listed = self.cli_json("list", "--json")["tasks"][0]
        self.assertEqual((listed["deadline"], listed["trackingIssue"], listed["onEnd"]),
                         (DEADLINE, ISSUE, "report"))
        self.assertIsNone(listed["endedAt"])
        text = self.cli("list").stdout
        self.assertIn("## Deadlines", text)
        self.assertIn(f"| `watch` | `{DEADLINE}` | `{ISSUE}` | `report` |", text)

        row = self.cli_json("due", "--at", "2026-12-08T15:00:00Z", "--json")["tasks"][0]
        self.assertEqual((row["status"], row["enabled"], row["due"]),
                         ("deadline-passed", False, False))
        self.assertEqual((row["deadline"], row["trackingIssue"], row["onEnd"]),
                         (DEADLINE, ISSUE, "report"))
        status = self.cli_json("status", "--at", "2026-12-08T15:00:00Z", "--json")["tasks"][0]
        self.assertEqual((status["health"], status["deadline"]), ("completed", DEADLINE))

        dry = self.cli_json("run", "watch", "--dry-run", "--at", "2026-12-08T15:00:00Z", "--json")
        self.assertEqual(dry["end"], {"deadline": DEADLINE, "trackingIssue": ISSUE,
                                      "onEnd": "report", "deadlinePassed": True, "state": None})
        plan = self.cli_json("scheduler", "--dry-run", "--at", "2026-12-08T15:00:00Z", "--json")
        self.assertEqual(plan["deadlineEnd"],
                         {"wouldEnd": ["watch"], "wouldReport": ["watch"], "deferred": []})
        self.assertEqual(plan["actions"][0]["reason"], "deadline-passed")
        self.assertTrue(self.stored("watch")["enabled"], "planning must not end the task")
        self.assertEqual(self.gh_calls(), [])

    def test_add_rejects_what_it_cannot_honour(self) -> None:
        cases = {
            "naive deadline": ("--deadline", "2026-12-08T23:59:00"),
            "space separator": ("--deadline", "2026-12-08 23:59:00+09:00"),
            "date that does not exist": ("--deadline", "2026-02-30T00:00:00+09:00"),
            "deadline already over": ("--deadline", "2026-11-30T23:59:00+09:00"),
            "tracking issue without a number": (
                "--deadline", DEADLINE, "--tracking-issue", "example-org/example-repo",
                "--on-end", "report"),
            "tracking issue as a URL": (
                "--deadline", DEADLINE, "--on-end", "report", "--tracking-issue",
                "https://github.com/example-org/example-repo/issues/12"),
            "report without a tracking issue": ("--deadline", DEADLINE, "--on-end", "report"),
            "report without a deadline": ("--tracking-issue", ISSUE, "--on-end", "report"),
            "tracking issue without saying what the end does": (
                "--deadline", DEADLINE, "--tracking-issue", ISSUE),
            "unknown end action": ("--deadline", DEADLINE, "--on-end", "email"),
        }
        for name, flags in cases.items():
            with self.subTest(name):
                done = self.add(*flags)
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertFalse(json.loads(done.stdout)["ok"])
                self.assertFalse(self.store.exists(), "a rejected add must not write the store")

    def test_edit_sets_the_fields_and_a_new_deadline_starts_a_new_window(self) -> None:
        self.assertEqual(self.add().returncode, 0)
        done = self.cli("edit", "watch", "--on-end", "report", "--json")
        self.assertNotEqual(done.returncode, 0, "report needs a deadline and an issue")
        done = self.cli("edit", "watch", "--deadline", DEADLINE, "--tracking-issue", ISSUE,
                        "--on-end", "report", "--json")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

        self.tick("2026-12-08T15:00:00")
        ended = self.stored("watch")
        self.assertEqual((ended["enabled"], ended["endReportAttempts"]), (False, 1))
        self.assertIn("endReportedAt", ended)

        # The same deadline again changes nothing about how it ended.
        self.cli("edit", "watch", "--deadline", DEADLINE, "--json")
        self.assertEqual(self.stored("watch")["endedAt"], "2026-12-08T15:00:00Z")

        later = "2026-12-15T23:59:00+09:00"
        self.assertEqual(self.cli("edit", "watch", "--deadline", later, "--json").returncode, 0)
        extended = self.stored("watch")
        for field in ("endedAt", "endReportedAt", "endReportAttempts"):
            self.assertNotIn(field, extended)
        self.assertFalse(extended["enabled"], "extending does not re-enable by itself")
        self.assertEqual(self.cli("enable", "watch").returncode, 0)
        self.tick("2026-12-15T15:00:00")
        self.assertEqual(len(self.posts()), 2, "the new window ends with its own report")
        self.assertIn("deadline=2026-12-15T14:59:00Z", self.posts()[1]["stdin"])

        naive = self.cli("edit", "watch", "--deadline", "2026-12-20T00:00:00", "--json")
        self.assertNotEqual(naive.returncode, 0)
        self.assertEqual(self.stored("watch")["deadline"], later)


class EndReportUnitTests(unittest.TestCase):
    TASK = {
        "id": TASK_ID, "schedule": "*/30 * * * *", "prompt": PROMPT, "enabled": False,
        "payload": {"kind": "command", "argv": ["/opt/private/tool", "--token-file", "/x/y"],
                    "cwd": "/srv/private-workdir"},
        "deadline": DEADLINE, "trackingIssue": ISSUE, "onEnd": "report",
        "endedAt": "2026-12-08T15:00:00Z", "runCount": 672,
        "runHistory": [
            {"runId": "r1", "scheduledAt": "2026-12-08T14:00:00Z",
             "startedAt": "2026-12-08T14:00:00Z", "finishedAt": "2026-12-08T14:00:00Z",
             "status": "success", "exitCode": 0, "attempt": 1, "notifyState": "none"},
            {"runId": "r2", "scheduledAt": "2026-12-08T14:30:00Z",
             "startedAt": "2026-12-08T14:30:00Z", "finishedAt": "2026-12-08T14:31:00Z",
             "status": "timeout", "exitCode": 124, "attempt": 1, "notifyState": "none"},
        ],
    }

    def setUp(self) -> None:
        self._node = os.environ.get("CCC_NODE")
        os.environ["CCC_NODE"] = NODE
        self._redaction = agent_cron._canonical_redaction
        self._gh = agent_cron._gh

    def tearDown(self) -> None:
        if self._node is None:
            os.environ.pop("CCC_NODE", None)
        else:
            os.environ["CCC_NODE"] = self._node
        agent_cron._canonical_redaction = self._redaction
        agent_cron._gh = self._gh

    def test_body_counts_failures_and_names_the_history_window(self) -> None:
        body, marker = agent_cron.build_end_report(self.TASK)
        self.assertTrue(body.endswith(marker + "\n"))
        self.assertIn("- 실행 횟수: 672회", body)
        self.assertIn("- 성공 / 실패: 1회 / 1회 (보관된 최근 2회 기준)", body)
        self.assertIn("- 마지막 실행: 2026-12-08 23:31 KST", body)
        for forbidden in (PROMPT, "/opt/private/tool", "--token-file", "/srv/private-workdir",
                          "*/30"):
            self.assertNotIn(forbidden, body)

    def test_node_name_is_not_in_the_comment_only_a_digest_in_the_marker(self) -> None:
        body, marker = agent_cron.build_end_report(self.TASK)
        self.assertNotIn(NODE, body)
        self.assertNotIn("노드", body)
        self.assertEqual(
            marker,
            f"<!-- agent-cron:end-report task={TASK_ID} origin={ORIGIN} "
            "deadline=2026-12-08T14:59:00Z -->")
        # Another node with the same task id and deadline on the same issue
        # must not take this report for its own.
        os.environ["CCC_NODE"] = "another-node-name"
        other_body, other_marker = agent_cron.build_end_report(self.TASK)
        self.assertNotEqual(other_marker, marker)
        self.assertNotIn("another-node-name", other_body)
        self.assertRegex(other_marker, r" origin=[0-9a-f]{12} ")
        # Without CCC_NODE the host name is the identity; it stays out too.
        os.environ.pop("CCC_NODE")
        real_gethostname = agent_cron.socket.gethostname
        agent_cron.socket.gethostname = lambda: "zq7-distinct-host-name"
        try:
            host_body, host_marker = agent_cron.build_end_report(self.TASK)
        finally:
            agent_cron.socket.gethostname = real_gethostname
        self.assertNotIn("zq7-distinct-host-name", host_body)
        self.assertNotIn(host_marker, (marker, other_marker))

    def test_task_that_never_ran_says_so(self) -> None:
        task = {**self.TASK, "runCount": 0, "runHistory": []}
        body, _marker = agent_cron.build_end_report(task)
        self.assertIn("- 실행 횟수: 0회", body)
        self.assertIn("- 성공 / 실패: 0회 / 0회\n", body)
        self.assertIn("- 마지막 실행: 없음", body)

    def test_nothing_is_sent_when_redaction_cannot_be_guaranteed(self) -> None:
        called = []
        agent_cron._gh = lambda *a, **k: called.append(a) or ""
        agent_cron._canonical_redaction = None
        with self.assertRaises(agent_cron.EndReportError) as caught:
            agent_cron.post_end_report(self.TASK)
        self.assertEqual(caught.exception.error_class, "redaction-unavailable")

        class Blocking:
            @staticmethod
            def contains_credential(_text: str) -> bool:
                return True

        agent_cron._canonical_redaction = Blocking
        with self.assertRaises(agent_cron.EndReportError) as caught:
            agent_cron.post_end_report(self.TASK)
        self.assertEqual(caught.exception.error_class, "body-blocked")
        self.assertEqual(called, [])

    def test_real_redactor_lets_the_report_through(self) -> None:
        self.assertIsNotNone(self._redaction, "canonical redaction must load")
        body, _marker = agent_cron.build_end_report(self.TASK)
        self.assertFalse(self._redaction.contains_credential(body))

    def test_attempt_schedule_is_the_documented_one(self) -> None:
        ended = dt.datetime(2026, 12, 8, 15, 0, tzinfo=dt.timezone.utc)
        minutes = []
        for attempts in range(agent_cron.END_REPORT_MAX_ATTEMPTS):
            task = {**self.TASK, "endReportAttempts": attempts}
            offset = next(m for m in range(0, 2000)
                          if agent_cron.end_report_due(task, ended + dt.timedelta(minutes=m)))
            minutes.append(offset)
        self.assertEqual(minutes, [0, 5, 15, 35, 75, 155, 315, 635])
        done = {**self.TASK, "endReportAttempts": agent_cron.END_REPORT_MAX_ATTEMPTS}
        self.assertFalse(agent_cron.end_report_due(done, ended + dt.timedelta(days=30)))


class ScannerReadsTheReportTests(unittest.TestCase):
    """The reason for the heading: the fleet scanner must take it as the verdict."""

    BOOKING = {
        # No verdict word in the booking itself: the scanner reads a booking
        # that says "종료 보고" as already settled and stops tracking it.
        "body": "감시 등록. 종료 예정: **2026-12-08 23:59 KST**. 대상 메일이 오면 알립니다.",
        "createdAt": "2026-11-24T01:00:00Z",
        "url": "https://example/c/1",
    }
    NOW = dt.datetime(2026, 12, 10, 9, 0)

    def issue(self, *comments: dict[str, str]) -> dict[str, object]:
        return {"repo": "example-org/example-repo", "number": 12, "title": "watch",
                "url": "https://github.com/example-org/example-repo/issues/12",
                "body": "", "comments": list(comments)}

    def setUp(self) -> None:
        self._node = os.environ.get("CCC_NODE")
        os.environ["CCC_NODE"] = NODE

    def tearDown(self) -> None:
        if self._node is None:
            os.environ.pop("CCC_NODE", None)
        else:
            os.environ["CCC_NODE"] = self._node

    def test_booking_alone_is_reported_and_the_end_report_settles_it(self) -> None:
        finding = scanner.judge_issue(self.issue(self.BOOKING), self.NOW, "expired")
        self.assertIsNotNone(finding, "fixture must reproduce the expired-without-verdict finding")
        body, _marker = agent_cron.build_end_report(EndReportUnitTests.TASK)
        self.assertIsNotNone(scanner.VERDICT.search(scanner._first_line(body)))
        # Posted in the same second as the recorded end, seconds later, or by
        # a retry hours later.
        for created in ("2026-12-08T15:00:00Z", "2026-12-08T15:00:04Z", "2026-12-09T01:35:02Z"):
            report = {"body": body, "createdAt": created, "url": "https://example/c/2"}
            issue = self.issue(self.BOOKING, report)
            for mode in ("expired", "relative", "followup"):
                with self.subTest(created=created, mode=mode):
                    self.assertIsNone(scanner.judge_issue(issue, self.NOW, mode))


if __name__ == "__main__":
    unittest.main()
