#!/usr/bin/env bash
# PostToolUse(Edit|Write|MultiEdit) post-edit diagnostics (#2261): Python and
# shell lint, plus the repo's own node-name ratchet where it has one.
#
# Harness-design evidence (arXiv 2609.20804 §2.4) keeps a fast, read-only
# syntax/lint pass right after every edit so the model sees undefined names,
# syntax errors and unused imports BEFORE it spends a turn on the tests. The
# repo already carries the ruff rules in pyproject.toml, but until now the
# agent met them for the first time in CI.
#
# Contract:
#   - Reminder, not a gate: PostToolUse cannot block; this hook always exits 0
#     and only speaks when it has findings (hookSpecificOutput.additionalContext).
#   - Scope: `.py` and `.sh` files. Default CCC_POST_EDIT_LINT_SCOPE=repo lints a
#     file only when it sits inside a git work tree; `all` lints any such path.
#   - Tool: ruff (`CCC_POST_EDIT_LINT_RUFF`, PATH, repo venvs, ~/.local/bin);
#     without ruff it falls back to `python3 -m py_compile` (syntax only).
#   - Shell: shellcheck with CI's blocking level (`--severity=warning -e
#     SC2155,SC1090,SC1091`, see scripts/validate-harness.sh). A set
#     CCC_POST_EDIT_LINT_SHELLCHECK is the only candidate; otherwise PATH and
#     ~/.local/bin. Without shellcheck it falls back to `bash -n` (syntax only).
#   - Node-name ratchet (#1451): when the edited file (any type) sits in a git
#     checkout that carries scripts/canon-node-name-scan.sh, the hook runs its
#     `--file` mode, so a NEW/GREW/CANON node name (or a SHRANK that needs the
#     baseline regenerated) is said right after the edit instead of in CI. The
#     script's own guidance is forwarded; its hit lines are kept on edited lines
#     only. Off switch: CCC_POST_EDIT_LINT_NODE_NAMES=0.
#   - Rules (#2265): when the file's project carries its own ruff config
#     (`ruff.toml`, `.ruff.toml`, or a `pyproject.toml` with a `[tool.ruff` table,
#     searched from the file's directory up to the git root, or `/` outside a
#     repo) no `--select` is passed, so ruff's own config discovery from the file
#     path gives the same verdict as CI (a CLI `--select E` would re-enable a
#     configured `ignore = ["E501"]`). Without a config: `--select E,F`. ruff runs
#     with the repo root as cwd.
#   - Edited lines only (#2265): for a file tracked at HEAD, rule findings are
#     kept only on lines touched by `git diff -U0 HEAD` (a pure deletion touches
#     the lines on either side); pre-existing findings elsewhere are counted, not
#     repeated. Syntax errors (no rule code; shellcheck parser errors SC1xxx at
#     error severity) are always kept. Untracked/new
#     files, repos without HEAD, non-git paths or a failing diff fall back to the
#     whole file. Limitation: a finding a change causes on an untouched line
#     (e.g. deleting the last use of an import -> F401 at the import) is hidden.
#   - Bounded: one file, CCC_POST_EDIT_LINT_TIMEOUT (default 5 s), output capped
#     at CCC_POST_EDIT_LINT_MAX_BYTES (default 2048) with the finding count kept.
#   - Body-free log (ts, tool, mode, finding count, rule source, hidden
#     pre-existing count, node-name verdict) for before/after measurement
#     in $CCC_STATE_DIR/post-edit-lint.log; the path, code and findings are never
#     persisted. Off switch: CCC_POST_EDIT_LINT=0.
#   - Cost (#2983): Claude waits for this hook on every Edit/Write, and on
#     Termux each exec costs 22-36 ms. A payload without `.py"`/`.sh"` whose
#     file does not sit under a scripts/canon-node-name-scan.sh exits before
#     any exec; path, stdin, timestamp, the ratchet lookup and the config
#     search use bash builtins.
set -uo pipefail

HERE="${BASH_SOURCE[0]%/*}"; [ "$HERE" != "${BASH_SOURCE[0]}" ] || HERE=.
# shellcheck source=claude/hooks/lib/hook-common.sh
[ -r "$HERE/lib/hook-common.sh" ] && . "$HERE/lib/hook-common.sh"
command -v is_disabled >/dev/null 2>&1 || is_disabled() { case "${1:-}" in 0|false|FALSE|off|OFF|no|NO) return 0;; *) return 1;; esac; }
umask 077

is_disabled "${CCC_POST_EDIT_LINT:-1}" && exit 0

input=""; IFS= read -r -d '' input || true; [ -n "$input" ] || exit 0
# Hot-path exit before any exec: only a payload whose JSON holds a string
# ending in `.py`/`.sh` can name a lintable file (the jq filter below decides),
# and only a file under a checkout carrying the node-name scan has a ratchet.
lintable=""
case "$input" in
  *'.py"'*|*'.sh"'*) lintable=1 ;;
esac
ratchet=""
if ! is_disabled "${CCC_POST_EDIT_LINT_NODE_NAMES:-1}"; then
  # First "file_path" key (tool_input's; an escaped one inside a string has a
  # backslash before its closing quote and does not match). Walk up its
  # directories with file tests only — no exec. jq re-reads the path below.
  path_re='"file_path"[[:space:]]*:[[:space:]]*"(/[^"\\]*)"'
  if [[ $input =~ $path_re ]]; then
    d="${BASH_REMATCH[1]%/*}"
    while [ -n "$d" ]; do
      if [ -f "$d/scripts/canon-node-name-scan.sh" ]; then ratchet=1; break; fi
      d="${d%/*}"
    done
  fi
fi
[ -n "$lintable$ratchet" ] || exit 0
command -v jq >/dev/null 2>&1 || exit 0

meta="$(printf '%s' "$input" | jq -r '
  (.tool_name // "") as $tool
  | (.tool_input.file_path // "") as $fpath
  | if (["Edit","Write","MultiEdit"] | index($tool)) != null and ($fpath != "")
    then [$tool, $fpath] | join("\u0001") else empty end
' 2>/dev/null)" || exit 0
[ -n "$meta" ] || exit 0
tool=""; fpath=""
IFS=$'\x01' read -r tool fpath <<<"$meta" || true
case "$fpath" in /*) ;; *) exit 0 ;; esac   # absolute paths only
kind=""
case "$fpath" in
  *.py) kind="py" ;;
  *.sh) kind="sh" ;;
esac
[ -n "$kind$ratchet" ] || exit 0
[ -f "$fpath" ] || exit 0                    # the edit must have landed

STATE_DIR="${CCC_STATE_DIR:-${HOME:-/root}/.claude/state}"
LOG="$STATE_DIR/post-edit-lint.log"
TIMEOUT="${CCC_POST_EDIT_LINT_TIMEOUT:-5}"; case "$TIMEOUT" in ''|*[!0-9]*) TIMEOUT=5 ;; esac
MAX_BYTES="${CCC_POST_EDIT_LINT_MAX_BYTES:-2048}"; case "$MAX_BYTES" in ''|*[!0-9]*) MAX_BYTES=2048 ;; esac

fdir="${fpath%/*}"; fdir="${fdir:-/}"   # dirname of an absolute path, no exec

# Scope gate: repo (default) requires a git work tree around the file.
repo_root="$(git -C "$fdir" rev-parse --show-toplevel 2>/dev/null || true)"
# The ratchet belongs to the repo that carries the scan, never a parent's.
{ [ -n "$ratchet" ] && [ -n "$repo_root" ] && [ -f "$repo_root/scripts/canon-node-name-scan.sh" ]; } || ratchet=""
case "${CCC_POST_EDIT_LINT_SCOPE:-repo}" in
  all) ;;
  *) [ -n "$repo_root" ] || exit 0 ;;
esac
[ -n "$kind$ratchet" ] || exit 0
cwd="${repo_root:-$fdir}"

# Locate ruff: explicit override, PATH, repo venvs, user bin.
ruff=""
if [ "$kind" = py ]; then
  for cand in "${CCC_POST_EDIT_LINT_RUFF:-}" "$(command -v ruff 2>/dev/null || true)" \
              "${repo_root:+$repo_root/bridge/venv/bin/ruff}" "${repo_root:+$repo_root/.venv/bin/ruff}" \
              "${HOME:-/root}/.local/bin/ruff"; do
    [ -n "$cand" ] && [ -x "$cand" ] && { ruff="$cand"; break; }
  done
fi
# Locate shellcheck: a set override is the only candidate, else PATH, user bin.
shellcheck=""
if [ "$kind" = sh ]; then
  if [ -n "${CCC_POST_EDIT_LINT_SHELLCHECK:-}" ]; then
    [ -x "$CCC_POST_EDIT_LINT_SHELLCHECK" ] && shellcheck="$CCC_POST_EDIT_LINT_SHELLCHECK"
  else
    for cand in "$(command -v shellcheck 2>/dev/null || true)" "${HOME:-/root}/.local/bin/shellcheck"; do
      [ -n "$cand" ] && [ -x "$cand" ] && { shellcheck="$cand"; break; }
    done
  fi
fi

run_bounded() { # run_bounded <cmd...> — timeout when available, never fatal
  if command -v timeout >/dev/null 2>&1; then timeout "$TIMEOUT" "$@"; else "$@"; fi
}

# has_ruff_config <dir> <stop-dir> — a ruff config in <dir> or an ancestor, up to
# <stop-dir> (the git root) or `/`. Mirrors ruff's own discovery file set.
# Builtins only: the pyproject scan is a bash read loop, the parent a suffix strip.
RUFF_TABLE_RE='^[[:space:]]*\[tool\.ruff[].]'
has_ruff_table() { # <pyproject.toml> — a `[tool.ruff` table header line
  local line
  while IFS= read -r line || [ -n "$line" ]; do
    [[ $line =~ $RUFF_TABLE_RE ]] && return 0
  done < "$1"
  return 1
} 2>/dev/null
has_ruff_config() {
  local d="$1" stop="$2"
  while [ -n "$d" ]; do
    { [ -f "$d/ruff.toml" ] || [ -f "$d/.ruff.toml" ]; } && return 0
    [ -f "$d/pyproject.toml" ] && has_ruff_table "$d/pyproject.toml" && return 0
    { [ "$d" = "/" ] || { [ -n "$stop" ] && [ "$d" = "$stop" ]; }; } && return 1
    d="${d%/*}"; d="${d:-/}"
  done
  return 1
}

# changed_ranges — "start end" new-side line ranges of `git diff -U0 HEAD` for
# the file, one per line (possibly none). Fails (non-zero) when the edited lines
# cannot be determined cheaply: no repo, no HEAD, untracked file, diff error.
changed_ranges() {
  [ -n "$repo_root" ] || return 1
  git -C "$repo_root" rev-parse -q --verify HEAD >/dev/null 2>&1 || return 1
  git -C "$repo_root" ls-files --error-unmatch -- "$fpath" >/dev/null 2>&1 || return 1
  local diff
  diff="$(run_bounded git -C "$repo_root" diff --no-color --no-ext-diff --no-textconv -U0 HEAD -- "$fpath" 2>/dev/null)" || return 1
  printf '%s\n' "$diff" | sed -nE 's/^@@ -[0-9]+(,[0-9]+)? \+([0-9]+)(,([0-9]+))? @@.*/\2 \4/p' |
    awk '{ n = ($2 == "") ? 1 : $2 + 0; if (n == 0) print $1, $1 + 1; else print $1, $1 + n - 1 }'
}

# Edited-line ranges, computed at most once (lint findings and ratchet hits).
ranges=""; ranges_state=""
edited_ranges() { # sets ranges/ranges_state; returns 0 when the ranges are known
  if [ -z "$ranges_state" ]; then
    if ranges="$(changed_ranges)"; then ranges_state=known; else ranges_state=unknown; fi
  fi
  [ "$ranges_state" = known ]
}

mode="none"; findings=""; count=0; rules="-"; hidden=0
if [ "$kind" = py ] && [ -n "$ruff" ]; then
  mode="ruff"
  select=(--select "E,F"); rules="default"
  if has_ruff_config "$fdir" "$repo_root"; then select=(); rules="repo"; fi
  findings="$(cd "$cwd" 2>/dev/null && run_bounded "$ruff" check ${select[@]+"${select[@]}"} --no-fix --output-format concise -- "$fpath" 2>/dev/null)"
  rc=$?
  # ruff: 0 clean, 1 findings, 2+ tool/usage error (treat as nothing to say).
  if [ "$rc" -eq 0 ]; then findings=""; elif [ "$rc" -ne 1 ]; then findings=""; mode="ruff-error"; fi
  # Drop ruff's trailing "Found N errors." summary; one finding per line stays.
  [ -z "$findings" ] || findings="$(printf '%s\n' "$findings" | grep -E '^.+:[0-9]+:[0-9]+: ' || true)"
elif [ "$kind" = py ]; then
  mode="py_compile"
  findings="$(run_bounded python3 -m py_compile "$fpath" 2>&1 >/dev/null || true)"
  findings="$(printf '%s\n' "$findings" | grep -vE '^\s*$' || true)"
elif [ "$kind" = sh ] && [ -n "$shellcheck" ]; then
  mode="shellcheck"; rules="ci"
  findings="$(cd "$cwd" 2>/dev/null && run_bounded "$shellcheck" --severity=warning -e SC2155,SC1090,SC1091 -f gcc -- "$fpath" 2>/dev/null)"
  rc=$?
  # Exit status of the shell linter: 0 clean, 1 findings, 2+ unreadable file / bad option.
  if [ "$rc" -eq 0 ]; then findings=""; elif [ "$rc" -ne 1 ]; then findings=""; mode="shellcheck-error"; fi
  [ -z "$findings" ] || findings="$(printf '%s\n' "$findings" | grep -E '^.+:[0-9]+:[0-9]+: ' || true)"
elif [ "$kind" = sh ]; then
  mode="bash-n"
  findings="$(run_bounded bash -n "$fpath" 2>&1 >/dev/null || true)"
  findings="$(printf '%s\n' "$findings" | grep -vE '^\s*$' || true)"
fi
# Keep rule findings on edited lines only, when those lines are known
# (ruff concise "F401 ..." and shellcheck gcc "warning: ... [SC2086]").
if { [ "$mode" = ruff ] || [ "$mode" = shellcheck ]; } && [ -n "$findings" ] && edited_ranges; then
  all="$(printf '%s\n' "$findings" | grep -c .)"
  findings="$(printf '%s\n' "$findings" | awk -v ranges="$(printf '%s' "$ranges" | tr '\n' ';')" '
    BEGIN { n = split(ranges, r, ";"); m = 0
            for (i = 1; i <= n; i++) if (split(r[i], p, " ") == 2) { lo[++m] = p[1] + 0; hi[m] = p[2] + 0 } }
    NF == 0 { next }
    { if (!match($0, /:[0-9]+:[0-9]+: /)) { print; next }
      pos = substr($0, RSTART + 1, RLENGTH - 1); split(pos, q, ":"); ln = q[1] + 0
      rest = substr($0, RSTART + RLENGTH); split(rest, w, " "); code = w[1]
      if (rest ~ /^error: / && rest ~ /\[SC1[0-9][0-9][0-9]\]$/) { print; next }   # shellcheck parser errors: always kept
      if (rest !~ /\[SC[0-9]+\]$/ && code !~ /^[A-Z]+[0-9]+$/) { print; next }      # syntax errors: always kept
      for (i = 1; i <= m; i++) if (ln >= lo[i] && ln <= hi[i]) { print; next } }
  ')"
  kept=0; [ -n "$findings" ] && kept="$(printf '%s\n' "$findings" | grep -c .)"
  hidden=$((all - kept))
fi
[ -n "$findings" ] && count="$(printf '%s\n' "$findings" | grep -c .)"

# Node-name ratchet (#1451): the repo's own --file verdict for this file.
names=""; names_state="-"
if [ -n "$ratchet" ]; then
  nout="$(cd "$repo_root" 2>/dev/null && run_bounded bash "$repo_root/scripts/canon-node-name-scan.sh" --root "$repo_root" --file "$fpath" 2>&1)"
  nrc=$?
  if [ "$nrc" -eq 0 ]; then
    names_state="ok"
  elif [ "$nrc" -eq 1 ]; then
    names_state="fail"; verdict_re='^canon-node-name-scan \(file\): ([A-Z]+) '
    [[ $nout =~ $verdict_re ]] && names_state="${BASH_REMATCH[1]}"
    names="$nout"
    # Hit lines are "<path>:<line>: <text>"; keep those on edited lines.
    if [ "$names_state" != SHRANK ] && edited_ranges; then
      names="$(printf '%s\n' "$nout" | awk -v ranges="$(printf '%s' "$ranges" | tr '\n' ';')" '
        BEGIN { n = split(ranges, r, ";"); m = 0
                for (i = 1; i <= n; i++) if (split(r[i], p, " ") == 2) { lo[++m] = p[1] + 0; hi[m] = p[2] + 0 } }
        /^[^ ]+:[0-9]+: / { match($0, /:[0-9]+: /); ln = substr($0, RSTART + 1, RLENGTH - 3) + 0
                            for (i = 1; i <= m; i++) if (ln >= lo[i] && ln <= hi[i]) { print; next }
                            off++; next }
        { print }
        END { if (off) printf "(%d hit(s) outside the edited lines not shown)\n", off }
      ')"
    fi
    if [ "${#names}" -gt "$MAX_BYTES" ]; then
      names="$(printf '%s\n' "$names" | head -c "$MAX_BYTES" | sed '$d')"$'\n'"… (truncated)"
    fi
  else
    names_state="error"   # older scan without --file, timeout, usage error: say nothing
  fi
fi

# Body-free measurement log; mirrors audit.sh (counts only, no path or code).
if [ -d "$STATE_DIR" ] || mkdir -p "$STATE_DIR" 2>/dev/null; then
  TZ=UTC printf -v ts '%(%Y-%m-%dT%H:%M:%SZ)T' -1 2>/dev/null || ts="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null)"
  printf '%s tool=%s mode=%s findings=%s rules=%s preexisting=%s names=%s\n' "$ts" "$tool" "$mode" "$count" "$rules" "$hidden" "$names_state" 2>/dev/null >> "$LOG" || :
fi

[ "$count" -gt 0 ] || [ -n "$names" ] || exit 0

# Bound what reaches the model: keep the count, cut the body on a line boundary.
body="$findings"
if [ "${#body}" -gt "$MAX_BYTES" ]; then
  body="$(printf '%s\n' "$findings" | head -c "$MAX_BYTES" | sed '$d')"
  body="$body"$'\n'"… (truncated; $count findings total)"
fi
[ "$hidden" -gt 0 ] && body="$body"$'\n'"($hidden pre-existing finding(s) outside the edited lines not shown)"
rel="${fpath#"${repo_root:+$repo_root/}"}"
ctx=""
if [ "$count" -gt 0 ]; then
  header="post-edit-lint ($mode): $count finding(s) in $rel — fix before running tests, or justify if intentional."
  ctx="$header"$'\n'"$body"
fi
[ -z "$names" ] || ctx="${ctx:+$ctx$'\n\n'}$names"

jq -n --arg ctx "$ctx" '{hookSpecificOutput:{hookEventName:"PostToolUse",additionalContext:$ctx}}' 2>/dev/null || :
exit 0
