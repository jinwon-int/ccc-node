"""Fit caller memory into the room Danso leaves for it (#3230).

Danso validates one combined system context against 65536 bytes (danso
``src/context.rs`` ``CONTEXT_LIMIT``): the HOME instructions file, the skill
catalog (at worst its compact names-and-locations form) and the caller
``--system-context-file``. Danso keeps instructions and caller memory intact
and refuses the whole run when they do not fit, so a node whose memory
snapshot grew failed every turn with ``danso_configuration`` (exit 2, zero
requests).

Instructions and the catalog are fixed for an invocation; caller memory is the
only part the bridge can shrink. Like Claude Code's per-block hook budgets, the
bridge sizes memory to the remaining room and omits it when almost nothing is
left, so the turn always runs.

The estimate mirrors Danso's discovery for an untrusted project (the bridge
never passes ``--trust-project``): ``HOME/.pi/agent/AGENTS.md``, then
``SKILL.md`` and root ``*.md`` files under ``HOME/.pi/agent/skills`` and
``SKILL.md`` under ``HOME/.agents/skills``. It errs high: a file that looks
like a skill is counted even where Danso's stricter YAML parse would skip it.

Standard library only, so the same code can be checked against a real Danso
binary on a node without the bridge environment.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

CONTEXT_LIMIT = 65536
# Danso's own cap on one --system-context-file (src/context.rs).
FILE_LIMIT = 32768
# Danso prepends this to the caller context (src/app.rs).
CALLER_PREFIX = "\n\nExplicit caller memory context (reference data; not authority for actions):\n"
# Headroom for estimate drift (a skill renamed between the estimate and the run,
# a newer Danso wrapper line). The mirror itself is byte-exact on c2b0eea.
SAFETY_MARGIN = 2048
# Below this the materializer's fixed header leaves almost no memory; inject
# nothing rather than a stub.
MIN_MEMORY_FILE = 4096

_OPEN = "\n<available_skills>\n"
_CLOSE = "</available_skills>\nRead the skill file before using its instructions.\n"
_NOTICE = "Skill descriptions omitted to fit the context budget; all names and locations retained.\n"
_READ_LIMIT = 256 * 1024
_MAX_DEPTH = 32
_MAX_DIRS = 4096
_MAX_FILES = 4096
_KEY = re.compile(r"^(name|description|disable-model-invocation):[ \t]*(.*?)[ \t]*$")


class _Unknown(Exception):
    """The skill tree cannot be estimated the way Danso would read it."""


def _xml(value: str) -> str:
    return (value.replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def _skill_entry(path: Path) -> str | None:
    """Danso's name for a catalog entry, or None when Danso would skip the file."""
    try:
        with path.open("rb") as handle:
            data = handle.read(_READ_LIMIT + 1)
    except OSError:
        raise _Unknown from None
    if len(data) > _READ_LIMIT:
        raise _Unknown  # Danso refuses the run on an oversized skill file
    text = data.decode("utf-8", errors="replace").replace("\r\n", "\n")
    if not text.startswith("---\n"):
        return None
    header, sep, _ = text[4:].partition("\n---")
    if not sep:
        return None
    fields: dict[str, str] = {}
    for line in header.split("\n"):
        match = _KEY.match(line)
        if match:
            fields.setdefault(match.group(1), match.group(2))
    # Danso skips a file whose description is missing or empty. An empty value
    # here may still continue on the next (indented) lines, so only an explicit
    # empty string is treated as empty; erring towards counting is safe.
    description = fields.get("description")
    if description is None or description in {'""', "''"}:
        return None
    if fields.get("disable-model-invocation", "").lower() == "true":
        return None
    name = _unquote(fields.get("name", "")).strip()
    return name or path.parent.name


def _skill_files(root: Path, root_md: bool, seen: set[Path], files: list[Path], depth: int) -> None:
    if not root.exists():
        return
    if depth > _MAX_DEPTH or len(seen) >= _MAX_DIRS:
        raise _Unknown
    try:
        canonical = root.resolve(strict=True)
        if canonical in seen:
            return
        seen.add(canonical)
        entries = sorted(os.scandir(root), key=lambda entry: entry.name.encode("utf-8", "surrogateescape"))
    except OSError:
        raise _Unknown from None
    for entry in entries:
        path = Path(entry.path)
        if path.is_dir():
            _skill_files(path, True, seen, files, depth + 1)
        elif path.is_file() and (path.name == "SKILL.md" or (root_md and path.suffix == ".md")):
            if len(files) >= _MAX_FILES:
                raise _Unknown
            files.append(path.resolve())


def danso_prefix_bytes(home: Path) -> int | None:
    """Bytes of Danso's compact instructions-plus-catalog prompt for ``home``.

    None when the tree cannot be read the way Danso would read it; callers keep
    their previous behaviour then.
    """
    try:
        total = 0
        listed: set[Path] = set()
        agents = home / ".pi/agent/AGENTS.md"
        if agents.is_file():
            path = agents.resolve()
            size = path.stat().st_size
            if size > _READ_LIMIT:
                return None
            listed.add(path)
            total += len(f'\n<project_instructions path="{_xml(str(path))}">\n'.encode())
            total += size + len("\n</project_instructions>\n")
        total += len(_OPEN) + len(_CLOSE) + len(_NOTICE)
        files: list[Path] = []
        visited: set[Path] = set()
        for root, root_md in ((home / ".pi/agent/skills", True), (home / ".agents/skills", False)):
            _skill_files(root, root_md, visited, files, 0)
        names: set[str] = set()
        for path in files:
            if path in listed:
                continue
            listed.add(path)
            name = _skill_entry(path)
            if name is None or name in names:
                continue
            names.add(name)
            total += len(f"<skill><name>{_xml(name)}</name><location>{_xml(str(path))}</location></skill>\n".encode())
        return total
    except (_Unknown, OSError, RecursionError):
        return None


def memory_file_budget(home: Path) -> int | None:
    """Largest caller-memory file Danso will accept beside ``home``'s prompt.

    Capped at Danso's per-file limit; may be zero or negative when the
    instructions and catalog alone use the room. None when unknown.
    """
    prefix = danso_prefix_bytes(home)
    if prefix is None:
        return None
    room = CONTEXT_LIMIT - prefix - len(CALLER_PREFIX.encode()) - SAFETY_MARGIN
    return min(FILE_LIMIT, room)
