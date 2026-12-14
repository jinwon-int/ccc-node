#!/usr/bin/env python3
"""Hermetic tests for the read-only outcome metrics (#3071, roadmap 2027Q1 Q5).

Pins the definitions the monthly numbers depend on: owner-wait intervals are
rebuilt from marker edit history, only intervals that ended inside the window
are summarised, a pull request counts as rework only when a push followed a
green head, and nothing but counts and durations leaves the tool.

If these tests fail, the monthly roadmap numbers would change meaning.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ccc_outcome_metrics as om  # noqa: E402

NOW = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
SINCE = NOW - timedelta(days=30)
SECRET = "UNIQUE-TEXT-SENTINEL owner said something private"


def at(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def marker(waiting: str, extra: str = "") -> str:
    due = " due=2026-12-20" if waiting == "date" else ""  # a date wait without a due is an invalid marker
    return f'<!-- status:v1 waiting={waiting} node=n1{due} next="x" -->\n{extra}'


def edits(*versions: tuple[float, str | None]) -> dict:
    """userContentEdits as GitHub returns them: newest first, the original text included."""
    nodes = [{"editedAt": at(hours), "diff": text} for hours, text in versions]
    return {"totalCount": len(nodes), "nodes": list(reversed(nodes))}


def comment(created: float, body: str, history: dict | None = None) -> dict:
    return {"createdAt": at(created), "body": body, "userContentEdits": history or {"totalCount": 0, "nodes": []}}


def issue(*comments: dict, created: float = 500, closed: float | None = None, body: str = "", bot: bool = False) -> dict:
    return {
        "id": "I_x", "createdAt": at(created), "closedAt": at(closed) if closed is not None else None,
        "state": "CLOSED" if closed is not None else "OPEN", "body": body,
        "author": {"__typename": "Bot" if bot else "User"},
        "userContentEdits": {"totalCount": 0, "nodes": []},
        "comments": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": list(comments)},
    }


def hours(intervals: list[dict]) -> list[float]:
    return [round(i["hours"], 2) for i in intervals]


class OwnerIntervalTests(unittest.TestCase):
    def test_edited_marker_comment_yields_one_interval_from_its_history(self) -> None:
        # One comment, edited in place: owner (10h ago) -> owner again (8h) -> node (4h).
        history = edits((10, marker("owner")), (8, marker("owner", "more")), (4, marker("node")))
        intervals, has_marker, lost = om.owner_intervals(issue(comment(10, marker("node"), history)), now=NOW)
        self.assertEqual(hours(intervals), [6.0], "two owner revisions in a row are one wait, ended by the first other state")
        self.assertEqual(intervals[0]["ended_by"], "marker:node")
        self.assertTrue(has_marker)
        self.assertFalse(lost)

    def test_unedited_comment_uses_its_creation_time_and_stays_open(self) -> None:
        intervals, _, _ = om.owner_intervals(issue(comment(5, marker("owner"))), now=NOW)
        self.assertEqual(hours(intervals), [5.0])
        self.assertEqual(intervals[0]["ended_by"], "open")

    def test_a_newer_marker_in_another_comment_ends_the_wait(self) -> None:
        intervals, _, _ = om.owner_intervals(issue(comment(9, marker("owner")), comment(2, marker("date"))), now=NOW)
        self.assertEqual(hours(intervals), [7.0])
        self.assertEqual(intervals[0]["ended_by"], "marker:date")

    def test_closing_the_issue_ends_the_wait(self) -> None:
        intervals, _, _ = om.owner_intervals(issue(comment(9, marker("owner")), closed=6), now=NOW)
        self.assertEqual(hours(intervals), [3.0])
        self.assertEqual(intervals[0]["ended_by"], "closed")
        # A marker change after the close does not stretch it.
        later = issue(comment(9, marker("owner")), comment(1, marker("node")), closed=6)
        self.assertEqual(hours(om.owner_intervals(later, now=NOW)[0]), [3.0])

    def test_a_marker_written_after_the_close_is_not_a_wait(self) -> None:
        self.assertEqual(om.owner_intervals(issue(comment(2, marker("owner")), closed=6), now=NOW)[0], [])

    def test_issue_body_marker_and_two_separate_waits(self) -> None:
        body_history = edits((30, marker("owner")), (28, marker("node")))
        item = issue(comment(20, marker("owner")), comment(15, marker("node")), body=marker("node"))
        item["userContentEdits"] = body_history
        intervals, _, _ = om.owner_intervals(item, now=NOW)
        self.assertEqual(hours(intervals), [2.0, 5.0])

    def test_removing_the_marker_ends_the_wait(self) -> None:
        history = edits((10, marker("owner")), (7, "marker removed"))
        intervals, _, _ = om.owner_intervals(issue(comment(10, "marker removed", history)), now=NOW)
        self.assertEqual(hours(intervals), [3.0])
        self.assertEqual(intervals[0]["ended_by"], "marker:none")

    def test_an_invalid_marker_does_not_end_the_wait(self) -> None:
        # Same rule as ccc_issue_status.latest(): an invalid marker never erases the last valid one.
        invalid = '<!-- status:v1 waiting=date node=n1 next="no due" -->'
        intervals, _, _ = om.owner_intervals(issue(comment(9, marker("owner")), comment(2, invalid)), now=NOW)
        self.assertEqual(hours(intervals), [9.0])
        self.assertEqual(intervals[0]["ended_by"], "open")

    def test_a_quoted_marker_inside_prose_is_not_a_marker(self) -> None:
        prose = "the marker `<!-- status:v1 waiting=owner -->` goes on its own line"
        intervals, has_marker, _ = om.owner_intervals(issue(comment(5, prose)), now=NOW)
        self.assertEqual(intervals, [])
        self.assertFalse(has_marker)

    def test_deleted_edit_history_is_reported_not_guessed(self) -> None:
        history = edits((10, None), (4, marker("node")))
        intervals, has_marker, lost = om.owner_intervals(issue(comment(10, marker("node"), history)), now=NOW)
        self.assertEqual(intervals, [])
        self.assertTrue(has_marker)
        self.assertTrue(lost)

    def test_owner_wait_keeps_only_waits_that_ended_in_the_window(self) -> None:
        issues = [
            issue(comment(48, marker("owner")), comment(24, marker("node"))),          # 24h, ended in window
            issue(comment(24 * 40, marker("owner")), comment(24 * 35, marker("node"))),  # ended 35 days ago
            issue(comment(24 * 40, marker("owner")), comment(10, marker("date"))),     # started before, ended inside
            issue(comment(3, marker("owner"))),                                         # still open
            issue(comment(48, marker("owner")), comment(24, marker("node")), bot=True),  # bot-authored issue
            issue(comment(5, "no marker here")),
        ]
        result, values = om.owner_wait(issues, since=SINCE, now=NOW)
        self.assertEqual(result["issues_updated"], 5)
        self.assertEqual(result["issues_with_marker"], 4)
        self.assertEqual(result["finished_hours"]["n"], 2)
        self.assertEqual(sorted(round(v) for v in values), [24, 950])
        self.assertEqual(result["finished_hours"]["sum"], 974)
        self.assertEqual(result["ended_by"], {"marker:date": 1, "marker:node": 1})
        self.assertEqual(result["open"], {"n": 1, "max_hours": 3.0})


class LifetimeTests(unittest.TestCase):
    def test_closed_lifetime_and_open_age(self) -> None:
        user, bot = {"__typename": "User"}, {"__typename": "Bot"}
        closed = [
            {"createdAt": at(30), "closedAt": at(20), "stateReason": "COMPLETED", "author": user},
            {"createdAt": at(130), "closedAt": at(30), "stateReason": "NOT_PLANNED", "author": user},
            {"createdAt": at(13), "closedAt": at(10), "stateReason": "COMPLETED", "author": bot},
        ]
        opened = [
            {"createdAt": at(24 * 2), "author": user},
            {"createdAt": at(24 * 45), "author": user},
            {"createdAt": at(24 * 90), "author": bot},
        ]
        result, lifetimes, ages = om.issue_lifetime(closed, opened, now=NOW)
        self.assertEqual(sorted(lifetimes), [10.0, 100.0])
        self.assertEqual(result["closed_hours"]["n"], 2)
        self.assertEqual(result["closed_not_planned"], 1)
        self.assertEqual(result["open_days"], {"n": 2, "median": 45.0, "p90": 45.0, "over_30d": 1})
        self.assertEqual(len(ages), 2)


def suite(conclusion: str | None, done: float = 0.0) -> dict:
    return {"conclusion": conclusion, "updatedAt": at(done)}


def commit(oid: str, *suites: dict, parents: int = 1) -> dict:
    return {"commit": {"oid": oid, "parents": {"totalCount": parents}, "checkSuites": {"nodes": list(suites)}}}


def pull(*commits: dict, reviews: list[dict] | None = None, removed: list[str] | None = None, bot: bool = False, total: int | None = None) -> dict:
    return {
        "author": {"__typename": "Bot" if bot else "User"},
        "reviews": {"nodes": reviews or []},
        "commits": {"totalCount": len(commits) if total is None else total, "nodes": list(commits)},
        "timelineItems": {"nodes": [{"reason": reason} for reason in (removed if removed is not None else ["merged"])]},
    }


class ReworkTests(unittest.TestCase):
    def test_head_verdict(self) -> None:
        self.assertIsNone(om.head_verdict(commit("a")["commit"]), "no check suite: never a pushed head")
        self.assertIsNone(om.head_verdict(commit("a", suite(None))["commit"]), "a suite without a conclusion is not a verdict")
        self.assertEqual(om.head_verdict(commit("a", suite("SUCCESS"), suite("SKIPPED"))["commit"]), "green")
        self.assertEqual(om.head_verdict(commit("a", suite("SUCCESS"), suite("FAILURE"))["commit"]), "red")
        self.assertEqual(om.head_verdict(commit("a", suite("SUCCESS"), suite("CANCELLED"))["commit"]), "undecided")
        self.assertEqual(om.head_verdict(commit("a", suite("CANCELLED"), suite("TIMED_OUT"))["commit"]), "red")

    def test_only_a_push_after_a_green_head_is_rework(self) -> None:
        single = pull(commit("a"), commit("b", suite("SUCCESS")))
        self.assertEqual(om.pr_rework(single), {"after_green": 0, "after_red": 0, "after_undecided": 0, "base_sync": 0})
        ci_fix = pull(commit("a", suite("FAILURE")), commit("b", suite("SUCCESS")))
        self.assertEqual(om.pr_rework(ci_fix)["after_red"], 1)
        self.assertEqual(om.pr_rework(ci_fix)["after_green"], 0)
        changed = pull(commit("a", suite("SUCCESS")), commit("b", suite("FAILURE")), commit("c", suite("SUCCESS")))
        self.assertEqual(om.pr_rework(changed), {"after_green": 1, "after_red": 1, "after_undecided": 0, "base_sync": 0})
        cancelled = pull(commit("a", suite("SUCCESS"), suite("CANCELLED")), commit("b", suite("SUCCESS")))
        self.assertEqual(om.pr_rework(cancelled)["after_undecided"], 1)

    def test_a_merge_commit_after_green_is_a_base_sync_not_rework(self) -> None:
        synced = pull(commit("a", suite("SUCCESS")), commit("m", suite("SUCCESS"), parents=2))
        self.assertEqual(om.pr_rework(synced), {"after_green": 0, "after_red": 0, "after_undecided": 0, "base_sync": 1})

    def test_approval_wait_is_measured_on_the_merged_head(self) -> None:
        pr = pull(
            commit("a", suite("SUCCESS", done=9)),
            commit("b", suite("SUCCESS", done=3), suite("SUCCESS", done=2.5), suite("SUCCESS", done=0.5)),
            reviews=[{"submittedAt": at(8), "commit": {"oid": "a"}}, {"submittedAt": at(2), "commit": {"oid": "b"}}],
        )
        self.assertEqual(round(om.approval_wait_minutes(pr)), 30, "last green suite before the approval -> approval")
        self.assertIsNone(om.approval_wait_minutes(pull(commit("b", suite("SUCCESS")))), "no approval on the head")
        early = pull(commit("b", suite("SUCCESS", done=1)), reviews=[{"submittedAt": at(2), "commit": {"oid": "b"}}])
        self.assertIsNone(om.approval_wait_minutes(early), "approved before any suite passed: no wait to measure")

    def test_rework_rate_counts_pull_requests_not_pushes(self) -> None:
        prs = [
            pull(commit("a", suite("SUCCESS")), commit("b", suite("SUCCESS")), commit("c", suite("SUCCESS"))),  # 2 pushes, 1 PR
            pull(commit("a", suite("FAILURE")), commit("b", suite("SUCCESS")), removed=["merged"]),
            pull(commit("a", suite("SUCCESS")), removed=["failed_checks", "merged"]),
            pull(commit("a", suite("SUCCESS")), total=140),
            pull(commit("a", suite("SUCCESS")), commit("b", suite("SUCCESS")), bot=True),
        ]
        result, _ = om.rework(prs)
        self.assertEqual(result["merged_prs"], 4, "bot pull requests are left out")
        self.assertEqual(result["prs_changed_after_green"], 1)
        self.assertEqual(result["rate"], 0.25)
        self.assertEqual(result["pushes_after_green"], 2)
        self.assertEqual(result["pushes_after_failed_ci"], 1)
        self.assertEqual(result["prs_evicted_from_queue"], 1)
        self.assertEqual(result["prs_with_truncated_commits"], 1)


class StatsTests(unittest.TestCase):
    def test_percentile_and_summary(self) -> None:
        self.assertIsNone(om.percentile([], 0.5))
        self.assertEqual(om.percentile([3, 1, 2], 0.5), 2)
        self.assertEqual(om.percentile(range(1, 11), 0.9), 10)
        self.assertEqual(om.summarize([]), {"n": 0, "median": None, "p90": None, "max": None})
        self.assertEqual(om.summarize([1.26, 2.0], total=True), {"n": 2, "median": 2.0, "p90": 2.0, "max": 2.0, "sum": 3})


def fake_fetch(calls: list[tuple[str, dict]]):
    """A GitHub stand-in: one repository, two pages of marked issues, one issue with a second comment page."""
    first = issue(comment(48, marker("owner", SECRET)), created=100)
    first["comments"]["pageInfo"] = {"hasNextPage": True, "endCursor": "c1"}
    second = issue(comment(20, marker("owner")), closed=15)

    def fetch(query: str, variables: dict[str, str]) -> dict:
        calls.append((query, dict(variables)))
        search = variables.get("q", "")
        if query == om.ISSUE_COMMENTS_QUERY:
            return {"node": {"comments": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [comment(24, marker("node"))]}}}
        if query == om.ISSUE_MARKER_QUERY:
            if "after" not in variables:
                return {"search": {"issueCount": 2, "pageInfo": {"hasNextPage": True, "endCursor": "p2"}, "nodes": [first]}}
            return {"search": {"issueCount": 2, "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [second, None]}}
        if query == om.ISSUE_DATES_QUERY and "is:closed" in search:
            nodes = [
                {"createdAt": at(50), "closedAt": at(10), "stateReason": "COMPLETED", "author": {"__typename": "User"}},
                # Same calendar day as the window start but before it: the date-granular search returns it.
                {"createdAt": at(24 * 40), "closedAt": at(24 * 30 + 2), "stateReason": "COMPLETED", "author": {"__typename": "User"}},
            ]
            return {"search": {"issueCount": 2, "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}
        if query == om.ISSUE_DATES_QUERY:
            return {"search": {"issueCount": 1200, "pageInfo": {"hasNextPage": False, "endCursor": None},
                               "nodes": [{"createdAt": at(24 * 60), "author": {"__typename": "User"}}]}}
        if query == om.PR_QUERY:
            prs = [pull(commit("a", suite("SUCCESS")), commit("b", suite("SUCCESS"))), pull(commit("a", suite("SUCCESS")))]
            return {"search": {"issueCount": 2, "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": prs}}
        raise AssertionError("unexpected query")

    return fetch


class MeasureTests(unittest.TestCase):
    def run_measure(self) -> tuple[dict, list[tuple[str, dict]]]:
        calls: list[tuple[str, dict]] = []
        return om.measure(["o/r"], days=30, now=NOW, fetch=fake_fetch(calls)), calls

    def test_measure_pages_searches_and_comments(self) -> None:
        result, calls = self.run_measure()
        repo = result["repos"]["o/r"]
        # first: owner 48h ago -> node 24h ago (the marker that ends it is on the SECOND comment page).
        self.assertEqual(repo["owner_wait"]["finished_hours"], {"n": 2, "median": 24.0, "p90": 24.0, "max": 24.0, "sum": 29})
        self.assertEqual(repo["owner_wait"]["ended_by"], {"closed": 1, "marker:node": 1})
        self.assertEqual(repo["owner_wait"]["open"]["n"], 0)
        self.assertEqual(sum(1 for q, _ in calls if q == om.ISSUE_COMMENTS_QUERY), 1)
        self.assertEqual(sum(1 for q, _ in calls if q == om.ISSUE_MARKER_QUERY), 2)
        self.assertEqual(repo["issue_lifetime"]["closed_hours"]["n"], 1, "an issue closed before the window start is dropped")
        self.assertEqual(repo["issue_lifetime"]["open_days"]["over_30d"], 1)
        self.assertEqual(repo["rework"]["rate"], 0.5)
        self.assertTrue(repo["search_capped"], "a search over GitHub's 1000-result cap is flagged")
        self.assertEqual(result["totals"]["rework_rate"], 0.5)
        self.assertEqual(result["window"], {"days": 30, "since": "2026-11-09T12:00:00Z", "until": "2026-12-09T12:00:00Z"})

    def test_search_window_and_scope(self) -> None:
        _, calls = self.run_measure()
        searches = sorted(v["q"] for _, v in calls if "q" in v and "after" not in v)
        self.assertEqual(searches, [
            "repo:o/r is:issue is:closed closed:>=2026-11-09",
            "repo:o/r is:issue is:open",
            "repo:o/r is:issue updated:>=2026-11-09",
            "repo:o/r is:pr is:merged merged:>=2026-11-09",
        ])

    def test_no_text_or_identity_leaves_the_tool(self) -> None:
        result, _ = self.run_measure()
        dumped = json.dumps(result, ensure_ascii=False) + om.render_markdown(result)
        self.assertNotIn("SENTINEL", dumped)
        self.assertNotIn("status:v1", dumped)
        for query in (om.ISSUE_MARKER_QUERY, om.ISSUE_COMMENTS_QUERY, om.ISSUE_DATES_QUERY, om.PR_QUERY):
            for field in ("title", "login", "number", "bodyText", "url"):
                self.assertNotRegex(query, rf"\b{field}\b", f"the query must not ask for {field}")
        self.assertNotIn("body", om.ISSUE_DATES_QUERY + om.PR_QUERY, "bodies are fetched only where the marker lives")

    def test_markdown_has_the_three_tables_and_the_limits(self) -> None:
        result, _ = self.run_measure()
        text = om.render_markdown(result)
        for needle in ("**1. 소유자 차례 구간**", "**2. 이슈 수명**", "**3. 재작업률**", "| r | 2 / 2 | 2 | 24.0h |", "50.0%", "- 한계:", "1000건을 넘어"):
            self.assertIn(needle, text)

    def test_cli_json_markdown_and_failures(self) -> None:
        calls: list[tuple[str, dict]] = []
        with patch.object(om, "gh_graphql", fake_fetch(calls)), patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(om.main(["measure", "--repo", "o/r", "--repo", "o/r"]), 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result["kind"], "ccc-outcome-metrics")
        self.assertEqual(list(result["repos"]), ["o/r"], "a repeated --repo is measured once")
        self.assertEqual(result["repos"]["o/r"]["rework"]["merged_prs"], 2, "the CLI went through the patched fetch, not the network")
        self.assertEqual(sum(1 for q, _ in calls if q == om.PR_QUERY), 1)
        with patch.object(om, "gh_graphql", fake_fetch([])), patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(om.main(["measure", "--repo", "o/r", "--markdown"]), 0)
        self.assertIn("**3. 재작업률**", out.getvalue())

        def broken(query: str, variables: dict[str, str]) -> dict:
            raise om.MetricsError("gh_failed", {"rc": 1})

        with patch.object(om, "gh_graphql", broken), patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(om.main(["measure", "--repo", "o/r"]), 2)
        self.assertEqual(json.loads(out.getvalue()), {"ok": False, "code": "gh_failed", "detail": {"rc": 1}})

        def leaky(query: str, variables: dict[str, str]) -> dict:
            raise ValueError(SECRET)

        with patch.object(om, "gh_graphql", leaky), patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(om.main(["measure", "--repo", "o/r"]), 2)
        self.assertEqual(json.loads(out.getvalue()), {"ok": False, "code": "ValueError"})
        with self.assertRaises(SystemExit), patch("sys.stderr", new_callable=io.StringIO):
            om.main(["measure", "--repo", "not a repo"])


if __name__ == "__main__":
    unittest.main()
