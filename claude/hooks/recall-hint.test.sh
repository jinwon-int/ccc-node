#!/usr/bin/env bash
# Tests for recall-hint.sh / lib/recall_hint.py (ccc-node #3131) — the UserPromptSubmit hook that
# names the gotgan search command when the operator's own words carry a recall cue.
# Hermetic: private HOME/state, a synthetic gotgan store + refresh status, and transcripts.
# Asserted: on only where the gotgan refresh is live, conservative cues (imperatives, "before X" and a
# bare 「있잖아」 do not fire), quotes, list items and notices ignored, unattended runs skipped, kill
# switch, valid hook JSON, body-free ledgers, and the report's hint→call join with session exclusion.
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
unset CLAUDE_CODE_ENTRYPOINT CCC_RECALL_HINT CCC_RECALL_HINT_UNATTENDED NUNCHI_HOME GOTGAN_DB CCC_NUNCHI_GOTGAN_STATUS
mkdir -p "$HOME/.nunchi" "$CCC_STATE_DIR" "$TMP/projects/p1"
ST="$CCC_STATE_DIR/recall-hint"
live() { : >"$HOME/.nunchi/gotgan.db"; refreshed 600; }
refreshed() { printf '{"state":"ok","finished_at":%s}' "$(($(date +%s) - $1))" >"$HOME/.nunchi/gotgan-refresh.status.json"; }
run() { # run <prompt> [session] — hook stdout (the writer's EPIPE on an early-exit hook is expected)
  python3 -I -c 'import json,sys; print(json.dumps({"prompt": sys.argv[1], "session_id": sys.argv[2], "hook_event_name": "UserPromptSubmit"}))' "$1" "${2:-s1}" 2>/dev/null \
    | bash "$HOOK"
}
hinted() { [ -n "$1" ] && printf '%s' "$1" | python3 -I -c 'import json,sys; d=json.load(sys.stdin); h=d["hookSpecificOutput"]; assert h["hookEventName"]=="UserPromptSubmit" and h["additionalContext"].startswith("🧭")' 2>/dev/null; }

live
out="$(run '우리 지난번에 돌리던 색인 어디까지 갔어?')"
ok "recall cue on a live gotgan store → hint (valid hook JSON)" 'hinted "$out"'
ok "hint names the gotgan search command, not MemPalace" '[[ "$out" == *"gotgan.py search"* && "$out" != *empalace* ]]'
bytes() { printf '%s' "$1" | python3 -I -c 'import json,sys; print(len(json.load(sys.stdin)["hookSpecificOutput"]["additionalContext"].encode()))'; }
ok "#3401 hint says what to do when nothing is found, and fits the 1,024 bytes a Danso turn keeps for it" \
  '[[ "$out" == *"--also"* && "$out" == *"--since 2w"* ]] && [ "$(bytes "$out")" -le 940 ]'
ok "ledger row written" '[ "$(wc -l <"$ST/hints.jsonl")" = 1 ]'
ok "ledger is body-free (no prompt words)" '! grep -q -e 색인 -e 지난번 "$ST/hints.jsonl"'
ok "ledger row fields" 'python3 -I -c "import json,sys; r=json.loads(open(sys.argv[1]).readline()); sys.exit(0 if set(r)=={\"ts\",\"session\",\"cue\",\"tool\"} and r[\"tool\"]==\"gotgan\" and r[\"session\"]==\"s1\" else 1)" "$ST/hints.jsonl"'
out="$(run '전에 우리가 정했던 롤아웃 순서 기억나?')"
ok "「전에 … 정했던」 fires" 'hinted "$out"'
out="$(run '그 색인 돌리던 거 있잖아')"
ok "「…돌리던 거 있잖아」 fires" 'hinted "$out"'
out="$(run 'what did we decide last time about the tunnel?')"
ok "English \"last time\" fires" 'hinted "$out"'
while IFS= read -r q; do out="$(run "$q")"; ok "fires: $q" 'hinted "$out"'; done <<'EOF'
그 설정 이름이 뭐였지?
단축어 어디까지 했더라?
어제 뉴스 요약 만들기로 했는데 그거 누가 했는지 알아봐줘
어제 표 계산하던 거 이어서 하자
왜 그 부품을 쓰기로 한거지?
네가 지난주에 초안도 만들었지?
전에 공유기 바꿨는데 어떤 모델이었어?
너 그 파일 만들었던 거 기억나?
EOF

# conservative: a thing on screen, "I do not remember", general past forms
while IFS= read -r q; do out="$(run "$q")"; ok "silent: $q" '[ -z "$out" ]'; done <<'EOF'
채팅창에 버튼 있잖아? 그거 오른쪽으로 옮겨줘
오늘 할 일 6건 있잖아 하나씩 풀어보자
그건 잘 기억 안나네
결국 소통하려고 만든 거야
머지 전에 만든 브랜치부터 지워줘
예상했던 것보다 많이 늘었네
방금 했던 거 취소해줘
거기 떠 있던 것 닫아줘
예전 문구는 그대로 둬
어제 방문자 몇 명이야?
EOF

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
out="$(run '1. (권장) 지난번 승인과 같은 범위로 진행')"; ok "an option sent back from a question card → nothing" '[ -z "$out" ]'
out="$(run $'1번으로 가자\n- 지난번 기준을 그대로 쓴다')"; ok "cue only in a pasted list item → nothing" '[ -z "$out" ]'
out="$(run '[external_event: detached_job terminal=success] 지난번 작업 완료')"; ok "external event → nothing" '[ -z "$out" ]'
out="$(run '[node-a] #abc 🔔 ccc-node [DetachedJob] · 지난번 작업')"; ok "fleet notice → nothing" '[ -z "$out" ]'
long="$(python3 -I -c 'print("지난번 " * 700)')"
out="$(run "$long")"; ok "pasted wall of text → nothing" '[ -z "$out" ]'

# gates
refreshed $((49 * 3600))
out="$(run '지난번에 했던 거 다시 보자')"; ok "refresh silent for two days → nothing" '[ -z "$out" ]'
rm -f "$HOME/.nunchi/gotgan-refresh.status.json"
out="$(run '지난번에 했던 거 다시 보자')"; ok "no managed refresh → nothing" '[ -z "$out" ]'
printf '{"state":"ok"' >"$HOME/.nunchi/gotgan-refresh.status.json"
out="$(run '지난번에 했던 거 다시 보자')"; ok "unreadable refresh status → nothing" '[ -z "$out" ]'
rm -f "$HOME/.nunchi/gotgan.db"; refreshed 600
out="$(run '지난번에 했던 거 다시 보자')"; ok "no gotgan store → nothing" '[ -z "$out" ]'
out="$(CCC_RECALL_HINT=force run '지난번에 했던 거 다시 보자')"; ok "CCC_RECALL_HINT=force overrides the store gate" 'hinted "$out"'
live
out="$(CCC_RECALL_HINT=0 run '지난번에 했던 거')"; ok "kill switch env → nothing" '[ -z "$out" ]'
mkdir -p "$ST"; touch "$ST/off"
out="$(run '지난번에 했던 거')"; ok "kill switch file → nothing" '[ -z "$out" ]'
rm -f "$ST/off"
out="$(CLAUDE_CODE_ENTRYPOINT=sdk-cli run '지난번에 했던 거')"; ok "unattended print run → nothing" '[ -z "$out" ]'
out="$(CLAUDE_CODE_ENTRYPOINT=sdk-cli CCC_RECALL_HINT_UNATTENDED=allow run '지난번에 했던 거')"; ok "unattended allow → hint" 'hinted "$out"'
out="$(printf 'not json' | bash "$HOOK")"; rc=$?
ok "garbage stdin → exit 0, no output" '[ "$rc" = 0 ] && [ -z "$out" ]'
ok "seen.json counts scored prompts" 'python3 -I -c "import json,sys; d=json.load(open(sys.argv[1])); v=list(d.values())[0]; sys.exit(0 if v[\"scored\"]>=10 and v[\"hinted\"]>=5 else 1)" "$ST/seen.json"'

# report: hint at T, a gotgan search 5 min later in the same session; an excluded session and a command
# that only writes the tool's name into a file are left out
rm -f "$ST/hints.jsonl"
now="$(date -u +%s)"
iso() { date -u -d "@$1" +%Y-%m-%dT%H:%M:%SZ; }
printf '{"ts":"%s","session":"sA","cue":"jinanbeon","tool":"gotgan"}\n{"ts":"%s","session":"sB","cue":"past-geo","tool":"gotgan"}\n' "$(iso $((now-3600)))" "$(iso $((now-3600)))" >"$ST/hints.jsonl"
call() { # call <session> <age-seconds> <command>
  python3 -I -c 'import json,sys; print(json.dumps({"type": "assistant", "sessionId": sys.argv[1], "timestamp": sys.argv[2], "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": sys.argv[3]}}]}}))' "$1" "$(iso $((now - $2)))" "$3"
}
{
  call sA 3300 'python3 ~/.claude/hooks/nunchi/gotgan.py search "색인 재측정" -n 5'
  call sC 600 'mempalace search "x"'
  call sX 600 'python3 ~/.claude/hooks/nunchi/gotgan.py show 12'
  call sD 600 $'cat > note.md <<\'EOF\'\npython3 gotgan.py search "x"\nEOF\ngit add note.md'
  call sD 600 'python3 gotgan.py status'
} >"$TMP/projects/p1/t.jsonl"
echo sX >"$ST/exclude-sessions.txt"
rep="$(python3 -I "$LIB" report 14 --json)"
CASES=0
while IFS= read -r c; do
  got="$(python3 -I -c 'import importlib.util,sys
s=importlib.util.spec_from_file_location("rh",sys.argv[1]); m=importlib.util.module_from_spec(s); s.loader.exec_module(m)
print(",".join(m._call_kinds(sys.argv[2])))' "$LIB" "${c#*|}")"
  CASES=$((CASES+1)); ok "call count [${c%%|*}]: ${c#*|}" '[ "$got" = "${c%%|*}" ]'
done <<'EOF'
gotgan|G=~/.claude/hooks/nunchi/gotgan.py; python3 $G search "색인" -n 5
gotgan|G="$HOME/.claude/hooks/nunchi/gotgan.py" && python3 "$G" show 12
gotgan|G='python3 /srv/x/gotgan.py'; ${G} search "색인"
gotgan|cd /tmp; GG=/x/gotgan.py; timeout 60 python3 $GG search a | head
|G=~/.claude/hooks/nunchi/gotgan.py; python3 $G status
|G=/x/gotgan.py; python3 $GX search a
|G=/x/other.py; python3 $G search a
|G=/x/gotgan.py; ls "$G"; rg search .
EOF
ok "every call-count case ran" '[ "$CASES" = 8 ]'
ok "report: hints 2, calls 2 (excluded session dropped), gotgan 1 · mempalace 1, 1 hint followed within 30 min" \
  'printf "%s" "$rep" | python3 -I -c "import json,sys; r=json.load(sys.stdin); sys.exit(0 if (r[\"hints\"],r[\"calls\"],r[\"calls_by_kind\"],r[\"hints_followed_by_call_30m\"])==(2,2,{\"gotgan\":1,\"mempalace\":1},1) else 1)"'
txt="$(python3 -I "$LIB" report 14)"
ok "report text form prints the review list" '[[ "$txt" == *"원문 검색 호출 2"* ]] && [ "$(grep -c "^  - " <<<"$txt")" = 2 ]'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
