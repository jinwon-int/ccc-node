#!/usr/bin/env python3
"""Mint a one-repository GitHub App installation token on the relay node (#3070 P5).

    gh_app_mint.py <owner/repo> <scope> <task> <node>

Runs as root on the relay, reached through ``ccc-relay-gate gh-app-mint``. The App's private key
stays here; the caller gets a token that GitHub expires after one hour, for one repository and one
fixed permission set. OFF unless the root-owned config says ``CCC_GH_APP=on``.

Files (owned by the running user, not writable by others; the key not readable by others either):
  /etc/ccc-node/gh-app.conf          KEY=VALUE: CCC_GH_APP, issuer (App client id or app id),
                                     installation_id, key_file, repos, scopes
  /var/lib/ccc-relay/gh-app.jsonl    append-only record; never holds a token

Exit: 0 minted · 64 usage · 70 fault · 75 refused. One JSON line on stdout; on success it carries
the token, so the only caller is ccc-gh-app-run.py, which does not print it.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SCHEMA = "ccc.gh-app-mint.v1"
API = "https://api.github.com"
# Never add administration, secrets, workflows, environments or an organization permission here.
SCOPES = {
    "read": {"actions": "read", "checks": "read", "contents": "read", "issues": "read",
             "metadata": "read", "pull_requests": "read", "statuses": "read"},
    "issue-comment": {"issues": "write", "metadata": "read"},
    "pr-author": {"actions": "read", "checks": "read", "contents": "write", "metadata": "read",
                  "pull_requests": "write", "statuses": "read"},
}
REPO_RE = re.compile(r"jinwon-int/[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}")
TASK_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/=+,-]{0,99}")
NODE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
ISSUER_RE = re.compile(r"[A-Za-z0-9.]{1,64}")
TOKEN_RE = re.compile(r"[\x21-\x7e]{20,4096}")  # GitHub is changing the length: do not assume 40
MAX_LIFE = 3600 + 300  # one hour, plus clock difference


class Refused(Exception):
    """No token. The reason is a fixed code that never quotes GitHub's answer."""


class Fault(Exception):
    """The gate cannot keep its own promises."""


def _over_ssh() -> bool:
    return bool(os.environ.get("SSH_CONNECTION"))


def _root() -> Path:
    """`/`, or a test root. The overrides are ignored for any call that arrived over ssh."""
    return Path("/" if _over_ssh() else os.environ.get("CCC_GH_APP_ROOT") or "/")


def _api() -> str:
    return API if _over_ssh() else os.environ.get("CCC_GH_APP_API") or API


def trusted_text(path: Path, forbidden: int = 0o022) -> str:
    """The file's text if this user owns it, it is a plain file and has none of these mode bits."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if info.st_uid != os.geteuid() or info.st_mode & forbidden or not stat.S_ISREG(info.st_mode):
            raise Refused("unsafe-file")
        return handle.read()


def load_conf() -> dict:
    try:
        text = trusted_text(_root() / "etc/ccc-node/gh-app.conf")
    except FileNotFoundError:
        raise Refused("off") from None
    conf: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            key, sep, value = line.partition("=")
            if not sep or key.strip() in conf:
                raise Refused("config-invalid")
            conf[key.strip()] = value.strip()
    if conf.get("CCC_GH_APP") != "on":
        raise Refused("off")
    if not (ISSUER_RE.fullmatch(conf.get("issuer", "")) and conf.get("key_file", "").startswith("/")
            and re.fullmatch(r"[1-9][0-9]{0,19}", conf.get("installation_id", ""))):
        raise Refused("config-invalid")
    return conf


def names(conf: dict, key: str) -> set[str]:
    return {v.strip() for v in conf.get(key, "").split(",") if v.strip()}


def record(event: str, **fields) -> None:
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    path = _root() / "var/lib/ccc-relay/gh-app.jsonl"
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"schema": SCHEMA, "event": event, "ts": now, **fields}, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise Fault("ledger") from exc


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def app_jwt(conf: dict) -> str:
    """A nine-minute RS256 JWT. The key is read by openssl from its file, never put in argv."""
    key = _root() / conf["key_file"].lstrip("/")
    try:
        trusted_text(key, 0o077)
    except OSError:
        raise Refused("key-unavailable") from None
    now = int(time.time())
    claims = {"iat": now - 60, "exp": now + 480, "iss": conf["issuer"]}
    head = ".".join(_b64(json.dumps(part, separators=(",", ":")).encode())
                    for part in ({"alg": "RS256", "typ": "JWT"}, claims))
    done = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(key)], input=head.encode(),
                          capture_output=True, timeout=20, check=False)
    if done.returncode or not done.stdout:
        raise Refused("key-unusable")
    return f"{head}.{_b64(done.stdout)}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a redirect would carry the Authorization header to another host


def call(method: str, path: str, bearer: str, body: dict | None = None) -> tuple[int, bytes]:
    request = urllib.request.Request(
        _api() + path, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {bearer}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "gh-app-mint",
                 "Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(request, timeout=20) as answer:
            return answer.status, answer.read(1 << 20)
    except urllib.error.HTTPError as exc:
        return exc.code, b""


def check(data: dict, repo: str, wanted: dict) -> str:
    """Why this token is not the one that was asked for, or ""."""
    got = data.get("permissions")
    if not isinstance(got, dict) or got != {**got, **wanted} or set(got) - set(wanted) - {"metadata"}:
        return "permissions-differ"
    if [r.get("full_name", "").lower() for r in data.get("repositories") or []] != [repo.lower()]:
        return "repository-differs"
    try:
        end = dt.datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00")).timestamp()
    except (KeyError, AttributeError, ValueError):
        return "expiry-unreadable"
    return "" if 0 < end - time.time() <= MAX_LIFE else "expiry-out-of-range"


def mint(repo: str, scope: str, task: str, node: str) -> dict:
    conf = load_conf()
    if repo not in names(conf, "repos"):
        raise Refused("repo-not-allowed")
    if scope not in names(conf, "scopes"):
        raise Refused("scope-not-allowed")
    # `node` and `task` are what the caller says; `peer` is the address sshd saw.
    who = {"repo": repo, "scope": scope, "task": task, "node_claimed": node,
           "peer": (os.environ.get("SSH_CONNECTION") or "local").split()[0]}
    bearer = app_jwt(conf)
    record("intent", **who)  # before the request: a lost answer still leaves a row
    code, raw = call("POST", f"/app/installations/{conf['installation_id']}/access_tokens", bearer,
                     {"repositories": [repo.split("/")[1]], "permissions": SCOPES[scope]})
    if code != 201:
        record("refused", reason=f"github-{code}", **who)
        raise Refused(f"github-{code}")
    data = json.loads(raw)
    token = data.get("token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        raise Refused("answer-unreadable")
    try:
        wrong = check(data, repo, SCOPES[scope])
        if wrong:
            record("refused", reason=wrong, **who)
            raise Refused(wrong)
        record("minted", expires_at=data["expires_at"],
               token_sha256_prefix=hashlib.sha256(token.encode()).hexdigest()[:12], **who)
    except BaseException:
        call("DELETE", "/installation/token", token)
        raise
    return {"token": token, "expires_at": data["expires_at"], "repo": repo, "scope": scope}


def main(argv: list[str]) -> int:
    shapes = (REPO_RE, re.compile("|".join(SCOPES)), TASK_RE, NODE_RE)
    if len(argv) != 4 or not all(p.fullmatch(a) for p, a in zip(shapes, argv)):
        print(f"usage: gh-app-mint jinwon-int/REPO {'|'.join(SCOPES)} TASK NODE", file=sys.stderr)
        out, code = {"ok": False, "reason": "usage"}, 64
    else:
        try:
            out, code = {"ok": True, **mint(*argv)}, 0
        except Refused as exc:
            out, code = {"ok": False, "reason": str(exc)}, 75
        except Fault as exc:
            out, code = {"ok": False, "reason": f"fault-{exc}"}, 70
        except Exception as exc:  # the type only: a message could quote a header or an answer
            out, code = {"ok": False, "reason": f"error-{type(exc).__name__}"}, 70
    print(json.dumps(out, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
