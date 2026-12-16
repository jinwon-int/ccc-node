# ruff: noqa: E402
import asyncio
import logging
import time
from typing import Any, Dict, Optional, cast
from datetime import datetime, timezone
from pathlib import Path

from telegram import (
    Update,
    Message,
    User,
    Chat,
    CallbackQuery,
)
from telegram_bot.core.telegram_rich_text import RICH_MESSAGE

from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
)
from telegram_bot.utils.chat_logger import log_debug
from telegram_bot.core import deliverables, session_resume
from telegram_bot.core.push_notifier import PushNotifier
from telegram_bot.core.task_queue import UserTaskQueue
from telegram_bot.core.bot_followup_queue import (
    BotFollowupQueueMixin,
    _FollowupUpdateEnvelope as _FollowupUpdateEnvelope,
)
from telegram_bot.core.project_chat import ChatResponse
from telegram_bot.core.turn_notices import (
    busy_notice_text,
    compose_history_injection,
    session_start_notice_text,
    session_start_reason,
)
from telegram_bot.core.session_scope import legacy_storage_keys, storage_key
from telegram_bot.memory.distill_types import DistillTrigger
from telegram_bot.core.memory_distill import _DistillCheckpointProgress
from telegram_bot.utils.audio_processor import AudioProcessor
from telegram_bot.utils.transcription import (
    VolcengineFileFastTranscriber,
    WhisperTranscriber,
)
from telegram_bot.utils.tts import MacOSTtsSynthesizer
from telegram_bot.utils.tos_uploader import VolcengineTOSUploader

logger = logging.getLogger(__name__)
STALE_MESSAGE_SECONDS = 20 * 60  # 20 minutes




from telegram_bot.core.bot_shared import _PollingRestart, enforce_access_control  # noqa: F401
from telegram_bot.core.bot_status import BotStatusMixin
from telegram_bot.core.bot_access import BotAccessMixin
from telegram_bot.core.bot_lifecycle import BotLifecycleMixin
from telegram_bot.core.bot_commands import BotCommandMixin
from telegram_bot.core.bot_delivery import BotDeliveryMixin
from telegram_bot.core.bot_voice import BotVoiceMixin
from telegram_bot.core.bot_approvals import BotApprovalMixin
from telegram_bot.core.bot_callbacks import BotCallbackMixin
from telegram_bot.core.bot_danso_recovery import DansoRecoveryMixin
from telegram_bot.core.bot_wait_status import BotWaitStatusMixin
from telegram_bot.core.bot_ports import BotConfigPort


class TelegramBot(
    DansoRecoveryMixin,
    BotFollowupQueueMixin,
    BotLifecycleMixin,
    BotStatusMixin,
    BotAccessMixin,
    BotCommandMixin,
    BotDeliveryMixin,
    BotCallbackMixin,
    BotVoiceMixin,
    BotApprovalMixin,
    BotWaitStatusMixin,
):
    # The intersection of the per-section config slices (#1509). mypy requires
    # the composed class to re-declare the attribute because sibling mixins
    # annotate ``_config`` with different (narrower) slices.
    _config: BotConfigPort

    def __init__(
        self,
        *,
        settings: Any,
        session_manager: Any,
        project_chat: Any,
        distill_journal: Any = None,
        distill_snapshot_worker: Any = None,
        distill_extraction_worker: Any = None,
        distill_local_sink_worker: Any = None,
        memory_promoter: Any = None,
        distill_wiki_sink_worker: Any = None,
        skill_candidate_collector_worker: Any = None,
        application_builder_factory: Any = None,
        clock: Any = None,
    ):
        self._config = settings
        self._session_manager = session_manager
        self._project_chat = project_chat
        self._distill_journal = distill_journal
        self._local_sink_unroutable_warned = False
        self._distill_global_disabled_warned = False
        self._distill_snapshot_worker = distill_snapshot_worker
        # Budget-gated distill extraction worker composed by build_context;
        # retained by the running application so #465's scheduling phase
        # drives this exact gated instance (#388).
        self._distill_extraction_worker = distill_extraction_worker
        self._distill_local_sink_worker = distill_local_sink_worker
        self._memory_promoter = memory_promoter
        self._distill_wiki_sink_worker = distill_wiki_sink_worker
        self._skill_candidate_collector_worker = skill_candidate_collector_worker
        self._application_builder_factory = (
            application_builder_factory or Application.builder
        )
        self._clock = clock or time
        self.application: Optional[Application] = None
        # ccc-node owner-only push notifier (disabled unless config.push_enabled).
        self._push_notifier = PushNotifier(settings)
        # Only sessions created/resumed in current runtime are auto-resumed.
        self._runtime_active_sessions: set[Any] = set()
        # Monotonic conversation bindings invalidate queued control closures
        # as soon as /new begins, before its cancellation/distill awaits.
        self._task_resume_generations: dict[Any, int] = {}
        self._distill_checkpoint_progress: Dict[Any, _DistillCheckpointProgress] = {}
        self._distill_checkpoint_locks: Dict[Any, asyncio.Lock] = {}
        # Serialize first-use legacy seeding per destination. Telegram may
        # dispatch updates from different chats concurrently in shared scopes.
        self._scope_migration_locks: Dict[Any, asyncio.Lock] = {}
        self._user_voice_tasks: Dict[Any, set[asyncio.Task]] = {}
        # Per-user bounded run queue + active-task tracking (priority stop/revert).
        self._tasks = UserTaskQueue(self._MAX_INFLIGHT_MESSAGES)
        self._initialize_followup_queue(settings)
        self._audio_dir = settings.bot_data_dir / "audio"
        self._image_dir = settings.bot_data_dir / "images"
        self._document_dir = settings.bot_data_dir / "uploads"
        self._audio_processor = AudioProcessor(ffmpeg_path=settings.ffmpeg_path)
        self._whisper_transcriber: Optional[WhisperTranscriber] = None
        self._volcengine_transcriber: Optional[VolcengineFileFastTranscriber] = None
        self._volcengine_tos_uploader: Optional[VolcengineTOSUploader] = None
        self._tts_synthesizer: Optional[MacOSTtsSynthesizer] = None
        self._initialize_codex_approvals()


    # Available models for /model command (aliases, CLI resolves via env vars)
    MODELS = [
        ("sonnet", "Claude Sonnet"),
        ("opus", "Claude Opus"),
        ("haiku", "Claude Haiku"),
    ]
    _ALLOW_OUTSIDE_ONCE_TOKEN = "ALLOW_OUTSIDE_ONCE"
    _DENY_OUTSIDE_TOKEN = "DENY_OUTSIDE"
    _MAX_INFLIGHT_MESSAGES = 3
    _STALE_AUDIO_SECONDS = 24 * 60 * 60
    _WATCHDOG_INTERVAL = 60
    _NETWORK_FAILURE_THRESHOLD = 300  # 5 min of consecutive failures → force exit


    def _conversation_key(self, user_id: int, chat_id: Optional[int] = None) -> Any:
        """Storage/queue key for one Telegram conversation.

        The default isolates each sender/chat pair. Operators may explicitly
        share inside each group or, with the broader shared-all opt-in, across
        every DM and group after access control has accepted the sender.
        """
        cfg = getattr(self, "_config", None)
        scope = getattr(cfg, "telegram_session_scope", "per-user-chat")
        return storage_key(scope, user_id, chat_id)

    def _task_resume_generation(self, session_key: Any) -> int:
        generations: Dict[Any, int] = getattr(self, "_task_resume_generations", {})
        return generations.get(session_key, 0)

    def _bump_task_resume_generation(self, session_key: Any) -> int:
        generations = getattr(self, "_task_resume_generations", None)
        if generations is None:
            generations = self._task_resume_generations = {}
        generation = generations.get(session_key, 0) + 1
        generations[session_key] = generation
        return generation

    async def _seed_scoped_session_from_legacy(
        self,
        conversation_key: Any,
        user_id: int,
        chat_id: int,
        current_session: Dict[str, Any],
    ) -> None:
        """Seed a new scoped row once from the first request's legacy row."""

        if conversation_key == user_id:
            return
        locks = getattr(self, "_scope_migration_locks", None)
        if locks is None:
            locks = self._scope_migration_locks = {}
        migration_lock = locks.setdefault(conversation_key, asyncio.Lock())
        async with migration_lock:
            latest_session = await self._session_manager.get_session(conversation_key)
            current_session.clear()
            current_session.update(latest_session)
            if not set(latest_session).issubset({"reply_mode", "provider"}):
                return

            legacy_session = None
            legacy_key = None
            for candidate in legacy_storage_keys(
                getattr(self._config, "telegram_session_scope", "per-user-chat"),
                user_id,
                chat_id,
            ):
                candidate_session = await self._session_manager.get_session(candidate)
                if candidate_session and candidate_session != latest_session:
                    legacy_session = candidate_session
                    legacy_key = candidate
                    break
            if legacy_session is None:
                return
            migration_fields = {
                "session_id",
                "model",
                "effort",
                "provider",
                "reply_mode",
                "last_user_message_at",
                "force_auto_new_session",
            }
            migrated = {
                key: value
                for key, value in legacy_session.items()
                if key in migration_fields
            }
            if migrated:
                await self._session_manager.patch_session(
                    conversation_key, updates=migrated
                )
                current_session.update(migrated)
                logger.info(
                    "conversation_scope_migrated source=%s destination=%s fields=%s",
                    legacy_key,
                    conversation_key,
                    sorted(migrated),
                )
            if legacy_key in self._runtime_active_sessions:
                self._runtime_active_sessions.add(conversation_key)

    def _active_provider(self) -> str:
        provider = str(getattr(self._config, "agent_provider", "claude")).strip().lower()
        if provider not in {"claude", "codex", "crush", "piri", "danso"}:
            raise ValueError(f"Unsupported agent provider: {provider!r}")
        return provider

    async def _align_active_provider(
        self,
        session_key: Any,
        session: dict[str, Any] | None = None,
        *,
        user_id: int | None = None,
        chat_id: int | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Durably capture a departing writeback-capable thread before reset."""
        if session is None:
            session = await self._session_manager.get_session(session_key)
        provider = str(session.get("provider", "claude")).strip().lower()
        active_provider = self._active_provider()
        session["provider"] = provider
        if provider == active_provider:
            return session, False
        # Invalidate queued provider control closures before the departing
        # session's distill handoff yields.
        self._bump_task_resume_generation(session_key)
        await self._enqueue_previous_codex_session(
            session,
            DistillTrigger.PROVIDER_SWITCH,
            user_id=user_id,
            chat_id=chat_id,
        )
        align = getattr(self._session_manager, "align_active_provider", None)
        if callable(align):
            aligned: tuple[Dict[str, Any], bool] = await cast(Any, align)(session_key)
            return aligned
        await self._session_manager.patch_session(
            session_key,
            updates={
                "provider": active_provider,
                "session_id": None,
                "new_session": True,
            },
            remove_fields={"model"},
        )
        session.update(provider=active_provider, session_id=None, new_session=True)
        session.pop("model", None)
        return session, True

    async def _switch_provider_if_needed(
        self,
        session_key: Any,
        user_id: int,
        chat_id: int,
        session: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Align provider and memory route before reusing a persisted session.

        The deny/invalidate pair is security-relevant: pending and previously
        granted Codex approvals belong to the departing provider/route and must
        not survive into the new one.  A session created before audience-scoped
        mode has no trustworthy route label, so it is reset instead of being
        resumed under whichever Telegram surface happens to reference it.
        """
        aligned, switched = await self._align_active_provider(
            session_key,
            session,
            user_id=user_id,
            chat_id=chat_id,
        )
        route_reset = False
        from telegram_bot.core.memory_audience import resolve_memory_audience

        audience = resolve_memory_audience(
            self._config,
            user_id=user_id,
            chat_id=chat_id,
        )
        if audience is not None and aligned.get("session_id"):
            stored_route = (
                aligned.get("distill_memory_audience"),
                aligned.get("distill_memory_scope"),
            )
            expected_route = (audience.kind, audience.scope)
            if stored_route != expected_route:
                await self._session_manager.patch_session(
                    session_key,
                    updates={"session_id": None, "new_session": False},
                    remove_fields={
                        "resume_list",
                        "distill_memory_audience",
                        "distill_memory_scope",
                    },
                )
                aligned.update(session_id=None, new_session=False)
                aligned.pop("resume_list", None)
                aligned.pop("distill_memory_audience", None)
                aligned.pop("distill_memory_scope", None)
                route_reset = True
                logger.warning(
                    "Reset persisted %s session without a matching memory route",
                    aligned.get("provider", self._active_provider()),
                )
        if switched or route_reset:
            self._deny_codex_approvals(user_id, chat_id)
            self._invalidate_codex_approvals(user_id, chat_id)
            self._runtime_active_sessions.discard(session_key)
        return aligned, switched or route_reset

    async def _reset_for_auto_new_session(
        self,
        session_key: Any,
        session: dict[str, Any],
        *,
        user_id: int | None = None,
        chat_id: int | None = None,
    ) -> None:
        self._bump_task_resume_generation(session_key)
        await self._enqueue_previous_codex_session(
            session,
            DistillTrigger.AUTO_NEW,
            user_id=user_id,
            chat_id=chat_id,
        )
        await self._session_manager.patch_session(
            session_key,
            updates={"session_id": None, "new_session": False},
        )
        session["session_id"] = None
        session["new_session"] = False
        self._runtime_active_sessions.discard(session_key)

    async def _session_provider(self, session_key: Any) -> str:
        get_provider = getattr(self._session_manager, "get_session_provider", None)
        if callable(get_provider):
            provider: str = await get_provider(session_key)
            return provider
        session = await self._session_manager.get_session(session_key)
        return str(session.get("provider", "claude")).strip().lower()

    async def _save_session_id(
        self,
        session_key: Any,
        response: ChatResponse,
        *,
        user_id: int | None = None,
        chat_id: int | None = None,
        request_text: str = "",
        turn_marker: str | None = None,
    ) -> None:
        is_paused_task = (
            self._active_provider() == "danso"
            and getattr(response, "failure_class", None) == "danso_task_paused"
        )
        if (getattr(response, "success", True) or is_paused_task) and response.session_id:
            updates = {
                "provider": self._active_provider(),
                "session_id": response.session_id,
            }
            remove_fields: set[str] = set()
            audience = None
            if user_id is not None and chat_id is not None:
                from telegram_bot.core.memory_audience import resolve_memory_audience

                audience = resolve_memory_audience(
                    self._config,
                    user_id=user_id,
                    chat_id=chat_id,
                )
                if audience is None:
                    remove_fields.update(
                        {"distill_memory_audience", "distill_memory_scope"}
                    )
                else:
                    updates.update(
                        {
                            "distill_memory_audience": audience.kind,
                            "distill_memory_scope": audience.scope,
                        }
                    )
            await self._session_manager.patch_session(
                session_key,
                updates=updates,
                remove_fields=remove_fields,
            )
            self._runtime_active_sessions.add(session_key)
            # #1921: the nunchi collector can only route a Claude transcript
            # through this per-turn session_id -> audience record.
            from telegram_bot.core.claude_audience_sidecar import (
                record_claude_turn_audience,
            )

            await record_claude_turn_audience(
                self._active_provider(), audience, response.session_id
            )
            if not is_paused_task:
                try:
                    await self._record_codex_checkpoint(
                        session_key,
                        response,
                        request_text=request_text,
                        turn_marker=turn_marker,
                        user_id=user_id,
                        chat_id=chat_id,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    logger.warning(
                        "%s checkpoint accounting failed error=%s",
                        self._active_provider().title(),
                        type(error).__name__,
                    )

    def _effective_session_id(self, session_key: Any, session: dict) -> Optional[str]:
        """Return a session_id that is safe to auto-resume.

        Sessions touched in the current runtime always resume. After a bridge
        restart the runtime set is empty; to avoid conversation memory loss,
        a persisted session_id is still resumed when its SDK transcript exists
        on disk (opt-out: CCC_RESUME_PERSISTED_SESSIONS=false). A persisted id
        without a transcript is still ignored (stale/foreign session data).
        """
        session_id: Optional[str] = session.get("session_id")
        if not session_id:
            return None
        if session.get("provider", "claude") != self._active_provider():
            return None
        if session_key in self._runtime_active_sessions:
            return session_id
        if self._active_provider() in {"codex", "piri", "danso"}:
            self._runtime_active_sessions.add(session_key)
            return session_id
        if session_resume.resume_persisted_enabled() and session_resume.persisted_transcript_exists(
            self._sdk_conversations_dir(), session_id
        ):
            logger.info(
                f"Resuming persisted session_id for conversation {session_key} after restart"
            )
            self._runtime_active_sessions.add(session_key)
            return session_id
        logger.info(
            f"Ignoring persisted session_id for conversation {session_key} (not active in current runtime)"
        )
        return None

    def _sdk_conversations_dir(self) -> Path:
        """Return the SDK history directory owned by the injected handler."""
        conversations_dir: Path = self._project_chat.conversations_dir
        return conversations_dir

    # Thin delegators — composition lives in core/turn_notices.py (#896 slice;
    # kept as methods so call sites and existing tests are unchanged).
    _session_start_notice_text = staticmethod(session_start_notice_text)
    _session_start_reason = staticmethod(session_start_reason)

    @staticmethod
    def _message_timestamp_utc(message: Message) -> datetime:
        message_date: Optional[datetime] = getattr(message, "date", None)
        if message_date is None:
            return datetime.now(timezone.utc)
        if message_date.tzinfo is None:
            return message_date.replace(tzinfo=timezone.utc)
        return message_date.astimezone(timezone.utc)

    def _setup_handlers(self) -> None:
        application = self.application
        if application is None:
            raise RuntimeError("Telegram application is not built")
        # Command handlers
        application.add_handler(CommandHandler("start", self._cmd_start))
        application.add_handler(CommandHandler("usage", self._cmd_usage))
        application.add_handler(CommandHandler("waits", self._cmd_waits))
        application.add_handler(CommandHandler("cancelwait", self._cmd_cancelwait))
        application.add_handler(CommandHandler("skills", self._cmd_skills))
        application.add_handler(CommandHandler("new", self._cmd_new))
        application.add_handler(CommandHandler("distill", self._cmd_distill))
        application.add_handler(
            CommandHandler("memory_promote", self._cmd_memory_promote)
        )
        application.add_handler(CommandHandler("model", self._cmd_model))
        application.add_handler(CommandHandler("effort", self._cmd_effort))
        application.add_handler(CommandHandler("resume", self._cmd_resume))
        application.add_handler(CommandHandler("task_resume", self._cmd_task_resume))
        application.add_handler(CommandHandler("task_recover", self._cmd_task_recover))
        application.add_handler(CommandHandler("task_pause", self._cmd_task_pause))
        application.add_handler(CommandHandler("stop", self._cmd_stop))
        application.add_handler(CommandHandler("continue", self._cmd_continue))
        application.add_handler(CommandHandler("restart", self._cmd_restart))
        application.add_handler(CommandHandler("history", self._cmd_history))
        application.add_handler(CommandHandler("revert", self._cmd_revert))
        application.add_handler(CommandHandler("command", self._cmd_command))
        application.add_handler(CommandHandler("skill", self._cmd_skill))

        # Skill command handler - catches all /commands
        application.add_handler(
            MessageHandler(filters.COMMAND, self._handle_skill_command), group=1
        )

        # Text/message handlers - for answers to questions
        application.add_handler(
            MessageHandler(filters.VOICE, self._handle_followup_voice_update),
            group=2,
        )
        application.add_handler(
            MessageHandler(
                filters.PHOTO | filters.Document.IMAGE,
                self._handle_followup_photo_update,
            ),
            group=2,
        )
        application.add_handler(
            MessageHandler(
                filters.Sticker.ALL,
                self._handle_followup_sticker_update,
            ),
            group=2,
        )
        application.add_handler(
            MessageHandler(
                filters.Document.ALL & ~filters.Document.IMAGE,
                self._handle_followup_document_update,
            ),
            group=2,
        )
        application.add_handler(
            MessageHandler(
                (filters.TEXT | RICH_MESSAGE) & ~filters.COMMAND,
                self._handle_followup_text_update,
            ),
            group=2,
        )

        # Callback query handler - for inline keyboards
        application.add_handler(CallbackQueryHandler(self._handle_callback))

    @staticmethod
    def _require_user(update: Update) -> User:
        user = update.effective_user
        if user is None:
            raise RuntimeError("Telegram update is missing effective_user.")
        return user

    @staticmethod
    def _require_message(update: Update) -> Message:
        message = update.message
        if message is None:
            raise RuntimeError("Telegram update is missing message.")
        return message

    @staticmethod
    def _require_chat(update: Update) -> Chat:
        chat = update.effective_chat
        if chat is None:
            raise RuntimeError("Telegram update is missing effective_chat.")
        return chat

    @staticmethod
    def _require_callback_query(update: Update) -> CallbackQuery:
        query = update.callback_query
        if query is None:
            raise RuntimeError("Telegram update is missing callback_query.")
        return query

    def _require_application(self) -> Application:
        app = self.application
        if app is None:
            raise RuntimeError("Telegram application is not initialized.")
        return app

    def _own_bot_id(self) -> Optional[int]:
        """This bot's numeric user id, or None if unavailable.

        Used to detect replies to the bot's own messages. Accessing
        ``bot.id`` before the bot is initialized raises, so guard broadly and
        fall back to None. Reply-context trust classification then remains
        fail-closed instead of treating an arbitrary bot as this bot.
        """
        try:
            app = self.application
            if app is None:
                return None
            return getattr(app.bot, "id", None)
        except Exception:
            return None


























    async def _process_user_message_text(  # noqa: C901 -- #348 baseline hotspot
        self,
        update: Update,
        user_id: int,
        text: str,
        message_source: str = "text",
        voice_input_preview: Optional[str] = None,
        sensitive_log_event: Optional[str] = None,
    ) -> None:
        message = self._require_message(update)
        chat = self._require_chat(update)
        app = self._require_application()
        conversation_key = self._conversation_key(user_id, chat.id)
        # Text-mode Danso recovery (#1718): a bare 1/2/3 answers a pending
        # recovery offer instead of starting a new turn. Runs before the
        # normal flow clears danso_recovery_offer on any input.
        if await self._maybe_answer_danso_recovery_text(update, user_id, text):
            return
        busy_probe = getattr(self._project_chat, "busy_for_seconds", None)
        if bool(getattr(self._config, "busy_notice_enabled", True)) and callable(
            busy_probe
        ):
            busy_seconds = busy_probe(
                user_id,
                chat.id,
                asyncio.get_running_loop().time(),
            )
            # Validated Settings always carries this Field (default 10.0 in
            # utils/config.py); no literal fallback so the Field stays the
            # single source of truth (#1484).
            threshold = float(self._config.busy_notice_min_elapsed_seconds)
            if busy_seconds is not None and busy_seconds >= threshold:
                reply = busy_notice_text(busy_seconds)
                try:
                    await message.reply_text(reply)
                except Exception:
                    logger.warning(
                        "Busy notice delivery failed for user %s",
                        user_id,
                        exc_info=True,
                    )
                else:
                    log_debug(user_id, "bot", reply)

        current_session = await self._session_manager.get_session(conversation_key)
        await self._seed_scoped_session_from_legacy(
            conversation_key, user_id, chat.id, current_session
        )
        current_session, provider_switched = await self._switch_provider_if_needed(
            conversation_key, user_id, chat.id, current_session
        )
        current_reply_mode = self._normalize_reply_mode(
            current_session.get("reply_mode")
        )
        message_timestamp = self._message_timestamp_utc(message)
        next_reply_mode = self._resolve_next_reply_mode(
            current_mode=current_reply_mode,
            message_source=message_source,
            user_text=text,
        )
        if current_reply_mode != next_reply_mode:
            current_session["reply_mode"] = next_reply_mode
            await self._session_manager.update_session(
                conversation_key, {"reply_mode": next_reply_mode}
            )
        else:
            current_session["reply_mode"] = current_reply_mode
        try:
            await message.chat.send_action(action="typing")
        except Exception:
            pass

        try:
            # Capture stale session_id before it may be cleared by auto_new_session.
            # Used below to inject recent conversation history when a new session starts.
            stale_session_id = current_session.get("session_id")

            requested_new_session = bool(current_session.get("new_session"))
            new_session = False
            if requested_new_session:
                new_session = await self._session_manager.patch_session_if(
                    conversation_key,
                    expected={"new_session": True},
                    updates={"new_session": False},
                )
                current_session["new_session"] = False
            auto_new_session = await self._session_manager.should_start_new_session(
                conversation_key, now=message_timestamp
            )
            if auto_new_session:
                await self._reset_for_auto_new_session(
                    conversation_key,
                    current_session,
                    user_id=user_id,
                    chat_id=chat.id,
                )
                new_session = True

            if self._active_provider() == "danso":
                self._bump_task_resume_generation(conversation_key)
                self._cancel_danso_cooldown_resume(conversation_key)  # #3194
                await self._session_manager.patch_session(
                    conversation_key, remove_fields={"danso_recovery_offer"})

            await self._session_manager.set_last_user_message_at(conversation_key, message_timestamp)

            effective_sid = self._effective_session_id(conversation_key, current_session)
            if effective_sid is None:
                notice = self._session_start_notice_text(
                    reason=self._session_start_reason(
                        new_session=new_session,
                        auto_new_session=auto_new_session,
                        stale_session_id=stale_session_id,
                    ),
                    model=current_session.get("model"),
                    provider=current_session["provider"],
                    previous_session_id=stale_session_id,
                )
                await message.reply_text(notice)
                log_debug(user_id, "bot", notice)

            # History injection: when the effective session_id is None (new session due to
            # bridge restart, session expiry, or auto-rotation) but we have a previous
            # session, prepend the recent exchanges so context is not lost.
            send_text = text
            if (
                effective_sid is None
                and stale_session_id
                and current_session["provider"] == "claude"
            ):
                try:
                    # Full transcript scan: run it off the event loop (#1479).
                    recent = await asyncio.to_thread(
                        self._project_chat.get_recent_messages, stale_session_id, limit=6
                    )
                    if recent:
                        send_text = compose_history_injection(recent, text)
                        if sensitive_log_event:
                            logger.info(
                                "History injection applied for sensitive input event=%s",
                                sensitive_log_event,
                            )
                        else:
                            logger.info(
                                f"History injection: {len(recent)} msgs from session "
                                f"{stale_session_id[:8]}... prepended for user {user_id}"
                            )
                except Exception as _hist_err:
                    if sensitive_log_event:
                        logger.warning(
                            "History injection failed for sensitive input event=%s error=%s",
                            sensitive_log_event,
                            type(_hist_err).__name__,
                        )
                    else:
                        logger.warning(
                            f"History injection failed, sending without context: {_hist_err}"
                        )

            enable_streaming_text = next_reply_mode != "voice"
            response = await self._project_chat.process_message(
                user_message=send_text,
                user_id=user_id,
                chat_id=chat.id,
                message_id=message.message_id,
                session_id=effective_sid,
                model=current_session.get("model"),
                effort=current_session.get("effort"),
                approval_policy=self._codex_approval_policy(),
                approvals_reviewer=self._codex_approvals_reviewer(),
                sandbox_policy=self._codex_sandbox_policy(),
                new_session=new_session,
                permission_callback=self._permission_callback,
                approval_callback=self._codex_approval_callback,
                typing_callback=lambda: message.chat.send_action(action="typing"),
                status_callback=self._make_status_callback(app.bot, chat.id),
                bot=app.bot if enable_streaming_text else None,
                notification_bot=app.bot,
                interim_message_callback=(
                    self._make_interim_reply_callback(message)
                    if enable_streaming_text
                    else None
                ),
                sensitive_log_event=sensitive_log_event,
            )
            await self._save_session_id(
                conversation_key,
                response,
                user_id=user_id,
                chat_id=chat.id,
                request_text=send_text,
                turn_marker=f"telegram-message:{message.message_id}",
            )
            await self._send_reply_by_mode(
                message=message,
                user_id=user_id,
                content=response.content,
                parse_mode="Markdown",
                force_options=response.has_options,
                streamed=response.streamed,
                reply_mode=next_reply_mode,
                voice_input_preview=voice_input_preview,
            )
            # The reply is in the chat; now show (or refresh) the one-line
            # "still watching CI" status for this route (#2081, fail-open).
            await self._sync_external_wait_status(user_id, chat.id)
            await self._offer_danso_recovery_if_failed(
                response, conversation_key, user_id, chat.id
            )
        except asyncio.CancelledError:
            # Task was cancelled by /stop command - silently exit
            # The /stop handler will send the user response
            if sensitive_log_event:
                logger.debug(
                    "Sensitive message processing cancelled event=%s",
                    sensitive_log_event,
                )
            else:
                logger.debug(f"Message processing cancelled for user {user_id}")
            raise
        except Exception as e:
            if sensitive_log_event:
                logger.error(
                    "Sensitive project chat error event=%s error=%s",
                    sensitive_log_event,
                    type(e).__name__,
                )
            else:
                logger.error(f"Error in project chat: {e}", exc_info=True)
            await message.reply_text(
                "❌ Sorry, an error occurred while processing your message.\n"
                f"Error: {str(e)}\n\n"
                "Please try again later."
            )


    # Extensions the bot auto-sends when the agent's reply references a real
    # in-root file. Deliverable document/data/archive/media families; source
    # code and executables are intentionally excluded so an ordinary coding turn
    # ("I edited src/app.py") does not push every touched file to Telegram. A
    # matched path must still pass _resolve_paths' is_file()/size/scope gate
    # before anything is sent, so a false-positive token that is not a real file
    # is harmless.
    # The deliverable rule is shared with the Matrix frontend (#2001).
    _SENDABLE_FILE_EXTENSIONS = deliverables.SENDABLE_FILE_EXTENSIONS
    _FILE_PATH_RE = deliverables.FILE_PATH_RE
    _IMAGE_EXTS = deliverables.IMAGE_EXTS
