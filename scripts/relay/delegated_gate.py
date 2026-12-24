#!/usr/bin/env python3
"""Delegated approval of docs/test-only PRs on the relay node (a2a-nexus matrix §10.3, ccc-node#2137).

Runs as root on the relay, reached through ``ccc-relay-gate`` (verbs ``approve-pr-delegated`` and
``delegated-stop``) or by a local timer (``digest``). OFF unless the root-owned config says
``A2A_DELEGATED_APPROVAL=on``. The requesting node only names a PR and a head: everything that
decides is read here, from GitHub and from root-owned files. Any doubt means "ask a person".

Stage 1 only: a PR whose every file is a document or a test under BOTH rule sets (v0 and the
stricter candidate), written on a node that is not a hub, with a passing review from another node
on this exact head. The approval itself is the existing ``approve-pr.sh``, which checks the actor,
the head, the base branch and every required check again.

Files (all owned by the running user, not writable by others):
  /etc/ccc-node/delegated-approval.conf   KEY=VALUE, see docs/delegated-approval-gate.md
  /etc/ccc-node/delegated-approval.stop   present = off; written by the automatic stop
  /var/lib/ccc-relay/delegated-approval.jsonl   append-only record

Exit: 0 approved (or a passing dry run) · 75 not delegated, ask a person · 70 stopped by a fault ·
64 usage. One JSON line on stdout. PR text is only searched for fixed markers, never stored.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import importlib.util
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCHEMA = "ccc.delegated-gate.v1"
RULE = "matrix-10.3.stage1"
FLEET = {"jinon86": "seoseo-ai", "seoseo-ai": "jinon86"}  # author -> the account that reviews
PROFILES = {"seoseo-ai": "/root/.config/gh-seoseo-ai", "jinon86": "/root/.config/gh"}
STOP_REASONS = ("hold", "revert", "ledger", "manual")
DAY = 24 * 3600
REVERT_WINDOW = 8 * DAY
DIGEST_OVERDUE = 36 * 3600
LIST_LIMIT = 1000
REPO_RE = re.compile(r"^jinwon-int/[A-Za-z0-9_.-]{1,100}$")
HEAD_RE = re.compile(r"^[0-9a-f]{40}$")
NODE = r"[a-z0-9][a-z0-9-]{0,31}"
AUTHOR_RE = re.compile(rf"^<!-- delegated-approval:v1 author-node=({NODE}) -->\s*$", re.M)
REVIEW_RE = re.compile(
    rf"\A<!-- delegated-review:v1 node=({NODE}) head=([0-9a-f]{{40}}) verdict=(pass|fail) -->\s*(?:\n|\Z)")
REVERTS_RE = re.compile(r"\breverts?\s+(?:([\w.-]+/[\w.-]+))?#(\d+)", re.I)
REVERT_SHA_RE = re.compile(r"\breverts commit ([0-9a-f]{7,40})", re.I)


class Refused(Exception):
    """Not delegated: the reason is a fixed code, never text from the PR."""


class Fault(Exception):
    """The gate cannot keep its own promises: it stops itself."""


# ---- root-owned files -----------------------------------------------------------------------

def _root() -> Path:
    """`/`, or a test root. The override is ignored for any call that arrived over ssh."""
    override = os.environ.get("CCC_DELEGATED_GATE_ROOT", "")
    return Path(override if override and not os.environ.get("SSH_CONNECTION") else "/")


def conf_path() -> Path:
    return _root() / "etc/ccc-node/delegated-approval.conf"


def stop_path() -> Path:
    return _root() / "etc/ccc-node/delegated-approval.stop"


def ledger_path() -> Path:
    return _root() / "var/lib/ccc-relay/delegated-approval.jsonl"


def trusted_text(path: Path) -> str:
    """The file's text if this user owns it, it is a plain file and nobody else may write it."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if info.st_uid != os.geteuid() or info.st_mode & 0o022 or not _is_regular(info.st_mode):
            raise Refused("unsafe-file")
        return handle.read()


def _is_regular(mode: int) -> bool:
    return (mode & 0o170000) == 0o100000


def load_conf() -> dict:
    try:
        text = trusted_text(conf_path())
    except FileNotFoundError:
        return {}
    conf = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            key, sep, value = line.partition("=")
            if not sep or key in conf:
                raise Refused("config-invalid")
            conf[key.strip()] = value.strip()
    return conf


def names(conf: dict, key: str) -> frozenset:
    return frozenset(v.strip() for v in conf.get(key, "").split(",") if v.strip())


def switch_reason(conf: dict) -> str:
    """Why the gate is off, or "" when it is on."""
    if conf.get("A2A_DELEGATED_APPROVAL") != "on":
        return "off"
    if conf.get("A2A_DELEGATED_APPROVAL_KILL", "") not in ("", "0"):
        return "killed"
    if os.path.lexists(stop_path()):
        return "stopped"
    if conf.get("stage") != "1":
        return "stage-not-built"
    if not (names(conf, "repos") and names(conf, "nodes") and names(conf, "hub_nodes")):
        return "config-incomplete"
    if not (conf.get("notify_spool", "").startswith("/") and conf.get("notify_room")):
        return "no-owner-notice"
    return ""


# ---- record ---------------------------------------------------------------------------------

def read_ledger() -> list[dict]:
    """Every row. A row that cannot be read is a fault: the limits below would undercount."""
    try:
        text = trusted_text(ledger_path())
    except FileNotFoundError:
        return []
    try:
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    except ValueError as exc:
        raise Fault("ledger") from exc


def append_ledger(event: str, **fields) -> None:
    now = time.time()
    row = {"schema": SCHEMA, "event": event, "ts": _iso(now), "ts_epoch": now, **fields}
    path = ledger_path()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise Fault("ledger") from exc


def given(ledger: list[dict]) -> list[dict]:
    """Every approval that was sent, one row per head. ``intent`` is written before sending, so an
    approval whose answer was lost is here too, with ``confirmed`` false."""
    done = {(r["repo"], r["pr"], r["head"]) for r in ledger if r.get("event") == "approved"}
    rows = {}
    for row in ledger:
        if row.get("event") == "intent":
            key = (row["repo"], row["pr"], row["head"])
            rows[key] = {**row, "confirmed": key in done}
    return list(rows.values())


@contextlib.contextmanager
def locked():
    """One decision at a time, so two requests cannot both pass the same 24-hour limit."""
    path = ledger_path().with_suffix(".lock")
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle = open(path, "a", encoding="utf-8")
    except OSError as exc:
        raise Fault("ledger") from exc
    with handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _iso(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(text: str) -> float:
    return dt.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()


def notify(conf: dict, event: str, text: str) -> None:
    """One plain line to the owner's room through the relay node's own notice spool."""
    now = time.time()
    record = {"ts": _iso(now), "event": event, "tier": "action", "room": conf["notify_room"],
              "text": text, "dedup": f"{event}:{_iso(now)}"}
    spool = Path(conf["notify_spool"])
    name = f"{_iso(now).replace(':', '-')}-{event}-{secrets.token_hex(4)}.json"
    tmp = spool / f".{name}.part"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    os.replace(tmp, spool / name)


def stop(conf: dict, reason: str, by: str, **fields) -> bool:
    """Turn the gate off until the owner has the file removed. False = it was already stopped."""
    path = stop_path()
    try:
        path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return False
    except OSError as exc:
        raise Fault("stop") from exc
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"reason": reason, "by": by, "ts": _iso(time.time()), **fields}) + "\n")
    with contextlib.suppress(Fault):
        append_ledger("stop", reason=reason, by=by, **fields)
    with contextlib.suppress(OSError, KeyError):
        why = {"hold": "오너의 멈춤 요청", "revert": "위임 승인한 PR이 되돌려짐",
               "ledger": "승인 기록을 남기지 못함", "manual": "노드의 멈춤 요청"}[reason]
        notify(conf, "DelegatedApprovalStop",
               f"승인 위임이 멈췄습니다. 이유: {why}. 지금부터 모든 PR 승인을 다시 여쭙니다. "
               "다시 켜려면 따로 승인이 필요합니다.")
    return True


# ---- what GitHub says -----------------------------------------------------------------------

def load_rules():
    """The classifier installed beside this file, under the same ownership rule as the config."""
    path = HERE / "delegated_approval_shadow.py"
    trusted_text(path)
    spec = importlib.util.spec_from_file_location("delegated_approval_shadow", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def gh_json(*args: str):
    out = subprocess.run(["gh", *args], check=True, capture_output=True, text=True, timeout=60)
    return json.loads(out.stdout)


def merged_since(repo: str, now: float) -> list[dict]:
    rows = gh_json("pr", "list", "--repo", repo, "--state", "merged",
                   "--search", f"merged:>={_iso(now - REVERT_WINDOW)}", "--limit", str(LIST_LIMIT),
                   "--json", "number,title,body,additions,deletions,mergedAt,mergeCommit")
    if len(rows) >= LIST_LIMIT:
        raise Refused("merged-list-too-long")
    return rows


def recent_approvals(rules, repo: str, pr: int, merged: list[dict], ledger: list[dict], now: float):
    """Rows for the 24-hour limit: every PR merged here, by a person or by delegation, and every
    delegated approval that has not merged yet."""
    rows = [{"repo": repo, "ts_epoch": _epoch(m["mergedAt"]), "additions": m["additions"],
             "deletions": m["deletions"], "issue_refs": rules.issue_refs(m["title"], repo)}
            for m in merged]
    seen = {m["number"] for m in merged} | {pr}
    rows += [r for r in given(ledger) if r["repo"] == repo and r["pr"] not in seen and now - r["ts_epoch"] <= DAY]
    return rows


def find_revert(repo: str, merged: list[dict], ledger: list[dict]) -> dict | None:
    """A merged PR that reverts one approved here and was not already the reason for a stop."""
    ours = {r["pr"] for r in given(ledger) if r["repo"] == repo}
    handled = {r.get("revert_pr") for r in ledger if r.get("event") == "stop" and r.get("repo") == repo}
    shas = {(m.get("mergeCommit") or {}).get("oid", ""): m["number"] for m in merged if m["number"] in ours}
    titles = {f'Revert "{m["title"]}"': m["number"] for m in merged if m["number"] in ours}
    for row in merged:
        if row["number"] in handled:
            continue
        text = f'{row["title"]}\n{row.get("body") or ""}'
        hit = {int(n) for where, n in REVERTS_RE.findall(text) if where in ("", repo)} & ours
        for sha in REVERT_SHA_RE.findall(text):
            hit |= {n for full, n in shas.items() if full.startswith(sha.lower())}
        hit |= {n for title, n in titles.items() if row["title"].startswith(title)}
        if hit - {row["number"]}:
            return {"repo": repo, "pr": min(hit), "revert_pr": row["number"]}
    return None


def author_node(body: str, conf: dict) -> str:
    found = set(AUTHOR_RE.findall((body or "").replace("\r\n", "\n")))
    if len(found) != 1:
        raise Refused("author-node-unknown")
    node = found.pop()
    if node in names(conf, "hub_nodes"):
        raise Refused("author-is-hub")
    if node not in names(conf, "nodes"):
        raise Refused("author-node-unknown")
    return node


def reviewer_node(comments: list[dict], head: str, author: str, conf: dict) -> str:
    """A node other than the author's that passed this head. One failing review refuses."""
    passed = set()
    for row in comments:
        match = REVIEW_RE.match((row.get("body") or "").replace("\r\n", "\n"))
        if not match or match[2] != head or (row.get("user") or {}).get("login") not in FLEET:
            continue
        if match[3] == "fail":
            raise Refused("review-failed")
        if row.get("created_at") == row.get("updated_at"):  # an edited comment proves nothing
            passed.add(match[1])
    passed &= names(conf, "nodes") | names(conf, "hub_nodes")
    passed.discard(author)
    if not passed:
        raise Refused("no-review-from-another-node")
    return min(passed)


def evaluate(rules, conf: dict, repo: str, pr: int, head: str, ledger: list[dict], now: float) -> dict:
    """Every stage 1 condition except the ones approve-pr.sh checks. Raises Refused."""
    view = gh_json("pr", "view", str(pr), "--repo", repo, "--json", "headRefOid,body,author,title")
    author = (view.get("author") or {}).get("login") or ""
    if author not in FLEET:
        raise Refused("author-not-fleet")
    if str(view.get("headRefOid") or "").lower() != head:
        raise Refused("head-moved")
    merged = merged_since(repo, now)
    revert = find_revert(repo, merged, ledger)
    if revert:
        stop(conf, "revert", "gate", **revert)
        raise Refused("stopped")
    row = rules.build_row(repo=repo, pr=pr, head=head, approver=FLEET[author], meta=rules.fetch_pr(repo, pr),
                          promotion=False, now=now, node="relay",
                          ledger=recent_approvals(rules, repo, pr, merged, ledger, now))
    candidate = row["candidate"]
    if row["shadow_tier"] != "L1":
        raise Refused(row["rule_id"])
    if candidate.get("tier") != "L1" or candidate.get("determined") is not True:
        raise Refused(candidate["rule"])
    wrote = author_node(view.get("body") or "", conf)
    comments = rules.json_pages(subprocess.run(
        ["gh", "api", f"repos/{repo}/issues/{pr}/comments?per_page=100", "--paginate"],
        check=True, capture_output=True, text=True, timeout=60).stdout)
    return {"repo": repo, "pr": pr, "head": head, "rule": RULE, "tier": "L1", "author": author,
            "approver": FLEET[author], "author_node": wrote,
            "reviewer_node": reviewer_node(comments, head, wrote, conf),
            "rules": candidate["rules"], "rules_source": candidate["rules_source"],
            "issue_refs": row["issue_refs"], "additions": row["additions"], "deletions": row["deletions"],
            "files": row["files"]}


# ---- commands -------------------------------------------------------------------------------

def profile(author_account: str) -> str:
    override = os.environ.get("CCC_DELEGATED_GATE_PROFILE", "")
    return override if override and _root() != Path("/") else PROFILES[FLEET[author_account]]


def call_approve(evidence: dict, dry_run: bool) -> None:
    """The ordinary relay half; its own checks decide, its text says this was a delegated approval."""
    done = subprocess.run(
        ["/bin/bash", str(HERE / "approve-pr.sh"), evidence["repo"], str(evidence["pr"]), evidence["head"],
         profile(evidence["author"]), "1" if dry_run else "0", evidence["approver"], evidence["author"], ""],
        env={**os.environ, "CCC_DELEGATED_RULE": RULE}, capture_output=True, text=True, timeout=300)
    if done.returncode != 0:
        sys.stderr.write(done.stderr)
        raise Refused("approve-check-failed" if dry_run else "approve-failed")


def digest_overdue(ledger: list[dict], now: float) -> bool:
    last = max((r["ts_epoch"] for r in ledger if r.get("event") == "digest"), default=0.0)
    waiting = [r["ts_epoch"] for r in given(ledger) if r["ts_epoch"] > last]
    return bool(waiting) and now - min(waiting) > DIGEST_OVERDUE


def cmd_approve(conf: dict, repo: str, pr: int, head: str, dry_run: bool) -> dict:
    off = switch_reason(conf)
    if off and not (dry_run and off in ("off", "killed", "stopped")):
        raise Refused(off)
    if repo not in names(conf, "repos"):
        raise Refused("repo-not-listed")
    # Any fleet profile may read; the approval below uses the one the PR's author does not own.
    os.environ["GH_CONFIG_DIR"] = profile("jinon86")
    ledger, now = read_ledger(), time.time()
    if digest_overdue(ledger, now):
        raise Refused("digest-overdue")
    if any(r.get("event") == "approved" and (r["repo"], r["pr"], r["head"]) == (repo, pr, head) for r in ledger):
        return {"approved": True, "already_approved": True, "repo": repo, "pr": pr, "head": head}
    evidence = evaluate(load_rules(), conf, repo, pr, head, ledger, now)
    call_approve(evidence, dry_run=True)
    if dry_run:
        return {"dry_run": True, "switch": off or "on", **evidence}
    append_ledger("intent", **evidence)       # no record, no approval
    if switch_reason(load_conf()):            # stopped while we were reading
        raise Refused("stopped")
    call_approve(evidence, dry_run=False)
    append_ledger("approved", **evidence)
    return {"approved": True, **evidence}


def cmd_digest(conf: dict) -> dict:
    """Once a day: look for reverts everywhere, then tell the owner what was approved."""
    ledger, now = read_ledger(), time.time()
    os.environ["GH_CONFIG_DIR"] = profile("jinon86")
    recent = {r["repo"] for r in given(ledger) if now - r["ts_epoch"] <= REVERT_WINDOW}
    for repo in sorted(recent):
        revert = find_revert(repo, merged_since(repo, now), ledger)
        if revert:
            stop(conf, "revert", "digest", **revert)
    last = max((r["ts_epoch"] for r in ledger if r.get("event") == "digest"), default=0.0)
    rows = [r for r in given(ledger) if r["ts_epoch"] > last]
    if rows:
        lines = [f"- https://github.com/{r['repo']}/pull/{r['pr']} (검토: {r['reviewer_node']})"
                 + ("" if r["confirmed"] else " — 승인이 들어갔는지 확인 필요") for r in rows]
        notify(conf, "DelegatedApprovalDigest",
               f"위임으로 승인한 문서·시험 PR {len(rows)}건입니다.\n" + "\n".join(lines)
               + "\n위임을 멈추려면 「위임 멈춤」이라고 답해 주세요.")
        append_ledger("digest", count=len(rows))
    return {"digest": len(rows), "stopped": os.path.lexists(stop_path())}


def parse_target(args: list[str]) -> tuple[str, int, str, bool]:
    if len(args) != 4 or not REPO_RE.match(args[0]) or not re.match(r"^[1-9][0-9]{0,8}$", args[1]) \
            or not HEAD_RE.match(args[2]) or args[3] not in ("0", "1"):
        raise ValueError("usage: approve REPO PR HEAD DRY_RUN(0|1)")
    return args[0], int(args[1]), args[2], args[3] == "1"


def run(argv: list[str]) -> dict:
    command, args = (argv[0] if argv else ""), argv[1:]
    if command == "approve":
        target = parse_target(args)
        conf = load_conf()
        if target[3]:  # a dry run records nothing, so it needs no lock
            return cmd_approve(conf, *target)
        if switch_reason(conf):  # off: touch no file, read nothing else
            raise Refused(switch_reason(conf))
        with locked():
            return cmd_approve(load_conf(), *target)
    if command == "stop" and len(args) == 2 and re.fullmatch(NODE, args[0]) and args[1] in ("hold", "manual"):
        return {"stopped": True, "already_stopped": not stop(load_conf(), args[1], args[0])}
    if command == "digest" and not args:
        conf = load_conf()  # an approval given before the switch went off is still reported
        if not (conf.get("notify_room") and ledger_path().exists()):
            return {"digest": 0}
        with locked():
            return cmd_digest(conf)
    raise ValueError("usage: approve REPO PR HEAD DRY_RUN | stop NODE hold|manual | digest")


def main(argv: list[str]) -> int:
    try:
        out, code = {"ok": True, **run(argv)}, 0
    except ValueError as exc:
        out, code = {"ok": False, "error": "usage"}, 64
        print(exc, file=sys.stderr)
    except Refused as exc:
        out, code = {"ok": False, "delegated": False, "reason": str(exc)}, 75
    except Fault as exc:
        with contextlib.suppress(Exception):
            stop(load_conf(), "ledger", "gate")
        out, code = {"ok": False, "delegated": False, "reason": f"fault-{exc}"}, 70
    except Exception as exc:  # an answer we could not read is not a yes
        out, code = {"ok": False, "delegated": False, "reason": f"error-{type(exc).__name__}"}, 75
    print(json.dumps(out, ensure_ascii=False, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
