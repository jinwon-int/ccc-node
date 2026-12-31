"""Architecture contract for the memory settings domain (#584 P2-3)."""

import pytest
from pydantic import ValidationError
from pydantic_settings import BaseSettings

from telegram_bot.utils.config import Config
from telegram_bot.utils.settings_memory import MemorySettingsMixin


MEMORY_FIELDS = {
    "node_isolation_profile": "CCC_NODE_ISOLATION_PROFILE",
    "wiki_memory_enabled": "CCC_WIKI_MEMORY_ENABLED",
    "memory_user_label": "CCC_MEMORY_USER_LABEL",
    "memory_assistant_label": "CCC_MEMORY_ASSISTANT_LABEL",
    "codex_memory_materializer_path": "CCC_CODEX_MEMORY_MATERIALIZER_PATH",
    "codex_memory_bootstrap_timeout_seconds": "CCC_CODEX_MEMORY_BOOTSTRAP_TIMEOUT_SEC",
    "codex_audience_auth_mode": "CCC_CODEX_AUDIENCE_AUTH_MODE",
    "bridge_memory_mode": "CCC_BRIDGE_MEMORY_MODE",
    "bridge_unsafe_shared_all_memory": "CCC_BRIDGE_UNSAFE_SHARED_ALL_MEMORY",
    "bridge_memory_audience_root": "CCC_BRIDGE_MEMORY_AUDIENCE_ROOT",
    "bridge_memory_audience_key_path": "CCC_BRIDGE_MEMORY_AUDIENCE_KEY_PATH",
    "codex_distill_checkpoint_turns": "CCC_CODEX_DISTILL_CHECKPOINT_TURNS",
    "codex_distill_checkpoint_bytes": "CCC_CODEX_DISTILL_CHECKPOINT_BYTES",
    "codex_distill_checkpoint_age_seconds": "CCC_CODEX_DISTILL_CHECKPOINT_AGE_SECONDS",
    "codex_distill_model": "CCC_CODEX_DISTILL_MODEL",
    "codex_distill_timeout_seconds": "CCC_CODEX_DISTILL_TIMEOUT_SEC",
    "memory_distill_provider": "CCC_MEMORY_DISTILL_PROVIDER",
    "memory_distill_model": "CCC_MEMORY_DISTILL_MODEL",
    "memory_distill_timeout_seconds": "CCC_MEMORY_DISTILL_TIMEOUT_SEC",
    "memory_distill_allow_unbounded": "CCC_MEMORY_DISTILL_ALLOW_UNBOUNDED",
    "memory_distill_max_attempts": "CCC_MEMORY_DISTILL_MAX_ATTEMPTS",
    "memory_distill_retry_backoff_base_seconds": "CCC_MEMORY_DISTILL_RETRY_BACKOFF_BASE_SEC",
    "memory_distill_retry_backoff_max_seconds": "CCC_MEMORY_DISTILL_RETRY_BACKOFF_MAX_SEC",
    "memory_distill_provider_cooldown_seconds": "CCC_MEMORY_DISTILL_PROVIDER_COOLDOWN_SEC",
    "memory_distill_max_jobs_per_sweep": "CCC_MEMORY_DISTILL_MAX_JOBS_PER_SWEEP",
    "memory_distill_checkpoint_turns": "CCC_MEMORY_DISTILL_CHECKPOINT_TURNS",
    "memory_distill_checkpoint_bytes": "CCC_MEMORY_DISTILL_CHECKPOINT_BYTES",
    "memory_distill_checkpoint_age_seconds": "CCC_MEMORY_DISTILL_CHECKPOINT_AGE_SECONDS",
    "codex_skill_collector_enabled": "CCC_CODEX_SKILL_COLLECTOR",
    "codex_skill_collector_max_jobs_per_sweep": "CCC_CODEX_SKILL_COLLECTOR_MAX_JOBS_PER_SWEEP",
    "codex_skill_pending_dir": "CCC_SKILL_REVIEW_PENDING_DIR",
    "piri_skill_collector_enabled": "CCC_PIRI_SKILL_COLLECTOR",
    "danso_skill_collector_enabled": "CCC_DANSO_SKILL_COLLECTOR",
    "danso_distill_resume_enabled": "CCC_DANSO_DISTILL_RESUME",
}


def test_config_composes_one_plain_memory_settings_domain() -> None:
    assert set(MemorySettingsMixin.__annotations__) == set(MEMORY_FIELDS)
    assert MemorySettingsMixin in Config.__mro__
    assert not issubclass(MemorySettingsMixin, BaseSettings)
    assert "hook_policy_environment" in MemorySettingsMixin.__dict__

    for name, alias in MEMORY_FIELDS.items():
        assert Config.model_fields[name].alias == alias


def test_codex_checkpoint_gates_are_disabled_by_default() -> None:
    assert Config.model_fields["codex_distill_checkpoint_turns"].default == 0
    assert Config.model_fields["codex_distill_checkpoint_bytes"].default == 0
    assert Config.model_fields["codex_distill_checkpoint_age_seconds"].default == 0

    configured = Config(
        telegram_bot_token="123456:abc",
        _env_file=None,
        CCC_CODEX_DISTILL_CHECKPOINT_TURNS=12,
        CCC_CODEX_DISTILL_CHECKPOINT_BYTES=65_536,
        CCC_CODEX_DISTILL_CHECKPOINT_AGE_SECONDS=21_600,
    )
    assert configured.codex_distill_checkpoint_turns == 12
    assert configured.codex_distill_checkpoint_bytes == 65_536
    assert configured.codex_distill_checkpoint_age_seconds == 21_600


def test_codex_distill_provider_cost_settings_are_explicit_and_bounded() -> None:
    assert Config.model_fields["codex_distill_model"].default == "provider-default"
    assert Config.model_fields["codex_distill_timeout_seconds"].default == 120.0

    configured = Config(
        telegram_bot_token="123456:abc",
        _env_file=None,
        CCC_CODEX_DISTILL_MODEL="gpt-5-mini",
        CCC_CODEX_DISTILL_TIMEOUT_SEC=45.5,
    )
    assert configured.codex_distill_model == "gpt-5-mini"
    assert configured.codex_distill_timeout_seconds == 45.5

    for model in ("", "private model", "x" * 129):
        with pytest.raises(ValidationError, match="CCC_CODEX_DISTILL_MODEL"):
            Config(
                telegram_bot_token="123456:abc",
                _env_file=None,
                CCC_CODEX_DISTILL_MODEL=model,
            )
    for timeout in (0, 601):
        with pytest.raises(ValidationError, match="CCC_CODEX_DISTILL_TIMEOUT_SEC"):
            Config(
                telegram_bot_token="123456:abc",
                _env_file=None,
                CCC_CODEX_DISTILL_TIMEOUT_SEC=timeout,
            )


def test_provider_neutral_distill_defaults_follow_main_runtime_and_are_bounded() -> None:
    assert Config.model_fields["memory_distill_provider"].default == "auto"
    assert Config.model_fields["memory_distill_model"].default == "provider-default"
    assert Config.model_fields["memory_distill_timeout_seconds"].default == 120.0
    assert Config.model_fields["memory_distill_allow_unbounded"].default is False
    assert Config.model_fields["memory_distill_max_attempts"].default == 5
    assert Config.model_fields["memory_distill_retry_backoff_base_seconds"].default == 300
    assert Config.model_fields["memory_distill_retry_backoff_max_seconds"].default == 21600
    assert Config.model_fields["memory_distill_provider_cooldown_seconds"].default == 3600
    assert Config.model_fields["memory_distill_max_jobs_per_sweep"].default == 1
    assert Config.model_fields["memory_distill_checkpoint_turns"].default == 0
    assert Config.model_fields["memory_distill_checkpoint_bytes"].default == 0
    assert Config.model_fields["memory_distill_checkpoint_age_seconds"].default == 0

    configured = Config(
        telegram_bot_token="123456:abc",
        _env_file=None,
        CCC_MEMORY_DISTILL_PROVIDER="piri",
        CCC_MEMORY_DISTILL_MODEL="kimi-coding/k3",
        CCC_MEMORY_DISTILL_TIMEOUT_SEC=75,
        CCC_MEMORY_DISTILL_CHECKPOINT_TURNS=10,
        CCC_MEMORY_DISTILL_MAX_ATTEMPTS=4,
        CCC_MEMORY_DISTILL_RETRY_BACKOFF_BASE_SEC=60,
        CCC_MEMORY_DISTILL_RETRY_BACKOFF_MAX_SEC=600,
        CCC_MEMORY_DISTILL_PROVIDER_COOLDOWN_SEC=1800,
        CCC_MEMORY_DISTILL_MAX_JOBS_PER_SWEEP=2,
    )
    assert configured.memory_distill_provider == "piri"
    assert configured.memory_distill_model == "kimi-coding/k3"
    assert configured.memory_distill_timeout_seconds == 75.0
    assert configured.memory_distill_checkpoint_turns == 10
    assert configured.memory_distill_max_attempts == 4
    assert configured.memory_distill_retry_backoff_base_seconds == 60
    assert configured.memory_distill_retry_backoff_max_seconds == 600
    assert configured.memory_distill_provider_cooldown_seconds == 1800
    assert configured.memory_distill_max_jobs_per_sweep == 2

    with pytest.raises(ValidationError, match="CCC_MEMORY_DISTILL_PROVIDER"):
        Config(
            telegram_bot_token="123456:abc",
            _env_file=None,
            CCC_MEMORY_DISTILL_PROVIDER="crush",
        )
    with pytest.raises(ValidationError, match="Codex-safe"):
        Config(
            telegram_bot_token="123456:abc",
            _env_file=None,
            CCC_AGENT_PROVIDER="codex",
            CCC_MEMORY_DISTILL_MODEL="kimi-coding/k3",
        )
    for timeout in (0, 601):
        with pytest.raises(ValidationError, match="CCC_MEMORY_DISTILL_TIMEOUT_SEC"):
            Config(
                telegram_bot_token="123456:abc",
                _env_file=None,
                CCC_MEMORY_DISTILL_TIMEOUT_SEC=timeout,
            )
    with pytest.raises(ValidationError, match="RETRY_BACKOFF_MAX_SEC"):
        Config(
            telegram_bot_token="123456:abc",
            _env_file=None,
            CCC_MEMORY_DISTILL_RETRY_BACKOFF_BASE_SEC=600,
            CCC_MEMORY_DISTILL_RETRY_BACKOFF_MAX_SEC=60,
        )


@pytest.mark.parametrize(
    ("alias", "value"),
    [
        ("CCC_CODEX_DISTILL_CHECKPOINT_TURNS", -1),
        ("CCC_CODEX_DISTILL_CHECKPOINT_TURNS", 1_001),
        ("CCC_CODEX_DISTILL_CHECKPOINT_BYTES", 16 * 1024 * 1024 + 1),
        ("CCC_CODEX_DISTILL_CHECKPOINT_AGE_SECONDS", 7 * 24 * 60 * 60 + 1),
    ],
)
def test_codex_checkpoint_gates_have_hard_bounds(alias: str, value: int) -> None:
    with pytest.raises(ValidationError, match="CCC_CODEX_DISTILL_CHECKPOINT"):
        Config(
            telegram_bot_token="123456:abc",
            _env_file=None,
            **{alias: value},
        )


def test_codex_skill_collector_defaults_on_with_explicit_opt_out() -> None:
    assert Config.model_fields["codex_skill_collector_enabled"].default is True
    assert (
        Config.model_fields["codex_skill_collector_max_jobs_per_sweep"].default == 1
    )

    configured = Config(
        telegram_bot_token="123456:abc",
        _env_file=None,
        CCC_CODEX_SKILL_COLLECTOR=False,
        CCC_CODEX_SKILL_COLLECTOR_MAX_JOBS_PER_SWEEP=3,
    )
    assert configured.codex_skill_collector_enabled is False
    assert configured.codex_skill_collector_max_jobs_per_sweep == 3

    for value in (0, 11):
        with pytest.raises(
            ValidationError, match="CCC_CODEX_SKILL_COLLECTOR_MAX_JOBS_PER_SWEEP"
        ):
            Config(
                telegram_bot_token="123456:abc",
                _env_file=None,
                CCC_CODEX_SKILL_COLLECTOR_MAX_JOBS_PER_SWEEP=value,
            )
