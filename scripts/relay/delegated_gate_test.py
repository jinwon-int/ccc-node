"""Tests for delegated_gate.py (#2137): fake gh and a fake approve-pr.sh in a temporary root."""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
SHADOW = HERE.parent.parent / "codex/skills/gh-pr-flow/scripts/delegated_approval_shadow.py"
REPO, HEAD, OTHER = "jinwon-int/ccc-node", "a" * 40, "b" * 40
CONF = {"A2A_DELEGATED_APPROVAL": "on", "stage": "1", "repos": REPO, "nodes": "node1,node2",
        "hub_nodes": "hub1", "notify_room": "owner-room"}

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]; d = json.load(open(os.environ["FAKE_GH"]))
with open(os.environ["FAKE_GH"] + ".calls", "a") as f: f.write(" ".join(a) + "\n")
if d.get("fail") and d["fail"] in " ".join(a): sys.exit(1)
if a[:2] == ["pr", "view"]: print(json.dumps(d["view"]))
elif a[:2] == ["pr", "list"]: print(json.dumps(d["merged"]))
elif a[0] == "api" and "/files?" in a[1]: print(json.dumps(d["files"]))
elif a[0] == "api" and "/comments?" in a[1]: print(json.dumps(d["comments"]))
else: sys.exit("unexpected gh call: " + " ".join(a))
'''
FAKE_APPROVE = '''#!/usr/bin/env bash
printf '%s|%s\\n' "$*" "${CCC_DELEGATED_RULE:-}" >>"$FAKE_GH.approve"
[ -z "${FAKE_BREAK_LEDGER:-}" ] || [ "$5" = 1 ] || { rm -f "$FAKE_BREAK_LEDGER"; mkdir "$FAKE_BREAK_LEDGER"; }
[ "${FAKE_APPROVE_FAIL:-}" != "$5" ]
'''


def iso(ago=0):
    return datetime.fromtimestamp(time.time() - ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def review(node="node2", head=HEAD, verdict="pass", login="jinon86", edited=False):
    at = iso(60)
    return {"user": {"login": login}, "created_at": at, "updated_at": iso() if edited else at,
            "body": f"<!-- delegated-review:v1 node={node} head={head} verdict={verdict} -->\nread it"}


class GateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.lib, self.root, self.spool = self.tmp / "lib", self.tmp / "root", self.tmp / "spool"
        for folder in (self.lib, self.root / "etc/ccc-node", self.spool, self.tmp / "bin"):
            folder.mkdir(parents=True, mode=0o755)
        shutil.copy(HERE / "delegated_gate.py", self.lib)
        shutil.copy(SHADOW, self.lib)
        for path in self.lib.iterdir():
            path.chmod(0o644)
        (self.lib / "approve-pr.sh").write_text(FAKE_APPROVE)
        gh = self.tmp / "bin/gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.conf_file = self.root / "etc/ccc-node/delegated-approval.conf"
        self.stop_file = self.root / "etc/ccc-node/delegated-approval.stop"
        self.ledger_file = self.root / "var/lib/ccc-relay/delegated-approval.jsonl"
        self.conf()
        self.files("docs/a.md", "tests/test_x.py")
        self.gh.update(comments=[review()], merged=[])

    def conf(self, **changes):
        values = {**CONF, "notify_spool": str(self.spool), **changes}
        self.conf_file.write_text("# test\n" + "".join(f"{k}={v}\n" for k, v in values.items() if v is not None))
        self.conf_file.chmod(0o644)

    gh = None

    def files(self, *paths, lines=5, author="jinon86", body=None, title="docs: x (#10)"):
        body = "text\n<!-- delegated-approval:v1 author-node=node1 -->\n" if body is None else body
        view = {"number": 7, "title": title, "body": body, "author": {"login": author}, "headRefOid": HEAD,
                "baseRefName": "main", "isCrossRepository": False, "changedFiles": len(paths),
                "additions": lines * len(paths), "deletions": 0,
                "files": [{"path": p, "additions": lines, "deletions": 0} for p in paths]}
        self.gh = {**(self.gh or {}), "view": view,
                   "files": [{"filename": p, "additions": lines, "deletions": 0} for p in paths]}

    def run_gate(self, *args, **env):
        (self.tmp / "gh.json").write_text(json.dumps(self.gh))
        base = {"PATH": f"{self.tmp}/bin:{os.environ['PATH']}", "FAKE_GH": str(self.tmp / "gh.json"),
                "CCC_DELEGATED_GATE_ROOT": str(self.root), "CCC_DELEGATED_GATE_PROFILE": "/profile"}
        done = subprocess.run([sys.executable, "-I", str(self.lib / "delegated_gate.py"), *args],
                              env={**base, **env}, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.stdout.count("\n"), 1, done.stderr)
        return done.returncode, json.loads(done.stdout)

    def approve(self, dry="0", **env):
        return self.run_gate("approve", REPO, "7", HEAD, dry, **env)

    def refused(self, reason, code=75, dry="0", **env):
        got, out = self.approve(dry, **env)
        self.assertEqual((got, out.get("reason")), (code, reason))
        self.assertEqual([c for c in self.calls() if c.split("|")[0].split(" ")[4] == "0"], [])

    def calls(self):
        path = self.tmp / "gh.json.approve"
        return path.read_text().splitlines() if path.exists() else []

    def ledger(self):
        return [json.loads(x) for x in self.ledger_file.read_text().splitlines()] if self.ledger_file.exists() else []

    def notices(self):
        return [json.loads(p.read_text()) for p in sorted(self.spool.glob("*.json"))]

    def add_row(self, **row):
        self.ledger_file.parent.mkdir(parents=True, exist_ok=True)
        base = {"event": "intent", "repo": REPO, "pr": 5, "head": OTHER, "ts_epoch": time.time() - 60,
                "issue_refs": [], "additions": 1, "deletions": 0, "reviewer_node": "node2"}
        with open(self.ledger_file, "a") as handle:
            handle.write(json.dumps({**base, **row}) + "\n")
        self.ledger_file.chmod(0o600)

    # --- the yes ---

    def test_approves_checks_first_and_records_before_and_after(self):
        code, out = self.approve()
        self.assertEqual((code, out["approved"], out["author_node"], out["reviewer_node"]), (0, True, "node1", "node2"))
        want = f"{REPO} 7 {HEAD} /profile %s seoseo-ai jinon86 |matrix-10.3.stage1"
        self.assertEqual(self.calls(), [want % 1, want % 0])
        self.assertEqual([r["event"] for r in self.ledger()], ["intent", "approved"])
        self.assertEqual(stat.S_IMODE(self.ledger_file.stat().st_mode), 0o600)
        self.assertNotIn("text", json.dumps(self.ledger()))
        code, out = self.approve()
        self.assertEqual((code, out["already_approved"], len(self.calls())), (0, True, 2))

    def test_the_other_account_reviews_the_other_way_round(self):
        self.files("docs/a.md", author="seoseo-ai")
        self.assertEqual(self.approve()[0], 0)
        self.assertIn("jinon86 seoseo-ai", self.calls()[0])

    # --- switches ---

    def test_off_reads_nothing_from_github(self):
        for changes, reason in (({"A2A_DELEGATED_APPROVAL": None}, "off"), ({"A2A_DELEGATED_APPROVAL": "1"}, "off"),
                                ({"A2A_DELEGATED_APPROVAL_KILL": "1"}, "killed"), ({"stage": "2"}, "stage-not-built"),
                                ({"hub_nodes": None}, "config-incomplete"), ({"notify_room": None}, "no-owner-notice")):
            with self.subTest(reason=reason):
                self.conf(**changes)
                self.refused(reason)
        self.conf_file.unlink()
        self.refused("off")
        self.assertFalse((self.tmp / "gh.json.calls").exists())
        self.assertEqual(self.run_gate("digest"), (0, {"ok": True, "digest": 0}))
        self.assertFalse(self.ledger_file.parent.exists())  # and leaves no file behind
        self.conf(repos="jinwon-int/other")
        self.refused("repo-not-listed")
        self.assertFalse((self.tmp / "gh.json.calls").exists())

    def test_unsafe_config_or_rules_file_refuses(self):
        self.conf_file.chmod(0o666)
        self.refused("unsafe-file")
        self.conf()
        (self.lib / "delegated_approval_shadow.py").chmod(0o666)
        self.refused("unsafe-file")
        real = self.tmp / "real.conf"
        self.conf_file.rename(real)
        self.conf_file.symlink_to(real)
        self.refused("error-OSError")

    def test_test_overrides_are_ignored_over_ssh(self):
        """Read in a child process, which touches no real path."""
        code = "import sys; sys.path.insert(0, sys.argv[1]); import delegated_gate as g; print(g.conf_path(), g.profile('jinon86'))"
        for extra, want in (({}, f"{self.conf_file} /profile"),
                            ({"SSH_CONNECTION": "192.0.2.1 5 192.0.2.2 22"},
                             "/etc/ccc-node/delegated-approval.conf /root/.config/gh-seoseo-ai")):
            out = subprocess.run([sys.executable, "-B", "-c", code, str(self.lib)], check=True, text=True, capture_output=True,
                                 env={"CCC_DELEGATED_GATE_ROOT": str(self.root), "CCC_DELEGATED_GATE_PROFILE": "/profile", **extra})
            self.assertEqual(out.stdout.strip(), want)

    def test_dry_run_works_while_off_and_records_nothing(self):
        self.conf(A2A_DELEGATED_APPROVAL=None)
        code, out = self.approve("1")
        self.assertEqual((code, out["dry_run"], out["switch"]), (0, True, "off"))
        self.assertEqual((len(self.calls()), self.ledger(), self.notices()), (1, [], []))
        self.assertFalse(self.ledger_file.parent.exists())

    # --- what the PR changes ---

    def test_only_documents_and_tests_under_both_rule_sets(self):
        for path, reason in (("scripts/x.sh", "v0.L2.code"), (".github/workflows/x.yml", "v0.L3.path"),
                             ("skills/a/SKILL.md", "v1c2.L2.code"), ("AGENTS.md", "v1c2.L2.code"),
                             ("docs/delegated-approval-gate.md", "v1c2.L3.path"), ("unknown/x.md", "v1c2.L3.path")):
            with self.subTest(path=path):
                self.files("docs/a.md", path)
                self.refused(reason)

    def test_size_rename_fork_and_missing_file_list(self):
        self.files("docs/a.md", lines=401)
        self.refused("v1c2.L2.l1-size")
        self.files("docs/a.md")
        self.gh["files"][0]["previous_filename"] = "bridge/core/x.py"
        self.refused("v1c2.L3.path")
        self.files("docs/a.md")
        self.gh["view"]["isCrossRepository"] = True
        self.refused("v1c2.L3.cross-repository")
        self.files("docs/a.md")
        self.gh["fail"] = "/files?"
        self.refused("v1c2.L3.no-file-list")

    def test_outside_author_and_moved_head(self):
        self.files("docs/a.md", author="stranger")
        self.refused("author-not-fleet")
        self.files("docs/a.md")
        self.gh["view"]["headRefOid"] = OTHER
        self.refused("head-moved")

    def test_unreadable_github_answer_is_not_a_yes(self):
        for part in ("pr view", "pr list", "/comments?"):
            with self.subTest(part=part):
                self.gh["fail"] = part
                self.refused("error-CalledProcessError")

    def test_day_limit_counts_people_and_delegated(self):
        def merged(number, lines, ago=3600):
            return {"number": number, "title": "x (#10)", "body": "", "additions": lines, "deletions": 0,
                    "mergedAt": iso(ago), "mergeCommit": {"oid": f"{number:040x}"}}
        self.gh["merged"] = [merged(n, 1) for n in range(20, 25)]
        self.refused("v0.L3.q2-count")
        self.gh["merged"] = [merged(20, 700)]
        self.add_row(pr=30, issue_refs=[f"{REPO}#10"], additions=95)
        self.refused("v0.L3.q2-diff")
        self.gh["merged"] = [merged(20, 700, ago=25 * 3600)]
        self.assertEqual(self.approve()[0], 0)

    # --- who wrote and who read it ---

    def test_author_node_must_be_named_once_and_not_be_a_hub(self):
        mark = "<!-- delegated-approval:v1 author-node=%s -->\n"
        for body, reason in (("", "author-node-unknown"), (mark % "hub1", "author-is-hub"),
                             (mark % "node9", "author-node-unknown"), (mark % "node1" + mark % "node2", "author-node-unknown"),
                             ("> " + mark % "node1", "author-node-unknown")):
            with self.subTest(body=body):
                self.files("docs/a.md", body=body)
                self.refused(reason)

    def test_review_must_be_another_node_this_head_unedited(self):
        quoted = review()
        quoted["body"] = "see:\n" + quoted["body"]
        for row in (review(node="node1"), review(node="node9"), review(head=OTHER), review(login="stranger"),
                    review(edited=True), quoted):
            with self.subTest(row=row):
                self.gh["comments"] = [row]
                self.refused("no-review-from-another-node")
        self.gh["comments"] = [review(), review(node="hub1", verdict="fail")]
        self.refused("review-failed")
        self.gh["comments"] = [review(node="hub1")]
        self.assertEqual(self.approve()[0], 0)

    # --- approve-pr.sh says no ---

    def test_failed_checks_stop_before_any_record(self):
        self.refused("approve-check-failed", FAKE_APPROVE_FAIL="1")
        self.assertEqual(self.ledger(), [])

    def test_failed_approval_is_not_reported_as_approved(self):
        code, out = self.approve(FAKE_APPROVE_FAIL="0")
        self.assertEqual((code, out["reason"]), (75, "approve-failed"))
        self.assertEqual([r["event"] for r in self.ledger()], ["intent"])
        # it may have reached GitHub all the same: the owner's list names it, and a revert counts
        self.assertEqual(self.run_gate("digest")[1]["digest"], 1)
        self.assertIn("확인 필요", self.notices()[0]["text"])
        self.assertEqual(self.approve()[0], 0)
        self.assertEqual(self.run_gate("digest")[1]["digest"], 1)

    # --- automatic stop ---

    def test_unwritable_or_broken_record_stops_the_gate(self):
        self.ledger_file.parent.mkdir(parents=True)
        self.ledger_file.write_text("{broken\n")
        self.ledger_file.chmod(0o600)
        self.refused("fault-ledger", code=70)
        self.assertEqual(json.loads(self.stop_file.read_text())["reason"], "ledger")
        self.assertIn("멈췄습니다", self.notices()[0]["text"])
        self.refused("stopped")

    def test_record_lost_after_the_approval_stops_the_gate(self):
        code, out = self.approve(FAKE_BREAK_LEDGER=str(self.ledger_file))
        self.assertEqual((code, out["reason"], self.stop_file.exists()), (70, "fault-ledger", True))

    def test_a_revert_stops_once(self):
        def merged(number, title, body=""):
            return {"number": number, "title": title, "body": body, "additions": 1, "deletions": 0,
                    "mergedAt": iso(3600), "mergeCommit": {"oid": f"{number:040x}"}}
        for title, body in (("Revert x", f"Reverts {REPO}#5"), ("undo", f"This reverts commit {5:040x}."),
                            ('Revert "docs: five"', "")):
            with self.subTest(title=title):
                self.stop_file.unlink(missing_ok=True)
                self.ledger_file.unlink(missing_ok=True)
                self.add_row()
                self.gh["merged"] = [merged(5, "docs: five"), merged(6, title, body)]
                self.refused("stopped")
                self.assertEqual(json.loads(self.stop_file.read_text())["revert_pr"], 6)
        self.stop_file.unlink()  # the owner turned it on again: the same revert does not count twice
        self.assertEqual(self.approve()[0], 0)

    def test_other_reverts_do_not_stop(self):
        self.add_row()
        self.gh["merged"] = [{"number": 6, "title": "Revert y", "body": "Reverts jinwon-int/other#5, reverts #4",
                              "additions": 1, "deletions": 0, "mergedAt": iso(9), "mergeCommit": {"oid": OTHER}}]
        self.assertEqual(self.approve()[0], 0)

    def test_stop_command_from_any_node(self):
        code, out = self.run_gate("stop", "node2", "hold")
        self.assertEqual((code, out["already_stopped"]), (0, False))
        self.assertIn("오너의 멈춤 요청", self.notices()[0]["text"])
        self.refused("stopped")
        self.assertTrue(self.run_gate("stop", "node1", "manual")[1]["already_stopped"])
        self.assertEqual(len(self.notices()), 1)

    # --- daily list ---

    def test_digest_lists_each_approval_once_even_when_switched_off(self):
        self.approve()
        self.conf(A2A_DELEGATED_APPROVAL="off")
        self.assertEqual(self.run_gate("digest")[1]["digest"], 1)
        [notice] = self.notices()
        self.assertEqual((notice["room"], notice["event"]), ("owner-room", "DelegatedApprovalDigest"))
        self.assertIn(f"https://github.com/{REPO}/pull/7", notice["text"])
        self.assertEqual(self.run_gate("digest")[1]["digest"], 0)
        self.assertEqual(len(self.notices()), 1)

    def test_no_new_approval_when_the_list_is_overdue(self):
        self.add_row(ts_epoch=time.time() - 37 * 3600)
        self.refused("digest-overdue")
        self.assertEqual(self.run_gate("digest")[1]["digest"], 1)
        self.assertEqual(self.approve()[0], 0)

    def test_usage(self):
        for args in ((), ("approve", REPO, "7", HEAD), ("approve", "other/x", "7", HEAD, "0"),
                     ("approve", REPO, "7", HEAD[:7], "0"), ("stop", "node1", "revert"), ("digest", "x")):
            with self.subTest(args=args):
                self.assertEqual(self.run_gate(*args)[0], 64)

    def test_docs_name_every_refusal(self):
        text = (HERE.parent.parent / "docs/delegated-approval-gate.md").read_text()
        for code in set(re.findall(r'Refused\("([a-z-]+)"\)|return "([a-z-]+)"', (HERE / "delegated_gate.py").read_text())):
            self.assertIn(f"`{code[0] or code[1]}`", text)


if __name__ == "__main__":
    unittest.main()
