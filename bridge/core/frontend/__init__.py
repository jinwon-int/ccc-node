"""Channel-neutral parts of the room frontends (Hande, Matrix) (#3138).

Both frontends run the bot core in ``core/matrix/``. #3138 moves the parts
that do not depend on Matrix into this package, one behaviour-preserving move
at a time; ``core/matrix/bot.py`` re-exports what moved, so existing import
paths keep working.

* :mod:`telegram_bot.core.frontend.spool_notifier` — the push-spool notifier.
"""
