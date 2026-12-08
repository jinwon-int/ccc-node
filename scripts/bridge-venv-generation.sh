#!/usr/bin/env bash
# bridge-venv-generation.sh — build the bridge virtualenv for the checkout's
# dependency lock NEXT TO the serving one and switch `bridge/venv` to it (#3069).
#
# Why: on systemd nodes the bridge unit starts `<checkout>/bridge/venv/bin/python
# -m telegram_bot` directly. Dependencies are only synced by `bridge/start.sh`
# (`sync_dependencies`), which those units never run, and `ccc-self-update.sh`
# fast-forwards the checkout and restarts services without a package step. So a
# `requirements.lock.txt` change never reached the venv: on 2026-12-08 nine of
# ten server nodes still ran the packages installed on 2026-10-12, five lock
# regenerations behind, while CI tested the current lock.
#
# This script is meant as the self-update `prepare-cmd` on such nodes (runs after
# setup.sh and before any restart; a non-zero exit skips the restart and the
# previous environment keeps serving — ccc-self-update.sh exit 15):
#
#   printf 'exec bash %s/scripts/bridge-venv-generation.sh\n' "<checkout>" \
#     > ~/.claude/self-update.prepare-cmd
#
# What it does:
#   1. key = sha256(requirements.txt, requirements.lock.txt, pyproject.toml,
#      base Python major.minor), first 12 hex digits.
#   2. `bridge/venv` already points at a ready `bridge/venvs/<key>` -> exit 0
#      (a tick whose lock did not change costs well under a second).
#   3. Otherwise build `bridge/venvs/<key>`: `python -m venv`, then
#      `bridge/dependency_bootstrap.py` (the same hash-locked install start.sh
#      uses; always LOCKED here). The serving venv is not touched, so a failed
#      or interrupted install cannot break the running bridge.
#   4. Verify the new venv: `pip check` and an import smoke of the bridge
#      package. Only then write `<gen>/.ready`.
#   5. Switch: `bridge/venv` becomes a symlink to the generation (atomic rename
#      of a temp symlink). On the first run the real `bridge/venv` directory is
#      moved to `bridge/venvs/legacy-<UTC date>` first. The previous target is
#      recorded in `bridge/venv.prev`. Unit files keep their ExecStart path.
#   6. Prune: keep the current and the previous generation, remove the rest.
#   The restart is NOT done here — self-update restarts the services next.
#
# Between the switch and the restart the running bridge still holds the old
# packages in memory; a module it imports lazily in that window would come from
# the new venv. Self-update restarts right after the prepare step, so the window
# is the restart latency, not the install time (the in-place install this
# replaces had the whole install as its window).
#
# Other modes:
#   --status     print the serving target, its key, and the key the checkout wants
#   --rollback   point `bridge/venv` back at the target recorded in venv.prev
#                (restart the bridge yourself afterwards)
#
# Exit codes: 0 ok / nothing to do, 2 usage or unsupported host, 10 build
# failed, 11 verification failed, 12 switch failed, 13 another run holds the lock.
#
# Environment:
#   CCC_SELF_UPDATE_REPO_DIR   checkout (set by self-update); --repo overrides
#   CCC_BRIDGE_VENV_KEEP       generations to keep besides the current one (default 1)
#   CCC_BRIDGE_VENV_PYTHON     base interpreter (default: the serving venv's base, else python3)
# Test seams (not for operators): CCC_BRIDGE_VENV_BOOTSTRAP, CCC_BRIDGE_VENV_SMOKE,
#   CCC_BRIDGE_VENV_PIP_CHECK=0, CCC_BRIDGE_VENV_ALLOW_TERMUX=1.
set -euo pipefail

say() { printf 'bridge-venv-generation: %s\n' "$*"; }
die() { local code="$1"; shift; printf 'bridge-venv-generation: %s\n' "$*" >&2; exit "$code"; }

MODE=build
REPO="${CCC_SELF_UPDATE_REPO_DIR:-}"
while [ $# -gt 0 ]; do
  case "$1" in
    --repo) [ $# -ge 2 ] || die 2 "--repo needs a directory"; REPO="$2"; shift 2 ;;
    --status) MODE=status; shift ;;
    --rollback) MODE=rollback; shift ;;
    -h|--help) sed -n '2,57p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die 2 "unknown argument: $1" ;;
  esac
done
[ -n "$REPO" ] || REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BRIDGE="$REPO/bridge"
VENV="$BRIDGE/venv"
GENS="$BRIDGE/venvs"
PREV_FILE="$BRIDGE/venv.prev"
[ -f "$BRIDGE/requirements.lock.txt" ] || die 2 "no bridge/requirements.lock.txt under $REPO"

if [ "${CCC_BRIDGE_VENV_ALLOW_TERMUX:-0}" != 1 ] && { [ -n "${TERMUX_VERSION:-}" ] || [[ "${PREFIX:-}" == *"/com.termux/"* ]]; }; then
  die 2 "Termux runs prepared generations; use scripts/termux-prepare-generation.sh"
fi

base_python() {
  if [ -n "${CCC_BRIDGE_VENV_PYTHON:-}" ]; then printf '%s' "$CCC_BRIDGE_VENV_PYTHON"; return 0; fi
  local home=""
  if [ -f "$VENV/pyvenv.cfg" ]; then
    home="$(sed -n 's/^home *= *//p' "$VENV/pyvenv.cfg" | head -n 1)"
  fi
  if [ -n "$home" ] && [ -x "$home/python3" ]; then printf '%s' "$home/python3"; return 0; fi
  command -v python3
}

wanted_key() { # <base python>
  local py="$1" version
  version="$("$py" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
  {
    for f in requirements.txt requirements.lock.txt pyproject.toml; do
      if [ -f "$BRIDGE/$f" ]; then cat "$BRIDGE/$f"; else printf '<absent>'; fi
      printf '\0'
    done
    printf 'python=%s' "$version"
  } | sha256sum | cut -c1-12
}

serving_target() { # prints the generation dir `venv` points at, or nothing
  [ -L "$VENV" ] || return 0
  local target
  target="$(readlink "$VENV")"
  case "$target" in /*) ;; *) target="$BRIDGE/$target" ;; esac
  printf '%s' "$target"
}

switch_to() { # <generation dir>
  local gen="$1" current legacy="" tmp="$BRIDGE/.venv.switch.$$"
  current="$(serving_target)"
  rm -f "$tmp"
  ln -s "venvs/$(basename "$gen")" "$tmp" || return 1
  if [ -e "$VENV" ] && [ ! -L "$VENV" ]; then
    # First run: the real directory steps aside, then the symlink takes its name.
    legacy="$GENS/legacy-$(date -u +%Y%m%dT%H%M%SZ)"
    mv "$VENV" "$legacy" || { rm -f "$tmp"; return 1; }
    current="$legacy"
  fi
  if ! mv -T "$tmp" "$VENV"; then
    rm -f "$tmp"
    # Never leave the node without bridge/venv: put the directory back.
    if [ -n "$legacy" ] && [ ! -e "$VENV" ]; then mv "$legacy" "$VENV" || :; fi
    return 1
  fi
  if [ -n "$current" ] && [ "$current" != "$gen" ]; then
    printf '%s\n' "$current" > "$PREV_FILE.tmp.$$" && mv "$PREV_FILE.tmp.$$" "$PREV_FILE"
  fi
}

prune() { # keep the serving generation, venv.prev, and nothing else
  local keep="${CCC_BRIDGE_VENV_KEEP:-1}" current prev dir kept=0
  current="$(serving_target)"
  prev="$(head -n 1 "$PREV_FILE" 2>/dev/null || :)"
  for dir in "$GENS"/*/; do
    [ -d "$dir" ] || continue
    dir="${dir%/}"
    [ "$dir" = "$current" ] && continue
    if [ "$dir" = "$prev" ] && [ "$kept" -lt "$keep" ]; then kept=$((kept + 1)); continue; fi
    case "$(basename "$dir")" in .*) continue ;; esac
    rm -rf -- "$dir" && say "pruned $(basename "$dir")"
  done
}

PY="$(base_python)" || die 2 "no python3 interpreter found"
KEY="$(wanted_key "$PY")"
GEN="$GENS/$KEY"

if [ "$MODE" = status ]; then
  target="$(serving_target)"
  say "wanted $KEY"
  if [ -n "$target" ]; then
    say "serving $(basename "$target")$([ -f "$target/.ready" ] && echo ' (ready)' || echo ' (no .ready marker)')"
  elif [ -d "$VENV" ]; then
    say "serving in-place venv (not a generation yet)"
  else
    say "serving none (bridge/venv missing)"
  fi
  [ -f "$PREV_FILE" ] && say "previous $(basename "$(head -n 1 "$PREV_FILE")")"
  exit 0
fi

mkdir -p "$GENS"
exec 9>"$GENS/.lock"
flock -n 9 || die 13 "another run holds $GENS/.lock"

if [ "$MODE" = rollback ]; then
  prev="$(head -n 1 "$PREV_FILE" 2>/dev/null || :)"
  if [ -z "$prev" ] || [ ! -x "$prev/bin/python" ]; then
    die 12 "no usable previous generation recorded in venv.prev"
  fi
  switch_to "$prev" || die 12 "could not repoint bridge/venv"
  say "rolled back to $(basename "$prev"); restart the bridge to load it"
  exit 0
fi

if [ "$(serving_target)" = "$GEN" ] && [ -f "$GEN/.ready" ]; then
  say "current $KEY (lock unchanged)"
  exit 0
fi

if [ ! -f "$GEN/.ready" ]; then
  rm -rf -- "$GEN"   # an interrupted earlier build is not reused
  say "building $KEY with $PY"
  "$PY" -m venv "$GEN" || { rm -rf -- "$GEN"; die 10 "python -m venv failed"; }
  BOOTSTRAP="${CCC_BRIDGE_VENV_BOOTSTRAP:-$BRIDGE/dependency_bootstrap.py}"
  # --project-env names a file that does not exist: the install mode stays LOCKED
  # whatever an operator's .env says about CCC_DEPS_UNLOCKED.
  if ! "$GEN/bin/python" "$BOOTSTRAP" --bridge-dir "$BRIDGE" --venv-dir "$GEN" \
      --project-env "$GEN/.no-project-env" "--process-unlocked="; then
    rm -rf -- "$GEN"
    die 10 "dependency install failed; the serving venv is unchanged"
  fi
  if [ "${CCC_BRIDGE_VENV_PIP_CHECK:-1}" = 1 ] && ! "$GEN/bin/python" -m pip check >/dev/null 2>"$GEN/.pip-check.err"; then
    head -n 5 "$GEN/.pip-check.err" >&2 || :
    rm -rf -- "$GEN"
    die 11 "pip check failed; the serving venv is unchanged"
  fi
  if ! "$GEN/bin/python" -I -c "${CCC_BRIDGE_VENV_SMOKE:-import telegram_bot}" >/dev/null 2>"$GEN/.smoke.err"; then
    head -n 5 "$GEN/.smoke.err" >&2 || :
    rm -rf -- "$GEN"
    die 11 "import smoke failed; the serving venv is unchanged"
  fi
  rm -f "$GEN/.pip-check.err" "$GEN/.smoke.err"
  printf 'key=%s\nbuilt=%s\npython=%s\n' "$KEY" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$PY" > "$GEN/.ready"
fi

switch_to "$GEN" || die 12 "could not repoint bridge/venv; the serving venv is unchanged"
say "switched bridge/venv -> venvs/$KEY (previous: $(basename "$(head -n 1 "$PREV_FILE" 2>/dev/null || echo none)"))"
prune
exit 0
