"""Memory lifecycle settings domain (#584 P2-3).

Curated-memory policy, audience isolation, prompt identity labels, and the
Codex memory materializer configuration are extracted verbatim from
``utils/config.py``. ``Config`` inherits this plain mixin, so pydantic keeps
the same field names, aliases, defaults, and validation order.
"""

from pathlib import Path
import re
from typing import Literal, Optional

from pydantic import Field, field_validator, model_validator

from telegram_bot.utils.memory_policy import (
    assert_memory_provider_safe,
    assert_memory_scope_safe,
)


class MemorySettingsMixin:
    """Memory source, lifecycle, and audience-isolation configuration."""

    node_isolation_profile: Literal["fleet", "external"] = Field(
        default="fleet",
        alias="CCC_NODE_ISOLATION_PROFILE",
        description="Root policy inherited by Claude memory hooks.",
    )
    wiki_memory_enabled: bool = Field(
        default=True,
        alias="CCC_WIKI_MEMORY_ENABLED",
        description="Family Wiki memory source/sink toggle; external profile always overrides off.",
    )
    codex_skill_collector_enabled: bool = Field(
        default=True,
        alias="CCC_CODEX_SKILL_COLLECTOR",
        description=(
            "On Codex nodes, drive the skill-candidate collector from distill "
            "journal snapshots and stage pending drafts for the provider-aware "
            "installer. Default on; set false for an immediate node-local opt-out."
        ),
    )
    piri_skill_collector_enabled: bool = Field(
        default=True,
        alias="CCC_PIRI_SKILL_COLLECTOR",
        description=(
            "On Piri nodes, drive the skill-candidate collector from distill "
            "journal snapshots and stage pending drafts for the provider-aware "
            "installer (mirrors CCC_CODEX_SKILL_COLLECTOR). Default on; set "
            "false for an immediate node-local opt-out."
        ),
    )
    danso_skill_collector_enabled: bool = Field(
        default=True,
        alias="CCC_DANSO_SKILL_COLLECTOR",
        description=(
            "On Danso nodes, drive the skill-candidate collector from distill "
            "journal snapshots and stage pending drafts for the provider-aware "
            "installer (mirrors CCC_CODEX_SKILL_COLLECTOR). Default on; set "
            "false for an immediate node-local opt-out."
        ),
    )
    danso_distill_resume_enabled: bool = Field(
        default=False,
        alias="CCC_DANSO_DISTILL_RESUME",
        description=(
            "On Danso nodes, each distill job reads on from where the thread's "
            "last successful extraction ended instead of taking the newest "
            "8 KiB window (#3402). Default off; set true per node."
        ),
    )
    codex_skill_collector_max_jobs_per_sweep: int = Field(
        default=1,
        ge=1,
        le=10,
        alias="CCC_CODEX_SKILL_COLLECTOR_MAX_JOBS_PER_SWEEP",
        description=(
            "Hard bound on skill-candidate provider attempts per collector sweep. "
            "The default of one prevents a newly enabled node from bursting through "
            "a historical distill-snapshot backlog."
        ),
    )
    codex_skill_pending_dir: Path = Field(
        default_factory=lambda: Path.home() / ".claude" / "state" / "pending-skills",
        alias="CCC_SKILL_REVIEW_PENDING_DIR",
        description=(
            "Pending-draft directory the skill-candidate collector stages into; "
            "must match the Codex autoinstall PENDING_DIR."
        ),
    )
    memory_user_label: str = Field(
        default="Seo Jin On / 서진원",
        alias="CCC_MEMORY_USER_LABEL",
        description="Prompt-only user identity label for memory injection/distill.",
    )
    memory_assistant_label: str = Field(
        default="ccc-node assistant",
        alias="CCC_MEMORY_ASSISTANT_LABEL",
        description="Prompt-only assistant identity label for memory distill.",
    )
    codex_memory_materializer_path: str = Field(
        default_factory=lambda: str(Path.home() / ".claude" / "hooks" / "ccc_codex_memory.py"),
        alias="CCC_CODEX_MEMORY_MATERIALIZER_PATH",
        description="Body-free Codex memory materializer path.",
    )
    codex_memory_bootstrap_timeout_seconds: float = Field(
        default=14.0,
        ge=0.1,
        le=30.0,
        alias="CCC_CODEX_MEMORY_BOOTSTRAP_TIMEOUT_SEC",
        description="Timeout for each Codex memory materialize/status command.",
    )
    codex_audience_auth_mode: Literal["disabled", "keyring"] = Field(
        default="disabled",
        alias="CCC_CODEX_AUDIENCE_AUTH_MODE",
        description=(
            "Credential source for audience-scoped Codex homes. Keyring is the "
            "only supported activation mode; file credentials are never copied."
        ),
    )
    bridge_memory_mode: Literal["off", "curated", "audience-scoped"] = Field(
        default="off",
        alias="CCC_BRIDGE_MEMORY_MODE",
        description=(
            "Opt-in bridge memory lifecycle. curated loads only ccc-node memory/distill "
            "hooks through flag settings while filesystem setting sources stay disabled; "
            "audience-scoped keeps group/channel memory shared while DM memory stays private."
        ),
    )
    bridge_unsafe_shared_all_memory: bool = Field(
        default=False,
        alias="CCC_BRIDGE_UNSAFE_SHARED_ALL_MEMORY",
        description=(
            "Explicit unsafe compatibility override for legacy curated memory with "
            "shared-all. It never permits audience-scoped mode with shared-all."
        ),
    )
    bridge_memory_audience_root: Optional[Path] = Field(
        default=None,
        alias="CCC_BRIDGE_MEMORY_AUDIENCE_ROOT",
        description="Optional private root for audience-scoped bridge memory stores.",
    )
    bridge_memory_audience_key_path: Optional[Path] = Field(
        default=None,
        alias="CCC_BRIDGE_MEMORY_AUDIENCE_KEY_PATH",
        description="Optional local 0600 HMAC key path for opaque DM memory scopes.",
    )
    codex_distill_checkpoint_turns: int = Field(
        default=0,
        ge=0,
        le=1_000,
        alias="CCC_CODEX_DISTILL_CHECKPOINT_TURNS",
        description=(
            "Completed Codex turns before a checkpoint journal trigger; 0 disables "
            "this gate. The first enabled turn/byte/age gate reached triggers."
        ),
    )
    codex_distill_checkpoint_bytes: int = Field(
        default=0,
        ge=0,
        le=16 * 1024 * 1024,
        alias="CCC_CODEX_DISTILL_CHECKPOINT_BYTES",
        description=(
            "UTF-8 user plus assistant bytes before a checkpoint journal trigger; "
            "0 disables this gate."
        ),
    )
    codex_distill_checkpoint_age_seconds: int = Field(
        default=0,
        ge=0,
        le=7 * 24 * 60 * 60,
        alias="CCC_CODEX_DISTILL_CHECKPOINT_AGE_SECONDS",
        description=(
            "Runtime seconds since the prior checkpoint boundary; 0 disables this "
            "gate. Age is evaluated after a completed Codex turn."
        ),
    )
    codex_distill_model: str = Field(
        default="provider-default",
        alias="CCC_CODEX_DISTILL_MODEL",
        description=(
            "Isolated Codex distill model label. provider-default preserves the "
            "Codex CLI default; another safe model ID is passed explicitly."
        ),
    )
    codex_distill_timeout_seconds: float = Field(
        default=120.0,
        ge=1.0,
        le=600.0,
        alias="CCC_CODEX_DISTILL_TIMEOUT_SEC",
        description="Bounded timeout for one isolated Codex distill provider call.",
    )
    memory_distill_provider: Literal["auto", "off", "claude", "codex", "piri", "danso"] = Field(
        default="auto",
        alias="CCC_MEMORY_DISTILL_PROVIDER",
        description=(
            "Extractor backend. auto follows the main Claude/Codex/Piri runtime; "
            "off disables the provider-neutral distill workers."
        ),
    )
    memory_distill_model: str = Field(
        default="provider-default",
        alias="CCC_MEMORY_DISTILL_MODEL",
        description=(
            "Provider-neutral extractor model. provider-default means the newest "
            "Sonnet for the claude extractor and the configured default model of "
            "every other runtime."
        ),
    )
    memory_distill_timeout_seconds: float = Field(
        default=120.0,
        ge=1.0,
        le=600.0,
        alias="CCC_MEMORY_DISTILL_TIMEOUT_SEC",
        description="Bounded timeout for one isolated provider-neutral distill call.",
    )
    memory_distill_allow_unbounded: bool = Field(
        default=False,
        alias="CCC_MEMORY_DISTILL_ALLOW_UNBOUNDED",
        description=(
            "Explicit escape hatch for provider-neutral autonomous extraction "
            "without a finite provider budget. False keeps the doctor's "
            "finite-budget expectation when usage metering is disabled or the "
            "budget is explicitly zeroed; piri's fleet default 0 (2026-09-18) "
            "is policy, not an opt-out, and is reported as informational. "
            "The skill-candidate collector shares this gate and opt-in."
        ),
    )
    memory_distill_max_attempts: int = Field(
        default=5,
        ge=1,
        le=20,
        alias="CCC_MEMORY_DISTILL_MAX_ATTEMPTS",
        description="Maximum provider extraction attempts retained per journal job.",
    )
    memory_distill_retry_backoff_base_seconds: int = Field(
        default=300,
        ge=1,
        le=24 * 60 * 60,
        alias="CCC_MEMORY_DISTILL_RETRY_BACKOFF_BASE_SEC",
        description="Initial durable extraction retry delay; subsequent retries double.",
    )
    memory_distill_retry_backoff_max_seconds: int = Field(
        default=6 * 60 * 60,
        ge=1,
        le=7 * 24 * 60 * 60,
        alias="CCC_MEMORY_DISTILL_RETRY_BACKOFF_MAX_SEC",
        description="Maximum durable extraction retry delay.",
    )
    memory_distill_provider_cooldown_seconds: int = Field(
        default=60 * 60,
        ge=60,
        le=7 * 24 * 60 * 60,
        alias="CCC_MEMORY_DISTILL_PROVIDER_COOLDOWN_SEC",
        description=(
            "Provider+model circuit-breaker cooldown after auth, quota, "
            "rate-limit, or model-availability failures."
        ),
    )
    memory_distill_max_jobs_per_sweep: int = Field(
        default=1,
        ge=1,
        le=100,
        alias="CCC_MEMORY_DISTILL_MAX_JOBS_PER_SWEEP",
        description="Maximum provider extraction attempts in one scheduler sweep.",
    )
    memory_distill_checkpoint_turns: int = Field(
        default=0,
        ge=0,
        le=1_000,
        alias="CCC_MEMORY_DISTILL_CHECKPOINT_TURNS",
        description="Provider-neutral completed-turn checkpoint gate; 0 disables.",
    )
    memory_distill_checkpoint_bytes: int = Field(
        default=0,
        ge=0,
        le=16 * 1024 * 1024,
        alias="CCC_MEMORY_DISTILL_CHECKPOINT_BYTES",
        description="Provider-neutral UTF-8 checkpoint byte gate; 0 disables.",
    )
    memory_distill_checkpoint_age_seconds: int = Field(
        default=0,
        ge=0,
        le=7 * 24 * 60 * 60,
        alias="CCC_MEMORY_DISTILL_CHECKPOINT_AGE_SECONDS",
        description="Provider-neutral checkpoint age gate; 0 disables.",
    )

    def hook_policy_environment(self) -> dict[str, str]:
        """Return validated, non-secret policy fields inherited by Claude hooks."""
        profile = self.node_isolation_profile
        audit_enabled = bool(getattr(self, "lifecycle_audit_enabled", False))
        audit_base = Path(
            getattr(self, "bot_data_dir", Path.home() / ".telegram_bot")
        ) / "lifecycle-audit"
        return {
            "CCC_NODE_ISOLATION_PROFILE": profile,
            "CCC_WIKI_MEMORY_ENABLED": (
                "0" if profile == "external" else ("1" if self.wiki_memory_enabled else "0")
            ),
            "CCC_MEMORY_USER_LABEL": self.memory_user_label,
            "CCC_MEMORY_ASSISTANT_LABEL": self.memory_assistant_label,
            # The bridge settings loader does not mutate os.environ. Export the
            # validated, non-secret lifecycle gate/path explicitly so Claude
            # hook subprocesses write to the same ledger as live AgentEvents.
            "CCC_LIFECYCLE_AUDIT": "1" if audit_enabled else "0",
            "CCC_LIFECYCLE_AUDIT_DIR": str(audit_base),
            # #740: the agent-side external-wait CLI resolves its durable
            # registry/route home through this constant, provider-symmetric.
            "CCC_EXTERNAL_WAIT_HOME": str(
                Path(getattr(self, "bot_data_dir", Path.home() / ".telegram_bot"))
                / "external-wait"
            ),
        }

    @field_validator("memory_user_label", "memory_assistant_label", mode="before")
    @classmethod
    def validate_memory_label(cls, v):
        value = " ".join(str(v).split())[:80]
        if not value:
            raise ValueError("memory identity labels must be non-empty")
        return value

    @field_validator("codex_memory_materializer_path", mode="before")
    @classmethod
    def validate_codex_memory_materializer_path(cls, v):
        value = str(v).strip()
        if not value:
            raise ValueError("Codex runtime paths must be non-empty")
        return value

    @field_validator("codex_distill_model", mode="before")
    @classmethod
    def validate_codex_distill_model(cls, v):
        if not isinstance(v, str):
            raise ValueError("CCC_CODEX_DISTILL_MODEL must be a safe model identifier")
        value = v.strip()
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value) is None:
            raise ValueError("CCC_CODEX_DISTILL_MODEL must be a safe model identifier")
        return value

    @field_validator("memory_distill_model", mode="before")
    @classmethod
    def validate_memory_distill_model(cls, v):
        if not isinstance(v, str):
            raise ValueError("CCC_MEMORY_DISTILL_MODEL must be a safe model identifier")
        value = v.strip()
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}", value) is None:
            raise ValueError("CCC_MEMORY_DISTILL_MODEL must be a safe model identifier")
        return value

    @model_validator(mode="after")
    def validate_bridge_memory_scope(self):
        if (
            self.memory_distill_retry_backoff_max_seconds
            < self.memory_distill_retry_backoff_base_seconds
        ):
            raise ValueError(
                "CCC_MEMORY_DISTILL_RETRY_BACKOFF_MAX_SEC must be greater than "
                "or equal to CCC_MEMORY_DISTILL_RETRY_BACKOFF_BASE_SEC"
            )
        assert_memory_scope_safe(
            self.bridge_memory_mode,
            self.telegram_session_scope,
            unsafe_shared_all_override=self.bridge_unsafe_shared_all_memory,
        )
        assert_memory_provider_safe(
            self.bridge_memory_mode,
            self.agent_provider,
            self.codex_audience_auth_mode,
        )
        distill_provider = (
            self.agent_provider
            if self.memory_distill_provider == "auto"
            else self.memory_distill_provider
        )
        if distill_provider != "off":
            assert_memory_provider_safe(
                self.bridge_memory_mode,
                distill_provider,
                self.codex_audience_auth_mode,
            )
        if (
            distill_provider == "codex"
            and re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}",
                self.memory_distill_model,
            )
            is None
        ):
            raise ValueError(
                "CCC_MEMORY_DISTILL_MODEL must be a Codex-safe model identifier "
                "when the effective extractor is codex"
            )
        return self
