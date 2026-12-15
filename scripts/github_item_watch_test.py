#!/usr/bin/env python3
"""Unit tests for scripts/github-item-watch.py (#3102 stage 3).

Hermetic: GitHub is a fixture-backed fake fetcher or a stub ``gh`` on PATH
(no network). scripts/github-item-watch.test.sh runs this file.
"""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("github_item_watch", HERE / "github-item-watch.py")
assert _spec and _spec.loader
watch: Any = importlib.util.module_from_spec(_spec)
sys.modules["github_item_watch"] = watch
_spec.loader.exec_module(watch)

T = watch.parse_target("example-org/example-repo#12")
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)


def pr_node(state="OPEN", labels=("wip",), comments=5, last="2026-12-15T08:00:00Z",
            review="REVIEW_REQUIRED", **extra: Any) -> dict[str, Any]:
    node = {
        "__typename": "PullRequest",
        "state": state,
        "reviewDecision": review,
        "labels": {"nodes": [{"name": n} for n in labels]},
        "comments": {"totalCount": comments, "nodes": [{"createdAt": last}] if comments else []},
    }
    node.update(extra)
    return node


def issue_node(state="OPEN", labels=(), comments=0, last=None) -> dict[str, Any]:
    return {
        "__typename": "Issue",
        "state": state,
        "labels": {"nodes": [{"name": n} for n in labels]},
        "comments": {"totalCount": comments, "nodes": [{"createdAt": last}] if last else []},
    }


class Harness:
    """Runs run_once against a queue of fake responses (a node dict or a ReadError reason)."""

    def __init__(self, tmp: str, **cfg: Any) -> None:
        self.state_file = os.path.join(tmp, "watch", "state.json")
        self.cfg = watch.Settings(target=cfg.pop("target", T), state_file=self.state_file,
                                  watch=cfg.pop("watch", watch.WATCH_FIELDS),
                                  fail_runs=cfg.pop("fail_runs", 3), timeout=5)
        self.responses: list[Any] = []
        self.out: list[str] = []
        self.warn: list[str] = []

    def fetch(self, target: Any, timeout: int) -> dict[str, Any]:
        item = self.responses.pop(0)
        if isinstance(item, str):
            raise watch.ReadError(item)
        return item

    def run(self, response: Any) -> int:
        self.responses.append(response)
        self.out.clear()
        return watch.run_once(self.cfg, self.fetch, self.out.append, self.warn.append, lambda: NOW)

    def state(self) -> dict[str, Any]:
        with open(self.state_file, encoding="utf-8") as fh:
            return json.load(fh)


class ParseTest(unittest.TestCase):
    def test_target_and_watch(self) -> None:
        self.assertEqual(str(T), "example-org/example-repo#12")
        for bad in ("", "repo#1", "a/b#0", "a/b#x", "a/b", "a b/c#1", "a/b#1 ", "a/b/c#1"):
            with self.assertRaises(watch.UsageError, msg=bad):
                watch.parse_target(bad)
        self.assertEqual(watch.parse_watch("state, labels,state"), ("state", "labels"))
        for bad in ("", "body", "state,title"):
            with self.assertRaises(watch.UsageError, msg=bad):
                watch.parse_watch(bad)

    def test_settings_bounds(self) -> None:
        base = ["--target", str(T), "--state-file", "/tmp/s.json"]
        self.assertEqual(watch.parse_settings(base).fail_runs, 3)
        for extra in (["--fail-runs", "0"], ["--timeout", "0"], ["--bogus"]):
            with self.assertRaises(watch.UsageError, msg=extra):
                watch.parse_settings(base + extra)

    def test_query_is_read_only_and_asks_for_no_body(self) -> None:
        q = watch.QUERY
        self.assertTrue(q.lstrip().startswith("query("))
        self.assertNotIn("mutation", q)
        for word in ("body", "title", "author"):
            self.assertNotIn(word, q)


class SnapshotTest(unittest.TestCase):
    def test_pr_and_issue_snapshots_are_metadata_only(self) -> None:
        snap = watch.snapshot_of(pr_node(labels=("b", "a", "a"), body="SECRET-BODY", title="T"))
        self.assertEqual(snap, {"kind": "pr", "state": "OPEN", "labels": ["a", "b"], "comments": 5,
                                "lastCommentAt": "2026-12-15T08:00:00Z", "review": "REVIEW_REQUIRED"})
        self.assertEqual(watch.snapshot_of(issue_node()), {"kind": "issue", "state": "OPEN", "labels": [],
                                                           "comments": 0, "lastCommentAt": None})
        self.assertEqual(watch.snapshot_of(pr_node(review=None))["review"], None)
        self.assertEqual(watch.snapshot_of(pr_node(labels=("x\x1b[31my" + "z" * 80,)))["labels"],
                         ["x[31my" + "z" * 44])

    def test_unexpected_shapes_are_read_errors(self) -> None:
        for node in ({}, {"__typename": "Discussion"}, pr_node(state="DRAFT"),
                     {**pr_node(), "labels": None}, {**pr_node(), "comments": {"totalCount": "x"}}):
            with self.assertRaises(watch.ReadError):
                watch.snapshot_of(node)


class RunTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.h = Harness(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_baseline_then_quiet_and_owner_only_state(self) -> None:
        self.assertEqual(self.h.run(pr_node(body="SECRET-BODY")), 0)
        self.assertEqual(self.h.out, [f"BASELINE {T} kind=pr state=OPEN labels=1 comments=5 "
                                      "review=REVIEW_REQUIRED"])
        mode = stat.S_IMODE(os.stat(self.h.state_file).st_mode)
        self.assertEqual(mode, 0o600)
        raw = Path(self.h.state_file).read_text(encoding="utf-8")
        self.assertNotIn("SECRET-BODY", raw)
        self.assertEqual(self.h.state()["seenAt"], "2026-12-15T09:00:00Z")
        self.assertEqual(self.h.run(pr_node()), 0)
        self.assertEqual(self.h.out, [f"UNCHANGED {T}"])

    def test_each_change_pages_once(self) -> None:
        self.h.run(pr_node())
        self.assertEqual(self.h.run(pr_node(state="MERGED", labels=("ready",), comments=7,
                                            last="2026-12-15T08:30:00Z", review="APPROVED")), 1)
        self.assertEqual(self.h.out, [
            f"CHANGED {T} state OPEN->MERGED; labels +ready -wip; "
            "comments 5->7 last=2026-12-15T08:30:00Z; review REVIEW_REQUIRED->APPROVED"])
        self.assertEqual(self.h.run(pr_node(state="MERGED", labels=("ready",), comments=7,
                                            last="2026-12-15T08:30:00Z", review="APPROVED")), 0)
        self.assertEqual(self.h.out, [f"UNCHANGED {T}"])

    def test_a_new_comment_with_the_same_count_still_counts(self) -> None:
        # one comment deleted and another added between two reads
        self.h.run(pr_node())
        self.assertEqual(self.h.run(pr_node(last="2026-12-15T08:45:00Z")), 1)
        self.assertEqual(self.h.out, [f"CHANGED {T} comments 5->5 last=2026-12-15T08:45:00Z"])

    def test_unwatched_fields_update_silently(self) -> None:
        h = Harness(self._tmp.name, watch=("state",))
        h.run(pr_node())
        self.assertEqual(h.run(pr_node(labels=("x",), comments=9, review="APPROVED")), 0)
        self.assertEqual(h.out, [f"UNCHANGED {T}"])
        self.assertEqual(h.state()["snapshot"]["comments"], 9)
        self.assertEqual(h.run(pr_node(state="CLOSED", labels=("x",), comments=9, review="APPROVED")), 1)
        self.assertEqual(h.out, [f"CHANGED {T} state OPEN->CLOSED"])

    def test_read_failures_page_once_at_the_threshold_then_recover(self) -> None:
        self.h.run(pr_node())
        self.assertEqual(self.h.run("auth"), 0)
        self.assertEqual(self.h.out, [f"READ-FAILED {T} reason=auth runs=1/3"])
        self.assertEqual(self.h.run("timeout"), 0)
        self.assertEqual(self.h.run("timeout"), 1)
        self.assertEqual(self.h.out, [f"READ-FAILED {T} reason=timeout runs=3/3"])
        self.assertEqual(self.h.run("timeout"), 0)
        self.assertEqual(self.h.out, [f"READ-FAILED {T} reason=timeout runs=4/3 (already reported)"])
        self.assertEqual(self.h.state()["snapshot"]["state"], "OPEN", "a failed read keeps the last snapshot")
        self.assertEqual(self.h.run(pr_node(state="CLOSED")), 1)
        self.assertEqual(self.h.out, [f"RECOVERED {T} after 4 failed reads", f"CHANGED {T} state OPEN->CLOSED"])
        state = self.h.state()
        self.assertEqual((state["readFailures"], state["failureReported"]), (0, False))
        self.assertNotIn("lastError", state)
        self.assertEqual(self.h.run(pr_node(state="CLOSED")), 0)

    def test_failures_below_the_threshold_clear_quietly(self) -> None:
        self.h.run(pr_node())
        self.h.run("server-error")
        self.h.run("server-error")
        self.assertEqual(self.h.run(pr_node()), 0)
        self.assertEqual(self.h.out, [f"UNCHANGED {T}"])
        self.assertEqual(self.h.state()["readFailures"], 0)

    def test_failures_before_the_first_read_then_baseline(self) -> None:
        h = Harness(self._tmp.name, fail_runs=1)
        self.assertEqual(h.run("not-found"), 1)
        self.assertIsNone(h.state()["snapshot"])
        self.assertEqual(h.run(issue_node()), 1)
        self.assertEqual(h.out, [f"RECOVERED {T} after 1 failed reads",
                                 f"BASELINE {T} kind=issue state=OPEN labels=0 comments=0"])

    def test_state_file_of_another_target_is_refused(self) -> None:
        self.h.run(pr_node())
        other = Harness(self._tmp.name, target=watch.parse_target("example-org/example-repo#13"))
        with self.assertRaises(watch.UsageError):
            other.run(pr_node())

    def test_corrupt_state_resets_with_a_warning(self) -> None:
        os.makedirs(os.path.dirname(self.h.state_file), exist_ok=True)
        Path(self.h.state_file).write_text("{not json", encoding="utf-8")
        self.assertEqual(self.h.run(pr_node()), 0)
        self.assertEqual(self.h.warn, ["WARN state-reset reason=corrupt"])
        self.assertTrue(self.h.out[0].startswith("BASELINE "))


class GhTest(unittest.TestCase):
    """gh_fetch against a stub ``gh`` on PATH."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.bin = os.path.join(self._tmp.name, "bin")
        os.mkdir(self.bin)
        self._path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{self.bin}:{self._path}"
        self.argv_log = os.path.join(self._tmp.name, "argv")

    def tearDown(self) -> None:
        os.environ["PATH"] = self._path
        self._tmp.cleanup()

    def stub(self, stdout: str = "", stderr: str = "", rc: int = 0, sleep: int = 0) -> None:
        script = os.path.join(self.bin, "gh")
        Path(script).write_text(
            "#!/usr/bin/env bash\n"
            f"printf '%s\\n' \"$@\" > {json.dumps(self.argv_log)}\n"
            f"sleep {sleep}\n"
            f"printf '%s' {json.dumps(stdout)}\n"
            f"printf '%s' {json.dumps(stderr)} >&2\n"
            f"exit {rc}\n", encoding="utf-8")
        os.chmod(script, 0o755)

    def test_reads_one_graphql_query_with_the_target_as_variables(self) -> None:
        self.stub(json.dumps({"data": {"repository": {"issueOrPullRequest": pr_node()}}}))
        node = watch.gh_fetch(T, 5)
        self.assertEqual(node["state"], "OPEN")
        argv = Path(self.argv_log).read_text(encoding="utf-8").split("\n")
        self.assertEqual(argv[:3], ["api", "graphql", "-f"])
        for var in ("owner=example-org", "name=example-repo", "number=12"):
            self.assertIn(var, argv)
        self.assertNotIn("-X", argv)

    def test_failures_become_short_reasons_never_raw_output(self) -> None:
        cases = [
            ("HTTP 401: Bad credentials (https://api.github.com/graphql)", 1, "auth"),
            ("GraphQL: Could not resolve to an issue or pull request with the number of 12.", 1, "not-found"),
            ("API rate limit exceeded for user", 1, "rate-limited"),
            ("HTTP 502: Bad Gateway", 1, "server-error"),
            ("something unexpected TOKEN-SENTINEL", 1, "gh-error"),
        ]
        for stderr, rc, reason in cases:
            self.stub(stderr=stderr, rc=rc)
            with self.assertRaises(watch.ReadError) as ctx:
                watch.gh_fetch(T, 5)
            self.assertEqual(ctx.exception.reason, reason, stderr)
            self.assertNotIn("SENTINEL", str(ctx.exception))
        self.stub(stdout="not json")
        with self.assertRaises(watch.ReadError) as ctx:
            watch.gh_fetch(T, 5)
        self.assertEqual(ctx.exception.reason, "bad-response")
        self.stub(stdout=json.dumps({"data": {"repository": {"issueOrPullRequest": None}}}))
        with self.assertRaises(watch.ReadError) as ctx:
            watch.gh_fetch(T, 5)
        self.assertEqual(ctx.exception.reason, "not-found")

    def test_timeout_and_missing_gh(self) -> None:
        self.stub(sleep=3)
        with self.assertRaises(watch.ReadError) as ctx:
            watch.gh_fetch(T, 1)
        self.assertEqual(ctx.exception.reason, "timeout")
        os.environ["PATH"] = self._tmp.name  # no gh anywhere
        with self.assertRaises(watch.UsageError):
            watch.gh_fetch(T, 5)


if __name__ == "__main__":
    unittest.main()
