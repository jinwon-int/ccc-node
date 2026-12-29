#!/usr/bin/env python3
"""Hermetic tests for ccc_fleet_run.py (#3288): a fake ssh and a fake node, no network."""

from __future__ import annotations

import contextlib
import getpass
import io
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import ccc_fleet_run as fleet

# Each alias is one situation; "good" really runs the program it is sent.
FAKE_SSH = """#!/usr/bin/env bash
while [ "$1" != -- ]; do shift; done
echo "$2" >> "$FAKE_LOG"
case "$2" in
  down) echo 'ssh: connect to host down: No route to host' >&2; exit 255 ;;
  slow) exec sleep 30 ;;
  cut) mark="$(grep -o 'ccc-fleet-[0-9a-f]*' | head -1)"; echo "$mark someone"; echo half; exit 255 ;;
  *) exec bash -s ;;
esac
"""
RESOLVER = """import sys
print({"user": %r, "home": %r}[sys.argv[2]])
"""


class FleetRunTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bridge_home = self.root / "bridge-home"
        (self.bridge_home / ".claude").mkdir(parents=True)
        (self.bridge_home / ".claude" / "sha").write_text("new\n")
        self.checkout = self.root / "ccc-node"
        (self.checkout / "bridge/core").mkdir(parents=True)
        self.account(getpass.getuser(), str(self.bridge_home))
        ssh = self.root / "ssh"
        ssh.write_text(FAKE_SSH)
        ssh.chmod(ssh.stat().st_mode | stat.S_IXUSR)
        self.log = self.root / "log"
        self.log.touch()
        for patch in (
            mock.patch.object(fleet, "SSH", str(ssh)),
            mock.patch.object(fleet, "PROGRAM", fleet.PROGRAM.replace("/opt/ccc-node", str(self.checkout))),
            mock.patch.dict(os.environ, {"FAKE_LOG": str(self.log), "CCC_FLEET_SSH_NODES": str(self.root / "nodes")}),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def account(self, user: str, home: str) -> None:
        (self.checkout / "bridge/core/bridge_account.py").write_text(RESOLVER % (user, home))

    def call(self, script: str, *argv: str) -> tuple[int, str]:
        path = self.root / "check.sh"
        path.write_text(script)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = fleet.main([*argv, str(path)])
        return code, out.getvalue()

    def test_runs_in_the_bridge_home_not_the_ssh_home(self) -> None:
        code, out = self.call('echo "$NODE $(cat "$CLAUDE_HOME/sha") $HOME $CCC_REPO"', "--nodes", "good,also")
        self.assertEqual(code, 0)
        self.assertIn(f"good new {self.bridge_home} {self.checkout}", out)
        self.assertIn("also new", out)
        self.assertIn("== 성공 2/2", out)

    def test_an_unreachable_node_is_not_reported_as_fine(self) -> None:
        code, out = self.call("echo fine", "--nodes", "good,down")
        self.assertEqual(code, 1)
        self.assertIn("## down [연결 실패]", out)
        self.assertIn("No route to host", out)
        self.assertIn("== 성공 1/2 · 확인 못 함: down(연결 실패)", out)

    def test_a_failing_check_keeps_its_code_even_255(self) -> None:
        for number in (3, 255):
            code, out = self.call(f"echo seen; exit {number}", "--nodes", "good")
            self.assertEqual(code, 1)
            self.assertIn(f"[실패 rc={number}]", out)
            self.assertIn("seen", out)

    def test_a_dropped_connection_is_not_a_result(self) -> None:
        _, out = self.call("echo x", "--nodes", "cut")
        self.assertIn("## cut [실패: 결과를 받기 전에 끊김] 계정 someone", out)

    def test_timeouts_on_the_node_and_of_the_connection(self) -> None:
        _, out = self.call("echo begun; sleep 20", "--nodes", "good", "--timeout", "1")
        self.assertIn("## good [시간 초과]", out)
        self.assertIn("begun", out)
        with mock.patch.object(fleet, "CONNECT_TIMEOUT", -8):
            _, out = self.call("echo x", "--nodes", "slow", "--timeout", "1")
        self.assertIn("## slow [시간 초과]", out)

    def test_no_bridge_account_runs_nothing(self) -> None:
        self.account("", "")
        _, out = self.call(f"touch {self.root}/ran", "--nodes", "good")
        self.assertIn("돌고 있는 브리지가 없거나 여럿", out)
        self.assertFalse((self.root / "ran").exists())

    @unittest.skipIf(os.geteuid() == 0, "root may switch accounts")
    def test_another_account_without_root_runs_nothing(self) -> None:
        self.account("somebody-else", str(self.bridge_home))
        _, out = self.call(f"touch {self.root}/ran", "--nodes", "good")
        self.assertIn("브리지 계정으로 바꿀 권한 없음", out)
        self.assertFalse((self.root / "ran").exists())

    def test_own_node_needs_no_ssh(self) -> None:
        code, _ = self.call("echo x", "--nodes", "me", "--self", "me")
        self.assertEqual((code, self.log.read_text()), (0, ""))

    def test_node_table_and_its_absence(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as raised:
            self.call("echo x")
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("pass --nodes", err.getvalue())
        (self.root / "nodes").write_text("# name port user\none 22 root\n\ntwo 22 root 192.0.2.1 # x\n")
        code, out = self.call("echo x", "--self", "none")
        self.assertEqual((code, sorted(self.log.read_text().split())), (0, ["one", "two"]))
        self.assertIn("== 성공 2/2", out)

    def test_rejects_names_that_could_be_options(self) -> None:
        for names in ("-oProxyCommand=x", "a b", "a;b"):
            with self.subTest(names=names), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.call("echo x", "--nodes", names)
        self.assertEqual(self.log.read_text(), "")

    def test_long_output_says_it_was_cut(self) -> None:
        _, out = self.call("head -c 30000 /dev/zero | tr '\\0' x", "--nodes", "good")
        self.assertIn("10000자를 잘랐음", out)
        self.assertIn("## good [성공]", out)  # no final newline in the output either

    def test_errors_of_a_successful_check_stay_visible(self) -> None:
        code, out = self.call("cat /nope; true", "--nodes", "good")
        self.assertEqual(code, 0)
        self.assertIn("[stderr, 성공]", out)


if __name__ == "__main__":
    unittest.main()
