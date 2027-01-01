"""Telegram composition for the Danso CLI with explicit execution and OpenAI authentication modes."""
from __future__ import annotations

import logging
import time
from dataclasses import replace
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
from typing import TYPE_CHECKING, Any, AsyncIterator
from urllib.parse import urlsplit

from telegram_bot.core.agent_runtime import ModelInfo, SessionRequest, deny_approval
from telegram_bot.core.danso_worker import DansoRuntime as WorkerRuntime
from telegram_bot.core.danso_memory import prepare_memory_context, report_style_context_loader
from telegram_bot.core.external_wait_monitor import ExternalWaitMonitor
from telegram_bot.core.memory_audience import audience_from_danso_environment, shared_memory_audience
from telegram_bot.core.skill_usage import SkillUsageSink
from telegram_bot.core.turn_stall import register_turn_liveness
from telegram_bot.utils.config import Settings
from telegram_bot.utils.secure_fs import (
    SecureFsError,
    atomic_write_text,
    ensure_private_directory,
    read_owner_only_bytes,
)

if TYPE_CHECKING:
    from telegram_bot.memory.distill_types import CodexTranscriptSnapshot, SnapshotResume, TranscriptBounds

logger = logging.getLogger(__name__)

ASTRA_EFFORTS = ("low", "medium", "high", "xhigh", "max")
LONG_TASK_FLAGS = (
    "--long-task",
    "--resume-task",
    "--task-status",
    "--task-stage-requests",
    "--task-max-requests",
    "--task-max-tokens",
    "--task-repeat-limit",
    "--task-pause-after-stage",
    "--task-progress",
)
TOOL_HOME_FLAG = "--tool-home"
MCP_CONFIG_FLAG = "--mcp-config"


def _validate_execution_backend(settings: Settings) -> None:
    if settings.danso_sandbox not in {"host", "bubblewrap"}:
        raise ValueError("unsupported Danso execution backend")
    if settings.danso_sandbox == "bubblewrap" and shutil.which("bwrap") is None:
        raise ValueError("Danso requires bubblewrap; install bwrap")


def _validate_zai_authentication(settings: Settings) -> None:
    """zai lane credentials: GLM key required, ChatGPT file is foreign."""
    if settings.danso_chatgpt_auth_file:
        raise ValueError("DANSO_CHATGPT_AUTH_FILE requires CCC_DANSO_AUTH_MODE=chatgpt")
    if not settings.zai_api_key or not settings.zai_api_key.strip():
        raise ValueError("Danso zai mode requires ZAI_API_KEY")


def _validate_api_key_authentication(settings: Settings) -> None:
    """api-key lane credentials: an OpenAI key is required."""
    if settings.danso_chatgpt_auth_file:
        raise ValueError("DANSO_CHATGPT_AUTH_FILE requires CCC_DANSO_AUTH_MODE=chatgpt")
    if not settings.openai_api_key or not settings.openai_api_key.strip():
        raise ValueError("Danso API-key mode requires OPENAI_API_KEY")


def _validate_authentication(settings: Settings, cwd: Path) -> None:
    if settings.danso_auth_mode not in {"api-key", "chatgpt", "zai"}:
        raise ValueError("unsupported Danso authentication mode")
    if settings.danso_auth_mode == "api-key":
        _validate_api_key_authentication(settings)
        return
    if settings.danso_auth_mode == "zai":
        _validate_zai_authentication(settings)
        return
    if not settings.danso_chatgpt_auth_file:
        raise ValueError("Danso ChatGPT mode requires DANSO_CHATGPT_AUTH_FILE")
    if settings.danso_chatgpt_base_url and settings.danso_chatgpt_base_url != "https://chatgpt.com/backend-api/codex":
        base = urlsplit(settings.danso_chatgpt_base_url)
        if (base.scheme != "http" or base.hostname not in {"127.0.0.1", "::1"}
                or base.username is not None or base.password is not None or base.query or base.fragment):
            raise ValueError("Danso ChatGPT endpoint must be the Codex service or literal-loopback fixture")
        _ = base.port  # Reject malformed/out-of-range ports without contacting the endpoint.
    auth = Path(settings.danso_chatgpt_auth_file)
    try:
        resolved_auth = auth.resolve()
    except RuntimeError:
        raise ValueError("Danso auth path contains a symlink loop") from None
    if not auth.is_absolute() or resolved_auth != auth:
        raise ValueError("Danso auth path must be absolute and contain no symlinks")
    if auth.parent.is_relative_to(cwd) or cwd.is_relative_to(auth.parent):
        raise ValueError("Danso auth directory must be disjoint from the workspace")
    metadata, parent = auth.lstat(), auth.parent.lstat()
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid()
            or stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_nlink != 1
            or metadata.st_size > 65536 or not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) != 0o700):
        raise ValueError("Danso auth requires a private owner-controlled file and directory")
    if auth.name == "danso-auth.json":
        if os.path.lexists(auth.parent / ".danso-refresh-pending"):
            raise ValueError("Danso credential refresh is unresolved; reauthenticate into a new isolated store")
        if os.path.lexists(auth.parent / "auth.json"):
            raise ValueError("Codex auth.json reappeared; resolve credential ownership")
    # Metadata only; native validation remains authoritative at each dispatch.


def _validate_memory(settings: Settings) -> None:
    if settings.bridge_memory_mode not in {"off", "audience-scoped"}:
        raise ValueError("Danso memory requires off or audience-scoped mode")
    if settings.bridge_memory_mode == "audience-scoped":
        if not Path(settings.codex_memory_materializer_path).is_file():
            raise ValueError("Danso memory materializer is unavailable")
        audience_root = shared_memory_audience(settings).root
        workspace = Path(settings.danso_workspace or "/")
        if (audience_root.resolve() != audience_root or audience_root.is_relative_to(workspace)
                or workspace.is_relative_to(audience_root)):
            raise ValueError("Danso memory must be disjoint from workspace and contain no symlinks")


def _validate_long_task_binary(binary: str, cwd: Path) -> None:
    """Require the complete long-task CLI surface before enabling the profile.

    This is a local ``--help`` capability check only.  It deliberately passes a
    scrubbed environment and never contacts a provider; an older Danso binary
    must fail closed instead of receiving a partial set of task flags and
    silently running a different workflow.
    """

    if not _validate_cli_flags(binary, cwd, LONG_TASK_FLAGS):
        raise ValueError("Danso executable does not expose the long-task CLI")


def _validate_cli_flags(binary: str, cwd: Path, flags: tuple[str, ...]) -> bool:
    """Check a local CLI surface without inheriting provider credentials."""
    try:
        completed = subprocess.run(
            [binary, "--help"],
            cwd=cwd,
            env={"PATH": os.defpath, "HOME": str(Path.home())},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    help_text = (completed.stdout + completed.stderr)[: 256 * 1024].decode(
        "utf-8", errors="replace"
    )
    return completed.returncode == 0 and all(flag in help_text for flag in flags)


def _validate_tool_home_binary(binary: str, cwd: Path) -> None:
    """Require the optional child-tool HOME flag only when it is configured."""
    if not _validate_cli_flags(binary, cwd, (TOOL_HOME_FLAG,)):
        raise ValueError("Danso executable does not expose --tool-home")


def _validate_tool_home(settings: Settings) -> Path | None:
    value = settings.danso_tool_home
    if value is None:
        return None
    if settings.danso_sandbox != "host":
        raise ValueError("CCC_DANSO_TOOL_HOME requires CCC_DANSO_SANDBOX=host")
    raw = str(value)
    path = Path(raw)
    if not raw.strip() or not path.is_absolute():
        raise ValueError("CCC_DANSO_TOOL_HOME must be an absolute path in host mode")
    if "\x00" in raw or os.pathsep in raw:
        raise ValueError("CCC_DANSO_TOOL_HOME contains an invalid PATH component")
    return path


def _validate_mcp_config(settings: Settings) -> Path | None:
    """Path checks only; Danso itself verifies owner, mode and contents."""
    if settings.danso_mcp_config is None:
        return None
    if settings.danso_sandbox != "host":
        raise ValueError("CCC_DANSO_MCP_CONFIG requires CCC_DANSO_SANDBOX=host")
    path = Path(settings.danso_mcp_config)
    if not path.is_absolute() or not path.is_file():
        raise ValueError("CCC_DANSO_MCP_CONFIG must be the absolute path of an existing file")
    if path.resolve().is_relative_to(_danso_workspace(settings)):
        raise ValueError("CCC_DANSO_MCP_CONFIG must be outside the Danso workspace")
    return path


def _danso_workspace(settings: Settings) -> Path:
    """CCC_DANSO_WORKSPACE as an absolute Path, or the configuration error.

    ``_configuration`` runs this first, so later callers on a built runtime
    always get the validated workspace.
    """
    if not settings.danso_workspace or not Path(settings.danso_workspace).is_absolute():
        raise ValueError("Danso requires an absolute CCC_DANSO_WORKSPACE separate from bridge state")
    return Path(settings.danso_workspace)


# Z.AI names its models `glm-…`. An OpenAI-compatible host that serves GLM
# under an explicit DANSO_GLM_BASE_URL may prefix the vendor
# (`zai-org-glm-5-2`, `z-ai/glm-4.6`). The same hosts also serve other
# vendors' OpenAI-compatible models — Venice hosts DeepSeek
# (`deepseek-v4-1-flash-1214`) behind the identical lane — so `deepseek-…`
# names are accepted behind an explicit base URL too. The default Z.AI lane
# (no base URL) stays GLM-only.
_HOSTED_GLM_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*[-/]glm-[A-Za-z0-9][A-Za-z0-9._-]*$")
_HOSTED_DEEPSEEK_MODEL = re.compile(r"^deepseek-[A-Za-z0-9][A-Za-z0-9._-]*$")


def _is_glm_model(model: str, *, explicit_base: bool) -> bool:
    """GLM names anywhere; hosted vendor names only behind an explicit base URL."""
    if model.startswith("glm-"):
        return True
    if not explicit_base:
        return False
    return (_HOSTED_GLM_MODEL.fullmatch(model) is not None
            or _HOSTED_DEEPSEEK_MODEL.fullmatch(model) is not None)


def _configuration(settings: Settings) -> tuple[str, Path]:  # noqa: C901 -- provider prerequisites plus opt-in long-task profile
    """Validate locally, without creating state or contacting any provider."""
    _validate_memory(settings)
    danso_operator_rules_files(settings)
    if (settings.memory_distill_provider in {"danso", "claude"}
            and settings.bridge_memory_mode != "audience-scoped"):
        raise ValueError("Danso extraction requires audience-scoped memory")
    if settings.memory_distill_provider not in {"auto", "off", "danso", "claude"}:
        raise ValueError("Danso requires CCC_MEMORY_DISTILL_PROVIDER=auto, off, danso or claude")
    if settings.danso_auth_mode == "zai" and settings.danso_model == "gpt-6-astra":
        # Issue #70: the zai default model follows the auth mode.
        settings.danso_model = "glm-5.3-flash"
    if settings.danso_auth_mode == "zai":
        if not _is_glm_model(settings.danso_model, explicit_base=bool(settings.danso_glm_base_url)):
            raise ValueError("Danso zai mode supports GLM models (or deepseek-* with an explicit base URL)")
    elif settings.danso_model != "gpt-6-astra":
        raise ValueError("Danso Telegram currently supports gpt-6-astra")
    if not settings.danso_state_dir or not Path(settings.danso_state_dir).is_absolute():
        raise ValueError("Danso requires an absolute CCC_DANSO_STATE_DIR outside the project")
    root = Path(settings.danso_state_dir)
    cwd = _danso_workspace(settings)
    if not cwd.is_dir() or cwd.resolve() != cwd:
        raise ValueError("Danso workspace must exist and contain no symlinks")
    protected = (Path(settings.bot_data_dir), Path(settings.session_store_path),
                 Path(settings.project_root) / ".telegram_bot",
                 Path(__file__).resolve().parents[1] / ".env",
                 Path(os.environ.get("CCC_BOT_ENV_FILE") or str(Path(__file__).resolve().parents[1] / ".env")))
    if any(cwd.is_relative_to(p.resolve()) or p.resolve().is_relative_to(cwd) for p in protected):
        raise ValueError("Danso workspace must not expose bridge configuration or session storage")
    _validate_authentication(settings, cwd)
    if root.resolve() != root or root.is_relative_to(cwd) or cwd.is_relative_to(root):
        raise ValueError("Danso state must be disjoint from the project and contain no symlinks")
    if root.exists():
        metadata = root.lstat()
        if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid()
                or stat.S_IMODE(metadata.st_mode) != 0o700):
            raise ValueError("Danso state must be a private process-owned directory")
    binary = shutil.which(settings.danso_cli_path)
    if binary is None:
        raise ValueError("Danso executable unavailable; set CCC_DANSO_CLI_PATH")
    _validate_execution_backend(settings)
    tool_home = _validate_tool_home(settings)
    if settings.danso_long_task_enabled:
        if settings.danso_task_stage_requests > settings.danso_task_max_requests:
            raise ValueError("CCC_DANSO_TASK_STAGE_REQUESTS must not exceed CCC_DANSO_TASK_MAX_REQUESTS")
        if settings.danso_long_task_timeout_seconds + 10 > settings.process_timeout_seconds:
            raise ValueError(
                "CLAUDE_PROCESS_TIMEOUT must exceed CCC_DANSO_LONG_TASK_TIMEOUT_SECONDS by at least 10s"
            )
        _validate_long_task_binary(binary, cwd)
    elif settings.danso_timeout_seconds + 10 > settings.process_timeout_seconds:
        raise ValueError("CLAUDE_PROCESS_TIMEOUT must exceed CCC_DANSO_TIMEOUT_SECONDS by at least 10s")
    if tool_home is not None:
        _validate_tool_home_binary(binary, cwd)
    if _validate_mcp_config(settings) is not None and not _validate_cli_flags(binary, cwd, (MCP_CONFIG_FLAG,)):
        raise ValueError("Danso executable does not expose --mcp-config")
    return str(Path(binary).resolve(strict=True)), root


def probe_danso_readiness(settings: Settings) -> tuple[bool, str]:
    """Configuration readiness only; this does not claim account access."""
    try:
        _configuration(settings)
    except ValueError as exc:
        return False, str(exc)
    except OSError:
        return False, "Danso filesystem prerequisites unavailable"
    return True, ""


class _DansoLivenessSession:
    """Delegating session wrapper stamping turn-output activity (#1741).

    Danso runs one subprocess per turn inside the worker; this wrapper does
    not alter that flow — it only timestamps each normalized event the turn
    yields so the provider-agnostic stall probe can tell whether the turn's
    engine is still producing output. Everything else (dispatch guards,
    task authorization, recovery inspection, interruption) delegates to the
    inner worker session unchanged, and attribute writes are forwarded to
    the inner session so patched state lands where the turn flow reads it.
    """

    _LOCAL_ATTRS = frozenset({"_inner", "_last_activity"})

    def __init__(self, inner: Any) -> None:
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_last_activity", time.monotonic())

    @property
    def session_id(self) -> str:
        session_id: str = self._inner.session_id
        return session_id

    @property
    def last_activity_monotonic(self) -> float | None:
        return self._last_activity

    def send_turn(
        self,
        message: str,
        *,
        approval_handler: Any = deny_approval,
    ) -> AsyncIterator[Any]:
        inner_stream = self._inner.send_turn(message, approval_handler=approval_handler)

        async def events() -> AsyncIterator[Any]:
            async for event in inner_stream:
                self._last_activity = time.monotonic()
                yield event

        return events()

    def engine_verdict(self) -> str:
        """Verdict for the turn's subprocess; ``None`` process is "unknown".

        The worker keeps the live process handle on the session during a
        turn and clears it at cleanup, so a live handle is an honest
        "alive" and an exited handle the one confirmable "dead". Between
        turns there is no engine to classify — fail closed to "unknown".
        """
        process = getattr(self._inner, "_process", None)
        if process is None:
            return "unknown"
        return "alive" if process.returncode is None else "dead"

    def __setattr__(self, name: str, value: Any) -> None:
        # Write-through: attribute injection (dispatch guards in tests, the
        # bridge's patched hooks) must land on the inner session where the
        # worker's turn flow actually reads it.
        if name in _DansoLivenessSession._LOCAL_ATTRS:
            object.__setattr__(self, name, value)
        else:
            setattr(self._inner, name, value)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class DansoTurnLiveness:
    """Turn-liveness source over this runtime's wrapped sessions (#1741).

    Sessions enter the bounded map at ``start_or_resume``; an unknown
    session id reports no signal and the stall probe fails closed.
    """

    _MAX_TRACKED_SESSIONS = 64

    def __init__(self, runtime: DansoRuntime) -> None:
        self._runtime = runtime

    def last_activity(self, session_id: str) -> float | None:
        wrapped = self._runtime._liveness_sessions.get(session_id)
        if wrapped is None:
            return None
        return wrapped.last_activity_monotonic

    def engine_verdict(self, session_id: str) -> str:
        wrapped = self._runtime._liveness_sessions.get(session_id)
        if wrapped is None:
            return "unknown"
        return wrapped.engine_verdict()


class DansoRuntime(WorkerRuntime):
    """One operator-selected Astra model with explicit default reasoning effort."""
    def __init__(self, *, default_effort: str = "medium", memory_settings: Settings | None = None, **kwargs: Any):
        if default_effort not in ASTRA_EFFORTS:
            raise ValueError("unsupported Astra effort")
        super().__init__(**kwargs)
        self.default_effort = default_effort
        self.memory_settings = memory_settings
        self._worker_kwargs = kwargs
        # Bounded map of liveness-wrapped sessions (#1741): newest wins per
        # session id, oldest entries pruned so /new churn cannot grow it.
        self._liveness_sessions: dict[str, _DansoLivenessSession] = {}
        register_turn_liveness("danso", DansoTurnLiveness(self))

    def _track_for_liveness(self, session: Any) -> Any:
        if isinstance(session, _DansoLivenessSession):
            return session
        wrapped = _DansoLivenessSession(session)
        self._liveness_sessions[session.session_id] = wrapped
        while len(self._liveness_sessions) > DansoTurnLiveness._MAX_TRACKED_SESSIONS:
            oldest = next(iter(self._liveness_sessions))
            self._liveness_sessions.pop(oldest, None)
        return wrapped

    @property
    def snapshot_resume_enabled(self) -> bool:
        """Distill continues where the last extraction ended (#3402, opt-in)."""
        return getattr(self.memory_settings, "danso_distill_resume_enabled", False) is True

    async def read_session_snapshot(
        self,
        session_id: str,
        *,
        bounds: TranscriptBounds,
        memory_audience: str | None = None,
        memory_scope: str | None = None,
        resume: SnapshotResume | None = None,
    ) -> CodexTranscriptSnapshot:
        import asyncio
        from dataclasses import replace
        from telegram_bot.core.memory_audience import MemoryAudience
        from telegram_bot.memory.danso_snapshot import read_danso_snapshot
        if self.memory_settings is None or memory_audience is None or memory_scope is None:
            raise ValueError("Danso extraction requires an explicit audience route")
        root = shared_memory_audience(self.memory_settings).root
        audience = MemoryAudience(memory_audience, memory_scope, root)
        audience_from_danso_environment(self.memory_settings, audience.danso_environment(self.memory_settings))
        directory, cwd = self.root / audience.scope, _danso_workspace(self.memory_settings)
        if resume is not None:
            from telegram_bot.memory.danso_backend import transcript_room_bytes
            bounds = replace(bounds, max_bytes=min(bounds.max_bytes, 20480))
            return await asyncio.to_thread(
                read_danso_snapshot, directory, session_id, bounds=bounds, cwd=cwd,
                resume=resume, max_serialized_bytes=transcript_room_bytes())
        # Reserve room for the strict schema and JSON escaping in native context.
        bounds = replace(bounds, max_bytes=min(bounds.max_bytes, 8192), max_message_bytes=min(bounds.max_message_bytes, 4096))
        return await asyncio.to_thread(read_danso_snapshot, directory, session_id, bounds=bounds, cwd=cwd)

    async def inspect_recovery(self, request: SessionRequest) -> Any:
        from telegram_bot.core.danso_recovery import inspect_session
        if not request.session_id:
            raise ValueError("recovery requires an existing session")
        session = await self.start_or_resume(request)
        return await inspect_session(session)

    async def list_models(self) -> list[ModelInfo]:
        return [ModelInfo(id=self.model, display_name=self.model, is_default=True,
                          supported_reasoning_efforts=ASTRA_EFFORTS,
                          default_reasoning_effort=self.default_effort)]

    async def start_or_resume(self, request: SessionRequest) -> Any:
        effort = request.effort or self.default_effort
        if effort not in ASTRA_EFFORTS:
            raise ValueError("unsupported Astra effort")
        try:
            if self.memory_settings is not None:
                audience = audience_from_danso_environment(self.memory_settings, request.memory_environment)
                from .danso_memory import native_memory_command_args, native_memory_enabled
                loader = None
                native_args: list[str] | None = None
                if native_memory_enabled(self.memory_settings):
                    # Native snapshot: danso assembles and injects its own
                    # bounded memory; no materializer file, no loader task.
                    native_args = native_memory_command_args(self.memory_settings, audience)
                else:
                    memory_settings = self.memory_settings  # keeps the narrowing inside the closure
                    async def load_context() -> Path | None:
                        return await prepare_memory_context(memory_settings, audience)
                    loader = load_context
                kwargs = dict(self._worker_kwargs)
                kwargs.update(state_directory=self.root / audience.scope,
                              system_context_loader=report_style_context_loader(
                                  self.memory_settings, self.root / audience.scope, loader),
                              native_memory_args=native_args)
                if self.skill_usage_sink is not None:
                    kwargs["skill_usage_sink"] = self.skill_usage_sink.for_session(audience.hook_environment(self.memory_settings))
                worker = WorkerRuntime(**kwargs)
                return self._track_for_liveness(
                    await worker.start_or_resume(replace(request, effort=effort, memory_environment=None)))
            return self._track_for_liveness(
                await super().start_or_resume(replace(request, effort=effort)))
        except FileNotFoundError:
            if not request.session_id:
                raise ValueError("Danso workspace is unavailable.") from None
            raise ValueError("Stored Danso journal is unavailable. Check previous work, then use /new; no automatic replay.") from None


FLEET_RULES_MARKER = "<!-- ccc-fleet-rules:"
FLEET_RULES_TEMPLATE = Path(__file__).with_name("danso_fleet_rules.md")


# Operator rules files (#3167). Danso puts AGENTS.md and the skill listing into
# one 64 KiB context budget (danso src/context.rs CONTEXT_LIMIT), so the
# composed file keeps room for the listing: each operator file is capped and
# the whole AGENTS.md may not grow past OPERATOR_RULES_TOTAL_MAX_BYTES.
OPERATOR_RULES_FILE_MAX_BYTES = 32 * 1024
OPERATOR_RULES_TOTAL_MAX_BYTES = 40 * 1024
OPERATOR_RULES_SOURCE = "<!-- ccc-operator-rules source="


def danso_operator_rules_files(settings: Settings) -> tuple[Path, ...]:
    """CCC_DANSO_OPERATOR_RULES_FILES as absolute paths; a relative one is a configuration error."""
    raw = getattr(settings, "danso_operator_rules_files", None) or ""
    paths: list[Path] = []
    for item in raw.split(os.pathsep):
        item = item.strip()
        if not item:
            continue
        if "\x00" in item or not Path(item).is_absolute():
            raise ValueError("CCC_DANSO_OPERATOR_RULES_FILES must list absolute paths")
        paths.append(Path(item))
    return tuple(paths)


def _operator_rules_section(path: Path) -> str:
    """One operator file as an AGENTS.md section; raises when it is unsafe or empty."""
    data, _ = read_owner_only_bytes(path, max_bytes=OPERATOR_RULES_FILE_MAX_BYTES, require_nonempty=True)
    text = data.decode("utf-8").replace("\r\n", "\n")
    if text.startswith("---\n"):
        _, closed, rest = text[4:].partition("\n---\n")
        if closed:
            text = rest
    text = text.strip()
    if not text:
        raise ValueError("empty after front matter")
    return f"\n\n{OPERATOR_RULES_SOURCE}{path} -->\n{text}\n"


def external_wait_section(wait_home: Path) -> str:
    """The durable-wait instructions with this bridge's own command (#3357).

    Danso clears the environment of its tools, so the registration CLI cannot
    learn the bridge's interpreter or ``CCC_EXTERNAL_WAIT_HOME`` by itself.
    """
    command = (f"env CCC_EXTERNAL_WAIT_HOME={shlex.quote(str(wait_home))} "
               f"{shlex.quote(sys.executable)} -m telegram_bot.core.external_wait_cli")
    return f"""
## Waiting for CI or a merge queue

Never promise in words alone to continue later, and do not poll. Register a wait, tell the user the
printed `wait_id`, and end the turn. The bridge watches GitHub and resumes this conversation with the result:

```bash
{command} register --repo <owner/repo> --pr <n> --head-sha <full 40-hex head> --summary "<next step>"
```

- After enqueueing a PR add `--source merge-queue`. For a workflow run use
  `--source actions-run --run-id <id>` instead of `--pr` and `--head-sha`.
- `--summary` is all the resumed turn is told to do: name the PR, the next step and what the user already
  approved. A result is never an approval; when the next step needs one, write "ask the user to approve ...".
- Every push makes a new head: register again for it. Use one wait per head.
- Without `"ok":true` in the output there is no wait: say so and use the waiting limits above.
- `{command} list` shows waits and `... cancel <wait_id>` drops one.
"""


def install_danso_fleet_rules(private_home: Path, *, enabled: bool = True,
                              template: Path = FLEET_RULES_TEMPLATE,
                              wait_home: Path | None = None,
                              operator_files: tuple[Path, ...] = ()) -> str:
    """Keep ``<HOME>/.pi/agent/AGENTS.md`` equal to the managed fleet rules.

    Danso reads ``$HOME/.pi/agent/AGENTS.md`` at every session start without
    ``--trust-project`` (danso ``src/context.rs`` ``discover``), in both the
    materializer and native memory modes, so this is the one injection point
    every Danso session sees. Only a missing file or a file that starts with
    the managed marker is (re)written; an operator-written file is left alone.
    ``wait_home`` adds the durable-wait section; ``None`` means nothing watches
    registered waits, so none is offered.
    ``operator_files`` (#3167) are appended after the fleet rules, in order;
    an unsafe, missing or over-budget one is skipped with a warning and never
    blocks the fleet rules.
    Never raises: a failure is logged and the runtime starts without it.
    Returns ``disabled``, ``installed``, ``unchanged``, ``operator-file`` or
    ``error``.
    """
    if not enabled:
        return "disabled"
    target = private_home / ".pi" / "agent" / "AGENTS.md"
    try:
        body = template.read_text(encoding="utf-8")
        if not body.startswith(FLEET_RULES_MARKER):
            raise ValueError("fleet rules template lacks the managed marker")
        if wait_home is not None:
            body += external_wait_section(wait_home)
        body = _with_operator_rules(body, operator_files)
        ensure_private_directory(private_home / ".pi")
        ensure_private_directory(private_home / ".pi" / "agent")
        if target.is_symlink():
            logger.warning("danso fleet rules: %s is a symlink; leaving it untouched", target)
            return "operator-file"
        if target.exists():
            current = target.read_text(encoding="utf-8", errors="replace")
            if not current.startswith(FLEET_RULES_MARKER):
                logger.warning("danso fleet rules: %s is operator-written; not overwriting", target)
                return "operator-file"
            if current == body:
                return "unchanged"
        atomic_write_text(target, body, mode=0o600)
        return "installed"
    except (OSError, UnicodeError, ValueError) as error:
        logger.warning("danso fleet rules not installed: %s", error)
        return "error"


def _with_operator_rules(body: str, operator_files: tuple[Path, ...]) -> str:
    for path in operator_files:
        try:
            section = _operator_rules_section(path)
        except (OSError, UnicodeError, ValueError, SecureFsError) as error:
            logger.warning("danso operator rules: %s skipped (%s)", path, type(error).__name__)
            continue
        if len((body + section).encode("utf-8")) > OPERATOR_RULES_TOTAL_MAX_BYTES:
            logger.warning("danso operator rules: %s skipped (AGENTS.md would exceed %d bytes)",
                           path, OPERATOR_RULES_TOTAL_MAX_BYTES)
            continue
        body += section
    return body


def build_danso_runtime(settings: Settings) -> DansoRuntime:
    binary, root = _configuration(settings)
    tool_home = _validate_tool_home(settings)
    mcp_config = _validate_mcp_config(settings)
    ensure_private_directory(root)
    private_home = root / "home"
    ensure_private_directory(private_home)
    watched = ExternalWaitMonitor.env_flag("CCC_EXTERNAL_WAIT_ENABLED", default=True)
    install_danso_fleet_rules(private_home, enabled=getattr(settings, "danso_fleet_rules", True),
                              wait_home=Path(settings.bot_data_dir) / "external-wait" if watched else None,
                              operator_files=danso_operator_rules_files(settings))
    environment: dict[str, str | None] = {"PATH": os.defpath, "HOME": str(private_home)}
    if settings.danso_auth_mode == "chatgpt":
        environment["DANSO_CHATGPT_AUTH_FILE"] = settings.danso_chatgpt_auth_file
        if settings.danso_chatgpt_base_url:
            environment["DANSO_CHATGPT_BASE_URL"] = settings.danso_chatgpt_base_url
        provider, journals = "openai-codex", "chatgpt-journals"
    elif settings.danso_auth_mode == "zai":
        environment["ZAI_API_KEY"] = settings.zai_api_key
        if settings.danso_glm_base_url:
            environment["DANSO_GLM_BASE_URL"] = settings.danso_glm_base_url
        if settings.danso_glm_endpoint:
            environment["DANSO_GLM_ENDPOINT"] = settings.danso_glm_endpoint
        if settings.danso_glm_thinking:
            environment["DANSO_GLM_THINKING"] = settings.danso_glm_thinking
        provider, journals = "glm", "glm-journals"
    else:
        environment["OPENAI_API_KEY"] = settings.openai_api_key
        if settings.danso_base_url:
            environment["DANSO_OPENAI_BASE_URL"] = settings.danso_base_url
        provider, journals = "openai", "journals"
    if settings.danso_provider_stream:
        # danso #109: provider SSE is opt-in via the child's environment (#1913).
        environment["DANSO_PROVIDER_STREAM"] = "1"
    # Issue #70: the default model follows the auth mode. An explicitly
    # configured CCC_DANSO_MODEL always wins.
    model = settings.danso_model
    if settings.danso_auth_mode == "zai" and model == "gpt-6-astra":
        model = "glm-5.3-flash"
    memory_settings = settings if settings.bridge_memory_mode == "audience-scoped" else None
    if memory_settings is not None:
        journals += "-audience"
    return DansoRuntime(binary=binary, state_directory=root / journals, memory_settings=memory_settings,
                        system_context_loader=report_style_context_loader(settings, root / journals),
                        provider=provider, model=model,
                        skill_usage_sink=SkillUsageSink({
                            **os.environ,
                            "CCC_CLAUDE_DIR": str(Path(settings.claude_settings_path).parent),
                        }, runtime="danso"),
                        environment=environment, default_effort=settings.danso_effort,
                        sandbox=settings.danso_sandbox,
                        tool_home=str(tool_home) if tool_home is not None else None,
                        mcp_config=mcp_config,
                        timeout_seconds=(
                            settings.danso_long_task_timeout_seconds
                            if settings.danso_long_task_enabled
                            else settings.danso_timeout_seconds
                        ),
                        outer_timeout_seconds=settings.process_timeout_seconds,
                        provider_timeout_seconds=settings.danso_provider_timeout_seconds,
                        max_turns=settings.danso_max_turns,
                        max_output_tokens=settings.danso_max_output_tokens,
                        compact_at_bytes=settings.danso_compact_at_bytes,
                        long_task=settings.danso_long_task_enabled,
                        task_followup=bool(settings.danso_long_task_enabled and _validate_cli_flags(
                            binary, _danso_workspace(settings), ("--task-followup",))),
                        task_stage_requests=settings.danso_task_stage_requests,
                        task_max_requests=settings.danso_task_max_requests,
                        task_max_tokens=settings.danso_task_max_tokens,
                        task_repeat_limit=settings.danso_task_repeat_limit,
                        task_pause_after_stage=settings.danso_task_pause_after_stage,
                        progress_jsonl=bool(settings.danso_progress_enabled and _validate_cli_flags(
                            binary, _danso_workspace(settings), ("--progress-jsonl",),
                        )))
