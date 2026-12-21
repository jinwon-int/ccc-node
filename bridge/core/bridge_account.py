#!/usr/bin/env python3
"""Which user and HOME does this node's bridge actually run as? (#3219)

Read-only resolver shared by ``node_status`` and ``scripts/ccc-bridge-account.sh``.
Fleet checks and rollouts used to target the ssh account's home. On a node
whose bridge runs as another user, that home is the wrong one: a cheat-sheet
check saw ``missing`` without failing, an MCP server was registered where the
main session never reads it, and ``node_status`` reported the bridge as not
running. The answer comes from the bridge process itself:

1. ``process`` — ``HOME`` from ``/proc/<pid>/environ`` (readable by the same
   user or root).
2. ``passwd`` — the uid from ``/proc/<pid>/status`` and its passwd entry, when
   the environment is not readable.
3. ``self`` — no running bridge: this process's own account. A caller that
   needs the bridge account must treat this as "not resolved".

Stdlib-only and free of repo imports, so it also runs piped to a peer:
``ssh <node> python3 - --field home < bridge/core/bridge_account.py``.
Nothing here writes, signals or execs anything. Only ``HOME``, ``USER``,
``LOGNAME`` and ``CCC_FRONTENDS`` are kept from a process environment; no
other variable is read into memory or printed.

Exit codes (same meaning as ``ccc-bridge-locate.sh``): 0 resolved from a
running bridge · 2 no running bridge (or none readable) — ``self`` fallback ·
4 several bridges on different accounts (ambiguous) · 1 usage.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

PROC_ROOT_ENV = "CCC_BRIDGE_ACCOUNT_PROC_ROOT"
DEFAULT_PROC_ROOT = "/proc"
EXIT_RESOLVED = 0
EXIT_SELF = 2
EXIT_AMBIGUOUS = 4
_KEPT_ENVIRON = ("HOME", "USER", "LOGNAME", "CCC_FRONTENDS")
_READ_LIMIT = 1 << 20
FIELDS = ("user", "uid", "home", "source", "pid")


def _getpwuid(uid: int) -> Any:
    """passwd entry for ``uid`` or None (no pwd module, or no entry)."""

    try:
        import pwd
    except ImportError:  # pragma: no cover - non-POSIX
        return None
    try:
        return pwd.getpwuid(uid)
    except (KeyError, OverflowError):
        return None


def _usable_path(value: Any) -> bool:
    """An absolute, single-line path — safe to print as ``key=value``."""

    return (
        isinstance(value, str)
        and value.startswith("/")
        and all(ch.isprintable() for ch in value)
    )


def _read_bounded(path: Path) -> bytes | None:
    try:
        with path.open("rb") as handle:
            data = handle.read(_READ_LIMIT + 1)
    except OSError:
        return None
    return None if len(data) > _READ_LIMIT else data


def _status_uid(path: Path) -> int | None:
    """Effective uid from a ``/proc/<pid>/status`` file."""

    data = _read_bounded(path)
    if data is None:
        return None
    for line in data.decode("utf-8", "replace").splitlines():
        if line.startswith("Uid:"):
            fields = line.split()
            if len(fields) >= 3 and fields[2].isdigit():
                return int(fields[2])
            return None
    return None


def _kept_environ(path: Path) -> dict[str, str]:
    """The allow-listed variables of a ``/proc/<pid>/environ`` file."""

    data = _read_bounded(path)
    if not data:
        return {}
    kept: dict[str, str] = {}
    for item in data.split(b"\0"):
        name, sep, value = item.partition(b"=")
        if not sep:
            continue
        key = name.decode("utf-8", "replace")
        if key in _KEPT_ENVIRON:
            kept[key] = value.decode("utf-8", "replace")
    return kept


def resolve_account(pid: Any, *, proc_root: str | os.PathLike[str] = DEFAULT_PROC_ROOT) -> dict[str, Any] | None:
    """The account a running process uses, or None when it cannot be read.

    Returns ``{pid, uid, user, home, source, frontends}``; ``source`` is
    ``process`` (environ HOME) or ``passwd`` (uid's passwd home).
    ``frontends`` is the process's ``CCC_FRONTENDS`` or None — for callers
    that read the frontend list; it is not printed by the CLI.
    """

    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    base = Path(proc_root) / str(pid)
    uid = _status_uid(base / "status")
    if uid is None:
        return None
    environ = _kept_environ(base / "environ")
    entry = _getpwuid(uid)
    user = getattr(entry, "pw_name", None) or environ.get("USER") or environ.get("LOGNAME") or str(uid)
    home = environ.get("HOME")
    if _usable_path(home):
        source = "process"
    elif entry is not None and _usable_path(entry.pw_dir):
        home, source = entry.pw_dir, "passwd"
    else:
        return None
    if not all(ch.isprintable() and not ch.isspace() for ch in user):
        user = str(uid)
    return {
        "pid": pid,
        "uid": uid,
        "user": user,
        "home": home,
        "source": source,
        "frontends": environ.get("CCC_FRONTENDS"),
    }


def self_account(env: Any = None) -> dict[str, Any]:
    """This process's own account (the ``self`` fallback)."""

    environment = os.environ if env is None else env
    uid = os.geteuid() if hasattr(os, "geteuid") else -1
    entry = _getpwuid(uid) if uid >= 0 else None
    home = str(environment.get("HOME", "") or "")
    if not _usable_path(home):
        home = getattr(entry, "pw_dir", "") or str(Path.home())
    user = getattr(entry, "pw_name", None) or str(environment.get("USER", "") or uid)
    return {"pid": None, "uid": uid, "user": user, "home": home, "source": "self", "frontends": None}


def is_bridge_argv(argv: list[str]) -> bool:
    """``<…python…> [args] -m telegram_bot …`` — the bridge entry point.

    Same rule as ``ccc-bridge-locate.sh`` (a python interpreter followed by
    ``-m telegram_bot``), matched on argv tokens so a shell whose command
    string merely mentions it is not a bridge.
    """

    for index in range(len(argv) - 1):
        if argv[index] == "-m" and argv[index + 1] == "telegram_bot":
            return any("python" in os.path.basename(token) for token in argv[:index])
    return False


def find_bridge_pids(proc_root: str | os.PathLike[str] = DEFAULT_PROC_ROOT) -> list[int]:
    """PIDs of running bridges visible under ``proc_root`` (sorted)."""

    root = Path(proc_root)
    try:
        entries = list(root.iterdir())
    except OSError:
        return []
    own = os.getpid()
    found: list[int] = []
    for entry in entries:
        if not entry.name.isdigit() or int(entry.name) == own:
            continue
        data = _read_bounded(entry / "cmdline")
        if not data:
            continue
        argv = [part.decode("utf-8", "replace") for part in data.split(b"\0") if part]
        if is_bridge_argv(argv):
            found.append(int(entry.name))
    return sorted(found)


def resolve(
    *,
    proc_root: str | os.PathLike[str] | None = None,
    env: Any = None,
) -> tuple[dict[str, Any], int]:
    """(account, exit code) for this node's bridge — see the module docstring."""

    environment = os.environ if env is None else env
    root = proc_root or str(environment.get(PROC_ROOT_ENV, "") or "") or DEFAULT_PROC_ROOT
    pids = find_bridge_pids(root)
    accounts = [account for account in (resolve_account(pid, proc_root=root) for pid in pids) if account]
    if not accounts:
        return self_account(environment), EXIT_SELF
    distinct = {(account["uid"], account["home"]) for account in accounts}
    if len(distinct) > 1 or len(accounts) < len(pids):
        # Two bridges on different accounts, or one we cannot read: no single
        # answer is safe to deploy to.
        return {
            "source": "ambiguous",
            "pids": pids,
            "candidates": [_public(account) for account in accounts],
        }, EXIT_AMBIGUOUS
    account = dict(accounts[0])
    account["pids"] = [item["pid"] for item in accounts]
    return account, EXIT_RESOLVED


def _public(account: dict[str, Any]) -> dict[str, Any]:
    return {key: account.get(key) for key in FIELDS}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ccc-bridge-account",
        description="Print the user and HOME this node's bridge runs as (read-only).",
    )
    parser.add_argument("--json", action="store_true", help="one JSON object instead of key=value lines")
    parser.add_argument(
        "--field",
        choices=FIELDS,
        help="print only this value; prints nothing unless resolved from a running bridge",
    )
    parser.add_argument(
        "--allow-self",
        action="store_true",
        help="with --field: also print the self fallback (no running bridge)",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as exit_:
        # argparse exits 2 on a usage error; 2 means "self fallback" here.
        return 0 if exit_.code in (0, None) else 1
    account, code = resolve()
    if args.field:
        if code == EXIT_RESOLVED or (code == EXIT_SELF and args.allow_self):
            value = account.get(args.field)
            print("" if value is None else value)
        return code
    if args.json:
        payload = account if code == EXIT_AMBIGUOUS else _public(account)
        json.dump({**payload, "exit": code}, sys.stdout, sort_keys=True)
        sys.stdout.write("\n")
        return code
    if code == EXIT_AMBIGUOUS:
        print("source=ambiguous")
        for candidate in account["candidates"]:
            print(f"candidate=pid:{candidate['pid']} user:{candidate['user']} home:{candidate['home']}")
        print(f"pids={','.join(str(pid) for pid in account['pids'])}")
        return code
    for key in FIELDS:
        value = account.get(key)
        print(f"{key}={'' if value is None else value}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
