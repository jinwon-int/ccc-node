"""Only the Matrix-only tests depend on ``core.matrix`` (#3138 PR 5).

「한데」 runs on every node, Matrix on one. ``HandeBot`` and the shared room bot
core (``RoomFrontendBot``) already import and run without
``telegram_bot.core.matrix`` (``test_room_frontend_matrix_boundary.py`` and the
architecture contract rule ``room-frontend-core-does-not-import-matrix``). This
pins the test side: a test module may depend on ``core.matrix`` only if it is
listed in :data:`MATRIX_ONLY_TESTS`, so ``core/matrix/`` can be deleted
together with exactly those modules and no other test — the room bot core's
included — loses anything it needs.

A module depends on ``core.matrix`` when it

* imports ``telegram_bot.core.matrix`` or a submodule (at module level or
  lazily inside a function), or ``from telegram_bot.core import matrix``;
* names such a module in a ``sys.modules`` stub (``monkeypatch.setitem``,
  ``patch.dict``, ``sys.modules[...]``), as a dotted ``monkeypatch.setattr``
  / ``mock.patch`` target string, or to ``importlib.import_module``;
* imports a test helper module in this directory that depends on it.

The shared core is tested through the neutral fakes in
:mod:`room_frontend_fakes`, not through ``MatrixBot``. The list is exact in both
directions: a module that stops depending on ``core.matrix`` must leave it.

Checked statically (an AST pass over this directory, no imports, no
subprocess), so it stays cheap in CI. The runtime counterpart — the whole
suite with ``core.matrix`` made unimportable by a meta-path finder — is a
measurement recorded on #3138 (PR 5): every test outside the list passed. This
guard keeps that result from regressing at the test-module level; the
architecture contract keeps it at the production-module level.
"""

from __future__ import annotations

import ast
from pathlib import Path

TESTS = Path(__file__).resolve().parent
MATRIX = "telegram_bot.core.matrix"

# Test modules that go with core/matrix/ (Matrix transport, store, rendering,
# media/voice, wait-status projection, MatrixBot's own hooks, Matrix and
# Grok-on-Matrix wiring, the Matrix re-export contracts).
MATRIX_ONLY_TESTS = frozenset(
    {
        "test_grok_matrix_bot.py",
        "test_matrix_bot.py",
        "test_matrix_channel_wiring.py",
        "test_matrix_file_send.py",
        "test_matrix_health_tick.py",
        "test_matrix_media.py",
        "test_matrix_p2_robustness.py",
        "test_matrix_render.py",
        "test_matrix_silent_drop.py",
        "test_matrix_state.py",
        "test_matrix_transport.py",
        "test_matrix_transport_contract.py",
        "test_matrix_voice.py",
        "test_matrix_wait_status.py",
        "test_matrix_waits.py",
    }
)


def _is_matrix(name: str) -> bool:
    # ``telegram_bot.core.matrix_ids`` is a sibling module, not the package.
    return name == MATRIX or name.startswith(MATRIX + ".")


def _is_sys_modules(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "modules"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


def _strings(node: ast.AST) -> list[str]:
    return [n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _call_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _scan(tree: ast.AST) -> tuple[list[str], set[str]]:
    """``(core.matrix references, top-level module names imported)`` of one file."""

    refs: list[str] = []
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
                if _is_matrix(alias.name):
                    refs.append(f"import {alias.name} (line {node.lineno})")
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module.split(".")[0])
            if _is_matrix(node.module) or (
                node.module == "telegram_bot.core" and any(a.name == "matrix" for a in node.names)
            ):
                refs.append(f"from {node.module} import ... (line {node.lineno})")
        elif isinstance(node, ast.Call):
            args = [*node.args, *(k.value for k in node.keywords)]
            if any(_is_sys_modules(arg) for arg in args):
                found = [s for arg in args for s in _strings(arg) if _is_matrix(s)]
            elif _call_name(node) in {"setattr", "delattr", "patch", "import_module", "__import__"} and node.args:
                first = node.args[0]
                found = [first.value] if isinstance(first, ast.Constant) and isinstance(first.value, str) and _is_matrix(first.value) else []
            else:
                found = []
            refs.extend(f"{_call_name(node)}({s!r}) (line {node.lineno})" for s in found)
        elif isinstance(node, ast.Subscript) and _is_sys_modules(node.value):
            refs.extend(f"sys.modules[{s!r}] (line {node.lineno})" for s in _strings(node.slice) if _is_matrix(s))
    return refs, imported


def _matrix_dependents() -> dict[str, list[str]]:
    """Every test-directory module that depends on ``core.matrix``, with why.

    Only files whose text could hold a dependency are parsed: each form above
    spells ``matrix``, and importing a helper spells the helper's name.
    """

    texts = {path.stem: path.read_text(encoding="utf-8") for path in sorted(TESTS.glob("*.py"))}
    scans: dict[str, tuple[list[str], set[str]]] = {}

    def scan(stem: str) -> tuple[list[str], set[str]]:
        if stem not in scans:
            scans[stem] = _scan(ast.parse(texts[stem], filename=f"{stem}.py"))
        return scans[stem]

    reasons: dict[str, list[str]] = {}
    for stem, text in texts.items():
        if "matrix" in text:
            refs, _imported = scan(stem)
            if refs:
                reasons[stem] = refs
    changed = True
    while changed:  # through local helper imports, to a fixed point
        changed = False
        for stem, text in texts.items():
            if stem in reasons or not any(dependent in text for dependent in reasons):
                continue
            via = sorted(name for name in scan(stem)[1] if name in reasons and name != stem)
            if via:
                reasons[stem] = [f"imports {name}.py" for name in via]
                changed = True
    return {f"{stem}.py": why for stem, why in reasons.items()}


def test_only_the_listed_matrix_tests_depend_on_core_matrix() -> None:
    dependents = _matrix_dependents()
    unlisted = {name: why for name, why in dependents.items() if name not in MATRIX_ONLY_TESTS}
    assert unlisted == {}, (
        "test modules outside MATRIX_ONLY_TESTS depend on core.matrix; drive the room bot "
        f"core through room_frontend_fakes instead (or list a Matrix-only module): {unlisted}"
    )
    stale = sorted(MATRIX_ONLY_TESTS - set(dependents))
    assert stale == [], f"listed in MATRIX_ONLY_TESTS but no longer depend on core.matrix: {stale}"


def test_room_frontend_fakes_stay_channel_neutral() -> None:
    """The neutral fixture module imports neither ``core.matrix`` nor ``core.hande``."""

    tree = ast.parse((TESTS / "room_frontend_fakes.py").read_text(encoding="utf-8"))
    imported = [
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    ] + [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
    assert [name for name in imported if _is_matrix(name) or name.startswith("telegram_bot.core.hande")] == []
    assert not [name for name in imported if name.startswith("test_")], "fixtures must not import test modules"


def test_the_scan_sees_lazy_imports_stubs_and_helpers(tmp_path: Path) -> None:
    """The detector itself: each dependency form is caught; look-alikes are not."""

    cases = {
        "import telegram_bot.core.matrix.bot": True,
        "def f():\n    from telegram_bot.core.matrix.state import load_config": True,
        "from telegram_bot.core import matrix": True,
        "monkeypatch.setitem(sys.modules, 'telegram_bot.core.matrix.state', m)": True,
        "patch.dict(sys.modules, {'telegram_bot.core.matrix.state': m})": True,
        "sys.modules['telegram_bot.core.matrix'] = m": True,
        "monkeypatch.setattr('telegram_bot.core.matrix.bot.time', fake)": True,
        "importlib.import_module('telegram_bot.core.matrix.transport')": True,
        "from telegram_bot.core import matrix_ids": False,
        "import telegram_bot.core.matrix_ids": False,
        "logging.LogRecord('telegram_bot.core.matrix.bot', 20, __file__, 1, 'x', (), None)": False,
        "from telegram_bot.core.frontend.room_bot import RoomFrontendBot": False,
    }
    for source, expected in cases.items():
        refs, _imported = _scan(ast.parse(source))
        assert bool(refs) is expected, source
    _refs, imported = _scan(ast.parse("from test_matrix_bot import _bot\nimport room_frontend_fakes"))
    assert {"test_matrix_bot", "room_frontend_fakes"} <= imported
