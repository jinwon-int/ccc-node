#!/usr/bin/env bash
# Regression tests for validate-harness.sh scratch-dir hermeticity (#565).
# Usage: bash scripts/validate-harness.test.sh   (exit 0 = all pass)
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VALIDATE="$ROOT/scripts/validate-harness.sh"
pass=0; fail=0
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }

HOSTILE="$(mktemp -d)"
trap 'rm -rf "$HOSTILE" 2>/dev/null || true' EXIT
# A stale fixed-name artifact left by "another account" in the shared temp dir.
# Before #565, both the harness (rendered.json) and its child tests
# (checkpoint-guard.out) opened fixed names directly in ${TMPDIR:-/tmp} and
# false-FAILed on such hostile state.
touch "$HOSTILE/rendered.json" "$HOSTILE/checkpoint-guard.out"
chmod 000 "$HOSTILE/rendered.json" "$HOSTILE/checkpoint-guard.out" 2>/dev/null || true

# --print-scratch emits one path per line so whitespace in a valid scratch
# root cannot break parsing (review finding on #565).
mapfile -t scratch < <(TMPDIR="$HOSTILE" bash "$VALIDATE" --print-scratch)
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
tmp="${scratch[0]:-}"
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
tmpdir="${scratch[1]:-}"
# NOTE: mktemp -d honours the caller TMPDIR, so the private dir may be NESTED
# under it — that is fine: hermeticity comes from the fresh unique 0700 dir,
# not its parent. What must never happen is using the caller dir ITSELF (where
# the stale fixed-name artifacts live).
ok "validate resolves a private scratch dir, never the caller TMPDIR itself" \
  '[ -n "$tmp" ] && [ "$tmp" != "$HOSTILE" ]'
ok "validate exports the private scratch as TMPDIR for child tests" \
  '[ "$tmpdir" = "$tmp" ]'
ok "scratch dir is cleaned up on exit" '[ ! -d "$tmp" ]'

# A valid scratch root MAY contain whitespace; the contract must hold there too.
HOSTILE_WS="$HOSTILE/review tmp with spaces"
mkdir -p "$HOSTILE_WS"
mapfile -t scratch_ws < <(TMPDIR="$HOSTILE_WS" bash "$VALIDATE" --print-scratch)
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
tmp_ws="${scratch_ws[0]:-}"
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
tmpdir_ws="${scratch_ws[1]:-}"
ok "whitespace scratch root: private dir resolved, not the caller dir itself" \
  '[ -n "$tmp_ws" ] && [ "$tmp_ws" != "$HOSTILE_WS" ]'
ok "whitespace scratch root: TMPDIR exported and parsed intact" \
  '[ "$tmpdir_ws" = "$tmp_ws" ]'

# --- #1064: the runner scrubs the node's harness env before each suite --------
# Three suites failed on every live node while CI stayed green, because the
# per-suite guard (#1023) only reaches suites that source test-stub.sh. The
# isolation now lives in the runner, so assert it there.
RUN_SUITE_SRC="$(sed -n '/^run_suite() {/,/^}/p' "$VALIDATE")"
# If run_suite is renamed or removed, fail loudly instead of silently passing an
# empty extraction.
ok "run_suite helper is present in validate-harness.sh" \
  '[ -n "$RUN_SUITE_SRC" ] && grep -q "env \${scrub\[@\]" <<<"$RUN_SUITE_SRC"'

PROBE="$HOSTILE/probe.sh"
cat > "$PROBE" <<'PROBE_EOF'
printf 'CCC=[%s] NUNCHI=[%s] KEEP=[%s] TMPDIR=[%s]\n' \
  "${CCC_PROBE_LEAK:-unset}" "${NUNCHI_PROBE_LEAK:-unset}" \
  "${UNRELATED_PROBE_KEEP:-unset}" "${TMPDIR:-unset}"
PROBE_EOF

# shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
probe_out="$(
  export CCC_PROBE_LEAK=leaked NUNCHI_PROBE_LEAK=leaked \
         UNRELATED_PROBE_KEEP=kept TMPDIR="$HOSTILE"
  eval "$RUN_SUITE_SRC"
  run_suite "$PROBE"
)"
ok "CCC_* from the live node does not reach the suite" \
  '[[ "$probe_out" == *"CCC=[unset]"* ]]'
ok "NUNCHI_* from the live node does not reach the suite" \
  '[[ "$probe_out" == *"NUNCHI=[unset]"* ]]'
ok "unrelated environment is left alone" \
  '[[ "$probe_out" == *"KEEP=[kept]"* ]]'
# The runner deliberately exports its private scratch as TMPDIR (#565); the
# scrub must not take it out along with the harness vars.
ok "TMPDIR still reaches the suite" \
  '[[ "$probe_out" == *"TMPDIR=[$HOSTILE]"* ]]'

# With nothing to scrub the helper must still run the suite (empty-array
# expansion under `set -u`).
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
probe_clean="$(
  eval "$RUN_SUITE_SRC"
  env -u CCC_PROBE_LEAK -u NUNCHI_PROBE_LEAK bash -c "$(declare -f run_suite); run_suite '$PROBE'"
)"
ok "no harness vars set: suite still runs" '[[ "$probe_clean" == *"CCC=[unset]"* ]]'

# --- #1484: the plan is DISCOVERED, not hand-listed --------------------------
# HARNESS_SUITES / UMASK_SUITES / PY_COMPILE_FILES / SC_SCOPE used to be
# explicit arrays (almost every commit to the script in the 30 days before
# #1484 was list maintenance) with a registration guard proving the suite
# list was redundant with `git ls-files`. discover_plan now derives all four from the index plus
# small guarded manifests. Run the real extracted block inside a fixture repo
# with fixture manifests and pin every rule and guard.
DISCOVERY_SRC="$(sed -n '/^# --- discovery (#1484)/,/^# --- end discovery/p' "$VALIDATE")"
ok "discovery block is present in validate-harness.sh" \
  '[ -n "$DISCOVERY_SRC" ] && grep -q "^discover_plan() {" <<<"$DISCOVERY_SRC"'

DFIX="$HOSTILE/discovery-fixture"
mkdir -p "$DFIX/a" "$DFIX/b" "$DFIX/c" "$DFIX/bridge" "$DFIX/vendor" "$DFIX/extra"
printf '#!/usr/bin/env bash\n# harness: umask-rerun\n# more header\nset -u\n' > "$DFIX/a/one.test.sh"
# Marker AFTER the first non-comment line: not a header declaration, must not count.
printf '#!/usr/bin/env bash\nset -u\n# harness: umask-rerun\n' > "$DFIX/a/two.test.sh"
printf '#!/usr/bin/env bash\n' > "$DFIX/b/skip.test.sh"
printf 'echo no shebang here\n' > "$DFIX/c/noshebang.test.sh"
printf 'x = 1\n' > "$DFIX/x.py"
printf 'y = 1\n' > "$DFIX/bridge/y.py"
printf 'z = 1\n' > "$DFIX/vendor/z.py"
for f in "$DFIX/s1.sh" "$DFIX/s2.sh" "$DFIX/extra/hook"; do printf '#!/bin/sh\n' > "$f"; done
git -C "$DFIX" init -q 2>/dev/null
git -C "$DFIX" add -A 2>/dev/null
# An untracked suite must stay invisible: discovery reads the index, not the tree.
printf '#!/usr/bin/env bash\n' > "$DFIX/c/untracked.test.sh"

disco_probe() { # <manifest assignments> -> ERR/RC/array dump of one discover_plan run
  (
    cd "$DFIX" || exit 1
    err() { echo "ERR: $*"; }
    say() { echo "SAY: $*"; }
    fail=0
    eval "$1"
    eval "$DISCOVERY_SRC"
    discover_plan; echo "RC=$?"
    printf 'SUITE=%s\n' ${HARNESS_SUITES[@]+"${HARNESS_SUITES[@]}"}
    printf 'UMASK=%s\n' ${UMASK_SUITES[@]+"${UMASK_SUITES[@]}"}
    printf 'PY=%s\n' ${PY_COMPILE_FILES[@]+"${PY_COMPILE_FILES[@]}"}
    printf 'SC=%s\n' ${SC_SCOPE[@]+"${SC_SCOPE[@]}"}
    echo "EXCLUDED=$HARNESS_EXCLUDED_N"
  )
}
FIX_MANIFEST='HARNESS_EXCLUDE=(b/skip.test.sh); UMASK_MARKER="# harness: umask-rerun";
  PY_COMPILE_EXCLUDE=(bridge/ vendor/); SC_SCOPE_EXTRA=(extra/hook)'
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
disco_out="$(disco_probe "$FIX_MANIFEST")"
ok "suites = every tracked *.test.sh in index order minus HARNESS_EXCLUDE (untracked stays invisible)" \
  '[ "$(grep "^SUITE=" <<<"$disco_out" | tr "\n" " ")" = "SUITE=a/one.test.sh SUITE=a/two.test.sh SUITE=c/noshebang.test.sh " ]'
ok "excluded suite is counted, not run" 'grep -Fxq "EXCLUDED=1" <<<"$disco_out"'
ok "a suite without a shebang is a discovery finding" \
  'grep -Fxq "ERR: test suite has no shebang line: c/noshebang.test.sh" <<<"$disco_out" && grep -Fxq "RC=1" <<<"$disco_out"'
ok "umask set = suites with the marker in the leading comment block only" \
  '[ "$(grep "^UMASK=" <<<"$disco_out" | tr "\n" " ")" = "UMASK=a/one.test.sh " ]'
ok "py_compile = tracked *.py minus PY_COMPILE_EXCLUDE prefixes" \
  '[ "$(grep "^PY=" <<<"$disco_out" | tr "\n" " ")" = "PY=x.py " ]'
# *.test.sh files are *.sh too, so suites are linted as well (as on main).
# Nothing is carved out: the SC_WARN_BASELINE ratchet is retired (#1510).
ok "shellcheck scope = every tracked *.sh + SC_SCOPE_EXTRA (no baseline)" \
  '[ "$(grep "^SC=" <<<"$disco_out" | tr "\n" " ")" = "SC=a/one.test.sh SC=a/two.test.sh SC=b/skip.test.sh SC=c/noshebang.test.sh SC=extra/hook SC=s1.sh SC=s2.sh " ]'
ok "no stale-manifest finding when every manifest entry is tracked" \
  '! grep -q "^ERR: stale" <<<"$disco_out"'

# Stale manifest entries (file gone / never tracked) must fail, not rot.
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
stale_out="$(disco_probe 'HARNESS_EXCLUDE=(b/gone.test.sh); UMASK_MARKER="# harness: umask-rerun";
  PY_COMPILE_EXCLUDE=(bridge/); SC_SCOPE_EXTRA=(extra/nope extra/hook)')"
ok "stale HARNESS_EXCLUDE entry is a finding" \
  'grep -Fxq "ERR: stale HARNESS_EXCLUDE entry (not tracked): b/gone.test.sh" <<<"$stale_out"'
ok "stale SC_SCOPE_EXTRA entry is a finding; tracked entries are not" \
  'grep -Fxq "ERR: stale SC_SCOPE_EXTRA entry (not tracked): extra/nope" <<<"$stale_out" && ! grep -Fq "not tracked): extra/hook" <<<"$stale_out"'

# The umask-0002 contract (#770) must never silently lose all coverage.
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
nomarker_out="$(disco_probe 'HARNESS_EXCLUDE=(); UMASK_MARKER="# harness: never-declared";
  PY_COMPILE_EXCLUDE=(bridge/); SC_SCOPE_EXTRA=()')"
ok "an empty umask-rerun set is a finding" \
  'grep -q "^ERR: no suite declares .# harness: never-declared." <<<"$nomarker_out"'

# Without git there is no index to discover from: fail closed (empty plan +
# finding), never a silently green run with zero suites.
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
nogit_out="$(
  cd "$DFIX" || exit 1
  err() { echo "ERR: $*"; }
  say() { echo "SAY: $*"; }
  git() { return 1; }
  eval "$FIX_MANIFEST"
  eval "$DISCOVERY_SRC"
  discover_plan; echo "RC=$?"
  echo "N=${#HARNESS_SUITES[@]}"
)"
ok "git unavailable: discovery fails closed with an empty plan" \
  'grep -q "^ERR: git is required" <<<"$nogit_out" && grep -Fxq "RC=1" <<<"$nogit_out" && grep -Fxq "N=0" <<<"$nogit_out"'

# Real repo: the discovered plan must equal the tracked set (HARNESS_EXCLUDE is
# empty today), carry no finding, and every umask-rerun suite must really
# declare the marker in its header. Asserted via the --dump-plan seam so it
# fails in milliseconds rather than only at the end of a full harness run.
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
plan_out="$(cd "$ROOT" && bash "$VALIDATE" --dump-plan; echo "RC=$?")"
ok "--dump-plan on the real repo exits 0 with no FAIL line" \
  'grep -Fxq "RC=0" <<<"$plan_out" && ! grep -q "^FAIL:" <<<"$plan_out"'
ok "real repo: discovered suites == git ls-files *.test.sh" \
  'diff <(awk -F"\t" "\$1==\"suite\"{print \$2}" <<<"$plan_out") <(cd "$ROOT" && git ls-files "*.test.sh") >/dev/null'
ok "real repo: every umask-rerun suite carries the marker on a header line" \
  '[ "$(grep -c "^umask-rerun" <<<"$plan_out")" -gt 0 ] && ! grep -q . <<<"$(awk -F"\t" "\$1==\"umask-rerun\"{print \$2}" <<<"$plan_out" | while IFS= read -r s; do grep -Fxq "# harness: umask-rerun" "$ROOT/$s" || echo "$s"; done)"'
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
TAB=$'\t'
ok "real repo: py_compile scope excludes bridge/ and is non-empty" \
  '[ "$(grep -c "^py_compile" <<<"$plan_out")" -gt 0 ] && ! grep -q "^py_compile${TAB}bridge/" <<<"$plan_out"'
ok "real repo: warning-level shellcheck scope includes the suffix-less git hook" \
  'grep -Fxq "shellcheck-warning${TAB}scripts/git-hooks/managed-checkout-guard" <<<"$plan_out"'
# #1510 retired the SC_WARN_BASELINE ratchet: the warning-level scope is the
# whole tracked *.sh set plus the suffix-less extras, with nothing carved out.
ok "real repo: warning-level shellcheck scope == every tracked *.sh + SC_SCOPE_EXTRA (no baseline)" \
  'diff <(awk -F"\t" "\$1==\"shellcheck-warning\"{print \$2}" <<<"$plan_out") <(cd "$ROOT" && git ls-files -- "*.sh" scripts/git-hooks/managed-checkout-guard) >/dev/null'
ok "the SC_WARN_BASELINE manifest and its ratchet are gone from validate-harness.sh" \
  '! grep -q "SC_WARN_BASELINE=" "$VALIDATE" && ! grep -q "ratchet:" "$VALIDATE"'

# --- #1510: a NEW warning in ANY tracked script fails the static phase --------
# With the baseline retired there is no list a finding can hide in. Run the
# real discovery + shellcheck blocks inside a fixture repo (same sandbox
# pattern as the discovery tests above): a clean tree passes, and adding one
# tracked script with a warning-level finding (SC2034, the very code the old
# baseline was full of) turns the phase red while the error-level backstop
# stays green — proving it is the warning-level bar that caught it.
SC_SRC="$(sed -n '/^# 3) shellcheck — warning level/,/^# 3b) python syntax/p' "$VALIDATE")"
ok "shellcheck block (check 3/3a) is present in validate-harness.sh" \
  '[ -n "$SC_SRC" ] && grep -q "severity=warning" <<<"$SC_SRC" && grep -q "severity=error" <<<"$SC_SRC"'
if command -v shellcheck >/dev/null 2>&1; then
  SCFIX="$HOSTILE/shellcheck-fixture"
  mkdir -p "$SCFIX"
  printf '#!/usr/bin/env bash\n# harness: umask-rerun\nset -u\n' > "$SCFIX/a.test.sh"
  printf '#!/usr/bin/env bash\nprintf "%%s\\n" "clean"\n' > "$SCFIX/clean.sh"
  git -C "$SCFIX" init -q 2>/dev/null
  git -C "$SCFIX" add -A 2>/dev/null
  SC_MANIFEST='HARNESS_EXCLUDE=(); UMASK_MARKER="# harness: umask-rerun"; PY_COMPILE_EXCLUDE=(); SC_SCOPE_EXTRA=()'
  sc_probe() { # <fixture-root> -> SAY/ERR lines of discovery + shellcheck, then FAIL=<0|1>
    (
      cd "$1" || exit 1
      err() { echo "ERR: $*"; fail=1; }
      say() { echo "SAY: $*"; }
      fail=0
      eval "$SC_MANIFEST"
      eval "$DISCOVERY_SRC"
      discover_plan
      eval "$SC_SRC"
      echo "FAIL=$fail"
    )
  }
  # shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
  sc_clean_out="$(sc_probe "$SCFIX")"
  ok "clean tree: warning-level shellcheck passes with every tracked script in scope" \
    'grep -Fxq "FAIL=0" <<<"$sc_clean_out" && grep -Fxq "SAY:   ok clean.sh" <<<"$sc_clean_out" && grep -Fxq "SAY:   ok a.test.sh" <<<"$sc_clean_out"'
  ok "clean tree: scope line reports every tracked script and no baseline" \
    'grep -Fxq "SAY:   ok warning-level scope: 2 script(s) (every tracked *.sh + 0 extra, no baseline)" <<<"$sc_clean_out"'
  # One new tracked script carrying a warning-level finding.
  printf '#!/usr/bin/env bash\nunused_here=1\n' > "$SCFIX/warn.sh"
  git -C "$SCFIX" add -A 2>/dev/null
  # shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
  sc_warn_out="$(sc_probe "$SCFIX")"
  ok "a new warning-level finding in a tracked script fails the phase" \
    'grep -Fxq "FAIL=1" <<<"$sc_warn_out" && grep -Fxq "ERR: shellcheck: warn.sh" <<<"$sc_warn_out"'
  ok "the failing script is named; the clean ones still report ok" \
    'grep -Fxq "SAY:   ok clean.sh" <<<"$sc_warn_out" && ! grep -Fxq "SAY:   ok warn.sh" <<<"$sc_warn_out"'
  ok "the error-level backstop alone would not have caught it (warning-level bar is load-bearing)" \
    'grep -Fq "SAY:   ok repo-wide shellcheck (severity=error, 3 scripts)" <<<"$sc_warn_out"'
  # An untracked script stays out of scope: discovery reads the index.
  printf '#!/usr/bin/env bash\nalso_unused=1\n' > "$SCFIX/untracked.sh"
  git -C "$SCFIX" rm -q --cached warn.sh 2>/dev/null; rm -f "$SCFIX/warn.sh"
  # shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
  sc_untracked_out="$(sc_probe "$SCFIX")"
  ok "an untracked script is not linted (index, not tree)" \
    'grep -Fxq "FAIL=0" <<<"$sc_untracked_out" && ! grep -Fq "untracked.sh" <<<"$sc_untracked_out"'

  # --- #2611: quick phase lints only what changed since the base ref --------
  # A warning committed INTO the base is out of quick scope (the full phase
  # still reports it); a warning added after the base is caught; with no
  # resolvable base the quick phase falls back to the full scope.
  rm -f "$SCFIX/untracked.sh"
  printf '#!/usr/bin/env bash\nold_unused=1\n' > "$SCFIX/old-warn.sh"
  git -C "$SCFIX" add -A 2>/dev/null
  git -C "$SCFIX" -c user.name=t -c user.email=t@example.invalid -c commit.gpgsign=false commit -qm base 2>/dev/null
  sc_base="$(git -C "$SCFIX" rev-parse HEAD)"
  printf '#!/usr/bin/env bash\nnew_unused=1\n' > "$SCFIX/new-warn.sh"
  git -C "$SCFIX" add -A 2>/dev/null
  # shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
  sc_full_out="$(sc_probe "$SCFIX")"
  ok "full phase: both the old and the new warning fail" \
    'grep -Fxq "ERR: shellcheck: old-warn.sh" <<<"$sc_full_out" && grep -Fxq "ERR: shellcheck: new-warn.sh" <<<"$sc_full_out"'
  # shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
  sc_quick_out="$(phase_quick=1 CCC_HARNESS_QUICK_BASE="$sc_base" sc_probe "$SCFIX")"
  ok "quick phase: the warning added after the base fails" \
    'grep -Fxq "FAIL=1" <<<"$sc_quick_out" && grep -Fxq "ERR: shellcheck: new-warn.sh" <<<"$sc_quick_out"'
  ok "quick phase: files unchanged since the base are not linted" \
    '! grep -Fq "old-warn.sh" <<<"$sc_quick_out" && ! grep -Fq "SAY:   ok clean.sh" <<<"$sc_quick_out"'
  ok "quick phase: the scope line names the changed count" \
    'grep -Fq "SAY:   ok warning-level scope (quick): 1 changed script(s) of " <<<"$sc_quick_out"'
  # shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
  sc_nobase_out="$(phase_quick=1 CCC_HARNESS_QUICK_BASE=no-such-ref sc_probe "$SCFIX")"
  ok "quick phase: an unresolvable base falls back to the full scope" \
    'grep -Fq "no base ref resolved" <<<"$sc_nobase_out" && grep -Fxq "ERR: shellcheck: old-warn.sh" <<<"$sc_nobase_out"'
else
  echo "SKIP: shellcheck absent — fail-on-new-warning fixture not exercised (CI installs shellcheck)"
fi

# --- #2611: the quick phase skips only an explicit, live list of slow suites ---
QS_SRC="$(sed -n '/^QUICK_SKIP_SUITES=(/,/^)/p' "$VALIDATE")"
mapfile -t qs_entries < <(sed -n 's/^  \(scripts\/[^ ]*\.py\)$/\1/p' <<<"$QS_SRC")
ok "QUICK_SKIP_SUITES is present and non-empty" '[ "${#qs_entries[@]}" -gt 0 ]'
qs_stale=""
for e in "${qs_entries[@]}"; do
  grep -qF "quick_skips $e" "$VALIDATE" && grep -qE "python3 $e( |\$)" "$VALIDATE" || qs_stale="$qs_stale $e"
done
ok "every QUICK_SKIP_SUITES entry is a live, quick_skips-guarded invocation (no stale entry)" '[ -z "$qs_stale" ]'
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
qs_unlisted="$(grep -oE "quick_skips scripts/[^ ;]+" "$VALIDATE" | awk '{print $2}' | sort -u | while read -r s; do grep -qxF "$s" <<<"$(printf '%s\n' "${qs_entries[@]}")" || echo "$s"; done)"
ok "every quick_skips call names a listed suite" '[ -z "$qs_unlisted" ]'
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
bogus_phase_out="$(CCC_HARNESS_PHASE=bogus bash "$VALIDATE" 2>&1)"
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
bogus_phase_rc=$?
ok "an unknown CCC_HARNESS_PHASE names quick among the valid phases" \
  '[ "$bogus_phase_rc" = 2 ] && grep -qF "static|quick|hook-tests|all" <<<"$bogus_phase_out"'

# --- suite summary-line contract ------------------------------------------
# The harness echoes each suite's own `PASS=<n> FAIL=<n>` tally. A suite that
# omits it used to still print "ok" with a blank count, so an empty run looked
# like a passing one. suite_summary() now demands the line.
SUMMARY_SRC="$(sed -n '/^suite_summary() {/,/^}$/p' "$VALIDATE")"
ok "suite_summary is present in validate-harness.sh" \
  '[ -n "$SUMMARY_SRC" ] && grep -q "PASS=\[0-9\]" <<<"$SUMMARY_SRC"'

summary_probe() { # <suite-output> -> "OK ..." / "ERR ..."
  (
    eval "$SUMMARY_SRC"
    err() { echo "ERR: $*"; }
    say() { echo "SAY: $*"; }
    printf '%s\n' "$1" >"$TMPD/probe.out"
    suite_summary "$TMPD/probe.out" "some/suite.test.sh"
  )
}
TMPD="$(mktemp -d)"; trap 'rm -rf "$TMPD"' EXIT

# shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
conforming="$(summary_probe 'PASS=12 FAIL=0')"
ok "a conforming tally is reported next to the suite name" \
  '[[ "$conforming" == "SAY:   ok PASS=12 FAIL=0 some/suite.test.sh" ]]'

# The exact defect this guard exists for: six suites printed the lowercase
# variant, which the old `grep -E 'PASS='` missed and rendered as a blank.
# shellcheck disable=SC2034
lowercase="$(summary_probe 'pass=12 fail=0')"
ok "a lowercase pass=/fail= variant is rejected, not silently blank" \
  '[[ "$lowercase" == ERR:* ]] && grep -q "no .PASS=<n> FAIL=<n>. summary line" <<<"$lowercase"'

# shellcheck disable=SC2034
missing="$(summary_probe 'some unrelated output')"
ok "a suite with no summary line at all is rejected" '[[ "$missing" == ERR:* ]]'

# Guard against a partial match resurrecting the blank-count bug — e.g. a
# suite that mentions PASS= mid-line without a real tally.
# shellcheck disable=SC2034
partial="$(summary_probe 'checking PASS= handling')"
ok "a partial PASS= mention does not count as a summary" '[[ "$partial" == ERR:* ]]'

# --- #1476: subdirectory hooks reach the referenced-hook checks ---------------
# The REFS regex used to exclude `/`, so a hook wired as
# /root/.claude/hooks/distill/pending-drain.sh never entered REFS and checks 6/6a
# silently skipped it. Run the real extracted blocks against a fixture tree.
REFS_SRC="$(sed -n '/^# 6) hooks referenced by settings/,/^done$/p' "$VALIDATE")"
INSTALL_SRC="$(sed -n '/^mapfile -t DEPLOYED /,/^done$/p' "$VALIDATE")"
ok "referenced-hooks block (check 6) is present in validate-harness.sh" \
  '[ -n "$REFS_SRC" ] && grep -q "^mapfile -t REFS " <<<"$REFS_SRC"'
ok "installed-hooks block (check 6a) is present in validate-harness.sh" \
  '[ -n "$INSTALL_SRC" ] && grep -q "setup.sh installs" <<<"$INSTALL_SRC"'

FIX="$TMPD/hooks-fixture"
mkdir -p "$FIX/claude/hooks/sub"
printf '#!/bin/sh\n' > "$FIX/claude/hooks/top.sh"
printf '#!/bin/sh\n' > "$FIX/claude/hooks/sub/dir-hook.sh"
cat > "$FIX/claude/settings.base.json" <<'JSON'
{"hooks":{"SessionStart":[{"hooks":[
  {"type":"command","command":"bash /root/.claude/hooks/top.sh"},
  {"type":"command","command":"bash /root/.claude/hooks/sub/dir-hook.sh >/dev/null 2>&1 &"}
]}]}}
JSON
cat > "$FIX/claude/hooks/enforcement-overlay.json" <<'JSON'
{"hooks":{"Stop":[{"hooks":[{"type":"command","command":"bash /root/.claude/hooks/../escape.sh"}]}]}}
JSON

VALIDATE_LIB="$ROOT/scripts/lib/harness-paths.sh"
refs_probe() { # <fixture-root> -> check 6 + 6a output with stubbed say/err
  (
    cd "$1" || exit 1
    # The extracted 6a block walks "$ROOT"; point it at the fixture for this
    # subshell only (SC2030/SC2031: that locality is the intent).
    # shellcheck disable=SC2030,SC2031
    ROOT="$1"
    err() { echo "ERR: $*"; }
    say() { echo "SAY: $*"; }
    # shellcheck source=lib/harness-paths.sh disable=SC1091
    . "$VALIDATE_LIB"
    eval "$REFS_SRC"
    eval "$INSTALL_SRC"
    printf 'REFS=%s\n' "${REFS[@]}"
  )
}
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
subdir_out="$(refs_probe "$FIX")"
ok "subdirectory hook referenced in settings enters REFS" \
  'grep -Fxq "REFS=/root/.claude/hooks/sub/dir-hook.sh" <<<"$subdir_out"'
ok "top-level hook still enters REFS" \
  'grep -Fxq "REFS=/root/.claude/hooks/top.sh" <<<"$subdir_out"'
ok "subdirectory hook present on disk passes check 6 by its relative path" \
  'grep -Fxq "SAY:   ok claude/hooks/sub/dir-hook.sh" <<<"$subdir_out"'
ok "subdirectory hook is matched against the hook-tree walk by its relative path (6a)" \
  'grep -Fxq "SAY:   ok setup.sh installs sub/dir-hook.sh" <<<"$subdir_out"'
ok "top-level hook still passes 6/6a" \
  'grep -Fxq "SAY:   ok claude/hooks/top.sh" <<<"$subdir_out" && grep -Fxq "SAY:   ok setup.sh installs top.sh" <<<"$subdir_out"'
ok "a .. segment in a hook reference is an error, not a silent skip" \
  'grep -Fq "ERR: settings hook reference escapes the hook tree: /root/.claude/hooks/../escape.sh" <<<"$subdir_out"'
# Every ERR line concerns the traversal reference (6 rejects it, 6a cannot find it
# in the walk); the well-formed top-level and subdirectory hooks raise none.
ok "no error is raised for the well-formed hooks in the fixture" \
  '! grep -q . <<<"$(grep "^ERR:" <<<"$subdir_out" | grep -Fv "../escape.sh")"'

# Remove the subdirectory hook: it must now be reported missing by 6 AND 6a.
rm -f "$FIX/claude/hooks/sub/dir-hook.sh"
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertions
missing_out="$(refs_probe "$FIX")"
ok "a referenced subdirectory hook missing from disk fails check 6" \
  'grep -Fq "ERR: settings references missing hook: /root/.claude/hooks/sub/dir-hook.sh (claude/hooks/sub/dir-hook.sh)" <<<"$missing_out"'
ok "a referenced subdirectory hook missing from the walk fails check 6a" \
  'grep -Fq "ERR: setup.sh does not install referenced hook: sub/dir-hook.sh" <<<"$missing_out"'

# --- #1548: membership checks must consume a large producer completely ------
# Exercise the real reference and full-tree checks, with an inventory larger
# than a pipe buffer. The physical tree stays small so this fixture is cheap.
PARITY_SRC="$(sed -n '/^tree_parity_ok=1$/,/^\[ "$tree_parity_ok" = 1 \]/p' "$VALIDATE")"
ok "full-tree parity block is present" '[ -n "$PARITY_SRC" ]'
LARGE_FIX="$TMPD/large-hooks"
mkdir -p "$LARGE_FIX/claude/hooks/lib"
touch "$LARGE_FIX/claude/hooks/lib/autonomy-guard.sh" "$LARGE_FIX/claude/hooks/lib/absent.sh"
touch "$LARGE_FIX/claude/hooks/lib/README.md" "$LARGE_FIX/claude/hooks/lib/feed.test.py"
large_inventory_probe() {
  (
    cd "$LARGE_FIX" || exit 1
    # shellcheck disable=SC2030,SC2031
    ROOT="$LARGE_FIX"
    err() { echo "ERR: $*"; }
    say() { echo "SAY: $*"; }
    ccc_hook_tree_files() {
      local i
      local -a names=(lib/autonomy-guard.sh)
      for ((i=0; i<6000; i++)); do names+=("lib/long-fixture-hook-name-$i.sh"); done
      names+=(lib/final.sh)
      printf '%s\n' "${names[@]}"
    }
    REFS=(/root/.claude/hooks/lib/autonomy-guard.sh /root/.claude/hooks/lib/final.sh /root/.claude/hooks/lib/absent.sh)
    eval "$INSTALL_SRC"
    eval "$PARITY_SRC"
  )
}
# shellcheck disable=SC2034 # consumed by eval assertions.
large_out="$(large_inventory_probe)"
ok "first member in large inventory is accepted by reference check" \
  'grep -Fxq "SAY:   ok setup.sh installs lib/autonomy-guard.sh" <<<"$large_out"'
ok "last member in large inventory is accepted by reference check" \
  'grep -Fxq "SAY:   ok setup.sh installs lib/final.sh" <<<"$large_out"'
ok "present physical hook is never reported missing by parity check" \
  '! grep "^ERR:" <<<"$large_out" | grep -F autonomy-guard.sh >/dev/null'
ok "absent reference is still rejected" \
  'grep -Fq "ERR: setup.sh does not install referenced hook: lib/absent.sh" <<<"$large_out"'
ok "undeployed physical hook is still rejected" \
  'grep -Fq "ERR: claude/hooks/lib/absent.sh is not deployed" <<<"$large_out"'
ok "documented README exclusion remains accepted" \
  '! grep "^ERR:" <<<"$large_out" | grep -F README.md >/dev/null'
ok "documented python-test exclusion remains accepted (#3137)" \
  '! grep "^ERR:" <<<"$large_out" | grep -F feed.test.py >/dev/null'

# --- #2985: web-reader tools: line stays web-only (#2892 A isolation) ---------
WR_SRC="$(sed -n '/^web_reader_tools_check() {/,/^}/p' "$VALIDATE")"
ok "web_reader_tools_check helper is present in validate-harness.sh" \
  '[ -n "$WR_SRC" ]'
wr_probe() { # <tools-line|__none__> — prints the check's output, then RC=<n>
  local f="$HOSTILE/wr-agent.md"
  { echo '---'; echo 'name: web-reader'; echo 'description: probe'
    [ "$1" = __none__ ] || echo "tools: $1"; echo '---'; echo 'body'; } >"$f"
  ( fail=0; say() { printf 'SAY: %s\n' "$*"; }; err() { printf 'ERR: %s\n' "$*"; fail=1; }
    eval "$WR_SRC"; web_reader_tools_check "$f"; echo "RC=$?" )
}
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertion
wr_ok="$(wr_probe 'mcp__firecrawl__firecrawl_search, mcp__searxng__web_url_read, mcp__context7__query-docs, WebSearch, WebFetch')"
ok "web-only tools line passes" '[[ "$wr_ok" == "RC=0" ]]'
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertion
wr_bash="$(wr_probe 'WebFetch, Bash')"
ok "a shell tool on web-reader fails" \
  'grep -Fq "non-web tool '\''Bash'\''" <<<"$wr_bash" && grep -Fxq "RC=1" <<<"$wr_bash"'
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertion
wr_mixed="$(wr_probe 'WebSearch,Read, Agent ,WebFetch')"
ok "file and agent tools fail, whitespace around commas is ignored" \
  'grep -Fq "'\''Read'\''" <<<"$wr_mixed" && grep -Fq "'\''Agent'\''" <<<"$wr_mixed" && ! grep -Fq "'\''WebSearch'\''" <<<"$wr_mixed"'
# #3106: the fleet browser's two profile-free readers pass by exact name only.
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertion
wr_own="$(wr_probe 'mcp__firecrawl__firecrawl_scrape, mcp__fleet-browser__web_read_static, mcp__fleet-browser__web_read_rendered')"
ok "the two own-read fallback tools pass" '[[ "$wr_own" == "RC=0" ]]'
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertion
wr_drive="$(wr_probe 'WebFetch, mcp__fleet-browser__browser_navigate')"
ok "a tool that drives the logged-in fleet browser fails" \
  'grep -Fq "non-web tool '\''mcp__fleet-browser__browser_navigate'\''" <<<"$wr_drive" && grep -Fxq "RC=1" <<<"$wr_drive"'
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertion
wr_wild="$(wr_probe 'WebFetch, mcp__fleet-browser__*')"
ok "a fleet-browser wildcard fails" \
  'grep -Fq "non-web tool '\''mcp__fleet-browser__*'\''" <<<"$wr_wild" && grep -Fxq "RC=1" <<<"$wr_wild"'
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertion
wr_near="$(wr_probe 'WebFetch, mcp__fleet-browser__web_read_static_x')"
ok "a near-miss own-read tool name fails" 'grep -Fxq "RC=1" <<<"$wr_near"'
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertion
wr_none="$(wr_probe __none__)"
ok "a missing tools: line fails (it would inherit every tool)" \
  'grep -Fq "no tools: line" <<<"$wr_none" && grep -Fxq "RC=1" <<<"$wr_none"'
# shellcheck disable=SC2034  # referenced inside eval'd ok() assertion
wr_real="$( (fail=0; say() { :; }; err() { printf 'ERR: %s\n' "$*"; fail=1; }
  eval "$WR_SRC"; web_reader_tools_check "$ROOT/claude/agents/web-reader.md"; echo "RC=$?") )"
ok "real claude/agents/web-reader.md passes" '[[ "$wr_real" == "RC=0" ]]'

# Deliberately NOT asserted here: that all 81 registered suites honour the
# contract. Conformance is a property of a suite's *output*, and the source
# spellings vary legitimately (`echo "----"; echo "PASS=..."` on one line,
# `printf 'PASS=%d FAIL=%d\n'`, uppercase `$PASS`). A source grep gets that
# wrong in both directions. The harness enforces it on output, for every
# suite, on every run — that is the stronger check, so it is not duplicated
# with a weaker static approximation here.

echo "----"
echo "PASS=$pass FAIL=$fail"
[ "$fail" = "0" ]
