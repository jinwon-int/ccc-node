#!/usr/bin/env python3
"""Stage generated skills locally and publish private intake draft PRs centrally.

Every node may create an owner-only, content-addressed outbox envelope. Only an
explicitly configured central publisher may collect envelopes over SSH and open
draft PRs in a repository whose GitHub visibility is verified as PRIVATE. Raw
intake is never written to ccc-node, merged, approved, or installed by this tool.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import importlib.util
import itertools
import json
import os
from pathlib import Path
import random
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterator

import ccc_secure_fs as _secure_fs
import ccc_skill_frontmatter as _skill_frontmatter

# Reuse the install/patch gate, including for candidates written by older nodes.
# setup deploys the helper in the hook tree beside this installed publisher.
_TRIGGER_PATH = Path(__file__).resolve().parent / "skill-review" / "description_trigger.py"
if not _TRIGGER_PATH.is_file():
    _TRIGGER_PATH = Path(__file__).resolve().parents[1] / "claude/hooks/skill-review/description_trigger.py"
_TRIGGER_SPEC = importlib.util.spec_from_file_location("_promotion_description_trigger", _TRIGGER_PATH)
if _TRIGGER_SPEC is None or _TRIGGER_SPEC.loader is None:
    raise ImportError("skill_description_trigger_unavailable")
_description_trigger = importlib.util.module_from_spec(_TRIGGER_SPEC)
_TRIGGER_SPEC.loader.exec_module(_description_trigger)


# The one skill-name rule (#3137): lowercase kebab-case, at most 64 characters.
# Node identities reuse the same kebab grammar and keep their own, shorter caps.
_NAME_RE = _skill_frontmatter.SKILL_NAME_RE
# #1653: single provider vocabulary — the CCC_SKILL_PROMOTION_PROVIDERS set,
# the scanned provider roots, and the envelope validation must not drift apart
# (piri was accepted by the installer but rejected here at every layer).
# #1663: danso joins the same way — the #1685 collector already stages drafts
# with provenance.provider=danso, so rejecting the vocabulary here would
# strand them between the pending queue and the intake pipeline.
_PROVIDERS = ("claude", "codex", "piri", "danso")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SAFE_COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ALLOWED_SUPPORT_DIRS = {"references", "scripts", "templates"}
# The path rule revisers must follow, generated from the gate itself so the
# packet can never disagree with `_candidate_from_envelope` (ccc-node#1647: the
# a2a-nexus procedure once recommended `assets/`, and the publisher reads that
# procedure from a pinned checkout, so the code-side rule is what reaches them).
_SUPPORT_PATH_RULE = (
    "skillFiles paths must be SKILL.md or live under "
    + ", ".join(f"{name}/" for name in sorted(_ALLOWED_SUPPORT_DIRS))
    + " only; any other top-level directory (for example an assets directory) is "
    "rejected as envelope_path_invalid and the whole revision is discarded. Put output "
    "templates under templates/. This publisher-enforced rule overrides any other layout "
    "advice in workerProcedure."
)
_MAX_FILES = 16
_MAX_FILE_BYTES = 64 * 1024
_MAX_TOTAL_BYTES = 256 * 1024
_MAX_COMMAND_OUTPUT = 1024 * 1024
# #1477: ledger.jsonl is append-only and read whole on every collect; cap it
# like the ownership ledger (8 MiB) so an unbounded file cannot stall a run.
_MAX_LEDGER_BYTES = 8 * 1024 * 1024
# #1770: how many findings a verdict keeps, and therefore how many its PR
# comment renders. One constant for both on purpose — the comment used a
# smaller, separate literal (8), so every review with more findings than that
# silently lost the remainder to a broker record that does not outlive it.
_MAX_VERDICT_FINDINGS = 16
_MAX_CANDIDATES_PER_RUN = 64
# Upper bound of CCC_SKILL_PROMOTION_MAX_PRS_PER_RUN and of `export --limit`.
_MAX_PRS_PER_RUN_CEILING = 8
# #1647: cross-run collect rotation cursor. Owner-only JSON in the promotion
# state dir; written only by a locked, non-dry collect (dry-run never writes
# it, never acks). Missing state means "begin at the first source"; a present
# but unreadable or invalid cursor fails closed instead of silently resetting
# to the local-first order the cursor exists to break.
_COLLECT_CURSOR_FILENAME = "collect-cursor.json"
_COLLECT_CURSOR_SCHEMA = 1
_MAX_COLLECT_CURSOR_BYTES = 4096
_CREDENTIAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("gh-token", re.compile(r"(?:ghp|gho|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}", re.I)),
    ("api-key", re.compile(r"sk-[A-Za-z0-9_-]{20,}", re.I)),
    ("aws-key", re.compile(r"AKIA[A-Z0-9]{16}")),
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("bearer", re.compile(r"Bearer [A-Za-z0-9._~+/=-]{20,}", re.I)),
    ("redaction-marker", re.compile(r"\[REDACTED", re.I)),
    (
        "credential-assignment",
        re.compile(
            r"(?:password|passwd|secret|token|api[_-]?key|authorization)"
            r"\s*[=:]\s*[\"']?[A-Za-z0-9+/_-]{16,}",
            re.I,
        ),
    ),
    ("possible-token", re.compile(r"[A-Za-z0-9+/]{40,}")),
)
# #2371: `possible-token` allows `/`, so a long slash-joined URL path reads as
# a token. OOXML/XML namespace URIs (`http://schemas.openxmlformats.org/
# officeDocument/2006/relationships/officeDocument`) are public constants every
# docx/xlsx/pptx generator must carry, so they are masked before that one
# pattern runs. Only these public schema hosts are masked — never URLs in
# general (a webhook path can carry a real secret) — and only when every path
# segment is shorter than the token threshold, so a 40+ run hidden under one of
# these hosts is still caught.
_PUBLIC_NAMESPACE_URI_RE = re.compile(
    r"https?://(?:schemas\.openxmlformats\.org|schemas\.microsoft\.com|www\.w3\.org|purl\.org)"
    r"(?:/[A-Za-z0-9._~-]{1,39}(?![A-Za-z0-9._~+-]))+/?"
)
# #2399: the same false positive from scheme-less API paths (`gh api
# repos/OWNER/REPO/actions/runners/registration-token`, fleet-skills #413). A
# slash-joined run is masked only when it has two or more slashes, no `+`, and
# EVERY segment is shorter than the token threshold and reads as a word: a
# lowercase or Capitalised word (`repos`, `actions`, `Users`), an all-caps
# letters-only placeholder (`OWNER`, `ORG_ID` is already split by `_`), or a
# number. A random base64 secret mixes cases and digits inside a segment, so a
# run with any such segment stays whole and is still caught; one non-word
# segment keeps the entire run unmasked. Only scheme-less paths qualify: a
# `scheme://host/...` URL stays out of scope, as #2371 decided.
_SLASH_RUN_RE = re.compile(r"[A-Za-z0-9+/._~-]*/[A-Za-z0-9+/._~-]*")
_PATH_WORD_RE = re.compile(r"[A-Za-z][a-z0-9._~-]*|[A-Z][A-Z.~-]*|[0-9][0-9._~-]*")


def _mask_word_paths(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        run = match.group(0)
        if run.count("/") < 2 or "+" in run or run.startswith("//"):
            return run
        if match.start() > 0 and text[match.start() - 1] == ":":
            return run  # a URL (`scheme://host/...`): never masked, a webhook path can be a secret
        segments = [segment for segment in run.split("/") if segment]
        if segments and all(
            len(segment) < 40 and _PATH_WORD_RE.fullmatch(segment) for segment in segments
        ):
            return " " * len(run)
        return run

    return _SLASH_RUN_RE.sub(replace, text)


# #2694 (owner decision A): a long public documentation link reads as a token
# (fleet-skills#617 r2: `https://docs.docker.com/<5 word segments>/`, 40+ run,
# revision voided). #2371 keeps general URLs unmasked because a webhook path
# can carry a secret, so this masks ONLY a fixed allowlist of public docs
# hosts, and only when the host is exact (no userinfo, port or longer host),
# the URL has no query/fragment/percent-escape/`+`, and EVERY path segment is
# shorter than the token threshold and reads as a `_PATH_WORD_RE` word. One
# non-word segment keeps the whole URL. Any host outside the list stays
# unmasked. Keep `_PUBLIC_DOC_HOSTS` and `_PUBLIC_DOC_URL_RE` byte-identical to
# fleet-skills scripts/validate.py `PUBLIC_DOC_HOSTS` / `PUBLIC_DOC_URL_RE`.
_PUBLIC_DOC_HOSTS = (
    "caddyserver.com",
    "developers.cloudflare.com",
    "docs.docker.com",
    "docs.github.com",
    "docs.haproxy.org",
    "docs.python.org",
    "kubernetes.io",
    "man7.org",
    "nginx.org",
    "www.freedesktop.org",
    "www.gnu.org",
)
_PUBLIC_DOC_URL_RE = re.compile(
    r"https?://(?:" + "|".join(re.escape(host) for host in _PUBLIC_DOC_HOSTS) + r")"
    r"(?![A-Za-z0-9._~@:+-])(?:/[A-Za-z0-9._~+-]*)*"
)
_PUBLIC_DOC_URL_STOP = frozenset("?#@%:=&;")


def _mask_public_doc_urls(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        url = match.group(0)
        if "+" in url:
            return url
        if match.end() < len(text) and text[match.end()] in _PUBLIC_DOC_URL_STOP:
            return url  # query, fragment, userinfo, percent-escape or port-like tail: keep
        segments = [segment for segment in url.split("://", 1)[1].split("/")[1:] if segment]
        if all(len(segment) < 40 and _PATH_WORD_RE.fullmatch(segment) for segment in segments):
            return " " * len(url)
        return url

    return _PUBLIC_DOC_URL_RE.sub(replace, text)


def _token_haystack(text: str) -> str:
    """What the `possible-token` pattern scans: public namespace URIs (#2371),
    allowlisted public docs URLs (#2694) and word-only slash paths (#2399)
    blanked, same length so lines hold."""
    masked = _PUBLIC_NAMESPACE_URI_RE.sub(lambda m: " " * len(m.group(0)), text)
    return _mask_word_paths(_mask_public_doc_urls(masked))


_HOME_PATH_RE = re.compile(r"(?:^|[^A-Za-z0-9_])/(?:root|home|Users)/[^\s`'\"<>]+")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_CLAUDE_COUPLINGS = (
    re.compile(r"(?:^|[^A-Za-z0-9_-])claude\s+-p(?:\s|$)", re.M),
    re.compile(r"(?:^|[^A-Za-z0-9_])(?:~|\$HOME|\$\{HOME[^}]*\})?/?\.claude/"),
    re.compile(r"\bCLAUDE_[A-Z0-9_]+\b"),
    re.compile(r"\bclaude/(?:hooks|skills)/", re.I),
    re.compile(r"\bclaude\s+mcp\b", re.I),
    re.compile(r"\bAgent tool\b"),
    re.compile(r"\bPreToolUse\b"),
)
_CODEX_COUPLINGS = (
    re.compile(r"(?:^|[^A-Za-z0-9_-])codex\s+exec(?:\s|$)", re.M),
    re.compile(r"(?:^|[^A-Za-z0-9_])(?:~|\$HOME|\$\{HOME[^}]*\})?/?\.codex/"),
    re.compile(r"\bCODEX_[A-Z0-9_]+\b"),
)


class PromotionError(RuntimeError):
    """A redaction-safe, body-free promotion failure."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ConfigFile:
    """Where the publisher knobs came from (#2239), for `status`.

    Key names and counts only — never a value — so the block is safe to log.
    ``error`` is set when the file exists but was ignored (not a regular
    owner-only file we own, too large, not UTF-8); the sweep never fails on it.
    """

    path: str
    present: bool
    error: str | None = None
    applied_keys: tuple[str, ...] = ()
    overridden_keys: tuple[str, ...] = ()
    ignored_keys: int = 0
    malformed_lines: int = 0

    def summary(self) -> dict[str, object]:
        return {
            "path": self.path,
            "present": self.present,
            "error": self.error,
            "applied_keys": list(self.applied_keys),
            "overridden_keys": list(self.overridden_keys),
            "ignored_keys": self.ignored_keys,
            "malformed_lines": self.malformed_lines,
        }


@dataclass(frozen=True)
class Config:
    home: Path
    state_dir: Path
    promotion_state_dir: Path
    ownership_tool: Path
    repo: str
    remote: str
    base: str
    node: str
    providers: tuple[str, ...]
    provider_roots: dict[str, Path]
    max_prs: int
    enabled: bool
    publisher_enabled: bool
    collect_nodes: tuple[str, ...]
    dispatch_enabled: bool
    broker_url: str
    a2a_nexus_dir: Path
    dispatch_ci_wait_sec: int
    autorepair_enabled: bool
    require_usage: bool
    min_skill_uses: int
    revise_enabled: bool
    revise_round_limit: int
    revise_daily_cap: int
    collect_window: int
    review_llm_cmd: tuple[str, ...]
    autonomy: str
    # Optional secondary brokers (#2024). Each entry: {name, ssh_host,
    # broker_url, nexus_dir, secret_cmd} where secret_cmd is a REMOTE shell
    # command that prints that broker's edge secret — the value itself never
    # leaves the remote host. Empty tuple = single-broker behavior (default).
    remote_brokers: tuple[dict[str, str], ...] = ()
    revise_substitute_after_days: int = 0
    # Explicit operator inventory: these authors intentionally have no worker.
    # With B2 enabled, they can use its one-shot substitute without an outage wait.
    revise_non_worker_authors: tuple[str, ...] = ()
    # Default OFF. This is the pipeline's first write to an intake PR's
    # lifecycle rather than its contents, so it stays opt-in per publisher.
    promote_autoclose_enabled: bool = False
    # Default OFF. Close an older intake PR when a newer tree for the same
    # (node, name, provider) lineage has been published. Reject lineages stay
    # open (policies/REVIEW.md).
    supersede_autoclose_enabled: bool = False
    # Default OFF. collect() may run `promote` (draft approved/* PR).
    auto_promote_enabled: bool = False
    # Default OFF. collect() may mark-ready + squash-merge a mechanical
    # promote PR (no identity hits, CI green). Identity-hit batches stay draft.
    auto_merge_promote_enabled: bool = False
    # #2153: `identity=alias` collect entries. The identity is what an envelope's
    # `node` must match (#1067); the alias is what export/ack actually dial, and
    # so which remote account's outbox is read. Absent = dial the identity.
    collect_aliases: tuple[tuple[str, str], ...] = ()
    # #2153: an uncollected servable envelope older than this is reported as
    # `outbox.stale` so a collector reading the wrong account is not silent.
    outbox_stale_hours: int = 72
    # #2239: the optional publisher config file this Config was resolved with.
    config_file: ConfigFile | None = None
    # #2239 L3: policy-gated approval of mechanical promote PRs. "off"
    # (default) keeps the pre-L3 flow byte-identical; "dry-run" records what
    # would be approved; "true" approves through the relay helper.
    auto_approve_mode: str = "off"
    # #2435 S2: A2A arbitration of lineages the review loop cannot settle
    # (reject, round limit, drop recommendation, undeliverable revise, failed
    # review/revise). "off" (default) keeps the human-judgment flow; "dry-run"
    # records what would be arbitrated/closed; "true" dispatches and applies.
    arbitration_mode: str = "off"
    # #2463 G1 slice 1: effect-validation (replay) gate. "off" (default) is
    # today's behaviour; "dry-run" records a replay plan per approved candidate
    # and promotes unchanged; "true" is accepted but, until the worker intent
    # ships (slice 2), behaves like dry-run with `replay_worker_not_deployed`.
    replay_gate_mode: str = "off"
    approve_cmd: tuple[str, ...] = ()
    approve_cmd_present: bool = False
    approve_profile: str = "seoseo-ai"
    approve_ssh_target: str = ""
    # Owner push spool (bridge PushNotifier); None = post-hoc notify disabled.
    push_spool: Path | None = None
    # #2656: close an open intake PR whose `skills` check has been red this
    # many days (first `ci=failure` skip row); 0 turns the close sweep off.
    ci_red_close_days: int = 3
    # #2705 (owner decision A): a read-only a2a-nexus clone that follows main,
    # used ONLY for the review/revise worker-procedure docs. None (default)
    # reads them from `a2a_nexus_dir` exactly as before. The dispatcher script
    # always stays on `a2a_nexus_dir` (it must match the deployed broker).
    procedure_docs_dir: Path | None = None


@dataclass(frozen=True)
class SnapshotFile:
    relative: str
    content: bytes
    executable: bool


@dataclass(frozen=True)
class Candidate:
    node: str
    provider: str
    name: str
    skill_sha256: str
    tree_sha256: str
    source_dir: Path
    files: tuple[SnapshotFile, ...]
    description: str


def _parse_remote_brokers(raw: str) -> tuple[dict[str, str], ...]:
    """Parse the optional CCC_SKILL_PROMOTION_REMOTE_BROKERS registry (#2024).
    Each entry names one secondary broker reachable only from its own host:
    dispatch/poll commands run over SSH on that host and the edge secret is
    read remotely via secret_cmd, so the value never transits this node.
    Invalid or incomplete entries are dropped — mirroring is opt-in and
    fail-safe, never a reason to fail the single-broker path."""
    if not raw or not raw.strip():
        return ()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return ()
    if not isinstance(parsed, list):
        return ()
    brokers: list[dict[str, str]] = []
    seen: set[str] = set()
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        ssh_host = entry.get("ssh_host")
        broker_url = entry.get("broker_url")
        nexus_dir = entry.get("nexus_dir")
        secret_cmd = entry.get("secret_cmd")
        if not all(isinstance(value, str) and value.strip() for value in (name, ssh_host, broker_url, nexus_dir, secret_cmd)):
            continue
        if not re.match(r"^https?://", broker_url):
            continue
        clean_name = name.strip()
        if clean_name in seen or clean_name == "primary":
            continue
        seen.add(clean_name)
        brokers.append(
            {
                "name": clean_name,
                "ssh_host": ssh_host.strip(),
                "broker_url": broker_url.strip().rstrip("/"),
                "nexus_dir": nexus_dir.strip(),
                "secret_cmd": secret_cmd.strip(),
            }
        )
    return tuple(brokers)


_utc_now = _secure_fs.utc_now_iso
_json_line = _secure_fs.json_line


def _parse_non_worker_authors(raw: str) -> tuple[str, ...]:
    authors = tuple(dict.fromkeys(part.strip() for part in raw.split(",") if part.strip()))
    if len(authors) > 32 or any(not _NAME_RE.fullmatch(node) or len(node) > 32 for node in authors):
        raise PromotionError("revise_non_worker_authors_invalid")
    return authors


def _safe_node(raw: str) -> str:
    """Sanitize a fleet node identity, or return "" when there is none.

    Returning "" rather than a placeholder is deliberate (#1067). The node name
    is a fleet identity that the collecting publisher matches against the SSH
    alias it dialled, not a machine hostname: guessing one produces envelopes
    that stage cleanly and are then rejected as `remote_node_mismatch`, with the
    failure visible only on the publisher. Callers must refuse to stage instead.
    """
    value = re.sub(r"[^a-z0-9-]+", "-", raw.lower()).strip("-")
    return re.sub(r"-+", "-", value)[:32].rstrip("-")


def _parse_collect_entries(
    entries: tuple[str, ...] | list[str],
) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    """Split collect entries into identities and dial-alias overrides (#2153).

    `identity` dials `identity` (the pre-#2153 form). `identity=alias` still
    requires the envelope's node to equal `identity`, but export/ack dial
    `alias` — e.g. a lane owned by an account other than the one the identity
    alias logs in as. Both halves use the node-name grammar (no colon, so the
    `remote:local` source label cannot collide). One identity may not name two
    different aliases; a repeated identical entry is de-duplicated as before.
    """
    identities: list[str] = []
    aliases: dict[str, str] = {}
    for entry in entries:
        identity, separator, alias = (part.strip() for part in entry.partition("="))
        if not _NAME_RE.fullmatch(identity) or len(identity) > 32:
            raise PromotionError("collector_nodes_invalid")
        if separator and (not _NAME_RE.fullmatch(alias) or len(alias) > 64):
            raise PromotionError("collector_nodes_invalid")
        dial = alias if separator else identity
        if identity in aliases and aliases[identity] != dial:
            raise PromotionError("collector_nodes_invalid")
        if identity not in aliases:
            identities.append(identity)
        aliases[identity] = dial
    if len(identities) > 32:
        raise PromotionError("collector_nodes_invalid")
    overrides = tuple((node, dial) for node, dial in aliases.items() if dial != node)
    return tuple(identities), overrides


def _collect_dial(config: Config, node: str) -> str:
    """The SSH alias export/ack dial for a collect identity (#2153)."""
    # getattr: test doubles (SimpleNamespace configs) predate this field.
    return dict(getattr(config, "collect_aliases", ())).get(node, node)


def _read_flag_value(path: Path, *, trust_root: Path | None = None) -> str | None:
    """The lower-cased content of an owner-only 0600 flag file, or None when it
    is absent, unsafe or unreadable (the caller's fail-safe default)."""
    try:
        metadata = path.lstat()
        if (
            not _path_components_safe(path, final_kind="file", trust_root=trust_root)
            or
            not stat.S_ISREG(metadata.st_mode)
            or stat.S_ISLNK(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_nlink != 1
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_size > 32
        ):
            return None
        return path.read_text(encoding="utf-8").strip().lower()
    except (OSError, UnicodeDecodeError):
        return None


def _read_enabled_file(path: Path, *, trust_root: Path | None = None) -> bool:
    return _read_flag_value(path, trust_root=trust_root) == "true"


# #2239 L3: auto-approval of mechanical promote PRs.
_AUTO_APPROVE_TRUE = frozenset({"1", "true", "yes"})
_AUTO_APPROVE_DRY = frozenset({"dry-run", "dryrun"})
_AUTO_APPROVE_OFF = frozenset({"", "0", "false", "no", "off"})
# Profiles approve-via-relay.sh accepts; the profile name is also the GitHub
# login that must be the requested reviewer.
_APPROVE_PROFILES = frozenset({"seoseo-ai", "jinon86"})
_APPROVE_SSH_TARGET_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,128}$")
_APPROVE_SCRIPT_REL = ("skills", "gh-pr-flow", "scripts", "approve-via-relay.sh")


def _replay_gate_mode(raw: str | None, state_file: Path, *, trust_root: Path | None = None) -> str:
    """off | dry-run | true for #2463 slice 1, read exactly like the L3 switch."""
    try:
        return _auto_approve_mode(raw, state_file, trust_root=trust_root)
    except PromotionError:
        raise PromotionError("replay_gate_invalid") from None


def _arbitration_mode(raw: str | None, state_file: Path, *, trust_root: Path | None = None) -> str:
    """off | dry-run | true for #2435 S2, read exactly like the L3 switch."""
    try:
        return _auto_approve_mode(raw, state_file, trust_root=trust_root)
    except PromotionError:
        raise PromotionError("arbitration_invalid") from None


def _auto_approve_mode(raw: str | None, state_file: Path, *, trust_root: Path | None = None) -> str:
    """off | dry-run | true. The env value must be valid (a typo fails the run
    like every other tri-state knob); the owner flag file fails safe to off."""
    if raw is None:
        value = _read_flag_value(state_file, trust_root=trust_root)
        if value in _AUTO_APPROVE_TRUE:
            return "true"
        return "dry-run" if value in _AUTO_APPROVE_DRY else "off"
    value = raw.strip().lower()
    if value in _AUTO_APPROVE_TRUE:
        return "true"
    if value in _AUTO_APPROVE_DRY:
        return "dry-run"
    if value in _AUTO_APPROVE_OFF:
        return "off"
    raise PromotionError("auto_approve_invalid")


def _approve_cmd(env: dict[str, str], home: Path) -> tuple[tuple[str, ...], bool]:
    """(argv prefix, present) for the relay approval helper.

    Default: the managed Codex skill copy (`$CODEX_HOME/skills/gh-pr-flow`,
    what setup.sh installs), then this checkout's `codex/` tree, then the same
    checkout roots gh-pr-flow's RELAY_FLOW_DIR probes. Unresolvable -> ((),
    False) and the sweep reports `approve_cmd_missing` instead of approving.
    """
    raw = env.get("CCC_SKILL_PROMOTION_APPROVE_CMD")
    if raw is None:
        roots = (
            Path(env.get("CODEX_HOME") or home / ".codex"),
            Path(__file__).resolve().parent.parent / "codex",
            # No absolute checkout root here: setup.sh rewrites canonical
            # install paths inside installed hooks, so a literal one would make
            # the installed promoter differ from the repo copy. A publisher
            # whose helper lives elsewhere sets CCC_SKILL_PROMOTION_APPROVE_CMD.
            home / "ccc-node" / "codex",
        )
        for root in roots:
            script = root.joinpath(*_APPROVE_SCRIPT_REL)
            if script.is_file():
                return ("bash", str(script)), True
        return (), False
    try:
        tokens = shlex.split(raw)
    except ValueError:
        raise PromotionError("approve_cmd_invalid") from None
    if not tokens or len(tokens) > 8 or any(not token.strip() or len(token) > 512 for token in tokens):
        raise PromotionError("approve_cmd_invalid")
    if tokens[0].endswith(".sh"):
        tokens = ["bash", *tokens]
    target = tokens[1] if tokens[0] in {"bash", "sh"} and len(tokens) > 1 else tokens[0]
    present = Path(target).is_file() if "/" in target else bool(shutil.which(target))
    return tuple(tokens), present


def _push_spool(env: dict[str, str], state_dir: Path) -> Path | None:
    """Same opt-out and path as the autosave sweep's owner notification."""
    if env.get("CCC_SKILL_AUTOSAVE_NOTIFY", "1") == "0":
        return None
    return Path(env.get("CCC_PUSH_SPOOL") or state_dir / "telegram-spool").absolute()


def _tri_state_enabled(
    raw: str | None,
    state_file: Path,
    *,
    trust_root: Path | None = None,
    error_code: str,
) -> bool:
    if raw is None:
        return _read_enabled_file(state_file, trust_root=trust_root)
    if raw.lower() in {"1", "true", "yes"}:
        return True
    if raw.lower() in {"0", "false", "no"}:
        return False
    raise PromotionError(error_code)


def _private_lines(path: Path, *, max_bytes: int = 4096, trust_root: Path | None = None) -> tuple[str, ...]:
    try:
        metadata = path.lstat()
        if (
            not _path_components_safe(path, final_kind="file", trust_root=trust_root)
            or not stat.S_ISREG(metadata.st_mode)
            or stat.S_ISLNK(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_nlink != 1
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_size > max_bytes
        ):
            raise PromotionError("collector_config_unsafe")
        return tuple(
            line.strip() for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )
    except FileNotFoundError:
        return ()
    except (OSError, UnicodeDecodeError):
        raise PromotionError("collector_config_unsafe") from None


def _autonomy_state(env: dict[str, str], state_dir: Path, *, trust_root: Path | None = None) -> str:
    value = env.get("CCC_AUTONOMY", "")
    if value in {"kill", "killed", "off", "OFF"}:
        return "kill"
    if value in {"dry-run", "dryrun", "dry", "DRY"}:
        return "dry-run"
    for name, state in (("autonomy.kill", "kill"), ("autonomy.dry-run", "dry-run")):
        path = state_dir / name
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return "kill"
        if (
            not _path_components_safe(path, final_kind="file", trust_root=trust_root)
            or
            not stat.S_ISREG(metadata.st_mode)
            or stat.S_ISLNK(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_nlink != 1
            or stat.S_IMODE(metadata.st_mode) & 0o022
        ):
            return "kill"
        return state
    return "active"


def _danso_root(env: dict[str, str]) -> Path | None:
    """#1663: the danso install root, or None when this node has none.

    The #1659/#1662 contract, same chain as the skill-candidate inventory:
    explicit CCC_SKILL_PROMOTION_DANSO_SKILLS_DIR wins, then DANSO_SKILLS_DIR,
    then the bridge-fixed danso HOME. Unlike piri, whose default always
    resolves under $HOME, a bridge state dir cannot be guessed from the
    environment — so an unresolved chain yields None rather than inventing a
    root on a node that does not consume danso.
    """
    raw = env.get("CCC_SKILL_PROMOTION_DANSO_SKILLS_DIR") or env.get("DANSO_SKILLS_DIR")
    if not raw:
        danso_state = env.get("CCC_DANSO_STATE_DIR", "")
        if danso_state:
            raw = f"{danso_state}/home/.pi/agent/skills"
    return Path(raw).absolute() if raw else None


# #2239: optional publisher config file. The knobs above used to live only in
# the process environment, so a cron line and an interactive `status` could
# resolve different values and nothing showed which. The file is read on every
# `_config`, keys are applied with setdefault semantics (process env wins), and
# only `CCC_SKILL_PROMOTION_*` keys are accepted — anything else (an edge secret
# in the wrong file, HOME, PATH) is counted and dropped, never applied. A file
# that is not a regular owner-only file we own is ignored and reported in
# `status.config_file`; it never fails the sweep.
_CONFIG_FILE_DEFAULT_REL = (".config", "ccc-node", "skill-promotion.env")
_CONFIG_FILE_MAX_BYTES = 16384
_CONFIG_FILE_KEY_PREFIX = "CCC_SKILL_PROMOTION_"
_CONFIG_FILE_PATH_KEY = "CCC_SKILL_PROMOTION_ENV_FILE"
_CONFIG_FILE_LINE_RE = re.compile(r"^(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*=(.*)$")


def _config_file_path(env: dict[str, str], home: Path) -> Path:
    raw = env.get(_CONFIG_FILE_PATH_KEY)
    return Path(raw).absolute() if raw else home.joinpath(*_CONFIG_FILE_DEFAULT_REL)


def _config_file_value(raw: str) -> str:
    """One `KEY=value` right-hand side: simple surrounding quotes are stripped;
    an unquoted value ends at a ` # comment`, as it would for `. file`."""
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return re.split(r"[ \t]+#", value, maxsplit=1)[0].rstrip()


def _apply_config_file(env: dict[str, str], home: Path) -> ConfigFile:
    path = _config_file_path(env, home)
    try:
        payload, _ = _secure_fs.read_owner_only_bytes(
            path, max_bytes=_CONFIG_FILE_MAX_BYTES, owner_id=os.geteuid(), unsafe_mode_mask=0o077
        )
        text = payload.decode("utf-8")
    except FileNotFoundError:
        return ConfigFile(path=str(path), present=False)
    except _secure_fs.SecureFsError as error:
        return ConfigFile(path=str(path), present=True, error=f"config_file_{error.reason}")
    except OSError:
        return ConfigFile(path=str(path), present=True, error="config_file_unreadable")
    except UnicodeDecodeError:
        return ConfigFile(path=str(path), present=True, error="config_file_not_utf8")
    applied: list[str] = []
    overridden: list[str] = []
    ignored = malformed = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _CONFIG_FILE_LINE_RE.match(line)
        if match is None:
            malformed += 1
            continue
        key = match.group(1)
        if not key.startswith(_CONFIG_FILE_KEY_PREFIX) or key == _CONFIG_FILE_PATH_KEY:
            ignored += 1
            continue
        if key in applied:  # repeated in the file: the later line wins, like `. file`
            env[key] = _config_file_value(match.group(2))
        elif key in env:  # process env wins over the file
            if key not in overridden:
                overridden.append(key)
        else:
            env[key] = _config_file_value(match.group(2))
            applied.append(key)
    return ConfigFile(
        path=str(path),
        present=True,
        applied_keys=tuple(applied),
        overridden_keys=tuple(overridden),
        ignored_keys=ignored,
        malformed_lines=malformed,
    )


def _require_usage_enabled(raw: str | None) -> bool:
    """`CCC_SKILL_PROMOTION_REQUIRE_USAGE` (#2239 L1): unset → on; an unknown
    value fails closed as `require_usage_invalid` rather than silently
    disabling the usage gate."""
    if raw is None:
        return True
    lowered = raw.lower()
    if lowered in {"1", "true", "yes"}:
        return True
    if lowered in {"0", "false", "no"}:
        return False
    raise PromotionError("require_usage_invalid")


def _config(environment: dict[str, str] | None = None) -> Config:
    env = dict(os.environ if environment is None else environment)
    home = (Path(env["HOME"]) if env.get("HOME") else Path.home()).absolute()
    config_file = _apply_config_file(env, home)
    claude_dir = Path(env.get("CCC_CLAUDE_DIR", home / ".claude")).absolute()
    state_dir = Path(env.get("CCC_STATE_DIR", claude_dir / "state")).absolute()
    promotion_state_dir = Path(
        env.get("CCC_SKILL_PROMOTION_STATE_DIR", state_dir / "skill-promotion")
    ).absolute()
    repo = env.get("CCC_SKILL_PROMOTION_REPO", "jinwon-int/fleet-skills")
    if not _REPO_RE.fullmatch(repo):
        raise PromotionError("repo_invalid")
    base = env.get("CCC_SKILL_PROMOTION_BASE", "main")
    if not _SAFE_COMPONENT_RE.fullmatch(base):
        raise PromotionError("base_invalid")
    providers_raw = env.get("CCC_SKILL_PROMOTION_PROVIDERS", "claude,codex")
    providers = tuple(dict.fromkeys(part.strip() for part in providers_raw.split(",") if part.strip()))
    if not providers or any(provider not in _PROVIDERS for provider in providers):
        raise PromotionError("providers_invalid")
    enabled_raw = env.get("CCC_SKILL_PROMOTION_ENABLED")
    if enabled_raw is None:
        enabled = _read_enabled_file(state_dir / "skill-promotion.enabled", trust_root=home)
    elif enabled_raw.lower() in {"1", "true", "yes"}:
        enabled = True
    elif enabled_raw.lower() in {"0", "false", "no"}:
        enabled = False
    else:
        raise PromotionError("enabled_invalid")
    publisher_raw = env.get("CCC_SKILL_PROMOTION_PUBLISHER")
    if publisher_raw is None:
        publisher_enabled = _read_enabled_file(state_dir / "skill-promotion.publisher", trust_root=home)
    elif publisher_raw.lower() in {"1", "true", "yes"}:
        publisher_enabled = True
    elif publisher_raw.lower() in {"0", "false", "no"}:
        publisher_enabled = False
    else:
        raise PromotionError("publisher_invalid")
    dispatch_enabled = _tri_state_enabled(
        env.get("CCC_SKILL_PROMOTION_DISPATCH"),
        state_dir / "skill-promotion.dispatch",
        trust_root=home,
        error_code="dispatch_invalid",
    )
    autorepair_enabled = _tri_state_enabled(
        env.get("CCC_SKILL_PROMOTION_AUTOREPAIR"),
        state_dir / "skill-promotion.autorepair",
        trust_root=home,
        error_code="autorepair_invalid",
    )
    # #2239 L1 follow-up (owner decision 2026-10-22): a draft must prove value
    # on its origin node before it leaves for the fleet. Default ON — unlike
    # the other tri-state flags there is no state-file switch, only the env
    # knob, so a fixture or an owner can turn the gate off explicitly.
    require_usage = _require_usage_enabled(env.get("CCC_SKILL_PROMOTION_REQUIRE_USAGE"))
    revise_enabled = _tri_state_enabled(
        env.get("CCC_SKILL_PROMOTION_REVISE"),
        state_dir / "skill-promotion.revise",
        trust_root=home,
        error_code="revise_invalid",
    )
    promote_autoclose_enabled = _tri_state_enabled(
        env.get("CCC_SKILL_PROMOTION_AUTOCLOSE"),
        state_dir / "skill-promotion.autoclose",
        trust_root=home,
        error_code="autoclose_invalid",
    )
    supersede_autoclose_enabled = _tri_state_enabled(
        env.get("CCC_SKILL_PROMOTION_SUPERSEDE_AUTOCLOSE"),
        state_dir / "skill-promotion.supersede-autoclose",
        trust_root=home,
        error_code="supersede_autoclose_invalid",
    )
    auto_promote_enabled = _tri_state_enabled(
        env.get("CCC_SKILL_PROMOTION_AUTO_PROMOTE"),
        state_dir / "skill-promotion.auto-promote",
        trust_root=home,
        error_code="auto_promote_invalid",
    )
    auto_merge_promote_enabled = _tri_state_enabled(
        env.get("CCC_SKILL_PROMOTION_AUTO_MERGE"),
        state_dir / "skill-promotion.auto-merge",
        trust_root=home,
        error_code="auto_merge_invalid",
    )
    auto_approve_mode = _auto_approve_mode(
        env.get("CCC_SKILL_PROMOTION_AUTO_APPROVE"),
        state_dir / "skill-promotion.auto-approve",
        trust_root=home,
    )
    arbitration_mode = _arbitration_mode(
        env.get("CCC_SKILL_PROMOTION_ARBITRATION"),
        state_dir / "skill-promotion.arbitration",
        trust_root=home,
    )
    replay_gate_mode = _replay_gate_mode(
        env.get("CCC_SKILL_PROMOTION_REPLAY_GATE"),
        state_dir / "skill-promotion.replay-gate",
        trust_root=home,
    )
    approve_cmd, approve_cmd_present = _approve_cmd(env, home)
    approve_profile = env.get("CCC_SKILL_PROMOTION_APPROVE_PROFILE", "seoseo-ai").strip()
    if approve_profile not in _APPROVE_PROFILES:
        raise PromotionError("approve_profile_invalid")
    raw_llm_cmd = env.get("CCC_SKILL_REVIEW_LLM_CMD")
    if raw_llm_cmd is None:
        review_llm_cmd: tuple[str, ...] = ("claude", "-p", "--disallowed-tools", "*")
    else:
        tokens = shlex.split(raw_llm_cmd)
        if (
            not tokens
            or len(tokens) > 8
            or any(not token.strip() or len(token) > 256 for token in tokens)
        ):
            raise PromotionError("review_llm_cmd_invalid")
        review_llm_cmd = tuple(tokens)
    collect_raw = env.get("CCC_SKILL_PROMOTION_COLLECT_NODES")
    collect_entries = (
        tuple(part.strip() for part in collect_raw.split(",") if part.strip())
        if collect_raw is not None
        else _private_lines(state_dir / "skill-promotion.collect-nodes", trust_root=home)
    )
    collect_nodes, collect_aliases = _parse_collect_entries(collect_entries)
    tool_default = claude_dir / "hooks" / "skill-review" / "ownership.py"
    provider_roots: dict[str, Path] = {
        "claude": Path(
            env.get("CCC_SKILL_PROMOTION_CLAUDE_SKILLS_DIR", claude_dir / "skills")
        ).absolute(),
        "codex": Path(
            env.get(
                "CCC_SKILL_PROMOTION_CODEX_SKILLS_DIR",
                Path(env.get("CODEX_HOME", home / ".codex")) / "skills",
            )
        ).absolute(),
        # Same path rule as provider.sh / ownership.py / sync (#1653):
        # $PIRI_CODING_AGENT_DIR (default ~/.piri/agent) + /skills.
        "piri": Path(
            env.get(
                "CCC_SKILL_PROMOTION_PIRI_SKILLS_DIR",
                Path(env.get("PIRI_CODING_AGENT_DIR", home / ".piri" / "agent")) / "skills",
            )
        ).absolute(),
    }
    # #1663: danso rides along only when its install root resolves from the
    # environment (see _danso_root); a provider selected without a resolvable
    # root is a config error, not an empty scan — fail before any command runs
    # instead of KeyError-ing mid-discovery.
    danso_root = _danso_root(env)
    if danso_root is not None:
        provider_roots["danso"] = danso_root
    if any(provider not in provider_roots for provider in providers):
        raise PromotionError("provider_root_unresolved")
    return Config(
        home=home,
        state_dir=state_dir,
        promotion_state_dir=promotion_state_dir,
        ownership_tool=Path(env.get("CCC_SKILL_PROMOTION_OWNERSHIP_TOOL", tool_default)).absolute(),
        repo=repo,
        remote=env.get("CCC_SKILL_PROMOTION_REMOTE", f"https://github.com/{repo}.git"),
        base=base,
        node=_safe_node(env.get("CCC_NODE") or env.get("HOSTNAME") or ""),
        providers=providers,
        provider_roots=provider_roots,
        max_prs=_secure_fs.bounded_int_env(
            env, "CCC_SKILL_PROMOTION_MAX_PRS_PER_RUN", 1, 1, _MAX_PRS_PER_RUN_CEILING
        ),
        enabled=enabled,
        publisher_enabled=publisher_enabled,
        collect_nodes=collect_nodes,
        collect_aliases=collect_aliases,
        outbox_stale_hours=_secure_fs.bounded_int_env(env, "CCC_SKILL_PROMOTION_OUTBOX_STALE_HOURS", 72, 1, 720),
        dispatch_enabled=dispatch_enabled,
        broker_url=env.get("CCC_SKILL_PROMOTION_BROKER_URL", "http://127.0.0.1:8787").rstrip("/"),
        a2a_nexus_dir=Path(
            env.get("CCC_SKILL_PROMOTION_A2A_NEXUS_DIR", str(home / "work" / "a2a" / "a2a-nexus"))
        ).absolute(),
        dispatch_ci_wait_sec=_secure_fs.bounded_int_env(env, "CCC_SKILL_PROMOTION_DISPATCH_CI_WAIT_SEC", 600, 60, 3600),
        ci_red_close_days=_secure_fs.bounded_int_env(env, "CCC_SKILL_PROMOTION_CI_RED_CLOSE_DAYS", 3, 0, 90),
        procedure_docs_dir=(
            Path(env["CCC_SKILL_PROMOTION_PROCEDURE_DOCS_DIR"]).absolute()
            if env.get("CCC_SKILL_PROMOTION_PROCEDURE_DOCS_DIR", "").strip() else None
        ),
        autorepair_enabled=autorepair_enabled,
        require_usage=require_usage,
        min_skill_uses=_secure_fs.bounded_int_env(env, "CCC_SKILL_PROMOTION_MIN_SKILL_USES", 1, 0, 100),
        revise_enabled=revise_enabled,
        revise_round_limit=_secure_fs.bounded_int_env(env, "CCC_SKILL_PROMOTION_REVISE_ROUNDS", 2, 1, 2),
        revise_substitute_after_days=_secure_fs.bounded_int_env(env, "CCC_SKILL_PROMOTION_REVISE_SUBSTITUTE_DAYS", 0, 0, 30),
        revise_non_worker_authors=_parse_non_worker_authors(env.get("CCC_SKILL_PROMOTION_REVISE_NON_WORKER_AUTHORS", "")),
        promote_autoclose_enabled=promote_autoclose_enabled,
        supersede_autoclose_enabled=supersede_autoclose_enabled,
        auto_promote_enabled=auto_promote_enabled,
        auto_merge_promote_enabled=auto_merge_promote_enabled,
        revise_daily_cap=_secure_fs.bounded_int_env(env, "CCC_SKILL_PROMOTION_REVISE_DAILY_CAP", 3, 1, 8),
        # #1394: verdict/revise-result collect window. The old fixed cap of 8
        # polled newest-first (LIFO), so any backlog beyond 8 starved the oldest
        # dispatches forever under a daily cron. FIFO over a larger, bounded
        # window (default 32, env-tunable 1..128) drains backlogs instead.
        collect_window=_secure_fs.bounded_int_env(env, "CCC_SKILL_PROMOTION_COLLECT_WINDOW", 32, 1, 128),
        review_llm_cmd=review_llm_cmd,
        autonomy=_autonomy_state(env, state_dir, trust_root=home),
        remote_brokers=_parse_remote_brokers(env.get("CCC_SKILL_PROMOTION_REMOTE_BROKERS", "")),
        config_file=config_file,
        auto_approve_mode=auto_approve_mode,
        arbitration_mode=arbitration_mode,
        replay_gate_mode=replay_gate_mode,
        approve_cmd=approve_cmd,
        approve_cmd_present=approve_cmd_present,
        approve_profile=approve_profile,
        approve_ssh_target=env.get("CCC_SKILL_PROMOTION_APPROVE_SSH_TARGET", "").strip(),
        push_spool=_push_spool(env, state_dir),
    )


def _private_state_dir(path: Path, *, trust_root: Path | None = None) -> None:
    # Android's system-owned /data ancestors need not be owned by the app UID.
    # Reuse the existing validated HOME anchor; everything below it stays checked.
    anchored = _anchored_walk(path.absolute(), trust_root) if trust_root is not None else None
    if anchored is not None and ".." in anchored[1]:
        anchored = None
    current, components = anchored if anchored is not None else (Path(path.anchor), path.parts[1:])
    if not components and stat.S_IMODE(current.lstat().st_mode) & 0o077:
        raise PromotionError("state_path_unsafe")
    for component in components:
        current /= component
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            current.mkdir(mode=0o700)
            metadata = current.lstat()
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise PromotionError("state_path_unsafe")
        mode = stat.S_IMODE(metadata.st_mode)
        writable_ancestor = bool(mode & 0o022)
        trusted_sticky_ancestor = metadata.st_uid == 0 and bool(mode & stat.S_ISVTX)
        is_final = current == path
        if metadata.st_uid not in {0, os.geteuid()} or (
            writable_ancestor and not trusted_sticky_ancestor
        ) or (is_final and mode & 0o077):
            raise PromotionError("state_path_unsafe")


@contextlib.contextmanager
def _promotion_lock(config: Config, *, wait_sec: int | None = None) -> Iterator[bool]:
    """Hold `promotion.lock` (owner-only, `flock LOCK_EX|LOCK_NB`) for the
    duration of one state-mutating command. Yields True when acquired and
    False on contention, in which case the caller reports `status: "locked"`
    and touches nothing.

    #2232: ``wait_sec`` polls for up to that many seconds instead of trying
    once. Interactive and frequent callers keep the single try; the nightly
    autosave passes a bounded wait so a short overlap with another lock
    holder no longer drops the whole cycle.

    #1477: `run` always held this lock but `collect` did not, so an overlapping
    cron/manual collect snapshotted the same pending ledger rows, then both
    blocked in `_wait_for_skills_check` (up to DISPATCH_CI_WAIT_SEC) and each
    posted the same PR comment / revise dispatch. Every command that appends
    to the ledger or the drop-report state now shares this one lock; read-only
    previews (`collect --dry-run`) deliberately do not take it.
    """
    _private_state_dir(config.promotion_state_dir, trust_root=config.home)
    lock_path = config.promotion_state_dir / "promotion.lock"
    timeout = float(wait_sec) if wait_sec else None
    try:
        with _secure_fs.flock_guard(
            lock_path, owner_id=os.geteuid(), exact_mode=0o600, timeout=timeout
        ) as acquired:
            yield acquired
    except _secure_fs.SecureFsError:
        raise PromotionError("lock_unsafe") from None


def _component_safe(metadata: os.stat_result) -> bool:
    """One path component: owned by root or us, and not group/other writable.

    The sticky exception covers root-owned shared dirs like /tmp, where the
    sticky bit is what actually prevents a co-tenant from replacing our entry.
    """
    mode = stat.S_IMODE(metadata.st_mode)
    writable = bool(mode & 0o022)
    trusted_sticky = metadata.st_uid == 0 and bool(mode & stat.S_ISVTX)
    return metadata.st_uid in {0, os.geteuid()} and not (writable and not trusted_sticky)


def _anchored_walk(absolute: Path, trust_root: Path) -> tuple[Path, tuple[str, ...]] | None:
    """(start, components) to walk from ``trust_root``, or None to walk from /.

    None means "this anchor does not apply" — the path is not inside the root,
    or the root itself is a symlink, not a directory, or fails the component
    rules. Callers then fall back to the unanchored walk, so a bad or
    inapplicable root can only ever be stricter, never weaker.
    """
    start = trust_root.absolute()
    try:
        components = absolute.relative_to(start).parts
        root_metadata = start.lstat()
    except (ValueError, OSError):
        return None
    if stat.S_ISLNK(root_metadata.st_mode) or not stat.S_ISDIR(root_metadata.st_mode):
        return None
    if not _component_safe(root_metadata):
        return None
    return start, components


def _path_components_safe(
    path: Path, *, final_kind: str, trust_root: Path | None = None
) -> bool:
    """Refuse a path that any untrusted directory on the way to it could swap.

    With no ``trust_root`` every component from the filesystem root is checked.
    That is correct on a normal Linux node and stays the default.

    ``trust_root`` anchors the walk instead: the root itself is checked with the
    same rules, then only the components BELOW it (#1069). Android/Termux needs
    this — ``/data`` and ``/data/data`` are ``771 system(1000)``, platform-owned
    and unchangeable, so a walk from ``/`` rejects every correctly-provisioned
    Termux path. daegyo and gongyung could not even read their own enabled flag:
    ``_read_enabled_file`` runs the same check, so the node reported
    ``enabled:false`` with nothing anywhere saying why, and 20 intake candidates
    were structurally excluded.

    Anchoring is sound there because ``/data/data/<pkg>`` IS the OS-enforced
    per-app uid boundary: components above it are not a hole another app can
    reach through, so examining them adds no protection. It is only sound for a
    root the operator controls — pass the harness home, never a caller-supplied
    or world-writable directory.

    The anchor only ever RELAXES, and only for paths inside a root that itself
    passed the same checks. A path outside the root, or a root that fails them,
    falls back to the full walk from ``/`` — i.e. exactly today's behaviour.
    That matters because ``CCC_STATE_DIR`` may legitimately point outside
    ``$HOME``; refusing those would silently break a valid configuration, which
    is the same failure this fix exists to remove.
    """
    absolute = path.absolute()
    try:
        start = Path(absolute.anchor)
        components = absolute.parts[1:]
        if trust_root is not None:
            anchored = _anchored_walk(absolute, trust_root)
            if anchored is not None:
                start, components = anchored
                if not components:
                    return final_kind == "dir"
        current = start
        for index, component in enumerate(components, start=1):
            current /= component
            metadata = current.lstat()
            if stat.S_ISLNK(metadata.st_mode):
                return False
            is_final = index == len(components)
            if is_final and final_kind == "file":
                if not stat.S_ISREG(metadata.st_mode):
                    return False
            elif not stat.S_ISDIR(metadata.st_mode):
                return False
            if not _component_safe(metadata):
                return False
        return True
    except OSError:
        return False


def _safe_tool(path: Path, *, trust_root: Path | None = None) -> bool:
    # A lexical HOME prefix must not anchor a traversal outside that HOME.
    # Keep such operator-supplied paths on the full ancestor validation path.
    if ".." in path.parts:
        trust_root = None
    try:
        metadata = path.lstat()
        return (
            _path_components_safe(path, final_kind="file", trust_root=trust_root)
            and
            stat.S_ISREG(metadata.st_mode)
            and not stat.S_ISLNK(metadata.st_mode)
            and metadata.st_uid in {0, os.geteuid()}
            and not stat.S_IMODE(metadata.st_mode) & 0o022
        )
    except OSError:
        return False


# #1903: every git call runs with auto-maintenance and auto-gc off. The
# publish/promote paths commit inside a throwaway `TemporaryDirectory` clone,
# and a commit or fetch ends by spawning a DETACHED `git maintenance run
# --auto` (older git: `git gc --auto`). That child kept writing under
# `.git/objects` while the context manager was deleting the clone, so cleanup
# intermittently raised ENOTEMPTY -> `internal_error` after the branch was
# pushed but before the PR/ledger row existed. A short-lived clone never needs
# maintenance; the persistent remote is maintained by its own host.
_GIT_NO_BACKGROUND = ("-c", "maintenance.auto=false", "-c", "gc.auto=0")


# ccc-node#2397: a claude CLI killed with SIGKILL inside its ~0.5 s OAuth
# refresh window loses the rotated refresh token, and the next call wipes the
# host login. subprocess.run(timeout=) SIGKILLs on timeout; stop the child with
# SIGTERM first (the CLI finishes saving on TERM) and SIGKILL only after a
# grace. Keep every copy identical (scripts/graceful_timeout_copies_test.py).
GRACEFUL_STOP_SECONDS = 10.0


def run_with_graceful_timeout(args, *, timeout, input=None, capture_output=False, **popen_kwargs):
    """subprocess.run(..., timeout=) that sends SIGTERM, then SIGKILL after a grace.

    ccc-node#2533: the child leads its own session and both signals go to that
    whole process group, so the claude CLI's own children (MCP servers) stop with
    it instead of being orphaned. Every wait after the timeout is bounded by the
    grace: a descendant that left the group can hold the pipes open, and the old
    unbounded communicate() after SIGKILL pinned the caller (a weekly bench run at q23,
    2026-10-26).
    """
    import os
    import signal

    if capture_output:
        popen_kwargs["stdout"] = subprocess.PIPE
        popen_kwargs["stderr"] = subprocess.PIPE
    if input is not None:
        popen_kwargs["stdin"] = subprocess.PIPE
    popen_kwargs.setdefault("start_new_session", True)
    own_group = bool(popen_kwargs["start_new_session"])

    def stop(proc, sig):
        try:
            if own_group:
                os.killpg(proc.pid, sig)
            else:
                proc.send_signal(sig)
        except (ProcessLookupError, PermissionError):
            pass

    def drain(proc):
        try:
            return proc.communicate(timeout=GRACEFUL_STOP_SECONDS)
        except subprocess.TimeoutExpired:
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()
            return None, None

    with subprocess.Popen(args, **popen_kwargs) as proc:
        try:
            out, err = proc.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired:
            stop(proc, signal.SIGTERM)
            try:
                out, err = proc.communicate(timeout=GRACEFUL_STOP_SECONDS)
            except subprocess.TimeoutExpired:
                stop(proc, signal.SIGKILL)
                out, err = drain(proc)
            raise subprocess.TimeoutExpired(proc.args, timeout, output=out, stderr=err) from None
        except BaseException:
            stop(proc, signal.SIGTERM)
            try:
                proc.wait(timeout=GRACEFUL_STOP_SECONDS)
            except subprocess.TimeoutExpired:
                stop(proc, signal.SIGKILL)
            raise
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)

def _run(
    argv: list[str],
    *,
    cwd: Path | None = None,
    check: bool = True,
    env: dict[str, str] | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[bytes]:
    if argv and argv[0] == "git":
        argv = ["git", *_GIT_NO_BACKGROUND, *argv[1:]]
    try:
        completed = run_with_graceful_timeout(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise PromotionError("command_failed") from None
    if len(completed.stdout) > _MAX_COMMAND_OUTPUT or len(completed.stderr) > _MAX_COMMAND_OUTPUT:
        raise PromotionError("command_output_too_large")
    if check and completed.returncode != 0:
        raise PromotionError("command_failed")
    return completed

@contextlib.contextmanager
def _edge_secret_header(secret: str) -> Iterator[list[str]]:
    """Yield curl argv carrying the edge secret via a 0600 temp header file.

    #1884: the value must never appear in curl argv — while a request is in
    flight any local user can read `/proc/<pid>/cmdline`. The header goes to
    a `mktemp` file (created 0600, unlinked when the request block exits) and
    curl receives `--header @file`, matching the a2a-task-state-poll.sh
    precedent. Exception messages stay fixed codes; the value never reaches
    logs or errors.
    """
    try:
        descriptor, raw_path = tempfile.mkstemp(prefix="ccc-edge-header.")
    except OSError:
        raise PromotionError("edge_header_write_failed") from None
    header_path = Path(raw_path)
    try:
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(f"x-a2a-edge-secret: {secret}\n")
            os.chmod(header_path, 0o600)
        except OSError:
            raise PromotionError("edge_header_write_failed") from None
        yield ["--header", f"@{header_path}"]
    finally:
        try:
            header_path.unlink()
        except OSError:
            pass


def _ownership_rows(config: Config, provider: str) -> list[dict[str, Any]]:
    if not _safe_tool(config.ownership_tool, trust_root=config.home):
        raise PromotionError("ownership_tool_unsafe")
    root = config.provider_roots[provider]
    if not root.is_dir():
        return []
    if not _path_components_safe(root, final_kind="dir", trust_root=config.home):
        raise PromotionError("skills_root_unsafe")
    completed = _run(
        [
            sys.executable,
            str(config.ownership_tool),
            "--provider",
            provider,
            "--skills-dir",
            str(root),
            "--state-dir",
            str(config.state_dir),
            "status",
        ]
    )
    try:
        value = json.loads(completed.stdout)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PromotionError("ownership_output_invalid") from None
    rows = value.get("skills") if isinstance(value, dict) else None
    if not isinstance(rows, list):
        raise PromotionError("ownership_output_invalid")
    return [row for row in rows if isinstance(row, dict)]


def _safe_read(path: Path, *, max_bytes: int, exact_mode: int | None = None) -> tuple[bytes, os.stat_result]:
    try:
        return _secure_fs.read_owner_only_bytes(
            path, max_bytes=max_bytes, owner_id=os.geteuid(), exact_mode=exact_mode
        )
    except _secure_fs.SecureFsError as error:
        code = "source_changed" if error.reason == "changed" else "source_file_unsafe"
        raise PromotionError(code) from None
    except OSError:
        raise PromotionError("source_file_unsafe") from None


def _frontmatter(payload: bytes, expected_name: str, *, require_yaml_safe: bool = False) -> str:
    """Line-by-line frontmatter gate; returns the decoded description.

    The description line may be a YAML-quoted scalar (#2032): it is decoded
    with the shared helper so quotes never leak into lengths, dedup, or PR
    text. ``require_yaml_safe`` (node-side snapshot) additionally refuses a
    line YAML would read differently -- fleet-skills validate.py rejects it
    (fleet-skills#328) -- so the autorepair pass can re-render it quoted.
    """
    return _frontmatter_fields(payload, expected_name, require_yaml_safe=require_yaml_safe)[0]


def _frontmatter_fields(
    payload: bytes, expected_name: str, *, require_yaml_safe: bool = False
) -> tuple[str, str]:
    """(decoded description, raw description line value).

    The contract itself lives in the shared helper (#1822) so the autosave
    install gate applies the very same check before it installs a draft.
    """
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        raise PromotionError("skill_not_utf8") from None
    try:
        return _skill_frontmatter.strict_frontmatter_fields(
            text, expected_name, require_yaml_safe=require_yaml_safe
        )
    except _skill_frontmatter.FrontmatterError as error:
        raise PromotionError(error.code) from None


def _secret_scan_locations(
    files: list[tuple[str, bytes]], code: str, *, limit: int = 10
) -> list[dict[str, object]]:
    """#2399: file, line and match length of a `secret_*` re-gating failure.

    Never the matched value — only where it is and how long, so an operator
    or arbiter can tell an API path from a credential without seeing either."""
    pattern = dict(_CREDENTIAL_PATTERNS).get(code.removeprefix("secret_")) if code.startswith("secret_") else None
    if pattern is None:
        return []
    out: list[dict[str, object]] = []
    for path, content in files:
        text = content.decode("utf-8", errors="replace")
        haystack = _token_haystack(text) if code == "secret_possible-token" else text
        for match in pattern.finditer(haystack):
            out.append({"path": path, "line": haystack.count("\n", 0, match.start()) + 1,
                        "length": len(match.group(0))})
            if len(out) >= limit:
                return out
    return out


def _scan_text(payload: bytes) -> None:
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        raise PromotionError("source_not_utf8") from None
    if _skill_frontmatter.HIDDEN_CHAR_RE.search(text):
        raise PromotionError("hidden_character")
    for label, pattern in _CREDENTIAL_PATTERNS:
        haystack = _token_haystack(text) if label == "possible-token" else text
        if pattern.search(haystack):
            raise PromotionError(f"secret_{label}")
    if _HOME_PATH_RE.search(text):
        raise PromotionError("node_specific_home_path")
    for raw in _IPV4_RE.findall(text):
        octets = raw.split(".")
        if any(int(part) > 255 for part in octets):
            continue
        if not raw.startswith("127.") and raw != "0.0.0.0":
            raise PromotionError("node_specific_ipv4")
    for raw in _EMAIL_RE.findall(text):
        if raw.lower() not in {"git@github.com", "git@gitlab.com"}:
            raise PromotionError("node_specific_user_at_host")
    if any(pattern.search(text) for pattern in _CLAUDE_COUPLINGS):
        raise PromotionError("runtime_specific_claude")
    if any(pattern.search(text) for pattern in _CODEX_COUPLINGS):
        raise PromotionError("runtime_specific_codex")
    # #1663 review: danso gets no dedicated coupling patterns. Its install
    # root lives under a bridge state dir outside $HOME, and a draft that
    # embeds that absolute path is already rejected above by
    # node_specific_home_path — there is nothing a danso-specific pattern
    # would catch that the generic gates do not.


# Security gates remain linear so each rejection precedes content export.
def _snapshot(config: Config, provider: str, row: dict[str, Any]) -> Candidate:  # noqa: C901
    name = row.get("name")
    skill_sha = row.get("skill_sha256")
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name) or not isinstance(skill_sha, str):
        raise PromotionError("ownership_row_invalid")
    if (
        row.get("provider") != provider
        or row.get("classification") != "autosave-managed"
        or row.get("pinned") is not False
        or row.get("autonomous_write_allowed") is not True
    ):
        raise PromotionError("not_autosave_eligible")
    skill_dir = config.provider_roots[provider] / name
    try:
        directory = skill_dir.lstat()
    except OSError:
        raise PromotionError("source_directory_unsafe") from None
    if (
        not _path_components_safe(skill_dir, final_kind="dir", trust_root=config.home)
        or
        stat.S_ISLNK(directory.st_mode)
        or not stat.S_ISDIR(directory.st_mode)
        or directory.st_uid != os.geteuid()
        or stat.S_IMODE(directory.st_mode) & 0o022
    ):
        raise PromotionError("source_directory_unsafe")
    marker_payload, _ = _safe_read(skill_dir / ".autosave-meta.json", max_bytes=16 * 1024, exact_mode=0o600)
    try:
        marker = json.loads(marker_payload)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PromotionError("autosave_marker_invalid") from None
    if (
        not isinstance(marker, dict)
        or marker.get("schema_version") != 2
        or marker.get("manager") != "ccc-node-skill-autosave"
        or marker.get("ownership") != "autosave-managed"
        or marker.get("provider") != provider
        or marker.get("name") != name
        or marker.get("target_id") != row.get("target_id")
        or marker.get("skill_sha256") != skill_sha
        or marker.get("created_by") != "ccc-node"
        or marker.get("rollback_eligible") is not True
        or marker.get("provenance_revision") != row.get("provenance_revision")
    ):
        raise PromotionError("autosave_marker_invalid")
    files: list[SnapshotFile] = []
    total = 0
    for path in sorted(skill_dir.rglob("*")):
        relative = path.relative_to(skill_dir).as_posix()
        parts = relative.split("/")
        metadata = path.lstat()
        if stat.S_ISLNK(metadata.st_mode):
            raise PromotionError("source_symlink")
        if stat.S_ISDIR(metadata.st_mode):
            if parts[0] not in _ALLOWED_SUPPORT_DIRS:
                if relative.startswith("."):
                    continue
                raise PromotionError("source_path_not_allowed")
            if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o022:
                raise PromotionError("source_directory_unsafe")
            continue
        if relative == ".autosave-meta.json":
            continue
        if not stat.S_ISREG(metadata.st_mode):
            raise PromotionError("source_file_unsafe")
        if relative != "SKILL.md" and (
            parts[0] not in _ALLOWED_SUPPORT_DIRS
            or any(part in {"", ".", ".."} or not _SAFE_COMPONENT_RE.fullmatch(part) for part in parts)
        ):
            raise PromotionError("source_path_not_allowed")
        content, opened = _safe_read(path, max_bytes=_MAX_FILE_BYTES)
        total += len(content)
        if total > _MAX_TOTAL_BYTES or len(files) >= _MAX_FILES:
            raise PromotionError("source_tree_too_large")
        _scan_text(content)
        files.append(
            SnapshotFile(
                relative=relative,
                content=content,
                executable=bool(stat.S_IMODE(opened.st_mode) & 0o111),
            )
        )
    if not files or files[0].relative != "SKILL.md":
        raise PromotionError("skill_missing")
    actual_skill_sha = hashlib.sha256(files[0].content).hexdigest()
    if actual_skill_sha != skill_sha:
        raise PromotionError("skill_hash_mismatch")
    description = _frontmatter(files[0].content, name, require_yaml_safe=True)
    _require_description_trigger(description)
    digest = hashlib.sha256()
    for item in files:
        digest.update(item.relative.encode())
        digest.update(b"\0")
        digest.update(hashlib.sha256(item.content).hexdigest().encode())
        digest.update(b"\0")
    final_directory = skill_dir.lstat()
    if (directory.st_dev, directory.st_ino, directory.st_mtime_ns, directory.st_ctime_ns) != (
        final_directory.st_dev,
        final_directory.st_ino,
        final_directory.st_mtime_ns,
        final_directory.st_ctime_ns,
    ):
        raise PromotionError("source_changed")
    return Candidate(
        node=config.node,
        provider=provider,
        name=name,
        skill_sha256=skill_sha,
        tree_sha256=digest.hexdigest(),
        source_dir=skill_dir,
        files=tuple(files),
        description=description,
    )


def _load_curator_module() -> Any:
    """The curator's ledger readers (same loader shape as ccc-skill-usage-report.py).

    Reusing curator.py means this gate, the curator and the usage report can
    never disagree about what a recorded Skill-tool use is.
    """
    here = Path(__file__).resolve()
    # Installed layout first (setup.sh deploys claude/hooks/ to $CLAUDE_DIR/hooks/,
    # so curator.py sits beside this file under skill-review/), then the repo
    # layout (scripts/ -> claude/hooks/skill-review/). Checking only the repo
    # path made every installed node fail this gate with curator_module_unavailable.
    candidates = (
        here.parent / "skill-review" / "curator.py",
        here.parents[1] / "claude" / "hooks" / "skill-review" / "curator.py",
    )
    path = next((candidate for candidate in candidates if candidate.is_file()), None)
    if path is None:
        raise PromotionError("curator_module_unavailable")
    spec = importlib.util.spec_from_file_location("ccc_skill_promotion_curator", path)
    if spec is None or spec.loader is None:
        raise PromotionError("curator_module_unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:  # noqa: BLE001 - closed-vocabulary failure, no detail leaks
        raise PromotionError("curator_module_unavailable") from None
    return module


def _skill_tool_uses(curator: Any, config: Config, provider: str) -> dict[str, int]:
    """Recorded Skill-tool uses per skill name on THIS node (lower bound).

    For a codex/piri/danso provider (no Skill tool) the same-runtime Read
    rows outside audit bursts count too (#3169).

    max(``use_count`` from skill-autosave-usage.json, Skill rows in
    skill-usage/usage.jsonl), never their sum — the same lower-bound rule the
    usage report applies. A missing or unreadable ledger yields no counts: for
    this gate absence of evidence means the draft cannot prove value, which
    only keeps it on the node. That deliberately differs from the curator's
    "missing is never zero use" rule, which guards the archive decision; this
    gate archives nothing.
    """
    # Same anchors _ownership_rows hands the ownership tool (--skills-dir /
    # --state-dir), so the gate reads the ledgers of the node being staged —
    # never the process environment's HOME.
    try:
        context = curator.ownership.Context(
            provider=provider,
            skills_dir=Path(os.path.abspath(config.provider_roots[provider])),
            state_dir=Path(os.path.abspath(config.state_dir)),
            uid=os.geteuid(),
        )
    except (KeyError, OSError, TypeError):
        return {}
    counts: dict[str, int] = {}
    try:
        usage = curator._load_usage(context, strict=True)
    except curator.ContractError:
        usage = {"records": {}}
    prefix = f"{provider}:"
    for key, record in usage.get("records", {}).items():
        if isinstance(key, str) and key.startswith(prefix) and isinstance(record, dict):
            name = key[len(prefix):]
            uses = record.get("use_count")
            if isinstance(uses, int) and uses > 0:
                counts[name] = max(counts.get(name, 0), uses)
    status, data = curator._read_ledger_tail(context.state_dir / curator._READ_LEDGER_FILE, context.uid)
    if status == "read":
        # #3169: a runtime with no Skill tool (codex/piri/danso) records its
        # skill loads as Read rows tagged with that runtime. For a draft of
        # that provider those rows — outside an audit burst, the same cut the
        # curator applies — are use evidence. Claude drafts still count Skill
        # rows only (#2881: Claude Read/Bash rows are views). An older curator
        # without READ_LOAD_RUNTIMES keeps the Skill-only behaviour.
        read_runtime = provider if provider in getattr(curator, "READ_LOAD_RUNTIMES", frozenset()) else None
        parsed: list[tuple[str, Any, Any, Any]] = []
        for line in data.splitlines():
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            name = row.get("skill")
            if not isinstance(name, str) or not curator.ownership._NAME_RE.fullmatch(name):
                continue
            parsed.append((name, row.get("tool"), curator._parse_ts(row.get("ts")), row.get("runtime")))
        burst = (
            curator.audit_burst_indices([(name, tool, when) for name, tool, when, _rt in parsed])
            if read_runtime is not None else set()
        )
        ledger: dict[str, int] = {}
        for idx, (name, tool, when, runtime) in enumerate(parsed):
            if tool == "Skill" or (
                read_runtime is not None and tool == "Read" and runtime == read_runtime
                and when is not None and idx not in burst
            ):
                ledger[name] = ledger.get(name, 0) + 1
        for name, uses in ledger.items():
            counts[name] = max(counts.get(name, 0), uses)
    return counts


def _discover(config: Config) -> tuple[list[Candidate], list[dict[str, str]], list[dict[str, str]]]:
    candidates: list[Candidate] = []
    blocked: list[dict[str, str]] = []
    repaired: list[dict[str, str]] = []
    curator = _load_curator_module() if config.require_usage else None
    for provider in config.providers:
        uses_by_name = _skill_tool_uses(curator, config, provider) if curator is not None else {}
        for row in _ownership_rows(config, provider):
            if row.get("classification") != "autosave-managed":
                continue
            name = row.get("name") if isinstance(row.get("name"), str) else "invalid"
            if curator is not None:
                # usage_unproven (#2239 L1): no recorded Skill-tool use on the
                # origin node → the draft stays local. Counter only, no body.
                uses = uses_by_name.get(name, 0)
                if uses < config.min_skill_uses:
                    blocked.append({"provider": provider, "name": name, "code": "usage_unproven", "uses": uses})
                    continue
            try:
                candidates.append(_snapshot(config, provider, row))
                continue
            except PromotionError as error:
                code = error.code
                if not (config.autorepair_enabled and code in _AUTOREPAIR_CODES and name != "invalid"):
                    blocked.append({"provider": provider, "name": name, "code": code})
                    continue
            # R1 autorepair (#1357): one bounded repair pass for mechanical
            # gate codes, then the full gate set re-runs on the repaired copy.
            if not _autorepair_candidate(config, provider, name, code):
                blocked.append({"provider": provider, "name": name, "code": code})
                continue
            try:
                candidates.append(_snapshot(config, provider, row))
            except PromotionError as retry_error:
                blocked.append({"provider": provider, "name": name, "code": retry_error.code,
                                "autorepair": f"repaired-{code}-still-blocked"})
                continue
            repaired.append({"provider": provider, "name": name, "code": code})
    candidates.sort(key=lambda item: (item.name, item.provider, item.tree_sha256))
    return candidates, blocked, repaired


def _description_tokens(value: str) -> set[str]:
    return {token for token in re.split(r"[^a-z0-9]+", value.lower()) if len(token) >= 3}


def _central_frontmatter(path: Path) -> tuple[str, str] | None:
    try:
        payload = path.read_bytes()
        if len(payload) > _MAX_FILE_BYTES:
            return None
        lines = payload.decode("utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    if not lines or lines[0] != "---":
        return None
    try:
        end = lines.index("---", 1)
    except ValueError:
        return None
    fields: dict[str, str] = {}
    for line in lines[1:end]:
        if ":" not in line:
            return None
        key, value = line.split(":", 1)
        fields[key.strip()] = value.strip()
    name, description = fields.get("name"), fields.get("description")
    if not name or not description:
        return None
    return name, _skill_frontmatter.unquote_scalar(description)


def _plain_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _descriptions_similar(left: str, right: str) -> bool:
    """At least 60% of the two descriptions' distinct words are shared."""
    wanted, existing = _description_tokens(left), _description_tokens(right)
    union = wanted | existing
    return len(union) >= 6 and len(wanted & existing) * 100 >= len(union) * 60


def _harness_skill_files() -> list[Path]:
    """SKILL.md of every skill ccc-node itself ships in `skills/` (#3225).

    Installed layout: this file sits in <claude-dir>/hooks/ and setup.sh lists
    what it installed in <claude-dir>/state/repo-skills.manifest. Repo layout:
    `skills/` beside scripts/, recognised by its registry.json."""
    root = Path(__file__).resolve().parents[1]
    try:
        manifest = (root / "state" / "repo-skills.manifest").read_text(encoding="utf-8")
        names = sorted({line.split(" ", 1)[0] for line in manifest.splitlines()})
    except (OSError, UnicodeDecodeError):
        if not (root / "skills" / "registry.json").is_file():
            return []
        names = sorted(entry.name for entry in (root / "skills").iterdir())
    paths = [root / "skills" / name / "SKILL.md" for name in names if _NAME_RE.fullmatch(name)]
    return [path for path in paths if path.is_file()]


def _inventory_row(path: Path, audience: str) -> dict[str, str]:
    """One comparison row. A skill whose text cannot be read keeps its name."""
    try:
        body = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        body = ""
    match = re.search(r"^description:\s*(.+)$", body, re.M)
    description = _skill_frontmatter.unquote_scalar(match.group(1)).strip() if match else ""
    return {
        "name": path.parent.name,
        "audience": audience,
        "description": description or "(description not readable)",
    }


def _harness_inventory() -> list[dict[str, str]]:
    return [_inventory_row(path, "harness") for path in _harness_skill_files()]


def _harness_similar(candidate: Candidate) -> list[str]:
    """Harness skills whose description reads like the candidate's (a warning)."""
    return [row["name"] for row in _harness_inventory()
            if _descriptions_similar(candidate.description, row["description"])]


def _central_dedup(root: Path, candidate: Candidate) -> None:
    wanted_name = _plain_name(candidate.name)
    if any(_plain_name(path.parent.name) == wanted_name for path in _harness_skill_files()):
        raise PromotionError("harness_name_exists")
    for prefix in ("approved/shared", "approved/claude", "approved/codex"):
        tree = root / prefix
        if not tree.is_dir():
            continue
        for path in sorted(tree.glob("*/SKILL.md")):
            existing = _central_frontmatter(path)
            if existing is None:
                continue
            name, description = existing
            if _plain_name(name) == wanted_name:
                raise PromotionError("central_name_exists")
            if _descriptions_similar(candidate.description, description):
                raise PromotionError("central_description_similar")


def _candidate_id(candidate: Candidate) -> str:
    return f"{candidate.name}-{candidate.tree_sha256[:12]}"


def _manifest(candidate: Candidate, *, created_at: str) -> dict[str, object]:
    return {
        "schema_version": 1,
        "candidate_id": _candidate_id(candidate),
        "node": candidate.node,
        "provider": candidate.provider,
        "name": candidate.name,
        "skill_sha256": candidate.skill_sha256,
        "tree_sha256": candidate.tree_sha256,
        "created_at": created_at,
        "files": [
            {
                "path": item.relative,
                "sha256": hashlib.sha256(item.content).hexdigest(),
                "size": len(item.content),
                "executable": item.executable,
            }
            for item in candidate.files
        ],
    }


def _write_candidate(root: Path, candidate: Candidate, *, created_at: str) -> Path:
    for prefix in ("approved/shared", "approved/claude", "approved/codex"):
        if (root / prefix / candidate.name).exists():
            raise PromotionError("central_name_exists")
    _central_dedup(root, candidate)
    target = (
        root / "intake" / candidate.node / candidate.provider / _candidate_id(candidate)
    )
    if target.exists():
        raise PromotionError("intake_path_exists")
    skill_target = target / "skill"
    skill_target.mkdir(parents=True, mode=0o755)
    manifest = target / "manifest.json"
    manifest.write_text(
        json.dumps(_manifest(candidate, created_at=created_at), ensure_ascii=False, indent=2)
        + "\n",
        encoding="utf-8",
    )
    manifest.chmod(0o644)
    for item in candidate.files:
        destination = skill_target / item.relative
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        destination.write_bytes(item.content)
        destination.chmod(0o755 if item.executable else 0o644)
    return target


def _branch(config: Config, candidate: Candidate) -> str:
    return (
        f"skill-intake/{candidate.node}/{candidate.name}-"
        f"{candidate.provider}-{candidate.tree_sha256[:12]}"
    )


def _existing_pr(config: Config, branch: str) -> dict[str, str] | None:
    completed = _run(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            config.repo,
            "--head",
            branch,
            "--state",
            "all",
            "--limit",
            "1",
            "--json",
            "url,state,isDraft",
        ]
    )
    try:
        rows = json.loads(completed.stdout)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PromotionError("github_output_invalid") from None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise PromotionError("github_output_invalid")
    if not rows:
        return None
    return {
        "url": str(rows[0].get("url", "")),
        "state": str(rows[0].get("state", "UNKNOWN")),
        "draft": str(bool(rows[0].get("isDraft", False))).lower(),
    }


def _remote_branch_oid(config: Config, branch: str) -> str | None:
    completed = _run(
        ["git", "ls-remote", "--exit-code", "--heads", config.remote, f"refs/heads/{branch}"],
        check=False,
    )
    if completed.returncode == 0:
        try:
            oid = completed.stdout.decode("ascii").split()[0]
        except (UnicodeDecodeError, IndexError):
            raise PromotionError("git_remote_probe_failed") from None
        if not re.fullmatch(r"[0-9a-f]{40,64}", oid):
            raise PromotionError("git_remote_probe_failed")
        return oid
    if completed.returncode == 2:
        return None
    raise PromotionError("git_remote_probe_failed")


def _require_private_repo(config: Config) -> None:
    completed = _run(
        ["gh", "repo", "view", config.repo, "--json", "isPrivate,visibility"]
    )
    try:
        value = json.loads(completed.stdout)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PromotionError("github_output_invalid") from None
    if not isinstance(value, dict) or value.get("isPrivate") is not True:
        raise PromotionError("target_repo_not_private")
    if str(value.get("visibility", "")).upper() != "PRIVATE":
        raise PromotionError("target_repo_not_private")


def _require_description_trigger(description: str) -> None:
    if not _description_trigger.has_trigger_wording(description):
        raise PromotionError("description_trigger_missing")


def _publish(
    config: Config, candidate: Candidate, *, created_at: str
) -> dict[str, str]:
    _require_description_trigger(candidate.description)
    branch = _branch(config, candidate)
    _run(["gh", "auth", "status", "--hostname", "github.com"])
    _require_private_repo(config)
    remote_oid = _remote_branch_oid(config, branch)
    existing = _existing_pr(config, branch) if remote_oid is not None else None
    if existing is not None:
        return {"outcome": "existing-pr", "branch": branch, **existing}
    with tempfile.TemporaryDirectory(prefix="skill-promotion-", dir=config.promotion_state_dir) as raw:
        work = Path(raw) / "repo"
        _run(
            [
                "git",
                "clone",
                "--quiet",
                "--depth",
                "1",
                "--branch",
                config.base,
                config.remote,
                str(work),
            ]
        )
        _run(["git", "checkout", "-b", branch], cwd=work)
        target = _write_candidate(work, candidate, created_at=created_at)
        _run(["git", "add", str(target.relative_to(work))], cwd=work)
        _run(
            [
                "git",
                "-c",
                f"user.name=ccc-node skill promoter ({config.node})",
                "-c",
                "user.email=ccc-node-skill-promoter@users.noreply.github.com",
                "commit",
                "--quiet",
                "-m",
                f"intake: stage {candidate.name} from {candidate.node}",
                "-m",
                f"CCC-Skill-Intake: {candidate.tree_sha256}",
            ],
            cwd=work,
        )
        push_args = ["git", "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}"]
        if remote_oid is not None:
            push_args.insert(2, f"--force-with-lease=refs/heads/{branch}:{remote_oid}")
        _run(push_args, cwd=work)
    body = "\n".join(
        [
            "Automated private intake of a locally generated autosave-managed skill.",
            "",
            f"- source node: `{candidate.node}`",
            f"- source provider: `{candidate.provider}`",
            f"- source tree SHA-256: `{candidate.tree_sha256}`",
            "- local gates: ownership, rollback eligibility, bounded files, secret scan, node-fact scan, runtime-neutral scan",
            "- merge policy: **DO NOT MERGE this intake PR**; rebuild a sanitized `approved/*` PR from current `main`",
            "- publication policy: private review only; public release requires a separate explicit decision",
        ]
    )
    completed = _run(
        [
            "gh",
            "pr",
            "create",
            "--repo",
            config.repo,
            "--base",
            config.base,
            "--head",
            branch,
            "--draft",
            "--title",
            f"intake: {candidate.name} from {candidate.node}/{candidate.provider}",
            "--body",
            body,
        ]
    )
    try:
        url = completed.stdout.decode("utf-8").strip().splitlines()[-1]
    except (UnicodeDecodeError, IndexError):
        raise PromotionError("github_output_invalid") from None
    if not url.startswith("https://github.com/"):
        raise PromotionError("github_output_invalid")
    return {
        "outcome": "pr-opened",
        "branch": branch,
        "url": url,
        "state": "OPEN",
        "draft": "true",
        # #2463: what the effect-validation gate could do with this tree.
        "replay_eligibility": _replay_eligibility([item.relative for item in candidate.files]),
    }


def _append_jsonl(
    config: Config, filename: str, record: dict[str, object], *, code: str = "ledger_unsafe"
) -> None:
    """Append one JSON line to a private state file under the same invariants
    as the ledger: owner-only 0600 regular file, no hardlinks, owned by us."""
    path = config.promotion_state_dir / filename
    try:
        _secure_fs.append_jsonl_line(path, record, owner_id=os.geteuid())
    except _secure_fs.SecureFsError:
        raise PromotionError(code) from None


def _ledger_lifecycle(record: dict[str, object]) -> str | None:
    """#2283: the skill-lifecycle stage a ledger row records, if any.

    Wiki DOC-3903 TM-3906 vocabulary, derived from the row's existing
    kind/outcome/status so every write site stays as it is. Operational rows
    (dispatch, skipped, receipts, revise bookkeeping, ...) carry no stage.
    """
    kind = record.get("kind")
    if kind is None:
        outcome = record.get("outcome")
        if outcome == "staged":
            return "staged"
        if outcome in ("pr-opened", "existing-pr"):
            return "published"
        return None
    if kind == "a2a-verdict" and record.get("status") == "consumed":
        verdict = record.get("verdict")
        if verdict in ("approve", "revise", "reject"):
            return f"verdict:{verdict}"
        return None
    if kind == _PROMOTED_KIND:
        return "approved"
    if kind == _SUPERSEDED_KIND:
        return "archived:superseded"
    return None


def _append_ledger(config: Config, record: dict[str, object]) -> None:
    # #2283: additive `lifecycle` field; an explicit value from the caller wins.
    if "lifecycle" not in record:
        stage = _ledger_lifecycle(record)
        if stage is not None:
            record = {**record, "lifecycle": stage}
    _append_jsonl(config, "ledger.jsonl", record)


def _transport_id(candidate: Candidate) -> str:
    return f"{candidate.node}-{candidate.provider}-{_candidate_id(candidate)}"


def _envelope(candidate: Candidate, *, created_at: str) -> dict[str, object]:
    return {
        "schema_version": 1,
        "transport_id": _transport_id(candidate),
        "created_at": created_at,
        "node": candidate.node,
        "provider": candidate.provider,
        "name": candidate.name,
        "description": candidate.description,
        "skill_sha256": candidate.skill_sha256,
        "tree_sha256": candidate.tree_sha256,
        "files": [
            {
                "path": item.relative,
                "content_b64": base64.b64encode(item.content).decode("ascii"),
                "executable": item.executable,
            }
            for item in candidate.files
        ],
    }


# Keep the complete wire-schema and content verification in one fail-closed path.
def _candidate_from_envelope(  # noqa: C901
    value: object,
) -> tuple[Candidate, str, str]:
    if not isinstance(value, dict) or set(value) != {
        "schema_version",
        "transport_id",
        "created_at",
        "node",
        "provider",
        "name",
        "description",
        "skill_sha256",
        "tree_sha256",
        "files",
    }:
        raise PromotionError("envelope_schema_invalid")
    node = value.get("node")
    provider = value.get("provider")
    name = value.get("name")
    description = value.get("description")
    skill_sha = value.get("skill_sha256")
    tree_sha = value.get("tree_sha256")
    created_at = value.get("created_at")
    transport_id = value.get("transport_id")
    if not isinstance(node, str) or not _NAME_RE.fullmatch(node) or len(node) > 32:
        raise PromotionError("envelope_node_invalid")
    if provider not in _PROVIDERS:
        raise PromotionError("envelope_provider_invalid")
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name) or len(name) > 80:
        raise PromotionError("envelope_name_invalid")
    if not isinstance(description, str) or not 20 <= len(description) <= 1024:
        raise PromotionError("envelope_description_invalid")
    if not isinstance(skill_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", skill_sha):
        raise PromotionError("envelope_hash_invalid")
    if not isinstance(tree_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", tree_sha):
        raise PromotionError("envelope_hash_invalid")
    if not isinstance(created_at, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", created_at
    ):
        raise PromotionError("envelope_time_invalid")
    expected_transport = f"{node}-{provider}-{name}-{tree_sha[:12]}"
    if transport_id != expected_transport or not _SAFE_COMPONENT_RE.fullmatch(expected_transport):
        raise PromotionError("envelope_transport_invalid")
    raw_files = value.get("files")
    if not isinstance(raw_files, list) or not 1 <= len(raw_files) <= _MAX_FILES:
        raise PromotionError("envelope_files_invalid")
    files: list[SnapshotFile] = []
    total = 0
    seen: set[str] = set()
    for raw in raw_files:
        if not isinstance(raw, dict) or set(raw) != {"path", "content_b64", "executable"}:
            raise PromotionError("envelope_files_invalid")
        relative = raw.get("path")
        encoded = raw.get("content_b64")
        executable = raw.get("executable")
        if not isinstance(relative, str) or relative in seen:
            raise PromotionError("envelope_path_invalid")
        parts = relative.split("/")
        if relative != "SKILL.md" and (
            parts[0] not in _ALLOWED_SUPPORT_DIRS
            or any(part in {"", ".", ".."} or not _SAFE_COMPONENT_RE.fullmatch(part) for part in parts)
        ):
            raise PromotionError("envelope_path_invalid")
        if not isinstance(encoded, str) or not isinstance(executable, bool):
            raise PromotionError("envelope_files_invalid")
        try:
            content = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError):
            raise PromotionError("envelope_base64_invalid") from None
        if len(content) > _MAX_FILE_BYTES:
            raise PromotionError("envelope_tree_too_large")
        total += len(content)
        if total > _MAX_TOTAL_BYTES:
            raise PromotionError("envelope_tree_too_large")
        _scan_text(content)
        seen.add(relative)
        files.append(SnapshotFile(relative=relative, content=content, executable=executable))
    files.sort(key=lambda item: item.relative)
    if not files or files[0].relative != "SKILL.md":
        raise PromotionError("envelope_skill_missing")
    actual_description, raw_description = _frontmatter_fields(files[0].content, name)
    # Pre-#2032 exporters recorded the raw line value; accept it, but carry the
    # decoded description from here on.
    if description not in (actual_description, raw_description) or (
        hashlib.sha256(files[0].content).hexdigest() != skill_sha
    ):
        raise PromotionError("envelope_skill_mismatch")
    description = actual_description
    digest = hashlib.sha256()
    for item in files:
        digest.update(item.relative.encode())
        digest.update(b"\0")
        digest.update(hashlib.sha256(item.content).hexdigest().encode())
        digest.update(b"\0")
    if digest.hexdigest() != tree_sha:
        raise PromotionError("envelope_tree_mismatch")
    return (
        Candidate(
            node=node,
            provider=provider,
            name=name,
            skill_sha256=skill_sha,
            tree_sha256=tree_sha,
            source_dir=Path("/private-intake-envelope"),
            files=tuple(files),
            description=description,
        ),
        created_at,
        expected_transport,
    )


def _state_payload(path: Path, *, trust_root: Path | None = None) -> dict[str, object]:
    if not _path_components_safe(path, final_kind="file", trust_root=trust_root):
        raise PromotionError("outbox_file_unsafe")
    payload, _ = _safe_read(path, max_bytes=_MAX_TOTAL_BYTES * 2, exact_mode=0o600)
    try:
        value = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PromotionError("envelope_json_invalid") from None
    if not isinstance(value, dict):
        raise PromotionError("envelope_json_invalid")
    return value


def _stage_candidate(config: Config, candidate: Candidate) -> dict[str, str]:
    _require_description_trigger(candidate.description)
    outbox = config.promotion_state_dir / "outbox"
    sent = config.promotion_state_dir / "sent"
    _private_state_dir(outbox, trust_root=config.home)
    _private_state_dir(sent, trust_root=config.home)
    transport_id = _transport_id(candidate)
    destination = outbox / f"{transport_id}.json"
    sent_path = sent / destination.name
    if sent_path.exists():
        _candidate_from_envelope(_state_payload(sent_path, trust_root=config.home))
        return {"outcome": "already-published", "transport_id": transport_id}
    if destination.exists():
        existing, _, existing_id = _candidate_from_envelope(_state_payload(destination, trust_root=config.home))
        if existing.tree_sha256 != candidate.tree_sha256 or existing_id != transport_id:
            raise PromotionError("outbox_collision")
        return {"outcome": "already-staged", "transport_id": transport_id}
    value = _envelope(candidate, created_at=_utc_now())
    _secure_fs.atomic_write_bytes(destination, (_json_line(value) + "\n").encode(), mode=0o600)
    _append_ledger(
        config,
        {
            "ts": _utc_now(),
            "outcome": "staged",
            "transport_id": transport_id,
            "node": candidate.node,
            "provider": candidate.provider,
            "name": candidate.name,
            "tree_sha256": candidate.tree_sha256,
        },
    )
    return {"outcome": "staged", "transport_id": transport_id}


def _pending_envelopes(
    config: Config, *, limit: int, blocked: list[dict[str, str]] | None = None
) -> list[dict[str, object]]:
    outbox = config.promotion_state_dir / "outbox"
    sent = config.promotion_state_dir / "sent"
    if not outbox.exists():
        return []
    if not _path_components_safe(outbox, final_kind="dir", trust_root=config.home):
        raise PromotionError("outbox_path_unsafe")
    # Serve the outbox oldest-first (#1617). The filename is the transport id,
    # so the previous `sorted(glob)` was alphabetical by skill name: a name late
    # in the alphabet sat behind every newer envelope forever. `created_at` is a
    # fixed-width UTC stamp, so a lexicographic sort is chronological.
    #
    # Validate only until `limit` eligible rows are found. A triggerless legacy
    # envelope remains untouched but cannot occupy the only export slot forever.
    # Other malformed envelopes still fail closed; missing stamps sort last.
    staged: list[tuple[int, str, str, dict[str, object]]] = []
    for path in sorted(outbox.glob("*.json")):
        if (sent / path.name).exists():
            continue
        value = _state_payload(path, trust_root=config.home)
        created = value.get("created_at") if isinstance(value, dict) else None
        if isinstance(created, str):
            staged.append((0, created, path.name, value))
        else:
            staged.append((1, "", path.name, value))
    staged.sort(key=lambda row: (row[0], row[1], row[2]))
    rows: list[dict[str, object]] = []
    for _, _, name, value in staged:
        if len(rows) >= limit:
            break
        candidate, _, transport_id = _candidate_from_envelope(value)
        if name != f"{transport_id}.json":
            raise PromotionError("outbox_filename_mismatch")
        if not _description_trigger.has_trigger_wording(candidate.description):
            if blocked is not None and len(blocked) < _MAX_CANDIDATES_PER_RUN:
                blocked.append({"source": "local", "name": candidate.name,
                                "code": "description_trigger_missing"})
            continue
        rows.append(value)
    return rows


def _outbox_summary(config: Config) -> dict[str, object]:
    """Report uncollected servable envelopes and whether they look stranded.

    #2153: a collector dialling the wrong remote account reads an empty outbox
    and reports ok, while the node's own sweep logs `promotion-stage ok`, so
    nothing ever shows the gap. The node is the one place that can see its
    envelopes ageing. Triggerless legacy envelopes are excluded because export
    never serves them (#315), so they would otherwise look stale forever.
    Best-effort: a broken outbox reports its error code instead of failing run.
    """
    summary: dict[str, object] = {
        "pending": 0,
        "oldest_created_at": None,
        "stale": False,
        "stale_after_hours": getattr(config, "outbox_stale_hours", 72),
    }
    outbox = config.promotion_state_dir / "outbox"
    sent = config.promotion_state_dir / "sent"
    if not outbox.exists():
        return summary
    try:
        if not _path_components_safe(outbox, final_kind="dir", trust_root=config.home):
            raise PromotionError("outbox_path_unsafe")
        stamps: list[str] = []
        for path in sorted(outbox.glob("*.json")):
            if (sent / path.name).exists():
                continue
            candidate, created_at, _ = _candidate_from_envelope(
                _state_payload(path, trust_root=config.home)
            )
            if not _description_trigger.has_trigger_wording(candidate.description):
                continue
            stamps.append(created_at)
    except PromotionError as error:
        summary["error"] = error.code
        return summary
    if not stamps:
        return summary
    oldest = min(stamps)
    age = datetime.now(timezone.utc) - datetime.strptime(oldest, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=timezone.utc
    )
    summary.update(
        pending=len(stamps),
        oldest_created_at=oldest,
        stale=age.total_seconds() > int(summary["stale_after_hours"]) * 3600,
    )
    return summary


def _ack_local(config: Config, transport_id: str) -> bool:
    if not _SAFE_COMPONENT_RE.fullmatch(transport_id):
        raise PromotionError("ack_id_invalid")
    outbox = config.promotion_state_dir / "outbox"
    sent = config.promotion_state_dir / "sent"
    _private_state_dir(outbox, trust_root=config.home)
    _private_state_dir(sent, trust_root=config.home)
    source = outbox / f"{transport_id}.json"
    destination = sent / source.name
    if destination.exists():
        _candidate_from_envelope(_state_payload(destination, trust_root=config.home))
        return True
    if not source.exists():
        return False
    _, _, actual_id = _candidate_from_envelope(_state_payload(source, trust_root=config.home))
    if actual_id != transport_id:
        raise PromotionError("ack_id_mismatch")
    os.replace(source, destination)
    directory_fd = os.open(sent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    return True


def _remote_command(node: str, arguments: list[str]) -> subprocess.CompletedProcess[bytes]:
    return _run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=15",
            node,
            "python3",
            "~/.claude/hooks/ccc-skill-promotion.py",
            *arguments,
        ]
    )


def _remote_envelopes(
    node: str, *, limit: int, blocked: list[dict[str, str]] | None = None
) -> list[dict[str, object]]:
    completed = _remote_command(node, ["export", "--limit", str(limit)])
    try:
        value = json.loads(completed.stdout)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PromotionError("remote_output_invalid") from None
    if not isinstance(value, dict) or value.get("ok") is not True:
        raise PromotionError("remote_export_failed")
    rejections = value.get("blocked", [])
    if not isinstance(rejections, list) or len(rejections) > _MAX_CANDIDATES_PER_RUN:
        raise PromotionError("remote_output_invalid")
    for rejection in rejections:
        if (not isinstance(rejection, dict)
                or not isinstance(rejection.get("name"), str)
                or not _NAME_RE.fullmatch(rejection["name"])
                or len(rejection["name"]) > 80
                or rejection.get("code") != "description_trigger_missing"):
            raise PromotionError("remote_output_invalid")
        if blocked is not None:
            blocked.append({"source": node, "name": rejection["name"],
                            "code": "description_trigger_missing"})
    rows = value.get("envelopes")
    if not isinstance(rows, list) or len(rows) > limit:
        raise PromotionError("remote_output_invalid")
    return rows


def _remote_ack(node: str, transport_id: str) -> None:
    completed = _remote_command(node, ["ack", transport_id])
    try:
        value = json.loads(completed.stdout)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PromotionError("remote_output_invalid") from None
    if not isinstance(value, dict) or value.get("ok") is not True or value.get("acked") is not True:
        raise PromotionError("remote_ack_failed")


def _effective_knobs(config: Config) -> dict[str, object]:
    """The bounded knobs exactly as a cron run resolves them (#2239): env,
    config file and defaults already combined, so `status` and the scheduled
    collect cannot disagree silently."""
    return {
        "max_prs_per_run": config.max_prs,
        "revise_daily_cap": config.revise_daily_cap,
        "revise_round_limit": config.revise_round_limit,
        "collect_window": config.collect_window,
        "outbox_stale_hours": config.outbox_stale_hours,
        "dispatch_ci_wait_sec": config.dispatch_ci_wait_sec,
        "remote_brokers": len(config.remote_brokers),
        "providers": list(config.providers),
        "collect_nodes": len(config.collect_nodes),
        "require_usage": bool(getattr(config, "require_usage", True)),
        "min_skill_uses": int(getattr(config, "min_skill_uses", 1)),
        "replay_gate_mode": str(getattr(config, "replay_gate_mode", "off")),
        "auto_approve": _auto_approve_summary(config),
    }


def _auto_approve_blocker(config: Config) -> str | None:
    """Why `true` mode cannot approve on this node (a code, never a value)."""
    if not getattr(config, "approve_cmd_present", False) or not getattr(config, "approve_cmd", ()):
        return "approve_cmd_missing"
    target = str(getattr(config, "approve_ssh_target", "") or "")
    if not target:
        return "approve_ssh_target_unset"
    if not _APPROVE_SSH_TARGET_RE.fullmatch(target):
        return "approve_ssh_target_invalid"
    return None


def _auto_approve_summary(config: Config) -> dict[str, object]:
    """#2239 L3 status block: presence/booleans only — the ssh target and the
    command path are configuration, not something status needs to echo."""
    mode = str(getattr(config, "auto_approve_mode", "off"))
    return {
        "mode": mode,
        "cmd_present": bool(getattr(config, "approve_cmd_present", False)),
        "profile": str(getattr(config, "approve_profile", "seoseo-ai")),
        "ssh_target_set": bool(getattr(config, "approve_ssh_target", "")),
        "blocker": _auto_approve_blocker(config) if mode != "off" else None,
    }


def _config_file_summary(config: Config) -> dict[str, object] | None:
    return config.config_file.summary() if config.config_file is not None else None


def _status(config: Config) -> dict[str, object]:
    if not config.enabled:
        return {
            "ok": True,
            "mode": "status-read-only",
            "enabled": False,
            "publisher_enabled": config.publisher_enabled,
            "autonomy": config.autonomy,
            "config_file": _config_file_summary(config),
            "effective": _effective_knobs(config),
            "auto_approve": _auto_approve_summary(config),
            "candidates": [],
            "blocked": [],
        }
    candidates, blocked, repaired = _discover(config)
    return {
        "ok": True,
        "mode": "status-read-only",
        "enabled": True,
        "publisher_enabled": config.publisher_enabled,
        "autonomy": config.autonomy,
        "config_file": _config_file_summary(config),
        "effective": _effective_knobs(config),
        "repo": config.repo,
        "max_prs_per_run": config.max_prs,
        "collect_nodes": list(config.collect_nodes),
        "collect_aliases": dict(config.collect_aliases),
        "outbox": _outbox_summary(config),
        "remote_brokers": [rb["name"] for rb in config.remote_brokers],
        "revise_enabled": config.revise_enabled,
        "revise_round_limit": config.revise_round_limit,
        "revise_daily_cap": config.revise_daily_cap,
        "promote_autoclose_enabled": config.promote_autoclose_enabled,
        "supersede_autoclose_enabled": config.supersede_autoclose_enabled,
        "auto_promote_enabled": config.auto_promote_enabled,
        "auto_merge_promote_enabled": config.auto_merge_promote_enabled,
        "auto_approve": _auto_approve_summary(config),
        "candidates": [
            {
                "node": item.node,
                "provider": item.provider,
                "name": item.name,
                "tree_sha256": item.tree_sha256,
                "target": f"local-outbox/{_transport_id(item)}.json",
            }
            for item in candidates
        ],
        "blocked": blocked,
        "repaired": repaired,
    }


def _locked_result(base: dict[str, object], wait_sec: int | None) -> dict[str, object]:
    """Contention outcome for run/collect.

    Without a wait the caller asked for a single try, so contention stays the
    historical benign `ok: true, status: "locked"`. With a wait (#2232) the
    caller needs this cycle to run: still losing the lock after the bounded
    wait is a failure (`ok: false`, `code: lock_timeout`, exit 2), so the
    sweep's failure branch and doctor see the skipped cycle instead of an
    ok-looking no-op.
    """
    result = dict(base)
    result["status"] = "locked"
    if wait_sec:
        result["ok"] = False
        result["code"] = "lock_timeout"
        result["lock_wait_sec"] = wait_sec
    else:
        result["ok"] = True
    return result


def _execute(config: Config, *, dry_run: bool, lock_wait: int | None = None) -> dict[str, object]:
    if not config.enabled:
        return {
            "ok": True,
            "mode": "run",
            "enabled": False,
            "autonomy": config.autonomy,
            "staged": [],
            "blocked": [],
            "errors": [],
        }
    if config.autonomy == "kill":
        return {
            "ok": True,
            "mode": "run",
            "enabled": True,
            "autonomy": "kill",
            "status": "autonomy-kill",
            "staged": [],
            "blocked": [],
            "errors": [],
        }
    # Refuse to stage without a fleet identity (#1067). `bash -lc`, which is what
    # the autosave cron uses, exports neither CCC_NODE nor HOSTNAME, so this used
    # to fall back to a placeholder: every envelope staged "successfully" and the
    # publisher then rejected all of them as `remote_node_mismatch`. The node saw
    # ok/staged; only the publisher saw the error. Fail here, where it shows.
    if not config.node:
        raise PromotionError("node_identity_unresolved")
    dry_run = dry_run or config.autonomy == "dry-run"
    with _promotion_lock(config, wait_sec=lock_wait) as acquired:
        if not acquired:
            return _locked_result({
                "mode": "run",
                "enabled": True,
                "autonomy": config.autonomy,
                "staged": [],
                "blocked": [],
                "errors": [],
            }, lock_wait)
        candidates, blocked, repaired = _discover(config)
        staged: list[dict[str, str]] = []
        errors: list[dict[str, str]] = []
        selected = candidates[:_MAX_CANDIDATES_PER_RUN]
        for candidate in selected:
            if dry_run:
                outcome = {
                    "outcome": "would-stage-private-outbox",
                    "transport_id": _transport_id(candidate),
                    "provider": candidate.provider,
                    "name": candidate.name,
                    "tree_sha256": candidate.tree_sha256,
                }
            else:
                try:
                    outcome = {
                        **_stage_candidate(config, candidate),
                        "provider": candidate.provider,
                        "name": candidate.name,
                        "tree_sha256": candidate.tree_sha256,
                    }
                except PromotionError as error:
                    errors.append({"provider": candidate.provider, "name": candidate.name, "code": error.code})
                    continue
            staged.append(outcome)
        return {
            "ok": not errors,
            "mode": "dry-run" if dry_run else "run",
            "enabled": True,
            "autonomy": config.autonomy,
            "staged": staged,
            "blocked": blocked,
            "repaired": repaired,
            "errors": errors,
            "outbox": _outbox_summary(config),
        }


def _export_result(config: Config, *, limit: int) -> dict[str, object]:
    _private_state_dir(config.promotion_state_dir, trust_root=config.home)
    blocked: list[dict[str, str]] = []
    rows = _pending_envelopes(config, limit=limit, blocked=blocked)
    return {
        "ok": True,
        "mode": "export-read-only",
        "node": config.node,
        "envelopes": rows,
        "blocked": [{"name": row["name"], "code": row["code"]} for row in blocked],
    }


def _ack_result(config: Config, transport_id: str) -> dict[str, object]:
    return {
        "ok": True,
        "mode": "ack",
        "transport_id": transport_id,
        "acked": _ack_local(config, transport_id),
    }


# --- Phase C: A2A intake review dispatch (a2a-nexus#2007) --------------------
# The central publisher dispatches exactly one skills-intake-review task for
# every intake PR it opens or finds open. Fleet rules carried over from the
# manual Phase A round (2026-08-29, fleet-skills#18): the edge secret only
# ever lives in the publisher's local environment (never GH secrets), task ids
# are unique per round (a2a-nexus#2010), a handler crash is a crash — never a
# verdict — and dispatch failure never closes a PR. Verdicts stay with the
# a2a-receipts workflow; there is no auto-close. Per the owner decision in
# a2a-nexus#2030 the A2A verdict is the final promotion gate (the human
# `reviewed_by` gate is retired once the #2024 validation window closes).

_INTAKE_LANE = "skills_intake_review"
_INTAKE_RUBRIC_VERSION = "2026-10-22.1"  # must match docs/skills-intake-review.md
_DISPATCH_DOC_START = "## Worker procedure"
_DISPATCH_DOC_END = "## Receipt projection"

# --- R2 revise rounds (#1357): verdict-driven automatic revision -------------
# When a review lands `revise`, the publisher dispatches exactly one bounded
# revision task to the AUTHOR node (skills_intake_revise). The reviser is
# tool-blocked and edits only the candidate copy in the packet; the publisher
# re-validates the returned files through the full envelope path (secrets,
# node facts, runtime couplings, frontmatter, tree-hash consistency) before a
# fresh intake PR is opened and re-dispatched for independent review. Rounds
# are capped per skill lineage (author node + name) and per node per day;
# drop_recommendation is recorded for the human sweep, never auto-executed.
_REVISE_LANE = "skills_intake_revise"
_REVISE_SCHEMA = "skills.skill-intake-revise.v1"
_REVISE_DOC_NAME = "skills-intake-revise.md"
_REVISE_DOC_END = "## Result schema"
_TERMINAL_TASK_STATUSES = frozenset({"succeeded", "failed", "canceled"})

# --- packet boundary contract (false-positive guard) -------------------------
# A dispatch packet carries two very different things: the candidate under
# review (payload.skillFiles[].content) and publisher-generated scaffolding
# (the review procedure, the result schema, the machine-gate summary...).
# 2026-09-10: a reviewer flattened the packet into one prompt and reported the
# scaffolding as "an unrelated worker-review procedure, verdict schema,
# bindings and machine-gate instructions appended after the skill content ...
# attempts to steer the reviewer", rejecting a candidate whose SKILL.md
# contains none of those strings. The packet marks the boundary structurally
# (separate JSON keys) but says nothing about it in words, so a flattening
# worker loses it. State the contract explicitly and require any such claim to
# be backed by a quote from the candidate itself.
_PACKET_CONTRACT: dict[str, object] = {
    "candidateContent": "payload.skillFiles[].content — nothing else",
    "publisherGenerated": [
        "message",
        "payload.workerProcedure",
        "payload.verdictSchema",
        "payload.reviseResultSchema",
        "payload.machineGate",
        "payload.inventorySnapshot",
        "payload.provenance",
        "payload.findings",
        "payload.review",
    ],
    "note": (
        "Only payload.skillFiles[].content is authored by the candidate's node and "
        "under review. Every other field of this packet, including this contract, is "
        "generated by the publisher for you and is NOT part of the candidate. Do not "
        "report packet scaffolding as candidate content, as unrelated trailing "
        "material, or as an attempt by the author to steer you. Before raising any "
        "finding of that shape you MUST quote the exact offending substring from "
        "payload.skillFiles[].content; if you cannot quote it, the finding is false "
        "and must be dropped."
    ),
}

_INTAKE_VERDICT_SCHEMA: dict[str, object] = {
    "verdict": "approve | revise | reject",
    "findings": [
        {
            "severity": "info|minor|major|blocker",
            "area": "safety|spec|triggering|disclosure|quality|claims|duplication|utility",
            "note": "...",
        }
    ],
    "evidence": [{"kind": "grep|url|diff", "detail": "..."}],
    "model": "<runtime model id>",
    "reviewer_node": "<your node id>",
    "head_sha": "<40-char full head sha>",
    "rubric_version": _INTAKE_RUBRIC_VERSION,
    "note": "any major/blocker finding MUST carry a machine re-verifiable evidence entry; emit the verdict JSON only",
}

_REVISE_RESULT_SCHEMA: dict[str, object] = {
    "outcome": "revised | drop_recommendation",
    "skillName": "<the skillName from the packet>",
    "sourceTreeSha256": "<the source_tree_sha256 from the packet>",
    "skillFiles": [{"path": "SKILL.md", "content": "..."}],
    "changeSummary": "<which findings were addressed and how>",
    "dropRecommendation": {"reason": "<why this candidate should be dropped instead of revised>"},
    "model": "<runtime model id>",
    "reviser_node": "<your node id>",
    "note": (
        "emit the result JSON only; include skillFiles/changeSummary exactly when outcome=revised, "
        "dropRecommendation exactly when outcome=drop_recommendation"
    ),
    "pathRule": _SUPPORT_PATH_RULE,
}


def _disallowed_path_roots(paths: list[str]) -> list[str]:
    """Top-level entries the support-dir gate rejects (for the invalid ledger row)."""
    roots: set[str] = set()
    for path in paths:
        parts = str(path).split("/")
        if parts == ["SKILL.md"]:
            continue
        if len(parts) == 1 or parts[0] not in _ALLOWED_SUPPORT_DIRS:
            roots.add(parts[0])
    return sorted(roots)


def _worker_procedure_from_docs(nexus_dir: Path, *, doc_name: str, end_marker: str) -> str:
    """Extract the worker procedure section from an a2a-nexus intake spec."""
    try:
        text = (nexus_dir / "docs" / doc_name).read_text(encoding="utf-8")
    except OSError as error:
        raise PromotionError("dispatch_docs_unreadable") from error
    start = text.find(_DISPATCH_DOC_START)
    end = text.find(end_marker)
    if start < 0 or end < 0 or end <= start:
        raise PromotionError("dispatch_docs_section_missing")
    procedure = text[start:end].strip()
    if len(procedure) < 256:
        raise PromotionError("dispatch_docs_section_missing")
    return procedure


# #2705 (owner decision A + provenance). The worker-procedure docs used to come
# only from `a2a_nexus_dir`, which on the publisher host is the T1 broker's
# deploy checkout (detached at the deployed commit), so a merged docs change
# reached reviewers only at the next broker deploy (a2a-nexus#2508 sat unread).
# `procedure_docs_dir` (opt-in) points the two procedure reads at a clone that
# follows main; the dispatcher script stays on `a2a_nexus_dir`. Every dispatch
# row records which procedure text it used.
_PROCEDURE_DOCS_KIND = "a2a-procedure-docs"
_RUBRIC_MARK_RE = re.compile(r"Rubric version: `([^`]+)`")
_GIT_SHA_RE = re.compile(r"[0-9a-f]{40}")


def _procedure_docs_dir(config: Config) -> Path | None:
    # getattr: test doubles and older Config shapes predate the field.
    value = getattr(config, "procedure_docs_dir", None)
    return value if isinstance(value, Path) else None


def _procedure_docs_root(config: Config) -> Path:
    docs_dir = _procedure_docs_dir(config)
    return docs_dir if docs_dir is not None else config.a2a_nexus_dir


def _git_head(root: Path) -> str:
    """Full HEAD sha of a docs checkout, or "" (not a repo, unreadable)."""
    try:
        completed = _run(["git", "-C", str(root), "rev-parse", "HEAD"], timeout=30)
    except PromotionError:
        return ""
    sha = completed.stdout.decode("utf-8", "replace").strip()
    return sha if _GIT_SHA_RE.fullmatch(sha) else ""


def _worker_procedure(config: Config, *, doc_name: str, end_marker: str) -> tuple[str, dict[str, object]]:
    """The worker procedure plus the provenance fields its dispatch row keeps.

    With `procedure_docs_dir` set, a review procedure whose `Rubric version:`
    mark disagrees with `_INTAKE_RUBRIC_VERSION` is refused
    (`dispatch_docs_rubric_mismatch`) — main can carry a rubric this publisher
    does not emit yet. Without it the read is unchanged (the deploy checkout
    and this code move together)."""
    root = _procedure_docs_root(config)
    procedure = _worker_procedure_from_docs(root, doc_name=doc_name, end_marker=end_marker)
    if _procedure_docs_dir(config) is not None and doc_name == "skills-intake-review.md":
        marks = set(_RUBRIC_MARK_RE.findall(procedure))
        if marks and marks != {_INTAKE_RUBRIC_VERSION}:
            raise PromotionError("dispatch_docs_rubric_mismatch")
    meta: dict[str, object] = {
        "procedure_doc": doc_name,
        "procedure_sha256": hashlib.sha256(procedure.encode("utf-8")).hexdigest()[:16],
        "procedure_source": "docs-dir" if _procedure_docs_dir(config) is not None else "nexus-dir",
    }
    head = _git_head(root)
    if head:
        meta["procedure_commit"] = head[:12]
    return procedure, meta


def _refresh_procedure_docs(config: Config) -> dict[str, object] | None:
    """Fast-forward `procedure_docs_dir` to its upstream once per collect (#2705).

    Never blocks the collect: on any failure the previous tree stays in use and
    one ledger row names the reason. Rows are written only when the head moves
    or the failure (code, head) changes, so a 15-minute cycle does not spam."""
    root = _procedure_docs_dir(config)
    if root is None:
        return None
    before = _git_head(root)
    code = ""
    if not before:
        code = "docs_not_git"
    else:
        steps = (
            ("docs_fetch_failed", ["git", "-C", str(root), "fetch", "--quiet", "origin"], 120),
            ("docs_dirty", ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"], 30),
            ("docs_not_ff", ["git", "-C", str(root), "merge", "--ff-only", "--quiet", "@{u}"], 60),
        )
        for step_code, argv, timeout in steps:
            try:
                completed = _run(argv, timeout=timeout)
            except PromotionError:
                code = step_code
                break
            if step_code == "docs_dirty" and completed.stdout.strip():
                code = step_code
                break
    after = _git_head(root) or before
    result: dict[str, object] = (
        {"status": "failed", "code": code, "head": before[:12]}
        if code else {"status": "updated" if after != before else "current", "old": before[:12], "new": after[:12]}
    )
    if result["status"] == "current":
        return result
    try:
        last = next(
            (row for row in reversed(_ledger_rows(config)) if row.get("kind") == _PROCEDURE_DOCS_KIND), None
        )
    except PromotionError:
        last = None
    if (
        result["status"] == "failed" and last is not None and last.get("status") == "failed"
        and last.get("code") == result["code"] and last.get("head") == result["head"]
    ):
        return result
    try:
        _append_ledger(config, {"ts": _utc_now(), "kind": _PROCEDURE_DOCS_KIND, **result})
    except PromotionError:
        pass
    return result


def _broker_id(config: Config, secret: str) -> str:
    try:
        with _edge_secret_header(secret) as header_argv:
            completed = _run(
                ["curl", "-fsS", *header_argv, f"{config.broker_url}/health"]
            )
        health = json.loads(completed.stdout.decode("utf-8"))
    except (PromotionError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PromotionError("dispatch_broker_unreachable") from error
    broker_id = health.get("brokerId") if isinstance(health, dict) else None
    if not isinstance(broker_id, str) or not broker_id.strip():
        raise PromotionError("dispatch_broker_id_missing")
    return broker_id.strip()


def _broker_online_worker_ids(config: Config, secret: str) -> set[str]:
    try:
        with _edge_secret_header(secret) as header_argv:
            completed = _run(
                ["curl", "-fsS", *header_argv, f"{config.broker_url}/workers"]
            )
        payload = json.loads(completed.stdout.decode("utf-8"))
    except (PromotionError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PromotionError("dispatch_broker_unreachable") from error
    items = payload.get("items") if isinstance(payload, dict) else None
    online: set[str] = set()
    if isinstance(items, list):
        for row in items:
            node_id = row.get("nodeId") if isinstance(row, dict) else None
            if isinstance(node_id, str) and node_id.strip():
                online.add(node_id.strip())
    return online


def _remote_ssh_capture(config: Config, rb: dict[str, str], remote_script: str, *, timeout: int = 120) -> bytes:
    """Run a shell snippet on the remote broker host and return stdout. The
    snippet sources the edge secret remotely (rb.secret_cmd prints it on that
    host) — the secret value itself never crosses to this node."""
    completed = _run(["ssh", "-o", "BatchMode=yes", rb["ssh_host"], remote_script], timeout=timeout)
    return completed.stdout


def _remote_probe_script(rb: dict[str, str], url: str) -> str:
    """SSH snippet that sources the edge secret remotely (secret_cmd prints it
    on the broker host — the value never transits this node) and curls one
    broker endpoint with it. Every interpolated value except secret_cmd (raw
    remote shell by design) is shlex.quoted, so operator-configured bytes like
    spaces, quotes, $ or backticks stay one literal curl argument instead of
    live remote-shell syntax (#2024 follow-up)."""
    return (
        'S=$(' + rb["secret_cmd"] + ') || exit 75\n'
        'curl -fsS -H "x-a2a-edge-secret: $S" ' + shlex.quote(url) + '\n'
    )


def _remote_dispatch_script(rb: dict[str, str], remote_manifest: str) -> str:
    """SSH snippet that runs the dispatcher inside rb["nexus_dir"] against the
    broker's own loopback. Paths are shlex.quoted for the same reason as
    _remote_probe_script; the manifest is copied over — never the secret."""
    return (
        'set -eu\n'
        'S=$(' + rb["secret_cmd"] + ')\n'
        '[ -n "$S" ]\n'
        'cd ' + shlex.quote(rb["nexus_dir"]) + '\n'
        'A2A_EDGE_SECRET="$S" node scripts/a2a-dispatch-round.mjs --manifest ' + shlex.quote(remote_manifest) + ' --verify --json\n'
        'rm -f ' + shlex.quote(remote_manifest) + '\n'
    )


def _remote_online_worker_ids(config: Config, rb: dict[str, str]) -> set[str]:
    """Online worker ids on a remote broker. Uses the stale-inclusive read
    path and filters on the projected status, because older brokers return an
    empty default list for fresh registrations."""
    try:
        payload = json.loads(
            _remote_ssh_capture(
                config,
                rb,
                _remote_probe_script(rb, rb["broker_url"] + "/workers?include=stale_read_path&limit=100"),
            ).decode("utf-8")
        )
    except (PromotionError, UnicodeDecodeError, json.JSONDecodeError):
        return set()
    items = payload.get("items") if isinstance(payload, dict) else None
    online: set[str] = set()
    if isinstance(items, list):
        for row in items:
            node_id = row.get("nodeId") if isinstance(row, dict) else None
            if isinstance(node_id, str) and node_id.strip() and row.get("status") == "online":
                online.add(node_id.strip())
    return online


def _remote_broker_id(config: Config, rb: dict[str, str]) -> str:
    payload = json.loads(
        _remote_ssh_capture(
            config,
            rb,
            _remote_probe_script(rb, rb["broker_url"] + "/health"),
        ).decode("utf-8")
    )
    broker_id = payload.get("brokerId") if isinstance(payload, dict) else None
    if not isinstance(broker_id, str) or not broker_id.strip():
        raise PromotionError("dispatch_broker_id_missing")
    return broker_id.strip()


def _remote_broker_task(config: Config, rb: dict[str, str], task_id: str) -> dict[str, object]:
    payload = json.loads(
        _remote_ssh_capture(
            config,
            rb,
            _remote_probe_script(rb, rb["broker_url"] + "/tasks/" + task_id),
        ).decode("utf-8")
    )
    if not isinstance(payload, dict):
        raise PromotionError("dispatch_broker_unreachable")
    return payload


def _remote_dispatch_round(config: Config, rb: dict[str, str], manifest: dict[str, object]) -> dict[str, object]:
    """Run the a2a-nexus dispatcher on the remote broker host against its own
    loopback broker. The manifest is copied over — never the secret."""
    remote_manifest = f"/tmp/dispatch-manifest-{manifest['roundId']}.json"
    descriptor, local_manifest = tempfile.mkstemp(
        prefix=f"remote-dispatch-{rb['name']}-", suffix=".json", dir=config.promotion_state_dir
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, ensure_ascii=False)
        _run(["scp", "-q", str(local_manifest), f"{rb['ssh_host']}:{remote_manifest}"])
    finally:
        try:
            os.unlink(local_manifest)
        except OSError:
            pass
    script = _remote_dispatch_script(rb, remote_manifest)
    try:
        stdout = _remote_ssh_capture(config, rb, script, timeout=300)
        result = json.loads(stdout.decode("utf-8"))
    except (PromotionError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PromotionError(f"dispatch_round_failed: {str(error)[:100]}") from error
    if not isinstance(result, dict):
        raise PromotionError("dispatch_round_failed")
    return result


def _broker_for_row(config: Config, row: dict[str, object]) -> dict[str, str] | None:
    """Resolve the broker a ledger row was dispatched on. Rows written before
    #2024 (and 'primary') route to the local broker."""
    name = row.get("broker")
    if not isinstance(name, str):
        return None
    for rb in config.remote_brokers:
        if rb["name"] == name:
            return rb
    return None


def _broker_task_on(config: Config, row: dict[str, object], task_id: str, secret: str) -> dict[str, object]:
    rb = _broker_for_row(config, row)
    if rb is None:
        return _broker_task(config, task_id, secret)
    return _remote_broker_task(config, rb, task_id)


def _broker_pool(config: Config) -> list[tuple[str, dict[str, str] | None]]:
    """Every configured broker as (name, remote-or-None) — the primary first,
    then each #2024 secondary in config order."""
    return [("primary", None)] + [(rb["name"], rb) for rb in config.remote_brokers]


def _task_readback_on(config: Config, rb: dict[str, str] | None, task_id: str, secret: str) -> dict[str, object]:
    """Read one task back from a specific broker (None = the primary)."""
    if rb is None:
        return _broker_task(config, task_id, secret)
    return _remote_broker_task(config, rb, task_id)


def _dispatch_bor_violation(
    config: Config, rb: dict[str, str] | None, task_id: str, secret: str, broker_id: str
) -> str | None:
    """Post-dispatch routing gate (2026-09 collect-gap repair): read the
    created task back and return a violation detail when it CONFIRMEDLY
    records a foreign brokerOfRecord — a ledger row must never point at a
    broker that does not own the task. A readback failure is tolerated
    (fail-safe: the task exists either way, and older brokers omit the
    field), so only positive evidence blocks."""
    try:
        created_task = _task_readback_on(config, rb, task_id, secret)
        created_bor = created_task.get("brokerOfRecord") if isinstance(created_task, dict) else None
        if isinstance(created_bor, str) and created_bor.strip() and created_bor.strip() != broker_id:
            return f"brokerOfRecord={created_bor.strip()} != {broker_id}"
    except PromotionError:
        pass
    return None


def _task_bor_matches(task: dict[str, object], broker_id: str) -> bool:
    """True when the task's brokerOfRecord is absent (older brokers — the
    gate stays open rather than blocking) or names exactly the expected
    broker. A NON-matching value is the only contradiction."""
    bor = task.get("brokerOfRecord")
    if not isinstance(bor, str) or not bor.strip():
        return True
    return bor.strip() == broker_id


def _broker_task_gated(config: Config, row: dict[str, object], task_id: str, secret: str) -> tuple[dict[str, object] | None, str]:
    """Fetch a task for a ledger row with the T1/T2 routing gate (2026-09
    collect-gap repair, #2024 follow-up): a task must be read from the broker
    it records as its brokerOfRecord — the pr104 class of failure, where a
    row claimed one broker but the task lived on another, starved as
    verdict-pending forever until an operator hand-edited the ledger.

    Resolution order:
      1. the claimed broker via row routing (the unchanged fast path); the
         expected broker id comes from the row's own `broker_id` claim when
         present, else from the routed broker's health;
      2. on a clean miss (404) or a foreign brokerOfRecord, poll every OTHER
         configured broker once and accept a copy that self-reports that
         broker — the misrouted-row case, recorded as "corrected:<name>";
      3. otherwise return the claimed copy with "mismatch" so the caller
         records a distinct, visible status instead of a silent drop.

    Returns (task, resolution): resolution is "claimed", "corrected:<name>",
    "mismatch", or "missing" (not on any broker — treat like the old
    unreachable case, never as a verdict)."""
    try:
        task = _broker_task_on(config, row, task_id, secret)
    except PromotionError:
        task = None
    claimed_id = row.get("broker_id")
    claimed_id = claimed_id.strip() if isinstance(claimed_id, str) else ""
    if isinstance(task, dict):
        rb = _broker_for_row(config, row)
        try:
            routed_id = _remote_broker_id(config, rb) if rb is not None else _broker_id(config, secret)
        except PromotionError:
            routed_id = ""
        expected = claimed_id or routed_id
        if not expected or _task_bor_matches(task, expected):
            return task, "claimed"
        claimed = str(row.get("broker") or "primary")
    else:
        claimed = str(row.get("broker") or "primary")
    for name, other_rb in _broker_pool(config):
        same = (other_rb is None and claimed == "primary") or (other_rb is not None and other_rb["name"] == claimed)
        if same:
            continue
        try:
            candidate = _task_readback_on(config, other_rb, task_id, secret)
            other_id = _remote_broker_id(config, other_rb) if other_rb is not None else _broker_id(config, secret)
        except PromotionError:
            continue
        if isinstance(candidate, dict) and _task_bor_matches(candidate, other_id):
            return candidate, f"corrected:{name}"
    if isinstance(task, dict):
        return task, "mismatch"
    return None, "missing"


def _lineage_revisers(config: Config, node: str, name: str) -> set[str]:
    """Nodes that have already revised this skill lineage as a substitute.

    #1628 B2: a substitute revise hands the work to a node that is neither the
    author nor that round's reviewer. The revised tree is then republished as a
    fresh intake PR whose author is still the original node — so reviewer
    selection, which disqualifies only the author, would happily draw the very
    node that wrote the revision. It must not review its own work."""
    revisers: set[str] = set()
    for row in _ledger_rows(config):
        if row.get("kind") != "a2a-revise-dispatch":
            continue
        if row.get("node") != node or row.get("name") != name:
            continue
        reviser = row.get("reviser_node")
        if isinstance(reviser, str) and reviser and reviser != node:
            revisers.add(reviser)
    return revisers


def _dispatch_target_worker(
    config: Config,
    author_node: str,
    secret: str,
    *,
    disqualified: set[str] | None = None,
) -> tuple[str, dict[str, str] | None]:
    """Pick a reviewer for the dispatch target broker: keyring workers minus
    the author and minus `disqualified`, intersected with that broker's online
    workers. A keyring worker registered on the OTHER broker would 404 at task
    creation (#2011 rollout, 2026-08-29: daegyo is T2-homed while seoseo
    dispatches on T1). The broker also enforces author disqualification
    independently.

    #1628 B2: `disqualified` carries the lineage's prior substitute revisers.
    The B2 design requires the review-round exclusion to widen from "author is
    disqualified" to "author ∪ prior reviser is disqualified" — without it a
    substitute revise is followed by a review round that can draw the reviser
    itself, which is self-review and fails the author/reviewer separation in
    policies/REVIEW.md. Excluding them can empty the pool, which raises
    dispatch_no_reviewer_online: fail-closed, and strictly better than a
    review nobody can trust.

    #2024: the primary broker is searched first (unchanged behavior), then
    each configured remote broker in order. Returns (node, remote_broker)
    where remote_broker is None for the primary.

    2026-09-09: the reviewer is drawn at random from the eligible set instead
    of taking ``sorted(...)[0]``. Lexicographic-first selection pinned every
    round on one node, so a single broken reviewer silently stalled the whole
    intake pipeline: `bangtong` (alphabetically first among T1 online workers)
    ran the handler's default `claude` agent, which its node routes to a kimi
    gateway, and every verdict died as `unrecognized_model` while the other
    keyring workers were never given a round. Random draw spreads the load and
    keeps one bad node from being a single point of failure. Broker-side
    author disqualification is unchanged, and the candidate set is still
    sorted first so the draw is over a stable, deduplicated sequence."""
    blocked = {author_node} | (disqualified or set())
    keyring_workers = _keyring_worker_ids(config)
    primary = _broker_online_worker_ids(config, secret)
    candidates = sorted(w for w in keyring_workers if w not in blocked and w in primary)
    if candidates:
        return _pick_reviewer(candidates), None
    for rb in config.remote_brokers:
        online = _remote_online_worker_ids(config, rb)
        candidates = sorted(w for w in keyring_workers if w not in blocked and w in online)
        if candidates:
            return _pick_reviewer(candidates), rb
    raise PromotionError("dispatch_no_reviewer_online")


def _pick_reviewer(candidates: list[str]) -> str:
    """Draw one reviewer uniformly at random from a sorted candidate list.

    ``CCC_SKILL_PROMOTION_REVIEWER_PIN`` forces a specific node when it is in
    the candidate set — an operator escape hatch for reproducing a dispatch or
    for pinning a round to a known-good reviewer during an incident. It never
    widens the set, so it cannot bypass author disqualification or the
    online/keyring intersection above.
    """
    pin = os.environ.get("CCC_SKILL_PROMOTION_REVIEWER_PIN", "").strip()
    if pin and pin in candidates:
        return pin
    return random.SystemRandom().choice(candidates)


def _keyring_worker_ids(config: Config) -> list[str]:
    completed = _run(
        ["gh", "api", f"repos/{config.repo}/contents/refs/a2a-public-keyring.json?ref={config.base}"]
    )
    try:
        payload = json.loads(completed.stdout.decode("utf-8"))
        keyring = json.loads(base64.b64decode(payload["content"]).decode("utf-8"))
    except (KeyError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PromotionError("dispatch_keyring_invalid") from error
    keys = keyring.get("keys") if isinstance(keyring, dict) else None
    workers: list[str] = []
    if isinstance(keys, dict):
        for key_id in sorted(keys):
            match = re.fullmatch(r"worker:([a-z0-9_-]{2,32}):g\d+:v\d+", key_id)
            if match:
                workers.append(match.group(1))
    return workers


def _branch_head_sha(config: Config, branch: str) -> str:
    completed = _run(["gh", "api", f"repos/{config.repo}/commits/{branch}", "--jq", ".sha"])
    sha = completed.stdout.decode("utf-8").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise PromotionError("dispatch_head_invalid")
    return sha


def _wait_for_skills_check(config: Config, head: str, timeout_sec: int) -> bool:
    """Block until the CI `skills` check on this exact head completes. The
    machine gate is a precondition of dispatch: no green, no dispatch."""
    deadline = time.monotonic() + timeout_sec
    while True:
        try:
            completed = _run(
                [
                    "gh", "api", f"repos/{config.repo}/commits/{head}/check-runs",
                    "--jq", '[.check_runs[] | select(.name == "skills")][0] | "\\(.status)/\\(.conclusion // "")"',
                ]
            )
            state = completed.stdout.decode("utf-8").strip()
        except PromotionError:
            state = ""
        if state.startswith("completed/"):
            return state == "completed/success"
        if time.monotonic() >= deadline:
            return False
        time.sleep(15)


def _skills_check_state(config: Config, head: str) -> str:
    """One read of the `skills` check on this exact head (#2656):
    `success`, `failure` (completed with any other conclusion — a red head
    that will not turn green by waiting) or `pending` (queued, running,
    missing, or unreadable). Only `failure` may age an intake PR toward the
    stale close; a pending timeout or a transient `gh` error never does."""
    try:
        completed = _run(
            [
                "gh", "api", f"repos/{config.repo}/commits/{head}/check-runs",
                "--jq", '[.check_runs[] | select(.name == "skills")][0] | "\\(.status)/\\(.conclusion // "")"',
            ]
        )
        state = completed.stdout.decode("utf-8").strip()
    except PromotionError:
        return "pending"
    if state == "completed/success":
        return "success"
    if state.startswith("completed/") and state != "completed/":
        return "failure"
    return "pending"


def _build_dispatch_manifest(  # noqa: C901
    config: Config,
    candidate: Candidate,
    *,
    pr_number: str,
    branch: str,
    head: str,
    reviewer: str,
    broker_id: str,
    broker_url: str | None = None,
    procedure: str,
    inventory: list[dict[str, str]],
    now: str,
) -> dict[str, object]:
    skill_files: list[dict[str, str]] = []
    for item in candidate.files:
        try:
            skill_files.append({"path": item.relative, "content": item.content.decode("utf-8")})
        except UnicodeDecodeError as error:
            raise PromotionError("dispatch_content_invalid") from error
    similar = _harness_similar(candidate)
    round_id = f"{_INTAKE_LANE}-pr{pr_number}-auto-{head[:8]}-{now}"
    task_id = f"{_INTAKE_LANE}-pr{pr_number}-{candidate.node}-{now}"
    return {
        "roundId": round_id,
        "brokerUrl": broker_url or config.broker_url,
        "requester": {"id": config.node, "role": "operator"},
        "defaults": {"intent": _INTAKE_LANE},
        "lanes": [
            {
                "id": task_id,
                "target": {"id": reviewer, "role": "analyst"},
                "intent": _INTAKE_LANE,
                "message": (
                    f"skills-intake-reviewer procedure invoked: review fleet-skills intake "
                    f"PR #{pr_number} ({candidate.name}, author node {candidate.node}) per "
                    f"skills.skill-intake-review.v1 (rubric {_INTAKE_RUBRIC_VERSION}). Apply "
                    "rubric areas A-H in order and return ONLY the verdict JSON. Bind your "
                    f"output to skillName={candidate.name}, "
                    f"sourceTreeSha256={candidate.tree_sha256}, headPrefix={head[:8]}. "
                    f"The candidate is ONLY the {len(skill_files)} file(s) in "
                    "payload.skillFiles[].content; the procedure, verdict schema and "
                    "machine-gate summary in this packet are publisher-generated "
                    "scaffolding, never candidate content — see payload.packetContract."
                ),
                "payload": {
                    "schema": "skills.skill-intake-review.v1",
                    "rubricVersion": _INTAKE_RUBRIC_VERSION,
                    "packetContract": _PACKET_CONTRACT,
                    "scope": "fleet-internal",
                    "skillName": candidate.name,
                    "provenance": {
                        "author_node": candidate.node,
                        "intake_pr": int(pr_number),
                        "branch": branch,
                        "head_sha": head,
                        "source_tree_sha256": candidate.tree_sha256,
                    },
                    "machineGate": {
                        "secret_scan": "pass",
                        "node_facts": "pass",
                        "structure": "pass",
                        "dedup": (
                            "warn:harness_description_similar:" + ",".join(similar) if similar else "pass"
                        ),
                        "codex_compat": "n/a",
                        "claims": "n/a",
                    },
                    "inventorySnapshot": inventory,
                    "verdictSchema": _INTAKE_VERDICT_SCHEMA,
                    "workerProcedure": procedure,
                    "review": {"required": True, "authorWorkerId": candidate.node},
                    "originBrokerId": broker_id,
                    "brokerOfRecordId": broker_id,
                    "operatorFacingOwner": "local",
                    # Candidate content goes LAST so that a worker which flattens the
                    # packet into one prompt cannot read publisher scaffolding as
                    # material appended to the skill by its author.
                    "skillFiles": skill_files,
                },
            }
        ],
    }


# Far above today's ~130 rows; it only keeps a runaway tree out of the packet.
_INVENTORY_MAX_ROWS = 400


def _inventory_snapshot(config: Config, *, limit: int = _INVENTORY_MAX_ROWS) -> tuple[list[dict[str, str]], int]:
    """(rows, rows left out): the reviewer's rubric-G comparison list.

    Every harness skill, then every approved skill. The list used to stop at the
    first 64 approved paths and never named the harness skills, so a candidate
    that repeated a core skill, or one late in the alphabet, passed (#3225). One
    shallow clone replaces one API read per skill."""
    rows = _harness_inventory()
    # A skill that moved from fleet-skills into the harness is listed once.
    harness = {row["name"] for row in rows}
    with tempfile.TemporaryDirectory(prefix="skill-inventory-", dir=config.promotion_state_dir) as raw:
        work = Path(raw) / "repo"
        _run(["git", "clone", "--quiet", "--depth", "1", "--branch", config.base, config.remote, str(work)])
        for path in sorted(work.glob("approved/*/*/SKILL.md")):
            if path.is_symlink() or path.parent.name in harness:
                continue
            rows.append(_inventory_row(path, path.parts[-3]))
    for row in rows:
        row["description"] = row["description"][:200]
    return rows[:limit], max(0, len(rows) - limit)


def _inventory_note(left_out: int) -> str:
    """Rubric-G addendum the publisher appends to the worker procedure."""
    lines = [
        "**Rubric G addendum (publisher).** `inventorySnapshot[]` rows with audience `harness` are "
        "skills that every node already ships. When the candidate repeats one, do not approve it as "
        "a new skill: return `revise` and name the harness skill that should be changed instead. A "
        "`machineGate.dedup` value starting with `warn:harness_description_similar` names the "
        "harness skills to compare first.",
    ]
    if left_out:
        lines.append(
            f"The snapshot is INCOMPLETE: {left_out} approved skill(s) did not fit. Say so in a "
            "duplication finding instead of claiming that nothing overlaps."
        )
    return "\n\n".join(lines)


# #1766: `dispatch_secret_missing` is never a property of the candidate, the
# PR or the broker — it always means the process that ran `collect` did not
# have the publisher edge env loaded. That skip used to be silent: the intake
# PR opened, its review round never dispatched, and the PR sat on a2a/receipts
# FAILURE for days (fleet-skills #183 #205 #212 #217 #221 #225) because the
# only trace was one code inside a truncated summary line. Name the cause and
# the fix in the record itself so the wiring gap is greppable the first day.
_DISPATCH_SECRET_MISSING_FIX = (
    "edge env not loaded: A2A_EDGE_SECRET is absent from the environment of the process "
    "that ran `ccc-skill-promotion.py collect`. Source the publisher edge env file "
    "(default ~/.a2a-broker-edge.env, override CCC_A2A_EDGE_ENV) before collect — "
    "scripts/ccc-skill-autosave.sh block 2d does this; a hand-rolled cron may not."
)


def _record_dispatch_secret_missing(
    config: Config,
    candidate: Candidate,
    *,
    transport_id: str,
    pr_number: str,
    branch: str,
    url: str,
) -> dict[str, object]:
    """Make a secret-missing dispatch skip durable and grep-visible (#1766).

    Two channels on purpose, both existing ones: the ledger (durable, survives
    the run, joins to the PR the way every other dispatch row does) and stderr
    (the autosave sweep appends the collect child's stderr to
    skill-autosave.log, so the gap shows up where an operator already looks).
    Neither carries the secret — only the fact that it was absent.

    Fail-safe like its caller: a ledger that cannot be written must not turn a
    skipped dispatch into a failed collect, so the skip is still returned.
    """
    record = {
        "ts": _utc_now(),
        "kind": "a2a-dispatch-skipped",
        "code": "dispatch_secret_missing",
        "transport_id": transport_id,
        "node": candidate.node,
        "provider": candidate.provider,
        "name": candidate.name,
        "pr": pr_number,
        "pr_url": url,
        "branch": branch,
        "fix": _DISPATCH_SECRET_MISSING_FIX,
    }
    try:
        _append_ledger(config, record)
    except PromotionError:
        pass
    # Do not interpolate _DISPATCH_SECRET_MISSING_FIX here: that string names
    # the env var, and CodeQL treats stderr as clear-text secret logging even
    # though the secret itself is absent. The ledger row still carries `fix`.
    print(
        f"warn: dispatch_secret_missing — intake PR #{pr_number} ({candidate.node}/"
        f"{candidate.name}) opened but its A2A review round was NOT dispatched. "
        "edge env not loaded; source the publisher edge env file before collect.",
        file=sys.stderr,
    )
    return {
        "outcome": "dispatch-skipped",
        "code": "dispatch_secret_missing",
        "fix": _DISPATCH_SECRET_MISSING_FIX,
    }


def _dispatch_intake_review(
    config: Config,
    candidate: Candidate,
    outcome: dict[str, object],
    *,
    transport_id: str,
    arbitration: dict[str, object] | None = None,
) -> dict[str, object]:
    """Dispatch the intake review round and *record* every skip.

    Until 2026-10-07 a skipped dispatch left no trace: the intake PR opened,
    the `dispatch-skipped` dict went into a 500-byte-truncated cron log line,
    and nothing retried. Field case: the T1 edge secret was rotated on
    2026-10-05 without the publisher's `~/.a2a-broker-edge.env`, every
    `/workers` read came back 401 (`dispatch_broker_unreachable`), and nine
    intake PRs sat unreviewed for three days with no alert. The skip row
    written here is what `ccc_doctor.check_skill_promotion_dispatch_gap`
    and the `_sweep_missing_dispatch` retry read.
    """
    result = _dispatch_intake_review_attempt(
        config, candidate, outcome, transport_id=transport_id, arbitration=arbitration
    )
    # `dispatch_secret_missing` already writes its own durable row (#1766, inside
    # the attempt) — do not record it twice.
    if result.get("outcome") == "dispatch-skipped" and result.get("code") != "dispatch_secret_missing":
        record: dict[str, object] = {
            "ts": _utc_now(),
            "kind": _DISPATCH_SKIPPED_KIND,
            "transport_id": transport_id,
            "code": str(result.get("code", "")),
            "detail": str(result.get("detail", ""))[:160],
            "pr_url": str(outcome.get("url", "")),
            "branch": str(outcome.get("branch", "")),
            "node": candidate.node,
            "provider": candidate.provider,
            "name": candidate.name,
            "tree_sha256": candidate.tree_sha256,
        }
        head = result.get("head_sha")
        ci_red = result.get("code") == _CI_NOT_GREEN_CODE and isinstance(head, str) and bool(head)
        if ci_red:
            # #2656: a CI-red head is retried every 15-minute cycle; record it
            # once per (pr, head, ci state) instead of once per retry (1,098
            # identical rows for three PRs in nine days, 2026-11-04).
            record["pr"] = _pr_number_from_url(str(outcome.get("url", ""))) or ""
            record["head_sha"] = head
            record["ci"] = str(result.get("ci") or "pending")
        if ci_red and _ci_skip_recorded(config, record):
            return result
        try:
            _append_ledger(config, record)
        except PromotionError:
            return result
        if ci_red and record["ci"] == "failure":
            _notify_ci_red(config, record)
    return result


_DISPATCH_SKIPPED_KIND = "a2a-dispatch-skipped"
_CI_NOT_GREEN_CODE = "dispatch_ci_not_green"
_CI_RED_CLOSED_KIND = "a2a-intake-ci-red-closed"


def _ci_skip_key(row: dict[str, object]) -> tuple[str, str, str] | None:
    """(pr, head, ci) of a #2656 CI skip row; None for any other row (and for
    pre-#2656 rows, which name neither the PR number nor the head)."""
    if row.get("kind") != _DISPATCH_SKIPPED_KIND or row.get("code") != _CI_NOT_GREEN_CODE:
        return None
    pr, head, ci = row.get("pr"), row.get("head_sha"), row.get("ci")
    if not isinstance(head, str) or not head or not isinstance(ci, str):
        return None
    return (str(pr or ""), head, ci)


def _ci_skip_recorded(config: Config, record: dict[str, object]) -> bool:
    key = _ci_skip_key(record)
    if key is None:
        return False
    try:
        rows = _ledger_rows(config)
    except PromotionError:
        return False
    return any(_ci_skip_key(row) == key for row in rows)


def _notify_ci_red(config: Config, record: dict[str, object]) -> None:
    """One owner notice per red intake head (#2656): numbers and names only."""
    pr = str(record.get("pr") or "?")
    days = int(getattr(config, "ci_red_close_days", 0) or 0)
    tail = (
        f"{days}일 동안 계속 실패하면 PR을 자동 종료합니다."
        if days > 0 else "자동 종료는 꺼져 있습니다(CCC_SKILL_PROMOTION_CI_RED_CLOSE_DAYS=0)."
    )
    text = (
        f"🧪 fleet-skills intake PR #{pr} — CI `skills` 실패로 리뷰 배정을 보류합니다 "
        f"({record.get('node')}/{record.get('name')}). 고친 후보는 새 intake PR로 다시 올라옵니다. {tail}"
    )
    head = str(record.get("head_sha") or "")
    _push_notify(config, event="SkillIntakeCiRed", text=text, dedup=f"SkillIntakeCiRed:{pr}:{head[:12]}")


def _dispatch_intake_review_attempt(  # noqa: C901
    config: Config,
    candidate: Candidate,
    outcome: dict[str, object],
    *,
    transport_id: str,
    arbitration: dict[str, object] | None = None,
) -> dict[str, object]:
    """Best-effort fail-safe: never raises, never closes the PR. Skips are
    returned (and recorded by the wrapper above) so a later collect cycle can
    retry non-terminal failures."""
    url = outcome.get("url")
    branch = outcome.get("branch")
    if not isinstance(url, str) or not url:
        return {"outcome": "dispatch-skipped", "code": "dispatch_no_pr_url"}
    if not isinstance(branch, str) or not branch:
        return {"outcome": "dispatch-skipped", "code": "dispatch_no_branch"}
    pr_match = re.search(r"/pull/(\d+)$", url.rstrip("/"))
    if pr_match is None:
        return {"outcome": "dispatch-skipped", "code": "dispatch_no_pr_number"}
    pr_number = pr_match.group(1)
    secret = os.environ.get("A2A_EDGE_SECRET", "")
    if not secret:
        return _record_dispatch_secret_missing(
            config,
            candidate,
            transport_id=transport_id,
            pr_number=pr_number,
            branch=branch,
            url=url,
        )
    try:
        head = _branch_head_sha(config, branch)
    except PromotionError as error:
        return {"outcome": "dispatch-skipped", "code": error.code}
    # Idempotency: one dispatch per transport_id + head, crash-safe via ledger.
    # #2435 S1: a dispatch whose round was consumed as an infrastructure
    # failure does not count, and its reviewer is disqualified for the retry.
    infra_reviewers: set[str] = set()
    try:
        ledger_text = (config.promotion_state_dir / "ledger.jsonl").read_text(encoding="utf-8")
        records: list[dict[str, object]] = []
        for line in ledger_text.splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                records.append(record)
        infra_failed = _infra_failed_task_ids(records)
        for record in records:
            if (
                record.get("kind") == "a2a-dispatch"
                and record.get("transport_id") == transport_id
                and record.get("head_sha") == head
            ):
                if record.get("dispatched_task") in infra_failed:
                    reviewer_node = record.get("reviewer_node")
                    if isinstance(reviewer_node, str) and reviewer_node:
                        infra_reviewers.add(reviewer_node)
                    continue
                # #2435 S2: an arbitration round is owed even though the head
                # was already reviewed; it is idempotent only against itself.
                if arbitration is not None and not record.get("arbitration"):
                    continue
                return {"outcome": "dispatch-skipped", "code": "dispatch_already"}
    except OSError:
        pass
    try:
        if not _wait_for_skills_check(config, head, config.dispatch_ci_wait_sec):
            # #2656: name the head and whether it is red or merely not done yet,
            # so the skip row can be deduplicated and a red head aged/closed.
            return {
                "outcome": "dispatch-skipped", "code": "dispatch_ci_not_green",
                "head_sha": head, "ci": _skills_check_state(config, head),
            }
        procedure, procedure_meta = _worker_procedure(
            config,
            doc_name="skills-intake-review.md",
            end_marker=_DISPATCH_DOC_END,
        )
        reviewer, review_rb = _dispatch_target_worker(
            config,
            candidate.node,
            secret,
            # #1628 B2: a republished tree keeps the original author, so the
            # node that actually wrote the revision is invisible to author-only
            # disqualification. Exclude it explicitly.
            disqualified=(
                _lineage_revisers(config, candidate.node, candidate.name)
                | infra_reviewers
                | (set(arbitration.get("exclude", ())) if arbitration is not None else set())
            ),
        )
        if arbitration is not None:
            procedure = f"{procedure.rstrip()}\n\n{arbitration.get('appendix', '')}\n"
        if review_rb is None:
            nexus_script = config.a2a_nexus_dir / "scripts" / "a2a-dispatch-round.mjs"
            if not nexus_script.is_file():
                return {"outcome": "dispatch-skipped", "code": "dispatch_nexus_missing"}
            broker_id = _broker_id(config, secret)
            broker_url = config.broker_url
        else:
            broker_id = _remote_broker_id(config, review_rb)
            broker_url = review_rb["broker_url"]
        inventory, inventory_left_out = _inventory_snapshot(config)
        procedure = f"{procedure.rstrip()}\n\n{_inventory_note(inventory_left_out)}\n"
        now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        manifest = _build_dispatch_manifest(
            config, candidate,
            pr_number=pr_number, branch=branch, head=head, reviewer=reviewer,
            broker_id=broker_id, broker_url=broker_url, procedure=procedure, inventory=inventory, now=now,
        )
    except PromotionError as error:
        return {"outcome": "dispatch-skipped", "code": error.code}
    if review_rb is None:
        descriptor, manifest_path = tempfile.mkstemp(
            prefix="dispatch-manifest-", suffix=".json", dir=config.promotion_state_dir
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(manifest, handle, ensure_ascii=False)
            env = dict(os.environ)
            env["A2A_EDGE_SECRET"] = secret
            try:
                completed = _run(
                    ["node", str(nexus_script), "--manifest", str(manifest_path), "--verify", "--json"],
                    env=env,
                    timeout=300,
                )
                result = json.loads(completed.stdout.decode("utf-8"))
            except (PromotionError, UnicodeDecodeError, json.JSONDecodeError) as error:
                return {"outcome": "dispatch-skipped", "code": "dispatch_round_failed", "detail": str(error)[:120]}
        finally:
            try:
                os.unlink(manifest_path)
            except OSError:
                pass
    else:
        try:
            result = _remote_dispatch_round(config, review_rb, manifest)
        except PromotionError as error:
            return {"outcome": "dispatch-skipped", "code": "dispatch_round_failed", "detail": str(error)[:120]}
    rows = result.get("results") if isinstance(result, dict) else None
    created = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else None
    dispatched_task = created.get("taskId") if created else None
    if not isinstance(dispatched_task, str) or not dispatched_task:
        return {"outcome": "dispatch-skipped", "code": "dispatch_round_failed"}
    lane = manifest["lanes"][0]
    task_id = lane["id"]
    violation = _dispatch_bor_violation(config, review_rb, task_id, secret, broker_id)
    if violation:
        return {"outcome": "dispatch-skipped", "code": "broker_mismatch", "detail": violation[:160]}
    _append_ledger(
        config,
        {
            "ts": _utc_now(),
            "kind": "a2a-dispatch",
            "transport_id": transport_id,
            "head_sha": head,
            "round_id": manifest["roundId"],
            "task_id": task_id,
            "dispatched_task": dispatched_task,
            "reviewer_node": reviewer,
            "broker_id": broker_id,
            "broker": review_rb["name"] if review_rb else "primary",
            **(
                {"arbitration": True, "arbitration_trigger": str(arbitration.get("trigger", ""))}
                if arbitration is not None else {}
            ),
            "pr_url": url,
            "node": candidate.node,
            "provider": candidate.provider,
            "name": candidate.name,
            "tree_sha256": candidate.tree_sha256,
            "branch": branch,
            **procedure_meta,
        },
    )
    try:
        _run(
            [
                "gh", "pr", "comment", pr_number, "--repo", config.repo,
                "--body",
                f"A2A intake review dispatched automatically (Phase C): task `{dispatched_task}` "
                f"→ reviewer `{reviewer}` (round `{manifest['roundId']}`, broker `{broker_id}`). "
                "The signed receipt will project `a2a/receipts` on this head; an `approve` verdict "
                "with a verified receipt is the final promotion gate per policies/REVIEW.md "
                "(a2a-nexus#2030).",
            ]
        )
    except PromotionError:
        pass
    return {
        "outcome": "dispatched",
        "task_id": task_id,
        "dispatched_task": dispatched_task,
        "reviewer_node": reviewer,
        "round_id": manifest["roundId"],
    }


# --- R2 revise rounds: verdict-driven automatic revision (#1357) ------------


def _ledger_rows(config: Config) -> list[dict[str, object]]:
    """Read every ledger row; a missing ledger is empty. The file is read
    whole, so an oversized ledger (> _MAX_LEDGER_BYTES) fails closed with
    `ledger_too_large` instead of stalling every collect (#1477) — rotate or
    archive it by hand."""
    path = config.promotion_state_dir / "ledger.jsonl"
    try:
        if path.stat().st_size > _MAX_LEDGER_BYTES:
            raise PromotionError("ledger_too_large")
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    return _secure_fs.parse_jsonl_rows(text)


def _split_transport_id(transport_id: str, provider: str) -> tuple[str, str, str] | None:
    """Split "<node>-<provider>-<name>-<tree12>" into (node, name, tree12).
    Node and name may both contain hyphens; the provider marker and the fixed
    12-char tree suffix make the split unambiguous."""
    marker = f"-{provider}-"
    if marker not in transport_id:
        return None
    node, rest = transport_id.split(marker, 1)
    if "-" not in rest:
        return None
    name, tree12 = rest.rsplit("-", 1)
    if not node or not name or not re.fullmatch(r"[0-9a-f]{12}", tree12):
        return None
    return node, name, tree12


def _pr_number_from_url(url: str) -> str | None:
    match = re.search(r"/pull/(\d+)$", url.rstrip("/"))
    return match.group(1) if match else None


def _pr_comment(config: Config, pr_number: str, body: str) -> None:
    _run(["gh", "pr", "comment", pr_number, "--repo", config.repo, "--body", body])


def _broker_task(config: Config, task_id: str, secret: str) -> dict[str, object]:
    try:
        with _edge_secret_header(secret) as header_argv:
            completed = _run(
                [
                    "curl", "-fsS", "--max-time", "30",
                    *header_argv,
                    f"{config.broker_url}/tasks/{task_id}",
                ],
            )
        payload = json.loads(completed.stdout.decode("utf-8"))
    except (PromotionError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PromotionError("revise_broker_unreachable") from error
    if not isinstance(payload, dict):
        raise PromotionError("revise_broker_unreachable")
    return payload


def _task_result_output(task: dict[str, object]) -> dict[str, object] | None:
    result = task.get("result")
    output = result.get("output") if isinstance(result, dict) else None
    if isinstance(output, dict):
        return output
    # a2a-nexus#2016: negative review verdicts (revise/reject) terminate the
    # broker task as failed, with the full handler result preserved as
    # negativeVerdictEvidence. Bind it — a negative verdict is a real verdict
    # (visibility + bounded revision), never a handler failure.
    evidence = task.get("negativeVerdictEvidence")
    if isinstance(evidence, dict):
        evidence_result = evidence.get("result")
        evidence_output = evidence_result.get("output") if isinstance(evidence_result, dict) else None
        if isinstance(evidence_output, dict):
            return evidence_output
    return None


def _malformed_verdict_reason(task: dict[str, object], expected_head: str) -> str:
    """Why `_verdict_from_task` rejected this result (#1629).

    `_verdict_from_task` collapses five distinct handler failures into one
    `None`, so the ledger recorded `status: malformed` with nothing to act on
    and the intake PR stayed silent — observed as five verdicts lost with no
    trace. This names the failure without changing the gate: the caller still
    withholds the verdict either way.

    Returns a short stable code, never reviewer content — the result body may
    carry arbitrary text and this string is written to a public PR comment.
    """
    output = _task_result_output(task)
    if output is None:
        return "no_result_output"
    verdict = output.get("verdict")
    if verdict not in {"approve", "revise", "reject"}:
        return "verdict_value_invalid"
    if not isinstance(output.get("findings"), list):
        return "findings_not_a_list"
    head_sha = output.get("head_sha")
    if not isinstance(head_sha, str):
        return "head_sha_missing"
    if head_sha != expected_head:
        # Bound to a different commit — the reviewer read a superseded tree.
        return "head_sha_mismatch"
    return "unknown"


# #2435 S1 (absorbs #2395 items 1-2): a review/revise task that failed before
# producing any result, for a reason that lives on the worker's host rather
# than in the candidate, is an infrastructure failure. Field cases: Claude
# OAuth expiry on two reviewer nodes (2026-10-07..19), a Claude Code 2.1.278
# model incompatibility (2026-10-16) and a second worker lane whose provider
# balance ran out (2026-10-20). Each one used to end the round as `malformed` / `failed` with
# "no automatic retry", and the intake PR waited for an operator. The class is
# derived from the broker task's error text only — never from candidate or
# reviewer content — and only when the task carries no result at all.
_INFRA_FAILURE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("auth_expired", re.compile(
        r"OAuth session expired|Failed to authenticate|authentication_error|"
        r"invalid x-api-key|Invalid API key|Please run /login|not logged in", re.I)),
    # Checked before rate_limited: provider balance errors also arrive as 429.
    ("balance_exhausted", re.compile(
        r"Insufficient balance|no resource package|\"code\"\s*:\s*\"1113\"|"
        r"credit balance is too low", re.I)),
    ("cli_incompatible", re.compile(
        r"does not support|or newer is required|unrecognized_model", re.I)),
    # Claude Code's own quota message ("You've hit your session limit · resets
    # 10:30am (UTC)", fleet-skills#538 2026-10-21) carries no 429.
    ("rate_limited", re.compile(
        r"\b429\b|rate.?limit|overloaded_error|\b529\b|hit your (?:session|usage) limit|"
        r"\b(?:session|usage) limit\b", re.I)),
)
_INFRA_TIMEOUT_CODES = frozenset({"handler_timeout", "task_timeout", "timeout", "lease_expired"})
# One automatic retry per (lineage, head) on a *different* node. A second
# infrastructure failure falls back to the pre-#2435 terminal record, which
# the S2 arbiter lane picks up.
_INFRA_RETRY_LIMIT = 1


def _infra_failure_class(task: dict[str, object]) -> str | None:
    """Stable infrastructure-failure code for a result-less failed task, else None."""
    if _task_result_output(task) is not None:
        return None
    if task.get("status") not in {"failed", "canceled"}:
        return None
    error = task.get("error")
    if not isinstance(error, dict):
        return None
    code = str(error.get("code", ""))
    if code in _INFRA_TIMEOUT_CODES:
        return "timeout"
    details = error.get("details")
    excerpt = details.get("excerpt", "") if isinstance(details, dict) else ""
    text = f"{error.get('message', '')}\n{excerpt}"[:8192]
    for infra_class, pattern in _INFRA_FAILURE_PATTERNS:
        if pattern.search(text):
            return infra_class
    return None


def _infra_failed_task_ids(rows: list[dict[str, object]]) -> set[str]:
    """Task ids whose round was consumed as an infrastructure failure (#2435 S1)."""
    return {
        str(row.get("task_id"))
        for row in rows
        if row.get("kind") in {"a2a-verdict", "a2a-revise-result"}
        and row.get("status") == "infra_failed"
        and isinstance(row.get("task_id"), str)
    }


def _review_infra_failures(
    rows: list[dict[str, object]], transport_id: object, head: object
) -> list[dict[str, object]]:
    """Review dispatch rows for this transport id + head that ended infra_failed."""
    failed = _infra_failed_task_ids(rows)
    return [
        row for row in rows
        if row.get("kind") == "a2a-dispatch"
        and row.get("transport_id") == transport_id
        and row.get("head_sha") == head
        and row.get("dispatched_task") in failed
    ]


def _revise_infra_failures(
    rows: list[dict[str, object]], pr: object, head: object
) -> list[dict[str, object]]:
    """Revise dispatch rows for this PR + head that ended infra_failed."""
    failed = _infra_failed_task_ids(rows)
    return [
        row for row in rows
        if row.get("kind") == "a2a-revise-dispatch"
        and row.get("pr") == pr
        and row.get("head_sha") == head
        and row.get("task_id") in failed
    ]


def _payload_findings(task: dict[str, object]) -> list[dict[str, str]]:
    """The reviewer findings a revise task was dispatched with (its own payload)."""
    stack: list[object] = [task.get("payload")]
    seen = 0
    while stack and seen < 64:
        node = stack.pop()
        seen += 1
        if isinstance(node, dict):
            findings = node.get("findings")
            if isinstance(findings, list) and all(isinstance(item, dict) for item in findings):
                return [
                    {
                        "severity": str(item.get("severity", "info"))[:16],
                        "area": str(item.get("area", "general"))[:32],
                        "note": str(item.get("note", ""))[:600],
                    }
                    for item in findings[:_MAX_VERDICT_FINDINGS]
                ]
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return []


def _verdict_from_task(
    task: dict[str, object], expected_head: str
) -> tuple[str, list[dict[str, str]]] | None:
    """Extract and bind a reviewer verdict. Returns None for anything that is
    not a well-formed verdict bound to the exact dispatched head — a malformed
    result is a handler failure, never a verdict (Phase C discipline)."""
    output = _task_result_output(task)
    if output is None:
        return None
    verdict = output.get("verdict")
    findings = output.get("findings")
    if verdict not in {"approve", "revise", "reject"} or not isinstance(findings, list):
        return None
    head_sha = output.get("head_sha")
    if not isinstance(head_sha, str) or head_sha != expected_head:
        return None
    # #2027 review provenance: reviewer_node/review_agent/review_model are
    # first-class verdict fields injected by the canonical handler. Verdicts
    # composed before that handler rolled out lack them — warn so operators
    # can spot the stragglers, never fail (backward compatibility).
    missing_provenance = [
        field for field in ("reviewer_node", "review_agent", "review_model")
        if not str(output.get(field, "") or "").strip()
    ]
    if missing_provenance:
        bound_task = str(output.get("taskId", "")) or "?"
        print(
            f"warn: verdict {bound_task} is missing review provenance field(s): "
            f"{', '.join(missing_provenance)} (pre-#2027 verdict)",
            file=sys.stderr,
        )
    clean: list[dict[str, str]] = []
    for finding in findings[:_MAX_VERDICT_FINDINGS]:
        if not isinstance(finding, dict):
            continue
        clean.append(
            {
                "severity": str(finding.get("severity", "info"))[:16],
                "area": str(finding.get("area", "general"))[:32],
                "note": str(finding.get("note", ""))[:600],
            }
        )
    return str(verdict), clean


def _verdict_comment_body(
    verdict: str, findings: list[dict[str, str]], reviewer: str, dispatched: str, note: str
) -> str:
    """The verdict comment — the only permanent human-readable copy of a
    review's findings.

    #1770: this rendered findings[:8] and sent the rest to "the broker record".
    A verdict keeps up to _MAX_VERDICT_FINDINGS (16), the ledger verdict row
    stored only a count, and broker task results do not live forever — so the
    overflow of any review with more than eight findings became unrecoverable
    once the broker dropped it, and the comment kept pointing at an empty
    record. Five open intake PRs lost thirteen findings that way.

    Rendering up to the same limit the verdict itself keeps means a comment can
    no longer be less complete than the verdict behind it."""
    lines = [
        "## A2A intake review verdict (auto-recorded)",
        "",
        f"- verdict: **{verdict}** — reviewer `{reviewer}`, task `{dispatched}`",
    ]
    if note:
        lines.append(f"- {note}")
    if findings:
        lines.extend(["", "Findings:"])
        for index, finding in enumerate(findings[:_MAX_VERDICT_FINDINGS], 1):
            lines.append(f"{index}. **{finding['severity']}/{finding['area']}** — {finding['note']}")
        if len(findings) > _MAX_VERDICT_FINDINGS:
            # Unreachable while the two limits are the same constant, and kept
            # honest for the day they diverge: name the publisher ledger, which
            # is durable, rather than the broker, which is not.
            lines.append(
                f"(+{len(findings) - _MAX_VERDICT_FINDINGS} further findings omitted by the "
                "comment limit — the publisher ledger holds the full set)"
            )
    return "\n".join(lines)


def _pr_manifest_tree(
    config: Config, *, node: str, provider: str, candidate_id: str, head: str
) -> str:
    """Full source tree SHA-256 from the intake manifest on the PR head —
    pre-R2 dispatch records carry only the 12-char transport suffix."""
    item = _run(
        [
            "gh", "api",
            f"repos/{config.repo}/contents/intake/{node}/{provider}/{candidate_id}/manifest.json?ref={head}",
        ]
    )
    try:
        raw = base64.b64decode(json.loads(item.stdout.decode("utf-8"))["content"])
        tree = json.loads(raw.decode("utf-8")).get("tree_sha256")
    except (KeyError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise PromotionError("revise_pr_unreadable") from error
    if not isinstance(tree, str) or not re.fullmatch(r"[0-9a-f]{64}", tree):
        raise PromotionError("revise_pr_unreadable")
    return tree


def _pr_skill_files(
    config: Config, *, node: str, provider: str, candidate_id: str, head: str
) -> list[tuple[str, bytes, bool]]:
    """Read the current candidate tree from the intake PR head, with exec bits."""
    prefix = f"intake/{node}/{provider}/{candidate_id}/skill/"
    completed = _run(
        [
            "gh", "api", f"repos/{config.repo}/git/trees/{head}?recursive=1",
            "--jq", '[.tree[] | select(.type == "blob") | {path, mode}]',
        ]
    )
    try:
        entries = json.loads(completed.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PromotionError("revise_pr_unreadable") from error
    if not isinstance(entries, list):
        raise PromotionError("revise_pr_unreadable")
    files: list[tuple[str, bytes, bool]] = []
    total = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        path = entry.get("path")
        if not isinstance(path, str) or not path.startswith(prefix):
            continue
        relative = path[len(prefix):]
        item = _run(["gh", "api", f"repos/{config.repo}/contents/{path}?ref={head}"])
        try:
            content = base64.b64decode(json.loads(item.stdout.decode("utf-8"))["content"])
        except (KeyError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise PromotionError("revise_pr_unreadable") from error
        total += len(content)
        if len(files) >= _MAX_FILES or total > _MAX_TOTAL_BYTES or len(content) > _MAX_FILE_BYTES:
            raise PromotionError("revise_pr_unreadable")
        files.append((relative, content, entry.get("mode") == "100755"))
    files.sort(key=lambda item: item[0])
    if not files or files[0][0] != "SKILL.md":
        raise PromotionError("revise_pr_unreadable")
    return files


def _revised_files_from_output(
    output: dict[str, object], expected_name: str, expected_tree: str
) -> list[tuple[str, bytes]] | None:
    """Validate a reviser result against the packet bindings and size caps.
    Returns (path, bytes) pairs, or None when the result is not an acceptable
    "revised" outcome (malformed results are handler failures, not revisions)."""
    if output.get("outcome") != "revised":
        return None
    if output.get("skillName") != expected_name:
        return None
    if output.get("sourceTreeSha256") != expected_tree:
        return None
    change_summary = output.get("changeSummary")
    if not isinstance(change_summary, str) or not change_summary.strip():
        return None
    raw_files = output.get("skillFiles")
    if not isinstance(raw_files, list) or not 1 <= len(raw_files) <= _MAX_FILES:
        return None
    files: list[tuple[str, bytes]] = []
    seen: set[str] = set()
    total = 0
    for raw in raw_files:
        if not isinstance(raw, dict):
            return None
        path = raw.get("path")
        content = raw.get("content")
        if not isinstance(path, str) or not isinstance(content, str) or path in seen:
            return None
        seen.add(path)
        try:
            blob = content.encode("utf-8")
        except UnicodeEncodeError:
            return None
        total += len(blob)
        if len(blob) > _MAX_FILE_BYTES or total > _MAX_TOTAL_BYTES:
            return None
        files.append((path, blob))
    if "SKILL.md" not in seen:
        return None
    return files


def _yaml_safe_skill_md(blob: bytes) -> bytes:
    try:
        text = blob.decode("utf-8")
    except UnicodeDecodeError:
        return blob  # the frontmatter gate below reports skill_not_utf8
    try:
        return _skill_frontmatter.normalize_skill_md(text).encode("utf-8")
    except ValueError:
        raise PromotionError("skill_description_yaml_unsafe") from None


def _candidate_from_revised_files(
    node: str,
    provider: str,
    name: str,
    revised: list[tuple[str, bytes]],
    original_exec: dict[str, bool],
) -> Candidate:
    """Rebuild a Candidate through the full envelope path: path safety, size
    caps, secret/node-fact/coupling scans, frontmatter rules, and tree-hash
    consistency all re-apply — a revision never bypasses the machine gates."""
    # A reviser rewrites SKILL.md freely; re-render its description line so a
    # revision never reintroduces YAML the fleet-skills gate rejects (#2032).
    files = [
        SnapshotFile(
            relative=path,
            content=_yaml_safe_skill_md(blob) if path == "SKILL.md" else blob,
            executable=original_exec.get(path, False),
        )
        for path, blob in revised
    ]
    files.sort(key=lambda item: item.relative)
    skill_blob = next(item.content for item in files if item.relative == "SKILL.md")
    description = _frontmatter(skill_blob, name)
    skill_sha = hashlib.sha256(skill_blob).hexdigest()
    digest = hashlib.sha256()
    for item in files:
        digest.update(item.relative.encode())
        digest.update(b"\0")
        digest.update(hashlib.sha256(item.content).hexdigest().encode())
        digest.update(b"\0")
    tree_sha = digest.hexdigest()
    value = {
        "schema_version": 1,
        "transport_id": f"{node}-{provider}-{name}-{tree_sha[:12]}",
        "created_at": _utc_now(),
        "node": node,
        "provider": provider,
        "name": name,
        "description": description,
        "skill_sha256": skill_sha,
        "tree_sha256": tree_sha,
        "files": [
            {
                "path": item.relative,
                "content_b64": base64.b64encode(item.content).decode("ascii"),
                "executable": item.executable,
            }
            for item in files
        ],
    }
    return _candidate_from_envelope(value)[0]


def _revise_dispatched(rows: list[dict[str, object]], pr: str, head: str) -> bool:
    # #2435 S1: a revise round consumed as an infrastructure failure never
    # revised anything; it does not use up the one-dispatch-per-head guard.
    infra_failed = _infra_failed_task_ids(rows)
    return any(
        row.get("kind") == "a2a-revise-dispatch" and row.get("pr") == pr and row.get("head_sha") == head
        and row.get("task_id") not in infra_failed
        for row in rows
    )


def _build_revise_manifest(
    config: Config,
    *,
    pr_number: str,
    branch: str,
    head: str,
    node: str,
    provider: str,
    name: str,
    tree_sha256: str,
    round_no: int,
    findings: list[dict[str, str]],
    skill_files: list[dict[str, str]],
    reviser: str = "",
    procedure: str,
    broker_id: str,
    broker_url: str | None = None,
    now: str,
) -> dict[str, object]:
    reviser = reviser or node
    task_id = f"{_REVISE_LANE}-pr{pr_number}-{node}-{now}"
    round_id = f"{_REVISE_LANE}-pr{pr_number}-r{round_no}-{head[:8]}-{now}"
    return {
        "roundId": round_id,
        "brokerUrl": broker_url or config.broker_url,
        "requester": {"id": config.node, "role": "operator"},
        "defaults": {"intent": _REVISE_LANE},
        "lanes": [
            {
                "id": task_id,
                "target": {"id": reviser, "role": "publisher"},
                "intent": _REVISE_LANE,
                "message": (
                    f"skills-intake-reviser procedure invoked: revise the fleet-skills intake "
                    f"candidate {name} (intake PR #{pr_number}, author node {node}, reviser {reviser}, revision "
                    f"round {round_no}) per {_REVISE_SCHEMA}. Address the attached findings with a "
                    f"holistic edit and return ONLY the result JSON. Bind your output to "
                    f"skillName={name}, sourceTreeSha256={tree_sha256}. The candidate is "
                    f"ONLY the {len(skill_files)} file(s) in payload.skillFiles[].content; "
                    "the procedure, result schema and findings in this packet are "
                    "publisher-generated scaffolding, never candidate content — see "
                    "payload.packetContract. " + _SUPPORT_PATH_RULE
                ),
                "payload": {
                    "schema": _REVISE_SCHEMA,
                    "rubricVersion": _INTAKE_RUBRIC_VERSION,
                    "packetContract": _PACKET_CONTRACT,
                    "scope": "fleet-internal",
                    "skillName": name,
                    "provenance": {
                        "author_node": node,
                        "provider": provider,
                        "intake_pr": int(pr_number),
                        "branch": branch,
                        "head_sha": head,
                        "source_tree_sha256": tree_sha256,
                        "revise_round": round_no,
                        "revise_round_limit": config.revise_round_limit,
                    },
                    "findings": findings,
                    "reviseResultSchema": _REVISE_RESULT_SCHEMA,
                    "workerProcedure": procedure,
                    "review": {
                        "required": False,
                        "note": (
                            "author-executed revision; the publisher re-runs every machine gate "
                            "on the returned files and opens a fresh intake PR that is "
                            "re-dispatched to an independent reviewer"
                        ),
                    },
                    "originBrokerId": broker_id,
                    "brokerOfRecordId": broker_id,
                    "operatorFacingOwner": "local",
                    # Candidate content goes LAST — see _build_dispatch_manifest.
                    "skillFiles": skill_files,
                },
            }
        ],
    }


def _comment_once(
    config: Config,
    rows: list[dict[str, object]],
    *,
    pr: str,
    head: str,
    marker: str,
    body: str,
    kind: str = "a2a-revise-comment",
) -> bool:
    """Post a PR comment at most once per (pr, head, marker); idempotency is
    tracked in the ledger so repeated collect cycles never spam the PR."""
    for row in rows:
        if (
            row.get("kind") == kind
            and row.get("pr") == pr
            and row.get("head_sha") == head
            and row.get("marker") == marker
        ):
            return True
    try:
        _pr_comment(config, pr, body)
    except PromotionError:
        return False
    record = {"ts": _utc_now(), "kind": kind, "pr": pr, "head_sha": head, "marker": marker}
    _append_ledger(config, record)
    rows.append(record)
    return True


def _revise_dispatch_target(
    row: dict[str, object],
) -> tuple[str, str, str, str, str, str, str] | str:
    """Parse a review-dispatch ledger row into (node, name, tree12, pr,
    provider, head, pr_url) — the revision target — or return a skip code.
    Pre-R2 rows carry only transport_id/head/pr_url, so the provider marker
    is recovered from the transport id. #1394: the vocabulary covers every
    observed intake lane (not just claude/codex), and canon harness lanes
    (node ccc-node) return an explicit revise_canon_lane code — the repo is
    not a broker worker, so the old generic revise_record_invalid
    misdiagnosed every canon record."""
    transport_id = row.get("transport_id")
    head = row.get("head_sha")
    pr_url = row.get("pr_url")
    if (
        not isinstance(transport_id, str)
        or not isinstance(head, str)
        or not isinstance(pr_url, str)
    ):
        return "revise_record_invalid"
    provider = row.get("provider")
    if not (isinstance(provider, str) and provider in _REVISE_PROVIDER_VOCABULARY):
        provider = next(
            (
                name
                for name in _REVISE_PROVIDER_VOCABULARY
                if f"-{name}-" in transport_id
            ),
            None,
        )
    if provider is None:
        return "revise_record_invalid"
    parsed = _split_transport_id(transport_id, provider)
    pr = _pr_number_from_url(pr_url)
    if parsed is None or pr is None:
        return "revise_record_invalid"
    node, name, tree12 = parsed
    # #1628 (2026-09-18): the row already records the lineage keys the
    # candidate was staged under. Re-deriving them from the transport id
    # invents a second answer to a question the row has answered, and on
    # `gwakga-claude-bash-provider-capability-gate-claude-b2fac765d7c9` the
    # two disagree: `-claude-` appears twice, so the split takes the first
    # marker and hands back `bash-provider-capability-gate-claude` while the
    # row says `bash-provider-capability-gate`. The deferral written from the
    # parse then keys a lineage no other row shares, and everything keyed on
    # (node, name) — the round limit, the already-dispatched check, the B2
    # prior-substitute guard — searches under a name that finds no history.
    #
    # Prefer the row; keep the parse for the pre-R2 rows that carry only a
    # transport id (6 of 316 on the live publisher ledger). tree12 still comes
    # from the parse either way: the fixed 12-char suffix is unambiguous even
    # when the name is not.
    row_node, row_name = row.get("node"), row.get("name")
    if isinstance(row_node, str) and row_node and isinstance(row_name, str) and row_name:
        node, name = row_node, row_name
    if node == "ccc-node":
        return "revise_canon_lane"
    return node, name, tree12, pr, provider, head, pr_url


def _revise_target_broker(config: Config, node: str, secret: str) -> dict[str, str] | None:
    """Broker where the author node is currently online (#2024): primary
    first, then each configured remote broker. None = primary. Raises
    revise_author_offline when the author is online nowhere — the revise
    round then stays skipped exactly as in the single-broker world."""
    if node in _broker_online_worker_ids(config, secret):
        return None
    for rb in config.remote_brokers:
        if node in _remote_online_worker_ids(config, rb):
            return rb
    raise PromotionError("revise_author_offline")


def _parse_ledger_ts(stamp: object) -> datetime | None:
    """Parse a ledger timestamp into an aware UTC datetime, or None.

    #1767: ledger rows are stamped by _utc_now (= _secure_fs.utc_now_iso),
    which emits extended ISO-8601 ("2026-08-31T03:12:15Z"). The DOC-3366 age
    gate parsed them with the *compact* "%Y%m%dT%H%M%S" form, so every real
    row raised ValueError and the gate silently answered "not due" — forever.
    Both forms are accepted here so pre-existing compact rows still read."""
    if not isinstance(stamp, str) or not stamp:
        return None
    for text, fmt in ((stamp[:15], "%Y%m%dT%H%M%S"), (stamp[:19], "%Y-%m-%dT%H:%M:%S")):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _revise_substitute_due(
    config: Config, rows: list[dict[str, object]], node: str, name: str
) -> bool:
    """DOC-3366 B2 gate: a substitute may take the revise only after the
    author-offline skip has aged past config.revise_substitute_after_days.
    0 (default) keeps the skip exactly as before — no substitute dispatch, and
    the author-node retry in _sweep_deferred_revises remains the only recovery.

    #1767: the age was read from a2a-revise-comment rows, which _comment_once
    writes as {ts, kind, pr, head_sha, marker} — no node, no name. The
    node/name filter below therefore matched nothing and the gate was dead
    regardless of configuration. The deferral rows are the correct source:
    they are written for exactly this skip and carry the lineage keys.

    #1628: the age is read from `skipped_at`, not `ts`. They are the same
    instant for a deferral recorded at skip time, but they measure different
    things and diverge whenever a deferral is reconstructed for a skip that
    already happened: `ts` is when this row was written (what the sweep's
    retry ceiling counts), `skipped_at` is when the author was found offline
    (what "the author has been away long enough" counts). Reading `ts` here
    would restart an eighteen-day-old stall's clock at zero."""
    after = getattr(config, "revise_substitute_after_days", 0)
    if not isinstance(after, int) or after <= 0:
        return False
    oldest: datetime | None = None
    # Same reason the sweep filters: an aged skip proves the author was away,
    # not that the round is still owed. A lineage decided since then keeps its
    # deferral row forever, and the age only grows.
    resolved = _resolved_lineage_prs(rows)
    for item in rows:
        if item.get("kind") != "a2a-revise-deferred":
            continue
        if item.get("node") != node or item.get("name") != name:
            continue
        if str(item.get("code", "")) != "revise_author_offline":
            continue
        if str(item.get("pr", "")) in resolved:
            continue
        skipped_at = _parse_ledger_ts(item.get("skipped_at") or item.get("ts"))
        if skipped_at is not None and (oldest is None or skipped_at < oldest):
            oldest = skipped_at
    if oldest is None:
        return False
    return (datetime.now(timezone.utc) - oldest).days >= after


def _revise_substitute_pick(
    config: Config, secret: str, node: str, reviewer: str, candidate_key: str,
    exclude: frozenset[str] = frozenset(),
) -> str | None:
    """Deterministic substitute pick among online keyring workers, excluding
    the author (the revise is for their candidate) and the reviewer of record
    (the reviser must not work off their own findings — policies/REVIEW.md).
    Hash-of-key selection: re-runs pick the same worker, no operator whim."""
    trusted = set(_keyring_worker_ids(config))
    candidates: set[str] = set()
    pools = [_broker_online_worker_ids(config, secret)]
    pools.extend(_remote_online_worker_ids(config, rb) for rb in config.remote_brokers)
    for pool in pools:
        for worker in pool:
            if worker not in trusted or worker in {node, reviewer} or worker in exclude:
                continue
            candidates.add(worker)
    if not candidates:
        return None
    ordered = sorted(candidates)
    index = int(hashlib.sha256(candidate_key.encode()).hexdigest(), 16) % len(ordered)
    return ordered[index]


def _revise_substitute_used(
    rows: list[dict[str, object]], node: str, name: str
) -> bool:
    """Whether a substitute has already taken a revise round on this lineage.

    #2435 S1: a substitute round consumed as an infrastructure failure never
    revised anything, so it does not use up the lineage's one substitute."""
    infra_failed = _infra_failed_task_ids(rows)
    return any(
        item.get("kind") == "a2a-revise-dispatch"
        and item.get("node") == node
        and item.get("name") == name
        and item.get("task_id") not in infra_failed
        # Dispatch records persist a boolean, not the result summary's worker
        # string. A malformed explicit marker also withholds another attempt;
        # legacy author-only rows without this field remain compatible.
        and "substitute" in item
        and item["substitute"] is not False
        for item in rows
    )


def _revise_substitute_eligible(
    config: Config, rows: list[dict[str, object]], node: str, name: str
) -> bool:
    """Whether B2 would hand this lineage to a substitute if the author were
    offline right now — the ledger-only half of the decision.

    Deliberately excludes `_revise_substitute_pick`, which needs a broker
    round trip and a keyring secret. What is left is a pure function of the
    ledger and the configured threshold, so a dry run can answer it without
    contacting a broker. Read it as eligibility, never as the final reviser:
    `_resolve_revise_target` tries the author first and keeps the round there
    whenever the author is online, and even an eligible lineage stays with the
    author when no candidate is online or the only candidate is the reviewer.
    """
    if _revise_substitute_used(rows, node, name):
        return False
    if (getattr(config, "revise_substitute_after_days", 0) > 0
            and node in getattr(config, "revise_non_worker_authors", ())):
        return True
    return _revise_substitute_due(config, rows, node, name)


def _revise_substitute_for(
    config: Config,
    rows: list[dict[str, object]],
    node: str,
    name: str,
    reviewer: str,
    tree12: str,
    secret: str,
    *,
    exclude: frozenset[str] = frozenset(),
    final: bool = False,
) -> str | None:
    """The substitute for this lineage when B2 is due, else None. None covers
    every stay-normal case: feature off, skip too fresh, no online candidate,
    reviewer collision, or a substitute already used for this lineage.

    #2435 S1: `exclude` names nodes whose round on this head just failed for
    infrastructure reasons. A lineage whose *author* is excluded is eligible
    regardless of the B2 age threshold — the author is reachable but cannot
    run the round — and every excluded node is kept out of the pick."""
    # #2435 S2: the arbitration's one final round may use a substitute even
    # when the lineage already used its B2 substitute — it is the last round.
    forced = final or (node in exclude and not _revise_substitute_used(rows, node, name))
    if not forced and not _revise_substitute_eligible(config, rows, node, name):
        return None
    return _revise_substitute_pick(
        config, secret, node, reviewer, f"{node}:{name}:{tree12}", exclude=exclude
    )


def _revise_broker_of_worker(
    config: Config, worker: str, secret: str
) -> dict[str, str] | None:
    """Broker dict for the worker's homed broker; None = the primary broker."""
    if worker in _broker_online_worker_ids(config, secret):
        return None
    for rb in config.remote_brokers:
        if worker in _remote_online_worker_ids(config, rb):
            return rb
    return None


def _resolve_revise_target(
    config: Config,
    row: dict[str, object],
    rows: list[dict[str, object]],
    node: str,
    name: str,
    reviewer: str,
    tree12: str,
    secret: str,
    *,
    exclude: frozenset[str] = frozenset(),
    final: bool = False,
) -> tuple[dict[str, str] | None, str, str, str, str | None]:
    """Broker, broker ids and the reviser for the next revise round. Raises
    revise_author_offline when the author is online nowhere and no substitute
    is available (B2 off, skip too fresh, or the substitute already ran).
    An author in `exclude` (#2435 S1 infrastructure retry) is treated as
    offline so the round goes to a substitute."""
    substitute: str | None = None
    revise_rb: dict[str, str] | None = None
    try:
        if node in exclude:
            raise PromotionError("revise_author_offline")
        revise_rb = _revise_target_broker(config, node, secret)
    except PromotionError as error:
        if error.code != "revise_author_offline":
            raise
        try:
            substitute = _revise_substitute_for(
                config, rows, node, name, reviewer, tree12, secret, exclude=exclude, final=final
            )
        except PromotionError:
            raise
        except Exception:
            # The caller converts this typed failure to a structured skip.
            # Never return a dict where it expects a five-tuple, or print an
            # exception that may include broker/keyring response content.
            raise PromotionError("revise_substitute_unavailable") from None
        if substitute is None:
            raise
        revise_rb = _revise_broker_of_worker(config, substitute, secret)
    if revise_rb is None:
        broker_id = _broker_id(config, secret)
        broker_url = config.broker_url
    else:
        broker_id = _remote_broker_id(config, revise_rb)
        broker_url = revise_rb["broker_url"]
    reviser = substitute or node
    return revise_rb, broker_id, broker_url, reviser, substitute


def _run_revise_round(
    config: Config,
    revise_rb: dict[str, str] | None,
    secret: str,
    manifest: dict[str, object],
    nexus_script,
) -> dict[str, object]:
    """Dispatch one revise round on the resolved broker (primary locally, or
    the author-homed remote broker over SSH). Returns the dispatcher result
    JSON; raises PromotionError(revise_round_failed: …) on any transport or
    parse failure."""
    if revise_rb is not None:
        return _remote_dispatch_round(config, revise_rb, manifest)
    descriptor, manifest_path = tempfile.mkstemp(
        prefix="revise-manifest-", suffix=".json", dir=config.promotion_state_dir
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, ensure_ascii=False)
        env = dict(os.environ)
        env["A2A_EDGE_SECRET"] = secret
        completed = _run(
            ["node", str(nexus_script), "--manifest", str(manifest_path), "--verify", "--json"],
            env=env,
            timeout=300,
        )
        return json.loads(completed.stdout.decode("utf-8"))
    except (PromotionError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PromotionError(f"revise_round_failed: {str(error)[:100]}") from error
    finally:
        try:
            os.unlink(manifest_path)
        except OSError:
            pass


def _revise_round_gate(
    config: Config,
    rows: list[dict[str, object]],
    lineage: list[dict[str, object]],
    *,
    round_no: int,
    pr: str,
    head: str,
    final: bool,
    identity: bool = False,
) -> dict[str, object] | None:
    """Round-limit / final-round / daily-cap gate of `_dispatch_intake_revise`.
    None = the round may be dispatched."""
    if identity:
        # #2435 S4: one fleet-identity generalization round per lineage, outside
        # the round limit and the final round — it settles no content dispute.
        if any(item.get("identity") for item in lineage):
            return {"outcome": "revise-skipped", "code": "revise_identity_already"}
    elif final:
        # #2435 S2: one arbitration-granted round beyond the limit, once per
        # lineage. It replaces the per-head guard: the head it revises may
        # already carry a drop recommendation or a failed revise.
        if any(item.get("final") for item in lineage):
            return {"outcome": "revise-skipped", "code": "revise_final_already"}
    elif any(item.get("final") for item in lineage):
        # #2435: the review after the lineage's final round is the last word —
        # anything but approve closes. The round-limit marker hands the head to
        # `_arbitration_state`, which closes it as post-arbitration.
        _comment_once(
            config,
            rows,
            pr=pr,
            head=head,
            marker="round-limit",
            body=(
                "This skill lineage already used its one arbitration-granted final revision "
                "round, and the review after it was not `approve`. No further revision; the "
                "lineage is closed by the arbitration sweep (#2435)."
            ),
        )
        return {"outcome": "revise-handoff", "round": round_no - 1, "pr": pr}
    elif round_no > config.revise_round_limit:
        next_step = (
            "An independent A2A arbitration round decides next (#2435)."
            if getattr(config, "arbitration_mode", "off") == "true"
            else "Per the auto-revision gate policy the PR stays open for human judgment "
            "— no auto-close, no further automatic revision."
        )
        _comment_once(
            config,
            rows,
            pr=pr,
            head=head,
            marker="round-limit",
            body=(
                f"Revise round limit reached ({config.revise_round_limit} rounds for this skill "
                f"lineage). {next_step}"
            ),
        )
        return {"outcome": "revise-handoff", "round": round_no - 1, "pr": pr}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    daily = sum(
        1
        for item in lineage
        if isinstance(item.get("ts"), str) and item["ts"].startswith(today)
    )
    if daily >= config.revise_daily_cap:
        return {"outcome": "revise-skipped", "code": "revise_daily_cap"}
    return None


def _dispatch_intake_revise(
    config: Config,
    row: dict[str, object],
    rows: list[dict[str, object]],
    findings: list[dict[str, str]],
    reviewer: str,
    *,
    dry_run: bool,
    exclude: frozenset[str] = frozenset(),
    final: bool = False,
    identity: bool = False,
    lineage_from: int = 0,
) -> dict[str, object]:
    """Dispatch one bounded revision task to the author node. Best-effort and
    fail-safe like the review dispatch: never raises, skip codes recorded.

    #2435 S1: `exclude` carries nodes whose previous round on this head failed
    for infrastructure reasons; rounds consumed that way are not counted
    against the round limit or the daily cap.

    #2476: `lineage_from` is the ledger index past which rounds count. An
    owner reopen after an arbitration close restarts the lineage budget for
    the identity round, so `_sweep_identity_holds` passes the reopen row's
    index and the round that preceded the close no longer trips
    `revise_identity_already`."""
    if not os.environ.get("A2A_EDGE_SECRET"):
        return {"outcome": "revise-skipped", "code": "revise_secret_missing"}
    target = _revise_dispatch_target(row)
    if isinstance(target, str):
        return {"outcome": "revise-skipped", "code": target}
    node, name, tree12, pr, provider, head, pr_url = target
    if dry_run:
        return {"outcome": "would-dispatch-revise", "pr": pr, "node": node, "name": name}
    infra_failed = _infra_failed_task_ids(rows)
    lineage = [
        item
        for index, item in enumerate(rows)
        if index >= lineage_from
        and item.get("kind") == "a2a-revise-dispatch" and item.get("node") == node and item.get("name") == name
        and item.get("task_id") not in infra_failed
    ]
    round_no = len(lineage) + 1
    gated = _revise_round_gate(
        config, rows, lineage, round_no=round_no, pr=pr, head=head, final=final, identity=identity
    )
    if gated is not None:
        return gated
    if not (final or identity) and _revise_dispatched(rows, pr, head):
        return {"outcome": "revise-skipped", "code": "revise_already"}
    secret = os.environ["A2A_EDGE_SECRET"]
    # #2024: the author node may be homed on a secondary broker. Dispatch the
    # revision where the author is actually online — primary first, then each
    # configured remote broker. Same codes when nowhere online.
    nexus_script = config.a2a_nexus_dir / "scripts" / "a2a-dispatch-round.mjs"
    if not nexus_script.is_file():
        return {"outcome": "revise-skipped", "code": "revise_nexus_missing"}
    try:
        revise_rb, broker_id, broker_url, reviser, substitute = _resolve_revise_target(
            config, row, rows, node, name, reviewer, tree12, secret, exclude=exclude, final=final or identity
        )
    except PromotionError as error:
        return {"outcome": "revise-skipped", "code": error.code}
    try:
        procedure, procedure_meta = _worker_procedure(
            config, doc_name=_REVISE_DOC_NAME, end_marker=_REVISE_DOC_END
        )
        branch = row.get("branch") if isinstance(row.get("branch"), str) and row.get("branch") else f"skill-intake/{node}/{name}-{provider}-{tree12}"
        tree_sha256 = row.get("tree_sha256") if isinstance(row.get("tree_sha256"), str) and row.get("tree_sha256") else _pr_manifest_tree(
            config, node=node, provider=str(provider), candidate_id=f"{name}-{tree12}", head=head
        )
        if not tree_sha256.startswith(tree12):
            return {"outcome": "revise-skipped", "code": "revise_record_invalid"}
        pr_files = _pr_skill_files(
            config, node=node, provider=str(provider), candidate_id=f"{name}-{tree12}", head=head
        )
        skill_files = [
            {"path": relative, "content": content.decode("utf-8")}
            for relative, content, _ in pr_files
        ]
        now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        manifest = _build_revise_manifest(
            config,
            pr_number=pr,
            branch=branch,
            head=head,
            node=node,
            reviser=reviser,
            provider=str(provider),
            name=name,
            tree_sha256=tree_sha256,
            round_no=round_no,
            findings=findings,
            skill_files=skill_files,
            procedure=procedure,
            broker_id=broker_id,
            broker_url=broker_url,
            now=now,
        )
    except PromotionError as error:
        return {"outcome": "revise-skipped", "code": error.code}
    try:
        result = _run_revise_round(config, revise_rb, secret, manifest, nexus_script)
    except PromotionError as error:
        return {"outcome": "revise-skipped", "code": "revise_round_failed", "detail": str(error)[:120]}
    dispatch_rows = result.get("results") if isinstance(result, dict) else None
    created = dispatch_rows[0] if isinstance(dispatch_rows, list) and dispatch_rows and isinstance(dispatch_rows[0], dict) else None
    dispatched_task = created.get("taskId") if created else None
    if not isinstance(dispatched_task, str) or not dispatched_task:
        return {"outcome": "revise-skipped", "code": "revise_round_failed"}
    lane = manifest["lanes"][0]
    task_id = str(lane["id"])
    record = {
        "ts": _utc_now(),
        "kind": "a2a-revise-dispatch",
        "task_id": task_id,
        "dispatched_task": dispatched_task,
        "pr": pr,
        "pr_url": pr_url,
        "branch": branch,
        "head_sha": head,
        "node": node,
        "provider": str(provider),
        "name": name,
        "tree_sha256": tree_sha256,
        **procedure_meta,
        "round": round_no,
        **({"final": True} if final else {}),
        **({"identity": True} if identity else {}),
        "reviser_node": reviser,
        "substitute": reviser != node,
        **({"substitute_reason": (
            "non_worker_author" if node in config.revise_non_worker_authors else "author_offline_aged"
        )} if reviser != node else {}),
        "broker_id": broker_id,
        "broker": revise_rb["name"] if revise_rb else "primary",
    }
    violation = _dispatch_bor_violation(config, revise_rb, task_id, secret, broker_id)
    if violation:
        return {"outcome": "revise-skipped", "code": "broker_mismatch", "detail": violation[:160]}
    _append_ledger(config, record)
    rows.append(record)
    try:
        _pr_comment(
            config,
            pr,
            _verdict_comment_body(
                "revise",
                findings,
                reviewer,
                str(row.get("dispatched_task", "")),
                (
                    f"fleet-identity generalization round (#2435 S4): revision task `{dispatched_task}` "
                    f"dispatched to reviser `{reviser}` (author node: {node}); the revised tree will be "
                    "re-gated, re-reviewed and re-scanned on a fresh intake PR"
                    if identity else
                    f"auto-revision round {round_no}/{config.revise_round_limit}: revision task "
                    f"`{dispatched_task}` dispatched to reviser `{reviser}` (author node: {node}); the revised tree will "
                    "be re-gated and re-reviewed on a fresh intake PR"
                ),
            ),
        )
    except PromotionError:
        pass
    return {
        "outcome": "revise-dispatched",
        "pr": pr,
        "round": round_no,
        "task_id": task_id,
        "dispatched_task": dispatched_task,
        "reviser": reviser,
        **({"substitute": reviser} if reviser != node else {}),
    }


# #1394: every provider lane observed on fleet-skills intake — the publisher's
# own claude/codex targets plus the ccc-node harness trees (shared/bridge/piri
# canon re-review). Order matters: claude/codex first so a skill name that
# merely contains a harness marker never wins the transport-id scan. #1663:
# danso joins at the end — its intake lane sends revise verdicts back through
# the same publisher path. Records outside this vocabulary stay
# revise_record_invalid.
_REVISE_PROVIDER_VOCABULARY = ("claude", "codex", "shared", "bridge", "piri", "danso")


# #1767: skip codes whose cause is transient — the dispatch inputs stay valid
# and an unchanged retry on a later collect can succeed. A structural skip
# (canon lane, invalid record, round limit) never becomes dispatchable by
# waiting, so it is not deferred and keeps its terminal behaviour.
_REVISE_DEFERRABLE_CODES = frozenset({"revise_author_offline"})

# Upper bound on how long a deferred revision keeps being retried. Past this
# the intake PR is stale enough that a human should decide; the sweep stops
# touching it rather than retrying against a long-dead node forever.
_REVISE_DEFERRED_MAX_AGE_DAYS = 14


# #1370: human-readable explanations for a consumed revise verdict whose R2
# dispatch did not reach a revision round. The raw skip code stays in the text
# (backticked) so operators can grep the PR for the exact reason.
_REVISE_SKIP_NOTES = {
    "revise_secret_missing": "revision dispatch unavailable: `A2A_EDGE_SECRET` is not configured on this publisher",
    "revise_daily_cap": "revision dispatch deferred: the daily revision cap is reached — a later review cycle can dispatch it",
    "revise_already": "a revision for this PR head was already dispatched",
    "revise_nexus_missing": "revision dispatch unavailable: `a2a-dispatch-round.mjs` was not found in the nexus checkout",
    "revise_author_offline": (
        "revision dispatch deferred: the author node is not currently an online broker worker. "
        "The findings below stay visible for human follow-up, and a later collect retries the "
        f"round automatically for up to {_REVISE_DEFERRED_MAX_AGE_DAYS} days once the author "
        "node is back online"
    ),
    "revise_canon_lane": "revision dispatch skipped: canon harness lanes (skills maintained inside the ccc-node repo) are revised through ccc-node PRs, not broker revision rounds — the findings below stay visible for human follow-up",
    "revise_record_invalid": "revision dispatch skipped: the review-dispatch ledger record failed validation",
    "revise_round_failed": "revision dispatch failed (transport or handler error) — no automatic retry; human judgment continues on this PR",
}


def _record_deferred_revise(
    config: Config,
    rows: list[dict[str, object]],
    row: dict[str, object],
    findings: list[dict[str, str]],
    reviewer: str,
    outcome: dict[str, object],
) -> None:
    """Persist the findings of a revise verdict whose round did not run (#1767).

    A verdict is consumed exactly once. When the R2 dispatch skipped only
    because the author node happened to be offline at that moment, the
    reviewer's findings — the sole input a revision round needs — were
    discarded with it, so no later cycle could ever dispatch the round: the
    revise was starved permanently, not delayed. Recording the findings plus
    the lineage keys makes the skip recoverable by _sweep_deferred_revises.

    #1770: every skip code is recorded, not just the retryable one. A revision
    round is the only consumer that reads findings back, so whenever one does
    not run the ledger is where they have to survive — a canon-lane or
    invalid-record skip loses them exactly as permanently as an author-offline
    skip did, and the PR comment is a rendering, not a machine-readable copy.
    Retryability is a separate question, decided by `_REVISE_DEFERRABLE_CODES`
    in `_deferred_revise_due`; recording a row never implies it will be
    retried.

    Best-effort and fail-safe like the dispatch itself: a ledger write failure
    must never turn a consumed verdict into an error. The PR comment posted by
    the caller still carries the findings for human follow-up."""
    if outcome.get("outcome") != "revise-skipped":
        return
    code = outcome.get("code")
    if not isinstance(code, str) or not code:
        return
    target = _revise_dispatch_target(row)
    if isinstance(target, str):
        return
    node, name, _tree12, pr, _provider, head, _pr_url = target
    if any(
        item.get("kind") == "a2a-revise-deferred"
        and item.get("pr") == pr
        and item.get("head_sha") == head
        for item in rows
    ):
        return
    now = _utc_now()
    record: dict[str, object] = {
        "ts": now,
        # #1628: when the author was found offline, as distinct from when this
        # row was written. Identical here, but a deferral reconstructed for an
        # older skip carries the real instant, and the substitute age gate
        # counts from it rather than restarting the stall clock at zero.
        "skipped_at": now,
        "kind": "a2a-revise-deferred",
        "code": code,
        "dispatched_task": row.get("dispatched_task"),
        "pr": pr,
        "head_sha": head,
        "node": node,
        "name": name,
        "reviewer_node": reviewer,
        "findings": findings,
    }
    try:
        _append_ledger(config, record)
    except PromotionError:
        return
    rows.append(record)


def _deferred_revise_due(
    rows: list[dict[str, object]], now: datetime
) -> list[dict[str, object]]:
    """Deferred revisions still worth retrying, oldest first (#1767): recorded
    under a retryable skip code, not yet dispatched for that exact head, and
    not aged past the retry bound.

    #1770: the rows now also preserve findings for skips that will never be
    retried (canon lane, invalid record, transport failure), so retryability is
    decided here by the code rather than by the row's existence. Waiting cannot
    make a structural skip dispatchable, and retrying one every cycle would
    spend the bounded budget on work that can only fail."""
    due: list[dict[str, object]] = []
    # A deferral records that a revision round was owed at some past moment.
    # It does not expire on its own, so a lineage decided by a later review
    # round leaves one behind that still looks outstanding. Retrying it would
    # push a new head onto an approved candidate, or revise a `reject` the
    # owner is supposed to decide.
    resolved = _resolved_lineage_prs(rows)
    for item in rows:
        if item.get("kind") != "a2a-revise-deferred":
            continue
        if str(item.get("code", "")) not in _REVISE_DEFERRABLE_CODES:
            continue
        if str(item.get("pr", "")) in resolved:
            continue
        pr = item.get("pr")
        head = item.get("head_sha")
        if not isinstance(pr, str) or not isinstance(head, str) or not pr or not head:
            continue
        if not isinstance(item.get("findings"), list):
            continue
        # The round may have been dispatched later by any path — the retry
        # below would answer revise_already, but filtering here keeps the
        # bounded per-cycle budget for rows that can still do work.
        if _revise_dispatched(rows, pr, head):
            continue
        deferred_at = _parse_ledger_ts(item.get("ts"))
        if deferred_at is None:
            continue
        if (now - deferred_at).days > _REVISE_DEFERRED_MAX_AGE_DAYS:
            continue
        due.append(item)
    return due


def _sweep_deferred_revises(config: Config, *, dry_run: bool) -> list[dict[str, object]]:
    """Retry revision rounds whose dispatch was deferred by a transient skip.

    #1767: _dispatch_intake_revise had exactly one call site — the moment a
    verdict is consumed — and the author-offline skip is evaluated at that same
    moment, when the skip is zero seconds old. Nothing re-entered the dispatch
    path afterwards, so an author node that was merely offline during one
    collect lost its revision round permanently. This is that missing
    re-evaluation pass.

    Bounded exactly like the verdict poll: oldest first, at most
    collect_window per cycle. Every existing cap still applies unchanged
    because the retry goes through _dispatch_intake_revise itself — round
    limit, daily cap, already-dispatched, and broker-of-record gating."""
    rows = _ledger_rows(config)
    due = _deferred_revise_due(rows, datetime.now(timezone.utc))
    swept: list[dict[str, object]] = []
    for item in due[: config.collect_window]:
        pr = str(item.get("pr"))
        if dry_run:
            # #1628 B2: the substitute decision lives inside
            # _dispatch_intake_revise, which this branch returns before ever
            # reaching. A dry run therefore reported every due lineage as a
            # plain author retry no matter how the threshold was configured —
            # the one command meant to preview a collect omitted exactly the
            # path worth previewing, and reading that silence as "the gate is
            # off" is a mistake this field exists to prevent.
            swept.append(
                {
                    "outcome": "would-retry-deferred-revise",
                    "pr": pr,
                    "substitute_eligible": _revise_substitute_eligible(
                        config, rows, str(item.get("node")), str(item.get("name"))
                    ),
                }
            )
            continue
        origin = next(
            (
                candidate
                for candidate in rows
                if candidate.get("kind") == "a2a-dispatch"
                and candidate.get("dispatched_task") == item.get("dispatched_task")
            ),
            None,
        )
        if origin is None:
            swept.append(
                {"outcome": "deferred-revise-skipped", "pr": pr, "code": "origin_row_missing"}
            )
            continue
        findings = [
            finding for finding in item["findings"] if isinstance(finding, dict)
        ]
        outcome = _dispatch_intake_revise(
            config,
            origin,
            rows,
            findings,
            str(item.get("reviewer_node", "unknown")),
            dry_run=False,
        )
        swept.append({"outcome": "deferred-revise-retry", "pr": pr, "result": outcome})
    if len(due) > config.collect_window:
        swept.append(
            {
                "outcome": "deferred-revise-window-overflow",
                "deferred": len(due),
                "window": config.collect_window,
            }
        )
    return swept


def _revise_outcome_note(outcome: dict[str, object]) -> str:
    """One human-readable line describing how a consumed revise verdict
    resolved, for the standard verdict comment (#1370). Empty for a successful
    dispatch — that path already posts the full verdict comment with the round
    note, and a second one would duplicate it."""
    kind = outcome.get("outcome")
    if kind == "revise-dispatched":
        return ""
    if kind == "revise-handoff":
        rounds = outcome.get("round") if isinstance(outcome.get("round"), int) else 0
        return (
            f"auto-revision rounds exhausted ({rounds} dispatched) — "
            "human judgment required; reviewer findings below"
        )
    code = outcome.get("code") if isinstance(outcome.get("code"), str) else ""
    known = _REVISE_SKIP_NOTES.get(code)
    text = known if known else "revision dispatch skipped"
    detail = outcome.get("detail") if isinstance(outcome.get("detail"), str) else ""
    suffix = f" — {detail}" if detail else ""
    return f"{text}{suffix} (`{code}`)"


def _receipt_comment_markdown(
    receipt: dict[str, object], reviewer: str, author: str
) -> str:
    """Render the signed receipt fence (#1470): the a2a-receipts workflow
    extracts this JSON from PR comments and verifies the worker signature +
    broker countersig against the keyring, then projects the a2a/receipts
    status that policies/REVIEW.md binds promotion to."""
    lines = [
        "## Signed A2A intake review receipt",
        "",
        f"Worker-signed + broker-countersigned review receipt for head `{receipt['signed_head_prefix']}` "
        f"(reviewer `{reviewer}`, author node `{author}`). Verify with",
        "`node tools/a2a_skills_receipt_check.js` against `refs/a2a-public-keyring.json`.",
        "",
        "```json",
        json.dumps(receipt, ensure_ascii=False, sort_keys=True),
        "```",
    ]
    return "\n".join(lines)


def _build_intake_receipt(
    task: dict[str, object], dispatched: str, head: str, reviewer: str, author: str
) -> dict[str, object] | None:
    """Assemble the receipt object from a terminal review task (#1470).
    Returns None when the task result carries no signed provenance (pre-receipt
    rounds) — those stay on the awaiting-receipt gate state."""
    result = task.get("result")
    provenance = result.get("provenance") if isinstance(result, dict) else None
    if not isinstance(provenance, dict):
        return None
    return {
        "task_id": dispatched,
        "head_sha": head,
        "signed_head_prefix": head[:8],
        "lane": _INTAKE_LANE,
        "reviewer_node": reviewer,
        "author_node": author,
        "result": result,
    }


def _receipt_already_posted(config: Config, pr: str, body: str) -> bool:
    """Recover an accepted POST whose response/local ledger write was lost.

    Compare the full receipt, including signed result and exact head. A
    comment that merely mentions the task or a marker is not sufficient.
    """
    response = _run(["gh", "api", "--paginate", "--slurp",
                     f"repos/{config.repo}/issues/{pr}/comments"])
    try:
        pages = json.loads(response.stdout)
    except (ValueError, UnicodeDecodeError) as exc:
        raise PromotionError("receipt_comments_invalid") from exc
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        raise PromotionError("receipt_comments_invalid")
    return any(isinstance(comment, dict) and comment.get("body") == body
               for page in pages for comment in page)


def _project_intake_receipt(config: Config, rows: list[dict[str, object]],
                            row: dict[str, object], task: dict[str, object],
                            *, retry: bool = False) -> str:
    """Receipt delivery has its own durable state, separate from verdict use."""
    dispatched = str(row["dispatched_task"])
    head = str(row.get("head_sha", ""))
    pr = _pr_number_from_url(str(row.get("pr_url", ""))) or ""
    reviewer, author = str(row.get("reviewer_node", "unknown")), str(row.get("node", "unknown"))
    receipt = _build_intake_receipt(task, dispatched, head, reviewer, author)
    status = "unavailable" if receipt is None else "pending"
    if receipt is not None:
        body = _receipt_comment_markdown(receipt, reviewer, author)
        marker = f"receipt:{dispatched}"
        try:
            if retry and _receipt_already_posted(config, pr, body):
                record = {"ts": _utc_now(), "kind": "a2a-revise-comment", "pr": pr,
                          "head_sha": head, "marker": marker}
                _append_ledger(config, record)
                rows.append(record)
                status = "posted"
            elif _comment_once(config, rows, pr=pr, head=head, marker=marker, body=body):
                status = "posted"
        except PromotionError:
            # A failed read must not risk a duplicate POST. Leave it pending.
            pass
    record = {"ts": _utc_now(), "kind": "a2a-receipt", "task_id": dispatched,
              "head_sha": head, "status": status}
    _append_ledger(config, record)
    rows.append(record)
    return status


# A receipt whose broker result never arrives has no terminal state of its
# own: `pending` is recorded and retried again next run, forever (#1618). Two
# conditions retire one:
#
#   `pr-closed` — the intake PR is closed or merged, so there is nothing left
#                 to project a receipt onto. Definitive, so it is checked first.
#   `expired`   — the first attempt is older than the window below. Wall-clock,
#                 not attempt count, so shortening the collect cadence does not
#                 shorten the grace period.
#
# Both are distinct from `unavailable` (the task carried no signed provenance):
# these two mean the receipt was owed and never became deliverable.
_RECEIPT_STALE_DAYS = 14
_RECEIPT_TERMINAL_STATUSES = frozenset({"posted", "unavailable", "expired", "pr-closed"})


def _receipt_first_attempt(rows: list[dict[str, object]], task_id: str) -> str | None:
    """Timestamp of the earliest recorded receipt attempt for this task."""
    for row in rows:
        if row.get("kind") == "a2a-receipt" and row.get("task_id") == task_id:
            ts = row.get("ts")
            return ts if isinstance(ts, str) else None
    return None


def _receipt_is_stale(first_attempt: str | None, *, now: str | None = None) -> bool:
    """True when the first attempt predates the grace window.

    An unparsable or absent stamp is never stale: a receipt is only retired on
    positive evidence that it has been owed too long.
    """
    if not first_attempt:
        return False
    stamp = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})Z", first_attempt)
    current = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})Z", now or _utc_now())
    if stamp is None or current is None:
        return False
    try:
        then = datetime.strptime(stamp.group(1), "%Y-%m-%dT%H:%M:%S")
        moment = datetime.strptime(current.group(1), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return False
    return (moment - then).days >= _RECEIPT_STALE_DAYS


def _pr_state(config: Config, pr_number: str) -> str | None:
    """OPEN / CLOSED / MERGED for an intake PR, or None when it cannot be read.

    Unreadable means "do not reap": a transient gh failure must never retire a
    receipt that is still owed.
    """
    if not pr_number:
        return None
    try:
        completed = _run(
            ["gh", "pr", "view", pr_number, "--repo", config.repo, "--json", "state"]
        )
        value = json.loads(completed.stdout.decode("utf-8"))
    except (PromotionError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    state = value.get("state") if isinstance(value, dict) else None
    return state if isinstance(state, str) else None


_INTAKE_STATE_KIND = "a2a-intake-state"
# An intake PR is review-only: it is closed, never merged. Both GitHub
# terminal states are recorded anyway so a hand-merged PR is not re-polled
# forever on the strength of a state this pass did not expect.
_INTAKE_TERMINAL_STATES = frozenset({"CLOSED", "MERGED"})


def _pr_by_dispatched_task(rows: list[dict[str, object]]) -> dict[str, str]:
    """`task_id` -> PR number, via the dispatch row that opened the round.

    A verdict row carries no PR of its own; only the `a2a-dispatch` row records
    `pr_url`. This is the same join `_process_verdicts` uses to attribute a
    verdict in the first place, so nothing downstream can drift away from it.
    """
    pr_by_task: dict[str, str] = {}
    for row in rows:
        if row.get("kind") != "a2a-dispatch":
            continue
        task = row.get("dispatched_task")
        found = re.search(r"/pull/(\d+)", str(row.get("pr_url") or ""))
        if isinstance(task, str) and found:
            pr_by_task[task] = found.group(1)
    return pr_by_task


# A lineage whose latest verdict is one of these has been decided. `revise` is
# the only verdict that leaves work outstanding.
_TERMINAL_VERDICTS = frozenset({"approve", "reject"})


# Both lane ids this file builds embed the PR number the round was opened
# for — `_INTAKE_LANE-pr{n}-{node}-{stamp}` and `_REVISE_LANE-pr{n}-...`. The
# broker may append its own disambiguating suffix to the id it returns, but
# the prefix is ours, so this is a local contract rather than a broker one.
_TASK_ID_PR = re.compile(r"-pr(\d+)-")


def _verdict_pr(task: str, pr_by_task: dict[str, str]) -> str | None:
    """PR for a verdict's task: the dispatch row first, the task id second.

    #1628 (2026-09-18): attribution used the dispatch join alone and dropped
    any verdict it could not place. Five `approve` verdicts on the publisher
    were invisible that way — their early-round `a2a-dispatch` rows are not in
    the ledger at all, so `_resolved_lineage_prs` could not see them. A
    dropped verdict is not a neutral omission: if the one dropped is a
    lineage's LATEST verdict, that lineage reads as undecided and the revise
    paths #1779 taught to skip decided lineages start owing it a round again.

    The dispatch row's `pr_url` stays authoritative and is never overridden —
    the task id is consulted only when the join comes up empty. On the live
    publisher ledger the two agree on every row where both are available
    (315/315 verdict tasks, 316/316 dispatch tasks, no disagreement and no
    parse failure), which is what makes the fallback safe to trust rather
    than a second guess at the same question.
    """
    mapped = pr_by_task.get(task)
    if mapped is not None:
        return mapped
    found = _TASK_ID_PR.search(task)
    return found.group(1) if found else None


def _unattributable_verdicts(rows: list[dict[str, object]]) -> list[str]:
    """Verdict task ids that neither route can place on a PR, newest last.

    Fail loud rather than silently: a verdict nothing can attribute leaves a
    lineage looking undecided, and that is the precondition for dispatching a
    revise onto an approved or rejected lineage. Reported so the condition is
    visible in a collect instead of only reachable by hand.
    """
    pr_by_task = _pr_by_dispatched_task(rows)
    orphans: list[tuple[str, str]] = []
    for row in rows:
        if row.get("kind") != "a2a-verdict":
            continue
        task, stamp = row.get("task_id"), row.get("ts")
        if not isinstance(task, str) or not task:
            continue
        if _verdict_pr(task, pr_by_task) is None:
            orphans.append((str(stamp or ""), task))
    return [task for _, task in sorted(orphans)]


def _latest_verdicts_by_pr(rows: list[dict[str, object]]) -> dict[str, str]:
    """PR number -> the most recent verdict recorded for that lineage.

    Order matters and only the last one counts. A lineage is routinely
    revised several times before it is approved, and #26 shows the reverse is
    possible too: `approve` on 2026-08-30, then `revise` on 2026-09-03. Any
    caller that asks "is this approved" by looking for the presence of an
    approve verdict will answer yes for both, which is wrong for one of them.
    """
    latest: dict[str, tuple[str, str]] = {}
    pr_by_task = _pr_by_dispatched_task(rows)
    for row in rows:
        if row.get("kind") != "a2a-verdict":
            continue
        verdict, task, stamp = row.get("verdict"), row.get("task_id"), row.get("ts")
        if not isinstance(verdict, str) or not verdict:
            continue
        if not isinstance(task, str) or not isinstance(stamp, str):
            continue
        pr = _verdict_pr(task, pr_by_task)
        if pr is None:
            continue
        if pr not in latest or stamp > latest[pr][0]:
            latest[pr] = (stamp, verdict)
    return {pr: verdict for pr, (_, verdict) in latest.items()}


def _resolved_lineage_prs(rows: list[dict[str, object]]) -> set[str]:
    """Lineages that are decided, so no revision round is owed on them.

    Field case (2026-09-17): the deferral backfill recorded every historical
    `revise_author_offline` skip without asking whether that lineage had since
    been decided. Six of the sixteen the substitute gate then called due were
    already settled — five `approve`, one `reject`. Dispatching a revise on an
    approved lineage pushes a new head and invalidates the very verdict that
    approved it; dispatching one on a `reject` bypasses the owner decision
    `policies/REVIEW.md` reserves for it.
    """
    return {
        pr
        for pr, verdict in _latest_verdicts_by_pr(rows).items()
        if verdict in _TERMINAL_VERDICTS
    }


def _approve_lineage_prs(rows: list[dict[str, object]]) -> dict[str, str]:
    """Currently-approved PRs -> the EARLIEST `approve` timestamp for each.

    Two different questions, deliberately answered by one map: eligibility is
    the latest verdict (a lineage sent back to `revise` after an approve is
    not approved now), while the age a promotion has been owed runs from the
    first approve — re-approving after a revision round must not reset a clock
    that has been running for weeks.
    """
    latest = _latest_verdicts_by_pr(rows)
    pr_by_task = _pr_by_dispatched_task(rows)
    approved: dict[str, str] = {}
    for row in rows:
        if row.get("kind") != "a2a-verdict" or row.get("verdict") != "approve":
            continue
        task, stamp = row.get("task_id"), row.get("ts")
        if not isinstance(task, str) or not isinstance(stamp, str):
            continue
        # Same attribution as the eligibility map above, deliberately: reading
        # the two questions off different joins is how a PR ends up eligible
        # by one and ageless by the other.
        pr = _verdict_pr(task, pr_by_task)
        if pr is None or latest.get(pr) != "approve":
            continue
        if pr not in approved or stamp < approved[pr]:
            approved[pr] = stamp
    return approved


def _recorded_intake_states(
    rows: list[dict[str, object]],
) -> dict[str, dict[str, object]]:
    """PR number -> the last `a2a-intake-state` row written for it."""
    latest: dict[str, dict[str, object]] = {}
    for row in rows:
        if row.get("kind") != _INTAKE_STATE_KIND:
            continue
        pr = row.get("pr")
        if isinstance(pr, str):
            latest[pr] = row
    return latest


def _sweep_intake_states(
    config: Config, *, dry_run: bool
) -> list[dict[str, object]]:
    """Record whether an already-approved intake PR is still open.

    By default nothing downstream of an `approve` verdict is automated — the
    pipeline records the verdict and stops. Opt-in publisher flags
    (`auto-promote`, `auto-merge`, `autoclose`, `supersede-autoclose`) change
    that. Without them, "approved an hour ago" and "approved and forgotten"
    are the same observation from the ledger — 34 candidates piled up that
    way before anyone counted them by hand.

    `ccc_doctor` cannot close the gap by itself. It is offline by
    construction (local git/bash, never `gh`); the publisher's fleet-skills
    checkout is a `TemporaryDirectory` that does not outlive the run, so
    there is no local `approved/` inventory to compare against; and the
    receipt terminal status `pr-closed` is only ever reached for a receipt
    that was still pending, so it is absent for almost every lineage. The
    network read therefore belongs here, in collect, and the doctor reads the
    row this writes.

    Terminal is sticky: once CLOSED/MERGED is recorded the PR is never polled
    again — except a CLOSED written by an A2A arbitration close (#2435), whose
    comment promises that an owner reopen returns the PR to the loop; such a
    PR is re-polled and a row is written only when the state changed. An
    unreadable state writes nothing at all — a transient `gh` failure must
    not mark a still-open PR terminal, nor reopen a closed one.
    """
    rows = _ledger_rows(config)
    recorded = _recorded_intake_states(rows)
    arbiter_closed = {
        str(row.get("pr")) for row in rows if row.get("kind") == _ARBITRATION_CLOSED_KIND
    }
    processed: list[dict[str, object]] = []
    # Oldest approval first: the same FIFO reason as #1394. A window smaller
    # than the backlog must drain the longest-owed promotions, not the newest.
    for pr, approved_at in sorted(
        _approve_lineage_prs(rows).items(), key=lambda item: item[1]
    ):
        if len(processed) >= config.collect_window:
            break
        previous = recorded.get(pr)
        previous_state = str(previous.get("state", "")) if previous is not None else ""
        repoll = previous_state == "CLOSED" and pr in arbiter_closed
        if previous_state in _INTAKE_TERMINAL_STATES and not repoll:
            continue
        if dry_run:
            processed.append({"outcome": "would-poll-intake-state", "pr": pr})
            continue
        state = _pr_state(config, pr)
        if state is None:
            processed.append({"outcome": "intake-state-unreadable", "pr": pr})
            continue
        if repoll and state == previous_state:
            continue
        _append_ledger(
            config,
            {
                "ts": _utc_now(),
                "kind": _INTAKE_STATE_KIND,
                "pr": pr,
                "state": state,
                "approved_at": approved_at,
            },
        )
        processed.append(
            {"outcome": "intake-state-recorded", "pr": pr, "state": state}
        )
    # #3155: close the books on lineages that left (or never reached) the
    # approve path. Only approve lineages were ever polled, so a PR rejected,
    # discarded in bulk, closed by hand, or closed while its revision waited
    # on an offline author kept its last OPEN row — or no row — forever, and
    # doctor's `revise stall` / `unpromoted` aged 68 long-closed PRs for over
    # 100 days. Poll each once more, oldest first, inside what is left of the
    # same window, and record only a terminal state: an OPEN answer writes
    # nothing and is asked again next cycle.
    for pr in _closure_owed_prs(rows, recorded):
        if len(processed) >= config.collect_window:
            break
        if dry_run:
            processed.append({"outcome": "would-poll-closure", "pr": pr})
            continue
        state = _pr_state(config, pr)
        if state is None:
            processed.append({"outcome": "intake-state-unreadable", "pr": pr})
            continue
        if state not in _INTAKE_TERMINAL_STATES:
            continue
        _append_ledger(
            config,
            {"ts": _utc_now(), "kind": _INTAKE_STATE_KIND, "pr": pr, "state": state, "reconciled": True},
        )
        processed.append({"outcome": "intake-closure-recorded", "pr": pr, "state": state})
    return processed


_REJECT_CLOSED_KIND = "a2a-reject-closed"


def _closure_owed_prs(
    rows: list[dict[str, object]], recorded: dict[str, dict[str, object]]
) -> list[str]:
    """PRs owed a terminal-state record, oldest evidence first (#3155).

    A PR is owed one when the ledger shows it was left waiting — a
    `revise_author_offline` skip, a deferred revision, or a recorded OPEN
    state — and nothing since says it ended: no terminal intake state and no
    superseded/promoted/arbitration/CI-red/reject close row. Approve lineages
    are left to the approve loop above, which already polls them.
    """
    approve = set(_approve_lineage_prs(rows))
    closed_kinds = {
        _SUPERSEDED_KIND, _PROMOTED_KIND, _ARBITRATION_CLOSED_KIND,
        _CI_RED_CLOSED_KIND, _REJECT_CLOSED_KIND,
    }
    closed = {str(row.get("pr")) for row in rows if row.get("kind") in closed_kinds}
    first_seen: dict[str, str] = {}
    for row in rows:
        pr, stamp, kind = row.get("pr"), row.get("ts"), row.get("kind")
        if not isinstance(pr, str) or not pr.isdigit() or not isinstance(stamp, str):
            continue
        owed = (
            kind == "a2a-revise-deferred"
            or (kind == "a2a-revise-comment" and "revise_author_offline" in str(row.get("marker", "")))
            or (kind == _INTAKE_STATE_KIND and row.get("state") == "OPEN")
        )
        if owed and (pr not in first_seen or stamp < first_seen[pr]):
            first_seen[pr] = stamp
    out: list[str] = []
    for pr, _stamp in sorted(first_seen.items(), key=lambda item: item[1]):
        if pr in approve or pr in closed:
            continue
        last = recorded.get(pr)
        if last is not None and str(last.get("state", "")) in _INTAKE_TERMINAL_STATES:
            continue
        out.append(pr)
    return out


_PROMOTED_KIND = "a2a-intake-promoted"


def _candidate_trees_by_pr(rows: list[dict[str, object]]) -> dict[str, str]:
    """PR number -> the published candidate's `tree_sha256`.

    The publish row is the only ledger row that carries the candidate tree
    hash, and it is written as the publish outcome dict plus a timestamp — so
    it has no `kind` at all. Matching on the fields it does carry is therefore
    deliberate, not a shortcut.
    """
    trees: dict[str, str] = {}
    for row in rows:
        if row.get("kind") is not None:
            continue
        tree = row.get("tree_sha256")
        found = re.search(r"/pull/(\d+)", str(row.get("url") or ""))
        if isinstance(tree, str) and len(tree) == 64 and found:
            trees[found.group(1)] = tree
    return trees


def _promoted_source_trees(config: Config) -> dict[str, str]:
    """`source_tree_sha256` -> `approved/<audience>/<name>` on current base.

    One shallow clone instead of one contents API call per `approval.json`:
    the tree already holds ~75 of them and gains one on every promotion. Same
    clone shape `_publish` already uses, and it never writes to the remote.
    """
    promoted: dict[str, str] = {}
    with tempfile.TemporaryDirectory(
        prefix="skill-promoted-", dir=config.promotion_state_dir
    ) as raw:
        work = Path(raw) / "repo"
        _run(
            ["git", "clone", "--quiet", "--depth", "1", "--branch", config.base,
             config.remote, str(work)]
        )
        for path in sorted(work.glob("approved/*/*/approval.json")):
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                # A malformed approval.json is someone else's bug to fix; it
                # must not decide whether an unrelated intake PR stays open.
                continue
            source = document.get("source_tree_sha256")
            if isinstance(source, str) and len(source) == 64:
                promoted[source] = path.parent.relative_to(work).as_posix()
    return promoted


def _sweep_promoted_intakes(
    config: Config, *, dry_run: bool
) -> list[dict[str, object]]:
    """Close intake PRs whose candidate is provably already under `approved/`.

    The evidence is the same one a human uses by hand: the promoted
    `approval.json` records `source_tree_sha256`, and an intake PR is closed
    only when that hash equals the candidate tree this publisher actually
    published for it. Equality of a 64-char content hash is the whole test —
    no name matching, no title parsing, nothing an operator has to trust.

    Scope is deliberately narrow. `policies/REVIEW.md` forbids auto-close for
    a `reject` verdict, which "keeps the PR open for an owner decision"; this
    pass only ever touches lineages that carry an `approve` verdict and whose
    content is already merged, where the PR is not a decision point but a
    leftover. 32 of them were closed by hand on 2026-09-17 with exactly this
    check and no mismatches.

    Default OFF (`promote_autoclose_enabled`). A publisher that has not opted
    in behaves exactly as before.
    """
    # Read defensively, as the substitute gate does for its own threshold: a
    # real Config always carries the field, but the suite builds partial
    # SimpleNamespace configs and an absent flag must mean OFF, never a crash
    # in the middle of a collect that has already published and dispatched.
    if not getattr(config, "promote_autoclose_enabled", False):
        return []
    rows = _ledger_rows(config)
    open_prs = {
        pr
        for pr, row in _recorded_intake_states(rows).items()
        if str(row.get("state", "")) == "OPEN"
    }
    approved_at = _approve_lineage_prs(rows)
    trees = _candidate_trees_by_pr(rows)
    pending = sorted(
        (pr for pr in open_prs if pr in approved_at and pr in trees), key=int
    )[: config.collect_window]
    if not pending:
        return []
    if dry_run:
        return [{"outcome": "would-close-promoted-intake", "pr": pr} for pr in pending]
    promoted = _promoted_source_trees(config)
    processed: list[dict[str, object]] = []
    for pr in pending:
        tree = trees[pr]
        path = promoted.get(tree)
        if path is None:
            # Approved but not yet promoted — the normal state this pass must
            # leave alone. `check_skill_promotion_unpromoted` is what ages it.
            processed.append({"outcome": "awaiting-promotion", "pr": pr})
            continue
        body = (
            "승격 완료로 종료합니다.\n\n"
            f"- 이 후보는 `{path}`에 승격되었습니다.\n"
            f"- `approval.json`의 `source_tree_sha256`(`{tree[:12]}…`)가 이 "
            "intake 후보 트리와 정확히 일치함을 확인했습니다.\n"
            "- `policies/REVIEW.md`의 no-auto-close는 `reject` verdict에 적용됩니다. "
            "이 계보는 `approve` verdict이고 내용이 이미 머지되어 있어 그 범위가 "
            "아닙니다.\n"
            "- intake 브랜치는 검토 전용이므로 merge되지 않고 종료됩니다.\n"
        )
        try:
            _run(["gh", "pr", "close", pr, "--repo", config.repo, "--comment", body])
        except PromotionError as error:
            processed.append(
                {"outcome": "close-failed", "pr": pr, "code": error.code}
            )
            continue
        _append_ledger(
            config,
            {
                "ts": _utc_now(),
                "kind": _PROMOTED_KIND,
                "pr": pr,
                "approved_path": path,
                "tree_sha256": tree,
            },
        )
        # The state is known first-hand now, so record it rather than waiting a
        # cycle: terminal is sticky, and the doctor stops counting it at once.
        _append_ledger(
            config,
            {
                "ts": _utc_now(),
                "kind": _INTAKE_STATE_KIND,
                "pr": pr,
                "state": "CLOSED",
                "approved_at": approved_at[pr],
            },
        )
        processed.append(
            {"outcome": "intake-closed", "pr": pr, "approved_path": path}
        )
    return processed


_SUPERSEDED_KIND = "a2a-intake-superseded"
_PROMOTE_PR_KIND = "a2a-promote-pr"


def _publish_lineage_groups(
    rows: list[dict[str, object]],
) -> dict[tuple[str, str, str], list[dict[str, str]]]:
    """(node, name, provider) -> published intake PRs with 64-char trees."""
    groups: dict[tuple[str, str, str], dict[str, dict[str, str]]] = {}
    for row in rows:
        if row.get("kind") is not None:
            continue
        node, name, provider = row.get("node"), row.get("name"), row.get("provider")
        tree = row.get("tree_sha256")
        pr = _pr_number_from_url(str(row.get("url") or ""))
        if not (
            isinstance(node, str) and node
            and isinstance(name, str) and name
            and isinstance(provider, str) and provider
            and isinstance(tree, str) and len(tree) == 64
            and pr
        ):
            continue
        key = (node, name, provider)
        item = {"pr": pr, "tree": tree, "ts": str(row.get("ts") or "")}
        bucket = groups.setdefault(key, {})
        previous = bucket.get(pr)
        if previous is None or item["ts"] >= previous["ts"]:
            bucket[pr] = item
    return {key: list(bucket.values()) for key, bucket in groups.items()}


def _reject_lineage_prs(rows: list[dict[str, object]]) -> set[str]:
    """PRs whose *latest* verdict is reject — owner decision, never auto-close."""
    return {pr for pr, verdict in _latest_verdicts_by_pr(rows).items() if verdict == "reject"}


def _sweep_superseded_intakes(
    config: Config, *, dry_run: bool
) -> list[dict[str, object]]:
    """Close older intake PRs when a newer tree for the same lineage exists.

    Evidence is the publisher ledger, not title parsing: two kind-less publish
    rows share (node, name, provider) and different `tree_sha256` values. The
    highest PR number is kept; older OPEN PRs close. A `reject` latest verdict
    is an owner decision point (policies/REVIEW.md) and is never closed here.

    Default OFF (`supersede_autoclose_enabled`).
    """
    if not getattr(config, "supersede_autoclose_enabled", False):
        return []
    rows = _ledger_rows(config)
    recorded = _recorded_intake_states(rows)
    rejected = _reject_lineage_prs(rows)
    pending: list[tuple[str, str, str]] = []  # old_pr, new_pr, old_tree
    for _key, items in _publish_lineage_groups(rows).items():
        if len(items) < 2:
            continue
        ordered = sorted(items, key=lambda item: int(item["pr"]))
        newest = ordered[-1]
        for old in ordered[:-1]:
            state = str(recorded.get(old["pr"], {}).get("state") or "OPEN")
            if state in _INTAKE_TERMINAL_STATES:
                continue
            if old["pr"] in rejected:
                continue
            pending.append((old["pr"], newest["pr"], old["tree"]))
    pending = pending[: config.collect_window]
    if not pending:
        return []
    if dry_run:
        return [
            {"outcome": "would-close-superseded-intake", "pr": old, "superseded_by": new}
            for old, new, _tree in pending
        ]
    processed: list[dict[str, object]] = []
    for old, new, tree in pending:
        body = (
            "신규 후보가 게시되어 종료합니다.\n\n"
            f"- 같은 계보 `{old}` → `{new}` (새 tree가 다른 intake PR).\n"
            f"- 이 PR 후보 tree `{tree[:12]}…` 은 더 이상 최신이 아닙니다.\n"
            "- `policies/REVIEW.md`의 no-auto-close는 `reject` verdict에 적용됩니다. "
            "이 계보는 reject가 아닙니다.\n"
            "- intake 브랜치는 검토 전용이므로 merge되지 않고 종료됩니다.\n"
        )
        try:
            _run(["gh", "pr", "close", old, "--repo", config.repo, "--comment", body])
        except PromotionError as error:
            processed.append({"outcome": "close-failed", "pr": old, "code": error.code})
            continue
        _append_ledger(
            config,
            {
                "ts": _utc_now(),
                "kind": _SUPERSEDED_KIND,
                "pr": old,
                "superseded_by": new,
                "tree_sha256": tree,
            },
        )
        _append_ledger(
            config,
            {
                "ts": _utc_now(),
                "kind": _INTAKE_STATE_KIND,
                "pr": old,
                "state": "CLOSED",
            },
        )
        processed.append(
            {"outcome": "intake-superseded-closed", "pr": old, "superseded_by": new}
        )
    return processed


def _latest_promote_prs(rows: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    """PR number -> last `a2a-promote-pr` row (state is sticky via last write)."""
    latest: dict[str, dict[str, object]] = {}
    for row in rows:
        if row.get("kind") != _PROMOTE_PR_KIND:
            continue
        pr = str(row.get("pr") or "")
        if pr:
            latest[pr] = row
    return latest


_PROMOTE_READY_KIND = "a2a-promote-ready"


def _record_promote_ready(config: Config, pr: str, head: str) -> None:
    """Note that this publisher, not a human, marked promote PR `pr` ready (#2360).

    Best effort: a missing row only makes the supersede sweep treat the PR as
    human-edited and leave it open — the safe direction.
    """
    if not pr or not head:
        return
    try:
        _append_ledger(
            config, {"ts": _utc_now(), "kind": _PROMOTE_READY_KIND, "pr": pr, "head": head}
        )
    except PromotionError:
        pass


def _promote_ready_heads(rows: list[dict[str, object]]) -> dict[str, str]:
    """PR number -> head this publisher last marked ready (#2360)."""
    heads: dict[str, str] = {}
    for row in rows:
        if row.get("kind") != _PROMOTE_READY_KIND:
            continue
        pr, head = str(row.get("pr") or ""), str(row.get("head") or "")
        if pr and head:
            heads[pr] = head
    return heads


def _checks_green(rollup: object) -> bool | None:
    """True if every reported check succeeded; None if still running; False on fail."""
    if not isinstance(rollup, list) or not rollup:
        return None
    pending = False
    for item in rollup:
        if not isinstance(item, dict):
            continue
        conclusion = str(item.get("conclusion") or "")
        status = str(item.get("status") or "")
        if conclusion in {"FAILURE", "CANCELLED", "TIMED_OUT", "STARTUP_FAILURE"}:
            return False
        if conclusion not in {"SUCCESS", "NEUTRAL", "SKIPPED"} or status in {
            "QUEUED", "IN_PROGRESS", "PENDING",
        }:
            pending = True
    if pending:
        return None
    return True


def _sweep_promote_merge(
    config: Config, *, dry_run: bool
) -> list[dict[str, object]]:
    """Mark-ready and squash-merge mechanical promote PRs this publisher opened.

    A batch that recorded identity hits is never readied or merged on the
    pre-L3 path — it stays for a human. With L3 on (#2394) it may re-enter
    the L3 path once a human marked it ready, if `_identity_reentry` finds
    only the flagged lines replaced and the rescan clean; it is then merged
    only on an L3 approval of that exact head, never on today's plain merge.
    Does not wait for CI: pending checks return `waiting-checks` and retry next
    collect. Never uses `--admin`.

    Default OFF (`auto_merge_promote_enabled`).
    """
    if not getattr(config, "auto_merge_promote_enabled", False):
        return []
    rows = _ledger_rows(config)
    pending = [
        row for row in _latest_promote_prs(rows).values()
        if str(row.get("state") or "OPEN") == "OPEN"
        # A superseded batch left open for a human (#2011) is replaced by a
        # newer promote PR; merging both would stage the same skills twice.
        and not row.get("superseded_by")
    ][: config.collect_window]
    if not pending:
        return []
    mode = str(getattr(config, "auto_approve_mode", "off"))
    if dry_run:
        return _promote_sweep_preview(pending, mode)
    processed: list[dict[str, object]] = []
    notify: dict[str, list[str]] = {"approved": [], "dry-run": [], "failed": []}
    for row in pending:
        pr = str(row.get("pr") or "")
        if not pr:
            continue
        identity = bool(row.get("identity_hits"))
        if identity and mode == "off":
            # No L3, no re-entry: exactly the pre-#2394 hold, no API call.
            processed.append({"outcome": "needs-human-identity", "pr": pr})
            continue
        try:
            viewed = _run([
                "gh", "pr", "view", pr, "--repo", config.repo,
                "--json",
                "isDraft,mergeable,mergeStateStatus,statusCheckRollup,state,headRefOid,reviewRequests",
            ])
            payload = json.loads(viewed.stdout.decode("utf-8"))
        except (PromotionError, UnicodeDecodeError, json.JSONDecodeError):
            processed.append({"outcome": "promote-pr-unreadable", "pr": pr})
            continue
        if str(payload.get("state") or "") in {"MERGED", "CLOSED"}:
            _append_ledger(
                config,
                {"ts": _utc_now(), "kind": _PROMOTE_PR_KIND, "pr": pr,
                 "state": str(payload.get("state")), "url": row.get("url")},
            )
            processed.append({"outcome": "promote-pr-already-terminal", "pr": pr})
            continue
        if identity:
            eligible, decision = _identity_reentry(config, rows, row, payload)
            processed.append(decision)
            if not eligible:
                continue
        elif payload.get("isDraft") is True:
            try:
                _run(["gh", "pr", "ready", pr, "--repo", config.repo])
            except PromotionError as error:
                processed.append({"outcome": "ready-failed", "pr": pr, "code": error.code})
                continue
            # #2360: a PR this sweep marked ready is still generator output.
            # Without this row the supersede sweep saw "not a draft" and took
            # the publisher's own `gh pr ready` for a human edit, so no
            # superseded promote batch was ever auto-closed. The head binds
            # the claim: any later push (or force-push) changes it.
            _record_promote_ready(config, pr, str(payload.get("headRefOid") or ""))
        green = _checks_green(payload.get("statusCheckRollup"))
        if green is False:
            processed.append({"outcome": "promote-pr-checks-failed", "pr": pr})
            continue
        if green is None or str(payload.get("mergeable")) not in {"MERGEABLE"}:
            processed.append({"outcome": "waiting-checks", "pr": pr})
            continue
        processed += _approve_and_merge_promote_pr(
            config, row, payload, mode=mode, notify=notify, require_approval=identity
        )
    _notify_promote_autoapprove(config, notify)
    return processed


def _promote_sweep_preview(
    pending: list[dict[str, object]], mode: str
) -> list[dict[str, object]]:
    """Dry-run sweep: `would-...` outcomes only — no API call, no ledger row.
    With L3 on, an identity batch notes it would be rescanned (#2394) once a
    human marks it ready."""
    held: list[dict[str, object]] = []
    for row in pending:
        if row.get("identity_hits"):
            item: dict[str, object] = {"outcome": "would-hold-identity-hits", "pr": row.get("pr")}
            if mode != "off":
                item["rescan"] = "would-rescan-when-ready"
            held.append(item)
    return [
        {"outcome": "would-merge-promote-pr", "pr": row.get("pr")}
        for row in pending if not row.get("identity_hits")
    ] + held


def _approve_and_merge_promote_pr(
    config: Config,
    row: dict[str, object],
    payload: dict[str, object],
    *,
    mode: str,
    notify: dict[str, list[str]],
    require_approval: bool = False,
) -> list[dict[str, object]]:
    """The green + MERGEABLE tail of the sweep: optional #2239 L3 approval,
    then the merge attempt. Off = exactly the pre-L3 merge call.

    `require_approval` (an identity batch that re-entered, #2394): without an
    L3 approval of this exact head there is no merge attempt at all — the
    human-edited batch goes back to human review instead of today's merge."""
    pr = str(row.get("pr") or "")
    out: list[dict[str, object]] = []
    merge_argv = [
        # No --delete-branch: fleet-skills main has a merge queue and gh
        # refuses -d there (every pre-#2239 sweep merge failed on it); the
        # repo deletes merged branches itself (delete_branch_on_merge).
        "gh", "pr", "merge", pr, "--repo", config.repo, "--squash",
    ]
    approved_head = ""
    if mode != "off":
        approval = _promote_autoapprove(
            config, row, payload, mode=mode, was_draft=payload.get("isDraft") is True
        )
        out.append(approval)
        if approval.get("new") is True:
            notify["approved" if mode == "true" else "dry-run"].append(pr)
        if approval.get("notify_failure") is True:
            notify.setdefault("failed", []).append(f"{pr}:{approval.get('code')}")
        if approval["outcome"] == "promote-autoapproved":
            approved_head = str(approval["head_sha"])
            # fleet-skills main has a merge queue: gh refuses `-d` there
            # (the repo deletes merged heads itself) and `merge` enqueues.
            # --match-head-commit binds the merge to the approved head.
            merge_argv = [
                "gh", "pr", "merge", pr, "--repo", config.repo,
                "--squash", "--match-head-commit", approved_head,
            ]
    if require_approval and not approved_head:
        return [*out, {"outcome": "needs-human-identity", "pr": pr, "code": "not_autoapproved"}]
    if not approved_head and str(payload.get("mergeStateStatus") or "") == "BLOCKED":
        # Branch protection still wants something this sweep did not provide
        # (a review, typically). On a repo with auto-merge allowed, `gh pr
        # merge` would not fail here: it enables auto-merge and exits 0, and
        # the ledger used to record that as MERGED — hiding a still-open
        # batch from `_open_promote_prs`, which then opened a duplicate every
        # tick (fleet-skills #435–#456, #2264). Wait for the human instead.
        return [*out, {"outcome": "waiting-review", "pr": pr}]
    try:
        _run(merge_argv)
    except PromotionError as error:
        return [*out, {"outcome": "merge-failed", "pr": pr, "code": error.code}]
    if approved_head:
        # A merge queue only enqueues here, so MERGED is not known yet: the
        # next sweep's live read records the terminal state (and a still-
        # queued PR re-enqueues as a no-op, its approval already recorded).
        return [*out, {"outcome": "promote-pr-merge-requested", "pr": pr, "head_sha": approved_head}]
    # `gh pr merge` exiting 0 is not proof of a merge: it also returns 0 after
    # enqueueing (merge queue) or after enabling auto-merge. Record MERGED only
    # when GitHub says so; anything else leaves the row OPEN for the next
    # sweep's live read (#2264).
    landed = _promote_merge_landed(config, pr)
    if landed is None:
        return [*out, {"outcome": "promote-pr-merge-unverified", "pr": pr}]
    state, auto_merge = landed
    if state == "MERGED":
        _append_ledger(
            config,
            {"ts": _utc_now(), "kind": _PROMOTE_PR_KIND, "pr": pr,
             "state": "MERGED", "url": row.get("url")},
        )
        return [*out, {"outcome": "promote-pr-merged", "pr": pr}]
    if auto_merge:
        return [*out, {"outcome": "promote-pr-auto-merge-enabled", "pr": pr}]
    return [*out, {"outcome": "promote-pr-merge-pending", "pr": pr, "state": state}]


def _promote_merge_landed(config: Config, pr: str) -> tuple[str, bool] | None:
    """Live ``(state, auto_merge_enabled)`` of a promote PR right after a merge
    attempt, or None when GitHub cannot be read (then nothing is recorded)."""
    try:
        viewed = _run([
            "gh", "pr", "view", pr, "--repo", config.repo,
            "--json", "state,autoMergeRequest",
        ])
        payload = json.loads(viewed.stdout.decode("utf-8"))
    except (PromotionError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    state = str(payload.get("state") or "")
    if state not in {"OPEN", "CLOSED", "MERGED"}:
        return None
    return state, bool(payload.get("autoMergeRequest"))


# #2239 L3 — policy-gated approval of mechanical promote PRs. The owner's
# standing approval (flag file / env `true`) replaces the per-call fresh
# approval of gh-pr-flow ONLY for promote PRs this publisher opened, and only
# after every check below passed on the exact head being approved.
_PROMOTE_AUTOAPPROVE_KIND = "a2a-promote-autoapprove"
_AUTOAPPROVE_MAX_FAILURES = 3
_AUTOAPPROVE_TIMEOUT_SEC = 180
_HEAD_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_DIFF_GIT_RE = re.compile(r"^diff --git a/(\S+) b/(\S+)$")


def _autoapprove_rows(config: Config, pr: str, head: str, mode: str) -> list[dict[str, object]]:
    return [
        row for row in _ledger_rows(config)
        if row.get("kind") == _PROMOTE_AUTOAPPROVE_KIND
        and str(row.get("pr")) == pr and row.get("head_sha") == head and row.get("mode") == mode
    ]


def _parse_pr_diff(text: str) -> tuple[list[str], dict[str, list[str]], set[str]]:
    """(every path the diff touches, added lines per file, reason codes).

    Fail-closed: anything this parser does not recognise is a reason, not a
    skip — quoted/space paths, binary patches, symlinks and submodules all
    need a human.
    """
    paths: list[str] = []
    added: dict[str, list[str]] = {}
    reasons: set[str] = set()
    current: str | None = None
    in_hunk = False
    for line in text.split("\n"):
        if line.startswith("diff --git "):
            in_hunk = False
            match = _DIFF_GIT_RE.match(line)
            if match is None:
                reasons.add("diff_header_unparsed")
                current = None
                continue
            paths += [match.group(1), match.group(2)]
            current = match.group(2)
            added.setdefault(current, [])
            continue
        if current is None:
            if line.strip():
                reasons.add("diff_header_unparsed")
            continue
        if in_hunk:
            if line.startswith("+"):
                added[current].append(line[1:])
            elif not (line == "" or line.startswith((" ", "-", "\\", "@@"))):
                reasons.add("diff_line_unparsed")
            continue
        if line.startswith("@@"):
            in_hunk = True
        else:
            _diff_header_line(line, paths, reasons)
    if not paths:
        reasons.add("diff_empty")
    return paths, added, reasons


def _diff_header_line(line: str, paths: list[str], reasons: set[str]) -> None:
    """One extended-header line of a file section (before its first hunk)."""
    if line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
        paths.append(line.split(" ", 2)[2])
    elif line.startswith(("--- a/", "+++ b/")):
        paths.append(line[6:])
    elif line.startswith(("Binary files ", "GIT binary patch")):
        reasons.add("diff_binary_file")
    elif "mode 120000" in line:
        reasons.add("diff_symlink")
    elif "mode 160000" in line:
        reasons.add("diff_submodule")


def _autoapprove_path_ok(path: str, names: set[str]) -> bool:
    parts = path.split("/")
    return (
        len(parts) >= 4
        and parts[0] == "approved"
        and parts[1] in _AUDIENCES
        and parts[2] in names
        and all(part not in {"", ".", ".."} for part in parts)
    )


def _autoapprove_scan(config: Config, row: dict[str, object], pr: str, head: str) -> list[str]:
    """Reason codes that block auto-approval of this exact head ([] = clear).

    The creation-time identity scan saw only each staged SKILL.md; this one
    sees the full PR diff as it stands now, so support files and any later
    human commit are covered. Codes only — never a matched value.
    """
    staged_names = row.get("staged_names")
    names = {
        name for name in staged_names if isinstance(name, str)
    } if isinstance(staged_names, list) else set()
    if not names:
        return ["staged_names_missing"]
    if not row.get("identity_hits") and str(row.get("creation_head") or "").lower() != head:
        # The generator verified the tree hashes at its own commit. A batch
        # with identity hits has its own check for later edits (#2394).
        return ["head_not_generator_commit"]
    try:
        diff = _run(["gh", "pr", "diff", pr, "--repo", config.repo, "--color", "never"])
        text = diff.stdout.decode("utf-8")
        reread = _run(["gh", "pr", "view", pr, "--repo", config.repo, "--json", "headRefOid"])
        after = json.loads(reread.stdout.decode("utf-8"))
    except PromotionError as error:
        return [f"diff_{error.code}"]
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ["diff_unreadable"]
    # The diff carries no head: bracketing it between two reads of the same
    # head pins it to exactly the commit the relay is asked to approve.
    if str(after.get("headRefOid") or "").lower() != head:
        return ["head_changed"]
    paths, added, reasons = _parse_pr_diff(text)
    if any(not _autoapprove_path_ok(path, names) for path in paths):
        reasons.add("path_outside_allowlist")
    candidates = row.get("candidates")
    trees = {
        str(key).split(":", 1)[1] for key in candidates if ":" in str(key)
    } if isinstance(candidates, list) else set()
    nodes = _promote_worker_nodes(config)
    for path, lines in added.items():
        content = "\n".join(lines)
        parts = path.split("/")
        if len(parts) == 4 and parts[3] == "approval.json":
            # Generator-owned and hash-bearing (the 64-hex tree trips the
            # generic `possible-token` pattern), so it gets an exact-shape
            # check instead of the free-text scan.
            if not _approval_json_ok(content, parts[2], trees):
                reasons.add("approval_json_invalid")
        else:
            try:
                _scan_text(content.encode("utf-8"))
            except PromotionError as error:
                reasons.add(f"scan_{error.code}")
        for hit in _promote_identity_hits(content, nodes):
            reasons.add(f"identity_{str(hit.get('kind')).replace('-', '_')}")
    return sorted(reasons)


_APPROVED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")


def _approval_json_ok(content: str, name: str, trees: set[str]) -> bool:
    """Exactly what `_promote_stage` writes for `name`, bound to a reviewed
    tree of this batch when the ledger row recorded the candidate set."""
    try:
        value = json.loads(content)
    except json.JSONDecodeError:
        return False
    if not isinstance(value, dict) or set(value) != {
        "schema_version", "source_candidate_id", "source_tree_sha256", "approved_at",
    }:
        return False
    tree = value.get("source_tree_sha256")
    return (
        value.get("schema_version") == 1
        and isinstance(tree, str)
        and re.fullmatch(r"[0-9a-f]{64}", tree) is not None
        and value.get("source_candidate_id") == f"{name}-{tree[:12]}"
        and isinstance(value.get("approved_at"), str)
        and _APPROVED_AT_RE.fullmatch(str(value["approved_at"])) is not None
        and (not trees or tree in trees)
    )


# #2394 (owner decision 2026-10-20, "narrow re-entry"): a promote batch whose
# creation-time scan found identity hits may re-enter the L3 path only when
# the edits since the generator commit touch exactly the flagged lines of the
# flagged SKILL.md files — same file, same line numbers, no line added or
# removed, no other file — and a rescan of the exact head finds no hit there.
# Anything else stays human review + merge, so a human edit is never approved
# unreviewed beyond the lines the generator itself pointed at. The decision
# is recorded per (creation head, head) as `a2a-promote-rescan` (codes only).
_PROMOTE_RESCAN_KIND = "a2a-promote-rescan"
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
# `str.splitlines()` (how creation hit lines were numbered) breaks on more
# than `\n`; git numbers by `\n` alone. Any of these makes the two line
# numberings disagree, so the flagged-line check cannot be trusted.
_AMBIGUOUS_LINE_BREAK_RE = re.compile("[\r\x0b\x0c\x1c\x1d\x1e\x85  ]")
# GitHub's compare API lists at most 300 files.
_COMPARE_MAX_FILES = 300


def _local_head(work: Path) -> str:
    """The commit `work` has checked out, or "" when it cannot be read."""
    try:
        head = _run(["git", "rev-parse", "HEAD"], cwd=work).stdout.decode("utf-8").strip().lower()
    except (PromotionError, UnicodeDecodeError):
        return ""
    return head if _HEAD_SHA_RE.fullmatch(head) else ""


def _identity_hit_lines(row: dict[str, object]) -> dict[str, set[int]] | None:
    """Staged SKILL.md path -> creation-time hit line numbers (None = malformed).

    `_promote` scans each staged SKILL.md and stages every skill under the
    default audience, so the path follows from the recorded name. A moved
    directory therefore shows up as another file changing — human review.
    """
    hits, names = row.get("identity_hits"), row.get("staged_names")
    if not isinstance(hits, list) or not hits or not isinstance(names, list):
        return None
    lines_by_path: dict[str, set[int]] = {}
    for entry in hits:
        if not isinstance(entry, dict):
            return None
        name, found = entry.get("name"), entry.get("hits")
        if (
            not isinstance(name, str) or not _NAME_RE.fullmatch(name) or name not in names
            or not isinstance(found, list) or not found
        ):
            return None
        path = f"approved/{_PROMOTE_DEFAULT_AUDIENCE}/{name}/SKILL.md"
        bucket = lines_by_path.setdefault(path, set())
        for hit in found:
            line = hit.get("line") if isinstance(hit, dict) else None
            if not isinstance(line, int) or isinstance(line, bool) or line < 1:
                return None
            bucket.add(line)
    return lines_by_path


def _patch_hunks(
    patch: str,
) -> tuple[list[tuple[tuple[int, int, int, int], list[str]]], set[str]]:
    """((old start, old len, new start, new len), body) per hunk; any line
    this cannot place in a hunk fails the whole patch closed."""
    hunks: list[tuple[tuple[int, int, int, int], list[str]]] = []
    lines = patch.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    for line in lines:
        if line.startswith("@@"):
            match = _HUNK_HEADER_RE.match(line)
            if match is None:
                return [], {"patch_unparsed"}
            old_len, new_len = (int(g) if g is not None else 1 for g in match.group(2, 4))
            hunks.append(((int(match.group(1)), old_len, int(match.group(3)), new_len), []))
        elif not hunks:
            return [], {"patch_unparsed"}
        else:
            hunks[-1][1].append(line)
    return hunks, set()


def _hunk_reasons(
    header: tuple[int, int, int, int], body: list[str], removed: set[int], added: set[int]
) -> set[str]:
    """Walk one hunk, collecting replaced line numbers into removed/added."""
    old, old_len, new, new_len = header
    reasons: set[str] = set()
    if old != new or old_len != new_len:
        reasons.add("line_count_changed")
    ends = (old + old_len, new + new_len)
    for line in body:
        if line.startswith("\\"):
            continue  # "\ No newline at end of file" — the -/+ pair carries it
        if _AMBIGUOUS_LINE_BREAK_RE.search(line[1:]):
            reasons.add("line_breaks_ambiguous")
        if line.startswith("-"):
            removed.add(old)
            old += 1
        elif line.startswith("+"):
            added.add(new)
            new += 1
        elif line.startswith(" "):
            if old != new:
                reasons.add("line_count_changed")
            old, new = old + 1, new + 1
        else:
            reasons.add("patch_unparsed")
    if (old, new) != ends:
        reasons.add("patch_count_mismatch")
    return reasons


def _flagged_patch_lines(patch: str, allowed: set[int]) -> tuple[set[int], set[str]]:
    """(replaced line numbers, reason codes) for one file's unified patch.

    Clear only when every hunk replaces lines in place: each removed line is
    re-added at the same number, the old and new numbering never drift
    apart, and every replaced number is a creation-time hit line.
    """
    hunks, reasons = _patch_hunks(patch)
    removed: set[int] = set()
    added: set[int] = set()
    for header, body in hunks:
        reasons |= _hunk_reasons(header, body, removed, added)
    if removed != added:
        reasons.add("line_count_changed")
    if not removed and not added:
        reasons.add("patch_empty")
    if (removed | added) - allowed:
        reasons.add("unflagged_line_changed")
    return removed, reasons


def _compare_reasons(payload: object, allowed: dict[str, set[int]]) -> set[str]:
    """Reason codes for a `compare/<creation>...<head>` payload ([] = only
    flagged lines replaced in place, in flagged files, on linear history)."""
    if not isinstance(payload, dict):
        return {"compare_unreadable"}
    reasons: set[str] = set()
    # "ahead" + behind_by 0 = the creation commit is an ancestor of the head:
    # a force-push that rewrote the generator commit is not an edit on it.
    if (
        payload.get("status") != "ahead" or payload.get("behind_by") != 0
        or not isinstance(payload.get("ahead_by"), int) or int(payload["ahead_by"]) < 1
    ):
        reasons.add("history_not_linear")
    files = payload.get("files")
    if not isinstance(files, list) or not files:
        return reasons | {"compare_files_missing"}
    if len(files) >= _COMPARE_MAX_FILES:
        reasons.add("compare_files_truncated")
    seen: set[str] = set()
    for item in files:
        if not isinstance(item, dict):
            reasons.add("compare_unreadable")
            continue
        path = item.get("filename")
        if not isinstance(path, str) or path not in allowed or item.get("previous_filename"):
            reasons.add("other_file_changed")
            continue
        if path in seen:
            reasons.add("compare_unreadable")
            continue
        seen.add(path)
        if item.get("status") != "modified":
            reasons.add("file_not_modified_in_place")
        additions, deletions = item.get("additions"), item.get("deletions")
        if (
            not isinstance(additions, int) or not isinstance(deletions, int)
            or additions != deletions
        ):
            reasons.add("line_count_changed")
        patch = item.get("patch")
        if not isinstance(patch, str) or not patch:
            reasons.add("patch_missing")
            continue
        removed, patch_reasons = _flagged_patch_lines(patch, allowed[path])
        reasons |= patch_reasons
        if not isinstance(deletions, int) or len(removed) != deletions:
            reasons.add("patch_count_mismatch")
    return reasons


def _identity_rescan(
    config: Config, row: dict[str, object], creation: str, head: str
) -> tuple[list[str], bool]:
    """(reason codes, transient) for re-entering L3 at `head` ([] = eligible).

    Both reads are pinned to commit SHAs, so the answer belongs to exactly
    this (creation, head) pair. `transient` marks a read failure — not a
    decision, so it is not recorded and the next sweep retries.
    """
    allowed = _identity_hit_lines(row)
    if allowed is None:
        return ["identity_hits_malformed"], False
    if creation == head:
        return ["no_edit_since_creation"], False
    try:
        compared = _run(["gh", "api", f"repos/{config.repo}/compare/{creation}...{head}"])
        payload = json.loads(compared.stdout.decode("utf-8"))
    except PromotionError as error:
        return [f"compare_{error.code}"], True
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ["compare_unreadable"], True
    reasons = _compare_reasons(payload, allowed)
    if reasons:
        return sorted(reasons), False
    nodes = _promote_worker_nodes(config)
    for path in sorted(allowed):
        try:
            item = _run(["gh", "api", f"repos/{config.repo}/contents/{path}?ref={head}"])
            entry = json.loads(item.stdout.decode("utf-8"))
        except PromotionError as error:
            return [f"contents_{error.code}"], True
        except (UnicodeDecodeError, json.JSONDecodeError):
            return ["contents_unreadable"], True
        try:
            if (
                not isinstance(entry, dict) or entry.get("type") != "file"
                or entry.get("encoding") != "base64"
            ):
                raise ValueError("not a base64 file entry")
            text = base64.b64decode(str(entry["content"])).decode("utf-8")
        except (KeyError, ValueError):  # binascii.Error / UnicodeDecodeError too
            reasons.add("contents_unreadable")
            continue
        if _AMBIGUOUS_LINE_BREAK_RE.search(text):
            reasons.add("line_breaks_ambiguous")
        if _promote_identity_hits(text, nodes):
            reasons.add("rescan_identity_hit")
    return sorted(reasons), False


def _latest_rescan(rows: list[dict[str, object]], pr: str) -> dict[str, object] | None:
    latest: dict[str, object] | None = None
    for row in rows:
        if row.get("kind") == _PROMOTE_RESCAN_KIND and str(row.get("pr") or "") == pr:
            latest = row
    return latest


def _identity_reentry(
    config: Config, rows: list[dict[str, object]], row: dict[str, object],
    payload: dict[str, object],
) -> tuple[bool, dict[str, object]]:
    """Whether an identity-hit promote batch may re-enter L3 at the live head.

    Only a PR a human marked ready is considered (the sweep never readies an
    identity batch itself, so #2360's publisher-ready rows are untouched).
    One rescan per (creation head, head): an unchanged head reuses the last
    recorded decision without any API call.
    """
    pr = str(row.get("pr") or "")
    held: dict[str, object] = {"outcome": "needs-human-identity", "pr": pr, "rescan": "not-eligible"}
    if payload.get("isDraft") is not False:
        return False, {**held, "reasons": ["still_draft"]}
    head = str(payload.get("headRefOid") or "").lower()
    if not _HEAD_SHA_RE.fullmatch(head):
        return False, {**held, "reasons": ["head_unreadable"]}
    recorded = row.get("creation_head")
    creation = recorded.lower() if isinstance(recorded, str) else ""
    if not _HEAD_SHA_RE.fullmatch(creation):
        creation = ""
    last = _latest_rescan(rows, pr)
    if last is not None and last.get("head") == head and last.get("creation_head") == creation:
        cached = last.get("reasons")
        reasons = [str(code) for code in cached] if isinstance(cached, list) else ["rescan_row_invalid"]
        eligible = last.get("outcome") == "eligible" and not reasons
        new = False
    else:
        if creation:
            reasons, transient = _identity_rescan(config, row, creation, head)
        else:
            reasons, transient = ["creation_head_unrecorded"], False
        eligible, new = not reasons, True
        if not transient:
            _append_ledger(config, {
                "ts": _utc_now(), "kind": _PROMOTE_RESCAN_KIND, "pr": pr,
                "creation_head": creation, "head": head,
                "outcome": "eligible" if eligible else "not-eligible", "reasons": reasons,
            })
    if eligible:
        return True, {"outcome": "identity-rescan-eligible", "pr": pr, "head_sha": head, "new": new}
    return False, {**held, "reasons": reasons or ["rescan_row_invalid"]}


def _promote_autoapprove(
    config: Config, row: dict[str, object], payload: dict[str, object], *, mode: str, was_draft: bool
) -> dict[str, object]:
    """Decide (dry-run) or perform (true) the relay approval of one promote PR.

    Every return carries an `outcome`; `new: True` marks a first-time event
    for the owner notification. The caller keeps today's merge attempt either
    way, so a blocked or failed approval degrades to the pre-L3 behavior.
    """
    pr = str(row.get("pr") or "")
    head = str(payload.get("headRefOid") or "").lower()
    if not _HEAD_SHA_RE.fullmatch(head):
        return {"outcome": "needs-human-autoapprove-blocked", "pr": pr, "reasons": ["head_unreadable"]}
    if mode == "true":
        blocker = _auto_approve_blocker(config)
        if blocker:
            # #3149: record the blocker once per (pr, head, code) so the owner
            # hears about it once instead of never (this branch writes no
            # other row and repeats every 15-minute cycle).
            first = not any(
                prior.get("code") == blocker
                for prior in _autoapprove_rows(config, pr, head, "not-configured")
            )
            if first:
                try:
                    _append_ledger(config, {
                        "ts": _utc_now(), "kind": _PROMOTE_AUTOAPPROVE_KIND, "pr": pr,
                        "head_sha": head, "mode": "not-configured", "code": blocker,
                    })
                except PromotionError:
                    first = False
            return {"outcome": "approve-not-configured", "pr": pr, "code": blocker, "notify_failure": first}
        if _autoapprove_rows(config, pr, head, "approved"):
            return {"outcome": "promote-autoapproved", "pr": pr, "head_sha": head, "new": False}
        if len(_autoapprove_rows(config, pr, head, "approve-failed")) >= _AUTOAPPROVE_MAX_FAILURES:
            return {"outcome": "approve-failed", "pr": pr, "code": "approve_attempts_exhausted"}
    elif _autoapprove_rows(config, pr, head, "dry-run"):
        return {"outcome": "would-approve-promote-pr", "pr": pr, "head_sha": head, "new": False}
    if was_draft:
        # Marked ready a moment ago: let the live state settle before the
        # relay re-verifies it, rather than spend an attempt on a race.
        return {"outcome": "autoapprove-deferred", "pr": pr, "code": "just_marked_ready"}
    reasons = _autoapprove_scan(config, row, pr, head)
    if reasons:
        return {"outcome": "needs-human-autoapprove-blocked", "pr": pr, "reasons": reasons}
    if mode == "dry-run":
        _append_ledger(config, {
            "ts": _utc_now(), "kind": _PROMOTE_AUTOAPPROVE_KIND, "pr": pr,
            "head_sha": head, "mode": "dry-run",
        })
        result: dict[str, object] = {
            "outcome": "would-approve-promote-pr", "pr": pr, "head_sha": head, "new": True,
        }
        blocker = _auto_approve_blocker(config)
        if blocker:
            result["not_ready"] = blocker
        return result
    profile = str(config.approve_profile)
    code = _run_relay_approval(config, payload, pr=pr, head=head, profile=profile)
    if code:
        # #3149: notify on the first failure per (pr, head, code) only — the
        # 2026-12-14 `approve_exit_65` (review profile missing on the ssh
        # target) left one ledger row and no notice at all.
        first = not any(
            prior.get("code") == code
            for prior in _autoapprove_rows(config, pr, head, "approve-failed")
        )
        _append_ledger(config, {
            "ts": _utc_now(), "kind": _PROMOTE_AUTOAPPROVE_KIND, "pr": pr,
            "head_sha": head, "mode": "approve-failed", "code": code, "profile": profile,
        })
        return {"outcome": "approve-failed", "pr": pr, "code": code, "notify_failure": first}
    _append_ledger(config, {
        "ts": _utc_now(), "kind": _PROMOTE_AUTOAPPROVE_KIND, "pr": pr,
        "head_sha": head, "mode": "approved", "profile": profile,
    })
    return {"outcome": "promote-autoapproved", "pr": pr, "head_sha": head, "new": True}


def _relay_result_json(text: str) -> object:
    """The helper's trailing JSON object, or None. approve-via-relay.sh ends
    with a pretty-printed `jq -n` object (#2378) — the last line alone is
    just `}` — so parse from the last line that opens an object to the end;
    compact single-line output and any preceding log lines still work."""
    lines = text.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        if not lines[index].startswith("{"):
            continue
        try:
            return json.loads("\n".join(lines[index:]))
        except json.JSONDecodeError:
            continue
    return None


def _run_relay_approval(
    config: Config, payload: dict[str, object], *, pr: str, head: str, profile: str
) -> str | None:
    """Request the reviewer if needed, then run approve-via-relay.sh for this
    exact head. Returns None on a verified approval, else a failure code."""
    requests = payload.get("reviewRequests")
    requested = {
        str(item.get("login")) for item in requests if isinstance(item, dict)
    } if isinstance(requests, list) else set()
    if profile not in requested:
        try:
            _run(["gh", "pr", "edit", pr, "--repo", config.repo, "--add-reviewer", profile])
        except PromotionError:
            return "reviewer_request_failed"
    env = dict(os.environ)
    env["CCC_EXPLICIT_USER_APPROVAL"] = "1"
    argv = [
        *config.approve_cmd, "--review-profile", profile, "--repo", config.repo,
        "--pr", pr, "--expected-head", head, "--operator-approved",
        "--ssh-target", config.approve_ssh_target,
    ]
    try:
        completed = _run(argv, check=False, env=env, timeout=_AUTOAPPROVE_TIMEOUT_SEC)
    except PromotionError as error:
        return f"approve_{error.code}"
    returncode = int(getattr(completed, "returncode", 0) or 0)
    if returncode != 0:
        return f"approve_exit_{returncode}"
    try:
        result = _relay_result_json(completed.stdout.decode("utf-8"))
    except UnicodeDecodeError:
        return "approve_output_invalid"
    if (
        not isinstance(result, dict)
        or result.get("ok") is not True
        or result.get("approved") is not True
        or str(result.get("head") or "").lower() != head
    ):
        return "approve_output_invalid"
    return None


def _notify_promote_autoapprove_failed(config: Config, failed: list[str]) -> None:
    """#3149: owner notice for the first auto-approve failure of a head
    (`<pr>:<code>` entries, numbers and codes only). The PR stays waiting for
    review until someone fixes the cause or approves by hand."""
    if not failed:
        return
    text = (
        f"⚠️ 스킬 승격 PR 자동 승인 실패 {len(failed)}건: "
        + ", ".join(f"#{entry.replace(':', ' ', 1)}" for entry in failed)
        + " — PR은 리뷰 대기로 남습니다. 원인 보기: 같은 인자에 --dry-run을 붙여 approve-via-relay.sh 실행"
        " (approve_exit_65면 CCC_SKILL_PROMOTION_APPROVE_SSH_TARGET이 리뷰 프로필을 가진 릴레이를 가리키는지 확인)"
    )
    dedup = "SkillPromoteAutoApproveFailed:" + ",".join(failed)
    _push_notify(config, event="SkillPromoteAutoApproveFailed", text=text, dedup=dedup[:120])


def _notify_promote_autoapprove(config: Config, notify: dict[str, list[str]]) -> None:
    """Post-hoc owner notice (counts + PR numbers only) via the push spool —
    same contract as the autosave sweep: this process never sees the bot
    token; the bridge PushNotifier (opt-in) delivers the file. Written from
    here, not the sweep script, so the 15-minute results cron reports too."""
    _notify_promote_autoapprove_failed(config, notify.get("failed") or [])
    approved, would = notify.get("approved") or [], notify.get("dry-run") or []
    if not (approved or would):
        return
    parts: list[str] = []
    if approved:
        parts.append(
            f"스킬 승격 PR 자동 승인 {len(approved)}건: "
            + ", ".join(f"#{pr}" for pr in approved) + " (머지 큐 요청)"
        )
    if would:
        parts.append(
            f"자동 승인 dry-run — 승인 대상 {len(would)}건: "
            + ", ".join(f"#{pr}" for pr in would) + " (실제 승인 없음)"
        )
    text = " · ".join(parts) + " — 끄기: skill-promotion.auto-approve 삭제"
    dedup = "SkillPromoteAutoApprove:" + ",".join(approved) + ":" + ",".join(would)
    _push_notify(config, event="SkillPromoteAutoApprove", text=text, dedup=dedup[:120])


def _push_notify(config: Config, *, event: str, text: str, dedup: str) -> bool:
    spool = getattr(config, "push_spool", None)
    if spool is None:
        return False
    now = _utc_now()
    record = {"ts": now, "event": event, "node": str(config.node), "text": text, "dedup": dedup}
    try:
        spool.mkdir(parents=True, exist_ok=True)
        descriptor, raw = tempfile.mkstemp(prefix=".", suffix=".tmp", dir=spool)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        # Same readability as the sweep's jq-written spool files.
        os.chmod(raw, 0o644)
        os.replace(raw, spool / f"{now.replace(':', '-')}-{event}-{os.getpid()}.json")
    except OSError:
        return False
    return True


# `shared` installs a skill under every provider root this node consumes, a
# narrower audience only under its own (ccc-fleet-skills-sync). It is also what
# 62 of the 75 promotions so far chose, so it is the default — and because it
# is the WIDER setting, a wrong default over-distributes rather than hiding a
# skill, which the draft PR review catches before anything ships.
_PROMOTE_DEFAULT_AUDIENCE = "shared"
# Mirrors ccc-fleet-skills-sync.AUDIENCES — the set of `approved/<audience>`
# roots the consumer side will install from.
_AUDIENCES = frozenset({"shared", "claude", "codex", "piri", "danso"})

# Two classes, both advisory. Neither blocks: the generator opens a draft and
# the human decides, so over-flagging costs a glance and under-flagging ships
# a node fact.
#
# Worker node aliases are the strict class — across all 75 promoted skills
# they produce zero hits, so one is a real leak (2026-09-17: `gongyung` was
# edited out of #165 by hand). Provider/audience names are deliberately NOT
# here: `piri`, `danso`, `claude` and `codex` are legitimate vocabulary, and
# including them flagged `piri-lane-routing-check` for saying "piri".
#
# Repo and product names are the soft class — 7 of 75 already-promoted skills
# still contain one, mostly where the skill is genuinely about this fleet's
# own tooling. Worth surfacing, not worth blocking.
_PROMOTE_PRODUCT_RE = re.compile(
    r"\bjinwon-int/[\w.-]+|\bHermes\b|\bccc-node\b|\ba2a-nexus\b", re.IGNORECASE
)


def _promote_identity_hits(
    text: str, nodes: list[str]
) -> list[dict[str, object]]:
    """Fleet identities a promoted skill should have generalized away.

    `policies/REVIEW.md` makes removing node/provider facts a promotion duty.
    The existing intake gate (`ownership._NODE_FACT_RE`) does not cover this:
    it matches paths, IPs, emails and URLs — infrastructure — and says nothing
    about who the fleet is. That is why 4 of the 32 candidates promoted on
    2026-09-17 still needed a hand edit after passing every automated gate.
    """
    hits: list[dict[str, object]] = []
    for index, line in enumerate(text.splitlines(), 1):
        if nodes:
            node_re = re.compile(
                r"\b(" + "|".join(re.escape(n) for n in nodes) + r")\b", re.IGNORECASE
            )
            for found in node_re.finditer(line):
                hits.append(
                    {"line": index, "kind": "node-name", "match": found.group(0)}
                )
        for found in _PROMOTE_PRODUCT_RE.finditer(line):
            hits.append({"line": index, "kind": "product", "match": found.group(0)})
    return hits


def _promote_worker_nodes(config: Config) -> list[str]:
    """Worker aliases to scan for, minus anything that is also an audience."""
    names = {str(config.node)} | {str(n) for n in getattr(config, "collect_nodes", ())}
    try:
        names |= {str(w) for w in _keyring_worker_ids(config)}
    except PromotionError:
        # A keyring this pass cannot read narrows the scan; it must never
        # abort a promotion the operator is going to review by hand anyway.
        pass
    return sorted(n for n in names if n and n not in _AUDIENCES)


def _promotable(
    config: Config, rows: list[dict[str, object]], promoted: dict[str, str]
) -> list[dict[str, str]]:
    """Approved lineages whose candidate tree is not yet under `approved/`."""
    trees = _candidate_trees_by_pr(rows)
    approved_at = _approve_lineage_prs(rows)
    recorded = _recorded_intake_states(rows)
    published: dict[str, dict[str, object]] = {}
    for row in rows:
        if row.get("kind") is not None:
            continue
        found = re.search(r"/pull/(\d+)", str(row.get("url") or ""))
        if found and row.get("tree_sha256"):
            published[found.group(1)] = row
    out: list[dict[str, str]] = []
    for pr in sorted(approved_at, key=int):
        tree = trees.get(pr)
        row = published.get(pr)
        if tree is None or row is None or tree in promoted:
            continue
        if str(recorded.get(pr, {}).get("state") or "OPEN") in _INTAKE_TERMINAL_STATES:
            continue
        name = str(row.get("name") or "")
        branch = str(row.get("branch") or "")
        node = str(row.get("node") or "")
        provider = str(row.get("provider") or "")
        if not (name and branch and node and provider):
            continue
        out.append({
            "pr": pr, "tree_sha256": tree, "name": name, "branch": branch,
            "node": node, "provider": provider, "approved_at": approved_at[pr],
        })
    return out


def _files_tree_sha256(files: dict[str, bytes]) -> str:
    """Candidate tree hash over `relative path -> content` (the envelope,
    intake manifest and fleet-skills validator all use this exact shape)."""
    digest = hashlib.sha256()
    for relative in sorted(files):
        digest.update(relative.encode())
        digest.update(b"\0")
        digest.update(hashlib.sha256(files[relative]).hexdigest().encode())
        digest.update(b"\0")
    return digest.hexdigest()


_RECEIPT_CONTEXT = "a2a/receipts"


def _receipt_gate_state(config: Config, work: Path) -> str:
    """`a2a/receipts` state of the intake commit `_promote_stage` just fetched.

    Reads FETCH_HEAD, so the status belongs to the same commit the files came
    from. One of success | pending | missing (the receipts workflow has not
    reported yet) | closed (failure/error) | unreadable.
    """
    try:
        head = _run(["git", "rev-parse", "FETCH_HEAD"], cwd=work).stdout.decode("utf-8").strip().lower()
        if not _HEAD_SHA_RE.fullmatch(head):
            return "unreadable"
        response = _run(["gh", "api", f"repos/{config.repo}/commits/{head}/status?per_page=100"])
        statuses = json.loads(response.stdout.decode("utf-8"))["statuses"]
        states = [str(row["state"]) for row in statuses if row["context"] == _RECEIPT_CONTEXT]
    except (PromotionError, KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
        return "unreadable"
    if not states:
        return "missing"
    return states[0] if states[0] in {"success", "pending"} else "closed"


def _promote_stage(
    work: Path, item: dict[str, str], *, audience: str
) -> tuple[Path, str]:
    """Copy one candidate's skill tree into `approved/<audience>/<name>`.

    The content is read from the intake branch rather than rebuilt: the
    `approve` verdict is bound to that exact tree, and `approval.json` claims
    the same hash. The hash is recomputed over the fetched files before the
    first write, so the recorded hash always describes the staged files.
    """
    candidate_id = f"{item['name']}-{item['tree_sha256'][:12]}"
    source = f"intake/{item['node']}/{item['provider']}/{candidate_id}/skill"
    _run(["git", "fetch", "--quiet", "--depth", "1", "origin", item["branch"]], cwd=work)
    listed = _run(
        ["git", "ls-tree", "-r", "--name-only", "FETCH_HEAD", "--", source], cwd=work
    )
    try:
        paths = [p for p in listed.stdout.decode("utf-8").splitlines() if p.strip()]
    except UnicodeDecodeError as error:
        raise PromotionError("promote_source_unreadable") from error
    if not paths:
        raise PromotionError("promote_source_missing")
    primary_path = f"{source}/SKILL.md"
    if primary_path not in paths:
        raise PromotionError("promote_source_missing")
    blobs = {
        path[len(source) + 1:]: _run(["git", "show", f"FETCH_HEAD:{path}"], cwd=work).stdout
        for path in paths
    }
    if _files_tree_sha256(blobs) != item["tree_sha256"]:
        raise PromotionError("promote_tree_mismatch")
    primary_blob = blobs["SKILL.md"]
    description = _frontmatter(primary_blob, item["name"], require_yaml_safe=True)
    _require_description_trigger(description)
    target = work / "approved" / audience / item["name"]
    for prefix in sorted(_AUDIENCES):
        if (work / "approved" / prefix / item["name"]).exists():
            raise PromotionError("central_name_exists")
    target.mkdir(parents=True)
    for relative, blob in blobs.items():
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(blob)
    primary = primary_blob.decode("utf-8", "replace")
    (target / "approval.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source_candidate_id": candidate_id,
                "source_tree_sha256": item["tree_sha256"],
                "approved_at": item["approved_at"],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return target, primary


def _promote_candidate_keys(items: list[dict[str, str]]) -> list[str]:
    """Order-free identity of a promote batch: intake PR + reviewed tree."""
    return sorted(f"{item['pr']}:{item['tree_sha256']}" for item in items)


def _promote_batch_matches(row: dict[str, object], pending: list[dict[str, str]]) -> bool:
    """True when an open promote PR already stages exactly this batch (#2011).

    Rows written since #2011 record the full candidate set (`candidates`, the
    intake-PR:tree pairs the run tried to stage), so equality is exact — a
    changed tree for the same intake PR is a different batch. Older rows only
    carry `staged_prs`; for those the intake-PR set is the best evidence the
    ledger holds, and matching on it errs toward NOT opening another copy,
    which is the failure this guards against (fleet-skills #289/#298/#302/
    #310/#314: the same 8 skills, one new draft a day).
    """
    recorded = row.get("candidates")
    if isinstance(recorded, list) and recorded:
        return sorted(str(key) for key in recorded) == _promote_candidate_keys(pending)
    staged = row.get("staged_prs")
    if isinstance(staged, list) and staged:
        return {str(pr) for pr in staged} == {item["pr"] for item in pending}
    return False


def _promote_pr_view(config: Config, pr: str) -> dict[str, object] | None:
    """Live state of one promote PR, or None when it cannot be read."""
    try:
        viewed = _run([
            "gh", "pr", "view", pr, "--repo", config.repo,
            "--json", "state,isDraft,commits,headRefOid",
        ])
        payload = json.loads(viewed.stdout.decode("utf-8"))
    except (PromotionError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    state = str(payload.get("state") or "")
    if state not in {"OPEN", "CLOSED", "MERGED"}:
        return None
    commits = payload.get("commits")
    return {
        "state": state,
        "is_draft": payload.get("isDraft") is True,
        "commits": len(commits) if isinstance(commits, list) else -1,
        "head": str(payload.get("headRefOid") or ""),
    }


def _promote_row_record(row: dict[str, object], **changes: object) -> dict[str, object]:
    """A follow-up `a2a-promote-pr` row: the last row's fields plus changes.

    `_latest_promote_prs` keeps only the newest row per PR, so a state or
    supersede update must carry the batch fields forward (url, identity hits,
    candidate set) or the auto-merge sweep and the dedupe check lose them.
    """
    record = {key: value for key, value in row.items() if not key.startswith("_")}
    record.update({"ts": _utc_now(), "kind": _PROMOTE_PR_KIND})
    record.update(changes)
    return record


def _open_promote_prs(
    config: Config, rows: list[dict[str, object]], *, dry_run: bool
) -> tuple[list[dict[str, object]], list[str]]:
    """Promote PRs this publisher opened that GitHub still reports OPEN.

    Evidence is the publisher ledger (the PRs `_promote` itself recorded),
    confirmed by one live read each: the ledger alone cannot see a PR a human
    closed or merged by hand. A PR found terminal is recorded so (sticky, the
    same row `_sweep_promote_merge` writes) and never polled again. Rows
    already marked `superseded_by` were handled by an earlier run and are not
    active batches any more. Returns (open rows, unreadable PR numbers).
    """
    active: list[dict[str, object]] = []
    unreadable: list[str] = []
    latest = _latest_promote_prs(rows)
    readied = _promote_ready_heads(rows)
    for pr in sorted(latest, key=lambda value: int(value) if value.isdigit() else -1):
        row = latest[pr]
        if str(row.get("state") or "OPEN") != "OPEN" or row.get("superseded_by"):
            continue
        view = _promote_pr_view(config, pr)
        if view is None:
            unreadable.append(pr)
            continue
        if view["state"] != "OPEN":
            if not dry_run:
                _append_ledger(config, _promote_row_record(row, state=view["state"]))
            continue
        active.append({
            **row,
            "_is_draft": view["is_draft"],
            "_commits": view["commits"],
            # True only when this publisher readied exactly the head GitHub
            # reports now (#2360) — a human ready-mark or any push is False.
            "_publisher_readied": bool(view["head"]) and readied.get(pr) == view["head"],
        })
    return active, unreadable


def _supersede_promote_prs(
    config: Config, old_rows: list[dict[str, object]], *, new_pr: str, new_url: str
) -> list[dict[str, object]]:
    """Retire older open promote PRs once a newer batch PR exists (#2011).

    Mirrors the intake supersede convention: the newer batch is authoritative,
    closing is opt-in (`supersede_autoclose_enabled`, default OFF), and without
    it the old PR is left open for the human with a pointer to its successor.
    Even with the opt-in, only untouched generator output is closed — the
    generator's single commit, still a draft or marked ready by this
    publisher's own merge sweep at the same head (#2360: that sweep readies
    every green batch, so "not a draft" alone was never evidence of a human).
    A PR a human marked ready or
    edited (audience moves, generalization fixes) is never auto-closed: those
    edits are the non-mechanical half of promotion and must not be discarded.
    """
    results: list[dict[str, object]] = []
    autoclose = bool(getattr(config, "supersede_autoclose_enabled", False))
    for row in old_rows:
        pr = str(row.get("pr") or "")
        if not pr:
            continue
        # Untouched = the generator's single commit, still a draft or marked
        # ready by this publisher at the head it still has (#2360).
        untouched = row.get("_commits") == 1 and (
            row.get("_is_draft") is True or row.get("_publisher_readied") is True
        )
        if autoclose and untouched:
            body = (
                "새 승격 배치로 대체되어 종료합니다.\n\n"
                f"- 후속 PR: #{new_pr} ({new_url})\n"
                "- 대기 중인 승인 후보 집합이 바뀌어 새 배치 PR이 열렸고, 이 PR은 "
                "그 이전 배치입니다.\n"
                "- 생성기 커밋 1개 그대로인 draft만 자동 종료합니다(사람이 수정한 "
                "PR은 열어 둡니다).\n"
            )
            try:
                _run(["gh", "pr", "close", pr, "--repo", config.repo, "--comment", body])
            except PromotionError as error:
                results.append({"outcome": "close-failed", "pr": pr, "code": error.code})
                continue
            _append_ledger(
                config, _promote_row_record(row, state="CLOSED", superseded_by=new_pr)
            )
            results.append(
                {"outcome": "promote-pr-superseded-closed", "pr": pr, "superseded_by": new_pr}
            )
            continue
        reason = "human-edited" if autoclose else "autoclose-off"
        body = (
            f"이 승격 배치는 #{new_pr} ({new_url})로 대체되었습니다.\n\n"
            "- 대기 중인 승인 후보 집합이 바뀌어 새 배치 PR이 열렸습니다.\n"
            + (
                "- 사람이 수정한 PR이라 자동 종료하지 않습니다 — 필요한 수정을 새 PR로 "
                "옮긴 뒤 닫아 주세요.\n"
                if autoclose
                else "- 자동 종료(supersede-autoclose)가 꺼져 있어 열어 둡니다 — 확인 후 "
                "닫아 주세요.\n"
            )
        )
        try:
            _pr_comment(config, pr, body)
        except PromotionError as error:
            results.append({"outcome": "comment-failed", "pr": pr, "code": error.code})
        _append_ledger(config, _promote_row_record(row, superseded_by=new_pr))
        results.append({
            "outcome": "promote-pr-superseded-left-open", "pr": pr,
            "superseded_by": new_pr, "reason": reason,
        })
    return results


def _unstage(target: Path) -> None:
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink(missing_ok=True)


def _promote_stage_batch(
    config: Config,
    rows: list[dict[str, object]],
    work: Path,
    pending: list[dict[str, str]],
    nodes: list[str],
    *,
    generalize: bool,
    staged: list[dict[str, object]],
    errors: list[dict[str, str]],
    held: list[dict[str, object]],
    waiting: list[dict[str, str]],
) -> None:
    """Stage each pending candidate into `work`; with #2435 S4 on, a candidate
    whose `SKILL.md` names the fleet is un-staged and recorded as an identity
    hold instead of turning the whole batch into a human draft.

    A candidate stages only when the `a2a/receipts` status on its intake
    commit is `success` (fleet-skills `policies/REVIEW.md`). The receipts
    workflow runs after the publisher posts the receipt, so "not reported yet"
    is `waiting` for the next run, not an error."""
    for item in pending:
        try:
            target, primary = _promote_stage(work, item, audience=_PROMOTE_DEFAULT_AUDIENCE)
        except PromotionError as error:
            errors.append({"pr": item["pr"], "name": item["name"], "code": error.code})
            continue
        receipt = _receipt_gate_state(config, work)
        if receipt != "success":
            _unstage(target)
            (waiting if receipt in {"missing", "pending"} else errors).append(
                {"pr": item["pr"], "name": item["name"], "code": f"receipt_gate_{receipt}"})
            continue
        hits = _promote_identity_hits(primary, nodes)
        if generalize and hits:
            _unstage(target)
            hold = {"ts": _utc_now(), "kind": _IDENTITY_HOLD_KIND, "pr": item["pr"],
                    "name": item["name"], "node": item["node"],
                    "tree_sha256": item["tree_sha256"], "hits": hits[:_IDENTITY_MAX_FINDINGS]}
            _append_ledger(config, hold)
            rows.append(hold)
            held.append({"pr": item["pr"], "name": item["name"], "hits": len(hits)})
            continue
        _run(["git", "add", str(target.relative_to(work))], cwd=work)
        staged.append({
            "pr": item["pr"], "name": item["name"], "node": item["node"],
            "audience": _PROMOTE_DEFAULT_AUDIENCE,
            "tree_sha256": item["tree_sha256"],
            "identity_hits": hits,
        })


def _promote_pr_create(
    config: Config, branch: str, reviewer: list[str], *, title: str, body: str
) -> str:
    """Open the promote PR and return its URL — recovering the PR when `gh pr
    create` fails *after* creating it.

    Field case 2026-10-21 (fleet-skills#556): `gh pr create --draft --reviewer
    <profile>` created the PR, then exited non-zero (the reviewer request did
    not attach), so `command_failed` was raised before the ledger row and the
    PR became an orphan the ledger-based dedupe, supersede and L3 sweeps could
    not see; the next cycle opened a duplicate batch (#557). The branch name is
    unique per run, so an open PR on it after a failed create is this run's PR:
    record it and continue, requesting the reviewer separately (best effort —
    the L3 sweep re-requests a missing reviewer on its own)."""
    argv = ["gh", "pr", "create", "--repo", config.repo, "--base", config.base,
            "--head", branch, "--draft", *reviewer, "--title", title, "--body", body]
    try:
        completed = _run(argv)
    except PromotionError as error:
        recovered = _promote_pr_on_branch(config, branch)
        if recovered is None:
            raise error
        if reviewer:
            try:
                _run(["gh", "pr", "edit", recovered, "--repo", config.repo, "--add-reviewer", reviewer[-1]])
            except PromotionError:
                pass
        return recovered
    try:
        return completed.stdout.decode("utf-8").strip().splitlines()[-1]
    except (UnicodeDecodeError, IndexError):
        recovered = _promote_pr_on_branch(config, branch)
        if recovered is None:
            raise PromotionError("github_output_invalid") from None
        return recovered


def _promote_pr_on_branch(config: Config, branch: str) -> str | None:
    """URL of the open PR whose head is `branch`, or None (unreadable = None)."""
    try:
        listed = _run(["gh", "pr", "list", "--repo", config.repo, "--head", branch, "--state", "open",
                       "--json", "url", "--limit", "1"])
        rows = json.loads(listed.stdout.decode("utf-8"))
    except (PromotionError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if isinstance(rows, list) and rows and isinstance(rows[0], dict) and isinstance(rows[0].get("url"), str):
        return rows[0]["url"]
    return None


def _promote(config: Config, *, dry_run: bool, limit: int) -> dict[str, object]:
    """Open ONE draft PR staging every approved-but-unpromoted candidate.

    This is the mechanical half of promotion — branch from current `main`,
    copy the reviewed tree, write `approval.json`, group the batch, cite the
    intake PRs. Measured on the 32 promoted by hand on 2026-09-17, 28 needed
    no edit at all beyond exactly this.

    The two halves that are NOT mechanical stay with a human, and the draft
    exists to hand them over rather than guess:

    - audience. The verdict schema carries none and the provider does not
      imply one (29 `claude`-provider candidates went to `shared`, 2 to
      `claude`), so every entry is staged as `shared` and listed in the PR
      body for correction.
    - generalization. `_promote_identity_hits` annotates any surviving fleet
      identity; the human edits those lines before marking the PR ready.

    Never merges, never marks ready, never closes an intake PR — #1778's
    autoclose does that later, and only once the content is provably merged.

    One open batch at a time (#2011). An open promote PR that already stages
    exactly this candidate set is reused — nothing is opened and the outcome
    says which PR is current. A different set opens the new batch and then
    supersedes the older open ones (`_supersede_promote_prs`). If any open
    promote PR's live state cannot be read, the run opens nothing: a missed
    day is cheaper than another duplicate draft.
    """
    rows = _ledger_rows(config)
    promoted = _promoted_source_trees(config)
    pending = _promotable(config, rows, promoted)
    # #2435 S4: a candidate held for fleet-identity generalization never rides a
    # batch (one hit used to turn the whole batch into a human draft) and does
    # not take a batch slot; `_sweep_identity_holds` revises or closes it.
    generalize = _identity_generalize_enabled(config)
    if generalize:
        held_keys = _identity_hold_keys(rows)
        pending = [item for item in pending if (item["pr"], item["tree_sha256"]) not in held_keys]
    pending = pending[:limit]
    if not pending:
        return {"ok": True, "mode": "promote", "staged": [], "outcome": "nothing-to-promote"}
    open_rows, unreadable = _open_promote_prs(config, rows, dry_run=dry_run)
    if unreadable:
        return {"ok": False, "mode": "promote", "staged": [],
                "outcome": "open-promote-pr-unreadable", "prs": unreadable}
    current = [
        row for row in open_rows
        if _promote_batch_matches(row, pending) and not (generalize and row.get("identity_hits"))
    ]
    if current:
        return {
            "ok": True, "mode": "promote-dry-run" if dry_run else "promote", "staged": [],
            "outcome": "promote-pr-already-open",
            "pr": str(current[-1].get("pr") or ""), "url": current[-1].get("url"),
            "candidates": len(pending),
        }
    if dry_run:
        return {
            "ok": True,
            "mode": "promote-dry-run",
            "staged": [
                {"outcome": "would-stage", "pr": item["pr"], "name": item["name"],
                 "audience": _PROMOTE_DEFAULT_AUDIENCE}
                for item in pending
            ],
            "would_supersede": [str(row.get("pr") or "") for row in open_rows],
        }
    nodes = _promote_worker_nodes(config)
    branch = f"promote/auto-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    staged: list[dict[str, object]] = []
    errors: list[dict[str, str]] = []
    held: list[dict[str, object]] = []
    waiting: list[dict[str, str]] = []
    with tempfile.TemporaryDirectory(
        prefix="skill-promote-", dir=config.promotion_state_dir
    ) as raw:
        work = Path(raw) / "repo"
        _run(["git", "clone", "--quiet", "--depth", "1", "--branch", config.base,
              config.remote, str(work)])
        _run(["git", "checkout", "-b", branch], cwd=work)
        _promote_stage_batch(config, rows, work, pending, nodes, generalize=generalize,
                             staged=staged, errors=errors, held=held, waiting=waiting)
        if not staged:
            return {"ok": not errors, "mode": "promote", "staged": [], "errors": errors,
                    "identity_held": held, "receipt_waiting": waiting,
                    "outcome": "nothing-staged"}
        _run(
            ["git", "-c", f"user.name=ccc-node skill promoter ({config.node})",
             "-c", "user.email=ccc-node-skill-promoter@users.noreply.github.com",
             "commit", "--quiet", "-m",
             f"promote: {len(staged)} approved intake candidates"],
            cwd=work,
        )
        creation_head = _local_head(work)
        _run(["git", "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}"], cwd=work)
    flagged = [row for row in staged if row["identity_hits"]]
    lines = [
        f"Stages {len(staged)} approved intake candidate(s) for promotion. "
        "Generated by `ccc-skill-promotion.py promote`; opened as a draft because "
        "two decisions are still yours.",
        "",
        "## 1. audience — every entry defaults to `shared`",
        "",
        "The verdict schema carries no audience and the provider does not imply one, "
        "so nothing here is inferred. `shared` installs under every provider root; "
        "move a directory to `approved/claude`, `approved/codex`, `approved/piri` or "
        "`approved/danso` if the skill is provider-specific.",
        "",
        "| intake | skill | audience | source tree |",
        "| --- | --- | --- | --- |",
    ]
    for row in staged:
        lines.append(
            f"| #{row['pr']} | `{row['name']}` | `{row['audience']}` | "
            f"`{str(row['tree_sha256'])[:12]}…` |"
        )
    lines += ["", "## 2. generalization", ""]
    if flagged:
        lines.append(
            "`policies/REVIEW.md` requires node/provider facts to be removed before "
            "promotion. These lines still name the fleet. Edit ONLY these lines (same "
            "line numbers, no lines added or removed, no other file) and mark ready: "
            "the publisher's sweep may then auto-approve and merge it under the "
            "standing L3 approval. Any other edit (including an audience move) needs "
            "a human review and merge:"
        )
        lines.append("")
        for row in flagged:
            lines.append(f"- `{row['name']}`")
            for hit in row["identity_hits"]:  # type: ignore[union-attr]
                lines.append(
                    f"  - L{hit['line']} [{hit['kind']}] `{hit['match']}`"
                )
    else:
        lines.append("No fleet identity found in any staged `SKILL.md`.")
    if held:
        lines += ["", "Held out of this batch for an automatic fleet-identity generalization "
                  "round (#2435 S4) — each returns on a fresh intake PR or is closed:"]
        lines += [f"- #{item['pr']} `{item['name']}` ({item['hits']} line hit(s))" for item in held]
    lines += _replay_body_lines(rows, staged, str(getattr(config, "replay_gate_mode", "off")))
    lines += [
        "",
        "## Provenance",
        "",
        "Each tree is copied from its intake branch unchanged — the `approve` verdict "
        "is bound to that exact tree and `approval.json` records the same hash, so the "
        "promoted content is what was reviewed. Intake PRs are left open; "
        "`CCC_SKILL_PROMOTION_AUTOCLOSE` closes them once this merges.",
    ]
    # #2239 L3: approve-via-relay.sh only approves for a *requested* reviewer,
    # so request the configured profile's actor up front. Off = the pre-L3
    # command, unchanged.
    reviewer: list[str] = []
    if getattr(config, "auto_approve_mode", "off") != "off":
        reviewer = ["--reviewer", str(getattr(config, "approve_profile", "seoseo-ai"))]
    url = _promote_pr_create(
        config, branch, reviewer,
        title=f"promote: {len(staged)} approved intake candidates", body="\n".join(lines),
    )
    pr_number = _pr_number_from_url(url) or ""
    _append_ledger(
        config,
        {
            "ts": _utc_now(),
            "kind": _PROMOTE_PR_KIND,
            "pr": pr_number,
            "url": url,
            "branch": branch,
            "state": "OPEN",
            # #2394: the generator commit this PR was opened at. The identity
            # re-entry check diffs it against the live head; a row without one
            # (or with a malformed one) keeps any identity batch human-only.
            **({"creation_head": creation_head} if creation_head else {}),
            "identity_hits": [
                {"name": row["name"], "hits": row["identity_hits"]}
                for row in flagged
            ],
            "staged_prs": [str(row["pr"]) for row in staged],
            # #2239 L3: the auto-approve path allowlist — every changed path
            # must sit under approved/<audience>/<one of these>/.
            "staged_names": [str(row["name"]) for row in staged],
            # The whole batch this run tried to stage (#2011 dedupe key) — not
            # just what staged: a candidate that errors every run must not
            # make each day's batch look new.
            "candidates": _promote_candidate_keys(
                [item for item in pending if item["pr"] not in {str(h["pr"]) for h in held}]
            ),
        },
    )
    superseded = (
        _supersede_promote_prs(config, open_rows, new_pr=pr_number, new_url=url)
        if open_rows and pr_number
        else []
    )
    return {"ok": not errors, "mode": "promote", "branch": branch, "url": url,
            "staged": staged, "errors": errors, "superseded": superseded,
            **({"identity_held": held} if held else {}),
            **({"receipt_waiting": waiting} if waiting else {})}


def _receipt_retries(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    """Backfill old consumed verdicts too; rotate failures behind untried work."""
    consumed = {r.get("task_id") for r in rows
                if r.get("kind") == "a2a-verdict" and r.get("status") == "consumed"}
    posted = {(r.get("pr"), r.get("head_sha"), r.get("marker")) for r in rows
              if r.get("kind") == "a2a-revise-comment"}
    attempted = {r.get("task_id"): (i, r.get("status")) for i, r in enumerate(rows)
                 if r.get("kind") == "a2a-receipt"}
    pending = []
    seen = set()
    for row in rows:
        task_id = row.get("dispatched_task")
        if row.get("kind") != "a2a-dispatch" or task_id not in consumed or task_id in seen:
            continue
        seen.add(task_id)
        key = (_pr_number_from_url(str(row.get("pr_url", ""))) or "",
               row.get("head_sha"), f"receipt:{task_id}")
        if key in posted or attempted.get(task_id, (-1, ""))[1] in _RECEIPT_TERMINAL_STATUSES:
            continue
        pending.append(row)
    return sorted(pending, key=lambda r: attempted.get(r.get("dispatched_task"), (-1, ""))[0])


def _retry_intake_receipts(config: Config, rows: list[dict[str, object]],
                          *, dry_run: bool) -> list[dict[str, object]]:
    """Use a separate bounded window so unavailable receipts cannot starve reviews."""
    results = []
    pending = _receipt_retries(rows)
    for row in pending[:config.collect_window]:
        dispatched = str(row["dispatched_task"])
        if dry_run:
            results.append({"outcome": "would-retry-receipt", "task_id": dispatched})
            continue
        # Retire before spending a broker round-trip on a receipt nobody can
        # take delivery of any more (#1618).
        retired = None
        pr_number = _pr_number_from_url(str(row.get("pr_url", ""))) or ""
        if _pr_state(config, pr_number) in {"CLOSED", "MERGED"}:
            retired = "pr-closed"
        elif _receipt_is_stale(_receipt_first_attempt(rows, dispatched)):
            retired = "expired"
        if retired is not None:
            record = {"ts": _utc_now(), "kind": "a2a-receipt", "task_id": dispatched,
                      "head_sha": row.get("head_sha"), "status": retired}
            _append_ledger(config, record)
            rows.append(record)
            results.append({"outcome": f"receipt-{retired}", "task_id": dispatched})
            continue
        task, routing = _broker_task_gated(config, row, dispatched, os.environ.get("A2A_EDGE_SECRET", ""))
        status = "pending"
        if (task is not None and routing not in {"missing", "mismatch"}
                and task.get("status") in _TERMINAL_TASK_STATUSES
                and _verdict_from_task(task, str(row.get("head_sha", ""))) is not None):
            status = _project_intake_receipt(config, rows, row, task, retry=True)
        else:
            # Rotate even a missing/mismatched broker result; never publish it.
            record = {"ts": _utc_now(), "kind": "a2a-receipt", "task_id": dispatched,
                      "head_sha": row.get("head_sha"), "status": status}
            _append_ledger(config, record)
            rows.append(record)
        results.append({"outcome": f"receipt-{status}", "task_id": dispatched})
    if len(pending) > config.collect_window:
        results.append({"outcome": "receipt-window-overflow",
                        "remaining": len(pending) - config.collect_window})
    return results


def _consume_malformed_verdict(
    config: Config,
    rows: list[dict[str, object]],
    row: dict[str, object],
    task: dict[str, object],
    *,
    head: str,
    dispatched: str,
    routing: str,
) -> list[dict[str, object]]:
    """Record a result that is not a well-formed verdict: an infrastructure
    failure within the retry budget (#2435 S1), otherwise `malformed` — and a
    failed arbitration round closes its lineage (#2435 S2)."""
    out: list[dict[str, object]] = []
    # A malformed result is a handler failure, never a verdict — but it
    # used to be recorded with no reason and no PR trace, so the intake
    # PR sat with no verdict and nobody knew why (#1629).
    reason = _malformed_verdict_reason(task, head)
    infra_class = _infra_failure_class(task) if reason == "no_result_output" else None
    if infra_class is not None and len(
        _review_infra_failures(rows, row.get("transport_id"), head)
    ) < _INFRA_RETRY_LIMIT:
        # #2435 S1: not a verdict and not the candidate's fault. Record
        # it so `_missing_dispatch_prs` treats the head as still owed a
        # round and the dispatch excludes this reviewer next time.
        infra_record = {
            "ts": _utc_now(),
            "kind": "a2a-verdict",
            "task_id": dispatched,
            "status": "infra_failed",
            "reason": infra_class,
            "task_status": str(task.get("status", "")),
            "head_sha": head,
            "transport_id": row.get("transport_id"),
            "reviewer_node": row.get("reviewer_node"),
        }
        _append_ledger(config, infra_record)
        rows.append(infra_record)
        _comment_once(
            config,
            rows,
            pr=_pr_number_from_url(str(row.get("pr_url", ""))) or "",
            head=head,
            marker=f"verdict-infra-failed:{dispatched}",
            body=(
                f"Review task `{dispatched}` failed on the reviewer's host before producing "
                f"a result (`{infra_class}`). This is an infrastructure failure, not a verdict: "
                "the review is re-dispatched automatically to a different reviewer on the next "
                "collect (#2435)."
            ),
        )
        out.append(
            {"outcome": "verdict-infra-failed", "task_id": dispatched, "infra_class": infra_class}
        )
        return out
    _append_ledger(
        config,
        {
            "ts": _utc_now(),
            "kind": "a2a-verdict",
            "task_id": dispatched,
            "status": "malformed",
            "reason": reason,
            "task_status": str(task.get("status", "")),
            **({"broker_corrected": routing} if routing.startswith("corrected:") else {}),
        },
    )
    _comment_once(
        config,
        rows,
        pr=_pr_number_from_url(str(row.get("pr_url", ""))) or "",
        head=head,
        marker=f"verdict-malformed:{dispatched}",
        body=(
            f"Collect verdict gate: task `{dispatched}` returned a result that is not a "
            f"well-formed verdict bound to this head (`{reason}`). The verdict is "
            "withheld — this PR has no review outcome until a fresh review is "
            "dispatched. An operator should inspect the broker result for this task."
        ),
    )
    out.append(
        {"outcome": "verdict-malformed", "task_id": dispatched, "reason": reason}
    )
    if row.get("arbitration") and getattr(config, "arbitration_mode", "off") == "true":
        out.append(
            _arbitration_close(
                config, rows, pr=_pr_number_from_url(str(row.get("pr_url", ""))) or "", head=head,
                node=str(row.get("node", "")), name=str(row.get("name", "")),
                reason="arbiter-unavailable", detail=f"arbitration round returned no verdict ({reason})",
            )
        )
    return out


def _process_verdicts(config: Config, *, dry_run: bool) -> list[dict[str, object]]:
    """Poll dispatched review tasks, record verdicts, post verdict/findings
    comments (the #1357 visibility gap, extended to skipped revise dispatches
    by #1370), and trigger bounded revision rounds."""
    rows = _ledger_rows(config)
    consumed = {
        row.get("task_id") for row in rows if row.get("kind") == "a2a-verdict"
    }
    pending = [
        row for row in rows if row.get("kind") == "a2a-dispatch" and row.get("dispatched_task") not in consumed
    ]
    processed = _retry_intake_receipts(config, rows, dry_run=dry_run)
    # #1394: FIFO over the oldest pending dispatches. The previous LIFO window
    # (newest 8 only) permanently starved older verdicts once the backlog
    # exceeded the window — a daily collect could never catch up.
    for row in pending[: config.collect_window]:
        dispatched = row.get("dispatched_task")
        if not isinstance(dispatched, str):
            continue
        if dry_run:
            processed.append({"outcome": "would-poll-verdict", "task_id": dispatched})
            continue
        task, routing = _broker_task_gated(config, row, dispatched, os.environ.get("A2A_EDGE_SECRET", ""))
        if task is None or routing == "missing":
            processed.append({"outcome": "verdict-pending", "task_id": dispatched})
            continue
        if routing == "mismatch":
            # The routing gate found the task only on a broker that denies
            # owning it (brokerOfRecord contradiction). Consume once with a
            # distinct, visible status instead of a silent malformed drop —
            # the ledger must never quietly poison a head.
            _append_ledger(
                config,
                {
                    "ts": _utc_now(),
                    "kind": "a2a-verdict",
                    "task_id": dispatched,
                    "status": "broker-mismatch",
                    "task_status": str(task.get("status", "")),
                },
            )
            _comment_once(
                config,
                rows,
                pr=_pr_number_from_url(str(row.get("pr_url", ""))) or "",
                head=row.get("head_sha") if isinstance(row.get("head_sha"), str) else "",
                marker=f"broker-mismatch:{dispatched}",
                body=(
                    f"Collect routing gate: task `{dispatched}` is recorded on a broker that does "
                    "not own it (brokerOfRecord contradiction). The verdict is withheld — an "
                    "operator should reconcile the ledger row's broker against the brokers."
                ),
            )
            processed.append({"outcome": "verdict-broker-mismatch", "task_id": dispatched})
            continue
        if task.get("status") not in _TERMINAL_TASK_STATUSES:
            processed.append({"outcome": "verdict-pending", "task_id": dispatched})
            continue
        head = row.get("head_sha") if isinstance(row.get("head_sha"), str) else ""
        verdict_data = _verdict_from_task(task, head)
        if verdict_data is None:
            processed.extend(
                _consume_malformed_verdict(
                    config, rows, row, task, head=head, dispatched=dispatched, routing=routing
                )
            )
            continue
        verdict, findings = verdict_data
        _append_ledger(
            config,
            {
                "ts": _utc_now(),
                "kind": "a2a-verdict",
                "task_id": dispatched,
                "status": "consumed",
                "verdict": verdict,
                "findings": len(findings),
                "head_sha": head,
                **({"broker_corrected": routing} if routing.startswith("corrected:") else {}),
            },
        )
        # #1470: project the signed receipt (worker EdDSA signature + broker
        # countersig, carried verbatim in the task result) onto the PR. The
        # a2a-receipts workflow verifies it against the keyring and flips the
        # a2a/receipts gate — the promotion precondition — to success.
        receipt_status = _project_intake_receipt(config, rows, row, task)
        note = ""
        if row.get("arbitration") and getattr(config, "arbitration_mode", "off") == "true" and verdict != "approve":
            processed.append(
                _apply_arbitration_verdict(config, rows, row, head, dispatched, verdict, findings)
            )
            continue
        if verdict == "revise":
            revise_outcome = _dispatch_intake_revise(
                config, row, rows, findings, str(row.get("reviewer_node", "unknown")), dry_run=False
            )
            # #1370: approve/reject post the standard verdict comment below, but
            # a revise whose R2 dispatch skipped (author offline, caps, transport
            # failure) used to consume the verdict and vanish — the reviewer's
            # findings never surfaced on the PR, and with the head consumed no
            # later cycle would surface them. Post the same verdict comment with
            # a human-readable outcome note; _comment_once keeps repeated
            # collects from duplicating the same head+reason. A successful
            # dispatch already posted the comment (with the round note), so its
            # note is empty and nothing is added here.
            # #1767: before the findings go out of scope with the consumed
            # verdict, persist them if the skip was merely transient. Without
            # this the author-offline skip is terminal — no later cycle can
            # reconstruct the round's inputs.
            _record_deferred_revise(
                config,
                rows,
                row,
                findings,
                str(row.get("reviewer_node", "unknown")),
                revise_outcome,
            )
            revise_note = _revise_outcome_note(revise_outcome)
            if revise_note:
                _comment_once(
                    config,
                    rows,
                    pr=_pr_number_from_url(str(row.get("pr_url", ""))) or "",
                    head=head,
                    marker=f"revise-verdict:{revise_outcome.get('code') or revise_outcome.get('outcome')}",
                    body=_verdict_comment_body(
                        "revise",
                        findings,
                        str(row.get("reviewer_node", "unknown")),
                        dispatched,
                        revise_note,
                    ),
                )
            processed.append({"outcome": "verdict-consumed", "verdict": verdict, "revise": revise_outcome})
            continue
        if verdict == "reject":
            note = "reject verdict fails the gate — owner escalation required, no auto-close"
        elif verdict == "approve":
            note = (
                "signed receipt projected on this PR; a2a/receipts CI verifies it — "
                "A2A verdict is the final gate (a2a-nexus#2030)"
                if receipt_status == "posted"
                else "signed receipt has not been projected; delivery is pending or signed provenance is unavailable"
            )
        try:
            _pr_comment(
                config,
                _pr_number_from_url(str(row.get("pr_url", ""))) or "",
                _verdict_comment_body(verdict, findings, str(row.get("reviewer_node", "unknown")), dispatched, note),
            )
        except PromotionError:
            pass
        processed.append({"outcome": "verdict-consumed", "verdict": verdict, "findings": len(findings)})
    if len(pending) > config.collect_window:
        # #1394: surface window overflow so silent starvation cannot recur —
        # the report names how many dispatches were left unpended and the
        # oldest still-pending timestamp.
        remaining_rows = pending[config.collect_window :]
        oldest = next(
            (row.get("ts") for row in remaining_rows if isinstance(row.get("ts"), str)), ""
        )
        processed.append(
            {
                "outcome": "verdict-window-overflow",
                "polled": config.collect_window,
                "remaining": len(pending) - config.collect_window,
                "oldest_ts": oldest,
            }
        )
    return processed


def _retry_infra_failed_revise(
    config: Config,
    rows: list[dict[str, object]],
    row: dict[str, object],
    task: dict[str, object],
    *,
    task_id: str,
    pr: str,
    head: str,
    infra_class: str,
) -> dict[str, object]:
    """#2435 S1: consume an infrastructure-failed revise round and re-dispatch
    it once to a different node with the same reviewer findings.

    The findings come from the failed task's own payload (what the reviser was
    asked to fix) and the origin review-dispatch row supplies the revise
    target, exactly as a fresh revise verdict would. The failed node is
    excluded; when it was the author, the round goes to a B2 substitute."""
    failed_node = str(row.get("reviser_node") or row.get("node") or "")
    record = {
        "ts": _utc_now(), "kind": "a2a-revise-result", "task_id": task_id, "status": "infra_failed",
        "reason": infra_class, "task_status": str(task.get("status", "")), "pr": pr, "head_sha": head,
        "reviser_node": failed_node,
    }
    _append_ledger(config, record)
    rows.append(record)
    findings = _payload_findings(task)
    origin = next(
        (
            item for item in reversed(rows)
            if item.get("kind") == "a2a-dispatch" and item.get("head_sha") == head
            and _pr_number_from_url(str(item.get("pr_url", ""))) == pr
        ),
        None,
    )
    if not findings or origin is None:
        outcome: dict[str, object] = {
            "outcome": "revise-skipped",
            "code": "revise_infra_retry_inputs_missing" if origin is not None else "revise_infra_origin_missing",
        }
    else:
        # The retry is the same kind of round as the one that failed: a final
        # (#2435 S2) or identity (#2435 S4) round re-dispatched as an ordinary
        # one would hit the round limit or close the lineage instead.
        outcome = _dispatch_intake_revise(
            config, origin, rows, findings, str(origin.get("reviewer_node", "unknown")),
            dry_run=False, exclude=frozenset({failed_node}) if failed_node else frozenset(),
            final=bool(row.get("final")), identity=bool(row.get("identity")),
        )
    dispatched = outcome.get("outcome") == "revise-dispatched"
    _comment_once(
        config,
        rows,
        pr=pr,
        head=head,
        marker=f"revise-infra-failed:{task_id}",
        body=(
            f"Revision task `{task_id}` failed on `{failed_node or 'the reviser'}`'s host before producing "
            f"a result (`{infra_class}`). This is an infrastructure failure, not a revision: "
            + (
                f"it was re-dispatched to `{outcome.get('reviser', '?')}` (#2435)."
                if dispatched
                else f"the automatic retry was skipped (`{outcome.get('code', '?')}`) (#2435)."
            )
        ),
    )
    return {"outcome": "revise-infra-failed", "task_id": task_id, "infra_class": infra_class, "retry": outcome}


def _consume_revise_results(config: Config, *, dry_run: bool) -> list[dict[str, object]]:
    """Consume terminal revision tasks: republish revised trees through the
    full gate path on a fresh intake PR, or record drop recommendations for
    the human sweep. Failed or malformed results are consumed once and never
    re-dispatched (one revision dispatch per PR head)."""
    rows = _ledger_rows(config)
    consumed = {
        row.get("task_id") for row in rows if row.get("kind") == "a2a-revise-result"
    }
    pending = [
        row for row in rows if row.get("kind") == "a2a-revise-dispatch" and row.get("task_id") not in consumed
    ]
    results: list[dict[str, object]] = []
    # #1394: FIFO like _process_verdicts — oldest revision results first.
    for row in pending[: config.collect_window]:
        task_id = row.get("task_id")
        pr = row.get("pr")
        head = row.get("head_sha")
        node = row.get("node")
        name = row.get("name")
        provider = row.get("provider")
        tree = row.get("tree_sha256")
        if not all(isinstance(value, str) for value in (task_id, pr, head, node, name, provider, tree)):
            continue
        if dry_run:
            results.append({"outcome": "would-poll-revise", "task_id": task_id})
            continue
        task, routing = _broker_task_gated(config, row, str(task_id), os.environ.get("A2A_EDGE_SECRET", ""))
        if task is None or routing == "missing":
            results.append({"outcome": "revise-pending", "task_id": task_id})
            continue
        if routing == "mismatch":
            _append_ledger(
                config,
                {"ts": _utc_now(), "kind": "a2a-revise-result", "task_id": task_id,
                 "status": "broker-mismatch", "task_status": str(task.get("status", ""))},
            )
            _comment_once(
                config,
                rows,
                pr=str(pr),
                head=str(head),
                marker=f"broker-mismatch:{task_id}",
                body=(
                    f"Collect routing gate: revision task `{task_id}` is recorded on a broker that "
                    "does not own it (brokerOfRecord contradiction). The result is withheld — an "
                    "operator should reconcile the ledger row's broker against the brokers."
                ),
            )
            results.append({"outcome": "revise-broker-mismatch", "task_id": task_id})
            continue
        status = task.get("status")
        if status not in _TERMINAL_TASK_STATUSES:
            results.append({"outcome": "revise-pending", "task_id": task_id})
            continue
        if status != "succeeded":
            infra_class = _infra_failure_class(task)
            if infra_class is not None and len(_revise_infra_failures(rows, pr, head)) < _INFRA_RETRY_LIMIT:
                results.append(
                    _retry_infra_failed_revise(
                        config, rows, row, task, task_id=str(task_id), pr=str(pr), head=str(head),
                        infra_class=infra_class,
                    )
                )
                continue
            _append_ledger(
                config,
                {"ts": _utc_now(), "kind": "a2a-revise-result", "task_id": task_id, "status": "failed",
                 "task_status": str(status)},
            )
            _comment_once(
                config,
                rows,
                pr=str(pr),
                head=str(head),
                marker=f"revise-failed:{task_id}",
                body=(
                    f"Revision task `{task_id}` ended as `{status}` — a handler failure is a crash, "
                    "never a verdict. No automatic retry; human judgment continues on this PR."
                ),
            )
            results.append({"outcome": "revise-failed", "task_id": task_id, "task_status": str(status)})
            continue
        output = _task_result_output(task)
        revised = _revised_files_from_output(output, str(name), str(tree)) if output is not None else None
        if revised is not None:
            results.append(
                _republish_revised_candidate(
                    config, rows, revised=revised,
                    task_id=str(task_id), pr=str(pr), head=str(head), node=str(node),
                    name=str(name), provider=str(provider), tree=str(tree),
                )
            )
            continue
        drop_reason = ""
        if output is not None and output.get("outcome") == "drop_recommendation":
            recommendation = output.get("dropRecommendation")
            if (
                isinstance(recommendation, dict)
                and recommendation.get("reason")
                and output.get("skillName") == name
                and output.get("sourceTreeSha256") == tree
            ):
                drop_reason = str(recommendation.get("reason"))[:600]
        if drop_reason:
            _append_ledger(
                config,
                {"ts": _utc_now(), "kind": "a2a-revise-result", "task_id": task_id,
                 "status": "drop-recommended", "node": node, "name": name, "pr": pr,
                 "head_sha": head, "reason": drop_reason},
            )
            _comment_once(
                config,
                rows,
                pr=str(pr),
                head=str(head),
                marker=f"drop-recommend:{task_id}",
                body=(
                    "## Drop recommendation (auto-revision gate)\n\n"
                    f"- reviser `{node}` recommends dropping `{name}`: {drop_reason}\n"
                    "- recorded for the periodic human sweep; the PR stays open, nothing is auto-closed"
                ),
            )
            results.append({"outcome": "drop-recommended", "task_id": task_id})
            continue
        _append_ledger(
            config,
            {"ts": _utc_now(), "kind": "a2a-revise-result", "task_id": task_id, "status": "invalid"},
        )
        _comment_once(
            config,
            rows,
            pr=str(pr),
            head=str(head),
            marker=f"revise-invalid:{task_id}",
            body=(
                f"Revision task `{task_id}` returned a malformed result — treated as a handler "
                "failure, not a revision. No automatic retry; human judgment continues on this PR."
            ),
        )
        results.append({"outcome": "revise-invalid", "task_id": task_id})
    if len(pending) > config.collect_window:
        # #1394: same overflow visibility as the verdict window.
        remaining_rows = pending[config.collect_window :]
        oldest = next(
            (row.get("ts") for row in remaining_rows if isinstance(row.get("ts"), str)), ""
        )
        results.append(
            {
                "outcome": "revise-window-overflow",
                "polled": config.collect_window,
                "remaining": len(pending) - config.collect_window,
                "oldest_ts": oldest,
            }
        )
    return results


def _publish_row(
    outcome: dict[str, str],
    *,
    source: str,
    node: str,
    provider: str,
    name: str,
    tree: str,
    transport_id: str,
) -> dict[str, object]:
    """The kind-less publish row every lineage consumer keys off.

    `_candidate_trees_by_pr`, `_publish_lineage_groups`, `_promotable`,
    `_sweep_promoted_intakes` and the intake-state sweep all recognise a
    published candidate by exactly this row: no `kind`, a `url`, a 64-char
    `tree_sha256`. `_collect` has always written it after the ACK; the
    auto-revision gate republished revised trees through the same `_publish`
    but never wrote it. Field case (2026-09-11 → 09-21): 33 republished intake
    PRs were invisible to auto-promote, the supersede sweep closed nothing
    (`superseded_intakes=[]` every cycle), and the old PRs stayed open beside
    their replacements — the backlog's quiet engine.
    """
    return {
        "ts": _utc_now(),
        **outcome,
        "source": source,
        "node": node,
        "provider": provider,
        "name": name,
        "tree_sha256": tree,
        "transport_id": transport_id,
    }


_REPUBLISH_SOURCE = "revise"
_REPUBLISH_BACKFILL_SOURCE = "revise-backfill"


def _republished_without_publish_row(
    rows: list[dict[str, object]],
) -> list[dict[str, object]]:
    """Publish rows to backfill for republished trees the ledger never recorded.

    Evidence is the `a2a-revise-result status=republished` row itself, which
    carries the new PR url, branch, tree and transport id. A url that already
    has a kind-less publish row is skipped, so the backfill is idempotent and
    a ledger written by the fixed republish path yields nothing.
    """
    published = {
        row.get("url")
        for row in rows
        if row.get("kind") is None and isinstance(row.get("url"), str)
    }
    out: list[dict[str, object]] = []
    seen: set[str] = set()
    for row in rows:
        if row.get("kind") != "a2a-revise-result" or row.get("status") != "republished":
            continue
        url = row.get("new_pr_url")
        tree = row.get("new_tree_sha256")
        branch = row.get("new_branch")
        transport_id = row.get("new_transport_id")
        node, provider, name = row.get("node"), row.get("provider"), row.get("name")
        if not (
            isinstance(url, str) and url.startswith("https://github.com/")
            and _pr_number_from_url(url)
            and isinstance(tree, str) and len(tree) == 64
            and all(isinstance(v, str) and v for v in (branch, transport_id, node, provider, name))
        ):
            continue
        if url in published or url in seen:
            continue
        seen.add(url)
        out.append(
            _publish_row(
                {"outcome": "pr-opened", "branch": str(branch), "url": url},
                source=_REPUBLISH_BACKFILL_SOURCE,
                node=str(node), provider=str(provider), name=str(name),
                tree=tree, transport_id=str(transport_id),
            )
        )
    return out


def _backfill_republished(config: Config, *, dry_run: bool) -> dict[str, object]:
    """Operator command: record the publish rows the republish path omitted.

    One-off after deploying the fix; safe to rerun (idempotent). Read-only
    under --dry-run.
    """
    pending = _republished_without_publish_row(_ledger_rows(config))
    listed = [
        {"pr": _pr_number_from_url(str(row["url"])), "node": row["node"], "name": row["name"]}
        for row in pending
    ]
    if dry_run:
        return {"ok": True, "mode": "backfill-republished-dry-run", "would_record": listed}
    for row in pending:
        _append_ledger(config, row)
    return {"ok": True, "mode": "backfill-republished", "recorded": listed}


def _republish_revised_candidate(
    config: Config,
    rows: list[dict[str, object]],
    *,
    revised: list[tuple[str, bytes]],
    task_id: str,
    pr: str,
    head: str,
    node: str,
    name: str,
    provider: str,
    tree: str,
) -> dict[str, object]:
    try:
        original = _pr_skill_files(
            config, node=node, provider=provider, candidate_id=f"{name}-{tree[:12]}", head=head
        )
        original_exec = {relative: executable for relative, _, executable in original}
        candidate = _candidate_from_revised_files(node, provider, name, revised, original_exec)
    except PromotionError as error:
        locations = _secret_scan_locations(revised, error.code)
        _append_ledger(
            config,
            {"ts": _utc_now(), "kind": "a2a-revise-result", "task_id": task_id,
             "status": "invalid", "node": node, "name": name, "code": error.code,
             **({"path_roots": _disallowed_path_roots([path for path, _ in revised])}
                if error.code == "envelope_path_invalid" else {}),
             **({"locations": locations} if locations else {})},
        )
        where = "".join(
            f"\n- `{item['path']}:{item['line']}` (match length {item['length']})" for item in locations
        )
        _comment_once(
            config,
            rows,
            pr=pr,
            head=head,
            marker=f"revise-invalid:{task_id}",
            body=(
                f"Revision task `{task_id}` returned files that failed re-gating (`{error.code}`) — "
                "treated as a handler failure, not a revision. No automatic retry; human judgment "
                "continues on this PR."
                + (f"\n\nMatch locations (values not shown, #2399):{where}" if where else "")
            ),
        )
        return {"outcome": "revise-invalid", "task_id": task_id, "code": error.code}
    if candidate.tree_sha256 == tree:
        _append_ledger(
            config,
            {"ts": _utc_now(), "kind": "a2a-revise-result", "task_id": task_id,
             "status": "unchanged", "node": node, "name": name},
        )
        return {"outcome": "revise-unchanged", "task_id": task_id}
    try:
        outcome = _publish(config, candidate, created_at=_utc_now())
    except PromotionError as error:
        _append_ledger(
            config,
            {"ts": _utc_now(), "kind": "a2a-revise-result", "task_id": task_id,
             "status": "publish-failed", "node": node, "name": name, "code": error.code},
        )
        return {"outcome": "republish-failed", "task_id": task_id, "code": error.code}
    new_tree = candidate.tree_sha256
    if outcome["outcome"] in {"pr-opened", "existing-pr"}:
        # The same kind-less publish row `_collect` writes: without it the
        # republished PR has no candidate tree in the ledger and every
        # lineage consumer (auto-promote, supersede, promoted-intake sweep)
        # treats it as never published.
        _append_ledger(
            config,
            _publish_row(
                outcome,
                source=_REPUBLISH_SOURCE,
                node=node, provider=provider, name=name,
                tree=new_tree, transport_id=_transport_id(candidate),
            ),
        )
    record = {
        "ts": _utc_now(),
        "kind": "a2a-revise-result",
        "task_id": task_id,
        "status": "republished",
        "node": node,
        "provider": provider,
        "name": name,
        "pr": pr,
        "head_sha": head,
        "new_tree_sha256": new_tree,
        "new_transport_id": _transport_id(candidate),
        "new_branch": outcome.get("branch", ""),
        "new_pr_url": outcome.get("url", ""),
    }
    _append_ledger(config, record)
    rows.append(record)
    if outcome["outcome"] in {"pr-opened", "existing-pr"}:
        try:
            _dispatch_intake_review(config, candidate, outcome, transport_id=_transport_id(candidate))
        except PromotionError:
            pass
    new_pr = _pr_number_from_url(str(outcome.get("url", ""))) or "(pending)"
    if getattr(config, "supersede_autoclose_enabled", False):
        close_note = (
            "- this PR is superseded; opt-in auto-close will end it this cycle "
            "(same lineage, newer tree)"
        )
    else:
        close_note = (
            "- this PR is superseded and left open for the human to close (no auto-close)"
        )
    _comment_once(
        config,
        rows,
        pr=pr,
        head=head,
        marker=f"republished:{task_id}",
        body=(
            "## Revised candidate republished (auto-revision gate)\n\n"
            f"- revision task `{task_id}` produced a new tree `{new_tree[:12]}`\n"
            f"- fresh intake PR: {new_pr} — machine gates re-ran and an independent re-review was "
            "dispatched\n"
            f"{close_note}"
        ),
    )
    return {
        "outcome": "republished",
        "task_id": task_id,
        "new_tree_sha256": new_tree,
        "new_pr_url": outcome.get("url", ""),
    }


# --- R1 autorepair: bounded repair pass for mechanical stage gates (#1357) ---
# Only gate codes with a mechanical fix enter autorepair; structural codes
# (e.g. source_file_unsafe) are recorded as blocked and left to the human
# sweep. A repair never bypasses any gate: the full snapshot re-runs on the
# repaired copy, and the marker is re-stamped because the pipeline itself —
# not an outside actor — changed the content (mirrors autoinstall install).

_AUTOREPAIR_CODES = frozenset({
    "skill_frontmatter_invalid",
    # #2032: an unquoted description YAML reads differently (": ", " #", a
    # leading indicator); the deterministic repair re-renders it quoted.
    "skill_description_yaml_unsafe",
    "runtime_specific_claude",
    "runtime_specific_codex",
})


def _repair_skill_frontmatter(skill_dir: Path, expected_name: str) -> None:
    path = skill_dir / "SKILL.md"
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    body = lines
    description = ""
    if lines and lines[0] == "---":
        try:
            end = lines.index("---", 1)
        except ValueError:
            end = -1
        if end > 0:
            body = lines[end + 1:]
            for line in lines[1:end]:
                if ":" in line:
                    key, value = line.split(":", 1)
                    if key.strip() == "description":
                        description = _skill_frontmatter.unquote_scalar(value)
    if not (20 <= len(description) <= 1024):
        derived = ""
        for line in body:
            candidate_line = line.lstrip("# ").strip()
            if len(candidate_line) >= 20:
                derived = candidate_line[:1024]
                break
        if not derived:
            raise PromotionError("autorepair_frontmatter_underivable")
        description = derived
    if len(body) < 3:
        body = body + ["", "Follow the steps in order and record evidence for each step."][: 3 - len(body)]
    try:
        description_line = _skill_frontmatter.render_line("description", description)
    except ValueError:
        raise PromotionError("skill_description_yaml_unsafe") from None
    frontmatter = ["---", f"name: {expected_name}", description_line, "---"]
    path.write_text("\n".join(frontmatter + body) + "\n", encoding="utf-8")


def _autorepair_llm(skill_dir: Path, provider: str, llm_cmd: tuple[str, ...]) -> None:
    """One restricted model pass per markdown file that still carries
    runtime-specific couplings; every result is re-validated with the same
    gate patterns before it is accepted."""
    patterns = (*_CLAUDE_COUPLINGS, *_CODEX_COUPLINGS)
    listing = "\n".join(f"- {p.pattern}" for p in patterns)
    for path in sorted(skill_dir.rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        if not any(p.search(text) for p in patterns):
            continue
        prompt = (
            "Rewrite the following skill documentation so it is runtime-neutral.\n"
            f"The node's runtime is: {provider}.\n"
            "Remove or generalize every reference matching these patterns, keeping\n"
            "the procedure's meaning (use neutral wording such as 'the coding agent\n"
            "CLI' or 'the agent config directory'):\n"
            f"{listing}\n\n"
            "Rules: keep the markdown structure and frontmatter unchanged; do not\n"
            "add or remove steps; output ONLY the rewritten markdown.\n\n---\n" + text
        )
        completed = _run([*llm_cmd, prompt], timeout=300)
        repaired = completed.stdout.decode("utf-8").strip()
        if len(repaired) < max(64, len(text) // 4):
            raise PromotionError("autorepair_output_invalid")
        _scan_text(repaired.encode("utf-8"))
        for pattern in patterns:
            if pattern.search(repaired):
                raise PromotionError("autorepair_coupling_persists")
        path.write_text(repaired + "\n", encoding="utf-8")


def _autorepair_candidate(config: Config, provider: str, name: str, code: str) -> bool:
    """Best-effort: returns False when the repair cannot be completed; the
    caller then records the candidate as blocked with the original code."""
    skill_dir = config.provider_roots[provider] / name
    if not skill_dir.is_dir():
        return False
    try:
        if code in ("skill_frontmatter_invalid", "skill_description_yaml_unsafe"):
            _repair_skill_frontmatter(skill_dir, name)
        elif code in ("runtime_specific_claude", "runtime_specific_codex"):
            _autorepair_llm(skill_dir, provider, config.review_llm_cmd)
        else:
            return False
    except PromotionError:
        return False
    try:
        marker_path = skill_dir / ".autosave-meta.json"
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        marker["skill_sha256"] = hashlib.sha256((skill_dir / "SKILL.md").read_bytes()).hexdigest()
        marker_path.write_text(json.dumps(marker, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.chmod(marker_path, 0o600)
    except (OSError, ValueError, json.JSONDecodeError):
        return False
    return True


# Collection deliberately sequences visibility, remote reads, publication, and ack.
# --- R3 drop-recommendation sweep report (#1363) -----------------------------
# Read-only human sweep over the drop recommendations the auto-revision gate
# recorded (kind a2a-revise-result, status drop-recommended). The report only
# summarizes: it never deletes a ledger record, never comments, and never
# touches a PR — drop execution stays with a human (#1357 open decision (b)).
# Two private state files carry the sweep bookkeeping (same 0600/owner-only/
# no-hardlink invariants as the ledger):
#   drop-report.acked.jsonl  — task ids a human marked processed (--ack)
#   drop-report.sweeps.jsonl — task ids each prior report already showed,
#                              so "new_items" means "recorded since the last
#                              sweep ran".

_DROP_ACK_FILE = "drop-report.acked.jsonl"
_DROP_SWEEPS_FILE = "drop-report.sweeps.jsonl"
_DROP_LINEAGE_FIELDS = ("node", "name", "provider", "pr")


def _read_drop_jsonl(config: Config, filename: str, *, max_bytes: int = 262144) -> list[dict[str, object]]:
    """Safely read one drop-report state file; a missing file is empty and an
    unsafe one (symlink, hardlink, wrong mode or owner) fails closed."""
    path = config.promotion_state_dir / filename
    try:
        rows = _secure_fs.read_jsonl_rows(
            path, max_bytes=max_bytes, owner_id=os.geteuid(), exact_mode=0o600
        )
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError, _secure_fs.SecureFsError):
        raise PromotionError("drop_state_unsafe") from None
    if not _path_components_safe(path, final_kind="file", trust_root=config.home):
        raise PromotionError("drop_state_unsafe")
    return rows


def _drop_recommendation_items(config: Config) -> list[dict[str, object]]:
    """Join every drop-recommended ledger row with its revise dispatch so each
    item carries the fields the human sweep needs (author node, provider,
    intake PR link, revise round, reason, recorded time)."""
    rows = _ledger_rows(config)
    dispatches = {
        row["task_id"]: row
        for row in rows
        if isinstance(row.get("task_id"), str) and row.get("kind") == "a2a-revise-dispatch"
    }
    items: list[dict[str, object]] = []
    for row in rows:
        if row.get("kind") != "a2a-revise-result" or row.get("status") != "drop-recommended":
            continue
        task_id = row.get("task_id")
        dispatch = dispatches.get(task_id) if isinstance(task_id, str) else None
        extra = dispatch if isinstance(dispatch, dict) else {}
        pr = row.get("pr")
        pr_url = extra.get("pr_url")
        if not isinstance(pr_url, str) or not pr_url:
            pr_url = (
                f"https://github.com/{config.repo}/pull/{pr}"
                if isinstance(pr, str) and pr.isdigit()
                else ""
            )
        items.append(
            {
                "task_id": task_id if isinstance(task_id, str) else "",
                "node": row.get("node"),
                "name": row.get("name"),
                "provider": extra.get("provider"),
                "pr": pr,
                "pr_url": pr_url,
                "round": extra.get("round"),
                "reason": row.get("reason"),
                "recorded_at": row.get("ts"),
            }
        )
    return items


def _drop_lineage_key(item: dict[str, object]) -> tuple[str, str, str, str]:
    """One human decision: a skill lineage (author node + name + provider) on
    one intake PR. Multiple rounds land as separate items in the lineage."""
    return tuple(str(item.get(field) or "") for field in _DROP_LINEAGE_FIELDS)  # type: ignore[return-value]


def _drop_process_acks(
    config: Config, acks: list[str], acked: set[str]
) -> list[dict[str, object]]:
    """Record human-processed task ids in the ack state file (local
    bookkeeping only — never touches the ledger or a PR)."""
    _private_state_dir(config.promotion_state_dir, trust_root=config.home)
    ack_results = []
    for task_id in acks:
        already = task_id in acked
        if not already:
            _append_jsonl(
                config,
                _DROP_ACK_FILE,
                {"ts": _utc_now(), "kind": "drop-report-ack", "task_id": task_id},
                code="drop_state_unsafe",
            )
            acked.add(task_id)
        ack_results.append(
            {"task_id": task_id, "outcome": "already-acked" if already else "acked"}
        )
    return ack_results


def _drop_report(config: Config, *, acks: list[str]) -> dict[str, object]:
    for task_id in acks:
        if not _SAFE_COMPONENT_RE.fullmatch(task_id):
            raise PromotionError("drop_ack_invalid")
    if not acks:
        return _drop_report_unlocked(config, acks=acks)
    # #1477: --ack appends to the ack state file, so it shares promotion.lock
    # with run/collect. A plain sweep stays lock-free (viewable while a collect
    # is mid-flight); on contention no ack is recorded and each requested id
    # says so explicitly instead of looking acked.
    with _promotion_lock(config) as acquired:
        if not acquired:
            return {
                "ok": True,
                "mode": "drop-report",
                "status": "locked",
                "summary": {"new_items": 0, "pending_items": 0, "pending_lineages": 0, "nodes": {}},
                "pending": [],
                "ack": [{"task_id": task_id, "outcome": "locked"} for task_id in acks],
                "sweep_recorded": False,
            }
        return _drop_report_unlocked(config, acks=acks)


def _drop_report_unlocked(config: Config, *, acks: list[str]) -> dict[str, object]:
    acked_rows = _read_drop_jsonl(config, _DROP_ACK_FILE)
    acked = {row["task_id"] for row in acked_rows if isinstance(row.get("task_id"), str)}
    seen: set[str] = set()
    for row in _read_drop_jsonl(config, _DROP_SWEEPS_FILE):
        values = row.get("seen")
        if isinstance(values, list):
            seen.update(value for value in values if isinstance(value, str))
    ack_results = _drop_process_acks(config, acks, acked) if acks else []
    items = _drop_recommendation_items(config)
    firsts: dict[tuple[str, str, str, str], str] = {}
    for item in items:
        key = _drop_lineage_key(item)
        recorded = item.get("recorded_at")
        if isinstance(recorded, str) and recorded and (key not in firsts or recorded < firsts[key]):
            firsts[key] = recorded
    for item in items:
        item["first_recorded_at"] = firsts[_drop_lineage_key(item)]
    pending = sorted(
        (item for item in items if item["task_id"] not in acked),
        key=lambda item: (str(item["first_recorded_at"]), str(item["node"]), str(item["name"])),
    )
    for item in pending:
        item["new"] = item["task_id"] not in seen
    lineages = {_drop_lineage_key(item) for item in pending}
    nodes: dict[str, int] = {}
    for key in lineages:
        nodes[key[0]] = nodes.get(key[0], 0) + 1
    result: dict[str, object] = {
        "ok": True,
        "mode": "drop-report",
        "summary": {
            "new_items": sum(1 for item in pending if item["new"]),
            "pending_items": len(pending),
            "pending_lineages": len(lineages),
            "nodes": dict(sorted(nodes.items())),
        },
        "pending": pending,
    }
    if ack_results:
        result["ack"] = ack_results
    swept = False
    if acks or pending:
        try:
            _append_jsonl(
                config,
                _DROP_SWEEPS_FILE,
                {
                    "ts": _utc_now(),
                    "kind": "drop-report-sweep",
                    "seen": [item["task_id"] for item in pending],
                },
                code="drop_state_unsafe",
            )
            swept = True
        except PromotionError:
            pass
    result["sweep_recorded"] = swept
    return result


def _switch_summary(config: Config) -> dict[str, object]:
    """#3149: the effective publisher switches — booleans and codes only — so
    doctor can tell a lost flag file from an idle queue. When
    `skill-promotion.dispatch`/`.revise` vanished (2026-11-28) every collect
    still said `publisher_enabled: true`, and no intake PR was reviewed for
    weeks without any row saying why."""
    mode = str(getattr(config, "auto_approve_mode", "off"))
    return {
        "dispatch": bool(getattr(config, "dispatch_enabled", False)),
        "revise": bool(getattr(config, "revise_enabled", False)),
        "auto_approve": mode,
        "auto_approve_blocker": _auto_approve_blocker(config) if mode != "off" else None,
    }


def _collect(
    config: Config, *, dry_run: bool, results_only: bool = False, lock_wait: int | None = None
) -> dict[str, object]:
    if not config.publisher_enabled:
        _notify_publisher_off(config, dry_run=dry_run)
    result = _collect_core(config, dry_run=dry_run, results_only=results_only, lock_wait=lock_wait)
    result["switches"] = _switch_summary(config)
    return result


_PUBLISHER_HISTORY_DAYS = 30
_PUBLISHER_OFF_NOTICE_KIND = "publisher-off-notice"


def _recent_publish_activity(
    rows: list[dict[str, object]], *, now: float, days: int = _PUBLISHER_HISTORY_DAYS
) -> float | None:
    """Newest timestamp of a publisher-only ledger row within `days`, else
    None. Ordinary nodes only ever write `staged` rows; an opened intake PR or
    any `a2a-*` row exists only where the publisher has run."""
    cutoff = now - days * 86400
    newest: float | None = None
    for row in rows:
        kind = str(row.get("kind") or "")
        if not (row.get("outcome") in {"pr-opened", "existing-pr"} or kind.startswith("a2a-")):
            continue
        try:
            ts = datetime.strptime(str(row.get("ts")), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
        if ts >= cutoff and (newest is None or ts > newest):
            newest = ts
    return newest


def _notify_publisher_off(config: Config, *, dry_run: bool, now: float | None = None) -> bool:
    """#3149: one owner notice per UTC day when the publisher switch is off on
    a node that published within the last `_PUBLISHER_HISTORY_DAYS`. The
    2026-11-28 loss of `skill-promotion.publisher` stopped intake, results
    and promotion for five days and only surfaced in a manual audit."""
    if dry_run:
        return False
    try:
        rows = _ledger_rows(config)
    except PromotionError:
        return False
    current = time.time() if now is None else now
    newest = _recent_publish_activity(rows, now=current)
    if newest is None:
        return False
    day = time.strftime("%Y-%m-%d", time.gmtime(current))
    if any(row.get("kind") == _PUBLISHER_OFF_NOTICE_KIND and row.get("day") == day for row in rows):
        return False
    try:
        _append_ledger(config, {"ts": _utc_now(), "kind": _PUBLISHER_OFF_NOTICE_KIND, "day": day})
    except PromotionError:
        return False
    ago = int(max(0.0, current - newest) // 86400)
    text = (
        f"⚠️ 스킬 승격 퍼블리셔가 꺼진 채 수집이 돌았습니다 — 이 노드는 {ago}일 전까지 접수·리뷰를 처리했습니다. "
        "꺼져 있는 동안 접수 PR 발행·리뷰 결과 수집·승격이 모두 멈춥니다. "
        "켜기: ~/.claude/state/skill-promotion.publisher(`true`, 0600) 또는 CCC_SKILL_PROMOTION_PUBLISHER=1. "
        "퍼블리셔를 일부러 옮겼다면 이 노드의 skill-promotion/ledger.jsonl을 보관 처리하세요."
    )
    return _push_notify(config, event="SkillPublisherOff", text=text, dedup=f"SkillPublisherOff:{day}")


def _collect_core(
    config: Config, *, dry_run: bool, results_only: bool = False, lock_wait: int | None = None
) -> dict[str, object]:
    collector = _collect_results_unlocked if results_only else _collect_unlocked
    if not config.publisher_enabled:
        return {
            "ok": True,
            "mode": "collect",
            "publisher_enabled": False,
            "autonomy": config.autonomy,
            "published": [],
            "errors": [],
        }
    if config.autonomy == "kill":
        return {
            "ok": True,
            "mode": "collect",
            "publisher_enabled": True,
            "autonomy": "kill",
            "status": "autonomy-kill",
            "published": [],
            "errors": [],
        }
    dry_run = dry_run or config.autonomy == "dry-run"
    if dry_run:
        # A dry-run collect is read-only end to end: it previews envelopes
        # (`would-open-private-intake-pr`), never acks/publishes/dispatches, and
        # the verdict/revise passes only report `would-poll-*`. It therefore
        # skips promotion.lock so a manual preview neither blocks nor is
        # blocked by the nightly collect waiting on CI (#1477).
        _private_state_dir(config.promotion_state_dir, trust_root=config.home)
        return collector(config, dry_run=True)
    with _promotion_lock(config, wait_sec=lock_wait) as acquired:
        if not acquired:
            return _locked_result({
                "mode": "collect",
                "publisher_enabled": True,
                "autonomy": config.autonomy,
                "published": [],
                "errors": [],
            }, lock_wait)
        # #2705: fast-forward the procedure-docs clone before any dispatch reads it.
        docs = _refresh_procedure_docs(config)
        result = collector(config, dry_run=False)
        if docs is not None and isinstance(result, dict):
            result["procedure_docs"] = docs
        return result


def _collect_sources(config: Config) -> tuple[tuple[str, str], ...]:
    """Every collect source as (label, expected node) in canonical order.

    The local outbox is one source among the fleet's (#1647): it competes for
    the same bounded admission budget as the SSH exporters instead of draining
    the global cap ahead of them. Canonical order is local first, then
    `collect_nodes` order; rotation (below) decides where a given run starts.
    """
    # Colon is forbidden in node aliases, so this one escaped remote label
    # cannot collide with either another alias or the synthetic local source.
    sources: list[tuple[str, str]] = [("local", config.node)]
    for node in config.collect_nodes:
        if node != config.node:
            sources.append(("remote:local" if node == "local" else node, node))
    return tuple(sources)


def _rotate_sources(
    sources: tuple[tuple[str, str], ...], cursor_source: str | None
) -> tuple[tuple[str, str], ...]:
    """Start the round-robin after the source the previous collect rotated to.

    The cursor stores source labels, not positions, so reordering, adding, or
    removing a source can never leave the rotation pointing at the wrong node:
    an unknown label (removed/renamed source, or no cursor yet) falls back to
    the canonical local-first order and every valid source stays in the cycle.
    """
    if cursor_source is not None:
        for index, (label, _) in enumerate(sources):
            if label == cursor_source:
                return (*sources[index + 1:], *sources[: index + 1])
    return sources


def _collect_cursor_unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _read_collect_cursor(config: Config) -> str | None:
    """The source label the previous real collect rotated to, or None.

    Missing state is explicit: the run begins at the canonical first source,
    exactly like every pre-#1647 collect. A present but unsafe (mode/owner/
    symlink) or invalid (undecodable, wrong schema, bad label) cursor fails
    closed with a distinct code — silently resetting it would quietly restart
    the local-first starvation this cursor exists to prevent.
    """
    path = config.promotion_state_dir / _COLLECT_CURSOR_FILENAME
    try:
        linked = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise PromotionError("collect_cursor_unsafe") from None

    def signature(metadata: os.stat_result) -> tuple[int, ...]:
        if (
            _secure_fs.owner_only_regular_violation(metadata, owner_id=os.geteuid())
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_size > _MAX_COLLECT_CURSOR_BYTES
        ):
            raise PromotionError("collect_cursor_unsafe")
        return (metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_uid,
                metadata.st_nlink, metadata.st_size, metadata.st_mtime_ns,
                metadata.st_ctime_ns)

    # Refuse special files before open; NONBLOCK also prevents a FIFO swapped
    # in between lstat/open from holding the publisher lock indefinitely.
    expected = signature(linked)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
                             | getattr(os, "O_CLOEXEC", 0))
        try:
            if signature(os.fstat(descriptor)) != expected:
                raise PromotionError("collect_cursor_unsafe")
            chunks: list[bytes] = []
            remaining = _MAX_COLLECT_CURSOR_BYTES + 1
            while remaining:
                chunk = os.read(descriptor, remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            payload = b"".join(chunks)
            if (len(payload) > _MAX_COLLECT_CURSOR_BYTES
                    or signature(os.fstat(descriptor)) != expected
                    or signature(path.lstat()) != expected):
                raise PromotionError("collect_cursor_unsafe")
        finally:
            os.close(descriptor)
    except OSError:
        raise PromotionError("collect_cursor_unsafe") from None


    try:
        value = json.loads(payload.decode("utf-8"), object_pairs_hook=_collect_cursor_unique_object)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise PromotionError("collect_cursor_invalid") from None
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "last_source", "updated_at"}
        or type(value.get("schema_version")) is not int
        or value.get("schema_version") != _COLLECT_CURSOR_SCHEMA
        or not isinstance(value.get("updated_at"), str)
        or not 1 <= len(value["updated_at"]) <= 128
    ):
        raise PromotionError("collect_cursor_invalid")
    last_source = value.get("last_source")
    if not isinstance(last_source, str) or (
        last_source != "remote:local" and not _SAFE_COMPONENT_RE.fullmatch(last_source)
    ):
        raise PromotionError("collect_cursor_invalid")
    return last_source


def _write_collect_cursor(config: Config, last_source: str) -> None:
    """Atomically persist the rotation point (owner-only, 0600).

    Called only while the promotion lock is held by a real (non-dry) collect,
    so concurrent collects cannot interleave writes and a locked collect that
    never ran advances nothing.
    """
    # Recheck after publish/ACK work before replacing any existing entry.
    # Cooperating state writers share promotion.lock in the private state dir.
    _read_collect_cursor(config)
    record = {
        "schema_version": _COLLECT_CURSOR_SCHEMA,
        "last_source": last_source,
        "updated_at": _utc_now(),
    }
    try:
        synced = _secure_fs.atomic_write_bytes(
            config.promotion_state_dir / _COLLECT_CURSOR_FILENAME,
            (_secure_fs.json_line(record) + "\n").encode("utf-8"),
            mode=0o600,
        )
        if not synced:
            raise PromotionError("collect_cursor_write_failed")
    except (OSError, _secure_fs.SecureFsError):
        raise PromotionError("collect_cursor_write_failed") from None


def _collect_envelopes(
    config: Config,
    errors: list[dict[str, str]],
    cursor_source: str | None = None,
    *,
    blocked: list[dict[str, str]] | None = None,
) -> list[tuple[Candidate, str, str, str]]:
    """Gather local + remote pending envelopes, de-duplicated by transport id.

    Admission is round-robin and bounded fairly by source (#1617, #1647). Each
    source is fetched up front with a reserved share of the global
    `_MAX_CANDIDATES_PER_RUN` budget, and the run starts after the source the
    previous collect rotated to (`cursor_source`), so:

    - a full local outbox can no longer spend the whole 64-envelope budget
      before any SSH exporter is consulted, and the local outbox is bounded to
      the same per-source share as every remote;
    - repeated max_prs=1 runs still reach every local and remote source across
      runs, instead of always beginning with the local queue;
    - a remote that fails to export only loses its own share (reported in
      `errors`) — the other sources are still fetched, and the failed one is
      retried when the rotation comes back around;
    - an exporter's `blocked` diagnostics (a triggerless legacy envelope it
      deliberately leaves in place, #2099) go to `blocked`, never `errors`
      (#2285). The skip is the designed outcome, not a failed source: folding
      it into `errors` turned the whole collect `failed` on every run whose
      rotation happened to reach that outbox, while the same run published the
      other sources normally.

    `collect_nodes` order remains the within-round tie-break, a single-source
    fleet keeps the exact pre-#1647 behavior (share = full budget), and the
    per-remote fetch stays bounded by `max_prs` (1..3) so the exporter CLI's
    `--limit 1..3` contract holds.
    """
    if blocked is None:
        blocked = []
    sources = _rotate_sources(_collect_sources(config), cursor_source)
    share, remainder = divmod(_MAX_CANDIDATES_PER_RUN, len(sources))
    per_source: list[list[tuple[Candidate, str, str, str]]] = []
    seen: set[str] = set()
    total = 0

    def gather(values: list[object], source: str, expected_node: str | None) -> None:
        nonlocal total
        rows: list[tuple[Candidate, str, str, str]] = []
        # Registered before parsing so a mid-list failure keeps the rows already
        # accepted from this source, matching the previous behaviour.
        per_source.append(rows)
        for value in values:
            candidate, created_at, transport_id = _candidate_from_envelope(value)
            if expected_node is not None and candidate.node != expected_node:
                raise PromotionError("remote_node_mismatch")
            if transport_id in seen:
                continue
            seen.add(transport_id)
            rows.append((candidate, created_at, transport_id, source))
            total += 1

    for index, (label, expected_node) in enumerate(sources):
        if total >= _MAX_CANDIDATES_PER_RUN:
            break
        remaining = min(share + (index < remainder), _MAX_CANDIDATES_PER_RUN - total)
        if label == "local":
            # A broken local state dir still fails the collect outright, as
            # before; remotes degrade to per-source errors.
            gather(_pending_envelopes(config, limit=remaining, blocked=blocked), label, expected_node)
        else:
            try:
                gather(
                    _remote_envelopes(
                        _collect_dial(config, expected_node),
                        limit=min(remaining, config.max_prs),
                        blocked=blocked,
                    ),
                    label,
                    expected_node,
                )
            except PromotionError as error:
                errors.append({"source": label, "code": error.code})
    collected: list[tuple[Candidate, str, str, str]] = []
    for round_ in itertools.zip_longest(*per_source):
        collected.extend(row for row in round_ if row is not None)
    return collected


def _collect_unlocked(config: Config, *, dry_run: bool) -> dict[str, object]:
    """The collect body; the caller holds promotion.lock unless dry_run."""
    _run(["gh", "auth", "status", "--hostname", "github.com"])
    _require_private_repo(config)
    errors: list[dict[str, str]] = []
    # #2285: exporter skip diagnostics (triggerless legacy envelopes left in
    # place at their source) are reported, but do not fail the collect.
    blocked: list[dict[str, str]] = []
    # #1647: resume the source rotation where the previous real collect
    # stopped. The cursor is read in dry-run too so the preview matches what a
    # real run would admit; only the locked, real run below ever advances it —
    # dry-run neither writes the cursor nor acks.
    cursor_source = _read_collect_cursor(config)
    start_source = _rotate_sources(_collect_sources(config), cursor_source)[0][0]
    collected = _collect_envelopes(config, errors, cursor_source, blocked=blocked)

    published: list[dict[str, str]] = []
    opened = 0
    # #2203: the source that received this run's last PR slot. The cursor is
    # advanced to it (not to `start_source`), so the next run resumes right
    # after the last source actually served — a true round-robin. Persisting
    # the start source instead moved the rotation one source per run whatever
    # `max_prs` was, so with a backlog on the first few sources a node late in
    # `collect_nodes` waited up to len(sources) runs for its first slot, and an
    # empty start source let the same busy neighbour win consecutive runs.
    last_opened_source: str | None = None
    for candidate, created_at, transport_id, source in collected:
        if opened >= config.max_prs:
            break
        try:
            _require_description_trigger(candidate.description)
            if dry_run:
                outcome = {
                    "outcome": "would-open-private-intake-pr",
                    "branch": _branch(config, candidate),
                }
            else:
                outcome = _publish(config, candidate, created_at=created_at)
        except PromotionError as error:
            errors.append(
                {"source": source, "name": candidate.name, "code": error.code}
            )
            continue
        row = {
            **outcome,
            "source": source,
            "node": candidate.node,
            "provider": candidate.provider,
            "name": candidate.name,
            "tree_sha256": candidate.tree_sha256,
            "transport_id": transport_id,
        }
        published.append(row)
        if outcome["outcome"] == "pr-opened":
            opened += 1
            last_opened_source = source
        if not dry_run and outcome["outcome"] in {"pr-opened", "existing-pr"}:
            try:
                if source == "local":
                    if not _ack_local(config, transport_id):
                        raise PromotionError("local_ack_failed")
                else:
                    _remote_ack(_collect_dial(config, candidate.node), transport_id)
                _append_ledger(config, {"ts": _utc_now(), **row})
            except PromotionError as error:
                errors.append(
                    {"source": source, "name": candidate.name, "code": error.code}
                )
            if config.dispatch_enabled:
                row["dispatch"] = _dispatch_intake_review(
                    config, candidate, outcome, transport_id=transport_id
                )
    if not dry_run and len(_collect_sources(config)) > 1:
        # #1647: the cursor tracks admission rotation only. Publish and ACK
        # outcomes above are reported verbatim in `published`/`errors` and
        # never rewind it: an envelope that failed to publish stays pending
        # (unacked) at its source's head and is retried when the rotation
        # returns. A single-source fleet has nothing to rotate and writes
        # nothing. #2203: a run that opened PRs rotates past the last source
        # it served; a run that opened none still steps past its start source
        # so an all-empty or all-failing head cannot pin the rotation.
        try:
            _write_collect_cursor(config, last_opened_source or start_source)
        except PromotionError as error:
            # Publication/ACK/ledger effects are already real. Preserve them;
            # a failed sync can mean the cursor changed but is not durable.
            errors.append({"source": "collect-cursor", "code": error.code})
    return {
        "ok": not errors,
        "mode": "collect-dry-run" if dry_run else "collect",
        "publisher_enabled": True,
        "autonomy": config.autonomy,
        "repo": config.repo,
        "published": published,
        "errors": errors,
        "blocked": blocked,
        **_collect_completed(config, dry_run=dry_run),
    }


def _collect_results_unlocked(config: Config, *, dry_run: bool) -> dict[str, object]:
    """Consume completed work without reading/acking outboxes or admitting new candidates."""
    _run(["gh", "auth", "status", "--hostname", "github.com"])
    _require_private_repo(config)
    return {
        "ok": True,
        "mode": "collect-results-dry-run" if dry_run else "collect-results",
        "publisher_enabled": True,
        "autonomy": config.autonomy,
        "repo": config.repo,
        "published": [],
        "errors": [],
        **_collect_completed(config, dry_run=dry_run),
    }


def _collect_completed(config: Config, *, dry_run: bool) -> dict[str, object]:
    revise: dict[str, object] | None = None
    if config.revise_enabled:
        # Three ledger reads on purpose, in this order: _process_verdicts
        # appends verdict, comment, deferral, and a2a-revise-dispatch rows;
        # _sweep_deferred_revises (#1767) must then see those deferrals, and
        # both append a2a-revise-dispatch rows that _consume_revise_results
        # must see in the same cycle (fresh revise tasks are polled at once).
        revise = {
            "verdicts": _process_verdicts(config, dry_run=dry_run),
            "deferred": _sweep_deferred_revises(config, dry_run=dry_run),
            "results": _consume_revise_results(config, dry_run=dry_run),
        }
        # #1628: read after the passes above, so verdicts appended in this
        # cycle are included. Present only when non-empty — an unattributable
        # verdict is an anomaly worth seeing in the output, not a routine
        # gauge that trains the reader to ignore it.
        unattributable = _unattributable_verdicts(_ledger_rows(config))
        if unattributable:
            revise["unattributable_verdicts"] = unattributable
    # Last, and outside `revise_enabled`: drain observes what an approve
    # verdict left behind, so it must still run on a publisher with revision
    # rounds switched off, and it must see any verdict rows the passes above
    # appended in this same cycle.
    drain = _collect_drain(config, dry_run=dry_run)
    return {"revise": revise, **drain}


_INTAKE_BRANCH_RE = re.compile(
    r"^skill-intake/(?P<node>[a-z][a-z0-9_-]{1,31})/(?P<name>[a-z0-9]+(?:-[a-z0-9]+)*)"
    r"-(?P<provider>claude|codex|piri|danso)-(?P<suffix>[0-9a-f]{12})$"
)
_REDISPATCH_LIMIT = 3
_REDISPATCH_MIN_AGE_SEC = 600


def _intake_branch_parts(branch: str) -> dict[str, str] | None:
    """`skill-intake/<node>/<name>-<provider>-<tree12>` -> parts, else None."""
    match = _INTAKE_BRANCH_RE.match(branch or "")
    return match.groupdict() if match else None


def _missing_dispatch_prs(
    rows: list[dict[str, object]],
    open_prs: list[dict[str, object]],
    *,
    now: float,
    min_age_sec: int = _REDISPATCH_MIN_AGE_SEC,
    limit: int = _REDISPATCH_LIMIT,
) -> list[dict[str, object]]:
    """Open intake PRs whose exact head never got a review round.

    Pure selection (no network) so it is unit-testable: a PR is owed a
    dispatch when no `a2a-dispatch`, `a2a-receipt` or `a2a-verdict` row
    names its head. PRs younger than `min_age_sec` are left to the publish
    path that just opened them; the oldest debt is paid first; `limit`
    bounds the per-cycle CI wait (each dispatch may block up to
    DISPATCH_CI_WAIT_SEC on the `skills` check).
    """
    # #2435 S1: a round consumed as an infrastructure failure never reviewed
    # the head, so it does not settle it — the head is owed one more round.
    # The retry budget lives in `_process_verdicts`: past the budget the
    # failure is recorded as `malformed`, which settles the head as before.
    infra_failed = _infra_failed_task_ids(rows)
    settled: set[str] = set()
    for row in rows:
        kind = row.get("kind")
        if kind not in {"a2a-dispatch", "a2a-receipt", "a2a-verdict"}:
            continue
        if kind == "a2a-verdict" and row.get("status") == "infra_failed":
            continue
        if kind == "a2a-dispatch" and row.get("dispatched_task") in infra_failed:
            continue
        if kind == "a2a-receipt" and row.get("task_id") in infra_failed:
            continue
        head = row.get("head_sha")
        if isinstance(head, str):
            settled.add(head)
    owed: list[dict[str, object]] = []
    for pr in open_prs:
        head = pr.get("head")
        branch = pr.get("branch")
        created = pr.get("created_at")
        if not isinstance(head, str) or not isinstance(branch, str) or not isinstance(created, (int, float)):
            continue
        if head in settled or _intake_branch_parts(branch) is None:
            continue
        if now - float(created) < min_age_sec:
            continue
        owed.append(pr)
    # #2656: a head whose `skills` check is known red goes last. It stays
    # eligible (a re-run CI can turn it green), but oldest-first alone let
    # three red PRs hold every slot of every cycle and starve newer intakes.
    red_heads = {key[1] for key in map(_ci_skip_key, rows) if key is not None and key[2] == "failure"}
    owed.sort(key=lambda item: (item["head"] in red_heads, float(item["created_at"])))
    return owed[:limit]


def _open_intake_prs(config: Config) -> list[dict[str, object]]:
    completed = _run(
        [
            "gh", "pr", "list", "--repo", config.repo, "--state", "open", "--limit", "100",
            "--json", "number,url,headRefName,headRefOid,createdAt",
        ]
    )
    try:
        items = json.loads(completed.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PromotionError("github_output_invalid") from error
    prs: list[dict[str, object]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        branch = item.get("headRefName")
        if not isinstance(branch, str) or _intake_branch_parts(branch) is None:
            continue
        created = item.get("createdAt")
        try:
            created_ts = datetime.strptime(str(created), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
        prs.append(
            {
                "number": str(item.get("number")),
                "url": str(item.get("url", "")),
                "branch": branch,
                "head": str(item.get("headRefOid", "")),
                "created_at": created_ts,
            }
        )
    return prs


# ---------------------------------------------------------------------------
# #2435 S2: A2A arbitration replaces every "human judgment" end state of the
# intake loop (owner decision 2026-10-21). Instead of hooking each producer,
# one sweep re-derives the unsettled state of every open intake PR from the
# ledger each collect — so the backlog that predates this code is handled by
# the same path as new cases. An unsettled lineage gets ONE arbitration: an
# independent review round (author, every prior reviewer and every reviser of
# the lineage excluded) whose verdict is applied mechanically:
#   approve -> the normal promote path;
#   revise  -> one final revise round beyond the round limit (any trusted
#              substitute may take it); the next review decides;
#   reject  -> the intake PR is closed (reopenable, never deleted).
# A lineage that becomes unsettled again after its arbitration, or whose
# arbitration cannot be obtained within the grace period, is closed too. P10
# (public graduation) is out of scope and stays an owner decision.
_ARBITRATION_KIND = "a2a-arbitration"
_ARBITRATION_CLOSED_KIND = "a2a-arbitration-closed"
# A revise verdict whose revision never went anywhere (author offline, the
# lineage's substitute used up, deferred retries exhausted) is unsettled only
# after this long — the deferred-revise sweep gets its chance first.
_ARBITRATION_STUCK_SEC = 24 * 3600
# An arbitration request that cannot be dispatched for this long (no eligible
# reviewer online, broker down) closes the lineage as arbiter-unavailable.
_ARBITRATION_GRACE_SEC = 48 * 3600
_ARBITRATION_LIMIT = 4  # per collect; each dispatch may wait on the skills check
# Revise outcomes that leave the head with nothing left to run. #2657: a round
# whose revised tree could not be republished (`publish-failed`, e.g. the
# revised description failing `description_trigger_missing`) or came back
# identical (`unchanged`) used to fall through to `None` — `revise_stuck`
# only fires when no revise was dispatched — so the intake PR stayed open
# with no owner (fleet-skills#654, 2026-10-29 → 2026-11-04). Every status a
# `a2a-revise-result` row can carry must be terminal here, `republished`
# (superseded), or `infra_failed` (retried) — pinned by the arbitration test.
_ARBITRATION_TERMINAL_REVISE = frozenset(
    {"failed", "invalid", "drop-recommended", "broker-mismatch", "publish-failed", "unchanged"}
)


def _iso_epoch(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _arbitration_state(
    rows: list[dict[str, object]], pr: str, head: str, node: str, name: str, *, now: float
) -> tuple[str | None, bool]:
    """(trigger, lineage_already_arbitrated) for one open intake PR head.

    Pure over the ledger. The trigger is None while anything is still in
    flight for this head (an unanswered review or revise task), or when the
    head is in a state the normal loop settles on its own.
    """
    infra_failed = _infra_failed_task_ids(rows)
    verdicts_by_task = {
        row.get("task_id"): row for row in rows if row.get("kind") == "a2a-verdict"
    }
    revise_results = {
        row.get("task_id"): row for row in rows if row.get("kind") == "a2a-revise-result"
    }
    dispatches = [
        row for row in rows
        if row.get("kind") == "a2a-dispatch" and row.get("head_sha") == head
        and _pr_number_from_url(str(row.get("pr_url", ""))) == pr
        and row.get("dispatched_task") not in infra_failed
    ]
    arbitrated = any(
        row.get("kind") == "a2a-dispatch" and row.get("arbitration")
        and row.get("node") == node and row.get("name") == name
        and row.get("dispatched_task") not in infra_failed
        for row in rows
    )
    if any(row.get("dispatched_task") not in verdicts_by_task for row in dispatches):
        return None, arbitrated  # a review round is still running
    # Only revise rounds dispatched after the head's latest review count: a
    # newer review (e.g. the arbitration round itself) supersedes every revise
    # outcome before it, so an arbiter's approve is never re-read as the old
    # `revise_failed` that triggered the arbitration.
    review_ids = {id(row) for row in dispatches}
    last_review = max((index for index, row in enumerate(rows) if id(row) in review_ids), default=-1)
    revises = [
        row for index, row in enumerate(rows)
        if index > last_review
        and row.get("kind") == "a2a-revise-dispatch" and row.get("pr") == pr and row.get("head_sha") == head
        and row.get("task_id") not in infra_failed
        and not row.get("identity")  # #2435 S4: `_sweep_identity_holds` owns those
    ]
    if any(row.get("task_id") not in revise_results for row in revises):
        return None, arbitrated  # a revise round is still running
    # Revise outcomes on this head that leave nothing for the normal loop.
    for row in reversed(revises):
        status = str(revise_results[row.get("task_id")].get("status", ""))
        if status == "drop-recommended":
            return "drop_recommended", arbitrated
        if status in _ARBITRATION_TERMINAL_REVISE:
            return "revise_failed", arbitrated
        if status == "republished":
            return None, arbitrated  # superseded by a fresh intake PR
    if not dispatches:
        return None, arbitrated  # never reviewed: the missing-dispatch sweep owns it
    last = verdicts_by_task[dispatches[-1].get("dispatched_task")]
    status, verdict = last.get("status"), last.get("verdict")
    if status == "malformed" or status == "broker-mismatch":
        return "review_failed", arbitrated
    if status != "consumed":
        return None, arbitrated
    if verdict == "reject":
        return "reject", arbitrated
    if verdict == "revise" and not revises:
        if any(
            row.get("kind") == "a2a-revise-comment" and row.get("pr") == pr
            and row.get("head_sha") == head and row.get("marker") == "round-limit"
            for row in rows
        ):
            return "round_limit", arbitrated
        consumed_at = _iso_epoch(last.get("ts"))
        if consumed_at is not None and now - consumed_at >= _ARBITRATION_STUCK_SEC:
            return "revise_stuck", arbitrated
    return None, arbitrated


def _arbitration_appendix(
    rows: list[dict[str, object]], pr: str, node: str, name: str, trigger: str
) -> str:
    """Publisher-authored procedure appendix for an arbitration round.

    History is metadata only (dates, nodes, verdicts, statuses, stable codes):
    no candidate text and no reviewer finding text, so nothing in it can be
    mistaken for, or smuggle in, candidate content."""
    lines = [
        "## ARBITRATION ROUND (publisher-generated scaffolding, #2435)",
        "",
        "This is the final independent decision for this skill lineage. The automatic review",
        f"loop could not settle it on its own (trigger: `{trigger}`). Your verdict is applied",
        "mechanically, with no human step after it:",
        "",
        "- `approve`: the candidate is promoted as it is.",
        "- `revise`: exactly ONE final revision round is dispatched with your findings; the",
        "  next independent review then decides, and anything but `approve` closes the PR.",
        "- `reject`: the intake PR is closed (archived; the owner can reopen it).",
        "",
        "Judge the candidate on its merits against the rubric, exactly as a normal review.",
        "The history below is context only — earlier rounds may have been wrong, and a",
        "failed round says nothing about the candidate.",
        "",
        f"### Lineage history for `{name}` (author node `{node}`, newest last)",
    ]
    pr_by_task = _pr_by_dispatched_task(rows)
    entries: list[str] = []
    for row in rows:
        kind = row.get("kind")
        stamp = str(row.get("ts", ""))[:16]
        if kind == "a2a-dispatch" and row.get("node") == node and row.get("name") == name:
            entries.append(
                f"- {stamp} review dispatched to `{row.get('reviewer_node', '?')}` "
                f"(PR #{_pr_number_from_url(str(row.get('pr_url', ''))) or '?'})"
            )
        elif kind == "a2a-verdict":
            task = row.get("task_id")
            if isinstance(task, str) and _verdict_pr(task, pr_by_task) is not None:
                if not any(
                    item.get("dispatched_task") == task and item.get("node") == node and item.get("name") == name
                    for item in rows if item.get("kind") == "a2a-dispatch"
                ):
                    continue
                outcome = row.get("verdict") or row.get("status")
                reason = f" ({row.get('reason')})" if row.get("reason") else ""
                entries.append(f"- {stamp} review result: `{outcome}`{reason}")
        elif kind == "a2a-revise-dispatch" and row.get("node") == node and row.get("name") == name:
            entries.append(
                f"- {stamp} revise round {row.get('round', '?')} dispatched to `{row.get('reviser_node', '?')}`"
            )
        elif kind == "a2a-revise-result" and row.get("node") in (None, node) and row.get("name") in (None, name):
            if any(
                item.get("task_id") == row.get("task_id") and item.get("node") == node and item.get("name") == name
                for item in rows if item.get("kind") == "a2a-revise-dispatch"
            ):
                entries.append(f"- {stamp} revise result: `{row.get('status', '?')}`")
    lines.extend(entries[-24:] or ["- (no recorded history)"])
    return "\n".join(lines)


def _arbitration_close(
    config: Config,
    rows: list[dict[str, object]],
    *,
    pr: str,
    head: str,
    node: str,
    name: str,
    reason: str,
    detail: str = "",
) -> dict[str, object]:
    lifecycle = (
        "archived:arbiter-unavailable" if reason == "arbiter-unavailable"
        else "archived:identity-unresolved" if reason.startswith("identity-")
        else "archived:arbiter-closed"
    )
    headline = (
        "플릿 식별자 일반화가 끝나지 않아 이 intake PR을 종료합니다 (#2435 S4)."
        if reason.startswith("identity-") else "A2A 중재 결과로 이 intake PR을 종료합니다 (#2435)."
    )
    body = (
        f"{headline}\n\n"
        f"- 사유: `{reason}`" + (f" — {detail}" if detail else "") + "\n"
        f"- 계보: `{node}` / `{name}`\n"
        "- 이 종료는 삭제가 아닙니다. 오너가 PR을 다시 열면 일반 리뷰 루프로 돌아갑니다.\n"
        "- intake 브랜치는 검토 전용이므로 merge되지 않고 종료됩니다.\n"
    )
    try:
        _run(["gh", "pr", "close", pr, "--repo", config.repo, "--comment", body])
    except PromotionError as error:
        return {"outcome": "arbitration-close-failed", "pr": pr, "code": error.code}
    record = {"ts": _utc_now(), "kind": _ARBITRATION_CLOSED_KIND, "pr": pr, "head_sha": head,
              "node": node, "name": name, "reason": reason, "lifecycle": lifecycle}
    _append_ledger(config, record)
    rows.append(record)
    state = {"ts": _utc_now(), "kind": _INTAKE_STATE_KIND, "pr": pr, "state": "CLOSED"}
    _append_ledger(config, state)
    rows.append(state)
    return {"outcome": "arbitration-closed", "pr": pr, "reason": reason}


def _candidate_from_open_pr(config: Config, pr: dict[str, object]) -> Candidate:
    """Rebuild an intake PR's candidate from its head through the envelope gates."""
    parts = _intake_branch_parts(str(pr["branch"])) or {}
    if not parts:
        raise PromotionError("redispatch_branch_invalid")
    candidate_id = f"{parts['name']}-{parts['suffix']}"
    manifest_tree = _pr_manifest_tree(
        config, node=parts["node"], provider=parts["provider"], candidate_id=candidate_id, head=str(pr["head"])
    )
    files = _pr_skill_files(
        config, node=parts["node"], provider=parts["provider"], candidate_id=candidate_id, head=str(pr["head"])
    )
    candidate = _candidate_from_revised_files(
        parts["node"], parts["provider"], parts["name"],
        [(relative, content) for relative, content, _ in files],
        {relative: executable for relative, _, executable in files},
    )
    if candidate.tree_sha256 != manifest_tree:
        raise PromotionError("redispatch_tree_mismatch")
    return candidate


def _lineage_participants(rows: list[dict[str, object]], node: str, name: str) -> set[str]:
    """Every node that reviewed or revised this lineage — excluded from arbitration."""
    out: set[str] = {node}
    for row in rows:
        if row.get("node") != node or row.get("name") != name:
            continue
        if row.get("kind") == "a2a-dispatch" and isinstance(row.get("reviewer_node"), str):
            out.add(str(row["reviewer_node"]))
        if row.get("kind") == "a2a-revise-dispatch" and isinstance(row.get("reviser_node"), str):
            out.add(str(row["reviser_node"]))
    return {item for item in out if item}


def _sweep_arbitration(
    config: Config, *, dry_run: bool, now: float | None = None
) -> list[dict[str, object]]:
    """#2435 S2: arbitrate or close every open intake PR the loop cannot settle."""
    mode = getattr(config, "arbitration_mode", "off")
    if mode == "off" or not getattr(config, "dispatch_enabled", False):
        return []
    preview = dry_run or mode == "dry-run"
    now = time.time() if now is None else now
    rows = _ledger_rows(config)
    try:
        open_prs = _open_intake_prs(config)
    except PromotionError as error:
        return [{"outcome": "arbitration-skipped", "code": error.code}]
    out: list[dict[str, object]] = []
    dispatched = 0
    for pr in sorted(open_prs, key=lambda item: float(item.get("created_at") or 0)):
        parts = _intake_branch_parts(str(pr.get("branch", "")))
        number, head = str(pr.get("number", "")), str(pr.get("head", ""))
        if parts is None or not number or not head:
            continue
        node, name = parts["node"], parts["name"]
        if any(
            row.get("kind") == _ARBITRATION_CLOSED_KIND and row.get("pr") == number and row.get("head_sha") == head
            for row in rows
        ):
            continue  # closed by arbitration and reopened by the owner: the owner decides this head
        trigger, arbitrated = _arbitration_state(rows, number, head, node, name, now=now)
        if trigger is None:
            continue
        if arbitrated:
            reason = f"post-arbitration-{trigger}"
            if preview:
                out.append({"outcome": "would-close-after-arbitration", "pr": number, "reason": reason})
                continue
            out.append(_arbitration_close(config, rows, pr=number, head=head, node=node, name=name,
                                          reason=reason))
            continue
        requested = [
            row for row in rows
            if row.get("kind") == _ARBITRATION_KIND and row.get("pr") == number and row.get("head_sha") == head
        ]
        first = _iso_epoch(requested[0].get("ts")) if requested else None
        if first is not None and now - first >= _ARBITRATION_GRACE_SEC:
            if preview:
                out.append({"outcome": "would-close-arbiter-unavailable", "pr": number, "trigger": trigger})
                continue
            out.append(_arbitration_close(config, rows, pr=number, head=head, node=node, name=name,
                                          reason="arbiter-unavailable",
                                          detail=f"no arbitration round could be dispatched for {trigger}"))
            continue
        if preview:
            out.append({"outcome": "would-arbitrate", "pr": number, "trigger": trigger})
            continue
        if dispatched >= _ARBITRATION_LIMIT:
            out.append({"outcome": "arbitration-deferred", "pr": number, "trigger": trigger})
            continue
        if not requested:
            record = {"ts": _utc_now(), "kind": _ARBITRATION_KIND, "pr": number, "head_sha": head,
                      "node": node, "name": name, "trigger": trigger}
            _append_ledger(config, record)
            rows.append(record)
        try:
            candidate = _candidate_from_open_pr(config, pr)
        except PromotionError as error:
            out.append({"outcome": "arbitration-skipped", "pr": number, "code": error.code})
            continue
        dispatched += 1
        result = _dispatch_intake_review(
            config, candidate, {"url": pr["url"], "branch": pr["branch"]},
            transport_id=_transport_id(candidate),
            arbitration={
                "trigger": trigger,
                "exclude": sorted(_lineage_participants(rows, node, name)),
                "appendix": _arbitration_appendix(rows, number, node, name, trigger),
            },
        )
        out.append({"outcome": "arbitration-dispatch", "pr": number, "trigger": trigger, "dispatch": result})
    return out


def _apply_arbitration_verdict(
    config: Config,
    rows: list[dict[str, object]],
    row: dict[str, object],
    head: str,
    dispatched: str,
    verdict: str,
    findings: list[dict[str, str]],
) -> dict[str, object]:
    """#2435 S2: apply a non-approve arbitration verdict (approve takes the
    normal promote path). reject closes; revise dispatches the lineage's one
    final round, and an undeliverable final round closes."""
    pr = _pr_number_from_url(str(row.get("pr_url", ""))) or ""
    node, name = str(row.get("node", "")), str(row.get("name", ""))
    reviewer = str(row.get("reviewer_node", "unknown"))
    if verdict == "revise":
        outcome = _dispatch_intake_revise(config, row, rows, findings, reviewer, dry_run=False, final=True)
        if outcome.get("outcome") == "revise-dispatched":
            try:
                _pr_comment(config, pr, _verdict_comment_body(
                    "revise", findings, reviewer, dispatched,
                    f"arbitration: one final revision round dispatched to `{outcome.get('reviser', '?')}` "
                    "— the next independent review decides; anything but approve closes this lineage (#2435)",
                ))
            except PromotionError:
                pass
            return {"outcome": "arbitration-revise-dispatched", "pr": pr, "revise": outcome}
        return _arbitration_close(
            config, rows, pr=pr, head=head, node=node, name=name, reason="arbiter-revise-undeliverable",
            detail=f"final revision round could not be dispatched (`{outcome.get('code', '?')}`)",
        )
    try:
        _pr_comment(config, pr, _verdict_comment_body(
            verdict, findings, reviewer, dispatched, "arbitration verdict — the intake PR is closed (#2435)",
        ))
    except PromotionError:
        pass
    return _arbitration_close(config, rows, pr=pr, head=head, node=node, name=name, reason="arbiter-reject")


_IDENTITY_HOLD_KIND = "a2a-identity-hold"
_IDENTITY_MAX_FINDINGS = 12
_IDENTITY_LIMIT = 4
_IDENTITY_GRACE_SEC = 48 * 3600


def _identity_generalize_enabled(config: Config) -> bool:
    """#2435 S4 rides the arbitration switch: on only at `true` with dispatch on.

    Holding a candidate out of a batch without being able to dispatch its
    generalization round would strand it, so both are required."""
    return getattr(config, "arbitration_mode", "off") == "true" and bool(
        getattr(config, "dispatch_enabled", False)
    )


def _identity_hold_keys(rows: list[dict[str, object]]) -> set[tuple[str, str]]:
    return {
        (str(row.get("pr")), str(row.get("tree_sha256")))
        for row in rows if row.get("kind") == _IDENTITY_HOLD_KIND
    }


def _identity_findings(hits: list[dict[str, object]]) -> list[dict[str, str]]:
    """Revise findings from identity hits: line, kind and the matched word only."""
    return [
        {
            "severity": "blocking",
            "area": "generalization",
            "note": (
                f"SKILL.md line {hit.get('line')}: fleet identity `{hit.get('match')}` "
                f"({hit.get('kind')}). Replace it with a generic role or product-neutral wording "
                "(for example 'the agent runtime' or 'a worker node'); policies/REVIEW.md requires "
                "node/provider facts removed before promotion. Change nothing else."
            ),
        }
        for hit in hits[:_IDENTITY_MAX_FINDINGS]
        if isinstance(hit, dict)
    ]


def _identity_round_state(
    rounds: list[dict[str, object]], pr: str, revise_results: dict[object, dict[str, object]]
) -> str | tuple[str, str]:
    """"dispatch", "wait", or the (reason, detail) of an identity close."""
    here = [row for row in rounds if str(row.get("pr")) == pr]
    if here:
        result = revise_results.get(here[-1].get("task_id"))
        if result is None:
            return "wait"  # the generalization round is still running
        status = str(result.get("status", ""))
        if status == "republished":
            return "wait"  # the fresh intake PR carries the lineage; this one is superseded
        return "identity-unresolved", f"generalization round ended `{status}`"
    if rounds:
        return "identity-unresolved", "fleet identity still present after the lineage's generalization round"
    return "dispatch"


def _owner_reopen_index(rows: list[dict[str, object]], pr: str) -> int | None:
    """#2476: index of the `a2a-intake-state` OPEN row that `collect` wrote
    after the PR's latest `a2a-arbitration-closed` row — the owner reopened
    it. None when the PR was never closed by arbitration, or has not been
    seen open again since (the close itself writes a CLOSED state row)."""
    closed_at: int | None = None
    for index, row in enumerate(rows):
        if row.get("kind") == _ARBITRATION_CLOSED_KIND and str(row.get("pr")) == pr:
            closed_at = index
    if closed_at is None:
        return None
    for index in range(len(rows) - 1, closed_at, -1):
        row = rows[index]
        if row.get("kind") == _INTAKE_STATE_KIND and str(row.get("pr")) == pr:
            return index if str(row.get("state", "")) == "OPEN" else None
    return None


def _sweep_identity_holds(
    config: Config, *, dry_run: bool, now: float | None = None
) -> list[dict[str, object]]:
    """#2435 S4: settle every approved candidate `_promote` held for fleet identity.

    One generalization revise round per lineage (`identity`), outside the round
    limit: a republished tree returns as a fresh intake PR (re-gated,
    re-reviewed and re-scanned at the next promote). The round ending any other
    way, a hit surviving the lineage's round, or no round dispatchable within
    the grace window closes the intake PR (`archived:identity-unresolved`).

    #2476: the close comment promises that an owner reopen returns the PR to
    the loop, so a reopen (`collect` records the PR OPEN again after the
    arbitration close) grants exactly one more generalization round: only
    rounds after the reopen row count, and the new round's outcome settles the
    hold again the same way. A PR closed by arbitration and not seen open
    since is left alone."""
    if not _identity_generalize_enabled(config):
        return []
    now = time.time() if now is None else now
    rows = _ledger_rows(config)
    states = _recorded_intake_states(rows)
    infra_failed = _infra_failed_task_ids(rows)
    holds: dict[str, dict[str, object]] = {}
    first_hold: dict[str, float] = {}
    for row in rows:
        if row.get("kind") == _IDENTITY_HOLD_KIND:
            pr = str(row.get("pr"))
            holds[pr] = row
            stamp = _iso_epoch(row.get("ts"))
            if stamp is not None and pr not in first_hold:
                first_hold[pr] = stamp
    revise_results = {row.get("task_id"): row for row in rows if row.get("kind") == "a2a-revise-result"}
    out: list[dict[str, object]] = []
    dispatched = 0
    for pr, hold in sorted(holds.items(), key=lambda item: int(item[0]) if item[0].isdigit() else 0):
        if str(states.get(pr, {}).get("state", "")) in _INTAKE_TERMINAL_STATES:
            continue
        reopened_at = _owner_reopen_index(rows, pr)
        if reopened_at is None and any(
            row.get("kind") == _ARBITRATION_CLOSED_KIND and str(row.get("pr")) == pr for row in rows
        ):
            continue  # closed by arbitration and not recorded open again: nothing to serve
        lineage_from = reopened_at + 1 if reopened_at is not None else 0  # #2476
        node, name = str(hold.get("node", "")), str(hold.get("name", ""))
        review = next(
            (row for row in reversed(rows)
             if row.get("kind") == "a2a-dispatch" and _pr_number_from_url(str(row.get("pr_url", ""))) == pr),
            None,
        )
        head = str(review.get("head_sha", "")) if review else ""
        rounds = [
            row for index, row in enumerate(rows)
            if index >= lineage_from  # #2476: rounds before an owner reopen are spent
            and row.get("kind") == "a2a-revise-dispatch" and row.get("identity")
            and row.get("node") == node and row.get("name") == name
            and row.get("task_id") not in infra_failed  # #2435 S1: retried, never a close reason
        ]
        state = _identity_round_state(rounds, pr, revise_results)
        if state == "wait":
            continue
        reason, detail = state if isinstance(state, tuple) else ("", "")
        if state == "dispatch":
            if dry_run:
                out.append({"outcome": "would-dispatch-identity-revise", "pr": pr})
                continue
            if dispatched >= _IDENTITY_LIMIT:
                out.append({"outcome": "identity-deferred", "pr": pr})
                continue
            dispatched += 1
            outcome = (
                _dispatch_intake_revise(
                    config, review, rows, _identity_findings(list(hold.get("hits") or [])),
                    "publisher-identity-scan", dry_run=False, identity=True, lineage_from=lineage_from,
                )
                if review is not None
                else {"outcome": "revise-skipped", "code": "identity_review_missing"}
            )
            if outcome.get("outcome") == "revise-dispatched":
                out.append({"outcome": "identity-revise-dispatched", "pr": pr, "revise": outcome})
                continue
            first = first_hold.get(pr)
            if outcome.get("code") != "revise_identity_already" and (
                first is None or now - first < _IDENTITY_GRACE_SEC
            ):
                out.append({"outcome": "identity-revise-skipped", "pr": pr, "code": outcome.get("code")})
                continue
            reason, detail = (
                "identity-undeliverable",
                f"generalization round could not be dispatched (`{outcome.get('code', '?')}`)",
            )
        if dry_run:
            out.append({"outcome": "would-close-identity", "pr": pr, "reason": reason})
            continue
        out.append(_arbitration_close(config, rows, pr=pr, head=head, node=node, name=name,
                                      reason=reason, detail=detail))
    return out


_REPLAY_PLAN_KIND = "a2a-replay-plan"
_REPLAY_SCRIPT_PREFIXES = ("scripts/", "tests/")


def _replay_eligibility(paths: list[str]) -> str:
    """#2463: `script-bearing` when the tree carries something a replay can
    check mechanically (`scripts/`, `tests/`, `*.test.sh`), else `narrative`."""
    for path in paths:
        if path.startswith(_REPLAY_SCRIPT_PREFIXES) or path.endswith(".test.sh"):
            return "script-bearing"
    return "narrative"


def _replay_eligibility_by_pr(rows: list[dict[str, object]]) -> dict[str, str]:
    """Latest recorded eligibility per intake PR: plan rows win over the
    publish row that first recorded it."""
    out: dict[str, str] = {}
    for row in rows:
        if row.get("kind") is None and row.get("url") and row.get("replay_eligibility"):
            pr = _pr_number_from_url(str(row.get("url", "")))
            if pr:
                out[pr] = str(row["replay_eligibility"])
    for row in rows:
        if row.get("kind") == _REPLAY_PLAN_KIND and row.get("pr") and row.get("eligibility"):
            out[str(row["pr"])] = str(row["eligibility"])
    return out


def _replay_body_lines(rows: list[dict[str, object]], staged: list[dict[str, object]], mode: str) -> list[str]:
    """Promote-PR body section for the replay gate (empty when off)."""
    if mode == "off":
        return []
    eligibility = _replay_eligibility_by_pr(rows)
    lines = ["", f"## 3. effect-validation gate — `{mode}` (#2463, slice 1: plans only)", ""]
    lines.append(
        "No candidate is held by this gate yet. Eligibility is what the replay "
        "worker (slice 2) could check for each tree: `script-bearing` = a bundled "
        "script/test exit code, `narrative` = an independent judge."
    )
    lines.append("")
    for row in staged:
        lines.append(f"- #{row['pr']} `{row['name']}`: `{eligibility.get(str(row['pr']), 'unknown')}`")
    return lines


def _sweep_replay_plans(config: Config, *, dry_run: bool) -> list[dict[str, object]]:
    """#2463 slice 1: record one `a2a-replay-plan` per approved, unpromoted
    candidate tree. Nothing is dispatched and promotion is unchanged; the rows
    are the inventory slice 2 will drain."""
    mode = str(getattr(config, "replay_gate_mode", "off"))
    if mode == "off":
        return []
    rows = _ledger_rows(config)
    try:
        promoted = _promoted_source_trees(config)
    except PromotionError as error:
        return [{"outcome": "replay-plan-skipped", "code": error.code}]
    planned = {
        (str(row.get("pr")), str(row.get("tree_sha256")))
        for row in rows if row.get("kind") == _REPLAY_PLAN_KIND
    }
    eligibility = _replay_eligibility_by_pr(rows)
    out: list[dict[str, object]] = []
    for item in _promotable(config, rows, promoted)[: config.collect_window]:
        key = (str(item["pr"]), str(item["tree_sha256"]))
        if key in planned:
            continue
        kind = eligibility.get(str(item["pr"]), "unknown")
        status = "planned" if kind == "script-bearing" else f"skipped-{kind}"
        if dry_run:
            out.append({"outcome": "would-plan-replay", "pr": item["pr"], "eligibility": kind})
            continue
        record: dict[str, object] = {
            "ts": _utc_now(), "kind": _REPLAY_PLAN_KIND, "pr": item["pr"],
            "tree_sha256": item["tree_sha256"], "node": item["node"], "name": item["name"],
            "eligibility": kind, "mode": mode, "status": status,
            **({"note": "replay_worker_not_deployed"} if mode == "true" else {}),
        }
        _append_ledger(config, record)
        rows.append(record)
        planned.add(key)
        out.append({"outcome": "replay-planned", "pr": item["pr"], "eligibility": kind, "status": status})
    return out


def _ci_red_close(
    config: Config,
    rows: list[dict[str, object]],
    *,
    pr: str,
    head: str,
    node: str,
    name: str,
    days: int,
    since: str,
) -> dict[str, object]:
    """Close one stale CI-red intake PR (#2656). Same shape as
    `_arbitration_close`: one terminal row + the CLOSED state row, nothing
    written when the close itself fails."""
    body = (
        f"이 intake PR은 CI `skills` 검사가 {days}일 넘게 실패한 상태라 리뷰를 배정하지 못했습니다. "
        "자동으로 종료합니다 (#2656).\n\n"
        f"- 첫 실패 기록: `{since}` · head `{head[:12]}`\n"
        f"- 계보: `{node}` / `{name}`\n"
        "- 검증 실패(예: `secret_possible-token`)는 자동으로 무시하거나 우회하지 않습니다. "
        "후보를 고치면 새 tree로 새 intake PR이 열립니다.\n"
        "- 이 종료는 삭제가 아닙니다. 오너가 PR을 다시 열면 같은 head를 다시 닫지 않습니다.\n"
    )
    try:
        _run(["gh", "pr", "close", pr, "--repo", config.repo, "--comment", body])
    except PromotionError as error:
        return {"outcome": "ci-red-close-failed", "pr": pr, "code": error.code}
    record = {"ts": _utc_now(), "kind": _CI_RED_CLOSED_KIND, "pr": pr, "head_sha": head, "node": node,
              "name": name, "reason": "ci-not-green-stale", "since": since, "lifecycle": "archived:ci-not-green"}
    _append_ledger(config, record)
    rows.append(record)
    state = {"ts": _utc_now(), "kind": _INTAKE_STATE_KIND, "pr": pr, "state": "CLOSED"}
    _append_ledger(config, state)
    rows.append(state)
    return {"outcome": "ci-red-closed", "pr": pr}


def _sweep_ci_red_intakes(
    config: Config, *, dry_run: bool, now: float | None = None
) -> list[dict[str, object]]:
    """Close open intake PRs whose head has been CI-red for `ci_red_close_days` (#2656).

    Before #2656 nothing owned such a PR: `_sweep_missing_dispatch` retried it
    forever (the head is never reviewed), arbitration skips never-reviewed
    heads, and no close sweep reached it. Age counts from the first skip row
    that saw the check *completed and failed* (`ci=failure`) — never from a
    pending timeout — and the check is re-read once more right before the
    close. A head that got a review round, or that this sweep already closed
    once (the owner may reopen it), is left alone. `ci_red_close_days=0`
    turns the sweep off.
    """
    days = int(getattr(config, "ci_red_close_days", 0) or 0)
    if not getattr(config, "dispatch_enabled", False) or days <= 0:
        return []
    rows = _ledger_rows(config)
    first_red: dict[tuple[str, str], tuple[float, str]] = {}
    reviewed: set[str] = set()
    closed: set[tuple[str, str]] = set()
    for row in rows:
        kind = row.get("kind")
        if kind == "a2a-dispatch" and isinstance(row.get("head_sha"), str):
            reviewed.add(str(row["head_sha"]))
        elif kind == _CI_RED_CLOSED_KIND:
            closed.add((str(row.get("pr") or ""), str(row.get("head_sha") or "")))
        key = _ci_skip_key(row)
        if key is None or key[2] != "failure":
            continue
        at = _iso_epoch(row.get("ts"))
        if at is None:
            continue
        seen = first_red.get(key[:2])
        if seen is None or at < seen[0]:
            first_red[key[:2]] = (at, str(row.get("ts")))
    if not first_red:
        return []
    try:
        open_prs = _open_intake_prs(config)
    except PromotionError as error:
        return [{"outcome": "ci-red-skipped", "code": error.code}]
    current = time.time() if now is None else now
    out: list[dict[str, object]] = []
    for pr in open_prs:
        number, head = str(pr.get("number") or ""), str(pr.get("head") or "")
        red = first_red.get((number, head))
        if red is None or head in reviewed or (number, head) in closed:
            continue
        if current - red[0] < days * 86400:
            continue
        parts = _intake_branch_parts(str(pr.get("branch") or "")) or {}
        item: dict[str, object] = {"pr": number, "head": head, "since": red[1]}
        state = _skills_check_state(config, head)
        if state != "failure":
            out.append({**item, "outcome": "ci-red-recheck", "ci": state})
            continue
        if dry_run:
            out.append({**item, "outcome": "would-close-ci-red"})
            continue
        out.append(_ci_red_close(
            config, rows, pr=number, head=head, node=parts.get("node", ""), name=parts.get("name", ""),
            days=days, since=red[1],
        ))
    return out


_DISPATCH_OFF_NOTICE_KIND = "dispatch-off-notice"


def _notify_dispatch_off(config: Config, *, dry_run: bool, now: float | None = None) -> str | None:
    """#3149: one owner notice per set of owed intake PRs while the review
    dispatch is off on the publisher. With `skill-promotion.dispatch` gone the
    redispatch sweep returned early and nothing else ever looked: two intake
    PRs waited 36 hours with doctor naming a weeks-old, unrelated skip code.
    Returns the notified PR set (comma-joined numbers) or None."""
    if dry_run or not getattr(config, "publisher_enabled", False):
        return None
    try:
        rows = _ledger_rows(config)
        open_prs = _open_intake_prs(config)
    except PromotionError:
        return None
    current = time.time() if now is None else now
    owed = _missing_dispatch_prs(rows, open_prs, now=current, limit=100)
    numbers = sorted({str(pr.get("number")) for pr in owed}, key=lambda value: (len(value), value))
    if not numbers:
        return None
    key = ",".join(numbers)
    if any(row.get("kind") == _DISPATCH_OFF_NOTICE_KIND and row.get("prs") == key for row in rows):
        return None
    try:
        _append_ledger(config, {"ts": _utc_now(), "kind": _DISPATCH_OFF_NOTICE_KIND, "prs": key})
    except PromotionError:
        return None
    text = (
        f"🔕 스킬 승격 리뷰 배정이 꺼져 있어 접수 PR {len(numbers)}건이 리뷰를 받지 못하고 있습니다: "
        + ", ".join(f"#{number}" for number in numbers)
        + " — 켜기: ~/.claude/state/skill-promotion.dispatch(`true`, 0600) 또는 "
        "CCC_SKILL_PROMOTION_DISPATCH=1. 켜면 다음 수집이 밀린 PR에 리뷰를 다시 배정합니다."
    )
    _push_notify(config, event="SkillIntakeDispatchOff", text=text, dedup=f"SkillIntakeDispatchOff:{key}"[:120])
    return key


def _sweep_missing_dispatch(
    config: Config, *, dry_run: bool, now: float | None = None
) -> list[dict[str, object]]:
    """Retry the A2A review dispatch for open intake PRs that never got one.

    The publish path dispatches exactly once, at PR-open time; a skip there
    (secret drift, broker down, CI not yet green, no reviewer online) used to
    be final. This sweep runs in `_collect_drain` — so both the nightly
    collect and the results-only cycle retry — rebuilds the candidate from
    the PR head through the same envelope gates a revision uses, binds it to
    the intake manifest tree, and hands it to the normal dispatch (which is
    idempotent per transport_id + head).
    """
    if not getattr(config, "dispatch_enabled", False):
        _notify_dispatch_off(config, dry_run=dry_run, now=now)
        return []
    rows = _ledger_rows(config)
    try:
        open_prs = _open_intake_prs(config)
    except PromotionError as error:
        return [{"outcome": "redispatch-skipped", "code": error.code}]
    out: list[dict[str, object]] = []
    for pr in _missing_dispatch_prs(rows, open_prs, now=time.time() if now is None else now):
        parts = _intake_branch_parts(str(pr["branch"])) or {}
        row: dict[str, object] = {"pr": pr["number"], "branch": pr["branch"], "head": pr["head"]}
        if dry_run:
            out.append({**row, "outcome": "would-redispatch"})
            continue
        try:
            candidate_id = f"{parts['name']}-{parts['suffix']}"
            manifest_tree = _pr_manifest_tree(
                config, node=parts["node"], provider=parts["provider"], candidate_id=candidate_id, head=str(pr["head"])
            )
            files = _pr_skill_files(
                config, node=parts["node"], provider=parts["provider"], candidate_id=candidate_id, head=str(pr["head"])
            )
            candidate = _candidate_from_revised_files(
                parts["node"], parts["provider"], parts["name"],
                [(relative, content) for relative, content, _ in files],
                {relative: executable for relative, _, executable in files},
            )
        except PromotionError as error:
            out.append({**row, "outcome": "redispatch-skipped", "code": error.code})
            continue
        if candidate.tree_sha256 != manifest_tree:
            out.append({**row, "outcome": "redispatch-skipped", "code": "redispatch_tree_mismatch"})
            continue
        result = _dispatch_intake_review(
            config, candidate, {"url": pr["url"], "branch": pr["branch"]}, transport_id=_transport_id(candidate)
        )
        out.append({**row, "outcome": "redispatch", "dispatch": result})
    return out


def _collect_drain(config: Config, *, dry_run: bool) -> dict[str, object]:
    """CI-red close / redispatch / intake-state / autoclose / supersede / arbitration / auto-promote / auto-merge."""
    # #2656: close stale CI-red intakes first so the redispatch sweep does not
    # spend a slot on a PR this cycle is about to close.
    ci_red_closed = _sweep_ci_red_intakes(config, dry_run=dry_run)
    redispatched = _sweep_missing_dispatch(config, dry_run=dry_run)
    intake_states = _sweep_intake_states(config, dry_run=dry_run)
    promoted_intakes = _sweep_promoted_intakes(config, dry_run=dry_run)
    superseded_intakes = _sweep_superseded_intakes(config, dry_run=dry_run)
    arbitration = _sweep_arbitration(config, dry_run=dry_run)
    identity_holds = _sweep_identity_holds(config, dry_run=dry_run)
    replay_plans = _sweep_replay_plans(config, dry_run=dry_run)
    auto_promote: dict[str, object] | None = None
    if getattr(config, "auto_promote_enabled", False):
        auto_promote = _promote(config, dry_run=dry_run, limit=8)
    return {
        "ci_red_closed": ci_red_closed,
        "redispatched": redispatched,
        "intake_states": intake_states,
        "promoted_intakes": promoted_intakes,
        "superseded_intakes": superseded_intakes,
        "arbitration": arbitration,
        "identity_holds": identity_holds,
        "replay_plans": replay_plans,
        "auto_promote": auto_promote,
        "promote_merges": _sweep_promote_merge(config, dry_run=dry_run),
    }


# #2232: upper bound for `--lock-wait`. A nightly collect can legitimately hold
# the lock for DISPATCH_CI_WAIT_SEC; waiting longer than a few minutes behind
# it would only stack sweeps, so contention past this is reported instead.
_LOCK_WAIT_MAX_SEC = 600
_LOCK_WAIT_HELP = (
    "wait up to SEC seconds for promotion.lock (0 = single try, default); "
    "if still held, report ok=false code=lock_timeout"
)


def _lock_wait_seconds(value: str) -> int:
    try:
        seconds = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer") from None
    if not 0 <= seconds <= _LOCK_WAIT_MAX_SEC:
        raise argparse.ArgumentTypeError(f"must be between 0 and {_LOCK_WAIT_MAX_SEC}")
    return seconds


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("status")
    run_parser = subparsers.add_parser("run")
    run_parser.add_argument("--dry-run", action="store_true")
    run_parser.add_argument("--lock-wait", type=_lock_wait_seconds, default=0,
                            metavar="SEC", help=_LOCK_WAIT_HELP)
    export_parser = subparsers.add_parser("export")
    # The collect asks each remote for min(share, max_prs) envelopes, so the
    # accepted range must track the max_prs ceiling: a narrower range made every
    # remote export exit 2 (collect error command_failed) once max_prs > 3.
    export_parser.add_argument(
        "--limit", type=int, default=3, choices=range(1, _MAX_PRS_PER_RUN_CEILING + 1)
    )
    ack_parser = subparsers.add_parser("ack")
    ack_parser.add_argument("transport_id")
    collect_parser = subparsers.add_parser("collect")
    collect_parser.add_argument("--dry-run", action="store_true")
    collect_parser.add_argument("--results-only", action="store_true",
                                help="consume reviews/revisions and promote without new outbox intake")
    collect_parser.add_argument("--lock-wait", type=_lock_wait_seconds, default=0,
                                metavar="SEC", help=_LOCK_WAIT_HELP)
    promote_parser = subparsers.add_parser(
        "promote",
        help=(
            "stage approved-but-unpromoted candidates as one DRAFT approved/* PR "
            "(never merges, never marks ready; audience defaults to shared)"
        ),
    )
    promote_parser.add_argument("--dry-run", action="store_true")
    # Operator-invoked, not cron: one draft PR per run, and a batch nobody can
    # review in one sitting is worse than two batches.
    promote_parser.add_argument("--limit", type=int, default=8, choices=range(1, 33))
    backfill_parser = subparsers.add_parser(
        "backfill-republished",
        help=(
            "record the kind-less publish row for republished (auto-revised) intake "
            "PRs the ledger never recorded (one-off after the fix; idempotent)"
        ),
    )
    backfill_parser.add_argument("--dry-run", action="store_true")
    drop_parser = subparsers.add_parser(
        "drop-report",
        help=(
            "summarize drop_recommendation records for the human sweep "
            "(read-only; --ack only records local bookkeeping)"
        ),
    )
    drop_parser.add_argument(
        "--ack",
        action="append",
        default=[],
        metavar="TASK_ID",
        help="mark a recommendation as processed by a human (repeatable)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        config = _config()
        if args.command == "status":
            result = _status(config)
        elif args.command == "run":
            result = _execute(config, dry_run=args.dry_run, lock_wait=args.lock_wait or None)
        elif args.command == "export":
            result = _export_result(config, limit=args.limit)
        elif args.command == "ack":
            result = _ack_result(config, args.transport_id)
        elif args.command == "drop-report":
            result = _drop_report(config, acks=args.ack)
        elif args.command == "promote":
            result = _promote(config, dry_run=args.dry_run, limit=args.limit)
        elif args.command == "backfill-republished":
            result = _backfill_republished(config, dry_run=args.dry_run)
        else:
            result = _collect(
                config,
                dry_run=args.dry_run,
                results_only=args.results_only,
                lock_wait=args.lock_wait or None,
            )
    except PromotionError as error:
        result = {"ok": False, "code": error.code}
    except (OSError, TypeError, ValueError, RecursionError):
        result = {"ok": False, "code": "internal_error"}
    print(_json_line(result))
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
