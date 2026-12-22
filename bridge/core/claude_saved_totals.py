"""Where a resumed Claude session's running usage totals start.

A ``ResultMessage`` reports running totals, and the CLI does not restart them
at zero for a resumed session: when the transcript holds a ``cost-state``
entry — written when the CLI exits cleanly — the new process continues from
the last one, so its first result already carries every earlier turn. The
bridge's own record of what it has counted lives in memory and is gone after a
restart, so that first result was recorded as one turn costing the whole
session. A session kept for days repeated that on every bridge restart.

The entry the CLI continues from is the exact baseline. A snapshot persisted by
the bridge would not be: after an unclean exit the CLI falls back to an older
entry, and the first total can then be *lower* than the last one the bridge saw.

Body-free: only the ``cost-state`` line is parsed, and only its numbers and
model ids are read.
"""

from __future__ import annotations

import json
import mmap
from pathlib import Path

from telegram_bot.core.conversation_paths import resolve_conversation_file
from telegram_bot.core.usage import (
    ModelUsage,
    UsageSnapshot,
    delta_from_snapshots,
    parse_claude_totals,
)

# Quotes inside a JSON string are escaped, so message text cannot match this.
_COST_STATE_MARK = b'"type":"cost-state"'
# A real entry is a few hundred bytes per model; anything huge is not one.
_MAX_ENTRY_BYTES = 256 * 1024

NO_SAVED_TOTALS = UsageSnapshot(provider="claude", total_cost_usd=0.0)


def load_saved_claude_totals(conversations_dir: Path, session_id: str) -> UsageSnapshot:
    """The totals the CLI will continue ``session_id`` from (zero when none).

    Call it before the CLI starts. Never raises: an unreadable transcript reads
    as "nothing saved", which is how every resume was treated before.
    """

    try:
        path = resolve_conversation_file(Path(conversations_dir), session_id)
        if path is None:
            return NO_SAVED_TOTALS
        with path.open("rb") as handle, mmap.mmap(
            handle.fileno(), 0, access=mmap.ACCESS_READ
        ) as data:
            end = len(data)
            while (hit := data.rfind(_COST_STATE_MARK, 0, end)) != -1:
                start = data.rfind(b"\n", 0, hit) + 1
                stop = data.find(b"\n", hit)
                stop = len(data) if stop == -1 else stop
                saved = _parse_entry(data[start:stop]) if stop - start <= _MAX_ENTRY_BYTES else None
                if saved is not None:
                    return saved
                end = start
    except (OSError, ValueError, RuntimeError):
        # ValueError covers an empty file, which cannot be mapped.
        pass
    return NO_SAVED_TOTALS


def _parse_entry(line: bytes) -> UsageSnapshot | None:
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    if not isinstance(entry, dict) or entry.get("type") != "cost-state":
        return None
    saved = parse_claude_totals(entry.get("totalCostUSD"), entry.get("modelUsage"))
    return saved if saved.total_cost_usd is not None else None


def delta_from_saved_totals(saved: UsageSnapshot, current: UsageSnapshot) -> UsageSnapshot:
    """The first turn after a (re)start, given what the CLI continued from.

    ``saved`` is subtracted only when ``current`` really continues it. A CLI
    that started over at zero reports less than ``saved`` on some counter, and
    then ``current`` already is the turn.
    """

    return delta_from_snapshots(saved if _continues(saved, current) else None, current)


def _continues(saved: UsageSnapshot, current: UsageSnapshot) -> bool:
    if (current.total_cost_usd or 0.0) < (saved.total_cost_usd or 0.0):
        return False
    now = {entry.model: entry for entry in current.models}
    return all(
        entry.model in now and _at_least(now[entry.model], entry) for entry in saved.models
    )


def _at_least(entry: ModelUsage, floor: ModelUsage) -> bool:
    return (
        entry.input_tokens >= floor.input_tokens
        and entry.output_tokens >= floor.output_tokens
        and entry.cache_read_input_tokens >= floor.cache_read_input_tokens
        and entry.cache_creation_input_tokens >= floor.cache_creation_input_tokens
    )
