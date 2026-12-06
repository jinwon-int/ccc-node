"""session-log MCP server tests (#3039 P2): call-time gating and family policy,
search with current-session exclusion and catch-up on read, read-back,
read-only SQL guardrails, and body-free usage counters.
"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from telegram_bot.core import session_log_server as srv


def _w(path: Path, rows: list[dict[str, Any]], mode: str = "w") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode, encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _turn(sid: str, uuid: str, text: str, ts: str = "2026-12-01T00:00:00Z") -> dict[str, Any]:
    return {"type": "user", "sessionId": sid, "uuid": uuid, "timestamp": ts,
            "message": {"content": text}}


def _tool(sid: str, uuid: str, cmd: str, result: str) -> list[dict[str, Any]]:
    return [
        {"type": "assistant", "sessionId": sid, "uuid": uuid + "a", "timestamp": "2026-12-01T00:00:01Z",
         "message": {"content": [{"type": "tool_use", "id": uuid, "name": "Bash",
                                  "input": {"command": cmd}}]}},
        {"type": "user", "sessionId": sid, "uuid": uuid + "b", "timestamp": "2026-12-01T00:00:02Z",
         "message": {"content": [{"type": "tool_result", "tool_use_id": uuid, "content": result}]}},
    ]


@pytest.fixture
def env(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "projects" / "-p"
    _w(root / "old.jsonl", [_turn("old", "o1", "배포 승인 결정 기록"),
                            *_tool("old", "t1", "gh pr create --head feat/alpha-branch",
                                   "https://github.com/o/r/pull/77 GH_TOKEN=abcdefghijklmnop")])
    _w(root / "cur.jsonl", [_turn("cur", "c1", "지금 대화에서 feat/alpha-branch 언급")])
    for key in list(os.environ):
        if key.startswith(("CCC_SESSION_LOG", "CCC_MEMORY_AUDIENCE", "CCC_NODE_ISOLATION")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NUNCHI_HOME", str(tmp_path / "nh"))
    monkeypatch.setenv("SESSIONS_DB", str(tmp_path / "nh" / "sessions.db"))
    monkeypatch.setenv("CCC_SESSION_LOG_CLAUDE_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("CCC_SESSION_LOG_MCP", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "cur")
    return root


def _call(name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    response = srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": name, "arguments": arguments}})
    result = response["result"]
    return json.loads(result["content"][0]["text"]), bool(result.get("isError"))


def test_tools_list_has_four_read_only_tools(env: Path) -> None:
    response = srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = [tool["name"] for tool in response["result"]["tools"]]
    assert names == ["sessions_list", "sessions_search", "sessions_read", "sessions_query"]


@pytest.mark.parametrize(
    "setup, reason",
    [
        ({"CCC_SESSION_LOG_MCP": "0"}, "session_log_disabled"),
        ({"CCC_NODE_ISOLATION_PROFILE": "external"}, "external_isolation_profile"),
        ({"CCC_MEMORY_AUDIENCE": "shared"}, "shared_audience"),
    ],
)
def test_policy_is_checked_on_every_call(env: Path, monkeypatch, setup, reason) -> None:
    for key, value in setup.items():
        monkeypatch.setenv(key, value)
    payload, is_error = _call("sessions_search", {"query": "alpha"})
    assert is_error
    assert payload["error"]["code"] == "policy_denied"
    assert payload["error"]["reason"] == reason


def test_search_catches_up_and_excludes_current_session(env: Path) -> None:
    payload, is_error = _call("sessions_search", {"query": "feat/alpha-branch"})
    assert not is_error
    assert payload["current_session_excluded"] is True
    assert payload["index_caught_up"]["turns_added"] >= 3
    sessions = {hit["session"] for hit in payload["hits"]}
    assert sessions == {"old"}
    assert any(hit["kind"] == "tool_use" for hit in payload["hits"])

    payload, _ = _call("sessions_search", {"query": "feat/alpha-branch", "include_current": True})
    assert {hit["session"] for hit in payload["hits"]} == {"old", "cur"}


def test_appended_turns_are_searchable_without_a_manual_index(env: Path) -> None:
    _call("sessions_search", {"query": "warmup"})
    _w(env / "old.jsonl", [_turn("old", "o9", "LATE-APPENDED-LINE 추가")], mode="a")
    payload, _ = _call("sessions_search", {"query": "LATE-APPENDED-LINE"})
    assert [hit["session"] for hit in payload["hits"]] == ["old"]


def test_results_are_redacted(env: Path) -> None:
    payload, _ = _call("sessions_search", {"query": "pull/77", "kind": "tool_result"})
    text = json.dumps(payload)
    assert "pull/77" in text
    assert "abcdefghijklmnop" not in text
    assert "GH_TOKEN=[REDACTED_CREDENTIAL]" in text


def test_read_window_and_unknown_session(env: Path) -> None:
    _call("sessions_search", {"query": "warmup"})
    payload, is_error = _call("sessions_read", {"session": "old", "from_line": 1, "to_line": 3})
    assert not is_error
    kinds = [turn["kind"] for turn in payload["turns"]]
    assert kinds == ["text", "tool_use", "tool_result"]
    assert "abcdefghijklmnop" not in json.dumps(payload)

    payload, is_error = _call("sessions_read", {"session": "nope"})
    assert is_error
    assert payload["error"]["code"] == "unknown_session"


def test_query_is_read_only_and_bounded(env: Path) -> None:
    _call("sessions_search", {"query": "warmup"})
    payload, is_error = _call("sessions_query", {"sql": "SELECT session, turns FROM sessions ORDER BY session"})
    assert not is_error
    assert payload["columns"] == ["session", "turns"]
    assert [row[0] for row in payload["rows"]] == ["cur", "old"]

    for sql in (
        "DELETE FROM turns",
        "SELECT * FROM files",
        "SELECT * FROM meta",
        "ATTACH DATABASE ':memory:' AS x",
        "PRAGMA table_info(turns)",
        "SELECT load_extension('x')",
    ):
        payload, is_error = _call("sessions_query", {"sql": sql})
        assert is_error, sql
        assert payload["error"]["code"] == "query_rejected"

    payload, _ = _call("sessions_query", {"sql": "SELECT body FROM turns WHERE kind='tool_result'"})
    assert "abcdefghijklmnop" not in json.dumps(payload)


def test_query_timeout(env: Path) -> None:
    _call("sessions_search", {"query": "warmup"})
    with pytest.raises(srv.si.QueryError, match="timed out"):
        srv.si.query("SELECT COUNT(*) FROM turns a, turns b, turns c, turns d, turns e, turns f",
                     max_sec=0.0)


def test_usage_counters_are_body_free_and_owner_only(env: Path, tmp_path: Path) -> None:
    _call("sessions_search", {"query": "SECRET-QUERY-TEXT-XYZ"})
    _call("sessions_list", {})
    path = tmp_path / "nh" / "sessions-mcp.status.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["calls"] == {"sessions_search": 1, "sessions_list": 1}
    assert "SECRET-QUERY-TEXT-XYZ" not in path.read_text(encoding="utf-8")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_list_shows_sessions(env: Path) -> None:
    _call("sessions_search", {"query": "warmup"})
    payload, is_error = _call("sessions_list", {"limit": 10})
    assert not is_error
    assert {row["session"] for row in payload["sessions"]} == {"old", "cur"}
