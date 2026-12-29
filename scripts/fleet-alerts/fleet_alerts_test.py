"""Fleet alert bot (#2182): queue hygiene, receiver admission, HTTP round trip with the bridge client, sender loop.

Hermetic: a local ThreadingHTTPServer on 127.0.0.1 and a temp queue; no Matrix,
no network. Runs under ``python3 scripts/fleet-alerts/fleet_alerts_test.py``
(wired through fleet-alerts.test.sh) with ``PYTHONPATH=.github/pythonpath``.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_alerts_outbox as outbox  # noqa: E402
import fleet_alerts_policy as policy  # noqa: E402
import fleet_alerts_receiver as rx  # noqa: E402
import fleet_alerts_receipt as rcpt  # noqa: E402
import fleet_alerts_reply as reply  # noqa: E402
import fleet_alerts_sender as tx  # noqa: E402
from telegram_bot.core import fleet_alert_relay as R  # noqa: E402


def _secret_file(d: Path, node: str, value: str = "k") -> Path:
    f = d / node
    f.write_text(value, encoding="utf-8")
    os.chmod(f, 0o600)
    return f


def _signed(secret: str, node: str, payload: dict, ts: int) -> tuple[dict, bytes]:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return (
        {R.NODE_HEADER: node, R.TIMESTAMP_HEADER: str(ts), R.SIGNATURE_HEADER: R.sign(secret, ts, body)},
        body,
    )


def _payload(node: str = "node-a", **over) -> dict:
    p = R.build_payload(node, "r1.json", {"event": "SelfUpdate", "text": "x"}, "🔔 formatted")
    p.update(over)
    return p


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        os.chmod(self.root, 0o700)
        self.secrets = self.root / "nodes"
        self.secrets.mkdir(mode=0o700)
        self.queue = self.root / "queue"
        _secret_file(self.secrets, "node-a", "ka")
        _secret_file(self.secrets, "node-b", "kb")

    def tearDown(self) -> None:
        self._tmp.cleanup()


class OutboxTest(_Base):
    def test_enqueue_pending_attempted_delivered_and_body_wiped(self) -> None:
        txn, dup = outbox.enqueue(self.queue, "hello", node="node-a", event="E", fingerprint=outbox.fingerprint("node-a", "r1"))
        self.assertFalse(dup)
        self.assertEqual(outbox.pending(self.queue), (txn, "hello"))
        self.assertEqual(outbox.pending_count(self.queue), 1)
        outbox.attempted(self.queue, txn)
        outbox.delivered(self.queue, txn, "$evt")
        self.assertIsNone(outbox.pending(self.queue))
        with outbox.database(self.queue) as conn:
            row = conn.execute("SELECT body,event_id,attempts,node,event FROM alerts WHERE txn=?", (txn,)).fetchone()
        self.assertEqual(row, ("", "$evt", 1, "node-a", "E"))

    def test_duplicate_fingerprint_inside_window_returns_existing_txn(self) -> None:
        fp = outbox.fingerprint("node-a", "r1.json")
        txn1, dup1 = outbox.enqueue(self.queue, "a", fingerprint=fp)
        txn2, dup2 = outbox.enqueue(self.queue, "a again", fingerprint=fp)
        self.assertEqual((dup1, dup2, txn1), (False, True, txn2))
        self.assertEqual(outbox.pending_count(self.queue), 1)
        txn3, dup3 = outbox.enqueue(self.queue, "later", fingerprint=fp, window=0)
        self.assertFalse(dup3)
        self.assertNotEqual(txn3, txn1)
        self.assertNotEqual(outbox.fingerprint("node-b", "r1.json"), fp)

    def test_delivered_requires_matrix_event_id_and_rejects_bad_input(self) -> None:
        txn, _ = outbox.enqueue(self.queue, "x")
        with self.assertRaises(ValueError):
            outbox.delivered(self.queue, txn, "nope")
        with self.assertRaises(ValueError):
            outbox.enqueue(self.queue, "   ")
        with self.assertRaises(ValueError):
            outbox.enqueue(self.queue, "x", fingerprint="short")
        with self.assertRaises(ValueError):
            outbox.enqueue(self.queue, "y" * (outbox.MAX_BODY_BYTES + 1))

    def test_queue_directory_must_be_private(self) -> None:
        q = self.root / "loose"
        q.mkdir()
        os.chmod(q, 0o755)  # explicit: the suite may run under umask 077
        with self.assertRaises(ValueError):
            outbox.pending(q)
        with self.assertRaises(ValueError):
            outbox.pending(Path("relative/queue"))

    def test_prune_removes_only_old_delivered_rows(self) -> None:
        txn, _ = outbox.enqueue(self.queue, "x")
        outbox.delivered(self.queue, txn, "$e")
        outbox.enqueue(self.queue, "pending")
        self.assertEqual(outbox.prune(self.queue, keep_seconds=3600), 0)
        self.assertEqual(outbox.prune(self.queue, keep_seconds=-1), 1)
        self.assertEqual(outbox.pending_count(self.queue), 1)


class AdmissionTest(_Base):
    def check(self, headers: dict, body: bytes, now: float | None = None, **kw) -> rx.Decision:
        return rx.check_request(headers, body, secrets_dir=self.secrets, now=now if now is not None else 1_700_000_000, **kw)

    def test_valid_request_is_accepted_with_payload(self) -> None:
        h, b = _signed("ka", "node-a", _payload(), 1_700_000_000)
        d = self.check(h, b)
        self.assertEqual((d.status, d.reason, d.node), (202, "ok", "node-a"))
        self.assertEqual(d.payload["record"], "r1.json")

    def test_unknown_or_unsafe_node_is_403(self) -> None:
        h, b = _signed("kc", "node-c", _payload("node-c"), 1_700_000_000)
        self.assertEqual(self.check(h, b).status, 403)
        h, b = _signed("ka", "Bad Node", _payload(), 1_700_000_000)
        self.assertEqual(self.check(h, b).status, 403)
        os.chmod(self.secrets / "node-a", 0o640)  # group-readable secret → node unknown
        h, b = _signed("ka", "node-a", _payload(), 1_700_000_000)
        self.assertEqual(self.check(h, b).reason, "unknown-node")

    def test_signature_timestamp_and_header_failures_are_401(self) -> None:
        h, b = _signed("kb", "node-a", _payload(), 1_700_000_000)  # wrong secret
        self.assertEqual(self.check(h, b).reason, "bad-signature")
        h, b = _signed("ka", "node-a", _payload(), 1_700_000_000 - 301)
        self.assertEqual(self.check(h, b).reason, "stale-timestamp")
        h, b = _signed("ka", "node-a", _payload(), 1_700_000_000)
        self.assertEqual(self.check(h, b + b" ").reason, "bad-signature")  # body tamper
        h[R.TIMESTAMP_HEADER] = "soon"
        self.assertEqual(self.check(h, b).reason, "bad-timestamp")
        self.assertEqual(self.check({}, b).reason, "missing-headers")

    def test_payload_failures_are_400_and_oversize_413(self) -> None:
        ts = 1_700_000_000
        h, b = _signed("ka", "node-a", _payload(node="node-b"), ts)
        self.assertEqual(self.check(h, b).reason, "node-mismatch")
        h, b = _signed("ka", "node-a", _payload(schema="other"), ts)
        self.assertEqual(self.check(h, b).reason, "bad-schema")
        h, b = _signed("ka", "node-a", _payload(text="  "), ts)
        self.assertEqual(self.check(h, b).reason, "bad-text")
        body = b"not json"
        h = {R.NODE_HEADER: "node-a", R.TIMESTAMP_HEADER: str(ts), R.SIGNATURE_HEADER: R.sign("ka", ts, body)}
        self.assertEqual(self.check(h, body).reason, "bad-json")
        self.assertEqual(self.check(h, b"x" * 70_000).status, 413)


class NodeLabelTest(_Base):
    def test_label_prefix_from_file_with_fallback_and_reload(self) -> None:
        f = self.root / "labels.json"
        f.write_text(json.dumps({"node-a": "에이전트A", "node-c": ""}), encoding="utf-8")
        labels = rx.NodeLabels(f)
        self.assertEqual(labels.label("node-a"), "에이전트A")
        self.assertEqual(labels.label("node-b"), "node-b")  # unknown → id
        self.assertEqual(labels.label("node-c"), "node-c")  # empty name → id
        txn, _ = rx.queue_payload(self.queue, _payload(), labels)
        self.assertEqual(outbox.pending(self.queue)[0], txn)
        self.assertRegex(outbox.pending(self.queue)[1], r"^\[에이전트A\] #[0-9a-z]{6} 🔔 formatted$")
        f.write_text(json.dumps({"node-a": "새이름"}), encoding="utf-8")
        os.utime(f, (time.time() + 5, time.time() + 5))  # force a different mtime
        self.assertEqual(labels.label("node-a"), "새이름")

    def test_missing_or_invalid_label_file_shows_node_id(self) -> None:
        self.assertEqual(rx.NodeLabels(self.root / "nope.json").label("node-a"), "node-a")
        self.assertEqual(rx.NodeLabels(None).label("node-a"), "node-a")
        bad = self.root / "bad.json"
        bad.write_text("not json", encoding="utf-8")
        self.assertEqual(rx.NodeLabels(bad).label("node-a"), "node-a")
        txn, _ = rx.queue_payload(self.queue, _payload(), None)
        self.assertEqual(outbox.pending(self.queue)[0], txn)
        self.assertRegex(outbox.pending(self.queue)[1], r"^\[node-a\] #[0-9a-z]{6} 🔔 formatted$")


class HttpRoundTripTest(_Base):
    """The bridge's FleetAlertRelay client (PR 1) against this receiver, end to end."""

    def setUp(self) -> None:
        super().setUp()
        self.receiver = rx.Receiver(secrets_dir=self.secrets, queue_dir=self.queue)
        self.httpd = rx.serve(self.receiver, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}{rx.ALERTS_PATH}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def test_client_post_lands_in_queue_and_retry_is_deduplicated(self) -> None:
        relay = R.FleetAlertRelay(self.url, "ka", "node-a", timeout=5)
        payload = _payload()
        relay.post(payload)
        relay.post(payload)  # lost-2xx retry
        self.assertEqual(outbox.pending_count(self.queue), 1)
        self.assertRegex(outbox.pending(self.queue)[1], r"^\[node-a\] #[0-9a-z]{6} 🔔 formatted$")
        relay.post(R.build_payload("node-a", "r2.json", {"event": "x", "text": "t"}, "second"))
        self.assertEqual(outbox.pending_count(self.queue), 2)

    def test_wrong_secret_is_rejected_for_good_and_unknown_node_too(self) -> None:
        with self.assertRaises(R.RelayRejected):
            R.FleetAlertRelay(self.url, "wrong", "node-a", timeout=5).post(_payload())
        with self.assertRaises(R.RelayRejected):
            R.FleetAlertRelay(self.url, "kc", "node-c", timeout=5).post(_payload("node-c"))
        self.assertEqual(outbox.pending_count(self.queue), 0)

    def test_health_and_unknown_paths(self) -> None:
        import urllib.request

        with urllib.request.urlopen(f"http://127.0.0.1:{self.httpd.server_port}{rx.HEALTH_PATH}", timeout=5) as r:
            self.assertEqual(json.loads(r.read()), {"ok": True})
        self.assertEqual(self.receiver.handle("GET", rx.ALERTS_PATH, {}, b"")[0], 404)
        self.assertEqual(self.receiver.handle("POST", "/v1/other", {}, b"")[0], 404)

    def test_unwritable_queue_is_503_so_the_node_keeps_the_record(self) -> None:
        bad = rx.Receiver(secrets_dir=self.secrets, queue_dir=self.root / "no-such" / "deep")
        h, b = _signed("ka", "node-a", _payload(), int(time.time()))
        status, obj = bad.handle("POST", rx.ALERTS_PATH, h, b)
        self.assertEqual((status, obj["error"]), (503, "queue-unavailable"))


class ReceiptEndpointTest(_Base):
    """``GET /v1/receipts/<key>`` (#2137): signed, scoped to the posting node, metadata only."""

    def setUp(self) -> None:
        super().setUp()
        self.receiver = rx.Receiver(secrets_dir=self.secrets, queue_dir=self.queue)
        self.httpd = rx.serve(self.receiver, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}{rx.ALERTS_PATH}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.relay_a = R.FleetAlertRelay(self.url, "ka", "node-a", timeout=5)
        self.relay_a.post(R.build_payload("node-a", "r1.json", {"event": "Deploy", "text": "x", "tier": "action"}, "body"))
        self.txn, _ = outbox.pending(self.queue)
        self.aid = outbox.alert_id_of(self.queue, self.txn)

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def _get(self, secret: str, node: str, key: str, ts: int | None = None, sig: str | None = None):
        path = f"{R.RECEIPTS_PATH}/{key}"
        ts = int(time.time()) if ts is None else ts
        headers = {R.NODE_HEADER: node, R.TIMESTAMP_HEADER: str(ts),
                   R.SIGNATURE_HEADER: sig or R.sign(secret, ts, R.canonical_get(path))}
        return self.receiver.handle("GET", path, headers, b"")

    def test_receipt_view_is_metadata_only(self) -> None:
        outbox.delivered(self.queue, self.txn, "$matrix-event-id")
        outbox.receipt(self.queue, self.txn, "reply", "reply", "ok:hande:owner-iphone-27a879")
        outbox.receipt(self.queue, self.txn, "renotify", "renotify", "zz9999")
        view = outbox.receipt_view(outbox.lookup(self.queue, self.aid))
        self.assertEqual((view["schema"], view["alert_id"], view["tier"], view["node"], view["event"]),
                         (R.RECEIPT_SCHEMA, self.aid, "action", "node-a", "Deploy"))
        self.assertTrue(view["notified"])
        self.assertIsNotNone(view["notified_at"])
        self.assertEqual((view["reply"]["decision"], view["reply"]["channel"]), ("ok", "hande"))
        self.assertTrue(view["renotified"])
        self.assertFalse(view["digested"])
        dumped = json.dumps(view)
        for leak in ("$matrix", "owner-iphone", "receipts", "body"):
            self.assertNotIn(leak, dumped)

    def test_view_before_delivery_and_hold_reply(self) -> None:
        view = outbox.receipt_view(outbox.lookup(self.queue, self.aid))
        self.assertEqual((view["notified"], view["notified_at"], view["reply"]), (False, None, None))
        outbox.receipt(self.queue, self.txn, "reply", "reply", "hold:matrix:@owner:example")
        self.assertEqual(outbox.receipt_view(outbox.lookup(self.queue, self.aid))["reply"]["decision"], "hold")

    def test_get_is_signed_and_scoped_to_the_posting_node(self) -> None:
        status, view = self._get("ka", "node-a", self.aid)
        self.assertEqual((status, view["alert_id"], view["schema"]), (200, self.aid, R.RECEIPT_SCHEMA))
        self.assertEqual(self._get("ka", "node-a", self.txn)[0], 200)  # txn works too
        self.assertEqual(self._get("kb", "node-b", self.aid), (404, {"error": "unknown"}))  # not its alert
        self.assertEqual(self._get("ka", "node-a", "zzzzzz"), (404, {"error": "unknown"}))
        self.assertEqual(self._get("ka", "node-a", "not-a-key")[0], 400)
        self.assertEqual(self._get("wrong", "node-a", self.aid), (401, {"error": "bad-signature"}))
        self.assertEqual(self._get("kc", "node-c", self.aid), (403, {"error": "unknown-node"}))
        self.assertEqual(self._get("ka", "node-a", self.aid, ts=int(time.time()) - 10_000)[0], 401)
        self.assertEqual(self.receiver.handle("GET", f"{R.RECEIPTS_PATH}/{self.aid}", {}, b"")[0], 401)
        self.assertEqual(self.receiver.handle("POST", f"{R.RECEIPTS_PATH}/{self.aid}", {}, b"{}")[0], 404)
        # A POST-style signature over the (empty) body does not open the GET.
        ts = int(time.time())
        self.assertEqual(self._get("ka", "node-a", self.aid, ts=ts, sig=R.sign("ka", ts, b""))[0], 401)

    def test_client_get_receipt_round_trip(self) -> None:
        self.assertEqual(self.relay_a.get_receipt(f"#{self.aid.upper()}")["notified"], False)
        self.assertIsNone(self.relay_a.get_receipt("zzzzzz"))
        self.assertIsNone(R.FleetAlertRelay(self.url, "kb", "node-b", timeout=5).get_receipt(self.aid))
        with self.assertRaises(R.RelayRejected):
            R.FleetAlertRelay(self.url, "wrong", "node-a", timeout=5).get_receipt(self.aid)
        with self.assertRaises(ValueError):
            self.relay_a.get_receipt("../etc")
        outbox.delivered(self.queue, self.txn, "$ev")
        reply.record_reply(self.queue, "ok", self.aid, channel="matrix", who="@o:x", ack=False)
        view = self.relay_a.get_receipt(self.aid)
        self.assertEqual((view["notified"], view["reply"]["decision"], view["reply"]["channel"]), (True, "ok", "matrix"))

    def test_receipt_cli_remote_mode_exit_codes(self) -> None:
        import contextlib
        import io
        secret_a = self.secrets / "node-a"
        base = ["--relay-url", self.url, "--node", "node-a", "--secret-file", str(secret_a)]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(rcpt.main(base + [self.aid]), 0)
        self.assertEqual(json.loads(buf.getvalue())["alert_id"], self.aid)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(rcpt.main(base + ["zzzzzz"]), rcpt.EXIT_UNKNOWN)
            self.assertEqual(rcpt.main(["--relay-url", self.url, "--node", "node-c", "--secret-file", str(secret_a), self.aid]),
                             rcpt.EXIT_REFUSED)
            self.assertEqual(rcpt.main(["--relay-url", "http://127.0.0.1:9/v1/alerts", "--node", "node-a",
                                        "--secret-file", str(secret_a), "--timeout", "1", self.aid]), rcpt.EXIT_UNREACHABLE)


class _FakeTransport:
    def __init__(self, fail_gate: bool = False) -> None:
        self.matrix_lock = asyncio.Lock()
        self.sent: list[tuple[str, str, str, str]] = []
        self.pinned = 0
        self.fail_gate = fail_gate

    async def pin_devices(self) -> None:
        self.pinned += 1

    async def room_gate(self, room: str) -> bool:
        return not self.fail_gate

    async def encrypted_send(self, room: str, text: str, txn: str, *, msgtype: str = "m.text") -> str:
        self.sent.append((room, text, txn, msgtype))
        return "$" + txn


class SenderLoopTest(_Base):
    def test_deliver_one_sends_oldest_marks_delivered_and_stops_on_empty(self) -> None:
        t1, _ = outbox.enqueue(self.queue, "first", tier="action")
        t2, _ = outbox.enqueue(self.queue, "second", tier="action")
        fake = _FakeTransport()

        async def run() -> list[bool]:
            return [await tx.deliver_one(self.queue, fake, "!room:hs", msgtype="m.notice") for _ in range(3)]

        self.assertEqual(asyncio.run(run()), [True, True, False])
        self.assertEqual([s[2] for s in fake.sent], [t1, t2])
        self.assertEqual(fake.sent[0][:2] + (fake.sent[0][3],), ("!room:hs", "first", "m.notice"))
        self.assertEqual(fake.pinned, 2)
        self.assertEqual(outbox.pending_count(self.queue), 0)

    def test_gate_failure_raises_and_keeps_the_alert_pending(self) -> None:
        txn, _ = outbox.enqueue(self.queue, "keep me", tier="action")
        fake = _FakeTransport(fail_gate=True)
        with self.assertRaises(RuntimeError):
            asyncio.run(tx.deliver_one(self.queue, fake, "!room:hs"))
        self.assertEqual(outbox.pending(self.queue), (txn, "keep me"))
        with outbox.database(self.queue) as conn:
            self.assertEqual(conn.execute("SELECT attempts FROM alerts WHERE txn=?", (txn,)).fetchone()[0], 1)

    def test_config_requires_exactly_one_room_and_no_family(self) -> None:
        tx.validate_config({"rooms": ["!a:hs"]})
        with self.assertRaises(ValueError):
            tx.validate_config({"rooms": []})
        with self.assertRaises(ValueError):
            tx.validate_config({"rooms": ["!a:hs", "!b:hs"]})
        with self.assertRaises(ValueError):
            tx.validate_config({"rooms": ["!a:hs"], "family": {"rooms": ["!f:hs"]}})


class ContractV2Test(_Base):
    """#2413 stage 1: alert id + tier on every row, per-channel receipts, v1 still accepted."""

    def test_enqueue_assigns_unique_6char_alert_id_and_tier(self) -> None:
        t1, _ = outbox.enqueue(self.queue, "a", tier="action")
        t2, _ = outbox.enqueue(self.queue, "b", tier="bogus")
        a1, a2 = outbox.alert_id_of(self.queue, t1), outbox.alert_id_of(self.queue, t2)
        self.assertRegex(a1, r"^[0-9a-z]{6}$")
        self.assertNotEqual(a1, a2)
        self.assertEqual(outbox.lookup(self.queue, a1)["tier"], "action")
        self.assertEqual(outbox.lookup(self.queue, a2)["tier"], "info")  # unknown tier → info
        self.assertIsNone(outbox.alert_id_of(self.queue, "fleet-missing"))

    def test_body_with_id_puts_the_id_into_the_stored_text(self) -> None:
        txn, _ = outbox.enqueue(self.queue, "x", body_with_id=lambda i: f"[n] #{i} x")
        aid = outbox.alert_id_of(self.queue, txn)
        self.assertEqual(outbox.pending(self.queue), (txn, f"[n] #{aid} x"))
        with self.assertRaises(ValueError):
            outbox.enqueue(self.queue, "x", body_with_id=lambda i: "   ")

    def test_matrix_delivery_writes_a_strong_receipt_and_lookup_reports_notified(self) -> None:
        txn, _ = outbox.enqueue(self.queue, "x", node="node-a", event="AgentCronRun", tier="action")
        aid = outbox.alert_id_of(self.queue, txn)
        self.assertFalse(outbox.lookup(self.queue, aid)["notified"])
        outbox.delivered(self.queue, txn, "$evt")
        info = outbox.lookup(self.queue, aid)
        self.assertEqual([(r["channel"], r["kind"], r["ref"]) for r in info["receipts"]], [("matrix", "matrix-event", "$evt")])
        self.assertTrue(info["notified"])
        self.assertEqual((info["node"], info["event"], info["tier"], info["txn"]), ("node-a", "AgentCronRun", "action", txn))
        self.assertNotIn("body", info)
        self.assertEqual(outbox.lookup(self.queue, txn)["alert_id"], aid)  # txn also resolves
        self.assertIsNone(outbox.lookup(self.queue, "zzzzzz"))

    def test_weak_receipt_alone_is_not_notified_and_one_receipt_per_channel(self) -> None:
        txn, _ = outbox.enqueue(self.queue, "x")
        outbox.receipt(self.queue, txn, "hande", "socket-write")
        info = outbox.lookup(self.queue, txn)
        self.assertEqual(len(info["receipts"]), 1)
        self.assertFalse(info["notified"])
        outbox.receipt(self.queue, txn, "hande", "hande-ack", "ev-1")  # later ack replaces the weak one
        info = outbox.lookup(self.queue, txn)
        self.assertEqual([(r["kind"], r["ref"]) for r in info["receipts"]], [("hande-ack", "ev-1")])
        self.assertTrue(info["notified"])
        with self.assertRaises(ValueError):
            outbox.receipt(self.queue, txn, "", "x")

    def test_prune_drops_receipts_with_their_alert(self) -> None:
        txn, _ = outbox.enqueue(self.queue, "x")
        outbox.delivered(self.queue, txn, "$e")
        self.assertEqual(outbox.prune(self.queue, keep_seconds=-1), 1)
        with outbox.database(self.queue) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0], 0)

    def test_pre_v2_queue_is_migrated_in_place(self) -> None:
        q = self.root / "old"
        q.mkdir(mode=0o700)
        import sqlite3
        conn = sqlite3.connect(q / "queue.sqlite3")
        conn.execute("""CREATE TABLE alerts (txn TEXT PRIMARY KEY, body TEXT NOT NULL, created REAL NOT NULL,
            fingerprint TEXT, node TEXT NOT NULL DEFAULT '', event TEXT NOT NULL DEFAULT '', delivered REAL,
            event_id TEXT, attempts INTEGER NOT NULL DEFAULT 0)""")
        conn.execute("INSERT INTO alerts(txn,body,created) VALUES ('fleet-old','legacy',1.0)")
        conn.commit()
        conn.close()
        os.chmod(q / "queue.sqlite3", 0o600)
        self.assertEqual(outbox.pending(q), ("fleet-old", "legacy"))  # opening migrates
        info = outbox.lookup(q, "fleet-old")
        self.assertEqual((info["alert_id"], info["tier"], info["receipts"]), (None, "info", []))
        txn, _ = outbox.enqueue(q, "new")
        self.assertRegex(outbox.alert_id_of(q, txn), r"^[0-9a-z]{6}$")

    def test_receiver_accepts_v1_and_v2_prefixes_id_and_returns_tier(self) -> None:
        receiver = rx.Receiver(secrets_dir=self.secrets, queue_dir=self.queue)
        for schema, tier, want in ((R.SCHEMA_V1, None, "info"), (R.SCHEMA, "critical", "critical"), (R.SCHEMA, "weird", "info")):
            payload = _payload(record=f"r-{schema}-{tier}.json")
            payload["schema"] = schema
            if tier is None:
                payload.pop("tier", None)
            else:
                payload["tier"] = tier
            headers, body = _signed("ka", "node-a", payload, int(time.time()))
            status, obj = receiver.handle("POST", rx.ALERTS_PATH, headers, body)
            self.assertEqual(status, 202, obj)
            self.assertEqual(obj["tier"], want)
            self.assertRegex(obj["alertId"], r"^[0-9a-z]{6}$")
            self.assertEqual(outbox.lookup(self.queue, obj["alertId"])["tier"], want)
        texts = []
        while (item := outbox.pending(self.queue)) is not None:
            texts.append(item[1])
            outbox.delivered(self.queue, item[0], "$x")
        self.assertEqual(len(texts), 3)
        for t in texts:
            # #2700: the critical row also ends with the ok/hold choice block; info rows do not.
            self.assertRegex(t, r"^\[node-a\] #([0-9a-z]{6}) 🔔 formatted(\n\n\[답변 필요\] 하나만 선택\n1\. ok \1\n2\. hold \1)?$")
        self.assertEqual(sum("[답변 필요]" in t for t in texts), 1)
        payload = _payload(record="r-bad.json")
        payload["schema"] = "ccc.fleet-alert.v9"
        headers, body = _signed("ka", "node-a", payload, int(time.time()))
        self.assertEqual(receiver.handle("POST", rx.ALERTS_PATH, headers, body)[0], 400)

    def test_duplicate_retry_keeps_the_first_alert_id(self) -> None:
        receiver = rx.Receiver(secrets_dir=self.secrets, queue_dir=self.queue)
        payload = _payload(record="same.json")
        headers, body = _signed("ka", "node-a", payload, int(time.time()))
        s1, o1 = receiver.handle("POST", rx.ALERTS_PATH, headers, body)
        s2, o2 = receiver.handle("POST", rx.ALERTS_PATH, headers, body)
        self.assertEqual((s1, s2, o1["duplicate"], o2["duplicate"]), (202, 202, False, True))
        self.assertEqual(o1["alertId"], o2["alertId"])

    def test_client_payload_carries_tier_from_the_spool_record(self) -> None:
        self.assertEqual(R.build_payload("n", "r", {"text": "t"}, "t")["tier"], "info")
        self.assertEqual(R.build_payload("n", "r", {"text": "t", "tier": "ACTION"}, "t")["tier"], "action")
        p = R.build_payload("n", "r", {"text": "t", "tier": "critical"}, "t")
        self.assertEqual((p["schema"], p["raw"]["tier"]), (R.SCHEMA, "critical"))

    def test_receipt_cli_prints_metadata_and_exits_3_when_unknown(self) -> None:
        import contextlib
        import io
        txn, _ = outbox.enqueue(self.queue, "secret body text", tier="action")
        aid = outbox.alert_id_of(self.queue, txn)
        outbox.delivered(self.queue, txn, "$ev")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(rcpt.main(["--queue", str(self.queue), f"#{aid}"]), 0)
        out = json.loads(buf.getvalue())
        self.assertEqual((out["alert_id"], out["notified"], out["tier"]), (aid, True, "action"))
        self.assertNotIn("secret body", buf.getvalue())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(rcpt.main(["--queue", str(self.queue), "nope00"]), 3)


def _kst(y, m, d, hh, mm=0) -> float:
    import datetime as dt
    return dt.datetime(y, m, d, hh, mm, tzinfo=policy.KST).timestamp()


class PolicyTest(_Base):
    """#2413 stage 2: info digest at 09:00 KST, action/critical re-notify once after 15 min."""

    def test_info_is_held_action_and_critical_leave_at_once(self) -> None:
        outbox.enqueue(self.queue, "quiet", tier="info")
        self.assertIsNone(policy.pending_deliverable(self.queue))
        ta, _ = outbox.enqueue(self.queue, "look", tier="action")
        self.assertEqual(policy.pending_deliverable(self.queue)[0], ta)
        fake = _FakeTransport()
        # today's digest already made → the held info row must not leave on its own
        policy.meta_set(self.queue, policy.META_DIGEST_DAY, policy.kst_day(time.time()))
        self.assertTrue(asyncio.run(tx.deliver_one(self.queue, fake, "!r")))
        self.assertFalse(asyncio.run(tx.deliver_one(self.queue, fake, "!r")))  # info still held
        self.assertEqual(outbox.pending_count(self.queue), 1)
        self.assertEqual([t[2] for t in fake.sent], [ta])

    def test_digest_due_window_and_once_per_kst_day(self) -> None:
        self.assertFalse(policy.digest_due(_kst(2026, 10, 27, 8, 59), None))
        self.assertTrue(policy.digest_due(_kst(2026, 10, 27, 9, 0), None))
        self.assertTrue(policy.digest_due(_kst(2026, 10, 27, 23, 30), "2026-10-26"))
        self.assertFalse(policy.digest_due(_kst(2026, 10, 27, 12, 0), "2026-10-27"))

    def test_make_digest_bundles_held_info_rows_and_marks_them_digested(self) -> None:
        now = _kst(2026, 10, 27, 9, 5)
        t1, _ = outbox.enqueue(self.queue, "x", node="node-a", body_with_id=lambda i: f"[A] #{i} self-update ok\nmore")
        t2, _ = outbox.enqueue(self.queue, "y", node="node-b", body_with_id=lambda i: f"[B] #{i} startup banner")
        ta, _ = outbox.enqueue(self.queue, "act", tier="action")
        dtxn = policy.make_digest(self.queue, now)
        self.assertIsNotNone(dtxn)
        info = outbox.lookup(self.queue, dtxn)
        self.assertEqual((info["tier"], info["event"], info["node"]), ("digest", "FleetAlertDigest", "relay"))
        body = policy.pending_deliverable(self.queue)
        # action row is older → first; the digest row follows
        self.assertEqual(body[0], ta)
        with outbox.database(self.queue) as conn:
            dbody = conn.execute("SELECT body FROM alerts WHERE txn=?", (dtxn,)).fetchone()[0]
        self.assertRegex(dbody, r"^#[0-9a-z]{6} 📋 플릿 알림 다이제스트 2026-10-27 — info 2건 · 1종\n")
        self.assertRegex(dbody, r"\n• \d\d:\d\d \[A\] #[0-9a-z]{6} self-update ok\n   └ more\n")  # detail line now shown
        for t in (t1, t2):
            i = outbox.lookup(self.queue, t)
            self.assertIsNotNone(i["matrix_delivered"])
            self.assertEqual([(r["channel"], r["kind"], r["ref"]) for r in i["receipts"]], [("digest", "digested", info["alert_id"])])
        self.assertEqual(policy.meta_get(self.queue, policy.META_DIGEST_DAY), "2026-10-27")
        self.assertIsNone(policy.make_digest(self.queue, now))  # nothing held now
        with outbox.database(self.queue) as conn:
            self.assertEqual(conn.execute("SELECT body FROM alerts WHERE txn=?", (t1,)).fetchone()[0], "")

    # ---- digest detail (2026-10-31 owner: "매일 플릿 알림을 조금 상세하게") ----

    @staticmethod
    def _row(i: int, event: str, node: str, body: str, hh: int = 6, mm: int = 0):
        return (f"t{i}", f"id{i:04d}", node, body, _kst(2026, 10, 31, hh, mm), event)

    def test_digest_shows_content_not_just_the_ccc_node_header(self) -> None:
        body = ("[노드A] #h3g9l4 🔔 ccc-node [AgentCronRun] · node-a\n"
                "agent-cron fleet alert for task secled-coverage-daily: DOWN=3 (node-b, node-c, node-d)\n"
                "scheduledAt=2026-10-30T21:00:00Z\nrunId=secled-coverage-daily-1793394000-1151462\nexitCode=1\nstdout:\n"
                "DOWN node-b node-b-auth-ufw-daily reason=run-missing day=2026-10-31 stop=0\n"
                "DOWN node-c node-c-auth-ufw-daily reason=run-missing day=2026-10-31 stop=0\n"
                "SUMMARY day=2026-10-31 ok=8 findings=3\n"
                "OK node-e node-e-web-daily events=285 failed=0 stop=0\n2026-10-30T21:00:00Z")
        text = policy.build_digest([self._row(1, "AgentCronRun", "node-a", body)], _kst(2026, 10, 31, 9, 0))
        lines = text.splitlines()
        self.assertEqual(lines[0], "📋 플릿 알림 다이제스트 2026-10-31 — info 1건 · 1종")
        self.assertEqual(lines[1], "■ AgentCronRun 1건")
        self.assertEqual(lines[2], "• 06:00 #h3g9l4 노드A agent-cron fleet alert for task secled-coverage-daily: DOWN=3 (node-b, node-c, node-d)")
        self.assertEqual(lines[3:], ["   └ DOWN node-b node-b-auth-ufw-daily reason=run-missing day=2026-10-31 stop=0",
                                     "   └ DOWN node-c node-c-auth-ufw-daily reason=run-missing day=2026-10-31 stop=0"])
        for noise in ("scheduledAt=", "runId=", "exitCode=", "stdout:", "🔔"):
            self.assertNotIn(noise, text)

    def test_attention_lines_outrank_plain_ones_and_zero_failures_are_not_attention(self) -> None:
        body = ("[노드B] #aaaaaa 🔔 ccc-node [SecurityLedgerFleetDaily] · host-b\n"
                "⚠ 보안장부 플릿 10/31 레인8/11 이벤트106661 수집실패0 ‖ node-b:allowlist-invalid\n"
                "레인 8/11 수집(전일분) · 상세: 각 노드 report.md\n"
                "node-f: 이벤트 9377 · 차단 8000 · 실패 0\n"
                "node-g: 이벤트 9393 · 차단 8000 · 실패 0\n"
                "✗ node-b: missing (allowlist-invalid)\n")
        text = policy.build_digest([self._row(1, "SecurityLedgerFleetDaily", "host-b", body)], _kst(2026, 10, 31, 9, 0))
        self.assertIn("   └ ✗ node-b: missing (allowlist-invalid)\n   └ 레인 8/11", text)
        self.assertFalse(policy.is_attention("node-f: 이벤트 9377 · 실패 0 · 수집실패0 · failed=0"))
        self.assertTrue(policy.is_attention("task x finished with execution status=failure"))
        self.assertTrue(policy.is_attention("DOWN node-b lane reason=x"))
        self.assertTrue(policy.is_attention("수집실패 2 · failed=3"))
        self.assertFalse(policy.is_attention("설계: 폰 에이전트 실패 작업 일일 정리 → 개선 후보"))  # a title, not a status

    def test_groups_repeated_events_attention_first_and_counts_nodes(self) -> None:
        rows = [self._row(i, "A2ATerminalBrief", "host-b" if i % 2 else "host-e",
                          f"[X] #b{i:05d} 🔔 ccc-node [A2ATerminalBrief] · n\nA2A task {i} completed", 1, i)
                for i in range(1, 8)]
        rows.append(self._row(50, "AgentCronRun", "node-a",
                              "[노드A] #c00001 🔔 ccc-node [AgentCronRun] · node-a\nagent-cron task y finished with execution status=failure", 7))
        text = policy.build_digest(rows, _kst(2026, 10, 31, 9, 0))
        lines = text.splitlines()
        self.assertEqual(lines[0], "📋 플릿 알림 다이제스트 2026-10-31 — info 8건 · 2종")
        self.assertEqual(lines[1], "■ AgentCronRun 1건")  # attention group first even though it came last
        self.assertIn("■ A2ATerminalBrief 7건 (host-b 4·host-e 3)", lines)
        shown = [ln for ln in lines if "A2A task" in ln]
        self.assertEqual(len(shown), policy.DIGEST_GROUP_ITEMS)  # latest N of a long group
        self.assertTrue(shown[-1].endswith("A2A task 7 completed"))
        self.assertIn(f"  … 외 {7 - policy.DIGEST_GROUP_ITEMS}건", lines)

    def test_repeated_detail_lines_are_shown_once(self) -> None:
        body = ("[노드B] #an6l7w 🔔 ccc-node [A2ATerminalBrief] · host-b\n"
                "A2A Terminal Brief 완료: node-x(완료 1/1)\n"
                "analysis bridge done: org/repo PR #1 head abc\n"
                "analysis bridge done: org/repo PR #1 head abc\n"
                "  analysis bridge done: org/repo PR #1 head abc  \n"
                "A2A Terminal Brief 완료: node-x(완료 1/1)\n"  # same as the summary line
                "second distinct line\n"
                + "preview " + "가" * 40 + " cut\n"            # a cut-off preview …
                + "preview " + "가" * 40 + " cut and then the full text goes on\n")  # … then its full text
        head, details, _ = policy.digest_item("an6l7w", body)
        self.assertEqual(head, "#an6l7w 노드B A2A Terminal Brief 완료: node-x(완료 1/1)")
        self.assertEqual(details[:2], ["analysis bridge done: org/repo PR #1 head abc", "second distinct line"])
        self.assertEqual(len(details), 3)  # the preview and its full text display identically → one
        text = policy.build_digest([self._row(1, "A2ATerminalBrief", "host-b", body)], _kst(2026, 10, 31, 9, 0))
        self.assertEqual(text.count("analysis bridge done"), 1)
        self.assertIn("   └ second distinct line", text)

    def test_trailing_timestamp_line_is_noise_in_both_formats(self) -> None:
        # #3032: nodes on the old bridge append "…Z", updated ones "YYYY-MM-DD HH:MM:SS+0900".
        for stamp in ("2026-12-03T16:00:04Z", "2026-12-04 01:00:04+0900"):
            with self.subTest(stamp=stamp):
                body = ("[노드A] #hp68cl 🔔 ccc-node [DetachedJob] · node-a\n"
                        "✅ 분리 작업 `job` 종료 EXIT=0\n" + stamp)
                head, details, _ = policy.digest_item("hp68cl", body)
                self.assertEqual(head, "#hp68cl 노드A ✅ 분리 작업 `job` 종료 EXIT=0")
                self.assertEqual(details, [])

    def test_digest_stays_under_the_hande_byte_budget_by_degrading(self) -> None:
        rows = []
        for e in range(30):
            for i in range(4):
                n = e * 10 + i
                rows.append(self._row(n, f"Event{e:02d}", "node-" + "x" * 10,
                                      f"[노드] #{n:06d} 🔔 ccc-node [Event{e:02d}] · h\n" + ("가" * 60 + "\n") * 5, 5, i))
        text = policy.build_digest(rows, _kst(2026, 10, 31, 9, 0))
        self.assertLessEqual(len(text.encode("utf-8")), policy.DIGEST_MAX_BYTES)
        self.assertTrue(text.startswith("📋 플릿 알림 다이제스트 2026-10-31 — info 120건 · 30종"))
        self.assertIn("fleet_alerts_receipt.py", text)  # says something was left out

    def test_tick_makes_digest_only_when_due_and_only_once(self) -> None:
        outbox.enqueue(self.queue, "x", tier="info")
        self.assertIsNone(policy.tick(self.queue, _kst(2026, 10, 27, 8, 0))["digest"])
        d = policy.tick(self.queue, _kst(2026, 10, 27, 9, 1))["digest"]
        self.assertIsNotNone(d)
        outbox.enqueue(self.queue, "later", tier="info")
        self.assertIsNone(policy.tick(self.queue, _kst(2026, 10, 27, 15, 0))["digest"])  # waits for tomorrow
        self.assertIsNotNone(policy.tick(self.queue, _kst(2026, 10, 28, 9, 0))["digest"])

    def _delivered_at(self, t0: float, *txns: str) -> None:
        for t in txns:
            outbox.delivered(self.queue, t, "$" + t)
        with outbox.database(self.queue) as conn:
            for t in txns:
                conn.execute("UPDATE alerts SET delivered=? WHERE txn=?", (t0, t))

    def _bodies(self, made: list[str]) -> list[tuple[str, str]]:
        out = []
        for m in made:
            with outbox.database(self.queue) as conn:
                out.append(conn.execute("SELECT body, tier FROM alerts WHERE txn=?", (m,)).fetchone())
        return out

    def test_renotify_at_15m_1h_4h_then_stops_unless_replied(self) -> None:
        # #2674 owner decision: up to 3 re-notifies at 15 min, 1 h and 4 h; ok/hold stops the chain.
        t0 = _kst(2026, 10, 27, 10, 0)
        ta, _ = outbox.enqueue(self.queue, "act", node="node-a", tier="action")
        tc, _ = outbox.enqueue(self.queue, "crit", node="node-b", tier="critical")
        tr, _ = outbox.enqueue(self.queue, "replied", node="node-c", tier="action")
        self._delivered_at(t0, ta, tc, tr)
        outbox.receipt(self.queue, tr, "reply", "reply", "ok")
        self.assertEqual(policy.make_renotify(self.queue, t0 + 14 * 60), [])
        made = policy.make_renotify(self.queue, t0 + 16 * 60)
        self.assertEqual(len(made), 2)
        bodies = self._bodies(made)
        self.assertTrue(all(tier == "renotify" for _, tier in bodies))
        aid_a, aid_c = outbox.alert_id_of(self.queue, ta), outbox.alert_id_of(self.queue, tc)
        self.assertTrue(any(f"⏰ 재통지 1/3 #{aid_a} (action, 16분 전" in b for b, _ in bodies))
        self.assertTrue(any(f"🚨 재통지 1/3 #{aid_c} (critical" in b for b, _ in bodies))
        self.assertTrue(any(f"`ok {aid_a}` 또는 `hold {aid_a}`로 답하면 멈춥니다(남은 재통지 2회)" in b for b, _ in bodies))
        # derived rows leave at once and are strong-receipted like any other row
        self.assertEqual(policy.pending_deliverable(self.queue)[0], made[0])
        self.assertEqual(policy.make_renotify(self.queue, t0 + 59 * 60), [])   # 2nd not before 1 h
        second = policy.make_renotify(self.queue, t0 + 60 * 60)
        self.assertEqual(len(second), 2)
        self.assertTrue(any(f"재통지 2/3 #{aid_a} (action, 60분 전" in b for b, _ in self._bodies(second)))
        self.assertEqual(policy.make_renotify(self.queue, t0 + 3 * 3600 + 59 * 60), [])
        third = policy.make_renotify(self.queue, t0 + 4 * 3600)
        self.assertTrue(any(f"재통지 3/3 #{aid_a} (action, 4시간 0분 전" in b and "마지막 재통지" in b
                            for b, _ in self._bodies(third)))
        self.assertEqual(policy.make_renotify(self.queue, t0 + 48 * 3600), [])  # schedule used up
        self.assertEqual(sorted((r["channel"], r["kind"]) for r in outbox.lookup(self.queue, ta)["receipts"]),
                         [("matrix", "matrix-event"), ("renotify", "renotify"),
                          ("renotify-2", "renotify"), ("renotify-3", "renotify")])
        self.assertEqual([r["kind"] for r in outbox.lookup(self.queue, tr)["receipts"]], ["matrix-event", "reply"])
        view = outbox.receipt_view(outbox.lookup(self.queue, ta))
        self.assertEqual((view["renotified"], view["renotify_count"], view["resolved"]), (True, 3, False))

    def test_reply_after_the_first_renotify_stops_the_rest(self) -> None:
        t0 = _kst(2026, 10, 27, 10, 0)
        ta, _ = outbox.enqueue(self.queue, "act", node="node-a", tier="action")
        self._delivered_at(t0, ta)
        self.assertEqual(len(policy.make_renotify(self.queue, t0 + 15 * 60)), 1)
        outbox.receipt(self.queue, ta, "reply", "reply", "hold")
        self.assertEqual(policy.make_renotify(self.queue, t0 + 60 * 60), [])
        self.assertEqual(policy.make_renotify(self.queue, t0 + 4 * 3600), [])

    def test_renotify_2_and_3_wait_out_the_night(self) -> None:
        # #2674: a 2nd/3rd re-notify due 00:00–07:00 KST waits for 07:00; the 3rd keeps its gap after the 2nd.
        t0 = _kst(2026, 11, 5, 23, 30)
        ta, _ = outbox.enqueue(self.queue, "night", node="node-a", tier="action")
        self._delivered_at(t0, ta)
        self.assertEqual(len(policy.make_renotify(self.queue, _kst(2026, 11, 5, 23, 45))), 1)  # 1st never deferred
        self.assertEqual(policy.make_renotify(self.queue, _kst(2026, 11, 6, 0, 30)), [])        # 2nd would be 00:30
        self.assertEqual(policy.make_renotify(self.queue, _kst(2026, 11, 6, 6, 59)), [])
        self.assertEqual(len(policy.make_renotify(self.queue, _kst(2026, 11, 6, 7, 0))), 1)     # 2nd at 07:00
        # the 3rd was due 03:30 → deferred, and must also be ≥3 h after the 2nd (07:00) → 10:00
        self.assertEqual(policy.make_renotify(self.queue, _kst(2026, 11, 6, 9, 59)), [])
        self.assertEqual(len(policy.make_renotify(self.queue, _kst(2026, 11, 6, 10, 0))), 1)
        self.assertEqual(policy.make_renotify(self.queue, _kst(2026, 11, 7, 12, 0)), [])

    def test_renotify_due_at_rules(self) -> None:
        d = _kst(2026, 11, 5, 10, 0)
        self.assertEqual(policy.renotify_due_at(d, 0), d + 15 * 60)
        self.assertEqual(policy.renotify_due_at(d, 1), d + 3600)
        self.assertEqual(policy.renotify_due_at(d, 2), d + 4 * 3600)
        self.assertIsNone(policy.renotify_due_at(d, 3))
        late = _kst(2026, 11, 5, 23, 50)  # 1st 00:05 is not deferred; 2nd 00:50 → 07:00; 3rd 03:50 → ≥10:00
        self.assertEqual(policy.renotify_due_at(late, 0), _kst(2026, 11, 6, 0, 5))
        self.assertEqual(policy.renotify_due_at(late, 1), _kst(2026, 11, 6, 7, 0))
        self.assertEqual(policy.renotify_due_at(late, 2), _kst(2026, 11, 6, 10, 0))
        early = _kst(2026, 11, 6, 4, 0)    # 1st 04:15 at once; 2nd 05:00 → 07:00; 3rd 08:00 → 10:00 (gap after 07:00)
        self.assertEqual(policy.renotify_due_at(early, 0), _kst(2026, 11, 6, 4, 15))
        self.assertEqual(policy.renotify_due_at(early, 1), _kst(2026, 11, 6, 7, 0))
        self.assertEqual(policy.renotify_due_at(early, 2), _kst(2026, 11, 6, 10, 0))
        self.assertEqual(policy.defer_quiet(_kst(2026, 11, 6, 7, 0)), _kst(2026, 11, 6, 7, 0))

    def test_queue_from_the_single_renotify_continues_with_the_second(self) -> None:
        # A row re-notified by the #2413 code has one receipt on channel `renotify`: it counts as the 1st.
        t0 = _kst(2026, 10, 27, 10, 0)
        ta, _ = outbox.enqueue(self.queue, "old", node="node-a", tier="action")
        self._delivered_at(t0, ta)
        outbox.receipt(self.queue, ta, "renotify", "renotify", "zz9999")
        with outbox.database(self.queue) as conn:
            conn.execute("UPDATE receipts SET at=? WHERE txn=? AND channel='renotify'", (t0 + 15 * 60, ta))
        self.assertEqual(policy.make_renotify(self.queue, t0 + 30 * 60), [])
        made = policy.make_renotify(self.queue, t0 + 60 * 60)
        self.assertTrue(any("재통지 2/3" in b for b, _ in self._bodies(made)))

    def _closed_at(self, t0: float, txn: str) -> None:
        """Close a row the way the 「한데」 lane does under --close-source (no Matrix receipt)."""
        with outbox.database(self.queue) as conn:
            conn.execute("UPDATE alerts SET delivered=?, event_id=?, body='' WHERE txn=?", (t0, "hande:" + txn, txn))

    def test_renotify_takes_a_hande_ack_as_the_strong_receipt(self) -> None:
        # Matrix sender retired: the 「한데」 bot's notice_ack is the only strong receipt.
        t0 = _kst(2026, 11, 7, 10, 0)
        ta, _ = outbox.enqueue(self.queue, "hande only", node="node-a", tier="action")
        self._closed_at(t0, ta)
        outbox.receipt(self.queue, ta, "hande", "hande-ack", "42")
        made = policy.make_renotify(self.queue, t0 + 16 * 60)
        self.assertEqual(len(made), 1)
        self.assertTrue(any("재통지 1/3" in b for b, _ in self._bodies(made)))
        self.assertEqual(len(policy.make_renotify(self.queue, t0 + 60 * 60)), 1)

    def test_weak_or_dropped_hande_receipts_are_not_renotified(self) -> None:
        t0 = _kst(2026, 11, 7, 10, 0)
        for kind in ("socket-write", "hande-dropped"):
            with self.subTest(kind=kind):
                txn, _ = outbox.enqueue(self.queue, f"weak {kind}", node="node-a", tier="action")
                self._closed_at(t0, txn)
                outbox.receipt(self.queue, txn, "hande", kind, "")
                self.assertEqual(policy.due_renotify(self.queue, t0 + 16 * 60), [])

    def test_both_strong_receipts_make_one_renotify_not_two(self) -> None:
        t0 = _kst(2026, 11, 7, 10, 0)
        ta, _ = outbox.enqueue(self.queue, "both rooms", node="node-a", tier="critical")
        self._delivered_at(t0, ta)
        outbox.receipt(self.queue, ta, "hande", "hande-ack", "7")
        self.assertEqual([r[0] for r in policy.due_renotify(self.queue, t0 + 16 * 60)], [ta])
        self.assertEqual(len(policy.make_renotify(self.queue, t0 + 16 * 60)), 1)
        self.assertEqual(policy.make_renotify(self.queue, t0 + 30 * 60), [])  # 2nd waits for 1 h
        kinds = [r["kind"] for r in outbox.lookup(self.queue, ta)["receipts"]]
        self.assertEqual(kinds.count("renotify"), 1)

    def test_tick_skips_the_round_while_another_lane_holds_the_policy_lock(self) -> None:
        # Cut-over window: both senders tick; the lock keeps them from making a second digest/re-notify.
        outbox.enqueue(self.queue, "x", tier="info")
        t0 = _kst(2026, 11, 7, 10, 0)
        ta, _ = outbox.enqueue(self.queue, "act", node="node-a", tier="action")
        self._delivered_at(t0, ta)
        now = t0 + 16 * 60
        with policy.tick_lock(self.queue) as mine:
            self.assertTrue(mine)
            with policy.tick_lock(self.queue) as other:
                self.assertFalse(other)
            self.assertEqual(policy.tick(self.queue, now), {"digest": None, "renotify": 0})
        out = policy.tick(self.queue, now)
        self.assertIsNotNone(out["digest"])
        self.assertEqual(out["renotify"], 1)
        self.assertEqual(policy.tick(self.queue, now), {"digest": None, "renotify": 0})  # sequential: idempotent
        with policy.tick_lock(self.queue) as again:
            self.assertTrue(again)  # released after each tick

    def test_resolves_marker_stops_the_chain_and_is_not_renotified_itself(self) -> None:
        key = "fw:node-a:hande:20261105T083652Z"
        new = _payload(text=f"NEW UNREACHABLE node-a channel=hande since=2026-11-05T08:36:52Z\n@fleet-alert opens={key}",
                       tier="action", record="r-new.json")
        tn, _ = rx.queue_payload(self.queue, new)
        with outbox.database(self.queue) as conn:
            body = conn.execute("SELECT body FROM alerts WHERE txn=?", (tn,)).fetchone()[0]
        self.assertNotIn("@fleet-alert", body)            # the owner never sees the marker
        self.assertIn("NEW UNREACHABLE node-a", body)
        t0 = _kst(2026, 11, 5, 17, 52)
        self._delivered_at(t0, tn)
        self.assertEqual(len(policy.make_renotify(self.queue, t0 + 15 * 60)), 1)
        rec = _payload(text=f"RECOVERED node-a channel=hande was=UNREACHABLE\n@fleet-alert resolves={key}",
                       tier="action", record="r-rec.json")
        tv, _ = rx.queue_payload(self.queue, rec)
        self._delivered_at(t0 + 30 * 60, tv)
        view = outbox.receipt_view(outbox.lookup(self.queue, tn))
        self.assertTrue(view["resolved"])
        self.assertEqual(policy.make_renotify(self.queue, t0 + 60 * 60), [])      # NEW chain stopped
        self.assertEqual(policy.make_renotify(self.queue, t0 + 30 * 60 + 16 * 60), [])  # RECOVERED never re-notified
        self.assertEqual(policy.make_renotify(self.queue, t0 + 8 * 3600), [])

    def _body(self, txn: str) -> str:
        with outbox.database(self.queue) as conn:
            return conn.execute("SELECT body FROM alerts WHERE txn=?", (txn,)).fetchone()[0]

    def _open(self, key: str, node: str = "node-a", tier: str = "action") -> str:
        txn, _ = rx.queue_payload(self.queue, _payload(node, text=f"NEW\n@fleet-alert opens={key}", tier=tier, record=f"{node}-{key}-{tier}.json"))
        return outbox.alert_id_of(self.queue, txn)

    def test_resolving_alert_names_the_open_cards_it_closes(self) -> None:
        a, b, other = self._open("k:1"), self._open("k:2", tier="critical"), self._open("k:1", node="node-b")
        notice, answered = self._open("k:1", tier="notice"), self._open("k:3")
        self.assertEqual(reply.record_reply(self.queue, "ok", answered, channel="cli", who="owner")["outcome"], "recorded")
        text = "RECOVERED\n" + "\n".join(f"@fleet-alert resolves=k:{n}" for n in (1, 2, 3, 9))
        txn, _ = rx.queue_payload(self.queue, _payload(text=text, tier="action", record="rec.json"))
        body, own = self._body(txn), outbox.alert_id_of(self.queue, txn)
        # the whole line, above the block that must stay the end of the text
        self.assertTrue(body.endswith(f"RECOVERED\n해결된 알림: #{a}, #{b}\n\n{outbox.reply_choices(own)}"), body)
        for absent in (other, notice, answered):
            self.assertNotIn(absent, body)
        again, _ = rx.queue_payload(self.queue, _payload(text=text, tier="action", record="rec2.json"))
        self.assertNotIn("해결된 알림", self._body(again))  # already resolved

    def test_resolved_line_is_left_out_of_info_rows_and_never_costs_an_alert(self) -> None:
        self._open("k:1")
        info, _ = rx.queue_payload(self.queue, _payload(text="RECOVERED\n@fleet-alert resolves=k:1", tier="info", record="i.json"))
        self.assertNotIn("해결된 알림", self._body(info))
        for n in range(16):
            self._open(f"m:{n}")
        big = "x" * (outbox.MAX_BODY_BYTES - 600)
        text = big + "".join(f"\n@fleet-alert resolves=m:{n}" for n in range(16))
        with mock.patch.object(outbox, "BODY_WITH_ID_SLACK_BYTES", -500):
            txn, _ = rx.queue_payload(self.queue, _payload(text=text, tier="action", record="big.json"))
        self.assertIn(big, self._body(txn))
        self.assertNotIn("해결된 알림", self._body(txn))

    def test_resolves_is_node_scoped_and_key_exact(self) -> None:
        key = "fw:node-a:hande:20261105T083652Z"
        ta, _ = rx.queue_payload(self.queue, _payload(text=f"NEW a\n@fleet-alert opens={key}", tier="action", record="a.json"))
        other = _payload("node-b", text=f"RECOVERED b\n@fleet-alert resolves={key}", tier="action", record="b.json")
        rx.queue_payload(self.queue, other)                                  # another node cannot close it
        rx.queue_payload(self.queue, _payload(text="RECOVERED a\n@fleet-alert resolves=fw:node-a:hande:20261105T090000Z",
                                              tier="action", record="c.json"))  # a different outage key
        self.assertFalse(outbox.receipt_view(outbox.lookup(self.queue, ta))["resolved"])
        t0 = _kst(2026, 11, 5, 12, 0)
        self._delivered_at(t0, ta)
        self.assertEqual(len([m for m in policy.make_renotify(self.queue, t0 + 16 * 60)]), 1)
        # a mixed alert (opens one, resolves another) still re-notifies — it reports a live problem
        tm, _ = rx.queue_payload(self.queue, _payload(
            text="NEW x\n@fleet-alert opens=fw:node-a:matrix:20261105T120000Z\n@fleet-alert resolves=fw:node-a:x:1",
            tier="action", record="m.json"))
        self._delivered_at(t0, tm)
        self.assertIn(tm, [r[0] for r in policy.due_renotify(self.queue, t0 + 16 * 60)])

    def test_extract_conditions(self) -> None:
        text = "head\n@fleet-alert opens=fw:a:b:1\n  @fleet-alert resolves=fw:a:b:0  \n@fleet-alert opens=fw:a:b:1\n" \
               "@fleet-alert opens=bad key\n@fleet-alert other=x\ntail"
        shown, opens, resolves = outbox.extract_conditions(text)
        self.assertEqual(shown, "head\n@fleet-alert opens=bad key\n@fleet-alert other=x\ntail")
        self.assertEqual((opens, resolves), (["fw:a:b:1"], ["fw:a:b:0"]))
        only = "@fleet-alert opens=fw:a:b:1"
        self.assertEqual(outbox.extract_conditions(only), (only, ["fw:a:b:1"], []))   # never queued empty
        many = "\n".join(f"@fleet-alert opens=k{i}" for i in range(40))
        self.assertEqual(len(outbox.extract_conditions(many)[1]), outbox.MAX_CONDITIONS)

    def test_notice_leaves_at_once_is_never_renotified_and_not_an_ok_target(self) -> None:
        # #2628: owner-personal information notices (lotto buy/result) reach both rooms now
        # without paging — immediate like action, no digest hold, no 15-min re-notify, no ok/hold.
        t0 = _kst(2026, 10, 31, 22, 0)
        tn, _ = outbox.enqueue(self.queue, "lotto result", node="node-a", tier="notice")
        aid = outbox.alert_id_of(self.queue, tn)
        self.assertEqual(outbox.lookup(self.queue, aid)["tier"], "notice")
        self.assertNotIn(tn, [row[0] for row in policy.held_info_rows(self.queue)])
        self.assertEqual(policy.pending_deliverable(self.queue)[0], tn)
        self.assertIsNone(policy.tick(self.queue, t0)["digest"])
        outbox.delivered(self.queue, tn, "$" + tn)
        with outbox.database(self.queue) as conn:
            conn.execute("UPDATE alerts SET delivered=? WHERE txn=?", (t0, tn))
        self.assertEqual(policy.make_renotify(self.queue, t0 + 16 * 60), [])
        self.assertEqual(policy.make_renotify(self.queue, t0 + 24 * 60 * 60), [])
        out = reply.record_reply(self.queue, "ok", aid, channel="hande", who="owner", ack=False)
        self.assertEqual(out["outcome"], "not-actionable")
        self.assertEqual([r["kind"] for r in outbox.lookup(self.queue, aid)["receipts"]], ["matrix-event"])

    def test_notice_tier_survives_client_and_queue_normalisation(self) -> None:
        self.assertIn("notice", R.TIERS)
        self.assertEqual(R.build_payload("n", "r", {"text": "t", "tier": "Notice"}, "t")["tier"], "notice")
        self.assertEqual(outbox.normalize_tier("NOTICE"), "notice")
        self.assertEqual(outbox.normalize_tier("page"), "info")  # still closed: unknown → info
        self.assertEqual(policy.IMMEDIATE_TIERS, ("notice", "action", "critical"))

    def test_payload_cannot_inject_derived_tiers(self) -> None:
        self.assertEqual(R.normalize_tier("digest"), "info")
        self.assertEqual(outbox.normalize_tier("renotify"), "info")
        txn, _ = outbox.enqueue(self.queue, "x", tier="digest")  # internal callers only
        self.assertEqual(outbox.lookup(self.queue, txn)["tier"], "digest")

    def test_tick_never_raises(self) -> None:
        out = policy.tick(Path("relative/not/allowed"), _kst(2026, 10, 27, 9, 0))
        self.assertEqual(out, {"digest": None, "renotify": 0})


class ReplyTest(_Base):
    """#2413 stage 3: deterministic ok/hold <id> → reply receipt + ack row; re-notify stops."""

    def test_parse_is_exact_and_case_insensitive(self) -> None:
        self.assertEqual(reply.parse_reply("ok p3tw6n"), ("ok", "p3tw6n"))
        self.assertEqual(reply.parse_reply("  HOLD #P3TW6N \n"), ("hold", "p3tw6n"))
        for bad in ("ok", "ok p3tw6", "ok p3tw6n please", "okay p3tw6n", "ok p3tw6n; rm -rf /", "⏰ 재통지 #p3tw6n ok p3tw6n", 123, None, "x" * 80):
            self.assertIsNone(reply.parse_reply(bad), bad)

    def test_record_reply_writes_receipt_and_ack_row_once(self) -> None:
        txn, _ = outbox.enqueue(self.queue, "look", node="node-a", tier="action")
        aid = outbox.alert_id_of(self.queue, txn)
        outbox.delivered(self.queue, txn, "$e")
        out = reply.record_reply(self.queue, "ok", aid, channel="matrix", who="@owner:hs", now=_kst(2026, 10, 27, 17, 5))
        self.assertEqual(out["outcome"], "recorded")
        info = outbox.lookup(self.queue, aid)
        self.assertEqual([(r["channel"], r["kind"], r["ref"]) for r in info["receipts"]][1], ("reply", "reply", "ok:matrix:@owner:hs"))
        ack = outbox.lookup(self.queue, out["ack_txn"])
        self.assertEqual((ack["tier"], ack["event"]), ("ack", "FleetAlertReply"))
        with outbox.database(self.queue) as conn:
            body = conn.execute("SELECT body FROM alerts WHERE txn=?", (out["ack_txn"],)).fetchone()[0]
        self.assertRegex(body, rf"^#[0-9a-z]{{6}} ✅ #{aid} ok 접수 17:05 — @owner:hs \(matrix\) · 재통지 중지$")
        self.assertEqual(policy.pending_deliverable(self.queue)[0], out["ack_txn"])  # ack leaves at once
        again = reply.record_reply(self.queue, "hold", aid, channel="hande", who="owner-web-87576b")
        self.assertEqual(again["outcome"], "already")
        self.assertEqual(sum(1 for r in outbox.lookup(self.queue, aid)["receipts"] if r["channel"] == "reply"), 1)
        # the reply stops the 15-minute re-notify
        with outbox.database(self.queue) as conn:
            conn.execute("UPDATE alerts SET delivered=? WHERE txn=?", (_kst(2026, 10, 27, 10, 0), txn))
        self.assertEqual(policy.make_renotify(self.queue, _kst(2026, 10, 27, 11, 0)), [])

    def test_unknown_and_not_actionable_outcomes(self) -> None:
        out = reply.record_reply(self.queue, "ok", "zzzzzz", channel="matrix", who="@owner:hs")
        self.assertEqual(out["outcome"], "unknown")
        with outbox.database(self.queue) as conn:
            self.assertIn("❓ #zzzzzz", conn.execute("SELECT body FROM alerts WHERE txn=?", (out["ack_txn"],)).fetchone()[0])
        tinfo, _ = outbox.enqueue(self.queue, "quiet", tier="info")
        out = reply.record_reply(self.queue, "ok", outbox.alert_id_of(self.queue, tinfo), channel="matrix", who="@owner:hs")
        self.assertEqual(out["outcome"], "not-actionable")
        self.assertEqual(reply.record_reply(self.queue, "nope", "p3tw6n", channel="matrix", who="x")["outcome"], "invalid")
        self.assertIsNone(reply.handle_text(self.queue, "just chatting", channel="matrix", who="@owner:hs"))

    def test_hande_sender_device_and_actor_rule(self) -> None:
        self.assertEqual(reply.hande_sender_device("@owner-web-87576b:hande"), "owner-web-87576b")
        self.assertIsNone(reply.hande_sender_device("@owner:matrix.example"))
        self.assertEqual(reply.actor_of("owner-web-87576b"), "owner")
        self.assertEqual(reply.actor_of("fleet-bot"), "fleet")



class ReplyChoiceCardTest(_Base):
    """#2700: action/critical alerts and re-notifies end with an ok/hold block 한데 draws as a card."""

    def _body(self, txn: str) -> str:
        with outbox.database(self.queue) as conn:
            return conn.execute("SELECT body FROM alerts WHERE txn=?", (txn,)).fetchone()[0]

    def test_card_line_parses_like_the_typed_reply(self) -> None:
        self.assertEqual(reply.parse_reply("1. ok p3tw6n"), ("ok", "p3tw6n"))
        self.assertEqual(reply.parse_reply("  2) HOLD #P3TW6N\n"), ("hold", "p3tw6n"))
        for bad in ("1. ok p3tw6n\n2. hold p3tw6n", "123. ok p3tw6n", "1.ok p3tw6n", "1. ok p3tw6n please", "- ok p3tw6n"):
            self.assertIsNone(reply.parse_reply(bad), bad)

    def test_recommended_tag_after_the_marker_parses(self) -> None:
        # an agent relays the card as ``1. (권장) ok <id>`` (#2782) and the owner echoes it back
        self.assertEqual(reply.parse_reply("1. (권장) ok p3tw6n"), ("ok", "p3tw6n"))
        self.assertEqual(reply.parse_reply("2) (recommended) HOLD #P3TW6N"), ("hold", "p3tw6n"))
        self.assertEqual(reply.parse_reply("(권장) ok p3tw6n"), ("ok", "p3tw6n"))
        for bad in ("1. ok p3tw6n (권장)", "1. (권장)(권장) ok p3tw6n", "1. (권장)ok p3tw6n", "(권장) 1. ok p3tw6n",
                    "1. (추천) ok p3tw6n", "1. (권장) ok p3tw6n — 확인만", "1. (권장) ok p3tw6n\n2. hold p3tw6n"):
            self.assertIsNone(reply.parse_reply(bad), bad)

    def _alert(self, aid: str) -> str:
        return f"[node-a] #{aid} 🔔 ccc-node [DetachedJob]\n등급: action\n\n❌ 분리 작업 종료 EXIT=3\n\n{outbox.reply_choices(aid)}"

    def test_quoted_card_answer_parses_on_its_body(self) -> None:
        # #3173: since family-messenger#1039 §10 a card answer carries a quote head (raw, bot miss) ...
        self.assertEqual(reply.parse_reply("> 플릿봇 #3221: [답변 필요] 하나만 선택 · 2개\n\n1. ok skr7mu"), ("ok", "skr7mu"))
        self.assertEqual(reply.parse_reply("> [답변 필요] 하나만 선택 · 2개\n\nhold #SKR7MU"), ("hold", "skr7mu"))
        # ... or the bot's expansion with the whole original alert, whose own choice lines are not the answer
        expanded = f"[답장 대상 #3221 · fleet]\n{self._alert('skr7mu')}\n\n"
        self.assertEqual(reply.parse_reply(expanded + "1. ok skr7mu"), ("ok", "skr7mu"))
        self.assertEqual(reply.parse_reply(expanded + "2. hold skr7mu"), ("hold", "skr7mu"))
        self.assertEqual(reply.parse_reply(expanded + "(권장) ok skr7mu\n"), ("ok", "skr7mu"))

    def test_quoted_original_is_never_read_as_the_answer(self) -> None:
        expanded = f"[답장 대상 #3221 · fleet]\n{self._alert('skr7mu')}\n\n"
        for body in ("답변 안 함", "2", "ok", "고마워", "ok skr7mu please", "x" * 80, "ok skr7mu\n\n확인만"):
            self.assertIsNone(reply.parse_reply(expanded + body), body)
        for bad in (
            "> 1. ok skr7mu\n\n그냥 메모",        # an ok line in the quote head is not the answer
            "> 플릿봇 #3221: 요약\nok skr7mu",      # no blank line after the head
            "> a\n> b\n\nok skr7mu",               # two head lines: not a 한데 quote
            "> \n\nok skr7mu",                     # empty head
            "[답장 대상 #3221 · fleet]\nok skr7mu",  # expansion without the body gap
            "[답장 대상 #x · fleet]\n원문\n\nok skr7mu",  # not the bot's header
            f"{self._alert('skr7mu')}\n\nok skr7mu",  # an alert pasted without a quote head stays one blob
        ):
            self.assertIsNone(reply.parse_reply(bad), bad)
        self.assertEqual(reply.reply_body("ok skr7mu"), "ok skr7mu")  # unquoted text is untouched

    def test_choice_block_items_round_trip_through_the_parser(self) -> None:
        block = outbox.reply_choices("p3tw6n")
        lines = block.split("\n")
        self.assertEqual(lines[0], "[답변 필요] 하나만 선택")
        self.assertEqual([reply.parse_reply(x) for x in lines[1:]], [("ok", "p3tw6n"), ("hold", "p3tw6n")])

    def test_action_and_critical_alerts_end_with_the_block_info_does_not(self) -> None:
        for tier, want in (("action", True), ("critical", True), ("info", False)):
            txn, _ = rx.queue_payload(self.queue, _payload(tier=tier, record=f"{tier}.json"), None)
            aid = outbox.alert_id_of(self.queue, txn)
            body = self._body(txn)
            self.assertTrue(body.startswith(f"[node-a] #{aid} 🔔 formatted"), body)
            self.assertEqual(body.endswith(f"\n\n{outbox.reply_choices(aid)}"), want, tier)

    def test_near_limit_action_text_still_fits_with_prefix_and_block(self) -> None:
        text = "가" * (outbox.MAX_BODY_BYTES // 3)
        txn, _ = rx.queue_payload(self.queue, _payload(text=text, tier="action", record="big.json"), None)
        self.assertTrue(self._body(txn).endswith(outbox.reply_choices(outbox.alert_id_of(self.queue, txn))))

    def test_renotify_ends_with_the_block_for_the_original_alert(self) -> None:
        t0 = _kst(2026, 11, 6, 9, 0)
        ta, _ = outbox.enqueue(self.queue, "look", node="node-a", tier="action")
        outbox.delivered(self.queue, ta, "$" + ta)
        with outbox.database(self.queue) as conn:
            conn.execute("UPDATE alerts SET delivered=? WHERE txn=?", (t0, ta))
        made = policy.make_renotify(self.queue, t0 + 16 * 60)
        self.assertEqual(len(made), 1)
        aid = outbox.alert_id_of(self.queue, ta)
        body = self._body(made[0])
        self.assertIn(f"`ok {aid}` 또는 `hold {aid}`로 답하면 멈춥니다(남은 재통지 2회)", body)
        self.assertTrue(body.endswith(f"\n\n{outbox.reply_choices(aid)}"), body)


class ReportLayoutTest(_Base):
    """#3064: a ccc-node spool notice is stored as header / item line (tier · KST time) / blank / content."""

    HEAD = "🔔 ccc-node [AgentCronRun] · node-a"

    def _body(self, txn: str) -> str:
        with outbox.database(self.queue) as conn:
            return conn.execute("SELECT body FROM alerts WHERE txn=?", (txn,)).fetchone()[0]

    def _notice(self, content: str, ts: str, shown_ts: str, **over) -> dict:
        data = {"event": "AgentCronRun", "node": "node-a", "text": content, "ts": ts}
        return _payload(text=f"{self.HEAD}\n{content}\n{shown_ts}", ts=ts, raw=data, event="AgentCronRun", **over)

    def test_layout_moves_the_time_under_the_header_and_names_the_tier(self) -> None:
        got = rx.report_layout(f"{self.HEAD}\nfailed\nexitCode=127\n2026-12-07 09:00:00+0900", "notice", "2026-12-07T00:00:00Z")
        self.assertEqual(got, f"{self.HEAD}\n등급: notice · 시각: 2026-12-07 09:00:00 KST\n\nfailed\nexitCode=127")
        # An older bridge prints the raw UTC stamp; the same instant is still recognised.
        got = rx.report_layout(f"{self.HEAD}\nfailed\n2026-12-07T00:00:00Z", "action", "2026-12-07T00:00:00Z")
        self.assertEqual(got, f"{self.HEAD}\n등급: action · 시각: 2026-12-07 09:00:00 KST\n\nfailed")

    def test_layout_keeps_what_it_cannot_prove(self) -> None:
        # A trailing timestamp that is another instant is content, not the record's ts.
        text = f"{self.HEAD}\nwindow ends\n2026-12-08 09:00:00+0900"
        self.assertEqual(rx.report_layout(text, "info", "2026-12-07T00:00:00Z"),
                         f"{self.HEAD}\n등급: info · 시각: 2026-12-07 09:00:00 KST\n\nwindow ends\n2026-12-08 09:00:00+0900")
        # No usable ts (missing, naive, garbage): tier only, and the text's own last line stays.
        for ts in (None, "", "2026-12-07 09:00:00", "soon"):
            self.assertEqual(rx.report_layout(f"{self.HEAD}\nx\n2026-12-07 09:00:00", "info", ts),
                             f"{self.HEAD}\n등급: info\n\nx\n2026-12-07 09:00:00", ts)
        # Header only (no content): two lines, no trailing blank.
        self.assertEqual(rx.report_layout(self.HEAD, "info", "2026-12-07T00:00:00Z"),
                         f"{self.HEAD}\n등급: info · 시각: 2026-12-07 09:00:00 KST")

    def test_text_without_a_notice_header_is_unchanged(self) -> None:
        for text in ("🔔 formatted", "plain text\n2026-12-07T00:00:00Z", "NEW a\nline", "🔔 ccc-node no bracket"):
            self.assertEqual(rx.report_layout(text, "action", "2026-12-07T00:00:00Z"), text)

    def test_queued_body_keeps_first_line_and_reply_block(self) -> None:
        txn, _ = rx.queue_payload(self.queue, self._notice("failed", "2026-12-07T00:00:00Z", "2026-12-07 09:00:00+0900",
                                                           tier="action", record="a.json"), None)
        aid = outbox.alert_id_of(self.queue, txn)
        self.assertEqual(self._body(txn), f"[node-a] #{aid} {self.HEAD}\n등급: action · 시각: 2026-12-07 09:00:00 KST\n\nfailed"
                                          f"\n\n{outbox.reply_choices(aid)}")

    def test_condition_lines_are_still_removed_and_recorded(self) -> None:
        key = "fw:node-a:hande:20261207T000000Z"
        txn, _ = rx.queue_payload(self.queue, self._notice(f"down\n@fleet-alert opens={key}", "2026-12-07T00:00:00Z",
                                                           "2026-12-07 09:00:00+0900", tier="action", record="c.json"), None)
        body = self._body(txn)
        self.assertNotIn("@fleet-alert", body)
        self.assertIn("등급: action · 시각: 2026-12-07 09:00:00 KST\n\ndown\n\n", body)
        with outbox.database(self.queue) as conn:
            self.assertEqual(conn.execute("SELECT role, key FROM conditions WHERE txn=?", (txn,)).fetchall(), [("opens", key)])

    def test_over_the_stored_limit_the_nodes_own_text_is_kept(self) -> None:
        # A full-size text plus a long node label: the node's own text still fits the stored-body limit,
        # the laid-out one (item line added) does not — the alert is kept as the node sent it.
        ts, shown = "2026-12-07T00:00:00Z", "2026-12-07 09:00:00+0900"
        content = "x" * (outbox.MAX_BODY_BYTES - len(f"{self.HEAD}\n\n{shown}".encode()))
        f = self.root / "labels.json"
        f.write_text(json.dumps({"node-a": "L" * 170}), encoding="utf-8")
        payload = self._notice(content, ts, shown, tier="action", record="big.json")
        self.assertEqual(len(payload["text"].encode()), outbox.MAX_BODY_BYTES)
        txn, _ = rx.queue_payload(self.queue, payload, rx.NodeLabels(f))
        aid = outbox.alert_id_of(self.queue, txn)
        limit = outbox.MAX_BODY_BYTES + outbox.BODY_WITH_ID_SLACK_BYTES
        tail = f"\n\n{outbox.reply_choices(aid)}"
        laid_out = f"[{'L' * 170}] #{aid} {rx.report_layout(payload['text'], 'action', ts)}{tail}"
        self.assertGreater(len(laid_out.encode()), limit)          # the case this test is about
        self.assertEqual(self._body(txn), f"[{'L' * 170}] #{aid} {payload['text']}{tail}")
        # Control: the same text with a short label has room for the item line.
        short = self._notice(content, ts, shown, tier="action", record="big2.json")
        txn2, _ = rx.queue_payload(self.queue, short, None)
        self.assertIn("\n등급: action · 시각: 2026-12-07 09:00:00 KST\n\n", self._body(txn2))

    def test_digest_summary_is_the_content_line_not_the_item_line(self) -> None:
        old = "[노드A] #h3g9l4 🔔 ccc-node [AgentCronRun] · node-a\nagent-cron task x finished with execution status=success\n2026-12-07 09:00:00+0900"
        new = ("[노드A] #h3g9l4 🔔 ccc-node [AgentCronRun] · node-a\n등급: info · 시각: 2026-12-07 09:00:00 KST\n\n"
               "agent-cron task x finished with execution status=success")
        self.assertEqual(policy.digest_item("h3g9l4", new), policy.digest_item("h3g9l4", old))
        self.assertEqual(policy.digest_item("h3g9l4", new)[0], "#h3g9l4 노드A agent-cron task x finished with execution status=success")
        # The receiver's item line and the digest's noise rule stay in step for every tier, with and without a time.
        for tier in R.TIERS:
            for ts in ("2026-12-07T00:00:00Z", None):
                item = rx.report_layout(self.HEAD, tier, ts).split("\n")[1]
                self.assertRegex(item, policy._NOISE_RE, item)


if __name__ == "__main__":
    unittest.main()
