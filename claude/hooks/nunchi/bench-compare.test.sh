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
  '[ "$(cat "$TMP/trace.jsonl")" = "{\"ids\": [12, 7], \"window\": [], \"open\": 1, \"history\": 1, \"verbatim_chars\": 14}" ]'
ok "the trace carries no fact or excerpt text" '! grep -q "SECRET" "$TMP/trace.jsonl"'
trace_probe "" > "$TMP/t2" 2>&1
trace_probe "$TMP/no-such-dir/trace.jsonl" > "$TMP/t3" 2>&1
ok "nothing is written unless a file is named, and an unwritable path is ignored" \
  'grep -qx returned "$TMP/t2" && grep -qx returned "$TMP/t3" && [ ! -e "$TMP/no-such-dir" ]'

# #2885 — the recency window: recorded (window=) or inferred, and left out of the comparison.
HOME="$TMP/trace-home" NUNCHI_HOME="$TMP/trace-home/.nunchi" NUNCHI_DIALECTIC_TRACE_FILE="$TMP/trace-w.jsonl" \
  python3 - "$N/nunchi.py" <<'PY' > /dev/null 2>&1
import importlib.util, sys
spec = importlib.util.spec_from_file_location("nunchi_under_test", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
facts = [(12, "o", "t", "x", "2026-01-01", None), (40, "o", "t", "y", "2026-01-01", None)]
m._dialectic_trace(facts, lambda r: not r[5], "", window=[40, 99])
PY
ok "the trace names the window ids it was given, only those among the retrieved ids" \
  'grep -q "\"window\": \[40\]" "$TMP/trace-w.jsonl"'

{
  printf '# nunchi bench 2026-02-01T09:00:00+09:00 node=n\n\n'
  row q1 "cited_ids=none retrieved=3,90,91 verbatim=0 window=90,91 rc=0 status=OK source=nunchi"
  row q2 "cited_ids=none retrieved=5,90,91 verbatim=0 window=90,91 rc=0 status=OK source=none"
} > "$TMP/w-old.md"
{
  printf '# nunchi bench 2026-02-08T09:00:00+09:00 node=n\n\n'
  row q1 "cited_ids=none retrieved=3,95,96 verbatim=0 window=95,96 rc=0 status=OK source=wiki"
  row q2 "cited_ids=none retrieved=6,95,96 verbatim=0 window=95,96 rc=0 status=OK source=nunchi"
} > "$TMP/w-new.md"
python3 "$N/bench-compare.py" "$TMP/w-old.md" "$TMP/w-new.md" > "$TMP/w.txt" 2>&1
ok "a recorded window is left out: same query ids is same retrieval though the window moved" \
  'grep -q "^| q1 | cat | moved | nunchi | wiki | same retrieval |$" "$TMP/w.txt" && grep -q "^| q2 | cat | improved | none | nunchi | retrieval changed |$" "$TMP/w.txt" && ! grep -q "inferred" "$TMP/w.txt"'

week() { # <file> <window ids> <q1 source> <q1 query ids>
  { printf '# nunchi bench 2026-03-01T09:00:00+09:00 node=n\n\n'
    row q1 "cited_ids=none retrieved=$4,$2 verbatim=0 rc=0 status=OK source=$3"
    for i in 2 3 4 5 6 7 8 9 10 11; do row "q$i" "cited_ids=none retrieved=$i,$2 verbatim=0 rc=0 status=OK source=none"; done
  } > "$1"
}
week "$TMP/i-old.md" 70,71 nunchi 5
week "$TMP/i-new.md" 80,81 wiki 5
python3 "$N/bench-compare.py" "$TMP/i-old.md" "$TMP/i-new.md" > "$TMP/i.txt" 2>&1
ok "an older sheet has its window inferred from ids closing 90% of its rows, and says so" \
  'grep -q "^| q1 | cat | moved | nunchi | wiki | same retrieval |$" "$TMP/i.txt" && [ "$(grep -c "recency window inferred" "$TMP/i.txt")" = 2 ]'

# Repeat passes beside a sheet: majority per question, split without one, disagreement counted.
cp "$TMP/w-old.md" "$TMP/r-old.md"
{ printf '# nunchi bench 2026-02-08T09:00:00+09:00 node=n\n\n'
  row q1 "cited_ids=none retrieved=3,95 verbatim=0 window=95 rc=0 status=OK source=wiki"
  row q2 "cited_ids=none retrieved=6,95 verbatim=0 window=95 rc=0 status=OK source=nunchi"; } > "$TMP/r-new.md"
{ printf '# nunchi bench 2026-02-08T10:00:00+09:00 node=n pass=2/3\n\n'
  row q1 "cited_ids=none retrieved=3,95 verbatim=0 window=95 rc=0 status=OK source=nunchi"
  row q2 "cited_ids=none retrieved=6,95 verbatim=0 window=95 rc=0 status=OK source=wiki"; } > "$TMP/r-new.r2.md"
{ printf '# nunchi bench 2026-02-08T11:00:00+09:00 node=n pass=3/3\n\n'
  row q1 "cited_ids=none retrieved=3,95 verbatim=0 window=95 rc=0 status=OK source=nunchi"
  row q2 "cited_ids=none retrieved=6,95 verbatim=0 window=95 rc=0 status=OK source=none"; } > "$TMP/r-new.r3.md"
python3 "$N/bench-compare.py" "$TMP/r-old.md" "$TMP/r-new.md" --json > "$TMP/r.json" 2>&1
python3 - "$TMP/r.json" > "$TMP/r.facts" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
s = d["sides"]["new"]
print("new", s["passes"], s["disagreed"], d["sides"]["old"]["passes"])
print("counts", " ".join(f"{k}={v}" for k, v in sorted(d["counts"].items())))
for r in d["changed"]:
    print("changed", r["id"], r["change"], r["new"], "/".join(r["new_runs"]))
PY
ok "passes beside a sheet are found and their disagreement counted" 'grep -qx "new 3 2 1" "$TMP/r.facts"'
ok "the majority of the passes is the outcome (q1: wiki, nunchi, nunchi -> nunchi, unchanged)" \
  '! grep -q "^changed q1 " "$TMP/r.facts" && grep -q "same=1" "$TMP/r.facts"'
ok "passes without a majority are split and not comparable" \
  'grep -qx "changed q2 not-comparable split nunchi/wiki/none" "$TMP/r.facts"'
python3 "$N/bench-compare.py" "$TMP/r-old.md" "$TMP/r-new.md" > "$TMP/r.txt" 2>&1
ok "the text report states the passes and shows them per changed question" \
  'grep -q "r-new.md: 3 passes, majority per question — passes disagreed on 2 question(s)" "$TMP/r.txt" && grep -q "| none → nunchi/wiki/none |" "$TMP/r.txt"'
python3 "$N/bench-compare.py" "$TMP/r-old.md" "$TMP/r-new.md" --no-repeats > "$TMP/r1.txt" 2>&1
ok "--no-repeats compares the named sheets alone" \
  '! grep -q "passes" "$TMP/r1.txt" && grep -q "^| q1 | cat | moved | nunchi | wiki | same retrieval |$" "$TMP/r1.txt"'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
