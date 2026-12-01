#!/usr/bin/env bash
# bench-compare.py (ccc-node#2885): two bench sheets are paired by question id; a flip is
# split into "same retrieval" (synthesis noise) and "retrieval changed"; the sign test keeps
# a handful of flips from being read as a trend. Also covers the body-free dialectic trace
# the comparison relies on. No model call, no network, no node state.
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
N="$ROOT/claude/hooks/nunchi"
export PYTHONDONTWRITEBYTECODE=1

row() { # <id> <fields>  -> one row header plus a body
  printf '## %s (cat) — 5s %s\n- Q: question %s\n  > answer\n\n' "$1" "$2" "$1"
}
{
  # An earlier run appended the same day: must be ignored.
  printf '# nunchi bench 2026-01-01T00:00:00+09:00 node=n\n\n'
  row q1 "cited_ids=none rc=0 status=OK source=none"
  printf '## bench-summary (x)\n- queries: 1\n\n'
  printf '# nunchi bench 2026-01-01T09:00:00+09:00 node=n\n\n'
  row q1 "cited_ids=3 retrieved=3,4 verbatim=10 rc=0 status=OK source=nunchi"
  row q2 "cited_ids=none retrieved=5,6 verbatim=0 rc=0 status=OK wiki=no-record source=none"
  row q3 "cited_ids=none retrieved=7 verbatim=0 rc=0 status=OK wiki=ok source=wiki"
  row q4 "cited_ids=none rc=0 status=OK wiki=no-record source=none"
  row q5 "cited_ids=9 retrieved=9 verbatim=0 rc=0 status=OK source=nunchi"
  row q6 "cited_ids=none rc=0 status=OK wiki=no-record source=none grade=CORRECT-REJECT"
  row q7 "cited_ids=none rc=1 status=INVALID reason=exit-1 source=none"
  row q8 "cited_ids=1 retrieved=1,2 verbatim=0 rc=0 status=OK source=nunchi"
  row q9 "cited_ids=none rc=0 status=OK source=nunchi"
} > "$TMP/old.md"
{
  printf '# nunchi bench 2026-01-08T09:00:00+09:00 node=n\n\n'
  row q1 "cited_ids=none retrieved=3,4 verbatim=10 rc=0 status=OK resynth=no wiki=no-record source=none"
  row q2 "cited_ids=8 retrieved=8,5 verbatim=0 rc=0 status=OK source=nunchi"
  row q3 "cited_ids=7 retrieved=7 verbatim=0 rc=0 status=OK source=nunchi"
  row q4 "cited_ids=none retrieved=none verbatim=0 rc=0 status=OK wiki=ok source=wiki"
  row q5 "cited_ids=9 retrieved=9,11 verbatim=0 rc=0 status=OK source=nunchi"
  row q6 "cited_ids=4 rc=0 status=OK source=nunchi grade=FABRICATED"
  row q7 "cited_ids=2 rc=0 status=OK source=nunchi"
  row q8 "cited_ids=1 retrieved=1,2 verbatim=0 rc=0 status=OK source=nunchi"
  row q10 "cited_ids=none rc=0 status=OK source=none"
} > "$TMP/new.md"
printf 'id\tcategory\tquery\texpect_hint\tsource\tevidence\n' > "$TMP/qset.tsv"
for spec in q1:nunchi q2:nunchi q3:wiki q4:wiki q5:nunchi q6:none q7:nunchi q8:either; do
  printf '%s\tcat\tq\te\t%s\tev\n' "${spec%%:*}" "${spec##*:}" >> "$TMP/qset.tsv"
done

python3 "$N/bench-compare.py" "$TMP/old.md" "$TMP/new.md" --qset "$TMP/qset.tsv" --json > "$TMP/out.json" 2> "$TMP/err"
rc=$?
# Flatten the JSON into one fact per line so each assertion is a plain grep.
python3 - "$TMP/out.json" > "$TMP/facts" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
print("schema", d["schema"])
print("questions", d["questions"])
print("only_old", ",".join(d["only_old"]))
print("only_new", ",".join(d["only_new"]))
print("counts", " ".join(f"{k}={v}" for k, v in sorted(d["counts"].items())))
print("same_but_retrieval_moved", d["unchanged_with_retrieval_change"])
print("sign_test_p", d["sign_test_p"])
for r in d["changed"]:
    print("changed", r["id"], r["change"], r["old"], r["new"], r["retrieval"].replace(" ", "-"))
for r in d["expected_layer"]:
    print("layer", r["layer"], r["questions"], r["old"], r["new"])
PY
fact() { grep -qx -- "$1" "$TMP/facts"; }

ok "exits 0 with a versioned JSON document and a quiet stderr" \
  '[ "$rc" = 0 ] && [ ! -s "$TMP/err" ] && fact "schema ccc.nunchi-bench-compare.v1"'
ok "only the last run of a sheet is compared, questions are paired by id" \
  'fact "questions 8" && fact "only_old q9" && fact "only_new q10"'
ok "improved, worsened, moved, unchanged and not comparable are counted apart" \
  'fact "counts improved=2 moved=1 not-comparable=1 same=2 worsened=2"'
ok "a flip with the same retrieved ids is synthesis noise" 'fact "changed q1 worsened nunchi none same-retrieval"'
ok "a flip with different retrieved ids is a retrieval change" 'fact "changed q2 improved none nunchi retrieval-changed"'
ok "a sheet without the trace says so instead of guessing" 'fact "changed q4 improved none wiki no-trace"'
ok "answered by another layer is a move, not a gain or a loss" 'fact "changed q3 moved wiki nunchi same-retrieval"'
ok "a negative control that starts fabricating is worsened" 'fact "changed q6 worsened reject fabricated no-trace"'
ok "an invalid row on either side is not comparable" 'fact "changed q7 not-comparable invalid nunchi no-trace"'
ok "an unchanged row is not listed" '! grep -q "^changed q[58] " "$TMP/facts"'
ok "an unchanged outcome whose retrieval moved is still counted" 'fact "same_but_retrieval_moved 1"'
ok "two-sided sign test over improved vs worsened (2 vs 2 is 1.0)" 'fact "sign_test_p 1.0"'
ok "rows a layer is expected to answer are tallied on that layer" \
  'fact "layer nunchi 4 2 3" && fact "layer wiki 2 1 1"'

python3 "$N/bench-compare.py" "$TMP/old.md" "$TMP/new.md" > "$TMP/text" 2>&1
ok "the text report names the noise verdict and lists each changed question" \
  'grep -q "indistinguishable from noise" "$TMP/text" && [ "$(grep -c "^| q[0-9]" "$TMP/text")" = 6 ]'
ok "without --qset there is no expected-layer line" '! grep -q "^- expected " "$TMP/text"'

python3 - "$N/bench-compare.py" > "$TMP/sign" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("bench_compare", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
print(m.sign_test(6, 0), m.sign_test(5, 1), m.sign_test(0, 0))
PY
ok "the sign test values (6:0 is 0.03125, 5:1 is 0.21875, nothing to test is None)" \
  '[ "$(cat "$TMP/sign")" = "0.03125 0.21875 None" ]'

python3 "$N/bench-compare.py" "$TMP/old.md" "$TMP/missing.md" > /dev/null 2> "$TMP/e1"; rc1=$?
printf 'no rows here\n' > "$TMP/empty.md"
python3 "$N/bench-compare.py" "$TMP/old.md" "$TMP/empty.md" > /dev/null 2> "$TMP/e2"; rc2=$?
ok "a missing or row-less sheet is a usage error, not an empty report" \
  '[ "$rc1" = 2 ] && [ "$rc2" = 2 ] && grep -q "cannot read" "$TMP/e1" && grep -q "no bench rows" "$TMP/e2"'

# The trace bench.sh records: ids and counts only, off by default, never fatal.
trace_probe() {
  HOME="$TMP/trace-home" NUNCHI_HOME="$TMP/trace-home/.nunchi" NUNCHI_DIALECTIC_TRACE_FILE="$1" \
    python3 - "$N/nunchi.py" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("nunchi_under_test", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
facts = [(12, "o", "t", "SECRET-FACT-TEXT one", "2026-01-01", None),
         (7, "o", "t", "SECRET-FACT-TEXT two", "2026-01-01", "2026-02-01")]
m._dialectic_trace(facts, lambda r: not r[5], "SECRET-EXCERPT")
print("returned")
PY
}
mkdir -p "$TMP/trace-home"
trace_probe "$TMP/trace.jsonl" > "$TMP/t1" 2>&1
ok "the trace is one JSON line of ids and counts" \
  '[ "$(cat "$TMP/trace.jsonl")" = "{\"ids\": [12, 7], \"open\": 1, \"history\": 1, \"verbatim_chars\": 14}" ]'
ok "the trace carries no fact or excerpt text" '! grep -q "SECRET" "$TMP/trace.jsonl"'
trace_probe "" > "$TMP/t2" 2>&1
trace_probe "$TMP/no-such-dir/trace.jsonl" > "$TMP/t3" 2>&1
ok "nothing is written unless a file is named, and an unwritable path is ignored" \
  'grep -qx returned "$TMP/t2" && grep -qx returned "$TMP/t3" && [ ! -e "$TMP/no-such-dir" ]'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
