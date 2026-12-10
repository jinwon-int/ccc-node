"""Tests for the body-free "would this bridge unit start?" check (#3015)."""

from __future__ import annotations

import json
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from telegram_bot import settings_load_check as check


CHECKER = Path(__file__).resolve().parents[1] / "settings_load_check.py"
SECRET = "123456:super-secret-token-value"
MODE_LINE = "CCC_BRIDGE_WEB_MCP_MODE=searxng-firecrawl\n"


def _fake_systemctl(tmp_path: Path, show_output: str, *, rc: int = 0) -> Path:
    """A systemctl stand-in that records its arguments and prints a fixture."""
    fixture = tmp_path / "show.txt"
    fixture.write_text(show_output, encoding="utf-8")
    script = tmp_path / "fakesystemctl"
    script.write_text(
        "#!/usr/bin/env bash\n"
        f'printf \'%s\\n\' "$*" >> "{tmp_path}/systemctl.calls"\n'
        f'cat "{fixture}"\n'
        f"exit {rc}\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _project(tmp_path: Path, env_lines: str = "") -> Path:
    project = tmp_path / "project"
    (project / ".telegram_bot").mkdir(parents=True)
    (project / ".telegram_bot" / ".env").write_text(env_lines, encoding="utf-8")
    return project


def _run(tmp_path: Path, systemctl: Path, project: Path, *extra: str) -> tuple[int, dict]:
    bridge_env = tmp_path / "bridge.env"
    if not bridge_env.exists():
        bridge_env.write_text("", encoding="utf-8")
    completed = subprocess.run(
        [
            sys.executable,
            str(CHECKER),
            "--unit",
            "ccc-hande-bridge.service",
            "--systemctl",
            str(systemctl),
            "--project-root",
            str(project),
            "--bridge-env",
            str(bridge_env),
            "--json",
            *extra,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert SECRET not in completed.stdout + completed.stderr
    return completed.returncode, json.loads(completed.stdout.strip().splitlines()[-1])


def _show(*lines: str) -> str:
    return "\n".join(("LoadState=loaded", *lines)) + "\n"


def test_environment_property_handles_quoted_assignments() -> None:
    parsed = check.parse_environment_property(
        'HOME=/root "LABEL=Claude Fable (high)" PATH=/a:/b EMPTY= stray'
    )
    assert parsed == {
        "HOME": "/root",
        "LABEL": "Claude Fable (high)",
        "PATH": "/a:/b",
        "EMPTY": "",
    }


def test_show_output_collects_files_in_order_and_strips_the_suffix() -> None:
    load_state, environment, files = check.parse_show_output(
        "LoadState=loaded\n"
        "Environment=A=1 B=2\n"
        "EnvironmentFiles=/etc/one.env (ignore_errors=no)\n"
        "EnvironmentFiles=/etc/two.env (ignore_errors=yes)\n"
    )
    assert load_state == "loaded"
    assert environment == {"A": "1", "B": "2"}
    assert files == ["/etc/one.env", "/etc/two.env"]


def test_environment_files_override_environment_and_each_other(tmp_path: Path) -> None:
    first = tmp_path / "first.env"
    second = tmp_path / "second.env"
    first.write_text("A=from-first\nB=from-first\n", encoding="utf-8")
    second.write_text('B="from second"\n', encoding="utf-8")
    systemctl = _fake_systemctl(
        tmp_path,
        _show(
            "Environment=A=inline C=inline",
            f"EnvironmentFiles={first} (ignore_errors=no)",
            f"EnvironmentFiles={second} (ignore_errors=yes)",
            f"EnvironmentFiles={tmp_path}/missing.env (ignore_errors=yes)",
        ),
    )
    environment = check.unit_environment("x.service", systemctl=str(systemctl))
    assert environment == {"A": "from-first", "B": "from second", "C": "inline"}


def test_user_scope_passes_the_user_flag(tmp_path: Path) -> None:
    systemctl = _fake_systemctl(tmp_path, _show())
    check.unit_environment("x.service", user_scope=True, systemctl=str(systemctl))
    calls = (tmp_path / "systemctl.calls").read_text(encoding="utf-8")
    assert calls.startswith("--user show ")


def test_valid_settings_load_cleanly(tmp_path: Path) -> None:
    systemctl = _fake_systemctl(tmp_path, _show(f"Environment=TELEGRAM_BOT_TOKEN={SECRET}"))
    rc, result = _run(tmp_path, systemctl, _project(tmp_path))
    assert rc == 0
    assert result == {"code": "ok", "ok": True, "unit": "ccc-hande-bridge.service"}


def test_mode_line_without_its_key_is_rejected_by_name(tmp_path: Path) -> None:
    """The 2026-12-10 incident: one line in the project .env, no key line."""
    systemctl = _fake_systemctl(tmp_path, _show(f"Environment=TELEGRAM_BOT_TOKEN={SECRET}"))
    rc, result = _run(tmp_path, systemctl, _project(tmp_path, MODE_LINE))
    assert rc == 1
    assert result["ok"] is False
    assert result["code"] == "settings-invalid"
    assert result["names"] == ["CCC_BRIDGE_FIRECRAWL_API_KEY", "CCC_BRIDGE_WEB_MCP_MODE"]
    assert "searxng-firecrawl" not in json.dumps(result)


def test_key_from_an_environment_file_satisfies_the_mode(tmp_path: Path) -> None:
    unit_env = tmp_path / "unit.env"
    unit_env.write_text(
        "CCC_BRIDGE_FIRECRAWL_API_KEY=fc-test-secret\n"
        "CCC_BRIDGE_SEARXNG_URL=https://search.example.com\n",
        encoding="utf-8",
    )
    systemctl = _fake_systemctl(
        tmp_path,
        _show(
            f"Environment=TELEGRAM_BOT_TOKEN={SECRET}",
            f"EnvironmentFiles={unit_env} (ignore_errors=no)",
        ),
    )
    rc, result = _run(tmp_path, systemctl, _project(tmp_path, MODE_LINE))
    assert rc == 0, result
    assert result["code"] == "ok"


def test_field_level_error_reports_the_setting_name_not_its_value(tmp_path: Path) -> None:
    systemctl = _fake_systemctl(
        tmp_path,
        _show(f"Environment=TELEGRAM_BOT_TOKEN={SECRET} CCC_BRIDGE_WEB_MCP_MODE=not-a-mode"),
    )
    rc, result = _run(tmp_path, systemctl, _project(tmp_path))
    assert rc == 1
    assert "CCC_BRIDGE_WEB_MCP_MODE" in result["names"]
    assert "not-a-mode" not in json.dumps(result)


@pytest.mark.parametrize(
    ("show_output", "rc", "reason"),
    [
        ("LoadState=not-found\n", 0, "unit-not-loaded"),
        ("", 0, "unit-not-loaded"),
        ("LoadState=loaded\n", 1, "systemctl-failed"),
    ],
)
def test_uninspectable_unit_is_skipped_not_failed(
    tmp_path: Path, show_output: str, rc: int, reason: str
) -> None:
    systemctl = _fake_systemctl(tmp_path, show_output, rc=rc)
    code, result = _run(tmp_path, systemctl, _project(tmp_path, MODE_LINE))
    assert code == 0
    assert result["code"] == "skipped"
    assert result["reason"] == reason


def test_missing_systemctl_is_skipped(tmp_path: Path) -> None:
    code, result = _run(tmp_path, tmp_path / "no-such-systemctl", _project(tmp_path, MODE_LINE))
    assert code == 0
    assert result == {
        "code": "skipped",
        "ok": True,
        "reason": "systemctl-unavailable",
        "unit": "ccc-hande-bridge.service",
    }


def test_a_broken_check_exits_two_not_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fault in the check must not read as "the node's settings are invalid"."""

    def boom(**_: object) -> dict[str, object]:
        raise RuntimeError(SECRET)

    systemctl = _fake_systemctl(tmp_path, _show())
    monkeypatch.setattr(check, "check_settings_load", boom)
    printed: list[str] = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(map(str, a))))
    code = check.main(
        [
            "--unit",
            "u.service",
            "--systemctl",
            str(systemctl),
            "--project-root",
            str(_project(tmp_path)),
            "--json",
        ]
    )
    assert code == 2
    assert json.loads(printed[-1]) == {
        "code": "check-error",
        "error": "RuntimeError",
        "ok": False,
        "unit": "u.service",
    }
    assert SECRET not in "".join(printed)


def test_unit_project_root_wins_over_the_argument(tmp_path: Path) -> None:
    """A unit that sets PROJECT_ROOT is checked against that project's .env."""
    unit_project = tmp_path / "unit-project"
    (unit_project / ".telegram_bot").mkdir(parents=True)
    (unit_project / ".telegram_bot" / ".env").write_text(MODE_LINE, encoding="utf-8")
    systemctl = _fake_systemctl(
        tmp_path,
        _show(f"Environment=TELEGRAM_BOT_TOKEN={SECRET} PROJECT_ROOT={unit_project}"),
    )
    rc, result = _run(tmp_path, systemctl, _project(tmp_path))
    assert rc == 1
    assert result["code"] == "settings-invalid"
