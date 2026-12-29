#!/usr/bin/env python3
"""Why did CI fail? One read-only summary of a PR's or a run's failed jobs.

    ccc_ci_fail.py OWNER/REPO --pr N   [--history 8]
    ccc_ci_fail.py OWNER/REPO --run ID [--history 8]

For every failed job it prints the failed step, the names of the failed tests,
the first error lines and the lines right before the job stopped. Each test name
is then looked up in recent failed runs of the same workflow on OTHER branches:
a hit means a flaky test or the same mistake elsewhere, so read that one too.

Exit codes: 0 a failure was read · 1 no failed job · 2 usage · 3 something could
not be read (which is NOT "no cause").

Logs come from the REST job-log endpoint, not `gh run view --log-failed`: gh
2.45 prints nothing for it and still exits 0, and gh 2.108 refuses the raw log
because of its colour codes unless told otherwise. The failed step is cut out of
the job log by the step's own start and end time.

Only `gh` GET requests. Nothing is re-run, commented on or written.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta
from typing import Any, NamedTuple

GH_TIMEOUT = 90
MAX_TESTS = 12
MAX_ERRORS = 8
TAIL_LINES = 8
HISTORY_JOBS = 3

FAILED = {"failure", "timed_out", "startup_failure"}
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
STAMP = re.compile(r"^\ufeff?(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\S*Z ?")
RUN_URL = re.compile(r"/actions/runs/(\d+)")

TEST_NAMES = tuple(
    re.compile(pattern)
    for pattern in (
        r"FAILED (\S+::[^\s]+)",  # pytest
        r"error: -\[\w+\.(\w+ \w+)\]",  # XCTest
        r"^\s*(\w+Tests?\.test\w+\(\))",  # xcodebuild "Failing tests:" list
        r"^not ok \d+ - (.+)$",  # TAP
        r"^\s*--- FAIL: (\S+)",  # go test
        r"(\S+\.test\.(?:sh|mjs|js|ts))\b.*(?:FAIL|failed)",
        r"^FAIL: (test\S* \(\S+?)[ )]",  # unittest
        r"^test (\S+) \.\.\. FAILED",  # cargo
        r"^FAIL: (\S.+)$",
        r"^\s*✖ (.+?)(?: \([\d.]+ms\))?$",  # node --test
    )
)
ERROR = re.compile(
    r"##\[error\]|^E\s{2,}\S|\berror:|\bError:|Traceback|AssertionError|panicked at|^FAIL|: FAIL$"
    r"|^\* What went wrong|^Execution failed for task|^> (?!Run|Get)\S.*(failed|exception|error|could not)"
    r"|^e: |^❌ |^ID:\s+RUSTSEC|below .*floor|\bfailed=[^0\s]| E \S+: .* failed$",
    re.I,
)
NOISE = re.compile(
    r"Event loop is closed|tracemalloc|Traceback \(most|Process completed with exit code"
    r"|ERROR:(components|chrome|content)\\|^python3? -m unittest.*: error:"
    r"|^E\s+(TimeoutError|\S*CancelledError)?$|echo \"::error|did not succeed|\[command\]"
    r"|TracebackType|<traceback|^> Task .* (SKIPPED|UP-TO-DATE|NO-SOURCE)$"
)
STOPPED = re.compile(r"(Process completed|failed) with exit code")
# Only names that identify one test are compared across branches; a summary line
# that several causes share ("3 checks failed") would match everything.
COMPARABLE = re.compile(r"::|\.test\.|^test|^Test\w+$|Tests? \w+$|^\w+ test\w+$|Tests?\.test\w+\(\)$")


class ReadError(Exception):
    """GitHub could not be read; the message is safe to print."""


class Job(NamedTuple):
    id: int
    name: str
    conclusion: str
    steps: list[dict[str, Any]]


def gh(*args: str) -> tuple[int, str, str]:
    try:
        done = subprocess.run(
            ["gh", *args], capture_output=True, text=True, errors="replace", timeout=GH_TIMEOUT, check=False
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"gh did not answer in {GH_TIMEOUT}s"
    except OSError as error:
        return 127, "", f"gh could not be started: {error}"
    return done.returncode, done.stdout, done.stderr.strip()


def gh_json(*args: str) -> Any:
    rc, out, err = gh(*args)
    if rc != 0:
        raise ReadError(err.splitlines()[0][:200] if err else f"gh exit {rc}")
    try:
        return json.loads(out)
    except ValueError as error:
        raise ReadError("gh returned no JSON") from error


def failed_jobs(repo: str, run: str) -> tuple[list[Job], int]:
    """(failed jobs, number of cancelled jobs) of the run's latest attempt."""

    jobs: list[Job] = []
    cancelled = seen = 0
    for page in range(1, 11):
        data = gh_json("api", f"repos/{repo}/actions/runs/{run}/jobs?per_page=100&page={page}")
        rows = data.get("jobs") or []
        seen += len(rows)
        for row in rows:
            conclusion = row.get("conclusion") or ""
            cancelled += conclusion == "cancelled"
            if conclusion in FAILED:
                jobs.append(Job(row["id"], row.get("name") or "?", conclusion, row.get("steps") or []))
        if not rows or seen >= int(data.get("total_count") or 0):
            break
    return jobs, cancelled


def failed_steps(job: Job) -> list[dict[str, Any]]:
    return [step for step in job.steps if step.get("conclusion") in FAILED]


def _seconds(value: Any) -> datetime | None:
    match = STAMP.match(value) if isinstance(value, str) else None
    return datetime.fromisoformat(match[1]) if match else None


def job_log(repo: str, job: Job) -> list[str]:
    """Log lines of the job's failed steps (the whole job when they are unknown)."""

    path = f"repos/{repo}/actions/jobs/{job.id}/logs"
    rc, out, err = gh("api", path)
    if rc != 0 and "escape sequences" in err:
        rc, out, err = gh("api", "--allow-escape-sequences", path)
    if rc != 0:
        raise ReadError(err.splitlines()[0][:200] if err else f"gh exit {rc}")
    windows = []
    for step in failed_steps(job):
        start, end = _seconds(step.get("started_at")), _seconds(step.get("completed_at"))
        if start and end:
            windows.append((start, end + timedelta(seconds=1)))
    lines: list[str] = []
    kept: list[str] = []
    inside = echo = False
    for raw in ANSI.sub("", out).splitlines():
        match = STAMP.match(raw)
        if match:
            moment = datetime.fromisoformat(match[1])
            inside = any(start <= moment <= end for start, end in windows)
        text = STAMP.sub("", raw)
        # The runner first echoes the step's own script; that is not output.
        if echo or text.startswith("##[group]Run "):
            echo = text != "##[endgroup]"
            continue
        lines.append(text)
        if inside:
            kept.append(text)
    lines = kept or lines
    if not any(line.strip() for line in lines):
        raise ReadError("the log is empty")
    return lines


def test_names(lines: list[str]) -> list[str]:
    names: dict[str, None] = {}
    for line in lines:
        for pattern in TEST_NAMES:
            match = pattern.search(line)
            if match:
                names.setdefault(match[1].split(" - ")[0].strip()[:140])
                break
    return list(names)


def error_lines(lines: list[str]) -> list[str]:
    found: dict[str, None] = {}
    for line in lines:
        if ERROR.search(line) and not NOISE.search(line):
            found.setdefault(line.strip()[:200])
            if len(found) == MAX_ERRORS:
                break
    return list(found)


def stop_point(lines: list[str]) -> list[str]:
    """The lines right before the step stopped; the cause is usually there."""

    end = next((i for i, line in enumerate(lines) if STOPPED.search(line)), None)
    if end is None:
        end = next((i for i, line in enumerate(lines) if line.startswith("##[error]")), None)
    if end is None:
        return []
    useful = [
        line.strip()[:220]
        for line in lines[: end + 1]
        if line.strip() and not re.match(r"##\[(end)?group\]|\s*env:", line)
    ]
    return useful[-TAIL_LINES:]


def other_failures(repo: str, workflow: int, skip: set[str], pr: str, limit: int) -> tuple[dict[int, set[str]], int]:
    """Failed test names of recent failed runs on other branches, and how many could not be read."""

    data = gh_json("api", f"repos/{repo}/actions/workflows/{workflow}/runs?status=failure&per_page={min(limit * 3, 100)}")
    runs = []
    for row in data.get("workflow_runs") or []:
        branch = row.get("head_branch") or ""
        # The merge-queue run of this very PR is not "another branch".
        if branch in skip or (pr and re.search(rf"/pr-{pr}-", branch)):
            continue
        runs.append(row["id"])
    runs = runs[:limit]

    def read(run: int) -> set[str] | None:
        try:
            jobs, _ = failed_jobs(repo, str(run))
            return {name for job in jobs[:HISTORY_JOBS] for name in test_names(job_log(repo, job))}
        except ReadError:
            return None

    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        results = dict(zip(runs, pool.map(read, runs)))
    return {run: names for run, names in results.items() if names is not None}, sum(v is None for v in results.values())


def report_run(repo: str, run: str, pr: str, pr_branch: str, history: int) -> int:
    """Print one run. Returns 0 read · 1 nothing failed · 3 not fully read."""

    info = gh_json("api", f"repos/{repo}/actions/runs/{run}")
    branch = info.get("head_branch") or "?"
    print(f"run {run} · {info.get('name')} · {branch} @ {(info.get('head_sha') or '')[:8]} · 시도 {info.get('run_attempt')}")
    jobs, cancelled = failed_jobs(repo, run)
    if cancelled:
        print(f"  취소된 작업 {cancelled}개 (다른 실패에 따라 멈췄을 수 있음)")
    if not jobs:
        print("  실패한 작업 없음" + ("" if info.get("status") == "completed" else " (아직 실행 중)"))
        return 1
    unread = False
    names: dict[str, None] = {}
    for job in jobs:
        steps = ", ".join(str(step.get("name")) for step in failed_steps(job)) or "?"
        print(f"  실패 작업: {job.name} · 단계: {steps}")
        try:
            lines = job_log(repo, job)
        except ReadError as error:
            print(f"    로그를 읽지 못함 (실패 원인이 없다는 뜻이 아님): {error}")
            unread = True
            continue
        tests = test_names(lines)
        for name in tests[:MAX_TESTS]:
            print(f"    실패 시험: {name}")
        if len(tests) > MAX_TESTS:
            print(f"    … 외 {len(tests) - MAX_TESTS}개")
        names.update(dict.fromkeys(tests))
        for line in error_lines(lines):
            print(f"    오류: {line}")
        if not tests:
            tail = stop_point(lines)
            print("    멈춘 지점:" if tail else "    멈춘 지점을 찾지 못함: 로그를 직접 볼 것")
            for line in tail:
                print(f"      | {line}")
    wanted = [name for name in names if COMPARABLE.search(name)][:MAX_TESTS]
    if wanted and history:
        try:
            seen, skipped = other_failures(repo, info["workflow_id"], {branch, pr_branch}, pr, history)
        except ReadError as error:
            print(f"  다른 브랜치와 견주지 못함: {error}")
            return 3
        note = f", {skipped}건은 읽지 못함" if skipped else ""
        hit = False
        for name in wanted:
            runs = [str(number) for number, tests in seen.items() if name in tests]
            if runs:
                hit = True
                print(f"  다른 브랜치에서도 실패: {name} · {len(runs)}/{len(seen)}건 ({', '.join(runs[:3])}){note}")
        if not hit:
            print(f"  다른 브랜치의 최근 실패 {len(seen)}건에는 같은 시험이 없음{note}")
    return 3 if unread else 0


def pr_runs(repo: str, pr: str) -> tuple[list[str], str]:
    """(run ids with a failed check, head branch); prints failed checks that are not Actions."""

    data = gh_json("pr", "view", pr, "-R", repo, "--json", "statusCheckRollup,headRefName")
    runs: dict[str, None] = {}
    pending = 0
    for check in data.get("statusCheckRollup") or []:
        result = (check.get("conclusion") or check.get("state") or "").lower()
        pending += result in ("", "pending", "expected")
        if result not in FAILED | {"error", "cancelled", "action_required"}:
            continue
        match = RUN_URL.search(check.get("detailsUrl") or "")
        if match:
            runs.setdefault(match[1])
        else:
            print(f"Actions가 아닌 실패 검사: {check.get('name') or check.get('context')} ({result})")
    if pending:
        print(f"아직 끝나지 않은 검사 {pending}개")
    return sorted(runs), data.get("headRefName") or ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Summarise why CI failed (read-only).")
    parser.add_argument("repo", metavar="OWNER/REPO")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--pr")
    target.add_argument("--run")
    parser.add_argument("--history", type=int, default=8, help="failed runs of other branches to compare (0 = off)")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repo):
        parser.error("repository must be OWNER/REPO")
    if not (args.pr or args.run).isdigit():
        parser.error("--pr and --run take a number")
    try:
        runs, branch = ([args.run], "") if args.run else pr_runs(args.repo, args.pr)
    except ReadError as error:
        print(f"읽지 못함: {error}")
        return 3
    results = []
    for run in runs:
        try:
            results.append(report_run(args.repo, run, args.pr or "", branch, max(args.history, 0)))
        except ReadError as error:
            print(f"run {run}: 읽지 못함: {error}")
            results.append(3)
    if not runs:
        print("실패한 Actions 작업 없음")
    if 3 in results:
        return 3
    return 0 if 0 in results else 1


if __name__ == "__main__":
    sys.exit(main())
