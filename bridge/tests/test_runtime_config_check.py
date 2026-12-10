"""Regression tests for the body-free bridge runtime-config preflight."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from telegram_bot.runtime_config_check import check_runtime_config


CHECKER = Path(__file__).resolve().parents[1] / "runtime_config_check.py"


def test_legacy_process_timeout_conflicts_with_delegated_default(tmp_path: Path) -> None:
    bridge_env = tmp_path / "bridge.env"
    bridge_env.write_text("CLAUDE_PROCESS_TIMEOUT=3600\n", encoding="utf-8")

    result = check_runtime_config(
        project_root=tmp_path / "project",
        bridge_env=bridge_env,
        environ={},
    )

    assert not result.ok
    assert result.code == "delegated-task-stall-not-lower-than-process-timeout"


def test_explicit_lower_delegated_timeout_is_valid(tmp_path: Path) -> None:
    bridge_env = tmp_path / "bridge.env"
    bridge_env.write_text(
        "CLAUDE_PROCESS_TIMEOUT=3600\n"
        "CCC_DELEGATED_TASK_STALL_SECONDS=1800\n",
        encoding="utf-8",
    )

    result = check_runtime_config(
        project_root=tmp_path / "project",
        bridge_env=bridge_env,
        environ={},
    )

    assert result.ok
    assert result.code == "ok"


def test_process_environment_keeps_runtime_precedence(tmp_path: Path) -> None:
    project_env = tmp_path / "project/.telegram_bot/.env"
    project_env.parent.mkdir(parents=True)
    project_env.write_text("CLAUDE_PROCESS_TIMEOUT=3600\n", encoding="utf-8")
    bridge_env = tmp_path / "bridge.env"
    bridge_env.write_text("CLAUDE_PROCESS_TIMEOUT=1800\n", encoding="utf-8")

    result = check_runtime_config(
        project_root=tmp_path / "project",
        bridge_env=bridge_env,
        environ={"CLAUDE_PROCESS_TIMEOUT": "21600"},
    )

    assert result.ok


def test_cli_json_is_body_free_on_failure(tmp_path: Path) -> None:
    bridge_env = tmp_path / "bridge.env"
    secret_marker = "SENSITIVE_TOKEN_MUST_NOT_APPEAR"
    bridge_env.write_text(
        f"TELEGRAM_BOT_TOKEN={secret_marker}\n"
        "CLAUDE_PROCESS_TIMEOUT=3600\n",
        encoding="utf-8",
    )

    completed = subprocess.run(
        [
            sys.executable,
            str(CHECKER),
            "--project-root",
            str(tmp_path / "project"),
            "--bridge-env",
            str(bridge_env),
            "--json",
        ],
        env={"PATH": os.environ.get("PATH", "")},
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 1
    assert secret_marker not in completed.stdout
    assert secret_marker not in completed.stderr
    assert json.loads(completed.stdout) == {
        "code": "delegated-task-stall-not-lower-than-process-timeout",
        "ok": False,
    }


# ccc-node#3015: an enabled curated web MCP mode needs its companion settings.
# The bridge refuses to start without them, so the preflight must catch them.


def _web_env(tmp_path: Path, body: str) -> Path:
    project_env = tmp_path / "project/.telegram_bot/.env"
    project_env.parent.mkdir(parents=True, exist_ok=True)
    project_env.write_text(body, encoding="utf-8")
    return tmp_path / "missing-bridge.env"


def _check(tmp_path: Path, bridge_env: Path, environ: dict | None = None):
    return check_runtime_config(
        project_root=tmp_path / "project",
        bridge_env=bridge_env,
        environ=environ or {},
    )


def test_web_mcp_mode_without_firecrawl_key_fails(tmp_path: Path) -> None:
    bridge_env = _web_env(tmp_path, "CCC_BRIDGE_WEB_MCP_MODE=searxng-firecrawl\n")
    result = _check(tmp_path, bridge_env)
    assert not result.ok
    assert result.code == "bridge-web-mcp-mode-requires-firecrawl-key"


def test_firecrawl_only_mode_without_key_fails(tmp_path: Path) -> None:
    bridge_env = _web_env(tmp_path, "CCC_BRIDGE_WEB_MCP_MODE=firecrawl\n")
    assert _check(tmp_path, bridge_env).code == "bridge-web-mcp-mode-requires-firecrawl-key"


def test_blank_firecrawl_key_counts_as_missing(tmp_path: Path) -> None:
    bridge_env = _web_env(
        tmp_path,
        "CCC_BRIDGE_WEB_MCP_MODE=firecrawl\nCCC_BRIDGE_FIRECRAWL_API_KEY=  \n",
    )
    assert _check(tmp_path, bridge_env).code == "bridge-web-mcp-mode-requires-firecrawl-key"


def test_searxng_mode_requires_https_url(tmp_path: Path) -> None:
    bridge_env = _web_env(
        tmp_path,
        "CCC_BRIDGE_WEB_MCP_MODE=searxng-firecrawl\n"
        "CCC_BRIDGE_FIRECRAWL_API_KEY=fc-test\n"
        "CCC_BRIDGE_SEARXNG_URL=http://search.invalid/\n",
    )
    assert _check(tmp_path, bridge_env).code == "bridge-web-mcp-mode-requires-https-searxng-url"


def test_complete_web_mcp_settings_pass(tmp_path: Path) -> None:
    bridge_env = _web_env(
        tmp_path,
        "CCC_BRIDGE_WEB_MCP_MODE=searxng-firecrawl\n"
        "CCC_BRIDGE_FIRECRAWL_API_KEY=fc-test\n"
        "CCC_BRIDGE_SEARXNG_URL=https://search.invalid/\n",
    )
    assert _check(tmp_path, bridge_env).ok


def test_key_in_bridge_env_completes_project_mode(tmp_path: Path) -> None:
    _web_env(tmp_path, "CCC_BRIDGE_WEB_MCP_MODE=firecrawl\n")
    bridge_env = tmp_path / "bridge.env"
    bridge_env.write_text("CCC_BRIDGE_FIRECRAWL_API_KEY=fc-test\n", encoding="utf-8")
    assert _check(tmp_path, bridge_env).ok


def test_key_from_process_environment_counts(tmp_path: Path) -> None:
    bridge_env = _web_env(tmp_path, "CCC_BRIDGE_WEB_MCP_MODE=firecrawl\n")
    result = _check(tmp_path, bridge_env, {"CCC_BRIDGE_FIRECRAWL_API_KEY": "fc-test"})
    assert result.ok


def test_unknown_web_mcp_mode_fails(tmp_path: Path) -> None:
    bridge_env = _web_env(tmp_path, "CCC_BRIDGE_WEB_MCP_MODE=searxng\n")
    assert _check(tmp_path, bridge_env).code == "invalid-bridge-web-mcp-mode"


def test_default_off_mode_passes_without_key(tmp_path: Path) -> None:
    bridge_env = _web_env(tmp_path, "CLAUDE_PROCESS_TIMEOUT=21660\n")
    assert _check(tmp_path, bridge_env).ok


def test_web_mcp_failure_json_is_body_free(tmp_path: Path) -> None:
    marker = "https-SENSITIVE-URL-MUST-NOT-APPEAR"
    project_env = tmp_path / "project/.telegram_bot/.env"
    project_env.parent.mkdir(parents=True)
    project_env.write_text(
        f"CCC_BRIDGE_WEB_MCP_MODE=searxng-firecrawl\nCCC_BRIDGE_SEARXNG_URL={marker}\n",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, str(CHECKER), "--project-root", str(tmp_path / "project"),
         "--bridge-env", str(tmp_path / "none.env"), "--json"],
        capture_output=True, text=True, check=False,
        env={k: v for k, v in os.environ.items() if not k.startswith("CCC_BRIDGE_")},
    )
    assert completed.returncode == 1
    assert json.loads(completed.stdout) == {
        "code": "bridge-web-mcp-mode-requires-firecrawl-key",
        "ok": False,
    }
    assert marker not in completed.stdout + completed.stderr
