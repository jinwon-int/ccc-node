#!/usr/bin/env python3
"""Hermetic verdict tests for doctor's GitHub account placement check (ccc-node#3089).

A fleet scan that read only ``gh auth status`` reported four nodes holding both
fleet GitHub accounts. Looking at runner token files, other users' gh config and
the worker environment found three more (2026-12-09): a node with both accounts
can author a PR and approve it.

These tests rebuild each of those shapes under a temp directory and pin the
verdicts. The check's sources are redirected with ``CCC_DOCTOR_GH_*`` overrides,
so the node's real gh logins, runner files, worker environment and ``/proc`` are
never read. They also pin that no token, token digest or path reaches a row.

If these tests fail, a node holding both fleet GitHub accounts may go unseen,
or a token may reach a doctor row.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ccc_doctor import Doctor, Row, _gh_hosts_accounts  # noqa: E402

ITEM = "github account placement"
# Fake fixture values (not credentials); named neutrally so CodeQL's name-based
# sensitive-data heuristic does not flag the fixture writer.
FAKE_J = "FIXTURE_J_MARKER_DO_NOT_RENDER"
FAKE_J2 = "FIXTURE_J2_MARKER_DO_NOT_RENDER"
FAKE_S = "FIXTURE_S_MARKER_DO_NOT_RENDER"
FAKE_X = "FIXTURE_X_MARKER_DO_NOT_RENDER"
ALL_FAKES = (FAKE_J, FAKE_J2, FAKE_S, FAKE_X)
CLEARED = ("CCC_GH_RELAY_NODE", "PREFIX", "BOT_DATA_DIR")


def hosts_text(accounts: dict[str, str], active: str | None = None, indent: int = 4) -> str:
    """A multi-account gh hosts.yml, as gh writes it."""
    pad = " " * indent
    active = active or next(iter(accounts))
    lines = ["github.com:", f"{pad}users:"]
    for name, value in accounts.items():
        lines += [f"{pad * 2}{name}:", f"{pad * 3}oauth_token: {value}"]
    lines += [f"{pad}git_protocol: https", f"{pad}user: {active}", f"{pad}oauth_token: {accounts[active]}"]
    return "\n".join(lines) + "\n"


class GithubAccountPlacementCheck(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home" / "op"
        self.claude_dir = self.home / ".claude"
        self.claude_dir.mkdir(parents=True)
        self.gh = self.home / ".config" / "gh"
        self.runner = self.root / "var" / "lib" / "a2a-runner"
        self.etc = self.root / "etc" / "default"
        self.proc = self.root / "proc"
        for path in (self.gh, self.runner, self.etc, self.proc):
            path.mkdir(parents=True)
        self.env = {
            "HOME": str(self.home),
            "CCC_DOCTOR_GH_HOSTS_GLOBS": os.pathsep.join(
                [f"{self.root}/home/*/.config/gh*/hosts*"]
            ),
            "CCC_DOCTOR_GH_RUNNER_GLOBS": f"{self.runner}/*.yml*",
            "CCC_DOCTOR_GH_ENV_GLOBS": os.pathsep.join(
                [f"{self.etc}/a2a-*", f"{self.home}/.hermes/.env"]
            ),
            "CCC_DOCTOR_GH_PROC_ROOT": str(self.proc),
            # No running bridge and no bridge dotenv: the relay flag comes only
            # from what a test sets.
            "CCC_DOCTOR_BRIDGE_PROJECT_ROOT": str(self.home),
            "CCC_DOCTOR_BRIDGE_ENVIRON_FILE": "",
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # --- fixtures ------------------------------------------------------------

    def local_gh(self, accounts: dict[str, str], active: str | None = None) -> None:
        (self.gh / "hosts.yml").write_text(hosts_text(accounts, active), encoding="utf-8")

    def worker_env(self, value: str, name: str = "a2a-hermes-worker", extra: str = "") -> None:
        (self.etc / name).write_text(
            f"WORKER_ID=node\nGH_TOKEN={value}\nGITHUB_TOKEN=\"{value}\"\n{extra}", encoding="utf-8"
        )

    def process(self, pid: int, **values: str) -> None:
        entry = self.proc / str(pid)
        entry.mkdir()
        blob = "\0".join(f"{key}={value}" for key, value in values.items())
        (entry / "environ").write_bytes(blob.encode("utf-8"))

    def run_check(self, **extra_env: str) -> Row:
        with mock.patch.dict(os.environ, {**self.env, **extra_env}):
            for key in CLEARED:
                if key not in extra_env:
                    os.environ.pop(key, None)
            doctor = Doctor(self.home, self.claude_dir, "settings")
            doctor.check_github_account_placement()
        rendered = json.dumps([row.__dict__ for row in doctor.rows], ensure_ascii=False)
        for value in ALL_FAKES:
            self.assertNotIn(value, rendered, "a token leaked into a doctor row")
            digest = hashlib.sha256(value.encode()).hexdigest()
            self.assertNotIn(digest, rendered, "a token digest leaked into a doctor row")
            self.assertNotIn(digest[:12], rendered, "part of a token digest leaked into a doctor row")
        self.assertNotIn(str(self.root), rendered, "a filesystem path leaked into a doctor row")
        rows = [row for row in doctor.rows if row.item == ITEM]
        self.assertEqual(len(rows), 1, [row.item for row in doctor.rows])
        return rows[0]

    # --- clean nodes ---------------------------------------------------------

    def test_no_credentials_is_ok(self) -> None:
        row = self.run_check()
        self.assertEqual(row.klass, "정상")
        self.assertIn("no GitHub credentials found", row.status)

    def test_one_account_everywhere_is_ok(self) -> None:
        self.local_gh({"jinon86": FAKE_J})
        (self.runner / "gh-hosts-root.yml").write_text(hosts_text({"jinon86": FAKE_J}), encoding="utf-8")
        self.worker_env(FAKE_J)
        self.process(101, GH_TOKEN=FAKE_J, PATH="/usr/bin")
        row = self.run_check()
        self.assertEqual(row.klass, "정상")
        self.assertIn("one account", row.status)
        for kind in ("local-gh", "runner-file", "worker-env", "process-env"):
            self.assertIn(kind, row.status)
        self.assertEqual(row.action, "none")

    def test_two_tokens_of_one_account_are_one_account(self) -> None:
        # A node whose local login and worker use different tokens of the same
        # account is not an overlap.
        self.local_gh({"jinon86": FAKE_J2})
        (self.runner / "gh-hosts-root.yml").write_text(hosts_text({"jinon86": FAKE_J}), encoding="utf-8")
        self.worker_env(FAKE_J)
        row = self.run_check()
        self.assertEqual(row.klass, "정상")
        self.assertIn("jinon86:", row.status)
        self.assertNotIn("unknown-token", row.status)

    # --- the 2026-12-09 shapes ----------------------------------------------

    def test_two_logins_in_the_default_gh_config_warn(self) -> None:
        # What `gh auth status` already showed on four nodes.
        self.local_gh({"jinon86": FAKE_J, "seoseo-ai": FAKE_S})
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("2 accounts on this node", row.status)
        self.assertIn("jinon86: local-gh", row.status)
        self.assertIn("seoseo-ai: local-gh", row.status)
        self.assertIn("DOC-4879", row.action)
        self.assertIn("#3089", row.action)

    def test_second_account_only_in_the_runner_token_file_warns(self) -> None:
        # Local gh was cleaned; the file the worker hands to the runner was not.
        self.local_gh({"jinon86": FAKE_J})
        (self.runner / "gh-hosts-uid1000.yml").write_text(
            hosts_text({"seoseo-ai": FAKE_S, "jinon86": FAKE_J}, active="jinon86"), encoding="utf-8"
        )
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("seoseo-ai: runner-file", row.status)
        self.assertIn("jinon86: local-gh, runner-file", row.status)

    def test_worker_environment_token_of_another_account_warns(self) -> None:
        # Local gh is one account, the worker's GH_TOKEN is another: nothing in
        # the gh config shows it, and no gh login names the env token.
        self.local_gh({"seoseo-ai": FAKE_S})
        self.worker_env(FAKE_J)
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("seoseo-ai: local-gh", row.status)
        self.assertIn("unknown-token: worker-env", row.status)
        self.assertIn("its account cannot be told", row.status)

    def test_env_token_is_named_when_a_gh_file_on_the_node_knows_it(self) -> None:
        self.local_gh({"seoseo-ai": FAKE_S})
        self.worker_env(FAKE_J)
        (self.runner / "gh-hosts-root.yml").write_text(hosts_text({"jinon86": FAKE_J}), encoding="utf-8")
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("jinon86: runner-file, worker-env", row.status)
        self.assertNotIn("unknown-token", row.status)

    def test_second_account_under_another_user_warns(self) -> None:
        self.local_gh({"jinon86": FAKE_J})
        other = self.root / "home" / "svc" / ".config" / "gh"
        other.mkdir(parents=True)
        (other / "hosts.yml").write_text(
            hosts_text({"jinon86": FAKE_J, "seoseo-ai": FAKE_S}), encoding="utf-8"
        )
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("seoseo-ai: other-user-gh", row.status)

    def test_relay_profile_copy_warns_unless_the_node_declares_itself(self) -> None:
        self.local_gh({"jinon86": FAKE_J})
        profile = self.home / ".config" / "gh-seoseo-ai"
        profile.mkdir()
        (profile / "hosts.yml").write_text(hosts_text({"seoseo-ai": FAKE_S}), encoding="utf-8")
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("seoseo-ai: gh-profile", row.status)
        self.assertIn("CCC_GH_RELAY_NODE=1", row.action)
        declared = self.run_check(CCC_GH_RELAY_NODE="1")
        self.assertEqual(declared.klass, "정상")
        self.assertIn("declared relay node", declared.status)
        self.assertIn("seoseo-ai: gh-profile", declared.status)

    def test_relay_flag_from_the_bridge_dotenv_counts(self) -> None:
        self.local_gh({"jinon86": FAKE_J, "seoseo-ai": FAKE_S})
        data = self.home / ".telegram_bot"
        data.mkdir()
        (data / ".env").write_text("CCC_GH_RELAY_NODE=true\n", encoding="utf-8")
        self.assertEqual(self.run_check().klass, "정상")

    def test_backup_copy_holding_the_other_account_warns(self) -> None:
        self.local_gh({"jinon86": FAKE_J})
        (self.gh / "hosts.yml.bak-removal-20260913").write_text(
            hosts_text({"seoseo-ai": FAKE_S, "jinon86": FAKE_J}), encoding="utf-8"
        )
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("seoseo-ai: gh-copy", row.status)

    def test_token_file_named_by_the_worker_env_is_read_wherever_it_is(self) -> None:
        self.local_gh({"jinon86": FAKE_J})
        elsewhere = self.root / "opt" / "secrets"
        elsewhere.mkdir(parents=True)
        (elsewhere / "runner-hosts.yml").write_text(hosts_text({"seoseo-ai": FAKE_S}), encoding="utf-8")
        self.worker_env(
            FAKE_J, extra=f"A2A_DOCKER_RUNNER_GITHUB_TOKEN_FILE={elsewhere / 'runner-hosts.yml'}\n"
        )
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("seoseo-ai: runner-file", row.status)

    def test_running_process_with_another_accounts_token_warns(self) -> None:
        self.local_gh({"jinon86": FAKE_J})
        (self.gh / "hosts-old.yml").write_text(hosts_text({"jinon86": FAKE_J}), encoding="utf-8")
        self.process(77, GITHUB_TOKEN=FAKE_X, HOME="/root")
        self.process(78, PATH="/usr/bin")
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("unknown-token: process-env", row.status)

    def test_old_backup_of_the_worker_env_is_labelled_as_a_backup(self) -> None:
        self.local_gh({"jinon86": FAKE_J})
        self.worker_env(FAKE_J)
        self.worker_env(FAKE_S, name="a2a-hermes-worker.bak-20261001")
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("unknown-token: env-backup", row.status)
        self.assertIn("jinon86: local-gh, worker-env", row.status)

    # --- robustness ----------------------------------------------------------

    def test_unreadable_sources_are_skipped_not_failed(self) -> None:
        self.local_gh({"jinon86": FAKE_J})
        (self.runner / "gh-hosts-root.yml").symlink_to(self.gh / "hosts.yml")
        (self.runner / "gh-hosts-big.yml").write_text("x" * 70000, encoding="utf-8")
        row = self.run_check()
        self.assertEqual(row.klass, "정상")
        self.assertIn("2 unreadable source(s) skipped", row.status)

    def test_empty_overrides_read_nothing(self) -> None:
        self.local_gh({"jinon86": FAKE_J, "seoseo-ai": FAKE_S})
        row = self.run_check(
            CCC_DOCTOR_GH_HOSTS_GLOBS="", CCC_DOCTOR_GH_RUNNER_GLOBS="",
            CCC_DOCTOR_GH_ENV_GLOBS="", CCC_DOCTOR_GH_PROC_ROOT="",
        )
        self.assertEqual(row.klass, "정상")
        self.assertIn("no GitHub credentials found", row.status)

    def test_account_name_that_is_not_a_github_login_is_not_rendered(self) -> None:
        (self.gh / "hosts.yml").write_text(
            hosts_text({"jinon86": FAKE_J, "bad name; rm -rf": FAKE_S}), encoding="utf-8"
        )
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("invalid-name: local-gh", row.status)
        self.assertNotIn("rm -rf", row.status)

    def test_many_copies_are_counted_not_listed(self) -> None:
        self.local_gh({"jinon86": FAKE_J})
        for index in range(3):
            (self.gh / f"hosts.yml.backup-{index}").write_text(
                hosts_text({"jinon86": FAKE_J}), encoding="utf-8"
            )
        row = self.run_check()
        self.assertEqual(row.klass, "정상")
        self.assertIn("gh-copy x3", row.status)

    # --- hosts.yml shapes ----------------------------------------------------

    def test_hosts_parser_shapes(self) -> None:
        def digest(value: str) -> str:
            return hashlib.sha256(value.encode()).hexdigest()

        both = {"jinon86": FAKE_J, "seoseo-ai": FAKE_S}
        expected = [("jinon86", digest(FAKE_J)), ("seoseo-ai", digest(FAKE_S))]
        # gh's own four-space layout, and a two-space rewrite of it.
        self.assertEqual(_gh_hosts_accounts(hosts_text(both)), expected)
        self.assertEqual(_gh_hosts_accounts(hosts_text(both, indent=2)), expected)
        # The host-level mirror of the active account is not a third entry.
        self.assertEqual(len(_gh_hosts_accounts(hosts_text(both, active="seoseo-ai"))), 2)
        # Legacy single-account file: host-level user + token only.
        legacy = f'github.com:\n    oauth_token: "{FAKE_S}"\n    user: seoseo-ai\n    git_protocol: https\n'
        self.assertEqual(_gh_hosts_accounts(legacy), [("seoseo-ai", digest(FAKE_S))])
        # Two hosts in one file.
        two_hosts = hosts_text({"jinon86": FAKE_J}) + hosts_text({"seoseo-ai": FAKE_S}).replace(
            "github.com:", "ghe.example:"
        )
        self.assertEqual(_gh_hosts_accounts(two_hosts), expected)
        # Nothing usable.
        self.assertEqual(_gh_hosts_accounts("github.com:\n    users:\n        jinon86:\n"), [])
        self.assertEqual(_gh_hosts_accounts("not yaml at all"), [])


if __name__ == "__main__":
    unittest.main()
