"""bridge_account resolver tests (#3219): the bridge process's user and HOME
from a fake /proc, the passwd and self fallbacks, ambiguity, the argv match,
and the CLI's fail-closed ``--field`` and exit codes.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from telegram_bot.core import bridge_account as ba

BRIDGE_ARGV = ["/opt/ccc-node/bridge/venv/bin/python", "-m", "telegram_bot", "--path"]


def _proc(root: Path, pid: int, uid: int, environ: dict[str, str] | None, argv: list[str]) -> None:
    entry = root / str(pid)
    entry.mkdir(parents=True)
    (entry / "status").write_text(f"Name:\tpython\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
    (entry / "cmdline").write_bytes(b"\0".join(part.encode() for part in argv) + b"\0")
    if environ is not None:
        (entry / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in environ.items()) + b"\0")


@pytest.fixture(autouse=True)
def _no_passwd(monkeypatch):
    monkeypatch.setattr(ba, "_getpwuid", lambda uid: None)


def test_is_bridge_argv_matches_tokens_not_strings() -> None:
    assert ba.is_bridge_argv(BRIDGE_ARGV + ["/root"])
    assert ba.is_bridge_argv(["python3", "-X", "dev", "-m", "telegram_bot"])
    assert not ba.is_bridge_argv(["bash", "-c", "python -m telegram_bot"])
    assert not ba.is_bridge_argv(["-m", "telegram_bot"])
    assert not ba.is_bridge_argv(["python3", "-m", "telegram_bot_other"])


def test_resolve_account_prefers_environ_home_and_keeps_only_allowlisted_vars(tmp_path: Path) -> None:
    _proc(tmp_path, 9, 61234, {"HOME": "/home/u", "USER": "u", "CCC_FRONTENDS": "hande", "TOKEN": "x"}, BRIDGE_ARGV)
    account = ba.resolve_account(9, proc_root=tmp_path)
    assert account == {
        "pid": 9,
        "uid": 61234,
        "user": "u",
        "home": "/home/u",
        "source": "process",
        "frontends": "hande",
    }


def test_resolve_account_passwd_fallback_and_unusable_values(tmp_path: Path, monkeypatch) -> None:
    _proc(tmp_path, 9, 61234, {"HOME": "relative/home"}, BRIDGE_ARGV)
    assert ba.resolve_account(9, proc_root=tmp_path) is None  # no passwd entry either
    monkeypatch.setattr(ba, "_getpwuid", lambda uid: SimpleNamespace(pw_name="u", pw_dir="/home/u"))
    account = ba.resolve_account(9, proc_root=tmp_path)
    assert account is not None and (account["home"], account["source"]) == ("/home/u", "passwd")
    # A user name that cannot be printed as one key=value line becomes the uid.
    monkeypatch.setattr(ba, "_getpwuid", lambda uid: SimpleNamespace(pw_name="a b", pw_dir="/home/u"))
    account = ba.resolve_account(9, proc_root=tmp_path)
    assert account is not None and account["user"] == "61234"
    for bad in (None, 0, -1, True, "9"):
        assert ba.resolve_account(bad, proc_root=tmp_path) is None
    assert ba.resolve_account(404, proc_root=tmp_path) is None


def test_resolve_account_rejects_a_status_without_uid(tmp_path: Path) -> None:
    (tmp_path / "9").mkdir()
    (tmp_path / "9" / "status").write_text("Name:\tpython\nUid:\tx\n")
    assert ba.resolve_account(9, proc_root=tmp_path) is None


def test_resolve_outcomes(tmp_path: Path) -> None:
    none = tmp_path / "none"
    none.mkdir()
    account, code = ba.resolve(proc_root=none, env={"HOME": "/self/home"})
    assert (code, account["source"], account["home"]) == (ba.EXIT_SELF, "self", "/self/home")

    one = tmp_path / "one"
    _proc(one, 5, 61234, {"HOME": "/home/u"}, BRIDGE_ARGV)
    _proc(one, 6, 61234, {"HOME": "/home/u"}, BRIDGE_ARGV)
    account, code = ba.resolve(proc_root=one, env={})
    assert (code, account["home"], account["pids"]) == (ba.EXIT_RESOLVED, "/home/u", [5, 6])

    two = tmp_path / "two"
    _proc(two, 5, 0, {"HOME": "/root"}, BRIDGE_ARGV)
    _proc(two, 6, 61234, {"HOME": "/home/u"}, BRIDGE_ARGV)
    account, code = ba.resolve(proc_root=two, env={})
    assert code == ba.EXIT_AMBIGUOUS and account["source"] == "ambiguous"

    # One bridge we cannot read next to one we can: no single safe answer.
    partial = tmp_path / "partial"
    _proc(partial, 5, 61234, {"HOME": "/home/u"}, BRIDGE_ARGV)
    (partial / "6").mkdir()
    (partial / "6" / "cmdline").write_bytes(b"\0".join(part.encode() for part in BRIDGE_ARGV) + b"\0")
    _, code = ba.resolve(proc_root=partial, env={})
    assert code == ba.EXIT_AMBIGUOUS

    # The seam env var is honored when no proc_root is passed.
    _, code = ba.resolve(env={ba.PROC_ROOT_ENV: str(one)})
    assert code == ba.EXIT_RESOLVED


def test_cli_outputs_and_exit_codes(tmp_path: Path, monkeypatch, capsys) -> None:
    proc = tmp_path / "proc"
    _proc(proc, 5, 61234, {"HOME": "/home/u", "USER": "u", "TOKEN": "must-not-leak"}, BRIDGE_ARGV)
    monkeypatch.setenv(ba.PROC_ROOT_ENV, str(proc))

    assert ba.main([]) == 0
    out = capsys.readouterr().out
    assert out.splitlines() == ["user=u", "uid=61234", "home=/home/u", "source=process", "pid=5"]

    assert ba.main(["--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"user": "u", "uid": 61234, "home": "/home/u", "source": "process", "pid": 5, "exit": 0}

    assert ba.main(["--field", "home"]) == 0
    assert capsys.readouterr().out == "/home/u\n"
    assert "must-not-leak" not in out

    assert ba.main(["--field", "nope"]) == 1  # usage error, never the self-fallback code
    capsys.readouterr()


def test_cli_self_and_ambiguous_fail_closed(tmp_path: Path, monkeypatch, capsys) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv(ba.PROC_ROOT_ENV, str(empty))
    monkeypatch.setenv("HOME", "/self/home")
    assert ba.main(["--field", "home"]) == ba.EXIT_SELF
    assert capsys.readouterr().out == ""
    assert ba.main(["--field", "home", "--allow-self"]) == ba.EXIT_SELF
    assert capsys.readouterr().out == "/self/home\n"
    assert ba.main([]) == ba.EXIT_SELF
    assert "source=self" in capsys.readouterr().out

    two = tmp_path / "two"
    _proc(two, 5, 0, {"HOME": "/root"}, BRIDGE_ARGV)
    _proc(two, 6, 61234, {"HOME": "/home/u"}, BRIDGE_ARGV)
    monkeypatch.setenv(ba.PROC_ROOT_ENV, str(two))
    assert ba.main(["--field", "home"]) == ba.EXIT_AMBIGUOUS
    assert capsys.readouterr().out == ""
    assert ba.main([]) == ba.EXIT_AMBIGUOUS
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "source=ambiguous" and lines[-1] == "pids=5,6"
    assert ba.main(["--json"]) == ba.EXIT_AMBIGUOUS
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit"] == ba.EXIT_AMBIGUOUS and len(payload["candidates"]) == 2


def test_find_bridge_pids_skips_own_pid_and_unreadable_entries(tmp_path: Path) -> None:
    _proc(tmp_path, os.getpid(), 0, {"HOME": "/root"}, BRIDGE_ARGV)
    _proc(tmp_path, 7, 0, {"HOME": "/root"}, BRIDGE_ARGV)
    (tmp_path / "self").mkdir()
    (tmp_path / "8").mkdir()  # no cmdline (exited / hidden)
    assert ba.find_bridge_pids(tmp_path) == [7]
    assert ba.find_bridge_pids(tmp_path / "missing") == []
