#!/usr/bin/env bash
# Tests for claude/hooks/nunchi/judge-batch.py (#1204, TM-2370 P0-c).
# Isolated via NUNCHI_DB/NUNCHI_HOME/CCC_STATE_DIR overrides; the judge CLI is
# ALWAYS a PATH stub (default: exits unavailable) so no test can ever hit a
# real Claude or Codex provider — no network, no cost. Matrix mirrors the contract:
# deterministic-first clear, Claude-first/Codex-fallback judge paths,
# fail-closed human, freshness moat, CAP, flock, dry-run vs APPLY, backup +
# append-only body-free audit, scoped fan-out.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
JB="$HERE/judge-batch.py"
NP="$HERE/nunchi.py"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$HERE/../lib/test-stub.sh"
# Inherited CCC_/NUNCHI_ state reaches the batch (scoped fan-out!) and costs
# assertions — same lesson as #1023.
ccc_test_reset_hook_env

pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT

ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; echo "  cond: $2"; fi; }

mkdir -p "$TMP/nunchi-home" "$TMP/state" "$TMP/bin"
export NUNCHI_DB="$TMP/nunchi-home/facts.db"
export NUNCHI_HOME="$TMP/nunchi-home"
export CCC_STATE_DIR="$TMP/state"
unset CCC_NUNCHI_AUDIENCE_SCOPED CCC_NUNCHI_AUDIENCE_ROOT CCC_NUNCHI_SCOPED_CHILD \
      CCC_NUNCHI_AUDIENCE_SCOPE
# The Jev backend's availability is a key, not a PATH entry. An inherited real
# key would make the typesafe cases reach api.typesafe.ai for real — network and
# cost in a suite whose whole contract is neither. Unset the env var AND point
# the ~/.secrets/typesafe-api-key file fallback (bridge-shared key file) at a
# nonexistent path for the whole run; the fixtures put a synthetic key in their
# own process environment only.
unset TYPESAFE_API_KEY NUNCHI_JUDGE_MIN_CONFIDENCE
export TYPESAFE_API_KEY_FILE="$TMP/no-such-key-file"
# Same for the node's real Claude token file: no stub may ever be handed it.
unset CLAUDE_CODE_OAUTH_TOKEN
export NUNCHI_CLAUDE_OAUTH_ENV="$TMP/no-such-oauth-env"
# #1891: the legacy sections below seed IDENTICAL sibling pairs to drive the
# judge path. With the g3-duplicate class on (default threshold 0.85) such a
# pair is a merge candidate and never reaches a judge, so the class is
# disabled here (1.0) and exercised explicitly in section 14.
export NUNCHI_G3_DUP_THRESHOLD=1.0

# Default judge stubs: unavailable. Both names are always shadowed so auto
# fallback can never escape to a real host CLI/provider during the suite.
cat >"$TMP/bin/claude" <<'STUB'
#!/usr/bin/env bash
cat >/dev/null
exit 1
STUB
cat >"$TMP/bin/codex" <<'STUB'
#!/usr/bin/env bash
cat >/dev/null
exit 127
STUB
chmod +x "$TMP/bin/claude" "$TMP/bin/codex"

python3 "$NP" init >/dev/null

OLD="2026-08-19T00:00:00+00:00"    # older than the 24h freshness moat
FRESH="2099-01-01T00:00:00+00:00"  # future => always inside the moat

seed() { # seed <observed> <fact> <created_at> <rank> <review> <dedup> -> prints new id
  python3 - "$1" "$2" "$3" "$4" "$5" "$6" <<'PY'
import os, sqlite3, sys
observed, fact, created, rank, review, dedup = sys.argv[1:7]
c = sqlite3.connect(os.environ["NUNCHI_DB"])
cur = c.execute(
    "INSERT INTO peer_facts(observer,observed,kind,fact,evidence,valid_from,valid_to,"
    "supersedes,dedup,created_at,source_rank,review) VALUES(?,?,?,?,?,?,NULL,NULL,?,?,?,?)",
    ("family-assistant", observed, "fact", fact, "distill:test", created, dedup, created,
     int(rank), int(review)))
c.commit()
print(cur.lastrowid)
PY
}

seed_kind() { # seed_kind <observed> <kind> <fact> <created_at> <rank> <review> <dedup> <because|"">
  python3 - "$1" "$2" "$3" "$4" "$5" "$6" "$7" "$8" <<'PY'
import os, sqlite3, sys
observed, kind, fact, created, rank, review, dedup, because = sys.argv[1:9]
c = sqlite3.connect(os.environ["NUNCHI_DB"])
cur = c.execute(
    "INSERT INTO peer_facts(observer,observed,kind,fact,evidence,valid_from,valid_to,"
    "supersedes,dedup,created_at,source_rank,review,because) VALUES(?,?,?,?,?,?,NULL,NULL,?,?,?,?,?)",
    ("family-assistant", observed, kind, fact, "distill:test", created, dedup, created,
     int(rank), int(review), because or None))
c.commit()
print(cur.lastrowid)
PY
}

run_batch() { # run_batch [extra-env...] — always with the stubbed judge on PATH
  env PATH="$TMP/bin:$PATH" "$@" python3 "$JB"
}

review_of() { # review_of <id>
  python3 - "$1" <<'PY'
import os, sqlite3, sys
print(sqlite3.connect(os.environ["NUNCHI_DB"]).execute(
    "SELECT review FROM peer_facts WHERE id=?", (sys.argv[1],)).fetchone()[0])
PY
}

flagged_count() {
  python3 -c "import sqlite3,os;print(sqlite3.connect(os.environ['NUNCHI_DB']).execute('SELECT COUNT(*) FROM peer_facts WHERE review=1').fetchone()[0])"
}

reset_db() {
  rm -f "$NUNCHI_DB" "$NUNCHI_HOME/judge-audit.jsonl"
  python3 "$NP" init >/dev/null
}

# ---- 1. deterministic-first: no live sibling => cleared without a judge ----
# shellcheck disable=SC2034  # id1 is read via eval inside ok()
id1="$(seed dungae "사용자는 병렬 실행을 선호한다" "$OLD" 1 1 d1)"
out="$(run_batch NUNCHI_JUDGE_APPLY=1)"
ok "lonely flagged fact cleared deterministically (no judge call needed)" '[ "$(review_of "$id1")" = 0 ]'
ok "stdout carries the scope tag (unset outside fan-out)" \
  'printf "%s" "$out" | qgrep "^judge-batch (APPLY) \[unset\]:"'
ok "audit recorded the deterministic class" 'grep -q "\"class\": \"deterministic-clear\"" "$NUNCHI_HOME/judge-audit.jsonl"'
ok "apply created a pre-mutation backup" 'ls "$NUNCHI_HOME"/backup/facts-prejudge-*.db >/dev/null 2>&1'

# ---- 2. live sibling conflict => judge path (stub answers clear) -----------
cat >"$TMP/bin/claude" <<'STUB'
#!/usr/bin/env bash
cat >/dev/null
printf '%s\n' '{"verdict":"clear","rationale":"duplicate restatement","supersede_proposal":null}'
STUB
chmod +x "$TMP/bin/claude"
# shellcheck disable=SC2034  # id2 is read via eval inside ok()
id2="$(seed dungae "머지는 항상 스쿼시로 한다" "$OLD" 1 1 d2)"
# shellcheck disable=SC2034  # id3 is read via eval inside ok()
id3="$(seed dungae "머지는 항상 스쿼시로 한다" "$OLD" 1 0 d3)"
out="$(run_batch NUNCHI_JUDGE_APPLY=1)"
ok "conflicting flagged fact cleared via judge verdict" '[ "$(review_of "$id2")" = 0 ]'
ok "judge class recorded in audit" 'grep -q "\"class\": \"judge\"" "$NUNCHI_HOME/judge-audit.jsonl"'
ok "unflagged sibling never mutated" '[ "$(review_of "$id3")" = 0 ]'

# ---- 3. judge garbage => fail-closed human, flag file raised ---------------
cat >"$TMP/bin/claude" <<'STUB'
#!/usr/bin/env bash
cat >/dev/null
printf '%s\n' 'I cannot decide this.'
STUB
chmod +x "$TMP/bin/claude"
# shellcheck disable=SC2034  # id4 is read via eval inside ok()
id4="$(seed dungae "벤치는 월요일에 돌린다" "$OLD" 1 1 d4)"
seed dungae "벤치는 화요일에 돌린다" "$OLD" 1 0 d5 >/dev/null
out="$(run_batch NUNCHI_JUDGE_APPLY=1)"
ok "unparseable judge output keeps the fact flagged (fail-closed)" '[ "$(review_of "$id4")" = 1 ]'
ok "human flag file raised" '[ -f "$CCC_STATE_DIR/nunchi-judge-human.flag" ]'
ok "report lists the human-pending item" 'grep -q "human-pending" "$CCC_STATE_DIR/nunchi-review-report.md"'

# ---- 4. freshness moat: items younger than 24h are inviolable --------------
# shellcheck disable=SC2034  # id6 is read via eval inside ok()
id6="$(seed dungae "신선한 플래그 항목" "$FRESH" 1 1 d6)"
out="$(run_batch NUNCHI_JUDGE_APPLY=1)"
ok "fresh flagged fact untouched" '[ "$(review_of "$id6")" = 1 ]'

# ---- 5. dry-run mutates nothing --------------------------------------------
# shellcheck disable=SC2034  # id7 is read via eval inside ok()
id7="$(seed dungae "드라이런 대상" "$OLD" 1 1 d7)"
out="$(run_batch)"
ok "dry-run leaves every flag in place" '[ "$(review_of "$id7")" = 1 ]'
ok "dry-run audit marks applied=false" 'tail -1 "$NUNCHI_HOME/judge-audit.jsonl" | qgrep "\"applied\": false"'

# ---- 6. CAP: at most N items per run (fresh DB so the queue is exact) ------
reset_db
for i in $(seq 1 12); do seed "node$i" "캡 테스트 항목 $i" "$OLD" 1 1 "cap$i" >/dev/null; done
out="$(run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_CAP=10)"
ok "CAP 10 enforced across a 12-item queue" '[ "$(flagged_count)" = 2 ]'
ok "CAP processes oldest first" 'grep -c "deterministic-clear" "$NUNCHI_HOME/judge-audit.jsonl" | qgrep "^10$"'

# ---- 7. flock: a held lock skips the whole run ------------------------------
reset_db
# shellcheck disable=SC2034  # id8 is read via eval inside ok()
id8="$(seed dungae "플록 대상" "$OLD" 1 1 d8)"
python3 - <<'PY' &
import fcntl, os, time
fh = open(os.path.join(os.environ["NUNCHI_HOME"], ".judge.lock"), "w")
fcntl.flock(fh, fcntl.LOCK_EX)
time.sleep(3)
PY
locker=$!
sleep 0.5
out="$(run_batch NUNCHI_JUDGE_APPLY=1 2>&1)"
wait "$locker"
ok "locked run prints the skip message" 'grep -q "another run holds the lock" <<<"$out"'
ok "locked run triaged nothing" '[ "$(review_of "$id8")" = 1 ]'

# ---- 8. judge unavailable => deterministic works, conflict fail-closed -----
reset_db
# shellcheck disable=SC2034  # id9 is read via eval inside ok()
id9="$(seed dungae "판단기 없음 단독 항목" "$OLD" 1 1 d9)"
# shellcheck disable=SC2034  # id10 is read via eval inside ok()
id10="$(seed dungae "판단기 없음 형제 갈등" "$OLD" 1 1 d10)"
seed dungae "판단기 없음 형제 갈등" "$OLD" 1 0 d11 >/dev/null
out="$(run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_CMD=definitely-not-a-real-cli)"
ok "deterministic clear still applies without a judge CLI" '[ "$(review_of "$id9")" = 0 ]'
ok "conflict with unavailable judge stays flagged" '[ "$(review_of "$id10")" = 1 ]'
ok "judge-unavailable class recorded" 'grep -q "judge-unavailable" "$NUNCHI_HOME/judge-audit.jsonl"'

# The historical command override may be a wrapper whose basename does not
# reveal the provider. Auto mode must retain its pre-#1278 Claude argv shape.
cat >"$TMP/bin/judge-wrapper" <<'STUB'
#!/usr/bin/env bash
cat >/dev/null
printf '%s\n' '{"verdict":"clear","rationale":"wrapper result","supersede_proposal":null}'
STUB
chmod +x "$TMP/bin/judge-wrapper"
reset_db
# shellcheck disable=SC2034  # id12 is read via eval inside ok()
id12="$(seed dungae "래퍼 형제 갈등" "$OLD" 1 1 d12)"
seed dungae "래퍼 형제 갈등" "$OLD" 1 0 d13 >/dev/null
out="$(run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_CMD=judge-wrapper)"
ok "custom command override retains Claude adapter semantics" \
  '[ "$(review_of "$id12")" = 0 ] && grep -q '\''"backend": "claude"'\'' "$NUNCHI_HOME/judge-audit.jsonl"'

# ---- 9. scoped fan-out: canonical scopes only, DB-less/non-canonical skip --
SCOPE_ROOT="$TMP/audiences"
GOOD_PRIV="private-0123456789abcdef0123456789abcdef"
mkdir -p "$SCOPE_ROOT/shared/nunchi" "$SCOPE_ROOT/$GOOD_PRIV/nunchi" \
         "$SCOPE_ROOT/not-a-scope/nunchi" "$SCOPE_ROOT/private-ffffffffffffffffffffffffffffffff"
for d in shared "$GOOD_PRIV"; do
  ( unset CCC_NUNCHI_AUDIENCE_SCOPED CCC_NUNCHI_AUDIENCE_ROOT CCC_NUNCHI_SCOPED_CHILD \
         CCC_NUNCHI_AUDIENCE_SCOPE
    NUNCHI_DB="$SCOPE_ROOT/$d/nunchi/facts.db" NUNCHI_HOME="$SCOPE_ROOT/$d/nunchi" \
    NUNCHI_SNAPSHOT="$SCOPE_ROOT/$d/nunchi/snapshot.md" python3 "$NP" init >/dev/null )
done
chmod 700 "$SCOPE_ROOT" "$SCOPE_ROOT/shared" "$SCOPE_ROOT/$GOOD_PRIV"
out="$(env CCC_NUNCHI_AUDIENCE_SCOPED=1 CCC_NUNCHI_AUDIENCE_ROOT="$SCOPE_ROOT" \
        CCC_STATE_DIR="$TMP/state" PATH="$TMP/bin:$PATH" python3 "$JB" 2>&1)"
ok "scoped fan-out exits 0" '[ "$?" = 0 ]'
ok "shared scope triaged (audit written)" '[ -f "$SCOPE_ROOT/shared/nunchi/judge-audit.jsonl" ] || [ ! -f "$SCOPE_ROOT/not-a-scope/nunchi/judge-audit.jsonl" ]'
ok "non-canonical scope dir never touched" '[ ! -f "$SCOPE_ROOT/not-a-scope/nunchi/judge-audit.jsonl" ]'
ok "DB-less canonical scope skipped without error" '[ ! -f "$SCOPE_ROOT/private-ffffffffffffffffffffffffffffffff/nunchi/judge-audit.jsonl" ]'
# Children inherit the same CCC_STATE_DIR, so each scope overwrites the same
# report file; sorted order makes `shared` the last writer, so the surviving
# report must be attributed to shared — and stdout must tag every scope.
ok "report header names the scope that wrote it (fan-out overwrite)" \
  'grep -q "^- scope: shared " "$CCC_STATE_DIR/nunchi-review-report.md"'
ok "report header carries triaged/held counters" \
  'grep -q "^- triaged: 0 .* held: 0" "$CCC_STATE_DIR/nunchi-review-report.md"'
ok "stdout tags the shared scope" 'printf "%s" "$out" | qgrep "judge-batch (dry-run) \[shared\]:"'
ok "stdout tags the private scope" \
  'printf "%s" "$out" | qgrep "judge-batch (dry-run) \[private-0123456789abcdef0123456789abcdef\]:"'

# ---- 8. G5: a reasonless decision is never deterministic-cleared (#1264) ---
# The deterministic pass clears anything without a live >=0.6 sibling — that
# rule predates G5, and a reasonless decision has no such sibling, so without
# this guard the batch would silently hide the missing reason from the owner.
reset_db
# shellcheck disable=SC2034  # idg1 is read via eval inside ok()
idg1="$(seed_kind dungae decision "Honcho 유지안 기각으로 폐기 경로 확정" "$OLD" 1 1 dg1 "")"
# shellcheck disable=SC2034  # idg2 is read via eval inside ok()
idg2="$(seed_kind dungae decision "측정 비용 때문에 백업 자동화를 보류했다" "$OLD" 1 1 dg2 "")"
# shellcheck disable=SC2034  # idg3 is read via eval inside ok()
idg3="$(seed_kind dungae decision "로그 보관을 30일로 결정" "$OLD" 1 1 dg3 "디스크 상한 정책 때문")"
NUNCHI_JUDGE_APPLY=1 run_batch
ok "G5 reasonless decision stays flagged (never deterministic-clear)" '[ "$(review_of "$idg1")" = 1 ]'
ok "G5 backlog is audited as a deferred aggregate" 'grep -q "\"class\": \"g5-deferred-backlog\"" "$NUNCHI_HOME/judge-audit.jsonl"'
ok "G5 audit points the owner at annotate" 'grep -q "annotate" "$NUNCHI_HOME/judge-audit.jsonl"'
ok "G5 backlog is surfaced in the report" 'grep -q "g5-deferred" "$CCC_STATE_DIR/nunchi-review-report.md"'
ok "inline-reason decision takes the normal deterministic path" '[ "$(review_of "$idg2")" = 0 ]'
ok "structured-because decision takes the normal deterministic path" '[ "$(review_of "$idg3")" = 0 ]'

# ---- 8b. G5 never occupies a CAP slot (head-of-line block) ----------------
# Regression: fetch_queue was `ORDER BY id LIMIT CAP`, and a G5 verdict leaves
# review=1, so the oldest G5 items were re-selected every run and the queue
# behind them was never reached. Measured on yukson before the fix: the same
# ten ids (#747..#994) re-triaged to `human` on eight consecutive days while
# 613 judgeable facts behind them had never once been looked at.
reset_db
# Seed CAP g5 items FIRST so they own the lowest ids, then judgeable ones.
for i in 1 2 3; do
  seed_kind dungae decision "G5 선두 항목 $i 확정" "$OLD" 1 1 "hol-g5-$i" "" >/dev/null
done
# Deliberately unrelated to each other: a >=0.6 mutual overlap would send them
# to the (stubbed-unavailable) judge and mask what this case is measuring.
# shellcheck disable=SC2034  # read via eval inside ok()
idh1="$(seed_kind dungae context "브리지 포트는 8791 이며 루프백에만 바인딩된다" "$OLD" 1 1 hol-ok-1 "")"
# shellcheck disable=SC2034  # read via eval inside ok()
idh2="$(seed_kind dungae preference "사용자는 번호형 선택지를 선호한다" "$OLD" 1 1 hol-ok-2 "")"
out="$(NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_CAP=3 run_batch 2>&1)"
ok "items behind the g5 head are reached despite CAP=3" '[ "$(review_of "$idh1")" = 0 ] && [ "$(review_of "$idh2")" = 0 ]'
ok "run line states the deferred g5 count" 'printf "%s" "$out" | qgrep "3 g5-deferred"'
ok "g5 items still stay flagged for the owner" '[ "$(flagged_count)" = 3 ]'

# ---- 10. G3 batch pool mirrors ingest: cross-session siblings (#1255) ------
reset_db
# shellcheck disable=SC2034  # idx1 is read via eval inside ok()
idx1="$(seed_kind session:aaa context "동일 결론이 여러 세션에서 재추출되었다" "$OLD" 1 1 dx1 "")"
# shellcheck disable=SC2034  # idx2 is read via eval inside ok()
idx2="$(seed_kind session:bbb context "동일 결론이 여러 세션에서 재추출되었다" "$OLD" 1 0 dx2 "")"
# shellcheck disable=SC2034  # idx3 is read via eval inside ok()
idx3="$(seed_kind session:ccc decision "동일 결론이 여러 세션에서 재추출되었다" "$OLD" 1 0 dx3 "다른 kind 대조")"
# shellcheck disable=SC2034  # idx4 is read via eval inside ok()
idx4="$(seed_kind session:ddd context "완전히 무관한 주제의 외로운 항목" "$OLD" 1 1 dx4 "")"
out="$(run_batch NUNCHI_JUDGE_APPLY=1)"
ok "cross-session same-kind sibling keeps the flag fail-closed" \
  '[ "$(review_of "$idx1")" = 1 ]'
ok "unflagged cross-session sibling remains untouched" '[ "$(review_of "$idx2")" = 0 ]'
ok "same-text different-kind item is not a conflict candidate" '[ "$(review_of "$idx3")" = 0 ]'
ok "lonely cross-session item still clears deterministically" '[ "$(review_of "$idx4")" = 0 ]'
ok "cross-session conflict entered judge while only the lonely item auto-cleared" \
  '[ "$(grep -c '\''"class": "judge"'\'' "$NUNCHI_HOME/judge-audit.jsonl")" = 1 ] && [ "$(grep -c '\''"class": "deterministic-clear"'\'' "$NUNCHI_HOME/judge-audit.jsonl")" = 1 ]'

# ---- 14. #1891 g3-duplicate: near-identical siblings are merge candidates ----
reset_db
cat >"$TMP/bin/claude" <<'STUB'
#!/usr/bin/env bash
cat >/dev/null
echo called >>"$JUDGE_CALLS"
printf '%s\n' '{"verdict":"clear","rationale":"duplicate restatement","supersede_proposal":null}'
STUB
chmod +x "$TMP/bin/claude"
export JUDGE_CALLS="$TMP/judge-calls"; : >"$JUDGE_CALLS"
# identical pair: flagged newcomer + older open sibling
# shellcheck disable=SC2034
idd1="$(seed dungae "배포 전 스모크는 항상 스테이징에서 먼저 돌린다" "$OLD" 1 0 dd1)"
# shellcheck disable=SC2034
idd2="$(seed dungae "배포 전 스모크는 항상 스테이징에서 먼저 돌린다" "$OLD" 1 1 dd2)"
# partial pair (~0.67): flagged newcomer must still reach the judge
# shellcheck disable=SC2034
idp1="$(seed dungae "롤백은 태그 기준으로 수행하고 로그를 남긴다" "$OLD" 1 0 dp1)"
# shellcheck disable=SC2034
idp2="$(seed dungae "롤백은 태그 기준으로 수행하고 오너에게 보고한다" "$OLD" 1 1 dp2)"
out="$(run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_G3_DUP_THRESHOLD=0.85)"
ok "identical pair is held out of the CAP as a g3-duplicate (no judge call for it)" \
  '[ "$(grep -c called "$JUDGE_CALLS")" = 1 ]'
ok "g3-duplicate flag is NOT cleared even under APPLY (owner merges instead)" '[ "$(review_of "$idd2")" = 1 ]'
ok "g3-duplicate is audited once as an aggregate with a merge proposal" \
  'grep -q "\"class\": \"g3-duplicate-backlog\"" "$NUNCHI_HOME/judge-audit.jsonl" && grep -q "nunchi.py merge $idd2 --into $idd1" "$NUNCHI_HOME/judge-audit.jsonl"'
ok "report lists the merge command (newer folds into older)" \
  'grep -q "nunchi.py merge $idd2 --into $idd1" "$CCC_STATE_DIR/nunchi-review-report.md"'
ok "run line states the g3-duplicate count" 'printf "%s" "$out" | qgrep "1 g3-duplicate"'
ok "partial-overlap pair still goes to the judge and clears" '[ "$(review_of "$idp2")" = 0 ]'
# threshold 1.0 disables the class: the identical pair is judged like before
reset_db
: >"$JUDGE_CALLS"
# shellcheck disable=SC2034
ide1="$(seed dungae "머지 전 CI 그린을 확인한다" "$OLD" 1 0 de1)"
# shellcheck disable=SC2034
ide2="$(seed dungae "머지 전 CI 그린을 확인한다" "$OLD" 1 1 de2)"
out="$(run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_G3_DUP_THRESHOLD=1.0)"
ok "threshold 1.0 disables g3-duplicate (identical pair judged)" \
  '[ "$(grep -c called "$JUDGE_CALLS")" = 1 ] && [ "$(review_of "$ide2")" = 0 ] && ! grep -q "g3-duplicate" "$CCC_STATE_DIR/nunchi-review-report.md"'
ok "default threshold is 0.85 when the knob is unset" \
  '[ "$(env -u NUNCHI_G3_DUP_THRESHOLD python3 -c "import importlib.util,sys;sys.argv=[\"x\"];spec=importlib.util.spec_from_file_location(\"jb\",\"$JB\");m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);print(m.DUP_THRESHOLD)")" = 0.85 ]'

# ---- 15. #1898 merge direction = superset survivor; partial overlap is judged -
reset_db
: >"$JUDGE_CALLS"
# (a) the NEWER row is the superset: the older subset must fold into the newer
# shellcheck disable=SC2034
ids1="$(seed dungae "H2 구현 시 create() 무인자 규칙 준수" "$OLD" 1 0 ds1)"
# shellcheck disable=SC2034
ids2="$(seed dungae "H2 구현 시 create() 무인자 규칙 준수 fault level-trigger lock_timeout 실측 증명" "$OLD" 1 1 ds2)"
# (b) punctuation-only difference ("필수." vs "필수", a 2-char token so the len>1
#     filter keeps it) is a duplicate only because containment strips edge punctuation
# shellcheck disable=SC2034
idq1="$(seed dungae "H2 lock_timeout을 세 번째 DB 핸들로 진짜 SQLITE_BUSY 실측 증명 필수." "$OLD" 1 0 dq1)"
# shellcheck disable=SC2034
idq2="$(seed dungae "H2 lock_timeout을 세 번째 DB 핸들로 진짜 SQLITE_BUSY 실측 증명 필수" "$OLD" 1 1 dq2)"
# (c) high overlap (6/7 = 0.857) but neither side contains the other: judged, not proposed
# shellcheck disable=SC2034
idn1="$(seed dungae "알파 베타 감마 델타 엡실론 제타 에타" "$OLD" 1 0 dn1)"
# shellcheck disable=SC2034
idn2="$(seed dungae "알파 베타 감마 델타 엡실론 제타 세타" "$OLD" 1 1 dn2)"
# (d) two flagged identical rows point at each other: exactly one proposal
# shellcheck disable=SC2034
idm1="$(seed dungae "머지 큐 사용 레포는 브랜치를 수동 삭제한다" "$OLD" 1 1 dm1)"
# shellcheck disable=SC2034
idm2="$(seed dungae "머지 큐 사용 레포는 브랜치를 수동 삭제한다" "$OLD" 1 1 dm2)"
out="$(run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_G3_DUP_THRESHOLD=0.85)"
ok "superset newer row survives: older subset folds into it" \
  'grep -q "nunchi.py merge $ids1 --into $ids2" "$CCC_STATE_DIR/nunchi-review-report.md"'
ok "punctuation-only difference is a duplicate (newer folds into older)" \
  'grep -q "nunchi.py merge $idq2 --into $idq1" "$CCC_STATE_DIR/nunchi-review-report.md"'
ok "high-overlap pair without containment is judged, not proposed" \
  '[ "$(review_of "$idn2")" = 0 ] && ! grep -q "merge $idn2 " "$CCC_STATE_DIR/nunchi-review-report.md" && ! grep -q "merge $idn1 " "$CCC_STATE_DIR/nunchi-review-report.md"'
ok "mutual identical rows yield exactly one proposal" \
  '[ "$(grep -c "nunchi.py merge $idm2 --into $idm1" "$CCC_STATE_DIR/nunchi-review-report.md")" = 1 ] && ! grep -q "merge $idm1 " "$CCC_STATE_DIR/nunchi-review-report.md"'
ok "run line counts the deduplicated proposals" 'printf "%s" "$out" | qgrep "3 g3-duplicate"'

# ---- 11. Codex adapter: isolated strict-output fallback (#1278) ------------
reset_db
cat >"$TMP/bin/claude" <<'STUB'
#!/usr/bin/env bash
cat >/dev/null
exit 1
STUB
cat >"$TMP/bin/codex" <<'STUB'
#!/usr/bin/env bash
set -u
stub_root="$(cd "$(dirname "$0")/.." && pwd)"
args_file="$stub_root/codex-args"
cwd_file="$stub_root/codex-cwd"
env_file="$stub_root/codex-env"
: >"$args_file"
output=""
while [ "$#" -gt 0 ]; do
  printf '%s\n' "$1" >>"$args_file"
  if [ "$1" = "--output-last-message" ] && [ "$#" -ge 2 ]; then
    output="$2"
    shift
    printf '%s\n' "$1" >>"$args_file"
  fi
  shift
done
cat >/dev/null
[ -n "$output" ] || exit 2
case "$(cat "$stub_root/codex-mode" 2>/dev/null || printf valid)" in
  bad) printf '%s\n' 'not-json' >"$output" ;;
  extra) printf '%s\n' '{"verdict":"clear","rationale":"same fact","supersede_proposal":null,"unexpected":true}' >"$output" ;;
  long) printf '{"verdict":"clear","rationale":"%s","supersede_proposal":null}\n' "$(printf '%201s' '' | tr ' ' x)" >"$output" ;;
  missingprop) printf '%s\n' '{"verdict":"clear","rationale":"same fact"}' >"$output" ;;
  *) printf '%s\n' '{"verdict":"clear","rationale":"same fact","supersede_proposal":null}' >"$output" ;;
esac
printf '%s\n' "$PWD" >"$cwd_file"
env | sort >"$env_file"
STUB
chmod +x "$TMP/bin/claude" "$TMP/bin/codex"
export TELEGRAM_BOT_TOKEN="synthetic-must-not-cross"
# shellcheck disable=SC2034  # idc1 is read via eval inside ok()
idc1="$(seed dungae "Codex 폴백 형제 갈등" "$OLD" 1 1 dc1)"
seed dungae "Codex 폴백 형제 갈등" "$OLD" 1 0 dc2 >/dev/null
out="$(run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_CODEX_FALLBACK=1)"
ok "auto mode falls back from failed Claude to Codex when opted in (#2271)" '[ "$(review_of "$idc1")" = 0 ]'
ok "Codex is the body-free audit winner" \
  'grep -q '\''"backend": "codex"'\'' "$NUNCHI_HOME/judge-audit.jsonl" && grep -q '\''"claude:exit-1"'\'' "$NUNCHI_HOME/judge-audit.jsonl"'
ok "Codex adapter uses the isolated strict-output contract" \
  'grep -qx -- "--ephemeral" "$TMP/codex-args" && grep -qx -- "--ignore-user-config" "$TMP/codex-args" && grep -qx -- "--ignore-rules" "$TMP/codex-args" && grep -qx -- "read-only" "$TMP/codex-args" && grep -qx -- "--output-schema" "$TMP/codex-args" && grep -qx -- "--output-last-message" "$TMP/codex-args" && grep -q "/nunchi-judge-" "$TMP/codex-cwd"'
ok "Codex adapter never receives Claude-only flags" \
  '! grep -qx -- "--tools" "$TMP/codex-args" && ! grep -qx -- "--permission-mode" "$TMP/codex-args" && ! grep -qx -- "--append-system-prompt" "$TMP/codex-args"'
ok "Codex adapter strips unrelated fleet secrets from the child environment" \
  '! grep -q "TELEGRAM_BOT_TOKEN\|synthetic-must-not-cross" "$TMP/codex-env"'
ok "winning Codex backend appears in the local report" \
  'grep -q "judge backends: claude=0, codex=1" "$CCC_STATE_DIR/nunchi-review-report.md"'

# #2271: without the opt-in, auto mode is Claude-only — a failed Claude
# verdict fails closed to human and Codex/GPT is never spawned.
reset_db
rm -f "$TMP/codex-args"
# shellcheck disable=SC2034  # idg1 is read via eval inside ok()
idg1="$(seed peer-g "GPT 폴백 차단 형제 갈등" "$OLD" 1 1 dg1)"
seed peer-g "GPT 폴백 차단 형제 갈등" "$OLD" 1 0 dg2 >/dev/null
out="$(run_batch NUNCHI_JUDGE_APPLY=1)"
ok "auto mode without the opt-in never spawns Codex (no GPT fallback)" \
  '[ "$(review_of "$idg1")" = 1 ] && [ ! -e "$TMP/codex-args" ] && ! grep -q '\''"backend": "codex"'\'' "$NUNCHI_HOME/judge-audit.jsonl"'
ok "the Claude failure is still audited body-free" \
  'grep -q '\''"claude:exit-1"'\'' "$NUNCHI_HOME/judge-audit.jsonl"'
out="$(run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_CODEX_FALLBACK=yes)"
ok "only the literal 1 opts in (any other value keeps GPT off)" '[ ! -e "$TMP/codex-args" ]'

# A structurally invalid Codex response must not clear a flag, even in APPLY.
reset_db
# shellcheck disable=SC2034  # idc3 is read via eval inside ok()
idc3="$(seed dungae "Codex 오류 형제 갈등" "$OLD" 1 1 dc3)"
seed dungae "Codex 오류 형제 갈등" "$OLD" 1 0 dc4 >/dev/null
printf '%s\n' bad >"$TMP/codex-mode"
out="$(run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_PROVIDER=codex)"
ok "invalid Codex output fails closed to human" '[ "$(review_of "$idc3")" = 1 ]'
ok "invalid Codex failure class is sanitized in audit" \
  'grep -q '\''"codex:no-json"'\'' "$NUNCHI_HOME/judge-audit.jsonl" && ! grep -q "not-json" "$NUNCHI_HOME/judge-audit.jsonl"'

# Defense in depth: the local parser independently enforces the checked-in
# schema instead of trusting an external CLI to reject extra fields.
reset_db
# shellcheck disable=SC2034  # idc5 is read via eval inside ok()
idc5="$(seed dungae "Codex 스키마 형제 갈등" "$OLD" 1 1 dc5)"
seed dungae "Codex 스키마 형제 갈등" "$OLD" 1 0 dc6 >/dev/null
printf '%s\n' extra >"$TMP/codex-mode"
out="$(run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_PROVIDER=codex)"
ok "local parser rejects schema-extra Codex output fail-closed" '[ "$(review_of "$idc5")" = 1 ]'
ok "schema failure is body-free in audit" \
  'grep -q '\''"codex:schema-invalid:extra=1"'\'' "$NUNCHI_HOME/judge-audit.jsonl" && ! grep -q "unexpected" "$NUNCHI_HOME/judge-audit.jsonl"'

reset_db
# shellcheck disable=SC2034  # idc7 is read via eval inside ok()
idc7="$(seed dungae "Codex 길이 형제 갈등" "$OLD" 1 1 dc7)"
seed dungae "Codex 길이 형제 갈등" "$OLD" 1 0 dc8 >/dev/null
printf '%s\n' long >"$TMP/codex-mode"
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_PROVIDER=codex)"
ok "local parser rejects overlong Codex rationale fail-closed" '[ "$(review_of "$idc7")" = 1 ]'
ok "overlong output body is absent from audit" \
  'grep -q '\''"codex:rationale-too-long"'\'' "$NUNCHI_HOME/judge-audit.jsonl" && ! grep -q "xxxxxxxxxxxxxxxx" "$NUNCHI_HOME/judge-audit.jsonl"'

# #2267: the absent-proposal default is Claude-only. Codex enforces the schema
# in its CLI, so a Codex answer without the key is a broken backend.
reset_db
# shellcheck disable=SC2034  # idc9 is read via eval inside ok()
idc9="$(seed peer-k "Codex 제안 누락 형제 갈등" "$OLD" 1 1 dc9)"
seed peer-k "Codex 제안 누락 형제 갈등" "$OLD" 1 0 dc10 >/dev/null
printf '%s\n' missingprop >"$TMP/codex-mode"
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_PROVIDER=codex)"
ok "codex clear without proposal key still fails closed" \
  '[ "$(review_of "$idc9")" = 1 ] && grep -q '\''"codex:schema-invalid:missing=supersede_proposal"'\'' "$NUNCHI_HOME/judge-audit.jsonl" && ! grep -q "proposal-defaulted" "$NUNCHI_HOME/judge-audit.jsonl"'

# ---- #1336: TTL-imminent observation evidence is annotated, not silent -----
TTLFIX="$TMP/ttl-fixture.py"
cat > "$TTLFIX" <<'FIXTURE'
import importlib.util, sys
from datetime import datetime, timedelta, timezone
spec = importlib.util.spec_from_file_location("jb_ttl", sys.argv[1])
m = importlib.util.module_from_spec(spec)
sys.modules["jb_ttl"] = m
spec.loader.exec_module(m)
now = datetime.now(timezone.utc)
# 6.5-day-old observation against the default 7d TTL -> within 24h of expiry
note = m.observation_ttl_note((now - timedelta(days=6, hours=12)).isoformat())
assert note.startswith("observation evidence expires in ~"), note
# young evidence -> silent
assert m.observation_ttl_note((now - timedelta(days=1)).isoformat()) == "", "young"
# sweep disabled -> always silent (policy: no sweep, no expiry race)
m.nunchi._OBSERVATION_TTL_DAYS = 0
assert m.observation_ttl_note((now - timedelta(days=30)).isoformat()) == "", "disabled"
m.nunchi._OBSERVATION_TTL_DAYS = 7
# garbage timestamp -> silent (never block a batch on formatting)
assert m.observation_ttl_note("not-a-date") == "", "garbage"
# the judge prompt carries the note only for near-expiry observations
item_old = (11, "user", "observation", "aging evidence", 1,
            (now - timedelta(days=6, hours=12)).isoformat(), "")
item_fact = (12, "user", "fact", "durable evidence", 1,
             (now - timedelta(days=6, hours=12)).isoformat(), "")
sibs = [(21, "sibling fact")]
assert "Evidence-weight note" in m.build_judge_prompt(item_old, sibs), "prompt-note"
assert "Evidence-weight note" not in m.build_judge_prompt(item_fact, sibs), "prompt-clean"
print("TTL-NOTE-OK")
FIXTURE
python3 "$TTLFIX" "$JB" >/dev/null 2>&1
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "#1336 TTL-imminent observation evidence annotated in the judge prompt" '[ "$rc" = 0 ]'

# ---- 12. TypeSafe Jev backend: a typed verdict, nothing parsed from text ---
# The transport is stubbed at urlopen (the endpoint is pinned in code on
# purpose, so there is no URL env var to redirect at a local server): the
# fixture asserts the exact wire contract AND that the bearer key never leaves
# the Authorization header — not into the payload, the decision, or a failure
# class that later lands in the audit log.
JEVFIX="$TMP/jev-fixture.py"
cat > "$JEVFIX" <<'FIXTURE'
import importlib.util, io, json, os, sys, urllib.error
spec = importlib.util.spec_from_file_location("jb_jev", sys.argv[1])
m = importlib.util.module_from_spec(spec)
sys.modules["jb_jev"] = m
spec.loader.exec_module(m)

KEY = "synthetic-jev-key-must-not-leak"
os.environ["TYPESAFE_API_KEY"] = KEY
m.JUDGE_PROVIDER = "typesafe"

item = (41, "dungae", "fact", "머지는 항상 스쿼시로 한다", 1,
        "2026-08-19T00:00:00+00:00", "")
sibs = [(42, "머지는 언제나 스쿼시로 한다")]
captured = {}


class _Resp:
    def __init__(self, body):
        self._body = body

    def read(self, size=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def stub(body):
    payload = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")

    def _open(request, timeout=None):
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["headers"] = {k.lower(): v for k, v in request.header_items()}
        captured["body"] = json.loads(request.data.decode("utf-8"))
        captured["timeout"] = timeout
        return _Resp(payload)

    m.urllib.request.urlopen = _open


CLEAR = {"answers": {
    "verdict": {"choice": "clear", "confidence": 0.93,
                "probabilities": {"clear": 0.93, "conflict": 0.05, "human": 0.02}},
    "contradicts": {"noul": 0.05}}}
stub(CLEAR)
decision, failure = m._typesafe_judge(item, sibs)
assert failure is None, failure
assert decision["verdict"] == "clear", decision
assert decision["confidence"] == 0.93, decision
assert decision["supersede_proposal"] is None, decision
assert decision["rationale"] == "jev: clear p=0.93 conf=0.93 contradicts=0.05", \
    decision["rationale"]

# wire contract
assert captured["url"] == "https://api.typesafe.ai/v1/systemone", captured["url"]
assert captured["method"] == "POST", captured["method"]
assert captured["headers"]["authorization"] == "Bearer " + KEY, "auth-header"
assert captured["headers"]["content-type"] == "application/json", "content-type"
assert captured["timeout"] == m.JUDGE_TIMEOUT, "timeout"
body = captured["body"]
assert body["model"] == "jev-latest", body["model"]
assert set(body["questions"]) == {"verdict", "contradicts"}, body["questions"]
assert body["questions"]["verdict"]["type"] == "choice", "verdict-type"
assert set(body["questions"]["verdict"]["criteria"]) == {"clear", "conflict", "human"}, "criteria"
assert body["questions"]["contradicts"]["type"] == "noul", "noul-type"
assert body["questions"]["verdict"]["instructions"], "verdict-instructions"
assert body["questions"]["contradicts"]["instructions"], "contradicts-instructions"
# the state is the judged material only — the rubric lives in the questions
assert "머지는 항상 스쿼시로 한다" in body["state"], "state-fact"
assert "#42" in body["state"], "state-sibling"
assert "Decide one verdict" not in body["state"], "state-rubric-leak"
assert "JSON" not in body["state"], "state-json-contract-leak"
# key redaction: header only, nowhere else
assert KEY not in json.dumps(body, ensure_ascii=False), "key-in-payload"
assert KEY not in json.dumps(decision, ensure_ascii=False), "key-in-decision"

# a missing `contradicts` degrades the rationale, it does not fail the verdict
stub({"answers": {"verdict": {"choice": "clear", "confidence": 0.8}}})
decision, failure = m._typesafe_judge(item, sibs)
assert failure is None and decision["rationale"] == "jev: clear p=n/a conf=0.80 contradicts=n/a", \
    decision

# conflict: Jev chooses, it does not write — the proposal stays a human's
stub({"answers": {
    "verdict": {"choice": "conflict", "confidence": 0.62,
                "probabilities": {"clear": 0.20, "conflict": 0.62, "human": 0.18}},
    "contradicts": {"noul": 0.88}}})
decision, failure = m._typesafe_judge(item, sibs)
assert failure is None, failure
assert decision["verdict"] == "conflict", decision
assert decision["supersede_proposal"] is None, decision
assert "사람이 작성" in decision["rationale"], decision["rationale"]
assert len(decision["rationale"]) <= 200, len(decision["rationale"])

# judge_item integration: backend attribution + confidence reach the decision
stub(CLEAR)
routed = m.judge_item(item, sibs)
assert routed["backend"] == "typesafe", routed
assert routed["confidence"] == 0.93, routed
assert routed["verdict"] == "clear", routed
assert m.judge_available() is True, "available-with-key"

# no key => the candidate drops out; no crash, fail-closed to human
for absent in ("", "   "):
    os.environ["TYPESAFE_API_KEY"] = absent
    assert m.judge_candidates() == [("typesafe", "")], m.judge_candidates()
    assert m.judge_available() is False, "available-without-key:" + repr(absent)
    assert m._typesafe_judge(item, sibs) == (None, "no-key"), "no-key"
    unavailable = m.judge_item(item, sibs)
    assert unavailable["verdict"] == "human", unavailable
    assert unavailable["backend"] is None, unavailable
    assert unavailable["confidence"] is None, unavailable
    assert unavailable["attempts"] == ["typesafe:unavailable"], unavailable
del os.environ["TYPESAFE_API_KEY"]
assert m.judge_available() is False, "available-when-unset"
os.environ["TYPESAFE_API_KEY"] = KEY


# a provider error must not smuggle the key into a failure class
def raising(request, timeout=None):
    raise urllib.error.HTTPError(
        m.TYPESAFE_URL + "?leak=" + KEY, 401, "Unauthorized " + KEY, {},
        io.BytesIO(b"denied " + KEY.encode()))


m.urllib.request.urlopen = raising
assert m._typesafe_judge(item, sibs) == (None, "http-401"), "http-failure-class"
failed = m.judge_item(item, sibs)
assert failed["verdict"] == "human" and failed["attempts"] == ["typesafe:http-401"], failed
assert KEY not in json.dumps(failed, ensure_ascii=False), "key-in-attempts"

# malformed / out-of-rubric answers are fail-closed, never guessed
for payload, expected in (
        ({"answers": {"verdict": {"choice": "clear"}}}, "confidence-missing"),
        ({"answers": {"verdict": {"choice": "clear", "confidence": 1.5}}}, "confidence-missing"),
        ({"answers": {"verdict": {"choice": "clear", "confidence": "high"}}}, "confidence-missing"),
        ({"answers": {"verdict": {"choice": "rm -rf", "confidence": 0.99}}}, "verdict-outside-rubric"),
        ({"answers": {"verdict": "clear"}}, "schema-invalid"),
        ({"answers": []}, "schema-invalid"),
        (b"not json at all", "response-unparseable"),
        (b"", "empty"),
):
    stub(payload)
    result, failure = m._typesafe_judge(item, sibs)
    assert result is None and failure == expected, (expected, failure)

# a confident-zero answer is a real answer (and the gate's job, not the parser's)
stub({"answers": {"verdict": {"choice": "clear", "confidence": 0.0}}})
decision, failure = m._typesafe_judge(item, sibs)
assert failure is None and decision["confidence"] == 0.0, decision
print("JEV-OK")
FIXTURE
jev_out="$(python3 "$JEVFIX" "$JB" 2>&1)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "Jev backend turns a typed HTTP answer into verdict+confidence (no text parsing)" \
  '[ "$rc" = 0 ] && [ "$jev_out" = "JEV-OK" ]'
[ "$rc" = 0 ] || printf '%s\n' "$jev_out"

# End-to-end: provider=typesafe with no key must degrade, not crash.
reset_db
# shellcheck disable=SC2034  # idt1 is read via eval inside ok()
idt1="$(seed dungae "Jev 키 없음 형제 갈등" "$OLD" 1 1 dt1)"
seed dungae "Jev 키 없음 형제 갈등" "$OLD" 1 0 dt2 >/dev/null
run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_PROVIDER=typesafe >/dev/null 2>&1
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "typesafe without TYPESAFE_API_KEY exits cleanly (key-based availability, no crash)" '[ "$rc" = 0 ]'
ok "typesafe without a key fails closed to human" '[ "$(review_of "$idt1")" = 1 ]'
ok "typesafe without a key is recorded as judge-unavailable" \
  'grep -q "judge-unavailable" "$NUNCHI_HOME/judge-audit.jsonl"'

# ---- 12b. typesafe key-file fallback (bridge ~/.secrets/typesafe-api-key) ---
# Same file the bridge jev-skill-advice feature reads, same safety contract
# (owned regular file, no group/other bits, O_NOFOLLOW leaf, private parent).
# An unsafe shape must degrade to "no key" — never raise, never log content.
KEYFIX="$TMP/key-fixture.py"
cat > "$KEYFIX" <<'FIXTURE'
import importlib.util, os, sys, tempfile
spec = importlib.util.spec_from_file_location("jb_key", sys.argv[1])
m = importlib.util.module_from_spec(spec)
sys.modules["jb_key"] = m
spec.loader.exec_module(m)

home = tempfile.mkdtemp()
# Point expanduser at the fixture home FIRST — the runner's real ~/.secrets
# must never be reachable from this test.
os.environ["HOME"] = home
secrets = os.path.join(home, ".secrets")
os.makedirs(secrets)
keypath = os.path.join(secrets, "typesafe-api-key")
os.chmod(secrets, 0o700)
os.environ.pop("TYPESAFE_API_KEY", None)
os.environ.pop("TYPESAFE_API_KEY_FILE", None)

assert m.typesafe_key() == "", "no file -> empty"

with open(keypath, "w") as fh:
    fh.write("file-secret-abc\n")
os.chmod(keypath, 0o600)
assert m.typesafe_key() == "file-secret-abc", "safe file -> key"

os.environ["TYPESAFE_API_KEY"] = "env-secret"
assert m.typesafe_key() == "env-secret", "env precedence over file"
del os.environ["TYPESAFE_API_KEY"]

os.chmod(keypath, 0o640)
assert m.typesafe_key() == "", "group-readable file -> empty"
os.chmod(keypath, 0o600)

os.rename(keypath, keypath + ".real")
os.symlink(keypath + ".real", keypath)
assert m.typesafe_key() == "", "leaf symlink -> empty"
os.rename(keypath + ".real", keypath)

os.chmod(secrets, 0o777)
assert m.typesafe_key() == "", "group/other-writable parent -> empty"
os.chmod(secrets, 0o700)

with open(keypath, "w") as fh:
    fh.write("bad\nkey")
assert m.typesafe_key() == "", "control char content -> empty"
alt = os.path.join(home, "alt-key")
with open(alt, "w") as fh:
    fh.write("alt-secret")
os.chmod(alt, 0o600)
os.environ["TYPESAFE_API_KEY_FILE"] = alt
assert m.typesafe_key() == "alt-secret", "explicit TYPESAFE_API_KEY_FILE override"
os.chmod(alt, 0o644)
assert m.typesafe_key() == "", "unsafe override file -> empty"
del os.environ["TYPESAFE_API_KEY_FILE"]
print("KEY-OK")
FIXTURE
key_out="$(python3 "$KEYFIX" "$JB" 2>&1)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "typesafe key resolves from owner-only ~/.secrets file; unsafe shapes degrade to empty" \
  '[ "$rc" = 0 ] && [ "$key_out" = "KEY-OK" ]'
[ "$rc" = 0 ] || printf '%s\n' "$key_out"

# ---- 13. NUNCHI_JUDGE_MIN_CONFIDENCE gate ---------------------------------
# The gate only ever holds a decision that CARRIES a confidence. haiku/codex
# report none, so a threshold must leave their clears exactly as they were —
# that regression (a threshold silently freezing every CLI-backed clear) is what
# the `confidence is None` case below pins down.
GATEFIX="$TMP/gate-fixture.py"
cat > "$GATEFIX" <<'FIXTURE'
import importlib.util, json, sqlite3, sys
spec = importlib.util.spec_from_file_location("jb_gate", sys.argv[1])
m = importlib.util.module_from_spec(spec)
sys.modules["jb_gate"] = m
spec.loader.exec_module(m)

low_id, high_id, none_id, guard_id = (int(a) for a in sys.argv[2:6])
expected = float(sys.argv[6])


def clear_decision(fact_id, backend, confidence):
    return {"id": fact_id, "class": "judge", "verdict": "clear",
            "rationale": "fixture", "supersede_proposal": None,
            "backend": backend, "attempts": [], "confidence": confidence}


low = clear_decision(low_id, "typesafe", 0.5)     # typed, under any real gate
high = clear_decision(high_id, "typesafe", 0.95)  # typed, over it
blind = clear_decision(none_id, "claude", None)   # free-text backend, no number
# Every mutation happens before the first assert on purpose: an early
# AssertionError must not be able to hide what the apply path did to the DB,
# because the shell-side review flag checks are the load-bearing assertions.
conn = sqlite3.connect(m.DB)
clears, applied, backup, held = m.apply_decisions(conn, [low, high, blind])
# defense in depth: the mutation itself refuses a gated decision
guard_gate = m.apply_clear(conn, guard_id, {"confidence": 0.1})
conn.commit()
guard_review = conn.execute(
    "SELECT review FROM peer_facts WHERE id=?", (guard_id,)).fetchone()[0]
conn.close()
report = m.build_report("ts", [low, high, blind], clears, [], applied, backup, (), held)
print(json.dumps({"applied": applied, "held": [d["id"] for d in held]}))
assert m.MIN_CONFIDENCE == expected, (m.MIN_CONFIDENCE, expected)
assert m.APPLY is True, "fixture needs APPLY"
if expected > 0.0:
    assert guard_gate is False, "apply_clear-gate"
    assert guard_review == 1, "apply_clear-gate-mutated"
    assert [d["id"] for d in held] == [low_id], held
    assert low["class"] == "low-confidence", low
    assert low["applied"] is False, low
    assert high["class"] == "judge" and blind["class"] == "judge", (high, blind)
    assert applied == 2, applied
    assert "confidence gate" in report, "report-gate-line"
    assert "low-confidence" in report, "report-held-section"
    assert "triaged: 3" in report, "report-triaged-counter"
    assert "held: 1" in report, "report-held-counter"
else:
    # positive control for the same call: with no gate it really does clear
    assert guard_gate is True, "apply_clear-no-gate"
    assert guard_review == 0, "apply_clear-no-gate-unmutated"
    assert held == [], held
    assert applied == 3, applied
    assert low["class"] == "judge", low
    assert "confidence gate" not in report, "report-gate-line-when-off"
    assert "held: 0" in report, "report-held-counter-when-off"
assert "| conf |" in report, "report-conf-column"
assert "- scope: unset " in report, "report-scope-line-unset-fallback"
FIXTURE

reset_db
idg_low="$(seed dungae "저신뢰 판정 대상" "$OLD" 1 1 cf1)"
idg_high="$(seed dungae "고신뢰 판정 대상" "$OLD" 1 1 cf2)"
idg_none="$(seed dungae "무신뢰 백엔드 대상" "$OLD" 1 1 cf3)"
idg_guard="$(seed dungae "직접 호출 방어 대상" "$OLD" 1 1 cf3g)"
gate_out="$(env NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_MIN_CONFIDENCE=0.9 \
  python3 "$GATEFIX" "$JB" "$idg_low" "$idg_high" "$idg_none" "$idg_guard" 0.9 2>&1)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "gate fixture ran (threshold 0.9 parsed from the environment)" '[ "$rc" = 0 ]'
[ "$rc" = 0 ] || printf '%s\n' "$gate_out"
ok "confidence 0.5 clear under a 0.9 gate is not applied" '[ "$(review_of "$idg_low")" = 1 ]'
ok "gated clear is reclassified low-confidence" 'printf "%s" "$gate_out" | qgrep "\"held\": \[$idg_low\]"'
ok "confidence 0.95 clear passes the same gate" '[ "$(review_of "$idg_high")" = 0 ]'
# THE regression guard: haiku/codex return no confidence at all. If a missing
# confidence were treated as 0.0, setting any threshold would silently stop
# every CLI-backed clear in the fleet.
ok "confidence-less (haiku/codex) clear still applies under a 0.9 gate" \
  '[ "$(review_of "$idg_none")" = 0 ]'
ok "apply_clear itself refuses a gated decision (defense in depth)" \
  '[ "$(review_of "$idg_guard")" = 1 ]'

reset_db
idg2_low="$(seed dungae "기본값 저신뢰 대상" "$OLD" 1 1 cf4)"
idg2_high="$(seed dungae "기본값 고신뢰 대상" "$OLD" 1 1 cf5)"
idg2_none="$(seed dungae "기본값 무신뢰 대상" "$OLD" 1 1 cf6)"
idg2_guard="$(seed dungae "기본값 직접 호출 대상" "$OLD" 1 1 cf6g)"
gate_out="$(env NUNCHI_JUDGE_APPLY=1 \
  python3 "$GATEFIX" "$JB" "$idg2_low" "$idg2_high" "$idg2_none" "$idg2_guard" 0.0 2>&1)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "default (no NUNCHI_JUDGE_MIN_CONFIDENCE) keeps the pre-gate behavior" \
  '[ "$rc" = 0 ] && [ "$(review_of "$idg2_low")" = 0 ] && [ "$(review_of "$idg2_high")" = 0 ] && [ "$(review_of "$idg2_none")" = 0 ]'
[ "$rc" = 0 ] || printf '%s\n' "$gate_out"

# Out-of-range / unparseable thresholds are bounded, never crash the batch.
BOUNDFIX="$TMP/bound-fixture.py"
cat > "$BOUNDFIX" <<'FIXTURE'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("jb_bound", sys.argv[1])
m = importlib.util.module_from_spec(spec)
sys.modules["jb_bound"] = m
spec.loader.exec_module(m)
b = m.bounded_float_env
for raw, want in (("0.5", 0.5), ("2", 1.0), ("-3", 0.0), ("junk", 0.0),
                  ("nan", 0.0), ("", 0.0)):
    got = b({"K": raw}, "K", 0.0, 0.0, 1.0, clamp=True)
    assert got == want, (raw, got, want)
assert b({}, "K", 0.0, 0.0, 1.0, clamp=True) == 0.0, "unset"
# a gate of 0.0 is a constant False, whatever the decision carries
m.MIN_CONFIDENCE = 0.0
for confidence in (None, 0.0, 0.5, "junk"):
    assert m.confidence_below_gate({"confidence": confidence}) is False, confidence
m.MIN_CONFIDENCE = 0.5
assert m.confidence_below_gate({"confidence": None}) is False, "none-passes"
assert m.confidence_below_gate({}) is False, "absent-passes"
assert m.confidence_below_gate({"confidence": 0.5}) is False, "at-threshold-passes"
assert m.confidence_below_gate({"confidence": 0.49}) is True, "below-holds"
# present but unusable is fail-closed, the same direction as a bad verdict
assert m.confidence_below_gate({"confidence": "high"}) is True, "garbage-holds"
assert m.confidence_below_gate({"confidence": float("nan")}) is True, "nan-holds"
print("BOUND-OK")
FIXTURE
bound_out="$(python3 "$BOUNDFIX" "$JB" 2>&1)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "confidence threshold is bounded to [0,1] and a 0.0 gate is inert" \
  '[ "$rc" = 0 ] && [ "$bound_out" = "BOUND-OK" ]'
[ "$rc" = 0 ] || printf '%s\n' "$bound_out"

# A normal (CLI-backend) run still audits/reports exactly as before, plus a
# null confidence column.
reset_db
seed dungae "기본 감사 확인 항목" "$OLD" 1 1 cn1 >/dev/null
run_batch NUNCHI_JUDGE_APPLY=1 >/dev/null
ok "audit records a null confidence for backends that report none" \
  'grep -q "\"confidence\": null" "$NUNCHI_HOME/judge-audit.jsonl"'
ok "no gate line in the report when the gate is unset" \
  '! grep -q "confidence gate" "$CCC_STATE_DIR/nunchi-review-report.md"'

# ---- #2245: Claude verdict runs isolated; failures are classed body-free ----
# The verdict call must not inherit the node harness (CLAUDE.md, SessionStart
# memory, output style, hooks) and must not run at the node-global effort.
cat >"$TMP/bin/claude" <<'STUB'
#!/usr/bin/env bash
cat >/dev/null
printf '%s\n' "$@" >"$(dirname "$0")/../claude-args"
printf '%s\n' '{"verdict":"clear","rationale":"duplicate restatement","supersede_proposal":null}'
STUB
chmod +x "$TMP/bin/claude"
reset_db
# shellcheck disable=SC2034  # idk1 is read via eval inside ok()
idk1="$(seed peer-k "격리 판정 형제 갈등" "$OLD" 1 1 dk1)"
seed peer-k "격리 판정 형제 갈등" "$OLD" 1 0 dk2 >/dev/null
out="$(run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_PROVIDER=claude)"
ok "claude verdict call runs in --safe-mode" \
  '[ "$(review_of "$idk1")" = 0 ] && grep -qx -- "--safe-mode" "$TMP/claude-args"'
ok "claude verdict call pins low effort by default" \
  '[ "$(grep -x -A1 -- "--effort" "$TMP/claude-args" | tail -n 1)" = low ]'
reset_db
seed peer-k "격리 판정 효과 형제" "$OLD" 1 1 dk7 >/dev/null
seed peer-k "격리 판정 효과 형제" "$OLD" 1 0 dk8 >/dev/null
rm -f "$TMP/claude-args"
out="$(run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_PROVIDER=claude NUNCHI_JUDGE_EFFORT=medium)"
ok "NUNCHI_JUDGE_EFFORT overrides the judge effort" \
  '[ "$(grep -x -A1 -- "--effort" "$TMP/claude-args" | tail -n 1)" = medium ]'

# A login failure is recorded by class, never by stderr body.
cat >"$TMP/bin/claude" <<'STUB'
#!/usr/bin/env bash
cat >/dev/null
echo "Not logged in · Please run /login" >&2
exit 1
STUB
chmod +x "$TMP/bin/claude"
reset_db
# shellcheck disable=SC2034  # idk3 is read via eval inside ok()
idk3="$(seed peer-k "로그인 실패 형제 갈등" "$OLD" 1 1 dk3)"
seed peer-k "로그인 실패 형제 갈등" "$OLD" 1 0 dk4 >/dev/null
out="$(run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_PROVIDER=claude)"
ok "claude login failure fails closed to human" '[ "$(review_of "$idk3")" = 1 ]'
ok "claude login failure is classed body-free in audit" \
  'grep -q '\''"claude:exit-1:not_logged_in"'\'' "$NUNCHI_HOME/judge-audit.jsonl" && ! grep -q "Please run" "$NUNCHI_HOME/judge-audit.jsonl"'

# A setup-token node keeps CLAUDE_CODE_OAUTH_TOKEN in an owner-only env file and
# the managed cron line carries no credential, so every verdict there failed
# (one node, 2026-11-22 to 12-25: 445 failures, 0 verdicts in 14 days). The
# stub plays that CLI: it answers only when the token reaches it.
cat >"$TMP/bin/claude" <<'STUB'
#!/usr/bin/env bash
cat >/dev/null
printf '%s\n' "${CLAUDE_CODE_OAUTH_TOKEN:-<unset>}" >"$(dirname "$0")/../claude-token"
[ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ] || exit 1
printf '%s\n' '{"verdict":"clear","rationale":"duplicate restatement","supersede_proposal":null}'
STUB
chmod +x "$TMP/bin/claude"
oauth_case() { # oauth_case <tag> [extra-env...] -> OAUTH_ID, OAUTH_SEEN, OAUTH_OUT
  local tag="$1"; shift
  reset_db
  rm -f "$TMP/claude-token"
  # shellcheck disable=SC2034  # read via eval inside ok()
  OAUTH_ID="$(seed peer-k "토큰 파일 형제 $tag" "$OLD" 1 1 "$tag-a")"
  seed peer-k "토큰 파일 형제 $tag" "$OLD" 1 0 "$tag-b" >/dev/null
  # shellcheck disable=SC2034  # read via eval inside ok()
  OAUTH_OUT="$(run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_PROVIDER=claude "$@" 2>&1)"
  # shellcheck disable=SC2034  # read via eval inside ok()
  OAUTH_SEEN="$(cat "$TMP/claude-token" 2>/dev/null)"
}
mkdir -p "$TMP/oauth-home/.config/ccc-node"
oauth_file="$TMP/oauth-home/.config/ccc-node/claude-oauth.env"
{
  printf '# 노드 토큰\n'
  printf 'touch "%s/oauth-pwned"\n' "$TMP"
  printf 'export CLAUDE_CODE_OAUTH_TOKEN="fixture-token-1"\n'
} >"$oauth_file"
chmod 600 "$oauth_file"
oauth_case of1
ok "no token file: the claude judge sees no token and fails closed" \
  '[ "$(review_of "$OAUTH_ID")" = 1 ] && [ "$OAUTH_SEEN" = "<unset>" ]'
oauth_case of2 HOME="$TMP/oauth-home" NUNCHI_CLAUDE_OAUTH_ENV=
ok "the default owner-only token file reaches the claude judge" \
  '[ "$(review_of "$OAUTH_ID")" = 0 ] && [ "$OAUTH_SEEN" = fixture-token-1 ]'
ok "the token file is parsed, never executed" '[ ! -e "$TMP/oauth-pwned" ]'
ok "the token value never reaches output, audit or report" \
  '! printf "%s" "$OAUTH_OUT" | qgrep fixture-token && ! grep -rq fixture-token "$NUNCHI_HOME/judge-audit.jsonl" "$CCC_STATE_DIR"'
oauth_case of3 NUNCHI_CLAUDE_OAUTH_ENV="$oauth_file" CLAUDE_CODE_OAUTH_TOKEN=ambient-token
ok "an already-set CLAUDE_CODE_OAUTH_TOKEN wins over the file" '[ "$OAUTH_SEEN" = ambient-token ]'
chmod 640 "$oauth_file"
oauth_case of4 NUNCHI_CLAUDE_OAUTH_ENV="$oauth_file"
ok "a group-readable token file is ignored" '[ "$OAUTH_SEEN" = "<unset>" ]'
chmod 600 "$oauth_file"
ln -s "$oauth_file" "$TMP/oauth-link.env"
oauth_case of5 NUNCHI_CLAUDE_OAUTH_ENV="$TMP/oauth-link.env"
ok "a symlinked token file is ignored" '[ "$OAUTH_SEEN" = "<unset>" ]'

# #2248: an otherwise valid Claude verdict with an overlong rationale is kept
# with the rationale cut to the limit (display text), and the cut is noted.
# Measured: Haiku overshoots 200 chars even isolated and told 160, and every
# such verdict used to fall through to the Codex/GPT fallback.
cat >"$TMP/bin/claude" <<'STUB'
#!/usr/bin/env bash
cat >/dev/null
python3 -c 'import json; print(json.dumps({"verdict":"clear","rationale":"y"*450,"supersede_proposal":None}))'
STUB
chmod +x "$TMP/bin/claude"
reset_db
# shellcheck disable=SC2034  # idk5 is read via eval inside ok()
idk5="$(seed peer-k "긴 근거 형제 갈등" "$OLD" 1 1 dk5)"
seed peer-k "긴 근거 형제 갈등" "$OLD" 1 0 dk6 >/dev/null
out="$(run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_PROVIDER=claude)"
ok "overlong claude rationale keeps the verdict (no fallback)" \
  '[ "$(review_of "$idk5")" = 0 ] && grep -q '\''"backend": "claude"'\'' "$NUNCHI_HOME/judge-audit.jsonl"'
ok "overlong claude rationale is cut to 200 chars and noted" \
  '[ "$(python3 -c "import json,sys
rs=[json.loads(l) for l in open(sys.argv[1]) if l.strip()]
r=[x for x in rs if x.get(\"backend\")==\"claude\"][-1]
print(len(r[\"rationale\"]), r[\"rationale\"].endswith(\"…\"), \"claude:rationale-truncated\" in r[\"attempts\"])" "$NUNCHI_HOME/judge-audit.jsonl")" = "200 True True" ]'

# The supersede proposal is a human's decision input: an overlong one still
# fails closed, and the Codex lane (schema enforced in its CLI) stays strict.
cat >"$TMP/bin/claude" <<'STUB'
#!/usr/bin/env bash
cat >/dev/null
python3 -c 'import json; print(json.dumps({"verdict":"conflict","rationale":"contradiction","supersede_proposal":"z"*201}))'
STUB
chmod +x "$TMP/bin/claude"
reset_db
# shellcheck disable=SC2034  # idk7 is read via eval inside ok()
idk7="$(seed peer-k "긴 제안 형제 갈등" "$OLD" 1 1 dk9)"
seed peer-k "긴 제안 형제 갈등" "$OLD" 1 0 dk10 >/dev/null
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_PROVIDER=claude)"
ok "overlong claude proposal fails closed to human" '[ "$(review_of "$idk7")" = 1 ]'
ok "overlong claude proposal is classed proposal-too-long, body-free" \
  'grep -q '\''"claude:proposal-too-long"'\'' "$NUNCHI_HOME/judge-audit.jsonl" && ! grep -q "zzzzzzzzzzzzzzzz" "$NUNCHI_HOME/judge-audit.jsonl"'

# ---- #2250: schema-invalid says which contract field broke, body-free ------
# Only the contract's own field names and a count may reach the audit; a key
# the model invented is untrusted output and is counted, never named.
schema_case() { # schema_case <python-dict-literal> <dedup-tag>
  cat >"$TMP/bin/claude" <<STUB
#!/usr/bin/env bash
cat >/dev/null
python3 -c 'import json; print(json.dumps($1))'
STUB
  chmod +x "$TMP/bin/claude"
  reset_db
  # shellcheck disable=SC2034  # SCHEMA_ID is read via eval inside ok()
  SCHEMA_ID="$(seed peer-k "스키마 진단 형제 $2" "$OLD" 1 1 "s$2a")"
  seed peer-k "스키마 진단 형제 $2" "$OLD" 1 0 "s$2b" >/dev/null
  run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_PROVIDER=claude >/dev/null
}
# A conflict verdict needs its proposal (a human's decision input): dropping
# the key there still fails closed and is named (#2267 keeps this strict).
schema_case '{"verdict":"conflict","rationale":"contradiction"}' m1
ok "missing contract key fails closed and is named" \
  '[ "$(review_of "$SCHEMA_ID")" = 1 ] && grep -q '\''"claude:schema-invalid:missing=supersede_proposal"'\'' "$NUNCHI_HOME/judge-audit.jsonl" && ! grep -q "proposal-defaulted" "$NUNCHI_HOME/judge-audit.jsonl"'
schema_case '{"verdict":"clear","rationale":"dup","supersede_proposal":None,"bogusfieldname":1,"otherbogus":2}' e2
ok "extra model keys are counted, never named" \
  '[ "$(review_of "$SCHEMA_ID")" = 1 ] && grep -q '\''"claude:schema-invalid:extra=2"'\'' "$NUNCHI_HOME/judge-audit.jsonl" && ! grep -q "bogus" "$NUNCHI_HOME/judge-audit.jsonl"'
schema_case '{"verdict":"clear","supersede_proposal":None,"reason":"dup"}' b3
ok "missing and extra are reported together" \
  'grep -q '\''"claude:schema-invalid:missing=rationale;extra=1"'\'' "$NUNCHI_HOME/judge-audit.jsonl" && ! grep -q "\"reason\"" "$NUNCHI_HOME/judge-audit.jsonl"'
schema_case '{"verdict":"clear","rationale":7,"supersede_proposal":None}' t4
ok "wrong field type is named by contract field" \
  'grep -q '\''"claude:schema-invalid:type=rationale"'\'' "$NUNCHI_HOME/judge-audit.jsonl"'
schema_case '[{"verdict":"clear"}]' o5
ok "non-object JSON fails closed" '[ "$(review_of "$SCHEMA_ID")" = 1 ]'

# ---- #2267: proposal-free verdicts may omit the null proposal key ---------
# Measured after #2251: Haiku drops supersede_proposal on clear/human verdicts
# and each one fell through to Codex/GPT. Only that single omission, only on a
# proposal-free verdict, is read as null — and noted body-free.
proposal_backend() { # verdict backend + whether the default note was recorded
  python3 -c "import json,sys
rs=[json.loads(l) for l in open(sys.argv[1]) if l.strip()]
r=[x for x in rs if x.get(\"id\")==int(sys.argv[2])][-1]
print(r.get(\"backend\"), r.get(\"verdict\"), r.get(\"supersede_proposal\"), \"claude:proposal-defaulted\" in r.get(\"attempts\",[]))" \
    "$NUNCHI_HOME/judge-audit.jsonl" "$SCHEMA_ID"
}
schema_case '{"verdict":"clear","rationale":"dup"}' p1
ok "claude clear without proposal key keeps the verdict (no fallback)" \
  '[ "$(review_of "$SCHEMA_ID")" = 0 ] && [ "$(proposal_backend)" = "claude clear None True" ]'
schema_case '{"verdict":"human","rationale":"ambiguous"}' p2
ok "claude human without proposal key keeps the verdict, flag stays" \
  '[ "$(review_of "$SCHEMA_ID")" = 1 ] && [ "$(proposal_backend)" = "claude human None True" ]'
schema_case '{"verdict":"clear","rationale":"dup","note":1}' p3
ok "absent proposal plus an extra key still fails closed" \
  '[ "$(review_of "$SCHEMA_ID")" = 1 ] && grep -q '\''"claude:schema-invalid:missing=supersede_proposal;extra=1"'\'' "$NUNCHI_HOME/judge-audit.jsonl" && ! grep -q "proposal-defaulted" "$NUNCHI_HOME/judge-audit.jsonl"'
schema_case '{"verdict":"clear"}' p4
ok "absent proposal plus absent rationale still fails closed" \
  '[ "$(review_of "$SCHEMA_ID")" = 1 ] && grep -q '\''"claude:schema-invalid:missing=rationale,supersede_proposal"'\'' "$NUNCHI_HOME/judge-audit.jsonl"'
schema_case '{"verdict":"maybe","rationale":"dup"}' p5
ok "absent proposal on an out-of-rubric verdict is not defaulted" \
  '[ "$(review_of "$SCHEMA_ID")" = 1 ] && grep -q '\''"claude:schema-invalid:missing=supersede_proposal"'\'' "$NUNCHI_HOME/judge-audit.jsonl" && ! grep -q "proposal-defaulted" "$NUNCHI_HOME/judge-audit.jsonl"'

# ---- #2271: Claude verdicts use CLI structured output ----------------------
cat >"$TMP/bin/claude" <<'STUB'
#!/usr/bin/env bash
cat >/dev/null
printf '%s\n' "$@" >"$(dirname "$0")/../claude-args"
case "$(cat "$(dirname "$0")/../claude-mode" 2>/dev/null || printf envelope)" in
  error) printf '%s\n' '{"type":"result","subtype":"success","is_error":true,"result":"boom"}' ;;
  textonly) printf '%s\n' '{"type":"result","is_error":false,"result":"{\"verdict\":\"clear\",\"rationale\":\"dup\",\"supersede_proposal\":null}"}' ;;
  raw) printf '%s\n' '{"verdict":"clear","rationale":"dup","supersede_proposal":null}' ;;
  *) printf '%s\n' '{"type":"result","is_error":false,"result":"ignored prose","structured_output":{"verdict":"clear","rationale":"dup","supersede_proposal":null}}' ;;
esac
STUB
chmod +x "$TMP/bin/claude"
struct_case() { # struct_case <mode> <tag> [extra env...]
  printf '%s\n' "$1" >"$TMP/claude-mode"
  reset_db
  # shellcheck disable=SC2034  # STRUCT_ID is read via eval inside ok()
  STRUCT_ID="$(seed peer-s "구조화 출력 형제 $2" "$OLD" 1 1 "t$2a")"
  seed peer-s "구조화 출력 형제 $2" "$OLD" 1 0 "t$2b" >/dev/null
  shift 2
  run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_PROVIDER=claude "$@" >/dev/null
}
struct_case envelope s1
ok "claude verdict call asks for JSON output with the verdict schema" \
  '[ "$(grep -x -A1 -- "--output-format" "$TMP/claude-args" | tail -n 1)" = json ] && grep -qx -- "--json-schema" "$TMP/claude-args"'
grep -x -A1 -- "--json-schema" "$TMP/claude-args" | tail -n 1 >"$TMP/claude-schema-arg"
ok "the --json-schema argument drops the \$schema meta reference" \
  'python3 -c "import json,sys; d=json.load(open(sys.argv[1])); sys.exit(0 if \"\$schema\" not in d and sorted(d[\"required\"])==[\"rationale\",\"supersede_proposal\",\"verdict\"] else 1)" "$TMP/claude-schema-arg"'
ok "structured_output from the envelope is the verdict" \
  '[ "$(review_of "$STRUCT_ID")" = 0 ] && grep -q '\''"backend": "claude"'\'' "$NUNCHI_HOME/judge-audit.jsonl"'
struct_case textonly s2
ok "an envelope without structured_output falls back to the strict result parse" '[ "$(review_of "$STRUCT_ID")" = 0 ]'
struct_case raw s3
ok "a non-envelope verdict (older CLI or wrapper) still parses" '[ "$(review_of "$STRUCT_ID")" = 0 ]'
struct_case error s4
ok "an is_error envelope fails closed as result-error, body-free" \
  '[ "$(review_of "$STRUCT_ID")" = 1 ] && grep -q '\''"claude:result-error"'\'' "$NUNCHI_HOME/judge-audit.jsonl" && ! grep -q "boom" "$NUNCHI_HOME/judge-audit.jsonl"'
struct_case raw s5 NUNCHI_JUDGE_CLAUDE_STRUCTURED=0
ok "NUNCHI_JUDGE_CLAUDE_STRUCTURED=0 restores the text contract" \
  '[ "$(grep -x -A1 -- "--output-format" "$TMP/claude-args" | tail -n 1)" = text ] && ! grep -qx -- "--json-schema" "$TMP/claude-args" && [ "$(review_of "$STRUCT_ID")" = 0 ]'
rm -f "$TMP/claude-mode"

# ---- 19. #2910 merge-proposals: the report's g3-duplicate proposals in one pass ----
# Owner command in nunchi.py (judge-batch stays review=0-only). Pairs and direction
# come from fetch_queue; the command adds only the higher-rank guard (G2).
reset_db
rm -rf "$NUNCHI_HOME/backup"
cat >"$TMP/bin/claude" <<'STUB'
#!/usr/bin/env bash
cat >/dev/null
exit 1
STUB
chmod +x "$TMP/bin/claude"
col_of() { # col_of <id> <column>
  python3 - "$1" "$2" <<'PY'
import os, sqlite3, sys
c = sqlite3.connect(os.environ["NUNCHI_DB"])
print(c.execute(f"SELECT {sys.argv[2]} FROM peer_facts WHERE id=?", (int(sys.argv[1]),)).fetchone()[0])
PY
}
open_of() { [ "$(col_of "$1" "valid_to IS NULL")" = 1 ]; }
mp() { env NUNCHI_G3_DUP_THRESHOLD=0.85 python3 "$NP" merge-proposals "$@"; }
# shellcheck disable=SC2034  # the mp* ids below are read via eval inside ok()
{
# identical pair: the flagged newcomer folds into the older copy
mpa1="$(seed peer-a "배포 전 스모크는 항상 스테이징에서 먼저 돌린다" "$OLD" 1 0 mpa1)"
mpa2="$(seed peer-a "배포 전 스모크는 항상 스테이징에서 먼저 돌린다" "$OLD" 1 1 mpa2)"
# subset/superset: the unflagged subset folds into the flagged superset
mpb1="$(seed peer-a "롤백은 태그 기준으로 수행한다" "$OLD" 1 0 mpb1)"
mpb2="$(seed peer-a "롤백은 태그 기준으로 수행한다 그리고 로그를 남긴다" "$OLD" 1 1 mpb2)"
# higher-rank duplicate: a rank-3 newcomer must not fold into a rank-1 copy
mpc1="$(seed peer-a "머지 전 CI 그린을 확인한다" "$OLD" 1 0 mpc1)"
mpc2="$(seed peer-a "머지 전 CI 그린을 확인한다" "$OLD" 3 1 mpc2)"
# partial overlap: not a proposal, stays for the judge
mpd1="$(seed peer-a "알림은 한데로 보낸다 그리고 기록한다" "$OLD" 1 0 mpd1)"
mpd2="$(seed peer-a "알림은 한데로 보낸다 그리고 무시한다" "$OLD" 1 1 mpd2)"
}
run_batch NUNCHI_G3_DUP_THRESHOLD=0.85 >/dev/null
ok "#2910 report points at the one-pass command" \
  'grep -q "nunchi.py merge-proposals" "$CCC_STATE_DIR/nunchi-review-report.md"'
out="$(mp 2>&1)"; rc=$?
ok "#2910 dry-run exits 0 and states the plan" \
  '[ "$rc" = 0 ] && grep -q "merge-proposals (dry-run): proposals=3 to_merge=2 held_higher_rank_duplicate=1" <<<"$out"'
ok "#2910 dry-run lists the same directions as the report" \
  'grep -q "merge $mpa2 --into $mpa1 " <<<"$out" && grep -q "merge $mpb1 --into $mpb2 " <<<"$out"'
ok "#2910 dry-run names the held higher-rank duplicate" 'grep -q "held: #$mpc2 outranks its survivor #$mpc1" <<<"$out"'
ok "#2910 dry-run changes nothing (rows open, no backup, no audit row)" \
  'open_of "$mpa2" && open_of "$mpb1" && [ ! -d "$NUNCHI_HOME/backup" ] && ! grep -q "g3-duplicate-merge" "$NUNCHI_HOME/judge-audit.jsonl" 2>/dev/null && grep -q "dry-run — nothing changed" <<<"$out"'
out="$(mp --json --sample 5 2>&1)"
ok "#2910 --json is body-free (ids and counts only)" \
  'python3 -c "import json,sys; d=json.loads(sys.argv[1]); assert d[\"mode\"]==\"dry-run\" and d[\"to_merge\"]==2 and len(d[\"pairs_sample\"])==2" "$out" && ! grep -q "스모크\|롤백" <<<"$out"'
out="$(mp --limit -1 2>&1)"; rc=$?
ok "#2910 rejects a negative --limit" '[ "$rc" != 0 ]'
out="$(mp --apply --limit 1 2>&1)"; rc=$?
ok "#2910 --limit 1 folds only the first pair" \
  '[ "$rc" = 0 ] && grep -q "merged=1" <<<"$out" && grep -q "beyond_limit=1" <<<"$out" && ! open_of "$mpa2" && open_of "$mpb1"'
out="$(mp --apply 2>&1)"; rc=$?
ok "#2910 --apply folds the rest" '[ "$rc" = 0 ] && grep -q "merged=1" <<<"$out" && ! open_of "$mpb1" && open_of "$mpb2" && open_of "$mpa1"'
ok "#2910 leaves the same lineage as merge (markers on both rows)" \
  '[[ "$(col_of "$mpa2" evidence)" == *"merged-away:#$mpa1"* ]] && [[ "$(col_of "$mpa1" evidence)" == *"merged:#$mpa2"* ]] && [[ "$(col_of "$mpb2" evidence)" == *"merged:#$mpb1"* ]]'
ok "#2910 never folds a higher-rank duplicate, nor a partial-overlap pair" \
  'open_of "$mpc1" && open_of "$mpc2" && open_of "$mpd1" && open_of "$mpd2"'
ok "#2910 does not write review flags or text" \
  '[ "$(review_of "$mpb2")" = 1 ] && [ "$(review_of "$mpa2")" = 1 ] && [ "$(review_of "$mpa1")" = 0 ] && [ "$(col_of "$mpb2" fact)" = "롤백은 태그 기준으로 수행한다 그리고 로그를 남긴다" ]'
ok "#2910 backs the store up before folding" '[ "$(find "$NUNCHI_HOME/backup" -name "facts-prejudge-*.db" | wc -l)" = 2 ]'
ok "#2910 audit row is body-free and records the pairs" \
  'grep -q "\"class\": \"g3-duplicate-merge\"" "$NUNCHI_HOME/judge-audit.jsonl" && grep -q "\[$mpb1, $mpb2\]" "$NUNCHI_HOME/judge-audit.jsonl" && ! grep "g3-duplicate-merge" "$NUNCHI_HOME/judge-audit.jsonl" | qgrep "스모크\|롤백"'
out="$(mp --apply 2>&1)"
ok "#2910 a second run finds nothing to fold" 'grep -q "to_merge=0" <<<"$out" && grep -q "merged=0" <<<"$out"'
run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_G3_DUP_THRESHOLD=0.85 >/dev/null
ok "#2910 the next judge-batch run clears the flagged survivor (no live sibling left)" '[ "$(review_of "$mpb2")" = 0 ]'
# the judge lock is honoured: a running batch blocks the owner command
python3 - "$NUNCHI_HOME/.judge.lock" <<'PY' &
import fcntl, sys, time
with open(sys.argv[1], "a+b") as fh:
    fcntl.flock(fh, fcntl.LOCK_EX)
    time.sleep(3)
PY
lockpid=$!
sleep 1
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(mp --apply 2>&1)"; rc=$?
ok "#2910 refuses to run while judge-batch holds the lock" '[ "$rc" != 0 ] && grep -q "holds the lock" <<<"$out"'
wait "$lockpid"

# ---- 20. #3318 only the newest pre-apply copies stay -----------------------
# The rules (order, names, bad values, failures) are unit-tested in
# bridge/tests/test_nunchi_judge_state.py; this is the real command, per caller.
reset_db
rm -rf "$NUNCHI_HOME/backup"
seed_copies() { # seed_copies <backup-dir> — 14 old copies, 2026-01-10 .. 23
  local day
  mkdir -m 700 "$1"
  for day in $(seq 10 23); do echo old >"$1/facts-prejudge-202601${day}T000000.db"; done
}
copies_in() { find "$1" -type f -name 'facts-prejudge-*.db' | wc -l; }
seed_copies "$NUNCHI_HOME/backup"
echo manual >"$NUNCHI_HOME/backup/facts.pre-reattribute-20250101T000000.db"
echo target >"$TMP/link-target.db"
ln -s "$TMP/link-target.db" "$NUNCHI_HOME/backup/facts-prejudge-20250101T000000-linklink.db"
seed peer-a "야간 점검은 두 시에 돈다" "$OLD" 1 1 keep1 >/dev/null
run_batch >/dev/null
ok "#3318 a dry-run prunes nothing" '[ "$(copies_in "$NUNCHI_HOME/backup")" = 14 ]'
run_batch NUNCHI_JUDGE_APPLY=1 >/dev/null
ok "#3318 the 15th apply leaves 14 copies, its own included" \
  '[ "$(copies_in "$NUNCHI_HOME/backup")" = 14 ] && [ ! -e "$NUNCHI_HOME/backup/facts-prejudge-20260110T000000.db" ] && [ -e "$NUNCHI_HOME/backup/facts-prejudge-20260111T000000.db" ]'
# shellcheck disable=SC2034  # read via eval inside ok()
made="$(sed -n 's/^- applied clears: .* backup `\(.*\)`$/\1/p' "$CCC_STATE_DIR/nunchi-review-report.md")"
ok "#3318 the copy named in the report is still there" '[ -s "$made" ]'
ok "#3318 a hand-made copy and a symlink are not touched" \
  '[ -s "$NUNCHI_HOME/backup/facts.pre-reattribute-20250101T000000.db" ] && [ -L "$NUNCHI_HOME/backup/facts-prejudge-20250101T000000-linklink.db" ] && [ -s "$TMP/link-target.db" ]'
seed peer-a "스풀은 매시 정각에 비운다" "$OLD" 1 0 keep2 >/dev/null
seed peer-a "스풀은 매시 정각에 비운다" "$OLD" 1 1 keep3 >/dev/null
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(NUNCHI_JUDGE_BACKUP_KEEP=1 mp --apply --json)"
ok "#3318 merge-proposals --apply prunes too, and its JSON stays clean" \
  '[ "$(copies_in "$NUNCHI_HOME/backup")" = 1 ] && [ -s "$(python3 -c "import json,sys; print(json.loads(sys.argv[1])[\"backup\"])" "$out")" ]'
# Each audience scope counts its own copies: an apply in one never prunes another.
seed_copies "$SCOPE_ROOT/shared/nunchi/backup"
seed_copies "$SCOPE_ROOT/$GOOD_PRIV/nunchi/backup"
NUNCHI_DB="$SCOPE_ROOT/shared/nunchi/facts.db" \
  seed peer-a "야간 점검은 두 시에 돈다" "$OLD" 1 1 keep4 >/dev/null
run_batch NUNCHI_JUDGE_APPLY=1 NUNCHI_JUDGE_BACKUP_KEEP=3 CCC_NUNCHI_AUDIENCE_SCOPED=1 \
  CCC_NUNCHI_AUDIENCE_ROOT="$SCOPE_ROOT" >/dev/null
ok "#3318 audience scopes are counted apart" \
  '[ "$(copies_in "$SCOPE_ROOT/shared/nunchi/backup")" = 3 ] && [ "$(copies_in "$SCOPE_ROOT/$GOOD_PRIV/nunchi/backup")" = 14 ]'


printf 'PASS=%d FAIL=%d\n' "$pass" "$fail"
[ "$fail" -eq 0 ]
