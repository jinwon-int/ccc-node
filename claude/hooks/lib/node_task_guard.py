#!/usr/bin/env python3
"""PreToolUse guard for a node-task run the owner started with ``ok`` (scripts/node_task_start.py).

The owner's ``ok`` covers one issue, up to a branch and a pull request. The run
needs a real shell for that, so — unlike the brief run's allow-list (#2955) —
this is a deny-list for the steps that stay the owner's: merging, queueing,
approving, releasing, deploying, restarting, reaching other hosts, changing the
node's own schedule or settings, and writing outside the run's work folder.

It is a speed bump against a mistake or an instruction hidden in an issue, not a
sandbox: a shell can always be made to hide a command. The wrapper therefore
also checks afterwards that this hook was seen at all.

Loaded for one run only, with ``claude --settings``. Unreadable input is denied.
With ``CCC_TASK_GUARD_LOG`` set it appends one line per decision — time, tool,
allow/deny, reason — never the command.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

ALLOWED_TOOLS = frozenset({"Bash", "Read", "Grep", "Glob", "Edit", "Write", "NotebookEdit", "TodoWrite", "TaskCreate",
                           "TaskUpdate", "TaskList", "TaskGet", "Skill", "ToolSearch"})
WRITE_TOOLS = {"Edit": "file_path", "Write": "file_path", "NotebookEdit": "notebook_path"}

# Where a command word can stand: the start of a line, after a separator or `$(`,
# inside `sh -c "…"`, or after a wrapper such as env/timeout/xargs. An argument
# ("grep systemctl docs/") does not count. A path before the name does.
_CMD = (r"(?:^|[;&|(`\n]|-c\s+['\"]|\b(?:env|nohup|exec|time|command|timeout\s+\S+|xargs\b[^;&|\n]*?)\s)"
        r"\s*(?:\w+=\S*\s+)*(?:\S*/)?")
_END = r"(?=[\s'\");|&]|$)"
DENY = tuple((re.compile(pattern, re.I), reason) for pattern, reason in (
    (r"\bgh\s+pr\s+(?:merge|review|ready)\b", "merging, reviewing or un-drafting a PR"),
    (r"enqueuePullRequest|mergePullRequest|enablePullRequestAutoMerge|addPullRequestReview|--auto\b", "queueing, merging or approving"),
    (r"approve-(?:via|deployment)|merge-via-relay|repo-hygiene-via-relay|ccc-relay-gate|CCC_EXPLICIT_USER_APPROVAL", "the approval helpers"),
    (r"\bgh\s+(?:release|secret|variable|workflow|run\s+(?:rerun|cancel|delete)|repo\s+(?:delete|edit|archive|create)|auth|ssh-key|gpg-key)\b",
     "a release, workflow, secret or repository setting"),
    (r"\bgh\s+api\b(?=[\s\S]*(?:\s-X\s*(?!GET\b)\w+|--method[ =](?!GET\b)\w+|\bmutation\b))", "a writing gh api call"),
    # fields make gh api a POST unless GET is asked for
    (r"\bgh\s+api\b(?![\s\S]*(?:-X\s*GET\b|--method[ =]GET\b))(?=[\s\S]*(?:\s-[fF]\s|--(?:raw-)?field\b|--input\b))", "a writing gh api call"),
    (r"\bgit\s+push\b(?=[\s\S]*(?:\s(?:\S*:)?(?:refs/heads/)?(?:main|master|stable)(?:\s|$)|--mirror|--delete|\s:\S|--tags|--all))",
     "pushing to a protected branch, deleting refs or pushing tags"),
    (r"\bgit\s+push\b(?=[\s\S]*(?:\s-f\b|--force(?!-with-lease)))", "a force push without a lease"),
    (_CMD + r"(?:ssh|scp|sftp|rsync|telnet|nc|ncat|adb|tailscale)" + _END, "reaching another host or device"),
    (_CMD + r"(?:systemctl|systemd-run|service|launchctl|sv|initctl|reboot|shutdown|poweroff|crontab|at|batch)" + _END, "services, timers or power"),
    (_CMD + r"(?:docker|podman|kubectl)" + _END, "containers"),
    (_CMD + r"(?:sudo|su|doas|passwd|visudo|chattr|mount|umount)" + _END, "privileged system changes"),
    (r"agent[-_]cron(?:\.sh|\.py)?\s+(?:add|edit|remove|enable|disable|run|scheduler)\b|detached_jobs\.py\s+schedule|ccc-sudo-window", "the node's own schedule"),
    (r"setup\.sh\b(?![^\n;&|]*--dry-run)|self[-_]update", "installing onto the node"),
    (r"\brm\s+(?:-\w+\s+)*(?:/|~|\$HOME)(?:\s|/?\*|$)|\bmkfs\b|\bdd\s+[^\n]*\bof=/dev/", "a destructive file command"),
    (r"(?:\.env\b|/secrets?/|id_(?:rsa|ed25519)|\.pem\b|/credentials?\b|hosts\.yml)", "a credential file"),
))


def _inside(path: str, root: str) -> bool:
    try:
        target = Path(path).expanduser()
        target = (target if target.is_absolute() else Path(root) / target).resolve()
        return target == Path(root).resolve() or Path(root).resolve() in target.parents
    except (OSError, RuntimeError, ValueError):
        return False


def decide(event: dict, workdir: str) -> str:
    """"" to allow, otherwise the reason."""
    tool = event.get("tool_name")
    if not isinstance(tool, str) or not tool:
        return "no tool name"
    if tool not in ALLOWED_TOOLS:
        return f"tool {tool[:40]} is not used in a task run"
    data = event.get("tool_input")
    if not isinstance(data, dict):
        return "no tool input"
    if tool in WRITE_TOOLS:
        path = data.get(WRITE_TOOLS[tool])
        if not isinstance(path, str) or not workdir or not _inside(path, workdir):
            return "writing outside the run's work folder"
        return ""
    if tool == "Bash":
        command = data.get("command")
        if not isinstance(command, str):
            return "no command"
        for pattern, reason in DENY:
            if pattern.search(command):
                return reason
    return ""


def _touch(path: str) -> None:
    if path.startswith("/"):
        try:
            with open(path, "a", encoding="utf-8"):
                pass
        except OSError:
            pass


def _log(tool: object, reason: str) -> None:
    path = os.environ.get("CCC_TASK_GUARD_LOG") or ""
    if not path.startswith("/"):
        return
    row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "tool": str(tool or "")[:40],
           "decision": "deny" if reason else "allow", "reason": reason[:120]}
    try:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def main() -> int:
    _touch(os.environ.get("CCC_TASK_GUARD_SEEN") or "")
    tool: object = ""
    try:
        event = json.loads(sys.stdin.read() or "")
        tool = event.get("tool_name") if isinstance(event, dict) else ""
        reason = decide(event, os.environ.get("CCC_TASK_WORKDIR") or "") if isinstance(event, dict) else "event is not an object"
    except (ValueError, TypeError):
        reason = "unreadable hook input"
    _log(tool, reason)
    if reason:
        json.dump({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": f"node task run: {reason} is not covered by the owner's ok. The ok covers one issue up to a "
                                        "branch and a pull request. Do not work around this; say in the final answer what is left.",
        }}, sys.stdout, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
