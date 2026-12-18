#!/usr/bin/env bash
# Bootstrap a new "Claude Code node" (클코 노드) from this template.
# Installs the SessionStart memory + tool-cheatsheet hooks, the PreCompact/PostCompact
# working-state checkpoint hook, and sanitized settings into ~/.claude,
# and lays down per-node templates you then fill in. NEVER writes secrets.
#
# Usage:
#   ./setup.sh                 # standalone: install full settings (portable hooks included)
#   ./setup.sh --with-plugin   # plugin mode: lean settings; the ccc-node PLUGIN owns the
#                              #   portable hooks (audit/redact/notify) — avoids the
#                              #   double-firing you'd get if both settings.json and the
#                              #   plugin registered them. Node-local hooks stay in settings.
#   ./setup.sh --dry-run       # show what would happen, change nothing (combine with above)
#   ./setup.sh --no-backup     # skip the durable operator backup (failure rollback remains enabled)
#   ./setup.sh --refresh-guidance [--dry-run]
#                              # ONLY refresh retired-memory guidance in the node-owned
#                              #   ~/.claude/CLAUDE.md and MEMORY.md files (#2238), then exit:
#                              #   back up each file (*.bak-refresh-guidance-<UTC>), replace the
#                              #   marker-delimited Memory Stack block (or a marker-less span that
#                              #   is a known old template version) and the old memory-stack line,
#                              #   and keep the marked Web reading block (#2892 A) and Wiki
#                              #   recording block (owner rule 2026-12-14) current — each
#                              #   inserted when missing, unless a hand-written one exists.
#                              #   Also replaces the web routing lines of the node-owned
#                              #   ~/.claude/hooks/tools-cheatsheet.md with the template's
#                              #   pointer line when all are known versions (#3205).
#                              #   Customized spans/lines are refused and left untouched.
#                              #   Combine with --dry-run to preview; no other flag applies.
#
# Node-identity seeding (optional): when these are given, freshly-seeded CLAUDE.md / MEMORY.md /
# USER.md have their <PLACEHOLDER> tokens substituted automatically (existing files are never
# touched). Anything you omit is left as <PLACEHOLDER> for you to fill in by hand.
#   --node <name>            e.g. soonwook      -> <NODE_NAME>
#   --display <name>         e.g. 순욱           -> <NODE_DISPLAY_NAME>
#   --slot <slot>            e.g. VPS6          -> <PHYSICAL_SLOT>
#   --fleet-role <role>      e.g. "Team2 worker" -> <FLEET_ROLE>
#   --lang <language>        e.g. Korean        -> <LANGUAGE>
#   --user-name <name>                          -> <USER_NAME>
#   --user-gh <handle>                          -> <USER_GH>
#   --user-tz <tz>           e.g. Asia/Seoul    -> <USER_TZ>
#   --user-context <text>                       -> <USER_CONTEXT>
set -euo pipefail

# Non-login execution contexts may leave HOME unset (systemd exports HOME only
# when User= is explicit, so transient units and timers running root get none).
# ccc-self-update runs this script headless, and `set -u` would abort at the
# first $HOME default below — seen live on gwakga 2026-08-02
# ("setup.sh: line 87: HOME: unbound variable" → fail-closed rollback).
# Derive the invoking user's home instead of dying.
if [ -z "${HOME:-}" ]; then
  HOME="$(getent passwd "$(id -u)" 2>/dev/null | cut -d: -f6 || true)"
  # Last resort mirrors ccc-self-update's own `${HOME:-/root}` convention.
  [ -n "$HOME" ] || HOME=/root
  export HOME
fi

DRY=0; WITH_PLUGIN=0; BACKUP=1; REFRESH_GUIDANCE=0
OPT_NODE=""; OPT_DISPLAY=""; OPT_SLOT=""; OPT_FLEET_ROLE=""; OPT_LANG=""
OPT_USER_NAME=""; OPT_USER_GH=""; OPT_USER_TZ=""; OPT_USER_CONTEXT=""
need_val() { [ -n "${2:-}" ] || { echo "Flag $1 requires a value" >&2; exit 2; }; }
note() { printf '  - %s\n' "$*"; }
# Deterministic CI seam gate shared by the uid/owner/sysbin seams below: a seam
# is honoured only when the install target resolves beneath the caller's
# existing writable temp root. Resolve readlink only from exact system paths
# because distro layouts may place coreutils in /bin or /usr/bin; never trust
# PATH for this security boundary. A production install target (e.g.
# /root/.claude) never resolves under TMPDIR, so no seam can activate outside
# tests. The fixed candidate may be a symlink: Ubuntu 26.04's uutils coreutils
# ships /usr/bin/readlink -> ../lib/cargo/bin/coreutils/readlink, and only
# root can place an entry in /usr/bin or /bin (#2734).
_ccc_setup_test_seam_ok() {
  local readlink_bin="" candidate test_root="" test_target=""
  [ -n "${CCC_CLAUDE_DIR:-}" ] || return 1
  for candidate in /usr/bin/readlink /bin/readlink; do
    if [ -f "$candidate" ] && [ -x "$candidate" ]; then
      readlink_bin="$candidate"
      break
    fi
  done
  [ -n "$readlink_bin" ] || return 1
  test_root="$("$readlink_bin" -m -- "${TMPDIR:-/tmp}" 2>/dev/null || true)"
  test_target="$("$readlink_bin" -m -- "$CCC_CLAUDE_DIR" 2>/dev/null || true)"
  { [ -n "$test_root" ] && [ -d "$test_root" ] && [ -w "$test_root" ]; } || return 1
  case "$test_target" in "$test_root"/*) return 0 ;; esac
  return 1
}
# Exact system dirs only — never PATH — for the coreutils the uid/owner guards
# need (#1480). Termux has no /usr, so the hardcoded /usr/bin/stat and
# /usr/bin/id resolved to nothing there and the owner guard silently passed on
# an empty owner/euid; Termux ships them under $PREFIX/bin instead.
_ccc_sysbin() { # <name> — prints the first candidate path; rc 1 when none resolves
  local dir candidate
  local -a dirs=(/usr/bin /bin)
  [ -n "${PREFIX:-}" ] && dirs+=("$PREFIX/bin")
  if [ -n "${CCC_SETUP_TEST_SYSBIN_DIRS+x}" ] && _ccc_setup_test_seam_ok; then
    read -r -a dirs <<<"$CCC_SETUP_TEST_SYSBIN_DIRS"
  fi
  for dir in ${dirs[@]+"${dirs[@]}"}; do
    candidate="$dir/$1"
    if [ -f "$candidate" ] && [ -x "$candidate" ]; then
      printf '%s' "$candidate"
      return 0
    fi
  done
  return 1
}
_ccc_is_root() {
  local uid=""
  # Deterministic CI seam for the root-aware bypassPermissions neutralization,
  # behind the same gate as every other setup seam (_ccc_setup_test_seam_ok):
  # the install target must resolve beneath the caller's existing writable temp
  # root, so the seam cannot activate outside tests.
  if [ -n "${CCC_SETUP_TEST_EUID:-}" ] && _ccc_setup_test_seam_ok; then
    uid="$CCC_SETUP_TEST_EUID"
  fi
  if [ -z "$uid" ]; then
    local id_bin=""
    id_bin="$(_ccc_sysbin id || true)"
    if [ -n "$id_bin" ]; then uid="$("$id_bin" -u 2>/dev/null || echo invalid)"; else uid=invalid; fi
  fi
  case "$uid" in
    ''|*[!0-9]*) return 1 ;;
  esac
  [ "$uid" -eq 0 ]
}
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --with-plugin) WITH_PLUGIN=1 ;;
    --no-backup) BACKUP=0 ;;
    --refresh-guidance) REFRESH_GUIDANCE=1 ;;
    --node)         need_val "$1" "${2:-}"; OPT_NODE="$2"; shift ;;
    --display)      need_val "$1" "${2:-}"; OPT_DISPLAY="$2"; shift ;;
    --slot)         need_val "$1" "${2:-}"; OPT_SLOT="$2"; shift ;;
    --fleet-role)   need_val "$1" "${2:-}"; OPT_FLEET_ROLE="$2"; shift ;;
    --lang)         need_val "$1" "${2:-}"; OPT_LANG="$2"; shift ;;
    --user-name)    need_val "$1" "${2:-}"; OPT_USER_NAME="$2"; shift ;;
    --user-gh)      need_val "$1" "${2:-}"; OPT_USER_GH="$2"; shift ;;
    --user-tz)      need_val "$1" "${2:-}"; OPT_USER_TZ="$2"; shift ;;
    --user-context) need_val "$1" "${2:-}"; OPT_USER_CONTEXT="$2"; shift ;;
    -h|--help)
      # Print the header comment block rather than a second copy of the usage:
      # a duplicated help text drifts from the flags it documents.
      sed -n '2,/^set -euo pipefail$/p' "$0" | sed '$d; s/^# \{0,1\}//'
      exit 0 ;;
    *) echo "Unknown flag: $1" >&2; echo "Try './setup.sh --help'." >&2; exit 2 ;;
  esac
  shift
done
SRC="$(cd "$(dirname "$0")" && pwd)"
# Path overrides are explicit so non-root nodes can dry-run/install without
# inheriting root-only assumptions. Defaults preserve the existing root VPS
# layout when HOME=/root.
CLAUDE_DIR="${CCC_CLAUDE_DIR:-$HOME/.claude}"
# Checkout owner guard (#1426): on a dual-domain host (gongmyoung — root ssh,
# runtime user owns /opt/ccc-node) running setup.sh as root deploys the harness
# into root's home and leaves the checkout partly root-owned, while the runtime
# user's harness silently stays stale. Abort before touching anything unless the
# operator states the checkout is deliberately shared
# (CCC_SETUP_ALLOW_OWNER_MISMATCH=1). The test seam mirrors _ccc_is_root: it is
# honoured only when the install target resolves under the writable temp root.
#
# The opt-out covers the harness install into the RUNNING account's home only
# (#2323). Two later steps act on state that belongs to the checkout owner, not
# to the running account: the bridge systemd main-unit reconcile (another
# account's bridge) and the managed-checkout guard install into the shared
# checkout's .git/hooks (root-owned files in a user-owned repo — the #1426
# regression path). When the opt-out is what let a mismatched run through,
# OWNER_MISMATCH_OPTOUT=1 makes both steps skip with a note.
# CCC_SETUP_ALLOW_OWNER_MISMATCH_SHARED_SIDE_EFFECTS=1 forces them anyway.
OWNER_MISMATCH_OPTOUT=0
OWNER_MISMATCH_DESC=""
_ccc_checkout_owner_guard() {
  local owner="" euid="" stat_bin="" id_bin=""
  [ -e "$SRC/.git" ] || return 0  # a worktree checkout has a .git FILE
  if [ -n "${CCC_SETUP_TEST_REPO_OWNER_UID:-}" ] && _ccc_setup_test_seam_ok; then
    owner="$CCC_SETUP_TEST_REPO_OWNER_UID"
  fi
  stat_bin="$(_ccc_sysbin stat || true)"
  id_bin="$(_ccc_sysbin id || true)"
  # Say so instead of passing on empty values (#1480): a silent pass is what
  # hid the missing /usr on Termux.
  if { [ -z "$owner" ] && [ -z "$stat_bin" ]; } || [ -z "$id_bin" ]; then
    # With the opt-out set the run proceeds either way, so stay quiet as before.
    [ "${CCC_SETUP_ALLOW_OWNER_MISMATCH:-0}" = "1" ] \
      || note "owner guard skipped: stat/id not found under /usr/bin, /bin${PREFIX:+, $PREFIX/bin} (#1480)"
    return 0
  fi
  [ -n "$owner" ] || owner="$("$stat_bin" -c %u "$SRC/.git" 2>/dev/null || true)"
  euid="$("$id_bin" -u 2>/dev/null || true)"
  case "$owner$euid" in ''|*[!0-9]*) return 0 ;; esac
  [ "$owner" != "$euid" ] || return 0
  if [ "${CCC_SETUP_ALLOW_OWNER_MISMATCH:-0}" = "1" ]; then
    OWNER_MISMATCH_OPTOUT=1
    OWNER_MISMATCH_DESC="checkout owned by uid $owner, running as uid $euid"
    note "owner mismatch allowed by CCC_SETUP_ALLOW_OWNER_MISMATCH=1 ($OWNER_MISMATCH_DESC) — owner-side steps (bridge unit reconcile, .git/hooks guard) are skipped unless CCC_SETUP_ALLOW_OWNER_MISMATCH_SHARED_SIDE_EFFECTS=1 (#2323)"
    return 0
  fi
  echo "ERROR: checkout $SRC is owned by uid $owner but setup.sh is running as uid $euid." >&2
  echo "       Run it as the checkout owner (e.g. sudo -u <owner> ... with the user bus env), or set CCC_SETUP_ALLOW_OWNER_MISMATCH=1 for a deliberately shared checkout (#1426)." >&2
  return 1
}
_ccc_checkout_owner_guard || exit 2
# rc 0 when an owner-side step must be skipped for this run (#2323).
_ccc_skip_owner_side_effects() {
  [ "$OWNER_MISMATCH_OPTOUT" = 1 ] \
    && [ "${CCC_SETUP_ALLOW_OWNER_MISMATCH_SHARED_SIDE_EFFECTS:-0}" != "1" ]
}
MEM_DIR="$CLAUDE_DIR/memories"          # node-owned memory (Hermes-independent)
HERMES_ROOT="${CCC_HERMES_DIR:-$HOME/.hermes}"
CODEX_DIR="${CODEX_HOME:-$HOME/.codex}"
WIKI_AGENT_BIN="${CCC_WIKI_AGENT_BIN:-$HOME/.wiki-agent/bin/wiki-agent}"
BRIDGE_DEFAULT_PATH="${CCC_BRIDGE_DEFAULT_PATH:-$HOME}"
HARNESS_PATHS_LIB="$SRC/scripts/lib/harness-paths.sh"
if [ ! -r "$HARNESS_PATHS_LIB" ]; then
  echo "ERROR: shared harness path library is missing: $HARNESS_PATHS_LIB" >&2
  exit 2
fi
# shellcheck source=/dev/null
. "$HARNESS_PATHS_LIB"

ccc_validate_setup_roots "$CLAUDE_DIR" "$HERMES_ROOT" || exit 2

# --refresh-guidance (#2238): seed() never overwrites node-owned CLAUDE.md /
# MEMORY.md, so a template fix (e.g. the Honcho retirement) never reaches an
# already-seeded node. This standalone mode refreshes only the managed Memory
# Stack guidance, the Web reading block (#2892 A), the Wiki recording block
# (owner rule 2026-12-14) and the web routing lines of the seeded tools cheatsheet
# (#3205) — detection is shared with ccc-doctor's stale-memory-guidance and
# tools-cheatsheet rows via scripts/ccc_memory_guidance.py — and exits before any
# install step.
if [ "$REFRESH_GUIDANCE" = 1 ]; then
  if [ "$WITH_PLUGIN" = 1 ] || [ "$BACKUP" != 1 ] || [ -n "$OPT_NODE$OPT_DISPLAY$OPT_SLOT$OPT_FLEET_ROLE$OPT_LANG$OPT_USER_NAME$OPT_USER_GH$OPT_USER_TZ$OPT_USER_CONTEXT" ]; then
    echo "--refresh-guidance runs alone (only --dry-run combines with it); it always backs up what it rewrites." >&2
    exit 2
  fi
  refresh_args=(--repo "$SRC" --claude-dir "$CLAUDE_DIR" --hermes-dir "$HERMES_ROOT")
  [ "$DRY" = 1 ] && refresh_args+=(--dry-run)
  exec python3 "$SRC/scripts/ccc_memory_guidance.py" "${refresh_args[@]}"
fi

# The canonical-path rewrite embeds $SRC verbatim into installed slash-command
# shell text (allowed-tools patterns and !`...` inline commands), where quoting
# is not uniformly available. Refuse checkout paths that cannot be embedded
# safely instead of installing broken, unquoted command paths.
case "$SRC" in
  *[!A-Za-z0-9/._-]*)
    echo "ERROR: checkout path contains characters unsafe for installed slash commands: $SRC" >&2
    echo "       move the checkout to a path matching [A-Za-z0-9/._-] (canonical: /opt/ccc-node)" >&2
    exit 2 ;;
esac

render_command() {
  printf '[dry-run]'
  printf ' %q' "$@"
  printf '\n'
}
run() {
  if [ "$DRY" = 1 ]; then
    render_command "$@"
  else
    "$@"
  fi
}
# note() is defined near the top (the checkout owner guard reports through it).

# Atomic single-file install (#1042). A plain `cp` truncates and rewrites the
# DESTINATION INODE in place; bash reads scripts incrementally, so a process
# currently executing that file keeps reading the new bytes at a stale offset
# and dies mid-run with a spurious syntax error. Proven live 2026-08-07 04:45
# KST: the cron-run installed ccc-self-update.sh invoked setup.sh, which
# overwrote the hook mid-execution — 9/12 fleet nodes crashed after the repo
# update but BEFORE service restart / audit record / owner notify (silent
# half-apply). Stage into a hidden temp in the destination directory, then
# rename(2) over the target: the running reader keeps its old inode for the
# rest of its life while new opens see the new file. Mode: an existing
# destination keeps its mode (matches cp-over-existing, so a reinstalled hook
# is never momentarily non-executable before the later chmod pass); a fresh
# install takes the repo source's mode (matches cp-to-new).
atomic_install() { # <src> <dest>
  local src="$1" dest="$2" tmp mode
  if [ -e "$dest" ]; then mode="$(stat -c '%a' "$dest")"; else mode="$(stat -c '%a' "$src")"; fi
  tmp="$(mktemp "${dest%/*}/.${dest##*/}.XXXXXX")" \
    || { echo "ERROR: mktemp failed for $dest" >&2; return 1; }
  if cp "$src" "$tmp" && chmod "$mode" "$tmp" && mv -f "$tmp" "$dest"; then
    return 0
  fi
  rm -f "$tmp"
  echo "ERROR: atomic install failed: $src -> $dest" >&2
  return 1
}

# Termux (#1950, #3033): Android has no /usr/bin/env. termux-exec rewrites a
# `#!/usr/bin/env bash` shebang only in processes that carry its LD_PRELOAD;
# git exec()s hooks directly and a glibc-runner Claude Code drops LD_PRELOAD,
# so a verbatim copy fails ("cannot exec" / "bad interpreter", exit 126). For
# the managed-checkout guard that made every git switch exit 1 (#1950); for
# directly executed hook scripts (phone-adb.sh, phone-browser-mcp.sh) it broke
# the documented `~/.claude/hooks/phone-adb.sh …` call (#3033). On Termux the
# installed copy gets an absolute `#!$PREFIX/bin/bash` first line; the tracked
# source and the rest of the file are unchanged, so in-place re-installs and
# non-Termux nodes are as before.
IS_TERMUX=0
[ -n "${TERMUX_VERSION:-}" ] && IS_TERMUX=1
case "${PREFIX:-}" in */com.termux/*) IS_TERMUX=1 ;; esac

install_termux_exec() { # <src> <dest>
  local src="$1" dest="$2" tmp first bash_path
  IFS= read -r first < "$src" || first=""
  if [ "$IS_TERMUX" != 1 ] || [ "$first" != "#!/usr/bin/env bash" ]; then
    atomic_install "$src" "$dest"
    return
  fi
  # TERMUX_VERSION alone (no PREFIX) must not resolve to /bin/bash or trip set -u.
  bash_path="${PREFIX:+$PREFIX/bin/bash}"
  if [ -z "$bash_path" ] || [ ! -x "$bash_path" ]; then
    note "WARNING: ${dest##*/}: Termux detected but \$PREFIX/bin/bash is not executable — installing verbatim; a /usr/bin/env shebang cannot be exec'd here (#1950, #3033)"
    atomic_install "$src" "$dest"
    return
  fi
  tmp="$(mktemp "${dest%/*}/.${dest##*/}.XXXXXX")" \
    || { echo "ERROR: mktemp failed for $dest" >&2; return 1; }
  if { printf '#!%s\n' "$bash_path" && tail -n +2 "$src"; } > "$tmp" \
    && chmod 755 "$tmp" && mv -f "$tmp" "$dest"; then
    return 0
  fi
  rm -f "$tmp"
  echo "ERROR: atomic install failed: $src -> $dest" >&2
  return 1
}

# setup is transactional even with --no-backup. The operator backup is a
# durable restore point; this private snapshot exists only long enough to undo
# a failed install. Exact managed paths are archived so credentials, projects,
# transcripts, state, and other node-local data never enter the snapshot. The
# one exception under state/ is the three install manifests
# (CCC_MANAGED_STATE_FILES, #2742): they describe the archived trees, so they
# roll back with them.
ccc_validate_managed_artifacts "ERROR:" "$CLAUDE_DIR" "$HERMES_ROOT" "${CCC_MANAGED_PATHS[@]}" || exit 2
SETUP_TXN_DIR=""
SETUP_TXN_ACTIVE=0

snapshot_paths() { # <root> <archive> <path>...
  local root="$1" archive="$2"; shift 2
  local existing=() item
  for item in "$@"; do
    { [ -e "$root/$item" ] || [ -L "$root/$item" ]; } && existing+=("$item")
  done
  if [ "${#existing[@]}" -gt 0 ]; then
    tar -czf "$archive" -C "$root" "${existing[@]}"
  else
    tar -czf "$archive" --files-from /dev/null
  fi
}

# Where the private rollback snapshot lives. Normally the parent of
# CLAUDE_DIR: outside the tree being replaced, on the same filesystem, private
# to the installing account. That breaks on a node whose home is deliberately
# not writable by the account that owns the harness — gongmyoung's home has
# been `root:gongmyoung 0750` since the 2026-09-09 root transition, because the
# memory ancestor-directory check requires a non-group-writable ancestor.
# setup.sh could then not run there at all: as the harness owner it cannot
# create the snapshot dir, and as root it is refused by the checkout-ownership
# guard. Relaxing the home mode is not an option — it would break the check the
# mode exists for. Fall back to CLAUDE_DIR, which is writable by definition
# because we are about to install into it. Rollback only removes
# CCC_MANAGED_PATHS entries, so a dot-prefixed snapshot dir there survives the
# restore it is driving.
#
# Decided by attempting the create, not by testing the mode: `[ -w ]` is true
# for root on a 0555 directory and on filesystems that only refuse the write at
# write time, so a permission test would both miss real failures and mislead
# whoever reads it.
setup_txn_mkdir() { # <parent> -> prints the created dir, or fails
  local parent="$1"
  [ -n "$parent" ] || return 1
  # Test seam: a colon-separated list of parents that must pretend to reject
  # the create. The suite runs as root, for whom every directory is writable,
  # so a mode-based fixture would exercise nothing.
  local skip
  if [ -n "${CCC_SETUP_TEST_TXN_PARENT_FAIL:-}" ]; then
    while IFS= read -r skip; do
      [ "$parent" = "$skip" ] && return 1
    done <<< "${CCC_SETUP_TEST_TXN_PARENT_FAIL//:/$'\n'}"
  fi
  mkdir -p "$parent" 2>/dev/null || return 1
  mktemp -d "$parent/.ccc-node-setup-rollback.XXXXXX" 2>/dev/null || return 1
}

begin_install_transaction() {
  [ "$DRY" = 1 ] && return 0
  local parent
  parent="$(dirname "$CLAUDE_DIR")"
  SETUP_TXN_DIR=""
  if [ -n "${CCC_SETUP_TXN_ROOT:-}" ]; then
    SETUP_TXN_DIR="$(setup_txn_mkdir "$CCC_SETUP_TXN_ROOT")" || SETUP_TXN_DIR=""
  else
    SETUP_TXN_DIR="$(setup_txn_mkdir "$parent")" || SETUP_TXN_DIR=""
    if [ -z "$SETUP_TXN_DIR" ]; then
      SETUP_TXN_DIR="$(setup_txn_mkdir "$CLAUDE_DIR")" || SETUP_TXN_DIR=""
      [ -n "$SETUP_TXN_DIR" ] &&
        note "rollback snapshot in $CLAUDE_DIR: $parent rejected the create"
    fi
  fi
  if [ -z "$SETUP_TXN_DIR" ]; then
    echo "ERROR: cannot create the rollback snapshot dir under $parent or $CLAUDE_DIR as uid $(id -u); set CCC_SETUP_TXN_ROOT to a writable path" >&2
    exit 2
  fi
  snapshot_paths "$CLAUDE_DIR" "$SETUP_TXN_DIR/claude.tar.gz" "${CCC_MANAGED_PATHS[@]}"
  tar -tzf "$SETUP_TXN_DIR/claude.tar.gz" >/dev/null
  # The install manifests describe the skills/commands/output-styles trees
  # archived above but live under state/, outside CCC_MANAGED_PATHS (#2742).
  ccc_snapshot_install_manifests "$CLAUDE_DIR" "$SETUP_TXN_DIR"
  ccc_snapshot_codex_policy_state "$CODEX_DIR" "$SETUP_TXN_DIR"
  SETUP_TXN_ACTIVE=1
}

rollback_install_transaction() {
  local item failed=0
  trap - EXIT
  for item in "${CCC_MANAGED_PATHS[@]}"; do rm -rf -- "${CLAUDE_DIR:?}/$item" || failed=1; done
  mkdir -p "$CLAUDE_DIR" "$HERMES_ROOT" || failed=1
  tar -xzf "$SETUP_TXN_DIR/claude.tar.gz" -C "$CLAUDE_DIR" || failed=1
  # Without this the restored trees are described by the manifests of the run
  # that just failed, and the next run keeps the old skills as "node-modified"
  # (#2742).
  ccc_restore_install_manifests "$CLAUDE_DIR" "$SETUP_TXN_DIR" || failed=1
  ccc_restore_codex_policy_state "$CODEX_DIR" "$SETUP_TXN_DIR" || failed=1
  if [ "$failed" = 0 ]; then
    echo "ERROR: setup failed; restored previous installed artifacts (Claude harness, Codex GitHub policy config)" >&2
  else
    echo "ERROR: setup failed and artifact rollback was degraded; inspect $SETUP_TXN_DIR" >&2
    return 1
  fi
}

finish_install_transaction() {
  local rc=$? keep_snapshot=0
  trap - EXIT
  if [ "$SETUP_TXN_ACTIVE" = 1 ] && [ "$rc" -ne 0 ]; then
    if ! rollback_install_transaction; then
      rc=70
      keep_snapshot=1
    fi
  fi
  if [ "$keep_snapshot" = 0 ] && [ -n "$SETUP_TXN_DIR" ]; then
    rm -rf -- "$SETUP_TXN_DIR"
  fi
  exit "$rc"
}

trap finish_install_transaction EXIT

# Merge base + enforcement-overlay into settings.json ATOMICALLY: render to a temp
# file, validate it parses, then mv into place. The old `jq ... > settings.json`
# form pre-truncates the destination via the `>` redirect, so a jq failure (bad
# input, jq missing) left a 0-byte settings.json with no detection — bricking the
# node's hooks/permissions. Here a failure leaves any existing file untouched.
merge_settings_json() {
  local base="$1" overlay="$2" dest="$3"
  if [ "$DRY" = 1 ]; then
    echo "[dry-run] merge (atomic+validated) '$base' + '$overlay' -> '$dest'"
    return 0
  fi
  local tmp; tmp="$(mktemp "${dest}.XXXXXX")" || { echo "ERROR: mktemp failed for $dest" >&2; return 1; }
  if jq -s -f "$SRC/scripts/merge-settings.jq" "$base" "$overlay" > "$tmp" 2>/dev/null \
     && jq -e . "$tmp" >/dev/null 2>&1; then
    mv "$tmp" "$dest"
  else
    rm -f "$tmp"
    echo "ERROR: failed to merge settings.json from '$base' + '$overlay' (existing file left untouched)" >&2
    return 1
  fi
}

# Claude Code refuses --dangerously-skip-permissions (the `bypassPermissions`
# permission mode) when it runs with root/sudo privileges, so a node whose
# Claude runs as root would reject every new session if it inherited the
# `bypassPermissions` default. On such a node, drop the installed default so
# Claude falls back to its normal prompting mode (the native Claude Code
# posture). Non-root nodes keep the no-prompt default. The setup user is used
# as the proxy for the run user (the dominant
# case is setup-as-root == service-as-root); the bridge additionally enforces
# this at runtime for its own SDK path.

neutralize_bypass_if_root() {
  local dest="$1"
  _ccc_is_root || return 0
  if [ "$DRY" = 1 ]; then
    echo "[dry-run] root node: drop bypassPermissions defaultMode from $dest"
    return 0
  fi
  [ -f "$dest" ] || return 0
  jq -e '.permissions.defaultMode == "bypassPermissions"' "$dest" >/dev/null 2>&1 || return 0
  local tmp; tmp="$(mktemp "${dest}.XXXXXX")" || { echo "ERROR: mktemp failed for $dest" >&2; return 1; }
  if jq 'if (.permissions? and .permissions.defaultMode == "bypassPermissions")
         then .permissions |= del(.defaultMode) else . end' "$dest" > "$tmp" 2>/dev/null \
     && jq -e . "$tmp" >/dev/null 2>&1; then
    mv "$tmp" "$dest"
    note "root node: dropped bypassPermissions defaultMode (native Claude Code posture)"
  else
    rm -f "$tmp"
    echo "ERROR: failed to neutralize bypassPermissions for root at '$dest' (existing file left untouched)" >&2
    return 1
  fi
}

# `model` is the node's model pin and the bridge reads it from settings.json as
# the canonical source (bridge/core/bot_commands.py `_get_real_model`: session
# model -> settings.json `model` -> literal fallback). But settings.json is a
# managed artifact recomposed from repo templates on every setup run, and
# self-update runs setup on every changed tick — so a pin set on a node survived
# only until the next code change, then vanished with no warning. Worse than a
# plain reset: `/new` syncs the session model FROM settings.json, so an absent
# key overwrites the live session pin with null and the account default gets
# served (#1235; measured 2026-08-22, 7/7 nodes had lost the key).
#
# So carve out this one key, the same node-local-survives-setup contract
# settings.local.json already has (#454). Everything else in the file stays
# repo-owned.
# #1402: the same erasure hit `env`. The 2026-09-01 Honcho retirement set
# CCC_HONCHO_MEMORY_ENABLED=0 in settings.json env on 12 nodes and the next
# re-render dropped it on all 12. Keys the repo template does NOT declare are
# node-local by definition (the template owns the ones it ships), so capture
# them before the merge and re-apply them after — same contract as `model`.
read_node_local_env() { # <settings-path> <template-path> -> JSON object of node-local env keys
  local src="$1" tpl="$2"
  [ -f "$src" ] || { printf '{}'; return 0; }
  jq -c --slurpfile tpl "$tpl" '
    ((.env // {}) | with_entries(select(.value | type == "string"))) as $node
    | (($tpl[0].env // {}) | keys) as $owned
    | $node | with_entries(select(.key as $k | ($owned | index($k)) | not))
  ' "$src" 2>/dev/null || printf '{}'
}
restore_node_local_env() { # <settings-path> <env-json>
  local dest="$1" extra="$2"
  [ -n "$extra" ] && [ "$extra" != "{}" ] || return 0
  if [ "$DRY" = 1 ]; then
    echo "[dry-run] preserve node-local settings env keys: $(jq -r 'keys | join(",")' <<<"$extra")"
    return 0
  fi
  [ -f "$dest" ] || return 0
  local tmp; tmp="$(mktemp "${dest}.XXXXXX")" || { echo "ERROR: mktemp failed for $dest" >&2; return 1; }
  # Template-declared keys win (repo-owned); only keys the template lacks are re-applied.
  if jq --argjson extra "$extra" '.env = ($extra + (.env // {}))' "$dest" > "$tmp" 2>/dev/null \
     && jq -e . "$tmp" >/dev/null 2>&1; then
    mv "$tmp" "$dest"
    note "preserved node-local settings env keys: $(jq -r 'keys | join(",")' <<<"$extra")"
  else
    rm -f "$tmp"
    echo "ERROR: failed to re-apply node-local settings env keys (existing file left untouched)" >&2
    return 1
  fi
}
# #1920: top-level keys follow the same rule as env. #2011 A had carved out the
# skill-listing keys (skillOverrides / skillListingBudgetFraction /
# skillListingMaxDescChars) by name, but every other key a node or the CLI
# writes (effortLevel via /effort, alwaysThinkingEnabled, modelSettings, ...)
# still vanished on the next re-render — the third instance of #1235/#1402. So
# generalize: a top-level key the repo templates (settings.base.json +
# enforcement-overlay.json) do not declare is node-local by definition and is
# carried across; template-declared keys stay repo-owned and win. `model` keeps
# its own handler below (unchanged behavior and log line).
#
# If a key is ever REMOVED from the templates, add it to
# RETIRED_SETTINGS_KEYS in the same change: otherwise nodes that still carry
# the old repo value would keep it forever as "node-local".
RETIRED_SETTINGS_KEYS='[]'
read_node_local_keys() { # <settings-path> <template-path>... -> JSON object of node-local top-level keys
  local src="$1" owned
  shift
  [ -f "$src" ] || { printf '{}'; return 0; }
  # Fail closed: if the templates cannot be read, preserve nothing (old behavior)
  # rather than treat every key as node-local.
  owned="$(jq -cn '[inputs | keys[]] | unique' "$@" 2>/dev/null)" || { printf '{}'; return 0; }
  [ -n "$owned" ] || { printf '{}'; return 0; }
  jq -c --argjson owned "$owned" --argjson retired "$RETIRED_SETTINGS_KEYS" '
    if type == "object" then
      with_entries(select(.key as $k
        | ($owned | index($k) | not)
        and ($retired | index($k) | not)
        and $k != "model"))
    else {} end
  ' "$src" 2>/dev/null || printf '{}'
}
restore_node_local_keys() { # <settings-path> <keys-json>
  local dest="$1" extra="$2"
  [ -n "$extra" ] && [ "$extra" != "{}" ] || return 0
  if [ "$DRY" = 1 ]; then
    echo "[dry-run] preserve node-local settings keys: $(jq -r 'keys | join(",")' <<<"$extra")"
    return 0
  fi
  [ -f "$dest" ] || return 0
  local tmp; tmp="$(mktemp "${dest}.XXXXXX")" || { echo "ERROR: mktemp failed for $dest" >&2; return 1; }
  if jq --argjson extra "$extra" \
       '. as $cur | . + ($extra | with_entries(select(.key as $k | $cur | has($k) | not)))' \
       "$dest" > "$tmp" 2>/dev/null \
     && jq -e . "$tmp" >/dev/null 2>&1; then
    mv "$tmp" "$dest"
    note "preserved node-local settings keys: $(jq -r 'keys | join(",")' <<<"$extra")"
  else
    rm -f "$tmp"
    echo "ERROR: failed to re-apply node-local settings keys (existing file left untouched)" >&2
    return 1
  fi
}
read_node_local_model() { # <settings-path> -> pin on stdout (empty if none)
  local src="$1"
  [ -f "$src" ] || return 0
  jq -r 'if has("model") and (.model | type) == "string" then .model else empty end' \
    "$src" 2>/dev/null || true
}

restore_node_local_model() { # <settings-path> <pin>
  local dest="$1" model="$2"
  [ -n "$model" ] || return 0
  if [ "$DRY" = 1 ]; then
    echo "[dry-run] preserve node-local model pin '$model' in $dest"
    return 0
  fi
  [ -f "$dest" ] || return 0
  # A template that ships its own pin wins: the repo still owns anything it
  # actually declares, and this is only meant to stop silent erasure.
  if jq -e 'has("model")' "$dest" >/dev/null 2>&1; then
    note "settings.json ships a model pin — node-local '$model' not reapplied"
    return 0
  fi
  local tmp; tmp="$(mktemp "${dest}.XXXXXX")" || { echo "ERROR: mktemp failed for $dest" >&2; return 1; }
  if jq --arg m "$model" '.model = $m' "$dest" > "$tmp" 2>/dev/null \
     && jq -e . "$tmp" >/dev/null 2>&1; then
    mv "$tmp" "$dest"
    note "preserved node-local model pin: $model"
  else
    rm -f "$tmp"
    echo "ERROR: failed to preserve node-local model pin at '$dest' (existing file left untouched)" >&2
    return 1
  fi
}

# Snapshot the existing ~/.claude config BEFORE we overwrite anything. setup.sh unconditionally
# overwrites settings.json and the hook/output-style/agent/command/skill dirs — on a node that
# already has a configured identity that is destructive, so we tar a restore point first.
# settings.local.json is NOT backed up here: it is node-local and only seeded when absent, so
# setup never overwrites it (#454). Credentials (~/.claude/.credentials.json) are also NOT included.
backup_claude_dir() {
  if [ "$BACKUP" != 1 ]; then note "backup skipped (--no-backup)"; return 0; fi
  [ -d "$CLAUDE_DIR" ] || { note "no existing $CLAUDE_DIR — nothing to back up"; return 0; }
  local items=() p
  for p in settings.json hooks output-styles agents commands skills; do
    [ -e "$CLAUDE_DIR/$p" ] && items+=("$p")
  done
  if [ "${#items[@]}" -eq 0 ]; then note "fresh install — no overwritable config to back up"; return 0; fi
  local ts archive
  ts="$(date +%Y%m%d-%H%M%S)"
  archive="$CLAUDE_DIR/backups/ccc-node-setup-$ts.tar.gz"
  run mkdir -p "$CLAUDE_DIR/backups"
  if ! run tar -czf "$archive" -C "$CLAUDE_DIR" "${items[@]}"; then
    echo "Backup creation failed: $archive" >&2
    return 1
  fi
  if [ "$DRY" != 1 ] && ! tar -tzf "$archive" "${items[@]}" >/dev/null 2>&1; then
    echo "Backup validation failed: $archive" >&2
    return 1
  fi
  note "backed up existing config -> $archive (restore: tar -xzf <archive> -C '$CLAUDE_DIR')"
}

echo "==> Installing Claude Code node setup from: $SRC"
backup_claude_dir
begin_install_transaction

# 1) Claude harness config + hooks (safe, secret-free)
run mkdir -p "$CLAUDE_DIR/hooks" "$CLAUDE_DIR/hooks/lib"
# settings.json is composed from two sources so the portable enforcement/observability
# hooks have a SINGLE owner (no double-firing):
#   - claude/settings.base.json          : node-local hooks + statusLine + outputStyle (always)
#   - claude/hooks/enforcement-overlay.json : portable hooks audit/redact/notify
# Standalone (default): base + overlay merged → settings.json owns everything.
# --with-plugin: base only → the ccc-node plugin's hooks/hooks.json owns the portable hooks.
# Read the node-local model pin BEFORE either path replaces the file — both
# render from repo templates and mv over the destination, so nothing survives
# unless it was captured first (#1235).
NODE_LOCAL_MODEL="$(read_node_local_model "$CLAUDE_DIR/settings.json")"
NODE_LOCAL_ENV="$(read_node_local_env "$CLAUDE_DIR/settings.json" "$SRC/claude/settings.base.json")"
NODE_LOCAL_KEYS="$(read_node_local_keys "$CLAUDE_DIR/settings.json" "$SRC/claude/settings.base.json" "$SRC/claude/hooks/enforcement-overlay.json")"
if [ "$WITH_PLUGIN" = 1 ]; then
  note "plugin mode: lean settings (portable hooks come from the ccc-node plugin)"
  run atomic_install "$SRC/claude/settings.base.json" "$CLAUDE_DIR/settings.json"
else
  merge_settings_json "$SRC/claude/settings.base.json" "$SRC/claude/hooks/enforcement-overlay.json" "$CLAUDE_DIR/settings.json"
fi
restore_node_local_model "$CLAUDE_DIR/settings.json" "$NODE_LOCAL_MODEL"
restore_node_local_env "$CLAUDE_DIR/settings.json" "$NODE_LOCAL_ENV"
restore_node_local_keys "$CLAUDE_DIR/settings.json" "$NODE_LOCAL_KEYS"
neutralize_bypass_if_root "$CLAUDE_DIR/settings.json"
# settings.local.json is the NODE-LOCAL approvals file — seed it from the
# template ONLY when absent so a node's accumulated/hand-added approvals are
# never clobbered by setup or self-update (#454). It is not a managed artifact.
if [ ! -e "$CLAUDE_DIR/settings.local.json" ]; then
  run atomic_install "$SRC/claude/settings.local.template.json" "$CLAUDE_DIR/settings.local.json"
else
  note "settings.local.json already present — left untouched (node-local approvals)"
fi
# Install standalone imports before their hook-tree callers. Old hooks ignore
# them; once the new adapter is copied below, both modules are already present.
# The setup transaction restores the previous hooks tree on any later failure.
run atomic_install "$SRC/bridge/utils/secure_fs.py" "$CLAUDE_DIR/hooks/ccc_secure_fs.py"
run chmod 644 "$CLAUDE_DIR/hooks/ccc_secure_fs.py"
run atomic_install "$SRC/bridge/utils/report_style.py" "$CLAUDE_DIR/hooks/ccc_report_style.py"
run chmod 644 "$CLAUDE_DIR/hooks/ccc_report_style.py"
run atomic_install "$SRC/bridge/memory/journal_core.py" "$CLAUDE_DIR/hooks/ccc_journal_core.py"
run chmod 644 "$CLAUDE_DIR/hooks/ccc_journal_core.py"
# YAML-safe single-line SKILL.md frontmatter render/unquote (#2032): shared by
# the autosave writers (skill-review/), the promotion publisher and every
# line-by-line frontmatter reader installed beside it.
run atomic_install "$SRC/bridge/utils/skill_frontmatter.py" "$CLAUDE_DIR/hooks/ccc_skill_frontmatter.py"
run chmod 644 "$CLAUDE_DIR/hooks/ccc_skill_frontmatter.py"
# Hook tree deployment (#569): every deployable file under claude/hooks/ is
# discovered by the shared walk (ccc_hook_tree_files in scripts/lib/harness-paths.sh)
# instead of a hand-maintained list — the same convention validate-harness.sh
# checks, so a new hook or lib file ships the moment it lands in the tree
# (lib/mtime-prune.sh was missed by the old 3-place hand list, silently
# disabling standalone pruning fleet-wide, #564). Subdirectories (lib/, distill/,
# skill-review/) deploy recursively preserving structure; every deployed file is
# installed executable, matching the historical per-file chmod list.
mapfile -t hook_tree_files < <(ccc_hook_tree_files "$SRC")
if [ "${#hook_tree_files[@]}" -eq 0 ]; then
  echo "ERROR: hook-tree walk found no deployable hooks under $SRC/claude/hooks" >&2
  exit 2
fi
# Dedup on RELATIVE dirs (repo-controlled, newline-free): $CLAUDE_DIR is
# operator input and may contain characters a line-based dedup would mangle.
hook_tree_rel_dirs=()
for _hook_rel in "${hook_tree_files[@]}"; do
  case "$_hook_rel" in
    */*) hook_tree_rel_dirs+=("${_hook_rel%/*}") ;;
  esac
done
hook_tree_dirs=("$CLAUDE_DIR/hooks")
if [ "${#hook_tree_rel_dirs[@]}" -gt 0 ]; then
  while IFS= read -r _hook_rel_dir; do
    hook_tree_dirs+=("$CLAUDE_DIR/hooks/$_hook_rel_dir")
  done < <(printf '%s\n' "${hook_tree_rel_dirs[@]}" | LC_ALL=C sort -u)
fi
run mkdir -p "${hook_tree_dirs[@]}"
hook_tree_targets=()
for _hook_rel in "${hook_tree_files[@]}"; do
  run atomic_install "$SRC/claude/hooks/$_hook_rel" "$CLAUDE_DIR/hooks/$_hook_rel"
  hook_tree_targets+=("$CLAUDE_DIR/hooks/$_hook_rel")
done
# Files deployed INTO hooks/ from OUTSIDE claude/hooks/ keep explicit cp lines —
# the walk covers only the claude/hooks/ tree.
run atomic_install "$SRC/scripts/lib/harness-paths.sh" "$CLAUDE_DIR/hooks/lib/harness-paths.sh"
run atomic_install "$SRC/scripts/lib/harness_paths.py" "$CLAUDE_DIR/hooks/lib/harness_paths.py"
run atomic_install "$SRC/scripts/lib/self-update-activation.py" "$CLAUDE_DIR/hooks/lib/self-update-activation.py"
# Codex launch boundary: the launcher and materializer are installed beside
# load-memory.sh so every direct/app-server run reuses the same snapshot policy.
run atomic_install "$SRC/scripts/ccc-codex" "$CLAUDE_DIR/hooks/ccc-codex"
run atomic_install "$SRC/scripts/ccc_codex_memory.py" "$CLAUDE_DIR/hooks/ccc_codex_memory.py"
# Piri launch boundary: node-global counterpart of ccc-codex — materializes the
# same snapshot into the Piri global context file (<piri-agent-dir>/AGENTS.md).
run atomic_install "$SRC/scripts/ccc-piri" "$CLAUDE_DIR/hooks/ccc-piri"
# Claude's distill committer imports the same crash-recoverable transaction
# implementation as the Codex bridge.  Install the canonical module beside the
# existing standalone secure-fs copy instead of forking provider logic.
run atomic_install "$SRC/bridge/memory/local_memory_transaction.py" "$CLAUDE_DIR/hooks/ccc_local_memory_transaction.py"
run chmod 644 "$CLAUDE_DIR/hooks/ccc_local_memory_transaction.py"
# Fleet intake reviewer handler (#2631): skill-review/prescreen.py runs it
# locally over pending drafts. Installing it beside the hooks removes the
# dependency on a hand-copied /usr/local/sbin/ (the A2A worker deployment via
# scripts/install-a2a-review-handler.sh is unchanged and still preferred there).
run atomic_install "$SRC/scripts/skills-intake-review-handler.sh" "$CLAUDE_DIR/hooks/skills-intake-review-handler.sh"
run chmod 755 "$CLAUDE_DIR/hooks/skills-intake-review-handler.sh"
# Memory helper tools used by load-memory.sh / refresh-memory.sh in standalone installs.
run atomic_install "$SRC/scripts/ccc-memory-index.sh" "$CLAUDE_DIR/hooks/ccc-memory-index.sh"
run atomic_install "$SRC/scripts/ccc_memory_index.py" "$CLAUDE_DIR/hooks/ccc_memory_index.py"
run atomic_install "$SRC/scripts/ccc-memory-search.sh" "$CLAUDE_DIR/hooks/ccc-memory-search.sh"
run atomic_install "$SRC/scripts/ccc_memory_search.py" "$CLAUDE_DIR/hooks/ccc_memory_search.py"
run atomic_install "$SRC/scripts/ccc-memory-consolidate.sh" "$CLAUDE_DIR/hooks/ccc-memory-consolidate.sh"
run atomic_install "$SRC/scripts/ccc-memory-query.sh" "$CLAUDE_DIR/hooks/ccc-memory-query.sh"
run atomic_install "$SRC/scripts/ccc-memory-check.sh" "$CLAUDE_DIR/hooks/ccc-memory-check.sh"
run atomic_install "$SRC/scripts/ccc_memory_probe.py" "$CLAUDE_DIR/hooks/ccc_memory_probe.py"
run chmod 644 "$CLAUDE_DIR/hooks/ccc_memory_probe.py"
run atomic_install "$SRC/scripts/ccc-memory-explain.sh" "$CLAUDE_DIR/hooks/ccc-memory-explain.sh"
run atomic_install "$SRC/scripts/ccc-wiki-triage.sh" "$CLAUDE_DIR/hooks/ccc-wiki-triage.sh"
run atomic_install "$SRC/scripts/ccc-memory-eval.sh" "$CLAUDE_DIR/hooks/ccc-memory-eval.sh"
run atomic_install "$SRC/scripts/ccc-memory-benchmark-export.sh" "$CLAUDE_DIR/hooks/ccc-memory-benchmark-export.sh"
# Skill autosave sweep — covers bridge/SDK sessions that never fire SessionEnd
# hooks; scheduled separately via scripts/install-skill-autosave-cron.sh.
run atomic_install "$SRC/scripts/ccc-skill-autosave.sh" "$CLAUDE_DIR/hooks/ccc-skill-autosave.sh"
# Codex rollout projector for the autosave codex branch (#1353) — installs
# beside the sweep it serves; opt-in via CCC_SKILL_CODEX_DRAFTING (default off).
run atomic_install "$SRC/scripts/codex-rollout-normalize.py" "$CLAUDE_DIR/hooks/codex-rollout-normalize.py"
# Piri session projector for the autosave piri branch (#1652) — same contract as
# the codex projector above; opt-in via CCC_SKILL_PIRI_DRAFTING (default off).
# Without it every opted-in sweep logs `piri skipped reason=no-normalizer`.
run atomic_install "$SRC/scripts/piri-session-normalize.py" "$CLAUDE_DIR/hooks/piri-session-normalize.py"
# Opt-in autosave skill intake boundary. Nodes stage owner-only outboxes; only
# the separately enabled central publisher may open private draft intake PRs.
run atomic_install "$SRC/scripts/ccc-skill-promotion.py" "$CLAUDE_DIR/hooks/ccc-skill-promotion.py"
# Exact-commit private approved-skill consumer. It refuses floating refs,
# non-private repositories, user-owned target conflicts, and unverified trees.
run atomic_install "$SRC/scripts/ccc-fleet-skills-sync.py" "$CLAUDE_DIR/hooks/ccc-fleet-skills-sync.py"
# Skill-listing budget policy (#2011 A) and its core list. setup runs it below
# once skills are installed; the fleet-skills sync cron re-runs it daily after
# each sync (scripts/install-fleet-skills-sync-cron.sh).
run atomic_install "$SRC/scripts/ccc-skill-listing-policy.py" "$CLAUDE_DIR/hooks/ccc-skill-listing-policy.py"
run atomic_install "$SRC/claude/skill-listing-core.txt" "$CLAUDE_DIR/hooks/skill-listing-core.txt"
# Self-update — the pre-approved node maintenance procedure (pull + setup +
# restart of operator-allowlisted services only; see docs/self-update.md).
run atomic_install "$SRC/scripts/ccc-self-update.sh" "$CLAUDE_DIR/hooks/ccc-self-update.sh"
# Trusted signing keys for the self-update tip check (#1599). The deployed hook
# resolves its keyring relative to ITSELF ($SELF_UPDATE_DIR/trusted-keys/), i.e.
# under $CLAUDE_DIR/hooks — not the repo's scripts/ directory. Without this the
# key material never leaves the checkout and every node reports `no-keyring`
# forever, which fails closed: verification could never go green and `enforce`
# would stop the whole fleet. Public key material only; never a private key.
run mkdir -p "$CLAUDE_DIR/hooks/trusted-keys"
run atomic_install "$SRC/scripts/trusted-keys/github-web-flow.gpg" \
  "$CLAUDE_DIR/hooks/trusted-keys/github-web-flow.gpg"
# PR/issue status poll (ccc-node#962) — notices when a PR this node's bridge
# identity opened changes state (CI done, closed, merged); scheduled
# separately via scripts/install-pr-status-poll-cron.sh, tracks only the
# repos an operator lists in ~/.claude/pr-status-poll.repos.
run atomic_install "$SRC/scripts/ccc-pr-status-poll.sh" "$CLAUDE_DIR/hooks/ccc-pr-status-poll.sh"
# Fleet ADB to Android/Termux nodes through an SSH tunnel to the phone's own
# adb server (#2517) — no per-node ADB key authorization on the phone.
run install_termux_exec "$SRC/scripts/phone-adb.sh" "$CLAUDE_DIR/hooks/phone-adb.sh"
# Android Chrome as a stdio MCP browser (adb forward + SSH tunnel, #2522).
run install_termux_exec "$SRC/scripts/phone-browser-mcp.sh" "$CLAUDE_DIR/hooks/phone-browser-mcp.sh"
# #958: record the install-source repo path so ccc-self-update's resolve_repo()
# (env > this file > script-location inference > ~/ccc-node) never falls back
# to a nonexistent ~/ccc-node on /opt installs — 8 nodes aborted no-repo until
# hand-written overrides were dropped in (LOG-20260805-gwakga-13). The file is
# operator-owned state: an identical entry is a no-op, a DIFFERENT entry is
# preserved with a warning — setup never silently rewrites operator state.
SELF_UPDATE_REPO_FILE="$CLAUDE_DIR/self-update.repo"
if [ "$DRY" != 1 ]; then
  if [ ! -f "$SELF_UPDATE_REPO_FILE" ]; then
    printf '%s\n' "$SRC" > "$SELF_UPDATE_REPO_FILE"
    chmod 600 "$SELF_UPDATE_REPO_FILE"
    note "recorded install-source repo for self-update: $SRC"
  elif [ "$(head -1 "$SELF_UPDATE_REPO_FILE" 2>/dev/null | tr -d '[:space:]')" = "$SRC" ]; then
    note "self-update.repo already records this repo ($SRC)"
  else
    note "WARNING: self-update.repo points at $(head -1 "$SELF_UPDATE_REPO_FILE" 2>/dev/null) but setup ran from $SRC — preserving the operator override"
  fi
else
  note "would record install-source repo for self-update: $SRC"
fi
# #973: version the daily live-backups rotate script — presence becomes a
# setup-managed property instead of an out-of-band deployment artifact (the
# fleet cron calls $HOME/.ccc-node/scripts/ccc-live-backups-rotate.sh).
run mkdir -p "$HOME/.ccc-node/scripts"
run atomic_install "$SRC/scripts/ccc-live-backups-rotate.sh" "$HOME/.ccc-node/scripts/ccc-live-backups-rotate.sh"
run chmod 700 "$HOME/.ccc-node/scripts/ccc-live-backups-rotate.sh"
# gongyung 2026-08-07: this Android resource-pressure guard was a node-local,
# untracked file (self-update couldn't reach it, so a stale-provider bug that
# killed healthy long-running turns sat unfixed). Same versioning pattern as
# ccc-live-backups-rotate.sh above — it just keeps the file current wherever
# it's already cron'd. Not wired into any cron by setup.sh: this is a
# resource-constrained-device tool, not a fleet default. Enable it per node
# only where the same low-RAM/thermal constraints apply.
run atomic_install "$SRC/scripts/resource-pressure-guard.sh" "$HOME/.ccc-node/scripts/resource-pressure-guard.sh"
run chmod 700 "$HOME/.ccc-node/scripts/resource-pressure-guard.sh"
# Executable files copied into hooks/ from OUTSIDE the claude/hooks/ tree.
# (ccc_memory_index.py / ccc_memory_search.py are deliberately NOT here: they
# are python modules invoked via their .sh wrappers and are installed 644.)
# The hook-tree files discovered by the walk above are chmod'd alongside them —
# every deployed hook-tree file is executable by convention (#569).
installed_hook_scripts=(
  "$CLAUDE_DIR/hooks/lib/harness-paths.sh"
  "$CLAUDE_DIR/hooks/lib/harness_paths.py"
  "$CLAUDE_DIR/hooks/ccc-codex"
  "$CLAUDE_DIR/hooks/ccc_codex_memory.py"
  "$CLAUDE_DIR/hooks/ccc-piri"
  "$CLAUDE_DIR/hooks/ccc-memory-index.sh"
  "$CLAUDE_DIR/hooks/ccc-memory-search.sh"
  "$CLAUDE_DIR/hooks/ccc-memory-consolidate.sh"
  "$CLAUDE_DIR/hooks/ccc-memory-query.sh"
  "$CLAUDE_DIR/hooks/ccc-memory-check.sh"
  "$CLAUDE_DIR/hooks/ccc-memory-explain.sh"
  "$CLAUDE_DIR/hooks/ccc-wiki-triage.sh"
  "$CLAUDE_DIR/hooks/ccc-memory-eval.sh"
  "$CLAUDE_DIR/hooks/ccc-memory-benchmark-export.sh"
  "$CLAUDE_DIR/hooks/ccc-skill-autosave.sh"
  "$CLAUDE_DIR/hooks/codex-rollout-normalize.py"
  "$CLAUDE_DIR/hooks/piri-session-normalize.py"
  "$CLAUDE_DIR/hooks/ccc-skill-promotion.py"
  "$CLAUDE_DIR/hooks/ccc-fleet-skills-sync.py"
  "$CLAUDE_DIR/hooks/ccc-skill-listing-policy.py"
  "$CLAUDE_DIR/hooks/ccc-self-update.sh"
  "$CLAUDE_DIR/hooks/ccc-pr-status-poll.sh"
  "$CLAUDE_DIR/hooks/phone-adb.sh"
  "$CLAUDE_DIR/hooks/phone-browser-mcp.sh"
)
run chmod +x "${installed_hook_scripts[@]}" "${hook_tree_targets[@]}"
# #909: register a self-update agent-cron task so the harness auto-updates on
# nodes that run the agent-cron timer. `add` rejects a duplicate id, so this is
# idempotent (a re-run is a no-op once the task exists). Opt out with
# CCC_SELF_UPDATE_REGISTER_CRON=false. successExitCodes 0,8,11 treats a clean
# update, a bridge-busy defer (8), and a no-services-allowlist degraded run
# (11) as non-failures so on-failure alerts fire only for real aborts.
# #1403: the task only means something where the agent-cron scheduler timer
# exists. Registering it everywhere left a permanently `unknown` task on the
# eight timer-less nodes (and re-registered it after every operator cleanup),
# so gate on the timer: system scope or the runtime user's --user manager.
# CCC_SELF_UPDATE_REGISTER_CRON=force skips the gate (e.g. the timer is about
# to be installed by hand).
agent_cron_timer_present() {
  local ctl="${CCC_SYSTEMCTL:-systemctl}"
  command -v "$ctl" >/dev/null 2>&1 || return 1
  "$ctl" is-enabled ccc-agent-cron.timer >/dev/null 2>&1 && return 0
  "$ctl" --user is-enabled ccc-agent-cron.timer >/dev/null 2>&1 && return 0
  return 1
}
register_cron="${CCC_SELF_UPDATE_REGISTER_CRON:-true}"
if [ "$register_cron" != "false" ] && [ "$register_cron" != "force" ] && [ "$DRY" != 1 ] \
   && [ -x "$SRC/scripts/agent-cron.sh" ] && ! agent_cron_timer_present; then
  note "agent-cron timer absent (system and --user) — self-update task not registered; the crontab lane covers self-update (#1403)"
  register_cron="false"
fi
if [ "$register_cron" != "false" ] && [ "$DRY" != 1 ] && [ -x "$SRC/scripts/agent-cron.sh" ]; then
  agent_cron_store="$CLAUDE_DIR/state/agent-cron/tasks.json"
  if CCC_AGENT_CRON_STORE="$agent_cron_store" \
       bash "$SRC/scripts/agent-cron.sh" list --json 2>/dev/null \
       | jq -e 'any(.tasks[]?; .id == "self-update")' >/dev/null; then
    note "self-update agent-cron task already registered (id=self-update)"
  elif CCC_AGENT_CRON_STORE="$agent_cron_store" \
       bash "$SRC/scripts/agent-cron.sh" add self-update \
         --schedule "${CCC_SELF_UPDATE_CRON:-17 4,10,16,22 * * *}" \
         --prompt "Update the local ccc-node harness and restart only operator-allowlisted services." \
         --notify telegram-owner-on-failure \
         --success-exit-codes 0,8,11 \
         --argv "$CLAUDE_DIR/hooks/ccc-self-update.sh" --argv run >/dev/null 2>&1; then
    note "registered self-update agent-cron task (id=self-update; timer must be installed separately)"
  else
    note "WARNING: failed to register self-update agent-cron task (id=self-update)"
  fi
fi
# Tier 3: status line (node·model·git·context·cost·A2A) wired via settings.json statusLine.
# Output style (한국어 구조화 보고) — node-agnostic; settings.json activates it as
# outputStyle. Installed below with the slash commands (manifest + prune +
# atomic copy, #1480), after the shared manifest helpers are defined.
# Headless runner for cron/A2A/CI (`claude -p` wrapper).
run atomic_install "$SRC/claude/headless.sh" "$CLAUDE_DIR/headless.sh"
run chmod +x "$CLAUDE_DIR/headless.sh"
# checkpoint.sh creates its runtime state directory on demand. setup.sh must not
# mutate state/checkpoints because runtime state is outside the install transaction.
# Node-agnostic sub-agents are always installed. The A2A worker sub-agent roster
# (a2a-explorer/implementer/verifier/researcher) is a WORKER-role capability and
# is gated below: a node opts in with CCC_A2A_ROLE=worker. On a broker or any
# unconfigured node the roster is NOT installed, so the only A2A entry point
# stays the nexus/broker flow — not a free-standing local sub-agent route.
run mkdir -p "$CLAUDE_DIR/agents"
for _agent_src in "$SRC/claude/agents/"*.md; do
  [ -e "$_agent_src" ] || continue
  case "$(basename "$_agent_src")" in
    a2a-*) : ;;  # worker roster — installed only by the role gate below
    *) run atomic_install "$_agent_src" "$CLAUDE_DIR/agents/$(basename "$_agent_src")" ;;
  esac
done
# Persist an explicit role choice to a node-local (unmanaged) marker so an
# unattended self-update keeps honoring it without the operator's env.
if [ -n "${CCC_A2A_ROLE:-}" ] && [ "$DRY" != 1 ]; then
  printf '%s\n' "$CCC_A2A_ROLE" > "$CLAUDE_DIR/a2a-role"
fi
_a2a_role="${CCC_A2A_ROLE:-}"
if [ -z "$_a2a_role" ] && [ -r "$CLAUDE_DIR/a2a-role" ]; then
  _a2a_role="$(tr -d '[:space:]' < "$CLAUDE_DIR/a2a-role")"
fi
if [ "$_a2a_role" = worker ]; then
  for _agent_src in "$SRC/claude/agents/"a2a-*.md; do
    [ -e "$_agent_src" ] || continue
    run atomic_install "$_agent_src" "$CLAUDE_DIR/agents/$(basename "$_agent_src")"
  done
  note "A2A worker sub-agent roster installed (CCC_A2A_ROLE=worker)"
else
  for _stale in "$CLAUDE_DIR/agents/"a2a-*.md; do
    [ -e "$_stale" ] && run rm -f "$_stale"
  done
  note "A2A worker sub-agent roster not installed (non-worker role); A2A runs through the nexus/broker flow"
fi
# Slash commands (quick prompt templates: /node-status, /a2a-claim, /wiki-log)
# — node-agnostic; installed below with the output style (#1480).
# Custom skills (reusable procedures) — refreshed as near-atomic per-skill
# copies on every setup run (stage + single rename), from the single
# canonical tree skills/ (claude/shared provider split unified in #1393;
# audience is compatibility.json metadata now, not a directory). Real dirs
# only by design: the managed-artifact
# guard (scripts/lib/harness_paths.py) refuses symlinks in managed paths, so
# skills are never symlinked from the checkout. Freshness comes from
# self-update running setup.sh — 2026-08-07 gongmyoung drift was a dead
# updater, not a copy-format flaw. A manifest ($state/repo-skills.manifest)
# records what we installed: repo-removed skills are pruned when the copy is
# unmodified, kept with a warning when the node edited it; skills whose names
# are not in the repo set (node-local/autosave) are never touched. The same
# protection now covers skills the repo still ships (#1330): a node-edited
# installed copy is never overwritten silently — when the repo copy is
# unchanged since the manifest recorded it, the node copy wins; when both
# changed, the repo copy installs and the node copy is preserved under
# backups/skill-edits/ first. Fleet-installed copies stay subject to the
# documented repo > fleet precedence (#1344).
skill_tree_hash() { # <dir> — deterministic content hash over file contents
  # LC_ALL=C: collation must not depend on the caller's locale, or the same
  # pristine tree hashes differently between an operator shell (UTF-8) and
  # cron/systemd (C) — flipping the manifest's prune/kept-modified verdicts
  # (the hook-tree dedup above pins its sort the same way).
  (cd "$1" && find . -type f -exec sha256sum {} + | LC_ALL=C sort -k2 | sha256sum | awk '{print $1}')
}
manifest_hash_for() { # manifest_hash_for <manifest> <name> — recorded tree hash, empty when absent
  local manifest="$1" name="$2"
  [ -f "$manifest" ] || return 0
  awk -v n="$name" '$1 == n { print $2; exit }' "$manifest"
}
repo_file_hash() { # <file> — content hash for a flat manifest entry
  sha256sum "$1" | awk '{print $1}'
}
manifest_entry_hash() { # <path> — tree hash for a skill dir, content hash for a file
  if [ -d "$1" ]; then skill_tree_hash "$1"; else repo_file_hash "$1"; fi
}
# Flat *.md sets (commands/, output-styles/) under the same discipline as the
# skills below (#1480): per-file atomic install (stage + rename, never an
# in-place truncate) and a manifest of what THIS repo installed, so a file the
# repo drops is pruned on the next run when the copy is unmodified and kept
# with a note when the node edited it. Files the manifest never recorded
# (node-local commands) are never touched. `cp` did neither: a running
# reader could see a half-written file, and upstream-deleted commands lived
# on every node forever.
install_repo_files_into() { # install_repo_files_into <dest-dir> <manifest> <source-dir>
  local dest_dir="$1" manifest="$2" source_dir="$3"
  local source name retired recorded_hash current_hash idx what
  local -a current=()
  local -a record_hash=()
  what="$(basename "$dest_dir")"
  for source in "$source_dir"/*.md; do
    [ -f "$source" ] || continue
    name="$(basename "$source")"
    run atomic_install "$source" "$dest_dir/$name"
    current+=("$name")
    [ "$DRY" = 1 ] || record_hash+=("$(repo_file_hash "$dest_dir/$name")")
  done
  # Prune repo-removed entries recorded in the manifest; keep node-edited ones.
  if [ -f "$manifest" ]; then
    while read -r retired recorded_hash; do
      [ -n "$retired" ] || continue
      case " ${current[*]} " in *" $retired "*) continue;; esac
      [ -f "$dest_dir/$retired" ] || continue
      current_hash="$(repo_file_hash "$dest_dir/$retired")"
      if [ "$current_hash" = "$recorded_hash" ]; then
        run rm -f "$dest_dir/$retired"
        note "pruned repo-removed $what entry $retired (copy was unmodified)"
      else
        note "kept $what/$retired: repo removed it but the installed copy was modified locally"
      fi
    done < "$manifest"
  fi
  if [ "$DRY" = 1 ]; then
    note "repo $what: would record the installed set in $manifest"
    return 0
  fi
  if [ "${#current[@]}" -gt 0 ]; then
    : > "$manifest.tmp"
    for idx in "${!current[@]}"; do
      printf '%s %s\n' "${current[$idx]}" "${record_hash[$idx]}" >> "$manifest.tmp"
    done
    mv "$manifest.tmp" "$manifest"
  fi
}
# Piri's flat extension set owns only files whose bytes match our previous
# manifest. Same-name user files and locally edited copies are preserved.
# Tests never ship. Retired/replaced managed bytes are archived outside the
# extension loader's directory; this does not broaden the generic installer.
extension_path_is_safe() { # Reject symlinks in every existing path component.
  local probe="$1"
  while [ -n "$probe" ] && [ "$probe" != / ] && [ "$probe" != . ]; do
    [ ! -L "$probe" ] || return 1
    case "$probe" in */*) probe="${probe%/*}" ;; *) probe=. ;; esac
  done
}
install_repo_extensions_into() { # <dest-dir> <manifest> <source-dir>
  ( # Scope the directory lock descriptor to this installation only.
  local dest_dir="$1" manifest="$2" source_dir="$3"
  local source name hash extra target current_hash source_hash tmp archive_dir="" path
  local -A previous=() recorded=() shipped=()
  for path in "$dest_dir" "$manifest" "$source_dir"; do
    extension_path_is_safe "$path" || { note "refusing unsafe extension path"; return 1; }
  done
  [ "$DRY" = 1 ] || mkdir -p "${manifest%/*}" || return 1
  if [ -d "${manifest%/*}" ]; then
    local extension_lock_fd
    exec {extension_lock_fd}<"${manifest%/*}" || return 1
    flock -n "$extension_lock_fd" || { note "extension installation already running"; return 1; }
  fi
  [ ! -e "$manifest" ] || [ -f "$manifest" ] || return 1
  # Validate the entire old manifest before any install/archive mutation.
  if [ -f "$manifest" ]; then
    while read -r name hash extra || [ -n "$name" ]; do
      [ -n "$name" ] || continue
      if ! [[ "$name" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]*\.ts$ ]] \
        || [[ "$name" == *.test.ts ]] || ! [[ "$hash" =~ ^[a-f0-9]{64}$ ]] \
        || [ -n "$extra" ] || [ -n "${previous[$name]:-}" ]; then
        note "refusing invalid extension manifest"; return 1
      fi
      previous[$name]="$hash"
      target="$dest_dir/$name"
      extension_path_is_safe "$target" || { note "refusing unsafe extension target"; return 1; }
      [ ! -e "$target" ] || [ -f "$target" ] || return 1
    done < "$manifest"
  fi
  for source in "$source_dir"/*.ts; do
    [ -e "$source" ] || [ -L "$source" ] || continue
    name="${source##*/}"
    case "$name" in *.test.ts) continue ;; esac
    [[ "$name" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]*\.ts$ ]] || return 1
    extension_path_is_safe "$source" && [ -f "$source" ] || return 1
    target="$dest_dir/$name"
    extension_path_is_safe "$target" || { note "refusing unsafe extension target"; return 1; }
    [ ! -e "$target" ] || [ -f "$target" ] || return 1
    shipped[$name]=1
  done
  # No predictable temp file: manifest replacement is atomic and owner-only.
  if [ "$DRY" != 1 ]; then
    mkdir -p "$dest_dir" "${manifest%/*}" || return 1
    tmp="$(mktemp "${manifest%/*}/.repo-extensions.XXXXXX")" || return 1
    chmod 600 "$tmp" || return 1
  fi
  for name in "${!shipped[@]}"; do
    source="$source_dir/$name"; target="$dest_dir/$name"
    source_hash="$(repo_file_hash "$source")"
    hash="${previous[$name]:-}"
    if [ -f "$target" ]; then
      current_hash="$(repo_file_hash "$target")"
      if [ -z "$hash" ] || [ "$current_hash" != "$hash" ]; then
        note "kept user-owned or modified extension $name"
        [ -z "$hash" ] || recorded[$name]="$hash"
        continue
      fi
      if [ "$current_hash" != "$source_hash" ] && [ "$DRY" != 1 ]; then
        [ -n "$archive_dir" ] || archive_dir="$(mktemp -d "${manifest%/*}/retired-extensions.XXXXXX")" || return 1
        atomic_install "$target" "$archive_dir/$name" && chmod 600 "$archive_dir/$name" || return 1
      fi
    fi
    run atomic_install "$source" "$target" || return 1
    recorded[$name]="$source_hash"
  done
  for name in "${!previous[@]}"; do
    [ -z "${shipped[$name]:-}" ] || continue
    target="$dest_dir/$name"; hash="${previous[$name]}"
    [ -f "$target" ] || continue
    if [ "$(repo_file_hash "$target")" != "$hash" ]; then
      note "kept modified repo-removed extension $name"
      recorded[$name]="$hash"
    elif [ "$DRY" != 1 ]; then
      [ -n "$archive_dir" ] || archive_dir="$(mktemp -d "${manifest%/*}/retired-extensions.XXXXXX")" || return 1
      mv "$target" "$archive_dir/$name" && chmod 600 "$archive_dir/$name" || return 1
      note "archived repo-removed extension $name"
    fi
  done
  if [ "$DRY" = 1 ]; then
    note "repo extensions: would record the installed set in $manifest"
    return 0
  fi
  for name in "${!recorded[@]}"; do printf '%s %s\n' "$name" "${recorded[$name]}"; done \
    | LC_ALL=C sort > "$tmp"
  mv -f "$tmp" "$manifest"
  )
}
install_repo_skills_into() { # install_repo_skills_into <dest-root> <manifest> <source-root>...
  local dest_root="$1" manifest="$2"; shift 2
  local root source name target stage retired current_hash recorded_hash repo_hash
  local backup_root backup_dir fleet_copy idx
  local -a current=()
  local -a record_hash=()
  INSTALLED_REPO_SKILLS=()
  SKILLS_KEPT_NODE_MODIFIED=()
  if [ "$DRY" = 1 ]; then
    # (#1330) surface node-edit verdicts before the summary so a dry run shows
    # which skills would be kept vs backed up instead of just "refresh"
    for root in "$@"; do
      [ -d "$root" ] || continue
      for source in "$root"/*/; do
        [ -d "$source" ] || continue
        name="$(basename "$source")"
        target="$dest_root/$name"
        [ -d "$target" ] || continue
        if [ -f "$target/.ccc-fleet-skill.json" ]; then continue; fi
        current_hash="$(skill_tree_hash "$target")"
        recorded_hash="$(manifest_hash_for "$manifest" "$name")"
        repo_hash="$(skill_tree_hash "$source")"
        if [ -n "$recorded_hash" ] && [ "$current_hash" != "$recorded_hash" ] \
           && [ "$current_hash" != "$repo_hash" ]; then
          if [ "$repo_hash" = "$recorded_hash" ]; then
            note "repo skills: would KEEP node-modified skill $name (repo unchanged; local edits preserved)"
          else
            note "repo skills: would back up node-modified skill $name under $(dirname "$dest_root")/backups/skill-edits/, then install the repo copy (both changed)"
          fi
        fi
      done
    done
    note "repo skills: would refresh copies in $dest_root (atomic copy + manifest prune)"
    return 0
  fi
  for root in "$@"; do
    [ -d "$root" ] || continue
    for source in "$root"/*/; do
      [ -d "$source" ] || continue
      name="$(basename "$source")"
      target="$dest_root/$name"
      stage="$dest_root/.stage-$name"
      repo_hash="$(skill_tree_hash "$source")"
      run rm -rf "$stage"
      run cp -r "$source" "$stage"
      # (#2843 2b) cp -r applies the caller's umask: a service account with
      # umask 0002 installed group-writable SKILL.md/dirs, which the skill
      # ownership contract (mode & 0o022) then fail-closes as unsafe_*.
      # Strip group/other write regardless of umask; exec bits stay.
      run chmod -R go-w "$stage"
      if [ -d "$target" ]; then
        fleet_copy=0
        if [ -f "$target/.ccc-fleet-skill.json" ]; then
          # #1344 precedence: repo > fleet, checked before the node-edit guard
          # below so a fleet-synced copy never blocks a repo refresh.
          fleet_copy=1
          note "absorbing fleet-installed skill $name into the repo-managed copy (precedence: repo > fleet, #1344)"
        fi
        recorded_hash="$(manifest_hash_for "$manifest" "$name")"
        current_hash=""
        if [ "$fleet_copy" = 0 ] && [ -n "$recorded_hash" ]; then
          current_hash="$(skill_tree_hash "$target")"
          # Skip the guard when this run already installed the same name from an
          # earlier source root — comparing against the manifest would misread
          # our own fresh copy as a node edit (last-wins stays the contract).
          case " ${current[*]} " in *" $name "*) current_hash="" ;; esac
        fi
        if [ -n "$current_hash" ] && [ "$current_hash" != "$recorded_hash" ] \
           && [ "$current_hash" != "$repo_hash" ]; then
          if [ "$repo_hash" = "$recorded_hash" ]; then
            # (#1330) Node edited its copy and the repo copy is byte-identical
            # to what this manifest recorded — reinstalling would destroy the
            # local edits and change nothing else. Keep the node copy and keep
            # the recorded baseline so later runs re-derive the same verdict.
            note "kept node-modified skill $name (repo unchanged; local edits preserved — diff vs $source to reconcile)"
            # (#2843 2b) the kept copy may predate the umask fix; mode bits
            # only — the tree hash is content-only, so verdicts do not move.
            run chmod -R go-w "$target"
            current+=("$name")
            record_hash+=("$recorded_hash")
            SKILLS_KEPT_NODE_MODIFIED+=("$name")
            continue
          fi
          # (#1330) Both sides changed since the last install. The repo stays
          # canonical (same precedence as the prune loop below), but the node's
          # edits are preserved instead of being deleted with the .prev swap.
          backup_root="$(dirname "$dest_root")/backups/skill-edits/$name"
          backup_dir="$backup_root/$(date +%Y%m%dT%H%M%S)-${current_hash:0:8}"
          run mkdir -p "$backup_dir"
          run cp -r "$target" "$backup_dir/node"
          note "backed up node-modified skill $name to $backup_dir before installing the repo copy (both changed; diff node/ to re-apply edits)"
          # keep the newest 3 backups per skill; the rest are stale evidence
          local -a old_backups=()
          while IFS= read -r old; do
            if [ -n "$old" ]; then old_backups+=("$old"); fi
          done < <(find "$backup_root" -mindepth 1 -maxdepth 1 -type d | sort)
          if [ "${#old_backups[@]}" -gt 3 ]; then
            for old in "${old_backups[@]:0:$((${#old_backups[@]} - 3))}"; do
              run rm -rf "$old"
            done
          fi
        fi
        run rm -rf "$target.prev"
        run mv "$target" "$target.prev"
      fi
      run mv "$stage" "$target"
      run rm -rf "$target.prev"
      current+=("$name")
      record_hash+=("$(skill_tree_hash "$target")")
    done
  done
  # Prune repo-removed skills recorded in the manifest; keep node-edited ones.
  if [ -f "$manifest" ]; then
    while read -r retired recorded_hash; do
      [ -n "$retired" ] || continue
      case " ${current[*]} " in *" $retired "*) continue;; esac
      [ -d "$dest_root/$retired" ] || continue
      current_hash="$(skill_tree_hash "$dest_root/$retired")"
      if [ "$current_hash" = "$recorded_hash" ]; then
        run rm -rf "$dest_root/$retired"
        note "pruned repo-removed skill $retired (copy was unmodified)"
      else
        note "kept $retired: repo removed it but the installed copy was modified locally"
      fi
    done < "$manifest"
  fi
  if [ "${#current[@]}" -gt 0 ]; then
    : > "$manifest.tmp"
    for idx in "${!current[@]}"; do
      # (#1330) kept node-modified skills re-record their manifest baseline
      # (repo bytes at install time), never the node-edited tree hash —
      # otherwise the next run would read the local edits as the baseline
      # and overwrite them.
      printf '%s %s\n' "${current[$idx]}" "${record_hash[$idx]}" >> "$manifest.tmp"
    done
    run mv "$manifest.tmp" "$manifest"
    run chmod go-w "$manifest"
  fi
  # (#2843 2b) the skills root itself (mkdir -p under umask 0002 -> 0775)
  if [ -d "$dest_root" ]; then run chmod go-w "$dest_root"; fi
  # Publish what was actually installed so the canonical-path rewrite (step 2b)
  # can target exactly these directories (#1072). Deriving the rewrite set from
  # the install result — rather than re-enumerating source trees beside it — is
  # what keeps the two from drifting apart: ccc_doctor applies the same rewrite
  # to everything in SKILL_SOURCE_ROOTS before comparing, so any tree this
  # installs but the rewrite skips reads as permanent phantom drift on every
  # non-canonical node, and --fix refuses skill paths so doctor cannot clear it.
  INSTALLED_REPO_SKILLS=(${current[@]+"${current[@]}"})
}
# The canonical-path rewrite (step 2b) edits installed skill files AFTER the
# copy above hashed them, so on a non-canonical node the manifest describes
# pre-rewrite bytes and every rewritten skill reads as "modified locally"
# forever — it can never be pruned when the repo drops it. Re-record hashes
# once the rewrite has run. Entries whose directory is gone keep their recorded
# hash, so a later prune can still tell an edited copy from a pristine one.
refresh_skill_manifest_hashes() { # refresh_skill_manifest_hashes <dest-root> <manifest> [kept-skill-name...]
  local dest_root="$1" manifest="$2" name recorded kept
  if [ "$DRY" = 1 ]; then
    note "repo skills: would re-record $manifest hashes after the canonical-path rewrite"
    return 0
  fi
  [ -f "$manifest" ] || return 0
  shift 2
  local -a kept_names=()
  if [ $# -gt 0 ]; then kept_names=("$@"); fi
  : > "$manifest.tmp"
  while read -r name recorded; do
    [ -n "$name" ] || continue
    kept=0
    for kept in ${kept_names[@]+"${kept_names[@]}"}; do
      if [ "$kept" = "$name" ]; then kept=1; break; fi
    done
    if [ "$kept" = 1 ]; then
      # (#1330) this copy was deliberately kept node-modified — it was not
      # installed this run, so the rewrite did not baseline it. Re-recording
      # its tree hash would poison the manifest baseline and the next run
      # would read the local edits as pristine and overwrite them.
      printf '%s %s\n' "$name" "$recorded" >> "$manifest.tmp"
    elif [ -e "$dest_root/$name" ]; then
      # skill dirs and flat command/output-style files share this re-record (#1480)
      printf '%s %s\n' "$name" "$(manifest_entry_hash "$dest_root/$name")" >> "$manifest.tmp"
    else
      printf '%s %s\n' "$name" "$recorded" >> "$manifest.tmp"
    fi
  done < "$manifest"
  mv "$manifest.tmp" "$manifest"
  # (#2843) the tmp file took the caller's umask; a umask-0002 lane would turn
  # the manifest install_repo_skills_into just chmod'ed back into 664.
  chmod go-w "$manifest"
}
run mkdir -p "$CLAUDE_DIR/output-styles" "$CLAUDE_DIR/commands" "$CLAUDE_DIR/skills" "$CLAUDE_DIR/state"

# #2541 — state/node.txt is the fleet identity that cron-run hooks read when
# CCC_NODE is absent (nunchi ingest, load-memory, statusline). Nothing wrote
# it, so nodes without a hand-made copy attributed every subject=node fact to
# "unknown". Seed it ONCE from an identity that is already decided — --node,
# then CCC_NODE, then the single CCC_NODE="..." value fleet installers wrote
# into this user's crontab — and never rewrite an existing file (a node.txt
# is an operator decision). Ambiguous or non-slug values are skipped, not
# guessed; nunchi's canonical-hostname fallback still covers those nodes.
seed_node_txt() {
  local f="$CLAUDE_DIR/state/node.txt" v="" src=""
  [ -e "$f" ] && return 0
  if [ -n "$OPT_NODE" ]; then v="$OPT_NODE"; src="--node"
  elif [ -n "${CCC_NODE:-}" ]; then v="$CCC_NODE"; src="CCC_NODE"
  elif command -v crontab >/dev/null 2>&1; then
    v="$(crontab -l 2>/dev/null | grep -vE '^[[:space:]]*#' \
         | grep -oE 'CCC_NODE="?[A-Za-z0-9_-]+' | sed -E 's/^CCC_NODE="?//' \
         | LC_ALL=C sort -u || true)"
    src="crontab CCC_NODE"
    if [ "$(printf '%s\n' "$v" | grep -c .)" -gt 1 ]; then
      note "node.txt not seeded — crontab carries several CCC_NODE values ($(printf '%s' "$v" | tr '\n' ' '))"
      return 0
    fi
  fi
  [ -n "$v" ] || return 0
  case "$v" in
    *[!a-z0-9-]*) note "node.txt not seeded — '$v' ($src) is not a node slug"; return 0 ;;
  esac
  if [ "$DRY" = 1 ]; then echo "[dry-run] seed $f = $v ($src)"; return 0; fi
  ( umask 077; printf '%s\n' "$v" > "$f" ) && note "seeded $f = $v (from $src)"
}
seed_node_txt

install_repo_files_into "$CLAUDE_DIR/output-styles" "$CLAUDE_DIR/state/repo-output-styles.manifest" "$SRC/claude/output-styles"
install_repo_files_into "$CLAUDE_DIR/commands" "$CLAUDE_DIR/state/repo-commands.manifest" "$SRC/claude/commands"
install_repo_skills_into "$CLAUDE_DIR/skills" "$CLAUDE_DIR/state/repo-skills.manifest" "$SRC/skills"
# Snapshot immediately: the Piri install below reuses the function and would
# otherwise leave its own set in INSTALLED_REPO_SKILLS by the time the
# canonical-path rewrite reads it. Piri skills install outside $CLAUDE_DIR and
# are not rewrite targets.
CLAUDE_REPO_SKILLS=(${INSTALLED_REPO_SKILLS[@]+"${INSTALLED_REPO_SKILLS[@]}"})
# Same snapshot discipline for node-modified skills this run deliberately kept
# (#1330): the Piri install below resets the global, and the canonical-path
# rewrite / manifest re-record afterwards must know which entries NOT to
# re-baseline.
CLAUDE_SKILLS_KEPT_NODE_MODIFIED=(${SKILLS_KEPT_NODE_MODIFIED[@]+"${SKILLS_KEPT_NODE_MODIFIED[@]}"})

# Piri skills (web search/fetch helpers) — only on nodes that already have a
# Piri agent dir, so non-Piri nodes stay untouched.
PIRI_AGENT_DIR="${PIRI_CODING_AGENT_DIR:-$HOME/.piri/agent}"
if [ -d "$PIRI_AGENT_DIR" ]; then
  install_repo_extensions_into "$PIRI_AGENT_DIR/extensions" "$PIRI_AGENT_DIR/state/repo-extensions.manifest" "$SRC/piri/extensions"
  run mkdir -p "$PIRI_AGENT_DIR/skills" "$PIRI_AGENT_DIR/state"
  install_repo_skills_into "$PIRI_AGENT_DIR/skills" "$PIRI_AGENT_DIR/state/repo-skills.manifest" "$SRC/piri/skills"
fi

# 2) Per-node files — only seed templates if a real one is NOT already present.
SEEDED=()  # files freshly created from a template this run (safe to placeholder-substitute)
seed() { # seed <template> <dest>
  if [ -e "$2" ]; then note "kept existing $2 (not overwritten)";
  else run cp "$1" "$2"; SEEDED+=("$2"); note "seeded template -> $2 (EDIT ME)"; fi
}
run mkdir -p "$MEM_DIR"
run mkdir -p "$HERMES_ROOT"
seed "$SRC/claude/CLAUDE.md.template"             "$CLAUDE_DIR/CLAUDE.md"
seed "$SRC/claude/hooks/tools-cheatsheet.md"      "$CLAUDE_DIR/hooks/tools-cheatsheet.md"
# Node-owned memory (Hermes-independent): seed into ~/.claude/memories.
# load-memory.sh reads here first, falling back to ~/.hermes/memories only if absent.
seed "$SRC/hermes/memories/MEMORY.template.md"    "$MEM_DIR/MEMORY.md"
seed "$SRC/hermes/memories/USER.template.md"      "$MEM_DIR/USER.md"
# honcho.json is NO LONGER seeded: Honcho was retired fleet-wide on 2026-09-01
# (TM-2029 phase 3) and slice 5 of #1436 disposed every node-local credential.
# Re-seeding a template here would resurrect a credential-shaped file (#1436).
# 2b) Canonical-path rewrite — the settings/hook/skill/command templates use
# /root/.claude as the canonical harness path and /opt/ccc-node as the canonical
# repo checkout. On nodes where either differs (e.g. Termux HOME, or a
# /root/ccc-node checkout like gwakga), rewrite the installed files so
# settings.json hook *command* paths and hook internal defaults
# (${CCC_*:-/root/.claude/...}) resolve, AND so the slash commands that invoke
# repo scripts verbatim (/doctor, /node-status, /security-audit, /agent-cron)
# point at this node's real checkout instead of a nonexistent /opt/ccc-node.
# Repo templates stay canonical; only installed copies are rewritten. Both
# pairs are substituted in a SINGLE non-cascading pass (one regex alternation
# over the original text), so a replacement value is never rescanned — e.g. a
# checkout under a path containing /root/.claude cannot have its freshly
# inserted $SRC corrupted by the harness-dir pair.
# No-op on standard nodes (CLAUDE_DIR == /root/.claude, SRC == /opt/ccc-node).
if [ "$CLAUDE_DIR" != "/root/.claude" ] || [ "$SRC" != "/opt/ccc-node" ]; then
  note "rewrite canonical paths (/opt/ccc-node -> $SRC, /root/.claude -> $CLAUDE_DIR) in installed harness files"
  if [ "$DRY" = 1 ]; then
    render_command rewrite-canonical-paths "/opt/ccc-node" "$SRC" "/root/.claude" "$CLAUDE_DIR"
  else
    rewrite_targets=(
      "$CLAUDE_DIR/settings.json"
      "$CLAUDE_DIR/headless.sh"
      "$CLAUDE_DIR/hooks/ccc_memory_index.py"
      "$CLAUDE_DIR/hooks/ccc_memory_search.py"
      "${installed_hook_scripts[@]}" "${hook_tree_targets[@]}" "${SEEDED[@]}"
    )
    for source_tree in output-styles agents commands; do
      while IFS= read -r -d '' source_file; do
        rewrite_targets+=("$CLAUDE_DIR/$source_tree/${source_file#"$SRC/claude/$source_tree/"}")
      done < <(find "$SRC/claude/$source_tree" -type f -print0)
    done
    # Skills come from the single repo root skills/ (#1393) and land flat in
    # $CLAUDE_DIR/skills, so walk what install_repo_skills_into
    # actually installed instead of re-listing the root here (#1072). Node-local
    # and autosave skills are absent from that list and stay untouched.
    for skill_name in ${CLAUDE_REPO_SKILLS[@]+"${CLAUDE_REPO_SKILLS[@]}"}; do
      [ -d "$CLAUDE_DIR/skills/$skill_name" ] || continue
      while IFS= read -r -d '' source_file; do
        rewrite_targets+=("$source_file")
      done < <(find "$CLAUDE_DIR/skills/$skill_name" -type f -print0)
    done
    # The transform itself lives in scripts/lib/canonical_paths.py because
    # ccc-doctor must apply the IDENTICAL rewrite before comparing installed
    # files against these templates. While this was an inline heredoc, doctor
    # compared byte-exact and reported permanent phantom drift on every
    # non-canonical node (2026-07-30 fleet sweep).
    # One interpreter for the whole set (#1484): the per-file loop started
    # python3 ~130 times on every non-canonical node. `--files-from -` keeps
    # the per-file semantics (first failure => exit 1 => set -e aborts here).
    rewrite_batch=()
    for rewrite_file in "${rewrite_targets[@]}"; do
      [ -f "$rewrite_file" ] || continue
      rewrite_batch+=("$rewrite_file")
    done
    if [ "${#rewrite_batch[@]}" -gt 0 ]; then
      printf '%s\0' "${rewrite_batch[@]}" \
        | python3 "$SRC/scripts/lib/canonical_paths.py" --files-from - \
            "/opt/ccc-node" "$SRC" "/root/.claude" "$CLAUDE_DIR"
    fi
    # Skill copies were hashed before this rewrite touched them — re-record so
    # the manifest matches the bytes on disk. Only the Claude tree needs it:
    # $PIRI_AGENT_DIR/skills is not in rewrite_targets, so those hashes stand.
    refresh_skill_manifest_hashes "$CLAUDE_DIR/skills" "$CLAUDE_DIR/state/repo-skills.manifest" ${CLAUDE_SKILLS_KEPT_NODE_MODIFIED[@]+"${CLAUDE_SKILLS_KEPT_NODE_MODIFIED[@]}"}
    # Same for the flat command/output-style sets: the rewrite edits installed
    # commands (doctor.md, node-status.md embed the checkout path), so without
    # this every rewritten command would read as node-modified and could never
    # be pruned when the repo drops it (#1480).
    refresh_skill_manifest_hashes "$CLAUDE_DIR/commands" "$CLAUDE_DIR/state/repo-commands.manifest"
    refresh_skill_manifest_hashes "$CLAUDE_DIR/output-styles" "$CLAUDE_DIR/state/repo-output-styles.manifest"
  fi
fi

# 2c) Skill-listing budget policy (#2011 A). Runs AFTER settings.json was
# re-rendered (step 1, which carries skillOverrides/skillListingBudgetFraction
# across the render) and after repo skills were installed above, so it sees the
# final settings and skill set. Core + recently used skills keep their listing
# description; the rest get skillOverrides "name-only" (never "off", never
# deleted). Only entries the policy owns are touched; operator entries win.
# Best-effort: a policy failure must never roll back the harness install.
# Opt out per node with CCC_SKILL_LISTING_POLICY=0 or
# $CLAUDE_DIR/skill-listing-policy.disabled. Fill mode (#2748, default off) is
# a per-node opt-in read by the policy itself: $CLAUDE_DIR/skill-listing-policy.fill
# or CCC_SKILL_LISTING_FILL_FRACTION (docs/skill-listing-budget.md). The
# keep-used tier (#2883, default off) is the same kind of per-node opt-in:
# $CLAUDE_DIR/skill-listing-policy.keep-used or CCC_SKILL_LISTING_KEEP_USED_DAYS.
if [ "$DRY" = 1 ]; then
  CCC_CLAUDE_DIR="$CLAUDE_DIR" python3 "$SRC/scripts/ccc-skill-listing-policy.py" plan --summary \
    --core "$SRC/claude/skill-listing-core.txt" 2>&1 | sed 's/^/[dry-run] /' || true
elif ! CCC_CLAUDE_DIR="$CLAUDE_DIR" python3 "$SRC/scripts/ccc-skill-listing-policy.py" apply --quiet \
       --core "$SRC/claude/skill-listing-core.txt"; then
  note "WARNING: skill-listing policy apply failed (settings.json left as rendered); rerun: python3 $CLAUDE_DIR/hooks/ccc-skill-listing-policy.py plan"
fi

# 3) Node-identity substitution — fill <PLACEHOLDER> tokens in the files we just seeded.
# Only freshly-seeded files are touched (existing identity is never rewritten). Tokens for which
# no flag was given are left intact so the manual checklist below still applies to them.
apply_node_identity() {
  local any=0 v
  for v in "$OPT_NODE" "$OPT_DISPLAY" "$OPT_SLOT" "$OPT_FLEET_ROLE" "$OPT_LANG" \
           "$OPT_USER_NAME" "$OPT_USER_GH" "$OPT_USER_TZ" "$OPT_USER_CONTEXT"; do
    [ -n "$v" ] && any=1
  done
  [ "$any" = 1 ] || return 0
  if [ "${#SEEDED[@]}" -eq 0 ]; then
    note "identity flags given but all target files already existed — left untouched"; return 0
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    note "python3 not found — cannot auto-substitute placeholders; edit seeded files by hand"; return 0
  fi
  local f
  for f in "${SEEDED[@]}"; do
    if [ "$DRY" = 1 ]; then echo "[dry-run] substitute provided placeholders in $f"; continue; fi
    NODE_NAME="$OPT_NODE" NODE_DISPLAY_NAME="$OPT_DISPLAY" PHYSICAL_SLOT="$OPT_SLOT" \
    FLEET_ROLE="$OPT_FLEET_ROLE" LANGUAGE="$OPT_LANG" USER_NAME="$OPT_USER_NAME" \
    USER_GH="$OPT_USER_GH" USER_TZ="$OPT_USER_TZ" USER_CONTEXT="$OPT_USER_CONTEXT" \
    python3 - "$f" <<'PY'
import os, sys
path = sys.argv[1]
keys = ["NODE_NAME","NODE_DISPLAY_NAME","PHYSICAL_SLOT","FLEET_ROLE","LANGUAGE",
        "USER_NAME","USER_GH","USER_TZ","USER_CONTEXT"]
with open(path, encoding="utf-8") as fh:
    s = fh.read()
for k in keys:
    val = os.environ.get(k, "")
    if val:
        s = s.replace("<%s>" % k, val)
with open(path, "w", encoding="utf-8") as fh:
    fh.write(s)
PY
    note "applied node identity to $f"
  done
}
apply_node_identity

# 3c) Placeholder-residue warning — a config left with unresolved <TOKEN> placeholders
# silently breaks fail-open consumers. Warn loudly so the operator fills values now.
# (The honcho.json check this banner originally existed for retired with #1436 —
# the template is no longer seeded and disposed credentials are not resurrected.)
warn_placeholder_residue() {
  local f residue found=0
  for f in ${SEEDED[@]+"${SEEDED[@]}"}; do
    [ -f "$f" ] || continue
    case "$(basename "$f")" in
      # Documentation ships literal <NODE>/<USER_PEER>/<PLACEHOLDER> as
      # examples; flagging it on every fresh install buried the signal.
      tools-cheatsheet.md) continue ;;
    esac
    residue="$(grep -hoE '<[A-Z][A-Z0-9_]+>' "$f" 2>/dev/null | sort -u | tr '\n' ' ' || true)"
    [ -n "${residue// /}" ] || continue
    if [ "$found" = 0 ]; then
      printf '\n==> WARNING: unresolved template placeholders detected:\n'
      found=1
    fi
    printf '      %s : %s\n' "$f" "$residue"
  done
  if [ "$found" = 1 ]; then
    cat <<'WEOF'
    Unresolved <PLACEHOLDER> values in seeded configs break their fail-open
    consumers silently. Fill in real values before relying on those paths.
WEOF
  fi
}
warn_placeholder_residue

# GitHub transport policy: Codex's OpenAI-curated GitHub plugin carries a
# connector-first skill, while ccc-node standardizes on the node-local `gh`
# identity. Persist the supported per-plugin toggle without re-rendering the
# rest of config.toml. The helper is fail-closed and atomic; it never prints
# config contents or follows a config symlink.
run python3 "$SRC/scripts/ccc_codex_github_policy.py" apply --codex-home "$CODEX_DIR"
note "Codex GitHub transport pinned to local gh CLI (plugin disabled)"

# Repo-shipped Codex skills are installed through a separate fail-closed
# transaction. The provisioner preflights every target before mutating any,
# distinguishes ccc-managed provenance from user-authored skills, and rolls the
# whole set back on a partial update. Plan mode is genuinely read-only and
# reports only skill names/actions, never skill bodies.
if [ "$DRY" = 1 ]; then
  python3 "$SRC/scripts/ccc_codex_skills.py" plan \
    --repo-root "$SRC" --codex-home "$CODEX_DIR"
else
  python3 "$SRC/scripts/ccc_codex_skills.py" apply \
    --repo-root "$SRC" --codex-home "$CODEX_DIR"
fi
note "Codex managed skills reconciled from compatibility catalog"

# Reconcile only an already-installed, recognizably ccc-generated bridge unit.
# service-systemd.sh renders the canonical bytes, leaves an identical file
# untouched, and on drift performs only an atomic main-unit replacement plus
# daemon-reload. It never restarts/enables/starts/stops the bridge, so an active
# request is not interrupted and an operator-stopped unit remains stopped.
# Bespoke units are left for explicit normalization; node-local systemd policy
# belongs in <unit>.d/*.conf drop-ins, not copied legacy main-unit lines.
#
# It also refuses to RELOCATE: if the installed unit boots from a different
# checkout than this one, it warns and leaves the unit alone (#842). Without
# that, running setup.sh inside a PR/issue work tree would silently repoint the
# node's live bridge at unreviewed code — which is how seoseo came to serve from
# /work/agent-codebench/ccc-node-pr833 on 2026-08-01. Reclaiming a unit that has
# already been taken over is deliberate and stays a separate, explicit step:
#   <canonical checkout>/bridge/service-systemd.sh reconcile --allow-relocate
#
# Owner mismatch (#2323): when CCC_SETUP_ALLOW_OWNER_MISMATCH=1 let a run by a
# non-owner through, the bridge unit belongs to the checkout owner's account,
# so it is not reconciled from here (see _ccc_checkout_owner_guard).
if _ccc_skip_owner_side_effects; then
  note "bridge systemd unit reconcile skipped: owner mismatch ($OWNER_MISMATCH_DESC) — the unit belongs to the checkout owner's bridge. Run setup.sh as the checkout owner (or: bridge/service-systemd.sh reconcile as that account); CCC_SETUP_ALLOW_OWNER_MISMATCH_SHARED_SIDE_EFFECTS=1 forces it (#2323)"
elif [ "$DRY" = 1 ]; then
  bash "$SRC/bridge/service-systemd.sh" reconcile --dry-run
  note "Existing ccc-telegram-bridge systemd unit checked against the canonical renderer"
else
  bash "$SRC/bridge/service-systemd.sh" reconcile
  note "Existing ccc-telegram-bridge systemd unit checked against the canonical renderer"
fi

# Managed-checkout guard hook (#1328): install a post-checkout warning into the
# managed checkout's .git/hooks so creating/switching to a non-main branch here
# is announced AT THE MOMENT it happens, instead of the node silently freezing
# its harness updates until someone notices. Installs ONLY when THIS checkout is
# the one self-update manages (same resolution order: env > self-update.repo >
# this checkout) and is a normal checkout, never a dev worktree or a secondary
# clone — matching CONTRIBUTING.md's worktree discipline. An existing
# post-checkout hook without our marker is left untouched (never clobbered);
# a marker hook is updated in place. Warn-only: CCC_MANAGED_CHECKOUT_GUARD=0
# silences the installed hook.
#
# Termux shebang handling (#1950) lives in install_termux_exec(), defined next
# to atomic_install() so earlier hook installs (#3033) can use it too.

GUARD_SRC="$SRC/scripts/git-hooks/managed-checkout-guard"
if [ -n "${CCC_SELF_UPDATE_REPO:-}" ]; then
  MANAGED_REPO="$CCC_SELF_UPDATE_REPO"
elif [ -f "$CLAUDE_DIR/self-update.repo" ]; then
  MANAGED_REPO="$(head -1 "$CLAUDE_DIR/self-update.repo" | tr -d '[:space:]')"
else
  MANAGED_REPO="$(cd "$SRC" 2>/dev/null && pwd)"
fi
SRC_ABS="$(cd "$SRC" && pwd)"
src_gitdir="$(cd "$SRC" && git rev-parse --git-dir 2>/dev/null || true)"
src_commondir="$(cd "$SRC" && git rev-parse --git-common-dir 2>/dev/null || true)"
if [ "$MANAGED_REPO" != "$SRC_ABS" ] || [ ! -d "$SRC/.git" ]; then
  note "managed-checkout guard: this checkout is not the self-update managed repo ($MANAGED_REPO) — skipped"
elif _ccc_skip_owner_side_effects; then
  # #2323: hooks written by a non-owner would land as foreign-owned files in
  # the owner's .git/hooks (the #1426 regression path).
  note "managed-checkout guard: .git/hooks install skipped: owner mismatch ($OWNER_MISMATCH_DESC) — hooks written now would be owned by the wrong account. Run setup.sh as the checkout owner to install them; CCC_SETUP_ALLOW_OWNER_MISMATCH_SHARED_SIDE_EFFECTS=1 forces it (#2323)"
elif [ -z "$src_gitdir" ] || [ "$src_gitdir" != "$src_commondir" ]; then
  note "managed-checkout guard: running from a linked worktree/bare checkout — skipped (install from the managed checkout)"
elif [ ! -f "$GUARD_SRC" ]; then
  echo "ERROR: managed-checkout guard source missing: $GUARD_SRC" >&2
  exit 2
else
  # #1397 A: the same guard is installed twice — post-checkout warns, pre-commit
  # refuses commits on a stray branch (CCC_MANAGED_CHECKOUT_GUARD=warn relaxes).
  for guard_name in post-checkout pre-commit; do
    GUARD_HOOK="$MANAGED_REPO/.git/hooks/$guard_name"
    if [ -f "$GUARD_HOOK" ] && ! grep -q 'ccc-node:managed-checkout-guard' "$GUARD_HOOK"; then
      note "managed-checkout guard: existing $GUARD_HOOK is not ours — left untouched"
    elif [ "$DRY" = 1 ]; then
      note "would install managed-checkout guard -> $GUARD_HOOK"
    else
      run install_termux_exec "$GUARD_SRC" "$GUARD_HOOK"
      run chmod 755 "$GUARD_HOOK"
      note "managed-checkout guard installed -> $GUARD_HOOK ($guard_name; CCC_MANAGED_CHECKOUT_GUARD=0 disables, =warn keeps pre-commit advisory)"
    fi
  done
fi

# family-skills / family-ops MCP registration (#2011 D, #1678). The in-repo
# stdlib servers are local, secret-free and network-free, yet only the optional
# manual `claude/mcp-setup.sh` registered them, so nodes installed or updated
# without that step (seen 2026-09-27) never saw mcp__family-skills__*. Register
# them here in mcp-setup.sh's --family-only mode: an identical registration is
# left untouched (no ~/.claude.json rewrite), a stale path is re-added. Only from
# the self-update managed checkout, never a dev worktree or secondary clone —
# the user-scope server path must not be repointed at unreviewed code (#842).
# Non-fatal; CCC_SETUP_FAMILY_MCP=0 opts out. The networked/keyed servers
# (searxng, context7, firecrawl) and family-wiki stay manual to register; only
# the launch of already-registered web servers is refreshed below (#2315).
if [ "${CCC_SETUP_FAMILY_MCP:-1}" = "0" ]; then
  note "family MCP registration: disabled (CCC_SETUP_FAMILY_MCP=0)"
elif [ "$MANAGED_REPO" != "$SRC_ABS" ] || [ ! -d "$SRC/.git" ] \
  || [ -z "$src_gitdir" ] || [ "$src_gitdir" != "$src_commondir" ]; then
  note "family MCP registration: not the self-update managed checkout — skipped"
elif ! command -v claude >/dev/null 2>&1; then
  note "family MCP registration: claude CLI not on PATH — skipped"
elif [ "$DRY" = 1 ]; then
  note "would register family-skills + family-ops MCP (claude/mcp-setup.sh --family-only)"
elif bash "$SRC/claude/mcp-setup.sh" --family-only; then
  note "family-skills + family-ops MCP registered (user scope)"
else
  note "WARNING: family MCP registration failed — re-run: $SRC/claude/mcp-setup.sh --family-only"
fi

# Web MCP launch refresh (#2315). The networked/keyed servers above stay
# opt-in, but a change to how mcp-setup.sh launches them (#2300: `npx -y` ->
# global install + `node <cli>`) never reached nodes that registered them
# earlier, so each session kept a resident `npm exec` wrapper. --web-launch-only
# re-registers only servers ALREADY at user scope whose launch differs from the
# current global install, keeping their env (Firecrawl key) verbatim and never
# printing it; it adds no server, installs nothing and runs no health check.
# Same managed-checkout guard as the family block. Non-fatal;
# CCC_SETUP_WEB_MCP_LAUNCH=0 opts out.
if [ "${CCC_SETUP_WEB_MCP_LAUNCH:-1}" = "0" ]; then
  note "web MCP launch refresh: disabled (CCC_SETUP_WEB_MCP_LAUNCH=0)"
elif [ "$MANAGED_REPO" != "$SRC_ABS" ] || [ ! -d "$SRC/.git" ] \
  || [ -z "$src_gitdir" ] || [ "$src_gitdir" != "$src_commondir" ]; then
  note "web MCP launch refresh: not the self-update managed checkout — skipped"
elif ! command -v claude >/dev/null 2>&1; then
  note "web MCP launch refresh: claude CLI not on PATH — skipped"
elif [ "$DRY" = 1 ]; then
  note "would refresh registered web MCP launch commands (claude/mcp-setup.sh --web-launch-only)"
elif bash "$SRC/claude/mcp-setup.sh" --web-launch-only; then
  note "web MCP launch registrations checked (user scope)"
else
  note "WARNING: web MCP launch refresh failed — re-run: $SRC/claude/mcp-setup.sh --web-launch-only"
fi

# Codex web MCP launch refresh (#2543): the Codex counterpart of the block
# above. setup.sh never renders ~/.codex/config.toml, so a [mcp_servers.*]
# entry registered as `npx -y <pkg>` stayed there. codex/mcp-launch-refresh.py
# rewrites only harness-shaped searxng/firecrawl/context7 blocks to
# `node <global cli>` when the runtime user's global install exists (two lines
# per block, tomllib-verified, backup under state/backups, rollback on
# mismatch); it adds no server, installs nothing and never prints config or env
# values. Same opt-out and managed-checkout guard as above; non-fatal.
if [ "${CCC_SETUP_WEB_MCP_LAUNCH:-1}" = "0" ]; then
  note "Codex web MCP launch refresh: disabled (CCC_SETUP_WEB_MCP_LAUNCH=0)"
elif [ ! -f "$CODEX_DIR/config.toml" ]; then
  note "Codex web MCP launch refresh: no $CODEX_DIR/config.toml — skipped"
elif [ "$MANAGED_REPO" != "$SRC_ABS" ] || [ ! -d "$SRC/.git" ] \
  || [ -z "$src_gitdir" ] || [ "$src_gitdir" != "$src_commondir" ]; then
  note "Codex web MCP launch refresh: not the self-update managed checkout — skipped"
elif [ "$DRY" = 1 ]; then
  python3 "$SRC/codex/mcp-launch-refresh.py" --dry-run --codex-home "$CODEX_DIR" \
    --backup-dir "$CLAUDE_DIR/state/backups" \
    || note "WARNING: Codex web MCP launch dry-run failed (config.toml left untouched)"
elif python3 "$SRC/codex/mcp-launch-refresh.py" --codex-home "$CODEX_DIR" \
    --backup-dir "$CLAUDE_DIR/state/backups"; then
  note "Codex web MCP launch registrations checked ($CODEX_DIR/config.toml)"
else
  note "WARNING: Codex web MCP launch refresh failed (config.toml left untouched) — re-run: python3 $SRC/codex/mcp-launch-refresh.py"
fi

# #968: Termux/Android hash-locked installs may need to build packages from
# source (cryptography 50 has no Android wheel -> maturin -> Rust). A missing
# toolchain killed the daegyo bridge on 2026-08-06 and the prerequisite lived
# only in prose. Ensure it here so it is a setup-managed property; when the
# install cannot run, say so loudly with the exact pkg line.
# (IS_TERMUX is computed above, before the managed-checkout guard install.)
if [ "$IS_TERMUX" = 1 ]; then
  if command -v cargo >/dev/null 2>&1; then
    note "Termux Rust toolchain present ($(cargo --version 2>/dev/null | head -1))"
  elif [ "$DRY" = 1 ]; then
    echo "[dry-run] pkg install -y rust rust-std-aarch64-linux-android"
  elif command -v pkg >/dev/null 2>&1; then
    if pkg install -y rust rust-std-aarch64-linux-android; then
      note "installed Termux Rust toolchain (rust + rust-std-aarch64-linux-android)"
    else
      note "WARNING: Rust toolchain install failed — hash-locked dependency builds (e.g. cryptography via maturin) will fail. Run: pkg install -y rust rust-std-aarch64-linux-android"
    fi
  else
    note "WARNING: pkg not found — install the Rust toolchain manually: pkg install -y rust rust-std-aarch64-linux-android"
  fi
fi

cat <<'EOF'

==> Done. Follow-up checklist (do these manually):
  1. Edit ~/.claude/CLAUDE.md          — replace any remaining <PLACEHOLDER> with this node's identity/user.
                                         (Pass --node/--display/--slot/--user-* to setup.sh to pre-fill these.)
  2. Edit ~/.claude/memories/MEMORY.md — node-specific durable facts (NO raw secrets).
  3. Edit ~/.claude/memories/USER.md   — who you work for + preferences.
  4. Install wiki-agent at $WIKI_AGENT_BIN (canonical: jinwon-int/wiki-agent).
  5. Auth GitHub:  gh auth login   (or place token per node policy; never commit it).
  6. Start a fresh Claude Code session and confirm the SessionStart snapshot injects.
  7. (Optional) MCP tool servers: ./claude/mcp-setup.sh
     Registers searxng (explicit Tailnet fallback) + context7 (docs) + firecrawl
     (search + scrape; key read from ~/.hermes/.env) + family-wiki (when
     wiki-agent is installed). family-skills + family-ops are already
     registered by this setup run from the managed checkout. Idempotent; tool
     perms pre-allowed in settings.json.
  8. (Optional) Telegram bridge: cd bridge && cp .env.example .env && edit, then
     ./start.sh --path $BRIDGE_DEFAULT_PATH -d   (daemon-supervised). See bridge/README.md.
     Linux reboot-persistence: ./start.sh --path $BRIDGE_DEFAULT_PATH --install-systemd   (systemd unit).
  9. (Optional) Keep the memory snapshot warm on idle nodes:
     ./scripts/install-memory-refresh-cron.sh --apply   (cron runs refresh-memory.sh; dry-run by default).
  10. (Optional Codex) Keep CCC_CODEX_CLI_PATH on ~/.claude/hooks/ccc-codex,
      set CCC_CODEX_REAL_CLI_PATH only for a non-PATH binary, and require
      `ccc-memory-check.sh --json` to report `.codex.status == "ready"`.
  11. (Optional Piri) Point CCC_PIRI_CLI_PATH at ~/.claude/hooks/ccc-piri and
      CCC_PIRI_REAL_CLI_PATH at the real Piri CLI so every node-global Piri
      launch materializes the same memory snapshot into the Piri global
      context file first.

Secrets that are intentionally NOT installed by this script:
  - ~/.claude/.credentials.json   (Claude OAuth — created on `claude` login)
  - GitHub token                  (gh auth login)
EOF

printf '\nResolved path configuration (override with CCC_* env vars; no secrets printed):\n'
printf '  - CCC_CLAUDE_DIR=%s\n' "$CLAUDE_DIR"
printf '  - CLAUDE.md=%s/CLAUDE.md\n' "$CLAUDE_DIR"
printf '  - CCC_HERMES_DIR=%s\n' "$HERMES_ROOT"
printf '  - CCC_WIKI_AGENT_BIN=%s\n' "$WIKI_AGENT_BIN"
printf '  - CCC_BRIDGE_DEFAULT_PATH=%s\n' "$BRIDGE_DEFAULT_PATH"
printf '  - CCC_CODEX_CLI_PATH=%s/hooks/ccc-codex\n' "$CLAUDE_DIR"
printf '  - CCC_CODEX_MEMORY_MATERIALIZER_PATH=%s/hooks/ccc_codex_memory.py\n' "$CLAUDE_DIR"
printf '  - CCC_PIRI_CLI_PATH=%s/hooks/ccc-piri\n' "$CLAUDE_DIR"
printf '  - CODEX_HOME=%s (GitHub plugin disabled; gh CLI-first)\n' "$CODEX_DIR"
printf '  - Codex managed skills=%s/skills (catalog: codex/compatibility.json)\n' "$CODEX_DIR"
printf '  - bridge command=./start.sh --path %s -d\n' "$BRIDGE_DEFAULT_PATH"

SETUP_TXN_ACTIVE=0
