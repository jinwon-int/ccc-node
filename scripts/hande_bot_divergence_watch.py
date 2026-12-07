#!/usr/bin/env python3
"""Page the owner once when a 「한데」 relay bot reports a room diverged from the relay.

family-messenger#942 B1/C1 (owner choice, 2026-12-07): the native relay bot
(steward) writes ``<rooms-dir>/health.json``; since family-messenger#813 and
#942 each room carries ``relay_diverged`` — ``null`` while the room is in step,
otherwise ``{"reason", "relay_epoch", "local_epoch"}`` (``epoch_regressed``,
``not_a_member`` or ``undecryptable_run``). The bot only *reports*; nothing
reached a person. This watch reads the health file(s) on the bot host and, per
room, writes one push-spool record when a divergence appears (tier ``action`` —
re-notified until answered) and one ``info`` record when it clears. The bot
code does not change.

Edge, not level: a state file remembers what is already open, so a divergence
that persists pages once — the fleet-alert receiver only folds repeats inside
its own short window. The page carries ``@fleet-alert opens=<key>`` and the
clear carries ``@fleet-alert resolves=<key>``, so the receiver stops the
re-notify chain of the open alert when the room comes back in step.

Run it from agent-cron as a command task (exit 0 when it ran; it pages through
the spool itself), e.g. every 5 minutes:

    scripts/agent-cron.sh add hande-bot-divergence-watch --schedule '*/5 * * * *' \\
      --timezone Asia/Seoul --notify owner-on-failure --catch-up-policy skip \\
      --argv python3 --argv <repo>/scripts/hande_bot_divergence_watch.py

A health file that is missing is not an error (this host runs no bot); one
that cannot be read or parsed is reported on stderr and leaves the state alone.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

EVENT = "HandeRelayDiverged"
DEFAULT_HEALTH = (
    "/var/lib/native-relay-bot/rooms/health.json",
    "~/.native-relay-bot/rooms/health.json",
)
HEALTH_READ_LIMIT = 1 << 18
STATE_VERSION = 1
# Receiver condition keys: [A-Za-z0-9][A-Za-z0-9._:-]{0,127}; the owner spool
# also masks any 24+ character run, so each part stays short.
_SAFE_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,19}$")
REASON_KO = {
    "epoch_regressed": "릴레이 방 epoch가 이 기기보다 뒤(릴레이가 오래된 스냅샷으로 돌아감)",
    "not_a_member": "내 그룹은 멤버로 아는데 릴레이가 not_a_member로 거부",
    "undecryptable_run": "내 epoch로 온 글을 잇달아 풀지 못함(같은 epoch의 다른 갈래)",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def key_part(value: object) -> str:
    """A short, receiver-safe key part; anything else becomes an 8-hex digest."""
    text = str(value)
    return text if _SAFE_PART.match(text) else hashlib.sha256(text.encode()).hexdigest()[:8]


def condition_key(room: str, reason: str, relay_epoch: object) -> str:
    return f"relay_diverged:{key_part(room)}:{key_part(reason)}:{key_part(relay_epoch)}"


def health_paths(args_paths: list[str]) -> list[Path]:
    if args_paths:
        names = args_paths
    else:
        raw = os.environ.get("CCC_HANDE_BOT_HEALTH", "").strip()
        names = [n for n in re.split(r"[\s,:]+", raw) if n] if raw else list(DEFAULT_HEALTH)
    return [Path(n).expanduser() for n in names]


def read_health(path: Path) -> dict | None:
    """The parsed file, ``None`` when absent; raises ``ValueError`` when unreadable."""
    try:
        with path.open("rb") as handle:
            raw = handle.read(HEALTH_READ_LIMIT + 1)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"{path}: {exc.strerror or exc}") from exc
    if len(raw) > HEALTH_READ_LIMIT:
        raise ValueError(f"{path}: larger than {HEALTH_READ_LIMIT} bytes")
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"{path}: not JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: not a JSON object")
    return data


def diverged_rooms(health: dict) -> dict[str, dict]:
    """``key -> {room, reason, relay_epoch, local_epoch}`` for every diverged room."""
    found: dict[str, dict] = {}
    rooms = health.get("rooms")
    for room in rooms if isinstance(rooms, list) else []:
        if not isinstance(room, dict):
            continue
        diverged = room.get("relay_diverged")
        name = room.get("room")
        if not isinstance(diverged, dict) or not isinstance(name, str) or not name:
            continue
        reason = str(diverged.get("reason") or "unknown")
        info = {"room": name, "reason": reason,
                "relay_epoch": diverged.get("relay_epoch"), "local_epoch": diverged.get("local_epoch")}
        found[condition_key(name, reason, info["relay_epoch"])] = info
    return found


def load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": STATE_VERSION, "open": {}}
    except (OSError, ValueError):
        # A damaged state file re-pages what is still diverged — safer than silence.
        return {"version": STATE_VERSION, "open": {}}
    if not isinstance(data, dict) or not isinstance(data.get("open"), dict):
        return {"version": STATE_VERSION, "open": {}}
    return data


def atomic_write(path: Path, payload: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def opened_text(node: str, info: dict, key: str, source: Path) -> str:
    reason = info["reason"]
    return "\n".join([
        f"🔀 한데 방이 릴레이와 어긋났습니다 — {node} 봇 · 방 `{info['room']}`",
        f"사유: `{reason}` — {REASON_KO.get(reason, '알 수 없는 사유')}",
        f"릴레이 epoch {info['relay_epoch']} · 이 기기 epoch {info['local_epoch']}",
        "알리기만 합니다(자동 복구 없음). 운영 문서의 「릴레이 손실 구간」 절차로 방을 확인하세요.",
        f"출처: {source}",
        f"@fleet-alert opens={key}",
    ])


def resolved_text(node: str, info: dict, key: str) -> str:
    return "\n".join([
        f"✅ 한데 방이 릴레이와 다시 맞습니다 — {node} 봇 · 방 `{info.get('room', '?')}` (사유 `{info.get('reason', '?')}` 해소)",
        f"@fleet-alert resolves={key}",
    ])


def write_spool(spool: Path, node: str, key: str, text: str, tier: str, kind: str) -> Path:
    ts = now_iso()
    record = {
        "version": 1, "ts": ts, "event": EVENT, "node": node, "text": text,
        "dedup": f"{EVENT}:{kind}:{key}", "tier": tier, "recipient": "owner",
        "redacted": True, "send": False, "delivery": "spooled",
    }
    # The receiver fingerprints the record name first: the same edge retried
    # (a lost 2xx) folds into one alert.
    digest = hashlib.sha256(f"{kind}:{key}".encode()).hexdigest()[:12]
    final = spool / f"{re.sub(r'[^0-9]', '', ts)[:14]}-{EVENT}-{kind}-{digest}.json"
    atomic_write(final, json.dumps(record, ensure_ascii=False))
    return final


def run(paths: list[Path], state_file: Path, spool: Path, node: str, dry_run: bool, out=sys.stdout, err=sys.stderr) -> int:
    current: dict[str, dict] = {}
    sources: dict[str, Path] = {}
    readable = True
    for path in paths:
        try:
            health = read_health(path)
        except ValueError as exc:
            print(f"hande-bot-divergence-watch: {exc}", file=err)
            readable = False
            continue
        if health is None:
            continue
        for key, info in diverged_rooms(health).items():
            current[key] = info
            sources[key] = path
    if not readable:
        # Do not resolve what we could not see.
        print("hande-bot-divergence-watch: a health file was unreadable — state unchanged", file=err)
        return 0
    state = load_state(state_file)
    opened = state["open"]
    new_keys = [k for k in current if k not in opened]
    gone_keys = [k for k in opened if k not in current]
    for key in new_keys:
        text = opened_text(node, current[key], key, sources[key])
        if dry_run:
            print(f"would page (action): {key}", file=out)
        else:
            write_spool(spool, node, key, text, "action", "open")
            print(f"paged (action): {key}", file=out)
        opened[key] = {**current[key], "since": now_iso()}
    for key in gone_keys:
        text = resolved_text(node, opened[key], key)
        if dry_run:
            print(f"would resolve (info): {key}", file=out)
        else:
            write_spool(spool, node, key, text, "info", "resolved")
            print(f"resolved (info): {key}", file=out)
        del opened[key]
    if not dry_run and (new_keys or gone_keys):
        atomic_write(state_file, json.dumps({"version": STATE_VERSION, "open": opened}, ensure_ascii=False, indent=1))
    if not new_keys and not gone_keys:
        print(f"no change ({len(current)} diverged room(s) open)", file=out)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--health", action="append", default=[],
                        help="bot health.json (repeatable; default $CCC_HANDE_BOT_HEALTH or the systemd/Termux rooms dirs)")
    parser.add_argument("--state-file", default=os.path.expanduser("~/.claude/state/hande-bot-divergence-watch/state.json"))
    parser.add_argument("--spool", default=os.environ.get("CCC_PUSH_SPOOL") or os.path.expanduser("~/.claude/state/telegram-spool"))
    parser.add_argument("--node", default=os.environ.get("CCC_NODE") or socket.gethostname().split(".")[0])
    parser.add_argument("--dry-run", action="store_true", help="print what would be paged; write nothing")
    args = parser.parse_args(argv)
    return run(health_paths(args.health), Path(args.state_file).expanduser(), Path(args.spool).expanduser(), args.node, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
