#!/usr/bin/env python3
"""Prompt-time recall hint for gotgan, the past-conversation store (ccc-node #3131).

Why this exists
---------------
A session can search past conversations (``gotgan.py search``), but agents
rarely choose to: the memory routine in the node instructions is "Wiki first,
then nunchi", and a recall question such as "the indexing we ran before — how
far did it get?" is answered from those two sources even when the transcript
would settle it. In 30 days of owner prompts on 11 nodes, none of the 55 that
carried a recall cue led to a transcript search. The skill router (#2645) pushes
skills at prompt time; this hook does the same for one decision: "the operator
is asking about something said or done in an earlier session".

What it does (``UserPromptSubmit``)
-----------------------------------
When the operator's own words carry a recall cue (「지난번」, 「뭐였지」,
「전에 … 했던」, 「어제 … 했는데」, "last time", …) and this node's gotgan store
is being refreshed, it injects one line naming the search command. Nothing is
searched or invoked; the model still decides. The Wiki-first order stays as is.

Not on: a node without a live gotgan refresh, unattended print runs
(``claude -p`` from a timer), external events and fleet notices, quoted text (a
Hande reply block quotes the earlier message, ``>`` lines), list items (an option
sent back from a question card, a pasted work order), long pasted documents.

Ledgers (body-free — the prompt text is never written)
------------------------------------------------------
``<state>/recall-hint/hints.jsonl``: one row per hint — ``ts``, ``session``,
``cue`` (a pattern id), ``tool`` (``gotgan``; ``mcp`` | ``cli`` in rows from the
MemPalace version).
``<state>/recall-hint/seen.json``: prompts scored per KST day (the denominator).
``report [days]`` joins them with the transcripts' ``gotgan.py search`` / ``show``
and ``mempalace search`` calls: hints, calls, calls within 30 minutes after a hint
in the same session, and the (session, time) list for a manual check of whether
the result was used. A command that only mentions the tool inside a heredoc (an
edited file, a commit message) is not a call; one that runs it through a shell
variable (``G=…/gotgan.py; $G search``) is. Sessions listed in
``<state>/recall-hint/exclude-sessions.txt`` (tool checks, tests) are left out.

Danso runs no Claude hooks: the bridge (``bridge/core/danso_recall_hint.py``) runs
``suggest`` for each Danso turn, and those hints carry the session name ``danso``.
``report`` reads Claude transcripts only, so it does not see a Danso session's calls.

usage: recall_hint.py suggest < hook-json        (the hook)
       recall_hint.py report [days] [--json]     (the trial numbers)
"""
from __future__ import annotations

import datetime as dt
import fcntl
import glob
import json
import os
import re
import sys

SEARCH = 'python3 ~/.claude/hooks/nunchi/gotgan.py search "<핵심 낱말 3~6개>" -n 5'
REFRESH_MAX_AGE = 48 * 3600  # hourly lane; two silent days = not this node's store any more
FOLLOW_UP_SECONDS = 30 * 60
MAX_OWNER_CHARS = 700
KST = dt.timezone(dt.timedelta(hours=9))

# Each cue is (id, label shown in the hint, pattern). Conservative on purpose:
# 「전에」 alone is everywhere in Korean ("머지 전에 확인"), 「기억해」 is a write
# request, and a bare 「있잖아」 mostly points at a thing on screen ("그 버튼
# 있잖아") — so each cue needs a past form or a question about the past.
_DEON = r"(?<!있)(?<!있었)(?<!없)(?<!없었)(?<!려)(?<!예상했)(?<!의도했)던"  # 「…하던 / …했던」, not 「있던」 「하려던」
_THING = r"\s*(?:거|것|게|건|작업|일(?!\S*\s?(?:정|부))|얘기|이야기|대화)"
_DAY = r"(?:어제|그제|그저께|엊그제|지난\s?주|지난\s?달|저번\s?주)"
_DID = r"(?:했|만들었|정했|봤|썼|올렸|고쳤|돌렸|바꿨|끝냈)"
_WHO = r"(?:^|[\n.,?!]\s*|우리(?:가)?\s*|내가\s*|네가\s*|니가\s*|너가\s*|너\s+)"
CUES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("jinanbeon", "지난번", re.compile(r"지난\s?번|저번에")),
    ("past-talk", "지난 대화", re.compile(r"지난\s?(?:대화|세션)")),
    ("yejeon", "예전에", re.compile(r"예전에[^.\n]{0,40}?(?:" + _DEON + "|" + _DID + ")")),
    ("jeone-past", "전에 …했던", re.compile(_WHO + r"전에[^.?!\n]{0,60}?(?:" + _DEON + "|" + _DID + r"(?:었|잖|지|는데))")),
    ("past-geo", "…했던 거", re.compile(r"^(?![^\n]*방금)[^\n]*" + _DEON + _THING, re.M)),
    ("day-did", "어제 …했는데", re.compile(_DAY + r"[^.?!\n]{0,60}?" + _DID + r"(?:었|잖|지|는데|더라)")),
    ("giro", "…하기로 했", re.compile(r"기로\s?(?:했(?:었|지|더라|는데|잖|나\?|어\?)|한\s?(?:거|게|건|것)\s*(?:지|였|뭐|왜|누구|언제|어디|얼마나|어떻게))")),
    ("gieok", "기억나", re.compile(r"(?<!안 )(?<!안)기억\s?(?:나(?=\s*(?:\?|지|니|냐|요|세요|시나요|$))|하(?:니|냐|나요|시나요|세요\?))", re.M)),
    ("mwoyeotji", "뭐였지", re.compile(r"(?:뭐|누구|언제|어디|거)였(?:지|더라|어\?|죠)|뭐더라|했더라|뭐라고\s?했|했었(?:나|지|냐|니)|어떻게\s?했었")),
    ("en-last-time", "last time", re.compile(r"\blast time\b", re.I)),
    ("en-remember", "remember when", re.compile(r"\bremember (?:when|what|how)\b|\bdo you remember\b", re.I)),
    ("en-discussed", "we discussed", re.compile(r"\b(?:we|you) (?:discussed|mentioned|talked about|said earlier)\b|\bpreviously\b", re.I)),
)

# An option the owner sends back from a question card, or a list item of a pasted
# work order, is the agents' wording, not the owner's.
_LIST_ITEM = re.compile(r"\s*(?:\d+\.\s|[-•*■]\s)")
_REPLY_MARK = re.compile(r"^\[답장 대상[^\]]*\]", re.M)
_NOTICE = re.compile(r"🔔 ccc-node \[|^\[external_event:|<task-notification>", re.M)


def state_dir() -> str:
    state = os.environ.get("CCC_STATE_DIR")
    if not state:
        base = os.environ.get("CCC_CLAUDE_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
        state = os.path.join(base, "state")
    return os.path.join(state, "recall-hint")


def gotgan_is_live() -> bool:
    """True when this node has a gotgan store and its managed refresh ran lately."""
    home = os.environ.get("NUNCHI_HOME") or os.path.join(os.path.expanduser("~"), ".nunchi")
    if not os.path.isfile(os.environ.get("GOTGAN_DB") or os.path.join(home, "gotgan.db")):
        return False
    status = os.environ.get("CCC_NUNCHI_GOTGAN_STATUS") or os.path.join(home, "gotgan-refresh.status.json")
    try:
        with open(status, encoding="utf-8") as fh:
            finished = json.load(fh)["finished_at"]
        return dt.datetime.now(dt.timezone.utc).timestamp() - float(finished) < REFRESH_MAX_AGE
    except (OSError, ValueError, KeyError, TypeError):
        return False


def owner_text(prompt: str) -> str:
    """The operator's own words: drop a Hande reply quote, ``>`` lines and list items.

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
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith(">") and not _LIST_ITEM.match(ln)]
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
    if switch != "force" and not gotgan_is_live():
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
    _bump_seen(True)
    _append_hint(str(hook.get("session_id") or ""), cue[0], "gotgan")
    line = (f"🧭 회상 신호(「{cue[1]}」): 지난 세션의 대화 원문이 필요하면 곳간에서 `{SEARCH}`로 찾아볼 수 있습니다. "
            "글자로 찾으므로 고유한 낱말을 넣습니다. 안 나오면 `--also \"<다른 표현>\"`을 2~4개 붙여 다시 찾고, "
            "「지난주쯤」 같은 말은 `--since 2w`로 좁힙니다(그래도 없으면 기간을 넓힙니다). Wiki 우선 순서는 그대로이고, 결과는 그 시점 원문이라 운영 단정 전에 라이브로 다시 확인합니다.")
    return json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": line}},
                      ensure_ascii=False)


# ------------------------------------------------------------------ report
def _parse_ts(value: str) -> float | None:
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1.*?^\s*\2\s*$", re.S | re.M)
# G=~/.claude/hooks/nunchi/gotgan.py; $G search …  /  G="python3 …/gotgan.py"; ${G} search …
_ALIAS = re.compile(r"\b([A-Za-z_]\w*)=(?:\"[^\"\n]*gotgan\.py\"|'[^'\n]*gotgan\.py'|[^\s;&|\"'()]*gotgan\.py)(?=[\s;&|)]|$)")
_CALLS = (("gotgan", re.compile(r"gotgan\.py[\"']?\s+(?:search|show)\b")),
          ("mempalace", re.compile(r"\bmempalace search\b")))


def _call_kinds(command: str) -> list[str]:
    """Kinds of past-conversation search one Bash command runs (heredoc text left out)."""
    text = _HEREDOC.sub("", command)
    for name in {m.group(1) for m in _ALIAS.finditer(text)}:
        text = re.sub(r"\$(?:\{" + name + r"\}|" + name + r"(?!\w))", "gotgan.py", text)
    return [kind for kind, rx in _CALLS if rx.search(text)]


def _transcript_calls(since: float) -> list[tuple[str, float, str]]:
    """(session, ts, kind) for each Bash call that searches gotgan or MemPalace."""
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
                if "gotgan.py" not in line and "mempalace search" not in line:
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
                    if not isinstance(part, dict) or part.get("type") != "tool_use" or part.get("name") != "Bash":
                        continue
                    command = str((part.get("input") or {}).get("command", ""))
                    out.extend((session, ts, kind) for kind in _call_kinds(command))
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
        "calls_by_kind": {k: sum(1 for c in calls if c[2] == k) for k, _ in _CALLS},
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
                  f"원문 검색 호출 {r['calls']}({r['call_sessions']}세션, 곳간 {r['calls_by_kind']['gotgan']} · "
                  f"MemPalace {r['calls_by_kind']['mempalace']}) · 힌트 뒤 30분 안 호출 {r['hints_followed_by_call_30m']}")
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
