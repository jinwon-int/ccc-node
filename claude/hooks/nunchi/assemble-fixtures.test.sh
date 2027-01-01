#!/usr/bin/env bash
# Assemble ranking fixtures (#1264 P2-7 follow-up) — the contract ground that
# any future ranking-policy change (weights, thresholds, ordering) must win
# against ("랭킹 변경은 fixture 승부 후 반영"). Each fixture pins ONE clause of
# the P2-7 ranking contract on a per-scenario isolated database, so ordering
# assertions are exact and independent of nunchi.test.sh's shared state:
#
#   1. header warnings always present (backend/review/G5 surface)
#   2. constraints always, never dropped for budget (G4), before facts
#   3. hint FTS matches (bm25 via the P2-6-widened search) above recency
#   4. recency (id DESC) fills the tail; hint matches never duplicated
#   5. byte budget bounds the fact block best-effort (skip-then-fill, never
#      head-truncation); first fact always survives; total ≤ budget
#   6. observation excluded; ⟳ live-check markers + legend preserved inline
#   7. P2-6 hallways 1-hop widening reaches facts that share an entity, not
#      a keyword
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
NP="$HERE/nunchi.py"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$HERE/../lib/test-stub.sh"
ccc_test_reset_hook_env

pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT

ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; echo "  cond: $2"; fi; }

# ---- fixture helpers --------------------------------------------------------
# Each scenario gets its own DB: exact id ordering (= recency) without
# cross-scenario interference. `seed` mirrors nunchi.test.sh's payload shape.
FIX_SEED=0
fixture_db() { # <name> — fresh isolated DB; prints nothing
  FIX="$TMP/$1"; mkdir -p "$FIX"
  export NUNCHI_DB="$FIX/facts.db" NUNCHI_SNAPSHOT="$FIX/snapshot.md"
  export NUNCHI_HOME="$FIX" CCC_STATE_DIR="$FIX/state"
  python3 "$NP" init >/dev/null
}
seed() { # <kind> <subject> <text> — ingest one fact; id order = call order
  FIX_SEED=$((FIX_SEED + 1))
  printf '{"session_id":"fx%d","distilled_at":"2026-09-01T00:00:00+00:00","honcho":[{"kind":"%s","subject":"%s","text":"%s"}]}' \
    "$FIX_SEED" "$1" "$2" "$3" | python3 "$NP" ingest - >/dev/null
}
sql() { # direct row control (constraint/review/expiry) — SQL as first argument
  python3 - "$NUNCHI_DB" "$1" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.executescript(sys.argv[2])
c.commit()
PY
}
run_asm() { # <budget> [hint] — sets ASM
  ASM="$(python3 "$NP" assemble --budget "$1" ${2:+"--hint" "$2"} 2>&1)"
}
line_of() { # <pattern> -> 1-based line in ASM (empty if absent)
  grep -n -- "$1" <<<"$ASM" | head -1 | cut -d: -f1
}

# ---- F-01 relevance beats recency ------------------------------------------
# Contract 3: an OLDER fact whose body matches --hint ranks above newer
# non-matching fillers. This is the clause that makes assemble
# task-conditioned rather than a recency feed.
fixture_db f01
seed context user "PROXY 직접 연결 채택 배경 정리"
seed context node "FILLER-ONE 트래픽 메모"
seed context node "FILLER-TWO 트래픽 메모"
run_asm 8192 "PROXY"
# shellcheck disable=SC2034  # h is read via eval inside ok()
h="$(line_of "PROXY 직접 연결")"
# shellcheck disable=SC2034  # f1 is read via eval inside ok()
f1="$(line_of "FILLER-ONE")"
# shellcheck disable=SC2034  # f2 is read via eval inside ok()
f2="$(line_of "FILLER-TWO")"
# tail order is recency (id DESC): FILLER-TWO ingested last, so it comes first
ok "F-01 hint match (older) ranks above newer fillers" \
  '[ -n "$h" ] && [ -n "$f1" ] && [ -n "$f2" ] && [ "$h" -lt "$f2" ] && [ "$h" -lt "$f1" ] && [ "$f2" -lt "$f1" ]'

# ---- F-02 multi-term hint: bm25 prefers the denser match --------------------
# Both facts match the OR query, but the one containing BOTH terms is more
# relevant; bm25 must put it first (this pins search() as the ranking source,
# so a re-tune cannot silently swap bm25 for substring scoring).
fixture_db f02
seed context user "GATEWAY PROXY 전환 히스토리 정리"
seed context node "PROXY 포트만 언급하는 메모"
run_asm 8192 "GATEWAY PROXY"
# shellcheck disable=SC2034  # g is read via eval inside ok()
g="$(line_of "GATEWAY PROXY 전환")"
# shellcheck disable=SC2034  # p is read via eval inside ok()
p="$(line_of "PROXY 포트만")"
ok "F-02 denser hint match ranks first among matches" \
  '[ -n "$g" ] && [ -n "$p" ] && [ "$g" -lt "$p" ]'

# ---- F-03 G4: constraints never dropped, always before facts ----------------
fixture_db f03
sql "INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review,mutability) VALUES
 ('family-assistant','node-a','constraint','CONSTRAINT-OLD 규칙','2026-08-07','c1','2026-08-07T00:00:00+00:00',3,0,'static'),
 ('family-assistant','node-a','constraint','CONSTRAINT-NEW 규칙','2026-08-08','c2','2026-08-08T00:00:00+00:00',3,0,'static');"
seed fact user "FILLER-NEW 최신 사실"
seed fact user "FILLER-OLD 오래된 사실"
run_asm 300 ""
# shellcheck disable=SC2034  # c_new is read via eval inside ok()
c_new="$(line_of "CONSTRAINT-NEW")"
# shellcheck disable=SC2034  # c_old is read via eval inside ok()
c_old="$(line_of "CONSTRAINT-OLD")"
# shellcheck disable=SC2034  # f_new is read via eval inside ok()
f_new="$(line_of "FILLER-NEW")"
ok "F-03 constraints survive a tiny budget (G4)" \
  '[ -n "$c_new" ] && [ -n "$c_old" ]'
ok "F-03 constraint order is newest-first" '[ "$c_new" -lt "$c_old" ]'
ok "F-03 constraints render before the fact block" \
  '[ -n "$f_new" ] && [ "$c_old" -lt "$f_new" ]'

# ---- F-04 header warnings always present, even at tiny budget ---------------
fixture_db f04
sql "INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review,because) VALUES
 ('family-assistant','yukson','decision','REVIEW-G5-99 결정','2026-08-07','g5-99','2026-08-07T00:00:00+00:00',1,1,NULL),
 ('family-assistant','yukson','fact','REVIEW-PLAIN-98 사실','2026-08-07','rev-98','2026-08-07T00:00:00+00:00',1,1,NULL);"
run_asm 120 ""
ok "F-04 review-queue warning survives the budget cut" 'grep -q "검토대기" <<<"$ASM"'
ok "F-04 G5 reasonless-decision warning survives too" 'grep -q "근거 결측 결정" <<<"$ASM"'
ok "F-04 header title always present" 'grep -q "nunchi working memory" <<<"$ASM"'

# ---- F-05 best-effort budget: skip-then-fill, not head-truncation -----------
# A line that does not fit is SKIPPED and a later, shorter line still fits.
# head -c truncation (the legacy defect) would keep the long line and drop
# everything after it — this fixture pins the difference.
fixture_db f05
seed context user "SHORT-A 짧은 행"
seed context node "LONG-B $(printf '여유行%.0s' $(seq 1 60)) 길어서 예산 초과"
seed context user "SHORT-C 뒤의 짧은 행"
run_asm 700 ""
# shellcheck disable=SC2034  # a is read via eval inside ok()
a="$(line_of "SHORT-A")"
# shellcheck disable=SC2034  # b is read via eval inside ok()
b="$(line_of "LONG-B")"
# shellcheck disable=SC2034  # c is read via eval inside ok()
c="$(line_of "SHORT-C")"
ok "F-05 over-budget long line is skipped" '[ -z "$b" ]'
ok "F-05 later short line still fits (skip-then-fill)" '[ -n "$c" ]'
# included rows keep recency order: SHORT-C (newest) ahead of SHORT-A
ok "F-05 included lines keep their ranking order" '[ -n "$a" ] && [ -n "$c" ] && [ "$c" -lt "$a" ]'

# ---- F-06 first-fact guarantee under a microscopic budget -------------------
fixture_db f06
seed context user "SOLO-FACT 유일한 사실"
run_asm 150 ""
ok "F-06 tiny budget still yields one fact (never an empty block)" \
  'grep -q "SOLO-FACT" <<<"$ASM"'

# ---- F-07 hint miss falls back to pure recency ------------------------------
fixture_db f07
seed context node "OLD-ROW 이전 행"
seed context node "NEW-ROW 최신 행"
run_asm 8192 "NOMATCH-XYZ"
ok "F-07 hint miss: newest first" \
  '[ "$(line_of "NEW-ROW")" -lt "$(line_of "OLD-ROW")" ]'

# ---- F-08 observation kind excluded -----------------------------------------
fixture_db f08
seed observation node "TEMP-OBS 휘발성 관측"
seed context node "KEPT-ROW 유지 행"
run_asm 8192 ""
ok "F-08 observation never assembles" '! grep -q "TEMP-OBS" <<<"$ASM"'
ok "F-08 sibling context row assembles" 'grep -q "KEPT-ROW" <<<"$ASM"'

# ---- F-08b every injected line says when it was recorded (#3287) ------------
fixture_db f08b
seed decision user "DATED-DECISION 이번 해 기록"
seed task-progress node "DATED-PROGRESS 머지 대기 중"
seed constraint user "DATED-RULE 지난해 규칙"
seed context node "DATED-BROKEN 시각을 읽을 수 없는 행"
python3 - "$NUNCHI_DB" <<'PY'
import sqlite3, sys
from datetime import datetime, timedelta, timezone
c = sqlite3.connect(sys.argv[1])
# The assembler runs with TZ=Asia/Seoul below, so "this year" is Seoul's: with
# the UTC year this failed on January 1 from 00:00 to 09:00 KST.
year = datetime.now(timezone(timedelta(hours=9))).year
for mark, at in (("DATED-DECISION", f"{year}-06-15T16:30:00+00:00"),
                 ("DATED-PROGRESS", f"{year}-06-15T14:30:00+00:00"),
                 ("DATED-RULE", f"{year - 1}-06-15T03:00:00+00:00"),
                 ("DATED-BROKEN", "not-a-time")):
    c.execute("UPDATE peer_facts SET created_at=? WHERE fact LIKE ?", (at, mark + "%"))
c.commit()
PY
# shellcheck disable=SC2034  # read via eval inside ok()
last_year="$(($(TZ=Asia/Seoul date +%Y) - 1))"
TZ=Asia/Seoul run_asm 8192 ""
ok "F-08b fact lines end with the local record date" \
  'grep -q "DATED-DECISION 이번 해 기록 (06-16 기록)$" <<<"$ASM" && grep -q "DATED-PROGRESS 머지 대기 중 (06-15 기록)$" <<<"$ASM"'
ok "F-08b constraint lines carry it too, with the year when it is not this one" \
  'grep -q "^- \[제약/.*DATED-RULE 지난해 규칙 ($last_year-06-15 기록)$" <<<"$ASM"'
ok "F-08b an unreadable timestamp gives no date, and the line stays" \
  'grep -q "DATED-BROKEN 시각을 읽을 수 없는 행$" <<<"$ASM"'

# ---- F-09 ⟳ live-check contract: kind-derived, inline, with legend ----------
fixture_db f09
seed preference user "STATIC-PREF 정적 선호"
seed context node "LIVE-ONE 가변 운영 사실"
seed context node "LIVE-TWO 가변 운영 사실 둘째"
seed procedure user "STATIC-PROC 정적 절차"
run_asm 8192 ""
ok "F-09 static rows carry no ⟳ marker" \
  '! grep -q "⟳ (.*/preference) STATIC-PREF" <<<"$ASM" && ! grep -q "⟳ (.*/procedure) STATIC-PROC" <<<"$ASM"'
ok "F-09 live rows carry the inline ⟳ marker" \
  'grep -q "⟳ (.*/context) LIVE-ONE" <<<"$ASM" && grep -q "⟳ (.*/context) LIVE-TWO" <<<"$ASM"'
ok "F-09 legend states the live-check count" 'grep -q "⟳ live-check 2건" <<<"$ASM"'
# shellcheck disable=SC2034  # legend is read via eval inside ok()
legend="$(line_of "live-check 2건")"
# shellcheck disable=SC2034  # first_live is read via eval inside ok()
first_live="$(line_of "LIVE-ONE")"
ok "F-09 legend precedes the live rows" '[ -n "$legend" ] && [ -n "$first_live" ] && [ "$legend" -lt "$first_live" ]'

# ---- F-10 hallways 1-hop: entity association reaches keyword-less facts -----
# P2-6: the query mentions ONE endpoint of a hallway edge; a fact containing
# only the OTHER endpoint must still be found (and an exact-keyword match
# must still outrank it — widening adds recall, never buries precision).
fixture_db f10
printf '%s\n' '[{"entity_a":"gwakga","entity_b":"vps7","co_occurrence_count":9}]' > "$FIX/hallways.json"
export NUNCHI_HALLWAYS_FILE="$FIX/hallways.json"
seed context node "vps7 호스트명 관련 사실"
seed context node "gwakga 프록시 게이트웨이 사실"
seed context node "UNRELATED-ROW 무관한 행"
run_asm 8192 "gwakga 프록시"
# shellcheck disable=SC2034  # direct is read via eval inside ok()
direct="$(line_of "gwakga 프록시 게이트웨이")"
# shellcheck disable=SC2034  # hop is read via eval inside ok()
hop="$(line_of "vps7 호스트명")"
# shellcheck disable=SC2034  # unrel is read via eval inside ok()
unrel="$(line_of "UNRELATED-ROW")"
ok "F-10 hallway hop reaches the other endpoint's fact" '[ -n "$hop" ]'
ok "F-10 two-term exact match outranks the hop (bm25 precision)" \
  '[ -n "$direct" ] && [ "$direct" -lt "$hop" ]'
ok "F-10 matched rows outrank the non-matching filler" \
  '[ -n "$unrel" ] && [ "$hop" -lt "$unrel" ]'
unset NUNCHI_HALLWAYS_FILE

# ---- F-11 expired facts are excluded ----------------------------------------
fixture_db f11
sql "INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,valid_to,dedup,created_at,source_rank,review,mutability) VALUES
 ('family-assistant','yukson','context','EXPIRED-ROW 만료된 사실','2026-08-01','2026-08-15','e1','2026-08-01T00:00:00+00:00',1,0,'live');"
seed context node "ALIVE-ROW 유효 사실"
run_asm 8192 ""
ok "F-11 expired (valid_to past) row never assembles" '! grep -q "EXPIRED-ROW" <<<"$ASM"'
ok "F-11 alive sibling row assembles" 'grep -q "ALIVE-ROW" <<<"$ASM"'

# ---- F-12 a hint match is never duplicated in the recency tail --------------
fixture_db f12
seed context node "DUP-TARGET 중복 없음 확인"
seed context node "AFTER-ONE 뒤 행"
seed context node "AFTER-TWO 뒤 행2"
run_asm 8192 "DUP-TARGET"
ok "F-12 hint match appears exactly once" \
  '[ "$(grep -c "DUP-TARGET" <<<"$ASM")" = "1" ]'

# ---- F-13 budget bounds the fact block (CJK = 3B/char) ----------------------
# Declared overhead outside the best-effort bound: the header and the single
# ⟳ legend line. The FACT block itself must respect the budget, and a larger
# budget must admit strictly more rows (the cut is real).
fixture_db f13
for i in 1 2 3 4 5 6; do
  seed context node "바이트-행$i 한글 콘텐츠가 바이트를 빠르게 소모한다"
done
run_asm 400 ""
# shellcheck disable=SC2034  # fact_bytes is read via eval inside ok()
fact_bytes="$(grep -v "^## nunchi working memory" <<<"$ASM" | grep -v "^- ⚠" | grep -v "^- ⟳ live-check" | wc -c)"
ok "F-13 fact block respects the byte budget (CJK)" '[ "$fact_bytes" -le 400 ]'
ok "F-13 budget cut still emits the block header" 'grep -q "nunchi working memory" <<<"$ASM"'
# shellcheck disable=SC2034  # rows_400 is read via eval inside ok()
rows_400="$(grep -c "^- ⟳ (" <<<"$ASM")"
run_asm 4000 ""
# shellcheck disable=SC2034  # rows_4000 is read via eval inside ok()
rows_4000="$(grep -c "^- ⟳ (" <<<"$ASM")"
# shellcheck disable=SC2034  # total is read via eval inside ok()
total="$(python3 "$NP" assemble --budget 4000 | wc -c)"
ok "F-13 larger budget admits strictly more rows" '[ "$rows_4000" -gt "$rows_400" ]'
ok "F-13 when content fits, total stays within the budget" '[ "$total" -le 4000 ]'

# ---- F-14 review=1 rows still assemble (pinned current contract) ------------
# The header WARN about pending review; the row itself is not hidden. If a
# future policy wants review-pending rows suppressed, this fixture is the
# explicit decision point to flip — not an accident.
fixture_db f14
sql "INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review) VALUES
 ('family-assistant','yukson','fact','REVIEW-VISIBLE-77 검토중 사실','2026-08-07','rv-77','2026-08-07T00:00:00+00:00',1,1);"
run_asm 8192 ""
ok "F-14 review-pending row still assembles (documented contract)" \
  'grep -q "REVIEW-VISIBLE-77" <<<"$ASM"'
ok "F-14 header still warns about it" 'grep -q "검토대기 1건" <<<"$ASM"'

# ---- F-15 peers are not scoped away: user+node rows assemble together -------
fixture_db f15
seed preference user "USER-PREF 유저 선호"
seed fact node "NODE-FACT 노드 사실"
run_asm 8192 ""
ok "F-15 user-peer row assembles" 'grep -q "USER-PREF" <<<"$ASM"'
ok "F-15 node-peer row assembles" 'grep -q "NODE-FACT" <<<"$ASM"'
ok "F-15 recency tail order holds across peers" \
  '[ "$(line_of "NODE-FACT")" -lt "$(line_of "USER-PREF")" ]'

# ---- F-16 constraint block has its own byte budget (#2216) -----------------
# 1,221 open constraints = 169 KB per SessionStart on one node while the fact
# block stayed at 3,000 B. Constraints keep priority over facts (G4) but the
# block itself is bounded: newest first, a tail line counts the omitted rows.
fixture_db f16
# Twelve genuinely different rules: a shared filler sentence would now fold
# into one line under the token-Jaccard stage (#2384), which F-20 covers.
F16_RULES=(
  "배포 후 웹 페이지를 2회 새로고침해서 캐시 반영을 확인"
  "secrets 원문은 Wiki에 저장하지 않고 위치만 기록"
  "main 브랜치에 직접 push 금지, feature branch 사용"
  "broker 재시작 전에는 사용자에게 승인 요청"
  "DB migration 전에 백업 파일 존재를 검사"
  "릴리스 태그는 오너 지시가 있을 때만 생성"
  "provider canary 발송은 사전 동의 필요"
  "세션 덤프 원본을 이슈 본문에 붙여넣지 않기"
  "cron 일정 변경은 dry-run 결과를 먼저 첨부"
  "테스트 실패를 skip으로 숨기지 말 것"
  "로그에는 토큰과 호스트 이름을 마스킹"
  "문서 링크는 상대 경로로 작성"
)
for i in $(seq 1 12); do
  sql "INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review) VALUES
   ('family-assistant','node-a','constraint','CB-RULE-$i ${F16_RULES[$((i-1))]}','2026-08-07','cb-$i','2026-08-07T00:00:00+00:00',3,0);"
done
export CCC_NUNCHI_CONSTRAINT_BUDGET=300
run_asm 8192 ""
unset CCC_NUNCHI_CONSTRAINT_BUDGET
ok "F-16 newest constraint survives the budget" 'grep -q "CB-RULE-12 " <<<"$ASM"'
ok "F-16 block is bounded: fewer than 12 constraint lines" \
  '[ "$(grep -c "^- \[제약/" <<<"$ASM")" -lt 12 ]'
ok "F-16 tail counts the omitted rows and points at the full view" \
  'grep -q "^- \[제약\] [0-9]*건 생략(예산 300B, 열린 제약 12건) — 전체: nunchi.py constraints" <<<"$ASM"'
ok "F-16 constraint lines + tail stay within budget" \
  '[ "$(grep "^- \[제약/" <<<"$ASM" | wc -c)" -le 300 ]'
ok "F-16 constraints subcommand lists every open rule" \
  '[ "$(python3 "$NP" constraints | grep -c "^#")" = 12 ]'

# ---- F-17 hint-matched constraint outranks a newer one ---------------------
fixture_db f17
sql "INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review) VALUES
 ('family-assistant','node-a','constraint','CH-OLD HINTWORD-ZETA 관련 규칙','2026-08-07','ch-old','2026-08-07T00:00:00+00:00',3,0),
 ('family-assistant','node-a','constraint','CH-NEW 무관한 최신 규칙','2026-08-08','ch-new','2026-08-08T00:00:00+00:00',3,0);"
run_asm 8192 "HINTWORD-ZETA"
ok "F-17 hint-matched constraint comes first" \
  '[ -n "$(line_of "CH-OLD")" ] && [ "$(line_of "CH-OLD")" -lt "$(line_of "CH-NEW")" ]'
run_asm 8192 ""
ok "F-17 without a hint recency order holds" \
  '[ "$(line_of "CH-NEW")" -lt "$(line_of "CH-OLD")" ]'

# ---- F-25 owner-stated rules outlive newer extracted ones (#3413) ----------
# Recency alone dropped the owner's oldest standing rules first. Rank 3 rows
# now go ahead of newer rank 1 rows, up to two thirds of the block.
fixture_db f25
constraint() { # <rank> <text> — insert one constraint; id order = call order
  FIX_SEED=$((FIX_SEED + 1))
  sql "INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review) VALUES
   ('family-assistant','node-a','constraint','$2','2026-08-07','cf-$FIX_SEED','2026-08-07T00:00:00+00:00',$1,0);"
}
constraint 3 "OWNER-OLD 오너가 말한 오래된 상시 규칙"
for i in $(seq 1 12); do constraint 1 "CB-NEW-$i ${F16_RULES[$((i-1))]}"; done
export CCC_NUNCHI_CONSTRAINT_BUDGET=500
run_asm 8192 ""
ok "F-25 the oldest owner rule survives a full block" 'grep -q "OWNER-OLD" <<<"$ASM"'
ok "F-25 the newest extracted rule is still shown, after it" \
  '[ -n "$(line_of "CB-NEW-12 ")" ] && [ "$(line_of "OWNER-OLD")" -lt "$(line_of "CB-NEW-12 ")" ]'
ok "F-25 the rest is counted in the tail" 'grep -q "건 생략(예산 500B, 열린 제약 13건)" <<<"$ASM"'
run_asm 8192 "CB-NEW-3"
ok "F-25 a hint match still comes before the owner rule" \
  '[ "$(line_of "CB-NEW-3 ")" -lt "$(line_of "OWNER-OLD")" ]'
# Many owner rules: they stop at their share, so the newest rule keeps a place.
fixture_db f25cap
for i in $(seq 1 12); do constraint 3 "CB-OWN-$i ${F16_RULES[$((i-1))]}"; done
constraint 1 "CB-LATEST 방금 추출된 규칙"
run_asm 8192 ""
ok "F-25 owner rules cannot take the whole block" \
  'grep -q "CB-OWN-12 " <<<"$ASM" && grep -q "CB-LATEST" <<<"$ASM" && grep -q "건 생략" <<<"$ASM"'
# The character ceiling applies the same share.
ASM="$(CCC_NUNCHI_CONSTRAINT_BUDGET=0 python3 "$NP" assemble --budget 8192 --max-chars 500 2>&1)"
ok "F-25 the share holds under the character ceiling" \
  'grep -q "CB-OWN-12 " <<<"$ASM" && grep -q "CB-LATEST" <<<"$ASM" && grep -q "건 생략" <<<"$ASM"'
unset CCC_NUNCHI_CONSTRAINT_BUDGET
# A newer rank 1 restatement keeps its text but inherits the owner's place.
fixture_db f25fold
constraint 3 "receiver 수정(설정 변경 + 서비스 재시작)에는 신선한 승인 필수 — 세션 A"
constraint 1 "receiver 수정(설정 변경 + 서비스 재시작)에는 신선한 승인 필수 — 세션 B"
constraint 1 "CD-NEWER 전혀 다른 최신 규칙"
run_asm 8192 ""
ok "F-25 a folded rule shows its newest text in the owner's place" \
  'grep -q "세션 B (+1 유사)" <<<"$ASM" && [ "$(line_of "세션 B")" -lt "$(line_of "CD-NEWER")" ]'

# ---- F-18 near-duplicate constraints fold into one line --------------------
fixture_db f18
sql "INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review) VALUES
 ('family-assistant','node-a','constraint','receiver 수정(설정 변경 + 서비스 재시작)에는 신선한 승인 필수 — 세션 A','2026-08-07','cd-1','2026-08-07T00:00:00+00:00',3,0),
 ('family-assistant','node-a','constraint','receiver 수정(설정 변경 + 서비스 재시작)에는 신선한 승인 필수 — 세션 B','2026-08-08','cd-2','2026-08-08T00:00:00+00:00',3,0),
 ('family-assistant','node-a','constraint','CD-OTHER 전혀 다른 규칙','2026-08-09','cd-3','2026-08-09T00:00:00+00:00',3,0);"
run_asm 8192 ""
ok "F-18 duplicates fold to one line with a count" \
  '[ "$(grep -c "receiver 수정" <<<"$ASM")" = 1 ] && grep -q "세션 B (+1 유사)" <<<"$ASM"'
ok "F-18 unrelated constraint untouched" 'grep -q "CD-OTHER" <<<"$ASM"'

# ---- F-19 budget 0 keeps the legacy unbounded block -------------------------
fixture_db f19
for i in $(seq 1 6); do
  sql "INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review) VALUES
   ('family-assistant','node-a','constraint','CZ-RULE-$i 규칙 $i','2026-08-07','cz-$i','2026-08-07T00:00:00+00:00',3,0);"
done
export CCC_NUNCHI_CONSTRAINT_BUDGET=0
run_asm 8192 ""
unset CCC_NUNCHI_CONSTRAINT_BUDGET
ok "F-19 budget 0: every constraint present, no tail" \
  '[ "$(grep -c "^- \[제약/" <<<"$ASM")" = 6 ] && ! grep -q "건 생략" <<<"$ASM"'

# ---- F-20 one snapshot line per near-duplicate cluster (#2384) --------------
# The 40-char prefix fold (#2216) misses re-extractions that drift early in
# the sentence (particle, quote style, an inserted adverb), so one rule was
# still injected as several lines, each with its own `(+N 유사)` tail. The
# second stage merges prefix groups whose texts reach token Jaccard >= the
# threshold; N counts every folded member across both stages.
# ids (= recency): 1 DIST-A, 2-6 dups, 7 DIST-B, 8-11 dups; id 11 is the
# newest dup and therefore the representative; id 3 shares its 40-char prefix.
F20_ROWS=(
  "DIST-A 배포 후 웹 페이지를 2회 새로고침해서 캐시 반영을 확인한다"
  "근거에 없는 내용은 지어내지 말고 \"기록 없음\"이라고 답할 것"
  "근거에 없는 내용은 지어내지 말고 ''기록 없음''이라고 답한다 — 재추출 세션 A 기준"
  "근거에 없는 내용을 지어내지 말고 ''기록 없음''으로 답한다"
  "근거에 없는 내용은 절대 지어내지 말고 ''기록 없음''이라고 명시한다"
  "근거에 없는 사실은 지어내지 말고 ''기록 없음''이라고 답한다 (evidence-only 원칙)"
  "DIST-B secrets는 Wiki에 원문으로 저장하지 않고 위치와 취급 규칙만 기록한다"
  "답변 시 근거에 없는 내용은 지어내지 말고 ''기록 없음''이라고 답한다"
  "제공된 근거에 없는 내용은 지어내지 말고, 모르면 ''기록 없음''이라고 답한다"
  "근거에 없는 내용은 지어내지 말 것 — 없으면 ''기록 없음''이라고 답한다"
  "근거에 없는 내용은 지어내지 말고 ''기록 없음''이라고 답한다 — 재추출 세션 B 기준"
)
f20_seed() {
  local i=0 row
  for row in "${F20_ROWS[@]}"; do
    i=$((i + 1))
    sql "INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review) VALUES
     ('family-assistant','node-a','constraint','$row','2026-08-07','nd-$i','2026-08-07T00:00:00+00:00',3,0);"
  done
}
fixture_db f20
f20_seed
run_asm 8192 ""
F20_LINES="$(grep -c "^- \[제약/" <<<"$ASM")"
ok "F-20 nine variants + two distinct rules -> three constraint lines" '[ "$F20_LINES" = 3 ]'
ok "F-20 cluster line is the newest variant with +8 (both stages counted)" \
  'grep -qF "[제약/node-a] 근거에 없는 내용은 지어내지 말고 '"'"'기록 없음'"'"'이라고 답한다 — 재추출 세션 B 기준 (+8 유사)" <<<"$ASM"'
ok "F-20 exactly one line mentions the rule" '[ "$(grep -c "기록 없음" <<<"$ASM")" = 1 ]'
ok "F-20 distinct rules stay unfolded, recency order kept" \
  '! grep "DIST-" <<<"$ASM" | qgrep "유사" && [ "$(line_of "세션 B 기준")" -lt "$(line_of "DIST-B")" ] && [ "$(line_of "DIST-B")" -lt "$(line_of "DIST-A")" ]'
# shellcheck disable=SC2034  # F20_FIRST is read via eval inside ok()
F20_FIRST="$ASM"
run_asm 8192 ""
ok "F-20 output is deterministic across runs" '[ "$ASM" = "$F20_FIRST" ]'
export CCC_NUNCHI_CONSTRAINT_FOLD_JACCARD=0
run_asm 8192 ""
unset CCC_NUNCHI_CONSTRAINT_FOLD_JACCARD
F20_PREFIX_ONLY="$(grep -c "^- \[제약/" <<<"$ASM")"
ok "F-20 threshold 0 disables stage 2 (prefix-only fold: 10 lines)" '[ "$F20_PREFIX_ONLY" = 10 ]'
echo "F-20 constraint lines: prefix-only=$F20_PREFIX_ONLY two-stage=$F20_LINES"

# ---- F-21 hint-matched member becomes the representative --------------------
# Representative rule is unchanged: first in display order = hint match, then
# newest. A hint naming an older variant puts THAT text on the cluster line.
run_asm 8192 "evidence-only"
ok "F-21 hint-matched variant represents the cluster, count unchanged" \
  'grep -qF "(evidence-only 원칙) (+8 유사)" <<<"$ASM" && [ "$(grep -c "기록 없음" <<<"$ASM")" = 1 ] && [ "$(grep -c "^- \[제약/" <<<"$ASM")" = 3 ]'

# ---- F-22 budget still bounds the folded block ------------------------------
export CCC_NUNCHI_CONSTRAINT_BUDGET=200
run_asm 8192 ""
unset CCC_NUNCHI_CONSTRAINT_BUDGET
ok "F-22 cluster line survives a tight budget, tail counts omitted lines" \
  'grep -q "세션 B 기준 (+8 유사)" <<<"$ASM" && grep -q "^- \[제약\] [12]건 생략(예산 200B, 열린 제약 11건)" <<<"$ASM"'
ok "F-22 constraint lines stay within budget" \
  '[ "$(grep "^- \[제약/" <<<"$ASM" | wc -c)" -le 200 ]'

# ---- F-23 similar-prefix but different rules are NOT merged -----------------
# False-positive guard: shared openings ("근거에 없는 내용은 …", "배포 후 웹
# 페이지 …", "fresh approval 필수: …") with different actions stay separate,
# two rules about different PRs never merge however alike they read, and two
# near-miss pairs shaped after a real node's open constraints (a rule vs its
# exception; a policy summary vs one of its clauses) stay apart.
fixture_db f23
sql "INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review) VALUES
 ('family-assistant','node-a','constraint','근거에 없는 내용은 지어내지 말고 ''기록 없음''이라고 답한다','2026-08-07','fp-1','2026-08-07T00:00:00+00:00',3,0),
 ('family-assistant','node-a','constraint','근거에 없는 내용은 지어내지 말고 출처 링크를 함께 남긴다','2026-08-07','fp-2','2026-08-07T00:00:00+00:00',3,0),
 ('family-assistant','node-a','constraint','근거에 없는 내용은 Wiki에 쓰기 전에 live-check로 확인한다','2026-08-07','fp-3','2026-08-07T00:00:00+00:00',3,0),
 ('family-assistant','node-a','constraint','배포 후 웹 페이지를 2회 새로고침해서 캐시 반영을 확인한다','2026-08-07','fp-4','2026-08-07T00:00:00+00:00',3,0),
 ('family-assistant','node-a','constraint','배포 후 웹 페이지의 콘솔 에러를 확인하고 스크린샷을 남긴다','2026-08-07','fp-5','2026-08-07T00:00:00+00:00',3,0),
 ('family-assistant','node-a','constraint','fresh approval 필수: broker 재시작 전에는 사용자 승인을 받는다','2026-08-07','fp-6','2026-08-07T00:00:00+00:00',3,0),
 ('family-assistant','node-a','constraint','fresh approval 필수: DB migration 전에는 백업을 먼저 확인한다','2026-08-07','fp-7','2026-08-07T00:00:00+00:00',3,0),
 ('family-assistant','node-a','constraint','PR #1941 머지 전에는 canary 결과를 기다린다','2026-08-07','fp-8','2026-08-07T00:00:00+00:00',3,0),
 ('family-assistant','node-a','constraint','PR #1942 머지 전에는 canary 결과를 기다린다','2026-08-07','fp-9','2026-08-07T00:00:00+00:00',3,0),
 ('family-assistant','node-a','constraint','미래에 종료되는 모든 테스트는 해당 이슈에 예정/실제 종료일시·판정 기준·증거·다음 확인 일시를 코멘트한다. 상대 시간만 적지 말 것','2026-08-07','fp-10','2026-08-07T00:00:00+00:00',3,0),
 ('family-assistant','node-a','constraint','테스트 종료일시 이슈 코멘트 규칙에서 CI 대기는 기록 대상이 아니다. 장기·예약·관찰 테스트만 해당','2026-08-07','fp-11','2026-08-07T00:00:00+00:00',3,0),
 ('family-assistant','node-a','constraint','REVIEW.md 정책: 승격 PR은 독립 리뷰 필수, 자동 머지 금지, reject close 자동화 금지. 자동 머지나 auto-close는 별도 정책 결정','2026-08-07','fp-12','2026-08-07T00:00:00+00:00',3,0),
 ('family-assistant','node-a','constraint','\`reject\` intake는 어떤 자동화 경로에서도 닫지 않는다. supersede-autoclose는 같은 계보의 새 tree가 있을 때 옛 intake만 close','2026-08-07','fp-13','2026-08-07T00:00:00+00:00',3,0);"
run_asm 8192 ""
ok "F-23 thirteen distinct rules -> thirteen lines, none folded" \
  '[ "$(grep -c "^- \[제약/" <<<"$ASM")" = 13 ] && ! grep -q "유사" <<<"$ASM"'
# #3285: the same guard for numbers with a particle attached ("#1951에").
fixture_db f23p
sql "INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review) VALUES
 ('family-assistant','node-a','constraint','#1951에 대한 머지 전에는 canary 결과를 기다린다','2026-08-07','fq-1','2026-08-07T00:00:00+00:00',3,0),
 ('family-assistant','node-a','constraint','#1952에 대한 머지 전에는 canary 결과를 기다린다','2026-08-07','fq-2','2026-08-07T00:00:00+00:00',3,0);"
run_asm 8192 ""
ok "F-23 (#3285) different numbers with a particle attached stay two lines" \
  '[ "$(grep -c "^- \[제약/" <<<"$ASM")" = 2 ] && ! grep -q "유사" <<<"$ASM"'

# ---- F-24 real-shaped re-extractions: one line per rule (#2384 review) -------
# Shaped after a real node's open constraints, where the first Jaccard stage
# (character bigrams) still left one rule as 6 lines and another as 3: the
# variants differ in a "Wiki" qualifier, the verb (지어내지/추측하지,
# 표기할/명시하라) and per-extraction parenthetical notes. Rows are oldest
# first; the newest variant of each rule is its representative. Two related
# but distinct rules (DIST-C, DIST-D) stay separate lines.
F24_ROWS=(
  "Phase 2 Honcho 폐기 진입 조건 '2주간 Honcho만 답한 질의 0건'은 설계상 도달 불가능 (bench.sh가 Honcho를 호출하지 않음)"
  "근거에 없는 내용은 지어내지 말고 '기록 없음'이라고 명시하기"
  "향후 Fable 한도에 다시 걸리면 '한도 도달' 오류 발생 가능, 백업 복원으로 1분 안 Opus 5.5 복구 가능."
  "Wiki 근거 없는 내용은 추측하지 말고 명시적으로 '기록 없음'이라 표기할 것 (사용자 선호)"
  "DIST-C 미래에 종료되는 모든 테스트는 해당 이슈에 예정/실제 종료일시·판정 기준·증거·다음 확인 일시를 코멘트한다"
  "근거에 없는 내용은 지어내지 말고 반드시 '기록 없음'으로 명시할 것 (반복 강조)"
  "Fable 한도 재발 시 백업(20261002T142733)에서 Opus 5.5로 복구 가능, 1분 소요."
  "Wiki 근거에 없는 내용은 추측하지 말고 반드시 '기록 없음'으로 명시하라"
  "DIST-D 테스트 종료일시 이슈 코멘트 규칙에서 CI 대기는 기록 대상이 아니다. 장기·예약·관찰 테스트만 해당"
  "Phase 2 폐기 진입 조건 '2주간 Honcho만 답한 질의 0건'은 설계상 도달 불가능 — bench.sh가 Honcho를 호출하지 않으므로 집계 불가능"
  "Wiki 근거에 없는 내용은 지어내지 말고 반드시 '기록 없음'이라 표기해야 함"
  "Fable 한도 재발 가능성 있음 — 오류 발생 시 백업 디렉터리에서 Opus 5.5로 1분 내 복구 가능"
  "근거에 없는 내용은 지어내지 말고 명시적으로 '기록 없음'이라 표기할 것 (사용자 반복 강조, CLAUDE.md 지시)"
)
fixture_db f24
i=0
for row in "${F24_ROWS[@]}"; do
  i=$((i + 1))
  sql "INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review) VALUES
   ('family-assistant','node-a','constraint','${row//\'/\'\'}','2026-08-07','rv-$i','2026-08-07T00:00:00+00:00',3,0);"
done
run_asm 8192 ""
F24_LINES="$(grep -c "^- \[제약/" <<<"$ASM")"
ok "F-24 thirteen real-shaped rows -> five lines" '[ "$F24_LINES" = 5 ]'
ok "F-24 '기록 없음' rule is one line, newest variant, +5" \
  '[ "$(grep -c "기록 없음" <<<"$ASM")" = 1 ] && grep -qF "CLAUDE.md 지시) (+5 유사)" <<<"$ASM"'
ok "F-24 'Fable 한도' rule is one line, newest variant, +2" \
  '[ "$(grep -c "Fable 한도" <<<"$ASM")" = 1 ] && grep -qF "1분 내 복구 가능 (+2 유사)" <<<"$ASM"'
ok "F-24 'Phase 2' rule is one line, newest variant, +1" \
  '[ "$(grep -c "Honcho만 답한" <<<"$ASM")" = 1 ] && grep -qF "집계 불가능 (+1 유사)" <<<"$ASM"'
ok "F-24 related-but-distinct rules stay separate and unfolded" \
  'grep -q "DIST-C" <<<"$ASM" && grep -q "DIST-D" <<<"$ASM" && ! grep "DIST-" <<<"$ASM" | qgrep "유사"'
export CCC_NUNCHI_CONSTRAINT_FOLD_JACCARD=0
run_asm 8192 ""
unset CCC_NUNCHI_CONSTRAINT_FOLD_JACCARD
F24_PREFIX_ONLY="$(grep -c "^- \[제약/" <<<"$ASM")"
ok "F-24 prefix-only fold leaves every variant on its own line (13)" '[ "$F24_PREFIX_ONLY" = 13 ]'
echo "F-24 constraint lines: prefix-only=$F24_PREFIX_ONLY two-stage=$F24_LINES"

echo "----"
echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
