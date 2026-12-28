"""MatrixSpoolNotifier — channel-neutral push spool consumed by the room frontends.

The notifier lives in ``core.frontend.spool_notifier`` (#3138 PR 1) and the room
bot core starts it for Matrix and 「한데」 alike, so these tests import it from
there; the ``_transport`` fake offers only what it uses (``enqueue_notice`` and
the ``policy.rooms`` map), no Matrix transport (#3138 PR 5).
"""

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from telegram_bot.core.frontend.spool_notifier import MatrixSpoolNotifier
from telegram_bot.core.push_notifier import PushNotifier


def _settings(tmp_path: Path, **over):
    base = dict(
        push_enabled=True,
        push_spool_dir=str(tmp_path / "spool"),
        push_poll_interval=0.01,
        push_max_per_minute=10,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _transport(rooms: dict[str, str]):
    enqueued: list[tuple[str, str]] = []

    class _T:
        policy = SimpleNamespace(rooms=rooms)

        def enqueue_notice(self, room: str, text: str) -> None:
            enqueued.append((room, text))

    return _T(), enqueued


def _record(tmp_path: Path, name: str, data: dict) -> Path:
    p = tmp_path / "spool" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


DIRECT = "!direct:hs"
FAMILY = "!family:hs"


def test_owner_room_prefers_direct_then_family() -> None:
    t, _ = _transport({DIRECT: "direct", FAMILY: "mention"})
    assert MatrixSpoolNotifier(_settings(Path("/tmp")), t)._owner_room() == DIRECT
    t2, _ = _transport({FAMILY: "mention"})
    assert MatrixSpoolNotifier(_settings(Path("/tmp")), t2)._owner_room() == FAMILY
    t3, _ = _transport({})
    assert MatrixSpoolNotifier(_settings(Path("/tmp")), t3)._owner_room() is None


@pytest.mark.anyio
async def test_drain_delivers_formatted_record_and_archives(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    t, enqueued = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(settings, t)
    data = {"event": "SelfUpdate", "node": "node-a", "text": "업데이트 완료", "dedup": "SelfUpdate:x", "ts": "T"}
    (tmp_path / "spool" / "sent").mkdir(parents=True, exist_ok=True)
    _record(tmp_path, "a.json", data)
    await notifier._drain(DIRECT, Path(settings.push_spool_dir) / "sent")
    assert enqueued == [(DIRECT, PushNotifier._format(data))]
    assert not list((tmp_path / "spool").glob("*.json"))
    assert (tmp_path / "spool" / "sent" / "a.json").exists()


@pytest.mark.anyio
async def test_drain_archives_malformed_and_empty_without_enqueue(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    t, enqueued = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(settings, t)
    (tmp_path / "spool").mkdir(parents=True, exist_ok=True)
    (tmp_path / "spool" / "bad.json").write_text("{not json", encoding="utf-8")
    _record(tmp_path, "empty.json", {"event": "x", "text": "   "})
    await notifier._drain(DIRECT, tmp_path / "spool" / "sent")
    assert enqueued == []
    assert not list((tmp_path / "spool").glob("*.json"))


@pytest.mark.anyio
async def test_drain_archives_non_record_json_and_keeps_going(tmp_path: Path) -> None:
    """#1959: valid JSON that is not a record ([], "x") used to raise inside the
    loop and jam the spool head forever."""

    settings = _settings(tmp_path)
    t, enqueued = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(settings, t)
    (tmp_path / "spool").mkdir(parents=True, exist_ok=True)
    (tmp_path / "spool" / "a-list.json").write_text("[]", encoding="utf-8")
    (tmp_path / "spool" / "b-str.json").write_text('"x"', encoding="utf-8")
    _record(tmp_path, "c-good.json", {"event": "x", "node": "n", "text": "hello"})
    await notifier._drain(DIRECT, tmp_path / "spool" / "sent")
    assert len(enqueued) == 1 and "hello" in enqueued[0][1]
    assert not list((tmp_path / "spool").glob("*.json"))


@pytest.mark.anyio
async def test_drain_dedups_within_window(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    t, enqueued = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(settings, t)
    import time

    data = {"event": "SelfUpdate", "text": "hello", "dedup": "SelfUpdate:same"}
    notifier._recent["SelfUpdate:same"] = time.time()
    _record(tmp_path, "a.json", data)
    await notifier._drain(DIRECT, tmp_path / "spool" / "sent")
    assert enqueued == []  # same dedup key inside the window: archived silently


@pytest.mark.anyio
async def test_drain_rate_limit_defers(tmp_path: Path) -> None:
    settings = _settings(tmp_path, push_max_per_minute=1)
    t, enqueued = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(settings, t)
    notifier._sent_times.append(time.time())
    _record(tmp_path, "a.json", {"event": "x", "text": "one"})
    await notifier._drain(DIRECT, tmp_path / "spool" / "sent")
    assert enqueued == []
    assert (tmp_path / "spool" / "a.json").exists(), "deferred: file kept for the next cycle"


@pytest.mark.anyio
async def test_drain_archives_poison_and_retries_transient(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    enqueued: list[tuple[str, str]] = []

    class _Flaky:
        policy = SimpleNamespace(rooms={DIRECT: "direct"})

        def __init__(self, fail: Exception) -> None:
            self.fail = fail

        def enqueue_notice(self, room: str, text: str) -> None:
            raise self.fail

    notifier = MatrixSpoolNotifier(settings, _Flaky(ValueError("room-not-allowed")))
    _record(tmp_path, "poison.json", {"event": "x", "text": "t"})
    await notifier._drain(DIRECT, tmp_path / "spool" / "sent")
    assert enqueued == [] and not (tmp_path / "spool" / "poison.json").exists(), "permanent: archived"

    notifier2 = MatrixSpoolNotifier(settings, _Flaky(RuntimeError("homeserver down")))
    _record(tmp_path, "retry.json", {"event": "x", "text": "t"})
    await notifier2._drain(DIRECT, tmp_path / "spool" / "sent")
    assert (tmp_path / "spool" / "retry.json").exists(), "transient: kept for retry"


@pytest.mark.anyio
async def test_disabled_notifier_returns_without_touching_spool(tmp_path: Path) -> None:
    settings = _settings(tmp_path, push_enabled=False)
    t, enqueued = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(settings, t)
    await asyncio.wait_for(notifier.run(), timeout=1)
    assert enqueued == []


# --- fan-out (CCC_PUSH_MIRROR_DIRS / CCC_PUSH_CONSUME_SPOOL) ---------------


@pytest.mark.anyio
async def test_fan_out_mirrors_record_before_delivery(tmp_path: Path) -> None:
    mirror = tmp_path / "mirror-telegram"
    settings = _settings(tmp_path, push_mirror_dirs=str(mirror))
    t, enqueued = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(settings, t)
    data = {"event": "AgentCronRun", "text": "laptop ONLINE", "dedup": "k"}
    (tmp_path / "spool" / "sent").mkdir(parents=True, exist_ok=True)
    p = _record(tmp_path, "a.json", data)
    raw = p.read_text(encoding="utf-8")
    await notifier._drain(DIRECT, tmp_path / "spool" / "sent")
    assert len(enqueued) == 1, "primary channel still delivers"
    assert (mirror / "a.json").read_text(encoding="utf-8") == raw, "byte-identical copy"
    assert (tmp_path / "spool" / "sent" / "a.json").exists()
    assert not list(mirror.glob(".*.tmp")), "no temp file left behind"


@pytest.mark.anyio
async def test_fan_out_is_idempotent_across_retries(tmp_path: Path) -> None:
    mirror = tmp_path / "mirror"
    settings = _settings(tmp_path, push_mirror_dirs=str(mirror), push_max_per_minute=1)
    t, enqueued = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(settings, t)
    notifier._sent_times.append(time.time())  # rate-limited: record is kept
    _record(tmp_path, "a.json", {"event": "x", "text": "one"})
    await notifier._drain(DIRECT, tmp_path / "spool" / "sent")
    assert enqueued == [] and (tmp_path / "spool" / "a.json").exists()
    assert (mirror / "a.json").exists(), "mirrored even while the primary defers"
    # The mirror's consumer already delivered and archived it; the retry must
    # not re-queue it there.
    (mirror / "sent").mkdir()
    (mirror / "a.json").rename(mirror / "sent" / "a.json")
    notifier._sent_times.clear()
    await notifier._drain(DIRECT, tmp_path / "spool" / "sent")
    assert len(enqueued) == 1
    assert not (mirror / "a.json").exists(), "not mirrored a second time"


@pytest.mark.anyio
async def test_fan_out_failure_keeps_record_and_skips_delivery(tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")  # mkdir under a file fails
    settings = _settings(tmp_path, push_mirror_dirs=str(blocker / "mirror"))
    t, enqueued = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(settings, t)
    _record(tmp_path, "a.json", {"event": "x", "text": "t"})
    await notifier._drain(DIRECT, tmp_path / "spool" / "sent")
    assert enqueued == [], "no channel gets it until every channel can"
    assert (tmp_path / "spool" / "a.json").exists(), "kept for retry"


@pytest.mark.anyio
async def test_malformed_and_empty_records_are_not_mirrored(tmp_path: Path) -> None:
    mirror = tmp_path / "mirror"
    settings = _settings(tmp_path, push_mirror_dirs=str(mirror))
    t, _ = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(settings, t)
    (tmp_path / "spool").mkdir(parents=True, exist_ok=True)
    (tmp_path / "spool" / "bad.json").write_text("{not json", encoding="utf-8")
    _record(tmp_path, "empty.json", {"event": "x", "text": " "})
    await notifier._drain(DIRECT, tmp_path / "spool" / "sent")
    assert not mirror.exists() or not list(mirror.glob("*.json"))


def test_consume_spool_overrides_drained_dir(tmp_path: Path) -> None:
    t, _ = _transport({DIRECT: "direct"})
    n = MatrixSpoolNotifier(
        _settings(tmp_path, push_consume_spool_dir=str(tmp_path / "in")), t
    )
    assert n.spool_dir == tmp_path / "in"
    n2 = MatrixSpoolNotifier(_settings(tmp_path, push_consume_spool_dir=None), t)
    assert n2.spool_dir == tmp_path / "spool"


def test_mirror_that_feeds_this_consumer_is_ignored(tmp_path: Path) -> None:
    t, _ = _transport({DIRECT: "direct"})
    spool = tmp_path / "spool"
    other = tmp_path / "other"
    n = MatrixSpoolNotifier(
        _settings(tmp_path, push_mirror_dirs=f"{spool},{other},{other}"), t
    )
    assert n.mirror_dirs == [other], "self and duplicates dropped"


@pytest.mark.anyio
async def test_fan_out_is_not_blocked_by_primary_send_failure(tmp_path: Path) -> None:
    mirror = tmp_path / "mirror"

    class _Down:
        policy = SimpleNamespace(rooms={DIRECT: "direct"})

        def enqueue_notice(self, room: str, text: str) -> None:
            raise RuntimeError("homeserver down")

    notifier = MatrixSpoolNotifier(_settings(tmp_path, push_mirror_dirs=str(mirror)), _Down())
    for i in range(5):
        _record(tmp_path, f"r{i}.json", {"event": "x", "text": f"t{i}"})
    await notifier._drain(DIRECT, tmp_path / "spool" / "sent")
    assert sorted(p.name for p in mirror.glob("*.json")) == [f"r{i}.json" for i in range(5)]
    assert len(list((tmp_path / "spool").glob("*.json"))) == 5, "primary keeps all for retry"


@pytest.mark.anyio
async def test_fan_out_is_not_throttled_by_primary_rate_limit(tmp_path: Path) -> None:
    mirror = tmp_path / "mirror"
    settings = _settings(tmp_path, push_mirror_dirs=str(mirror), push_max_per_minute=2)
    t, enqueued = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(settings, t)
    (tmp_path / "spool" / "sent").mkdir(parents=True, exist_ok=True)
    for i in range(6):
        _record(tmp_path, f"r{i}.json", {"event": "x", "text": f"t{i}"})
    await notifier._drain(DIRECT, tmp_path / "spool" / "sent")
    assert len(enqueued) == 2
    assert len(list(mirror.glob("*.json"))) == 6


@pytest.mark.anyio
async def test_stale_fan_out_temp_files_are_swept(tmp_path: Path) -> None:
    import os

    mirror = tmp_path / "mirror"
    mirror.mkdir()
    old = mirror / ".x.json.1.tmp"
    fresh = mirror / ".y.json.2.tmp"
    old.write_text("{}", encoding="utf-8")
    fresh.write_text("{}", encoding="utf-8")
    past = time.time() - 2 * 60 * 60
    os.utime(old, (past, past))
    t, _ = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(_settings(tmp_path, push_mirror_dirs=str(mirror)), t)
    (tmp_path / "spool").mkdir(parents=True, exist_ok=True)
    await notifier._drain(DIRECT, tmp_path / "spool" / "sent")
    assert not old.exists() and fresh.exists(), "only crash leftovers older than an hour"


# --- fleet alert relay mode (#2182): records go to the relay, never to the agent room ---

def _relay_settings(tmp_path: Path, secret_file: Path | None = None, **over):
    base = dict(push_fleet_relay_url="http://relay.ts:8795/v1/alerts", push_fleet_node="node-a")
    if secret_file is not None:
        base["push_fleet_relay_secret_file"] = str(secret_file)
    base.update(over)
    return _settings(tmp_path, **base)


def _secret(tmp_path: Path) -> Path:
    import os
    f = tmp_path / "relay.secret"
    f.write_text("k", encoding="utf-8")
    os.chmod(f, 0o600)
    return f


class _FakeRelay:
    def __init__(self, fail: Exception | None = None) -> None:
        self.url = "http://relay.ts:8795/v1/alerts"
        self.node = "node-a"
        self.fail = fail
        self.posted: list[dict] = []

    def post(self, payload: dict) -> None:
        if self.fail is not None:
            raise self.fail
        self.posted.append(payload)


@pytest.mark.anyio
async def test_relay_mode_posts_to_relay_and_never_to_the_agent_room(tmp_path: Path) -> None:
    settings = _relay_settings(tmp_path, _secret(tmp_path))
    t, enqueued = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(settings, t)
    assert notifier.relay_mode and notifier._relay is not None and notifier._relay.node == "node-a"
    relay = _FakeRelay()
    notifier._relay = relay
    # Any record outside the direct list (#2242 lists SelfUpdate by default).
    data = {"event": "PrStatusPoll", "node": "node-a", "text": "PR 상태", "dedup": "PrStatusPoll:x", "ts": "T"}
    _record(tmp_path, "a.json", data)
    (tmp_path / "spool" / "sent").mkdir(parents=True, exist_ok=True)
    await notifier._drain(DIRECT, tmp_path / "spool" / "sent")
    assert enqueued == [], "relay mode must not post into the owner/agent room"
    assert len(relay.posted) == 1
    p = relay.posted[0]
    assert p["node"] == "node-a" and p["dedup"] == "node-a:PrStatusPoll:x" and p["text"] == PushNotifier._format(data)
    assert (tmp_path / "spool" / "sent" / "a.json").exists()


@pytest.mark.anyio
async def test_relay_mode_keeps_record_on_transient_and_archives_on_rejected(tmp_path: Path) -> None:
    from telegram_bot.core.fleet_alert_relay import RelayError, RelayRejected
    settings = _relay_settings(tmp_path, _secret(tmp_path))
    t, enqueued = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(settings, t)
    notifier._relay = _FakeRelay(RelayError("down"))
    _record(tmp_path, "retry.json", {"event": "x", "text": "t"})
    (tmp_path / "spool" / "sent").mkdir(parents=True, exist_ok=True)
    await notifier._drain(DIRECT, tmp_path / "spool" / "sent")
    assert (tmp_path / "spool" / "retry.json").exists() and notifier._relay_fail_streak == 1
    assert enqueued == []
    notifier._relay = _FakeRelay(RelayRejected("401"))
    await notifier._drain(DIRECT, tmp_path / "spool" / "sent")
    assert not (tmp_path / "spool" / "retry.json").exists(), "rejected = poison → archived"
    assert (tmp_path / "spool" / "sent" / "retry.json").exists() and enqueued == []


@pytest.mark.anyio
async def test_relay_mode_misconfigured_keeps_records_and_stays_silent(tmp_path: Path) -> None:
    # URL set but no secret file: fail closed — nothing in the agent room, records kept.
    settings = _relay_settings(tmp_path)
    t, enqueued = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(settings, t)
    assert notifier.relay_mode and notifier._relay is None and "SECRET_FILE" in (notifier._relay_error or "")
    _record(tmp_path, "kept.json", {"event": "x", "text": "t"})
    (tmp_path / "spool" / "sent").mkdir(parents=True, exist_ok=True)
    await notifier._drain(DIRECT, tmp_path / "spool" / "sent")
    assert (tmp_path / "spool" / "kept.json").exists() and enqueued == []


@pytest.mark.anyio
async def test_relay_mode_runs_without_any_owner_room(tmp_path: Path) -> None:
    import asyncio
    settings = _relay_settings(tmp_path, _secret(tmp_path), push_poll_interval=0.01)
    t, enqueued = _transport({})  # no direct/family room at all
    notifier = MatrixSpoolNotifier(settings, t)
    relay = _FakeRelay()
    notifier._relay = relay
    _record(tmp_path, "a.json", {"event": "x", "text": "t"})
    task = asyncio.create_task(notifier.run())
    for _ in range(50):
        await asyncio.sleep(0.02)
        if relay.posted:
            break
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert len(relay.posted) == 1 and enqueued == []


# --- #2207: relay mode runs without a Matrix transport -------------------------

def _relay_settings_2207(tmp_path: Path, url: str, **over):
    secret = tmp_path / "relay.secret"
    secret.write_text("s3cret\n", encoding="utf-8")
    secret.chmod(0o600)
    return _settings(
        tmp_path,
        push_fleet_relay_url=url,
        push_fleet_relay_secret_file=secret,
        push_fleet_node="testnode",
        push_fleet_relay_timeout=2.0,
        **over,
    )


@pytest.mark.anyio
async def test_relay_mode_drains_without_a_transport(tmp_path: Path) -> None:
    """The Telegram bridge's outage alerts must reach the relay even when the
    Matrix session never comes up: relay delivery needs no transport (#2207)."""
    from test_fleet_alert_relay import _Server

    server = _Server()
    try:
        n = MatrixSpoolNotifier(_relay_settings_2207(tmp_path, server.url), None)
        assert n.relay_mode and n._owner_room() is None
        _record(tmp_path, "0001-alert.json", {"text": "Telegram polling failed", "dedup": "health-alert:x"})
        assert n.pending_count() == 1
        sent_dir = n.spool_dir / "sent"
        sent_dir.mkdir(parents=True, exist_ok=True)
        await n._drain("", sent_dir)
        assert len(server.requests) == 1
        assert server.requests[0]["headers"].get("X-Fleet-Node") == "testnode"
        assert n.pending_count() == 0 and (sent_dir / "0001-alert.json").exists()
    finally:
        server.close()


def test_pending_count_is_zero_for_a_missing_spool(tmp_path: Path) -> None:
    n = MatrixSpoolNotifier(_settings(tmp_path), None)
    assert n.pending_count() == 0


# --- #2227: listed events stay in the owner room even in relay mode ------------

def _direct_settings(tmp_path: Path, events: str = "mail,schedule-brief", **over):
    return _relay_settings(tmp_path, _secret(tmp_path), push_fleet_relay_direct_events=events, **over)


def test_direct_events_parse_and_only_apply_in_relay_mode(tmp_path: Path) -> None:
    n = MatrixSpoolNotifier(_direct_settings(tmp_path, " mail , ,schedule-brief "), None)
    assert n.direct_events == frozenset({"mail", "schedule-brief"})
    assert n._is_direct({"event": "mail"}) and not n._is_direct({"event": "SelfUpdate"})
    assert not n._is_direct({"text": "no event"})
    room_mode = MatrixSpoolNotifier(_settings(tmp_path, push_fleet_relay_direct_events="mail"), None)
    assert not room_mode._is_direct({"event": "mail"}), "outside relay mode every record is a room record"
    # #2242: unset = SelfUpdate stays in the node's own room; empty = all to the relay.
    assert MatrixSpoolNotifier(_relay_settings(tmp_path, _secret(tmp_path)), None).direct_events == frozenset(
        {"SelfUpdate"}
    )
    assert MatrixSpoolNotifier(_direct_settings(tmp_path, ""), None).direct_events == frozenset()


def test_direct_events_default_matches_the_config_default() -> None:
    from telegram_bot.core.frontend import spool_notifier as bot_module
    from telegram_bot.utils.config import Settings

    field = Settings.model_fields["push_fleet_relay_direct_events"]
    assert field.default == bot_module.DEFAULT_FLEET_RELAY_DIRECT_EVENTS == "SelfUpdate"


@pytest.mark.anyio
async def test_default_relay_mode_sends_self_update_to_the_owner_room(tmp_path: Path) -> None:
    """#2242: with no explicit list, a node's own self-update notice lands in its
    own room; operational alerts still go to the fleet relay."""
    t, enqueued = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(_relay_settings(tmp_path, _secret(tmp_path)), t)
    relay = _FakeRelay()
    notifier._relay = relay
    upd = {"event": "SelfUpdate", "node": "node-a", "text": "업데이트 완료", "dedup": "SelfUpdate:1"}
    alert = {"event": "health-alert", "node": "node-a", "text": "Telegram polling failed", "dedup": "h1"}
    _record(tmp_path, "a-upd.json", upd)
    _record(tmp_path, "b-alert.json", alert)
    sent = tmp_path / "spool" / "sent"
    sent.mkdir(parents=True, exist_ok=True)
    await notifier._drain("", sent)
    assert enqueued == [(DIRECT, PushNotifier._format(upd))]
    assert [p["text"] for p in relay.posted] == [PushNotifier._format(alert)]


@pytest.mark.anyio
async def test_explicit_empty_direct_events_relays_self_update(tmp_path: Path) -> None:
    t, enqueued = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(_direct_settings(tmp_path, ""), t)
    relay = _FakeRelay()
    notifier._relay = relay
    upd = {"event": "SelfUpdate", "node": "node-a", "text": "업데이트 완료", "dedup": "SelfUpdate:1"}
    _record(tmp_path, "a-upd.json", upd)
    sent = tmp_path / "spool" / "sent"
    sent.mkdir(parents=True, exist_ok=True)
    await notifier._drain("", sent)
    assert enqueued == [] and [p["text"] for p in relay.posted] == [PushNotifier._format(upd)]


@pytest.mark.anyio
async def test_relay_mode_sends_listed_events_to_the_owner_room_and_the_rest_to_the_relay(tmp_path: Path) -> None:
    t, enqueued = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(_direct_settings(tmp_path), t)
    relay = _FakeRelay()
    notifier._relay = relay
    mail = {"event": "mail", "node": "node-a", "text": "중요메일 2건", "dedup": "mail-important:1"}
    ops = {"event": "SelfUpdate", "node": "node-a", "text": "업데이트 완료", "dedup": "SelfUpdate:1"}
    _record(tmp_path, "mail-important-1.json", mail)
    _record(tmp_path, "SelfUpdate-1.json", ops)
    sent = tmp_path / "spool" / "sent"
    sent.mkdir(parents=True, exist_ok=True)
    await notifier._drain("", sent)
    assert enqueued == [(DIRECT, PushNotifier._format(mail))]
    assert [p["text"] for p in relay.posted] == [PushNotifier._format(ops)]
    assert not list((tmp_path / "spool").glob("*.json"))
    assert (sent / "mail-important-1.json").exists() and (sent / "SelfUpdate-1.json").exists()


@pytest.mark.anyio
async def test_direct_record_waits_for_the_transport_without_blocking_relay_records(tmp_path: Path) -> None:
    """Early start (#2207): no session yet. The personal notice stays queued in
    order; the outage alert behind it still reaches the relay."""
    notifier = MatrixSpoolNotifier(_direct_settings(tmp_path), None)
    relay = _FakeRelay()
    notifier._relay = relay
    _record(tmp_path, "a-mail.json", {"event": "mail", "text": "메일 1", "dedup": "m1"})
    _record(tmp_path, "b-mail.json", {"event": "mail", "text": "메일 2", "dedup": "m2"})
    _record(tmp_path, "c-alert.json", {"event": "health-alert", "text": "Telegram polling failed", "dedup": "h1"})
    sent = tmp_path / "spool" / "sent"
    sent.mkdir(parents=True, exist_ok=True)
    await notifier._drain("", sent)
    assert [p["text"] for p in relay.posted] == [PushNotifier._format({"event": "health-alert", "text": "Telegram polling failed"})]
    assert sorted(p.name for p in (tmp_path / "spool").glob("*.json")) == ["a-mail.json", "b-mail.json"]
    assert notifier.pending_count() == 2 and notifier.pending_count(relay_only=True) == 0
    t, enqueued = _transport({DIRECT: "direct"})
    notifier.attach_transport(t)
    await notifier._drain("", sent)
    assert [text for _room, text in enqueued] == [
        PushNotifier._format({"event": "mail", "text": "메일 1"}),
        PushNotifier._format({"event": "mail", "text": "메일 2"}),
    ]
    assert notifier.pending_count() == 0 and len(relay.posted) == 1


@pytest.mark.anyio
async def test_direct_record_transient_room_failure_keeps_it_and_relay_keeps_flowing(tmp_path: Path) -> None:
    class _Flaky:
        policy = SimpleNamespace(rooms={DIRECT: "direct"})

        def __init__(self) -> None:
            self.fail = True
            self.sent: list[tuple[str, str]] = []

        def enqueue_notice(self, room: str, text: str) -> None:
            if self.fail:
                raise RuntimeError("outbox busy")
            self.sent.append((room, text))

    t = _Flaky()
    notifier = MatrixSpoolNotifier(_direct_settings(tmp_path), t)
    relay = _FakeRelay()
    notifier._relay = relay
    _record(tmp_path, "a-mail.json", {"event": "mail", "text": "메일", "dedup": "m"})
    _record(tmp_path, "b-ops.json", {"event": "SelfUpdate", "text": "업데이트", "dedup": "s"})
    sent = tmp_path / "spool" / "sent"
    sent.mkdir(parents=True, exist_ok=True)
    await notifier._drain("", sent)
    assert (tmp_path / "spool" / "a-mail.json").exists() and len(relay.posted) == 1
    t.fail = False
    await notifier._drain("", sent)
    assert t.sent == [(DIRECT, PushNotifier._format({"event": "mail", "text": "메일"}))]
    assert not list((tmp_path / "spool").glob("*.json"))


@pytest.mark.anyio
async def test_direct_record_without_an_owner_room_falls_back_to_the_relay(tmp_path: Path) -> None:
    t, enqueued = _transport({})
    notifier = MatrixSpoolNotifier(_direct_settings(tmp_path), t)
    relay = _FakeRelay()
    notifier._relay = relay
    _record(tmp_path, "a-mail.json", {"event": "mail", "text": "메일", "dedup": "m"})
    sent = tmp_path / "spool" / "sent"
    sent.mkdir(parents=True, exist_ok=True)
    await notifier._drain("", sent)
    assert enqueued == [] and len(relay.posted) == 1, "never dropped: no owner room → fleet room"
    assert (sent / "a-mail.json").exists()


@pytest.mark.anyio
async def test_direct_events_share_dedup_and_rate_limit(tmp_path: Path) -> None:
    t, enqueued = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(_direct_settings(tmp_path, push_max_per_minute=1), t)
    relay = _FakeRelay()
    notifier._relay = relay
    _record(tmp_path, "a-mail.json", {"event": "mail", "text": "메일", "dedup": "same"})
    _record(tmp_path, "b-mail.json", {"event": "mail", "text": "메일", "dedup": "same"})
    _record(tmp_path, "c-ops.json", {"event": "SelfUpdate", "text": "업데이트", "dedup": "s"})
    sent = tmp_path / "spool" / "sent"
    sent.mkdir(parents=True, exist_ok=True)
    await notifier._drain("", sent)
    assert len(enqueued) == 1, "duplicate dedup key archived without a second send"
    assert (sent / "b-mail.json").exists()
    assert relay.posted == [] and (tmp_path / "spool" / "c-ops.json").exists(), "1/min budget shared"


# --- named room: a record may target one of the bridge's own rooms ---------------

NEWS = "nclex-news"


@pytest.mark.anyio
async def test_named_room_record_goes_to_that_room_without_header_in_relay_mode(tmp_path: Path) -> None:
    """A local writer targets a served alert room; it never reaches the fleet relay."""
    t, enqueued = _transport({DIRECT: "direct", NEWS: "direct"})
    notifier = MatrixSpoolNotifier(_relay_settings(tmp_path, _secret(tmp_path)), t)
    relay = _FakeRelay()
    notifier._relay = relay
    news = {"event": "NclexNews", "room": NEWS, "text": "📰 NCLEX 뉴스\n본문", "dedup": "nclex-news:a"}
    alert = {"event": "health-alert", "text": "Telegram polling failed", "dedup": "h1"}
    _record(tmp_path, "a-news.json", news)
    _record(tmp_path, "b-alert.json", alert)
    sent = tmp_path / "spool" / "sent"
    sent.mkdir(parents=True, exist_ok=True)
    await notifier._drain("", sent)
    assert enqueued == [(NEWS, "📰 NCLEX 뉴스\n본문")]
    assert [p["text"] for p in relay.posted] == [PushNotifier._format(alert)]
    assert (sent / "a-news.json").exists()


@pytest.mark.anyio
async def test_named_room_record_in_room_mode(tmp_path: Path) -> None:
    t, enqueued = _transport({DIRECT: "direct", NEWS: "direct"})
    notifier = MatrixSpoolNotifier(_settings(tmp_path), t)
    other = {"event": "mail", "text": "메일", "dedup": "m"}
    _record(tmp_path, "a-news.json", {"event": "NclexNews", "room": NEWS, "text": "뉴스", "dedup": "n"})
    _record(tmp_path, "b-mail.json", other)
    sent = tmp_path / "spool" / "sent"
    sent.mkdir(parents=True, exist_ok=True)
    await notifier._drain(DIRECT, sent)
    assert enqueued == [(NEWS, "뉴스"), (DIRECT, PushNotifier._format(other))]


@pytest.mark.anyio
async def test_unserved_named_room_falls_back_to_the_owner_room_never_a_new_destination(tmp_path: Path) -> None:
    t, enqueued = _transport({DIRECT: "direct"})
    notifier = MatrixSpoolNotifier(_relay_settings(tmp_path, _secret(tmp_path)), t)
    relay = _FakeRelay()
    notifier._relay = relay
    rec = {"event": "NclexNews", "room": "!elsewhere:hs", "text": "뉴스", "dedup": "n"}
    _record(tmp_path, "a-news.json", rec)
    sent = tmp_path / "spool" / "sent"
    sent.mkdir(parents=True, exist_ok=True)
    await notifier._drain("", sent)
    assert enqueued == [(DIRECT, PushNotifier._format(rec))] and relay.posted == []


@pytest.mark.anyio
async def test_named_room_record_waits_for_the_transport_and_is_not_relay_pending(tmp_path: Path) -> None:
    notifier = MatrixSpoolNotifier(_relay_settings(tmp_path, _secret(tmp_path), push_fleet_relay_direct_events=""), None)
    relay = _FakeRelay()
    notifier._relay = relay
    _record(tmp_path, "a-news.json", {"event": "NclexNews", "room": NEWS, "text": "뉴스", "dedup": "n"})
    _record(tmp_path, "b-alert.json", {"event": "health-alert", "text": "down", "dedup": "h"})
    sent = tmp_path / "spool" / "sent"
    sent.mkdir(parents=True, exist_ok=True)
    await notifier._drain("", sent)
    assert len(relay.posted) == 1 and (tmp_path / "spool" / "a-news.json").exists()
    assert notifier.pending_count() == 1 and notifier.pending_count(relay_only=True) == 0
    t, enqueued = _transport({DIRECT: "direct", NEWS: "direct"})
    notifier.attach_transport(t)
    await notifier._drain("", sent)
    assert enqueued == [(NEWS, "뉴스")]


def test_record_room_shape() -> None:
    from telegram_bot.core.frontend.spool_notifier import _record_room

    assert _record_room({"room": " nclex-news "}) == "nclex-news"
    for bad in (None, 3, "", "  ", "a b", "x" * 256):
        assert _record_room({"room": bad}) is None


# --- notice-only rooms (#3334) ----------------------------------------------


def _only_transport(answers: list[str]):
    """Owner room ``owner`` plus ``shared``, which takes only the ``Leave`` event."""
    t, enqueued = _transport({"owner": "direct"})
    posted: list[tuple[str, str, str]] = []

    async def post_notice_only(room: str, event: str, text: str) -> str:
        posted.append((room, event, text))
        return answers.pop(0)

    t.notice_only_rooms = {"shared": frozenset({"Leave"})}  # type: ignore[attr-defined]
    t.post_notice_only = post_notice_only  # type: ignore[attr-defined]
    return t, enqueued, posted


def _iso(offset_s: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + offset_s))


def _leave(**over) -> dict:
    return {"event": "Leave", "room": "shared", "text": "본문", "dedup": "Leave:1", "expires": _iso(300), **over}


async def _drain_only(tmp_path: Path, data: dict, answers: list[str], **settings):
    t, enqueued, posted = _only_transport(answers)
    notifier = MatrixSpoolNotifier(_settings(tmp_path, **settings), t)
    sent = tmp_path / "spool" / "sent"
    sent.mkdir(parents=True, exist_ok=True)
    path = _record(tmp_path, "a.json", data)
    await notifier._drain("owner", sent)
    return notifier, path, enqueued, posted


@pytest.mark.anyio
@pytest.mark.parametrize("relay", [None, "http://127.0.0.1:1"])
async def test_notice_only_posts_the_listed_event_and_tells_the_owner(tmp_path: Path, relay) -> None:
    _, path, enqueued, posted = await _drain_only(
        tmp_path, _leave(), ["posted"], push_fleet_relay_url=relay
    )
    assert posted == [("shared", "Leave", "본문")]
    assert [room for room, _ in enqueued] == ["owner"]
    assert "올렸습니다" in enqueued[0][1] and "본문" not in enqueued[0][1]
    assert not path.exists() and (tmp_path / "spool" / "sent" / "a.json").exists()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("over", "says"),
    [
        ({"event": "SelfUpdate"}, "event-not-allowed"),
        ({"event": None}, "event-not-allowed"),
        ({"expires": None}, "no-expiry"),
        ({"expires": "2099-01-01T00:00:00"}, "no-expiry"),  # no offset: not a point in time
        ({"expires": "soon"}, "no-expiry"),
        ({"expires": "2020-01-01T00:00:00+09:00"}, "시간이 지나"),
    ],
)
async def test_notice_only_refuses_and_never_reroutes_the_text(tmp_path: Path, over, says) -> None:
    _, path, enqueued, posted = await _drain_only(tmp_path, _leave(**over), [])
    assert posted == [] and not path.exists()
    assert len(enqueued) == 1 and enqueued[0][0] == "owner"
    assert says in enqueued[0][1] and "본문" not in enqueued[0][1]


@pytest.mark.anyio
async def test_notice_only_offline_waits_and_unknown_is_not_repeated(tmp_path: Path) -> None:
    notifier, path, enqueued, posted = await _drain_only(tmp_path, _leave(), ["offline", "unknown"])
    sent = tmp_path / "spool" / "sent"
    assert path.exists() and enqueued == []  # no bot: back in the spool, nothing claimed
    await notifier._drain("owner", sent)
    assert not path.exists() and "확인하지 못했습니다" in enqueued[0][1]
    _record(tmp_path, "b.json", _leave())  # the same alert again
    await notifier._drain("owner", sent)
    assert len(posted) == 2 and len(enqueued) == 1


@pytest.mark.anyio
async def test_notice_only_leaves_the_spool_before_the_send(tmp_path: Path) -> None:
    t, _, _ = _only_transport([])
    path = tmp_path / "spool" / "a.json"
    seen: list[bool] = []

    async def post_notice_only(room: str, event: str, text: str) -> str:
        seen.append(path.exists())
        return "refused:rate"

    t.post_notice_only = post_notice_only  # type: ignore[attr-defined]
    notifier = MatrixSpoolNotifier(_settings(tmp_path), t)
    (tmp_path / "spool" / "sent").mkdir(parents=True)
    _record(tmp_path, "a.json", _leave())
    await notifier._drain("owner", tmp_path / "spool" / "sent")
    assert seen == [False] and not path.exists()


# --- a question to the owner (agent-cron ``ownerRoom``) -------------------------

QUESTION = {"event": "AgentCronQuestion", "text": "## 답이 필요합니다\n\n**[답변 필요]** 하나만 선택\n1. 가\n2. 나",
            "tier": "notice", "ownerRoom": True, "dedup": "q1"}


@pytest.mark.anyio
@pytest.mark.parametrize("relay_mode", [True, False])
async def test_owner_question_goes_to_the_owner_room_as_is(tmp_path: Path, relay_mode: bool) -> None:
    t, enqueued = _transport({FAMILY: "mention", DIRECT: "direct"})
    noted: list[tuple[str, str]] = []
    t.note_question = lambda room, _id, text: noted.append((room, text))  # type: ignore[attr-defined]
    # An empty direct-event list must not send a question to the fleet room either.
    settings = _direct_settings(tmp_path, "") if relay_mode else _settings(tmp_path)
    notifier = MatrixSpoolNotifier(settings, t)
    relay = _FakeRelay()
    notifier._relay = relay
    _record(tmp_path, "q.json", QUESTION)
    _record(tmp_path, "r.json", {"event": "AgentCronRun", "text": "끝남", "tier": "info", "dedup": "r1"})
    sent = tmp_path / "spool" / "sent"
    sent.mkdir(parents=True, exist_ok=True)
    await notifier._drain("" if relay_mode else DIRECT, sent)
    assert enqueued[0] == (DIRECT, QUESTION["text"])
    assert noted == [(DIRECT, QUESTION["text"])], "only the question joins the open-question ledger"
    assert len(relay.posted) == (1 if relay_mode else 0)
    assert len(enqueued) == (1 if relay_mode else 2)


@pytest.mark.anyio
async def test_owner_question_without_an_owner_room_is_relayed_not_lost(tmp_path: Path) -> None:
    t, enqueued = _transport({})
    notifier = MatrixSpoolNotifier(_direct_settings(tmp_path, ""), t)
    relay = _FakeRelay()
    notifier._relay = relay
    _record(tmp_path, "q.json", QUESTION)
    sent = tmp_path / "spool" / "sent"
    sent.mkdir(parents=True, exist_ok=True)
    await notifier._drain("", sent)
    assert enqueued == [] and len(relay.posted) == 1


def test_owner_room_flag_must_be_exactly_true(tmp_path: Path) -> None:
    n = MatrixSpoolNotifier(_direct_settings(tmp_path, ""), None)
    assert n._is_direct({"ownerRoom": True})
    assert not any(n._is_direct({"ownerRoom": v}) for v in ("true", 1, None, False))
