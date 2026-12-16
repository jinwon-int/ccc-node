"""start.sh and a bridge/venv that is a managed generation symlink (#3185 b).

scripts/bridge-venv-generation.sh (#3069) turns bridge/venv into a symlink to
bridge/venvs/<key>. start.sh must not sync dependencies in place through that
symlink (it would install into the generation another bridge serves); it only
reports whether the generation matches the checkout's lock. A plain directory
keeps the old in-place sync, and a dangling generation symlink stops start-up
instead of creating a fresh venv through it.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BRIDGE = Path(__file__).resolve().parents[1]
START_SH = BRIDGE / "start.sh"
GEN_SCRIPT = BRIDGE.parent / "scripts" / "bridge-venv-generation.sh"

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("flock") is None,
    reason="the generation script needs Linux coreutils + flock",
)

_RUN = r'''
CCC_START_SH_LIB_ONLY=1 . "$1" --path "$2" >/dev/null
REPO_ROOT="$3"
VENV_DIR="$3/bridge/venv"
ENV_FILE="$3/bridge/.env"
"$4"
'''


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "bridge").mkdir(parents=True)
    (repo / "scripts").mkdir()
    shutil.copy2(GEN_SCRIPT, repo / "scripts" / GEN_SCRIPT.name)
    (repo / "bridge" / "requirements.lock.txt").write_text("pkg==1\n", encoding="utf-8")
    return repo


def _fake_python(venv: Path, marker: Path) -> None:
    """A venv whose python records that dependency_bootstrap.py was run."""
    (venv / "bin").mkdir(parents=True)
    python = venv / "bin" / "python"
    python.write_text(f'#!/bin/sh\necho "$@" >> "{marker}"\nexit 0\n', encoding="utf-8")
    python.chmod(0o755)


def _wanted_key(repo: Path) -> str:
    out = subprocess.run(
        ["bash", str(repo / "scripts" / GEN_SCRIPT.name), "--repo", str(repo), "--status"],
        capture_output=True, text=True, check=True,
    ).stdout
    for line in out.splitlines():
        if line.startswith("bridge-venv-generation: wanted "):
            return line.split()[-1]
    raise AssertionError(out)


def _call(tmp_path: Path, repo: Path, function: str) -> subprocess.CompletedProcess:
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"]}
    return subprocess.run(
        ["bash", "-c", _RUN, "_", str(START_SH), str(project), str(repo), function],
        capture_output=True, text=True, env=env, timeout=60,
    )


def _generation(repo: Path, name: str, marker: Path, ready: bool = True) -> None:
    gen = repo / "bridge" / "venvs" / name
    _fake_python(gen, marker)
    if ready:
        (gen / ".ready").write_text(f"key={name}\n", encoding="utf-8")
    (repo / "bridge" / "venv").symlink_to(f"venvs/{name}")


def test_matching_generation_is_reported_and_never_synced(tmp_path):
    repo = _repo(tmp_path)
    marker = tmp_path / "bootstrap.calls"
    key = _wanted_key(repo)
    _generation(repo, key, marker)
    result = _call(tmp_path, repo, "sync_dependencies")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"bridge venv generation {key} matches the lock" in result.stdout
    assert not marker.exists()


def test_stale_generation_warns_and_still_does_not_install(tmp_path):
    repo = _repo(tmp_path)
    marker = tmp_path / "bootstrap.calls"
    key = _wanted_key(repo)
    _generation(repo, "0123456789ab", marker)
    result = _call(tmp_path, repo, "sync_dependencies")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "managed generation (0123456789ab) that does not match" in result.stdout
    assert f"(wants {key})" in result.stdout
    assert "scripts/bridge-venv-generation.sh, then restart every bridge" in result.stdout
    assert not marker.exists()


def test_generation_without_ready_marker_is_not_called_matching(tmp_path):
    repo = _repo(tmp_path)
    marker = tmp_path / "bootstrap.calls"
    key = _wanted_key(repo)
    _generation(repo, key, marker, ready=False)
    result = _call(tmp_path, repo, "sync_dependencies")
    assert result.returncode == 0
    assert "does not match this checkout's lock" in result.stdout
    assert not marker.exists()


def test_in_place_venv_keeps_the_dependency_sync(tmp_path):
    repo = _repo(tmp_path)
    marker = tmp_path / "bootstrap.calls"
    _fake_python(repo / "bridge" / "venv", marker)
    result = _call(tmp_path, repo, "sync_dependencies")
    assert result.returncode == 0, result.stdout + result.stderr
    calls = marker.read_text(encoding="utf-8")
    assert "dependency_bootstrap.py" in calls
    assert f"--venv-dir {repo}/bridge/venv" in calls


def test_dangling_generation_symlink_stops_start_up(tmp_path):
    repo = _repo(tmp_path)
    (repo / "bridge" / "venv").symlink_to("venvs/gone0000gone")
    result = _call(tmp_path, repo, "ensure_venv")
    assert result.returncode == 1
    assert "points at a missing venv generation (venvs/gone0000gone)" in result.stdout
    assert not (repo / "bridge" / "venvs").exists()
