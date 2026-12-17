#!/usr/bin/env python3
"""Hermetic verdict tests for doctor's Claude web MCP check (ccc-node#3015).

Nodes whose main session moved from Codex/Piri to Claude kept their web tools
in ``~/.codex/config.toml`` only. Neither user-scope registration
(claude/mcp-setup.sh) nor the bridge's curated web mode was set, so the
web-reader agent stopped without tools on five nodes (2026-12-02).

These tests pin the verdicts against a temp home: a fixture ``.claude.json``,
an optional bridge data-dir ``.env``, and a pinned bridge process environment
(``CCC_DOCTOR_BRIDGE_ENVIRON_FILE``). The node's real bridge, Claude config and
MCP servers are never touched, and no credential value ever reaches a row.

If these tests fail, a Claude node without web MCP may leave web-reader
silently toolless.
"""

from __future__ import annotations

import inspect
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ccc_doctor import Doctor, Row  # noqa: E402

ITEM = "claude web MCP"
# Fake fixture value (not a credential); named neutrally for CodeQL.
FAKE_K = "fc-FIXTURE_MARKER_DO_NOT_RENDER"
WEB_READER = (
    "---\n"
    "name: web-reader\n"
    "tools: mcp__firecrawl__firecrawl_search, mcp__firecrawl__firecrawl_scrape, "
    "mcp__searxng__searxng_web_search, mcp__searxng__web_url_read, "
    "mcp__context7__resolve-library-id, mcp__context7__query-docs, WebSearch, WebFetch\n"
    "---\nbody mentions mcp__other__tool which is not in tools:\n"
)
CLEARED = ("CCC_AGENT_PROVIDER", "CCC_BRIDGE_WEB_MCP_MODE", "CLAUDE_CONFIG_DIR", "BOT_DATA_DIR")


class ClaudeWebMcpCheck(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.claude_dir = self.home / ".claude"
        (self.claude_dir / "agents").mkdir(parents=True)
        (self.claude_dir / "agents" / "web-reader.md").write_text(WEB_READER, encoding="utf-8")
        self.environ_file = self.home / "bridge.environ"
        self.environ_file.write_text("", encoding="utf-8")
        self.env = {
            "CCC_DOCTOR_BRIDGE_PROJECT_ROOT": str(self.home),
            # Empty override = no bridge running; tests that need one write it.
            "CCC_DOCTOR_BRIDGE_ENVIRON_FILE": "",
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # --- fixtures ------------------------------------------------------------

    def user_servers(self, *names: str, path: Path | None = None) -> None:
        servers: dict[str, object] = {}
        for name in names:
            entry: dict[str, object] = {"type": "stdio", "command": "node", "args": [f"/x/{name}.js"]}
            if name == "firecrawl":
                entry["env"] = {"FIRECRAWL_API_KEY": FAKE_K}
            servers[name] = entry
        target = path or (self.home / ".claude.json")
        target.write_text(json.dumps({"mcpServers": servers, "projects": {}}), encoding="utf-8")

    def bridge_file(self, **values: str) -> None:
        data = self.home / ".telegram_bot"
        data.mkdir(exist_ok=True)
        lines = [f"{k}={v}" for k, v in values.items()]
        lines.append(f"CCC_BRIDGE_FIRECRAWL_API_KEY={FAKE_K}")
        (data / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def bridge_process(self, **values: str) -> None:
        entries = [f"{k}={v}" for k, v in values.items()] + [f"CCC_BRIDGE_FIRECRAWL_API_KEY={FAKE_K}"]
        self.environ_file.write_text("\0".join(entries), encoding="utf-8")
        self.env["CCC_DOCTOR_BRIDGE_ENVIRON_FILE"] = str(self.environ_file)

    def run_check(self, **extra_env: str) -> Row:
        with mock.patch.dict(os.environ, {**self.env, **extra_env}):
            for key in CLEARED:
                if key not in extra_env:
                    os.environ.pop(key, None)
            doctor = Doctor(self.home, self.claude_dir, "settings")
            doctor.check_claude_web_mcp()
        rendered = json.dumps([row.__dict__ for row in doctor.rows], ensure_ascii=False)
        self.assertNotIn("MARKER_DO_NOT_RENDER", rendered, "a credential leaked into a doctor row")
        self.assertNotIn("/x/", rendered, "a launch path leaked into a doctor row")
        rows = [row for row in doctor.rows if row.item == ITEM]
        self.assertEqual(len(rows), 1, [r.item for r in doctor.rows])
        return rows[0]

    # --- the #3015 incident shapes -------------------------------------------

    def test_nothing_registered_and_bridge_mode_off_warns(self) -> None:
        # Ex-Codex node shape: only family servers at user scope, mode unset.
        self.user_servers("family-ops", "family-skills")
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("missing context7, firecrawl, searxng", row.status)
        self.assertIn("bridge web mode: off", row.status)
        self.assertIn("present: none", row.status)
        self.assertIn("#3015", row.action)

    def test_only_searxng_registered_warns_for_the_rest(self) -> None:
        # Ex-Codex/Piri node shape with a hand-registered SearXNG only.
        self.user_servers("family-ops", "searxng")
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("missing context7, firecrawl", row.status)
        self.assertIn("searxng(user)", row.status)

    def test_bridge_mode_covers_firecrawl_and_searxng_but_not_context7(self) -> None:
        # Early-Claude node shape: curated bridge mode in the project .env, user scope empty.
        self.user_servers("family-ops")
        self.bridge_file(CCC_BRIDGE_WEB_MCP_MODE="searxng-firecrawl")
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("missing context7", row.status)
        self.assertNotIn("missing context7, firecrawl", row.status)
        self.assertIn("firecrawl(bridge)", row.status)
        self.assertIn("searxng(bridge)", row.status)

    # --- healthy shapes ------------------------------------------------------

    def test_all_user_scope_is_ok(self) -> None:
        self.user_servers("context7", "firecrawl", "searxng", "family-ops")
        row = self.run_check()
        self.assertEqual(row.klass, "정상")
        self.assertIn("context7(user) firecrawl(user) searxng(user)", row.status)

    def test_live_bridge_process_mode_counts(self) -> None:
        self.user_servers("context7")
        self.bridge_process(CCC_BRIDGE_WEB_MCP_MODE="searxng-firecrawl")
        row = self.run_check()
        self.assertEqual(row.klass, "정상")
        self.assertIn("firecrawl(bridge)", row.status)
        self.assertIn("bridge web mode: searxng-firecrawl", row.status)

    def test_user_and_bridge_both_listed(self) -> None:
        self.user_servers("context7", "firecrawl", "searxng")
        self.bridge_file(CCC_BRIDGE_WEB_MCP_MODE="searxng-firecrawl")
        row = self.run_check()
        self.assertEqual(row.klass, "정상")
        self.assertIn("firecrawl(user+bridge)", row.status)

    def test_redirected_bot_data_dir_still_reads_the_project_env(self) -> None:
        # Hande-bridge node shape: the bridge runs with BOT_DATA_DIR=~/.ccc-hande,
        # but Config.load reads <PROJECT_ROOT>/.telegram_bot/.env regardless.
        self.user_servers("context7")
        self.bridge_file(CCC_BRIDGE_WEB_MCP_MODE="searxng-firecrawl")
        self.bridge_process(BOT_DATA_DIR=str(self.home / ".ccc-hande"), CCC_AGENT_PROVIDER="claude")
        row = self.run_check()
        self.assertEqual(row.klass, "정상")
        self.assertIn("bridge web mode: searxng-firecrawl", row.status)

    def test_package_env_fallback_counts(self) -> None:
        self.user_servers("context7")
        (self.home / "bridge").mkdir()
        (self.home / "bridge" / ".env").write_text(
            f"CCC_BRIDGE_WEB_MCP_MODE=searxng-firecrawl\nCCC_BRIDGE_FIRECRAWL_API_KEY={FAKE_K}\n",
            encoding="utf-8",
        )
        row = self.run_check()
        self.assertEqual(row.klass, "정상")
        self.assertIn("searxng(bridge)", row.status)

    def test_firecrawl_only_mode_does_not_cover_searxng(self) -> None:
        self.user_servers("context7")
        self.bridge_file(CCC_BRIDGE_WEB_MCP_MODE="firecrawl")
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("missing searxng", row.status)

    # --- scope and edge cases ------------------------------------------------

    def test_non_claude_provider_is_not_applicable(self) -> None:
        self.bridge_process(CCC_AGENT_PROVIDER="codex")
        row = self.run_check()
        self.assertEqual(row.klass, "정상")
        self.assertIn("not applicable", row.status)

    def test_doctor_env_provider_is_used_without_a_bridge(self) -> None:
        row = self.run_check(CCC_AGENT_PROVIDER="piri")
        self.assertIn("not applicable (agent provider: piri)", row.status)

    def test_unreadable_user_config_warns(self) -> None:
        (self.home / ".claude.json").write_text("{not json", encoding="utf-8")
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("unreadable", row.status)

    def test_missing_user_config_counts_as_empty(self) -> None:
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("missing context7, firecrawl, searxng", row.status)

    def test_claude_config_dir_is_honoured(self) -> None:
        alt = self.home / "alt"
        alt.mkdir()
        self.user_servers("context7", "firecrawl", "searxng", path=alt / ".claude.json")
        row = self.run_check(CLAUDE_CONFIG_DIR=str(alt))
        self.assertEqual(row.klass, "정상")

    def test_needed_set_follows_the_installed_agent_tools_line(self) -> None:
        agent = self.claude_dir / "agents" / "web-reader.md"
        agent.write_text("---\nname: web-reader\ntools: mcp__firecrawl__firecrawl_scrape, WebFetch\n---\n",
                         encoding="utf-8")
        self.user_servers("firecrawl")
        row = self.run_check()
        self.assertEqual(row.klass, "정상")
        self.assertNotIn("context7", row.status)

    def test_optional_fallback_server_is_never_required(self) -> None:
        # #3106: fleet-browser is opt-in per node; web-reader names two of its
        # tools only as a fallback read, so a node without it stays 정상.
        agent = self.claude_dir / "agents" / "web-reader.md"
        agent.write_text(
            "---\nname: web-reader\ntools: mcp__firecrawl__firecrawl_scrape, "
            "mcp__fleet-browser__web_read_static, mcp__fleet-browser__web_read_rendered, WebFetch\n---\n",
            encoding="utf-8",
        )
        self.user_servers("firecrawl")
        row = self.run_check()
        self.assertEqual(row.klass, "정상")
        self.assertNotIn("fleet-browser", row.status)

    def test_phone_search_is_optional_too(self) -> None:
        # #3206: phone search is a supplementary path registered on one node;
        # every other node stays 정상 without it.
        agent = self.claude_dir / "agents" / "web-reader.md"
        agent.write_text(
            "---\nname: web-reader\ntools: mcp__firecrawl__firecrawl_scrape, "
            "mcp__phone-search__phone_search, WebFetch\n---\n",
            encoding="utf-8",
        )
        self.user_servers("firecrawl")
        row = self.run_check()
        self.assertEqual(row.klass, "정상")
        self.assertNotIn("phone-search", row.status)

    def test_optional_server_alone_falls_back_to_the_default_set(self) -> None:
        agent = self.claude_dir / "agents" / "web-reader.md"
        agent.write_text(
            "---\nname: web-reader\ntools: mcp__fleet-browser__web_read_static\n---\n", encoding="utf-8"
        )
        self.user_servers("fleet-browser")
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("missing context7, firecrawl, searxng (needed by default", row.status)

    def test_missing_agent_falls_back_to_the_default_set(self) -> None:
        (self.claude_dir / "agents" / "web-reader.md").unlink()
        self.user_servers("firecrawl", "searxng")
        row = self.run_check()
        self.assertEqual(row.klass, "경고")
        self.assertIn("missing context7 (needed by default", row.status)

    def test_check_runs_in_diagnose(self) -> None:
        self.assertIn("self.check_claude_web_mcp()", inspect.getsource(Doctor.diagnose))


if __name__ == "__main__":
    unittest.main()
