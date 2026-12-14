"""Re-export of the room frontends' background services (#1825; moved in #3138 PR 3).

The rapid-crash budget, task-ledger reconciliation, turn-stall probe and
webhook nudge builder serve both room frontends (「한데」 and Matrix), so they
live in :mod:`telegram_bot.core.frontend.lifecycle` now. This module keeps the
old import path working: every name resolves to the same object there.
"""

from __future__ import annotations

from telegram_bot.core import crash_policy  # noqa: F401 (re-exported, #3138)
from telegram_bot.core.frontend.lifecycle import (  # noqa: F401 (re-exported, #3138)
    CRASH_BUDGET_FILENAME,
    CRASH_LOOP_ALERT_CODE,
    CRASH_LOOP_RECOVERED_ALERT_CODE,
    MATRIX_NUDGE_PORT_ENV,
    CrashBudget,
    CrashDecision,
    CrashRecovery,
    build_turn_stall_probe,
    build_webhook_nudge_server,
    crash_loop_alert,
    crash_loop_recovered_alert,
    logger,
    reconcile_task_ledger,
)

__all__ = [
    "CRASH_BUDGET_FILENAME",
    "CRASH_LOOP_ALERT_CODE",
    "CRASH_LOOP_RECOVERED_ALERT_CODE",
    "CrashBudget",
    "CrashDecision",
    "CrashRecovery",
    "MATRIX_NUDGE_PORT_ENV",
    "build_turn_stall_probe",
    "build_webhook_nudge_server",
    "crash_loop_alert",
    "crash_loop_recovered_alert",
    "reconcile_task_ledger",
]
