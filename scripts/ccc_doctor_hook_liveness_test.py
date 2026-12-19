#!/usr/bin/env python3
"""#3061: doctor rows for silent hook failures — bridge settings chain + hook liveness.

If these tests fail, a bridge that drops settings hooks may go unseen.
"""

from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ccc_doctor import Doctor  # noqa: E402

SETTINGS = {
    "hooks": {
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "bash /h/redact.sh"},
                                        {"type": "command", "command": "bash /h/skill-router.sh"}]}],
        "PostToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "bash /h/audit.sh"}]}],
        "SessionStart": [{"hooks": [{"type": "command", "command": "bash /h/load-memory.sh"}]}],
    }
}


def environ(**values: str) -> bytes:
    return b"\0".join(f"{k}={v}".encode() for k, v in values.items()) + b"\0"


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "repo"
        (self.repo / "bridge").mkdir(parents=True)
        self.claude = self.tmp / ".claude"
        self.claude.mkdir()
        (self.claude / "settings.json").write_text(json.dumps(SETTINGS))
        self.doctor = Doctor(self.repo, self.claude, "settings")
        self._env = patch.dict("os.environ", {"CCC_STATE_DIR": ""}, clear=False)
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def rows(self, item: str):
        return [r for r in self.doctor.rows if r.item == item]


class SettingsChainTest(Base):
    def test_dropped_reasons_mirror_runtime_options(self) -> None:
        drop = Doctor.settings_chain_dropped
        self.assertEqual(drop({"CCC_BRIDGE_EXECUTION_PROFILE": "owner-operator"}), [])
        self.assertEqual(drop({"CCC_BRIDGE_EXECUTION_PROFILE": "owner-operator",
                               "CCC_BRIDGE_CLAUDE_UNRESTRICTED": "false",
                               "CCC_BRIDGE_MEMORY_MODE": "curated"}), [])
        self.assertEqual(drop({"CCC_BRIDGE_EXECUTION_PROFILE": "owner-operator",
                               "CCC_BRIDGE_CLAUDE_UNRESTRICTED": "TRUE"}),
                         ["CCC_BRIDGE_CLAUDE_UNRESTRICTED=true"])
        self.assertEqual(drop({"CCC_BRIDGE_EXECUTION_PROFILE": "owner-operator",
                               "CCC_BRIDGE_MEMORY_MODE": "audience-scoped"}),
                         ["CCC_BRIDGE_MEMORY_MODE=audience-scoped"])
        self.assertEqual(drop({}), ["execution_profile=strict-project"])  # bridge default

    def test_process_env_wins_then_named_env_file_then_bridge_env(self) -> None:
        (self.repo / "bridge" / ".env").write_text("CCC_BRIDGE_EXECUTION_PROFILE=owner-operator\n")
        named = self.tmp / "named.env"
        named.write_text("CCC_BRIDGE_CLAUDE_UNRESTRICTED=true\n")
        got = self.doctor._resolve_bridge_settings({"CCC_BOT_ENV_FILE": str(named)}, str(self.tmp))
        self.assertEqual(got["CCC_BRIDGE_EXECUTION_PROFILE"], "owner-operator")
        self.assertEqual(got["CCC_BRIDGE_CLAUDE_UNRESTRICTED"], "true")
        got = self.doctor._resolve_bridge_settings(
            {"CCC_BOT_ENV_FILE": str(named), "CCC_BRIDGE_CLAUDE_UNRESTRICTED": "false"}, str(self.tmp))
        self.assertEqual(got["CCC_BRIDGE_CLAUDE_UNRESTRICTED"], "false")  # run-script env -i wins

    def _bridge(self, env: bytes) -> None:
        self.doctor.hande_bridge_processes = lambda: ([("4242", str(self.tmp))], [])  # type: ignore[method-assign]
        self.doctor._proc_environ = lambda pid: env  # type: ignore[method-assign]

    def test_unrestricted_bridge_warns_and_names_lost_hooks(self) -> None:
        self._bridge(environ(CCC_BRIDGE_EXECUTION_PROFILE="owner-operator", CCC_BRIDGE_CLAUDE_UNRESTRICTED="true"))
        self.doctor.check_bridge_settings_chain()
        [row] = self.rows("bridge settings chain")
        self.assertEqual(row.klass, "경고")
        self.assertIn("CCC_BRIDGE_CLAUDE_UNRESTRICTED=true", row.status)
        for name in ("redact.sh", "skill-router.sh", "audit.sh"):
            self.assertIn(name, row.status)
        self.assertNotIn("load-memory.sh", row.status)  # SessionStart is injected by the bridge

    def test_acknowledged_setup_is_normal(self) -> None:
        self._bridge(environ(CCC_BRIDGE_EXECUTION_PROFILE="owner-operator", CCC_BRIDGE_CLAUDE_UNRESTRICTED="true"))
        ack = self.claude / "state" / "doctor" / "bridge-settings-chain.ack"
        ack.parent.mkdir(parents=True)
        ack.write_text("# why\nCodex parity on purpose (owner 2026-12-07)\n")
        self.doctor.check_bridge_settings_chain()
        [row] = self.rows("bridge settings chain")
        self.assertEqual(row.klass, "정상")
        self.assertIn("acknowledged", row.status)

    def test_non_claude_provider_is_not_applicable(self) -> None:
        # A danso main session never opens a Claude session, so audience-scoped memory
        # dropping setting_sources is not a lost hook (a fleet DRIFT false positive).
        self._bridge(environ(CCC_BRIDGE_EXECUTION_PROFILE="owner-operator", CCC_BRIDGE_MEMORY_MODE="audience-scoped",
                             CCC_AGENT_PROVIDER="danso"))
        self.doctor.check_bridge_settings_chain()
        [row] = self.rows("bridge settings chain")
        self.assertEqual(row.klass, "정상")
        self.assertIn("not applicable", row.status)
        self.assertIn("provider=danso", row.status)
        self.assertNotIn("redact.sh", row.status)

    def test_provider_from_env_file_and_explicit_claude(self) -> None:
        (self.repo / "bridge" / ".env").write_text("CCC_AGENT_PROVIDER=codex\n")
        self._bridge(environ(CCC_BRIDGE_EXECUTION_PROFILE="owner-operator", CCC_BRIDGE_CLAUDE_UNRESTRICTED="true"))
        self.doctor.check_bridge_settings_chain()
        [row] = self.rows("bridge settings chain")
        self.assertEqual((row.klass, "provider=codex" in row.status), ("정상", True))
        # The process environment wins: switched back to claude, the dropped chain warns again.
        self.doctor.rows.clear()
        self._bridge(environ(CCC_BRIDGE_EXECUTION_PROFILE="owner-operator", CCC_BRIDGE_CLAUDE_UNRESTRICTED="true",
                             CCC_AGENT_PROVIDER="Claude"))
        self.doctor.check_bridge_settings_chain()
        [row] = self.rows("bridge settings chain")
        self.assertEqual(row.klass, "경고")
        self.assertIn("CCC_BRIDGE_CLAUDE_UNRESTRICTED=true", row.status)

    def test_mixed_bridges_report_both(self) -> None:
        envs = {"1": environ(CCC_BRIDGE_EXECUTION_PROFILE="owner-operator", CCC_AGENT_PROVIDER="danso",
                             CCC_BRIDGE_MEMORY_MODE="audience-scoped"),
                "2": environ(CCC_BRIDGE_EXECUTION_PROFILE="owner-operator")}
        self.doctor.hande_bridge_processes = lambda: ([("1", str(self.tmp)), ("2", str(self.tmp))], [])  # type: ignore[method-assign]
        self.doctor._proc_environ = lambda pid: envs[pid]  # type: ignore[method-assign]
        self.doctor.check_bridge_settings_chain()
        [row] = self.rows("bridge settings chain")
        self.assertEqual(row.klass, "정상")
        self.assertIn("settings chain loaded (PID: 2)", row.status)
        self.assertIn("PID 1: provider=danso", row.status)

    def test_loaded_chain_and_no_bridge(self) -> None:
        self._bridge(environ(CCC_BRIDGE_EXECUTION_PROFILE="owner-operator", CCC_BRIDGE_CLAUDE_UNRESTRICTED="false"))
        self.doctor.check_bridge_settings_chain()
        self.assertEqual(self.rows("bridge settings chain")[0].klass, "정상")
        self.doctor.rows.clear()
        self.doctor.hande_bridge_processes = lambda: ([], [])  # type: ignore[method-assign]
        self.doctor.check_bridge_settings_chain()
        self.assertEqual(self.rows("bridge settings chain"), [])


class HookLivenessTest(Base):
    def _ts(self, ago_s: float = 60) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - ago_s))

    def _transcript(self, name: str, entrypoint: str, prompts: int) -> None:
        d = self.claude / "projects" / "-home"
        d.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"type": "system", "entrypoint": entrypoint}, separators=(",", ":"))]
        for i in range(prompts):
            lines.append(json.dumps({"type": "user", "timestamp": self._ts(60 + i),
                                     "message": {"role": "user", "content": f"owner prompt {i}"}},
                                    separators=(",", ":")))
        lines.append(json.dumps({"type": "user", "timestamp": self._ts(),
                                 "message": {"content": "<system-reminder>x</system-reminder>"}},
                                separators=(",", ":")))
        (d / name).write_text("\n".join(lines) + "\n")

    def _router(self, *rows: dict) -> None:
        d = self.claude / "state" / "skill-router"
        d.mkdir(parents=True, exist_ok=True)
        (d / "skips.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

    def test_attended_prompts_without_router_trace_warn(self) -> None:
        self._transcript("a.jsonl", "sdk-py", 6)
        self._router({"reason": "unattended", "ts": self._ts(30)})
        self.doctor.check_hook_liveness()
        [row] = self.rows("hook liveness")
        self.assertEqual(row.klass, "경고")
        self.assertIn("attended prompts 24h=6", row.status)

    def test_router_trace_is_normal(self) -> None:
        self._transcript("a.jsonl", "sdk-py", 6)
        self._router({"reason": "no-candidates", "ts": self._ts(30)})
        self.doctor.check_hook_liveness()
        self.assertEqual(self.rows("hook liveness")[0].klass, "정상")

    def test_unattended_transcripts_and_few_prompts_are_not_judged(self) -> None:
        self._transcript("cli.jsonl", "sdk-cli", 20)
        self._transcript("py.jsonl", "sdk-py", 3)
        self.doctor.check_hook_liveness()
        [row] = self.rows("hook liveness")
        self.assertEqual(row.klass, "정상")
        self.assertIn("attended prompts 24h=3", row.status)

    def test_no_router_hook_no_row(self) -> None:
        (self.claude / "settings.json").write_text(json.dumps({"hooks": {}}))
        self._transcript("a.jsonl", "sdk-py", 6)
        self.doctor.check_hook_liveness()
        self.assertEqual(self.rows("hook liveness"), [])


if __name__ == "__main__":
    unittest.main()
