"""「한데」 frontend configuration (#2380 PR-2).

A small private JSON file, the hande counterpart of the Matrix config:

.. code-block:: json

    {
      "account": "@bridgenode:hande",
      "owner": "@owner:hande",
      "rooms": ["agent"],
      "family_rooms": [],
      "family_users": [],
      "socket_path": "/run/ccc-hande/responder.sock",
      "socket_mode": "0660",
      "socket_group": "native-relay-bot",
      "approval_timeout_s": 120,
      "interim_frames": false,
      "notice_frames": false,
      "status_interims": false,
      "status_interim_interval_s": 60,
      "status_frames": false,
      "tool_timeout_s": 90,
      "steward_tools": true,
      "steward_tools_approve_all": false,
      "attachment_frames": false,
      "attachment_out_frames": false,
      "skill_frames": false,
      "reply_split": true,
      "send_to_user_tool": false,
      "bot_reply_max_bytes": 8192,
      "bot_interim_max": 40,
      "attachment_spool_dir": "/var/lib/native-relay-bot/hande-attachments"
    }

Identities are ``@<actor>:hande``: the bot already sends ``@<device>:hande``
and this frontend folds the device into its actor (``owner-pc`` → ``owner``),
so ``owner``/``family_users`` name actors. Rooms are the native relay's room
names (``[A-Za-z0-9_-]{1,64}``). The file must not be group/world readable:
it holds no secret today, but the Matrix rule (``private-config-required``)
is kept so a future field cannot leak by default.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
from typing import Any, Mapping

HANDE_SERVER = "hande"
ACTOR_PATTERN = re.compile(r"[A-Za-z0-9_]{1,32}")
ROOM_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
IDENTITY_PATTERN = re.compile(r"@([A-Za-z0-9_]{1,32}):hande")
DEFAULT_APPROVAL_TIMEOUT_S = 120
DEFAULT_TOOL_TIMEOUT_S = 90
MAX_APPROVAL_TIMEOUT_S = 600
# ``status_interims``: the Matrix ``⏳ Working`` heartbeat re-posted as interim frames
# (the port has no editable bubble) — at most one line per interval, whatever the tool does.
DEFAULT_STATUS_INTERIM_INTERVAL_S = 60
MIN_STATUS_INTERIM_INTERVAL_S = 10
MAX_STATUS_INTERIM_INTERVAL_S = 3600
# ``wait_status_frames`` (#2590): the external-wait status line is re-sent this often
# while a wait is still monitored. The apps drop a status line 5 minutes after its
# last update (status-v1), so the ceiling stays well under that.
DEFAULT_WAIT_STATUS_INTERVAL_S = 120
MIN_WAIT_STATUS_INTERVAL_S = 30
MAX_WAIT_STATUS_INTERVAL_S = 240
DEFAULT_SOCKET_MODE = 0o660
# ``send_to_user_tool`` (#2942, default = ``interim_frames``): give the model a ``send_to_user``
# tool that posts its message into the turn's room verbatim, as one ``interim``
# frame. Needs ``interim_frames``. A session only gets the tool from its first
# turn, so switching it on takes effect with each room's next new session.
# ``reply_split`` (#2856): a final answer above the bot's message bound is sent as
# ``(k/N)`` parts. These two mirror the bot's own settings (``reply_max_bytes``,
# ``interim_max`` in family-messenger ``responder.rs``); change them only together
# with the bot's.
DEFAULT_BOT_REPLY_MAX_BYTES = 8 * 1024
MIN_BOT_REPLY_MAX_BYTES = 1024
MAX_BOT_REPLY_MAX_BYTES = 64 * 1024
DEFAULT_BOT_INTERIM_MAX = 40
MAX_BOT_INTERIM_MAX = 1000


NOTICE_EVENT_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")


class HandeConfigError(RuntimeError):
    """The hande frontend cannot start because its configuration is unusable."""


def actor_of_device(device: str) -> str:
    """``owner-iphone-27a879`` → ``owner`` — the native bot's own rule (``responder.rs``)."""

    return str(device).split("-", 1)[0]


def identity(actor: str) -> str:
    return f"@{actor}:{HANDE_SERVER}"


def identity_actor(value: str) -> str | None:
    match = IDENTITY_PATTERN.fullmatch(str(value))
    return match.group(1) if match else None


def sender_identity(sender: str) -> str | None:
    """Fold the bot's ``@<device>:hande`` into ``@<actor>:hande``; ``None`` if malformed."""

    match = re.fullmatch(r"@([A-Za-z0-9_-]{1,128}):hande", str(sender))
    if match is None:
        return None
    actor = actor_of_device(match.group(1))
    return identity(actor) if ACTOR_PATTERN.fullmatch(actor) else None


def _require_private(path: Path) -> None:
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise HandeConfigError(f"hande config must be private (0600): {path}")


def _string_list(config: Mapping[str, Any], key: str) -> list[str]:
    raw = config.get(key, [])
    if raw is None:
        return []
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise HandeConfigError(f"hande config {key!r} must be a list of strings")
    return list(raw)


def _validate_identities(config: Mapping[str, Any]) -> tuple[str, str, list[str]]:
    account = config.get("account")
    owner = config.get("owner")
    if not isinstance(account, str) or identity_actor(account) is None:
        raise HandeConfigError("hande config 'account' must be '@<node>:hande'")
    if not isinstance(owner, str) or identity_actor(owner) is None:
        raise HandeConfigError("hande config 'owner' must be '@<actor>:hande'")
    family_users = _string_list(config, "family_users")
    if any(identity_actor(user) is None for user in family_users):
        raise HandeConfigError("hande config 'family_users' entries must be '@<actor>:hande'")
    if account in family_users or account == owner:
        raise HandeConfigError("hande config 'account' is the bot, not a user")
    return account, owner, family_users


def _validate_rooms(config: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    rooms = _string_list(config, "rooms")
    if not rooms or any(not ROOM_PATTERN.fullmatch(room) for room in rooms):
        raise HandeConfigError("hande config 'rooms' must name at least one relay room")
    if len(set(rooms)) != len(rooms):
        raise HandeConfigError("hande config 'rooms' repeats a room")
    family_rooms = _string_list(config, "family_rooms")
    if any(room not in rooms for room in family_rooms):
        raise HandeConfigError("hande config 'family_rooms' must be a subset of 'rooms'")
    return rooms, family_rooms


def _validate_notice_only_rooms(
    config: Mapping[str, Any], rooms: list[str]
) -> dict[str, list[str]]:
    """Rooms that only ever receive the listed spool events: ``{room: [event, …]}``.

    Kept apart from ``rooms`` on purpose: a room listed there takes turns and any
    notice, so a room in both would lose exactly what this setting is for.
    """

    raw = config.get("notice_only_rooms")
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise HandeConfigError("hande config 'notice_only_rooms' must be an object of room: [event]")
    out: dict[str, list[str]] = {}
    for room, events in raw.items():
        if not isinstance(room, str) or not ROOM_PATTERN.fullmatch(room):
            raise HandeConfigError("hande config 'notice_only_rooms' names an invalid room")
        if room in rooms:
            raise HandeConfigError("hande config 'notice_only_rooms' must not repeat a room of 'rooms'")
        if (
            not isinstance(events, list)
            or not events
            or any(not isinstance(e, str) or not NOTICE_EVENT_PATTERN.fullmatch(e) for e in events)
        ):
            raise HandeConfigError(
                "hande config 'notice_only_rooms' needs a non-empty list of event names per room"
            )
        out[room] = list(events)
    return out


def _validate_socket(config: Mapping[str, Any]) -> tuple[str | None, int, str | None]:
    socket_path = config.get("socket_path")
    if socket_path is not None and (not isinstance(socket_path, str) or not socket_path.strip()):
        raise HandeConfigError("hande config 'socket_path' must be a non-empty path")
    mode_raw = config.get("socket_mode", "0660")
    try:
        socket_mode = int(str(mode_raw), 8)
    except ValueError as error:
        raise HandeConfigError("hande config 'socket_mode' must be octal like '0660'") from error
    if socket_mode & 0o007:
        raise HandeConfigError("hande config 'socket_mode' must not grant 'other'")
    group = config.get("socket_group")
    if group is not None and (not isinstance(group, str) or not group):
        raise HandeConfigError("hande config 'socket_group' must be a group name")
    return socket_path, socket_mode, group


def _validate_knobs(config: Mapping[str, Any]) -> dict[str, Any]:
    timeout_raw = config.get("approval_timeout_s", DEFAULT_APPROVAL_TIMEOUT_S)
    if type(timeout_raw) is not int or not 1 <= timeout_raw <= MAX_APPROVAL_TIMEOUT_S:
        raise HandeConfigError(
            f"hande config 'approval_timeout_s' must be 1..{MAX_APPROVAL_TIMEOUT_S}"
        )
    tool_raw = config.get("tool_timeout_s", DEFAULT_TOOL_TIMEOUT_S)
    if type(tool_raw) is not int or not 1 <= tool_raw <= MAX_APPROVAL_TIMEOUT_S:
        raise HandeConfigError(f"hande config 'tool_timeout_s' must be 1..{MAX_APPROVAL_TIMEOUT_S}")
    knobs: dict[str, Any] = {"approval_timeout_s": timeout_raw, "tool_timeout_s": tool_raw}
    for key in (
        "interim_frames",
        "notice_frames",
        "steward_tools",
        "steward_tools_approve_all",
        "status_interims",
        "status_frames",
        "wait_status_frames",
        "attachment_frames",
        "attachment_out_frames",
        "skill_frames",
        "reply_split",
        "send_to_user_tool",
    ):
        # Default on: steward tools, and reply_split (it needs no bot change).
        value = config.get(key, key in ("steward_tools", "reply_split"))
        if type(value) is not bool:
            raise HandeConfigError(f"hande config {key!r} must be true or false")
        knobs[key] = value
    # ``send_to_user_tool`` left unset follows ``interim_frames`` (#2942, way B):
    # the tool delivers as an ``interim`` frame, so it is on wherever interim
    # bubbles are and stays off where they are not. An explicit value still wins.
    if "send_to_user_tool" not in config:
        knobs["send_to_user_tool"] = knobs["interim_frames"]
    # Heartbeat-as-interim cadence: the ``⏳ Working`` line is re-posted at most this
    # often while the tool label is unchanged (a tool change posts at once).
    interval_raw = config.get("status_interim_interval_s", DEFAULT_STATUS_INTERIM_INTERVAL_S)
    if (
        type(interval_raw) is not int
        or not MIN_STATUS_INTERIM_INTERVAL_S <= interval_raw <= MAX_STATUS_INTERIM_INTERVAL_S
    ):
        raise HandeConfigError(
            "hande config 'status_interim_interval_s' must be "
            f"{MIN_STATUS_INTERIM_INTERVAL_S}..{MAX_STATUS_INTERIM_INTERVAL_S}"
        )
    knobs["status_interim_interval_s"] = interval_raw
    # External-wait status as ``kind:"status"`` notices (#2590): re-send cadence.
    wait_raw = config.get("wait_status_interval_s", DEFAULT_WAIT_STATUS_INTERVAL_S)
    if (
        type(wait_raw) is not int
        or not MIN_WAIT_STATUS_INTERVAL_S <= wait_raw <= MAX_WAIT_STATUS_INTERVAL_S
    ):
        raise HandeConfigError(
            "hande config 'wait_status_interval_s' must be "
            f"{MIN_WAIT_STATUS_INTERVAL_S}..{MAX_WAIT_STATUS_INTERVAL_S}"
        )
    knobs["wait_status_interval_s"] = wait_raw
    reply_max_raw = config.get("bot_reply_max_bytes", DEFAULT_BOT_REPLY_MAX_BYTES)
    if (
        type(reply_max_raw) is not int
        or not MIN_BOT_REPLY_MAX_BYTES <= reply_max_raw <= MAX_BOT_REPLY_MAX_BYTES
    ):
        raise HandeConfigError(
            "hande config 'bot_reply_max_bytes' must be "
            f"{MIN_BOT_REPLY_MAX_BYTES}..{MAX_BOT_REPLY_MAX_BYTES}"
        )
    knobs["bot_reply_max_bytes"] = reply_max_raw
    interim_max_raw = config.get("bot_interim_max", DEFAULT_BOT_INTERIM_MAX)
    if type(interim_max_raw) is not int or not 0 <= interim_max_raw <= MAX_BOT_INTERIM_MAX:
        raise HandeConfigError(
            f"hande config 'bot_interim_max' must be 0..{MAX_BOT_INTERIM_MAX}"
        )
    knobs["bot_interim_max"] = interim_max_raw
    knobs["attachment_spool_dir"] = _validate_spool_dir(
        config, knobs["attachment_frames"] or knobs["attachment_out_frames"]
    )
    return knobs


def _validate_spool_dir(config: Mapping[str, Any], enabled: bool) -> str | None:
    """``attachment_spool_dir`` (#2606): where the bot leaves decrypted attachments.

    Required once ``attachment_frames`` or ``attachment_out_frames`` (#2764, the
    bridge writes ``out-*.bin`` files there for the bot) is on. It must be the
    same absolute path the bot is configured with: a frame's ``path`` is
    accepted only as a direct child of exactly this directory (normalised, no
    ``~``).
    """

    raw = config.get("attachment_spool_dir")
    if raw is None:
        if enabled:
            raise HandeConfigError(
                "hande config 'attachment_spool_dir' is required when 'attachment_frames' "
                "or 'attachment_out_frames' is on"
            )
        return None
    if not isinstance(raw, str) or not os.path.isabs(raw):
        raise HandeConfigError("hande config 'attachment_spool_dir' must be an absolute path")
    normalised = os.path.normpath(raw)
    if normalised == os.sep:
        raise HandeConfigError("hande config 'attachment_spool_dir' must not be '/'")
    return normalised


def _validate_moderation(
    config: Mapping[str, Any], rooms: list[str], family_rooms: list[str]
) -> dict[str, Any]:
    """ccc-node#3056: group rooms whose moderator bot may call this agent.

    A ``via: moderator`` turn there runs opinion-only (``core/hande/opinion.py``).
    ``agent_name`` names this agent in the opinion preface, ``opinion_model`` and
    ``opinion_timeout_s`` shape that one call. All optional; absent = feature off.
    """

    moderated_rooms = _string_list(config, "moderated_rooms")
    if any(room not in rooms or room in family_rooms for room in moderated_rooms):
        raise HandeConfigError(
            "hande config 'moderated_rooms' must be a subset of 'rooms' and not a family room"
        )
    out: dict[str, Any] = {"moderated_rooms": moderated_rooms}
    for key in ("agent_name", "opinion_model"):
        value = config.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip() or len(value) > 64:
            raise HandeConfigError(f"hande config {key!r} must be a short non-empty string")
        out[key] = value
    timeout = config.get("opinion_timeout_s")
    if timeout is not None:
        if type(timeout) is not int or not 10 <= timeout <= 900:
            raise HandeConfigError("hande config 'opinion_timeout_s' must be 10..900")
        out["opinion_timeout_s"] = timeout
    context = _validate_opinion_context(config.get("opinion_context"))
    if context is not None:
        out["opinion_context"] = context
    return out


_OPINION_CONTEXT_KEYS = frozenset({"enabled", "card", "recall", "max_bytes", "recall_timeout_s"})


def _validate_opinion_context(value: Any) -> dict[str, Any] | None:
    """ccc-node#3059: node material for opinion-only turns (default off)."""

    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) - _OPINION_CONTEXT_KEYS:
        raise HandeConfigError(
            "hande config 'opinion_context' must be an object with keys "
            + ", ".join(sorted(_OPINION_CONTEXT_KEYS))
        )
    out: dict[str, Any] = {}
    for key in ("enabled", "card", "recall"):
        if key in value:
            if type(value[key]) is not bool:
                raise HandeConfigError(f"hande config 'opinion_context.{key}' must be true or false")
            out[key] = value[key]
    max_bytes = value.get("max_bytes")
    if max_bytes is not None:
        if type(max_bytes) is not int or not 512 <= max_bytes <= 16384:
            raise HandeConfigError("hande config 'opinion_context.max_bytes' must be 512..16384")
        out["max_bytes"] = max_bytes
    timeout = value.get("recall_timeout_s")
    if timeout is not None:
        if type(timeout) not in (int, float) or not 0.5 <= timeout <= 10:
            raise HandeConfigError("hande config 'opinion_context.recall_timeout_s' must be 0.5..10")
        out["recall_timeout_s"] = timeout
    return out


def validate_config(config: Mapping[str, Any]) -> dict[str, Any]:
    """Return a normalised copy or raise :class:`HandeConfigError` (fail closed)."""

    if not isinstance(config, Mapping):
        raise HandeConfigError("hande config must be a JSON object")
    account, owner, family_users = _validate_identities(config)
    rooms, family_rooms = _validate_rooms(config)
    socket_path, socket_mode, group = _validate_socket(config)
    return {
        "account": account,
        "owner": owner,
        "rooms": rooms,
        "family_rooms": family_rooms,
        "family_users": family_users,
        "notice_only_rooms": _validate_notice_only_rooms(config, rooms),
        "socket_path": socket_path,
        "socket_mode": socket_mode,
        "socket_group": group,
        **_validate_moderation(config, rooms, family_rooms),
        **_validate_knobs(config),
    }


def load_config(path: Path | str) -> dict[str, Any]:
    """Read and validate the private hande config file."""

    file = Path(path).expanduser()
    if not file.is_file():
        raise HandeConfigError(f"hande config file not found: {file}")
    _require_private(file)
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise HandeConfigError(f"hande config unreadable: {type(error).__name__}") from error
    return validate_config(raw)
