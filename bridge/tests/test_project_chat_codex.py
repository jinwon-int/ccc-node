"""Deterministic ProjectChat coverage for the provider-neutral runtime path."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import stat
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

# Imported at module scope on purpose: this module collects before the test
# modules that inject spec-less claude_agent_sdk stubs, so these classes are
# the same import generation the telegram_bot.core.project_chat* chain bound —
# required for the isinstance routing in the SDK frame observer tests below.
from claude_agent_sdk import RateLimitEvent, RateLimitInfo, ResultMessage

from telegram_bot.core.agent_runtime import (
    AgentEvent,
    ApprovalDecision,
    ApprovalHandler,
    ApprovalRequestEvent,
    ApprovalResolvedEvent,
    CompletionEvent,
    DelegatedTaskLifecycleEvent,
    ErrorEvent,
    MessageCompletedEvent,
    ModelInfo,
    ReasoningDeltaEvent,
    ResultEvent,
    SessionHistory,
    SessionHistoryMessage,
    SessionRequest,
    SessionSummary,
    StreamActivityEvent,
    TextDeltaEvent,
    ToolCompletedEvent,
    ToolStartedEvent,
    deny_approval,
)
from telegram_bot.core.pending_run import PendingRunProgress
from telegram_bot.core.project_chat import ProjectChatHandler
from telegram_bot.core.project_chat_types import AgentSessionEntry
from telegram_bot.core.task_ledger import TaskLedger
from telegram_bot.utils.session_resource_guard import (
    default_session_tree_rss_limit_mb,
    host_memory_pressure,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _real_settings_class():
    sys.modules.pop("telegram_bot.utils.config", None)
    return importlib.import_module("telegram_bot.utils.config").Settings


def _reload_real_module(name: str):
    sys.modules.pop(name, None)
    return importlib.import_module(name)


def _settings(tmp_path: Path, provider: str = "codex") -> SimpleNamespace:
    return SimpleNamespace(
        agent_provider=provider,
        project_root=tmp_path,
        execution_profile="strict-project",
        bash_policy="disabled",
        allowed_user_ids=[7],
        require_allowlist=True,
        claude_cli_path=None,
        claude_settings_path=tmp_path / "claude" / "settings.json",
        enable_streaming=False,
        enable_partial_streaming=False,
        bot_data_dir=None,
        task_ledger_path=None,
        session_guard_enabled=False,
    )


class FakeSession:
    def __init__(self, session_id: str, events: list[AgentEvent] | None = None) -> None:
        self.session_id = session_id
        self.events = events or [TextDeltaEvent("ok"), CompletionEvent("end_turn")]
        self.messages: list[str] = []
        self.approvals: list[ApprovalDecision] = []
        self.interrupt_calls = 0

    def send_turn(
        self,
        message: str,
        *,
        approval_handler: ApprovalHandler = deny_approval,
    ) -> AsyncIterator[AgentEvent]:
        async def stream() -> AsyncIterator[AgentEvent]:
            self.messages.append(message)
            for event in self.events:
                if isinstance(event, ApprovalRequestEvent):
                    self.approvals.append(await approval_handler(event))
                yield event

        return stream()

    async def interrupt(self) -> None:
        self.interrupt_calls += 1


class CloseableFakeSession(FakeSession):
    def __init__(self, session_id: str, events: list[AgentEvent] | None = None) -> None:
        super().__init__(session_id, events)
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1


class ProviderWorkFakeSession(CloseableFakeSession):
    """Idle to the registry, but may own provider work (#2291 seams)."""

    def __init__(self, session_id: str) -> None:
        super().__init__(session_id)
        self.inflight = False
        self.background = 0
        self.background_age = 30.0
        self.probe_error = False
        self.reader_alive = True
        self._task_ages: list[float] | None = None

    def provider_reader_alive(self) -> bool:
        return self.reader_alive

    def autonomous_turn_inflight(self) -> bool:
        if self.probe_error:
            raise RuntimeError("probe failed")
        return self.inflight

    def recent_background_task_count(self, now: float, max_age: float) -> int:
        return sum(1 for age in self.task_ages if age < max_age)

    @property
    def task_ages(self) -> list[float]:
        return self._task_ages if self._task_ages is not None else (
            [self.background_age] * self.background
        )

    def background_workload_snapshot(self, now: float) -> tuple[int, float]:
        return self.background, self.background_age if self.background else 0.0


class BlockingInterruptSession(FakeSession):
    def __init__(self, session_id: str) -> None:
        super().__init__(session_id)
        self.interrupt_started = asyncio.Event()
        self.interrupt_release = asyncio.Event()

    async def interrupt(self) -> None:
        self.interrupt_calls += 1
        self.interrupt_started.set()
        await self.interrupt_release.wait()


class FakeRuntime:
    def __init__(self, sessions: list[FakeSession] | None = None) -> None:
        self.sessions = sessions or []
        self.requests: list[SessionRequest] = []
        self.close_calls = 0
        self.recycle_calls = 0
        self.supports_session_browsing = True
        self.session_summaries = (SessionSummary("thread-1", preview="hello"),)
        self.session_history = SessionHistory(
            "thread-1", (SessionHistoryMessage("assistant", "world"),)
        )

    async def start_or_resume(self, request: SessionRequest) -> FakeSession:
        self.requests.append(request)
        if self.sessions:
            return self.sessions.pop(0)
        return FakeSession(request.session_id or f"new-{len(self.requests)}")

    async def list_models(self):
        return (ModelInfo("codex-test", "Codex Test"),)

    async def list_sessions(self, *, limit: int = 10):
        return self.session_summaries[:limit]

    async def read_session(self, session_id: str, *, limit: int = 5):
        assert session_id == self.session_history.session_id
        return SessionHistory(session_id, self.session_history.messages[-limit:])

    async def close(self) -> None:
        self.close_calls += 1

    async def recycle(self) -> bool:
        self.recycle_calls += 1
        return True


def _handler(tmp_path: Path, runtime: FakeRuntime) -> ProjectChatHandler:
    handler = ProjectChatHandler(settings=_settings(tmp_path), agent_runtime=runtime)
    handler._task_ledger_cache = False
    return handler


def test_handler_uses_validated_process_timeout(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    settings.process_timeout_seconds = 3600
    settings.delegated_task_stall_seconds = 1800

    handler = ProjectChatHandler(settings=settings, agent_runtime=FakeRuntime())

    assert handler._process_timeout_seconds == 3600


@pytest.mark.anyio
async def test_shutdown_drain_rejects_new_turn_before_provider_admission(
    tmp_path: Path,
) -> None:
    runtime = FakeRuntime()
    handler = _handler(tmp_path, runtime)

    assert handler.begin_drain() is True
    assert handler.begin_drain() is False
    response = await handler.process_message("too late", user_id=7, chat_id=70)

    assert response.success is False
    assert response.error == "bridge_draining"
    assert runtime.requests == []


def test_workload_snapshot_includes_optional_provider_background_work(
    tmp_path: Path,
) -> None:
    handler = _handler(tmp_path, FakeRuntime())
    session = SimpleNamespace(
        background_workload_snapshot=lambda now: (1, 23.0),
    )
    handler._agent_session_registry.put_cached(
        (7, 70),
        AgentSessionEntry(session=session, last_used_at=1.0),
    )

    assert handler.workload_snapshot(100.0) == (1, 23.0)


def test_workload_snapshot_counts_provider_autonomous_turn(tmp_path: Path) -> None:
    """#2305: a task-notification continuation is idle to the registry but
    must keep restart gating busy, aged by the provider's own snapshot."""
    handler = _handler(tmp_path, FakeRuntime())
    session = SimpleNamespace(
        autonomous_workload_snapshot=lambda now: (1, 42.0),
        autonomous_turn_inflight=lambda: True,
    )
    handler._agent_session_registry.put_cached(
        (7, 70),
        AgentSessionEntry(session=session, last_used_at=1.0),
    )

    assert handler.workload_snapshot(100.0) == (1, 42.0)
    assert handler.foreground_workload_snapshot(100.0) == (0, 0.0)


def test_workload_snapshot_falls_back_to_autonomous_inflight_seam(
    tmp_path: Path,
) -> None:
    handler = _handler(tmp_path, FakeRuntime())
    busy = ProviderWorkFakeSession("busy")
    busy.inflight = True
    idle = ProviderWorkFakeSession("idle")
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=busy, last_used_at=1.0)
    )
    handler._agent_session_registry.put_cached(
        (8, 80), AgentSessionEntry(session=idle, last_used_at=1.0)
    )

    assert handler.workload_snapshot(100.0) == (1, 0.0)


def test_workload_snapshot_sums_autonomous_turn_with_background_and_active(
    tmp_path: Path,
) -> None:
    handler = _handler(tmp_path, FakeRuntime())
    session = SimpleNamespace(
        background_workload_snapshot=lambda now: (1, 23.0),
        autonomous_workload_snapshot=lambda now: (1, 42.0),
    )
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=session, last_used_at=1.0)
    )
    handler._agent_session_registry.register_active((8, 80), object(), started_at=90.0)

    assert handler.workload_snapshot(100.0) == (3, 42.0)


def test_workload_snapshot_skips_a_failing_autonomous_probe(tmp_path: Path) -> None:
    handler = _handler(tmp_path, FakeRuntime())

    def broken(now: float) -> tuple[int, float]:
        raise RuntimeError("probe failed")

    session = SimpleNamespace(
        background_workload_snapshot=lambda now: (1, 23.0),
        autonomous_workload_snapshot=broken,
    )
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=session, last_used_at=1.0)
    )

    assert handler.workload_snapshot(100.0) == (1, 23.0)


def test_foreground_workload_snapshot_excludes_provider_background_work(
    tmp_path: Path,
) -> None:
    """#1291: background tasks legitimately outlive the turn timeout, so the
    request-lifetime leak alert must measure active interactive turns only.
    Complement of the fold test above: same state, no fold in this snapshot."""
    handler = _handler(tmp_path, FakeRuntime())
    session = SimpleNamespace(
        background_workload_snapshot=lambda now: (1, 23.0),
    )
    handler._agent_session_registry.put_cached(
        (7, 70),
        AgentSessionEntry(session=session, last_used_at=1.0),
    )
    # A cached-only session (background task still running, turn long gone)
    # contributes nothing; an active turn does.
    assert handler.foreground_workload_snapshot(100.0) == (0, 0.0)

    handler._agent_session_registry.register_active((8, 80), object(), started_at=40.0)
    count, oldest = handler.foreground_workload_snapshot(100.0)
    assert count == 1
    assert oldest == 60.0


async def _wait_until(predicate, *, timeout: float = 5.0) -> None:
    # 5 s, not 1 s: on a loaded merge-group runner (three interpreters with
    # coverage) the 1 s budget expired before the fake session even ran its
    # first step (#2446, bridge-tests 3.11). Real hangs still fail fast.
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0)


def test_project_chat_registry_has_no_parallel_mapping_aliases(tmp_path: Path) -> None:
    handler = _handler(tmp_path, FakeRuntime())

    for legacy_name in (
        "_agent_sessions",
        "_agent_active_sessions",
        "_agent_active_generations",
        "_agent_generation_counters",
        "_agent_started_at",
        "_agent_waiting_for_turn",
    ):
        assert not hasattr(handler, legacy_name)


@pytest.mark.anyio
async def test_project_chat_binds_opaque_codex_audiences_at_request_time(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    settings.bridge_memory_mode = "audience-scoped"
    settings.telegram_session_scope = "shared-groups"
    settings.bot_data_dir = tmp_path / ".telegram_bot"
    settings.bridge_memory_audience_root = None
    settings.bridge_memory_audience_key_path = None
    settings.bridge_unsafe_shared_all_memory = False
    settings.codex_audience_auth_mode = "keyring"
    settings.hook_policy_environment = lambda: {"CCC_NODE_ISOLATION_PROFILE": "external"}
    runtime = FakeRuntime()
    handler = ProjectChatHandler(settings=settings, agent_runtime=runtime)
    handler._task_ledger_cache = False

    await handler.process_message("private", 934719283, 934719283, new_session=True)
    await handler.process_message("shared", 934719283, -100456, new_session=True)

    private_env = runtime.requests[0].memory_environment
    shared_env = runtime.requests[1].memory_environment
    assert private_env is not None and shared_env is not None
    assert private_env["CCC_MEMORY_AUDIENCE"] == "private"
    assert shared_env["CCC_MEMORY_AUDIENCE"] == "shared"
    assert private_env["CODEX_HOME"] != shared_env["CODEX_HOME"]
    serialized = repr((private_env, shared_env))
    assert "934719283" not in serialized
    assert "-100456" not in serialized


@pytest.mark.anyio
async def test_project_chat_binds_opaque_claude_audiences_at_request_time(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, provider="claude")
    settings.bridge_memory_mode = "audience-scoped"
    settings.telegram_session_scope = "shared-groups"
    settings.bot_data_dir = tmp_path / ".telegram_bot"
    settings.bridge_memory_audience_root = None
    settings.bridge_memory_audience_key_path = None
    settings.bridge_unsafe_shared_all_memory = False
    settings.hook_policy_environment = lambda: {
        "CCC_NODE_ISOLATION_PROFILE": "external"
    }
    runtime = FakeRuntime()
    handler = ProjectChatHandler(settings=settings, agent_runtime=runtime)
    handler._task_ledger_cache = False

    await handler.process_message("private", 934719283, 934719283, new_session=True)
    await handler.process_message("shared", 934719283, -100456, new_session=True)

    private_env = runtime.requests[0].memory_environment
    shared_env = runtime.requests[1].memory_environment
    assert private_env is not None and shared_env is not None
    assert private_env["CCC_MEMORY_AUDIENCE"] == "private"
    assert shared_env["CCC_MEMORY_AUDIENCE"] == "shared"
    assert private_env["CCC_STATE_DIR"] != shared_env["CCC_STATE_DIR"]
    assert private_env["CCC_MEMORY_SHARED_STATE_DIR"] == shared_env["CCC_STATE_DIR"]
    assert "CODEX_HOME" not in private_env
    assert "CODEX_HOME" not in shared_env
    serialized = repr((private_env, shared_env))
    assert "934719283" not in serialized
    assert "-100456" not in serialized


@pytest.mark.anyio
async def test_project_chat_binds_opaque_piri_audiences_at_request_time(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, provider="piri")
    settings.bridge_memory_mode = "audience-scoped"
    settings.telegram_session_scope = "shared-groups"
    settings.bot_data_dir = tmp_path / ".telegram_bot"
    settings.bridge_memory_audience_root = None
    settings.bridge_memory_audience_key_path = None
    settings.bridge_unsafe_shared_all_memory = False
    runtime = FakeRuntime()
    handler = ProjectChatHandler(settings=settings, agent_runtime=runtime)
    handler._task_ledger_cache = False

    await handler.process_message("private", 934719283, 934719283, new_session=True)
    await handler.process_message("shared", 934719283, -100456, new_session=True)

    private_env = runtime.requests[0].memory_environment
    shared_env = runtime.requests[1].memory_environment
    assert private_env is not None and shared_env is not None
    assert private_env["CCC_MEMORY_AUDIENCE"] == "private"
    assert shared_env["CCC_MEMORY_AUDIENCE"] == "shared"
    assert (
        private_env["PIRI_CODING_AGENT_SESSION_DIR"]
        != shared_env["PIRI_CODING_AGENT_SESSION_DIR"]
    )
    assert "CODEX_HOME" not in private_env


def test_agent_provider_settings_default_and_reject_unknown(tmp_path: Path) -> None:
    settings_class = _real_settings_class()
    environ = {"HOME": str(tmp_path), "TELEGRAM_BOT_TOKEN": "123456:test"}

    settings = settings_class.load(
        project_root=tmp_path / "project",
        environ=environ,
        bot_env_file=tmp_path / "missing.env",
    )

    assert settings.agent_provider == "claude"
    assert settings.codex_cli_path == str(tmp_path / ".claude" / "hooks" / "ccc-codex")
    assert settings.piri_cli_path == "piri"
    assert settings.codex_memory_materializer_path == str(
        tmp_path / ".claude" / "hooks" / "ccc_codex_memory.py"
    )
    assert settings.session_guard_enabled is True
    assert settings.busy_notice_enabled is True
    assert settings.busy_notice_min_elapsed_seconds == 10.0
    assert settings.followup_queue_cap == 32
    assert settings.followup_failure_notification_cap == 32
    assert settings.followup_retry_backoff_seconds == (1.0, 5.0, 30.0)
    assert settings.followup_worker_restart_cap == 3
    assert settings.followup_worker_restart_backoff_seconds == 1.0
    assert settings.approval_stall_seconds == 120.0
    assert settings.session_guard_interval_seconds == 60.0
    assert settings.session_idle_ttl_seconds == 4 * 60 * 60
    assert settings.max_resident_sessions == 2
    # Unset: scales to this host's real memory rather than a fixed 1024 (#1277).
    assert settings.session_tree_rss_limit_mb == default_session_tree_rss_limit_mb()
    assert settings.codex_max_session_attachments == 2
    codex_settings = settings_class.load(
        project_root=tmp_path / "project",
        environ={
            **environ,
            "CCC_AGENT_PROVIDER": "codex",
            "CCC_CODEX_CLI_PATH": "/opt/bin/codex-test",
            "CCC_CODEX_MEMORY_MATERIALIZER_PATH": "/opt/lib/ccc-materialize",
            "CCC_CODEX_MEMORY_BOOTSTRAP_TIMEOUT_SEC": "4.5",
            "CCC_BRIDGE_SESSION_GUARD_ENABLED": "false",
            "CCC_BRIDGE_BUSY_NOTICE_ENABLED": "false",
            "CCC_BRIDGE_BUSY_NOTICE_MIN_ELAPSED_SECONDS": "30",
            "CCC_BRIDGE_FOLLOWUP_QUEUE_CAP": "48",
            "CCC_BRIDGE_FOLLOWUP_FAILURE_NOTIFICATION_CAP": "24",
            "CCC_BRIDGE_FOLLOWUP_RETRY_BACKOFF_SECONDS": "0.5,2,9",
            "CCC_BRIDGE_FOLLOWUP_WORKER_RESTART_CAP": "5",
            "CCC_BRIDGE_FOLLOWUP_WORKER_RESTART_BACKOFF_SECONDS": "2.5",
            "CCC_APPROVAL_STALL_SECONDS": "45",
            "CCC_BRIDGE_SESSION_GUARD_INTERVAL_SECONDS": "120",
            "CCC_BRIDGE_SESSION_IDLE_TTL_SECONDS": "7200",
            "CCC_BRIDGE_MAX_RESIDENT_SESSIONS": "3",
            "CCC_BRIDGE_SESSION_TREE_RSS_LIMIT_MB": "2048",
            "CCC_BRIDGE_CODEX_MAX_ATTACHMENTS": "4",
        },
        bot_env_file=tmp_path / "missing.env",
    )
    assert codex_settings.agent_provider == "codex"
    assert codex_settings.codex_cli_path == "/opt/bin/codex-test"
    assert codex_settings.codex_memory_materializer_path == "/opt/lib/ccc-materialize"
    assert codex_settings.codex_memory_bootstrap_timeout_seconds == 4.5
    assert codex_settings.session_guard_enabled is False
    assert codex_settings.busy_notice_enabled is False
    assert codex_settings.busy_notice_min_elapsed_seconds == 30.0
    assert codex_settings.followup_queue_cap == 48
    assert codex_settings.followup_failure_notification_cap == 24
    assert codex_settings.followup_retry_backoff_seconds == (0.5, 2.0, 9.0)
    assert codex_settings.followup_worker_restart_cap == 5
    assert codex_settings.followup_worker_restart_backoff_seconds == 2.5
    assert codex_settings.approval_stall_seconds == 45.0
    assert codex_settings.session_guard_interval_seconds == 120.0
    assert codex_settings.session_idle_ttl_seconds == 7200
    assert codex_settings.max_resident_sessions == 3
    assert codex_settings.session_tree_rss_limit_mb == 2048
    assert codex_settings.codex_max_session_attachments == 4
    piri_settings = settings_class.load(
        project_root=tmp_path / "project",
        environ={
            **environ,
            "CCC_AGENT_PROVIDER": "piri",
            "CCC_PIRI_CLI_PATH": "/opt/bin/piri-test",
            "CCC_USAGE_BUDGET_TOKENS_PIRI": "1234",
        },
        bot_env_file=tmp_path / "missing.env",
    )
    assert piri_settings.agent_provider == "piri"
    assert piri_settings.piri_cli_path == "/opt/bin/piri-test"
    assert piri_settings.usage_budget_tokens_piri == 1234
    custom_harness = tmp_path / "custom-claude"
    custom_settings = settings_class.load(
        project_root=tmp_path / "project",
        environ={
            **environ,
            "CCC_CLAUDE_DIR": str(custom_harness),
        },
        bot_env_file=tmp_path / "missing.env",
    )
    assert custom_settings.codex_cli_path == str(custom_harness / "hooks" / "ccc-codex")
    assert custom_settings.codex_memory_materializer_path == str(
        custom_harness / "hooks" / "ccc_codex_memory.py"
    )
    assert custom_settings.claude_settings_path == custom_harness / "settings.json"
    assert custom_settings.logs_dir == tmp_path / "project" / ".telegram_bot" / "logs"
    assert custom_settings.session_store_path == (
        tmp_path / "project" / ".telegram_bot" / "sessions.json"
    )
    with pytest.raises(ValidationError, match="CCC_AGENT_PROVIDER|agent_provider"):
        settings_class.load(
            project_root=tmp_path / "project",
            environ={**environ, "CCC_AGENT_PROVIDER": "unknown"},
            bot_env_file=tmp_path / "missing.env",
        )


def test_claude_accepts_injected_runtime(tmp_path: Path) -> None:
    # #584 slice C-2: every provider runs behind the AgentRuntime seam. Codex
    # REQUIRES an injected runtime at construction; Claude accepts one (the
    # composition root always injects ClaudeRuntime) and a runtime-less
    # construction stays a unit-test convenience that fails fast on
    # process_message via _require_runtime.
    runtime = FakeRuntime()

    handler = ProjectChatHandler(
        settings=_settings(tmp_path, provider="claude"),
        agent_runtime=runtime,
    )

    assert handler._agent_runtime is runtime

    direct = ProjectChatHandler(settings=_settings(tmp_path, provider="claude"))
    assert direct._agent_runtime is None
    with pytest.raises(RuntimeError, match="runtime is unavailable"):
        asyncio_run_process_message(direct)


def asyncio_run_process_message(handler: ProjectChatHandler) -> None:
    import asyncio as _asyncio

    _asyncio.run(handler.process_message("hello", user_id=1, chat_id=2))


def test_claude_adapter_env_flag_is_a_harmless_noop(tmp_path: Path) -> None:
    # #584 slice C-2 removed the legacy direct SDK path and its
    # CCC_CLAUDE_RUNTIME_ADAPTER kill-switch. A node that still exports the
    # old flag must keep composing the ClaudeRuntime adapter unchanged.
    settings_class = _real_settings_class()
    _reload_real_module("telegram_bot.utils.chat_logger")
    _reload_real_module("telegram_bot.utils.health")
    from telegram_bot.__main__ import build_context
    from telegram_bot.core.claude_runtime import ClaudeRuntime

    settings = settings_class.load(
        project_root=tmp_path / "project",
        environ={
            "HOME": str(tmp_path),
            "TELEGRAM_BOT_TOKEN": "123456:test",
            "CCC_CLAUDE_RUNTIME_ADAPTER": "0",
        },
        bot_env_file=tmp_path / "missing.env",
    )
    assert settings.agent_provider == "claude"
    assert not hasattr(settings, "claude_runtime_adapter")

    context = build_context(settings, sdk_factory=object(), telegram_port=lambda: None)

    assert isinstance(context.agent_runtime, ClaudeRuntime)
    assert context.project_chat._agent_runtime is context.agent_runtime


def test_claude_default_build_context_injects_claude_runtime(tmp_path: Path) -> None:
    # #584: the Claude provider always routes through the ClaudeRuntime
    # adapter; build_context forwards the injectable SDK client factory to it.
    settings_class = _real_settings_class()
    _reload_real_module("telegram_bot.utils.chat_logger")
    _reload_real_module("telegram_bot.utils.health")
    from telegram_bot.__main__ import build_context
    from telegram_bot.core.claude_runtime import ClaudeRuntime
    from telegram_bot.core.conversation_paths import claude_project_dir_name

    settings = settings_class.load(
        project_root=tmp_path / "project",
        environ={
            "HOME": str(tmp_path),
            "TELEGRAM_BOT_TOKEN": "123456:test",
        },
        bot_env_file=tmp_path / "missing.env",
    )
    sdk_factory = object()
    context = build_context(settings, sdk_factory=sdk_factory, telegram_port=lambda: None)

    assert isinstance(context.agent_runtime, ClaudeRuntime)
    assert context.agent_runtime._sdk_client_factory is sdk_factory
    # #623: the composition root binds the validated settings so the adapter
    # applies the execution-profile boundary builders.
    assert context.agent_runtime._settings is settings
    assert context.project_chat._agent_runtime is context.agent_runtime
    # Transcripts browsing resolves exactly like the direct path's
    # ProjectChatHandler.conversations_dir (~/.claude/projects/<project-dir>).
    expected_dir = (
        Path.home()
        / ".claude"
        / "projects"
        / claude_project_dir_name((tmp_path / "project").resolve())
    )
    assert context.agent_runtime._transcripts_dir == expected_dir
    assert context.project_chat.conversations_dir == expected_dir

    # An explicitly injected runtime is still respected.
    injected = FakeRuntime()
    override = build_context(
        settings,
        agent_runtime=injected,
        sdk_factory=object(),
        telegram_port=lambda: None,
    )
    assert override.agent_runtime is injected
    assert override.project_chat._agent_runtime is injected


def test_piri_build_context_injects_unrestricted_runtime(tmp_path: Path) -> None:
    settings_class = _real_settings_class()
    _reload_real_module("telegram_bot.utils.chat_logger")
    _reload_real_module("telegram_bot.utils.health")
    from telegram_bot.__main__ import build_context
    from telegram_bot.core.piri_runtime import PiriRuntime

    settings = settings_class.load(
        project_root=tmp_path / "project",
        environ={
            "HOME": str(tmp_path),
            "TELEGRAM_BOT_TOKEN": "123456:test",
            "CCC_AGENT_PROVIDER": "piri",
            "CCC_PIRI_CLI_PATH": "/opt/bin/piri-test",
        },
        bot_env_file=tmp_path / "missing.env",
    )

    context = build_context(settings, telegram_port=lambda: None)

    assert isinstance(context.agent_runtime, PiriRuntime)
    assert context.agent_runtime._executable == "/opt/bin/piri-test"
    assert context.project_chat._agent_runtime is context.agent_runtime


@pytest.mark.anyio
async def test_claude_adapter_routes_turns_and_drops_codex_only_policy_knobs(
    tmp_path: Path,
) -> None:
    session = FakeSession("claude-session")
    runtime = FakeRuntime([session])
    handler = ProjectChatHandler(
        settings=_settings(tmp_path, provider="claude"), agent_runtime=runtime
    )
    handler._task_ledger_cache = False

    response = await handler.process_message(
        "hello",
        user_id=7,
        chat_id=70,
        approval_policy="never",
        approvals_reviewer=None,
        sandbox_policy={"type": "dangerFullAccess"},
    )

    # The turn flowed through the agent path, not the direct SDK path.
    assert session.messages == ["hello"]
    assert response.success is True
    assert response.content == "ok"
    assert response.session_id == "claude-session"
    # Codex app-server policy knobs (bot_access._codex_*) are not forwarded:
    # ClaudeRuntime fails closed on sandbox/reviewer policies and rejects
    # non-Claude permission modes.
    request = runtime.requests[0]
    assert request.approval_policy is None
    assert request.approvals_reviewer is None
    assert request.sandbox_policy is None


@pytest.mark.anyio
async def test_piri_adapter_forces_unrestricted_policy_knobs(tmp_path: Path) -> None:
    session = FakeSession("piri-session")
    runtime = FakeRuntime([session])
    handler = ProjectChatHandler(
        settings=_settings(tmp_path, provider="piri"), agent_runtime=runtime
    )
    handler._task_ledger_cache = False

    response = await handler.process_message(
        "hello",
        user_id=7,
        chat_id=70,
        approval_policy="on-request",
        approvals_reviewer="user",
        sandbox_policy={"type": "workspaceWrite"},
    )

    assert response.success is True
    assert response.session_id == "piri-session"
    request = runtime.requests[0]
    assert request.approval_policy == "never"
    assert request.approvals_reviewer is None
    assert request.sandbox_policy == {"type": "dangerFullAccess"}
    assert request.memory_environment is None


@pytest.mark.anyio
async def test_claude_new_session_closes_replaced_conversation_session(
    tmp_path: Path,
) -> None:
    previous = CloseableFakeSession("claude-previous")
    replacement = CloseableFakeSession("claude-replacement")
    runtime = FakeRuntime([previous, replacement])
    handler = ProjectChatHandler(
        settings=_settings(tmp_path, provider="claude"), agent_runtime=runtime
    )
    handler._task_ledger_cache = False

    first = await handler.process_message("first", user_id=7, chat_id=70)
    second = await handler.process_message(
        "second", user_id=7, chat_id=70, new_session=True
    )

    assert first.session_id == "claude-previous"
    assert second.session_id == "claude-replacement"
    assert previous.close_calls == 1
    assert replacement.close_calls == 0
    assert len(runtime.requests) == 2


@pytest.mark.anyio
async def test_session_guard_closes_expired_idle_session_but_protects_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, provider="claude")
    settings.session_guard_enabled = True
    settings.session_idle_ttl_seconds = 100
    settings.max_resident_sessions = 10
    settings.session_tree_rss_limit_mb = 0
    runtime = FakeRuntime()
    handler = ProjectChatHandler(settings=settings, agent_runtime=runtime)
    idle = CloseableFakeSession("idle")
    active = CloseableFakeSession("active")
    idle_key = (7, 70)
    active_key = (7, 71)
    handler._agent_session_registry.put_cached(
        idle_key,
        AgentSessionEntry(session=idle, last_used_at=50.0),
    )
    handler._agent_session_registry.put_cached(
        active_key,
        AgentSessionEntry(session=active, last_used_at=50.0),
    )
    handler._agent_session_registry.register_active(
        active_key,
        active,
        started_at=50.0,
    )
    monkeypatch.setitem(
        handler.enforce_session_resource_limits.__func__.__globals__,
        "process_tree_rss_mb",
        lambda: 0.0,
    )

    snapshot = await handler.enforce_session_resource_limits(now=200.0)

    assert idle.close_calls == 1
    assert active.close_calls == 0
    assert handler._agent_session_registry.get_cached(idle_key) is None
    assert handler._agent_session_registry.get_cached(active_key) is not None
    assert snapshot["resident_sessions"] == 1
    assert snapshot["active_sessions"] == 1
    assert snapshot["evictions"] == 1


# A 4 GiB host: MemTotal 3915 MiB, so the pressure threshold is
# max(512, 15% * 3915 = 587.25) = 587.25 MiB of MemAvailable.
_SMALL_HOST_TOTAL_MB = 3915.0
_HOST_PRESSURED_AVAILABLE_MB = 256.0
_HOST_ROOMY_AVAILABLE_MB = 2400.0


def _stub_host_meminfo(
    handler: ProjectChatHandler,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    mem_available_mb: float | None,
    mem_total_mb: float = _SMALL_HOST_TOTAL_MB,
) -> None:
    """Point the guard's host-pressure probe at a fake ``/proc/meminfo``.

    ``mem_available_mb=None`` omits the ``MemAvailable`` line (restricted or
    old-kernel host). Uses the real probe, so thresholds are exercised too.
    """

    proc_root = tmp_path / "fake-proc"
    proc_root.mkdir(exist_ok=True)
    lines = [f"MemTotal:       {int(mem_total_mb * 1024)} kB"]
    if mem_available_mb is not None:
        lines.append(f"MemAvailable:   {int(mem_available_mb * 1024)} kB")
    (proc_root / "meminfo").write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setitem(
        handler.enforce_session_resource_limits.__func__.__globals__,
        "host_memory_pressure",
        lambda: host_memory_pressure(proc_root=proc_root),
    )


def _rss_pressure_handler(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    provider: str = "claude",
    rss_mb: float = 1057.9,
    mem_available_mb: float | None = _HOST_PRESSURED_AVAILABLE_MB,
) -> tuple[ProjectChatHandler, FakeRuntime]:
    """The 2026-10-13 incident shape: 4 GiB host, 1024 MiB floor, tree above it.

    The host is under real memory pressure by default, so the RSS branch is
    live (#2298); pass ``mem_available_mb`` to model a host with room.
    """

    settings = _settings(tmp_path, provider=provider)
    settings.session_guard_enabled = True
    settings.session_idle_ttl_seconds = 4 * 60 * 60
    settings.max_resident_sessions = 2
    settings.session_tree_rss_limit_mb = 1024
    settings.codex_max_session_attachments = 0
    runtime = FakeRuntime()
    handler = ProjectChatHandler(settings=settings, agent_runtime=runtime)
    monkeypatch.setitem(
        handler.enforce_session_resource_limits.__func__.__globals__,
        "process_tree_rss_mb",
        lambda: rss_mb,
    )
    _stub_host_meminfo(
        handler, monkeypatch, tmp_path, mem_available_mb=mem_available_mb
    )
    return handler, runtime


@pytest.mark.anyio
async def test_session_guard_keeps_session_running_an_autonomous_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2291: RSS pressure must not kill a CLI mid autonomous turn."""

    handler, _runtime = _rss_pressure_handler(tmp_path, monkeypatch)
    busy = ProviderWorkFakeSession("autonomous")
    busy.inflight = True
    idle = ProviderWorkFakeSession("idle")
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=busy, last_used_at=10.0)
    )
    handler._agent_session_registry.put_cached(
        (7, 71), AgentSessionEntry(session=idle, last_used_at=20.0)
    )

    snapshot = await handler.enforce_session_resource_limits(now=300.0)

    assert busy.close_calls == 0
    assert handler._agent_session_registry.get_cached((7, 70)) is not None
    # Per-session decision: a genuinely idle neighbour is still reclaimed.
    assert idle.close_calls == 1
    assert snapshot["evictions"] == 1
    assert snapshot["busy_deferrals"] == 1


@pytest.mark.anyio
async def test_session_guard_keeps_session_owning_background_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler, _runtime = _rss_pressure_handler(tmp_path, monkeypatch)
    session = ProviderWorkFakeSession("background")
    session.background = 1
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=session, last_used_at=10.0)
    )

    snapshot = await handler.enforce_session_resource_limits(now=300.0)

    assert session.close_calls == 0
    assert snapshot["evictions"] == 0
    assert snapshot["busy_deferrals"] == 1


@pytest.mark.anyio
async def test_session_guard_evicts_once_the_autonomous_turn_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler, _runtime = _rss_pressure_handler(tmp_path, monkeypatch)
    session = ProviderWorkFakeSession("autonomous")
    session.inflight = True
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=session, last_used_at=10.0)
    )

    first = await handler.enforce_session_resource_limits(now=300.0)
    session.inflight = False
    second = await handler.enforce_session_resource_limits(now=360.0)

    assert first["evictions"] == 0
    assert session.close_calls == 1
    assert second["evictions"] == 1
    assert second["busy_deferrals"] == 1
    assert handler._agent_session_registry.get_cached((7, 70)) is None


@pytest.mark.anyio
async def test_session_guard_treats_a_failing_busy_probe_as_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler, _runtime = _rss_pressure_handler(tmp_path, monkeypatch)
    session = ProviderWorkFakeSession("broken-probe")
    session.probe_error = True
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=session, last_used_at=10.0)
    )

    snapshot = await handler.enforce_session_resource_limits(now=300.0)

    assert session.close_calls == 0
    assert snapshot["busy_deferrals"] == 1


@pytest.mark.anyio
async def test_session_guard_ttl_eviction_also_spares_provider_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler, _runtime = _rss_pressure_handler(tmp_path, monkeypatch, rss_mb=0.0)
    session = ProviderWorkFakeSession("long-background")
    session.background = 2
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=session, last_used_at=0.0)
    )

    snapshot = await handler.enforce_session_resource_limits(now=5 * 60 * 60)

    assert session.close_calls == 0
    assert snapshot["evictions"] == 0


@pytest.mark.anyio
async def test_session_guard_reclaims_session_whose_reader_died_mid_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dead reader never clears its busy state; it must stay reclaimable."""

    handler, _runtime = _rss_pressure_handler(tmp_path, monkeypatch)
    session = ProviderWorkFakeSession("dead-reader")
    session.inflight = True
    session.background = 1
    session.reader_alive = False
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=session, last_used_at=10.0)
    )

    snapshot = await handler.enforce_session_resource_limits(now=300.0)

    assert session.close_calls == 1
    assert snapshot["evictions"] == 1
    assert snapshot["busy_deferrals"] == 0


@pytest.mark.anyio
async def test_session_guard_lru_cap_skips_busy_and_fills_from_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler, _runtime = _rss_pressure_handler(tmp_path, monkeypatch, rss_mb=0.0)
    oldest_busy = ProviderWorkFakeSession("a-busy")
    oldest_busy.inflight = True
    middle = ProviderWorkFakeSession("b-idle")
    newest = ProviderWorkFakeSession("c-idle")
    for index, session in enumerate((oldest_busy, middle, newest)):
        handler._agent_session_registry.put_cached(
            (7, 70 + index),
            AgentSessionEntry(session=session, last_used_at=10.0 + index),
        )

    snapshot = await handler.enforce_session_resource_limits(now=100.0)

    assert [s.close_calls for s in (oldest_busy, middle, newest)] == [0, 1, 0]
    assert snapshot["resident_sessions"] == 2
    assert snapshot["busy_deferrals"] == 1


@pytest.mark.anyio
async def test_session_guard_ignores_background_tasks_older_than_a_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler, _runtime = _rss_pressure_handler(tmp_path, monkeypatch)
    session = ProviderWorkFakeSession("forgotten-tail")
    session.background = 1
    session.background_age = 25 * 60 * 60.0
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=session, last_used_at=10.0)
    )

    snapshot = await handler.enforce_session_resource_limits(now=300.0)

    assert session.close_calls == 1
    assert snapshot["evictions"] == 1


@pytest.mark.anyio
async def test_session_guard_fresh_background_task_survives_a_forgotten_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-task age: a >24 h task must not unpin a fresh one in the same session."""

    handler, _runtime = _rss_pressure_handler(tmp_path, monkeypatch)
    session = ProviderWorkFakeSession("mixed-background")
    session._task_ages = [25 * 60 * 60.0, 60.0]
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=session, last_used_at=10.0)
    )

    snapshot = await handler.enforce_session_resource_limits(now=300.0)

    assert session.close_calls == 0
    assert snapshot["busy_deferrals"] == 1


@pytest.mark.anyio
async def test_busy_deferrals_count_only_sessions_under_eviction_pressure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler, _runtime = _rss_pressure_handler(tmp_path, monkeypatch, rss_mb=0.0)
    session = ProviderWorkFakeSession("busy-but-unpressured")
    session.inflight = True
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=session, last_used_at=290.0)
    )

    for tick in range(3):
        snapshot = await handler.enforce_session_resource_limits(now=300.0 + tick)

    assert session.close_calls == 0
    assert snapshot["busy_deferrals"] == 0


@pytest.mark.anyio
async def test_session_guard_defers_codex_runtime_recycle_while_provider_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler, runtime = _rss_pressure_handler(
        tmp_path, monkeypatch, provider="codex", rss_mb=2048.0
    )
    session = ProviderWorkFakeSession("thread-busy")
    session.inflight = True
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=session, last_used_at=10.0)
    )

    snapshot = await handler.enforce_session_resource_limits(now=300.0)
    recycled = await handler._recycle_agent_runtime_locked("rss-high")

    assert runtime.recycle_calls == 0
    assert recycled is False
    assert session.close_calls == 0
    assert snapshot["runtime_recycles"] == 0
    assert handler._agent_runtime_recycle_pending is True


@pytest.mark.anyio
async def test_session_guard_rss_over_limit_with_host_room_does_not_evict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """#2298: an idle tree at the small-host floor is not host pressure."""

    handler, _runtime = _rss_pressure_handler(
        tmp_path, monkeypatch, mem_available_mb=_HOST_ROOMY_AVAILABLE_MB
    )
    idle = ProviderWorkFakeSession("idle")
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=idle, last_used_at=10.0)
    )

    with caplog.at_level("INFO", logger="telegram_bot.core.project_chat_state"):
        snapshot = await handler.enforce_session_resource_limits(now=300.0)

    assert idle.close_calls == 0
    assert snapshot["evictions"] == 0
    assert snapshot["tree_rss_mb"] == 1057.9
    assert "evicted" not in caplog.text


@pytest.mark.anyio
async def test_session_guard_host_room_leaves_ttl_and_lru_eviction_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    handler, _runtime = _rss_pressure_handler(
        tmp_path, monkeypatch, mem_available_mb=_HOST_ROOMY_AVAILABLE_MB
    )
    expired = ProviderWorkFakeSession("a-expired")
    sessions = [expired] + [
        ProviderWorkFakeSession(f"b-idle-{index}") for index in range(3)
    ]
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=expired, last_used_at=0.0)
    )
    for index, session in enumerate(sessions[1:], start=1):
        handler._agent_session_registry.put_cached(
            (7, 70 + index),
            AgentSessionEntry(session=session, last_used_at=4 * 60 * 60 + index),
        )

    with caplog.at_level("INFO", logger="telegram_bot.core.project_chat_state"):
        snapshot = await handler.enforce_session_resource_limits(
            now=4 * 60 * 60 + 100.0
        )

    # TTL takes the expired one, the cap (2) takes the oldest remaining idle
    # one; the newest two survive because RSS alone is not pressure.
    assert [s.close_calls for s in sessions] == [1, 1, 0, 0]
    assert snapshot["evictions"] == 2
    assert snapshot["resident_sessions"] == 2
    assert "reason=lru:1,ttl:1 " in caplog.text


@pytest.mark.anyio
async def test_session_guard_rss_over_limit_under_host_pressure_evicts_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    handler, _runtime = _rss_pressure_handler(
        tmp_path, monkeypatch, mem_available_mb=_HOST_PRESSURED_AVAILABLE_MB
    )
    idle = ProviderWorkFakeSession("idle")
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=idle, last_used_at=10.0)
    )

    with caplog.at_level("INFO", logger="telegram_bot.core.project_chat_state"):
        snapshot = await handler.enforce_session_resource_limits(now=300.0)

    assert idle.close_calls == 1
    assert snapshot["evictions"] == 1
    assert "reason=rss:1 " in caplog.text
    assert "mem_available_mb=256.0" in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mem_available_mb", "expected_deferrals"),
    [(_HOST_PRESSURED_AVAILABLE_MB, 1), (_HOST_ROOMY_AVAILABLE_MB, 0)],
    ids=["host-pressured", "host-roomy"],
)
async def test_session_guard_spares_busy_session_with_or_without_host_pressure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mem_available_mb: float,
    expected_deferrals: int,
) -> None:
    handler, _runtime = _rss_pressure_handler(
        tmp_path, monkeypatch, mem_available_mb=mem_available_mb
    )
    busy = ProviderWorkFakeSession("autonomous")
    busy.inflight = True
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=busy, last_used_at=10.0)
    )

    snapshot = await handler.enforce_session_resource_limits(now=300.0)

    assert busy.close_calls == 0
    assert snapshot["evictions"] == 0
    # A deferral is counted only when the session was actually under
    # eviction pressure, i.e. when the host is pressured.
    assert snapshot["busy_deferrals"] == expected_deferrals


@pytest.mark.anyio
async def test_session_guard_unreadable_mem_available_keeps_rss_only_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """No MemAvailable (restricted /proc, old kernel): fall back, never disarm."""

    handler, _runtime = _rss_pressure_handler(
        tmp_path, monkeypatch, mem_available_mb=None
    )
    idle = ProviderWorkFakeSession("idle")
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=idle, last_used_at=10.0)
    )

    with caplog.at_level("INFO", logger="telegram_bot.core.project_chat_state"):
        snapshot = await handler.enforce_session_resource_limits(now=300.0)

    assert idle.close_calls == 1
    assert snapshot["evictions"] == 1
    assert "reason=rss:1 " in caplog.text
    assert "mem_available_mb=n/a" in caplog.text


@pytest.mark.anyio
async def test_session_guard_skips_codex_rss_recycle_when_host_has_room(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler, runtime = _rss_pressure_handler(
        tmp_path,
        monkeypatch,
        provider="codex",
        rss_mb=2048.0,
        mem_available_mb=_HOST_ROOMY_AVAILABLE_MB,
    )
    handler._agent_session_registry.put_cached(
        (7, 70), AgentSessionEntry(session=FakeSession("thread"), last_used_at=10.0)
    )

    snapshot = await handler.enforce_session_resource_limits(now=300.0)

    assert runtime.recycle_calls == 0
    assert snapshot["evictions"] == 0
    assert snapshot["runtime_recycles"] == 0


def test_busy_for_seconds_is_scoped_to_active_chat(tmp_path: Path) -> None:
    handler = ProjectChatHandler(
        settings=_settings(tmp_path, provider="claude"),
        agent_runtime=FakeRuntime(),
    )
    key = handler._stream_key(7, 70)

    assert handler.busy_for_seconds(7, 70, 10.0) is None
    token = handler._agent_session_registry.register_active(
        key,
        object(),
        started_at=3.5,
    )

    assert handler.busy_for_seconds(7, 70, 10.0) == 6.5
    assert handler.busy_for_seconds(7, 70, 2.0) == 0.0
    assert handler.busy_for_seconds(7, 71, 10.0) is None
    assert handler._agent_session_registry.deactivate_if_same(token)
    assert handler.busy_for_seconds(7, 70, 10.0) is None


@pytest.mark.anyio
async def test_session_guard_enforces_lru_cap_for_idle_claude_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, provider="claude")
    settings.session_guard_enabled = True
    settings.session_idle_ttl_seconds = 10_000
    settings.max_resident_sessions = 2
    settings.session_tree_rss_limit_mb = 0
    runtime = FakeRuntime()
    handler = ProjectChatHandler(settings=settings, agent_runtime=runtime)
    sessions = [CloseableFakeSession(str(index)) for index in range(3)]
    for index, session in enumerate(sessions):
        handler._agent_session_registry.put_cached(
            (7, 70 + index),
            AgentSessionEntry(
                session=session,
                last_used_at=10.0 + index,
            ),
        )
    monkeypatch.setitem(
        handler.enforce_session_resource_limits.__func__.__globals__,
        "process_tree_rss_mb",
        lambda: 0.0,
    )

    snapshot = await handler.enforce_session_resource_limits(now=100.0)

    assert [session.close_calls for session in sessions] == [1, 0, 0]
    assert snapshot["resident_sessions"] == 2
    assert snapshot["evictions"] == 1


@pytest.mark.anyio
async def test_session_guard_recycles_idle_codex_runtime_above_rss_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, provider="codex")
    settings.session_guard_enabled = True
    settings.session_idle_ttl_seconds = 10_000
    settings.max_resident_sessions = 10
    settings.session_tree_rss_limit_mb = 100
    settings.codex_max_session_attachments = 0
    runtime = FakeRuntime()
    handler = ProjectChatHandler(settings=settings, agent_runtime=runtime)
    handler._agent_session_registry.put_cached(
        (7, 70),
        AgentSessionEntry(
            session=FakeSession("thread-old"),
            last_used_at=100.0,
        ),
    )
    monkeypatch.setitem(
        handler.enforce_session_resource_limits.__func__.__globals__,
        "process_tree_rss_mb",
        lambda: 150.0,
    )
    _stub_host_meminfo(
        handler,
        monkeypatch,
        tmp_path,
        mem_available_mb=_HOST_PRESSURED_AVAILABLE_MB,
    )

    snapshot = await handler.enforce_session_resource_limits(now=200.0)

    assert runtime.recycle_calls == 1
    assert handler._agent_session_registry.metrics().resident_sessions == 0
    assert snapshot["tree_rss_mb"] == 150.0
    assert snapshot["evictions"] == 1
    assert snapshot["runtime_recycles"] == 1


@pytest.mark.anyio
async def test_session_guard_defers_codex_rss_recycle_until_all_turns_are_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, provider="codex")
    settings.session_guard_enabled = True
    settings.session_idle_ttl_seconds = 10_000
    settings.max_resident_sessions = 10
    settings.session_tree_rss_limit_mb = 100
    settings.codex_max_session_attachments = 0
    runtime = FakeRuntime()
    handler = ProjectChatHandler(settings=settings, agent_runtime=runtime)
    session = FakeSession("thread-active")
    key = (7, 70)
    handler._agent_session_registry.put_cached(
        key,
        AgentSessionEntry(session=session, last_used_at=100.0),
    )
    active_token = handler._agent_session_registry.register_active(
        key,
        session,
        started_at=100.0,
    )
    monkeypatch.setitem(
        handler.enforce_session_resource_limits.__func__.__globals__,
        "process_tree_rss_mb",
        lambda: 150.0,
    )
    _stub_host_meminfo(
        handler,
        monkeypatch,
        tmp_path,
        mem_available_mb=_HOST_PRESSURED_AVAILABLE_MB,
    )

    busy = await handler.enforce_session_resource_limits(now=200.0)
    handler._agent_session_registry.deactivate_if_same(active_token)
    idle = await handler.enforce_session_resource_limits(now=201.0)

    assert busy["active_sessions"] == 1
    assert busy["runtime_recycles"] == 0
    assert runtime.recycle_calls == 1
    assert idle["active_sessions"] == 0
    assert idle["runtime_recycles"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize("publish_delay", [0.0, 0.3], ids=["normal", "slow-persistence"])
async def test_stop_holds_session_guard_until_stale_interrupt_finishes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    publish_delay: float,
) -> None:
    process_globals = ProjectChatHandler.process_message.__globals__
    real_publish = process_globals["publish_active_turn"]
    publish_calls = []

    def delayed_publish(*args, **kwargs):
        # Keep the real offloaded write; model scheduling/storage latency above
        # the former 0.2s completion deadline without blocking the event loop.
        time.sleep(publish_delay)
        publish_calls.append(True)
        return real_publish(*args, **kwargs)

    monkeypatch.setitem(process_globals, "publish_active_turn", delayed_publish)
    session = BlockingInterruptSession("reused")
    runtime = FakeRuntime()
    handler = _handler(tmp_path, runtime)
    contended = asyncio.Event()

    class ObservedLock(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                contended.set()
            return await super().acquire()

    handler._session_guard_lock = ObservedLock()
    key = (7, 70)
    handler._agent_session_registry.put_cached(
        key,
        AgentSessionEntry(session=session, last_used_at=1.0),
    )
    first = handler._agent_session_registry.register_active(
        key,
        session,
        started_at=1.0,
    )

    # These are hang watchdogs, not a latency contract. The ordering assertion
    # is gated by actual lock contention, never by elapsed time or sleep(0).
    watchdog = 5.0
    stopping = asyncio.create_task(handler.stop(7, 70))
    tasks = [stopping]
    try:
        await asyncio.wait_for(session.interrupt_started.wait(), timeout=watchdog)
        replacement = asyncio.create_task(
            handler.process_message("replacement", 7, 70)
        )
        tasks.append(replacement)
        await asyncio.wait_for(contended.wait(), timeout=watchdog)

        assert not stopping.done()
        assert not replacement.done()
        assert handler._agent_session_registry.active_handle_if_same(first) is not None
        assert session.messages == []
        assert publish_calls == []

        session.interrupt_release.set()
        assert await asyncio.wait_for(stopping, timeout=watchdog)
        response = await asyncio.wait_for(replacement, timeout=watchdog)

        assert response.success
        assert session.messages == ["replacement"]
        assert session.interrupt_calls == 1
        assert publish_calls == [True]
    finally:
        session.interrupt_release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=watchdog
        )


@pytest.mark.anyio
async def test_close_blocks_prechecked_request_at_under_lock_runtime_recheck(
    tmp_path: Path,
) -> None:
    runtime = FakeRuntime()
    handler = _handler(tmp_path, runtime)
    await handler._session_guard_lock.acquire()
    closing = asyncio.create_task(handler.close())
    await asyncio.sleep(0)
    waiting_request = asyncio.create_task(
        handler.process_message("must not attach", 7, 70)
    )
    await asyncio.sleep(0)

    handler._session_guard_lock.release()
    await asyncio.wait_for(closing, timeout=0.2)
    response = await asyncio.wait_for(waiting_request, timeout=0.2)

    assert not response.success
    assert response.error == "Agent runtime is unavailable"
    assert runtime.requests == []
    assert runtime.close_calls == 1
    assert handler.session_resource_snapshot()["active_sessions"] == 0


@pytest.mark.anyio
async def test_codex_attachment_cap_recycles_before_third_session_wrapper(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, provider="codex")
    settings.session_guard_enabled = True
    settings.codex_max_session_attachments = 2
    settings.session_tree_rss_limit_mb = 0
    runtime = FakeRuntime(
        [FakeSession("one"), FakeSession("two"), FakeSession("three")]
    )
    handler = ProjectChatHandler(settings=settings, agent_runtime=runtime)
    handler._task_ledger_cache = False

    await handler.process_message("first", 7, 70, new_session=True)
    await handler.process_message("second", 7, 70, new_session=True)
    await handler.process_message("third", 7, 70, new_session=True)

    assert runtime.recycle_calls == 1
    assert [request.session_id for request in runtime.requests] == [None, None, None]
    assert handler._agent_session_attachments == 1
    assert handler.session_resource_snapshot()["runtime_recycles"] == 1


@pytest.mark.anyio
async def test_runtime_path_appends_terminal_duration_samples(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, provider="claude")
    settings.bot_data_dir = tmp_path / ".telegram_bot"
    settings.heartbeat_duration_log_enabled = True
    settings.heartbeat_duration_log_max_lines = 100
    runtime = FakeRuntime(
        [
            FakeSession("claude-success"),
            FakeSession("claude-failure", [ErrorEvent("failed", "provider failed")]),
        ]
    )
    handler = ProjectChatHandler(settings=settings, agent_runtime=runtime)
    handler._task_ledger_cache = False

    success = await handler.process_message("first", user_id=7, chat_id=70)
    failure = await handler.process_message(
        "second", user_id=7, chat_id=70, new_session=True
    )

    rows = [
        json.loads(line)
        for line in (settings.bot_data_dir / "duration.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert success.success is True
    assert failure.success is False
    assert [row["success"] for row in rows] == [True, False]
    assert [row["session_id"] for row in rows] == [
        "claude-success",
        "claude-failure",
    ]
    assert all(isinstance(row["duration_ms"], int) and row["duration_ms"] >= 0 for row in rows)
    assert all("first" not in repr(row) and "second" not in repr(row) for row in rows)


@pytest.mark.anyio
async def test_finalization_failure_still_deactivates_active_session(
    tmp_path: Path,
) -> None:
    handler = _handler(tmp_path, FakeRuntime([FakeSession("finalize-failure")]))

    def fail_duration(*_args, **_kwargs) -> None:
        raise OSError("duration unavailable")

    handler._append_duration_log = fail_duration

    with pytest.raises(OSError, match="duration unavailable"):
        await handler.process_message("finish", user_id=7, chat_id=70)

    assert handler.session_resource_snapshot()["active_sessions"] == 0


@pytest.mark.anyio
async def test_claude_adapter_approvals_use_the_generation_gated_callback(
    tmp_path: Path,
) -> None:
    approval = ApprovalRequestEvent("approval-1", "Bash", {"command": "ls"}, "run ls")
    session = FakeSession(
        "claude-approve",
        [approval, TextDeltaEvent("done"), CompletionEvent("end_turn")],
    )
    handler = ProjectChatHandler(
        settings=_settings(tmp_path, provider="claude"),
        agent_runtime=FakeRuntime([session]),
    )
    handler._task_ledger_cache = False
    seen: list[tuple[int, int, str, int]] = []

    async def approve(chat_id, user_id, event, generation):
        seen.append((chat_id, user_id, event.action, generation))
        return ApprovalDecision.ALLOW

    response = await handler.process_message(
        "go", user_id=7, chat_id=70, approval_callback=approve
    )

    assert session.approvals == [ApprovalDecision.ALLOW]
    assert len(seen) == 1
    assert seen[0][:3] == (70, 7, "Bash")
    assert handler.is_agent_approval_active(7, 70, seen[0][3]) is False
    assert response.content == "done"


@pytest.mark.anyio
async def test_repeated_approvals_fail_closed_on_generation_change_then_recover(
    tmp_path: Path,
) -> None:
    """#804: generation revocation is exact to one conversation and one turn."""

    first_request = ApprovalRequestEvent(
        "approval-early", "Bash", {"command": "same-command"}, "run command"
    )
    late_request = ApprovalRequestEvent(
        "approval-late", "Bash", {"command": "same-command"}, "run command"
    )

    class RevokingSession(FakeSession):
        def __init__(self) -> None:
            super().__init__("claude-first")
            self.revoke = lambda: None

        def send_turn(
            self,
            message: str,
            *,
            approval_handler: ApprovalHandler = deny_approval,
        ) -> AsyncIterator[AgentEvent]:
            async def stream() -> AsyncIterator[AgentEvent]:
                self.messages.append(message)
                self.approvals.append(await approval_handler(first_request))
                yield first_request
                self.revoke()
                self.approvals.append(await approval_handler(late_request))
                yield late_request
                yield TextDeltaEvent("first done")
                yield CompletionEvent("end_turn")

            return stream()

    first = RevokingSession()
    recovered_request = ApprovalRequestEvent(
        "approval-recovered", "Bash", {"command": "same-command"}, "run command"
    )
    recovered = FakeSession(
        "claude-second",
        [recovered_request, TextDeltaEvent("second done"), CompletionEvent("end_turn")],
    )
    handler = ProjectChatHandler(
        settings=_settings(tmp_path, provider="claude"),
        agent_runtime=FakeRuntime([first, recovered]),
    )
    handler._task_ledger_cache = False
    generations: list[int] = []

    async def approve(chat_id, user_id, event, generation):
        assert (chat_id, user_id) == (70, 7)
        assert not handler.is_agent_approval_active(7, 71, generation)
        generations.append(generation)
        return ApprovalDecision.ALLOW

    first.revoke = lambda: handler.invalidate_agent_approvals(7, 70)
    first_response = await handler.process_message(
        "first", 7, 70, approval_callback=approve
    )
    second_response = await handler.process_message(
        "second",
        7,
        70,
        new_session=True,
        approval_callback=approve,
    )

    assert first_response.success is True
    assert first.approvals == [ApprovalDecision.ALLOW, ApprovalDecision.DENY]
    assert second_response.success is True
    assert recovered.approvals == [ApprovalDecision.ALLOW]
    # The rejected callback never reaches the owner callback, and the next
    # turn receives a fresh generation above the invalidation high-water mark.
    assert len(generations) == 2
    assert generations[1] > generations[0]
    assert not handler.is_agent_approval_active(7, 70, generations[0])


@pytest.mark.anyio
async def test_claude_adapter_meters_request_and_result_tokens(tmp_path: Path) -> None:
    session = FakeSession(
        "claude-usage",
        [
            TextDeltaEvent("answer"),
            ResultEvent(
                {
                    "usage": {
                        "input_tokens": 10,
                        "cache_creation_input_tokens": 2,
                        "cache_read_input_tokens": 3,
                        "output_tokens": 4,
                    }
                }
            ),
            CompletionEvent("end_turn"),
        ],
    )
    handler = ProjectChatHandler(
        settings=_settings(tmp_path, provider="claude"),
        agent_runtime=FakeRuntime([session]),
    )
    handler._task_ledger_cache = False
    records: list[tuple[str, str, dict]] = []
    handler._usage_meter = SimpleNamespace(  # type: ignore[assignment]
        record=lambda provider, mode, **counts: records.append(
            (provider, mode, counts)
        )
    )

    response = await handler.process_message("meter", user_id=7, chat_id=70)

    assert response.success is True
    # One request at the spend boundary (first event), then the validated
    # input total (raw + cache creation + cache read) from the ResultEvent.
    assert records == [
        ("claude", "interactive", {"requests": 1}),
        ("claude", "interactive", {"input_tokens": 15, "output_tokens": 4}),
    ]


class ObservableFakeSession(FakeSession):
    """FakeSession exposing the optional ``set_sdk_frame_observer`` seam."""

    def __init__(self, session_id: str, events: list[AgentEvent] | None = None) -> None:
        super().__init__(session_id, events)
        self.frame_observer = None

    def set_sdk_frame_observer(self, observer) -> None:
        self.frame_observer = observer


@pytest.mark.anyio
async def test_claude_adapter_frames_feed_the_usage_snapshot_recorders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#584 C-1 follow-up: /usage data flows on the adapter path.

    The registered observer must route raw ResultMessage frames into the
    conversation-scoped usage/cost snapshot and RateLimitEvent frames into
    the account-global rate-limit windows — the exact sources ``get_usage``
    aggregates for the /usage command's Context / Session tokens / Session
    cost / Rate limits lines.
    """

    monkeypatch.setenv("CCC_STATE_DIR", str(tmp_path / "state"))
    session = ObservableFakeSession("claude-observed")
    handler = ProjectChatHandler(
        settings=_settings(tmp_path, provider="claude"),
        agent_runtime=FakeRuntime([session]),
    )
    handler._task_ledger_cache = False

    response = await handler.process_message("hello", user_id=7, chat_id=70)
    assert response.success is True
    assert callable(session.frame_observer)

    session.frame_observer(
        RateLimitEvent(
            rate_limit_info=RateLimitInfo(
                status="allowed_warning",
                resets_at=1_900_000_000,
                rate_limit_type="five_hour",
                utilization=0.5,
            ),
            uuid="rl-1",
            session_id="claude-observed",
        )
    )
    session.frame_observer(
        ResultMessage(
            subtype="success",
            duration_ms=5,
            duration_api_ms=3,
            is_error=False,
            num_turns=1,
            session_id="claude-observed",
            total_cost_usd=0.0123,
            usage={
                "input_tokens": 100,
                "cache_creation_input_tokens": 20,
                "cache_read_input_tokens": 30,
                "output_tokens": 40,
            },
            result="ok",
        )
    )

    snapshot = await handler.get_usage(7, 70, "claude-observed")
    assert snapshot.input_tokens == 100
    assert snapshot.output_tokens == 40
    assert snapshot.context_used == 150  # raw + cache creation + cache read
    assert snapshot.total_tokens == 190
    assert snapshot.total_cost_usd == 0.0123
    assert [window.label for window in snapshot.windows] == ["five hour"]
    assert snapshot.windows[0].used_percent == 50.0
    # Session-scoped like the direct path: other conversations see no tokens
    # while the account-global rate-limit windows surface everywhere.
    other = await handler.get_usage(7, 71, "claude-observed")
    assert other.input_tokens is None
    assert [window.label for window in other.windows] == ["five hour"]


@pytest.mark.anyio
async def test_codex_provider_never_registers_the_claude_frame_observer(
    tmp_path: Path,
) -> None:
    session = ObservableFakeSession("codex-observed")
    handler = _handler(tmp_path, FakeRuntime([session]))

    response = await handler.process_message("hello", user_id=7, chat_id=70)

    # The observation seam routes into Claude-specific recorders; a Codex
    # provider must leave it unregistered even when a session exposes it.
    assert response.success is True
    assert session.frame_observer is None


@pytest.mark.anyio
async def test_codex_adapter_path_never_uses_claude_metering(tmp_path: Path) -> None:
    session = FakeSession(
        "codex-usage",
        [
            TextDeltaEvent("answer"),
            ResultEvent({"usage": {"input_tokens": 10, "output_tokens": 4}}),
            CompletionEvent("end_turn"),
        ],
    )
    handler = _handler(tmp_path, FakeRuntime([session]))
    records: list[tuple[str, str, dict]] = []
    handler._usage_meter = SimpleNamespace(  # type: ignore[assignment]
        record=lambda provider, mode, **counts: records.append(
            (provider, mode, counts)
        )
    )

    response = await handler.process_message("meter", user_id=7, chat_id=70)

    # Codex meters at the runtime's own spend boundary (#388); the in-loop
    # Claude adapter metering must stay silent for it.
    assert response.success is True
    assert records == []


def test_codex_composition_injects_runtime_without_replacing_sdk_factory(tmp_path: Path) -> None:
    settings_class = _real_settings_class()
    _reload_real_module("telegram_bot.utils.chat_logger")
    _reload_real_module("telegram_bot.utils.health")
    from telegram_bot.__main__ import build_context

    settings = settings_class.load(
        project_root=tmp_path / "project",
        environ={
            "HOME": str(tmp_path),
            "TELEGRAM_BOT_TOKEN": "123456:test",
            "CCC_AGENT_PROVIDER": "codex",
        },
        bot_env_file=tmp_path / "missing.env",
    )
    class ObservedRuntime(FakeRuntime):
        def set_resume_diagnostics_observer(self, observer):
            self.resume_observer = observer

    runtime = ObservedRuntime()
    sdk_factory = object()

    context = build_context(
        settings,
        agent_runtime=runtime,
        sdk_factory=sdk_factory,
        telegram_port=lambda: None,
    )

    assert context.agent_runtime is runtime
    assert context.project_chat._agent_runtime is runtime
    assert context.sdk_factory is sdk_factory

    runtime.resume_observer({
        "mode": "lightweight", "last_turn_item_count": 2,
        "observed_result_method": "thread/turns/list", "observed_result_json_bytes": None,
    })
    from telegram_bot.utils.health import health_reporter
    assert health_reporter.snapshot()["codex_resume"]["last_turn_item_count"] == 2


def test_codex_audience_composition_uses_the_keyring_runtime_pool(tmp_path: Path) -> None:
    settings_class = _real_settings_class()
    _reload_real_module("telegram_bot.utils.chat_logger")
    _reload_real_module("telegram_bot.utils.health")
    from telegram_bot.__main__ import build_context
    from telegram_bot.core.codex_runtime_pool import CodexRuntimePool
    from telegram_bot.core.memory_audience import shared_memory_audience

    settings = settings_class.load(
        project_root=tmp_path / "project",
        environ={
            "HOME": str(tmp_path),
            "TELEGRAM_BOT_TOKEN": "123456:test",
            "CCC_AGENT_PROVIDER": "codex",
            "CCC_TELEGRAM_SESSION_SCOPE": "shared-groups",
            "CCC_BRIDGE_MEMORY_MODE": "audience-scoped",
            "CCC_CODEX_AUDIENCE_AUTH_MODE": "keyring",
        },
        bot_env_file=tmp_path / "missing.env",
    )

    context = build_context(settings, telegram_port=lambda: None)

    assert isinstance(context.agent_runtime, CodexRuntimePool)
    assert context.agent_runtime.supports_session_browsing is False
    shared_home = shared_memory_audience(settings).codex_home
    assert shared_home.is_dir()
    assert stat.S_IMODE(shared_home.stat().st_mode) == 0o700


def test_codex_composition_wires_memory_bootstrap_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings_class = _real_settings_class()
    _reload_real_module("telegram_bot.utils.chat_logger")
    _reload_real_module("telegram_bot.utils.health")
    from telegram_bot import __main__ as main_module
    from telegram_bot.core import codex_runtime as runtime_module

    settings = settings_class.load(
        project_root=tmp_path / "project",
        environ={
            "HOME": str(tmp_path),
            "TELEGRAM_BOT_TOKEN": "123456:test",
            "CCC_AGENT_PROVIDER": "codex",
        },
        bot_env_file=tmp_path / "missing.env",
    )
    captured: dict[str, object] = {}

    class Runtime:
        def __init__(
            self,
            *,
            cli_path,
            working_state_environment,
            memory_materializer_path,
            memory_bootstrap_timeout_seconds,
        ) -> None:
            captured.update(
                cli_path=cli_path,
                working_state_environment=working_state_environment,
                memory_materializer_path=memory_materializer_path,
                memory_bootstrap_timeout_seconds=memory_bootstrap_timeout_seconds,
            )

    monkeypatch.setattr(runtime_module, "CodexRuntime", Runtime)
    context = main_module.build_context(
        settings,
        sdk_factory=object(),
        telegram_port=lambda: None,
    )

    assert context.agent_runtime is not None
    assert captured == {
        "cli_path": str(tmp_path / ".claude" / "hooks" / "ccc-codex"),
        "working_state_environment": os.environ,
        "memory_materializer_path": str(tmp_path / ".claude" / "hooks" / "ccc_codex_memory.py"),
        "memory_bootstrap_timeout_seconds": 14.0,
    }


def test_codex_runtime_wires_configured_cli_path(monkeypatch: pytest.MonkeyPatch) -> None:
    from telegram_bot.core import codex_runtime as runtime_module

    captured: dict[str, object] = {}

    class Client:
        def __init__(self, *, executable, server_request_handler):
            captured["executable"] = executable
            captured["handler"] = server_request_handler

    monkeypatch.setattr(runtime_module, "CodexAppServerClient", Client)

    runtime_module.CodexRuntime(cli_path="/opt/bin/codex-test")

    assert captured["executable"] == "/opt/bin/codex-test"
    assert callable(captured["handler"])


@pytest.mark.anyio
async def test_codex_start_resume_and_event_mapping_hides_reasoning(tmp_path: Path) -> None:
    approval = ApprovalRequestEvent("approval-1", "write_file", {"path": "x"}, "write x")
    session = FakeSession(
        "resumed",
        [
            TextDeltaEvent("hello"),
            ReasoningDeltaEvent("private chain"),
            ToolStartedEvent("tool-1", "command", {"command": "pwd"}),
            ToolCompletedEvent("tool-1", "command", {"output": str(tmp_path)}, True),
            approval,
            TextDeltaEvent(" world"),
            ResultEvent({"status": "completed"}),
            CompletionEvent("end_turn"),
        ],
    )
    runtime = FakeRuntime([session])
    handler = _handler(tmp_path, runtime)

    response = await handler.process_message(
        "hello",
        user_id=7,
        chat_id=70,
        session_id="resumed",
        model="codex-test",
        effort="high",
        approval_policy="on-request",
        approvals_reviewer="auto_review",
        sandbox_policy={"type": "workspaceWrite", "networkAccess": False},
    )

    assert runtime.requests == [
        SessionRequest(
            working_directory=str(tmp_path.resolve()),
            session_id="resumed",
            model="codex-test",
            effort="high",
            approval_policy="on-request",
            approvals_reviewer="auto_review",
            sandbox_policy={"type": "workspaceWrite", "networkAccess": False},
        )
    ]
    assert session.messages == ["hello"]

    assert session.approvals == [ApprovalDecision.DENY]
    assert response.content == "hello world"
    assert "private chain" not in response.content
    assert response.success is True
    assert response.session_id == "resumed"


@pytest.mark.anyio
async def test_completed_message_before_tool_is_delivered_as_interim_bubble(
    tmp_path: Path,
) -> None:
    delivered: list[str] = []

    async def deliver_interim(content: str) -> None:
        delivered.append(content)

    session = FakeSession(
        "split",
        [
            TextDeltaEvent("Checking the repository now."),
            MessageCompletedEvent(),
            ToolStartedEvent("tool-1", "command", {"command": "gh issue list"}),
            ToolCompletedEvent("tool-1", "command", {"output": "17"}, True),
            TextDeltaEvent("There are 17 open issues."),
            MessageCompletedEvent(),
            ResultEvent({"status": "completed"}),
            CompletionEvent("end_turn"),
        ],
    )
    handler = _handler(tmp_path, FakeRuntime([session]))

    response = await handler.process_message(
        "How many issues are open?",
        user_id=7,
        chat_id=70,
        interim_message_callback=deliver_interim,
    )

    assert delivered == ["Checking the repository now."]
    assert response.content == "There are 17 open issues."
    assert response.streamed is False


@pytest.mark.anyio
async def test_terminal_completed_message_stays_on_final_delivery_path(tmp_path: Path) -> None:
    delivered: list[str] = []

    async def deliver_interim(content: str) -> None:
        delivered.append(content)

    session = FakeSession(
        "terminal",
        [
            TextDeltaEvent("The final answer."),
            MessageCompletedEvent(),
            ResultEvent({"status": "completed"}),
            CompletionEvent("end_turn"),
        ],
    )
    handler = _handler(tmp_path, FakeRuntime([session]))

    response = await handler.process_message(
        "answer",
        user_id=7,
        chat_id=70,
        interim_message_callback=deliver_interim,
    )

    assert delivered == []
    assert response.content == "The final answer."
    assert response.streamed is False


@pytest.mark.anyio
async def test_failed_interim_delivery_falls_back_to_complete_final_text(tmp_path: Path) -> None:
    async def fail_interim(_content: str) -> None:
        raise OSError("telegram unavailable")

    session = FakeSession(
        "fallback",
        [
            TextDeltaEvent("First message."),
            MessageCompletedEvent(),
            ToolStartedEvent("tool-1", "command", {"command": "true"}),
            ToolCompletedEvent("tool-1", "command", {"output": ""}, True),
            TextDeltaEvent("Final message."),
            MessageCompletedEvent(),
            CompletionEvent("end_turn"),
        ],
    )
    handler = _handler(tmp_path, FakeRuntime([session]))

    response = await handler.process_message(
        "go",
        user_id=7,
        chat_id=70,
        interim_message_callback=fail_interim,
    )

    assert response.content == "First message.\n\nFinal message."
    assert response.streamed is False


@pytest.mark.anyio
async def test_streaming_mode_finalizes_each_semantic_message_once(tmp_path: Path) -> None:
    class Bot:
        def __init__(self) -> None:
            self.sent: list[str] = []
            self.edited: list[str] = []

        async def send_message(self, *, chat_id, text, **_kwargs):
            del chat_id
            self.sent.append(text)
            return SimpleNamespace(message_id=len(self.sent))

        async def edit_message_text(self, *, chat_id, message_id, text, **_kwargs):
            del chat_id, message_id
            self.edited.append(text)
            return True

    session = FakeSession(
        "streaming-split",
        [
            TextDeltaEvent("Checking now."),
            MessageCompletedEvent(),
            ToolStartedEvent("tool-1", "command", {"command": "true"}),
            ToolCompletedEvent("tool-1", "command", {"output": ""}, True),
            TextDeltaEvent("Final answer."),
            MessageCompletedEvent(),
            CompletionEvent("end_turn"),
        ],
    )
    handler = _handler(tmp_path, FakeRuntime([session]))
    handler._config.enable_streaming = True
    handler._config.draft_update_min_chars = 20
    handler._config.draft_update_interval = 0.1
    handler._config.telegram_max_bubble_chars = 4000
    handler._config.enable_streaming_tool_calls = False
    bot = Bot()

    response = await handler.process_message(
        "go",
        user_id=7,
        chat_id=70,
        bot=bot,
    )

    assert bot.sent == ["Checking now.", "Final answer."]
    assert response.content == "Final answer."
    assert response.streamed is True


class ProgressSession(FakeSession):
    def __init__(self, session_id: str) -> None:
        super().__init__(session_id)
        self.tool_started = asyncio.Event()
        self.release = asyncio.Event()

    def send_turn(
        self,
        message: str,
        *,
        approval_handler: ApprovalHandler = deny_approval,
    ) -> AsyncIterator[AgentEvent]:
        del approval_handler

        async def stream() -> AsyncIterator[AgentEvent]:
            self.messages.append(message)
            yield ToolStartedEvent(
                "tool-1",
                "commandExecution",
                {"command": "pwd"},
            )
            self.tool_started.set()
            await self.release.wait()
            yield ToolCompletedEvent(
                "tool-1",
                "commandExecution",
                {"exitCode": 0},
                True,
            )
            yield TextDeltaEvent("done")
            yield CompletionEvent("end_turn")

        return stream()


@pytest.mark.anyio
async def test_codex_keeps_typing_alive_and_shows_tool_heartbeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = ProgressSession("thread-1")
    handler = _handler(tmp_path, FakeRuntime([session]))
    handler._typing_interval_seconds = 0.01
    heartbeat_config = ProjectChatHandler._maybe_update_heartbeat.__globals__["config"]
    monkeypatch.setattr(heartbeat_config, "heartbeat_enabled", True)
    monkeypatch.setattr(heartbeat_config, "heartbeat_threshold_seconds", 0.01)
    monkeypatch.setattr(heartbeat_config, "heartbeat_update_interval_seconds", 0.01)
    monkeypatch.setattr(heartbeat_config, "heartbeat_stall_seconds", 0.0)
    monkeypatch.setattr(heartbeat_config, "heartbeat_forecast_enabled", False)

    typing_calls: list[str] = []
    status_calls: list[tuple[str | None, int | None]] = []
    status_visible = asyncio.Event()
    # The heartbeat "⏳ Working" status is emitted on a timer *after* the tool
    # starts; the first status is not necessarily it. Wait for that specific
    # heartbeat condition (not just the first status) so the assertion below is
    # deterministic under load instead of racing the heartbeat timer.
    heartbeat_visible = asyncio.Event()

    async def typing_callback() -> None:
        typing_calls.append("typing")

    async def status_callback(
        text: str | None, message_id: int | None = None
    ) -> int | None:
        status_calls.append((text, message_id))
        if text is None:
            return None
        status_visible.set()
        if "⏳ Working" in text and "Command: pwd" in text:
            heartbeat_visible.set()
        return message_id or 1234

    task = asyncio.create_task(
        handler.process_message(
            "run a command",
            user_id=7,
            chat_id=70,
            typing_callback=typing_callback,
            status_callback=status_callback,
        )
    )
    await asyncio.wait_for(session.tool_started.wait(), timeout=5)
    await asyncio.wait_for(heartbeat_visible.wait(), timeout=2)

    assert typing_calls
    assert any(
        text is not None
        and "⏳ Working" in text
        and "Command: pwd" in text
        for text, _ in status_calls
    )

    session.release.set()
    response = await asyncio.wait_for(task, timeout=5)

    assert response.content == "done"
    assert status_calls[-1] == (None, 1234)


@pytest.mark.anyio
async def test_codex_effort_change_recreates_wrapper_and_resumes_same_thread(
    tmp_path: Path,
) -> None:
    low_session = FakeSession("thread-1")
    high_session = FakeSession("thread-1")
    runtime = FakeRuntime([low_session, high_session])
    handler = _handler(tmp_path, runtime)

    first = await handler.process_message(
        "first", user_id=7, chat_id=70, session_id="thread-1", effort="low"
    )
    second = await handler.process_message(
        "second", user_id=7, chat_id=70, session_id=first.session_id, effort="high"
    )

    assert [request.effort for request in runtime.requests] == ["low", "high"]
    assert [request.session_id for request in runtime.requests] == ["thread-1", "thread-1"]
    assert low_session.messages == ["first"]
    assert high_session.messages == ["second"]
    assert second.session_id == "thread-1"


@pytest.mark.anyio
async def test_codex_reviewer_or_sandbox_change_recreates_wrapper(
    tmp_path: Path,
) -> None:
    sessions = [FakeSession("thread-1") for _ in range(3)]
    runtime = FakeRuntime(sessions)
    handler = _handler(tmp_path, runtime)

    common = {
        "user_id": 7,
        "chat_id": 70,
        "session_id": "thread-1",
        "approval_policy": "on-request",
    }
    await handler.process_message(
        "first",
        **common,
        approvals_reviewer="user",
        sandbox_policy={"type": "workspaceWrite", "networkAccess": False},
    )
    await handler.process_message(
        "second",
        **common,
        approvals_reviewer="auto_review",
        sandbox_policy={"type": "workspaceWrite", "networkAccess": False},
    )
    await handler.process_message(
        "third",
        **common,
        approvals_reviewer="auto_review",
        sandbox_policy={"type": "workspaceWrite", "networkAccess": True},
    )

    assert len(runtime.requests) == 3
    assert [request.approvals_reviewer for request in runtime.requests] == [
        "user",
        "auto_review",
        "auto_review",
    ]
    assert [request.sandbox_policy["networkAccess"] for request in runtime.requests] == [
        False,
        False,
        True,
    ]


@pytest.mark.anyio
async def test_codex_uses_only_explicit_provider_neutral_approval_callback(
    tmp_path: Path,
) -> None:
    approval = ApprovalRequestEvent("approval-1", "write_file", {"path": "secret"}, "write")
    denied = FakeSession("denied", [approval, CompletionEvent("end_turn")])
    allowed = FakeSession("allowed", [approval, CompletionEvent("end_turn")])
    handler = _handler(tmp_path, FakeRuntime([denied, allowed]))
    seen: list[tuple[int, int, str, int]] = []

    async def approve(chat_id, user_id, event, generation):
        seen.append((chat_id, user_id, event.request_id, generation))
        return ApprovalDecision.ALLOW

    await handler.process_message("default", 7, 70)
    await handler.process_message(
        "explicit",
        7,
        71,
        approval_callback=approve,
    )

    assert denied.approvals == [ApprovalDecision.DENY]
    assert allowed.approvals == [ApprovalDecision.ALLOW]
    assert len(seen) == 1
    assert seen[0][:3] == (71, 7, "approval-1")
    assert handler.is_agent_approval_active(7, 71, seen[0][3]) is False


@pytest.mark.anyio
async def test_codex_browsing_methods_delegate_without_claude_transcript_access(
    tmp_path: Path,
) -> None:
    runtime = FakeRuntime()
    handler = _handler(tmp_path, runtime)

    sessions = await handler.list_runtime_sessions(limit=1)
    history = await handler.read_runtime_session("thread-1", limit=1)
    models = await handler.list_runtime_models()

    assert sessions == runtime.session_summaries
    assert history == runtime.session_history
    assert [(model.id, model.display_name) for model in models] == [
        ("codex-test", "Codex Test")
    ]


@pytest.mark.anyio
async def test_runtime_browsing_fails_safely_when_capability_is_unavailable(
    tmp_path: Path,
) -> None:
    runtime = FakeRuntime()
    runtime.supports_session_browsing = False
    handler = _handler(tmp_path, runtime)

    with pytest.raises(RuntimeError, match="unavailable"):
        await handler.list_runtime_sessions()
    with pytest.raises(RuntimeError, match="unavailable"):
        await handler.read_runtime_session("thread-1")


class BlockingSession(FakeSession):
    def __init__(self, session_id: str) -> None:
        super().__init__(session_id)
        self.started: dict[str, asyncio.Event] = {}
        self.release: dict[str, asyncio.Event] = {}

    def send_turn(
        self,
        message: str,
        *,
        approval_handler: ApprovalHandler = deny_approval,
    ) -> AsyncIterator[AgentEvent]:
        del approval_handler

        async def stream() -> AsyncIterator[AgentEvent]:
            self.messages.append(message)
            self.started.setdefault(message, asyncio.Event()).set()
            await self.release.setdefault(message, asyncio.Event()).wait()
            yield TextDeltaEvent(message)
            yield CompletionEvent("end_turn")

        return stream()


@pytest.mark.anyio
async def test_codex_serializes_same_conversation_but_isolates_other_chats(tmp_path: Path) -> None:
    first = BlockingSession("thread-a")
    other = BlockingSession("thread-b")
    runtime = FakeRuntime([first, other])
    handler = _handler(tmp_path, runtime)

    first_task = asyncio.create_task(handler.process_message("first", 7, 70))
    await _wait_until(lambda: "first" in first.started)
    await first.started["first"].wait()
    queued_task = asyncio.create_task(handler.process_message("queued", 7, 70))
    other_task = asyncio.create_task(handler.process_message("other", 7, 71))
    await _wait_until(lambda: "other" in other.started)
    await other.started["other"].wait()
    await asyncio.sleep(0)

    assert first.messages == ["first"]
    assert other.messages == ["other"]
    first.release["first"].set()
    await _wait_until(lambda: "queued" in first.started)
    first.release["queued"].set()
    other.release["other"].set()
    responses = await asyncio.gather(first_task, queued_task, other_task)
    assert [response.content for response in responses] == ["first", "queued", "other"]


@pytest.mark.anyio
async def test_codex_stop_interrupts_only_exact_active_conversation(tmp_path: Path) -> None:
    first = BlockingSession("thread-a")
    other = BlockingSession("thread-b")
    handler = _handler(tmp_path, FakeRuntime([first, other]))
    first_task = asyncio.create_task(handler.process_message("first", 7, 70))
    other_task = asyncio.create_task(handler.process_message("other", 7, 71))
    await _wait_until(lambda: "first" in first.started and "other" in other.started)

    assert await handler.stop(7, chat_id=70) is True
    assert first.interrupt_calls == 1
    assert other.interrupt_calls == 0

    first.release["first"].set()
    other.release["other"].set()
    await asyncio.gather(first_task, other_task)


@pytest.mark.anyio
async def test_codex_error_cleans_session_and_next_turn_restarts(tmp_path: Path) -> None:
    failed = FakeSession("failed", [ErrorEvent("failed", "provider failed")])
    recovered = FakeSession("recovered")
    runtime = FakeRuntime([failed, recovered])
    handler = _handler(tmp_path, runtime)

    response = await handler.process_message("fail", 7, 70)
    retry = await handler.process_message("retry", 7, 70)

    assert response.success is False
    assert response.error == "provider failed"
    assert retry.success is True
    assert len(runtime.requests) == 2


@pytest.mark.anyio
async def test_codex_clear_and_close_are_bounded_and_idempotent(tmp_path: Path) -> None:
    session = BlockingSession("thread-a")
    runtime = FakeRuntime([session])
    handler = _handler(tmp_path, runtime)
    task = asyncio.create_task(handler.process_message("first", 7, 70))
    await _wait_until(lambda: "first" in session.started)

    await handler.clear_user_stream(7, chat_id=70)
    await handler.close()
    await handler.close()

    assert session.interrupt_calls == 1
    assert runtime.close_calls == 1
    session.release["first"].set()
    await task


class HangingSession(FakeSession):
    def __init__(self, session_id: str) -> None:
        super().__init__(session_id)
        self.release = asyncio.Event()

    def send_turn(
        self,
        message: str,
        *,
        approval_handler: ApprovalHandler = deny_approval,
    ) -> AsyncIterator[AgentEvent]:
        del approval_handler

        async def stream() -> AsyncIterator[AgentEvent]:
            self.messages.append(message)
            await self.release.wait()
            yield TextDeltaEvent("late")

        return stream()


class StallSession(FakeSession):
    """Yields some events, then the terminal event never arrives (#411 C)."""

    def __init__(self, session_id: str, pre_events: list[AgentEvent] | None = None) -> None:
        super().__init__(session_id)
        self.pre_events = (
            pre_events if pre_events is not None else [TextDeltaEvent("partial answer")]
        )
        self.hang = asyncio.Event()
        self.closed = False

    def send_turn(
        self,
        message: str,
        *,
        approval_handler: ApprovalHandler = deny_approval,
    ) -> AsyncIterator[AgentEvent]:
        del approval_handler

        async def stream() -> AsyncIterator[AgentEvent]:
            self.messages.append(message)
            try:
                for event in self.pre_events:
                    yield event
                await self.hang.wait()
            finally:
                self.closed = True

        return stream()


class ApprovalStallSession(FakeSession):
    """Expose a provider approval callback on its own task, like Claude SDK."""

    def __init__(self, session_id: str, *, delegated: bool = False) -> None:
        super().__init__(session_id)
        self.delegated = delegated
        self.approval_task: asyncio.Task[ApprovalDecision] | None = None
        self.abort_calls = 0
        self.close_calls = 0
        self.closed = False
        self.turn_lock = object()
        self.original_turn_lock = self.turn_lock

    def send_turn(
        self,
        message: str,
        *,
        approval_handler: ApprovalHandler = deny_approval,
    ) -> AsyncIterator[AgentEvent]:
        async def stream() -> AsyncIterator[AgentEvent]:
            self.messages.append(message)
            approval = ApprovalRequestEvent(
                "approval-1",
                "item/commandExecution/requestApproval",
                {"command": "true"},
                "run a command",
            )
            try:
                yield TextDeltaEvent("partial answer")
                if self.delegated:
                    yield DelegatedTaskLifecycleEvent(1, 0.0, "started")
                self.approval_task = asyncio.create_task(approval_handler(approval))
                yield approval
                await asyncio.shield(self.approval_task)
                await asyncio.Event().wait()
            finally:
                self.closed = True

        return stream()

    async def interrupt(self) -> None:
        self.interrupt_calls += 1

    async def abort_stalled_turn(self) -> None:
        self.abort_calls += 1
        self.turn_lock = object()

    async def close(self) -> None:
        self.close_calls += 1


class OrderedStallIterator(AsyncIterator[AgentEvent]):
    """A closeable iterator that records timeout cleanup ordering."""

    def __init__(self, events: list[AgentEvent], order: list[str]) -> None:
        self.events = list(events)
        self.order = order
        self.block = asyncio.Event()
        self.close_calls = 0

    def __aiter__(self) -> OrderedStallIterator:
        return self

    async def __anext__(self) -> AgentEvent:
        if self.events:
            return self.events.pop(0)
        try:
            await self.block.wait()
        except asyncio.CancelledError:
            self.order.append("pending-cancel")
            raise
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.close_calls += 1
        self.order.append("aclose")


class OrderedStallSession(FakeSession):
    def __init__(self, session_id: str) -> None:
        super().__init__(session_id)
        self.order: list[str] = []
        self.iterator = OrderedStallIterator(
            [TextDeltaEvent("partial answer")],
            self.order,
        )

    def send_turn(
        self,
        message: str,
        *,
        approval_handler: ApprovalHandler = deny_approval,
    ) -> AsyncIterator[AgentEvent]:
        del approval_handler
        self.messages.append(message)
        return self.iterator

    async def interrupt(self) -> None:
        self.interrupt_calls += 1
        self.order.append("interrupt")

    async def abort_stalled_turn(self) -> None:
        self.order.append("abort")


class BlockingOrderedInterruptSession(OrderedStallSession):
    def __init__(self, session_id: str) -> None:
        super().__init__(session_id)
        self.interrupt_started = asyncio.Event()
        self.interrupt_release = asyncio.Event()

    async def interrupt(self) -> None:
        self.interrupt_calls += 1
        self.order.append("interrupt")
        self.interrupt_started.set()
        try:
            await self.interrupt_release.wait()
        except asyncio.CancelledError:
            self.order.append("interrupt-cancel")
            raise


class TaskIdentitySession(FakeSession):
    def __init__(self, session_id: str) -> None:
        super().__init__(session_id)
        self.consumer_tasks: list[asyncio.Task[object] | None] = []

    def send_turn(
        self,
        message: str,
        *,
        approval_handler: ApprovalHandler = deny_approval,
    ) -> AsyncIterator[AgentEvent]:
        del approval_handler

        async def stream() -> AsyncIterator[AgentEvent]:
            self.messages.append(message)
            self.consumer_tasks.append(asyncio.current_task())
            yield TextDeltaEvent("direct")
            self.consumer_tasks.append(asyncio.current_task())
            yield CompletionEvent("end_turn")

        return stream()


class TaskIdentityObserver:
    def __init__(self) -> None:
        self.consumer_tasks: list[asyncio.Task[object] | None] = []

    def observe(self, event: AgentEvent, *, session_id: str | None) -> None:
        del event, session_id
        self.consumer_tasks.append(asyncio.current_task())


def _stall_handler(
    tmp_path: Path, runtime: FakeRuntime, monkeypatch: pytest.MonkeyPatch
) -> tuple[ProjectChatHandler, list[int]]:
    stalled: list[int] = []
    # Patch the exact globals the method executes with: sibling test modules
    # rebuild telegram_bot.core.* sys.modules entries at import time, so a
    # dotted-name patch can hit a different module generation.
    process_globals = ProjectChatHandler._process_agent_message.__globals__
    monkeypatch.setitem(
        process_globals,
        "health_reporter",
        SimpleNamespace(
            record_claude_error=lambda *a, **k: None,
            record_claude_ok=lambda *a, **k: None,
            record_stalled_request=lambda count=1: stalled.append(count),
        ),
    )
    settings = _settings(tmp_path)
    settings.terminal_stall_seconds = 0.05
    handler = ProjectChatHandler(settings=settings, agent_runtime=runtime)
    handler._task_ledger_cache = False
    return handler, stalled


def _pin_terminal_stall_bound(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Make the terminal-stall bound independent of first-event processing time.

    #2349: the terminal-stall grace (0.05 s here) counts from the first text
    event, so when applying that event takes longer on a loaded runner the
    bound is already spent before the next read is scheduled. The consumer
    then takes its expired-bound branch (interrupt -> abort, no read to
    cancel) and an order assertion that expects a pending read fails — the
    3.12-only full-suite failure. Pin the selected TERMINAL_STALL bound to a
    fixed value so each test exercises exactly one branch deterministically:
    ``seconds > 0`` schedules a read that then times out (pending-read path);
    ``0.0`` forces the expired-bound path. Other bounds are left untouched.
    """

    # Patch the exact module generation the handler executes (see
    # _stall_handler): project_chat_process -> consume_turn_stream globals.
    process_globals = ProjectChatHandler._process_agent_message.__globals__
    consumer_globals = process_globals["consume_turn_stream"].__globals__
    select = consumer_globals["_select_timeout"]

    def pinned(**kwargs: object) -> object:
        selection = select(**kwargs)
        if selection is None or getattr(selection.outcome, "value", None) != "terminal-stall":
            return selection
        return type(selection)(seconds, selection.outcome)

    monkeypatch.setitem(consumer_globals, "_select_timeout", pinned)


def _hold_terminal_stall_until_delegated_start(
    monkeypatch: pytest.MonkeyPatch,
) -> asyncio.Event:
    """Keep the terminal guard off until a delegated start reaches the state.

    #2731: with a text event followed by a delegated ``started`` event, the
    consumer re-selects its bound between the two. If applying the text event
    outlasts a tiny terminal-stall grace on a loaded runner, the bound is
    already spent and the turn ends as TERMINAL_STALL before the lifecycle
    event is ever read (3.11 flake). Synchronize on the lifecycle event
    instead of a time margin: until ``delegated_tasks_active`` is observed,
    the terminal bound is disabled; from then on the configured value applies
    unchanged, so a regression that keeps the terminal guard armed while
    delegated work runs still fails. Returns the latch so the test can assert
    the delegated start was actually observed.
    """

    process_globals = ProjectChatHandler._process_agent_message.__globals__
    consumer_globals = process_globals["consume_turn_stream"].__globals__
    select = consumer_globals["_select_timeout"]
    delegated_started = asyncio.Event()

    def gated(**kwargs: object) -> object:
        state = kwargs["state"]
        if getattr(state, "delegated_tasks_active", 0) > 0:
            delegated_started.set()
        if not delegated_started.is_set():
            kwargs = {**kwargs, "terminal_stall_seconds": 0.0}
        return select(**kwargs)

    monkeypatch.setitem(consumer_globals, "_select_timeout", gated)
    return delegated_started


@pytest.mark.anyio
async def test_unbounded_events_keep_the_project_chat_consumer_task_identity(
    tmp_path: Path,
) -> None:
    session = TaskIdentitySession("thread-1")
    handler = _handler(tmp_path, FakeRuntime([session]))
    observer = TaskIdentityObserver()
    handler._lifecycle_observer = observer

    response = await handler.process_message("direct", 7, 70)

    assert response.success is True
    assert len(session.consumer_tasks) == 2
    assert len(observer.consumer_tasks) == 2
    assert session.consumer_tasks == observer.consumer_tasks


@pytest.mark.anyio
async def test_terminal_stall_preserves_interrupt_cancel_abort_close_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = OrderedStallSession("thread-1")
    handler, _ = _stall_handler(tmp_path, FakeRuntime([session]), monkeypatch)
    # 1.0 s, not 0.05 s: the pending-read branch needs the retained read to be
    # parked before the bound fires; at 0.05 s a loaded full-suite runner took
    # the no-read branch instead (#2446: merge-group 3.12, 2026-10-16 twice).
    _pin_terminal_stall_bound(monkeypatch, 1.0)

    response = await asyncio.wait_for(
        handler.process_message("ordered", 7, 70),
        timeout=5,
    )

    assert response.success is False
    assert response.error == "Agent stopped before terminal completion"
    assert session.order == ["interrupt", "pending-cancel", "abort", "aclose"]
    assert session.iterator.close_calls == 1


class SilentStallSession(OrderedStallSession):
    """Admitted by a tool frame, then silent forever: no text ever (#2442)."""

    def __init__(self, session_id: str) -> None:
        super().__init__(session_id)
        self.iterator = OrderedStallIterator(
            [
                ToolStartedEvent(tool_call_id="t1", tool_name="Bash", arguments={}),
                ToolCompletedEvent(
                    tool_call_id="t1", tool_name="Bash", result=None, success=True
                ),
            ],
            self.order,
        )


@pytest.mark.anyio
async def test_silent_stall_releases_an_admitted_turn_without_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2442: admitted (tool frames) but never any text and nothing running.

    Before the silent-stall bound the admission deadline was already
    satisfied, the terminal guard could not arm without text, and the read
    waited for the whole process timeout — the second axis of the 2026-10-21
    occupied-for-hours incident (#2440).
    """

    session = SilentStallSession("thread-1")
    handler, stalled = _stall_handler(tmp_path, FakeRuntime([session]), monkeypatch)
    handler._config.terminal_stall_seconds = 0.0  # cannot arm anyway: no text
    handler._config.silent_turn_stall_seconds = 0.05

    response = await asyncio.wait_for(
        handler.process_message("silent", 7, 70),
        timeout=5,
    )

    assert response.success is False
    assert response.error == "Agent went silent for 0.05s without producing an answer"
    assert response.failure_class is not None
    assert response.failure_class.startswith("silent-stall/")
    assert stalled == [1]
    assert session.order == ["interrupt", "pending-cancel", "abort", "aclose"]
    assert session.iterator.close_calls == 1


@pytest.mark.anyio
async def test_expired_terminal_stall_bound_interrupts_and_aborts_without_a_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2349: an already-spent bound takes the no-read branch, same outcome."""

    session = OrderedStallSession("thread-1")
    handler, _ = _stall_handler(tmp_path, FakeRuntime([session]), monkeypatch)
    _pin_terminal_stall_bound(monkeypatch, 0.0)

    response = await asyncio.wait_for(
        handler.process_message("ordered", 7, 70),
        timeout=5,
    )

    assert response.success is False
    assert response.error == "Agent stopped before terminal completion"
    # No read was scheduled, so there is nothing pending to cancel.
    assert session.order == ["interrupt", "abort", "aclose"]
    assert session.iterator.close_calls == 1


@pytest.mark.anyio
async def test_cancellation_during_interrupt_reaps_read_before_iterator_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = BlockingOrderedInterruptSession("thread-1")
    handler, _ = _stall_handler(tmp_path, FakeRuntime([session]), monkeypatch)
    # Asserts the pending read is reaped, so the read must exist (#2349);
    # 1.0 s for the same loaded-runner reason as the ordered test (#2446).
    _pin_terminal_stall_bound(monkeypatch, 1.0)
    handler._agent_interrupt_timeout_seconds = 0.01
    task = asyncio.create_task(handler.process_message("cancel", 7, 70))
    await session.interrupt_started.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert session.order == [
        "interrupt",
        "interrupt-cancel",
        "pending-cancel",
        "aclose",
        # The outer request-cancellation path independently performs its
        # existing best-effort session interrupt after stream cleanup.
        "interrupt",
        "interrupt-cancel",
    ]
    assert session.iterator.close_calls == 1


@pytest.mark.anyio
async def test_codex_terminal_stall_releases_turn_and_queued_request_proceeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for #411 C/#840: text arrives, the completion event
    vanishes; the partial turn is interrupted and frees the conversation."""

    stall = StallSession("thread-1")
    follow = FakeSession("thread-1")
    runtime = FakeRuntime([stall, follow])
    handler, stalled = _stall_handler(tmp_path, runtime, monkeypatch)
    terminal_states: list[tuple[str, bool]] = []
    duration_success: list[bool] = []

    async def record_ledger_finish(_req, state, *, cleanup_done) -> None:
        terminal_states.append((state, cleanup_done))

    handler._ledger_finish = record_ledger_finish
    handler._append_duration_log = (
        lambda _req, *, session_id, duration_ms, success: duration_success.append(
            success
        )
    )

    first_task = asyncio.create_task(handler.process_message("hang", 7, 70))
    await _wait_until(lambda: stall.messages == ["hang"])
    queued_task = asyncio.create_task(handler.process_message("queued", 7, 70))

    first, queued = await asyncio.wait_for(
        asyncio.gather(first_task, queued_task), timeout=5
    )

    assert first.success is False
    assert first.error == "Agent stopped before terminal completion"
    assert "partial answer" in first.content
    assert "partial output" in first.content
    assert "interrupted automatically" in first.content
    assert terminal_states == [("interrupted", True), ("completed", True)]
    assert duration_success == [False, True]
    # The turn is interrupted and its abandoned generator is closed, so a late
    # completion event has no consumer left — the answer cannot deliver twice.
    assert stall.interrupt_calls == 1
    assert stall.closed is True
    assert stalled == [1]
    # The queued follow-up ran after the release on a fresh session.
    assert queued.success is True and queued.content == "ok"
    assert follow.messages == ["queued"]
    assert len(runtime.requests) == 2


@pytest.mark.anyio
async def test_delegated_lifecycle_defers_terminal_guard_until_distinct_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stall = StallSession(
        "thread-1",
        pre_events=[
            TextDeltaEvent("delegated work is running"),
            DelegatedTaskLifecycleEvent(4, 0.0, "started"),
        ],
    )
    handler, stalled = _stall_handler(tmp_path, FakeRuntime([stall]), monkeypatch)
    handler._config.terminal_stall_seconds = 0.005
    handler._config.delegated_task_stall_seconds = 0.05
    handler._process_timeout_seconds = 5.0
    delegated_started = _hold_terminal_stall_until_delegated_start(monkeypatch)

    response = await asyncio.wait_for(
        handler.process_message("deep research", 7, 70),
        timeout=5,
    )

    assert delegated_started.is_set()
    assert response.success is False
    assert response.error == "Delegated work exceeded its maximum runtime"
    assert "delegated work is running" in response.content
    assert stall.interrupt_calls == 1
    assert stall.closed is True
    # The ordinary terminal-stall counter remains distinct.
    assert stalled == []


@pytest.mark.anyio
async def test_missing_result_uses_fresh_terminal_grace_after_last_delegated_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stall = StallSession(
        "thread-1",
        pre_events=[
            TextDeltaEvent("delegated work finished"),
            DelegatedTaskLifecycleEvent(1, 30.0, "started"),
            DelegatedTaskLifecycleEvent(0, None, "terminal"),
        ],
    )
    handler, stalled = _stall_handler(tmp_path, FakeRuntime([stall]), monkeypatch)
    handler._config.terminal_stall_seconds = 0.02
    handler._config.delegated_task_stall_seconds = 60.0
    handler._process_timeout_seconds = 5.0

    response = await asyncio.wait_for(
        handler.process_message("finish without result", 7, 70),
        timeout=5,
    )

    assert response.success is False
    assert response.error == "Agent stopped before terminal completion"
    assert "delegated work finished" in response.content
    assert stalled == [1]


@pytest.mark.anyio
async def test_delegated_limit_wins_without_misclassifying_pending_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stall = ApprovalStallSession("thread-1", delegated=True)
    handler, stalled = _stall_handler(tmp_path, FakeRuntime([stall]), monkeypatch)
    handler._config.approval_stall_seconds = 60.0
    handler._config.terminal_stall_seconds = 0.005
    handler._config.delegated_task_stall_seconds = 0.02
    handler._process_timeout_seconds = 5.0

    async def pending_approval(*_args) -> ApprovalDecision:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    response = await asyncio.wait_for(
        handler.process_message(
            "delegated with approval",
            7,
            70,
            approval_callback=pending_approval,
        ),
        timeout=5,
    )

    assert response.success is False
    assert response.error == "Delegated work exceeded its maximum runtime"
    assert stall.interrupt_calls == 1
    assert stall.abort_calls == 1
    assert stalled == []


@pytest.mark.anyio
async def test_turn_admission_timeout_releases_pre_event_waiter_and_fifo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for #625: no first event means the text-based #411 guard
    cannot arm, but the request must still release before the 6h timeout."""

    blocked = StallSession("thread-1", pre_events=[])
    follow = FakeSession("thread-1")
    runtime = FakeRuntime([blocked, follow])
    handler, stalled = _stall_handler(tmp_path, runtime, monkeypatch)
    handler._config.turn_admission_timeout_seconds = 0.05
    handler._process_timeout_seconds = 5.0

    first_task = asyncio.create_task(handler.process_message("blocked", 7, 70))
    await _wait_until(lambda: blocked.messages == ["blocked"])
    assert handler.waiting_for_turn_snapshot() == 1
    queued_task = asyncio.create_task(handler.process_message("queued", 7, 70))

    first, queued = await asyncio.wait_for(
        asyncio.gather(first_task, queued_task), timeout=5
    )

    assert first.success is False
    assert first.error == "Agent turn did not start within 0.05s"
    # Interrupt happens while the iterator still owns the live runtime turn;
    # only then is the abandoned generator closed.
    assert blocked.interrupt_calls == 1
    assert blocked.closed is True
    assert stalled == [1]
    assert handler.waiting_for_turn_snapshot() == 0
    # The cached poisoned session is evicted, so the queued request starts on
    # a fresh session instead of inheriting the leaked turn lock.
    assert queued.success is True and queued.content == "ok"
    assert follow.messages == ["queued"]
    assert len(runtime.requests) == 2


@pytest.mark.anyio
async def test_turn_admission_asks_the_session_about_a_run_ahead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3274: the session's own probe reaches the admission bound."""

    waiting = StallSession("thread-1", pre_events=[])
    asked = 0

    def pending_run_progress() -> PendingRunProgress | None:
        nonlocal asked
        asked += 1
        return PendingRunProgress(running=True, quiet_seconds=0.0) if asked < 3 else None

    waiting.pending_run_progress = pending_run_progress
    handler, stalled = _stall_handler(tmp_path, FakeRuntime([waiting]), monkeypatch)
    handler._config.turn_admission_timeout_seconds = 0.05
    handler._process_timeout_seconds = 5.0

    result = await asyncio.wait_for(handler.process_message("merged", 7, 70), timeout=5)

    assert asked == 3
    assert result.error == "Agent turn did not start within 0.05s"
    assert stalled == [1]


@pytest.mark.anyio
async def test_approval_stall_cleans_ui_rotates_lock_and_accepts_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stalled = ApprovalStallSession("thread-1")
    recovered = FakeSession("thread-1")
    runtime = FakeRuntime([stalled, recovered])
    handler, stalled_metrics = _stall_handler(tmp_path, runtime, monkeypatch)
    handler._config.approval_stall_seconds = 0.05
    handler._process_timeout_seconds = 5.0
    callback_started = asyncio.Event()
    callback_cleaned = asyncio.Event()
    pending_approvals: set[str] = set()
    live_buttons: set[str] = set()

    async def approval_callback(
        chat_id: int,
        user_id: int,
        event: ApprovalRequestEvent,
        generation: int,
    ) -> ApprovalDecision:
        assert (chat_id, user_id, generation) == (70, 7, 1)
        pending_approvals.add(event.request_id)
        live_buttons.add(event.request_id)
        callback_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            pending_approvals.discard(event.request_id)
            live_buttons.discard(event.request_id)
            callback_cleaned.set()
        return ApprovalDecision.DENY

    first_task = asyncio.create_task(
        handler.process_message(
            "needs approval",
            7,
            70,
            approval_callback=approval_callback,
        )
    )
    await asyncio.wait_for(callback_started.wait(), timeout=5)
    queued_task = asyncio.create_task(handler.process_message("next", 7, 70))

    first, queued = await asyncio.wait_for(
        asyncio.gather(first_task, queued_task),
        timeout=2,
    )

    assert first.success is False
    # #1555: the stall names the outstanding request (body-free label).
    assert first.error == "Approval was not resolved within 0.05s (pending: commandExecution command)"
    assert "Approval" in first.content
    assert "stalled turn was stopped" in first.content
    assert "Timed out after 5" not in first.content
    assert callback_cleaned.is_set()
    assert pending_approvals == set()
    assert live_buttons == set()
    assert stalled.approval_task is not None and stalled.approval_task.cancelled()
    assert stalled.interrupt_calls == 1
    assert stalled.abort_calls == 1
    assert stalled.turn_lock is not stalled.original_turn_lock
    assert stalled.closed is True
    assert stalled.close_calls == 1
    assert stalled_metrics == [1]

    # Dropping the abandoned session plus the request-finally deactivation
    # prevents register_active from wedging this conversation. The queued turn
    # attaches to a clean session and completes normally.
    assert queued.success is True and queued.content == "ok"
    assert recovered.messages == ["next"]
    assert len(runtime.requests) == 2
    assert handler.session_resource_snapshot()["active_sessions"] == 0


@pytest.mark.anyio
async def test_task_ledger_marks_pre_event_request_waiting_for_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked = StallSession("thread-1", pre_events=[])
    settings = _settings(tmp_path)
    settings.bot_data_dir = tmp_path / ".telegram_bot"
    settings.task_ledger_path = settings.bot_data_dir / "tasks.json"
    settings.turn_admission_timeout_seconds = 0.2
    handler = ProjectChatHandler(
        settings=settings, agent_runtime=FakeRuntime([blocked])
    )
    handler._task_ledger_cache = TaskLedger(settings.task_ledger_path)

    task = asyncio.create_task(handler.process_message("blocked", 7, 70))
    await _wait_until(lambda: blocked.messages == ["blocked"])
    records = handler._task_ledger.records()
    assert len(records) == 1
    assert records[0]["state"] == "waiting-for-turn"

    response = await asyncio.wait_for(task, timeout=5)
    assert response.success is False
    assert handler._task_ledger.records() == []


@pytest.mark.anyio
async def test_codex_no_stall_release_without_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stall = StallSession("thread-1", pre_events=[])
    handler, stalled = _stall_handler(tmp_path, FakeRuntime([stall]), monkeypatch)
    handler._process_timeout_seconds = 0.2

    response = await asyncio.wait_for(handler.process_message("hang", 7, 70), timeout=5)

    assert response.success is False
    assert response.error is not None and "Timed out" in response.error
    assert stalled == []


@pytest.mark.anyio
async def test_codex_no_stall_release_while_tool_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stall = StallSession(
        "thread-1",
        pre_events=[
            TextDeltaEvent("working"),
            ToolStartedEvent("tool-1", "command", {"command": "sleep"}),
        ],
    )
    handler, stalled = _stall_handler(tmp_path, FakeRuntime([stall]), monkeypatch)
    handler._config.approval_stall_seconds = 0.05
    handler._process_timeout_seconds = 0.2

    response = await asyncio.wait_for(handler.process_message("hang", 7, 70), timeout=5)

    assert response.success is False
    assert response.error == "Timed out after 0.2s"
    assert stalled == []


@pytest.mark.anyio
async def test_codex_approval_pending_uses_distinct_stall_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stall = StallSession(
        "thread-1",
        pre_events=[
            TextDeltaEvent("needs approval"),
            ApprovalRequestEvent("approval-1", "write_file", {"path": "x"}, "write x"),
        ],
    )
    handler, stalled = _stall_handler(tmp_path, FakeRuntime([stall]), monkeypatch)
    handler._config.approval_stall_seconds = 0.05
    handler._process_timeout_seconds = 5.0

    response = await asyncio.wait_for(handler.process_message("hang", 7, 70), timeout=5)

    assert response.success is False
    assert response.error == "Approval was not resolved within 0.05s (pending: write_file path)"
    assert "(pending: write_file path)" in response.content
    assert "stalled turn was stopped" in response.content
    assert stall.interrupt_calls == 1
    assert stall.closed is True
    assert stalled == [1]


@pytest.mark.anyio
async def test_codex_completed_turn_after_tool_is_not_stalled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A normal tool→text→completion turn must be untouched by the guard."""

    session = FakeSession(
        "thread-1",
        [
            ToolStartedEvent("tool-1", "command", {"command": "pwd"}),
            ToolCompletedEvent("tool-1", "command", {"output": "/"}, True),
            TextDeltaEvent("done"),
            CompletionEvent("end_turn"),
        ],
    )
    handler, stalled = _stall_handler(tmp_path, FakeRuntime([session]), monkeypatch)

    response = await asyncio.wait_for(handler.process_message("go", 7, 70), timeout=5)

    assert response.success is True
    assert response.content == "done"
    assert stalled == []


@pytest.mark.anyio
async def test_codex_turn_timeout_interrupts_and_cleans_session(tmp_path: Path) -> None:
    hung = HangingSession("hung")
    recovered = FakeSession("recovered")
    runtime = FakeRuntime([hung, recovered])
    handler = _handler(tmp_path, runtime)
    handler._process_timeout_seconds = 0.01

    response = await asyncio.wait_for(handler.process_message("hang", 7, 70), timeout=5.0)
    retry = await handler.process_message("retry", 7, 70)

    assert response.success is False
    assert response.error is not None and "Timed out" in response.error
    assert hung.interrupt_calls == 1
    assert retry.success is True
    assert len(runtime.requests) == 2


class HangingInterruptSession(BlockingSession):
    async def interrupt(self) -> None:
        self.interrupt_calls += 1
        await asyncio.Event().wait()


@pytest.mark.anyio
async def test_codex_close_bounds_hung_interrupt_and_still_closes_runtime(tmp_path: Path) -> None:
    session = HangingInterruptSession("thread-a")
    runtime = FakeRuntime([session])
    handler = _handler(tmp_path, runtime)
    handler._agent_interrupt_timeout_seconds = 0.01
    task = asyncio.create_task(handler.process_message("first", 7, 70))
    await _wait_until(lambda: "first" in session.started)

    await asyncio.wait_for(handler.close(), timeout=5.0)

    assert session.interrupt_calls == 1
    assert runtime.close_calls == 1
    session.release["first"].set()
    await task


@pytest.mark.anyio
async def test_codex_streaming_cancel_failure_never_masks_primary_outcome(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class BrokenStreamingHandler:
        async def cancel(self) -> None:
            raise RuntimeError("telegram cancel failed")

    handler = _handler(tmp_path, FakeRuntime())

    await handler._cancel_agent_streaming(
        BrokenStreamingHandler(), context="test primary outcome"
    )

    assert "test primary outcome" in caplog.text
    assert "telegram cancel failed" in caplog.text


class _RecordingBot:
    def __init__(self, *, fail: bool = False) -> None:
        self.sent: list[tuple[int, str]] = []
        self.fail = fail

    async def send_message(self, *, chat_id: int, text: str, **_kwargs: object) -> None:
        if self.fail:
            raise RuntimeError("telegram send failed")
        self.sent.append((chat_id, text))


class UnsolicitedFakeSession(FakeSession):
    """FakeSession exposing the optional between-turns delivery seam."""

    def __init__(self, session_id: str, events: list[AgentEvent] | None = None) -> None:
        super().__init__(session_id, events)
        self.unsolicited_handler = None

    def set_unsolicited_handler(self, handler) -> None:
        self.unsolicited_handler = handler


@pytest.mark.anyio
async def test_unsolicited_seam_registers_and_delivers_through_the_bot(
    tmp_path: Path,
) -> None:
    # #584 P3-1B: on the adapter path, autonomous output produced between
    # turns must reach the same conversation via the bot route the direct
    # path's deliver_unsolicited uses (notification_bot preferred over bot).
    session = UnsolicitedFakeSession("claude-bg")
    handler = _handler(tmp_path, FakeRuntime([session]))
    bot = _RecordingBot()
    notification_bot = _RecordingBot()

    response = await handler.process_message(
        "hello", 7, 70, bot=bot, notification_bot=notification_bot
    )

    assert response.success is True
    assert session.unsolicited_handler is not None

    await session.unsolicited_handler("background report", "claude-bg")
    assert notification_bot.sent == [(70, "background report")]
    assert bot.sent == []

    # Empty runtime text mirrors the direct path's "(No response)" fallback.
    await session.unsolicited_handler("", None)
    assert notification_bot.sent[-1] == (70, "(No response)")

    # Oversized results are bounded exactly like the direct path.
    await session.unsolicited_handler("x" * 5000, "claude-bg")
    chat_id, text = notification_bot.sent[-1]
    assert chat_id == 70
    assert len(text) <= 4000
    assert text.endswith("… (background result truncated)")


class LifecycleFakeSession(UnsolicitedFakeSession):
    """FakeSession that also exposes the between-turns lifecycle seam (#2122)."""

    def __init__(self, session_id: str, events: list[AgentEvent] | None = None) -> None:
        super().__init__(session_id, events)
        self.lifecycle = None

    def set_unsolicited_lifecycle(self, handler) -> None:
        self.lifecycle = handler


@pytest.mark.anyio
async def test_autonomous_turn_publishes_and_clears_its_own_route(tmp_path: Path) -> None:
    # #2122: the CLI continuing on its own after a background-task
    # notification must find the conversation route, and closing that window
    # must not erase a route a user turn re-published in between.
    from telegram_bot.core.external_wait import publish_active_turn, resolve_active_route

    session = LifecycleFakeSession("claude-bg")
    handler = _handler(tmp_path, FakeRuntime([session]))
    response = await handler.process_message("hello", 7, 70, bot=_RecordingBot())
    assert response.success is True
    assert session.lifecycle is not None
    home = handler._external_wait_home()
    assert resolve_active_route(home) is None  # the user turn cleared its route

    await session.lifecycle("start", "claude-bg")
    route = resolve_active_route(home)
    assert route is not None
    assert (route["user_id"], route["chat_id"], route["session_id"]) == (7, 70, "claude-bg")
    assert route["owner"] == "autonomous"

    await session.lifecycle("end", "claude-bg")
    assert resolve_active_route(home) is None

    await session.lifecycle("start", "claude-bg")
    publish_active_turn(home, user_id=7, chat_id=70, session_id="claude-bg", owner="turn:9")
    await session.lifecycle("end", "claude-bg")
    kept = resolve_active_route(home)
    assert kept is not None and kept["owner"] == "turn:9"


@pytest.mark.anyio
async def test_unsolicited_registration_skipped_without_bot_and_kept_across_turns(
    tmp_path: Path,
) -> None:
    session = UnsolicitedFakeSession("claude-bg")
    session.events = [TextDeltaEvent("ok"), CompletionEvent("end_turn")]
    handler = _handler(tmp_path, FakeRuntime([session]))

    # No bot route on this turn: nothing is registered.
    await handler.process_message("first", 7, 70)
    assert session.unsolicited_handler is None

    # A later turn carrying a bot registers the route on the cached session;
    # a bot-less turn afterwards keeps (does not clear) the registration.
    bot = _RecordingBot()
    await handler.process_message("second", 7, 70, bot=bot)
    registered = session.unsolicited_handler
    assert registered is not None
    await handler.process_message("third", 7, 70)
    assert session.unsolicited_handler is registered

    await registered("late background answer", "claude-bg")
    assert bot.sent == [(70, "late background answer")]


@pytest.mark.anyio
async def test_unsolicited_delivery_failure_is_contained(tmp_path: Path) -> None:
    session = UnsolicitedFakeSession("claude-bg")
    handler = _handler(tmp_path, FakeRuntime([session]))
    bot = _RecordingBot(fail=True)

    await handler.process_message("hello", 7, 70, bot=bot)
    assert session.unsolicited_handler is not None

    # A broken Telegram route must not raise back into the runtime reader.
    await session.unsolicited_handler("background report", "claude-bg")
    assert bot.sent == []


@pytest.mark.anyio
async def test_sessions_without_unsolicited_seam_stay_untouched(tmp_path: Path) -> None:
    # Codex sessions expose no set_unsolicited_handler; the optional seam
    # must be probed with getattr and absence must change nothing.
    session = FakeSession("codex-plain")
    handler = _handler(tmp_path, FakeRuntime([session]))

    response = await handler.process_message("hello", 7, 70, bot=_RecordingBot())

    assert response.success is True
    assert not hasattr(session, "unsolicited_handler")


# ---- admission timeout diagnostics (#846) ---------------------------------
# The failure itself was already reported; what was missing was any way to tell
# WHY. Before this, ten minutes of provider silence produced one line naming
# only the user and chat.


@pytest.mark.anyio
async def test_admission_timeout_logs_provider_endpoint_and_cli_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked = StallSession("thread-1", pre_events=[])
    # Codex sessions and doubles have no transport probe; a session that does
    # gets asked, and the answer has to survive into the log line.
    blocked.transport_diagnostics = lambda: {
        "exit_code": 143,
        "stderr_class": "network",
        "stderr_lines": 3,
    }
    runtime = FakeRuntime([blocked, FakeSession("thread-1")])
    handler, _ = _stall_handler(tmp_path, runtime, monkeypatch)
    handler._config.turn_admission_timeout_seconds = 0.05
    handler._process_timeout_seconds = 5.0
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://user:s3cr3t@api.kimi.com/v1")

    warnings: list[tuple] = []
    process_globals = ProjectChatHandler._process_agent_message.__globals__
    monkeypatch.setitem(
        process_globals,
        "logger",
        SimpleNamespace(
            warning=lambda *args, **kwargs: warnings.append(args),
            info=lambda *a, **k: None,
            debug=lambda *a, **k: None,
            error=lambda *a, **k: None,
            exception=lambda *a, **k: None,
        ),
    )

    result = await asyncio.wait_for(handler.process_message("blocked", 7, 70), timeout=5)

    # The user-facing contract is unchanged.
    assert result.success is False
    assert result.error == "Agent turn did not start within 0.05s"

    admission = [w for w in warnings if "admission timed out" in str(w[0])]
    assert len(admission) == 1
    rendered = admission[0][0] % tuple(admission[0][1:])
    assert "endpoint=api.kimi.com" in rendered
    assert "exit_code=143" in rendered
    assert "stderr_class=network" in rendered
    assert "stderr_lines=3" in rendered
    assert "grace=0.05s" in rendered
    # Userinfo from the base URL must not ride along into the log.
    assert "s3cr3t" not in rendered


@pytest.mark.anyio
async def test_admission_timeout_survives_a_session_without_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A diagnostic that raises on the failure path is worse than none."""

    blocked = StallSession("thread-1", pre_events=[])

    def _explode():
        raise RuntimeError("transport gone")

    blocked.transport_diagnostics = _explode
    runtime = FakeRuntime([blocked, FakeSession("thread-1")])
    handler, stalled = _stall_handler(tmp_path, runtime, monkeypatch)
    handler._config.turn_admission_timeout_seconds = 0.05
    handler._process_timeout_seconds = 5.0

    result = await asyncio.wait_for(handler.process_message("blocked", 7, 70), timeout=5)

    assert result.success is False
    assert result.error == "Agent turn did not start within 0.05s"
    assert stalled == [1]


# ---- bounded admission retry (#846 follow-up) -----------------------------
# The failures cluster in short windows (gongmyoung's uplink drops for ~60s),
# so a second attempt usually lands. The constraint is that it must not spend
# the admission grace twice — that is the 600s dead wait raising the deadline
# already produced.


def _retry_handler(tmp_path, runtime, monkeypatch, *, retries=1, retry_grace=0.05):
    handler, stalled = _stall_handler(tmp_path, runtime, monkeypatch)
    handler._config.turn_admission_timeout_seconds = 0.05
    handler._config.turn_admission_retries = retries
    handler._config.turn_admission_retry_timeout_seconds = retry_grace
    handler._process_timeout_seconds = 5.0
    return handler, stalled


def _silent(session_id="thread-1"):
    blocked = StallSession(session_id, pre_events=[])
    blocked.transport_diagnostics = lambda: {
        "exit_code": None,
        "stderr_class": None,
        "stderr_lines": 0,
    }
    return blocked


@pytest.mark.anyio
async def test_silent_admission_failure_is_retried_and_can_succeed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = FakeRuntime([_silent(), FakeSession("thread-1")])
    handler, _ = _retry_handler(tmp_path, runtime, monkeypatch)

    result = await asyncio.wait_for(handler.process_message("hi", 7, 70), timeout=5)

    assert result.success is True and result.content == "ok"
    assert len(runtime.requests) == 2  # the retry ran on a fresh session


@pytest.mark.anyio
async def test_a_stream_that_dies_while_thinking_is_still_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3300: stream activity is not admission, so nothing blocks the retry."""

    thinking = _silent()
    thinking.pre_events = [StreamActivityEvent(), StreamActivityEvent()]
    runtime = FakeRuntime([thinking, FakeSession("thread-1")])
    handler, _ = _retry_handler(tmp_path, runtime, monkeypatch)

    result = await asyncio.wait_for(handler.process_message("hi", 7, 70), timeout=5)

    assert result.success is True and result.content == "ok"
    assert thinking.interrupt_calls == 1
    assert len(runtime.requests) == 2


@pytest.mark.anyio
async def test_retry_uses_the_short_budget_not_the_full_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both attempts stall. The reported deadline of the SECOND failure is the
    # retry budget, which is what keeps the worst case bounded.
    runtime = FakeRuntime([_silent(), _silent("thread-2")])
    handler, _ = _retry_handler(tmp_path, runtime, monkeypatch, retry_grace=0.02)

    result = await asyncio.wait_for(handler.process_message("hi", 7, 70), timeout=5)

    assert result.success is False
    assert result.error == "Agent turn did not start within 0.02s"
    assert len(runtime.requests) == 2


@pytest.mark.anyio
async def test_only_one_retry_is_attempted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = FakeRuntime([_silent(), _silent("thread-2"), FakeSession("thread-3")])
    handler, _ = _retry_handler(tmp_path, runtime, monkeypatch)

    result = await asyncio.wait_for(handler.process_message("hi", 7, 70), timeout=5)

    assert result.success is False
    assert len(runtime.requests) == 2  # not 3: the retry is not a loop


@pytest.mark.anyio
@pytest.mark.parametrize("stderr_class", ["auth", "rate-limit", "tls", "oom"])
async def test_non_transient_admission_failures_are_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stderr_class: str
) -> None:
    # Retrying a rejected key changes nothing; retrying a throttle makes it
    # worse. These fail on the first attempt, immediately.
    blocked = StallSession("thread-1", pre_events=[])
    blocked.transport_diagnostics = lambda: {
        "exit_code": 1,
        "stderr_class": stderr_class,
        "stderr_lines": 2,
    }
    runtime = FakeRuntime([blocked, FakeSession("thread-1")])
    handler, _ = _retry_handler(tmp_path, runtime, monkeypatch)

    result = await asyncio.wait_for(handler.process_message("hi", 7, 70), timeout=5)

    assert result.success is False
    assert result.failure_class == f"admission-timeout/{stderr_class}"
    assert len(runtime.requests) == 1


@pytest.mark.anyio
async def test_network_class_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked = StallSession("thread-1", pre_events=[])
    blocked.transport_diagnostics = lambda: {
        "exit_code": 143,
        "stderr_class": "network",
        "stderr_lines": 1,
    }
    runtime = FakeRuntime([blocked, FakeSession("thread-1")])
    handler, _ = _retry_handler(tmp_path, runtime, monkeypatch)

    result = await asyncio.wait_for(handler.process_message("hi", 7, 70), timeout=5)

    assert result.success is True
    assert len(runtime.requests) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("retries,grace", [(0, 0.05), (1, 0.0)])
async def test_retry_is_fully_disableable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retries: int, grace: float
) -> None:
    runtime = FakeRuntime([_silent(), FakeSession("thread-1")])
    handler, _ = _retry_handler(
        tmp_path, runtime, monkeypatch, retries=retries, retry_grace=grace
    )

    result = await asyncio.wait_for(handler.process_message("hi", 7, 70), timeout=5)

    assert result.success is False
    assert len(runtime.requests) == 1


@pytest.mark.anyio
async def test_a_normal_failure_is_never_mistaken_for_a_retryable_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # failure_class is set only on the admission path; everything else must be
    # left alone by the retry seam.
    runtime = FakeRuntime([FakeSession("thread-1")])
    handler, _ = _retry_handler(tmp_path, runtime, monkeypatch)

    result = await asyncio.wait_for(handler.process_message("hi", 7, 70), timeout=5)

    assert result.success is True
    assert result.failure_class is None
    assert len(runtime.requests) == 1


# ---- terminal stall diagnostics (#846 follow-up) --------------------------
# The admission log answers "why did the turn never start"; this answers "why
# did a turn that WAS answering never finish". On gongmyoung 5 of 7 turns on
# 2026-08-01 ended this way with the link measurably healthy, and the log said
# nothing but the user id. The load-bearing field is last_text_age vs
# last_tool_age: text after the last tool event means the model finished
# speaking and only the terminal frame is missing — the provider's side.


@pytest.mark.anyio
async def test_terminal_stall_logs_activity_ages_and_transport_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stall = StallSession("thread-1")  # default pre_events: one text delta, then hang
    stall.transport_diagnostics = lambda: {
        "exit_code": None,
        "stderr_class": None,
        "stderr_lines": 0,
    }
    runtime = FakeRuntime([stall, FakeSession("thread-1")])
    handler, _ = _stall_handler(tmp_path, runtime, monkeypatch)
    handler._process_timeout_seconds = 5.0
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://user:s3cr3t@api.kimi.com/v1")

    warnings: list[tuple] = []
    process_globals = ProjectChatHandler._process_agent_message.__globals__
    monkeypatch.setitem(
        process_globals,
        "logger",
        SimpleNamespace(
            warning=lambda *args, **kwargs: warnings.append(args),
            info=lambda *a, **k: None,
            debug=lambda *a, **k: None,
            error=lambda *a, **k: None,
            exception=lambda *a, **k: None,
        ),
    )

    result = await asyncio.wait_for(handler.process_message("hi", 7, 70), timeout=5)

    # The user-facing contract is unchanged: partial text + the stall notice.
    assert result.success is False
    assert result.error == "Agent stopped before terminal completion"
    assert "partial answer" in result.content

    stall_logs = [w for w in warnings if "Terminal-event stall" in str(w[0])]
    assert len(stall_logs) == 1
    rendered = stall_logs[0][0] % tuple(stall_logs[0][1:])
    assert "endpoint=api.kimi.com" in rendered
    assert "stderr_class=None" in rendered  # silence, distinguishable from a loud crash
    assert "silence=" in rendered and "last_text_age=" in rendered
    # A turn that produced text but never ran a tool must say so, not report 0.
    assert "last_tool_age=never" in rendered
    # Userinfo from the base URL must not ride along into the log.
    assert "s3cr3t" not in rendered


@pytest.mark.anyio
async def test_terminal_stall_survives_a_session_without_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stall path is already failing; a probe that raises must not turn a
    partial answer into a traceback."""

    stall = StallSession("thread-1")

    def _explode():
        raise RuntimeError("transport gone")

    stall.transport_diagnostics = _explode
    runtime = FakeRuntime([stall, FakeSession("thread-1")])
    handler, stalled = _stall_handler(tmp_path, runtime, monkeypatch)
    handler._process_timeout_seconds = 5.0

    result = await asyncio.wait_for(handler.process_message("hi", 7, 70), timeout=5)

    assert result.success is False
    assert "partial answer" in result.content
    assert stalled == [1]


class DelegatedResolvedApprovalSession(FakeSession):
    """#1555 shape: a sub-agent tool call is approved, then only delegated work remains.

    The adapter enqueues ``ApprovalResolvedEvent`` right after the handler
    returns; no main-session frame ever follows because the sub-agent's own
    frames are filtered from the turn stream.
    """

    def __init__(self, session_id: str) -> None:
        super().__init__(session_id)
        self.decisions: list[ApprovalDecision] = []
        self.closed = False

    def send_turn(
        self,
        message: str,
        *,
        approval_handler: ApprovalHandler = deny_approval,
    ) -> AsyncIterator[AgentEvent]:
        async def stream() -> AsyncIterator[AgentEvent]:
            self.messages.append(message)
            approval = ApprovalRequestEvent(
                "toolu_01LGRg",
                "Write",
                {"file_path": "/x/lane-bridge-1555.md", "content": "checkpoint"},
                "write a checkpoint",
            )
            try:
                yield TextDeltaEvent("delegating")
                yield DelegatedTaskLifecycleEvent(1, 0.0, "started")
                yield approval
                decision = await approval_handler(approval)
                self.decisions.append(decision)
                yield ApprovalResolvedEvent(approval.request_id, approval.action, decision)
                yield DelegatedTaskLifecycleEvent(1, 0.01, "updated")
                await asyncio.Event().wait()
            finally:
                self.closed = True

        return stream()

    async def interrupt(self) -> None:
        self.interrupt_calls += 1

    async def close(self) -> None:
        pass


@pytest.mark.anyio
async def test_delegated_allowed_approval_does_not_trip_the_approval_stall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Reproduction of #1555: Write/Bash from a delegated task, logged
    # outcome=allowed, then 120s later "Approval stall released agent turn".
    # With the approval settled, only the delegated-task bound may end the turn.
    session = DelegatedResolvedApprovalSession("thread-1")
    handler, stalled = _stall_handler(tmp_path, FakeRuntime([session]), monkeypatch)
    handler._config.approval_stall_seconds = 0.05
    handler._config.terminal_stall_seconds = 0.05
    handler._config.delegated_task_stall_seconds = 0.4
    handler._process_timeout_seconds = 5.0

    async def allow(*_args) -> ApprovalDecision:
        return ApprovalDecision.ALLOW

    response = await asyncio.wait_for(
        handler.process_message("delegate and write", 7, 70, approval_callback=allow),
        timeout=5,
    )

    assert session.decisions == [ApprovalDecision.ALLOW]
    assert "Approval was not resolved" not in (response.error or "")
    assert "Approval was not resolved" not in response.content
    # The delegated bound (0.4s) is the only limit left to end the turn; the
    # approval-stall metric never fires.
    assert response.error == "Delegated work exceeded its maximum runtime"
    assert session.interrupt_calls == 1
    assert stalled == []


@pytest.mark.anyio
async def test_approval_stall_message_names_the_pending_claude_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stall = StallSession(
        "thread-1",
        pre_events=[
            TextDeltaEvent("needs approval"),
            ApprovalRequestEvent(
                "toolu_01WR43", "Bash", {"command": "cat /etc/shadow"}, "run a command"
            ),
        ],
    )
    handler, stalled = _stall_handler(tmp_path, FakeRuntime([stall]), monkeypatch)
    handler._config.approval_stall_seconds = 0.05
    handler._process_timeout_seconds = 5.0

    response = await asyncio.wait_for(handler.process_message("hang", 7, 70), timeout=5)

    assert response.success is False
    assert response.error == "Approval was not resolved within 0.05s (pending: Bash command)"
    assert "(pending: Bash command)" in response.content
    assert "shadow" not in response.content
    assert stalled == [1]


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ["codex", "claude", "piri", "danso"])
@pytest.mark.parametrize("route", ["telegram", "matrix"])
@pytest.mark.parametrize("sensitive", [None, "inbound_document"])
async def test_skill_advice_reaches_common_provider_turn_only(
    tmp_path: Path, monkeypatch, provider: str, route: str, sensitive: str | None,
) -> None:
    observed = []
    async def advise(message, **kwargs):
        observed.append((message, kwargs))
        return "advisory\n" + message
    session = FakeSession("advice-test")
    handler = ProjectChatHandler(settings=_settings(tmp_path, provider=provider),
                                 agent_runtime=FakeRuntime([session]), memory_route=route)
    handler._task_ledger_cache = False
    # Collection-time SDK stubs can reload modules; patch the globals actually
    # bound to this handler instead of a newer sys.modules generation.
    monkeypatch.setitem(handler._process_agent_message.__func__.__globals__, "advise_turn", advise)
    response = await handler.process_message("Find public documentation", user_id=7, chat_id=7,
                                             sensitive_log_event=sensitive)
    assert response.success and session.messages == ["advisory\nFind public documentation"]
    assert len(observed) == 1 and observed[0][1]["interactive"] is (sensitive is None)


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ["codex", "claude"])
async def test_skill_advice_follow_taps_see_tool_starts_and_turn_end(
    tmp_path: Path, monkeypatch, provider: str,
) -> None:
    """#2011 C: tool starts and turn end reach the body-free follow tracker."""
    calls: list[tuple] = []
    session = FakeSession(
        "advice-follow",
        [
            ToolStartedEvent("tool-1", "Skill", {"skill": "web-routing"}),
            ToolCompletedEvent("tool-1", "Skill", {"output": "ok"}, True),
            TextDeltaEvent("ok"),
            CompletionEvent("end_turn"),
        ],
    )
    handler = ProjectChatHandler(settings=_settings(tmp_path, provider=provider),
                                 agent_runtime=FakeRuntime([session]))
    handler._task_ledger_cache = False
    bound = handler._process_agent_message.__func__.__globals__

    async def advise(message, **kwargs):
        calls.append(("advise", kwargs["session_id"]))
        return message

    monkeypatch.setitem(bound, "advise_turn", advise)
    monkeypatch.setitem(bound, "observe_advice_tool",
                        lambda *args: calls.append(("tool", *args[:4])))
    monkeypatch.setitem(bound, "finish_advice_turn",
                        lambda *args: calls.append(("finish", *args)))
    response = await handler.process_message("Find public documentation", user_id=7, chat_id=7)
    assert response.success
    assert calls == [
        ("advise", "advice-follow"),
        ("tool", 7, 7, "advice-follow", "Skill"),
        ("finish", 7, 7, "advice-follow"),
    ]
