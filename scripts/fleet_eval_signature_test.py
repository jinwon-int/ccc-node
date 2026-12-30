"""Run-file signatures (#3070 P4): who may add an evaluation run, and to what.

Every test uses real ssh-keygen keys made in a temporary directory and a real git
history, because the point is which commit each input is read from.
"""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location(
    "fleet_eval_signature", Path(__file__).with_name("fleet-eval-signature.py"))
sig = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = sig
SPEC.loader.exec_module(sig)

PIN = "a7a29a8" + "0" * 33
RUNS = "eval/fleet-eval/runs"


def record(run_id: str, attempt: int = 1, **over) -> str:
    row = {"runId": run_id, "qsetCommit": PIN[:7], "itemId": "x-001", "attempt": attempt,
           "target": {"lane": "claude-code-overlay", "model": "m", "effort": "high"},
           "subject": {"repo": "o/r", "overlaySha256": "ab"}, "verdict": "pass",
           "startedAt": f"2027-01-02T00:00:0{attempt}Z", **over}
    return json.dumps(row) + "\n"


@unittest.skipUnless(shutil.which("ssh-keygen") and shutil.which("git"), "needs ssh-keygen and git")
class SignatureTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.repo = self.tmp / "repo"
        (self.repo / RUNS).mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        self.key = self.make_key("one")
        self.write(sig.LOCK, json.dumps({"agentOlympics": PIN, "runsDir": RUNS}))
        self.register(self.key)
        self.base = self.commit("base")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               "-c", "commit.gpgsign=false", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def write(self, path: str, text: str) -> Path:
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def make_key(self, name: str, passphrase: str = "") -> Path:
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", passphrase, "-C", "test", "-f", str(self.tmp / name)],
                       check=True)
        return self.tmp / name

    def register(self, key: Path, options: str = 'namespaces="fleet-eval-run"') -> None:
        self.write(sig.SIGNERS, f"# keys\nrecorder-1 {options} {Path(f'{key}.pub').read_text()}")

    def add_run(self, name: str = "run-1", key: Path | None = None, text: str | None = None) -> Path:
        run = self.write(f"{RUNS}/{name}.jsonl", text or record(name) + record(name, 2))
        sig.sign(run, key or self.key, "recorder-1")
        return run

    def verify(self, mode: str = "enforce", base: str | None = None) -> tuple[int, str]:
        head = self.commit("head")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = sig.main(["verify", "--repo-dir", str(self.repo), "--base", base or self.base,
                           "--head", head, "--mode", mode])
        return rc, out.getvalue()

    def assert_rejected(self, reason: str) -> None:
        rc, out = self.verify()
        self.assertEqual(rc, 1, out)
        self.assertIn("::error::", out)
        self.assertIn(reason, out)

    def test_signed_run_verifies(self) -> None:
        self.add_run()
        rc, out = self.verify()
        self.assertEqual(rc, 0, out)
        self.assertIn("ok run-1.jsonl signed by recorder-1", out)
        self.assertIn("1/1 verified", out)

    def test_no_run_added_is_quiet(self) -> None:
        self.write("README.md", "x")
        self.assertEqual(self.verify(), (0, "signature: no run file added\n"))

    def test_unsigned_run_warns_or_blocks(self) -> None:
        self.write(f"{RUNS}/run-1.jsonl", record("run-1"))
        rc, out = self.verify("warn")
        self.assertEqual(rc, 0)
        self.assertIn("::warning::run signature: run-1.jsonl: not signed", out)
        self.assert_rejected("not signed")

    def test_changed_run_is_rejected(self) -> None:
        run = self.add_run()
        run.write_text(run.read_text().replace('"pass"', '"fail"', 1))
        self.assert_rejected("runSha256")

    def test_changed_manifest_is_rejected(self) -> None:
        run = self.add_run()
        manifest = run.with_suffix(".manifest.json")
        manifest.write_text(manifest.read_text().replace('"high"', '"low"'))
        self.assert_rejected("does not verify")

    def test_signature_of_another_run_is_rejected(self) -> None:
        self.add_run("run-1")
        self.write(f"{RUNS}/run-2.jsonl", record("run-2"))
        for end in (".manifest.json", ".manifest.json.sig"):
            shutil.copy(self.repo / RUNS / f"run-1{end}", self.repo / RUNS / f"run-2{end}")
        rc, out = self.verify()
        self.assertEqual(rc, 1)
        self.assertIn("run-2.jsonl: manifest does not describe this run file", out)
        self.assertIn("1/2 verified", out)

    def test_a_pr_cannot_register_its_own_key(self) -> None:
        other = self.make_key("two")
        self.register(other)
        self.add_run(key=other)
        self.assert_rejected("does not verify")

    def test_revoked_expired_and_foreign_namespace_keys(self) -> None:
        for options in ('namespaces="fleet-eval-run",valid-before="20200101"', 'namespaces="git"'):
            with self.subTest(options=options):
                self.register(self.key, options)
                base = self.commit("signers")
                self.add_run(f"run-{len(options)}")
                rc, out = self.verify(base=base)
                self.assertEqual(rc, 1, out)
        self.write(sig.SIGNERS, "# none\n")
        base = self.commit("revoke")
        self.add_run("run-9")
        rc, out = self.verify(base=base)
        self.assertEqual(rc, 1)
        self.assertIn("no recorder key is registered", out)

    def test_run_from_another_qset_commit_is_rejected(self) -> None:
        self.add_run(text=record("run-1", qsetCommit="bbbbbbb"))
        self.assert_rejected("lock's agent-olympics commit")

    def test_symlinked_run_is_rejected(self) -> None:
        (self.repo / RUNS / "run-1.jsonl").symlink_to("/etc/hostname")
        self.assert_rejected("not a regular file")

    def test_file_name_cannot_inject_a_workflow_command(self) -> None:
        self.write(f"{RUNS}/a\n::set-output name=x::y.jsonl", record("x"))
        rc, out = self.verify("warn")
        self.assertEqual(rc, 0)
        self.assertFalse([ln for ln in out.splitlines() if ln.startswith("::set-output")], out)

    def test_bad_input_is_exit_2_in_warn_mode_too(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            rc = sig.main(["verify", "--repo-dir", str(self.repo), "--base", "main", "--head", self.base])
        self.assertEqual(rc, 2)

    def refused(self, *args) -> str:
        with self.assertRaises(sig.InputError) as caught:
            sig.sign(*args)
        return str(caught.exception)

    def test_sign_refuses_unsafe_input(self) -> None:
        run = self.write(f"{RUNS}/run-1.jsonl", record("run-1"))
        self.assertIn("recorder-1", self.refused(run, self.key, "my-host"))
        self.key.chmod(0o644)
        self.assertIn("0600", self.refused(run, self.key, "recorder-1"))
        self.key.chmod(0o600)
        self.assertIn("could not sign", self.refused(run, self.make_key("locked", "secret"), "recorder-1"))
        self.assertFalse(run.with_suffix(".manifest.json").exists())
        mixed = self.write(f"{RUNS}/run-2.jsonl", record("run-2") + record("run-2", 2, qsetCommit="ccccccc"))
        self.assertIn("qsetCommit differs", self.refused(mixed, self.key, "recorder-1"))
        sig.sign(run, self.key, "recorder-1")
        self.assertIn("signed once", self.refused(run, self.key, "recorder-1"))

    def test_real_run_files_can_be_described(self) -> None:
        root = Path(__file__).resolve().parents[1]
        for run in sorted((root / RUNS).glob("*.jsonl")):
            with self.subTest(run=run.name):
                self.assertGreater(sig.describe(run.stem, run.read_bytes())["records"], 0)

    def test_repository_signers_file_holds_no_private_key(self) -> None:
        text = (Path(__file__).resolve().parents[1] / sig.SIGNERS).read_text()
        self.assertNotIn("PRIVATE KEY", text)
        for line in text.splitlines():
            if line.strip() and not line.startswith("#"):
                self.assertRegex(line, r'^recorder-[1-9][0-9]? \S*namespaces="fleet-eval-run"\S* ssh-ed25519 \S+')


if __name__ == "__main__":
    unittest.main()
