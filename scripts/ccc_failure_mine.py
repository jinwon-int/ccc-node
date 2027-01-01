#!/usr/bin/env python3
"""Find failures that keep coming back in agent sessions, and check whether a fix held (#2907).

    ccc_failure_mine.py node [--days 30] [--node NAME] [--json]
    ccc_failure_mine.py fleet [--fixes FILE] [--expect a,b,c] [--json] FILE... | -

``node`` reads this account's Claude Code session logs and prints one row per
(target, error template): how often a command failed the same way, and what was
different in the next call that worked. ``fleet`` merges ``node --json`` reports
(also straight from ``ccc_fleet_run.py`` output), keeps what passes the
threshold, and compares every entry of ``docs/failure-fixes.json`` before and
after its date.

A failure becomes a candidate at MIN_FAILS failures in MIN_SESSIONS sessions.
One-off failures are only counted. A command that failed without printing an
error (``grep`` without a match, ``git diff --exit-code``) is not a failure
here; it is counted under ``no_error_text``.

The same table also holds what the owner had to say again in the chat bridge
(target ``(owner message)``): "answer in Korean", "send it again". Only the kind
and the count leave the log. Notes of kind ``correction`` in nunchi, where a
session wrote down that it had been wrong, are counted and not sorted: on the
notes that were read, keywords put most of them in no kind or in a wrong one.

READ-ONLY, and body-free: rows carry command shapes (``gh pr view``), error
lines with names, paths, quotes, numbers and Korean text masked, option names
and counts. Command lines, file names outside scripts and conversation text
never leave the log. Treat a report as internal all the same.

Blind spots: Claude Code logs only (no Danso or Codex sessions), and a line with
several commands is filed under "(several commands)" unless the error names the
program. "worked next" means the same kind of command succeeded within the next
PAIR_WINDOW shell calls; it does not prove the same goal was reached.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import fnmatch
import json
import os
import re
import socket
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, NamedTuple, Optional, Set, TextIO, Tuple

SCHEMA = "ccc-failure-mine/1"
KST = timezone(timedelta(hours=9))
MIN_FAILS = 3
MIN_SESSIONS = 2
PAIR_WINDOW = 5
# A quiet fix counts only when this many failures were to be expected without it:
# seeing none of 3 expected happens by chance about once in 20 (e**-3).
EXPECTED_WITHOUT_FIX = 3.0
MAX_JSON = 18_000  # ccc_fleet_run.py cuts a node's output at 20,000 characters
SEVERAL = "(several commands)"
ALL = "*"  # every tool call: the base for a failure that no single command owns
OWNER = "(owner message)"
# Short messages only. A kind that also matched ordinary questions was left out ("that is wrong").
OWNER_KINDS = [(kind, re.compile(pattern)) for kind, pattern in (
    ("answer in Korean", r"한국어로|한글로|영어로 (?:답|말|하|나오)"),
    ("keep going", r"^(?:계속 ?)?(?:진행|진행해|진행하자|계속)(?: ?줘)?[.!]?$"),
    ("send it again", r"다시 (?:보내|올려|붙여|줘)"),
    ("use the report format", r"보고서 ?(?:형태|형식|스타일|처럼)"),
    ("why not now", r"왜.{0,30}(?:나중|내일|늦게|멈춰|기다)|(?:지금|바로).{0,15}(?:하면|진행하면|적용하면) 안"))]
OWNER_MAX = 200
REPLY_HEAD = re.compile(r"^\[답장 대상 #\d+ · [^\n]*\]\n")
DEFAULT_FIXES = Path(__file__).resolve().parents[1] / "docs" / "failure-fixes.json"

# program -> how many plain words after it belong to the command's shape
SUBCOMMANDS = {"gh": 2, "git": 1, "systemctl": 1, "wiki-agent": 2, "docker": 1, "npm": 1, "npx": 1,
               "cargo": 1, "claude": 2, "adb": 1, "wrangler": 2, "danso": 1, "codex": 1}
WRAPPERS = {"sudo", "timeout", "nice", "nohup", "env", "time", "exec", "command"}
SHELL_WORDS = set(
    "cd echo true false set export then do done fi else if for while wait sleep printf exit local return "
    "test break continue esac case in shift unset trap read elif until umask source eval mkdir cat head tail "
    "cut sort uniq wc tr tee touch date".split())
INTERPRETERS = {"python", "python3", "node", "bash", "sh"}
SCRIPT = re.compile(r"([\w.-]+\.(?:py|sh|mjs|js|cjs))$")
SPLIT = re.compile(r"\n|;|&&|\|\||\||\$\(|`|\bdo\b|\bthen\b")
HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1.*?^\s*\2\s*$", re.S | re.M)
OPTION = re.compile(r"^--?[a-z][a-z0-9-]{0,30}$")
LOG_READER = re.compile(r"journalctl|\.jsonl|\.log\b|/logs\b|--log\b|ccc_failure_mine")

ERROR_LINE = re.compile(
    r"^(?:(?:fatal|error|Error|ERROR|gh|GraphQL|npm ERR!|E): .*|HTTP \d{3}.*|unknown (?:flag|command|shorthand).*"
    r"|(?:[\w.]+)?(?:Error|Exception)\b.*|[\w./-]+: error: .*"
    r"|(?:[\w./-]+: ){1,3}.*(?:not found|[Nn]o such|denied|[Cc]annot|can't|unbound|syntax|missing|invalid"
    r"|unrecognized|refused|timed out|required|illegal).*"
    r"|<tool_use_error>.*|PreToolUse:.*|Permission to use .*|Command timed out.*|InputValidationError.*)$")
# An exit status of 0 hides these (a later command in the line succeeded).
SOFT_ERROR = re.compile(
    r"^(?:fatal: |(?:/usr/bin/)?bash: |unknown (?:flag|command|shorthand)|GraphQL: |gh: .*HTTP \d"
    r"|[\w.-]+: error: |\S*python\S*: No module named |ModuleNotFoundError: )")
DENIED = re.compile(r"PreToolUse:|Permission to use |not allowed here|approval")
MASKS = [(re.compile(p), r) for p, r in (
    (r"\x1b\[[0-9;]*m", ""),
    (r"No module named ['\"]?([A-Za-z_][\w.]{0,40})['\"]?", r"No module named \1"),
    (r"https?://\S+", "URL"), (r"\S+@\S+", "MAIL"),
    (r"(?i)\b(token|key|secret|password)\b\s*[=:]\s*\S+", r"\1=M"), (r"(?i)\bbearer\s+\S+", "bearer M"),
    (r"(?i)\b(host(?:name)?) \S+", r"\1 NAME"),
    # one spelling for one error, whichever shell or interpreter path printed it
    (r"^(?:\S*bash: (?:eval: )?|/\S+: )(?:line \d+: )?(?=\S)", ""), (r"^\S*python[\d.]*: (?=No module)", ""),
    (r"\"[^\"]*\"|'[^']*'|`[^`]*`|「[^」]*」", "Q"),
    (r"(?<!\w)[~.]{0,2}/[\w./@+~-]+", "P"), (r"\b[\w-]*[0-9a-fA-F]{7,}\b", "H"),
    (r"\b[A-Za-z0-9_-]{24,}\b", "X"), (r"\d+", "N"),
    (r"[가-힣][가-힣 ,.·()N]*", "K "), (r"\s+", " "))]


def mask(line: str) -> str:
    for pattern, replacement in MASKS:
        line = pattern.sub(replacement, line)
    return line.strip()[:110]


def _shape(words: List[str]) -> Optional[str]:
    while words and (re.match(r"^\w+=", words[0]) or words[0] in WRAPPERS
                     or re.match(r"^\d+[smh]?$", words[0]) or words[0] in ("(", "{", "!")):
        words = words[1:]
    if not words:
        return None
    program = os.path.basename(words[0].strip("()\"'"))
    if program in INTERPRETERS or program.startswith("python3"):
        rest = words[1:5]
        if "-m" in rest[:2]:
            return " ".join(w for w in rest[rest.index("-m"):] if re.match(r"^(-m|[a-z][\w.]*)$", w)).strip()
        found = next((m for m in (SCRIPT.search(w.strip("\"'")) for w in rest) if m), None)
        return found[1] if found else f"{program} (inline)"
    if SCRIPT.search(program):
        return program
    if program in SUBCOMMANDS:
        if program == "gh" and words[1:2] == ["api"]:
            return "gh api"
        plain = [w for w in words[1:] if re.match(r"^[a-z][a-z-]+$", w)]
        return " ".join([program, *plain[:SUBCOMMANDS[program]]])
    if program in SHELL_WORDS or not re.match(r"^[a-z][\w.-]{1,24}$", program):
        return None
    return program


def shapes(command: str) -> List[str]:
    """The kinds of command in one shell line, in order, without their arguments."""
    out: List[str] = []
    for segment in SPLIT.split(HEREDOC.sub(" ", command[:8000])):
        shape = _shape(segment.split())
        if shape and shape not in out and not re.search(r"[A-Za-z0-9]{24,}", shape):
            out.append(shape)
    return out


def _segment(command: str, target: str) -> List[str]:
    for segment in SPLIT.split(HEREDOC.sub(" ", command[:8000])):
        if _shape(segment.split()) == target:
            return segment.split()
    return []


def change(failed: str, worked: str, target: str) -> List[str]:
    """What the next working call did differently: option names and labels, never values."""
    a, b = _segment(failed, target), _segment(worked, target)
    opts_a = {w.split("=")[0] for w in a if OPTION.match(w.split("=")[0])}
    opts_b = {w.split("=")[0] for w in b if OPTION.match(w.split("=")[0])}
    out = [f"+{o}" for o in sorted(opts_b - opts_a)] + [f"without {o}" for o in sorted(opts_a - opts_b)]
    if a and b and a[0] != b[0]:
        out.append("other interpreter or path")
    cd = re.compile(r"(?:^|[;&(\n]\s*)cd\s+(\S+)")
    if cd.findall(failed) != cd.findall(worked):
        out.append("other folder")
    return out


def error_line(text: str, soft: bool) -> Optional[str]:
    lines = [x.strip() for x in text[:40_000].splitlines() if x.strip()]
    pattern = SOFT_ERROR if soft else ERROR_LINE
    hits = [x for x in lines if pattern.match(x)]
    return hits[-1] if hits else None


def attribute(line: str, kinds: List[str]) -> str:
    """The command an error belongs to: the one it names, the only one, or SEVERAL."""
    if line.startswith(("<tool_use_error>", "Permission to use", "Command timed out")):
        return "Bash tool"
    module = re.search(r"No module named ['\"]?([A-Za-z_]\w*)", line)
    for kind in kinds if module else []:
        if kind.startswith(f"-m {module[1] if module else ''}"):
            return kind
    named = re.match(r"^(?:[\w./-]*bash: (?:line \d+: )?)?([\w./-]+): ", line)
    name = os.path.basename(named[1]) if named else ""
    name = {"fatal": "git", "GraphQL": "gh"}.get(name, name)
    for kind in kinds:
        if name and (kind == name or kind.split(" ")[0] == name):
            return kind
    if name and re.search(r"command not found$", line):
        return name if re.match(r"^[a-z][\w.-]{1,24}$", name) else SEVERAL
    return kinds[0] if len(kinds) == 1 else SEVERAL


def set_aside(target: str, template: str) -> Optional[str]:
    """Failures no skill, rule or tool message would prevent; counted, not listed."""
    if target in (SEVERAL, "python3 (inline)", "python (inline)", "node (inline)") and re.match(
            r"^(?!ModuleNotFoundError)[\w.]*(?:Error|Exception)\b", template):
        return "ad-hoc script errors"
    if re.match(r"^(?:ls|cat|head|tail|grep|sed|find|stat|cd|wc|diff|P|Q): .*No such file", template):
        return "looked for a file that is not there"
    return None


def hint(target: str, template: str) -> str:
    """Where to look first. A hint for the reader, not a decision."""
    if target == OWNER:
        return "what came just before it"
    if DENIED.search(template):
        return "guard message"
    if re.search(r"command not found|No module named|No such file", template):
        return "environment or documented command"
    if re.search(r"error: (?:the following|unrecognized|argument|invalid choice)|unknown (?:flag|command|shorthand)"
                 r"|InputValidationError|required", template):
        return "tool message or documented command"
    return "read the cases"


class Call(NamedTuple):
    session: str
    when: float
    tool: str
    command: str
    failed: bool
    text: str


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(str(x.get("text", "")) for x in content or [] if isinstance(x, dict))


def _epoch(stamp: Any) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _blocks(path: Path) -> Iterator[Tuple[dict, dict]]:
    with open(path, encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            if "tool_use" not in raw and "tool_result" not in raw:
                continue
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            message = row.get("message") if isinstance(row, dict) else None
            content = message.get("content") if isinstance(message, dict) else None
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict):
                    yield row, block


def read_calls(path: Path, since: float, until: float, seen: Set[str]) -> List[Call]:
    """Finished tool calls of one log in order. ``seen`` drops copies in resumed sessions."""
    open_calls: Dict[str, Tuple[str, str, float]] = {}
    out: List[Call] = []
    for row, block in _blocks(path):
        if block.get("type") == "tool_use":
            when = _epoch(row.get("timestamp"))
            given = block.get("input")
            args = given if isinstance(given, dict) else {}
            if when is not None:
                open_calls[str(block.get("id"))] = (str(block.get("name") or "?"), str(args.get("command", "")), when)
        elif block.get("type") == "tool_result":
            key = str(block.get("tool_use_id"))
            started = open_calls.pop(key, None)
            if started is None or key in seen or not since <= started[2] <= until:
                continue
            seen.add(key)
            out.append(Call(str(row.get("sessionId") or path.stem), started[2], started[0], started[1],
                            bool(block.get("is_error")), _text(block.get("content"))))
    return out


def _new_row() -> Dict[str, Any]:
    return {"fails": 0, "sessions": set(), "days": collections.Counter(), "paired": 0, "changes": collections.Counter()}


def _failure(call: Call, kinds: List[str]) -> Optional[Tuple[str, str]]:
    """(target, template) of a failed call; ("", "") when it printed no error."""
    shell = call.tool == "Bash"
    if not call.failed and (not shell or LOG_READER.search(call.command)):
        return None
    line = error_line(call.text, soft=not call.failed)
    if line is None:
        return ("", "") if call.failed else None
    template = mask(re.sub(r"(String|followed by): .*", r"\1: …", line))
    return (attribute(line, kinds) if shell else call.tool), template


def scan(calls: List[Call], rows: Dict[Tuple[str, str], Dict[str, Any]], uses: Dict[str, collections.Counter],
         counts: collections.Counter) -> None:
    calls = sorted((c for c in calls if not (c.tool == "Bash" and "ccc_failure_mine" in c.command)), key=lambda c: c.when)
    kinds = [shapes(c.command) if c.tool == "Bash" else [] for c in calls]
    failures = [_failure(c, k) for c, k in zip(calls, kinds)]
    for i, (call, found) in enumerate(zip(calls, failures)):
        day = datetime.fromtimestamp(call.when, KST).date().isoformat()
        counts["calls"] += 1
        uses[ALL][day] += 1
        for kind in kinds[i] or [call.tool]:
            uses[kind][day] += 1
        if found is None:
            continue
        if not found[0]:
            counts["no_error_text"] += 1
            continue
        row = rows[found]
        row["fails"] += 1
        row["sessions"].add(call.session)
        row["days"][day] += 1
        for j in range(i + 1, min(i + 1 + PAIR_WINDOW, len(calls))):
            if failures[j] is None and calls[j].session == call.session and found[0] in kinds[j]:
                row["paired"] += 1
                row["changes"].update(change(call.command, calls[j].command, found[0]))
                break


def owner_text(content: Any) -> str:
    """What the owner typed in one bridge prompt; "" for anything the bridge or a job wrote."""
    text = _text(content).strip()
    if REPLY_HEAD.match(text):
        text = text.split("\n\n")[-1]  # the quoted message comes first
    elif text.startswith(("<", "[", "This session is being continued", "The user sent")):
        return ""
    text = "\n".join(x for x in text.splitlines() if not x.startswith(">")).strip()
    return "" if len(text) > OWNER_MAX or re.match(r"\d+\. ", text) else text  # "1. …" is a chosen option


def scan_owner(path: Path, since: float, until: float, seen: Set[str], rows: Dict[Tuple[str, str], Dict[str, Any]],
               uses: Dict[str, collections.Counter]) -> None:
    with open(path, encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            if '"sdk-py"' not in raw or '"user"' not in raw or "tool_result" in raw:
                continue
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            when, key = _epoch(row.get("timestamp")), "prompt:" + str(row.get("uuid"))
            if row.get("type") != "user" or row.get("entrypoint") != "sdk-py" or row.get("isMeta") or row.get("isSidechain") \
                    or when is None or not since <= when <= until or key in seen:
                continue
            seen.add(key)
            text = owner_text((row.get("message") or {}).get("content"))
            if not text:
                continue
            day = datetime.fromtimestamp(when, KST).date().isoformat()
            uses[OWNER][day] += 1
            for kind, pattern in OWNER_KINDS:
                if pattern.search(text):
                    found = rows[OWNER, kind]
                    found["fails"] += 1
                    found["sessions"].add((row.get("sessionId"), day))  # a bridge session lasts for weeks
                    found["days"][day] += 1


def correction_notes(since: float) -> Optional[int]:
    """Sessions (per day) that noted a correction in nunchi; None when there is no readable database."""
    path = Path(os.environ.get("NUNCHI_DB") or Path.home() / ".nunchi" / "facts.db")
    start = datetime.fromtimestamp(since, timezone.utc).isoformat()
    try:
        with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
            found = db.execute("SELECT COUNT(DISTINCT substr(created_at, 1, 10) || evidence) FROM peer_facts "
                               "WHERE kind = 'correction' AND created_at >= ?", (start,)).fetchone()
        return int(found[0])
    except sqlite3.Error:
        return None


def log_root() -> Path:
    base = os.environ.get("CLAUDE_HOME") or os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return Path(base) / "projects"


def node_report(root: Path, name: str, days: int, now: float) -> Dict[str, Any]:
    since = now - days * 86_400
    rows: Dict[Tuple[str, str], Dict[str, Any]] = collections.defaultdict(_new_row)
    uses: Dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    counts: collections.Counter = collections.Counter()
    seen: Set[str] = set()
    for path in sorted(root.glob("**/*.jsonl")):
        try:
            if path.stat().st_mtime < since:
                continue
            scan(read_calls(path, since, now, seen), rows, uses, counts)
            scan_owner(path, since, now, seen, rows, uses)
            counts["files"] += 1
        except OSError:
            counts["unreadable_files"] += 1
    start = datetime.fromtimestamp(since, KST).date()
    targets = {target for target, _ in rows} | {ALL}
    return {
        "schema": SCHEMA, "node": name, "since": start.isoformat(),
        "until": datetime.fromtimestamp(now, KST).date().isoformat(), "counts": dict(counts),
        "correction_notes": correction_notes(since),
        "uses": {t: dict(uses[t]) for t in sorted(targets) if uses.get(t)},
        "rows": sorted(({"target": t, "error": e, "fails": r["fails"], "sessions": len(r["sessions"]),
                         "days": dict(r["days"]), "paired": r["paired"], "changes": dict(r["changes"].most_common(6))}
                        for (t, e), r in rows.items()), key=lambda r: (r["target"] != OWNER, -r["fails"], r["target"], r["error"])),
        "rows_dropped": 0,
    }


def _offsets(days: Dict[str, int], start: date) -> str:
    return ",".join(f"{(date.fromisoformat(d) - start).days}:{n}" for d, n in sorted(days.items()))


def pack(report: Dict[str, Any], limit: int = MAX_JSON) -> str:
    """One line short enough for ccc_fleet_run.py. Rows that do not fit are counted, rarest first."""
    start = date.fromisoformat(report["since"])
    rows = [{**r, "days": _offsets(r["days"], start)} for r in report["rows"]]
    while True:
        kept = {r["target"] for r in rows} | {ALL}
        out = {**report, "rows": rows, "rows_dropped": len(report["rows"]) - len(rows),
               "uses": {t: _offsets(d, start) for t, d in report["uses"].items() if t in kept}}
        line = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
        if len(line) <= limit or not rows:
            return line
        rows = rows[:-max(1, len(rows) // 12)]


def _days(packed: Any, start: date) -> Dict[str, int]:
    if isinstance(packed, dict):
        return {str(k): int(v) for k, v in packed.items()}
    pairs = (item.split(":") for item in str(packed or "").split(",") if item)
    return {(start + timedelta(days=int(d))).isoformat(): int(n) for d, n in pairs}


def read_reports(handles: Iterable[TextIO]) -> List[Dict[str, Any]]:
    """Reports from any mix of text: every line that is a report counts, other lines are skipped."""
    found: Dict[str, Dict[str, Any]] = {}
    for handle in handles:
        for line in handle:
            if not line.lstrip().startswith("{") or SCHEMA not in line:
                continue
            report = json.loads(line)
            if report["node"] in found:
                raise ValueError(f"two reports name the node {report['node']!r}; pass --node on each machine")
            start = date.fromisoformat(report["since"])
            for row in report["rows"]:
                row["days"] = _days(row["days"], start)
            report["uses"] = {t: _days(d, start) for t, d in report["uses"].items()}
            found[report["node"]] = report
    return list(found.values())


def merge(reports: List[Dict[str, Any]]) -> Tuple[Dict[Tuple[str, str], Dict[str, Any]], Dict[str, collections.Counter]]:
    rows: Dict[Tuple[str, str], Dict[str, Any]] = {}
    uses: Dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for report in reports:
        for target, days in report["uses"].items():
            uses[target].update(days)
        for r in report["rows"]:
            m = rows.setdefault((r["target"], r["error"]), {
                "fails": 0, "sessions": 0, "nodes": set(), "days": collections.Counter(), "paired": 0,
                "changes": collections.Counter()})
            for key in ("fails", "sessions", "paired"):
                m[key] += r[key]
            m["nodes"].add(report["node"])
            m["days"].update(r["days"])
            m["changes"].update(r["changes"])
    return rows, uses


def load_fixes(path: Path) -> List[Dict[str, str]]:
    fixes = json.loads(path.read_text(encoding="utf-8"))["fixes"]
    for fix in fixes:
        missing = {"id", "target", "error", "since", "where", "ref"} - set(fix)
        if missing:
            raise ValueError(f"fix {fix.get('id', '?')!r} has no {', '.join(sorted(missing))}")
        date.fromisoformat(fix["since"])
        re.compile(fix["error"])
    return fixes


def check_fix(fix: Dict[str, str], rows: Dict[Tuple[str, str], Dict[str, Any]], uses: Dict[str, collections.Counter]) -> Dict[str, Any]:
    """Failures per use before and from the fix's date. No verdict while too little would be expected."""
    before = after = used_before = used_after = 0
    for (target, error), row in rows.items():
        if fnmatch.fnmatchcase(target, fix["target"]) and re.search(fix["error"], error):
            before += sum(n for d, n in row["days"].items() if d < fix["since"])
            after += sum(n for d, n in row["days"].items() if d >= fix["since"])
    for target, days in uses.items():
        if target == fix["target"] if ALL in (target, fix["target"]) else fnmatch.fnmatchcase(target, fix["target"]):
            used_before += sum(n for d, n in days.items() if d < fix["since"])
            used_after += sum(n for d, n in days.items() if d >= fix["since"])
    expected = before / used_before * used_after if used_before else 0.0
    if expected < EXPECTED_WITHOUT_FIX:
        state = "too early"
    elif after == 0:
        state = "held"
    else:
        state = "fewer" if after <= expected / 2 else "came back"
    return {"id": fix["id"], "where": fix["where"], "ref": fix["ref"], "since": fix["since"], "state": state,
            "before": before, "after": after, "expected_after": round(expected, 1)}


def fleet_report(reports: List[Dict[str, Any]], fixes: List[Dict[str, str]], expect: List[str]) -> Dict[str, Any]:
    rows, uses = merge(reports)
    have = {r["node"] for r in reports}
    known = [(f["target"], re.compile(f["error"]), f["id"]) for f in fixes]
    candidates = []
    aside: collections.Counter = collections.Counter()
    for (target, error), r in rows.items():
        if r["fails"] < MIN_FAILS or r["sessions"] < MIN_SESSIONS:
            continue
        reason = set_aside(target, error)
        if reason:
            aside[reason] += 1
            continue
        candidates.append({
            "target": target, "error": error, "fails": r["fails"], "sessions": r["sessions"], "nodes": len(r["nodes"]),
            "last": max(r["days"]), "paired": r["paired"], "changes": dict(r["changes"].most_common(4)),
            "look_at": hint(target, error),
            "fix": next((i for t, e, i in known if fnmatch.fnmatchcase(target, t) and e.search(error)), None)})
    candidates.sort(key=lambda c: (c["target"] != OWNER, -c["nodes"], -c["fails"], c["target"]))
    notes = {r["node"]: r.get("correction_notes") for r in reports}
    return {"schema": "ccc-failure-mine-fleet/1", "correction_notes": notes, "nodes": sorted(have), "missing_nodes": sorted(set(expect) - have),
            "rows_dropped": sum(r["rows_dropped"] for r in reports), "kinds": len(rows), "set_aside": dict(aside), "candidates": candidates,
            "fixes": [check_fix(f, rows, uses) for f in fixes]}


def _table(header: List[str], body: List[List[Any]]) -> List[str]:
    clean = [[str(x).replace("|", "\\|") for x in line] for line in body]
    return ["| " + " | ".join(header) + " |", "|" + "---|" * len(header), *("| " + " | ".join(x) + " |" for x in clean)]


def render_node(report: Dict[str, Any]) -> str:
    body = [[r["fails"], r["sessions"], r["target"], r["error"], r["paired"], ", ".join(r["changes"])]
            for r in report["rows"] if r["fails"] >= MIN_FAILS and r["sessions"] >= MIN_SESSIONS]
    head = f"{report['node']} {report['since']} ~ {report['until']}: {report['counts']} · {len(report['rows'])} kinds"
    return "\n".join([head, *_table(["fails", "sessions", "target", "error", "worked next", "what changed"], body)])


def render_fleet(report: Dict[str, Any], top: int) -> str:
    shown = report["candidates"][:top]
    out = [f"nodes read: {len(report['nodes'])} · kinds of failure: {report['kinds']} · "
           f"candidates (>= {MIN_FAILS} fails, >= {MIN_SESSIONS} sessions): {len(report['candidates'])}"]
    if report["missing_nodes"]:
        out.append(f"NOT READ: {', '.join(report['missing_nodes'])} — their failures are missing, not zero")
    if report["rows_dropped"]:
        out.append(f"{report['rows_dropped']} rare rows did not fit in a node's output")
    notes = [n for n in report["correction_notes"].values() if n is not None]
    out.append(f"sessions that noted a correction: {sum(notes)} on {len(notes)} nodes (read them on the node)")
    if report["set_aside"]:
        out.append("set aside: " + " · ".join(f"{k} {n}" for k, n in sorted(report["set_aside"].items())))
    out += ["", *_table(["nodes", "fails", "last", "target", "error", "worked next", "what changed", "look at", "fix"],
                        [[c["nodes"], c["fails"], c["last"][5:], c["target"], c["error"], c["paired"],
                          ", ".join(c["changes"]), c["look_at"], c["fix"] or "-"] for c in shown])]
    if len(shown) < len(report["candidates"]):
        out.append(f"… {len(report['candidates']) - len(shown)} more (--top 0 lists all)")
    if report["fixes"]:
        out += ["", *_table(["fix", "since", "where", "before", "after", "expected without fix", "state"],
                            [[f["id"], f["since"], f["where"], f["before"], f["after"], f["expected_after"], f["state"]]
                             for f in report["fixes"]])]
    return "\n".join(out)


def _run_node(args: argparse.Namespace) -> int:
    root = log_root()
    if not root.is_dir():
        print(f"no session logs at {root}", file=sys.stderr)
        return 1
    report = node_report(root, args.node, args.days, datetime.now(timezone.utc).timestamp())
    print(pack(report) if args.json else render_node(report))
    return 0


def _run_fleet(args: argparse.Namespace) -> int:
    handles = [sys.stdin if f == "-" else open(f, encoding="utf-8") for f in args.files]
    try:
        reports = read_reports(handles)
        fixes = load_fixes(args.fixes) if args.fixes.exists() else []
    except (ValueError, KeyError, TypeError) as exc:
        print(f"unreadable input: {exc}", file=sys.stderr)
        return 2
    finally:
        for handle in handles:
            if handle is not sys.stdin:
                handle.close()
    if not reports:
        print("no node report in the input", file=sys.stderr)
        return 2
    report = fleet_report(reports, fixes, [n for n in args.expect.split(",") if n])
    print(json.dumps(report, ensure_ascii=False) if args.json else render_fleet(report, args.top or len(report["candidates"])))
    return 1 if report["missing_nodes"] else 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    node = sub.add_parser("node", help="scan this account's session logs")
    node.add_argument("--days", type=int, default=30)
    node.add_argument("--node", default=os.environ.get("NODE") or os.environ.get("CCC_NODE") or socket.gethostname())
    node.add_argument("--json", action="store_true", help="one line for the fleet command")
    node.set_defaults(run=_run_node)
    fleet = sub.add_parser("fleet", help="merge node reports and check earlier fixes")
    fleet.add_argument("files", nargs="+", metavar="FILE", help="node reports, or - for stdin")
    fleet.add_argument("--fixes", type=Path, default=DEFAULT_FIXES)
    fleet.add_argument("--expect", default="", help="comma-separated nodes that must have reported")
    fleet.add_argument("--top", type=int, default=25, help="candidates to print; 0 = all")
    fleet.add_argument("--json", action="store_true")
    fleet.set_defaults(run=_run_fleet)
    args = parser.parse_args(argv)
    return int(args.run(args))


if __name__ == "__main__":
    raise SystemExit(main())
