#!/usr/bin/env python3
"""Reservation comment on the tracking issue at registration (#3102 stage 2).

Stage 1 made agent-cron write the end of a task with a `deadline` on its
`trackingIssue`. The booking that the end report settles was still written by
hand, or not at all — and the fleet deadline scanner tracks an issue only from
a booking. A task registered with a deadline that is still ahead and a
tracking issue now gets one reservation comment there: the end date/time, what
happens at the end and how a failure is classified.

`add`/`edit` only record that the comment is owed; the next
`scheduler --execute` tick posts it. Black box like the stage-1 suite: a real
`agent_cron.py` against a store in a temp dir and a fake `gh` that keeps one
comment file per issue. The comment bodies are then handed to the real
`timed_test_deadline_scan` functions — the scanner reading the comment as a
booking, and as nothing else, is the point of the wording. Nothing here
touches the real state dir, the real owner spool or GitHub.

Run standalone: python3 scripts/agent_cron_reservation_test.py
"""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import agent_cron  # noqa: E402
import agent_cron_deadline_test as stage1  # noqa: E402
import timed_test_deadline_scan as scanner  # noqa: E402

CLI = stage1.CLI
NODE = stage1.NODE
ORIGIN = stage1.ORIGIN
PROMPT = stage1.PROMPT
TASK_ID = "watch"
ISSUE = "example-org/example-repo#12"
OTHER_ISSUE = "example-org/other-repo#7"
DEADLINE = "2026-12-20T23:59:00+09:00"  # 14:59 UTC
DEADLINE_UTC = "2026-12-20T14:59:00Z"
DEADLINE_KST = dt.datetime(2026, 12, 20, 23, 59)  # the scanner works in naive KST
LATER = "2026-12-27T23:59:00+09:00"
LATER_UTC = "2026-12-27T14:59:00Z"
ADDED = "2026-12-01T00:00:00Z"
# A January-only schedule: no payload run can fall inside any test window.
SCHEDULE = "0 0 1 1 *"
PRIVATE = ("/opt/private-tool", "--token-file", "/srv/private-workdir")
MARKER = f"<!-- agent-cron:reservation task={TASK_ID} origin={ORIGIN} until={DEADLINE_UTC} -->"

# One comment file per issue, so a comment posted on one issue is never read
# back for another. `mode` decides the outcome:
#   ok              list + post both work
#   fail            every call exits 1 (stderr carries a token-shaped string)
#   post-then-fail  the comment is stored but gh still exits 1
#   hold            the post waits until the test creates `release` next to the
#                   fake (bounded well under the 30 s gh timeout), so other
#                   commands can be run while a tick is inside gh
FAKE_GH = r'''#!{python}
import json, os, re, sys, time
root = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
stdin = sys.stdin.read()
with open(os.path.join(root, "calls.jsonl"), "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": args, "stdin": stdin}}, ensure_ascii=False) + "\n")
mode = open(os.path.join(root, "mode"), encoding="utf-8").read().strip()


def comments(repo, number):
    return os.path.join(root, "comments-" + re.sub(r"[^A-Za-z0-9]", "_", repo) + "-" + number)


if mode == "fail":
    sys.stderr.write("HTTP 401: Bad credentials token=ghp_" + "Z" * 36 + "\n")
    sys.exit(1)
if args[:2] == ["api", "--paginate"]:
    found = re.fullmatch(r"repos/(.+)/issues/([0-9]+)/comments", args[2])
    path = comments(found.group(1), found.group(2))
    if os.path.exists(path):
        sys.stdout.write(open(path, encoding="utf-8").read())
    sys.exit(0)
if args[:2] == ["issue", "comment"]:
    waited = 0.0
    while mode == "hold" and waited < 20 and not os.path.exists(os.path.join(root, "release")):
        time.sleep(0.02)
        waited += 0.02
    with open(comments(args[4], args[2]), "a", encoding="utf-8") as fh:
        fh.write(stdin)
    sys.exit(1 if mode == "post-then-fail" else 0)
sys.exit(2)
'''

LIST_ARGV = ["api", "--paginate", "repos/example-org/example-repo/issues/12/comments",
             "--jq", ".[].body"]
POST_ARGV = ["issue", "comment", "12", "--repo", "example-org/example-repo", "--body-file", "-"]


def kst(stamp: str) -> dt.datetime:
    """A `...Z` instant as the naive KST wall clock the scanner compares in."""
    parsed = dt.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
    return parsed + dt.timedelta(hours=9)


class ReservationHarness(stage1.DeadlineHarness):
    def setUp(self) -> None:
        super().setUp()
        self.gh.write_text(FAKE_GH.format(python=sys.executable), encoding="utf-8")

    def add(self, *flags: str, task_id: str = TASK_ID, at: str = ADDED) -> dict[str, object]:
        done = self.cli(
            "add", "--at", at, task_id, "--schedule", SCHEDULE, "--prompt", PROMPT,
            "--argv", PRIVATE[0], "--argv", PRIVATE[1], "--cwd", PRIVATE[2], *flags, "--json")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return json.loads(done.stdout)

    def booked(self, *flags: str, **kwargs: str) -> dict[str, object]:
        return self.add("--deadline", DEADLINE, "--tracking-issue", ISSUE,
                        "--on-end", "report", *flags, **kwargs)

    def edit(self, *flags: str, at: str, task_id: str = TASK_ID) -> dict[str, object]:
        done = self.cli("edit", "--at", at, task_id, *flags, "--json")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return json.loads(done.stdout)

    def reserve(self, at: str) -> dict[str, object]:
        return self.tick(at)["reservation"]

    def bodies(self) -> list[str]:
        return [str(post["stdin"]) for post in self.posts()]


class ReservationTests(ReservationHarness):
    def test_add_records_the_request_and_the_next_tick_posts_it_once(self) -> None:
        # Registration is store-only: it works, and asks nothing of gh, even
        # while GitHub cannot be reached.
        self.gh_mode("fail")
        added = self.booked()
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(added["reservation"], {
            "deadline": DEADLINE_UTC, "state": "pending", "requestedAt": ADDED,
            "postedAt": None, "attempts": 0, "maxAttempts": 8, "requested": True})
        task = self.stored(TASK_ID)
        self.assertEqual((task["reservationDeadline"], task["reservationRequestedAt"]),
                         (DEADLINE_UTC, ADDED))
        self.assertNotIn("reservationPostedAt", task)
        self.assertNotIn("reservationAttempts", task)

        self.gh_mode("ok")
        result = self.tick("2026-12-01T00:01:00")
        self.assertEqual(result["reservation"]["state"], "handled")
        (comment,) = result["reservation"]["comments"]
        self.assertEqual(
            (comment["state"], comment["attempt"], comment["postedAt"], comment["trackingIssue"]),
            ("posted", 1, "2026-12-01T00:01:00Z", ISSUE))
        self.assertTrue(result["mutations"]["taskStoreWrite"])
        # The end handling of stage 1 has nothing to do yet.
        self.assertEqual(result["deadlineEnd"],
                         {"state": "none", "ended": [], "deferred": [], "reports": []})
        task = self.stored(TASK_ID)
        self.assertTrue(task["enabled"])
        self.assertEqual((task["reservationPostedAt"], task["reservationAttempts"]),
                         ("2026-12-01T00:01:00Z", 1))
        self.assertEqual([call["argv"] for call in self.gh_calls()], [LIST_ARGV, POST_ARGV])

        # Every later tick — a minute, hours, days later — posts nothing and
        # writes nothing.
        before = self.store.read_text(encoding="utf-8")
        for at in ("2026-12-01T00:02:00", "2026-12-01T06:00:00", "2026-12-19T00:00:00"):
            self.assertEqual(self.reserve(at), {"state": "none", "comments": []})
        self.assertEqual(len(self.gh_calls()), 2)
        self.assertEqual(self.store.read_text(encoding="utf-8"), before)
        self.assertEqual(self.payload_runs(), 0)

    def test_listings_show_the_reservation(self) -> None:
        self.booked()
        at = ("--at", "2026-12-01T00:01:00Z", "--json")
        row = self.cli_json("due", *at)["tasks"][0]
        self.assertEqual((row["reservation"]["state"], row["reservation"]["attempts"]),
                         ("pending", 0))
        self.assertIn("| `report` | `` | `` | `pending` |", self.cli("list").stdout)
        self.tick("2026-12-01T00:01:00")

        listed = self.cli_json("list", "--json")["tasks"][0]
        self.assertEqual(
            (listed["reservationDeadline"], listed["reservationRequestedAt"],
             listed["reservationPostedAt"], listed["reservationAttempts"]),
            (DEADLINE_UTC, ADDED, "2026-12-01T00:01:00Z", 1))
        self.assertIn("| `report` | `` | `` | `posted` |", self.cli("list").stdout)
        expected = {"deadline": DEADLINE_UTC, "state": "posted", "requestedAt": ADDED,
                    "postedAt": "2026-12-01T00:01:00Z", "attempts": 1, "maxAttempts": 8}
        self.assertEqual(self.cli_json("due", *at)["tasks"][0]["reservation"], expected)
        self.assertEqual(self.cli_json("status", *at)["tasks"][0]["reservation"], expected)
        self.assertEqual(self.cli_json("run", TASK_ID, "--dry-run", *at)["reservation"], expected)
        # A task without the fields shows none.
        self.add(task_id="plain")
        rows = {row["id"]: row for row in self.cli_json("due", *at)["tasks"]}
        self.assertIsNone(rows["plain"]["reservation"])
        plain = next(task for task in self.cli_json("list", "--json")["tasks"]
                     if task["id"] == "plain")
        self.assertIsNone(plain["reservationDeadline"])

    def test_body_states_the_end_and_nothing_private(self) -> None:
        self.booked()
        self.tick("2026-12-01T00:01:00")
        (body,) = self.bodies()
        lines = body.splitlines()
        self.assertEqual(lines[0], f"## 감시 예약 — `{TASK_ID}`")
        self.assertIn("- 종료 일시: 2026-12-20 23:59 KST", lines)
        self.assertEqual(lines[-1], MARKER)
        for expected in ("- 종료 시 동작:", "- 확인 방법:", "- 확인 기준:", "- 실패 분류:",
                         "  - 게시 실패:", "  - 조기 삭제:", "  - 저장소 읽기 실패:"):
            self.assertTrue(any(line.startswith(expected) for line in lines), expected)
        # The numbers are the ones stage 1 runs on.
        self.assertIn("최대 8회까지(약 10시간 35분에 걸쳐)", body)
        self.assertIn("3회째 실패와 마지막 실패 때", body)
        self.assertIn("자동 보고 코멘트(실행 횟수 · 성공/실패 횟수 · 마지막 실행 시각)를 남깁니다", body)
        # The check is a real, read-only command.
        self.assertIn("`agent-cron.sh list`", body)
        self.assertIn(f"`agent-cron.sh run {TASK_ID} --dry-run --json`", body)
        dry = self.cli_json("run", TASK_ID, "--dry-run", "--at", "2026-12-01T00:02:00Z", "--json")
        self.assertIn("end", dry)
        self.assertFalse(any(dry["mutations"].values()))
        self.assertIn("## Deadlines", self.cli("list").stdout)
        # Nothing of what the task was told to do, how or where — neither in
        # the comment nor on gh's command line. Not the schedule either: the
        # end report leaves it out, so the booking does too.
        sent = body + json.dumps([call["argv"] for call in self.gh_calls()])
        for forbidden in (PROMPT, *PRIVATE, SCHEDULE, str(self.tmp), NODE, "노드"):
            self.assertNotIn(forbidden, sent)
        self.assertNotIn("종료 보고", body)

    def test_without_a_report_the_comment_says_a_person_must_record_the_result(self) -> None:
        self.add("--deadline", DEADLINE, "--tracking-issue", ISSUE, "--on-end", "none")
        self.tick("2026-12-01T00:01:00")
        (body,) = self.bodies()
        self.assertIn("자동 보고 코멘트는 남기지 않습니다(`onEnd: none`).", body)
        self.assertIn("- 확인 기준: 종료 일시 뒤 사람이 이 이슈에 결과를 직접 적어야 마무리됩니다.", body)
        self.assertIn("  - 기록 누락:", body)
        self.assertNotIn("게시 실패", body)
        self.assertIn("- 종료 일시: 2026-12-20 23:59 KST", body.splitlines())
        self.assertEqual(body.splitlines()[-1], MARKER)

    def test_registering_the_same_task_again_does_not_post_again(self) -> None:
        self.booked()
        self.tick("2026-12-01T00:01:00")
        # remove + add: the local record is gone, the comment is not.
        for at, deadline in (("2026-12-01T00:10:00Z", DEADLINE),
                             # the same instant written with another offset
                             ("2026-12-01T00:20:00Z", DEADLINE_UTC)):
            self.assertEqual(self.cli("remove", TASK_ID).returncode, 0)
            again = self.add("--deadline", deadline, "--tracking-issue", ISSUE,
                             "--on-end", "report", at=at)
            self.assertEqual((again["reservation"]["state"], again["reservation"]["requested"]),
                             ("pending", True))
            (comment,) = self.reserve(at[:-1])["comments"]
            self.assertEqual(comment["state"], "already-posted")
            self.assertEqual(self.stored(TASK_ID)["reservationPostedAt"], at)
        self.assertEqual(len(self.posts()), 1, "the marker on the issue must stop a second post")

        # Naming the same deadline again, or editing something else, asks for
        # nothing: the booking is on the issue.
        calls = len(self.gh_calls())
        for flags in (("--deadline", DEADLINE), ("--tracking-issue", ISSUE), ("--name", "renamed"),
                      ("--on-end", "none")):
            edited = self.edit(*flags, at="2026-12-01T00:30:00Z")
            self.assertEqual((edited["reservation"]["state"], edited["reservation"]["requested"]),
                             ("posted", False), flags)
        self.assertEqual(self.reserve("2026-12-01T00:31:00"), {"state": "none", "comments": []})
        self.assertEqual(len(self.gh_calls()), calls)

    def test_changed_deadline_is_a_new_booking_that_names_the_one_it_replaces(self) -> None:
        self.booked()
        self.tick("2026-12-01T00:01:00")
        edited = self.edit("--deadline", LATER, at="2026-12-02T00:00:00Z")
        self.assertEqual(edited["reservation"], {
            "deadline": LATER_UTC, "state": "pending", "requestedAt": "2026-12-02T00:00:00Z",
            "postedAt": None, "attempts": 0, "maxAttempts": 8, "requested": True})
        (comment,) = self.reserve("2026-12-02T00:01:00")["comments"]
        self.assertEqual(comment["state"], "posted")
        first, second = self.bodies()
        replaces = "같은 작업의 이전 예약 코멘트를 대신합니다(종료 일시가 바뀌었습니다)."
        self.assertNotIn(replaces, first)
        self.assertIn(replaces, second.splitlines())
        self.assertIn("- 종료 일시: 2026-12-27 23:59 KST", second.splitlines())
        self.assertNotIn("2026-12-20", second, "the old date would be read as a second booking")
        self.assertEqual(
            second.splitlines()[-1],
            f"<!-- agent-cron:reservation task={TASK_ID} origin={ORIGIN} until={LATER_UTC} -->")
        self.tick("2026-12-02T00:02:00")
        self.assertEqual(len(self.posts()), 2)

    def test_changed_issue_gets_its_own_comment(self) -> None:
        self.booked()
        self.tick("2026-12-01T00:01:00")
        edited = self.edit("--tracking-issue", OTHER_ISSUE, at="2026-12-02T00:00:00Z")
        self.assertTrue(edited["reservation"]["requested"])
        self.tick("2026-12-02T00:01:00")
        first, second = self.posts()
        self.assertEqual(second["argv"], ["issue", "comment", "7", "--repo",
                                          "example-org/other-repo", "--body-file", "-"])
        self.assertEqual(str(second["stdin"]).splitlines()[-1], MARKER)
        self.assertNotIn("대신합니다", str(second["stdin"]), "nothing to replace on that issue")
        self.assertEqual(first["argv"], POST_ARGV)

    def test_edit_that_first_gives_both_fields_books(self) -> None:
        plain = self.add()
        self.assertNotIn("reservation", plain)
        self.assertEqual(self.reserve("2026-12-01T00:01:00"), {"state": "none", "comments": []})
        only_deadline = self.edit("--deadline", DEADLINE, at="2026-12-01T00:02:00Z")
        self.assertNotIn("reservation", only_deadline)
        both = self.edit("--tracking-issue", ISSUE, "--on-end", "none", at="2026-12-01T00:03:00Z")
        self.assertEqual((both["reservation"]["state"], both["reservation"]["requested"]),
                         ("pending", True))
        self.assertEqual(self.gh_calls(), [])
        self.tick("2026-12-01T00:04:00")
        self.assertEqual(len(self.posts()), 1)

    def test_task_added_disabled_is_booked_like_any_other(self) -> None:
        # An `onEnd: report` task is ended and reported at its deadline whether
        # or not it is enabled (stage 1), so its deadline is booked as well.
        added = self.booked("--disabled")
        self.assertFalse(added["task"]["enabled"])
        self.assertTrue(added["reservation"]["requested"])
        (comment,) = self.reserve("2026-12-01T00:01:00")["comments"]
        self.assertEqual(comment["state"], "posted")
        self.assertFalse(self.stored(TASK_ID)["enabled"])
        # Enabling or disabling a task is not a registration.
        for command in ("enable", "disable"):
            self.assertEqual(self.cli(command, TASK_ID).returncode, 0)
            self.assertEqual(self.reserve("2026-12-01T00:10:00"), {"state": "none", "comments": []})
        self.assertEqual(len(self.posts()), 1)

    def test_plain_output_says_when_the_comment_is_posted(self) -> None:
        done = self.cli("add", "--at", ADDED, TASK_ID, "--schedule", SCHEDULE, "--prompt", PROMPT,
                        "--deadline", DEADLINE, "--tracking-issue", ISSUE, "--on-end", "report")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.splitlines(), [
            f"agent-cron add OK: {TASK_ID}",
            "reservation comment requested: the next scheduler --execute tick posts it on "
            f"{ISSUE}"])
        done = self.cli("add", "--at", ADDED, "plain", "--schedule", SCHEDULE, "--prompt", PROMPT)
        self.assertEqual(done.stdout.splitlines(), ["agent-cron add OK: plain"])


class NoReservationTests(ReservationHarness):
    def assert_untouched(self, *ticks: str) -> None:
        before = self.store.read_bytes()
        for at in ticks:
            self.assertEqual(self.reserve(at), {"state": "none", "comments": []})
            self.assertEqual(
                self.cli_json("scheduler", "--dry-run", "--at", stage1.utc(at),
                              "--json")["reservation"], {"wouldPost": []})
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(self.store.read_bytes(), before, "the store must stay byte-identical")

    def test_task_without_both_fields_gets_none_and_its_store_is_not_written(self) -> None:
        self.add()
        self.add("--deadline", DEADLINE, task_id="deadline-only")
        self.add("--tracking-issue", ISSUE, "--on-end", "none", task_id="issue-only")
        for task_id in (TASK_ID, "deadline-only", "issue-only"):
            task = self.stored(task_id)
            for field in agent_cron.RESERVATION_STATE_FIELDS:
                self.assertNotIn(field, task)
        self.assert_untouched("2026-12-01T00:01:00", "2026-12-01T00:06:00", "2026-12-10T00:00:00")

    def test_node_with_no_request_takes_no_lock(self) -> None:
        self.add()
        self.tick("2026-12-01T00:01:00")
        self.assertFalse((self.store.parent / "locks" / "deadline-end.flock").exists())

    def test_task_stored_before_this_existed_is_not_booked_behind_its_owners_back(self) -> None:
        # A store written by stage 1: both fields, no request. Whoever
        # registered it wrote the booking by hand; an upgrade must not add one.
        self.write_store(self.task(schedule=SCHEDULE, deadline=DEADLINE))
        self.assert_untouched("2026-12-01T00:01:00", "2026-12-01T00:06:00")
        # Editing something else does not arm it either.
        edited = self.edit("--name", "renamed", at="2026-12-01T00:10:00Z", task_id=stage1.TASK_ID)
        self.assertNotIn("reservation", edited)
        # Naming the deadline again does.
        edited = self.edit("--deadline", DEADLINE, at="2026-12-01T00:11:00Z",
                           task_id=stage1.TASK_ID)
        self.assertTrue(edited["reservation"]["requested"])
        self.tick("2026-12-01T00:12:00")
        self.assertEqual(len(self.posts()), 1)

    def test_deadline_that_is_not_ahead_is_not_booked(self) -> None:
        # `add` refuses a deadline that is over (stage 1) …
        done = self.cli("add", "--at", "2026-12-21T00:00:00Z", TASK_ID, "--schedule", SCHEDULE,
                        "--prompt", PROMPT, "--deadline", DEADLINE, "--tracking-issue", ISSUE,
                        "--on-end", "report", "--json")
        self.assertNotEqual(done.returncode, 0)
        self.assertFalse(self.store.exists())
        # … and `edit` may set one to end a task early: that is the end, not a
        # booking. The request the task had is dropped with the old deadline.
        self.booked()
        early = self.edit("--deadline", "2026-12-01T00:30:00Z", at="2026-12-01T00:30:00Z")
        self.assertNotIn("reservation", early)
        for field in agent_cron.RESERVATION_STATE_FIELDS:
            self.assertNotIn(field, self.stored(TASK_ID))
        result = self.tick("2026-12-01T00:31:00")
        self.assertEqual(result["reservation"], {"state": "none", "comments": []})
        self.assertEqual(result["deadlineEnd"]["reports"][0]["state"], "posted")
        (body,) = self.bodies()
        self.assertIn("종료 보고", body.splitlines()[0])  # the end report, not a booking

    def test_request_that_no_tick_served_before_the_deadline_lapses(self) -> None:
        # The scheduler was down from registration until after the deadline.
        self.booked()
        preview = self.cli_json("scheduler", "--dry-run", "--at", "2026-12-20T15:00:00Z", "--json")
        self.assertEqual(preview["reservation"], {"wouldPost": []})
        result = self.tick("2026-12-20T15:00:00")
        self.assertEqual(result["reservation"], {"state": "none", "comments": []})
        (body,) = self.bodies()
        self.assertIn("종료 보고", body.splitlines()[0])
        self.assertNotIn("reservationPostedAt", self.stored(TASK_ID))
        row = self.cli_json("due", "--at", "2026-12-20T15:01:00Z", "--json")["tasks"][0]
        self.assertEqual(row["reservation"]["state"], "lapsed")
        # Exactly at the deadline is not ahead of it either.
        self.assertEqual(self.cli("remove", TASK_ID).returncode, 0)
        self.booked(at="2026-12-20T14:00:00Z")
        self.assertEqual(self.reserve("2026-12-20T14:59:00"), {"state": "none", "comments": []})
        self.assertEqual(len(self.posts()), 1)

    def test_ended_task_is_not_booked(self) -> None:
        # Ended with the request still open (a hand-made store: the engine
        # only ends a task past its deadline, where nothing is due anyway).
        self.write_store(self.task(
            id=TASK_ID, schedule=SCHEDULE, deadline=DEADLINE, enabled=False,
            endedAt="2026-12-01T00:00:00Z", endReportedAt="2026-12-01T00:00:00Z",
            reservationDeadline=DEADLINE_UTC, reservationRequestedAt=ADDED))
        self.assert_untouched("2026-12-01T00:01:00", "2026-12-01T00:06:00")
        row = self.cli_json("due", "--at", "2026-12-01T00:01:00Z", "--json")["tasks"][0]
        self.assertEqual(row["reservation"]["state"], "lapsed")
        # Pointing an ended task at another issue does not book it there.
        edited = self.edit("--tracking-issue", OTHER_ISSUE, at="2026-12-01T00:10:00Z")
        self.assertNotIn("reservation", edited)
        self.assert_untouched("2026-12-01T00:11:00")

    def test_read_only_commands_never_post(self) -> None:
        self.booked()
        before = self.store.read_bytes()
        at = ("--at", "2026-12-01T00:01:00Z", "--json")
        preview = self.cli_json("scheduler", "--dry-run", *at)
        self.assertEqual(preview["reservation"], {"wouldPost": [TASK_ID]})
        self.assertFalse(any(preview["mutations"].values()))
        for command in (("run", TASK_ID, "--dry-run", *at), ("due", *at), ("status", *at),
                        ("list", "--json"), ("validate", "--json")):
            self.assertEqual(self.cli(*command).returncode, 0, command)
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(self.store.read_bytes(), before)
        self.assertFalse((self.store.parent / "locks" / "deadline-end.flock").exists())
        # A manual run is not a tick either.
        self.cli("run", TASK_ID, *at)
        self.assertEqual(self.gh_calls(), [])


class ReservationFailureTests(ReservationHarness):
    def test_registration_and_the_tick_survive_a_missing_gh(self) -> None:
        self.env["CCC_AGENT_CRON_GH_BIN"] = str(self.tmp / "no-such-gh")
        self.booked()
        done = self.cli("scheduler", "--execute", "--at", "2026-12-01T00:01:00Z", "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        (comment,) = json.loads(done.stdout)["reservation"]["comments"]
        self.assertEqual((comment["state"], comment["errorClass"], comment["attempt"]),
                         ("pending", "gh-missing", 1))
        task = self.stored(TASK_ID)
        self.assertTrue(task["enabled"], "a booking that cannot be posted never stops the task")
        self.assertNotIn("reservationPostedAt", task)

    def test_failed_post_is_retried_with_backoff(self) -> None:
        self.gh_mode("fail")
        self.booked()
        result = self.tick("2026-12-01T00:00:00")
        (comment,) = result["reservation"]["comments"]
        self.assertEqual((comment["state"], comment["errorClass"], comment["attempt"]),
                         ("pending", "gh-failed", 1))
        self.assertNotIn("ghp_", json.dumps(result), "gh stderr must be redacted")
        self.assertEqual(self.stored(TASK_ID)["reservationAttempts"], 1)

        # Not yet: the second attempt waits five minutes, even with gh fixed.
        self.gh_mode("ok")
        dry = ("scheduler", "--dry-run", "--json", "--at")
        self.assertEqual(self.cli_json(*dry, "2026-12-01T00:04:00Z")["reservation"],
                         {"wouldPost": []})
        self.assertEqual(self.cli_json(*dry, "2026-12-01T00:05:00Z")["reservation"],
                         {"wouldPost": [TASK_ID]})
        self.assertEqual(self.reserve("2026-12-01T00:04:00"), {"state": "none", "comments": []})
        self.assertEqual(len(self.gh_calls()), 1)

        (comment,) = self.reserve("2026-12-01T00:05:00")["comments"]
        self.assertEqual((comment["state"], comment["attempt"]), ("posted", 2))
        task = self.stored(TASK_ID)
        self.assertEqual((task["reservationPostedAt"], task["reservationAttempts"]),
                         ("2026-12-01T00:05:00Z", 2))
        self.tick("2026-12-01T00:06:00")
        self.tick("2026-12-01T01:00:00")
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.alarms(), [], "two failures stay under the alarm threshold")

    def test_post_that_arrived_despite_an_error_is_not_repeated(self) -> None:
        # gh exited non-zero, but GitHub has the comment.
        self.gh_mode("post-then-fail")
        self.booked()
        (comment,) = self.reserve("2026-12-01T00:00:00")["comments"]
        self.assertEqual(comment["state"], "pending")
        self.assertNotIn("reservationPostedAt", self.stored(TASK_ID))
        self.assertEqual(len(self.posts()), 1)

        self.gh_mode("ok")
        (comment,) = self.reserve("2026-12-01T00:05:00")["comments"]
        self.assertEqual(comment["state"], "already-posted")
        self.assertEqual(self.stored(TASK_ID)["reservationPostedAt"], "2026-12-01T00:05:00Z")
        self.assertEqual(len(self.posts()), 1, "the marker on the issue must stop a second post")

    def test_crash_before_the_stamp_is_written_does_not_post_again(self) -> None:
        self.booked()
        self.tick("2026-12-01T00:00:00")
        # What a kill between the post and the stamp leaves behind: the
        # attempt is counted, the comment is on the issue, the stamp is not.
        doc = json.loads(self.store.read_text(encoding="utf-8"))
        del doc["tasks"][0]["reservationPostedAt"]
        self.store.write_text(json.dumps(doc), encoding="utf-8")
        (comment,) = self.reserve("2026-12-01T00:05:00")["comments"]
        self.assertEqual((comment["state"], comment["attempt"]), ("already-posted", 2))
        self.assertEqual(self.stored(TASK_ID)["reservationPostedAt"], "2026-12-01T00:05:00Z")
        self.assertEqual(len(self.posts()), 1)

    def test_alarm_on_third_failure_then_gives_up_and_can_be_re_armed(self) -> None:
        self.gh_mode("fail")
        self.booked()
        ticks = ("2026-12-01T00:00:00", "2026-12-01T00:05:00", "2026-12-01T00:15:00",
                 "2026-12-01T00:35:00", "2026-12-01T01:15:00", "2026-12-01T02:35:00",
                 "2026-12-01T05:15:00", "2026-12-01T10:35:00")
        self.assertEqual(len(ticks), agent_cron.END_REPORT_MAX_ATTEMPTS)
        for index, at in enumerate(ticks, start=1):
            # One minute early is too early for every attempt after the first.
            if index > 1:
                early = dt.datetime.fromisoformat(at) - dt.timedelta(minutes=1)
                self.tick(early.isoformat())
                self.assertEqual(self.stored(TASK_ID)["reservationAttempts"], index - 1)
            self.tick(at)
            self.assertEqual(self.stored(TASK_ID)["reservationAttempts"], index)
            if index == 2:
                self.assertEqual(self.alarms(), [])
            if index == agent_cron.END_REPORT_ALERT_AFTER:
                (alarm,) = self.alarms()
                self.assertEqual(alarm["event"], "AgentCronFailureAlarm")
                self.assertEqual(alarm["reasons"], ["reservation=failed"])
                self.assertEqual(alarm["tier"], "action")
                self.assertEqual(alarm["recipient"], "owner")
                self.assertIn(f"task {TASK_ID}", alarm["text"])
                self.assertIn(ISSUE, alarm["text"])
                self.assertIn("attempt 3/8, gh-failed", alarm["text"])
                self.assertRegex(alarm["text"],
                                 r"\n@fleet-alert opens=ac:book:[0-9a-f]{8}:20261201T000000Z$")
        first, last = self.alarms()
        self.assertEqual(last["reasons"], ["reservation=gave-up"])
        self.assertEqual(last["tier"], "action")
        self.assertIn(f"agent-cron.sh edit {TASK_ID} --deadline {DEADLINE}", last["text"])
        for alarm in (first, last):
            self.assertNotIn("ghp_", alarm["text"])
            for forbidden in (PROMPT, *PRIVATE):
                self.assertNotIn(forbidden, alarm["text"])

        # Given up: nothing more is tried, even with gh working again. The
        # task itself was never touched.
        self.gh_mode("ok")
        calls = len(self.gh_calls())
        self.assertEqual(self.reserve("2026-12-02T00:00:00"), {"state": "none", "comments": []})
        self.assertEqual(len(self.gh_calls()), calls)
        task = self.stored(TASK_ID)
        self.assertTrue(task["enabled"])
        self.assertNotIn("reservationPostedAt", task)
        row = self.cli_json("due", "--at", "2026-12-02T00:00:00Z", "--json")["tasks"][0]
        self.assertEqual(row["reservation"]["state"], "gave-up")

        # Re-arm as the alarm says. The open alarm keeps its condition: the
        # attempts continue after the threshold and the success clears it.
        edited = self.edit("--deadline", DEADLINE, at="2026-12-02T00:01:00Z")
        self.assertEqual(
            (edited["reservation"]["state"], edited["reservation"]["attempts"],
             edited["reservation"]["requestedAt"], edited["reservation"]["requested"]),
            ("pending", 3, ADDED, True))
        (comment,) = self.reserve("2026-12-02T00:02:00")["comments"]
        self.assertEqual((comment["state"], comment["attempt"]), ("posted", 4))
        self.assertEqual(len(self.posts()), 1)
        cleared = self.alarms()[-1]
        self.assertEqual(len(self.alarms()), 3)
        self.assertEqual(cleared["reasons"], ["reservation=recovered"])
        self.assertEqual(cleared["tier"], "info")
        self.assertRegex(cleared["text"],
                         r"\n@fleet-alert resolves=ac:book:[0-9a-f]{8}:20261201T000000Z$")

    def test_retries_stop_at_the_deadline(self) -> None:
        self.gh_mode("fail")
        self.booked(at="2026-12-20T14:50:00Z")
        self.tick("2026-12-20T14:50:00")
        self.tick("2026-12-20T14:55:00")
        self.assertEqual(self.stored(TASK_ID)["reservationAttempts"], 2)
        self.gh_mode("ok")
        # The third attempt would be due at 15:05 — past the deadline.
        result = self.tick("2026-12-20T15:05:00")
        self.assertEqual(result["reservation"], {"state": "none", "comments": []})
        self.assertEqual(self.stored(TASK_ID)["reservationAttempts"], 2)
        (body,) = self.bodies()
        self.assertIn("종료 보고", body.splitlines()[0])


class ReservationConcurrencyTests(ReservationHarness):
    def start_held_tick(self, at: str) -> subprocess.Popen[str]:
        """A tick that is inside `gh issue comment` and stays there until `finish`."""
        self.gh_mode("hold")
        proc = subprocess.Popen(
            [sys.executable, str(CLI), "scheduler", "--execute", "--at", at, "--json"],
            env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(proc.kill)
        deadline = time.monotonic() + 30
        while not self.posts():
            self.assertLess(time.monotonic(), deadline, "the tick never reached gh")
            self.assertIsNone(proc.poll(), "the tick ended before posting")
            time.sleep(0.02)
        return proc

    def finish(self, proc: subprocess.Popen[str]) -> dict[str, object]:
        self.assertIsNone(proc.poll(), "the tick must still be inside gh")
        (self.gh_dir / "release").write_text("", encoding="utf-8")
        out, err = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, err)
        return json.loads(out)["reservation"]

    def test_overlapping_tick_and_edit_cannot_double_post_or_lose_each_other(self) -> None:
        self.booked()
        first = self.start_held_tick("2026-12-01T00:01:00Z")
        # While the first tick is inside gh. A second tick of the same minute
        # sees the attempt already claimed in the store; one late enough for
        # the next attempt to be due finds the sweep busy. An edit goes
        # through (gh runs outside the store lock).
        self.assertEqual(self.reserve("2026-12-01T00:01:00"), {"state": "none", "comments": []})
        self.assertEqual(self.reserve("2026-12-01T00:06:00"), {"state": "busy", "comments": []})
        self.edit("--name", "renamed", at="2026-12-01T00:01:00Z")
        (comment,) = self.finish(first)["comments"]
        self.assertEqual(comment["state"], "posted")
        task = self.stored(TASK_ID)
        self.assertEqual(task["name"], "renamed", "the stamp must not undo the edit")
        self.assertEqual((task["reservationPostedAt"], task["reservationAttempts"]),
                         ("2026-12-01T00:01:00Z", 1))
        self.gh_mode("ok")
        self.tick("2026-12-01T00:02:00")
        self.assertEqual(len(self.posts()), 1)

    def test_re_registration_during_the_post_is_stamped_not_posted_twice(self) -> None:
        self.booked()
        first = self.start_held_tick("2026-12-01T00:01:00Z")
        self.assertEqual(self.cli("remove", TASK_ID).returncode, 0)
        self.booked(at="2026-12-01T00:01:00Z")
        self.assertEqual(self.finish(first)["comments"][0]["state"], "posted")
        # The comment that went out is the one the new registration asks for.
        self.assertEqual(self.stored(TASK_ID)["reservationPostedAt"], "2026-12-01T00:01:00Z")
        self.gh_mode("ok")
        self.assertEqual(self.reserve("2026-12-01T00:02:00"), {"state": "none", "comments": []})
        self.assertEqual(len(self.posts()), 1)

    def test_deadline_changed_during_the_post_is_not_stamped_as_posted(self) -> None:
        self.booked()
        first = self.start_held_tick("2026-12-01T00:01:00Z")
        self.edit("--deadline", LATER, at="2026-12-01T00:01:00Z")
        (comment,) = self.finish(first)["comments"]
        self.assertEqual((comment["state"], comment["outcome"]), ("superseded", "posted"))
        task = self.stored(TASK_ID)
        self.assertEqual(task["reservationDeadline"], LATER_UTC)
        self.assertNotIn("reservationPostedAt", task)
        self.gh_mode("ok")
        (comment,) = self.reserve("2026-12-01T00:02:00")["comments"]
        self.assertEqual(comment["state"], "posted")
        old, new = self.bodies()
        self.assertIn(f"until={DEADLINE_UTC} -->", old)
        self.assertIn(f"until={LATER_UTC} -->", new)
        self.assertIn("대신합니다", new)


TASK = {
    "id": TASK_ID, "schedule": "*/30 * * * *", "prompt": PROMPT, "enabled": True,
    "payload": {"kind": "command", "argv": [PRIVATE[0], PRIVATE[1], "/x/y"], "cwd": PRIVATE[2]},
    "deadline": DEADLINE, "trackingIssue": ISSUE, "onEnd": "report",
    "reservationDeadline": DEADLINE_UTC, "reservationRequestedAt": ADDED,
}


class NodeEnv(unittest.TestCase):
    def setUp(self) -> None:
        self._node = os.environ.get("CCC_NODE")
        os.environ["CCC_NODE"] = NODE
        self.addCleanup(self._restore_node)

    def _restore_node(self) -> None:
        if self._node is None:
            os.environ.pop("CCC_NODE", None)
        else:
            os.environ["CCC_NODE"] = self._node


class ReservationUnitTests(NodeEnv):
    def setUp(self) -> None:
        super().setUp()
        saved = (agent_cron._canonical_redaction, agent_cron._gh, agent_cron.subprocess.run,
                 agent_cron.store)

        def restore() -> None:
            (agent_cron._canonical_redaction, agent_cron._gh, agent_cron.subprocess.run,
             agent_cron.store) = saved

        self.addCleanup(restore)

    def test_body_carries_nothing_of_the_task_but_its_id_and_deadline(self) -> None:
        for on_end in ("report", "none"):
            for replaces in (False, True):
                body, marker = agent_cron.build_reservation({**TASK, "onEnd": on_end}, replaces)
                self.assertTrue(body.endswith(marker + "\n"))
                self.assertEqual(marker, MARKER)
                for forbidden in (PROMPT, *PRIVATE, "/x/y", "*/30", NODE, "노드"):
                    self.assertNotIn(forbidden, body)

    def test_marker_tells_nodes_and_deadlines_apart_without_naming_the_node(self) -> None:
        _body, marker = agent_cron.build_reservation(TASK)
        _body, later = agent_cron.build_reservation({**TASK, "deadline": LATER})
        self.assertNotEqual(later, marker)
        os.environ["CCC_NODE"] = "another-node-name"
        other_body, other = agent_cron.build_reservation(TASK)
        self.assertNotEqual(other, marker)
        self.assertNotIn("another-node-name", other_body)
        self.assertRegex(other, r" origin=[0-9a-f]{12} until=2026-12-20T14:59:00Z -->$")
        # The end report of the same task has a marker of its own.
        _body, end_marker = agent_cron.build_end_report({**TASK, "endedAt": "2026-12-20T15:00:00Z"})
        self.assertNotIn(end_marker, (marker, other))

    def test_retry_numbers_in_the_body_are_the_ones_the_engine_uses(self) -> None:
        body, _marker = agent_cron.build_reservation(TASK)
        last = agent_cron.END_REPORT_RETRY_BASE_SEC * (
            2 ** (agent_cron.END_REPORT_MAX_ATTEMPTS - 1) - 1) // 60
        self.assertEqual((last // 60, last % 60), (10, 35))
        self.assertIn(f"최대 {agent_cron.END_REPORT_MAX_ATTEMPTS}회까지(약 10시간 35분에 걸쳐)", body)
        self.assertIn(f"{agent_cron.END_REPORT_ALERT_AFTER}회째 실패", body)

    def test_attempt_schedule_is_the_documented_one(self) -> None:
        requested = dt.datetime(2026, 12, 1, 0, 0, tzinfo=dt.timezone.utc)
        minutes = []
        for attempts in range(agent_cron.END_REPORT_MAX_ATTEMPTS):
            task = {**TASK, "reservationAttempts": attempts}
            minutes.append(next(
                m for m in range(0, 2000)
                if agent_cron.reservation_due(task, requested + dt.timedelta(minutes=m))))
        self.assertEqual(minutes, [0, 5, 15, 35, 75, 155, 315, 635])
        done = {**TASK, "reservationAttempts": agent_cron.END_REPORT_MAX_ATTEMPTS}
        self.assertFalse(agent_cron.reservation_due(done, requested + dt.timedelta(days=1)))
        # A request whose stamp cannot be read is served, not stranded.
        self.assertTrue(agent_cron.reservation_due(
            {**TASK, "reservationRequestedAt": "garbage"}, requested))
        # A request left behind by a deadline that was changed by hand is not.
        self.assertFalse(agent_cron.reservation_due({**TASK, "deadline": LATER}, requested))

    def test_nothing_is_sent_when_redaction_cannot_be_guaranteed(self) -> None:
        called = []
        agent_cron._gh = lambda *a, **k: called.append(a) or ""
        agent_cron._canonical_redaction = None
        with self.assertRaises(agent_cron.EndReportError) as caught:
            agent_cron.post_reservation(TASK)
        self.assertEqual(caught.exception.error_class, "redaction-unavailable")

        class Blocking:
            @staticmethod
            def contains_credential(_text: str) -> bool:
                return True

        agent_cron._canonical_redaction = Blocking
        with self.assertRaises(agent_cron.EndReportError) as caught:
            agent_cron.post_reservation(TASK)
        self.assertEqual(caught.exception.error_class, "body-blocked")
        self.assertEqual(called, [])

    def test_real_redactor_lets_every_variant_through(self) -> None:
        redaction = agent_cron._canonical_redaction
        self.assertIsNotNone(redaction, "canonical redaction must load")
        for on_end in ("report", "none"):
            for replaces in (False, True):
                body, _marker = agent_cron.build_reservation({**TASK, "onEnd": on_end}, replaces)
                self.assertFalse(redaction.contains_credential(body))

    def test_gh_timeout_whose_request_arrived_is_bounded_and_not_repeated(self) -> None:
        # `gh issue comment` hangs past the timeout although GitHub took the
        # comment: the attempt fails within the bound, and the next one finds
        # the marker instead of posting again.
        with tempfile.TemporaryDirectory(prefix="agent-cron-reservation-") as tmp:
            agent_cron.store = Path(tmp) / "agent-cron" / "tasks.json"
            agent_cron.store.parent.mkdir()
            agent_cron.store.write_text(
                json.dumps({"version": 1, "tasks": [TASK]}), encoding="utf-8")
            issue_comments: list[str] = []
            timeouts: list[float] = []

            def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                timeouts.append(float(kwargs["timeout"]))  # type: ignore[arg-type]
                if argv[1:3] == ["api", "--paginate"]:
                    return subprocess.CompletedProcess(argv, 0, "".join(issue_comments), "")
                issue_comments.append(str(kwargs["input"]))
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])  # type: ignore[arg-type]

            agent_cron.subprocess.run = fake_run  # type: ignore[assignment]
            doc = json.loads(agent_cron.store.read_text(encoding="utf-8"))
            first = agent_cron.process_reservations(doc, "2026-12-01T00:00:00Z")
            (comment,) = first["comments"]
            self.assertEqual((comment["state"], comment["errorClass"], comment["attempt"]),
                             ("pending", "gh-timeout", 1))
            self.assertEqual(set(timeouts), {agent_cron.END_REPORT_GH_TIMEOUT_SEC})
            stored = json.loads(agent_cron.store.read_text(encoding="utf-8"))
            self.assertNotIn("reservationPostedAt", stored["tasks"][0])

            second = agent_cron.process_reservations(stored, "2026-12-01T00:05:00Z")
            self.assertEqual(second["comments"][0]["state"], "already-posted")
            self.assertEqual(len(issue_comments), 1)
            stored = json.loads(agent_cron.store.read_text(encoding="utf-8"))
            self.assertEqual(stored["tasks"][0]["reservationPostedAt"], "2026-12-01T00:05:00Z")


# Words the owner ruled out, and every word the scanner takes for a verdict, a
# finished test or a follow-up promise. Spelled out here as plain text on
# purpose: the regexes are the scanner's (below), this list is what a person
# reviewing the wording checks against.
FORBIDDEN_WORDS = ("종료 보고", "종료보고", "결과 보고", "판정", "합격", "연장", "재관측", "실제 종료",
                   "결과 갱신", "완료", "통과", "✅", "후속", "재확인", "재측정")


class ScannerReadsTheReservationTests(NodeEnv):
    """The comment must be a booking to timed_test_deadline_scan.py — and only that."""

    BEFORE = dt.datetime(2026, 12, 10, 9, 0)
    AFTER = dt.datetime(2026, 12, 22, 9, 0)

    def issue(self, *comments: tuple[str, str]) -> dict[str, object]:
        return {"repo": "example-org/example-repo", "number": 12, "title": "watch",
                "url": "https://github.com/example-org/example-repo/issues/12", "body": "",
                "comments": [{"body": body, "createdAt": created,
                              "url": f"https://example/c/{index}"}
                             for index, (body, created) in enumerate(comments, start=1)]}

    def variants(self) -> list[tuple[str, dict[str, object], str]]:
        out = []
        # A task id may carry a date later than the deadline, or be the very
        # word the scanner looks for.
        for task_id in (TASK_ID, "watch-2027-01-15", "canary.2027.01.15", "deadline"):
            for on_end in ("report", "none"):
                for replaces in (False, True):
                    task = {**TASK, "id": task_id, "onEnd": on_end}
                    body, _marker = agent_cron.build_reservation(task, replaces)
                    out.append((f"{task_id}/{on_end}/replaces={replaces}", task, body))
        return out

    def test_comment_is_a_high_confidence_booking_of_exactly_the_deadline(self) -> None:
        for name, _task, body in self.variants():
            with self.subTest(name):
                issue = self.issue((body, "2026-12-01T00:01:00Z"))
                hits, dropped = scanner.collect_hits(issue)
                self.assertTrue(hits)
                self.assertEqual(dropped, [], "no line may be demoted or misread")
                for hit in hits:
                    self.assertEqual(hit.deadline, DEADLINE_KST)
                    self.assertTrue(hit.had_explicit_time)
                    self.assertIsNone(hit.weak_reason)
                    self.assertEqual(hit.confidence, "high")
                self.assertIn("- 종료 일시: 2026-12-20 23:59 KST", [hit.paragraph for hit in hits])
                # Still running: nothing to report. Past the deadline with no
                # verdict: reported, at high confidence, for that deadline.
                self.assertIsNone(scanner.judge_issue(issue, self.BEFORE, "expired"))
                (finding,) = scanner.scan([issue], self.AFTER, "expired", min_confidence="high")
                self.assertEqual((finding.kind, finding.deadline, finding.confidence),
                                 ("expired-unjudged", DEADLINE_KST, "high"))
                self.assertEqual(finding.to_dict()["deadline_kst"], "2026-12-20 23:59")

    def test_ordinary_task_id_gives_exactly_one_booking_line(self) -> None:
        body, _marker = agent_cron.build_reservation(TASK)
        hits, _dropped = scanner.collect_hits(self.issue((body, "2026-12-01T00:01:00Z")))
        self.assertEqual([hit.paragraph for hit in hits], ["- 종료 일시: 2026-12-20 23:59 KST"])

    def test_comment_is_not_a_verdict_a_settled_test_or_a_follow_up(self) -> None:
        for name, _task, body in self.variants():
            with self.subTest(name):
                for word in FORBIDDEN_WORDS:
                    self.assertNotIn(word, body)
                self.assertNotIn("종료보고", re.sub(r"\s+", "", body))
                # The scanner's own tests, over the whole body and over the
                # windows it actually reads.
                for pattern in (scanner.VERDICT, scanner.EARLY_VERDICT, scanner.SETTLED,
                                scanner.SELF_VERDICT_LINE, scanner.FOLLOWUP_KEYWORD,
                                scanner.RELATIVE_DURATION, re.compile(scanner._GIVEN_VERDICT)):
                    self.assertIsNone(pattern.search(body), pattern.pattern)
                    for line in body.splitlines():
                        self.assertIsNone(pattern.search(line), (pattern.pattern, line))
                self.assertIsNone(scanner._verdict_strength(body))
                header = body[:scanner.SETTLED_HEADER_CHARS]
                for line in body.splitlines():
                    self.assertIsNone(scanner.classify_false_positive(line, 12, header), line)
                issue = self.issue((body, "2026-12-01T00:01:00Z"))
                for hit in scanner.collect_hits(issue)[0]:
                    self.assertNotIn(hit.weak_reason, scanner.NOT_A_BOOKING)
                # Not a relative-only test and not a follow-up promise, at any time.
                self.assertEqual(scanner.find_relative_only(issue), [])
                for now in (self.BEFORE, self.AFTER):
                    for mode in ("relative", "followup"):
                        self.assertIsNone(scanner.judge_issue(issue, now, mode), mode)

    def test_end_report_posted_later_settles_the_booking(self) -> None:
        for name, task, body in self.variants():
            if task["onEnd"] != "report":
                continue
            report, _marker = agent_cron.build_end_report(
                {**task, "enabled": False, "endedAt": "2026-12-20T15:00:00Z"})
            # Posted on the tick that ended the task, seconds later, or by the
            # last retry about 10.5 hours later.
            for created in ("2026-12-20T15:00:00Z", "2026-12-20T15:00:04Z", "2026-12-21T01:35:02Z"):
                issue = self.issue((body, "2026-12-01T00:01:00Z"), (report, created))
                with self.subTest(name, created=created):
                    self.assertIsNotNone(
                        scanner.VERDICT.search(report[:scanner.VERDICT_HEADER_CHARS]))
                    self.assertGreater(kst(created), DEADLINE_KST)
                    # Without the report the same issue is a finding …
                    booked = self.issue((body, "2026-12-01T00:01:00Z"))
                    self.assertIsNotNone(scanner.judge_issue(booked, self.AFTER, "expired"))
                    # … and with it, it is settled in every mode.
                    for mode in ("expired", "relative", "followup"):
                        self.assertIsNone(scanner.judge_issue(issue, self.AFTER, mode), mode)
                    self.assertEqual(scanner.scan([issue], self.AFTER, "expired"), [])

    def test_re_booking_moves_the_deadline_and_its_end_report_settles_it(self) -> None:
        first, _marker = agent_cron.build_reservation(TASK)
        moved = {**TASK, "deadline": LATER, "reservationDeadline": LATER_UTC}
        second, _marker = agent_cron.build_reservation(moved, replaces=True)
        booked = self.issue((first, "2026-12-01T00:01:00Z"), (second, "2026-12-02T00:01:00Z"))
        # Between the two deadlines the watch is still running.
        self.assertIsNone(scanner.judge_issue(booked, self.AFTER, "expired"))
        late = dt.datetime(2026, 12, 29, 9, 0)
        finding = scanner.judge_issue(booked, late, "expired")
        self.assertEqual((finding.deadline, finding.confidence),
                         (dt.datetime(2026, 12, 27, 23, 59), "high"))
        report, _marker = agent_cron.build_end_report(
            {**moved, "enabled": False, "endedAt": "2026-12-27T15:00:00Z"})
        settled = self.issue((first, "2026-12-01T00:01:00Z"), (second, "2026-12-02T00:01:00Z"),
                             (report, "2026-12-27T15:00:03Z"))
        for mode in ("expired", "relative", "followup"):
            self.assertIsNone(scanner.judge_issue(settled, late, mode), mode)

        # A new window opened after the first one was reported (stage 1:
        # `edit --deadline` on an ended task). The booking that follows a
        # verdict is not a follow-up promise, and the earlier report does not
        # settle the new deadline — only the report of the new window does.
        report_one, _marker = agent_cron.build_end_report(
            {**TASK, "enabled": False, "endedAt": "2026-12-20T15:00:00Z"})
        reopened = [(first, "2026-12-01T00:01:00Z"), (report_one, "2026-12-20T15:00:03Z"),
                    (second, "2026-12-21T00:01:00Z")]
        issue = self.issue(*reopened)
        self.assertIsNone(scanner.judge_issue(issue, self.AFTER, "expired"))
        for now in (self.AFTER, late):
            self.assertIsNone(scanner.judge_issue(issue, now, "followup"))
            self.assertIsNone(scanner.judge_issue(issue, now, "relative"))
        finding = scanner.judge_issue(issue, late, "expired")
        self.assertEqual((finding.deadline, finding.confidence),
                         (dt.datetime(2026, 12, 27, 23, 59), "high"))
        issue = self.issue(*reopened, (report, "2026-12-27T15:00:03Z"))
        for mode in ("expired", "relative", "followup"):
            self.assertIsNone(scanner.judge_issue(issue, late, mode), mode)

        # Moved earlier instead: the report comes before the first booking's
        # deadline and still settles the issue.
        sooner = {**TASK, "deadline": "2026-12-10T23:59:00+09:00"}
        second, _marker = agent_cron.build_reservation(sooner, replaces=True)
        report, _marker = agent_cron.build_end_report(
            {**sooner, "enabled": False, "endedAt": "2026-12-10T15:00:00Z"})
        settled = self.issue((first, "2026-12-01T00:01:00Z"), (second, "2026-12-02T00:01:00Z"),
                             (report, "2026-12-10T15:00:03Z"))
        for mode in ("expired", "relative", "followup"):
            self.assertIsNone(scanner.judge_issue(settled, late, mode), mode)


class ScannerReadsWhatTheEnginePostedTests(ReservationHarness):
    """End to end: what the ticks really put on the issue, as the scanner reads it."""

    def test_booking_from_add_then_end_report_from_the_deadline_tick(self) -> None:
        self.booked()
        self.tick("2026-12-01T00:01:00")
        (booking,) = self.bodies()
        issue = {"repo": "example-org/example-repo", "number": 12, "title": "watch",
                 "url": "https://github.com/example-org/example-repo/issues/12", "body": "",
                 "comments": [{"body": booking, "createdAt": "2026-12-01T00:01:02Z",
                               "url": "https://example/c/1"}]}
        after = dt.datetime(2026, 12, 22, 9, 0)
        finding = scanner.judge_issue(issue, after, "expired")
        self.assertEqual((finding.kind, finding.deadline, finding.confidence),
                         ("expired-unjudged", DEADLINE_KST, "high"))
        self.assertEqual(finding.paragraph, "- 종료 일시: 2026-12-20 23:59 KST")

        result = self.tick("2026-12-20T15:00:00")
        self.assertEqual(result["deadlineEnd"]["reports"][0]["state"], "posted")
        _booking, report = self.bodies()
        self.assertIn("- 선언 기한: 2026-12-20 23:59 KST", report.splitlines())
        issue["comments"].append({"body": report, "createdAt": "2026-12-20T15:00:03Z",
                                  "url": "https://example/c/2"})
        for mode in ("expired", "relative", "followup"):
            self.assertIsNone(scanner.judge_issue(issue, after, mode), mode)


if __name__ == "__main__":
    unittest.main()
