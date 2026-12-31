#!/usr/bin/env bash
# Tests for gotgan.py — nunchi's own verbatim store (#2331).
# Fully isolated: GOTGAN_DB/NUNCHI_HOME point into a temp dir, embeddings are
# forced off for nunchi.py's fact vectors, MemPalace CLI is a PATH stub.
# shellcheck disable=SC2034  # $out/$st are read inside ok()'s eval strings
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
GG="$HERE/gotgan.py"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$HERE/../lib/test-stub.sh"
ccc_test_reset_hook_env

pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; echo "  cond: $2"; fi; }

export NUNCHI_HOME="$TMP/nunchi-home"
export GOTGAN_DB="$NUNCHI_HOME/gotgan.db"
export GOTGAN_EMBED=off
mkdir -p "$TMP/claude/p1" "$TMP/codex" "$TMP/piri" "$TMP/bin"

python3 - "$TMP" <<'PY'
import json, sys
T = sys.argv[1]
def w(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")
w(f"{T}/claude/p1/s1.jsonl", [
    {"type": "user", "sessionId": "s1", "timestamp": "2026-10-14T01:00:00Z",
     "message": {"role": "user", "content": "포괄위임 배정제도 개편안 PR #2331 확인해줘"}},
    {"type": "assistant", "sessionId": "s1", "timestamp": "2026-10-14T01:00:05Z",
     "message": {"content": [
         {"type": "text", "text": "chromadb 핀 1.5.9 보류<system-reminder>REMINDER-LEAK</system-reminder>"},
         {"type": "tool_use", "name": "Bash", "input": {"command": "TOOLUSE-LEAK"}}]}},
    {"type": "user", "sessionId": "s1",
     "message": {"content": [{"type": "tool_result", "content": "TOOLRESULT-LEAK"}]}},
    {"type": "user", "isMeta": True, "sessionId": "s1", "message": {"content": "META-LEAK"}},
    {"type": "user", "sessionId": "s1", "message": {"content": "<command-name>/clear</command-name>"}},
])
w(f"{T}/codex/r1.jsonl", [
    {"type": "response_item", "timestamp": "2026-10-13T00:00:00Z",
     "payload": {"type": "message", "role": "assistant",
                 "content": [{"type": "output_text", "text": "강제경매 우선신청 스케줄 정리 완료"}]}},
    {"type": "response_item", "payload": {"type": "message", "role": "user",
     "content": [{"type": "input_text", "text": "summarize [nunchi-codex-feed-816]"}]}},
    {"type": "response_item", "payload": {"type": "reasoning", "content": "REASONING-LEAK"}},
])
w(f"{T}/piri/p1.jsonl", [
    {"type": "message", "timestamp": "2026-10-12T00:00:00Z",
     "message": {"role": "user", "content": [{"type": "text", "text": "공매 진행중 세대 확인"}]}},
])
PY

s() { python3 "$GG" search "$1" -n "${2:-3}"; }

# ---- 1. index three providers ------------------------------------------------
out="$(python3 "$GG" index claude "$TMP/claude")"
ok "claude index adds 2 chunks" 'grep -q "\"chunks_added\": 2" <<<"$out"'
out="$(python3 "$GG" index codex "$TMP/codex")"
ok "codex index adds 1 chunk (feed prompt + reasoning dropped)" 'grep -q "\"chunks_added\": 1" <<<"$out"'
out="$(python3 "$GG" index piri "$TMP/piri")"
ok "piri index adds 1 chunk" 'grep -q "\"chunks_added\": 1" <<<"$out"'
ok "db is owner-only" '[ "$(stat -c %a "$GOTGAN_DB")" = 600 ]'

# ---- 2. idempotent re-index ----------------------------------------------------
out="$(python3 "$GG" index claude "$TMP/claude")"
ok "re-index is a no-op" 'grep -q "\"chunks_added\": 0" <<<"$out"'

# ---- 3. lexical recall ---------------------------------------------------------
ok "2-syllable Korean term hits via bigram phrase" 'grep -q "배정제도" <<<"$(s 배정)"'
ok "longer Korean term with particle hits" 'grep -q "우선신청" <<<"$(s "우선신청은 어떻게")"'
ok "identifier hits" 'grep -q "#2331" <<<"$(s "#2331")"'
ok "mixed ascii+korean hits" 'grep -q "chromadb" <<<"$(s "chromadb 핀")"'
ok "provider label on excerpt line" 'grep -qE "^#[0-9]+ \[codex 2026-10-13\] AGENT:" <<<"$(s 강제경매)"'
ok "non-adjacent bigrams do not match" '[ -z "$(s "배개")" ]'
ok "two-letter identifier hits (v1 dropped it)" 'grep -q "#2331" <<<"$(s PR)"'
ok "a word that only shares syllables does not match" '[ -z "$(s 제도권)" ] && [ -z "$(s 배정표)" ]'
ok "a question word matches without its particle" 'grep -q "배정제도" <<<"$(s "배정제도를")"'
ok "unknown term returns nothing" '[ -z "$(s 존재하지않는단어)" ]'

# ---- 4. excluded content never indexed -----------------------------------------
for leak in REMINDER-LEAK TOOLUSE-LEAK TOOLRESULT-LEAK META-LEAK REASONING-LEAK nunchi-codex-feed-816 clear; do
  ok "excluded: $leak" '[ -z "$(s "$leak")" ]'
done

# ---- 5. incremental append + rewrite -------------------------------------------
printf '%s\n' '{"type":"user","sessionId":"s1","timestamp":"2026-10-15T00:00:00Z","message":{"content":"신규 줄 감지 확인"}}' >> "$TMP/claude/p1/s1.jsonl"
printf '%s' '{"type":"user","message":{"content":"반쯤 쓰인 줄"' >> "$TMP/claude/p1/s1.jsonl"
out="$(python3 "$GG" index claude "$TMP/claude")"
ok "append indexes only the new complete line" 'grep -q "\"chunks_added\": 1" <<<"$out"'
ok "half-written tail is not indexed yet" '[ -z "$(s "반쯤")" ]'
printf '%s\n' '{"type":"user","sessionId":"s9","message":{"content":"교체된 파일 내용"}}' > "$TMP/claude/p1/s1.jsonl"
python3 "$GG" index claude "$TMP/claude" >/dev/null
ok "rewritten file drops stale chunks" '[ -z "$(s 배정)" ]'
ok "rewritten file indexes new content" 'grep -q "교체된" <<<"$(s 교체된)"'

# ---- 6. symlink / foreign file guard -------------------------------------------
mkdir -p "$TMP/claude/p2" "$TMP/outside"
printf '%s\n' '{"type":"user","message":{"content":"심볼릭 링크 유출"}}' > "$TMP/outside/x.jsonl"
ln -s "$TMP/outside/x.jsonl" "$TMP/claude/p2/link.jsonl"
python3 "$GG" index claude "$TMP/claude" >/dev/null
ok "symlinked transcript is skipped" '[ -z "$(s 심볼릭)" ]'

# ---- 6b. self-echo + automation exclusion (shadow: 16% of the node index) --------
mkdir -p "$TMP/claude/p3" "$TMP/claude/-tmp-ccc-claude-distill-x1"
printf '%s\n' '{"type":"user","message":{"content":"아래는 peer 메모리(요약 사실)와 MemPalace(원문 발췌)에서 검색한 근거다. 질문: 에코질문"}}' \
  '{"type":"assistant","message":{"content":[{"type":"text","text":"합성답변 에코"}]}}' > "$TMP/claude/p3/synth.jsonl"
printf '%s\n' '{"type":"user","message":{"content":"디스틸 입력 본문"}}' > "$TMP/claude/-tmp-ccc-claude-distill-x1/d.jsonl"
printf '%s\n' '{"type":"user","message":{"content":"[external_event: github_pr_checks terminal=failure]"}}' \
  '{"type":"user","message":{"content":"<ccc_skill_advice>스킬안내잡음</ccc_skill_advice>진짜 질문 본문"}}' > "$TMP/claude/p3/noise.jsonl"
python3 "$GG" index claude "$TMP/claude" >/dev/null
ok "synthesis prompt session not indexed" '[ -z "$(s 에코질문)" ] && [ -z "$(s 합성답변)" ]'
printf '%s\n' '{"type":"assistant","message":{"content":[{"type":"text","text":"나중에 붙은 합성 응답"}]}}' >> "$TMP/claude/p3/synth.jsonl"
python3 "$GG" index claude "$TMP/claude" >/dev/null
ok "synthesis session stays excluded on append" '[ -z "$(s "나중에 붙은")" ]'
ok "distill working dir not indexed" '[ -z "$(s 디스틸)" ]'
ok "bridge external_event line dropped" '[ -z "$(s github_pr_checks)" ]'
ok "skill advice block stripped, message kept" '[ -z "$(s 스킬안내잡음)" ] && grep -q "진짜 질문" <<<"$(s 진짜)"'

# ---- 6c. codex harness preambles are not the owner speaking (P3-2) -------------
python3 - "$TMP" <<'PY'
import json, sys
T = sys.argv[1]
def u(t): return {"type": "response_item", "timestamp": "2026-10-18T00:00:00Z",
                  "payload": {"type": "message", "role": "user",
                              "content": [{"type": "input_text", "text": t}]}}
rows = [
    u("# AGENTS.md instructions\n\n<INSTRUCTIONS>\n<!-- ccc-node:codex-memory:begin -->AGENTSLEAK"),
    u("<codex_internal_context source=\"goal\">\nContinue working GOALLEAK</codex_internal_context>"),
    u("<recommended_plugins>\nPLUGINLEAK</recommended_plugins>"),
    u("<environment_context>\n  <current_date>2026-07-21</current_date>ENVLEAK</environment_context>"),
    u("실제 코덱스 질문 본문 확인"),
    {"type": "response_item", "timestamp": "2026-10-18T00:00:05Z",
     "payload": {"type": "message", "role": "assistant",
                 "content": [{"type": "output_text", "text": "코덱스 답변 본문"}]}},
]
with open(f"{T}/codex/r2.jsonl", "w", encoding="utf-8") as f:
    f.write("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")
PY
out="$(python3 "$GG" index codex "$TMP/codex")"
ok "codex harness preambles dropped, real turns kept (2 chunks)" 'grep -q "\"chunks_added\": 2" <<<"$out"'
for leak in AGENTSLEAK GOALLEAK PLUGINLEAK ENVLEAK; do
  ok "excluded codex harness: $leak" '[ -z "$(s "$leak")" ]'
done
ok "real codex user turn indexed" 'grep -q "실제 코덱스" <<<"$(s "실제 코덱스")"'

# ---- 6d. prune drops rows an older indexer admitted ----------------------------
python3 - "$GOTGAN_DB" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
for body in ("<environment_context>OLDENVLEAK</environment_context>",
             "아래는 peer 메모리(요약 사실)와 MemPalace OLDSYNTHLEAK"):
    cur = c.execute("INSERT INTO chunks(provider,scope,session,path,seq,ts,role,body,hash)"
                    " VALUES('codex','','old','/old/r.jsonl',0,NULL,'USER',?,?)", (body, body))
    c.execute("INSERT INTO tok(rowid, t) VALUES(?,?)", (cur.lastrowid, body.lower().strip("<>/")))
c.commit()
PY
ok "stale harness/self-prompt rows are searchable before prune" 'grep -q OLDENVLEAK <<<"$(s OLDENVLEAK)"'
out="$(python3 "$GG" prune)"
ok "prune reports both classes" 'grep -q "\"codex_harness\": 1" <<<"$out" && grep -q "\"self_prompt\": 1" <<<"$out" && grep -q "\"pruned\": 2" <<<"$out"'
ok "pruned rows gone from search" '[ -z "$(s OLDENVLEAK)" ] && [ -z "$(s OLDSYNTHLEAK)" ]'
ok "prune is idempotent" 'python3 "$GG" prune | qgrep "\"pruned\": 0"'
ok "prune on absent db reports absent, rc 0" 'GOTGAN_DB="$TMP/none.db" python3 "$GG" prune | qgrep "\"state\": \"absent\""'

# ---- 6e. per-run byte budget (Termux RSS ceiling) --------------------------------
mkdir -p "$TMP/claude/big"
python3 - "$TMP/claude/big" <<'PY'
import json, sys
root = sys.argv[1]
line = lambda i, f: json.dumps({"type": "user", "sessionId": f, "timestamp": "2026-10-18T00:00:00Z",
                                "message": {"content": f"예산 테스트 {f} 줄 {i} " + "x" * 600}}, ensure_ascii=False)
for f in ("b1", "b2", "b3"):
    with open(f"{root}/{f}.jsonl", "w", encoding="utf-8") as fh:   # ~700 KB each
        fh.write("\n".join(line(i, f) for i in range(1000)) + "\n")
with open(f"{root}/long.jsonl", "w", encoding="utf-8") as fh:        # one 1.5 MB line
    fh.write(json.dumps({"type": "user", "sessionId": "long",
                         "message": {"content": "한줄거대 " + "y" * 1_500_000}}) + "\n")
PY
out="$(GOTGAN_RUN_BYTES=1048576 python3 "$GG" index claude "$TMP/claude")"
ok "budget run reads about one budget's worth and reports pending files" \
  'python3 -c "import json,sys; d=json.loads(sys.argv[1]); sys.exit(0 if d[\"run_bytes\"]==1048576 and 0<d[\"bytes_read\"]<=1048576+800 and d[\"files_pending\"]>=1 else 1)" "$out"'
ok "budget run indexes less than everything" 'python3 -c "import json,sys; sys.exit(0 if json.loads(sys.argv[1])[\"chunks_added\"] < 3000 else 1)" "$out"'
for _ in 1 2 3 4; do out="$(GOTGAN_RUN_BYTES=1048576 python3 "$GG" index claude "$TMP/claude")"; done
ok "backlog drains across runs" 'grep -q "\"files_pending\": 0" <<<"$out" && grep -q "\"chunks_added\": 0" <<<"$out"'
ok "every budgeted line landed exactly once" '[ "$(python3 -c "
import sqlite3, os; c = sqlite3.connect(os.environ[\"GOTGAN_DB\"])
print(c.execute(\"SELECT COUNT(*) FROM chunks WHERE session IN (\x27b1\x27,\x27b2\x27,\x27b3\x27)\").fetchone()[0])")" = 3000 ]'
ok "a single line larger than the budget still makes progress" 'grep -q "한줄거대" <<<"$(s 한줄거대)"'
ok "GOTGAN_RUN_BYTES below the floor is clamped to 1 MiB" 'GOTGAN_RUN_BYTES=10 python3 "$GG" index claude "$TMP/claude" | qgrep "\"run_bytes\": 1048576"'
ok "malformed GOTGAN_RUN_BYTES falls back to the default" 'GOTGAN_RUN_BYTES=abc python3 "$GG" index claude "$TMP/claude" | qgrep "\"run_bytes\": 67108864"'

# ---- 6f. schema 2: long messages, conversations, copies, commit ids --------------
mkdir -p "$TMP/claude/v2"
python3 - "$TMP/claude/v2" <<'PY'
import json, sys
root = sys.argv[1]
def w(name, session, *texts):
    with open(f"{root}/{name}.jsonl", "w", encoding="utf-8") as fh:
        for i, text in enumerate(texts):
            fh.write(json.dumps({"type": "user" if i % 2 == 0 else "assistant", "sessionId": session,
                                 "timestamp": f"2026-10-1{i % 10}T00:00:00Z",
                                 "message": {"content": text}}, ensure_ascii=False) + "\n")
w("long", "long2", "첫머리표식 " + "본문 문장입니다. " * 900 + "꼬리표식 마지막 줄")
w("talk-a", "talk-a", "냉장고 필터 교체 주기 알려줘", "여섯 달마다 바꾸면 됩니다", "주문 번호는 어디 적었지")
w("talk-b", "talk-b", "자전거 바퀴 상담", "바람을 넣으세요", "주문 번호는 어디 적었지")
w("many", "many", *[f"도배단어 {i}번째 이야기" for i in range(6)])
w("other", "other", "도배단어 다른 대화")
w("copy1", "copy1", "똑같은 안내문을 두 번 받았습니다")
w("copy2", "copy2", "똑같은  안내문을 두 번\n받았습니다")
w("sha", "sha", "머지 커밋은 c3ce5c8722d0aa41 입니다", "짧게는 d5c5e739 로 적었다")
PY
python3 "$GG" index claude "$TMP/claude" >/dev/null
hits() { python3 "$GG" search "$1" -n "${2:-10}" --json | python3 -c "import json,sys; print(' '.join(h['session'] for h in json.load(sys.stdin)))"; }
ok "the end of a message longer than 4,000 characters is searchable" 'grep -q "꼬리표식" <<<"$(s 꼬리표식)"'
ok "the excerpt shows the matching part, not the start" '! grep -q "첫머리표식" <<<"$(s 꼬리표식 1)"'
longest() { python3 "$GG" search 꼬리표식 -n 1 --json "$@" | python3 -c "import json,sys; print(len(json.load(sys.stdin)[0]['excerpt'].strip('…')))"; }
ok "#3326 the command shows 900 characters of a long message" '[ "$(longest)" = 900 ]'
ok "#3326 --width sets how much is shown" '[ "$(longest --width 200)" = 200 ] && [ "$(longest --width 1000)" = 1000 ]'
ok "#3326 --width takes only a number above zero" '! longest --width 0 2>/dev/null && ! longest --width -5 2>/dev/null && ! longest --width x 2>/dev/null'
ok "#3326 other callers keep their own length" '[ "$(python3 -c "import sys; sys.path.insert(0, \"$HERE\"); import gotgan; print(len(gotgan.search(\"꼬리표식\", 1)[0][\"excerpt\"].strip(\"…\")))")" = 300 ]'
ok "a message is found by what its conversation is about" '[ "$(hits "냉장고 필터 주문 번호" 2 | cut -d" " -f1)" = talk-a ] && [ "$(hits "자전거 바퀴 주문 번호" 2 | cut -d" " -f1)" = talk-b ]'
ok "one conversation holds at most two places" '[ "$(hits 도배단어 | tr " " "\n" | grep -c "^many$")" = 2 ] && hits 도배단어 | qgrep other'
ok "copies of one message are folded" '[ "$(hits "똑같은 안내문을" | wc -w)" = 1 ]'
ok "an abbreviated commit id finds the longer one" 'grep -q c3ce5c8722d0aa41 <<<"$(s c3ce5c87)"'
ok "... also when the question has other words" 'grep -q c3ce5c8722d0aa41 <<<"$(s "c3ce5c87 도배단어" 4)"'
ok "a full commit id finds the abbreviated one" 'grep -q d5c5e739 <<<"$(s d5c5e73911aa22bb33cc44dd55ee66ff77008899)"'

# a rewritten transcript must not leave its old words in the conversation row
printf '%s\n' '{"type":"user","sessionId":"talk-b","message":{"content":"주문 번호는 어디 적었지"}}' > "$TMP/claude/v2/talk-b.jsonl"
python3 "$GG" index claude "$TMP/claude" >/dev/null
ok "a rewritten transcript drops its old words from the conversation" '[ -z "$(s 자전거)" ] && [ "$(python3 - <<PY
import os, sqlite3
c = sqlite3.connect(os.environ["GOTGAN_DB"])
print(c.execute("SELECT COUNT(*) FROM stok WHERE stok MATCH ?", ("\"자전\"",)).fetchone()[0], c.execute("SELECT COUNT(*) FROM dirty").fetchone()[0])
PY
)" = "0 0" ]'

# ---- 6f''. the caller's own conversation (#3327) -------------------------------------
# What is still in the caller's context is left out; what a compaction dropped is not.
OWN="0f0e0d0c-1111-2222-3333-444455556666"
THREAD="0a0b0c0d-7777-8888-9999-000011112222"
python3 - "$TMP/claude/v2" "$TMP/codex" "$OWN" "$THREAD" <<'PY'
import json, os, sys
root, codex, own, thread = sys.argv[1:5]
def say(text, minute, kind="user", session=own):
    return {"type": kind, "sessionId": session, "timestamp": f"2026-10-20T01:{minute:02d}:00.000Z",
            "message": {"content": text}}
def w(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows))
w(f"{root}/{own}.jsonl", [
    say("은하수표식 압축 전 이야기", 1),
    {"type": "system", "subtype": "compact_boundary", "sessionId": own, "timestamp": "2026-10-20T01:05:00.000Z"},
    say("은하수표식 압축 뒤 이야기", 6),
    say('인용문 "subtype":"compact_boundary" 은하수표식', 7, "assistant")])
w(f"{root}/{own}/subagents/agent-a.jsonl", [say("은하수표식 하위 작업 지시", 8)])
w(f"{root}/older.jsonl", [say("은하수표식 지난 대화", 0, session="older")])
w(f"{root}/fresh.jsonl", [say("은하수표식 압축 없는 대화", 9, session="fresh-session-id")])
w(f"{codex}/rollout-2026-10-20T01-00-00-{thread}.jsonl", [
    {"type": "response_item", "timestamp": "2026-10-20T01:01:00Z", "payload": {"type": "message", "role": "user",
     "content": [{"type": "input_text", "text": "해왕성표식 압축 전"}]}},
    {"type": "compacted", "timestamp": "2026-10-20T01:02:00Z", "payload": {"message": ""}},
    {"type": "response_item", "timestamp": "2026-10-20T01:03:00Z", "payload": {"type": "message", "role": "user",
     "content": [{"type": "input_text", "text": "해왕성표식 압축 뒤"}]}}])
PY
python3 "$GG" index claude "$TMP/claude" >/dev/null; python3 "$GG" index codex "$TMP/codex" >/dev/null
unset CLAUDE_CODE_SESSION_ID CODEX_THREAD_ID
own() { CLAUDE_CODE_SESSION_ID="$OWN" python3 "$GG" search "$@" -n 10; }
ok "outside a session nothing is left out" '[ "$(hits 은하수표식 | wc -w)" = 4 ]'
ok "what is still in the caller's context is left out, subagents included" 'out="$(own 은하수표식)"; ! grep -qE "압축 뒤|하위 작업|인용문" <<<"$out" && grep -q "지난 대화" <<<"$out"'
ok "what a compaction dropped stays searchable" 'grep -q "압축 전 이야기" <<<"$(own 은하수표식)"'
ok "--own searches all of it" 'grep -qE "압축 뒤|하위 작업|인용문" <<<"$(own 은하수표식 --own)"'
ok "a conversation never compacted is left out whole" 'out="$(CLAUDE_CODE_SESSION_ID=fresh-session-id python3 "$GG" search 은하수표식 -n 10)"; ! grep -q "압축 없는 대화" <<<"$out" && grep -q "지난 대화" <<<"$out"'
ok "a Codex thread is matched by the end of its file name" 'out="$(CODEX_THREAD_ID="$THREAD" python3 "$GG" search 해왕성표식 -n 10)"; grep -q "압축 전" <<<"$out" && ! grep -q "압축 뒤" <<<"$out"'
ok "an unknown or odd session id changes nothing" '[ "$(CLAUDE_CODE_SESSION_ID="%" python3 "$GG" search 은하수표식 -n 10)" = "$(CLAUDE_CODE_SESSION_ID=nobody-here-1 python3 "$GG" search 은하수표식 -n 10)" ] && [ "$(CLAUDE_CODE_SESSION_ID="%" python3 "$GG" search 은하수표식 -n 10 | wc -l)" = 4 ]'

# ---- 6f-2. filters, neighbours, words said together (#3328) --------------------------
python3 - "$TMP/claude/v2" <<'PY'
import json, sys
from datetime import datetime, timedelta, timezone
root = sys.argv[1]
def w(name, rows):
    with open(f"{root}/{name}.jsonl", "w", encoding="utf-8") as fh:
        for kind, ts, text in rows:
            fh.write(json.dumps({"type": kind, "sessionId": name, "timestamp": ts, "message": {"content": text}},
                                ensure_ascii=False) + "\n")
def ago(**k):
    return (datetime.now(timezone.utc) - timedelta(**k)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
w("dated", [("user", "2026-10-01T14:59:59.000Z", "목성표식 십월 첫날 끝"),            # 23:59:59 in Seoul
            ("assistant", "2026-10-01T15:00:00.000Z", "목성표식 십월 둘째 날 시작")])
w("dated2", [("user", "2026-10-05T03:00:00.000Z", "목성표식 십월 닷새")])
w("lately", [("user", ago(hours=1), "목성표식 한 시간 전"), ("user", ago(days=3), "목성표식 사흘 전")])
w("talk", [("user" if i % 2 else "assistant", f"2026-10-02T0{i}:00:00.000Z", f"대화차례 {i}번" + " 다섯째 망고" * (i == 4)) for i in range(9)])
filler = "다른 이야기를 길게 적습니다. " * 30
w("apart", [("user", "2026-10-02T00:00:00.000Z", f"천왕성 {filler} 망원경 {filler} 렌즈")])
w("near", [("user", "2026-10-02T00:00:00.000Z", f"{filler} 천왕성 망원경 렌즈 {filler}")])
PY
python3 "$GG" index claude "$TMP/claude" >/dev/null
seoul() { TZ=Asia/Seoul python3 "$GG" search 목성표식 -n 10 "$@" 2>/dev/null; }
ok "--until counts the whole local day, --since starts at its first moment" '[ "$(seoul --until 2026-10-01 | wc -l)" = 1 ] && [ "$(seoul --since 2026-10-02 --until 2026-10-02 | wc -l)" = 1 ] && seoul --since 2026-10-02 --until 2026-10-02 | qgrep "둘째 날"'
ok "a hit shows its local day, the one --since is read with" 'seoul --since 2026-10-02 --until 2026-10-02 | qgrep "claude 2026-10-02"'
ok "--since takes hours, days and weeks" '[ "$(seoul --since 2h | wc -l)" = 1 ] && [ "$(seoul --since 4d | wc -l)" = 2 ] && [ "$(seoul --since 1w --until 2d | wc -l)" = 1 ]'
ok "--role narrows to one speaker" '[ "$(seoul --role agent | wc -l)" = 1 ] && [ "$(seoul --role user | wc -l)" = 4 ]'
ok "a narrowed search runs the word search once, not once per message" 'python3 - "$HERE" <<"PY"
import sqlite3, sys
sys.path.insert(0, sys.argv[1])
import gotgan
con = sqlite3.connect(":memory:")
con.execute("CREATE TABLE chunks(id INTEGER PRIMARY KEY, ts TEXT, role TEXT, scope TEXT, session TEXT)")
con.execute("CREATE VIRTUAL TABLE tok USING fts5(t)")
for asked in ({"since": "2026"}, {"until": "2026"}, {"role": "user"}, {"scope": "a"}, {"rooms": ["a"]}):
    sql, args = gotgan._limits(**asked)
    plan = con.execute(f"EXPLAIN QUERY PLAN SELECT rowid FROM tok WHERE tok MATCH ?{sql} ORDER BY rank LIMIT 5", ["x", *args]).fetchall()
    assert any("VIRTUAL TABLE" in row[3] for row in plan) and not any("VIRTUAL TABLE" in row[3] and ":=" in row[3] for row in plan), (asked, plan)
PY'
ok "a time that cannot be read is refused" '! python3 "$GG" search 목성표식 --since 언젠가 >/dev/null 2>&1'
num="$(python3 "$GG" search "대화차례 다섯째 망고" -n 1 2>/dev/null | cut -d" " -f1)"
ok "show prints the messages around a hit, in order" 'out="$(python3 "$GG" show "$num")"; [ "$(grep -oE "[0-9]번" <<<"$out" | tr -d "\n")" = "2번3번4번5번6번7번8번" ] && grep "^▶" <<<"$out" | qgrep "대화차례 4번"'
ok "show -B/-A set how many, and stop at the ends" '[ "$(python3 "$GG" show "$num" -B 99 -A 0 | wc -l)" = 5 ]'
ok "show of an unknown number is empty, rc 1" 'out="$(python3 "$GG" show 99999999)"; [ $? = 1 ] && [ -z "$out" ]'
ok "words said together outrank the same words far apart" '[ "$(hits "천왕성 망원경 렌즈" 1)" = near ]'

# ---- 6f-3. one question in several wordings (#3401) ----------------------------------
python3 - "$TMP/claude/v2" <<'PY'
import json, sys
root = sys.argv[1]
def w(name, *rows):
    with open(f"{root}/{name}.jsonl", "w", encoding="utf-8") as fh:
        for ts, text in rows:
            fh.write(json.dumps({"type": "user", "sessionId": name, "timestamp": ts, "message": {"content": text}},
                                ensure_ascii=False) + "\n")
w("asked", ("2026-10-02T00:00:00Z", "금성탐사 일정표 초안"))
w("worded", ("2026-10-20T00:00:00Z", "샛별관측 로켓발사 계획서"))
w("fits1", ("2026-10-02T00:00:00Z", "수정렌즈 받침대 연마"))
w("fits2", ("2026-10-02T00:00:00Z", "받침대 덮개 조립"))
w("fits3", ("2026-10-02T00:00:00Z", "수정렌즈 덮개 도색"))
w("in-all", ("2026-10-02T00:00:00Z", "수정렌즈 받침대 덮개"))
w("crowd", *[("2026-10-02T00:00:00Z", f"샛별관측 {i}번째 기록") for i in range(5)])
PY
python3 "$GG" index claude "$TMP/claude" >/dev/null
also() { python3 "$GG" search "$@" -n 10 --json | python3 -c "import json,sys; print(' '.join(h['session'] for h in json.load(sys.stdin)))"; }
ok "a wording finds what the question misses" '[ "$(also 금성탐사)" = asked ] && also 금성탐사 --also 샛별관측 | qgrep worded'
ok "the best hit of the question stays first, whatever the wordings agree on" '[ "$(also 금성탐사 --also "샛별관측 로켓발사" --also "로켓발사 계획서" | cut -d" " -f1,2)" = "asked worded" ]'
ok "a message every wording half fits comes before the ones that fit a single wording" '[ "$(also "수정렌즈 받침대 연마" | cut -d" " -f1)" = fits1 ] && [ "$(also 없는낱말임 --also "수정렌즈 받침대 연마" --also "받침대 덮개 조립" --also "수정렌즈 덮개 도색" | cut -d" " -f1)" = in-all ]'
ok "one conversation still holds at most two places" '[ "$(also 금성탐사 --also "샛별관측 기록" --also "번째 기록" | tr " " "\n" | grep -c "^crowd$")" = 2 ]'
ok "the filters hold for every wording" '[ "$(also 금성탐사 --also 샛별관측 --also 로켓발사 --since 2026-10-15)" = worded ]'
ok "a blank or repeated wording changes nothing" '[ "$(python3 "$GG" search 금성탐사 --json)" = "$(python3 "$GG" search 금성탐사 --also "" --also " " --also 금성탐사 --json)" ]'
ok "the excerpt shows the words of the wording that found it" 'python3 "$GG" search 없는낱말임 --also 꼬리표식 -n 1 2>/dev/null | qgrep 꼬리표식'

# ---- 6f'. what must not leave (or enter) the store --------------------------------
# Built at run time, so no secret-like or phone-like literal is committed.
FAKE_KEY="gh""p_$(printf 'a1B2%.0s' 1 2 3 4 5 6 7 8)"
FAKE_PHONE="010-$(printf '5%.0s' 1 2 3 4)-$(printf '7%.0s' 1 2 3 4)"
python3 - "$TMP/claude/v2/private.jsonl" "$FAKE_KEY" "$FAKE_PHONE" <<'PY'
import json, sys
path, key, phone = sys.argv[1:4]
with open(path, "w", encoding="utf-8") as fh:
    for text in (f"열쇠꾸러미 값은 {key} 입니다", f"꽃집사장님 연락처는 {phone} 이고 실행 번호는 50941470697 이다"):
        fh.write(json.dumps({"type": "user", "sessionId": "private", "message": {"content": text}}, ensure_ascii=False) + "\n")
PY
python3 "$GG" index claude "$TMP/claude" >/dev/null
ok "a credential never enters the store" '! grep -qaF "$FAKE_KEY" "$GOTGAN_DB" "$GOTGAN_DB-wal" 2>/dev/null && grep -q "열쇠꾸러미 값은 .REDACTED_CREDENTIAL" <<<"$(s 열쇠꾸러미)"'
ok "a phone number is masked on the way out, other numbers are not" 'out="$(s 꽃집사장님)"; grep -q "REDACTED_PERSONAL_NUMBER" <<<"$out" && ! grep -qF "$FAKE_PHONE" <<<"$out" && grep -q 50941470697 <<<"$out"'
ok "show masks personal numbers too" 'n="$(python3 "$GG" search 꽃집사장님 -n 1 2>/dev/null | cut -d" " -f1)"; out="$(python3 "$GG" show "$n")"; grep -q REDACTED_PERSONAL_NUMBER <<<"$out" && ! grep -qF "$FAKE_PHONE" <<<"$out"'
ok "ids, dates and versions are not taken for personal numbers" 'python3 - "$HERE" <<PY
import sys
sys.path.insert(0, sys.argv[1])
import session_redact as r
f = "5" * 4
masked = [f"010-1234-{f}", f"0101234{f}", f"+82 10-1234-{f}", "900101-1" + "2" * 6, "-".join([f] * 4)]
kept = ["7932526452", "50941470697", "1797901200621", "2026-12-22", "v2.1.318", "192.168.10.1", f"02-2650-{f}",
        "0123456789", "550e8400-e29b-41d4-a716-446655440000"]
sys.exit(0 if all(r.mask_personal(x) == r.PERSONAL_MARKER for x in masked) and all(r.mask_personal(x) == x for x in kept) else 1)
PY'

# ---- 6g. upgrade of a v1 store ------------------------------------------------------
mkdir -p "$TMP/up/tr" "$TMP/up/nh"
FAKE_KEY="$FAKE_KEY" python3 - "$TMP/up" <<'PY'
import json, os, sqlite3, sys
root = sys.argv[1]
long_text = "옛표식 " + "가운데 문장입니다. " * 700 + "잘렸던꼬리 끝"
with open(f"{root}/tr/on-disk.jsonl", "w", encoding="utf-8") as fh:
    fh.write(json.dumps({"type": "user", "sessionId": "on-disk", "message": {"content": long_text}},
                        ensure_ascii=False) + "\n")
key = os.path.abspath(f"{root}/tr/on-disk.jsonl")
c = sqlite3.connect(f"{root}/nh/gotgan.db")
c.executescript("""
CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT); INSERT INTO meta VALUES('schema','1');
CREATE TABLE files(path TEXT PRIMARY KEY, provider TEXT, size INTEGER, offset INTEGER, inode INTEGER, indexed_at REAL, skip INTEGER DEFAULT 0);
CREATE TABLE chunks(id INTEGER PRIMARY KEY, provider TEXT, scope TEXT, session TEXT, path TEXT, seq INTEGER, ts TEXT, role TEXT, body TEXT, hash TEXT UNIQUE);
CREATE VIRTUAL TABLE chunks_tri USING fts5(body, content='chunks', content_rowid='id', tokenize='trigram');
CREATE VIRTUAL TABLE chunks_bi USING fts5(grams);
CREATE TABLE vecs(id INTEGER PRIMARY KEY, v BLOB);
""")
rows = [("on-disk", key, long_text[:4000]), ("gone", "/gone/x.jsonl", ("사라진기록 " + "문장 " * 3000)[:4000]),
        ("gone", "/gone/x.jsonl", "배정 문의 PR #77"),
        ("gone", "/gone/x.jsonl", "예전열쇠 " + os.environ["FAKE_KEY"])]
for i, (session, path, body) in enumerate(rows):
    cur = c.execute("INSERT INTO chunks(provider,scope,session,path,seq,ts,role,body,hash) VALUES('claude','',?,?,?,NULL,'USER',?,?)",
                    (session, path, i, body, str(i)))
    c.execute("INSERT INTO chunks_tri(rowid, body) VALUES(?,?)", (cur.lastrowid, body))
    grams = " ".join(body[j:j + 2] for j in range(len(body) - 1) if body[j:j + 2].strip() == body[j:j + 2])
    c.execute("INSERT INTO chunks_bi(rowid, grams) VALUES(?,?)", (cur.lastrowid, grams))
st = os.stat(key)
c.execute("INSERT INTO files VALUES(?,?,?,?,?,0,0)", (key, "claude", st.st_size, st.st_size, st.st_ino))
c.commit()
PY
u() { GOTGAN_DB="$TMP/up/nh/gotgan.db" python3 "$GG" "$@"; }
tables() { python3 -c "import sqlite3,sys; print(' '.join(sorted(r[0] for r in sqlite3.connect(sys.argv[1]).execute(\"SELECT name FROM sqlite_master WHERE name IN ('tok','stok','chunks_tri','chunks_bi')\"))))" "$TMP/up/nh/gotgan.db"; }
ok "a v1 store is searched as it is, and not changed by a search" 'grep -q "배정 문의" <<<"$(u search 배정)" && [ "$(tables)" = "chunks_bi chunks_tri" ]'
ok "a v1 store refuses filters and other wordings instead of ignoring them" '! u search 배정 --role user >/dev/null 2>&1 && ! u search 배정 --also 문의 >/dev/null 2>&1'
ok "status reads a v1 store" 'u status | qgrep "\"schema\": \"1\""'
ok "an upgrade cut short leaves the v1 store usable" 'GOTGAN_DB="$TMP/up/nh/gotgan.db" python3 - "$HERE" <<PY && [ "$(tables)" = "chunks_bi chunks_tri" ] && grep -q "배정 문의" <<<"$(u search 배정)"
import sys
sys.path.insert(0, sys.argv[1])
import gotgan
def boom(text):
    raise KeyboardInterrupt
gotgan.tokens = boom
try:
    gotgan.connect()
except KeyboardInterrupt:
    sys.exit(0)
sys.exit(1)
PY'
u index claude "$TMP/up/tr" >/dev/null
ok "index upgrades the store and drops the v1 indexes" '[ "$(tables)" = "stok tok" ] && u status | qgrep "\"schema\": \"2\""'
ok "a message v1 had cut is read again in full" 'grep -q "잘렸던꼬리" <<<"$(u search 잘렸던꼬리)"'
ok "rows whose transcript is gone are kept" 'grep -q "사라진기록" <<<"$(u search 사라진기록)" && grep -q "#77" <<<"$(u search "PR 77")"'
ok "the upgrade takes stored credentials out" '! grep -qaF "$FAKE_KEY" "$TMP/up/nh/gotgan.db" && grep -q REDACTED_CREDENTIAL <<<"$(u search 예전열쇠)"'
ok "a second index run changes nothing" 'u index claude "$TMP/up/tr" | qgrep "\"chunks_added\": 0"'
python3 - "$TMP/up/nh/gotgan.db" <<'PY'
import sqlite3, sys          # what an older gotgan.py leaves behind on a schema 2 store
c = sqlite3.connect(sys.argv[1])
c.execute("CREATE VIRTUAL TABLE chunks_tri USING fts5(body, content='chunks', content_rowid='id', tokenize='trigram')")
c.execute("CREATE VIRTUAL TABLE chunks_bi USING fts5(grams)")
cur = c.execute("INSERT INTO chunks(provider,scope,session,path,seq,ts,role,body,hash) VALUES('claude','','between','/gone/y.jsonl',0,NULL,'USER','되돌린사이 들어온 글','between')")
c.execute("INSERT INTO chunks_tri(rowid, body) VALUES(?,?)", (cur.lastrowid, "되돌린사이 들어온 글"))
c.commit()
PY
u index claude "$TMP/up/tr" >/dev/null
ok "messages an older version added in between are found again" 'grep -q "되돌린사이" <<<"$(u search 되돌린사이)" && grep -q "사라진기록" <<<"$(u search 사라진기록)" && [ "$(tables)" = "stok tok" ]'
ok "SQLite without contentless_delete gets an ordinary table" 'python3 - "$HERE" <<PY
import sqlite3, sys
sys.path.insert(0, sys.argv[1])
import gotgan
class Old:
    def __init__(self): self.c = sqlite3.connect(":memory:")
    def execute(self, sql, *a):
        if "contentless_delete" in sql: raise sqlite3.OperationalError("unrecognized option")
        return self.c.execute(sql, *a)
o = Old(); gotgan._token_table(o, "tok")
o.execute("INSERT INTO tok(rowid, t) VALUES(1, ?)", ("배정 ccc-node#1",)); o.execute("DELETE FROM tok WHERE rowid=1")
sys.exit(0 if o.execute("SELECT COUNT(*) FROM tok WHERE tok MATCH ?", ("\"배정\"",)).fetchone()[0] == 0 else 1)
PY'

# ---- 6g'. a transcript is read again whole or not at all ------------------------------
# Its stored rows are the only copy once the transcript expires, so a run that has
# no room left for the file must not drop them and leave the rest for tomorrow.
mkdir -p "$TMP/again/tr" "$TMP/again/nh"
python3 - "$TMP/again/tr" <<'PY'
import json, sys
for name, lines in (("a", 700), ("b", 700), ("c", 700), ("d", 1500)):   # ~1 KB a line
    with open(f"{sys.argv[1]}/{name}.jsonl", "w", encoding="utf-8") as fh:
        for i in range(lines):
            fh.write(json.dumps({"type": "user", "sessionId": name,
                                 "message": {"content": f"다시읽기 {name} {i} " + "x" * 900}}, ensure_ascii=False) + "\n")
PY
g() { GOTGAN_DB="$TMP/again/nh/gotgan.db" python3 "$GG" "$@"; }
rows() { python3 -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); print(*(f'{s}{n}' for s, n in c.execute('SELECT session, COUNT(*) FROM chunks GROUP BY session')), 'waiting', *(p[-7:-6] for (p,) in c.execute('SELECT path FROM files WHERE inode=-1 ORDER BY path')))" "$TMP/again/nh/gotgan.db"; }
g index claude "$TMP/again/tr" >/dev/null
python3 -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute('UPDATE files SET inode=-1'); c.commit()" "$TMP/again/nh/gotgan.db"   # the mark the upgrade leaves
out="$(GOTGAN_RUN_BYTES=1048576 g index claude "$TMP/again/tr")"
ok "a transcript that no longer fits keeps its rows and waits" '[ "$(rows)" = "a700 b700 c700 d1500 waiting b c" ] && grep -q "\"files_pending\": 2" <<<"$out"'
rm "$TMP/again/tr/c.jsonl"                                                # expires while it waits
out="$(GOTGAN_RUN_BYTES=1048576 g index claude "$TMP/again/tr")"
ok "the next run reads it, and one that expired meanwhile keeps its rows" '[ "$(rows)" = "a700 b700 c700 d1500 waiting c" ] && grep -q "\"files_pending\": 0" <<<"$out"'

# ---- 6g'. danso journals, kept apart per room (#3339) ---------------------------
D="$TMP/danso-state"; DDB="$TMP/danso-home/gotgan.db"
RA="private-$(printf 'a%.0s' {1..32})"; RB="private-$(printf 'b%.0s' {1..32})"
python3 - "$D" "$RA" "$RB" <<'PY'
import json, os, sys
root, ra, rb = sys.argv[1:4]
def w(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:      # danso writes compact JSON
        f.write("".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows))
def say(role, content, minute, **more):
    return {"id": f"e{minute}", "message": {"content": content, "role": role, "timestamp": 1, **more},
            "parentId": None, "timestamp": f"2026-12-20T01:{minute:02d}:00.000Z", "type": "message"}
def custom(kind, minute, data):
    return {"customType": kind, "data": data, "id": f"c{minute}", "parentId": None,
            "timestamp": f"2026-12-20T01:{minute:02d}:00.000Z", "type": "custom"}
w(f"{root}/glm-journals/old-session-0001.jsonl", [
    {"cwd": "/w", "id": "x", "timestamp": "2026-12-20T00:00:00.000Z", "type": "session", "version": 3},
    say("user", "물레방아 방 나누기 전 이야기", 1)])
w(f"{root}/glm-journals-audience/{ra}/room-a-session-1.jsonl", [
    say("user", "물레방아 압축 전 질문", 1),
    custom("danso.compaction.v1", 5, {"summary": {"changes": ["물레방아 SUMMARY-LEAK"]}}),
    say("user", "물레방아 압축 뒤 질문", 6),
    say("user", "The user selected Continue for an interrupted task. RECOVERY-LEAK", 6),
    say("assistant", [{"type": "text", "text": "물레방아 답변 본문"},
                      {"type": "toolCall", "name": "bash", "arguments": {"command": "TOOLCALL-LEAK"}}], 7,
        dansoGlmReasoning="REASONING-LEAK"),
    say("toolResult", [{"type": "text", "text": "물레방아 RESULT-LEAK"}], 8),
    custom("danso.long_task.v1", 9, {"task": "물레방아 TASK-LEAK"})])
w(f"{root}/glm-journals-audience/{ra}/room-a-session-2.jsonl", [say("user", "물레방아 가방 다른 대화", 2)])
w(f"{root}/chatgpt-journals-audience/{rb}/room-b-session-1.jsonl", [say("user", "물레방아 나방 비밀 이야기", 3)])
w(f"{root}/journals-audience/shared/shared-session-1.jsonl", [say("user", "물레방아 공용방 이야기", 4)])
w(f"{root}/journals-audience/not-a-scope/odd.jsonl", [say("user", "물레방아 ODD-LEAK", 4)])
w(f"{root}/home/.cache/journals/tool.jsonl", [say("user", "물레방아 CACHE-LEAK", 4)])
PY
dg() { GOTGAN_DB="$DDB" python3 "$GG" "$@"; }
# A process that looks like the danso session of <journal> and runs "$@" below it.
as_danso() { local journal="$1"; shift
  JOURNAL="$journal" GOTGAN_DB="$DDB" bash -c 'exec -a /opt/danso/danso bash -c '\''"$@"; exit $?'\'' danso-tool "$@" --session "$JOURNAL"' _ "$@"; }
out="$(dg index danso "$D")"
ok "danso index reads the journal folders only" 'grep -q "\"chunks_added\": 7" <<<"$out" && grep -q "\"files_pending\": 0" <<<"$out"'
ok "danso tool output, reasoning, task state and summaries never enter the store" '! grep -aq "LEAK" "$DDB" "$DDB-wal" 2>/dev/null'
ok "danso re-index is a no-op" 'grep -q "\"chunks_added\": 0" <<<"$(dg index danso "$D")"'
# 7 messages, of which one conversation shows at most two
ok "outside danso every room is found" 'out="$(dg search 물레방아 -n 20)"; [ "$(grep -c "\[danso 2026-12-20\]" <<<"$out")" = 6 ] && grep -q "나방" <<<"$out" && grep -q "공용방" <<<"$out"'
# `exec -a` puts --session after the tool command; the search must not take it as its own.
dsearch() { as_danso "$1" python3 -c 'import subprocess,sys; sys.exit(subprocess.run([sys.executable, *sys.argv[1:sys.argv.index("--session")]]).returncode)' "$GG" "${@:2}"; }
JA="$D/glm-journals-audience/$RA/room-a-session-1.jsonl"
ok "a private danso room sees its own and the older unscoped talk, not other rooms" 'out="$(dsearch "$JA" search 물레방아 -n 20)"; grep -q "가방 다른" <<<"$out" && grep -q "나누기 전" <<<"$out" && ! grep -qE "나방|공용방" <<<"$out"'
ok "the danso session leaves out what it still has in context" 'out="$(dsearch "$JA" search 물레방아 -n 20)"; grep -q "압축 전" <<<"$out" && ! grep -qE "압축 뒤|답변 본문" <<<"$out"'
ok "--own brings it back, --scope opens no other room" 'grep -q "압축 뒤" <<<"$(dsearch "$JA" search 물레방아 -n 20 --own)" && [ -z "$(dsearch "$JA" search 물레방아 -n 20 --scope "$RB")" ]'
ok "a shared danso room sees shared talk only" 'out="$(dsearch "$D/journals-audience/shared/new.jsonl" search 물레방아 -n 20)"; [ "$(wc -l <<<"$out")" = 1 ] && grep -q "공용방" <<<"$out"'
other="$(dg search "나방 비밀" -n 1 | sed -E "s/^#([0-9]+) .*/\1/")"
ok "show opens no message of another room" 'grep -q "나방" <<<"$(dg show "$other")" && out="$(dsearch "$JA" show "$other")"; [ $? = 1 ] && [ -z "$out" ]'
ok "GOTGAN_ROOM limits a caller outside danso to that room" 'out="$(GOTGAN_ROOM="$RB" dg search 물레방아 -n 20)"; grep -q "나방" <<<"$out" && grep -q "나누기 전" <<<"$out" && ! grep -qE "가방 다른|공용방" <<<"$out" && [ "$(GOTGAN_ROOM=shared dg search 물레방아 -n 20 | wc -l)" = 1 ]'
ok "GOTGAN_ROOM that is not a room finds nothing, and opens no other room to a danso session" '[ -z "$(GOTGAN_ROOM=nope dg search 물레방아 -n 20)" ] && [ -z "$(GOTGAN_ROOM= dg search 물레방아 -n 20)" ] && out="$(GOTGAN_ROOM="$RB" dsearch "$JA" search 물레방아 -n 20)" && grep -q "가방 다른" <<<"$out" && ! grep -q "나방" <<<"$out"'
ok "a danso session without rooms is not limited" '[ "$(dsearch "$D/glm-journals/new.jsonl" search 물레방아 -n 20 | wc -l)" = 6 ]'

# ---- 6g''. nunchi facts in a danso session come from that room's store (#3372) ------
DH="$TMP/danso-facts-home"; AUD="$TMP/danso-aud"; NF="$HERE/nunchi.py"; RC="private-$(printf 'c%.0s' {1..32})"
mkdir -p "$DH/.nunchi" "$AUD/$RA" "$AUD/$RB" "$AUD/$RC" "$AUD/shared"
for room in "$RA:가방" "$RB:나방" "shared:공용방" "node:공통창고"; do
  store="$AUD/${room%%:*}/nunchi"; [ "${room%%:*}" = node ] && store="$DH/.nunchi"
  mkdir -p "$store"
  printf '{"session_id":"s","distilled_at":"2026-12-20T00:00:00Z","honcho":[{"kind":"fact","subject":"node","text":"물레방아 점검은 %s 담당이다."}]}' "${room##*:}" \
    | HOME="$DH" NUNCHI_DB="$store/facts.db" python3 "$NF" ingest - >/dev/null
done
mkdir -p "$TMP/danso-bin"
cat > "$TMP/danso-bin/claude" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$@" > "$PROMPT_FILE"; echo "기록 없음"
SH
chmod +x "$TMP/danso-bin/claude"
# nunchi.py <args> below a danso process whose session journal is $1, with PATH and HOME only
dfacts() { as_danso "$1" env -i PATH="$TMP/danso-bin:$PATH" HOME="$DH" ${FACTS_DB:+NUNCHI_DB="$FACTS_DB"} PROMPT_FILE="$TMP/danso-prompt" GOTGAN_DB="$DDB" NUNCHI_PIRI=0 CCC_NUNCHI_VERBATIM_BACKEND=gotgan \
  python3 -c 'import subprocess,sys; sys.exit(subprocess.run([sys.executable, *sys.argv[1:sys.argv.index("--session")]]).returncode)' "$NF" "${@:2}"; }
JB="$D/glm-journals-audience/$RB/x.jsonl"; JS="$D/journals-audience/shared/x.jsonl"; JC="$D/glm-journals-audience/$RC/x.jsonl"
ok "without an audience root a danso session reads the node store as before" 'out="$(dfacts "$JA" recall 물레방아)"; grep -q "공통창고" <<<"$out" && ! grep -qE "가방|나방|공용방" <<<"$out"'
printf '%s' "$AUD" > "$DH/.nunchi/audience-root"
ok "recall in a private danso room reads that room only" 'out="$(dfacts "$JA" recall 물레방아)"; grep -q "가방" <<<"$out" && ! grep -qE "나방|공용방|공통창고" <<<"$out" && out="$(dfacts "$JB" recall 물레방아)" && grep -q "나방" <<<"$out" && ! grep -qE "가방|공용방|공통창고" <<<"$out"'
ok "recall in a shared danso room reads the shared store only" 'out="$(dfacts "$JS" recall 물레방아)"; grep -q "공용방" <<<"$out" && ! grep -qE "가방|나방|공통창고" <<<"$out"'
ok "a room without a store answers empty, says so, and creates nothing" 'out="$(dfacts "$JC" recall 물레방아 2>"$TMP/danso.err")"; ! grep -qE "가방|나방|공용방|공통창고" <<<"$out" && grep -q "no facts stored for this room" "$TMP/danso.err" && [ ! -e "$AUD/$RC/nunchi" ]'
ok "nor does a write there" '! dfacts "$JC" snapshot >/dev/null 2>&1 && ! dfacts "$JC" init >/dev/null 2>&1 && [ ! -e "$AUD/$RC/nunchi" ]'
ok "a room name nunchi does not know is not the node store" '! grep -q "공통창고" <<<"$(dfacts "$D/journals-audience/not-a-scope/x.jsonl" recall 물레방아 2>/dev/null)" && [ ! -e "$DH/.nunchi/no-such-room" ]'
ok "NUNCHI_DB wins over the room" 'grep -q "나방" <<<"$(FACTS_DB="$AUD/$RB/nunchi/facts.db" dfacts "$JA" recall 물레방아)"'
ok "outside danso the audience root changes nothing" 'grep -q "공통창고" <<<"$(env -u NUNCHI_DB -u NUNCHI_HOME HOME="$DH" python3 "$NF" recall 물레방아)"'
dfacts "$JA" dialectic "물레방아 이야기" >/dev/null 2>&1
ok "dialectic in a danso room quotes facts and talk of that room only" 'grep -q "점검은 가방" "$TMP/danso-prompt" && grep -q "가방 다른" "$TMP/danso-prompt" && ! grep -qE "나방|공용방|공통창고" "$TMP/danso-prompt"'

# ---- 6h. gotgan-eval.py: the known-item measurement prints numbers only ----------
python3 - "$TMP/facts.db" <<'PY'
import json, sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("CREATE TABLE peer_facts(id INTEGER PRIMARY KEY, fact TEXT, source_refs TEXT)")
ref = lambda s: json.dumps([{"type": "session", "ref": s}])
c.executemany("INSERT INTO peer_facts(fact, source_refs) VALUES(?,?)", [
    ("냉장고 필터 교체 주기 — 냉장고 필터 교체 주기 여섯 달마다 바꾸면 주문 번호", ref("talk-a")),
    ("도배단어 이야기 번째 다른 대화 정리 목록", ref("man")),      # a shortened id
    ("출처가 저장소에 없는 대화의 사실은 문항으로 쓰지 않는다 그렇다", ref("nowhere")),
    ("깨진 출처 기록이 있어도 측정은 계속 이어져야 한다 정말로", "not json"),
])
c.commit()
PY
ev="$(NUNCHI_DB="$TMP/facts.db" python3 "$HERE/gotgan-eval.py" --split all --json)"
ok "eval asks only about stored conversations and finds them" 'python3 -c "
import json, sys
d = json.loads(sys.argv[1])
sys.exit(0 if d[\"conversations\"] == 2 and d[\"words\"][\"questions\"] == 2 and d[\"words\"][\"top10\"] == 1.0 and d[\"title\"][\"questions\"] == 1 else 1)" "$ev"'
ok "eval prints no text from facts or conversations" '! grep -qP "[가-힣]" <<<"$ev"'
ok "eval without a facts store says so" 'out="$(NUNCHI_DB="$TMP/none.db" python3 "$HERE/gotgan-eval.py")"; [ $? = 1 ] && grep -q absent <<<"$out"'

# ---- 7. status ------------------------------------------------------------------
st="$(python3 "$GG" status)"
ok "status reports ok + integrity" 'grep -q "\"state\": \"ok\"" <<<"$st" && grep -q "\"integrity\": \"ok\"" <<<"$st"'
ok "absent db reports absent" 'GOTGAN_DB="$TMP/none.db" python3 "$GG" status | qgrep "\"state\": \"absent\""'
ok "search on absent db is empty, rc 0" '[ -z "$(GOTGAN_DB="$TMP/none.db" python3 "$GG" search 배정)" ]'

# ---- 7b. read path never takes a write lock (bench q2 30s stall regression) ----
ok "repeated searches in one process do not block" 'timeout 20 python3 -c "
import sys, time; sys.path.insert(0, \"$HERE\"); import gotgan
t = time.time()
for _ in range(5):
    gotgan.search(\"교체된\", 3)
sys.exit(0 if time.time() - t < 5 else 1)"'
ok "search succeeds while a writer transaction is open" 'timeout 20 python3 -c "
import sys, sqlite3, os; sys.path.insert(0, \"$HERE\"); import gotgan
w = sqlite3.connect(os.environ[\"GOTGAN_DB\"]); w.execute(\"BEGIN IMMEDIATE\")
w.execute(\"INSERT OR REPLACE INTO meta VALUES(\x27probe\x27, \x271\x27)\")
hits = gotgan.search(\"교체된\", 3)
w.rollback(); sys.exit(0 if hits else 1)"'
ok "index works after reads (no lingering lock)" 'python3 "$GG" index claude "$TMP/claude" >/dev/null'

# ---- 8. nunchi backend switch ---------------------------------------------------
cat > "$TMP/bin/mempalace" <<'SH'
#!/usr/bin/env bash
echo "MP-STUB-LINE"
SH
chmod +x "$TMP/bin/mempalace"
v() { PATH="$TMP/bin:$PATH" CCC_NUNCHI_VERBATIM_BACKEND="$1" python3 -c \
  "import sys; sys.path.insert(0, '$HERE'); import nunchi; print(nunchi.verbatim_excerpts('교체된 내용', 3))"; }
ok "default backend stays mempalace" 'out="$(PATH="$TMP/bin:$PATH" python3 -c "import sys; sys.path.insert(0, \"$HERE\"); import nunchi; print(nunchi.verbatim_excerpts(\"교체된\", 3))")"; grep -q MP-STUB-LINE <<<"$out" && ! grep -q 교체된 <<<"$out"'
ok "gotgan backend serves gotgan only" 'out="$(v gotgan)"; grep -q 교체된 <<<"$out" && ! grep -q MP-STUB-LINE <<<"$out"'
ok "dialectic gets more than one-line evidence from gotgan" 'out="$(PATH="$TMP/bin:$PATH" CCC_NUNCHI_VERBATIM_BACKEND=gotgan python3 -c "import sys; sys.path.insert(0, \"$HERE\"); import nunchi; print(nunchi.verbatim_excerpts(\"예산 테스트 줄\", 3))")"; [ "$(wc -l <<<"$out")" = 6 ] && [ "${#out}" -gt 2000 ]'
ok "both backend merges" 'out="$(v both)"; grep -q 교체된 <<<"$out" && grep -q MP-STUB-LINE <<<"$out"'
cat > "$TMP/bin/mempalace" <<'SH'
#!/usr/bin/env bash
for i in $(seq 1 60); do echo "MP-FLOOD-$i"; done
SH
cat > "$TMP/bin/claude" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$@" > "$PROMPT_FILE"; echo "기록 없음"
SH
chmod +x "$TMP/bin/claude"
ok "the question is asked again after the excerpts" 'PATH="$TMP/bin:$PATH" PROMPT_FILE="$TMP/prompt" NUNCHI_PIRI=0 NUNCHI_DB="$TMP/nd.db" CCC_NUNCHI_VERBATIM_BACKEND=gotgan python3 "$HERE/nunchi.py" dialectic "교체된 내용은" >/dev/null 2>&1; [ "$(grep -n "교체된 내용은" "$TMP/prompt" | tail -1 | cut -d: -f1)" -gt "$(grep -n "원문 발췌\]" "$TMP/prompt" | tail -1 | cut -d: -f1)" ]'
cat > "$TMP/bin/mempalace" <<SH
#!/usr/bin/env bash
echo "USER: 연락처는 $FAKE_PHONE 입니다"
SH
ok "MemPalace excerpts are masked too" 'out="$(v mempalace)"; grep -q REDACTED_PERSONAL_NUMBER <<<"$out" && ! grep -qF "$FAKE_PHONE" <<<"$out"'
cat > "$TMP/bin/mempalace" <<'SH'
#!/usr/bin/env bash
for i in $(seq 1 60); do echo "MP-FLOOD-$i"; done
SH
ok "both: a flooding MemPalace does not starve gotgan (per-backend cap)" 'out="$(v both)"; grep -q 교체된 <<<"$out" && [ "$(grep -c MP-FLOOD <<<"$out")" -le 20 ] && [ "$(wc -l <<<"$out")" -le 40 ]'
ok "both: interleaved — a gotgan line appears within the first 2 lines" 'out="$(v both)"; head -2 <<<"$out" | qgrep 교체된'
cat > "$TMP/bin/mempalace" <<'SH'
#!/usr/bin/env bash
echo "MP-STUB-LINE"
SH
ok "unknown backend falls back to mempalace" 'out="$(v bogus)"; grep -q MP-STUB-LINE <<<"$out"'
ok "gotgan backend with absent db is empty" 'out="$(GOTGAN_DB="$TMP/none.db" v gotgan)"; [ -z "$out" ]'

# ---- 9. #2722 transient MemPalace search retry ---------------------------------
# Stub: fail the first MP_FAILS calls with MP_ERR (on stdout, like `mempalace
# search` prints "Search error: ..."), exit MP_RC; then succeed. Calls are
# counted in $MP_COUNT so the retry budget is observable.
cat > "$TMP/bin/mempalace" <<'SH'
#!/usr/bin/env bash
c=$(( $(cat "$MP_COUNT" 2>/dev/null || echo 0) + 1 )); echo "$c" > "$MP_COUNT"
if [ "$c" -le "${MP_FAILS:-0}" ]; then echo "  Search error: ${MP_ERR:-Palace changed repeatedly during exact search; retry the query}"; exit "${MP_RC:-1}"; fi
echo "MP-STUB-LINE"
SH
chmod +x "$TMP/bin/mempalace"
mps() { rm -f "$TMP/mpcount" "$TMP/nh/mempalace-search.status.json"
  PATH="$TMP/bin:$PATH" MP_COUNT="$TMP/mpcount" NUNCHI_HOME="$TMP/nh" CCC_NUNCHI_MEMPALACE_RETRY_DELAY_SEC=0 "$@" python3 -c \
  "import sys; sys.path.insert(0, '$HERE'); import nunchi; print('\n'.join(nunchi._mp_search('mempalace', 'SECRET-QUERY-TEXT', 3)))"; }
st() { python3 -c "import json,sys; d=json.load(open('$TMP/nh/mempalace-search.status.json')); print(d['result'], d['reason'], d['attempts'])"; }
mkdir -p "$TMP/nh"
ok "#2722 palace-changed twice then ok: result returned after 3 calls" 'out="$(mps env MP_FAILS=2)"; grep -q MP-STUB-LINE <<<"$out" && [ "$(cat "$TMP/mpcount")" = 3 ]'
ok "#2722 retried success is recorded body-free" '[ "$(st)" = "ok_after_retry palace_changed 3" ] && ! grep -q SECRET-QUERY-TEXT "$TMP/nh/mempalace-search.status.json"'
ok "#2722 status file is owner-only" '[ "$(stat -c %a "$TMP/nh/mempalace-search.status.json" 2>/dev/null || stat -f %Lp "$TMP/nh/mempalace-search.status.json")" = 600 ]'
ok "#2722 compactor error exhausts 1+2 attempts then empty" 'out="$(mps env MP_FAILS=9 MP_ERR="Error executing plan: Error sending backfill request to compactor")"; [ -z "$out" ] && [ "$(cat "$TMP/mpcount")" = 3 ] && [ "$(st)" = "fail compactor 3" ]'
ok "#2722 non-transient failure is not retried" 'out="$(mps env MP_FAILS=9 MP_ERR="no palace found" MP_RC=2)"; [ -z "$out" ] && [ "$(cat "$TMP/mpcount")" = 1 ] && [ "$(st)" = "fail exit_2 1" ]'
ok "#2722 RETRIES=0 disables retry" 'out="$(mps env MP_FAILS=9 CCC_NUNCHI_MEMPALACE_SEARCH_RETRIES=0)"; [ -z "$out" ] && [ "$(cat "$TMP/mpcount")" = 1 ]'
ok "#2722 budget stops retries before the wait would overrun it" 'out="$(mps env MP_FAILS=9 CCC_NUNCHI_MEMPALACE_SEARCH_BUDGET_SEC=2 CCC_NUNCHI_MEMPALACE_RETRY_DELAY_SEC=5)"; [ -z "$out" ] && [ "$(cat "$TMP/mpcount")" = 1 ]'
ok "#2722 plain success writes no status file" 'out="$(mps env MP_FAILS=0)"; grep -q MP-STUB-LINE <<<"$out" && [ ! -e "$TMP/nh/mempalace-search.status.json" ]'
ok "#2722 failure path prints nothing on stderr (bench captures 2>&1)" 'err="$(mps env MP_FAILS=9 2>&1 >/dev/null)"; [ -z "$err" ]'
ok "#2722 unwritable NUNCHI_HOME never breaks the search" 'out="$(PATH="$TMP/bin:$PATH" MP_COUNT="$TMP/mpc2" MP_FAILS=1 NUNCHI_HOME=/proc/nonexistent/nh CCC_NUNCHI_MEMPALACE_RETRY_DELAY_SEC=0 python3 -c "import sys; sys.path.insert(0, \"$HERE\"); import nunchi; print(chr(10).join(nunchi._mp_search(\"mempalace\", \"q\", 3)))")"; grep -q MP-STUB-LINE <<<"$out"'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
