"""``claude/mcp-setup.sh --web-only`` (#3015): add only the missing web MCP servers.

Runs the real script against a temp HOME, a fake ``claude`` (logs its argv and
echoes it back, like ``claude mcp add`` does) and a fake global npm root — never
the node's real config, npm or Firecrawl key.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "claude" / "mcp-setup.sh"
SENTINEL = "fc-sentinel-3015-must-not-print"
SEP = "\x1f"

FAKE_CLAUDE = """#!/usr/bin/env bash
printf '%s\\n' "$(IFS=$'\\x1f'; echo "$*")" >> "$CLAUDE_LOG"
echo "claude $*"
if [ "$1 $2" = "mcp add" ] && [ -n "${CLAUDE_ADD_FAIL:-}" ]; then exit 1; fi
exit 0
"""

FAKE_NPM = """#!/usr/bin/env bash
case "$1 $2" in
  "root -g") echo "$FAKE_NPM_ROOT"; exit 0 ;;
  "ls -g") [ -d "$FAKE_NPM_ROOT/$3" ] && exit 0; exit 1 ;;
  "install -g") exit 1 ;;
esac
exit 1
"""

PACKAGES = {
    "mcp-searxng": "dist/index.js",
    "@upstash/context7-mcp": "dist/index.js",
    "firecrawl-mcp": "dist/index.js",
}


@unittest.skipUnless(shutil.which("node"), "node is required by global_cli")
class WebOnlyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mcp-web-only-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.log = self.tmp / "claude.log"
        self.npm_root = self.tmp / "npm-root"
        for pkg, rel in PACKAGES.items():
            d = self.npm_root / pkg
            (d / rel).parent.mkdir(parents=True)
            (d / rel).write_text("// cli\n")
            (d / "package.json").write_text(json.dumps({"name": pkg, "bin": {pkg.split("/")[-1]: rel}}))
        for name, body in (("claude", FAKE_CLAUDE), ("npm", FAKE_NPM)):
            p = self.bin / name
            p.write_text(body)
            p.chmod(0o755)

    def write_config(self, servers):
        (self.home / ".claude.json").write_text(json.dumps({"mcpServers": servers}))

    def write_env_file(self):
        (self.home / ".hermes").mkdir(exist_ok=True)
        (self.home / ".hermes" / ".env").write_text(f'FIRECRAWL_API_KEY="{SENTINEL}"\n')

    def run_script(self, *args, **extra_env):
        env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "CLAUDE_LOG": str(self.log),
            "FAKE_NPM_ROOT": str(self.npm_root),
            "SEARXNG_URL": "https://searx.invalid",
        }
        env.update(extra_env)
        proc = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60)
        self.assertNotIn(SENTINEL, proc.stdout + proc.stderr)
        return proc

    def calls(self):
        if not self.log.exists():
            return []
        return [line.split(SEP) for line in self.log.read_text().splitlines()]

    def added(self):
        return {c[2]: c for c in self.calls() if c[:2] == ["mcp", "add"]}

    def test_adds_all_three_when_none_registered_and_hides_key(self):
        self.write_env_file()
        proc = self.run_script("--web-only")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        added = self.added()
        self.assertEqual(set(added), {"searxng", "context7", "firecrawl"})
        self.assertIn(f"FIRECRAWL_API_KEY={SENTINEL}", added["firecrawl"])
        self.assertIn("SEARXNG_URL=https://searx.invalid", added["searxng"])
        for call in added.values():
            self.assertIn("user", call)
            self.assertEqual(call[-2], "node")
            self.assertTrue(call[-1].startswith(str(self.npm_root)))
        # no removals, no `claude mcp list`, nothing but the three adds
        self.assertEqual(len(self.calls()), 3)

    def test_registered_servers_left_untouched_and_key_not_needed(self):
        self.write_config({
            "searxng": {"command": "npx", "args": ["-y", "mcp-searxng"], "env": {"SEARXNG_URL": "x"}},
            "context7": {"command": "/opt/custom/context7"},
            "firecrawl": {"command": "node", "args": ["/old/firecrawl-mcp/cli.js"], "env": {"FIRECRAWL_API_KEY": "k"}},
            "family-wiki": {"command": "wiki-agent", "args": ["mcp-serve"]},
        })
        proc = self.run_script("--web-only")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(proc.stdout.count("left untouched"), 3)

    def test_only_missing_server_is_added(self):
        self.write_config({
            "searxng": {"command": "npx", "args": ["-y", "mcp-searxng"]},
            "firecrawl": {"command": "firecrawl-mcp"},
        })
        proc = self.run_script("--web-only")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(set(self.added()), {"context7"})

    def test_missing_key_fails_but_others_still_added(self):
        proc = self.run_script("--web-only")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(set(self.added()), {"searxng", "context7"})
        self.assertIn("firecrawl: SKIPPED", proc.stderr)

    def test_add_failure_is_reported(self):
        self.write_env_file()
        proc = self.run_script("--web-only", CLAUDE_ADD_FAIL="1")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("registration failed", proc.stderr)

    def test_unreadable_config_changes_nothing(self):
        self.write_env_file()
        (self.home / ".claude.json").write_text("{not json")
        proc = self.run_script("--web-only")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.calls(), [])

    def test_mutually_exclusive_with_other_modes(self):
        proc = self.run_script("--web-only", "--family-only")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("mutually exclusive", proc.stderr)
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
