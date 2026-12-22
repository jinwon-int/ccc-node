"""Heartbeat / health-alerts / task-ledger settings domain (#584 P2-3).

Long-running task heartbeat, runtime health probe, and persistent task
ledger configuration extracted verbatim from ``utils/config.py``.
``Config`` inherits this mixin, so every field name, env alias, and
default behaves exactly as before.

The mixin is intentionally a plain class (no pydantic base): pydantic v2
collects annotated fields from non-model bases when building ``Config``,
which keeps the MRO simple and avoids merging multiple ``model_config``
definitions.

Standalone-config contract: this module must stay importable as a leaf of
the synthetic ``telegram_bot.utils`` package that
``tests/test_config_voice_provider.py`` builds in a fresh process, so it
may only import stdlib and pydantic.
"""

from pathlib import Path
from typing import Optional

from pydantic import Field


class HeartbeatSettingsMixin:
    """Heartbeat, health-alert, and task-ledger configuration."""

    heartbeat_enabled: bool = Field(
        default=True,
        alias="CCC_HEARTBEAT_ENABLED",
        description="Enable fail-open long-running task heartbeat messages.",
    )
    heartbeat_threshold_seconds: float = Field(
        default=5.0,
        alias="CCC_HEARTBEAT_THRESHOLD_SECONDS",
        description="Seconds before sending the first long-running task heartbeat.",
    )
    heartbeat_update_interval_seconds: float = Field(
        default=5.0,
        alias="CCC_HEARTBEAT_UPDATE_INTERVAL_SECONDS",
        description="Minimum seconds between silent heartbeat replacements at the bottom of the chat.",
    )
    heartbeat_suppress_when_streaming_progress: bool = Field(
        default=True,
        alias="CCC_HEARTBEAT_SUPPRESS_WHEN_STREAMING_PROGRESS",
        description="Suppress heartbeat while live streaming drafts recently showed progress.",
    )
    heartbeat_delete_on_done: bool = Field(
        default=True,
        alias="CCC_HEARTBEAT_DELETE_ON_DONE",
        description="Delete transient heartbeat messages when a task completes or is cancelled.",
    )
    heartbeat_store_path: Optional[Path] = Field(
        default=None,
        alias="CCC_HEARTBEAT_STORE_PATH",
        description=(
            "Optional path to the JSON registry of live heartbeat message ids. "
            "On startup the bridge deletes any survivors listed here — heartbeats "
            "from a run that was SIGTERM-killed mid-request, whose '⏳ Working' "
            "message would otherwise linger forever. Defaults to "
            "BOT_DATA_DIR/heartbeats.json."
        ),
    )
    task_ledger_path: Optional[Path] = Field(
        default=None,
        alias="CCC_TASK_LEDGER_PATH",
        description=(
            "Optional path to the persistent task ledger (Hermes-style explicit "
            "task lifecycle for bridge requests). Every request gets a record "
            "with an explicit state; the '⏳ Working' status message is a "
            "projection of it, terminal cleanup is retried until it lands, and "
            "startup reconciles records orphaned by a dead process. Defaults to "
            "BOT_DATA_DIR/tasks.json."
        ),
    )
    task_interrupted_notice: bool = Field(
        default=True,
        alias="CCC_TASK_INTERRUPTED_NOTICE",
        description=(
            "When a restart interrupts an in-flight request, edit its status "
            "message into a short 'interrupted — please resend' notice instead "
            "of deleting it silently. Set false to delete."
        ),
    )
    heartbeat_stall_seconds: float = Field(
        default=300.0,
        alias="CCC_HEARTBEAT_STALL_SECONDS",
        description=(
            "Show 'Waiting for progress' when no runtime event has arrived for "
            "this many seconds. Keep updating elapsed time and the age of the "
            "last report; suppress the ETA until events resume. Long tasks and "
            "single tool calls can legitimately be silent, so inactivity does "
            "not delete their heartbeat or terminate work. Terminal cleanup and "
            "startup reconciliation still handle completed/interrupted requests. "
            "Set 0 to disable the waiting indicator, not the heartbeat."
        ),
    )
    health_alerts_enabled: bool = Field(
        default=True,
        alias="CCC_HEALTH_ALERTS_ENABLED",
        description=(
            "Run the detection-only runtime health probe (#389): every interval "
            "it exports session-liveness, heartbeat-age, notification-backlog, "
            "and orphan-child signals to health.json and evaluates alert "
            "thresholds. Alerts are queued through the owner-only push-notifier "
            "spool, so a real Telegram send additionally requires "
            "CCC_PUSH_ENABLED; with push disabled alerts surface in logs and "
            "health.json only."
        ),
    )
    health_alerts_interval_seconds: float = Field(
        default=60.0,
        alias="CCC_HEALTH_ALERTS_INTERVAL_SECONDS",
        description="Seconds between runtime health probe ticks.",
    )
    health_alerts_cooldown_seconds: float = Field(
        default=1800.0,
        alias="CCC_HEALTH_ALERTS_COOLDOWN_SECONDS",
        description=(
            "Per-alert-code cooldown: a persistent condition re-alerts only "
            "after this long (a cleared condition re-arms immediately)."
        ),
    )
    alert_heartbeat_age_factor: float = Field(
        default=1.0,
        alias="CCC_ALERT_HEARTBEAT_AGE_FACTOR",
        description=(
            "Alert when the oldest in-flight request exceeds this multiple of "
            "CLAUDE_PROCESS_TIMEOUT — nothing should outlive its own request "
            "lifetime (#307 regression guard). 0 disables this check."
        ),
    )
    alert_max_pending_notifications: int = Field(
        default=10,
        alias="CCC_ALERT_MAX_PENDING_NOTIFICATIONS",
        description="Alert when the push-notifier spool backlog reaches this size.",
    )
    alert_max_orphan_children: int = Field(
        default=1,
        alias="CCC_ALERT_MAX_ORPHAN_CHILDREN",
        description="Alert when at least this many orphan node-claude processes survive.",
    )
    terminal_stall_seconds: float = Field(
        default=300.0,
        alias="CCC_TERMINAL_STALL_SECONDS",
        description=(
            "Release a request whose agent produced answer text but whose "
            "terminal event (Claude ResultMessage / provider completion) never "
            "arrives (#411 C). After this many seconds of total stream silence "
            "following the last assistant text — with no tool running and no "
            "approval pending — the buffered text is delivered once with a "
            "stall notice, the turn is interrupted, and the conversation FIFO "
            "is released so queued messages proceed. Without it the request "
            "would hold the conversation until the full process timeout "
            "(default 21660s). Thinking or tool input that Claude is still "
            "generating is not silence, although nothing is shown (#3300). Set 0 "
            "to disable and fall back to the process timeout only. Under the "
            "danso provider this value is a minimum: "
            "the effective grace is raised to CCC_DANSO_PROVIDER_TIMEOUT_SECONDS "
            "x 4 bounded wire attempts + 90s, because a non-streaming model "
            "request is silent until it answers (#1913)."
        ),
    )
    delegated_task_stall_seconds: float = Field(
        default=7200.0,
        alias="CCC_DELEGATED_TASK_STALL_SECONDS",
        gt=0,
        allow_inf_nan=False,
        description=(
            "Hard upper bound for one provider turn's oldest active delegated "
            "local-agent/workflow task. This is distinct from the short "
            "CCC_TERMINAL_STALL_SECONDS guard: delegated lifecycle activity "
            "suppresses that ordinary missing-terminal timer, but never extends "
            "this oldest-task deadline. The value must remain below "
            "CLAUDE_PROCESS_TIMEOUT."
        ),
    )
    approval_stall_seconds: float = Field(
        default=120.0,
        alias="CCC_APPROVAL_STALL_SECONDS",
        ge=0,
        allow_inf_nan=False,
        description=(
            "Fail and release an admitted turn when a provider approval request "
            "remains pending for this many wall-clock seconds. The stalled "
            "session and approval UI are closed before the conversation FIFO is "
            "released, so a late button cannot resume an abandoned turn. This "
            "deadline is separate from the terminal-text stall guard and does "
            "not bound a tool that is genuinely running. Set 0 to disable and "
            "fall back to the full process timeout."
        ),
    )
    turn_admission_retries: int = Field(
        default=1,
        alias="CCC_TURN_ADMISSION_RETRIES",
        ge=0,
        le=3,
        description=(
            "Extra attempts for a turn the provider never answered, when the "
            "failure looks transient. Covers two shapes: a turn the provider "
            "never admitted (no stderr at all, or a network/timeout class) and "
            "an `empty-completion` turn that finished normally with zero "
            "user-visible text. Auth, rate-limit, TLS, OOM and coalesced "
            "classes are never retried. Each retry runs on "
            "turn_admission_retry_timeout_seconds, not the full admission "
            "grace, so the worst case stays bounded. Set 0 to fail on the "
            "first stall."
        ),
    )
    turn_admission_retry_timeout_seconds: float = Field(
        default=60.0,
        alias="CCC_TURN_ADMISSION_RETRY_TIMEOUT_SECONDS",
        ge=0,
        allow_inf_nan=False,
        description=(
            "First-event deadline for a retried turn. Deliberately far below "
            "the initial grace: a provider that already went silent once has "
            "to prove it is back quickly, and spending the full grace twice is "
            "what made a 300s deadline feel like a 600s hang. 0 disables the "
            "retry regardless of turn_admission_retries."
        ),
    )
    silent_turn_stall_seconds: float = Field(
        default=900.0,
        alias="CCC_SILENT_TURN_STALL_SECONDS",
        ge=0,
        allow_inf_nan=False,
        description=(
            "Release an admitted request whose agent has never produced answer "
            "text and whose stream has been completely silent for this many "
            "seconds with no tool running, no approval pending and no delegated "
            "task active (#2442). CCC_TURN_ADMISSION_TIMEOUT_SECONDS is already "
            "satisfied once any event (for example an approval request) reaches "
            "the turn, and CCC_TERMINAL_STALL_SECONDS only arms after text, so "
            "this is the bound between them; it is deliberately longer than "
            "either because a slow first token must not be cut. Thinking or tool "
            "input that Claude is still generating is not silence (#3300). Set 0 "
            "to disable and fall back to the full process timeout."
        ),
    )
    turn_admission_timeout_seconds: float = Field(
        default=300.0,
        alias="CCC_TURN_ADMISSION_TIMEOUT_SECONDS",
        ge=0,
        allow_inf_nan=False,
        description=(
            "Fail and release a request when its provider turn produces no first "
            "event within this many seconds. This bounds waits behind a leaked "
            "per-session turn lock and provider query/admission hangs that the "
            "terminal-stall guard cannot see because no answer text exists yet. "
            "The live session is interrupted before its iterator is closed so a "
            "late provider result cannot keep the conversation FIFO pinned. A turn "
            "submitted while the provider is working on an autonomous run is not "
            "failed while that run shows progress; a silent run gets "
            "CCC_SILENT_TURN_STALL_SECONDS, and after it ends this bound counts "
            "from there (#3274). While Claude generates thinking or tool input "
            "before that first event, the bound counts from the last sign of "
            "generation (#3300). Set 0 to disable and fall back to the full "
            "process timeout."
        ),
    )
    heartbeat_duration_log_enabled: bool = Field(
        default=True,
        alias="CCC_HEARTBEAT_DURATION_LOG_ENABLED",
        description="Append local request duration samples for later heartbeat forecasts.",
    )
    heartbeat_duration_log_path: Optional[Path] = Field(
        default=None,
        alias="CCC_HEARTBEAT_DURATION_LOG_PATH",
        description="Optional JSONL duration log path. Defaults to BOT_DATA_DIR/duration.jsonl.",
    )
    heartbeat_duration_log_max_lines: int = Field(
        default=10000,
        alias="CCC_HEARTBEAT_DURATION_LOG_MAX_LINES",
        description="Maximum JSONL duration samples to retain locally.",
    )
    heartbeat_forecast_enabled: bool = Field(
        default=True,
        alias="CCC_HEARTBEAT_FORECAST_ENABLED",
        description=(
            "Show a remaining-time ETA in heartbeat messages. Recomputed every "
            "heartbeat tick as the conditional median of past request durations "
            "that exceed the current elapsed time (so it tracks long-running "
            "tasks instead of going stale); hidden when too few comparable "
            "samples remain."
        ),
    )
    heartbeat_forecast_min_samples: int = Field(
        default=10,
        alias="CCC_HEARTBEAT_FORECAST_MIN_SAMPLES",
        description="Minimum local duration samples required before showing a forecast.",
    )
