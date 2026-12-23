#!/usr/bin/env python3
"""Measure gotgan's search on this node's own memory (#3294). Read-only.

nunchi keeps, for most facts, the session the fact was distilled from. That
makes a known-item test out of data every node already has: ask for a fact,
and see whether its conversation comes back.

Two question shapes per fact:
  words   six words drawn from the fact (fixed seed), like a typed keyword query
  title   the short title before the dash, where the fact has one

Conversations are split in two halves by a hash of the session id. Tune on
``dev``, report ``test``; the halves share no conversation. Only counts and
times are printed, never fact or transcript text.

Limits: the words come from the stored fact, so wording that matches the
conversation is over-represented, and near-identical sessions (one review per
lane) count as misses for each other. Compare two versions on one node with
it; do not read one number as the share of real questions that are answered.

Usage:
  gotgan-eval.py [--split dev|test|all] [--per-session 6] [--json]
"""
import argparse
import hashlib
import json
import os
import random
import re
import sqlite3
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gotgan  # noqa: E402

TOP = 10
_TITLE = re.compile(r"^(.{8,60}?)\s+[—–-]\s+(.{20,})$", re.S)


def facts_path():
    home = os.environ.get("NUNCHI_HOME") or os.path.expanduser("~/.nunchi")
    return os.environ.get("NUNCHI_DB") or os.path.join(home, "facts.db")


def split_of(session):
    return "dev" if int(hashlib.sha256(session.encode()).hexdigest(), 16) % 2 == 0 else "test"


def questions(facts_db, held, per_session, seed=20261222):
    """``[(shape, question, session)]`` for facts whose conversation is stored."""
    rng = random.Random(seed)
    found, full = {}, {}

    def stored(ref):
        # the auto-distill feed keeps only the first 24 characters of the id
        if ref not in full:
            match = [ref] if ref in held else [s for s in held if s.startswith(ref)] if ref else []
            full[ref] = match[0] if len(match) == 1 else None
        return full[ref]

    c = sqlite3.connect(f"file:{facts_db}?mode=ro", uri=True)
    try:
        rows = c.execute("SELECT fact, source_refs FROM peer_facts"
                         " WHERE source_refs IS NOT NULL ORDER BY id").fetchall()
    finally:
        c.close()
    for fact, refs in rows:
        try:
            session = next((r["ref"] for r in json.loads(refs) if r.get("type") == "session"), None)
        except (ValueError, TypeError, AttributeError, KeyError):
            continue
        session = stored(str(session or ""))
        if not session:
            continue
        title = _TITLE.match(fact)
        words = list(dict.fromkeys(
            w for w in gotgan._TOKEN.findall(title.group(2) if title else fact)
            if len(w) > 1 and w not in gotgan._STOP))
        if len(words) < 6:
            continue
        drawn = " ".join(words[i] for i in sorted(rng.sample(range(len(words)), 6)))
        found.setdefault(session, []).append((drawn, title.group(1).strip() if title else None))
    out = []
    for session, items in sorted(found.items()):
        rng.shuffle(items)
        for drawn, title in items[:per_session]:
            out.append(("words", drawn, session))
            if title:
                out.append(("title", title, session))
    return out


def measure(items, search):
    ranks, times = [], []
    for _shape, question, session in items:
        start = time.perf_counter()
        hits = search(question, TOP)
        times.append((time.perf_counter() - start) * 1000)
        ranks.append(next((i for i, h in enumerate(hits, 1) if h["session"] == session), 0))
    times.sort()
    n = len(ranks)
    return {"questions": n,
            "first": round(sum(r == 1 for r in ranks) / n, 3),
            "top5": round(sum(0 < r <= 5 for r in ranks) / n, 3),
            "top10": round(sum(r > 0 for r in ranks) / n, 3),
            "mrr": round(sum(1 / r for r in ranks if r) / n, 3),
            "ms_median": round(statistics.median(times), 1),
            "ms_p95": round(times[min(n - 1, int(n * 0.95))], 1)}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="gotgan-eval")
    ap.add_argument("--split", choices=("dev", "test", "all"), default="test")
    ap.add_argument("--per-session", type=int, default=6)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if not os.path.exists(gotgan.db_path()) or not os.path.exists(facts_path()):
        print(json.dumps({"state": "absent", "reason": "needs gotgan.db and facts.db"}))
        return 1
    c = gotgan.connect_ro()
    try:
        held = {s for s, n in c.execute("SELECT session, COUNT(*) FROM chunks GROUP BY session")
                if n > 1}
        stored = c.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    finally:
        c.close()
    items = [q for q in questions(facts_path(), held, args.per_session)
             if args.split in ("all", split_of(q[2]))]
    report = {"state": "ok", "split": args.split, "messages": stored,
              "conversations": len({q[2] for q in items})}
    for shape in ("words", "title"):
        part = [q for q in items if q[0] == shape]
        if part:
            # own=True: the numbers must not depend on which session runs this
            report[shape] = measure(part, lambda q, n: gotgan.search(q, n, own=True))
    if args.json:
        print(json.dumps(report))
        return 0
    print(f"split={report['split']} messages={stored} conversations={report['conversations']}")
    for shape in ("words", "title"):
        if shape in report:
            print(f"{shape:6s}", " ".join(f"{k}={v}" for k, v in report[shape].items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
