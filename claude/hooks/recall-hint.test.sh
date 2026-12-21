#!/usr/bin/env bash
# Tests for recall-hint.sh / lib/recall_hint.py (ccc-node #3131) — the UserPromptSubmit hook that
# names the MemPalace verbatim search tool when the operator's own words carry a recall cue.
# Hermetic: private HOME/state, synthetic MemPalace config, ~/.claude.json and transcripts.
# Asserted: on only for a local-embedder palace, conservative cues (imperatives and "before X"
# do not fire), reply quotes and notices ignored, unattended runs skipped, kill switch, valid hook
# JSON, body-free ledgers, and the report's hint→call join with session exclusion.
# shellcheck disable=SC2034  # out / rc are read via eval inside ok()
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
HOOK="$HERE/recall-hint.sh"
LIB="$HERE/lib/recall_hint.py"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$HERE/lib/test-stub.sh"
ccc_test_reset_hook_env
pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }

export HOME="$TMP/home"
export CCC_STATE_DIR="$HOME/.claude/state"
export CCC_RECALL_HINT_TRANSCRIPTS="$TMP/projects"
unset CLAUDE_CODE_ENTRYPOINT CCC_RECALL_HINT CCC_RECALL_HINT_UNATTENDED
mkdir -p "$HOME/.mempalace" "$CCC_STATE_DIR" "$TMP/projects/p1"
ST="$CCC_STATE_DIR/recall-hint"
jina() { printf '{"palace_path":"/x","embedding_model":"openai-compat","embedding_api_url":"http://127.0.0.1:1/v1"}' >"$HOME/.mempalace/config.json"; }
minilm() { printf '{"palace_path":"/x"}' >"$HOME/.mempalace/config.json"; }
mcp_on() { printf '{"mcpServers":{"mempalace-light":{"type":"stdio","command":"x"}}}' >"$HOME/.claude.json"; }
mcp_off() { printf '{"mcpServers":{}}' >"$HOME/.claude.json"; }
run() { # run <prompt> [session] — hook stdout (the writer's EPIPE on an early-exit hook is expected)
  python3 -I -c 'import json,sys; print(json.dumps({"prompt": sys.argv[1], "session_id": sys.argv[2], "hook_event_name": "UserPromptSubmit"}))' "$1" "${2:-s1}" 2>/dev/null \
    | bash "$HOOK"
}
hinted() { [ -n "$1" ] && printf '%s' "$1" | python3 -I -c 'import json,sys; d=json.load(sys.stdin); h=d["hookSpecificOutput"]; assert h["hookEventName"]=="UserPromptSubmit" and h["additionalContext"].startswith("🧭")' 2>/dev/null; }

jina; mcp_on
out="$(run '우리 지난번에 돌리던 색인 어디까지 갔어?')"
ok "recall cue on a local-embedder palace → hint (valid hook JSON)" 'hinted "$out"'
ok "hint names the MCP tool when mempalace-light is registered" '[[ "$out" == *mcp__mempalace-light__palace_query* ]]'
ok "ledger row written" '[ "$(wc -l <"$ST/hints.jsonl")" = 1 ]'
ok "ledger is body-free (no prompt words)" '! grep -q -e 색인 -e 지난번 "$ST/hints.jsonl"'
ok "ledger row fields" 'python3 -I -c "import json,sys; r=json.loads(open(sys.argv[1]).readline()); sys.exit(0 if set(r)=={\"ts\",\"session\",\"cue\",\"tool\"} and r[\"tool\"]==\"mcp\" and r[\"session\"]==\"s1\" else 1)" "$ST/hints.jsonl"'
out="$(run '전에 우리가 정했던 롤아웃 순서 기억나?')"
ok "「전에 … 정했던」 fires" 'hinted "$out"'
out="$(run '그 색인 돌리던 거 있잖아')"
ok "「있잖아」 fires" 'hinted "$out"'
out="$(run 'what did we decide last time about the tunnel?')"
ok "English \"last time\" fires" 'hinted "$out"'

# conservative: "before X" and imperatives do not fire
out="$(run '머지 전에 확인해줘')"; ok "「머지 전에 확인해줘」 → nothing" '[ -z "$out" ]'
out="$(run '재시작 전에 말해줘')"; ok "「전에 말해줘」 (imperative) → nothing" '[ -z "$out" ]'
out="$(run '이거 기억해 둬')"; ok "「기억해 둬」 (write request) → nothing" '[ -z "$out" ]'
out="$(run '오늘 색인 상태 보여줘')"; ok "no cue → nothing" '[ -z "$out" ]'

# reply quotes and notices
REPLY=$'[답장 대상 #64668 · node-a]\n지난번에 돌리던 색인은 끝났습니다.\n\n세부 내용\n\n1. (권장) 그대로 진행'
out="$(run "$REPLY")"; ok "cue only inside the Hande reply quote → nothing" '[ -z "$out" ]'
REPLY2=$'[답장 대상 #64668 · node-a]\n끝났습니다.\n\n지난번에 정한 순서대로 해줘'
out="$(run "$REPLY2")"; ok "cue in the operator's reply body → hint" 'hinted "$out"'
out="$(run $'> 지난번에 돌리던 색인\n좋아')"; ok "cue only in a > quote line → nothing" '[ -z "$out" ]'
out="$(run '[external_event: detached_job terminal=success] 지난번 작업 완료')"; ok "external event → nothing" '[ -z "$out" ]'
out="$(run '[node-a] #abc 🔔 ccc-node [DetachedJob] · 지난번 작업')"; ok "fleet notice → nothing" '[ -z "$out" ]'
long="$(python3 -I -c 'print("지난번 " * 700)')"
out="$(run "$long")"; ok "pasted wall of text → nothing" '[ -z "$out" ]'

# gates
mcp_off
out="$(run '지난번에 했던 거 다시 보자')"
ok "no MCP registered → CLI hint" 'hinted "$out" && [[ "$out" == *"mempalace search"* ]]'
minilm
out="$(run '지난번에 했던 거 다시 보자')"; ok "English-model palace → nothing" '[ -z "$out" ]'
out="$(CCC_RECALL_HINT=force run '지난번에 했던 거 다시 보자')"; ok "CCC_RECALL_HINT=force overrides the palace gate" 'hinted "$out"'
jina
out="$(CCC_RECALL_HINT=0 run '지난번에 했던 거')"; ok "kill switch env → nothing" '[ -z "$out" ]'
mkdir -p "$ST"; touch "$ST/off"
out="$(run '지난번에 했던 거')"; ok "kill switch file → nothing" '[ -z "$out" ]'
rm -f "$ST/off"
out="$(CLAUDE_CODE_ENTRYPOINT=sdk-cli run '지난번에 했던 거')"; ok "unattended print run → nothing" '[ -z "$out" ]'
out="$(CLAUDE_CODE_ENTRYPOINT=sdk-cli CCC_RECALL_HINT_UNATTENDED=allow run '지난번에 했던 거')"; ok "unattended allow → hint" 'hinted "$out"'
out="$(printf 'not json' | bash "$HOOK")"; rc=$?
ok "garbage stdin → exit 0, no output" '[ "$rc" = 0 ] && [ -z "$out" ]'
ok "seen.json counts scored prompts" 'python3 -I -c "import json,sys; d=json.load(open(sys.argv[1])); v=list(d.values())[0]; sys.exit(0 if v[\"scored\"]>=10 and v[\"hinted\"]>=5 else 1)" "$ST/seen.json"'

# report: hint at T, palace_query 5 min later in the same session; an excluded session is left out
rm -f "$ST/hints.jsonl"
now="$(date -u +%s)"
iso() { date -u -d "@$1" +%Y-%m-%dT%H:%M:%SZ; }
printf '{"ts":"%s","session":"sA","cue":"jinanbeon","tool":"mcp"}\n{"ts":"%s","session":"sB","cue":"itjanha","tool":"mcp"}\n' "$(iso $((now-3600)))" "$(iso $((now-3600)))" >"$ST/hints.jsonl"
{
  printf '{"type":"assistant","sessionId":"sA","timestamp":"%s","message":{"content":[{"type":"tool_use","name":"mcp__mempalace-light__palace_query","input":{"query":"q"}}]}}\n' "$(iso $((now-3300)))"
  printf '{"type":"assistant","sessionId":"sC","timestamp":"%s","message":{"content":[{"type":"tool_use","name":"Bash","input":{"command":"mempalace search \\"x\\""}}]}}\n' "$(iso $((now-600)))"
  printf '{"type":"assistant","sessionId":"sX","timestamp":"%s","message":{"content":[{"type":"tool_use","name":"mcp__mempalace-light__palace_query","input":{"query":"q"}}]}}\n' "$(iso $((now-600)))"
} >"$TMP/projects/p1/t.jsonl"
echo sX >"$ST/exclude-sessions.txt"
rep="$(python3 -I "$LIB" report 14 --json)"
ok "report: hints 2, calls 2 (excluded session dropped), mcp 1 · cli 1, 1 hint followed within 30 min" \
  'printf "%s" "$rep" | python3 -I -c "import json,sys; r=json.load(sys.stdin); sys.exit(0 if (r[\"hints\"],r[\"calls\"],r[\"calls_by_kind\"],r[\"hints_followed_by_call_30m\"])==(2,2,{\"mcp\":1,\"cli\":1},1) else 1)"'
txt="$(python3 -I "$LIB" report 14)"
ok "report text form prints the review list" '[[ "$txt" == *"원문 검색 호출 2"* ]] && [ "$(grep -c "^  - " <<<"$txt")" = 2 ]'

echo "recall-hint: $pass passed, $fail failed"
[ "$fail" = 0 ]
