#!/usr/bin/env python3
"""Run one read-only check script on several nodes at once, as the bridge account.

    ccc_fleet_run.py [--nodes a,b,c] [--timeout 50] CHECK.sh
    ccc_fleet_run.py --nodes a,b - <<'EOF'
    cat "$CLAUDE_HOME/state/self-update.installed-sha"
    EOF

The ssh account is not always the account the bridge runs as (#3219). Reading
the wrong home gives an old value without any error, so on every node the script
runs as the user and HOME of the running bridge process
(bridge/core/bridge_account.py) and gets:

    NODE         the name given to --nodes / the node table
    CLAUDE_HOME  <bridge home>/.claude — use it instead of ~/.claude
    CCC_REPO     the node's ccc-node checkout

A node that could not be checked is never mixed with a node that is fine: each
one is reported as 성공, 연결 실패, 시간 초과, 계정을 못 정함 or 실패, and the last
line counts them. Exit codes: 0 every node succeeded · 1 at least one did not ·
2 usage.

Node names come from --nodes, or from the first column of the node table that
fleet-ssh-mesh.sh uses (${CCC_FLEET_SSH_NODES:-~/.config/ccc/fleet-ssh-nodes}).
They are ssh aliases. The node equal to --self (default: $CCC_NODE, else the
short host name) runs without ssh.

READ-ONLY BY CONVENTION: this tool cannot tell a read from a write. Changing
anything on a node follows the normal approval rules, not this runner.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import os
import re
import secrets
import shlex
import socket
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

SSH = os.environ.get("CCC_FLEET_SSH", "ssh")
CONNECT_TIMEOUT = 12
MAX_SCRIPT = 64 * 1024
MAX_OUTPUT = 20_000
MAX_PARALLEL = 12
NODE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
EXIT_NO_CHECKOUT, EXIT_NO_ACCOUNT, EXIT_NO_SWITCH = 97, 98, 96
REASONS = {
    EXIT_NO_CHECKOUT: "계정을 못 정함: ccc-node 체크아웃 없음",
    EXIT_NO_ACCOUNT: "계정을 못 정함: 돌고 있는 브리지가 없거나 여럿",
    EXIT_NO_SWITCH: "계정을 못 정함: 브리지 계정으로 바꿀 권한 없음",
}

# Runs on the node. __NAMES__ are filled in by remote_program(); the marker is
# random per call, so output of the check cannot imitate it.
PROGRAM = r"""
set -u
export NODE=__NODE__
CCC_REPO=''
for dir in /opt/ccc-node "$HOME/ccc-node" /root/ccc-node; do
  if [ -f "$dir/bridge/core/bridge_account.py" ]; then CCC_REPO="$dir"; break; fi
done
[ -n "$CCC_REPO" ] || exit 97
export CCC_REPO
field() { python3 -B "$CCC_REPO/bridge/core/bridge_account.py" --field "$1" </dev/null 2>/dev/null; }
user="$(field user)"; home="$(field home)"
if [ -z "$user" ] || [ -z "$home" ]; then exit 98; fi
export CLAUDE_HOME="$home/.claude"
check="$(printf %s __SCRIPT__ | base64 -d)"
limit=''
if command -v timeout >/dev/null 2>&1; then limit='timeout -k 5 __TIMEOUT__'; fi
cd / || exit 1
if [ "$user" = "$(id -un)" ]; then
  echo "__MARK__ $user"
  HOME="$home" $limit bash -c "$check" </dev/null
elif [ "$(id -u)" = 0 ] && command -v runuser >/dev/null 2>&1; then
  echo "__MARK__ $user"
  runuser -u "$user" -- env HOME="$home" USER="$user" LOGNAME="$user" $limit bash -c "$check" </dev/null
else
  exit 96
fi
rc=$?
# Leading newline: the check's last line may not end with one.
printf '\n%s rc=%s\n' __MARK__ "$rc"
exit "$rc"
"""


class Result(NamedTuple):
    node: str
    status: str
    account: str
    output: str

    @property
    def ok(self) -> bool:
        return self.status == "성공"


def remote_program(node: str, script: bytes, timeout: int, mark: str) -> str:
    values = {
        "__NODE__": shlex.quote(node),
        "__SCRIPT__": base64.b64encode(script).decode(),
        "__TIMEOUT__": str(timeout),
        "__MARK__": mark,
    }
    return re.sub("|".join(values), lambda match: values[match[0]], PROGRAM)


def _clip(text: str) -> str:
    text = text.strip("\n")
    if len(text) <= MAX_OUTPUT:
        return text
    return f"{text[:MAX_OUTPUT]}\n(출력이 길어 {len(text) - MAX_OUTPUT}자를 잘랐음)"


def run_node(node: str, script: bytes, timeout: int, local: bool) -> Result:
    mark = f"ccc-fleet-{secrets.token_hex(8)}"
    command = ["bash", "-s"]
    if not local:
        command = [SSH, "-o", "BatchMode=yes", "-o", f"ConnectTimeout={CONNECT_TIMEOUT}", "--", node, "bash -s"]
    program = remote_program(node, script, timeout, mark).encode()
    code: int | None
    try:
        # The node ends the check itself after `timeout`; the margin covers the
        # connection and only matters when the node stops answering.
        done = subprocess.run(command, input=program, capture_output=True, timeout=timeout + CONNECT_TIMEOUT + 8, check=False)
        code, raw_out, raw_err = done.returncode, done.stdout, done.stderr
    except subprocess.TimeoutExpired as error:
        code, raw_out, raw_err = None, error.stdout or b"", error.stderr or b""
    except OSError as error:
        return Result(node, "연결 실패", "", str(error))

    account, finished, kept = "", None, []
    for line in raw_out.decode("utf-8", "replace").splitlines():
        if not line.startswith(mark):
            kept.append(line)
        elif line.startswith(f"{mark} rc="):
            finished = int(line.rpartition("=")[2])
        else:
            account = line[len(mark) + 1 :]
    output = _clip("\n".join(kept))
    if code is None or finished in (124, 137):  # 137: `timeout -k` had to kill it
        status = "시간 초과"
    elif finished is not None:
        status = "성공" if finished == 0 else f"실패 rc={finished}"
    elif not account and code in REASONS:
        status = REASONS[code]
    elif not account:
        status = "연결 실패"
    else:
        status = "실패: 결과를 받기 전에 끊김"
    errors = raw_err.decode("utf-8", "replace").strip()
    if errors and status != "성공":
        output = f"{output}\n[stderr] {errors[-600:]}".strip("\n")
    elif errors:
        # Shown for a success too: "2>/dev/null"-style silence hides wrong reads.
        output = f"{output}\n[stderr, 성공] {errors[-300:]}".strip("\n")
    return Result(node, status, account, output)


def table_nodes(path: Path) -> list[str]:
    rows = (line.split("#", 1)[0].split() for line in path.read_text(encoding="utf-8").splitlines())
    return [row[0] for row in rows if row]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run one read-only check on several nodes at once, as each node's bridge account."
    )
    parser.add_argument("script", help="check script, or - for stdin")
    parser.add_argument("--nodes", help="comma-separated ssh aliases (default: the fleet node table)")
    parser.add_argument("--timeout", type=int, default=50, help="seconds per node (default 50)")
    parser.add_argument("--self", dest="own", default=os.environ.get("CCC_NODE") or socket.gethostname().split(".")[0])
    args = parser.parse_args(argv)
    if not 1 <= args.timeout <= 600:
        parser.error("--timeout must be between 1 and 600")
    if args.nodes:
        nodes = [name.strip() for name in args.nodes.split(",") if name.strip()]
    else:
        table = Path(os.environ.get("CCC_FLEET_SSH_NODES") or Path.home() / ".config/ccc/fleet-ssh-nodes")
        try:
            nodes = table_nodes(table)
        except OSError:
            parser.error(f"no node table at {table}; pass --nodes a,b,c")
    nodes = list(dict.fromkeys(nodes))
    if not nodes:
        parser.error("no nodes given")
    bad = [name for name in nodes if not NODE_NAME.fullmatch(name)]
    if bad:
        parser.error(f"not a node name: {bad[0]!r}")
    try:
        script = sys.stdin.buffer.read() if args.script == "-" else Path(args.script).read_bytes()
    except OSError as error:
        parser.error(str(error))
    if not script.strip() or len(script) > MAX_SCRIPT or b"\0" in script:
        parser.error(f"the check script must be text of 1 to {MAX_SCRIPT} bytes")

    with concurrent.futures.ThreadPoolExecutor(MAX_PARALLEL) as pool:
        results = list(pool.map(lambda name: run_node(name, script, args.timeout, name == args.own), nodes))
    for result in results:
        print(f"## {result.node} [{result.status}]" + (f" 계정 {result.account}" if result.account else ""))
        print(result.output or "(출력 없음)")
    missed = [f"{result.node}({result.status})" for result in results if not result.ok]
    print(f"== 성공 {len(results) - len(missed)}/{len(results)}" + (f" · 확인 못 함: {', '.join(missed)}" if missed else ""))
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main())
