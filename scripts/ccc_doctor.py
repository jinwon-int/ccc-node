#!/usr/bin/env python3
"""ccc doctor — harness consistency diagnostics and conservative repair.

``--json`` stdout contract: stdout carries exactly one JSON document (optional
surrounding whitespace only), so a strict ``json.load`` consumer never sees
trailing data. Probe/subprocess diagnostics are routed to stderr while the report
is assembled. Exit code is independent of ``--json``: it is ``1`` when any
``교정가능`` (correctable) or ``수동필요`` (manual) finding is present and ``0``
otherwise; ``경고`` (warning) findings do not change the exit code.
"""

from __future__ import annotations

import contextlib
import errno
import filecmp
import hashlib
import importlib.util
import json
import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import ccc_secure_fs as _secure_fs
from agent_cron_lib import NO_TZ_DATABASE_REMEDY, tz_database_available
from ccc_memory_guidance import (
    STALE_MEMORY_READ_LIMIT,
    cheatsheet_routing_lines,
    memory_stack_span,
    stale_memory_guidance_hits,
)

try:
    import pwd as _pwd
except ImportError:  # non-POSIX
    _pwd = None  # type: ignore[assignment]

# Fallback only. The live list is walked from the repo (see hook_files) using the
# same rule as ccc_hook_tree_files in scripts/lib/harness-paths.sh, which setup.sh
# and validate-harness.sh already share. This list used to be authoritative and
# silently omitted distill.sh, refresh-memory.sh, scan-injection.sh and
# skill-review.sh, so doctor reported a clean node while distill.sh sat 42 lines
# behind and was missing the #386 fleet autonomy kill-switch entirely.
HOOK_FILES_FALLBACK = [
    "hooks/load-memory.sh",
    "hooks/load-tools.sh",
    "hooks/checkpoint.sh",
    "hooks/statusline.sh",
    "hooks/audit.sh",
    "hooks/redact.sh",
    "hooks/notify.sh",
    "hooks/evidence-gate.sh",
]
# Mirrors the exclusions in ccc_hook_tree_files (harness-paths.sh).
HOOK_TREE_SKIP_NAMES = {"test-stub.sh", "hooks.json", "enforcement-overlay.json"}
HOOK_TREE_SKIP_SUFFIXES = (".test.sh", ".test.py", ".pyc", ".md")
OUTPUT_STYLE_FILES = ["output-styles/ccc-report.md"]
# Files scripts/install-a2a-review-handler.sh copies onto a worker (#2357). The
# installer's `--list` is the source of truth; ccc_doctor_a2a_handlers_test.py
# pins this tuple to it.
A2A_HANDLER_FILES = (
    "a2a-intent-dispatcher.sh",
    "danso-review-agent.sh",
    "skills-intake-review-handler.sh",
    "skills-intake-revise-handler.sh",
)
A2A_HANDLER_INSTALLER = "scripts/install-a2a-review-handler.sh"
A2A_HANDLER_SYSTEM_DEST = "/usr/local/sbin"
# setup.sh installs four trees; doctor used to watch two, so a stale skill,
# agent or slash command was invisible to both /doctor and self-update's
# check.sh (#1037). These three are detection-only: the --fix repair path
# refuses anything outside hooks/output-styles, and repairing them correctly
# needs setup.sh's per-skill staging and manifest prune.
#
# Each tree is installed differently, and the rules are mirrored here rather
# than guessed:
#   commands/  plain `cp claude/commands/*.md` — top level only.
#   agents/    top-level *.md; the a2a-* worker roster is role-gated, so it is
#              only expected when this node opted in (CCC_A2A_ROLE=worker or
#              the persisted ~/.claude/a2a-role marker).
#   skills/    per-skill directory trees from the single canonical root
#              (#1393). Skills whose name is not in the repo set (node-local,
#              autosave) are never touched by setup.sh and must never be
#              reported here.
SKILL_SOURCE_ROOTS = ("skills",)
VALID_SCOPES = {"settings", "files", "hooks", "output-styles", "all"}
# Installer-managed cron markers and the repo script that renders their lines
# (#1081). Each managed line carries a `gen=h_<sha256:12>` stamp of the
# installer's content (scripts/lib/installer-gen-stamp.sh); comparing the live
# stamp against the current checkout's stamp detects entries frozen at an
# older installer without re-rendering (apply-time flags like
# --audience-scoped are unknowable at check time, so a re-rendered comparison
# would false-positive on exactly the #996 emergency configuration).
# Fields: short name, marker substring, installer path, re-apply hint.
# Fleet default daily autonomous token allowance per provider. Mirrors
# bridge/utils/config.py USAGE_BUDGET_TOKENS_DEFAULT (pinned equal by
# bridge/tests/test_usage_budget_default.py): when neither the environment nor
# the bridge unit sets CCC_USAGE_BUDGET_TOKENS_<PROVIDER>, the bridge runs with
# this allowance, so doctor must judge the same number instead of "0".
USAGE_BUDGET_TOKENS_DEFAULT = 2_000_000

# Piri's fleet default since 2026-09-18 is 0: the cap is disabled by owner
# decision (request-count metering saturated the shared 2M default), while
# metering stays on. The #388 meter treats budget<=0 as allowed-and-metered,
# so an UNSET piri budget is policy, not an operator opt-out — the doctor
# must not read it as the explicit-zero fail-close. Mirrors
# bridge/utils/config.py usage_budget_tokens_piri (pinned equal by the same
# test); an explicit CCC_USAGE_BUDGET_TOKENS_PIRI=0 keeps the 경고.
USAGE_BUDGET_TOKENS_PIRI_DEFAULT = 0

CRON_MARKER_INSTALLERS = (
    ("memory-refresh", "# ccc-node:memory-refresh", "scripts/install-memory-refresh-cron.sh",
     "run scripts/install-memory-refresh-cron.sh --apply"),
    ("pr-status-poll", "# ccc-node:pr-status-poll", "scripts/install-pr-status-poll-cron.sh",
     "run scripts/install-pr-status-poll-cron.sh --apply"),
    ("skill-autosave", "# ccc-node:skill-autosave", "scripts/install-skill-autosave-cron.sh",
     "run scripts/install-skill-autosave-cron.sh --apply"),
    # cost-ledger has rendered stamped lines since #1205, but was never listed
    # here, so every node's correctly-installed entry surfaced as an unknown
    # unmanaged marker (12/12 nodes on the 2026-09-02 fleet sweep).
    ("cost-ledger", "# ccc-node:cost-ledger", "scripts/install-cost-ledger-cron.sh",
     "run scripts/install-cost-ledger-cron.sh --apply (add --weekly / --spans if the node had those lines)"),
    ("fleet-skills-sync", "# ccc-node:fleet-skills-sync", "scripts/install-fleet-skills-sync-cron.sh",
     "run scripts/install-fleet-skills-sync-cron.sh --apply"),
    ("tunnel-audit", "# ccc-node:tunnel-audit", "scripts/install-tunnel-audit-cron.sh",
     "run scripts/install-tunnel-audit-cron.sh --apply (hub node only)"),
    # agent-trust-audit (#2538): weekly hub-only fleet sweep for planted
    # AGENTS.md/CLAUDE.md, endpoint overrides and MCP drift. Registered with
    # the installer (the #1398/#1421 lesson).
    ("agent-trust-audit", "# ccc-node:agent-trust-audit", "scripts/install-agent-trust-audit-cron.sh",
     "run scripts/install-agent-trust-audit-cron.sh --apply (hub node only)"),
    # t2-starvation-observe (#1421) is a seoseo-hub-only observation cron; like
    # cost-ledger before #1398 it landed without a registry entry and surfaced
    # as an unknown unmanaged marker on the 2026-09-02 evening sweep.
    ("t2-starvation-observe", "# ccc-node:t2-starvation-observe",
     "scripts/install-t2-starvation-observe-cron.sh",
     "run scripts/install-t2-starvation-observe-cron.sh --apply (seoseo hub only)"),
    ("nunchi", "# nunchi:#816", "scripts/install-nunchi.sh",
     "run scripts/install-nunchi.sh --apply with the node's original provider/audience flags"),
    # timed-test-deadline-scan (#1870) reports timed tests whose KST end
    # datetime passed with no verdict. Registered in the same commit that adds
    # the installer, unlike cost-ledger (#1398) and t2-starvation-observe
    # (#1421), which both surfaced as unknown unmanaged markers on a fleet
    # sweep before anyone noticed they were missing here.
    ("timed-test-deadline-scan", "# ccc-node:timed-test-deadline-scan",
     "scripts/install-timed-test-deadline-scan-cron.sh",
     "run scripts/install-timed-test-deadline-scan-cron.sh --apply "
     "(needs ~/.claude/timed-test-deadline-scan.repos; the scan exits 3 until it exists)"),
    # timed-followup-scan (#2324): the same scanner in --mode followup, from
    # its own installer so it never replaces the expired entry and keeps its
    # own install record. The marker is not a prefix-extension of the
    # deadline-scan marker: rows here match markers as substrings.
    ("timed-followup-scan", "# ccc-node:timed-followup-scan",
     "scripts/install-timed-followup-scan-cron.sh",
     "run scripts/install-timed-followup-scan-cron.sh --apply "
     "(reads ~/.claude/timed-test-deadline-scan.repos; the scan exits 3 until it exists)"),
    # timed-relative-scan (#2544): --mode relative, from its own installer for
    # the same reasons as timed-followup-scan; no marker is a substring of
    # another.
    ("timed-relative-scan", "# ccc-node:timed-relative-scan",
     "scripts/install-timed-relative-scan-cron.sh",
     "run scripts/install-timed-relative-scan-cron.sh --apply "
     "(reads ~/.claude/timed-test-deadline-scan.repos; the scan exits 3 until it exists)"),
    # skill-promotion-results (#2239): the publisher's 15-minute
    # `collect --results-only` lane, previously an ad-hoc crontab line nobody
    # rendered. Registered in the same commit as the installer.
    ("skill-promotion-results", "# ccc-node:skill-promotion-results",
     "scripts/install-skill-promotion-results-cron.sh",
     "run scripts/install-skill-promotion-results-cron.sh --apply (publisher only)"),
    # dns-health-watch (#2937): Termux-only 5-minute watch for the Android
    # system resolver failing while raw DNS works (VPN-DNS stall). Registered
    # in the same commit as the installer.
    ("dns-health-watch", "# ccc-node:dns-health-watch",
     "scripts/install-termux-dns-health-watch-cron.sh",
     "run scripts/install-termux-dns-health-watch-cron.sh --apply (Termux nodes only)"),
)
# Managed markers that carry no generation stamp by design: the installers'
# block guards are exact-match parsed by the shared block awk (#1077).
CRON_AUX_MARKERS = (
    "# ccc-node:autosave-schedule:begin",
    "# ccc-node:autosave-schedule:end",
    "# ccc-node:memory-refresh:begin",
    "# ccc-node:memory-refresh:end",
    "# ccc-node:pr-status-poll:begin",
    "# ccc-node:pr-status-poll:end",
    "# ccc-node:cost-ledger:begin",
    "# ccc-node:cost-ledger:end",
    "# ccc-node:fleet-skills-sync:begin",
    "# ccc-node:fleet-skills-sync:end",
    "# ccc-node:tunnel-audit:begin",
    "# ccc-node:tunnel-audit:end",
    "# ccc-node:agent-trust-audit:begin",
    "# ccc-node:agent-trust-audit:end",
    "# ccc-node:t2-starvation-observe:begin",
    "# ccc-node:t2-starvation-observe:end",
    "# ccc-node:timed-test-deadline-scan:begin",
    "# ccc-node:timed-test-deadline-scan:end",
    "# ccc-node:timed-followup-scan:begin",
    "# ccc-node:timed-followup-scan:end",
    "# ccc-node:timed-relative-scan:begin",
    "# ccc-node:timed-relative-scan:end",
    "# ccc-node:skill-promotion-results:begin",
    "# ccc-node:skill-promotion-results:end",
    "# ccc-node:dns-health-watch:begin",
    "# ccc-node:dns-health-watch:end",
)
# Hand-installed markers the repo documents but no installer renders: the
# self-update and live-backups schedule lines are operator-placed by design
# (docs/self-update.md, ccc-live-backups-rotate.sh header), so they are
# surfaced as 정상 with their labels, not flagged — a permanent 경고 on every
# correctly-configured node would train operators to ignore the class.
CRON_KNOWN_UNMANAGED_MARKERS = (
    "# ccc-node:self-update",
    "# ccc-node:live-backups-rotate",
    # Documented hand-installed lanes that the 2026-09-02 fleet sweep still
    # flagged after #1079 landed (docs/doctor.md "hand-installed markers"):
    # the skill-promotion nightly collect / weekly drop-report (seoseo, hub
    # only), the skill-review gate simulation (per-node opt-in), and two
    # operator-owned node-local monitors.
    "# ccc-node:skill-promotion-collect",
    "# ccc-node:skill-promotion-drop-report",
    "# ccc-node:gate-sim",
    "# ccc-node:kimi-mail-monitor",
    "# ccc-node:wiki-log-rotation-reminder",
)
CRON_MARKER_RE = re.compile(r"# (?:ccc-node:[A-Za-z0-9:-]+|nunchi:[A-Za-z0-9#:-]+)")
CRON_GEN_RE = re.compile(r"\bgen=(h_[0-9a-f]{12})\b")
CRON_GEN_FULL_RE = re.compile(r"h_[0-9a-f]{12}")
# Managed-unit bookkeeping lines (#1077): `# ccc-node:<lane>:begin` / `:end`.
# They carry the lane marker as a substring but are not entries.
CRON_BLOCK_MARKER_RE = re.compile(r"# ccc-node:[A-Za-z0-9-]+:(?:begin|end)\s*$")


def load_owner_only_json(path: Path, *, max_bytes: int) -> dict[str, Any]:
    """Read one small owner-only JSON file without following link races."""

    try:
        raw, _ = _secure_fs.read_owner_only_bytes(
            path,
            max_bytes=max_bytes,
            owner_id=os.getuid(),
            exact_mode=0o600,
            require_nonempty=True,
        )
    except _secure_fs.SecureFsError:
        raise ValueError("unsafe owner-only JSON state") from None
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("owner-only JSON state is not an object")
    return value
# Host Claude login check (#2397): the credentials file is a few hundred bytes;
# long-lived setup-token logins warn this many days before their 1-year expiry.
CLAUDE_CREDENTIALS_MAX_BYTES = 64 * 1024
CLAUDE_TOKEN_EXPIRY_WARN_DAYS = 30
# /login chains end at refreshTokenExpiresAt (~4 weeks after login, never
# extended by rotation): 경고 a week ahead, 수동필요 (alerting) two days ahead.
CLAUDE_CHAIN_WARN_DAYS = 7
CLAUDE_CHAIN_MANUAL_DAYS = 2
CODEX_PROBE_TIMEOUT_SECONDS = 5.0
CODEX_PROBE_TIMEOUT_MAX_SECONDS = 10.0
# Every subprocess the doctor spawns is bounded (#1481). A wedged `git
# describe` (stale index lock, hung credential helper) or a `tar` on a stalled
# mount used to hang the whole diagnosis, and doctor runs under cron and
# self-update's check.sh where nothing would ever kill it. Probes take the
# short bound; backup/restore archives of ~/.claude take a longer one because
# they genuinely stream data. CCC_DOCTOR_SUBPROCESS_TIMEOUT overrides both
# (the test suite uses it to keep the hang fixtures fast).
SUBPROCESS_TIMEOUT_SECONDS = 30.0
ARCHIVE_TIMEOUT_SECONDS = 120.0


def subprocess_timeout(default: float = SUBPROCESS_TIMEOUT_SECONDS) -> float:
    """Seconds to allow a doctor subprocess; env override, never below 0.1s."""
    value = os.environ.get("CCC_DOCTOR_SUBPROCESS_TIMEOUT", "")
    try:
        timeout = float(value) if value else default
    except ValueError:
        return default
    return max(timeout, 0.1)


def atomic_write_bytes(dst: Path, payload: bytes, mode: int) -> None:
    """Replace ``dst`` through a same-directory temp file and rename (#1481).

    Mirrors setup.sh's atomic_install: a reader that opens settings.json or a
    hook mid-repair sees either the old or the new file, never a truncated one,
    and the temp file is removed on any failure. ``mode`` is applied to the temp
    file before the rename so the target never flips permissions. A symlinked
    destination is written through to its target so the link itself survives.
    """
    _secure_fs.atomic_write_bytes(dst, payload, mode=mode, resolve_symlink=True)


_CANONICAL_PATHS: Any = None
_CANONICAL_PATHS_TRIED = False


def canonical_paths_module() -> Any:
    """setup.sh's canonical-path rewrite, loaded from scripts/lib.

    Loaded by file path rather than import: scripts/lib is not a package, and
    mutating sys.path in a diagnostic tool risks shadowing later imports.
    Returns None when the checkout is incomplete, so callers fall back to a
    byte-exact comparison instead of guessing at the transform.
    """
    global _CANONICAL_PATHS, _CANONICAL_PATHS_TRIED
    if _CANONICAL_PATHS_TRIED:
        return _CANONICAL_PATHS
    _CANONICAL_PATHS_TRIED = True
    source = Path(__file__).resolve().parent / "lib" / "canonical_paths.py"
    try:
        spec = importlib.util.spec_from_file_location("_ccc_canonical_paths", source)
        if spec is not None and spec.loader is not None:
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _CANONICAL_PATHS = module
    except Exception:
        _CANONICAL_PATHS = None
    return _CANONICAL_PATHS


@dataclass
class Row:
    klass: str
    item: str
    status: str
    action: str


def _split_degraded_log(path: Path, max_age_days: int) -> tuple[int, int, str]:
    """(recent, old, latest_recent) lines of a degraded log (#3061 C).

    A line older than ``max_age_days`` (by its leading ISO timestamp) is history:
    it is counted but must not keep a check in 경고 for months and hide the
    verdicts behind it. A line without a readable timestamp counts as recent.
    """
    if path.is_symlink() or not path.is_file():
        return 0, 0, ""
    recent = old = 0
    latest = ""
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            age = _iso_age_days(stripped.split()[0])
            if age is not None and age >= max_age_days:
                old += 1
            else:
                recent += 1
                latest = stripped
    return recent, old, latest


def _newest_ledger_stamp(path: Path) -> str | None:
    """Newest `ts` in a JSONL ledger, or None when it holds no usable row.

    Corrupt lines are skipped rather than fatal: one bad append must not blind
    the check to every good record around it.
    """
    newest: str | None = None
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            stamp = row.get("ts")
            if isinstance(stamp, str) and (newest is None or stamp > newest):
                newest = stamp
    return newest


def _iso_age_days(stamp: str) -> int | None:
    """Whole days between a `YYYY-MM-DDTHH:MM:SSZ` stamp and now, or None.

    Returns None rather than 0 for anything unparsable, so a malformed stamp
    reads as "cannot tell" instead of "brand new" — the latter would silently
    suppress a stale-condition warning.
    """
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})Z", stamp or "")
    if match is None:
        return None
    try:
        then = datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return max(0, int((now - then).total_seconds() // 86400))


# Feed script -> lane name, in the order install-nunchi.sh `status` tests them
# (#1698 added danso). Kept as data next to the doctor's other cron parsing so
# adding a lane is one line in both places rather than a new elif chain here.
_NUNCHI_FEED_LANES: tuple[tuple[str, str], ...] = (
    (r"codex-feed\.sh", "codex"),
    (r"piri-feed\.sh", "piri"),
    (r"danso-feed\.sh", "danso"),
    (r"ingest-cron\.sh", "claude"),
)


def _configured_nunchi_lane(cron: str) -> str:
    """Return the nunchi feed lane wired in the managed cron, or 'none'."""
    for pattern, lane in _NUNCHI_FEED_LANES:
        if re.search(pattern, cron):
            return lane
    return "none"


def _resolved(path: str) -> Path:
    with contextlib.suppress(OSError, RuntimeError):
        return Path(path).expanduser().resolve()
    return Path(path)


def _active_cron_text(text: str) -> str:
    """crontab text without its comment-only lines (#2845).

    A line an operator disabled with a leading ``#`` (for example an old
    ``#unified-20261014# … CCC_NUNCHI_AUDIENCE_SCOPED=1 …`` entry) is not
    configuration. Matching the raw ``crontab -l`` text made such a line read
    as an active audience-scoped lane: a false DEFECT on nodes whose live lane
    was healthy, and an early return that could hide a real scope mismatch.
    Trailing markers on active lines (``… # nunchi:#816``) are kept.
    """
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


# The only keys the doctor ever reads out of a running bridge's environment
# (#2845). Neighbouring values can be credentials, so nothing else is kept.
BRIDGE_PROCESS_ENV_KEYS: tuple[str, ...] = (
    "CCC_BRIDGE_MEMORY_MODE",
    "CCC_BRIDGE_MEMORY_AUDIENCE_ROOT",
    "BOT_DATA_DIR",
    # Claude web MCP check (#3015): a mode name and a provider name, never a
    # credential. CCC_BRIDGE_FIRECRAWL_API_KEY is deliberately NOT listed.
    "CCC_BRIDGE_WEB_MCP_MODE",
    "CCC_AGENT_PROVIDER",
)

# Web MCP servers the bridge's curated mode injects into every Claude session
# (bridge/core/web_mcp.py build_curated_web_mcp), by CCC_BRIDGE_WEB_MCP_MODE.
BRIDGE_WEB_MCP_SERVERS: dict[str, frozenset[str]] = {
    "searxng-firecrawl": frozenset({"searxng", "firecrawl"}),
    "firecrawl": frozenset({"firecrawl"}),
}
# Fallback when the installed web-reader agent cannot be read: the servers
# claude/agents/web-reader.md names in `tools:` (#2894).
WEB_READER_DEFAULT_SERVERS: frozenset[str] = frozenset({"firecrawl", "searxng", "context7"})
# Servers web-reader names only for a fallback read (#3106) or a supplementary
# path (phone-search, #3206). They are opt-in per node, and a node without them
# keeps reading through the servers above, so their absence is never a finding.
WEB_READER_OPTIONAL_SERVERS: frozenset[str] = frozenset({"fleet-browser", "phone-search"})


def _environ_subset(entries: list[str]) -> dict[str, str]:
    """``KEY=value`` entries reduced to ``BRIDGE_PROCESS_ENV_KEYS`` (#2845)."""
    keep: dict[str, str] = {}
    for entry in entries:
        key, sep, value = entry.partition("=")
        if sep and key in BRIDGE_PROCESS_ENV_KEYS:
            keep[key] = value
    return keep


def _dotenv_value(path: Path, key: str) -> str | None:
    """Last ``KEY=value`` for one key in a dotenv file (never sourced), or None."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return None
    value = None
    pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(key)}\s*=\s*(.*)$")
    for line in lines:
        match = pattern.match(line)
        if match:
            raw = re.sub(r"\s+#.*$", "", match.group(1)).strip()
            if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
                raw = raw[1:-1]
            value = raw or None
    return value


_SIDECAR_SCOPE_RE = re.compile(r"shared|private-[0-9a-f]{32}")


def _count_claude_sidecars(root: Path | None) -> tuple[int, int]:
    """(sidecar names, parsed valid records up to the first) under canonical scopes.

    Validation mirrors the collector (claude-audience-feed.py): schema,
    provider, filename == session_id and a kind/scope that match the directory.
    Stops parsing at the first valid record; body-free.
    """
    count = valid = 0
    if root is None or not root.is_absolute() or not root.is_dir():
        return 0, 0
    with contextlib.suppress(OSError):
        for child in sorted(root.iterdir()):
            if not _SIDECAR_SCOPE_RE.fullmatch(child.name):
                continue
            mdir = child / "claude" / "session-map"
            if mdir.is_symlink() or not mdir.is_dir():
                continue
            kind = "shared" if child.name == "shared" else "private"
            for entry in mdir.iterdir():
                if entry.name.startswith(".") or not entry.name.endswith(".json"):
                    continue
                count += 1
                if valid or entry.is_symlink() or not entry.is_file():
                    continue
                with contextlib.suppress(OSError, ValueError):
                    if entry.stat().st_size > 4096:
                        continue
                    data = json.loads(entry.read_text())
                    if (
                        isinstance(data, dict)
                        and data.get("schema") == "ccc.claude.session-audience.v1"
                        and data.get("provider") == "claude"
                        and data.get("session_id") == entry.name[: -len(".json")]
                        and data.get("memory_audience") == kind
                        and data.get("memory_scope") == child.name
                    ):
                        valid = 1
    return count, valid


def _nunchi_lane_scoped(cron: str) -> bool:
    return re.search(r"\bCCC_NUNCHI_AUDIENCE_SCOPED=1\b", cron) is not None


def _claude_scoped_nunchi_lane(cron: str, configured: str, runtime: str) -> bool:
    """True for an audience-scoped nunchi cron on a Claude lane or runtime (#1921)."""
    return _nunchi_lane_scoped(cron) and "claude" in {configured, runtime}


def _danso_lane_fix(root: str | None) -> str:
    """How a Danso bridge gets facts instead of a lane that cannot fill (#3372)."""
    return (
        "replace it with scripts/install-nunchi.sh --apply --danso --audience-scoped "
        f"{root or '<absolute-memory-audience-root>'} (it mirrors what the bridge extracts, "
        "so CCC_MEMORY_DISTILL_PROVIDER=danso must be on; --verbatim-backend gotgan "
        "--danso-state-dir <dir> keeps conversation search), or remove it with --remove; "
        "quarantine the node-wide store (docs/memory.md 'Re-scoping a non-scoped lane'); "
        "audience-less worker sessions are not collected (#3251)"
    )


def _gotgan_only_lane(cron: str, nunchi_home: Path) -> tuple[str, str, Path] | None:
    """``(kind, source path, status file)`` when gotgan is the only verbatim store, else None.

    The store is resolved like ``nunchi.py`` does: env, then the installer's file.
    """
    backend = os.environ.get("CCC_NUNCHI_VERBATIM_BACKEND", "").strip()
    if not backend:
        with contextlib.suppress(OSError, UnicodeDecodeError):
            backend = (nunchi_home / "verbatim-backend").read_text(encoding="utf-8").strip()
    if backend.lower() != "gotgan":
        return None
    line = re.search(r"gotgan-refresh\.sh\s+\w+\s+(.+?)\s*>>", cron)
    status = os.environ.get("CCC_NUNCHI_GOTGAN_STATUS") or nunchi_home / "gotgan-refresh.status.json"
    return "gotgan", line.group(1).strip("\"' ") if line else "(none)", Path(status)


# --- worker Claude CLI version floor (a2a-nexus#2275) -------------------------
# A worker model pin can require a newer Claude Code than the node runs; the API
# then answers every task with a 400 ("Claude Code X does not support this
# model; version Y or newer is required.") and the lane fails silently. The
# per-model floors are data, not code: scripts/lib/claude-cli-model-floor.json.
CLI_FLOOR_TABLE_PATH = Path(__file__).resolve().parent / "lib" / "claude-cli-model-floor.json"
WORKER_ENV_FILE_DEFAULT = "/etc/default/a2a-hermes-worker"
# The worker env file carries secrets; only these keys are ever read out of it.
WORKER_MODEL_KEYS: tuple[str, ...] = (
    "A2A_CLAUDE_MODEL",
    "A2A_CLAUDE_CODE_RUNTIME_MODEL",
    "A2A_OPENCLAW_MODEL",
    "A2A_OPENCLAW_ANALYSIS_MODEL",
    "A2A_HERMES_DEFAULT_MODEL",
    "WORKER_IMPLEMENTATION_MODEL_TIER",
)
WORKER_ENV_READ_KEYS: frozenset[str] = frozenset(
    (*WORKER_MODEL_KEYS, "A2A_DOCKER_RUNNER_IMAGE", "A2A_DOCKER_RUNNER_ENABLED", "A2A_CLAUDE_CODE_BIN", "CLAUDE_BIN")
)
RUNNER_CLI_PACKAGE_LABEL = "org.openclaw.a2a-docker-runner.claude.package"
RUNNER_CLI_ENTRYPOINT = "/usr/local/bin/claude"
CLI_VERSION_PROBE_TIMEOUT_SECONDS = 10.0
RUNNER_RUN_PROBE_TIMEOUT_SECONDS = 20.0
_SEMVER_RE = re.compile(r"(?<![\d.])(\d+)\.(\d+)\.(\d+)(?![\d])")
_IMAGE_TAG_CLI_RE = re.compile(r"claude-(\d+\.\d+\.\d+)(?![\d.])")


def parse_cli_version(text: str) -> tuple[int, int, int] | None:
    """First X.Y.Z in ``text`` as an int tuple (so 2.1.280 > 2.1.28), or None."""
    match = _SEMVER_RE.search(text or "")
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def format_cli_version(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in version)


def normalize_model_id(raw: str) -> str:
    """``anthropic/Claude-Opus-5-5[1m]`` -> ``claude-opus-5-5``."""
    value = raw.strip().strip("\"'").strip().lower()
    value = value.rsplit("/", 1)[-1]
    return re.sub(r"\[[^\]]*\]$", "", value).strip()


def load_cli_floor_table(path: Path) -> dict[str, tuple[int, int, int]]:
    """Normalized model id -> minimum CLI version. Malformed rows are skipped."""
    data = json.loads(path.read_text(encoding="utf-8"))
    floors = data.get("floors") if isinstance(data, dict) else None
    out: dict[str, tuple[int, int, int]] = {}
    if not isinstance(floors, dict):
        return out
    for model, row in floors.items():
        minimum = row.get("min_cli") if isinstance(row, dict) else None
        version = parse_cli_version(minimum) if isinstance(minimum, str) else None
        if version is not None:
            out[normalize_model_id(str(model))] = version
    return out


def read_env_file_keys(path: Path, keys: frozenset[str]) -> dict[str, str]:
    """Allowlisted ``KEY=VALUE`` pairs from a systemd EnvironmentFile.

    Values outside ``keys`` are never retained. Like systemd, only a line that
    starts with ``#``/``;`` is a comment — an inline ``#`` stays in the value,
    because that is the value the worker process actually receives.
    """
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped[0] in "#;":
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export "):].lstrip()
        key, sep, value = stripped.partition("=")
        key = key.strip()
        if not sep or key not in keys:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key] = value
    return out


# Retired memory layers described as *current* in node-owned guidance (#2238).
# setup.sh seeds ~/.claude/CLAUDE.md and the MEMORY.md files once and never
# overwrites them, so nodes seeded before the Honcho retirement (2026-09-01,
# #1436) kept telling every session to recall from Honcho. The patterns live in
# ccc_memory_guidance so `setup.sh --refresh-guidance` reuses the exact same
# detection instead of a second copy that could drift.
_STALE_MEMORY_READ_LIMIT = STALE_MEMORY_READ_LIMIT
# #2306: distill journal scan for terminal snapshot refusals.
_SNAPSHOT_REFUSAL_WINDOW_SECONDS = 7 * 86400
_SNAPSHOT_REFUSAL_MAX_FILES = 500
# (journal dir relative to the served project root, label in the status row).
# #2308: danso journals carry their own label so a danso refusal is not read as
# a Claude one.
_SNAPSHOT_REFUSAL_JOURNALS = (
    (".telegram_bot/distill-journal", "telegram_bot"),
    (".ccc-matrix/distill-journal", "ccc-matrix"),
    (".ccc-hande/distill-journal", "ccc-hande"),
    (".telegram_bot/danso-distill-journal", "telegram_bot/danso"),
    (".ccc-matrix/danso-distill-journal", "ccc-matrix/danso"),
    (".ccc-hande/danso-distill-journal", "ccc-hande/danso"),
)


def _read_regular_text(path: Path) -> str | None:
    """Read a regular file without following a symlink or blocking on a FIFO.

    Returns ``None`` when ``path`` is not a regular file (#2308) — swapped
    after the scandir type check; the bridge's journal never reads such an
    entry as a job either. Any other ``OSError`` propagates to the caller.
    """
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        # ELOOP: O_NOFOLLOW hit a symlink; ENXIO: a Unix socket; EISDIR: a
        # directory on platforms that refuse O_RDONLY on one. None is a job.
        if error.errno in (errno.ELOOP, errno.ENXIO, errno.EISDIR):
            return None
        raise
    try:
        # Check the type on the raw descriptor: fdopen() raises IsADirectoryError
        # for a directory before the ``with`` owns the fd, which leaked it.
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        handle = os.fdopen(fd, "rb")
        fd = -1  # owned by the file object from here on
        with handle:
            return handle.read().decode("utf-8")
    finally:
        if fd >= 0:
            os.close(fd)


# #2323: hook wiring left in an account that does not run the harness. The
# retired root lane on one node kept a 09-11 settings.json with 17 hooks and no
# update path; once a root Claude login was issued, root sessions fired them.
_FOREIGN_SETTINGS_NAMES = ("settings.json", "settings.local.json")
_FOREIGN_SETTINGS_READ_LIMIT = 1 << 20


def _read_regular_bounded(path: Path, limit: int) -> bytes | None:
    """Read at most ``limit`` bytes of a regular file, never following a symlink.

    Same open discipline as :func:`_read_regular_text` (the file may belong to
    another account, so a symlink or FIFO planted there is never followed or
    blocked on). ``None`` means "not a regular file". A file larger than
    ``limit`` raises ``OSError(EFBIG)``; any other ``OSError`` propagates.
    The type is checked with ``lstat`` before ``open`` too, so a device node is
    never opened (opening one can have side effects when the doctor is root).
    """
    if not stat.S_ISREG(os.lstat(path).st_mode):
        return None
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENXIO, errno.EISDIR):
            return None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        handle = os.fdopen(fd, "rb")
        fd = -1
        with handle:
            payload = handle.read(limit + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(payload) > limit:
        raise OSError(errno.EFBIG, "settings file over the read limit", str(path))
    return payload


_HOOK_EVENT_NAME = re.compile(r"[A-Za-z]{1,40}")
_HOOK_EVENT_SHOWN_MAX = 8


def hook_wiring_counts(data: Any) -> dict[str, int]:
    """Hook commands wired per event in a Claude settings document.

    Counts ``hooks.<Event>[].hooks[]`` entries only; never returns command text.
    An event whose matchers carry no hook entry is not wiring and is omitted,
    and ``"disableAllHooks": true`` means nothing fires, so nothing counts.
    Keys are the other account's data: render them with
    :func:`describe_hook_events`, never verbatim.
    """
    if not isinstance(data, dict) or data.get("disableAllHooks") is True:
        return {}
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return {}
    counts: dict[str, int] = {}
    for event, matchers in hooks.items():
        if not isinstance(matchers, list):
            continue
        total = 0
        for matcher in matchers:
            inner = matcher.get("hooks") if isinstance(matcher, dict) else None
            if isinstance(inner, list):
                total += sum(1 for entry in inner if isinstance(entry, dict))
        if total:
            counts[str(event)] = total
    return counts


def describe_hook_events(counts: dict[str, int]) -> str:
    """Event names safe to print: plain ASCII words only, capped.

    Anything else (newlines, ``|``, escapes, long strings) could forge report
    rows or carry text out of another account, so it is only counted.
    """
    names = sorted(name for name in counts if _HOOK_EVENT_NAME.fullmatch(name))
    other = len(counts) - len(names)
    shown = names[:_HOOK_EVENT_SHOWN_MAX]
    if len(names) > len(shown):
        other += len(names) - len(shown)
    if other:
        shown.append(f"other={other}")
    return ",".join(shown)


# Always-on injection budget (#2384). Text a provider loads into EVERY session
# whether or not the task needs it, capped per provider — values borrowed from
# google-research/harness2 (OpenCode surface 24,000 chars; Codex surface 8,000
# chars, since AGENTS.md is injected whole every turn). Draft caps: tune after
# fleet measurement, or override per node with CCC_ALWAYS_ON_MAX_CHARS.
ALWAYS_ON_MAX_CHARS = {"claude": 24_000, "codex": 8_000}
# A source past this is reported by size alone, never slurped into memory.
ALWAYS_ON_READ_MAX_BYTES = 1 << 20
# Mirrors scripts/ccc_codex_memory.py BEGIN_MARKER/END_MARKER (pinned equal by
# ccc_doctor_always_on_test.py) so doctor need not import the materializer.
CODEX_MEMORY_BEGIN_MARKER = "<!-- ccc-node:codex-memory:begin -->"
CODEX_MEMORY_END_MARKER = "<!-- ccc-node:codex-memory:end -->"


@dataclass
class AlwaysOnSource:
    """One always-on source: what it costs and where to cut it."""

    name: str
    chars: int
    nbytes: int
    # measured | estimated | absent | not-wired | no-file | oversized
    state: str
    hint: str = ""


def _always_on_bytes(path: Path) -> bytes | None:
    """Bytes of a regular file (symlinks followed, as the harness does), or None.

    Bounded: a file past ALWAYS_ON_READ_MAX_BYTES returns only its first
    ALWAYS_ON_READ_MAX_BYTES + 1 bytes, which the caller reports as oversized.
    """
    try:
        resolved = path.resolve()
        if not resolved.is_file():
            return None
        with open(resolved, "rb") as handle:
            return handle.read(ALWAYS_ON_READ_MAX_BYTES + 1)
    except OSError:
        return None


def _always_on_source(name: str, data: bytes | None, hint: str, state: str = "measured") -> AlwaysOnSource:
    if data is None:
        return AlwaysOnSource(name, 0, 0, "absent", hint)
    if len(data) > ALWAYS_ON_READ_MAX_BYTES:
        return AlwaysOnSource(name, len(data), len(data), "oversized", hint)
    return AlwaysOnSource(name, len(data.decode("utf-8", "replace")), len(data), state, hint)


# load-tools.sh appends the repo-managed fleet notes to the node's cheatsheet
# unless they are switched off or the two together would pass this many bytes
# (#2858) — mirror that here so the row measures what the hook injects.
TOOLS_FLEET_NOTES_MAX_BYTES = 9500
# Warn while the notes still load but the next growth may push them out (#3228).
TOOLS_FLEET_NOTES_MIN_ROOM_BYTES = 1000


def _tools_cheatsheet_bytes(hooks_dir: Path) -> bytes | None:
    """What load-tools.sh injects: the cheatsheet, plus the fleet notes when it appends them."""
    cheat = _always_on_bytes(hooks_dir / "tools-cheatsheet.md")
    if cheat is None or _env_disabled("CCC_TOOLS_FLEET_NOTES", "1"):
        return cheat
    notes = _always_on_bytes(hooks_dir / "lib" / "tools-fleet-notes.txt")
    if not notes:
        return cheat
    # The hook reads both through `$(cat …)`, which drops trailing newlines.
    body, extra = cheat.rstrip(b"\n"), notes.rstrip(b"\n")
    if not extra or len(body) + len(extra) + 2 > TOOLS_FLEET_NOTES_MAX_BYTES:
        return cheat
    return body + b"\n\n" + extra


def _env_byte_cap(name: str, default: int) -> int:
    """load-memory.sh byte cap from the environment; 0 means uncapped there."""
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw.isdigit() else default


def _env_disabled(name: str, default: str) -> bool:
    """Same falsy set as hook-common.sh is_disabled."""
    return os.environ.get(name, default) in {"0", "false", "FALSE", "off", "OFF", "no", "NO"}


def always_on_cut_plan(sources: list[AlwaysOnSource], over: int) -> str:
    """Reason sentence for an over-cap budget: which sources to cut, by how much.

    Largest first, so the sentence names the biggest lever before the small
    ones — the shape a rewrite loop can retry against.
    """
    remaining = over
    cuts: list[str] = []
    for source in sorted(sources, key=lambda s: s.chars, reverse=True):
        if remaining <= 0 or source.chars <= 0:
            continue
        take = min(remaining, source.chars)
        remaining -= take
        where = f"; {source.hint}" if source.hint else ""
        cuts.append(f"{source.name} -{take:,} (of {source.chars:,}{where})")
    return (
        f"cut {over:,} chars, largest first: " + ", ".join(cuts)
        + " — before adding always-on text, move it to a skill/script/hook (docs/harness.md)"
    )


_EMPTY_SNAPSHOT_SUCCESS_STATUSES = frozenset({"snapshot_done", "extraction_done"})


def _is_empty_snapshot_success(job: dict[str, Any]) -> bool:
    """True for a job that "succeeded" on a zero-byte snapshot (#2316).

    Extraction accounting records the snapshot size per attempt; a job is an
    empty success when every recorded attempt saw 0 bytes. Jobs without
    accounting (snapshot_done awaiting extraction, or older journals) fall back
    to the stored snapshot's byte_count.
    """
    if job.get("status") not in _EMPTY_SNAPSHOT_SUCCESS_STATUSES:
        return False
    accounting = job.get("extraction_accounting")
    if isinstance(accounting, list) and accounting:
        sizes = [entry.get("snapshot_bytes") if isinstance(entry, dict) else None for entry in accounting]
        return all(type(size) is int and size == 0 for size in sizes)
    snapshot = job.get("snapshot")
    return isinstance(snapshot, dict) and type(snapshot.get("byte_count")) is int and snapshot["byte_count"] == 0


def claude_project_slug(project_root: Path) -> str:
    """Mirror of bridge/core/conversation_paths.claude_project_dir_name."""
    return str(project_root).replace("/", "-").replace("_", "-").replace(".", "-")


# --- GitHub account placement (#3089) ----------------------------------------
# Token values are read only to compare them in memory (sha256); neither a token
# nor its hash is ever returned to a row, logged or written anywhere.
_GH_ACCOUNT_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_GH_ENV_TOKEN = re.compile(r"^\s*(?:export\s+)?(?:GH_TOKEN|GITHUB_TOKEN)\s*=\s*(.*)$")
_GH_ENV_TOKEN_FILE = re.compile(
    r"^\s*(?:export\s+)?A2A_DOCKER_RUNNER_GITHUB_TOKEN_FILE\s*=\s*(.*)$"
)
_GH_BACKUP_NAME = re.compile(r"\.bak|\.pre-|backup|~$", re.IGNORECASE)
_GH_PLACEMENT_MAX_FILES = 200
_GH_PLACEMENT_MAX_BYTES = 65536
GH_UNKNOWN_ACCOUNT = "unknown-token"


def _gh_token_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()


def _gh_unquote(raw: str) -> str:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        raw = raw[1:-1]
    return raw.strip()


def _gh_hosts_accounts(text: str) -> list[tuple[str, str]]:
    """``(account, token digest)`` pairs of a gh ``hosts.yml``; never a token.

    Multi-account files nest each account under ``users:`` and mirror the
    active one at host level; a legacy single-account file has only the
    host-level ``user:`` + ``oauth_token:``. Parsed by indentation so the
    doctor needs no YAML library.
    """
    nested: list[tuple[str, str]] = []
    users_indent: int | None = None
    account: str | None = None
    account_indent = 0
    top_user: str | None = None
    top_token: str | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        indent = len(line) - len(line.lstrip(" "))
        key, _, raw = stripped.partition(":")
        key, value = key.strip(), _gh_unquote(raw)
        if users_indent is not None and indent <= users_indent:
            users_indent, account = None, None
        if key == "users" and not value:
            users_indent, account = indent, None
        elif users_indent is not None:
            if not value and (account is None or indent <= account_indent):
                account, account_indent = key, indent
            elif key == "oauth_token" and value and account and indent > account_indent:
                nested.append((account, _gh_token_digest(value)))
        elif key == "user" and value:
            top_user = value
        elif key == "oauth_token" and value:
            top_token = value
    if nested or top_token is None:
        return nested
    return [(top_user or "?", _gh_token_digest(top_token))]


def _gh_env_tokens(text: str) -> tuple[list[str], list[str]]:
    """Token digests and runner token-file paths named in a dotenv-style file."""
    digests: list[str] = []
    files: list[str] = []
    for line in text.splitlines():
        match = _GH_ENV_TOKEN.match(line)
        if match:
            value = _gh_unquote(re.sub(r"\s+#.*$", "", match.group(1)))
            if value and not value.startswith("/"):
                digests.append(_gh_token_digest(value))
            continue
        match = _GH_ENV_TOKEN_FILE.match(line)
        if match:
            path = _gh_unquote(re.sub(r"\s+#.*$", "", match.group(1)))
            if path.startswith("/"):
                files.append(path)
    return digests, files


def _gh_read_small(path: Path) -> str | None:
    """Text of a small regular file, or None (symlink, oversized, unreadable)."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > _GH_PLACEMENT_MAX_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _gh_hosts_kind(path: Path, home: Path) -> str:
    """Where a gh hosts file sits, as a fixed token (never the path)."""
    if path.name != "hosts.yml":
        return "gh-copy"
    if path.parent.name != "gh":
        return "gh-profile"
    try:
        own = path.parent.parent.parent.resolve() == home.resolve()
    except OSError:
        own = False
    return "local-gh" if own else "other-user-gh"


def _printable(value: str, limit: int = 120) -> str:
    """Control-free, bounded rendering of a path/image value for a report row."""
    cleaned = "".join(ch if ch.isprintable() else "?" for ch in value)
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 3] + "..."


class Doctor:
    def __init__(self, repo: Path, claude_dir: Path, scope: str):
        self.repo = repo
        self.claude_dir = claude_dir
        self.settings = claude_dir / "settings.json"
        self.scope = scope
        self.rows: list[Row] = []
        self.counts = {"정상": 0, "경고": 0, "교정가능": 0, "수동필요": 0}
        self.mode = "unknown"
        self.provider = os.environ.get("CCC_AGENT_PROVIDER", "claude").strip().lower()
        self.readiness = "not-applicable"
        self.distill_readiness = "not-applicable"
        self.settings_valid = False
        self.current_settings: dict[str, Any] | None = None
        self._rewrite_pairs: dict[str, str] | None = None
        self._bridge_provider_state: tuple[str, str] | None = None
        # --strict: an over-cap always-on budget is 수동필요 (exit 1) instead
        # of 경고 (#2384). No other check reads it.
        self.strict = False
        self.always_on_line = ""

    def add(self, klass: str, item: str, status: str, action: str) -> None:
        self.rows.append(Row(klass, item, status, action))
        self.counts[klass] += 1

    def rewrite_pairs(self) -> dict[str, str]:
        """Canonical -> actual path substitutions setup.sh applied on this node."""
        if self._rewrite_pairs is None:
            module = canonical_paths_module()
            self._rewrite_pairs = (
                {} if module is None else module.rewrite_pairs(self.repo, self.claude_dir)
            )
        return self._rewrite_pairs

    def expected_installed_text(self, src: Path) -> str | None:
        """Template content as setup.sh would have installed it on this node.

        None means "no transform applies" — either the node uses the canonical
        paths, or the template is not decodable text — and the caller must fall
        back to a byte-exact comparison.
        """
        pairs = self.rewrite_pairs()
        if not pairs:
            return None
        module = canonical_paths_module()
        if module is None:
            return None
        try:
            return str(module.rewrite_text(src.read_text(encoding="utf-8"), pairs))
        except (OSError, UnicodeDecodeError):
            return None

    def installed_matches_source(self, src: Path, dst: Path) -> bool:
        """True when the installed file is what setup.sh would install here.

        Byte-exact for canonical installs; for every other install the template
        is compared through setup.sh's canonical-path rewrite, so a correctly
        installed /root/ccc-node or Termux node is not reported as drifted.
        """
        expected = self.expected_installed_text(src)
        if expected is None:
            return filecmp.cmp(src, dst, shallow=False)
        try:
            return dst.read_text(encoding="utf-8") == expected
        except (OSError, UnicodeDecodeError):
            return False

    def install_source_file(self, src: Path, dst: Path) -> None:
        """Install a template the same way setup.sh does, rewrite included.

        Atomic (temp + rename in the destination directory, #1481): a hook
        Claude Code fires between the truncate and the final write of a plain
        overwrite would have executed a half-written script.
        """
        expected = self.expected_installed_text(src)
        payload = src.read_bytes() if expected is None else expected.encode("utf-8")
        atomic_write_bytes(dst, payload, stat.S_IMODE(src.stat().st_mode))

    def check_canonical_rewrite(self) -> None:
        if canonical_paths_module() is None:
            self.add(
                "수동필요", "canonical path rewrite", "shared transform unreadable",
                "restore scripts/lib/canonical_paths.py in this checkout, then rerun",
            )
            return
        pairs = self.rewrite_pairs()
        if not pairs:
            self.add("정상", "canonical path rewrite", "not needed (canonical install paths)", "none")
            return
        detail = "; ".join(f"{old} -> {new}" for old, new in pairs.items())
        self.add("정상", "canonical path rewrite", f"installed copies rewritten ({detail})", "none")

    def hook_files(self) -> list[str]:
        """Deployable hook tree, walked from the repo — never a hand-kept list.

        Same rule as ccc_hook_tree_files (scripts/lib/harness-paths.sh), which
        setup.sh deploys from: whatever setup installs is what doctor watches, so
        a new hook cannot land outside doctor's view. Falls back to the historical
        list when the repo tree is unreadable.
        """
        root = self.repo / "claude" / "hooks"
        if not root.is_dir():
            return list(HOOK_FILES_FALLBACK)
        out: list[str] = []
        for path in root.rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            name = path.name
            if name in HOOK_TREE_SKIP_NAMES or name.endswith(HOOK_TREE_SKIP_SUFFIXES):
                continue
            out.append(f"hooks/{path.relative_to(root).as_posix()}")
        return sorted(out) or list(HOOK_FILES_FALLBACK)

    def a2a_role(self) -> str:
        """This node's opted-in A2A role, as setup.sh resolves it."""
        env = os.environ.get("CCC_A2A_ROLE", "").strip()
        if env:
            return env
        marker = self.claude_dir / "a2a-role"
        try:
            return marker.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return ""

    def frontends(self) -> set[str] | None:
        """Operator-owned frontend list (#2342), or None when not declared.

        ``CCC_FRONTENDS`` (comma/space separated) wins over
        ``~/.claude/frontends`` (one name per line, ``#`` comments). None keeps
        the legacy assumption that this node runs the Telegram bridge.
        """
        env = os.environ.get("CCC_FRONTENDS", "").strip()
        if env:
            text = env
        else:
            try:
                text = (self.claude_dir / "frontends").read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return None
        names: set[str] = set()
        for line in text.splitlines():
            names.update(re.split(r"[\s,]+", line.split("#", 1)[0].strip()))
        names.discard("")
        return names

    def telegram_retired(self) -> bool:
        declared = self.frontends()
        return declared is not None and "telegram" not in declared

    @staticmethod
    def retired_bridge_status_verdict(returncode: int, output: str) -> tuple[str, str, str]:
        """Verdict for a node whose frontend list retires Telegram (#2342).

        The Telegram probe still runs: a retired bridge that is alive again
        (a watchdog, boot script or restart command revived it) is drift.
        """
        if returncode == 0 and "Process: alive" in output:
            return (
                "경고",
                "telegram retired but running",
                "stop/disable the Telegram bridge, or add `telegram` to ~/.claude/frontends",
            )
        return "정상", "telegram retired (frontend list)", "none"

    def managed_tree_files(self) -> list[tuple[Path, str]]:
        """(repo source, installed relative path) for commands/agents/skills.

        Mirrors setup.sh's install rules so that what setup deploys is what
        doctor watches. Returns pairs rather than relative strings because the
        skills tree is sourced from two repo roots, only one of which lives
        under claude/.
        """
        out: list[tuple[Path, str]] = []

        # Plain `cp` into the harness root. settings.json is deliberately absent:
        # setup composes it from base + overlay, so it has its own JSON-semantic
        # checks above rather than a file comparison, and settings.local.json is
        # node-local (seeded only when missing).
        headless = self.repo / "claude" / "headless.sh"
        if headless.is_file():
            out.append((headless, "headless.sh"))

        commands_root = self.repo / "claude" / "commands"
        if commands_root.is_dir():
            for path in sorted(commands_root.glob("*.md")):
                if path.is_file():
                    out.append((path, f"commands/{path.name}"))

        agents_root = self.repo / "claude" / "agents"
        if agents_root.is_dir():
            worker = self.a2a_role() == "worker"
            for path in sorted(agents_root.glob("*.md")):
                if not path.is_file():
                    continue
                # The roster is deliberately absent on broker/unconfigured
                # nodes; reporting it missing there would be a false alarm.
                if path.name.startswith("a2a-") and not worker:
                    continue
                out.append((path, f"agents/{path.name}"))

        for root_rel in SKILL_SOURCE_ROOTS:
            root = self.repo / root_rel
            if not root.is_dir():
                continue
            for skill_dir in sorted(p for p in root.iterdir() if p.is_dir()):
                for path in sorted(skill_dir.rglob("*")):
                    if not path.is_file() or "__pycache__" in path.parts:
                        continue
                    rel_in_skill = path.relative_to(skill_dir).as_posix()
                    out.append((path, f"skills/{skill_dir.name}/{rel_in_skill}"))

        return out

    def scope_has(self, want: str) -> bool:
        parts = set(self.scope.split(","))
        if want == "settings":
            return "settings" in parts or "all" in parts
        if want == "hooks":
            return bool(parts & {"hooks", "files", "all"})
        if want == "output-styles":
            return bool(parts & {"output-styles", "files", "all"})
        return False

    def load_json(self, path: Path) -> Any:
        with path.open(encoding="utf-8") as fh:
            return json.load(fh)

    def json_ok(self, path: Path) -> bool:
        try:
            self.load_json(path)
            return True
        except Exception:
            return False

    def json_has_path(self, obj: Any, dotted: str) -> bool:
        cur = obj
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return False
            cur = cur[part]
        return True

    def harness_version(self) -> str:
        version = self.repo / "scripts" / "ccc-version.sh"
        if os.access(version, os.X_OK):
            try:
                # Invoked through an explicit bash, not as a bare executable:
                # the script's `#!/usr/bin/env bash` shebang cannot be resolved
                # on Termux (no /usr/bin/env), where direct exec raises ENOENT.
                out = subprocess.check_output(
                    ["bash", str(version)], env={**os.environ, "CCC_VERSION_REPO_DIR": str(self.repo)}, text=True, stderr=subprocess.DEVNULL,
                    timeout=subprocess_timeout(),
                ).strip()
                if out:
                    return out
            except subprocess.TimeoutExpired:
                self.note_timeout("ccc-version.sh")
            except Exception:
                pass  # fall through to git describe rather than giving up (#771)
        try:
            return subprocess.check_output(
                ["git", "-C", str(self.repo), "describe", "--tags", "--dirty", "--always"], text=True, stderr=subprocess.DEVNULL,
                timeout=subprocess_timeout(),
            ).strip()
        except subprocess.TimeoutExpired:
            self.note_timeout("git describe")
            return "unknown (timed out)"
        except Exception:
            return "unknown"

    def note_timeout(self, what: str, timeout: float | None = None) -> None:
        """Say on stderr that a bounded probe hit its limit (never silent, #1481)."""
        limit = subprocess_timeout() if timeout is None else timeout
        print(f"ccc-doctor: {what} timed out after {limit:g}s; treating as failed", file=sys.stderr)

    def run_archive(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any] | None:
        """Run a tar step under the archive bound; None means it timed out."""
        timeout = subprocess_timeout(ARCHIVE_TIMEOUT_SECONDS)
        try:
            return subprocess.run(args, timeout=timeout, check=False, **kwargs)
        except subprocess.TimeoutExpired:
            self.note_timeout(" ".join(args[:2]), timeout)
            return None

    def archive_step_ok(self, args: list[str], **kwargs: Any) -> bool:
        proc = self.run_archive(args, **kwargs)
        return proc is not None and proc.returncode == 0

    def diagnose(self) -> None:  # noqa: C901 -- #348 baseline hotspot
        if not self.settings.exists():
            self.add("수동필요", "settings.json", "missing", "run setup.sh from the repo after backing up ~/.claude; install mode cannot be inferred safely")
        elif not self.json_ok(self.settings):
            self.add("수동필요", "settings.json", "invalid JSON", "repair JSON manually or restore from backup")
        else:
            self.settings_valid = True
            self.current_settings = self.load_json(self.settings)
            has_session = self.json_has_path(self.current_settings, "hooks.SessionStart")
            # Mode detection keys off an overlay-owned event. PostToolUse
            # (audit) replaced PreToolUse here after TM-1306 removed the
            # semantic guard from the enforcement overlay.
            has_portable = self.json_has_path(self.current_settings, "hooks.PostToolUse")
            if has_session and has_portable:
                self.mode = "standalone"
            elif has_session and not has_portable:
                self.mode = "plugin"
            elif not has_session and has_portable:
                self.mode = "ambiguous"
            self.add("정상", "settings.json", f"valid JSON; mode: {self.mode}", "none")

        if self.settings_valid and self.current_settings is not None:
            if self.current_settings.get("outputStyle") == "ccc-report":
                self.add("정상", "outputStyle", "ccc-report", "none")
            else:
                self.add("교정가능", "outputStyle", "missing or not ccc-report", "restore settings from claude/settings.base.json")

            sl_cmd = str(self.current_settings.get("statusLine", {}).get("command", "") or "")
            if not sl_cmd:
                self.add("교정가능", "statusLine", "missing", "restore settings statusLine wiring")
            elif "statusline.sh" in sl_cmd:
                self.add("정상", "statusLine", sl_cmd, "none")
            else:
                self.add("교정가능", "statusLine", f"unexpected command: {sl_cmd}", "point statusLine at hooks/statusline.sh")

            for event in ("SessionStart", "PostCompact"):
                if self.json_has_path(self.current_settings, f"hooks.{event}"):
                    self.add("정상", f"hook wiring {event}", "present", "none")
                else:
                    self.add("교정가능", f"hook wiring {event}", "missing", "restore node-local hook wiring from settings.base.json")

            if self.mode == "standalone":
                # Overlay events post-TM-1306 (no PreToolUse guard).
                for event in ("PostToolUse", "UserPromptSubmit", "Notification", "Stop", "SessionEnd"):
                    if self.json_has_path(self.current_settings, f"hooks.{event}"):
                        self.add("정상", f"portable hook {event}", "settings-owned", "none")
                    else:
                        self.add("교정가능", f"portable hook {event}", "missing in standalone settings", "merge enforcement-overlay.json into settings.json")
            elif self.mode == "plugin":
                self.add("정상", "portable hooks", "plugin-owned mode detected", "do not merge enforcement-overlay into settings.json")
            else:
                self.add("수동필요", "install mode", "could not distinguish standalone vs plugin", "inspect settings.json/plugin ownership to avoid double-firing")

        self.check_canonical_rewrite()

        for rel in self.hook_files():
            src = self.repo / "claude" / rel
            dst = self.claude_dir / rel
            if not dst.is_file():
                self.add("교정가능", rel, "missing", "run ccc-doctor --fix --apply --scope=files after backup to reinstall allowlisted harness files")
            elif src.is_file() and not self.installed_matches_source(src, dst):
                self.add("교정가능", rel, "drifted", "run ccc-doctor --fix --apply --scope=files after backup to reinstall allowlisted harness files")
            else:
                self.add("정상", rel, "installed", "none")

        for rel in OUTPUT_STYLE_FILES:
            src = self.repo / "claude" / rel
            dst = self.claude_dir / rel
            if not dst.is_file():
                self.add("교정가능", rel, "missing", "run ccc-doctor --fix --apply --scope=files after backup to reinstall output styles")
            elif src.is_file() and not self.installed_matches_source(src, dst):
                self.add("교정가능", rel, "drifted", "run ccc-doctor --fix --apply --scope=files after backup to reinstall output styles")
            else:
                self.add("정상", rel, "installed", "none")

        # Detection only: --fix --apply --scope=files refuses these paths, and
        # a correct reinstall needs setup.sh's staging/manifest handling.
        for src, rel in self.managed_tree_files():
            dst = self.claude_dir / rel
            if not dst.is_file():
                self.add("교정가능", rel, "missing", "run setup.sh to install managed skills/agents/commands")
            elif not self.installed_matches_source(src, dst):
                self.add("교정가능", rel, "drifted", "run setup.sh to reinstall managed skills/agents/commands")
            else:
                self.add("정상", rel, "installed", "none")

        self.check_overlay_parity()
        self.check_bridge_runtime_config()
        self.check_bridge_status()
        self.check_hande_bot_health()
        self.check_hande_bridge_status()
        self.check_bridge_boot_path()
        self.check_bridge_deps_lock()
        self.check_bridge_memory_guard()
        self.check_continuation_state()
        self.check_session_scope_rows()
        self.check_memory_cache()
        self.check_always_on_budget()
        self.check_stale_memory_guidance()
        self.check_tools_cheatsheet()
        self.check_nonharness_account_hooks()
        self.check_nunchi_collection()
        self.check_cron_drift()
        self.check_provider_readiness()
        self.check_claude_host_credentials()
        self.check_claude_web_mcp()
        self.check_github_account_placement()
        self.check_distill_readiness()
        self.check_claude_transcripts_privacy()
        self.check_snapshot_refusals()
        self.check_empty_snapshot_successes()
        self.check_skill_promotion_backlog()
        self.check_skill_pending_backlog()
        self.check_skill_prescreen()
        self.check_skill_promotion_dispatch_gap()
        self.check_skill_promotion_last_collect()
        self.check_skill_promotion_switches()
        self.check_skill_promotion_auto_approve()
        self.check_spans_rollup_tick()
        self.check_fleet_skills_sync()
        self.check_skill_promotion_revise_stall()
        self.check_skill_promotion_unpromoted()
        self.check_skill_usage_telemetry()
        self.check_bridge_settings_chain()
        self.check_hook_liveness()
        self.check_self_update_stall()
        self.check_a2a_handler_drift()
        self.check_agent_cron_prompt_success()
        self.check_timezone_database()
        self.check_push_spool_dwell()
        self.check_dns_resolver_mode()
        self.check_worker_claude_cli_floor()
        # Managed Codex skills are provider-native (#647): diagnose them only on
        # a Codex node. Claude-only asset findings above stay non-readiness
        # (교정가능/정상), so they never block a Codex node's readiness.
        if self.provider == "codex":
            self.check_codex_managed_skills()

    def codex_probe_timeout(self) -> float:
        value = os.environ.get("CCC_CODEX_READINESS_TIMEOUT", "")
        try:
            timeout = float(value) if value else CODEX_PROBE_TIMEOUT_SECONDS
        except ValueError:
            return CODEX_PROBE_TIMEOUT_SECONDS
        return min(max(timeout, 0.1), CODEX_PROBE_TIMEOUT_MAX_SECONDS)

    def resolve_codex_executable(self) -> tuple[Path | None, str | None]:
        configured = os.environ.get("CCC_CODEX_CLI_PATH", "codex").strip()
        if not configured:
            return None, "not found"
        if os.sep in configured or (os.altsep is not None and os.altsep in configured):
            candidate = Path(configured).expanduser()
            if not candidate.is_file():
                return None, "not found"
            if not os.access(candidate, os.X_OK):
                return None, "not executable"
            return candidate.resolve(), None
        resolved = shutil.which(configured)
        if resolved is None:
            return None, "not found"
        candidate = Path(resolved)
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            return None, "not executable"
        return candidate.resolve(), None

    def run_codex_probe(
        self, executable: Path, args: list[str]
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(executable), *args],
            text=True,
            capture_output=True,
            timeout=self.codex_probe_timeout(),
            check=False,
        )

    @staticmethod
    def probe_output(result: subprocess.CompletedProcess[str]) -> str:
        return (result.stdout + result.stderr)[:4096].strip()

    def fail_codex_readiness(self, item: str, status: str, action: str) -> None:
        self.readiness = "failed"
        self.add("수동필요", item, status, action)

    def check_codex_managed_skills(self) -> None:
        """Diagnose repo-shipped managed Codex skills (#647), body-free.

        Reuses the read-only ``ccc_codex_skills.py plan`` contract so the doctor
        and the provisioner agree on CODEX_HOME safety, managed-skill presence,
        drift, and user-skill collisions. Never writes.
        """
        tool = self.repo / "scripts" / "ccc_codex_skills.py"
        if not tool.is_file():
            self.add(
                "교정가능",
                "managed Codex skills",
                "provisioning tool missing",
                "reinstall ccc-node from the repo",
            )
            return
        codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
        try:
            proc = subprocess.run(
                [
                    sys.executable, str(tool), "plan",
                    "--repo-root", str(self.repo),
                    "--codex-home", str(codex_home),
                ],
                text=True, capture_output=True,
                timeout=self.codex_probe_timeout(), check=False,
            )
        except subprocess.TimeoutExpired:
            self.add("수동필요", "managed Codex skills", "plan timed out", "rerun ccc-doctor")
            return
        except Exception:
            self.add("수동필요", "managed Codex skills", "plan failed", "rerun ccc-doctor")
            return

        if proc.returncode == 0:
            try:
                data = json.loads(proc.stdout)
            except ValueError:
                self.add("수동필요", "managed Codex skills", "malformed plan output", "rerun ccc-doctor")
                return
            skills = data.get("skills") or []
            pending = [s for s in skills if s.get("status") in ("create", "update")]
            if not pending:
                self.add("정상", "managed Codex skills", f"{len(skills)} installed, up to date", "none")
            else:
                names = ",".join(sorted(str(s.get("name", "?")) for s in pending))
                self.add(
                    "교정가능",
                    "managed Codex skills",
                    f"{len(pending)}/{len(skills)} to provision or update ({names})",
                    "run setup.sh from the repo to install managed Codex skills",
                )
            return

        stderr = (proc.stderr or "").strip()
        code = stderr.split()[-1] if stderr else "plan-error"
        if code in ("unsafe_codex_home", "unsafe_target"):
            self.add(
                "수동필요", "managed Codex skills", f"unsafe layout ({code})",
                "fix CODEX_HOME/skills to owner-only 0700 with no symlink, then rerun"
                " (a stray __pycache__ inside a managed skill counts — delete it, #2826)",
            )
        elif code == "unmanaged_collision":
            self.add(
                "교정가능", "managed Codex skills", "user skill name-collides with a managed skill",
                "rename the conflicting user skill, then run setup.sh",
            )
        elif code == "managed_drift":
            self.add(
                "교정가능", "managed Codex skills", "managed skill drifted",
                "run setup.sh from the repo to restore managed Codex skills",
            )
        else:
            self.add(
                "수동필요", "managed Codex skills", f"plan failed ({code})",
                "run scripts/ccc_codex_skills.py plan manually to inspect",
            )

    def check_danso_readiness(self) -> None:
        if self._bridge_provider_state == ("danso", "healthy"):
            self.readiness = "ready"
            self.add("정상", "Danso runtime", "bridge healthy; account access not probed", "none")
        else:
            self.readiness = "failed"
            self.add("수동필요", "Danso runtime", "live readiness not proven",
                     "inspect bridge status and Danso prerequisites")

    def check_piri_readiness(self) -> None:
        if self._bridge_provider_state == ("piri", "healthy"):
            self.readiness = "ready"
            self.add("정상", "Piri runtime", "healthy", "none")
        else:
            self.readiness = "failed"
            self.add(
                "수동필요",
                "Piri runtime",
                "live readiness not proven",
                "inspect bridge status and Piri provider authentication",
            )

    def check_claude_host_credentials(self) -> None:
        """Flag a wiped or expiring host Claude login (ccc-node#2397).

        When a ``/login`` (refresh-style) session fails to refresh, the CLI
        rewrites ``~/.claude/.credentials.json`` with an empty ``accessToken``
        and ``refreshToken`` and ``expiresAt=0``. From then on every bridge
        turn, ``claude -p`` cron and distill call fails with ``OAuth session
        expired and could not be refreshed`` while every unit stays ``active``
        — three nodes in four days (2026-10-17..20) each sat broken until
        the owner's next message. Long-lived ``claude setup-token``
        tokens (no refresh token, 1-year ``expiresAt``) are the recovery, and
        they expire silently a year later (Wiki TM-3899).

        Read-only and value-free: the file is read through the owner-only 0600
        loader and only presence, emptiness and ``expiresAt`` are inspected;
        no token value, length or fingerprint is ever rendered. A missing file
        is 해당 없음 because env-token / apiKeyHelper nodes legitimately have
        none, and those auth paths are not inspected here. A wiped login kept
        beside an env-token source (``_claude_env_token_source``) is the
        setup-token migration's leftover, not an outage: 경고, not 수동필요 (#3061).
        """
        item = "claude host credentials"
        path = self.claude_dir / ".credentials.json"
        reauth = (
            "re-authenticate: `claude setup-token` on the node, replace claudeAiOauth.accessToken "
            "(+1y expiresAt), then idle-restart the bridge (Wiki TM-3899, ccc-node#2397)"
        )
        # lstat(), not exists()/is_symlink(): on Python 3.14 those return False
        # on PermissionError, which would report an uninspectable path as
        # 해당 없음 instead of 확인 불가 (#2734).
        try:
            path.lstat()
            present = True
        except (FileNotFoundError, NotADirectoryError):
            present = False
        except OSError:
            self.add("경고", item, "확인 불가 (credentials path not inspectable)",
                     "rerun ccc-doctor as the account that runs claude")
            return
        if not present:
            self.add("정상", item,
                     "해당 없음 (no .credentials.json; env-token/apiKeyHelper auth not inspected)", "none")
            return
        try:
            data = load_owner_only_json(path, max_bytes=CLAUDE_CREDENTIALS_MAX_BYTES)
        except (OSError, ValueError):
            self.add("경고", item, "확인 불가 (not an owner-only 0600 JSON object)",
                     "check owner, mode 0600 and JSON shape of ~/.claude/.credentials.json without printing it")
            return
        oauth = data.get("claudeAiOauth")
        if not isinstance(oauth, dict):
            self.add("정상", item, "해당 없음 (no claudeAiOauth login)", "none")
            return

        def filled(key: str) -> bool:
            value = oauth.get(key)
            return isinstance(value, str) and value.strip() != ""

        has_access, has_refresh = filled("accessToken"), filled("refreshToken")
        expires = oauth.get("expiresAt")
        expires_ms = float(expires) if isinstance(expires, (int, float)) and not isinstance(expires, bool) else 0.0
        if not math.isfinite(expires_ms):
            expires_ms = 0.0
        if not has_access and not has_refresh:
            source = self._claude_env_token_source()
            if source:
                # A node moved to `claude setup-token` through an env token keeps the
                # wiped /login file it came from: the CLI never reads it while
                # CLAUDE_CODE_OAUTH_TOKEN is set (#3061, a Termux node since 2026-11-19).
                self.add("경고", item,
                         f"stale /login file (tokens empty) beside a CLAUDE_CODE_OAUTH_TOKEN env-token source "
                         f"({source}); env-token auth not inspected",
                         "verify with `claude -p 'Reply with exactly: ok'` in the bridge's environment; archive the "
                         "empty claudeAiOauth login (back up ~/.claude/.credentials.json first) so this reads 해당 없음")
                return
            self.add("수동필요", item,
                     "login wiped (accessToken and refreshToken empty) — every Claude call fails", reauth)
            return
        if not has_access:
            self.add("경고", item, "accessToken empty with a refresh token present",
                     "verify with `claude -p 'Reply with exactly: ok'`; re-authenticate if it fails")
            return
        if has_refresh:
            self._check_refresh_chain_expiry(item, oauth.get("refreshTokenExpiresAt"))
            return
        if expires_ms <= 0:
            self.add("경고", item, "long-lived token without expiresAt (CLI may treat it as expired)",
                     "record the token's 1-year expiresAt in claudeAiOauth (Wiki TM-3899)")
            return
        expiry = datetime.fromtimestamp(expires_ms / 1000, timezone.utc).strftime("%Y-%m-%d")
        days_left = (expires_ms / 1000 - time.time()) / 86400
        if days_left <= 0:
            self.add("수동필요", item, f"long-lived token expired {expiry}", reauth)
        elif days_left <= CLAUDE_TOKEN_EXPIRY_WARN_DAYS:
            self.add("경고", item, f"long-lived token expires {expiry} ({int(days_left)}d left)",
                     "re-issue before expiry: " + reauth)
        else:
            self.add("정상", item, f"long-lived token; expires {expiry}", "none")

    CLAUDE_OAUTH_ENV_REL = ".config/ccc-node/claude-oauth.env"
    _OAUTH_ENV_LINE = re.compile(r"^\s*(?:export\s+)?CLAUDE_CODE_OAUTH_TOKEN\s*=\s*\S")

    def _claude_env_token_source(self) -> str:
        """Where a ``claude setup-token`` env token comes from, or "" when none.

        Name-only: the process env is tested for a non-empty variable, and the
        node's token file (``~/.config/ccc-node/claude-oauth.env``, the layout
        Wiki ND-4607 set up) for a ``CLAUDE_CODE_OAUTH_TOKEN=`` line. The file
        counts only as a regular, non-symlink file owned by this account with no
        group/other bits — the same owner-only rule as the credentials file. No
        value, length or fingerprint leaves this function.
        """
        if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip():
            return "process env"
        path = self.claude_dir.parent / self.CLAUDE_OAUTH_ENV_REL
        try:
            info = path.lstat()
        except OSError:
            return ""
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 65536):
            return ""
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                found = any(self._OAUTH_ENV_LINE.match(line) for line in handle)
        except OSError:
            return ""
        return f"~/{self.CLAUDE_OAUTH_ENV_REL}" if found else ""

    def _check_refresh_chain_expiry(self, item: str, chain_expires: Any) -> None:
        """A /login chain ends at refreshTokenExpiresAt and is never extended (#2397).

        Measured 2026-10-20 in an isolated CLAUDE_CONFIG_DIR: the refresh token
        rotates on every refresh, but ``refreshTokenExpiresAt`` stayed put to
        within 0.5 s across rotations, and observed chains end 27-29 days after
        login. Past that instant the next refresh is rejected and the CLI wipes
        the login, so the node must be re-logged-in before it. Within
        CLAUDE_CHAIN_MANUAL_DAYS the row is 수동필요 so the daily fleet doctor
        sweep alerts ahead of the outage; within CLAUDE_CHAIN_WARN_DAYS it is 경고.
        """
        relogin = ("re-login before the chain ends: `claude auth login --claudeai` on the node "
                   "(owner approves the URL), then idle-restart the bridge (Wiki TM-3899, ccc-node#2397)")
        ok = isinstance(chain_expires, (int, float)) and not isinstance(chain_expires, bool)
        chain_ms = float(chain_expires) if ok else 0.0
        if not math.isfinite(chain_ms) or chain_ms <= 0:
            self.add("정상", item, "refresh login (access token auto-refreshes; chain end not recorded)", "none")
            return
        end = datetime.fromtimestamp(chain_ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%MZ")
        days_left = (chain_ms / 1000 - time.time()) / 86400
        if days_left <= 0:
            self.add("수동필요", item, f"refresh login chain ended {end} — next refresh wipes the login", relogin)
        elif days_left <= CLAUDE_CHAIN_MANUAL_DAYS:
            self.add("수동필요", item, f"refresh login chain ends {end} ({days_left * 24:.0f}h left)", relogin)
        elif days_left <= CLAUDE_CHAIN_WARN_DAYS:
            self.add("경고", item, f"refresh login chain ends {end} ({int(days_left)}d left)", relogin)
        else:
            self.add("정상", item, f"refresh login; chain ends {end}", "none")

    def _claude_user_mcp_servers(self) -> tuple[set[str] | None, str]:
        """User-scope MCP server *names* from the Claude user config (#3015).

        Same file claude/mcp-setup.sh writes: ``$CLAUDE_CONFIG_DIR/.claude.json``
        when set, else ``.claude.json`` beside this doctor's ``.claude`` dir.
        Only the keys of ``mcpServers`` are kept — launch args and ``env`` (the
        Firecrawl key lives there) are never retained or rendered.
        ``(None, reason)`` when the file exists but cannot be parsed.
        """
        base = os.environ.get("CLAUDE_CONFIG_DIR")
        path = (Path(base).expanduser() if base else self.claude_dir.parent) / ".claude.json"
        if not path.is_file():
            return set(), "no .claude.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, ".claude.json unreadable"
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        if not isinstance(servers, dict):
            return set(), "no user-scope mcpServers"
        return {str(name) for name in servers}, "ok"

    def _bridge_config_value(self, key: str) -> str | None:
        """One bridge setting in ``Config.load`` order (bridge/utils/config.py).

        Running bridge process env, then this doctor's env, then
        ``<PROJECT_ROOT>/.telegram_bot/.env``, then ``bridge/.env``. Unlike
        ``_bridge_env_lookup`` this ignores ``BOT_DATA_DIR`` for the env file:
        ``Config.load`` always reads the project ``.telegram_bot/.env``, and a
        hande/matrix bridge that redirects ``BOT_DATA_DIR`` (e.g.
        ``~/.ccc-hande``) still gets its settings from there (#3015). The file
        is parsed for this one key only, never sourced or shown.
        """
        _seen, environs = self._running_bridge_environ()
        live = next((env[key] for env in environs if env.get(key)), None)
        if live:
            return live
        if os.environ.get(key):
            return os.environ[key]
        project = Path(
            os.environ.get("CCC_DOCTOR_BRIDGE_PROJECT_ROOT")
            or self.running_bridge_home()
            or os.path.expanduser("~")
        ).expanduser()
        for path in (project / ".telegram_bot" / ".env", self.repo / "bridge" / ".env"):
            value = _dotenv_value(path, key)
            if value:
                return value
        return None

    def _web_reader_servers(self) -> tuple[frozenset[str], str]:
        """Required MCP server names the installed web-reader agent lists in ``tools:``."""
        try:
            text = (self.claude_dir / "agents" / "web-reader.md").read_text(encoding="utf-8")
        except OSError:
            return WEB_READER_DEFAULT_SERVERS, "default"
        match = re.search(r"^tools:[ \t]*(.*)$", text, re.MULTILINE)
        names = set(re.findall(r"mcp__([A-Za-z0-9_-]+?)__", match.group(1))) if match else set()
        names -= WEB_READER_OPTIONAL_SERVERS
        if not names:
            return WEB_READER_DEFAULT_SERVERS, "default"
        return frozenset(names), "web-reader"

    def check_claude_web_mcp(self) -> None:
        """Claude sessions get the web MCP servers web-reader needs (#3015).

        A node whose main session moved from Codex/Piri to Claude kept its web
        tools in ``~/.codex/config.toml`` only: neither user-scope registration
        (claude/mcp-setup.sh, manual) nor the bridge's curated web mode
        (``CCC_BRIDGE_WEB_MCP_MODE``) was set, so web-reader silently stopped
        without tools on five nodes (2026-12-02). Read-only: server names and the
        mode name are the only values read; this check never repairs.
        """
        item = "claude web MCP"
        provider = (
            (self._bridge_config_value("CCC_AGENT_PROVIDER") or self.provider or "claude")
            .strip()
            .lower()
        )
        if provider != "claude":
            self.add("정상", item, f"not applicable (agent provider: {_printable(provider, 40)})", "none")
            return
        mode = (self._bridge_config_value("CCC_BRIDGE_WEB_MCP_MODE") or "off").strip().lower()
        bridge = BRIDGE_WEB_MCP_SERVERS.get(mode, frozenset())
        user, why = self._claude_user_mcp_servers()
        if user is None:
            self.add(
                "경고",
                item,
                f"{why}; cannot tell which web MCP servers Claude sessions get",
                "repair the Claude user config JSON, then check `claude mcp list`",
            )
            return
        needed, needed_src = self._web_reader_servers()

        def source(name: str) -> str:
            parts = (["user"] if name in user else []) + (["bridge"] if name in bridge else [])
            return f"{name}({'+'.join(parts)})"

        missing = sorted(needed - user - bridge)
        present = " ".join(source(name) for name in sorted(needed) if name not in missing)
        mode_label = _printable(mode, 40)
        if not missing:
            self.add("정상", item, f"{present}; bridge web mode: {mode_label}", "none")
            return
        self.add(
            "경고",
            item,
            f"missing {', '.join(missing)} (needed by {needed_src}; present: {present or 'none'}; "
            f"bridge web mode: {mode_label}) — web-reader stops without these tools",
            "with owner approval, register the missing servers at user scope "
            "(claude/mcp-setup.sh; applies to new sessions) or set CCC_BRIDGE_WEB_MCP_MODE "
            "(bridge restart, fresh approval) — see #3015",
        )

    # --- GitHub account placement (#3089) ------------------------------------

    @staticmethod
    def _gh_globs(env_key: str, defaults: list[str]) -> list[Path]:
        """Existing paths for one source class; ``env_key`` overrides (tests)."""
        raw = os.environ.get(env_key)
        patterns = defaults if raw is None else [part for part in raw.split(os.pathsep) if part]
        found: list[Path] = []
        for pattern in patterns:
            base = Path(pattern)
            anchor_dir, relative = Path(base.anchor), str(base.relative_to(base.anchor))
            with contextlib.suppress(OSError, ValueError, NotImplementedError):
                found.extend(sorted(anchor_dir.glob(relative)))
        unique = list(dict.fromkeys(found))
        return unique[:_GH_PLACEMENT_MAX_FILES]

    def _gh_placement_scan(self) -> tuple[dict[str, dict[str, int]], int]:
        """``{account: {location kind: count}}`` and the unreadable-source count."""
        home = Path(os.path.expanduser("~"))
        prefix = os.environ.get("PREFIX", "").rstrip("/")
        roots = ["", prefix] if prefix else [""]
        by_digest: dict[str, str] = {}
        placement: dict[str, dict[str, int]] = {}
        pending: list[tuple[str, str]] = []  # (digest, kind) from env / process sources
        skipped = 0

        def note(account: str, kind: str) -> None:
            kinds = placement.setdefault(account, {})
            kinds[kind] = kinds.get(kind, 0) + 1

        def hosts_file(path: Path, kind: str) -> None:
            nonlocal skipped
            text = _gh_read_small(path)
            if text is None:
                skipped += 1
                return
            for name, digest in _gh_hosts_accounts(text):
                account = name if _GH_ACCOUNT_NAME.match(name) else "invalid-name"
                by_digest.setdefault(digest, account)
                note(account, kind)

        hosts = self._gh_globs(
            "CCC_DOCTOR_GH_HOSTS_GLOBS",
            [f"{home}/.config/gh*/hosts*", "/root/.config/gh*/hosts*", "/home/*/.config/gh*/hosts*"],
        )
        for path in hosts:
            hosts_file(path, _gh_hosts_kind(path, home))
        runner_files = self._gh_globs(
            "CCC_DOCTOR_GH_RUNNER_GLOBS", [f"{root}/var/lib/a2a-runner/*.yml*" for root in roots]
        )
        env_files = self._gh_globs(
            "CCC_DOCTOR_GH_ENV_GLOBS",
            [f"{root}/etc/default/a2a-*" for root in roots]
            + [f"{home}/.hermes/.env", "/root/.hermes/.env"],
        )
        for path in env_files:
            text = _gh_read_small(path)
            if text is None:
                skipped += 1
                continue
            digests, named = _gh_env_tokens(text)
            backup = bool(_GH_BACKUP_NAME.search(path.name))
            pending.extend((digest, "env-backup" if backup else "worker-env") for digest in digests)
            if not backup:
                runner_files.extend(Path(name) for name in named)
        for path in list(dict.fromkeys(runner_files))[:_GH_PLACEMENT_MAX_FILES]:
            if not os.path.lexists(path):
                continue
            hosts_file(path, "runner-file" if path.name.endswith(".yml") else "runner-copy")
        pending.extend((digest, "process-env") for digest in self._gh_process_tokens())
        for digest, kind in dict.fromkeys(pending):
            note(by_digest.get(digest, GH_UNKNOWN_ACCOUNT), kind)
        return placement, skipped

    @staticmethod
    def _gh_process_tokens() -> list[str]:
        """Digests of ``GH_TOKEN``/``GITHUB_TOKEN`` in readable process environments."""
        root = os.environ.get("CCC_DOCTOR_GH_PROC_ROOT", "/proc")
        if not root:
            return []
        digests: list[str] = []
        with contextlib.suppress(OSError):
            for entry in sorted(Path(root).glob("[0-9]*/environ"))[:4096]:
                try:
                    blob = entry.read_bytes()[: 4 * _GH_PLACEMENT_MAX_BYTES]
                except OSError:
                    continue  # another user's process: expected for a non-root doctor
                for item in blob.split(b"\0"):
                    name, _, value = item.partition(b"=")
                    if name in (b"GH_TOKEN", b"GITHUB_TOKEN") and value.strip():
                        digests.append(_gh_token_digest(value.decode("utf-8", "replace").strip()))
        return list(dict.fromkeys(digests))

    def check_github_account_placement(self) -> None:
        """One GitHub account per node (#3089, Family Wiki DOC-4879).

        A fleet scan that read only ``gh auth status`` reported four nodes
        holding both fleet accounts; three more held the second account in a
        runner token file, in the worker environment or under another user
        (2026-12-09). A node with both accounts can author a PR and approve
        it. Read-only: account names, fixed location tokens and counts are the
        only values that reach the row, and this check never repairs.
        """
        item = "github account placement"
        placement, skipped = self._gh_placement_scan()
        skip_note = f" ({skipped} unreadable source(s) skipped)" if skipped else ""

        def kinds(account: str) -> str:
            return ", ".join(
                kind if count == 1 else f"{kind} x{count}"
                for kind, count in sorted(placement[account].items())
            )

        accounts = sorted(placement)
        detail = "; ".join(f"{account}: {kinds(account)}" for account in accounts)
        if not accounts:
            self.add("정상", item, f"no GitHub credentials found{skip_note}", "none")
            return
        if len(accounts) == 1:
            self.add("정상", item, f"one account — {detail}{skip_note}", "none")
            return
        relay = (self._bridge_config_value("CCC_GH_RELAY_NODE") or "").strip().lower()
        if relay in ("1", "true", "yes", "on"):
            self.add("정상", item, f"declared relay node — {detail}{skip_note}", "none")
            return
        unknown = (
            f"; {GH_UNKNOWN_ACCOUNT} = a token that matches no gh login on this node, so its "
            "account cannot be told"
            if GH_UNKNOWN_ACCOUNT in placement
            else ""
        )
        self.add(
            "경고",
            item,
            f"{len(accounts)} accounts on this node — {detail}{unknown}{skip_note}",
            "keep one GitHub account per node (Family Wiki DOC-4879): with owner approval, "
            "remove the extra login or token copy; this check never edits. The review relay "
            "declares itself with CCC_GH_RELAY_NODE=1 — see #3089",
        )

    def check_provider_readiness(self) -> None:
        if self.provider == "claude":
            return
        if self.provider == "danso":
            self.check_danso_readiness()
            return
        if self.provider == "piri":
            self.check_piri_readiness()
            return
        if self.provider != "codex":
            self.readiness = "failed"
            self.add(
                "수동필요",
                "agent provider",
                "unsupported provider",
                "set CCC_AGENT_PROVIDER to claude, codex, piri, or danso",
            )
            return

        executable, error = self.resolve_codex_executable()
        if executable is None:
            self.fail_codex_readiness(
                "Codex executable",
                error or "unavailable",
                "install Codex CLI or configure an executable CCC_CODEX_CLI_PATH",
            )
            return
        self.add("정상", "Codex executable", "executable", "none")

        probes = (
            (
                "Codex version probe",
                ["--version"],
                lambda output: bool(
                    re.search(r"\bcodex(?:-cli)?\b.*\d", output, re.IGNORECASE)
                ),
                "install a Codex CLI version with a working --version command",
            ),
            (
                "Codex app-server probe",
                ["app-server", "--help"],
                lambda output: bool(re.search(r"app[- ]server", output, re.IGNORECASE)),
                "install a Codex CLI version that exposes the app-server surface",
            ),
        )
        for item, args, valid, action in probes:
            try:
                result = self.run_codex_probe(executable, args)
            except subprocess.TimeoutExpired:
                self.fail_codex_readiness(item, "timed out", action)
                return
            except Exception:
                self.fail_codex_readiness(item, "probe failed", action)
                return
            output = self.probe_output(result)
            if result.returncode != 0:
                self.fail_codex_readiness(item, "probe failed", action)
                return
            if not output or not valid(output):
                self.fail_codex_readiness(item, "malformed output", action)
                return
            self.add("정상", item, "available", "none")

        try:
            login = self.run_codex_probe(executable, ["login", "status"])
        except subprocess.TimeoutExpired:
            self.fail_codex_readiness(
                "Codex login", "timed out", "authenticate Codex CLI, then rerun ccc-doctor"
            )
            return
        except Exception:
            self.fail_codex_readiness(
                "Codex login", "probe failed", "authenticate Codex CLI, then rerun ccc-doctor"
            )
            return
        login_output = self.probe_output(login)
        negative = re.search(
            r"\b(not logged in|not authenticated|unauthenticated|logged out)\b",
            login_output,
            re.IGNORECASE,
        )
        authenticated = re.search(
            r"\b(logged in|authenticated)\b", login_output, re.IGNORECASE
        )
        if login.returncode != 0 or negative:
            self.fail_codex_readiness(
                "Codex login",
                "not authenticated",
                "authenticate Codex CLI, then rerun ccc-doctor",
            )
            return
        if not login_output or not authenticated:
            self.fail_codex_readiness(
                "Codex login",
                "malformed output",
                "verify Codex CLI login status manually, then rerun ccc-doctor",
            )
            return
        self.add("정상", "Codex login", "authenticated", "none")
        self.readiness = "ready"

    def _piri_launcher_path(self, effective: str) -> str:
        """Resolve the Piri launcher for the static existence check only.

        Order: environment → bridge systemd unit drop-in → the harness-installed
        launcher ``<claude_dir>/hooks/ccc-piri``. The fleet sweep runs doctor
        from a clean login shell while the live bridge receives its launcher
        path from systemd; Termux nodes have no unit at all, yet their bridge
        runs with CCC_PIRI_CLI_PATH pointing at hooks/ccc-piri (setup.sh), so
        the 2026-09-02 sweep flagged gongyung and daegyo 수동필요 for a probe
        gap, not a broken node. Do not import CCC_CODEX_CLI_PATH here: the
        Codex readiness check runs live probes and its service wrapper is not
        a probe-safe binary.
        """
        if effective != "piri":
            return ""
        piri_path = os.environ.get("CCC_PIRI_CLI_PATH", "").strip()
        if not piri_path and self._bridge_provider_state == ("piri", "healthy"):
            piri_path = self.bridge_unit_environment_value("CCC_PIRI_CLI_PATH") or ""
        if not piri_path:
            launcher = self.claude_dir / "hooks" / "ccc-piri"
            if launcher.is_file():
                piri_path = str(launcher)
        return piri_path

    def _resolve_distill_budget(self, budget_name: str, effective: str) -> tuple[int, str | None]:
        """Resolve the effective provider's daily budget and whether it was explicit.

        Returns ``(budget, explicit_raw)``. ``explicit_raw`` carries the env or
        trusted-unit value when an operator set one, else ``None`` — the fleet
        default applies and, for piri, that default is a policy zero.
        """
        explicit_raw: str | None = None
        try:
            # Fleet sweeps and systemd-run transient units run doctor from a
            # clean login shell, while the live bridge can receive its budget
            # from the unit's drop-ins (#1318). Resolve the budget through the
            # same trusted unit fallback as CCC_PIRI_CLI_PATH below: only a
            # unit whose ExecStart matches this checkout's bridge root is
            # consulted, so a stale twin checkout cannot leak its budget in.
            explicit_raw = os.environ.get(budget_name) or self.bridge_unit_environment_value(
                budget_name
            )
            default_budget = (
                USAGE_BUDGET_TOKENS_PIRI_DEFAULT
                if effective == "piri"
                else USAGE_BUDGET_TOKENS_DEFAULT
            )
            budget = int(explicit_raw or str(default_budget) or 0)
        except ValueError:
            budget = 0
        return budget, explicit_raw

    def check_distill_readiness(self) -> None:
        """Report extractor readiness separately without making a provider call."""

        configured = os.environ.get("CCC_MEMORY_DISTILL_PROVIDER", "auto").strip().lower()
        if configured == "off":
            self.distill_readiness = "disabled"
            self.add("정상", "distill extractor", "disabled", "none")
            return
        state_dir = Path(
            os.environ.get("CCC_STATE_DIR") or (self.claude_dir / "state")
        ).expanduser()
        disabled_marker = state_dir / "distill.disabled"
        if disabled_marker.exists() or disabled_marker.is_symlink():
            self.distill_readiness = "disabled"
            self.add(
                "정상",
                "distill extractor",
                "global off-switch active; no provider call allowed",
                "remove distill.disabled only through an explicitly approved activation",
            )
            return
        effective = self.provider if configured == "auto" else configured
        if effective not in {"claude", "codex", "piri"}:
            self.distill_readiness = "disabled" if configured == "auto" else "failed"
            self.add(
                "정상" if configured == "auto" else "수동필요",
                "distill extractor",
                f"configured={configured}; effective=off",
                (
                    "none"
                    if configured == "auto"
                    else "set CCC_MEMORY_DISTILL_PROVIDER to auto, off, claude, codex, or piri"
                ),
            )
            return
        model = os.environ.get("CCC_MEMORY_DISTILL_MODEL", "provider-default").strip()
        if effective == "codex" and model == "provider-default":
            model = os.environ.get("CCC_CODEX_DISTILL_MODEL", model).strip()
        cooldown_key = hashlib.sha256(f"{effective}\0{model}".encode()).hexdigest()
        cooldown_path = state_dir / "distill-provider-cooldowns" / f"{cooldown_key}.json"
        if cooldown_path.exists() or cooldown_path.is_symlink():
            try:
                value = load_owner_only_json(cooldown_path, max_bytes=4096)
                retry_after = value.get("retry_after_epoch")
                if (
                    value.get("provider") != effective
                    or value.get("model") != model
                    or isinstance(retry_after, bool)
                    or not isinstance(retry_after, (int, float))
                    or not math.isfinite(float(retry_after))
                ):
                    raise ValueError("unsafe cooldown state")
                if float(retry_after) > time.time():
                    self.distill_readiness = "cooldown"
                    self.add(
                        "경고",
                        "distill extractor",
                        f"configured={configured}; effective={effective}; provider/model cooldown active",
                        "wait for the cooldown or repair provider authentication/quota before an approved retry",
                    )
                    return
            except (OSError, ValueError, TypeError):
                self.distill_readiness = "failed"
                self.add(
                    "수동필요",
                    "distill extractor",
                    f"configured={configured}; effective={effective}; cooldown state unsafe",
                    "inspect owner-only distill-provider-cooldowns state; do not bypass it",
                )
                return
        allow_unbounded = os.environ.get(
            "CCC_MEMORY_DISTILL_ALLOW_UNBOUNDED", ""
        ).strip().lower() in {"1", "true", "yes", "on"}
        meter_enabled = os.environ.get("CCC_USAGE_METER_ENABLED", "true").strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }
        budget_name = f"CCC_USAGE_BUDGET_TOKENS_{effective.upper()}"
        budget, explicit_raw = self._resolve_distill_budget(budget_name, effective)
        if not allow_unbounded and not meter_enabled:
            self.distill_readiness = "blocked"
            self.add(
                "경고",
                "distill extractor",
                f"configured={configured}; effective={effective}; autonomous spend fail-closed",
                f"enable usage metering and set a finite {budget_name}; explicit unbounded opt-in is not recommended",
            )
            return
        if not allow_unbounded and budget <= 0:
            if explicit_raw:
                # Operator (env or trusted unit drop-in) explicitly zeroed the
                # budget — keep the finite-budget governance nudge.
                self.distill_readiness = "blocked"
                self.add(
                    "경고",
                    "distill extractor",
                    f"configured={configured}; effective={effective}; autonomous spend fail-closed",
                    f"enable usage metering and set a finite {budget_name}; explicit unbounded opt-in is not recommended",
                )
                return
            # Implicit zero — only possible for piri, whose fleet default is 0
            # since 2026-09-18 (metered but uncapped by policy). Not a
            # fail-close at runtime (#388: budget<=0 allows metered spend), so
            # record the state and keep probing the extractor itself.
            self.add(
                "정상",
                "distill extractor",
                f"configured={configured}; effective={effective}; budget disabled (fleet default) — autonomous spend metered, uncapped",
                f"set a finite {budget_name} to re-enable a daily cap",
            )
        piri_path = self._piri_launcher_path(effective)
        configured_paths = {
            "claude": os.environ.get("CLAUDE_CLI_PATH", "claude"),
            "codex": os.environ.get("CCC_CODEX_CLI_PATH", "codex"),
            "piri": piri_path or "piri",
        }
        raw = configured_paths[effective].strip()
        executable = None
        if raw:
            candidate = Path(raw).expanduser() if "/" in raw else None
            executable = (
                str(candidate)
                if candidate and candidate.is_file()
                else shutil.which(raw)
            )
        if not executable or not os.access(executable, os.X_OK):
            self.distill_readiness = "failed"
            self.add(
                "수동필요",
                "distill extractor",
                f"configured={configured}; effective={effective}; executable=missing",
                f"install/configure the {effective} CLI; no live authentication probe was attempted",
            )
            return
        same_live_runtime = self._bridge_provider_state == (effective, "healthy")
        codex_ready = (
            effective == "codex"
            and self.provider == "codex"
            and self.readiness == "ready"
        )
        if same_live_runtime or codex_ready:
            self.distill_readiness = "ready"
            self.add(
                "정상",
                "distill extractor",
                f"configured={configured}; effective={effective}; executable=available; shared runtime auth proven",
                "none",
            )
            return
        self.distill_readiness = "static-ready"
        self.add(
            "경고",
            "distill extractor",
            f"configured={configured}; effective={effective}; executable=available; live auth unproven",
            "run one explicitly approved body-free distill canary before production activation",
        )

    def _served_transcripts_dir(self) -> Path:
        root = self._served_project_root()
        with contextlib.suppress(OSError, RuntimeError):
            root = root.resolve()
        return self.claude_dir / "projects" / claude_project_slug(root)

    def check_claude_transcripts_privacy(self) -> None:
        """Warn when the served Claude transcripts dir is group/other-accessible (#2306).

        The distill snapshot refuses such a directory, so every job terminalized
        as ``invalid_snapshot_request`` while nothing logged it (two nodes lost
        days of memory). Read-only: reports the mode, never lists transcripts.
        """
        item = "claude transcripts dir"
        directory = self._served_transcripts_dir()
        try:
            metadata = directory.lstat()
        except FileNotFoundError:
            self.add("정상", item, f"해당 없음 (not created yet: {directory})", "none")
            return
        except OSError as exc:
            self.add("수동필요", item, f"unreadable: {type(exc).__name__}", f"inspect {directory}")
            return
        mode = stat.S_IMODE(metadata.st_mode)
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            self.add(
                "수동필요",
                item,
                f"not a real directory: {directory}",
                "replace it with a private directory owned by the bridge user; the distill "
                "snapshot refuses symlinks and non-directories",
            )
            return
        if metadata.st_uid != os.geteuid():
            self.add(
                "수동필요",
                item,
                f"owner uid={metadata.st_uid} != {os.geteuid()}: {directory}",
                "chown it to the bridge user; the distill snapshot refuses a foreign-owned directory",
            )
            return
        if mode & 0o077:
            self.add(
                "경고",
                item,
                f"mode={mode:04o} (group/other bits): {directory}",
                f"chmod 700 '{directory}' — until then every Claude distill snapshot is refused "
                "(invalid_snapshot_request). A bridge with #2306 tightens it at start and on read.",
            )
            return
        self.add("정상", item, f"mode={mode:04o}: {directory}", "none")

    def _recent_distill_jobs(self) -> tuple[list[tuple[str, dict[str, Any]]], int]:
        """Parsed distill job files modified in the last 7 days, per journal label.

        Returns ``([(label, job), ...], unreadable)``. Only regular files are
        jobs (#2308): the bridge opens job files O_NOFOLLOW and refuses anything
        else, so a FIFO/symlink/dir named *.json is skipped (reading a FIFO
        would hang the doctor) rather than counted as unreadable.
        """
        root = self._served_project_root()
        cutoff = time.time() - _SNAPSHOT_REFUSAL_WINDOW_SECONDS
        jobs: list[tuple[str, dict[str, Any]]] = []
        unreadable = 0
        for rel, label in _SNAPSHOT_REFUSAL_JOURNALS:
            journal = root / rel
            if not journal.is_dir():
                continue
            candidates: list[tuple[float, Path]] = []
            try:
                entries = list(os.scandir(journal))
            except OSError:
                unreadable += 1  # a finding hidden behind an unreadable dir is not "0"
                continue
            for entry in entries:
                if not entry.name.endswith(".json"):
                    continue
                with contextlib.suppress(OSError):
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    mtime = entry.stat(follow_symlinks=False).st_mtime
                    if mtime >= cutoff:
                        candidates.append((mtime, Path(entry.path)))
            candidates.sort(reverse=True)
            for _, path in candidates[:_SNAPSHOT_REFUSAL_MAX_FILES]:
                try:
                    text = _read_regular_text(path)
                    if text is None:
                        continue
                    job = json.loads(text)
                except (OSError, ValueError):
                    unreadable += 1
                    continue
                jobs.append((label, job if isinstance(job, dict) else {}))
        return jobs, unreadable

    def check_snapshot_refusals(self) -> None:
        """Count distill jobs terminalized as invalid_snapshot_request in the last 7 days (#2306)."""
        item = "distill snapshot refusals"
        jobs, unreadable = self._recent_distill_jobs()
        scanned = len(jobs)
        refused: list[tuple[str, str]] = []
        for label, job in jobs:
            if job.get("error_code") == "invalid_snapshot_request":
                stamp = str(job.get("updated_at") or job.get("created_at") or "")[:16]
                refused.append((stamp, label))
        extra = f"; unreadable={unreadable}" if unreadable else ""
        if not refused:
            if unreadable:
                self.add(
                    "경고",
                    item,
                    f"recent=0 (7d, scanned={scanned}){extra}",
                    "a distill journal (dir or job file) could not be read as this user; "
                    "run ccc-doctor as the bridge user to see snapshot refusals",
                )
                return
            self.add("정상", item, f"recent=0 (7d, scanned={scanned}){extra}", "none")
            return
        latest = max(stamp for stamp, _ in refused)
        channels = ",".join(sorted({channel for _, channel in refused}))
        self.add(
            "경고",
            item,
            f"invalid_snapshot_request={len(refused)} in 7d (latest {latest}, {channels}){extra}",
            "those sessions were not distilled. Find the reason in the bridge log "
            "('distill snapshot refused'), fix it (e.g. the claude transcripts dir mode), "
            "and decide any replay separately — replay needs explicit approval. The count "
            "covers the last 7 days, so it clears on its own a week after the cause is fixed",
        )

    def check_empty_snapshot_successes(self) -> None:
        """Count distill "successes" whose snapshot carried zero bytes in the last 7 days (#2316).

        A job that reaches snapshot_done/extraction_done with an empty
        transcript reports success at every layer while the session's memory is
        discarded — no error_code, so check_snapshot_refusals never sees it.
        Body-free: only counts, timestamps and journal labels are reported.
        """
        item = "distill empty snapshots"
        jobs, unreadable = self._recent_distill_jobs()
        empty: list[tuple[str, str]] = []
        for label, job in jobs:
            if _is_empty_snapshot_success(job):
                stamp = str(job.get("updated_at") or job.get("created_at") or "")[:16]
                empty.append((stamp, label))
        extra = f"; unreadable={unreadable}" if unreadable else ""
        if not empty:
            if unreadable:
                self.add(
                    "경고",
                    item,
                    f"recent=0 (7d, scanned={len(jobs)}){extra}",
                    "a distill journal (dir or job file) could not be read as this user; "
                    "run ccc-doctor as the bridge user to see empty-snapshot distills",
                )
                return
            self.add("정상", item, f"recent=0 (7d, scanned={len(jobs)}){extra}", "none")
            return
        latest = max(stamp for stamp, _ in empty)
        channels = ",".join(sorted({channel for _, channel in empty}))
        self.add(
            "경고",
            item,
            f"snapshot_bytes=0 successes={len(empty)} in 7d (latest {latest}, {channels}){extra}",
            "those sessions were marked distilled but their snapshot was empty, so nothing was "
            "stored. A bridge with #2316 reads the Codex 0.149+ item format and fails an empty "
            "snapshot as retryable instead; if this count keeps growing after that, check the "
            "snapshot reader for that provider. Any replay needs explicit approval. The count "
            "covers the last 7 days, so it clears on its own a week after the cause is fixed",
        )

    def normalize_hook_manifest(self, path: Path) -> list[dict[str, Any]]:
        data = self.load_json(path)
        out = []
        for event, items in (data.get("hooks") or {}).items():
            norm_items = []
            for item in items or []:
                cmds = []
                for hook in item.get("hooks") or []:
                    cmd = str(hook.get("command", ""))
                    base = Path(cmd).name if "/" in cmd else cmd
                    cmds.append(base)
                norm_items.append({"m": item.get("matcher", ""), "c": sorted(cmds)})
            out.append({"event": event, "items": sorted(norm_items, key=lambda x: (x["m"], ",".join(x["c"])))})
        return sorted(out, key=lambda x: x["event"])

    def check_overlay_parity(self) -> None:
        overlay = self.repo / "claude/hooks/enforcement-overlay.json"
        hooks = self.repo / "claude/hooks/hooks.json"
        if overlay.is_file() and hooks.is_file():
            try:
                if self.normalize_hook_manifest(overlay) == self.normalize_hook_manifest(hooks):
                    self.add("정상", "overlay/plugin parity", "equivalent", "none")
                else:
                    self.add("교정가능", "overlay/plugin parity", "diverged", "sync enforcement-overlay.json and hooks/hooks.json before release")
            except Exception:
                self.add("경고", "overlay/plugin parity", "repo hook manifests unavailable", "run from a complete ccc-node checkout")
        else:
            self.add("경고", "overlay/plugin parity", "repo hook manifests unavailable", "run from a complete ccc-node checkout")

    def check_bridge_runtime_config(self) -> None:
        """Validate body-free runtime invariants before app construction."""

        checker = self.repo / "bridge/runtime_config_check.py"
        if not checker.is_file():
            self.add(
                "경고",
                "bridge runtime config",
                "preflight unavailable",
                "restore bridge/runtime_config_check.py, then rerun ccc-doctor",
            )
            return
        project_root = Path(
            os.environ.get(
                "CCC_DOCTOR_BRIDGE_PROJECT_ROOT",
                self.running_bridge_home() or os.path.expanduser("~"),
            )
        ).expanduser()
        try:
            completed = subprocess.run(
                [
                    sys.executable,
                    str(checker),
                    "--project-root",
                    str(project_root),
                    "--bridge-env",
                    str(self.repo / "bridge/.env"),
                    "--json",
                ],
                text=True,
                capture_output=True,
                timeout=10,
            )
            payload = json.loads(completed.stdout)
        except Exception:
            self.add(
                "경고",
                "bridge runtime config",
                "preflight unreadable",
                "run bridge/runtime_config_check.py manually",
            )
            return
        code = str(payload.get("code", "invalid-runtime-settings"))
        if completed.returncode == 0 and payload.get("ok") is True:
            self.add("정상", "bridge runtime config", "valid", "none")
            return
        action = (
            "set CCC_DELEGATED_TASK_STALL_SECONDS below CLAUDE_PROCESS_TIMEOUT "
            "or restore the documented process-timeout default, then rerun"
            if code == "delegated-task-stall-not-lower-than-process-timeout"
            else (
                "add the missing companion setting (Firecrawl key / HTTPS SearXNG "
                "URL) or remove CCC_BRIDGE_WEB_MCP_MODE before the next bridge "
                "restart, then rerun"
                if "web-mcp" in code
                else "correct the named timeout setting, then rerun"
            )
        )
        self.add("수동필요", "bridge runtime config", code, action)

    @staticmethod
    def bridge_status_verdict(returncode: int, output: str) -> tuple[str, str]:
        if returncode != 0:
            return "경고", f"probe-exit-{returncode}"
        if "Bot status: available" in output:
            return "정상", "available"
        if "Bot status: degraded" in output:
            return "경고", "degraded"
        if "Bot status: unavailable" in output:
            return "경고", "unavailable"
        return "경고", "unrecognized status output" if output.strip() else "no status output"

    @staticmethod
    def bridge_status_provider(output: str) -> tuple[str, str] | None:
        """Return the single body-free provider label rendered by start.sh."""

        labels = {
            "Claude": "claude",
            "Codex": "codex",
            "Piri": "piri",
            "Danso": "danso",
        }
        found: list[tuple[str, str]] = []
        for label, provider in labels.items():
            match = re.search(
                rf"^\s*{label}:\s+(healthy|degraded|unavailable)\b",
                output,
                re.MULTILINE,
            )
            if match:
                found.append((provider, match.group(1)))
        return found[0] if len(found) == 1 else None

    def check_bridge_status(self) -> None:
        start = self.repo / "bridge/start.sh"
        if os.access(start, os.X_OK):
            # Probe the home the bridge actually serves, derived from the live
            # process. This was hardcoded to /root, so every non-root node
            # (Termux: $HOME=/data/data/com.termux/files/home) probed a home
            # nobody serves and reported a healthy bridge as "no status
            # output" (#771).
            probe_home = self.running_bridge_home() or os.path.expanduser("~")
            try:
                out = subprocess.run(["bash", str(start), "--path", probe_home, "--status"], text=True, capture_output=True, timeout=20)
                output = out.stdout + out.stderr
                detected_provider = self.bridge_status_provider(output)
                if detected_provider is not None:
                    self._bridge_provider_state = detected_provider
                    self.provider = detected_provider[0]
                if self.telegram_retired():
                    klass, status, action = self.retired_bridge_status_verdict(out.returncode, output)
                    self.add(klass, "bridge status", status, action)
                    return
                klass, status = self.bridge_status_verdict(out.returncode, output)
                action = "none" if klass == "정상" else "inspect bridge service and body-free health diagnostics"
                self.add(klass, "bridge status", status, action)
            except Exception:
                self.add("경고", "bridge status", "no status output", "check bridge/start.sh manually if this node owns Telegram bridge")
        elif self.telegram_retired():
            self.add("정상", "bridge status", "telegram retired (frontend list)", "none")
        else:
            self.add("경고", "bridge status", "bridge/start.sh missing or not executable", "not all nodes run the Telegram bridge; install/check only if needed")

    @staticmethod
    def _proc_environ(pid: str) -> bytes:
        return Path(f"/proc/{pid}/environ").read_bytes()

    def hande_bridge_processes(self) -> tuple[list[tuple[str, str | None]], list[str]]:
        """Live hande bridge processes as ``(pid, --path)``, plus unreadable PIDs.

        A bridge process is ``python -m telegram_bot --path <home>`` whatever its
        channel; only ``CCC_CHANNEL=hande`` in its environment marks the hande
        unit. That unit is often a *user* unit, so its home comes from its own
        ``--path``, never from the Telegram process or ``/root``. A PID whose
        environment cannot be read (another account's process seen by a
        non-root doctor) is returned separately, never guessed.
        """
        try:
            out = subprocess.run(
                ["ps", "-eo", "pid=,command="], text=True, capture_output=True, timeout=10
            ).stdout
        except Exception:
            return [], []
        found: list[tuple[str, str | None]] = []
        unknown: list[str] = []
        for line in out.splitlines():
            pid, _, command = line.strip().partition(" ")
            if not pid.isdigit() or "telegram_bot" not in command or "--path" not in command:
                continue
            try:
                environ = self._proc_environ(pid)
            except FileNotFoundError:
                continue  # exited between ps and the read
            except OSError:
                unknown.append(pid)
                continue
            if b"CCC_CHANNEL=hande" in environ.split(b"\0"):
                found.append((pid, self.bridge_home_of(command)))
        return found, unknown

    def check_hande_bridge_status(self) -> None:
        """Probe the ``ccc-hande-bridge`` unit itself (#2380).

        ``hande bot health`` judges the native relay bot; this judges the
        bridge that serves its responder socket, through the same
        ``start.sh --status`` output as the Telegram probe. No row on a node
        that neither declares ``hande`` nor runs a hande bridge.
        """
        item = "hande bridge status"
        declared = self.frontends()
        expected = declared is not None and "hande" in declared
        procs, unknown = self.hande_bridge_processes()
        pids = " ".join(pid for pid, _ in procs)
        if not expected:
            if procs:
                self.add("경고", item, f"running but hande not in frontend list (PID: {pids})",
                         "add `hande` to ~/.claude/frontends, or stop/disable ccc-hande-bridge")
            return
        if len(procs) > 1:
            self.add("경고", item, f"degraded (multiple hande bridge processes: {pids})",
                     "inspect each ccc-hande-bridge unit (system and --user) and keep one")
            return
        if not procs and unknown:
            self.add("경고", item, f"unknown (environment unreadable for PID: {' '.join(unknown)})",
                     "run the doctor as root or as the account that runs ccc-hande-bridge")
            return
        start = self.repo / "bridge/start.sh"
        if not os.access(start, os.X_OK):
            self.add("경고", item, "bridge/start.sh missing or not executable",
                     "restore bridge/start.sh in this checkout, then rerun")
            return
        home = (procs[0][1] if procs else None) or os.path.expanduser("~")
        try:
            out = subprocess.run(
                ["bash", str(start), "--path", home, "--channel", "hande", "--status"],
                text=True, capture_output=True, timeout=20,
            )
        except Exception:
            self.add("경고", item, "no status output",
                     "run bridge/start.sh --path <home> --channel hande --status manually")
            return
        output = out.stdout + out.stderr
        detected_provider = self.bridge_status_provider(output)
        if self.telegram_retired() and detected_provider is not None:
            # The Telegram probe above read a stopped bridge: its provider line is
            # always unavailable there, and names whatever the old .env still says.
            self._bridge_provider_state = detected_provider
            self.provider = detected_provider[0]
        klass, status = self.bridge_status_verdict(out.returncode, output)
        action = "none" if klass == "정상" else (
            "check the ccc-hande-bridge unit (systemctl [--user] status ccc-hande-bridge; "
            "Termux: sv status ccc-hande-bridge) and its health.json"
        )
        self.add(klass, item, status, action)

    @staticmethod
    def checkout_root_of(command: str) -> str | None:
        """Extract the ccc-node checkout a bridge command line runs from.

        Handles both deployed ExecStart shapes: `/bin/bash <root>/bridge/start.sh …`
        and `<root>/bridge/venv/bin/python -m telegram_bot …`.
        """
        marker = "/bridge/"
        for token in command.split():
            index = token.find(marker)
            if index > 0:
                return token[:index]
        return None

    def bridge_command_lines(self) -> list[str]:
        """Live bridge process command lines (the source of truth for paths)."""
        try:
            out = subprocess.run(
                ["ps", "-eo", "command"], text=True, capture_output=True, timeout=10
            ).stdout
        except Exception:
            return []
        return [
            line
            for line in out.splitlines()
            if "telegram_bot" in line and "--path" in line and "grep" not in line
        ]

    @staticmethod
    def bridge_home_of(command: str) -> str | None:
        """The --path (bridge home) a bridge command line serves."""
        tokens = command.split()
        for index, token in enumerate(tokens[:-1]):
            if token == "--path":
                return tokens[index + 1]
        return None

    def running_bridge_root(self) -> str | None:
        """The checkout the bridge is ACTUALLY serving from.

        Derived from the live process, never from a path guess: a node can hold
        several checkouts (/opt, /root, /home/<user>) and the first one found on
        disk is not necessarily the live one.
        """
        for line in self.bridge_command_lines():
            root = self.checkout_root_of(line)
            if root:
                return root
        return None

    def running_bridge_home(self) -> str | None:
        """The home the bridge serves, for probes that must target it."""
        for line in self.bridge_command_lines():
            home = self.bridge_home_of(line)
            if home:
                return home
        return None

    def unit_bridge_root(self, unit: Path) -> str | None:
        try:
            text = unit.read_text(errors="replace")
        except OSError:
            return None
        for line in text.splitlines():
            if line.startswith("ExecStart="):
                return self.checkout_root_of(line.split("=", 1)[1])
        return None

    @staticmethod
    def apply_systemd_environment(
        text: str, key: str, current: str | None = None
    ) -> str | None:
        """Apply one unit fragment's bounded Environment= semantics for key.

        Only the named key is retained; neighboring environment values (which
        may contain credentials) are never returned or rendered. ``shlex`` is
        sufficient for the quoted assignment forms used by generated units and
        node-local drop-ins. Malformed lines fail closed and are ignored.
        """

        value = current
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if line.startswith("Environment="):
                payload = line.split("=", 1)[1]
                if not payload:
                    value = None
                    continue
                try:
                    assignments = shlex.split(payload, posix=True)
                except ValueError:
                    continue
                for assignment in assignments:
                    name, separator, assigned = assignment.partition("=")
                    if separator and name == key:
                        value = assigned
            elif line.startswith("UnsetEnvironment="):
                payload = line.split("=", 1)[1]
                try:
                    names = shlex.split(payload, posix=True)
                except ValueError:
                    continue
                if any(name.partition("=")[0] == key for name in names):
                    value = None
        return value

    def bridge_systemd_units(self) -> list[Path]:
        """Known system and per-user unit paths, without invoking systemctl."""

        units = [Path("/etc/systemd/system/ccc-telegram-bridge.service")]
        units.append(
            Path.home() / ".config/systemd/user/ccc-telegram-bridge.service"
        )
        units.extend(
            sorted(
                Path("/home").glob(
                    "*/.config/systemd/user/ccc-telegram-bridge.service"
                )
            )
        )
        return list(dict.fromkeys(units))

    def bridge_unit_environment_value(self, key: str) -> str | None:
        """Read one value from the unit that owns this checkout's bridge.

        A stale twin checkout may have its own unit, so an Environment= value
        is trusted only when that unit's ExecStart matches the running bridge
        root (or this doctor checkout when the process path is unavailable).
        Main-unit and lexically ordered drop-in assignments are applied without
        exposing any other environment values.
        """

        expected_root = self.running_bridge_root() or str(self.repo.resolve())
        for unit in self.bridge_systemd_units():
            declared_root = self.unit_bridge_root(unit)
            if declared_root is None:
                continue
            if Path(declared_root).resolve() != Path(expected_root).resolve():
                continue
            value: str | None = None
            fragments = [unit]
            fragments.extend(sorted(unit.parent.glob(f"{unit.name}.d/*.conf")))
            for fragment in fragments:
                try:
                    text = fragment.read_text(encoding="utf-8")
                except (OSError, UnicodeError):
                    continue
                value = self.apply_systemd_environment(text, key, value)
            if value:
                return value
        return None

    # Units that can start a bridge at boot. Hande-only nodes start it from
    # ccc-hande-bridge.service; checking only the Telegram unit warned "no unit
    # declares it" on nine healthy nodes and never compared the hande unit's
    # checkout at all (#3249).
    BRIDGE_BOOT_UNIT_NAMES = ("ccc-telegram-bridge.service", "ccc-hande-bridge.service")

    def bridge_boot_units(self) -> list[Path]:
        """System and per-user unit files that could start a bridge on boot."""

        units: list[Path] = []
        for name in self.BRIDGE_BOOT_UNIT_NAMES:
            units.append(Path("/etc/systemd/system") / name)
            units.append(Path.home() / ".config/systemd/user" / name)
            units.extend(sorted(Path("/home").glob(f"*/.config/systemd/user/{name}")))
        return list(dict.fromkeys(units))

    def check_bridge_boot_path(self) -> None:
        """The unit that starts the bridge must point at the live checkout (#55 follow-up).

        A unit left pointing at a stale twin checkout is silent: the running
        bridge is healthy, so nothing looks wrong, but the next reboot or
        `systemctl start` serves whatever that stale copy contains. Observed on
        yukson 2026-07-27 — an enabled unit aimed at a checkout 111 commits behind.
        """
        running = self.running_bridge_root()
        if running is None:
            self.add(
                "정상",
                "bridge boot path",
                "no bridge process; nothing to compare",
                "none",
            )
            return
        # The property under test is "whatever restarts the bridge points at the
        # live checkout" — systemd is only how Linux nodes implement it. Termux
        # nodes boot through Termux:Boot, so asking them for a unit reported a
        # correctly-booting node as unprotected (#771).
        if not self.has_systemd():
            self.check_bridge_boot_path_termux(running)
            return
        checked = 0
        for unit in self.bridge_boot_units():
            declared = self.unit_bridge_root(unit)
            if declared is None:
                continue
            checked += 1
            if declared != running:
                self.add(
                    "수동필요",
                    "bridge boot path",
                    f"{unit} starts {declared} but the bridge runs from {running}",
                    "point ExecStart/WorkingDirectory at the running checkout, or "
                    "disable the unit; a reboot would otherwise serve the stale copy",
                )
                return
        if checked:
            self.add("정상", "bridge boot path", f"unit and runtime agree ({running})", "none")
        else:
            self.add(
                "경고",
                "bridge boot path",
                f"bridge runs from {running} but no unit declares it",
                "nothing restarts the bridge on reboot; install the systemd unit if this node should self-start",
            )

    # #1877 drop-in written by bridge/service-systemd.sh (install / memory-guard).
    MEMORY_GUARD_DROPIN = "10-ccc-memory-guard.conf"
    BRIDGE_UNIT_RE = re.compile(r"^ccc-[a-z0-9-]*bridge[a-z0-9-]*\.service$")

    def bridge_memory_guard_unit_dirs(self) -> list[tuple[Path, str, bool]]:
        """(unit dir, scope, runtime-queryable) for the bridge memory-guard check.

        ``CCC_DOCTOR_BRIDGE_UNIT_DIRS`` (``os.pathsep``-separated) replaces the
        scanned directories and is treated as system scope (test seam). Other
        accounts' user units are inspected for the drop-in only: this account's
        ``systemctl --user`` cannot see their runtime state.
        """
        override = os.environ.get("CCC_DOCTOR_BRIDGE_UNIT_DIRS")
        if override is not None:
            return [(Path(part), "system", True) for part in override.split(os.pathsep) if part]
        own_user = Path.home() / ".config/systemd/user"
        dirs: list[tuple[Path, str, bool]] = [
            (Path("/etc/systemd/system"), "system", True),
            (own_user, "user", True),
        ]
        for other in sorted(Path("/home").glob("*/.config/systemd/user")):
            if other != own_user:
                dirs.append((other, "user", False))
        return dirs

    def _systemctl_show(self, scope: str, unit: str, props: list[str]) -> dict[str, str] | None:
        """Read-only ``systemctl show``; None when it cannot be asked or fails."""
        binary = os.environ.get("CCC_DOCTOR_SYSTEMCTL_BIN", "systemctl")
        executable = shutil.which(binary) if binary else None
        if not executable:
            return None
        args = [executable] + (["--user"] if scope == "user" else []) + ["show", unit]
        for prop in props:
            args += ["-p", prop]
        timeout = subprocess_timeout()
        try:
            proc = subprocess.run(
                args, text=True, capture_output=True, stdin=subprocess.DEVNULL,
                check=False, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            self.note_timeout(f"systemctl show {unit}", timeout)
            return None
        except OSError:
            return None
        if proc.returncode != 0:
            return None
        values: dict[str, str] = {}
        for line in proc.stdout.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                values[key.strip()] = value.strip()
        return values

    @staticmethod
    def _memory_guard_wanted(text: str) -> dict[str, str]:
        """Last Memory{High,Max,SwapMax}= assignment in a drop-in (systemd semantics)."""
        wanted: dict[str, str] = {}
        for raw in text.splitlines():
            key, sep, value = raw.strip().partition("=")
            if sep and key in ("MemoryHigh", "MemoryMax", "MemorySwapMax"):
                wanted[key] = value.strip()
        return wanted

    @staticmethod
    def _cgroup_value_label(value: str) -> str:
        return f"{int(value) // 1048576}M" if value.isdigit() else value

    def check_bridge_memory_guard(self) -> None:
        """Bridge units carry the #1877 memory guard, and it reached the running cgroup.

        Two silent gaps (#2545): no ``10-ccc-memory-guard.conf`` at all (one
        runaway child OOM-kills the whole bridge unit, 2026-09-25), and a
        drop-in that was only daemon-reloaded, which leaves an ACTIVE unit's
        cgroup at memory.high/max=max until restart. A third: a drop-in from
        before the hard-stop guard (no ``MemorySwapMax``) has a throttle line
        below MemoryMax, so a runaway child stalls the host instead of being
        killed (2026-12-30). Read-only: unit files,
        ``systemctl show`` and the cgroup files. Non-systemd hosts (Termux) skip.
        """
        item = "bridge memory guard"
        override = os.environ.get("CCC_DOCTOR_BRIDGE_UNIT_DIRS")
        if override is None and not self.has_systemd():
            self.add("정상", item, "해당 없음 (no systemd on this host)", "none")
            return
        units: list[tuple[Path, str, bool]] = []
        for unit_dir, scope, queryable in self.bridge_memory_guard_unit_dirs():
            try:
                candidates = sorted(unit_dir.glob("ccc-*bridge*.service"))
            except OSError:
                continue
            for unit in candidates:
                if self.BRIDGE_UNIT_RE.match(unit.name) and unit.is_file():
                    units.append((unit, scope, queryable))
        if not units:
            self.add("정상", item, "no bridge systemd unit found", "none")
            return
        for unit, scope, queryable in units:
            self._check_unit_memory_guard(unit, scope, queryable)

    def _check_unit_memory_guard(self, unit: Path, scope: str, queryable: bool) -> None:
        name = unit.name
        label = f"bridge memory guard ({name}{' [user]' if scope == 'user' else ''})"
        rerun = (
            f"BRIDGE_SERVICE_NAME={name[: -len('.service')]} bridge/service-systemd.sh "
            "memory-guard (no restart; ~3 GB nodes: set CCC_BRIDGE_MEMORY_HIGH/MAX first, #2545)"
        )
        dropin = unit.parent / f"{name}.d" / self.MEMORY_GUARD_DROPIN
        try:
            text = _read_regular_text(dropin)
        except (OSError, UnicodeError):
            text = None
        if text is None:
            self.add(
                "경고", label,
                "no memory guard drop-in (MemoryHigh/MemoryMax unset, OOMPolicy=stop)",
                f"run {rerun}",
            )
            return
        if not queryable:
            self.add("정상", label, "drop-in present; runtime not checked (another account's user unit)", "none")
            return
        props = self._systemctl_show(scope, name, ["ActiveState", "ControlGroup"])
        if props is None:
            self.add(
                "경고", label, "drop-in present; 확인 불가 (systemctl show failed)",
                f"inspect with: systemctl {'--user ' if scope == 'user' else ''}show {name} -p ActiveState -p ControlGroup",
            )
            return
        state = props.get("ActiveState") or "unknown"
        if state != "active":
            self.add("정상", label, f"drop-in present; unit {state} (limits apply at next start)", "none")
            return
        cgroup = props.get("ControlGroup") or ""
        if not cgroup:
            self.add("정상", label, "drop-in present; active unit reports no ControlGroup", "none")
            return
        root = Path(os.environ.get("CCC_DOCTOR_CGROUP_ROOT") or "/sys/fs/cgroup")
        cg_dir = root / cgroup.lstrip("/")
        current: dict[str, str] = {}
        for key, filename in (("MemoryHigh", "memory.high"), ("MemoryMax", "memory.max")):
            try:
                value = _read_regular_text(cg_dir / filename)
            except (OSError, UnicodeError):
                value = None
            if value is None:
                self.add(
                    "정상", label,
                    "drop-in present; cgroup v2 memory files unavailable (runtime not verified)",
                    "none",
                )
                return
            current[key] = value.strip()
        wanted = self._memory_guard_wanted(text)
        unapplied = [
            key for key in ("MemoryHigh", "MemoryMax")
            if current[key] == "max" and wanted.get(key, "") != "infinity"
        ]
        shown = (
            f"memory.high={self._cgroup_value_label(current['MemoryHigh'])} "
            f"memory.max={self._cgroup_value_label(current['MemoryMax'])}"
        )
        if unapplied:
            self.add(
                "경고", label,
                f"drop-in present but running cgroup {shown} — {'/'.join(unapplied)} not applied (daemon-reload only)",
                f"rerun {rerun}; it applies the limits with set-property --runtime",
            )
            return
        if "MemorySwapMax" not in wanted and current["MemoryHigh"] != "max":
            self.add(
                "경고", label,
                f"old guard ({shown}, no swap limit) throttles a runaway child instead of ending it",
                f"rerun {rerun}; it drops MemoryHigh, keeps MemoryMax and adds MemorySwapMax",
            )
            return
        self.add("정상", label, f"guard applied to running cgroup ({shown})", "none")

    def _served_project_root(self) -> Path:
        """Bridge home this doctor diagnoses: override, live same-checkout home, or HOME.

        The live bridge's home is trusted only when it runs from this doctor's
        checkout, so a fixture or twin checkout never reads another node's state.
        """
        project_override = os.environ.get("CCC_DOCTOR_BRIDGE_PROJECT_ROOT")
        running_root = self.running_bridge_root()
        same_live_checkout = (
            running_root is not None
            and Path(running_root).resolve() == self.repo.resolve()
        )
        return Path(
            project_override
            or (self.running_bridge_home() if same_live_checkout else None)
            or self.claude_dir.parent
        ).expanduser()

    def check_continuation_state(self) -> None:
        """Report the opt-in baton monitor and its owner-only state directory."""

        project_root = self._served_project_root()
        state_dir = project_root / ".telegram_bot" / "continuation"
        configured = self.bridge_unit_environment_value(
            "CCC_CONTINUATION_ENABLED"
        ) or os.environ.get("CCC_CONTINUATION_ENABLED")
        if configured is None:
            # Code default since 2026-09-15: the monitor is on unless opted out.
            enabled = True
            configuration = "enabled (default)"
        else:
            enabled = configured.strip().lower() not in {
                "0",
                "false",
                "no",
                "off",
            }
            configuration = "enabled" if enabled else "disabled (opt-out)"

        try:
            metadata = state_dir.lstat()
        except FileNotFoundError:
            self.add(
                "정상",
                "continuation state",
                f"configured={configuration}; state=not-created",
                "none",
            )
            return
        except OSError:
            self.add(
                "수동필요",
                "continuation state",
                f"configured={configuration}; state=unreadable",
                "inspect the bridge continuation state path without exposing queue contents",
            )
            return

        mode = stat.S_IMODE(metadata.st_mode)
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            self.add(
                "수동필요",
                "continuation state",
                f"configured={configuration}; state=unsafe-type",
                "replace the continuation state path with an owner-only real directory",
            )
            return
        if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
            self.add(
                "수동필요",
                "continuation state",
                f"configured={configuration}; state=wrong-owner",
                "restore process ownership before registering or cancelling continuations",
            )
            return
        if mode & 0o022:
            self.add(
                "수동필요",
                "continuation state",
                f"configured={configuration}; state=unsafe-mode-{mode:04o}",
                f"chmod 700 {state_dir} and inspect the creator before enabling continuation",
            )
            return
        self.add(
            "정상",
            "continuation state",
            f"configured={configuration}; state=private-{mode:04o}",
            "none",
        )

    def _bridge_session_stores(self) -> list[Path]:
        """Existing Telegram + Matrix + hande ``sessions.json`` of the served bridge home."""
        project = self._served_project_root()
        candidates = [
            project / ".telegram_bot" / "sessions.json",
            project / ".ccc-matrix" / "sessions.json",
            project / ".ccc-hande" / "sessions.json",
        ]
        if os.environ.get("BOT_DATA_DIR"):
            # A doctor run from inside one frontend inherits only its data dir.
            candidates.insert(0, Path(os.environ["BOT_DATA_DIR"]).expanduser() / "sessions.json")
        stores: list[Path] = []
        for candidate in candidates:
            if candidate.exists() and candidate not in stores:
                stores.append(candidate)
        return stores

    def check_session_scope_rows(self) -> None:
        """Flag group rows still resuming a DM-derived session id (#2075).

        #2092 keyed the runner lookups by conversation; rows a pre-fix seed or
        runner already filled with a DM session id keep resuming it inside the
        room. Read-only and body-free: counts only, never keys or session ids.
        The fix is the operator-run ``scripts/ccc_session_scope_audit.py``.
        """
        stores = self._bridge_session_stores()
        if not stores:
            return
        item = "session scope rows"
        tool = "python3 scripts/ccc_session_scope_audit.py"
        try:
            here = str(Path(__file__).resolve().parent)
            if here not in sys.path:
                sys.path.insert(0, here)
            import ccc_session_scope_audit as audit_mod
        except Exception:
            self.add("경고", item, "audit module unavailable", f"run {tool} from the checkout")
            return
        flagged = unreadable = 0
        for store in stores:
            try:
                flagged += len(audit_mod.audit_store(store).flagged)
            except Exception:
                unreadable += 1
        if flagged:
            self.add(
                "경고",
                item,
                f"DEFECT: {flagged} group/room session row(s) still resume a DM-derived "
                f"session id (#2075); stores={len(stores)} unreadable={unreadable}",
                f"review {tool} (dry-run), then stop the bridge and re-run it with "
                "--apply (backs up first; docs/bridge-ops.md)",
            )
        elif unreadable:
            self.add(
                "경고",
                item,
                f"unreadable store(s)={unreadable} of {len(stores)}",
                f"run {tool} as the bridge user",
            )
        else:
            self.add("정상", item, f"stores={len(stores)} flagged=0", "none")

    # Aborts that a scheduled tick cannot clear on its own: a human has to put
    # the managed checkout back. These make the node fail doctor's exit code,
    # because the node silently stops receiving harness updates until fixed
    # (#1039, #1061, #1328). `fetch-failed` is deliberately absent — it is
    # transient and the next tick may well succeed.
    _SELF_UPDATE_MANUAL_REASONS = frozenset({"wrong-branch", "dirty-tree", "no-repo"})

    # How much of the log tail to inspect. The file interleaves plain
    # `<ts> <verb> k=v` lines with JSONL audit records, and a single run emits
    # many non-terminal lines (per-service, per-installer), so the window has to
    # be generous enough to reach the previous terminal record.
    _SELF_UPDATE_LOG_TAIL_BYTES = 65536

    # An envelope waits for the central publisher's next collect sweep, which
    # opens a bounded number of intake PRs per run. Some queueing is normal;
    # two weeks without a pickup is not — that is the interval over which a
    # missing collect-nodes entry, a stopped collect cron, or a per-run PR cap
    # too small for the fleet's staging rate all look identical from here.
    _PROMOTION_BACKLOG_STALE_DAYS = 14

    def check_skill_promotion_backlog(self) -> None:
        """Report skill-promotion envelopes the central publisher never collected.

        Ordinary nodes only stage envelopes into
        `state/skill-promotion/outbox/`; a separately enabled publisher node
        collects them over SSH and opens intake PRs. That split means a node
        cannot observe its own promotion failure: staging keeps reporting `ok`
        while the envelopes silently pile up because the publisher never picks
        them up. Field precedent — a node stayed uncollected for ~30 days and
        the gap was found only by reading the outbox by hand.

        The verdict keys off the OLDEST envelope, not the count. A large but
        moving queue is healthy; a small queue whose oldest entry predates the
        threshold means pickup has stopped for this node.
        """
        item = "skill-promotion backlog"
        state_dir = Path(
            os.environ.get("CCC_STATE_DIR") or (self.claude_dir / "state")
        ).expanduser()
        outbox = state_dir / "skill-promotion" / "outbox"
        if outbox.is_symlink() or not outbox.is_dir():
            # Promotion is opt-in; an absent outbox is not drift.
            self.add("정상", item, "outbox=absent", "none")
            return
        try:
            oldest: float | None = None
            pending = 0
            for entry in outbox.iterdir():
                if entry.is_symlink() or not entry.is_file() or entry.suffix != ".json":
                    continue
                pending += 1
                mtime = entry.stat().st_mtime
                if oldest is None or mtime < oldest:
                    oldest = mtime
        except OSError:
            self.add(
                "수동필요",
                item,
                "outbox=unreadable",
                f"inspect {outbox} permissions; promotion backlog cannot be verified",
            )
            return

        if not pending or oldest is None:
            self.add("정상", item, "pending=0", "none")
            return

        age_days = int((time.time() - oldest) // 86400)
        status = f"pending={pending}; oldest={age_days}d"
        if age_days < self._PROMOTION_BACKLOG_STALE_DAYS:
            self.add("정상", item, status, "none")
            return
        self.add(
            "경고",
            item,
            status,
            "the central publisher has not collected this node for "
            f"{age_days}d; verify this node is listed in the publisher's "
            "skill-promotion.collect-nodes, that its collect cron still runs, "
            "and that max_prs_per_run keeps up with the fleet's staging rate",
        )

    _PRESCREEN_STALE_DAYS = 3

    def check_skill_prescreen(self) -> None:
        """Pre-screen reviewer health for the undecided draft queue (#2183).

        `prescreen.py` writes `state/prescreen-last.json` after every run.
        Absent means the step never ran here (not drift on a node without a
        queue). A last run older than 3 days while undecided drafts exist, a
        run that ended `reviewer-down`/`handler-unavailable`/
        `procedure-unavailable`, or a run where every attempt errored means
        the human gate is back to reading everything unaided.
        """
        item = "skill-autosave prescreen"
        state_dir = Path(
            os.environ.get("CCC_STATE_DIR") or (self.claude_dir / "state")
        ).expanduser()
        last_path = state_dir / "prescreen-last.json"
        pending = state_dir / "pending-skills"
        has_queue = pending.is_dir() and not pending.is_symlink()
        if last_path.is_symlink() or not last_path.is_file():
            self.add("정상", item, "last=never" + ("; queue=present" if has_queue else "; queue=absent"), "none")
            return
        try:
            last = json.loads(last_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.add("수동필요", item, "last=unreadable", f"inspect {last_path}")
            return
        if not isinstance(last, dict):
            self.add("수동필요", item, "last=malformed", f"inspect {last_path}")
            return
        status = str(last.get("status", "unknown"))
        ts = self._parse_ledger_ts(last.get("ts"))
        age_days = None if ts is None else int((time.time() - ts) // 86400)
        reviewed = int(last.get("reviewed") or 0)
        errors = int(last.get("errors") or 0)
        archived = len(last.get("archived") or [])
        summary = f"last={age_days}d status={status} reviewed={reviewed} archived={archived} errors={errors}"
        hint = "run `ccc-skill-autosave.sh prescreen --dry-run`, then check REVIEW_AGENT_BIN/ARGS and the handler path in the sweep log"
        if status in {"reviewer-down", "handler-unavailable", "procedure-unavailable"}:
            self.add("경고", item, summary, hint)
            return
        if reviewed == 0 and errors > 0:
            self.add("경고", item, summary, hint)
            return
        if has_queue and age_days is not None and age_days >= self._PRESCREEN_STALE_DAYS:
            self.add("경고", item, summary, "the nightly sweep has not pre-screened for 3+ days; check the skill-autosave cron and the sweep log")
            return
        self.add("정상", item, summary, "none")

    _PENDING_BACKLOG_WARN_DAYS = 60
    _PENDING_DECIDED_RE = re.compile(r"\.(approved|rejected|installed)-[0-9]+$")
    _PENDING_STAMP_RE = re.compile(r"^(\d{8})-(\d{6})-")

    def check_skill_pending_backlog(self) -> None:
        """Undecided autosave drafts that have waited past 60 days (#2184).

        The human gate (#2011-B) keeps a draft in `state/pending-skills/`
        until `/skillsuggest` decides it; the nightly sweep now expires
        drafts past 90 days into the archive root. This check fires before
        that: an undecided draft older than 60 days means the queue is not
        being reviewed and the 90-day expiry is about to discard work nobody
        looked at. Decided (`.approved-/.rejected-/.installed-`),
        human-approved (`meta.approved.json`) and incremental-proposal
        (`proposal.json`) entries are not part of the undecided queue. Age
        is `meta.json:staged_at`, then the directory stamp, then mtime —
        the same order `pending_expire.py` uses, so the two agree.
        """
        item = "skill-autosave pending backlog"
        state_dir = Path(
            os.environ.get("CCC_STATE_DIR") or (self.claude_dir / "state")
        ).expanduser()
        pending = state_dir / "pending-skills"
        if pending.is_symlink() or not pending.is_dir():
            self.add("정상", item, "queue=absent", "none")
            return
        expire_raw = os.environ.get("CCC_SKILL_PENDING_EXPIRE_DAYS", "")
        expire = "off" if expire_raw == "0" else (expire_raw if expire_raw.isdigit() else "90")
        now = time.time()
        undecided = 0
        over = 0
        oldest: float | None = None
        try:
            entries = sorted(pending.iterdir(), key=lambda p: p.name)
        except OSError:
            self.add("수동필요", item, "queue=unreadable", f"inspect {pending} permissions")
            return
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir():
                continue
            if self._PENDING_DECIDED_RE.search(entry.name):
                continue
            if (entry / "meta.approved.json").exists() or (entry / "proposal.json").exists():
                continue
            staged = self._pending_staged_at(entry)
            if staged is None:
                continue
            undecided += 1
            if oldest is None or staged < oldest:
                oldest = staged
            if now - staged >= self._PENDING_BACKLOG_WARN_DAYS * 86400:
                over += 1
        if undecided == 0:
            self.add("정상", item, f"undecided=0; expire={expire}d", "none")
            return
        oldest_days = int((now - (oldest or now)) // 86400)
        status = f"undecided={undecided}; over{self._PENDING_BACKLOG_WARN_DAYS}d={over}; oldest={oldest_days}d; expire={expire}d"
        if over == 0:
            self.add("정상", item, status, "none")
            return
        self.add(
            "경고",
            item,
            status,
            "review the queue with /skillsuggest before the 90-day expiry archives it "
            "(ccc-skill-autosave.sh pending-expire --dry-run lists what the next sweep "
            "would move; pending-restore <name> brings a draft back)",
        )

    def _pending_staged_at(self, entry: Path) -> float | None:
        meta = entry / "meta.json"
        try:
            if meta.is_file() and not meta.is_symlink() and meta.stat().st_size <= 65536:
                data = json.loads(meta.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    parsed = self._parse_ledger_ts(data.get("staged_at"))
                    if parsed is not None:
                        return parsed
        except (OSError, ValueError):
            pass
        match = self._PENDING_STAMP_RE.match(entry.name)
        if match:
            try:
                return time.mktime(time.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S")) - time.timezone
            except (ValueError, OverflowError):
                pass
        try:
            return entry.lstat().st_mtime
        except OSError:
            return None

    _DISPATCH_GAP_WINDOW_DAYS = 14
    _DISPATCH_GAP_MIN_AGE_HOURS = 2
    _DISPATCH_GAP_LEDGER_MAX_BYTES = 32 * 1024 * 1024
    _DISPATCH_GAP_HINTS = {
        "dispatch_broker_unreachable": (
            "the publisher cannot read the T1 broker's /workers (401/unreachable) — "
            "after an edge-secret rotation re-sync A2A_EDGE_SECRET in the publisher's "
            "~/.a2a-broker-edge.env from the broker .env (runbook RB-990) and rerun collect"
        ),
        "dispatch_secret_missing": (
            "A2A_EDGE_SECRET is absent from the collect environment — restore the "
            "publisher edge env file (CCC_A2A_EDGE_ENV) and rerun collect"
        ),
        "dispatch_no_reviewer_online": (
            "no keyring reviewer other than the author is online on the T1 broker — "
            "check the reviewer workers' a2a-hermes-worker units and broker tunnels"
        ),
        "dispatch_ci_not_green": (
            "the `skills` check on the intake head is not green — fix the intake "
            "validation failure; the redispatch sweep retries once it passes"
        ),
        # #3149: with the switch off no skip row is ever written, so the
        # verdict used to name whatever stale skip code was last in the ledger.
        "dispatch_disabled": (
            "the publisher's review dispatch is off (the last collect ran with "
            "switches.dispatch=false) — restore ~/.claude/state/skill-promotion.dispatch "
            "(`true`, 0600) or set CCC_SKILL_PROMOTION_DISPATCH=1; the next collect "
            "re-dispatches the owed intake PRs"
        ),
    }

    def _promotion_last_collect(self, state_dir: Path) -> dict | None:
        """The persisted last collect result (#2203), or None when absent,
        oversized or unreadable — callers that need a verdict on those states
        use check_skill_promotion_last_collect's own reporting."""
        path = state_dir / "skill-promotion" / "last-collect.json"
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > self._LAST_COLLECT_MAX_BYTES:
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def check_skill_promotion_dispatch_gap(self) -> None:
        """Publisher-side: intake PRs opened but never handed to an A2A reviewer.

        The publish path dispatches the review round once, when the intake PR
        opens, and a skip used to be final and invisible (the cron log kept a
        500-byte digest). Field case 2026-10-05~07: a T1 edge-secret rotation
        missed the publisher's env file, every dispatch skipped with
        `dispatch_broker_unreachable`, and nine intake PRs waited unreviewed
        with no alert. This check reads the publisher ledger: `pr-opened`
        rows in the window without an `a2a-dispatch` row for the same branch
        are a gap; the latest `a2a-dispatch-skipped` code names the cause.
        Ordinary nodes have no ledger — absence is not drift.
        """
        item = "skill-promotion dispatch gap"
        state_dir = Path(
            os.environ.get("CCC_STATE_DIR") or (self.claude_dir / "state")
        ).expanduser()
        ledger = state_dir / "skill-promotion" / "ledger.jsonl"
        if ledger.is_symlink() or not ledger.is_file():
            self.add("정상", item, "ledger=absent", "none")
            return
        try:
            if ledger.stat().st_size > self._DISPATCH_GAP_LEDGER_MAX_BYTES:
                self.add("경고", item, "ledger=oversized", f"rotate or archive {ledger}; dispatch gap cannot be verified")
                return
            text = ledger.read_text(encoding="utf-8")
        except OSError:
            self.add("수동필요", item, "ledger=unreadable", f"inspect {ledger} permissions; dispatch gap cannot be verified")
            return
        now = time.time()
        window_start = now - self._DISPATCH_GAP_WINDOW_DAYS * 86400
        opened: dict[str, float] = {}
        dispatched: set[str] = set()
        last_skip: tuple[float, str] | None = None
        for line in text.splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            ts = self._parse_ledger_ts(row.get("ts"))
            kind = row.get("kind")
            branch = row.get("branch")
            if kind is None and row.get("outcome") in {"pr-opened", "existing-pr"}:
                if isinstance(branch, str) and branch.startswith("skill-intake/") and ts is not None and ts >= window_start:
                    opened[branch] = min(ts, opened.get(branch, ts))
            elif kind == "a2a-dispatch" and isinstance(branch, str):
                dispatched.add(branch)
            elif kind == "a2a-dispatch-skipped" and ts is not None and ts >= window_start:
                # #3149: only skips inside the window may explain a gap — a
                # weeks-old code is not the cause of today's undispatched PR.
                code = str(row.get("code", "")) or "unknown"
                if last_skip is None or ts >= last_skip[0]:
                    last_skip = (ts, code)
        if not opened:
            self.add("정상", item, f"intake=0 (window {self._DISPATCH_GAP_WINDOW_DAYS}d)", "none")
            return
        min_age = self._DISPATCH_GAP_MIN_AGE_HOURS * 3600
        gap = [b for b, ts in opened.items() if b not in dispatched and now - ts >= min_age]
        if not gap:
            self.add("정상", item, f"intake={len(opened)}; undispatched=0", "none")
            return
        oldest_hours = int((now - min(opened[b] for b in gap)) // 3600)
        code = last_skip[1] if last_skip else "unrecorded"
        last_collect = self._promotion_last_collect(state_dir)
        switches = last_collect.get("switches") if last_collect else None
        if (
            last_collect is not None
            and last_collect.get("publisher_enabled") is True
            and isinstance(switches, dict)
            and switches.get("dispatch") is False
        ):
            code = "dispatch_disabled"
        status = f"undispatched={len(gap)}/{len(opened)}; oldest={oldest_hours}h; last_skip={code}"
        hint = self._DISPATCH_GAP_HINTS.get(
            code,
            "run `ccc-skill-promotion.py collect` on the publisher — the redispatch sweep retries "
            "up to 3 owed intake PRs per cycle; read skill-promotion/last-collect.json for the skip code",
        )
        self.add("경고", item, status, hint)

    _LAST_COLLECT_MAX_BYTES = 1024 * 1024
    _LAST_COLLECT_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}$")
    _LAST_COLLECT_SOURCE_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
    _LAST_COLLECT_HINTS = {
        "lock_timeout": (
            "the nightly collect could not take promotion.lock within its bounded wait — "
            "another holder (a frequent `collect --results-only` cron or a manual collect) "
            "overlapped the autosave window; move that job off the window or raise "
            "CCC_SKILL_PROMOTION_LOCK_WAIT_SEC, then rerun collect"
        ),
    }

    def check_skill_promotion_last_collect(self) -> None:
        """Publisher-side: did the most recent autosave collect actually run?

        #2232: a collect that lost `promotion.lock` used to report
        `ok: true, status: "locked"`, so a whole nightly cycle was skipped with
        nothing failing anywhere. The sweep now persists every collect result to
        `skill-promotion/last-collect.json` (#2203) and fails a bounded-wait
        collect with `code: lock_timeout`; this row reads that file so a
        skipped or failed cycle is visible. The file is overwritten each cycle,
        so the warning clears on the next good run. Ordinary nodes never write
        it — absence is not drift.
        """
        item = "skill-promotion last collect"
        state_dir = Path(
            os.environ.get("CCC_STATE_DIR") or (self.claude_dir / "state")
        ).expanduser()
        path = state_dir / "skill-promotion" / "last-collect.json"
        if path.is_symlink() or not path.is_file():
            self.add("정상", item, "last-collect=absent", "none")
            return
        try:
            info = path.stat()
            if info.st_size > self._LAST_COLLECT_MAX_BYTES:
                self.add("경고", item, "last-collect=oversized", f"inspect {path}; the last collect cannot be verified")
                return
            data = json.loads(path.read_text(encoding="utf-8"))
        except OSError:
            self.add("수동필요", item, "last-collect=unreadable", f"inspect {path} permissions; the last collect cannot be verified")
            return
        except ValueError:
            data = None
        if not isinstance(data, dict):
            self.add("경고", item, "last-collect=malformed", f"inspect {path}; rerun collect to rewrite it")
            return
        age = f"age={int(max(0.0, time.time() - info.st_mtime) // 3600)}h"
        raw_code = data.get("code")
        code = raw_code if isinstance(raw_code, str) and self._LAST_COLLECT_CODE_RE.match(raw_code) else None
        if data.get("ok") is not True:
            errors = data.get("errors")
            error_count = len(errors) if isinstance(errors, list) else 0
            self.add(
                "경고",
                item,
                f"ok=false; code={code or 'none'}; errors={error_count}; {age}",
                self._LAST_COLLECT_HINTS.get(
                    code or "",
                    f"read {path} (code/errors) and the autosave log's promotion-collect line, "
                    "fix the cause, then rerun collect",
                ),
            )
            return
        if data.get("status") == "locked":
            self.add(
                "경고",
                item,
                f"status=locked (cycle skipped); {age}",
                "the last collect lost promotion.lock and processed nothing; check which job "
                "held the lock at that time and rerun collect",
            )
            return
        published = data.get("published")
        count = len(published) if isinstance(published, list) else 0
        blocked = data.get("blocked")
        if isinstance(blocked, list) and blocked:
            # #2285: an exporter skip (triggerless legacy envelope left in place
            # at its source) no longer fails the collect, but it never drains on
            # its own either — surface it until someone fixes or quarantines it.
            sources = sorted({
                str(row.get("source")) for row in blocked
                if isinstance(row, dict) and isinstance(row.get("source"), str)
                and self._LAST_COLLECT_SOURCE_RE.match(row["source"])
            })
            self.add(
                "경고",
                item,
                f"ok; published={count}; blocked={len(blocked)} sources={','.join(sources[:8]) or 'unknown'}; {age}",
                f"read {path} `blocked` (source/name/code). A triggerless legacy envelope stays "
                "at its source and is never exported: add a usage condition through the "
                "candidate's normal review path, or move the envelope out of that node's "
                "skill-promotion/outbox into a dated dropped-* directory",
            )
            return
        self.add("정상", item, f"ok; published={count}; {age}", "none")

    _PUBLISHER_HISTORY_DAYS = 30
    _SWITCH_FLAG_FILES = {
        "dispatch": "skill-promotion.dispatch",
        "revise": "skill-promotion.revise",
    }

    def _recent_publish_activity_days(self, ledger: Path) -> int | None:
        """Days since the newest publisher-only ledger row (an opened intake PR
        or any `a2a-*` row) within _PUBLISHER_HISTORY_DAYS, else None. Ordinary
        nodes only ever write `staged` rows to their ledger."""
        try:
            if ledger.is_symlink() or not ledger.is_file() or ledger.stat().st_size > self._DISPATCH_GAP_LEDGER_MAX_BYTES:
                return None
            text = ledger.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        now = time.time()
        cutoff = now - self._PUBLISHER_HISTORY_DAYS * 86400
        newest: float | None = None
        for line in text.splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            kind = str(row.get("kind") or "")
            if not (row.get("outcome") in {"pr-opened", "existing-pr"} or kind.startswith("a2a-")):
                continue
            ts = self._parse_ledger_ts(row.get("ts"))
            if ts is not None and ts >= cutoff and (newest is None or ts > newest):
                newest = ts
        return None if newest is None else int(max(0.0, now - newest) // 86400)

    def check_skill_promotion_switches(self) -> None:
        """Publisher-side: are the promotion switches the publisher needs on?

        #3149: `skill-promotion.publisher` vanished on 2026-11-28 and only the
        publisher flag was restored on 12-03; `.dispatch` and `.revise` stayed
        missing, so every collect said `publisher_enabled: true` while intake
        PRs were never reviewed. The promoter now reports its effective
        switches in the collect result (`switches`); this row compares them.
        A node whose last collect ran with the publisher off is only drift if
        it published recently — ordinary nodes run the same collect and are
        never publishers.
        """
        item = "skill-promotion switches"
        state_dir = Path(
            os.environ.get("CCC_STATE_DIR") or (self.claude_dir / "state")
        ).expanduser()
        data = self._promotion_last_collect(state_dir)
        if data is None:
            self.add("정상", item, "last-collect=absent", "none")
            return
        if data.get("publisher_enabled") is not True:
            ago = self._recent_publish_activity_days(state_dir / "skill-promotion" / "ledger.jsonl")
            if ago is None:
                self.add("정상", item, "publisher=off (not a publisher)", "none")
                return
            self.add(
                "경고",
                item,
                f"publisher=off; published {ago}d ago",
                "this node ran the publisher within the last "
                f"{self._PUBLISHER_HISTORY_DAYS} days but its last collect had it off — intake, "
                "results and promotion are all stopped. Restore ~/.claude/state/skill-promotion.publisher "
                "(`true`, 0600) or set CCC_SKILL_PROMOTION_PUBLISHER=1; if the publisher moved on "
                "purpose, archive this node's skill-promotion/ledger.jsonl",
            )
            return
        switches = data.get("switches")
        if not isinstance(switches, dict):
            self.add("정상", item, "publisher=on; switches=unreported", "none")
            return
        off = [name for name in ("dispatch", "revise") if switches.get(name) is False]
        mode = switches.get("auto_approve")
        mode_text = mode if isinstance(mode, str) and self._LAST_COLLECT_CODE_RE.match(mode.replace("-", "_")) else "unknown"
        blocker = switches.get("auto_approve_blocker")
        blocker_text = blocker if isinstance(blocker, str) and self._LAST_COLLECT_CODE_RE.match(blocker) else None
        if not off and not blocker_text:
            self.add("정상", item, f"publisher=on; dispatch=on; revise=on; auto_approve={mode_text}", "none")
            return
        status = "publisher=on"
        if off:
            status += f"; off={','.join(off)}"
        if blocker_text:
            status += f"; auto_approve_blocker={blocker_text}"
        hints = []
        if off:
            hints.append(
                "restore "
                + ", ".join(f"~/.claude/state/{self._SWITCH_FLAG_FILES[name]}" for name in off)
                + " (`true`, 0600) or the matching CCC_SKILL_PROMOTION_* env — with dispatch off no "
                "intake PR is reviewed, with revise off no revise verdict reaches its author"
            )
        if blocker_text:
            hints.append(
                f"auto-approve is on but cannot run ({blocker_text}) — check "
                "CCC_SKILL_PROMOTION_APPROVE_SSH_TARGET and the approve-via-relay.sh helper"
            )
        self.add("경고", item, status, "; ".join(hints))

    _AUTOAPPROVE_WINDOW_DAYS = 14

    def check_skill_promotion_auto_approve(self) -> None:
        """Publisher-side: did the latest promote-PR auto-approval succeed?

        #3149: on 2026-12-14 the first auto-approval after a credential-copy
        cleanup failed with `approve_exit_65` (the review profile no longer
        existed on the configured ssh target). The ledger kept one
        `approve-failed` row and nothing reported it. Only the newest row in
        the window counts: a later success clears an earlier failure.
        """
        item = "skill-promotion auto-approve"
        state_dir = Path(
            os.environ.get("CCC_STATE_DIR") or (self.claude_dir / "state")
        ).expanduser()
        ledger = state_dir / "skill-promotion" / "ledger.jsonl"
        if ledger.is_symlink() or not ledger.is_file():
            self.add("정상", item, "ledger=absent", "none")
            return
        try:
            if ledger.stat().st_size > self._DISPATCH_GAP_LEDGER_MAX_BYTES:
                self.add("경고", item, "ledger=oversized", f"rotate or archive {ledger}; auto-approval cannot be verified")
                return
            text = ledger.read_text(encoding="utf-8", errors="replace")
        except OSError:
            self.add("수동필요", item, "ledger=unreadable", f"inspect {ledger} permissions; auto-approval cannot be verified")
            return
        now = time.time()
        window_start = now - self._AUTOAPPROVE_WINDOW_DAYS * 86400
        latest: tuple[float, dict] | None = None
        failures = 0
        for line in text.splitlines():
            if "a2a-promote-autoapprove" not in line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict) or row.get("kind") != "a2a-promote-autoapprove":
                continue
            ts = self._parse_ledger_ts(row.get("ts"))
            if ts is None or ts < window_start:
                continue
            if row.get("mode") in {"approve-failed", "not-configured"}:
                failures += 1
            if latest is None or ts >= latest[0]:
                latest = (ts, row)
        if latest is None:
            self.add("정상", item, f"attempts=0 (window {self._AUTOAPPROVE_WINDOW_DAYS}d)", "none")
            return
        ts, row = latest
        mode = str(row.get("mode") or "")
        if mode not in {"approve-failed", "not-configured"}:
            self.add("정상", item, f"latest={mode or 'unknown'}; failures={failures} (window {self._AUTOAPPROVE_WINDOW_DAYS}d)", "none")
            return
        raw_code = row.get("code")
        code = raw_code if isinstance(raw_code, str) and self._LAST_COLLECT_CODE_RE.match(raw_code) else "unknown"
        pr = str(row.get("pr") or "?")
        pr_text = pr if pr.isdigit() else "?"
        age = int(max(0.0, now - ts) // 3600)
        self.add(
            "경고",
            item,
            f"latest={mode}; code={code}; pr=#{pr_text}; age={age}h; failures={failures}",
            "the promote PR waits for review until this is fixed — rerun the same "
            "approve-via-relay.sh arguments with --dry-run to read the relay error; "
            "approve_exit_65 usually means the review profile is missing or unsafe on "
            "CCC_SKILL_PROMOTION_APPROVE_SSH_TARGET (point it at the relay that holds the profile)",
        )

    _SPANS_ROLLUP_STATUS_FILE = "spans-rollup.status.json"
    _SPANS_ROLLUP_MAX_BYTES = 64 * 1024
    _SPANS_ROLLUP_MAX_AGE_HOURS_DEFAULT = 36
    _SPANS_ROLLUP_CODE_RE = re.compile(r"^[a-z0-9-]{1,32}$")
    _SPANS_ROLLUP_STATE_DIR_RE = re.compile(r'CCC_STATE_DIR=\\?"(/[^"\\]+)\\?"')
    _SPANS_ROLLUP_CRON_MARKER = "# ccc-node:cost-ledger"

    def _spans_rollup_status_path(self) -> Path | None:
        """Status file for the installed spans-rollup cron line, or None if absent.

        The cost-ledger installer bakes `CCC_STATE_DIR="<dir>"` into the line
        and the rollup writes its receipt there, so prefer that over the
        doctor's own state dir.
        """
        crontab_cmd = os.environ.get("CCC_CRONTAB_CMD", "crontab")
        try:
            cron = subprocess.run(
                [crontab_cmd, "-l"], text=True, capture_output=True, timeout=10
            ).stdout
        except Exception:
            cron = ""
        lines = [
            ln for ln in cron.splitlines()
            if self._SPANS_ROLLUP_CRON_MARKER in ln and "spans-rollup" in ln
            and not ln.lstrip().startswith("#") and not CRON_BLOCK_MARKER_RE.search(ln)
        ]
        if not lines:
            return None
        match = self._SPANS_ROLLUP_STATE_DIR_RE.search(lines[0])
        state_dir = Path(
            match.group(1) if match
            else os.environ.get("CCC_STATE_DIR") or (self.claude_dir / "state")
        ).expanduser()
        return state_dir / self._SPANS_ROLLUP_STATUS_FILE

    def _load_spans_rollup_status(self, path: Path) -> tuple[str, str] | dict:
        """The parsed status object, or a `(klass, token)` verdict when unusable."""
        if path.is_symlink():
            return ("경고", "rollup-status-symlink")
        if not path.exists():
            return ("경고", "rollup-status-missing")
        try:
            if not path.is_file() or path.stat().st_size > self._SPANS_ROLLUP_MAX_BYTES:
                return ("경고", "rollup-status-oversized")
            data = json.loads(path.read_text(encoding="utf-8"))
        except OSError:
            return ("수동필요", "rollup-status-unreadable")
        except ValueError:
            return ("경고", "rollup-status-malformed")
        if not isinstance(data, dict) or self._parse_ledger_ts(data.get("finished_at")) is None:
            return ("경고", "rollup-status-malformed")
        return data

    def check_spans_rollup_tick(self) -> None:
        """Did the nightly span rollup (#2684) actually run recently?

        `spans-rollup.py` exits 0 and delivers nothing on an idle day, so the
        wiki queue and the 09:00 digest cannot tell a quiet node from a cron
        line that stopped firing. Every delivering run now overwrites
        `$CCC_STATE_DIR/spans-rollup.status.json`; this row reads it when the
        cost-ledger block carries a spans-rollup line. No line → opt-in, not
        drift. Only fixed tokens and numbers from the file are printed.
        `CCC_DOCTOR_SPANS_ROLLUP_MAX_AGE_HOURS` sets the staleness threshold
        (default 36; `0` disables the age gate).
        """
        item = "spans-rollup tick"
        path = self._spans_rollup_status_path()
        if path is None:
            self.add("정상", item, "not installed (opt-in)", "none")
            return
        rerun = ("rerun `python3 scripts/spans-rollup.py` (or wait for the 03:41 KST tick), "
                 "then read the cost-ledger cron log")
        data = self._load_spans_rollup_status(path)
        if isinstance(data, tuple):
            klass, token = data
            action = {
                "rollup-status-missing": "the cron line exists but no tick was recorded — "
                                         f"check that cron runs; {rerun}",
                "rollup-status-unreadable": f"inspect {path} permissions; "
                                            "the last rollup tick cannot be verified",
            }.get(token, f"inspect {path} (must be a small regular JSON file); {rerun}")
            self.add(klass, item, token, action)
            return
        finished = self._parse_ledger_ts(data.get("finished_at")) or 0.0
        raw_code = data.get("result_code")
        code = (raw_code if isinstance(raw_code, str) and self._SPANS_ROLLUP_CODE_RE.match(raw_code)
                else "unknown")
        age_sec = max(0.0, time.time() - finished)
        age_hours = int(age_sec // 3600)
        status = f"result={code}; age={age_hours}h"
        if data.get("ok") is not True:
            self.add("경고", item, f"rollup-failed; {status}",
                     "the last rollup ended ok=false; read the cost-ledger cron log, "
                     f"fix the cause, then {rerun}")
            return
        raw = os.environ.get("CCC_DOCTOR_SPANS_ROLLUP_MAX_AGE_HOURS", "").strip()
        max_age = int(raw) if raw.isdigit() else self._SPANS_ROLLUP_MAX_AGE_HOURS_DEFAULT
        if max_age and age_sec > max_age * 3600:
            self.add("경고", item, f"rollup-tick-stale; {status}; max={max_age}h",
                     f"no rollup tick for {age_hours}h — check cron and the cost-ledger "
                     f"cron log; {rerun}")
            return
        self.add("정상", item, f"ok; {status}", "none")

    @staticmethod
    def _parse_ledger_ts(value: object) -> float | None:
        if not isinstance(value, str):
            return None
        try:
            return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            return None

    # The daily fleet-skills apply used to leave its verdict only as one JSON
    # line in the cron log. Field case: three nodes failed every apply for 17
    # days (`target_user_owned`) and nobody noticed — doctor only checked that
    # the cron line existed. A single failure is a transient (GitHub, clone);
    # a streak means approved skills have stopped landing on this node.
    _FLEET_SYNC_FAIL_STREAK = 3

    def check_fleet_skills_sync(self) -> None:
        """Report a fleet-skills apply that keeps failing, or skipped names.

        Reads the owner-only `state/fleet-skills/last-run.json` receipt that
        `ccc-fleet-skills-sync.py apply` writes on every run (ok or not).
        Absent receipt is not drift: the sync is opt-in and older installs
        never wrote one. Both findings are `경고` — neither is repairable by
        `--fix`, and neither should block a node's readiness.
        """
        item = "fleet-skills sync"
        state_dir = Path(
            os.environ.get("CCC_FLEET_SKILLS_STATE_DIR")
            or (self.claude_dir / "state" / "fleet-skills")
        ).expanduser()
        receipt = state_dir / "last-run.json"
        if receipt.is_symlink() or not receipt.is_file():
            self.add("정상", item, "last-run=absent", "none")
            return
        try:
            if receipt.stat().st_size > 16 * 1024:
                raise ValueError("receipt too large")
            payload = json.loads(receipt.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("receipt not an object")
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self.add(
                "수동필요",
                item,
                "last-run=unreadable",
                f"inspect {receipt}; the fleet-skills apply verdict cannot be verified",
            )
            return
        commit = str(payload.get("commit") or "")[:12]
        if payload.get("ok") is True:
            skipped = payload.get("skipped_user_owned")
            names = [str(name) for name in skipped] if isinstance(skipped, list) else []
            status = f"ok; commit={commit or '?'}; skipped_user_owned={len(names)}"
            if not names:
                self.add("정상", item, status, "none")
                return
            shown = ", ".join(names[:5]) + (" …" if len(names) > 5 else "")
            self.add(
                "경고",
                item,
                status,
                f"approved skills not installed because a user-owned directory holds "
                f"the name ({shown}); rename or remove the local copy, or re-stage it "
                "through autosave so the fleet layer can adopt it",
            )
            return
        try:
            streak = max(0, int(payload.get("consecutive_failures") or 0))
        except (TypeError, ValueError):
            streak = 0
        code = str(payload.get("code") or "unknown")
        status = f"failed; code={code}; streak={streak}; commit={commit or '?'}"
        if streak < self._FLEET_SYNC_FAIL_STREAK:
            self.add("정상", item, status, "none")
            return
        self.add(
            "경고",
            item,
            status,
            f"the daily fleet-skills apply has failed {streak} runs in a row ({code}); "
            "approved skills stop landing on this node until it succeeds — run "
            "`python3 ~/.claude/hooks/ccc-fleet-skills-sync.py plan --ref <fleet-skills main sha>` "
            "and read the code",
        )

    # A `revise` verdict normally dispatches a revision round back to the
    # author node. When that node is not an online broker worker anywhere the
    # dispatch is skipped and the findings are left "visible for human
    # follow-up" — which in practice means a comment nobody re-reads. Field
    # case: 14 PRs sat skipped for 12 days because the author node hosts a
    # broker but runs no worker, and the only trace was one line per PR in a
    # cron log on the publisher.
    _REVISE_STALL_DAYS = 7
    _PROMOTION_TASK_PR = re.compile(r"-pr(\d+)-")
    _PROMOTION_CLOSED_KINDS = frozenset({
        "a2a-intake-superseded", "a2a-intake-promoted", "a2a-arbitration-closed",
        "a2a-intake-ci-red-closed", "a2a-reject-closed",
    })

    def _promotion_lineage_index(self, ledger: Path) -> dict | None:
        """One pass over the publisher ledger for the stall/unpromoted rows.

        #3155: both rows used to read a single row kind in isolation, so a PR
        that was superseded, promoted, closed by an arbiter, rejected, or
        simply closed on GitHub kept counting — 68 long-closed PRs aged past
        100 days. The index carries what ends a lineage: the last intake state
        (with the earliest `approved_at` carried forward — CLOSED rows written
        by close sweeps have none), close rows by kind, the latest verdict
        (task id `-pr<N>-`, the promoter's fallback attribution, which agrees
        with its dispatch join on every live row), revise dispatch times and
        `revise_author_offline` skips. None when the ledger is unreadable.
        """
        state: dict[str, str] = {}
        approved_at: dict[str, str] = {}
        closed: set[str] = set()
        verdict: dict[str, tuple[str, str]] = {}
        dispatched: dict[str, str] = {}
        skips: dict[str, tuple[str, str]] = {}
        try:
            with ledger.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line.startswith("{") or '"kind"' not in line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    kind, stamp = row.get("kind"), row.get("ts")
                    if not isinstance(kind, str) or not isinstance(stamp, str):
                        continue
                    pr = row.get("pr")
                    pr = pr if isinstance(pr, str) and pr.isdigit() else None
                    if kind == "a2a-intake-state" and pr and isinstance(row.get("state"), str):
                        state[pr] = row["state"]
                        when = row.get("approved_at")
                        if isinstance(when, str) and (pr not in approved_at or when < approved_at[pr]):
                            approved_at[pr] = when
                    elif kind in self._PROMOTION_CLOSED_KINDS and pr:
                        closed.add(pr)
                    elif kind == "a2a-verdict" and isinstance(row.get("verdict"), str):
                        found = self._PROMOTION_TASK_PR.search(str(row.get("task_id") or ""))
                        if found and (found.group(1) not in verdict or stamp >= verdict[found.group(1)][0]):
                            verdict[found.group(1)] = (stamp, row["verdict"])
                    elif kind == "a2a-revise-dispatch" and pr:
                        if pr not in dispatched or stamp > dispatched[pr]:
                            dispatched[pr] = stamp
                    elif (
                        kind == "a2a-revise-comment" and pr
                        and "revise_author_offline" in str(row.get("marker", ""))
                    ):
                        first, last = skips.get(pr, (stamp, stamp))
                        skips[pr] = (min(first, stamp), max(last, stamp))
        except OSError:
            return None
        return {
            "state": state, "approved_at": approved_at, "closed": closed,
            "verdict": {pr: value for pr, (_stamp, value) in verdict.items()},
            "dispatched": dispatched, "skips": skips,
        }

    def _promotion_lineage_ended(self, index: dict, pr: str) -> bool:
        return pr in index["closed"] or index["state"].get(pr) in {"CLOSED", "MERGED"}

    def check_skill_promotion_revise_stall(self) -> None:
        """Report revision rounds the publisher has been skipping for too long.

        Publisher-only: an ordinary node has no promotion ledger, and an
        absent ledger is not drift. The skip itself is legitimate — this
        check exists because nothing ages it, so a permanent condition
        (an author node that will never be a worker) is indistinguishable
        from a transient one (a worker that is briefly offline).

        #3155: only skips that are still owed count — not a lineage that has
        since ended (closed, superseded, promoted, arbiter- or reject-closed),
        been decided (latest verdict approve/reject), or received a revise
        dispatch after its last offline skip.
        """
        item = "skill-promotion revise stall"
        state_dir = Path(
            os.environ.get("CCC_STATE_DIR") or (self.claude_dir / "state")
        ).expanduser()
        ledger = state_dir / "skill-promotion" / "ledger.jsonl"
        if ledger.is_symlink() or not ledger.is_file():
            self.add("정상", item, "ledger=absent", "none")
            return
        index = self._promotion_lineage_index(ledger)
        if index is None:
            self.add(
                "수동필요",
                item,
                "ledger=unreadable",
                f"inspect {ledger} permissions; revise stalls cannot be verified",
            )
            return
        owed: dict[str, str] = {}
        for pr, (first, last) in index["skips"].items():
            if self._promotion_lineage_ended(index, pr):
                continue
            if index["verdict"].get(pr) in {"approve", "reject"}:
                continue
            if index["dispatched"].get(pr, "") > last:
                continue
            owed[pr] = first
        if not owed:
            self.add("정상", item, f"skipped=0 (history {len(index['skips'])})", "none")
            return
        oldest = min(owed.values())
        age_days = _iso_age_days(oldest)
        if age_days is None:
            self.add("정상", item, f"skipped={len(owed)}; oldest=unparsable", "none")
            return
        status = f"skipped_prs={len(owed)}; oldest={age_days}d"
        if age_days < self._REVISE_STALL_DAYS:
            self.add("정상", item, status, "none")
            return
        self.add(
            "경고",
            item,
            status,
            f"revision rounds have been skipped for {age_days}d because the "
            "author node is not an online broker worker; confirm whether that "
            "node is meant to run a worker at all — if it is not, route its "
            "revisions through CCC_SKILL_PROMOTION_REVISE_NON_WORKER_AUTHORS",
        )

    # An `approve` verdict is where the automated pipeline ends: it projects
    # the signed receipt, posts the verdict comment, and stops. Promotion
    # itself — rebuilding a sanitized `approved/*` PR from main, and closing
    # the intake PR — is hand work with no tooling behind it, and nothing
    # ages an approved candidate nobody promoted. Field case: 34 approved
    # candidates sat unpromoted, the oldest for weeks, and the count was only
    # discovered by classifying open PRs by hand. Same threshold as the
    # revise stall above: a promotion owed for a week is not in flight.
    _UNPROMOTED_STALE_DAYS = 7

    def check_skill_promotion_unpromoted(self) -> None:
        """Report approved intake PRs nobody has promoted and closed.

        Publisher-only, and ledger-only: `a2a-intake-state` rows are written
        by the publisher's collect, which is the component that may talk to
        GitHub. This check never does — the doctor stays offline.

        The verdict keys off the OLDEST outstanding approval, not the count,
        for the same reason as the backlog check: a large batch approved
        today is healthy, while one old approval means the hand-off stopped.

        #3155: the last intake-state row wins even without `approved_at`
        (close sweeps write CLOSED rows without it — dropping them left the
        earlier OPEN row standing), a lineage that ended by any close row is
        not owed, and neither is one whose latest verdict is no longer
        `approve` (rebuilding those would bypass a reject or an arbiter close).
        """
        item = "skill-promotion unpromoted"
        state_dir = Path(
            os.environ.get("CCC_STATE_DIR") or (self.claude_dir / "state")
        ).expanduser()
        ledger = state_dir / "skill-promotion" / "ledger.jsonl"
        if ledger.is_symlink() or not ledger.is_file():
            self.add("정상", item, "ledger=absent", "none")
            return
        index = self._promotion_lineage_index(ledger)
        if index is None:
            self.add(
                "수동필요",
                item,
                "ledger=unreadable",
                f"inspect {ledger} permissions; unpromoted approvals cannot be verified",
            )
            return
        outstanding = {
            pr: when
            for pr, when in index["approved_at"].items()
            if index["state"].get(pr) == "OPEN"
            and pr not in index["closed"]
            and index["verdict"].get(pr, "approve") == "approve"
        }
        if not outstanding:
            self.add("정상", item, "unpromoted=0", "none")
            return
        ages = [age for age in (_iso_age_days(v) for v in outstanding.values())
                if age is not None]
        if not ages:
            self.add(
                "정상", item, f"unpromoted={len(outstanding)}; oldest=unparsable", "none"
            )
            return
        age_days = max(ages)
        status = f"unpromoted={len(outstanding)}; oldest={age_days}d"
        if age_days < self._UNPROMOTED_STALE_DAYS:
            self.add("정상", item, status, "none")
            return
        self.add(
            "경고",
            item,
            status,
            f"{len(outstanding)} intake PRs have carried an approve verdict for "
            f"up to {age_days}d without being promoted; check the publisher's "
            "auto-promote (`skill-promotion.auto-promote`) and its last collect, "
            "or rebuild them as a sanitized approved/* PR from current main and "
            "close the intake PRs (policies/REVIEW.md: no auto-close, no auto-merge)",
        )

    # ---- #3061: silent failures — settings hooks that never load or never fire ----

    _TRUTHY = {"1", "true", "yes", "on"}
    _LIVENESS_WINDOW_S = 24 * 3600
    _LIVENESS_MIN_PROMPTS = 5
    _LIVENESS_MAX_FILES = 200
    _LIVENESS_MAX_BYTES = 64 * 1024 * 1024

    @staticmethod
    def _environ_map(raw: bytes) -> dict[str, str]:
        env: dict[str, str] = {}
        for chunk in raw.split(b"\0"):
            key, sep, value = chunk.partition(b"=")
            if sep:
                env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
        return env

    @classmethod
    def settings_chain_dropped(cls, env: dict[str, str]) -> list[str]:
        """Why a bridge with this environment starts sessions with ``setting_sources=[]``.

        Mirrors ``bridge/core/claude_runtime_options.py``: every profile other than
        owner-operator drops the host settings chain, and owner-operator drops it
        when unrestricted (Codex parity) or with audience-scoped memory. Empty
        list = the chain (and so every settings.json hook) loads.
        """
        profile = (env.get("CCC_BRIDGE_EXECUTION_PROFILE") or "strict-project").strip().lower()
        if profile != "owner-operator":
            return [f"execution_profile={profile}"]
        reasons = []
        if (env.get("CCC_BRIDGE_CLAUDE_UNRESTRICTED") or "").strip().lower() in cls._TRUTHY:
            reasons.append("CCC_BRIDGE_CLAUDE_UNRESTRICTED=true")
        if (env.get("CCC_BRIDGE_MEMORY_MODE") or "").strip().lower() == "audience-scoped":
            reasons.append("CCC_BRIDGE_MEMORY_MODE=audience-scoped")
        return reasons

    def settings_hook_names(self, events: tuple[str, ...] = ("UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop")) -> list[str]:
        """Script names of settings.json hooks on per-turn/per-tool events."""
        try:
            data = json.loads((self.claude_dir / "settings.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        names: list[str] = []
        for event in events:
            for group in (data.get("hooks") or {}).get(event) or []:
                for hook in group.get("hooks") or []:
                    for token in str(hook.get("command") or "").split():
                        base = os.path.basename(token)
                        if base.endswith((".sh", ".py")) and base not in names:
                            names.append(base)
                            break
        return names

    _CHAIN_KEYS = ("CCC_BRIDGE_EXECUTION_PROFILE", "CCC_BRIDGE_CLAUDE_UNRESTRICTED", "CCC_BRIDGE_MEMORY_MODE",
                   "CCC_AGENT_PROVIDER")

    def _resolve_bridge_settings(self, env: dict[str, str], home: str | None) -> dict[str, str]:
        """The chain keys (and the agent provider) as that bridge resolves them (``Config.load`` order).

        Process environment first (a Termux run script's ``env -i`` line), then the
        env file it names (``CCC_BOT_ENV_FILE``), then ``<home>/.telegram_bot/.env``,
        then this checkout's ``bridge/.env``. Files are read for these keys only.
        """
        files = []
        if env.get("CCC_BOT_ENV_FILE"):
            files.append(Path(env["CCC_BOT_ENV_FILE"]).expanduser())
        files.append(Path(home or os.path.expanduser("~")).expanduser() / ".telegram_bot" / ".env")
        files.append(self.repo / "bridge" / ".env")
        resolved: dict[str, str] = {}
        for key in self._CHAIN_KEYS:
            value = env.get(key)
            if not value:
                value = next((v for v in (_dotenv_value(f, key) for f in files) if v), None)
            if value:
                resolved[key] = value
        return resolved

    def check_bridge_settings_chain(self) -> None:
        """#3061 B: a hande bridge whose sessions never load settings.json hooks.

        Reads the *running* bridge's environment (a Termux runit script passes
        values on an ``env -i`` line that wins over ``.env``). A deliberate setup
        is acknowledged with ``state/doctor/bridge-settings-chain.ack`` whose first
        non-comment line says why and since when.

        ``setting_sources`` is a Claude session option: a bridge whose
        ``CCC_AGENT_PROVIDER`` is not ``claude`` (danso, codex, ...) never opens a
        Claude session, so settings.json hooks were never in its path and the row
        is "not applicable" — until that bridge is switched to ``claude``.
        """
        item = "bridge settings chain"
        procs, unknown = self.hande_bridge_processes()
        if not procs:
            if unknown:
                self.add("경고", item, f"unknown (environment unreadable for PID: {' '.join(unknown)})",
                         "run the doctor as root or as the account that runs ccc-hande-bridge")
            return
        dropped: dict[str, list[str]] = {}
        other: dict[str, str] = {}  # PID -> non-Claude provider: no Claude session, no settings chain
        for pid, _home in procs:
            try:
                env = self._environ_map(self._proc_environ(pid))
            except OSError:
                self.add("경고", item, f"unknown (environment unreadable for PID: {pid})",
                         "run the doctor as root or as the account that runs ccc-hande-bridge")
                return
            resolved = self._resolve_bridge_settings(env, _home)
            provider = (resolved.get("CCC_AGENT_PROVIDER") or "claude").strip().lower()
            if provider != "claude":
                other[pid] = provider
                continue
            reasons = self.settings_chain_dropped(resolved)
            if reasons:
                dropped[pid] = reasons
        if not dropped:
            parts = []
            loaded = [p for p, _ in procs if p not in other]
            if loaded:
                parts.append(f"settings chain loaded (PID: {' '.join(loaded)})")
            if other:
                parts.append("not applicable (" + "; ".join(f"PID {pid}: provider={prov}" for pid, prov in other.items())
                             + " — settings.json hooks load only in Claude sessions; checked again if switched to claude)")
            self.add("정상", item, "; ".join(parts), "none")
            return
        ack = self.claude_dir / "state" / "doctor" / "bridge-settings-chain.ack"
        reason = "; ".join(f"PID {pid}: {', '.join(r)}" for pid, r in dropped.items())
        lost = self.settings_hook_names()
        lost_text = f"; settings hooks not loaded: {', '.join(lost[:8])}" if lost else ""
        note = ""
        try:
            if ack.is_file() and not ack.is_symlink():
                note = next((line.strip() for line in ack.read_text(encoding="utf-8").splitlines()
                             if line.strip() and not line.lstrip().startswith("#")), "")
        except OSError:
            note = ""
        if note:
            self.add("정상", item, f"acknowledged ({note[:80]}): {reason}", "none")
            return
        self.add("경고", item, f"{reason}{lost_text}",
                 "the bridge starts sessions with setting_sources=[]; set "
                 "CCC_BRIDGE_CLAUDE_UNRESTRICTED=false (in .env and any run script) or, if intended, "
                 f"write a reason line to {ack}")

    def _liveness_prompt_count(self, since: float) -> int:
        """Attended (``entrypoint=sdk-py``) user prompts in transcripts since ``since``."""
        root = self.claude_dir / "projects"
        files = []
        try:
            for path in root.glob("*/*.jsonl"):
                try:
                    st = path.stat()
                except OSError:
                    continue
                if st.st_mtime >= since:
                    files.append((st.st_mtime, path))
        except OSError:
            return 0
        files.sort(reverse=True)
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(since))
        count, budget = 0, self._LIVENESS_MAX_BYTES
        for _mtime, path in files[: self._LIVENESS_MAX_FILES]:
            attended = None
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        budget -= len(line)
                        if budget <= 0:
                            return count
                        if attended is None and '"entrypoint":"' in line:
                            attended = '"entrypoint":"sdk-py"' in line
                        if attended is False:
                            break
                        if '"type":"user"' not in line or not attended:
                            continue
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        content = (row.get("message") or {}).get("content")
                        text = content.strip() if isinstance(content, str) else ""
                        if (not text or text.startswith("<") or row.get("isMeta")
                                or text.startswith("This session is being continued")):
                            continue
                        if str(row.get("timestamp") or "") >= cutoff:
                            count += 1
            except OSError:
                continue
        return count

    @staticmethod
    def _tail_rows(path: Path, max_bytes: int = 2 * 1024 * 1024) -> list[dict]:
        try:
            with open(path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - max_bytes))
                data = handle.read().decode("utf-8", "replace")
        except OSError:
            return []
        rows = []
        for line in data.splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows

    def check_hook_liveness(self) -> None:
        """#3061 A: attended prompts arrived but the input hook left no trace.

        Evidence of the input hook = a skill-router record for an attended
        prompt (any skip reason other than ``unattended``, or a suggestion).
        Below a handful of prompts the window says nothing and stays 정상.
        """
        item = "hook liveness"
        if "skill-router.sh" not in self.settings_hook_names(("UserPromptSubmit",)):
            return
        now = time.time()
        since = now - self._LIVENESS_WINDOW_S
        prompts = self._liveness_prompt_count(since)
        if prompts < self._LIVENESS_MIN_PROMPTS:
            self.add("정상", item, f"attended prompts 24h={prompts} (< {self._LIVENESS_MIN_PROMPTS}, not judged)", "none")
            return
        base = os.environ.get("CCC_STATE_DIR") or str(self.claude_dir / "state")
        router = Path(base).expanduser() / "skill-router"
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(since))
        evidence = sum(1 for r in self._tail_rows(router / "skips.jsonl")
                       if r.get("reason") != "unattended" and str(r.get("ts") or "") >= cutoff)
        evidence += sum(1 for r in self._tail_rows(router / "suggestions.jsonl")
                        if str(r.get("ts") or "") >= cutoff)
        if evidence:
            self.add("정상", item, f"attended prompts 24h={prompts}; input-hook records={evidence}", "none")
            return
        self.add("경고", item, f"attended prompts 24h={prompts} but input-hook records=0",
                 "settings.json hooks are not firing in attended sessions; check the "
                 "'bridge settings chain' row (setting_sources=[]) and the hook registration")

    _TELEMETRY_SILENT_DAYS = 14

    def check_skill_usage_telemetry(self) -> None:
        """Report a skill-usage ledger that is wired but has stopped growing.

        #1675. The retirement audit (#1648) reads an empty ledger as "this
        skill is unused". That inference is only sound when a recording path
        is known to work, and until now nothing checked: `curator-bump.sh`
        swallowed every failure and `_command_bump` collapsed all of them into
        a bare degraded=True. A broken hook and an idle node produced the same
        observable state.

        Two facts are reported, never conflated:
          * degraded entries exist -> a recording path is actively failing.
            This is a defect and says nothing about usage.
          * the hook is wired but the ledger has not grown in a long time ->
            either genuinely idle or silently broken. Ageing it is the point;
            a node that has not recorded in weeks is worth a look before its
            zeros are used as retirement evidence.

        An unwired node is 정상, not drift: `skill-usage-log.sh` only exists on
        nodes that carry the Claude Code harness at all.
        """
        item = "skill-usage telemetry"
        state_dir = Path(
            os.environ.get("CCC_STATE_DIR") or (self.claude_dir / "state")
        ).expanduser()
        usage_dir = state_dir / "skill-usage"
        hook = self.claude_dir / "hooks" / "skill-usage-log.sh"
        if hook.is_symlink() or not hook.is_file():
            self.add("정상", item, "hook=absent", "none")
            return

        # #3061 C: every verdict is computed and the most severe leads; a failure
        # record no longer returns early and hides the ledger's own state, and a
        # failure older than the silence window is history, not a live defect.
        parts: list[tuple[str, str, str]] = []
        degraded_log = usage_dir / "degraded.log"
        try:
            recent, old, latest_reason = _split_degraded_log(
                degraded_log, self._TELEMETRY_SILENT_DAYS
            )
        except OSError:
            parts.append(("수동필요", "degraded_log=unreadable",
                          f"inspect {degraded_log} permissions"))
            recent = old = 0
            latest_reason = ""
        if recent:
            # A recording path is failing right now -- a defect on its own terms.
            parts.append((
                "경고",
                f"degraded={recent}; latest={latest_reason[-60:]}",
                "a skill-usage recording path is failing; ledger emptiness "
                "cannot be read as non-use until this is resolved (#1675)",
            ))

        ledger = usage_dir / "usage.jsonl"
        if ledger.is_symlink() or not ledger.is_file():
            parts.append((
                "경고",
                "hook=wired; ledger=absent",
                "the hook is installed but has never recorded a skill load; "
                "confirm a skill loads on this node before its zeros count as "
                "retirement evidence (#1648)",
            ))
        else:
            try:
                newest = _newest_ledger_stamp(ledger)
            except OSError:
                newest = ""
                parts.append(("수동필요", "ledger=unreadable", f"inspect {ledger} permissions"))
            if newest is None:
                parts.append(("경고", "ledger=empty", "ledger exists but holds no usable record"))
            elif newest:
                age_days = _iso_age_days(newest)
                if age_days is None:
                    parts.append(("정상", "newest=unparsable", "none"))
                elif age_days < self._TELEMETRY_SILENT_DAYS:
                    parts.append(("정상", f"newest={age_days}d", "none"))
                else:
                    parts.append((
                        "경고",
                        f"newest={age_days}d",
                        f"no skill load recorded in {age_days}d; this node is either idle "
                        "or its telemetry is silently broken (#1675); if this node runs a "
                        "hande bridge, also check the 'bridge settings chain' row (#3061)",
                    ))
        rank = {"수동필요": 0, "경고": 1, "정상": 2}
        parts.sort(key=lambda part: rank.get(part[0], 1))
        statuses = [status for _klass, status, _action in parts]
        if old:
            statuses.append(f"old_degraded={old} (>{self._TELEMETRY_SILENT_DAYS}d, ignored)")
        klass, _status, action = parts[0]
        self.add(klass, item, "; ".join(statuses), action)

    def check_self_update_stall(self) -> None:
        """Report whether the last self-update attempt ended in a stall.

        #1060 added a Telegram alert for these aborts, but an alert is a
        one-shot event: a node that stalls while nobody is reading chat stays
        stalled and invisible. This surfaces the same fact in the pull-based
        report, so `ccc-doctor` and the fleet matrix can find a node that quietly
        stopped updating days ago.

        The verdict is the LAST terminal record, not the presence of any abort
        in history. A node that stalled and was then repaired reads as stalled
        only until its next successful tick — which is the honest reading: no
        successful update has happened since the failure.
        """
        item = "self-update"
        state_dir = Path(
            os.environ.get("CCC_STATE_DIR") or (self.claude_dir / "state")
        ).expanduser()
        log_path = state_dir / "self-update.log"
        try:
            size = log_path.stat().st_size
            with log_path.open("rb") as handle:
                if size > self._SELF_UPDATE_LOG_TAIL_BYTES:
                    handle.seek(size - self._SELF_UPDATE_LOG_TAIL_BYTES)
                    handle.readline()  # drop the partial first line
                tail = handle.read().decode("utf-8", "replace").splitlines()
        except FileNotFoundError:
            # Not every node runs self-update; absence is not drift.
            self.add("정상", item, "log=absent", "none")
            return
        except OSError:
            self.add(
                "수동필요",
                item,
                "log=unreadable",
                f"inspect {log_path} permissions; self-update state cannot be verified",
            )
            return

        aborts: list[str] = []
        outcome: str | None = None
        for line in reversed(tail):
            reason = self._self_update_abort_reason(line)
            if reason is not None:
                aborts.append(reason)
                continue
            if self._is_self_update_success(line):
                outcome = "ok"
                break
        if not aborts:
            status = "last=ok" if outcome else "last=none-recorded"
            self.add("정상", item, status, "none")
            return

        # Count only the unbroken run of the newest reason; a different earlier
        # reason is a separate incident and inflating the streak would misreport
        # how long THIS one has persisted.
        reason = aborts[0]
        streak = 0
        for entry in aborts:
            if entry != reason:
                break
            streak += 1
        status = f"last=abort; reason={reason}; consecutive={streak}"
        if reason not in self._SELF_UPDATE_MANUAL_REASONS:
            self.add("경고", item, status, f"review {log_path}; retries on the next tick")
            return
        self.add(
            "수동필요",
            item,
            status,
            "restore the managed checkout to a clean 'main' "
            "(see CONTRIBUTING.md: develop in a git worktree); "
            "the node receives no harness updates until then",
        )

    @staticmethod
    def _file_sha256(path: Path) -> str | None:
        try:
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(65536), b""):
                    digest.update(chunk)
            return digest.hexdigest()
        except OSError:
            return None

    def a2a_handler_dests(self) -> list[Path]:
        """Known install destinations of scripts/install-a2a-review-handler.sh.

        The installer's default (/usr/local/sbin; overridable for tests via
        CCC_A2A_HANDLER_SYSTEM_DEST, the same knob ccc-self-update.sh reads)
        and its Termux / non-root default ~/a2a-broker-worker.
        """
        system = os.environ.get("CCC_A2A_HANDLER_SYSTEM_DEST") or A2A_HANDLER_SYSTEM_DEST
        dests: list[Path] = []
        for dest in (Path(system), Path.home() / "a2a-broker-worker"):
            if dest not in dests:
                dests.append(dest)
        return dests

    def check_a2a_handler_drift(self) -> None:
        """Compare installed A2A handler copies with the checkout (#2357).

        The installer COPIES the skills-intake dispatcher and handlers, and
        setup.sh never refreshes them, so a node can run weeks-old handlers
        behind a current checkout (fleet-wide on 2026-10-17). Read-only: one
        row per destination that holds at least one installed copy; a node
        without copies is not drift. Drift is 경고 (ccc-self-update.sh
        refreshes existing copies on its next changed tick).
        """
        item = "a2a-handlers"
        installer = self.repo / A2A_HANDLER_INSTALLER
        source = {name: self._file_sha256(self.repo / "scripts" / name) for name in A2A_HANDLER_FILES}
        reported = False
        for dest in self.a2a_handler_dests():
            present = [name for name in A2A_HANDLER_FILES if (dest / name).is_file()]
            if not present:
                continue
            reported = True
            drifted: list[str] = []
            missing: list[str] = []
            for name in A2A_HANDLER_FILES:
                if name not in present:
                    missing.append(name)
                    continue
                installed = self._file_sha256(dest / name)
                if installed is None or source[name] is None or installed != source[name]:
                    drifted.append(name)
            label = _printable(str(dest))
            if not drifted and not missing:
                self.add("정상", item, f"dest={label}; current={len(present)}/{len(A2A_HANDLER_FILES)}", "none")
                continue
            parts = [f"dest={label}"]
            if drifted:
                parts.append("drift=" + ",".join(drifted))
            if missing:
                parts.append("missing=" + ",".join(missing))
            command = f"bash {_printable(str(installer))} --dest {label}"
            if os.access(dest, os.W_OK):
                action = (
                    f"reinstall: {command} "
                    "(backs up old copies; no worker restart needed — handlers run per task). "
                    "ccc-self-update refreshes existing copies on its next changed tick "
                    "unless CCC_SELF_UPDATE_A2A_HANDLERS=0"
                )
            else:
                # ccc-self-update skips a dest it cannot write, so this row is
                # the only signal: name who has to run the reinstall.
                parts.append("not-writable")
                action = (
                    f"reinstall as the account that owns {label} (e.g. root): {command} "
                    "(backs up old copies; no worker restart needed — handlers run per task). "
                    "ccc-self-update running as this account skips it"
                )
            self.add("경고", item, "; ".join(parts), action)
        if not reported:
            self.add("정상", item, "not-installed", "none")

    _AGENT_CRON_STALE_DAYS_DEFAULT = 7
    _AGENT_CRON_STORE_MAX_BYTES = 8 * 1024 * 1024
    _AGENT_CRON_ONE_SHOT = re.compile(r"^\s*(?:at\s|\d{4}-\d{2}-\d{2}T\S*\s*$)")

    @staticmethod
    def _agent_cron_stamp(value: Any) -> datetime | None:
        """Parse an agent-cron ISO stamp (``...Z``, optional fraction) as UTC."""
        if not isinstance(value, str) or not value.endswith("Z"):
            return None
        try:
            parsed = datetime.fromisoformat(value[:-1] + "+00:00")
        except ValueError:
            return None
        return parsed.astimezone(timezone.utc)

    def _agent_cron_store_path(self) -> Path:
        """Resolve the store exactly as agent_cron.py does (no CCC_STATE_DIR)."""
        store_env = os.environ.get("CCC_AGENT_CRON_STORE", "").strip()
        if store_env:
            return Path(store_env).expanduser()
        return self.claude_dir / "state" / "agent-cron" / "tasks.json"

    def _agent_cron_alarm_tasks(self, store: Path) -> dict[str, Any]:
        """Per-task alarm state (lastSuccessAt, failureClass); {} when absent/bad."""
        path = store.parent / "failure-alarm.json"
        try:
            if path.is_symlink() or path.stat().st_size > self._AGENT_CRON_STORE_MAX_BYTES:
                return {}
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        tasks = doc.get("tasks") if isinstance(doc, dict) and doc.get("version") == 2 else None
        return tasks if isinstance(tasks, dict) else {}

    @classmethod
    def _agent_cron_runs(cls, task: dict[str, Any]) -> list[tuple[datetime, dict[str, Any]]]:
        rows = []
        for entry in task.get("runHistory") or []:
            if isinstance(entry, dict):
                stamp = cls._agent_cron_stamp(entry.get("startedAt"))
                if stamp is not None:
                    rows.append((stamp, entry))
        return sorted(rows, key=lambda pair: pair[0])

    @classmethod
    def _agent_cron_successes(
        cls, task: dict[str, Any], alarm: dict[str, Any], runs: list[tuple[datetime, dict[str, Any]]]
    ) -> list[datetime]:
        found = [stamp for stamp, entry in runs if entry.get("status") == "success"]
        recorded = cls._agent_cron_stamp(alarm.get("lastSuccessAt"))
        return found + ([recorded] if recorded is not None else [])

    @staticmethod
    def _agent_cron_is_prompt(task: Any) -> bool:
        if not isinstance(task, dict):
            return False
        payload = task.get("payload")
        return not isinstance(payload, dict) or (payload.get("kind") or "prompt") == "prompt"

    def _agent_cron_stale_task(
        self, task: dict[str, Any], alarm: dict[str, Any], now: datetime, days: int
    ) -> tuple[float, str] | None:
        """(age_days, label) for an enabled recurring prompt task stale > D days.

        Disabled tasks (operator acknowledged) and one-shot tasks (they never
        run again, so a per-task warning would never clear) are left to the
        bounded node-level verdict.
        """
        if task.get("enabled") is not True or self._AGENT_CRON_ONE_SHOT.match(str(task.get("schedule") or "")):
            return None
        runs = self._agent_cron_runs(task)
        if not runs or runs[-1][1].get("status") == "success":
            return None
        successes = self._agent_cron_successes(task, alarm, runs)
        since = max(successes) if successes else runs[0][0]
        age_days = (now - since).total_seconds() / 86400
        if age_days <= days:
            return None
        failure_class = alarm.get("failureClass")
        class_text = _printable(failure_class, 20) if isinstance(failure_class, str) else "unclassified"
        basis = "last-success" if successes else "no-success-since-first-run"
        task_id = _printable(str(task.get("id") or "?"), 60)
        return age_days, f"{task_id}({basis}={int(age_days)}d,class={class_text})"

    def _agent_cron_node_stale(
        self, prompt_tasks: list[dict[str, Any]], alarms: dict[str, Any], now: datetime, days: int
    ) -> str | None:
        """Node verdict: prompt runs are still being attempted (newest within D
        days) and failing, and no prompt task succeeded for > D days. Bounded:
        it clears by itself once nothing has been attempted for D days."""
        runs: list[tuple[datetime, dict[str, Any]]] = []
        successes: list[datetime] = []
        for task in prompt_tasks:
            task_runs = self._agent_cron_runs(task)
            alarm = alarms.get(str(task.get("id")))
            runs.extend(task_runs)
            successes.extend(self._agent_cron_successes(task, alarm if isinstance(alarm, dict) else {}, task_runs))
        if not runs:
            return None
        runs.sort(key=lambda pair: pair[0])
        newest_stamp, newest = runs[-1]
        if newest.get("status") == "success" or (now - newest_stamp).total_seconds() > days * 86400:
            return None
        since = max(successes) if successes else runs[0][0]
        age_days = (now - since).total_seconds() / 86400
        if age_days <= days:
            return None
        basis = "last-success" if successes else "no-success-since-first-run"
        return f"node-prompt({basis}={int(age_days)}d)"

    def check_timezone_database(self) -> None:
        """Warn when this node cannot resolve IANA time zone names (#2815).

        Python resolves a zone from the OS database or the ``tzdata`` package.
        Termux ships neither, so on those nodes ``agent-cron.sh add --timezone
        Asia/Seoul`` — the documented example — was rejected, and read like a
        typo (``unknown timezone``). A 10-minute watchdog registration was
        rolled back that way on 2026-11-14; the same node cannot hold a local-
        time cron expression at all. agent-cron uses the same probe, so this row
        and the `add` error always agree. Read-only; installing a package is the
        operator's call, so the action text names it and nothing is repaired.
        """
        item = "timezone database"
        if tz_database_available():
            self.add("정상", item, "zones=available", "none")
            return
        self.add(
            "경고", item, "zones=none (only UTC resolves)",
            f"{NO_TZ_DATABASE_REMEDY}; until then agent-cron rejects `--timezone <IANA name>` "
            "and local-time schedules must be written in UTC",
        )

    def check_agent_cron_prompt_success(self) -> None:
        """Warn when prompt tasks have not succeeded for > D days (#1821).

        On 2026-09 a node's claude login broke and four one-shot prompt tasks
        failed for six days while every other signal stayed green; the task
        store knew all along. Two bounded verdicts: an enabled recurring prompt
        task whose newest run failed and whose last success (failure-alarm.json
        ``lastSuccessAt``, else runHistory) is older than D days; and a node
        verdict for prompt runs still being attempted and failing with no
        prompt success anywhere for > D days (the one-shot incident shape).
        """
        item = "agent-cron prompt success"
        raw_days = os.environ.get("CCC_DOCTOR_AGENT_CRON_STALE_DAYS", "").strip()
        days = int(raw_days) if raw_days.isdigit() and int(raw_days) > 0 else self._AGENT_CRON_STALE_DAYS_DEFAULT
        store = self._agent_cron_store_path()
        try:
            if store.stat().st_size > self._AGENT_CRON_STORE_MAX_BYTES:
                self.add("경고", item, "store=oversized", f"inspect {store}; prompt-task success cannot be verified")
                return
            doc = json.loads(store.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.add("정상", item, "store=absent", "none")
            return
        except (OSError, ValueError):
            self.add("경고", item, "store=unreadable", f"run `agent-cron.sh validate`; prompt-task success cannot be verified from {store}")
            return
        tasks = doc.get("tasks") if isinstance(doc, dict) else None
        if not isinstance(tasks, list):
            self.add("경고", item, "store=invalid", "run `agent-cron.sh validate`")
            return

        now = datetime.now(timezone.utc)
        alarms = self._agent_cron_alarm_tasks(store)
        prompt_tasks = [task for task in tasks if self._agent_cron_is_prompt(task)]
        found = []
        for task in prompt_tasks:
            alarm = alarms.get(str(task.get("id")))
            found.append(self._agent_cron_stale_task(task, alarm if isinstance(alarm, dict) else {}, now, days))
        labels = [label for _age, label in sorted((f for f in found if f), key=lambda pair: -pair[0])]
        node = self._agent_cron_node_stale(prompt_tasks, alarms, now, days)
        if node:
            labels.insert(0, node)
        if not labels:
            self.add("정상", item, f"stale=0; threshold={days}d", "none")
            return
        shown = ", ".join(labels[:5])
        more = f" (+{len(labels) - 5} more)" if len(labels) > 5 else ""
        self.add(
            "경고",
            item,
            f"stale={len(labels)}; threshold={days}d; {shown}{more}",
            "run `agent-cron.sh status` and read failure-alarm.json next to the store; "
            "class=auth_failed means that task's claude login/credential is broken, "
            "cli_missing means the runner/PATH is broken",
        )

    _PUSH_SPOOL_DWELL_MINUTES_DEFAULT = 30
    # Bounds the directory walk: a spool is normally empty within seconds, so
    # thousands of entries already means "orphaned" without counting further.
    _PUSH_SPOOL_SCAN_MAX_ENTRIES = 5000

    def _push_spool_state_roots(self) -> list[Path]:
        """State dirs whose ``*-spool`` children are push spools.

        The doctor's own state dir always counts. Writers also run in other
        accounts' lanes on the same node (a root crontab next to a user-lane
        bridge, #2223 variant B), so ``/root`` and ``/home/*`` state dirs are
        added when this account can read them. ``CCC_DOCTOR_PUSH_STATE_ROOTS``
        (``os.pathsep``-separated, globs allowed) replaces that extra set.
        """
        roots = [Path(os.environ.get("CCC_STATE_DIR") or (self.claude_dir / "state")).expanduser()]
        raw = os.environ.get("CCC_DOCTOR_PUSH_STATE_ROOTS")
        patterns = raw.split(os.pathsep) if raw is not None else ["/root/.claude/state", "/home/*/.claude/state"]
        for pattern in (p.strip() for p in patterns):
            if not pattern:
                continue
            if any(ch in pattern for ch in "*?["):
                anchor = Path(pattern).anchor or "."
                with contextlib.suppress(OSError, ValueError):
                    roots.extend(sorted(Path(anchor).glob(str(Path(pattern).relative_to(anchor)))))
            else:
                roots.append(Path(pattern).expanduser())
        return roots

    def _push_spool_dirs(self) -> tuple[list[Path], Path]:
        """Every push spool dir on the node, plus the writers' default dir.

        A spool dir is ``<state>/*-spool`` (``telegram-spool`` is the default of
        every cron/hook writer; ``matrix-spool`` and similar are per-node
        overrides) or a dir named by this process's ``CCC_PUSH_SPOOL`` /
        ``CCC_PUSH_CONSUME_SPOOL`` / ``CCC_PUSH_MIRROR_DIRS``. Fan-out mirrors
        live as subdirs of a spool (``telegram-spool/fanout-telegram``), so
        each spool's subdirs other than ``sent`` are included too. Symlinked
        dirs collapse to their target, so a merged orphan dir counts once.
        """
        state = Path(os.environ.get("CCC_STATE_DIR") or (self.claude_dir / "state")).expanduser()
        writer_default = Path(os.environ.get("CCC_PUSH_SPOOL") or (state / "telegram-spool")).expanduser()
        candidates: list[Path] = [writer_default]
        for key in ("CCC_PUSH_CONSUME_SPOOL", "CCC_PUSH_MIRROR_DIRS"):
            for part in re.split(r"[,%s]" % re.escape(os.pathsep), os.environ.get(key, "")):
                if part.strip():
                    candidates.append(Path(part.strip()).expanduser())
        for root in self._push_spool_state_roots():
            with contextlib.suppress(OSError):
                candidates.extend(sorted(p for p in root.glob("*-spool") if p.is_dir()))
        spools: list[Path] = []
        seen: set[str] = set()

        def keep(path: Path) -> None:
            try:
                key = str(path.resolve())
            except (OSError, RuntimeError):
                key = str(path)
            if key not in seen and path.is_dir():
                seen.add(key)
                spools.append(path)

        for spool in candidates:
            keep(spool)
            with contextlib.suppress(OSError):
                for child in sorted(spool.iterdir()):
                    if child.name != "sent" and not child.name.startswith(".") and child.is_dir():
                        keep(child)
        return spools, writer_default

    def _push_spool_stale(self, spool: Path, cutoff: float) -> tuple[int, float] | None:
        """(stale record count, oldest mtime) for one dir; None when unreadable."""
        count, oldest, seen = 0, cutoff, 0
        try:
            with os.scandir(spool) as entries:
                for entry in entries:
                    seen += 1
                    if seen > self._PUSH_SPOOL_SCAN_MAX_ENTRIES:
                        break
                    if entry.name.startswith(".") or not entry.name.endswith(".json"):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        mtime = entry.stat(follow_symlinks=False).st_mtime
                    except OSError:
                        continue
                    if mtime < cutoff:
                        count += 1
                        oldest = min(oldest, mtime)
        except OSError:
            return None
        return count, oldest

    def check_push_spool_dwell(self) -> None:
        """Warn when push spool records sit undelivered: nobody drains that dir (#2223).

        Consumers (the Telegram ``PushNotifier`` / Matrix ``MatrixSpoolNotifier``)
        poll every few seconds, so a record still pending after N minutes means
        no running process consumes its dir. On 2026-10-10 one node held 9
        undelivered notices for a day: its Telegram push was turned off, the
        Matrix consumer drained an overridden ``matrix-spool``, and every
        cron/hook writer kept its default ``telegram-spool``. Writers saw
        ``delivery: spooled``; the bridge health probe only counts the dir its
        own process consumes, so nothing anywhere looked wrong. A second node
        had the same orphan in a root-lane spool next to a user-lane bridge.

        Read-only: lists ``*.json`` records directly inside each spool dir
        (``sent/`` is the archive and is skipped). Never reads a record body or
        another process's environment. ``CCC_DOCTOR_PUSH_SPOOL_DWELL_MINUTES``
        sets the threshold (default 30; ``0`` disables the row).
        """
        item = "push spool dwell"
        raw = os.environ.get("CCC_DOCTOR_PUSH_SPOOL_DWELL_MINUTES", "").strip()
        minutes = int(raw) if raw.isdigit() else self._PUSH_SPOOL_DWELL_MINUTES_DEFAULT
        if minutes == 0:
            self.add("정상", item, "해당 없음 (disabled)", "none")
            return
        spools, writer_default = self._push_spool_dirs()
        if not spools:
            self.add("정상", item, "해당 없음 (no push spool dir)", "none")
            return
        now = time.time()
        cutoff = now - minutes * 60
        stale: list[tuple[int, float, Path]] = []
        unreadable = 0
        for spool in spools:
            found = self._push_spool_stale(spool, cutoff)
            if found is None:
                unreadable += 1
            elif found[0]:
                stale.append((found[0], found[1], spool))
        skipped = f"; unreadable={unreadable}" if unreadable else ""
        if not stale:
            self.add("정상", item, f"dirs={len(spools)}; stale=0; threshold={minutes}m{skipped}", "none")
            return
        stale.sort(key=lambda row: row[1])

        def label(count: int, oldest: float, spool: Path) -> str:
            age_h = (now - oldest) / 3600
            age = f"{age_h:.0f}h" if age_h >= 1 else f"{(now - oldest) / 60:.0f}m"
            default = " writer-default" if spool == writer_default else ""
            # Keep the tail: the spool's own name is what tells dirs apart, so a
            # long prefix (deep home, CI temp dir) is what gets elided.
            shown = _printable(str(spool), 1 << 16)
            if len(shown) > 80:
                shown = "..." + shown[-77:]
            return f"{shown}(n={count},oldest={age}{default})"

        shown = ", ".join(label(*row) for row in stale[:5])
        more = f" (+{len(stale) - 5} more)" if len(stale) > 5 else ""
        total = sum(row[0] for row in stale)
        self.add(
            "경고",
            item,
            f"stale={total} in {len(stale)} dir(s); threshold={minutes}m; {shown}{more}{skipped}",
            "no running consumer drains these dirs. Cron/hook writers default to "
            "<state>/telegram-spool unless CCC_PUSH_SPOOL is set in their own environment; "
            "the consumer is the bridge with CCC_PUSH_ENABLED=true, reading "
            "CCC_PUSH_CONSUME_SPOOL or CCC_PUSH_SPOOL. Point the remaining consumer at the "
            "writers' dir (or symlink the orphan dir to the consumed one), and move stale "
            "records into sent/ instead of delivering outdated notices (ccc-node#2223)",
        )

    # family-messenger#739: the native relay bot (steward) writes
    # <rooms-dir>/health.json, schema v1. Defaults: the systemd unit's rooms dir
    # and the Termux runit layout under $HOME.
    _HANDE_BOT_HEALTH_DEFAULTS = (
        "/var/lib/native-relay-bot/rooms/health.json",
        "~/.native-relay-bot/rooms/health.json",
    )
    _HANDE_BOT_HEALTH_READ_LIMIT = 1 << 18
    _HANDE_BOT_STALE_SECONDS_DEFAULT = 300
    _HANDE_BOT_UNREACHABLE_SECONDS = 60
    _HANDE_BOT_403_RECENT_SECONDS = 3600

    def _hande_bot_health_paths(self) -> list[Path]:
        raw = os.environ.get("CCC_DOCTOR_HANDE_BOT_HEALTH", "").strip()
        names = [n for n in re.split(r"[\s,:]+", raw) if n] if raw else list(self._HANDE_BOT_HEALTH_DEFAULTS)
        return [Path(n).expanduser() for n in names]

    @classmethod
    def hande_bot_health_verdict(
        cls, data: Any, now: float, stale_seconds: int
    ) -> tuple[str, str, str]:
        """(klass, status, action) for one parsed bot health file (schema v1).

        Order of severity: a halted room needs the operator (a restart never
        clears the halt marker); then a stale or foreign file, a relay outage
        past one minute and a 403 within the hour warn. A one-retry blip of the
        relay (the bot backs off from 0.5 s) never warns.
        """
        if not isinstance(data, dict) or data.get("version") != 1:
            version = data.get("version") if isinstance(data, dict) else None
            return ("경고", f"unknown schema (version={_printable(str(version), 20)})",
                    "the bot binary and this doctor disagree on health.json; update both to current main")
        updated = data.get("updated")
        relay = data.get("relay") if isinstance(data.get("relay"), dict) else {}
        rooms = [r for r in data.get("rooms", []) if isinstance(r, dict)] if isinstance(data.get("rooms"), list) else []
        last_403 = (data.get("access") or {}).get("last_403") if isinstance(data.get("access"), dict) else None
        age = int(now - updated) if isinstance(updated, (int, float)) else None
        # No clock-derived value in the 정상 line: doctor output stays the same
        # between two runs on a healthy node; the age appears only in a finding.
        summary = (
            f"relay={_printable(str(relay.get('state')), 20)} outages={relay.get('outages')} "
            f"last_error={_printable(str(relay.get('last_error_class')), 20)} rooms={len(rooms)}"
        )
        aged = f"{summary} age={'?' if age is None else f'{age}s'}"
        halted = [r for r in rooms if r.get("halted") is True]
        if halted:
            shown = ", ".join(
                f"{_printable(str(r.get('room')), 64)}({_printable(str(r.get('halt_reason')), 40)})" for r in halted[:5]
            )
            return ("수동필요", f"halted={len(halted)}: {shown}; {aged}",
                    "a halted room stays halted across restarts: check the reason, delete "
                    "<rooms-dir>/<room>.state.refused and re-add the device to the room "
                    "(family-messenger STEWARD.md)")
        if age is None or age > stale_seconds:
            return ("경고", f"stale (threshold={stale_seconds}s); {aged}",
                    "the bot's loop stopped writing health.json: check the native-relay-bot "
                    "unit (journal, restarts); a binary older than family-messenger#739 writes none")
        since = relay.get("since")
        if relay.get("state") == "unreachable" and isinstance(since, (int, float)) and now - since >= cls._HANDE_BOT_UNREACHABLE_SECONDS:
            return ("경고", f"relay unreachable for {int(now - since)}s; {aged}",
                    "the bot cannot reach the relay: check the relay host and this node's tailnet path "
                    "(last_error_class tells refused/timeout/read_timeout apart)")
        at = last_403.get("at") if isinstance(last_403, dict) else None
        if isinstance(at, (int, float)) and now - at < cls._HANDE_BOT_403_RECENT_SECONDS:
            code = _printable(str(last_403.get("code")), 40)
            return ("경고", f"403 {code} {int(now - at)}s ago; {aged}",
                    "the relay refused this device (Access token or device policy): check the "
                    "bot's access token rotation and its enrollment")
        return ("정상", summary, "none")

    def check_hande_bot_health(self) -> None:
        """Read the native relay bot's ``health.json`` (family-messenger#739, #2380).

        Node-local diagnostics only (no alerting: relay outages are announced
        once, off-host, by the relay watchdog). Applies where the file exists
        or ``hande`` is a declared frontend. ``CCC_DOCTOR_HANDE_BOT_HEALTH``
        overrides the paths; ``CCC_DOCTOR_HANDE_BOT_STALE_SECONDS`` the staleness
        threshold (default 300).
        """
        item = "hande bot health"
        declared = self.frontends()
        expected = declared is not None and "hande" in declared
        raw = os.environ.get("CCC_DOCTOR_HANDE_BOT_STALE_SECONDS", "").strip()
        stale = int(raw) if raw.isdigit() and int(raw) > 0 else self._HANDE_BOT_STALE_SECONDS_DEFAULT
        found: list[tuple[Path, bytes | None, str | None]] = []
        for path in self._hande_bot_health_paths():
            try:
                payload = _read_regular_bounded(path, self._HANDE_BOT_HEALTH_READ_LIMIT)
            except FileNotFoundError:
                continue
            except PermissionError:
                found.append((path, None, "permission"))
                continue
            except OSError as error:
                found.append((path, None, errno.errorcode.get(error.errno or 0, "error")))
                continue
            if payload is None:
                found.append((path, None, "not a regular file"))
            else:
                found.append((path, payload, None))
        if not found:
            if expected:
                self.add("경고", item, "missing (no bot health.json)",
                         "hande is a declared frontend but no bot health file was found: the bot binary "
                         "predates family-messenger#739, or its --rooms-dir is elsewhere "
                         "(set CCC_DOCTOR_HANDE_BOT_HEALTH)")
            else:
                self.add("정상", item, "해당 없음 (no bot health.json)", "none")
            return
        now = time.time()
        for path, payload, problem in found:
            label = item if len(found) == 1 else f"{item} ({_printable(str(path), 120)})"
            if problem is not None:
                if problem == "permission" and not expected:
                    self.add("정상", label, "해당 없음 (unreadable: permission)", "none")
                else:
                    self.add("경고", label, f"unreadable ({problem})",
                             "run the doctor as root, or add this account to the file's group "
                             "(the bot writes it 0640)")
                continue
            try:
                data = json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self.add("경고", label, "unparsable json",
                         "the bot writes health.json by rename, so a torn file means another writer; inspect it")
                continue
            klass, status, action = self.hande_bot_health_verdict(data, now, stale)
            self.add(klass, label, status, action)

    # --- bridge dependency lock (#3069) ------------------------------------------
    _BRIDGE_LOCK_READ_LIMIT = 4 * 1024 * 1024
    _LOCK_PIN_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)\s*(;[^\\]*)?\\?\s*$")

    @staticmethod
    def _dist_key(name: str) -> str:
        return re.sub(r"[-_.]+", "-", name).lower()

    @classmethod
    def bridge_lock_pins(cls, text: str) -> dict[str, tuple[str, bool]]:
        """``{normalised name: (version, has environment marker)}`` per ``name==version`` line."""
        pins: dict[str, tuple[str, bool]] = {}
        for line in text.splitlines():
            match = cls._LOCK_PIN_RE.match(line)
            if match:
                pins[cls._dist_key(match.group(1))] = (match.group(2), bool(match.group(3)))
        return pins

    @classmethod
    def bridge_installed_dists(cls, site_packages: Path) -> dict[str, set[str]]:
        """``{normalised name: {installed versions}}`` from ``*.dist-info`` names (no subprocess)."""
        found: dict[str, set[str]] = {}
        try:
            names = [entry.name for entry in site_packages.iterdir()]
        except OSError:
            return found
        for name in names:
            if not name.endswith(".dist-info"):
                continue
            dist, sep, version = name[: -len(".dist-info")].rpartition("-")
            if sep and dist and version:
                found.setdefault(cls._dist_key(dist), set()).add(version)
        return found

    @classmethod
    def bridge_deps_verdict(
        cls, pins: dict[str, tuple[str, bool]], installed: dict[str, set[str]]
    ) -> tuple[str, str, str]:
        """Classify a venv against the lock: (class, status, action)."""
        differ = sorted(
            (name, "/".join(sorted(installed[name])), want)
            for name, (want, _marker) in pins.items()
            if name in installed and want not in installed[name]
        )
        # A pin with an environment marker may legitimately not apply to this host.
        missing = sorted(name for name, (_want, marker) in pins.items() if name not in installed and not marker)
        if not differ and not missing:
            return "정상", f"{len(pins)} pins match the lock", "none"
        parts = []
        if differ:
            sample = ", ".join(f"{name} {have} -> {want}" for name, have, want in differ[:3])
            parts.append(f"{len(differ)} of {len(pins)} pins differ from the lock ({sample}{', ...' if len(differ) > 3 else ''})")
        if missing:
            parts.append(f"{len(missing)} locked package(s) not installed ({', '.join(missing[:3])}{', ...' if len(missing) > 3 else ''})")
        return (
            "경고",
            "; ".join(parts),
            "the serving venv does not follow bridge/requirements.lock.txt (CI tests the lock, this node runs "
            "something else): set ~/.claude/self-update.prepare-cmd to scripts/bridge-venv-generation.sh so the "
            "next self-update builds and switches the venv before the restart (#3069)",
        )

    def check_bridge_deps_lock(self) -> None:
        """The serving bridge venv must hold what ``requirements.lock.txt`` pins (#3069).

        Units that start ``bridge/venv/bin/python -m telegram_bot`` never run
        ``start.sh``, the only place dependencies were synced, so a lock change
        did not reach the venv (2026-12-08: nine server nodes five lock
        regenerations behind). Read-only: dist-info directory names against the
        lock's ``name==version`` lines. ``CCC_DOCTOR_BRIDGE_ROOT`` overrides the
        checkout (test seam). Hosts without ``bridge/venv`` site-packages
        (prepared generations) report not-applicable.
        """
        item = "bridge deps lock"
        root = os.environ.get("CCC_DOCTOR_BRIDGE_ROOT", "").strip() or self.running_bridge_root()
        if not root:
            self.add("정상", item, "no bridge process; nothing to compare", "none")
            return
        bridge = Path(root) / "bridge"
        site = sorted((bridge / "venv").glob("lib/python*/site-packages"))
        if not site:
            self.add("정상", item, "해당 없음 (no bridge/venv site-packages)", "none")
            return
        try:
            payload = _read_regular_bounded(bridge / "requirements.lock.txt", self._BRIDGE_LOCK_READ_LIMIT)
        except OSError:
            payload = None
        pins = self.bridge_lock_pins(payload.decode("utf-8", "replace")) if payload else {}
        if not pins:
            self.add("경고", item, "unreadable or empty requirements.lock.txt",
                     "restore bridge/requirements.lock.txt from the checkout (scripts/ccc-deps-lock.sh regenerates it)")
            return
        installed: dict[str, set[str]] = {}
        for path in site:
            for name, versions in self.bridge_installed_dists(path).items():
                installed.setdefault(name, set()).update(versions)
        klass, status, action = self.bridge_deps_verdict(pins, installed)
        self.add(klass, item, status, action)

    def check_dns_resolver_mode(self) -> None:
        """Warn when a reboot would leave tailscaled with no upstream DNS (#2207).

        Three times across the fleet (2026-09-22, 2026-10-01, 2026-10-09) a
        reboot ended in ``tailscaled: dns: resolver: forward: no upstream
        resolvers set, returning SERVFAIL`` for every public name: the Telegram
        bridge looped in ``Application.initialize()`` for 48 min / 10 h, the
        Matrix frontend crash-looped, and both alert channels were inside the
        same outage, so nobody was told. The trigger is the shape of
        ``/etc/resolv.conf`` *before* the reboot:

        - a symlink into ``/run/systemd/resolve/`` → tailscaled starts in its
          ``systemd-resolved`` mode, attaches MagicDNS to ``tailscale0`` only
          and leaves every other name to resolved's upstream (healthy nodes);
        - a plain file that tailscale wrote (``generated by tailscale``, only
          ``100.100.100.100``) → tailscaled starts in ``direct``/``openresolv``
          mode, snapshots that file as "the system resolver", finds only
          itself, and forwards nowhere.

        Read-only: inspects the file, asks ``resolvectl dns`` for the upstream
        set when resolved owns the file, and resolves one public name with
        ``getent`` (bounded). Nothing is fixed automatically — the remedy is an
        OS change recorded per node (stub symlink + resolved upstream drop-in,
        then a tailscaled restart) and the action text names it. Nodes without
        tailscale state are 해당 없음; the resolution probe still runs there.
        """
        item = "dns resolver mode"
        resolv = Path(os.environ.get("CCC_DOCTOR_RESOLV_CONF") or "/etc/resolv.conf")
        state = Path(os.environ.get("CCC_DOCTOR_TAILSCALE_STATE") or "/var/lib/tailscale/tailscaled.state")
        magic = {"100.100.100.100", "fd7a:115c:a1e0::53"}
        remedy = (
            "back up the file, then `ln -sfn ../run/systemd/resolve/stub-resolv.conf /etc/resolv.conf` "
            "+ /etc/systemd/resolved.conf.d/10-upstream.conf (DNS=1.1.1.1 8.8.8.8) and restart tailscaled "
            "so it reports `using \"systemd-resolved\" mode` (ccc-node#2207)"
        )
        resolved_owned = False
        # /var/lib/tailscale is 0700 root, so a doctor run by a non-root bridge
        # account (User=<user> service) cannot stat the state file and Python 3.12's
        # Path.exists() raises PermissionError instead of returning False.
        # That aborted the whole doctor run (#2268). Unknown presence keeps
        # evaluating the world-readable resolv.conf so the #2207 shape is still
        # caught; a clean verdict is downgraded to 경고 "확인 불가".
        # Use stat(), not exists(): Python 3.14's Path.exists() is
        # os.path.exists(), which returns False on PermissionError, so the
        # unreadable state read as "no tailscale state" on ubuntu-26.04 (#2734).
        state_unreadable = ""
        try:
            state.stat()
            state_present = True
        except (FileNotFoundError, NotADirectoryError):
            state_present = False
        except OSError as exc:
            state_present = True
            state_unreadable = f"{type(exc).__name__}: {exc.strerror or exc}"
        if not state_present:
            self.add("정상", item, "해당 없음 (no tailscale state)", "none")
        elif not resolv.exists() and not resolv.is_symlink():
            self.add("경고", item, f"{resolv} missing", remedy)
        else:
            target = ""
            with contextlib.suppress(OSError):
                target = os.readlink(resolv) if resolv.is_symlink() else ""
            try:
                text = resolv.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            servers = [
                line.split()[1]
                for line in text.splitlines()
                if line.strip().startswith("nameserver") and len(line.split()) > 1
            ]
            resolved_owned = "systemd/resolve/" in target
            tailscale_written = "generated by tailscale" in text
            magic_only = bool(servers) and set(servers) <= magic
            if state_unreadable and not (tailscale_written or magic_only):
                seen = (
                    f"systemd-resolved stub ({_printable(target, 60)})" if resolved_owned
                    else f"plain file with upstream {','.join(servers) or 'none'}"
                )
                self.add(
                    "경고", item,
                    f"확인 불가 (tailscale state {_printable(str(state), 60)} unreadable: "
                    f"{_printable(state_unreadable, 60)}); resolv.conf is {seen}",
                    "rerun the doctor as root (`sudo`) to confirm the tailscaled resolver mode (ccc-node#2268)",
                )
            elif resolved_owned:
                self.add("정상", item, f"systemd-resolved stub ({_printable(target, 60)}); tailscaled uses resolved mode", "none")
            elif tailscale_written or magic_only:
                owner = "tailscale-written plain file" if tailscale_written else "plain file"
                self.add(
                    "경고", item,
                    f"{owner} with nameservers {','.join(servers) or 'none'}: after a reboot tailscaled "
                    "(direct/openresolv mode) has no upstream and answers SERVFAIL for every public name",
                    remedy,
                )
            else:
                self.add("정상", item, f"plain file with upstream {','.join(servers) or 'none'} (not tailscale-managed)", "none")

        if resolved_owned:
            self._check_dns_upstream(magic)
        self._check_dns_resolution()

    def _check_dns_upstream(self, magic: set[str]) -> None:
        """systemd-resolved must know an upstream besides MagicDNS (Global or a non-tailscale link)."""
        item = "dns upstream"
        binary = os.environ.get("CCC_DOCTOR_RESOLVECTL_BIN", "resolvectl")
        executable = shutil.which(binary) if binary else None
        if not executable:
            self.add("정상", item, "해당 없음 (resolvectl not available)", "none")
            return
        timeout = subprocess_timeout()
        try:
            proc = subprocess.run(
                [executable, "dns"], text=True, capture_output=True,
                stdin=subprocess.DEVNULL, check=False, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            self.note_timeout(f"{executable} dns", timeout)
            self.add("경고", item, "확인 불가 (resolvectl dns timed out)", "run `resolvectl dns` by hand")
            return
        except OSError:
            self.add("경고", item, "확인 불가 (resolvectl dns failed to start)", "run `resolvectl dns` by hand")
            return
        upstream: list[str] = []
        for line in proc.stdout.splitlines():
            label, _, rest = line.partition(":")
            if "tailscale0" in label:
                continue
            for tok in rest.split():
                if tok not in magic and ("." in tok or ":" in tok) and tok not in upstream:
                    upstream.append(tok)
        if upstream:
            self.add("정상", item, f"upstream {','.join(upstream[:4])}", "none")
        else:
            self.add(
                "경고", item, "systemd-resolved has no upstream besides MagicDNS",
                "add /etc/systemd/resolved.conf.d/10-upstream.conf with DNS=1.1.1.1 8.8.8.8 "
                "(or netplan nameservers) and restart systemd-resolved (ccc-node#2207)",
            )

    def _check_dns_resolution(self) -> None:
        """Resolve one public name the bridge needs; empty CCC_DOCTOR_DNS_PROBE_HOST skips it."""
        item = "dns resolution"
        host = os.environ.get("CCC_DOCTOR_DNS_PROBE_HOST", "api.telegram.org").strip()
        if not host:
            self.add("정상", item, "해당 없음 (probe disabled)", "none")
            return
        binary = os.environ.get("CCC_DOCTOR_GETENT_BIN", "getent")
        executable = shutil.which(binary) if binary else None
        if not executable:
            self.add("정상", item, "해당 없음 (getent not available)", "none")
            return
        timeout = subprocess_timeout()
        try:
            proc = subprocess.run(
                [executable, "hosts", host], text=True, capture_output=True,
                stdin=subprocess.DEVNULL, check=False, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            self.note_timeout(f"{executable} hosts {host}", timeout)
            proc = None
        except OSError:
            proc = None
        if proc is not None and proc.returncode == 0 and proc.stdout.strip():
            self.add("정상", item, f"{host} resolves", "none")
            return
        self.add(
            "경고", item, f"{host} does not resolve",
            "the bridge cannot reach Telegram/Matrix until this resolves: see the `dns resolver mode` row; "
            "`journalctl -u tailscaled | grep 'no upstream resolvers'` confirms the tailscaled case (ccc-node#2207)",
        )

    def check_worker_claude_cli_floor(self) -> None:
        """Warn when the worker model pin needs a newer Claude Code (a2a-nexus#2275).

        On 2026-09-25 the worker pin moved to a model that requires Claude Code
        >= 2.1.280 while both the host CLI and the docker runner image's CLI
        were older: every task got an API 400 and the lanes failed silently for
        a day. This compares the pinned models' floors
        (scripts/lib/claude-cli-model-floor.json) against both CLIs.

        Read-only and provider-free: the worker env file is read for an
        allowlist of keys only (it holds secrets), the host CLI is asked for
        ``--version``, and the runner image is identified by its build label
        (``docker image inspect``) or its ``...-claude-X.Y.Z`` tag. Starting a
        throwaway container is opt-in (CCC_DOCTOR_RUNNER_CLI_PROBE=1). A model
        with no row in the table is never warned on — the floor is not guessed.
        """
        item = "worker claude cli floor"
        env_path = Path(os.environ.get("CCC_DOCTOR_WORKER_ENV_FILE") or WORKER_ENV_FILE_DEFAULT)
        if not env_path.exists():
            self.add("정상", item, "해당 없음 (no A2A worker env file)", "none")
            return
        try:
            env = read_env_file_keys(env_path, WORKER_ENV_READ_KEYS)
        except OSError:
            self.add(
                "경고", item, "확인 불가 (worker env unreadable)",
                f"rerun ccc-doctor as the worker's owner to read {env_path}",
            )
            return
        try:
            table = load_cli_floor_table(CLI_FLOOR_TABLE_PATH)
        except (OSError, ValueError):
            self.add(
                "경고", item, "확인 불가 (model floor table unreadable)",
                f"restore scripts/lib/{CLI_FLOOR_TABLE_PATH.name} from the repo",
            )
            return
        pinned: list[str] = []
        for key in WORKER_MODEL_KEYS:
            model = normalize_model_id(env.get(key, ""))
            if model and model not in pinned:
                pinned.append(model)
        known = {model: table[model] for model in pinned if model in table}
        unknown = ",".join(_printable(model, 60) for model in pinned if model not in table)
        if not known:
            detail = f"floor unknown: {unknown}" if unknown else "no Claude model pin"
            self.add("정상", item, f"해당 없음 ({detail})", "none")
            return
        floor_model = max(known, key=lambda model: known[model])
        floor = known[floor_model]
        need = f"pin {floor_model} needs >= {format_cli_version(floor)}"
        if unknown:
            need += f"; floor unknown: {unknown}"
        self._check_host_cli_floor(env, floor, need)
        self._check_runner_cli_floor(env, floor, need)

    def _check_host_cli_floor(self, env: dict[str, str], floor: tuple[int, int, int], need: str) -> None:
        """Host CLI the worker spawns: A2A_CLAUDE_CODE_BIN, else CLAUDE_BIN, else PATH."""
        item = "worker claude cli floor (host)"
        wanted = format_cli_version(floor)
        upgrade = f"npm i -g @anthropic-ai/claude-code@{wanted} (or newer), then confirm `claude --version`"
        source, configured = "PATH", "claude"
        for key in ("A2A_CLAUDE_CODE_BIN", "CLAUDE_BIN"):
            if env.get(key, "").strip():
                source, configured = key, env[key].strip()
                break
        override = os.environ.get("CCC_DOCTOR_CLAUDE_BIN", "").strip()
        if override:
            source, configured = "CCC_DOCTOR_CLAUDE_BIN", override
        executable: str | None
        if "/" in configured:
            candidate = Path(configured).expanduser()
            executable = str(candidate) if candidate.is_file() and os.access(candidate, os.X_OK) else None
        else:
            executable = shutil.which(configured)
        if executable is None:
            self.add(
                "경고", item,
                f"{need}; host CLI 확인 불가: {source}={_printable(configured)} is not an executable",
                "point the worker at an existing claude binary (systemd passes the value verbatim, "
                f"an inline '#' included); {upgrade}",
            )
            return
        try:
            proc = subprocess.run(
                [executable, "--version"],
                text=True, capture_output=True, stdin=subprocess.DEVNULL, check=False,
                timeout=CLI_VERSION_PROBE_TIMEOUT_SECONDS,
                env={**os.environ, "DISABLE_AUTOUPDATER": "1"},
            )
            version = parse_cli_version(proc.stdout) or parse_cli_version(proc.stderr)
        except subprocess.TimeoutExpired:
            self.note_timeout(f"{executable} --version", CLI_VERSION_PROBE_TIMEOUT_SECONDS)
            version = None
        except OSError:
            version = None
        if version is None:
            self.add(
                "경고", item, f"{need}; host CLI 확인 불가: `{_printable(executable)} --version` gave no version",
                f"run `{_printable(executable)} --version` by hand; {upgrade}",
            )
            return
        status = f"{need}; host={format_cli_version(version)} ({_printable(executable)})"
        if version < floor:
            self.add("경고", item, status, upgrade)
        else:
            self.add("정상", item, status, "none")

    def _docker_cli(self) -> str | None:
        configured = os.environ.get("CCC_DOCTOR_DOCKER_BIN", "").strip()
        if not configured:
            return shutil.which("docker")
        candidate = Path(configured).expanduser()
        return str(candidate) if candidate.is_file() and os.access(candidate, os.X_OK) else None

    def _runner_image_labels(self, docker: str, image: str) -> tuple[str, dict[str, Any]]:
        """("ok", labels) | ("missing", {}) | ("unavailable", {}) — never starts a container."""
        try:
            proc = subprocess.run(
                [docker, "image", "inspect", "--format", "{{json .Config.Labels}}", image],
                text=True, capture_output=True, stdin=subprocess.DEVNULL, check=False,
                timeout=CLI_VERSION_PROBE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            self.note_timeout("docker image inspect", CLI_VERSION_PROBE_TIMEOUT_SECONDS)
            return "unavailable", {}
        except OSError:
            return "unavailable", {}
        if proc.returncode != 0:
            return ("missing" if "no such image" in proc.stderr.lower() else "unavailable"), {}
        try:
            labels = json.loads(proc.stdout.strip() or "null")
        except ValueError:
            labels = None
        return "ok", labels if isinstance(labels, dict) else {}

    def _runner_run_probe(self, docker: str, image: str) -> tuple[int, int, int] | None:
        """Opt-in: throwaway container, no pull, no network, bounded."""
        try:
            proc = subprocess.run(
                [docker, "run", "--rm", "--pull=never", "--network=none",
                 "--entrypoint", RUNNER_CLI_ENTRYPOINT, image, "--version"],
                text=True, capture_output=True, stdin=subprocess.DEVNULL, check=False,
                timeout=RUNNER_RUN_PROBE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            self.note_timeout("docker run <runner image> --version", RUNNER_RUN_PROBE_TIMEOUT_SECONDS)
            return None
        except OSError:
            return None
        if proc.returncode != 0:
            return None
        return parse_cli_version(proc.stdout) or parse_cli_version(proc.stderr)

    def _check_runner_cli_floor(self, env: dict[str, str], floor: tuple[int, int, int], need: str) -> None:
        """CLI baked into A2A_DOCKER_RUNNER_IMAGE: build label, then tag, then opt-in run."""
        item = "worker claude cli floor (runner image)"
        image = env.get("A2A_DOCKER_RUNNER_IMAGE", "").strip()
        enabled = env.get("A2A_DOCKER_RUNNER_ENABLED", "").strip().lower()
        if not image or enabled in {"0", "false", "no", "off"}:
            self.add("정상", item, "해당 없음 (docker runner not configured)", "none")
            return
        wanted = format_cli_version(floor)
        shown = _printable(image)
        rebuild = (
            f"rebuild or `docker load` a runner image whose {RUNNER_CLI_ENTRYPOINT} is >= {wanted} "
            f"(tag ...-claude-{wanted}) and point A2A_DOCKER_RUNNER_IMAGE at it"
        )
        docker = self._docker_cli()
        state, labels = ("unavailable", {}) if docker is None else self._runner_image_labels(docker, image)
        if state == "missing":
            self.add("경고", item, f"{need}; runner image not present locally ({shown})", rebuild)
            return
        version: tuple[int, int, int] | None = None
        source = ""
        package = labels.get(RUNNER_CLI_PACKAGE_LABEL)
        if isinstance(package, str) and package.startswith("@anthropic-ai/claude-code@"):
            version, source = parse_cli_version(package), "label"
        if version is None:
            match = _IMAGE_TAG_CLI_RE.search(image.rsplit("/", 1)[-1].partition(":")[2])
            if match is not None:
                version, source = parse_cli_version(match.group(1)), "tag"
        probe = os.environ.get("CCC_DOCTOR_RUNNER_CLI_PROBE", "").strip() == "1"
        if version is None and probe and docker is not None and state == "ok":
            version, source = self._runner_run_probe(docker, image), "run"
        if version is None:
            if state == "unavailable":
                reason = "docker CLI not found" if docker is None else "docker daemon unavailable"
                self.add(
                    "정상", item,
                    f"{need}; runner 확인 불가 ({reason}; tag carries no CLI version) ({shown})",
                    "none",
                )
                return
            self.add(
                "경고", item,
                f"{need}; runner 확인 불가 (no CLI label/tag{', probe failed' if probe else ''}) ({shown})",
                "rerun with CCC_DOCTOR_RUNNER_CLI_PROBE=1 (bounded `docker run --rm --pull=never "
                f"--network=none`) or check `{RUNNER_CLI_ENTRYPOINT} --version` in the image; {rebuild}",
            )
            return
        status = f"{need}; runner={format_cli_version(version)} via {source} ({shown})"
        if version < floor:
            self.add("경고", item, status, rebuild)
        else:
            self.add("정상", item, status, "none")

    @staticmethod
    def _self_update_abort_reason(line: str) -> str | None:
        """Return the reason of an `abort` log line, else None.

        Matches the shell writer's format: `<ISO8601Z> abort reason=<r> repo=<p>`.
        """
        match = re.match(r"^\S+Z\s+abort\s+reason=(\S+)", line.strip())
        return match.group(1) if match else None

    @staticmethod
    def _is_self_update_success(line: str) -> bool:
        """Return True for a terminal non-abort record.

        Two writers produce one: `log "done result=..."` plain lines and the
        JSONL `audit` records. Both mean the run reached an end state, so both
        close out any older abort streak.
        """
        stripped = line.strip()
        if re.match(r"^\S+Z\s+done\s+result=", stripped):
            return True
        if not stripped.startswith("{"):
            return False
        try:
            record = json.loads(stripped)
        except ValueError:
            return False
        return isinstance(record, dict) and "result" in record

    @staticmethod
    def has_systemd() -> bool:
        """Whether this node booted with a systemd that could own the unit."""
        return Path("/run/systemd/system").is_dir()

    def declared_boot_root(self, line: str) -> str | None:
        """Checkout root a boot-script line starts the bridge from.

        Boot scripts reach the checkout through the shell (`"$HOME/ccc-node/…"`)
        rather than as a literal path, so quotes and $HOME are resolved before
        the shared extractor runs.
        """
        home = os.path.expanduser("~")
        cleaned = line.replace('"', " ").replace("'", " ")
        cleaned = cleaned.replace("${HOME}", home).replace("$HOME", home)
        return self.checkout_root_of(cleaned)

    def check_bridge_boot_path_termux(self, running: str) -> None:
        """Termux:Boot equivalent of the unit check — same property, same severity."""
        boot_dir = Path(os.path.expanduser("~/.termux/boot"))
        declared: list[tuple[Path, str]] = []
        if boot_dir.is_dir():
            for script in sorted(boot_dir.glob("*.sh")):
                try:
                    text = script.read_text(errors="replace")
                except OSError:
                    continue
                for line in text.splitlines():
                    root = self.declared_boot_root(line)
                    if root:
                        declared.append((script, root))
                        break
        for script, root in declared:
            if root != running:
                self.add(
                    "수동필요",
                    "bridge boot path",
                    f"{script} starts {root} but the bridge runs from {running}",
                    "point the Termux:Boot script at the running checkout, or "
                    "remove it; a reboot would otherwise serve the stale copy",
                )
                return
        if declared:
            self.add(
                "정상",
                "bridge boot path",
                f"Termux:Boot script and runtime agree ({running})",
                "none",
            )
        else:
            self.add(
                "경고",
                "bridge boot path",
                f"bridge runs from {running} but no Termux:Boot script starts it",
                "nothing restarts the bridge on reboot; add ~/.termux/boot/start-telegram-bridge.sh "
                "if this node should self-start",
            )

    def _always_on_settings(self) -> dict[str, Any] | None:
        if self.current_settings is not None:
            return self.current_settings
        try:
            data = json.loads(self.settings.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _always_on_local_settings(self) -> dict[str, Any] | None:
        """settings.local.json — install-nunchi.sh registers its SessionStart hook there."""
        try:
            data = json.loads((self.claude_dir / "settings.local.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _session_start_commands(settings: dict[str, Any] | None) -> list[str]:
        """Every SessionStart command-hook string in one settings document."""
        hooks = settings.get("hooks") if isinstance(settings, dict) else None
        groups = hooks.get("SessionStart") if isinstance(hooks, dict) else None
        commands: list[str] = []
        for group in groups if isinstance(groups, list) else []:
            entries = group.get("hooks") if isinstance(group, dict) else None
            for entry in entries if isinstance(entries, list) else []:
                if isinstance(entry, dict) and entry.get("command"):
                    commands.append(str(entry["command"]))
        return commands

    def _merged_session_start_commands(self) -> list[str] | None:
        """SessionStart hooks from settings.json + settings.local.json, as Claude Code merges them.

        Hook arrays from both files all run (identical commands once); None
        when neither file is readable, so the caller assumes the default wiring.
        """
        documents = [self._always_on_settings(), self._always_on_local_settings()]
        if all(document is None for document in documents):
            return None
        merged: list[str] = []
        for document in documents:
            for command in self._session_start_commands(document):
                if command not in merged:
                    merged.append(command)
        return merged

    @staticmethod
    def _hook_stdout_discarded(command: str) -> bool:
        """True when a hook's stdout cannot reach the context: redirected to /dev/null or backgrounded."""
        stripped = command.rstrip()
        backgrounded = stripped.endswith("&") and not stripped.endswith("&&")
        return backgrounded or re.search(r"(?<![0-9])(?:1|&)?>\s*/dev/null", stripped) is not None

    @staticmethod
    def _hook_basename(command: str) -> str:
        try:
            tokens = shlex.split(command)
        except ValueError:
            tokens = command.split()
        scripts = [t for t in tokens if t.endswith((".sh", ".py", ".mjs", ".js"))]
        token = (scripts or tokens or ["?"])[0]
        return _printable(Path(token).name or token, 60)

    def _output_style_file(self, name: str) -> Path | None:
        """Installed file for an outputStyle name: `<name>.md`, else a frontmatter `name:` match."""
        root = self.claude_dir / "output-styles"
        direct = root / f"{name}.md"
        if direct.is_file():
            return direct
        try:
            candidates = sorted(root.glob("*.md"))
        except OSError:
            return None
        for candidate in candidates:
            head = (_always_on_bytes(candidate) or b"")[:4096].decode("utf-8", "replace")
            match = re.match(r"---\n(.*?)\n---", head, re.S)
            if match and re.search(rf"^name:\s*['\"]?{re.escape(name)}['\"]?\s*$", match.group(1), re.M):
                return candidate
        return None

    def _memory_snapshot_estimate(self) -> AlwaysOnSource:
        """SessionStart memory snapshot, estimated from the parts load-memory.sh reads.

        Doctor never runs load-memory.sh: it fires a detached cache refresh and
        a query-time local search, so measuring by execution would mutate the
        caches it reports on. Instead this rebuilds the deterministic parts —
        MEMORY/USER (Hermes fallback), PERSONA, resume pointer, Family Wiki
        cache — each under its own byte cap, then the CCC_MEMORY_MAX_BYTES
        total cap. Query-time local hot memory and section headers are not
        counted, so the row is labelled ``estimated``.
        """
        hint = "lower CCC_MEMORY_MAX_BYTES or trim MEMORY/USER and the wiki prefetch"
        memdir = Path(os.environ.get("CCC_MEMORY_DIR") or (self.claude_dir / "memories"))
        state_dir = Path(os.environ.get("CCC_STATE_DIR") or (self.claude_dir / "state"))
        cache = Path(os.environ.get("CCC_MEMORY_CACHE_DIR") or (self.claude_dir / "hooks/cache"))

        def cat(*paths: Path) -> bytes:
            return b"".join(_always_on_bytes(path) or b"" for path in paths)

        def capped(data: bytes, cap: int) -> bytes:
            return data[:cap] if cap > 0 else data

        mem = cat(memdir / "MEMORY.md", memdir / "USER.md")
        if not mem.strip():
            hermes = self.claude_dir.parent / ".hermes" / "memories"
            mem = cat(hermes / "MEMORY.md", hermes / "USER.md")
        parts = [
            capped(mem, _env_byte_cap("CCC_BUILTIN_MEMORY_MAX_BYTES", 4000)),
            cat(memdir / "PERSONA.md"),
            capped(cat(Path(os.environ.get("CCC_RESUME_FILE") or (state_dir / "resume.md"))),
                   _env_byte_cap("CCC_RESUME_MAX_BYTES", 2000)),
        ]
        if not _env_disabled("CCC_WIKI_MEMORY_ENABLED", "1") and os.environ.get("CCC_NODE_ISOLATION_PROFILE") != "external":
            parts.append(capped(cat(cache / "wiki.txt"), _env_byte_cap("CCC_WIKI_MAX_BYTES", 5000)))
        blob = capped(b"\n".join(part for part in parts if part.strip()),
                      _env_byte_cap("CCC_MEMORY_MAX_BYTES", 12000))
        text = blob.decode("utf-8", "ignore")
        return AlwaysOnSource(
            "memory snapshot", len(text), len(text.encode("utf-8")),
            "estimated (cached parts; local hot memory not counted)", hint,
        )

    def _nunchi_block_estimate(self) -> AlwaysOnSource:
        """nunchi SessionStart block (claude/hooks/nunchi/sessionstart.sh), never executed.

        The hook prints ``nunchi.py assemble`` output: header + open constraints
        bounded by CCC_NUNCHI_CONSTRAINT_BUDGET (default 12000 B, 0 = unbounded)
        + header and facts bounded by CCC_NUNCHI_ASSEMBLE_BUDGET (default
        3000 B; the constraint block is not charged against it — #2500).
        Nothing writes that output to disk, so the row reports the byte
        ceiling ``assemble + constraint``, converted to chars with
        snapshot.md's char/byte ratio. With CCC_NUNCHI_ASSEMBLE=0 the hook
        injects ``head -c 3000 snapshot.md``, which is read directly.
        """
        name = "nunchi working memory"
        hint = "lower CCC_NUNCHI_CONSTRAINT_BUDGET or close stale nunchi constraints"
        state_dir = Path(os.environ.get("CCC_STATE_DIR") or (self.claude_dir / "state"))
        mode = os.environ.get("CCC_NUNCHI_MODE", "").strip()
        if not mode:
            mode = (_always_on_bytes(state_dir / "nunchi.mode") or b"off").decode("utf-8", "replace").strip()
        if mode != "on":
            return AlwaysOnSource(name, 0, 0, "inactive (nunchi mode off)")
        if os.environ.get("CCC_MEMORY_AUDIENCE_SCOPED", "0") in {"1", "true", "TRUE", "on", "ON", "yes", "YES"}:
            return AlwaysOnSource(name, 0, 0, "inactive (audience-scoped)")
        nunchi_home = Path(os.environ.get("NUNCHI_HOME") or (Path.home() / ".nunchi"))
        snapshot = _always_on_bytes(Path(os.environ.get("NUNCHI_SNAPSHOT") or (nunchi_home / "snapshot.md")))
        if snapshot is None:
            return AlwaysOnSource(name, 0, 0, "inactive (no snapshot.md)")
        raw_budget = os.environ.get("CCC_NUNCHI_ASSEMBLE_BUDGET", "3000").strip()
        if os.environ.get("CCC_NUNCHI_ASSEMBLE", "1") in {"0", "false"} or not raw_budget.isdigit():
            # Legacy path, and the hook's own fallback when assemble fails.
            head = snapshot[:3000].decode("utf-8", "ignore")
            return AlwaysOnSource(name, len(head), len(head.encode("utf-8")), "cached (snapshot.md head -c 3000)", hint)
        raw_constraint = os.environ.get("CCC_NUNCHI_CONSTRAINT_BUDGET", "").strip()
        try:
            constraint = int(raw_constraint) if raw_constraint else 12000
        except ValueError:
            constraint = 12000
        constraint = constraint if constraint >= 0 else 12000
        ceiling = int(raw_budget) + constraint
        state = "estimated (budget ceiling)"
        if constraint == 0:
            state = "estimated (fact budget only; CCC_NUNCHI_CONSTRAINT_BUDGET=0 leaves constraints unbounded)"
        text = snapshot.decode("utf-8", "replace")
        ratio = len(text) / len(snapshot) if snapshot else 1.0
        return AlwaysOnSource(name, round(ceiling * ratio), ceiling, state, hint)

    def _report_style_canary(self) -> AlwaysOnSource:
        """report-style-canary.sh: injects the STE rule only while the canary flag is armed."""
        name = "report-style canary"
        try:
            from ccc_report_style import read_report_style
        except Exception:
            return AlwaysOnSource(name, 0, 0, "unmeasured (report-style reader unavailable)")
        try:
            text = read_report_style(self.claude_dir, environ=os.environ)
        except Exception:
            text = ""
        if not text:
            return AlwaysOnSource(name, 0, 0, "conditional (canary flag not armed)")
        return AlwaysOnSource(name, len(text), len(text.encode("utf-8")), "conditional (canary flag armed)",
                              "disarm state/report-style-canary.flag when the canary window ends")

    def _claude_always_on_sources(self) -> list[AlwaysOnSource]:
        settings = self._always_on_settings()
        local = self._always_on_local_settings()
        commands = self._merged_session_start_commands()
        joined = "\n".join(commands or [])
        hooks_dir = Path(os.environ.get("CCC_HOOK_DIR") or (self.claude_dir / "hooks"))
        sources = [
            # Global only: a project CLAUDE.md depends on the session cwd.
            _always_on_source("CLAUDE.md", _always_on_bytes(self.claude_dir / "CLAUDE.md"),
                              "trim ~/.claude/CLAUDE.md"),
        ]
        if commands is None or "load-tools.sh" in joined:
            sources.append(_always_on_source(
                "tools-cheatsheet.md", _tools_cheatsheet_bytes(hooks_dir),
                "trim hooks/tools-cheatsheet.md (load-tools.sh)",
            ))
        else:
            sources.append(AlwaysOnSource("tools-cheatsheet.md", 0, 0, "not-wired"))
        style = None
        for document in (local, settings):  # settings.local.json wins
            if isinstance(document, dict) and document.get("outputStyle") is not None:
                style = document.get("outputStyle")
                break
        if isinstance(style, str) and style.strip() and style.strip().lower() != "default":
            style_file = self._output_style_file(style.strip())
            label = f"output-style {_printable(style.strip(), 40)}"
            if style_file is None:
                sources.append(AlwaysOnSource(label, 0, 0, "no-file (built-in or missing)"))
            else:
                sources.append(_always_on_source(label, _always_on_bytes(style_file),
                                                 f"trim output-styles/{style_file.name}"))
        else:
            sources.append(AlwaysOnSource("output-style", 0, 0, "no-file (default style)"))
        if commands is None or "load-memory.sh" in joined:
            sources.append(self._memory_snapshot_estimate())
        else:
            sources.append(AlwaysOnSource("memory snapshot", 0, 0, "not-wired"))
        if "nunchi/sessionstart.sh" in joined:
            sources.append(self._nunchi_block_estimate())
        if "report-style-canary.sh" in joined:
            sources.append(self._report_style_canary())
        known = ("load-memory.sh", "load-tools.sh", "nunchi/sessionstart.sh", "report-style-canary.sh")
        for command in commands or []:
            if any(marker in command for marker in known) or self._hook_stdout_discarded(command):
                continue
            # Visible but not counted: doctor cannot size an arbitrary hook's stdout without running it.
            sources.append(AlwaysOnSource(f"unmeasured hook {self._hook_basename(command)}", 0, 0,
                                          "unmeasured (not counted)"))
        return sources

    def _codex_always_on_sources(self) -> list[AlwaysOnSource]:
        """Codex global instructions: first non-empty AGENTS.override.md, else AGENTS.md.

        The ccc memory materializer writes its snapshot as a marked block inside
        that file, so the block is split out as its own (measured) source.
        """
        home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
        for name in ("AGENTS.override.md", "AGENTS.md"):
            data = _always_on_bytes(home / name)
            if data is not None and data.strip():
                break
        else:
            return [AlwaysOnSource("AGENTS.md", 0, 0, "absent")]
        hint = f"trim $CODEX_HOME/{name} outside the managed block"
        if len(data) > ALWAYS_ON_READ_MAX_BYTES:
            return [_always_on_source(name, data, hint)]
        text = data.decode("utf-8", "replace")
        begin = text.find(CODEX_MEMORY_BEGIN_MARKER)
        end = text.find(CODEX_MEMORY_END_MARKER)
        if (
            text.count(CODEX_MEMORY_BEGIN_MARKER) != 1
            or text.count(CODEX_MEMORY_END_MARKER) != 1
            or end < begin
        ):
            return [_always_on_source(name, data, hint)]
        end += len(CODEX_MEMORY_END_MARKER)
        block, rest = text[begin:end], text[:begin] + text[end:]
        return [
            _always_on_source(name, rest.encode("utf-8"), hint),
            _always_on_source("memory snapshot (managed block)", block.encode("utf-8"),
                              "lower CCC_CODEX_MEMORY_MAX_BYTES"),
        ]

    def check_always_on_budget(self) -> None:
        """Always-on injection total per source against the provider cap (#2384).

        Read-only: sizes installed files and cached snapshot parts; never runs a
        SessionStart hook. Over cap is 경고 (수동필요 under --strict) and the
        action names which sources to cut, largest first, and by how much.
        """
        item = "always-on budget"
        provider = self.provider
        if provider == "claude":
            sources = self._claude_always_on_sources()
        elif provider == "codex":
            sources = self._codex_always_on_sources()
        else:
            status = f"provider={_printable(provider, 40)}: not-measured (no always-on cap defined)"
            self.add("정상", item, status, "none")
            self.always_on_line = f"always-on: {status}"
            return
        raw_cap = os.environ.get("CCC_ALWAYS_ON_MAX_CHARS", "").strip()
        cap = int(raw_cap) if raw_cap.isdigit() and int(raw_cap) > 0 else ALWAYS_ON_MAX_CHARS[provider]
        for source in sources:
            self.add(
                "정상", f"always-on: {source.name}",
                f"{source.chars:,} chars / {source.nbytes:,} B; {source.chars * 100 / cap:.0f}% of cap; {source.state}",
                "none",
            )
        total_chars = sum(source.chars for source in sources)
        total_bytes = sum(source.nbytes for source in sources)
        summary = (
            f"provider={provider}; total {total_chars:,} chars / {total_bytes:,} B = "
            f"{total_chars * 100 / cap:.0f}% of cap {cap:,} chars"
        )
        if any(source.state.startswith("estimated") for source in sources):
            summary += " (includes estimates)"
        parts = ", ".join(
            f"{source.name} {source.chars:,}"
            for source in sorted(sources, key=lambda s: s.chars, reverse=True)
            if source.chars > 0
        )
        if total_chars <= cap:
            self.add("정상", item, summary, "none")
            self.always_on_line = f"always-on: ok — {summary}" + (f" [{parts}]" if parts else "")
            return
        over = total_chars - cap
        reason = always_on_cut_plan(sources, over)
        self.add("수동필요" if self.strict else "경고", item, f"{summary}; over by {over:,} chars", reason)
        self.always_on_line = f"always-on: OVER — {summary}; {reason}"

    def check_memory_cache(self) -> None:
        script = self.repo / "scripts/ccc-memory-check.sh"
        if os.access(script, os.X_OK):
            env = os.environ.copy()
            env.setdefault("CCC_STATE_DIR", str(self.claude_dir / "state"))
            env.setdefault("CCC_MEMORY_CACHE_DIR", str(self.claude_dir / "hooks/cache"))
            try:
                # Through an explicit bash, never as a bare executable: the
                # script's `#!/usr/bin/env bash` shebang is unresolvable on
                # Termux, so direct exec raised ENOENT and the whole memory
                # diagnostic silently degraded to "unavailable" (#775).
                out = subprocess.run(["bash", str(script), "--json"], text=True, capture_output=True, env=env, timeout=20).stdout.strip()
                mem = json.loads(out) if out else None
            except Exception:
                mem = None
            if isinstance(mem, dict):
                wiki = (mem.get("wiki") or {}).get("status", "unknown")
                # Honcho was retired fleet-wide on 2026-09-01 (TM-2029 phase 3)
                # and 19158f8 removed its plumbing, including 48 lines of
                # ccc-memory-check.sh — that commit added the contract test
                # pinning `.honcho | not`, so the key is now permanently absent
                # by design. It did not update this consumer, so the old
                # `unknown` default kept failing the gate below: the row could
                # not reach 정상 on any node no matter how healthy the cache
                # was, and doctor exited 1 daily over a source that no longer
                # exists — noise that buries real findings.
                #
                # An absent key means retired, so report `disabled`. A key that
                # IS present still gates normally: if some node resurrects the
                # source and reports it stale or failing, that stays 경고.
                honcho_payload = mem.get("honcho")
                if honcho_payload is None:
                    honcho = "disabled"
                else:
                    honcho = (honcho_payload or {}).get("status", "unknown")
                idx = (mem.get("local_index") or {}).get("exists", False)
                nunchi_payload = mem.get("nunchi") or {}
                nunchi = nunchi_payload.get("status", "unknown")
                mempalace = (mem.get("mempalace") or {}).get("status", "unknown")
                audiences = nunchi_payload.get("audience_scoped") or {}
                scoped_enabled = audiences.get("enabled") is True
                scoped_root = str(audiences.get("root_status", "disabled"))
                scoped_invalid = int(audiences.get("invalid_entries", 0) or 0)
                scoped_summary = ""
                if scoped_enabled:
                    scoped_summary = (
                        "; audiences={}/{}/{} root={} invalid={}".format(
                            int(audiences.get("scope_count", 0) or 0),
                            int(audiences.get("private_count", 0) or 0),
                            int(audiences.get("shared_count", 0) or 0),
                            scoped_root,
                            scoped_invalid,
                        )
                    )
                status = (
                    f"wiki={wiki}; honcho={honcho}; local_index={str(idx).lower()}; "
                    f"nunchi={nunchi}; mempalace={mempalace}{scoped_summary}"
                )
                if (
                    wiki in {"ok", "disabled"}
                    and honcho in {"ok", "disabled"}
                    and nunchi in {"ok", "off"}
                    and mempalace in {"ok", "off", "optional"}
                    and (
                        not scoped_enabled
                        or (scoped_root == "ok" and scoped_invalid == 0)
                    )
                ):
                    self.add("정상", "memory cache", status, "none")
                else:
                    self.add(
                        "경고",
                        "memory cache",
                        status,
                        "run scripts/ccc-memory-check.sh --json and inspect body-free cache/nunchi/mempalace diagnostics",
                    )
            else:
                self.add("경고", "memory cache", "diagnostic unavailable", "run scripts/ccc-memory-check.sh manually")
        else:
            self.add("경고", "memory cache", "ccc-memory-check.sh missing", "complete checkout or reinstall scripts")

    def _stale_memory_guidance_files(self) -> list[tuple[str, Path]]:
        """Node-owned guidance files setup.sh seeds once and never overwrites.

        The Hermes home defaults to the sibling of the Claude dir (``~/.hermes``
        next to ``~/.claude``); ``CCC_DOCTOR_HERMES_HOME`` overrides it.
        """
        hermes = Path(os.environ.get("CCC_DOCTOR_HERMES_HOME") or (self.claude_dir.parent / ".hermes")).expanduser()
        return [
            ("CLAUDE.md", self.claude_dir / "CLAUDE.md"),
            ("memories/MEMORY.md", self.claude_dir / "memories" / "MEMORY.md"),
            ("hermes:memories/MEMORY.md", hermes / "memories" / "MEMORY.md"),
        ]

    def check_stale_memory_guidance(self) -> None:
        """Warn when node-owned guidance presents a retired memory layer as current (#2238).

        ``setup.sh`` seeds CLAUDE.md / MEMORY.md only when absent, so template
        fixes never reach an already-seeded node. After the Honcho retirement
        (2026-09-01, #1436) nine nodes still told every session to recall from
        Honcho (recall endpoint, ``~/.hermes/honcho.json``, Routing → Honcho).

        Read-only and warn-only: never rewrites a node-owned file. Reports line
        numbers and pattern labels, never file text. For CLAUDE.md it also says
        whether the memory span still matches the repo template.
        """
        item = "stale-memory-guidance"
        template_span: str | None = None
        template = self.repo / "claude" / "CLAUDE.md.template"
        with contextlib.suppress(OSError, UnicodeDecodeError):
            template_span = memory_stack_span(template.read_text(encoding="utf-8"))
        scanned = 0
        unreadable: list[str] = []
        stale: list[tuple[str, list[tuple[int, list[str]]]]] = []
        span_state = ""
        for name, path in self._stale_memory_guidance_files():
            if not path.is_file():
                continue
            try:
                with path.open("rb") as handle:
                    text = handle.read(_STALE_MEMORY_READ_LIMIT).decode("utf-8", errors="replace")
            except OSError:
                unreadable.append(name)
                continue
            scanned += 1
            hits = stale_memory_guidance_hits(text)
            if hits:
                stale.append((name, hits))
            if name == "CLAUDE.md" and template_span is not None:
                node_span = memory_stack_span(text)
                span_state = (
                    "absent" if node_span is None else "template" if node_span == template_span else "differs"
                )
        skipped = f"; unreadable={','.join(unreadable)}" if unreadable else ""
        span = f"; CLAUDE.md memory-span={span_state}" if span_state else ""
        if not scanned:
            self.add("정상", item, f"해당 없음 (no node-owned guidance files){skipped}", "none")
            return
        if not stale:
            self.add("정상", item, f"files={scanned}; stale=0{span}{skipped}", "none")
            return

        def describe(name: str, hits: list[tuple[int, list[str]]]) -> str:
            lines = ",".join(f"L{lineno}" for lineno, _ in hits[:6])
            more = f"+{len(hits) - 6}" if len(hits) > 6 else ""
            labels: list[str] = []
            for _, found in hits:
                labels.extend(label for label in found if label not in labels)
            return f"{name}:{lines}{more}({'/'.join(labels)})"

        total = sum(len(hits) for _, hits in stale)
        detail = "; ".join(describe(name, hits) for name, hits in stale)
        self.add(
            "경고",
            item,
            f"stale={total} line(s) in {len(stale)} file(s); {detail}{span}{skipped}",
            "node-owned guidance still describes retired Honcho/Supermemory as the current "
            "memory stack, and setup.sh never overwrites seeded files. Preview with "
            "`./setup.sh --refresh-guidance --dry-run`, then run `./setup.sh --refresh-guidance`: "
            "it backs up each file (*.bak-refresh-guidance-<UTC>) and replaces only the "
            "marker-delimited Memory Stack block of claude/CLAUDE.md.template (or, without "
            "markers, the '## Memory Stack' .. '## Fresh Approval Required' span when it is a "
            "known old template version) and the MEMORY.md memory-stack line from "
            "hermes/memories/MEMORY.template.md when it matches the old line exactly. Anything it "
            "refuses (customized span/line) needs the same edit by hand. Doctor never rewrites "
            "these files (ccc-node#2238)",
        )

    def check_tools_cheatsheet(self) -> None:
        """Web routing leftovers and the fleet-notes byte budget of the tools cheatsheet (#3205).

        The web routing rules moved from the node-owned cheatsheet into the
        repo-managed fleet notes that load-tools.sh appends. Two ways that
        guidance goes wrong on a node, both silent without this row
        (fleet-bridge-watch.sh lifts it into the fleet sweep as CHEAT=, #3228):

        * routing lines still in the cheatsheet — the next routing change puts
          two different rules into one session (``setup.sh --refresh-guidance``
          replaces known versions with the template pointer line);
        * cheatsheet + notes over TOOLS_FLEET_NOTES_MAX_BYTES — load-tools.sh
          then drops the whole notes block, web routing included. Under
          TOOLS_FLEET_NOTES_MIN_ROOM_BYTES of room warns before that happens.

        Read-only and warn-only. Reports sizes and line numbers, never file text.
        """
        item = "tools-cheatsheet"
        hooks_dir = self.claude_dir / "hooks"
        cheat = _always_on_bytes(hooks_dir / "tools-cheatsheet.md")
        if cheat is None:
            self.add("정상", item, "해당 없음 (no hooks/tools-cheatsheet.md)", "none")
            return
        text = cheat.decode("utf-8", errors="replace")
        routing = cheatsheet_routing_lines(text)
        notes_off = _env_disabled("CCC_TOOLS_FLEET_NOTES", "1")
        notes = None if notes_off else _always_on_bytes(hooks_dir / "lib" / "tools-fleet-notes.txt")
        body = len(cheat.rstrip(b"\n"))
        extra = len(notes.rstrip(b"\n")) if notes else 0
        total = body + extra + 2 if extra else body
        room = TOOLS_FLEET_NOTES_MAX_BYTES - total
        if notes_off:
            budget = "fleet-notes=off (CCC_TOOLS_FLEET_NOTES)"
        elif not extra:
            budget = f"cheatsheet {body:,} B; fleet-notes=missing"
        else:
            budget = f"cheatsheet {body:,} B + fleet-notes {extra:,} B = {total:,} / {TOOLS_FLEET_NOTES_MAX_BYTES:,} B"
            if room >= 0:
                budget += f" ({room:,} B left)"
        problems: list[str] = []
        actions: list[str] = []
        if extra and total > TOOLS_FLEET_NOTES_MAX_BYTES:
            problems.append(f"over budget by {total - TOOLS_FLEET_NOTES_MAX_BYTES:,} B: load-tools.sh drops the fleet notes")
            actions.append(
                "trim the node-owned hooks/tools-cheatsheet.md until cheatsheet + fleet notes fit "
                f"{TOOLS_FLEET_NOTES_MAX_BYTES:,} B — over budget, every session loses the fleet notes "
                "(web routing included)"
            )
        elif extra and room < TOOLS_FLEET_NOTES_MIN_ROOM_BYTES:
            problems.append(f"low headroom: under {TOOLS_FLEET_NOTES_MIN_ROOM_BYTES:,} B left")
            actions.append(
                "trim the node-owned hooks/tools-cheatsheet.md now: the fleet notes still load, but once "
                f"cheatsheet + fleet notes pass {TOOLS_FLEET_NOTES_MAX_BYTES:,} B every session loses them (#3228)"
            )
        if not notes_off and not extra:
            problems.append("fleet notes missing")
            actions.append("reinstall the hook tree (setup.sh / self-update) so hooks/lib/tools-fleet-notes.txt exists")
        if routing:
            known = sum(1 for _, is_known in routing if is_known)
            where = ",".join(f"L{lineno}" for lineno, _ in routing[:6])
            problems.append(f"web routing lines {where} still in cheatsheet (known={known}/{len(routing)})")
            actions.append(
                "the fleet notes carry web routing since #3205. Preview with "
                "`./setup.sh --refresh-guidance --dry-run` as the bridge user, then run "
                "`./setup.sh --refresh-guidance`: it backs up the file (*.bak-refresh-guidance-<UTC>) and "
                "replaces the lines with the template pointer only when all are known versions; "
                "customized lines need the same edit by hand"
            )
        if not problems:
            self.add("정상", item, f"{budget}; routing-lines=0", "none")
            return
        self.add("경고", item, f"{budget}; " + "; ".join(problems), " — ".join(actions))

    def running_bridge_homes(self) -> list[Path]:
        """Every home a live bridge serves, resolved — the harness account(s).

        Both the ``--path`` it serves and the home of the account running it:
        ``CCC_BRIDGE_DEFAULT_PATH`` may point the bridge at a directory that is
        not the owner's home, and that owner's hooks are still the harness's.
        """
        homes: list[Path] = []
        for line in self.bridge_command_lines():
            home = self.bridge_home_of(line)
            if home:
                with contextlib.suppress(OSError, RuntimeError):
                    homes.append(Path(home).resolve())
        for home_text in self.bridge_owner_homes():
            with contextlib.suppress(OSError, RuntimeError):
                homes.append(Path(home_text).resolve())
        return list(dict.fromkeys(homes))

    def bridge_owner_homes(self) -> list[str]:
        """Login homes of the accounts running a live bridge process."""
        if _pwd is None:
            return []
        try:
            out = subprocess.run(
                ["ps", "-eo", "uid=,command="], text=True, capture_output=True, timeout=10
            ).stdout
        except Exception:
            return []
        homes: list[str] = []
        for line in out.splitlines():
            uid_text, _, command = line.strip().partition(" ")
            if "telegram_bot" not in command or "--path" not in command or "grep" in command:
                continue
            with contextlib.suppress(ValueError, KeyError):
                homes.append(_pwd.getpwuid(int(uid_text)).pw_dir)
        return homes

    def own_home(self) -> Path | None:
        """The doctor account's login home (not ``claude_dir.parent``: that is
        resolved, so a symlinked ``~/.claude`` would name the link target)."""
        if _pwd is not None:
            with contextlib.suppress(KeyError, OSError):
                return Path(_pwd.getpwuid(os.geteuid()).pw_dir)
        with contextlib.suppress(RuntimeError, KeyError):
            return Path.home()
        return None

    def _account_homes(self) -> list[Path]:
        """Account homes that may hold a Claude dir: /root, /home/*, and this one.

        ``CCC_DOCTOR_ACCOUNT_HOMES`` (``os.pathsep``-separated) is the complete
        list when set (test seam); otherwise /root + /home/* + the doctor's own
        login home.
        """
        override = os.environ.get("CCC_DOCTOR_ACCOUNT_HOMES")
        raw: list[Path]
        if override is not None:
            raw = [Path(part) for part in override.split(os.pathsep) if part]
        else:
            raw = [Path("/root")]
            with contextlib.suppress(OSError):
                raw.extend(sorted(Path("/home").iterdir()))
            own = self.own_home()
            if own is not None:
                raw.append(own)
        homes: list[Path] = []
        for home in raw:
            with contextlib.suppress(OSError, RuntimeError):
                homes.append(home.resolve())
        return list(dict.fromkeys(homes))

    @staticmethod
    def _scan_foreign_settings(path: Path) -> tuple[str | None, str | None]:
        """(leftover-hooks description, unreadable note) for one settings file."""
        try:
            payload = _read_regular_bounded(path, _FOREIGN_SETTINGS_READ_LIMIT)
        except (FileNotFoundError, NotADirectoryError):
            return None, None
        except OSError:
            return None, str(path)
        if payload is None:
            return None, f"{path}(symlink, not followed)" if path.is_symlink() else None
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            # RecursionError: deep nesting is the other account's data; it must
            # not abort the whole doctor run.
            return None, f"{path}(unparseable)"
        counts = hook_wiring_counts(data)
        if not counts:
            return None, None
        return f"{path}: hooks={sum(counts.values())} ({describe_hook_events(counts)})", None

    def check_nonharness_account_hooks(self) -> None:
        """Warn when an account that does not run the harness still wires hooks (#2323).

        The harness account is the one whose home a live bridge serves
        (``--path``). setup.sh and self-update only ever refresh that account,
        so hooks wired in another account's ``~/.claude/settings*.json`` freeze
        at whatever version was last installed there — and any Claude session
        that account opens still fires them. Observed on a node whose retired
        root lane kept 17 hooks from 09-11 and ran them once a root login was
        issued.

        Read-only and warn-only: never edits another account's files. Reports
        path, hook count and event names only, never command text. Accounts
        the doctor cannot read (``/root`` from a non-root run) are listed as
        unreadable, not flagged.
        """
        item = "nonharness-account-hooks"
        harness = self.running_bridge_homes()
        if not harness:
            self.add(
                "정상",
                item,
                "해당 없음 (no running bridge; the harness account cannot be identified)",
                "none",
            )
            return
        harness_claude: set[Path] = set()
        for home in harness:
            with contextlib.suppress(OSError, RuntimeError):
                harness_claude.add((home / ".claude").resolve())
        scanned = 0
        unreadable: list[str] = []
        leftovers: list[str] = []
        for home in self._account_homes():
            if any(bridge == home or home in bridge.parents for bridge in harness):
                continue
            claude = home / ".claude"
            resolved_claude: Path | None = None
            with contextlib.suppress(OSError, RuntimeError):
                resolved_claude = claude.resolve()
            if resolved_claude is not None and resolved_claude in harness_claude:
                continue
            try:
                mode = os.stat(claude).st_mode
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                unreadable.append(str(home))
                continue
            if not stat.S_ISDIR(mode):
                continue
            scanned += 1
            for name in _FOREIGN_SETTINGS_NAMES:
                leftover, skipped_note = self._scan_foreign_settings(claude / name)
                if leftover:
                    leftovers.append(leftover)
                if skipped_note:
                    unreadable.append(skipped_note)
        served = ",".join(str(home) for home in harness)
        skipped = f"; unreadable={','.join(unreadable)}" if unreadable else ""
        if not leftovers:
            self.add(
                "정상",
                item,
                f"harness={served}; other accounts with ~/.claude={scanned}; leftover hooks=0{skipped}",
                "none",
            )
            return
        self.add(
            "경고",
            item,
            f"harness={served}; {'; '.join(leftovers)}{skipped}",
            "these accounts do not serve the bridge, so setup.sh/self-update never refresh "
            "their hooks, yet every Claude session they open still fires them. Back up the "
            "file and remove only its `hooks` key, or retire the lane per the node runbook. "
            "If the account is meant to run the harness too, record that on the node page. "
            "Doctor never edits another account's files (ccc-node#2323)",
        )

    def check_nunchi_collection(self) -> None:
        """Surface the nunchi MemPalace collection lane for the live provider.

        Reports (body-free — paths/versions/state only, never transcript body,
        excerpts, session ids or credentials): the configured collection lane
        (from the managed cron) vs the runtime ``CCC_AGENT_PROVIDER`` (DRIFT),
        the source kind/path, the MemPalace binary/version (or peer-facts-only
        degrade), the last collection state/exit/timestamp, and the AGE of the
        newest ingest/sweep tick (#1200 — a frozen pipe keeps its last
        state=ok forever, so freshness needs its own gate). The parsing
        mirrors ``install-nunchi.sh`` ``status`` (``_status_source`` /
        ``_status_collection`` / ``_status_provider_match``) so the doctor and
        the installer cannot diverge in semantics (#920). Severity is 정상 when
        the lane matches the runtime and the last run did not end in error;
        otherwise 경고 (warning, non-fatal — never flips the exit code)."""
        crontab_cmd = os.environ.get("CCC_CRONTAB_CMD", "crontab")
        try:
            cron = subprocess.run(
                [crontab_cmd, "-l"], text=True, capture_output=True, timeout=10
            ).stdout
        except Exception:
            cron = ""
        # Commented-out lines are not configuration (#2845).
        cron = _active_cron_text(cron)

        configured = _configured_nunchi_lane(cron)

        if configured == "none":
            self._check_without_feed(cron)
            return

        # Source kind/path from the refresh cron line (mirrors _status_source).
        kind = "?"
        path = "(none)"
        m = re.search(r"mempalace-refresh\.sh\s+(\w+)\s+(.+?)\s*>>", cron)
        if m:
            kind = "mine" if m.group(1) in ("codex", "piri") else "sweep"
            path = m.group(2).strip()
            if len(path) >= 2 and path[0] in "\"'" and path[-1] == path[0]:
                path = path[1:-1]

        # Provider drift: configured cron lane vs the live runtime provider.
        match = "ok" if self.provider == configured else "DRIFT"

        # MemPalace binary + version (or peer-facts-only degrade).
        mp = os.environ.get("CCC_NUNCHI_MEMPALACE_CLI") or shutil.which("mempalace")
        if not mp and (Path.home() / ".local" / "bin" / "mempalace").exists():
            mp = str(Path.home() / ".local" / "bin" / "mempalace")
        mp_ok = bool(mp) and Path(mp).is_file() and os.access(mp, os.X_OK)
        version = "none"
        if mp_ok:
            with contextlib.suppress(Exception):
                out = subprocess.run(
                    [mp, "--version"], text=True, capture_output=True, timeout=10
                ).stdout
                version = (out.splitlines() or ["unknown"])[-1].strip() or "unknown"

        claude_scoped = _claude_scoped_nunchi_lane(cron, configured, self.provider)
        # A Claude audience-scoped lane has no verbatim MemPalace sweep by
        # design (#1921: ~/.claude/projects is not audience-routable), so a
        # missing binary/status is not a finding there; its health is the
        # sidecar row below plus the ingest tick.
        # The scoped Danso mirror has none either: its state tree is one input
        # for all rooms, and its verbatim store is gotgan (#3372).
        danso_scoped = configured == "danso" and _nunchi_lane_scoped(cron)
        no_sweep_lane = danso_scoped or (claude_scoped and configured == "claude")

        # Last body-free collection state (mirrors _status_collection).
        nunchi_home = Path(os.environ.get("NUNCHI_HOME", Path.home() / ".nunchi"))
        status_file: Path | None = Path(
            os.environ.get(
                "CCC_NUNCHI_MEMPALACE_STATUS", nunchi_home / "mempalace-refresh.status.json"
            )
        )
        # Audience-scoped lanes (#1202): the scoped dispatcher re-execs per
        # scope with CCC_NUNCHI_MEMPALACE_STATUS under
        # <audience-root>/<scope>/nunchi/, so the top-level status file stops
        # updating the day scoping is enabled — reading it reports a healthy
        # lane as frozen forever (실측: 4 nodes, legacy file ~14 days old,
        # scoped files 5 minutes old). Prefer the NEWEST scoped status file.
        scope_count = 0
        if no_sweep_lane:
            # Nothing refreshes MemPalace on this lane, so any refresh status
            # (node-wide, or per-scope files left by a previous Piri lane)
            # only ages: reading it would turn into sweep-tick-stale and
            # promote leftover per-scope ingest ticks over the live top-level
            # one ingest-cron.sh writes. Judge the lane by its ingest tick.
            status_file = None
        elif re.search(r"\bCCC_NUNCHI_AUDIENCE_SCOPED=1\b", cron):
            m_root = re.search(r"\bCCC_NUNCHI_AUDIENCE_ROOT=(\S+)", cron)
            if m_root:
                scoped = sorted(
                    Path(m_root.group(1)).glob("*/nunchi/mempalace-refresh.status.json"),
                    key=lambda p: p.stat().st_mtime if p.exists() else 0,
                    reverse=True,
                )
                scope_count = len(scoped)
                if scoped:
                    status_file = scoped[0]

        # gotgan as the only verbatim store (#3131): the installer drops the
        # MemPalace refresh, so its last status only ages. The gotgan refresh
        # takes its place here, status file and age gate included.
        gotgan = None if claude_scoped else _gotgan_only_lane(cron, nunchi_home)
        if gotgan:
            no_sweep_lane = True
            kind, path, status_file = gotgan

        collection = "not-wired" if status_file is None else "none"
        coll_state = ""
        sweep_finished: int | None = None
        if status_file is not None:
            try:
                data = json.loads(status_file.read_text())
                coll_state = str(data.get("state", ""))
                collection = "state={} exit_code={} finished_at={}".format(
                    data.get("state", "?"),
                    data.get("exit_code", "?"),
                    data.get("finished_at", data.get("started_at", "?")),
                )
                with contextlib.suppress(TypeError, ValueError):
                    sweep_finished = int(data.get("finished_at", data.get("started_at")))
            except Exception:
                collection = "none"

        # Scoped lanes write their ingest tick under the audience root too
        # (#1419); the top-level file is a claude-era leftover there and must
        # not be aged (nosuk 2026-09-02: scoped tick fresh, top-level 10h old).
        scoped_ingest = self._newest_scoped_status(m_root, "ingest.status.json") if scope_count else None
        ticks, stale = self._nunchi_tick_freshness(
            configured,
            nunchi_home,
            sweep_finished,
            sweep_cron_present=bool(gotgan) or (m is not None and not no_sweep_lane),
            scoped=scope_count > 0,
            ingest_status=scoped_ingest,
        )
        if scope_count:
            ticks = f"scopes={scope_count} {ticks}"
        # The installer never wires a refresh line on this lane and
        # mempalace-refresh.sh refuses scoped non-Piri runs, so one present is
        # a hand edit or a stale install — flag it rather than ignore it.
        unexpected_refresh = no_sweep_lane and m is not None
        ticks += " refresh-cron-unexpected" if unexpected_refresh else ""

        status = (
            "configured={}; runtime={}; match={}; source={} {}; "
            "mempalace={} version={}; collection={}; ticks={}"
        ).format(
            configured, self.provider, match, kind, path, mp or "missing", version,
            collection, ticks,
        )

        healthy = (
            match == "ok"
            and (mp_ok or no_sweep_lane)
            and coll_state in {"ok", "running", ""}
            and not stale
            and not unexpected_refresh
        )
        self.add(
            "정상" if healthy else "경고",
            "nunchi collection",
            status,
            "none"
            if healthy
            else "run scripts/install-nunchi.sh and align provider/source; "
            "install MemPalace for verbatim collection; on stale ticks check "
            "~/.nunchi/*.cron.log and the cron PATH (#996/#1200 class)",
        )
        self._check_claude_audience_sidecars(cron, configured, claude_scoped)
        self._check_bridge_scope_mismatch(cron, configured)

    def _check_without_feed(self, cron: str) -> None:
        """The collection row of a node without a nunchi feed.

        Opt-in: no managed cron means nothing is wired — healthy. With
        ``install-nunchi.sh --gotgan-only`` (#3339) the gotgan refresh runs while
        nunchi is off; its one cron line and last run are then the whole check.
        Body-free: provider, path, state and age only.
        """
        line = re.search(
            r"^[^\n]*\bCCC_NUNCHI_GOTGAN_ONLY=1\b[^\n]*gotgan-refresh\.sh\s+(\w+)\s+([^\n]+?)\s*>>", cron, re.M
        )
        if line is None:
            self.add("정상", "nunchi collection", "not enabled (no managed cron)", "none")
            return
        nunchi_home = Path(os.environ.get("NUNCHI_HOME", Path.home() / ".nunchi"))
        status = Path(
            os.environ.get("CCC_NUNCHI_GOTGAN_STATUS") or nunchi_home / "gotgan-refresh.status.json"
        )
        doc: dict = {}
        with contextlib.suppress(OSError, ValueError):
            loaded = json.loads(status.read_text(encoding="utf-8"))
            doc = loaded if isinstance(loaded, dict) else {}
        finished = doc.get("finished_at")
        age = (int(time.time()) - finished) // 60 if type(finished) is int else None
        limit = 1560  # the sweep age gate above: a day and two hours
        with contextlib.suppress(ValueError):
            limit = int(os.environ.get("CCC_NUNCHI_SWEEP_STALE_MIN", "") or limit)
        provider = line.group(1)
        problems = [
            text
            for bad, text in (
                (provider != self.provider, f"DRIFT(lane={provider} runtime={self.provider})"),
                (age is None, "no run recorded"),
                (age is not None and 0 < limit < age, f"STALE({age}min>{limit}min)"),
                (doc.get("state") not in (None, "ok"), f"last run {doc.get('state')}"),
            )
            if bad
        ]
        self.add(
            "경고" if problems else "정상",
            "nunchi collection",
            f"gotgan only (nunchi off by choice); source={provider} {line.group(2).strip()}; "
            f"last run age={'none' if age is None else f'{age}min'}"
            + (f"; {', '.join(problems)}" if problems else ""),
            "check ~/.nunchi/gotgan-refresh.cron.log, or re-run scripts/install-nunchi.sh "
            "--apply --gotgan-only with the provider the bridge runs"
            if problems
            else "none",
        )

    def _check_claude_audience_sidecars(self, cron: str, configured: str, applies: bool) -> None:
        """Flag an audience-scoped Claude node whose collection is structurally 0 (#1921).

        Claude transcripts share one ``~/.claude/projects`` tree, so the scoped
        collector routes a session only through the bridge's per-turn sidecar
        (``<root>/<scope>/claude/session-map/<sid>.json``); with none present
        every item is unmapped and skipped (fail-closed) while the cron keeps
        ticking — the silent-freeze shape #1921 measured (17 days, 0 collected).
        Body-free: counts only, never session ids or scope names.
        """
        if not applies:
            return
        root_match = re.search(r"\bCCC_NUNCHI_AUDIENCE_ROOT=(\S+)", cron)
        root = root_match.group(1).strip("\"'") if root_match else None
        item = "nunchi claude audience map"
        runtime = self._lane_runtime_provider()
        if configured == "claude" and runtime != "claude":
            # #3251: the per-turn sidecar is written only by a Claude bridge turn.
            # On a bridge serving another provider (a Danso bridge whose Claude
            # runs only as an A2A worker) none will ever appear, and the worker
            # sessions carry no audience — re-applying or "serving one Claude
            # turn" cannot fix it. docs/memory.md: such lanes are replaced by
            # the bridge's own (Danso, #3372) or removed.
            self.add(
                "경고",
                item,
                f"DEFECT: the bridge runs '{runtime}', which never writes Claude "
                "session->audience sidecars — the audience-scoped Claude lane is "
                "structurally 0 (worker sessions carry no audience and are skipped)",
                _danso_lane_fix(self._bridge_memory_audience_root() or root)
                if runtime == "danso"
                else "remove the lane with scripts/install-nunchi.sh --remove and quarantine "
                "the node-wide store (docs/memory.md 'Re-scoping a non-scoped lane'); "
                "audience-less worker sessions are not collected (#3251)",
            )
            return
        reapply = (
            "scripts/install-nunchi.sh --apply --claude --audience-scoped "
            f"{root or '<absolute-memory-audience-root>'}"
        )
        if configured != "claude":
            self.add(
                "경고",
                item,
                f"DEFECT: runtime is claude but the audience-scoped nunchi lane is "
                f"'{configured}' — its input never fills, collection is 0",
                f"re-run {reapply}",
            )
            return
        bridge_root = self._bridge_memory_audience_root()
        if root and bridge_root is not None and _resolved(root) != _resolved(bridge_root):
            self.add(
                "경고",
                item,
                "DEFECT: the nunchi cron's audience root differs from the bridge's "
                "memory audience root — the collector never sees the sidecars the "
                "bridge writes, collection is 0",
                f"re-run scripts/install-nunchi.sh --apply --claude --audience-scoped {bridge_root}",
            )
            return
        count, valid = _count_claude_sidecars(Path(root) if root else None)
        if count == 0 or valid == 0:
            what = "no" if count == 0 else f"{count} unreadable/invalid"
            self.add(
                "경고",
                item,
                f"DEFECT: audience-scoped Claude collection has {what} session->audience "
                "sidecar(s) under <root>/*/claude/session-map — every Claude transcript "
                "is unmapped and skipped (fail-closed); collection is 0",
                "update the bridge to a build that writes the per-turn sidecar "
                "(#1921) and let it serve one Claude turn; then check "
                "~/.nunchi/ingest.status.json unmapped/ingested counts",
            )
            return
        self.add("정상", item, f"sidecars={count} valid>=1", "none")

    def _check_bridge_scope_mismatch(self, cron: str, configured: str) -> None:
        """Flag an audience-scoped bridge fed by a non-scoped nunchi lane (#2075).

        Without ``CCC_NUNCHI_AUDIENCE_SCOPED=1`` the feed ingests every route's
        work — owner DM and family rooms alike — into the one node-wide store,
        while the bridge believes memory is partitioned by audience. The lane
        still ticks healthily, so nothing else reports it. Re-applying with
        ``--audience-scoped`` does not undo it: the shared ``ingested-files``
        seen list carries over, so already-ingested jobs are never re-routed
        and the node-wide store keeps the mixed facts until quarantined.
        Body-free: lane name and the bridge root only.
        """
        if configured == "none" or re.search(r"\bCCC_NUNCHI_AUDIENCE_SCOPED=1\b", cron):
            return
        raw_mode, source = self._bridge_env_lookup("CCC_BRIDGE_MEMORY_MODE")
        mode = (raw_mode or "off").strip().lower()
        if mode != "audience-scoped":
            return
        bridge_seen, environs = self._running_bridge_environ()
        if source == "file" and bridge_seen and not environs:
            # #2845: a bridge is running but its environment is unreadable, so
            # the env-file value may be overridden by the unit (Environment= /
            # EnvironmentFile=). Re-scoping a healthy node-global lane on that
            # guess breaks it — report it as unverified, never as a defect.
            self.add(
                "경고",
                "nunchi audience scope",
                "확인 필요: an env file sets bridge memory mode audience-scoped, but the "
                "running bridge's environment could not be read — the live mode may "
                "differ (unit Environment=/EnvironmentFile= overrides); unverified, not a defect",
                "read CCC_BRIDGE_MEMORY_MODE from the running bridge (/proc/<MainPID>/environ) "
                "before any re-scope; do not re-apply --audience-scoped on the env file alone",
            )
            return
        root = self._bridge_memory_audience_root()
        runtime = self._lane_runtime_provider()
        if runtime == "danso" and configured != "danso":
            fix = f"the bridge runs 'danso', so a {configured} lane never fills: " + _danso_lane_fix(root)
        elif configured in {"claude", "piri", "danso"} and runtime != configured:
            # #3251: a scoped claude/piri lane is fed only by that provider's own
            # bridge turns (Claude: per-turn sidecars; Piri: per-scope
            # transcripts; Danso: the bridge's distill journal). On a bridge
            # serving another provider re-scoping leaves collection at 0.
            fix = (
                f"the bridge runs '{runtime}', so a scoped {configured} lane never fills: "
                "remove it with scripts/install-nunchi.sh --remove and quarantine the "
                "node-wide store (docs/memory.md 'Re-scoping a non-scoped lane'); "
                "audience-less worker sessions are not collected (#3251)"
            )
        elif configured in {"claude", "piri", "danso"}:
            fix = (
                f"re-run scripts/install-nunchi.sh --apply --{configured} --audience-scoped "
                f"{root}; then quarantine the node-wide store and re-route ingested jobs "
                "(docs/memory.md 'Re-scoping a non-scoped lane')"
            )
        else:
            fix = (
                f"the {configured} lane has no audience-scoped mode: remove it with "
                "scripts/install-nunchi.sh --remove and quarantine the node-wide store "
                "(docs/memory.md 'Re-scoping a non-scoped lane')"
            )
        self.add(
            "경고",
            "nunchi audience scope",
            f"DEFECT: bridge memory mode is audience-scoped (source={source}) but the "
            f"nunchi '{configured}' lane is not — private and shared route work is "
            "ingested into one node-wide store",
            fix,
        )

    def _bridge_env_files(self) -> tuple[str, list[Path]]:
        """``(bot data dir, [project .env, bridge/.env])`` in settings precedence.

        The env file is ``<PROJECT_ROOT>/.telegram_bot/.env`` — what
        ``Config.load`` (bridge/utils/config.py) reads for ``--path``, whatever
        ``BOT_DATA_DIR`` says (#3015). ``BOT_DATA_DIR`` only moves the data
        (sessions, logs, the audience-root default): a hande/matrix unit sets
        ``BOT_DATA_DIR=~/.ccc-hande`` yet still takes its settings from the
        project ``.telegram_bot/.env``. #2845 read ``<BOT_DATA_DIR>/.env``
        instead, a file no fleet node has (12/12 missing, 2026-12-02), so the
        bridge's real env file was never consulted. The data dir is still
        returned for callers that need the data location.
        """
        project = Path(
            os.environ.get("CCC_DOCTOR_BRIDGE_PROJECT_ROOT")
            or self.running_bridge_home()
            or os.path.expanduser("~")
        ).expanduser()
        _seen, environs = self._running_bridge_environ()
        live_data_dir = next(
            (env["BOT_DATA_DIR"] for env in environs if env.get("BOT_DATA_DIR")), None
        )
        data_dir = (
            live_data_dir
            or os.environ.get("BOT_DATA_DIR")
            or str(project / ".telegram_bot")
        )
        return data_dir, [project / ".telegram_bot" / ".env", self.repo / "bridge/.env"]

    def bridge_process_ids(self) -> list[int]:
        """PIDs of live bridge processes (same match as ``bridge_command_lines``)."""
        try:
            out = subprocess.run(
                ["ps", "-eo", "pid=,command="], text=True, capture_output=True, timeout=10
            ).stdout
        except Exception:
            return []
        pids: list[int] = []
        for line in out.splitlines():
            if "telegram_bot" not in line or "--path" not in line or "grep" in line:
                continue
            head = line.strip().split(None, 1)[0]
            if head.isdigit():
                pids.append(int(head))
        return pids

    def _running_bridge_environ(self) -> tuple[bool, list[dict[str, str]]]:
        """``(bridge seen, [per-process env subsets])`` for live bridges (#2845).

        The settings a running bridge actually uses come from its process
        environment — including unit ``Environment=``/``EnvironmentFile=``
        values the env files on disk do not show (one node, 2026-11-21:
        ``bridge/.env`` and the data-dir ``.env`` said audience-scoped while
        the unit's later EnvironmentFile made the live mode ``off``). Only
        ``BRIDGE_PROCESS_ENV_KEYS`` are kept; nothing is printed.

        ``CCC_DOCTOR_BRIDGE_ENVIRON_FILE`` replaces the live probe (tests, or
        an operator pinning one bridge): empty = no bridge running; a missing
        path = a bridge whose environment is unreadable; otherwise a
        NUL- or newline-separated ``KEY=value`` file.
        """
        cached = getattr(self, "_bridge_environ_cache", None)
        if cached is not None:
            return cached
        override = os.environ.get("CCC_DOCTOR_BRIDGE_ENVIRON_FILE")
        result: tuple[bool, list[dict[str, str]]]
        if override is not None:
            if not override:
                result = (False, [])
            else:
                try:
                    text = Path(override).read_text(errors="replace")
                except OSError:
                    result = (True, [])
                else:
                    entries = text.replace("\0", "\n").splitlines()
                    result = (True, [_environ_subset(entries)])
        else:
            pids = self.bridge_process_ids()
            environs: list[dict[str, str]] = []
            for pid in pids:
                try:
                    raw = Path(f"/proc/{pid}/environ").read_bytes()
                except OSError:
                    continue
                entries = raw.decode("utf-8", errors="replace").split("\0")
                environs.append(_environ_subset(entries))
            result = (bool(pids), environs)
        self._bridge_environ_cache = result
        return result

    def _bridge_env_lookup(self, key: str) -> tuple[str | None, str | None]:
        """``(value, source)`` for one bridge setting, in the bridge's own order.

        Running bridge process env first (``source=process``), then this
        doctor's env (``doctor-env``), then the env files the bridge reads —
        data-dir ``.env`` then ``bridge/.env`` (``file``; never sourced). With
        several bridges, any ``audience-scoped`` memory mode wins: one scoped
        bridge is enough for the scope check to apply.
        """
        _seen, environs = self._running_bridge_environ()
        live = [env[key] for env in environs if env.get(key)]
        if live:
            if key == "CCC_BRIDGE_MEMORY_MODE":
                for value in live:
                    if value.strip().lower() == "audience-scoped":
                        return value, "process"
            return live[0], "process"
        value = os.environ.get(key)
        if value:
            return value, "doctor-env"
        _data_dir, files = self._bridge_env_files()
        value = next((v for v in (_dotenv_value(f, key) for f in files) if v), None)
        return (value, "file") if value else (None, None)

    def _lane_runtime_provider(self) -> str:
        """Provider the bridge serves, for judging which nunchi lane can fill (#3251).

        The running bridge's own ``CCC_AGENT_PROVIDER`` wins (a unit
        ``EnvironmentFile=`` can differ from this doctor's env); otherwise the
        doctor's provider, which ``check_bridge_status`` already aligned with the
        bridge's status output.
        """
        value, source = self._bridge_env_lookup("CCC_AGENT_PROVIDER")
        if source == "process" and value:
            return value.strip().lower()
        return self.provider

    def _bridge_env_value(self, key: str) -> str | None:
        """One bridge setting (see ``_bridge_env_lookup`` for the order)."""
        return self._bridge_env_lookup(key)[0]

    def _bridge_memory_audience_root(self) -> str | None:
        """The bridge's audience root, mirroring settings precedence (#1921).

        Running bridge process env, then this doctor's env, then the bot data
        dir ``.env``, then ``bridge/.env`` for ``CCC_BRIDGE_MEMORY_AUDIENCE_ROOT``
        (#2845); otherwise the settings default ``<bot-data-dir>/memory-audiences``.
        A live ``BOT_DATA_DIR`` wins over one written in an env file. Only that
        one key (and ``BOT_DATA_DIR``) is read from an env file — never sourced,
        never shown.
        """
        data_dir, files = self._bridge_env_files()
        value = self._bridge_env_value("CCC_BRIDGE_MEMORY_AUDIENCE_ROOT")
        if value:
            return value
        _live_dd, dd_source = self._bridge_env_lookup("BOT_DATA_DIR")
        if dd_source == "file":
            data_dir = next(
                (v for v in (_dotenv_value(f, "BOT_DATA_DIR") for f in files) if v),
                data_dir,
            )
        return str(Path(data_dir).expanduser() / "memory-audiences")

    @staticmethod
    def _newest_scoped_status(m_root, name: str) -> Path | None:
        """Newest ``<audience-root>/*/nunchi/<name>`` or None (scoped lanes, #1202/#1419)."""
        if not m_root:
            return None
        cands = sorted(
            Path(m_root.group(1)).glob(f"*/nunchi/{name}"),
            key=lambda p: p.stat().st_mtime if p.exists() else 0,
            reverse=True,
        )
        return cands[0] if cands else None

    def _nunchi_tick_freshness(
        self,
        configured: str,
        nunchi_home: Path,
        sweep_finished: int | None,
        *,
        sweep_cron_present: bool,
        scoped: bool = False,
        ingest_status: Path | None = None,
    ) -> tuple[str, list[str]]:
        """Age the newest ingest/sweep ticks for check_nunchi_collection (#1200).

        A pipe that stops firing leaves its last status frozen at state=ok, so
        state alone reports a healthy lane forever (실측: 4 nodes frozen ~14
        days, all 정상). Returns a body-free ``ticks`` summary plus the stale
        findings. Thresholds are env-tunable minutes
        (CCC_NUNCHI_SWEEP_STALE_MIN default 1560, CCC_NUNCHI_INGEST_STALE_MIN
        default 360); 0 disables that lane's age gate. The ingest status file
        is demanded on the claude and danso lanes — their managed mirrors
        always write it; piri/codex feeders report through their own lanes
        (표기만). The tick's own ``feed_provider_mismatch`` and ``skipped``
        fields are surfaced too: a lane can tick on schedule and still be
        ingesting nothing (#1698).
        """

        def _stale_min(env: str, default: int) -> int:
            with contextlib.suppress(TypeError, ValueError):
                return int(os.environ.get(env, "") or default)
            return default

        now = int(time.time())
        stale: list[str] = []
        sweep_stale_min = _stale_min("CCC_NUNCHI_SWEEP_STALE_MIN", 1560)
        ingest_stale_min = _stale_min("CCC_NUNCHI_INGEST_STALE_MIN", 360)

        sweep_tick = "none"
        if sweep_finished is not None:
            sweep_age = max(0, (now - sweep_finished) // 60)
            sweep_tick = f"age={sweep_age}min"
            if sweep_stale_min and sweep_age > sweep_stale_min:
                stale.append(f"sweep-tick-stale({sweep_age}min>{sweep_stale_min}min)")
        elif sweep_cron_present:
            # The managed refresh cron exists but no tick ever landed (or the
            # status file vanished) — the lane never ran where it should.
            stale.append("sweep-status-missing")

        ingest_file = ingest_status or Path(
            os.environ.get("CCC_NUNCHI_INGEST_STATUS", nunchi_home / "ingest.status.json")
        )
        ingest_tick = "none"
        ingest_finished: int | None = None
        ingest_doc: dict = {}
        with contextlib.suppress(Exception):
            loaded = json.loads(ingest_file.read_text())
            if isinstance(loaded, dict):
                ingest_doc = loaded
        with contextlib.suppress(Exception):
            ingest_finished = int(ingest_doc.get("finished_at"))
        if ingest_finished is not None:
            ingest_age = max(0, (now - ingest_finished) // 60)
            ingest_tick = f"age={ingest_age}min"
            if ingest_stale_min and ingest_age > ingest_stale_min:
                stale.append(f"ingest-tick-stale({ingest_age}min>{ingest_stale_min}min)")
        elif configured in ("claude", "danso") and not scoped:
            # Scoped lanes keep their feed artefacts under the audience root
            # (#1202) — the top-level file is legitimately absent there. The
            # danso lane is a mirror with no CLI to be missing, so like claude
            # it always writes a tick; an absent file is a real finding.
            stale.append("ingest-status-missing")

        # A fresh tick is not proof of a working lane. When the installed feed
        # and the runtime provider disagree, the wrong lane runs, exits 0 and
        # ticks on schedule while the fact DB stays frozen — invisible for 43
        # days on soonwook (#1698). The feeds now say so in their own tick.
        if ingest_doc.get("feed_provider_mismatch") is True:
            stale.append(
                "feed-provider-mismatch(feed={} provider={})".format(
                    ingest_doc.get("feed") or "?", ingest_doc.get("feed_provider") or "?"
                )
            )
        skipped = ingest_doc.get("skipped")
        if isinstance(skipped, str) and skipped:
            stale.append(f"ingest-skipped({skipped})")

        ticks = f"ingest:{ingest_tick} sweep:{sweep_tick}"
        if stale:
            ticks += " STALE[{}]".format(",".join(stale))
        return ticks, stale

    def current_cron_gen_stamp(self, script_rel: str) -> str | None:
        """Recompute an installer's generation stamp from the current checkout.

        Delegates to scripts/lib/installer-gen-stamp.sh so the stamp algorithm
        (content-only hash-of-hashes) keeps exactly one implementation — the
        one the installers stamp with — and to ccc_installer_gen_stamp_auto so
        the stamp INPUTS (installer + shared rendering libs, #1077) come from
        the single list the installers used at apply time. Explicit `bash`
        because a repo shebang cannot resolve on Termux (no /usr/bin/env).
        Returns None when the checkout is incomplete or the helper rejects
        its input.
        """
        lib = self.repo / "scripts" / "lib" / "installer-gen-stamp.sh"
        script = self.repo / script_rel
        if not lib.is_file() or not script.is_file():
            return None
        try:
            out = subprocess.run(
                ["bash", "-c", '. "$1"; ccc_installer_gen_stamp_auto "$2"', "_", str(lib), str(script)],
                text=True, capture_output=True, timeout=10,
            )
        except Exception:
            return None
        stamp = out.stdout.strip()
        if out.returncode != 0 or not CRON_GEN_FULL_RE.fullmatch(stamp):
            return None
        return stamp

    def check_cron_drift(self) -> None:
        """Surface installer-managed cron entries frozen at older code (#1081).

        Nothing re-runs an installer when the repo moves, so a rendered entry
        stays at its apply-time version until someone notices (#996: 4 days of
        silent no-op; #1067: manual 10-node re-apply). One row per known
        marker: 정상 when the lane is absent (opt-in) or every managed line's
        `gen` stamp matches the current checkout; 경고 (non-fatal — never
        flips the exit code) when lines are unstamped (pre-#1081) or stamped
        by older installer content. Marked lines no repo installer renders are
        surfaced once: documented hand-installed markers
        (CRON_KNOWN_UNMANAGED_MARKERS) as 정상, unknown ones as 경고 so stale
        duplicates like the #1079 ghost entries stay visible.
        """
        crontab_cmd = os.environ.get("CCC_CRONTAB_CMD", "crontab")
        try:
            cron = subprocess.run(
                [crontab_cmd, "-l"], text=True, capture_output=True, timeout=10
            ).stdout
        except Exception:
            cron = ""
        lines = cron.splitlines()

        for name, marker, script_rel, apply_hint in CRON_MARKER_INSTALLERS:
            item = f"cron gen {name}"
            # Managed-unit bookkeeping lines (# ccc-node:<lane>:begin/end,
            # #1077) carry the lane marker as a substring but are not entries —
            # only entry lines bear a gen stamp, so count/stamp entries only.
            owned = [
                ln for ln in lines
                if marker in ln and not CRON_BLOCK_MARKER_RE.search(ln)
            ]
            if not owned:
                self.add("정상", item, "not installed (opt-in)", "none")
                continue
            gens = [m.group(1) for m in (CRON_GEN_RE.search(ln) for ln in owned) if m]
            base = f"lines={len(owned)}"
            current = self.current_cron_gen_stamp(script_rel)
            if current is None:
                self.add("경고", item,
                         f"{base}; cannot recompute current stamp (checkout incomplete)",
                         "run validate-harness; the checkout is missing the installer or the gen-stamp lib")
                continue
            mismatched = [g for g in gens if g != current]
            if mismatched:
                self.add("경고", item,
                         f"{base}; installed gen={mismatched[0]} != current gen={current} — entry frozen at older installer",
                         apply_hint)
            elif len(gens) < len(owned):
                self.add("경고", item,
                         f"{base}; unstamped pre-#1081 entry (current gen={current})",
                         apply_hint + " to stamp it")
            else:
                self.add("정상", item, f"{base}; gen={current} current", "none")

        known = tuple(m for _, m, _, _ in CRON_MARKER_INSTALLERS) + CRON_AUX_MARKERS
        documented: list[str] = []
        unknown: list[str] = []
        for ln in lines:
            if "# ccc-node:" not in ln and "# nunchi:" not in ln:
                continue
            if any(k in ln for k in known):
                continue
            found = CRON_MARKER_RE.search(ln)
            label = found.group(0) if found else "(unparseable marker)"
            if any(k in ln for k in CRON_KNOWN_UNMANAGED_MARKERS):
                if label not in documented:
                    documented.append(label)
            elif label not in unknown:
                unknown.append(label)
        if documented:
            self.add("정상", "cron unmanaged markers",
                     ", ".join(documented) + " — documented hand-installed lines (no installer renders them)",
                     "none")
        if unknown:
            self.add("경고", "cron unmanaged markers",
                     ", ".join(unknown) + " — no installer in this repo renders these (hand-installed or stale)",
                     "remove stale entries by hand (#1079); such lines never receive gen stamps")

    def print_report(self) -> None:
        print("# ccc doctor\n")
        print(f"- repo: `{self.repo}`")
        print(f"- harness version: `{self.harness_version()}`")
        print(f"- claude dir: `{self.claude_dir}`")
        print(f"- mode: `{self.mode}`")
        print(f"- provider: `{self.provider}`")
        print(f"- readiness: `{self.readiness}`")
        print(f"- distill readiness: `{self.distill_readiness}`\n")
        print("## 진단 요약\n")
        print(f"- 정상: {self.counts['정상']}")
        print(f"- 경고: {self.counts['경고']}")
        print(f"- 교정가능: {self.counts['교정가능']}")
        print(f"- 수동필요: {self.counts['수동필요']}\n")
        print("| 분류 | 항목 | 상태 | 조치 |")
        print("|---|---|---|---|")
        for row in self.rows:
            print(f"| {row.klass} | `{row.item}` | {row.status} | {row.action} |")
        print("\n## 경계\n")
        print("- Diagnostics are read-only unless `--fix --apply` or `--rollback --apply` is explicitly used.")
        print("- `--fix` and `--rollback` alone are dry-run only.")
        print("- No remote nodes, secrets, broker/Gateway restarts, bridge restarts, migrations, or provider sends are touched.")

    def json_report_text(self) -> str:
        report = {
            "repo": str(self.repo),
            "harnessVersion": self.harness_version(),
            "claudeDir": str(self.claude_dir),
            "mode": self.mode,
            "provider": self.provider,
            "readiness": self.readiness,
            "distillReadiness": self.distill_readiness,
            "counts": self.counts,
            "rows": [
                {
                    "class": row.klass,
                    "item": row.item,
                    "status": row.status,
                    "action": row.action,
                }
                for row in self.rows
            ],
        }
        return json.dumps(report, ensure_ascii=False, sort_keys=True)

    def report_exit_code(self) -> int:
        """Exit non-zero for correctable/manual findings; warnings do not count."""

        return 1 if self.counts["수동필요"] > 0 or self.counts["교정가능"] > 0 else 0

    def desired_settings(self) -> dict[str, Any] | None:
        if not self.settings_valid or self.mode not in {"standalone", "plugin"} or self.current_settings is None:
            return None
        base_path = self.repo / "claude/settings.base.json"
        if not base_path.is_file():
            return None
        desired = json.loads(json.dumps(self.current_settings))
        base = self.load_json(base_path)
        desired["outputStyle"] = base.get("outputStyle")
        desired["statusLine"] = base.get("statusLine")
        desired.setdefault("hooks", {})
        for event in ("SessionStart", "PostCompact"):
            desired["hooks"][event] = (base.get("hooks") or {}).get(event)
        if self.mode == "standalone":
            overlay_path = self.repo / "claude/hooks/enforcement-overlay.json"
            if not overlay_path.is_file():
                return None
            overlay = self.load_json(overlay_path)
            for event in ("PostToolUse", "UserPromptSubmit", "Notification", "Stop", "SessionEnd"):
                desired["hooks"][event] = (overlay.get("hooks") or {}).get(event)
        return desired

    def settings_needs_repair(self) -> bool:
        desired = self.desired_settings()
        if desired is None or self.current_settings is None:
            return False
        return json.dumps(self.current_settings, sort_keys=True, separators=(",", ":")) != json.dumps(desired, sort_keys=True, separators=(",", ":"))

    def validate_settings_backup(self, archive: Path | None) -> bool:
        if not archive or not archive.is_file():
            return False
        return self.archive_step_ok(
            ["tar", "-tzf", str(archive), "settings.json"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

    def timestamp(self) -> str:
        # Backup-name suffix only. Local time, exactly what the former
        # `date +%Y%m%d-%H%M%S` subprocess produced, so archive names stay
        # comparable with older backups on the same node.
        return datetime.now().strftime("%Y%m%d-%H%M%S")

    def apply_settings_repair(self) -> bool:
        desired = self.desired_settings()
        if desired is None or not self.settings_needs_repair():
            return False
        ts = self.timestamp()
        backup_dir = self.claude_dir / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        archive = backup_dir / f"ccc-doctor-{ts}.tar.gz"
        ok = self.archive_step_ok(["tar", "-czf", str(archive), "-C", str(self.claude_dir), "settings.json"])
        if not ok or not self.validate_settings_backup(archive):
            print(f"failed to create valid settings backup: {archive}", file=sys.stderr)
            return False
        # Keep the live file's mode (setup.sh's atomic_install does the same
        # for an existing destination); fall back to owner-only if it is gone.
        try:
            mode = stat.S_IMODE(self.settings.stat().st_mode)
        except OSError:
            mode = 0o600
        payload = (json.dumps(desired, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        atomic_write_bytes(self.settings, payload, mode)
        print(f"applied settings.json repair; backup={archive}")
        return True

    def latest_rollback_backup(self) -> Path | None:
        backup_dir = self.claude_dir / "backups"
        if not backup_dir.is_dir():
            return None
        backups = list(backup_dir.glob("ccc-doctor-[0-9]*.tar.gz"))
        return max(backups, key=lambda p: p.stat().st_mtime) if backups else None

    def apply_settings_rollback(self, archive: Path) -> bool:
        if not self.validate_settings_backup(archive):
            return False
        ts = self.timestamp()
        backup_dir = self.claude_dir / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        pre_archive = backup_dir / f"ccc-doctor-pre-rollback-{ts}.tar.gz"
        if self.settings.is_file():
            created = self.archive_step_ok(
                ["tar", "-czf", str(pre_archive), "-C", str(self.claude_dir), "settings.json"],
            )
            if not created or not self.validate_settings_backup(pre_archive):
                pre_archive.unlink(missing_ok=True)
                print("failed to create valid pre-rollback settings backup; refusing rollback.", file=sys.stderr)
                return False
        restored = self.archive_step_ok(
            ["tar", "-xzf", str(archive), "-C", str(self.claude_dir), "settings.json"],
        )
        if not restored:
            print(f"failed to restore settings.json; recovery backup preserved at {pre_archive}", file=sys.stderr)
            return False
        print(f"applied settings.json rollback; restored={archive}; preRollbackBackup={pre_archive}")
        return True

    def file_repair_list(self) -> list[str]:
        out: list[str] = []
        groups: list[str] = []
        if self.scope_has("hooks"):
            groups += self.hook_files()
        if self.scope_has("output-styles"):
            groups += OUTPUT_STYLE_FILES
        for rel in groups:
            src = self.repo / "claude" / rel
            dst = self.claude_dir / rel
            if not dst.is_file() or (src.is_file() and not self.installed_matches_source(src, dst)):
                out.append(rel)
        return out

    def is_path_under(self, path: Path, root: Path) -> bool:
        p = path.resolve(strict=False)
        r = root.resolve(strict=False)
        return p == r or r in p.parents

    def validate_file_repair_target(self, rel: str) -> bool:
        src = self.repo / "claude" / rel
        dst = self.claude_dir / rel
        if not (rel.startswith("hooks/") or rel.startswith("output-styles/")):
            print(f"unsupported repair target: {rel}", file=sys.stderr)
            return False
        if not src.is_file():
            print(f"source file missing: {src}", file=sys.stderr)
            return False
        if src.is_symlink():
            print(f"source symlink refused: {src}", file=sys.stderr)
            return False
        if dst.parent.is_symlink():
            print(f"destination parent symlink refused: {dst.parent}", file=sys.stderr)
            return False
        if dst.is_symlink():
            print(f"destination symlink refused: {dst}", file=sys.stderr)
            return False
        if rel.startswith("hooks/") and not self.is_path_under(dst, self.claude_dir / "hooks"):
            print(f"destination escapes hooks dir: {dst}", file=sys.stderr)
            return False
        if rel.startswith("output-styles/") and not self.is_path_under(dst, self.claude_dir / "output-styles"):
            print(f"destination escapes output-styles dir: {dst}", file=sys.stderr)
            return False
        return True

    def validate_file_repair_backup(self, archive: Path, expected: list[str]) -> bool:
        if not archive.is_file():
            return False
        listing = self.run_archive(["tar", "-tzf", str(archive)], capture_output=True, text=True)
        if listing is None or listing.returncode != 0:
            return False
        archived = {line.rstrip("/") for line in listing.stdout.splitlines() if line}
        return set(expected).issubset(archived)

    def backup_file_repairs(self, rels: list[str]) -> Path | None:
        ts = self.timestamp()
        backup_dir = self.claude_dir / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        archive = backup_dir / f"ccc-doctor-files-{ts}.tar.gz"
        manifest = backup_dir / f"ccc-doctor-files-{ts}.manifest.txt"
        existing = [rel for rel in rels if (self.claude_dir / rel).exists()]
        if existing:
            with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8") as fh:
                for rel in existing:
                    fh.write(rel + "\n")
                list_path = fh.name
            try:
                created = self.archive_step_ok(
                    ["tar", "-czf", str(archive), "-C", str(self.claude_dir), "-T", list_path],
                )
            finally:
                Path(list_path).unlink(missing_ok=True)
        else:
            created = self.archive_step_ok(
                ["tar", "-czf", str(archive), "-C", str(self.claude_dir), "--files-from", "/dev/null", "--warning=no-file-changed"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        if not created or not self.validate_file_repair_backup(archive, existing):
            archive.unlink(missing_ok=True)
            manifest.unlink(missing_ok=True)
            print("failed to create valid scoped file-repair backup; refusing repair.", file=sys.stderr)
            return None
        if not existing:
            manifest.write_text("no pre-existing files for scoped repair\n", encoding="utf-8")
        return archive

    def apply_file_repairs(self) -> bool:
        rels = self.file_repair_list()
        if not rels:
            return False
        if self.mode != "standalone":
            print(f"install mode is {self.mode}; refusing scoped file repair to avoid plugin/standalone double-firing.", file=sys.stderr)
            return False
        for rel in rels:
            if not self.validate_file_repair_target(rel):
                return False
        archive = self.backup_file_repairs(rels)
        if archive is None:
            return False
        for rel in rels:
            src = self.repo / "claude" / rel
            dst = self.claude_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            # Reinstall the way setup.sh installs — a plain copy would drop the
            # canonical-path rewrite and point the repaired file at a checkout
            # that does not exist on a non-canonical node.
            self.install_source_file(src, dst)
        print(f"applied scoped file repair; backup={archive}; repaired={','.join(rels)}")
        return True


def parse_args(argv: list[str]) -> tuple[int, bool, bool, bool, bool, str, bool, bool]:
    fix = rollback = apply = json_output = strict = always_on = False
    scope = "settings"
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--fix":
            fix = True
        elif arg == "--rollback":
            rollback = True
        elif arg in {"--apply", "--write"}:
            apply = True
        elif arg == "--json":
            json_output = True
        elif arg == "--strict":
            strict = True
        elif arg == "--always-on-summary":
            always_on = True
        elif arg == "--scope":
            if i + 1 >= len(argv):
                print("--scope requires a value", file=sys.stderr)
                return 2, fix, rollback, apply, json_output, scope, strict, always_on
            i += 1
            scope = argv[i]
        elif arg.startswith("--scope="):
            scope = arg.split("=", 1)[1]
        elif arg in {"-h", "--help"}:
            print("Usage: ccc-doctor.sh [--fix [--apply] [--scope=settings|files|hooks,output-styles]] [--rollback [--apply]]")
            print("       ccc-doctor.sh [--json] [--strict] | --always-on-summary")
            print()
            print("Diagnostics classify checks as: 정상 / 경고 / 교정가능 / 수동필요.")
            print()
            print("Repair boundary:")
            print("- `--fix` is a dry-run plan and makes no filesystem changes.")
            print("- `--fix --apply` defaults to `--scope=settings` and writes only deterministic")
            print("  settings.json repairs for 교정가능 outputStyle/statusLine/hook wiring drift,")
            print("  after a backup tar is created.")
            print("- `--fix --apply --scope=files` reinstalls only allowlisted hook scripts and")
            print("  output-style files from the repo after a scoped backup. It refuses symlinks,")
            print("  path traversal, missing repo sources, and ambiguous/manual install modes.")
            print("- `--rollback` is a dry-run plan that selects the latest ccc-doctor settings backup.")
            print("- `--rollback --apply` restores only settings.json from that backup, after backing up")
            print("  the current settings.json as `ccc-doctor-pre-rollback-*.tar.gz`.")
            print("- 수동필요/risky/system-level items fail closed and are never auto-repaired.")
            print("- The worker Claude CLI floor check reads the runner image's CLI version from its")
            print("  build label or tag only; CCC_DOCTOR_RUNNER_CLI_PROBE=1 opts in to a throwaway")
            print("  `docker run --rm --pull=never --network=none` when neither carries it.")
            print("- `--json` writes exactly one JSON object to stdout (surrounding whitespace")
            print("  only); probe/subprocess diagnostics go to stderr so stdout stays strictly")
            print("  machine-parseable. `--fix`/`--rollback` take precedence and emit human text.")
            print("- `--strict` turns an over-cap always-on budget (#2384) from 경고 into 수동필요.")
            print("- `--always-on-summary` prints only the one-line always-on budget summary.")
            print()
            print("Exit codes (human and --json alike): 0 when only 정상/경고 findings exist; 1")
            print("when any 교정가능 (correctable) or 수동필요 (manual) finding is present. 경고")
            print("(warning) findings do not change the exit code.")
            return 0, fix, rollback, apply, json_output, scope, strict, always_on
        else:
            print(f"Unknown flag: {arg}", file=sys.stderr)
            return 2, fix, rollback, apply, json_output, scope, strict, always_on
        i += 1
    parts = scope.split(",") if scope else [""]
    if any(part not in VALID_SCOPES for part in parts):
        print(f"unsupported --scope: {scope}", file=sys.stderr)
        return 2, fix, rollback, apply, json_output, scope, strict, always_on
    return -1, fix, rollback, apply, json_output, scope, strict, always_on


def _write_all(fd: int, data: bytes) -> None:
    """Write every byte to ``fd``, looping over partial ``os.write`` results.

    ``os.write`` is permitted to consume fewer bytes than requested — notably on
    pipes, where the field failure was observed — so a single call can truncate
    the sole JSON document and break the strict ``json.load(stdout)`` contract.
    Loop until the whole buffer is written and fail loudly on a zero-progress
    write rather than emit a partial document.
    """

    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write while emitting the JSON report")
        view = view[written:]


def emit_json_report(doctor: Doctor) -> int:
    """Diagnose and write exactly one JSON document to stdout.

    stdout must stay strictly machine-parseable — a single JSON object with only
    optional surrounding whitespace — so a strict ``json.load`` consumer never
    fails on trailing bytes. A probe (or a helper it spawns, e.g. a Codex
    subprocess that reopens the inherited stdout descriptor) could otherwise
    trail non-JSON bytes after the report. To make the contract structural rather
    than best-effort, the real stdout file descriptor is redirected to stderr for
    the entire diagnosis and the JSON document is written to a preserved private
    copy of the original stdout, which is then closed. Any stray write — a stray
    ``print`` or a descriptor-inheriting subprocess — therefore lands on stderr,
    and nothing in this process can reach real stdout after the JSON document.
    """

    sys.stdout.flush()
    sys.stderr.flush()
    real_stdout_fd = os.dup(1)
    try:
        # Point fd 1 at stderr for the whole diagnosis so descriptor-inheriting
        # writers cannot reach the JSON stream; redirect_stdout catches Python
        # level prints too.
        os.dup2(2, 1)
        with contextlib.redirect_stdout(sys.stderr):
            doctor.diagnose()
            payload = doctor.json_report_text()
        _write_all(real_stdout_fd, (payload + "\n").encode("utf-8"))
    finally:
        os.close(real_stdout_fd)
    return doctor.report_exit_code()


def main(argv: list[str]) -> int:  # noqa: C901 -- #348 baseline hotspot
    parsed_rc, fix, rollback, apply, json_output, scope, strict, always_on = parse_args(argv)
    if parsed_rc >= 0:
        return parsed_rc
    repo = Path(os.environ.get("CCC_DOCTOR_REPO_DIR", Path(__file__).resolve().parents[1])).resolve()
    claude_dir = Path(os.environ.get("CCC_DOCTOR_CLAUDE_DIR", str(Path.home() / ".claude"))).resolve()
    doctor = Doctor(repo, claude_dir, scope)
    doctor.strict = strict

    # One-line always-on budget for node-status (#2384): only that check runs.
    if always_on and not fix and not rollback:
        doctor.check_always_on_budget()
        print(doctor.always_on_line)
        return doctor.report_exit_code()

    # Pure --json report: diagnose under a stdout guard so stdout stays a single
    # JSON document. --fix/--rollback intentionally emit human-readable stdout and
    # take precedence over --json, matching the prior behavior.
    if json_output and not fix and not rollback:
        return emit_json_report(doctor)

    doctor.diagnose()

    if rollback:
        print("# ccc doctor --rollback\n")
        archive = doctor.latest_rollback_backup()
        if not doctor.validate_settings_backup(archive):
            print("no rollback backup found; refusing automatic rollback.", file=sys.stderr)
            return 1
        assert archive is not None
        if apply:
            if not doctor.apply_settings_rollback(archive):
                print("rollback backup is invalid; refusing automatic rollback.", file=sys.stderr)
                return 1
            return 0
        print(f"dry-run: would restore settings.json from {archive}. Re-run with `--rollback --apply` to write after pre-rollback backup.")
        return 1

    if fix:
        print("# ccc doctor --fix\n")
        if doctor.counts["수동필요"] > 0:
            print("manual items present; refusing automatic repair.", file=sys.stderr)
            doctor.print_report()
            return 1
        settings_needed = doctor.scope_has("settings") and doctor.settings_needs_repair()
        rels = doctor.file_repair_list() if (doctor.scope_has("hooks") or doctor.scope_has("output-styles")) else []
        files_needed = bool(rels)
        if settings_needed or files_needed:
            if apply:
                if settings_needed and not doctor.apply_settings_repair():
                    return 1
                if files_needed and not doctor.apply_file_repairs():
                    return 1
                return 0
            if settings_needed:
                print("dry-run: would repair settings.json from canonical repo templates. Re-run with `--fix --apply` to write after backup.")
            if files_needed:
                print(f"dry-run: would reinstall scoped files from canonical repo templates: {','.join(rels)}. Re-run with `--fix --apply --scope={scope}` to write after backup.")
            return 1
        if (doctor.scope_has("hooks") or doctor.scope_has("output-styles")) and not apply:
            print("no scoped file repairs needed.")
        else:
            print("no repairs needed.")
        return 0

    doctor.print_report()
    return doctor.report_exit_code()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
