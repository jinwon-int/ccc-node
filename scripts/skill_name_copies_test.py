#!/usr/bin/env python3
"""Pins the one skill-name rule (ccc-node#3137) across its copies and importers.

``bridge/utils/skill_frontmatter.py`` owns the rule: ``SKILL_NAME_RE``
(lowercase kebab-case, at most ``SKILL_NAME_MAX_LEN`` = 64 characters) and
``is_valid_skill_name``. Before #3137 half the validators had no length cap and
half allowed doubled or trailing hyphens, so a 65-character name installed but
stayed invisible to lookup, the router and retirement, and ``a--b`` passed
lookup but not install.

Python sites that can import the module do: the bridge, and the scripts
through ``scripts/ccc_skill_frontmatter.py``. The sites in COPIES cannot, and
carry the identical pattern; the autosave install gate is shell. This test keeps
every copy identical, checks that the importers bind the canonical pattern, and
fails when a skill-name regex of the old shapes appears anywhere else.

If these tests fail, a name could install but stay invisible to lookup,
routing or retirement.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HERE = ROOT / "scripts"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


CANONICAL = _load(ROOT / "bridge/utils/skill_frontmatter.py", "skill_name_copies_canonical")

# file -> module-level name bound to the copy. Why each cannot import the module:
COPIES = {
    # UserPromptSubmit hook, runs on every prompt; the module costs ~15 ms to load.
    "claude/hooks/lib/skill_router.py": "_NAME_RE",
    # Loads the module on first use (#2960), but every ownership call checks a
    # name; curator.py and the promotion publisher reuse this object.
    "claude/hooks/skill-review/ownership.py": "_NAME_RE",
    # Fallbacks for a lone copy of the script with no module beside it.
    "scripts/ccc-skill-registry.py": "NAME_RE",
    "scripts/ccc_codex_skills.py": "_NAME_RE",
}
# scripts/ file -> attribute that must hold the canonical pattern in a checkout.
IMPORTERS = {
    "ccc-skill-promotion.py": "_NAME_RE",
    "ccc-fleet-skills-sync.py": "NAME_RE",
    "ccc-skill-registry.py": "NAME_RE",
    "ccc_codex_skills.py": "_NAME_RE",
    "ccc-skill-retire.py": "NAME_RE",
}
LONE_COPIES = ("ccc-skill-registry.py", "ccc_codex_skills.py")
SHELL_GATE = "claude/hooks/skill-review/autoinstall.sh"
# The two pre-#3137 validator shapes. Files allowed to keep one: the
# usage-evidence parsers (a later issue unifies them; they accept a superset of
# valid names) and the MCP input schema (advisory; skill_lookup applies the rule).
LEGACY_PATTERNS = ("[a-z0-9][a-z0-9-]{0,63}", "^[a-z0-9]+(?:-[a-z0-9]+)*$")
LEGACY_ALLOWED = {
    "bridge/core/codex_skill_usage.py",
    "bridge/core/danso_skill_usage.py",
    "bridge/core/family_skills_server.py",
    "bridge/core/skill_usage.py",
    "claude/hooks/skill-usage-log.sh",
}
COPY_MARKER = "(?=[a-z0-9-]{1,"
# Walked without git on purpose (tests/test_scripts_test_collection.py: a
# git-only guard would pass vacuously in a tarball checkout).
_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv"}

VALID = ["a", "0", "a-b", "a1-b2-c3", "skill-name-rule", "a" * 64, "x" * 62 + "-y"]
INVALID = [
    "", "-", "a" * 65, "x" * 63 + "-y", "a--b", "a-", "-a", "a-b-", "A", "aB",
    "a_b", "a.b", "a b", "a/b", "..", "a\n", "\na", "\u00e9", "a\x00",
]


def _source_files() -> list[str]:
    """Repo-relative paths of every python and shell file, sorted."""
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for filename in filenames:
            if filename.endswith((".py", ".sh")):
                found.append(Path(dirpath, filename).relative_to(ROOT).as_posix())
    return sorted(found)


def _compile_literal(rel: str, target: str) -> str:
    """The string literal passed to re.compile in the module-level `target = ...`."""
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    assigns = [
        node for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == target for t in node.targets)
    ]
    if len(assigns) != 1:
        raise AssertionError(f"{rel}: expected one module-level {target} assignment")
    calls = [
        node for node in ast.walk(assigns[0].value)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute) and node.func.attr == "compile"
        and isinstance(node.func.value, ast.Name) and node.func.value.id == "re"
    ]
    if len(calls) != 1:
        raise AssertionError(f"{rel}: {target} must hold exactly one re.compile copy")
    call = calls[0]
    if call.keywords or len(call.args) != 1 or not isinstance(call.args[0], ast.Constant):
        raise AssertionError(f"{rel}: {target} copy must be one literal, no flags")
    value = call.args[0].value
    if not isinstance(value, str):
        raise AssertionError(f"{rel}: {target} copy is not a str literal")
    return value


class SkillNameRule(unittest.TestCase):
    def test_canonical_rule(self) -> None:
        self.assertEqual(CANONICAL.SKILL_NAME_MAX_LEN, 64)
        for name in VALID:
            with self.subTest(name=name):
                self.assertTrue(CANONICAL.is_valid_skill_name(name))
        for name in INVALID:
            with self.subTest(name=name):
                self.assertFalse(CANONICAL.is_valid_skill_name(name))
                self.assertIsNone(CANONICAL.SKILL_NAME_RE.match(name))
        for value in (None, 7, b"abc", ["a"]):
            self.assertFalse(CANONICAL.is_valid_skill_name(value))

    def test_copies_are_identical_to_the_canonical_pattern(self) -> None:
        canonical = CANONICAL.SKILL_NAME_RE
        self.assertEqual(canonical.flags, re.compile("").flags)
        for rel, target in COPIES.items():
            with self.subTest(copy=rel):
                self.assertEqual(_compile_literal(rel, target), canonical.pattern)

    def test_importers_bind_the_canonical_pattern(self) -> None:
        added = str(HERE) not in sys.path
        if added:
            sys.path.insert(0, str(HERE))
        try:
            for filename, attr in IMPORTERS.items():
                with self.subTest(script=filename):
                    module = _load(HERE / filename, f"skill_name_copies_{filename[:-3]}")
                    self.assertEqual(getattr(module, attr).pattern, CANONICAL.SKILL_NAME_RE.pattern)
                    if filename in LONE_COPIES:
                        self.assertIsNotNone(module._FRONTMATTER, "checkout must use the module")
        finally:
            if added:
                sys.path.remove(str(HERE))

    def test_lone_copies_fall_back_to_the_pinned_pattern(self) -> None:
        # ccc-doctor fixtures copy ccc_codex_skills.py alone into a bare repo.
        for filename in LONE_COPIES:
            with self.subTest(script=filename), tempfile.TemporaryDirectory() as tmp:
                scripts = Path(tmp) / "scripts"
                scripts.mkdir()
                shutil.copyfile(HERE / filename, scripts / filename)
                saved_path = list(sys.path)
                saved_module = sys.modules.pop("ccc_skill_frontmatter", None)
                sys.path[:] = [p for p in sys.path if Path(p or ".").resolve() != HERE]
                try:
                    module = _load(scripts / filename, f"skill_name_lone_{filename[:-3]}")
                finally:
                    sys.path[:] = saved_path
                    if saved_module is not None:
                        sys.modules["ccc_skill_frontmatter"] = saved_module
                self.assertIsNone(module._FRONTMATTER)
                self.assertEqual(module.__dict__[IMPORTERS[filename]].pattern,
                                 CANONICAL.SKILL_NAME_RE.pattern)

    def test_shell_install_gate_applies_the_same_rule(self) -> None:
        text = (ROOT / SHELL_GATE).read_text(encoding="utf-8")
        kebab = re.search(r"^KEBAB='([^']+)'$", text, re.M)
        self.assertIsNotNone(kebab)
        lint = text.split("gate_lint() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn('printf \'%s\' "$name" | grep -qE "$KEBAB"', lint)
        cap = re.search(r'\[ "\$\{#name\}" -le ([0-9]+) \]', lint)
        self.assertIsNotNone(cap)
        self.assertEqual(int(cap.group(1)), CANONICAL.SKILL_NAME_MAX_LEN)
        gate = 'printf "%s" "$1" | grep -qE "$2" && [ "${#1}" -le "$3" ]'
        for name in VALID + INVALID:
            if "\n" in name or "\x00" in name:
                continue  # fm_field yields one line; argv cannot carry NUL
            with self.subTest(name=name):
                shell = subprocess.run(
                    ["bash", "-c", gate, "gate", name, kebab.group(1), cap.group(1)],
                    env={"LC_ALL": "C", "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                    check=False,
                )
                self.assertEqual(shell.returncode == 0, CANONICAL.is_valid_skill_name(name))

    def test_no_other_skill_name_regex(self) -> None:
        own = Path(__file__).resolve().relative_to(ROOT).as_posix()
        canonical = "bridge/utils/skill_frontmatter.py"
        stray: list[str] = []
        sources = _source_files()
        self.assertIn(canonical, sources)
        for rel in sources:
            if rel == own:
                continue
            text = (ROOT / rel).read_text(encoding="utf-8", errors="replace")
            if rel not in LEGACY_ALLOWED and any(p in text for p in LEGACY_PATTERNS):
                stray.append(f"{rel}: old skill-name pattern (use SKILL_NAME_RE)")
            if COPY_MARKER in text and rel != canonical and rel not in COPIES:
                stray.append(f"{rel}: unregistered copy of SKILL_NAME_RE (add it to COPIES)")
        self.assertEqual(stray, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
