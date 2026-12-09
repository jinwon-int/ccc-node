#!/usr/bin/env python3
"""Read-only outcome metrics for the fleet roadmap (2027Q1 Q5, #3071).

    ccc_outcome_metrics.py measure --repo OWNER/REPO [--repo ...] [--days 30] [--markdown]

Three numbers answer "did the work get faster", per repository and pooled:

1. **Owner wait** — how long issues sat in ``waiting=owner``. The ``status:v1``
   marker (``ccc_issue_status.py``) is edited in place, but GitHub keeps every
   revision of a comment (time + text), so the intervals are rebuilt from the
   edit history. An interval starts when the issue's newest marker becomes
   ``waiting=owner`` and ends when it becomes anything else, or the issue is
   closed. Only intervals that ENDED inside the window are summarised; the ones
   still open are counted apart. Wall-clock hours: nights and weekends count.
   Auxiliary: on merged pull requests, minutes from the last green check suite
   to the first approving review on the merged head.
2. **Issue lifetime** — created → closed, for issues closed inside the window,
   plus the age of the issues open now (closed issues alone hide the ones that
   never close).
3. **Rework** — the share of merged pull requests whose head was changed after
   CI had passed on it ("done, then changed"). A pull request's commits that
   carry a concluded check suite were pushed heads; a push that follows a green
   head is rework, one that follows a failed head is a CI fix, one that follows
   a head whose run was cancelled is counted as undecided. A merge commit is a
   base sync, not rework. Merge-queue evictions are reported beside it.

The roadmap's first wording of 3 ("re-approved after the head changed") cannot
be measured: the owner approves in chat and one review is submitted afterwards,
so 444 merged pull requests showed no second approval (2026-12-09, #3071).

Nothing is written anywhere. The queries never ask for a title, and bodies are
fetched only to read the marker line: the output is counts and durations —
no titles, bodies, comment text, logins or issue numbers. Bot-authored issues
and pull requests are left out. Failures are closed-vocabulary codes (exit 2).

Known limits (also printed with ``--markdown``): only issues that carry a
marker are measured (the coverage is reported); a marker left on ``owner``
while a node is already working reads as owner wait; the sum adds concurrent
intervals; a defect fixed by a follow-up pull request after the merge is not
rework here.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ccc_issue_status import parse_body  # noqa: E402

SCHEMA_VERSION = 1
KIND = "ccc-outcome-metrics"
DEFAULT_DAYS = 30
SEARCH_CAP = 1000  # GitHub search returns at most 1000 results per query
MAX_COMMAND_OUTPUT = 32 * 1024 * 1024
REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
GREEN = {"SUCCESS", "SKIPPED", "NEUTRAL"}
UNDECIDED = {"CANCELLED", "STALE"}
MERGED_REASONS = {"merged", "merge"}

Fetch = Callable[[str, dict[str, str]], dict[str, Any]]


class MetricsError(RuntimeError):
    def __init__(self, code: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


def _ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_bot(node: dict[str, Any]) -> bool:
    return ((node.get("author") or {}).get("__typename")) == "Bot"


def percentile(values: Iterable[float], fraction: float) -> float | None:
    """Nearest-rank percentile; None for an empty set."""
    ordered = sorted(values)
    if not ordered:
        return None
    return ordered[min(len(ordered) - 1, int(len(ordered) * fraction))]


def summarize(values: Iterable[float], *, digits: int = 1, total: bool = False) -> dict[str, Any]:
    ordered = sorted(values)
    rounded = lambda v: None if v is None else round(v, digits)  # noqa: E731
    out: dict[str, Any] = {
        "n": len(ordered),
        "median": rounded(percentile(ordered, 0.5)),
        "p90": rounded(percentile(ordered, 0.9)),
        "max": rounded(ordered[-1] if ordered else None),
    }
    if total:
        out["sum"] = round(sum(ordered))
    return out


# ---------------------------------------------------------------------------
# 1. owner wait
# ---------------------------------------------------------------------------


def _revisions(created_at: Any, body: Any, edits: dict[str, Any] | None) -> tuple[list[tuple[datetime, str]], bool]:
    """(time, text) of every revision of one issue body or comment, oldest first.

    GitHub lists the original text as the first edit once a comment has been
    edited; an unedited comment has no edit nodes. A revision whose text was
    deleted from the history (``diff`` null) is skipped and reported as lost.
    """
    nodes = (edits or {}).get("nodes") or []
    lost = any(node.get("diff") is None for node in nodes) or (edits or {}).get("totalCount", len(nodes)) > len(nodes)
    out = [(when, node["diff"]) for node in nodes if node.get("diff") is not None and (when := _ts(node.get("editedAt")))]
    if not out:
        when = _ts(created_at)
        out = [(when, body or "")] if when else []
    return sorted(out, key=lambda item: item[0]), lost


def marker_timeline(issue: dict[str, Any]) -> tuple[list[tuple[datetime, str | None]], bool]:
    """Every change of the issue's marker as (time, waiting | None), oldest first.

    The newest marker revision anywhere on the issue is its state. A revision
    that drops the marker from a text that had one yields None.
    """
    events: list[tuple[datetime, str | None]] = []
    lost = False
    sources = [(issue.get("createdAt"), issue.get("body"), issue.get("userContentEdits"))]
    sources += [(c.get("createdAt"), c.get("body"), c.get("userContentEdits")) for c in (issue.get("comments") or {}).get("nodes") or []]
    for created_at, body, edits in sources:
        revisions, source_lost = _revisions(created_at, body, edits)
        had_marker = False
        for when, text in revisions:
            status, invalid = parse_body(text)
            if status is not None:
                events.append((when, status.waiting))
                had_marker = True
            elif had_marker and not invalid:
                events.append((when, None))
                had_marker = False
        lost = lost or (source_lost and had_marker)
    return sorted(events, key=lambda item: item[0]), lost


def owner_intervals(issue: dict[str, Any], *, now: datetime) -> tuple[list[dict[str, Any]], bool, bool]:
    """(intervals, has_marker, history_lost) for one issue.

    Each interval: {start, end, hours, ended_by} with ended_by one of
    ``marker:<waiting|none>``, ``closed``, ``open``.
    """
    timeline, lost = marker_timeline(issue)
    closed = _ts(issue.get("closedAt")) if issue.get("state") == "CLOSED" else None
    intervals: list[dict[str, Any]] = []
    index = 0
    while index < len(timeline):
        if timeline[index][1] != "owner":
            index += 1
            continue
        start = timeline[index][0]
        nxt = index + 1
        while nxt < len(timeline) and timeline[nxt][1] == "owner":
            nxt += 1
        if closed is not None and closed < start:
            index = nxt
            continue
        if nxt < len(timeline):
            end, ended_by = timeline[nxt][0], f"marker:{timeline[nxt][1] or 'none'}"
        else:
            end, ended_by = now, "open"
        if closed is not None and closed <= end:
            end, ended_by = closed, "closed"
        intervals.append({"start": start, "end": end, "hours": (end - start).total_seconds() / 3600, "ended_by": ended_by})
        index = nxt
    return intervals, bool(timeline), lost


def owner_wait(issues: list[dict[str, Any]], *, since: datetime, now: datetime) -> tuple[dict[str, Any], list[float]]:
    human = [issue for issue in issues if not _is_bot(issue)]
    finished: list[float] = []
    still_open: list[float] = []
    ended_by: dict[str, int] = {}
    marked = lost = 0
    for issue in human:
        intervals, has_marker, history_lost = owner_intervals(issue, now=now)
        marked += has_marker
        lost += history_lost
        for interval in intervals:
            if interval["ended_by"] == "open":
                still_open.append(interval["hours"])
            elif interval["end"] >= since:
                finished.append(interval["hours"])
                ended_by[interval["ended_by"]] = ended_by.get(interval["ended_by"], 0) + 1
    return {
        "issues_updated": len(human),
        "issues_with_marker": marked,
        "marker_history_lost": lost,
        "finished_hours": summarize(finished, total=True),
        "ended_by": dict(sorted(ended_by.items())),
        "open": {"n": len(still_open), "max_hours": round(max(still_open), 1) if still_open else None},
    }, finished


# ---------------------------------------------------------------------------
# 2. issue lifetime
# ---------------------------------------------------------------------------


def issue_lifetime(closed: list[dict[str, Any]], opened: list[dict[str, Any]], *, now: datetime) -> tuple[dict[str, Any], list[float], list[float]]:
    lifetimes: list[float] = []
    not_planned = 0
    for issue in closed:
        created, ended = _ts(issue.get("createdAt")), _ts(issue.get("closedAt"))
        if _is_bot(issue) or created is None or ended is None:
            continue
        lifetimes.append((ended - created).total_seconds() / 3600)
        not_planned += issue.get("stateReason") == "NOT_PLANNED"
    ages = [
        (now - created).total_seconds() / 86400
        for issue in opened
        if not _is_bot(issue) and (created := _ts(issue.get("createdAt"))) is not None
    ]
    age = summarize(ages)
    return {
        "closed_hours": summarize(lifetimes),
        "closed_not_planned": not_planned,
        "open_days": {"n": age["n"], "median": age["median"], "p90": age["p90"], "over_30d": sum(a > 30 for a in ages)},
    }, lifetimes, ages


# ---------------------------------------------------------------------------
# 3. rework (+ approval wait on merged pull requests)
# ---------------------------------------------------------------------------


def head_verdict(commit: dict[str, Any]) -> str | None:
    """green | red | undecided for a commit that was a pushed head, else None."""
    conclusions = [s.get("conclusion") for s in ((commit.get("checkSuites") or {}).get("nodes") or []) if s.get("conclusion")]
    if not conclusions:
        return None
    if any(c not in GREEN and c not in UNDECIDED for c in conclusions):
        return "red"
    return "undecided" if any(c in UNDECIDED for c in conclusions) else "green"


def pr_rework(pr: dict[str, Any]) -> dict[str, int]:
    """Pushes that followed an earlier head of one merged pull request, by what they followed."""
    counts = {"after_green": 0, "after_red": 0, "after_undecided": 0, "base_sync": 0}
    previous: str | None = None
    for node in (pr.get("commits") or {}).get("nodes") or []:
        commit = node.get("commit") or {}
        verdict = head_verdict(commit)
        if verdict is None:
            continue
        if previous is not None:
            if ((commit.get("parents") or {}).get("totalCount") or 0) > 1:
                counts["base_sync"] += 1
            else:
                counts[f"after_{previous}"] += 1
        previous = verdict
    return counts


def approval_wait_minutes(pr: dict[str, Any]) -> float | None:
    """Minutes from the last green check suite to the first approval, both on the merged head."""
    nodes = (pr.get("commits") or {}).get("nodes") or []
    if not nodes:
        return None
    head = nodes[-1].get("commit") or {}
    approvals = sorted(
        when
        for review in (pr.get("reviews") or {}).get("nodes") or []
        if ((review.get("commit") or {}).get("oid")) == head.get("oid") and (when := _ts(review.get("submittedAt")))
    )
    if not approvals:
        return None
    done = [
        when
        for suite in (head.get("checkSuites") or {}).get("nodes") or []
        if suite.get("conclusion") == "SUCCESS" and (when := _ts(suite.get("updatedAt"))) and when <= approvals[0]
    ]
    return (approvals[0] - max(done)).total_seconds() / 60 if done else None


def rework(prs: list[dict[str, Any]]) -> tuple[dict[str, Any], list[float]]:
    human = [pr for pr in prs if not _is_bot(pr)]
    totals = {"after_green": 0, "after_red": 0, "after_undecided": 0, "base_sync": 0}
    changed_after_green = evicted = commits_truncated = 0
    waits: list[float] = []
    for pr in human:
        counts = pr_rework(pr)
        for key, value in counts.items():
            totals[key] += value
        changed_after_green += counts["after_green"] > 0
        commits = pr.get("commits") or {}
        commits_truncated += (commits.get("totalCount") or 0) > len(commits.get("nodes") or [])
        removals = (pr.get("timelineItems") or {}).get("nodes") or []
        evicted += any((item or {}).get("reason", "").lower() not in MERGED_REASONS for item in removals if item)
        wait = approval_wait_minutes(pr)
        if wait is not None:
            waits.append(wait)
    return {
        "merged_prs": len(human),
        "prs_changed_after_green": changed_after_green,
        "rate": round(changed_after_green / len(human), 3) if human else None,
        "pushes_after_green": totals["after_green"],
        "pushes_after_failed_ci": totals["after_red"],
        "pushes_after_undecided": totals["after_undecided"],
        "base_sync_pushes": totals["base_sync"],
        "prs_evicted_from_queue": evicted,
        "prs_with_truncated_commits": commits_truncated,
        "approval_wait_minutes": summarize(waits),
    }, waits


# ---------------------------------------------------------------------------
# GitHub (read-only)
# ---------------------------------------------------------------------------

_AUTHOR = "author{__typename}"
ISSUE_MARKER_QUERY = (
    "query($q:String!,$after:String){search(query:$q,type:ISSUE,first:20,after:$after){issueCount pageInfo{hasNextPage endCursor} "
    "nodes{... on Issue{id createdAt closedAt state body " + _AUTHOR + " userContentEdits(first:100){totalCount nodes{editedAt diff}} "
    "comments(first:100){pageInfo{hasNextPage endCursor} nodes{createdAt body userContentEdits(first:100){totalCount nodes{editedAt diff}}}}}}}}"
)
ISSUE_COMMENTS_QUERY = (
    "query($id:ID!,$after:String){node(id:$id){... on Issue{comments(first:100,after:$after){pageInfo{hasNextPage endCursor} "
    "nodes{createdAt body userContentEdits(first:100){totalCount nodes{editedAt diff}}}}}}}"
)
ISSUE_DATES_QUERY = (
    "query($q:String!,$after:String){search(query:$q,type:ISSUE,first:100,after:$after){issueCount pageInfo{hasNextPage endCursor} "
    "nodes{... on Issue{createdAt closedAt stateReason " + _AUTHOR + "}}}}"
)
PR_QUERY = (
    "query($q:String!,$after:String){search(query:$q,type:ISSUE,first:25,after:$after){issueCount pageInfo{hasNextPage endCursor} "
    "nodes{... on PullRequest{" + _AUTHOR + " reviews(first:50,states:APPROVED){nodes{submittedAt commit{oid}}} "
    "commits(first:100){totalCount nodes{commit{oid parents{totalCount} checkSuites(first:30){nodes{conclusion updatedAt}}}}} "
    "timelineItems(first:20,itemTypes:[REMOVED_FROM_MERGE_QUEUE_EVENT]){nodes{... on RemovedFromMergeQueueEvent{reason}}}}}}}"
)


def gh_graphql(query: str, variables: dict[str, str]) -> dict[str, Any]:
    argv = ["gh", "api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        argv += ["-f", f"{key}={value}"]
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise MetricsError("gh_failed", {"rc": None, "kind": type(error).__name__}) from None
    if done.returncode != 0 or len(done.stdout) > MAX_COMMAND_OUTPUT:
        raise MetricsError("gh_failed", {"rc": done.returncode})
    try:
        payload = json.loads(done.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise MetricsError("gh_output_invalid") from None
    if not isinstance(payload, dict) or payload.get("errors") or not isinstance(payload.get("data"), dict):
        raise MetricsError("gh_graphql_error")
    return payload["data"]


def _search(fetch: Fetch, query: str, search: str) -> tuple[list[dict[str, Any]], bool]:
    """All result nodes of one search, and whether GitHub's 1000-result cap cut it short."""
    nodes: list[dict[str, Any]] = []
    after = ""
    capped = False
    while True:
        variables = {"q": search}
        if after:
            variables["after"] = after
        page = fetch(query, variables).get("search") or {}
        capped = capped or (page.get("issueCount") or 0) > SEARCH_CAP
        nodes += [node for node in page.get("nodes") or [] if node]
        info = page.get("pageInfo") or {}
        if not info.get("hasNextPage") or not info.get("endCursor"):
            return nodes, capped
        after = info["endCursor"]


def _all_comments(fetch: Fetch, issue: dict[str, Any]) -> None:
    """Page in the comments beyond the first 100 of one issue (in place)."""
    comments = issue.get("comments") or {}
    info = comments.get("pageInfo") or {}
    while info.get("hasNextPage") and info.get("endCursor") and issue.get("id"):
        page = ((fetch(ISSUE_COMMENTS_QUERY, {"id": issue["id"], "after": info["endCursor"]}).get("node") or {}).get("comments")) or {}
        comments.setdefault("nodes", []).extend(page.get("nodes") or [])
        info = page.get("pageInfo") or {}


def measure_repo(repo: str, *, since: datetime, now: datetime, fetch: Fetch) -> tuple[dict[str, Any], dict[str, list[float]]]:
    day = since.strftime("%Y-%m-%d")
    marked, capped_a = _search(fetch, ISSUE_MARKER_QUERY, f"repo:{repo} is:issue updated:>={day}")
    for issue in marked:
        _all_comments(fetch, issue)
    closed, capped_b = _search(fetch, ISSUE_DATES_QUERY, f"repo:{repo} is:issue is:closed closed:>={day}")
    opened, capped_c = _search(fetch, ISSUE_DATES_QUERY, f"repo:{repo} is:issue is:open")
    prs, capped_d = _search(fetch, PR_QUERY, f"repo:{repo} is:pr is:merged merged:>={day}")
    # `closed:>=DAY` is date-granular; keep the window exact.
    closed = [issue for issue in closed if (ended := _ts(issue.get("closedAt"))) is not None and ended >= since]
    wait, wait_values = owner_wait(marked, since=since, now=now)
    life, life_values, age_values = issue_lifetime(closed, opened, now=now)
    work, approval_values = rework(prs)
    result = {"owner_wait": wait, "issue_lifetime": life, "rework": work, "search_capped": capped_a or capped_b or capped_c or capped_d}
    return result, {"wait": wait_values, "life": life_values, "age": age_values, "approval": approval_values}


def measure(repos: list[str], *, days: int, now: datetime, fetch: Fetch | None = None) -> dict[str, Any]:
    fetch = fetch or gh_graphql
    since = now - timedelta(days=days)
    per_repo: dict[str, Any] = {}
    pooled: dict[str, list[float]] = {"wait": [], "life": [], "age": [], "approval": []}
    for repo in repos:
        per_repo[repo], values = measure_repo(repo, since=since, now=now, fetch=fetch)
        for key in pooled:
            pooled[key] += values[key]
    merged = sum(r["rework"]["merged_prs"] for r in per_repo.values())
    changed = sum(r["rework"]["prs_changed_after_green"] for r in per_repo.values())
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": KIND,
        "generated_at": _iso(now),
        "window": {"days": days, "since": _iso(since), "until": _iso(now)},
        "repos": per_repo,
        "totals": {
            "owner_wait_finished_hours": summarize(pooled["wait"], total=True),
            "owner_wait_open": sum(r["owner_wait"]["open"]["n"] for r in per_repo.values()),
            "issue_closed_hours": summarize(pooled["life"]),
            "issue_open_over_30d": sum(a > 30 for a in pooled["age"]),
            "merged_prs": merged,
            "prs_changed_after_green": changed,
            "rework_rate": round(changed / merged, 3) if merged else None,
            "approval_wait_minutes": summarize(pooled["approval"]),
        },
    }


# ---------------------------------------------------------------------------
# rendering / CLI
# ---------------------------------------------------------------------------


def _cell(value: Any, unit: str = "") -> str:
    return "-" if value is None else f"{value}{unit}"


def _pct(rate: Any) -> str:
    return "-" if rate is None else f"{rate * 100:.1f}%"


def render_markdown(result: dict[str, Any]) -> str:
    window = result["window"]
    lines = [
        f"### 결과 지표 측정 — {window['since'][:10]} ~ {window['until'][:10]} ({window['days']}일, UTC)",
        "",
        "**1. 소유자 차례 구간** (창 안에 끝난 구간, 벽시계 시간 — 밤·주말 포함)",
        "",
        "| 저장소 | 표식 있는 이슈 / 갱신된 이슈 | 끝난 구간 | 중앙값 | p90 | 합계 | 열린 구간(최장) | CI 통과→승인 중앙값 · p90 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for repo, data in result["repos"].items():
        wait, fin, approval = data["owner_wait"], data["owner_wait"]["finished_hours"], data["rework"]["approval_wait_minutes"]
        lines.append(
            f"| {repo.split('/')[-1]} | {wait['issues_with_marker']} / {wait['issues_updated']} | {fin['n']} | {_cell(fin['median'], 'h')} "
            f"| {_cell(fin['p90'], 'h')} | {_cell(fin['sum'], 'h')} | {wait['open']['n']} ({_cell(wait['open']['max_hours'], 'h')}) "
            f"| {_cell(approval['median'], '분')} · {_cell(approval['p90'], '분')} |"
        )
    lines += [
        "",
        "**2. 이슈 수명** (창 안에 닫힌 이슈 · 지금 열린 이슈)",
        "",
        "| 저장소 | 닫힌 이슈 | 수명 중앙값 | p90 | not planned | 열린 이슈 | 나이 중앙값 | p90 | 30일 초과 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for repo, data in result["repos"].items():
        life = data["issue_lifetime"]
        closed, opened = life["closed_hours"], life["open_days"]
        lines.append(
            f"| {repo.split('/')[-1]} | {closed['n']} | {_cell(closed['median'], 'h')} | {_cell(closed['p90'], 'h')} | {life['closed_not_planned']} "
            f"| {opened['n']} | {_cell(opened['median'], '일')} | {_cell(opened['p90'], '일')} | {opened['over_30d']} |"
        )
    lines += [
        "",
        "**3. 재작업률** (CI가 통과한 head를 다시 바꾼 머지 PR의 비율)",
        "",
        "| 저장소 | 머지 PR | 통과 뒤 변경한 PR | 비율 | CI 실패 뒤 수정 push | 판정 전 변경 push | 큐 탈락 PR |",
        "|---|---|---|---|---|---|---|",
    ]
    for repo, data in result["repos"].items():
        work = data["rework"]
        lines.append(
            f"| {repo.split('/')[-1]} | {work['merged_prs']} | {work['prs_changed_after_green']} | {_pct(work['rate'])} "
            f"| {work['pushes_after_failed_ci']} | {work['pushes_after_undecided']} | {work['prs_evicted_from_queue']} |"
        )
    totals = result["totals"]
    fin = totals["owner_wait_finished_hours"]
    lines += [
        "",
        f"- 전체: 소유자 차례 구간 {fin['n']}개(중앙값 {_cell(fin['median'], 'h')} · p90 {_cell(fin['p90'], 'h')} · 합계 {_cell(fin['sum'], 'h')}), "
        f"열린 구간 {totals['owner_wait_open']}개 · 이슈 수명 중앙값 {_cell(totals['issue_closed_hours']['median'], 'h')} "
        f"· 30일 넘게 열린 이슈 {totals['issue_open_over_30d']}개 · 재작업률 {_pct(totals['rework_rate'])} "
        f"({totals['prs_changed_after_green']}/{totals['merged_prs']})",
        "- 한계: 표식이 있는 이슈만 잼(첫 표의 둘째 열) · 표식을 `owner`로 둔 채 작업하면 소유자 대기로 잡힘 · 합계는 동시에 걸린 구간을 그대로 더한 값 "
        "· 머지 뒤 후속 PR로 고친 결함은 재작업으로 잡히지 않음 · 봇이 만든 이슈·PR 제외",
    ]
    capped = [repo.split("/")[-1] for repo, data in result["repos"].items() if data["search_capped"]]
    if capped:
        lines.append(f"- 주의: 검색 결과가 1000건을 넘어 일부만 잰 저장소 — {', '.join(capped)}")
    return "\n".join(lines) + "\n"


def _repo(value: str) -> str:
    if not REPO_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("expected OWNER/REPO")
    return value


def _days(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer") from None
    if not 1 <= number <= 365:
        raise argparse.ArgumentTypeError("must be between 1 and 365")
    return number


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-only outcome metrics: owner wait, issue lifetime, rework (#3071).")
    sub = parser.add_subparsers(dest="command", required=True)
    measure_p = sub.add_parser("measure", help="measure the window ending now")
    measure_p.add_argument("--repo", type=_repo, action="append", required=True, help="OWNER/REPO (repeatable)")
    measure_p.add_argument("--days", type=_days, default=DEFAULT_DAYS, help=f"window length in days (default {DEFAULT_DAYS})")
    measure_p.add_argument("--markdown", action="store_true", help="print the tables for an issue comment instead of JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = measure(list(dict.fromkeys(args.repo)), days=args.days, now=datetime.now(timezone.utc))
    except MetricsError as error:
        failure: dict[str, Any] = {"ok": False, "code": error.code}
        if error.detail is not None:
            failure["detail"] = error.detail
        print(json.dumps(failure, sort_keys=True))
        return 2
    except Exception as error:  # noqa: BLE001 — body-free failure, never a traceback with fetched text
        print(json.dumps({"ok": False, "code": type(error).__name__}, sort_keys=True))
        return 2
    if args.markdown:
        sys.stdout.write(render_markdown(result))
    else:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
