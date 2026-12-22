#!/usr/bin/env python3
"""main-model-switch: switch the bridges' main Claude model in one place (#2557).

Replaces the node-local ``apply.sh`` scripts that each model switch used to
hand-roll. One of those (2026-10-27, #2571) moved the Matrix env file into
``retired/`` while ``ccc-hande-bridge.service`` -- whose drop-ins
``install-hande-bridge.sh`` copies from Matrix -- still required it, and the
hande bridge stayed down for 14.7 h on its next restart.

What it changes (only paths are ever printed, never env file contents):

* Targets: every ``ccc-*-bridge.service.d/`` under ``--systemd-dir`` holding a
  main drop-in, ``z...-main-*.conf`` with any number of leading ``z`` (older
  hand-rolled switches added more ``z`` each time; #3094). No channel list is
  hard-coded. A unit that ``systemctl is-enabled`` reports ``disabled`` or
  ``masked`` and that is not active is a retired bridge: it is skipped and
  reported, its drop-ins untouched (#3113; its stale main drop-in used to make
  the plan collide with the live unit's). ``--include-disabled`` keeps it in
  scope. A unit whose state systemctl cannot report stays in scope.
* The drop-in that is switched is the EFFECTIVE one: systemd reads a unit's
  drop-ins in file-name order and a later ``EnvironmentFile`` overrides an
  earlier one, so the last env file that sets ``ANTHROPIC_MODEL`` decides the
  model. A unit whose effective model does not come from a main drop-in, or
  comes from an env file outside ``--env-dir``, is refused (exit 2, nothing
  changed) rather than switched in a place that has no effect. Earlier files
  that also set the model are listed as ``shadowed`` and left as they are.
* For the env file in ``--env-dir`` that the effective drop-in references: a
  new ``<channel>-<slug>.env`` copy with only ``ANTHROPIC_MODEL``,
  ``CLAUDE_CODE_EFFORT_LEVEL`` and ``CCC_MODEL_LABEL`` substituted (0600).
  EVERY effective main drop-in that pointed at the old file -- the hande
  clone of the Matrix drop-in included -- is rewritten to
  ``<same z prefix>-main-<slug>.conf`` pointing at the new file; the old
  drop-in moves to ``<backup>/retired/``. Other drop-ins are never touched.
  A slug whose file name would sort before a shadowed drop-in is refused, and
  after ``daemon-reload`` the effective env file is checked again before
  anything else happens (else everything is rolled back, exit 1).
* ``"model"`` in ``<claude-dir>/settings.json`` / ``settings.local.json``
  (only when the key is already there), and per-chat ``model`` (+ ``effort``
  when pinned) in each ``<bridge-data-dir>/sessions.json`` entry whose model
  starts with ``claude-`` and whose provider is claude (or unset).
* ``systemctl daemon-reload``; an old env file moves to ``<backup>/retired/``
  only when ``env-file-guard.py users <old>`` exits 0, otherwise it is kept and
  reported. ``env-file-guard.py check`` must pass before (else nothing is
  changed) and after (else everything is rolled back, exit 1).

Nothing is restarted by default: the restart commands for the active target
units are printed. A unit is pending when ``/proc/<MainPID>/environ`` differs
from the target in ``ANTHROPIC_MODEL``, ``CLAUDE_CODE_EFFORT_LEVEL`` or
``CCC_MODEL_LABEL`` -- an effort-only switch needs a restart too (#3135).
``--restart`` waits for ``bridge-idle-gate.py`` to report idle (bounded by
``--idle-timeout``), restarts, and verifies the same three values. A failed
restart is reported (exit 1) together with the rollback command; it is not
rolled back automatically.

Claude Code applies the ``env`` block of ``<claude-dir>/settings.json`` /
``settings.local.json`` over its process environment at start, so an
``env.ANTHROPIC_MODEL`` or ``env.CLAUDE_CODE_EFFORT_LEVEL`` there overrides
what the bridge passes, and ``/proc/<pid>/environ`` (read before that) cannot
show it. The plan refuses (exit 2, nothing changed) when such a key differs
from the target, and warns when it equals the target (#3135).

Every touched file is copied to ``<backup-root>/main-<slug>-<node>-<ts>/files``
and listed in ``manifest.json`` (paths only); ``--rollback <dir>`` restores
them, reloads systemd and re-runs the guard check.

The A2A worker model (``A2A_CLAUDE_MODEL``, ``/etc/default/a2a-*``) is out of
scope and never touched.

Usage:
  main-model-switch.py --model <id> --effort <level> --label <text> --slug <slug> --dry-run
  main-model-switch.py --model <id> --effort <level> --label <text> --slug <slug> [--restart]
  main-model-switch.py --rollback <backup-dir>

``SYSTEMCTL`` overrides the systemctl binary (tests use a fake one).
Exit codes: 0 done (or nothing to do), 1 failed / rolled back / restart not
verified, 2 usage or preflight error (nothing changed).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
GUARD = HERE / "env-file-guard.py"
IDLE_GATE = HERE / "bridge-idle-gate.py"
SCHEMA = "ccc.main-model-switch.v1"
MAIN_PREFIX = "zzzzzzzzzzzzzz-main-"  # what this tool writes on a node with no main drop-in history
# A main drop-in: any run of leading "z", then "-main-". Hand-rolled switches
# before this tool lengthened the run to sort later, so 14 is not a given (#3094).
MAIN_RE = re.compile(r"^(z+-main-)(.+)\.conf$")
MAIN_GLOB = "z*-main-*.conf"
UNIT_DIR_GLOB = "ccc-*-bridge.service.d"
MODEL_KEY = "ANTHROPIC_MODEL"
EFFORT_KEY = "CLAUDE_CODE_EFFORT_LEVEL"
LABEL_KEY = "CCC_MODEL_LABEL"
# Live values a restart must bring in line with the target (#3135).
LIVE_KEYS = (MODEL_KEY, EFFORT_KEY, LABEL_KEY)
# settings.json "env" keys Claude Code applies over the bridge's environment.
SETTINGS_ENV_KEYS = (MODEL_KEY, EFFORT_KEY)
DEFAULT_DATA_DIRS = ("~/.telegram_bot", "~/.ccc-matrix", "~/.ccc-hande")
SYSTEMCTL_TIMEOUT_S = 60.0

EXIT_OK, EXIT_FAIL, EXIT_USAGE = 0, 1, 2

_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}$")
_EFFORT = re.compile(r"^[a-z]{2,16}$")
_LABEL_FORBIDDEN = re.compile(r"[\x00-\x1f\x7f\"'\\$`]")
_ASSIGN = re.compile(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)(\s*=\s*)(.*)$")
_ENVFILE = re.compile(r"^(\s*EnvironmentFile\s*=\s*)(-?)(\S.*?)\s*$")
_ENVFILE_RESET = re.compile(r"^\s*EnvironmentFile\s*=\s*$")


class SwitchError(RuntimeError):
    """A precondition or step failed; the message is path-only."""


def say(message: str) -> None:
    print(f"main-model-switch: {message}", flush=True)


def warn(message: str) -> None:
    print(f"main-model-switch: WARN {message}", file=sys.stderr, flush=True)


# ---- systemctl / helper scripts ---------------------------------------------------


def systemctl(*args: str) -> subprocess.CompletedProcess:
    cmd = [os.environ.get("SYSTEMCTL") or "systemctl", *args]
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=SYSTEMCTL_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(cmd, 255, "", str(exc))


RETIRED_ENABLEMENT = frozenset({"disabled", "masked"})


def retired_state(unit: str) -> str | None:
    """``disabled``/``masked`` when the unit is switched off and not running.

    Anything else -- enabled, static, active, or a state systemctl cannot
    report -- returns None and keeps the unit in scope (#3113).
    """
    enablement = systemctl("is-enabled", unit).stdout.strip()
    if enablement not in RETIRED_ENABLEMENT:
        return None
    if systemctl("is-active", unit).stdout.strip() == "active":
        return None
    return enablement


def daemon_reload() -> bool:
    proc = systemctl("daemon-reload")
    if proc.returncode != 0:
        warn(f"systemctl daemon-reload failed (exit {proc.returncode})")
    return proc.returncode == 0


def run_guard(*args: str) -> subprocess.CompletedProcess:
    """Run the repo's env-file-guard.py; its output is path-only by contract."""
    cmd = [sys.executable, str(GUARD), *args]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(cmd, 2, "", str(exc))


def relay(proc: subprocess.CompletedProcess, prefix: str = "  guard: ") -> None:
    for line in (proc.stdout + proc.stderr).splitlines():
        if line.strip():
            print(f"{prefix}{line}", flush=True)


# ---- file helpers -----------------------------------------------------------------


def atomic_write(path: Path, text: str, mode: int, owner: tuple[int, int] | None = None) -> None:
    """Write ``text`` to ``path`` via a same-directory temp file and rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), mode)
            if owner is not None and os.geteuid() == 0:
                os.fchown(handle.fileno(), *owner)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def file_meta(path: Path) -> tuple[int, tuple[int, int]]:
    st = path.stat()
    return st.st_mode & 0o7777, (st.st_uid, st.st_gid)


def dump_json(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


# ---- env files and drop-ins -------------------------------------------------------


def _quote(value: str, old_value: str) -> str:
    style = old_value[:1] if old_value[:1] in {'"', "'"} else ""
    if not style and re.search(r"[\s#;]", value):
        style = '"'
    return f"{style}{value}{style}"


def rewrite_env(text: str, values: dict[str, str]) -> str:
    """Substitute the switch keys in env ``text``; other lines stay byte-identical."""
    lines = text.splitlines(keepends=True)
    seen: set[str] = set()
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        match = _ASSIGN.match(body)
        if not match or match.group(2) not in values:
            continue
        prefix, key, equals, old_value = match.groups()
        lines[index] = (
            f"{prefix}{key}{equals}{_quote(values[key], old_value.strip())}{line[len(body):]}"
        )
        seen.add(key)
    if MODEL_KEY not in seen:
        raise SwitchError("env file has no ANTHROPIC_MODEL line")
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    for key in values:
        if key not in seen:
            lines.append(f"{key}={_quote(values[key], '')}\n")
    return "".join(lines)


def env_sets_model(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    return any(
        (m := _ASSIGN.match(line)) and m.group(2) == MODEL_KEY for line in text.splitlines()
    )


def new_env_path(old: Path, slug: str, env_dir: Path) -> Path:
    channel = old.name.split("-", 1)[0] if "-" in old.name else old.stem
    return env_dir / f"{channel}-{slug}.env"


@dataclass
class MainDropIn:
    unit: str
    path: Path
    text: str
    model_env: Path
    prefix: str = MAIN_PREFIX
    # (env file, file referencing it) pairs that also set the model but are
    # read earlier, i.e. have no effect. Reported, never changed.
    shadowed: list[tuple[Path, Path]] = field(default_factory=list)


def _env_refs(text: str, env_dir: Path) -> list[Path]:
    refs = []
    for line in text.splitlines():
        match = _ENVFILE.match(line)
        if match:
            ref = Path(os.path.normpath(match.group(3)))
            if ref.parent == env_dir:
                refs.append(ref)
    return refs


def ordered_env_refs(unit_dir: Path) -> list[tuple[Path, Path]]:
    """(env file, file that references it) in the order systemd applies them.

    The unit file first, then its drop-ins in file-name order; an empty
    ``EnvironmentFile=`` resets what came before, as in systemd. Only
    ``--systemd-dir`` is read: a drop-in under /run or /usr/lib is not seen.
    """
    unit_file = unit_dir.with_name(unit_dir.name[: -len(".d")])
    sources = [unit_file] if unit_file.is_file() else []
    sources += sorted(unit_dir.glob("*.conf"), key=lambda path: path.name)
    refs: list[tuple[Path, Path]] = []
    for source in sources:
        try:
            text = source.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            if _ENVFILE_RESET.match(line):
                refs.clear()
                continue
            match = _ENVFILE.match(line)
            if match:
                refs.append((Path(os.path.normpath(match.group(3))), source))
    return refs


def model_refs(unit_dir: Path) -> list[tuple[Path, Path]]:
    """The ordered refs whose env file sets the model; the LAST one is in effect."""
    return [(env, source) for env, source in ordered_env_refs(unit_dir) if env_sets_model(env)]


def discover(
    systemd_dir: Path, env_dir: Path, include_disabled: bool = False
) -> list[MainDropIn]:
    found = []
    for unit_dir in sorted(systemd_dir.glob(UNIT_DIR_GLOB)):
        if not any(MAIN_RE.match(path.name) for path in unit_dir.glob("*.conf")):
            continue
        unit = unit_dir.name[: -len(".d")]
        state = None if include_disabled else retired_state(unit)
        if state:
            say(f"{unit}: {state} and not active; skipped, drop-ins left as they are "
                "(--include-disabled to switch it too)")
            continue
        refs = model_refs(unit_dir)
        if not refs:
            warn(f"{unit_dir}: no EnvironmentFile sets {MODEL_KEY}; skipped")
            continue
        env, source = refs[-1]
        match = MAIN_RE.match(source.name) if source.parent == unit_dir else None
        if match is None:
            raise SwitchError(
                f"{unit}: the effective {MODEL_KEY} comes from {source}, which is not a main "
                f"drop-in ({MAIN_GLOB}); a switched main drop-in would have no effect"
            )
        if env.parent != env_dir:
            raise SwitchError(f"{unit}: the effective model env file {env} is outside {env_dir}")
        text = source.read_text(encoding="utf-8")
        if len({ref for ref in _env_refs(text, env_dir) if env_sets_model(ref)}) > 1:
            raise SwitchError(f"{source}: more than one model env file referenced")
        shadowed = [pair for pair in refs[:-1] if pair != (env, source)]
        found.append(MainDropIn(unit, source, text, env, match.group(1), shadowed))
    return found


def render_dropin(old_text: str, mapping: dict[Path, Path], header: list[str]) -> str:
    body = []
    for line in old_text.splitlines():
        if line.lstrip().startswith(("#", ";")):
            continue
        match = _ENVFILE.match(line)
        if match:
            ref = Path(os.path.normpath(match.group(3)))
            if ref in mapping:
                line = f"{match.group(1)}{match.group(2)}{mapping[ref]}"
        body.append(line)
    while body and not body[0].strip():
        body.pop(0)
    return "\n".join([*header, *body]) + "\n"


# ---- planning ---------------------------------------------------------------------


@dataclass
class Write:
    path: Path
    text: str
    mode: int
    owner: tuple[int, int] | None
    note: str


@dataclass
class Plan:
    units: list[str] = field(default_factory=list)
    writes: list[Write] = field(default_factory=list)
    retire_dropins: list[Path] = field(default_factory=list)
    old_envs: list[Path] = field(default_factory=list)
    shadowed: list[str] = field(default_factory=list)
    # unit drop-in dir -> the env file that must be in effect after the switch
    expect: dict[Path, Path] = field(default_factory=dict)

    def empty(self) -> bool:
        return not (self.writes or self.retire_dropins or self.old_envs)


def _plan_envs(plan: Plan, mains: list[MainDropIn], args: argparse.Namespace) -> dict:
    values = {MODEL_KEY: args.model, EFFORT_KEY: args.effort, LABEL_KEY: args.label}
    mapping: dict[Path, Path] = {}
    for old in sorted({m.model_env for m in mains}):
        new = new_env_path(old, args.slug, args.env_dir)
        if new in mapping.values():
            raise SwitchError(f"two env files would both become {new}")
        mapping[old] = new
        old_text = old.read_text(encoding="utf-8")
        new_text = rewrite_env(old_text, values)
        _, owner = file_meta(old)
        if new != old:
            plan.old_envs.append(old)
            note = f"env {old.name} -> {new.name}" + (" (replaces existing)" if new.exists() else "")
        elif new_text != old_text:
            note = f"env {old.name}: update in place"
        else:
            continue
        plan.writes.append(Write(new, new_text, 0o600, owner, note))
    return mapping


def _dropin_header(args: argparse.Namespace, backup_dir: Path) -> list[str]:
    return [
        "# ccc-node #2557: main model drop-in written by scripts/main-model-switch.py",
        f"# model={args.model} effort={args.effort} label={args.label} slug={args.slug}",
        f"# backup: {backup_dir}",
        f"# rollback: python3 {Path(__file__).resolve()} --rollback {backup_dir}",
    ]


def _plan_dropins(
    plan: Plan, mains: list[MainDropIn], mapping: dict, args: argparse.Namespace, backup_dir: Path
) -> None:
    header = _dropin_header(args, backup_dir)
    for main in mains:
        plan.units.append(main.unit)
        target = main.path.parent / f"{main.prefix}{args.slug}.conf"
        plan.expect[main.path.parent] = mapping[main.model_env]
        for env, source in main.shadowed:
            plan.shadowed.append(f"{main.unit}: {source} -> {env}")
            # Drop-ins apply in name order: the new file must still come last.
            if source.parent == target.parent and source.name > target.name:
                raise SwitchError(
                    f"{main.unit}: {target.name} would be read before {source.name}, which also "
                    f"sets {MODEL_KEY}; pick another --slug or remove that drop-in first"
                )
        if main.path == target and mapping[main.model_env] == main.model_env:
            say(f"{main.unit}: already on {target.name}")
            continue
        _, owner = file_meta(main.path)
        note = f"{main.unit}: {main.path.name} -> {target.name} ({mapping[main.model_env].name})"
        plan.writes.append(
            Write(target, render_dropin(main.text, mapping, header), 0o644, owner, note)
        )
        if main.path != target:
            plan.retire_dropins.append(main.path)


def _check_settings_env(path: Path, data: dict, args: argparse.Namespace) -> None:
    """Refuse a switch that a settings ``env`` block would silently override (#3135)."""
    env = data.get("env")
    if not isinstance(env, dict):
        return
    target = {MODEL_KEY: args.model, EFFORT_KEY: args.effort}
    for key in SETTINGS_ENV_KEYS:
        if key not in env:
            continue
        if env[key] != target[key]:
            raise SwitchError(
                f"{path}: env.{key} overrides the bridge's {key} when Claude Code starts and"
                " differs from the target -- remove that key (the bridge env is the source)"
                " and re-run"
            )
        warn(f"{path}: env.{key} pins the target value; a later switch will need it removed")


def _plan_settings(plan: Plan, args: argparse.Namespace) -> None:
    for name in ("settings.json", "settings.local.json"):
        path = args.claude_dir / name
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            warn(f"{path}: not readable JSON; skipped")
            continue
        if not isinstance(data, dict):
            continue
        _check_settings_env(path, data, args)
        if "model" not in data or data["model"] == args.model:
            continue
        data["model"] = args.model
        mode, owner = file_meta(path)
        plan.writes.append(Write(path, dump_json(data), mode, owner, f"{path}: model"))


def _update_sessions(data: dict, model: str, effort: str) -> int:
    changed = 0
    for entry in data.values():
        if not isinstance(entry, dict):
            continue
        current = entry.get("model")
        if not (isinstance(current, str) and current.startswith("claude-")):
            continue
        if entry.get("provider") not in (None, "claude"):
            continue
        before = dict(entry)
        entry["model"] = model
        if "effort" in entry:
            entry["effort"] = effort
        changed += entry != before
    return changed


def _plan_sessions(plan: Plan, args: argparse.Namespace) -> None:
    for data_dir in args.bridge_data_dirs:
        path = Path(os.path.expanduser(data_dir)) / "sessions.json"
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            warn(f"{path}: not readable JSON; skipped")
            continue
        if not isinstance(data, dict):
            continue
        changed = _update_sessions(data, args.model, args.effort)
        if changed:
            mode, owner = file_meta(path)
            note = f"{path}: {changed} claude chat(s)"
            plan.writes.append(Write(path, dump_json(data), mode, owner, note))


def build_plan(args: argparse.Namespace, backup_dir: Path) -> Plan:
    plan = Plan()
    mains = discover(args.systemd_dir, args.env_dir, args.include_disabled)
    if not mains:
        raise SwitchError(f"no {UNIT_DIR_GLOB}/{MAIN_GLOB} under {args.systemd_dir}")
    mapping = _plan_envs(plan, mains, args)
    _plan_dropins(plan, mains, mapping, args, backup_dir)
    _plan_settings(plan, args)
    _plan_sessions(plan, args)
    return plan


# ---- backup manifest and rollback -------------------------------------------------


class Manifest:
    def __init__(self, backup_dir: Path, meta: dict):
        self.dir = backup_dir
        self.data = {"schema": SCHEMA, **meta, "status": "in-progress", "entries": []}

    @classmethod
    def load(cls, backup_dir: Path) -> "Manifest":
        manifest = cls(backup_dir, {})
        manifest.data = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
        if manifest.data.get("schema") != SCHEMA:
            raise SwitchError(f"{backup_dir}/manifest.json: unknown schema")
        return manifest

    def record(self, path: Path, action: str) -> dict:
        entry: dict = {"path": str(path), "action": action, "backup": None}
        if path.exists():
            rel = Path("files") / str(path).lstrip("/")
            (self.dir / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, self.dir / rel)
            mode, owner = file_meta(path)
            entry.update(backup=str(rel), mode=mode, uid=owner[0], gid=owner[1])
        self.data["entries"].append(entry)
        return entry

    def save(self, status: str | None = None) -> None:
        if status:
            self.data["status"] = status
        atomic_write(self.dir / "manifest.json", dump_json(self.data), 0o600)

    def retire(self, path: Path, sub: str = "") -> Path:
        dest = self.dir / "retired" / sub / path.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(dest))
        return dest


def restore(manifest: Manifest) -> list[str]:
    """Put every recorded path back the way it was; returns failures (paths)."""
    failed = []
    for entry in reversed(manifest.data.get("entries", [])):
        path = Path(entry["path"])
        try:
            if entry.get("backup"):
                source = (manifest.dir / entry["backup"]).resolve()
                if manifest.dir.resolve() not in source.parents:
                    raise SwitchError(f"backup path escapes {manifest.dir}")
                owner = (entry["uid"], entry["gid"])
                atomic_write(path, source.read_text(encoding="utf-8"), entry["mode"], owner)
            elif path.exists():
                path.unlink()
        except (OSError, SwitchError, KeyError) as exc:
            failed.append(f"{path} ({type(exc).__name__})")
    return failed


def rollback(manifest: Manifest, reason: str) -> int:
    say(f"rolling back from {manifest.dir} ({reason})")
    failed = restore(manifest)
    for item in failed:
        warn(f"could not restore {item}")
    reloaded = daemon_reload()
    check = run_guard("check")
    relay(check)
    manifest.save("rolled-back" if not failed else "rollback-incomplete")
    ok = not failed and reloaded and check.returncode == 0
    say("rollback " + ("complete" if ok else "INCOMPLETE -- inspect the paths above"))
    return EXIT_OK if ok else EXIT_FAIL


# ---- restart ----------------------------------------------------------------------


def process_data_dir(proc_root: Path, pid: int) -> Path | None:
    """The idle gate's own lookup, so both tools agree on one data dir (#3268)."""
    spec = importlib.util.spec_from_file_location("bridge_idle_gate", IDLE_GATE)
    if spec is None or spec.loader is None:
        return None
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    return gate.process_data_dir(proc_root, pid)


def unit_main_pid(unit: str, proc_root: Path) -> tuple[int, Path | None]:
    """MainPID and data dir: the unit's Environment, else what the process uses.

    A Telegram unit has no ``BOT_DATA_DIR`` anywhere; it runs on the default
    under its project root.
    """
    proc = systemctl("show", unit, "-p", "MainPID", "-p", "Environment", "--value")
    lines = proc.stdout.splitlines()
    try:
        pid = int(lines[0])
    except (IndexError, ValueError):
        return 0, None
    data_dir = None
    for item in " ".join(lines[1:]).split():
        if item.startswith("BOT_DATA_DIR="):
            data_dir = Path(item.split("=", 1)[1])
    if data_dir is None and pid > 0:
        data_dir = process_data_dir(proc_root, pid)
    return pid, data_dir


def live_env(proc_root: Path, pid: int) -> dict[str, str] | None:
    """The LIVE_KEYS values in ``/proc/<pid>/environ`` (None when unreadable)."""
    if pid <= 0:
        return None
    try:
        raw = (proc_root / str(pid) / "environ").read_bytes()
    except OSError:
        return None
    out: dict[str, str] = {}
    for item in raw.split(b"\0"):
        key, sep, value = item.partition(b"=")
        name = key.decode("utf-8", "replace")
        if sep and name in LIVE_KEYS:
            out[name] = value.decode("utf-8", "replace")
    return out


def live_model(proc_root: Path, pid: int) -> str | None:
    env = live_env(proc_root, pid)
    return None if env is None else env.get(MODEL_KEY)


def live_mismatch(env: dict[str, str] | None, args: argparse.Namespace) -> list[str]:
    """LIVE_KEYS whose live value differs from the switch target (#3135)."""
    if env is None:
        return list(LIVE_KEYS)
    target = {MODEL_KEY: args.model, EFFORT_KEY: args.effort, LABEL_KEY: args.label}
    return [key for key in LIVE_KEYS if env.get(key) != target[key]]


def _live_summary(env: dict[str, str] | None) -> str:
    if env is None:
        return "<unreadable>"
    return " ".join(f"{key}={env.get(key, '<unset>')}" for key in LIVE_KEYS)


def active_units(units: list[str]) -> list[str]:
    return [u for u in units if systemctl("is-active", u).stdout.strip() == "active"]


def wait_idle(unit: str, args: argparse.Namespace) -> bool:
    deadline = time.monotonic() + args.idle_timeout
    while True:
        pid, data_dir = unit_main_pid(unit, args.proc)
        cmd = [sys.executable, str(IDLE_GATE), "--main-pid", str(pid), "--proc", str(args.proc)]
        if data_dir is not None:
            cmd += ["--health", str(data_dir / "health.json")]
        gate = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        verdict = gate.stdout.strip().splitlines()[:1]
        if gate.returncode == 0:
            return True
        if data_dir is None and "health-path-unknown" in gate.stdout:
            # Waiting cannot settle this one: the gate has no file to read (#3268).
            say(f"{unit}: idle state cannot be read (no data dir found); not restarted")
            say(f"  by hand: python3 {IDLE_GATE} --unit {unit} --health <data dir>/health.json"
                f" && systemctl restart {unit}")
            return False
        if time.monotonic() >= deadline:
            say(f"{unit}: not idle within {args.idle_timeout:g}s ({' '.join(verdict)})")
            return False
        time.sleep(min(args.idle_interval, max(0.0, deadline - time.monotonic())))


def reapply_sessions(unit: str, data_dir: Path | None, args: argparse.Namespace) -> None:
    """Re-apply the per-chat model to the stopped unit's own sessions.json.

    A running bridge keeps its sessions in memory and writes them back on
    shutdown, which would overwrite the update made before the restart. The
    pre-#2557 node-local apply.sh avoided that with stop -> edit -> start; this
    keeps the same order. Only a data dir already in --bridge-data-dirs is
    touched (its original was backed up when the switch ran).
    """
    if data_dir is None:
        return
    known = {Path(os.path.expanduser(d)).resolve() for d in args.bridge_data_dirs}
    if data_dir.resolve() not in known:
        return
    path = data_dir / "sessions.json"
    if not path.is_file():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        warn(f"{path}: not readable JSON after stop; skipped")
        return
    if not isinstance(data, dict):
        return
    changed = _update_sessions(data, args.model, args.effort)
    if changed:
        mode, owner = file_meta(path)
        atomic_write(path, dump_json(data), mode, owner)
        say(f"{unit}: {path} re-applied to {changed} claude chat(s) while stopped")


def restart_unit(unit: str, args: argparse.Namespace) -> bool:
    if f"/{unit}" in _self_cgroup(args.self_cgroup):
        say(f"{unit}: this process runs inside it -- re-run detached (systemd-run)")
        return False
    if not wait_idle(unit, args):
        return False
    _, data_dir = unit_main_pid(unit, args.proc)
    proc = systemctl("stop", unit)
    if proc.returncode != 0:
        say(f"{unit}: systemctl stop failed (exit {proc.returncode})")
        return False
    reapply_sessions(unit, data_dir, args)
    proc = systemctl("start", unit)
    if proc.returncode != 0:
        say(f"{unit}: systemctl start failed (exit {proc.returncode})")
        return False
    deadline = time.monotonic() + args.verify_timeout
    seen = None
    while True:
        pid, _ = unit_main_pid(unit, args.proc)
        seen = live_env(args.proc, pid)
        if not live_mismatch(seen, args) or time.monotonic() >= deadline:
            break
        time.sleep(1.0)
    say(f"{unit}: {_live_summary(seen)}")
    return not live_mismatch(seen, args)


def _self_cgroup(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def handle_restarts(units: list[str], args: argparse.Namespace, backup_dir: Path | None) -> int:
    pending = []
    for unit in active_units(units):
        pid, _ = unit_main_pid(unit, args.proc)
        differs = live_mismatch(live_env(args.proc, pid), args)
        if not differs:
            say(f"{unit}: already running {args.model} ({EFFORT_KEY}={args.effort})")
        else:
            say(f"{unit}: live {', '.join(differs)} differ from the target")
            pending.append(unit)
    if not pending:
        return EXIT_OK
    if not args.restart:
        say("not restarted (owner-approved step; run each only when its idle gate says idle):")
        for unit in pending:
            print(
                f"  python3 {IDLE_GATE} --unit {unit} && systemctl restart {unit}", flush=True
            )
        say("a bridge writes its in-memory sessions back on shutdown: after a manual restart,"
            " re-run this switch once (idempotent), or use --restart (stop -> sessions -> start)")
        return EXIT_OK
    failed = [unit for unit in pending if not restart_unit(unit, args)]
    if failed:
        say(f"restart not verified for: {', '.join(failed)}")
        if backup_dir is not None:
            say(f"rollback: python3 {Path(__file__).resolve()} --rollback {backup_dir}")
        return EXIT_FAIL
    say("restart verified for: " + ", ".join(pending))
    return EXIT_OK


# ---- switch -----------------------------------------------------------------------


def _backup_dir(args: argparse.Namespace) -> Path:
    stamp = time.strftime("%Y%m%dT%H%M%S")
    base = args.backup_root / f"main-{args.slug}-{args.node}-{stamp}"
    candidate, n = base, 1
    while candidate.exists():
        n += 1
        candidate = base.with_name(f"{base.name}-{n}")
    return candidate


def print_plan(plan: Plan, args: argparse.Namespace) -> None:
    say(f"target model={args.model} effort={args.effort} label={args.label} slug={args.slug}")
    say(f"units: {', '.join(plan.units)}")
    for write in plan.writes:
        say(f"  write {write.path} -- {write.note}")
    for path in plan.retire_dropins:
        say(f"  retire drop-in {path}")
    for path in plan.old_envs:
        say(f"  retire env {path} (only if env-file-guard users exits 0)")
    for note in plan.shadowed:
        say(f"  shadowed, no effect, left as is: {note}")


def shadowed_after_write(plan: Plan) -> str | None:
    """Why the switch has no effect on some unit, or None when it took everywhere.

    Re-reads the drop-ins as written: the env file in effect must be the new
    one. Checked before any env file is retired or any unit restarted (#3094).
    """
    for unit_dir, want in plan.expect.items():
        refs = model_refs(unit_dir)
        if not refs or refs[-1][0] != want:
            by = refs[-1][1].name if refs else "nothing"
            return f"{unit_dir.name[: -len('.d')]}: the new model env is not in effect (decided by {by})"
    return None


def retire_old_envs(manifest: Manifest, old_envs: list[Path]) -> None:
    for old in old_envs:
        users = run_guard("users", str(old))
        if users.returncode == 0:
            dest = manifest.retire(old)
            say(f"retired {old} -> {dest}")
            continue
        state = "still referenced" if users.returncode == 1 else "guard could not verify"
        warn(f"kept {old}: {state} (env-file-guard users exit {users.returncode})")
        relay(users)
        for entry in manifest.data["entries"]:
            if entry["path"] == str(old):
                entry["action"] = "kept"


def apply_plan(plan: Plan, args: argparse.Namespace, backup_dir: Path) -> int:
    backup_dir.mkdir(parents=True, mode=0o700)
    meta = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "node": args.node,
        "slug": args.slug,
        "model": args.model,
        "units": plan.units,
    }
    manifest = Manifest(backup_dir, meta)
    for write in plan.writes:
        manifest.record(write.path, "modified" if write.path.exists() else "created")
    for path in plan.retire_dropins:
        manifest.record(path, "retired")
    for path in plan.old_envs:
        manifest.record(path, "retired")
    manifest.save()
    say(f"backup: {backup_dir}")
    try:
        for write in plan.writes:
            atomic_write(write.path, write.text, write.mode, write.owner)
        for path in plan.retire_dropins:
            manifest.retire(path, path.parent.name)
    except OSError as exc:
        rollback(manifest, f"write failed: {type(exc).__name__}")
        return EXIT_FAIL
    if not daemon_reload():
        rollback(manifest, "daemon-reload failed")
        return EXIT_FAIL
    shadow = shadowed_after_write(plan)
    if shadow:
        rollback(manifest, shadow)
        return EXIT_FAIL
    retire_old_envs(manifest, plan.old_envs)
    check = run_guard("check")
    if check.returncode != 0:
        relay(check)
        manifest.save()
        rollback(manifest, f"env-file-guard check exit {check.returncode}")
        return EXIT_FAIL
    manifest.save("applied")
    say(f"switched; rollback: python3 {Path(__file__).resolve()} --rollback {backup_dir}")
    return EXIT_OK


def switch(args: argparse.Namespace) -> int:
    backup_dir = _backup_dir(args)
    try:
        plan = build_plan(args, backup_dir)
    except (SwitchError, OSError) as exc:
        say(f"cannot plan: {exc}")
        return EXIT_USAGE
    print_plan(plan, args)
    pre = run_guard("check")
    if pre.returncode != 0:
        relay(pre)
        say("env-file-guard check fails BEFORE the switch -- fix that first; nothing changed")
        return EXIT_USAGE
    if args.dry_run:
        say("dry-run: nothing written")
        args.restart = False
        return handle_restarts(plan.units, args, None)
    if plan.empty():
        say(f"already on {args.slug}: nothing to change")
        return handle_restarts(plan.units, args, None)
    result = apply_plan(plan, args, backup_dir)
    if result != EXIT_OK:
        return result
    return handle_restarts(plan.units, args, backup_dir)


def do_rollback(args: argparse.Namespace) -> int:
    try:
        manifest = Manifest.load(args.rollback)
    except (OSError, ValueError, SwitchError) as exc:
        say(f"cannot read manifest in {args.rollback}: {type(exc).__name__}: {exc}")
        return EXIT_USAGE
    if args.dry_run:
        for entry in manifest.data.get("entries", []):
            verb = "restore" if entry.get("backup") else "remove"
            say(f"  would {verb} {entry['path']}")
        return EXIT_OK
    result = rollback(manifest, "requested")
    units = manifest.data.get("units") or []
    if units:
        say("restart the affected units (owner-approved, after the idle gate): " + ", ".join(units))
    return result


# ---- CLI --------------------------------------------------------------------------


def _node_name() -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", socket.gethostname().split(".")[0]) or "node"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--model", help="ANTHROPIC_MODEL id to switch to")
    p.add_argument("--effort", help="CLAUDE_CODE_EFFORT_LEVEL (e.g. high)")
    p.add_argument("--label", help="CCC_MODEL_LABEL shown by the bridges")
    p.add_argument("--slug", help="file-name slug, e.g. fable51-high")
    p.add_argument("--dry-run", action="store_true", help="show the plan; write nothing")
    p.add_argument("--restart", action="store_true", help="restart active units (idle-gated)")
    p.add_argument(
        "--include-disabled",
        action="store_true",
        help="also switch bridge units that are disabled/masked and not active",
    )
    p.add_argument("--rollback", type=Path, metavar="BACKUP_DIR", help="undo a switch")
    p.add_argument("--backup-root", type=Path, default=Path("~/.ccc-node/backups"))
    p.add_argument("--node", default=_node_name(), help="node label for the backup dir")
    p.add_argument("--systemd-dir", type=Path, default=Path("/etc/systemd/system"))
    p.add_argument("--env-dir", type=Path, default=Path("/root/.config/ccc-main"))
    p.add_argument("--claude-dir", type=Path, default=Path("~/.claude"))
    p.add_argument(
        "--bridge-data-dirs",
        action="append",
        default=[],
        metavar="DIR[,DIR]",
        help=f"dirs holding sessions.json (default: {','.join(DEFAULT_DATA_DIRS)})",
    )
    p.add_argument("--idle-timeout", type=float, default=1800.0, help="seconds per unit")
    p.add_argument("--idle-interval", type=float, default=15.0)
    p.add_argument("--verify-timeout", type=float, default=60.0)
    p.add_argument("--proc", type=Path, default=Path("/proc"), help=argparse.SUPPRESS)
    p.add_argument(
        "--self-cgroup", type=Path, default=Path("/proc/self/cgroup"), help=argparse.SUPPRESS
    )
    return p


def _validate(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    missing = [n for n in ("model", "effort", "label", "slug") if not getattr(args, n)]
    if missing:
        parser.error("required: " + ", ".join(f"--{n}" for n in missing))
    checks = (
        ("--model", _MODEL.fullmatch(args.model)),
        ("--effort", _EFFORT.fullmatch(args.effort)),
        ("--slug", _SLUG.fullmatch(args.slug)),
        ("--label", not _LABEL_FORBIDDEN.search(args.label) and len(args.label) <= 80),
    )
    for flag, ok in checks:
        if not ok:
            parser.error(f"invalid {flag}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    for name in ("backup_root", "claude_dir", "systemd_dir", "env_dir"):
        setattr(args, name, Path(os.path.normpath(os.path.expanduser(getattr(args, name)))))
    if args.rollback is not None:
        args.rollback = Path(os.path.expanduser(args.rollback)).resolve()
        return do_rollback(args)
    _validate(args, parser)
    dirs = [d for chunk in args.bridge_data_dirs for d in chunk.split(",") if d]
    args.bridge_data_dirs = dirs or list(DEFAULT_DATA_DIRS)
    return switch(args)


if __name__ == "__main__":
    sys.exit(main())
