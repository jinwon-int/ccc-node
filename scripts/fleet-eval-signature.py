#!/usr/bin/env python3
"""Sign and check fleet-eval run files with OpenSSH signatures (#3070 P4, plan S1).

    fleet-eval-signature.py sign   --run <runsDir>/<runId>.jsonl --key <private key> --recorder recorder-1
    fleet-eval-signature.py verify --base <sha> --head <sha> [--repo-dir .] [--mode warn|enforce]

``sign`` writes ``<runId>.manifest.json`` and ``<runId>.manifest.json.sig`` beside
the run file. The manifest names the run file's sha256 and the conditions of the
run. ``verify`` (CI) checks every run file a PR adds.

A good signature means: the holder of that recorder's key made this file under
these conditions, and it has not changed since. It does NOT mean that the results
are right: a compromised recording node can sign a made-up run. The gain is that
nobody without a key can add a run, and that a revoked key names its runs.

The list of accepted keys (``eval/fleet-eval/allowed_signers``) is read from the
BASE commit, so a PR cannot register its own key. ``warn`` prints a GitHub warning
and exits 0; ``enforce`` exits 1 on any run that does not verify. Exit 2: usage or
input error, in both modes.

Recorders are numbered because this repository is public; which node is which is
kept in the fleet's private notes. Needs git and ssh-keygen (OpenSSH 8.2+).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

NAMESPACE = "fleet-eval-run"  # a signature made for anything else does not verify
SCHEMA = "fleet-eval-run-manifest-v1"
SIGNERS = "eval/fleet-eval/allowed_signers"
LOCK = "eval/fleet-eval.lock.json"
RECORDER = re.compile(r"recorder-[1-9][0-9]?")
SHA = re.compile(r"[0-9a-f]{40}")
MAX_BYTES = 8 * 1024 * 1024


class InputError(Exception):
    """The command cannot run: bad arguments or unreadable input."""


class Rejected(Exception):
    """A run file whose signature does not hold; the text is shown to the author."""


def git(repo: Path, *args: str) -> bytes:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)
    if done.returncode != 0:
        raise InputError(f"git {args[0]} failed: {done.stderr.decode(errors='replace').strip()[:200]}")
    return done.stdout


def blob(repo: Path, ref: str, path: str) -> bytes | None:
    """The file at ``ref``; None when that commit has no regular file there."""
    entry = git(repo, "ls-tree", ref, "--", path).decode()
    if not entry.startswith("100"):  # absent, a symlink or a submodule
        return None
    data = git(repo, "cat-file", "blob", f"{ref}:{path}")
    if len(data) > MAX_BYTES:
        raise InputError(f"{path} is too large")
    return data


def one(records: list[dict], label: str, pick) -> object:
    """The value every record shares. A run file never mixes two of these."""
    values = {json.dumps(pick(r), sort_keys=True) for r in records}
    if len(values) != 1:
        raise ValueError(f"{label} differs between records")
    return json.loads(values.pop())


def describe(run_id: str, data: bytes) -> dict:
    """Everything the manifest says that can be read back from the run file."""
    try:
        records = [json.loads(line) for line in data.decode("utf-8").splitlines() if line.strip()]
        if not records:
            raise ValueError("no records")
        starts = sorted(r["startedAt"] for r in records)
        facts = {
            "runId": one(records, "runId", lambda r: r["runId"]),
            "runSha256": hashlib.sha256(data).hexdigest(),
            "records": len(records),
            "qsetCommit": one(records, "qsetCommit", lambda r: r["qsetCommit"]),
            "target": one(records, "target", lambda r: r["target"]),
            "subject": one(records, "subject", lambda r: r["subject"]),
            "firstStartedAt": starts[0],
            "lastStartedAt": starts[-1],
        }
    except (UnicodeDecodeError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise Rejected(f"run file is not usable: {exc}") from exc
    if facts["runId"] != run_id:
        raise Rejected("runId does not match the file name")
    return facts


# ---- sign ------------------------------------------------------------------------

def sign(run: Path, key: Path, recorder: str) -> Path:
    if not RECORDER.fullmatch(recorder):
        raise InputError("--recorder must look like recorder-1")
    if run.suffix != ".jsonl" or not run.is_file():
        raise InputError(f"no run file at {run}")
    try:
        info = key.stat()
    except OSError as exc:
        raise InputError("signing key not found") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.geteuid():
        raise InputError("the signing key must be a file of this user with mode 0600")
    manifest = run.with_suffix(".manifest.json")
    signature = Path(f"{manifest}.sig")
    if manifest.exists() or signature.exists():
        raise InputError(f"{manifest.name} exists: a run is signed once")
    try:
        facts = describe(run.stem, run.read_bytes())
    except Rejected as exc:
        raise InputError(str(exc)) from exc
    body = {"schemaVersion": SCHEMA, "recorder": recorder, **facts}
    manifest.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    # stdin closed and no askpass: a key with a passphrase fails instead of waiting.
    env = {**os.environ, "SSH_ASKPASS_REQUIRE": "never"}
    done = subprocess.run(
        ["ssh-keygen", "-q", "-Y", "sign", "-f", str(key), "-n", NAMESPACE, str(manifest)],
        stdin=subprocess.DEVNULL, capture_output=True, env=env, start_new_session=True, check=False)
    if done.returncode != 0 or not signature.is_file():
        manifest.unlink()
        raise InputError("ssh-keygen could not sign with this key")
    return manifest


# ---- verify ----------------------------------------------------------------------

def check(repo: Path, head: str, run: str, signers: bytes, pin: str) -> str:
    """The recorder that signed ``run`` at ``head``; Rejected when it does not hold."""
    data = blob(repo, head, run)
    if data is None:
        raise Rejected("run file is not a regular file")
    base = run[: -len(".jsonl")]
    manifest = blob(repo, head, f"{base}.manifest.json")
    signature = blob(repo, head, f"{base}.manifest.json.sig")
    if manifest is None or signature is None:
        raise Rejected("not signed")
    try:
        body = json.loads(manifest)
        recorder = body["recorder"]
        if body["schemaVersion"] != SCHEMA or not RECORDER.fullmatch(recorder):
            raise ValueError
    except (ValueError, KeyError, TypeError) as exc:
        raise Rejected("manifest is not valid") from exc
    # The signature first: nothing else in the manifest is believed before it holds.
    with tempfile.TemporaryDirectory(prefix="fleet-eval-sig-") as raw:
        (Path(raw) / "signers").write_bytes(signers)
        (Path(raw) / "sig").write_bytes(signature)
        done = subprocess.run(
            ["ssh-keygen", "-Y", "verify", "-f", f"{raw}/signers", "-I", recorder,
             "-n", NAMESPACE, "-s", f"{raw}/sig"],
            input=manifest, capture_output=True, check=False)
    if done.returncode != 0:
        raise Rejected(f"signature does not verify for {recorder} (unknown, expired or changed)")
    facts = describe(Path(run).stem, data)
    wrong = [name for name, value in facts.items() if body.get(name) != value]
    if wrong:
        raise Rejected(f"manifest does not describe this run file: {', '.join(sorted(wrong))}")
    if len(str(facts["qsetCommit"])) < 7 or not pin.startswith(str(facts["qsetCommit"])):
        raise Rejected("run was not recorded at the lock's agent-olympics commit")
    return recorder


def verify(repo: Path, base: str, head: str, mode: str) -> int:
    for name, value in (("--base", base), ("--head", head)):
        if not SHA.fullmatch(value):
            raise InputError(f"{name} must be a full commit sha")
    try:
        lock = json.loads(blob(repo, head, LOCK) or b"")
        runs_dir, pin = lock["runsDir"].rstrip("/"), lock["agentOlympics"]
    except (ValueError, KeyError, AttributeError) as exc:
        raise InputError(f"{LOCK} is not readable") from exc
    names = git(repo, "diff", "--name-only", "--no-renames", "--diff-filter=A", "-z",
                f"{base}...{head}", "--", f"{runs_dir}/").decode("utf-8", "replace").split("\0")
    runs = [n for n in names if n.endswith(".jsonl")]
    if not runs:
        print("signature: no run file added")
        return 0
    signers = blob(repo, base, SIGNERS) or b""
    if not any(line.strip() and not line.lstrip().startswith(b"#") for line in signers.splitlines()):
        print(f"signature: no recorder key is registered in {SIGNERS} at the base commit")
    bad = 0
    for run in runs:
        try:
            print(f"signature: ok {Path(run).name} signed by {check(repo, head, run, signers, pin)}")
        except Rejected as exc:
            bad += 1
            # The file name comes from the PR: keep it from starting a workflow command.
            shown = re.sub(r"[^A-Za-z0-9._-]", "?", Path(run).name)
            print(f"::{'error' if mode == 'enforce' else 'warning'}::run signature: {shown}: {exc}")
    print(f"signature: {len(runs) - bad}/{len(runs)} verified (mode {mode})")
    return 1 if bad and mode == "enforce" else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("sign", help="write the manifest and its signature beside a run file")
    p.add_argument("--run", type=Path, required=True)
    p.add_argument("--key", type=Path, required=True)
    p.add_argument("--recorder", required=True)
    p = sub.add_parser("verify", help="check the run files added between two commits")
    p.add_argument("--repo-dir", type=Path, default=Path("."))
    p.add_argument("--base", required=True)
    p.add_argument("--head", required=True)
    p.add_argument("--mode", choices=("warn", "enforce"), default="warn")
    args = parser.parse_args(argv)
    try:
        if args.command == "sign":
            print(f"signed {sign(args.run, args.key, args.recorder)}")
            return 0
        return verify(args.repo_dir, args.base, args.head, args.mode)
    except InputError as exc:
        print(f"fleet-eval-signature: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
