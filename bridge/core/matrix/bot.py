"""MatrixBot: the Matrix frontend for ``ProjectChatHandler`` (#1780 PR-2b).

The Telegram bot is a stack of mixins over python-telegram-bot ``Update``
objects. This module is the equivalent for Matrix but deliberately thin: it
implements the transport's ``TurnRunner`` contract (``run``/``cancel``) and
talks only to handler-facing and session-manager-facing APIs the Telegram
commands already use (``process_message``, ``get_usage``,
``list_runtime_models``, ``stop``, ``cancel_user_streaming``,
``invalidate_agent_approvals``, ``get_session``/``patch_session``…). No
Telegram type is imported here.

Identity: ``MatrixIdMap`` turns ``@user:server`` / ``!room:server`` into
stable positive ints; a direct room reports the sender's int as ``chat_id``
so ``session_scope.is_group_conversation`` stays false for DMs. The reverse
map is what unsolicited/async deliveries use to find the room again; the DM
room for a user is remembered separately (persisted, private file) because
the id map only knows the *user* for a direct conversation.

Transport contract shapes (``TurnSink``/``TurnRunner``/``TurnResult``/
``TransportPort``) come from the channel-neutral
``telegram_bot.contracts.transport`` (#2380 PR-1); the Matrix transport itself
(``core.matrix.transport``) is still only imported lazily, so this module and
its tests do not depend on ``nio`` being installed.

#3138 PR 2: the bot core moved to :mod:`telegram_bot.core.frontend.room_bot`
(``RoomFrontendBot``, which the 「한데」 frontend runs too). ``MatrixBot`` is a
subclass of it, and this module re-exports every name that moved, so existing
import paths resolve to the same objects.

#3138 PR 3: what only Matrix uses moved back down into ``MatrixBot``: the
Matrix config and transport, the sync-loop health verdict, the formatted-send
test seam, attachment staging and voice, outbox file delivery, and the
wait-status operations (``MatrixWaitStatusMixin``). The bot core no longer
imports ``core.matrix``.
"""

from __future__ import annotations

# #3138 PR 2: many imports below are unused here; they stay so every name this
# module exported before the bot core moved still resolves to the same object.
# Each such import statement carries ``noqa: F401``.

import asyncio
import contextlib  # noqa: F401 (re-exported, #3138)
from datetime import datetime, timezone  # noqa: F401 (re-exported, #3138)
import functools  # noqa: F401 (re-exported, #3138)
import hashlib
import json  # noqa: F401 (re-exported, #3138)
import logging
import os  # noqa: F401 (re-exported, #3138)
from pathlib import Path
import platform  # noqa: F401 (re-exported, #3138)
import re  # noqa: F401 (re-exported, #3138)
import secrets  # noqa: F401 (re-exported, #3138)
import signal  # noqa: F401 (re-exported, #3138)
import subprocess  # noqa: F401 (re-exported, #3138)
import time
import tomllib  # noqa: F401 (re-exported, #3138)
from typing import Any, Awaitable, Callable, Coroutine, Mapping, Optional, Sequence  # noqa: F401 (re-exported, #3138)

from telegram_bot.contracts.transport import (  # noqa: F401 (TransportPort re-exported)
    TransportPort,
    TurnResult,
    TurnSink,
)
from telegram_bot.core import restart_handoff, send_to_user, session_resume, tool_policy  # noqa: F401 (re-exported, #3138)
from telegram_bot.core import revert as revert_ops  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.claude_default_model import claude_default_model  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.skill_display import bounded_skills  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.memory_distill import MemoryDistillMixin  # noqa: F401 (re-exported, #3138)
from telegram_bot.memory.distill_types import DistillTrigger  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.agent_runtime import ApprovalDecision, ApprovalRequestEvent  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.approval_audit import ApprovalAuditEvent, ApprovalAuditLedger, ApprovalAuditRecord  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.approval_contract import (  # noqa: F401 (re-exported, #3138)
    ApprovalDisplaySnapshot,
    build_approval_snapshot,
    opaque_ref,
)
from telegram_bot.core.answer_menu import ANSWER_NEEDED_ONE, MAX_CARD_ITEMS, menu_reply_number  # noqa: F401 (re-exported, #3138)
# #3138 PR 4: the room core's Danso recovery base is the channel-neutral flow;
# the Telegram adapter (core.bot_danso_recovery) is no longer imported here.
from telegram_bot.core.danso_recovery_flow import (  # noqa: F401 (re-exported, #3138)
    OFFER,
    RECOVERY_TEXT_ACTIONS,
    DansoRecoveryFlowMixin,
)
from telegram_bot.core.continuation import STATE_RUNNING, ContinuationQueue  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.continuation import default_queue_path as continuation_queue_path  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.continuation_monitor import ContinuationMonitor  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.dead_session_recovery import (  # noqa: F401 (re-exported, #3138)
    recover_dead_session_notifications,
    run_periodic_dead_session_recovery,
)
from telegram_bot.core.external_wait import (  # noqa: F401 (re-exported, #3138)
    ExternalWaitRegistry,
    default_active_turns_path,
    default_registry_path,
    render_waits,
)
from telegram_bot.core.external_wait_monitor import (  # noqa: F401 (re-exported, #3138)
    DEFAULT_RESUME_DAILY_CAP,
    ExternalWaitMonitor,
    GhCliTransport,
)
from telegram_bot.core.lifecycle_loops import (  # noqa: F401 (re-exported, #3138)
    run_health_alerts_probe,
    run_session_resource_guard,
    run_skill_candidate_collector,
)
from telegram_bot.core import owner_context  # noqa: F401 (re-exported, #3138)
# #3138 PR 3: the services moved to core.frontend.lifecycle (core.matrix.lifecycle
# re-exports them); this name stays bound to the module the bot core uses.
from telegram_bot.core.frontend import lifecycle as matrix_lifecycle  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.matrix.render import chunk_text, render_matrix_message
from telegram_bot.core.matrix.wait_status import MatrixWaitStatusMixin
from telegram_bot.core.matrix_ids import MatrixIdMap  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.claude_audience_sidecar import record_claude_turn_audience  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.memory_audience import resolve_memory_audience  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.project_chat_types import ChatResponse  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.fleet_alert_relay import (  # noqa: F401 (re-exported, #3138)
    FleetAlertRelay,
    RelayError,
    RelayRejected,
    build_payload,
    relay_from_settings,
)
from telegram_bot.core.push_notifier import (  # noqa: F401 (re-exported, #3138)
    _DEDUP_WINDOW_SECONDS,
    _SENT_RETENTION_SECONDS,
    PushNotifier,
    fan_out_pending,
    mirror_dirs_from,
)
# #3138 PR 1: MatrixSpoolNotifier and the helpers it needs live in
# core.frontend.spool_notifier now. Re-export them, and keep the imports that
# only the notifier used (owner_context, fleet_alert_relay, push_notifier
# above), so every name this module exported before still resolves here.
from telegram_bot.core.frontend.spool_notifier import (  # noqa: F401 (re-exported)
    DEFAULT_FLEET_RELAY_DIRECT_EVENTS,
    MatrixSpoolNotifier,
    _record_room,
    spool_write_dir,
)
from telegram_bot.core.session_scope import storage_key  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.turn_notices import session_start_notice_text, session_start_reason  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.turn_watchdog import DEFAULT_NOTIFY_MINUTES, TurnAgeWatchdog  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.usage import UsageSnapshot, render_usage  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.usage_meter import MODE_AUTONOMOUS, MODE_INTERACTIVE  # noqa: F401 (re-exported, #3138)
from telegram_bot.utils.health import health_reporter  # noqa: F401 (re-exported, #3138)
from telegram_bot.utils.provider_requirements import provider_environment_problem  # noqa: F401 (re-exported, #3138)
from telegram_bot.utils.secure_fs import _fsync_directory  # noqa: F401 (re-exported, #3138)
from telegram_bot.utils.orphan_reaper import (  # noqa: F401 (re-exported, #3138)
    run_periodic_reaper,
    sweep_orphaned_claude_processes,
)

# #3138 PR 2: the bot core (``RoomFrontendBot``) and the module-level helpers and
# constants it needs live in core.frontend.room_bot now; re-export all of them.
from telegram_bot.core.frontend.room_bot import (  # noqa: F401 (re-exported, #3138)
    _AGENT_ERROR_LABEL_MAX,
    _APPROVAL_AUDIT_DECISIONS,
    _APPROVAL_AUDIT_REASONS,
    ATTACHMENT_FAILED,
    ATTACHMENT_FAILED_DEFAULT,
    _CLAUDE_MODELS,
    _CONTINUATION_QUEUE_SLACK_S,
    DIRECT_ROOMS_FILENAME,
    _DirectRoomMap,
    _EFFORT_PROVIDERS,
    EXTERNAL_WAIT_RESUME_REFUSED,
    FILES_DIRECT_ONLY,
    FILES_SKIPPED,
    _HEALTH_INTERVAL_S,
    IDS_FILENAME,
    _install_transport_log_filter,
    _LegFactory,
    MatrixConfigError,
    MatrixTurnRunner,
    MAX_FILES_PER_TURN,
    _NON_AGENT_ERRORS,
    _NON_AGENT_FAILURE_CLASSES,
    NON_OWNER_TURN_REFUSED,
    _NoticeBotPort,
    _NotificationRoute,
    _NullSink,
    OWNER_ONLY_COMMAND,
    _OWNER_ONLY_COMMANDS,
    _PROVIDER_LABELS,
    _REVERT_CHOICE_TTL_S,
    REVERT_MENU_EXPIRED,
    _REVERT_PAGE_SIZE,
    RoomFrontendBot,
    _RUNTIME_MODEL_PROVIDERS,
    SELF_JOB_CONTINUATION,
    SELF_JOB_DANSO_AUTO_RESUME,
    SELF_JOB_EXTERNAL_WAIT_RESUME,
    SELF_JOB_PREFIX,
    _SKILLS_PROMPT,
    _STATUS_HANDLE,
    STATUS_MIN_INTERVAL_S,
    SUPPORTED_COMMANDS,
    _TRANSPORT_LOG_WITHHELD,
    TransportFactory,
    _TransportLogFilter,
    _turn_result,
)

logger = logging.getLogger(__name__)

AsyncCompletionSender = Callable[[int, int, str], Awaitable[bool]]


# #1820: a /sync long-poll returns within ~25s (40s HTTP ceiling), so a commit
# older than this means the receive leg is stuck; the same budget covers the
# first sync after start. An outbox head undelivered this long is stuck too.
_SYNC_STALE_S = 90.0
_SYNC_STARTUP_GRACE_S = 90.0
_OUTBOX_STUCK_S = 120.0
_DELIVERY_REJECTIONS_DEGRADED = 3


class MatrixBot(RoomFrontendBot, MatrixWaitStatusMixin):
    """Matrix frontend: ``TurnRunner`` over ``ProjectChatHandler``.

    The bot core is :class:`RoomFrontendBot`; this class adds what only Matrix
    uses (#3138 PR 3). ``MatrixWaitStatusMixin`` comes after the core, where it
    sat in the core's own bases before, so every inherited name resolves as it
    did.
    """

    # -- configuration ------------------------------------------------------

    def config_path(self) -> Path:
        raw = getattr(self._settings, "matrix_config_path", None)
        if not raw:
            raise MatrixConfigError(
                "Settings.matrix_config_path is not set: the Matrix frontend needs the "
                "private (0600) config file produced by the transport's login step"
            )
        return Path(str(raw)).expanduser()

    def load_config(self) -> Mapping[str, Any]:
        if self._config is None:
            from telegram_bot.core.matrix.state import load_config

            self._config = load_config(self.config_path())
        return self._config

    def validate_runtime_paths(self) -> None:
        """Fail fast on missing config or corrupt persisted maps (no writes)."""

        path = self.config_path()
        if not path.is_file():
            raise MatrixConfigError(f"Matrix config file not found: {path}")
        self._data_dir()
        self.ids
        self._direct_room_map()

    # -- transport ----------------------------------------------------------

    def _build_transport(self, config: Mapping[str, Any]) -> Any:
        runner = self.runner
        if self._transport_factory is not None:
            return self._transport_factory(config, runner)
        from telegram_bot.core.matrix.transport import MatrixTransport

        return MatrixTransport(dict(config), runner)

    def _initialize_requested(self) -> bool:
        """``CCC_MATRIX_INITIALIZE``: the first run of a NEW bot device initialises and exits (``serve``)."""

        return bool(getattr(self._settings, "matrix_initialize", False))

    def _transport_verdict(self) -> tuple[str, str, int]:
        """``("ok"|"wait"|"error", reason, consecutive failures)`` from real transport signals (#1820).

        A transport without ``health_signals`` gets no verdict ("wait"): the
        old blind tick reported the sync leg healthy while it was retrying.
        """

        signals_fn = getattr(self._transport, "health_signals", None)
        if not callable(signals_fn):
            return "wait", "", 0
        signals = signals_fn(time.time())
        receive_failures = int(signals.get("receive_failures") or 0)
        if receive_failures:
            error = signals.get("receive_error") or "network"
            return "error", f"matrix sync retrying ({error})", receive_failures
        sync_age = signals.get("sync_age_s")
        if sync_age is None:
            if time.monotonic() - self._health_started <= _SYNC_STARTUP_GRACE_S:
                return "wait", "", 0
            return "error", "matrix sync not completed since start", 1
        if sync_age > _SYNC_STALE_S:
            return "error", f"matrix sync stale for {int(sync_age)}s", 1
        # #1965 contract: parts the homeserver refused with a 4xx are
        # quarantined (skipped) and counted until a part is sent again, so a
        # systematic 4xx that silently drops every reply never shows green.
        streak = int(getattr(self._transport, "delivery_rejections_streak", 0) or 0)
        if streak >= _DELIVERY_REJECTIONS_DEGRADED:
            return "error", "outbox-rejections", streak
        head_age = signals.get("outbox_head_age_s")
        if head_age is not None and head_age > _OUTBOX_STUCK_S:
            send_failures = int(signals.get("send_failures") or 0)
            reason = f"matrix outbox stuck for {int(head_age)}s ({int(signals.get('outbox_pending') or 0)} pending)"
            if send_failures:
                reason += f"; send retrying ({signals.get('send_error') or 'network'})"
            return "error", reason, max(send_failures, 1)
        return "ok", "", 0

    # -- direct formatted send (test seam, #1957) ---------------------------

    def _supports_formatted(self) -> bool:
        """Whether the transport offers a direct ``send_formatted``.

        The production :class:`MatrixTransport` deliberately does not (#1957),
        so this is ``False`` in production and replies, interims and recovery
        texts all go through the durable outbox, which already renders
        markdown to ``formatted_body`` at send time. A direct send would
        bypass what the outbox guarantees: crash-safe idempotent delivery by
        part, the encrypted-event size budget (#1956) and the quarantine of
        parts the homeserver rejects. Only test fakes implement it; removing
        this seam (and its three call sites) is a follow-up.
        """
        return callable(getattr(self._transport, "send_formatted", None))

    async def _send_formatted(self, room_id: str, text: str) -> bool:
        """Deliver rendered HTML chunks; ``False`` leaves delivery to the plain path.

        Always ``False`` against the real transport (see
        :meth:`_supports_formatted`): the "plain path" is the outbox, which
        formats too.
        """

        transport = self._transport
        if transport is None or not self._supports_formatted():
            return False
        try:
            for chunk in chunk_text(text):
                body, formatted = render_matrix_message(chunk)
                await transport.send_formatted(room_id, body, formatted)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Matrix formatted send failed; falling back to plain text")
            return False
        return True

    # -- inbound attachments and voice (#1795, #2257) -----------------------

    async def _run_attachment(
        self, job: Mapping[str, Any], *, user_id: int, chat_id: int, room_id: str, sink: TurnSink
    ) -> Any:
        """Stage a Matrix photo/file and run it with the Telegram prompt contract (#1795).

        Decrypted files live under ``<bot_data_dir>/matrix-media`` (0600)
        only for this turn. New-media failure answers once without running
        the agent; a missing reply original is marked in the current prompt.
        """
        from telegram_bot.core.matrix import media as matrix_media
        from telegram_bot.core.matrix import voice as matrix_voice
        from telegram_bot.core.matrix.attachments import decode_attachment

        directory = self._data_dir() / matrix_media.MEDIA_DIRNAME
        paths: list[Path] = []
        body = str(job.get("body") or "")
        voice_input = False
        try:
            if job.get("attachment"):
                attachment = decode_attachment(job.get("attachment"))
                if attachment is None:
                    return _turn_result(ATTACHMENT_FAILED["invalid"], None)
                try:
                    is_voice = attachment.get("kind") == "audio" and bool(attachment.get("voice"))
                    if is_voice:
                        matrix_voice.check_configuration(self._settings)
                    path = await matrix_media.stage(self._transport, attachment, directory, self._settings)
                except matrix_media.AttachmentError as exc:
                    logger.warning("Matrix attachment unavailable reason=%s kind=%s", exc.reason, attachment.get("kind"))
                    return _turn_result(matrix_voice.VOICE_FAILURES.get(exc.reason) or ATTACHMENT_FAILED.get(exc.reason, ATTACHMENT_FAILED_DEFAULT), None)
                paths.append(path)
                caption = body if attachment.get("captioned") else ""
                if is_voice:
                    transcript, error = await self._transcribe_voice(path)
                    if error:
                        return _turn_result(error, None)
                    await sink.interim(f"🎤 Voice: {transcript}")
                    prompt = f"{caption}\n\n[Voice transcript]\n{transcript}" if caption else transcript
                    voice_input = True
                else:
                    prompt = self._attachment_prompt(path, attachment, caption)
            else:
                prompt = body
            if job.get("reply_attachment"):
                parent = decode_attachment(job.get("reply_attachment"))
                try:
                    if parent is None:
                        raise matrix_media.AttachmentError("invalid")
                    path = await matrix_media.stage(self._transport, parent, directory, self._settings)
                except matrix_media.AttachmentError as exc:
                    logger.warning("Matrix reply attachment unavailable reason=%s", exc.reason)
                    prompt = "[Reply attachment unavailable: do not infer its contents.]\n\n" + prompt
                else:
                    paths.append(path)
                    parent_prompt = self._attachment_prompt(path, parent, "Use this earlier attachment as context for the user's reply below.")
                    prompt = "[Reply context: the following attachment is the earlier message being replied to.]\n" + parent_prompt + "\n\n" + prompt
            responses: list[Any] = []
            result = await self._run_message(
                prompt, user_id=user_id, chat_id=chat_id, room_id=room_id, sink=sink,
                turn_marker=str(job.get("event_id") or ""),
                responses=responses,
            )
            if voice_input and responses:
                self._queue_voice_reply(responses[0], room_id, directory)
            return result
        finally:
            for path in paths:
                matrix_media.remove(path)

    async def _transcribe_voice(self, path: Path) -> tuple[str, str | None]:
        from telegram_bot.core.matrix import media, voice

        try:
            text = (await voice.transcribe(path, self._settings)).strip()
            if not text:
                raise ValueError("empty-transcription")
            return text, None
        except media.AttachmentError as exc:
            return "", voice.VOICE_FAILURES.get(exc.reason, voice.VOICE_FAILED)
        except Exception as exc:
            logger.warning("Matrix voice transcription failed error=%s", type(exc).__name__)
            return "", voice.VOICE_FAILED

    def _queue_voice_reply(self, response: Any, room_id: str, directory: Path) -> None:
        """Start synthesizing the voice reply *outside* the turn (#2257).

        The turn returns its finished text at once; the speech follows as a
        file filed by the parent turn's state when synthesis ends (see
        ``MatrixStore.file_for_turn``). The parent id is captured here, while
        the turn still owns ``_active_turn_id``.
        """
        from telegram_bot.core import media

        transport = self._transport
        content = str(getattr(response, "content", "") or "")
        # Opt-in (MATRIX_VOICE_REPLY, default off) until the out-of-turn path
        # has been re-reviewed (#2257 item 5).
        if not getattr(self._settings, "matrix_voice_reply", False):
            return
        if not (getattr(response, "success", True) and content.strip() and media.is_macos()):
            return
        if not callable(getattr(transport, "enqueue_voice", None)) or transport.room_kind(room_id) != "direct":
            return
        if media.voice_delivery_strategy(content) == "text_only":
            return
        parent = self._active_turn_id
        if not parent:
            return
        task = asyncio.get_running_loop().create_task(
            self._synthesize_voice_reply(content, room_id, directory, parent), name="matrix-voice-reply"
        )
        tasks = self._voice_reply_tasks()
        tasks[task] = room_id
        task.add_done_callback(lambda done: tasks.pop(done, None))

    async def _synthesize_voice_reply(self, content: str, room_id: str, directory: Path, parent: str) -> None:
        """Synthesize and file one voice reply; never touches the text answer or the turn state."""
        from telegram_bot.core.matrix import voice

        started = time.monotonic()
        outcome = "unavailable"
        try:
            # ``synthesize`` removes its private temporary directory on every
            # exit, cancellation included, and reaps the audio subprocesses.
            data = await voice.synthesize(content, self._settings, directory)
            transport = self._transport
            enqueue = getattr(transport, "enqueue_voice", None)
            if not callable(enqueue):
                outcome = "no-transport"
                return
            outcome = str(enqueue(room_id, data, key=f"voice-{parent}", after=parent) or "queued")
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as exc:
            # The complete text reply is still the parent outbox row.
            outcome = "failed:" + type(exc).__name__
        finally:
            log = logger.warning if outcome.startswith("failed") else logger.info
            log("Matrix voice reply outcome=%s elapsed=%.1fs", outcome, time.monotonic() - started)

    # -- outbound files (#2001) ---------------------------------------------

    def _enqueue_deliverables(self, room_id: str, content: str) -> None:
        """Queue the files an answer names for the room, after the answer (#2001).

        Same rule as Telegram (``core/deliverables.py``): a real file with a
        deliverable extension, under the size cap, inside ``PROJECT_ROOT``.
        Files go to *direct* rooms only — a family room gets one notice
        instead, so an owner-host file never lands where others read. Files
        outside the project root are not sent (Telegram asks with a button;
        Matrix has none) and the room is told how many. Never raises.
        ``CCC_MATRIX_SEND_FILES=0`` turns it off.
        """

        transport = self._transport
        enqueue = getattr(transport, "enqueue_file", None)
        if not content.strip() or transport is None or not callable(enqueue):
            return
        if not ExternalWaitMonitor.env_flag("CCC_MATRIX_SEND_FILES", default=True):
            return
        try:
            from telegram_bot.core import deliverables
            from telegram_bot.core import paths as path_scope
            from telegram_bot.core.matrix.transport import MAX_OUTBOUND_FILE_BYTES

            root = Path(str(getattr(self._settings, "project_root", "") or ".")).resolve()
            found = deliverables.resolve_deliverable_paths(content, root, max_bytes=MAX_OUTBOUND_FILE_BYTES)
            if not found:
                return
            inside, outside = path_scope.split_paths_by_scope(found, root)
            turn = self._active_turn_id or hashlib.sha256(content.encode()).hexdigest()[:24]
            if transport.room_kind(room_id) != "direct":
                self._deliverable_notice(transport, room_id, FILES_DIRECT_ONLY.format(count=len(found)), f"files-family-{turn}")
                return
            parent = self._active_turn_id or None
            for index, path in enumerate(inside[:MAX_FILES_PER_TURN]):
                enqueue(room_id, str(path), key=f"deliverable-{turn}-{index}", after=parent, root=str(root))
            skipped = len(outside) + max(0, len(inside) - MAX_FILES_PER_TURN)
            if skipped:
                self._deliverable_notice(transport, room_id, FILES_SKIPPED.format(count=skipped), f"files-skipped-{turn}")
        except Exception:
            logger.warning("Matrix deliverable files not queued", exc_info=True)

    @staticmethod
    def _deliverable_notice(transport: Any, room_id: str, text: str, key: str) -> None:
        # Versioned key: notice rows are permanent (see transport._file_unsent_notice).
        transport.enqueue_notice(room_id, text, key=f"{key}-{hashlib.sha256(text.encode()).hexdigest()[:12]}")
