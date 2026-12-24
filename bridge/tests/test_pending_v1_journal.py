"""Shared-core and legacy pending-v1 contracts for Claude distill recovery."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
from pathlib import Path
import stat
import sys

import pytest


ADAPTER_PATH = Path(__file__).parents[2] / "claude/hooks/distill/pending_journal.py"
SPEC = importlib.util.spec_from_file_location("ccc_pending_journal_test", ADAPTER_PATH)
assert SPEC is not None and SPEC.loader is not None
pending = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = pending
SPEC.loader.exec_module(pending)
JsonJournalCore = pending.JsonJournalCore


def record(transcript: Path, *, session: str = "session-584") -> dict[str, object]:
    transcript_hash = hashlib.sha256(transcript.read_bytes()).hexdigest()
    job_id = pending._job_id(session, transcript_hash)
    return {
        "schema": pending.SCHEMA,
        "job_id": job_id,
        "transcript_sha256": transcript_hash,
        "session_id": session,
        "transcript_path": str(transcript),
        "source_cwd": "/workspace",
        "source_project": "-workspace",
        "trigger": "sessionend",
        "dryrun": 0,
        "created_at": "2026-08-01T00:00:00Z",
        "isolation_profile": "fleet",
        "wiki_memory_enabled": "1",
        "memory_audience_scoped": "0",
        "memory_audience": "legacy",
        "memory_scope": "",
        "honcho_memory_enabled": "1",
        "memory_user_label": "Owner",
        "memory_assistant_label": "Assistant",
    }


def test_legacy_id_is_byte_compatible_and_adapter_uses_shared_core(tmp_path: Path) -> None:
    assert pending._job_id("session-584", "a" * 64) == (
        "8cb22e36319eaa54d0d35edf6c1f85b10b7b2e16a33a25124a2d1c3c3c5c60b8"
    )
    assert issubclass(pending.PendingV1Journal, JsonJournalCore)
    assert Path(sys.modules[JsonJournalCore.__module__].__file__).resolve() == (
        Path(__file__).parents[1] / "memory/journal_core.py"
    ).resolve()

    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("body", encoding="utf-8")
    journal = pending.PendingV1Journal(tmp_path / "queue")
    journal.initialize()
    job_id, created = journal.enqueue(record(transcript))

    assert created is True
    assert stat.S_IMODE(journal.root.stat().st_mode) == 0o700
    assert stat.S_IMODE(journal.record_path(job_id).stat().st_mode) == 0o600
    assert stat.S_IMODE((journal.root / ".journal.lock").stat().st_mode) == 0o600


def test_existing_v1_without_audience_fields_drains_in_place(tmp_path: Path) -> None:
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("legacy body", encoding="utf-8")
    value = record(transcript)
    for field in (
        "memory_audience_scoped",
        "memory_audience",
        "memory_scope",
        "honcho_memory_enabled",
        "memory_user_label",
        "memory_assistant_label",
    ):
        value.pop(field)
    journal = pending.PendingV1Journal(tmp_path / "queue")
    journal.initialize()
    job_id = str(value["job_id"])
    with journal._exclusive():
        journal._write_json_unlocked(job_id, value)

    loaded = journal.read(job_id)

    assert loaded["memory_audience_scoped"] == "0"
    assert loaded["memory_audience"] == "legacy"
    assert journal.record_path(job_id).is_file()


def test_dedup_rejects_incompatible_environment_metadata(tmp_path: Path) -> None:
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("body", encoding="utf-8")
    journal = pending.PendingV1Journal(tmp_path / "queue")
    journal.initialize()
    value = record(transcript)
    journal.enqueue(value)
    collision = dict(value, isolation_profile="external")

    with pytest.raises(RuntimeError, match="metadata_collision"):
        journal.enqueue(collision)


def test_unscoped_child_removes_inherited_audience_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("body", encoding="utf-8")
    value = record(transcript)
    monkeypatch.setenv("CCC_MEMORY_AUDIENCE_SCOPED", "1")
    monkeypatch.setenv("CCC_MEMORY_AUDIENCE", "private")
    monkeypatch.setenv("CCC_MEMORY_SCOPE", "private-" + "a" * 32)

    child = pending._child_environment(value)

    assert "CCC_MEMORY_AUDIENCE_SCOPED" not in child
    assert "CCC_MEMORY_AUDIENCE" not in child
    assert "CCC_MEMORY_SCOPE" not in child


def test_scoped_routes_validate_and_reject_inherited_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("body", encoding="utf-8")
    value = dict(
        record(transcript),
        memory_audience_scoped="1",
        memory_audience="private",
        memory_scope="private-" + "a" * 32,
    )
    pending.PendingV1Journal(tmp_path / "queue").validate_record(
        str(value["job_id"]), value
    )
    monkeypatch.setenv("CCC_MEMORY_AUDIENCE", "shared")

    with pytest.raises(RuntimeError, match="memory_route_collision"):
        pending._child_environment(value)

    value["memory_scope"] = "private-raw-user"
    with pytest.raises(ValueError, match="invalid_memory_route"):
        pending.PendingV1Journal(tmp_path / "other").validate_record(
            str(value["job_id"]), value
        )


def test_held_records_do_not_consume_discovery_batch(tmp_path: Path) -> None:
    first_transcript = tmp_path / "first.jsonl"
    second_transcript = tmp_path / "second.jsonl"
    first_transcript.write_text("first", encoding="utf-8")
    second_transcript.write_text("second", encoding="utf-8")
    journal = pending.PendingV1Journal(tmp_path / "queue")
    journal.initialize()
    first_id, _ = journal.enqueue(record(first_transcript, session="first"))
    second_id, _ = journal.enqueue(record(second_transcript, session="second"))

    with journal.claim_record(first_id) as claimed:
        assert claimed
        assert journal.discover_claimable(1) == (second_id,)
        assert stat.S_IMODE(journal.claim_path(first_id).stat().st_mode) == 0o600


def test_corrupt_record_is_retained_and_diagnostic_is_body_free(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    journal = pending.PendingV1Journal(tmp_path / "queue")
    journal.initialize()
    job_id = "a" * 64
    secret = "raw-transcript-secret"
    with journal._exclusive():
        journal._write_json_unlocked(job_id, {"schema": secret})

    rc = pending.main(
        ["run", str(journal.root), str(journal.record_path(job_id)), "/bin/false"]
    )

    assert rc == pending.INVALID_EXIT
    assert journal.record_path(job_id).is_file()
    assert secret not in capsys.readouterr().err


def _write_script(path: Path, body: str) -> Path:
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(0o700)
    return path


def _fresh_created_at() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def test_attempts_cap_dead_letters_instead_of_backing_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1250: backoff spaces retries; the cap ends them (sogyo 0->134 pile)."""
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("body", encoding="utf-8")
    journal = pending.PendingV1Journal(tmp_path / "queue")
    journal.initialize()
    value = dict(record(transcript), created_at=_fresh_created_at())
    job_id, _ = journal.enqueue(value)
    script = _write_script(tmp_path / "worker.sh", "exit 1")
    monkeypatch.setenv("CCC_DISTILL_PENDING_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("CCC_DISTILL_PENDING_MAX_AGE_HOURS", "48")

    first = pending.main(
        ["run", str(journal.root), str(journal.record_path(job_id)), str(script)]
    )

    assert first == 1
    assert journal.read(job_id)["fail_count"] == 1

    second = pending.main(
        ["run", str(journal.root), str(journal.record_path(job_id)), str(script)]
    )

    assert second == pending.DEAD_EXIT
    assert not journal.record_path(job_id).is_file()
    dead = journal.root / "dead" / f"{job_id}.json"
    assert dead.is_file()
    assert stat.S_IMODE(dead.stat().st_mode) == 0o600
    assert stat.S_IMODE((journal.root / "dead").stat().st_mode) == 0o700
    assert journal.discover_claimable(5) == ()


def test_expired_record_dead_letters_without_running_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("body", encoding="utf-8")
    journal = pending.PendingV1Journal(tmp_path / "queue")
    journal.initialize()
    # The shared fixture timestamp (2026-08-01) is far beyond the default TTL.
    job_id, _ = journal.enqueue(record(transcript))
    marker = tmp_path / "script-ran"
    script = _write_script(tmp_path / "worker.sh", f"touch {marker}")
    monkeypatch.setenv("CCC_DISTILL_PENDING_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("CCC_DISTILL_PENDING_MAX_AGE_HOURS", "48")

    rc = pending.main(["run", str(journal.root), str(journal.record_path(job_id)), str(script)])

    assert rc == pending.DEAD_EXIT
    assert not marker.exists()
    assert not journal.record_path(job_id).is_file()
    assert (journal.root / "dead" / f"{job_id}.json").is_file()


def test_successful_run_still_completes_and_leaves_no_dead_letter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("body", encoding="utf-8")
    journal = pending.PendingV1Journal(tmp_path / "queue")
    journal.initialize()
    value = dict(record(transcript), created_at=_fresh_created_at())
    job_id, _ = journal.enqueue(value)
    script = _write_script(tmp_path / "worker.sh", f"exit {pending.SUCCESS_TOKEN}")
    monkeypatch.setenv("CCC_DISTILL_PENDING_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("CCC_DISTILL_PENDING_MAX_AGE_HOURS", "48")

    rc = pending.main(["run", str(journal.root), str(journal.record_path(job_id)), str(script)])

    assert rc == 0
    assert not journal.record_path(job_id).is_file()
    assert not (journal.root / "dead").exists()


def test_replay_from_a_bridge_session_reaches_the_distill_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3347: the launching bridge session's marker must not stop the replay.

    Runs the real distill.sh. A provider cooldown stops the pipeline right
    after it starts, so no model is called.
    """
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("body", encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir()
    (state / "distill.cooldown").write_text(
        '{"class":"rate_limited","until":"2099-01-01T00:00:00Z"}', encoding="utf-8"
    )
    journal = pending.PendingV1Journal(state / "distill-pending")
    journal.initialize()
    job_id, _ = journal.enqueue(dict(record(transcript), created_at=_fresh_created_at()))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CCC_STATE_DIR", str(state))
    monkeypatch.setenv("CCC_BRIDGE_DISTILL_MANAGED", "1")
    monkeypatch.delenv("CLAUDE_DISTILL_INFLIGHT", raising=False)
    monkeypatch.delenv("CCC_AUTONOMY", raising=False)
    script = ADAPTER_PATH.parents[1] / "distill.sh"

    pending.main(["run", str(journal.root), str(journal.record_path(job_id)), str(script)])

    log = state / "distill.log"
    assert log.is_file(), "distill.sh exited before the pipeline started"
    assert "extract skipped reason=provider-cooldown" in log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("worker", "expected"),
    [
        ("exit 1", "extract_failed"),
        (
            'printf \'{"class":"weekly_limit","ec":1,"at":"%s"}\' '
            '"$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$CCC_STATE_DIR/distill-last-error.json"; exit 1',
            "weekly_limit",
        ),
    ],
    ids=["stale-class-ignored", "own-class-kept"],
)
def test_retry_uses_only_the_class_recorded_by_its_own_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker: str, expected: str
) -> None:
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("body", encoding="utf-8")
    journal = pending.PendingV1Journal(tmp_path / "queue")
    journal.initialize()
    job_id, _ = journal.enqueue(dict(record(transcript), created_at=_fresh_created_at()))
    (tmp_path / "distill-last-error.json").write_text(
        '{"class":"weekly_limit","ec":1,"at":"2026-08-01T00:00:00Z"}', encoding="utf-8"
    )
    monkeypatch.setenv("CCC_STATE_DIR", str(tmp_path))
    script = _write_script(tmp_path / "worker.sh", worker)

    rc = pending.main(["run", str(journal.root), str(journal.record_path(job_id)), str(script)])

    assert rc == 1
    assert journal.read(job_id)["last_error_class"] == expected


def test_child_capture_time_is_the_record_enqueue_time_never_inherited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2310 L1: the resume capture time is the job's created_at."""
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("body", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_DISTILL_CAPTURED_AT", "2099-01-01T00:00:00Z")

    child = pending._child_environment(record(transcript))
    assert child["CLAUDE_DISTILL_CAPTURED_AT"] == "2026-08-01T00:00:00Z"

    unparseable = dict(record(transcript), created_at="not-a-time")
    assert "CLAUDE_DISTILL_CAPTURED_AT" not in pending._child_environment(unparseable)


def test_child_capture_time_from_a_clock_ahead_is_clamped_to_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2310 review: a future created_at must not outrank every bridge capture."""
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("body", encoding="utf-8")
    monkeypatch.delenv("CLAUDE_DISTILL_CAPTURED_AT", raising=False)

    before = datetime.now(timezone.utc)
    future = dict(record(transcript), created_at="2099-01-01T00:00:00Z")
    stamped = pending._parse_iso(pending._child_environment(future)["CLAUDE_DISTILL_CAPTURED_AT"])
    assert stamped is not None
    assert before - timedelta(seconds=1) <= stamped <= datetime.now(timezone.utc)


def test_replayed_job_keeps_its_original_capture_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2310 L1: a pending-drain replay hands the re-entered distill.sh the
    capture time recorded at enqueue — not the replay time — even after a
    failed attempt rewrote the record."""
    from datetime import datetime, timedelta, timezone

    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("body", encoding="utf-8")
    journal = pending.PendingV1Journal(tmp_path / "queue")
    journal.initialize()
    enqueued = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
    enqueued = enqueued.replace("+00:00", "Z")
    job_id, _ = journal.enqueue(dict(record(transcript), created_at=enqueued))
    seen = tmp_path / "captured"
    monkeypatch.setenv("CCC_DISTILL_PENDING_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("CCC_DISTILL_PENDING_MAX_AGE_HOURS", "48")
    job = str(journal.record_path(job_id))

    failing = _write_script(tmp_path / "fail.sh", "exit 1")
    assert pending.main(["run", str(journal.root), job, str(failing)]) == 1
    replay = _write_script(
        tmp_path / "replay.sh",
        f'printf %s "$CLAUDE_DISTILL_CAPTURED_AT" > {seen}\nexit {pending.SUCCESS_TOKEN}',
    )
    assert pending.main(["run", str(journal.root), job, str(replay)]) == 0

    assert seen.read_text() == enqueued
