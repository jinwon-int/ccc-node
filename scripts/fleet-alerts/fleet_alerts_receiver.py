"""Fleet alert relay receiver (#2182): signed POST from each node's bridge → owner-only queue.

Runs on the relay host (Tailscale-internal bind). Each node's Matrix spool
notifier in relay mode (``CCC_PUSH_FLEET_RELAY_URL``) posts one
``ccc.fleet-alert.v1`` record at a time with ``X-Fleet-Node`` /
``X-Fleet-Timestamp`` / ``X-Fleet-Signature`` (bridge/core/fleet_alert_relay).
This receiver:

- knows a node only through ``<secrets-dir>/<node>`` — an owner-only (0600)
  file holding that node's shared secret. The directory listing *is* the
  allowlist; adding/rotating a node needs no restart and no config edit.
- verifies the HMAC in constant time, rejects timestamps outside ``--skew``
  seconds, and refuses bodies over ``--max-body`` bytes before parsing;
- requires the payload's ``node`` to equal the signed header node, so one
  node can never speak for another;
- queues the already-formatted ``text`` for the Matrix sender with a
  fingerprint of ``node + record`` — a node that retries after a lost 2xx
  gets ``202 duplicate`` instead of a second room message.

Status codes mirror the client contract: 202 accepted; 401 (signature /
timestamp / headers) and 403 (unknown node) and 400 (payload) are final for
that record; 413 for oversize; 503 when the queue cannot be written (the
node keeps the record and retries). Logs never contain alert bodies.

Receipt read-back (#2137, a2a-nexus#2317): ``GET /v1/receipts/<alertId|txn>``
signed the same way over ``"GET <path>"``. A node reads **only the alerts it
posted itself** — another node's alert and an unknown id are both ``404``
(no existence leak) — and gets ``fleet_alerts_outbox.receipt_view`` (tier,
``notified``, the owner's ``ok``/``hold`` reply, re-notify/digest flags; never
the text, event ids or device ids). Being allowed to read is the same thing
as being allowed to post: a secret file under ``<secrets-dir>``.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_alerts_outbox as outbox  # noqa: E402

from telegram_bot.core.fleet_alert_relay import (  # noqa: E402
    ACCEPTED_SCHEMAS,
    ALERT_KEY_RE,
    ALERTS_PATH,
    NODE_HEADER,
    RECEIPTS_PATH,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    canonical_get,
    normalize_tier,
    read_secret,
    verify,
)

HEALTH_PATH = "/healthz"
NODE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
DEFAULT_SKEW_S = 300
DEFAULT_MAX_BODY = 65_536
log = logging.getLogger("fleet-alerts-receiver")


@dataclass(frozen=True)
class Decision:
    status: int
    reason: str
    node: str = ""
    payload: Optional[dict] = None


def node_secret(secrets_dir: Path, node: str) -> Optional[str]:
    """The node's secret, or ``None`` when the node is unknown or its file is unsafe."""
    if not NODE_RE.match(node):
        return None
    try:
        return read_secret(secrets_dir / node)
    except (FileNotFoundError, ValueError, OSError):
        return None


def check_signature(
    headers: Mapping[str, str],
    signed: bytes,
    *,
    secrets_dir: Path,
    now: float,
    skew: float = DEFAULT_SKEW_S,
) -> Decision:
    """Who signed ``signed`` — ``Decision(202, "ok", node)`` or the 401/403 refusal.

    ``signed`` is the POST body, or :func:`canonical_get` of the path for a GET.
    """
    node = (headers.get(NODE_HEADER) or "").strip()
    ts_raw = (headers.get(TIMESTAMP_HEADER) or "").strip()
    sig = (headers.get(SIGNATURE_HEADER) or "").strip()
    if not node or not ts_raw or not sig:
        return Decision(401, "missing-headers")
    if not NODE_RE.match(node):
        return Decision(403, "bad-node")
    secret = node_secret(secrets_dir, node)
    if secret is None:
        return Decision(403, "unknown-node", node)
    try:
        ts = int(ts_raw)
    except ValueError:
        return Decision(401, "bad-timestamp", node)
    if abs(now - ts) > skew:
        return Decision(401, "stale-timestamp", node)
    if not verify(secret, ts, signed, sig):
        return Decision(401, "bad-signature", node)
    return Decision(202, "ok", node)


def check_request(
    headers: Mapping[str, str],
    body: bytes,
    *,
    secrets_dir: Path,
    now: float,
    skew: float = DEFAULT_SKEW_S,
    max_body: int = DEFAULT_MAX_BODY,
) -> Decision:
    """Pure admission check: headers + raw body → ``Decision`` (no I/O but the secret file)."""
    if len(body) > max_body:
        return Decision(413, "oversize")
    who = check_signature(headers, body, secrets_dir=secrets_dir, now=now, skew=skew)
    if who.status != 202:
        return who
    node = who.node
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return Decision(400, "bad-json", node)
    if not isinstance(payload, dict) or payload.get("schema") not in ACCEPTED_SCHEMAS:
        return Decision(400, "bad-schema", node)
    if payload.get("node") != node:
        return Decision(400, "node-mismatch", node)
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > outbox.MAX_BODY_BYTES:
        return Decision(400, "bad-text", node)
    return Decision(202, "ok", node, payload)


class NodeLabels:
    """``{node: display name}`` from a node-local JSON file, re-read when it changes.

    The relay host keeps fleet display names (agent names the owner knows)
    outside the repo on purpose; the file is optional and a missing/invalid
    file just means the node id is shown.
    """

    def __init__(self, path: Optional[Path]) -> None:
        self.path = path
        self._mtime: Optional[float] = None
        self._labels: dict[str, str] = {}

    def _reload(self) -> None:
        if self.path is None:
            return
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            self._labels, self._mtime = {}, None
            return
        if mtime == self._mtime:
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self._labels = {str(k): str(v) for k, v in data.items() if isinstance(v, str) and v.strip()}
            self._mtime = mtime
        except (OSError, ValueError, AttributeError):
            log.warning("node label file unreadable; showing node ids")
            self._labels, self._mtime = {}, None

    def label(self, node: str) -> str:
        self._reload()
        return self._labels.get(node) or node


# ---- report layout (#3064) -------------------------------------------------
_KST = timezone(timedelta(hours=9))
# First line of a ccc-node spool notice (``PushNotifier._format``): "🔔 ccc-node [Event]" + optional " · node".
_NOTICE_HEAD_RE = re.compile(r"^🔔 \S+ \[[^\]\n]+\](?: · \S+)?$")
# A line that is nothing but an ISO-like timestamp (the notice's trailing ``ts`` line).
_TS_LINE_RE = re.compile(r"^\d{4}-\d\d-\d\d[T ][\d:.]+(?:Z|[+-]\d\d:?\d\d)?$")


def _instant(value: object) -> Optional[datetime]:
    """A timezone-aware ISO-8601 string as a datetime, else None (a naive value is not an instant)."""
    raw = value.strip() if isinstance(value, str) else ""
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def report_layout(text: str, tier: str, ts: object) -> str:
    """Lay a ccc-node spool notice out as a small report (#3064).

    ``🔔 ccc-node [Event] · node`` / content… / ``<ts>`` becomes header / ``등급: <tier> · 시각: <KST>`` /
    blank / content…, so an alert the owner forwards to a node's room says how urgent it is and when it
    happened before the (possibly long) output. The header line is kept byte for byte — alert-refs-v1 and
    the digest read it. The trailing timestamp line is dropped only when it is the same instant as the
    record's ``ts`` (that value moves into the item line). A text that does not start with a notice header
    is returned unchanged, and nothing is added that the record did not carry.
    """
    lines = text.split("\n")
    head = lines[0].rstrip()
    if not _NOTICE_HEAD_RE.match(head):
        return text
    when = _instant(ts)
    rest = lines[1:]
    while rest and not rest[-1].strip():
        rest.pop()
    if when is not None and rest and _TS_LINE_RE.match(rest[-1].strip()) and _instant(rest[-1]) == when:
        rest.pop()
    while rest and not rest[-1].strip():
        rest.pop()
    while rest and not rest[0].strip():
        rest.pop(0)
    item = f"등급: {tier}" + (f" · 시각: {when.astimezone(_KST):%Y-%m-%d %H:%M:%S} KST" if when is not None else "")
    return "\n".join([head, item] + ([""] + rest if rest else []))


def queue_payload(queue_dir: Path, payload: dict, labels: Optional[NodeLabels] = None) -> tuple[str, bool]:
    node = str(payload.get("node") or "")
    # #2674: `@fleet-alert opens=/resolves=` lines are for the queue, not the owner.
    text, opens, resolves = outbox.extract_conditions(payload["text"])
    label = labels.label(node) if labels is not None else node
    # First line: "[sender] #<id> …" — the owner quotes the id back (ok/hold <id>, #2413).
    prefix = f"[{label}] " if label else ""
    key = str(payload.get("record") or payload.get("dedup") or "")
    fp = outbox.fingerprint(node, key) if key else None
    tier = normalize_tier(payload.get("tier"))
    # #2700: action/critical alerts take an ok/hold reply → end with the choice
    # block so 한데 shows it as a card (info rows take no reply).
    choices = tier in ("action", "critical")
    # #3064: the stored text is the report layout; the queue row's own ``text`` (dedup, validation) stays the node's.
    shown = report_layout(text, tier, payload.get("ts"))
    limit = outbox.MAX_BODY_BYTES + outbox.BODY_WITH_ID_SLACK_BYTES
    # family-messenger#1269: name the alerts this one resolves, so their cards close. An info row
    # reaches the room only inside the daily digest, where the app does not read the line.
    closes = outbox.resolved_line(queue_dir, node, resolves) if resolves and tier != "info" else ""

    def body_with_id(alert_id: str) -> str:
        def final(body: str) -> str:
            return f"{prefix}#{alert_id} {body}" + (f"\n\n{outbox.reply_choices(alert_id)}" if choices else "")

        # Added lines must never cost an alert: over the stored-body limit, keep the node's own text.
        for body in ([f"{shown}\n{closes}"] if closes else []) + [shown]:
            laid_out = final(body)
            if len(laid_out.encode("utf-8")) <= limit:
                return laid_out
        return final(text)

    txn, dup = outbox.enqueue(
        queue_dir,
        text,
        node=node,
        event=str(payload.get("event") or ""),
        fingerprint=fp,
        tier=tier,
        body_with_id=body_with_id,
    )
    if not dup and (opens or resolves):
        closed = outbox.record_conditions(queue_dir, txn, node, opens, resolves)
        log.info("conditions node=%s txn=%s opens=%d resolves=%d resolved=%d",
                 node, txn, len(opens), len(resolves), closed)
    return txn, dup


class Receiver:
    """Request handling without the HTTP plumbing, so it can be unit-tested directly."""

    def __init__(
        self,
        *,
        secrets_dir: Path,
        queue_dir: Path,
        skew: float = DEFAULT_SKEW_S,
        max_body: int = DEFAULT_MAX_BODY,
        clock: Callable[[], float] = time.time,
        labels: Optional[NodeLabels] = None,
    ) -> None:
        self.secrets_dir = secrets_dir
        self.queue_dir = queue_dir
        self.skew = skew
        self.max_body = max_body
        self.clock = clock
        self.labels = labels

    def handle(self, method: str, path: str, headers: Mapping[str, str], body: bytes) -> tuple[int, dict]:
        if method == "GET" and path == HEALTH_PATH:
            return 200, {"ok": True}
        if method == "GET" and path.startswith(RECEIPTS_PATH + "/"):
            return self.receipt(path, headers)
        if method != "POST" or path != ALERTS_PATH:
            return 404, {"error": "not-found"}
        d = check_request(
            headers, body, secrets_dir=self.secrets_dir, now=self.clock(), skew=self.skew, max_body=self.max_body
        )
        if d.status != 202:
            log.warning("refused node=%s reason=%s status=%d", d.node or "?", d.reason, d.status)
            return d.status, {"error": d.reason}
        assert d.payload is not None
        try:
            txn, dup = queue_payload(self.queue_dir, d.payload, self.labels)
        except Exception as exc:  # queue unsafe/unwritable → node keeps the record
            log.error("queue failure node=%s reason=%s", d.node, exc.__class__.__name__)
            return 503, {"error": "queue-unavailable"}
        alert_id = outbox.alert_id_of(self.queue_dir, txn)
        tier = normalize_tier(d.payload.get("tier"))
        log.info("accepted node=%s event=%s txn=%s alert=%s tier=%s duplicate=%s",
                 d.node, d.payload.get("event", ""), txn, alert_id, tier, dup)
        return 202, {"accepted": True, "txn": txn, "duplicate": dup, "alertId": alert_id, "tier": tier}

    def receipt(self, path: str, headers: Mapping[str, str]) -> tuple[int, dict]:
        """``GET /v1/receipts/<key>`` → the signing node's own alert receipt view (#2137)."""
        who = check_signature(headers, canonical_get(path), secrets_dir=self.secrets_dir, now=self.clock(), skew=self.skew)
        if who.status != 202:
            log.warning("receipt refused node=%s reason=%s status=%d", who.node or "?", who.reason, who.status)
            return who.status, {"error": who.reason}
        key = path[len(RECEIPTS_PATH) + 1:]
        if not ALERT_KEY_RE.match(key):
            return 400, {"error": "bad-key"}
        try:
            info = outbox.lookup(self.queue_dir, key)
        except Exception as exc:
            log.error("receipt lookup failure node=%s reason=%s", who.node, exc.__class__.__name__)
            return 503, {"error": "queue-unavailable"}
        if info is None or info.get("node") != who.node:
            # Unknown id and another node's alert look the same from outside.
            log.info("receipt miss node=%s key=%s", who.node, key)
            return 404, {"error": "unknown"}
        view = outbox.receipt_view(info)
        log.info("receipt read node=%s alert=%s notified=%s reply=%s",
                 who.node, view["alert_id"], view["notified"], (view["reply"] or {}).get("decision"))
        return 200, view


def make_handler(receiver: Receiver) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "fleet-alerts/1"
        sys_version = ""

        def _reply(self, status: int, obj: dict) -> None:
            data = json.dumps(obj).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> Optional[bytes]:
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return None
            if n < 0 or n > receiver.max_body:
                return None
            return self.rfile.read(n)

        def do_GET(self) -> None:  # noqa: N802
            status, obj = receiver.handle("GET", self.path, self.headers, b"")
            self._reply(status, obj)

        def do_POST(self) -> None:  # noqa: N802
            body = self._body()
            if body is None:
                self._reply(413, {"error": "oversize"})
                return
            status, obj = receiver.handle("POST", self.path, self.headers, body)
            self._reply(status, obj)

        def log_message(self, *args: Any) -> None:  # body-free logging is done by Receiver
            pass

    return Handler


def serve(receiver: Receiver, host: str, port: int) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), make_handler(receiver))
    httpd.daemon_threads = True
    return httpd


def _parse_bind(value: str) -> tuple[str, int]:
    host, _, port = value.rpartition(":")
    if not host or not port.isdigit():
        raise argparse.ArgumentTypeError("--bind must be host:port")
    return host, int(port)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bind", type=_parse_bind, default=("127.0.0.1", 8795), help="host:port (default 127.0.0.1:8795)")
    parser.add_argument(
        "--secrets-dir", dest="nodes_dir", required=True, type=Path, help="directory of <node> secret files (0600)"
    )
    parser.add_argument("--queue", required=True, type=Path, help="owner-only queue directory shared with the sender")
    parser.add_argument("--skew", type=float, default=DEFAULT_SKEW_S, help="max |now - X-Fleet-Timestamp| in seconds")
    parser.add_argument("--max-body", type=int, default=DEFAULT_MAX_BODY)
    parser.add_argument(
        "--labels", type=Path, default=None,
        help="optional JSON {node: display name}; the name is prefixed as '[name] ' to every alert",
    )
    args = parser.parse_args(argv)
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if not args.nodes_dir.is_dir():
        # The directory path is not sensitive (its *contents* are, and are never logged).
        log.error("node key directory missing (--secrets-dir)")
        return 2
    outbox.pending_count(args.queue)  # fail fast on an unsafe queue directory
    receiver = Receiver(
        secrets_dir=args.nodes_dir, queue_dir=args.queue, skew=args.skew, max_body=args.max_body,
        labels=NodeLabels(args.labels),
    )
    host, port = args.bind
    httpd = serve(receiver, host, port)
    log.info("fleet alert receiver listening on %s:%d", host, port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
