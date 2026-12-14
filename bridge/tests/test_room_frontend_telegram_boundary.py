"""The 「한데」 frontend and the room bot core run without python-telegram-bot (#3138 PR 4).

The Telegram bridge runs on one node, 「한데」 on every node. ``HandeBot`` and
the shared ``RoomFrontendBot`` must import, and reach every module they import
lazily, without the ``telegram`` package, so the Telegram frontend could be
dropped without breaking 「한데」. The Danso recovery flow and the memory
writeback they share with ``TelegramBot`` are channel-neutral
(``core.danso_recovery_flow``, ``core.memory_distill`` over ``core.bot_ports``);
the Telegram keyboard and ``Update`` handling stay in ``core.bot_danso_recovery``.

Both checks run in a fresh interpreter: this suite imports ``telegram`` elsewhere.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest

ROOM_PACKAGES = ("telegram_bot.core.frontend", "telegram_bot.core.hande")
# Channel-neutral modules the room core shares with ``TelegramBot``.
SHARED_MODULES = (
    "telegram_bot.core.bot_ports",
    "telegram_bot.core.danso_recovery_flow",
    "telegram_bot.core.memory_distill",
    "telegram_bot.core.push_notifier",
)

_LOADED_TELEGRAM = """
print(",".join(sorted(
    name for name in sys.modules if name == "telegram" or name.startswith("telegram.")
)))
"""


def _run(probe: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
    return subprocess.run(
        [sys.executable, "-c", probe, *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=env,
    )


def _is_type_checking_guard(node: ast.If) -> bool:
    test = node.test
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _runtime_imports(tree: ast.AST) -> list[ast.Import | ast.ImportFrom]:
    """Every import statement that can run, at module level or inside a function."""

    found: list[ast.Import | ast.ImportFrom] = []

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.If) and _is_type_checking_guard(node):
            for child in node.orelse:
                visit(child)
            return
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found.append(node)
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return found


def _is_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):  # ``name`` is an attribute of a module
        return False


def _room_core_import_targets() -> list[str]:
    """``telegram_bot`` modules the room packages import, eagerly or lazily."""

    targets: set[str] = set()
    for package_name in ROOM_PACKAGES:
        package = importlib.import_module(package_name)
        for path in sorted(Path(next(iter(package.__path__))).glob("*.py")):
            for node in _runtime_imports(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                else:
                    base = (
                        importlib.util.resolve_name("." * node.level + (node.module or ""), package_name)
                        if node.level
                        else node.module or ""
                    )
                    names = [base, *(f"{base}.{alias.name}" for alias in node.names)]
                targets.update(
                    name for name in names if name.startswith("telegram_bot.") and _is_module(name)
                )
    return sorted(targets)


def test_hande_and_room_core_imports_leave_telegram_unloaded() -> None:
    """Importing 「한데」 (first) and the room core loads no ``telegram`` module."""

    probe = textwrap.dedent(
        """
        import importlib
        import pkgutil
        import sys

        import telegram_bot.core.hande.bot  # the 「한데」 entry point, first
        for name in sys.argv[1:]:
            module = importlib.import_module(name)
            for info in pkgutil.iter_modules(getattr(module, "__path__", []), name + "."):
                importlib.import_module(info.name)
        """
    ) + _LOADED_TELEGRAM
    completed = _run(probe, *ROOM_PACKAGES, *SHARED_MODULES)

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "", f"telegram imported: {completed.stdout.strip()}"


def test_room_core_and_its_lazy_imports_load_with_telegram_blocked() -> None:
    """With ``telegram`` unimportable (no python-telegram-bot), every module the room
    packages import, including the ones imported inside functions, still loads."""

    targets = _room_core_import_targets()
    # The scan sees the lazy imports (sanity: these are imported inside methods).
    assert "telegram_bot.core.bot_shared" in targets
    assert "telegram_bot.core.danso_worker" in targets
    probe = textwrap.dedent(
        """
        import importlib
        import sys


        class _NoTelegram:
            def find_spec(self, name, path=None, target=None):
                if name == "telegram" or name.startswith("telegram."):
                    raise ModuleNotFoundError(f"No module named {name!r} (blocked)", name=name)
                return None


        sys.meta_path.insert(0, _NoTelegram())
        import telegram_bot.core.hande.bot  # the 「한데」 entry point, first
        for name in sys.argv[1:]:
            importlib.import_module(name)
        """
    ) + _LOADED_TELEGRAM
    completed = _run(probe, *SHARED_MODULES, *targets)

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == ""


def test_composition_root_resolves_the_ptb_builder_only_for_telegram() -> None:
    from telegram_bot.__main__ import _telegram_application_builder

    port = object()
    for channel in ("hande", "matrix"):
        assert _telegram_application_builder(SimpleNamespace(channel=channel), None) is None
        assert _telegram_application_builder(SimpleNamespace(channel=channel), port) is port
    assert _telegram_application_builder(SimpleNamespace(channel="telegram"), port) is port
    ext = pytest.importorskip("telegram.ext")
    assert _telegram_application_builder(SimpleNamespace(channel="telegram"), None) == ext.Application.builder
    assert _telegram_application_builder(SimpleNamespace(), None) == ext.Application.builder
