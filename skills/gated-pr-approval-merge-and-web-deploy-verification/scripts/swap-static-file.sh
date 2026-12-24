#!/usr/bin/env bash
# Swap one existing live static file to its merged version. Includes a
# live-path guard, a drift check, a restricted backup, a syntax check, an
# atomic rename, verification, and rollback. Never restarts, reloads, or
# purges anything. Requires GNU coreutils (stat -c, mktemp -p --suffix).
#
# Usage: swap-static-file.sh LIVE PARENT MERGED BACKUP_DIR
#   LIVE        absolute path of the file the web server serves; must be an
#               existing regular file with one link, not a symlink
#   PARENT      file extracted with: git show MERGE^1:REPO_PATH (pre-PR base)
#   MERGED      file extracted with: git show MERGE:REPO_PATH
#   BACKUP_DIR  restricted backup directory (created with mode 700)
# Files that the PR adds or deletes are out of scope (exit 2).
# Environment:
#   CHECK_CMD   syntax check command; the file path is appended as the last
#               argument. The default is chosen from the file extension.
#               For .js the default (node --check) is first probed with a
#               broken ES module; if Node accepts it, the run stops (exit 20)
#               until CHECK_CMD is set explicitly.
#               Set CHECK_CMD=none only for types that have no checker.
#   DRY_RUN=1   run the guards, drift and syntax checks, print the plan,
#               change nothing.
# Exit codes:
#   0 swapped and verified (dry run: checks passed)
#   2 usage error or missing file   3 already deployed   4 file not changed by PR
#   10 drift                 11 live changed during backup or staging
#   12 staging failed        13 LIVE is a symlink or has multiple hard links
#   20 syntax check failed, no checker, or the default .js checker is blind
#      to ES modules on this Node
#   30 post-swap mismatch, rolled back to parent
#   31 rollback not verified, manual action needed
set -euo pipefail

if [ $# -ne 4 ]; then
  echo "usage: $0 LIVE PARENT MERGED BACKUP_DIR" >&2
  exit 2
fi
LIVE=$1
PARENT=$2
MERGED=$3
BACKUP_DIR=$4

# Live-path guard: a rename over a symlink replaces the link, not its target.
if [ -L "$LIVE" ]; then
  echo "LIVE is a symlink; mv would replace the link, not its target." >&2
  echo "Resolve it with readlink -f, confirm the server reads the target, and pass that path." >&2
  exit 13
fi
for f in "$LIVE" "$PARENT" "$MERGED"; do
  [ -f "$f" ] || { echo "missing file: $f (files added or deleted by the PR are out of scope)" >&2; exit 2; }
done
links=$(stat -c %h "$LIVE")
if [ "$links" -ne 1 ]; then
  echo "LIVE has $links hard links; a rename would leave the other names serving old content." >&2
  exit 13
fi

h() { sha256sum "$1" | cut -d' ' -f1; }
log() { printf '%s %s\n' "$(date -u +%H:%M:%SZ)" "$*"; }

live_dir=$(dirname "$LIVE")
base=$(basename "$LIVE")
parent_hash=$(h "$PARENT")
merged_hash=$(h "$MERGED")
live_hash=$(h "$LIVE")
log "parent sha256 $parent_hash"
log "merged sha256 $merged_hash"
log "live   sha256 $live_hash"

work=$(mktemp -d)
stage=""
cleanup() {
  rm -rf "$work"
  if [ -n "$stage" ]; then rm -f "$stage"; fi
}
trap cleanup EXIT

# Drift check
if [ "$parent_hash" = "$merged_hash" ]; then
  log "PR does not change this file; nothing to deploy"
  exit 4
fi
if [ "$live_hash" = "$merged_hash" ]; then
  log "live already equals merged; no-op"
  exit 3
fi
if [ "$live_hash" != "$parent_hash" ]; then
  log "DRIFT: live matches neither parent nor merged; not overwriting"
  log "(an earlier landed PR touching this file may be undeployed)"
  diff -u "$PARENT" "$LIVE" | head -n 40 >&2 || true
  exit 10
fi

# Syntax check on the exact bytes that will be served, in a private temp dir
pick_check() {
  case "$1" in
    *.js|*.cjs|*.mjs) echo "node --check" ;;
    *.json|*.webmanifest) echo "python3 -I -m json.tool" ;;
    *.svg|*.xml) echo "xmllint --noout" ;;
    *) echo "" ;;
  esac
}
check=${CHECK_CMD:-$(pick_check "$base")}
if [ -z "$check" ]; then
  log "no default checker for $base; set CHECK_CMD, or CHECK_CMD=none with a reason"
  exit 20
fi
cp "$MERGED" "$work/$base"
# Self-probe the default .js checker. Some Node releases (observed: v22.24.0)
# exit 0 on `node --check x.js` for a broken ES module, so the default would
# pass any browser module saved as .js. If a known-broken module passes, stop
# and require an explicit CHECK_CMD (references/syntax-checks.md).
if [ -z "${CHECK_CMD:-}" ] && [ "${base##*.}" = "js" ]; then
  mkdir "$work/esm-probe"
  printf 'export const probe = ;\n' > "$work/esm-probe/probe.js"
  if node --check "$work/esm-probe/probe.js" >/dev/null 2>&1; then
    log "default checker is blind to ES modules: node --check accepted a broken module (node $(node --version 2>/dev/null || echo '?'))"
    log "set CHECK_CMD: scripts/check-esm-module.sh for a module, node --check for a classic script (see references/syntax-checks.md)"
    exit 20
  fi
fi
if [ "$check" = "none" ]; then
  log "syntax check skipped (CHECK_CMD=none); record the reason in the report"
else
  log "syntax check: $check"
  # Word splitting of $check is intentional.
  # shellcheck disable=SC2086
  if ! $check "$work/$base" >/dev/null; then
    log "syntax check FAILED; live file untouched"
    exit 20
  fi
  log "syntax check passed"
fi

ts=$(date -u +%Y%m%dT%H%M%SZ)
backup="$BACKUP_DIR/$base.$ts"
if [ "${DRY_RUN:-0}" = "1" ]; then
  log "DRY RUN: would back up to $backup and atomically replace $LIVE"
  exit 0
fi

# Backup (restricted)
install -d -m 700 "$BACKUP_DIR"
install -m 600 "$LIVE" "$backup"
if [ "$(h "$backup")" != "$live_hash" ]; then
  log "backup hash differs from live; live changed during backup; stopping"
  exit 11
fi
log "backup written: $backup"

# Stage in the same directory as LIVE so the rename is atomic.
# The temp file is hidden (.swap.XXXXXX.<name>) and removed on any exit.
orig_mode=$(stat -c %a "$LIVE")
orig_owner=$(stat -c %u:%g "$LIVE")
place_copy() {
  # place_copy SRC PREFIX: copy SRC to a temp file beside LIVE with LIVE's mode/owner
  stage=$(mktemp -p "$live_dir" --suffix=".$base" "$2.XXXXXX") || return 1
  cp "$1" "$stage" || return 1
  chmod "$orig_mode" "$stage" || return 1
  chown "$orig_owner" "$stage" 2>/dev/null || log "WARN: could not set owner $orig_owner"
}
if ! place_copy "$work/$base" .swap; then
  log "staging copy failed; live untouched"
  exit 12
fi
if [ "$(h "$stage")" != "$merged_hash" ]; then
  log "staged copy hash mismatch; live untouched"
  exit 12
fi
if [ "$(h "$LIVE")" != "$live_hash" ]; then
  log "live changed since backup (concurrent writer?); not swapping"
  exit 11
fi

# Atomic replace
mv -f "$stage" "$LIVE"
stage=""

# Verify
new_hash=$(h "$LIVE")
if [ "$new_hash" = "$merged_hash" ]; then
  log "OK: live equals merged; backup $backup"
  exit 0
fi

# Rollback
log "MISMATCH after swap: live $new_hash, expected $merged_hash; rolling back"
install -m 600 "$LIVE" "$backup.unexpected" || log "WARN: could not save unexpected content"
if place_copy "$backup" .rollback && mv -f "$stage" "$LIVE"; then
  stage=""
  if [ "$(h "$LIVE")" = "$parent_hash" ]; then
    log "rolled back; live equals parent; unexpected content saved to $backup.unexpected"
    exit 30
  fi
fi
log "ROLLBACK NOT VERIFIED: restore manually from $backup and verify against parent"
exit 31
