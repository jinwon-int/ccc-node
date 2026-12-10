#!/usr/bin/env python3
"""#3015: doctor reports a web MCP mode whose companion settings are missing."""

from __future__ import annotations

import os
import shutil
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ccc_doctor import Doctor  # noqa: E402

CHECKER = Path(__file__).resolve().parents[1] / "bridge/runtime_config_check.py"


class BridgeRuntimeConfigWebMcpTest(unittest.TestCase):
    def _row(self, project_env: str):
        with TemporaryDirectory() as raw:
            tmp = Path(raw)
            repo = tmp / "repo"
            (repo / "bridge").mkdir(parents=True)
            shutil.copy(CHECKER, repo / "bridge/runtime_config_check.py")
            project = tmp / "project"
            (project / ".telegram_bot").mkdir(parents=True)
            (project / ".telegram_bot/.env").write_text(project_env, encoding="utf-8")
            claude = tmp / ".claude"
            claude.mkdir()
            doctor = Doctor(repo, claude, "settings")
            env = {k: v for k, v in os.environ.items() if not k.startswith("CCC_BRIDGE_")}
            env["CCC_DOCTOR_BRIDGE_PROJECT_ROOT"] = str(project)
            with patch.dict(os.environ, env, clear=True):
                doctor.check_bridge_runtime_config()
            rows = [r for r in doctor.rows if r.item == "bridge runtime config"]
            self.assertEqual(len(rows), 1)
            return rows[0]

    def test_mode_without_key_needs_manual_fix_with_web_mcp_hint(self) -> None:
        row = self._row("CCC_BRIDGE_WEB_MCP_MODE=searxng-firecrawl\n")
        self.assertEqual(row.klass, "수동필요")
        self.assertEqual(row.status, "bridge-web-mcp-mode-requires-firecrawl-key")
        self.assertIn("Firecrawl key", row.action)

    def test_complete_settings_are_valid(self) -> None:
        row = self._row(
            "CCC_BRIDGE_WEB_MCP_MODE=searxng-firecrawl\n"
            "CCC_BRIDGE_FIRECRAWL_API_KEY=fc-test\n"
            "CCC_BRIDGE_SEARXNG_URL=https://search.invalid\n"
        )
        self.assertEqual(row.klass, "정상")


if __name__ == "__main__":
    unittest.main()
