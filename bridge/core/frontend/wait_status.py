"""Channel-neutral half of the room frontends' external-wait status (#2088; #3138 PR 3).

Both room frontends project the per-conversation external-wait status
(:mod:`telegram_bot.core.external_wait_status` renders and plans it), each with
its own channel operations: Matrix keeps ONE status message per route and
edits, moves and redacts it (:class:`telegram_bot.core.matrix.wait_status.MatrixWaitStatusMixin`);
「한데」 re-sends a transient status-v1 line
(:class:`telegram_bot.core.hande.wait_status.HandeWaitStatusMixin`).

:class:`RoomWaitStatusMixin` is what they share, moved unchanged from
``MatrixWaitStatusMixin``: the status store, the monitor hook, the per-bot lock
and the one fail-open entry point :meth:`~RoomWaitStatusMixin._sync_external_wait_status`.
The four channel hooks it declares (per-route sync, ``turn_closed``,
``delivered``, the start-up reconcile) project nothing here; a frontend mixin
placed ahead of it in the MRO implements them. The logger name stays
``telegram_bot.core.matrix.wait_status`` so log lines are unchanged.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Mapping, Optional

from telegram_bot.core.external_wait_status import (
    ExternalWaitStatusStore,
    default_status_store_path,
    status_enabled,
)

if TYPE_CHECKING:
    from telegram_bot.core.external_wait import ExternalWaitRegistry

# Preserve the logger name from before the move: the bridge log format prints
# %(name)s, so these log lines stay byte-identical.
logger = logging.getLogger("telegram_bot.core.matrix.wait_status")

StatusSyncer = Callable[[int, int], Awaitable[None]]


class RoomWaitStatusMixin:
    """External-wait status wiring shared by the room frontends (route = ``MatrixIdMap`` ints).

    The host provides ``_transport``, ``_data_dir()``, ``room_for_chat()``,
    ``_external_wait_registry()`` and ``_control_identity()``.
    """

    _transport: Any
    _wait_status_lock_obj: Optional[asyncio.Lock] = None

    if TYPE_CHECKING:

        def _data_dir(self) -> Path: ...

        def room_for_chat(self, chat_id: int) -> str | None: ...

        def _external_wait_registry(self) -> ExternalWaitRegistry: ...

        def _control_identity(self, job: Mapping[str, Any]) -> tuple[int, int]: ...

    # -- wiring helpers ----------------------------------------------------------
    def _external_wait_status_store(self) -> ExternalWaitStatusStore:
        return ExternalWaitStatusStore(default_status_store_path(self._data_dir() / "external-wait"))

    def _external_wait_status_syncer(self) -> Optional[StatusSyncer]:
        """The monitor hook, or None when the projection is off."""
        if not status_enabled():
            return None
        return self._sync_external_wait_status

    def _wait_status_lock(self) -> asyncio.Lock:
        lock = self._wait_status_lock_obj
        if lock is None:
            lock = self._wait_status_lock_obj = asyncio.Lock()
        return lock

    # -- the one entry point -----------------------------------------------------
    async def _sync_external_wait_status(
        self, user_id: int, chat_id: int, *, allow_move: bool = True
    ) -> None:
        """Bring the route's status message in line with the registry (fail-open).

        ``allow_move=False`` (the ``delivered`` hook) adopts ids and edits but
        never reposts: see the module notes on the echo race (#2288).
        """
        if not status_enabled():
            return
        try:
            async with self._wait_status_lock():
                await self._wait_status_sync_route(int(user_id), int(chat_id), allow_move=allow_move)
        except Exception as exc:
            logger.debug(
                "Matrix external-wait status sync failed: route=%s:%s error=%s",
                user_id,
                chat_id,
                type(exc).__name__,
            )

    # -- channel hooks (a frontend's wait-status mixin implements them) ----------
    async def _wait_status_sync_route(self, user_id: int, chat_id: int, *, allow_move: bool = True) -> None:
        """Project the route's status on the channel (called under the lock); none here."""
        del user_id, chat_id, allow_move

    async def _wait_status_turn_closed(self, job: Mapping[str, Any]) -> None:
        """Transport hook: a turn ended and its reply (if any) is queued; nothing here."""
        del job

    async def _wait_status_delivered(self, job: Mapping[str, Any]) -> None:
        """Transport hook: an outbox row went out; nothing here."""
        del job

    async def _reconcile_external_wait_status_on_start(self) -> None:
        """Background leg after start (restart durability); nothing here."""


__all__ = ["RoomWaitStatusMixin", "StatusSyncer"]
