"""The 「한데」 frontend and the room bot core do not depend on ``core.matrix`` (#3138 PR 3).

Matrix runs on one node, 「한데」 on every node. ``HandeBot`` and the shared
``RoomFrontendBot`` must import and run without ``telegram_bot.core.matrix``,
so a node could drop the Matrix frontend without breaking 「한데」. The static
side (every import statement, lazy ones included) is the architecture
contract rule ``room-frontend-core-does-not-import-matrix``; these tests pin
the runtime side.
"""

from __future__ import annotations

import inspect
import os
import subprocess
import sys
import textwrap

MATRIX_PACKAGE = "telegram_bot.core.matrix"


def _is_matrix_module(name: str) -> bool:
    # ``telegram_bot.core.matrix_ids`` is a sibling module, not the package.
    return name == MATRIX_PACKAGE or name.startswith(MATRIX_PACKAGE + ".")


def test_hande_and_frontend_modules_import_without_core_matrix() -> None:
    """Checked in a fresh interpreter: this suite imports ``core.matrix`` elsewhere."""

    probe = textwrap.dedent(
        """
        import importlib
        import pkgutil
        import sys

        import telegram_bot.core.hande.bot  # the 「한데」 entry point, first
        import telegram_bot.core.frontend
        import telegram_bot.core.hande

        for package in (telegram_bot.core.frontend, telegram_bot.core.hande):
            for info in pkgutil.iter_modules(package.__path__, package.__name__ + "."):
                importlib.import_module(info.name)

        print(",".join(sorted(
            name for name in sys.modules
            if name == "telegram_bot.core.matrix" or name.startswith("telegram_bot.core.matrix.")
        )))
        """
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
    completed = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=env,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "", f"core.matrix imported: {completed.stdout.strip()}"


def test_hande_bot_resolves_nothing_from_core_matrix() -> None:
    """No class in ``HandeBot``'s MRO, and no method it resolves, is defined in ``core.matrix``."""

    from telegram_bot.core.hande.bot import HandeBot

    assert [cls.__qualname__ for cls in HandeBot.__mro__ if _is_matrix_module(cls.__module__)] == []
    offenders = []
    for name, value in inspect.getmembers(HandeBot):
        function = value.fget if isinstance(value, property) else getattr(value, "__func__", value)
        module = getattr(function, "__module__", None)
        if inspect.isfunction(function) and module and _is_matrix_module(module):
            offenders.append(name)
    assert offenders == []
