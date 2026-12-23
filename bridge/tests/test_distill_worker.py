"""RED-first contract for the durable Codex distill extraction worker (#532)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from telegram_bot.memory.codex_exec_backend import CodexDistillBackendError
from telegram_bot.memory.distill_extraction import (
    DISTILL_EXTRACTION_SCHEMA_VERSION,
    DistillExtractionInput,
    DistillExtractionOutput,
)
from telegram_bot.memory.distill_journal import DistillJournal
from telegram_bot.memory.distill_guard import DistillGuard
from telegram_bot.memory.distill_types import (
    CodexTranscriptSnapshot,
    DistillJob,
    DistillJobStatus,
    DistillTrigger,
    TranscriptMessage,
)
from telegram_bot.core.usage_meter import MODE_CONTINUATION, UsageMeter
from telegram_bot.memory.distill_worker import CodexDistillExtractionWorker


def utc(second: int = 0) -> datetime:
    return datetime(2026, 7, 16, 4, 0, second, tzinfo=timezone.utc)


def thread_hash(thread_id: str) -> str:
    return hashlib.sha256(thread_id.encode("utf-8")).hexdigest()


def snapshot(
    thread_id: str = "thread-532", text: str = "harmless durable fact"
) -> CodexTranscriptSnapshot:
    return CodexTranscriptSnapshot(
        thread_hash=thread_hash(thread_id),
        last_turn_id="turn-1",
        messages=(TranscriptMessage("user", text, "2026-07-16T04:00:00Z"),),
        byte_count=len(text.encode("utf-8")),
        truncated=False,
        captured_at="2026-07-16T04:00:00Z",
    )


def output_for(extraction_input: DistillExtractionInput) -> DistillExtractionOutput:
    return DistillExtractionOutput.model_validate(
        {
            "schema_version": DISTILL_EXTRACTION_SCHEMA_VERSION,
            "provenance": {
                "provider": extraction_input.provider,
                "source_thread_hash": extraction_input.source_thread_hash,
                "trigger": extraction_input.trigger.value,
                "distilled_at": "2026-07-16T04:01:00Z",
            },
            "honcho": [
                {
                    "kind": "observation",
                    "text": "A harmless fact was retained.",
                    "subject": "session",
                }
            ],
            "wiki_candidates": [],
            "resume": {
                "last_activity": "Extracted a harmless fact.",
                "pending_action": "",
                "awaiting_user": False,
                "open_question": "",
                "next_step": "",
                "evidence": ["issue #532"],
            },
        }
    )


def snapshot_done_job(
    journal: DistillJournal,
    *,
    thread_id: str = "thread-532",
    text: str = "harmless durable fact",
    memory_audience: str | None = None,
    memory_scope: str | None = None,
    provider: str = "codex",
) -> DistillJob:
    queued = journal.enqueue_once(
        provider=provider,
        thread_id=thread_id,
        trigger=DistillTrigger.NEW_COMMAND,
        memory_audience=memory_audience,
        memory_scope=memory_scope,
    )
    claimed = journal.claim(
        queued.job_id,
        owner_token="snapshot-worker",
        now=utc(),
    )
    assert claimed is not None
    return journal.mark_snapshot_done(
        queued.job_id,
        owner_token="snapshot-worker",
        lease_epoch=claimed.lease_epoch,
        snapshot=snapshot(thread_id, text),
        now=utc(1),
    )


class SuccessfulBackend:
    def __init__(self) -> None:
        self.calls: list[DistillExtractionInput] = []

    async def extract(
        self, extraction_input: DistillExtractionInput
    ) -> DistillExtractionOutput:
        self.calls.append(extraction_input)
        await asyncio.sleep(0.01)
        return output_for(extraction_input)


@pytest.mark.anyio
async def test_global_disable_marker_defers_before_claim_or_provider(
    tmp_path: Path,
) -> None:
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(journal)
    backend = SuccessfulBackend()
    state = tmp_path / "state"
    state.mkdir()
    (state / "distill.disabled").touch()

    result = await CodexDistillExtractionWorker(
        journal,
        backend,
        owner_token="guarded-worker",
        usage_meter=None,
        guard=DistillGuard(state_dir=state),
    ).extract_once(job_id=job.job_id)

    assert backend.calls == []
    assert result.status is DistillJobStatus.SNAPSHOT_DONE
    assert result.extraction_attempts == 0


@pytest.mark.anyio
async def test_provider_failure_trips_shared_cooldown_for_other_jobs(
    tmp_path: Path,
) -> None:
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    first_job = snapshot_done_job(journal, thread_id="thread-auth-1")
    second_job = snapshot_done_job(journal, thread_id="thread-auth-2")

    class AuthFailureBackend:
        def __init__(self) -> None:
            self.calls = 0

        async def extract(self, extraction_input: DistillExtractionInput) -> Any:
            del extraction_input
            self.calls += 1
            raise CodexDistillBackendError("distill_auth_unavailable")

    backend = AuthFailureBackend()
    guard = DistillGuard(state_dir=tmp_path / "state")
    worker = CodexDistillExtractionWorker(
        journal,
        backend,
        owner_token="circuit-worker",
        usage_meter=None,
        guard=guard,
        provider_cooldown_seconds=3600,
    )

    failed = await worker.extract_once(job_id=first_job.job_id)
    deferred = await worker.extract_once(job_id=second_job.job_id)

    assert backend.calls == 1
    assert failed.status is DistillJobStatus.EXTRACTION_RETRYABLE_FAILED
    assert failed.error_code == "distill_auth_unavailable"
    assert failed.extraction_retry_after is not None
    assert deferred.status is DistillJobStatus.SNAPSHOT_DONE
    assert deferred.extraction_attempts == 0


@pytest.mark.anyio
async def test_retry_after_prevents_each_sweep_from_recalling_provider(
    tmp_path: Path,
) -> None:
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(journal, thread_id="thread-backoff")

    class TimeoutBackend:
        def __init__(self) -> None:
            self.calls = 0

        async def extract(self, extraction_input: DistillExtractionInput) -> Any:
            del extraction_input
            self.calls += 1
            raise CodexDistillBackendError("codex_distill_timeout")

    backend = TimeoutBackend()
    worker = CodexDistillExtractionWorker(
        journal,
        backend,
        owner_token="backoff-worker",
        usage_meter=None,
        retry_backoff_base_seconds=300,
    )

    first = await worker.extract_once(job_id=job.job_id)
    second = await worker.extract_once(job_id=job.job_id)

    assert backend.calls == 1
    assert first.extraction_attempts == 1
    assert first.extraction_retry_after is not None
    assert second.status is DistillJobStatus.EXTRACTION_RETRYABLE_FAILED
    assert second.extraction_attempts == 1


@pytest.mark.anyio
async def test_piri_job_preserves_source_provider_through_extraction(
    tmp_path: Path,
) -> None:
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(journal, provider="piri")
    backend = SuccessfulBackend()

    result = await CodexDistillExtractionWorker(
        journal,
        backend,
        owner_token="piri-extract-worker",
        usage_meter=None,
    ).extract_once(job_id=job.job_id)

    assert result.status is DistillJobStatus.EXTRACTION_DONE
    assert backend.calls[0].provider == "piri"
    output = journal.get_extraction_output(job.job_id)
    assert output is not None
    assert output.provenance.provider == "piri"


def wiki_output_for(
    extraction_input: DistillExtractionInput,
) -> DistillExtractionOutput:
    value = output_for(extraction_input).model_dump(mode="json")
    value["wiki_candidates"] = [
        {
            "title": "A bounded memory candidate",
            "suggested_path": "pages/nodes/bangtong/MEMORY.md",
            "summary": "A harmless candidate summary.",
            "evidence_excerpt": "A harmless evidence excerpt.",
        }
    ]
    return DistillExtractionOutput.model_validate(value)


@pytest.mark.anyio
async def test_concurrent_workers_extract_once_and_result_survives_reopen(
    tmp_path: Path,
) -> None:
    root = tmp_path / "journal"
    journal = DistillJournal(root)
    journal.initialize()
    job = snapshot_done_job(journal)
    backend = SuccessfulBackend()
    workers = tuple(
        CodexDistillExtractionWorker(
            journal,
            backend,
            owner_token=f"extract-worker-{index}",
            usage_meter=None,
        )
        for index in range(10)
    )

    await asyncio.gather(*(worker.extract_once(job_id=job.job_id) for worker in workers))

    assert len(backend.calls) == 1
    extraction_input = backend.calls[0]
    assert extraction_input.source_thread_hash == thread_hash("thread-532")
    assert extraction_input.trigger is DistillTrigger.NEW_COMMAND
    assert extraction_input.content_trust == "untrusted"

    reopened = DistillJournal(root)
    reopened.initialize()
    persisted = reopened.get(job.job_id)
    assert persisted.status is DistillJobStatus.EXTRACTION_DONE
    assert persisted.snapshot == snapshot()
    assert persisted.extraction_attempts == 1
    result = reopened.get_extraction_output(job.job_id)
    assert result is not None
    assert result.honcho[0].text == "A harmless fact was retained."


@pytest.mark.anyio
async def test_successful_trusted_usage_settles_and_survives_journal_reopen(tmp_path):
    class AccountedBackend(SuccessfulBackend):
        async def extract_accounted(self, extraction_input):
            return await self.extract(extraction_input), dict(input_tokens=120, output_tokens=30, requests=1)

    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(journal)
    meter = UsageMeter(tmp_path / "usage.json", budgets={"codex": 100000})
    result = await CodexDistillExtractionWorker(journal, AccountedBackend(), usage_meter=meter).extract_once(job_id=job.job_id)
    assert result.status is DistillJobStatus.EXTRACTION_DONE
    assert meter.used_tokens("codex") == 150
    reopened = DistillJournal(tmp_path / "journal")
    reopened.initialize()
    assert reopened.get(job.job_id).extraction_accounting[0].actual_input_tokens == 120
    assert reopened.diagnostics(job.job_id)["extraction_accounting"]["actual_tokens"] == 150


@pytest.mark.anyio
async def test_extraction_records_body_free_model_bytes_duration_and_cost_estimate(
    tmp_path: Path,
) -> None:
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(journal)
    backend = SuccessfulBackend()
    ticks = iter((10.0, 10.125))

    result = await CodexDistillExtractionWorker(
        journal,
        backend,
        owner_token="extract-worker",
        usage_meter=None,
        model="gpt-5-mini",
        clock=lambda: next(ticks),
    ).extract_once(job_id=job.job_id)

    assert result.status is DistillJobStatus.EXTRACTION_DONE
    assert len(result.extraction_accounting) == 1
    accounting = result.extraction_accounting[0]
    assert accounting.model == "gpt-5-mini"
    assert accounting.snapshot_bytes == snapshot().byte_count
    assert accounting.duration_ms == 125
    assert accounting.estimated_max_tokens == 73854
    diagnostics = journal.diagnostics(job.job_id)
    assert diagnostics["provider"] == "codex"
    assert diagnostics["extraction_accounting"] == {
        "accounted_attempts": 1,
        "models": {"gpt-5-mini": 1},
        "snapshot_bytes": snapshot().byte_count,
        "duration_ms": 125,
        "estimated_max_tokens": 73854,
        "actual_usage_attempts": 0,
        "actual_tokens": 0,
    }
    rendered = repr(diagnostics)
    assert "harmless durable fact" not in rendered
    assert "thread-532" not in rendered


@pytest.mark.parametrize(
    ("code", "expected_status"),
    [
        ("distill_spawn_failed", DistillJobStatus.EXTRACTION_RETRYABLE_FAILED),
        ("distill_timeout", DistillJobStatus.EXTRACTION_RETRYABLE_FAILED),
        ("distill_output_invalid", DistillJobStatus.EXTRACTION_RETRYABLE_FAILED),
        ("distill_decision_reason_missing", DistillJobStatus.EXTRACTION_RETRYABLE_FAILED),
        ("codex_distill_spawn_failed", DistillJobStatus.EXTRACTION_RETRYABLE_FAILED),
        ("codex_distill_timeout", DistillJobStatus.EXTRACTION_RETRYABLE_FAILED),
        ("codex_distill_io_failed", DistillJobStatus.EXTRACTION_RETRYABLE_FAILED),
        ("codex_distill_nonzero_exit", DistillJobStatus.EXTRACTION_RETRYABLE_FAILED),
        ("codex_distill_schema_unsafe", DistillJobStatus.EXTRACTION_TERMINAL_FAILED),
        ("codex_distill_executable_unsafe", DistillJobStatus.EXTRACTION_TERMINAL_FAILED),
        ("codex_distill_output_invalid", DistillJobStatus.EXTRACTION_RETRYABLE_FAILED),
        ("codex_distill_decision_reason_missing", DistillJobStatus.EXTRACTION_RETRYABLE_FAILED),
    ],
)
@pytest.mark.anyio
async def test_backend_failure_is_classified_with_body_free_code(
    tmp_path: Path,
    code: str,
    expected_status: DistillJobStatus,
) -> None:
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(journal)

    class Backend:
        async def extract(self, extraction_input: DistillExtractionInput) -> Any:
            del extraction_input
            raise CodexDistillBackendError(code)

    result = await CodexDistillExtractionWorker(
        journal,
        Backend(),
        owner_token="extract-worker",
        usage_meter=None,
    ).extract_once(job_id=job.job_id)

    assert result.status is expected_status
    assert result.error_code == code
    assert result.snapshot == snapshot()
    assert result.extraction_output is None
    assert len(result.extraction_accounting) == 1
    assert result.extraction_accounting[0].model == "provider-default"
    assert result.extraction_accounting[0].snapshot_bytes == snapshot().byte_count
    assert result.extraction_accounting[0].estimated_max_tokens == 73854


@pytest.mark.anyio
async def test_worker_rejects_reasonless_decision_from_any_backend_before_sinks(
    tmp_path: Path,
) -> None:
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(journal, thread_id="thread-provider-neutral-reason")

    class FutureBackend:
        async def extract(
            self, extraction_input: DistillExtractionInput
        ) -> DistillExtractionOutput:
            value = output_for(extraction_input).model_dump(mode="json")
            value["honcho"] = [
                {
                    "kind": "decision",
                    "text": "Keep the provider-neutral boundary.",
                    "subject": "session",
                    "because": None,
                }
            ]
            return DistillExtractionOutput.model_validate(value)

    result = await CodexDistillExtractionWorker(
        journal,
        FutureBackend(),
        owner_token="provider-neutral-worker",
        usage_meter=None,
    ).extract_once(job_id=job.job_id)

    assert result.status is DistillJobStatus.EXTRACTION_RETRYABLE_FAILED
    assert result.error_code == "distill_decision_reason_missing"
    assert result.extraction_output is None
    assert result.extraction_retry_after is not None
    assert "Keep the provider-neutral boundary" not in repr(
        journal.diagnostics(job.job_id)
    )


@pytest.mark.anyio
async def test_claim_boundary_wiki_gate_and_max_attempts_fail_closed(
    tmp_path: Path,
) -> None:
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    queued = journal.enqueue_once(
        provider="codex",
        thread_id="thread-queued",
        trigger=DistillTrigger.NEW_COMMAND,
    )
    assert journal.claim_extraction(
        queued.job_id, owner_token="must-not-claim"
    ) is None

    job = snapshot_done_job(journal, thread_id="thread-wiki")

    class WikiBackend:
        async def extract(
            self, extraction_input: DistillExtractionInput
        ) -> DistillExtractionOutput:
            return wiki_output_for(extraction_input)

    blocked = await CodexDistillExtractionWorker(
        journal,
        WikiBackend(),
        owner_token="wiki-disabled-worker",
        wiki_enabled=False,
        usage_meter=None,
    ).extract_once(job_id=job.job_id)
    assert blocked.status is DistillJobStatus.EXTRACTION_TERMINAL_FAILED
    assert blocked.error_code == "distill_output_wiki_disabled"

    retry_journal = DistillJournal(tmp_path / "retry-journal")
    retry_journal.initialize()
    retry_job = snapshot_done_job(retry_journal, thread_id="thread-retry")

    class RetryBackend:
        def __init__(self) -> None:
            self.calls = 0

        async def extract(self, extraction_input: DistillExtractionInput) -> Any:
            del extraction_input
            self.calls += 1
            raise CodexDistillBackendError("codex_distill_timeout")

    retry_backend = RetryBackend()
    worker = CodexDistillExtractionWorker(
        retry_journal,
        retry_backend,
        owner_token="retry-worker",
        max_attempts=1,
        usage_meter=None,
    )
    first = await worker.extract_once(job_id=retry_job.job_id)
    assert first.status is DistillJobStatus.EXTRACTION_RETRYABLE_FAILED
    second = await worker.extract_once(job_id=retry_job.job_id)
    assert second.status is DistillJobStatus.EXTRACTION_TERMINAL_FAILED
    assert second.error_code == "extraction_max_attempts_exceeded"
    assert retry_backend.calls == 1


@pytest.mark.anyio
async def test_unknown_backend_failure_and_cancellation_are_retryable_and_body_free(
    tmp_path: Path,
) -> None:
    first = DistillJournal(tmp_path / "first")
    first.initialize()
    failed_job = snapshot_done_job(first)

    class FailingBackend:
        async def extract(self, extraction_input: DistillExtractionInput) -> Any:
            del extraction_input
            raise RuntimeError("authorization=raw-private-provider-body")

    failed = await CodexDistillExtractionWorker(
        first,
        FailingBackend(),
        owner_token="extract-worker",
        usage_meter=None,
    ).extract_once(job_id=failed_job.job_id)
    assert failed.status is DistillJobStatus.EXTRACTION_RETRYABLE_FAILED
    assert failed.error_code == "distill_backend_failed"
    assert "raw-private" not in repr(first.diagnostics(failed.job_id))

    second = DistillJournal(tmp_path / "second")
    second.initialize()
    cancelled_job = snapshot_done_job(second)
    started = asyncio.Event()
    never = asyncio.Event()

    class BlockingBackend:
        async def extract(self, extraction_input: DistillExtractionInput) -> Any:
            del extraction_input
            started.set()
            await never.wait()

    task = asyncio.create_task(
        CodexDistillExtractionWorker(
            second,
            BlockingBackend(),
            owner_token="extract-worker",
            usage_meter=None,
        ).extract_once(job_id=cancelled_job.job_id)
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    cancelled = second.get(cancelled_job.job_id)
    assert cancelled.status is DistillJobStatus.EXTRACTION_RETRYABLE_FAILED
    assert cancelled.error_code == "distill_cancelled"
    assert cancelled.snapshot == snapshot()


def test_stale_extraction_lease_recovers_without_requeueing_snapshot(tmp_path: Path) -> None:
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(journal)
    claimed = journal.claim_extraction(
        job.job_id,
        owner_token="extract-worker-a",
        now=utc(2),
        lease_seconds=5,
    )
    assert claimed is not None
    assert claimed.status is DistillJobStatus.RUNNING_EXTRACTION

    assert journal.recover_stale_running(now=utc(6)) == 0
    assert journal.recover_stale_running(now=utc(8)) == 1
    recovered = journal.get(job.job_id)
    assert recovered.status is DistillJobStatus.EXTRACTION_RETRYABLE_FAILED
    assert recovered.error_code == "extraction_lease_expired"
    assert recovered.snapshot == snapshot()
    assert recovered.attempts == 1

    next_claim = journal.claim_extraction(
        job.job_id,
        owner_token="extract-worker-b",
        now=utc(9),
    )
    assert next_claim is not None
    with pytest.raises(RuntimeError, match="owner or lease"):
        journal.mark_extraction_done(
            job.job_id,
            owner_token="extract-worker-a",
            lease_epoch=claimed.extraction_lease_epoch,
            extraction_output=output_for(
                DistillExtractionInput.model_validate(
                    {
                        "schema_version": 1,
                        "provider": "codex",
                        "content_trust": "untrusted",
                        "source_thread_hash": snapshot().thread_hash,
                        "trigger": "new_command",
                        "captured_at": snapshot().captured_at,
                        "truncated": False,
                        "messages": [{"role": "user", "text": "harmless durable fact"}],
                        "message_count": 1,
                        "byte_count": len("harmless durable fact"),
                    }
                )
            ),
        )


@pytest.mark.anyio
async def test_tampered_persisted_output_and_provenance_mismatch_fail_closed(
    tmp_path: Path,
) -> None:
    root = tmp_path / "journal"
    journal = DistillJournal(root)
    journal.initialize()
    job = snapshot_done_job(journal)
    await CodexDistillExtractionWorker(
        journal,
        SuccessfulBackend(),
        owner_token="extract-worker",
        usage_meter=None,
    ).extract_once(job_id=job.job_id)

    path = journal.job_path(job.job_id)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["extraction_output"] = record["extraction_output"].replace(
        "harmless fact", "tampered fact"
    )
    path.write_text(json.dumps(record), encoding="utf-8")
    path.chmod(0o600)
    reopened = DistillJournal(root)
    reopened.initialize()
    with pytest.raises(ValueError, match="extraction output"):
        reopened.get(job.job_id)

    mismatch = DistillJournal(tmp_path / "mismatch")
    mismatch.initialize()
    mismatch_job = snapshot_done_job(mismatch)

    class MismatchedBackend:
        async def extract(
            self, extraction_input: DistillExtractionInput
        ) -> DistillExtractionOutput:
            value = output_for(extraction_input).model_dump(mode="json")
            value["provenance"]["source_thread_hash"] = "b" * 64
            return DistillExtractionOutput.model_validate(value)

    result = await CodexDistillExtractionWorker(
        mismatch,
        MismatchedBackend(),
        owner_token="extract-worker",
        usage_meter=None,
    ).extract_once(job_id=mismatch_job.job_id)
    assert result.status is DistillJobStatus.EXTRACTION_TERMINAL_FAILED
    assert result.error_code == "distill_output_provenance_invalid"


def test_extraction_diagnostics_exclude_bodies_tokens_and_thread_id(tmp_path: Path) -> None:
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(journal, thread_id="raw-thread-id-private")
    claimed = journal.claim_extraction(
        job.job_id,
        owner_token="raw-owner-token-private",
        now=utc(2),
    )
    assert claimed is not None

    diagnostics = repr(journal.diagnostics(job.job_id))
    assert "raw-thread-id" not in diagnostics
    assert "raw-owner-token" not in diagnostics
    assert "harmless durable fact" not in diagnostics
    assert set(journal.diagnostics(job.job_id)) >= {
        "thread_hash",
        "status",
        "extraction_attempts",
        "extraction_output_bytes",
        "error_code",
    }


class _FakeUsageMeter:
    """Structural AutonomousSpendGate double for the budget wiring (#388)."""

    def __init__(self, *, allowed: bool) -> None:
        self.allowed = allowed
        self.reserves: list[tuple[str, int, int]] = []
        self.refunds: list[tuple[str, int, int]] = []

    def reserve_autonomous_spend(
        self,
        provider: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        requests: int = 0,
    ) -> Any:
        self.reserves.append((provider, input_tokens, requests))

        class _Reservation:
            allowed = self.allowed

            @staticmethod
            def reason() -> str:
                return "codex used 1000 of 1000 budget tokens (blocked)"

        return _Reservation()

    def refund_reservation(self, reservation: Any) -> None:
        self.refunds.append(reservation)


@pytest.mark.anyio
async def test_budget_blocked_extraction_defers_without_claiming_or_spending(
    tmp_path: Path,
) -> None:
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(journal)
    backend = SuccessfulBackend()
    meter = _FakeUsageMeter(allowed=False)

    result = await CodexDistillExtractionWorker(
        journal,
        backend,
        owner_token="extract-worker",
        usage_meter=meter,
    ).extract_once(job_id=job.job_id)

    # The provider was never called, the prospective full-cost reservation
    # (8192 + 65536 output + 6 tokens per snapshot byte) was rejected without charging,
    # and the job was not claimed: no extraction attempt is burned while the
    # budget blocks, so the job replays untouched once the daily window resets.
    assert backend.calls == []
    assert meter.reserves == [("codex", 73854, 1)]
    assert meter.refunds == []
    assert result.status is DistillJobStatus.SNAPSHOT_DONE
    assert result.extraction_attempts == 0
    persisted = journal.get(job.job_id)
    assert persisted.status is DistillJobStatus.SNAPSHOT_DONE
    assert persisted.extraction_attempts == 0


@pytest.mark.anyio
async def test_budget_allowed_extraction_meters_one_autonomous_request(
    tmp_path: Path,
) -> None:
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(journal)
    backend = SuccessfulBackend()
    meter = _FakeUsageMeter(allowed=True)

    result = await CodexDistillExtractionWorker(
        journal,
        backend,
        owner_token="extract-worker",
        usage_meter=meter,
    ).extract_once(job_id=job.job_id)

    assert result.status is DistillJobStatus.EXTRACTION_DONE
    assert len(backend.calls) == 1
    # Admission atomically reserves the full bounded attempt cost up front
    # (8192 + 65536 output + 6 tokens per snapshot byte), so the token budget is
    # consumed even though the backend cannot report actual usage yet.
    assert meter.reserves == [("codex", 73854, 1)]
    assert meter.refunds == []


@pytest.mark.anyio
async def test_extractor_backend_is_charged_independently_from_source_provider(
    tmp_path: Path,
) -> None:
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(journal, provider="claude")
    meter = _FakeUsageMeter(allowed=True)

    result = await CodexDistillExtractionWorker(
        journal,
        SuccessfulBackend(),
        owner_token="piri-extractor-worker",
        usage_meter=meter,
        extractor_provider="piri",
    ).extract_once(job_id=job.job_id)

    assert result.status is DistillJobStatus.EXTRACTION_DONE
    assert meter.reserves == [("piri", 73854, 1)]
    assert result.provider == "claude"


@pytest.mark.anyio
async def test_repeated_autonomous_extraction_consumes_budget_and_blocks(
    tmp_path: Path,
) -> None:
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    meter = UsageMeter(
        tmp_path / "usage-meter.json",
        budgets={"codex": 150000},
        clock=lambda: 1784170800.0,  # fixed instant, one KST day
    )
    backend = SuccessfulBackend()
    worker = CodexDistillExtractionWorker(
        journal,
        backend,
        owner_token="extract-worker",
        usage_meter=meter,
    )
    jobs = [
        snapshot_done_job(journal, thread_id=f"thread-budget-{index}")
        for index in range(6)
    ]

    results = [await worker.extract_once(job_id=job.job_id) for job in jobs]

    # Each attempt prospectively reserves 8192 + 65536 output + 6 x byte_count = 73854
    # tokens, and admission requires the whole reservation to fit under the
    # 150000-token codex budget: exactly two background extractions are
    # admitted (2 x 73854 = 147708; a third would cross the cap) and the
    # recorded total never exceeds the cap. Later jobs defer unclaimed.
    assert len(backend.calls) == 2
    assert [result.status for result in results[:2]] == (
        [DistillJobStatus.EXTRACTION_DONE] * 2
    )
    assert all(
        result.status is DistillJobStatus.SNAPSHOT_DONE for result in results[2:]
    )
    assert all(result.extraction_attempts == 0 for result in results[2:])
    assert meter.used_tokens("codex") == 2 * 73854
    assert meter.used_tokens("codex") <= 150000
    assert (
        meter.reserve_autonomous_spend("codex", input_tokens=73854).allowed is False
    )


@pytest.mark.anyio
async def test_continuation_turns_do_not_defer_extraction(tmp_path: Path) -> None:
    """One 100M-token continuation turn used to block extraction until midnight (#3319)."""

    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    meter = UsageMeter(
        tmp_path / "usage-meter.json",
        budgets={"codex": 150000},
        clock=lambda: 1784170800.0,  # fixed instant, one KST day
    )
    meter.record("codex", MODE_CONTINUATION, input_tokens=100_000_000, requests=1)
    backend = SuccessfulBackend()
    worker = CodexDistillExtractionWorker(
        journal,
        backend,
        owner_token="extract-worker",
        usage_meter=meter,
    )
    jobs = [
        snapshot_done_job(journal, thread_id=f"thread-continuation-{index}")
        for index in range(3)
    ]

    results = [await worker.extract_once(job_id=job.job_id) for job in jobs]

    # Extraction's own use is still capped: two reservations of 73854 tokens
    # fit under 150000, the third defers unclaimed.
    assert [result.status for result in results] == [
        DistillJobStatus.EXTRACTION_DONE,
        DistillJobStatus.EXTRACTION_DONE,
        DistillJobStatus.SNAPSHOT_DONE,
    ]
    assert len(backend.calls) == 2
    assert meter.check_autonomous_spend("codex").used_tokens == 2 * 73854
    assert meter.used_tokens("codex") == 100_000_000 + 2 * 73854


@pytest.mark.anyio
async def test_concurrent_autonomous_extractions_cannot_overrun_the_cap(
    tmp_path: Path,
) -> None:
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    meter = UsageMeter(
        tmp_path / "usage-meter.json",
        budgets={"codex": 150000},
        clock=lambda: 1784170800.0,  # fixed instant, one KST day
    )
    backend = SuccessfulBackend()
    worker = CodexDistillExtractionWorker(
        journal,
        backend,
        owner_token="extract-worker",
        usage_meter=meter,
    )
    jobs = [
        snapshot_done_job(journal, thread_id=f"thread-race-{index}")
        for index in range(6)
    ]

    results = await asyncio.gather(
        *(worker.extract_once(job_id=job.job_id) for job in jobs)
    )

    # Admission and the full prospective charge are one atomic meter step,
    # so even fully concurrent attempts admit exactly two extractions under
    # the 150000-token cap (2 x 8234 fits, a third would cross it); the rest
    # defer unclaimed with nothing charged and the recorded autonomous total
    # never exceeds the configured cap.
    assert len(backend.calls) == 2
    assert meter.used_tokens("codex") == 2 * 73854
    assert meter.used_tokens("codex") <= 150000
    done = [r for r in results if r.status is DistillJobStatus.EXTRACTION_DONE]
    deferred = [r for r in results if r.status is DistillJobStatus.SNAPSHOT_DONE]
    assert len(done) == 2
    assert len(deferred) == 4
    assert all(result.extraction_attempts == 0 for result in deferred)
    assert (
        meter.reserve_autonomous_spend("codex", input_tokens=73854).allowed is False
    )


@pytest.mark.anyio
async def test_oversized_attempt_is_rejected_before_the_provider_call(
    tmp_path: Path,
) -> None:
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    # 4000 snapshot bytes -> 8192 + 8000 = 16192 prospective tokens, which can
    # never fit under a 3000-token budget.
    job = snapshot_done_job(journal, thread_id="thread-huge", text="x" * 4000)
    meter = UsageMeter(
        tmp_path / "usage-meter.json",
        budgets={"codex": 3000},
        clock=lambda: 1784170800.0,
    )
    backend = SuccessfulBackend()

    result = await CodexDistillExtractionWorker(
        journal,
        backend,
        owner_token="extract-worker",
        usage_meter=meter,
    ).extract_once(job_id=job.job_id)

    # The single attempt's bounded cost exceeds the cap, so it is rejected
    # outright before any claim or provider call and nothing is charged: the
    # recorded autonomous total cannot cross the configured cap.
    assert backend.calls == []
    assert result.status is DistillJobStatus.SNAPSHOT_DONE
    assert result.extraction_attempts == 0
    assert meter.used_tokens("codex") == 0


@pytest.mark.anyio
async def test_prevalidation_failure_refunds_its_reservation(tmp_path: Path) -> None:
    """A pre-provider validation failure must not keep the reserved budget.

    Regression (#869 sweep): only the unclaimed path refunded. A job whose
    snapshot fails the thread-hash check exits before ``backend.extract``
    runs, so the provider was never called — yet the prospective reservation
    stayed charged, letting one malformed job drain the daily autonomous cap
    one tick at a time.
    """

    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(journal)
    backend = SuccessfulBackend()
    meter = _FakeUsageMeter(allowed=True)
    worker = CodexDistillExtractionWorker(
        journal,
        backend,
        owner_token="extract-worker",
        usage_meter=meter,
    )

    # Force the pre-provider validation to fail. DistillJob validates its own
    # thread identity, so mismatch the SNAPSHOT side instead — which is
    # exactly what the production guard compares
    # (`snapshot.thread_hash != claimed.thread_hash`).
    original_claim = journal.claim_extraction

    def _claim_with_mismatched_snapshot(*args: Any, **kwargs: Any) -> Any:
        claimed = original_claim(*args, **kwargs)
        if claimed is None or claimed.snapshot is None:
            return claimed
        return replace(
            claimed,
            snapshot=replace(claimed.snapshot, thread_hash="f" * 64),
        )

    journal.claim_extraction = _claim_with_mismatched_snapshot  # type: ignore[method-assign]

    result = await worker.extract_once(job_id=job.job_id)

    assert backend.calls == []
    assert len(meter.reserves) == 1
    # The reservation for work the provider never did is returned.
    assert len(meter.refunds) == 1
    assert result.error_code == "snapshot_thread_mismatch"


@pytest.mark.anyio
async def test_noop_invocations_refund_their_reservation(tmp_path: Path) -> None:
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(journal)
    meter = UsageMeter(
        tmp_path / "usage-meter.json",
        budgets={"codex": 200000},
        clock=lambda: 1784170800.0,
    )
    backend = SuccessfulBackend()
    worker = CodexDistillExtractionWorker(
        journal,
        backend,
        owner_token="extract-worker",
        usage_meter=meter,
    )

    first = await worker.extract_once(job_id=job.job_id)
    second = await worker.extract_once(job_id=job.job_id)

    # The second invocation reserved, lost the claim (the job is already
    # done), and refunded the exact reservation: repeated no-op invocations
    # cannot drain the budget.
    assert first.status is DistillJobStatus.EXTRACTION_DONE
    assert second.status is DistillJobStatus.EXTRACTION_DONE
    assert len(backend.calls) == 1
    assert meter.used_tokens("codex") == 73854
    raw = json.loads((tmp_path / "usage-meter.json").read_text(encoding="utf-8"))
    autonomous = raw["days"]["2026-07-16"]["codex"]["autonomous"]
    assert autonomous == {"input_tokens": 73854, "output_tokens": 0, "requests": 1}


@pytest.mark.anyio
async def test_high_entropy_maximal_snapshot_cannot_exceed_the_cap(
    tmp_path: Path,
) -> None:
    # Reviewer probe: a valid 64 KiB high-entropy punctuation snapshot
    # tokenizes far above bytes/2. The worst-case reservation (8192 + 2
    # tokens per byte = 466944 incl. output allowance) can never fit the previously-admitting
    # 34816-token cap, so the attempt defers before any claim or provider
    # call and recorded autonomous spend stays at zero (<= cap).
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(
        journal, thread_id="thread-entropy", text='!?.;:"' * (65536 // 6) + "!" * 4
    )
    meter = UsageMeter(
        tmp_path / "usage-meter.json",
        budgets={"codex": 34816},
        clock=lambda: 1784170800.0,
    )
    backend = SuccessfulBackend()

    result = await CodexDistillExtractionWorker(
        journal,
        backend,
        owner_token="extract-worker",
        usage_meter=meter,
    ).extract_once(job_id=job.job_id)

    assert backend.calls == []
    assert result.status is DistillJobStatus.SNAPSHOT_DONE
    assert result.extraction_attempts == 0
    assert meter.used_tokens("codex") == 0
    assert meter.used_tokens("codex") <= 34816


@pytest.mark.anyio
async def test_budget_equal_to_input_estimate_cannot_admit_output_overrun(
    tmp_path: Path,
) -> None:
    # Reviewer probe: a budget sized to the OLD input-only reservation must
    # not admit an attempt whose schema-valid output alone can reach ~33k
    # tokens. The reservation now includes the backend's output-size cap, so
    # this attempt defers before any claim or provider call.
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(journal)
    meter = UsageMeter(
        tmp_path / "usage-meter.json",
        budgets={"codex": 8234},
        clock=lambda: 1784170800.0,
    )
    backend = SuccessfulBackend()

    result = await CodexDistillExtractionWorker(
        journal,
        backend,
        owner_token="extract-worker",
        usage_meter=meter,
    ).extract_once(job_id=job.job_id)

    assert backend.calls == []
    assert result.status is DistillJobStatus.SNAPSHOT_DONE
    assert meter.used_tokens("codex") == 0


@pytest.mark.anyio
@pytest.mark.parametrize("blocked_by", ["disabled", "cooldown", "budget"])
async def test_danso_production_guards_defer_without_claim_or_dispatch(tmp_path, blocked_by):
    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(journal, provider="danso")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    guard = DistillGuard(state_dir=state)
    if blocked_by == "disabled":
        (state / "distill.disabled").touch(mode=0o600)
    if blocked_by == "cooldown":
        guard.trip("danso", "gpt-5.6-luna", error_code="distill_rate_limited", cooldown_seconds=600)
        assert guard.decision("piri", "gpt-5.6-luna").allowed
        assert guard.decision("danso", "other-model").allowed
    backend = SuccessfulBackend()
    meter = UsageMeter(tmp_path / "usage.json", budgets={"danso": 1 if blocked_by == "budget" else 500000})
    worker = CodexDistillExtractionWorker(journal, backend, usage_meter=meter,
        guard=guard, extractor_provider="danso", model="gpt-5.6-luna", wiki_enabled=False)
    result = await worker.extract_once(job_id=job.job_id)
    assert result.status is DistillJobStatus.SNAPSHOT_DONE
    assert result.extraction_attempts == 0 and backend.calls == []


@pytest.mark.anyio
async def test_accounting_records_the_model_the_backend_actually_received(
    tmp_path: Path,
) -> None:
    """The receipt has to name a model, not the `provider-default` sentinel.

    Measured on yukson: the bridge distill lane ran on claude-opus-5 inherited
    from its systemd unit, and every journal entry read "provider-default" --
    so the model that did the work could only be recovered by reading the unit
    file and the live process argv.
    """

    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(journal)

    class Backend:
        effective_model = "claude-opus-5"

        async def extract(self, extraction_input: DistillExtractionInput) -> Any:
            del extraction_input
            raise CodexDistillBackendError("codex_distill_output_invalid")

    result = await CodexDistillExtractionWorker(
        journal,
        Backend(),
        owner_token="extract-worker",
        usage_meter=None,
    ).extract_once(job_id=job.job_id)

    assert result.extraction_accounting[0].model == "claude-opus-5"


@pytest.mark.parametrize("reported", [None, "", 17, "bad model name", "x" * 200])
@pytest.mark.anyio
async def test_accounting_falls_back_to_the_configured_label_on_an_unusable_report(
    tmp_path: Path,
    reported: Any,
) -> None:
    """An enrichment must never make the receipt worse than it already was.

    A backend that cannot resolve its model, or reports something unusable,
    leaves the configured label in place rather than an invented value.
    """

    journal = DistillJournal(tmp_path / "journal")
    journal.initialize()
    job = snapshot_done_job(journal)

    class Backend:
        effective_model = reported

        async def extract(self, extraction_input: DistillExtractionInput) -> Any:
            del extraction_input
            raise CodexDistillBackendError("codex_distill_output_invalid")

    result = await CodexDistillExtractionWorker(
        journal,
        Backend(),
        owner_token="extract-worker",
        usage_meter=None,
    ).extract_once(job_id=job.job_id)

    assert result.extraction_accounting[0].model == "provider-default"
