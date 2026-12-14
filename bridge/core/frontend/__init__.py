"""Channel-neutral parts of the room frontends (Hande, Matrix) (#3138).

Both frontends run one bot core. #3138 moves it and the parts that do not
depend on Matrix out of ``core/matrix/`` into this package, one
behaviour-preserving move at a time; the old ``core/matrix/`` modules
re-export what moved, so existing import paths keep working.

* :mod:`telegram_bot.core.frontend.room_bot` — the bot core,
  ``RoomFrontendBot`` (``HandeBot`` and ``MatrixBot`` subclass it).
* :mod:`telegram_bot.core.frontend.spool_notifier` — the push-spool notifier.
* :mod:`telegram_bot.core.frontend.lifecycle` — crash budget, task-ledger
  reconciliation, turn-stall probe, webhook nudge (PR 3).
* :mod:`telegram_bot.core.frontend.streaming` — the live answer preview (PR 3).
* :mod:`telegram_bot.core.frontend.media_staging` /
  :mod:`telegram_bot.core.frontend.outbound_media` — the inbound staging and
  outbound re-read helpers both frontends share (PR 3).
* :mod:`telegram_bot.core.frontend.switches` — the ``CCC_ROOM_*`` names of
  the shared switches, ``CCC_MATRIX_*`` still read (PR 6).
"""
