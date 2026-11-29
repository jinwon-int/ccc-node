#!/usr/bin/env bash
# PostToolUse audit hook — body-free record of mutating tool completions.
# PostToolUse cannot block; always exit 0. Raw commands, paths and session ids
# are inspected only to derive booleans/opaque refs and are never persisted.
#
# Registered with `"async": true` (#2979): it prints nothing, so Claude Code
# does not wait for it. A record can therefore land a moment after the tool
# call returns; the opt-in Stop gate (evidence-gate.sh) reads this log seconds
# later, and a `claude -p` run that exits at once may drop its last record.
# Keep this hook output-free (hook-async-policy.test.sh pins it).
set -uo pipefail

# #2960: builtins instead of forks wherever the result is the same. This hook
# runs on every mutating tool call, and on Termux every exec costs 10-30 ms
# (11 processes per call measured 322 ms on a phone; 6 remain).
HERE="${BASH_SOURCE[0]%/*}"; [ "$HERE" != "${BASH_SOURCE[0]}" ] || HERE=.
# shellcheck source=claude/hooks/lib/lifecycle-common.sh
[ -r "$HERE/lib/lifecycle-common.sh" ] && . "$HERE/lib/lifecycle-common.sh"
umask 077

input=""; IFS= read -r -d '' input || true; [ -n "$input" ] || exit 0
# The feed CLI is default-off; mirror its own gate here so the default path
# does not pay a no-op bash fork on every mutating tool call.
case "${CCC_LIFECYCLE_AUDIT:-}" in
  1|true|TRUE|yes|YES|on|ON)
    printf '%s' "$input" | bash "$HERE/lifecycle-feed.sh" PostToolUse >/dev/null 2>&1 || true
    ;;
esac

# One jq pass derives everything this hook needs (this hook runs on every
# mutating tool call, so each extra fork is paid constantly). Only the raw
# session id leaves jq, for the shell-side opaque-ref helper; the command and
# file path never leave the jq process at all.
meta="$(printf '%s' "$input" | jq -r '
  (.tool_name // "") as $tool
  | (.tool_input.command // "") as $cmd
  | (.tool_input.file_path // "") as $fpath
  | if (["Bash","Write","Edit","MultiEdit","NotebookEdit"] | index($tool)) != null then
      [$tool,
       (.session_id // ""),
       (if $cmd != "" then "command" elif $fpath != "" then "file" else "" end),
       (if $tool != "Bash" then "true" else "false" end),
       (if $tool == "Bash" and ($cmd
          | test("\\b(pytest|test|validate|verify|--dry-run|--check|shellcheck|bats|gh pr checks|git diff|git status|lint|ruff|mypy|tsc|typecheck)\\b"; "i"))
        then "true" else "false" end)]
      | join("\u0001")
    else empty end
' 2>/dev/null)" || exit 0
[ -n "$meta" ] || exit 0
tool=""; sid=""; target_shape=""; file_change=false; verification=false
IFS=$'\x01' read -r tool sid target_shape file_change verification <<<"$meta" || true
case "$file_change" in true|false) ;; *) exit 0 ;; esac
case "$verification" in true|false) ;; *) exit 0 ;; esac

session_ref=""
if command -v ccc_lifecycle_ref >/dev/null 2>&1; then
  session_ref="$(ccc_lifecycle_ref "$sid" 2>/dev/null || true)"
fi

ts=""
TZ=UTC printf -v ts '%(%Y-%m-%dT%H:%M:%SZ)T' -1 2>/dev/null || ts="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null)"

# Every value is closed-form, so the record is assembled without a second jq:
# tool comes from the allowlist above, session_ref is hex, target_shape is
# command|file, the flags are true|false and ts is the fixed UTC format. The
# guards refuse anything else rather than emit unescaped JSON. Byte-identical
# to the former `jq -nc` record (same keys, same order, compact).
case "$tool" in Bash|Write|Edit|MultiEdit|NotebookEdit) ;; *) exit 0 ;; esac
case "$session_ref" in *[!0-9a-fA-F]*) exit 0 ;; esac
case "$target_shape" in ''|command|file) ;; *) exit 0 ;; esac
case "$ts" in ''|[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z) ;; *) exit 0 ;; esac
record="{\"ts\":\"$ts\",\"tool\":\"$tool\""
[ -n "$session_ref" ] && record="$record,\"session_ref\":\"$session_ref\""
[ -n "$target_shape" ] && record="$record,\"target_shape\":\"$target_shape\""
[ "$file_change" = true ] && record="$record,\"file_change\":true"
[ "$verification" = true ] && record="$record,\"verification\":true"
record="$record}"

state_dir="$(ccc_lifecycle_state_dir 2>/dev/null || true)"
LOG="${CCC_AUDIT_LOG:-${state_dir:+$state_dir/audit.jsonl}}"
if command -v ccc_lifecycle_append_line >/dev/null 2>&1; then
  ccc_lifecycle_append_line "$LOG" "$record" || true
fi

exit 0
