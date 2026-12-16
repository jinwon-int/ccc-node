# ruff: noqa: E402
import asyncio
import hashlib
import logging
import re
from datetime import datetime
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Mapping,
    Optional,
    Protocol,
    Sequence,
)

from telegram import (
    CallbackQuery,
    Chat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)
from telegram_bot.core import revert as revert_ops
from telegram_bot.core import restart_handoff
from telegram_bot.core.claude_default_model import claude_default_model
from telegram_bot.core.external_wait import (
    ExternalWaitRegistry,
    render_waits,
    default_registry_path as external_wait_registry_path,
)
from telegram_bot.core.continuation import (
    ContinuationQueue,
    default_queue_path as continuation_queue_path,
)
from telegram_bot.core.agent_runtime import (
    ApprovalDecision,
    ApprovalRequestEvent,
    JsonValue as AgentJsonValue,
    ModelInfo,
)
from telegram_bot.core.danso_worker import TASK_RESUME_CONTROL
from telegram_bot.core.project_chat_types import (
    ChatResponse,
    InterimMessageCallback,
    PermissionCallback,
    StatusCallback,
)
from telegram_bot.core.task_queue import UserTaskQueue
from telegram_bot.core.bot_wait_status import refresh_wait_status
from telegram_bot.core.bot_ports import (
    AccessControlConfigPort,
    ClearUserQueueFn,
    ClockPort,
    DistillLocalSinkWorkerPort,
    EnqueueUserTaskFn,
    MemoryConfigPort,
    ProjectChatPort,
    RuntimeDataConfigPort,
    SessionManagerPort,
)
from telegram_bot.core.bot_telegram_ports import ReplySmartFn
from telegram_bot.core.usage import UsageSnapshot, render_usage
from telegram_bot.core.skill_command import (
    SkillCommandResolutionError,
    expand_audience_scoped_skill_command,
)
from telegram_bot.memory.distill_types import DistillJob, DistillTrigger
from telegram_bot.memory.promotion import MemoryPromotionResult
from telegram_bot.utils.chat_logger import log_debug
from telegram_bot.utils import tg_errors

logger = logging.getLogger(__name__)
STALE_MESSAGE_SECONDS = 20 * 60  # 20 minutes


from telegram_bot.core.bot_shared import (
    _esc_md2,
)


class _EnqueuePreviousCodexSession(Protocol):
    async def __call__(
        self,
        session: dict[str, Any],
        trigger: DistillTrigger,
        *,
        user_id: int | None = None,
        chat_id: int | None = None,
        discriminator: str | None = None,
    ) -> DistillJob | None: ...


class _SwitchProviderIfNeeded(Protocol):
    async def __call__(
        self,
        session_key: Any,
        user_id: int,
        chat_id: int,
        session: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]: ...


class _SaveSessionId(Protocol):
    async def __call__(
        self,
        session_key: Any,
        response: ChatResponse,
        *,
        user_id: int | None = None,
        chat_id: int | None = None,
        request_text: str = "",
        turn_marker: str | None = None,
    ) -> None: ...


class _BuildHistoryKeyboard(Protocol):
    def __call__(
        self,
        messages: list[dict[str, Any]],
        page: int = 0,
        page_size: int = 10,
    ) -> InlineKeyboardMarkup: ...


class _MemoryPromoter(Protocol):
    def promote(
        self,
        *,
        source_scope: str,
        fact_id: str,
    ) -> MemoryPromotionResult: ...


class _CommandConfigPort(
    RuntimeDataConfigPort, AccessControlConfigPort, MemoryConfigPort, Protocol
):
    """Config slices this mixin reads (#1509): data dir / settings path, restart hand-off + allowlist, memory mode."""


class BotCommandMixin:
    _config: _CommandConfigPort
    _session_manager: SessionManagerPort
    _project_chat: ProjectChatPort
    _require_application: Callable[
        [],
        Application[Any, Any, Any, Any, Any, Any],
    ]
    _check_access: Callable[[Update], Awaitable[bool]]
    _require_message: Callable[[Update], Message]
    _require_user: Callable[[Update], User]
    _require_chat: Callable[[Update], Chat]
    _require_callback_query: Callable[[Update], CallbackQuery]
    _conversation_key: Callable[[int, int | None], Any]
    _active_provider: Callable[[], str]
    _enqueue_previous_codex_session: _EnqueuePreviousCodexSession
    _switch_provider_if_needed: _SwitchProviderIfNeeded
    _session_provider: Callable[[Any], Awaitable[str]]
    _save_session_id: _SaveSessionId
    if TYPE_CHECKING:
        async def _cancel_user_voice_tasks(self, key: Any) -> int: ...
    _invalidate_codex_approvals: Callable[[int, int], None]
    if TYPE_CHECKING:
        def _deny_codex_approvals(
            self, user_id: int | None = None, chat_id: int | None = None
        ) -> int: ...
    _permission_callback: PermissionCallback
    _codex_approval_policy: Callable[[], str]
    _codex_approvals_reviewer: Callable[[], str | None]
    _codex_sandbox_policy: Callable[
        [],
        Mapping[str, AgentJsonValue] | None,
    ]
    if TYPE_CHECKING:
        async def _codex_approval_callback(
            self, chat_id: int, user_id: int, event: ApprovalRequestEvent, generation: int
        ) -> ApprovalDecision: ...
    _make_status_callback: Callable[[Any, int], StatusCallback]
    _make_interim_reply_callback: Callable[[Message], InterimMessageCallback]
    _reply_smart: ReplySmartFn
    _runtime_active_sessions: set[Any]
    _effective_session_id: Callable[[Any, dict], Optional[str]]
    _offer_danso_recovery_if_failed: Callable[[ChatResponse, Any, int, int], Awaitable[None]]
    _memory_promoter: _MemoryPromoter
    _distill_local_sink_worker: DistillLocalSinkWorkerPort
    MODELS: list[tuple[str, str]]
    _clock: ClockPort
    _tasks: UserTaskQueue
    # Provided by BotFollowupQueueMixin, which precedes this mixin in
    # TelegramBot's MRO; do not define these here (#1484).
    _enqueue_user_task: EnqueueUserTaskFn
    _clear_user_queue: ClearUserQueueFn
    _build_history_keyboard: _BuildHistoryKeyboard
    _build_revert_mode_keyboard: Callable[[int], InlineKeyboardMarkup]
    _user_voice_tasks: dict[Any, set[asyncio.Task[Any]]]

    async def _cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._check_access(update):
            return

        user = self._require_user(update)
        message = self._require_message(update)
        log_debug(user.id, "command", "/start")
        welcome_text = f"👋 Hello, {user.first_name}! Send a message to start chatting, or use /skills to view available skills."
        await message.reply_text(welcome_text)
        log_debug(user.id, "bot", welcome_text)

    async def _cmd_restart(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Schedule an owner-only restart outside the bridge's systemd cgroup."""
        if not await self._check_access(update):
            return
        user = self._require_user(update)
        message = self._require_message(update)
        chat = self._require_chat(update)
        log_debug(user.id, "command", "/restart")

        allowed = list(dict.fromkeys(getattr(self._config, "allowed_user_ids", [])))
        if (
            getattr(self._config, "restart_handoff", "off") != "systemd"
            or len(allowed) != 1
            or allowed[0] != user.id
            or getattr(chat, "type", None) != "private"
        ):
            reply = (
                "⛔ Safe restart is unavailable. It requires systemd opt-in and "
                "a private chat with the sole allowlisted owner."
            )
            await message.reply_text(reply)
            log_debug(user.id, "bot", reply)
            return

        try:
            scheduled = await asyncio.to_thread(
                restart_handoff.schedule_restart,
                data_dir=self._config.bot_data_dir,
                chat_id=chat.id,
                unit=self._config.restart_service_unit,
                delay_seconds=self._config.restart_delay_seconds,
            )
        except restart_handoff.RestartHandoffError as exc:
            reply = f"❌ Restart was not scheduled ({exc.code}). The bridge is still running."
            await message.reply_text(reply)
            log_debug(user.id, "bot", reply)
            return

        reply = (
            f"♻️ Restart scheduled ({scheduled.request_id[:8]}). "
            "I will report when the replacement bridge is healthy."
        )
        await message.reply_text(reply)
        log_debug(user.id, "bot", reply)

    async def _cmd_usage(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Render local/read-only provider usage without starting an agent turn."""

        if not await self._check_access(update):
            return
        user_id = self._require_user(update).id
        message = self._require_message(update)
        chat = self._require_chat(update)
        provider = self._active_provider()
        conversation_key = self._conversation_key(user_id, chat.id)
        log_debug(user_id, "command", "/usage")
        session = await self._session_manager.get_session(conversation_key)
        session_id = session.get("session_id") if session.get("provider") == provider else None
        if not isinstance(session_id, str) or not session_id:
            session_id = None
        try:
            snapshot = await self._project_chat.get_usage(
                user_id, chat.id, session_id
            )
        except Exception:
            logger.warning("Provider usage read failed for %s", provider)
            snapshot = UsageSnapshot(provider=provider)
        reply = render_usage(snapshot)
        usage_meter = getattr(self._project_chat, "usage_meter", None)
        if usage_meter is not None:
            try:
                reply = f"{reply}\n\n{usage_meter.render_report(days=7)}"
            except Exception:
                logger.warning("Local usage meter report failed")
        cost_report = getattr(self._project_chat, "render_cost_report", None)
        if callable(cost_report):
            cost_text = cost_report(days=7)
            if cost_text:
                reply = f"{reply}\n\n{cost_text}"
        await message.reply_text(reply)
        log_debug(user_id, "bot", reply)

    def _external_wait_registry(self) -> ExternalWaitRegistry:
        """Durable external-wait registry for /waits + /cancelwait (#740)."""
        return ExternalWaitRegistry(
            external_wait_registry_path(self._config.bot_data_dir / "external-wait")
        )

    def _continuation_queue(self) -> ContinuationQueue:
        """Durable continuation queue for /stop + /continue (#1113)."""
        return ContinuationQueue(
            continuation_queue_path(self._config.bot_data_dir / "continuation")
        )

    async def _cmd_continue(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Owner confirmation to keep auto-continuing past the daily tripwire."""
        if not await self._check_access(update):
            return
        user_id = self._require_user(update).id
        message = self._require_message(update)
        chat = self._require_chat(update)
        log_debug(user_id, "command", "/continue")
        repended = self._continuation_queue().repend_cap_holds(user_id, chat.id)
        if repended:
            reply = (
                f"▶️ Resumed {len(repended)} queued continuation(s) — "
                "auto-continue re-armed for today."
            )
        else:
            reply = "ℹ️ No continuations waiting on the daily cap."
        await message.reply_text(reply)
        log_debug(user_id, "bot", reply)

    @staticmethod
    def _render_waits(records: list) -> str:
        return render_waits(records)

    async def _cmd_waits(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """List active and recent external waits (#740), read-only."""
        if not await self._check_access(update):
            return
        user_id = self._require_user(update).id
        message = self._require_message(update)
        log_debug(user_id, "command", "/waits")
        records = self._external_wait_registry().records()
        records = [rec for rec in records if rec.get("user_id") in (None, user_id)]
        reply = self._render_waits(records)
        await message.reply_text(reply, parse_mode="Markdown")
        log_debug(user_id, "bot", reply)

    async def _cmd_cancelwait(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Cancel exactly one external wait by wait_id (#740)."""
        if not await self._check_access(update):
            return
        user_id = self._require_user(update).id
        message = self._require_message(update)
        log_debug(user_id, "command", "/cancelwait")
        args = getattr(context, "args", None) or []
        wait_id = args[0].strip() if args else ""
        if not wait_id:
            await message.reply_text("Usage: /cancelwait <wait_id> — see /waits")
            return
        registry = self._external_wait_registry()
        record = registry.get(wait_id)
        cancelled = registry.cancel(wait_id)
        if cancelled:
            reply = f"Cancelled external wait `{wait_id}`."
        else:
            reply = f"No active external wait with id `{wait_id}`."
        await message.reply_text(reply, parse_mode="Markdown")
        log_debug(user_id, "bot", reply)
        if cancelled and record is not None:
            # Owner cancellation has no wake, so refresh the wait's own route
            # status here (#2081; the composed bot carries the mixin).
            try:
                route = (int(record["user_id"]), int(record["chat_id"]))
            except (KeyError, TypeError, ValueError):
                route = None
            if route is not None:
                await refresh_wait_status(self, *route)

    async def _cmd_skills(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._check_access(update):
            return

        user_id = self._require_user(update).id
        message = self._require_message(update)
        chat = self._require_chat(update)
        log_debug(user_id, "command", "/skills")

        await message.chat.send_action(action="typing")

        prompt = (
            "List all installed skills, grouped by global and project.\n"
            "Output format requirements (strictly follow):\n"
            "- Use Telegram HTML format, group titles in <b>Title</b> bold\n"
            "- One skill per line, format: /skill_name description\n"
            "- Do NOT use Markdown syntax (no ## or **)\n"
            "- Do NOT output any extra introductory text or status lines"
        )
        response = await self._project_chat.process_message(
            user_message=prompt,
            user_id=user_id,
            chat_id=chat.id,
            new_session=True,
            permission_callback=self._permission_callback,
            approval_policy=self._codex_approval_policy(),
            approvals_reviewer=self._codex_approvals_reviewer(),
            sandbox_policy=self._codex_sandbox_policy(),
            approval_callback=self._codex_approval_callback,
            typing_callback=lambda: message.chat.send_action(action="typing"),
            status_callback=self._make_status_callback(context.bot, chat.id),
            notification_bot=context.bot,
            interim_message_callback=self._make_interim_reply_callback(message),
        )
        await self._save_session_id(
            self._conversation_key(user_id, chat.id),
            response,
            user_id=user_id,
            chat_id=chat.id,
            request_text=prompt,
            turn_marker=f"telegram-message:{message.message_id}",
        )
        # PATCH 2026-05-04: use _reply_smart to auto-split >4096 char responses
        # (Telegram message size limit). Capo's 23TM project has 31+ skills,
        # full /skills listing exceeds limit → "Message is too long" error.
        await self._reply_smart(message, response.content, parse_mode="HTML", user_id=user_id)
        log_debug(user_id, "bot", response.content)
        # Same as the main message path (#2081): a turn that ends with CI
        # waits still registered shows the route's status after its reply.
        await refresh_wait_status(self, user_id, chat.id)

    async def _cmd_new(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._check_access(update):
            return
        user_id = self._require_user(update).id
        message = self._require_message(update)
        chat = self._require_chat(update)
        conversation_key = self._conversation_key(user_id, chat.id)
        log_debug(user_id, "command", "/new")
        # Invalidate queued control closures before any cancellation or
        # distillation await below can yield to another update.
        bump_generation = getattr(self, "_bump_task_resume_generation", None)
        if callable(bump_generation):
            bump_generation(conversation_key)
        # #3194: a scheduled rate-limit resume of the old task is void now.
        cancel_cooldown = getattr(self, "_cancel_danso_cooldown_resume", None)
        if callable(cancel_cooldown):
            cancel_cooldown(conversation_key)

        self._deny_codex_approvals(user_id, chat.id)
        self._invalidate_codex_approvals(user_id, chat.id)

        cancelled_voice = await self._cancel_user_voice_tasks(conversation_key)
        if cancelled_voice:
            logger.info(
                "Cancelled %s active voice task(s) for user %s on /new",
                cancelled_voice,
                user_id,
            )

        # Cancel any ongoing streaming in this Telegram conversation
        await self._cancel_user_streaming(user_id, chat.id)
        tasks = getattr(self, "_tasks", None)
        active_task = (
            tasks.active(conversation_key) or tasks.active(user_id)
            if tasks is not None
            else None
        )
        if active_task and not active_task.done():
            active_task.cancel()

        session = await self._session_manager.get_session(conversation_key)
        await self._enqueue_previous_codex_session(
            session,
            DistillTrigger.NEW_COMMAND,
            user_id=user_id,
            chat_id=chat.id,
        )
        active_provider = self._active_provider()
        provider_changed = session.get("provider") != active_provider
        updates = {
            "provider": active_provider,
            "session_id": None,
            "new_session": True,
        }
        session["session_id"] = None
        session["new_session"] = True

        # Claude keeps env/settings.json synchronization (the CLI's own
        # resolution order: ANTHROPIC_MODEL, then settings). Codex must not read it.
        settings_model = session.get("model")
        if active_provider == "claude":
            settings_model = claude_default_model(self._config.claude_settings_path)
        elif session.get("provider") != active_provider:
            settings_model = None
            updates["model"] = None

        if active_provider == "claude" and session.get("model") != settings_model:
            old_model = session.get("model")
            session["model"] = settings_model
            updates["model"] = settings_model
            effective = self._get_real_model(session)
            logger.info(
                f"User {user_id}: model synced {old_model!r} -> {settings_model!r} (effective: {effective!r}) on /new"
            )
            log_debug(
                user_id,
                "model",
                f"Auto-synced model: {old_model} -> {settings_model} (effective: {effective})",
            )

        await self._session_manager.patch_session(
            conversation_key,
            updates=updates,
            remove_fields={"effort"} if provider_changed else (),
        )
        self._runtime_active_sessions.discard(conversation_key)
        provider_label = {
            "claude": "Claude Code",
            "codex": "Codex",
            "piri": "Piri",
        }.get(active_provider, active_provider)
        reply = (
            "🆕 Switched to new session mode. Your next message will start a new "
            f"{provider_label} session."
        )
        await message.reply_text(reply)
        log_debug(user_id, "bot", reply)

    @staticmethod
    def _explicit_distill_discriminator(session: dict) -> str:
        marker = session.get("last_user_message_at")
        if not isinstance(marker, str) or not marker:
            marker = "missing-turn-marker"
        digest = hashlib.sha256(marker.encode("utf-8")).hexdigest()[:32]
        return f"explicit-turn-v1-{digest}"

    async def _cmd_distill(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Durably request write-back for the current supported thread without reset."""

        del context
        if not await self._check_access(update):
            return
        user_id = self._require_user(update).id
        message = self._require_message(update)
        chat = self._require_chat(update)
        log_debug(user_id, "command", "/distill")

        active_provider = self._active_provider()
        if active_provider not in {"claude", "codex", "piri", "danso"}:
            reply = "ℹ️ /distill is available only for active Claude, Codex, Piri, or Danso sessions."
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return
        provider_label = active_provider.title()

        conversation_key = self._conversation_key(user_id, chat.id)
        tasks = getattr(self, "_tasks", None)
        active_task = (
            tasks.active(conversation_key) or tasks.active(user_id)
            if tasks is not None
            else None
        )
        if active_task is not None and not active_task.done():
            reply = (
                f"⏳ The current {provider_label} turn is still running. "
                "Run /distill again after it finishes."
            )
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return
        session = await self._session_manager.get_session(conversation_key)
        thread_id = session.get("session_id")
        if (
            str(session.get("provider", "")).strip().lower() != active_provider
            or not isinstance(thread_id, str)
            or not thread_id
        ):
            reply = f"ℹ️ There is no active {provider_label} session to distill."
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        try:
            job = await self._enqueue_previous_codex_session(
                session,
                DistillTrigger.EXPLICIT,
                user_id=user_id,
                chat_id=chat.id,
                discriminator=self._explicit_distill_discriminator(session),
            )
        except Exception:
            logger.warning(
                "Explicit %s distill request could not be recorded",
                provider_label,
            )
            reply = f"⚠️ {provider_label} memory distill request could not be recorded."
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        if job is None:
            reply = f"⚠️ {provider_label} memory distill is unavailable on this bridge."
        else:
            reply = (
                f"✅ {provider_label} memory distill request recorded. "
                "The current session remains active."
            )
        await message.reply_text(reply)
        log_debug(user_id, "bot", reply)

    async def _cmd_memory_promote(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Promote one validated private local fact after an explicit DM command."""

        if not await self._check_access(update):
            return
        message = self._require_message(update)
        if (
            getattr(self._config, "bridge_memory_mode", "off") != "audience-scoped"
            or getattr(self, "_memory_promoter", None) is None
            or getattr(self, "_distill_local_sink_worker", None) is None
        ):
            await message.reply_text(
                "ℹ️ Explicit memory promotion is unavailable on this bridge."
            )
            return

        user_id = self._require_user(update).id
        chat_id = self._require_chat(update).id
        from telegram_bot.core.memory_audience import resolve_memory_audience

        audience = resolve_memory_audience(
            self._config,
            user_id=user_id,
            chat_id=chat_id,
        )
        if audience is None or audience.kind != "private":
            await message.reply_text(
                "❌ Memory promotion is allowed only from your private DM."
            )
            return
        args = context.args or []
        if (
            len(args) != 1
            or re.fullmatch(r"distill-[0-9a-f]{12}", args[0]) is None
        ):
            await message.reply_text(
                "Usage: /memory_promote distill-<12 lowercase hex>"
            )
            return

        fact_id = args[0]
        try:
            result = await asyncio.to_thread(
                self._memory_promoter.promote,
                source_scope=audience.scope,
                fact_id=fact_id,
            )
            await self._distill_local_sink_worker.refresh_route(
                audience="shared",
                scope="shared",
            )
        except LookupError:
            await message.reply_text(
                "ℹ️ That fact was not found in your private memory."
            )
            return
        except ValueError:
            logger.warning("Private memory promotion rejected by validation")
            await message.reply_text(
                "⚠️ That private fact is not eligible for promotion."
            )
            return
        except Exception:
            logger.warning("Private memory promotion or shared index refresh failed")
            await message.reply_text(
                "⚠️ Memory promotion could not be completed. You can retry safely."
            )
            return

        if result.promoted:
            reply = (
                f"✅ Promoted {fact_id} to shared memory as "
                f"{result.destination_fact_id}."
            )
        else:
            reply = (
                f"✅ {fact_id} was already promoted as "
                f"{result.destination_fact_id}; shared memory was refreshed."
            )
        await message.reply_text(reply)

    def _get_real_model(self, session: dict) -> str:
        """Current model: session choice, else env-routed ANTHROPIC_MODEL, else settings.json."""
        model: str | None = session.get("model")
        if model:
            return model
        return claude_default_model(self._config.claude_settings_path, "sonnet") or "sonnet"

    async def _cmd_model(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._check_access(update):
            return
        user_id = self._require_user(update).id
        message = self._require_message(update)
        chat = self._require_chat(update)
        conversation_key = self._conversation_key(user_id, chat.id)
        log_debug(user_id, "command", "/model")
        session = await self._session_manager.get_session(conversation_key)
        active_provider = self._active_provider()

        if context.args:
            name = context.args[0]
            if active_provider == "danso" and name != self._config.danso_model:
                await message.reply_text("❌ Danso uses the model configured by the operator. Use /model to view it.")
                return
            if active_provider == "piri" and not self._valid_piri_model_id(name):
                reply = "❌ Invalid Piri model id. Use a provider-qualified model id."
                await message.reply_text(reply)
                log_debug(user_id, "bot", reply)
                return
            updates: dict[str, Any] = {"provider": active_provider, "model": name}
            remove_fields = set()
            reset_note = None
            if session["provider"] != active_provider:
                await self._enqueue_previous_codex_session(
                    session,
                    DistillTrigger.PROVIDER_SWITCH,
                    user_id=user_id,
                    chat_id=chat.id,
                )
                updates.update(session_id=None, new_session=True)
                remove_fields.add("effort")
            elif active_provider in {"codex", "piri", "crush", "danso"}:
                reset_note = await self._runtime_model_effort_reset_note(session, name)
                if reset_note:
                    remove_fields.add("effort")
            await self._session_manager.patch_session(
                conversation_key,
                updates=updates,
                remove_fields=remove_fields,
            )
            label = dict(self.MODELS).get(name, name) if active_provider == "claude" else name
            logger.info(f"User {user_id}: model set to {name!r} via /model command")
            reply = f"✅ Switched to {label}"
            if reset_note:
                reply = f"{reply}\n{reset_note}"
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        if active_provider in {"codex", "piri", "crush", "danso"}:
            # crush declares model_discovery=supported (provider_capabilities);
            # leaving it out of this branch dropped crush nodes into the Claude
            # picker whose callbacks then always failed the provider check.
            provider_label = active_provider.title()
            model_hint = "<codex-model>" if active_provider == "codex" else "<provider/model>"
            try:
                models = await self._project_chat.list_runtime_models()
            except Exception:
                logger.warning("%s model browsing failed", provider_label)
                reply = (
                    f"⚠️ {provider_label} model list is unavailable. "
                    f"Use /model {model_hint}."
                )
                await message.reply_text(reply)
                log_debug(user_id, "bot", reply)
                return
            buttons = [
                [InlineKeyboardButton(
                    model.display_name[:64],
                    callback_data=f"model:{active_provider}:{model.id}",
                )]
                for model in models
                if len(f"model:{active_provider}:{model.id}".encode("utf-8")) <= 64
            ]
            if not buttons:
                reply = (
                    f"📭 No {provider_label} models are available. "
                    f"Use /model {model_hint}."
                )
                await message.reply_text(reply)
                log_debug(user_id, "bot", reply)
                return
            reply = f"🤖 Select {provider_label} model:"
            await message.reply_text(reply, reply_markup=InlineKeyboardMarkup(buttons))
            log_debug(user_id, "bot", reply)
            return

        current_model = self._get_real_model(session)
        claude_models = list(self.MODELS)
        if current_model not in dict(claude_models):
            claude_models.append((current_model, current_model))
        buttons = [
            [
                InlineKeyboardButton(
                    f"{label} (current)" if name == current_model else label,
                    callback_data=f"model:{name}",
                )
            ]
            for name, label in claude_models
        ]
        reply = "🤖 Select Claude Code model:"
        await message.reply_text(reply, reply_markup=InlineKeyboardMarkup(buttons))
        log_debug(user_id, "bot", reply)

    @staticmethod
    def _valid_piri_model_id(model_id: str) -> bool:
        return (
            len(model_id) <= 256
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]*", model_id)
            is not None
        )

    @staticmethod
    def _selected_runtime_model(models: Sequence[ModelInfo], session: dict) -> Optional[ModelInfo]:
        selected_id = session.get("model")
        if selected_id:
            return next((model for model in models if model.id == selected_id), None)
        return next((model for model in models if model.is_default), models[0] if models else None)

    async def _runtime_model_effort_reset_note(self, session: dict, model_id: str) -> Optional[str]:
        current_effort = session.get("effort")
        if not current_effort:
            return None
        try:
            models = tuple(await self._project_chat.list_runtime_models())
        except Exception:
            logger.warning("Runtime model effort compatibility lookup failed", exc_info=True)
            return (
                f"ℹ️ Reasoning effort {current_effort} could not be validated; "
                "reset to model default."
            )
        model = next((item for item in models if item.id == model_id), None)
        if model is not None and current_effort in model.supported_reasoning_efforts:
            return None
        default_label = (
            model.default_reasoning_effort
            if model is not None and model.default_reasoning_effort
            else "provider default"
        )
        return (
            f"ℹ️ Reasoning effort {current_effort} is unsupported; "
            f"reset to model default ({default_label})."
        )

    async def _apply_runtime_effort_selection(
        self, conversation_key: Any, model: ModelInfo, requested: str
    ) -> str:
        provider = self._active_provider()
        if requested == "default":
            await self._session_manager.patch_session(
                conversation_key,
                updates={"provider": provider},
                remove_fields={"effort"},
            )
            default_label = model.default_reasoning_effort or "provider default"
            return (
                f"✅ Reasoning effort reset to model default ({default_label}) "
                f"for {model.display_name}"
            )
        if requested not in model.supported_reasoning_efforts:
            supported = ", ".join(model.supported_reasoning_efforts)
            return (
                f"❌ Unsupported effort for {model.display_name}: {requested}. "
                f"Supported: {supported}, default"
            )
        await self._session_manager.patch_session(
            conversation_key,
            updates={"provider": provider, "effort": requested},
        )
        return f"✅ Reasoning effort set to {requested} for {model.display_name}"

    async def _cmd_effort(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._check_access(update):
            return
        user_id = self._require_user(update).id
        message = self._require_message(update)
        chat = self._require_chat(update)
        log_debug(user_id, "command", "/effort")
        active_provider = self._active_provider()
        if active_provider not in {"codex", "piri", "danso"}:
            reply = "⚠️ /effort is available for Codex, Piri, or Danso."
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        conversation_key = self._conversation_key(user_id, chat.id)
        session, _provider_switched = await self._switch_provider_if_needed(
            conversation_key, user_id, chat.id
        )
        provider_label = active_provider.title()
        try:
            models = tuple(await self._project_chat.list_runtime_models())
        except Exception:
            logger.warning("%s effort browsing failed", provider_label, exc_info=True)
            reply = f"⚠️ {provider_label} effort options are unavailable."
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return
        model = self._selected_runtime_model(models, session)
        requested = context.args[0] if context.args else None
        if model is None:
            if requested == "default":
                await self._session_manager.patch_session(
                    conversation_key,
                    updates={"provider": active_provider},
                    remove_fields={"effort"},
                )
                reply = "✅ Reasoning effort reset to provider default"
            else:
                reply = (
                    f"📭 The selected {provider_label} model does not advertise reasoning "
                    "effort options."
                )
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return
        if not model.supported_reasoning_efforts and requested != "default":
            reply = (
                f"📭 The selected {provider_label} model does not advertise "
                "reasoning effort options."
            )
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        if requested is not None:
            reply = await self._apply_runtime_effort_selection(
                conversation_key, model, requested
            )
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        current = session.get("effort")
        buttons = []
        for effort in model.supported_reasoning_efforts:
            callback_data = f"effort:{active_provider}:{effort}"
            if len(callback_data.encode("utf-8")) > 64:
                continue
            suffixes = []
            if effort == model.default_reasoning_effort:
                suffixes.append("model default")
            if effort == current:
                suffixes.append("current")
            label = f"{effort} ({', '.join(suffixes)})" if suffixes else effort
            buttons.append([
                InlineKeyboardButton(label, callback_data=callback_data)
            ])
        buttons.append([
            InlineKeyboardButton(
                "Use model default",
                callback_data=f"effort:{active_provider}:default",
            )
        ])
        current_label = current or "model default"
        default_label = model.default_reasoning_effort or "provider default"
        reply = (
            f"🧠 Select reasoning effort for {model.display_name}:\n"
            f"Current: {current_label} · Model default: {default_label}"
        )
        await message.reply_text(reply, reply_markup=InlineKeyboardMarkup(buttons))
        log_debug(user_id, "bot", reply)

    def _claude_scoped_transcript_controls_disabled(self) -> bool:
        return (
            self._active_provider() == "claude"
            and getattr(self._config, "bridge_memory_mode", "off")
            == "audience-scoped"
        )

    async def _reject_unsafe_claude_resume(
        self,
        *,
        conversation_key: Any,
        user_id: int,
        message: Message,
    ) -> bool:
        if self._claude_scoped_transcript_controls_disabled():
            # Claude transcript discovery is one global filesystem view. Until
            # the SDK exposes an audience-scoped browser, listing it could put
            # a DM preview into a group or another user's DM. Existing session
            # ids remain usable only through their route-bound session record.
            await self._session_manager.patch_session(
                conversation_key,
                remove_fields={"resume_list"},
            )
            reply = (
                "🔒 Claude session browsing is disabled while private memory "
                "is audience-scoped. Use /new to start a fresh session."
            )
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return True
        return False

    async def _show_runtime_resume_sessions(
        self,
        *,
        conversation_key: Any,
        user_id: int,
        message: Message,
    ) -> None:
        """Render the provider-scoped runtime thread browser (Codex/Crush)."""

        provider = self._active_provider()
        provider_label = provider.title()
        try:
            runtime_sessions = await self._project_chat.list_runtime_sessions(limit=10)
        except Exception:
            logger.warning("%s session browsing failed", provider_label)
            reply = f"⚠️ {provider_label} session history is unavailable."
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return
        if not runtime_sessions:
            reply = f"📭 No {provider_label} session history found."
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        resume_list = []
        lines = ["📋 Session History\n"]
        for index, item in enumerate(runtime_sessions, 1):
            label = item.title or item.preview or item.id
            label = re.sub(r"https?://\S+", "", label)
            label = " ".join(label.split())[:120] or item.id
            resume_list.append([item.id, label, provider])
            details = " · ".join(
                " ".join(value.split())[:80]
                for value in (item.model, item.cwd)
                if value
            )
            provider_tag = f"{provider} · {details}" if details else provider
            lines.append(f"{index}. {label} [{provider_tag}]")
        lines.append("\nReply with a number to switch to that session:")
        await self._session_manager.patch_session(
            conversation_key,
            updates={"resume_list": resume_list},
        )
        reply = "\n".join(lines)
        await message.reply_text(reply)
        log_debug(user_id, "bot", reply)

    async def _handle_piri_resume(
        self,
        *,
        conversation_key: Any,
        user_id: int,
        message: Message,
        args: list[str],
    ) -> None:
        """Select or report the exact Piri RPC session id."""

        if len(args) > 1:
            reply = "Usage: /resume <piri-session-id>"
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return
        if args:
            requested_id = args[0].strip()
            if (
                len(requested_id) > 128
                or re.fullmatch(
                    r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?",
                    requested_id,
                )
                is None
            ):
                reply = "❌ Invalid Piri session id."
                await message.reply_text(reply)
                log_debug(user_id, "bot", reply)
                return
            await self._session_manager.patch_session(
                conversation_key,
                updates={
                    "provider": "piri",
                    "session_id": requested_id,
                    "new_session": False,
                },
                remove_fields={"resume_list"},
            )
            self._runtime_active_sessions.add(conversation_key)
            reply = f"✅ Piri session selected: {requested_id}"
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return
        session = await self._session_manager.get_session(conversation_key)
        current_id = session.get("session_id")
        if isinstance(current_id, str) and current_id:
            reply = (
                f"ℹ️ Current Piri session auto-resumes: {current_id}\n"
                "To select another session, use /resume <piri-session-id>."
            )
        else:
            reply = "Usage: /resume <piri-session-id>"
        await message.reply_text(reply)
        log_debug(user_id, "bot", reply)

    async def _handle_danso_resume(
        self, *, message: Message, conversation_key: Any, args: list[str]
    ) -> None:
        # Cross-conversation journal selection would cross the audience boundary.
        session = await self._session_manager.get_session(conversation_key)
        current = session.get("session_id")
        if args and (len(args) != 1 or args[0] != current):
            await message.reply_text("❌ Danso can resume only this conversation's current session. Use /new for a fresh session.")
            return
        reply = (f"ℹ️ Current Danso session auto-resumes: {current}" if current
                 else "📭 No Danso session yet. Send a message to start one.")
        await message.reply_text(reply)

    async def _cmd_resume(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._check_access(update):
            return
        user_id = self._require_user(update).id
        message = self._require_message(update)
        chat = self._require_chat(update)
        conversation_key = self._conversation_key(user_id, chat.id)
        log_debug(user_id, "command", "/resume")
        active_provider = self._active_provider()
        if await self._reject_unsafe_claude_resume(
            conversation_key=conversation_key,
            user_id=user_id,
            message=message,
        ):
            return
        stored_provider = await self._session_provider(
            conversation_key
        )
        if stored_provider != active_provider:
            reply = (
                f"❌ Provider mismatch: this session is {stored_provider}, "
                f"but the active provider is {active_provider}. Use /new first."
            )
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return
        if active_provider in {"codex", "crush"}:
            await self._show_runtime_resume_sessions(
                conversation_key=conversation_key,
                user_id=user_id,
                message=message,
            )
            return
        if active_provider == "danso":
            await self._handle_danso_resume(message=message, conversation_key=conversation_key, args=context.args or [])
            return
        if active_provider == "piri":
            await self._handle_piri_resume(
                conversation_key=conversation_key,
                user_id=user_id,
                message=message,
                args=context.args or [],
            )
            return
        # Transcript directory scan: run it off the event loop (#1479).
        sessions = await asyncio.to_thread(self._project_chat.list_sessions, limit=10)
        if not sessions:
            reply = "📭 No session history found."
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        # Store session list for later selection in this Telegram conversation.
        await self._session_manager.patch_session(
            conversation_key,
            updates={
                "resume_list": [[sid, msg, "claude"] for sid, msg, _ in sessions]
            },
        )

        def _esc_resume_text(text: str) -> str:
            text = re.sub(r"https?://\S+", "", text).strip()
            return _esc_md2(text)

        def relative_time(mtime: float) -> str:
            delta = int(self._clock.time() - mtime)
            if delta < 60:
                return f"{delta} seconds ago"
            if delta < 3600:
                return f"{delta // 60} minutes ago"
            if delta < 86400:
                return f"{delta // 3600} hours ago"
            return datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")

        NUM_EMOJI = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]

        lines = ["📋 *Session History*\n"]
        for i, (sid, msg, mtime) in enumerate(sessions, 1):
            ts = relative_time(mtime)
            esc = _esc_resume_text(msg.replace("\n", " "))
            if i > 1:
                lines.append("")
            num = NUM_EMOJI[i - 1] if i <= len(NUM_EMOJI) else f"*{i}\\.*"
            lines.append(f"{num} {esc} \\[claude\\]")
            lines.append(_esc_resume_text(ts))
        lines.append(f"\n{_esc_md2('Reply with a number to switch to that session:')}")
        reply = "\n".join(lines)
        await message.reply_text(reply, parse_mode="MarkdownV2")
        log_debug(user_id, "bot", reply)

    async def _cmd_task_resume(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Explicitly resume a paused native Danso long task.

        This is intentionally separate from generic ``/resume`` and from the
        skill catch-all.  It accepts no user prompt or session id: the current
        authorized conversation route and its stored journal are the only
        resume target.
        """
        if not await self._check_access(update):
            return
        user_id = self._require_user(update).id
        message = self._require_message(update)
        chat = self._require_chat(update)
        conversation_key = self._conversation_key(user_id, chat.id)
        log_debug(user_id, "command", "/task_resume")

        if context.args:
            reply = "Usage: /task_resume"
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return
        if self._active_provider() != "danso" or not getattr(
            self._config, "danso_long_task_enabled", False
        ):
            reply = "❌ Danso long-task mode is disabled."
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        active_task = self._tasks.active(conversation_key)
        if active_task is not None and not active_task.done():
            reply = "⏳ A task is already running in this conversation."
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        # Capture the binding epoch before the provider/audience alignment
        # below can yield.  A concurrent /new must invalidate this closure
        # even if alignment returns an old in-memory session snapshot.
        get_generation = getattr(self, "_task_resume_generation", None)
        resume_generation = (
            get_generation(conversation_key)
            if callable(get_generation)
            else 0
        )
        session, switched = await self._switch_provider_if_needed(
            conversation_key, user_id, chat.id
        )
        session_id = self._effective_session_id(conversation_key, session)
        if switched or not session_id:
            reply = (
                "📭 No paused Danso long task is stored for this conversation. "
                "Start one first, or use /new for a fresh session."
            )
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return
        from telegram_bot.core.memory_audience import resolve_memory_audience

        audience = resolve_memory_audience(
            self._config, user_id=user_id, chat_id=chat.id
        )
        expected_route = None if audience is None else (audience.kind, audience.scope)
        app = self._require_application()
        if callable(get_generation) and get_generation(conversation_key) != resume_generation:
            reply = (
                "❌ The saved Danso task changed before resume. "
                "Use /task_resume again for the current conversation."
            )
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        async def current_binding() -> Optional[dict[str, Any]]:
            current = await self._session_manager.get_session(conversation_key)
            get_current_generation = getattr(self, "_task_resume_generation", None)
            current_generation = (
                get_current_generation(conversation_key)
                if callable(get_current_generation)
                else 0
            )
            current_audience = resolve_memory_audience(
                self._config, user_id=user_id, chat_id=chat.id
            )
            current_route = (
                None if current_audience is None
                else (current_audience.kind, current_audience.scope)
            )
            if (
                self._active_provider() != "danso"
                or not getattr(self._config, "danso_long_task_enabled", False)
                or current.get("provider") != "danso"
                or current.get("session_id") != session_id
                or current.get("new_session") is True
                or current_route != expected_route
                or current_generation != resume_generation
            ):
                return None
            return current

        async def reject_stale_resume() -> None:
            reply = (
                "❌ The saved Danso task changed before resume. "
                "Use /task_resume again for the current conversation."
            )
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)

        async def run_task() -> None:
            # The command may have waited behind another task.  Re-read the
            # durable binding at dispatch so /new, a provider switch, or a
            # route change cannot send this queued closure into an old
            # journal.  This check deliberately precedes typing and the
            # provider call; a stale control message has no replay side effect.
            current = await current_binding()
            if current is None:
                await reject_stale_resume()
                return
            try:
                await message.chat.send_action(action="typing")
            except Exception:
                pass
            # Typing yields to /new and provider commands.  Revalidate after
            # that yield so the process call is still tied to the same
            # generation and journal.
            current = await current_binding()
            if current is None:
                await reject_stale_resume()
                return
            response = await self._project_chat.process_message(
                user_message=TASK_RESUME_CONTROL,
                user_id=user_id,
                chat_id=chat.id,
                session_id=session_id,
                model=current.get("model"),
                effort=current.get("effort"),
                approval_policy=self._codex_approval_policy(),
                approvals_reviewer=self._codex_approvals_reviewer(),
                sandbox_policy=self._codex_sandbox_policy(),
                resume_task=True,
                approval_callback=self._codex_approval_callback,
                typing_callback=lambda: message.chat.send_action(action="typing"),
                status_callback=self._make_status_callback(app.bot, chat.id),
                bot=app.bot,
                notification_bot=app.bot,
                interim_message_callback=self._make_interim_reply_callback(message),
            )
            # The native resume reads the existing journal in place.  Do not
            # record the internal control message as a duplicate user prompt or
            # enqueue a second checkpoint accounting turn.
            await self._reply_smart(
                message,
                response.content,
                parse_mode="Markdown",
                force_options=response.has_options,
                streamed=response.streamed,
                user_id=user_id,
            )
            await refresh_wait_status(self, user_id, chat.id)
            # #1690: /task_resume bypassed the recovery offer that normal
            # messages get — a failed native resume ended with the failure
            # text and no continue/new-task buttons. The shared helper runs
            # after the failure response is delivered and revalidates the
            # binding; a stale queued run was already rejected by
            # current_binding above, so it offers nothing.
            await self._offer_danso_recovery_if_failed(
                response, conversation_key, user_id, chat.id
            )

        async def on_overflow() -> None:
            reply = "⏳ Processing previous messages, please wait or send /stop to terminate."
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)

        await self._enqueue_user_task(conversation_key, run_task, on_overflow)

    async def _cmd_task_pause(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Ask the active native long task to pause at a settled boundary."""
        if not await self._check_access(update):
            return
        user_id = self._require_user(update).id
        message = self._require_message(update)
        chat = self._require_chat(update)
        log_debug(user_id, "command", "/task_pause")

        if context.args:
            reply = "Usage: /task_pause"
        elif self._active_provider() != "danso" or not getattr(
            self._config, "danso_long_task_enabled", False
        ):
            reply = "❌ Danso long-task mode is disabled."
        else:
            request_pause = getattr(self._project_chat, "request_danso_task_pause", None)
            status = (
                await request_pause(user_id, chat.id)
                if callable(request_pause)
                else "unsupported"
            )
            reply = {
                "requested": (
                    "⏸ Graceful pause requested. Wait for the saved-checkpoint "
                    "result, then use /task_resume."
                ),
                "not_active": "ℹ️ No active Danso long task is running.",
                "not_ready": (
                    "⏳ The native task is still starting or finishing; retry "
                    "/task_pause after its checkpoint heartbeat."
                ),
                "unsupported": "❌ Explicit Danso long-task pause is unavailable.",
            }.get(status, "❌ Explicit Danso long-task pause is unavailable.")
        await message.reply_text(reply)
        log_debug(user_id, "bot", reply)

    async def _cmd_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle /stop - interrupt active execution and clear queue.

        This command has priority handling - it bypasses queue limits and
        immediately cancels any running task for the user.
        """
        if not await self._check_access(update):
            return
        user_id = self._require_user(update).id
        message = self._require_message(update)
        chat = self._require_chat(update)
        conversation_key = self._conversation_key(user_id, chat.id)
        log_debug(user_id, "command", "/stop")
        # #3194: /stop also cancels a scheduled rate-limit resume.
        cancel_cooldown = getattr(self, "_cancel_danso_cooldown_resume", None)
        if callable(cancel_cooldown):
            cancel_cooldown(conversation_key)

        self._deny_codex_approvals(user_id, chat.id)
        self._invalidate_codex_approvals(user_id, chat.id)

        cancelled_voice = await self._cancel_user_voice_tasks(conversation_key)
        if cancelled_voice:
            logger.info(
                "Cancelled %s active voice task(s) for user %s on /stop",
                cancelled_voice,
                user_id,
            )

        # Cancel any ongoing streaming in this Telegram conversation
        await self._cancel_user_streaming(user_id, chat.id)

        # User intent wins over queued autonomous continuations (#1113): /stop
        # drops the pending bundle too, and marks the in-flight one cancelled
        # so the monitor never miscounts a user stop as a turn failure.
        try:
            continuations_cancelled = self._continuation_queue().cancel_for(
                user_id, chat.id, include_running=True
            )
        except Exception:
            continuations_cancelled = []
            logger.warning("Continuation cancel on /stop failed", exc_info=True)
        if continuations_cancelled:
            logger.info(
                "Cancelled %s queued continuation(s) for user %s on /stop",
                len(continuations_cancelled),
                user_id,
            )

        # Cancel the currently executing task (priority stop)
        active_task = self._tasks.active(conversation_key) or self._tasks.active(user_id)
        task_cancelled = False
        if active_task and not active_task.done():
            active_task.cancel()
            task_cancelled = True
            logger.info(
                "Cancelled active task for user %s via priority /stop command",
                user_id,
            )

        try:
            killed = await self._project_chat.stop(user_id, chat_id=chat.id)
        except TypeError:
            # Some tests/older adapters expose stop(user_id) only.
            killed = await self._project_chat.stop(user_id)
        (
            volatile_cleared,
            durable_cleared,
            failure_notifications_cleared,
        ) = await self._clear_user_queue(conversation_key)
        cleared = (
            volatile_cleared
            + durable_cleared
            + failure_notifications_cleared
        )

        # Build response message - simple and friendly
        if task_cancelled or killed or cleared:
            reply = "⏸️ Paused"
        else:
            reply = "ℹ️ Nothing running"
        if durable_cleared:
            noun = "follow-up" if durable_cleared == 1 else "follow-ups"
            reply += (
                f"\n🗑️ Discarded {durable_cleared} durably queued {noun}."
            )
        if failure_notifications_cleared:
            noun = (
                "failure receipt"
                if failure_notifications_cleared == 1
                else "failure receipts"
            )
            reply += (
                f"\n🗑️ Deleted {failure_notifications_cleared} retained "
                f"{noun}."
            )
        await message.reply_text(reply)
        log_debug(user_id, "bot", reply)

    async def _cmd_history(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle /history - display recent messages from current session."""
        if not await self._check_access(update):
            return
        user_id = self._require_user(update).id
        message = self._require_message(update)
        chat = self._require_chat(update)
        log_debug(user_id, "command", "/history")

        conversation_key = self._conversation_key(user_id, chat.id)
        session = await self._session_manager.get_session(conversation_key)
        session, _route_aligned = await self._switch_provider_if_needed(
            conversation_key,
            user_id,
            chat.id,
            session,
        )
        session_id = session.get("session_id")

        if not session_id:
            reply = "📭 No active session. Start a conversation first."
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        if session["provider"] in {"piri", "danso"}:
            reply = (
                f"ℹ️ {session['provider'].title()} does not expose bounded transcript history. "
                "The current session still resumes by its exact id."
            )
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        if session["provider"] in {"codex", "crush"}:
            provider_label = str(session["provider"]).title()
            try:
                history = await self._project_chat.read_runtime_session(session_id, limit=5)
            except Exception:
                logger.warning("%s history browsing failed", provider_label)
                reply = f"⚠️ {provider_label} history is unavailable for this session."
                await message.reply_text(reply)
                log_debug(user_id, "bot", reply)
                return
            messages = [
                {
                    "role": item.role,
                    "content": item.content,
                    "timestamp": item.timestamp or "",
                }
                for item in history.messages
            ]
        else:
            # Full transcript scan: run it off the event loop (#1479).
            messages = await asyncio.to_thread(
                self._project_chat.get_recent_messages, session_id, limit=5
            )

        if not messages:
            reply = "📭 No history available for this session."
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        lines = [
            "📜 Recent History (last 5 messages)",
            f"Provider: {session['provider']}\n",
        ]
        for msg in messages:
            role = msg["role"]
            content = msg["content"]
            timestamp = msg["timestamp"]

            # Format emoji indicator
            emoji = "🧑" if role == "user" else "🤖"
            role_label = "User" if role == "user" else "Assistant"

            # Format timestamp
            try:
                from datetime import datetime

                dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                ts_str = dt.strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                ts_str = timestamp[:19] if len(timestamp) >= 19 else timestamp

            # Truncate content
            if len(content) > 500:
                content = content[:500] + "..."

            lines.append(f"{emoji} {role_label} [{ts_str}]")
            lines.append(content)
            lines.append("")

        reply = "\n".join(lines).strip()

        # Ensure total length under 4000 chars
        if len(reply) > 4000:
            reply = reply[:3997] + "..."

        await message.reply_text(reply)
        log_debug(user_id, "bot", reply)

    async def _cmd_revert(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle /revert - revert conversation to a previous message."""
        if not await self._check_access(update):
            return
        user_id = self._require_user(update).id
        message = self._require_message(update)
        chat = self._require_chat(update)
        log_debug(user_id, "command", "/revert")

        if self._active_provider() in {"piri", "danso"}:
            reply = f"ℹ️ /revert is unavailable for {self._active_provider().title()} sessions."
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        if self._claude_scoped_transcript_controls_disabled():
            reply = (
                "🔒 Claude transcript revert is disabled while private memory "
                "is audience-scoped. Use /new to start a fresh session."
            )
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        # Conversation-scoped lookup: in a group chat the bare user_id would
        # resolve the user's DM session and revert would truncate that
        # transcript instead of the group's (same scope rule as /new and the
        # queue keys in test_revert_cancel_scope).
        session = await self._session_manager.get_session(
            self._conversation_key(user_id, chat.id)
        )
        session_id = session.get("session_id")

        if not session_id:
            reply = "📭 No active session. Start a conversation first."
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        # Get conversation history — offloaded so reading a large transcript for
        # /revert browsing never stalls the event loop (#456).
        messages = await asyncio.to_thread(
            self._project_chat.get_conversation_history, session_id, limit=50
        )

        if not messages:
            reply = "📭 No conversation history available to revert."
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        # Display message selection UI
        keyboard = self._build_history_keyboard(messages, page=0)
        reply = "🔄 Select a message to revert to:"
        await message.reply_text(reply, reply_markup=keyboard)
        log_debug(user_id, "bot", reply)

    async def _handle_revert_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, data: str
    ) -> None:
        """Handle revert-related callback queries."""
        query = self._require_callback_query(update)
        user_id = self._require_user(update).id
        chat_id = update.effective_chat.id if update.effective_chat else None

        if self._active_provider() in {"piri", "danso"}:
            await query.edit_message_text(
                f"ℹ️ This transcript control is unavailable for {self._active_provider().title()} sessions."
            )
            return

        if self._claude_scoped_transcript_controls_disabled():
            await query.edit_message_text(
                "🔒 This Claude transcript control is disabled while private "
                "memory is audience-scoped."
            )
            return

        # Parse callback data
        parts = data.split(":")
        if len(parts) < 3:
            await query.edit_message_text("❌ Invalid callback data")
            return

        action = parts[1]  # "select", "page", or "mode"

        session = await self._session_manager.get_session(
            self._conversation_key(user_id, chat_id)
        )
        session_id = session.get("session_id")

        if not session_id:
            await query.edit_message_text("❌ No active session")
            return

        if action == "page":
            # Handle pagination
            page = int(parts[2])
            messages = await asyncio.to_thread(
                self._project_chat.get_conversation_history, session_id, limit=50
            )
            keyboard = self._build_history_keyboard(messages, page=page)
            await query.edit_message_reply_markup(reply_markup=keyboard)

        elif action == "select":
            # Handle message selection - show revert mode options
            msg_index = int(parts[2])
            keyboard = self._build_revert_mode_keyboard(msg_index)

            # Get selected message details for context
            messages = await asyncio.to_thread(
                self._project_chat.get_conversation_history, session_id, limit=50
            )
            selected_msg = next((m for m in messages if m["index"] == msg_index), None)

            if selected_msg:
                content_preview = selected_msg.get("content", "")[:200]

                reply = (
                    f"🔄 Selected message:\n\n"
                    f"{content_preview}...\n\n"
                    f"Choose revert mode:"
                )
            else:
                reply = "🔄 Choose revert mode:"

            await query.edit_message_text(reply, reply_markup=keyboard)

        elif action == "mode":
            msg_index = int(parts[2])
            mode = parts[3]
            await self._handle_revert_mode_callback(
                query,
                user_id=user_id,
                chat_id=chat_id,
                session_id=session_id,
                msg_index=msg_index,
                mode=mode,
            )

    async def _handle_revert_mode_callback(
        self,
        query: CallbackQuery,
        *,
        user_id: int,
        chat_id: Optional[int],
        session_id: str,
        msg_index: int,
        mode: str,
    ) -> None:
        """Execute one already route-authorized revert mode selection."""

        if mode == "cancel":
            await query.edit_message_text("❌ Revert cancelled")
            return

        await query.edit_message_text("⏳ Reverting to selected message...")
        messages = await asyncio.to_thread(
            self._project_chat.get_conversation_history, session_id, limit=50
        )
        selected_msg = next((m for m in messages if m["index"] == msg_index), None)

        timestamp_str = ""
        content_preview = ""
        if selected_msg:
            timestamp = selected_msg.get("timestamp", "")
            try:
                from datetime import datetime

                dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                timestamp_str = dt.strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                timestamp_str = timestamp[:19] if len(timestamp) >= 19 else timestamp

            content = selected_msg.get("content", "")
            content_preview = content[:80] + "..." if len(content) > 80 else content
            content_preview = content_preview.replace("\n", " ")

        try:
            success = await self._execute_revert(
                user_id, session_id, msg_index, mode, chat_id=chat_id
            )

            if success:
                if timestamp_str and content_preview:
                    await query.edit_message_text(
                        f"✅ Reverted to before:\n\n"
                        f"[{timestamp_str}]\n"
                        f"{content_preview}\n\n"
                        f"Conversation state restored."
                    )
                elif timestamp_str:
                    await query.edit_message_text(
                        f"✅ Reverted to before [{timestamp_str}]. "
                        "Conversation state restored."
                    )
                else:
                    await query.edit_message_text("✅ Revert completed successfully.")
            else:
                await query.edit_message_text("❌ Revert operation failed")

        except Exception as e:
            logger.error(f"Revert operation failed: {e}", exc_info=True)
            await query.edit_message_text(f"❌ Revert failed: {e}")

    async def _execute_revert(
        self, user_id: int, session_id: str, msg_index: int, mode: str,
        chat_id: Optional[int] = None,
    ) -> bool:
        """Execute revert operation based on selected mode.

        Args:
            user_id: Telegram user ID
            session_id: Current session ID
            msg_index: Index of message to revert to in JSONL file
            mode: Revert mode (full, conv, code, summary)
            chat_id: Telegram chat ID, so the right per-conversation task/stream
                is cancelled in group chats (queue keys are conversation-scoped)

        Returns:
            True if revert succeeded, False otherwise
        """
        try:
            # Cancel any active operations first
            await self._cancel_active_operations(user_id, chat_id)

            if mode == "summary":
                # Summarize mode: inject summary request message
                return await self._execute_summarize_mode(
                    user_id, session_id, msg_index
                )
            else:
                # Revert modes: truncate conversation and/or code
                # Note: Code revert (mode="code" or mode="full") currently only reverts
                # conversation state. Full code state restoration would require SDK-level
                # file tracking, which is not yet implemented. The conversation revert
                # ensures the SDK will regenerate code from the restored conversation state.
                success = await self._execute_conversation_revert(
                    user_id, session_id, msg_index, mode
                )
                if success:
                    # Clear runtime state after revert
                    await self._clear_user_state(user_id)
                return success

        except Exception as e:
            logger.error(f"Execute revert failed: {e}", exc_info=True)
            return False

    async def _cancel_active_operations(self, user_id: int, chat_id: Optional[int] = None) -> None:
        """Cancel active streaming and voice tasks before revert.

        The run queue is keyed per conversation (``user_id:chat_id`` in groups),
        so cancellation must use the conversation key — falling back to the bare
        ``user_id`` key for DMs / legacy entries — or a group chat's in-flight
        task is missed and keeps running while the conversation is truncated.
        """
        conversation_key = self._conversation_key(user_id, chat_id)

        # Cancel streaming (scoped to this conversation)
        await self._cancel_user_streaming(user_id, chat_id)

        # Cancel active task
        active_task = self._tasks.active(conversation_key) or self._tasks.active(user_id)
        if active_task and not active_task.done():
            active_task.cancel()
            try:
                await active_task
            except asyncio.CancelledError:
                pass

        # Cancel voice transcription
        voice_tasks = self._user_voice_tasks.get(conversation_key, set())
        for task in list(voice_tasks):
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    async def _clear_user_state(self, user_id: int) -> None:
        """Clear runtime state after revert operation."""
        # Clear active stream (cancels pending futures + disconnects the SDK client)
        await self._project_chat.clear_user_stream(user_id)

        # Clear pending permission futures (no-op if the stream was just cleared)
        self._project_chat.clear_pending_permissions(user_id)

        # Update session manager
        # Clear approve-all flag similar to /new command without replacing
        # unrelated fields written by another concurrent update.
        await self._session_manager.patch_session(
            user_id, remove_fields={"approve_all_outside_access"}
        )

    async def _execute_conversation_revert(
        self, user_id: int, session_id: str, msg_index: int, mode: str
    ) -> bool:
        """Revert conversation by truncating JSONL file to selected message.

        Args:
            mode: "full", "conv", or "code"
        """
        # Shared with the Matrix /revert menu (#2004): path guard + truncation.
        if revert_ops.revert_conversation(
            self._project_chat.conversations_dir, session_id, msg_index
        ):
            logger.info(
                f"User {user_id}: conversation reverted to before message {msg_index} (mode: {mode})"
            )
            return True
        return False

    async def _execute_summarize_mode(
        self, user_id: int, session_id: str, msg_index: int
    ) -> bool:
        """Execute summarize mode by injecting summary request.

        Note: This is a simplified implementation that just informs the user.
        Full implementation would inject a system message requesting summary.
        """
        # For now, just return success - full implementation would require
        # injecting a message into the conversation stream
        logger.info(
            f"User {user_id}: summarize mode requested from message {msg_index}"
        )
        return True

    async def _error_handler(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Global error handler for uncaught exceptions in handlers."""
        # Telegram rejects no-op edits (identical text + reply markup) with a 400
        # "message is not modified". Inline-button / callback edit paths can hit
        # this (e.g. tapping the same option twice). It's harmless — the message
        # already shows the intended content — so log quietly instead of alarming
        # the user with "❌ Internal error".
        if tg_errors.is_not_modified(context.error):
            logger.debug(
                "Ignored Telegram 'message is not modified' (no-op edit): %s",
                context.error,
            )
            return
        logger.error("Unhandled exception:", exc_info=context.error)
        if isinstance(update, Update) and update.effective_chat:
            try:
                await context.bot.send_message(
                    update.effective_chat.id, f"❌ Internal error: {context.error}"
                )
            except Exception:
                pass

    async def _cancel_user_streaming(self, user_id: int, chat_id: Optional[int] = None) -> bool:
        """Cancel streaming for a user/conversation"""
        try:
            return await self._project_chat.cancel_user_streaming(user_id, chat_id)
        except Exception as e:
            logger.error(f"Failed to cancel streaming for user {user_id}: {e}")
            return False

    async def _skill_aware_slash_message(
        self, message: Message, slash_cmd: str
    ) -> str | None:
        """Selectively expand owner-invoked skills hidden by audience isolation."""

        try:
            return expand_audience_scoped_skill_command(self._config, slash_cmd)
        except SkillCommandResolutionError as exc:
            command_name = slash_cmd.partition(" ")[0][:80]
            logger.warning(
                "Rejected unsafe local skill invocation %s: %s",
                command_name,
                exc,
            )
            await message.reply_text(
                "❌ Skill invocation refused: the local skill installation failed "
                "bridge safety validation."
            )
            return None

    async def _cmd_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle /command xxx - forward as Claude Code slash command"""
        if not await self._check_access(update):
            return
        message = self._require_message(update)
        user_id = self._require_user(update).id
        chat = self._require_chat(update)
        app = self._require_application()
        text = message.text or ""
        log_debug(user_id, "command", text)
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            reply = "Usage: /command <command_name> [args]\nExample: /command commit"
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        conversation_key = self._conversation_key(user_id, chat.id)
        slash_cmd = "/" + parts[1]
        user_message = await self._skill_aware_slash_message(message, slash_cmd)
        if user_message is None:
            return

        async def run_task() -> None:
            session, _ = await self._switch_provider_if_needed(
                conversation_key, user_id, chat.id
            )
            try:
                await message.chat.send_action(action="typing")
            except Exception:
                pass
            response = await self._project_chat.process_message(
                user_message=user_message,
                user_id=user_id,
                chat_id=chat.id,
                session_id=self._effective_session_id(conversation_key, session),
                model=session.get("model"),
                effort=session.get("effort"),
                approval_policy=self._codex_approval_policy(),
                approvals_reviewer=self._codex_approvals_reviewer(),
                sandbox_policy=self._codex_sandbox_policy(),
                permission_callback=self._permission_callback,
                approval_callback=self._codex_approval_callback,
                typing_callback=lambda: message.chat.send_action(action="typing"),
                status_callback=self._make_status_callback(app.bot, chat.id),
                bot=app.bot,
                interim_message_callback=self._make_interim_reply_callback(message),
            )
            await self._save_session_id(
                conversation_key,
                response,
                user_id=user_id,
                chat_id=chat.id,
                request_text=slash_cmd,
                turn_marker=f"telegram-message:{message.message_id}",
            )
            await self._reply_smart(
                message,
                response.content,
                parse_mode="Markdown",
                force_options=response.has_options,
                streamed=response.streamed,
                user_id=user_id,
            )
            await refresh_wait_status(self, user_id, chat.id)

        async def on_overflow() -> None:
            reply = "⏳ Processing previous messages, please wait or send /stop to terminate."
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)

        await self._enqueue_user_task(conversation_key, run_task, on_overflow)

    async def _exec_slash_command(self, update: Update, slash_cmd: str) -> None:
        """Execute a slash command via Claude Code CLI and reply."""
        message = self._require_message(update)
        user_id = self._require_user(update).id
        chat = self._require_chat(update)
        app = self._require_application()
        conversation_key = self._conversation_key(user_id, chat.id)
        user_message = await self._skill_aware_slash_message(message, slash_cmd)
        if user_message is None:
            return

        async def run_task() -> None:
            session, _ = await self._switch_provider_if_needed(
                conversation_key, user_id, chat.id
            )
            await message.chat.send_action(action="typing")
            try:
                response = await self._project_chat.process_message(
                    user_message=user_message,
                    user_id=user_id,
                    chat_id=chat.id,
                    session_id=self._effective_session_id(conversation_key, session),
                    model=session.get("model"),
                    effort=session.get("effort"),
                    approval_policy=self._codex_approval_policy(),
                    approvals_reviewer=self._codex_approvals_reviewer(),
                    sandbox_policy=self._codex_sandbox_policy(),
                    permission_callback=self._permission_callback,
                    approval_callback=self._codex_approval_callback,
                    typing_callback=lambda: message.chat.send_action(action="typing"),
                    status_callback=self._make_status_callback(app.bot, chat.id),
                    bot=app.bot,
                    interim_message_callback=self._make_interim_reply_callback(message),
                )
                await self._save_session_id(
                    conversation_key,
                    response,
                    user_id=user_id,
                    chat_id=chat.id,
                    request_text=slash_cmd,
                    turn_marker=f"telegram-message:{message.message_id}",
                )
                await self._reply_smart(
                    message,
                    response.content,
                    parse_mode="Markdown",
                    force_options=response.has_options,
                    streamed=response.streamed,
                    user_id=user_id,
                )
                await refresh_wait_status(self, user_id, chat.id)
            except Exception as e:
                logger.error(f"Skill execution failed: {e}", exc_info=True)
                await message.reply_text(f"❌ Execution failed: {str(e)}")

        async def on_overflow() -> None:
            reply = "⏳ Processing previous messages, please wait or send /stop to terminate."
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)

        await self._enqueue_user_task(conversation_key, run_task, on_overflow)

    async def _cmd_skill(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle /skill xxx [args] - forward as Claude Code slash command (/xxx [args])"""
        if not await self._check_access(update):
            return
        message = self._require_message(update)
        user_id = self._require_user(update).id
        text = message.text or ""
        log_debug(user_id, "command", text)
        parts = text.split(maxsplit=2)  # /skill, name, args
        if len(parts) < 2:
            reply = "Usage: /skill <skill_name> [args]\nExample: /skill post-url-to-x https://example.com"
            await message.reply_text(reply)
            log_debug(user_id, "bot", reply)
            return

        skill_name = parts[1]
        args = parts[2] if len(parts) > 2 else ""
        await self._exec_slash_command(update, f"/{skill_name} {args}".strip())

    async def _handle_skill_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle skill commands like /baoyu-post-to-x - forward to Claude Code CLI"""
        if not await self._check_access(update):
            return
        message = self._require_message(update)
        if not message.text:
            return

        text = message.text
        parts = text.split(maxsplit=1)
        command = parts[0]
        cmd_name = command.lstrip("/").split("@")[0]

        # Check if a CommandHandler exists for this command in group 0
        # If yes, it was already handled, so skip
        app = self._require_application()
        for handler in app.handlers.get(0, []):
            if isinstance(handler, CommandHandler) and cmd_name in handler.commands:
                return

        # This is an unknown command - treat as skill
        args = parts[1] if len(parts) > 1 else ""
        user_id = self._require_user(update).id
        log_debug(user_id, "command", text)

        await self._exec_slash_command(update, f"/{cmd_name} {args}".strip())
