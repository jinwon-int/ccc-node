#!/usr/bin/env python3
"""Prompt-time recall hint for the MemPalace verbatim layer (ccc-node #3131).

Why this exists
---------------
A session can search past conversations directly (MCP ``palace_query`` or the
``mempalace search`` CLI), but agents rarely choose to: the memory routine in
the node instructions is "Wiki first, then nunchi", and a recall question such
as "the indexing we ran before — how far did it get?" is answered from those two
sources even when the verbatim transcript would settle it. The skill router
(#2645) pushes skills at prompt time; this hook does the same for one decision:
"the operator is asking about something said or done in an earlier session".

What it does (``UserPromptSubmit``)
-----------------------------------
When the operator's own words carry a recall cue (「지난번」, 「있잖아」,
「전에 … 했던」, "last time", …) and this node's MemPalace is backed by a
local embedding server (``embedding_model`` = ``openai-compat`` in the MemPalace
config — the multilingual index; the stock English MiniLM index scored 0.263 on
Korean recall in the #3131 measurements), it injects one line naming the
verbatim search tool. Nothing is searched or invoked; the model still decides.
The Wiki-first order stays as it is.

Not on: an English-model palace, unattended print runs (``claude -p`` from a
timer), external events and fleet notices, quoted text (a Hande reply block
quotes the earlier message, ``>`` lines), pasted documents.

Ledgers (body-free — the prompt text is never written)
------------------------------------------------------
``<state>/recall-hint/hints.jsonl``: one row per hint — ``ts``, ``session``,
``cue`` (a pattern id), ``tool`` (``mcp`` | ``cli``).
``<state>/recall-hint/seen.json``: prompts scored per KST day (the denominator).
``report [days]`` joins them with the transcripts' ``palace_query`` and
``mempalace search`` calls: hints, calls, calls within 30 minutes after a hint
in the same session, and the (session, time) list for a manual check of whether
the result was used. Sessions listed in ``<state>/recall-hint/exclude-sessions.txt``
(tool checks, tests) are left out.

usage: recall_hint.py suggest < hook-json        (the hook)
       recall_hint.py report [days] [--json]     (the 2-week trial numbers)
"""
from __future__ import annotations

import datetime as dt
import fcntl
import glob
import json
import os
import re
import sys

MCP_SERVER = "mempalace-light"
MCP_TOOL = f"mcp__{MCP_SERVER}__palace_query"
CLI_HINT = 'mempalace search "<질의>"'
FOLLOW_UP_SECONDS = 30 * 60
MAX_OWNER_CHARS = 2000
KST = dt.timezone(dt.timedelta(hours=9))

# Each cue is (id, label shown in the hint, pattern). Conservative on purpose:
# 「전에」 alone is everywhere in Korean ("머지 전에 확인") and 「기억해」 is a
# write request, so a cue needs a past-tense or question form next to it.
_PAST = r"(?:했던|했었|하던|했잖|돌리던|돌렸던|만들었|만든|만들던|정했|정한|봤던|말했|말한|얘기했|얘기한|이야기했|썼던|쓰던|올렸던|고쳤던)"
CUES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("jinanbeon", "지난번", re.compile(r"지난\s?번")),
    ("yejeon", "예전에", re.compile(r"예전에")),
    ("itjanha", "있잖아", re.compile(r"있잖(?:아|아요|어)")),
    ("jeone-past", "전에 …했던", re.compile(r"(?:우리|내가|네가|니가)?\s*(?:저번에|전에)\s*(?:\S+\s*){0,3}?" + _PAST)),
    ("past-geo", "…했던 거", re.compile(_PAST + r"\s*(?:거|것|게|그거)")),
    ("gieok", "기억나", re.compile(r"기억\s?(?:나|안\s?나|하니|하냐|하나요|하세요\?|하시나요)")),
    ("mwoyeotji", "뭐였지", re.compile(r"뭐였(?:지|더라|어|죠)|뭐라고\s?했|어떻게\s?했었")),
    ("en-last-time", "last time", re.compile(r"\blast time\b", re.I)),
    ("en-remember", "remember when", re.compile(r"\bremember (?:when|what|how)\b|\bdo you remember\b", re.I)),
    ("en-discussed", "we discussed", re.compile(r"\b(?:we|you) (?:discussed|mentioned|talked about|said earlier)\b|\bpreviously\b", re.I)),
)

_REPLY_MARK = re.compile(r"^\[답장 대상[^\]]*\]", re.M)
_NOTICE = re.compile(r"🔔 ccc-node \[|^\[external_event:|<task-notification>", re.M)


def state_dir() -> str:
    state = os.environ.get("CCC_STATE_DIR")
    if not state:
        base = os.environ.get("CCC_CLAUDE_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
        state = os.path.join(base, "state")
    return os.path.join(state, "recall-hint")


def mempalace_config_path() -> str:
    home = os.environ.get("CCC_NUNCHI_MEMPALACE_HOME") or os.path.expanduser("~")
    return os.path.join(home, ".mempalace", "config.json")


def palace_is_local_embedder() -> bool:
    """True when the MemPalace config embeds through a local openai-compat server."""
    try:
        with open(mempalace_config_path(), encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        return False
    return isinstance(cfg, dict) and cfg.get("embedding_model") == "openai-compat"


def mcp_registered() -> bool:
    path = os.environ.get("CCC_RECALL_HINT_CLAUDE_JSON") or os.path.join(os.path.expanduser("~"), ".claude.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return False
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    return isinstance(servers, dict) and MCP_SERVER in servers


def owner_text(prompt: str) -> str:
    """The operator's own words: drop a Hande reply quote and ``>`` quote lines.

    A reply arrives as ``[답장 대상 #n · name]``, the quoted message, a blank
    line, then the operator's body; the quote can hold blank lines too, so the
    body is taken as the last paragraph.
    """
    text = prompt
    if _REPLY_MARK.search(text):
        blocks = [b for b in re.split(r"\n\s*\n", text) if b.strip()]
        text = blocks[-1] if blocks else ""
        if _REPLY_MARK.match(text.strip()):
            return ""
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith(">")]
    return "\n".join(lines).strip()


def find_cue(text: str) -> tuple[str, str] | None:
    for cue_id, label, rx in CUES:
        if rx.search(text):
            return cue_id, label
    return None


def _bump_seen(hinted: bool) -> None:
    os.makedirs(state_dir(), mode=0o700, exist_ok=True)
    path = os.path.join(state_dir(), "seen.json")
    day = dt.datetime.now(KST).strftime("%Y-%m-%d")
    with open(path + ".lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            with open(path, encoding="utf-8") as fh:
                seen = json.load(fh)
        except (OSError, ValueError):
            seen = {}
        row = seen.setdefault(day, {"scored": 0, "hinted": 0})
        row["scored"] += 1
        row["hinted"] += 1 if hinted else 0
        for old in sorted(seen)[:-90]:  # keep 90 days
            del seen[old]
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(seen, fh)
        os.replace(tmp, path)


def _append_hint(session: str, cue_id: str, tool: str) -> None:
    os.makedirs(state_dir(), mode=0o700, exist_ok=True)
    row = {"ts": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "session": session,
           "cue": cue_id, "tool": tool}
    with open(os.path.join(state_dir(), "hints.jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def suggest(raw: str) -> str:
    """Hook body: returns the hook JSON to print, or "" for no output."""
    switch = os.environ.get("CCC_RECALL_HINT", "1").lower()
    if switch in ("0", "false", "no", "off") or os.path.exists(os.path.join(state_dir(), "off")):
        return ""
    try:
        hook = json.loads(raw)
    except ValueError:
        return ""
    prompt = hook.get("prompt") if isinstance(hook, dict) else None
    if not isinstance(prompt, str) or not prompt.strip():
        return ""
    entry = os.environ.get("CLAUDE_CODE_ENTRYPOINT", "")
    if entry in os.environ.get("CCC_RECALL_HINT_SKIP_ENTRYPOINTS", "sdk-cli").split(",") \
            and os.environ.get("CCC_RECALL_HINT_UNATTENDED") != "allow":
        return ""
    if switch != "force" and not palace_is_local_embedder():
        return ""
    if _NOTICE.search(prompt[:400]):
        return ""
    text = owner_text(prompt)
    if not text or len(text) > MAX_OWNER_CHARS:
        _bump_seen(False)
        return ""
    cue = find_cue(text)
    if cue is None:
        _bump_seen(False)
        return ""
    tool_kind, tool = ("mcp", f"`{MCP_TOOL}`") if mcp_registered() else ("cli", f"`{CLI_HINT}`")
    _bump_seen(True)
    _append_hint(str(hook.get("session_id") or ""), cue[0], tool_kind)
    line = (f"🧭 회상 신호(「{cue[1]}」): 지난 세션의 대화 원문이 필요하면 {tool}로 찾아볼 수 있습니다. "
            "Wiki 우선 순서는 그대로이고, 결과는 그 시점 원문이라 운영 단정 전에 라이브로 다시 확인합니다.")
    return json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": line}},
                      ensure_ascii=False)


# ------------------------------------------------------------------ report
def _parse_ts(value: str) -> float | None:
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def _transcript_calls(since: float) -> list[tuple[str, float, str]]:
    """(session, ts, kind) for palace_query (mcp) and ``mempalace search`` (cli) calls."""
    roots = os.environ.get("CCC_RECALL_HINT_TRANSCRIPTS") or os.path.join(os.path.expanduser("~"), ".claude", "projects")
    out: list[tuple[str, float, str]] = []
    for path in glob.glob(os.path.join(roots, "*", "*.jsonl")):
        try:
            if os.path.getmtime(path) < since:
                continue
            fh = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fh:
            for line in fh:
                if MCP_TOOL not in line and "mempalace search" not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("type") != "assistant":
                    continue
                ts = _parse_ts(str(rec.get("timestamp", "")))
                if ts is None or ts < since:
                    continue
                session = str(rec.get("sessionId") or os.path.basename(path)[:-6])
                for part in (rec.get("message") or {}).get("content") or []:
                    if not isinstance(part, dict) or part.get("type") != "tool_use":
                        continue
                    name = part.get("name")
                    if name == MCP_TOOL:
                        out.append((session, ts, "mcp"))
                    elif name == "Bash" and "mempalace search" in str((part.get("input") or {}).get("command", "")):
                        out.append((session, ts, "cli"))
    return out


def report(days: int) -> dict:
    now = dt.datetime.now(dt.timezone.utc).timestamp()
    since = now - days * 86400
    try:
        with open(os.path.join(state_dir(), "exclude-sessions.txt"), encoding="utf-8") as fh:
            exclude = {ln.strip() for ln in fh if ln.strip()}
    except OSError:
        exclude = set()
    hints = []
    try:
        with open(os.path.join(state_dir(), "hints.jsonl"), encoding="utf-8") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                ts = _parse_ts(str(row.get("ts", "")))
                if ts is not None and ts >= since and row.get("session") not in exclude:
                    hints.append((str(row.get("session")), ts, row.get("cue")))
    except OSError:
        pass
    calls = [c for c in _transcript_calls(since) if c[0] not in exclude]
    followed = 0
    for session, ts, _cue in hints:
        if any(c[0] == session and ts <= c[1] <= ts + FOLLOW_UP_SECONDS for c in calls):
            followed += 1
    try:
        with open(os.path.join(state_dir(), "seen.json"), encoding="utf-8") as fh:
            seen = json.load(fh)
    except (OSError, ValueError):
        seen = {}
    first_day = dt.datetime.fromtimestamp(since, KST).strftime("%Y-%m-%d")
    scored = sum(v.get("scored", 0) for k, v in seen.items() if k >= first_day)
    return {
        "days": days,
        "prompts_scored": scored,
        "hints": len(hints),
        "hint_sessions": len({h[0] for h in hints}),
        "calls": len(calls),
        "call_sessions": len({c[0] for c in calls}),
        "calls_by_kind": {k: sum(1 for c in calls if c[2] == k) for k in ("mcp", "cli")},
        "hints_followed_by_call_30m": followed,
        "calls_for_review": [{"session": c[0], "at": dt.datetime.fromtimestamp(c[1], KST).strftime("%Y-%m-%d %H:%M KST"),
                              "kind": c[2]} for c in sorted(calls, key=lambda c: c[1])],
    }


def main(argv: list[str]) -> int:
    if not argv or argv[0] == "suggest":
        out = suggest(sys.stdin.read(65537))
        if out:
            sys.stdout.write(out + "\n")
        return 0
    if argv[0] == "report":
        rest = [a for a in argv[1:] if a != "--json"]
        days = int(rest[0]) if rest and rest[0].isdigit() else 14
        r = report(days)
        if "--json" in argv:
            print(json.dumps(r, ensure_ascii=False, indent=1))
        else:
            print(f"최근 {days}일: 판정한 질문 {r['prompts_scored']} · 힌트 {r['hints']}({r['hint_sessions']}세션) · "
                  f"원문 검색 호출 {r['calls']}({r['call_sessions']}세션, mcp {r['calls_by_kind']['mcp']} · "
                  f"cli {r['calls_by_kind']['cli']}) · 힌트 뒤 30분 안 호출 {r['hints_followed_by_call_30m']}")
            for c in r["calls_for_review"]:
                print(f"  - {c['at']} {c['kind']} {c['session']}")
        return 0
    print("usage: recall_hint.py suggest | report [days] [--json]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except SystemExit:
        raise
    except Exception:  # fail-open: a hint problem must never block a prompt
        raise SystemExit(0)
