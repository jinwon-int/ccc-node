"""Opinion-only group-room turns (ccc-node#3056): isolation flags, prompt, failure text."""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path

import pytest

from telegram_bot.core.hande import opinion
from telegram_bot.core.hande.state import HandeConfigError, validate_config


def _fake_cli(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "claude"
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_argv_turns_every_tool_off() -> None:
    argv = opinion.opinion_argv("/bin/claude", "PROMPT", "claude-opus-5-5")
    assert argv[:3] == ["/bin/claude", "-p", "PROMPT"]
    joined = " ".join(argv)
    for flag in ("--safe-mode", "--strict-mcp-config", "--no-session-persistence"):
        assert flag in argv
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--disallowedTools") + 1] == "mcp__*"
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert joined.endswith("--model claude-opus-5-5")
    assert "--model" not in opinion.opinion_argv("/bin/claude", "P", None)


def test_prompt_names_agent_room_and_rules_and_is_bounded() -> None:
    text = opinion.build_prompt("question", agent="agent-a", room="team1")
    assert '"agent-a"' in text and '"team1"' in text and "No tools" in text and text.endswith("question")
    big = opinion.build_prompt("x" * (opinion.PROMPT_MAX_BYTES * 2) + "TAIL", agent="a", room="r")
    assert len(big.encode()) <= opinion.PROMPT_MAX_BYTES and big.endswith("TAIL")


def test_run_returns_cli_text_and_passes_isolation(tmp_path: Path) -> None:
    seen = tmp_path / "args"
    cli = _fake_cli(tmp_path, f'printf "%s\\n" "$@" > "{seen}"; echo "  my view  "\n')
    job = {"room_id": "team1", "body": "what do you think?"}
    out = asyncio.run(opinion.run_opinion(job, agent="agent-b", cli=str(cli), env=dict(os.environ)))
    assert out == "my view"
    args = seen.read_text().splitlines()
    assert args[0] == "-p" and "--strict-mcp-config" in args and "--no-session-persistence" in args


@pytest.mark.parametrize(
    "body,expect",
    [("exit 3\n", "exit 3"), ("true\n", "empty"), ("sleep 5\n", "timed out")],
)
def test_run_failures_are_text_not_exceptions(tmp_path: Path, body: str, expect: str) -> None:
    cli = _fake_cli(tmp_path, body)
    out = asyncio.run(opinion.run_opinion({"room_id": "r", "body": "q"}, agent="a", cli=str(cli), timeout_s=1))
    assert out.startswith("⚠️") and expect in out


def test_missing_cli_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opinion.shutil, "which", lambda _name: None)
    monkeypatch.delenv("CCC_HANDE_OPINION_CLI", raising=False)
    out = asyncio.run(opinion.run_opinion({"room_id": "r", "body": "q"}, agent="a"))
    assert out == opinion.UNAVAILABLE


def test_long_reply_is_truncated(tmp_path: Path) -> None:
    cli = _fake_cli(tmp_path, f"python3 -c 'print(\"y\" * {opinion.REPLY_MAX_CHARS + 50})'\n")
    out = asyncio.run(opinion.run_opinion({"room_id": "r", "body": "q"}, agent="a", cli=str(cli)))
    assert out.endswith("...(truncated)") and len(out) < opinion.REPLY_MAX_CHARS + 40


def test_config_validates_moderated_rooms() -> None:
    base = {
        "account": "@bridgenode:hande",
        "owner": "@owner:hande",
        "rooms": ["me", "team1"],
        "family_rooms": [],
        "socket_path": "/run/ccc-hande/responder.sock",
    }
    assert validate_config(base)["moderated_rooms"] == []
    cfg = validate_config({**base, "moderated_rooms": ["team1"], "agent_name": "에이전트A", "opinion_timeout_s": 120})
    assert cfg["moderated_rooms"] == ["team1"] and cfg["agent_name"] == "에이전트A" and cfg["opinion_timeout_s"] == 120
    for bad in (
        {"moderated_rooms": ["team9"]},
        {"family_rooms": ["team1"], "moderated_rooms": ["team1"]},
        {"opinion_timeout_s": 5},
        {"agent_name": ""},
    ):
        with pytest.raises(HandeConfigError):
            validate_config({**base, **bad})
