#!/usr/bin/env bash
# The prompt of a run nobody attends is not the owner speaking (ccc-node#3286): in a transcript
# whose every record says `entrypoint: sdk-cli` (`claude -p` — timers, pipelines) a "user-stated"
# claim is stored at rank 1, closes nothing, and a constraint or preference is kept as an
# `observation` (recall only, 7-day TTL). Attended, mixed and unmarked transcripts are unchanged.
# LLM-free, synthetic fixture (a made-up bakery), private DB.
# shellcheck disable=SC2034 # assertion variables are consumed through ok/eval
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$ROOT/claude/hooks/lib/test-stub.sh"
ccc_test_reset_hook_env
pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; echo "  cond: $2"; fi; }
NP="$ROOT/claude/hooks/nunchi/nunchi.py"
export HOME="$TMP/home"; mkdir -p "$HOME/.nunchi"
export NUNCHI_HOME="$TMP/home/.nunchi" GOTGAN_EMBED=off
unset NUNCHI_UNATTENDED_GATE

RULE="최종 출력은 800자 이내로 쓰고 첫 줄에 결과를 적는다"

# transcript <name> <entrypoint>... : one user record and one assistant record per entrypoint;
# "-" leaves the marker out. Every quote below is in the first user record.
transcript() {
  python3 - "$TMP/$1.jsonl" "${@:2}" <<'PY'
import json, sys
path, marks = sys.argv[1], sys.argv[2:]
prompt = ("최종 출력은 800자 이내로 쓰고 첫 줄에 결과를 적는다. 말투는 담백하게 한다. "
          "반죽 온도는 26도로 확인됐다. 오븐 점검이 완료되면 한 줄로 보고한다. 빵집은 월요일에 쉰다.")
with open(path, "w", encoding="utf-8") as fh:
    for mark in marks:
        for role in ("user", "assistant"):
            rec = {"type": role, "message": {"content": prompt if role == "user" else "확인했습니다."}}
            if mark != "-":
                rec["entrypoint"] = mark
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
PY
  printf '%s' "$TMP/$1.jsonl"
}
# feed <transcript> <sid> <kind> <subject> <text> [source] [quote] : one-fact payload into $NUNCHI_DB
feed() {
  python3 - "$@" <<'PY' | python3 "$NP" ingest - 2>&1
import json, sys
tpath, sid, kind, subject, text = sys.argv[1:6]
item = {"kind": kind, "subject": subject, "text": text}
if len(sys.argv) > 6: item["source"] = sys.argv[6]
if len(sys.argv) > 7: item["quote"] = sys.argv[7]
print(json.dumps({"session_id": sid, "transcript_path": tpath, "honcho": [item]}, ensure_ascii=False))
PY
}
# row <text> : "kind|source_rank|review|open"
row() { python3 -c '
import sqlite3, sys
r = sqlite3.connect(sys.argv[1]).execute(
    "select kind, source_rank, review, valid_to is null from peer_facts where fact=?", (sys.argv[2],)).fetchone()
print("|".join(map(str, r)) if r else "missing")' "$NUNCHI_DB" "$1"; }
newdb() { export NUNCHI_DB="$TMP/$1.db"; python3 "$NP" init >/dev/null 2>&1; }

JOB="$(transcript job sdk-cli)"

# 1. a job prompt's rule: rank 1, observation, searchable, never injected
newdb job
out="$(feed "$JOB" job-1 constraint user "$RULE" user-stated "최종 출력은 800자 이내로 쓰고")"
ok "a job prompt's constraint is stored as a rank-1 observation without a review flag" '[ "$(row "$RULE")" = "observation|1|0|1" ]'
ok "the summary line counts it" 'grep -q "ingested 1/1 " <<<"$out" && grep -q " unattended_user_stated=1, skipped_meta_records=0)" <<<"$out"'
feed "$JOB" job-1 preference user "사용자는 담백한 말투를 원한다" user-stated "말투는 담백하게 한다" >/dev/null
ok "a job prompt's preference is stored the same way" '[ "$(row "사용자는 담백한 말투를 원한다")" = "observation|1|0|1" ]'
snap="$(python3 "$NP" snapshot 2>/dev/null)"; hits="$(python3 "$NP" recall "최종 출력 800자" 2>/dev/null)"
ok "neither reaches the SessionStart snapshot" '! grep -q "800자" <<<"$snap" && ! grep -q "담백한" <<<"$snap"'
ok "recall still finds it" 'grep -q "800자" <<<"$hits"'
feed "$JOB" job-1 constraint user "야간에는 배달하지 않는다" user-stated "이 문장은 기록에 없다" >/dev/null
ok "an unverifiable quote adds nothing to the review queue" '[ "$(row "야간에는 배달하지 않는다")" = "observation|1|0|1" ]'

# 2. other kinds keep their kind; what the run measured or inferred is untouched
feed "$JOB" job-1 context user "빵집은 월요일에 쉰다" user-stated "빵집은 월요일에 쉰다" >/dev/null
ok "a user-stated context keeps its kind at rank 1" '[ "$(row "빵집은 월요일에 쉰다")" = "context|1|0|1" ]'
feed "$JOB" job-1 constraint node "반죽은 26도를 넘기지 않는다" measured "반죽 온도는 26도로 확인됐다" >/dev/null
ok "a measured constraint stays a rank-2 constraint" '[ "$(row "반죽은 26도를 넘기지 않는다")" = "constraint|2|0|1" ]'
feed "$JOB" job-1 constraint node "소금은 마지막에 넣는다" inferred >/dev/null
feed "$JOB" job-1 constraint node "설탕은 체에 거른다" >/dev/null
ok "inferred and unlabelled constraints stay constraints" '[ "$(row "소금은 마지막에 넣는다")" = "constraint|1|0|1" ] && [ "$(row "설탕은 체에 거른다")" = "constraint|1|0|1" ]'

# 3. a job prompt closes nothing; the run's own finding still does
newdb close
feed "$JOB" job-2 context session "오븐 점검 보고 대기 중" >/dev/null
feed "$JOB" job-3 constraint session "오븐 점검이 완료되면 한 줄로 보고한다" user-stated "오븐 점검이 완료되면 한 줄로 보고한다" >/dev/null
feed "$JOB" job-3 context session "오븐 점검 완료 보고를 한 줄로 쓴다" user-stated "오븐 점검이 완료되면 한 줄로 보고한다" >/dev/null
ok "an instruction that says 완료 leaves the in-flight fact open" '[ "$(row "오븐 점검 보고 대기 중")" = "context|1|0|1" ]'
feed "$JOB" job-3 context session "오븐 점검 보고 완료" inferred >/dev/null
ok "the run's own completion closes it as before" '[ "$(row "오븐 점검 보고 대기 중")" = "context|1|0|0" ]'

# 4. only a transcript that says sdk-cli on every marked record counts as unattended
for marks in sdk-py cli sdk-ts - "sdk-cli sdk-py" "sdk-cli cli"; do
  name="t-${marks// /-}"; newdb "$name"
  # shellcheck disable=SC2086 # one argument per entrypoint
  t="$(transcript "$name" $marks)"
  out="$(feed "$t" chat-1 constraint user "$RULE" user-stated "최종 출력은 800자 이내로 쓰고")"
  ok "entrypoint [$marks]: the owner's rule is stored as before" '[ "$(row "$RULE")" = "constraint|3|0|1" ]'
  zero="${zero:-}$(grep -o "unattended_user_stated=[0-9]*" <<<"$out" | cut -d= -f2)"
done
ok "the counter stays 0 for all six" '[ "$zero" = 000000 ]'
newdb nested
printf '%s\n' '{"type":"user","entrypoint":"sdk-py","message":{"content":"최종 출력은 800자 이내로 쓰고 첫 줄에 결과를 적는다"},"toolUseResult":{"entrypoint":"sdk-cli"}}' > "$TMP/nested.jsonl"
printf '%s\n' '{"type":"user","message":{"content":"최종 출력은 800자 이내로 쓰고 첫 줄에 결과를 적는다"},"toolUseResult":{"entrypoint":"sdk-cli"}}' > "$TMP/nested-only.jsonl"
feed "$TMP/nested.jsonl" chat-2 constraint user "$RULE" user-stated "최종 출력은 800자 이내로 쓰고" >/dev/null
ok "a tool result that names sdk-cli does not mark the run" '[ "$(row "$RULE")" = "constraint|3|0|1" ]'
newdb nested-only
feed "$TMP/nested-only.jsonl" chat-3 constraint user "$RULE" user-stated "최종 출력은 800자 이내로 쓰고" >/dev/null
ok "not even when no record carries the marker" '[ "$(row "$RULE")" = "constraint|3|0|1" ]'

# 5. the off switch stores everything as before
for v in 0 false off no; do
  newdb "off-$v"
  NUNCHI_UNATTENDED_GATE=$v feed "$JOB" job-1 constraint user "$RULE" user-stated "최종 출력은 800자 이내로 쓰고" >/dev/null
  ok "NUNCHI_UNATTENDED_GATE=$v keeps the previous behaviour" '[ "$(row "$RULE")" = "constraint|3|0|1" ]'
done

echo "PASS=$pass FAIL=$fail"
[ "$fail" -eq 0 ]
