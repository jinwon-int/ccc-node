"""Every scripts/ python test file must really run in CI (#1528, #3139).

``tests/test_root_test_collection.py`` pins this for ``tests/``. For
``scripts/`` the wiring is now one rule instead of hand-kept name lists
(#3139): ``scripts/validate-harness.sh`` discovers every tracked
``scripts/**/test_*.py`` and ``scripts/**/*_test.py`` (pyproject
``python_files``) and hands them to ONE pytest pass in the static phase, minus
its ``PYTEST_EXCLUDE`` manifest. Each manifest entry carries a mode:

* ``:python3`` — validate-harness runs the file as ``python3 <file>`` in every
  mode (e.g. a bare ``main()`` guard that pytest collects nothing from);
* ``:ci.yml`` — the file needs the bridge venv and runs in a pytest step of
  ``.github/workflows/ci.yml``.

Being *named* somewhere used to count as wiring; a file whose tests pytest
cannot see (no ``test_*`` functions, no ``TestCase``) then "ran" with zero
tests and stayed green. The guard now asks pytest: every discovered file must
collect at least one test, and every excluded file must run its declared way.

The 2026-09-24 audit (#1528) found ten scripts/ test files that ran nowhere.
Dependency-free apart from pytest itself, which the job running this guard
installs anyway (no PyYAML, no git: ``git ls-files`` would make the guard
silently vacuous in a tarball checkout).
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import unittest
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"
VALIDATE_HARNESS = SCRIPTS_DIR / "validate-harness.sh"

# A pytest invocation and its (possibly line-continued) arguments.
_PYTEST_CMD = re.compile(r"python -m pytest\b((?:\\\n|[^\n])*)")
# A path handed to pytest that lives under scripts/: a file or a directory.
_SCRIPTS_ARG = re.compile(r"(?<![\w/.-])(scripts/[\w./-]+)")

_SKIP_DIRS = {"__pycache__", "node_modules", ".venv", "venv"}

# The discovery rule of validate-harness.sh's scripts/ pass and its
# PYTEST_EXCLUDE manifest (`<path>:<mode>` entries, one per line).
_HARNESS_DISCOVERY = ("git ls-files -- 'scripts/*.py'", 'case "${f##*/}" in test_*.py|*_test.py) ;;')
_EXCLUDE_BLOCK = re.compile(r"^PYTEST_EXCLUDE=\(\n(.*?)^\)", re.M | re.S)
_EXCLUDE_ENTRY = re.compile(r"^\s+(scripts/\S+?\.py)(?::([\w.]+))?\s*$", re.M)
_MODES = {"python3", "ci.yml"}

# `path::...` lines of `pytest --collect-only -q`.
_COLLECTED_ITEM = re.compile(r"^(scripts/\S+?\.py)::", re.M)


def _scripts_test_files():
    """Tracked-shape python test files under scripts/ (both naming styles)."""
    out = set()
    for pattern in ("test_*.py", "*_test.py"):
        for path in SCRIPTS_DIR.rglob(pattern):
            if _SKIP_DIRS.intersection(path.parts):
                continue
            out.add(path.relative_to(REPO_ROOT).as_posix())
    return out


def _pytest_paths(text):
    """scripts/ paths (files or directories) named in pytest invocations."""
    paths = set()
    for cmd in _PYTEST_CMD.finditer(text):
        paths.update(_SCRIPTS_ARG.findall(cmd.group(1)))
    return paths


def _exclude_manifest(harness):
    """``{path: mode}`` of PYTEST_EXCLUDE; mode is None when an entry has none."""
    block = _EXCLUDE_BLOCK.search(harness)
    if not block:
        return {}
    return {path: (mode or None) for path, mode in _EXCLUDE_ENTRY.findall(block.group(1))}


def _harness_discovered(harness, present):
    """Files of ``present`` that validate-harness.sh's pytest pass collects.

    Empty when the discovery rule is gone from the script, so removing it
    turns this guard red instead of leaving every file "wired".
    """
    if not all(marker in harness for marker in _HARNESS_DISCOVERY):
        return set()
    excluded = set(_exclude_manifest(harness))
    return {p for p in present if p not in excluded}


def _collected_counts(files):
    """``Counter`` of tests pytest collects per file, plus pytest's output."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(REPO_ROOT / ".github" / "pythonpath"), env.get("PYTHONPATH", "")) if p
    )
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *sorted(files)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )
    output = proc.stdout + proc.stderr
    return Counter(_COLLECTED_ITEM.findall(proc.stdout)), proc.returncode, output


class ScriptsTestCollectionTests(unittest.TestCase):
    def setUp(self):
        self.present = _scripts_test_files()
        self.harness = VALIDATE_HARNESS.read_text(encoding="utf-8")
        self.ci = CI_YML.read_text(encoding="utf-8")
        self.manifest = _exclude_manifest(self.harness)
        self.discovered = _harness_discovered(self.harness, self.present)

    def test_fixture_is_meaningful(self):
        # Guard the guard: a wrong glob or regex would pass everything below.
        self.assertGreater(len(self.present), 40, "scripts/ test glob found almost nothing")
        self.assertGreater(len(self.discovered), 40, "the harness discovery rule matched almost nothing")
        # Both naming styles must be represented, or one convention is invisible.
        self.assertTrue(any(p.rsplit("/", 1)[-1].startswith("test_") for p in self.present))
        self.assertTrue(any(p.endswith("_test.py") for p in self.present))
        # Subdirectories are discovered too (the auto-distill suites live there).
        self.assertTrue(any(p.startswith("scripts/auto-distill/") for p in self.discovered))
        # Without the discovery rule nothing counts as discovered.
        self.assertEqual(set(), _harness_discovered("PYTEST_EXCLUDE=(\n)\n", self.present))

    def test_every_scripts_test_file_is_discovered_or_excluded(self):
        unaccounted = sorted(self.present - self.discovered - set(self.manifest))
        self.assertEqual([], unaccounted, f"scripts/ test files neither discovered nor excluded: {unaccounted}")

    def test_exclude_entries_run_their_declared_way(self):
        self.assertTrue(self.manifest, "PYTEST_EXCLUDE manifest not found in validate-harness.sh")
        ci_paths = _pytest_paths(self.ci)
        problems = []
        for path, mode in sorted(self.manifest.items()):
            if path not in self.present:
                problems.append(f"{path}: not a scripts/ test file")
            elif mode not in _MODES:
                problems.append(f"{path}: mode {mode!r} is not one of {sorted(_MODES)}")
            elif mode == "ci.yml" and not any(
                path == p or path.startswith(p.rstrip("/") + "/") for p in ci_paths
            ):
                problems.append(f"{path}: mode ci.yml but no pytest step in ci.yml names it")
        self.assertEqual([], problems)

    def test_pytest_really_collects_every_discovered_file(self):
        counts, rc, output = _collected_counts(self.discovered)
        # rc 0 = collected; 5 = nothing collected at all (caught below).
        self.assertIn(rc, (0, 5), f"pytest --collect-only failed (rc={rc}):\n{output[-4000:]}")
        empty = sorted(p for p in self.discovered if counts[p] == 0)
        self.assertEqual(
            [],
            empty,
            "pytest collects no test from these discovered scripts/ files, so CI runs "
            "nothing from them — add test_* functions / a TestCase, or put them on "
            f"PYTEST_EXCLUDE with a mode in scripts/validate-harness.sh: {empty}",
        )

    def test_ci_does_not_reference_missing_scripts_tests(self):
        # Mirror failure: a renamed/deleted file still named in a pytest step
        # kills the step on a missing path.
        missing = sorted(p for p in _pytest_paths(self.ci) if not (REPO_ROOT / p).exists())
        self.assertEqual([], missing, f"ci.yml pytest steps name missing scripts/ paths: {missing}")


if __name__ == "__main__":
    sys.exit(unittest.main())
