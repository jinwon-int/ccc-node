"""Tests for gh_app_mint.py and scripts/ccc-gh-app-run.py (#3070 P5): a fake GitHub API, a key made
for this run, a temporary root, and a fake ssh that runs the real ccc-relay-gate locally."""
import base64
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE.parent / "ccc-gh-app-run.py"
REPO = "jinwon-int/example"
VALUE = "ghs_" + "x1." * 40  # longer than 40 characters on purpose
CONF = {"CCC_GH_APP": "on", "issuer": "Iv1.abc", "installation_id": "42", "key_file": "/etc/ccc-node/gh-app.pem",
        "repos": REPO, "scopes": "read,issue-comment"}


class GitHub:
    def __init__(self):
        self.calls, self.code, self.change = [], 201, {}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "{}")
                fake.calls.append((self.command, self.path, self.headers["Authorization"], body))
                if self.command == "DELETE":
                    self.send_response(204)
                    self.end_headers()
                    return
                end = datetime.fromtimestamp(time.time() + 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                data = {"token": VALUE, "expires_at": end, "permissions": body.get("permissions"),
                        "repositories": [{"full_name": "jinwon-int/" + r} for r in body.get("repositories", [])]}
                self.send_response(fake.code)
                if fake.code == 302:
                    self.send_header("Location", "/elsewhere")
                self.end_headers()
                self.wfile.write(json.dumps({**data, **fake.change}).encode())

            do_POST = do_DELETE = do_GET = answer

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def methods(self):
        return [c[0] for c in self.calls]


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.keys = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.keys)
        subprocess.run(["openssl", "genrsa", "-out", cls.keys / "k.pem", "2048"], check=True, capture_output=True)
        subprocess.run(["openssl", "rsa", "-in", cls.keys / "k.pem", "-pubout", "-out", cls.keys / "k.pub"],
                       check=True, capture_output=True)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.github = GitHub()
        self.addCleanup(self.github.server.server_close)
        self.addCleanup(self.github.server.shutdown)
        self.etc = self.root / "etc/ccc-node"
        self.etc.mkdir(parents=True)
        self.key = self.etc / "gh-app.pem"
        shutil.copy(self.keys / "k.pem", self.key)
        self.key.chmod(0o600)
        self.conf()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("SSH_", "GIT_", "GH_", "GITHUB_"))}
        self.env.update(CCC_GH_APP_ROOT=str(self.root), CCC_GH_APP_API=self.github.url, HOME=str(self.root))

    def conf(self, **change):
        path = self.etc / "gh-app.conf"
        path.write_text("# test\n" + "".join(f"{k}={v}\n" for k, v in {**CONF, **change}.items()))
        path.chmod(0o644)

    def ledger(self):
        path = self.root / "var/lib/ccc-relay/gh-app.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class MintTest(Base):
    def mint(self, *args, **env):
        done = subprocess.run(["bash", HERE / "gh-app-mint.sh", *(args or (REPO, "read", "issue-1", "node1"))],
                              env={**self.env, **env}, capture_output=True, text=True, timeout=60)
        return done.returncode, json.loads(done.stdout), done

    def refused(self, reason, code=75, args=(), api_calls=0):
        rc, out, _ = self.mint(*args)
        self.assertEqual((rc, out), (code, {"ok": False, "reason": reason}))
        self.assertEqual(len(self.github.calls), api_calls)

    def test_mints_for_one_repository_and_records_no_token(self):
        rc, out, _ = self.mint()
        self.assertEqual((rc, out["token"]), (0, VALUE))
        method, path, auth, body = self.github.calls[0]
        self.assertEqual((method, path), ("POST", "/app/installations/42/access_tokens"))
        self.assertEqual(body["repositories"], ["example"])
        self.assertEqual(set(body["permissions"].values()), {"read"})
        rows = self.ledger()
        self.assertEqual([r["event"] for r in rows], ["intent", "minted"])
        self.assertEqual((rows[1]["node_claimed"], rows[1]["task"], rows[1]["peer"]), ("node1", "issue-1", "local"))
        path = self.root / "var/lib/ccc-relay/gh-app.jsonl"
        self.assertNotIn(VALUE, path.read_text())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_jwt_is_signed_by_the_key_and_short(self):
        self.mint()
        head, claims, signature = self.github.calls[0][2].removeprefix("Bearer ").split(".")

        def raw(part):
            return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
        (self.root / "sig").write_bytes(raw(signature))
        subprocess.run(["openssl", "dgst", "-sha256", "-verify", self.keys / "k.pub", "-signature", self.root / "sig"],
                       input=f"{head}.{claims}".encode(), check=True, capture_output=True)
        data = json.loads(raw(claims))
        self.assertEqual((json.loads(raw(head))["alg"], data["iss"]), ("RS256", "Iv1.abc"))
        self.assertLess(data["iat"], time.time())
        self.assertLessEqual(data["exp"] - data["iat"], 600)

    def test_off_unless_switched_on(self):
        self.conf(CCC_GH_APP="off")
        self.refused("off")
        (self.etc / "gh-app.conf").unlink()
        self.refused("off")

    def test_allow_lists(self):
        self.refused("repo-not-allowed", args=("jinwon-int/other", "read", "t", "node1"))
        self.refused("scope-not-allowed", args=(REPO, "pr-author", "t", "node1"))

    def test_bad_arguments(self):
        for args in (("other/example", "read", "t", "n"), (REPO, "admin", "t", "n"), (REPO, "read", "a b", "n"),
                     (REPO, "read", "t", "N!"), (REPO, "read", "t"), (REPO + "\n", "read", "t", "n")):
            self.refused("usage", code=64, args=args)

    def test_unsafe_files(self):
        self.key.chmod(0o640)
        self.refused("unsafe-file")
        self.key.chmod(0o600)
        (self.etc / "gh-app.conf").chmod(0o666)
        self.refused("unsafe-file")
        self.conf()
        self.key.rename(self.etc / "moved.pem")
        self.key.symlink_to(self.etc / "moved.pem")
        self.refused("key-unavailable")

    def test_unusable_key_and_config(self):
        self.key.write_text("not a key\n")
        self.refused("key-unusable")
        self.conf(installation_id="42/../1")
        self.refused("config-invalid")

    def test_github_refusal_and_redirect(self):
        self.github.code = 422
        self.refused("github-422", api_calls=1)
        self.assertEqual([r["event"] for r in self.ledger()], ["intent", "refused"])
        self.github.calls.clear()
        self.github.code = 302
        self.refused("github-302", api_calls=1)  # not followed: one call only

    def test_a_different_token_is_revoked_and_withheld(self):
        for change, reason in (({"permissions": {"administration": "write"}}, "permissions-differ"),
                               ({"repositories": [{"full_name": "jinwon-int/two"}]}, "repository-differs"),
                               ({"repositories": None}, "repository-differs"),
                               ({"expires_at": "2099-01-01T00:00:00Z"}, "expiry-out-of-range"),
                               ({"expires_at": None}, "expiry-unreadable")):
            with self.subTest(reason=reason):
                self.github.calls.clear()
                self.github.change = change
                self.refused(reason, api_calls=2)
                self.assertEqual(self.github.calls[1][:3], ("DELETE", "/installation/token", f"Bearer {VALUE}"))

    def test_no_record_no_token(self):
        (self.root / "var/lib/ccc-relay/gh-app.jsonl").mkdir(parents=True)
        self.refused("fault-ledger", code=70)

    def test_overrides_are_ignored_over_ssh(self):
        rc, out, _ = self.mint(SSH_CONNECTION="192.0.2.1 5 192.0.2.2 22")
        self.assertNotEqual(rc, 0)
        self.assertFalse(out["ok"])
        self.assertEqual(self.github.calls, [])

    def test_no_scope_can_administer(self):
        sys.path.insert(0, str(HERE))
        self.addCleanup(sys.path.remove, str(HERE))
        import gh_app_mint
        for scope, permissions in gh_app_mint.SCOPES.items():
            allowed = {"actions", "checks", "contents", "issues", "metadata", "pull_requests", "statuses"}
            self.assertLessEqual(set(permissions), allowed, scope)
            self.assertLessEqual({k for k, v in permissions.items() if v != "read"},
                                 {"contents", "issues", "pull_requests"}, scope)


class RunTest(Base):
    def setUp(self):
        super().setUp()
        halves = self.root / "halves"  # the gate wants files nobody else may write
        halves.mkdir()
        for name in ("gh-app-mint.sh", "gh_app_mint.py"):
            shutil.copy(HERE / name, halves / name)
            (halves / name).chmod(0o755)
        self.halves = halves
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "ssh").write_text(
            '#!/usr/bin/env bash\necho "$*" >>"$FAKE_SSH_LOG"\n'
            'while [ "$1" = -o ]; do shift 2; done\nshift 2\n'
            f'CCC_RELAY_GATE_LOG=/dev/null CCC_RELAY_GATE_SCRIPTS_DIR="{halves}" exec bash "{HERE}/ccc-relay-gate.sh" "$@"\n')
        (bin_dir / "ssh").chmod(0o755)
        self.env.update(PATH=f"{bin_dir}:{self.env['PATH']}", FAKE_SSH_LOG=str(self.root / "ssh.log"),
                        GH_TOKEN="long-lived", GITHUB_TOKEN="long-lived", TMPDIR=str(self.root))

    def argv(self, *command, scope="read"):
        return [sys.executable, RUN, "--repo", REPO, "--scope", scope, "--task", "issue-1", "--node", "node1",
                "--", *command]

    def go(self, *command, **kw):
        return subprocess.run(self.argv(*command, **kw), env=self.env, capture_output=True, text=True, timeout=60)

    def test_command_gets_the_token_and_it_is_revoked(self):
        done = self.go("bash", "-c", 'echo "$GH_TOKEN|${GITHUB_TOKEN:-none}|$(ls -A "$GH_CONFIG_DIR")|$GH_CONFIG_DIR"; exit 3')
        self.assertEqual(done.returncode, 3, done.stderr)
        token, other, listing, config_dir = done.stdout.strip().split("|")
        self.assertEqual((token, other, listing), (VALUE, "none", ""))
        self.assertFalse(Path(config_dir).exists())
        self.assertEqual(self.github.methods(), ["POST", "DELETE"])
        self.assertEqual(self.github.calls[1][2], f"Bearer {VALUE}")
        self.assertNotIn(VALUE, done.stderr + (self.root / "ssh.log").read_text())

    def test_git_uses_only_this_token(self):
        subprocess.run(["git", "config", "--global", "credential.helper", "!echo password=long-lived; echo username=me; :"],
                       env=self.env, check=True)
        done = self.go("bash", "-c", "printf 'protocol=https\\nhost=github.com\\n\\n' | git credential fill; "
                                     "git ls-remote --get-url git@github.com:o/r.git; env | grep ^GIT_CONFIG")
        self.assertIn("username=x-access-token\npassword=" + VALUE, done.stdout, done.stderr)
        self.assertIn("https://github.com/o/r.git", done.stdout)
        self.assertNotIn("long-lived", done.stdout)
        self.assertNotIn(VALUE, done.stdout.split("GIT_CONFIG", 1)[1])

    def test_existing_git_config_env_is_kept(self):
        self.env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="user.name", GIT_CONFIG_VALUE_0="keep")
        self.assertEqual(self.go("git", "config", "user.name").stdout.strip(), "keep")

    def test_stop_signal_still_revokes(self):
        child = subprocess.Popen(self.argv("bash", "-c", "echo ready; exec sleep 30"), env=self.env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(child.stdout.readline(), "ready\n")
        child.send_signal(signal.SIGTERM)
        child.communicate(timeout=30)
        self.assertEqual(child.returncode, 128 + signal.SIGTERM)
        self.assertEqual(self.github.methods(), ["POST", "DELETE"])

    def test_missing_command_still_revokes(self):
        self.assertEqual(self.go("no-such-command-here").returncode, 127)
        self.assertEqual(self.github.methods(), ["POST", "DELETE"])

    def test_refusals_never_run_the_command(self):
        mark = self.root / "ran"
        self.conf(CCC_GH_APP="off")
        done = self.go("touch", mark)
        self.assertEqual((done.returncode, "no token: off" in done.stderr), (75, True), done.stderr)
        (self.halves / "gh-app-mint.sh").unlink()
        self.assertEqual(self.go("touch", mark).returncode, 69)
        (self.root / "bin/ssh").write_text("#!/bin/sh\nexit 255\n")
        self.assertEqual(self.go("touch", mark).returncode, 69)
        self.assertFalse(mark.exists())


if __name__ == "__main__":
    unittest.main()
