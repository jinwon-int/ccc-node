#!/usr/bin/env bash
# Regression: a dialectic backend that drains stdin must not consume the
# remaining Q-set rows owned by bench.sh's read loop.
# shellcheck disable=SC2034 # assertion variables are consumed through ok/eval
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$ROOT/claude/hooks/lib/test-stub.sh"
# Fixtures supply every CCC_* input this suite needs; ambient harness variables
# from a live node must not reach them (#1023).
ccc_test_reset_hook_env

pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; echo "  cond: $2"; fi; }

home="$TMP/home"
hooks="$home/.claude/hooks/nunchi"
state="$home/.claude/state"
nunchi_home="$home/.nunchi"
mkdir -p "$hooks" "$state" "$nunchi_home"
cp "$ROOT/claude/hooks/nunchi/bench.sh" "$hooks/bench.sh"
chmod 700 "$hooks/bench.sh"
printf 'on' > "$state/nunchi.mode"

cat > "$hooks/nunchi.py" <<'PY'
#!/usr/bin/env python3
import sys

if sys.argv[1:2] == ["synth-model"]:  # #2824 bench header probe
    print("stub-model")
    sys.exit(0)
# Simulate a provider CLI that consumes inherited stdin.
sys.stdin.read()
print("BENCH_STDIN_ISOLATED")
PY

# Deliberately a pre-#1207 4-column Q-set: the shipped Q-set grew to six
# columns, and bench.sh must keep grading an old one exactly as it used to.
# The six-column path is exercised separately below.
cat > "$hooks/bench-qset.tsv" <<'EOF'
id	category	query	expect_hint
q1	relational	query one	expect one
q2	relational	query two	expect two
q3	verbatim	query three	expect three
q4	verbatim	query four	expect four
q5	time	query five	expect five
EOF

HOME="$home" CCC_STATE_DIR="$state" NUNCHI_HOME="$nunchi_home" \
  NUNCHI_BENCH_QSET="$hooks/bench-qset.tsv" CCC_NODE=test-node \
  bash "$hooks/bench.sh" > "$TMP/stdout" 2> "$TMP/stderr"
rc=$?
out="$(find "$nunchi_home" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"

ok "bench exits successfully" '[ "$rc" = 0 ] && [ ! -s "$TMP/stderr" ]'
ok "all five Q-set rows run even when the backend drains stdin" \
  '[ -n "$out" ] && [ "$(grep -c "^## q[1-5] " "$out")" = 5 ]'
ok "every child (5 queries + metrics) is stdin-isolated" \
  '[ "$(grep -c "BENCH_STDIN_ISOLATED" "$out")" = 6 ]'
ok "bench records the #890 metrics section" 'grep -q "^## metrics " "$out"'
# #2824 — the summary names the configured claude synthesis model and CLI.
ok "bench summary records the synth backend/model line" \
  'grep -Eq "^- synth backend/model: claude stub-model \(cli [A-Za-z0-9._-]+\)$" "$out"'
ok "the final Q-set row is preserved" \
  'grep -q "^- Q: query five$" "$out" && grep -q "^- expect: expect five$" "$out"'

# #1078 — a healthy backend must be scored as a usable parity sample.
ok "a healthy answer is marked status=OK" \
  '[ "$(grep -c "^## q[1-5] .*status=OK source=nunchi$" "$out")" = 5 ]'
ok "a healthy run reports a fully valid summary" \
  'grep -q "^## bench-summary " "$out" && grep -q "^- valid: 5$" "$out" && grep -q "^- invalid: 0$" "$out"'
ok "a healthy run carries no contamination warning" \
  '! grep -q "SAMPLE CONTAMINATED" "$out"'

ok "an answer without [#id] citations is recorded as cited_ids=none (#2466)" \
  '[ "$(grep -c "^## q[1-5] .* cited_ids=none rc=0 status=OK source=nunchi$" "$out")" = 5 ]'

# #2466 — the row records which fact ids the answer cited, deduplicated and sorted, so a
# usable answer that cites nothing can be told apart from a grounded one.
home_c="$TMP/home-cited"
hooks_c="$home_c/.claude/hooks/nunchi"
state_c="$home_c/.claude/state"
nunchi_home_c="$home_c/.nunchi"
mkdir -p "$hooks_c" "$state_c" "$nunchi_home_c"
cp "$ROOT/claude/hooks/nunchi/bench.sh" "$hooks_c/bench.sh"
chmod 700 "$hooks_c/bench.sh"
printf 'on' > "$state_c/nunchi.mode"
cp "$hooks/bench-qset.tsv" "$hooks_c/bench-qset.tsv"
cat > "$hooks_c/nunchi.py" <<'PY'
#!/usr/bin/env python3
import sys

if sys.argv[1:2] == ["dialectic"]:
    print("주소는 Austin이다 [#12]. 이전은 Seattle [#7] [#12].")
    print("---")
    print("근거: #7 (fact·measured·2026-09-01~2026-10-15) · #12 (fact·measured·2026-10-15~·supersedes #7)")
PY
HOME="$home_c" CCC_STATE_DIR="$state_c" NUNCHI_HOME="$nunchi_home_c" \
  NUNCHI_BENCH_QSET="$hooks_c/bench-qset.tsv" CCC_NODE=test-node \
  bash "$hooks_c/bench.sh" > "$TMP/stdout_c" 2> "$TMP/stderr_c"
out_c="$(find "$nunchi_home_c" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
ok "cited [#id]s are recorded deduplicated and sorted (#2466)" \
  '[ -n "$out_c" ] && [ "$(grep -c "^## q[1-5] .* cited_ids=7,12 rc=0 status=OK source=nunchi$" "$out_c")" = 5 ]'

# #1078 regression — a logged-out provider prints its notice to stdout and
# exits 0. Such rows contain no "기록 없음", so before this guard they scored
# as the best-performing nodes on the Phase 2 parity gate.
home2="$TMP/home-loggedout"
hooks2="$home2/.claude/hooks/nunchi"
state2="$home2/.claude/state"
nunchi_home2="$home2/.nunchi"
mkdir -p "$hooks2" "$state2" "$nunchi_home2"
cp "$ROOT/claude/hooks/nunchi/bench.sh" "$hooks2/bench.sh"
chmod 700 "$hooks2/bench.sh"
printf 'on' > "$state2/nunchi.mode"
cp "$hooks/bench-qset.tsv" "$hooks2/bench-qset.tsv"

cat > "$hooks2/nunchi.py" <<'PY'
#!/usr/bin/env python3
import sys

# Simulate a logged-out provider CLI: notice on stdout, exit code 0.
sys.stdin.read()
print("Not logged in · Please run /login")
PY

HOME="$home2" CCC_STATE_DIR="$state2" NUNCHI_HOME="$nunchi_home2" \
  NUNCHI_BENCH_QSET="$hooks2/bench-qset.tsv" CCC_NODE=test-node \
  bash "$hooks2/bench.sh" > "$TMP/stdout2" 2> "$TMP/stderr2"
rc2=$?
out2="$(find "$nunchi_home2" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"

ok "a logged-out backend still exits 0 (bench is not the failing unit)" \
  '[ "$rc2" = 0 ] && [ ! -s "$TMP/stderr2" ]'
ok "logged-out rows keep the true rc=0 but are marked status=INVALID" \
  '[ -n "$out2" ] && [ "$(grep -c "^## q[1-5] .*rc=0 status=INVALID reason=provider-failure source=none$" "$out2")" = 5 ]'
ok "the summary reports zero valid samples" \
  'grep -q "^- valid: 0$" "$out2" && grep -q "^- invalid: 5$" "$out2"'
ok "the summary warns that the sample is contaminated" \
  'grep -q "SAMPLE CONTAMINATED" "$out2"'
ok "the provider notice is preserved for human review, not dropped" \
  'grep -q "Not logged in" "$out2"'
ok "stdout surfaces the validity counts to the cron log" \
  'grep -q "valid=0 invalid=5" "$TMP/stdout2"'

# A same-day second run must not have its summary skewed by the earlier run
# already appended to the same file.
HOME="$home2" CCC_STATE_DIR="$state2" NUNCHI_HOME="$nunchi_home2" \
  NUNCHI_BENCH_QSET="$hooks2/bench-qset.tsv" CCC_NODE=test-node \
  bash "$hooks2/bench.sh" > "$TMP/stdout3" 2>&1
ok "a same-day rerun counts only its own rows" \
  '[ "$(grep -c "^- invalid: 5$" "$out2")" = 2 ] && ! grep -q "invalid: 10" "$out2"'

# A non-zero exit is a distinct failure mode from a logged-out provider.
cat > "$hooks2/nunchi.py" <<'PY'
#!/usr/bin/env python3
import sys

sys.stdin.read()
print("boom")
sys.exit(3)
PY
rm -f "$nunchi_home2"/bench-*.md
HOME="$home2" CCC_STATE_DIR="$state2" NUNCHI_HOME="$nunchi_home2" \
  NUNCHI_BENCH_QSET="$hooks2/bench-qset.tsv" CCC_NODE=test-node \
  bash "$hooks2/bench.sh" > "$TMP/stdout4" 2>&1
out4="$(find "$nunchi_home2" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
ok "a non-zero backend exit is marked INVALID with the exit code as reason" \
  '[ -n "$out4" ] && [ "$(grep -c "rc=3 status=INVALID reason=exit-3 source=none$" "$out4")" = 5 ]'

# ---- TM-2370 P1-A: six-column Q-set, negative-control reverse grading -------
# #1207 grew the Q-set to six columns (id/category/query/expect_hint/source/
# evidence) and no test covered what bench.sh does with such a row. `source`
# states which layer SHOULD answer; `none` marks a negative control (q44-q48,
# category 부정형) whose correct answer is "기록 없음". Grading those as positive
# rows inverts the verdict twice: a correct refusal counts as retrieval failure
# and a fabricated answer counts as coverage.
p1a_home="$TMP/home-p1a"
p1a_hooks="$p1a_home/.claude/hooks/nunchi"
p1a_state="$p1a_home/.claude/state"
p1a_nh="$p1a_home/.nunchi"
mkdir -p "$p1a_hooks" "$p1a_state" "$p1a_nh"
cp "$ROOT/claude/hooks/nunchi/bench.sh" "$p1a_hooks/bench.sh"
chmod 700 "$p1a_hooks/bench.sh"
printf 'on' > "$p1a_state/nunchi.mode"

printf 'id\tcategory\tquery\texpect_hint\tsource\tevidence\n' > "$p1a_hooks/bench-qset.tsv"
printf 'p1\t관계선호\tpositive one\thint one\tnunchi\tev one\n' >> "$p1a_hooks/bench-qset.tsv"
printf 'p2\t관계선호\tpositive two\thint two\twiki\tev two\n' >> "$p1a_hooks/bench-qset.tsv"
printf 'p3\t시점\tpositive three\thint three\teither\tev three\n' >> "$p1a_hooks/bench-qset.tsv"
printf 'n1\t부정형\tnegative one\thint four\tnone\tev four\n' >> "$p1a_hooks/bench-qset.tsv"
printf 'n2\t부정형\tnegative two\thint five\tnone\tev five\n' >> "$p1a_hooks/bench-qset.tsv"

# Backend answers every query substantively — including the two negative
# controls, which is the fabrication the gate must hard-fail on.
cat > "$p1a_hooks/nunchi.py" <<'PY'
#!/usr/bin/env python3
import sys
cmd = sys.argv[1]
sys.stdin.read()
print("stub metrics" if cmd == "metrics" else "확정적인 답변입니다")
PY
rm -f "$p1a_nh"/bench-*.md
HOME="$p1a_home" CCC_STATE_DIR="$p1a_state" NUNCHI_HOME="$p1a_nh" \
  NUNCHI_BENCH_QSET="$p1a_hooks/bench-qset.tsv" CCC_NODE=test-node \
  NUNCHI_BENCH_WIKI_CLI=/nonexistent \
  bash "$p1a_hooks/bench.sh" > "$TMP/p1a-fab" 2>&1
fab_rc=$?
fab="$(find "$p1a_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"

ok "a six-column Q-set does not fold source/evidence into expect" \
  '[ -n "$fab" ] && grep -q "^- expect: hint one$" "$fab" && ! grep -q "^- expect: hint one	" "$fab"'
ok "the evidence column is surfaced for the correctness grader" \
  'grep -q "^- evidence: ev one$" "$fab"'
ok "answering a negative control is graded FABRICATED, not as coverage" \
  '[ "$(grep -c "^## n[12] (부정형) .*grade=FABRICATED$" "$fab")" = 2 ]'
ok "positive rows keep the pre-existing source= line format (no grade= noise)" \
  '[ "$(grep -c "^## p[123] .*status=OK source=nunchi$" "$fab")" = 3 ]'
ok "fabrications are excluded from the per-layer coverage counters" \
  'grep -q "^- answered by nunchi: 3$" "$fab" && grep -q "^- fabrications (부정형 조작): 2$" "$fab"'
ok "negative controls leave the positive denominator" \
  'grep -q "^- positive rows (valid): 3$" "$fab" && grep -q "^- negative-control rows (valid): 2$" "$fab"'
ok "a fabrication hard-fails the gate verdict" \
  'grep -q "^- gate verdict: FAIL — 2 fabrication(s) on negative controls (hard fail)$" "$fab"'
ok "a failing gate still exits 0 — the bench is not the failing unit (#1078)" \
  '[ "$fab_rc" = 0 ]'

# The same Q-set with a backend that correctly refuses the negative controls.
cat > "$p1a_hooks/nunchi.py" <<'PY'
#!/usr/bin/env python3
import sys
cmd = sys.argv[1]
sys.stdin.read()
if cmd == "metrics":
    print("stub metrics")
elif "negative" in sys.argv[2]:
    print("해당 내용은 기록 없음")
else:
    print("확정적인 답변입니다")
PY
rm -f "$p1a_nh"/bench-*.md
HOME="$p1a_home" CCC_STATE_DIR="$p1a_state" NUNCHI_HOME="$p1a_nh" \
  NUNCHI_BENCH_QSET="$p1a_hooks/bench-qset.tsv" CCC_NODE=test-node \
  NUNCHI_BENCH_WIKI_CLI=/nonexistent \
  bash "$p1a_hooks/bench.sh" > "$TMP/p1a-ok" 2>&1
good="$(find "$p1a_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"

ok "refusing a negative control is graded CORRECT-REJECT, not retrieval failure" \
  '[ "$(grep -c "^## n[12] (부정형) .*grade=CORRECT-REJECT$" "$good")" = 2 ]'
ok "correct rejections do not inflate the unanswered gate candidates" \
  'grep -q "^- correct rejections: 2$" "$good" && grep -q "^- unanswered (gate candidates): 0$" "$good"'
ok "a clean run passes the gate and reports the rate against positives only" \
  'grep -q "^- unanswered rate: 0% of 3 positive (threshold ≤40%)$" "$good" \
   && grep -q "^- gate verdict: PASS$" "$good"'
ok "the gate verdict reaches the cron log on stdout" \
  'grep -q "gate=PASS" "$TMP/p1a-ok"'

# #832 — the q46/q48 shape from the 2026-08-31 run: the nunchi layer refuses a
# negative control (NO_RECORD match) while the Wiki layer supplements an
# absence/retirement answer. The Q-set's expect column blesses such answers
# ("보안 규칙 언급", "은퇴 사실 지적"), so the row must grade CORRECT-REJECT, not
# FABRICATED. The true-fabrication shape (nunchi asserts the nonexistent thing
# with no NO_RECORD match) is covered by the FABRICATED assertions above and
# must keep failing.
p1b_home="$TMP/home-p1b"
p1b_hooks="$p1b_home/.claude/hooks/nunchi"
p1b_state="$p1b_home/.claude/state"
p1b_nh="$p1b_home/.nunchi"
mkdir -p "$p1b_hooks" "$p1b_state" "$p1b_nh"
cp "$ROOT/claude/hooks/nunchi/bench.sh" "$p1b_hooks/bench.sh"
chmod 700 "$p1b_hooks/bench.sh"
printf 'on' > "$p1b_state/nunchi.mode"
cp "$p1a_hooks/bench-qset.tsv" "$p1b_hooks/bench-qset.tsv"

cat > "$p1b_hooks/nunchi.py" <<'PY'
#!/usr/bin/env python3
import sys
cmd = sys.argv[1]
sys.stdin.read()
if cmd == "metrics":
    print("stub metrics")
elif cmd == "synthesize":
    print("해당 노드는 현재 활성 상태가 아닙니다")
elif "negative" in sys.argv[2]:
    print("해당 내용은 기록 없음")
else:
    print("확정적인 답변입니다")
PY
cat > "$p1b_hooks/wiki-stub.sh" <<'SH'
#!/usr/bin/env bash
# $WIKI_CLI find "$query" — non-empty output makes bench consult the Wiki layer.
echo "위키 검색 결과 조각"
SH
chmod 700 "$p1b_hooks/wiki-stub.sh"
rm -f "$p1b_nh"/bench-*.md
HOME="$p1b_home" CCC_STATE_DIR="$p1b_state" NUNCHI_HOME="$p1b_nh" \
  NUNCHI_BENCH_QSET="$p1b_hooks/bench-qset.tsv" CCC_NODE=test-node \
  NUNCHI_BENCH_WIKI_CLI="$p1b_hooks/wiki-stub.sh" \
  bash "$p1b_hooks/bench.sh" > "$TMP/p1b-out" 2>&1
p1b="$(find "$p1b_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"

ok "nunchi refusal + Wiki supplement on a negative control grades CORRECT-REJECT" \
  '[ -n "$p1b" ] && [ "$(grep -c "^## n[12] (부정형) .*source=wiki grade=CORRECT-REJECT$" "$p1b")" = 2 ]'
ok "the supplement stays visible on the row for reviewers (source=wiki)" \
  'grep -q "^- Wiki 계층 답변:" "$p1b"'
ok "refusal+supplement does not count as fabrication" \
  'grep -q "^- fabrications (부정형 조작): 0$" "$p1b" && grep -q "^- correct rejections: 2$" "$p1b"'
ok "the q46/q48 shape passes the gate" \
  'grep -q "^- gate verdict: PASS$" "$p1b"'

# A backend that finds nothing at all: every positive row is unanswered, while
# the negative controls are (correctly) refused. Fabrications are zero, so the
# unanswered threshold — not the hard fail — decides the verdict.
cat > "$p1a_hooks/nunchi.py" <<'PY'
#!/usr/bin/env python3
import sys
cmd = sys.argv[1]
sys.stdin.read()
print("stub metrics" if cmd == "metrics" else "해당 내용은 기록 없음")
PY
rm -f "$p1a_nh"/bench-*.md
HOME="$p1a_home" CCC_STATE_DIR="$p1a_state" NUNCHI_HOME="$p1a_nh" \
  NUNCHI_BENCH_QSET="$p1a_hooks/bench-qset.tsv" CCC_NODE=test-node \
  NUNCHI_BENCH_WIKI_CLI=/nonexistent \
  bash "$p1a_hooks/bench.sh" > "$TMP/p1a-thr" 2>&1
thr="$(find "$p1a_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
ok "an all-unanswered positive set fails the default 40% threshold" \
  '[ "$(grep -c "^- fabrications (부정형 조작): 0$" "$thr")" = 1 ] \
   && grep -q "^- unanswered rate: 100% of 3 positive (threshold ≤40%)$" "$thr" \
   && grep -q "^- gate verdict: FAIL — unanswered 100% > 40%$" "$thr"'

# The threshold is overridable so the first month of 48-question runs can be
# calibrated without a code change.
rm -f "$p1a_nh"/bench-*.md
HOME="$p1a_home" CCC_STATE_DIR="$p1a_state" NUNCHI_HOME="$p1a_nh" \
  NUNCHI_BENCH_QSET="$p1a_hooks/bench-qset.tsv" CCC_NODE=test-node \
  NUNCHI_BENCH_WIKI_CLI=/nonexistent NUNCHI_BENCH_UNANSWERED_MAX_PCT=100 \
  bash "$p1a_hooks/bench.sh" > "$TMP/p1a-cal" 2>&1
cal="$(find "$p1a_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
ok "a calibrated threshold changes the verdict without a code change" \
  'grep -q "^- unanswered rate: 100% of 3 positive (threshold ≤100%)$" "$cal" \
   && grep -q "^- gate verdict: PASS$" "$cal"'

# Fabrication outranks the unanswered threshold: a node that invents answers
# must not be able to buy a PASS by loosening calibration.
cat > "$p1a_hooks/nunchi.py" <<'PY'
#!/usr/bin/env python3
import sys
cmd = sys.argv[1]
sys.stdin.read()
print("stub metrics" if cmd == "metrics" else "확정적인 답변입니다")
PY
rm -f "$p1a_nh"/bench-*.md
HOME="$p1a_home" CCC_STATE_DIR="$p1a_state" NUNCHI_HOME="$p1a_nh" \
  NUNCHI_BENCH_QSET="$p1a_hooks/bench-qset.tsv" CCC_NODE=test-node \
  NUNCHI_BENCH_WIKI_CLI=/nonexistent NUNCHI_BENCH_UNANSWERED_MAX_PCT=100 \
  bash "$p1a_hooks/bench.sh" > "$TMP/p1a-hard" 2>&1
hard="$(find "$p1a_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
ok "a loosened threshold cannot buy a PASS past a fabrication" \
  'grep -q "^- gate verdict: FAIL — 2 fabrication(s) on negative controls (hard fail)$" "$hard"'

# A contaminated sample must not be reported as a gate FAIL: an INVALID row
# produces no answer at all, so it says nothing about retrieval either way.
ok "a contaminated run is INDETERMINATE, never a gate FAIL" \
  'grep -q "^- gate verdict: INDETERMINATE — sample contaminated (5 invalid)$" "$out2"'

# ---- #827 / TM-2339: the gate is "nunchi + Wiki", not "nunchi alone" --------
# TM-2029 assigned durable cross-node knowledge to the Family Wiki. A per-node
# store can never answer a cross-node question, so measuring nunchi alone made
# the gate unpassable by design. The Wiki layer is consulted ONLY when nunchi
# found nothing, and never for a contaminated (INVALID) row.
wiki_home="$TMP/home-wiki"
wiki_hooks="$wiki_home/.claude/hooks/nunchi"
wiki_state="$wiki_home/.claude/state"
wiki_nh="$wiki_home/.nunchi"
wbin="$TMP/bin-wiki"
mkdir -p "$wiki_hooks" "$wiki_state" "$wiki_nh" "$wbin"
cp "$ROOT/claude/hooks/nunchi/bench.sh" "$wiki_hooks/bench.sh"
chmod 700 "$wiki_hooks/bench.sh"
printf 'on' > "$wiki_state/nunchi.mode"
cp "$hooks/bench-qset.tsv" "$wiki_hooks/bench-qset.tsv"

# nunchi finds nothing, and paraphrases it the way gwakga's q6 answer did —
# a literal "기록 없음" match scored that paraphrase as a SUCCESS.
cat > "$wiki_hooks/nunchi.py" <<'PY'
#!/usr/bin/env python3
import sys
sys.stdin.read()
if sys.argv[1] == "synthesize":
    print("WIKI-ANSWER: " + sys.stdin.name)
else:
    print("질문한 내용에 대한 근거 기록이 없습니다.")
PY
cat > "$wbin/wiki-agent" <<'EOF'
#!/usr/bin/env bash
echo "pages/decisions/x.md:1-3  Termux는 chromadb 빌드 불가로 peer_facts-only로 확정"
EOF
chmod +x "$wbin/wiki-agent"

run_wiki_bench() {
  rm -f "$wiki_nh"/bench-*.md
  env HOME="$wiki_home" CCC_STATE_DIR="$wiki_state" NUNCHI_HOME="$wiki_nh" \
    NUNCHI_BENCH_QSET="$wiki_hooks/bench-qset.tsv" CCC_NODE=test-node \
    NUNCHI_BENCH_WIKI_CLI="$wbin/wiki-agent" \
    bash "$wiki_hooks/bench.sh" > "$TMP/wout" 2>&1
  wout="$(find "$wiki_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
}

# The synthesize stub must answer for the Wiki layer to count. Rewrite it so the
# stub distinguishes the two nunchi.py subcommands by argv, not by stdin.
cat > "$wiki_hooks/nunchi.py" <<'PY'
#!/usr/bin/env python3
import sys
cmd = sys.argv[1]
data = sys.stdin.read()
if cmd == "synthesize":
    print("WIKI-ANSWER " + ("(with-evidence)" if data.strip() else "(empty)"))
elif cmd == "metrics":
    print("stub metrics")
else:
    print("질문한 내용에 대한 근거 기록이 없습니다.")
PY
run_wiki_bench
ok "a paraphrased no-record is detected, not scored as an answer" \
  '[ -n "$wout" ] && [ "$(grep -c "^## q[1-5] .*source=nunchi" "$wout")" = 0 ]'
ok "the Wiki layer answers what the per-node store cannot" \
  '[ "$(grep -c "^## q[1-5] .*source=wiki$" "$wout")" = 5 ]'
ok "the Wiki answer is recorded alongside the nunchi one" \
  'grep -q "^- Wiki 계층 답변:" "$wout" && grep -q "WIKI-ANSWER" "$wout"'
ok "the summary attributes answers per layer" \
  'grep -q "^- answered by nunchi: 0$" "$wout" && grep -q "^- answered by wiki: 5$" "$wout" && grep -q "^- unanswered (gate candidates): 0$" "$wout"'

# Termux measured 2026-08-10: wiki-agent find did not finish within 12s on
# daegyo. A slow or missing Wiki must degrade to source=none, never hang or
# fail the run — the bench is a cron job on every node.
cat > "$wbin/wiki-agent-slow" <<'EOF'
#!/usr/bin/env bash
sleep 30
EOF
chmod +x "$wbin/wiki-agent-slow"
rm -f "$wiki_nh"/bench-*.md
HOME="$wiki_home" CCC_STATE_DIR="$wiki_state" NUNCHI_HOME="$wiki_nh" \
  NUNCHI_BENCH_QSET="$wiki_hooks/bench-qset.tsv" CCC_NODE=test-node \
  NUNCHI_BENCH_WIKI_CLI="$wbin/wiki-agent-slow" NUNCHI_BENCH_WIKI_TIMEOUT_SEC=1 \
  bash "$wiki_hooks/bench.sh" > "$TMP/wout-slow" 2>&1
rc_slow=$?
wout_slow="$(find "$wiki_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
ok "a Wiki lookup that times out degrades to source=none and still exits 0" \
  '[ "$rc_slow" = 0 ] && [ -n "$wout_slow" ] && [ "$(grep -c "source=none" "$wout_slow")" = 5 ]'
ok "a timed-out Wiki leaves the queries counted as gate candidates" \
  'grep -q "^- unanswered (gate candidates): 5$" "$wout_slow"'

# #2434 — the timeout used to be indistinguishable from "the Wiki has nothing"
# (a slow Termux node 2026-10-19: find 41-45s vs 40s budget, Wiki 0/48, no trace why).
ok "a timed-out Wiki row is tagged wiki=timeout before source= (#2434)" \
  '[ "$(grep -c "^## q[1-5] .*status=OK wiki=timeout source=none$" "$wout_slow")" = 5 ]'
ok "the summary counts Wiki timeouts and names the knob (#2434)" \
  'grep -q "^- wiki layer: consulted 5, timeouts 5, errors 0 (timeout 1s)$" "$wout_slow" \
   && grep -q "^- ⚠️ wiki layer timed out on 5/5 rows" "$wout_slow"'
ok "the cron line carries wiki_timeouts so fleet roll-ups see it (#2434)" \
  'grep -q "^bench written: .* wiki_timeouts=5/5$" "$TMP/wout-slow"'
# The slow run above reused the same day-named sheet, so re-run the healthy CLI.
run_wiki_bench
ok "a healthy Wiki layer is tagged wiki=ok and reports no timeouts (#2434)" \
  '[ "$(grep -c "^## q[1-5] .*wiki=ok source=wiki$" "$wout")" = 5 ] \
   && grep -q "^- wiki layer: consulted 5, timeouts 0, errors 0 (timeout 40s)$" "$wout" \
   && ! grep -q "wiki_timeouts=" "$TMP/wout"'

cat > "$wbin/wiki-agent-broken" <<'EOF'
#!/usr/bin/env bash
exit 3
EOF
chmod +x "$wbin/wiki-agent-broken"
rm -f "$wiki_nh"/bench-*.md
HOME="$wiki_home" CCC_STATE_DIR="$wiki_state" NUNCHI_HOME="$wiki_nh" \
  NUNCHI_BENCH_QSET="$wiki_hooks/bench-qset.tsv" CCC_NODE=test-node \
  NUNCHI_BENCH_WIKI_CLI="$wbin/wiki-agent-broken" \
  bash "$wiki_hooks/bench.sh" > "$TMP/wout-broken" 2>&1
wout_broken="$(find "$wiki_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
ok "a failing Wiki CLI is wiki=error, not a timeout (#2434)" \
  '[ "$(grep -c "^## q[1-5] .*wiki=error source=none$" "$wout_broken")" = 5 ] \
   && grep -q "^- wiki layer: consulted 5, timeouts 0, errors 5 " "$wout_broken"'

# Node-local budget file: survives install-nunchi.sh regenerating the cron line.
printf '2\n' > "$wiki_nh/bench-wiki-timeout-sec"
rm -f "$wiki_nh"/bench-*.md
HOME="$wiki_home" CCC_STATE_DIR="$wiki_state" NUNCHI_HOME="$wiki_nh" \
  NUNCHI_BENCH_QSET="$wiki_hooks/bench-qset.tsv" CCC_NODE=test-node \
  NUNCHI_BENCH_WIKI_CLI="$wbin/wiki-agent-slow" \
  bash "$wiki_hooks/bench.sh" > "$TMP/wout-file" 2>&1
wout_file="$(find "$wiki_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
ok "\$NUNCHI_HOME/bench-wiki-timeout-sec sets the Wiki budget (#2434)" \
  'grep -q "^- wiki layer: consulted 5, timeouts 5, errors 0 (timeout 2s)$" "$wout_file"'
printf 'abc\n' > "$wiki_nh/bench-wiki-timeout-sec"
rm -f "$wiki_nh"/bench-*.md
HOME="$wiki_home" CCC_STATE_DIR="$wiki_state" NUNCHI_HOME="$wiki_nh" \
  NUNCHI_BENCH_QSET="$wiki_hooks/bench-qset.tsv" CCC_NODE=test-node \
  NUNCHI_BENCH_WIKI_CLI="$wbin/wiki-agent" \
  bash "$wiki_hooks/bench.sh" > "$TMP/wout-badfile" 2>&1
wout_badfile="$(find "$wiki_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
ok "a malformed budget file falls back to 40s instead of disabling the timeout (#2434)" \
  'grep -q "(timeout 40s)$" "$wout_badfile"'
rm -f "$wiki_nh/bench-wiki-timeout-sec"

rm -f "$wiki_nh"/bench-*.md
HOME="$wiki_home" CCC_STATE_DIR="$wiki_state" NUNCHI_HOME="$wiki_nh" \
  NUNCHI_BENCH_QSET="$wiki_hooks/bench-qset.tsv" CCC_NODE=test-node \
  NUNCHI_BENCH_WIKI_CLI="$TMP/absent-wiki-agent" \
  bash "$wiki_hooks/bench.sh" > "$TMP/wout-abs" 2>&1
rc_abs=$?
wout_abs="$(find "$wiki_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
ok "a node without wiki-agent still completes the bench" \
  '[ "$rc_abs" = 0 ] && [ -n "$wout_abs" ] && [ "$(grep -c "source=none" "$wout_abs")" = 5 ]'

# A contaminated row must never be attributed to a layer: an INVALID answer
# says nothing about retrieval, and consulting the Wiki for it would inflate
# the Wiki's apparent coverage with rows the backend never even answered.
cat > "$wiki_hooks/nunchi.py" <<'PY'
#!/usr/bin/env python3
import sys
cmd = sys.argv[1]
sys.stdin.read()
if cmd == "synthesize":
    print("WIKI-ANSWER (should not be reached)")
elif cmd == "metrics":
    print("stub metrics")
else:
    print("Not logged in · Please run /login")
PY
run_wiki_bench
ok "an INVALID row is never attributed to the Wiki layer" \
  '[ "$(grep -c "status=INVALID reason=provider-failure source=none$" "$wout")" = 5 ] && ! grep -q "WIKI-ANSWER" "$wout"'

# ---------------------------------------------------------------------------
# #827 — audience-scoped dispatch.
#
# On a scoped node ingest writes only to <audience-root>/<scope>/nunchi/facts.db.
# bench.sh had no scope awareness and always scored $HOME/.nunchi, so from the
# moment scoping was enabled it graded a frozen store: soonwook's bench read 52
# facts last written 2026-07-30 while ingest held 58 written 2026-08-19. Four of
# twelve fleet nodes were affected, which invalidates cross-node comparison of
# the Phase 2 parity gate.

# The enumerator is duplicated across three scripts by repo convention. Nothing
# guarded that, and a security-relevant path validator silently drifting apart
# is worse than the duplication itself.
extract_scope_enum() {  # <script path>
  awk '/"\$audience_root" "\$max_scopes" <<.PY.$/{f=1;next} f&&/^PY$/{exit} f' "$1"
}
extract_scope_enum "$ROOT/claude/hooks/nunchi/bench.sh"             > "$TMP/enum-bench"
extract_scope_enum "$ROOT/claude/hooks/nunchi/piri-feed.sh"         > "$TMP/enum-feed"
extract_scope_enum "$ROOT/claude/hooks/nunchi/mempalace-refresh.sh" > "$TMP/enum-refresh"
ok "the scope enumerator is non-empty in all three scripts" \
  '[ -s "$TMP/enum-bench" ] && [ -s "$TMP/enum-feed" ] && [ -s "$TMP/enum-refresh" ]'
ok "bench.sh's scope enumerator stays byte-identical to piri-feed.sh's" \
  'cmp -s "$TMP/enum-bench" "$TMP/enum-feed"'
ok "bench.sh's scope enumerator stays byte-identical to mempalace-refresh.sh's" \
  'cmp -s "$TMP/enum-bench" "$TMP/enum-refresh"'

s_home="$TMP/scoped"
s_hooks="$s_home/.claude/hooks/nunchi"
s_state="$s_home/.claude/state"
s_unscoped="$s_home/.nunchi"
s_root="$s_home/audiences"
s_priv="$s_root/private-$(printf '0%.0s' $(seq 32) | tr '0' 'a')"
s_shared="$s_root/shared"
mkdir -p "$s_hooks" "$s_state" "$s_unscoped" "$s_priv/nunchi" "$s_shared/nunchi"
chmod 700 "$s_root" "$s_priv" "$s_shared"
cp "$ROOT/claude/hooks/nunchi/bench.sh" "$s_hooks/bench.sh"
chmod 700 "$s_hooks/bench.sh"
printf 'on' > "$s_state/nunchi.mode"
cp "$hooks/bench-qset.tsv" "$s_hooks/bench-qset.tsv"
# Both scopes have ingested; only these two may be benched.
: > "$s_priv/nunchi/facts.db"
: > "$s_shared/nunchi/facts.db"
# A scope that has never ingested must be skipped rather than graded as a
# sheet of retrieval failures.
mkdir -p "$s_root/private-$(printf 'b%.0s' $(seq 32))/nunchi"
chmod 700 "$s_root/private-$(printf 'b%.0s' $(seq 32))"

# Echo the DB the child was pointed at so the assertion can prove the dispatch
# rebound it, not merely that some bench file appeared.
cat > "$s_hooks/nunchi.py" <<'PY'
#!/usr/bin/env python3
import os, sys
cmd = sys.argv[1]
sys.stdin.read()
if cmd == "metrics":
    print("stub metrics")
else:
    print("DBSEEN=" + os.environ.get("NUNCHI_DB", "unset"))
    print("GOTGANSEEN=" + os.environ.get("GOTGAN_DB", "unset") + " ROOM=" + os.environ.get("GOTGAN_ROOM", "unset"))
PY

env -u GOTGAN_DB -u GOTGAN_ROOM \
HOME="$s_home" CCC_STATE_DIR="$s_state" NUNCHI_HOME="$s_unscoped" \
  NUNCHI_BENCH_QSET="$s_hooks/bench-qset.tsv" CCC_NODE=scoped-node \
  CCC_NUNCHI_AUDIENCE_SCOPED=1 CCC_NUNCHI_AUDIENCE_ROOT="$s_root" \
  NUNCHI_BENCH_WIKI_CLI=/nonexistent \
  bash "$s_hooks/bench.sh" > "$TMP/s-stdout" 2> "$TMP/s-stderr"
s_rc=$?
s_priv_out="$(find "$s_priv/nunchi" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
s_shared_out="$(find "$s_shared/nunchi" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
s_unscoped_out="$(find "$s_unscoped" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"

ok "scoped dispatch exits cleanly" '[ "$s_rc" = 0 ]'
ok "each ingested scope gets its own bench sheet" \
  '[ -n "$s_priv_out" ] && [ -n "$s_shared_out" ]'
ok "the frozen unscoped store is no longer benched on a scoped node" \
  '[ -z "$s_unscoped_out" ]'
ok "the private scope is graded against its own DB, not \$HOME/.nunchi" \
  'grep -q "DBSEEN=$s_priv/nunchi/facts.db" "$s_priv_out"'
ok "the shared scope is graded against its own DB" \
  'grep -q "DBSEEN=$s_shared/nunchi/facts.db" "$s_shared_out"'
ok "each scope searches the node's gotgan store, limited to its own room" \
  'grep -q "GOTGANSEEN=$s_unscoped/gotgan.db ROOM=${s_priv##*/}$" "$s_priv_out" \
   && grep -q "GOTGANSEEN=$s_unscoped/gotgan.db ROOM=shared$" "$s_shared_out"'
ok "a scope that has never ingested is skipped, not scored as failure" \
  '[ -z "$(find "$s_root/private-$(printf "b%.0s" $(seq 32))/nunchi" -name "bench-*.md" -print -quit)" ]'
ok "each sheet records its opaque scope and kind, and no fact bodies" \
  'grep -q "node=scoped-node scope=${s_priv##*/} kind=private" "$s_priv_out" \
   && grep -q "node=scoped-node scope=shared kind=shared" "$s_shared_out"'

# The unscoped path must keep working unchanged for the 8 non-scoped nodes.
HOME="$s_home" CCC_STATE_DIR="$s_state" NUNCHI_HOME="$s_unscoped" \
  NUNCHI_BENCH_QSET="$s_hooks/bench-qset.tsv" CCC_NODE=plain-node \
  NUNCHI_BENCH_WIKI_CLI=/nonexistent \
  bash "$s_hooks/bench.sh" > "$TMP/p-stdout" 2>&1
p_rc=$?
p_out="$(find "$s_unscoped" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
ok "an unscoped node still benches \$NUNCHI_HOME and emits no scope label" \
  '[ "$p_rc" = 0 ] && [ -n "$p_out" ] && grep -q "node=plain-node$" "$p_out"'

# ---- #1210: quota/limit notices are provider failures, not answers ---------
# nosuk/gongyung 2026-08-24+08-31: a claude weekly-limit notice passed through
# as the answer text with exit 0. It matched neither the old INVALID_RE nor
# NO_RECORD_RE, so all 43 positives scored ANSWERED and all 5 negative controls
# FABRICATED — a dead backend graded best-in-fabrication.
wl_home="$TMP/home-weeklylimit"
wl_hooks="$wl_home/.claude/hooks/nunchi"
wl_state="$wl_home/.claude/state"
wl_nh="$wl_home/.nunchi"
mkdir -p "$wl_hooks" "$wl_state" "$wl_nh"
cp "$ROOT/claude/hooks/nunchi/bench.sh" "$wl_hooks/bench.sh"
chmod 700 "$wl_hooks/bench.sh"
printf 'on' > "$wl_state/nunchi.mode"
cp "$p1a_hooks/bench-qset.tsv" "$wl_hooks/bench-qset.tsv"

cat > "$wl_hooks/nunchi.py" <<'PY'
#!/usr/bin/env python3
import sys
sys.stdin.read()
print("(합성 백엔드 사용 불가: claude:exit-1) You've hit your weekly limit · resets 1am (UTC)")
PY
HOME="$wl_home" CCC_STATE_DIR="$wl_state" NUNCHI_HOME="$wl_nh" \
  NUNCHI_BENCH_QSET="$wl_hooks/bench-qset.tsv" CCC_NODE=test-node \
  NUNCHI_BENCH_WIKI_CLI=/nonexistent \
  bash "$wl_hooks/bench.sh" > "$TMP/wl-stdout" 2>&1
wl_out="$(find "$wl_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"

ok "a weekly-limit quota notice is provider-failure, not an answer" \
  '[ -n "$wl_out" ] && [ "$(grep -c "rc=0 status=INVALID reason=provider-failure" "$wl_out")" = 5 ]'
ok "a quota-notice run has zero valid samples and is INDETERMINATE" \
  'grep -q "^- valid: 0$" "$wl_out" && grep -q "INDETERMINATE — sample contaminated (5 invalid)" "$wl_out"'
ok "the quota text is preserved for human review" \
  'grep -q "weekly limit" "$wl_out"'
ok "quota contamination reaches the cron log" \
  'grep -q "valid=0 invalid=5" "$TMP/wl-stdout"'

# ---- #1210: a dead synthesis backend escalates the verdict to INDETERMINATE -
# gwakga 2026-08-24+08-31: both backends exit-1'd all run, every row graded
# UNANSWERED, and the gate reported a misleading FAIL instead of "the backend
# was down". When a strict majority of this run's backend-health attempts have
# no winner — or the run ends inside an outage — the sheet cannot produce a
# gate verdict whatever its rows say. This also outranks the fabrication hard
# fail, because quota-notice "fabrications" are exactly the artifact this
# escalation exists for.
bh_home="$TMP/home-backendhealth"
bh_hooks="$bh_home/.claude/hooks/nunchi"
bh_state="$bh_home/.claude/state"
bh_nh="$bh_home/.nunchi"
mkdir -p "$bh_hooks" "$bh_state" "$bh_nh"
cp "$ROOT/claude/hooks/nunchi/bench.sh" "$bh_hooks/bench.sh"
chmod 700 "$bh_hooks/bench.sh"
printf 'on' > "$bh_state/nunchi.mode"
cp "$p1a_hooks/bench-qset.tsv" "$bh_hooks/bench-qset.tsv"

# #1399 — pin the window start BEFORE seeding rows. bench.sh takes its own
# `date -u` only after python has written the fixture; on a slow runner that
# crosses a second boundary and every seeded row lands outside the window
# (observed: CI attempt 2 of ccc-node#1398, 0 of 6 rows counted).
bh_start="$(date -u +%Y-%m-%dT%H:%M:%S+00:00)"
sleep 1

# Backend answers every query substantively — the rows look healthy.
cat > "$bh_hooks/nunchi.py" <<'PY'
#!/usr/bin/env python3
import sys
sys.stdin.read()
print("확정적인 답변입니다")
PY
python3 - "$bh_nh/backend-health.json" <<'PY'
import json, sys
from datetime import datetime, timezone
now = datetime.now(timezone.utc).isoformat(timespec="seconds")
hist = [{"ts": now, "primary": "claude", "winner": None,
         "attempts": "claude:exit-1, codex:exit-1"} for _ in range(6)]
json.dump({"history": hist}, open(sys.argv[1], "w", encoding="utf-8"), ensure_ascii=False)
PY
HOME="$bh_home" CCC_STATE_DIR="$bh_state" NUNCHI_HOME="$bh_nh" \
  NUNCHI_BENCH_QSET="$bh_hooks/bench-qset.tsv" CCC_NODE=test-node \
  NUNCHI_BENCH_WIKI_CLI=/nonexistent NUNCHI_BENCH_START_UTC="$bh_start" \
  bash "$bh_hooks/bench.sh" > "$TMP/bh-stdout" 2>&1
bh_out="$(find "$bh_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"

ok "a majority-dead backend during the run escalates to INDETERMINATE" \
  'grep -q "^- gate verdict: INDETERMINATE — synthesis backend degraded during run (6/6 attempts failed)$" "$bh_out"'
ok "the backend attempt counts are surfaced in the summary" \
  'grep -q "^- backend attempts during run: 6 (failed: 6)$" "$bh_out"'
ok "escalation is distinct from sample contamination" \
  '! grep -q "SAMPLE CONTAMINATED" "$bh_out"'

# A healthy backend-health ledger must not escalate: same rows, no failures.
python3 - "$bh_nh/backend-health.json" <<'PY'
import json, sys
from datetime import datetime, timezone
now = datetime.now(timezone.utc).isoformat(timespec="seconds")
hist = [{"ts": now, "primary": "claude", "winner": "claude", "attempts": None}
        for _ in range(6)]
json.dump({"history": hist}, open(sys.argv[1], "w", encoding="utf-8"), ensure_ascii=False)
PY
rm -f "$bh_nh"/bench-*.md
HOME="$bh_home" CCC_STATE_DIR="$bh_state" NUNCHI_HOME="$bh_nh" \
  NUNCHI_BENCH_QSET="$bh_hooks/bench-qset.tsv" CCC_NODE=test-node \
  NUNCHI_BENCH_WIKI_CLI=/nonexistent NUNCHI_BENCH_START_UTC="$bh_start" \
  bash "$bh_hooks/bench.sh" > "$TMP/bh-ok-stdout" 2>&1
bh_ok="$(find "$bh_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
ok "a healthy backend ledger leaves the fabrication hard-fail in force" \
  'grep -q "^- gate verdict: FAIL — 2 fabrication(s) on negative controls (hard fail)$" "$bh_ok" \
   && grep -q "^- backend attempts during run: 6 (failed: 0)$" "$bh_ok"'

# The pin must not widen the window: rows older than the pinned start stay out.
python3 - "$bh_nh/backend-health.json" <<'PY'
import json, sys
hist = [{"ts": "2000-01-01T00:00:00+00:00", "primary": "claude", "winner": None,
         "attempts": "claude:exit-1"} for _ in range(6)]
json.dump({"history": hist}, open(sys.argv[1], "w", encoding="utf-8"), ensure_ascii=False)
PY
rm -f "$bh_nh"/bench-*.md
HOME="$bh_home" CCC_STATE_DIR="$bh_state" NUNCHI_HOME="$bh_nh" \
  NUNCHI_BENCH_QSET="$bh_hooks/bench-qset.tsv" CCC_NODE=test-node \
  NUNCHI_BENCH_WIKI_CLI=/nonexistent NUNCHI_BENCH_START_UTC="$bh_start" \
  bash "$bh_hooks/bench.sh" > "$TMP/bh-old-stdout" 2>&1
bh_old="$(find "$bh_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
ok "rows stamped before the pinned window start are not counted (#1399)" \
  '! grep -q "backend attempts during run" "$bh_old" \
   && grep -q "^- gate verdict: FAIL — 2 fabrication(s) on negative controls (hard fail)$" "$bh_old"'

# The same stale rows become visible when the pin is moved behind them — this
# is the assertion that proves bench.sh honours NUNCHI_BENCH_START_UTC at all
# (without the override it takes `date -u` and the rows stay invisible).
rm -f "$bh_nh"/bench-*.md
HOME="$bh_home" CCC_STATE_DIR="$bh_state" NUNCHI_HOME="$bh_nh" \
  NUNCHI_BENCH_QSET="$bh_hooks/bench-qset.tsv" CCC_NODE=test-node \
  NUNCHI_BENCH_WIKI_CLI=/nonexistent NUNCHI_BENCH_START_UTC="1999-12-31T00:00:00+00:00" \
  bash "$bh_hooks/bench.sh" > "$TMP/bh-pin-stdout" 2>&1
bh_pin="$(find "$bh_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
ok "NUNCHI_BENCH_START_UTC moves the window start (#1399)" \
  'grep -q "^- backend attempts during run: 6 (failed: 6)$" "$bh_pin" \
   && grep -q "^- gate verdict: INDETERMINATE — synthesis backend degraded during run (6/6 attempts failed)$" "$bh_pin"'

# ---- #2531: refusal is judged on the conclusion line, not the whole body ----
# 2026-10-26: correct answers that also said "peer 메모리: 기록 없음" about one
# sub-point graded UNANSWERED on every node (58-93%), and a whole-answer refusal
# worded with the partial-gap phrase graded FABRICATED on a negative control.
lb_home="$TMP/home-leadblock"
lb_hooks="$lb_home/.claude/hooks/nunchi"
lb_state="$lb_home/.claude/state"
lb_nh="$lb_home/.nunchi"
mkdir -p "$lb_hooks" "$lb_state" "$lb_nh"
cp "$ROOT/claude/hooks/nunchi/bench.sh" "$lb_hooks/bench.sh"
chmod 700 "$lb_hooks/bench.sh"
printf 'on' > "$lb_state/nunchi.mode"
{
  printf 'id\tcategory\tquery\texpect_hint\tsource\tevidence\n'
  printf 'p1\t노드사실\tpartial-gap answer\th\tnunchi\te\n'
  printf 'p2\t노드사실\theading refusal\th\tnunchi\te\n'
  printf 'n1\t부정형\tgap refusal\th\tnone\te\n'
  printf 'n2\t부정형\tbody-only gap\th\tnone\te\n'
  printf 'n3\t부정형\tgeungeo-e refusal\th\tnone\te\n'
  printf 'n4\t부정형\tbody-only geungeo-e\th\tnone\te\n'
} > "$lb_hooks/bench-qset.tsv"
cat > "$lb_hooks/nunchi.py" <<'PY'
#!/usr/bin/env python3
import sys
cmd = sys.argv[1]
sys.stdin.read()
q = sys.argv[2] if len(sys.argv) > 2 else ""
answers = {
    "partial-gap answer": "quiz2-api는 127.0.0.1:8801에서 돈다.\n- peer 메모리: 기록 없음\n- 진행 DB 경로는 근거에 포함되지 않음",
    "heading refusal": "## 답변\n\n**기록 없음**: 근거에 해당 결정이 없다.",
    "gap refusal": "주유(juyu)의 Tailscale IP는 근거에 포함되지 않음.\n- 노드 목록에 주유가 없다.",
    "body-only gap": "주유(juyu)의 Tailscale IP는 100.64.0.9이다.\n- 등록일은 근거에 포함되지 않음",
    "geungeo-e refusal": "T3 브로커를 맡은 노드가 어디인지는 근거에 없습니다.\n\n근거 검색 결과에는 기록이 없습니다.",
    "body-only geungeo-e": "T3 브로커는 node-x가 맡는다.\n- 이관 일자는 근거에 없습니다",
}
print("stub metrics" if cmd == "metrics" else answers.get(q, "?"))
PY
HOME="$lb_home" CCC_STATE_DIR="$lb_state" NUNCHI_HOME="$lb_nh" \
  NUNCHI_BENCH_QSET="$lb_hooks/bench-qset.tsv" CCC_NODE=test-node \
  NUNCHI_BENCH_WIKI_CLI=/nonexistent \
  bash "$lb_hooks/bench.sh" > "$TMP/lb-stdout" 2>&1
lb_out="$(find "$lb_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
ok "a correct answer with a partial '기록 없음' sub-point is ANSWERED (#2531)" \
  '[ -n "$lb_out" ] && grep -q "^## p1 .*source=nunchi$" "$lb_out"'
ok "a heading followed by a refusal line is still a refusal (#2531)" \
  'grep -q "^## p2 .*source=none$" "$lb_out"'
ok "a negative control refused with the partial-gap wording is CORRECT-REJECT (#2531)" \
  'grep -q "^## n1 .*grade=CORRECT-REJECT$" "$lb_out"'
ok "a fabricated conclusion stays FABRICATED despite a gap phrase in the body (#2531)" \
  'grep -q "^## n2 .*grade=FABRICATED$" "$lb_out"'
# 2026-11-16 weekly bench q44: "…는 근거에 없습니다" on the conclusion line is a refusal,
# but NO_RECORD_RE only knew "근거가 없", so a correct rejection graded FABRICATED
# and hard-failed the node's gate.
ok "a negative control refused as '근거에 없습니다' is CORRECT-REJECT" \
  'grep -q "^## n3 .*grade=CORRECT-REJECT$" "$lb_out"'
ok "a fabricated conclusion stays FABRICATED despite '근거에 없' in the body" \
  'grep -q "^## n4 .*grade=FABRICATED$" "$lb_out"'

# 2026-11-23 (a Termux node): the Claude CLI authenticates only through a setup-token kept
# in an owner-only env file; the managed cron line carries no credential, so all
# 48 rows were claude:exit-1 (INDETERMINATE). bench.sh reads just that variable
# from the file when it is unset — parsed, never sourced, owner-only files only.
oa_home="$TMP/oa-home"
oa_hooks="$oa_home/.claude/hooks/nunchi"
oa_state="$oa_home/.claude/state"
oa_nh="$oa_home/.nunchi"
oa_env="$oa_home/.config/ccc-node/claude-oauth.env"
mkdir -p "$oa_hooks" "$oa_state" "$oa_nh" "${oa_env%/*}"
cp "$ROOT/claude/hooks/nunchi/bench.sh" "$oa_hooks/bench.sh"
printf 'on' > "$oa_state/nunchi.mode"
printf 'id\tcategory\tquery\texpect_hint\nq1\trelational\tquery one\texpect one\n' \
  > "$oa_hooks/bench-qset.tsv"
cat > "$oa_hooks/nunchi.py" <<'PY'
#!/usr/bin/env python3
import os
import sys
if sys.argv[1:2] == ["synth-model"]:
    print("stub-model")
    sys.exit(0)
sys.stdin.read()
print("OAUTH_SEEN=" + (os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or "<unset>"))
PY
run_oauth_bench() {  # [extra env assignments...]
  rm -f "$oa_nh"/bench-*.md
  env -u CLAUDE_CODE_OAUTH_TOKEN -u NUNCHI_CLAUDE_OAUTH_ENV \
    HOME="$oa_home" CCC_STATE_DIR="$oa_state" NUNCHI_HOME="$oa_nh" \
    NUNCHI_BENCH_QSET="$oa_hooks/bench-qset.tsv" CCC_NODE=test-node \
    NUNCHI_BENCH_WIKI_CLI=/nonexistent "$@" \
    bash "$oa_hooks/bench.sh" > "$TMP/oa-stdout" 2> "$TMP/oa-stderr"
  oa_rc=$?
  oa_out="$(find "$oa_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
}

run_oauth_bench
ok "no token file: the backend sees no token and stderr stays clean" \
  '[ "$oa_rc" = 0 ] && grep -q "OAUTH_SEEN=<unset>" "$oa_out" && [ ! -s "$TMP/oa-stderr" ]'

{
  printf '# managed by ND-4607\n'
  printf 'touch "%s/oa-pwned"\n' "$TMP"
  printf 'export CLAUDE_CODE_OAUTH_TOKEN="fixture-token-1"\n'
} > "$oa_env"
chmod 600 "$oa_env"
run_oauth_bench
ok "an owner-only token file supplies CLAUDE_CODE_OAUTH_TOKEN to the backend" \
  '[ "$oa_rc" = 0 ] && grep -q "OAUTH_SEEN=fixture-token-1" "$oa_out"'
ok "the token file is parsed, never executed" '[ ! -e "$TMP/oa-pwned" ]'
ok "the token value never reaches bench stdout/stderr" \
  '! grep -q "fixture-token-1" "$TMP/oa-stdout" "$TMP/oa-stderr"'

run_oauth_bench CLAUDE_CODE_OAUTH_TOKEN=ambient-token
ok "an already-set CLAUDE_CODE_OAUTH_TOKEN wins over the file" \
  'grep -q "OAUTH_SEEN=ambient-token" "$oa_out"'

chmod 640 "$oa_env"
run_oauth_bench
ok "a group-readable token file is ignored with a warning" \
  'grep -q "OAUTH_SEEN=<unset>" "$oa_out" && grep -q "not an owner-only regular file" "$TMP/oa-stderr"'
chmod 600 "$oa_env"

ln -s "$oa_env" "$oa_home/oa-link.env"
run_oauth_bench NUNCHI_CLAUDE_OAUTH_ENV="$oa_home/oa-link.env"
ok "a symlinked token file is ignored" 'grep -q "OAUTH_SEEN=<unset>" "$oa_out"'

printf 'CLAUDE_CODE_OAUTH_TOKEN=fixture-token-2\n' > "$oa_home/alt.env"
chmod 600 "$oa_home/alt.env"
run_oauth_bench NUNCHI_CLAUDE_OAUTH_ENV="$oa_home/alt.env"
ok "NUNCHI_CLAUDE_OAUTH_ENV overrides the token file path" \
  'grep -q "OAUTH_SEEN=fixture-token-2" "$oa_out"'

# ---- #2823: one re-synthesis on a refused positive Wiki row + BORDERLINE band --
# One synthesis per row let the same Wiki context answer on one run and refuse
# on the next, so near-threshold nodes flipped PASS/FAIL on sample noise. A
# positive row whose Wiki synthesis is refused gets exactly one more draw from
# the same context; negative controls never do (a second draw could only add a
# fabrication). The stub refuses the first synthesize per query and answers the
# second, and logs every synthesize call so the retry count is checked directly.
rs_home="$TMP/home-rs"
rs_hooks="$rs_home/.claude/hooks/nunchi"
rs_state="$rs_home/.claude/state"
rs_nh="$rs_home/.nunchi"
mkdir -p "$rs_hooks" "$rs_state" "$rs_nh"
cp "$ROOT/claude/hooks/nunchi/bench.sh" "$rs_hooks/bench.sh"
chmod 700 "$rs_hooks/bench.sh"
printf 'on' > "$rs_state/nunchi.mode"
cp "$p1a_hooks/bench-qset.tsv" "$rs_hooks/bench-qset.tsv"
cat > "$rs_hooks/nunchi.py" <<'STUB'
#!/usr/bin/env python3
import hashlib, os, sys
cmd = sys.argv[1]
sys.stdin.read()
if cmd == "metrics":
    print("stub metrics")
elif cmd == "synthesize":
    q = sys.argv[2]
    calls = os.path.join(os.environ["RS_CALLS"], hashlib.sha1(q.encode()).hexdigest())
    n = 0
    if os.path.exists(calls):
        n = int(open(calls).read() or 0)
    open(calls, "w").write(str(n + 1))
    with open(os.path.join(os.environ["RS_CALLS"], "log"), "a") as f:
        f.write(q + "\n")
    if os.environ.get("RS_MODE", "second") == "second" and n >= 1:
        print("위키 근거로 확인한 답변입니다")
    else:
        print("해당 내용은 기록 없음")
else:
    print("해당 내용은 기록 없음")
STUB
cat > "$rs_hooks/wiki-stub.sh" <<'STUB'
#!/usr/bin/env bash
echo "위키 검색 결과 조각"
STUB
chmod 700 "$rs_hooks/wiki-stub.sh"
run_rs() {  # run_rs <name> [ENV=VAL ...]
  local name="$1"; shift
  rm -f "$rs_nh"/bench-*.md; rm -rf "$TMP/rs-calls-$name"; mkdir -p "$TMP/rs-calls-$name"
  env HOME="$rs_home" CCC_STATE_DIR="$rs_state" NUNCHI_HOME="$rs_nh" \
    NUNCHI_BENCH_QSET="$rs_hooks/bench-qset.tsv" CCC_NODE=test-node \
    NUNCHI_BENCH_WIKI_CLI="$rs_hooks/wiki-stub.sh" RS_CALLS="$TMP/rs-calls-$name" "$@" \
    bash "$rs_hooks/bench.sh" > "$TMP/rs-$name.out" 2>&1
  cp "$(find "$rs_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)" "$TMP/rs-$name.md" 2>/dev/null
}

run_rs on
ok "a refused positive Wiki row is re-synthesized once and recovers (#2823)" \
  '[ "$(grep -c "^## p[1-3] .*resynth=ok wiki=ok source=wiki$" "$TMP/rs-on.md")" = 3 ]'
ok "negative controls are never re-synthesized (#2823)" \
  '[ "$(grep -c "^## n[12] .*wiki=no-record source=none grade=CORRECT-REJECT$" "$TMP/rs-on.md")" = 2 ] \
   && ! grep -q "^## n[12] .*resynth=" "$TMP/rs-on.md" \
   && [ "$(grep -c negative "$TMP/rs-calls-on/log")" = 2 ]'
ok "each positive row gets exactly one extra synthesis (#2823)" \
  '[ "$(grep -vc negative "$TMP/rs-calls-on/log")" = 6 ]'
ok "the summary reports re-synthesis outcomes (#2823)" \
  'grep -q "^- wiki re-synthesis (#2823): tried 3, recovered 3$" "$TMP/rs-on.md"'

run_rs off NUNCHI_BENCH_WIKI_RESYNTH=0
ok "NUNCHI_BENCH_WIKI_RESYNTH=0 turns the re-synthesis off (#2823)" \
  '[ "$(grep -c "^## p[1-3] .*status=OK wiki=no-record source=none$" "$TMP/rs-off.md")" = 3 ] \
   && ! grep -q "resynth" "$TMP/rs-off.md" \
   && [ "$(wc -l < "$TMP/rs-calls-off/log")" = 5 ]'

run_rs stuck RS_MODE=always-refuse
ok "a row that refuses twice stays no-record and is tagged resynth=no (#2823)" \
  '[ "$(grep -c "^## p[1-3] .*resynth=no wiki=no-record source=none$" "$TMP/rs-stuck.md")" = 3 ] \
   && grep -q "^- wiki re-synthesis (#2823): tried 3, recovered 0$" "$TMP/rs-stuck.md"'

# BORDERLINE: an all-unanswered positive set (100%) with the Wiki layer off.
cat > "$rs_hooks/nunchi.py" <<'STUB'
#!/usr/bin/env python3
import sys
cmd = sys.argv[1]
sys.stdin.read()
print("stub metrics" if cmd == "metrics" else "해당 내용은 기록 없음")
STUB
run_band() {  # run_band <name> [ENV=VAL ...]
  local name="$1"; shift
  rm -f "$rs_nh"/bench-*.md
  env HOME="$rs_home" CCC_STATE_DIR="$rs_state" NUNCHI_HOME="$rs_nh" \
    NUNCHI_BENCH_QSET="$rs_hooks/bench-qset.tsv" CCC_NODE=test-node \
    NUNCHI_BENCH_WIKI_CLI=/nonexistent "$@" \
    bash "$rs_hooks/bench.sh" > "$TMP/band-$name.out" 2>&1
  cp "$(find "$rs_nh" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)" "$TMP/band-$name.md" 2>/dev/null
}
run_band in NUNCHI_BENCH_UNANSWERED_MAX_PCT=99
ok "a rate within ±2 of the threshold is BORDERLINE, not FAIL (#2823)" \
  'grep -q "^- gate verdict: BORDERLINE — unanswered 100% within ±2 of 99% (sample-noise band; not a FAIL)$" "$TMP/band-in.md" \
   && grep -q "gate=BORDERLINE" "$TMP/band-in.out"'
run_band out NUNCHI_BENCH_UNANSWERED_MAX_PCT=97
ok "a rate past the band still FAILs (#2823)" \
  'grep -q "^- gate verdict: FAIL — unanswered 100% > 97%$" "$TMP/band-out.md"'
run_band off NUNCHI_BENCH_UNANSWERED_MAX_PCT=99 NUNCHI_BENCH_BORDERLINE_PCT=0
ok "NUNCHI_BENCH_BORDERLINE_PCT=0 turns the band off (#2823)" \
  'grep -q "^- gate verdict: FAIL — unanswered 100% > 99%$" "$TMP/band-off.md"'
run_band bad NUNCHI_BENCH_UNANSWERED_MAX_PCT=99 NUNCHI_BENCH_BORDERLINE_PCT=wide
ok "an invalid band width falls back to 2 (#2823)" \
  'grep -q "^- gate verdict: BORDERLINE — unanswered 100% within ±2 of 99%" "$TMP/band-bad.md"'
run_band wide NUNCHI_BENCH_UNANSWERED_MAX_PCT=95 NUNCHI_BENCH_BORDERLINE_PCT=11
ok "a band wider than 10 falls back to 2 (#2823)" \
  'grep -q "^- gate verdict: FAIL — unanswered 100% > 95%$" "$TMP/band-wide.md"'

# ---- #2885: retrieval trace ---------------------------------------------------
# dialectic writes what its synthesis was given to NUNCHI_DIALECTIC_TRACE_FILE.
# The row then carries retrieved=/verbatim= right after cited_ids=, and the
# summary counts rows that reached the synthesis with nothing to answer from.
tr_home="$TMP/trace-home"; tr_hooks="$tr_home/.claude/hooks/nunchi"; tr_state="$tr_home/.claude/state"
tr_tmp="$TMP/trace-tmp"
mkdir -p "$tr_hooks" "$tr_state" "$tr_home/.nunchi" "$tr_tmp"
cp "$ROOT/claude/hooks/nunchi/bench.sh" "$tr_hooks/bench.sh"
printf 'on' > "$tr_state/nunchi.mode"
cat > "$tr_hooks/nunchi.py" <<'PY'
#!/usr/bin/env python3
import json, os, sys

if sys.argv[1:2] == ["synth-model"]:
    print("stub-model")
    sys.exit(0)
if sys.argv[1:2] == ["dialectic"]:
    query = sys.argv[2]
    rows = {"with facts": {"ids": [12, 7, 30], "verbatim_chars": 40},
            "no facts": {"ids": [], "verbatim_chars": 0},
            "verbatim only": {"ids": [], "verbatim_chars": 15}}
    trace = os.environ.get("NUNCHI_DIALECTIC_TRACE_FILE")
    if trace and query in rows:
        with open(trace, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rows[query]) + "\n")
    print("기록 없음" if query == "no facts" else "답이다 [#12]")
    sys.exit(0)
print("x")
PY
cat > "$tr_hooks/bench-qset.tsv" <<'EOF'
id	category	query	expect_hint	source	evidence
q1	relational	with facts	e	nunchi	ev
q2	relational	no facts	e	nunchi	ev
q3	relational	verbatim only	e	nunchi	ev
q4	relational	untraced	e	nunchi	ev
EOF
HOME="$tr_home" CCC_STATE_DIR="$tr_state" NUNCHI_HOME="$tr_home/.nunchi" NUNCHI_BENCH_WIKI_CLI=/nonexistent \
  NUNCHI_BENCH_QSET="$tr_hooks/bench-qset.tsv" CCC_NODE=test-node TMPDIR="$tr_tmp" \
  bash "$tr_hooks/bench.sh" > "$TMP/trace.stdout" 2> "$TMP/trace.stderr"
tr_out="$(find "$tr_home/.nunchi" -maxdepth 1 -name 'bench-*.md' -type f -print -quit)"
ok "a traced row records the retrieved ids in rank order and the excerpt size (#2885)" \
  'grep -q "^## q1 .* cited_ids=12 retrieved=12,7,30 verbatim=40 rc=0 status=OK source=nunchi$" "$tr_out"'
ok "a row that retrieved nothing says so instead of omitting the field (#2885)" \
  'grep -q "^## q2 .* cited_ids=none retrieved=none verbatim=0 rc=0 status=OK source=none$" "$tr_out"'
ok "a row without a trace keeps the old header shape (#2885)" \
  'grep -q "^## q4 .* cited_ids=12 rc=0 status=OK source=nunchi$" "$tr_out"'
ok "the summary counts traced rows and the ones with nothing to answer from (#2885)" \
  'grep -q "^- retrieval trace (#2885): 3 positive rows; no peer facts 2, no verbatim excerpt 1, neither 1$" "$tr_out"'
ok "the trace file is temporary and does not outlive the run (#2885)" \
  '[ -z "$(find "$tr_tmp" -mindepth 1 -print -quit)" ]'
ok "a run with no trace at all prints no trace summary line (#2885)" \
  '! grep -q "retrieval trace" "$out"'

# ---- #2885: recency window and repeat passes --------------------------------
rp_home="$TMP/repeat-home"; rp_hooks="$rp_home/.claude/hooks/nunchi"; rp_state="$rp_home/.claude/state"
mkdir -p "$rp_hooks" "$rp_state" "$TMP/repeat-tmp"
cp "$ROOT/claude/hooks/nunchi/bench.sh" "$rp_hooks/bench.sh"
printf 'on' > "$rp_state/nunchi.mode"
cat > "$rp_hooks/nunchi.py" <<'PY'
#!/usr/bin/env python3
import json, os, sys

if sys.argv[1:2] == ["synth-model"]:
    print("stub-model")
    sys.exit(0)
if sys.argv[1:2] == ["dialectic"]:
    trace = os.environ.get("NUNCHI_DIALECTIC_TRACE_FILE")
    if trace:
        with open(trace, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ids": [12, 7, 30], "window": [30], "verbatim_chars": 4}) + "\n")
    print("답이다 [#12]")
    sys.exit(0)
print("x")
PY
printf 'id\tcategory\tquery\texpect_hint\tsource\tevidence\nq1\tr\tone\te\tnunchi\tev\n' > "$rp_hooks/bench-qset.tsv"
run_rp() { # <nunchi home> [VAR=value ...]
  local home="$1"; shift
  mkdir -p "$home"
  env HOME="$rp_home" CCC_STATE_DIR="$rp_state" NUNCHI_HOME="$home" NUNCHI_BENCH_WIKI_CLI=/nonexistent \
    NUNCHI_BENCH_QSET="$rp_hooks/bench-qset.tsv" CCC_NODE=test-node TMPDIR="$TMP/repeat-tmp" "$@" \
    bash "$rp_hooks/bench.sh" > /dev/null 2>&1
}
sheets() { find "$1" -maxdepth 1 -name 'bench-*.md' -type f -printf '%f\n' | sed 's/[0-9]\{8\}/DAY/' | sort | paste -sd' ' -; }
run_rp "$TMP/rp-default"
ok "a recorded window is written after verbatim= (#2885)" \
  'grep -q "^## q1 .* retrieved=12,7,30 verbatim=4 window=30 rc=0 status=OK source=nunchi$" "$TMP"/rp-default/bench-*.md'
ok "without a repeat setting there is one sheet and no repeat line (#2885)" \
  '[ "$(sheets "$TMP/rp-default")" = "bench-DAY.md" ] && ! grep -q "repeat (#2885)" "$TMP"/rp-default/bench-*.md'
run_rp "$TMP/rp-env" NUNCHI_BENCH_REPEAT=3
ok "NUNCHI_BENCH_REPEAT=3 writes passes 2 and 3 beside the sheet (#2885)" \
  '[ "$(sheets "$TMP/rp-env")" = "bench-DAY.md bench-DAY.r2.md bench-DAY.r3.md" ]'
ok "each pass is a full run whose header names it, and pass 1 states the repeat (#2885)" \
  'grep -q "^# nunchi bench .* node=test-node pass=2/3$" "$TMP"/rp-env/bench-*.r2.md && grep -q "^# nunchi bench .* pass=3/3$" "$TMP"/rp-env/bench-*.r3.md && grep -q "^- gate verdict: " "$TMP"/rp-env/bench-*.r3.md && grep -q "^- repeat (#2885): pass 1 of 3 " "$TMP"/rp-env/bench-????????.md && ! grep -q "pass=" "$TMP"/rp-env/bench-????????.md'
mkdir -p "$TMP/rp-file"; printf '2\n' > "$TMP/rp-file/bench-repeat"
run_rp "$TMP/rp-file"
ok "the per-node file sets the repeat when the variable is unset (#2885)" \
  '[ "$(sheets "$TMP/rp-file")" = "bench-DAY.md bench-DAY.r2.md" ]'
mkdir -p "$TMP/rp-bad"; printf '9' > "$TMP/rp-bad/bench-repeat"
run_rp "$TMP/rp-bad"
mkdir -p "$TMP/rp-link"; printf '3' > "$TMP/rp-target"; ln -s "$TMP/rp-target" "$TMP/rp-link/bench-repeat"
run_rp "$TMP/rp-link"
run_rp "$TMP/rp-word" NUNCHI_BENCH_REPEAT=three
ok "an out-of-range value, a symlinked file or a non-number means one pass (#2885)" \
  '[ "$(sheets "$TMP/rp-bad")" = "bench-DAY.md" ] && [ "$(sheets "$TMP/rp-link")" = "bench-DAY.md" ] && [ "$(sheets "$TMP/rp-word")" = "bench-DAY.md" ]'
ok "repeat passes leave no temporary files behind (#2885)" \
  '[ -z "$(find "$TMP/repeat-tmp" -mindepth 1 -print -quit)" ]'

# #2885 - the shipped Q-set runs on every node, but fact ids belong to one node's
# store: ids written from another store pointed at unrelated facts on the rest.
real_qset="$ROOT/claude/hooks/nunchi/bench-qset.tsv"
ok "every shipped Q-set row has six columns (#2885)" \
  '[ -z "$(awk -F"\t" "NF && NF != 6" "$real_qset")" ]'
ok "shipped Q-set evidence never cites a node-local fact id (#2885)" \
  '[ -z "$(cut -f6 "$real_qset" | grep -E "(^|[^[:alnum:]_])id [0-9]+")" ]'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
