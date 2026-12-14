"""The Matrix modules re-export the transport contract instead of carrying mirrors (#2380 PR-1).

Moved from ``test_transport_contract.py`` (#3138 PR 5), which keeps the
channel-neutral checks of ``telegram_bot.contracts.transport``; these two go
with ``core/matrix/`` and the Grok-on-Matrix frontend.
"""

from __future__ import annotations

import importlib
import unittest

from telegram_bot.contracts import transport as contracts


class MatrixTransportContractReexportTests(unittest.TestCase):
    def test_matrix_transport_reexports_same_objects(self) -> None:
        matrix_transport = importlib.import_module("telegram_bot.core.matrix.transport")
        for name in ("TurnSink", "TurnResult", "TurnRunner"):
            with self.subTest(name=name):
                self.assertIs(getattr(matrix_transport, name), getattr(contracts, name))

    def test_matrix_bot_and_grok_use_contract_result(self) -> None:
        matrix_bot = importlib.import_module("telegram_bot.core.matrix.bot")
        grok = importlib.import_module("telegram_bot.core.grok_matrix_bot")
        for name in ("TurnSink", "TurnResult", "TransportPort"):
            with self.subTest(module="matrix.bot", name=name):
                self.assertIs(getattr(matrix_bot, name), getattr(contracts, name))
        built = matrix_bot._turn_result("hi", "s1", streamed=True, status="uncertain")
        self.assertIsInstance(built, contracts.TurnResult)
        self.assertEqual(
            (built.text, built.session_id, built.streamed, built.status),
            ("hi", "s1", True, "uncertain"),
        )
        grok_built = grok._turn_result("reply")
        self.assertIsInstance(grok_built, contracts.TurnResult)
        self.assertEqual((grok_built.text, grok_built.session_id), ("reply", None))
        # The mirrors are gone: nothing else named like the contract is defined there.
        self.assertFalse(hasattr(grok, "_TurnResult"))


if __name__ == "__main__":
    unittest.main()
