"""Unit tests for the durable external-wait registry and route binding (#740)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from telegram_bot.core.external_wait import (
    ACK_ACKED,
    TERMINAL_EXPIRED,
    TERMINAL_OWNER_CANCEL,
    TERMINAL_SUCCESS,
    ExternalWaitRegistry,
    ExternalWaitValidationError,
    SOURCE_LOCAL_TASK,
    clear_active_turn,
    default_active_turns_path,
    default_registry_path,
    publish_active_turn,
    resolve_active_route,
    validate_head_sha,
    validate_pr_number,
    validate_repo,
    validate_summary,
)


def _register(registry: ExternalWaitRegistry, **overrides) -> str:
    params = {
        "repo": "jinwon-int/ccc-node",
        "pr_number": 123,
        "head_sha": "abc1234",
        "user_id": 7,
        "chat_id": 70,
        "session_id": "sess-1",
        "summary": "merge when green",
        "timeout_seconds": 600,
        "poll_interval_seconds": 30,
        "now": 1_000.0,
    }
    params.update(overrides)
    return registry.register(**params)


def test_validation_is_bounded_and_body_free() -> None:
    with pytest.raises(ExternalWaitValidationError):
        validate_repo("not-a-repo")
    with pytest.raises(ExternalWaitValidationError):
        validate_pr_number(0)
    with pytest.raises(ExternalWaitValidationError):
        validate_pr_number("abc")
    with pytest.raises(ExternalWaitValidationError):
        validate_head_sha("not hex!")
    assert validate_repo(" a/b ") == "a/b"
    assert validate_pr_number("42") == 42
    assert validate_head_sha("ABC1234") == "abc1234"
    assert validate_summary("  many\n\nspaces   here ") == "many spaces here"
    assert len(validate_summary("x" * 500)) == 200


def test_register_is_idempotent_per_natural_key(tmp_path: Path) -> None:
    registry = ExternalWaitRegistry(default_registry_path(tmp_path))

    first = _register(registry)
    second = _register(registry)
    different_head = _register(registry, head_sha="def5678")

    assert first == second
    assert different_head != first
    assert len(registry.records()) == 2


def test_finish_journals_wake_and_first_write_wins(tmp_path: Path) -> None:
    registry = ExternalWaitRegistry(default_registry_path(tmp_path))
    wait_id = _register(registry)

    assert registry.finish(wait_id, TERMINAL_SUCCESS, now=1_100.0) is True
    assert registry.finish(wait_id, TERMINAL_EXPIRED, now=1_200.0) is False

    record = registry.get(wait_id)
    assert record["state"] == TERMINAL_SUCCESS
    assert record["terminal_status"] == TERMINAL_SUCCESS
    pending = registry.pending_wakes()
    assert [rec["wait_id"] for rec in pending] == [wait_id]


def test_wake_journal_retries_then_settles(tmp_path: Path) -> None:
    registry = ExternalWaitRegistry(default_registry_path(tmp_path))
    wait_id = _register(registry)
    registry.finish(wait_id, TERMINAL_SUCCESS, now=1_100.0)

    registry.mark_wake(wait_id, delivered=False)
    assert registry.pending_wakes()[0]["wake"]["attempts"] == 1
    registry.mark_wake(wait_id, delivered=True)
    assert registry.pending_wakes() == []
    assert registry.get(wait_id)["wake"]["state"] == "done"


def test_wake_journal_gives_up_after_bounded_attempts(tmp_path: Path) -> None:
    registry = ExternalWaitRegistry(default_registry_path(tmp_path))
    wait_id = _register(registry)
    registry.finish(wait_id, TERMINAL_SUCCESS, now=1_100.0)

    for _ in range(10):
        registry.mark_wake(wait_id, delivered=False)

    assert registry.pending_wakes() == []
    assert registry.get(wait_id)["wake"]["state"] == "failed"


def test_failed_delivery_schedules_the_retry_with_a_growing_delay(tmp_path: Path) -> None:
    """#2740: ten attempts used to be spent on ten consecutive 5 s ticks."""
    registry = ExternalWaitRegistry(default_registry_path(tmp_path))
    wait_id = _register(registry)
    registry.finish(wait_id, TERMINAL_SUCCESS, now=1_100.0)
    assert [rec["wait_id"] for rec in registry.due_wakes(now=1_100.0)] == [wait_id]  # never tried: due

    registry.mark_wake(wait_id, delivered=False, now=1_100.0)
    assert registry.get(wait_id)["wake"]["next_attempt_epoch"] == 1_105.0
    assert registry.due_wakes(now=1_104.9) == []
    assert [rec["wait_id"] for rec in registry.due_wakes(now=1_105.0)] == [wait_id]
    assert registry.pending_wakes()  # still owed, just not due

    delays = [ExternalWaitRegistry.wake_retry_delay(n) for n in range(1, 10)]
    assert delays == [5.0, 10.0, 20.0, 40.0, 80.0, 160.0, 320.0, 640.0, 900.0]
    assert sum(delays) > 30 * 60  # the nine retries span half an hour, not 50 seconds
    assert ExternalWaitRegistry.wake_retry_delay(500) == 900.0


def test_giving_up_on_delivery_is_a_dropped_promise(tmp_path: Path) -> None:
    """#2740: ``failed`` had no reader, so the wake vanished without a trace."""
    registry = ExternalWaitRegistry(default_registry_path(tmp_path))
    wait_id = _register(registry)
    registry.finish(wait_id, TERMINAL_SUCCESS, now=1_100.0)
    for _ in range(10):
        registry.mark_wake(wait_id, delivered=False, now=1_100.0)

    wake = registry.get(wait_id)["wake"]
    assert (wake["state"], wake["attempts"], wake["resumed"], wake["skip_reason"]) == (
        "failed", 10, False, "notify_failed",
    )
    assert "next_attempt_epoch" not in wake
    assert registry.due_wakes(now=10**10) == []
    assert [rec["wait_id"] for rec in registry.dropped_promises()] == [wait_id]
    assert registry.acknowledge(wait_id, note="checked the PR by hand") == ACK_ACKED
    assert registry.dropped_promises() == []


def test_giving_up_keeps_the_reason_the_wake_already_carried(tmp_path: Path) -> None:
    registry = ExternalWaitRegistry(default_registry_path(tmp_path))
    wait_id = _register(registry)
    registry.finish(wait_id, TERMINAL_SUCCESS, now=1_100.0)
    for _ in range(10):
        registry.mark_wake(wait_id, delivered=False, resumed=False, skip_reason="session_moved", now=1_100.0)
    assert registry.get(wait_id)["wake"]["skip_reason"] == "session_moved"


def test_a_restart_makes_an_owed_wake_due_at_once(tmp_path: Path) -> None:
    registry = ExternalWaitRegistry(default_registry_path(tmp_path))
    wait_id = _register(registry)
    registry.finish(wait_id, TERMINAL_SUCCESS, now=1_100.0)
    for _ in range(8):
        registry.mark_wake(wait_id, delivered=False, now=1_100.0)
    assert registry.due_wakes(now=1_200.0) == []  # sitting out a 640 s delay

    registry.reconcile_on_start(now=1_200.0)
    assert [rec["wait_id"] for rec in registry.due_wakes(now=1_200.0)] == [wait_id]
    assert registry.get(wait_id)["wake"]["attempts"] == 8  # the budget is not refilled


def test_due_filters_monitoring_records_by_schedule(tmp_path: Path) -> None:
    registry = ExternalWaitRegistry(default_registry_path(tmp_path))
    ready = _register(registry)
    later = _register(registry, head_sha="fff0000")
    registry.reschedule(later, next_poll_epoch=5_000.0, poll_interval_seconds=60)

    due = registry.due(now=2_000.0)
    assert [rec["wait_id"] for rec in due] == [ready]

    registry.finish(ready, TERMINAL_SUCCESS, now=2_100.0)
    assert registry.due(now=9_999.0)[0]["wait_id"] == later


def test_cancel_is_idempotent_and_terminal(tmp_path: Path) -> None:
    registry = ExternalWaitRegistry(default_registry_path(tmp_path))
    wait_id = _register(registry)

    assert registry.cancel(wait_id, now=1_100.0) is True
    assert registry.cancel(wait_id, now=1_200.0) is False
    assert registry.get(wait_id)["state"] == TERMINAL_OWNER_CANCEL
    assert registry.finish(wait_id, TERMINAL_SUCCESS, now=1_300.0) is False


def test_reconcile_on_start_rearms_monitoring_and_keeps_wake_journal(
    tmp_path: Path,
) -> None:
    registry = ExternalWaitRegistry(default_registry_path(tmp_path))
    monitoring = _register(registry)
    finished = _register(registry, head_sha="0badf00d")
    registry.reschedule(monitoring, next_poll_epoch=99_999.0, poll_interval_seconds=90)
    registry.finish(finished, TERMINAL_SUCCESS, now=1_100.0)

    rearmed = registry.reconcile_on_start(now=2_000.0)

    assert rearmed == 1
    assert registry.get(monitoring)["next_poll_epoch"] == 2_000.0
    assert [rec["wait_id"] for rec in registry.pending_wakes()] == [finished]


def test_terminal_records_prune_after_retention(tmp_path: Path) -> None:
    registry = ExternalWaitRegistry(default_registry_path(tmp_path))
    wait_id = _register(registry)
    registry.finish(wait_id, TERMINAL_SUCCESS, now=1_100.0)
    registry.mark_wake(wait_id, delivered=True)

    _register(registry, head_sha="1234567", now=1_100.0 + 90_000.0)

    remaining = {rec["wait_id"] for rec in registry.records()}
    assert wait_id not in remaining


def test_corrupt_primary_recovers_from_backup(tmp_path: Path) -> None:
    path = default_registry_path(tmp_path)
    registry = ExternalWaitRegistry(path)
    wait_id = _register(registry)
    # A second durable write preserves the post-register state in .bak.
    registry.reschedule(wait_id, next_poll_epoch=2_000.0, poll_interval_seconds=60)

    path.write_text("{ not json", encoding="utf-8")

    recovered = ExternalWaitRegistry(path)
    assert recovered.get(wait_id) is not None


def test_active_route_single_fresh_entry_resolves(tmp_path: Path) -> None:
    publish_active_turn(tmp_path, user_id=7, chat_id=70, session_id="sess-1", now=1_000.0)

    route = resolve_active_route(tmp_path, now=1_100.0)

    assert route is not None
    assert route["user_id"] == 7 and route["chat_id"] == 70
    assert route["session_id"] == "sess-1"


def test_active_route_is_fail_closed_when_ambiguous_or_stale(tmp_path: Path) -> None:
    publish_active_turn(tmp_path, user_id=7, chat_id=70, session_id="a", now=1_000.0)
    publish_active_turn(tmp_path, user_id=8, chat_id=80, session_id="b", now=1_000.0)
    assert resolve_active_route(tmp_path, now=1_100.0) is None

    clear_active_turn(tmp_path, user_id=8, chat_id=80, session_id="b")
    assert resolve_active_route(tmp_path, now=1_100.0) is not None

    assert resolve_active_route(tmp_path, now=1_100.0 + 7 * 3600) is None


def test_clear_active_turn_only_removes_the_matching_session(tmp_path: Path) -> None:
    publish_active_turn(tmp_path, user_id=7, chat_id=70, session_id="old", now=1_000.0)
    publish_active_turn(tmp_path, user_id=7, chat_id=70, session_id="new", now=2_000.0)

    clear_active_turn(tmp_path, user_id=7, chat_id=70, session_id="old")

    route = resolve_active_route(tmp_path, now=2_100.0)
    assert route is not None and route["session_id"] == "new"


def test_active_turns_file_is_owner_only(tmp_path: Path) -> None:
    import stat

    publish_active_turn(tmp_path, user_id=7, chat_id=70, session_id="s", now=1_000.0)
    mode = stat.S_IMODE(default_active_turns_path(tmp_path).stat().st_mode)
    assert mode & 0o022 == 0


# --- provider-neutral turn wiring: publish inside, clear on exit --------------

from collections.abc import AsyncIterator  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from telegram_bot.core.agent_runtime import (  # noqa: E402
    AgentEvent,
    ApprovalHandler,
    CompletionEvent,
    SessionRequest,
    TextDeltaEvent,
    deny_approval,
)
from telegram_bot.core.project_chat import ProjectChatHandler  # noqa: E402


class _FakeSession:
    def __init__(self, session_id: str, home: Path) -> None:
        self.session_id = session_id
        self._home = home
        self.route_during_turn = None

    def send_turn(
        self,
        message: str,
        *,
        approval_handler: ApprovalHandler = deny_approval,
    ) -> AsyncIterator[AgentEvent]:
        async def stream() -> AsyncIterator[AgentEvent]:
            self.route_during_turn = resolve_active_route(self._home)
            yield TextDeltaEvent("ok")
            yield CompletionEvent("end_turn")

        return stream()

    async def interrupt(self) -> None:
        return None


class _BlockingRouteSession(_FakeSession):
    def __init__(self, session_id: str, home: Path) -> None:
        super().__init__(session_id, home)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    def send_turn(
        self,
        message: str,
        *,
        approval_handler: ApprovalHandler = deny_approval,
    ) -> AsyncIterator[AgentEvent]:
        async def stream() -> AsyncIterator[AgentEvent]:
            self.route_during_turn = resolve_active_route(self._home)
            self.started.set()
            await self.release.wait()
            yield TextDeltaEvent("ok")
            yield CompletionEvent("end_turn")

        return stream()


class _FakeRuntime:
    supports_session_browsing = False

    def __init__(self, session: _FakeSession) -> None:
        self.session = session

    async def start_or_resume(self, request: SessionRequest) -> _FakeSession:
        return self.session

    async def close(self) -> None:
        return None

    async def recycle(self) -> bool:
        return True


@pytest.mark.anyio
async def test_turn_publishes_route_and_clears_it_on_exit(tmp_path: Path) -> None:
    home = tmp_path / ".telegram_bot" / "external-wait"
    session = _FakeSession("sess-1", home)
    settings = SimpleNamespace(
        agent_provider="claude",
        project_root=tmp_path,
        execution_profile="strict-project",
        bash_policy="disabled",
        allowed_user_ids=[7],
        require_allowlist=True,
        claude_cli_path=None,
        claude_settings_path=tmp_path / "claude" / "settings.json",
        enable_streaming=False,
        enable_partial_streaming=False,
        bot_data_dir=None,
        task_ledger_path=None,
        session_guard_enabled=False,
    )
    handler = ProjectChatHandler(settings=settings, agent_runtime=_FakeRuntime(session))
    handler._task_ledger_cache = False

    response = await handler.process_message("hello", 7, 70)

    assert response.success is True
    # Inside the turn the CLI would bind exactly this conversation/session.
    assert session.route_during_turn is not None
    assert session.route_during_turn["user_id"] == 7
    assert session.route_during_turn["chat_id"] == 70
    assert session.route_during_turn["session_id"] == "sess-1"
    # After the turn the route is gone (fail-closed for late registrations).
    assert resolve_active_route(home) is None


@pytest.mark.anyio
async def test_external_wait_route_is_independent_of_approval_generation(
    tmp_path: Path,
) -> None:
    """#804: external-wait publication and approval leases are distinct contracts."""

    home = tmp_path / ".telegram_bot" / "external-wait"
    session = _BlockingRouteSession("sess-1", home)
    settings = SimpleNamespace(
        agent_provider="claude",
        project_root=tmp_path,
        execution_profile="strict-project",
        bash_policy="disabled",
        allowed_user_ids=[7],
        require_allowlist=True,
        claude_cli_path=None,
        claude_settings_path=tmp_path / "claude" / "settings.json",
        enable_streaming=False,
        enable_partial_streaming=False,
        bot_data_dir=None,
        task_ledger_path=None,
        session_guard_enabled=False,
    )
    handler = ProjectChatHandler(settings=settings, agent_runtime=_FakeRuntime(session))
    handler._task_ledger_cache = False

    turn = asyncio.create_task(handler.process_message("hello", 7, 70))
    await asyncio.wait_for(session.started.wait(), timeout=2.0)
    assert handler.is_agent_approval_active(7, 70, 1)
    assert resolve_active_route(home) is not None

    # Approval revocation (/stop, /new, provider switch, or terminal teardown)
    # does not silently rewrite external-wait's file-backed route contract.
    handler.invalidate_agent_approvals(7, 70)
    assert not handler.is_agent_approval_active(7, 70, 1)
    assert resolve_active_route(home) is not None

    session.release.set()
    response = await asyncio.wait_for(turn, timeout=2.0)
    assert response.success is True
    assert resolve_active_route(home) is None


@pytest.mark.anyio
async def test_turn_route_publish_and_clear_run_off_the_event_loop_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1479: both route writes are fsync-backed, so they run in a worker thread."""
    import threading

    from telegram_bot.core import project_chat_process

    home = tmp_path / ".telegram_bot" / "external-wait"
    session = _FakeSession("sess-1", home)
    settings = SimpleNamespace(
        agent_provider="claude",
        project_root=tmp_path,
        execution_profile="strict-project",
        bash_policy="disabled",
        allowed_user_ids=[7],
        require_allowlist=True,
        claude_cli_path=None,
        claude_settings_path=tmp_path / "claude" / "settings.json",
        enable_streaming=False,
        enable_partial_streaming=False,
        bot_data_dir=None,
        task_ledger_path=None,
        session_guard_enabled=False,
    )
    handler = ProjectChatHandler(settings=settings, agent_runtime=_FakeRuntime(session))
    handler._task_ledger_cache = False

    loop_thread = threading.get_ident()
    observed: dict[str, tuple[bool, bool]] = {}
    process_globals = ProjectChatHandler._process_agent_message.__globals__

    def _record(name: str, original):
        def wrapper(*args, **kwargs):
            observed[name] = (
                threading.get_ident() != loop_thread,
                handler._session_guard_lock.locked(),
            )
            return original(*args, **kwargs)

        return wrapper

    monkeypatch.setitem(
        process_globals,
        "publish_active_turn",
        _record("publish", project_chat_process.publish_active_turn),
    )
    monkeypatch.setitem(
        process_globals,
        "clear_active_turn",
        _record("clear", project_chat_process.clear_active_turn),
    )

    response = await handler.process_message("hello", 7, 70)

    assert response.success is True
    assert session.route_during_turn is not None
    assert session.route_during_turn["session_id"] == "sess-1"
    assert resolve_active_route(home) is None
    # (off the loop thread, session guard lock not held) for both writes.
    assert observed == {"publish": (True, False), "clear": (True, False)}


@pytest.mark.anyio
async def test_offloaded_write_cancellation_waits_for_the_write_to_land() -> None:
    """#1479: a cancel mid-write is re-raised only after the thread finished."""
    import threading

    from telegram_bot.core.project_chat_process import _await_offloaded_write

    entered = threading.Event()
    release = threading.Event()
    finished: list[bool] = []

    def blocking_write() -> None:
        entered.set()
        release.wait(timeout=5)
        finished.append(True)

    task = asyncio.create_task(_await_offloaded_write(blocking_write))
    await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    await asyncio.sleep(0.02)
    assert not task.done()  # cancellation is deferred until the write lands
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished == [True]


def test_mark_delivery_failed_stamps_reason_and_ignores_unknown_wait(
    tmp_path: Path,
) -> None:
    """Delivery-failure journal (#1109): durable reason on the wait record."""
    registry = ExternalWaitRegistry(default_registry_path(tmp_path))
    assert registry.mark_delivery_failed("missing", "BadRequest") is False

    wait_id = _register(registry)
    assert registry.mark_delivery_failed(wait_id, "BadRequest") is True

    stored = registry._read()[wait_id]
    assert stored["delivery_failed"]["reason"] == "BadRequest"
    assert stored["delivery_failed"]["at"]
    # The monitoring contract is untouched: the stamp is an audit side-record.
    assert stored["state"] == "monitoring"
    assert stored["wake"] is None


def test_owner_scoped_clear_keeps_a_route_another_turn_republished(tmp_path: Path) -> None:
    # #2122: an autonomous continuation and the next user turn share the
    # session id; the autonomous window's end must not erase the user turn's
    # freshly published route (and vice versa only for its own stamp).
    publish_active_turn(
        tmp_path, user_id=7, chat_id=70, session_id="s", now=1_000.0, owner="autonomous"
    )
    publish_active_turn(
        tmp_path, user_id=7, chat_id=70, session_id="s", now=1_010.0, owner="turn:4"
    )

    clear_active_turn(tmp_path, user_id=7, chat_id=70, session_id="s", owner="autonomous")
    route = resolve_active_route(tmp_path, now=1_020.0)
    assert route is not None and route["owner"] == "turn:4"

    clear_active_turn(tmp_path, user_id=7, chat_id=70, session_id="s", owner="turn:4")
    assert resolve_active_route(tmp_path, now=1_020.0) is None


def test_owner_less_clear_and_entries_keep_legacy_behaviour(tmp_path: Path) -> None:
    publish_active_turn(tmp_path, user_id=7, chat_id=70, session_id="s", now=1_000.0)
    clear_active_turn(tmp_path, user_id=7, chat_id=70, session_id="s", owner="turn:1")
    assert resolve_active_route(tmp_path, now=1_010.0) is None

    publish_active_turn(
        tmp_path, user_id=7, chat_id=70, session_id="s", now=1_000.0, owner="turn:2"
    )
    clear_active_turn(tmp_path, user_id=7, chat_id=70, session_id="s")
    assert resolve_active_route(tmp_path, now=1_010.0) is None


def test_describe_route_unavailable_separates_none_from_ambiguous(tmp_path: Path) -> None:
    from telegram_bot.core.external_wait import describe_route_unavailable

    empty = describe_route_unavailable(tmp_path, now=1_000.0)
    assert empty == {
        "fresh_routes": 0,
        "reason": "none",
        "routes_path": str(default_active_turns_path(tmp_path)),
    }

    publish_active_turn(tmp_path, user_id=7, chat_id=70, session_id="a", now=1_000.0)
    publish_active_turn(tmp_path, user_id=8, chat_id=80, session_id="b", now=1_000.0)
    both = describe_route_unavailable(tmp_path, now=1_100.0)
    assert both["fresh_routes"] == 2 and both["reason"] == "ambiguous"
    # Body-free: counts and the path only, never conversation ids.
    assert "70" not in json.dumps({k: v for k, v in both.items() if k != "routes_path"})


def test_no_resume_is_for_github_waits_only(tmp_path: Path) -> None:
    """#3247: local tasks never resume and detached jobs have their own notify-only."""
    registry = ExternalWaitRegistry(default_registry_path(tmp_path))
    with pytest.raises(ExternalWaitValidationError):
        registry.register(
            repo="",
            pr_number=None,
            head_sha="",
            user_id=7,
            chat_id=70,
            session_id="s",
            summary="",
            timeout_seconds=600,
            poll_interval_seconds=30,
            source=SOURCE_LOCAL_TASK,
            task_id="b6gw3sysl",
            no_resume=True,
        )
    assert registry.records() == []
