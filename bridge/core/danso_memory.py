"""Prepare CCC memory for Danso without giving the worker hook credentials."""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Awaitable, Callable, Mapping

from telegram_bot.core.answer_format import question_rule
from telegram_bot.core.danso_context_budget import FILE_LIMIT, MIN_MEMORY_FILE, memory_file_budget
from telegram_bot.core.danso_recall_hint import hint_reserve, recall_hint
from telegram_bot.core.danso_worker import _read, _stop, _wait_owned
from telegram_bot.core.memory_audience import MemoryAudience
from telegram_bot.utils.config import Settings
from telegram_bot.utils.secure_fs import ensure_private_directory, read_owner_only_bytes, SecureFsError
from telegram_bot.utils.secure_fs import atomic_write_text
from telegram_bot.utils.report_style import read_report_style

logger = logging.getLogger(__name__)
# Last logged memory budget per Danso HOME: log a change, not every turn.
_logged_budget: dict[str, int | None] = {}


def _danso_home(settings: Settings) -> Path | None:
    """The worker HOME build_danso_runtime gives every Danso process, if known."""
    state = getattr(settings, "danso_state_dir", None)
    return Path(state) / "home" if state else None


def _context_room(settings: Settings) -> int | None:
    """Room for the caller context file beside this node's Danso prompt (#3230); None if unknown."""
    home = _danso_home(settings)
    return None if home is None else memory_file_budget(home)


def _rule_reserve() -> int:
    """Bytes the question rule (#3244) and its separator take out of the context file."""
    rule = question_rule(os.environ)
    return len(rule.encode("utf-8")) + 2 if rule else 0


def _memory_budget(settings: Settings) -> int | None:
    """Room for caller memory once the question rule and a recall hint have theirs (#3230, #3244, #3131)."""
    room = _context_room(settings)
    return None if room is None else room - _rule_reserve() - hint_reserve(settings)


def _context_file_limit(settings: Settings) -> int:
    """Byte limit for one caller context file beside this node's Danso prompt (#3230)."""
    room = _context_room(settings)
    return FILE_LIMIT if room is None else min(FILE_LIMIT, room)


def report_style_context_loader(
    settings: Settings,
    root: Path,
    memory_loader: Callable[[], Awaitable[Path | None]] | None = None,
) -> Callable[..., Awaitable[Path | None]]:
    """Compose the question rule, recall hint and style before untrusted memory; keep every audience file separate.

    Invoked for every native dispatch, including resumed turns. The question rule
    (#3244) comes first so a long operator-rules file cannot bury it; memory is
    sized to leave it room. The optional style never requires memory mode or
    access to the private provider HOME, and is the first thing dropped when the
    file would not fit; the recall hint (#3131) for the turn's ``message`` is next.
    """
    async def load_context(message: str = "") -> Path | None:
        memory = await memory_loader() if memory_loader is not None else None
        rule = question_rule(os.environ)
        style = read_report_style(Path(settings.claude_settings_path).expanduser().parent,
                                  environ=os.environ)
        hint = await recall_hint(settings, message)
        if not rule and not style and not hint:
            return memory
        tail: list[str] = []
        if memory is not None:
            data, _ = read_owner_only_bytes(memory, max_bytes=32768, exact_mode=0o600,
                                           require_nonempty=True)
            tail.append(data.decode("utf-8"))
        limit = _context_file_limit(settings)

        def fits(parts: list[str]) -> bool:
            return len("\n\n".join(parts).encode("utf-8")) <= limit

        head = [rule] if rule else []
        if hint and fits([*head, hint, *tail]):
            head.append(hint)
        if style and fits([*head, style, *tail]):
            head.append(style)
        if not head or not fits([*head, *tail]):
            # Native system-context files have a finite budget, shared with the
            # instructions and skill catalog (#3230). Preserve the valid memory
            # snapshot when optional prose policy cannot fit.
            return memory
        body = "\n\n".join([*head, *tail])
        ensure_private_directory(root)
        target = root / "report-style-context.md"
        atomic_write_text(target, body, mode=0o600)
        return target
    return load_context


async def prepare_memory_context(settings: Settings, audience: MemoryAudience) -> Path | None:
    """Materialize the audience snapshot sized to the room Danso has left.

    Danso refuses a run whose instructions, skill catalog and caller memory
    exceed its combined context limit (#3230). Memory is the only optional
    part, so it is sized to the remaining room, and omitted (None) when almost
    nothing is left; the turn then runs without memory instead of failing.
    """
    budget = _memory_budget(settings)
    key = str(_danso_home(settings))
    if budget != _logged_budget.get(key, FILE_LIMIT):
        _logged_budget[key] = budget
        if budget is None:
            logger.warning("Danso context budget unknown; memory keeps the %d-byte file limit", FILE_LIMIT)
        elif budget < MIN_MEMORY_FILE:
            logger.warning("Danso memory omitted: %d bytes left for memory in the context budget", budget)
        else:
            logger.info("Danso memory budget %d bytes (instructions and skills share the context)", budget)
    if budget is not None and budget < MIN_MEMORY_FILE:
        return None
    route = audience.danso_environment(settings)
    home = Path(route["CCC_DANSO_BOOTSTRAP_HOME"])
    ensure_private_directory(home)
    environment = {key: os.environ[key] for key in
                   ("PATH", "LANG", "LC_ALL", "CCC_CODEX_MEMORY_LOADER") if key in os.environ}
    claude = Path(settings.claude_settings_path).expanduser().parent
    environment.update(HOME=str(claude.parent), CCC_CLAUDE_DIR=str(claude))
    environment.update(route)
    environment.update(CCC_MEMORY_NO_REFRESH="1", CCC_MEMORY_INJECT_PENDING_PROMISES="0",
                       CCC_MEMORY_INJECT_DETACHED_JOBS="0", CCC_MEMORY_TIMING="0",
                       CCC_EXTERNAL_WAIT_HOME=str(audience.state_dir / "external-wait"))
    environment.update(CODEX_HOME=str(home), CODEX_SQLITE_HOME=str(home),
                       CCC_MEMORY_MATERIALIZER_PROVIDER="danso")
    if budget is not None and budget < FILE_LIMIT:
        # The materializer truncates the snapshot until the whole file fits.
        environment.update(CCC_CODEX_AGENTS_BUDGET_BYTES=str(budget),
                           CCC_CODEX_MEMORY_MAX_BYTES=str(min(budget, int(route["CCC_CODEX_MEMORY_MAX_BYTES"]))))
    # This is the local CCC Python materializer, not a Codex CLI/model call.
    # Require this refresh to succeed; never silently use an older snapshot.
    if not await _run_materializer_command(
        settings.codex_memory_materializer_path, "materialize",
        settings.codex_memory_bootstrap_timeout_seconds, environment=environment,
    ):
        raise ValueError("Danso memory refresh failed")
    path = home / "AGENTS.md"
    try:
        data, _ = read_owner_only_bytes(path, max_bytes=32768, exact_mode=0o600, require_nonempty=True)
        data.decode("utf-8")
    except (SecureFsError, UnicodeError):
        raise ValueError("Danso memory snapshot is invalid") from None
    # Native code pins every parent/file descriptor and validates again before
    # provider dispatch. The memory body is never placed in argv or user history.
    return path


async def _run_materializer_command(
    path: str, command: str, timeout_seconds: float, *, environment: Mapping[str, str]
) -> bool:
    """Own the whole Danso materializer process group through cancellation."""
    process = None
    reader = None
    async def cleanup() -> None:
        try:
            if process is not None:
                await _stop(process)
        finally:
            if reader is not None:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
    try:
        async with asyncio.timeout(timeout_seconds):
            spawn = asyncio.create_task(asyncio.create_subprocess_exec(
                path, command, "--json", env=environment, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True))
            process, cancelled = await _wait_owned(spawn)
            if cancelled:
                raise asyncio.CancelledError
            stdout = process.stdout
            if stdout is None:  # stdout=PIPE always sets it; fail closed like a spawn error
                raise OSError("danso memory probe has no stdout pipe")
            reader = asyncio.create_task(_read(stdout))
            output = await reader
            await process.wait()
            return process.returncode == 0 and len(output) <= 16384
    except (OSError, ValueError, TimeoutError):
        return False
    finally:
        _, cancelled = await _wait_owned(asyncio.create_task(cleanup()))
        if cancelled:
            raise asyncio.CancelledError


def native_memory_enabled(settings: Settings) -> bool:
    """Flag-gated native-memory switch (danso #52 §9 bridge transition).

    Default is off: the audited materializer path keeps running until an
    operator opts in per node. ``CCC_DANSO_NATIVE_MEMORY`` overrides the
    settings attribute for canary testing.
    """
    override = os.environ.get("CCC_DANSO_NATIVE_MEMORY", "").strip().lower()
    if override:
        return override not in {"0", "false", "off", "no"}
    return getattr(settings, "danso_native_memory", "off") == "native-read"


def native_memory_command_args(settings: Settings, audience: MemoryAudience) -> list[str]:
    """Danso CLI flags injecting the audience's native snapshot (§8).

    The audience root doubles as the danso memory dir; the audience scope
    (shared or private-<32 hex>) selects the tree below it. Returns no
    credentials and never materializes a file — danso assembles the snapshot
    itself. Callers must gate on :func:`native_memory_enabled`.
    """
    del settings  # the flag gate lives in native_memory_enabled
    return [
        "--memory", "read",
        "--memory-dir", str(audience.root),
        "--memory-scope", audience.scope,
    ]
