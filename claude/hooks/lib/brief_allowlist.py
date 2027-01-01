#!/usr/bin/env python3
"""PreToolUse allow-list for a work-board brief run (ccc-node#2955).

A brief run is an unattended headless session that works through one node's
brief. Node settings may allow every shell command, so the sentence "do not
merge or deploy" in the brief is not a barrier. This hook is: it is loaded
only for that run (``scripts/board-brief-run.sh`` passes it with
``claude --settings``) and denies every tool call that is not on this list.

Allowed — Bash only, and only ONE simple command with no shell operator
(``;`` ``&&`` ``|`` ``>`` ``<`` ``&`` parentheses), no backtick, no ``$`` and
no line break, of these shapes:

  python3 <scripts dir>/ccc-work-board.py my-brief --node N [--page P]
  python3 <scripts dir>/ccc_issue_status.py show --repo ORG/R --issue N
  python3 <scripts dir>/ccc_issue_status.py set  --repo ORG/R --issue N --waiting … [--node --due --next --note --replace --dry-run]
  gh issue view|comment|close N --repo ORG/R [listed options]
  gh issue list --repo ORG/R [listed options]
  gh pr view|checks N --repo ORG/R [listed options]
  gh pr list --repo ORG/R [listed options]

Every option is checked against a per-command list (an unknown option is a
denial), ``--repo`` is required and must be a repository of the organisation
named in ``CCC_BRIEF_ORG``, and an issue or PR is named by number only (no
URL). So the run cannot write to another organisation, read a local file into
a comment (``--body-file``), swap the binary a helper executes (``--gh-bin``,
``--wiki-agent-bin``), or reach ``gh api`` / ``gh pr merge``.

Everything else is denied: Read/Grep/Glob (the brief arrives on stdin; the run
needs no local file), Write/Edit, every other tool, ``git``, ``ssh``,
``systemctl``, ``rm`` … Unreadable input is denied too (fail closed). A denial
prints the Claude Code PreToolUse decision JSON; an allowed call prints
nothing. The hook always exits 0. With ``CCC_BRIEF_GUARD_LOG`` set it appends
one line per decision — time, tool, allow/deny, refusal reason — and never the
command or its arguments.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

FORBIDDEN_TEXT = ("`", "$", "\n", "\r", "\x00")
OPERATOR_CHARS = set("();<>|&")
REPO_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
ORG_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")

# option -> takes a value
_JSON = {"--json": True, "--jq": True, "-q": True}
_REPO = {"--repo": True, "-R": True}
_LIST = {**_REPO, **_JSON, "--state": True, "-s": True, "--search": True, "-S": True, "--limit": True, "-L": True,
         "--label": True, "-l": True, "--author": True, "-A": True, "--assignee": True, "-a": True}
GH_SPECS: Dict[Tuple[str, str], Tuple[Dict[str, bool], int]] = {
    # (group, subcommand): (options, number of positional arguments)
    ("issue", "view"): ({**_REPO, **_JSON, "--comments": False, "-c": False}, 1),
    ("issue", "list"): (_LIST, 0),
    ("issue", "comment"): ({**_REPO, "--body": True, "-b": True}, 1),
    ("issue", "close"): ({**_REPO, "--comment": True, "-c": True, "--reason": True, "-r": True}, 1),
    ("pr", "view"): ({**_REPO, **_JSON, "--comments": False, "-c": False}, 1),
    ("pr", "list"): ({**_LIST, "--base": True, "-B": True, "--head": True, "-H": True}, 0),
    ("pr", "checks"): ({**_REPO, **_JSON, "--required": False}, 1),
}
SCRIPT_SPECS: Dict[Tuple[str, str], Dict[str, bool]] = {
    ("ccc-work-board.py", "my-brief"): {"--node": True, "--page": True},
    ("ccc_issue_status.py", "show"): {"--repo": True, "--issue": True},
    ("ccc_issue_status.py", "set"): {"--repo": True, "--issue": True, "--waiting": True, "--node": True,
                                     "--due": True, "--next": True, "--note": True, "--dry-run": False,
                                     # edits only this account's newest marker line (#2955); no raw comment edit
                                     "--replace": False},
}
NEEDS_REPO = {("ccc_issue_status.py", "show"), ("ccc_issue_status.py", "set")}


def script_dirs() -> List[Path]:
    """Folders a helper script may be run from: this checkout's ``scripts/`` and
    any extra absolute folders in CCC_BRIEF_SCRIPT_DIRS (``:``-separated)."""
    here = Path(__file__).resolve()
    dirs = [here.parents[3] / "scripts"] if len(here.parents) > 3 else []
    for raw in (os.environ.get("CCC_BRIEF_SCRIPT_DIRS") or "").split(":"):
        if raw.startswith("/"):
            dirs.append(Path(raw))
    out = []
    for d in dirs:
        try:
            out.append(d.resolve())
        except OSError:
            continue
    return out


def split_simple(command: str) -> Tuple[Optional[List[str]], str]:
    """argv of one simple command, or (None, reason)."""
    if not command or not command.strip():
        return None, "empty command"
    if any(tok in command for tok in FORBIDDEN_TEXT):
        return None, "a backtick, a `$`, or a line break is not allowed (write one plain line)"
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return None, "unbalanced quotes"
    for tok in tokens:
        if tok and set(tok) <= OPERATOR_CHARS:
            return None, f"shell operator {tok!r}"
    return tokens, ""


def parse_options(args: List[str], spec: Dict[str, bool]) -> Tuple[Optional[Dict[str, str]], List[str], str]:
    """(options, positionals, "") or (None, [], reason). Unknown options are refused."""
    opts: Dict[str, str] = {}
    positional: List[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("-") and arg != "-":
            name, eq, inline = arg.partition("=")
            if name not in spec:
                return None, [], f"option {name} is not allowed here"
            if spec[name]:
                if eq:
                    value = inline
                elif i + 1 < len(args):
                    i += 1
                    value = args[i]
                else:
                    return None, [], f"option {name} needs a value"
                opts[name] = value
            else:
                if eq:
                    return None, [], f"option {name} takes no value"
                opts[name] = ""
        else:
            positional.append(arg)
        i += 1
    return opts, positional, ""


def repo_ok(value: Optional[str]) -> str:
    org = os.environ.get("CCC_BRIEF_ORG") or ""
    if not ORG_NAME.match(org):
        return "CCC_BRIEF_ORG is not set, so no repository is allowed"
    if not value:
        return "--repo is required"
    owner, _, name = value.partition("/")
    if owner != org or not REPO_NAME.match(name):
        return f"--repo must be a repository of {org}"
    return ""


def _gh(argv: List[str]) -> str:
    key = (argv[1], argv[2]) if len(argv) >= 3 else None
    if key not in GH_SPECS:
        return "only `gh issue view|list|comment|close` and `gh pr view|list|checks` are allowed"
    spec, want = GH_SPECS[key]
    opts, positional, why = parse_options(argv[3:], spec)
    if opts is None:
        return why
    if len(positional) != want or any(not p.isdigit() for p in positional):
        return "name the issue or PR by number only" if want else "this command takes no positional argument"
    return repo_ok(opts.get("--repo") or opts.get("-R"))


def _python(argv: List[str]) -> str:
    if len(argv) < 3 or not argv[1].startswith("/"):
        return "python3 needs an absolute allowed script path and a subcommand"
    try:
        real = Path(argv[1]).resolve()
    except OSError:
        return "the script path cannot be resolved"
    key = (real.name, argv[2])
    if real.parent not in script_dirs() or key not in SCRIPT_SPECS:
        return "only `ccc-work-board.py my-brief` and `ccc_issue_status.py show|set` from the ccc-node scripts folder are allowed"
    spec = SCRIPT_SPECS[key]
    opts, positional, why = parse_options(argv[3:], spec)
    if opts is None:
        return f"{why} (allowed: {' '.join(spec)})"
    if positional:
        # Name the form that works: `show … 12` was retried as is until the run gave up (#2907).
        fix = "; name the issue as `--issue <number>`" if "--issue" in spec else ""
        return "this command takes no positional argument" + fix
    return repo_ok(opts.get("--repo")) if key in NEEDS_REPO else ""


def check_bash(command: str) -> str:
    """"" when the command is allowed, else the reason it is not."""
    argv, why = split_simple(command)
    if argv is None:
        return why
    if not argv:
        return "empty command"
    if argv[0] == "gh":
        return _gh(argv)
    if argv[0] == "python3":
        return _python(argv)
    if "=" in argv[0]:
        return "an environment assignment before the command is not allowed"
    return f"{Path(argv[0]).name[:40]!r} is not on the brief-run allow-list"


def decide(event: dict) -> str:
    tool = event.get("tool_name")
    if not isinstance(tool, str) or not tool:
        return "no tool name"
    if tool != "Bash":
        return f"tool {tool} is not on the brief-run allow-list"
    tool_input = event.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return "no command"
    return check_bash(command)


def _mark_seen() -> None:
    """Leave proof that the hook ran, for the wrapper's after-run check."""
    path = os.environ.get("CCC_BRIEF_GUARD_SEEN") or ""
    if path.startswith("/"):
        try:
            with open(path, "a", encoding="utf-8"):
                pass
        except OSError:
            pass


def _log(tool: object, reason: str) -> None:
    """One body-free line per decision for the pilot's numbers: time, tool,
    allow/deny and the refusal reason. Never the command or its arguments."""
    path = os.environ.get("CCC_BRIEF_GUARD_LOG") or ""
    if not path.startswith("/"):
        return
    row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "tool": str(tool or "")[:40],
           "decision": "deny" if reason else "allow", "reason": reason[:120]}
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def main() -> int:
    _mark_seen()
    tool: object = ""
    try:
        event = json.loads(sys.stdin.read() or "")
        tool = event.get("tool_name") if isinstance(event, dict) else ""
        reason = decide(event) if isinstance(event, dict) else "event is not an object"
    except (ValueError, TypeError):
        reason = "unreadable hook input"
    _log(tool, reason)
    if reason:
        json.dump({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": "brief run (ccc-node#2955): " + reason + ". This run may only inspect issues "
                                        "and PRs of the fleet organisation, comment, close issues and set status "
                                        "markers, one plain command at a time.",
        }}, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
