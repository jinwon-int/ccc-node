#!/usr/bin/env python3
"""Run one command with a GitHub token that covers one repository and dies with it (#3070 P5).

    ccc-gh-app-run.py --repo jinwon-int/REPO --scope read|issue-comment|pr-author --task ID -- gh …

The relay node mints the token (ccc-relay-gate gh-app-mint, docs/gh-app-credential.md). It is given
to the command as GH_TOKEN and to git through a credential helper, is never printed or written to
disk, and is revoked when the command ends. The node's own `gh` login is hidden from the command, so
a missing permission fails instead of falling back to the long-lived token.

Exit: the command's own exit code · 64 usage · 69 relay half not reachable · 75 no token given.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import urllib.request

ARG_RE = re.compile(r"[A-Za-z0-9@._:/=+,-]+")  # what ccc-relay-gate accepts
API = "https://api.github.com"
HIDDEN = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
# The helper reads GH_TOKEN when git asks, so the token is in no argument and no config value.
HELPER = ('!f() { [ "$1" = get ] || exit 0; echo username=x-access-token; '
          'printf "password=%s\\n" "$GH_TOKEN"; }; f')
GIT_CONFIG = (
    ("credential.https://github.com.helper", ""),  # an empty value drops the helpers set before it
    ("credential.https://github.com.helper", HELPER),
    ("http.https://github.com/.extraheader", ""),
    ("url.https://github.com/.insteadOf", "git@github.com:"),
    ("url.https://github.com/.insteadOf", "ssh://git@github.com/"),
)


def die(message: str, code: int) -> None:
    print(f"ccc-gh-app-run: {message}", file=sys.stderr)
    raise SystemExit(code)


def relay(target: str, *words: str) -> subprocess.CompletedProcess:
    timeout = os.environ.get("CCC_RELAY_SSH_TIMEOUT", "8")
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout}", target,
                           "ccc-relay-gate", *words], stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=120, check=False)


def mint(args: argparse.Namespace) -> dict:
    words = (args.repo, args.scope, args.task, args.node)
    if not all(ARG_RE.fullmatch(w) and ".." not in w for w in words):
        die("an argument has a character the relay gate refuses", 64)
    try:
        if relay(args.ssh_target, "version").returncode:
            die(f"ccc-relay-gate is not reachable on {args.ssh_target} (docs/service-control.md)", 69)
        done = relay(args.ssh_target, "gh-app-mint", *words)
    except (OSError, subprocess.TimeoutExpired) as exc:
        die(f"relay call failed ({type(exc).__name__})", 69)
    if done.returncode in (65, 66):
        die("the relay node does not have the gh-app-mint half (docs/gh-app-credential.md)", 69)
    try:
        answer = json.loads(done.stdout)
    except ValueError:
        answer = {}
    if done.returncode or not answer.get("ok") or not answer.get("token"):
        # Never echo stdout: only the fixed reason code.
        die(f"no token: {answer.get('reason') or f'relay exit {done.returncode}'}", 75)
    return answer


def child_env(token: str, config_dir: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in HIDDEN}
    env.update(GH_TOKEN=token, GH_CONFIG_DIR=config_dir, GIT_TERMINAL_PROMPT="0")
    try:
        count = int(env.get("GIT_CONFIG_COUNT") or 0)
    except ValueError:
        count = 0
    for key, value in GIT_CONFIG:
        env[f"GIT_CONFIG_KEY_{count}"], env[f"GIT_CONFIG_VALUE_{count}"] = key, value
        count += 1
    env["GIT_CONFIG_COUNT"] = str(count)
    return env


def revoke(token: str) -> bool:
    request = urllib.request.Request(
        os.environ.get("CCC_GH_APP_API", API) + "/installation/token", method="DELETE",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "gh-app-run"})
    try:
        with urllib.request.urlopen(request, timeout=20) as answer:
            return answer.status == 204
    except OSError:
        return False


def run(command: list[str], env: dict) -> int:
    child: subprocess.Popen | None = None
    stopped = 0

    def forward(number, _frame):
        nonlocal stopped
        stopped = number
        if child is not None and child.poll() is None:
            child.send_signal(number)

    # Handled before the child starts, so a stop request never skips the revocation.
    for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(number, forward)
    try:
        child = subprocess.Popen(command, env=env)
    except OSError as exc:
        print(f"ccc-gh-app-run: cannot start {command[0]}: {exc.strerror}", file=sys.stderr)
        return 127
    if stopped:
        child.send_signal(stopped)
    code = child.wait()
    return 128 - code if code < 0 else code


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Run a command with a short-lived, one-repository GitHub token.")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--scope", required=True, choices=("read", "issue-comment", "pr-author"))
    parser.add_argument("--task", required=True, help="what this is for, e.g. ccc-node-3070 (goes in the relay record)")
    parser.add_argument("--node", default=socket.gethostname().split(".")[0].lower())
    parser.add_argument("--ssh-target", default=os.environ.get("CCC_RELAY_SSH_TARGET", "relay"))
    if "--" not in argv or argv[-1] == "--":
        parser.error("put the command after --")
    cut = argv.index("--")
    args = parser.parse_args(argv[:cut])
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*", args.ssh_target):
        die("invalid SSH target", 64)
    grant = mint(args)
    config_dir = ""
    try:
        config_dir = tempfile.mkdtemp(prefix="ccc-gh-app-")
        return run(argv[cut + 1:], child_env(grant["token"], config_dir))
    finally:
        if config_dir:
            shutil.rmtree(config_dir, ignore_errors=True)
        if not revoke(grant["token"]):
            print(f"ccc-gh-app-run: the token was not revoked; it expires at {grant['expires_at']}", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
