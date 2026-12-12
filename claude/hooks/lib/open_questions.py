#!/usr/bin/env python3
"""SessionStart renderer for the bridge's open-question ledger (#3120).

The 「한데」 bridge records every question an agent asks (``[답변 필요]`` block
or ``[직접 답변]`` line) in ``question-ledger.json`` and closes it when the
owner answers, dismisses it, or the agent supersedes it
(``bridge/core/hande/question_ledger.py``, family-messenger#1039 §10). This
module tells the *next* session which questions are still open, so a question
buried behind a newer one, a compaction or a new session is not forgotten.

Contract (same as ``pending_promises.py``):

* silent — prints nothing — when no question is open, so the loader's output
  stays byte-identical;
* fail-open — any malformed input prints nothing and exits 0;
* stdlib only, bounded output (``--max-bytes``, ``--max-rows``).

Questions are never closed by age. A question open for seven days or more is
listed once in a reminder section; the ids already reminded live in a separate
hook-owned file (``--reminded``), so this module never writes the bridge's
ledger. The ledger holds no question text, so neither does this output.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

STALE_S = 7 * 24 * 60 * 60
KST_OFFSET_S = 9 * 60 * 60


def _load_rows(path: Path) -> list[dict]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = raw.get("questions") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict) and row.get("state") == "open"]


def _ts(row: dict) -> float:
    try:
        return float(row.get("ts") or 0)
    except (TypeError, ValueError):
        return 0.0


def _kst(ts: float) -> str:
    return time.strftime("%m-%d %H:%M", time.gmtime(ts + KST_OFFSET_S)) + " KST"


def _label(row: dict) -> str:
    seq = row.get("seq")
    number = f"Q{seq}" if isinstance(seq, int) and seq > 0 else "번호 모름"
    if row.get("kind") == "choice":
        mode = "하나만 선택" if row.get("mode") == "one" else "여러 개 선택"
        count = row.get("count")
        kind = f"{mode} · {count}개" if isinstance(count, int) else mode
    else:
        kind = "직접 답변"
    room = str(row.get("room") or "?")
    turn = str(row.get("turn_id") or "?")
    return f"{number} · {kind} · {_kst(_ts(row))} 질문 · 방 {room} · turn {turn}"


def _load_reminded(path: Path | None) -> set[str]:
    if path is None:
        return set()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    ids = raw.get("reminded") if isinstance(raw, dict) else None
    return {str(item) for item in ids} if isinstance(ids, list) else set()


def _save_reminded(path: Path, ids: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".question-ledger-reminded.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"reminded": sorted(ids)}, handle)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def render(ledger: Path, reminded_path: Path | None, now: float, max_rows: int) -> str:
    rows = sorted(_load_rows(ledger), key=_ts)
    if not rows:
        return ""
    reminded = _load_reminded(reminded_path)
    lines = []
    for row in rows[:max_rows]:
        stale = now - _ts(row) >= STALE_S
        lines.append(f"- {_label(row)}" + ("  (7일+)" if stale else ""))
    if len(rows) > max_rows:
        lines.append(f"- …외 {len(rows) - max_rows}건 (오래된 것부터 보임)")
    fresh = [row for row in rows if now - _ts(row) >= STALE_S and str(row.get("id")) not in reminded]
    if fresh:
        lines.append("⏰ 7일 넘게 답을 기다리는 질문 — 다음 보고 때 한 번만 다시 알립니다(자동으로 닫지 않음):")
        lines.extend(f"- {_label(row)}" for row in fresh[:max_rows])
        if reminded_path is not None:
            still_open = {str(row.get("id")) for row in rows}
            try:
                _save_reminded(reminded_path, (reminded & still_open) | {str(row.get("id")) for row in fresh})
            except OSError:
                pass  # fail-open: it is reminded again next time
    return "\n".join(lines)


def _limit(text: str, max_bytes: int) -> str:
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    cut = data[:max_bytes].decode("utf-8", "ignore")
    return cut[: cut.rfind("\n")] if "\n" in cut else cut


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("ledger")
    parser.add_argument("--reminded", default=None)
    parser.add_argument("--now", type=float, default=None)
    parser.add_argument("--max-bytes", type=int, default=1024)
    parser.add_argument("--max-rows", type=int, default=8)
    try:
        args = parser.parse_args(argv)
        out = render(
            Path(args.ledger),
            Path(args.reminded) if args.reminded else None,
            time.time() if args.now is None else args.now,
            max(1, args.max_rows),
        )
        if out:
            sys.stdout.write(_limit(out, max(64, args.max_bytes)) + "\n")
    except (Exception, SystemExit):  # fail-open: never break the SessionStart hook
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
