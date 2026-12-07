"""Tier delivery policy for the fleet alert queue (#2413 stage 2): info digest, action re-notify.

Stage 1 gave every alert a tier and an id. This module decides *when* a row
leaves the queue, as pure functions over the outbox plus one ``tick`` that the
delivering lane calls before each round: the Matrix sender always, and the
「한데」 lane when it runs with ``--close-source`` (Matrix sender retirement).
``tick`` holds a non-blocking ``policy.lock`` in the queue directory, so while
both lanes run (the cut-over window) one tick runs at a time and the other
lane skips that round — never a second digest or re-notify row. Nothing here
talks to Matrix or 「한데」; it only creates and marks rows, so both channels
see the same policy through the queue (the 「한데」 mirror copies every
non-``info`` insert).

Policy (owner decision 2026-10-27, ccc-node#2413):

``info``      held, then one **digest** per day at ``DIGEST_HOUR_KST`` (09:00) —
              a single derived row ``tier=digest`` grouping every held info alert by
              event with its content line and key detail lines (within
              ``DIGEST_MAX_BYTES``); the held rows are marked delivered with
              a ``digested`` receipt pointing at the digest id.
``action``    delivered at once; **re-notified up to 3 times** (#2674, owner decision
              2026-11-05) at ``RENOTIFY_SCHEDULE_S`` = 15 min, 1 h, 4 h after its
              delivery, once it has a strong receipt (``matrix-event`` or
              ``hande-ack``) — each a derived row ``tier=renotify`` that
              quotes the original id and says ``k/3``. The chain stops at once on a
              ``reply`` receipt (``ok/hold <id>``) or a ``resolved`` receipt (a later
              alert from the same node declared ``resolves=<key>`` for a key this
              one ``opens``; see ``fleet_alerts_outbox.extract_conditions``). An
              alert that only resolves (no ``opens``) is never re-notified. The 2nd
              and 3rd re-notify are not sent 00:00–07:00 KST: one due in that window
              waits until 07:00, and a later one keeps at least its schedule gap
              after the one before it (the 1st, at 15 min, is never deferred).
``critical``  delivered at once, no digest; re-notified like ``action``.
``notice``    (#2628) delivered at once, no digest, **never re-notified** and not a
              ``ok/hold`` target — an owner-personal information notice (lotto buy/
              result) that must reach both rooms now without paging anyone.

Derived tiers (``digest``, ``renotify``) are internal: ``normalize_tier``
never produces them from a payload, so a node cannot inject one.
Fail-closed shape: a policy error never blocks ``action``/``critical``
delivery — ``tick`` catches and logs, and ``pending`` only ever *excludes*
``info`` rows.
"""
from __future__ import annotations

import datetime as _dt
import fcntl
import logging
import os
import re
import time
from collections import Counter
from contextlib import contextmanager
from typing import Iterator, Optional
from zoneinfo import ZoneInfo

import fleet_alerts_outbox as outbox

KST = ZoneInfo("Asia/Seoul")
DIGEST_HOUR_KST = 9
DIGEST_TIER = "digest"
RENOTIFY_TIER = "renotify"
DERIVED_TIERS = (DIGEST_TIER, RENOTIFY_TIER)
IMMEDIATE_TIERS = ("notice", "action", "critical")
#: Seconds after delivery for the 1st, 2nd and 3rd re-notify (#2674). Its length is the cap.
RENOTIFY_SCHEDULE_S = (15 * 60, 60 * 60, 4 * 60 * 60)
RENOTIFY_AFTER_S = RENOTIFY_SCHEDULE_S[0]  # kept for callers of the #2413 single re-notify
#: KST hours [start, end) in which a 2nd/3rd re-notify waits until ``end`` o'clock.
RENOTIFY_QUIET_HOURS_KST = (0, 7)
RENOTIFY_LINE_CHARS = 160
DIGEST_LINE_CHARS = 120     # bytes of an item's head line (``#id label summary``)
DIGEST_DETAIL_CHARS = 100   # bytes of one detail line under an item
DIGEST_DETAIL_LINES = 2     # detail lines per item at full budget (attention lines first)
DIGEST_GROUP_ITEMS = 3      # items shown per event group; older plain ones fold into "… 외 N건"
#: The 「한데」 mirror caps a notice at 8000 bytes (fleet_alerts_sender_hande.MAX_TEXT_BYTES); stay well below.
DIGEST_MAX_BYTES = 7000
META_DIGEST_DAY = "digest_last_day"  # KST date of the last digest row, YYYY-MM-DD
#: Lock file in the queue directory held for one whole ``tick`` (non-blocking; a busy lock skips the round).
POLICY_LOCK = "policy.lock"
#: ``(channel, kind)`` receipts that make an action/critical row eligible for re-notify:
#: the Matrix event id, or the 「한데」 bot's notice_ack (family-messenger#703).
RENOTIFY_STRONG_RECEIPTS = (("matrix", "matrix-event"), ("hande", "hande-ack"))


# ---- meta -----------------------------------------------------------------

def _meta_table(conn) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")


def meta_get(root: os.PathLike | str, key: str) -> Optional[str]:
    with outbox.database(root) as conn:
        _meta_table(conn)
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def meta_set(root: os.PathLike | str, key: str, value: str) -> None:
    with outbox.database(root) as conn:
        _meta_table(conn)
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (key, value))


# ---- helpers ---------------------------------------------------------------

def kst_day(now: float) -> str:
    return _dt.datetime.fromtimestamp(now, KST).strftime("%Y-%m-%d")


def digest_due(now: float, last_day: Optional[str]) -> bool:
    """True from 09:00 KST until a digest row has been made for that KST day."""
    local = _dt.datetime.fromtimestamp(now, KST)
    return local.hour >= DIGEST_HOUR_KST and last_day != local.strftime("%Y-%m-%d")


# ---- digest ------------------------------------------------------------------

def held_info_rows(root: os.PathLike | str) -> list[tuple[str, str, str, str, float, str]]:
    """``(txn, alert_id, node, body, created, event)`` of undelivered info rows, oldest first."""
    with outbox.database(root) as conn:
        return conn.execute(
            "SELECT txn, alert_id, node, body, created, event FROM alerts"
            " WHERE delivered IS NULL AND tier='info' ORDER BY created"
        ).fetchall()


# A ccc-node spool alert's first line is only a header ("[노드A] #h3g9l4 🔔 ccc-node [AgentCronRun] · node-a");
# the content starts on line 2. The digest used to show the header alone, i.e. who sent what kind, not what.
_HEADER_RE = re.compile(r"^\[(?P<label>[^\]]+)\] #(?P<aid>[0-9a-z]+) 🔔 \S+ \[[^\]]+\](?: · \S+)?\s*$")
# Bookkeeping lines that carry no meaning in a digest (agent-cron run ids, bare timestamps/URLs, empty stream heads).
_NOISE_RE = re.compile(
    r"^(?:scheduledAt|runId|exitCode|startedAt|finishedAt|attempt)=\S*$|^(?:stdout|stderr):\s*$"
    r"|^https?://\S+$|^\d{4}-\d\d-\d\d[T ][\d:.]+(?:Z|[+-]\d\d:?\d\d)?$"
    # #3064: the receiver's report item line ("등급: info · 시각: 2026-12-07 09:00:00 KST") is layout, not content.
    r"|^등급: (?:info|notice|action|critical)(?: · 시각: \d{4}-\d\d-\d\d \d\d:\d\d:\d\d KST)?$"
)
# Explicit problem signals only: status symbols, upper-case verdict words, failure statuses and non-zero failure
# counts. Plain words like "실패"/"fail" also appear in issue titles and would reorder lists for nothing.
_ATTENTION_RE = re.compile(
    r"[⚠✗❌🚨]|\b(?:DOWN|DEGRADED|UNVERIFIED|FAIL(?:ED|URE)?|ERROR)\b|status=(?:fail\w*|error)\b"
    r"|\bfail(?:ed|ures?)=[1-9]|실패\s*[1-9]"
)


def is_attention(line: str) -> bool:
    """True for a line that reports a problem; ``failed=0`` / ``실패 0`` style zero counts are not one."""
    return bool(_ATTENTION_RE.search(line))


def _trim(line: str, limit: int) -> str:
    data = line.encode("utf-8")
    return line if len(data) <= limit else data[: limit - 3].decode("utf-8", "ignore") + "…"


def digest_item(alert_id: str, body: str) -> tuple[str, list[str], bool]:
    """``(head, detail_lines, attention)`` for one held alert.

    head = ``#id label <first content line>`` for a ccc-node header body, else the first line as-is
    (it already starts with ``[label] #id``). Details are the remaining content lines with attention
    lines first; nothing is invented and the caller trims and limits them.
    """
    lines = [ln.strip() for ln in (body or "").splitlines() if ln.strip()]
    if not lines:
        return (f"#{alert_id}", [], False)
    m = _HEADER_RE.match(lines[0])
    content = [ln for ln in (lines[1:] if m else lines) if not _NOISE_RE.search(ln)]
    if m:
        head = f"#{m['aid']} {m['label']}" + (f" {content[0]}" if content else "")
    else:
        head = content[0] if content else lines[0]
    # A detail line that would *display* the same as the summary or an earlier line adds nothing: exact repeats
    # (one line per worker lane) and a cut-off preview followed by its full text both collapse to one.
    def shown(ln: str) -> str:
        return _trim(ln, DIGEST_DETAIL_CHARS)

    seen = {shown(content[0])} if content else set()
    rest = []
    for ln in content[1:]:
        if shown(ln) not in seen:
            seen.add(shown(ln))
            rest.append(ln)
    details = [ln for ln in rest if is_attention(ln)] + [ln for ln in rest if not is_attention(ln)]
    return head, details, any(is_attention(ln) for ln in content)


def _render_digest(day: str, groups, total: int, items: int, details: int) -> tuple[list[str], bool]:
    lines = [f"📋 플릿 알림 다이제스트 {day} — info {total}건 · {len(groups)}종"]
    omitted = False
    for event, members in groups:
        nodes = Counter(node or "?" for _r, node, *_ in members)
        by_node = " (" + "·".join(f"{n} {c}" for n, c in nodes.most_common()) + ")" if len(nodes) > 1 else ""
        lines.append(f"■ {event or '기타'} {len(members)}건{by_node}")
        # attention items first, then the latest plain ones; shown in time order
        ranked = sorted(members, key=lambda m: (not m[4], -m[2]))[:items]
        for _r, _node, created, head, attention, dlines in sorted(ranked, key=lambda m: m[2]):
            hhmm = _dt.datetime.fromtimestamp(created, KST).strftime("%H:%M")
            lines.append(f"• {hhmm} {_trim(head, DIGEST_LINE_CHARS)}")
            lines.extend(f"   └ {_trim(d, DIGEST_DETAIL_CHARS)}" for d in dlines[:details])
            omitted = omitted or len(dlines) > details
        if len(members) > len(ranked):
            lines.append(f"  … 외 {len(members) - len(ranked)}건")
            omitted = True
    return lines, omitted


def build_digest(rows, now: float) -> str:
    """One message for the day's held info rows, grouped by event, within ``DIGEST_MAX_BYTES``.

    Groups with an attention item come first, then by first arrival. Each item shows its content line
    and up to ``DIGEST_DETAIL_LINES`` detail lines; over budget, detail lines go first, then items, then
    whole trailing groups (noted at the end).
    """
    day = kst_day(now)
    grouped: dict[str, list] = {}
    for row in rows:
        _txn, alert_id, node, body, created = row[:5]
        event = row[5] if len(row) > 5 else ""
        head, dlines, attention = digest_item(alert_id, body)
        grouped.setdefault(event or "", []).append((alert_id, node, created, head, attention, dlines))
    groups = sorted(grouped.items(), key=lambda g: (not any(m[4] for m in g[1]), min(m[2] for m in g[1])))
    note = "… 일부 생략 — 개별 알림 메타데이터는 fleet_alerts_receipt.py로 조회"
    for items, details in ((DIGEST_GROUP_ITEMS, DIGEST_DETAIL_LINES), (DIGEST_GROUP_ITEMS, 1),
                           (DIGEST_GROUP_ITEMS, 0), (1, 0)):
        lines, omitted = _render_digest(day, groups, len(rows), items, details)
        text = "\n".join(lines + ([note] if omitted and details < DIGEST_DETAIL_LINES else []))
        if len(text.encode("utf-8")) <= DIGEST_MAX_BYTES:
            return text
    # Still too long at one item per group: drop whole groups from the end.
    kept = list(groups)
    while kept:
        kept.pop()
        lines, _ = _render_digest(day, kept, len(rows), 1, 0)
        lines[0] = f"📋 플릿 알림 다이제스트 {day} — info {len(rows)}건 · {len(groups)}종"
        dropped = groups[len(kept):]
        tail = f"… 외 {len(dropped)}종 {sum(len(m) for _e, m in dropped)}건 — fleet_alerts_receipt.py로 조회"
        text = "\n".join(lines + [tail])
        if len(text.encode("utf-8")) <= DIGEST_MAX_BYTES:
            return text
    return _trim(lines[0], DIGEST_MAX_BYTES)


def make_digest(root: os.PathLike | str, now: Optional[float] = None) -> Optional[str]:
    """Create today's digest row from the held info rows; returns its txn (None when nothing to do).

    Always records the KST day, so an empty day does not re-check every second.
    """
    now = time.time() if now is None else now
    rows = held_info_rows(root)
    if not rows:
        meta_set(root, META_DIGEST_DAY, kst_day(now))
        return None
    text = build_digest(rows, now)
    txn, _ = outbox.enqueue(
        root, text, node="relay", event="FleetAlertDigest", tier=DIGEST_TIER,
        body_with_id=lambda aid: f"#{aid} {text}",
    )
    digest_id = outbox.alert_id_of(root, txn) or txn
    with outbox.database(root) as conn:
        for held_txn, *_rest in rows:
            conn.execute(
                "UPDATE alerts SET delivered=?, body='' WHERE txn=? AND delivered IS NULL", (now, held_txn)
            )
            conn.execute(
                "INSERT OR REPLACE INTO receipts(txn,channel,kind,ref,at) VALUES (?,?,?,?,?)",
                (held_txn, "digest", "digested", digest_id, now),
            )
    meta_set(root, META_DIGEST_DAY, kst_day(now))
    logging.info("fleet alert digest created txn=%s rows=%d", txn, len(rows))
    return txn


# ---- re-notify -------------------------------------------------------------

def renotify_channel(n: int) -> str:
    """Receipt channel for the ``n``-th re-notify (0-based). The 1st keeps the #2413 name ``renotify``.

    Receipts are keyed ``(txn, channel)``, so each re-notify needs its own channel;
    a queue written by the single re-notify keeps working (its one receipt is the 1st).
    """
    return "renotify" if n == 0 else f"renotify-{n + 1}"


def defer_quiet(at: float) -> float:
    """``at``, or 07:00 KST of the same day when ``at`` falls in ``RENOTIFY_QUIET_HOURS_KST``."""
    start, end = RENOTIFY_QUIET_HOURS_KST
    local = _dt.datetime.fromtimestamp(at, KST)
    if start <= local.hour < end:
        return local.replace(hour=end, minute=0, second=0, microsecond=0).timestamp()
    return at


def renotify_due_at(delivered: float, done: int) -> Optional[float]:
    """When the ``done``-th re-notify (0-based) is due; ``None`` once the schedule is used up.

    Deterministic from the delivery time alone (not from when an earlier one was
    actually sent): the 1st is ``delivered + 15 min`` and never deferred; a later
    one is due at its schedule offset but no earlier than its schedule gap after
    the previous one's due time, and is then moved out of the quiet hours — so a
    2nd pushed to 07:00 pushes the 3rd to 10:00, and a day-time chain stays at
    exactly 15 min / 1 h / 4 h.
    """
    if done >= len(RENOTIFY_SCHEDULE_S):
        return None
    if done == 0:
        return delivered + RENOTIFY_SCHEDULE_S[0]
    previous = renotify_due_at(delivered, done - 1)
    gap = RENOTIFY_SCHEDULE_S[done] - RENOTIFY_SCHEDULE_S[done - 1]
    return defer_quiet(max(delivered + RENOTIFY_SCHEDULE_S[done], previous + gap))


def due_renotify(root: os.PathLike | str, now: float):
    """``(txn, alert_id, node, tier, delivered, done)`` of action/critical rows whose next re-notify is due.

    Excluded: rows without a strong receipt (``matrix-event`` or ``hande-ack``,
    ``RENOTIFY_STRONG_RECEIPTS``), replied (``ok``/``hold``) or ``resolved`` rows,
    rows whose schedule is used up, and resolution-only alerts (they declared
    ``resolves`` keys and no ``opens`` key). A row with both strong receipts is
    one candidate (``EXISTS``, not a join).
    """
    strong = " OR ".join("(r.channel=? AND r.kind=?)" for _ in RENOTIFY_STRONG_RECEIPTS)
    with outbox.database(root) as conn:
        rows = conn.execute(
            "SELECT a.txn, a.alert_id, a.node, a.tier, a.delivered,"
            " (SELECT COUNT(*) FROM receipts x WHERE x.txn=a.txn AND x.kind='renotify')"
            " FROM alerts a"
            " WHERE a.tier IN ('action','critical') AND a.delivered IS NOT NULL AND a.delivered <= ?"
            f" AND EXISTS (SELECT 1 FROM receipts r WHERE r.txn=a.txn AND ({strong}))"
            " AND NOT EXISTS (SELECT 1 FROM receipts x WHERE x.txn=a.txn AND x.kind IN ('reply','resolved'))"
            " AND NOT (EXISTS (SELECT 1 FROM conditions c WHERE c.txn=a.txn AND c.role='resolves')"
            "          AND NOT EXISTS (SELECT 1 FROM conditions c WHERE c.txn=a.txn AND c.role='opens'))"
            " ORDER BY a.delivered",
            (now - RENOTIFY_SCHEDULE_S[0], *(v for pair in RENOTIFY_STRONG_RECEIPTS for v in pair)),
        ).fetchall()
    due = []
    for txn, alert_id, node, tier, delivered, done in rows:
        at = renotify_due_at(delivered, int(done or 0))
        if at is not None and at <= now:
            due.append((txn, alert_id, node, tier, delivered, int(done or 0)))
    return due


def make_renotify(root: os.PathLike | str, now: Optional[float] = None) -> list[str]:
    """One derived ``renotify`` row per due alert, recorded as its ``k``-th re-notify (k ≤ 3)."""
    now = time.time() if now is None else now
    made = []
    total = len(RENOTIFY_SCHEDULE_S)
    for txn, alert_id, node, tier, delivered, done in due_renotify(root, now):
        mins = int((now - delivered) // 60)
        ago = f"{mins}분" if mins < 120 else f"{mins // 60}시간 {mins % 60}분"
        label = "🚨" if tier == "critical" else "⏰"
        left = total - done - 1
        tail = f"남은 재통지 {left}회" if left else "마지막 재통지"
        # #2700: the ok/hold choice block at the end → a tap-to-choose card in 한데.
        text = (f"{label} 재통지 {done + 1}/{total} #{alert_id} ({tier}, {ago} 전 알림, 회신 없음) — "
                f"아래에서 고르거나 `ok {alert_id}` 또는 `hold {alert_id}`로 답하면 멈춥니다({tail}). "
                f"상세: 릴레이 호스트 fleet_alerts_receipt.py --queue <큐> {alert_id}"
                f"\n\n{outbox.reply_choices(alert_id)}")
        new_txn, _ = outbox.enqueue(
            root, text, node=node, event="FleetAlertRenotify", tier=RENOTIFY_TIER,
            body_with_id=lambda aid, t=text: f"#{aid} {t}",
        )
        outbox.receipt(root, txn, renotify_channel(done), "renotify",
                       outbox.alert_id_of(root, new_txn) or new_txn, at=now)
        made.append(new_txn)
    if made:
        logging.info("fleet alert re-notify rows=%d", len(made))
    return made


# ---- tick --------------------------------------------------------------------

@contextmanager
def tick_lock(root: os.PathLike | str) -> Iterator[bool]:
    """Hold ``POLICY_LOCK`` for one tick; yields False (and holds nothing) when another lane has it.

    The digest and re-notify steps are several queue transactions each, so two
    lanes ticking at the same moment could both see a row as due. The lock file
    is opened like the queue files (private directory, no symlinks, owner-only).
    """
    fd = outbox._directory(root)
    lock = None
    try:
        lock = outbox._file(fd, POLICY_LOCK)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            acquired = False
        else:
            acquired = True
        yield acquired
    finally:
        if lock is not None:
            os.close(lock)  # closing the fd releases the flock
        os.close(fd)


def tick(root: os.PathLike | str, now: Optional[float] = None) -> dict:
    """Run the policy once (cheap when nothing is due). Never raises.

    Skips the round (nothing done) while another lane's tick holds ``POLICY_LOCK``.
    """
    now = time.time() if now is None else now
    out = {"digest": None, "renotify": 0}
    try:
        with tick_lock(root) as mine:
            if not mine:
                logging.debug("fleet alert policy tick skipped: another lane is ticking")
                return out
            try:
                if digest_due(now, meta_get(root, META_DIGEST_DAY)):
                    out["digest"] = make_digest(root, now)
            except Exception as exc:  # policy must never block action/critical delivery
                logging.warning("fleet alert digest skipped reason=%s", type(exc).__name__)
            try:
                out["renotify"] = len(make_renotify(root, now))
            except Exception as exc:
                logging.warning("fleet alert re-notify skipped reason=%s", type(exc).__name__)
    except Exception as exc:  # unsafe queue directory / lock file
        logging.warning("fleet alert policy skipped reason=%s", type(exc).__name__)
    return out


def pending_deliverable(root: os.PathLike | str) -> Optional[tuple[str, str]]:
    """Oldest pending row that is not a held ``info`` row (action/critical/digest/renotify)."""
    with outbox.database(root) as conn:
        return conn.execute(
            "SELECT txn,body FROM alerts WHERE delivered IS NULL AND tier<>'info' ORDER BY created LIMIT 1"
        ).fetchone()
