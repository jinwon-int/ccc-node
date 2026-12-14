"""Room frontends' background services (#1825, the part #1998 left open).

Covers the rapid-crash budget, task-ledger reconciliation, the turn-stall
probe and webhook-nudge builders, and that ``serve()`` actually launches the
health-alert probe, the session resource guard, the skill-candidate
collector, the stall probe, the nudge listener and the orphan reaper. These
were Matrix-native services; they live in ``core.frontend.lifecycle`` and the
room bot core now, so the tests drive the neutral ``FakeRoomBot`` (#3138 PR 5).
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

# #3138 PR 2: the bot core looks the patched names up in core.frontend.room_bot.
from telegram_bot.core.frontend import room_bot
from telegram_bot.core.frontend import lifecycle as frontend_lifecycle
from telegram_bot.core.frontend import lifecycle as ml
from telegram_bot.core.task_ledger import INTERRUPTED, TaskLedger, default_task_ledger_path
from room_frontend_fakes import (
    DM_ROOM,
    FakeProjectChat,
    FakeRoomBot,
    FakeSessionManager,
    FakeTransport,
    OWNER,
    _settings,
    install_room_config,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def room_config(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The owner's DM only (the shared fixture also has a family room)."""

    config = {
        "owner": OWNER,
        "rooms": [DM_ROOM],
        "family_rooms": [],
        "family_users": [OWNER],
        "loaded_from": [],
    }
    return install_room_config(monkeypatch, config)


def _bot(tmp_path: Path, **overrides: Any) -> tuple[FakeRoomBot, FakeProjectChat]:
    settings = _settings(tmp_path, **overrides)
    chat = FakeProjectChat()
    manager = FakeSessionManager(provider=settings.agent_provider)
    bot = FakeRoomBot(settings, project_chat=chat, session_manager=manager)
    return bot, chat


class Clock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


# The Matrix frontend's alert naming (#3138 PR 6): the pure alert builders take
# the channel and label from the caller; the codes below stay Matrix's.
MATRIX = {"channel": "matrix", "label": "Matrix"}
# What FakeRoomBot (the neutral core's defaults) spools.
ROOM_ALERT_CODE, ROOM_RECOVERED_ALERT_CODE = ml.crash_loop_alert_codes(FakeRoomBot.channel_name)


# --- rapid-crash budget -----------------------------------------------------------


def _budget(tmp_path: Path, clock: Clock, **kwargs: Any) -> ml.CrashBudget:
    params = dict(window_seconds=60, max_rapid=3, base_delay_seconds=3, max_delay_seconds=10)
    params.update(kwargs)
    return ml.CrashBudget(tmp_path / ml.CRASH_BUDGET_FILENAME, clock=clock, **params)


def test_first_start_and_clean_restarts_are_never_delayed(tmp_path: Path) -> None:
    clock = Clock()
    budget = _budget(tmp_path, clock)
    first = budget.begin()
    assert (first.streak, first.delay_seconds, first.alert) == (0, 0.0, False)
    budget.mark_clean()
    clock.now += 5
    again = budget.begin()
    assert (again.streak, again.delay_seconds, again.alert) == (0, 0.0, False)


def test_rapid_unclean_exits_back_off_exponentially_and_alert_once(tmp_path: Path) -> None:
    clock = Clock()
    budget = _budget(tmp_path, clock)
    budget.begin()
    decisions = []
    for _ in range(5):
        budget.record_error(RuntimeError("secret body must not persist"))
        clock.now += 6  # systemd RestartSec=5 plus start-up
        decisions.append(budget.begin())
    assert [d.streak for d in decisions] == [1, 2, 3, 4, 5]
    assert [d.delay_seconds for d in decisions] == [3.0, 6.0, 10.0, 10.0, 10.0]
    assert [d.alert for d in decisions] == [False, False, True, False, False]
    assert decisions[-1].last_error == "RuntimeError"
    raw = (tmp_path / ml.CRASH_BUDGET_FILENAME).read_text(encoding="utf-8")
    assert "secret body" not in raw, "only the exception class name is persisted"
    mode = stat.S_IMODE(os.stat(tmp_path / ml.CRASH_BUDGET_FILENAME).st_mode)
    assert mode == 0o600


def test_a_crash_after_a_long_healthy_run_is_not_rapid(tmp_path: Path) -> None:
    clock = Clock()
    budget = _budget(tmp_path, clock)
    budget.begin()
    clock.now += 6
    assert budget.begin().streak == 1
    clock.now += 3600  # the run that followed lived for an hour, then died
    decision = budget.begin()
    assert (decision.streak, decision.delay_seconds) == (0, 0.0)


def test_an_orderly_stop_ends_the_streak_and_rearms_the_alert(tmp_path: Path) -> None:
    clock = Clock()
    budget = _budget(tmp_path, clock, max_rapid=2)
    budget.begin()
    for _ in range(2):
        clock.now += 6
        last = budget.begin()
    assert last.alert is True
    budget.mark_clean()
    clock.now += 6
    budget.begin()
    for _ in range(2):
        clock.now += 6
        last = budget.begin()
    assert last.alert is True, "a new streak alerts again"


@pytest.mark.parametrize("uptime", [0.5, 10.0, 28.0, 35.0, 50.0])
def test_a_steady_crash_loop_keeps_its_streak_through_the_backoff(tmp_path: Path, uptime: float) -> None:
    """The applied delay must not count toward the rapid window (review of #1825).

    Stamping the pre-sleep time let a loop at a 24-30 s delay read as
    non-rapid: the streak reset itself and the alert never fired, or fired
    once per mini-cycle.
    """

    clock = Clock()
    budget = _budget(tmp_path, clock, max_rapid=5, base_delay_seconds=3, max_delay_seconds=30)
    decisions = []
    for _ in range(20):
        decision = budget.begin()
        decisions.append(decision)
        budget.record_error(RuntimeError())
        clock.now += decision.delay_seconds + uptime + 5  # back-off, run, RestartSec
    streaks = [d.streak for d in decisions]
    assert streaks == list(range(20)), streaks
    # One first alert; the longer loops also cross the 10-min reminder (#2086).
    assert sum(d.alert and d.stage == 0 for d in decisions) == 1
    reminders = [d for d in decisions if d.alert and d.stage > 0]
    assert [d.stage for d in reminders] == ([1] if decisions[-1].elapsed_seconds >= 600 else [])
    assert max(d.delay_seconds for d in decisions) == 30.0


def test_a_lasting_crash_loop_is_reannounced_in_stages(tmp_path: Path) -> None:
    """#2086: 10 min, 1 h, then every 6 h after the first crashing run started."""

    clock = Clock()
    budget = _budget(tmp_path, clock, max_rapid=3, max_delay_seconds=30)
    budget.begin()
    streak_began = clock.now
    fired: list[tuple[int, int]] = []
    while clock.now - streak_began < 8 * 3600:
        budget.record_error(OSError("Temporary failure in name resolution"))
        clock.now += 40  # within the 60 s rapid window
        decision = budget.begin()
        if decision.alert:
            fired.append((decision.stage, int(decision.elapsed_seconds)))
    assert [stage for stage, _ in fired] == [0, 1, 2, 3]
    assert [elapsed for _, elapsed in fired[1:]] == [600, 3600, 25200]
    assert decision.last_cause == ("dns", "OSError")
    raw = (tmp_path / ml.CRASH_BUDGET_FILENAME).read_text(encoding="utf-8")
    assert "name resolution" not in raw, "only kind and class names are persisted"
    reminder = ml.CrashDecision(
        streak=700, delay_seconds=30, alert=True, last_error="ExceptionGroup",
        stage=3, elapsed_seconds=25200.0, last_cause=("dns", "ClientConnectorDNSError"),
    )
    alert = ml.crash_loop_alert(reminder, **MATRIX)
    assert alert.stage == 3 and alert.dedup_key().endswith(":stage3")
    assert "still crash-looping: 700 rapid unclean exits over 25200s" in alert.message
    assert "(reminder 3)" in alert.message
    assert "Cause: dns (ClientConnectorDNSError)." in alert.message


def test_an_orderly_stop_resets_the_reminder_stage(tmp_path: Path) -> None:
    clock = Clock()
    budget = _budget(tmp_path, clock, max_rapid=2)
    budget.begin()
    stages = []
    for _ in range(20):  # 20 × 40 s crosses the 10-min reminder
        clock.now += 40
        decision = budget.begin()
        if decision.alert:
            stages.append(decision.stage)
    assert stages == [0, 1]
    budget.mark_clean()
    clock.now += 40
    budget.begin()
    for _ in range(2):
        clock.now += 40
        decision = budget.begin()
    assert (decision.alert, decision.stage) == (True, 0), "a new streak starts at stage 0"


def test_a_corrupt_record_is_treated_as_a_first_start(tmp_path: Path) -> None:
    (tmp_path / ml.CRASH_BUDGET_FILENAME).write_text("{not json", encoding="utf-8")
    decision = _budget(tmp_path, Clock()).begin()
    assert (decision.streak, decision.delay_seconds, decision.alert) == (0, 0.0, False)


def test_crash_loop_alert_is_numbers_and_class_names_only() -> None:
    alert = ml.crash_loop_alert(ml.CrashDecision(streak=5, delay_seconds=30, alert=True, last_error="SafetyStop"), **MATRIX)
    assert alert.code == ml.CRASH_LOOP_ALERT_CODE
    assert "5 times" in alert.message and "SafetyStop" in alert.message and "30s" in alert.message
    assert "Cause:" not in alert.message, "no classification recorded, none shown"
    assert alert.dedup_key() == f"health-alert:{ml.CRASH_LOOP_ALERT_CODE}"
    other = ml.crash_loop_alert(
        ml.CrashDecision(streak=5, delay_seconds=30, alert=True, last_error="SafetyStop", last_cause=("other", "SafetyStop")),
        **MATRIX,
    )
    assert "Cause:" not in other.message, "'other' repeats the class name"
    dns = ml.crash_loop_alert(
        ml.CrashDecision(streak=5, delay_seconds=30, alert=True, last_error="ExceptionGroup", last_cause=("dns", "ClientConnectorDNSError")),
        **MATRIX,
    )
    assert "Cause: dns (ClientConnectorDNSError)." in dns.message


@pytest.mark.anyio
async def test_crash_backoff_sleeps_and_spools_one_alert(
    tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = tmp_path / "spool"
    bot, _chat = _bot(tmp_path, push_enabled=True, push_spool_dir=spool)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    decision = ml.CrashDecision(streak=5, delay_seconds=30.0, alert=True, last_error="RuntimeError")
    monkeypatch.setattr(room_bot.asyncio, "sleep", fake_sleep)
    await bot._crash_backoff(decision)
    assert slept == [30.0]
    records = [json.loads(p.read_text(encoding="utf-8")) for p in spool.glob("*.json")]
    assert len(records) == 1
    assert records[0]["dedup"] == f"health-alert:{ROOM_ALERT_CODE}"


@pytest.mark.anyio
async def test_crash_backoff_does_not_spool_without_the_push_opt_in(
    tmp_path: Path, room_config: dict[str, Any]
) -> None:
    spool = tmp_path / "spool"
    bot, _chat = _bot(tmp_path, push_enabled=False, push_spool_dir=spool)
    decision = ml.CrashDecision(streak=5, delay_seconds=0.0, alert=True, last_error=None)
    await bot._crash_backoff(decision)
    assert not spool.exists() or not list(spool.glob("*.json"))


def test_run_marks_an_orderly_serve_clean_and_a_crash_unclean(
    tmp_path: Path, room_config: dict[str, Any]
) -> None:
    bot, _chat = _bot(tmp_path)
    bot._transport_factory = lambda config, runner: FakeTransport(config, runner)
    bot.run()
    record = json.loads((tmp_path / "data" / ml.CRASH_BUDGET_FILENAME).read_text(encoding="utf-8"))
    assert record["running"] is False and record["streak"] == 0

    crashed, _chat = _bot(tmp_path)
    crashed._transport_factory = lambda config, runner: FakeTransport(config, runner, fail_run=True)
    with pytest.raises(RuntimeError, match="sync loop died"):
        crashed.run()
    record = json.loads((tmp_path / "data" / ml.CRASH_BUDGET_FILENAME).read_text(encoding="utf-8"))
    assert record["running"] is True, "an unclean exit leaves the run marked running"
    assert record["last_error"] == "RuntimeError"


def test_run_counts_a_start_up_check_failure_as_unclean(
    tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import telegram_bot.core.bot_shared as bot_shared

    def refuse(settings: Any) -> None:
        raise SystemExit("allowlist required")

    monkeypatch.setattr(bot_shared, "enforce_access_control", refuse)
    bot, _chat = _bot(tmp_path)
    with pytest.raises(SystemExit):
        bot.run()
    record = json.loads((tmp_path / "data" / ml.CRASH_BUDGET_FILENAME).read_text(encoding="utf-8"))
    assert record["running"] is True and record["last_error"] == "SystemExit"


# --- crash-loop recovery notice ----------------------------------------------------


def _alerted_streak(budget: ml.CrashBudget, clock: Clock, crashes: int = 3) -> ml.CrashDecision:
    """Run ``crashes`` rapid unclean exits; return the decision of the last start."""

    decision = budget.begin()
    for _ in range(crashes):
        budget.record_error(RuntimeError("secret body must not persist"))
        clock.now += 6 + decision.delay_seconds
        decision = budget.begin()
    return decision


def test_a_run_that_outlives_the_window_announces_the_recovery_once(tmp_path: Path) -> None:
    clock = Clock()
    budget = _budget(tmp_path, clock)
    streak_began = clock.now
    last = _alerted_streak(budget, clock)
    assert last.alert is True and last.streak == 3
    stable_started = clock.now + last.delay_seconds
    clock.now = stable_started + 60  # the run has served for the whole window
    recovery = budget.mark_stable()
    assert recovery == ml.CrashRecovery(
        streak=3, outage_seconds=stable_started - streak_began, last_error="RuntimeError"
    )
    assert budget.mark_stable() is None, "exactly once per streak"
    clock.now += 3600  # that run later dies after a long healthy life
    after = budget.begin()
    assert (after.streak, after.alert, after.recovered) == (0, False, None)


def test_a_streak_that_never_alerted_ends_without_a_recovery_notice(tmp_path: Path) -> None:
    clock = Clock()
    budget = _budget(tmp_path, clock)
    last = _alerted_streak(budget, clock, crashes=2)  # max_rapid=3: never alerted
    assert last.streak == 2 and last.alert is False
    clock.now += 600
    assert budget.mark_stable() is None
    clock.now += 3600
    assert budget.begin().recovered is None


def test_the_next_start_announces_a_recovery_the_stability_timer_missed(tmp_path: Path) -> None:
    clock = Clock()
    budget = _budget(tmp_path, clock)
    streak_began = clock.now
    last = _alerted_streak(budget, clock)
    stable_started = clock.now + last.delay_seconds
    budget.record_error(ValueError("later failure"))  # the long run's own exit
    clock.now = stable_started + 900  # outlived the window, never marked stable
    decision = budget.begin()
    assert decision.streak == 0 and decision.alert is False
    assert decision.recovered == ml.CrashRecovery(
        streak=3, outage_seconds=stable_started - streak_began, last_error="RuntimeError"
    ), "the streak's last exit, not the stable run's own"
    assert budget.mark_stable() is None
    clock.now += 900
    assert budget.begin().recovered is None, "exactly once per streak"


def test_an_orderly_stop_defers_the_recovery_to_the_next_stable_run(tmp_path: Path) -> None:
    """Stopping a crash-looping unit is not recovering it."""

    clock = Clock()
    budget = _budget(tmp_path, clock)
    _alerted_streak(budget, clock)
    budget.mark_clean()
    clock.now += 6
    restarted = budget.begin()
    assert (restarted.streak, restarted.alert, restarted.recovered) == (0, False, None)
    # One more rapid crash below the strike count keeps the old streak owed.
    budget.record_error(OSError())
    clock.now += 6
    assert budget.begin().streak == 1
    clock.now += 60
    recovery = budget.mark_stable()
    assert recovery is not None and recovery.streak == 3
    assert budget.mark_stable() is None


def test_a_new_alerted_streak_after_an_orderly_stop_sends_one_recovery(tmp_path: Path) -> None:
    clock = Clock()
    budget = _budget(tmp_path, clock)
    _alerted_streak(budget, clock)
    budget.mark_clean()
    clock.now += 6
    second = _alerted_streak(budget, clock, crashes=4)
    assert second.streak == 4
    clock.now += second.delay_seconds + 60
    recovery = budget.mark_stable()
    assert recovery is not None and recovery.streak == 4, "the latest alerted streak is reported"
    assert budget.mark_stable() is None


def test_a_record_from_the_previous_version_is_still_owed_its_recovery(tmp_path: Path) -> None:
    """Records written before ``unrecovered`` existed keep their meaning."""

    path = tmp_path / ml.CRASH_BUDGET_FILENAME
    legacy = {
        "v": 1, "running": True, "started_at": 1_000.0, "streak": 5, "alerted": True,
        "alert_stage": 0, "streak_started_at": 700.0, "last_error": "ExceptionGroup",
        "last_cause": ["dns", "ClientConnectorDNSError"],
    }
    path.write_text(json.dumps(legacy), encoding="utf-8")
    clock = Clock(1_000.0 + 20)
    rapid = _budget(tmp_path, clock).begin()
    assert (rapid.streak, rapid.alert, rapid.recovered) == (6, False, None), "no second first-alert"

    path.write_text(json.dumps(legacy), encoding="utf-8")
    clock.now = 1_000.0 + 3600
    decision = _budget(tmp_path, clock).begin()
    assert decision.recovered == ml.CrashRecovery(streak=5, outage_seconds=300.0, last_error="ExceptionGroup")

    clean = {"v": 1, "running": False, "started_at": 1_000.0, "streak": 0, "alerted": False, "last_error": None}
    path.write_text(json.dumps(clean), encoding="utf-8")
    budget = _budget(tmp_path, clock)
    assert budget.begin().recovered is None
    clock.now += 60
    assert budget.mark_stable() is None


def test_a_record_without_a_streak_start_reports_no_duration(tmp_path: Path) -> None:
    path = tmp_path / ml.CRASH_BUDGET_FILENAME
    path.write_text(
        json.dumps({"v": 1, "running": True, "started_at": 1_000.0, "streak": 4, "alerted": True, "last_error": None}),
        encoding="utf-8",
    )
    decision = _budget(tmp_path, Clock(5_000.0)).begin()
    assert decision.recovered == ml.CrashRecovery(streak=4, outage_seconds=None, last_error=None)
    alert = ml.crash_loop_recovered_alert(decision.recovered, **MATRIX)
    assert " over " not in alert.message and "last exit" not in alert.message


def test_crash_loop_recovered_alert_is_numbers_and_class_names_only(tmp_path: Path) -> None:
    clock = Clock()
    budget = _budget(tmp_path, clock)
    _alerted_streak(budget, clock)
    clock.now += 600
    recovery = budget.mark_stable()
    assert recovery is not None
    alert = ml.crash_loop_recovered_alert(recovery, **MATRIX)
    assert alert.code == ml.CRASH_LOOP_RECOVERED_ALERT_CODE == "matrix_crash_loop_recovered"
    assert alert.stage == 0
    assert alert.dedup_key() == f"health-alert:{ml.CRASH_LOOP_RECOVERED_ALERT_CODE}"
    assert alert.dedup_key() != ml.crash_loop_alert(
        ml.CrashDecision(streak=3, delay_seconds=10, alert=True, last_error=None), **MATRIX
    ).dedup_key(), "a recovery never collapses into (or suppresses) a crash-loop alert"
    assert "3 rapid unclean exits" in alert.message and "RuntimeError" in alert.message
    assert f"over {int(recovery.outage_seconds or 0)}s" in alert.message
    assert "secret body" not in alert.message
    raw = (tmp_path / ml.CRASH_BUDGET_FILENAME).read_text(encoding="utf-8")
    assert "secret body" not in raw


@pytest.mark.anyio
async def test_crash_backoff_spools_a_recovery_the_previous_run_earned(
    tmp_path: Path, room_config: dict[str, Any]
) -> None:
    spool = tmp_path / "spool"
    bot, _chat = _bot(tmp_path, push_enabled=True, push_spool_dir=spool)
    recovery = ml.CrashRecovery(streak=5, outage_seconds=120.0, last_error="RuntimeError")
    await bot._crash_backoff(
        ml.CrashDecision(streak=0, delay_seconds=0.0, alert=False, last_error=None, recovered=recovery)
    )
    records = [json.loads(p.read_text(encoding="utf-8")) for p in spool.glob("*.json")]
    assert [r["dedup"] for r in records] == [f"health-alert:{ROOM_RECOVERED_ALERT_CODE}"]
    assert "5 rapid unclean exits over 120s (last exit: RuntimeError)" in records[0]["text"]


@pytest.mark.anyio
async def test_stable_watch_spools_the_recovery_once_and_only_with_push(
    tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(room_bot.asyncio, "sleep", fake_sleep)
    clock = Clock()
    budget = _budget(tmp_path / "quiet", clock)
    _alerted_streak(budget, clock)
    quiet_spool = tmp_path / "quiet-spool"
    quiet, _chat = _bot(tmp_path, push_enabled=False, push_spool_dir=quiet_spool)
    await quiet._crash_stable_watch(budget)
    assert not quiet_spool.exists() or not list(quiet_spool.glob("*.json"))

    clock = Clock()
    budget = _budget(tmp_path, clock)
    _alerted_streak(budget, clock)
    spool = tmp_path / "spool"
    bot, _chat = _bot(tmp_path, push_enabled=True, push_spool_dir=spool)
    await bot._crash_stable_watch(budget)
    await bot._crash_stable_watch(budget)
    assert slept == [60.0] * 3, "sleeps for the budget's own rapid window"
    records = [json.loads(p.read_text(encoding="utf-8")) for p in spool.glob("*.json")]
    assert [r["dedup"] for r in records] == [f"health-alert:{ROOM_RECOVERED_ALERT_CODE}"]


def _fast_budget(data: Path, **kwargs: Any) -> ml.CrashBudget:
    params: dict[str, Any] = dict(max_rapid=1, base_delay_seconds=0, max_delay_seconds=0)
    params.update(kwargs)
    return ml.CrashBudget(data / ml.CRASH_BUDGET_FILENAME, **params)


def test_run_announces_the_recovery_once_serving_outlives_the_window(
    tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = tmp_path / "spool"
    data = tmp_path / "data"
    seed = _fast_budget(data, window_seconds=0.5)
    seed.begin()
    seed.record_error(RuntimeError())
    assert seed.begin().alert is True  # an alerted streak is in progress
    seed.record_error(RuntimeError())

    transports: list[FakeTransport] = []

    async def serve_a_while(transport: FakeTransport) -> None:
        transports.append(transport)
        await asyncio.sleep(1.0)

    bot, _chat = _bot(tmp_path, push_enabled=True, push_spool_dir=spool, push_poll_interval=0.02)
    monkeypatch.setattr(bot, "_crash_budget", lambda: _fast_budget(data, window_seconds=0.5))
    bot._transport_factory = lambda config, runner: _PolicyTransport(config, runner, script=serve_a_while)
    bot.run()
    # The run's own spool notifier delivered it to the owner room: not deduped away.
    delivered = [text for room, text in transports[0].notices if "recovered from its crash loop" in text]
    assert len(delivered) == 1 and transports[0].notices[0][0] == DM_ROOM
    assert "after 2 rapid unclean exits" in delivered[0], "sent by the serving run's watch"
    assert not list(spool.glob("*.json")), "archived to sent/"
    record = json.loads((data / ml.CRASH_BUDGET_FILENAME).read_text(encoding="utf-8"))
    assert record["running"] is False and record["unrecovered"] is None


def test_run_cancels_the_stable_watch_when_serving_ends_early(
    tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    data = tmp_path / "data"
    seed = _fast_budget(data)
    seed.begin()
    seed.record_error(RuntimeError())
    assert seed.begin().alert is True
    seed.record_error(RuntimeError())
    spool = tmp_path / "spool"
    bot, _chat = _bot(
        tmp_path, push_enabled=True, push_spool_dir=spool, push_consume_spool_dir=tmp_path / "elsewhere"
    )
    monkeypatch.setattr(bot, "_crash_budget", lambda: _fast_budget(data))
    bot._transport_factory = lambda config, runner: _PolicyTransport(config, runner, fail_run=True)
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="sync loop died"):
        bot.run()
    assert time.monotonic() - started < 30, "a 60 s watch must not hold the exit open"
    record = json.loads((data / ml.CRASH_BUDGET_FILENAME).read_text(encoding="utf-8"))
    assert record["running"] is True and record["unrecovered"]["streak"] == 2
    assert not list(spool.glob("*.json")) or all(
        json.loads(p.read_text(encoding="utf-8"))["dedup"] != f"health-alert:{ROOM_RECOVERED_ALERT_CODE}"
        for p in spool.glob("*.json")
    )


# --- task ledger --------------------------------------------------------------------


def test_reconcile_task_ledger_closes_what_the_previous_process_left(tmp_path: Path) -> None:
    data = tmp_path / "data"
    ledger = TaskLedger(default_task_ledger_path(data))
    with_bubble = ledger.create(7, 7)
    ledger.set_status_message(with_bubble, 1)
    ledger.create(7, 7)  # never got a status bubble
    settings = SimpleNamespace(bot_data_dir=data)
    assert ml.reconcile_task_ledger(settings) == 2
    assert ledger.records() == [], "interrupted records leave no terminal op behind"
    assert ledger.pending_terminal_ops() == []
    assert ml.reconcile_task_ledger(settings) == 0


def test_reconcile_task_ledger_never_touches_the_telegram_ledger(tmp_path: Path) -> None:
    """A Matrix unit without BOT_DATA_DIR or with a shared ledger path must not erase Telegram's records."""

    telegram_dir = tmp_path / ".telegram_bot"
    ledger = TaskLedger(default_task_ledger_path(telegram_dir))
    ledger.create(7, 7)
    assert ml.reconcile_task_ledger(SimpleNamespace(bot_data_dir=telegram_dir)) == 0
    shared = SimpleNamespace(bot_data_dir=tmp_path / ".ccc-matrix", task_ledger_path=default_task_ledger_path(telegram_dir))
    assert ml.reconcile_task_ledger(shared) == 0
    assert len(ledger.records()) == 1


def test_reconcile_task_ledger_without_a_data_dir_is_a_no_op() -> None:
    assert ml.reconcile_task_ledger(SimpleNamespace(bot_data_dir=None)) == 0


def test_interrupted_is_a_terminal_state_for_the_ledger() -> None:
    assert INTERRUPTED == "interrupted"


# --- turn-stall probe builder -----------------------------------------------------------


async def _notify(chat_id: int, text: str) -> bool:
    return True


async def _recover() -> None:
    return None


def test_turn_stall_probe_is_on_by_default_at_20_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1741: same default as Telegram — unset means enabled at 20 min."""
    monkeypatch.delenv("CCC_TURN_STALL_PROBE_MIN", raising=False)
    chat = SimpleNamespace(_agent_session_registry=SimpleNamespace(active_handles_snapshot=tuple))
    probe = ml.build_turn_stall_probe(chat, notifier=_notify, recover=_recover)
    assert probe is not None
    assert probe._stall_seconds == 20 * 60.0


@pytest.mark.parametrize("value", ["0", "-5"])
def test_turn_stall_probe_explicit_zero_opts_out(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("CCC_TURN_STALL_PROBE_MIN", value)
    chat = SimpleNamespace(_agent_session_registry=SimpleNamespace(active_handles_snapshot=tuple))
    assert ml.build_turn_stall_probe(chat, notifier=_notify, recover=_recover) is None


def test_turn_stall_probe_builds_when_enabled_and_reads_registry_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CCC_TURN_STALL_PROBE_MIN", "15")
    handle = SimpleNamespace(token=SimpleNamespace(key=(3, 4)), session=SimpleNamespace(id="thread-1"))
    short = SimpleNamespace(token=SimpleNamespace(key=(9,)), session=None)
    chat = SimpleNamespace(
        _agent_session_registry=SimpleNamespace(active_handles_snapshot=lambda: (handle, short))
    )
    probe = ml.build_turn_stall_probe(chat, notifier=_notify, recover=_recover)
    assert probe is not None
    assert probe._turns_provider() == [(3, 4, "thread-1", 0.0)]


def test_turn_stall_probe_degrades_without_a_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CCC_TURN_STALL_PROBE_MIN", "15")
    assert ml.build_turn_stall_probe(SimpleNamespace(), notifier=_notify, recover=_recover) is None


# --- webhook nudge builder ---------------------------------------------------------------

_NUDGE_ON = {"CCC_WEBHOOK_NUDGE_ENABLED": "1", "CCC_WEBHOOK_NUDGE_SECRET": "synthetic"}


def test_nudge_is_off_unless_enabled(tmp_path: Path) -> None:
    assert ml.build_webhook_nudge_server(tmp_path, environ={ml.MATRIX_NUDGE_PORT_ENV: "8792"}) is None


def test_nudge_needs_a_matrix_port_of_its_own(tmp_path: Path) -> None:
    assert ml.build_webhook_nudge_server(tmp_path, environ=dict(_NUDGE_ON)) is None
    # Same as the Telegram listener's explicit port, or its default (8791).
    same = {**_NUDGE_ON, "CCC_WEBHOOK_NUDGE_PORT": "9000", ml.MATRIX_NUDGE_PORT_ENV: "9000"}
    assert ml.build_webhook_nudge_server(tmp_path, environ=same) is None
    default = {**_NUDGE_ON, ml.MATRIX_NUDGE_PORT_ENV: "8791"}
    assert ml.build_webhook_nudge_server(tmp_path, environ=default) is None
    for bad in ("not-a-port", "0", "70000"):
        assert ml.build_webhook_nudge_server(tmp_path, environ={**_NUDGE_ON, ml.MATRIX_NUDGE_PORT_ENV: bad}) is None


def test_nudge_binds_the_matrix_port_over_this_frontends_registry(tmp_path: Path) -> None:
    env = {**_NUDGE_ON, "CCC_WEBHOOK_NUDGE_PORT": "8791", ml.MATRIX_NUDGE_PORT_ENV: "8792"}
    server = ml.build_webhook_nudge_server(tmp_path, environ=env)
    assert server is not None
    assert server._port == 8792
    assert Path(server._registry._path).parent == tmp_path / "external-wait"


def test_nudge_still_refuses_to_start_without_a_secret(tmp_path: Path) -> None:
    env = {"CCC_WEBHOOK_NUDGE_ENABLED": "1", ml.MATRIX_NUDGE_PORT_ENV: "8792"}
    assert ml.build_webhook_nudge_server(tmp_path, environ=env) is None


# --- serve() launches the services -------------------------------------------------------


def _record_loop(calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]], name: str):
    async def loop(*args: Any, **kwargs: Any) -> None:
        calls.append((name, args, kwargs))

    return loop


async def _serve_briefly(bot: FakeRoomBot) -> FakeTransport:
    holder: dict[str, FakeTransport] = {}

    async def script(transport: FakeTransport) -> None:
        holder["transport"] = transport
        await anyio.sleep(0.05)  # let the sibling legs start

    bot._transport_factory = lambda config, runner: FakeTransport(config, runner, script=script)
    with anyio.fail_after(5):
        await bot.serve()
    return holder["transport"]


@pytest.mark.anyio
async def test_serve_launches_health_alerts_and_skips_opt_in_legs_by_default(
    tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(room_bot, "run_health_alerts_probe", _record_loop(calls, "health"))
    monkeypatch.setattr(room_bot, "run_session_resource_guard", _record_loop(calls, "guard"))
    monkeypatch.setattr(room_bot, "run_skill_candidate_collector", _record_loop(calls, "collector"))
    spool = tmp_path / "spool"
    bot, chat = _bot(tmp_path, push_spool_dir=spool)
    await _serve_briefly(bot)
    names = [name for name, _args, _kwargs in calls]
    assert names == ["health"], "guard needs session_guard_enabled; collector needs a worker + journal"
    _name, args, kwargs = calls[0]
    assert args[0] is bot._settings and args[1] is chat
    assert kwargs == {"spool_dir": spool, "write_spool_dir": spool}


@pytest.mark.anyio
async def test_serve_launches_the_guard_and_collector_when_configured(
    tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(room_bot, "run_health_alerts_probe", _record_loop(calls, "health"))
    monkeypatch.setattr(room_bot, "run_session_resource_guard", _record_loop(calls, "guard"))
    monkeypatch.setattr(room_bot, "run_skill_candidate_collector", _record_loop(calls, "collector"))
    journal = SimpleNamespace(validate_path=lambda: None, initialize=lambda: None)
    worker = SimpleNamespace(provider="codex")
    bot, chat = _bot(tmp_path, session_guard_enabled=True)
    bot._distill_journal = journal
    bot._skill_candidate_collector_worker = worker
    monkeypatch.setattr(bot, "_enqueue_shutdown_distills", _record_loop([], "shutdown"))
    await _serve_briefly(bot)
    by_name = {name: args for name, args, _kwargs in calls}
    assert set(by_name) == {"health", "guard", "collector"}
    assert by_name["guard"][:2] == (bot._settings, chat)
    assert by_name["collector"][0] is worker
    assert by_name["collector"][2] is bot._settings


@pytest.mark.anyio
async def test_serve_runs_the_stall_probe_when_enabled(
    tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[bool] = []

    class Probe:
        async def run(self, stop: asyncio.Event) -> None:
            ran.append(True)
            await stop.wait()

    bot, _chat = _bot(tmp_path)
    monkeypatch.setattr(bot, "_build_turn_stall_probe", lambda: Probe())
    await _serve_briefly(bot)
    assert ran == [True]


@pytest.mark.anyio
async def test_serve_starts_and_closes_the_nudge_listener(
    tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    class Server:
        async def start(self) -> bool:
            events.append("start")
            return True

        async def close(self) -> None:
            events.append("close")

    bot, _chat = _bot(tmp_path)
    monkeypatch.setattr(bot, "_build_webhook_nudge_server", lambda: Server())
    await _serve_briefly(bot)
    assert events == ["start", "close"]


@pytest.mark.anyio
async def test_serve_closes_the_nudge_listener_when_the_transport_dies(
    tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    class Server:
        async def start(self) -> bool:
            events.append("start")
            return True

        async def close(self) -> None:
            events.append("close")

    bot, _chat = _bot(tmp_path)
    monkeypatch.setattr(bot, "_build_webhook_nudge_server", lambda: Server())
    bot._transport_factory = lambda config, runner: FakeTransport(config, runner, fail_run=True)
    with pytest.raises(RuntimeError, match="sync loop died"):
        await bot.serve()
    assert events == ["start", "close"]


@pytest.mark.anyio
async def test_a_failing_leg_builder_never_leaves_the_nudge_listener_open(
    tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    class Server:
        async def start(self) -> bool:
            events.append("start")
            return True

        async def close(self) -> None:
            events.append("close")

    def broken_builder() -> Any:
        raise RuntimeError("builder failed")

    bot, _chat = _bot(tmp_path)
    monkeypatch.setattr(bot, "_build_webhook_nudge_server", lambda: Server())
    monkeypatch.setattr(bot, "_build_turn_stall_probe", broken_builder)
    bot._transport_factory = lambda config, runner: FakeTransport(config, runner)
    with pytest.raises(RuntimeError, match="builder failed"):
        await bot.serve()
    assert events in ([], ["start", "close"])


@pytest.mark.anyio
async def test_orphan_reaper_is_off_under_tests_and_runs_when_enabled(
    tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    sweeps: list[str] = []

    def sweep() -> list[int]:
        sweeps.append("startup")
        return [4242]

    async def periodic() -> None:
        sweeps.append("periodic")
        await asyncio.Event().wait()  # like the real reaper: only cancellation stops it

    monkeypatch.setattr(FakeRoomBot, "_orphan_sweep", staticmethod(sweep))
    monkeypatch.setattr(FakeRoomBot, "_periodic_reaper", staticmethod(periodic))

    bot, _chat = _bot(tmp_path)
    await _serve_briefly(bot)
    assert sweeps == [], "conftest keeps the host-signalling reaper off"

    monkeypatch.setenv("CCC_ROOM_ORPHAN_REAPER", "1")
    bot, _chat = _bot(tmp_path)
    await _serve_briefly(bot)  # must still finish: the periodic leg is cancelled on stop
    assert sweeps == ["startup", "periodic"]


@pytest.mark.anyio
async def test_serve_reconciles_the_ledger_before_serving(
    tmp_path: Path, room_config: dict[str, Any]
) -> None:
    bot, _chat = _bot(tmp_path)
    ledger = TaskLedger(default_task_ledger_path(tmp_path / "data"))
    stale = ledger.create(7, 7)
    ledger.set_status_message(stale, 1)
    seen: list[list[dict[str, Any]]] = []

    async def script(transport: FakeTransport) -> None:
        seen.append(ledger.records())

    bot._transport_factory = lambda config, runner: FakeTransport(config, runner, script=script)
    await bot.serve()
    assert seen == [[]]


@pytest.mark.anyio
async def test_a_failing_startup_sweep_never_blocks_serving(
    tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(settings: Any) -> int:
        raise OSError("disk")

    # #3138 PR 3: the bot core looks it up in core.frontend.lifecycle (ml re-exports it).
    monkeypatch.setattr(frontend_lifecycle, "reconcile_task_ledger", boom)
    monkeypatch.setenv("CCC_ROOM_ORPHAN_REAPER", "1")

    def sweep() -> list[int]:
        raise PermissionError("proc")

    async def periodic() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(FakeRoomBot, "_orphan_sweep", staticmethod(sweep))
    monkeypatch.setattr(FakeRoomBot, "_periodic_reaper", staticmethod(periodic))
    bot, _chat = _bot(tmp_path)
    transport = await _serve_briefly(bot)
    assert transport.events == ["open", "run", "close"]


class _PolicyTransport(FakeTransport):
    """FakeTransport with the room policy the spool notifier reads."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.policy = SimpleNamespace(rooms={DM_ROOM: "direct"})


@pytest.mark.anyio
async def test_serve_returns_when_the_transport_ends_with_the_spool_notifier_on(
    tmp_path: Path, room_config: dict[str, Any]
) -> None:
    """The notifier polls forever without watching ``stop``; it must be cancelled, not awaited."""

    bot, _chat = _bot(tmp_path, push_enabled=True, push_spool_dir=tmp_path / "spool", push_poll_interval=0.01)

    async def script(transport: FakeTransport) -> None:
        await anyio.sleep(0.05)  # the notifier is polling by now

    bot._transport_factory = lambda config, runner: _PolicyTransport(config, runner, script=script)
    with anyio.fail_after(5):
        await bot.serve()


# --- #2207: relay-mode spool drains before/without the transport ---------------

def _relay_bot(tmp_path: Path, url: str, **over: Any) -> tuple[FakeRoomBot, Path]:
    secret = tmp_path / "relay.secret"
    secret.write_text("s3cret\n", encoding="utf-8")
    secret.chmod(0o600)
    spool = tmp_path / "spool"
    bot, _chat = _bot(
        tmp_path,
        push_enabled=True,
        push_spool_dir=spool,
        push_poll_interval=0.01,
        push_fleet_relay_url=url,
        push_fleet_relay_secret_file=secret,
        push_fleet_node="testnode",
        push_fleet_relay_timeout=2.0,
        push_fleet_relay_exit_drain_seconds=5.0,
        **over,
    )
    return bot, spool


def _spool_record(spool: Path, name: str, text: str) -> None:
    spool.mkdir(parents=True, exist_ok=True)
    (spool / name).write_text(json.dumps({"text": text, "dedup": f"d:{name}"}), encoding="utf-8")


class _OpenFailsTransport(FakeTransport):
    async def open(self, initialize: bool = False) -> None:
        self.events.append("open-failed")
        raise ConnectionError("Cannot connect to host matrix.example.org: name resolution")


@pytest.mark.anyio
async def test_serve_drains_the_spool_to_the_relay_when_the_transport_cannot_open(
    tmp_path: Path, room_config: dict[str, Any]
) -> None:
    """DNS-down shape (#2207): the homeserver lookup fails before the notifier
    used to start, so spooled alerts stayed on the node. In relay mode the
    notifier now runs first and the open failure waits for the drain."""
    from test_fleet_alert_relay import _Server

    server = _Server()
    try:
        bot, spool = _relay_bot(tmp_path, server.url)
        _spool_record(spool, "0001-init-loop.json", "Telegram polling failed to initialize")
        bot._transport_factory = lambda config, runner: _OpenFailsTransport(config, runner)
        with anyio.fail_after(10):
            with pytest.raises(ConnectionError):
                await bot.serve()
        assert len(server.requests) == 1, "the alert reached the relay although Matrix never opened"
        assert not list(spool.glob("*.json")) and (spool / "sent" / "0001-init-loop.json").exists()
    finally:
        server.close()


@pytest.mark.anyio
async def test_serve_open_failure_without_relay_does_not_wait(
    tmp_path: Path, room_config: dict[str, Any]
) -> None:
    spool = tmp_path / "spool"
    bot, _chat = _bot(tmp_path, push_enabled=True, push_spool_dir=spool, push_fleet_relay_exit_drain_seconds=5.0)
    _spool_record(spool, "0001.json", "room-mode record stays")
    bot._transport_factory = lambda config, runner: _OpenFailsTransport(config, runner)
    with anyio.fail_after(3):
        with pytest.raises(ConnectionError):
            await bot.serve()
    assert (spool / "0001.json").exists(), "room mode has no transport-free delivery; record is kept"


@pytest.mark.anyio
async def test_serve_relay_notifier_is_not_registered_twice(
    tmp_path: Path, room_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_fleet_alert_relay import _Server

    server = _Server()
    try:
        bot, spool = _relay_bot(tmp_path, server.url)
        started: list[str] = []
        real_legs = bot._background_legs

        def spy(stop: asyncio.Event, notifier: Any):
            cancel_on_stop, stop_driven = real_legs(stop, notifier)
            started.extend(name for name, _f in cancel_on_stop)
            started.append(f"running_early={notifier.running_early}")
            return cancel_on_stop, stop_driven

        monkeypatch.setattr(bot, "_background_legs", spy)
        _spool_record(spool, "0001.json", "delivered by the early notifier while serving")
        await _serve_briefly(bot)
        assert "matrix-spool-notifier" not in started and "running_early=True" in started
        assert len(server.requests) == 1 and (spool / "sent" / "0001.json").exists()
    finally:
        server.close()


@pytest.mark.anyio
async def test_serve_relay_mode_delivers_direct_events_to_the_owner_room_once_open(
    tmp_path: Path, room_config: dict[str, Any]
) -> None:
    """#2227: the early relay notifier gets the opened transport, so a listed
    event (important mail) lands in the agent's own room while operational
    records still go to the fleet relay."""
    from test_fleet_alert_relay import _Server

    server = _Server()
    try:
        bot, spool = _relay_bot(tmp_path, server.url, push_fleet_relay_direct_events="mail")
        spool.mkdir(parents=True, exist_ok=True)
        (spool / "0001-mail.json").write_text(
            json.dumps({"event": "mail", "text": "중요메일 1건", "dedup": "mail:1"}), encoding="utf-8"
        )
        _spool_record(spool, "0002-ops.json", "self-update done")

        async def script(transport: FakeTransport) -> None:
            for _ in range(200):
                if not list(spool.glob("*.json")):
                    break
                await anyio.sleep(0.02)

        holder: dict[str, Any] = {}

        def factory(config: Any, runner: Any) -> FakeTransport:
            holder["t"] = _PolicyTransport(config, runner, script=script)
            return holder["t"]

        bot._transport_factory = factory
        with anyio.fail_after(10):
            await bot.serve()
        mail_notices = [n for n in holder["t"].notices if "중요메일 1건" in n[1]]
        assert [room for room, _text in mail_notices] == [DM_ROOM]
        assert len(server.requests) == 1, "the operational record went to the relay"
        assert not list(spool.glob("*.json"))
    finally:
        server.close()


@pytest.mark.anyio
async def test_serve_open_failure_exit_drain_does_not_wait_on_direct_events(
    tmp_path: Path, room_config: dict[str, Any]
) -> None:
    """A direct record needs the session that failed: the exit drain returns
    once the relay-bound records are out instead of burning its window."""
    from test_fleet_alert_relay import _Server

    server = _Server()
    try:
        bot, spool = _relay_bot(tmp_path, server.url, push_fleet_relay_direct_events="mail")
        spool.mkdir(parents=True, exist_ok=True)
        (spool / "0001-mail.json").write_text(
            json.dumps({"event": "mail", "text": "kept for the next start", "dedup": "mail:1"}), encoding="utf-8"
        )
        _spool_record(spool, "0002-alert.json", "Telegram polling failed")
        bot._transport_factory = lambda config, runner: _OpenFailsTransport(config, runner)
        loop = asyncio.get_running_loop()
        started = loop.time()
        with anyio.fail_after(10):
            with pytest.raises(ConnectionError):
                await bot.serve()
        assert loop.time() - started < 3.0, "did not wait the 5 s window for an undeliverable direct record"
        assert len(server.requests) == 1 and (spool / "0001-mail.json").exists()
    finally:
        server.close()
