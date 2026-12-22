"""Hermetic tests for scripts/ccc-work-board.py and scripts/ccc_issue_status.py (#2914).

GitHub and wiki-agent are stubbed with small executables in a temp folder, so
every assertion is about the board's own contract — markers, classification,
body-free and escaped output, external authors, publish-only-on-change — and
never about the organisation's real issues.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


def _load(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


st = _load("ccc_issue_status", "ccc_issue_status.py")
board = _load("ccc_work_board", "ccc-work-board.py")

BODY = "SECRET BODY TEXT please never copy me"
ORG = "example-org"


# ---------------------------------------------------------------- markers

def test_format_and_parse_round_trip():
    s = st.validate("date", "alpha", "2026-11-29T20:00", 'say "hi" \\ there')
    marker = st.format_marker(s)
    assert marker.startswith("<!-- status:v1 waiting=date node=alpha due=2026-11-29T20:00 next=")
    got, err = st.parse_body(marker + "\n" + BODY)
    assert err is None and got == s


@pytest.mark.parametrize("args,reason", [
    (("later",), "waiting must be"),
    (("date",), "needs due"),
    (("owner", "Alpha"), "lowercase"),
    (("owner", "", "2026-13-01"), "real date"),
    (("owner", "", "29-11-2026"), "YYYY-MM-DD"),
    (("owner", "", "", "x" * 81), "at most 80"),
    (("owner", "", "", "two\nlines"), "one line"),
    (("owner", "", "", "a --> b"), "-->"),
])
def test_validate_refuses(args, reason):
    with pytest.raises(st.StatusError, match=reason):
        st.validate(*args)


def test_marker_must_start_a_line():
    body = "see the example `<!-- status:v1 waiting=owner -->` in the docs"
    assert st.parse_body(body) == (None, None)


def test_invalid_marker_is_reported_not_dropped():
    status, err = st.parse_body("<!-- status:v1 waiting=date node=alpha -->")
    assert status is None and "needs due" in err


def test_latest_marker_wins_and_invalid_newer_is_flagged():
    comments = [
        {"created_at": "2026-11-01T00:00:00Z", "body": "<!-- status:v1 waiting=node node=alpha -->\n" + BODY},
        {"created_at": "2026-11-02T00:00:00Z", "body": "<!-- status:v1 waiting=owner node=beta next=\"merge\" -->"},
        {"created_at": "2026-11-03T00:00:00Z", "body": "<!-- status:v1 waiting=nobody -->"},
        {"created_at": "2026-11-04T00:00:00Z",
         "body": "<!-- issue-claim:v1 node=gamma session=s1 state=active -->\nclaim"},
    ]
    state = st.latest(comments)
    assert state["status"] == {"waiting": "owner", "node": "beta", "due": "", "next": "merge"}
    assert state["status_at"] == "2026-11-02T00:00:00Z"
    assert "waiting must be" in state["invalid"] and state["invalid_at"] == "2026-11-03T00:00:00Z"
    assert state["claim"]["node"] == "gamma" and state["claim"]["state"] == "active"
    assert BODY not in json.dumps(state)


def test_cli_set_dry_run_and_refusal(capsys):
    assert st.main(["set", "--repo", "o/r", "--issue", "7", "--waiting", "owner", "--node", "alpha",
                    "--next", "approve", "--note", "short line", "--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["body"] == '<!-- status:v1 waiting=owner node=alpha next="approve" -->\nshort line'
    assert st.main(["set", "--repo", "o/r", "--issue", "7", "--waiting", "date", "--dry-run"]) == 2
    assert "needs due" in json.loads(capsys.readouterr().out)["error"]


def test_replace_marker_swaps_only_the_last_marker_line():
    old = '<!-- status:v1 waiting=date node=a due=2026-11-01 next="x" -->\nreport ' + BODY + '\n' \
          '<!-- status:v1 waiting=node node=a next="y" -->\ntail'
    new = st.replace_marker(old, '<!-- status:v1 waiting=owner node=a next="z" -->')
    assert new.startswith('<!-- status:v1 waiting=date node=a due=2026-11-01 next="x" -->\nreport ' + BODY)
    assert new.endswith('<!-- status:v1 waiting=owner node=a next="z" -->\ntail')
    assert st.parse_body(new)[0].waiting == "owner"
    with pytest.raises(st.StatusError):
        st.replace_marker("no marker here", "<!-- status:v1 waiting=owner -->")


def test_own_marker_comment_only_when_newest_marker_is_ours():
    mk = '<!-- status:v1 waiting=node node=a -->'
    mine = {"id": 1, "user": "me", "body": mk}
    theirs = {"id": 2, "user": "them", "body": mk}
    plain = {"id": 3, "user": "them", "body": "result without marker"}
    assert st.own_marker_comment([theirs, mine, plain], "me", "a")["id"] == 1
    assert st.own_marker_comment([mine, theirs], "me", "a") is None
    assert st.own_marker_comment([plain], "me", "a") is None
    assert st.own_marker_comment([mine], "", "a") is None


def test_own_marker_comment_needs_the_same_node_on_a_shared_account():
    """#3118: several nodes write through one account, so the account alone does
    not make a marker ours — the newest marker must also name --node."""
    other = {"id": 4, "user": "me", "body": '<!-- status:v1 waiting=node node=b next="b의 다음 단계" -->\n' + BODY}
    mine = {"id": 1, "user": "me", "body": '<!-- status:v1 waiting=node node=a -->'}
    no_node = {"id": 6, "user": "me", "body": '<!-- status:v1 waiting=owner -->'}
    broken = {"id": 7, "user": "me", "body": '<!-- status:v1 waiting=soon node=a -->'}
    assert st.own_marker_comment([mine, other], "me", "a") is None
    assert st.replace_refusal(other, "me", "a") == "newest marker belongs to node=b"
    assert st.own_marker_comment([other, mine], "me", "a")["id"] == 1
    assert st.own_marker_comment([mine], "me", "") is None
    assert st.replace_refusal(mine, "me", "").startswith("--node is empty")
    assert st.replace_refusal(no_node, "me", "a") == "newest marker has no node"
    assert st.replace_refusal(broken, "me", "a") == "newest marker is invalid"
    assert st.replace_refusal(None, "me", "a") == "no status marker on the issue"
    assert st.replace_refusal(mine, "you", "a") == "newest marker was written by another account"
    assert BODY not in st.replace_refusal(other, "me", "a")


def _status_gh(tmp: Path, comments: list) -> Path:
    """A gh stand-in for ccc_issue_status.py set --replace: answers `api user`
    and the comment list, and records every write (PATCH or POST)."""
    (tmp / "comments.json").write_text(json.dumps(comments), encoding="utf-8")
    return _exe(tmp / "gh", f"""#!{sys.executable}
import json, sys
a = sys.argv[1:]
log = open({str(tmp / "calls.jsonl")!r}, "a", encoding="utf-8")
if a[:2] == ["api", "user"]:
    print("me")
elif a[:2] == ["api", "--paginate"]:
    for c in json.load(open({str(tmp / "comments.json")!r}, encoding="utf-8")):
        print(json.dumps(c))
elif a[:3] == ["api", "-X", "PATCH"]:
    log.write(json.dumps({{"op": "patch", "path": a[3], "body": a[5][5:]}}) + "\\n")
    print("https://example.invalid/patch")
else:
    log.write(json.dumps({{"op": "post", "path": a[1], "body": a[3][5:]}}) + "\\n")
    print("https://example.invalid/post")
""")


def _calls(tmp: Path) -> list:
    f = tmp / "calls.jsonl"
    return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []


def test_cli_set_replace_edits_own_marker_and_keeps_text(tmp_path, capsys):
    old = '<!-- status:v1 waiting=date node=alpha due=2026-11-29 next="wait" -->\n' + BODY
    gh = _status_gh(tmp_path, [{"id": 5, "user": "them", "body": '<!-- status:v1 waiting=owner -->'},
                               {"id": 9, "user": "me", "body": old},
                               {"id": 11, "user": "them", "body": "a plain reply"}])
    base = ["set", "--repo", "o/r", "--issue", "7", "--waiting", "owner", "--node", "alpha", "--next", "approve",
            "--replace", "--gh-bin", str(gh)]
    assert st.main(base + ["--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "edit" and out["comment_id"] == 9 and BODY not in json.dumps(out)
    assert _calls(tmp_path) == []
    assert st.main(base) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "edit" and BODY not in json.dumps(out)
    (call,) = _calls(tmp_path)
    assert call["op"] == "patch" and call["path"].endswith("/issues/comments/9")
    assert call["body"] == '<!-- status:v1 waiting=owner node=alpha next="approve" -->\n' + BODY


def test_cli_set_replace_posts_when_newest_marker_is_not_ours(tmp_path, capsys):
    gh = _status_gh(tmp_path, [{"id": 9, "user": "me", "body": '<!-- status:v1 waiting=node -->'},
                               {"id": 10, "user": "them", "body": '<!-- status:v1 waiting=owner -->'}])
    assert st.main(["set", "--repo", "o/r", "--issue", "7", "--waiting", "node", "--replace",
                    "--gh-bin", str(gh)]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "post"
    (call,) = _calls(tmp_path)
    assert call["op"] == "post" and call["body"] == "<!-- status:v1 waiting=node -->"
    assert st.main(["set", "--repo", "o/r", "--issue", "7", "--waiting", "node", "--replace", "--note", "x",
                    "--gh-bin", str(gh)]) == 2
    assert "--note cannot be combined" in json.loads(capsys.readouterr().out)["error"]


def test_cli_set_replace_posts_when_newest_marker_is_another_nodes_on_our_account(tmp_path, capsys):
    """#3118 regression: same account, other node — post, never touch its comment."""
    theirs = '<!-- status:v1 waiting=node node=beta next="beta step" -->\n' + BODY
    gh = _status_gh(tmp_path, [{"id": 9, "user": "me", "body": '<!-- status:v1 waiting=node node=alpha -->'},
                               {"id": 12, "user": "me", "body": theirs}])
    base = ["set", "--repo", "o/r", "--issue", "7", "--waiting", "owner", "--node", "alpha", "--next", "approve",
            "--replace", "--gh-bin", str(gh)]
    assert st.main(base + ["--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "post" and out["reason"] == "newest marker belongs to node=beta"
    assert BODY not in json.dumps(out) and _calls(tmp_path) == []
    assert st.main(base) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "post" and out["reason"] == "newest marker belongs to node=beta"
    (call,) = _calls(tmp_path)
    assert call["op"] == "post" and call["path"].endswith("/issues/7/comments")
    assert call["body"] == '<!-- status:v1 waiting=owner node=alpha next="approve" -->'


# ---------------------------------------------------------------- stubbed GitHub

def _exe(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def fake_gh(tmp: Path, issues: dict, prs: dict, repos=("alpha-repo", "beta-repo"), closed=(),
            merged=None, pushed=None, fail_repo="") -> Path:
    """A gh stand-in answering the board's GraphQL queries from fixtures.

    The repository list comes in two pages to exercise pagination. ``merged``
    maps a repository to merge dates for the #3242 count searches, which are
    logged to ``merged-queries.log``; ``pushed`` sets ``pushedAt``.
    """
    fixture = tmp / "fixture.json"
    fixture.write_text(json.dumps({"issues": issues, "prs": prs, "repos": list(repos), "closed": list(closed),
                                   "merged": merged or {}, "pushed": pushed or {}, "fail_repo": fail_repo,
                                   "log": str(tmp / "merged-queries.log")}),
                       encoding="utf-8")
    script = f"""#!{sys.executable}
import json, sys
fx = json.load(open({str(fixture)!r}))
args = sys.argv[1:]
vals = {{}}
for i, a in enumerate(args):
    if a in ("-f", "-F") and i + 1 < len(args):
        k, _, v = args[i + 1].partition("=")
        vals[k] = v
q = vals.get("query", "")
def page(nodes): return {{"pageInfo": {{"hasNextPage": False, "endCursor": None}}, "nodes": nodes}}
if "organization(" in q:
    names = fx["repos"]
    if not vals.get("after"):
        data = {{"organization": {{"repositories": {{"pageInfo": {{"hasNextPage": True, "endCursor": "c1"}},
                 "nodes": [{{"name": names[0], "isPrivate": True, "pushedAt": fx["pushed"].get(names[0])}}]}}}}}}
    else:
        data = {{"organization": {{"repositories": page([{{"name": n, "isPrivate": False,
                 "pushedAt": fx["pushed"].get(n)}} for n in names[1:]])}}}}
elif "issues(" in q:
    data = {{"repository": {{"issues": page(fx["issues"].get(vals["name"], []))}}}}
elif "pullRequests(" in q:
    data = {{"repository": {{"pullRequests": page(fx["prs"].get(vals["name"], []))}}}}
elif "search(" in q and "closedAt" in q:
    assert "is:closed closed:>=" in vals.get("q", "")
    data = {{"search": page(fx["closed"])}}
elif "search(" in q and "is:pr is:merged" in vals.get("q", ""):
    import re
    m = re.match(r"^repo:[^/]+/([A-Za-z0-9._-]+) is:pr is:merged merged:>=([0-9-]{{10}})$", vals["q"])
    assert m, vals["q"]
    open(fx["log"], "a").write(vals["q"] + chr(10))
    if m.group(1) == fx["fail_repo"]:
        sys.stderr.write("rate limited"); sys.exit(1)
    data = {{"search": {{"issueCount": sum(1 for d in fx["merged"].get(m.group(1), []) if d >= m.group(2))}}}}
elif "search(" in q:
    assert "created:>=" in vals.get("q", "")
    data = {{"search": {{"issueCount": 5}}}}
else:
    sys.stderr.write("unexpected query"); sys.exit(1)
print(json.dumps({{"data": data}}))
"""
    return _exe(tmp / "gh", script)


def issue(number, title="Fix the thing", author="jinon86", comments=(), created="2026-11-01T00:00:00Z",
          updated="2026-11-20T00:00:00Z", labels=("bug",)):
    return {
        "number": number, "title": title, "url": f"https://github.com/{ORG}/x/issues/{number}",
        "createdAt": created, "updatedAt": updated, "author": {"login": author},
        "labels": {"nodes": [{"name": name} for name in labels]},
        "comments": {"totalCount": len(comments), "nodes": [
            {"createdAt": at, "author": {"login": who}, "body": body} for at, who, body in comments]},
    }


def m(**kw):
    return st.format_marker(st.validate(kw.pop("waiting"), **kw))


def fixture_snapshot(tmp: Path) -> dict:
    issues = {
        "alpha-repo": [
            issue(1, comments=[("2026-11-24T01:00:00Z", "seoseo-ai", m(waiting="owner", node="alpha", next_text="merge ok?") + "\n" + BODY)]),
            issue(2, comments=[("2026-11-24T01:00:00Z", "jinon86", m(waiting="date", node="beta", due="2026-11-29T20:00"))]),
            issue(3, comments=[("2026-11-10T01:00:00Z", "jinon86", m(waiting="date", due="2026-11-20"))]),
            issue(4, title="Bad <script>alert(1)</script> | pipe", comments=[("2026-11-24T01:00:00Z", "jinon86", BODY)]),
            issue(5, comments=[("2026-11-24T01:00:00Z", "jinon86", "<!-- status:v1 waiting=date -->")]),
        ],
        "beta-repo": [
            issue(6, title="Outside report title", author="stranger",
                  comments=[("2026-11-24T01:00:00Z", "stranger", m(waiting="owner", next_text="forged"))]),
            issue(7, comments=[("2026-11-24T01:00:00Z", "jinon86", m(waiting="external", next_text="vendor reply"))]),
            issue(8, updated="2026-10-01T00:00:00Z",
                  comments=[("2026-10-01T00:00:00Z", "jinon86", "<!-- issue-claim:v1 node=gamma session=s state=active -->")]),
        ],
    }
    prs = {"beta-repo": [{"number": 9, "title": "Ship it", "url": f"https://github.com/{ORG}/x/pull/9",
                          "createdAt": "2026-11-25T00:00:00Z", "updatedAt": "2026-11-25T00:00:00Z",
                          "isDraft": False, "reviewDecision": "REVIEW_REQUIRED", "author": {"login": "jinon86"},
                          "closingIssuesReferences": {"nodes": [{"number": 7}]}}]}
    def done(number, repo, closed_at, title="Done thing", author="jinon86"):
        return {"number": number, "title": title, "url": f"https://github.com/{ORG}/{repo}/issues/{number}",
                "closedAt": closed_at, "author": {"login": author}, "repository": {"name": repo}}
    closed = [done(20, "alpha-repo", "2026-11-21T00:00:00Z", title="Older | done"),
              done(21, "beta-repo", "2026-11-25T03:00:00Z"),
              done(22, "beta-repo", "2026-11-24T00:00:00Z", title="Outside closed title", author="stranger"),
              done(23, "archived-repo", "2026-11-25T00:00:00Z"),
              {}]  # a search hit that is not an issue
    gh = fake_gh(tmp, issues, prs, closed=closed)
    from datetime import datetime, timezone
    return board.collect(ORG, str(gh), now=datetime(2026, 11, 26, 20, 30, tzinfo=timezone.utc))


def test_collect_is_body_free_and_reads_fleet_markers_only(tmp_path):
    snap = fixture_snapshot(tmp_path)
    assert snap["schema"] == board.SCHEMA and [r["name"] for r in snap["repos"]] == ["alpha-repo", "beta-repo"]
    assert snap["counts"] == {"opened_7d": 5, "closed_7d": 3}
    raw = json.dumps(snap, ensure_ascii=False)
    assert BODY not in raw and "body" not in raw
    by = {(i["repo"], i["number"]): i for i in snap["items"]}
    outside = by[("beta-repo", 6)]
    assert outside["author_external"] and outside["title"] == "" and outside["status"] is None
    assert by[("alpha-repo", 1)]["status"]["waiting"] == "owner"
    assert by[("beta-repo", 9)]["kind"] == "pr" and by[("beta-repo", 9)]["closes"] == [7]
    closed = {(i["repo"], i["number"]): i for i in snap["closed"]}
    assert sorted(closed) == [("alpha-repo", 20), ("beta-repo", 21), ("beta-repo", 22)]  # archived repo dropped
    assert closed[("beta-repo", 22)]["author_external"] and closed[("beta-repo", 22)]["title"] == ""
    assert set(closed[("beta-repo", 21)]) == {"repo", "kind", "number", "title", "url", "author_external", "closed_at"}


def test_render_lists_recently_closed_newest_first(tmp_path):
    snap = fixture_snapshot(tmp_path)
    page = board.render(snap, "DOC-77")
    section = page.split("## 최근 7일 닫힌 이슈 (3건)", 1)[1].split("\n## ", 1)[0]
    rows = [r for r in section.splitlines() if r.startswith("| ") and "#" in r]
    assert [re.search(r"\[#(\d+)\]", r).group(1) for r in rows] == ["21", "22", "20"]
    assert "| 11-25 |" in rows[0] and "Older \\| done" in rows[2]
    assert "Outside closed title" not in page and "(외부 작성)" in rows[1]
    assert page.index("## 최근 7일 닫힌 이슈") < page.index("## 열린 PR")
    assert "| 최근 7일 닫힌 이슈 | 3 |" in page
    older = {k: v for k, v in snap.items() if k != "closed"}
    assert "최근 7일 닫힌 이슈 (" not in board.render(older, "DOC-77")  # old snapshots still render
    empty = board.render({**snap, "closed": []}, "DOC-77")
    assert "## 최근 7일 닫힌 이슈 (0건)\n\n완료와" in empty and "없음." in empty.split("## 최근 7일 닫힌 이슈", 1)[1]


def test_render_buckets_and_escaping(tmp_path):
    snap = fixture_snapshot(tmp_path)
    page = board.render(snap, "DOC-77")
    assert page.startswith("# [DOC-77] 플릿 미진행 작업 현황판 (자동 생성)")
    assert BODY not in page and "Outside report title" not in page and "forged" not in page
    assert "<script>" not in page and "&lt;script&gt;" in page and "\\| pipe" in page
    today = date(2026, 11, 27)
    items = {i["number"]: i for i in snap["items"] if i["kind"] == "issue"}
    assert board.classify(items[1], today) == "owner"
    assert board.classify(items[2], today) == "date"
    assert board.classify(items[3], today) == "overdue"
    assert board.classify(items[4], today) == "unclassified"
    assert board.classify(items[5], today) == "invalid"
    assert board.classify(items[7], today) == "external"
    assert board.owner_node(items[8]) == "gamma"

    def count(title):
        mt = re.search(rf"^## {title} \((\d+)건\)$", page, re.M)
        return int(mt.group(1)) if mt else None
    assert board.classify(items[6], today) == "outside"  # its own "marker" is not a fleet comment
    # #3 (due 11-20, nothing after it) is 「결과 없음」 on the page, which classifies with the
    # generation time; without a clock (above) it is still plain 기한 지남.
    assert (count("오너 차례"), count("날짜 대기"), count("외부 대기"), count("결과 없음"), count("기한 지남"),
            count("표식 오류"), count("외부 작성"), count("분류 안 됨"), count("열린 PR")) == (1, 1, 1, 1, 0, 1, 1, 2, 1)
    assert "merge ok?" in page and "(외부 작성)" in page and "| 리뷰 대기 | #7 |" in page
    assert "| 14일 이상 활동 없음 | 1 |" in page


# ---------------------------------------------------------------- pilot cap (owner rule 2026-12-22)

def _pilot_wait(number, node, nxt):
    return {"repo": "alpha-repo", "kind": "issue", "number": number, "title": f"t{number}", "url": "",
            "status": {"waiting": "date", "node": node, "due": "2026-12-01", "next": nxt},
            "status_at": "2026-11-26T00:00:00Z"}


def test_observing_counts_only_pilot_judgements():
    items = [_pilot_wait(1, "gamma", "2주 시범 판정"), _pilot_wait(2, "gamma", "재발 여부 확인"),
             _pilot_wait(3, "delta", "12-01 배포 실행"), _pilot_wait(4, "", "효과 재측정")]
    assert [i["number"] for i in board.observing(items)] == [1, 2, 4]
    assert board.observing([{**_pilot_wait(5, "gamma", ""), "status": None}]) == []
    note = "\n".join(board._observe_note(items))
    assert "관찰·판정 3건" in note and "노드별: gamma 2 · (없음) 1." in note and "상한에 닿았다" not in note
    assert board._observe_note([items[2]]) == []


def test_observe_note_says_when_the_cap_is_reached():
    rows = [_pilot_wait(n, "gamma", "관찰 종료 점검") for n in range(1, board.OBSERVE_CAP + 1)]
    assert "상한에 닿았다" in board._observe_note(rows)[0]
    assert "상한에 닿았다" not in board._observe_note(rows[1:])[0]


def test_page_shows_the_observation_count_next_to_the_cap(tmp_path):
    snap = fixture_snapshot(tmp_path)
    page = board.render(snap, "DOC-77")
    want = len(board.observing([i for i in snap["items"] if i["kind"] == "issue"
                                and board.classify(i, date(2026, 11, 27)) == "date"]))
    assert f"| 관찰·판정 (상한 {board.OBSERVE_CAP}) | {want} |" in page


# ---------------------------------------------------------------- overlay PRs (#3134)

OVERLAY = ("alpha-repo", ("claude/CLAUDE.md.template", "claude/output-styles/ccc-report.md"))


def _pr(number, paths, author="jinon86"):
    return {"number": number, "title": f"PR {number}", "url": f"https://github.com/{ORG}/x/pull/{number}",
            "createdAt": "2026-11-25T00:00:00Z", "updatedAt": "2026-11-25T00:00:00Z", "isDraft": False,
            "reviewDecision": "REVIEW_REQUIRED", "author": {"login": author},
            "closingIssuesReferences": {"nodes": []}, "files": {"nodes": [{"path": p} for p in paths]}}


def _overlay_snapshot(tmp_path, prs):
    from datetime import datetime, timezone
    return board.collect(ORG, str(fake_gh(tmp_path, {}, prs)), now=datetime(2026, 11, 26, 20, 30, tzinfo=timezone.utc),
                         overlay=OVERLAY)


def test_overlay_comes_from_the_fleet_eval_lock(tmp_path):
    lock = json.loads((HERE.parent / "eval" / "fleet-eval.lock.json").read_text(encoding="utf-8"))
    repo, paths = board.load_overlay()
    assert repo == lock["repo"].rpartition("/")[2] and paths == tuple(lock["overlay"]) and paths
    assert board.load_overlay(tmp_path / "missing.json") == ("", ())
    (tmp_path / "bad.json").write_text("[1]", encoding="utf-8")
    assert board.load_overlay(tmp_path / "bad.json") == ("", ())


def test_two_open_overlay_prs_are_marked_and_ask_the_owner_for_an_order(tmp_path):
    snap = _overlay_snapshot(tmp_path, {
        "alpha-repo": [_pr(30, ["claude/CLAUDE.md.template"]),
                       _pr(31, ["scripts/x.py", "claude/output-styles/ccc-report.md"]),
                       _pr(32, ["README.md"])],
        # The same path in another repository is not the overlay.
        "beta-repo": [_pr(33, ["claude/CLAUDE.md.template"])],
    })
    flags = {i["number"]: i["overlay"] for i in snap["items"] if i["kind"] == "pr"}
    assert flags == {30: True, 31: True, 32: False, 33: False}
    assert "README.md" not in json.dumps(snap) and "files" not in snap["items"][0]  # body-free: no file list
    page = board.render(snap, "DOC-77")
    owner = page.split("## 오너 차례", 1)[1].split("\n## ", 1)[0]
    assert "**순서 질문**" in owner and "PR 2건" in owner and "#30" in owner and "#31" in owner
    assert "#32" not in owner and "#33" not in owner and "STALE_RUN" in owner
    rows = {int(mt.group(1)): line for line in page.splitlines()
            for mt in [re.match(r"^\| [^|]+ \| \[#(\d+)\]", line)] if mt and "/pull/" in line}
    assert [n for n, line in sorted(rows.items()) if "overlay 변경" in line] == [30, 31]
    assert "overlay 순서 질문 1(PR 2건)" in board._summary(snap, {"changed": True})


def test_one_overlay_pr_is_marked_without_a_question(tmp_path):
    snap = _overlay_snapshot(tmp_path, {"alpha-repo": [_pr(30, ["claude/CLAUDE.md.template"]), _pr(32, ["a.py"])]})
    page = board.render(snap, "DOC-77")
    assert "**순서 질문**" not in page and "리뷰 대기 · overlay 변경" in page
    assert "overlay" not in board._summary(snap, {"changed": False})
    # A snapshot written before #3134 has no "overlay" key and renders as before.
    old = {**snap, "items": [{k: v for k, v in i.items() if k != "overlay"} for i in snap["items"]]}
    assert "overlay 변경" not in board.render(old, "DOC-77")


def _dated(number, marked_at, due, later=(), labels=("bug",), author="jinon86"):
    return issue(number, author=author, labels=labels, comments=[
        (marked_at, "seoseo-ai", m(waiting="date", due=due, next_text="scheduled check")), *later])


def test_result_after_due_needs_a_fleet_comment_after_the_due_time(tmp_path):
    issues = {"alpha-repo": [
        # due 09:00 KST, the scheduled job posts its result at 09:00:31 KST -> refresh
        _dated(1, "2026-11-27T03:43:20Z", "2026-11-28T09:00", [("2026-11-28T00:00:31Z", "seoseo-ai", "## result 12/12")]),
        # a fleet comment after the marker but before due, nothing since -> 결과 없음 (#3136)
        _dated(2, "2026-11-27T03:43:20Z", "2026-11-28T09:00", [("2026-11-27T05:00:00Z", "jinon86", "note")]),
        # only an outside comment after due -> not a result -> 결과 없음
        _dated(3, "2026-11-27T03:43:20Z", "2026-11-28T09:00", [("2026-11-28T01:00:00Z", "stranger", "me too")]),
        # due not reached yet at generation time (2026-11-28 20:30 UTC = 11-29 05:30 KST)
        _dated(4, "2026-11-27T03:43:20Z", "2026-11-30T11:30", [("2026-11-28T02:00:00Z", "jinon86", "x")]),
        # the result comment itself carries a fresh marker -> the new marker wins
        _dated(5, "2026-11-27T03:43:20Z", "2026-11-28T09:00", [("2026-11-28T00:01:00Z", "seoseo-ai",
               m(waiting="owner", next_text="close?") + "\n## result")]),
        # bare-date due counts from the start of that KST day; long past -> refresh beats overdue
        _dated(6, "2026-11-20T00:00:00Z", "2026-11-25", [("2026-11-25T01:00:00Z", "jinon86", "done")]),
        # bare-date due, comment the evening before (KST), nothing since -> 결과 없음 beats 기한 지남
        _dated(7, "2026-11-20T00:00:00Z", "2026-11-25", [("2026-11-24T12:00:00Z", "jinon86", "eve")]),
        # a due on a non-date wait is never 결과 없음; long past -> plain overdue
        issue(8, comments=[("2026-11-20T00:00:00Z", "jinon86", m(waiting="owner", due="2026-11-25", next_text="ask"))]),
    ]}
    from datetime import datetime, timezone
    snap = board.collect(ORG, str(fake_gh(tmp_path, issues, {})), now=datetime(2026, 11, 28, 20, 30, tzinfo=timezone.utc))
    items = {i["number"]: i for i in snap["items"]}
    gen = board._kst(snap["generated_at"])
    got = {n: board.classify(items[n], gen.date(), gen) for n in items}
    assert got == {1: "refresh", 2: "noresult", 3: "noresult", 4: "date", 5: "owner", 6: "refresh", 7: "noresult",
                   8: "overdue"}
    assert board.classify(items[1], gen.date()) == "date"  # no clock given -> old behaviour
    page = board.render(snap, "DOC-77")
    section = page.split("## 표식 갱신 필요 (2건)", 1)[1].split("\n## ", 1)[0]
    assert "예약된 확인의 결과" in section and "| scheduled check | — | 2026-11-28T09:00 | 11-28 |" in section
    assert "## result" not in page and "12/12" not in page
    legacy = {**snap, "items": [{k: v for k, v in i.items() if k != "last_fleet_comment_at"} for i in snap["items"]]}
    assert "## 표식 갱신 필요 (0건)" in board.render(legacy, "DOC-77")  # snapshots from before the field


def test_result_line_counts_like_the_page_summary(tmp_path):
    # #3025: the result line (result file, journal, notice) once classified without the
    # generation time, so refresh items were counted as 날짜 대기/기한 지남 and the line
    # disagreed with the page. Same fixture as above: 2 refresh, 3 결과 없음 (#3136), 1 date, 1 owner.
    issues = {"alpha-repo": [
        _dated(1, "2026-11-27T03:43:20Z", "2026-11-28T09:00", [("2026-11-28T00:00:31Z", "seoseo-ai", "## result 12/12")]),
        _dated(2, "2026-11-27T03:43:20Z", "2026-11-28T09:00", [("2026-11-27T05:00:00Z", "jinon86", "note")]),
        _dated(3, "2026-11-27T03:43:20Z", "2026-11-28T09:00", [("2026-11-28T01:00:00Z", "stranger", "me too")]),
        _dated(4, "2026-11-27T03:43:20Z", "2026-11-30T11:30", [("2026-11-28T02:00:00Z", "jinon86", "x")]),
        _dated(5, "2026-11-27T03:43:20Z", "2026-11-28T09:00", [("2026-11-28T00:01:00Z", "seoseo-ai",
               m(waiting="owner", next_text="close?") + "\n## result")]),
        _dated(6, "2026-11-20T00:00:00Z", "2026-11-25", [("2026-11-25T01:00:00Z", "jinon86", "done")]),
        _dated(7, "2026-11-20T00:00:00Z", "2026-11-25", [("2026-11-24T12:00:00Z", "jinon86", "eve")]),
    ]}
    from datetime import datetime, timezone
    snap = board.collect(ORG, str(fake_gh(tmp_path, issues, {})), now=datetime(2026, 11, 28, 20, 30, tzinfo=timezone.utc))
    page = board.render(snap, "DOC-77")

    def page_count(label):
        found = re.search(rf"^\| {re.escape(label)} \| (\d+) \|$", page, re.M)
        assert found, label
        return int(found[1])

    line = board._summary(snap, {"changed": True})
    assert line == (f"현황판 갱신: 열린 이슈 7 · 오너 차례 {page_count('오너 차례')} · 날짜 대기 {page_count('날짜 대기')} · "
                    f"표식 갱신 필요 {page_count('표식 갱신 필요')} · 결과 없음 {page_count('결과 없음')} · "
                    f"기한 지남 {page_count('기한 지남')} · 분류 안 됨 {page_count('분류 안 됨')}"), line
    assert (page_count("날짜 대기"), page_count("표식 갱신 필요"), page_count("결과 없음"),
            page_count("기한 지남")) == (1, 2, 3, 0)
    assert board._summary(snap, {"changed": False}).startswith("현황판 변경 없음: ")


def test_standing_label_and_outside_issues_leave_unclassified(tmp_path):
    issues = {"alpha-repo": [
        issue(1, labels=("board:standing",), comments=[("2026-11-27T23:10:00Z", "jinon86", "### daily report")]),
        issue(2, labels=("board:standing",), comments=[("2026-11-27T00:00:00Z", "jinon86", m(waiting="owner", next_text="act"))]),
        issue(3, title="Outside title", author="stranger"),
        issue(4, title="Outside title two", author="stranger",
              comments=[("2026-11-27T00:00:00Z", "jinon86", m(waiting="owner", next_text="owner reviews outside issue"))]),
        issue(5),
    ]}
    from datetime import datetime, timezone
    snap = board.collect(ORG, str(fake_gh(tmp_path, issues, {})), now=datetime(2026, 11, 28, 20, 30, tzinfo=timezone.utc))
    items = {i["number"]: i for i in snap["items"]}
    today = date(2026, 11, 29)
    assert [board.classify(items[n], today) for n in (1, 2, 3, 4, 5)] == [
        "standing", "owner", "outside", "owner", "unclassified"]
    page = board.render(snap, "DOC-77")
    assert "## 상시 추적 (1건)" in page and "## 외부 작성 (1건)" in page and "## 분류 안 됨 (1건)" in page
    assert "Outside title" not in page and page.count("(외부 작성)") == 2
    assert "| 상시 추적 | 1 |" in page and "| 외부 작성 | 1 |" in page
    assert "| alpha-repo | 5 | 0 | 2 | 0 |" in page  # 표식 있음 counts markers only


def test_render_refuses_bad_input(tmp_path):
    snap = fixture_snapshot(tmp_path)
    with pytest.raises(board.BoardError):
        board.render(snap, "TM-1")
    with pytest.raises(board.BoardError):
        board.render({**snap, "schema": "other"}, "DOC-1")


def test_source_carries_no_repository_names():
    for name in ("ccc-work-board.py", "ccc_issue_status.py", "install-work-board-timer.sh"):
        text = (HERE / name).read_text(encoding="utf-8")
        hits = [h for h in re.findall(r"jinwon-int/([A-Za-z0-9._-]+)", text) if h != "ccc-node"]
        assert hits == [], (name, hits)


# ---------------------------------------------------------------- publish

def fake_wiki(tmp: Path) -> tuple[Path, Path, Path]:
    wt = tmp / "wiki"
    (wt / "pages" / "nodes").mkdir(parents=True)
    (wt / "pages" / "nodes" / "a.md").write_text("# [DOC-41] A\n\n## [ND-120] fact\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    subprocess.run(["git", "-C", str(wt), "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(wt), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"],
                   check=True)
    calls = tmp / "pr-calls"
    agent = _exe(tmp / "wiki-agent", f"""#!/usr/bin/env bash
case "$1" in
  write-path) echo "log line" >&2; echo {str(wt)!r} ;;
  pr) echo "pr $(pwd)" >> {str(calls)!r}; git -c user.email=t@t -c user.name=t add -A && \
      git -c user.email=t@t -c user.name=t commit -qm board ;;
  *) exit 9 ;;
esac
""")
    return wt, agent, calls


def test_publish_allocates_id_then_skips_unchanged(tmp_path):
    snap = fixture_snapshot(tmp_path)
    wt, agent, calls = fake_wiki(tmp_path)
    res = board.publish(snap, wiki_agent_bin=str(agent))
    assert res["changed"] and res["submitted"] and res["doc_id"] == "DOC-121"
    page = (wt / board.DEFAULT_PAGE).read_text(encoding="utf-8")
    assert page.startswith("# [DOC-121]") and oct((wt / board.DEFAULT_PAGE).stat().st_mode & 0o777) == "0o644"
    assert calls.read_text().count("pr ") == 1
    later = {**snap, "generated_at": "2026-11-27T20:30:00+00:00"}
    res2 = board.publish(later, wiki_agent_bin=str(agent))
    assert res2 == {"ok": True, "changed": False, "page": board.DEFAULT_PAGE, "doc_id": "DOC-121"}
    assert calls.read_text().count("pr ") == 1
    snap3 = json.loads(json.dumps(later))
    snap3["items"] = [i for i in snap3["items"] if i["number"] != 4]
    res3 = board.publish(snap3, wiki_agent_bin=str(agent))
    assert res3["changed"] and res3["doc_id"] == "DOC-121" and calls.read_text().count("pr ") == 2


def test_publish_refuses_dirty_worktree_and_bad_page(tmp_path):
    snap = fixture_snapshot(tmp_path)
    wt, agent, calls = fake_wiki(tmp_path)
    (wt / "pages" / "stray.md").write_text("x", encoding="utf-8")
    with pytest.raises(board.BoardError, match="not clean"):
        board.publish(snap, wiki_agent_bin=str(agent))
    with pytest.raises(board.BoardError, match="plain path"):
        board.publish(snap, page="../etc/x.md", wiki_agent_bin=str(agent))
    assert not calls.exists()


def test_publish_dry_run_writes_nothing(tmp_path):
    snap = fixture_snapshot(tmp_path)
    wt, agent, calls = fake_wiki(tmp_path)
    res = board.publish(snap, wiki_agent_bin=str(agent), dry_run=True)
    assert res["dry_run"] and not (wt / board.DEFAULT_PAGE).exists() and not calls.exists()


def test_run_cli_writes_result_line_and_holds_lock(tmp_path):
    fixture_snapshot(tmp_path)  # writes the gh stub
    wt, agent, calls = fake_wiki(tmp_path)
    result = tmp_path / "result.txt"
    cmd = [sys.executable, str(HERE / "ccc-work-board.py"), "run", "--org", ORG, "--gh-bin", str(tmp_path / "gh"),
           "--wiki-agent-bin", str(agent), "--state-dir", str(tmp_path / "state"), "--result-file", str(result)]
    out = subprocess.run(cmd, capture_output=True, text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert out.returncode == 0, out.stdout + out.stderr
    line = result.read_text(encoding="utf-8")
    # `run` reads the real clock, so issue 2 (due 2026-11-29T20:00) moves from 날짜 대기
    # to 결과 없음 (or 표식 갱신 필요 / 기한 지남) as days pass; their sum and the other counts do not.
    m = re.match(r"현황판 갱신: 열린 이슈 8 · 오너 차례 1 · 날짜 대기 (\d+) · 표식 갱신 필요 (\d+) · "
                 r"결과 없음 (\d+) · 기한 지남 (\d+) · 분류 안 됨 2\n", line)
    assert m and sum(int(m[k]) for k in (1, 2, 3, 4)) == 2 and sum(int(m[k]) for k in (2, 3, 4)) >= 1, line
    assert BODY not in out.stdout + line
    import fcntl
    with open(tmp_path / "state" / "work-board.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        busy = subprocess.run(cmd, capture_output=True, text=True)
    assert busy.returncode == 1 and "holds the lock" in busy.stdout
    assert "실패" in result.read_text(encoding="utf-8")


# ---------------------------------------------------------------- node schedules (stage 3)

def _fake_runner(tmp: Path, name: str) -> Path:
    """Stands in for ssh (and for the hub's own python): answers by node name and
    records the sha256 of what it was fed on stdin."""
    return _exe(tmp / name, r"""#!/usr/bin/env python3
import hashlib, json, sys
src = sys.stdin.read()
open(sys.argv[0] + ".fed", "a").write(hashlib.sha256(src.encode()).hexdigest() + "\n")
node = sys.argv[-1].split()[-1]
if node == "down":
    sys.exit(255)
if node == "junk":
    print("not json"); sys.exit(0)
items = {
  "alpha": [
    {"source": "detached-job", "name": "check-1", "next_at": "2026-11-26 09:00:00 Asia/Seoul", "schedule": "",
     "summary": "alpha-repo#2 결과 확인", "persistent": False, "enabled": True, "result": "",
     "issues": [{"repo": "alpha-repo", "number": 2}]},
    {"source": "detached-job", "name": "check-done", "next_at": "2026-11-25 09:00:00 Asia/Seoul", "schedule": "",
     "summary": "finished fine", "persistent": False, "enabled": True, "result": "0", "issues": []},
    {"source": "detached-job", "name": "check-fail", "next_at": "2026-11-25 10:00:00 Asia/Seoul", "schedule": "",
     "summary": "broke", "persistent": True, "enabled": True, "result": "3", "issues": []},
    {"source": "detached-job", "name": "check-old", "next_at": "2026-11-25 11:00:00 Asia/Seoul", "schedule": "",
     "summary": "from an older collector", "persistent": False, "enabled": True, "issues": []},
    {"source": "systemd", "name": "old-shot.timer", "next_at": "", "schedule": "", "summary": "beta-repo#21 done",
     "persistent": True, "enabled": True, "issues": [{"repo": "beta-repo", "number": 21}]},
    {"source": "systemd", "name": "tmp.timer", "next_at": "2026-11-30T02:40:00+00:00", "schedule": "", "summary": "x",
     "persistent": False, "enabled": True, "issues": []},
    {"source": "cron", "name": "nightly.sh", "next_at": "", "schedule": "3 6 * * 1", "summary": "unknown-repo#5",
     "persistent": True, "enabled": True, "issues": [{"repo": "unknown-repo", "number": 5}, {"repo": "", "number": 1}]}],
  "self-hub": [{"source": "agent-cron", "name": "weekly", "next_at": "", "schedule": "0 9 * * 1", "summary": "",
                "persistent": True, "enabled": True, "issues": []}],
}[node]
print(json.dumps({"schema": "ccc.node-schedules.v1", "node": "whatever", "generated_at": "2026-11-28T00:00:00+00:00",
                  "items": items, "errors": []}))
""")


def test_collect_schedules_pipes_the_collector_and_marks_failures(tmp_path):
    ssh = _fake_runner(tmp_path, "ssh")
    py = _fake_runner(tmp_path, "py")
    doc = board.collect_schedules(["alpha", "down", "junk", "self-hub"], self_node="self-hub",
                                  ssh_bin=str(ssh), python_bin=str(py))
    assert doc["schema"] == board.SCHEDULES_SCHEMA
    by = {d["node"]: d for d in doc["nodes"]}
    assert [d["node"] for d in doc["nodes"]] == ["alpha", "down", "junk", "self-hub"]  # hub's names win
    assert by["down"]["error"] and by["junk"]["error"] and not by["alpha"].get("error")
    import hashlib
    want = hashlib.sha256(board.COLLECTOR.read_text(encoding="utf-8").encode()).hexdigest()
    assert set(Path(str(ssh) + ".fed").read_text().split()) == {want}
    assert Path(str(py) + ".fed").read_text().split() == [want]  # self node: no ssh
    with pytest.raises(board.BoardError):
        board._node_list("alpha; rm -rf /")


def test_render_schedule_sections(tmp_path):
    snap = fixture_snapshot(tmp_path)
    ssh = _fake_runner(tmp_path, "ssh2")
    snap["schedules"] = board.collect_schedules(["alpha", "down"], ssh_bin=str(ssh))
    page = board.render(snap, "DOC-77")
    sec = page.split("## 예약 점검", 1)[1].split("\n## ", 1)[0]
    assert "| alpha | 2 | 1 | 1 | 4 | 1 | 3 | 0 | ok |" in sec and "| down | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 수집 실패 |" in sec
    linked = sec.split("### 이슈에 걸린 예약 (2건)", 1)[1].split("###", 1)[0]
    assert "check-1" in linked and "날짜 대기" in linked and "old-shot.timer" in linked and "다시 안 돎" in linked
    assert "unknown-repo" not in sec  # a reference to nothing open or recently closed is not listed
    assert "### 닫힌 이슈에 걸린 예약 (1건)" in sec and "| alpha | old-shot.timer | 타이머 | beta-repo #21 |" in sec
    assert "### 노드 예약이 안 보이는 날짜 대기 (0건)" in sec  # alpha-repo#2 (date) is referenced
    jobs = sec.split("### 지난 예약 작업 — 실패했거나 실행 흔적 없음 (3건)", 1)[1]
    assert "| alpha | check-1 | 11-26 09:00 | 실행 흔적 없음 |" in jobs
    assert "| alpha | check-fail | 11-25 10:00 | 실패(종료 3) |" in jobs
    assert "| alpha | check-old | 11-25 11:00 | 구분 불가 |" in jobs and "check-done" not in jobs
    assert page.index("## 예약 점검") < page.index("## 최근 7일 닫힌 이슈")
    assert "## 예약 점검" not in board.render({k: v for k, v in snap.items() if k != "schedules"}, "DOC-77")


# ---------------------------------------------------------------- briefs (#2955)

def test_briefs_match_the_board_and_carry_no_bodies(tmp_path):
    snap = fixture_snapshot(tmp_path)
    snap["schedules"] = board.collect_schedules(["alpha"], ssh_bin=str(_fake_runner(tmp_path, "ssh3")))
    gen = board._kst(snap["generated_at"])
    briefs = board.build_briefs(snap)
    # the same per-node counts the board's node table shows, for the buckets a brief lists
    want: dict = {}
    for item in board._classified_issues(snap, gen.date(), gen):
        if item["_bucket"] in ("node", "refresh", "noresult", "overdue", "owner"):
            want.setdefault(board.owner_node(item), {}).setdefault(item["_bucket"], 0)
            want[board.owner_node(item)][item["_bucket"]] += 1
    got = {n: {k: len(v) for k, v in s.items() if k in ("node", "refresh", "noresult", "overdue", "owner")}
           for n, s in briefs.items()}
    assert {n: c for n, c in got.items() if c} == want
    assert briefs["alpha"]["owner"][0]["number"] == 1
    assert "due" not in briefs.get("beta", {})  # #2 is due 11-29; the snapshot is 11-27
    assert len(briefs[""]["noresult"]) == 1  # #3 has no node: in no brief, reported as unassigned
    assert [i["name"] for i in briefs["alpha"]["schedule_trouble"]] == ["check-1", "check-fail", "check-old"]
    assert [(i["name"], k) for i, k in briefs["alpha"]["schedule_closed"]] == [("old-shot.timer", ("beta-repo", 21))]
    page = board.render_brief("alpha", briefs["alpha"], gen)
    assert page.startswith("# 배차 — alpha (2026-11-27)") and "merge ok?" in page
    assert BODY not in page and "Outside report title" not in page and "forged" not in page
    assert "## 오너 차례로 남긴 것 (1건)" in page and "## 닫힌 이슈에 남은 예약 (1건)" in page
    assert "| check-fail | 11-25 10:00 | 실패(종료 3) |" in page and "check-done" not in page
    assert "이 지시문은 승인이 아니다" in page and page.count("\n- ") == len(board.BRIEF_RULES)
    later = board.build_briefs(snap, today=date(2026, 11, 29))
    assert [i["number"] for i in later["beta"]["due"]] == [2]


def test_briefs_cli_writes_one_file_per_named_node(tmp_path, capsys):
    snap = fixture_snapshot(tmp_path)
    snap["items"].append({**next(i for i in snap["items"] if i.get("number") == 1), "number": 31,
                          "status": {"waiting": "node", "node": "Bad Name", "due": "", "next": "x"}})
    path = tmp_path / "snap.json"
    path.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "briefs"
    assert board.main(["briefs", "--snapshot", str(path), "--out-dir", str(out)]) == 0
    res = json.loads(capsys.readouterr().out)
    assert sorted(res["briefs"]) == ["alpha"] and res["briefs"]["alpha"] == {"owner": 1} and res["unassigned"] == 1
    assert sorted(p.name for p in out.iterdir()) == ["alpha.md"]  # no file for the unsafe name or for ""
    out2 = tmp_path / "briefs2"
    assert board.main(["briefs", "--snapshot", str(path), "--out-dir", str(out2), "--nodes", "beta"]) == 0
    assert list(out2.iterdir()) == [] and json.loads(capsys.readouterr().out)["briefs"] == {}


def test_publish_briefs_page_shares_one_pr_and_only_writes_what_changed(tmp_path):
    snap = fixture_snapshot(tmp_path)
    wt, agent, calls = fake_wiki(tmp_path)
    bp = board.DEFAULT_BRIEFS_PAGE
    res = board.publish(snap, wiki_agent_bin=str(agent), briefs_page=bp)
    assert res["submitted"] and res["doc_id"] == "DOC-121"
    assert res["briefs"] == {"page": bp, "doc_id": "DOC-122", "changed": True}  # two new pages, two ids
    assert calls.read_text().count("pr ") == 1  # one Wiki PR for both
    page = (wt / bp).read_text(encoding="utf-8")
    assert page.startswith("# [DOC-122] 플릿 노드별 지시문") and "\n## alpha\n" in page and "### 오너 차례로 남긴 것 (1건)" in page
    assert BODY not in page and "Outside report title" not in page and "이 지시문은 승인이 아니다" in page
    assert page.count(board.BRIEFS_RULES_TITLE) == 1 and "## beta" not in page  # beta has nothing due yet
    # a later run with the same work: only the generation time differs -> no PR
    later = {**snap, "generated_at": "2026-11-26T22:30:00+00:00"}
    res2 = board.publish(later, wiki_agent_bin=str(agent), briefs_page=bp)
    assert res2["changed"] is False and res2["briefs"]["changed"] is False and calls.read_text().count("pr ") == 1
    # two days on, beta's dated wait is due: only the briefs page is rewritten... and the board, whose date moved too
    due = {**snap, "generated_at": "2026-11-28T20:30:00+00:00"}
    res3 = board.publish(due, wiki_agent_bin=str(agent), briefs_page=bp)
    assert res3["briefs"]["changed"] and res3["briefs"]["doc_id"] == "DOC-122" and "\n## beta\n" in (wt / bp).read_text()
    with pytest.raises(board.BoardError, match="differ"):
        board.publish(snap, wiki_agent_bin=str(agent), briefs_page=board.DEFAULT_PAGE)
    with pytest.raises(board.BoardError, match="plain path"):
        board.publish(snap, wiki_agent_bin=str(agent), briefs_page="../x.md")
    # without the option nothing about briefs happens (the default)
    assert "briefs" not in board.publish(due, wiki_agent_bin=str(agent))


def test_my_brief_prints_only_the_nodes_section_and_the_rules(tmp_path, capsys):
    snap = fixture_snapshot(tmp_path)
    snap["schedules"] = board.collect_schedules(["alpha"], ssh_bin=str(_fake_runner(tmp_path, "ssh4")))
    page = board.render_briefs_page(snap, "DOC-9", today=date(2026, 11, 29))  # beta's wait is due by then
    assert "\n## alpha\n" in page and "\n## beta\n" in page
    mine = board.extract_brief(page, "beta")
    assert mine.startswith("## beta\n") and "### 기한이 온 날짜 대기 (1건)" in mine and board.BRIEFS_RULES_TITLE in mine
    assert "## alpha" not in mine and "merge ok?" not in mine and "check-1" not in mine  # nothing of another node
    assert board.extract_brief(page, "gamma") == ""
    with pytest.raises(board.BoardError):
        board.extract_brief(page, "공통 규칙")
    f = tmp_path / "page.md"
    f.write_text(page, encoding="utf-8")
    assert board.main(["my-brief", "--node", "alpha", "--file", str(f)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("## alpha\n") and "check-fail" in out and "## beta" not in out
    assert board.main(["my-brief", "--node", "gamma", "--file", str(f)]) == 0
    assert capsys.readouterr().out.startswith("할 일 없음")
    # through wiki-agent load: the loader prints a header line before the page
    agent = _exe(tmp_path / "wa", f"#!/usr/bin/env bash\n[ \"$1\" = load ] || exit 9\necho '===== '\"$2\"' ====='\ncat {str(f)!r}\n")
    assert board.main(["my-brief", "--node", "beta", "--wiki-agent-bin", str(agent)]) == 0
    assert capsys.readouterr().out.startswith("## beta\n")


# ---------------------------------------------------------------- 결과 없음 (#3136)

def _kst_at(text):
    from datetime import datetime
    return datetime.strptime(text, "%Y-%m-%dT%H:%M").replace(tzinfo=board.KST)


def _noresult_items(tmp_path, numbers_and_comments):
    from datetime import datetime, timezone
    issues = {"alpha-repo": [issue(n, title="Private title", comments=c) for n, c in numbers_and_comments]}
    snap = board.collect(ORG, str(fake_gh(tmp_path, issues, {})), now=datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc))
    return {i["number"]: i for i in snap["items"] if i["kind"] == "issue"}


def test_no_result_needs_three_hours_and_no_fleet_comment_since_due(tmp_path):
    marker = ("2026-12-14T00:00:00Z", "seoseo-ai", m(waiting="date", node="beta", due="2026-12-15T09:00",
                                                     next_text="post the 09:00 check"))
    items = _noresult_items(tmp_path, [
        (1, [marker]),                                                            # nothing after due
        (2, [marker, ("2026-12-15T00:30:00Z", "stranger", "any news?")]),         # outside comment only
        (3, [marker, ("2026-12-15T00:00:00Z", "jinon86", "## result")]),          # fleet result exactly at due
        (4, [("2026-12-14T00:00:00Z", "jinon86",
              m(waiting="node", node="beta", due="2026-12-15T09:00", next_text="work"))]),  # not a dated wait
    ])
    due = _kst_at("2026-12-15T09:00")
    from datetime import timedelta
    at_grace, past_grace = due + timedelta(hours=3), due + timedelta(hours=3, minutes=1)
    assert [board.no_result_after_due(items[n], at_grace) for n in (1, 2, 3, 4)] == [False] * 4
    assert [board.no_result_after_due(items[n], past_grace) for n in (1, 2, 3, 4)] == [True, True, False, False]
    assert [board.classify(items[n], past_grace.date(), past_grace) for n in (1, 2, 3, 4)] == [
        "noresult", "noresult", "refresh", "node"]
    assert board.classify(items[1], past_grace.date()) == "date"  # no clock given -> old behaviour
    legacy = {k: v for k, v in items[1].items() if k != "last_fleet_comment_at"}
    assert board.classify(legacy, past_grace.date(), past_grace) == "date"  # snapshot from before the field


def test_early_result_just_before_a_timed_due_is_refresh_not_noresult(tmp_path):
    # A scheduled job at 09:10 posts its result at 09:14 for a 10:00 due: that is the
    # result, so the item needs its marker moved (표식 갱신 필요), not 「결과 없음」.
    timed = ("2026-12-14T00:00:00Z", "seoseo-ai", m(waiting="date", node="beta", due="2026-12-15T10:00",
                                                    next_text="read the 09:10 summary"))
    bare = ("2026-12-14T00:00:00Z", "seoseo-ai", m(waiting="date", node="beta", due="2026-12-16",
                                                   next_text="morning check"))
    items = _noresult_items(tmp_path, [
        (1, [timed, ("2026-12-15T00:14:00Z", "jinon86", "## result (scheduled)")]),   # 09:14 KST, 46 min early
        (2, [timed, ("2026-12-14T23:00:00Z", "jinon86", "## result")]),                # 08:00 KST, window edge
        (3, [timed, ("2026-12-14T22:59:00Z", "jinon86", "note")]),                     # 07:59 KST, too early
        (4, [timed, ("2026-12-15T00:14:00Z", "stranger", "any news?")]),               # outside comment
        (5, [bare, ("2026-12-15T14:00:00Z", "jinon86", "eve")]),                       # 23:00 KST eve, bare date
    ])
    from datetime import timedelta
    timed_past = _kst_at("2026-12-15T10:00") + timedelta(hours=3, minutes=1)
    bare_past = _kst_at("2026-12-16T00:00") + timedelta(hours=3, minutes=1)
    got = {n: board.classify(items[n], timed_past.date(), timed_past) for n in (1, 2, 3, 4)}
    got[5] = board.classify(items[5], bare_past.date(), bare_past)
    assert got == {1: "refresh", 2: "refresh", 3: "noresult", 4: "noresult", 5: "noresult"}
    assert [board.no_result_after_due(items[n], timed_past) for n in (1, 2, 3, 4)] == [False, False, True, True]
    # before the due itself nothing changes: still a plain dated wait
    before = _kst_at("2026-12-15T09:30")
    assert board.classify(items[1], before.date(), before) == "date"


def test_watch_noresult_alerts_once_per_due_and_retries(tmp_path):
    from datetime import timedelta

    def marker(due):
        return ("2026-12-14T00:00:00Z", "seoseo-ai", m(waiting="date", node="beta", due=due, next_text="post | the <check>"))
    items = _noresult_items(tmp_path, [(1, [marker("2026-12-15T09:00")]), (2, [marker("2026-12-15T10:00")]),
                                       (3, [marker("2026-12-16T09:00")])])
    state, spool = tmp_path / "state.json", tmp_path / "spool"
    now = _kst_at("2026-12-15T13:30")  # #1 is 4.5 h past due, #2 3.5 h, #3 not yet due
    r = board.watch_noresult(list(items.values()), now, state, spool, "hub")
    assert (r["ok"], r["noresult"], r["new"], r["notified"]) == (True, 2, 2, True)
    files = sorted(spool.glob("*.json"))
    assert len(files) == 1 and oct(files[0].stat().st_mode & 0o777) == "0o600"
    rec = json.loads(files[0].read_text(encoding="utf-8"))
    assert rec["event"] == "WorkBoardNoResult" and rec["tier"] == "notice" and rec["node"] == "hub"
    assert rec["dedup"].startswith("WorkBoardNoResult:")
    assert "alpha-repo#1 · 담당 beta · 기한 2026-12-15T09:00" in rec["text"] and "alpha-repo#2" in rec["text"]
    assert "alpha-repo#3" not in rec["text"] and "Private title" not in rec["text"] and BODY not in rec["text"]
    assert "다음: post | the <check>" in rec["text"]  # chat text, not a table cell: no escaping
    assert json.loads(state.read_text(encoding="utf-8")) == {
        "alerted": {"alpha-repo#1": "2026-12-15T09:00", "alpha-repo#2": "2026-12-15T10:00"}}

    again = board.watch_noresult(list(items.values()), now + timedelta(minutes=30), state, spool, "hub")
    assert (again["new"], again["notified"]) == (0, False) and len(list(spool.glob("*.json"))) == 1

    # #1 gets a new marker with a later due (moves out), #3 passes its due: only #3 is new
    items2 = _noresult_items(tmp_path, [(1, [marker("2026-12-17T09:00")]), (2, [marker("2026-12-15T10:00")]),
                                        (3, [marker("2026-12-16T09:00")])])
    later = _kst_at("2026-12-16T12:30")
    blocked = tmp_path / "not-a-dir"
    blocked.write_text("x", encoding="utf-8")
    failed = board.watch_noresult(list(items2.values()), later, state, blocked, "hub")
    assert failed["ok"] is False and failed["new_items"] == ["alpha-repo#3"]
    assert "alpha-repo#3" not in json.loads(state.read_text(encoding="utf-8"))["alerted"]  # not advanced
    retry = board.watch_noresult(list(items2.values()), later, state, spool, "hub")
    assert (retry["ok"], retry["new"], retry["notified"]) == (True, 1, True)
    assert json.loads(state.read_text(encoding="utf-8")) == {
        "alerted": {"alpha-repo#2": "2026-12-15T10:00", "alpha-repo#3": "2026-12-16T09:00"}}  # #1 forgotten

    state.write_text("not json", encoding="utf-8")  # a damaged state file alerts again rather than crash
    assert board.watch_noresult(list(items2.values()), later, state, spool, "hub")["new"] == 2


def test_watch_noresult_lists_at_most_ten(tmp_path):
    marker = ("2026-12-14T00:00:00Z", "seoseo-ai", m(waiting="date", node="beta", due="2026-12-15T09:00"))
    items = _noresult_items(tmp_path, [(n, [marker]) for n in range(1, 14)])
    board.watch_noresult(list(items.values()), _kst_at("2026-12-15T13:00"), tmp_path / "s.json", tmp_path / "sp", "hub")
    text = json.loads(next((tmp_path / "sp").glob("*.json")).read_text(encoding="utf-8"))["text"]
    assert text.startswith("⏰ 예약 결과 없음 13건") and text.count("\n- alpha-repo#") == 10 and "- 외 3건" in text


def test_watch_noresult_cli_dry_run_queues_nothing(tmp_path):
    marker = ("2026-11-01T00:00:00Z", "jinon86", m(waiting="date", node="beta", due="2026-11-02T09:00"))
    gh = fake_gh(tmp_path, {"alpha-repo": [issue(1, comments=[marker])], "beta-repo": [issue(2)]}, {})
    state = tmp_path / "state"
    cmd = [sys.executable, str(HERE / "ccc-work-board.py"), "watch-noresult", "--org", ORG, "--gh-bin", str(gh),
           "--state-dir", str(state), "--dry-run"]
    out = subprocess.run(cmd, capture_output=True, text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert out.returncode == 0, out.stdout + out.stderr
    got = json.loads(out.stdout)
    assert (got["noresult"], got["new"], got["notified"], got["new_items"]) == (1, 1, False, ["alpha-repo#1"])
    assert not (state / board.NORESULT_STATE).exists() and not (state / "telegram-spool").exists()
    cmd[-1] = "--spool"
    out = subprocess.run(cmd + [str(tmp_path / "spool")], capture_output=True, text=True,
                         env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "CCC_NODE": "hub"})
    assert out.returncode == 0 and json.loads(out.stdout)["notified"] is True
    assert json.loads(next((tmp_path / "spool").glob("*.json")).read_text(encoding="utf-8"))["node"] == "hub"


def test_brief_and_page_explain_no_result(tmp_path):
    from datetime import datetime, timezone
    marker = ("2026-11-20T00:00:00Z", "jinon86", m(waiting="date", node="beta", due="2026-11-25T09:00"))
    snap = board.collect(ORG, str(fake_gh(tmp_path, {"alpha-repo": [issue(1, comments=[marker])]}, {})),
                         now=datetime(2026, 11, 28, 20, 30, tzinfo=timezone.utc))
    briefs = board.build_briefs(snap)
    assert [i["number"] for i in briefs["beta"]["noresult"]] == [1] and "due" not in briefs["beta"]
    page = board.render_brief("beta", briefs["beta"], board._kst(snap["generated_at"]))
    assert "결과 없음 (1건)" in page and "예약이 돌았는지" in page
    board_page = board.render(snap, "DOC-77")
    assert "## 결과 없음 (1건)" in board_page and "| 결과 없음 | 1 |" in board_page and "30분 감시" in board_page


# ---------------------------------------------------------------- effort share (#3242)

EFFORT_NOW = None  # set lazily (datetime import kept local like the other tests)


def _effort_snapshot(tmp: Path, effort, fail_repo="", sleeps=None):
    from datetime import datetime, timezone
    merged = {"alpha-repo": ["2026-11-01", "2026-11-10", "2026-11-25"],   # 3 in 30 d, 1 in 7 d
              "beta-repo": ["2026-11-20"],                                 # 1, 1
              "delta-repo": ["2026-11-05", "2026-11-06"],                  # 2, 0 — not in any group
              "wiki-repo": ["2026-11-24"] * 5,                             # excluded from the share
              "gamma-repo": ["2026-11-25"]}                                # stale push: never queried
    pushed = {"gamma-repo": "2026-09-01T00:00:00Z", "alpha-repo": "2026-11-25T00:00:00Z"}
    gh = fake_gh(tmp, {}, {}, repos=("alpha-repo", "beta-repo", "delta-repo", "gamma-repo", "wiki-repo"),
                 merged=merged, pushed=pushed, fail_repo=fail_repo)
    calls = sleeps if sleeps is not None else []
    return board.collect(ORG, str(gh), now=datetime(2026, 11, 26, 20, 30, tzinfo=timezone.utc),
                         effort=effort, sleep=calls.append)


def _groups(tmp: Path, doc) -> dict:
    path = tmp / board.EFFORT_FILE
    path.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
    return board.load_effort_groups(path)


GROUPS = {"groups": [{"label": "제품", "repos": ["alpha-repo"]}, {"label": "인프라", "repos": ["beta-repo", "gamma-repo"]}],
          "exclude": ["wiki-repo"]}


def test_effort_is_off_without_a_group_file(tmp_path):
    assert board.load_effort_groups(tmp_path / "absent.json") is None
    snap = _effort_snapshot(tmp_path, None)
    assert "effort" not in snap
    page = board.render(snap, "DOC-77")
    assert "플릿 힘의 쓰임" not in page and "머지 PR 비중" not in page
    assert not (tmp_path / "merged-queries.log").exists()


def test_effort_counts_groups_shares_and_exclusions(tmp_path):
    sleeps: list = []
    snap = _effort_snapshot(tmp_path, _groups(tmp_path, GROUPS), sleeps=sleeps)
    eff = snap["effort"]
    assert eff["since"] == {"7": "2026-11-19", "30": "2026-10-27"}
    assert eff["repos"]["alpha-repo"] == {"30": 3, "7": 1}
    assert eff["repos"]["delta-repo"] == {"30": 2, "7": 0}
    assert eff["repos"]["gamma-repo"] == {"7": 0, "30": 0}          # stale push: zero, not searched
    queries = (tmp_path / "merged-queries.log").read_text().splitlines()
    assert not any("gamma-repo" in q for q in queries)
    assert len(sleeps) == len(queries) - 1 and set(sleeps) == {board.EFFORT_SEARCH_GAP}
    # 30 d total without the excluded repo: 3 + 1 + 2 = 6.
    assert board.effort_share_line(eff) == "제품 50% · 인프라 17% · 분류 안 됨 33%"
    page = board.render(snap, "DOC-77")
    assert "| 최근 30일 머지 PR 비중 | 제품 50% · 인프라 17% · 분류 안 됨 33% |" in page
    assert "## 플릿 힘의 쓰임 — 머지된 PR" in page
    assert "| 제품 | 1 | 3 | 50% | alpha-repo 3 |" in page
    assert "| 인프라 | 1 | 1 | 17% | beta-repo 1 |" in page
    assert "| 분류 안 됨 | 0 | 2 | 33% | delta-repo 2 |" in page
    assert "| (비중 제외) wiki-repo | 5 | 5 | — | — |" in page


def test_effort_seven_day_search_is_skipped_when_thirty_days_are_empty(tmp_path):
    groups = _groups(tmp_path, {"groups": [{"label": "제품", "repos": ["alpha-repo"]}]})
    from datetime import datetime, timezone
    gh = fake_gh(tmp_path, {}, {}, repos=("alpha-repo", "quiet-repo"), merged={"alpha-repo": ["2026-11-25"]})
    snap = board.collect(ORG, str(gh), now=datetime(2026, 11, 26, 20, 30, tzinfo=timezone.utc),
                         effort=groups, sleep=lambda s: None)
    queries = (tmp_path / "merged-queries.log").read_text().splitlines()
    assert [q for q in queries if "quiet-repo" in q] == [f"repo:{ORG}/quiet-repo is:pr is:merged merged:>=2026-10-27"]
    assert snap["effort"]["repos"]["quiet-repo"] == {"30": 0, "7": 0}


@pytest.mark.parametrize("doc", [
    "not json",
    {"groups": []},
    {"groups": [{"label": "", "repos": ["a"]}]},
    {"groups": [{"label": "x" * 21, "repos": ["a"]}]},
    {"groups": [{"label": "분류 안 됨", "repos": ["a"]}]},
    {"groups": [{"label": "a", "repos": ["x"]}, {"label": "b", "repos": ["x"]}]},
    {"groups": [{"label": "a", "repos": ["bad name"]}]},
    {"groups": [{"label": "a", "repos": ["x"]}], "exclude": ["../y"]},
])
def test_effort_bad_group_file_is_reported_on_the_page(tmp_path, doc):
    groups = _groups(tmp_path, doc)
    assert groups == {"error": "설정 파일 형식 오류"}
    snap = _effort_snapshot(tmp_path, groups)
    page = board.render(snap, "DOC-77")
    assert "| 최근 30일 머지 PR 비중 | 설정 파일 형식 오류 |" in page
    assert "_설정 파일 형식 오류 — 허브의" in page
    assert not (tmp_path / "merged-queries.log").exists()


def test_effort_search_failure_keeps_the_board(tmp_path):
    snap = _effort_snapshot(tmp_path, _groups(tmp_path, GROUPS), fail_repo="beta-repo")
    assert snap["effort"] == {"error": "수집 실패"}
    page = board.render(snap, "DOC-77")
    assert "| 최근 30일 머지 PR 비중 | 수집 실패 |" in page and "## 요약" in page
