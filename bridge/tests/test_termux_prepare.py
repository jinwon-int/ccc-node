"""Preparation stays private/bounded and retains pip's original hash gates."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from telegram_bot import termux_prepare as prep


@pytest.fixture(autouse=True)
def _base_interpreter(monkeypatch, request):
    # The suite may run inside a venv; only the guard test exercises the check.
    if "base_interpreter_guard" not in request.node.name:
        monkeypatch.setattr(prep, "require_base_interpreter", lambda: None)


def pin(name, version="1"):
    return f"{name}=={version} \\\n    --hash=sha256:{'a' * 64}\n"


def test_repository_lock_subsets_include_every_native_backend():
    source = Path(prep.__file__).resolve().parent
    native = prep.lock_subset(source / "requirements.lock.txt", prep.NATIVE)
    for name in prep.NATIVE:
        assert f"{name}==" in native
    assert "pyromark==" in native  # Missing this triggered a second maturin build.
    assert "maturin==" not in native
    tools = prep.lock_subset(source.parent / ".github/requirements/bridge-ci.txt", prep.BUILD_TOOLS)
    assert all(f"{name}==" in tools for name in prep.BUILD_TOOLS)


# First version of each native package whose sdist requires maturin>=1.15.
# The Termux builder runs pip with --check-build-dependencies against the
# reviewed system maturin, so a lock that crosses these floors fails the
# `native-wheels` stage on every Termux node (2026-10-12, f08a68ed).
MATURIN_115_FLOORS = {"jiter": (0, 17), "pydantic-core": (2, 50)}


def _release(version):
    return tuple(int(part) for part in version.split(".")[:2])


def test_native_lock_stays_buildable_with_reviewed_maturin():
    if _release(prep.MATURIN_VERSION) >= (1, 15):
        pytest.skip("reviewed maturin already satisfies the 1.15 floors")
    source = Path(prep.__file__).resolve().parent
    native = prep.lock_subset(source / "requirements.lock.txt", prep.NATIVE)
    for name, floor in MATURIN_115_FLOORS.items():
        version = next(line.split("==", 1)[1].split()[0]
                       for line in native.splitlines() if line.startswith(f"{name}=="))
        assert _release(version) < floor, (
            f"{name}=={version} needs maturin>=1.15 but Termux builds with "
            f"maturin {prep.MATURIN_VERSION}; keep the cap in bridge-ci.in")


# First pyromark release whose sdist Cargo.toml carries `[lints.cargo]` deny
# groups. The Termux cargo rejects that manifest (`cargo::manual_readme`), so
# `native-wheels` fails on every Termux node while glibc CI, which installs the
# published wheel, stays green (2026-12-08, 5a58dd17, #3082).
PYROMARK_CARGO_LINT_FLOOR = (0, 10, 7)


def test_native_lock_keeps_pyromark_below_the_cargo_lint_floor():
    source = Path(prep.__file__).resolve().parent
    native = prep.lock_subset(source / "requirements.lock.txt", prep.NATIVE)
    version = next(line.split("==", 1)[1].split()[0]
                   for line in native.splitlines() if line.startswith("pyromark=="))
    release = tuple(int(part) for part in version.split(".")[:3])
    assert release < PYROMARK_CARGO_LINT_FLOOR, (
        f"pyromark=={version} denies cargo manifest lints and does not build on "
        "Termux; keep the pyromark cap in bridge-ci.in until a Termux node has "
        "built the newer sdist")


@pytest.mark.parametrize("content", [
    "thing>=1", "thing==1", "-r other.txt", "--index-url https://invalid.example",
    pin("thing") + pin("thing"), pin("thing") + "--extra-index-url https://invalid.example",
    pin("thing").replace("sha256:", "sha1:"), pin("other"),
    pin("thing").replace("a" * 64, "a" * 63),
])
def test_malformed_or_unhashed_locks_fail_closed(tmp_path, content):
    path = tmp_path / "lock"
    path.write_text(content)
    with pytest.raises(prep.PreparationError):
        prep.lock_subset(path, ("thing",))


def test_lock_symlink_and_oversize_rejected(tmp_path):
    target = tmp_path / "target"
    target.write_text(pin("thing"))
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(prep.PreparationError):
        prep.lock_subset(link, ("thing",))
    target.write_bytes(b"x" * (4 * 1024**2 + 1))
    with pytest.raises(prep.PreparationError):
        prep.lock_subset(target, ("thing",))


def test_private_atomic_workspace_and_receipt_under_permissive_umask(tmp_path):
    tmp_path.chmod(0o700)
    old = os.umask(0o022)
    try:
        work = prep.fresh_workspace(tmp_path / "new")
        prep.private_write(work / "receipt", "preserved")
    finally:
        os.umask(old)
    assert work.stat().st_mode & 0o777 == 0o700
    assert (work / "receipt").stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        prep.fresh_workspace(work)
    with pytest.raises(FileExistsError):
        prep.private_write(work / "receipt", "overwrite")
    assert (work / "receipt").read_text() == "preserved"


def test_workspace_rejects_symlink_ancestors_and_public_parent(tmp_path):
    actual = tmp_path / "actual"
    actual.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(actual, target_is_directory=True)
    with pytest.raises(prep.PreparationError):
        prep.fresh_workspace(link / "run")
    actual.chmod(0o755)
    with pytest.raises(prep.PreparationError):
        prep.fresh_workspace(actual / "run")
    assert not (actual / "run").exists()


def test_child_environment_removes_install_and_build_overrides(tmp_path, monkeypatch):
    for key in ("LDFLAGS", "CARGO_ENCODED_RUSTFLAGS", "PIP_NO_DEPS", "PIP_NO_VERIFY", "PIP_INDEX_URL", "PYTHONPATH", "RUSTFLAGS", "CARGO_TARGET_DIR", "CCC_DEPS_SMOKE_STRICT"):
        monkeypatch.setenv(key, "PRIVATE")
    env = prep.build_environment(tmp_path, 24, 1)
    assert "PRIVATE" not in json.dumps(env)
    assert env["ANDROID_API_LEVEL"] == "24"
    assert env["CARGO_BUILD_JOBS"] == "1"
    assert env["RUSTFLAGS"] == "-C link-arg=-Wl,--threads=1"
    assert env["LDFLAGS"] == "-Wl,--threads=1"
    assert "CARGO_ENCODED_RUSTFLAGS" not in env
    assert env["PIP_CONFIG_FILE"] == os.devnull
    assert env["PIP_CACHE_DIR"] == str(tmp_path / "pip-cache")


def test_runner_preserves_failure_without_echoing_child_body(tmp_path, capsys):
    runner = prep.Runner(tmp_path, dict(os.environ), 3)
    with pytest.raises(prep.PreparationError, match="fixture_fail"):
        runner.run("fixture", [sys.executable, "-c", "print('PRIVATE'); raise SystemExit(9)"])
    assert runner.stages[0]["exit_code"] == 9
    assert "PRIVATE" not in json.dumps(runner.stages)
    assert "PRIVATE" not in str(capsys.readouterr())
    assert "PRIVATE" in (tmp_path / "fixture.log").read_text()
    assert (tmp_path / "fixture.log").stat().st_mode & 0o777 == 0o600


def _publish_pids(marker, expr):
    """Probe source that publishes ``expr`` into ``marker`` atomically.

    A plain ``write_text`` creates the file empty before writing it, so a
    reader -- or a cancellation signal -- landing in between left an empty
    marker behind (#2630). The probe needs ``os`` and ``Path`` imported.
    """
    tmp = f"{marker}.tmp"
    return f"Path({tmp!r}).write_text({expr}); os.replace({tmp!r}, {str(marker)!r})"


def _read_pids(marker, count, *, driver=None, timeout=5.0):
    """Wait until ``marker`` holds ``count`` parseable PIDs and return them."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            pids = tuple(int(part) for part in marker.read_text().split())
        except (FileNotFoundError, ValueError):
            pids = ()
        if len(pids) == count:
            return pids
        if driver is not None and driver.poll() is not None:
            pytest.fail(driver.communicate()[1])
        if time.monotonic() >= deadline:
            pytest.fail(f"probe marker {marker.name} not fully written within {timeout}s")
        time.sleep(0.01)


def test_deadline_kills_descendant_and_prevents_next_spawn(tmp_path):
    runner = prep.Runner(tmp_path, dict(os.environ), 0.3)
    marker = tmp_path / "pid"
    code = ("import os,subprocess,time; from pathlib import Path; "
            "p=subprocess.Popen(['sleep','30']); "
            f"{_publish_pids(marker, 'str(p.pid)')}; time.sleep(30)")
    with pytest.raises(prep.PreparationError, match="slow_timeout"):
        runner.run("slow", [sys.executable, "-c", code])
    with pytest.raises(prep.PreparationError, match="budget_exhausted"):
        runner.run("never", [sys.executable, "-c", "raise SystemExit(0)"])
    assert len(runner.stages) == 1
    (pid,) = _read_pids(marker, 1, timeout=1.0)
    proc = Path(f"/proc/{pid}/stat")
    for _ in range(100):
        try:
            if proc.read_text().split()[2] == "Z":
                return
        except (FileNotFoundError, ProcessLookupError):
            return
        time.sleep(0.01)
    pytest.fail("child remained runnable")


@pytest.mark.parametrize("value", ["nan", "inf", "0", "7201", "-1"])
def test_invalid_deadlines(value):
    with pytest.raises(Exception):
        prep.timeout_value(value)


def test_no_workspace_on_api_mismatch(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(prep, "android_build_api", lambda: 24)
    monkeypatch.setenv("ANDROID_API_LEVEL", "33")
    target = tmp_path / "run"
    assert prep.main(["--work-dir", str(target)]) == 1
    assert not target.exists()
    assert json.loads(capsys.readouterr().out)["reason"] == "android_api_override_mismatch"


def test_no_workspace_on_low_disk(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(prep, "android_build_api", lambda: 24)
    monkeypatch.delenv("ANDROID_API_LEVEL", raising=False)
    monkeypatch.setattr(prep.shutil, "disk_usage", lambda p: type("Disk", (), {"free": 1})())
    assert prep.main(["--work-dir", str(tmp_path / "run")]) == 1
    assert not (tmp_path / "run").exists()
    assert json.loads(capsys.readouterr().out)["reason"] == "insufficient_free_disk"


def test_preparation_keeps_hash_and_backend_checks_and_real_reinstall(tmp_path, monkeypatch):
    source = Path(prep.__file__).resolve().parent
    monkeypatch.setattr(prep, "provenance", lambda runner: {"fixture": True})
    (tmp_path / "wheelhouse").mkdir()
    runner = prep.Runner(tmp_path, {}, 30)
    calls = []
    monkeypatch.setattr(runner, "run", lambda name, argv: calls.append((name, argv)))
    report = {"scenarios": {"fresh_install": "not_run", "reinstall": "not_run", "promotion": "not_run"}}
    prep.prepare(runner, source, report, True)
    commands = dict(calls)
    assert "--check-build-dependencies" in commands["native-wheels"]
    assert "--no-build-isolation" in commands["native-wheels"]
    assert "--require-hashes" in commands["native-wheels"]
    assert "--require-hashes" in commands["build-tools"]
    assert "--force-reinstall" in commands["force-reinstall"]
    assert "--require-hashes" in commands["force-reinstall"]
    assert commands["fresh-install"][-2:] == ["--process-unlocked", "0"]
    assert "--system-site-packages" not in commands["runtime-venv"]
    assert report["scenarios"] == {"fresh_install": "pass", "reinstall": "pass", "promotion": "not_run"}
    assert list(commands).index("native-wheels") < list(commands).index("fresh-install")


def test_failed_install_is_recorded_and_preserved(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(prep, "android_build_api", lambda: 24)
    monkeypatch.delenv("ANDROID_API_LEVEL", raising=False)
    def fail(runner, source, report, reinstall):
        report["scenarios"]["fresh_install"] = "in_progress"
        raise prep.PreparationError("fresh-install_fail")
    monkeypatch.setattr(prep, "prepare", fail)
    tmp_path.chmod(0o700)
    work = tmp_path / "failed"
    assert prep.main(["--work-dir", str(work)]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["scenarios"]["fresh_install"] == "fail"
    assert report["scenarios"]["promotion"] == "not_run"
    assert json.loads((work / "receipt.json").read_text()) == report


@pytest.mark.parametrize("sig", [2, 15])
def test_cli_cancellation_kills_probe_and_keeps_receipt(tmp_path, sig):
    import signal
    import subprocess

    tmp_path.chmod(0o700)
    work = tmp_path / "job"
    marker = tmp_path / "probe.pid"
    source = Path(prep.__file__).resolve()
    probe = ("import os,time; from pathlib import Path; "
             f"{_publish_pids(marker, 'str(os.getpid())')}; time.sleep(30)")
    # Run the real CLI lifecycle with a controlled readiness probe. This uses
    # verify_runtime's actual Runner path, including its process group owner.
    code = f'''
import importlib.util, sys
sys.path.insert(0, {str(source.parent)!r})
spec = importlib.util.spec_from_file_location("preparation_fixture", {str(source)!r})
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
m.android_build_api = lambda: 24
m.require_base_interpreter = lambda: None
m.PROBES = (("blocked", ("-c", {probe!r})),)
def prepare(runner, source, report, reinstall):
    report["scenarios"]["fresh_install"] = "in_progress"
    original = runner.run
    def run(name, argv):
        if name.endswith("-identity"):
            return
        return original(name, argv)
    runner.run = run
    m.verify_runtime(runner, sys.executable, "fresh-readiness")
m.prepare = prepare
raise SystemExit(m.main(["--work-dir", {str(work)!r}]))
'''
    env = dict(os.environ)
    env.pop("ANDROID_API_LEVEL", None)
    with subprocess.Popen([sys.executable, "-c", code], env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, start_new_session=True) as driver:
        try:
            (probe_pid,) = _read_pids(marker, 1, driver=driver)
            driver.send_signal(sig)
            stdout, _ = driver.communicate(timeout=5)
        finally:
            if driver.poll() is None:
                os.killpg(driver.pid, signal.SIGKILL)
                driver.wait()
    report = json.loads(stdout)
    assert report["status"] == "error"
    assert report["stages"][-1]["status"] == "cancelled"
    assert report["scenarios"]["fresh_install"] == "fail"
    assert json.loads((work / "receipt.json").read_text()) == report
    with pytest.raises(ProcessLookupError):
        os.kill(probe_pid, 0)  # The direct probe was reaped.


def _wait_for_state(pid, states, *, timeout=10.0):
    """Poll ``/proc`` until ``pid`` is in one of ``states`` (``None``: reaped).

    Each step of a signal choreography waits for the state it needs instead
    of sleeping a fixed time that a busy runner can outlast (#2903).
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            state = stat.rpartition(")")[2].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            state = None
        if state in states:
            return state
        if time.monotonic() >= deadline:
            pytest.fail(f"pid {pid} stayed in state {state!r}, wanted one of {states!r}")
        time.sleep(0.01)


def test_cancellation_kills_workers_after_group_leader_exits(tmp_path):
    import signal
    import subprocess

    marker = tmp_path / "pids"
    release = tmp_path / "release"
    source = Path(prep.__file__).resolve().parent
    publish = _publish_pids(marker, "str(os.getpid())+' '+str(p.pid)")
    # The leader exits only once the test has stopped the driver, so its exit
    # is always the unreaped one; the deadline only bounds a broken run.
    probe = ("import os,subprocess,sys,time; from pathlib import Path; "
             "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
             f"{publish}; d=time.monotonic()+30\n"
             f"while not os.path.exists({str(release)!r}) and time.monotonic()<d: time.sleep(0.01)")
    code = (f"import sys,signal; sys.path.insert(0,{str(source)!r}); import termux_prepare as m; "
            f"r=m.Runner(m.Path({str(tmp_path)!r}),dict(m.os.environ),60); "
            f"r.run('fixture',[sys.executable,'-c',{probe!r}])")
    with subprocess.Popen([sys.executable, "-c", code], start_new_session=True,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as driver:
        leader = worker = None
        try:
            leader, worker = _read_pids(marker, 2)
            os.kill(driver.pid, signal.SIGSTOP)
            _wait_for_state(driver.pid, ("T",))  # The driver can no longer reap.
            release.touch()
            _wait_for_state(leader, ("Z",))  # Exited, held unreaped by the driver.
            os.kill(driver.pid, signal.SIGINT)
            os.kill(driver.pid, signal.SIGCONT)
            assert driver.wait(timeout=30) != 0
            _wait_for_state(worker, ("Z", None))
        finally:
            for group in (driver.pid, leader):
                if group is not None:
                    try:
                        os.killpg(group, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            driver.wait()


def test_cancelled_run_reaps_despite_leaked_popen_wait_lock(tmp_path, monkeypatch):
    # #2903: an interrupt between Popen.wait's lock acquire and its ``try``
    # leaves the lock held. Pin that window: the timed wait takes the lock and
    # is interrupted. A cleanup that still went through Popen.wait would spin
    # on the held lock until the bounded wait below raised TimeoutExpired.
    class InterruptedPopen(prep.subprocess.Popen):
        def wait(self, timeout=None):
            if timeout is None:
                return super().wait(timeout=5)
            self._waitpid_lock.acquire()
            raise KeyboardInterrupt

    monkeypatch.setattr(prep.subprocess, "Popen", InterruptedPopen)
    runner = prep.Runner(tmp_path, dict(os.environ), 30)
    with pytest.raises(prep.PreparationError, match="fixture_cancelled"):
        runner.run("fixture", [sys.executable, "-c", "import time; time.sleep(30)"])
    assert runner.stages[0]["status"] == "cancelled"


# --- #2175: same-node native wheel reuse and base-interpreter guard ---------

WHEELS = {
    "cryptography-50.0.1-cp314-abi3-android_24_arm64_v8a.whl": b"crypto",
    "jiter-0.16.0-cp314-cp314-android_24_arm64_v8a.whl": b"jiter",
    "pydantic_core-2.46.5-cp314-cp314-android_24_arm64_v8a.whl": b"pydantic",
    "pyromark-0.9.13-cp314-cp314-android_24_arm64_v8a.whl": b"pyromark",
    "rpds_py-2026.6.3-cp314-cp314-android_24_arm64_v8a.whl": b"rpds",
}
NATIVE_SUBSET = "".join(pin(name).replace(" \\\n   ", "") for name in prep.NATIVE)
TOOLS_SUBSET = "".join(pin(name).replace(" \\\n   ", "") for name in prep.BUILD_TOOLS)
INPUTS = {"android_api": 24, "linker_threads": 1, "lock_sha256": {"native": "n", "build-tools": "b"},
          "lock_subset_sha256": {"native": prep.locks.subset_sha256(NATIVE_SUBSET),
                                 "build-tools": prep.locks.subset_sha256(TOOLS_SUBSET)},
          "toolchain": {"rustc": {"binary_sha256": "r"}, "python": "3.14.6"}}


def sha(data):
    import hashlib
    return hashlib.sha256(data).hexdigest()


def prior_job(root, **overrides):
    root.chmod(0o700)
    job = root / "prior"
    job.mkdir(mode=0o700)
    for name in ("wheelhouse", "pip-cache"):
        (job / name).mkdir(mode=0o700)
    (job / "pip-cache/wheels").mkdir(mode=0o700)
    for index, (name, data) in enumerate(WHEELS.items()):
        entry = job / "pip-cache/wheels" / f"{index:02x}" / "key"
        entry.mkdir(parents=True, mode=0o700)
        (entry / name).write_bytes(data)
        (entry / "origin.json").write_text('{"archive_info": {}}')
        (job / "wheelhouse" / name).write_bytes(data)
    extra = job / "pip-cache/wheels/ff/key"
    extra.mkdir(parents=True, mode=0o700)
    (extra / "cffi-2.1.1-cp314-cp314-android_24_arm64_v8a.whl").write_bytes(b"cffi")
    receipt = {"schema": "ccc.termux-preparation.v1", "status": "ready", "work_dir": str(job),
               "scenarios": {"fresh_install": "pass"}, **INPUTS,
               "wheels": {name: sha(data) for name, data in WHEELS.items()}}
    receipt.update(overrides)
    receipt = {key: value for key, value in receipt.items() if value is not DROP}
    prep.private_write(job / "receipt.json", json.dumps(receipt))
    prep.private_write(job / "native.lock.txt", NATIVE_SUBSET)
    prep.private_write(job / "build-tools.lock.txt", TOOLS_SUBSET)
    return job


DROP = object()  # prior_job(..., field=DROP) omits a receipt field (pre-#2524 receipt)


def new_work(root):
    work = root / "new"
    work.mkdir(mode=0o700)
    for name in ("wheelhouse", "pip-cache", "tmp", "cargo-target"):
        (work / name).mkdir(mode=0o700)
    return work


def test_base_interpreter_guard_refuses_venv_before_workspace(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(prep.sys, "prefix", str(tmp_path / "venv"))
    monkeypatch.setattr(prep.sys, "base_prefix", str(tmp_path / "base"))
    assert prep.main(["--work-dir", str(tmp_path / "run")]) == 1
    assert not (tmp_path / "run").exists()
    assert json.loads(capsys.readouterr().out)["reason"] == "must_run_with_base_interpreter"


def test_base_interpreter_guard_accepts_base_prefix(monkeypatch):
    monkeypatch.setattr(prep.sys, "prefix", prep.sys.base_prefix)
    prep.require_base_interpreter()


def test_reuse_copies_private_cache_and_records_source(tmp_path):
    job = prior_job(tmp_path)
    receipt = prep.load_reuse_source(job)
    work = new_work(tmp_path)
    report = dict(INPUTS)
    prep.reuse_native_wheels(work, receipt, report)
    assert report["native_wheels"]["mode"] == "reused"
    assert report["native_wheels"]["from"] == str(job)
    assert report["native_wheels"]["receipt_sha256"] == sha((job / "receipt.json").read_bytes())
    cache = prep.native_cache_wheels(work / "pip-cache/wheels")
    assert cache == {name: [sha(data)] for name, data in WHEELS.items()}
    assert (work / "pip-cache/wheels/ff/key/cffi-2.1.1-cp314-cp314-android_24_arm64_v8a.whl").exists()
    assert (work / "pip-cache/wheels/00/key/origin.json").exists()
    for path in (work / "pip-cache/wheels").rglob("*"):
        assert path.stat().st_mode & 0o077 == 0
    assert sorted(p.name for p in (work / "wheelhouse").iterdir()) == sorted(WHEELS)


@pytest.mark.parametrize("field,value", [
    ("android_api", 33), ("linker_threads", 2),
    ("lock_subset_sha256", {"native": "c" * 64, "build-tools": INPUTS["lock_subset_sha256"]["build-tools"]}),
    ("lock_subset_sha256", {"native": INPUTS["lock_subset_sha256"]["native"], "build-tools": "c" * 64}),
    ("toolchain", {"rustc": {"binary_sha256": "other-node"}, "python": "3.14.6"}),
])
def test_reuse_refuses_any_build_input_mismatch(tmp_path, field, value):
    receipt = prep.load_reuse_source(prior_job(tmp_path))
    work = new_work(tmp_path)
    report = {**INPUTS, field: value}
    with pytest.raises(prep.PreparationError, match=f"reuse_{field}_mismatch"):
        prep.reuse_native_wheels(work, receipt, report)
    assert not (work / "pip-cache/wheels").exists()


@pytest.mark.parametrize("overrides,reason", [
    ({"status": "error"}, "reuse_receipt_not_ready"),
    ({"scenarios": {"fresh_install": "fail"}}, "reuse_receipt_not_ready"),
    ({"schema": "other"}, "reuse_receipt_not_ready"),
    ({"work_dir": "/elsewhere/job"}, "reuse_receipt_work_dir_mismatch"),
    ({"wheels": {"cryptography-1-x.whl": "a" * 64}}, "reuse_receipt_wheels_invalid"),
    ({"wheels": {**{n: sha(d) for n, d in WHEELS.items()}, "extra-1-x.whl": "a" * 64}},
     "reuse_receipt_wheels_invalid"),
    ({"wheels": {n: "short" for n in WHEELS}}, "reuse_receipt_wheels_invalid"),
])
def test_reuse_source_receipt_must_be_ready_and_complete(tmp_path, overrides, reason):
    job = prior_job(tmp_path, **overrides)
    with pytest.raises(prep.PreparationError, match=reason):
        prep.load_reuse_source(job)


def test_reuse_source_rejects_symlink_and_shared_permissions(tmp_path):
    job = prior_job(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(job, target_is_directory=True)
    with pytest.raises(prep.PreparationError, match="reuse_source_must_be_owner_private_dir"):
        prep.load_reuse_source(link)
    (job / "receipt.json").chmod(0o644)
    with pytest.raises(prep.PreparationError, match="reuse_receipt_invalid"):
        prep.load_reuse_source(job)
    (job / "receipt.json").chmod(0o600)
    job.chmod(0o750)
    with pytest.raises(prep.PreparationError, match="reuse_source_must_be_owner_private_dir"):
        prep.load_reuse_source(job)


def test_reuse_refuses_tampered_or_symlinked_cache(tmp_path):
    job = prior_job(tmp_path)
    receipt = prep.load_reuse_source(job)
    victim = next((job / "pip-cache/wheels").rglob("jiter-*.whl"))
    victim.write_bytes(b"tampered")
    with pytest.raises(prep.PreparationError, match="reuse_wheel_hash_mismatch"):
        prep.reuse_native_wheels(new_work(tmp_path), receipt, dict(INPUTS))

    other = tmp_path / "other"
    other.mkdir()
    job2 = prior_job(other)
    receipt2 = prep.load_reuse_source(job2)
    (job2 / "pip-cache/wheels/evil").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(prep.PreparationError, match="reuse_cache_entry_invalid"):
        prep.reuse_native_wheels(new_work(other), receipt2, dict(INPUTS))


def test_prepare_with_reuse_skips_build_and_detects_rebuild(tmp_path, monkeypatch):
    source = Path(prep.__file__).resolve().parent
    receipt = prep.load_reuse_source(prior_job(tmp_path))
    work = new_work(tmp_path)
    monkeypatch.setattr(prep, "provenance", lambda runner: INPUTS["toolchain"])
    real_native = prep.lock_subset(source / "requirements.lock.txt", prep.NATIVE)
    real_tools = prep.lock_subset(source.parent / ".github/requirements/bridge-ci.txt", prep.BUILD_TOOLS)
    receipt["lock_subset_sha256"] = {"build-tools": sha(real_tools.encode()), "native": sha(real_native.encode())}
    # Whole-file digests from an older lock (a pure-package bump): evidence only (#2524).
    receipt["lock_sha256"] = {"build-tools": "0" * 64, "native": "1" * 64}
    runner = prep.Runner(work, {}, 30)
    calls = []
    monkeypatch.setattr(runner, "run", lambda name, argv: calls.append(name))
    report = {"android_api": 24, "linker_threads": 1,
              "scenarios": {"fresh_install": "not_run", "reinstall": "not_run"}}
    prep.prepare(runner, source, report, True, reuse=receipt)
    assert not {"builder-venv", "build-tools", "native-wheels"} & set(calls)
    assert "fresh-install" in calls and "force-reinstall" in calls
    assert runner.stages[-1]["id"] == "native-wheels-reuse" and runner.stages[-1]["status"] == "pass"
    assert report["wheels"] == receipt["wheels"]
    assert report["scenarios"] == {"fresh_install": "pass", "reinstall": "pass"}
    assert report["lock_subset_sha256"] == receipt["lock_subset_sha256"]
    assert report["lock_sha256"] != receipt["lock_sha256"]
    assert sha((work / "native.lock.txt").read_bytes()) == report["lock_subset_sha256"]["native"]
    assert sha((work / "build-tools.lock.txt").read_bytes()) == report["lock_subset_sha256"]["build-tools"]

    # A bootstrap that ignored the seeded cache would add a freshly built wheel.
    work2 = tmp_path / "new2"
    work2.mkdir(mode=0o700)
    for name in ("wheelhouse", "pip-cache"):
        (work2 / name).mkdir(mode=0o700)
    runner2 = prep.Runner(work2, {}, 30)

    def run(name, argv):
        if name == "fresh-install":
            rebuilt = work2 / "pip-cache/wheels/zz/key"
            rebuilt.mkdir(parents=True)
            (rebuilt / next(iter(WHEELS))).write_bytes(b"rebuilt")
    monkeypatch.setattr(runner2, "run", run)
    report2 = {"android_api": 24, "linker_threads": 1, "scenarios": {"fresh_install": "not_run"}}
    with pytest.raises(prep.PreparationError, match="reused_wheels_not_used"):
        prep.prepare(runner2, source, report2, False, reuse=receipt)


def test_invalid_reuse_source_claims_no_workspace(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(prep, "android_build_api", lambda: 24)
    monkeypatch.delenv("ANDROID_API_LEVEL", raising=False)
    tmp_path.chmod(0o700)
    target = tmp_path / "run"
    assert prep.main(["--work-dir", str(target), "--reuse-wheels-from", str(tmp_path / "missing")]) == 1
    assert not target.exists()
    assert json.loads(capsys.readouterr().out)["reason"] == "preflight_or_io_error"


# --- #2524: reuse keys off the native/build-tool lock subsets ---------------

def full_lock(native_hash="a", pure_version="1"):
    """A canonical-style lock: every native package plus one pure package."""
    text = "".join(pin(name) for name in prep.NATIVE)
    text = text.replace("pydantic-core==1 \\\n    --hash=sha256:" + "a" * 64,
                        "pydantic-core==1 \\\n    --hash=sha256:" + native_hash * 64)
    return "# pip-compile header\n" + text + pin("certifi", pure_version)


def subset_digests(native_lock: Path, tools_lock: Path) -> dict:
    return {"native": sha(prep.lock_subset(native_lock, prep.NATIVE).encode()),
            "build-tools": sha(prep.lock_subset(tools_lock, prep.BUILD_TOOLS).encode())}


def test_pure_package_bump_keeps_subsets_and_reuse(tmp_path):
    tools = tmp_path / "bridge-ci.txt"
    tools.write_text("".join(pin(n) for n in prep.BUILD_TOOLS) + pin("pytest"))
    old, new = tmp_path / "old.lock", tmp_path / "new.lock"
    old.write_text(full_lock(pure_version="1"))
    new.write_text(full_lock(pure_version="2"))  # e.g. a certifi bump
    assert sha(old.read_bytes()) != sha(new.read_bytes())
    assert subset_digests(old, tools) == subset_digests(new, tools)
    job = prior_job(tmp_path, lock_subset_sha256=subset_digests(old, tools),
                    lock_sha256={"native": sha(old.read_bytes()), "build-tools": sha(tools.read_bytes())})
    receipt = prep.load_reuse_source(job)
    report = {**INPUTS, "lock_subset_sha256": subset_digests(new, tools),
              "lock_sha256": {"native": sha(new.read_bytes()), "build-tools": sha(tools.read_bytes())}}
    prep.reuse_native_wheels(new_work(tmp_path), receipt, report)
    assert report["native_wheels"]["mode"] == "reused"


@pytest.mark.parametrize("change", ["native_hash", "native_pin", "build_tool"])
def test_native_or_build_tool_change_refuses_reuse(tmp_path, change):
    tools = tmp_path / "bridge-ci.txt"
    tools.write_text("".join(pin(n) for n in prep.BUILD_TOOLS))
    old = tmp_path / "old.lock"
    old.write_text(full_lock())
    new_lock, new_tools = tmp_path / "new.lock", tmp_path / "new-ci.txt"
    new_lock.write_text({"native_hash": full_lock(native_hash="b"),
                         "native_pin": full_lock().replace("jiter==1 ", "jiter==2 ")}.get(change, full_lock()))
    new_tools.write_text(tools.read_text().replace("cffi==1 ", "cffi==2 ") if change == "build_tool"
                         else tools.read_text())
    job = prior_job(tmp_path, lock_subset_sha256=subset_digests(old, tools))
    receipt = prep.load_reuse_source(job)
    work = new_work(tmp_path)
    report = {**INPUTS, "lock_subset_sha256": subset_digests(new_lock, new_tools)}
    with pytest.raises(prep.PreparationError, match="reuse_lock_subset_sha256_mismatch"):
        prep.reuse_native_wheels(work, receipt, report)
    assert not (work / "pip-cache/wheels").exists()


def test_pre_2524_receipt_uses_prior_job_subset_files(tmp_path):
    job = prior_job(tmp_path, lock_subset_sha256=DROP)
    receipt = prep.load_reuse_source(job)
    assert "lock_subset_sha256" not in receipt
    assert prep.prior_lock_subset_sha256(receipt) == INPUTS["lock_subset_sha256"]
    report = dict(INPUTS)
    prep.reuse_native_wheels(new_work(tmp_path), receipt, report)
    assert report["native_wheels"]["mode"] == "reused"


def test_pre_2524_receipt_with_different_subset_file_is_a_mismatch(tmp_path):
    job = prior_job(tmp_path, lock_subset_sha256=DROP)
    (job / "native.lock.txt").unlink()
    prep.private_write(job / "native.lock.txt", NATIVE_SUBSET.replace("jiter==1", "jiter==0"))
    receipt = prep.load_reuse_source(job)
    with pytest.raises(prep.PreparationError, match="reuse_lock_subset_sha256_mismatch"):
        prep.reuse_native_wheels(new_work(tmp_path), receipt, dict(INPUTS))


@pytest.mark.parametrize("damage", ["missing", "symlink", "directory", "group_readable", "oversize"])
@pytest.mark.parametrize("key", ["native", "build-tools"])
def test_pre_2524_receipt_without_usable_subset_file_fails_closed(tmp_path, damage, key):
    job = prior_job(tmp_path, lock_subset_sha256=DROP)
    path = job / f"{key}.lock.txt"
    original = path.read_text()
    path.unlink()
    if damage == "symlink":
        target = tmp_path / "elsewhere.txt"
        prep.private_write(target, original)
        path.symlink_to(target)
    elif damage == "directory":
        path.mkdir(mode=0o700)
    elif damage == "group_readable":
        path.write_text(original)
        path.chmod(0o640)
    elif damage == "oversize":
        prep.private_write(path, original + "#" * prep.locks.MAX_LOCK_BYTES)
    receipt = prep.load_reuse_source(job)
    work = new_work(tmp_path)
    with pytest.raises(prep.PreparationError, match="reuse_lock_subset_unavailable"):
        prep.reuse_native_wheels(work, receipt, dict(INPUTS))
    assert not (work / "pip-cache/wheels").exists()


@pytest.mark.parametrize("value", [
    {"native": "a" * 64}, {"native": "a" * 64, "build-tools": "short"}, "a" * 64, [],
    {"native": "a" * 64, "build-tools": "b" * 64, "extra": "c" * 64},
])
def test_malformed_recorded_subset_digests_fail_closed(tmp_path, value):
    receipt = prep.load_reuse_source(prior_job(tmp_path, lock_subset_sha256=value))
    with pytest.raises(prep.PreparationError, match="reuse_lock_subset_unavailable"):
        prep.reuse_native_wheels(new_work(tmp_path), receipt, dict(INPUTS))


def test_lock_sha256_is_evidence_not_a_reuse_key():
    assert "lock_sha256" not in prep.REUSE_MATCH_FIELDS
    assert "lock_subset_sha256" in prep.REUSE_MATCH_FIELDS
    assert prep.LOCK_SUBSET_KEYS == ("build-tools", "native")


def _git(repo, *args):
    import subprocess
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, env=env,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def lock_repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "bridge").mkdir(parents=True)
    (repo / ".github/requirements").mkdir(parents=True)
    _git(tmp_path, "init", "-q", str(repo))

    def commit(lock, tools="".join(pin(n) for n in prep.BUILD_TOOLS)):
        (repo / "bridge/requirements.lock.txt").write_text(lock)
        (repo / ".github/requirements/bridge-ci.txt").write_text(tools)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "c", "--allow-empty")
        return _git(repo, "rev-parse", "HEAD")
    return repo, commit


def test_compare_git_equal_different_and_undecided(lock_repo, capsys):
    from telegram_bot import termux_lock_subset as locks
    repo, commit = lock_repo
    base = commit(full_lock())
    pure = commit(full_lock(pure_version="2"))
    native = commit(full_lock(native_hash="b"))
    tools = commit(full_lock(), "".join(pin(n) for n in prep.BUILD_TOOLS).replace("cffi==1", "cffi==3"))
    assert locks.main(["--compare-git", str(repo), base, pure]) == 0
    assert capsys.readouterr().out == "equal\n"
    assert locks.main(["--compare-git", str(repo), base, native]) == 1
    assert capsys.readouterr().out == "different\n"
    assert locks.main(["--compare-git", str(repo), base, tools]) == 1
    assert capsys.readouterr().out == "different\n"
    broken = commit("not-a-lock\n")
    assert locks.main(["--compare-git", str(repo), base, broken]) == 2
    assert capsys.readouterr().out == "undecided:unsupported_lock_syntax\n"
    assert locks.main(["--compare-git", str(repo), base, "HEAD"]) == 2
    assert capsys.readouterr().out == "undecided:invalid_rev\n"
    assert locks.main(["--compare-git", str(repo), base, "f" * 40]) == 2
    assert capsys.readouterr().out == "undecided:lock_unreadable_at_rev\n"
    assert locks.main(["--compare-git", str(repo), base]) == 2
    assert capsys.readouterr().out == "undecided:usage\n"


def test_compare_git_matches_the_job_subset_digests(lock_repo, tmp_path):
    """The prefilter hashes exactly what prepare() writes and records."""
    from telegram_bot import termux_lock_subset as locks
    repo, commit = lock_repo
    rev = commit(full_lock())
    assert locks.git_subset_sha256(str(repo), rev) == subset_digests(
        repo / "bridge/requirements.lock.txt", repo / ".github/requirements/bridge-ci.txt")


def test_lock_subset_helper_runs_standalone_from_stdin(lock_repo):
    """The generation script pipes the target's helper into `python -I -B -`."""
    import subprocess
    repo, commit = lock_repo
    a, b = commit(full_lock()), commit(full_lock(pure_version="9"))
    helper = Path(prep.__file__).resolve().parent / "termux_lock_subset.py"
    result = subprocess.run([sys.executable, "-I", "-B", "-", "--compare-git", str(repo), a, b],
                            input=helper.read_text(), capture_output=True, text=True, cwd=repo)
    assert (result.returncode, result.stdout) == (0, "equal\n")


# --- #2175 B: optional frontend extras constrained to the core freeze -------

class FakeRunner:
    """Records stages; freeze output is scripted per call, other stages pass."""

    def __init__(self, work, freezes):
        self.work, self.freezes, self.calls, self.stages = work, list(freezes), [], []
        self.env, self.envs = {"BASE": "1"}, {}

    def run(self, name, argv):
        self.calls.append((name, argv))
        self.envs[name] = dict(self.env)
        log = self.work / f"{name}.log"
        log.write_text(self.freezes.pop(0) if name.startswith("extra-") and "-freeze" in name else "")
        return log


CORE = "aiohappyeyeballs==2.6.1\ncryptography==50.0.1\nh11==0.16.0\n"
WITH_MATRIX = CORE + "matrix-nio==0.25.2\npython-olm==3.2.16\naiohttp==3.14.4\n"


@pytest.fixture
def fake_olm(monkeypatch):
    def build(runner, pip):
        runner.olm_calls = getattr(runner, "olm_calls", 0) + 1
        return {"fixture": True}
    monkeypatch.setattr(prep, "build_termux_olm", build)


def test_extra_matrix_is_constrained_to_core_freeze_and_rechecked(tmp_path, fake_olm):
    source = Path(prep.__file__).resolve().parent
    runner = FakeRunner(tmp_path, [CORE, WITH_MATRIX])
    report = {}
    prep.install_extras(runner, source, "/runtime/python", ["matrix"], report)
    names = [name for name, _ in runner.calls]
    assert names[:6] == ["extra-matrix-freeze", "extra-matrix-install", "extra-matrix-freeze-after",
                         "extra-matrix-imports", "extra-matrix-entry-imports", "extra-matrix-pip-check"]
    assert dict(runner.calls)["extra-matrix-entry-imports"] == [
        "/runtime/python", "-I", "-B", "-c", prep.EXTRAS["matrix"]["entry_imports"]]
    assert "extras-readiness-all-native" in names  # core readiness repeated afterwards
    assert "extras-readiness-entry-import" in names
    install = dict(runner.calls)["extra-matrix-install"]
    constraints = tmp_path / "extra-matrix-constraints.txt"
    assert install[install.index("-c") + 1] == str(constraints)
    assert install[install.index("-r") + 1] == str(source / "requirements-matrix.txt")
    assert "--require-virtualenv" in install
    assert constraints.read_text().splitlines() == sorted(CORE.splitlines())
    assert constraints.stat().st_mode & 0o777 == 0o600
    assert "nio.crypto.ENCRYPTION_ENABLED" in dict(runner.calls)["extra-matrix-imports"][-1]
    result = report["extras"]["matrix"]
    assert result["status"] == "pass"
    assert result["added"] == {"aiohttp": "aiohttp==3.14.4", "matrix-nio": "matrix-nio==0.25.2",
                               "python-olm": "python-olm==3.2.16"}
    assert len(result["requirements_sha256"]) == 64
    assert result["olm"] == {"fixture": True}
    assert runner.olm_calls == 1


def test_extra_that_moves_a_core_pin_is_refused(tmp_path, fake_olm):
    source = Path(prep.__file__).resolve().parent
    moved = CORE.replace("h11==0.16.0", "h11==0.14.0") + "matrix-nio==0.25.2\n"
    runner = FakeRunner(tmp_path, [CORE, moved])
    report = {}
    with pytest.raises(prep.PreparationError, match="extra_matrix_changed_core"):
        prep.install_extras(runner, source, "/runtime/python", ["matrix"], report)
    assert report["extras"]["matrix"]["status"] == "in_progress"  # main() turns this into "fail"
    assert "extra-matrix-imports" not in [name for name, _ in runner.calls]


def test_extra_requirements_symlink_refused(tmp_path):
    source = tmp_path / "bridge"
    source.mkdir()
    (tmp_path / "real.txt").write_text("matrix-nio[e2e]==0.25.2\n")
    (source / "requirements-matrix.txt").symlink_to(tmp_path / "real.txt")
    with pytest.raises(prep.PreparationError, match="extra_matrix_requirements_invalid"):
        prep.install_extras(FakeRunner(tmp_path, []), source, "/runtime/python", ["matrix"], {})


def test_prepare_runs_extras_after_reinstall_and_main_marks_failure(tmp_path, monkeypatch, capsys):
    source = Path(prep.__file__).resolve().parent
    monkeypatch.setattr(prep, "provenance", lambda runner: {"fixture": True})
    (tmp_path / "wheelhouse").mkdir()
    order = []
    monkeypatch.setattr(prep, "install_extras",
                        lambda runner, src, runtime, extras, report: order.append(("extras", extras)))
    runner = prep.Runner(tmp_path, {}, 30)
    monkeypatch.setattr(runner, "run", lambda name, argv: order.append(name))
    report = {"scenarios": {"fresh_install": "not_run", "reinstall": "not_run"}}
    prep.prepare(runner, source, report, True, extras=["matrix"])
    assert order[-1] == ("extras", ["matrix"])
    assert order.index("reinstall-readiness-all-native") < len(order) - 1

    monkeypatch.setattr(prep, "android_build_api", lambda: 24)
    monkeypatch.delenv("ANDROID_API_LEVEL", raising=False)
    seen = {}

    def failing(runner, src, report, reinstall, **options):
        seen.update(options)
        report.setdefault("extras", {})["matrix"] = {"status": "in_progress"}
        raise prep.PreparationError("extra-matrix-install_fail")
    monkeypatch.setattr(prep, "prepare", failing)
    tmp_path.chmod(0o700)
    assert prep.main(["--work-dir", str(tmp_path / "job"), "--extra", "matrix", "--extra", "matrix"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert seen == {"extras": ["matrix"]}
    assert out["extras"]["matrix"]["status"] == "fail"
    assert out["reason"] == "extra-matrix-install_fail"


def test_unknown_extra_rejected_by_cli():
    with pytest.raises(SystemExit):
        prep.main(["--work-dir", "/nonexistent/x", "--extra", "voice"])


OLM_SCRIPT = """import os
import subprocess

from cffi import FFI

compile_args = ["-Ilibolm/include"]

""" + prep.OLM_BUNDLED_BUILD + """
ffibuilder.set_source(
    "_libolm",
    libraries=["olm"],
    library_dirs=[os.path.join("libolm", "build")],
    extra_compile_args=compile_args,
)
"""


def test_olm_build_script_points_at_system_libolm(tmp_path):
    patched = prep.patch_olm_build(OLM_SCRIPT, Path("/prefix"))
    assert 'compile_args = [\'-I/prefix/include\']' in patched
    assert "library_dirs=['/prefix/lib']" in patched
    assert "cmake" not in patched and '"make", "static"' not in patched
    assert 'libraries=["olm"]' in patched  # still links libolm, now the system one


@pytest.mark.parametrize("drop", ['compile_args = ["-Ilibolm/include"]', "cmake", 'os.path.join("libolm", "build")'])
def test_olm_build_script_drift_fails_closed(drop):
    text = OLM_SCRIPT.replace(drop, "changed", 1)
    with pytest.raises(prep.PreparationError, match="extra_matrix_olm_build_script_unexpected"):
        prep.patch_olm_build(text, Path("/prefix"))


def test_build_termux_olm_requires_system_libolm(tmp_path, monkeypatch):
    monkeypatch.setattr(prep.sys, "base_prefix", str(tmp_path / "noprefix"))
    with pytest.raises(prep.PreparationError, match="extra_matrix_system_libolm_missing"):
        prep.build_termux_olm(FakeRunner(tmp_path, []), ["pip"])


def test_build_termux_olm_pins_sdist_and_checks_build_script(tmp_path, monkeypatch):
    import io
    import tarfile
    prefix = tmp_path / "prefix"
    (prefix / "lib").mkdir(parents=True)
    (prefix / "include/olm").mkdir(parents=True)
    (prefix / "lib/libolm.so").write_bytes(b"lib")
    (prefix / "include/olm/olm.h").write_text("")
    monkeypatch.setattr(prep.sys, "base_prefix", str(prefix))
    work = tmp_path / "work"
    work.mkdir()

    class OlmRunner(FakeRunner):
        def run(self, name, argv):
            log = super().run(name, argv)
            if name == "extra-matrix-olm-download":
                data = OLM_SCRIPT.encode()
                with tarfile.open(argv[-2], "w:gz") as archive:
                    info = tarfile.TarInfo(prep.OLM_SDIST_DIR + "/olm_build.py")
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
                monkeypatch.setattr(prep, "OLM_SDIST_SHA256", prep._sha256(Path(argv[-2])))
            if name == "extra-matrix-olm-wheel":
                out = Path(argv[argv.index("-w") + 1])
                out.mkdir()
                (out / "python_olm-3.2.16-cp314-cp314-android_24_arm64_v8a.whl").write_bytes(b"whl")
            return log

    # The fixture script is not upstream's, so its hash must be refused ...
    runner = OlmRunner(work, [])
    with pytest.raises(prep.PreparationError, match="extra_matrix_olm_build_script_unexpected"):
        prep.build_termux_olm(runner, ["pip"])
    download = dict(runner.calls)["extra-matrix-olm-download"]
    assert download[:4] == ["pip", "-I", "-B", "-c"]
    assert download[-3] == prep.OLM_SDIST_URL and download[-3].endswith("/python-olm-3.2.16.tar.gz")
    assert "extra-matrix-olm-wheel" not in dict(runner.calls)

    # ... and accepted once it is the pinned script.
    import shutil
    shutil.rmtree(work / "extra-matrix-olm")
    monkeypatch.setattr(prep, "OLM_BUILD_SCRIPT_SHA256", prep.hashlib.sha256(OLM_SCRIPT.encode()).hexdigest())
    runner = OlmRunner(work, [])
    result = prep.build_termux_olm(runner, ["pip"])
    names = [name for name, _ in runner.calls]
    assert names == ["extra-matrix-olm-download", "extra-matrix-olm-wheel", "extra-matrix-olm-install"]
    assert "library_dirs=['" + str(prefix / "lib") + "']" in (work / "extra-matrix-olm/src" / prep.OLM_SDIST_DIR / "olm_build.py").read_text()
    assert dict(runner.calls)["extra-matrix-olm-install"][-1].endswith(".whl")
    assert result["wheel"].startswith("python_olm-3.2.16") and len(result["system_libolm_sha256"]) == 64


def test_olm_sdist_pin_and_fetch_hash_check(tmp_path):
    assert prep.OLM_SDIST_SHA256 == "a1c47fce2505b7a16841e17694cbed4ed484519646ede96ee9e89545a49643c9"
    src = tmp_path / "sdist"
    src.write_bytes(b"payload")
    import subprocess
    good = subprocess.run([sys.executable, "-I", "-c", prep.OLM_FETCH, src.as_uri(), str(tmp_path / "ok"),
                           prep.hashlib.sha256(b"payload").hexdigest()])
    assert good.returncode == 0 and (tmp_path / "ok").read_bytes() == b"payload"
    bad = subprocess.run([sys.executable, "-I", "-c", prep.OLM_FETCH, src.as_uri(), str(tmp_path / "bad"), "0" * 64],
                         capture_output=True)
    assert bad.returncode != 0 and not (tmp_path / "bad").exists()


# --- frontend entry-module import smoke (#2935 A) ------------------------------
SHIM = Path(prep.__file__).parents[1]  # the directory that holds the telegram_bot package


def test_verify_runtime_imports_core_entry_after_dependency_probes(tmp_path):
    runner = FakeRunner(tmp_path, [])
    prep.verify_runtime(runner, "/runtime/python", "fresh-readiness")
    names = [name for name, _ in runner.calls]
    assert names[-1] == "fresh-readiness-entry-import"
    assert names.index("fresh-readiness-all-native") < names.index("fresh-readiness-entry-import")
    assert runner.calls[-1][1] == ["/runtime/python", "-I", "-B", "-c", prep.CORE_ENTRY_IMPORTS]


def test_failing_entry_import_fails_preparation_closed(tmp_path, monkeypatch):
    # The #2917 shape: dependencies import fine, the bridge's own module raises
    # at import time. The real Runner must turn that into a PreparationError so
    # termux-prepare-generation leaves the serving pointer where it is.
    monkeypatch.setattr(prep, "CORE_ENTRY_IMPORTS",
                        "import zoneinfo; zoneinfo.ZoneInfo('No/Such_Zone_2935')")
    runner = prep.Runner(tmp_path, dict(os.environ), 30)
    original = runner.run
    monkeypatch.setattr(runner, "run", lambda name, argv:
                        original(name, argv) if name.endswith("-entry-import") else None)
    with pytest.raises(prep.PreparationError, match="fresh-readiness-entry-import_fail"):
        prep.verify_runtime(runner, sys.executable, "fresh-readiness")
    assert runner.stages[-1]["id"] == "fresh-readiness-entry-import"
    assert runner.stages[-1]["status"] == "fail"


def _import_in_child(statement, home):
    # Not -I: the checkout's package lives on the shim path, while an -I child
    # could resolve an unrelated installed copy of telegram_bot.
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "PYTHONPATH": str(SHIM)}
    return subprocess.run([sys.executable, "-B", "-c", statement], env=env, cwd=home,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)


def test_core_entry_import_resolves_without_settings_or_side_effects(tmp_path):
    result = _import_in_child(prep.CORE_ENTRY_IMPORTS, tmp_path)
    assert result.returncode == 0, result.stderr[-2000:]
    assert list(tmp_path.iterdir()) == []  # no config, state or log written by the import


def test_matrix_entry_imports_resolve_when_extra_installed(tmp_path):
    pytest.importorskip("nio")
    result = _import_in_child(prep.EXTRAS["matrix"]["entry_imports"], tmp_path)
    assert result.returncode == 0, result.stderr[-2000:]
    assert list(tmp_path.iterdir()) == []
