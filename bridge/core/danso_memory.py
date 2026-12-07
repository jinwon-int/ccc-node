"""Prepare CCC memory for Danso without giving the worker hook credentials."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Awaitable, Callable, Mapping

from telegram_bot.core.danso_worker import _read, _stop, _wait_owned
from telegram_bot.core.memory_audience import MemoryAudience
from telegram_bot.utils.config import Settings
from telegram_bot.utils.secure_fs import ensure_private_directory, read_owner_only_bytes, SecureFsError
from telegram_bot.utils.secure_fs import atomic_write_text
from telegram_bot.utils.report_style import read_report_style


def report_style_context_loader(
    settings: Settings,
    root: Path,
    memory_loader: Callable[[], Awaitable[Path | None]] | None = None,
) -> Callable[[], Awaitable[Path | None]]:
    """Compose style before untrusted memory; keep every audience file separate.

    Invoked for every native dispatch, including resumed turns. The optional
    style never requires memory mode or access to the private provider HOME.
    """
    async def load_context() -> Path | None:
        memory = await memory_loader() if memory_loader is not None else None
        style = read_report_style(Path(settings.claude_settings_path).expanduser().parent,
                                  environ=os.environ)
        if not style:
            return memory
        body = style + "\n\n"
        if memory is not None:
            data, _ = read_owner_only_bytes(memory, max_bytes=32768, exact_mode=0o600,
                                           require_nonempty=True)
            body += data.decode("utf-8")
        if len(body.encode("utf-8")) > 32768:
            # Native system-context files have a finite budget. Preserve the
            # valid memory snapshot when optional prose policy cannot fit.
            return memory
        ensure_private_directory(root)
        target = root / "report-style-context.md"
        atomic_write_text(target, body, mode=0o600)
        return target
    return load_context


async def prepare_memory_context(settings: Settings, audience: MemoryAudience) -> Path:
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
