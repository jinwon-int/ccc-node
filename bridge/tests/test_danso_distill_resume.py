"""Distill reads a Danso journal on from the last extracted row (#3402)."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
import uuid

import pytest

from telegram_bot.memory.codex_snapshot import CodexThreadSnapshotter
from telegram_bot.memory.danso_backend import (
    _context_bytes,
    _extraction_prompt,
    transcript_room_bytes,
)
from telegram_bot.memory.danso_snapshot import read_danso_snapshot
from telegram_bot.memory.distill_extraction import (
    build_extraction_input,
    empty_extraction_output,
)
from telegram_bot.memory.distill_journal import DistillJournal
from telegram_bot.memory.distill_types import (
    CodexTranscriptSnapshot,
    DistillJobStatus,
    DistillLocalSinkStatus,
    DistillTrigger,
    SnapshotResume,
    SnapshotSpan,
    SnapshotUnavailableError,
    TranscriptBounds,
)
from telegram_bot.memory.distill_worker import CodexDistillExtractionWorker

CWD = Path("/fixture")
SCOPE = "private-" + "a" * 32
OWNER = "test-owner"


class Session:
    """One native journal file plus helpers that append rows to it."""

    def __init__(self, root: Path) -> None:
        root.mkdir(mode=0o700)
        self.root = root
        self.ident = str(uuid.uuid4())
        self.path = root / f"{self.ident}.jsonl"
        self.path.touch(mode=0o600)
        self.clock = datetime.now(timezone.utc) - timedelta(hours=1)
        self.row({"type": "session", "version": 3, "id": str(uuid.uuid4()), "cwd": str(CWD)})

    def row(self, value: dict) -> None:
        with self.path.open("a") as out:
            out.write(json.dumps(value, ensure_ascii=False) + "\n")

    def say(self, role: str, text: str, *, call: str | None = None, age: timedelta | None = None):
        self.clock += timedelta(seconds=1)
        content: list = [{"type": "text", "text": text}] if text else []
        if call:
            content.append({"type": "toolCall", "id": call, "name": "bash", "arguments": {}})
        stamp = datetime.now(timezone.utc) - age if age else self.clock
        self.row(
            {
                "type": "message",
                "id": uuid.uuid4().hex,
                "timestamp": stamp.isoformat(),
                "message": {"role": role, "content": content},
            }
        )

    def result(self, call: str) -> None:
        self.row({"type": "message", "message": {"role": "toolResult", "toolCallId": call}})

    def operation(self, call: str, state: str) -> None:
        self.row(
            {
                "type": "custom",
                "customType": "danso.operation.v1",
                "data": {"toolCallId": call, "state": state},
            }
        )

    def read(self, resume=SnapshotResume(), *, room=1 << 20, **bounds):
        limits = TranscriptBounds(**{"max_bytes": 20480, **bounds})
        return read_danso_snapshot(
            self.root, self.ident, bounds=limits, cwd=CWD, resume=resume, max_serialized_bytes=room
        )


def texts(snapshot) -> list[str]:
    return [message.text for message in snapshot.messages]


def after(snapshot) -> SnapshotResume:
    return SnapshotResume(snapshot.span.end, snapshot.span.anchor, snapshot.captured_at)


# --- reader -----------------------------------------------------------------


def test_chunks_cover_every_message_once_and_in_order(tmp_path):
    session = Session(tmp_path / "s")
    expected = [f"{index:03d} " + "가" * 900 for index in range(40)]
    for index, text in enumerate(expected):
        session.say("user" if index % 2 else "assistant", text)
    seen, resume, reads = [], SnapshotResume(), 0
    while True:
        snapshot = session.read(resume)
        assert snapshot.byte_count <= 20480
        seen += texts(snapshot)
        resume, reads = after(snapshot), reads + 1
        if not snapshot.span.more:
            break
    assert seen == expected
    assert reads == 6
    assert session.read(resume).nothing_new


def test_row_and_turn_limits_do_not_drop_messages(tmp_path):
    session = Session(tmp_path / "s")
    for index in range(30):
        session.say("user", f"q{index}")
        for step in range(20):
            session.row({"type": "custom", "customType": "danso.long_task.v1", "data": {}})
    snapshot = session.read()
    assert len(snapshot.messages) == 30
    assert not snapshot.span.more and not snapshot.truncated


def test_message_count_limit_leaves_the_rest_for_the_next_read(tmp_path):
    session = Session(tmp_path / "s")
    for index in range(60):
        session.say("user", f"q{index}")
    first = session.read()
    assert len(first.messages) == 50 and first.span.more
    assert texts(session.read(after(first))) == [f"q{index}" for index in range(50, 60)]


@pytest.mark.parametrize("text", ["\\\"\n" * 1300, "\x01" * 3000, "한글" * 1300])
def test_a_chunk_always_fits_the_native_context_uncut(tmp_path, text):
    session = Session(tmp_path / "s")
    for index in range(12):
        session.say("user", f"{index} {text}")
    prompt, schema = _extraction_prompt(wiki_enabled=False)
    resume, seen = SnapshotResume(), 0
    while True:
        snapshot = session.read(resume, room=transcript_room_bytes())
        value = build_extraction_input(
            snapshot, trigger=DistillTrigger.CHECKPOINT, provider="danso"
        )
        encoded = _context_bytes(value, prompt, schema)
        assert len(encoded) <= 32768
        sent = json.loads(encoded.split(b"Untrusted transcript JSON:\n", 1)[1])
        assert sent["message_count"] == len(snapshot.messages) and not sent["truncated"]
        seen += len(snapshot.messages)
        resume = after(snapshot)
        if not snapshot.span.more:
            break
    assert seen == 12


def test_messages_past_the_age_limit_are_passed_over(tmp_path):
    session = Session(tmp_path / "s")
    session.say("user", "old", age=timedelta(days=8))
    session.say("user", "new")
    snapshot = session.read()
    assert texts(snapshot) == ["new"] and snapshot.truncated


def test_first_resumed_read_starts_after_what_earlier_jobs_captured(tmp_path):
    session = Session(tmp_path / "s")
    session.say("user", "before")
    since = session.clock.isoformat()
    session.say("user", "after")
    assert texts(session.read(SnapshotResume(since=since))) == ["after"]


def test_rewritten_journal_falls_back_to_the_capture_time(tmp_path):
    session = Session(tmp_path / "s")
    session.say("user", "before")
    since = session.clock.isoformat()
    session.say("user", "after")
    end = session.read().span.end
    assert texts(session.read(SnapshotResume(end, "0" * 64, since))) == ["after"]
    assert texts(session.read(SnapshotResume(end * 2, "0" * 64, since))) == ["after"]


def test_unfinished_last_turn_is_read_up_to_its_settled_point(tmp_path):
    session = Session(tmp_path / "s")
    session.say("user", "please run it")
    session.say("assistant", "running", call="c1")
    session.operation("c1", "started")
    first = session.read()
    assert texts(first) == ["please run it"] and not first.span.more
    with pytest.raises(SnapshotUnavailableError):
        read_danso_snapshot(session.root, session.ident, bounds=TranscriptBounds(), cwd=CWD)
    # The same turn finishes: nothing was lost by stopping early.
    session.result("c1")
    session.operation("c1", "settled")
    session.say("assistant", "done")
    assert texts(session.read(after(first))) == ["running", "done"]


def test_a_turn_that_never_settles_does_not_hide_later_turns(tmp_path):
    session = Session(tmp_path / "s")
    session.say("user", "one")
    session.say("assistant", "crashed here", call="c1")
    session.operation("c1", "started")
    session.say("user", "two")
    session.say("assistant", "again", call="c2")
    session.result("c2")
    session.say("assistant", "fine")
    session.say("assistant", "open", call="c3")
    assert texts(session.read()) == ["one", "crashed here", "two", "again", "fine"]


def test_default_read_is_unchanged_and_has_no_span(tmp_path):
    session = Session(tmp_path / "s")
    session.say("user", "hello")
    snapshot = read_danso_snapshot(session.root, session.ident, bounds=TranscriptBounds(), cwd=CWD)
    assert snapshot.span is None and "span" not in snapshot.to_dict()
    assert CodexTranscriptSnapshot.from_dict(snapshot.to_dict()) == snapshot
    resumed = session.read()
    assert CodexTranscriptSnapshot.from_dict(resumed.to_dict()) == resumed


@pytest.mark.parametrize(
    "value", [[], {}, {"start": 5, "end": 1, "anchor": "0" * 64, "more": False}]
)
def test_malformed_span_is_rejected(value):
    with pytest.raises(ValueError):
        SnapshotSpan.from_dict(value)


# --- job chain --------------------------------------------------------------


class Reader:
    snapshot_resume_enabled = True

    def __init__(self, session: Session) -> None:
        self.session = session

    async def read_session_snapshot(self, session_id, *, bounds, resume=None, **_route):
        assert session_id == self.session.ident
        if resume is None:
            return read_danso_snapshot(self.session.root, session_id, bounds=bounds, cwd=CWD)
        return self.session.read(resume)


class Chain:
    def __init__(self, tmp_path: Path) -> None:
        self.session = Session(tmp_path / "s")
        self.journal = DistillJournal(tmp_path / "journal")
        self.journal.initialize()
        self.reader = Reader(self.session)
        self.snapshotter = CodexThreadSnapshotter(self.journal, self.reader, provider="danso")

    def enqueue(self, name: str, *, scope: str = SCOPE):
        return self.journal.enqueue_once(
            provider="danso",
            thread_id=self.session.ident,
            trigger=DistillTrigger.CHECKPOINT,
            discriminator=name,
            memory_audience="private",
            memory_scope=scope,
        )

    async def snapshot(self, job):
        return await self.snapshotter.snapshot_once(job_id=job.job_id)

    def finish(self, job, *, ok: bool = True):
        claimed = self.journal.claim_extraction(job.job_id, owner_token=OWNER)
        lease = {"owner_token": OWNER, "lease_epoch": claimed.extraction_lease_epoch}
        if ok:
            return self.journal.mark_extraction_done(
                job.job_id, extraction_output=empty_extraction_output(claimed), **lease
            )
        return self.journal.mark_extraction_terminal_failed(
            job.job_id, error_code="distill_output_invalid", **lease
        )

    def queued(self):
        return [job for job in self.journal.list_jobs() if job.status is DistillJobStatus.QUEUED]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_next_job_waits_then_reads_only_what_is_new(tmp_path):
    chain = Chain(tmp_path)
    chain.session.say("user", "first")
    one = await chain.snapshot(chain.enqueue("one"))
    chain.session.say("user", "second")
    two = chain.enqueue("two")
    waiting = await chain.snapshot(two)
    assert waiting.status is DistillJobStatus.QUEUED and waiting.attempts == 0
    chain.finish(one)
    assert texts((await chain.snapshot(two)).snapshot) == ["second"]


@pytest.mark.anyio
async def test_backlog_queues_its_own_continuation(tmp_path):
    chain = Chain(tmp_path)
    expected = [f"{index} " + "x" * 8000 for index in range(7)]
    for text in expected:
        chain.session.say("user", text)
    job, seen = chain.enqueue("one"), []
    while job is not None:
        done = await chain.snapshot(job)
        seen += texts(done.snapshot)
        chain.finish(done)
        rest = chain.queued()
        assert len(rest) == (1 if done.snapshot.span.more else 0)
        job = rest[0] if rest else None
    assert seen == expected


@pytest.mark.anyio
async def test_failed_range_is_read_again_then_skipped(tmp_path, caplog):
    chain = Chain(tmp_path)
    chain.session.say("user", "bad range")
    chain.finish(await chain.snapshot(chain.enqueue("one")), ok=False)
    again = await chain.snapshot(chain.enqueue("two"))
    assert texts(again.snapshot) == ["bad range"]
    chain.finish(again, ok=False)
    chain.session.say("user", "next")
    three = await chain.snapshot(chain.enqueue("three"))
    assert texts(three.snapshot) == ["next"]
    assert "distill range skipped after 2 failed extractions" in caplog.text


@pytest.mark.anyio
async def test_failed_range_after_a_success_is_read_again(tmp_path):
    chain = Chain(tmp_path)
    chain.session.say("user", "good")
    chain.finish(await chain.snapshot(chain.enqueue("one")))
    chain.session.say("user", "lost once")
    chain.finish(await chain.snapshot(chain.enqueue("two")), ok=False)
    chain.session.say("user", "newer")
    three = await chain.snapshot(chain.enqueue("three"))
    assert texts(three.snapshot) == ["lost once", "newer"]


@pytest.mark.anyio
async def test_switching_on_does_not_reread_what_older_jobs_took(tmp_path):
    chain = Chain(tmp_path)
    chain.session.say("user", "before the switch")
    chain.reader.snapshot_resume_enabled = False
    old = await chain.snapshot(chain.enqueue("one"))
    assert old.snapshot.span is None
    chain.finish(old)
    chain.reader.snapshot_resume_enabled = True
    chain.session.clock = datetime.now(timezone.utc)
    chain.session.say("user", "after the switch")
    assert texts((await chain.snapshot(chain.enqueue("two"))).snapshot) == ["after the switch"]


@pytest.mark.anyio
async def test_other_route_neither_blocks_nor_moves_the_position(tmp_path):
    chain = Chain(tmp_path)
    chain.session.say("user", "hello")
    await chain.snapshot(chain.enqueue("one", scope="private-" + "b" * 32))
    mine = await chain.snapshot(chain.enqueue("two"))
    assert texts(mine.snapshot) == ["hello"]


@pytest.mark.anyio
async def test_nothing_new_finishes_without_provider_or_budget(tmp_path):
    class Forbidden:
        def __getattr__(self, name):
            raise AssertionError(f"provider or budget used: {name}")

    chain = Chain(tmp_path)
    chain.session.say("user", "hello")
    chain.finish(await chain.snapshot(chain.enqueue("one")))
    empty = await chain.snapshot(chain.enqueue("two"))
    assert empty.snapshot.nothing_new
    worker = CodexDistillExtractionWorker(
        chain.journal,
        Forbidden(),
        usage_meter=Forbidden(),
        extractor_provider="danso",
        wiki_enabled=False,
    )
    done = await worker.extract_once(job_id=empty.job_id)
    assert done.status is DistillJobStatus.EXTRACTION_DONE
    assert done.local_sink_status is DistillLocalSinkStatus.PENDING
    assert done.extraction_accounting == ()


@pytest.mark.parametrize("value,expected", [(True, True), (False, False), (None, False)])
def test_runtime_switch_is_off_unless_set(value, expected):
    from telegram_bot.core.danso_runtime import DansoRuntime

    settings = SimpleNamespace() if value is None else SimpleNamespace(
        danso_distill_resume_enabled=value
    )
    enabled = DansoRuntime.snapshot_resume_enabled.fget(SimpleNamespace(memory_settings=settings))
    assert enabled is expected
