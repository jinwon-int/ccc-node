"""Owner-only durable queue shared by the fleet alert receiver and the Matrix sender (#2182).

Same shape as the card-alert outbox that has run on the relay host since
2026-09-18: one SQLite file in a 0700 directory, opened through a directory
fd with symlink/hardlink/ownership checks, an exclusive flock around every
transaction, and a stable per-alert transaction id so a timeout or restart
never produces a duplicate Matrix event. Alert bodies are wiped on delivery
(metadata stays for audit) so the queue is not a second indefinite archive.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Optional

MAX_BODY_BYTES = 16_000
# Room the caller's ``body_with_id`` may add on top of a validated body: the
# ``[sender] #<id>`` prefix and, for action/critical rows, the reply choice
# block (#2700).
BODY_WITH_ID_SLACK_BYTES = 256

# #2700: a reply choice block under the agent-choices answer-needed header, so
# 「한데」 renders ``ok``/``hold`` as a single-choice card. The card sends one
# ``1. ok <id>`` line, which ``fleet_alerts_reply.parse_reply`` accepts like the
# typed ``ok <id>``. Matrix shows it as a plain numbered list.
REPLY_CHOICE_HEADER = "[답변 필요] 하나만 선택"


def reply_choices(alert_id: str) -> str:
    """The ``ok``/``hold`` choice block for one alert id (no leading blank line)."""
    return f"{REPLY_CHOICE_HEADER}\n1. ok {alert_id}\n2. hold {alert_id}"
DEFAULT_DEDUP_WINDOW_S = 900.0
# Contract v2 (#2413): every alert carries a short id the owner can quote back
# (``ok <id>`` / ``hold <id>``) and a tier; each channel records a delivery
# receipt. A "strong" receipt is a channel acknowledgement that the message is
# in the room; "socket-write" (the hande lane's hand-off to the relay bot) is
# weak until the bot's notice_ack replaces it with "hande-ack" (family-messenger#703).
# ``notified`` means at least one strong one.
# ``notice`` (#2628): immediate + 「한데」 mirror like action, but no re-notify and no ok/hold.
TIERS = ("info", "notice", "action", "critical")
# Derived rows the policy module creates (never accepted from a node payload —
# the receiver normalises payload tiers with the closed TIERS set).
INTERNAL_TIERS = ("digest", "renotify", "ack")
DEFAULT_TIER = "info"
ALERT_ID_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"
ALERT_ID_LEN = 6
STRONG_RECEIPT_KINDS = ("matrix-event", "hande-ack")


def _file(fd: int, name: str) -> int:
    result = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=fd)
    try:
        info = os.fstat(result)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("unsafe queue file")
        os.fchmod(result, 0o600)
        return result
    except BaseException:
        os.close(result)
        raise


def _directory(path: os.PathLike | str) -> int:
    p = Path(path)
    if not p.is_absolute() or ".." in p.parts:
        raise ValueError("absolute private queue directory required")
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        parts = p.parts[1:]
        for i, part in enumerate(parts):
            if i == len(parts) - 1:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("queue directory must be owned and mode 0700")
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def database(root: os.PathLike | str) -> Iterator[sqlite3.Connection]:
    fd = _directory(root)
    lock = None
    conn = None
    try:
        lock = _file(fd, "queue.lock")
        fcntl.flock(lock, fcntl.LOCK_EX)
        dbfd = _file(fd, "queue.sqlite3")
        os.close(dbfd)
        for name in ("queue.sqlite3-journal", "queue.sqlite3-wal", "queue.sqlite3-shm"):
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise ValueError("unsafe queue sidecar")
        conn = sqlite3.connect(f"/proc/self/fd/{fd}/queue.sqlite3", timeout=5)
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS alerts (
            txn TEXT PRIMARY KEY, body TEXT NOT NULL, created REAL NOT NULL, fingerprint TEXT,
            node TEXT NOT NULL DEFAULT '', event TEXT NOT NULL DEFAULT '',
            delivered REAL, event_id TEXT, attempts INTEGER NOT NULL DEFAULT 0)"""
        )
        _migrate_v2(conn)
        conn.commit()
        yield conn
        conn.commit()
    finally:
        if conn is not None:
            conn.close()
        if lock is not None:
            os.close(lock)
        os.close(fd)


def _migrate_v2(conn: sqlite3.Connection) -> None:
    """Add the v2 columns/tables in place (idempotent; rows from before keep alert_id NULL)."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(alerts)")}
    if "alert_id" not in cols:
        conn.execute("ALTER TABLE alerts ADD COLUMN alert_id TEXT")
    if "tier" not in cols:
        conn.execute("ALTER TABLE alerts ADD COLUMN tier TEXT NOT NULL DEFAULT 'info'")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS alerts_alert_id ON alerts(alert_id)")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS receipts (
        txn TEXT NOT NULL, channel TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '',
        at REAL NOT NULL, PRIMARY KEY (txn, channel))"""
    )
    # #2674: condition keys a sender declared for an alert (``opens``) or as cleared (``resolves``).
    conn.execute(
        """CREATE TABLE IF NOT EXISTS conditions (
        txn TEXT NOT NULL, node TEXT NOT NULL, key TEXT NOT NULL, role TEXT NOT NULL,
        PRIMARY KEY (txn, key, role))"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS conditions_node_key ON conditions(node, key, role)")


def normalize_tier(value: object) -> str:
    v = str(value or "").strip().lower()
    return v if v in TIERS else DEFAULT_TIER


# ---- condition keys (#2674) ---------------------------------------------------
# A sender names, in its own alert text, the condition an alert *opens* and the
# conditions a later alert *resolves*:
#
#     @fleet-alert opens=fw:<node>:<channel>:<since>
#     @fleet-alert resolves=fw:<node>:<channel>:<since>
#
# The relay strips these lines from the text it shows and stores the keys. A
# ``resolves`` key closes every still-open alert *from the same sending node*
# that declared the same key (``resolved`` receipt), which stops its re-notify
# chain. Nothing is ever inferred from free text: no marker, no link (fail-safe
# = keep re-notifying). ``:`` separates key segments on purpose — the owner
# spool masks any 24+ char run of ``[A-Za-z0-9_./+=-]``, and ``:`` keeps each
# segment of a key well under that.
CONDITION_LINE_RE = re.compile(r"^@fleet-alert[ \t]+(opens|resolves)=([A-Za-z0-9][A-Za-z0-9._:-]{0,127})[ \t]*$")
MAX_CONDITIONS = 16
RESOLVED_RECEIPT_CHANNEL = "resolved"


def extract_conditions(text: str) -> tuple[str, list[str], list[str]]:
    """``(display_text, opens, resolves)`` — marker lines removed, keys deduplicated in order.

    A text made only of marker lines keeps its original form (an alert is never
    queued empty); the keys still count.
    """
    keep: list[str] = []
    opens: list[str] = []
    resolves: list[str] = []
    for line in str(text or "").splitlines():
        m = CONDITION_LINE_RE.match(line.strip())
        if not m:
            keep.append(line)
            continue
        bucket = opens if m.group(1) == "opens" else resolves
        if m.group(2) not in bucket and len(opens) + len(resolves) < MAX_CONDITIONS:
            bucket.append(m.group(2))
    shown = "\n".join(keep).strip("\n")
    return (shown if shown.strip() else str(text or "")), opens, resolves


# One line the owner's app reads to close the ok/hold cards of alerts a later alert resolved
# (family-messenger AGENT-CHOICES-V1 §11.2 — the whole line, ``#<id>`` joined with ``, ``).
RESOLVED_LINE_PREFIX = "해결된 알림: "


def resolved_line(root: os.PathLike | str, node: str, resolves: list[str]) -> str:
    """The line naming this node's still-open, unanswered action/critical alerts that ``resolves`` closes ("" if none).

    Same match as :func:`record_conditions`, read before the resolving alert is queued. Answered alerts
    and tiers without an ok/hold card are left out: there is no open card to close.
    """
    ids: list[str] = []
    with database(root) as conn:
        for key in resolves[:MAX_CONDITIONS]:
            ids += [row[0] for row in conn.execute(
                "SELECT a.alert_id FROM conditions c JOIN alerts a ON a.txn=c.txn"
                " WHERE c.node=? AND c.key=? AND c.role='opens' AND a.tier IN ('action','critical') AND a.alert_id IS NOT NULL"
                " AND NOT EXISTS (SELECT 1 FROM receipts r WHERE r.txn=c.txn AND r.kind IN ('reply','resolved'))"
                " ORDER BY a.created", (node[:64], key))]
    return RESOLVED_LINE_PREFIX + ", ".join(f"#{i}" for i in dict.fromkeys(ids)) if ids else ""


def record_conditions(
    root: os.PathLike | str, txn: str, node: str, opens: list[str], resolves: list[str],
    *, now: Optional[float] = None,
) -> int:
    """Store ``txn``'s condition keys and resolve matching open alerts of the same node.

    Returns how many earlier alerts were marked ``resolved`` (idempotent: an
    already-resolved alert is not counted twice). Resolution is node-scoped, so
    one node can never stop another node's re-notify chain.
    """
    now = time.time() if now is None else now
    node = node[:64]
    resolved = 0
    with database(root) as conn:
        resolver = conn.execute("SELECT alert_id FROM alerts WHERE txn=?", (txn,)).fetchone()
        ref = (resolver[0] if resolver and resolver[0] else txn)[:256]
        for role, keys in (("opens", opens), ("resolves", resolves)):
            for key in keys[:MAX_CONDITIONS]:
                conn.execute(
                    "INSERT OR IGNORE INTO conditions(txn,node,key,role) VALUES (?,?,?,?)", (txn, node, key, role)
                )
        for key in resolves[:MAX_CONDITIONS]:
            targets = conn.execute(
                "SELECT c.txn FROM conditions c JOIN alerts a ON a.txn=c.txn"
                " WHERE c.node=? AND c.key=? AND c.role='opens' AND c.txn<>? AND a.created<=?"
                " AND NOT EXISTS (SELECT 1 FROM receipts r WHERE r.txn=c.txn AND r.channel=?)",
                (node, key, txn, now, RESOLVED_RECEIPT_CHANNEL),
            ).fetchall()
            for (target,) in targets:
                conn.execute(
                    "INSERT OR IGNORE INTO receipts(txn,channel,kind,ref,at) VALUES (?,?,?,?,?)",
                    (target, RESOLVED_RECEIPT_CHANNEL, "resolved", ref, now),
                )
                resolved += 1
    return resolved


def _alert_id(conn: sqlite3.Connection, txn: str) -> str:
    """6 base36 chars derived from the txn; re-hashed on the (rare) collision."""
    seed = txn
    for _ in range(16):
        digest = hashlib.sha256(seed.encode("utf-8")).digest()
        n = int.from_bytes(digest[:8], "big")
        out = ""
        for _ in range(ALERT_ID_LEN):
            out += ALERT_ID_ALPHABET[n % 36]
            n //= 36
        if conn.execute("SELECT 1 FROM alerts WHERE alert_id=?", (out,)).fetchone() is None:
            return out
        seed = digest.hex()
    raise RuntimeError("alert id space exhausted")


def fingerprint(node: str, key: str) -> str:
    """Stable dedup fingerprint for one node's record/dedup key."""
    return hashlib.sha256(f"{node}\n{key}".encode("utf-8")).hexdigest()


def enqueue(
    root: os.PathLike | str,
    body: str,
    *,
    node: str = "",
    event: str = "",
    fingerprint: Optional[str] = None,
    window: float = DEFAULT_DEDUP_WINDOW_S,
    tier: str = DEFAULT_TIER,
    body_with_id: Optional[Callable[[str], str]] = None,
) -> tuple[str, bool]:
    """Queue one alert. Returns ``(txn, duplicate)``.

    A record with the same fingerprint inside ``window`` seconds returns the
    existing txn with ``duplicate=True`` — this is what makes a node's retry
    after a lost 2xx idempotent.

    v2: the row gets a 6-char ``alert_id`` and a ``tier``. ``body_with_id``
    (id → final text) lets the caller put ``#<id>`` into the stored text; it
    runs inside the queue transaction, so the id is already unique. ``body``
    is still validated first (size, non-empty).
    """
    if not isinstance(body, str) or not body.strip() or len(body.encode("utf-8")) > MAX_BODY_BYTES:
        raise ValueError("invalid alert text")
    if fingerprint is not None and (
        not isinstance(fingerprint, str)
        or len(fingerprint) != 64
        or any(c not in "0123456789abcdef" for c in fingerprint)
    ):
        raise ValueError("invalid dedup fingerprint")
    txn = "fleet-" + uuid.uuid4().hex
    with database(root) as conn:
        now = time.time()
        if fingerprint:
            existing = conn.execute(
                "SELECT txn FROM alerts WHERE fingerprint=? AND created>=? ORDER BY created DESC LIMIT 1",
                (fingerprint, now - window),
            ).fetchone()
            if existing:
                return existing[0], True
        alert_id = _alert_id(conn, txn)
        final = body_with_id(alert_id) if body_with_id is not None else body
        if not isinstance(final, str) or not final.strip() or len(final.encode("utf-8")) > MAX_BODY_BYTES + BODY_WITH_ID_SLACK_BYTES:
            raise ValueError("invalid alert text")
        conn.execute(
            "INSERT INTO alerts(txn,body,created,fingerprint,node,event,alert_id,tier) VALUES (?,?,?,?,?,?,?,?)",
            (txn, final, now, fingerprint, node[:64], event[:64], alert_id,
             tier if tier in INTERNAL_TIERS else normalize_tier(tier)),
        )
    return txn, False


def alert_id_of(root: os.PathLike | str, txn: str) -> Optional[str]:
    with database(root) as conn:
        row = conn.execute("SELECT alert_id FROM alerts WHERE txn=?", (txn,)).fetchone()
    return row[0] if row else None


def receipt(
    root: os.PathLike | str, txn: str, channel: str, kind: str, ref: str = "", *, at: Optional[float] = None,
) -> None:
    """Record one channel's delivery receipt for ``txn`` (one per channel; later writes win).

    ``at`` defaults to now; the policy passes its own clock so a re-notify's time
    (the base of the next one, #2674) is the time the policy decided on.
    """
    for v, name in ((channel, "channel"), (kind, "kind")):
        if not isinstance(v, str) or not v or len(v) > 32:
            raise ValueError(f"invalid receipt {name}")
    with database(root) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO receipts(txn,channel,kind,ref,at) VALUES (?,?,?,?,?)",
            (txn, channel, kind, str(ref or "")[:256], time.time() if at is None else at),
        )


def lookup(root: os.PathLike | str, key: str) -> Optional[dict]:
    """Receipt view of one alert by ``alert_id`` or ``txn`` (metadata only — never the body)."""
    with database(root) as conn:
        row = conn.execute(
            "SELECT txn,alert_id,tier,node,event,created,delivered,event_id,attempts FROM alerts"
            " WHERE alert_id=? OR txn=?", (key, key),
        ).fetchone()
        if row is None:
            return None
        rec = conn.execute(
            "SELECT channel,kind,ref,at FROM receipts WHERE txn=? ORDER BY at", (row[0],)
        ).fetchall()
    receipts = [{"channel": c, "kind": k, "ref": r, "at": a} for c, k, r, a in rec]
    return {
        "txn": row[0], "alert_id": row[1], "tier": row[2], "node": row[3], "event": row[4],
        "created": row[5], "matrix_delivered": row[6], "attempts": row[8],
        "receipts": receipts,
        "notified": any(r["kind"] in STRONG_RECEIPT_KINDS for r in receipts),
    }


def render_lookup(info: Optional[dict]) -> str:
    return json.dumps(info, ensure_ascii=False, sort_keys=True)


RECEIPT_VIEW_SCHEMA = "ccc.fleet-alert-receipt.v1"
REPLY_RECEIPT_CHANNEL = "reply"  # written by fleet_alerts_reply (ref ``<ok|hold>:<channel>:<who>``)


def receipt_view(info: dict) -> dict:
    """The over-the-wire receipt (#2137): what a delegated-approval caller may learn about an alert.

    Derived from :func:`lookup` and deliberately narrower than it — no alert
    text (``lookup`` never has it either), no Matrix event ids, no owner
    device ids, no per-channel receipt list. ``notified`` is the strong-receipt
    rule; ``reply`` is the owner's first ``ok``/``hold`` with the channel it
    came from; ``renotified`` / ``digested`` are policy flags.
    """
    receipts = list(info.get("receipts") or [])
    strong = [r for r in receipts if r.get("kind") in STRONG_RECEIPT_KINDS]
    reply = None
    for r in receipts:
        if r.get("channel") != REPLY_RECEIPT_CHANNEL or r.get("kind") != "reply":
            continue
        parts = str(r.get("ref") or "").split(":", 2)
        if parts[0] in ("ok", "hold"):
            reply = {"decision": parts[0], "channel": parts[1] if len(parts) > 1 else "", "at": r.get("at")}
        break  # the first reply stands (fleet_alerts_reply writes one per alert)
    kinds = {r.get("kind") for r in receipts}
    return {
        "schema": RECEIPT_VIEW_SCHEMA,
        "alert_id": info.get("alert_id"), "txn": info.get("txn"), "tier": info.get("tier"),
        "node": info.get("node"), "event": info.get("event"), "created": info.get("created"),
        "notified": bool(strong),
        "notified_at": min(r["at"] for r in strong) if strong else None,
        "reply": reply,
        "renotified": "renotify" in kinds,
        "renotify_count": sum(1 for r in receipts if r.get("kind") == "renotify"),
        "resolved": "resolved" in kinds,
        "digested": "digested" in kinds,
    }


def pending(root: os.PathLike | str) -> Optional[tuple[str, str]]:
    with database(root) as conn:
        return conn.execute(
            "SELECT txn,body FROM alerts WHERE delivered IS NULL ORDER BY created LIMIT 1"
        ).fetchone()


def pending_count(root: os.PathLike | str) -> int:
    with database(root) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM alerts WHERE delivered IS NULL").fetchone()[0])


def attempted(root: os.PathLike | str, txn: str) -> None:
    with database(root) as conn:
        conn.execute("UPDATE alerts SET attempts=attempts+1 WHERE txn=? AND delivered IS NULL", (txn,))


def delivered(root: os.PathLike | str, txn: str, event_id: str) -> None:
    if not isinstance(event_id, str) or not event_id.startswith("$"):
        raise ValueError("Matrix event acknowledgement required")
    with database(root) as conn:
        # Keep delivery metadata for audit, not a second indefinite alert-text archive.
        now = time.time()
        conn.execute(
            "UPDATE alerts SET delivered=?,event_id=?,body=? WHERE txn=? AND delivered IS NULL",
            (now, event_id, "", txn),
        )
        # v2 receipt (#2413): the Matrix event id is a strong acknowledgement.
        conn.execute(
            "INSERT OR REPLACE INTO receipts(txn,channel,kind,ref,at) VALUES (?,?,?,?,?)",
            (txn, "matrix", "matrix-event", event_id[:256], now),
        )


def prune(root: os.PathLike | str, *, keep_seconds: float = 30 * 86400) -> int:
    """Drop delivered rows older than ``keep_seconds``; returns the number removed."""
    with database(root) as conn:
        cutoff = time.time() - keep_seconds
        for table in ("receipts", "conditions"):
            conn.execute(
                f"DELETE FROM {table} WHERE txn IN (SELECT txn FROM alerts WHERE delivered IS NOT NULL AND delivered < ?)",
                (cutoff,),
            )
        cur = conn.execute("DELETE FROM alerts WHERE delivered IS NOT NULL AND delivered < ?", (cutoff,))
        return int(cur.rowcount or 0)
