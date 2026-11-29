"""Hermetic tests for scripts/ccc-merge-tier.py (#2974).

The classifier is the judge of a PR's merge tier, so the tests pin the
properties that make it safe to rely on: same input → same output, categories
can only raise a tier, and every doubt (unlisted path, outside author,
incomplete file list, unreadable PR, unreadable rules) ends at L3.
"""

from __future__ import annotations

import importlib.util
import json
import stat
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("ccc_merge_tier", HERE / "ccc-merge-tier.py")
assert _spec is not None and _spec.loader is not None
mt = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mt
_spec.loader.exec_module(mt)

REPO = "example-org/example-repo"
RULES = {
    "schema": mt.RULES_SCHEMA, "version": 7, "applies_to": [REPO], "fleet_authors": ["alice", "bob"],
    "tiers": ["L1", "L2", "L3"],
    "categories": [
        {"name": "docs", "tier": "L1", "patterns": ["docs/**", "README.md"]},
        {"name": "tests", "tier": "L1", "patterns": ["**/*_test.py", "tests/**"]},
        {"name": "tooling", "tier": "L2", "patterns": ["scripts/**"], "except": ["**/*_test.py"]},
        {"name": "runtime", "tier": "L3", "patterns": ["bridge/**", "scripts/install-*"]},
        {"name": "ci", "tier": "L3", "patterns": [".github/**"]},
    ],
    "limits": {"L1": {"max_changed_lines": 100, "max_files": 3}, "L2": {"max_changed_lines": 500}},
}


@pytest.fixture()
def rules(tmp_path):
    path = tmp_path / "rules.json"
    path.write_text(json.dumps(RULES), encoding="utf-8")
    return mt.load_rules(path)


def rows(*paths, lines=1):
    return [{"path": p, "additions": lines, "deletions": 0} for p in paths]


def tier(rules, files, **kw):
    kw.setdefault("author", "alice")
    return mt.classify(rules, REPO, files, **kw)


def test_glob_double_star_spans_folders_and_single_star_does_not():
    assert mt.glob_to_regex("docs/**").match("docs/a/b.md") and not mt.glob_to_regex("docs/**").match("xdocs/a.md")
    assert mt.glob_to_regex("**/*_test.py").match("x_test.py") and mt.glob_to_regex("**/*_test.py").match("a/b/x_test.py")
    assert mt.glob_to_regex("changelog.d/*.md").match("changelog.d/1.md")
    assert not mt.glob_to_regex("changelog.d/*.md").match("changelog.d/sub/1.md")
    assert not mt.glob_to_regex("README.md").match("docs/README.md") and not mt.glob_to_regex("a.b").match("aXb")


def test_lowest_tier_needs_every_file_in_it(rules):
    assert tier(rules, rows("docs/a.md", "tests/x.py", "pkg/y_test.py"))["tier"] == "L1"
    got = tier(rules, rows("docs/a.md", "scripts/tool.py"))
    assert got["tier"] == "L2" and got["reasons"] == ["1 file(s) in L2 categories: tooling"]
    assert tier(rules, rows("docs/a.md", "scripts/tool.py", "bridge/core.py"))["tier"] == "L3"
    assert tier(rules, rows("docs/a.md"))["reasons"] == ["every file is in L1 categories"]


def test_a_category_can_only_raise(rules):
    # scripts/** is L2 and scripts/install-* is L3: the higher one wins
    assert mt.path_tier(rules, "scripts/install-timer.sh") == ("L3", ["runtime"])
    # a test file under a guarded folder is not lowered by the tests category
    assert mt.path_tier(rules, "bridge/x_test.py") == ("L3", ["runtime"])
    # ...but a category may leave some of its files to another one (`except`)
    assert mt.path_tier(rules, "scripts/x_test.py") == ("L1", ["tests"])
    assert mt.path_tier(rules, "scripts/x.py") == ("L2", ["tooling"])


def test_unlisted_paths_are_l3(rules):
    got = tier(rules, rows("docs/a.md", "weird/new-thing.bin"))
    assert got["tier"] == "L3" and got["categories"] == {"docs": 1, "unlisted": 1}
    assert tier(rules, [{"additions": 1}])["tier"] == "L3"  # a row with no path at all


def test_rename_keeps_the_higher_of_old_and_new_path(rules):
    moved = [{"path": "docs/core.py.md", "previous_path": "bridge/core.py", "additions": 0, "deletions": 0}]
    assert tier(rules, moved)["tier"] == "L3"
    assert tier(rules, [{"path": "docs/b.md", "previous_path": "docs/a.md"}])["tier"] == "L1"


def test_gates_force_l3(rules):
    docs = rows("docs/a.md")
    assert tier(rules, docs, author="stranger")["tier"] == "L3"
    assert tier(rules, docs, author="")["tier"] == "L3"
    assert tier(rules, docs, cross_repository=True)["tier"] == "L3"
    assert tier(rules, docs, expected_files=2)["reasons"] == ["the file list is incomplete"]
    assert tier(rules, [])["reasons"] == ["no changed files were read"]
    other = mt.classify(rules, "example-org/other", docs, author="alice")
    assert other["tier"] == "L3" and "the rules do not apply to this repository" in other["reasons"]


def test_size_only_raises(rules):
    assert tier(rules, rows("docs/a.md", lines=100))["tier"] == "L1"
    got = tier(rules, rows("docs/a.md", lines=101))
    assert got["tier"] == "L2" and got["reasons"] == ["101 changed lines exceed the L1 limit of 100"]
    assert tier(rules, rows("docs/a.md", "docs/b.md", "docs/c.md", "docs/d.md"))["tier"] == "L2"  # 4 files > 3
    assert tier(rules, rows("docs/a.md", lines=501))["tier"] == "L3"  # past L1 and then past L2
    assert tier(rules, rows("scripts/t.py", lines=501))["tier"] == "L3"
    assert tier(rules, rows("bridge/x.py", lines=1))["tier"] == "L3"


def test_same_input_same_output(rules):
    files = rows("scripts/b.py", "docs/a.md", "bridge/c.py")
    a = json.dumps(tier(rules, files), sort_keys=True)
    b = json.dumps(tier(rules, list(reversed(files))), sort_keys=True)
    assert a == b


def test_bad_rules_are_refused(tmp_path):
    for doc in ({**RULES, "schema": "x"}, {**RULES, "tiers": ["L1", "L2"]}, {**RULES, "categories": []},
                {**RULES, "categories": [{"name": "x", "tier": "L9", "patterns": ["a"]}]}):
        path = tmp_path / "r.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        with pytest.raises(mt.TierError):
            mt.load_rules(path)
    with pytest.raises(mt.TierError):
        mt.load_rules(tmp_path / "missing.json")


# ---------------------------------------------------------------- GitHub side

def fake_gh(tmp: Path, view: dict, pages: list, rc: int = 0) -> Path:
    path = tmp / "gh"
    path.write_text(f"""#!/usr/bin/env python3
import json, sys
if {rc}:
    sys.exit({rc})
args = sys.argv[1:]
print(json.dumps({view!r} if args[:2] == ["pr", "view"] else {pages!r}))
""", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def view(**kw):
    base = {"author": {"login": "alice"}, "isCrossRepository": False, "changedFiles": 2, "headRefOid": "abc",
            "baseRefName": "main", "isDraft": False, "state": "OPEN",
            "statusCheckRollup": [{"conclusion": "SUCCESS"}, {"conclusion": "SKIPPED"}],
            "reviews": [{"state": "APPROVED", "author": {"login": "bob"}, "commit": {"oid": "abc"}}]}
    return {**base, **kw}


PAGES = [[{"filename": "docs/a.md", "additions": 3, "deletions": 1}], [{"filename": "tests/x.py", "additions": 2, "deletions": 0}]]


def test_pr_is_read_across_pages_and_reports_eligibility(rules, tmp_path):
    out = mt.tier_for_pr(rules, REPO, 5, str(fake_gh(tmp_path, view(), PAGES)))
    assert (out["tier"], out["determined"], out["files"], out["changed_lines"], out["head"]) == ("L1", True, 2, 6, "abc")
    assert out["eligibility"] == {"open": True, "draft": False, "ci_green_on_head": True,
                                  "independent_approval_on_head": True}
    assert out["rules_version"] == 7 and len(out["rules_sha256"]) == 64


def test_eligibility_wants_the_exact_head_and_another_fleet_account(rules):
    fleet = ["alice", "bob"]
    stale = view(reviews=[{"state": "APPROVED", "author": {"login": "bob"}, "commit": {"oid": "old"}}])
    own = view(reviews=[{"state": "APPROVED", "author": {"login": "alice"}, "commit": {"oid": "abc"}}])
    outside = view(reviews=[{"state": "APPROVED", "author": {"login": "mallory"}, "commit": {"oid": "abc"}}])
    for v in (stale, own, outside):
        assert mt.eligibility(v, fleet)["independent_approval_on_head"] is False
    assert mt.eligibility(view(statusCheckRollup=[{"conclusion": "SUCCESS"}, {"conclusion": None, "status": "IN_PROGRESS"}]),
                          fleet)["ci_green_on_head"] is False
    assert mt.eligibility(view(statusCheckRollup=[{"conclusion": "FAILURE"}]), fleet)["ci_green_on_head"] is False
    assert mt.eligibility(view(statusCheckRollup=[]), fleet)["ci_green_on_head"] is False  # no checks is not green


def test_truncated_file_list_and_read_failures_are_l3(rules, tmp_path):
    short = mt.tier_for_pr(rules, REPO, 5, str(fake_gh(tmp_path, view(changedFiles=40), PAGES)))
    assert short["tier"] == "L3" and "the file list is incomplete" in short["reasons"]
    broken = mt.tier_for_pr(rules, REPO, 5, str(fake_gh(tmp_path, view(), PAGES, rc=1)))
    assert (broken["tier"], broken["determined"]) == ("L3", False) and "could not read the PR" in broken["reasons"][0]
    missing = mt.tier_for_pr(rules, REPO, 5, str(tmp_path / "no-such-gh"))
    assert (missing["tier"], missing["determined"]) == ("L3", False)
    ext = mt.tier_for_pr(rules, REPO, 5, str(fake_gh(tmp_path, view(isCrossRepository=True), PAGES)))
    assert ext["tier"] == "L3"


def test_cli_offline_mode_and_unreadable_rules(tmp_path, capsys):
    rules_path = tmp_path / "rules.json"
    rules_path.write_text(json.dumps(RULES), encoding="utf-8")
    files = tmp_path / "files.txt"
    files.write_text("docs/a.md\nscripts/t.py\n", encoding="utf-8")
    assert mt.main(["--repo", REPO, "--files-from", str(files), "--author", "alice", "--rules", str(rules_path)]) == 0
    assert json.loads(capsys.readouterr().out)["tier"] == "L2"
    assert mt.main(["--repo", REPO, "--files-from", str(files), "--author", "alice", "--external",
                    "--rules", str(rules_path)]) == 0
    assert json.loads(capsys.readouterr().out)["tier"] == "L3"
    assert mt.main(["--repo", REPO, "--files-from", str(files), "--rules", str(tmp_path / "nope.json")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["tier"], out["determined"]) == ("L3", False)
    with pytest.raises(SystemExit):
        mt.main(["--repo", "not a repo", "--pr", "1"])
    with pytest.raises(SystemExit):
        mt.main(["--repo", REPO])


def test_shipped_rules_guard_themselves():
    rules = mt.load_rules(HERE / "merge-tier-rules.json")
    repo = rules["applies_to"][0]

    def t(*paths):
        return mt.classify(rules, repo, [{"path": p} for p in paths], author=rules["fleet_authors"][0])["tier"]
    assert t("docs/x.md", "changelog.d/1-x.md") == "L1"
    assert t("scripts/some_tool_test.py", "docs/x.md") == "L1"
    assert t("scripts/some_tool.py") == "L2" and t("skills/x/SKILL.md") == "L2"
    for guarded in ("scripts/ccc-merge-tier.py", "scripts/merge-tier-rules.json", "scripts/merge_tier_test.py",
                    "claude/hooks/lib/brief_allowlist.test.sh", ".github/workflows/ci.yml",
                    "setup.sh", "scripts/install-work-board-timer.sh", "claude/hooks/audit.sh",
                    "skills/gh-pr-flow/SKILL.md", "codex/skills/gh-pr-flow/scripts/approve-via-relay.sh",
                    "bridge/core/x.py", "claude/settings.json", "some/new/folder/file.txt"):
        assert t(guarded) == "L3", guarded
    assert t("docs/x.md", "scripts/merge-tier-rules.json") == "L3"
