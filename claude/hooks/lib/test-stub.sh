#!/usr/bin/env bash
# Shared test helpers — allocate private fixture roots and write executable
# stubs without ever truncating an unverified destination.
#
# Termux/Android has no /usr/bin/env, so a stub written with `#!/usr/bin/env bash`
# fails to exec; PATH then falls through to the REAL binary (the real
# `claude`/`curl`/`setsid`), which blocks on stdin/network and the hermetic test
# mass-fails (#472). Resolve the actual bash interpreter at write time so the
# stub execs on every platform (Termux, VPS, macOS).
#
# This file is sourced by the .test.sh suites; it must not change the caller's
# shell options.
#
# Usage:
#   TMP="$(ccc_test_tmpdir)" || exit 1
#   write_exec_stub "$TMP/bin/tool" <<'SH'
#   printf 'fixture\n'
#   SH
#
# `ccc_test_tmpdir` deliberately validates mktemp output instead of relying on
# `set -e` (many suites use `set -uo`). This prevents a failed/empty mktemp
# result from turning "$TMP/bin/tool" into "/bin/tool".
ccc_test_tmpdir_is_safe() {
  local root="${1:-}" mode

  [ -n "$root" ] || return 1
  case "$root" in
    /*) ;;
    *) return 1 ;;
  esac
  [ -d "$root" ] || return 1
  [ ! -L "$root" ] || return 1
  [ -O "$root" ] || return 1

  mode="$(stat -c '%a' -- "$root" 2>/dev/null || stat -f '%Lp' "$root" 2>/dev/null)" ||
    return 1
  [ "$mode" = "700" ]
}

ccc_test_tmpdir() {
  local root

  if [ "$#" -gt 1 ]; then
    printf 'ccc_test_tmpdir: expected zero or one template argument\n' >&2
    return 2
  fi
  if [ "$#" -eq 1 ]; then
    root="$(mktemp -d "$1")" || {
      printf 'ccc_test_tmpdir: mktemp failed\n' >&2
      return 1
    }
  else
    root="$(mktemp -d)" || {
      printf 'ccc_test_tmpdir: mktemp failed\n' >&2
      return 1
    }
  fi

  if ! ccc_test_tmpdir_is_safe "$root"; then
    printf 'ccc_test_tmpdir: rejected unsafe result\n' >&2
    return 1
  fi
  printf '%s\n' "$root"
}

_ccc_test_nlink() {
  stat -c '%h' -- "$1" 2>/dev/null || stat -f '%l' "$1" 2>/dev/null
}

# Drop harness environment inherited from the caller so a suite sees only the
# variables its own fixtures set (#1023).
#
# The hook suites control `CCC_STATE_DIR`, `CCC_CLAUDE_DIR`, etc. per command,
# but never neutralised the rest of the namespace. Inside a bridge-managed
# Claude session `CCC_BRIDGE_DISTILL_MANAGED=1` is exported into the shell, so
# `distill.sh` took its no-op guard and 15 side-effect assertions failed —
# flipping all of `validate-harness.sh` to FAIL on a node with no real defect.
# CI never exports the variable, so it only reproduced where operators actually
# run validation.
#
# Unsets every exported `CCC_*` / `NUNCHI_*` name except `CCC_TEST_*` (fixture
# plumbing such as `CCC_TEST_STUB_ROOT`) and any extra names passed as
# arguments, then exports CCC_SETUP_FAMILY_MCP=0 and CCC_SETUP_WEB_MCP_LAUNCH=0
# (unless preserved). Call it immediately after sourcing this file, before the
# suite assigns its own fixture variables.
ccc_test_reset_hook_env() {
  local name keep preserved=" "

  for keep in "$@"; do
    preserved="${preserved}${keep} "
  done

  for name in $(compgen -e 2>/dev/null); do
    case "$name" in
      CCC_TEST_*) continue ;;
      CCC_*|NUNCHI_*) ;;
      *) continue ;;
    esac
    case "$preserved" in
      *" $name "*) continue ;;
    esac
    unset "$name"
  done

  # setup.sh registers the family MCP servers through the REAL `claude` CLI
  # (#2011 D). Suites run full installs with the node's PATH, so default that
  # step off; a suite exercising it passes CCC_SETUP_FAMILY_MCP=1 per command
  # with a stub `claude` on PATH.
  case "$preserved" in
    *" CCC_SETUP_FAMILY_MCP "*) ;;
    *) export CCC_SETUP_FAMILY_MCP=0 ;;
  esac
  # Same for the web MCP launch refresh (#2315), which would otherwise read
  # the real user config through CLAUDE_CONFIG_DIR and call the real CLI.
  case "$preserved" in
    *" CCC_SETUP_WEB_MCP_LAUNCH "*) ;;
    *) export CCC_SETUP_WEB_MCP_LAUNCH=0 ;;
  esac
}

# Stub BODY is read from stdin (typically a quoted heredoc). The destination
# must be below the validated TMP/CCC_TEST_STUB_ROOT. Writes go to a fresh file
# in the same directory and are renamed into place, so an existing symlink or
# hardlink is never opened for truncation.
write_exec_stub() {
  local dest="${1:-}" root="${CCC_TEST_STUB_ROOT:-${TMP:-}}"
  local root_real parent parent_real nlink bash_path stage

  if ! ccc_test_tmpdir_is_safe "$root"; then
    printf 'write_exec_stub: unsafe or missing fixture root\n' >&2
    return 1
  fi
  case "$dest" in
    /*) ;;
    *)
      printf 'write_exec_stub: destination must be absolute\n' >&2
      return 1
      ;;
  esac

  parent="${dest%/*}"
  [ -n "$parent" ] || parent="/"
  if [ ! -d "$parent" ] || [ -L "$parent" ]; then
    printf 'write_exec_stub: destination parent is unsafe\n' >&2
    return 1
  fi
  root_real="$(cd -P -- "$root" 2>/dev/null && pwd)" || return 1
  parent_real="$(cd -P -- "$parent" 2>/dev/null && pwd)" || return 1
  case "$parent_real/" in
    "$root_real/"*) ;;
    *)
      printf 'write_exec_stub: destination escapes fixture root\n' >&2
      return 1
      ;;
  esac

  if [ -e "$dest" ] || [ -L "$dest" ]; then
    if [ -L "$dest" ] || [ ! -f "$dest" ]; then
      printf 'write_exec_stub: existing destination is unsafe\n' >&2
      return 1
    fi
    nlink="$(_ccc_test_nlink "$dest")" || {
      printf 'write_exec_stub: cannot verify destination link count\n' >&2
      return 1
    }
    if [ "$nlink" != "1" ]; then
      printf 'write_exec_stub: refusing multiply-linked destination\n' >&2
      return 1
    fi
  fi

  stage="$(mktemp "$parent/.ccc-test-stub.XXXXXX")" || {
    printf 'write_exec_stub: cannot allocate staging file\n' >&2
    return 1
  }
  if [ -L "$stage" ] || [ ! -f "$stage" ]; then
    rm -f -- "$stage"
    printf 'write_exec_stub: staging file is unsafe\n' >&2
    return 1
  fi
  nlink="$(_ccc_test_nlink "$stage")" || {
    rm -f -- "$stage"
    printf 'write_exec_stub: cannot verify staging link count\n' >&2
    return 1
  }
  if [ "$nlink" != "1" ]; then
    rm -f -- "$stage"
    printf 'write_exec_stub: staging file is multiply linked\n' >&2
    return 1
  fi

  bash_path="$(command -v bash || printf '/bin/bash')"
  if ! {
    printf '#!%s\n' "$bash_path"
    cat
  } > "$stage"; then
    rm -f -- "$stage"
    return 1
  fi
  if ! chmod +x "$stage" || ! mv -f -- "$stage" "$dest"; then
    rm -f -- "$stage"
    return 1
  fi
}

# qgrep [grep options] PATTERN — `grep -q` for a piped producer, without the
# SIGPIPE race (#3018, #3020).
#
# `<producer> | grep -q PAT` is racy under `set -o pipefail`. grep -q exits on
# the first match, so a producer that is still writing gets SIGPIPE, and
# pipefail turns a match into a failure. Large outputs make this likely: a 2 MB
# producer failed 20 of 20 runs. One such false failure evicted an unrelated PR
# from the merge queue on 2026-12-02.
#
# qgrep reads all of stdin first, then greps a here-string, so the producer
# always finishes. Exit status is grep's: 0 on a match, 1 on none, 2 on a grep
# error. An empty input matches only a pattern that matches an empty line.
# Use `<producer> | qgrep [-E|-F|-x|-v ...] PAT` wherever the old form was
# `<producer> | grep -q[EFxv...] PAT`. It is a shell function, so it is not
# visible inside `bash -c`, `sh -c`, or a stub script written by
# write_exec_stub. Keep plain `grep -q` there.
qgrep() {
  local _ccc_qgrep_in
  _ccc_qgrep_in=$(cat)
  grep -q "$@" <<<"$_ccc_qgrep_in"
}
