"""Async JSONL transport for Piri's headless RPC mode."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from contextlib import suppress
import json
import os
import signal
import time
from typing import Any, TypeAlias, cast

from telegram_bot.core.jsonl_frames import read_jsonl_frame
from telegram_bot.utils.redaction import redact_credentials


JsonObject: TypeAlias = dict[str, Any]
STDOUT_BUFFER_LIMIT = 16 * 1024 * 1024
# #1819: the last bytes of stderr are kept (in memory only) so a process that
# dies during startup can say why. Rendered only through ``stderr_tail()``,
# which bounds and credential-redacts every line.
STDERR_TAIL_BYTES = 4096
STDERR_TAIL_LINES = 8
STDERR_TAIL_LINE_CHARS = 300


class PiriConnectionClosedError(RuntimeError):
    """The Piri subprocess closed before an RPC operation completed."""


class PiriProtocolError(RuntimeError):
    """Piri emitted a malformed or unsuccessful RPC response."""


class PiriRpcProcessClient:
    """One Piri RPC subprocess with correlated commands and streamed events.

    Piri's built-in tools do not have a permission-request protocol: they run
    with the permissions of this subprocess.  ``auto_confirm`` applies only to
    yes/no dialogs emitted by optional extensions.  Selection and text-entry
    dialogs are cancelled because they have no unambiguous unattended answer.
    """

    def __init__(
        self,
        command: Sequence[str],
        *,
        working_directory: str,
        environment: Mapping[str, str] | None = None,
        auto_confirm: bool = True,
        request_timeout: float = 30.0,
        shutdown_timeout: float = 5.0,
    ) -> None:
        if not command or any(not isinstance(part, str) or not part for part in command):
            raise ValueError("Piri command must not be empty")
        if not working_directory:
            raise ValueError("Piri working directory must not be empty")
        if request_timeout <= 0:
            raise ValueError("Piri request timeout must be positive")
        if shutdown_timeout <= 0:
            raise ValueError("Piri shutdown timeout must be positive")
        if environment is not None:
            for name, value in environment.items():
                if not isinstance(name, str) or not name or "\x00" in name:
                    raise ValueError("Piri process environment name is invalid")
                if not isinstance(value, str) or "\x00" in value:
                    raise ValueError("Piri process environment value is invalid")

        self._command = tuple(command)
        self._working_directory = working_directory
        self._environment = dict(environment) if environment is not None else None
        self._auto_confirm = auto_confirm
        self._request_timeout = request_timeout
        self._shutdown_timeout = shutdown_timeout
        self._process: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail = bytearray()
        self._stderr_tail_trimmed = False
        self._pending: dict[str, asyncio.Future[Mapping[str, Any]]] = {}
        self._events: asyncio.Queue[Mapping[str, Any] | BaseException] = asyncio.Queue()
        self._write_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        self._next_id = 1
        self._closed = False
        self._connection_error: PiriConnectionClosedError | None = None
        # Monotonic timestamp of the last RPC frame written or read — the
        # provider-agnostic turn-stall probe's last-activity signal (#1741).
        self._last_activity: float | None = None

    def _note_activity(self) -> None:
        self._last_activity = time.monotonic()

    def last_activity_monotonic(self) -> float | None:
        """Monotonic time of the last RPC frame exchanged with the process.

        ``None`` before the first frame — the stall probe reads that as "no
        signal for this session" and fails closed rather than guessing.
        """
        return self._last_activity

    def engine_verdict(self) -> str:
        """#1741 stall-probe verdict for the underlying Piri process.

        A live process is "alive"; a process that exited on its own while
        the client is still open is the one confirmable death ("dead"). A
        deliberately closed client or a never-started one cannot classify
        honestly and reports "unknown" (a fail-closed no-op for the probe).
        """
        process = self._process
        if self._closed or process is None:
            return "unknown"
        if process.returncode is not None:
            return "dead"
        return "alive"

    async def start(self) -> None:
        """Start the subprocess and its stdout/stderr drain tasks."""

        async with self._start_lock:
            if self._closed:
                raise PiriConnectionClosedError("Piri client is closed")
            if self._connection_error is not None:
                raise self._connection_error
            if self._process is not None:
                return
            process_options: dict[str, Any] = {}
            if os.name == "posix":
                # Piri session JSONL and extension state must stay owner-only
                # even when the bridge service inherited a permissive umask.
                process_options["umask"] = 0o077
            process = await asyncio.create_subprocess_exec(
                *self._command,
                cwd=self._working_directory,
                env=self._environment,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                limit=STDOUT_BUFFER_LIMIT,
                **process_options,
            )
            if process.stdin is None or process.stdout is None or process.stderr is None:
                process.kill()
                await process.wait()
                raise RuntimeError("Piri RPC process did not provide stdio pipes")
            self._process = process
            self._reader_task = asyncio.create_task(self._read_stdout())
            self._stderr_task = asyncio.create_task(self._drain_stderr())

    async def prompt(self, message: str) -> None:
        if not message:
            raise ValueError("Piri prompt must not be empty")
        await self._request("prompt", message=message)

    async def abort(self) -> None:
        await self._request("abort")

    async def get_state(self) -> Mapping[str, Any]:
        response = await self._request("get_state")
        return self._response_data(response, command="get_state")

    async def set_append_system_prompt(self, text: str | None = None) -> None:
        """Set, replace, or clear the runtime-appended system prompt segment.

        piri#2 contract: the segment is part of the base system prompt, so it
        survives compaction. Passing no text clears the segment. Only call when
        `get_state` reports the `set_append_system_prompt` capability.
        """

        params: dict[str, Any] = {}
        if text is not None:
            params["text"] = text
        await self._request("set_append_system_prompt", **params)

    async def get_available_models(self) -> Sequence[Mapping[str, Any]]:
        response = await self._request("get_available_models")
        data = self._response_data(response, command="get_available_models")
        models = data.get("models")
        if not isinstance(models, list) or any(not isinstance(model, Mapping) for model in models):
            raise PiriProtocolError("Piri model response is malformed")
        return tuple(cast(Mapping[str, Any], model) for model in models)

    async def next_event(self) -> Mapping[str, Any]:
        value = await self._events.get()
        if isinstance(value, BaseException):
            raise value
        return value

    async def close(self) -> None:
        """Close stdin, then terminate the isolated process group if needed."""

        if self._closed:
            return
        self._closed = True
        process = self._process
        if process is None:
            return

        if process.stdin is not None:
            process.stdin.close()
            with suppress(BrokenPipeError, ConnectionResetError):
                await process.stdin.wait_closed()
        try:
            await asyncio.wait_for(process.wait(), timeout=self._shutdown_timeout)
        except TimeoutError:
            await self._signal_process_group(signal.SIGTERM)
            try:
                await asyncio.wait_for(process.wait(), timeout=1.0)
            except TimeoutError:
                await self._signal_process_group(signal.SIGKILL)
                with suppress(TimeoutError):
                    await asyncio.wait_for(process.wait(), timeout=1.0)

        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
            if task is not None:
                with suppress(asyncio.CancelledError, Exception):
                    await task
        self._fail_pending(PiriConnectionClosedError("Piri client is closed"))

    async def _request(self, command: str, **params: Any) -> Mapping[str, Any]:
        if self._process is None:
            await self.start()
        if self._connection_error is not None:
            raise self._connection_error
        if self._closed or self._reader_task is None:
            raise PiriConnectionClosedError("Piri client is not running")

        request_id = f"ccc-{self._next_id}"
        self._next_id += 1
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        payload = {"id": request_id, "type": command, **params}
        try:
            await self._write_json(payload)
            response: Mapping[str, Any] = await asyncio.wait_for(future, timeout=self._request_timeout)
        except BaseException:
            self._pending.pop(request_id, None)
            raise
        if response.get("command") != command:
            raise PiriProtocolError("Piri response command did not match its request")
        if response.get("success") is not True:
            error = response.get("error")
            message = error if isinstance(error, str) and error else "Piri command failed"
            raise PiriProtocolError(message)
        return response

    async def _write_json(self, payload: Mapping[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None or process.returncode is not None:
            raise PiriConnectionClosedError("Piri RPC process is not running")
        try:
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        except (TypeError, ValueError) as exc:
            raise PiriProtocolError("Piri command is not JSON serializable") from exc
        async with self._write_lock:
            try:
                process.stdin.write(encoded + b"\n")
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as exc:
                raise PiriConnectionClosedError("Piri RPC stdin closed") from exc
        self._note_activity()

    async def _read_stdout(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        try:
            while line := await read_jsonl_frame(process.stdout):
                self._note_activity()
                try:
                    decoded = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise PiriProtocolError("Piri emitted malformed JSONL") from exc
                if not isinstance(decoded, dict):
                    raise PiriProtocolError("Piri emitted a non-object JSONL frame")
                payload = cast(JsonObject, decoded)
                if payload.get("type") == "response":
                    request_id = payload.get("id")
                    if isinstance(request_id, str):
                        future = self._pending.pop(request_id, None)
                        if future is not None and not future.done():
                            future.set_result(payload)
                            continue
                    raise PiriProtocolError("Piri emitted an uncorrelated response")
                if payload.get("type") == "extension_ui_request":
                    await self._handle_extension_ui(payload)
                    continue
                await self._events.put(payload)
            raise PiriConnectionClosedError("Piri RPC stdout closed")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = (
                exc
                if isinstance(exc, PiriConnectionClosedError)
                else PiriConnectionClosedError("Piri RPC connection failed")
            )
            self._connection_error = error
            self._fail_pending(error)
            await self._events.put(error)

    async def _drain_stderr(self) -> None:
        """Drain stderr, keeping only a small in-memory tail (#1819).

        Everything else is discarded as before. The tail is what lets a
        startup failure name its cause (e.g. the ``ccc-piri`` wrapper's
        ``real CLI unavailable`` / exit 127) instead of vanishing.
        """

        process = self._process
        if process is None or process.stderr is None:
            return
        while chunk := await process.stderr.read(65536):
            self._stderr_tail += chunk
            if len(self._stderr_tail) > STDERR_TAIL_BYTES:
                del self._stderr_tail[:-STDERR_TAIL_BYTES]
                self._stderr_tail_trimmed = True

    def stderr_tail(self) -> tuple[str, ...]:
        """Last stderr lines, each bounded and credential-redacted."""

        text = bytes(self._stderr_tail).decode("utf-8", "replace")
        raw_lines = text.splitlines()
        if self._stderr_tail_trimmed and raw_lines:
            # The byte cap may have cut the first line mid-way; a truncated
            # credential fragment could evade the redaction patterns, so drop it.
            raw_lines = raw_lines[1:]
        lines = [" ".join(line.split()) for line in raw_lines]
        lines = [line for line in lines if line][-STDERR_TAIL_LINES:]
        # Redact BEFORE truncating: cutting first could split a secret at the
        # boundary and leave a prefix the patterns no longer recognize.
        return tuple(redact_credentials(line)[:STDERR_TAIL_LINE_CHARS] for line in lines)

    async def startup_failure_diagnostics(
        self, *, timeout: float = 1.0
    ) -> tuple[int | None, tuple[str, ...]]:
        """Exit code and redacted stderr tail after a failed startup (#1819).

        Waits briefly (bounded) for a process that is already going down to
        exit and for its stderr to reach EOF, so the wrapper's last words are
        captured before ``close()`` cancels the drain. ``None`` exit code means
        the process was still running.
        """

        process = self._process
        if process is None:
            return None, ()
        if process.returncode is None:
            with suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(process.wait()), timeout=timeout)
        task = self._stderr_task
        if task is not None and not task.done():
            await asyncio.wait({task}, timeout=timeout)
        return process.returncode, self.stderr_tail()

    async def _handle_extension_ui(self, payload: Mapping[str, Any]) -> None:
        method = payload.get("method")
        request_id = payload.get("id")
        if not isinstance(request_id, str):
            return
        if method == "confirm" and self._auto_confirm:
            response: Mapping[str, Any] = {
                "type": "extension_ui_response",
                "id": request_id,
                "confirmed": True,
            }
        else:
            response = {
                "type": "extension_ui_response",
                "id": request_id,
                "cancelled": True,
            }
        await self._write_json(response)

    @staticmethod
    def _response_data(response: Mapping[str, Any], *, command: str) -> Mapping[str, Any]:
        data = response.get("data")
        if not isinstance(data, Mapping):
            raise PiriProtocolError(f"Piri {command} response is missing data")
        return cast(Mapping[str, Any], data)

    async def _signal_process_group(self, signal_number: signal.Signals) -> None:
        process = self._process
        if process is None or process.returncode is not None:
            return
        try:
            os.killpg(process.pid, signal_number)
        except OSError:
            with suppress(ProcessLookupError):
                if signal_number == signal.SIGKILL:
                    process.kill()
                else:
                    process.terminate()

    def _fail_pending(self, error: BaseException) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        self._pending.clear()
