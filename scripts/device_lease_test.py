"""Tests for scripts/device_lease.py (#2927)."""
import importlib.util
import json
import os
import shlex
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("device_lease", os.path.join(HERE, "device_lease.py"))
dl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dl)

T0 = 1_800_000_000


def st(tmp_path):
    return str(tmp_path / "d" / "device-lease.json")


def test_acquire_free_then_busy_for_other_node(tmp_path):
    rc, out = dl.apply("acquire", st(tmp_path), node="node-a", session="s1", purpose="Play 출시", now=T0)
    assert rc == 0 and out["lease"]["node"] == "node-a" and out["lease"]["expires_at_unix"] == T0 + 900
    rc, out = dl.apply("acquire", st(tmp_path), node="node-b", session="g1", purpose="랜딩 확인", now=T0 + 60)
    assert rc == dl.EXIT_BUSY and out["lease"]["node"] == "node-a" and out["lease"]["purpose"] == "Play 출시"


def test_same_holder_reacquire_renews_and_keeps_acquired_at(tmp_path):
    dl.apply("acquire", st(tmp_path), node="node-a", session="s1", purpose="a", now=T0)
    rc, out = dl.apply("acquire", st(tmp_path), node="node-a", session="s1", purpose="a", now=T0 + 300)
    assert rc == 0 and out["renewed"] is True
    assert out["lease"]["acquired_at"] == dl._iso(T0) and out["lease"]["expires_at_unix"] == T0 + 1200


def test_same_node_other_session_is_busy(tmp_path):
    dl.apply("acquire", st(tmp_path), node="node-a", session="s1", purpose="a", now=T0)
    rc, _ = dl.apply("acquire", st(tmp_path), node="node-a", session="s2", purpose="b", now=T0 + 1)
    assert rc == dl.EXIT_BUSY


def test_expired_lease_is_free(tmp_path):
    dl.apply("acquire", st(tmp_path), node="node-a", session="s1", purpose="a", ttl=60, now=T0)
    rc, out = dl.apply("status", st(tmp_path), node="x", session="y", now=T0 + 61)
    assert rc == 0 and out["held"] is False and out["expired"]["node"] == "node-a"
    rc, out = dl.apply("acquire", st(tmp_path), node="node-b", session="g1", purpose="b", now=T0 + 61)
    assert rc == 0 and out["lease"]["node"] == "node-b"


def test_release_only_by_holder(tmp_path):
    dl.apply("acquire", st(tmp_path), node="node-a", session="s1", purpose="a", now=T0)
    rc, _ = dl.apply("release", st(tmp_path), node="node-b", session="g1", now=T0 + 1)
    assert rc == dl.EXIT_NOT_HOLDER and os.path.exists(st(tmp_path))
    rc, out = dl.apply("release", st(tmp_path), node="node-a", session="s1", now=T0 + 2)
    assert rc == 0 and out["released"] is True and not os.path.exists(st(tmp_path))
    rc, out = dl.apply("release", st(tmp_path), node="node-a", session="s1", now=T0 + 3)
    assert rc == 0 and out["released"] is False


def test_renew_requires_holder(tmp_path):
    rc, _ = dl.apply("renew", st(tmp_path), node="node-a", session="s1", now=T0)
    assert rc == dl.EXIT_NOT_HOLDER
    dl.apply("acquire", st(tmp_path), node="node-a", session="s1", purpose="a", now=T0)
    rc, out = dl.apply("renew", st(tmp_path), node="node-a", session="s1", ttl=1800, now=T0 + 600)
    assert rc == 0 and out["lease"]["expires_at_unix"] == T0 + 2400


def test_corrupt_file_fails_closed(tmp_path):
    p = st(tmp_path)
    os.makedirs(os.path.dirname(p))
    with open(p, "w") as fh:
        fh.write("{not json")
    rc, out = dl.apply("acquire", p, node="node-a", session="s1", purpose="a", now=T0)
    assert rc == dl.EXIT_ERROR and "unreadable" in out["error"]
    with open(p) as fh:
        assert fh.read() == "{not json"


def test_lease_file_mode_is_private(tmp_path):
    dl.apply("acquire", st(tmp_path), node="node-a", session="s1", purpose="a", now=T0)
    assert os.stat(st(tmp_path)).st_mode & 0o077 == 0


@pytest.mark.parametrize("text,secs", [("900", 900), ("90s", 90), ("15m", 900), ("2h", 7200)])
def test_parse_ttl_ok(text, secs):
    assert dl.parse_ttl(text) == secs


@pytest.mark.parametrize("text", ["", "10", "3h", "15 min", "-5m"])
def test_parse_ttl_rejects(text):
    with pytest.raises(ValueError):
        dl.parse_ttl(text)


def _cli(tmp_path, *args, env=None):
    e = {**os.environ, "CCC_NODE": "node-a", "CCC_LEASE_SESSION": "cli-1", **(env or {})}
    return subprocess.run([sys.executable, os.path.join(HERE, "device_lease.py"), "--local",
                           "--state-file", st(tmp_path), *args], capture_output=True, text=True, env=e)


def test_cli_roundtrip_and_busy_exit(tmp_path):
    p = _cli(tmp_path, "acquire", "--purpose", "Play 출시 확인")
    assert p.returncode == 0 and json.loads(p.stdout)["lease"]["purpose"] == "Play 출시 확인"
    p = _cli(tmp_path, "acquire", "--purpose", "x", env={"CCC_NODE": "node-b", "CCC_LEASE_SESSION": "g"})
    assert p.returncode == 3 and json.loads(p.stdout)["lease"]["node"] == "node-a"
    assert _cli(tmp_path, "release").returncode == 0


def test_cli_acquire_needs_purpose(tmp_path):
    assert _cli(tmp_path, "acquire").returncode == 2


def test_remote_command_quotes_every_word(tmp_path, monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        seen["input"] = kw["input"]
        return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}\n', stderr="")

    monkeypatch.setattr(dl.subprocess, "run", fake_run)
    monkeypatch.setenv("CCC_NODE", "node-a")
    monkeypatch.setenv("CCC_LEASE_SESSION", "sess 1")
    rc = dl.main(["--target", "phone-a", "acquire", "--purpose", "Play 출시; rm -rf ~"])
    assert rc == 0 and seen["cmd"][:5] == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20"]
    assert seen["cmd"][5] == "phone-a"
    words = shlex.split(seen["cmd"][6])
    assert words[:3] == ["python3", "-", "--local"]
    assert words[words.index("--purpose") + 1] == "Play 출시; rm -rf ~"
    assert words[words.index("--session") + 1] == "sess 1" and words[-1] == "acquire"
    assert "def apply(" in seen["input"]


def test_remote_unexpected_exit_is_error(monkeypatch):
    monkeypatch.setattr(dl.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 255, "", "ssh: no route"))
    assert dl.main(["--target", "phone-a", "status"]) == dl.EXIT_ERROR


# ------------------------------------------------------------------ run / screen
# community-scanner#19: a lease released with an app still in front makes the
# phone read "in use"; `run` must give the screen back.

H, C = "com.example.launcher", "com.android.chrome"


def scr(awake, focus):
    return {"awake": awake, "focus": focus, "home": H}


def test_parse_screen():
    got = dl.parse_screen("mWakefulness=Awake\n", "  mCurrentFocus=Window{1a2b u0 com.android.chrome/org.Main}\n",
                          "priority=0\ncom.example.launcher/.Launcher\n")
    assert got == {"awake": True, "focus": C, "home": H}
    assert dl.parse_screen("mWakefulness=Asleep", "", "")["awake"] is False


@pytest.mark.parametrize("start,now,own,steps", [
    (scr(True, H), scr(True, C), (C,), ["home"]),                         # started on home: back home
    (scr(False, ""), scr(True, "NotificationShade"), (C,), ["home", "sleep"]),  # started asleep
    (scr(True, H), scr(True, "com.example.mail"), (C,), []),              # a person opened another app
    (scr(True, H), scr(True, "com.example.mail"), (), ["home"]),          # no own apps declared: ours
    (scr(True, "com.example.mail"), scr(True, C), (C,), []),              # started elsewhere: not ours to undo
    (scr(True, H), scr(True, H), (C,), ["home"]),                         # already home: harmless intent
])
def test_restore_steps(start, now, own, steps):
    assert dl.restore_steps(start, now, own) == steps


FAKE_ADB = r'''
import json, sys
state_path, log_path = sys.argv[1], sys.argv[2]
args = sys.argv[3:]
st = json.load(open(state_path))
open(log_path, "a").write(" ".join(args) + "\n")
if args[:1] == ["disconnect"]:
    print("disconnected " + args[1])
    sys.exit(0)
if args == ["devices"]:
    print("List of devices attached")
    for serial in st.get("devices", ["127.0.0.1:5555"]):
        print(serial + "\tdevice")
    sys.exit(0)
if st.get("broken"):
    sys.exit(1)
sh = args[args.index("shell") + 1:]
if sh[:2] == ["dumpsys", "power"]:
    print("mWakefulness=" + ("Awake" if st["awake"] else "Asleep"))
elif sh[:2] == ["dumpsys", "window"]:
    print("  mCurrentFocus=Window{1a2b u0 %s/x.Main}" % st["focus"] if st["focus"] else "")
elif sh[:2] == ["cmd", "package"]:
    print("com.example.launcher/.Launcher")
elif sh[:2] == ["am", "start"] and "android.intent.category.HOME" in sh:
    st["focus"] = "com.example.launcher"
elif sh == ["input", "keyevent", "KEYCODE_SLEEP"]:
    st["awake"] = False
json.dump(st, open(state_path, "w"))
'''


@pytest.fixture
def phone(tmp_path, monkeypatch):
    fake = tmp_path / "fake_adb.py"
    fake.write_text(FAKE_ADB)
    state, log = tmp_path / "phone.json", tmp_path / "adb.log"
    state.write_text(json.dumps({"awake": True, "focus": H}))
    monkeypatch.setenv("CCC_DEVICE_ADB", f"{shlex.quote(sys.executable)} {shlex.quote(str(fake))} {state} {log}")
    monkeypatch.setenv("CCC_DEVICE_ADB_SERIAL", "")
    monkeypatch.delenv("CCC_DEVICE_ADB_LOCAL_SERIAL", raising=False)
    monkeypatch.setattr(dl, "_LISTED", {})
    return state, log


def run_cli(tmp_path, capsys, *extra, command):
    rc = dl.main(["--local", "--state-file", st(tmp_path), "--node", "node-a", "--session", "s1",
                  *extra, "run", "--purpose", "X 글 읽기", "--", *command])
    return rc, capsys.readouterr()


def test_run_gives_the_screen_back_and_releases(tmp_path, capsys, phone):
    state, log = phone
    to_chrome = f"import json; p={str(state)!r}; s=json.load(open(p)); s['focus']={C!r}; json.dump(s, open(p,'w'))"
    rc, cap = run_cli(tmp_path, capsys, "--own-app", C, command=[sys.executable, "-c", to_chrome + "; raise SystemExit(7)"])
    assert rc == 7, "the command's exit code"
    assert json.loads(state.read_text())["focus"] == H, "back on the launcher"
    assert "android.intent.category.HOME" in log.read_text()
    assert '"released": true' in cap.err
    assert dl.apply("status", st(tmp_path), node="x", session="y")[1]["held"] is False


def test_run_leaves_a_person_alone(tmp_path, capsys, phone):
    state, log = phone
    to_mail = f"import json; p={str(state)!r}; s=json.load(open(p)); s['focus']='com.example.mail'; json.dump(s, open(p,'w'))"
    rc, cap = run_cli(tmp_path, capsys, "--own-app", C, command=[sys.executable, "-c", to_mail])
    assert rc == 0 and json.loads(state.read_text())["focus"] == "com.example.mail"
    assert '"steps": []' in cap.err


def test_run_busy_never_runs_the_command(tmp_path, capsys, phone):
    marker = tmp_path / "ran"
    dl.apply("acquire", st(tmp_path), node="node-b", session="g1", purpose="Play 출시")
    rc, cap = run_cli(tmp_path, capsys, command=[sys.executable, "-c", f"open({str(marker)!r}, 'w')"])
    assert rc == dl.EXIT_BUSY and not marker.exists()
    assert dl.apply("status", st(tmp_path), node="x", session="y")[1]["lease"]["node"] == "node-b"


def test_run_without_a_screen_snapshot_still_releases(tmp_path, capsys, phone):
    state, _ = phone
    state.write_text(json.dumps({"broken": True}))
    rc, cap = run_cli(tmp_path, capsys, command=[sys.executable, "-c", "pass"])
    assert rc == 0 and "no starting screen recorded" in cap.err and '"released": true' in cap.err


def test_run_needs_a_command_and_other_ops_take_none(tmp_path, capsys):
    assert dl.main(["--local", "--state-file", st(tmp_path), "run", "--purpose", "p"]) == dl.EXIT_USAGE
    assert dl.main(["--local", "--state-file", st(tmp_path), "status", "--", "true"]) == dl.EXIT_USAGE
    assert dl.main(["--local", "--state-file", st(tmp_path), "run", "--", "true"]) == dl.EXIT_USAGE  # no --purpose


def test_parse_adb_devices_keeps_only_ready_rows():
    text = ("* daemon started successfully\nList of devices attached\n"
            "a:5555\tdevice product:p\nb:5555\toffline\nc\tunauthorized\n")
    assert dl.parse_adb_devices(text) == ["a:5555"]


def _two_devices(state, extra=()):
    st_ = json.loads(state.read_text())
    st_["devices"] = ["100.94.0.9:5555", *extra]
    state.write_text(json.dumps(st_))


def test_screen_single_device_keeps_bare_adb(phone):
    state, log = phone
    rc, out = dl.screen_op("screen", "")
    assert rc == dl.EXIT_OK and out["ok"]
    calls = log.read_text().splitlines()
    assert calls[0] == "devices" and all(not c.startswith("-s") for c in calls)


def test_screen_several_devices_use_local_self_loop_listed_once(phone):
    state, log = phone
    _two_devices(state, ["127.0.0.1:5555"])
    rc, out = dl.screen_op("screen", "")
    assert rc == dl.EXIT_OK and out["ok"]
    calls = log.read_text().splitlines()
    assert calls.count("devices") == 1
    assert [c for c in calls if c != "devices"] and all(
        c.startswith("-s 127.0.0.1:5555 shell ") for c in calls if c != "devices")


def test_screen_several_devices_without_self_loop_fail_named(phone):
    state, log = phone
    _two_devices(state, ["emulator-5554"])
    rc, out = dl.screen_op("screen", "")
    assert rc == dl.EXIT_ERROR and not out["ok"]
    assert "100.94.0.9:5555" in out["error"] and "--adb-serial" in out["error"]


def test_screen_explicit_serial_skips_listing(phone):
    state, log = phone
    _two_devices(state, ["127.0.0.1:5555"])
    rc, _ = dl.screen_op("screen", "100.94.0.9:5555")
    assert rc == dl.EXIT_OK
    calls = log.read_text().splitlines()
    assert "devices" not in calls and all(c.startswith("-s 100.94.0.9:5555 ") for c in calls)


# ------------------------------------------------------- direct TCP link (#3183)
# A direct `adb connect <phone>:5555` left behind is reconnected by the
# controller's adb server after every drop, and each drop leaves a half-open
# socket on the phone's adbd. `run` drops such a link when it ends.

TCP = "100.94.0.9:5555"


@pytest.mark.parametrize("serial,remote", [
    (TCP, True),
    ("100.94.0.9:37123", True),            # wireless-debugging port
    ("phone-a:5555", True),                # ssh alias / MagicDNS name
    ("[fd7a:115c::5]:5555", True),
    ("127.0.0.1:5555", False),
    ("127.0.0.2:5555", False),
    ("localhost:5555", False),
    ("[::1]:5555", False),
    ("0.0.0.0:5555", False),
    ("emulator-5554", False),
    ("R5CT1234ABC", False),                # USB
    ("adb-R5CT1234ABC-x._adb-tls-connect._tcp", False),  # mDNS
    ("", False),
    (None, False),
])
def test_remote_tcp_serial(serial, remote):
    assert dl.remote_tcp_serial(serial) is remote


def _disconnects(log):
    if not log.exists():  # no adb call at all
        return []
    return [c for c in log.read_text().splitlines() if c.startswith("disconnect")]


def test_run_remote_tcp_serial_disconnects_after_success(tmp_path, capsys, phone):
    _, log = phone
    rc, cap = run_cli(tmp_path, capsys, "--adb-serial", TCP, command=[sys.executable, "-c", "pass"])
    assert rc == 0
    assert _disconnects(log) == [f"disconnect {TCP}"]
    assert log.read_text().splitlines()[-1] == f"disconnect {TCP}", "the last adb call"
    assert cap.err.index('"released": true') < cap.err.index('"op": "disconnect"'), "release first"
    assert dl.apply("status", st(tmp_path), node="x", session="y")[1]["held"] is False


def test_run_remote_tcp_serial_disconnects_after_failure(tmp_path, capsys, phone):
    _, log = phone
    rc, _ = run_cli(tmp_path, capsys, "--adb-serial", TCP, command=[sys.executable, "-c", "raise SystemExit(7)"])
    assert rc == 7 and _disconnects(log) == [f"disconnect {TCP}"]


def test_run_remote_tcp_serial_disconnects_when_the_command_cannot_start(tmp_path, capsys, phone):
    _, log = phone
    rc, cap = run_cli(tmp_path, capsys, "--adb-serial", TCP, command=[str(tmp_path / "no-such-command")])
    assert rc == dl.EXIT_ERROR and _disconnects(log) == [f"disconnect {TCP}"]
    assert '"released": true' in cap.err


@pytest.mark.parametrize("serial", ["127.0.0.1:5555", "emulator-5554", ""])
def test_run_local_or_loopback_serial_is_never_disconnected(tmp_path, capsys, phone, serial):
    _, log = phone
    extra = ("--adb-serial", serial) if serial else ()
    rc, cap = run_cli(tmp_path, capsys, *extra, command=[sys.executable, "-c", "pass"])
    assert rc == 0 and _disconnects(log) == [] and '"op": "disconnect"' not in cap.err


def test_run_busy_leaves_the_link_alone(tmp_path, capsys, phone):
    # The holder may be another session on this host still using the same link.
    _, log = phone
    dl.apply("acquire", st(tmp_path), node="node-a", session="other", purpose="Play 출시")
    rc, _ = run_cli(tmp_path, capsys, "--adb-serial", TCP, command=[sys.executable, "-c", "pass"])
    assert rc == dl.EXIT_BUSY and _disconnects(log) == []


@pytest.mark.parametrize("sig", ["SIGTERM", "SIGHUP"])
def test_run_interrupted_by_signal_still_releases_and_disconnects(tmp_path, phone, sig):
    import signal
    import time
    state, log = phone
    started, child_pid = tmp_path / "started", tmp_path / "child.pid"
    cmd = [sys.executable, "-c",
           f"import os, time; open({str(child_pid)!r}, 'w').write(str(os.getpid())); "
           f"open({str(started)!r}, 'w').close(); time.sleep(60)"]
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "device_lease.py"), "--local", "--state-file", st(tmp_path),
                          "--node", "node-a", "--session", "s1", "--adb-serial", TCP,
                          "run", "--purpose", "중단 시험", "--", *cmd],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=os.environ.copy())
    try:
        for _ in range(200):
            if started.exists():
                break
            time.sleep(0.05)
        assert started.exists(), "the command started"
        p.send_signal(getattr(signal, sig))
        _, err = p.communicate(timeout=30)
    finally:
        if p.poll() is None:
            p.kill()
    assert _disconnects(log) == [f"disconnect {TCP}"]
    assert '"released": true' in err
    assert not os.path.exists(st(tmp_path)), "lease file removed"
    pid = int(child_pid.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)  # the command was ended too, not orphaned


def _fake_remote(seen):
    replies = {
        "acquire": {"op": "acquire", "ok": True},
        "screen": {"op": "screen", "ok": True, "screen": scr(True, H)},
        "restore": {"op": "restore", "ok": True, "steps": []},
        "release": {"op": "release", "ok": True, "released": True},
        "renew": {"op": "renew", "ok": True},
    }

    def fake(args, rest):
        seen.append(rest)
        return dl.EXIT_OK, json.dumps(replies[rest[-1]]) + "\n", ""
    return fake


def test_target_run_keeps_the_tcp_serial_off_the_device_and_disconnects_here(tmp_path, monkeypatch, capsys, phone):
    # The device does not list itself under its tailnet address (it uses its
    # self-loop); the TCP serial is this host's link and is dropped here.
    _, log = phone
    seen = []
    monkeypatch.setattr(dl, "_remote", _fake_remote(seen))
    rc = dl.main(["--target", "phone-a", "--node", "node-a", "--session", "s1", "--adb-serial", TCP,
                  "run", "--purpose", "앱 설치", "--", sys.executable, "-c", "pass"])
    assert rc == 0
    assert [r[-1] for r in seen] == ["acquire", "screen", "restore", "release"]
    assert all(r[r.index("--adb-serial") + 1] == "" for r in seen)
    assert log.read_text().splitlines() == [f"disconnect {TCP}"], "only the disconnect runs on this host"
    capsys.readouterr()


def test_target_run_forwards_a_loopback_serial_and_keeps_the_link(tmp_path, monkeypatch, capsys, phone):
    _, log = phone
    seen = []
    monkeypatch.setattr(dl, "_remote", _fake_remote(seen))
    rc = dl.main(["--target", "phone-a", "--node", "node-a", "--session", "s1", "--adb-serial", "127.0.0.1:5555",
                  "run", "--purpose", "화면 확인", "--", sys.executable, "-c", "pass"])
    assert rc == 0
    assert all(r[r.index("--adb-serial") + 1] == "127.0.0.1:5555" for r in seen)
    assert _disconnects(log) == []
    capsys.readouterr()
