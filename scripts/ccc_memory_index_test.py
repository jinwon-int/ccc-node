"""ccc_memory_index.py: importing it must not touch the live index (#3267)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys

import pytest

SCRIPTS = Path(__file__).resolve().parent
TOOL = SCRIPTS / "ccc_memory_index.py"


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    memories = tmp_path / "memories"
    memories.mkdir()
    (memories / "MEMORY.md").write_text("The relay runs on port 1.\n", encoding="utf-8")
    keep = {k: v for k, v in os.environ.items() if not k.startswith(("CCC_", "NUNCHI_"))}
    return {
        **keep,
        "HOME": str(tmp_path / "home"),
        "CCC_STATE_DIR": str(tmp_path / "state"),
        "CCC_MEMORY_DIR": str(memories),
        "CCC_MEMORY_CACHE_DIR": str(tmp_path / "cache"),
    }


def _cli(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(TOOL), *args], env=env, capture_output=True, text=True, check=False
    )


def _import(env: dict[str, str], code: str, *argv: str) -> subprocess.CompletedProcess[str]:
    prelude = f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); import ccc_memory_index as m; "
    return subprocess.run(
        [sys.executable, "-B", "-c", prelude + code, *argv],
        env=env, capture_output=True, text=True, check=False,
    )


def _snapshot(root: Path) -> dict[str, tuple[int, bytes]]:
    return {
        str(p.relative_to(root)): (p.stat().st_mtime_ns, p.read_bytes())
        for p in sorted(root.rglob("*")) if p.is_file()
    }


def test_import_creates_nothing_and_ignores_the_callers_arguments(
    tmp_path: Path, env: dict[str, str]
) -> None:
    before = _snapshot(tmp_path)
    # "--verbose" belongs to the importing program; it used to end it with a usage error.
    proc = _import(env, "print(m.normalize_for_hash('  A  b '))", "--verbose")

    assert (proc.returncode, proc.stdout, proc.stderr) == (0, "a b\n", "")
    assert _snapshot(tmp_path) == before
    assert not (tmp_path / "state").exists()


def test_import_leaves_an_existing_index_alone(tmp_path: Path, env: dict[str, str]) -> None:
    assert _cli(env, "rebuild").returncode == 0
    (tmp_path / "memories" / "MEMORY.md").write_text("Changed since.\n", encoding="utf-8")
    before = _snapshot(tmp_path / "state")

    assert _import(env, "m.nunchi_closed_texts()").returncode == 0

    assert _snapshot(tmp_path / "state") == before


def test_nunchi_closures_can_be_read_without_indexing(tmp_path: Path, env: dict[str, str]) -> None:
    store = tmp_path / "facts.db"
    con = sqlite3.connect(store)
    con.execute("CREATE TABLE peer_facts (fact TEXT, valid_to TEXT)")
    con.executemany("INSERT INTO peer_facts VALUES (?, ?)",
                    [("Closed  one", "2026-12-01"), ("Open one", None)])
    con.commit()
    con.close()

    proc = _import({**env, "CCC_MEMORY_NUNCHI_DB": str(store)}, "print(sorted(m.nunchi_closed_texts()))")

    assert proc.stdout == "['closed one']\n", proc.stderr
    assert not (tmp_path / "state").exists()


def test_cli_still_indexes_and_keeps_private_modes(tmp_path: Path, env: dict[str, str]) -> None:
    empty = json.loads(_cli(env, "check").stdout)
    assert (empty["ok"], empty["documents"]) == (True, 0)

    report = json.loads(_cli(env).stdout)  # no argument means update

    database = tmp_path / "state" / "memory-index.sqlite"
    assert (report["ok"], report["documents"], report["db"]) == (True, 1, str(database))
    assert stat.S_IMODE(database.stat().st_mode) == 0o600
    assert stat.S_IMODE(database.parent.stat().st_mode) == 0o700
    assert json.loads(_cli(env, "check").stdout)["documents"] == 1


def test_cli_rejects_an_unknown_command_before_writing(tmp_path: Path, env: dict[str, str]) -> None:
    proc = _cli(env, "nope")

    assert proc.returncode == 2
    assert proc.stderr == "usage: ccc_memory_index.py [update|rebuild|check]\n"
    assert not (tmp_path / "state").exists()
