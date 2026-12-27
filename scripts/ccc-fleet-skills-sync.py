#!/usr/bin/env python3
"""Plan or atomically install approved private fleet skills from an exact commit."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from typing import Any

try:  # Installed beside this file by setup.sh (#2032).
    import ccc_skill_frontmatter as _skill_frontmatter
except ImportError:  # pragma: no cover - repository checkout without the adapter
    import importlib.util as _importlib_util

    _FM_SPEC = _importlib_util.spec_from_file_location(
        "ccc_skill_frontmatter",
        Path(__file__).resolve().parents[1] / "bridge" / "utils" / "skill_frontmatter.py",
    )
    if _FM_SPEC is None or _FM_SPEC.loader is None:
        raise
    _skill_frontmatter = _importlib_util.module_from_spec(_FM_SPEC)
    _FM_SPEC.loader.exec_module(_skill_frontmatter)


# The one skill-name rule (#3137): lowercase kebab-case, at most 64 characters.
NAME_RE = _skill_frontmatter.SKILL_NAME_RE
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SUPPORT_DIRS = {"references", "scripts", "templates"}
AUDIENCES = {"shared", "claude", "codex", "piri", "danso"}
MAX_FILES = 16
MAX_FILE_BYTES = 64 * 1024
MAX_TOTAL_BYTES = 256 * 1024
SECRET_PATTERNS = (
    re.compile(r"(?:ghp|gho|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}", re.I),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}", re.I),
    re.compile(r"AKIA[A-Z0-9]{16}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"Bearer [A-Za-z0-9._~+/=-]{20,}", re.I),
    re.compile(r"\[REDACTED", re.I),
    re.compile(
        r"(?:password|passwd|secret|token|api[_-]?key|authorization)"
        r"\s*[=:]\s*[\"']?[A-Za-z0-9+/_-]{16,}",
        re.I,
    ),
)
HOME_PATH_RE = re.compile(r"(?:^|[^A-Za-z0-9_])/(?:root|home|Users)/[^\s`'\"<>]+")
# Android (Termux) app-private root: the kernel only lets the app uid and
# root traverse into it, unlike its system-owned 0771 parents (#1390).
TERMUX_APP_ROOT = Path("/data/data/com.termux")
IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


class SyncError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Config:
    home: Path
    state_dir: Path
    repo: str
    remote: str
    ref: str
    claude_root: Path
    codex_root: Path
    piri_root: Path
    danso_root: Path | None


@dataclass(frozen=True)
class SkillFile:
    relative: str
    content: bytes
    executable: bool


@dataclass(frozen=True)
class ApprovedSkill:
    audience: str
    name: str
    files: tuple[SkillFile, ...]
    tree_sha256: str
    source_candidate_id: str
    source_tree_sha256: str
    reviewed_by: str | None


@dataclass(frozen=True)
class Operation:
    provider: str
    skill: ApprovedSkill
    target: Path
    action: str


@dataclass(frozen=True)
class Retirement:
    """An installed fleet skill the repo no longer distributes (fleet-skills#92)."""

    provider: str
    name: str
    target: Path
    action: str  # "retire" (unmodified → prune) | "retire-keep" (drifted → warn)
    recorded: str | None
    current: str


# Actions that must never reach apply_operations: noop (already exact),
# skip-repo-managed (a repo-managed installation owns the target — the higher
# precedence layer, #1344) and skip-user-owned (a marker-less directory that is
# neither the repo's nor the autosave layer's holds the name; the fleet layer
# never overwrites it, and — unlike the pre-adoption fail-closed run — it no
# longer blocks every other approved skill on the node).
SKIP_ACTIONS = frozenset({"noop", "skip-repo-managed", "skip-user-owned"})
# #2718: bytes already match, only the marker's commit is stale. Rewritten in
# place without a backup and not counted in `changed` (reported as `refreshed`).
REFRESH_ACTION = "refresh"
MARKER_NAME = ".ccc-fleet-skill.json"
# #2718: commit-named backups/<sha>/ kept after an apply (newest by mtime; the
# current ref is always kept). CCC_FLEET_SKILLS_BACKUP_KEEP overrides (>= 1).
DEFAULT_BACKUP_KEEP = 14
# The autosave layer's provenance marker (skill-review/ownership.py). Fleet
# approval outranks autosave ownership (#1344: repo-managed > fleet-approved >
# autosave-owned > user-owned), so a marker-less target carrying this file is
# the node's own promoted draft and gets adopted rather than refused. Field
# case: three nodes failed their daily apply for 17 days straight because the
# very skills they had authored came back approved under the same name.
AUTOSAVE_MARKER = ".autosave-meta.json"
# Every apply leaves this receipt (owner-only) so ccc_doctor can surface a
# failing cron — previously the only trace was a one-line JSON in the cron log.
LAST_RUN_NAME = "last-run.json"
# Retirement reconcile (#92): unmodified orphans are pruned, drifted orphans
# are kept and reported — setup.sh's #1330 prune philosophy, fleet edition.
RETIRE_PRUNE = "retire"
RETIRE_KEEP = "retire-keep"


def json_line(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def default_dirs() -> tuple[Path, Path, Path]:
    """(home, claude dir, fleet-skills state dir) from the env contract."""
    home = Path(os.environ.get("HOME", "/root")).absolute()
    claude_dir = Path(os.environ.get("CCC_CLAUDE_DIR", home / ".claude")).absolute()
    state_dir = Path(
        os.environ.get("CCC_FLEET_SKILLS_STATE_DIR", claude_dir / "state" / "fleet-skills")
    ).absolute()
    return home, claude_dir, state_dir


def config(args: argparse.Namespace) -> Config:
    home, claude_dir, state_dir = default_dirs()
    repo = os.environ.get("CCC_FLEET_SKILLS_REPO", "jinwon-int/fleet-skills")
    if not REPO_RE.fullmatch(repo):
        raise SyncError("repo_invalid")
    if not SHA_RE.fullmatch(args.ref):
        raise SyncError("exact_commit_required")
    return Config(
        home=home,
        state_dir=state_dir,
        repo=repo,
        remote=os.environ.get("CCC_FLEET_SKILLS_REMOTE", f"https://github.com/{repo}.git"),
        ref=args.ref,
        claude_root=Path(
            os.environ.get("CCC_FLEET_SKILLS_CLAUDE_DIR", claude_dir / "skills")
        ).absolute(),
        codex_root=Path(
            os.environ.get(
                "CCC_FLEET_SKILLS_CODEX_DIR",
                Path(os.environ.get("CODEX_HOME", home / ".codex")) / "skills",
            )
        ).absolute(),
        piri_root=Path(
            os.environ.get(
                "CCC_FLEET_SKILLS_PIRI_DIR",
                home / ".piri" / "agent" / "skills",
            )
        ).absolute(),
        # #1664: danso consumes <state>/home/.pi/agent/skills (the HOME the
        # bridge fixes for danso). Resolved only from the env contract —
        # CCC_FLEET_SKILLS_DANSO_DIR > DANSO_SKILLS_DIR >
        # CCC_DANSO_STATE_DIR/home/.pi/agent/skills; with none set the node
        # plans no danso operations (no login-HOME guessing: the bridge state
        # dir lives outside it). None also keeps plan/apply from creating any
        # danso directory.
        danso_root=(
            Path(
                os.environ.get("CCC_FLEET_SKILLS_DANSO_DIR")
                or os.environ.get("DANSO_SKILLS_DIR")
                or (os.environ["CCC_DANSO_STATE_DIR"] + "/home/.pi/agent/skills")
            ).absolute()
            if (
                os.environ.get("CCC_FLEET_SKILLS_DANSO_DIR")
                or os.environ.get("DANSO_SKILLS_DIR")
                or os.environ.get("CCC_DANSO_STATE_DIR")
            )
            else None
        ),
    )


def run(argv: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[bytes]:
    try:
        result = subprocess.run(
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise SyncError("command_failed") from None
    if result.returncode != 0 or len(result.stdout) > 1024 * 1024 or len(result.stderr) > 1024 * 1024:
        raise SyncError("command_failed")
    return result


def private_repo_required(cfg: Config) -> None:
    run(["gh", "auth", "status", "--hostname", "github.com"])
    result = run(["gh", "repo", "view", cfg.repo, "--json", "isPrivate,visibility"])
    try:
        value = json.loads(result.stdout)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise SyncError("github_output_invalid") from None
    if (
        not isinstance(value, dict)
        or value.get("isPrivate") is not True
        or str(value.get("visibility", "")).upper() != "PRIVATE"
    ):
        raise SyncError("target_repo_not_private")


def private_root(path: Path) -> Path:
    """Validated platform-private root where the component walk may start.

    The walk normally starts at the filesystem anchor and requires every
    parent component to be root/euid-owned and not group/other-writable.
    Under Termux that is unsatisfiable by construction: HOME lives under
    /data/data/com.termux, whose /data and /data/data parents are
    system-owned 0771, and the app root's own files/ is 0771 by bootstrap
    default — so no state or skills path could ever pass (#1390). When the
    app root lies on the path and validates as a private root/euid 0700
    directory (the kernel-enforced app sandbox), the walk starts there.
    Everything else keeps the strict anchor walk. The env override exists
    for tests; it must satisfy the same validation, so it is safe by
    construction.
    """
    candidate = TERMUX_APP_ROOT
    if override := os.environ.get("CCC_FLEET_SKILLS_APP_ROOT"):
        candidate = Path(override)
        if not candidate.is_absolute():
            return Path(path.anchor)
    if path != candidate and candidate not in path.parents:
        return Path(path.anchor)
    try:
        metadata = candidate.lstat()
    except OSError:
        return Path(path.anchor)
    mode = stat.S_IMODE(metadata.st_mode)
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid not in {0, os.geteuid()}
        or mode & 0o077
    ):
        return Path(path.anchor)
    return candidate


def protected_walk(path: Path, code: str, *, create: bool, private_final: bool) -> None:
    """Validate path's parent components against the ownership walk.

    Components below a validated private root keep the symlink/dir and
    root/euid-ownership checks but skip the group/other-write check: no
    other user can traverse the private root, so those bits are inert
    there. The final component always stays fully strict.
    """
    start = private_root(path)
    sandboxed = start != Path(path.anchor)
    current = start
    for component in path.relative_to(start).parts:
        current /= component
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            if not create:
                raise
            current.mkdir(mode=0o700)
            metadata = current.lstat()
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise SyncError(code)
        mode = stat.S_IMODE(metadata.st_mode)
        sticky = metadata.st_uid == 0 and bool(mode & stat.S_ISVTX)
        writable_relaxed = sandboxed and current != path
        if metadata.st_uid not in {0, os.geteuid()} or (
            mode & 0o022 and not sticky and not writable_relaxed
        ):
            raise SyncError(code)
        if private_final and current == path and mode & 0o077:
            raise SyncError(code)


def private_dir(path: Path) -> None:
    protected_walk(path, "state_path_unsafe", create=True, private_final=True)


def safe_root(path: Path, *, create: bool) -> None:
    if create:
        # Pin umask while creating so EVERY chain component lands 0700 —
        # Path.mkdir(parents=True) applies the explicit mode only to the leaf
        # and leaves intermediates at 0o777 & ~umask (#1664; CI umask 022 made
        # the danso .pi/agent hops group-traversable).
        old_umask = os.umask(0o077)
        try:
            path.mkdir(parents=True, mode=0o700, exist_ok=True)
        finally:
            os.umask(old_umask)
    if not path.is_dir() or path.is_symlink():
        raise SyncError("skills_root_unsafe")
    protected_walk(path, "skills_root_unsafe", create=False, private_final=False)


def scan(payload: bytes) -> str:
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        raise SyncError("source_not_utf8") from None
    if _skill_frontmatter.HIDDEN_CHAR_RE.search(text):
        raise SyncError("source_hidden_character")
    if any(pattern.search(text) for pattern in SECRET_PATTERNS):
        raise SyncError("source_sensitive")
    if HOME_PATH_RE.search(text):
        raise SyncError("source_node_fact")
    for raw in IPV4_RE.findall(text):
        octets = raw.split(".")
        if any(int(part) > 255 for part in octets):
            continue
        if not raw.startswith("127.") and raw != "0.0.0.0":
            raise SyncError("source_node_fact")
    if any(
        raw.lower() not in {"git@github.com", "git@gitlab.com"}
        for raw in EMAIL_RE.findall(text)
    ):
        raise SyncError("source_node_fact")
    return text


def frontmatter(payload: bytes, expected: str) -> None:
    lines = scan(payload).splitlines()
    if not lines or lines[0] != "---":
        raise SyncError("frontmatter_invalid")
    try:
        end = lines.index("---", 1)
    except ValueError:
        raise SyncError("frontmatter_invalid") from None
    fields: dict[str, str] = {}
    for line in lines[1:end]:
        if ":" not in line:
            raise SyncError("frontmatter_invalid")
        key, value = (part.strip() for part in line.split(":", 1))
        if key in fields or not value:
            raise SyncError("frontmatter_invalid")
        fields[key] = value
    if set(fields) != {"name", "description"} or fields["name"] != expected:
        raise SyncError("frontmatter_invalid")
    # fleet-skills#328 quotes descriptions YAML would misread (#2032); measure
    # the decoded value, as the runtimes and validate.py do.
    description = _skill_frontmatter.unquote_scalar(fields["description"])
    if not 20 <= len(description) <= 1024 or len(lines[end + 1 :]) < 3:
        raise SyncError("frontmatter_invalid")


def approval(path: Path, name: str) -> tuple[str, str, str]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
        raise SyncError("approval_invalid")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise SyncError("approval_invalid") from None
    # a2a-nexus#2030: reviewed_by is optional (legacy approvals keep it).
    required = {
        "schema_version", "source_candidate_id", "source_tree_sha256",
        "approved_at",
    }
    keys = set(value)
    if (
        not isinstance(value, dict)
        or keys not in (required, required | {"reviewed_by"})
        or value.get("schema_version") != 1
    ):
        raise SyncError("approval_invalid")
    candidate_id = value.get("source_candidate_id")
    source_hash = value.get("source_tree_sha256")
    reviewer = value.get("reviewed_by")
    timestamp = value.get("approved_at")
    if (
        not isinstance(candidate_id, str)
        or not candidate_id.startswith(name + "-")
        or not re.fullmatch(r"[a-z0-9-]+-[0-9a-f]{12}", candidate_id)
        or not isinstance(source_hash, str)
        or not HASH_RE.fullmatch(source_hash)
        or (reviewer is not None and (
            not isinstance(reviewer, str)
            or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", reviewer)
        ))
        or not isinstance(timestamp, str)
        or not timestamp.endswith("Z")
    ):
        raise SyncError("approval_invalid")
    try:
        datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        raise SyncError("approval_invalid") from None
    return candidate_id, source_hash, reviewer


def skill_tree(path: Path, audience: str) -> ApprovedSkill:
    name = path.name
    if path.is_symlink() or not path.is_dir() or not NAME_RE.fullmatch(name):
        raise SyncError("approved_layout_invalid")
    candidate_id, source_hash, reviewer = approval(path / "approval.json", name)
    rows: list[SkillFile] = []
    total = 0
    for item in sorted(path.rglob("*")):
        relative = item.relative_to(path).as_posix()
        parts = relative.split("/")
        metadata = item.lstat()
        if stat.S_ISLNK(metadata.st_mode):
            raise SyncError("source_symlink")
        if stat.S_ISDIR(metadata.st_mode):
            if parts[0] not in SUPPORT_DIRS:
                raise SyncError("source_path_not_allowed")
            continue
        if relative == "approval.json":
            continue
        if not stat.S_ISREG(metadata.st_mode):
            raise SyncError("source_file_unsafe")
        if relative != "SKILL.md" and (
            parts[0] not in SUPPORT_DIRS
            or any(part in {"", ".", ".."} or not COMPONENT_RE.fullmatch(part) for part in parts)
        ):
            raise SyncError("source_path_not_allowed")
        if metadata.st_size > MAX_FILE_BYTES:
            raise SyncError("source_tree_too_large")
        payload = item.read_bytes()
        scan(payload)
        total += len(payload)
        if total > MAX_TOTAL_BYTES or len(rows) >= MAX_FILES:
            raise SyncError("source_tree_too_large")
        rows.append(SkillFile(relative, payload, bool(metadata.st_mode & 0o111)))
    if not rows or rows[0].relative != "SKILL.md":
        raise SyncError("skill_missing")
    frontmatter(rows[0].content, name)
    digest = hashlib.sha256()
    for row in rows:
        digest.update(row.relative.encode())
        digest.update(b"\0")
        digest.update(hashlib.sha256(row.content).hexdigest().encode())
        digest.update(b"\0")
    return ApprovedSkill(
        audience=audience,
        name=name,
        files=tuple(rows),
        tree_sha256=digest.hexdigest(),
        source_candidate_id=candidate_id,
        source_tree_sha256=source_hash,
        reviewed_by=reviewer,
    )


def approved_skills(checkout: Path) -> list[ApprovedSkill]:
    root = checkout / "approved"
    if root.is_symlink() or not root.is_dir():
        raise SyncError("approved_root_missing")
    skills: list[ApprovedSkill] = []
    names: set[str] = set()
    for audience_path in sorted(path for path in root.iterdir() if path.is_dir()):
        audience = audience_path.name
        if audience not in AUDIENCES or audience_path.is_symlink():
            raise SyncError("approved_layout_invalid")
        for path in sorted(child for child in audience_path.iterdir() if child.is_dir()):
            skill = skill_tree(path, audience)
            if skill.name in names:
                raise SyncError("approved_name_duplicate")
            names.add(skill.name)
            skills.append(skill)
    return skills


def checkout(cfg: Config, parent: Path) -> Path:
    private_repo_required(cfg)
    work = parent / "repo"
    run(["git", "clone", "--quiet", "--no-checkout", cfg.remote, str(work)])
    run(["git", "checkout", "--quiet", "--detach", cfg.ref], cwd=work)
    actual = run(["git", "rev-parse", "HEAD"], cwd=work).stdout.decode("ascii").strip()
    if actual != cfg.ref:
        raise SyncError("commit_mismatch")
    return work


def marker(cfg: Config, provider: str, skill: ApprovedSkill) -> dict[str, object]:
    return {
        "schema_version": 1,
        "manager": "ccc-node-fleet-skills",
        "repo": cfg.repo,
        "commit": cfg.ref,
        "provider": provider,
        "audience": skill.audience,
        "name": skill.name,
        "tree_sha256": skill.tree_sha256,
        "source_candidate_id": skill.source_candidate_id,
        "source_tree_sha256": skill.source_tree_sha256,
        "reviewed_by": skill.reviewed_by,
    }


def existing_marker(path: Path) -> dict[str, Any] | None:
    marker_path = path / ".ccc-fleet-skill.json"
    if not marker_path.exists():
        return None
    try:
        metadata = marker_path.lstat()
        if (
            marker_path.is_symlink()
            or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_nlink != 1
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_size > 16 * 1024
        ):
            raise SyncError("installed_marker_unsafe")
        value = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise SyncError("installed_marker_unsafe") from None
    if not isinstance(value, dict) or value.get("manager") != "ccc-node-fleet-skills":
        raise SyncError("installed_marker_invalid")
    return value


def installed_matches(path: Path, skill: ApprovedSkill) -> bool:
    actual: list[tuple[str, bytes, bool]] = []
    try:
        for item in sorted(path.rglob("*")):
            relative = item.relative_to(path).as_posix()
            if relative == ".ccc-fleet-skill.json":
                continue
            metadata = item.lstat()
            if stat.S_ISLNK(metadata.st_mode):
                return False
            if stat.S_ISDIR(metadata.st_mode):
                continue
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_FILE_BYTES:
                return False
            actual.append((relative, item.read_bytes(), bool(metadata.st_mode & 0o111)))
    except OSError:
        return False
    wanted = [(row.relative, row.content, row.executable) for row in skill.files]
    return actual == wanted


def installed_action(current: dict[str, Any], wanted: dict[str, object], target: Path,
                     skill: ApprovedSkill) -> str:
    """noop / refresh / update for a target that already carries our marker.

    The marker records the fleet-skills commit, which moves on every promote
    merge. A copy whose bytes and every other provenance field already match
    only needs its marker's ``commit`` rewritten (``refresh``: in place, no
    backup, mtime kept) — reinstalling it would back up and replace every
    unchanged skill each time main moves (#2718).
    """
    if not installed_matches(target, skill):
        return "update"
    if current == wanted:
        return "noop"
    rest = {key: value for key, value in current.items() if key != "commit"}
    if rest == {key: value for key, value in wanted.items() if key != "commit"}:
        return REFRESH_ACTION
    return "update"


def installed_tree_sha256(path: Path) -> str:
    """The skill_tree digest of an installed copy, for retirement reconcile.

    Replicates skill_tree()'s enumeration (sorted files, marker excluded) so
    an untouched install hashes back to its marker's tree_sha256. Any
    unreadable, non-regular, or symlinked entry is drift — reported as "".
    """
    digest = hashlib.sha256()
    try:
        entries = sorted(path.rglob("*"))
    except OSError:
        return ""
    for item in entries:
        relative = item.relative_to(path).as_posix()
        if relative == ".ccc-fleet-skill.json":
            continue
        try:
            metadata = item.lstat()
            if stat.S_ISLNK(metadata.st_mode):
                return ""
            if stat.S_ISDIR(metadata.st_mode):
                continue
            if not stat.S_ISREG(metadata.st_mode):
                return ""
            payload = item.read_bytes()
        except OSError:
            return ""
        digest.update(relative.encode())
        digest.update(b"\0")
        digest.update(hashlib.sha256(payload).hexdigest().encode())
        digest.update(b"\0")
    return digest.hexdigest()


def repo_managed_marker(path: Path) -> dict[str, Any] | None:
    """The Codex provisioner's ownership marker, fail-closed on tampering."""
    marker_path = path / ".ccc-node-managed.json"
    if not marker_path.exists():
        return None
    try:
        metadata = marker_path.lstat()
        if (
            marker_path.is_symlink()
            or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_nlink != 1
            or metadata.st_size > 16 * 1024
        ):
            raise SyncError("repo_managed_marker_unsafe")
        value = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise SyncError("repo_managed_marker_unsafe") from None
    if not isinstance(value, dict) or value.get("manager") != "ccc-node":
        raise SyncError("repo_managed_marker_invalid")
    return value


def repo_managed_names(cfg: Config, manifest: Path | None = None) -> set[str]:
    """Skill names the repo layer currently owns via setup.sh's manifest.

    setup.sh tracks its Claude-side repo skills in
    ``<claude-dir>/state/repo-skills.manifest`` (no per-directory marker), so
    manifest membership is the ownership signal there. The Piri layer keeps
    the same manifest discipline at ``<piri-agent-dir>/state/``. A missing
    manifest simply means the repo layer owns nothing — the fail-safe
    direction.
    """
    if manifest is None:
        manifest = cfg.claude_root.parent / "state" / "repo-skills.manifest"
    try:
        text = manifest.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return set()
    if len(text) > 256 * 1024:
        raise SyncError("repo_managed_manifest_unsafe")
    names: set[str] = set()
    for line in text.splitlines():
        name = line.split(" ", 1)[0].strip()
        if name:
            names.add(name)
    return names


def is_repo_managed(cfg: Config, provider: str, target: Path, name: str) -> bool:
    """Whether the target is owned by the higher-precedence repo layer.

    Precedence contract (#1344): repo-managed(setup) > fleet-approved(sync)
    > autosave-owned > user-owned. The repo layer signals ownership through
    the Codex provisioner marker (codex root) or the setup manifest (claude
    and piri roots); fleet-sync must skip, never fight it.
    """
    if provider == "claude":
        return name in repo_managed_names(cfg)
    if provider == "piri":
        return name in repo_managed_names(
            cfg, cfg.piri_root.parent / "state" / "repo-skills.manifest"
        )
    if provider == "danso":
        # #1664: setup.sh installs no repo skills into the danso root, so
        # everything there is user- or fleet-owned; the sync layer is the only
        # higher-precedence writer and never skips for the repo layer.
        return False
    return repo_managed_marker(target) is not None


def autosave_owned(path: Path) -> bool:
    """Whether a marker-less target is the autosave layer's copy of the skill.

    Fail-safe in the *skip* direction: anything unreadable, symlinked,
    foreign-owned or malformed counts as NOT autosave-owned, which routes the
    target to ``skip-user-owned`` (never overwritten). Only a regular,
    euid-owned marker naming this very skill with the autosave manager and
    ownership strings qualifies for adoption.
    """
    marker_path = path / AUTOSAVE_MARKER
    try:
        metadata = marker_path.lstat()
    except OSError:
        return False
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or metadata.st_size > 16 * 1024
    ):
        return False
    try:
        value = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    return (
        isinstance(value, dict)
        and value.get("manager") == "ccc-node-skill-autosave"
        and value.get("ownership") == "autosave-managed"
        and value.get("name") == path.name
    )


def provider_roots(cfg: Config) -> dict[str, Path]:
    """Install roots this node consumes, keyed by provider.

    Piri rides along only on nodes where the Piri agent skills root already
    exists — the same "only nodes that already run Piri" gate setup.sh uses
    for its piri skills install (setup mkdir -p's the root itself), so
    non-Piri nodes are never touched and plan never creates directories.
    """
    roots = {"claude": cfg.claude_root, "codex": cfg.codex_root}
    if cfg.piri_root.is_dir() and not cfg.piri_root.is_symlink():
        roots["piri"] = cfg.piri_root
    if cfg.danso_root is not None:
        # #1664: danso joins once the bridge-made <state>/home exists — the
        # skills leaf itself may still be missing; apply creates the chain
        # below home with 0700 modes. Without the env contract (or without
        # home) the node plans no danso operations at all.
        danso_home = danso_home_of(cfg.danso_root)
        if (
            danso_home is not None
            and danso_home.is_dir()
            and not danso_home.is_symlink()
        ):
            roots["danso"] = cfg.danso_root
    return roots


def danso_home_of(danso_root: Path) -> Path | None:
    """The bridge-created <state>/home ancestor of the danso skills root."""
    return next((parent for parent in danso_root.parents if parent.name == "home"), None)


def _require_danso_home(danso_root: Path) -> None:
    home = danso_home_of(danso_root)
    if home is None or not home.is_dir() or home.is_symlink():
        raise SyncError("skills_root_unsafe")


def operations(cfg: Config, skills: list[ApprovedSkill], *, create_roots: bool) -> list[Operation]:
    roots = provider_roots(cfg)
    for root in roots.values():
        if cfg.danso_root is not None and root == cfg.danso_root:
            # #1664: <state>/home is the bridge's creation — require it
            # (fail-closed); apply creates everything below it, while plan
            # may still report rows for a not-yet-created skills leaf.
            _require_danso_home(root)
            if create_roots or root.is_dir():
                safe_root(root, create=create_roots)
            continue
        safe_root(root, create=create_roots)
    rows: list[Operation] = []
    for skill in skills:
        providers = tuple(roots) if skill.audience == "shared" else (skill.audience,)
        # An audience whose root this node does not consume (e.g. approved/piri/
        # on a non-Piri node) is simply not planned here.
        providers = tuple(provider for provider in providers if provider in roots)
        for provider in providers:
            target = roots[provider] / skill.name
            if target.exists() or target.is_symlink():
                if target.is_symlink() or not target.is_dir():
                    raise SyncError("target_conflict")
                current = existing_marker(target)
                if current is None:
                    if is_repo_managed(cfg, provider, target, skill.name):
                        rows.append(Operation(provider, skill, target, "skip-repo-managed"))
                        continue
                    # Marker-less but provably ours to take over: either the
                    # autosave layer's draft of this very skill (fleet approval
                    # outranks it, #1344) or a byte-identical copy that only
                    # lacks provenance. Adoption goes through the normal
                    # backup-and-replace install, so the prior bytes stay in
                    # backups/<commit>/ like any update.
                    if autosave_owned(target) or installed_matches(target, skill):
                        rows.append(Operation(provider, skill, target, "adopt"))
                        continue
                    # A genuinely user-owned directory holds the name. Skip
                    # this one skill and keep going: refusing the whole run
                    # here meant zero approved skills landed on the node.
                    rows.append(Operation(provider, skill, target, "skip-user-owned"))
                    continue
                action = installed_action(current, marker(cfg, provider, skill), target, skill)
            else:
                action = "install"
            rows.append(Operation(provider, skill, target, action))
    return rows


def retirements(cfg: Config, skills: list[ApprovedSkill]) -> list[Retirement]:
    """Installed fleet skills the repo no longer distributes (fleet-skills#92).

    Only directories carrying a valid fleet marker are considered: names the
    current plan still covers are skipped, markerless directories are
    node-local/autosave/repo-managed and are never touched (the existing
    target_user_owned fail-closed stays the only interaction they get). An
    orphan whose tree still hashes to its marker's recorded tree_sha256 is
    unmodified → retire (pruned under backups/ on apply); anything else is
    drifted → retire-keep (kept, reported, never touched). A tampered marker
    is itself drift: it keeps the directory and is reported, not fatal —
    reconcile never deletes on ambiguous ownership.
    """
    planned: dict[str, set[str]] = {provider: set() for provider in provider_roots(cfg)}
    for skill in skills:
        providers = tuple(provider_roots(cfg)) if skill.audience == "shared" else (skill.audience,)
        for provider in providers:
            # setdefault: an audience whose root this node does not consume
            # (e.g. approved/piri/ on a non-Piri node) still needs a planned
            # entry so its orphans are never flagged for retirement here.
            planned.setdefault(provider, set()).add(skill.name)
    roots = provider_roots(cfg)
    rows: list[Retirement] = []
    for provider, root in roots.items():
        if not root.is_dir() or root.is_symlink():
            continue
        for child in sorted(item for item in root.iterdir() if item.is_dir() and not item.is_symlink()):
            name = child.name
            if name in planned[provider]:
                continue
            try:
                fleet_marker = existing_marker(child)
            except SyncError:
                rows.append(Retirement(provider, name, child, RETIRE_KEEP, None, ""))
                continue
            if fleet_marker is None:
                continue
            recorded = fleet_marker.get("tree_sha256")
            if not isinstance(recorded, str) or not HASH_RE.fullmatch(recorded):
                recorded = None
            current = installed_tree_sha256(child)
            action = RETIRE_PRUNE if recorded is not None and recorded == current else RETIRE_KEEP
            rows.append(Retirement(provider, name, child, action, recorded, current))
    return rows


def write_skill(stage: Path, cfg: Config, operation: Operation) -> None:
    stage.chmod(0o700)
    for row in operation.skill.files:
        destination = stage / row.relative
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination.write_bytes(row.content)
        destination.chmod(0o755 if row.executable else 0o644)
    marker_path = stage / ".ccc-fleet-skill.json"
    marker_path.write_text(
        json.dumps(marker(cfg, operation.provider, operation.skill), ensure_ascii=False, indent=2)
        + "\n",
        encoding="utf-8",
    )
    marker_path.chmod(0o600)


def stage_and_install(cfg: Config, backup_root: Path, changed: list[Operation], staged: dict[tuple[str, str], Path],
                      backups: dict[tuple[str, str], Path], applied: list[Operation]) -> None:
    for row in changed:
        stage = Path(tempfile.mkdtemp(prefix=f".ccc-fleet-stage-{row.skill.name}-", dir=row.target.parent))
        write_skill(stage, cfg, row)
        staged[(row.provider, row.skill.name)] = stage
    for row in changed:
        key = (row.provider, row.skill.name)
        backup = backup_root / f"{row.provider}-{row.skill.name}"
        if backup.exists():
            raise SyncError("backup_collision")
        if row.target.exists():
            if row.target.stat().st_dev != backup_root.stat().st_dev:
                raise SyncError("backup_cross_device")
            os.replace(row.target, backup)
            backups[key] = backup
        os.replace(staged[key], row.target)
        applied.append(row)


def prune_retirements(backup_root: Path, prunes: list[Retirement], pruned: list[Retirement]) -> None:
    """Move unmodified orphans into backups/; never hard-delete (fleet-skills#92)."""
    for row in prunes:
        backup = backup_root / f"{row.provider}-{row.name}"
        if backup.exists():
            raise SyncError("backup_collision")
        if row.target.stat().st_dev != backup_root.stat().st_dev:
            raise SyncError("backup_cross_device")
        os.replace(row.target, backup)
        pruned.append(row)


def rollback_prunes(backup_root: Path, pruned: list[Retirement]) -> None:
    for row in reversed(pruned):
        backup = backup_root / f"{row.provider}-{row.name}"
        if backup.exists() and not row.target.exists():
            os.replace(backup, row.target)


def replace_marker_bytes(marker_path: Path, payload: bytes, times: tuple[int, int]) -> None:
    """Atomically swap an owner-only marker's bytes, keeping its (atime, mtime).

    The usage report reads the marker mtime as the current version's install
    time, so a commit-only refresh must not move it (#2718).
    """
    descriptor, raw = tempfile.mkstemp(prefix=".ccc-fleet-marker-", dir=marker_path.parent)
    temporary = Path(raw)
    try:
        os.fchmod(descriptor, 0o600)
        os.write(descriptor, payload)
        os.fsync(descriptor)
        descriptor, closing = -1, descriptor
        os.close(closing)
        os.utime(temporary, ns=times)
        os.replace(temporary, marker_path)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary.exists():
            temporary.unlink()


def refresh_markers(cfg: Config, rows: list[Operation],
                    refreshed: list[tuple[Path, bytes, tuple[int, int]]]) -> None:
    for row in rows:
        marker_path = row.target / MARKER_NAME
        if existing_marker(row.target) is None:
            raise SyncError("installed_marker_invalid")
        metadata = marker_path.lstat()
        times = (metadata.st_atime_ns, metadata.st_mtime_ns)
        previous = marker_path.read_bytes()
        payload = (json.dumps(marker(cfg, row.provider, row.skill), ensure_ascii=False, indent=2) + "\n").encode()
        replace_marker_bytes(marker_path, payload, times)
        refreshed.append((marker_path, previous, times))


def rollback_refreshes(refreshed: list[tuple[Path, bytes, tuple[int, int]]]) -> None:
    for marker_path, previous, times in reversed(refreshed):
        try:
            replace_marker_bytes(marker_path, previous, times)
        except OSError:
            continue


def apply_operations(cfg: Config, rows: list[Operation], retired: list[Retirement]) -> tuple[int, int]:
    """Apply installs/updates/adopts, retirement prunes and marker refreshes.

    Returns ``(changed, refreshed)``: ``changed`` counts real byte changes
    (installs, updates, adopts, prunes); ``refreshed`` counts commit-only
    marker rewrites, which take no backup (#2718).
    """
    changed = [row for row in rows if row.action not in SKIP_ACTIONS and row.action != REFRESH_ACTION]
    refreshes = [row for row in rows if row.action == REFRESH_ACTION]
    prunes = [row for row in retired if row.action == RETIRE_PRUNE]
    if not changed and not prunes and not refreshes:
        return 0, 0
    backup_root = cfg.state_dir / "backups" / cfg.ref
    if changed or prunes:
        private_dir(backup_root)
    staged: dict[tuple[str, str], Path] = {}
    backups: dict[tuple[str, str], Path] = {}
    applied: list[Operation] = []
    pruned: list[Retirement] = []
    refreshed: list[tuple[Path, bytes, tuple[int, int]]] = []
    try:
        stage_and_install(cfg, backup_root, changed, staged, backups, applied)
        # Retirement reconcile runs after installs settle; prunes get the
        # same backup-and-rollback transaction as installs (#92).
        prune_retirements(backup_root, prunes, pruned)
        # Commit-only marker rewrites go last, inside the same transaction.
        refresh_markers(cfg, refreshes, refreshed)
    except (OSError, SyncError):
        rollback_refreshes(refreshed)
        rollback_prunes(backup_root, pruned)
        for row in reversed(changed):
            key = (row.provider, row.skill.name)
            if key in backups and backups[key].exists():
                if row.target.exists():
                    shutil.rmtree(row.target)
                os.replace(backups[key], row.target)
            elif row in applied and row.target.exists():
                shutil.rmtree(row.target)
        raise SyncError("apply_failed") from None
    finally:
        for path in staged.values():
            if path.exists():
                shutil.rmtree(path)
    receipt = cfg.state_dir / "installed.json"
    descriptor, raw = tempfile.mkstemp(prefix=".installed-", dir=cfg.state_dir)
    temporary = Path(raw)
    try:
        os.fchmod(descriptor, 0o600)
        payload = {
            "schema_version": 1,
            "repo": cfg.repo,
            "commit": cfg.ref,
            "skills": [
                {
                    "provider": row.provider,
                    "name": row.skill.name,
                    "audience": row.skill.audience,
                    "tree_sha256": row.skill.tree_sha256,
                    # #2283: self-contained per row (duplicates the top-level
                    # commit on purpose; --ref is an exact 40-hex SHA).
                    "lifecycle": f"installed@{cfg.ref}",
                }
                for row in rows
            ],
        }
        os.write(descriptor, (json_line(payload) + "\n").encode())
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, receipt)
    return len(changed) + len(pruned), len(refreshed)


def backup_keep() -> int:
    raw = os.environ.get("CCC_FLEET_SKILLS_BACKUP_KEEP", "")
    if raw.isascii() and raw.isdigit() and 1 <= int(raw) <= 10000:
        return int(raw)
    return DEFAULT_BACKUP_KEEP


def prune_backups(cfg: Config, keep: int) -> int:
    """Keep the newest ``keep`` commit-named backups/<sha>/ dirs (#2718).

    Only real 40-hex directories are candidates — symlinks and any other
    name (a hand-made backup) are never touched — and the current ref's
    backup is always kept. Best effort: a removal error leaves the dir for
    the next run and never fails the apply. Returns the number removed.
    """
    root = cfg.state_dir / "backups"
    try:
        if root.is_symlink() or not root.is_dir():
            return 0
        candidates: list[tuple[int, str, Path]] = []
        for child in root.iterdir():
            if not SHA_RE.fullmatch(child.name) or child.name == cfg.ref:
                continue
            metadata = child.lstat()
            if stat.S_ISDIR(metadata.st_mode):
                candidates.append((metadata.st_mtime_ns, child.name, child))
    except OSError:
        return 0
    candidates.sort(reverse=True)
    # The current ref's dir (if any) counts toward the budget.
    budget = keep - (1 if (root / cfg.ref).is_dir() and not (root / cfg.ref).is_symlink() else 0)
    removed = 0
    for _, _, path in candidates[max(budget, 0):]:
        try:
            shutil.rmtree(path)
            removed += 1
        except OSError:
            continue
    return removed


def execute(cfg: Config, *, apply: bool) -> dict[str, object]:
    private_dir(cfg.state_dir)
    lock_path = cfg.state_dir / "sync.lock"
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        metadata = os.fstat(lock_fd)
        if metadata.st_uid != os.geteuid() or metadata.st_nlink != 1 or stat.S_IMODE(metadata.st_mode) != 0o600:
            raise SyncError("lock_unsafe")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncError("locked") from None
        with tempfile.TemporaryDirectory(prefix="checkout-", dir=cfg.state_dir) as raw:
            skills = approved_skills(checkout(cfg, Path(raw)))
            rows = operations(cfg, skills, create_roots=apply)
            retired = retirements(cfg, skills)
            changed, refreshed = apply_operations(cfg, rows, retired) if apply else (0, 0)
            pruned_backups = prune_backups(cfg, backup_keep()) if apply else None
    finally:
        os.close(lock_fd)
    result: dict[str, object] = {
        "ok": True,
        "mode": "apply" if apply else "plan",
        "repo": cfg.repo,
        "commit": cfg.ref,
        "changed": changed,
        "refreshed": refreshed,
        "skipped_user_owned": sorted(
            f"{row.provider}:{row.skill.name}" for row in rows if row.action == "skip-user-owned"
        ),
        "operations": [
            {
                "provider": row.provider,
                "audience": row.skill.audience,
                "name": row.skill.name,
                "action": row.action,
                "tree_sha256": row.skill.tree_sha256,
            }
            for row in rows
        ],
        "retirements": [
            {
                "provider": row.provider,
                "name": row.name,
                "action": row.action,
                "tree_sha256_recorded": row.recorded,
                "tree_sha256_current": row.current,
            }
            for row in retired
        ],
    }
    if pruned_backups is not None:
        result["backups_pruned"] = pruned_backups
    return result


def parser() -> argparse.ArgumentParser:
    value = argparse.ArgumentParser(description=__doc__)
    sub = value.add_subparsers(dest="command", required=True)
    for name in ("plan", "apply"):
        command = sub.add_parser(name)
        command.add_argument("--ref", required=True, help="exact 40-character commit SHA")
    sub.add_parser(
        "record-ref-failure",
        help="record a scheduled run that could not look up the commit to apply (#3366)",
    )
    return value


def record_last_run(state_dir: Path, ref: str, result: dict[str, object]) -> None:
    """Leave an owner-only receipt of this apply for ccc_doctor (best effort).

    Never raises and never changes the exit code: the receipt is diagnostic
    only. ``consecutive_failures`` counts failed applies since the last
    success so doctor can tell a transient hiccup from a cron that has been
    failing for weeks. Only ``apply`` is recorded — a human's ``plan`` must
    not reset or extend the cron's streak.
    """
    try:
        if state_dir.is_symlink() or not state_dir.is_dir():
            return
        path = state_dir / LAST_RUN_NAME
        streak = 0
        try:
            if path.is_file() and not path.is_symlink() and path.stat().st_size <= 16 * 1024:
                previous = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(previous, dict):
                    streak = max(0, int(previous.get("consecutive_failures") or 0))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            streak = 0
        ok = result.get("ok") is True
        skipped = result.get("skipped_user_owned")
        payload = {
            "schema_version": 1,
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "ok": ok,
            "mode": "apply",
            "commit": ref,
            "code": None if ok else str(result.get("code") or "unknown"),
            "changed": result.get("changed") if ok else None,
            "skipped_user_owned": list(skipped)[:64] if isinstance(skipped, list) else [],
            "consecutive_failures": 0 if ok else streak + 1,
        }
        descriptor, raw = tempfile.mkstemp(prefix=".last-run-", dir=state_dir)
        temporary = Path(raw)
        try:
            os.fchmod(descriptor, 0o600)
            os.write(descriptor, (json_line(payload) + "\n").encode())
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(temporary, path)
    except (OSError, TypeError, ValueError):
        return


def main(argv: list[str] | None = None) -> int:
    cfg: Config | None = None
    apply = False
    try:
        args = parser().parse_args(argv)
        if args.command == "record-ref-failure":
            # The schedule has no SHA to apply, so there is no Config. Same
            # receipt as a failed apply: the doctor streak covers both.
            result = {"ok": False, "code": "ref_lookup_failed"}
            record_last_run(default_dirs()[2], "", result)
            print(json_line(result))
            return 2
        apply = args.command == "apply"
        cfg = config(args)
        result = execute(cfg, apply=apply)
    except SyncError as error:
        result = {"ok": False, "code": error.code}
    except (OSError, TypeError, ValueError, RecursionError):
        result = {"ok": False, "code": "internal_error"}
    if cfg is not None and apply:
        record_last_run(cfg.state_dir, cfg.ref, result)
    print(json_line(result))
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
