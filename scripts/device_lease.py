#!/usr/bin/env python3
"""Shared-device screen lease (#2927) — one node at a time changes a shared phone's screen.

The lease lives on the device itself (default ``~/.ccc-node/device-lease.json``),
so every controller sees the same record whether it reaches the phone over ssh
or over adb TCP (an adb TCP connection leaves no ssh trace, so the lease must
name the node). Read-only work (``dumpsys``, ``logcat``, ``screencap``) needs no
lease; anything that changes the screen (tap, swipe, key, ``am start``, CDP
click) takes one first and releases it when done.

    device_lease.py --target phone-a status
    device_lease.py --target phone-a acquire --purpose "Play 0.1.7 출시" [--ttl 15m] [--wait 300]
    device_lease.py --target phone-a renew   [--ttl 15m]
    device_lease.py --target phone-a release
    device_lease.py --target phone-a run --purpose "X 글 읽기" [--own-app com.android.chrome] -- <command…>

``run`` is the one-call form: take the lease, note the screen, run the command
(on this host; the lease is renewed while it runs), then give the screen back —
the home activity when the run started on the launcher or asleep, the screen
off again when it was off — and release, even when the command fails. Exit:
the command's code, or 3/5 when the lease was not taken (the command never ran).

A direct adb TCP link (``--adb-serial <host>:5555``, host not loopback) is
dropped when ``run`` ends (#3183): once the lease was taken, success, failure
and interruption (Ctrl-C, SIGTERM, SIGHUP) all end with ``adb disconnect
<serial>`` on this host. A link left behind is reconnected by this host's adb
server whenever it drops, and a phone's adbd has no keepalive, so every drop
leaves one more half-open socket on the phone. With ``--target`` such a serial
is this host's link to the device, so the screen ops on the device use the
device's own serial instead. Local, loopback, USB and mDNS serials are never
disconnected. ``phone-adb.sh <host> …`` (#2517) needs no direct link at all
and stays the default way to reach a shared phone.

``--target HOST`` runs this same file on the device (``ssh HOST python3 - …``);
``--local`` runs it here (on the device, or in tests with ``--state-file``).
Holder identity is ``--node`` (default ``$CCC_NODE`` or the short hostname) plus
``--session`` (default ``$CCC_LEASE_SESSION`` or ``<node>-<pid of the caller>``).
An expired lease counts as free. Nobody can take or drop another node's live
lease from this tool — that is an owner decision.

Exit codes: 0 ok (acquired / renewed / released / status printed) · 2 usage ·
3 busy (held by someone else; holder printed) · 4 not the holder · 5 remote or
state error.
"""
import argparse
import ipaddress
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import time

DEFAULT_STATE = "~/.ccc-node/device-lease.json"
DEFAULT_TTL = 15 * 60
MAX_TTL = 2 * 60 * 60
EXIT_OK, EXIT_USAGE, EXIT_BUSY, EXIT_NOT_HOLDER, EXIT_ERROR = 0, 2, 3, 4, 5


def parse_ttl(text):
    m = re.fullmatch(r"\s*(\d+)\s*([smh]?)\s*", text or "")
    if not m:
        raise ValueError(f"bad --ttl {text!r} (use 900, 900s, 15m, 1h)")
    secs = int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]
    if not 60 <= secs <= MAX_TTL:
        raise ValueError(f"--ttl must be between 60s and {MAX_TTL // 60}m")
    return secs


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _read(path):
    try:
        with open(path, encoding="utf-8") as fh:
            rec = json.load(fh)
        return rec if isinstance(rec, dict) else None
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        # A torn or hand-edited file must not read as "free": fail closed.
        raise


def _write(path, rec):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
        json.dump(rec, fh, ensure_ascii=False, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def live(rec, now):
    return bool(rec) and int(rec.get("expires_at_unix", 0)) > now


def apply(op, state_path, *, node, session, purpose="", ttl=DEFAULT_TTL, now=None):
    """One locked read-modify-write. Returns (exit_code, result dict)."""
    import fcntl  # POSIX only; imported here so --target works from anywhere

    now = int(time.time() if now is None else now)
    state_path = os.path.expanduser(state_path)
    os.makedirs(os.path.dirname(state_path) or ".", mode=0o700, exist_ok=True)
    with open(state_path + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            rec = _read(state_path)
        except (OSError, ValueError) as exc:
            return EXIT_ERROR, {"ok": False, "error": f"unreadable lease file: {exc}"}
        held = live(rec, now)
        mine = held and rec.get("node") == node and rec.get("session") == session
        base = {"op": op, "now": _iso(now), "state_file": state_path}
        if op == "status":
            return EXIT_OK, {**base, "ok": True, "held": held, "lease": rec if held else None,
                             "expired": rec if (rec and not held) else None}
        if op == "acquire":
            if held and not mine:
                return EXIT_BUSY, {**base, "ok": False, "busy": True, "lease": rec}
            new = {"node": node, "session": session, "purpose": purpose,
                   "acquired_at": rec["acquired_at"] if mine else _iso(now),
                   "expires_at": _iso(now + ttl), "expires_at_unix": now + ttl}
            _write(state_path, new)
            return EXIT_OK, {**base, "ok": True, "lease": new, "renewed": bool(mine)}
        if op == "renew":
            if not mine:
                return EXIT_NOT_HOLDER, {**base, "ok": False, "lease": rec if held else None}
            rec.update(expires_at=_iso(now + ttl), expires_at_unix=now + ttl)
            _write(state_path, rec)
            return EXIT_OK, {**base, "ok": True, "lease": rec}
        if op == "release":
            if not held:
                return EXIT_OK, {**base, "ok": True, "released": False, "note": "no live lease"}
            if not mine:
                return EXIT_NOT_HOLDER, {**base, "ok": False, "lease": rec}
            os.unlink(state_path)
            return EXIT_OK, {**base, "ok": True, "released": True}
    return EXIT_USAGE, {"ok": False, "error": f"unknown op {op}"}


# --------------------------------------------------------------- screen (run)
# `run` gives the screen back after its command, the way community-scanner's
# x_adb_fetch.collect() does after a collection (restore_keys): a lease that is
# released while some app is still in front makes every busy check on the phone
# ("screen on + non-launcher app in front") read "in use" until a person
# notices (community-scanner#19, 2026-12-03). These ops run on the device —
# where the lease file lives — through `adb` there (`CCC_DEVICE_ADB`, default
# `adb`; `--adb-serial` / `CCC_DEVICE_ADB_SERIAL` picks the device). With neither set
# and several devices attached (the phone also drives a tablet over wireless adb),
# the phone's own self-loop `CCC_DEVICE_ADB_LOCAL_SERIAL` (default 127.0.0.1:5555) is
# used: a bare `adb shell` would fail with "more than one device/emulator".

IDLE_WINDOWS = ("NotificationShade", "StatusBar", "Keyguard")
# The home activity, not KEYCODE_HOME: the key also hides Samsung pop-up
# windows a phone may keep open on purpose (community-scanner#18).
HOME_INTENT = ("am", "start", "-a", "android.intent.action.MAIN", "-c", "android.intent.category.HOME")


def parse_screen(power, window, home):
    """{awake, focus, home} from `dumpsys power` / `dumpsys window` / the home resolver."""
    m = re.search(r"mCurrentFocus=Window\{\S+ \S+ ([A-Za-z0-9_.]+)", window)
    hm = re.search(r"([A-Za-z0-9_.]+)/[A-Za-z0-9_.$]+", home)
    return {"awake": bool(re.search(r"mWakefulness=Awake", power)),
            "focus": m.group(1) if m else "", "home": hm.group(1) if hm else ""}


def restore_steps(start, now, own_apps=()):
    """Steps (`home`, `sleep`) that put the screen back the way `run` found it.

    Only a run that started on the launcher or with the screen off is undone.
    With `own_apps` given, a front app outside them (and outside home and the
    lock/idle windows) means a person took the phone meanwhile: leave it.
    """
    front = now.get("focus", "")
    if own_apps and front and front not in (*own_apps, start.get("home"), *IDLE_WINDOWS):
        return []
    asleep = not start.get("awake")
    steps = []
    if asleep or (start.get("focus") and start.get("focus") == start.get("home")):
        steps.append("home")
    if asleep:
        steps.append("sleep")
    return steps


def parse_adb_devices(text):
    """Serials in the `device` state from `adb devices` output."""
    return [parts[0] for parts in (line.split() for line in text.splitlines())
            if len(parts) >= 2 and parts[1] == "device" and not parts[0].startswith("*")]


_LISTED = {}  # adb argv -> serials, listed once per process


def _adb_argv(serial):
    argv = shlex.split(os.environ.get("CCC_DEVICE_ADB", "adb"))
    serial = serial or os.environ.get("CCC_DEVICE_ADB_SERIAL", "").strip()
    if not serial:
        key = tuple(argv)
        if key not in _LISTED:
            try:
                out = subprocess.run(argv + ["devices"], capture_output=True, text=True, timeout=10).stdout
            except (OSError, subprocess.SubprocessError):
                out = ""  # the real call reports the adb problem
            _LISTED[key] = parse_adb_devices(out)
        serials = _LISTED[key]
        if len(serials) > 1:
            local = os.environ.get("CCC_DEVICE_ADB_LOCAL_SERIAL", "127.0.0.1:5555").strip()
            if local not in serials:
                raise OSError(f"several adb devices ({', '.join(serials)}) and none is {local}; "
                              "pass --adb-serial or set CCC_DEVICE_ADB_SERIAL")
            serial = local
    return argv + (["-s", serial] if serial else [])


def _adb(serial, *args):
    proc = subprocess.run(_adb_argv(serial) + ["shell", *args], capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        raise OSError(f"adb shell {args[0]}: exit {proc.returncode}")
    return proc.stdout


def screen_state(serial):
    return parse_screen(_adb(serial, "dumpsys", "power"), _adb(serial, "dumpsys", "window"),
                        _adb(serial, "cmd", "package", "resolve-activity", "--brief",
                             "-a", "android.intent.action.MAIN", "-c", "android.intent.category.HOME"))


def screen_op(op, serial, start=None, own_apps=()):
    """`screen` (snapshot) or `restore` on this host's device. Returns (exit_code, result)."""
    try:
        if op == "screen":
            return EXIT_OK, {"op": op, "ok": True, "screen": screen_state(serial)}
        now = screen_state(serial)
        steps = restore_steps(start or {}, now, own_apps)
        for step in steps:
            _adb(serial, *(HOME_INTENT if step == "home" else ("input", "keyevent", "KEYCODE_SLEEP")))
            time.sleep(1)  # a SLEEP right after HOME is dropped on some devices
        return EXIT_OK, {"op": op, "ok": True, "before": now, "steps": steps}
    except (OSError, subprocess.SubprocessError) as exc:
        return EXIT_ERROR, {"op": op, "ok": False, "error": str(exc)}


# ------------------------------------------------------- direct TCP link (#3183)
# `host:port` or `[v6]:port`. USB (`R5CT…`), emulator (`emulator-5554`) and
# mDNS (`adb-….__adb-tls-connect._tcp`) serials carry no port and never match.
_TCP_SERIAL = re.compile(r"(?:\[(?P<v6>[0-9A-Fa-f:.]+)\]|(?P<host>[A-Za-z0-9_.-]+)):(?P<port>\d{1,5})")


def remote_tcp_serial(serial):
    """True when ``serial`` is an adb TCP serial whose host is not this machine."""
    m = _TCP_SERIAL.fullmatch((serial or "").strip())
    if not m:
        return False
    host = (m.group("v6") or m.group("host")).lower()
    if host == "localhost":
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True  # a host name (ssh alias, MagicDNS): another machine
    return not (ip.is_loopback or ip.is_unspecified)


def adb_disconnect(serial):
    """`adb disconnect <serial>` on this host (`CCC_DEVICE_ADB`). Never raises."""
    argv = shlex.split(os.environ.get("CCC_DEVICE_ADB", "adb")) + ["disconnect", serial]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"op": "disconnect", "ok": False, "serial": serial, "error": str(exc)}
    out = (proc.stdout + proc.stderr).strip()[-200:]
    return {"op": "disconnect", "ok": proc.returncode == 0, "serial": serial, "output": out}


def _device_serial(args):
    """The serial the screen ops use on the device host.

    With ``--target`` a remote TCP ``--adb-serial`` is this host's link to the
    device; the device does not list itself under that address (it uses its
    self-loop), so the device picks its own serial.
    """
    if args.target and remote_tcp_serial(args.adb_serial):
        return ""
    return args.adb_serial


def _stop_on_signals():
    """SIGTERM/SIGHUP end `run` the way Ctrl-C does, once, so cleanup is not cut short.

    Returns the previous handlers for `_restore_signals`.
    """
    fired = []

    def handler(signum, _frame):
        if fired:
            return  # a second signal must not interrupt the restore / release / disconnect
        fired.append(signum)
        raise KeyboardInterrupt

    old = {}
    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            old[sig] = signal.signal(sig, handler)
        except (ValueError, OSError):  # not the main thread: keep the defaults
            pass
    return old


def _restore_signals(old):
    for sig, prev in old.items():
        signal.signal(sig, prev)


def _default_node():
    return os.environ.get("CCC_NODE", "").strip() or socket.gethostname().split(".")[0]


def build_parser():
    p = argparse.ArgumentParser(description="Shared-device screen lease (#2927)")
    where = p.add_mutually_exclusive_group(required=True)
    where.add_argument("--target", help="ssh host of the device (runs this file there)")
    where.add_argument("--local", action="store_true", help="operate on the lease file on this host")
    p.add_argument("--state-file", default=DEFAULT_STATE)
    p.add_argument("--node", default=None)
    p.add_argument("--session", default=None)
    p.add_argument("--remote-python", default="python3")
    p.add_argument("--ssh-timeout", type=int, default=20)
    p.add_argument("op", choices=["status", "acquire", "renew", "release", "run", "screen", "restore"])
    p.add_argument("--purpose", default="")
    p.add_argument("--ttl", default="15m")
    p.add_argument("--wait", type=int, default=0, help="acquire/run: poll up to N seconds while busy")
    p.add_argument("--own-app", action="append", default=[],
                   help="run: an app the command may bring to the front (repeatable)")
    p.add_argument("--adb-serial", default="",
                   help="run: adb serial of the device, seen from the device host; a remote TCP serial "
                        "(host:port, not loopback) is this host's direct link and is disconnected when run ends")
    p.add_argument("--start-json", default="", help=argparse.SUPPRESS)  # restore: the run's starting screen
    return p


def _remote(args, argv_rest):
    """Run this file on the device over ssh. Returns (exit_code, stdout, stderr)."""
    with open(os.path.abspath(__file__), encoding="utf-8") as fh:
        src = fh.read()
    # ssh hands the remote shell one string: quote every word, or a --purpose
    # with spaces (or a shell metacharacter) would be re-split there.
    remote = " ".join(shlex.quote(a) for a in [args.remote_python, "-", "--local"] + argv_rest)
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={args.ssh_timeout}", args.target, remote]
    try:
        proc = subprocess.run(cmd, input=src, text=True, capture_output=True,
                              timeout=args.ssh_timeout + 30 + max(args.wait, 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        return EXIT_ERROR, json.dumps({"ok": False, "error": f"ssh {args.target}: {exc}"}, ensure_ascii=False) + "\n", ""
    if proc.returncode not in (EXIT_OK, EXIT_BUSY, EXIT_NOT_HOLDER, EXIT_USAGE):
        return EXIT_ERROR, proc.stdout, proc.stderr[-2000:]
    return proc.returncode, proc.stdout, ""


def run_remote(args, argv_rest):
    rc, out, err = _remote(args, argv_rest)
    sys.stdout.write(out)
    sys.stderr.write(err)
    return rc


def _call(args, node, session, op, ttl, *, wait=0, start=None):
    """One lease or screen op, here (`--local`) or on the device (`--target`). Returns (rc, result)."""
    if args.target:
        rest = ["--state-file", args.state_file, "--node", node, "--session", session, "--purpose", args.purpose,
                "--ttl", args.ttl, "--wait", str(wait), "--adb-serial", _device_serial(args),
                "--start-json", json.dumps(start or {}), *[a for app in args.own_app for a in ("--own-app", app)], op]
        rc, out, err = _remote(args, rest)
        try:
            return rc, json.loads(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return EXIT_ERROR, {"op": op, "ok": False, "error": (err or out)[-300:]}
    if op in ("screen", "restore"):
        return screen_op(op, args.adb_serial, start, tuple(args.own_app))
    deadline = time.time() + max(wait, 0)
    while True:
        rc, out = apply(op, args.state_file, node=node, session=session, purpose=args.purpose.strip()[:200], ttl=ttl)
        if rc != EXIT_BUSY or time.time() >= deadline:
            return rc, out
        time.sleep(min(15, max(1, deadline - time.time())))


def _note(result):
    sys.stderr.write("device_lease: " + json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n")


def cmd_run(args, node, session, ttl, command):
    """Lease → note the screen → command (lease renewed while it runs) → give the screen back → release.

    Returns the command's exit code; 3/5 when the lease could not be taken (the
    command never ran). Lease and screen notes go to stderr; the command's own
    output is untouched. Once the lease is taken, a remote TCP ``--adb-serial``
    is disconnected on the way out, whatever ended the run (#3183). A busy lease
    leaves it alone: the holder may be another session on this host using it.
    """
    rc, out = _call(args, node, session, "acquire", ttl, wait=args.wait)
    _note(out)
    if rc != EXIT_OK:
        return rc
    direct = args.adb_serial.strip() if remote_tcp_serial(args.adb_serial) else ""
    old_signals = _stop_on_signals()
    try:
        src, snap = _call(args, node, session, "screen", ttl)
        _note(snap)
        start = snap.get("screen") if src == EXIT_OK else None
        try:
            proc = subprocess.Popen(command)
        except OSError as exc:
            _note({"op": "run", "ok": False, "error": str(exc)})
            return EXIT_ERROR
        while True:
            try:
                return_code = proc.wait(timeout=max(30, ttl // 3))
                break
            except subprocess.TimeoutExpired:
                pass
            except KeyboardInterrupt:
                proc.terminate()
                continue
            try:
                _note(_call(args, node, session, "renew", ttl)[1])
            except KeyboardInterrupt:  # stopped while renewing: still end the command first
                proc.terminate()
        if start is None:
            _note({"op": "restore", "ok": False, "error": "no starting screen recorded; screen left as is"})
        else:
            _note(_call(args, node, session, "restore", ttl, start=start)[1])
        return return_code
    finally:
        try:
            _note(_call(args, node, session, "release", ttl)[1])
        finally:
            if direct:
                _note(adb_disconnect(direct))
            _restore_signals(old_signals)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    command = []
    if "--" in argv:
        cut = argv.index("--")
        argv, command = argv[:cut], argv[cut + 1:]
    args = build_parser().parse_args(argv)
    try:
        ttl = parse_ttl(args.ttl)
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return EXIT_USAGE
    if args.op in ("acquire", "run") and not args.purpose.strip():
        print(json.dumps({"ok": False, "error": f"{args.op} needs --purpose"}, ensure_ascii=False))
        return EXIT_USAGE
    if (args.op == "run") != bool(command):
        print(json.dumps({"ok": False, "error": "run takes a command after --, other ops none"}, ensure_ascii=False))
        return EXIT_USAGE
    node = args.node or _default_node()
    # The session is fixed on the controller, never on the device: a remote run
    # would otherwise invent a new pid-based session per call and never match.
    session = args.session or os.environ.get("CCC_LEASE_SESSION", "").strip() or f"{node}-{os.getppid()}"
    if args.op == "run":
        return cmd_run(args, node, session, ttl, command)
    if args.target and args.op in ("status", "acquire", "renew", "release"):
        rest = ["--state-file", args.state_file, "--node", node, "--session", session,
                "--purpose", args.purpose, "--ttl", args.ttl, "--wait", str(args.wait), args.op]
        return run_remote(args, rest)
    start = None
    if args.op == "restore":
        try:
            start = json.loads(args.start_json or "{}")
        except ValueError:
            start = {}
    rc, out = _call(args, node, session, args.op, ttl, wait=args.wait, start=start)
    print(json.dumps(out, ensure_ascii=False, sort_keys=True))
    return rc


if __name__ == "__main__":
    sys.exit(main())
