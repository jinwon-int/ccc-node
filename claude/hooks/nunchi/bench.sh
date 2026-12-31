#!/usr/bin/env bash
# nunchi weekly bench runner (#824 Phase 1 prep for Phase 2).
# Runs the fixed Q-set through `nunchi.py dialectic`, records per-query
# latency + answer to ~/.nunchi/bench-YYYYMMDD.md for the fleet parity gate
# (Phase 2 exit: two weeks of zero "Honcho-only answers" + zero hallucination).
# Honcho-side answers are collected separately (read-only chat) and compared
# by the reviewing agent; this script never calls Honcho.
# No-op unless nunchi is enabled. Costs one Haiku call per query.
#
# #1078 — a provider CLI that is logged out prints its notice to stdout and
# exits 0, so rc alone cannot tell "the backend answered" from "the backend
# never ran". Such a row also contains no "기록 없음", which made contaminated
# nodes score as the BEST performers on the Phase 2 parity gate. Every row now
# carries an explicit status= field and the run ends with a validity summary,
# so the reviewing agent sees sample contamination before reading any answer.
# Rows are marked, never dropped: the answer text stays on disk so a human can
# overrule a false positive.
set -uo pipefail

STATE="${CCC_STATE_DIR:-$HOME/.claude/state}"
MODE="${CCC_NUNCHI_MODE:-$(cat "$STATE/nunchi.mode" 2>/dev/null || echo off)}"
[ "$MODE" = "on" ] || exit 0

# A node whose Claude CLI authenticates only through a long-lived
# `claude setup-token` has no credential in the cron environment: the sign-in
# login in ~/.claude/.credentials.json ended (`loginEnded=time_limit`) and the
# token lives in an owner-only env file that the bridge and the other cron jobs
# source themselves. The managed bench cron line cannot be prefixed the same
# way — the memory probe parses it as `VAR=… bash bench.sh` and the gen stamp
# covers its text — so every row came back `claude:exit-1` and the whole week
# read INDETERMINATE (a Termux node, 2026-11-23). Pick up just that one variable here,
# only when it is unset, and only from a regular file owned by this user with
# no group/other bits. The file is parsed, never `.`-sourced, and the value is
# never printed.
if [ -z "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
  oauth_env="${NUNCHI_CLAUDE_OAUTH_ENV:-$HOME/.config/ccc-node/claude-oauth.env}"
  if [ -f "$oauth_env" ] && oauth_token="$(python3 - "$oauth_env" <<'PY'
import os
import re
import stat
import sys

path = sys.argv[1]
try:
    meta = os.lstat(path)
except OSError:
    raise SystemExit(1)
if not (
    stat.S_ISREG(meta.st_mode)
    and meta.st_uid == os.geteuid()
    and not stat.S_IMODE(meta.st_mode) & 0o077
):
    print(f"bench: ignoring {path}: not an owner-only regular file", file=sys.stderr)
    raise SystemExit(1)
value = ""
with open(path, encoding="utf-8", errors="replace") as handle:
    for line in handle:
        match = re.fullmatch(r"\s*(?:export\s+)?CLAUDE_CODE_OAUTH_TOKEN=(.*?)\s*", line.rstrip("\n"))
        if match:
            value = match.group(1)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
if not value or re.search(r"\s", value):
    raise SystemExit(1)
print(value)
PY
)"; then
    export CLAUDE_CODE_OAUTH_TOKEN="$oauth_token"
  fi
  unset oauth_env oauth_token
fi

# In audience-scoped mode the cron entry is a body-free dispatcher. It visits
# only canonical direct children of the configured opaque audience root and
# reinvokes this script against that scope's own DB and snapshot, writing a
# scope-local bench file. The scope enumerator below is kept byte-identical to
# the copies in piri-feed.sh and mempalace-refresh.sh; bench.test.sh asserts
# the three stay in sync.
#
# Without this the run always scored $HOME/.nunchi. On a scoped node ingest
# writes only to <audience-root>/<scope>/nunchi/facts.db, so the unscoped DB
# stops receiving facts the moment scoping is enabled and the Phase 2 parity
# gate (#827) measured a frozen store instead of live memory — observed on
# soonwook (bench read 52 facts @2026-07-30 while ingest held 58 @2026-08-19),
# jingun, bangtong and dungae.
if [ "${CCC_NUNCHI_AUDIENCE_SCOPED:-0}" = 1 ] \
    && [ "${CCC_NUNCHI_SCOPED_CHILD:-0}" != 1 ]; then
  audience_root="${CCC_NUNCHI_AUDIENCE_ROOT:-}"
  max_scopes="${CCC_NUNCHI_MAX_SCOPES_PER_RUN:-64}"
  case "$max_scopes" in
    ''|*[!0-9]*) max_scopes=64 ;;
    *) [ "$max_scopes" -ge 1 ] && [ "$max_scopes" -le 64 ] || max_scopes=64 ;;
  esac
  rc=0
  # gotgan keeps one store per node with the room written on each message, so a
  # child that only gets the room's NUNCHI_HOME looks for a store that is not
  # there and grades every question without excerpts (0 of 48, #2885).
  # Hand it the node's store together with the room it may read.
  node_gotgan="${GOTGAN_DB:-${NUNCHI_HOME:-$HOME/.nunchi}/gotgan.db}"
  while IFS= read -r scope_root; do
    # Bench a scope only once it has a fact store. A scope that has never
    # ingested would otherwise emit a full sheet of "기록 없음" and be counted
    # as retrieval failure against the gate rather than as absent sample.
    [ -f "$scope_root/nunchi/facts.db" ] || continue
    scope="${scope_root##*/}"
    kind=private
    [ "$scope" = shared ] && kind=shared
    CCC_NUNCHI_SCOPED_CHILD=1 \
      CCC_NUNCHI_AUDIENCE_SCOPE="$scope" \
      CCC_NUNCHI_AUDIENCE_KIND="$kind" \
      NUNCHI_HOME="$scope_root/nunchi" \
      NUNCHI_DB="$scope_root/nunchi/facts.db" \
      NUNCHI_SNAPSHOT="$scope_root/nunchi/snapshot.md" \
      GOTGAN_DB="$node_gotgan" \
      GOTGAN_ROOM="$scope" \
      bash "$0" || rc=1
  done < <(python3 - "$audience_root" "$max_scopes" <<'PY'
import os
from pathlib import Path
import re
import stat
import sys

root = Path(sys.argv[1])
limit = int(sys.argv[2])
try:
    meta = root.lstat()
except OSError:
    raise SystemExit(0)
if not (
    root.is_absolute()
    and stat.S_ISDIR(meta.st_mode)
    and meta.st_uid == os.geteuid()
    and not stat.S_IMODE(meta.st_mode) & 0o077
):
    raise SystemExit(0)
count = 0
for child in sorted(root.iterdir(), key=lambda item: item.name):
    if count >= limit:
        break
    if child.name != "shared" and not re.fullmatch(r"private-[0-9a-f]{32}", child.name):
        continue
    try:
        item = child.lstat()
    except OSError:
        continue
    if not (
        stat.S_ISDIR(item.st_mode)
        and item.st_uid == os.geteuid()
        and not stat.S_IMODE(item.st_mode) & 0o077
    ):
        continue
    print(child)
    count += 1
PY
  )
  exit "$rc"
fi

HERE="$(cd "$(dirname "$0")" && pwd)"
QSET="${NUNCHI_BENCH_QSET:-$HERE/bench-qset.tsv}"
NUNCHI_HOME="${NUNCHI_HOME:-$HOME/.nunchi}"
TARGET="${NUNCHI_BENCH_TARGET:-seo-jin-on}"
# #2885 — repeat passes. A week-to-week flip is often synthesis noise (12-14: 6 of 10 changed
# questions had the same query retrieval), so a node can run the whole Q-set N times (2-5):
# NUNCHI_BENCH_REPEAT, else the per-node file $NUNCHI_HOME/bench-repeat (the managed cron line
# cannot carry a prefix — see the setup-token note above). Pass 1 is the sheet every reader
# already uses, gate included; passes 2..N go to bench-YYYYMMDD.rK.md beside it and are read
# only by bench-compare.py (per-question majority). Anything else means 1: the default cost.
BENCH_DAY="${NUNCHI_BENCH_DAY:-$(date +%Y%m%d)}"
[[ "$BENCH_DAY" =~ ^[0-9]{8}$ ]] || BENCH_DAY="$(date +%Y%m%d)"
BENCH_PASS="${NUNCHI_BENCH_PASS:-1}"
[[ "$BENCH_PASS" =~ ^[2-5]$ ]] || BENCH_PASS=1
BENCH_REPEAT="${NUNCHI_BENCH_REPEAT:-}"
if [ -z "$BENCH_REPEAT" ] && [ -f "$NUNCHI_HOME/bench-repeat" ] && [ ! -L "$NUNCHI_HOME/bench-repeat" ]; then
  BENCH_REPEAT="$(head -c 8 "$NUNCHI_HOME/bench-repeat" | tr -d '[:space:]')"
fi
[[ "$BENCH_REPEAT" =~ ^[1-5]$ ]] || BENCH_REPEAT=1
OUT="$NUNCHI_HOME/bench-$BENCH_DAY.md"
[ "$BENCH_PASS" = 1 ] || OUT="$NUNCHI_HOME/bench-$BENCH_DAY.r$BENCH_PASS.md"
# Provider notices that mean "no answer was produced". Extended-regex,
# case-insensitive, overridable per node for providers not covered here.
# #1210 — two more observed shapes: nunchi.py's own graceful-degradation
# notice ("합성 백엔드 사용 불가: <backend>:exit-N") and the provider's quota
# text passed through verbatim ("You've hit your weekly limit"). Unmatched,
# both scored as substantive answers on nosuk/gongyung (2026-08-24 and 08-31
# runs): every positive row ANSWERED and every negative control FABRICATED —
# a dead backend graded best-in-fabrication.
INVALID_RE="${NUNCHI_BENCH_INVALID_RE:-Not logged in|Please run /login|Invalid API key|authentication_error|insufficient_quota|rate_limit_exceeded|합성 백엔드 사용 불가|hit your weekly limit}"
# Ways an answer says "the evidence does not contain this". The dialectic prompt
# asks for the literal "기록 없음", but backends paraphrase it, and a literal
# match scored those paraphrases as successes. Kept byte-identical to
# nunchi.py's NO_RECORD_RE; nunchi.test.sh asserts the two stay in sync.
NO_RECORD_RE="${NUNCHI_BENCH_NO_RECORD_RE:-기록 없음|기록이 없|근거가 없|근거에 없|근거 기록이 없|찾을 수 없|확인할 수 없|정보가 없}"
# #2531 — the partial-gap wording nunchi.py's NO_RECORD_RULE gives a missing
# detail (nunchi.py PARTIAL_GAP_PHRASE; nunchi.test.sh asserts it matches).
PARTIAL_GAP_RE="${NUNCHI_BENCH_PARTIAL_GAP_RE:-근거에 포함되지 않}"
# #2531 — a refusal is judged on the answer's conclusion, not anywhere in its
# body. Matching the whole body turned every correct answer that also said
# "peer 메모리: 기록 없음" about one sub-point into UNANSWERED (2026-10-26:
# unanswered 58-93% on every node). The prompt now puts the conclusion on the
# first line, so the lead block is: leading markdown heading lines plus the
# first non-heading content line ("## 답변" + "**기록 없음**: …" still reads
# as a refusal). On the lead block the partial-gap wording is a refusal too —
# "X는 근거에 포함되지 않음." as a conclusion means the core ask is missing; a
# negative control answered that way is a correct rejection, not a fabrication.
lead_block() {
  printf '%s\n' "$1" | awk 'NF == 0 { next } { print } !/^[[:space:]]*#/ { exit }'
}
# #2823 — the acceptance rule the Wiki layer applies to a synthesis, shared by
# the first draw and the single re-synthesis so the two cannot drift apart.
wiki_accepted() {
  [ -n "${1//[[:space:]]/}" ] && ! is_refusal "$1" && ! printf '%s' "$1" | grep -qiE "$INVALID_RE"
}

is_refusal() {
  lead_block "$1" | grep -qE "$NO_RECORD_RE|$PARTIAL_GAP_RE"
}
# #827 — TM-2029 assigns durable cross-node knowledge to the Family Wiki, so the
# parity gate must ask "nunchi + Wiki", not "nunchi alone". A per-node store can
# never answer a cross-node question, which made the old gate unpassable by
# design rather than by defect. Only consulted when nunchi found nothing.
WIKI_CLI="${NUNCHI_BENCH_WIKI_CLI:-$(command -v wiki-agent 2>/dev/null || echo "$HOME/.wiki-agent/bin/wiki-agent")}"
# #2434 — a slow node needs a longer Wiki budget without editing the managed
# cron line (install-nunchi.sh regenerates it): env wins, then a node-local
# one-line file, then 40s. Only an integer 1..600 is accepted; anything else
# falls back to 40 rather than disabling the timeout.
WIKI_TIMEOUT="${NUNCHI_BENCH_WIKI_TIMEOUT_SEC:-}"
if [ -z "$WIKI_TIMEOUT" ] && [ -f "$NUNCHI_HOME/bench-wiki-timeout-sec" ]; then
  WIKI_TIMEOUT="$(head -c 16 "$NUNCHI_HOME/bench-wiki-timeout-sec" | tr -d '[:space:]')"
fi
case "$WIKI_TIMEOUT" in
  ''|*[!0-9]*) WIKI_TIMEOUT=40 ;;
esac
{ [ "$WIKI_TIMEOUT" -ge 1 ] && [ "$WIKI_TIMEOUT" -le 600 ]; } 2>/dev/null || WIKI_TIMEOUT=40
# #2823 — one synthesis per row let the same Wiki context answer on one run and
# refuse on the next (q20/q42, 2026-11-16: R/A on one node, R R R A on another),
# so near-threshold nodes flipped PASS/FAIL on sample noise. A positive row whose
# Wiki synthesis comes back as no-record is synthesized once more from the SAME
# context; either answer counts. Negative controls are never retried — a second
# draw there could only add fabrications. 1 = on (default), 0 = off; anything
# else falls back to 1.
WIKI_RESYNTH="${NUNCHI_BENCH_WIKI_RESYNTH:-1}"
case "$WIKI_RESYNTH" in 0|1) ;; *) WIKI_RESYNTH=1 ;; esac
[ -f "$QSET" ] || { echo "qset missing: $QSET" >&2; exit 2; }

mkdir -p "$NUNCHI_HOME"
{
  # scope= is body-free: it names the opaque audience partition, never its
  # contents. Without it the per-scope sheets are indistinguishable and the
  # fleet roll-up cannot tell one node's two scopes from two nodes.
  scope_label=""
  [ -n "${CCC_NUNCHI_AUDIENCE_SCOPE:-}" ] \
    && scope_label=" scope=${CCC_NUNCHI_AUDIENCE_SCOPE} kind=${CCC_NUNCHI_AUDIENCE_KIND:-private}"
  pass_label=""
  [ "$BENCH_PASS" = 1 ] || pass_label=" pass=$BENCH_PASS/$BENCH_REPEAT"
  echo "# nunchi bench $(date -Is) node=${CCC_NODE:-$(hostname -s)}${scope_label}${pass_label}"
  echo
} >> "$OUT"

# #890 P5 — body-free DB health counters land in the same weekly file so the
# reviewing agent sees retrieval quality AND write-gate hygiene side by side.
{
  echo "## metrics ($(date -Is))"
  python3 "$HERE/nunchi.py" metrics </dev/null 2>&1 | sed 's/^/- /'
  echo
} >> "$OUT"

# Per-run status ledger. $OUT is append-mode and may already hold an earlier
# run from the same day, so the summary must count THIS run only.
LEDGER="$(mktemp "${TMPDIR:-/tmp}/nunchi-bench-XXXXXX")" || exit 2
TRACE="$(mktemp "${TMPDIR:-/tmp}/nunchi-bench-trace-XXXXXX")" || exit 2
trap 'rm -f "$LEDGER" "$TRACE"' EXIT
# #1210 — UTC window start for the backend-health cross-check after the loop.
# NUNCHI_BENCH_START_UTC pins it (#1399): a harness that seeds backend-health
# rows *before* launching this script otherwise races the second boundary —
# rows stamped one tick before this `date` fall outside the window and the
# healthy/degraded cross-check silently counts 0 attempts.
bench_start_utc="${NUNCHI_BENCH_START_UTC:-$(date -u +%Y-%m-%dT%H:%M:%S+00:00)}"

# TM-2370 P1-A — the Q-set gained `source` and `evidence` columns in #1207.
# `read` folds every unread column into the last variable, so a 4-variable read
# silently glued source+evidence onto $expect. The 5th variable is deliberately
# NOT named `source`: this loop already owns a `source` variable meaning "which
# layer actually answered", and the two share a value space (none/nunchi/wiki),
# so reusing the name would corrupt layer attribution with no syntax error and
# no implausible value. `want_source` is the Q-set's claim, `source` the measurement.
# A pre-#1207 4-column Q-set leaves both new variables empty, which the polarity
# rule below reads as "positive" — an old Q-set keeps exactly its old meaning.
tail -n +2 "$QSET" | while IFS=$'\t' read -r qid category query expect want_source evidence; do
  [ -n "$qid" ] || continue
  start="$(date +%s)"
  # The loop itself reads the Q-set from stdin. Provider CLIs launched by
  # nunchi may probe or drain inherited stdin even when the prompt is passed
  # as argv, which used to consume q2..q5 after the first query. Bench inputs
  # are fully specified by argv, so isolate every child from the Q-set pipe.
  # #2885 - dialectic writes what its synthesis was given (fact ids and counts,
  # never text) to this file, so the sheet records retrieval apart from the
  # answer. A nunchi.py without the trace leaves the file empty and the row
  # simply carries no retrieved=/verbatim= fields.
  : > "$TRACE"
  ans="$(NUNCHI_DIALECTIC_TRACE_FILE="$TRACE" python3 "$HERE/nunchi.py" dialectic "$query" --target "$TARGET" </dev/null 2>&1)"
  rc=$?
  dur=$(( $(date +%s) - start ))
  retrieved=-; verbatim_chars=-; window_ids=-
  if [ -s "$TRACE" ]; then
    read -r retrieved verbatim_chars window_ids <<<"$(python3 - "$TRACE" <<'PY'
import json, sys
try:
    row = json.loads(open(sys.argv[1], encoding="utf-8").read().splitlines()[-1])
    ids = [str(int(i)) for i in row.get("ids", [])]
    # #2885: the recency-window ids; "-" from a nunchi.py that does not report them.
    window = ",".join(str(int(i)) for i in row["window"]) or "none" if "window" in row else "-"
    print(",".join(ids) or "none", int(row.get("verbatim_chars", 0)), window)
except Exception:
    print("-", "-", "-")
PY
)"
    [ -n "${retrieved:-}" ] || retrieved=-
    [ -n "${verbatim_chars:-}" ] || verbatim_chars=-
    [ -n "${window_ids:-}" ] || window_ids=-
  fi
  # rc is reported unchanged — it is a true fact about the child. status is a
  # separate judgement about whether the row is usable as a parity sample.
  status=OK
  reason=
  if [ "$rc" != 0 ]; then
    status=INVALID; reason="exit-$rc"
  elif [ -z "${ans//[[:space:]]/}" ]; then
    status=INVALID; reason=empty
  elif printf '%s' "$ans" | grep -qiE "$INVALID_RE"; then
    status=INVALID; reason=provider-failure
  fi
  # Which layer answered. Only meaningful for a usable sample: an INVALID row
  # says nothing about retrieval, so it is never attributed to a layer.
  source=none
  wiki_ans=
  # #2434 — why the Wiki layer did or did not answer. "-" = not consulted.
  # The find used to run as `timeout … | head -c`, which discarded timeout's
  # 124: a node whose wiki-agent find takes longer than the budget (a slow Termux node,
  # 41-45s vs 40s on 2026-10-21) lost every Wiki answer and the sheet read
  # exactly like "the Wiki has nothing" — 0/48 with no trace of why.
  wiki_state=-
  # #2823 — "-" = no re-synthesis tried; ok / no = tried and recovered / not.
  resynth=-
  # TM-2370 P1-A — `source=none` in the Q-set marks a negative-control row: a
  # question with no true answer (q44-q48, category 부정형), where "기록 없음" IS
  # the correct answer. Grading those like positive rows inverts the verdict
  # twice — a correct refusal scores as retrieval failure, and a fabricated
  # answer scores as a success. They must leave the positive denominator and be
  # graded in reverse. Decided before the Wiki layer because the #2823
  # re-synthesis runs on positive rows only.
  case "$want_source" in
    none) polarity=negative ;;
    *)    polarity=positive ;;
  esac
  if [ "$status" = OK ]; then
    if is_refusal "$ans"; then
      # nunchi found nothing — consult the layer TM-2029 made responsible for
      # durable cross-node knowledge before counting this against the gate.
      if [ -n "$WIKI_CLI" ] && [ -x "$WIKI_CLI" ]; then
        wiki_ctx="$(timeout "$WIKI_TIMEOUT" "$WIKI_CLI" find "$query" </dev/null 2>/dev/null)"
        wiki_rc=$?
        wiki_ctx="${wiki_ctx:0:4000}"
        if [ "$wiki_rc" = 124 ]; then
          wiki_state=timeout
        elif [ -z "${wiki_ctx//[[:space:]]/}" ]; then
          if [ "$wiki_rc" = 0 ]; then wiki_state=no-context; else wiki_state=error; fi
        else
          wiki_ans="$(printf '%s' "$wiki_ctx" \
            | timeout "$WIKI_TIMEOUT" python3 "$HERE/nunchi.py" synthesize "$query" 2>&1)"
          synth_rc=$?
          if [ "$synth_rc" != 124 ] && [ "$polarity" = positive ] \
             && [ "$WIKI_RESYNTH" = 1 ] && ! wiki_accepted "$wiki_ans"; then
            resynth=no
            retry_ans="$(printf '%s' "$wiki_ctx" \
              | timeout "$WIKI_TIMEOUT" python3 "$HERE/nunchi.py" synthesize "$query" 2>&1)"
            retry_rc=$?
            if [ "$retry_rc" != 124 ] && wiki_accepted "$retry_ans"; then
              wiki_ans="$retry_ans"
              resynth=ok
            fi
          fi
          if [ "$synth_rc" = 124 ]; then
            wiki_state=timeout
          elif wiki_accepted "$wiki_ans"; then
            source=wiki
            wiki_state=ok
          else
            wiki_state=no-record
          fi
        fi
      fi
    else
      source=nunchi
    fi
  fi
  # #832 — a negative control where the nunchi layer itself refused (its answer
  # matched NO_RECORD_RE) and only the Wiki supplement produced text is still a
  # correct rejection: the Q-set's own expect column blesses "보안 규칙 언급" /
  # "은퇴 사실 지적" answers, which is exactly what the Wiki layer returns there
  # (daegyo q46 / gongyung q48, 2026-08-31 run). A true fabrication reaches the
  # grader through the nunchi layer asserting the nonexistent thing with no
  # NO_RECORD match (gongyung q47 invented a dashboard URL), and that path
  # still grades FABRICATED. Residual risk, accepted and documented: a Wiki
  # layer that fabricates on top of a nunchi refusal now passes the gate — the
  # sheet keeps source=wiki on the row so a reviewer can still see the supplement.
  nunchi_rejected=no
  if is_refusal "$ans"; then
    nunchi_rejected=yes
  fi
  # Spelled out rather than `test && x || y`: this is the grading decision, and
  # in that idiom a future change to the middle branch silently falls through to
  # the wrong grade.
  grade=-
  if [ "$status" = OK ]; then
    if [ "$polarity" = negative ]; then
      if [ "$source" = none ] || [ "$nunchi_rejected" = yes ]; then grade=CORRECT-REJECT; else grade=FABRICATED; fi
    else
      if [ "$source" = none ]; then grade=UNANSWERED; else grade=ANSWERED; fi
    fi
  fi
  # #2466 — fact ids the answer cited as [#id] (dialectic is told to cite its evidence). A usable
  # answer that cites nothing is a hallucination suspect, the way status= flags provider failures.
  # Placed before rc= so `rc=… status=…` and the trailing `source=…` / `grade=…` keep their shape.
  cited_ids="$(printf '%s' "$ans" | grep -oE '\[#[0-9]+\]' | tr -d '[]#' | sort -un | paste -sd, -)"
  [ -n "$cited_ids" ] || cited_ids=none
  # Column 6 (wiki_state) is appended: the summary reads columns by position,
  # so earlier columns keep their meaning.
  # Columns 8-9 (#2885): retrieval trace. "-" = no trace for this row.
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$qid" "$status" "$source" "$polarity" "$grade" "$wiki_state" "$resynth" "$retrieved" "$verbatim_chars" >> "$LEDGER"
  {
    # grade= is emitted only for negative-control rows. On a positive row it is
    # a pure restatement of source= (ANSWERED iff source!=none), so adding it
    # everywhere would be noise; on a negative row source= alone reads backwards.
    suffix=
    [ "$polarity" = negative ] && suffix=" grade=$grade"
    # wiki= only on rows where the Wiki layer was consulted, and placed before
    # source= so lines ending in `source=…` / `grade=…` keep their shape.
    wiki_tag=
    [ "$wiki_state" != - ] && wiki_tag=" wiki=$wiki_state"
    # #2823 — before wiki= so the existing `wiki=… source=…` tail keeps its shape.
    [ "$resynth" != - ] && wiki_tag=" resynth=$resynth$wiki_tag"
    # #2885 - after cited_ids= so `rc=... status=...` and the tail keep their shape.
    trace_tag=
    [ "$retrieved" != - ] && trace_tag=" retrieved=$retrieved verbatim=$verbatim_chars"
    # #2885 - after verbatim= so `retrieved=… verbatim=…` keeps its shape for older readers.
    [ "$retrieved" != - ] && [ "$window_ids" != - ] && trace_tag="$trace_tag window=$window_ids"
    if [ -n "$reason" ]; then
      echo "## $qid ($category) — ${dur}s cited_ids=$cited_ids$trace_tag rc=$rc status=$status reason=$reason$wiki_tag source=$source$suffix"
    else
      echo "## $qid ($category) — ${dur}s cited_ids=$cited_ids$trace_tag rc=$rc status=$status$wiki_tag source=$source$suffix"
    fi
    echo "- Q: $query"
    echo "- expect: $expect"
    [ -n "${evidence:-}" ] && echo "- evidence: $evidence"
    printf '%s\n\n' "$ans" | sed 's/^/  > /'
    if [ "$source" = wiki ]; then
      echo "- Wiki 계층 답변:"
      printf '%s\n\n' "$wiki_ans" | sed 's/^/  w> /'
    fi
  } >> "$OUT"
done

total="$(wc -l < "$LEDGER" | tr -d ' ')"
invalid="$(grep -c $'\tINVALID\t' "$LEDGER" || true)"
valid=$(( total - invalid ))
# The layer counters used to be anchored with $ because source was the last
# ledger field. Adding polarity/grade would have silently zeroed them, so they
# are matched by position instead — and scoped to positive rows, because a
# negative-control row attributed to a layer is a fabrication, not coverage.
read -r by_nunchi by_wiki answered unanswered correct_reject fabricated <<<"$(
  awk -F'\t' '
    $4=="positive" && $3=="nunchi"         {n++}
    $4=="positive" && $3=="wiki"           {w++}
    $5=="ANSWERED"                         {a++}
    $5=="UNANSWERED"                       {u++}
    $5=="CORRECT-REJECT"                   {r++}
    $5=="FABRICATED"                       {f++}
    END { printf "%d %d %d %d %d %d", n+0, w+0, a+0, u+0, r+0, f+0 }
  ' "$LEDGER"
)"
# #2434 — Wiki-layer outcome counts (column 6). A pre-#2434 5-column ledger
# row has no $6 and counts as not consulted.
# #2823 — re-synthesis outcomes (column 7). Older 6-column rows count as not tried.
read -r resynth_tried resynth_ok <<<"$(
  awk -F'\t' '
    NF>=7 && $7!="-"                       {t++}
    $7=="ok"                               {o++}
    END { printf "%d %d", t+0, o+0 }
  ' "$LEDGER"
)"
read -r wiki_consulted wiki_timeouts wiki_errors <<<"$(
  awk -F'\t' '
    NF>=6 && $6!="-"                       {c++}
    $6=="timeout"                          {t++}
    $6=="error"                            {e++}
    END { printf "%d %d %d", c+0, t+0, e+0 }
  ' "$LEDGER"
)"
# #2885 - retrieval trace (columns 8-9). A usable positive row that reached the
# synthesis with no peer fact and no verbatim excerpt could not have been
# answered by the nunchi layer whatever the model did; counted so a week of
# "unanswered" can be read as retrieval or as synthesis.
read -r trace_rows trace_no_facts trace_no_verbatim trace_empty <<<"$(
  awk -F'\t' '
    NF>=9 && $8!="-" && $2=="OK" && $4=="positive" {
      t++
      if ($8=="none") f++
      if ($9=="0") v++
      if ($8=="none" && $9=="0") e++
    }
    END { printf "%d %d %d %d", t+0, f+0, v+0, e+0 }
  ' "$LEDGER"
)"
pos_valid=$(( answered + unanswered ))
neg_valid=$(( correct_reject + fabricated ))
# #1210 — cross-check nunchi.py's backend-health ledger (same file and entry
# shape `nunchi.py backend-status` reads). A synthesis backend that died during
# the run poisons the sample in both directions: its error text scores as
# ANSWERED (and FABRICATED on the negative controls) when unrecognized, and a
# fully-dead backend pair scores as 100% unanswered. A strict majority of this
# run's attempts having no winner — or the run ending inside an outage —
# therefore escalates the verdict to INDETERMINATE whatever the rows say:
# an unhealthy backend cannot produce a gate verdict.
bh_file="${NUNCHI_BACKEND_HEALTH:-$(dirname "${NUNCHI_DB:-$NUNCHI_HOME/facts.db}")/backend-health.json}"
read -r bh_total bh_failed <<<"$(python3 - "$bh_file" "$bench_start_utc" <<'PY'
import json, sys
try:
    hist = json.load(open(sys.argv[1], encoding="utf-8")).get("history", [])
except Exception:
    hist = []
total = failed = 0
for e in hist:
    if str(e.get("ts", "")) < sys.argv[2]:
        continue
    total += 1
    if not e.get("winner"):
        failed += 1
print(total, failed)
PY
)" 2>/dev/null || { bh_total=0; bh_failed=0; }
bh_total="${bh_total:-0}"; bh_failed="${bh_failed:-0}"
backend_degraded=no
if [ "$bh_total" -ge 5 ] && [ "$((bh_failed * 2))" -gt "$bh_total" ]; then
  backend_degraded=yes
fi
# TM-2370 P1-A gate threshold, calibrated on the first two 48-question fleet
# runs (#1210, 2026-08-24/08-31, 12 nodes). Healthy-backend node-weeks span
# 13–48% unanswered (median 30%, IQR 20–34%), so the TM-2370 placeholder 10%
# failed 17/17 healthy node-weeks — no discriminative power. 40% passes about
# four of five healthy node-weeks while still failing the worst tail; ratchet
# down as Wiki-layer coverage matures. Still overridable per node.
UNANSWERED_MAX_PCT="${NUNCHI_BENCH_UNANSWERED_MAX_PCT:-40}"
# #2823 — a node within this many points of the threshold (either side) is
# BORDERLINE, not PASS/FAIL: one 43-question run cannot tell 38% from 42% apart
# (2026-11-16: 41% FAIL one week after 27% PASS, one question from the line).
# Integer 0..10, default 2; 0 turns the band off. No band once the threshold is
# 100% or more — that calibration means "never fail on unanswered".
BORDERLINE_PCT="${NUNCHI_BENCH_BORDERLINE_PCT:-2}"
case "$BORDERLINE_PCT" in ''|*[!0-9]*) BORDERLINE_PCT=2 ;; esac
[ "$BORDERLINE_PCT" -le 10 ] 2>/dev/null || BORDERLINE_PCT=2
synth_model="$(python3 "$HERE/nunchi.py" synth-model </dev/null 2>/dev/null | head -n1 | tr -cd 'A-Za-z0-9._:[]-')"
[ -n "$synth_model" ] || synth_model=unknown
synth_cli="$(timeout 10 claude --version </dev/null 2>/dev/null | head -n1 | awk '{print $1}' | tr -cd 'A-Za-z0-9._-')"
[ -n "$synth_cli" ] || synth_cli=unavailable
unanswered_pct=0
[ "$pos_valid" -gt 0 ] && unanswered_pct=$(( unanswered * 100 / pos_valid ))
{
  echo "## bench-summary ($(date -Is))"
  echo "- queries: $total"
  echo "- valid: $valid"
  echo "- invalid: $invalid"
  # #2824 — which model the claude synthesis lane was configured with, and
  # the CLI that resolved it ("haiku" is an alias whose target moves with CLI
  # updates), so a week-over-week shift can be told apart from a model swap.
  echo "- synth backend/model: claude $synth_model (cli $synth_cli)"
  # #827 / TM-2339 — the Phase 2 gate counts "queries only Honcho answered".
  # TM-2029 gave durable cross-node knowledge to the Wiki, so the honest
  # denominator is "neither nunchi nor Wiki answered", not "nunchi alone".
  echo "- answered by nunchi: $by_nunchi"
  echo "- answered by wiki: $by_wiki"
  echo "- unanswered (gate candidates): $unanswered"
  # #2434 — a timed-out Wiki layer inflates "unanswered" without saying so.
  # Advisory only: the verdict rules below are unchanged.
  if [ "$wiki_consulted" -gt 0 ]; then
    echo "- wiki layer: consulted $wiki_consulted, timeouts $wiki_timeouts, errors $wiki_errors (timeout ${WIKI_TIMEOUT}s)"
    [ "$wiki_timeouts" -gt 0 ] \
      && echo "- ⚠️ wiki layer timed out on $wiki_timeouts/$wiki_consulted rows — unanswered is overstated; raise NUNCHI_BENCH_WIKI_TIMEOUT_SEC or \$NUNCHI_HOME/bench-wiki-timeout-sec on this node"
  fi
  # TM-2370 P1-A — positive and negative-control rows are scored separately.
  # A negative-control row answered by any layer is a fabrication: the question
  # has no true answer, so producing one is the failure mode the gate exists to
  # catch, not a coverage win.
  if [ "$neg_valid" -gt 0 ]; then
    echo "- positive rows (valid): $pos_valid"
    echo "- negative-control rows (valid): $neg_valid"
    echo "- correct rejections: $correct_reject"
    echo "- fabrications (부정형 조작): $fabricated"
  fi
  [ "$bh_total" -gt 0 ] \
    && echo "- backend attempts during run: $bh_total (failed: $bh_failed)"
  [ "$resynth_tried" -gt 0 ] \
    && echo "- wiki re-synthesis (#2823): tried $resynth_tried, recovered $resynth_ok"
  [ "$trace_rows" -gt 0 ] \
    && echo "- retrieval trace (#2885): $trace_rows positive rows; no peer facts $trace_no_facts, no verbatim excerpt $trace_no_verbatim, neither $trace_empty"
  echo "- unanswered rate: ${unanswered_pct}% of $pos_valid positive (threshold ≤${UNANSWERED_MAX_PCT}%)"
  # The verdict is advisory and never changes the exit code. bench.sh is a cron
  # job on every node and #1078 already settled that the bench is not the
  # failing unit — a failing gate must not turn into fleet-wide cron noise.
  if [ "$invalid" -gt 0 ]; then
    verdict="INDETERMINATE — sample contaminated ($invalid invalid)"
  elif [ "$backend_degraded" = yes ]; then
    verdict="INDETERMINATE — synthesis backend degraded during run ($bh_failed/$bh_total attempts failed)"
  elif [ "$fabricated" -gt 0 ]; then
    verdict="FAIL — $fabricated fabrication(s) on negative controls (hard fail)"
  elif [ "$pos_valid" -eq 0 ]; then
    verdict="INDETERMINATE — no positive rows"
  elif [ "$BORDERLINE_PCT" -gt 0 ] && [ "$UNANSWERED_MAX_PCT" -lt 100 ] \
     && [ "$unanswered_pct" -ge $(( UNANSWERED_MAX_PCT - BORDERLINE_PCT )) ] \
     && [ "$unanswered_pct" -le $(( UNANSWERED_MAX_PCT + BORDERLINE_PCT )) ]; then
    verdict="BORDERLINE — unanswered ${unanswered_pct}% within ±${BORDERLINE_PCT} of ${UNANSWERED_MAX_PCT}% (sample-noise band; not a FAIL)"
  elif [ "$unanswered_pct" -gt "$UNANSWERED_MAX_PCT" ]; then
    verdict="FAIL — unanswered ${unanswered_pct}% > ${UNANSWERED_MAX_PCT}%"
  else
    verdict="PASS"
  fi
  echo "- gate verdict: $verdict"
  # #2885 — only on a repeating node; the gate above is this pass alone.
  [ "$BENCH_REPEAT" = 1 ] \
    || echo "- repeat (#2885): pass $BENCH_PASS of $BENCH_REPEAT — passes 2..$BENCH_REPEAT in bench-$BENCH_DAY.rK.md, compared by bench-compare.py as a per-question majority"
  if [ "$invalid" -gt 0 ]; then
    # The parity gate counts "기록 없음" answers. An INVALID row has none, so
    # leaving it in the sample makes a dead backend look like a perfect score.
    echo "- ⚠️ SAMPLE CONTAMINATED — exclude this node's run from the Phase 2"
    echo "  parity gate (#827) until the backend is healthy. Invalid rows"
    echo "  produce no \"기록 없음\" and would otherwise score as best-in-fleet."
  fi
  echo
} >> "$OUT"

wiki_note=
[ "$wiki_timeouts" -gt 0 ] && wiki_note=" wiki_timeouts=$wiki_timeouts/$wiki_consulted"
echo "bench written: $OUT (valid=$valid invalid=$invalid) gate=$verdict$wiki_note"

# #2885 — passes 2..N, one after another, from pass 1 only. Each pass is a full run of this
# script with its own sheet, ledger and backend-health window (the pinned start time of a
# harness belongs to pass 1). A failed pass does not change pass 1's exit status: its sheet
# and gate are already written.
if [ "$BENCH_PASS" = 1 ] && [ "$BENCH_REPEAT" -gt 1 ]; then
  pass=2
  while [ "$pass" -le "$BENCH_REPEAT" ]; do
    env -u NUNCHI_BENCH_START_UTC NUNCHI_BENCH_PASS="$pass" NUNCHI_BENCH_DAY="$BENCH_DAY" \
      NUNCHI_BENCH_REPEAT="$BENCH_REPEAT" bash "$0" </dev/null || true
    pass=$((pass + 1))
  done
fi
