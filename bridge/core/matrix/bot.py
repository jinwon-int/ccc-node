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
thin subclass of it, and this module re-exports every name that moved, so
existing import paths resolve to the same objects.
"""

from __future__ import annotations

# #3138 PR 2: most imports below are unused here now. They stay, so every name
# this module exported before the bot core moved still resolves to the same object.
# ruff: noqa: F401

import asyncio
import contextlib
from datetime import datetime, timezone
import functools
import hashlib
import json
import logging
import os
from pathlib import Path
import platform
import re
import secrets
import signal
import subprocess
import time
import tomllib
from typing import Any, Awaitable, Callable, Coroutine, Mapping, Optional, Sequence

from telegram_bot.contracts.transport import (  # noqa: F401 (TransportPort re-exported)
    TransportPort,
    TurnResult,
    TurnSink,
)
from telegram_bot.core import restart_handoff, send_to_user, session_resume, tool_policy
from telegram_bot.core import revert as revert_ops
from telegram_bot.core.claude_default_model import claude_default_model
from telegram_bot.core.skill_display import bounded_skills
from telegram_bot.core.memory_distill import MemoryDistillMixin
from telegram_bot.memory.distill_types import DistillTrigger
from telegram_bot.core.agent_runtime import ApprovalDecision, ApprovalRequestEvent
from telegram_bot.core.approval_audit import ApprovalAuditEvent, ApprovalAuditLedger, ApprovalAuditRecord
from telegram_bot.core.approval_contract import (
    ApprovalDisplaySnapshot,
    build_approval_snapshot,
    opaque_ref,
)
from telegram_bot.core.answer_menu import ANSWER_NEEDED_ONE, MAX_CARD_ITEMS, menu_reply_number
from telegram_bot.core.bot_danso_recovery import (
    OFFER,
    RECOVERY_TEXT_ACTIONS,
    DansoRecoveryMixin,
)
from telegram_bot.core.continuation import STATE_RUNNING, ContinuationQueue
from telegram_bot.core.continuation import default_queue_path as continuation_queue_path
from telegram_bot.core.continuation_monitor import ContinuationMonitor
from telegram_bot.core.dead_session_recovery import (
    recover_dead_session_notifications,
    run_periodic_dead_session_recovery,
)
from telegram_bot.core.external_wait import (
    ExternalWaitRegistry,
    default_active_turns_path,
    default_registry_path,
    render_waits,
)
from telegram_bot.core.external_wait_monitor import (
    DEFAULT_RESUME_DAILY_CAP,
    ExternalWaitMonitor,
    GhCliTransport,
)
from telegram_bot.core.lifecycle_loops import (
    run_health_alerts_probe,
    run_session_resource_guard,
    run_skill_candidate_collector,
)
from telegram_bot.core import owner_context  # noqa: F401 (re-exported, #3138)
# #3138 PR 3: the services moved to core.frontend.lifecycle (core.matrix.lifecycle
# re-exports them); this name stays bound to the module the bot core uses.
from telegram_bot.core.frontend import lifecycle as matrix_lifecycle
from telegram_bot.core.matrix.render import chunk_text, render_matrix_message
from telegram_bot.core.matrix.wait_status import MatrixWaitStatusMixin
from telegram_bot.core.matrix_ids import MatrixIdMap
from telegram_bot.core.claude_audience_sidecar import record_claude_turn_audience
from telegram_bot.core.memory_audience import resolve_memory_audience
from telegram_bot.core.project_chat_types import ChatResponse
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
from telegram_bot.core.session_scope import storage_key
from telegram_bot.core.turn_notices import session_start_notice_text, session_start_reason
from telegram_bot.core.turn_watchdog import DEFAULT_NOTIFY_MINUTES, TurnAgeWatchdog
from telegram_bot.core.usage import UsageSnapshot, render_usage
from telegram_bot.core.usage_meter import MODE_AUTONOMOUS, MODE_INTERACTIVE
from telegram_bot.utils.health import health_reporter
from telegram_bot.utils.provider_requirements import provider_environment_problem
from telegram_bot.utils.secure_fs import _fsync_directory
from telegram_bot.utils.orphan_reaper import (
    run_periodic_reaper,
    sweep_orphaned_claude_processes,
)

# #3138 PR 2: the bot core (``RoomFrontendBot``) and the module-level helpers and
# constants it needs live in core.frontend.room_bot now; re-export all of them.
from telegram_bot.core.frontend.room_bot import (
    _AGENT_ERROR_LABEL_MAX,
    _APPROVAL_AUDIT_DECISIONS,
    _APPROVAL_AUDIT_REASONS,
    ATTACHMENT_FAILED,
    ATTACHMENT_FAILED_DEFAULT,
    _CLAUDE_MODELS,
    _CONTINUATION_QUEUE_SLACK_S,
    _DELIVERY_REJECTIONS_DEGRADED,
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
    _NoticeApp,
    _NoticeBotPort,
    _NotificationRoute,
    _NullSink,
    _OUTBOX_STUCK_S,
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
    _SYNC_STALE_S,
    _SYNC_STARTUP_GRACE_S,
    _TRANSPORT_LOG_WITHHELD,
    TransportFactory,
    _TransportLogFilter,
    _turn_result,
)

logger = logging.getLogger(__name__)

AsyncCompletionSender = Callable[[int, int, str], Awaitable[bool]]


class MatrixBot(RoomFrontendBot):
    """Matrix frontend: ``TurnRunner`` over ``ProjectChatHandler``."""
