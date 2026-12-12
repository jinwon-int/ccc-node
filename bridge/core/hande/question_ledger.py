"""Open-question ledger for the 「한데」 bridge (#3120, family-messenger#1039 §10).

Hande keeps every agent question open until it is answered, and since
AGENT-CHOICES-V1 §10 several questions can be open at once. Each question gets
a management number ``Q<seq>`` (the relay ``seq`` of the question message),
and the owner's answer carries it as a ReplyQuote v2 head
(``> name #seq: [답변 필요] 하나만 선택 · 3개`` + blank line + answer), which
the bot expands to ``[답장 대상 #seq · name]`` + the original text.

The bridge never learns the seq of the messages the bot posts for it (there is
no ``posted`` frame — method 2 of #3120, no bot change). So this ledger records
each question by turn id, time, kind and item count, and fills in ``seq`` when
an answer names it. A question is matched to a numbered answer by:

1. a ledger row that already has that seq,
2. the bot's expansion — the original text it quotes contains the question
   block, whose fingerprint the row stores,
3. the quote summary (kind, mode, item count) — the most recent open row
   without a seq.

An unnumbered answer (a hand-typed ``1``, an old app) goes to the most recent
open question of the room, as Hande does (§10.4).

States: ``open`` → ``answered`` | ``dismissed`` | ``superseded``. Rows are
never closed by age; the SessionStart renderer reminds once after seven days.

Privacy: the file is node-local, mode 0600, and holds no question text, no
labels and no approval phrases — only kind, counts, a short fingerprint of the
question block, ids and times. Everything here is best-effort: callers wrap
it so a ledger failure never touches a turn.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

LEDGER_VERSION = 1
STATE_OPEN = "open"
STATE_ANSWERED = "answered"
STATE_DISMISSED = "dismissed"
STATE_SUPERSEDED = "superseded"
CLOSED_STATES = frozenset({STATE_ANSWERED, STATE_DISMISSED, STATE_SUPERSEDED})

# Closed rows are kept this long for later matching, then pruned.
CLOSED_RETENTION_S = 30 * 24 * 60 * 60
MAX_ROWS = 200
MAX_SCAN_CHARS = 200_000

_FENCE = re.compile(r"^[ \t]*```")
_ITEM = re.compile(r"^ {0,3}([0-9]{1,2})[.)][ \t]+\S")
_BLANK = re.compile(r"^[ \t]*$")
_QUOTE_LINE = re.compile(r"^[ \t]*>")
_ONE_WORD = re.compile(r"(^|[^a-z0-9])one([^a-z0-9]|$)")
_ANSWER_HEADERS = ("[답변 필요]", "[answer needed]")
_ASK_MARKS = ("[직접 답변]", "[direct answer]")
_EXPANDED = re.compile(r"^\[답장 대상 #([0-9]{1,18}) · [^\n]*\]\n")
_SUMMARY_CHOICE = re.compile(r"^\[답변 필요\] (하나만 선택|여러 개 선택) · ([0-9]{1,2})개$")
_SUPERSEDE = re.compile(r"^대체[ \t]*:(.*)$")
_SUPERSEDE_Q = re.compile(r"^Q([0-9]{1,18})$")
_NUMBER_TOKEN = re.compile(r"^([0-9]{1,2})(?:[ \t]*번)?$")


def _fingerprint(lines: Iterable[str]) -> str:
    joined = "\n".join(line.replace("**", "").replace("__", "").strip() for line in lines)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def _lines(text: str) -> list[str]:
    return text[:MAX_SCAN_CHARS].replace("\r\n", "\n").split("\n")


def scan_question(text: object) -> Optional[dict[str, Any]]:
    """The question in one agent message (§10 ``questionOf``), else ``None``.

    A ``[답변 필요]`` block wins over a ``[직접 답변]`` line (the card comes
    first, §7.1); of several blocks the last one counts. Returns
    ``{"kind": "choice", "mode", "count", "fp"}`` or ``{"kind": "ask", "fp"}``.
    """

    if not isinstance(text, str) or not text:
        return None
    lines = _lines(text)
    fence = False
    choice: Optional[dict[str, Any]] = None
    ask: Optional[dict[str, Any]] = None
    i = 0
    while i < len(lines):
        line = lines[i]
        if _FENCE.match(line):
            fence = not fence
            i += 1
            continue
        if fence:
            i += 1
            continue
        lower = line.lower()
        if any(header in lower for header in _ANSWER_HEADERS):
            items: list[str] = []
            j = i + 1
            while j < len(lines):
                match = _ITEM.match(lines[j])
                if match and int(match.group(1)) == len(items) + 1:
                    items.append(lines[j])
                    j += 1
                    continue
                break
            if items:
                mode = "one" if ("하나만" in line or _ONE_WORD.search(lower)) else "many"
                choice = {
                    "kind": "choice",
                    "mode": mode,
                    "count": len(items),
                    "fp": _fingerprint([line, *items]),
                }
                i = j
                continue
        stripped = line.strip()
        bare = stripped.lstrip("*_").strip()
        if ask is None and any(bare.lower().startswith(mark) for mark in _ASK_MARKS):
            ask = {"kind": "ask", "fp": _fingerprint([stripped])}
        i += 1
    return choice or ask


def supersede_of(text: object) -> Optional[dict[str, Any]]:
    """A ``대체:`` line set (§10.5): ``{"seqs": [...], "previous": bool}`` or ``None``."""

    if not isinstance(text, str) or "대체" not in text:
        return None
    seqs: set[int] = set()
    previous = False
    hit = False
    fence = False
    for raw in _lines(text):
        if _FENCE.match(raw):
            fence = not fence
            continue
        if fence:
            continue
        match = _SUPERSEDE.match(raw.replace("**", "").replace("__", "").strip(" \t"))
        if not match:
            continue
        found: list[int] = []
        prev = False
        ok = True
        for token in (part.strip(" \t") for part in match.group(1).split(",")):
            q = _SUPERSEDE_Q.match(token)
            if q and int(q.group(1)) > 0:
                found.append(int(q.group(1)))
            elif token == "직전":
                prev = True
            else:
                ok = False
                break
        if not ok:
            continue
        hit = True
        seqs.update(found)
        previous = previous or prev
    return {"seqs": sorted(seqs), "previous": previous} if hit else None


def _strip_leading_quotes(text: str) -> str:
    lines = text.replace("\r\n", "\n").split("\n")
    start = 0
    while start < len(lines) and (_QUOTE_LINE.match(lines[start]) or _BLANK.match(lines[start])):
        start += 1
    return "\n".join(lines[start:])


def parse_reply(prompt: object) -> dict[str, Any]:
    """Which question an owner message points at (§10.3) and its answer body.

    Returns ``{"seq", "body", "fps", "summary"}``: ``seq`` from the bot's
    expansion header or a ReplyQuote v2 head (else ``None``), ``body`` the
    answer text (expansion: the last paragraph; quote: what follows the
    leading quote lines), ``fps`` fingerprints of question blocks found in an
    expanded original, ``summary`` the v2 head summary (raw quote only).
    """

    out: dict[str, Any] = {"seq": None, "body": "", "fps": [], "summary": None}
    if not isinstance(prompt, str):
        return out
    text = prompt[:MAX_SCAN_CHARS].replace("\r\n", "\n")
    expanded = _EXPANDED.match(text)
    if expanded:
        out["seq"] = int(expanded.group(1))
        rest = text[expanded.end():]
        cut = rest.rfind("\n\n")
        out["body"] = rest[cut + 2:] if cut >= 0 else rest
        found = scan_question(rest[:cut] if cut >= 0 else "")
        if found:
            out["fps"] = [found["fp"]]
        return out
    if text.startswith("> "):
        gap = text.find("\n\n", 2)
        if gap >= 0:
            head = text[2:gap]
            quote = head.strip(" \t")
            if "\n" not in head and quote and text[gap + 2:].strip():
                colon = quote.find(": ")
                label = quote[:colon] if colon >= 0 else ""
                hash_at = label.rfind("#")
                if hash_at >= 0 and (hash_at == 0 or label[hash_at - 1] == " "):
                    digits = label[hash_at + 1:]
                    if re.fullmatch(r"[0-9]{1,18}", digits) and int(digits) > 0:
                        out["seq"] = int(digits)
                        out["summary"] = quote[colon + 2:]
    out["body"] = _strip_leading_quotes(text)
    return out


def is_dismiss(body: str) -> bool:
    """§9.2: ``답변 안 함`` / ``No answer`` after the leading quote lines."""

    rest = _strip_leading_quotes(body).strip(" \t\r\n")
    if rest.endswith("."):
        rest = rest[:-1]
    rest = re.sub(r"[ \t]", "", rest)
    return rest == "답변안함" or rest.lower() == "noanswer"


def answer_numbers(body: str, count: int, mode: str) -> Optional[list[int]]:
    """§2 answer judgement (number list or card lines), within ``1..count``; ``one`` takes one."""

    text = body.replace("\r\n", "\n").strip(" \t\n")
    numbers: list[int] = []
    lines = [line for line in text.split("\n") if not _BLANK.match(line)]
    if lines and all(_ITEM.match(line) for line in lines):
        numbers = [int(_ITEM.match(line).group(1)) for line in lines]  # type: ignore[union-attr]
    else:
        flat = text[:-1].rstrip() if text.endswith(".") else text
        if not flat or "\n" in flat:
            return None
        tokens = [t for t in re.split(r"[ \t]*(?:->|[,，、/+→])[ \t]*|[ \t]+", flat) if t != ""]
        for token in tokens:
            match = _NUMBER_TOKEN.match(token)
            if not match:
                return None
            numbers.append(int(match.group(1)))
    picked = sorted(set(numbers))
    if not picked or any(n < 1 or n > count for n in picked):
        return None
    if mode == "one" and len(picked) > 1:
        return None
    return picked


class QuestionLedger:
    """The node-local open-question ledger (one JSON file, mode 0600)."""

    def __init__(self, path: str | os.PathLike[str], *, clock: Any = time.time) -> None:
        self.path = Path(path).expanduser()
        self._clock = clock

    # ---- storage -----------------------------------------------------------
    def load(self) -> list[dict[str, Any]]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        rows = raw.get("questions") if isinstance(raw, dict) else None
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def _save(self, rows: list[dict[str, Any]]) -> None:
        now = float(self._clock())
        kept = [
            row
            for row in rows
            if row.get("state") not in CLOSED_STATES
            or now - float(row.get("closed_ts") or row.get("ts") or now) < CLOSED_RETENTION_S
        ]
        if len(kept) > MAX_ROWS:
            closed = [row for row in kept if row.get("state") in CLOSED_STATES]
            drop = {id(row) for row in closed[: len(kept) - MAX_ROWS]}
            kept = [row for row in kept if id(row) not in drop][-MAX_ROWS:]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"version": LEDGER_VERSION, "questions": kept}, ensure_ascii=False)
        fd, tmp = tempfile.mkstemp(prefix=".question-ledger.", dir=str(self.path.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # ---- events ------------------------------------------------------------
    def on_agent_text(self, room: str, turn_id: str, text: object) -> Optional[dict[str, Any]]:
        """An agent answer went out: apply its ``대체:`` lines, then record its question."""

        if not isinstance(text, str):
            return None
        question = scan_question(text)
        supersede = supersede_of(text)
        if question is None and supersede is None:
            return None
        rows = self.load()
        now = float(self._clock())
        if supersede:
            open_rows = [row for row in rows if row.get("room") == room and row.get("state") == STATE_OPEN]
            targets = [row for row in open_rows if row.get("seq") in supersede["seqs"]]
            if supersede["previous"] and open_rows:
                targets.append(open_rows[-1])
            for row in targets:
                self._close(row, STATE_SUPERSEDED, turn_id, now)
        added = None
        if question is not None:
            added = {
                "id": f"{turn_id}:{int(now * 1000)}",
                "room": room,
                "turn_id": turn_id,
                "ts": now,
                "kind": question["kind"],
                "fp": question["fp"],
                "seq": None,
                "state": STATE_OPEN,
            }
            if question["kind"] == "choice":
                added["mode"] = question["mode"]
                added["count"] = question["count"]
            rows.append(added)
        self._save(rows)
        return added

    def on_owner_text(self, room: str, turn_id: str, prompt: object) -> Optional[dict[str, Any]]:
        """An owner message arrived: close the question it answers, if any. Returns the row."""

        rows = self.load()
        open_rows = [row for row in rows if row.get("room") == room and row.get("state") == STATE_OPEN]
        if not open_rows:
            return None
        reply = parse_reply(prompt)
        target = self._target(rows, open_rows, room, reply)
        if target is None:
            return None
        learned = reply["seq"] is not None and target.get("seq") is None
        if learned:
            target["seq"] = reply["seq"]
        now = float(self._clock())
        body = str(reply["body"])
        if is_dismiss(body):
            self._close(target, STATE_DISMISSED, turn_id, now)
        elif target.get("kind") == "ask":
            self._close(target, STATE_ANSWERED, turn_id, now)
        else:
            numbers = answer_numbers(body, int(target.get("count") or 0), str(target.get("mode") or "many"))
            if numbers is None:
                if learned:
                    self._save(rows)  # matched but not answered: keep the number for later
                return None
            self._close(target, STATE_ANSWERED, turn_id, now)
        self._save(rows)
        return target

    # ---- helpers -----------------------------------------------------------
    @staticmethod
    def _close(row: dict[str, Any], state: str, turn_id: str, now: float) -> None:
        row["state"] = state
        row["closed_ts"] = now
        row["closed_by"] = turn_id

    @staticmethod
    def _target(
        rows: list[dict[str, Any]],
        open_rows: list[dict[str, Any]],
        room: str,
        reply: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        seq = reply["seq"]
        if seq is None:
            return open_rows[-1]
        known = [row for row in rows if row.get("room") == room and row.get("seq") == seq]
        if known:
            row = known[-1]
            return row if row.get("state") == STATE_OPEN else None  # closed: nothing to do
        unnumbered = [row for row in open_rows if row.get("seq") is None]
        match = None
        if reply["fps"]:
            hits = [row for row in unnumbered if row.get("fp") in reply["fps"]]
            match = hits[-1] if hits else None
        if match is None and reply["summary"]:
            summary = str(reply["summary"])
            choice = _SUMMARY_CHOICE.match(summary)
            if choice:
                mode = "one" if choice.group(1) == "하나만 선택" else "many"
                count = int(choice.group(2))
                hits = [
                    row
                    for row in unnumbered
                    if row.get("kind") == "choice" and row.get("mode") == mode and row.get("count") == count
                ]
            elif summary.startswith("[직접 답변]"):
                hits = [row for row in unnumbered if row.get("kind") == "ask"]
            else:
                hits = []
            match = hits[-1] if hits else None
        return match


def open_questions(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Open rows, oldest first."""

    return sorted(
        (row for row in rows if row.get("state") == STATE_OPEN),
        key=lambda row: float(row.get("ts") or 0),
    )
