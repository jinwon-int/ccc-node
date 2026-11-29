#!/usr/bin/env bash
# Tests for claude/hooks/tool-streak.sh — PostToolUse identical-call streak
# reminder (#2261). Hermetic: private CCC_STATE_DIR; asserts the one-warning-
# per-streak contract, the reset on a different call, the Read exclusion, the
# hash-only state (no raw session id / command persisted) and fail-open exits.
# shellcheck disable=SC2034  # rc/out*/STATE are read via eval inside ok()
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
HOOK="$HERE/tool-streak.sh"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$HERE/lib/test-stub.sh"
ccc_test_reset_hook_env
pass=0
fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT

ok() {
  if eval "$2"; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
    echo "FAIL: $1"
  fi
}

export HOME="$TMP/home"
export CCC_STATE_DIR="$TMP/state"
mkdir -p "$HOME"
unset CCC_TOOL_STREAK CCC_TOOL_STREAK_LIMIT
STATE="$CCC_STATE_DIR/tool-streak"

run_hook() { printf '%s' "$1" | bash "$HOOK"; }
bash_call() { # bash_call <session> <command>
  jq -nc --arg s "$1" --arg c "$2" '{tool_name:"Bash", session_id:$s, tool_input:{command:$c}}'
}

SID="session-raw-id-ABC123"
CMD="pytest -q tests/test_x.py"

rc=0; out1="$(run_hook "$(bash_call "$SID" "$CMD")")" || rc=$?
out2="$(run_hook "$(bash_call "$SID" "$CMD")")"
ok "first two identical calls stay silent and exit 0" '[ "$rc" = 0 ] && [ -z "$out1" ] && [ -z "$out2" ]'

out3="$(run_hook "$(bash_call "$SID" "$CMD")")"
ok "third identical call emits one PostToolUse additionalContext naming the count" \
  'jq -e ".hookSpecificOutput.hookEventName == \"PostToolUse\" and (.hookSpecificOutput.additionalContext | contains(\"Bash call was issued 3 times\"))" <<<"$out3" >/dev/null'

out4="$(run_hook "$(bash_call "$SID" "$CMD")")"
ok "the same streak does not warn again on the 4th call" '[ -z "$out4" ]'

out5="$(run_hook "$(bash_call "$SID" "ls -la")")"
ok "a different call resets the streak silently" '[ -z "$out5" ]'
run_hook "$(bash_call "$SID" "$CMD")" >/dev/null
run_hook "$(bash_call "$SID" "$CMD")" >/dev/null
out6="$(run_hook "$(bash_call "$SID" "$CMD")")"
ok "after a reset a new streak of 3 warns again" \
  'jq -e ".hookSpecificOutput.additionalContext | contains(\"3 times\")" <<<"$out6" >/dev/null'

# --- state hygiene ----------------------------------------------------------------
ok "state dir is owner-only and holds one file per session" \
  '[ "$(stat -c %a "$STATE")" = 700 ] && [ "$(find "$STATE" -maxdepth 1 -type f | wc -l)" = 1 ]'
ok "no raw session id, command or tool input is persisted — hashes and counters only" \
  '! grep -rq "ABC123\|pytest\|ls -la" "$STATE" && grep -Eq "^[0-9a-f]{32} [0-9]+ [01]$" "$STATE"/*'
ok "state file name is a session hash, not the session id" \
  '! ls "$STATE" | grep -q "ABC123"'

# --- isolation, exclusions, switches ----------------------------------------------
out="$(run_hook "$(bash_call "other-session" "$CMD")")"
ok "another session starts its own count (no warning on its first call)" '[ -z "$out" ]'

read_call="$(jq -nc --arg s "$SID" '{tool_name:"Read", session_id:$s, tool_input:{file_path:"/x/y.py"}}')"
run_hook "$read_call" >/dev/null; run_hook "$read_call" >/dev/null; out="$(run_hook "$read_call")"
ok "Read is never counted (re-reading is normal)" '[ -z "$out" ]'

edit_call="$(jq -nc --arg s "$SID" '{tool_name:"Edit", session_id:$s, tool_input:{file_path:"/x/y.py", old_string:"a", new_string:"b"}}')"
run_hook "$edit_call" >/dev/null; run_hook "$edit_call" >/dev/null; out="$(run_hook "$edit_call")"
ok "identical Edit calls are counted like Bash" \
  'jq -e ".hookSpecificOutput.additionalContext | contains(\"Edit call was issued 3 times\")" <<<"$out" >/dev/null'

edit_call2="$(jq -nc --arg s "$SID" '{tool_name:"Edit", session_id:$s, tool_input:{file_path:"/x/y.py", old_string:"a", new_string:"c"}}')"
run_hook "$edit_call2" >/dev/null; run_hook "$edit_call2" >/dev/null
run_hook "$edit_call" >/dev/null; run_hook "$edit_call" >/dev/null; out="$(run_hook "$edit_call")"
ok "any difference in tool_input breaks the streak (alternating edits warn only when 3 identical in a row)" \
  '[ -n "$out" ]'

rc=0; out="$(export CCC_TOOL_STREAK_LIMIT=2; run_hook "$(bash_call "lim2" "x")"; run_hook "$(bash_call "lim2" "x")")" || rc=$?
ok "CCC_TOOL_STREAK_LIMIT=2 warns on the second identical call" \
  '[ "$rc" = 0 ] && grep -q "2 times" <<<"$out"'

rc=0; out="$(CCC_TOOL_STREAK=0 run_hook "$(bash_call "$SID" "$CMD")"; CCC_TOOL_STREAK=0 run_hook "$(bash_call "$SID" "$CMD")"; CCC_TOOL_STREAK=0 run_hook "$(bash_call "$SID" "$CMD")")" || rc=$?
ok "CCC_TOOL_STREAK=0 disables the hook" '[ "$rc" = 0 ] && [ -z "$out" ]'

# --- #2960: sampled prune, single sha256sum ------------------------------------
stale="$STATE/0123456789abcdef"
printf '%s 1 0\n' "$(printf 'x%.0s' $(seq 1 32))" > "$stale"
touch -d '5 days ago' "$stale"
CCC_TOOL_STREAK_PRUNE_EVERY=1 run_hook "$(bash_call "prune-sess" "p1")" >/dev/null
ok "#2960: CCC_TOOL_STREAK_PRUNE_EVERY=1 prunes a >2-day state file on this call" '[ ! -e "$stale" ]'
printf '%s 1 0\n' "$(printf 'x%.0s' $(seq 1 32))" > "$stale"
touch -d '5 days ago' "$stale"
CCC_TOOL_STREAK_PRUNE_EVERY=1000000 run_hook "$(bash_call "prune-sess" "p2")" >/dev/null
ok "#2960: a rare prune setting leaves the stale file" '[ -e "$stale" ]'
# A bad value falls back to the default 1-in-16 sample, so whether this call
# prunes is random: assert only that it is fail-open (asserting the file
# survives failed about one run in 16 — #2981 CI, run 46208412097).
rc=0; CCC_TOOL_STREAK_PRUNE_EVERY=bogus run_hook "$(bash_call "prune-sess" "p3")" >/dev/null || rc=$?
ok "#2960: a bad prune value is fail-open" '[ "$rc" = 0 ]'
rm -f "$stale"
sid_expect="$(printf '%s' "prune-sess" | sha256sum | cut -c1-16)"
ok "#2960: state file name is still sha256(session)[:16]" '[ -f "$STATE/$sid_expect" ]'
call_expect="$(printf '%s\x1f%s' "Bash" "$(jq -c '.tool_input' <<<"$(bash_call "prune-sess" "p3")")" | sha256sum | cut -c1-32)"
ok "#2960: stored call hash is still sha256(tool US compact-input)[:32]" \
  '[ "$(cut -d" " -f1 "$STATE/$sid_expect")" = "$call_expect" ]'

rc=0; out="$(printf 'not json' | bash "$HOOK")" || rc=$?
ok "malformed stdin is fail-open" '[ "$rc" = 0 ] && [ -z "$out" ]'
rc=0; out="$(run_hook "$(jq -nc '{tool_name:"Bash", tool_input:{command:"x"}}')")" || rc=$?
ok "a call without session_id is ignored" '[ "$rc" = 0 ] && [ -z "$out" ]'

# #2979: the state is written in place (no tmp + mv), chmod runs only on the
# directory it creates, and the warning JSON is assembled in bash.
sym_sid="symlink-sess"
sym_file="$STATE/$(printf '%s' "$sym_sid" | sha256sum | cut -c1-16)"
victim="$TMP/victim"; printf 'keep\n' > "$victim"
ln -s "$victim" "$sym_file"
run_hook "$(bash_call "$sym_sid" "s1")" >/dev/null
ok "#2979: a symlink at the state path is not followed" '[ "$(cat "$victim")" = keep ] && [ -L "$sym_file" ]'
rm -f "$sym_file"
ok "#2979: no tmp file is left behind" '[ -z "$(find "$STATE" -name "*.tmp.*" 2>/dev/null)" ]'
run_hook "$(bash_call "trace-sess" "t0")" >/dev/null
printf '%s' "$(bash_call "trace-sess" "t1")" > "$TMP/p1"
if command -v strace >/dev/null 2>&1; then
  # The sampled prune (1 in 16) would add a find exec; pin it off here.
  CCC_TOOL_STREAK_PRUNE_EVERY=1000000 strace -f -qq -e trace=execve -o "$TMP/tr" bash "$HOOK" < "$TMP/p1" >/dev/null 2>&1
  execs="$(grep -E 'execve\(.*= 0' "$TMP/tr" | sed -E 's/^[0-9]+ +execve\("([^"]+)".*/\1/;s#.*/##' | sort | tr '\n' ' ')"
  ok "#2979: a steady call execs only bash, jq and sha256sum (got: $execs)" '[ "$execs" = "bash jq sha256sum " ]'
fi
rm -rf "$TMP/fresh"
CCC_STATE_DIR="$TMP/fresh" bash "$HOOK" < "$TMP/p1" >/dev/null
ok "#2979: a directory it creates is still 0700" '[ "$(stat -c %a "$TMP/fresh/tool-streak")" = 700 ]'
for i in 1 2 3; do out="$(run_hook "$(bash_call "json-sess" "same")")"; done
ok "#2979: the warning is valid hookSpecificOutput JSON" \
  'jq -e ".hookSpecificOutput.hookEventName == \"PostToolUse\" and (.hookSpecificOutput.additionalContext | startswith(\"tool-streak: the same Bash call was issued 3 times\"))" <<<"$out" >/dev/null'
ok "#2979: the warning keeps the former jq -n layout" \
  '[ "$out" = "$(jq -n --arg ctx "$(jq -r .hookSpecificOutput.additionalContext <<<"$out")" "{hookSpecificOutput:{hookEventName:\"PostToolUse\",additionalContext:\$ctx}}")" ]'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
