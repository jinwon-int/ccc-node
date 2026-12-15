#!/usr/bin/env python3
"""Watch one GitHub issue or pull request for state changes (#3102 stage 3).

The read adapter for deadline watches: an agent-cron ``command`` task runs it
on a schedule, and the task's own ``deadline`` / ``trackingIssue`` / ``onEnd``
fields reserve, end and report the watch (stages 1 and 2). This script only
reads, remembers what it saw, and prints one line when something changed:

    BASELINE owner/repo#12 kind=pr state=OPEN labels=2 comments=5 review=REVIEW_REQUIRED
    UNCHANGED owner/repo#12
    CHANGED owner/repo#12 state OPEN->MERGED; labels +ready -wip; comments 5->7 last=2026-12-15T09:00:00Z
    READ-FAILED owner/repo#12 reason=auth runs=1/3
    RECOVERED owner/repo#12 after 3 failed reads

What it reads (one ``gh api graphql`` call, metadata only): open / closed /
merged state, label names, the number of conversation comments and the time
of the newest one, and for a pull request the review decision. Comment bodies,
titles and authors are never read into the state file or printed.

Paging rules (state kept in a small owner-only JSON file, ``--state-file``):

- The first run stores a baseline and exits 0.
- A change in a watched field (``--watch``, default all) exits 1 once; the
  stored snapshot then moves to the new state, so the same change never pages
  twice. Changes in unwatched fields update the snapshot silently.
- A failed read keeps the last snapshot and exits 0 until the
  ``--fail-runs``-th (default 3) consecutive failure, which exits 1 once.
  Further failures stay quiet; the first good read after that alert pages
  ``RECOVERED`` once.

Suggested task (see docs/agent-cron.md "Reading a GitHub issue or PR"):
``--notify owner-on-failure --failure-tier notice --failure-alert-after 0``,
so each exit 1 is one notice, never an action page that waits for ``ok``.

Exit codes: 0 nothing to report, 1 report (change, read-failure threshold or
recovery), 2 usage/configuration error (bad target, ``gh`` missing, state file
for another target or not writable).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

EXIT_OK = 0
EXIT_REPORT = 1
EXIT_USAGE = 2
STATE_VERSION = 1
WATCH_FIELDS = ("state", "labels", "comments", "review")
TARGET_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#([1-9][0-9]{0,9})$")
LABEL_MAX = 100
LABEL_CHARS = 50
DEFAULT_TIMEOUT = 30

QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issueOrPullRequest(number: $number) {
      __typename
      ... on Issue {
        state
        labels(first: 100) { nodes { name } }
        comments(last: 1) { totalCount nodes { createdAt } }
      }
      ... on PullRequest {
        state
        reviewDecision
        labels(first: 100) { nodes { name } }
        comments(last: 1) { totalCount nodes { createdAt } }
      }
    }
  }
}
"""


class UsageError(Exception):
    """Bad flags or configuration (exit 2)."""


class ReadError(Exception):
    """GitHub could not be read this run; ``reason`` is a short class, never raw output."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Target:
    owner: str
    name: str
    number: int

    def __str__(self) -> str:
        return f"{self.owner}/{self.name}#{self.number}"


def parse_target(raw: str) -> Target:
    m = TARGET_RE.match(raw or "")
    if not m:
        raise UsageError(f"--target must be owner/repo#N, got {raw!r}")
    return Target(m.group(1), m.group(2), int(m.group(3)))


def parse_watch(raw: str) -> tuple[str, ...]:
    fields = tuple(dict.fromkeys(f.strip() for f in raw.split(",") if f.strip()))
    bad = [f for f in fields if f not in WATCH_FIELDS]
    if not fields or bad:
        raise UsageError(f"--watch takes a comma list of {','.join(WATCH_FIELDS)}")
    return fields


# ---------------------------------------------------------------------------
# Reading GitHub
# ---------------------------------------------------------------------------

_GH_REASONS = (
    (re.compile(r"Could not resolve to (an issue or pull request|a Repository)", re.I), "not-found"),
    (re.compile(r"HTTP 401|Bad credentials|gh auth login|authentication", re.I), "auth"),
    (re.compile(r"rate limit", re.I), "rate-limited"),
    (re.compile(r"HTTP 5\d\d|Bad Gateway|Service Unavailable", re.I), "server-error"),
    (re.compile(r"could not connect|connection refused|no such host|i/o timeout|TLS handshake", re.I),
     "unreachable"),
)


def classify_gh_error(stderr: str) -> str:
    for pattern, reason in _GH_REASONS:
        if pattern.search(stderr or ""):
            return reason
    return "gh-error"


def gh_fetch(target: Target, timeout: int) -> dict[str, Any]:
    """The raw GraphQL node for ``target``. Raises ReadError (or UsageError if gh is missing)."""
    argv = ["gh", "api", "graphql", "-f", f"query={QUERY}", "-F", f"owner={target.owner}",
            "-F", f"name={target.name}", "-F", f"number={target.number}"]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError as exc:
        raise UsageError("gh is not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise ReadError("timeout") from exc
    if done.returncode != 0:
        raise ReadError(classify_gh_error(done.stderr))
    try:
        payload = json.loads(done.stdout)
        node = payload["data"]["repository"]["issueOrPullRequest"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ReadError("bad-response") from exc
    if not isinstance(node, dict):
        raise ReadError("not-found")
    return node


def _clean_label(name: Any) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]", "", str(name))
    return text[:LABEL_CHARS]


def snapshot_of(node: dict[str, Any]) -> dict[str, Any]:
    """Body-free snapshot of one issue/PR node. Raises ReadError on an unexpected shape."""
    try:
        kind = {"Issue": "issue", "PullRequest": "pr"}[node["__typename"]]
        state = str(node["state"])
        labels = sorted({_clean_label(n["name"]) for n in node["labels"]["nodes"]})[:LABEL_MAX]
        comments = node["comments"]
        count = int(comments["totalCount"])
        last_nodes = comments["nodes"] or []
        last = str(last_nodes[-1]["createdAt"]) if last_nodes else None
    except (KeyError, TypeError, ValueError) as exc:
        raise ReadError("bad-response") from exc
    if state not in ("OPEN", "CLOSED", "MERGED"):
        raise ReadError("bad-response")
    snap: dict[str, Any] = {
        "kind": kind,
        "state": state,
        "labels": labels,
        "comments": count,
        "lastCommentAt": last,
    }
    if kind == "pr":
        review = node.get("reviewDecision")
        snap["review"] = str(review) if review else None
    return snap


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

def fresh_state(target: Target) -> dict[str, Any]:
    return {"version": STATE_VERSION, "target": str(target), "snapshot": None,
            "readFailures": 0, "failureReported": False}


def load_state(path: str, target: Target, warn: Callable[[str], None]) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return fresh_state(target)
    except (OSError, UnicodeDecodeError, ValueError):
        warn("WARN state-reset reason=corrupt")
        return fresh_state(target)
    if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
        warn("WARN state-reset reason=bad-shape")
        return fresh_state(target)
    if data.get("target") != str(target):
        # One state file per watch: never compare one item against another's snapshot.
        raise UsageError(f"--state-file belongs to {data.get('target')!r}, not {str(target)!r}")
    return data


def save_state(path: str, state: dict[str, Any]) -> None:
    """Atomic owner-only write: temp file in the same dir, fsync, rename."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".github-item-watch.", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, sort_keys=True, separators=(",", ":"))
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Comparing
# ---------------------------------------------------------------------------

def describe_changes(old: dict[str, Any], new: dict[str, Any], watch: tuple[str, ...]) -> list[str]:
    parts: list[str] = []
    if "state" in watch and old.get("state") != new.get("state"):
        parts.append(f"state {old.get('state')}->{new.get('state')}")
    if "labels" in watch and old.get("labels") != new.get("labels"):
        before, after = set(old.get("labels") or []), set(new.get("labels") or [])
        diff = [f"+{x}" for x in sorted(after - before)] + [f"-{x}" for x in sorted(before - after)]
        parts.append("labels " + " ".join(diff))
    if "comments" in watch and (old.get("comments"), old.get("lastCommentAt")) != (
            new.get("comments"), new.get("lastCommentAt")):
        parts.append(f"comments {old.get('comments')}->{new.get('comments')} "
                     f"last={new.get('lastCommentAt') or '-'}")
    if "review" in watch and new.get("kind") == "pr" and old.get("review") != new.get("review"):
        parts.append(f"review {old.get('review') or '-'}->{new.get('review') or '-'}")
    return parts


def baseline_line(target: Target, snap: dict[str, Any]) -> str:
    line = (f"BASELINE {target} kind={snap['kind']} state={snap['state']} "
            f"labels={len(snap['labels'])} comments={snap['comments']}")
    if snap["kind"] == "pr":
        line += f" review={snap.get('review') or '-'}"
    return line


@dataclass
class Settings:
    target: Target
    state_file: str
    watch: tuple[str, ...]
    fail_runs: int
    timeout: int


def run_once(cfg: Settings, fetch: Callable[[Target, int], dict[str, Any]],
             out: Callable[[str], None], warn: Callable[[str], None],
             now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> int:
    state = load_state(cfg.state_file, cfg.target, warn)
    try:
        snap = snapshot_of(fetch(cfg.target, cfg.timeout))
    except ReadError as err:
        state["readFailures"] = int(state.get("readFailures") or 0) + 1
        state["lastError"] = err.reason
        runs = state["readFailures"]
        report = runs >= cfg.fail_runs and not state.get("failureReported")
        if report:
            state["failureReported"] = True
        save_state(cfg.state_file, state)
        tail = " (already reported)" if runs > cfg.fail_runs else ""
        out(f"READ-FAILED {cfg.target} reason={err.reason} runs={runs}/{cfg.fail_runs}{tail}")
        return EXIT_REPORT if report else EXIT_OK

    lines: list[str] = []
    failed_before = int(state.get("readFailures") or 0)
    if state.get("failureReported"):
        lines.append(f"RECOVERED {cfg.target} after {failed_before} failed reads")
    old = state.get("snapshot")
    if old is None:
        lines.append(baseline_line(cfg.target, snap))
        changes: list[str] = []
    else:
        changes = describe_changes(old, snap, cfg.watch)
        lines.append(f"CHANGED {cfg.target} " + "; ".join(changes) if changes else f"UNCHANGED {cfg.target}")
    report = bool(changes) or bool(state.get("failureReported"))
    state.update(snapshot=snap, readFailures=0, failureReported=False,
                 seenAt=now().strftime("%Y-%m-%dT%H:%M:%SZ"))
    state.pop("lastError", None)
    save_state(cfg.state_file, state)
    for line in lines:
        out(line)
    return EXIT_REPORT if report else EXIT_OK


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:  # report as a usage error (exit 2) without argparse's banner
        raise UsageError(message)


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(description=(__doc__ or "").split("\n\n")[0],
                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--target", required=True, help="owner/repo#N (an issue or a pull request)")
    p.add_argument("--state-file", required=True, help="owner-only JSON file, one per watch")
    p.add_argument("--watch", default=",".join(WATCH_FIELDS),
                   help=f"fields that page when they change (default {','.join(WATCH_FIELDS)})")
    p.add_argument("--fail-runs", type=int, default=3,
                   help="consecutive failed reads before one report (default 3)")
    p.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="gh timeout in seconds")
    return p


def parse_settings(argv: list[str] | None) -> Settings:
    args = build_parser().parse_args(argv)
    if not 1 <= args.fail_runs <= 100:
        raise UsageError("--fail-runs must be in 1..100")
    if not 1 <= args.timeout <= 600:
        raise UsageError("--timeout must be in 1..600")
    return Settings(target=parse_target(args.target), state_file=args.state_file,
                    watch=parse_watch(args.watch), fail_runs=args.fail_runs, timeout=args.timeout)


def main(argv: list[str] | None = None) -> int:
    def out(line: str) -> None:
        print(line, flush=True)

    def warn(line: str) -> None:
        print(line, file=sys.stderr, flush=True)

    try:
        cfg = parse_settings(argv)
        return run_once(cfg, gh_fetch, out, warn)
    except UsageError as err:
        warn(f"github-item-watch: {err}")
        return EXIT_USAGE
    except OSError as err:
        warn(f"github-item-watch: state file not writable ({err.__class__.__name__})")
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
