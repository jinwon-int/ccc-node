#!/usr/bin/env bash
# PostToolUse(Bash|Edit|Write|MultiEdit|NotebookEdit) identical-call streak
# reminder (#2261).
#
# A turn-based agent can spin, reissuing the same failing action until it
# exhausts its budget. Harness-design evidence (arXiv 2609.20804 §2.4) keeps a
# streak monitor on the tool log for exactly this. Danso has
# CCC_DANSO_TASK_REPEAT_LIMIT and Codex an orphan-tool-loop counter; the Claude
# lane had nothing.
#
# Contract:
#   - Identical call = same tool_name AND byte-identical tool_input (JSON
#     compacted). Read is deliberately outside the matcher: re-reading is normal.
#   - Reminder, not a gate: PostToolUse cannot block; this hook always exits 0.
#     At CCC_TOOL_STREAK_LIMIT consecutive identical calls (default 3) it emits
#     ONE hookSpecificOutput.additionalContext for that streak; the streak must
#     break (a different call) before it can warn again.
#   - State per session under $CCC_STATE_DIR/tool-streak/<sha256(session)[:16]>:
#     one line "<input-sha256> <count> <warned>". No raw session id, command,
#     path or content is persisted — only hashes and counters. Files older than
#     2 days are pruned. Off switch: CCC_TOOL_STREAK=0.
set -uo pipefail

# #2960: builtins instead of forks wherever the result is the same; this hook
# runs on every mutating tool call (12 processes per call measured 262 ms on a
# Termux phone; 5 remain, plus a sampled prune).
HERE="${BASH_SOURCE[0]%/*}"; [ "$HERE" != "${BASH_SOURCE[0]}" ] || HERE=.
# shellcheck source=claude/hooks/lib/hook-common.sh
[ -r "$HERE/lib/hook-common.sh" ] && . "$HERE/lib/hook-common.sh"
command -v is_disabled >/dev/null 2>&1 || is_disabled() { case "${1:-}" in 0|false|FALSE|off|OFF|no|NO) return 0;; *) return 1;; esac; }
umask 077

is_disabled "${CCC_TOOL_STREAK:-1}" && exit 0
command -v jq >/dev/null 2>&1 || exit 0
command -v sha256sum >/dev/null 2>&1 || exit 0

input=""; IFS= read -r -d '' input || true; [ -n "$input" ] || exit 0

LIMIT="${CCC_TOOL_STREAK_LIMIT:-3}"; case "$LIMIT" in ''|*[!0-9]*) LIMIT=3 ;; esac
[ "$LIMIT" -ge 2 ] || LIMIT=2

# One jq pass: tool name, session id and the compacted input (hashed below;
# the raw input never leaves this process).
meta="$(printf '%s' "$input" | jq -r '
  (.tool_name // "") as $tool
  | if (["Bash","Edit","Write","MultiEdit","NotebookEdit"] | index($tool)) != null
    then [$tool, (.session_id // ""), ((.tool_input // {}) | tojson)] | join("\u0001")
    else empty end
' 2>/dev/null)" || exit 0
[ -n "$meta" ] || exit 0
tool=""; sid=""; tinput=""
IFS=$'\x01' read -r tool sid tinput <<<"$meta" || true
[ -n "$sid" ] || exit 0

# Both digests from one sha256sum run (same bytes as the former two pipes).
sid_digest=""; call_digest=""
{ read -r sid_digest _; read -r call_digest _; } < <(
  sha256sum <(printf '%s' "$sid") <(printf '%s\x1f%s' "$tool" "$tinput") 2>/dev/null)
case "$sid_digest$call_digest" in ''|*[!0-9a-f]*) exit 0 ;; esac
[ "${#sid_digest}" -eq 64 ] && [ "${#call_digest}" -eq 64 ] || exit 0
sid_hash="${sid_digest:0:16}"
call_hash="${call_digest:0:32}"

STATE_DIR="${CCC_STATE_DIR:-${HOME:-/root}/.claude/state}/tool-streak"
# umask 077 already makes a new directory 0700; chmod only the one we create
# instead of exec'ing it on every call (#2979).
if [ ! -d "$STATE_DIR" ]; then
  mkdir -p "$STATE_DIR" 2>/dev/null || exit 0
  chmod 700 "$STATE_DIR" 2>/dev/null || :
fi
state="$STATE_DIR/$sid_hash"

prev_hash=""; count=0; warned=0
if [ -f "$state" ]; then
  read -r prev_hash count warned < "$state" 2>/dev/null || { prev_hash=""; count=0; warned=0; }
  case "$count" in ''|*[!0-9]*) count=0 ;; esac
  case "$warned" in 0|1) ;; *) warned=0 ;; esac
fi

if [ "$prev_hash" = "$call_hash" ]; then count=$((count + 1)); else count=1; warned=0; fi

emit=0
if [ "$count" -ge "$LIMIT" ] && [ "$warned" -eq 0 ]; then emit=1; warned=1; fi

# One short write in place instead of tmp + mv (#2979: the mv exec was paid on
# every call). A concurrent reader that catches the file mid-write parses a
# bad line and resets to count=1, so the worst case is one missed warning.
# A symlink at the state path is never followed.
[ -L "$state" ] && exit 0
printf '%s %s %s\n' "$call_hash" "$count" "$warned" 2>/dev/null > "$state" || :
# Prune stale sessions on about one call in CCC_TOOL_STREAK_PRUNE_EVERY
# (default 16): a 2-day-old file of three fields can wait a few more calls,
# and the find exec was paid on every mutating call (#2960). 1 = every call.
PRUNE_EVERY="${CCC_TOOL_STREAK_PRUNE_EVERY:-16}"; case "$PRUNE_EVERY" in ''|*[!0-9]*|0) PRUNE_EVERY=16 ;; esac
if [ $((RANDOM % PRUNE_EVERY)) -eq 0 ]; then
  find "$STATE_DIR" -maxdepth 1 -type f -mtime +2 -delete 2>/dev/null || :
fi

[ "$emit" -eq 1 ] || exit 0

ctx="tool-streak: the same $tool call was issued $count times in a row with identical input. Repeating it is unlikely to change the result — re-read the error, change the approach, or stop and report the blocker."
# Closed-form values (an allowlisted tool name and a number), so the JSON is
# assembled in bash; byte-identical to the former `jq -n` output.
case "$tool" in Bash|Edit|Write|MultiEdit|NotebookEdit) ;; *) exit 0 ;; esac
printf '{\n  "hookSpecificOutput": {\n    "hookEventName": "PostToolUse",\n    "additionalContext": "%s"\n  }\n}\n' "$ctx"
exit 0
