"""Channel-neutral parts of the room frontends (Hande, Matrix) (#3138).

Both frontends run one bot core. #3138 moves it and the parts that do not
depend on Matrix out of ``core/matrix/`` into this package, one
behaviour-preserving move at a time; ``core/matrix/bot.py`` re-exports what
moved, so existing import paths keep working.

* :mod:`telegram_bot.core.frontend.room_bot` — the bot core,
  ``RoomFrontendBot`` (``HandeBot`` and ``MatrixBot`` subclass it).
* :mod:`telegram_bot.core.frontend.spool_notifier` — the push-spool notifier.
"""
