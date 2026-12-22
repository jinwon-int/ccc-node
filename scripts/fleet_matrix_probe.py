#!/usr/bin/env python3
"""Body-free Matrix frontend probe. Transmitted over SSH by fleet-matrix-watch.sh."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import time
from urllib.parse import quote

# A bridge health snapshot keeps `service.state == "degraded"` from the moment
# an agent turn fails until the next turn succeeds. On a quiet channel that can
# be days (2026-10-02: one provider timeout minutes after the daily watch pinned
# a node as DEGRADED until someone wrote to its room; ccc-node#2098). Once the
# failure is older than this and the transport (sync DB) is ready, the node is
# reported OK with the reason `degraded-stale-error` instead of DEGRADED — a
# *new* failure inside the window is still DEGRADED, and a transport problem
# always wins.
STALE_ERROR_SECS = 3600


def _timestamp(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _agent_error_is_stale(data: dict, now: float, max_error_age: int) -> bool:
    """True when the degraded state is explained only by an old agent failure."""
    agent = data.get("agent")
    service = data.get("service")
    if not isinstance(agent, dict) or not isinstance(service, dict):
        return False
    last_error = agent.get("last_error")
    reason = service.get("reason")
    if not isinstance(last_error, str) or not last_error or not isinstance(reason, str):
        return False
    # The service reason must be the agent failure itself (`Danso: <error>`),
    # not some other degradation that merely coincides with an old error.
    if last_error not in reason:
        return False
    failed_at = _timestamp(agent.get("last_error_at"))
    if failed_at is None or now - failed_at <= max_error_age:
        return False
    succeeded_at = _timestamp(agent.get("last_ok_at"))
    return succeeded_at is None or succeeded_at <= failed_at


# The Matrix frontend keeps a body-free rapid-crash record next to health.json
# (bridge/core/matrix/lifecycle.py CrashBudget). A `streak` of this many rapid
# unclean exits in a row means the unit is crash-looping: on 2026-10-01 one node
# restarted 957 times on a DNS failure and every daily watch saw a fresh
# process that had not yet written health.json, so the verdict read
# `UNVERIFIED health-pid` instead of naming the outage (ccc-node#2141).
CRASH_LOOP_STREAK = 2
CRASH_BUDGET_FILENAME = "crash-budget.json"
# CCC_PROCESS_CRASH_WINDOW_SECONDS (bridge/crash-policy.env). The streak only
# describes the current run while that run is younger than this: a streak below
# the alert threshold is never reset once a run turns stable (mark_stable keeps
# it), so an old run with `streak: 2` is a recovered process, not a crash loop.
# `started_at` includes the back-off delay, so a run still sleeping before it
# serves has a future timestamp and counts as young.
CRASH_WINDOW_SECS = 60


def _crash_streak(data_dir: Path, now: float) -> int:
    """Rapid unclean exits before a run still inside the crash window; else 0."""
    path = data_dir / CRASH_BUDGET_FILENAME
    try:
        if path.stat().st_size > 64 * 1024:
            return 0
        record = json.loads(path.read_text())
    except (OSError, ValueError):
        return 0
    if not isinstance(record, dict) or record.get("running") is not True:
        return 0
    streak = record.get("streak")
    started = record.get("started_at")
    if isinstance(streak, bool) or not isinstance(streak, int):
        return 0
    if isinstance(started, bool) or not isinstance(started, (int, float)):
        return 0
    if now - started >= CRASH_WINDOW_SECS:
        return 0
    return max(0, streak)


def _pid_mismatch(
    proc_root: Path, data_dir: Path, recorded: object, now: float
) -> tuple[str, str]:
    """Classify a running Matrix process whose pid is not the one in health.json."""
    if _crash_streak(data_dir, now) >= CRASH_LOOP_STREAK:
        return "DOWN", "crash-loop"
    writer_alive = (
        isinstance(recorded, int)
        and not isinstance(recorded, bool)
        and recorded > 0
        and (proc_root / str(recorded)).exists()
    )
    if writer_alive:
        # Another live process owns this health.json — a second writer.
        return "UNVERIFIED", "health-pid"
    # The writer is gone and its successor has not reported yet: a restart.
    return "UNVERIFIED", "health-pid-restarting"


def _fields(path: Path) -> list[bytes] | None:
    try:
        return [part for part in path.read_bytes().split(b"\0") if part]
    except (OSError, ValueError):
        return None


def _is_bridge(argv: list[bytes]) -> bool:
    return b"--path" in argv and any(
        argv[i : i + 2] == [b"-m", b"telegram_bot"] for i in range(len(argv) - 1)
    )


def _matrix_processes(proc_root: Path) -> tuple[list[tuple[int, list[bytes]]], bool]:
    declared: list[tuple[int, list[bytes]]] = []
    in_unit: list[tuple[int, list[bytes]]] = []
    uncertain = False
    try:
        processes = list(proc_root.iterdir())
    except OSError:
        return [], True
    for proc in processes:
        if not proc.name.isdigit():
            continue
        argv = _fields(proc / "cmdline")
        if not argv or not _is_bridge(argv):
            continue
        env = _fields(proc / "environ")
        try:
            cgroup = (proc / "cgroup").read_text(errors="replace")
        except OSError:
            cgroup = ""
        if env and b"CCC_CHANNEL=matrix" in env:
            declared.append((int(proc.name), env))
        elif any(line.endswith("/ccc-matrix-bridge.service") for line in cgroup.splitlines()):
            in_unit.append((int(proc.name), env or []))
        elif env is None and not cgroup:
            uncertain = True
    # Cgroup only as a fallback, as in fleet_hande_probe.py: a bridge session's children share it.
    return declared or in_unit, uncertain


# Matrix → 「한데」 cut-over (#2682). A node whose operator-owned frontend list
# `~/.claude/frontends` (#2346/#2348; the probing account's home, as for the
# Telegram marker in fleet-bridge-watch.sh) exists and does not name `matrix`,
# and that has no autostart registration left for the Matrix unit, retired the
# channel on purpose: `RETIRED frontends`, which fleet_watch_state.py treats as
# normal. Absence is softened only when BOTH hold — a list that names matrix,
# no list at all, or a list that dropped matrix while the unit is still enabled
# (a half-done retirement that a reboot or self-update would revive) all stay
# `DOWN no-process`. CCC_FRONTENDS / CCC_FRONTENDS_FILE are deliberately not
# read: the probe runs in a fresh ssh login, never the bridge's environment.
# On 2026-11-06 a passed retirement canary paged `DOWN <node> channel=matrix`.
UNIT = "ccc-matrix-bridge.service"
PREFIX = os.environ.get("PREFIX", "/data/data/com.termux/files/usr")


def frontends_name_matrix(path: Path) -> bool | None:
    """Whether the frontend list names matrix; None when there is no readable list."""
    try:
        if not path.is_file() or path.stat().st_size > 64 * 1024:
            return None
        text = path.read_text(errors="replace")
    except OSError:
        return None
    names: list[str] = []
    for line in text.splitlines():
        line = line.split("#", 1)[0]
        for sep in "\t\r,":
            line = line.replace(sep, " ")
        names.extend(line.split())
    return "matrix" in names


def autostart_registered(roots: list[Path], runit_dir: Path) -> bool:
    """Whether anything would still start the Matrix unit on boot or self-update."""
    if runit_dir.is_dir() and not (runit_dir / "down").exists():
        return True
    for root in roots:
        if any((root / "etc/systemd/system").glob(f"*.wants/{UNIT}")):
            return True
        for home in [root / "root", *sorted((root / "home").glob("*"))]:
            if any((home / ".config/systemd/user").glob(f"*.wants/{UNIT}")):
                return True
    return False


def retired(frontends: Path, roots: list[Path], runit_dir: Path) -> bool:
    return frontends_name_matrix(frontends) is False and not autostart_registered(roots, runit_dir)


def _env_value(env: list[bytes], name: bytes) -> Path | None:
    values = [entry.partition(b"=")[2] for entry in env if entry.startswith(name + b"=")]
    if len(values) != 1:
        return None
    path = Path(os.fsdecode(values[0]))
    return path if path.is_absolute() else None


def _db_health(
    env: list[bytes], now: float, max_age: int, process_started: float
) -> tuple[str, str]:
    config_path = _env_value(env, b"CCC_MATRIX_CONFIG_PATH")
    if config_path is None:
        return "UNVERIFIED", "matrix-config"
    try:
        if config_path.stat().st_size > 1024 * 1024:
            return "UNVERIFIED", "matrix-config"
        config = json.loads(config_path.read_text())
        state_dir = Path(config["state_directory"])
        if not state_dir.is_absolute():
            return "UNVERIFIED", "matrix-config"
        db_path = state_dir / "inbox.sqlite3"
        with sqlite3.connect(f"file:{quote(str(db_path))}?mode=ro", uri=True, timeout=2) as db:
            row = db.execute("SELECT value FROM meta WHERE key='health'").fetchone()
        data = json.loads(row[0]) if row else None
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        return "UNVERIFIED", "matrix-db"
    if not isinstance(data, dict):
        return "UNVERIFIED", "matrix-db"
    updated = data.get("updated")
    if not isinstance(updated, (int, float)) or abs(now - updated) > max_age:
        return "UNVERIFIED", "matrix-db-stale"
    if updated < process_started - 2:
        return "UNVERIFIED", "matrix-db-before-process"
    state = data.get("state")
    if state == "ready":
        return "OK", "db-ready"
    if state == "network-retry":
        return "DEGRADED", "db-network-retry"
    if state == "stopped":
        return "DOWN", "db-stopped"
    return "UNVERIFIED", "matrix-db-state"


def probe(
    proc_root: Path, *, now: float | None = None, max_age: int = 120,
    max_error_age: int = STALE_ERROR_SECS,
    frontends: Path | None = None, roots: list[Path] | None = None,
    runit_dir: Path | None = None,
) -> tuple[str, str]:
    matches, uncertain = _matrix_processes(proc_root)
    if len(matches) > 1:
        return "UNVERIFIED", "multiple-processes"
    if not matches:
        if uncertain:
            return "UNVERIFIED", "process-inspection"
        if retired(
            frontends if frontends is not None
            else Path(os.environ.get("HOME", "/nonexistent")) / ".claude/frontends",
            roots if roots is not None else [Path("/")],
            runit_dir if runit_dir is not None else Path(PREFIX) / "var/service/ccc-matrix-bridge",
        ):
            return "RETIRED", "frontends"
        return "DOWN", "no-process"

    pid, env = matches[0]
    data_dir = _env_value(env, b"BOT_DATA_DIR")
    if data_dir is None:
        return "UNVERIFIED", "data-directory"
    observed = time.time() if now is None else now
    health = data_dir / "health.json"
    try:
        stat = health.stat()
        if stat.st_size > 1024 * 1024:
            return "UNVERIFIED", "health-size"
        stale = abs(observed - stat.st_mtime) > max_age
        data = json.loads(health.read_text())
    except (OSError, ValueError):
        return "UNVERIFIED", "health-unreadable"
    if not isinstance(data, dict) or not isinstance(data.get("process"), dict):
        return "UNVERIFIED", "health-shape"
    process = data["process"]
    if process.get("pid") != pid:
        return _pid_mismatch(proc_root, data_dir, process.get("pid"), observed)
    try:
        started = datetime.fromisoformat(process["started_at"].replace("Z", "+00:00")).timestamp()
    except (KeyError, AttributeError, ValueError):
        return "UNVERIFIED", "health-started"
    db_status, db_reason = _db_health(env, observed, max_age, started)
    service = data.get("service")
    state = service.get("state") if isinstance(service, dict) else None
    # The reporter ticks while Matrix transport is retrying. Its process and
    # agent health can say available even as meta.health says network-retry.
    # Recent transport state is therefore required for every OK verdict.
    if not stale and state == "degraded":
        if db_status == "OK" and _agent_error_is_stale(data, observed, max_error_age):
            return "OK", "degraded-stale-error"
        return "DEGRADED", "health-degraded"
    if not stale and state == "unavailable":
        return "DOWN", "health-unavailable"
    return db_status, db_reason


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--proc-root", type=Path, default=Path("/proc"))
    parser.add_argument("--stale-error-secs", type=int, default=STALE_ERROR_SECS)
    args = parser.parse_args()
    status, reason = probe(args.proc_root, max_error_age=args.stale_error_secs)
    print(f"MATRIX_STATUS={status}")
    print(f"MATRIX_REASON={reason}")
    print("PROBE_COMPLETE=1")


if __name__ == "__main__":
    main()
