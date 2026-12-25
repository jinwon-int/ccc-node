import json
import math
import re
import os
from collections.abc import Mapping
from contextvars import ContextVar
from pathlib import Path
from typing import Annotated, Any, Literal, Optional, List
from dotenv import dotenv_values
from pydantic import Field, PrivateAttr, SecretStr, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from telegram_bot.runtime_config_check import (
    DEFAULT_CLAUDE_MAX_BUFFER_SIZE,
    DEFAULT_PROCESS_TIMEOUT_SECONDS,
    MAX_CLAUDE_MAX_BUFFER_SIZE,
    MIN_CLAUDE_MAX_BUFFER_SIZE,
    validate_timeout_invariant,
    validate_web_mcp_invariant,
)
from telegram_bot.utils.session_resource_guard import (
    default_session_tree_rss_limit_mb,
)
from telegram_bot.utils.settings_heartbeat import HeartbeatSettingsMixin
from telegram_bot.utils.settings_memory import MemorySettingsMixin
from telegram_bot.utils.settings_voice import VoiceSettingsMixin
from telegram_bot.utils.channel_environment import drop_blank_channel_selection
from telegram_bot.utils.wrapper_environment import select_wrapper_environment
from telegram_bot.utils.dotenv_fallback import select_operational_values

BOT_PACKAGE_DIR = Path(__file__).resolve().parent.parent

# Compatibility defaults for direct ``Config(...)`` construction. Runtime
# settings are loaded lazily below; importing this module must not require a
# project root or touch the process environment.
PROJECT_ROOT = Path(os.environ.get("PROJECT_ROOT", os.curdir)).resolve()
BOT_DATA_DIR = PROJECT_ROOT / ".telegram_bot"
ENV_FILE_PATH = BOT_DATA_DIR / ".env"  # project config (priority)
BOT_ENV_FILE_PATH = BOT_PACKAGE_DIR / ".env"  # global fallback (e.g. CLAUDE_CLI_PATH)

_PLACEHOLDER_TOKENS = {"your_bot_token_here", ""}
_IMPORT_ENV = dict(os.environ)

# ``Settings.load`` computes the full precedence chain (process env > project
# .env > package fallback .env) itself and validates the merged mapping.
# pydantic-core invokes the custom ``BaseSettings.__init__`` even from
# ``model_validate``, so without intervention that validation would ALSO
# consult ``os.environ`` and the import-time ``model_config.env_file`` —
# silently leaking machine state (e.g. a live node's project ``.env`` or an
# operator's exported profile) into loads that passed explicit ``environ`` /
# ``bot_env_file`` arguments. While this flag is set,
# ``settings_customise_sources`` keeps only the init source, so ``load``
# validates exactly the values it merged. Direct ``Config(...)`` construction
# is unaffected.
_LOAD_EXPLICIT_VALUES_ONLY: ContextVar[bool] = ContextVar(
    "ccc_config_load_explicit_values_only", default=False
)

LOGS_DIR = BOT_DATA_DIR / "logs"
SESSION_STORE_PATH = BOT_DATA_DIR / "sessions.json"
CLAUDE_SETTINGS_PATH = Path.home() / ".claude" / "settings.json"


# MemorySettingsMixin completes the #584 P2-3 domain split. Keep Config's
# existing docstring stable because pydantic exports it as JSON Schema metadata.
# Daily autonomous token allowance per provider (input+output). Mirrored by
# scripts/ccc_doctor.py USAGE_BUDGET_TOKENS_DEFAULT; a test pins the two equal.
USAGE_BUDGET_TOKENS_DEFAULT = 2_000_000

# Native Danso measures the exact serialized request, including injected system
# context and tool schemas. Keep enough headroom for the largest normal CCC
# memory snapshot instead of making the default impossible before dispatch.
#
# No default is forwarded any more (#1913): when the flag is omitted, Danso
# derives the threshold from the selected provider/model request budget
# (`floor(context_tokens * 70%) * bytes_per_token - 32 KiB`; glm-5.3-flash is
# 527,232). The former 128 KiB default forced compaction at roughly 32k tokens
# on a 200k-token model, so long turns spent most of their requests
# re-summarising and re-reading. An explicit override still wins.


class Config(
    MemorySettingsMixin,
    VoiceSettingsMixin,
    HeartbeatSettingsMixin,
    BaseSettings,
):
    """Bot configuration.

    Domain field clusters live in per-domain mixins (#584 P2-3):
    ``VoiceSettingsMixin`` (whisper + Volcengine ASR) and
    ``HeartbeatSettingsMixin`` (heartbeat / health alerts / task ledger).
    pydantic v2 collects their annotated fields and validators through the
    MRO, so aliases, defaults, and validation behavior are unchanged.
    """

    model_config = SettingsConfigDict(
        env_prefix="",
        env_file=[str(ENV_FILE_PATH), str(BOT_ENV_FILE_PATH)],
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        if _LOAD_EXPLICIT_VALUES_ONLY.get():
            # ``load`` already merged every permitted source explicitly; do not
            # let pydantic-settings read os.environ or the import-time env_file.
            return (init_settings,)
        return (init_settings, env_settings, dotenv_settings, file_secret_settings)

    @classmethod
    def load(
        cls,
        *,
        project_root: Path | str | None = None,
        environ: Mapping[str, str] | None = None,
        bot_env_file: Path | str | None = None,
    ) -> "Config":
        """Load settings without mutating the process environment.

        Precedence is explicit: process environment, project ``.env``, then the
        package fallback ``.env``. Only these three sources are consulted: a
        call with explicit ``environ`` / ``bot_env_file`` is hermetic and never
        reads ambient machine state (see ``_LOAD_EXPLICIT_VALUES_ONLY``). The
        fallback location may be redirected with ``CCC_BOT_ENV_FILE`` in the
        effective environment (used by subprocess tests to isolate a node's
        real package ``.env``); ``bot_env_file`` still wins when passed.
        """
        # #2177: a provider child of a frontend carries blank selection keys
        # (CCC_CHANNEL="" ...) because its transport could not delete them.
        # Blank means unset, so a tool-shell load resolves the default channel.
        process_values = drop_blank_channel_selection(
            os.environ if environ is None else environ
        )
        root_value = project_root if project_root is not None else process_values.get("PROJECT_ROOT")
        if root_value is None or not str(root_value).strip():
            raise ValueError("PROJECT_ROOT must be non-empty to load runtime settings")
        root = Path(root_value).expanduser().resolve()
        fallback_path = Path(
            bot_env_file or process_values.get("CCC_BOT_ENV_FILE") or BOT_ENV_FILE_PATH
        ).expanduser()
        project_path = root / ".telegram_bot" / ".env"

        fallback_values = {
            key: value
            for key, value in dotenv_values(fallback_path).items()
            if value is not None
        }
        project_values = {
            key: value
            for key, value in dotenv_values(project_path).items()
            if value is not None
        }
        process_token = process_values.get("TELEGRAM_BOT_TOKEN")
        fallback_has_token = "TELEGRAM_BOT_TOKEN" in fallback_values
        if process_token in _PLACEHOLDER_TOKENS:
            process_values.pop("TELEGRAM_BOT_TOKEN", None)
            if fallback_has_token:
                project_values.pop("TELEGRAM_BOT_TOKEN", None)
        elif (
            project_values.get("TELEGRAM_BOT_TOKEN") in _PLACEHOLDER_TOKENS
            and fallback_has_token
        ):
            project_values.pop("TELEGRAM_BOT_TOKEN", None)
        merged = {**fallback_values, **project_values, **process_values}

        values: dict[str, Any] = {}
        for name, field in cls.model_fields.items():
            environment_name = field.alias or name.upper()
            if environment_name in merged:
                values[field.alias or name] = merged[environment_name]

        # A second frontend on the same project root (CCC_CHANNEL=matrix) runs
        # with its own BOT_DATA_DIR so pid/health/session files never collide
        # with the Telegram bridge; logs and the session store follow it
        # unless they are overridden explicitly.
        data_dir = Path(values.get("bot_data_dir") or root / ".telegram_bot")
        home = Path(process_values.get("HOME", str(Path.home()))).expanduser()
        claude_root = Path(process_values.get("CCC_CLAUDE_DIR", str(home / ".claude"))).expanduser()
        values["project_root"] = root
        values.setdefault("bot_data_dir", data_dir)
        values.setdefault("logs_dir", data_dir / "logs")
        values.setdefault("session_store_path", data_dir / "sessions.json")
        values.setdefault("claude_settings_path", claude_root / "settings.json")
        values.setdefault("CCC_CODEX_CLI_PATH", str(claude_root / "hooks" / "ccc-codex"))
        values.setdefault(
            "CCC_CODEX_MEMORY_MATERIALIZER_PATH",
            str(claude_root / "hooks" / "ccc_codex_memory.py"),
        )
        values.setdefault(
            "CCC_PUSH_SPOOL", home / ".claude" / "state" / "telegram-spool"
        )
        token = _LOAD_EXPLICIT_VALUES_ONLY.set(True)
        try:
            loaded = cls.model_validate(values)
        finally:
            _LOAD_EXPLICIT_VALUES_ONLY.reset(token)
        # #1771: wrapper-only keys are not settings fields; keep the allowlisted
        # subset of the merged sources so spawn sites can hand it to children.
        loaded._wrapper_environment = select_wrapper_environment(merged)
        # #2841: the .env layers only (process values are read live), reduced
        # to non-credential CCC_* names, for the os.environ-only operational
        # switches; installed by the entry point, never exported.
        loaded._dotenv_operational = select_operational_values(
            {**fallback_values, **project_values}
        )
        return loaded

    _wrapper_environment: dict[str, str] = PrivateAttr(default_factory=dict)
    _dotenv_operational: dict[str, str] = PrivateAttr(default_factory=dict)

    def dotenv_operational_environment(self) -> dict[str, str]:
        """Return the ``CCC_*`` operational keys of the ``.env`` layers (#2841).

        Project ``.env`` overrides the package fallback; the process
        environment is deliberately absent because ``dotenv_fallback.lookup``
        consults it first, live.
        """

        return dict(self._dotenv_operational)

    def wrapper_environment(self) -> dict[str, str]:
        """Return the allowlisted wrapper-only keys from the merged sources.

        ``load`` never exports to ``os.environ``; the ccc-piri / ccc-codex
        wrappers read these keys only from their process environment, so every
        spawn site adds them explicitly (see ``utils/wrapper_environment``).
        """

        return dict(self._wrapper_environment)

    agent_provider: Literal["claude", "codex", "crush", "piri", "danso", "grok"] = Field(
        default="claude",
        alias="CCC_AGENT_PROVIDER",
        description="Agent provider used by ProjectChat.",
    )
    # Chat frontend (#1780). "telegram" is the historical bridge; "matrix"
    # runs the same ProjectChatHandler behind the E2EE Matrix transport
    # (family messenger). The channel name also namespaces private memory
    # audiences (ProjectChatHandler.memory_route).
    channel: Literal["telegram", "matrix", "hande"] = Field(
        default="telegram",
        alias="CCC_CHANNEL",
        description=(
            "Chat frontend: Telegram bot (default), the E2EE Matrix frontend, or the "
            "「한데」 native-relay responder frontend (#2380)."
        ),
    )
    # 「한데」 frontend (#2380 PR-2): the bridge serves the native relay bot's
    # responder socket (FLEET-WORKER port). Private JSON config, see
    # docs/hande-frontend.md. CCC_HANDE_SOCKET_PATH overrides the config's
    # socket_path (systemd LISTEN_FDS wins over both).
    hande_config_path: Optional[Path] = Field(
        default=None,
        alias="CCC_HANDE_CONFIG_PATH",
        description="Private (0600) JSON config for CCC_CHANNEL=hande.",
    )
    hande_socket_path: Optional[Path] = Field(
        default=None,
        alias="CCC_HANDE_SOCKET_PATH",
        description="Unix socket the native relay bot connects to (overrides the config).",
    )
    matrix_config_path: Optional[Path] = Field(
        default=None,
        alias="CCC_MATRIX_CONFIG_PATH",
        description=(
            "Private (0600) JSON config for the Matrix frontend: homeserver, bot account/"
            "device/token, pickle key, state directory, owner, rooms and pinned devices."
        ),
    )
    matrix_initialize: bool = Field(
        default=False,
        alias="CCC_MATRIX_INITIALIZE",
        description=(
            "One-shot: create the Matrix bot device's crypto store, upload keys, pin devices "
            "and gate rooms, then exit. Run once for a new bot account; never leave it set."
        ),
    )
    matrix_startup_banner: bool = Field(
        default=True,
        alias="CCC_MATRIX_STARTUP_BANNER",
        description=(
            "Post a one-line startup notice (node · provider · model · effort · rev) to the "
            "owner's direct rooms when the Matrix frontend starts."
        ),
    )
    # #3138 PR 6: the channel-neutral name, read by both room frontends
    # (「한데」, Matrix). None = unset, so CCC_MATRIX_STARTUP_BANNER still
    # decides (core/frontend/switches.py startup_banner_enabled).
    room_startup_banner: Optional[bool] = Field(
        default=None,
        alias="CCC_ROOM_STARTUP_BANNER",
        description=(
            "Room frontends (hande, matrix): post the one-line startup notice to the owner's "
            "direct rooms. Wins over CCC_MATRIX_STARTUP_BANNER when set; unset = that value."
        ),
    )
    grok_matrix_family_rooms: bool = Field(
        default=False,
        alias="CCC_GROK_MATRIX_FAMILY_ROOMS",
        description=(
            "Grok provider only: also serve the config's family_rooms to the owner and "
            "family_users (mention-gated by the transport). Every admitted family prompt "
            "enters the one owner Grok conversation. Off refuses a family config at startup."
        ),
    )

    @model_validator(mode="after")
    def validate_matrix_channel(self):
        if self.channel == "matrix" and self.matrix_config_path is None:
            raise ValueError("CCC_CHANNEL=matrix requires CCC_MATRIX_CONFIG_PATH.")
        if self.channel == "hande" and self.hande_config_path is None:
            raise ValueError("CCC_CHANNEL=hande requires CCC_HANDE_CONFIG_PATH.")
        return self
    grok_ssh_destination: Optional[str] = Field(default=None, alias="CCC_GROK_SSH_DESTINATION")
    grok_bot_id: Optional[str] = Field(default=None, alias="CCC_GROK_BOT_ID")
    grok_owner_id: Optional[int] = Field(default=None, gt=0, alias="CCC_GROK_OWNER_ID")
    grok_telegram_bot_id: Optional[int] = Field(default=None, gt=0, alias="CCC_GROK_TELEGRAM_BOT_ID")
    grok_journal_path: Optional[Path] = Field(default=None, alias="CCC_GROK_JOURNAL_PATH")
    grok_host_versions: Optional[str] = Field(
        default=None,
        alias="CCC_GROK_HOST_VERSIONS",
        description=(
            "Accepted Grok host build ids beyond the baseline pin: a comma-separated list, "
            "or 'any' to qualify by the capability contract alone (the host self-updates while idle)."
        ),
    )
    codex_cli_path: str = Field(
        default_factory=lambda: str(Path.home() / ".claude" / "hooks" / "ccc-codex"),
        alias="CCC_CODEX_CLI_PATH",
        description="ccc-node Codex launcher path.",
    )
    crush_cli_path: str = Field(
        default="crush",
        alias="CCC_CRUSH_CLI_PATH",
        description="crush executable used to spawn the crush server (#926).",
    )
    crush_config_path: Optional[str] = Field(
        default=None,
        alias="CCC_CRUSH_CONFIG",
        description=(
            "Fleet-managed crushrc staged into the crush server's config "
            "directory (#938). Defaults to crush/crushrc.readonly in this "
            "repo. Without it the crush server starts with no providers at "
            "all — CRUSH_GLOBAL_CONFIG is the only path that carries the "
            "provider definitions and the read-only permission set."
        ),
    )
    crush_model: Optional[str] = Field(
        default=None,
        alias="CCC_CRUSH_MODEL",
        description=(
            "Default crush workspace model in provider/model form (e.g. "
            "kimi/k3), applied when a turn does not choose a model explicitly. "
            "Without it crush falls back to its built-in provider default, "
            "which can silently route to an unintended backend (#926)."
        ),
    )
    piri_cli_path: str = Field(
        default="piri",
        alias="CCC_PIRI_CLI_PATH",
        description="Piri launcher path used for headless RPC sessions.",
    )
    danso_sandbox: Literal["host", "bubblewrap"] = Field(default="host", alias="CCC_DANSO_SANDBOX")
    danso_cli_path: str = Field(default="danso", alias="CCC_DANSO_CLI_PATH")
    danso_tool_home: Optional[str] = Field(
        default=None,
        alias="CCC_DANSO_TOOL_HOME",
        description=(
            "Optional absolute host-only HOME for native development tools. "
            "The provider/context HOME remains the private Danso state HOME."
        ),
    )
    danso_mcp_config: Optional[str] = Field(
        default=None,
        alias="CCC_DANSO_MCP_CONFIG",
        description=(
            "Optional absolute path of a private (0600) mcpServers JSON file outside the "
            "workspace. Host-only; gives Danso the mcp_describe and mcp_call tools."
        ),
    )
    danso_auth_mode: Literal["api-key", "chatgpt", "zai"] = Field(default="api-key", alias="CCC_DANSO_AUTH_MODE")
    zai_api_key: Optional[str] = Field(
        repr=False, default=None,
        description="Z.AI API key for the Danso GLM provider (zai auth mode)")
    danso_glm_base_url: Optional[str] = Field(
        default=None, alias="DANSO_GLM_BASE_URL",
        description="Explicit GLM API base; wins over DANSO_GLM_ENDPOINT but must not contradict it")
    danso_glm_endpoint: Optional[Literal["general", "coding"]] = Field(
        default=None, alias="DANSO_GLM_ENDPOINT",
        description="GLM endpoint preset: general | coding (default general)")
    danso_glm_thinking: Optional[Literal["enabled", "disabled", "omit"]] = Field(
        default=None, alias="DANSO_GLM_THINKING",
        description="GLM thinking body field: enabled | disabled | omit (danso default enabled). "
                    "omit sends no field, for OpenAI-compatible GLM hosts such as Venice "
                    "that reject Z.AI's vendor extension; needs a danso build with omit")
    danso_chatgpt_auth_file: Optional[str] = Field(default=None, alias="DANSO_CHATGPT_AUTH_FILE")
    danso_chatgpt_base_url: Optional[str] = Field(default=None, alias="DANSO_CHATGPT_BASE_URL")
    danso_state_dir: Optional[str] = Field(default=None, alias="CCC_DANSO_STATE_DIR")
    danso_workspace: Optional[str] = Field(default=None, alias="CCC_DANSO_WORKSPACE")
    danso_model: str = Field(default="gpt-6-astra", min_length=1, alias="CCC_DANSO_MODEL")
    danso_effort: Literal["low", "medium", "high", "xhigh", "max"] = Field(
        default="medium", alias="CCC_DANSO_EFFORT")
    danso_base_url: Optional[str] = Field(default=None, alias="DANSO_OPENAI_BASE_URL")
    danso_timeout_seconds: int = Field(default=3600, ge=1, le=3600, alias="CCC_DANSO_TIMEOUT_SECONDS")
    danso_provider_timeout_seconds: int = Field(default=180, ge=1, le=300,
                                              alias="CCC_DANSO_PROVIDER_TIMEOUT_SECONDS")
    danso_max_turns: int = Field(default=64, ge=1, le=128, alias="CCC_DANSO_MAX_TURNS")
    danso_max_output_tokens: int = Field(default=16384, ge=256, le=131072,
                                         alias="CCC_DANSO_MAX_OUTPUT_TOKENS")
    danso_compact_at_bytes: Optional[int] = Field(
        default=None, ge=8192, le=393216, alias="CCC_DANSO_COMPACT_AT_BYTES",
        description="Explicit native compaction threshold in serialized bytes; unset lets Danso "
                    "use its provider/model default (#1913).")
    danso_fleet_rules: bool = Field(
        default=True, alias="CCC_DANSO_FLEET_RULES",
        description="Install the repo's managed fleet operating rules as "
                    "<danso HOME>/.pi/agent/AGENTS.md, which Danso reads at every session "
                    "start (PR merge policy: self-serve cross-account approval, bounded "
                    "waiting). An operator-written AGENTS.md without the managed marker is "
                    "never overwritten.")
    danso_operator_rules_files: Optional[str] = Field(
        default=None, alias="CCC_DANSO_OPERATOR_RULES_FILES",
        description="Absolute paths (os.pathsep-separated) of operator instruction files the "
                    "bridge appends after the managed fleet rules in <danso HOME>/.pi/agent/"
                    "AGENTS.md at every start (#3167), e.g. node rules converted from CLAUDE.md "
                    "and output-styles/ccc-report.md. Read owner-only; a leading YAML front "
                    "matter is dropped; unsafe, missing or over-budget files are skipped with "
                    "a warning. Requires CCC_DANSO_FLEET_RULES (the default).")
    danso_provider_stream: bool = Field(
        default=False, alias="CCC_DANSO_PROVIDER_STREAM",
        description="Forward DANSO_PROVIDER_STREAM=1 so the native provider adapters use SSE "
                    "(danso #109 opt-in). Without it a long generation sends no bytes until it "
                    "finishes, which the header timeout and the terminal-stall probe both read as "
                    "a dead turn (#1913).")
    # Long tasks are the default; operators can explicitly select ordinary mode.
    # The ordinary-mode deadline remains separate from the cumulative task limit.
    danso_progress_enabled: bool = Field(
        default=True,
        alias="CCC_DANSO_PROGRESS_ENABLED",
        description="Deliver completed Danso interim messages and tool progress when the CLI supports JSONL.",
    )
    danso_long_task_enabled: bool = Field(
        default=True,
        alias="CCC_DANSO_LONG_TASK_ENABLED",
        description="Use the native Danso long-task state machine; default on.",
    )
    danso_long_task_timeout_seconds: int = Field(
        default=21600,
        ge=1,
        le=21600,
        alias="CCC_DANSO_LONG_TASK_TIMEOUT_SECONDS",
        description=(
            "Native long-task cumulative active-runtime limit, excluding operator pauses, "
            "at most six hours."
        ),
    )
    # 2026-09-18 operator decision: long tasks run unattended by default, so
    # the full-run budgets default to their safety ceilings; the env keys may
    # still lower them per task.
    danso_task_stage_requests: int = Field(
        default=1024,
        ge=1,
        le=1024,
        alias="CCC_DANSO_TASK_STAGE_REQUESTS",
        description=(
            "Target provider requests in one native long-task stage; safe-boundary "
            "compaction may consume additional bounded requests."
        ),
    )
    danso_task_max_requests: int = Field(
        default=2048,
        ge=1,
        le=2048,
        alias="CCC_DANSO_TASK_MAX_REQUESTS",
        description="Cumulative provider-request budget for one native long task (up to 2048).",
    )
    danso_task_max_tokens: int = Field(
        default=25_000_000,
        ge=1,
        le=25_000_000,
        alias="CCC_DANSO_TASK_MAX_TOKENS",
        description="Cumulative reported-token budget for one native long task (up to 25M).",
    )
    danso_task_repeat_limit: int = Field(
        default=3,
        ge=2,
        le=8,
        alias="CCC_DANSO_TASK_REPEAT_LIMIT",
        description="Native long-task repeated identical tool-batch safety limit.",
    )
    danso_task_pause_after_stage: Optional[int] = Field(
        default=None,
        ge=1,
        le=2048,
        alias="CCC_DANSO_TASK_PAUSE_AFTER_STAGE",
        description="Optional native pause point for staged long-task testing/resume.",
    )
    usage_budget_tokens_danso: int = Field(default=0, ge=0, alias="CCC_USAGE_BUDGET_TOKENS_DANSO")
    usage_recovery_reserve_percent: int = Field(
        default=0, ge=0, le=50, alias="CCC_USAGE_RECOVERY_RESERVE_PERCENT",
        description="Share of the finite autonomous cap reserved for explicit recovery work",
    )

    usage_meter_enabled: bool = Field(
        default=True,
        alias="CCC_USAGE_METER_ENABLED",
        description=(
            "Durable node-local usage metering (#388): body-free token/request "
            "counters per KST day x provider x interactive/autonomous mode in "
            ".telegram_bot/usage-meter.json. Metering never blocks turns."
        ),
    )
    span_ledger_enabled: bool = Field(
        default=True,
        alias="CCC_SPAN_LEDGER_ENABLED",
        description=(
            "Body-free per-turn and per-tool-call spans with OTel GenAI attribute names (#2684) in "
            ".telegram_bot/spans/YYYY-MM-DD.jsonl. Also off when "
            "CCC_USAGE_METER_ENABLED=false. Span writes never block turns."
        ),
    )
    span_retention_days: int = Field(
        default=14,
        ge=1,
        le=366,
        alias="CCC_SPAN_RETENTION_DAYS",
        description="Days of span day files kept before the daily prune deletes them.",
    )
    usage_budget_tokens_claude: int = Field(
        # Fleet default since 2026-09-02: a finite daily autonomous allowance so
        # provider-neutral distill and wakeups are not fail-closed on every node
        # (doctor "distill extractor ... autonomous spend fail-closed" 10/12 on
        # the 2026-09-02 sweep). Keep in sync with USAGE_BUDGET_TOKENS_DEFAULT
        # in scripts/ccc_doctor.py. 0 disables the budget again.
        default=USAGE_BUDGET_TOKENS_DEFAULT,
        ge=0,
        alias="CCC_USAGE_BUDGET_TOKENS_CLAUDE",
        description=(
            "Daily Claude autonomous token budget (input+output) for the usage "
            "meter. 0 disables the budget. Interactive usage remains metered "
            "but does not consume this allowance. Crossing warn/enforce "
            "thresholds raises one alert each per day; enforce blocks "
            "autonomous spend only."
        ),
    )
    usage_budget_tokens_codex: int = Field(
        # Same fleet default as Claude (see usage_budget_tokens_claude).
        default=USAGE_BUDGET_TOKENS_DEFAULT,
        ge=0,
        alias="CCC_USAGE_BUDGET_TOKENS_CODEX",
        description=(
            "Daily Codex autonomous token budget (input+output) for the usage "
            "meter. 0 disables the budget. Interactive usage remains metered "
            "but does not consume this allowance. Crossing warn/enforce "
            "thresholds raises one alert each per day; enforce blocks "
            "autonomous spend only."
        ),
    )
    usage_budget_tokens_piri: int = Field(
        # Fleet default since 2026-09-18: 0 (cap disabled, metering stays on).
        # Piri meters request counts rather than normalized token usage, and its
        # legitimate daily autonomous volume saturated the shared 2M default
        # (nosuk: a warn alert every day; enforce clipped normal operation at
        # 1,995,793/2,000,000 on 2026-09-17). Owner-approved fleet policy:
        # the #388 meter treats budget<=0 as allowed-and-metered, so this
        # removes only the cap, never the metering. Mirrored by
        # scripts/ccc_doctor.py USAGE_BUDGET_TOKENS_PIRI_DEFAULT; a test pins
        # the two equal. Unlike Claude/Codex, an unset env is a deliberate
        # policy zero, so the doctor must not read it as an operator opt-out.
        default=0,
        ge=0,
        alias="CCC_USAGE_BUDGET_TOKENS_PIRI",
        description=(
            "Daily Piri autonomous token budget for the local usage meter. "
            "Piri currently reports request counts but not normalized token usage; "
            "0 disables the budget. Fleet default 0 since 2026-09-18 (cap "
            "disabled, metering on); set a finite value to re-enable a cap."
        ),
    )
    usage_budget_warn_percent: int = Field(
        default=80,
        ge=1,
        le=99,
        alias="CCC_USAGE_BUDGET_WARN_PERCENT",
        description="Early-alarm percentage of a daily token budget.",
    )
    dead_session_wakeup: bool = Field(
        default=False,
        alias="CCC_DEAD_SESSION_WAKEUP",
        description=(
            "Opt-in dead-session wakeup (#364 P2): when a background task "
            "completes after its Claude session died, resume that session for "
            "one bounded autonomous turn so the CLI processes its pending "
            "task notifications and the result reaches the user. Metered as "
            "autonomous spend and gated by the daily budget; default off = "
            "no behavior change. Claude provider only."
        ),
    )
    process_timeout_seconds: int = Field(
        default=DEFAULT_PROCESS_TIMEOUT_SECONDS,
        alias="CLAUDE_PROCESS_TIMEOUT",
        gt=0,
        description="Whole-turn provider process timeout in seconds.",
    )
    claude_cli_path: Optional[Path] = Field(
        default=None,
        description="Optional absolute path to Claude CLI binary (defaults to system PATH)",
    )
    claude_settings_path: Path = Field(
        default=CLAUDE_SETTINGS_PATH, description="Path to Claude Code settings.json"
    )
    # Explicit SDK stdout NDJSON buffer bound. Left unset, the SDK falls back to
    # its 1 MiB default and one oversized line kills the message reader — see
    # DEFAULT_CLAUDE_MAX_BUFFER_SIZE in runtime_config_check.py for the measured
    # incident (1,056,854-byte line from a single duplicated base64 image).
    claude_max_buffer_size: int = Field(
        default=DEFAULT_CLAUDE_MAX_BUFFER_SIZE,
        alias="CCC_CLAUDE_MAX_BUFFER_SIZE",
        ge=MIN_CLAUDE_MAX_BUFFER_SIZE,
        le=MAX_CLAUDE_MAX_BUFFER_SIZE,
        description=(
            "Maximum bytes for a single Claude Agent SDK stdout NDJSON line. "
            "Raise it if image-heavy turns still overflow; below the 1 MiB "
            "floor is rejected because that is the SDK default this bound "
            "exists to replace."
        ),
    )

    # Telegram Bot. Polling retry/timeout knobs deliberately do not exist
    # here: PTB's own network_retry_loop handles polling retries
    # (bot_lifecycle), and the three legacy fields that used to sit next to
    # the token were read by nothing.
    # Required only for CCC_CHANNEL=telegram (validate_bot_token_for_channel):
    # the Matrix and hande frontends never talk to the Telegram Bot API, so a
    # node that retired its Telegram bridge can drop the token (#2411).
    telegram_bot_token: Optional[str] = Field(
        default=None,
        description="Telegram Bot API Token (required for CCC_CHANNEL=telegram)",
    )

    @field_validator("telegram_bot_token", mode="before")
    @classmethod
    def validate_bot_token(cls, v):
        # Blank and placeholder values mean "not configured"; whether that is
        # an error depends on the channel, decided once all fields are set.
        if isinstance(v, str):
            v = v.strip()
        if not v or v in _PLACEHOLDER_TOKENS:
            return None
        return v

    @model_validator(mode="after")
    def validate_bot_token_for_channel(self):
        if self.channel == "telegram" and self.telegram_bot_token is None:
            raise ValueError(
                "TELEGRAM_BOT_TOKEN is not configured. "
                "Set it in the project .env or bot source .env file."
            )
        return self

    @field_validator("codex_cli_path", "piri_cli_path", mode="before")
    @classmethod
    def validate_agent_runtime_path(cls, v):
        value = str(v).strip()
        if not value:
            raise ValueError("Agent runtime paths must be non-empty")
        return value

    # Runtime data
    project_root: Path = Field(default=PROJECT_ROOT, description="Bound project root")
    bot_data_dir: Path = Field(default=BOT_DATA_DIR, description="Runtime data directory")
    logs_dir: Path = Field(default=LOGS_DIR, description="Runtime logs directory")
    session_store_path: Path = Field(
        default=SESSION_STORE_PATH,
        description="Local session JSON storage path",
    )
    auto_new_session_after_hours: Optional[float] = Field(
        default=24.0,
        description=(
            "Automatically start a new Claude session when the gap since the "
            "previous user message exceeds this many hours. Set to 0, false, "
            "or off to disable."
        ),
    )
    session_guard_enabled: bool = Field(
        default=True,
        alias="CCC_BRIDGE_SESSION_GUARD_ENABLED",
        description=(
            "Bound resident agent sessions and recycle an idle oversized runtime. "
            "The guard never interrupts an active request."
        ),
    )
    busy_notice_enabled: bool = Field(
        default=True,
        alias="CCC_BRIDGE_BUSY_NOTICE_ENABLED",
        description=(
            "Immediately acknowledge a follow-up Telegram message when its "
            "conversation already has an active turn. Durable queue acceptance "
            "and rejection receipts remain user-visible when this is disabled."
        ),
    )
    busy_notice_min_elapsed_seconds: float = Field(
        default=10.0,
        ge=0.0,
        le=3600.0,
        alias="CCC_BRIDGE_BUSY_NOTICE_MIN_ELAPSED_SECONDS",
        description=(
            "Minimum active-turn age before sending a busy acknowledgement."
        ),
    )
    followup_queue_cap: int = Field(
        default=32,
        ge=1,
        le=1000,
        alias="CCC_BRIDGE_FOLLOWUP_QUEUE_CAP",
        description=(
            "Maximum number of durably queued follow-up messages per "
            "conversation. New arrivals fail closed with an explicit reply "
            "when the cap is reached."
        ),
    )
    followup_failure_notification_cap: int = Field(
        default=32,
        ge=1,
        le=1000,
        alias="CCC_BRIDGE_FOLLOWUP_FAILURE_NOTIFICATION_CAP",
        description=(
            "Maximum retained discard receipts per conversation. At the cap, "
            "the newest failed item stays queued and processing pauses instead "
            "of displacing an earlier promised receipt."
        ),
    )
    followup_retry_backoff_seconds: Annotated[
        tuple[float, float, float], NoDecode
    ] = Field(
        default=(1.0, 5.0, 30.0),
        alias="CCC_BRIDGE_FOLLOWUP_RETRY_BACKOFF_SECONDS",
        description=(
            "Three wall-clock delays used by durable follow-up dispatch and "
            "outcome-notification retries."
        ),
    )
    followup_worker_restart_cap: int = Field(
        default=3,
        ge=1,
        le=20,
        alias="CCC_BRIDGE_FOLLOWUP_WORKER_RESTART_CAP",
        description=(
            "Maximum consecutive supervised restarts for one conversation's "
            "durable follow-up worker."
        ),
    )
    followup_worker_restart_backoff_seconds: float = Field(
        default=1.0,
        ge=0.01,
        le=300.0,
        alias="CCC_BRIDGE_FOLLOWUP_WORKER_RESTART_BACKOFF_SECONDS",
        description=(
            "Initial wall-clock delay for exponential durable follow-up worker "
            "restart backoff."
        ),
    )

    @field_validator("followup_retry_backoff_seconds", mode="before")
    @classmethod
    def validate_followup_retry_backoff_seconds(
        cls, value: Any
    ) -> tuple[float, float, float]:
        if isinstance(value, str):
            value = tuple(
                part for part in re.split(r"[,\s]+", value.strip()) if part
            )
        try:
            delays = tuple(float(part) for part in value)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "follow-up retry backoff must contain three numbers"
            ) from exc
        if (
            len(delays) != 3
            or any(
                not math.isfinite(delay) or delay <= 0.0 or delay > 3600.0
                for delay in delays
            )
            or tuple(sorted(delays)) != delays
        ):
            raise ValueError(
                "follow-up retry backoff must be three increasing delays "
                "between 0 and 3600 seconds"
            )
        return delays  # type: ignore[return-value]
    session_guard_interval_seconds: float = Field(
        default=60.0,
        ge=10.0,
        le=3600.0,
        alias="CCC_BRIDGE_SESSION_GUARD_INTERVAL_SECONDS",
        description="Seconds between idle session-resource guard sweeps.",
    )
    session_idle_ttl_seconds: int = Field(
        default=4 * 60 * 60,
        ge=60,
        le=7 * 24 * 60 * 60,
        alias="CCC_BRIDGE_SESSION_IDLE_TTL_SECONDS",
        description=(
            "Close a conversation-local runtime after this many idle seconds. "
            "The persisted provider session id remains resumable."
        ),
    )
    max_resident_sessions: int = Field(
        default=2,
        ge=1,
        le=64,
        alias="CCC_BRIDGE_MAX_RESIDENT_SESSIONS",
        description=(
            "Maximum cached provider sessions. Least-recently-used idle sessions "
            "are closed first; active sessions are never evicted."
        ),
    )
    session_tree_rss_limit_mb: int = Field(
        default_factory=default_session_tree_rss_limit_mb,
        ge=0,
        le=1024 * 1024,
        alias="CCC_BRIDGE_SESSION_TREE_RSS_LIMIT_MB",
        description=(
            "Idle bridge process-tree RSS high-water mark in MiB. Unset "
            "scales to a quarter of total system memory (floor 1024, cap "
            "8192 MiB — #1277) instead of a fixed value, since a single "
            "watermark does not fit a fleet spanning VPS and phone nodes. "
            "Zero disables the memory watermark; set explicitly to override "
            "the automatic scaling. The watermark is necessary but not "
            "sufficient: idle sessions are evicted for RSS only while "
            "MemAvailable is also below max(512 MiB, 15% of MemTotal) "
            "(#2298); an unreadable MemAvailable keeps the RSS-only rule."
        ),
    )
    codex_max_session_attachments: int = Field(
        default=2,
        ge=0,
        le=1024,
        alias="CCC_BRIDGE_CODEX_MAX_ATTACHMENTS",
        description=(
            "Recycle the idle Codex app-server before exceeding this many "
            "conversation attachments. Zero disables the attachment bound."
        ),
    )

    # Access Control - comma-separated list of allowed user IDs (if empty, allow all)
    allowed_user_ids: Annotated[List[int], NoDecode] = Field(
        default_factory=list,
        description=(
            "List of allowed Telegram user IDs. Empty means allow all, but the "
            "bot refuses to start while empty unless CCC_REQUIRE_ALLOWLIST=false."
        ),
    )
    # Fail-closed guard: when true (default), the bot REFUSES to start with an
    # empty allowed_user_ids, preventing an accidental open-to-everyone bridge.
    # Set CCC_REQUIRE_ALLOWLIST=false only to intentionally run an open bridge.
    require_allowlist: bool = Field(
        default=True,
        alias="CCC_REQUIRE_ALLOWLIST",
        description="Refuse to start when ALLOWED_USER_IDS is empty (fail-closed access control).",
    )
    restart_handoff: Literal["off", "systemd"] = Field(
        default="off",
        alias="CCC_BRIDGE_RESTART_HANDOFF",
        description="Owner-only external bridge restart handoff; disabled by default.",
    )
    restart_service_unit: str = Field(
        default="",
        alias="CCC_BRIDGE_RESTART_UNIT",
        description=(
            "Exact allowlisted systemd bridge unit used by /restart. Empty resolves "
            "to ccc-<channel>-bridge.service for the configured channel (#1827)."
        ),
    )
    restart_delay_seconds: int = Field(
        default=5,
        ge=5,
        le=30,
        alias="CCC_BRIDGE_RESTART_DELAY_SECONDS",
        description="Delay before the external transient restart worker runs (5-30s).",
    )
    execution_profile: str = Field(
        default="strict-project",
        alias="CCC_BRIDGE_EXECUTION_PROFILE",
        description=(
            "SDK execution boundary: strict-project (default), owner-operator "
            "(single allowlisted owner only), or disabled."
        ),
    )
    bash_policy: str = Field(
        default="auto-approve",
        alias="CCC_BRIDGE_BASH_POLICY",
        description="Bash approval UX: auto-approve, approve-each, or disabled.",
    )
    claude_unrestricted: bool = Field(
        default=False,
        alias="CCC_BRIDGE_CLAUDE_UNRESTRICTED",
        description=(
            "Opt-in Codex-parity ungoverned Claude execution (owner-operator "
            "only; ignored on every other profile). When true, the Claude SDK "
            "path runs with permission_mode=bypassPermissions, no OS sandbox, "
            "and no host settings chain — so the node's host hooks/settings are "
            "not loaded — matching Codex's never + dangerFullAccess. Memory "
            "context is preserved. Default false keeps the node's normal governed "
            "path (host settings + audit trail); set per node and reversible."
        ),
    )
    claude_progress_thinking: bool = Field(
        default=True,
        alias="CCC_CLAUDE_PROGRESS_THINKING",
        description=(
            "Render the progress-update thinking blocks that Claude Fable 5.x / "
            "Mythos 5.x / Opus 5.5 / 5.6 return between tool calls as user-visible "
            "interim text (#2161). Those models no longer emit that narration "
            "as text blocks; off keeps every thinking block private."
        ),
    )
    claude_progress_thinking_models: str = Field(
        default="claude-fable-5,claude-mythos-5,claude-opus-5-5,claude-opus-5-6",
        alias="CCC_CLAUDE_PROGRESS_THINKING_MODELS",
        description=(
            "Comma-separated model-id prefixes whose non-empty thinking blocks "
            "are progress updates rather than reasoning summaries (#2161). "
            "Other models keep thinking private."
        ),
    )
    claude_progress_language: Literal["ko", "off"] = Field(
        default="ko",
        alias="CCC_CLAUDE_PROGRESS_LANGUAGE",
        description=(
            "Expected language of the progress-update notes rendered by "
            "CCC_CLAUDE_PROGRESS_THINKING (#3109). A note judged to be in "
            "another language is withheld (the Working line keeps running) "
            "and only its count is recorded in the turn span. off shows every "
            "note as before. Final answer text is never judged."
        ),
    )
    telegram_session_scope: Literal[
        "per-user-chat", "shared-groups", "shared-all"
    ] = Field(
        default="per-user-chat",
        alias="CCC_TELEGRAM_SESSION_SCOPE",
        description=(
            "Telegram session boundary. per-user-chat isolates every sender/chat; "
            "shared-groups keeps DMs isolated but shares each group among allowlisted "
            "senders; shared-all routes every allowed DM and group to one conversation."
        ),
    )
    bridge_web_mcp_mode: Literal["off", "searxng-firecrawl", "firecrawl"] = Field(
        default="off",
        alias="CCC_BRIDGE_WEB_MCP_MODE",
        description=(
            "Opt-in curated bridge web routing. searxng-firecrawl injects Firecrawl "
            "search + scrape + Developer Index, with SearXNG search as explicit "
            "fallback; firecrawl injects Firecrawl search + scrape only (no SearXNG). "
            "Neither loads user filesystem settings."
        ),
    )
    bridge_searxng_url: Optional[str] = Field(
        default=None,
        alias="CCC_BRIDGE_SEARXNG_URL",
        description="HTTPS SearXNG endpoint used by curated bridge web routing.",
    )
    bridge_firecrawl_api_key: Optional[SecretStr] = Field(
        default=None,
        alias="CCC_BRIDGE_FIRECRAWL_API_KEY",
        description="Firecrawl API key used only by the curated Firecrawl MCP process.",
    )
    bridge_browser_mcp_host: Optional[str] = Field(
        default=None,
        alias="CCC_BRIDGE_BROWSER_MCP_HOST",
        description=(
            "Opt-in fleet-browser MCP (#2034): plain ssh destination of the browser "
            "pilot node. Injected only into owner sessions that suppress filesystem "
            "settings; never for external isolation or shared audiences."
        ),
    )
    bridge_browser_mcp_command: Optional[str] = Field(
        default=None,
        alias="CCC_BRIDGE_BROWSER_MCP_COMMAND",
        description=(
            "Absolute path of the stdio entrypoint on the pilot node "
            "(default /opt/fleet-mcp/current/deploy/bin/browser-mcp)."
        ),
    )
    image_context_guard: bool = Field(
        default=False,
        alias="CCC_BRIDGE_IMAGE_CONTEXT_GUARD",
        description="Dedupe repeated image reads per request and enforce inbound image caps.",
    )
    telegram_max_image_bytes: int = Field(
        default=5 * 1024 * 1024,
        ge=64 * 1024,
        le=20 * 1024 * 1024,
        alias="CCC_TELEGRAM_MAX_IMAGE_BYTES",
        description="Maximum inbound image payload accepted when the image context guard is on.",
    )
    telegram_max_image_pixels: int = Field(
        default=4_000_000,
        ge=65_536,
        le=40_000_000,
        alias="CCC_TELEGRAM_MAX_IMAGE_PIXELS",
        description="Maximum Telegram photo variant pixel count when image guarding is on.",
    )

    # ccc-node push notifier (owner-only outbound Claude Code lifecycle notifications).
    # DISABLED by default — opt-in only. See core/push_notifier.py for the approval boundary.
    push_enabled: bool = Field(
        default=False,
        alias="CCC_PUSH_ENABLED",
        description="Enable owner-only push delivery of Claude Code notifications (opt-in).",
    )
    push_chat_id: Optional[int] = Field(
        default=None,
        alias="CCC_PUSH_CHAT_ID",
        description="Explicit owner chat id for push. Falls back to the sole ALLOWED_USER_IDS.",
    )
    push_spool_dir: Path = Field(
        default=Path.home() / ".claude" / "state" / "telegram-spool",
        alias="CCC_PUSH_SPOOL",
        description="Spool directory the Claude Code notify hook writes summaries into.",
    )
    push_poll_interval: float = Field(
        default=3.0,
        alias="CCC_PUSH_POLL_INTERVAL",
        description="Seconds between spool drains.",
    )
    push_consume_spool_dir: Optional[Path] = Field(
        default=None,
        alias="CCC_PUSH_CONSUME_SPOOL",
        description=(
            "Dir the push notifier drains, when it differs from CCC_PUSH_SPOOL (the dir "
            "this process's own writers queue into). Set it to the other frontend's "
            "CCC_PUSH_MIRROR_DIRS entry to receive a fan-out. Unset = CCC_PUSH_SPOOL."
        ),
    )
    push_mirror_dirs: str = Field(
        default="",
        alias="CCC_PUSH_MIRROR_DIRS",
        description=(
            "Fan-out: extra spool dirs (os.pathsep/comma separated) that this consumer "
            "copies every record into before delivering it, so another frontend can "
            "consume them as its own spool. Empty (default) = no fan-out."
        ),
    )
    push_max_per_minute: int = Field(
        default=10,
        alias="CCC_PUSH_MAX_PER_MINUTE",
        description="Rate limit: max push messages delivered per minute.",
    )
    # Fleet alert relay (#2182): when set, the Matrix spool notifier forwards every
    # record to the central relay (signed POST) instead of posting it into the
    # owner's direct room as the agent, so agent rooms stay free of notices.
    push_fleet_relay_url: Optional[str] = Field(
        default=None,
        alias="CCC_PUSH_FLEET_RELAY_URL",
        description=(
            "Fleet alert relay endpoint (http(s), Tailscale-internal). Unset = deliver "
            "to the owner room as before. Set = relay mode; the owner room is not used."
        ),
    )
    push_fleet_relay_secret_file: Optional[Path] = Field(
        default=None,
        alias="CCC_PUSH_FLEET_RELAY_SECRET_FILE",
        description="Owner-only (0600) file holding the shared HMAC secret for the fleet relay.",
    )
    push_fleet_node: str = Field(
        default="",
        alias="CCC_PUSH_FLEET_NODE",
        description="Node name sent to the fleet relay. Empty = CCC_NODE or the short hostname.",
    )
    push_fleet_relay_timeout: float = Field(
        default=10.0,
        alias="CCC_PUSH_FLEET_RELAY_TIMEOUT",
        description="Seconds to wait for the fleet relay per record.",
    )
    # #2227: relay mode moved *every* spool record into the fleet room, including
    # owner-personal notices (important mail, schedule brief) that used to reach
    # the agent's own room. Listed events keep the pre-#2182 owner-room path.
    # #2242: ccc-node self-update notices belong to the node they describe, so
    # `SelfUpdate` is listed by default. An explicit value replaces the default.
    push_fleet_relay_direct_events: str = Field(
        default="SelfUpdate",
        alias="CCC_PUSH_FLEET_RELAY_DIRECT_EVENTS",
        description=(
            "Relay mode only: comma-separated spool record `event` values delivered to the "
            "owner room as the agent instead of the fleet relay (e.g. `mail,schedule-brief`). "
            "Default `SelfUpdate`; an explicit value replaces it (list `SelfUpdate` to keep "
            "it); empty = every record goes to the relay."
        ),
    )
    # #2207: in relay mode the spool notifier starts BEFORE the Matrix transport
    # opens (the relay needs no Matrix session), and when the open fails the
    # process waits up to this long for the spool to drain before exiting.
    # Without this, a node whose DNS is down crash-loops on the homeserver
    # lookup and the Telegram bridge's own outage alerts never leave the node —
    # even though the relay is reachable by tailnet IP.
    push_fleet_relay_exit_drain_seconds: float = Field(
        default=15.0,
        alias="CCC_PUSH_FLEET_RELAY_EXIT_DRAIN",
        description=(
            "Relay mode only: seconds to keep draining the push spool to the fleet relay "
            "after the Matrix transport failed to open, before the process exits. 0 = off."
        ),
    )
    # Telegram HTTPX transport timeouts (seconds). Connect/pool defaults were
    # raised from 5s/3s: on a mobile or Tailscale uplink a fresh TLS handshake
    # to api.telegram.org can exceed 3s, which PTB reports as
    # TimedOut(PoolTimeout) from Application.initialize() and sends the bridge
    # into its retry loop while the network is merely slow.
    telegram_connect_timeout: float = Field(
        default=10.0,
        gt=0,
        alias="CCC_TELEGRAM_CONNECT_TIMEOUT",
        description="HTTPX connect timeout for every Telegram API request.",
    )
    telegram_pool_timeout: float = Field(
        default=10.0,
        gt=0,
        alias="CCC_TELEGRAM_POOL_TIMEOUT",
        description="HTTPX connection-pool acquire timeout for every Telegram API request.",
    )
    telegram_read_timeout: float = Field(
        default=10.0,
        gt=0,
        alias="CCC_TELEGRAM_READ_TIMEOUT",
        description=(
            "HTTPX read timeout for non-polling Telegram API calls; the getUpdates "
            "long-poll keeps its own 35s."
        ),
    )
    alert_init_failure_threshold: int = Field(
        default=3,
        ge=0,
        alias="CCC_ALERT_INIT_FAILURES",
        description=(
            "Consecutive Application.initialize() failures before a "
            "telegram_init_retry_loop alert is written to the channel-neutral "
            "push spool; a lasting outage is re-announced 10 min and 1 h after "
            "it began, then every 6 h, and a recovery notice follows. Not gated "
            "on this process's "
            "CCC_PUSH_ENABLED — a Matrix spool notifier on the node delivers it "
            "while Telegram is unreachable. 0 disables."
        ),
    )
    push_notify_allowed_chats: List[str] = Field(
        default_factory=list,
        alias="CCC_AGENT_CRON_NOTIFY_ALLOWED_CHATS",
        description=(
            "Allowlist of group/channel chat ids an agent-cron task may target "
            "with notify=telegram-chat* (#665). CSV or JSON list; empty = "
            "record-targeted chat delivery is disabled (fail-closed)."
        ),
    )
    lifecycle_audit_enabled: bool = Field(
        default=False,
        alias="CCC_LIFECYCLE_AUDIT",
        description=(
            "Opt-in (#645): record body-free LifecycleObservation audit records "
            "from live AgentEvents into an owner-only bounded ledger. Default off; "
            "fail-open, never blocks a turn."
        ),
    )
    lifecycle_audit_notify: bool = Field(
        default=False,
        alias="CCC_LIFECYCLE_AUDIT_NOTIFY",
        description=(
            "Opt-in (#645): additionally spool a body-free owner notice when the "
            "evidence gate flags a file-changing turn with no verification. "
            "Requires lifecycle_audit_enabled; delivery is still gated by the "
            "push notifier (CCC_PUSH_ENABLED). Default off."
        ),
    )
    state_contract_allow_enabled: bool = Field(
        default=True,
        alias="CCC_STATE_CONTRACT_ALLOW",
        description=(
            "Kill-switch (#1045 proposal 1): let a structured Write/Edit/MultiEdit "
            "whose realpath is exactly the session's working-state.md checkpoint "
            "contract file proceed without an approval route (headless/external_event "
            "turns have none). Default on; set 0 to restore the unconditional "
            "fail-closed deny. Never widens beyond that single file."
        ),
    )

    @field_validator("push_consume_spool_dir", mode="before")
    @classmethod
    def parse_push_consume_spool_dir(cls, v):
        # An empty env value means "unset", never Path("") (== the CWD).
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        return v

    @field_validator("push_enabled", mode="before")
    @classmethod
    def parse_push_enabled(cls, v):
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on")
        return bool(v)

    @field_validator("require_allowlist", mode="before")
    @classmethod
    def parse_require_allowlist(cls, v):
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            normalized = v.strip().lower()
            if normalized in {"1", "true", "yes", "on"}:
                return True
            if normalized in {"0", "false", "no", "off"}:
                return False
        elif isinstance(v, int) and v in {0, 1}:
            return bool(v)
        raise ValueError(
            "CCC_REQUIRE_ALLOWLIST must be a boolean: true/false, yes/no, on/off, or 1/0"
        )

    @model_validator(mode="after")
    def validate_restart_service_unit(self):
        """Constrain /restart's unit to the configured channel's bridge family (#1827)."""
        value = str(self.restart_service_unit).strip()
        if not value:
            # Unset: default to this channel's own bridge unit. The historical
            # telegram-only default pointed Matrix nodes at a foreign service.
            value = f"ccc-{self.channel}-bridge.service"
        if not re.fullmatch(
            rf"ccc-{self.channel}-bridge(?:-[A-Za-z0-9_.@:-]+)?\.service", value
        ):
            raise ValueError(
                "CCC_BRIDGE_RESTART_UNIT must name a "
                f"ccc-{self.channel}-bridge*.service unit (channel: {self.channel})"
            )
        self.restart_service_unit = value
        return self

    @field_validator("push_notify_allowed_chats", mode="before")
    @classmethod
    def parse_push_notify_allowed_chats(cls, v):
        """Parse the notify chat allowlist from CSV or JSON list into strings."""
        if isinstance(v, str):
            value = v.strip()
            if not value:
                return []
            if value.startswith("["):
                parsed = json.loads(value)
                if not isinstance(parsed, list):
                    raise ValueError(
                        "CCC_AGENT_CRON_NOTIFY_ALLOWED_CHATS JSON value must be a list"
                    )
                return [str(x).strip() for x in parsed if str(x).strip()]
            return [x.strip() for x in re.split(r"[,\s]+", value) if x.strip()]
        if isinstance(v, (list, tuple)):
            return [str(x).strip() for x in v if str(x).strip()]
        return v

    @field_validator("allowed_user_ids", mode="before")
    @classmethod
    def parse_allowed_user_ids(cls, v):
        """Parse allowed_user_ids from string or list"""
        if isinstance(v, str):
            value = v.strip()
            if not value:
                return []
            if value.startswith("["):
                parsed = json.loads(value)
                if not isinstance(parsed, list):
                    raise ValueError("ALLOWED_USER_IDS JSON value must be a list")
                return [int(x) for x in parsed]
            return [int(x.strip()) for x in value.split(",") if x.strip()]
        if isinstance(v, int):
            return [v]
        return v

    @field_validator("auto_new_session_after_hours", mode="before")
    @classmethod
    def parse_auto_new_session_after_hours(cls, v):
        if v is None:
            return 24.0
        if isinstance(v, bool):
            if not v:
                return None
            raise ValueError(
                "AUTO_NEW_SESSION_AFTER_HOURS must be a positive number, or 0/off/false to disable."
            )
        if isinstance(v, str):
            value = v.strip().lower()
            if not value:
                return 24.0
            if value in {"0", "false", "off", "no", "disable", "disabled"}:
                return None
            try:
                parsed = float(value)
            except ValueError as exc:
                raise ValueError(
                    "AUTO_NEW_SESSION_AFTER_HOURS must be a positive number, "
                    "or 0/off/false to disable."
                ) from exc
        else:
            parsed = float(v)

        if parsed == 0:
            return None
        if parsed < 0:
            raise ValueError(
                "AUTO_NEW_SESSION_AFTER_HOURS must be greater than 0, or 0/off/false to disable."
            )
        return parsed

    # Streaming configuration
    draft_update_min_chars: int = Field(
        default=150,
        description="Minimum characters to accumulate before sending draft update",
    )
    draft_update_interval: float = Field(
        default=1.0, description="Minimum seconds between draft updates"
    )
    enable_streaming_tool_calls: bool = Field(
        default=False,
        description="Whether to show tool calls in Telegram streaming messages",
    )
    enable_readable_renderer: bool = Field(
        default=True,
        alias="CCC_TELEGRAM_READABLE_RENDERER",
        description=(
            "Normalize final Telegram text for mobile readability before the "
            "MarkdownV2 conversion (GitHub issue #34). Default on — the "
            "transform is content-preserving, idempotent, and fail-open, so it "
            "only adjusts whitespace/blank-line layout. Set "
            "CCC_TELEGRAM_READABLE_RENDERER=false to disable."
        ),
    )
    enable_part_headers: bool = Field(
        default=True,
        alias="CCC_TELEGRAM_PART_HEADERS",
        description=(
            "Prefix multi-chunk Telegram responses with a compact 'k/N' part "
            "marker (GitHub issue #34). Default on; only applies when a response "
            "is split into more than one message. Set "
            "CCC_TELEGRAM_PART_HEADERS=false to disable."
        ),
    )
    enable_loose_spacing: bool = Field(
        default=True,
        alias="CCC_TELEGRAM_LOOSE_SPACING",
        description=(
            "Add vertical breathing room by inserting a blank line between "
            "adjacent list items so dense bullet/numbered lists are easier to "
            "read on mobile. Telegram has no line-height control, so blank lines "
            "are the only lever. Prose lines stay attached and fenced code is "
            "untouched. Applies only when the readable renderer is enabled. "
            "Default on; set CCC_TELEGRAM_LOOSE_SPACING=false for compact output."
        ),
    )
    spacing_lines: int = Field(
        default=2,
        alias="CCC_TELEGRAM_SPACING_LINES",
        description=(
            "Number of blank lines to use for each vertical gap when the readable "
            "renderer normalizes layout: paragraph, section, and (in loose mode) "
            "list-item gaps are all widened to this many blank lines so output is "
            "less dense on mobile. Telegram has no line-height control, so blank "
            "lines are the only lever. Clamped to [1, 3]. Default 2 (roomy); set "
            "CCC_TELEGRAM_SPACING_LINES=1 for the historical compact single-blank "
            "layout. Applies only when the readable renderer is on."
        ),
    )

    @field_validator("spacing_lines", mode="before")
    @classmethod
    def clamp_spacing_lines(cls, v):
        try:
            n = int(v)
        except (TypeError, ValueError):
            return 1
        return max(1, min(n, 3))

    telegram_max_bubble_chars: int = Field(
        default=1200,
        alias="CCC_TELEGRAM_MAX_BUBBLE_CHARS",
        description=(
            "Maximum characters per Telegram message ('bubble'). Long replies "
            "are split into multiple messages at this size during streaming so no "
            "single bubble is overwhelming. Telegram's hard limit is 4096; values "
            "are clamped to [200, 4000]. Default 1200."
        ),
    )

    @field_validator("telegram_max_bubble_chars", mode="before")
    @classmethod
    def clamp_max_bubble_chars(cls, v):
        try:
            n = int(v)
        except (TypeError, ValueError):
            return 1200
        return max(200, min(n, 4000))

    enable_option_buttons: bool = Field(
        default=False,
        alias="CCC_TELEGRAM_OPTION_BUTTONS",
        description=(
            "Render multiple-choice questions as tappable Telegram inline "
            "keyboard buttons. Default OFF: the question and its numbered options "
            "are shown as plain text and the user just types their choice. Set "
            "CCC_TELEGRAM_OPTION_BUTTONS=true to bring back the tap-to-select "
            "buttons."
        ),
    )

    danso_recovery_text_mode: bool = Field(
        default=True,
        alias="CCC_TELEGRAM_DANSO_RECOVERY_TEXT",
        description=(
            "Offer failed-Danso recovery as numbered text and answer by "
            "typing 1/2/3 in the chat, instead of tap-to-select inline "
            "keyboard buttons. Default ON (fleet: gongmyoung/soonwook). Set "
            "CCC_TELEGRAM_DANSO_RECOVERY_TEXT=false to restore buttons."
        ),
    )
    danso_recovery_auto_resume: bool = Field(
        default=False,
        alias="CCC_TELEGRAM_DANSO_RECOVERY_AUTO_RESUME",
        description=(
            "On bridge restart only: when the native task journal validates as "
            "ready/paused with resume_allowed=true, resume it through the "
            "existing explicit /task_resume path without waiting for the "
            "recovery menu, after posting a body-free notice. Uncertain "
            "(pending_*), failed, budget-exhausted states, post-failure offers "
            "and /task_recover still show the menu. Default OFF (owner "
            "decision 2026-09-21)."
        ),
    )
    danso_recovery_auto_resume_on_failure: bool = Field(
        default=False,
        alias="CCC_TELEGRAM_DANSO_RECOVERY_AUTO_RESUME_ON_FAILURE",
        description=(
            "#3171: right after a Danso turn that stopped on its own "
            "(danso_compaction, danso_timeout, danso_provider_timeout), when the "
            "re-read native journal validates as ready/paused with "
            "resume_allowed=true, resume it through the existing explicit "
            "/task_resume path after a body-free notice instead of showing the "
            "recovery menu. At most one automatic resume per journal "
            "fingerprint and at most 3 consecutive automatic resumes without a "
            "successful turn; /stop, cooperative pauses, uncertain or "
            "budget-exhausted states and /task_recover keep the menu. "
            "Independent of the restart-only CCC_TELEGRAM_DANSO_RECOVERY_AUTO_RESUME. "
            "Default OFF; enable per node."
        ),
    )
    danso_recovery_auto_resume_retry_delay_seconds: int = Field(
        default=10,
        ge=0,
        le=60,
        alias="CCC_TELEGRAM_DANSO_RECOVERY_AUTO_RESUME_RETRY_DELAY_SECONDS",
        description=(
            "Restart-only auto-resume (#1880): when the automatic resume fails "
            "with the provider-normalized `danso_session` code (typically a "
            "stale journal lock left by the forced teardown) and the journal "
            "is still byte-identical and resumable, wait this many seconds and "
            "retry exactly once before falling back to the menu. 0 disables "
            "the retry. Never applies to user-chosen continues."
        ),
    )

    enable_entity_renderer: bool = Field(
        default=True,
        alias="CCC_TELEGRAM_ENTITY_RENDERER",
        description=(
            "Send final Telegram output as (text + MessageEntity[]) instead of a "
            "MarkdownV2 string, avoiding escape failures (GitHub issue #34). "
            "Default on; fail-open — falls back to MarkdownV2 if the entity API "
            "is unavailable or a send fails. Set "
            "CCC_TELEGRAM_ENTITY_RENDERER=false to disable."
        ),
    )
    enable_streaming: bool = Field(
        default=False,
        alias="CCC_TELEGRAM_STREAMING",
        description=(
            "Master switch for live response streaming (the progressively-edited "
            "Telegram draft). Default OFF: replies are delivered as complete "
            "message(s) when generation finishes, which is more reliable than "
            "the live draft. Set CCC_TELEGRAM_STREAMING=true to re-enable the "
            "live draft (then CCC_PARTIAL_STREAMING controls token-level vs "
            "whole-block updates)."
        ),
    )
    enable_partial_streaming: bool = Field(
        default=True,
        alias="CCC_PARTIAL_STREAMING",
        description=(
            "Token-level streaming, used only when CCC_TELEGRAM_STREAMING is on. "
            "When enabled, the SDK is asked for partial message events "
            "(include_partial_messages) and the reader loop drives the live "
            "Telegram draft from incremental text deltas (true typewriter), vs a "
            "single whole-block update. Draft edit cadence is still throttled by "
            "draft_update_min_chars / draft_update_interval."
        ),
    )
    # Memory lifecycle fields live in MemorySettingsMixin
    # (utils/settings_memory.py); heartbeat / health-alerts / task-ledger fields
    # live in HeartbeatSettingsMixin (utils/settings_heartbeat.py); voice /
    # transcription fields live in VoiceSettingsMixin (utils/settings_voice.py).

    # Inbound documents
    max_document_size_mb: int = Field(
        default=10,
        ge=1,
        le=20,
        alias="CCC_MAX_DOCUMENT_SIZE_MB",
        description="Maximum inbound Telegram document size in decimal megabytes",
    )

    @model_validator(mode="after")
    def validate_runtime_timeout_order(self):
        validate_timeout_invariant(
            self.process_timeout_seconds,
            self.delegated_task_stall_seconds,
        )
        return self

    @model_validator(mode="after")
    def validate_bridge_web_mcp_config(self):
        # Single-sourced with the self-update/doctor preflight (#3015).
        key = self.bridge_firecrawl_api_key
        url = validate_web_mcp_invariant(
            self.bridge_web_mcp_mode,
            None if key is None else key.get_secret_value(),
            self.bridge_searxng_url,
        )
        if self.bridge_web_mcp_mode == "searxng-firecrawl":
            self.bridge_searxng_url = url
        return self

    # Logging
    log_level: str = Field("INFO", description="Logging level")
    log_format: str = Field(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s", description="Log format"
    )


Settings = Config


def _load_legacy_config() -> Config:
    """Load the compatibility singleton only when a runtime consumer needs it."""
    return Config.load(
        project_root=PROJECT_ROOT,
        environ=_IMPORT_ENV,
        bot_env_file=BOT_ENV_FILE_PATH,
    )


class _LazyConfig:
    """Compatibility proxy that keeps module import side-effect free."""

    def __init__(self) -> None:
        object.__setattr__(self, "_loaded", None)

    def bind(self, settings: Config) -> None:
        object.__setattr__(self, "_loaded", settings)

    def _get(self) -> Config:
        loaded = object.__getattribute__(self, "_loaded")
        if loaded is None:
            loaded = _load_legacy_config()
            object.__setattr__(self, "_loaded", loaded)
        return loaded

    def __getattr__(self, name):
        return getattr(self._get(), name)

    def __setattr__(self, name, value) -> None:
        setattr(self._get(), name, value)

    def __delattr__(self, name) -> None:
        delattr(self._get(), name)


config = _LazyConfig()


def bind_config(settings: Config) -> None:
    """Bind validated settings before importing runtime components."""
    config.bind(settings)
