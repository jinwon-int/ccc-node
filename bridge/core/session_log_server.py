#!/usr/bin/env python3
"""``session-log`` — read-only MCP over this node's own transcripts (#3039 P2).

Tools: ``sessions_list``, ``sessions_search``, ``sessions_read``,
``sessions_query`` over the derived index built by
``claude/hooks/nunchi/sessions_index.py`` (``docs/session-log-search.md``).
Shares the stdio scaffolding with ``family-skills``/``family-ops``;
stdlib-only:

    python3 <repo>/bridge/core/session_log_server.py

Access policy is enforced on every ``tools/call`` from this process
environment, never from tool arguments:

- ``CCC_SESSION_LOG_MCP`` must be ``1`` (default off);
- the family policy applies (external isolation profile and shared audiences
  are refused — ``skill_lookup.policy_denial``).

Everything returned is redacted by the index layer (canonical credential
patterns, secret-path reads, typed input). Diagnostics and the usage status
file are body-free: tool name, latency and hit counts only, never queries
or results.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CORE_DIR = Path(__file__).resolve().parents[1]
_NUNCHI_DIR = _REPO_ROOT / "claude" / "hooks" / "nunchi"
for _path in (str(_REPO_ROOT), str(_CORE_DIR), str(_NUNCHI_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

try:
    from telegram_bot.core.skill_lookup import policy_denial  # noqa: E402
except ImportError:  # pragma: no cover - worktree aliasing only
    from skill_lookup import policy_denial  # type: ignore[no-redef]  # noqa: E402
try:
    from telegram_bot.core.mcp_stdio import (  # noqa: E402
        ToolError,
        handle_message as _shared_handle_message,
        run_tools_server,
        tool_result,
    )
except ImportError:  # pragma: no cover - worktree aliasing only
    from mcp_stdio import (  # type: ignore[no-redef]  # noqa: E402
        ToolError,
        handle_message as _shared_handle_message,
        run_tools_server,
        tool_result,
    )

import sessions_index as si  # noqa: E402

SERVER_NAME = "session-log"
SERVER_VERSION = "1.0.0"
ENABLE_ENV = "CCC_SESSION_LOG_MCP"
TOOL_NAMES = ("sessions_list", "sessions_search", "sessions_read", "sessions_query")

_ISO = {"type": "string", "maxLength": 40,
        "description": "ISO-8601 timestamp, e.g. 2026-12-01 or 2026-12-01T09:00:00Z (UTC)."}
_SESSION = {"type": "string", "minLength": 1, "maxLength": 120,
            "description": "Session key from a list/search result (subagents: '<parent>/agent-<id>')."}

_TOOLS = [
    {
        "name": "sessions_list",
        "description": (
            "List this node's past conversation sessions (newest first) with "
            "parent/subagent lineage, working directory, first/last timestamp "
            "and turn count."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": _ISO,
                "until": _ISO,
                "include_subagents": {"type": "boolean", "description": "Default true."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "sessions_search",
        "description": (
            "Full-text search over this node's own past sessions: conversation "
            "text, tool calls (commands, paths, branch names) and tool results "
            "(head/tail). Use it before saying you do not know something from "
            "an earlier session. Returns ranked snippets with session, line "
            "and kind; follow up with sessions_read for the full turn. Your "
            "current session is excluded unless include_current is true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": 400},
                "n": {"type": "integer", "minimum": 1, "maximum": 20},
                "kind": {"type": "string", "enum": ["any", "text", "tool_use", "tool_result"]},
                "tool_name": {"type": "string", "maxLength": 120},
                "session": _SESSION,
                "since": _ISO,
                "until": _ISO,
                "include_current": {"type": "boolean", "description": "Default false."},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "sessions_read",
        "description": (
            "Read a window of turns (up to 80 lines) of one past session, "
            "re-read from the original transcript and redacted. Use the "
            "session and line from a search hit."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": _SESSION,
                "from_line": {"type": "integer", "minimum": 1},
                "to_line": {"type": "integer", "minimum": 1},
                "max_chars": {"type": "integer", "minimum": 200, "maximum": si.READ_CHARS_MAX},
            },
            "required": ["session"],
            "additionalProperties": False,
        },
    },
    {
        "name": "sessions_query",
        "description": (
            "Run one read-only SQL SELECT over the index tables "
            "sessions(session, provider, parent_session, agent_id, title, cwd, "
            "first_ts, last_ts, turns) and turns(id, session, line, uuid, ts, "
            "kind, role, tool_name, call_id, is_error, truncated, body). "
            "At most 500 rows, 2 seconds; writes, ATTACH, PRAGMA and other "
            "tables are refused."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "sql": {"type": "string", "minLength": 1, "maxLength": 4000},
                "max_rows": {"type": "integer", "minimum": 1, "maximum": si.QUERY_MAX_ROWS},
            },
            "required": ["sql"],
            "additionalProperties": False,
        },
    },
]


def _denial() -> str | None:
    if os.environ.get(ENABLE_ENV, "0").strip() != "1":
        return "session_log_disabled"
    return policy_denial()


def _claude_root() -> str:
    return os.environ.get("CCC_SESSION_LOG_CLAUDE_ROOT") or os.path.expanduser("~/.claude/projects")


def _current_session() -> str | None:
    value = os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip()
    return value or None


def _args(arguments: Any) -> dict[str, Any]:
    if arguments is None:
        return {}
    if not isinstance(arguments, dict):
        raise ToolError("invalid_arguments", "arguments must be an object")
    return arguments


def _dispatch(name: str, arguments: Any) -> dict[str, Any]:
    denial = _denial()
    if denial is not None:
        raise ToolError("policy_denied", "session log access denied by node policy", reason=denial)
    if name not in TOOL_NAMES:
        raise ToolError("unknown_tool", f"unknown tool: {name}")
    a = _args(arguments)
    t0 = time.time()
    hits = 0
    try:
        if name == "sessions_list":
            rows = si.list_sessions(a.get("since"), a.get("until"),
                                    a.get("include_subagents", True) is not False,
                                    int(a.get("limit") or 50))
            hits = len(rows)
            return tool_result({"sessions": rows})
        if name == "sessions_search":
            caught = si.catch_up(_claude_root())
            current = None if a.get("include_current") else _current_session()
            kind = a.get("kind")
            hits_list = si.search(
                str(a["query"]), int(a.get("n") or 8),
                kind=None if kind in (None, "any") else kind,
                tool=a.get("tool_name"), session=a.get("session"),
                since=a.get("since"), until=a.get("until"),
                exclude_session=current)
            hits = len(hits_list)
            return tool_result({"hits": hits_list,
                                "current_session_excluded": bool(current),
                                "index_caught_up": {k: v for k, v in caught.items()
                                                    if k in ("turns_added", "skipped")}})
        if name == "sessions_read":
            res = si.read(str(a["session"]), a.get("from_line"), a.get("to_line"),
                          int(a.get("max_chars") or si.READ_CHARS_DEFAULT))
            if "error" in res:
                raise ToolError(res["error"], res["error"].replace("_", " "))
            hits = len(res.get("turns", []))
            return tool_result(res)
        try:
            res = si.query(str(a["sql"]), int(a.get("max_rows") or 100))
        except si.QueryError as error:
            raise ToolError("query_rejected", str(error)) from error
        hits = len(res["rows"])
        return tool_result(res)
    finally:
        _record(name, (time.time() - t0) * 1000.0, hits)


def _status_path() -> Path:
    home = os.environ.get("NUNCHI_HOME") or os.path.expanduser("~/.nunchi")
    return Path(home) / "sessions-mcp.status.json"


def _record(tool: str, ms: float, hits: int) -> None:
    """Body-free usage counters for the pilot (#3039 §7). Never raises."""
    try:
        path = _status_path()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        calls = data.setdefault("calls", {})
        calls[tool] = int(calls.get(tool, 0)) + 1
        lat = data.setdefault("latency_ms", {}).setdefault(tool, [])
        lat.append(round(ms, 1))
        del lat[:-200]
        data["last"] = {"tool": tool, "ms": round(ms, 1), "hits": hits,
                        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".sessions-mcp.")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - counters must never break a call
        pass
    _diag(f"call {tool} ms={ms:.0f} hits={hits}")


def _diag(line: str) -> None:
    print(f"{SERVER_NAME}: {line}", file=sys.stderr, flush=True)


def handle_message(message: Any) -> dict[str, Any] | None:
    """Unit-test/compat wrapper over the shared stdio handler."""
    return _shared_handle_message(
        message,
        server_name=SERVER_NAME,
        server_version=SERVER_VERSION,
        tools=_TOOLS,
        dispatch=_dispatch,
    )


def main() -> int:
    return run_tools_server(
        server_name=SERVER_NAME,
        server_version=SERVER_VERSION,
        tools=_TOOLS,
        dispatch=_dispatch,
        diag=_diag,
    )


if __name__ == "__main__":
    raise SystemExit(main())
