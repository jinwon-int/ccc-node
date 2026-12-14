"""Channel-neutral names for the room frontends' switches (#3138 PR 6).

The room bot core (``RoomFrontendBot``) runs both room frontends, 「한데」 and
Matrix, but the operational switches it reads were named for Matrix when
Matrix was the only one. Each now also has a ``CCC_ROOM_*`` name, and the
``CCC_MATRIX_*`` name keeps working:

* the ``CCC_ROOM_*`` name wins wherever it is set — the process environment
  or a bridge ``.env`` layer (#2841);
* the ``CCC_MATRIX_*`` name applies only when the room name is set nowhere;
* neither set → the built-in default.

"Set" means present, even blank — the rule ``dotenv_fallback.lookup`` and
``Config.load`` already apply to one name. ``CCC_ROOM_`` (not
``CCC_FRONTEND_``) because the switches belong to the room frontends only: the
Telegram frontend keeps its own ``CCC_TELEGRAM_*`` names, and ``CCC_FRONTENDS``
already names the node's frontend list, Telegram included.

Each switch keeps its reading path: the switches that read the ``.env``
layers before keep doing so for both names, and
``CCC_*_DRAFT_EDIT_INTERVAL_S`` stays process-environment only. The
Matrix-only switches (``CCC_MATRIX_INITIALIZE``, ``CCC_MATRIX_CONFIG_PATH``,
``CCC_MATRIX_SEND_FILES``) have no room name.
"""

from __future__ import annotations

from typing import Any, Final, Mapping, Optional

from telegram_bot.utils import dotenv_fallback

ROOM_PREFIX: Final = "CCC_ROOM_"
MATRIX_PREFIX: Final = "CCC_MATRIX_"

# Switch suffixes: CCC_ROOM_<suffix>, formerly (and still) CCC_MATRIX_<suffix>.
STARTUP_BANNER: Final = "STARTUP_BANNER"
STREAMING: Final = "STREAMING"
DRAFT_EDIT_INTERVAL_S: Final = "DRAFT_EDIT_INTERVAL_S"
ORPHAN_REAPER: Final = "ORPHAN_REAPER"
WEBHOOK_NUDGE_PORT: Final = "WEBHOOK_NUDGE_PORT"
ROOM_SWITCHES: Final = (STARTUP_BANNER, STREAMING, DRAFT_EDIT_INTERVAL_S, ORPHAN_REAPER, WEBHOOK_NUDGE_PORT)


def room_name(switch: str) -> str:
    """``CCC_ROOM_<switch>``."""

    return ROOM_PREFIX + switch


def matrix_name(switch: str) -> str:
    """``CCC_MATRIX_<switch>``, the name the switch had before #3138."""

    return MATRIX_PREFIX + switch


def name_in_effect(switch: str, environ: Optional[Mapping[str, str]] = None) -> str:
    """Return the variable whose value applies to ``switch``.

    With ``environ`` the names are looked up in that mapping only; without it,
    in the process environment and then the installed bridge ``.env`` layers
    (``dotenv_fallback.lookup``). The room name is returned when it is set,
    or when neither name is (so the caller's default applies and a log line
    names the current variable); the Matrix name only when it alone is set.
    """

    def present(name: str) -> bool:
        if environ is None:
            return dotenv_fallback.lookup(name) is not None
        return name in environ

    room, matrix = room_name(switch), matrix_name(switch)
    if not present(room) and present(matrix):
        return matrix
    return room


def startup_banner_enabled(settings: Any) -> bool:
    """``CCC_ROOM_STARTUP_BANNER``, else ``CCC_MATRIX_STARTUP_BANNER`` (default on).

    Both are settings fields — ``room_startup_banner`` is ``None`` when unset —
    so ``Config.load`` has already merged the process environment and the
    ``.env`` layers for each name. Settings stand-ins without the fields get
    the default.
    """

    value = getattr(settings, "room_startup_banner", None)
    if value is None:
        value = getattr(settings, "matrix_startup_banner", True)
    return bool(value)


__all__ = [
    "DRAFT_EDIT_INTERVAL_S",
    "MATRIX_PREFIX",
    "ORPHAN_REAPER",
    "ROOM_PREFIX",
    "ROOM_SWITCHES",
    "STARTUP_BANNER",
    "STREAMING",
    "WEBHOOK_NUDGE_PORT",
    "matrix_name",
    "name_in_effect",
    "room_name",
    "startup_banner_enabled",
]
