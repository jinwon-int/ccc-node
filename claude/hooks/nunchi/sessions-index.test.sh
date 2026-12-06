#!/usr/bin/env bash
# Tests for sessions_index.py — agent-queryable transcript index (#3039 P1).
# Fully isolated: SESSIONS_DB/NUNCHI_HOME point into a temp dir; no network.
# shellcheck disable=SC2034  # $out is read inside ok()'s eval strings
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
SI="$HERE/sessions_index.py"
REPO="$(cd "$HERE/../../.." && pwd)"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$HERE/../lib/test-stub.sh"
ccc_test_reset_hook_env

pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; echo "  cond: $2"; fi; }

export NUNCHI_HOME="$TMP/nh"
export SESSIONS_DB="$NUNCHI_HOME/sessions.db"
unset CCC_SESSION_LOG_INDEX CCC_SESSION_LOG_RESULT_HEAD CCC_SESSION_LOG_RESULT_TAIL
P="$TMP/projects/-proj"
mkdir -p "$P/s1/subagents"

python3 - "$P" <<'PY'
import json, sys
P = sys.argv[1]
def w(path, rows, mode="w"):
    with open(path, mode, encoding="utf-8") as f:
        f.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
tok = "ghp_" + "Z" * 36
long_out = "HEADMARK " + ("x" * 5000) + " MIDDLE-ONLY " + ("y" * 5000) + " https://github.com/o/r/pull/4242 TAILMARK"
w(f"{P}/s1.jsonl", [
    {"type": "user", "sessionId": "s1", "uuid": "u1", "timestamp": "2026-12-01T00:00:00Z", "cwd": "/w",
     "message": {"role": "user", "content": "초안 PR 작성 노드를 확인해줘<system-reminder>REMINDER-LEAK</system-reminder>"}},
    {"type": "assistant", "sessionId": "s1", "uuid": "u2", "timestamp": "2026-12-01T00:00:05Z",
     "message": {"content": [
         {"type": "thinking", "thinking": "THINKING-LEAK"},
         {"type": "text", "text": "브랜치를 만들고 PR을 올립니다"},
         {"type": "tool_use", "id": "c1", "name": "Bash",
          "input": {"command": "gh pr create --head feat/en-legal-reference --title x"}}]}},
    {"type": "user", "sessionId": "s1", "uuid": "u3", "timestamp": "2026-12-01T00:00:09Z",
     "message": {"content": [{"type": "tool_result", "tool_use_id": "c1", "content": long_out}]}},
    {"type": "assistant", "sessionId": "s1", "uuid": "u4", "timestamp": "2026-12-01T00:01:00Z",
     "message": {"content": [{"type": "tool_use", "id": "c2", "name": "Read",
                              "input": {"file_path": "/home/u/.config/app/.env"}}]}},
    {"type": "user", "sessionId": "s1", "uuid": "u5", "timestamp": "2026-12-01T00:01:01Z",
     "message": {"content": [{"type": "tool_result", "tool_use_id": "c2",
                              "content": [{"type": "text", "text": "PLAIN_SECRET_VALUE_FROM_DOTENV"}]}]}},
    {"type": "assistant", "sessionId": "s1", "uuid": "u6", "timestamp": "2026-12-01T00:02:00Z",
     "message": {"content": [{"type": "tool_use", "id": "c3", "name": "Bash", "input": {"command": "env"}}]}},
    {"type": "user", "sessionId": "s1", "uuid": "u7", "timestamp": "2026-12-01T00:02:01Z",
     "message": {"content": [{"type": "tool_result", "tool_use_id": "c3", "is_error": True,
                              "content": f"MEMO_PASSWORD=hunter2hunter2\nGH_TOKEN={tok}\nPATH=/usr/bin"}]}},
    {"type": "user", "isMeta": True, "sessionId": "s1", "uuid": "u8", "message": {"content": "META-LEAK"}},
    {"type": "assistant", "sessionId": "s1", "uuid": "u8b", "timestamp": "2026-12-01T00:02:30Z",
     "message": {"content": [{"type": "tool_use", "id": "c4", "name": "Bash",
                              "input": {"command": "adb -s D shell input text 'TypedPw9Secret' && cdp Input.insertText {\"text\": \"Otp482913Code\"}"}}]}},
    {"type": "progress", "sessionId": "s1", "uuid": "u9"},
])
w(f"{P}/s1/subagents/agent-abc123.jsonl", [
    {"type": "user", "sessionId": "s1", "agentId": "abc123", "isSidechain": True, "uuid": "a1",
     "timestamp": "2026-12-01T00:03:00Z", "message": {"content": "하위 작업: 클릭 유도 형식 정리"}},
    {"type": "assistant", "sessionId": "s1", "agentId": "abc123", "isSidechain": True, "uuid": "a2",
     "timestamp": "2026-12-01T00:03:05Z",
     "message": {"content": [{"type": "tool_use", "id": "d1", "name": "Bash",
                              "input": {"command": "gh pr create --head docs/oneq-cta-format"}}]}},
])
with open(f"{P}/s1/subagents/agent-abc123.meta.json", "w") as f:
    json.dump({"agentType": "general-purpose", "description": "오늘의1문제 클릭유도 형식"}, f)
PY

si() { python3 "$SI" "$@"; }

# ---- 1. index ------------------------------------------------------------------
out="$(si index claude "$TMP/projects")"
ok "index reports turns added" 'python3 -c "import json,sys; d=json.loads(sys.argv[1]); sys.exit(0 if d[\"turns_added\"]>=10 else 1)" "$out"'
st="$(si status)"
ok "status: 2 sessions, 1 subagent" 'grep -q "\"sessions\": 2" <<<"$st" && grep -q "\"subagent_sessions\": 1" <<<"$st"'
ok "status: tool_use and tool_result kinds present" 'grep -q "\"tool_use\"" <<<"$st" && grep -q "\"tool_result\"" <<<"$st"'
ok "db file is owner-only" '[ "$(stat -c %a "$SESSIONS_DB" 2>/dev/null || stat -f %Lp "$SESSIONS_DB")" = 600 ]'

# ---- 2. what never enters the index (checked on the raw db bytes) -------------
dbdump() { cat "$SESSIONS_DB" "$SESSIONS_DB-wal" 2>/dev/null; }
for leak in TypedPw9Secret Otp482913Code THINKING-LEAK REMINDER-LEAK META-LEAK PLAIN_SECRET_VALUE_FROM_DOTENV hunter2hunter2 ZZZZZZZZZZZZZZZZZZZZ MIDDLE-ONLY; do
  ok "db bytes never contain $leak" '[ "$(dbdump | grep -ac "$leak")" = 0 ]'
done

# ---- 3. search over tool calls/results (the 12-06 authorship case) -------------
out="$(si search "feat/en-legal-reference" --json)"
ok "branch name found inside a tool_use" 'grep -q "\"kind\": \"tool_use\"" <<<"$out" && grep -q "\"tool_name\": \"Bash\"" <<<"$out"'
out="$(si search "pull/4242" --json)"
ok "PR URL in the tail of a capped tool_result is found" 'grep -q "\"kind\": \"tool_result\"" <<<"$out" && grep -q "\"truncated\": true" <<<"$out"'
out="$(si search "HEADMARK" --json)"
ok "head of a capped tool_result is found" 'grep -q "\"line\": 3" <<<"$out"'
out="$(si search "작성 노드" --json)"
ok "Korean 2-syllable terms hit via bigrams" 'grep -q "\"session\": \"s1\"" <<<"$out" && grep -q "\"line\": 1" <<<"$out"'
out="$(si search "docs/oneq-cta-format" --json)"
ok "subagent tool_use is searchable under parent/agent key" 'grep -q "\"session\": \"s1/agent-abc123\"" <<<"$out"'
out="$(si search "gh pr create" --kind tool_use --session s1 -n 10 --json)"
ok "--session s1 includes its subagents" 'grep -q "s1/agent-abc123" <<<"$out" && grep -q "\"session\": \"s1\"" <<<"$out"'
out="$(si search "gh pr create" --kind text --json)"
ok "--kind text excludes tool rows" '[ "$out" = "[]" ]'
out="$(si search "MEMO_PASSWORD" --json)"
ok "env name stays searchable, value is a marker" 'grep -q "MEMO_PASSWORD=\[REDACTED_CREDENTIAL\]" <<<"$out" && ! grep -q hunter2 <<<"$out"'

out="$(si search "insertText" --json)"
ok "typed input keeps the command but masks the typed value" 'grep -q "TYPED_INPUT" <<<"$out" && ! grep -q TypedPw9Secret <<<"$out" && ! grep -q Otp482913Code <<<"$out"'
out="$(si read s1 --from 9 --to 9)"
ok "read masks typed input too" 'grep -q "input text" <<<"$out" && ! grep -q TypedPw9Secret <<<"$out" && ! grep -q Otp482913Code <<<"$out"'

# ---- 4. lineage ----------------------------------------------------------------
out="$(si list --json)"
ok "list: subagent carries parent, agent id and meta title" 'python3 -c "
import json,sys
d={r[\"session\"]:r for r in json.loads(sys.argv[1])}
a=d[\"s1/agent-abc123\"]
sys.exit(0 if a[\"parent_session\"]==\"s1\" and a[\"agent_id\"]==\"abc123\" and \"클릭유도\" in (a[\"title\"] or \"\") and d[\"s1\"][\"cwd\"]==\"/w\" else 1)" "$out"'
out="$(si list --no-subagents --json)"
ok "list --no-subagents hides subagents" '! grep -q agent-abc123 <<<"$out"'

# ---- 5. read back from L2 by turn coordinates ----------------------------------
out="$(si read s1 --from 3 --to 3 --max-chars 16000)"
ok "read returns the full (uncapped) tool_result from the transcript" 'grep -q MIDDLE-ONLY <<<"$out" && grep -q "\"uuid\": \"u3\"" <<<"$out"'
out="$(si read s1 --from 5 --to 5)"
ok "read keeps the secret-path marker for a .env Read result" 'grep -q SECRET_PATH_OMITTED <<<"$out" && ! grep -q PLAIN_SECRET_VALUE <<<"$out"'
out="$(si read s1 --from 7 --to 7)"
ok "read redacts credentials on the way out" 'grep -q REDACTED_CREDENTIAL <<<"$out" && ! grep -q hunter2 <<<"$out" && ! grep -q ZZZZZZZZZZZZZZZZZZZZ <<<"$out" && grep -q "PATH=/usr/bin" <<<"$out"'
out="$(si read s1 --from 1 --to 2)"
ok "read strips reminders and thinking" '! grep -q REMINDER-LEAK <<<"$out" && ! grep -q THINKING-LEAK <<<"$out" && grep -q "브랜치를 만들고" <<<"$out"'
out="$(si read s1 --from 2 --to 2 --max-chars 200)"
ok "read honours --max-chars" 'grep -q "\"line\": 2" <<<"$out"'
out="$(si read nope)"
ok "unknown session is an error object, not a crash" 'grep -q unknown_session <<<"$out"'

# ---- 6. incremental + rotation ------------------------------------------------
python3 - "$P" <<'PY'
import json, sys
with open(f"{sys.argv[1]}/s1.jsonl", "a", encoding="utf-8") as f:
    f.write(json.dumps({"type": "user", "sessionId": "s1", "uuid": "u10", "timestamp": "2026-12-02T00:00:00Z",
                        "message": {"content": "APPENDED-LATER 추가 질문"}}, ensure_ascii=False) + "\n")
PY
out="$(si index claude "$TMP/projects")"
ok "append: only the new line is indexed" 'grep -q "\"turns_added\": 1" <<<"$out"'
out="$(si search "APPENDED-LATER" --json)"
ok "appended line keeps the running line number" 'grep -q "\"line\": 11" <<<"$out"'
out="$(si index claude "$TMP/projects")"
ok "no change → nothing re-read" 'grep -q "\"bytes_read\": 0" <<<"$out"'
python3 - "$P" <<'PY'
import json, sys
with open(f"{sys.argv[1]}/s1.jsonl", "w", encoding="utf-8") as f:
    f.write(json.dumps({"type": "user", "sessionId": "s1", "uuid": "r1", "message": {"content": "ROTATED-ONLY"}}) + "\n")
PY
si index claude "$TMP/projects" >/dev/null
ok "rewrite → old rows of that file dropped" '[ "$(si search "feat/en-legal-reference" --kind tool_use --session s1 --json | grep -c "\"session\": \"s1\"")" = 0 ]'
out="$(si search "ROTATED-ONLY" --json)"
ok "rewrite → new content indexed from line 1" 'grep -q "\"line\": 1" <<<"$out"'

# ---- 7. refresh gate -----------------------------------------------------------
out="$(CCC_SESSION_LOG_CLAUDE_ROOT="$TMP/projects" si refresh)"
ok "refresh is off by default" 'grep -q "skipped" <<<"$out"'
out="$(CCC_SESSION_LOG_INDEX=1 CCC_SESSION_LOG_CLAUDE_ROOT="$TMP/projects" SESSIONS_DB="$TMP/nh/r.db" si refresh)"
ok "refresh with CCC_SESSION_LOG_INDEX=1 indexes the root" 'grep -q "\"ok\": true" <<<"$out" && grep -q "turns_added" <<<"$out"'

# ---- 8. head/tail caps are configurable ---------------------------------------
mkdir -p "$TMP/p2"
python3 - "$TMP/p2" <<'PY'
import json, sys
with open(f"{sys.argv[1]}/c.jsonl", "w", encoding="utf-8") as f:
    f.write(json.dumps({"type": "user", "sessionId": "c", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "z", "content": "A" * 300 + "KEEP-TAIL"}]}}) + "\n")
PY
out="$(CCC_SESSION_LOG_RESULT_HEAD=64 CCC_SESSION_LOG_RESULT_TAIL=16 SESSIONS_DB="$TMP/nh/c.db" si index claude "$TMP/p2")"
cst="$(SESSIONS_DB="$TMP/nh/c.db" si status)"
out="$(SESSIONS_DB="$TMP/nh/c.db" si search "KEEP-TAIL" --json)"
ok "custom head/tail cap marks the row truncated" 'grep -q "\"truncated_results\": 1" <<<"$cst" && grep -q "\"truncated\": true" <<<"$out"'

# ---- 9. redaction parity with the canonical bridge set ------------------------
ok "CREDENTIAL_PATTERNS match bridge/utils/redaction.py exactly" 'python3 - "$REPO" "$HERE" <<'"'"'PY'"'"'
import importlib.util, sys
repo, here = sys.argv[1], sys.argv[2]
def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m
a = load("canon", f"{repo}/bridge/utils/redaction.py")
b = load("vend", f"{here}/session_redact.py")
ca = [(p.pattern, p.flags) for p in a.CREDENTIAL_PATTERNS]
cb = [(p.pattern, p.flags) for p in b.CREDENTIAL_PATTERNS]
sys.exit(0 if ca == cb and a.REDACTION_MARKER == b.REDACTION_MARKER else 1)
PY'
ok "extra patterns catch env-style secrets the canonical set misses" 'python3 -c "
import sys; sys.path.insert(0, \"$HERE\"); import session_redact as r
s=\"MEMO_PASSWORD=abcdefghijk https://bot:s3cr3tpw@h/x\"
sys.exit(0 if r.redact(s)==\"MEMO_PASSWORD=[REDACTED_CREDENTIAL] https://bot:[REDACTED_CREDENTIAL]@h/x\" and r.redact(\"feat/en-legal-reference\")==\"feat/en-legal-reference\" else 1)"'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
