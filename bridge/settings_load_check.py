#!/usr/bin/env python3
"""Body-free "would this bridge unit start?" settings check (ccc-node#3015).

``runtime_config_check.py`` is standard-library-only and checks the rules
written into it (timeout order, web-MCP pairing since #3110). The bridge itself
validates every setting when it starts (``Config.load`` -> pydantic
validators), so a ``.env`` line that only those validators reject passes the
standard-library preflight and then crash-loops the frontend on the next
restart. The incident that prompted both checks (2026-12-10:
``CCC_BRIDGE_WEB_MCP_MODE`` without its key, three nodes, ~1,100 restarts
each) is now caught by either; this one covers the rules nobody has copied.

This module runs the same ``Config.load`` the entry point runs, with the
environment the unit would get from systemd (``Environment=`` plus
``EnvironmentFile=``), and reports the outcome without starting anything.

Run it with the bridge's own interpreter (it imports the bridge package)::

    bridge/venv/bin/python bridge/settings_load_check.py \
        --unit ccc-hande-bridge.service --project-root ~ --json

Exit codes
    0  settings load cleanly, or the unit cannot be inspected (``skipped``)
    1  the settings are rejected by validation — the unit would exit at start
    2  the check itself could not run (import error, unexpected exception)

Callers that gate a restart treat only ``1`` as a reason to stop: ``2`` is a
fault of this check, not evidence about the node's settings.

Output is body-free: setting *names* and error types only. Environment values,
file contents and pydantic's ``input_value`` echo are never printed.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pydantic import ValidationError


EXIT_OK = 0
EXIT_INVALID = 1
EXIT_CHECK_ERROR = 2

_NAME_RE = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")
_ENV_FILE_SUFFIX_RE = re.compile(r"\s*\(ignore_errors=(?:yes|no)\)\s*$")
_SYSTEMCTL_TIMEOUT_SECONDS = 15


def _ensure_bridge_package_importable() -> None:
    """Make ``telegram_bot`` importable when this file is run as a script.

    The bridge venv normally provides the package through its editable
    install. A checkout whose venv lacks it still ships the same mapping as
    ``.github/pythonpath/telegram_bot`` (what CI uses), so fall back to that.
    """
    try:
        import telegram_bot  # noqa: F401
    except ImportError:
        fallback = Path(__file__).resolve().parents[1] / ".github" / "pythonpath"
        if fallback.is_dir() and str(fallback) not in sys.path:
            sys.path.insert(0, str(fallback))


class UnitUnavailable(Exception):
    """The unit's environment cannot be read (no systemd, not loaded, ...)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def parse_environment_property(value: str) -> dict[str, str]:
    """Parse the value of systemd's ``Environment=`` show property.

    ``systemctl show -p Environment`` prints space-separated assignments and
    double-quotes the ones that need it; POSIX shell splitting reads that form.
    Words without ``=`` are ignored.
    """
    result: dict[str, str] = {}
    try:
        words = shlex.split(value, posix=True)
    except ValueError:
        # Unbalanced quoting: fall back to the unquoted words we can read.
        words = value.split()
    for word in words:
        name, sep, val = word.partition("=")
        if sep and name:
            result[name] = val
    return result


def parse_show_output(text: str) -> tuple[str, dict[str, str], list[str]]:
    """Return ``(load_state, environment, environment_files)`` from ``show``."""
    load_state = ""
    environment: dict[str, str] = {}
    files: list[str] = []
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        if key == "LoadState":
            load_state = value.strip()
        elif key == "Environment":
            environment.update(parse_environment_property(value))
        elif key == "EnvironmentFiles":
            path = _ENV_FILE_SUFFIX_RE.sub("", value).strip()
            if path:
                files.append(path)
    return load_state, environment, files


def read_environment_file(path: Path) -> dict[str, str]:
    """Read one ``EnvironmentFile=``; a missing or unreadable file reads empty.

    systemd skips files it cannot read when the path carries the ``-`` prefix
    and fails the unit otherwise. Either way this check has nothing to add
    about a missing file, so it contributes no values.
    """
    from dotenv import dotenv_values

    try:
        if not path.is_file():
            return {}
        return {
            key: value
            for key, value in dotenv_values(path).items()
            if key and value is not None
        }
    except OSError:
        return {}


def unit_environment(
    unit: str,
    *,
    user_scope: bool = False,
    systemctl: str = "systemctl",
) -> dict[str, str]:
    """The environment systemd would hand ``unit`` if it started now."""
    command = [systemctl]
    if user_scope:
        command.append("--user")
    command += [
        "show",
        "-p",
        "LoadState",
        "-p",
        "Environment",
        "-p",
        "EnvironmentFiles",
        unit,
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=_SYSTEMCTL_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise UnitUnavailable("systemctl-unavailable") from exc
    if completed.returncode != 0:
        raise UnitUnavailable("systemctl-failed")
    load_state, environment, files = parse_show_output(completed.stdout)
    if load_state != "loaded":
        raise UnitUnavailable("unit-not-loaded")
    # EnvironmentFile= values override Environment= (systemd.exec(5)); later
    # files override earlier ones.
    for name in files:
        environment.update(read_environment_file(Path(name)))
    return environment


def _known_setting_names() -> set[str]:
    from telegram_bot.utils.config import Config

    names: set[str] = set()
    for field_name, field in Config.model_fields.items():
        names.add(field_name.upper())
        alias = getattr(field, "alias", None)
        if isinstance(alias, str) and alias:
            names.add(alias)
    return names


def _summarize_validation_error(
    exc: "ValidationError", known: set[str]
) -> tuple[list[dict[str, object]], list[str]]:
    """Body-free summary: per-error type/location/names, and all names involved."""
    summary: list[dict[str, object]] = []
    all_names: set[str] = set()
    for item in exc.errors(include_input=False, include_url=False, include_context=False):
        loc = [str(part) for part in item.get("loc", ())]
        names = {part for part in loc if part in known}
        names.update(part.upper() for part in loc if part.upper() in known)
        # Validator messages name the settings involved; keep only tokens that
        # are real setting names so a value quoted in a message cannot leak.
        names.update(name for name in _NAME_RE.findall(str(item.get("msg", ""))) if name in known)
        all_names.update(names)
        summary.append(
            {
                "type": str(item.get("type", "")),
                "loc": [part for part in loc if part in known or part.upper() in known],
                "names": sorted(names),
            }
        )
    return summary, sorted(all_names)


def check_settings_load(
    *,
    project_root: Path,
    environ: Mapping[str, str],
    bridge_env: Path | None = None,
) -> dict[str, object]:
    """Load settings the way the entry point does; never raises for bad settings."""
    from pydantic import ValidationError

    from telegram_bot.utils.config import Config

    root = environ.get("PROJECT_ROOT") or str(project_root)
    try:
        Config.load(project_root=root, environ=dict(environ), bot_env_file=bridge_env)
    except ValidationError as exc:
        errors, names = _summarize_validation_error(exc, _known_setting_names())
        return {"ok": False, "code": "settings-invalid", "errors": errors, "names": names}
    except ValueError:
        # Config.load's own pre-validation refusals (e.g. empty PROJECT_ROOT).
        return {"ok": False, "code": "settings-invalid", "errors": [], "names": []}
    return {"ok": True, "code": "ok"}


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--unit", required=True, help="systemd unit to check")
    parser.add_argument("--user", action="store_true", help="unit lives in the user manager")
    parser.add_argument("--systemctl", default="systemctl")
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument(
        "--bridge-env",
        type=Path,
        default=Path(__file__).resolve().parent / ".env",
    )
    parser.add_argument("--json", action="store_true")
    return parser.parse_args(argv)


def _emit(result: Mapping[str, object], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, sort_keys=True, ensure_ascii=False))
        return
    line = f"bridge settings load: {result.get('code')} unit={result.get('unit')}"
    names = result.get("names")
    if names:
        line += " names=" + ",".join(map(str, names if isinstance(names, list) else []))
    print(line)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    result: dict[str, object]
    try:
        _ensure_bridge_package_importable()
        try:
            environ = unit_environment(args.unit, user_scope=args.user, systemctl=args.systemctl)
        except UnitUnavailable as exc:
            result = {"ok": True, "code": "skipped", "reason": exc.code}
        else:
            result = check_settings_load(
                project_root=args.project_root.expanduser().resolve(),
                environ=environ,
                bridge_env=args.bridge_env.expanduser(),
            )
    except Exception as exc:  # noqa: BLE001 - a broken check must not look like bad settings
        result = {"ok": False, "code": "check-error", "error": type(exc).__name__}
        result["unit"] = args.unit
        _emit(result, as_json=args.json)
        return EXIT_CHECK_ERROR
    result["unit"] = args.unit
    _emit(result, as_json=args.json)
    return EXIT_OK if result["ok"] else EXIT_INVALID


if __name__ == "__main__":
    raise SystemExit(main())
