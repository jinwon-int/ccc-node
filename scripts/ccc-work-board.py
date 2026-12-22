#!/usr/bin/env python3
"""Fleet work board (#2914): open issues and PRs of an organisation -> one Wiki page.

Read-only towards GitHub. Runs once a day on the hub node (see
scripts/install-work-board-timer.sh) and rewrites one auto-generated Wiki page
through the normal PR-first path (``wiki-agent write-path`` -> page -> ``wiki-agent pr``).

  ccc-work-board.py collect --org ORG --out SNAPSHOT.json
  ccc-work-board.py render  --snapshot SNAPSHOT.json [--doc-id DOC-N] [--out PAGE.md]
  ccc-work-board.py publish --snapshot SNAPSHOT.json [--page pages/current/work-board.md] [--dry-run]
  ccc-work-board.py run     --org ORG [--page …] [--dry-run] [--result-file P]
  ccc-work-board.py watch-noresult --org ORG [--state-dir D] [--tier notice] [--dry-run]

``watch-noresult`` (#3136) is the frequent companion of the daily page: it reads
open issues only, finds dated waits that turned 「결과 없음」 (due passed more
than 3 hours ago, no fleet comment since) and queues one owner notice per new
batch through the push spool. It writes no Wiki page and no GitHub comment.

What goes onto the page: repository name, number, title, labels, dates, the
fields of the latest ``status:v1`` marker and of the latest ``issue-claim:v1``
marker; for issues closed in the last 7 days only repository, number, title and
closing date. Comment bodies are read only to find those markers and are never
stored or rendered. Issues opened by authors outside the fleet are listed by
number only (no title), and markers are read only from fleet authors' comments.

The repository list is read from the API at run time; no repository name is
written in this file (it lives in a public repository).
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import html
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

HERE = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location("ccc_issue_status", HERE / "ccc_issue_status.py")
assert _SPEC is not None and _SPEC.loader is not None
issue_status = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = issue_status  # dataclasses look the module up while building Status
_SPEC.loader.exec_module(issue_status)

SCHEMA = "ccc.work-board.v1"
KST = timezone(timedelta(hours=9))
DEFAULT_PAGE = "pages/current/work-board.md"
DEFAULT_BRIEFS_PAGE = "pages/current/work-briefs.md"
DEFAULT_FLEET_AUTHORS = ("jinon86", "seoseo-ai")
STALE_DAYS = 14
COMMENTS_PER_ITEM = 40
BUCKETS = ("owner", "date", "node", "external", "refresh", "noresult", "overdue", "invalid", "standing",
           "outside", "unclassified")
BUCKET_TITLE = {
    "owner": "오너 차례", "date": "날짜 대기", "node": "노드 작업", "external": "외부 대기",
    "refresh": "표식 갱신 필요", "noresult": "결과 없음", "overdue": "기한 지남", "invalid": "표식 오류",
    "standing": "상시 추적", "outside": "외부 작성", "unclassified": "분류 안 됨",
}
# Buckets that come from a status marker (the per-repository "표식 있음" count).
MARKED_BUCKETS = ("owner", "date", "node", "external", "refresh", "noresult", "overdue")
# #3136: a dated wait whose due passed this long ago with no fleet comment since is
# 「결과 없음」 — the scheduled step most likely never ran or never reported.
NORESULT_GRACE = timedelta(hours=3)
# A scheduled job often posts its result shortly *before* a timed due (job 09:10,
# due 10:00). A fleet comment newer than the marker inside this window before a
# timed due counts as that result (→ 표식 갱신 필요, not 결과 없음). Earlier notes
# and bare-date dues keep the #3136 rule: only a comment at or after due counts.
EARLY_RESULT_WINDOW = timedelta(hours=2)
NORESULT_EVENT = "WorkBoardNoResult"
NORESULT_STATE = "work-board-noresult.json"
NORESULT_LIST_MAX = 10
# A standing tracker (an auto-updated report or to-do issue that is never "done")
# carries this label; without a marker it is listed apart instead of as unclassified.
STANDING_LABEL = "board:standing"
GENERATED_LINE = "> **에이전트 다이제스트** — status: `active` · 자동 생성: "
# The fleet-eval overlay (#3134): which repository and files make a PR need an
# evaluation run. Read from the gate's own lock so the board never drifts from it.
FLEET_EVAL_LOCK = HERE.parent / "eval" / "fleet-eval.lock.json"
# #3242 「플릿 힘의 쓰임」: which repositories form which group comes from a file on
# the hub, never from this public file. Missing file = no section.
EFFORT_FILE = "work-board-effort-groups.json"
EFFORT_WINDOWS = (7, 30)
EFFORT_LABEL_MAX = 20
EFFORT_UNGROUPED = "분류 안 됨"
# Search queries share a tight rate limit; space them out (≈30 per minute).
EFFORT_SEARCH_GAP = 2.1


class BoardError(RuntimeError):
    pass


def load_overlay(path: Path = FLEET_EVAL_LOCK) -> tuple:
    """``(repository name, overlay paths)`` from the fleet-eval lock; ``("", ())`` if unreadable.

    Two open PRs that both change these files evict each other from the merge
    queue (the later one's evaluation run goes ``STALE_RUN``), so the board marks
    them and asks the owner for an order (#3134)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        repo = str(data.get("repo") or "").rpartition("/")[2]
        paths = tuple(p for p in data.get("overlay") or [] if isinstance(p, str) and p)
    except (OSError, ValueError, AttributeError, TypeError):
        return "", ()
    return (repo, paths) if repo and paths else ("", ())


# ---------------------------------------------------------------------------- GitHub

_REPOS_Q = """
query($org:String!, $after:String) {
  organization(login:$org) {
    repositories(first:100, after:$after, isArchived:false, orderBy:{field:NAME, direction:ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes { name isPrivate pushedAt }
    }
  }
}"""

_ISSUES_Q = """
query($owner:String!, $name:String!, $after:String) {
  repository(owner:$owner, name:$name) {
    issues(states:OPEN, first:50, after:$after, orderBy:{field:CREATED_AT, direction:ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title url createdAt updatedAt
        author { login }
        labels(first:10) { nodes { name } }
        comments(last:%d) { totalCount nodes { createdAt author { login } body } }
      }
    }
  }
}""" % COMMENTS_PER_ITEM

_PRS_Q = """
query($owner:String!, $name:String!, $after:String) {
  repository(owner:$owner, name:$name) {
    pullRequests(states:OPEN, first:50, after:$after, orderBy:{field:CREATED_AT, direction:ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title url createdAt updatedAt isDraft reviewDecision
        author { login }
        closingIssuesReferences(first:5) { nodes { number } }
        files(first:100) { nodes { path } }
      }
    }
  }
}"""

_COUNT_Q = """
query($q:String!) { search(query:$q, type:ISSUE, first:1) { issueCount } }"""

_CLOSED_Q = """
query($q:String!, $after:String) {
  search(query:$q, type:ISSUE, first:100, after:$after) {
    pageInfo { hasNextPage endCursor }
    nodes { ... on Issue { number title url closedAt author { login } repository { name } } }
  }
}"""


def gh_graphql(gh_bin: str, query: str, variables: dict) -> dict:
    args = [gh_bin, "api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        if value is None:
            continue
        args += ["-F" if isinstance(value, int) else "-f", f"{key}={value}"]
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BoardError(f"gh graphql failed: {type(exc).__name__}") from None
    if result.returncode != 0:
        raise BoardError(f"gh graphql failed rc={result.returncode}: {result.stderr.strip()[:200]}")
    try:
        data = json.loads(result.stdout)
    except ValueError:
        raise BoardError("gh graphql returned non-JSON") from None
    if data.get("errors"):
        raise BoardError(f"graphql errors: {str(data['errors'])[:200]}")
    return data.get("data") or {}


def _paged(gh_bin: str, query: str, variables: dict, path: Sequence[str]) -> list:
    out, after = [], None
    for _ in range(200):
        data = gh_graphql(gh_bin, query, {**variables, "after": after})
        node: Any = data
        for key in path:
            node = (node or {}).get(key)
        if node is None:
            raise BoardError(f"graphql: missing {'.'.join(path)}")
        out.extend(node.get("nodes") or [])
        page = node.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            return out
        after = page.get("endCursor")
    raise BoardError("graphql: too many pages")


def is_fleet_author(login: str, fleet: Iterable[str]) -> bool:
    login = (login or "").strip()
    if not login:
        return False
    return login in set(fleet) or login.endswith("[bot]") or login in ("github-actions", "dependabot", "renovate")


def _item_from_issue(repo: str, node: dict, fleet: Sequence[str]) -> dict:
    author = ((node.get("author") or {}).get("login")) or ""
    external = not is_fleet_author(author, fleet)
    comments = (node.get("comments") or {}).get("nodes") or []
    fleet_comments = [
        {"created_at": c.get("createdAt") or "", "body": c.get("body") or ""}
        for c in comments if is_fleet_author(((c.get("author") or {}).get("login")) or "", fleet)
    ]
    state = issue_status.latest(fleet_comments)
    last_comment = max((c.get("createdAt") or "" for c in comments), default="")
    last_fleet_comment = max((c["created_at"] for c in fleet_comments), default="")
    return {
        "repo": repo, "kind": "issue", "number": int(node["number"]),
        "title": "" if external else (node.get("title") or ""),
        "url": node.get("url") or "", "author_external": external,
        "created_at": node.get("createdAt") or "", "updated_at": node.get("updatedAt") or "",
        "last_comment_at": last_comment, "last_fleet_comment_at": last_fleet_comment,
        "labels": [lb.get("name") or "" for lb in ((node.get("labels") or {}).get("nodes") or [])],
        "comments": int((node.get("comments") or {}).get("totalCount") or 0),
        **state,
    }


def _item_from_pr(repo: str, node: dict, fleet: Sequence[str], overlay: tuple = ("", ())) -> dict:
    author = ((node.get("author") or {}).get("login")) or ""
    external = not is_fleet_author(author, fleet)
    overlay_repo, overlay_paths = overlay
    files = {f.get("path") for f in ((node.get("files") or {}).get("nodes") or []) if isinstance(f, dict)}
    return {
        # Only whether it touches the overlay is kept, never the file list.
        "overlay": bool(overlay_repo and repo == overlay_repo and files & set(overlay_paths)),
        "repo": repo, "kind": "pr", "number": int(node["number"]),
        "title": "" if external else (node.get("title") or ""),
        "url": node.get("url") or "", "author_external": external,
        "created_at": node.get("createdAt") or "", "updated_at": node.get("updatedAt") or "",
        "draft": bool(node.get("isDraft")), "review": node.get("reviewDecision") or "",
        "closes": sorted(int(n.get("number")) for n in ((node.get("closingIssuesReferences") or {}).get("nodes") or [])),
    }


def _item_from_closed(node: dict, fleet: Sequence[str]) -> dict:
    author = ((node.get("author") or {}).get("login")) or ""
    external = not is_fleet_author(author, fleet)
    return {
        "repo": ((node.get("repository") or {}).get("name")) or "", "kind": "closed",
        "number": int(node["number"]), "title": "" if external else (node.get("title") or ""),
        "url": node.get("url") or "", "author_external": external, "closed_at": node.get("closedAt") or "",
    }


def collect_closed(org: str, gh_bin: str, since: str, repo_names: Iterable[str],
                   fleet: Sequence[str] = DEFAULT_FLEET_AUTHORS) -> list:
    """Issues closed on or after ``since`` (YYYY-MM-DD) in the listed repositories.

    Same fields as an open issue minus everything marker-related: no comment is
    read. Issues in repositories outside ``repo_names`` (archived ones) are dropped.
    """
    names = set(repo_names)
    q = f"org:{org} is:issue is:closed closed:>={since}"
    out = []
    for node in _paged(gh_bin, _CLOSED_Q, {"q": q}, ("search",)):
        if not node or "number" not in node:
            continue
        item = _item_from_closed(node, fleet)
        if item["repo"] in names:
            out.append(item)
    return out


def collect(org: str, gh_bin: str = "gh", fleet: Sequence[str] = DEFAULT_FLEET_AUTHORS,
            now: Optional[datetime] = None, overlay: Optional[tuple] = None,
            effort: Optional[dict] = None, sleep: Callable[[float], None] = time.sleep) -> dict:
    now = now or datetime.now(timezone.utc)
    overlay = load_overlay() if overlay is None else overlay
    repos = _paged(gh_bin, _REPOS_Q, {"org": org}, ("organization", "repositories"))
    items: list = []
    for repo in repos:
        name = repo.get("name") or ""
        if not re.match(r"^[A-Za-z0-9._-]+$", name):
            continue
        for node in _paged(gh_bin, _ISSUES_Q, {"owner": org, "name": name}, ("repository", "issues")):
            items.append(_item_from_issue(name, node, fleet))
        for node in _paged(gh_bin, _PRS_Q, {"owner": org, "name": name}, ("repository", "pullRequests")):
            items.append(_item_from_pr(name, node, fleet, overlay))
    since = (now - timedelta(days=7)).date().isoformat()
    data = gh_graphql(gh_bin, _COUNT_Q, {"q": f"org:{org} is:issue created:>={since}"})
    closed = collect_closed(org, gh_bin, since, [r.get("name") or "" for r in repos], fleet)
    counts = {"opened_7d": int(((data.get("search") or {}).get("issueCount")) or 0), "closed_7d": len(closed)}
    snap = {
        "schema": SCHEMA, "org": org, "generated_at": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "repos": [{"name": r.get("name"), "private": bool(r.get("isPrivate"))} for r in repos],
        "items": items, "closed": closed, "counts": counts,
    }
    if effort is not None:
        snap["effort"] = collect_effort(org, gh_bin, repos, effort, now, sleep)
    return snap


# ---------------------------------------------------------------------------- effort share (#3242)

def load_effort_groups(path: Path) -> Optional[dict]:
    """The hub's group file, validated; None when there is no file (no section).

    ``{"groups": [{"label": "…", "repos": ["…"]}], "exclude": ["…"]}``. A file
    that does not validate yields ``{"error": "…"}`` so the page says so instead
    of the whole board failing on an optional section.
    """
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        groups = doc.get("groups")
        exclude = doc.get("exclude", [])
        if not isinstance(groups, list) or not groups or not isinstance(exclude, list):
            raise ValueError("groups/exclude")
        seen: set = set()
        out = []
        for g in groups:
            label, names = g.get("label"), g.get("repos")
            if (not isinstance(label, str) or not 0 < len(label.strip()) <= EFFORT_LABEL_MAX
                    or label.strip() == EFFORT_UNGROUPED or not isinstance(names, list)):
                raise ValueError("group")
            for n in names:
                if not isinstance(n, str) or not re.match(r"^[A-Za-z0-9._-]+$", n) or n in seen:
                    raise ValueError("repo")
                seen.add(n)
            out.append({"label": label.strip(), "repos": list(names)})
        if any(not isinstance(n, str) or not re.match(r"^[A-Za-z0-9._-]+$", n) for n in exclude):
            raise ValueError("exclude")
        return {"groups": out, "exclude": list(exclude)}
    except (OSError, ValueError, AttributeError, TypeError):
        return {"error": "설정 파일 형식 오류"}


def collect_effort(org: str, gh_bin: str, repos: Sequence[dict], effort: dict, now: datetime,
                   sleep: Callable[[float], None] = time.sleep) -> dict:
    """Merged PRs per repository in the last 7 and 30 days, from search counts.

    A repository with no push in the widest window cannot have a merge in it and
    is not queried. Any GitHub failure leaves an error line, never a failed board.
    """
    if effort.get("error"):
        return {"error": effort["error"]}
    widest = max(EFFORT_WINDOWS)
    since = {d: (now - timedelta(days=d)).date().isoformat() for d in EFFORT_WINDOWS}
    counts: dict = {}
    first = True
    try:
        for repo in repos:
            name = repo.get("name") or ""
            if not re.match(r"^[A-Za-z0-9._-]+$", name):
                continue
            pushed = _kst(repo.get("pushedAt") or "")
            if pushed is not None and pushed < now - timedelta(days=widest):
                counts[name] = {str(d): 0 for d in EFFORT_WINDOWS}
                continue
            row = {}
            for d in sorted(EFFORT_WINDOWS, reverse=True):
                if d != widest and row.get(str(widest)) == 0:
                    row[str(d)] = 0
                    continue
                if not first:
                    sleep(EFFORT_SEARCH_GAP)
                first = False
                q = f"repo:{org}/{name} is:pr is:merged merged:>={since[d]}"
                data = gh_graphql(gh_bin, _COUNT_Q, {"q": q})
                row[str(d)] = int(((data.get("search") or {}).get("issueCount")) or 0)
            counts[name] = row
    except BoardError:
        return {"error": "수집 실패"}
    return {"since": {str(d): since[d] for d in EFFORT_WINDOWS}, "groups": effort["groups"],
            "exclude": effort["exclude"], "repos": counts}


def effort_rows(effort: dict) -> list:
    """(label, {window: count}, share_or_None, [(repo, 30d count)]) per group, then 분류 안 됨, then excluded."""
    repos = effort.get("repos") or {}
    exclude = set(effort.get("exclude") or [])
    grouped: dict = {}
    rows = []
    for g in effort.get("groups") or []:
        members = [n for n in g["repos"] if n in repos and n not in exclude]
        grouped.update({n: g["label"] for n in members})
        rows.append([g["label"], members])
    rest = sorted(n for n in repos if n not in grouped and n not in exclude)
    rows.append([EFFORT_UNGROUPED, rest])
    widest = str(max(EFFORT_WINDOWS))
    total = sum(repos[n].get(widest, 0) for n in repos if n not in exclude)
    out = []
    for label, members in rows:
        sums = {str(d): sum(repos[n].get(str(d), 0) for n in members) for d in EFFORT_WINDOWS}
        if label == EFFORT_UNGROUPED and not sums[widest]:
            continue
        share = round(100 * sums[widest] / total) if total else None
        detail = sorted(((n, repos[n].get(widest, 0)) for n in members if repos[n].get(widest, 0)),
                        key=lambda x: (-x[1], x[0]))
        out.append((label, sums, share, detail))
    for n in sorted(exclude):
        if n in repos:
            out.append((f"(비중 제외) {n}", {str(d): repos[n].get(str(d), 0) for d in EFFORT_WINDOWS}, None, []))
    return out


def effort_share_line(effort: Optional[dict]) -> str:
    if not effort:
        return ""
    if effort.get("error"):
        return effort["error"]
    parts = [f"{_cell(label, 24)} {share}%" for label, _, share, _ in effort_rows(effort) if share is not None]
    return " · ".join(parts) if parts else "머지 없음"


def _render_effort(out: list, effort: Optional[dict]) -> None:
    if not effort:
        return
    widest = max(EFFORT_WINDOWS)
    out += ["## 플릿 힘의 쓰임 — 머지된 PR", ""]
    if effort.get("error"):
        out += [f"_{effort['error']} — 허브의 `{EFFORT_FILE}`과 수집 로그를 확인한다._", ""]
        return
    out += [f"허브의 `{EFFORT_FILE}`에 적은 묶음별로 최근 머지된 PR 수를 센다. 비중은 {widest}일 기준이고 "
            "「비중 제외」 저장소는 합계에서 뺀다. 노력의 대리 지표일 뿐 PR 한 건의 무게는 다르다.", "",
            "| 묶음 | " + " | ".join(f"최근 {d}일" for d in EFFORT_WINDOWS) + f" | {widest}일 비중 | 저장소({widest}일) |",
            "|---|" + "---|" * len(EFFORT_WINDOWS) + "---|---|"]
    for label, sums, share, detail in effort_rows(effort):
        repos = " · ".join(f"{_cell(n, 40)} {c}" for n, c in detail) or "—"
        out.append(f"| {_cell(label, 40)} | " + " | ".join(str(sums[str(d)]) for d in EFFORT_WINDOWS)
                   + f" | {'—' if share is None else f'{share}%'} | {repos} |")
    out.append("")


def collect_issues(org: str, gh_bin: str = "gh", fleet: Sequence[str] = DEFAULT_FLEET_AUTHORS) -> list:
    """Open issues only, the same items as ``collect`` (#3136 watch).

    No pull requests, closed issues or counts: the no-result watch runs every
    30 minutes and needs nothing else (48 repositories took about 40 s on
    2026-12-15, against about 70 s for a full collect)."""
    items: list = []
    for repo in _paged(gh_bin, _REPOS_Q, {"org": org}, ("organization", "repositories")):
        name = repo.get("name") or ""
        if not re.match(r"^[A-Za-z0-9._-]+$", name):
            continue
        for node in _paged(gh_bin, _ISSUES_Q, {"owner": org, "name": name}, ("repository", "issues")):
            items.append(_item_from_issue(name, node, fleet))
    return items


# ---------------------------------------------------------------------------- node schedules (stage 3)

SCHEDULES_SCHEMA = "ccc.work-board.schedules.v1"
COLLECTOR = HERE / "ccc-node-schedules.py"
NODE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")


def _node_list(value: str) -> list:
    nodes = [n for n in re.split(r"[\s,]+", value or "") if n]
    bad = [n for n in nodes if not NODE_RE.match(n)]
    if bad:
        raise BoardError("node names must be lowercase [a-z0-9._-]")
    return nodes


def collect_schedules(nodes: Sequence[str], self_node: str = "", ssh_bin: str = "ssh",
                      python_bin: str = sys.executable, timeout: int = 90,
                      now: Optional[datetime] = None) -> dict:
    """Run the read-only collector on every node and keep only its JSON.

    The collector source is piped over SSH (``python3 -``), so the nodes need no
    install and run the hub's version. A node that cannot be reached, or answers
    with anything that is not a collector document, becomes an ``error`` row;
    its stderr is never kept."""
    src = COLLECTOR.read_text(encoding="utf-8")
    out = []
    for node in nodes:
        if node == self_node:
            argv = [python_bin, "-", "--node", node]
        else:
            argv = [ssh_bin, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", node, f"python3 - --node {node}"]
        try:
            proc = subprocess.run(argv, input=src, capture_output=True, text=True, timeout=timeout)
            doc = json.loads(proc.stdout) if proc.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired, ValueError):
            doc = None
        if not isinstance(doc, dict) or doc.get("schema") != "ccc.node-schedules.v1" or not isinstance(doc.get("items"), list):
            out.append({"node": node, "error": "수집 실패", "items": []})
            continue
        doc["node"] = node  # the hub's name for it, not what the node calls itself
        out.append(doc)
    now = now or datetime.now(timezone.utc)
    return {"schema": SCHEDULES_SCHEMA, "collected_at": now.isoformat(timespec="seconds"), "nodes": out}


# ---------------------------------------------------------------------------- classify / render

def _kst(ts: str) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(KST)
    except ValueError:
        return None


def _due_date(due: str) -> Optional[date]:
    try:
        return datetime.strptime(due[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def last_activity(item: dict) -> str:
    return max(item.get("updated_at") or "", item.get("last_comment_at") or "")


def owner_node(item: dict) -> str:
    status = item.get("status") or {}
    if status.get("node"):
        return status["node"]
    claim = item.get("claim") or {}
    if claim.get("node") and claim.get("state") in ("active", "takeover"):
        return claim["node"]
    return ""


def _due_at(due: str) -> Optional[datetime]:
    """``due`` as a KST instant; a bare date means the start of that day."""
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(due or "", fmt).replace(tzinfo=KST)
        except ValueError:
            continue
    return None


def _early_result(status: dict, due_at: Optional[datetime], later: Optional[datetime],
                  marked: Optional[datetime]) -> bool:
    """A fleet comment newer than the marker within ``EARLY_RESULT_WINDOW`` before a
    timed due (``YYYY-MM-DDTHH:MM``): the scheduled job reported a little early."""
    if due_at is None or later is None or marked is None or "T" not in (status.get("due") or ""):
        return False
    return later > marked and due_at - EARLY_RESULT_WINDOW <= later < due_at


def result_after_due(item: dict, now: datetime) -> bool:
    """A dated wait whose time has come and whose issue got a fleet comment newer
    than the marker, at or after ``due`` — or just before a timed due
    (``EARLY_RESULT_WINDOW``): the scheduled step most likely reported its result,
    but nobody moved the marker on."""
    status = item.get("status") or {}
    if status.get("waiting") != "date":
        return False
    due_at = _due_at(status.get("due") or "")
    later = _kst(item.get("last_fleet_comment_at") or "")
    marked = _kst(item.get("status_at") or "")
    if due_at is None or later is None or due_at > now:
        return False
    if _early_result(status, due_at, later, marked):
        return True
    return later >= due_at and (marked is None or later > marked)


def no_result_after_due(item: dict, now: datetime) -> bool:
    """A dated wait whose due passed more than ``NORESULT_GRACE`` ago and whose
    issue has had no fleet comment at or after ``due`` (#3136). Outside comments
    do not count: they are not a result. A snapshot without the comment time
    field (older than #3025) never qualifies."""
    status = item.get("status") or {}
    if status.get("waiting") != "date" or "last_fleet_comment_at" not in item:
        return False
    due_at = _due_at(status.get("due") or "")
    if due_at is None or now - due_at <= NORESULT_GRACE:
        return False
    later = _kst(item.get("last_fleet_comment_at") or "")
    if _early_result(status, due_at, later, _kst(item.get("status_at") or "")):
        return False
    return later is None or later < due_at


def classify(item: dict, today: date, now: Optional[datetime] = None) -> str:
    status = item.get("status")
    if item.get("invalid") and (not status or (item.get("invalid_at") or "") > (item.get("status_at") or "")):
        return "invalid"
    if not status:
        if STANDING_LABEL in (item.get("labels") or []):
            return "standing"
        if item.get("author_external"):
            return "outside"
        return "unclassified"
    if now is not None and result_after_due(item, now):
        return "refresh"
    if now is not None and no_result_after_due(item, now):
        return "noresult"
    due = _due_date(status.get("due") or "")
    if due is not None and due < today - timedelta(days=1):
        return "overdue"
    return status.get("waiting") or "unclassified"


def _cell(text: str, limit: int = 90) -> str:
    text = " ".join(str(text or "").split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return html.escape(text, quote=False).replace("|", "\\|")


def _ref(item: dict) -> str:
    label = f"#{item['number']}"
    title = "(외부 작성)" if item.get("author_external") else item.get("title") or ""
    url = item.get("url") or ""
    if not url.startswith("https://github.com/"):
        return _cell(f"{label} {title}")
    return f"[{label}]({url}) {_cell(title, 70)}"


def _day(ts: str) -> str:
    dt = _kst(ts)
    return dt.strftime("%m-%d") if dt else "—"


def _status_row(item: dict) -> str:
    s = item.get("status") or {}
    return (f"| {_cell(item['repo'])} | {_ref(item)} | {_cell(s.get('next') or '—', 80)} | "
            f"{_cell(owner_node(item) or '—')} | {_cell(s.get('due') or '—')} | {_day(item.get('status_at') or '')} |")


def _invalid_row(item: dict) -> str:
    return (f"| {_cell(item['repo'])} | {_ref(item)} | {_cell(item.get('invalid') or '')} | "
            f"{_day(item.get('invalid_at') or '')} |")


def _unclassified_row(item: dict) -> str:
    return (f"| {_cell(item['repo'])} | {_ref(item)} | {_cell(owner_node(item) or '—')} | "
            f"{_day(last_activity(item))} | {_day(item.get('created_at') or '')} |")


def _refresh_row(item: dict) -> str:
    s = item.get("status") or {}
    return (f"| {_cell(item['repo'])} | {_ref(item)} | {_cell(s.get('next') or '—', 80)} | "
            f"{_cell(owner_node(item) or '—')} | {_cell(s.get('due') or '—')} | "
            f"{_day(item.get('last_fleet_comment_at') or '')} |")


def _plain_row(item: dict) -> str:
    return (f"| {_cell(item['repo'])} | {_ref(item)} | {_day(last_activity(item))} | "
            f"{_day(item.get('created_at') or '')} |")


_STATUS_HEADER = "| 저장소 | 이슈 | 다음 행동 | 노드 | 기한 | 표식 |"


def _by_marker(item: dict) -> tuple:
    return (item.get("status_at") or "", item["repo"], item["number"])


def _by_due(item: dict) -> tuple:
    return ((item.get("status") or {}).get("due") or "9999", item["repo"], item["number"])


_SECTIONS = (
    ("owner", _STATUS_HEADER, _by_marker, _status_row),
    ("date", _STATUS_HEADER, _by_due, _status_row),
    ("node", _STATUS_HEADER, _by_marker, _status_row),
    ("external", _STATUS_HEADER, _by_marker, _status_row),
    ("refresh", "| 저장소 | 이슈 | 표식의 다음 행동 | 노드 | 기한 | 기한 뒤 코멘트 |", _by_due, _refresh_row),
    ("noresult", _STATUS_HEADER, _by_due, _status_row),
    ("overdue", _STATUS_HEADER, _by_due, _status_row),
    ("invalid", "| 저장소 | 이슈 | 오류 | 표식 |", lambda i: (i["repo"], i["number"]), _invalid_row),
    ("standing", "| 저장소 | 이슈 | 마지막 활동 | 생성 |", lambda i: (i["repo"], i["number"]), _plain_row),
    ("outside", "| 저장소 | 이슈 | 마지막 활동 | 생성 |", lambda i: (i["repo"], i["number"]), _plain_row),
    ("unclassified", "| 저장소 | 이슈 | 선점 노드 | 마지막 활동 | 생성 |",
     lambda i: (last_activity(i), i["repo"], i["number"]), _unclassified_row),
)


def _render_head(out: list, doc_id: str, org: str, gen: datetime) -> None:
    out += [
        f"# [{doc_id}] 플릿 미진행 작업 현황판 (자동 생성)",
        "",
        f"{GENERATED_LINE}{gen.strftime('%Y-%m-%d %H:%M')} KST (매일)",
        f"> - 이 페이지: `{org}` 조직의 보관되지 않은 저장소 전체의 열린 이슈·PR과 최근 7일 닫힌 이슈를 매일 다시 모은 현황판이다. **손으로 고치지 말 것** — 다음 실행 때 덮어쓴다.",
        "> - 분류: 이슈 코멘트의 가장 최근 `status:v1` 표식으로 오너 차례 · 날짜 대기 · 노드 작업 · 외부 대기를 나눈다. 기한 뒤 결과 코멘트가 달렸는데 표식이 그대로면 「표식 갱신 필요」, 날짜 대기의 기한이 3시간 넘게 지났는데 기한 뒤 코멘트가 없으면 「결과 없음」, 그 밖에 기한이 하루 넘게 지났으면 「기한 지남」이다. 표식이 없으면 `board:standing` 라벨은 「상시 추적」, 외부 작성자의 이슈는 「외부 작성」, 나머지는 「분류 안 됨」이다.",
        "> - 근거: GitHub API — 제목 · 번호 · 날짜 · 라벨 · 표식 필드만 싣고 코멘트 본문은 싣지 않는다. 외부 작성자의 이슈는 번호만 싣는다. 생성기: ccc-node `scripts/ccc-work-board.py`(ccc-node#2914).",
        "> - stale 주의: 생성 시각의 스냅샷이다. 표식은 노드가 보고할 때 남긴 값이라 실제 진행보다 늦을 수 있다. 이슈가 없는 일은 여기에 오르지 않는다.",
        "",
    ]


def _render_summary(out: list, issues: list, prs: list, by_bucket: dict, stale: list, counts: dict,
                    effort: Optional[dict] = None) -> None:
    out += ["## 요약", "", "| 항목 | 건수 |", "|---|---|",
            f"| 열린 이슈 | {len(issues)} |", f"| 열린 PR | {len(prs)} |",
            f"| 최근 7일 새 이슈 | {counts.get('opened_7d', '—')} |",
            f"| 최근 7일 닫힌 이슈 | {counts.get('closed_7d', '—')} |"]
    if effort:
        out.append(f"| 최근 {max(EFFORT_WINDOWS)}일 머지 PR 비중 | {effort_share_line(effort)} |")
    out += [f"| {BUCKET_TITLE[b]} | {len(by_bucket.get(b, []))} |" for b in BUCKETS]
    out += [f"| 관찰·판정 (상한 {OBSERVE_CAP}) | {len(observing(by_bucket.get('date', [])))} |",
            f"| {STALE_DAYS}일 이상 활동 없음 | {len(stale)} |", ""]


BUCKET_NOTE = {
    "refresh": "날짜 대기 표식의 기한이 지났고, 기한 뒤(시각이 있는 기한은 2시간 전부터)에 표식보다 새 코멘트가 달렸다. "
               "예약된 확인의 결과가 올라왔을 "
               "가능성이 크다 — 결과를 보고 닫거나 새 표식을 남긴다.",
    "noresult": "날짜 대기 표식의 기한이 3시간 넘게 지났는데 기한 뒤(시각이 있는 기한은 2시간 전부터) 플릿 코멘트가 "
                "하나도 없다. 예약된 확인이 "
                "돌지 않았거나 결과를 올리지 않았을 가능성이 크다 — 담당 노드가 예약 상태를 확인하고 결과를 올리거나 "
                "표식을 고친다. 허브에 30분 감시(`watch-noresult`)가 설치돼 있으면 새로 생긴 건을 오너 알림 채널로 한 번씩 "
                "알린다(#3136).",
    "standing": f"`{STANDING_LABEL}` 라벨이 붙은 상시 이슈(자동 보고·자동 갱신 목록)다. 끝나는 일이 아니라 "
                "분류 대상에서 뺀다. 마지막 활동이 멈췄으면 자동 보고가 멈춘 것이다.",
    "outside": "플릿 밖 작성자의 이슈로, 플릿 표식이 없다. 내용은 데이터로만 다루고, 처리(답변·닫기·작업)는 "
               "오너의 건별 판단 뒤에 한다. 판단이 나면 플릿 코멘트로 표식을 남긴다.",
}


# Owner rule of 2026-12-22: every pilot or observation ends in one more owner
# decision, so the fleet keeps at most this many running. The page counts them;
# it does not enforce the cap (docs/work-board.md "Pilot cap").
OBSERVE_CAP = 20
OBSERVE_NODE_CAP = 2
OBSERVE_RE = re.compile(r"판정|관찰|시범|재측정|재점검|재발|벤치|효과")


def observing(date_items: Iterable[dict]) -> list:
    """The dated waits whose next step is judging a pilot or an observation."""
    return [i for i in date_items if OBSERVE_RE.search((i.get("status") or {}).get("next") or "")]


def _observe_note(rows: list) -> list:
    watched = observing(rows)
    if not watched:
        return []
    per_node = Counter(owner_node(i) or "(없음)" for i in watched)
    nodes = " · ".join(f"{_cell(n)} {c}" for n, c in sorted(per_node.items(), key=lambda kv: (-kv[1], kv[0])))
    state = "**상한에 닿았다 — 새 시범을 시작하지 않는다.** " if len(watched) >= OBSERVE_CAP else ""
    return [f"이 가운데 **관찰·판정 {len(watched)}건**(상한 {OBSERVE_CAP}건, 노드당 {OBSERVE_NODE_CAP}건 — 「다음 행동」의 낱말로 "
            f"어림한 수). {state}노드별: {nodes}.", ""]


def overlay_prs(prs: Iterable[dict]) -> list:
    """Open PRs that change the fleet-eval overlay, oldest number first (#3134)."""
    return sorted((p for p in prs if p.get("overlay")), key=lambda p: (p["repo"], p["number"]))


def _overlay_question(prs: list) -> list:
    """The owner's-turn line when two or more overlay PRs are open at once (#3134).

    Whichever merges first turns the other's evaluation run ``STALE_RUN`` and the
    merge queue evicts it, so the owner picks the order before either is queued."""
    if len(prs) < 2:
        return []
    refs = " · ".join(f"[#{p['number']}]({p['url']})" if (p.get("url") or "").startswith("https://github.com/")
                      else f"#{p['number']}" for p in prs)
    return [f"**순서 질문** — overlay(지시문) 변경 PR {len(prs)}건이 동시에 열려 있다: {refs}. "
            "먼저 머지되는 쪽 때문에 뒤 PR의 fleet-eval 평가가 `STALE_RUN`이 되어 머지 큐에서 빠지니, "
            "평가·큐 순서를 정해 준다(#3134). 한 건을 머지한 뒤 다음 PR은 main을 합치고 평가를 다시 돈다.", ""]


def _render_buckets(out: list, by_bucket: dict, overlay: Sequence[dict] = ()) -> None:
    for bucket, header, key, row in _SECTIONS:
        rows = sorted(by_bucket.get(bucket, []), key=key)
        out += [f"## {BUCKET_TITLE[bucket]} ({len(rows)}건)", ""]
        if bucket == "owner":
            out += _overlay_question(list(overlay))
        if bucket == "date":
            out += _observe_note(rows)
        if bucket in BUCKET_NOTE:
            out += [BUCKET_NOTE[bucket], ""]
        if not rows:
            out += ["없음.", ""]
            continue
        out += [header, "|" + "---|" * (header.count("|") - 1)]
        out += [row(i) for i in rows]
        out.append("")


def _render_closed(out: list, closed: Optional[list]) -> None:
    if closed is None:  # a snapshot written before the list existed
        return
    out += [f"## 최근 7일 닫힌 이슈 ({len(closed)}건)", "",
            "완료와 「안 함」 처리가 모두 들어 있다. 닫힌 지 7일이 지나면 이 표에서 빠진다.", ""]
    if not closed:
        out += ["없음.", ""]
        return
    out += ["| 저장소 | 이슈 | 닫힌 날 |", "|---|---|---|"]
    rows = sorted(closed, key=lambda i: (i["repo"], i["number"]))
    rows.sort(key=lambda i: i.get("closed_at") or "", reverse=True)
    out += [f"| {_cell(i['repo'])} | {_ref(i)} | {_day(i.get('closed_at') or '')} |" for i in rows]
    out.append("")


_REVIEW = {"APPROVED": "승인됨", "CHANGES_REQUESTED": "수정 요청", "REVIEW_REQUIRED": "리뷰 대기"}


def _render_prs(out: list, prs: list) -> None:
    out += [f"## 열린 PR ({len(prs)}건)", ""]
    if not prs:
        out += ["없음.", ""]
        return
    out += ["| 저장소 | PR | 상태 | 닫는 이슈 | 마지막 활동 |", "|---|---|---|---|---|"]
    for pr in sorted(prs, key=lambda p: (p["repo"], p["number"])):
        state = "초안" if pr.get("draft") else _REVIEW.get(pr.get("review") or "", "열림")
        if pr.get("overlay"):
            state += " · overlay 변경"
        closes = ", ".join(f"#{n}" for n in pr.get("closes") or []) or "—"
        out.append(f"| {_cell(pr['repo'])} | {_ref(pr)} | {state} | {closes} | {_day(pr.get('updated_at') or '')} |")
    out.append("")


def _render_nodes(out: list, issues: list) -> None:
    node_counts: dict = defaultdict(Counter)
    for item in issues:
        node_counts[owner_node(item) or "(없음)"][item["_bucket"]] += 1
    out += ["## 노드별", "", "노드는 표식의 `node`, 없으면 활성 선점 표시의 노드다.", "",
            "| 노드 | " + " | ".join(BUCKET_TITLE[b] for b in BUCKETS) + " | 합계 |",
            "|---|" + "---|" * (len(BUCKETS) + 1)]
    for node in sorted(node_counts, key=lambda n: (n == "(없음)", n)):
        c = node_counts[node]
        out.append(f"| {_cell(node)} | " + " | ".join(str(c.get(b, 0)) for b in BUCKETS) + f" | {sum(c.values())} |")
    out.append("")


def _render_repos(out: list, issues: list, prs: list, stale: list) -> None:
    rows: dict = defaultdict(Counter)
    for item in issues:
        rows[item["repo"]]["issues"] += 1
        rows[item["repo"]]["classified"] += item["_bucket"] in MARKED_BUCKETS
    for pr in prs:
        rows[pr["repo"]]["prs"] += 1
    for item in stale:
        rows[item["repo"]]["stale"] += 1
    out += ["## 저장소별", "", f"| 저장소 | 열린 이슈 | 열린 PR | 표식 있음 | {STALE_DAYS}일 이상 활동 없음 |",
            "|---|---|---|---|---|"]
    for repo in sorted(rows, key=lambda r: (-rows[r]["issues"], r)):
        c = rows[repo]
        out.append(f"| {_cell(repo)} | {c['issues']} | {c['prs']} | {c['classified']} | {c['stale']} |")
    out.append("")


_SCHED_AT = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}):(\d{2})")


def _sched_at(value: str) -> Optional[datetime]:
    """A detached-job time like ``2026-11-30 11:40:00 Asia/Seoul`` (fleet time is KST)
    or an ISO instant from systemd."""
    if not value:
        return None
    if re.search(r"[+-]\d{2}:\d{2}$|Z$", value):
        return _kst(value)
    mt = _SCHED_AT.match(value)
    if not mt:
        return None
    return datetime.strptime(f"{mt.group(1)} {mt.group(2)}:{mt.group(3)}", "%Y-%m-%d %H:%M").replace(tzinfo=KST)


def _when(item: dict) -> str:
    at = _sched_at(item.get("next_at") or "")
    if at is not None:
        return at.astimezone(KST).strftime("%m-%d %H:%M")
    if (item.get("source") or "").startswith("systemd"):
        return "다시 안 돎"  # an elapsed one-shot timer: nothing scheduled any more
    return _cell(item.get("schedule") or "—", 24)


_SOURCE_TITLE = {"systemd": "타이머", "systemd-user": "타이머(사용자)", "cron": "cron", "detached-job": "예약 작업",
                 "agent-cron": "agent-cron"}


def _past_jobs(items: list, gen: datetime) -> tuple:
    """Scheduled jobs more than an hour past: (finished with EXIT=0, the rest).

    The rest is a failed job, one that left no trace, or a row from an older
    collector that could not tell."""
    past = [i for i in items if i.get("source") == "detached-job"
            and (_sched_at(i.get("next_at") or "") or gen) < gen - timedelta(hours=1)]
    return [i for i in past if i.get("result") == "0"], [i for i in past if i.get("result") != "0"]


def _job_state(item: dict) -> str:
    result = item.get("result")
    return "구분 불가" if result is None else ("실행 흔적 없음" if result == "" else f"실패(종료 {result})")


def _render_schedules(out: list, schedules: Optional[dict], issues: list, closed: Optional[list],
                      gen: datetime) -> None:
    if not schedules:  # stage 3 not wired on this hub, or an older snapshot
        return
    nodes = schedules.get("nodes") or []
    open_keys = {(i["repo"], i["number"]): i for i in issues}
    closed_keys = {(i["repo"], i["number"]): i for i in closed or []}
    out += ["## 예약 점검", "",
            "노드마다 읽기 전용으로 모은 예약(타이머 · cron · 예약 작업 · agent-cron)이다. 이름 · 일정 · 한 줄 설명만 "
            "모으고 명령줄 · 환경 · 프롬프트는 모으지 않는다. 「일시」 타이머는 재부팅하면 사라진다(#2827).", "",
            "| 노드 | 타이머 | 일시 타이머 | cron | 예약 작업 | 끝났는데 미확인 | 실패 · 실행 흔적 없음 | agent-cron(켜짐) | 수집 |",
            "|---|---|---|---|---|---|---|---|---|"]
    linked, stale_jobs = [], []
    for doc in sorted(nodes, key=lambda d: d.get("node") or ""):
        items = doc.get("items") or []
        c = Counter(i.get("source") for i in items)
        timers = c["systemd"] + c["systemd-user"]
        transient = sum(1 for i in items if i.get("source", "").startswith("systemd") and i.get("persistent") is False)
        finished, trouble = _past_jobs(items, gen)
        stale_jobs += [(doc.get("node"), i) for i in trouble]
        enabled_ac = sum(1 for i in items if i.get("source") == "agent-cron" and i.get("enabled"))
        state = doc.get("error") or ("일부 실패" if doc.get("errors") else "ok")
        out.append(f"| {_cell(doc.get('node'))} | {timers} | {transient} | {c['cron']} | {c['detached-job']} | "
                   f"{len(finished)} | {len(trouble)} | {enabled_ac} | {_cell(state)} |")
        for i in items:
            for ref in i.get("issues") or []:
                key = (ref.get("repo") or "", int(ref.get("number") or 0))
                if key in open_keys or key in closed_keys:
                    linked.append((doc.get("node"), i, key))
    out.append("")

    out += [f"### 이슈에 걸린 예약 ({len(linked)}건)", "",
            "설명이나 이름에 `저장소#번호`로 적힌 이슈가 열려 있거나 최근 7일 안에 닫힌 것만 싣는다.", ""]
    if linked:
        out += ["| 노드 | 다음 실행 · 일정 | 종류 | 이름 | 설명 | 이슈 | 이슈 상태 |", "|---|---|---|---|---|---|---|"]
        for node, i, key in sorted(linked, key=lambda r: (r[0] or "", r[2])):
            ref = open_keys.get(key) or closed_keys.get(key)
            state = "닫힘" if key in closed_keys and key not in open_keys else BUCKET_TITLE.get(ref.get("_bucket", ""), "열림")
            kind = _SOURCE_TITLE.get(i.get("source"), i.get("source") or "")
            if i.get("persistent") is False and i.get("source", "").startswith("systemd"):
                kind += "(일시)"
            out.append(f"| {_cell(node)} | {_when(i)} | {_cell(kind)} | {_cell(i.get('name'), 60)} | "
                       f"{_cell(i.get('summary') or '—', 80)} | {_cell(key[0])} {_ref(ref)} | {_cell(state)} |")
    else:
        out.append("없음.")
    out.append("")

    on_closed = [(n, i, k) for n, i, k in linked if k in closed_keys and k not in open_keys]
    out += [f"### 닫힌 이슈에 걸린 예약 ({len(on_closed)}건)", "",
            "이슈는 닫혔는데 예약이 남아 있다. 끝난 확인이면 예약을 지운다(지우는 것은 그 노드의 일).", ""]
    if on_closed:
        out += ["| 노드 | 이름 | 종류 | 이슈 |", "|---|---|---|---|"]
        out += [f"| {_cell(n)} | {_cell(i.get('name'), 60)} | {_cell(_SOURCE_TITLE.get(i.get('source'), ''))} | "
                f"{_cell(k[0])} #{k[1]} |" for n, i, k in on_closed]
    else:
        out.append("없음.")
    out.append("")

    reached = [d for d in nodes if not d.get("error")]
    referenced = {k for _, _, k in linked}
    waiting = [i for i in issues if i.get("_bucket") == "date" and (i["repo"], i["number"]) not in referenced]
    out += [f"### 노드 예약이 안 보이는 날짜 대기 ({len(waiting)}건)", "",
            "날짜 대기 표식이 있지만 어느 노드의 예약 설명에도 이 이슈가 없다. 오너 입회 세션처럼 노드 예약이 "
            "필요 없는 일일 수 있다 — 결함이 아니라 확인용 목록이다. 예약을 걸 때 설명에 `저장소#번호`를 적으면 "
            f"여기서 빠진다. (수집된 노드 {len(reached)}/{len(nodes)})", ""]
    if waiting:
        out += [_STATUS_HEADER, "|---|---|---|---|---|---|"]
        out += [_status_row(i) for i in sorted(waiting, key=_by_due)]
    else:
        out.append("없음.")
    out.append("")

    out += [f"### 지난 예약 작업 — 실패했거나 실행 흔적 없음 ({len(stale_jobs)}건)", "",
            "예정 시각이 한 시간 넘게 지났는데 로그가 `EXIT=0`으로 끝나지 않았다. 「실행 흔적 없음」은 로그가 없거나 "
            "끝 표식이 없는 것으로, 재부팅으로 일시 타이머가 사라져 돌지 못한 경우가 많다(#2827) — 필요한 확인이면 "
            "다시 건다(`schedule --durable`). 정상 종료하고 확인(ack)만 안 된 작업은 위 표의 「끝났는데 미확인」에만 센다.", ""]
    if stale_jobs:
        out += ["| 노드 | 이름 | 예정 | 상태 | 설명 |", "|---|---|---|---|---|"]
        for n, i in sorted(stale_jobs, key=lambda r: (r[0] or "", r[1].get("next_at") or "")):
            out.append(f"| {_cell(n)} | {_cell(i.get('name'), 60)} | {_when(i)} | {_cell(_job_state(i))} | "
                       f"{_cell(i.get('summary') or '—', 80)} |")
    else:
        out.append("없음.")
    out.append("")


def _render_howto(out: list) -> None:
    out += [
        "## 표식 남기는 법", "",
        "보고할 때 이슈 코멘트 첫 줄에 한 줄을 둔다. 도우미: `python3 scripts/ccc_issue_status.py set --repo OWNER/REPO "
        "--issue N --waiting owner --node <노드> --next \"<한 줄>\"`.", "",
        "```",
        '<!-- status:v1 waiting=owner|node|date|external node=<노드> due=YYYY-MM-DD[THH:MM] next="<80자 이내 한 줄>" -->',
        "```", "",
        "`waiting=date`에는 `due`가 필요하다. `next`에는 다음 행동만 한국어로 적고 오너 지시 원문이나 코멘트 본문을 옮기지 않는다.",
        "",
        "예약된 확인이 결과를 이슈에 올릴 때는 같은 코멘트(또는 바로 다음 코멘트)에 새 표식을 남기거나 이슈를 닫는다. 결과만 올리고 표식을 두면 「표식 갱신 필요」에, 기한 뒤 3시간 안에 아무 코멘트도 없으면 「결과 없음」에 오른다. 끝나지 않는 자동 보고 이슈에는 표식 대신 `board:standing` 라벨을 붙인다.",
        "",
    ]


def _classified_issues(snapshot: dict, today: date, gen: datetime) -> list:
    issues = [dict(i) for i in snapshot.get("items") or [] if i.get("kind") == "issue"]
    for item in issues:
        item["_bucket"] = classify(item, today, gen)
    return issues


def render(snapshot: dict, doc_id: str, today: Optional[date] = None) -> str:
    if snapshot.get("schema") != SCHEMA:
        raise BoardError("snapshot schema mismatch")
    if not re.match(r"^DOC-\d+$", doc_id or ""):
        raise BoardError("doc id must look like DOC-1234")
    gen = _kst(snapshot.get("generated_at") or "")
    if gen is None:
        raise BoardError("snapshot has no generated_at")
    today = today or gen.date()
    issues = _classified_issues(snapshot, today, gen)
    prs = [i for i in snapshot.get("items") or [] if i.get("kind") == "pr"]
    by_bucket: dict = defaultdict(list)
    for item in issues:
        by_bucket[item["_bucket"]].append(item)
    stale_cut = (datetime.combine(today, datetime.min.time(), KST) - timedelta(days=STALE_DAYS))
    stale = [i for i in issues if (_kst(last_activity(i)) or gen) < stale_cut]
    out: list = []
    _render_head(out, doc_id, snapshot.get("org") or "", gen)
    _render_summary(out, issues, prs, by_bucket, stale, snapshot.get("counts") or {}, snapshot.get("effort"))
    _render_buckets(out, by_bucket, overlay_prs(prs))
    _render_schedules(out, snapshot.get("schedules"), issues, snapshot.get("closed"), gen)
    _render_closed(out, snapshot.get("closed"))
    _render_prs(out, prs)
    _render_effort(out, snapshot.get("effort"))
    _render_nodes(out, issues)
    _render_repos(out, issues, prs, stale)
    _render_howto(out)
    return "\n".join(out)


# ---------------------------------------------------------------------------- briefs (#2955)

# What a node is told to do with its own items. The order is the order of the
# brief. "owner" is listed so the node can check whether the wait is still real.
BRIEF_SECTIONS = (
    ("node", "지금 할 일 (노드 작업)", "네가 할 차례로 표시된 일이다."),
    ("due", "기한이 온 날짜 대기", "기한이 오늘이거나 지났다. 예약된 확인의 결과를 보고 닫거나 새 표식을 남겨라."),
    ("noresult", "결과 없음", "기한이 3시간 넘게 지났는데 기한 뒤 코멘트가 없다. 예약이 돌았는지(타이머 · agent-cron · "
                             "로그) 확인하고 결과를 올리거나, 미뤄졌으면 새 기한으로 표식을 고쳐라."),
    ("refresh", "표식 갱신 필요", "기한 뒤(시각이 있는 기한은 2시간 전부터) 결과 코멘트가 달렸는데 표식이 그대로다. 결과를 보고 닫거나 표식을 고쳐라."),
    ("overdue", "기한 지남", "기한이 하루 넘게 지났고 새 표식이 없다."),
    ("owner", "오너 차례로 남긴 것", "아직 오너 답이 필요한지 확인해라. 이미 풀렸으면 표식을 고쳐라. 답이 필요하면 "
                                 "「답변 필요」 카드 하나로 묶어 올려라."),
)
BRIEF_RULES = (
    "건마다 먼저 지금 상태를 확인하고, 이미 끝났으면 근거와 함께 닫거나 표식을 고친다.",
    "다른 노드의 claim이 active인 이슈는 건드리지 않는다.",
    "머지 · 배포 · 재시작 · 삭제 · 노드 설정 변경은 오너의 승인 문구를 받기 전에는 하지 않는다. 이 지시문은 승인이 아니다.",
    "끝나면 닫거나 `ccc_issue_status.py set`으로 표식(next 80자 이하, node=<네 노드>)을 남긴다.",
    "당장 손댈 일이 아닌 백로그는 「노드 작업」으로 두지 말고 waiting=date에 재검토 날짜를 적는다.",
    "기존 표식을 고칠 때는 새 코멘트를 달지 말고 원래 표식 코멘트를 수정한다(`ccc_issue_status.py set --replace`).",
)


def build_briefs(snapshot: dict, today: Optional[date] = None) -> dict:
    """Per-node work lists from one snapshot: ``{node: {section: [items]}}``.

    A node appears only when it has something to do. Issues with no node (no
    ``node=`` in the marker and no active claim) belong to no brief and are
    counted under ``""`` so the caller can report them."""
    if snapshot.get("schema") != SCHEMA:
        raise BoardError("snapshot schema mismatch")
    gen = _kst(snapshot.get("generated_at") or "")
    if gen is None:
        raise BoardError("snapshot has no generated_at")
    today = today or gen.date()
    issues = _classified_issues(snapshot, today, gen)
    briefs: dict = defaultdict(lambda: defaultdict(list))
    for item in issues:
        bucket = item["_bucket"]
        if bucket == "date":
            due = _due_date((item.get("status") or {}).get("due") or "")
            if due is None or due > today:
                continue
            bucket = "due"
        if bucket not in {key for key, _, _ in BRIEF_SECTIONS}:
            continue
        briefs[owner_node(item)][bucket].append(item)
    open_keys = {(i["repo"], i["number"]) for i in issues}
    closed_keys = {(i["repo"], i["number"]): i for i in snapshot.get("closed") or []}
    for doc in ((snapshot.get("schedules") or {}).get("nodes") or []):
        node = doc.get("node") or ""
        items = doc.get("items") or []
        for i in items:
            for ref in i.get("issues") or []:
                key = (ref.get("repo") or "", int(ref.get("number") or 0))
                if key in closed_keys and key not in open_keys:
                    briefs[node]["schedule_closed"].append((i, key))
        _, trouble = _past_jobs(items, gen)
        if trouble:
            briefs[node]["schedule_trouble"] += trouble
    return {node: dict(sections) for node, sections in briefs.items() if sections}


def _brief_body(sections: dict, level: str = "##") -> list:
    """The sections of one node's brief, without title or rule block."""
    out: list = []
    for key, title, hint in BRIEF_SECTIONS:
        rows = sorted(sections.get(key) or [], key=_by_due if key in ("due", "noresult", "refresh", "overdue") else _by_marker)
        if not rows:
            continue
        out += [f"{level} {title} ({len(rows)}건)", "", hint, "", _STATUS_HEADER, "|---|---|---|---|---|---|"]
        out += [_status_row(i) for i in rows]
        out.append("")
    on_closed = sections.get("schedule_closed") or []
    if on_closed:
        out += [f"{level} 닫힌 이슈에 남은 예약 ({len(on_closed)}건)", "",
                "이슈는 닫혔는데 네 노드에 예약이 남아 있다. 끝난 확인이면 예약을 지워라(지우기 전에 무엇을 지우는지 보고).",
                "", "| 이름 | 종류 | 다음 실행 · 일정 | 이슈 |", "|---|---|---|---|"]
        out += [f"| {_cell(i.get('name'), 60)} | {_cell(_SOURCE_TITLE.get(i.get('source'), ''))} | {_when(i)} | "
                f"{_cell(k[0])} #{k[1]} |" for i, k in sorted(on_closed, key=lambda r: (r[1], r[0].get("name") or ""))]
        out.append("")
    trouble = sections.get("schedule_trouble") or []
    if trouble:
        out += [f"{level} 지난 예약 작업 — 실패했거나 실행 흔적 없음 ({len(trouble)}건)", "",
                "결과를 확인하고, 아직 필요한 확인이면 `schedule --durable`로 다시 걸어라. 끝났으면 "
                "`detached_jobs.py ack --unit <이름>`으로 닫아라.", "",
                "| 이름 | 예정 | 상태 | 설명 |", "|---|---|---|---|"]
        out += [f"| {_cell(i.get('name'), 60)} | {_when(i)} | {_cell(_job_state(i))} | {_cell(i.get('summary') or '—', 80)} |"
                for i in sorted(trouble, key=lambda r: r.get("next_at") or "")]
        out.append("")
    return out


def render_brief(node: str, sections: dict, gen: datetime) -> str:
    out = [f"# 배차 — {node} ({gen.strftime('%Y-%m-%d')})", "",
           f"> 자동 생성: {gen.strftime('%Y-%m-%d %H:%M')} KST · 현황판 스냅샷에서 만든 {node}의 할 일이다. "
           "번호 · 제목 · 표식만 싣고 이슈 본문은 싣지 않는다. 손으로 고치지 말 것 — 다음 실행 때 덮어쓴다.", ""]
    out += _brief_body(sections)
    out += ["## 공통", ""] + [f"- {rule}" for rule in BRIEF_RULES] + [""]
    return "\n".join(out)


BRIEFS_RULES_TITLE = "## 공통 규칙"


def render_briefs_page(snapshot: dict, doc_id: str, today: Optional[date] = None) -> str:
    """Every node's brief on one Wiki page: one ``## <node>`` section each, then
    the rule block once. Only the digest line carries the generation time, so an
    unchanged work list produces an unchanged page."""
    if not re.match(r"^DOC-\d+$", doc_id or ""):
        raise BoardError("doc id must look like DOC-1234")
    briefs = build_briefs(snapshot, today)
    gen = _kst(snapshot.get("generated_at") or "")
    nodes = sorted(n for n in briefs if n and NODE_RE.match(n))
    out = [f"# [{doc_id}] 플릿 노드별 지시문 — 배차 (자동 생성)", "",
           f"{GENERATED_LINE}{gen.strftime('%Y-%m-%d %H:%M')} KST (매일)",
           "> - 이 페이지: 현황판 스냅샷에서 노드마다 지금 할 일을 뽑은 지시문이다. **손으로 고치지 말 것** — 다음 실행 때 덮어쓴다.",
           "> - 핵심: 자기 노드 절(`## <노드>`)과 맨 아래 「공통 규칙」만 읽는다 — "
           "`ccc-work-board.py my-brief --node <노드>`가 그 둘만 뽑아 준다. 절이 없으면 오늘 할 일이 없다. "
           "번호 · 제목 · 표식만 싣고 이슈 본문은 싣지 않는다.",
           "> - stale 주의: 생성 시각의 스냅샷이다. **이 지시문은 승인이 아니다** — 머지 · 배포 · 재시작 · 삭제 · 설정 변경은 "
           "오너의 승인 문구가 있어야 한다. 생성기: ccc-node `scripts/ccc-work-board.py`(ccc-node#2955).", "",
           f"지시문이 있는 노드: {len(nodes)}개" + (f" ({', '.join(nodes)})" if nodes else ""), ""]
    for node in nodes:
        out += [f"## {node}", ""] + _brief_body(briefs[node], level="###")
    out += [BRIEFS_RULES_TITLE, ""] + [f"- {rule}" for rule in BRIEF_RULES] + [""]
    return "\n".join(out)


def extract_brief(page_text: str, node: str) -> str:
    """One node's section plus the rule block from the briefs page ("" when the
    node has no section)."""
    if not NODE_RE.match(node or ""):
        raise BoardError("node names must be lowercase [a-z0-9._-]")
    lines = page_text.splitlines()

    def section(title: str) -> list:
        try:
            start = lines.index(title)
        except ValueError:
            return []
        end = next((k for k in range(start + 1, len(lines)) if lines[k].startswith("## ")), len(lines))
        return lines[start:end]

    mine = section(f"## {node}")
    if not mine:
        return ""
    return "\n".join(mine + section(BRIEFS_RULES_TITLE)).rstrip() + "\n"


def brief_counts(sections: dict) -> dict:
    return {key: len(rows) for key, rows in sorted(sections.items())}


# ---------------------------------------------------------------------------- publish

def _run(args: Sequence[str], cwd: Optional[Path] = None, timeout: int = 300) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(list(args), cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BoardError(f"{args[0]} failed: {type(exc).__name__}") from None


def _porcelain(worktree: Path) -> list:
    res = _run(["git", "-C", str(worktree), "-c", "core.quotePath=false", "status", "--porcelain=v1", "-z", "--untracked-files=all"])
    if res.returncode != 0:
        raise BoardError(f"git status failed rc={res.returncode}")
    return [e[3:] for e in res.stdout.split("\0") if e]


def next_doc_id(pages: Path) -> str:
    best = 0
    pat = re.compile(r"\[(?:DOC|TM|ND)-(\d+)\]")
    for path in pages.rglob("*.md"):
        try:
            for m in pat.finditer(path.read_text(encoding="utf-8", errors="replace")):
                best = max(best, int(m.group(1)))
        except OSError:
            continue
    return f"DOC-{best + 1}"


def _strip_generated(text: str) -> str:
    return "\n".join(ln for ln in text.splitlines() if not ln.startswith(GENERATED_LINE))


def _plain_page(page: str, flag: str) -> None:
    if not re.match(r"^pages/[A-Za-z0-9._/-]+\.md$", page) or ".." in page:
        raise BoardError(f"{flag} must be a plain path under pages/")


def _write_page(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".work-board.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _wiki_worktree(wiki_agent_bin: str) -> Path:
    res = _run([wiki_agent_bin, "write-path"])
    if res.returncode != 0:
        raise BoardError(f"wiki-agent write-path failed rc={res.returncode}")
    lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    if not lines:
        raise BoardError("wiki-agent write-path printed no path")
    worktree = Path(lines[-1])
    if not (worktree / "pages").is_dir():
        raise BoardError("wiki worktree has no pages/")
    if _porcelain(worktree):
        raise BoardError("wiki worktree is not clean before the board refresh")
    return worktree


def _plan_pages(worktree: Path, snapshot: dict, pages: Sequence[tuple]) -> list:
    """(key, page path, doc id, new text, changed) for every page that is asked for."""
    plans = []
    next_id: Optional[int] = None
    for key, path, renderer in pages:
        if not path:
            continue
        target = worktree / path
        if target.is_symlink():
            raise BoardError("target page is a symlink")
        old = target.read_text(encoding="utf-8") if target.exists() else ""
        m = re.match(r"^# \[(DOC-\d+)\]", old)
        if m:
            doc_id = m.group(1)
        else:  # a new page: allocate once, then count up so two new pages never share an id
            if next_id is None:
                next_id = int(next_doc_id(worktree / "pages").split("-")[1])
            doc_id, next_id = f"DOC-{next_id}", next_id + 1
        new = renderer(snapshot, doc_id)
        plans.append((key, path, doc_id, new, not (old and _strip_generated(old) == _strip_generated(new))))
    return plans


def publish(snapshot: dict, page: str = DEFAULT_PAGE, wiki_agent_bin: str = "wiki-agent",
            dry_run: bool = False, briefs_page: str = "") -> dict:
    """Refresh the board page and, when ``briefs_page`` is given, the per-node
    briefs page (#2955) — both in one Wiki PR, and only the pages that changed."""
    _plain_page(page, "--page")
    if briefs_page:
        _plain_page(briefs_page, "--briefs-page")
        if briefs_page == page:
            raise BoardError("--briefs-page must differ from --page")
    worktree = _wiki_worktree(wiki_agent_bin)
    plans = _plan_pages(worktree, snapshot, (("board", page, render), ("briefs", briefs_page, render_briefs_page)))
    board = next(pl for pl in plans if pl[0] == "board")
    result: dict = {"ok": True, "changed": any(pl[4] for pl in plans), "page": page, "doc_id": board[2]}
    briefs = next((pl for pl in plans if pl[0] == "briefs"), None)
    if briefs is not None:
        result["briefs"] = {"page": briefs[1], "doc_id": briefs[2], "changed": briefs[4]}
    if not result["changed"]:
        return result
    if dry_run:
        return {**result, "dry_run": True, "bytes": len(board[3].encode())}
    wrote = []
    for _, path, _, new, changed in plans:
        if changed:
            _write_page(worktree / path, new)
            wrote.append(path)
    unexpected = [p for p in _porcelain(worktree) if p not in wrote]
    if unexpected:
        raise BoardError(f"unexpected paths changed: {unexpected[:3]}")
    res = _run([wiki_agent_bin, "pr"], cwd=worktree, timeout=600)
    if res.returncode != 0:
        raise BoardError(f"wiki-agent pr failed rc={res.returncode}")
    return {**result, "submitted": True}


# ---------------------------------------------------------------------------- CLI

def _fleet(value: str) -> list:
    names = [v for v in re.split(r"[,\s]+", value or "") if v]
    for n in names:
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$", n):
            raise argparse.ArgumentTypeError("bad login in --fleet-authors")
    return names or list(DEFAULT_FLEET_AUTHORS)


def _summary(snapshot: dict, result: dict) -> str:
    """One result line for the result file, journal and notice.

    Classifies exactly as the page does (``_classified_issues`` with the
    generation time), so 「표식 갱신 필요」 items are counted as such and not as
    날짜 대기/기한 지남 (#3025: the line once said 날짜 대기 81 · 기한 지남 1
    while the page said 78 · 0 with 4 to refresh).
    """
    gen = _kst(snapshot["generated_at"])
    today = gen.date() if gen else date.today()
    issues = _classified_issues(snapshot, today, gen) if gen else [
        {**i, "_bucket": classify(i, today)} for i in snapshot.get("items") or [] if i.get("kind") == "issue"]
    c = Counter(i["_bucket"] for i in issues)
    state = "갱신" if result.get("changed") else "변경 없음"
    overlay = overlay_prs(i for i in snapshot.get("items") or [] if i.get("kind") == "pr")
    order = f" · overlay 순서 질문 1(PR {len(overlay)}건)" if len(overlay) >= 2 else ""
    return (f"현황판 {state}: 열린 이슈 {len(issues)} · 오너 차례 {c.get('owner', 0)} · 날짜 대기 {c.get('date', 0)} · "
            f"표식 갱신 필요 {c.get('refresh', 0)} · 결과 없음 {c.get('noresult', 0)} · 기한 지남 {c.get('overdue', 0)} · "
            f"분류 안 됨 {c.get('unclassified', 0)}{order}")


# ---------------------------------------------------------------------------- no-result watch (#3136)

def _noresult_key(item: dict) -> str:
    return f"{item['repo']}#{item['number']}"


def _one_line(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _noresult_text(new: list, total: int) -> str:
    """One owner notice for the items that became 「결과 없음」 since the last run.

    Marker fields only (repository, number, node, due, next) — never a title or
    a comment body. The responsible node is named so the owner can hand it on."""
    lines = [f"⏰ 예약 결과 없음 {len(new)}건 — 날짜 대기 표식의 기한이 3시간 넘게 지났는데 기한 뒤 코멘트가 "
             f"없습니다(현황판 「결과 없음」 전체 {total}건, ccc-node#3136)."]
    for item in sorted(new, key=_by_due)[:NORESULT_LIST_MAX]:
        status = item.get("status") or {}
        lines.append(f"- {item['repo']}#{item['number']} · 담당 {owner_node(item) or '—'} · 기한 {status.get('due') or '—'}"
                     f" · 다음: {_one_line(status.get('next') or '—', 80)}")
    if len(new) > NORESULT_LIST_MAX:
        lines.append(f"- 외 {len(new) - NORESULT_LIST_MAX}건")
    lines.append("담당 노드가 예약이 돌았는지 확인하고 결과를 올리거나 표식을 고치면 이 목록에서 빠집니다.")
    return "\n".join(lines)


def _write_push_notice(spool: Path, node: str, text: str, dedup: str, tier: str) -> bool:
    """Queue one push record (``ts/event/node/text/dedup/tier``, the shape of
    ``detached_jobs.write_notice``) for the bridge notifier; False when unwritable."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    record = {"ts": ts, "event": NORESULT_EVENT, "node": node, "text": text, "dedup": dedup, "tier": tier}
    final = spool / f"{ts.replace(':', '-')}-{NORESULT_EVENT}-{os.getpid()}.json"
    tmp = final.with_name(final.name + ".tmp")
    try:
        spool.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        os.replace(tmp, final)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return False
    return True


def watch_noresult(items: list, now: datetime, state_file: Path, spool: Path, node: str,
                   tier: str = "notice", dry_run: bool = False) -> dict:
    """Alert once per (issue, due) that turned 「결과 없음」 since the last run.

    ``state_file`` keeps ``{"alerted": {"repo#n": due}}`` for the items that are
    still in the bucket, so an item that leaves it (a result came, the marker
    moved) is forgotten and a new due alerts again. When the notice cannot be
    queued the state is not advanced, so the next run tries again."""
    now = now.astimezone(KST)
    current = {_noresult_key(i): i for i in items
               if i.get("kind", "issue") == "issue" and classify(i, now.date(), now) == "noresult"}
    try:
        alerted = json.loads(state_file.read_text(encoding="utf-8")).get("alerted") or {}
        if not isinstance(alerted, dict):
            alerted = {}
    except (OSError, ValueError, AttributeError):
        alerted = {}
    due = {k: (i.get("status") or {}).get("due") or "" for k, i in current.items()}
    new = [i for k, i in current.items() if alerted.get(k) != due[k]]
    result = {"ok": True, "noresult": len(current), "new": len(new), "notified": False, "dry_run": dry_run,
              "new_items": [_noresult_key(i) for i in sorted(new, key=_by_due)]}
    if dry_run:
        return result
    if new:
        digest = hashlib.sha1("\n".join(sorted(f"{_noresult_key(i)}@{due[_noresult_key(i)]}" for i in new))
                              .encode("utf-8")).hexdigest()[:12]
        if not _write_push_notice(spool, node, _noresult_text(new, len(current)), f"{NORESULT_EVENT}:{digest}", tier):
            return {**result, "ok": False, "error": "push spool unwritable"}
        result["notified"] = True
    keep = {k: due[k] for k in current}
    tmp = state_file.with_name(state_file.name + ".tmp")
    tmp.write_text(json.dumps({"alerted": keep}, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(tmp, state_file)
    return result


def _cmd_watch_noresult(args: argparse.Namespace) -> int:
    state = Path(args.state_dir)
    state.mkdir(parents=True, exist_ok=True)
    lock = open(state / "work-board-noresult.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise BoardError("another no-result watch holds the lock") from None
    items = collect_issues(args.org, args.gh_bin, args.fleet_authors)
    spool = Path(args.spool or os.environ.get("CCC_PUSH_SPOOL", "").strip() or state / "telegram-spool")
    node = os.environ.get("CCC_NODE", "").strip() or os.uname().nodename.split(".")[0]
    result = watch_noresult(items, datetime.now(timezone.utc), state / NORESULT_STATE, spool, node,
                            args.tier, args.dry_run)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


def _cmd_schedules(args: argparse.Namespace) -> int:
    doc = collect_schedules(_node_list(args.nodes), args.self_node, args.ssh_bin)
    Path(args.out).write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    failed = [d["node"] for d in doc["nodes"] if d.get("error")]
    print(json.dumps({"ok": True, "nodes": len(doc["nodes"]), "failed": failed}, ensure_ascii=False))
    return 0


def _cmd_briefs(args: argparse.Namespace) -> int:
    snap = json.loads(Path(args.snapshot).read_text(encoding="utf-8"))
    briefs = build_briefs(snap)
    only = set(_node_list(args.nodes))
    gen = _kst(snap.get("generated_at") or "")
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = {}
    for node, sections in sorted(briefs.items()):
        if not node or not NODE_RE.match(node) or (only and node not in only):
            continue
        (out_dir / f"{node}.md").write_text(render_brief(node, sections, gen), encoding="utf-8")
        written[node] = brief_counts(sections)
    unassigned = sum(len(rows) for rows in (briefs.get("") or {}).values())
    print(json.dumps({"ok": True, "briefs": written, "unassigned": unassigned}, ensure_ascii=False))
    return 0


def _cmd_my_brief(args: argparse.Namespace) -> int:
    """Print this node's section of the briefs page and the rule block — what a
    node's daily task reads. No section means nothing to do (exit 0)."""
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    else:
        _plain_page(args.page, "--page")
        res = _run([args.wiki_agent_bin, "load", args.page])
        if res.returncode != 0:
            raise BoardError(f"wiki-agent load failed rc={res.returncode}")
        text = res.stdout
    brief = extract_brief(text, args.node)
    sys.stdout.write(brief or f"할 일 없음 — 지시문 페이지에 {args.node} 절이 없다.\n")
    return 0


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="fleet work board (#2914)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("collect")
    p.add_argument("--org", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--gh-bin", default="gh")
    p.add_argument("--fleet-authors", type=_fleet, default=_fleet(os.environ.get("CCC_WORK_BOARD_FLEET_AUTHORS", "")))
    p.add_argument("--schedules", default="", help="attach a schedules document (from the schedules command)")
    p.add_argument("--effort-groups", default=os.environ.get("CCC_WORK_BOARD_EFFORT_GROUPS", ""),
                   help="group file for the merged-PR share section (#3242); empty = off")
    p = sub.add_parser("schedules")
    p.add_argument("--nodes", required=True, help="space/comma separated node names (ssh aliases)")
    p.add_argument("--self", dest="self_node", default="", help="this hub's own node name (collected without ssh)")
    p.add_argument("--out", required=True)
    p.add_argument("--ssh-bin", default="ssh")
    p = sub.add_parser("briefs")
    p.add_argument("--snapshot", required=True)
    p.add_argument("--out-dir", required=True, help="one <node>.md per node that has something to do")
    p.add_argument("--nodes", default="", help="only these nodes (space/comma separated); default: all")
    p = sub.add_parser("my-brief")
    p.add_argument("--node", required=True)
    p.add_argument("--page", default=os.environ.get("CCC_WORK_BOARD_BRIEFS_PAGE", "") or DEFAULT_BRIEFS_PAGE)
    p.add_argument("--file", default="", help="read the page from this file instead of wiki-agent load")
    p.add_argument("--wiki-agent-bin", default="wiki-agent")
    p = sub.add_parser("watch-noresult", help="alert once per dated wait that turned 결과 없음 (#3136)")
    p.add_argument("--org", required=True)
    p.add_argument("--gh-bin", default="gh")
    p.add_argument("--fleet-authors", type=_fleet, default=_fleet(os.environ.get("CCC_WORK_BOARD_FLEET_AUTHORS", "")))
    p.add_argument("--state-dir", default=os.environ.get("CCC_STATE_DIR", str(Path.home() / ".claude/state")))
    p.add_argument("--spool", default="", help="push spool folder (default: CCC_PUSH_SPOOL or <state-dir>/telegram-spool)")
    p.add_argument("--tier", default="notice", choices=("info", "notice", "action", "critical"))
    p.add_argument("--dry-run", action="store_true", help="classify and print; queue nothing, keep the state file")
    p = sub.add_parser("render")
    p.add_argument("--snapshot", required=True)
    p.add_argument("--doc-id", default="DOC-0")
    p.add_argument("--out", default="-")
    for name in ("publish", "run"):
        p = sub.add_parser(name)
        if name == "publish":
            p.add_argument("--snapshot", required=True)
        else:
            p.add_argument("--org", required=True)
            p.add_argument("--gh-bin", default="gh")
            p.add_argument("--fleet-authors", type=_fleet,
                           default=_fleet(os.environ.get("CCC_WORK_BOARD_FLEET_AUTHORS", "")))
            p.add_argument("--snapshot-out", default="")
            p.add_argument("--schedule-nodes", default=os.environ.get("CCC_WORK_BOARD_SCHEDULE_NODES", ""),
                           help="also collect node schedules over ssh (stage 3); empty = skip")
            p.add_argument("--self-node", default=os.environ.get("CCC_WORK_BOARD_SELF_NODE", ""))
            p.add_argument("--state-dir", default=os.environ.get("CCC_STATE_DIR", str(Path.home() / ".claude/state")))
            p.add_argument("--effort-groups", default=os.environ.get("CCC_WORK_BOARD_EFFORT_GROUPS", ""),
                           help=f"group file for the merged-PR share section (#3242); default <state-dir>/{EFFORT_FILE}")
        p.add_argument("--page", default=DEFAULT_PAGE)
        p.add_argument("--briefs-page", default=os.environ.get("CCC_WORK_BOARD_BRIEFS_PAGE", ""),
                       help="also publish the per-node briefs page (#2955); empty = off")
        p.add_argument("--wiki-agent-bin", default="wiki-agent")
        p.add_argument("--dry-run", action="store_true")
        p.add_argument("--result-file", default="")
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)

    try:
        if args.cmd == "collect":
            effort = load_effort_groups(Path(args.effort_groups)) if args.effort_groups else None
            snap = collect(args.org, args.gh_bin, args.fleet_authors, effort=effort)
            if args.schedules:
                snap["schedules"] = json.loads(Path(args.schedules).read_text(encoding="utf-8"))
            Path(args.out).write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
            print(json.dumps({"ok": True, "items": len(snap["items"]), "repos": len(snap["repos"])}))
            return 0
        simple = {"schedules": _cmd_schedules, "briefs": _cmd_briefs, "my-brief": _cmd_my_brief,
                  "watch-noresult": _cmd_watch_noresult}
        if args.cmd in simple:
            return simple[args.cmd](args)
        if args.cmd == "render":
            snap = json.loads(Path(args.snapshot).read_text(encoding="utf-8"))
            page = render(snap, args.doc_id if args.doc_id != "DOC-0" else "DOC-1")
            if args.out == "-":
                sys.stdout.write(page)
            else:
                Path(args.out).write_text(page, encoding="utf-8")
            return 0
        lock = None
        if args.cmd == "run":
            state = Path(args.state_dir)
            state.mkdir(parents=True, exist_ok=True)
            lock = open(state / "work-board.lock", "w")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise BoardError("another work-board run holds the lock") from None
            effort = load_effort_groups(Path(args.effort_groups) if args.effort_groups else state / EFFORT_FILE)
            snap = collect(args.org, args.gh_bin, args.fleet_authors, effort=effort)
            if args.schedule_nodes:
                snap["schedules"] = collect_schedules(_node_list(args.schedule_nodes), args.self_node)
            if args.snapshot_out:
                Path(args.snapshot_out).write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
        else:
            snap = json.loads(Path(args.snapshot).read_text(encoding="utf-8"))
        result = publish(snap, args.page, args.wiki_agent_bin, args.dry_run, args.briefs_page)
        line = _summary(snap, result)
        if args.result_file:
            Path(args.result_file).write_text(line + "\n", encoding="utf-8")
        print(json.dumps({**result, "summary": line}, ensure_ascii=False))
        return 0
    except BoardError as exc:
        if getattr(args, "result_file", ""):
            Path(args.result_file).write_text(f"현황판 실패: {exc}\n", encoding="utf-8")
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
