#!/usr/bin/env python3
"""Compare two nunchi bench sheets question by question (ccc-node#2885).

    bench-compare.py OLD.md NEW.md [--qset bench-qset.tsv] [--json]

The weekly summary says how many questions each layer answered. Two weeks can
show the same totals while different questions flipped, and a flip can come
from retrieval (the synthesis was given different facts) or from the synthesis
itself (same facts, different answer). Reading totals side by side cannot tell
those apart; this pairs the rows by question id instead.

For every question present in both sheets it reports

- the outcome on each side: answered by nunchi / by the Wiki layer, unanswered,
  correct rejection or fabrication on a negative control, or invalid;
- improved / worsened / moved between layers / unchanged;
- for a changed row, whether the retrieval trace (`retrieved=` ids written by
  bench.sh) is the same on both sides: `same retrieval` means the flip is
  synthesis noise, `retrieval changed` means the evidence itself moved, and
  `no trace` means at least one sheet predates the trace. The recency window
  (the newest facts dialectic appends whatever the query, `window=`) is left
  out: it changes every week, so with it no two weeks could ever match. A sheet
  written before `window=` existed has it inferred — the ids that close at least
  90% of its traced rows — and the report says so;
- with repeat passes (`bench-YYYYMMDD.rK.md` beside a sheet, NUNCHI_BENCH_REPEAT),
  each side's outcome is the per-question majority over its passes (`split` when
  none has one), and the report counts the questions whose passes disagreed —
  the within-week noise the week-to-week flips have to be read against;
- with --qset, how the rows a layer is expected to answer fared on that layer;
- an exact two-sided sign test over improved vs worsened, so "5 better, 8
  worse" is not read as a regression when it is indistinguishable from noise.

A sheet may hold several runs appended on one day; the last run is compared.
--no-repeats compares the named sheets alone.
Read-only, standard library only, no model call. Exit 0 with a report, 2 on a
usage or parse error.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from math import comb
from pathlib import Path
from typing import Dict, List, Optional, Tuple

RUN_START = re.compile(r"^# nunchi bench ", re.M)
ROW = re.compile(r"^## (q\d+) \(([^)]*)\) — \d+s (.*)$", re.M)
FIELD = re.compile(r"(\w+)=(\S+)")
ANSWERED = ("nunchi", "wiki")
# An id closing this share of a sheet's traced rows is taken for the recency window when the
# sheet predates `window=` (12-07/12-14: the same four ids closed 46-48 of 48 rows each week).
WINDOW_INFER_SHARE = 0.9
WINDOW_INFER_MIN_ROWS = 10
MAX_PASS = 5


def parse_sheet(text: str) -> Dict[str, dict]:
    """Rows of the last run in a sheet, keyed by question id."""
    starts = [m.start() for m in RUN_START.finditer(text)]
    if starts:
        text = text[starts[-1]:]
    rows: Dict[str, dict] = {}
    for m in ROW.finditer(text):
        fields = dict(FIELD.findall(m.group(3)))
        rows[m.group(1)] = {"category": m.group(2), "outcome": outcome(fields),
                            "negative": "grade" in fields,
                            "retrieved": retrieved_ids(fields.get("retrieved")),
                            "window": retrieved_ids(fields.get("window"))}
    return rows


def window_source(rows: Dict[str, dict]) -> str:
    """Strip the recency window from every traced row: ``recorded``, ``inferred`` or ``none``."""
    traced = [r for r in rows.values() if r["retrieved"] is not None]
    if any(r["window"] is not None for r in traced):
        for r in traced:
            r["query_ids"] = [i for i in r["retrieved"] if i not in set(r["window"] or [])]
        return "recorded"
    common: set = set()
    if len(traced) >= WINDOW_INFER_MIN_ROWS:
        seen = Counter(i for r in traced for i in set(r["retrieved"]))
        common = {i for i, n in seen.items() if n >= WINDOW_INFER_SHARE * len(traced)}
    for r in traced:
        ids = list(r["retrieved"])
        while ids and ids[-1] in common:  # the window is appended last
            ids.pop()
        r["query_ids"] = ids
    return "inferred" if common else "none"


def outcome(fields: Dict[str, str]) -> str:
    if fields.get("status") != "OK":
        return "invalid"
    grade = fields.get("grade")
    if grade == "CORRECT-REJECT":
        return "reject"
    if grade == "FABRICATED":
        return "fabricated"
    return fields.get("source") if fields.get("source") in ANSWERED else "none"


def retrieved_ids(raw: Optional[str]) -> Optional[List[str]]:
    """Ids in rank order; [] when the trace says nothing was retrieved; None without a trace."""
    if raw is None:
        return None
    return [] if raw == "none" else raw.split(",")


def change(old: dict, new: dict) -> str:
    """improved / worsened / moved / same / not-comparable for one question."""
    a, b = old["outcome"], new["outcome"]
    if "invalid" in (a, b) or "split" in (a, b) or old["negative"] != new["negative"]:
        return "not-comparable"
    if a == b:
        return "same"
    if old["negative"]:
        return "improved" if b == "reject" else "worsened"
    if a == "none":
        return "improved"
    if b == "none":
        return "worsened"
    return "moved"


def retrieval_verdict(old: dict, new: dict) -> str:
    a, b = old.get("query_ids"), new.get("query_ids")
    if old["retrieved"] is None or new["retrieved"] is None or a is None or b is None:
        return "no trace"
    return "same retrieval" if a == b else "retrieval changed"


def pass_paths(path: Path) -> List[Path]:
    """The sheet and its repeat passes ``<stem>.r2.md`` .. ``<stem>.r5.md`` that exist."""
    return [path] + [q for k in range(2, MAX_PASS + 1)
                     if (q := path.with_name(f"{path.stem}.r{k}{path.suffix}")).is_file()]


def combine(passes: List[Dict[str, dict]]) -> Tuple[Dict[str, dict], int]:
    """Pass 1's rows with each outcome replaced by the majority over the passes that have the
    question (``split`` without one), plus how many questions' passes disagreed."""
    rows: Dict[str, dict] = {}
    disagreed = 0
    for q, first in passes[0].items():
        runs = [p[q]["outcome"] for p in passes if q in p]
        top, n = Counter(runs).most_common(1)[0]
        disagreed += len(set(runs)) > 1
        rows[q] = {**first, "runs": runs, "outcome": top if 2 * n > len(runs) else "split"}
    return rows, disagreed


def sign_test(improved: int, worsened: int) -> Optional[float]:
    """Exact two-sided binomial p for improved vs worsened under "no real change"."""
    n = improved + worsened
    if n == 0:
        return None
    k = min(improved, worsened)
    tail = sum(comb(n, i) for i in range(k + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def read_qset(path: Path) -> Dict[str, str]:
    """question id -> the layer the Q-set expects to answer it (column 5)."""
    want: Dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines()[1:]:
        cols = line.split("\t")
        if len(cols) >= 5 and cols[0]:
            want[cols[0]] = cols[4]
    return want


def expected_layer_table(old: Dict[str, dict], new: Dict[str, dict], want: Dict[str, str]) -> List[dict]:
    table = []
    for layer in ANSWERED:
        ids = [q for q in old if q in new and want.get(q) == layer]
        if ids:
            table.append({"layer": layer, "questions": len(ids),
                          "old": sum(1 for q in ids if old[q]["outcome"] == layer),
                          "new": sum(1 for q in ids if new[q]["outcome"] == layer)})
    return table


def compare(old: Dict[str, dict], new: Dict[str, dict], want: Optional[Dict[str, str]] = None,
            meta: Optional[dict] = None) -> dict:
    """``meta``: per side ``{"window": …, "passes": n, "disagreed": k}`` from ``load``."""
    meta = meta or {}
    for rows in (old, new):  # rows built by hand (tests) have not been through load
        if any("query_ids" not in r for r in rows.values()):
            window_source(rows)
    shared = sorted(set(old) & set(new), key=lambda q: int(q[1:]))
    counts = {"improved": 0, "worsened": 0, "moved": 0, "same": 0, "not-comparable": 0}
    changed = []
    same_but_retrieval_moved = 0
    for q in shared:
        kind = change(old[q], new[q])
        counts[kind] += 1
        verdict = retrieval_verdict(old[q], new[q])
        if kind == "same":
            same_but_retrieval_moved += verdict == "retrieval changed"
            continue
        changed.append({"id": q, "category": new[q]["category"], "change": kind,
                        "old": old[q]["outcome"], "new": new[q]["outcome"], "retrieval": verdict,
                        "old_runs": old[q].get("runs"), "new_runs": new[q].get("runs")})
    return {
        "schema": "ccc.nunchi-bench-compare.v1",
        "sides": {"old": meta.get("old") or {}, "new": meta.get("new") or {}},
        "questions": len(shared),
        "only_old": sorted(set(old) - set(new)), "only_new": sorted(set(new) - set(old)),
        "counts": counts, "changed": changed,
        "unchanged_with_retrieval_change": same_but_retrieval_moved,
        "sign_test_p": sign_test(counts["improved"], counts["worsened"]),
        "expected_layer": expected_layer_table(old, new, want) if want else [],
    }


def render(result: dict, old_name: str, new_name: str) -> str:
    c = result["counts"]
    lines = [f"# nunchi bench compare: {old_name} -> {new_name}", "",
             f"- questions in both: {result['questions']}",
             f"- improved {c['improved']} · worsened {c['worsened']} · moved between layers {c['moved']}"
             f" · unchanged {c['same']} · not comparable {c['not-comparable']}"]
    for side, name in (("old", old_name), ("new", new_name)):
        m = result.get("sides", {}).get(side) or {}
        if m.get("passes", 1) > 1:
            lines.append(f"- {name}: {m['passes']} passes, majority per question — passes disagreed on "
                         f"{m['disagreed']} question(s)")
        if m.get("window") == "inferred":
            lines.append(f"- {name}: recency window inferred (sheet predates window=)")
    p = result["sign_test_p"]
    if p is not None:
        note = "indistinguishable from noise" if p > 0.05 else "unlikely to be noise"
        lines.append(f"- sign test (improved vs worsened): p = {p:.3f} — {note}")
    if result["unchanged_with_retrieval_change"]:
        lines.append(f"- unchanged outcome but different retrieval: {result['unchanged_with_retrieval_change']}")
    for key, label in (("only_old", old_name), ("only_new", new_name)):
        if result[key]:
            lines.append(f"- only in {label}: {', '.join(result[key])}")
    for row in result["expected_layer"]:
        lines.append(f"- expected {row['layer']} ({row['questions']} questions): "
                     f"answered by {row['layer']} {row['old']} -> {row['new']}")
    if result["changed"]:
        runs = any(len(r.get(k) or []) > 1 for r in result["changed"] for k in ("old_runs", "new_runs"))
        head = "| question | category | change | old | new | retrieval |" + (" passes old → new |" if runs else "")
        lines += ["", head, "|" + "---|" * (head.count("|") - 1)]
        for r in result["changed"]:
            row = f"| {r['id']} | {r['category']} | {r['change']} | {r['old']} | {r['new']} | {r['retrieval']} |"
            if runs:
                row += f" {'/'.join(r.get('old_runs') or [])} → {'/'.join(r.get('new_runs') or [])} |"
            lines.append(row)
    return "\n".join(lines) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="compare two nunchi bench sheets question by question (#2885)")
    ap.add_argument("old")
    ap.add_argument("new")
    ap.add_argument("--qset", help="bench-qset.tsv, for the expected-layer breakdown")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-repeats", action="store_true", help="ignore repeat passes (<sheet>.rK.md)")
    args = ap.parse_args(argv)
    sheets: List[Tuple[str, Dict[str, dict]]] = []
    meta: dict = {}
    for side, name in (("old", args.old), ("new", args.new)):
        paths = [Path(name)] if args.no_repeats else pass_paths(Path(name))
        passes = []
        for path in paths:
            try:
                rows = parse_sheet(path.read_text(encoding="utf-8"))
            except OSError as exc:
                print(f"bench-compare: cannot read {path}: {type(exc).__name__}", file=sys.stderr)
                return 2
            if not rows:
                print(f"bench-compare: no bench rows in {path}", file=sys.stderr)
                return 2
            passes.append(rows)
        window = window_source(passes[0])
        combined, disagreed = combine(passes)
        meta[side] = {"window": window, "passes": len(passes), "disagreed": disagreed}
        sheets.append((Path(name).name, combined))
    want = None
    if args.qset:
        try:
            want = read_qset(Path(args.qset))
        except OSError as exc:
            print(f"bench-compare: cannot read {args.qset}: {type(exc).__name__}", file=sys.stderr)
            return 2
    result = compare(sheets[0][1], sheets[1][1], want, meta)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True) if args.json
          else render(result, sheets[0][0], sheets[1][0]), end="" if not args.json else "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
