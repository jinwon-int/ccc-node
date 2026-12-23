import asyncio
import json
import logging
import math
import os
import signal
import shutil
import subprocess
from datetime import datetime
from pathlib import Path as FilePath
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Mapping, Optional, Protocol, cast

import telegram.error
from telegram import Update
from telegram.ext import Application, ContextTypes, Updater
from telegram.request import BaseRequest, HTTPXRequest

from telegram_bot.core import crash_policy, media
from telegram_bot.core import restart_handoff
from telegram_bot.core.project_chat_types import InterimMessageCallback
from telegram_bot.core.bot_shared import _PollingRestart, enforce_access_control
from telegram_bot.core.bot_ports import (
    AccessControlConfigPort,
    ClockPort,
    DistillLocalSinkWorkerPort,
    HeartbeatConfigPort,
    ProjectChatPort,
    RuntimeDataConfigPort,
    SessionManagerPort,
)
from telegram_bot.core.tool_policy import (
    EXECUTION_OWNER_OPERATOR,
    effective_bash_policy,
    resolve_bash_policy,
    resolve_execution_profile,
)
from telegram_bot.core.session_isolation import apply_subprocess_session_isolation
from telegram_bot.utils.health import health_reporter
from telegram_bot.utils.health_alerts import (
    classify_network_failure,
    init_retry_loop_alert,
    init_retry_recovered_alert,
    outage_realert_due_stage,
    outage_realert_stage,
    write_alert_spool,
)
from telegram_bot.core.task_ledger import (
    INTERRUPTED_NOTICE_TEXT,
    TaskLedger,
    ledger_path_for,
)
from telegram_bot.core.dead_session_recovery import (
    RecoveryStats,
    TranscriptQueueReplay,
    recover_dead_session_notifications,
    run_periodic_dead_session_recovery,
)
from telegram_bot.core.async_completion_delivery import build_telegram_sender
from telegram_bot.core.dead_session_wakeup import (

    recovery_should_defer_to_wakeup,
    run_dead_session_wakeup_scan,
)
from telegram_bot.core.external_wait import (
    ExternalWaitRegistry,
    default_active_turns_path as external_wait_active_turns_path,
    default_registry_path as external_wait_registry_path,
)
from telegram_bot.core.claude_audience_sidecar import record_bridge_started_turn
from telegram_bot.core.continuation import ContinuationQueue, default_queue_path
from telegram_bot.core.continuation_monitor import ContinuationMonitor
from telegram_bot.core.external_wait_monitor import (
    DEFAULT_RESUME_DAILY_CAP,
    ExternalWaitMonitor,
    GhCliTransport,
)
from telegram_bot.core.webhook_nudge import WebhookNudgeServer
from telegram_bot.core.webhook_nudge import build_from_env as build_webhook_nudge_server
from telegram_bot.core.turn_watchdog import DEFAULT_NOTIFY_MINUTES, TurnAgeWatchdog
from telegram_bot.core.codex_app_server import live_app_server_clients
from telegram_bot.core.turn_stall import (
    DEFAULT_STALL_PROBE_MINUTES,
    STALL_PROBE_ENV,
    StallProbeMonitor,
)
from telegram_bot.core.usage_meter import MODE_CONTINUATION
from telegram_bot.memory.distill_types import DistillJob
from telegram_bot.memory.skill_candidate import SkillCandidateStageResult
from telegram_bot.utils.heartbeat_store import drain_heartbeats, store_path_for
from telegram_bot.utils.orphan_reaper import (
    run_periodic_reaper,
    sweep_orphaned_claude_processes,
)

from telegram_bot.core.lifecycle_loops import (
    run_health_alerts_probe,
    run_session_resource_guard,
    run_skill_candidate_collector,
)
from telegram_bot.core.memory_distill import MemoryDistillMixin

logger = logging.getLogger(__name__)


class _LifecycleDistillJournal(Protocol):
    def validate_path(self) -> None: ...

    def initialize(self) -> None: ...

    def recover_stale_running(self, *, now: datetime | None = None) -> int: ...

    def list_jobs(self) -> tuple[DistillJob, ...]: ...


class _LifecyclePushNotifier(Protocol):
    @property
    def spool_dir(self) -> FilePath: ...

    async def run(
        self, application: Application, stop_event: asyncio.Event
    ) -> None: ...


class _DistillSnapshotWorker(Protocol):
    async def snapshot_once(self, *, job_id: str) -> DistillJob: ...


class _DistillExtractionWorker(Protocol):
    async def extract_once(self, *, job_id: str) -> DistillJob: ...


class _DistillWikiSinkWorker(Protocol):
    async def write_once(self, *, job_id: str) -> DistillJob: ...


class _SkillCandidateCollectorWorker(Protocol):
    @property
    def provider(self) -> str: ...

    def should_collect(self, *, job_id: str) -> bool: ...

    async def collect_once(
        self, *, job_id: str
    ) -> SkillCandidateStageResult | None: ...


class _CleanupStaleAudioFiles(Protocol):
    async def __call__(
        self, audio_dir: FilePath, max_age_seconds: int
    ) -> int: ...


class _SetBotCommands(Protocol):
    async def __call__(self) -> None: ...


class _DenyCodexApprovals(Protocol):
    def __call__(
        self,
        user_id: int | None = None,
        chat_id: int | None = None,
    ) -> int: ...


class _EnqueueShutdownDistills(Protocol):
    async def __call__(
        self, *, timeout_seconds: float | None = None
    ) -> None: ...


class _SetupHandlers(Protocol):
    def __call__(self) -> None: ...


class _ErrorHandler(Protocol):
    async def __call__(
        self,
        update: object,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None: ...


class _DeliverMarkdown(Protocol):
    """Bound ``BotDeliveryMixin._deliver_markdown`` on the composed bot.

    Declared here so the lifecycle mixin can route its own outbound sends
    (external-wait notify/resume) through the same chunked delivery path as
    user-facing replies instead of re-implementing splitting/fallback.
    """

    async def __call__(
        self,
        content: str,
        op: Callable[..., Any],
        base_parse_mode: str = "Markdown",
    ) -> None: ...


class _LifecycleConfigPort(
    RuntimeDataConfigPort, AccessControlConfigPort, HeartbeatConfigPort, Protocol
):
    """Config slices this mixin reads (#1509): paths / token / CLI paths, tool policy, heartbeat store."""


class BotLifecycleMixin(MemoryDistillMixin):
    _make_interim_send_callback: Callable[[int], InterimMessageCallback]
    _config: _LifecycleConfigPort
    _session_manager: SessionManagerPort
    _project_chat: ProjectChatPort
    _distill_journal: _LifecycleDistillJournal
    _distill_snapshot_worker: _DistillSnapshotWorker
    _distill_extraction_worker: _DistillExtractionWorker
    _distill_local_sink_worker: DistillLocalSinkWorkerPort
    _distill_wiki_sink_worker: _DistillWikiSinkWorker
    _skill_candidate_collector_worker: _SkillCandidateCollectorWorker
    _push_notifier: _LifecyclePushNotifier
    _clock: ClockPort
    _audio_dir: FilePath
    _image_dir: FilePath
    _document_dir: FilePath
    _STALE_AUDIO_SECONDS: int
    _WATCHDOG_INTERVAL: int
    _NETWORK_FAILURE_THRESHOLD: int
    application: Optional[Application]
    _application_builder_factory: Callable[[], Any]
    _cleanup_stale_audio_files: _CleanupStaleAudioFiles
    _set_bot_commands: _SetBotCommands
    if TYPE_CHECKING:
        def _deny_codex_approvals(
            self, user_id: int | None = None, chat_id: int | None = None
        ) -> int: ...
    _enqueue_shutdown_distills: _EnqueueShutdownDistills
    _setup_handlers: _SetupHandlers
    _error_handler: _ErrorHandler
    _deliver_markdown: _DeliverMarkdown
    _conversation_key: Callable[[int, int | None], Any]

    @property
    def _settings(self) -> Any:
        """The bridge ``Settings`` under the name the channel-neutral mixins read.

        ``TelegramBot`` keeps its ``Settings`` in ``_config``; the room bots keep
        theirs in ``_settings`` (their ``_config`` is the transport JSON). The
        memory writeback and the Danso recovery flow read ``_settings`` on both
        bot families (#3138 PR 4).
        """
        return self._config

    async def _restart_receipt_loop(self, stop_event: asyncio.Event) -> None:
        """Deliver a terminal restart receipt after the replacement is healthy."""
        while not stop_event.is_set():
            try:
                receipt = await asyncio.to_thread(
                    restart_handoff.read_receipt, self._config.bot_data_dir
                )
                if receipt and receipt.get("state") in restart_handoff.TERMINAL_STATES:
                    application = cast(Application, self.application)
                    request_id = str(receipt.get("request_id", ""))
                    if receipt["state"] == "completed":
                        text = (
                            f"✅ Bridge restart completed ({request_id[:8]}). "
                            f"New PID: {receipt.get('new_pid', 'unknown')}."
                        )
                    else:
                        text = (
                            f"❌ Bridge restart failed ({request_id[:8]}): "
                            f"{receipt.get('reason_code', 'worker_error')}."
                        )
                    await application.bot.send_message(
                        chat_id=int(receipt["chat_id"]), text=text
                    )
                    await asyncio.to_thread(
                        restart_handoff.archive_receipt,
                        self._config.bot_data_dir,
                        request_id,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Restart receipt delivery deferred: %s", type(exc).__name__
                )
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=2)
            except asyncio.TimeoutError:
                pass

    async def _on_ready(self, application: Application) -> None:
        """Called after application.initialize() — sets up commands and cleanup."""
        self._audio_dir.mkdir(parents=True, exist_ok=True)
        self._image_dir.mkdir(parents=True, exist_ok=True)
        document_directory_fd = media.open_private_document_directory(self._document_dir)
        os.close(document_directory_fd)
        removed = await self._cleanup_stale_audio_files(
            self._audio_dir, max_age_seconds=self._STALE_AUDIO_SECONDS
        )
        removed_images = await self._cleanup_stale_audio_files(
            self._image_dir, max_age_seconds=self._STALE_AUDIO_SECONDS
        )
        removed_documents = media.cleanup_stale_document_files(
            self._document_dir, max_age_seconds=self._STALE_AUDIO_SECONDS
        )
        if removed:
            logger.info("Startup audio cleanup removed %s stale file(s)", removed)
        if removed_images:
            logger.info("Startup image cleanup removed %s stale file(s)", removed_images)
        if removed_documents:
            logger.info("Startup document cleanup removed %s stale file(s)", removed_documents)

        # Reap any node-claude orphans left over from a previous bridge run.
        # On Android/Termux there is no systemd cgroup to clean up child
        # processes automatically when the bridge exits, so PPID=1 orphans can
        # accumulate across restarts (see jinwon-int/ccc-node#303).
        killed = sweep_orphaned_claude_processes()
        if killed:
            logger.info(
                "Startup orphan sweep: signalled %d orphan node-claude process(es) — PIDs %s",
                len(killed),
                killed,
            )
        else:
            logger.debug("Startup orphan sweep: no orphans found")

        # Delete '⏳ Working' heartbeat messages orphaned by a previous run that
        # was SIGTERM-killed mid-request (exit 143). Their ids were persisted on
        # creation; the owning _PendingRequest died with that process, so this
        # restart is the only thing that can remove the now-frozen messages.
        await self._sweep_orphaned_heartbeats(application)

        # Task-ledger reconciliation (Hermes model): every non-terminal task
        # record was written by a previous process, so it died mid-flight —
        # transition it to `interrupted` and clean (or annotate) its status
        # message. Then drain any terminal ops left pending by failed cleanups.
        await self._reconcile_task_ledger(application)
        # External-wait status messages (#2081): a previous run's message may
        # now be stale (waits finished while down) or missing (run died
        # between register and turn end). Bounded, fail-open.
        reconcile_wait_status = getattr(self, "_reconcile_external_wait_status_on_start", None)
        if callable(reconcile_wait_status):
            await reconcile_wait_status()
        await self._recover_dead_session_notifications(application)
        recover_danso = getattr(self, "_recover_danso_tasks", None)
        if callable(recover_danso):
            await recover_danso(application)

        # Conversation delivery seam for durable async completions (#646
        # slice 2). Inert until a runtime declares durable delivery; wiring
        # it here keeps the handler free of bot handles.
        self._project_chat.set_async_completion_sender(
            build_telegram_sender(application.bot)
        )
        # A finished run-in-background task refreshes the route's ⏳ status
        # line (#2605); the handler only knows routes, never the bot.
        set_refresher = getattr(self._project_chat, "set_wait_status_refresher", None)
        if callable(set_refresher):
            set_refresher(self._refresh_external_wait_status)

        await self._set_bot_commands()
        logger.info("Bot initialization complete")

    async def _recover_dead_session_notifications(self, application: Application) -> None:
        stats = await recover_dead_session_notifications(
            application.bot,
            self._session_manager,
            self._project_chat,
            self._project_chat.conversations_dir,
            max_delivery_attempts_per_scan=3,
            send_timeout=5.0,
            wakeup_defer=self._build_dead_session_wakeup_defer(),
        )
        self._record_recovery_stats(stats)
        if stats.delivered or stats.failed or stats.rejected or stats.deferred_wakeup:
            logger.info(
                "Dead-session recovery: scanned=%d delivered=%d duplicate=%d failed=%d "
                "rejected=%d quarantined=%d quarantine_skipped=%d deferred_wakeup=%d "
                "locked=%d",
                stats.scanned,
                stats.delivered,
                stats.duplicate,
                stats.failed,
                stats.rejected,
                stats.quarantined,
                stats.quarantine_skipped,
                stats.deferred_wakeup,
                stats.skipped_locked,
            )

    def _record_recovery_stats(self, stats: RecoveryStats) -> None:
        """Surface recovery counters in health.json (fail-open)."""
        try:
            if getattr(stats, "quarantined", 0):
                health_reporter.record_transcript_quarantined(stats.quarantined)
            if getattr(stats, "hard_quarantined", 0):
                health_reporter.record_transcript_hard_quarantined(stats.hard_quarantined)
        except Exception as exc:
            logger.debug("Recovery stats health recording failed: %s", type(exc).__name__)

    def _lifecycle_task_ledger(self) -> Optional[TaskLedger]:
        path = ledger_path_for(
            getattr(self._config, "bot_data_dir", None),
            getattr(self._config, "task_ledger_path", None),
        )
        return TaskLedger(path) if path else None

    async def _reconcile_task_ledger(self, application: Application) -> None:
        ledger = self._lifecycle_task_ledger()
        if ledger is None:
            return
        op_kind = "notice" if getattr(self._config, "task_interrupted_notice", True) else "delete"
        interrupted = ledger.reconcile_interrupted(op_kind=op_kind)
        if interrupted:
            logger.info(
                "Task ledger reconciliation: %d task(s) from a previous run marked interrupted",
                interrupted,
            )
        await self._drain_terminal_ops(application.bot, ledger)

    # ccc-side-effect: telegram.terminal_cleanup
    async def _drain_terminal_ops(self, bot: Any, ledger: Optional[TaskLedger] = None) -> None:
        """Retry pending terminal cleanups (the ledger's mini terminal-outbox)."""
        ledger = ledger or self._lifecycle_task_ledger()
        if ledger is None:
            return
        for task_id, op in ledger.pending_terminal_ops():
            chat_id = op.get("chat_id")
            message_id = op.get("message_id")
            if not chat_id or not message_id:
                ledger.resolve_terminal_op(task_id, success=True)
                continue
            try:
                if op.get("kind") == "notice":
                    await bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=message_id,
                        text=INTERRUPTED_NOTICE_TEXT,
                    )
                else:
                    await bot.delete_message(chat_id=chat_id, message_id=message_id)
                ledger.resolve_terminal_op(task_id, success=True)
            except telegram.error.BadRequest:
                # Message already gone / not editable — nothing left to clean.
                ledger.resolve_terminal_op(task_id, success=True)
            except Exception as exc:
                logger.debug(
                    "Terminal op retry failed for task %s (%s/%s): %s",
                    task_id,
                    chat_id,
                    message_id,
                    type(exc).__name__,
                )
                ledger.resolve_terminal_op(task_id, success=False)

    async def _sweep_orphaned_heartbeats(self, application: Application) -> None:
        """Delete heartbeat messages left frozen by a previous killed run."""
        store_path = store_path_for(
            getattr(self._config, "bot_data_dir", None),
            getattr(self._config, "heartbeat_store_path", None),
        )
        if store_path is None:
            return
        leftovers = drain_heartbeats(store_path)
        if not leftovers:
            return
        deleted = 0
        for chat_id, message_id in leftovers:
            try:
                await application.bot.delete_message(chat_id=chat_id, message_id=message_id)
                deleted += 1
            except Exception as exc:
                # Best-effort: message may be >48h old, already gone, or the chat
                # unreachable. Nothing more we can do — it stays as-is.
                logger.debug(
                    "Heartbeat sweep: could not delete %s/%s: %s",
                    chat_id,
                    message_id,
                    type(exc).__name__,
                )
        logger.info(
            "Startup heartbeat sweep: removed %d/%d stale heartbeat message(s)",
            deleted,
            len(leftovers),
        )

    def build(self) -> None:
        """Build the application (no post_init — lifecycle managed manually)."""
        token = self._config.telegram_bot_token
        if not token:
            # Settings already refuses CCC_CHANNEL=telegram without a token
            # (#2411); this keeps a token-less config from ever reaching PTB.
            raise RuntimeError(
                "TELEGRAM_BOT_TOKEN is not configured; the Telegram frontend needs it."
            )
        self.application = (
            self._application_builder_factory()
            .token(token)
            .concurrent_updates(True)
            .get_updates_request(self._build_get_updates_request())
            .request(self._build_default_request())
            .build()
        )
        self._setup_handlers()
        self.application.add_error_handler(self._error_handler)

    # Telegram HTTPX transport timeouts (seconds). The connect/pool defaults
    # were raised from 5s/3s: on a mobile or Tailscale uplink a fresh TLS
    # handshake to api.telegram.org routinely exceeds 3s, which PTB surfaces
    # as ``TimedOut (PoolTimeout)`` from ``Application.initialize()`` and
    # sends the bridge into its retry loop while the network is merely slow,
    # not down. Per-node override: CCC_TELEGRAM_{CONNECT,POOL,READ}_TIMEOUT.
    _DEFAULT_CONNECT_TIMEOUT = 10.0
    _DEFAULT_POOL_TIMEOUT = 10.0
    _DEFAULT_READ_TIMEOUT = 10.0
    _POLLING_READ_TIMEOUT = 35.0  # getUpdates long-poll (timeout=30) + slack
    _WRITE_TIMEOUT = 10.0
    #: Consecutive initialize() failures before the init-retry alert spools.
    _DEFAULT_INIT_FAILURE_ALERT_THRESHOLD = 3

    def _transport_timeout(self, name: str, default: float) -> float:
        """Configured transport timeout, falling back on non-positive/garbage."""
        raw = getattr(self._config, name, None)
        if raw is None:
            return default
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return default
        if not math.isfinite(value) or value <= 0:
            return default
        return value

    def _build_default_request(self) -> BaseRequest:
        """Build default request for all non-getUpdates API calls."""
        proxy_url = (
            os.environ.get("PROXY_URL")
            or os.environ.get("https_proxy")
            or os.environ.get("http_proxy")
        )
        return HTTPXRequest(
            connection_pool_size=8,
            pool_timeout=self._transport_timeout(
                "telegram_pool_timeout", self._DEFAULT_POOL_TIMEOUT
            ),
            read_timeout=self._transport_timeout(
                "telegram_read_timeout", self._DEFAULT_READ_TIMEOUT
            ),
            write_timeout=self._WRITE_TIMEOUT,
            connect_timeout=self._transport_timeout(
                "telegram_connect_timeout", self._DEFAULT_CONNECT_TIMEOUT
            ),
            proxy=proxy_url,
            http_version="1.1",
        )

    def _build_get_updates_request(self) -> BaseRequest:
        """Build dedicated request for getUpdates polling."""
        proxy_url = (
            os.environ.get("PROXY_URL")
            or os.environ.get("https_proxy")
            or os.environ.get("http_proxy")
        )
        return HTTPXRequest(
            connection_pool_size=4,  # Increased from 2 to handle long polling
            pool_timeout=self._transport_timeout(
                "telegram_pool_timeout", self._DEFAULT_POOL_TIMEOUT
            ),
            read_timeout=self._POLLING_READ_TIMEOUT,
            write_timeout=self._WRITE_TIMEOUT,
            connect_timeout=self._transport_timeout(
                "telegram_connect_timeout", self._DEFAULT_CONNECT_TIMEOUT
            ),
            proxy=proxy_url,
            http_version="1.1",
        )

    # Crash/rapid-restart thresholds come from the single shared policy
    # (crash-policy.env via core.crash_policy) so this in-process guard can never
    # silently diverge from the process supervisor in start.sh (#445). Values are
    # unchanged: in-process min-uptime 30s, 5 strikes.
    _MIN_UPTIME = crash_policy.INPROCESS_MIN_UPTIME_SECONDS  # polling exits faster → count as crash
    _MAX_RAPID_CRASHES = crash_policy.MAX_RAPID_CRASHES
    _WORKLOAD_INTERVAL = 10  # seconds between in-flight workload snapshots
    # systemd's canonical unit allows 70 seconds total.  Leave 25 seconds for
    # Application/session cleanup before KillMode=mixed applies the final
    # cgroup SIGKILL, so no provider or Bash tree can escape (#303).
    _SHUTDOWN_DRAIN_SECONDS = 45.0
    _SHUTDOWN_DRAIN_POLL_SECONDS = 0.25
    # Transport-only reconnect policy (issue #411): a transient Telegram
    # NetworkError/TimedOut must not tear down the Application — that would
    # couple the polling transport to in-flight agent turns. Retry the
    # updater alone with bounded exponential backoff before escalating to
    # the full rebuild path.
    _RECONNECT_ATTEMPTS = 5
    _RECONNECT_BASE_DELAY = 1.0  # seconds, doubled per attempt
    _RECONNECT_MAX_DELAY = 30.0
    # Reconnected polling that dies again within _MIN_UPTIME this many times in
    # a row means the transport problem is not transient — escalate to the full
    # rebuild path (which owns the rapid-crash SystemExit accounting).
    _MAX_RAPID_RECONNECT_CYCLES = 3
    # A getUpdates 409 Conflict right after a transport outage is Telegram
    # still holding the long-poll from the half-dead connection, not a second
    # process (#1986): tolerate Conflicts that arrive within this many seconds
    # of the last transient polling error / transport reconnect (PTB keeps
    # retrying getUpdates meanwhile)...
    _CONFLICT_GRACE_AFTER_OUTAGE = 60.0
    # ...and fail closed once they persist this long past the first tolerated
    # one — a genuine duplicate instance keeps producing them.
    _CONFLICT_TOLERANCE_WINDOW = 90.0
    # getUpdates errors that must fail closed instead of being retried forever.
    # PTB's polling loop (network_retry_loop, max_retries=-1) only invokes the
    # error callback and keeps updater.running True, so without an explicit
    # callback a post-start Conflict/Forbidden would never surface anywhere.
    _PERMANENT_POLLING_ERRORS = (
        telegram.error.InvalidToken,
        telegram.error.Conflict,
        telegram.error.Forbidden,
    )
    # Set by _on_polling_error / _polling_task_failure when a permanent
    # getUpdates error surfaces; consumed (and reset to None) by the
    # supervise/reconnect paths.
    _fatal_polling_error: Optional[telegram.error.TelegramError] = None

    def validate_runtime_paths(self) -> None:
        """Validate runtime paths before logging creates artifacts."""
        self._session_manager.validate_storage_path()
        distill_journal = getattr(self, "_distill_journal", None)
        if distill_journal is not None:
            distill_journal.validate_path()

    def run(self) -> None:
        """Run the bot with in-process polling restart capability."""
        settings = self._config
        execution_profile = resolve_execution_profile(
            getattr(settings, "execution_profile", "strict-project"),
            allowed_user_ids=getattr(settings, "allowed_user_ids", []),
            require_allowlist=getattr(settings, "require_allowlist", True),
        )
        bash_policy = effective_bash_policy(
            resolve_bash_policy(getattr(settings, "bash_policy", None)), execution_profile
        )
        logger.info(
            "bridge_execution_policy execution_profile=%s bash_policy=%s host_scope=%s",
            execution_profile,
            bash_policy,
            str(execution_profile == EXECUTION_OWNER_OPERATOR).lower(),
        )
        enforce_access_control(settings)
        self._session_manager.initialize()
        distill_journal = getattr(self, "_distill_journal", None)
        if distill_journal is not None:
            distill_journal.initialize()
        exit_reason = "Bot stopped"
        try:
            health_reporter.initialize_process()
            health_reporter.mark_starting("initializing bot")
            asyncio.run(self._run_async())
        except KeyboardInterrupt:
            exit_reason = "Stopped by signal"
            raise
        except SystemExit as exc:
            if exc.code not in (None, 0):
                exit_reason = str(exc.code)
            raise
        except Exception:
            exit_reason = "Unexpected error in bot run loop"
            logger.exception("Unexpected error in bot run loop")
            raise
        finally:
            health_reporter.mark_unavailable(exit_reason)
            health_reporter.cleanup_runtime_files()

    def _probe_claude_readiness(self) -> tuple[bool, str]:
        cli_path = (
            str(self._config.claude_cli_path) if self._config.claude_cli_path else shutil.which("claude") or ""
        )
        if not cli_path:
            return False, "claude command not found"

        try:
            proc = subprocess.run(
                [cli_path, "auth", "status", "--json"],
                text=True,
                capture_output=True,
                timeout=float(os.getenv("CLAUDE_AUTH_STATUS_TIMEOUT", "15")),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return False, "claude auth status timed out"
        except Exception as exc:
            return False, f"claude auth status failed: {exc}"

        raw = (proc.stdout or "").strip() or (proc.stderr or "").strip()
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            preview = raw.replace("\n", " ")[:200]
            return (
                False,
                f"invalid claude auth response (cli={cli_path}, exit={proc.returncode}): {preview}",
            )

        if data.get("loggedIn") is True:
            return True, ""

        return False, "claude authentication unavailable"

    def _wrapper_child_environment(self) -> dict[str, str]:
        """Probe environment with the config's wrapper-only keys (#1771).

        The probes run the same ccc-piri / ccc-codex wrapper as live turns, so
        they must see the same wrapper settings or health reports a false
        degraded (or a false healthy) state.
        """

        from telegram_bot.utils.wrapper_environment import with_wrapper_environment

        return with_wrapper_environment(os.environ, self._config)

    def _probe_codex_readiness(self) -> tuple[bool, str]:
        configured_path = str(getattr(self._config, "codex_cli_path", "codex")).strip()
        cli_path = shutil.which(configured_path) or ""
        if not cli_path:
            return False, "codex command not found"

        try:
            proc = subprocess.run(
                [cli_path, "login", "status"],
                text=True,
                capture_output=True,
                timeout=float(os.getenv("CODEX_AUTH_STATUS_TIMEOUT", "15")),
                check=False,
                env=self._wrapper_child_environment(),
            )
        except subprocess.TimeoutExpired:
            return False, "codex login status timed out"
        except Exception as exc:
            return False, f"codex login status failed: {exc}"

        if proc.returncode == 0:
            return True, ""
        return False, "codex authentication unavailable"

    def _probe_piri_readiness(self) -> tuple[bool, str]:
        configured_path = str(getattr(self._config, "piri_cli_path", "piri")).strip()
        cli_path = shutil.which(configured_path) or ""
        if not cli_path:
            return False, "piri command not found"

        try:
            proc = subprocess.run(
                [cli_path, "--version"],
                text=True,
                capture_output=True,
                timeout=float(os.getenv("PIRI_VERSION_TIMEOUT", "15")),
                check=False,
                env=self._wrapper_child_environment(),
            )
        except subprocess.TimeoutExpired:
            return False, "piri version check timed out"
        except Exception as exc:
            return False, f"piri version check failed: {exc}"

        if proc.returncode != 0:
            return False, "piri command unavailable"
        return self._probe_piri_model_readiness(cli_path)

    def _probe_piri_model_readiness(self, cli_path: str) -> tuple[bool, str]:
        """Verify the configured Piri identity exposes at least one model."""

        from telegram_bot.core.piri_runtime import PiriRuntime

        async def probe() -> int:
            runtime = PiriRuntime(
                executable=cli_path,
                process_environment=self._wrapper_child_environment(),
                model_catalog_directory=str(
                    getattr(self._config, "project_root", os.getcwd())
                ),
            )
            try:
                models = await asyncio.wait_for(
                    runtime.list_models(),
                    timeout=float(os.getenv("PIRI_RPC_READINESS_TIMEOUT", "15")),
                )
                return len(models)
            finally:
                await runtime.close()

        try:
            model_count = asyncio.run(probe())
        except Exception:
            return False, "piri RPC model discovery failed"
        if model_count < 1:
            return False, "piri has no available authenticated models"
        return True, ""

    def _probe_agent_readiness(self) -> tuple[bool, str]:
        provider = str(getattr(self._config, "agent_provider", "claude")).lower()
        if provider == "grok":
            return False, "Grok requires its fixed-owner frontend and authenticated readiness gate"
        if provider == "danso":
            from telegram_bot.core.danso_runtime import probe_danso_readiness
            from telegram_bot.utils.config import Settings

            # The port is the mixin's narrow view; the object is the bot's Settings.
            return probe_danso_readiness(cast(Settings, self._config))
        from telegram_bot.utils.provider_requirements import provider_environment_problem

        # #1771: name the missing key instead of the generic "piri command
        # unavailable", checked against the same env the probes/children get
        # (process env + #2065 wrapper keys). CLI resolution is deterministic,
        # so it gates the probe; Claude auth has non-env sources this check
        # cannot see, so `claude auth status` stays authoritative there and the
        # names are only appended to its failure.
        problem = provider_environment_problem(
            self._config, self._wrapper_child_environment()
        )
        if problem and provider in {"codex", "piri"}:
            return False, problem
        if provider == "codex":
            return self._probe_codex_readiness()
        if provider == "piri":
            return self._probe_piri_readiness()
        ready, reason = self._probe_claude_readiness()
        if not ready and problem:
            reason = f"{reason} ({problem})"
        return ready, reason

    async def _run_async(self) -> None:  # noqa: C901 -- #348 baseline hotspot
        """Async entry: manage Application lifecycle and polling restart loop."""
        # Isolate child claude/bash/pytest process trees into their own session so a
        # SIGTERM/SIGINT from work the bot itself launched cannot propagate back and
        # stop the bot (see core/session_isolation.py).
        apply_subprocess_session_isolation()
        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()
        self._shutdown_drain_task: asyncio.Task[None] | None = None

        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(
                sig, self._request_shutdown_drain, stop_event, sig
            )

        rapid_crash_count = 0
        # Consecutive Application.initialize() failures (transient network
        # errors). A streak reaching the alert threshold is announced via the
        # channel-neutral push spool, then re-announced in stages while it
        # lasts (#2086: 10 min, 1 h, then every 6 h after the outage began);
        # the streak resets on success.
        init_failures = 0
        init_failure_started: Optional[float] = None
        init_alerted = False
        init_alert_stage = 0
        init_failure_cause: Optional[tuple[str, str]] = None

        while not stop_event.is_set():
            if not self.application:
                self.build()

            logger.info("Starting...")
            start_time = self._clock.time()
            health_reporter.mark_starting("initializing telegram polling")

            try:
                await cast(Application, self.application).initialize()
            except telegram.error.InvalidToken:
                message = (
                    "Invalid Telegram Bot Token. "
                    "Please check TELEGRAM_BOT_TOKEN in your .env file.\n"
                    "   Get a valid token from @BotFather on Telegram."
                )
                health_reporter.record_telegram_error(message, consecutive_failures=1)
                self._record_transport_teardown("invalid telegram token")
                raise SystemExit(message)
            except telegram.error.Conflict:
                message = (
                    "Another bot instance is already running with the same token.\n"
                    "   Use --stop to stop it first, or check for duplicate processes."
                )
                health_reporter.record_telegram_error(message, consecutive_failures=1)
                self._record_transport_teardown("telegram getUpdates conflict")
                raise SystemExit(message)
            except telegram.error.NetworkError as e:
                # TimedOut (PTB's wrapping of httpx PoolTimeout) and every other
                # NetworkError are transient: force-clean the leaked pool and
                # retry. The streak is counted so a node stuck in this loop is
                # announced out-of-band instead of going silent.
                init_failures += 1
                if init_failure_started is None:
                    init_failure_started = start_time
                init_failure_cause = classify_network_failure(e)
                if isinstance(e, telegram.error.TimedOut):
                    health_reporter.record_telegram_error(
                        f"telegram timeout error: {e}",
                        consecutive_failures=init_failures,
                    )
                    logger.warning(
                        "TimedOut error during initialization (likely PoolTimeout): "
                        "%s, retrying... (attempt %d)",
                        e,
                        init_failures,
                    )
                else:
                    health_reporter.record_telegram_error(
                        f"telegram startup error: {e}",
                        consecutive_failures=init_failures,
                    )
                    logger.warning(
                        "Network error during initialization: %s, retrying... (attempt %d)",
                        e,
                        init_failures,
                    )
                elapsed = self._clock.time() - init_failure_started
                if not init_alerted and self._init_failure_alert_due(init_failures):
                    init_alerted = True
                    # A first alert that only fires after a reminder offset
                    # (very slow attempts) must not be chased by an
                    # immediate reminder for the same moment.
                    init_alert_stage = outage_realert_due_stage(elapsed)
                    self._spool_init_retry_alert(
                        init_retry_loop_alert(
                            init_failures, elapsed, cause=init_failure_cause
                        )
                    )
                elif init_alerted:
                    stage = outage_realert_stage(elapsed, init_alert_stage)
                    if stage is not None:
                        init_alert_stage = stage
                        self._spool_init_retry_alert(
                            init_retry_loop_alert(
                                init_failures,
                                elapsed,
                                cause=init_failure_cause,
                                stage=stage,
                            )
                        )
                # Force cleanup to release leaked connections from pool
                await self._graceful_shutdown(force=True)
                await asyncio.sleep(5)
                continue

            if init_alerted and init_failure_started is not None:
                self._spool_init_retry_alert(
                    init_retry_recovered_alert(
                        init_failures,
                        self._clock.time() - init_failure_started,
                        cause=init_failure_cause,
                    )
                )
            if init_failures:
                # Recovered from an outage: the first getUpdates may still
                # collide with Telegram's stale long-poll (#1986).
                self._last_transport_reconnect_at = self._clock.time()
            init_failures = 0
            init_failure_started = None
            init_alerted = False
            init_alert_stage = 0
            init_failure_cause = None

            await self._on_ready(cast(Application, self.application))

            watchdog_task = None
            push_task = None
            reaper_task = None
            workload_task = None
            dead_session_recovery_task = None
            external_wait_task = None
            continuation_task = None
            webhook_nudge_server = None
            distill_snapshot_task = None
            distill_extraction_task = None
            distill_local_sink_task = None
            distill_wiki_sink_task = None
            skill_candidate_collector_task = None
            health_alerts_task = None
            session_resource_guard_task = None
            restart_receipt_task = None
            turn_age_task = None
            turn_stall_task = None
            try:
                await cast(Application, self.application).start()
                await cast(Updater, cast(Application, self.application).updater).start_polling(
                    allowed_updates=Update.ALL_TYPES,
                    # Drop the backlog only on the process's very first polling
                    # start (deliberate stale-flood protection at boot). In-process
                    # restarts must NOT drop updates: messages sent during a
                    # transport outage would be silently lost. The 20-minute
                    # stale-message guard in _check_access still bounds backlogs.
                    drop_pending_updates=self._consume_initial_polling_start(),
                    error_callback=self._on_polling_error,
                )

                logger.info("Bot is running")
                health_reporter.record_telegram_ok()
                agent_ready, agent_reason = await asyncio.to_thread(
                    self._probe_agent_readiness
                )
                if agent_ready:
                    health_reporter.record_agent_ok()
                else:
                    health_reporter.record_agent_error(agent_reason)

                watchdog_task = asyncio.create_task(self._polling_watchdog(stop_event))
                push_task = asyncio.create_task(
                    self._push_notifier.run(cast(Application, self.application), stop_event)
                )
                reaper_task = asyncio.create_task(run_periodic_reaper(), name="orphan-reaper")
                turn_age_watchdog = self._build_turn_age_watchdog()
                turn_age_task = (
                    asyncio.create_task(
                        turn_age_watchdog.run(stop_event),
                        name="turn-age-watchdog",
                    )
                    if turn_age_watchdog is not None
                    else None
                )
                turn_stall_probe = self._build_turn_stall_probe()
                turn_stall_task = (
                    asyncio.create_task(
                        turn_stall_probe.run(stop_event),
                        name="turn-stall-probe",
                    )
                    if turn_stall_probe is not None
                    else None
                )
                workload_task = asyncio.create_task(
                    self._workload_reporter(stop_event), name="workload-reporter"
                )
                dead_session_recovery_task = asyncio.create_task(
                    self._periodic_dead_session_recovery(stop_event),
                    name="dead-session-recovery",
                )
                external_wait_monitor = self._build_external_wait_monitor()
                external_wait_task = (
                    asyncio.create_task(
                        external_wait_monitor.run(stop_event),
                        name="external-wait-monitor",
                    )
                    if external_wait_monitor is not None
                    else None
                )
                continuation_monitor = self._build_continuation_monitor()
                continuation_task = (
                    asyncio.create_task(
                        continuation_monitor.run(stop_event),
                        name="continuation-monitor",
                    )
                    if continuation_monitor is not None
                    else None
                )
                webhook_nudge_server = self._build_webhook_nudge_server()
                if webhook_nudge_server is not None:
                    # Bind failures log and degrade to polling; never fatal.
                    await webhook_nudge_server.start()
                health_alerts_task = asyncio.create_task(
                    self._health_alerts_probe(stop_event), name="health-alerts"
                )
                if getattr(self._config, "session_guard_enabled", False):
                    session_resource_guard_task = asyncio.create_task(
                        self._session_resource_guard(stop_event),
                        name="session-resource-guard",
                    )
                if getattr(self._config, "restart_handoff", "off") == "systemd":
                    restart_receipt_task = asyncio.create_task(
                        self._restart_receipt_loop(stop_event), name="restart-receipt"
                    )
                distill_extraction_task = None
                if (
                    self._distill_snapshot_worker is not None
                    and self._distill_journal is not None
                ):
                    distill_snapshot_task = asyncio.create_task(
                        self._distill_snapshot_loop(stop_event),
                        name="distill-snapshot",
                    )
                if (
                    self._distill_extraction_worker is not None
                    and self._distill_journal is not None
                ):
                    distill_extraction_task = asyncio.create_task(
                        self._distill_extraction_loop(stop_event),
                        name="distill-extraction",
                    )
                distill_local_sink_task = None
                if (
                    self._distill_local_sink_worker is not None
                    and self._distill_journal is not None
                ):
                    distill_local_sink_task = asyncio.create_task(
                        self._distill_local_sink_loop(stop_event),
                        name="distill-local-sink",
                    )
                distill_wiki_sink_task = None
                if (
                    self._distill_wiki_sink_worker is not None
                    and self._distill_journal is not None
                ):
                    distill_wiki_sink_task = asyncio.create_task(
                        self._distill_wiki_sink_loop(stop_event),
                        name="distill-wiki-sink",
                    )
                if (
                    self._skill_candidate_collector_worker is not None
                    and self._distill_journal is not None
                ):
                    skill_candidate_collector_task = asyncio.create_task(
                        self._skill_candidate_collector_loop(stop_event),
                        name="skill-candidate-collector",
                    )

                await self._supervise_polling(stop_event)

            except _PollingRestart:
                health_reporter.mark_starting("restarting polling after connection loss")
                uptime = self._clock.time() - start_time
                if uptime < self._MIN_UPTIME:
                    rapid_crash_count += 1
                    if rapid_crash_count >= self._MAX_RAPID_CRASHES:
                        # Deliberate escalation to layer 2 (#445): this non-zero
                        # SystemExit ends the process, and start.sh's supervisor
                        # counts that as exactly ONE process crash against its own
                        # CCC_PROCESS_CRASH_WINDOW_SECONDS/CCC_MAX_RAPID_CRASHES
                        # budget. The in-process layer absorbs transient churn;
                        # the supervisor bounds the process lifetime.
                        raise SystemExit(
                            f"Polling restarted {self._MAX_RAPID_CRASHES} times within "
                            f"{self._MIN_UPTIME}s each. Giving up."
                        )
                    logger.warning(
                        "Polling restart after only %.1fs (crash %d/%d)",
                        uptime,
                        rapid_crash_count,
                        self._MAX_RAPID_CRASHES,
                    )
                else:
                    rapid_crash_count = 0

                logger.warning("Polling restart triggered, restarting...")
                continue
            except telegram.error.TimedOut as e:
                # PoolTimeout is converted to TimedOut, need force cleanup
                health_reporter.record_telegram_error(
                    f"telegram timeout error: {e}",
                    consecutive_failures=1,
                )
                logger.warning("TimedOut error during runtime (likely PoolTimeout): %s", e)
                # Force cleanup to release leaked connections from pool
                await self._graceful_shutdown(force=True)
                continue
            except telegram.error.NetworkError as e:
                health_reporter.record_telegram_error(
                    f"telegram runtime error: {e}",
                    consecutive_failures=1,
                )
                logger.warning("Network error during startup: %s", e)
                # Force cleanup to release leaked connections from pool
                await self._graceful_shutdown(force=True)
                continue
            except telegram.error.Conflict:
                # Surfaced by _on_polling_error via the supervisor: another
                # instance started polling the same token after we did.
                message = (
                    "Another bot instance is already running with the same token.\n"
                    "   Use --stop to stop it first, or check for duplicate processes."
                )
                health_reporter.record_telegram_error(message, consecutive_failures=1)
                self._record_transport_teardown("telegram getUpdates conflict")
                raise SystemExit(message)
            except telegram.error.InvalidToken:
                message = (
                    "Invalid Telegram Bot Token. "
                    "Please check TELEGRAM_BOT_TOKEN in your .env file.\n"
                    "   Get a valid token from @BotFather on Telegram."
                )
                health_reporter.record_telegram_error(message, consecutive_failures=1)
                self._record_transport_teardown("invalid telegram token")
                raise SystemExit(message)
            except telegram.error.Forbidden as e:
                message = (
                    f"Bot token was revoked or bot is blocked: {e}\n"
                    "   Create a new token via @BotFather on Telegram."
                )
                health_reporter.record_telegram_error(message, consecutive_failures=1)
                self._record_transport_teardown("telegram token revoked or bot blocked")
                raise SystemExit(message)
            finally:
                for _task in (
                    watchdog_task,
                    push_task,
                    reaper_task,
                    workload_task,
                    dead_session_recovery_task,
                    external_wait_task,
                    continuation_task,
                    health_alerts_task,
                    session_resource_guard_task,
                    restart_receipt_task,
                    turn_age_task,
                    turn_stall_task,
                    distill_snapshot_task,
                    distill_extraction_task,
                    distill_local_sink_task,
                    distill_wiki_sink_task,
                    skill_candidate_collector_task,
                ):
                    if _task and not _task.done():
                        _task.cancel()
                        try:
                            await _task
                        except (asyncio.CancelledError, _PollingRestart):
                            pass
                if webhook_nudge_server is not None:
                    await webhook_nudge_server.close()
                await self._graceful_shutdown()
                if stop_event.is_set():
                    await self._enqueue_shutdown_distills()
                    close_project_chat = getattr(self._project_chat, "close", None)
                    if close_project_chat is not None:
                        await close_project_chat()

        logger.info("Bot stopped")

    def _consume_initial_polling_start(self) -> bool:
        """True exactly once per process: only the first start drops the backlog."""
        first = not getattr(self, "_polling_started_once", False)
        self._polling_started_once = True
        return first

    def _on_polling_error(self, exc: telegram.error.TelegramError) -> None:
        """Synchronous getUpdates error callback for PTB's polling retry loop.

        PTB (22.x) retries polling errors indefinitely in a background task and
        keeps ``updater.running`` True; its default callback only logs. A
        permanent ``Conflict``/``Forbidden`` raised *after* polling started would
        therefore never reach the fail-closed handlers in ``_run_async``. Flag
        permanent errors for the polling supervisor to fail closed; transient
        errors only mark telegram health degraded (PTB already logs and retries
        them, and the watchdog escalates prolonged outages).

        Must never raise: PTB aborts the retry loop when the callback raises.
        """
        try:
            if isinstance(exc, self._PERMANENT_POLLING_ERRORS):
                if isinstance(exc, telegram.error.Conflict) and self._tolerate_post_outage_conflict(exc):
                    return
                self._fatal_polling_error = exc
                health_reporter.record_telegram_error(
                    f"permanent polling failure: {exc}", consecutive_failures=1
                )
                logger.error(
                    "Permanent polling failure (%s): %s — failing closed",
                    type(exc).__name__,
                    exc,
                )
            else:
                self._last_transient_polling_error_at = self._clock.time()
                health_reporter.record_telegram_error(str(exc))
        except Exception:
            logger.exception("Polling error callback failed")

    def _tolerate_post_outage_conflict(self, exc: telegram.error.Conflict) -> bool:
        """True when a getUpdates Conflict should be retried instead of failing closed.

        After a transport outage the reconnect issues a fresh getUpdates while
        Telegram still holds the long-poll from the half-dead connection and
        answers 409 until it expires (#1986: every Conflict exit on a Termux
        node followed an "API unreachable" window, with one bot process). Such
        a Conflict arrives within ``_CONFLICT_GRACE_AFTER_OUTAGE`` of a
        transient polling error or a transport reconnect, and PTB's retry loop
        clears it on its own once the stale long-poll expires. A genuine
        duplicate instance keeps producing Conflicts, so once they persist past
        ``_CONFLICT_TOLERANCE_WINDOW`` the caller falls through to the
        fail-closed path. A Conflict with no preceding outage signal (cold
        start, real duplicate) is never tolerated.
        """
        now = self._clock.time()
        signals = (
            getattr(self, "_last_transient_polling_error_at", None),
            getattr(self, "_last_transport_reconnect_at", None),
        )
        outage_at = max((t for t in signals if t is not None), default=None)
        since = getattr(self, "_conflict_tolerated_since", None)
        if since is not None and now - since <= self._CONFLICT_TOLERANCE_WINDOW:
            pass  # inside the current tolerated episode
        elif (
            outage_at is not None
            and now - outage_at <= self._CONFLICT_GRACE_AFTER_OUTAGE
            and (since is None or outage_at > since)
        ):
            self._conflict_tolerated_since = since = now  # new episode
        else:
            return False
        health_reporter.record_telegram_error(f"transient polling conflict after outage: {exc}")
        logger.warning(
            "getUpdates Conflict %.0fs after a transport outage — treating it as "
            "Telegram's stale long-poll rather than a duplicate instance; PTB keeps "
            "retrying, failing closed if it persists past %.0fs (#1986)",
            now - (outage_at if outage_at is not None else since),
            self._CONFLICT_TOLERANCE_WINDOW,
        )
        return True

    async def _supervise_polling(self, stop_event: asyncio.Event) -> None:
        """Wait for polling exit; recover transient exits transport-only.

        A stopped updater (watchdog-triggered or an unexpected polling exit)
        first gets a bounded transport-only reconnect that preserves the
        Application, its bot request pools, and every in-flight agent turn.
        ``_PollingRestart`` escalates to the caller's full teardown/rebuild
        path when the reconnect fails outright, or when reconnected polling
        keeps dying within ``_MIN_UPTIME`` — a hot reconnect loop would
        otherwise bypass the rapid-crash accounting entirely.
        """
        rapid_cycles = 0
        while True:
            entered_at = self._clock.time()
            try:
                await self._wait_for_polling_exit(stop_event)
                return
            except _PollingRestart:
                if stop_event.is_set():
                    return
                fatal = getattr(self, "_fatal_polling_error", None)
                if fatal is not None:
                    # A permanent getUpdates failure (Conflict/Forbidden/token)
                    # must not be "reconnected around": surface the original
                    # error so _run_async's fail-closed handlers terminate with
                    # explicit attribution.
                    self._fatal_polling_error = None
                    raise fatal
                if self._clock.time() - entered_at < self._MIN_UPTIME:
                    rapid_cycles += 1
                    if rapid_cycles >= self._MAX_RAPID_RECONNECT_CYCLES:
                        logger.warning(
                            "Polling died %d times within %ds of reconnecting; "
                            "escalating to full application rebuild",
                            rapid_cycles,
                            self._MIN_UPTIME,
                        )
                        raise
                else:
                    rapid_cycles = 0
                if not await self._reconnect_polling(stop_event):
                    raise

    async def _reconnect_polling(self, stop_event: asyncio.Event) -> bool:
        """Bounded transport-only polling reconnect (issue #411).

        Restarts only the Telegram updater with exponential backoff. The
        Application object — and with it the bot request pools, handler state,
        conversation FIFO, and in-flight agent turns — is left untouched, so a
        turn that finishes mid-outage still delivers through the surviving bot
        once polling is back. Never drops pending updates. Returns True when
        polling is running again; False after ``_RECONNECT_ATTEMPTS`` failures
        or when a stop was requested.
        """
        app = self.application
        updater = getattr(app, "updater", None) if app else None
        if updater is None:
            return False
        health_reporter.mark_starting("reconnecting telegram polling")
        for attempt in range(1, self._RECONNECT_ATTEMPTS + 1):
            if stop_event.is_set():
                return False
            try:
                if updater.running:
                    await asyncio.wait_for(updater.stop(), timeout=15)
                await updater.start_polling(
                    allowed_updates=Update.ALL_TYPES,
                    drop_pending_updates=False,
                    error_callback=self._on_polling_error,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                health_reporter.record_telegram_error(f"polling reconnect failed: {exc}")
                if attempt >= self._RECONNECT_ATTEMPTS:
                    break
                delay = min(
                    self._RECONNECT_BASE_DELAY * (2 ** (attempt - 1)),
                    self._RECONNECT_MAX_DELAY,
                )
                logger.warning(
                    "Polling reconnect attempt %d/%d failed (%s), retrying in %.1fs",
                    attempt,
                    self._RECONNECT_ATTEMPTS,
                    type(exc).__name__,
                    delay,
                )
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                    return False  # stop requested during backoff
                except asyncio.TimeoutError:
                    continue
            else:
                self._last_transport_reconnect_at = self._clock.time()
                health_reporter.record_transport_reconnect()
                health_reporter.record_telegram_ok()
                logger.info(
                    "Polling transport reconnected (attempt %d/%d) — "
                    "in-flight agent turns preserved",
                    attempt,
                    self._RECONNECT_ATTEMPTS,
                )
                return True
        logger.warning(
            "Transport-only reconnect failed after %d attempt(s); "
            "escalating to full application rebuild",
            self._RECONNECT_ATTEMPTS,
        )
        return False

    def _init_failure_alert_due(self, failures: int) -> bool:
        """True once the initialize() streak reaches CCC_ALERT_INIT_FAILURES (0 = off)."""
        raw = getattr(
            self._config,
            "alert_init_failure_threshold",
            self._DEFAULT_INIT_FAILURE_ALERT_THRESHOLD,
        )
        try:
            threshold = int(raw)
        except (TypeError, ValueError):
            threshold = self._DEFAULT_INIT_FAILURE_ALERT_THRESHOLD
        return threshold > 0 and failures >= threshold

    def _spool_init_retry_alert(self, alert: Any) -> None:
        """Queue an init-retry alert on the channel-neutral push spool (fail-open).

        Unlike the periodic health probe this deliberately does NOT gate on this
        process's own ``push_enabled``: the condition being reported is that
        Telegram is unreachable, so delivery must come from whichever notifier
        drains the spool — on a node also running the Matrix frontend that is
        the Matrix spool notifier (core/matrix/bot.py), i.e. a genuinely
        out-of-band channel. With no consumer the record simply waits in the
        spool. Per outage episode: one first alert, staged reminders while it
        lasts (``health_alerts.outage_realert_stage``: 10 min, 1 h, then every
        6 h after the outage began — each with its own dedup key), and one
        recovery notice. Every record names the failure kind (#2086).
        """
        logger.error("Health alert [%s]: %s", alert.code, alert.message)
        try:
            notifier = self._push_notifier
            spool_dir = getattr(notifier, "write_spool_dir", None) or notifier.spool_dir
        except AttributeError:
            return
        try:
            write_alert_spool(FilePath(spool_dir), alert)
        except Exception as exc:  # alerting must never break the retry loop
            logger.debug("Init-retry alert spool failed: %s", type(exc).__name__)

    def _record_transport_teardown(self, reason: str) -> None:
        """Attribute in-flight requests terminated by a transport-caused exit.

        Permanent Telegram failures (revoked token, getUpdates conflict) keep
        their fail-closed SystemExit, but the requests they take down must be
        visible: count them in ``health.transport.cancelled_by_transport`` so a
        silent-cancellation regression shows up in monitoring. The task ledger's
        startup reconciliation still marks each record ``interrupted`` and posts
        the owner-facing retry notice.
        """
        try:
            now = asyncio.get_running_loop().time()
            count, _ = self._project_chat.workload_snapshot(now)
        except Exception:
            return
        if count > 0:
            health_reporter.record_cancelled_by_transport(count)
            logger.warning(
                "Permanent transport failure terminates %d in-flight request(s): %s",
                count,
                reason,
            )

    async def _polling_watchdog(self, stop_event: asyncio.Event) -> None:
        """Monitor Telegram API reachability; restart polling if hung."""
        consecutive_failures = 0

        while not stop_event.is_set():
            await asyncio.sleep(self._WATCHDOG_INTERVAL)

            updater = self.application.updater if self.application else None
            if not self.application or not updater or not updater.running:
                continue

            try:
                await asyncio.wait_for(self.application.bot.get_me(), timeout=10)
                if consecutive_failures > 0:
                    logger.info(
                        "Telegram API reachable again after %d failure(s)",
                        consecutive_failures,
                    )
                consecutive_failures = 0
                health_reporter.record_telegram_ok()
            except Exception as e:
                consecutive_failures += 1
                total_down = consecutive_failures * self._WATCHDOG_INTERVAL
                health_reporter.record_telegram_error(
                    str(e), consecutive_failures=consecutive_failures
                )
                logger.warning("Telegram API unreachable (%ds): %s", total_down, e)

                if total_down >= self._NETWORK_FAILURE_THRESHOLD:
                    logger.warning(
                        "Network down for %ds, restarting polling...",
                        total_down,
                    )
                    try:
                        await asyncio.wait_for(updater.stop(), timeout=15)
                    except asyncio.TimeoutError:
                        logger.error("updater.stop() timed out, forcing process exit")
                        os._exit(1)
                    # The stopped updater makes _supervise_polling run the
                    # transport-only reconnect. Stay alive instead of raising:
                    # after a transport-only reconnect no full rebuild recreates
                    # this task, so dying here would leave polling unmonitored
                    # (issue #411).
                    consecutive_failures = 0

    async def _periodic_dead_session_recovery(self, stop_event: asyncio.Event) -> None:
        if not self.application:
            return
        await run_periodic_dead_session_recovery(
            self.application.bot,
            self._session_manager,
            self._project_chat,
            self._project_chat.conversations_dir,
            stop_event,
            on_stats=self._record_recovery_stats,
            wakeup_tick=self._build_dead_session_wakeup_tick(),
            wakeup_defer=self._build_dead_session_wakeup_defer(),
        )

    def _build_webhook_nudge_server(self) -> Optional[WebhookNudgeServer]:
        """GitHub webhook nudge listener for external waits (#1222); None when off.

        A verified delivery only pulls matching waits' next poll forward; the
        monitor still reads GitHub through its authenticated transport, so a
        forged or lost delivery can neither invent nor suppress a terminal
        state. Off by default; enabling without an HMAC secret refuses to
        start the listener (fail-closed) while the bridge boots normally.
        """
        data_dir = getattr(self._config, "bot_data_dir", None) or (
            FilePath(self._config.project_root) / ".telegram_bot"
        )
        home = FilePath(data_dir) / "external-wait"
        return build_webhook_nudge_server(
            lambda: ExternalWaitRegistry(external_wait_registry_path(home))
        )

    def _build_external_wait_monitor(self) -> Optional[ExternalWaitMonitor]:
        """GitHub CI watch loop for durable external waits (#740); None when off.

        Notifications go straight to the owning conversation; the optional
        continuation is a bridge-owned turn with an explicit external_event
        origin (never user-authored), metered as continuation spend (#3319).
        """
        if not ExternalWaitMonitor.env_flag("CCC_EXTERNAL_WAIT_ENABLED", default=True):
            logger.info("External-wait monitor disabled (CCC_EXTERNAL_WAIT_ENABLED=0)")
            return None

        application = cast(Application, self.application)

        data_dir = getattr(self._config, "bot_data_dir", None) or (
            FilePath(self._config.project_root) / ".telegram_bot"
        )
        home = FilePath(data_dir) / "external-wait"
        registry = ExternalWaitRegistry(external_wait_registry_path(home))

        async def notify(chat_id: int, text: str) -> bool:
            delivered, _reason = await self._send_external_chunked(chat_id, text)
            return delivered

        async def resume(record: dict[str, Any], prompt: str) -> bool:
            # Bind the continuation to the conversation's canonical session, the
            # way the user-message path does (bot.py passes session_id from the
            # session manager). Omitting it ran the resume under a detached
            # project-chat session, and #740's own session guard then discarded
            # anything that turn promised: a wait registered inside a resumed
            # turn recorded the detached id, so its wake was skipped as "session
            # moved on" and the ledger still marked the wake done. Chained CI
            # waits were therefore dropped structurally, not occasionally
            # (2026-07-30, PR #813 sat green and approved for ~3h).
            # #2075: key the lookup by (user_id, chat_id) like an ordinary turn;
            # get_session(user_id) is the DM row, so a group wait used to
            # continue the owner's DM context inside the room.
            session_id = record.get("session_id")
            try:
                current = await self._session_manager.get_session(
                    self._conversation_key(int(record["user_id"]), int(record["chat_id"]))
                )
                session_id = (current or {}).get("session_id") or session_id
            except Exception:
                logger.warning(
                    "External-wait resume session lookup failed; using registered id: wait=%s",
                    record.get("wait_id"),
                )
            try:
                response = await self._project_chat.process_message(
                    prompt,
                    int(record["user_id"]),
                    int(record["chat_id"]),
                    session_id=session_id,
                    notification_bot=application.bot,
                    interim_message_callback=self._make_interim_send_callback(
                        int(record["chat_id"])
                    ),
                    usage_mode=MODE_CONTINUATION,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "External-wait resume turn failed: wait=%s", record.get("wait_id")
                )
                return False
            # #1921: this turn skips _save_session_id; record the route it ran
            # under so cross-surface session reuse is visible to nunchi.
            await record_bridge_started_turn(
                self._config,
                user_id=int(record["user_id"]),
                chat_id=int(record["chat_id"]),
                response=response,
            )
            content = str(getattr(response, "content", "") or "")
            # A successful interim-only turn already reached the conversation.
            # Do not mark it failed or resend its completed message.
            if (getattr(response, "success", False)
                    and getattr(response, "streamed", False) and not content.strip()):
                await self._refresh_external_wait_status(
                    int(record["user_id"]), int(record["chat_id"])
                )
                return True
            if getattr(response, "success", False) and content.strip():
                delivered, reason = await self._send_external_chunked(
                    int(record["chat_id"]), content
                )
                if not delivered:
                    registry.mark_delivery_failed(
                        str(record.get("wait_id") or ""), reason or "unknown"
                    )
                    logger.warning(
                        "External-wait resume delivery failed after retry: "
                        "wait=%s reason=%s",
                        record.get("wait_id"),
                        reason,
                    )
                    return False
                # The continuation may have registered a follow-up wait
                # (chained CI); refresh the route status after its reply.
                await self._refresh_external_wait_status(
                    int(record["user_id"]), int(record["chat_id"])
                )
                return True
            return False

        async def session_lookup(user_id: int, chat_id: int) -> Optional[str]:
            try:
                session = await self._session_manager.get_session(
                    self._conversation_key(user_id, chat_id)
                )
                return (session or {}).get("session_id")
            except Exception:
                return None

        # Terminal transitions refresh the route's status message (#2081);
        # None when the status mixin is not composed or the flag is off.
        syncer_factory = getattr(self, "_external_wait_status_syncer", None)
        status_syncer = syncer_factory() if callable(syncer_factory) else None

        return ExternalWaitMonitor(
            registry,
            transport=GhCliTransport(),
            notifier=notify,
            resumer=resume,
            session_lookup=session_lookup,
            status_syncer=status_syncer,
            resume_enabled=ExternalWaitMonitor.env_flag(
                "CCC_EXTERNAL_WAIT_RESUME", default=True
            ),
            resume_daily_cap=ExternalWaitMonitor.env_int(
                "CCC_EXTERNAL_WAIT_RESUME_DAILY_CAP", default=DEFAULT_RESUME_DAILY_CAP
            ),
        )

    async def _refresh_external_wait_status(self, user_id: int, chat_id: int) -> None:
        """Refresh the route's wait status message when the mixin is composed (#2081).

        The composed bot carries ``BotWaitStatusMixin``; lifecycle-only test
        doubles do not, so this is a no-op there. The sync itself is fail-open.
        """
        sync_status = getattr(self, "_sync_external_wait_status", None)
        if callable(sync_status):
            await sync_status(int(user_id), int(chat_id))

    async def _send_external_chunked(self, chat_id: int, text: str) -> tuple[bool, Optional[str]]:
        """One logical send through the shared chunked path, retried once.

        Raw ``bot.send_message`` drops an oversized or unparsable message
        wholesale (#1109); the shared delivery path splits to the bubble
        limit and falls back to plain text per chunk. Returns ``(delivered,
        failure-reason)`` so the caller can journal a final failure.
        """
        application = cast(Application, self.application)

        async def _once() -> tuple[bool, Optional[str]]:
            try:
                await self._deliver_markdown(
                    text,
                    lambda t, pm=None, ents=None: application.bot.send_message(
                        chat_id=chat_id, text=t, parse_mode=pm, entities=ents
                    ),
                )
                return True, None
            except Exception as exc:
                logger.warning(
                    "External chunked send attempt failed: %s", type(exc).__name__
                )
                return False, type(exc).__name__

        delivered, _reason = await _once()
        if delivered:
            return True, None
        return await _once()

    def _build_continuation_monitor(self) -> Optional[ContinuationMonitor]:
        """Yield-and-continue loop for registered next bundles (#1113); None only

        when explicitly opted out via CCC_CONTINUATION_ENABLED=0 (on by default

        since the 2026-09-15 fleet rollout).

        The agent registers the next work bundle and ends its turn; this loop
        starts it as a fresh bridge-owned turn with an explicit external_event
        origin (never user-authored), metered as continuation spend (#3319) —
        the marathon continues as a baton pass, and the result is delivered
        through the shared chunked path.
        """
        if not ExternalWaitMonitor.env_flag("CCC_CONTINUATION_ENABLED", default=True):
            logger.info(
                "Continuation monitor disabled (CCC_CONTINUATION_ENABLED opt-out)"
            )
            return None

        application = cast(Application, self.application)
        data_dir = getattr(self._config, "bot_data_dir", None) or (
            FilePath(self._config.project_root) / ".telegram_bot"
        )
        home = FilePath(data_dir) / "continuation"
        queue = ContinuationQueue(default_queue_path(home))

        async def notify(chat_id: int, text: str) -> bool:
            delivered, _reason = await self._send_external_chunked(chat_id, text)
            return delivered

        async def runner(record: dict[str, Any], prompt: str) -> bool:
            # Bind the turn to the conversation's canonical session, the way
            # the user-message path does (#740 resume precedent).
            user_id = int(record["user_id"])
            chat_id = int(record["chat_id"])
            # #2075: the conversation's own row, never the DM row of user_id.
            session_id = record.get("session_id")
            try:
                current = await self._session_manager.get_session(
                    self._conversation_key(user_id, chat_id)
                )
                session_id = (current or {}).get("session_id") or session_id
            except Exception:
                logger.warning(
                    "Continuation session lookup failed; using registered id: %s",
                    record.get("continuation_id"),
                )
            try:
                response = await self._project_chat.process_message(
                    prompt,
                    user_id,
                    chat_id,
                    session_id=session_id,
                    notification_bot=application.bot,
                    interim_message_callback=self._make_interim_send_callback(
                        int(record["chat_id"])
                    ),
                    usage_mode=MODE_CONTINUATION,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Continuation turn failed: %s", record.get("continuation_id")
                )
                return False
            # #1921: same as the external-wait resume above.
            await record_bridge_started_turn(
                self._config, user_id=user_id, chat_id=chat_id, response=response
            )
            content = str(getattr(response, "content", "") or "")
            # A successful interim-only turn already reached the conversation.
            # Do not mark it failed or resend its completed message.
            if (getattr(response, "success", False)
                    and getattr(response, "streamed", False) and not content.strip()):
                await self._refresh_external_wait_status(user_id, chat_id)
                return True
            if getattr(response, "success", False) and content.strip():
                delivered, reason = await self._send_external_chunked(chat_id, content)
                if not delivered:
                    logger.warning(
                        "Continuation delivery failed after retry: %s reason=%s",
                        record.get("continuation_id"),
                        reason,
                    )
                    return False
                # A continuation bundle often ends by registering a CI wait;
                # show it right after its reply (#2081).
                await self._refresh_external_wait_status(user_id, chat_id)
                return True
            return False

        return ContinuationMonitor(
            queue,
            runner=runner,
            notifier=notify,
            active_turns_path=external_wait_active_turns_path(
                FilePath(data_dir) / "external-wait"
            ),
            daily_cap=ExternalWaitMonitor.env_int(
                "CCC_CONTINUATION_DAILY_CAP", default=20
            ),
        )

    def _build_turn_age_watchdog(self) -> Optional[TurnAgeWatchdog]:
        """Notify-only turn-age dashboard (#1111); None when explicitly off.

        Never interrupts, pauses, or reroutes a turn — pure visibility. Ages
        come from the session registry's monotonic ``started_at`` stamps.
        """
        threshold_min = ExternalWaitMonitor.env_int(
            "CCC_TURN_AGE_NOTIFY_MIN", default=DEFAULT_NOTIFY_MINUTES
        )
        if threshold_min <= 0:
            logger.info("Turn-age watchdog disabled (CCC_TURN_AGE_NOTIFY_MIN=0)")
            return None
        registry = getattr(self._project_chat, "_agent_session_registry", None)
        if registry is None:
            logger.warning(
                "Turn-age watchdog unavailable: no session registry on project chat"
            )
            return None
        renotify_min = ExternalWaitMonitor.env_int(
            "CCC_TURN_AGE_RENOTIFY_MIN", default=30
        )

        def turns_provider() -> list[tuple[int, int, float]]:
            return [
                (int(key[0]), int(key[1]), float(started))
                for key, started in registry.active_turn_ages()
                if len(key) >= 2
            ]

        async def notify(chat_id: int, text: str) -> bool:
            delivered, _reason = await self._send_external_chunked(chat_id, text)
            return delivered

        return TurnAgeWatchdog(
            turns_provider=turns_provider,
            notifier=notify,
            threshold_seconds=threshold_min * 60.0,
            renotify_seconds=renotify_min * 60.0,
        )

    def _build_turn_stall_probe(self) -> Optional[StallProbeMonitor]:
        """Silent-death stall probe (#1112); on by default at 20 min (#1741).

        ``CCC_TURN_STALL_PROBE_MIN=0`` is the explicit opt-out (returns None).

        Recovers ONLY on a confirmed-dead engine (spawned process exited).
        A quiet-but-alive turn is never touched; an ambiguous liveness
        verdict only logs — never recover on a guess (fail-closed).
        """
        probe_min = ExternalWaitMonitor.env_int(
            STALL_PROBE_ENV, default=DEFAULT_STALL_PROBE_MINUTES
        )
        if probe_min <= 0:
            logger.info("Turn-stall probe disabled (CCC_TURN_STALL_PROBE_MIN=0)")
            return None
        application = cast(Application, self.application)
        registry = getattr(self._project_chat, "_agent_session_registry", None)
        if registry is None:
            logger.warning(
                "Turn-stall probe unavailable: no session registry on project chat"
            )
            return None

        def turns_provider() -> list[tuple[int, int, Optional[str], float]]:
            turns: list[tuple[int, int, Optional[str], float]] = []
            for handle in registry.active_handles_snapshot():
                key = handle.token.key
                if len(key) < 2:
                    continue
                session = handle.session
                thread_id = getattr(session, "id", None) or getattr(
                    session, "session_id", None
                )
                turns.append((int(key[0]), int(key[1]), thread_id, 0.0))
            return turns

        def liveness() -> str:
            clients = live_app_server_clients()
            running = sum(1 for client in clients if client.process_exited() is False)
            exited = sum(1 for client in clients if client.process_exited() is True)
            if exited and not running:
                return "dead"
            if running:
                return "alive"
            return "unknown"

        async def recover() -> None:
            await recover_dead_session_notifications(
                application.bot,
                self._session_manager,
                self._project_chat,
                self._project_chat.conversations_dir,
                wakeup_defer=self._build_dead_session_wakeup_defer(),
            )

        async def notify(chat_id: int, text: str) -> bool:
            delivered, _reason = await self._send_external_chunked(chat_id, text)
            return delivered

        codex_home = os.environ.get("CODEX_HOME", "").strip() or str(
            FilePath.home() / ".codex"
        )
        return StallProbeMonitor(
            turns_provider=turns_provider,
            liveness_probe=liveness,
            recover=recover,
            notifier=notify,
            sessions_roots=[FilePath(codex_home)],
            stall_seconds=probe_min * 60.0,
        )

    def _build_dead_session_wakeup_defer(
        self,
    ) -> Optional[Callable[[Mapping[str, Any], str, TranscriptQueueReplay, int, int], bool]]:
        """Per-scan recovery→wakeup deferral predicate (#620); None when opted out.

        With ``CCC_DEAD_SESSION_WAKEUP`` off (the default) this returns None
        and both the startup and periodic recovery scans behave exactly as
        before. With the flag on, recovery skips the raw replay for
        conversations the wakeup can still claim (wakeup-first), and delivers
        raw as before whenever the wakeup cannot (fallback).
        """
        if not bool(getattr(self._config, "dead_session_wakeup", False)):
            return None

        def wakeup_defer(
            current: Mapping[str, Any],
            session_id: str,
            replay: TranscriptQueueReplay,
            user_id: int,
            chat_id: int,
        ) -> bool:
            return recovery_should_defer_to_wakeup(
                self._project_chat,
                current,
                session_id,
                replay,
                user_id,
                chat_id,
                usage_meter=getattr(self._project_chat, "usage_meter", None),
            )

        return wakeup_defer

    def _build_dead_session_wakeup_tick(self) -> Optional[Callable[[], Awaitable[None]]]:
        """Per-tick dead-session wakeup runner (#364 P2); None when opted out.

        Rides the recovery loop's cadence instead of adding a second periodic
        scanner. With the flag off (the default) this returns None and the
        recovery loop behaves exactly as before.
        """
        if not bool(getattr(self._config, "dead_session_wakeup", False)):
            logger.info(
                "Dead-session wakeup disabled (opt-in via CCC_DEAD_SESSION_WAKEUP)"
            )
            return None

        async def wakeup_tick() -> None:
            application = cast(Application, self.application)
            stats = await run_dead_session_wakeup_scan(
                application.bot,
                self._session_manager,
                self._project_chat,
                self._project_chat.conversations_dir,
                enabled=True,
                usage_meter=getattr(self._project_chat, "usage_meter", None),
            )
            health_reporter.record_dead_session_wakeup_scan(
                scanned=stats.scanned,
                triggered=stats.triggered,
                delivered=stats.delivered,
                failed=stats.failed,
                skipped_active=stats.skipped_active,
                skipped_locked=stats.skipped_locked,
                skipped_quarantine=stats.skipped_quarantine,
                skipped_cooldown=stats.skipped_cooldown,
                skipped_attempts=stats.skipped_attempts,
                skipped_budget=stats.skipped_budget,
            )
            skipped = (
                stats.skipped_active
                + stats.skipped_locked
                + stats.skipped_quarantine
                + stats.skipped_cooldown
                + stats.skipped_attempts
                + stats.skipped_budget
            )
            if stats.triggered or stats.failed or stats.rejected or skipped:
                logger.info(
                    "Dead-session wakeup: scanned=%d triggered=%d delivered=%d "
                    "failed=%d rejected=%d budget=%d cooldown=%d attempts=%d "
                    "quarantine=%d active=%d locked=%d",
                    stats.scanned,
                    stats.triggered,
                    stats.delivered,
                    stats.failed,
                    stats.rejected,
                    stats.skipped_budget,
                    stats.skipped_cooldown,
                    stats.skipped_attempts,
                    stats.skipped_quarantine,
                    stats.skipped_active,
                    stats.skipped_locked,
                )

        logger.info("Dead-session wakeup enabled")
        return wakeup_tick

    async def _skill_candidate_collector_loop(self, stop_event: asyncio.Event) -> None:
        """Stage provider-bound skill candidates from distill snapshots (#667, #749).

        Read-only against the distill journal: it only reads jobs that already
        carry a snapshot and stages via the idempotent sink. Never mutates a
        distill job, so the memory-distill pipeline is unaffected. Provider
        attempts per sweep are hard-bounded to avoid a first-start backlog burst.
        The loop body is shared with the Matrix frontend (``lifecycle_loops``).
        """

        await run_skill_candidate_collector(
            self._skill_candidate_collector_worker,
            self._distill_sweep_jobs,
            self._config,
            stop_event,
        )

    async def _health_alerts_probe(self, stop_event: asyncio.Event) -> None:
        """Detection-only runtime health probe + threshold alerts (#389).

        Every tick exports the structured signals to ``health.json`` and
        evaluates alert thresholds. Fired alerts are logged and queued through
        the owner-only push-notifier spool — the actual Telegram send stays
        behind the notifier's ``CCC_PUSH_ENABLED`` opt-in, so this task never
        contacts a provider on its own. No remediation is performed here. The
        loop body is shared with the Matrix frontend (``lifecycle_loops``).
        """

        await run_health_alerts_probe(
            self._config,
            self._project_chat,
            stop_event,
            spool_dir=self._push_notifier.spool_dir,
            write_spool_dir=getattr(self._push_notifier, "write_spool_dir", None),
        )

    async def _session_resource_guard(self, stop_event: asyncio.Event) -> None:
        """Periodically release idle provider and MCP process trees.

        Enforcement is delegated to ProjectChat, which owns the active-session
        registry and can therefore guarantee that no in-flight request is
        interrupted. The loop body is shared with the Matrix frontend.
        """

        await run_session_resource_guard(self._config, self._project_chat, stop_event)

    async def _workload_reporter(self, stop_event: asyncio.Event) -> None:
        """Publish in-flight request count to health.json on a fixed interval.

        The self-update procedure reads this to defer restarting the bridge
        while it is serving a request, so an in-flight ``claude`` child is not
        SIGTERM-killed mid-task (exit 143).
        """
        while not stop_event.is_set():
            try:
                now = asyncio.get_event_loop().time()
                count, oldest_age = self._bridge_workload_snapshot(now)
                waiting_for_turn = self._project_chat.waiting_for_turn_snapshot()
                health_reporter.record_workload(
                    count,
                    oldest_age,
                    waiting_for_turn=waiting_for_turn,
                )
            except Exception as exc:
                logger.debug("Workload reporter tick failed: %s", type(exc).__name__)
            # Retry any terminal cleanups that failed at transition time (the
            # ledger's terminal-outbox) — normally an empty, cheap read.
            try:
                if self.application:
                    await self._drain_terminal_ops(self.application.bot)
            except Exception as exc:
                logger.debug("Terminal op drain failed: %s", type(exc).__name__)
            await asyncio.sleep(self._WORKLOAD_INTERVAL)

    def _bridge_workload_snapshot(self, now: float) -> tuple[int, float]:
        """Combine provider and accepted Telegram-task workload without bodies."""

        provider_count, provider_oldest = self._project_chat.workload_snapshot(now)
        task_snapshot = getattr(getattr(self, "_tasks", None), "workload_snapshot", None)
        if not callable(task_snapshot):
            return provider_count, provider_oldest
        tracked_count, tracked_oldest = task_snapshot(now)
        # Provider turns normally live inside a tracked Telegram task, so max
        # avoids double-counting while still projecting pre-provider file work
        # and provider-owned background work as busy.
        return max(provider_count, tracked_count), max(provider_oldest, tracked_oldest)

    def _request_shutdown_drain(
        self, stop_event: asyncio.Event, received_signal: signal.Signals
    ) -> None:
        """Start a bounded drain; a repeated signal is an explicit force."""

        task = getattr(self, "_shutdown_drain_task", None)
        if task is not None and not task.done():
            logger.warning(
                "Repeated %s during shutdown drain; forcing bridge teardown",
                received_signal.name,
            )
            stop_event.set()
            return

        self._project_chat.begin_drain()
        logger.info(
            "Shutdown drain started: signal=%s window=%.1fs",
            received_signal.name,
            self._SHUTDOWN_DRAIN_SECONDS,
        )
        self._shutdown_drain_task = asyncio.create_task(
            self._drain_before_shutdown(stop_event), name="shutdown-drain"
        )

    async def _drain_before_shutdown(self, stop_event: asyncio.Event) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, self._SHUTDOWN_DRAIN_SECONDS)
        while not stop_event.is_set():
            now = loop.time()
            count, oldest_age = self._bridge_workload_snapshot(now)
            if count <= 0:
                logger.info("Shutdown drain complete: bridge idle")
                stop_event.set()
                return
            remaining = deadline - now
            if remaining <= 0:
                logger.warning(
                    "Shutdown drain timed out with %d tracked workload item(s) "
                    "after %.1fs; forcing bounded teardown (oldest=%.1fs)",
                    count,
                    self._SHUTDOWN_DRAIN_SECONDS,
                    oldest_age,
                )
                stop_event.set()
                return
            await asyncio.sleep(min(self._SHUTDOWN_DRAIN_POLL_SECONDS, remaining))

    def _polling_task_failure(self) -> Optional[BaseException]:
        """Return the exception that killed PTB's polling task, if it died.

        PTB's polling retry loop re-raises ``InvalidToken`` *without* invoking
        the error callback, and a crashed polling task does not clear
        ``updater.running`` — a zombie state no public Updater API reflects.
        Reach the name-mangled task defensively: if PTB internals drift, this
        returns None and the get_me watchdog remains the fallback detector.
        """
        app = self.application
        updater = getattr(app, "updater", None) if app else None
        task = getattr(updater, "_Updater__polling_task", None)
        if task is None or not task.done() or task.cancelled():
            return None
        try:
            error: BaseException | None = task.exception()
            return error
        except (asyncio.CancelledError, asyncio.InvalidStateError):
            return None

    async def _wait_for_polling_exit(self, stop_event: asyncio.Event) -> None:
        """Block until stop signal, polling exit, or a fatal polling error."""
        while not stop_event.is_set():
            # PTB keeps updater.running True while retrying getUpdates forever,
            # so a permanent failure flagged by _on_polling_error must be
            # checked explicitly — it never shows up as a stopped updater.
            if getattr(self, "_fatal_polling_error", None) is not None:
                logger.warning("Permanent polling failure flagged, leaving polling wait")
                raise _PollingRestart()
            failure = self._polling_task_failure()
            if failure is not None:
                # InvalidToken kills the polling task without reaching the
                # error callback while updater.running stays True. Route
                # permanent failures to the fail-closed handlers; anything
                # else gets the transport-only reconnect.
                if isinstance(failure, self._PERMANENT_POLLING_ERRORS):
                    self._fatal_polling_error = failure
                logger.warning(
                    "Polling task died (%s), triggering restart",
                    type(failure).__name__,
                )
                raise _PollingRestart()
            if (
                self.application
                and self.application.updater
                and not self.application.updater.running
            ):
                logger.warning("Polling exited unexpectedly, triggering restart")
                raise _PollingRestart()
            await asyncio.sleep(1)

    async def _graceful_shutdown(self, force: bool = False) -> None:
        """Tear down the current Application so the next loop iteration is clean.

        Args:
            force: If True, skip graceful stop and immediately cleanup.
                   Use when connection pool is exhausted or timed out.
        """
        self._deny_codex_approvals()
        if not self.application:
            return

        try:
            if force:
                logger.warning("Force shutdown requested, skipping graceful stop")
            else:
                # Give graceful shutdown 5 seconds max
                await asyncio.wait_for(
                    self._do_graceful_stop(),
                    timeout=5.0,
                )
        except asyncio.TimeoutError:
            logger.warning("Graceful shutdown timed out after 5s, forcing cleanup")
        except Exception:
            logger.exception("Error during graceful shutdown")
        finally:
            # Always clear the reference so next build() creates fresh connections
            self.application = None

    async def _do_graceful_stop(self) -> None:
        """Actual graceful shutdown logic with proper resource cleanup."""
        # _graceful_shutdown only awaits this while self.application is set.
        application = cast(Application, self.application)
        if application.updater and application.updater.running:
            await application.updater.stop()
        if application.running:
            await application.stop()
        await application.shutdown()
