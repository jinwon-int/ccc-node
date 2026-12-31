#!/usr/bin/env bash
# Pins which PostToolUse hooks run with Claude Code's `"async": true` (#2979).
#
# An async hook cannot block, and its additionalContext arrives a turn late, so
# only record-only hooks (no stdout) may be async. Hooks that warn or report
# (tool-streak, agent-trust-watch, post-edit-lint, skill-action-hint) must stay synchronous. Both
# registration files (settings overlay and plugin hooks.json) must agree.
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OVERLAY="$ROOT/claude/hooks/enforcement-overlay.json"
PLUGIN="$ROOT/claude/hooks/hooks.json"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$ROOT/claude/hooks/lib/test-stub.sh"
ccc_test_reset_hook_env
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT

pass=0; fail=0
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }

# "<event> <hook path after hooks/> <async>" per entry, sorted.
table() {
  jq -r '.hooks | to_entries[] | .key as $e | .value[] | .hooks[]
    | "\($e) \(.command | sub("^.*hooks/"; "")) \(.async // false)"' "$1" | sort
}
# shellcheck disable=SC2034  # read via eval inside ok()
overlay="$(table "$OVERLAY")"
# shellcheck disable=SC2034
plugin="$(table "$PLUGIN")"

ok "both registration files declare the same hooks and async flags" '[ -n "$overlay" ] && [ "$overlay" = "$plugin" ]'
ok "async hooks are exactly audit.sh and skill-usage-log.sh" \
  '[ "$(awk "\$NF==\"true\"{print \$1, \$2}" <<<"$overlay")" = "$(printf "PostToolUse audit.sh\nPostToolUse skill-usage-log.sh")" ]'
for h in tool-streak.sh agent-trust-watch.sh post-edit-lint.sh skill-action-hint.sh; do
  ok "$h stays synchronous (it emits context)" "grep -qx \"PostToolUse $h\\( PostToolUse\\)\\? false\" <<<\"\$overlay\""
done

# The async hooks must stay record-only: no stdout on any path we can drive.
export HOME="$TMP/home" CCC_STATE_DIR="$TMP/state"; mkdir -p "$HOME/.claude/skills/demo"
printf 'x\n' > "$HOME/.claude/skills/demo/SKILL.md"
for p in \
  '{"session_id":"s","tool_name":"Bash","tool_input":{"command":"pytest -q"},"tool_response":{}}' \
  '{"session_id":"s","tool_name":"Edit","tool_input":{"file_path":"/tmp/x"},"tool_response":{}}' \
  '{"session_id":"s","tool_name":"Bash","tool_input":{"command":"cat '"$HOME"'/.claude/skills/demo/SKILL.md"},"tool_response":{}}' \
  '{"session_id":"s","tool_name":"Read","tool_input":{"file_path":"'"$HOME"'/.claude/skills/demo/SKILL.md"},"tool_response":{}}' \
  '{"session_id":"s","tool_name":"Skill","tool_input":{"skill":"demo"},"tool_response":{}}' \
  'not json'; do
  for h in audit.sh skill-usage-log.sh; do
    # shellcheck disable=SC2034  # read via eval inside ok()
    out="$(printf '%s' "$p" | bash "$ROOT/claude/hooks/$h" 2>/dev/null)"
    ok "$h prints nothing (${p:0:40}…)" '[ -z "$out" ]'
  done
done
ok "the async hooks still recorded rows" '[ -s "$CCC_STATE_DIR/audit.jsonl" ] && [ -s "$HOME/.claude/state/skill-usage/usage.jsonl" ]'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
