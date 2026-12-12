#!/usr/bin/env python3
"""Weekly fleet awards -> one line group in the 09:00 fleet-alerts digest (#3125).

Reads the same hub records as ``spans-weekly.py`` (#2899) —
``<state>/spans-view/data/<day>/<node>.json`` plus ``_status.json`` — for the
previous Monday-Sunday (KST), picks a handful of light-hearted awards and,
with ``--apply``, writes ONE owner-only ``tier=info`` push-spool record
(``event=FleetAwards``, dedup ``FleetAwards:<YYYY-Www>``) that the
fleet-alerts relay holds for its daily 09:00 KST digest (owner decision on
#3125: inside the digest, no separate message). It opens no connection to
any node and copies numbers, node names and identifier-shaped tool names only.

  spans-awards.py [--week YYYY-Www] [--nodes "a b c"] [--apply] [--force]

Without ``--apply`` the text is printed and nothing is written (dry run).

The digest shows an item as its first line (120 bytes) plus two detail lines
(100 bytes each), so the awards are packed in priority order into lines of
that size: the first three lines are what the owner sees in the digest; any
further line stays in the stored alert. Wording avoids the digest's
"attention" patterns (``실패 <n>``, ``FAILED`` …) so the item is not
re-ordered as a problem.

Awards (provisional thresholds, tune after the first weeks):

- 🏃 최다 출근 — most turns;
- 🎯 정밀 손놀림 — lowest tool error rate (≥ ``MIN_CALLS`` tool calls);
- 🪙 알뜰 — lowest cost per turn (≥ ``MIN_TURNS`` turns);
- 💸 큰손 — highest cost per turn (≥ ``MIN_TURNS`` turns), with its share of
  the fleet cost and a hint to check models/cache;
- 🤝 A2A 일꾼 — most a2a ok spans;
- 📈 급성장 / 😴 휴식 — turns per collected day vs the week before, at the
  ``spans-weekly`` big-change thresholds (≥2× / ≤0.5×);
- 🔧 개선 — largest drop in tool error rate vs the week before (≥
  ``MIN_CALLS`` calls in both weeks);
- 🐛 말썽 도구 — the tool with the highest fleet-wide error rate (≥
  ``MIN_TOOL_CALLS`` calls).

Only nodes with at least ``MIN_DAYS`` collected days compete. Ties share the
award (at most three names). No last-place award.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import secrets
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Sequence

HERE = Path(__file__).resolve().parent


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


weekly = _load("ccc_spans_weekly", "spans-weekly.py")
view = weekly.view

NOTIFY_EVENT = "FleetAwards"
MIN_DAYS = 5
MIN_CALLS = 300
MIN_TURNS = 50
MIN_TOOL_CALLS = 3
MAX_WINNERS = 3
HEAD_BYTES = 120   # fleet_alerts_policy.DIGEST_LINE_CHARS
DETAIL_BYTES = 100  # fleet_alerts_policy.DIGEST_DETAIL_CHARS
MAX_LINES = 8
SEP = " · "
PAGE_HINT = "자세히: Wiki pages/services/span-rollup.md"


class UsageError(ValueError):
    """Bad arguments or input; exit 2."""


# ---------------------------------------------------------------------- awards


def _best(scores: dict[str, float], highest: bool) -> list[str]:
    """Names with the best score (ties share), sorted, at most MAX_WINNERS."""
    if not scores:
        return []
    target = max(scores.values()) if highest else min(scores.values())
    return sorted(n for n, v in scores.items() if abs(v - target) < 1e-9)[:MAX_WINNERS]


def _tool_label(name: str) -> str:
    """``mcp__server__tool`` -> ``server.tool``; other names unchanged."""
    parts = name.split("__")
    return ".".join(parts[1:]) if len(parts) >= 3 and parts[0] == "mcp" else name


def _names(winners: list[str]) -> str:
    return "·".join(winners)


def _usage_chips(live: dict, fleet_cost: float) -> list[str]:
    """Most turns, lowest error rate, cheapest and priciest cost per turn."""
    chips: list[str] = []
    turns = {n: float(v["turns"]) for n, v in live.items() if v["turns"] > 0}
    if turns:
        won = _best(turns, True)
        chips.append(f"🏃 최다 출근 {_names(won)} {live[won[0]]['turns']:,}턴")
    rates = {n: 100.0 * v["errors"] / v["calls"] for n, v in live.items() if v["calls"] >= MIN_CALLS}
    if rates:
        won = _best(rates, False)
        chips.append(f"🎯 정밀 손놀림 {_names(won)} 오류율 {rates[won[0]]:.1f}%")
    per_turn = {n: v["cost"] / v["turns"] for n, v in live.items() if v["turns"] >= MIN_TURNS}
    if per_turn:
        cheap = _best(per_turn, False)
        chips.append(f"🪙 알뜰 {_names(cheap)} 턴당 ${per_turn[cheap[0]]:.2f}")
        big = _best(per_turn, True)
        if len(per_turn) >= 2 and set(big) != set(cheap):
            share = 100.0 * live[big[0]]["cost"] / fleet_cost if fleet_cost else 0.0
            chips.append(f"💸 큰손 {_names(big)} 턴당 ${per_turn[big[0]]:.2f}"
                         f"(비용 {share:.0f}%) → 모델·캐시 확인")
    a2a = {n: float(v["a2a"]["ok"]) for n, v in live.items() if v["a2a"] and v["a2a"]["ok"] > 0}
    if a2a:
        won = _best(a2a, True)
        chips.append(f"🤝 A2A 일꾼 {_names(won)} {int(a2a[won[0]]):,}건")
    return chips


def _comparable(live: dict, prev: dict) -> dict[str, tuple[dict, dict]]:
    """Nodes eligible this week that also had enough collected days the week before."""
    out = {}
    for n, v in live.items():
        before = prev.get(n)
        if before and before["days"] >= MIN_DAYS:
            out[n] = (v, before)
    return out


def _trend_chips(live: dict, prev: dict, low: float, high: float) -> list[str]:
    """Rise / rest in turns per collected day, and the biggest error-rate drop."""
    chips: list[str] = []
    pairs = _comparable(live, prev)
    ratio = {n: (v["turns"] / v["days"]) / (b["turns"] / b["days"])
             for n, (v, b) in pairs.items() if b["turns"] > 0}
    rising = {n: r for n, r in ratio.items() if r >= high}
    if rising:
        won = _best(rising, True)
        chips.append(f"📈 급성장 {_names(won)} {rising[won[0]]:.1f}배")
    resting = {n: r for n, r in ratio.items() if r <= low}
    if resting:
        won = _best(resting, False)
        chips.append(f"😴 휴식 {_names(won)} {resting[won[0]]:.2f}배")
    drop = {n: 100.0 * b["errors"] / b["calls"] - 100.0 * v["errors"] / v["calls"]
            for n, (v, b) in pairs.items() if b["calls"] >= MIN_CALLS and v["calls"] >= MIN_CALLS}
    drop = {n: d for n, d in drop.items() if d > 0}
    if drop:
        won = _best(drop, True)
        chips.append(f"🔧 개선 {_names(won)} 오류율 -{drop[won[0]]:.1f}%p")
    return chips


def _tool_chip(nodes: list[str], cur: dict) -> list[str]:
    """The tool with the highest fleet-wide error rate."""
    tools: dict[str, list[int]] = {}
    for n in nodes:
        for name, slot in cur[n]["tools"].items():
            acc = tools.setdefault(name, [0, 0])
            acc[0] += slot["calls"]
            acc[1] += slot["errors"]
    bad = {name: 100.0 * e / c for name, (c, e) in tools.items() if c >= MIN_TOOL_CALLS and e > 0}
    if not bad:
        return []
    worst = _best(bad, True)[0]
    calls, errors = tools[worst]
    return [f"🐛 말썽 도구 {_tool_label(worst)} {errors}/{calls}회 → 이슈 확인"]


def compute(nodes: list[str], cur: dict, prev: dict, low: float, high: float) -> list[str]:
    """Award chips in priority order (each a short one-liner, no trailing period)."""
    live = {n: cur[n] for n in nodes if cur[n]["days"] >= MIN_DAYS}
    if not live:
        return []
    fleet_cost = sum(node["cost"] for node in cur.values())
    return (_usage_chips(live, fleet_cost) + _trend_chips(live, prev, low, high)
            + _tool_chip(nodes, cur))


# ---------------------------------------------------------------------- render


def _size(text: str) -> int:
    return len(text.encode("utf-8"))


def _fit(text: str, limit: int) -> str:
    data = text.encode("utf-8")
    return text if len(data) <= limit else data[: limit - 3].decode("utf-8", "ignore") + "…"


def pack(header: str, chips: list[str]) -> list[str]:
    """First fit in priority order: each chip goes on the earliest line with room.

    Line 1 is the header (``HEAD_BYTES``); later lines are ``DETAIL_BYTES``. The
    digest shows the first three lines, so a short chip may move up past a long
    one instead of leaving a half-empty line above it.
    """
    lines = [header]
    for chip in chips:
        for i, line in enumerate(lines):
            joiner = " — " if line == header else SEP
            if _size(line + joiner + chip) <= (HEAD_BYTES if i == 0 else DETAIL_BYTES):
                lines[i] = line + joiner + chip
                break
        else:
            if len(lines) < MAX_LINES:
                lines.append(_fit(chip, DETAIL_BYTES))
    return lines


def render(monday: date, nodes: list[str], cur: dict, prev: dict, low: float, high: float) -> str:
    week = weekly.week_id(monday)
    header = f"🏆 플릿 시상식 {week}"
    chips = compute(nodes, cur, prev, low, high)
    if not chips:
        return f"{header} — 이번 주 수상 없음(수집일 {MIN_DAYS}일 이상인 노드 없음)\n"
    lines = pack(header, chips)
    if len(lines) < MAX_LINES:
        lines.append(f"{weekly.week_range(monday)} KST · {PAGE_HINT}")
    return "\n".join(lines) + "\n"


def build(data_dir: Path, monday: date, nodes: Optional[list[str]], low: float, high: float) -> str:
    names = nodes if nodes is not None else weekly.week_nodes(data_dir, monday)
    if not names:
        return f"🏆 플릿 시상식 {weekly.week_id(monday)} — 이번 주 수집 기록 없음\n"
    cur = weekly.load_week(data_dir, monday, names)
    prev = weekly.load_week(data_dir, monday - timedelta(weeks=1), names)
    return render(monday, names, cur, prev, low, high)


# -------------------------------------------------------------------- delivery


def _state_dir(args: argparse.Namespace) -> Path:
    return Path(args.state_dir).expanduser()


def resolve_node(state: Path) -> str:
    """Same order as spans-rollup.py: CCC_NODE, <state>/node.txt, hostname."""
    node = os.environ.get("CCC_NODE", "").strip()
    if node:
        return node
    try:
        text = (state / "node.txt").read_text(encoding="utf-8").strip()
        if text:
            return text
    except OSError:
        pass
    import socket

    return socket.gethostname().split(".")[0] or "node"


def push_spool_dir(state: Path) -> Path:
    raw = os.environ.get("CCC_PUSH_SPOOL")
    return Path(raw).expanduser() if raw else state / "telegram-spool"


def write_spool(text: str, week: str, state: Path, now: datetime) -> Path:
    """One owner-only ``tier=info`` record (0600, atomic rename)."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import ccc_secure_fs

    spool = push_spool_dir(state)
    spool.mkdir(parents=True, exist_ok=True)
    stamp = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "ts": stamp,
        "event": NOTIFY_EVENT,
        "node": resolve_node(state),
        "text": text.rstrip("\n"),
        "dedup": f"{NOTIFY_EVENT}:{week}",
        "tier": "info",
    }
    name = f"{stamp.replace(':', '-')}-{NOTIFY_EVENT}-{os.getpid()}-{secrets.token_hex(4)}.json"
    path = spool / name
    ccc_secure_fs.atomic_write_text(path, json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n", mode=0o600)
    return path


def sent_marker(state: Path, week: str) -> Path:
    return state / "spans-awards" / f"sent-{week}"


# ------------------------------------------------------------------------- cli


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Weekly fleet awards -> 09:00 fleet-alerts digest (#3125).")
    parser.add_argument("--week", help="ISO week YYYY-Www (default: the last complete week, KST)")
    parser.add_argument("--nodes", help="space-separated node names (default: $CCC_FLEET_NODES, "
                                        "else every node the week's status files name)")
    parser.add_argument("--state-dir", default=os.environ.get("CCC_STATE_DIR") or str(Path.home() / ".claude" / "state"))
    parser.add_argument("--data-dir", help="record folder (default: <state-dir>/spans-view/data)")
    parser.add_argument("--turns-low", type=float, default=None)
    parser.add_argument("--turns-high", type=float, default=None)
    parser.add_argument("--apply", action="store_true", help="write the push-spool record (default: print only)")
    parser.add_argument("--force", action="store_true", help="with --apply: write again for a week already sent")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        now = view.clock()
        weekly_args = argparse.Namespace(error_rate_pp=None, turns_low=args.turns_low, turns_high=args.turns_high,
                                         data_dir=args.data_dir, state_dir=args.state_dir, nodes=args.nodes)
        _pp, low, high = weekly._thresholds(weekly_args)
        monday = weekly.check_week(weekly.parse_week(args.week), now) if args.week else weekly.latest_week(now)
        data_dir = weekly._data_dir(weekly_args)
        nodes = weekly._nodes(weekly_args)
        text = build(data_dir, monday, nodes, low, high)
        week = weekly.week_id(monday)
        if not args.apply:
            sys.stdout.write(text)
            return 0
        state = _state_dir(args)
        marker = sent_marker(state, week)
        if marker.exists() and not args.force:
            print(json.dumps({"ok": True, "week": week, "skipped": "already-sent"}, ensure_ascii=False))
            return 0
        path = write_spool(text, week, state, now)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(path.name + "\n", encoding="utf-8")
        os.chmod(marker, 0o600)
        print(json.dumps({"ok": True, "week": week, "spool": path.name}, ensure_ascii=False))
        return 0
    except (UsageError, weekly.UsageError, view.UsageError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    sys.exit(main())
