#!/usr/bin/env bash
# Harness self-validation — runnable locally and in CI.
# Validates the Claude Code harness template: settings JSON, hook scripts, hook tests,
# skill/agent frontmatter, and that hooks referenced by settings.json exist.
# Exit non-zero on any failure. shellcheck/bats are optional (skipped with a note if absent).
#
# What runs is DISCOVERED from the git index (#1484) — there is no hand-kept
# list of suites, python files or shellcheck targets to update any more:
#   hook-test suites    every tracked *.test.sh (byte order) minus HARNESS_EXCLUDE
#   umask-0002 re-runs  suites whose leading comment block carries the exact
#                       line `# harness: umask-rerun` (UMASK_MARKER)
#   py_compile          every tracked *.py outside PY_COMPILE_EXCLUDE prefixes
#   warning-level lint  every tracked *.sh plus SC_SCOPE_EXTRA (no baseline:
#                       the SC_WARN_BASELINE ratchet was burned down in #1510)
#   pytest pass         every tracked scripts/ python test named like pytest's
#                       python_files (test_*.py, *_test.py; pyproject.toml)
#                       minus PYTEST_EXCLUDE, in ONE pytest run (#3139)
# The manifests live in the "manifests (#1484)" block below; every entry is
# guarded (stale entry = FAIL). `--dump-plan` prints the discovered plan as
# `<kind><TAB><path>` lines and exits (equivalence/diff seam).
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT" || exit 1
# Private scratch dir. Validation writes fixed-name artifacts (rendered.json,
# rendered.json, htest.out, ...); pointing at a SHARED ${TMPDIR:-/tmp} makes
# runs collide with other users' stale copies — with fs.protected_regular the
# open is denied outright — and the run false-FAILs (observed on a shared
# worker node: /tmp/rendered.json left by another account). Always use a fresh private dir.
TMP="$(mktemp -d 2>/dev/null || mktemp -d -t ccc-validate 2>/dev/null)" \
  || { TMP="$ROOT/.harness-tmp.$$"; mkdir -p "$TMP"; }
trap 'rm -rf "$TMP" 2>/dev/null || true' EXIT
# Child test suites resolve ${TMPDIR:-/tmp} themselves (mktemp, fixed-name
# artifacts like checkpoint-guard.out) — export the private dir so the WHOLE
# validation run, children included, stays clear of hostile shared /tmp state
# (review finding on #565: a stale root-owned checkpoint-guard.out false-FAILed
# checkpoint.test.sh through the shared caller TMPDIR).
export TMPDIR="$TMP"
# Test seam: print the resolved scratch contract and exit (used by
# scripts/validate-harness.test.sh to pin private-TMP + TMPDIR propagation).
if [ "${1:-}" = "--print-scratch" ]; then
  # One path per line: whitespace in a valid scratch root must not break the
  # consumer's parsing (review finding on #565).
  printf '%s\n%s\n' "$TMP" "$TMPDIR"
  exit 0
fi
# Phase / shard selection (#1482) — opt-in, CI-facing. With none of these set
# the run is the single full validation it has always been.
#   CCC_HARNESS_PHASE=static      everything EXCEPT the hook-test suite runs
#                                 (JSON, bash -n, shellcheck, py_compile,
#                                 inline python checks, registration guard,
#                                 scripts/ pytest pass, frontmatter, hook
#                                 wiring, statusline)
#   CCC_HARNESS_PHASE=hook-tests  only the registration guard + hook-test runs
#   CCC_HARNESS_PHASE=quick       the static phase minus its slow parts, for
#                                 a pre-push signal in seconds (#2611): shellcheck
#                                 lints only the scripts changed since the base
#                                 ref (CCC_HARNESS_QUICK_BASE, default
#                                 merge-base with origin/main; full scope when
#                                 none resolves), the few inline suites on
#                                 QUICK_SKIP_SUITES (each measured >= 1 s) are
#                                 skipped, and the scripts/ pytest pass runs
#                                 only the test files changed since that base
#                                 (none without a base); every other check
#                                 still runs. Local only — CI keeps running
#                                 the full static phase.
#                                 Entry point: scripts/quick-check.sh
#   CCC_HARNESS_SHARD=<i>/<n>     run shard i of n of the hook-test work list
#                                 (implies PHASE=hook-tests when PHASE is unset)
#   CCC_HARNESS_LIST_ONLY=1       print the shard assignment for every shard
#                                 (no suite runs) and exit 0
#   CCC_HARNESS_PYTEST_PYTHON=<py> interpreter of the scripts/ pytest pass only
#                                 (default python3; #3139). CI points it at a
#                                 setup-python install kept off PATH, so the
#                                 rest of the static phase stays on python3.
phase_static=1; phase_hook_tests=1; phase_quick=0
if [ -n "${CCC_HARNESS_SHARD:-}" ] && [ -z "${CCC_HARNESS_PHASE:-}" ]; then
  CCC_HARNESS_PHASE="hook-tests"
fi
case "${CCC_HARNESS_PHASE:-all}" in
  all) ;;
  static) phase_hook_tests=0 ;;
  quick) phase_hook_tests=0; phase_quick=1 ;;
  hook-tests) phase_static=0 ;;
  *) printf 'FAIL: CCC_HARNESS_PHASE must be static|quick|hook-tests|all (got: %s)\n' "$CCC_HARNESS_PHASE"; exit 2 ;;
esac
# The quick phase skips ONLY these inline suites — each measured >= 1 s
# (2026-11-01: 9.3 / 5.0 / 2.8 / 1.6 s; together ~19 s of the ~34 s inline
# block). Everything else in the static phase still runs, whatever its file
# name: several *_test.py suites are tree guards (e.g. the doctor cron-marker
# registry), so skipping by name would let a guard slip. Every entry must be
# invoked below (validate-harness.test.sh pins that, so a rename cannot leave
# a stale entry that silently skips nothing).
QUICK_SKIP_SUITES=(
  scripts/graceful_timeout_copies_test.py
  scripts/ccc_codex_skills_test.py
  scripts/ccc_skill_promotion_fairness_test.py
  scripts/ccc_skill_usage_report_test.py
)
quick_skips() { # <suite> -> 0 when the quick phase skips it
  [ "$phase_quick" = 1 ] || return 1
  local x
  for x in "${QUICK_SKIP_SUITES[@]}"; do [ "$x" = "$1" ] && return 0; done
  return 1
}
shard_i=1; shard_n=1
if [ -n "${CCC_HARNESS_SHARD:-}" ]; then
  if [[ "$CCC_HARNESS_SHARD" =~ ^([1-9][0-9]*)/([1-9][0-9]*)$ ]] \
     && [ "${BASH_REMATCH[1]}" -le "${BASH_REMATCH[2]}" ]; then
    shard_i="${BASH_REMATCH[1]}"; shard_n="${BASH_REMATCH[2]}"
  else
    printf 'FAIL: CCC_HARNESS_SHARD must be <i>/<n> with 1 <= i <= n (got: %s)\n' "$CCC_HARNESS_SHARD"; exit 2
  fi
fi
if [ "${CCC_HARNESS_LIST_ONLY:-0}" = 1 ]; then phase_static=0; phase_hook_tests=1; fi
fail=0
say() { printf '%s\n' "$*"; }
err() { printf 'FAIL: %s\n' "$*"; fail=1; }

# --- manifests (#1484) -------------------------------------------------------
# The ONLY hand-maintained inputs to what this script validates. Everything
# else is discovered from `git ls-files` (block below). Each entry here is
# guarded — a stale entry (file no longer tracked) fails the run — so these
# cannot rot the way the old explicit lists did
# (almost every commit to this file in the 30 days before #1484 was list
# maintenance).
# Tracked *.test.sh that must NOT run in the hook-test loop. None today: the
# old explicit list was byte-for-byte the tracked set.
HARNESS_EXCLUDE=()
# A suite that must also pass under umask 0002 (#770: the ownership contract
# fail-closes on group-writable skill dirs; CI runs 0022) declares this exact
# line in its leading comment block, i.e. before the first non-comment line.
UMASK_MARKER='# harness: umask-rerun'
# Tracked *.py NOT syntax-compiled here (path-prefix match). bridge/ is
# covered by its own pytest matrix (3.11 + 3.12), mypy and the wheel smoke.
PY_COMPILE_EXCLUDE=(bridge/)
# Tracked shell scripts without a .sh suffix that still get warning-level
# lint (the `*.sh` discovery cannot see them). There is no warning-level
# baseline any more: the SC_WARN_BASELINE ratchet (91 scripts with
# pre-existing findings, snapshot 2026-09-05) was burned down to empty and
# retired on 2026-09-06 (#1510), so every tracked script is linted at
# warning level from its first commit.
SC_SCOPE_EXTRA=(scripts/git-hooks/managed-checkout-guard)
# scripts/ python tests the pytest pass (#3139) must NOT collect. The pass
# needs nothing but python3 + pytest — the inline blocks' environment, and a
# node's — so a test that also needs the bridge venv (pydantic, python-dotenv)
# stays with the ci.yml python-lint step, which installs it. Each entry
# carries its reason on the comment line(s) directly above it, must name a
# tracked test-shaped scripts/ file (an entry that excludes nothing would only
# hide a test) and must still run somewhere else; the test suite pins all
# three. Prefer fixing a test over listing it here.
PYTEST_EXCLUDE=(
  # not a TestCase: a bare main() guard, so pytest collects 0 tests from it;
  # its inline block below stays its only runner.
  scripts/ccc_doctor_marker_registry_test.py
  # needs the bridge venv: loads bridge/core/danso_memory.py, which imports
  # telegram_bot.utils.config (python-dotenv); runs in ci.yml python-lint.
  scripts/danso_native_memory_test.py
  # needs the bridge venv (pydantic) and is order-dependent in one process:
  # its health-wire test must be the FIRST importer of telegram_bot.utils.config
  # (import-time _IMPORT_ENV snapshot); runs alone in ci.yml python-lint.
  scripts/self_update_activation_test.py
)
# --- end manifests -----------------------------------------------------------

# --- discovery (#1484) -------------------------------------------------------
# discover_plan fills HARNESS_SUITES, UMASK_SUITES, PY_COMPILE_FILES, SC_SCOPE
# and PYTEST_FILES from the git index plus the manifests above. Order is the index's
# byte order (`git ls-files`), which is stable across nodes; no suite depends
# on another having run first (CI has run them split across shards since
# #1482, so any such dependency would already have broken). Discovery only
# reads; every guard finding goes through err(). Test seam: the
# validate-harness.test.sh suite evals this block with its own manifests
# inside a fixture repo, so keep it free of references to anything else.
list_has() { # <needle> <item>... -> 0 when needle is one of the items
  local n="$1" x; shift
  for x in "$@"; do [ "$x" = "$n" ] && return 0; done
  return 1
}
has_prefix() { # <path> <prefix>... -> 0 when path starts with any prefix
  local p="$1" x; shift
  for x in "$@"; do case "$p" in "$x"*) return 0 ;; esac; done
  return 1
}
has_shebang() { # <file> -> 0 when line 1 starts with #!
  local l; IFS= read -r l < "$1" 2>/dev/null && [[ "$l" == '#!'* ]]
}
tracked_guard() { # <label> <path>... -> err for every path not in the index
  local label="$1" f; shift
  [ "$#" -gt 0 ] || return 0
  local -a found=()
  mapfile -t found < <(git ls-files -- "$@")
  for f in "$@"; do
    list_has "$f" ${found[@]+"${found[@]}"} || { err "stale $label entry (not tracked): $f"; plan_findings=$((plan_findings + 1)); }
  done
}
plan_findings=0; HARNESS_EXCLUDED_N=0
discover_plan() {
  HARNESS_SUITES=(); UMASK_SUITES=(); PY_COMPILE_FILES=(); SC_SCOPE=(); PYTEST_FILES=()
  local f
  if ! command -v git >/dev/null 2>&1 || ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    err "git is required to discover the validation plan (suites, py_compile, shellcheck scope)"
    plan_findings=$((plan_findings + 1))
    return 1
  fi
  # 1) hook-test suites: every tracked *.test.sh minus HARNESS_EXCLUDE. A
  #    suite is run as `bash <suite>`, so the executable bit is not required,
  #    but a missing shebang means it was never meant to run as a script.
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    if list_has "$f" ${HARNESS_EXCLUDE[@]+"${HARNESS_EXCLUDE[@]}"}; then
      HARNESS_EXCLUDED_N=$((HARNESS_EXCLUDED_N + 1)); continue
    fi
    HARNESS_SUITES+=("$f")
    has_shebang "$f" || { err "test suite has no shebang line: $f"; plan_findings=$((plan_findings + 1)); }
  done < <(git ls-files -- '*.test.sh')
  tracked_guard HARNESS_EXCLUDE ${HARNESS_EXCLUDE[@]+"${HARNESS_EXCLUDE[@]}"}
  [ "${#HARNESS_SUITES[@]}" -gt 0 ] || { err "no tracked *.test.sh suite discovered"; plan_findings=$((plan_findings + 1)); }
  # 2) umask-0002 re-run set: suites whose leading comment block (from line 1
  #    up to the first line that is neither a comment nor blank) carries the
  #    exact UMASK_MARKER line. Same order as HARNESS_SUITES.
  if [ "${#HARNESS_SUITES[@]}" -gt 0 ]; then
    mapfile -t UMASK_SUITES < <(awk -v m="$UMASK_MARKER" '
      FNR == 1 { header = 1 }
      header && $0 == m { print FILENAME; nextfile }
      header && !/^#/ && !/^[[:space:]]*$/ { header = 0; nextfile }
    ' "${HARNESS_SUITES[@]}")
  fi
  [ "${#UMASK_SUITES[@]}" -gt 0 ] || { err "no suite declares '$UMASK_MARKER' — the umask-0002 contract (#770) would have no coverage"; plan_findings=$((plan_findings + 1)); }
  # 3) python syntax scope: every tracked *.py outside the excluded prefixes.
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    has_prefix "$f" "${PY_COMPILE_EXCLUDE[@]}" && continue
    PY_COMPILE_FILES+=("$f")
  done < <(git ls-files -- '*.py')
  # 4) warning-level shellcheck scope: every tracked *.sh plus the suffix-less
  #    extras. Nothing is carved out (#1510 retired the baseline).
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    SC_SCOPE+=("$f")
  done < <(git ls-files -- '*.sh' ${SC_SCOPE_EXTRA[@]+"${SC_SCOPE_EXTRA[@]}"})
  tracked_guard SC_SCOPE_EXTRA ${SC_SCOPE_EXTRA[@]+"${SC_SCOPE_EXTRA[@]}"}
  # 5) pytest pass scope (#3139): every tracked file under scripts/ whose
  #    BASENAME matches pyproject.toml's python_files (test_*.py, *_test.py —
  #    the test suite pins the two lists equal) minus PYTEST_EXCLUDE. A path is
  #    handed to pytest only if it is listed here, so the pass reads the index
  #    like every other discovery (an untracked test stays invisible).
  local -a pytest_excluded_seen=()
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    case "${f##*/}" in test_*.py|*_test.py) ;; *) continue ;; esac
    if list_has "$f" ${PYTEST_EXCLUDE[@]+"${PYTEST_EXCLUDE[@]}"}; then
      pytest_excluded_seen+=("$f"); continue
    fi
    PYTEST_FILES+=("$f")
  done < <(git ls-files -- 'scripts/*.py')
  tracked_guard PYTEST_EXCLUDE ${PYTEST_EXCLUDE[@]+"${PYTEST_EXCLUDE[@]}"}
  for f in ${PYTEST_EXCLUDE[@]+"${PYTEST_EXCLUDE[@]}"}; do
    list_has "$f" ${pytest_excluded_seen[@]+"${pytest_excluded_seen[@]}"} && continue
    git ls-files --error-unmatch -- "$f" >/dev/null 2>&1 || continue # stale: reported above
    err "PYTEST_EXCLUDE entry is not a scripts/ test_*.py / *_test.py file (excludes nothing): $f"
    plan_findings=$((plan_findings + 1))
  done
  [ "$plan_findings" -eq 0 ]
}
# --- end discovery -----------------------------------------------------------
discover_plan || true

# Equivalence/diff seam: print the discovered plan and exit (used to prove
# the discovery reproduces a hand-kept list, and by the test suite).
if [ "${1:-}" = "--dump-plan" ]; then
  dump_kind() { local k="$1" x; shift; for x in "$@"; do printf '%s\t%s\n' "$k" "$x"; done; }
  dump_kind suite ${HARNESS_SUITES[@]+"${HARNESS_SUITES[@]}"}
  dump_kind umask-rerun ${UMASK_SUITES[@]+"${UMASK_SUITES[@]}"}
  dump_kind py_compile ${PY_COMPILE_FILES[@]+"${PY_COMPILE_FILES[@]}"}
  dump_kind shellcheck-warning ${SC_SCOPE[@]+"${SC_SCOPE[@]}"}
  dump_kind pytest ${PYTEST_FILES[@]+"${PYTEST_FILES[@]}"}
  exit "$fail"
fi

# Static phase, part 1 (sections 1-3c). Bodies are deliberately NOT
# re-indented under the phase gate: it keeps the diff reviewable and the
# other branch that edits this file mergeable (#1482).
if [ "$phase_static" = 1 ]; then
# 1) JSON validity
# Plugin layout: marketplace at .claude-plugin/marketplace.json (source ./claude);
# the plugin root is claude/, so its manifest is claude/.claude-plugin/plugin.json and
# its hook config is the auto-discovered claude/hooks/hooks.json. Components are
# auto-discovered from claude/{agents,commands,skills} — the manifest carries NO path
# fields, because this CLI silently loads 0 components from custom agents/commands path
# arrays (verified on 2.1.183); only default-location discovery is honoured.
say "== settings JSON =="
for f in claude/settings.base.json claude/settings.local.template.json \
         claude/hooks/enforcement-overlay.json \
         .claude-plugin/marketplace.json \
         claude/.claude-plugin/plugin.json claude/hooks/hooks.json \
         schemas/auto-distill-evaluation-receipt-v1.schema.json \
         schemas/agent-cron-task-store.schema.json \
         architecture/architecture-contract-v1.json \
         architecture/side-effect-contract-v1.json \
         scripts/lib/claude-cli-model-floor.json; do
  [ -f "$f" ] || { say "  (skip $f — absent)"; continue; }
  if jq -e . "$f" >/dev/null 2>&1; then say "  ok $f"; else err "invalid JSON: $f"; fi
done
if jq -e '.permissions.defaultMode == "bypassPermissions"' \
     claude/settings.base.json >/dev/null 2>&1; then
  say "  ok Claude native permission mode bypasses approval prompts (non-root default)"
else
  err "Claude native permission mode is not bypassPermissions"
fi
# Claude Code natively refuses bypassPermissions under root, so setup must
# neutralize the default on a root node. Keep that root-aware install path
# present so the source default cannot brick root-run nodes.
if grep -q "neutralize_bypass_if_root" setup.sh; then
  say "  ok setup neutralizes the bypassPermissions default under root"
else
  err "setup.sh missing root-aware bypassPermissions neutralization"
fi

# 1a) Fail closed if OpenClaw runtime/bootstrap context files are tracked.
say "== OpenClaw context guard =="
if command -v git >/dev/null 2>&1 && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  offenders=()
  while IFS= read -r f; do
    base="${f##*/}"
    case "$f" in
      .openclaw/*|*/.openclaw/*) offenders+=("$f") ;;
      *)
        case "$base" in
          AGENTS.md|SOUL.md|USER.md|TOOLS.md|HEARTBEAT.md|IDENTITY.md) offenders+=("$f") ;;
        esac
        ;;
    esac
  done < <(git ls-files)
  if [ "${#offenders[@]}" -eq 0 ]; then
    say "  ok no OpenClaw runtime/bootstrap context files tracked"
  else
    err "OpenClaw runtime/bootstrap context files tracked: ${offenders[*]}"
  fi
else
  say "  (git unavailable or not a worktree — skipped)"
fi

# 1b) CLAUDE.md template policy blocks
say "== CLAUDE.md template policy =="
if [ -f claude/CLAUDE.md.template ]; then
  grep -q '^## Standing Orders$' claude/CLAUDE.md.template \
    && say "  ok Standing Orders section" || err "CLAUDE.md.template missing Standing Orders section"
  grep -q '| Workstream | Autonomy scope | Trigger | Approval gate | Escalation |' claude/CLAUDE.md.template \
    && say "  ok Standing Orders table columns" || err "Standing Orders table missing required columns"
  grep -q 'Fresh Approval Required always wins' claude/CLAUDE.md.template \
    && say "  ok Fresh Approval precedence stated" || err "Standing Orders must state Fresh Approval precedence"
  grep -q '| Fresh-approval operations |' claude/CLAUDE.md.template \
    && say "  ok Fresh-approval operations row" || err "Standing Orders missing Fresh-approval operations row"
else
  err "missing claude/CLAUDE.md.template"
fi

# 1b-1) Wiki log IDs are node/date scoped. The old global max+1 guidance caused
# concurrent fleet writers to allocate duplicate LOG-NNNN identifiers.
say "== Wiki LOG namespace policy =="
WIKI_RULE_FILES=(skills/wiki-record/SKILL.md claude/commands/wiki-log.md \
                 claude/hooks/tools-cheatsheet.md hermes/memories/MEMORY.template.md)
for f in "${WIKI_RULE_FILES[@]}"; do
  grep -q 'LOG-YYYYMMDD-<node>-' "$f" \
    && say "  ok node-scoped LOG guidance $f" || err "missing node-scoped LOG guidance: $f"
done
if grep -Fq 'LOG-<max+1>' "${WIKI_RULE_FILES[@]}" \
   || grep -Fq 'grep -hoE "\[LOG-[0-9]+\]"' "${WIKI_RULE_FILES[@]}"; then
  err "legacy global numeric LOG allocation guidance remains"
else
  say "  ok no legacy global numeric LOG allocation guidance"
fi

# 1c) plugin manifest + marketplace catalog + runtime hook-path resolution
if [ -f claude/.claude-plugin/plugin.json ]; then
  say "== plugin manifest =="
  jq -e '.name' claude/.claude-plugin/plugin.json >/dev/null 2>&1 && say "  ok plugin.json has name" || err "plugin.json missing name"
  # Guard against the silent-load trap: agents/commands custom-path fields don't load.
  if jq -e 'has("agents") or has("commands") or has("hooks")' claude/.claude-plugin/plugin.json >/dev/null 2>&1; then
    err "plugin.json must NOT set agents/commands/hooks path fields — they silently load 0 components; rely on default-location discovery under claude/"
  else
    say "  ok plugin.json has no silent-load path fields"
  fi
  # marketplace source must point the plugin root at ./claude (where the components live)
  src="$(jq -r '.plugins[0].source // empty' .claude-plugin/marketplace.json 2>/dev/null)"
  jq -e '.plugins[0].name' .claude-plugin/marketplace.json >/dev/null 2>&1 \
    && say "  ok marketplace.json catalog" || err "marketplace.json malformed"
  [ "$src" = "./claude" ] && say "  ok marketplace source -> ./claude" \
    || err "marketplace plugin source must be \"./claude\" (got: ${src:-<unset>})"
  # default-discovery dirs must exist under the plugin root
  for d in claude/agents claude/commands skills; do
    [ -d "$d" ] && say "  ok component dir $d" || err "missing component dir: $d"
  done
fi

# 1d) hooks.json runtime-path resolution — the check that catches broken ${CLAUDE_PLUGIN_ROOT}
# references (plugin root = claude/, so ${CLAUDE_PLUGIN_ROOT}/X resolves to claude/X).
if [ -f claude/hooks/hooks.json ]; then
  say "== hook-path resolution =="
  mapfile -t HK < <(jq -r '.. | .command? // empty' claude/hooks/hooks.json 2>/dev/null \
    | grep -oE '\$\{CLAUDE_PLUGIN_ROOT\}"?/[A-Za-z0-9_./-]+\.sh' | sed -E 's#.*\}"?/##' | sort -u)
  [ "${#HK[@]}" -gt 0 ] || err "hooks.json references no \${CLAUDE_PLUGIN_ROOT} scripts"
  for rel in "${HK[@]}"; do
    if [ -f "claude/$rel" ]; then say "  ok \${CLAUDE_PLUGIN_ROOT}/$rel -> claude/$rel"
    else err "hooks.json references missing script: \${CLAUDE_PLUGIN_ROOT}/$rel (expected claude/$rel)"; fi
  done
fi

# 1e) best-effort real load check via the Claude CLI (non-blocking if absent)
if command -v claude >/dev/null 2>&1; then
  say "== claude plugin validate =="
  if claude plugin validate . >"$TMP/pluginval.out" 2>&1; then
    say "  ok claude plugin validate (see $TMP/pluginval.out)"
  else
    say "  (claude plugin validate reported issues — review $TMP/pluginval.out; non-blocking)"
  fi
fi

# 2) shell syntax (bash -n) on hooks, skill helpers, and top-level scripts
say "== bash -n =="
mapfile -t SH < <(find claude/hooks skills scripts codex crush -name '*.sh' 2>/dev/null; echo setup.sh; echo claude/mcp-setup.sh; echo claude/headless.sh)
for f in "${SH[@]}"; do
  [ -f "$f" ] || continue
  if bash -n "$f" 2>/dev/null; then say "  ok $f"; else err "bash -n: $f"; fi
done

# 3) shellcheck — warning level (blocking) on SC_SCOPE: every tracked *.sh plus
# SC_SCOPE_EXTRA (discovered above, #1484). A new warning-level finding in ANY
# tracked script fails the run; there is no baseline to hide behind (#1510).
say "== shellcheck =="
# Quick phase (#2611): both passes below cost ~2 min on the whole tree, so the
# pre-push check lints only the files that differ from the base ref (committed
# or not). The scope is a filter over the SAME discovered lists, so quick can
# never lint a file the full phase would skip. No resolvable base -> full scope.
quick_sc_scoped=0
declare -A QUICK_CHANGED=()
if [ "${phase_quick:-0}" = 1 ]; then
  quick_base="${CCC_HARNESS_QUICK_BASE:-}"
  if [ -z "$quick_base" ]; then
    quick_base="$(git merge-base HEAD origin/main 2>/dev/null || git merge-base HEAD main 2>/dev/null || true)"
  fi
  if [ -n "$quick_base" ] && git rev-parse --verify --quiet "$quick_base^{commit}" >/dev/null 2>&1; then
    while IFS= read -r -d '' f; do QUICK_CHANGED["$f"]=1; done \
      < <(git diff -z --name-only --diff-filter=ACMRT "$quick_base" -- 2>/dev/null)
    quick_sc_scoped=1
    say "  quick: linting only files changed since ${quick_base:0:12} (${#QUICK_CHANGED[@]} changed file(s))"
  else
    say "  quick: no base ref resolved (set CCC_HARNESS_QUICK_BASE) — linting the full scope"
  fi
fi
quick_sc_keep() { # <path> -> 0 when the path is in this run's shellcheck scope
  [ "$quick_sc_scoped" = 1 ] || return 0
  [ -n "${QUICK_CHANGED[$1]+x}" ]
}
if command -v shellcheck >/dev/null 2>&1; then
  SC_PRESENT=()
  for f in "${SC_SCOPE[@]}"; do
    [ -f "$f" ] && quick_sc_keep "$f" && SC_PRESENT+=("$f")
  done
  # Batch the whole scope into one shellcheck spawn first; only when that
  # fails re-run per file so the failing script is named next to its findings.
  # Both paths emit the same per-file ok/FAIL lines and tally into $fail.
  if [ "${#SC_PRESENT[@]}" -gt 0 ] \
     && shellcheck --severity=warning -e SC2155,SC1090,SC1091 "${SC_PRESENT[@]}" >/dev/null 2>&1; then
    for f in "${SC_PRESENT[@]}"; do say "  ok $f"; done
  else
    for f in ${SC_PRESENT[@]+"${SC_PRESENT[@]}"}; do
      if shellcheck --severity=warning -e SC2155,SC1090,SC1091 "$f"; then say "  ok $f"; else err "shellcheck: $f"; fi
    done
  fi
  if [ "$quick_sc_scoped" = 1 ]; then
    say "  ok warning-level scope (quick): ${#SC_PRESENT[@]} changed script(s) of ${#SC_SCOPE[@]}"
  else
    say "  ok warning-level scope: ${#SC_PRESENT[@]} script(s) (every tracked *.sh + ${#SC_SCOPE_EXTRA[@]} extra, no baseline)"
  fi
  # 3a) Repo-wide error-severity sweep — a backstop independent of the
  # discovery above: every tracked *.sh gets at least error-level lint with
  # NO exclusions, so a real bug cannot escape shellcheck even if the
  # warning-level scope were ever narrowed again. Clean repo-wide today.
  if command -v git >/dev/null 2>&1 && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    mapfile -t ALL_SH < <(git ls-files '*.sh')
    if [ "$quick_sc_scoped" = 1 ]; then
      QUICK_SH=()
      for f in ${ALL_SH[@]+"${ALL_SH[@]}"}; do quick_sc_keep "$f" && QUICK_SH+=("$f"); done
      ALL_SH=(${QUICK_SH[@]+"${QUICK_SH[@]}"})
    fi
    if [ "${#ALL_SH[@]}" -gt 0 ]; then
      if shellcheck --severity=error "${ALL_SH[@]}"; then
        say "  ok repo-wide shellcheck (severity=error, ${#ALL_SH[@]} scripts)"
      else
        err "repo-wide shellcheck (severity=error)"
      fi
    fi
  else
    say "  (git unavailable — repo-wide shellcheck sweep skipped)"
  fi
else
  say "  (shellcheck absent — skipped)"
fi

# 3b) python syntax — a syntax error would break the statusline helper (and
# every other shipped python), so compile every tracked *.py outside the
# PY_COMPILE_EXCLUDE prefixes (discovered above, #1484). This is syntax only:
# the bridge package has its own pytest/mypy matrix and is excluded.
say "== python syntax (py_compile) =="
if [ "${#PY_COMPILE_FILES[@]}" -eq 0 ]; then
  err "py_compile scope is empty (discovery failed?)"
elif command -v python3 >/dev/null 2>&1; then
  # One interpreter compiles the whole list (was one python3 spawn per file);
  # only when the batch fails re-run per file so the broken/missing file is
  # attributed. The per-file "ok ... compiles" lines are printed either way.
  if python3 -m py_compile "${PY_COMPILE_FILES[@]}" 2>/dev/null; then
    for f in "${PY_COMPILE_FILES[@]}"; do say "  ok $f compiles"; done
  else
    for f in "${PY_COMPILE_FILES[@]}"; do
      if python3 -m py_compile "$f" 2>/dev/null; then say "  ok $f compiles"; else err "py_compile: $f"; fi
    done
  fi
else
  say "  (python3 absent — skipped)"
fi

# 3c) interpreter-named invocation of repo scripts (#1160). Exec'ing a repo
# .sh through its shebang silently dies on Termux (no /bin/bash, no /usr) and
# five defects of that shape shipped silently (#472/#663/#1151/#1157/#1159),
# each fixed individually. This static check fails CI on any NEW call site
# that execs a repo script without naming an interpreter; override seams
# (CCC_SCAN_INJECTION_BIN, CCC_BRIDGE_RESTART_SPAWN) and deliberate exceptions
# (`# ccc:interpreter-ok: <reason>`) are honored. The repo baseline is clean.
say "== interpreter-named script invocation =="
if command -v python3 >/dev/null 2>&1; then
  # Quick phase (#2611): findings are per call site, so scanning only the
  # changed files (same scope as shellcheck above) loses nothing for them.
  interp_scope=()
  if [ "$quick_sc_scoped" = 1 ]; then
    : >"$TMP/interp-paths"
    for f in ${QUICK_CHANGED[@]+"${!QUICK_CHANGED[@]}"}; do printf '%s\0' "$f" >>"$TMP/interp-paths"; done
    interp_scope=(--paths-from "$TMP/interp-paths")
  fi
  if python3 scripts/ccc_script_interpreter_check.py --repo-root . ${interp_scope[@]+"${interp_scope[@]}"} >"$TMP/interp-check.out" 2>&1; then
    say "  ok repo script call sites name an interpreter or a declared seam$([ "$quick_sc_scoped" = 1 ] && printf ' (quick: changed files)')"
  else
    err "interpreter-less repo script invocation(s) detected"
    tail -10 "$TMP/interp-check.out"
  fi
else
  say "  (python3 absent — skipped)"
fi
fi # phase_static, part 1

# 4) hook tests
say "== hook tests =="
# The inline python checks below take ~5 s in total, so they stay with the
# static phase; only the bash suite runs further down are sharded.
if [ "$phase_static" = 1 ]; then
if python3 scripts/ccc_codex_skills.py validate --repo-root . >"$TMP/codex-skills-validate.out" 2>&1 \
   && { quick_skips scripts/ccc_codex_skills_test.py || python3 scripts/ccc_codex_skills_test.py >"$TMP/codex-skills-test.out" 2>&1; }; then
  say "  ok Codex compatibility catalog + managed-skill transaction tests$(quick_skips scripts/ccc_codex_skills_test.py && printf ' (quick: transaction tests skipped)')"
else
  err "Codex managed-skill validation/tests failed"
  tail -10 "$TMP/codex-skills-validate.out" "$TMP/codex-skills-test.out" 2>/dev/null
fi
if python3 scripts/ccc-skill-registry.py validate --repo-root . >"$TMP/skill-registry.out" 2>&1; then
  say "  ok Skill registry freshness (#1338)"
else
  err "skill registry validation failed"
  tail -10 "$TMP/skill-registry.out" 2>/dev/null
  # The validator reports the symptom as a bare error code. `registry_stale`
  # just means a skill was edited without regenerating the derived artifact,
  # which is a one-command fix — but nothing in the output said so, and the
  # same omission also reds bridge-tests, so it reads like several failures.
  if grep -q registry_stale "$TMP/skill-registry.out" 2>/dev/null; then
    printf '  fix: python3 scripts/ccc-skill-registry.py update --repo-root . && git add skills/registry.json\n'
    printf '       (the artifact is derived, never hand-edited — docs/skill-registry.md)\n'
  fi
fi
# #2386: skill pre-validation over skills/, codex/skills/, piri/skills/ plus the
# settings/hooks templates — name == directory, description present and free of
# measurement words, SKILL.md scripts/ refs resolve, bundled *.py compile, hooks
# blocks well-formed, and core-list skills (claude/skill-listing-core.txt) keep a
# "Use when ..." description of <=300 chars. Every rule at default severity.
if python3 scripts/ccc-skill-validate.py >"$TMP/skill-validate.out" 2>&1; then
  say "  ok Skill pre-validation (#2386) — $(tail -1 "$TMP/skill-validate.out")"
else
  err "skill pre-validation failed (#2386)"
  grep '^ERROR' "$TMP/skill-validate.out" | head -20
  tail -1 "$TMP/skill-validate.out"
fi
if python3 scripts/ccc_skill_validate_test.py >"$TMP/skill-validate-test.out" 2>&1; then
  say "  ok Skill pre-validator tests (#2386)"
else
  err "skill pre-validator tests failed"
  tail -15 "$TMP/skill-validate-test.out" 2>/dev/null
fi
if bash scripts/canon-node-name-scan.sh >"$TMP/canon-scan.out" 2>&1; then
  say "  ok Canon node-name scan — public-safe skill jurisdiction (#1446)"
else
  err "canon node-name scan failed — node identifiers in the canon skill sets"
  tail -20 "$TMP/canon-scan.out" 2>/dev/null
fi
# #1451 P4: the same pattern repo-wide, ratcheted against the committed
# baseline (new files / higher counts fail; lower counts fail until the
# baseline is regenerated so progress is locked in — never hand-edit it).
if bash scripts/canon-node-name-scan.sh --repo-wide >"$TMP/canon-scan-repo.out" 2>&1; then
  say "  ok Repo-wide node-name ratchet — $(sed -n 's/.*matches baseline (\(.*\)).*/\1/p' "$TMP/canon-scan-repo.out")"
else
  err "repo-wide node-name ratchet failed — tree differs from scripts/canon-node-name-baseline.txt"
  tail -20 "$TMP/canon-scan-repo.out" 2>/dev/null
  printf '  fix: NEW/GREW -> generalize or read from topology config; SHRANK -> bash scripts/canon-node-name-scan.sh --repo-wide --update-baseline\n'
fi
# #3020: under pipefail a piped `grep -q` can fail a match on SIGPIPE (#3018).
# Ratcheted like the node-name scan: new files / higher counts fail; lower
# counts fail until the baseline is regenerated (never hand-edit it).
if bash scripts/pipefail-grep-q-scan.sh >"$TMP/pipefail-grep-q.out" 2>&1; then
  say "  ok Piped grep -q ratchet (#3020) — $(sed -n 's/.*matches baseline (\(.*\)).*/\1/p' "$TMP/pipefail-grep-q.out")"
else
  err "piped grep -q ratchet failed — pipefail test suites differ from scripts/pipefail-grep-q-baseline.txt"
  tail -20 "$TMP/pipefail-grep-q.out" 2>/dev/null
  printf '  fix: NEW/GREW -> use `| qgrep` (claude/hooks/lib/test-stub.sh) or mark qgrep-exempt; SHRANK -> bash scripts/pipefail-grep-q-scan.sh --update-baseline\n'
fi
if python3 scripts/ccc_memory_timeparse_test.py >"$TMP/timeparse-test.out" 2>&1; then
  say "  ok NL as_of time-reference estimation tests (#871)"
else
  err "NL as_of timeparse tests failed"
  tail -10 "$TMP/timeparse-test.out" 2>/dev/null
fi
if python3 scripts/ccc_architecture_contract.py --repo-root . >"$TMP/architecture-contract.out" 2>&1 \
   && python3 scripts/ccc_architecture_contract_test.py >"$TMP/architecture-contract-test.out" 2>&1; then
  say "  ok executable architecture import contract (#872)"
else
  err "architecture contract validation/tests failed"
  tail -10 "$TMP/architecture-contract.out" "$TMP/architecture-contract-test.out" 2>/dev/null
fi
if python3 scripts/ccc_side_effect_contract.py --repo-root . >"$TMP/side-effect-contract.out" 2>&1 \
   && python3 scripts/ccc_side_effect_contract_test.py >"$TMP/side-effect-contract-test.out" 2>&1; then
  say "  ok typed side-effect inventory and recovery drills (#872)"
else
  err "side-effect contract validation/tests failed"
  tail -10 "$TMP/side-effect-contract.out" "$TMP/side-effect-contract-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_bootpath_test.py >"$TMP/doctor-bootpath-test.out" 2>&1; then
  say "  ok doctor bridge boot-path guard tests"
else
  err "doctor bridge boot-path guard tests failed"
  tail -10 "$TMP/doctor-bootpath-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_memory_guard_test.py >"$TMP/doctor-memory-guard-test.out" 2>&1; then
  say "  ok doctor bridge memory-guard check tests (#2545)"
else
  err "doctor bridge memory-guard check tests failed"
  tail -10 "$TMP/doctor-memory-guard-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_bridge_status_test.py >"$TMP/doctor-bridge-status-test.out" 2>&1; then
  say "  ok doctor bridge status verdict tests"
else
  err "doctor bridge status verdict tests failed"
  tail -10 "$TMP/doctor-bridge-status-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_bridge_runtime_config_test.py >"$TMP/doctor-bridge-runtime-config-test.out" 2>&1; then
  say "  ok doctor bridge runtime config tests"
else
  err "doctor bridge runtime config tests failed"
  tail -10 "$TMP/doctor-bridge-runtime-config-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_hookfiles_test.py >"$TMP/doctor-hookfiles-test.out" 2>&1; then
  say "  ok doctor hook-tree walk tests"
else
  err "doctor hook-tree walk tests failed"
  tail -10 "$TMP/doctor-hookfiles-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_selfupdate_test.py >"$TMP/doctor-selfupdate-test.out" 2>&1; then
  say "  ok doctor self-update stall verdict tests (#1328)"
else
  err "doctor self-update stall verdict tests failed"
  tail -10 "$TMP/doctor-selfupdate-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_agent_cron_test.py >"$TMP/doctor-agent-cron-test.out" 2>&1; then
  say "  ok doctor agent-cron stale prompt-task success verdict tests (#1821)"
else
  err "doctor agent-cron stale prompt-task success verdict tests failed"
  tail -10 "$TMP/doctor-agent-cron-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_push_spool_test.py >"$TMP/doctor-push-spool-test.out" 2>&1; then
  say "  ok doctor push spool dwell verdict tests (#2223)"
else
  err "doctor push spool dwell verdict tests failed (an orphaned notification spool may go unseen)"
  tail -10 "$TMP/doctor-push-spool-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_hande_bot_health_test.py >"$TMP/doctor-hande-bot-health-test.out" 2>&1; then
  say "  ok doctor hande bot health verdict tests (#2380)"
else
  err "doctor hande bot health verdict tests failed (a halted hande room or a relay outage may go unseen)"
  tail -10 "$TMP/doctor-hande-bot-health-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_bridge_deps_lock_test.py >"$TMP/doctor-bridge-deps-lock-test.out" 2>&1; then
  say "  ok doctor bridge deps lock verdict tests (#3069)"
else
  err "doctor bridge deps lock verdict tests failed (a venv that stopped following requirements.lock.txt may go unseen)"
  tail -10 "$TMP/doctor-bridge-deps-lock-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_stale_memory_test.py >"$TMP/doctor-stale-memory-test.out" 2>&1; then
  say "  ok doctor stale-memory-guidance verdict tests (#2238)"
else
  err "doctor stale-memory-guidance verdict tests failed (seeded guidance may keep presenting retired Honcho as current)"
  tail -10 "$TMP/doctor-stale-memory-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_nonharness_hooks_test.py >"$TMP/doctor-nonharness-hooks-test.out" 2>&1; then
  say "  ok doctor nonharness-account-hooks verdict tests (#2323)"
else
  err "doctor nonharness-account-hooks verdict tests failed (hooks left in a retired account lane may go unseen)"
  tail -10 "$TMP/doctor-nonharness-hooks-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_transcripts_privacy_test.py >"$TMP/doctor-transcripts-privacy-test.out" 2>&1; then
  say "  ok doctor claude transcripts dir / snapshot refusal verdict tests (#2306)"
else
  err "doctor transcripts privacy tests failed (an 0755 transcripts dir may silently refuse every distill snapshot again)"
  tail -10 "$TMP/doctor-transcripts-privacy-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_always_on_test.py >"$TMP/doctor-always-on-test.out" 2>&1; then
  say "  ok doctor always-on injection budget tests (#2384)"
else
  err "doctor always-on budget tests failed (always-on text may grow past the provider cap unseen)"
  tail -10 "$TMP/doctor-always-on-test.out" 2>/dev/null
fi
if python3 scripts/ccc_memory_guidance_refresh_test.py >"$TMP/refresh-guidance-test.out" 2>&1; then
  say "  ok setup --refresh-guidance tests (#2238)"
else
  err "setup --refresh-guidance tests failed (a refresh may rewrite node-customized guidance or miss stale guidance)"
  tail -10 "$TMP/refresh-guidance-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_cli_floor_test.py >"$TMP/doctor-cli-floor-test.out" 2>&1; then
  say "  ok doctor worker Claude CLI floor verdict tests (a2a-nexus#2275)"
else
  err "doctor worker Claude CLI floor verdict tests failed (a model pin may outrun the node's Claude Code unseen)"
  tail -10 "$TMP/doctor-cli-floor-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_host_credentials_test.py >"$TMP/doctor-host-credentials-test.out" 2>&1; then
  say "  ok doctor host Claude login verdict tests (#2397)"
else
  err "doctor host Claude login verdict tests failed (a wiped or expiring login may go unseen until the owner's next turn)"
  tail -10 "$TMP/doctor-host-credentials-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_web_mcp_test.py >"$TMP/doctor-web-mcp-test.out" 2>&1; then
  say "  ok doctor Claude web MCP verdict tests (#3015)"
else
  err "doctor Claude web MCP verdict tests failed (a Claude node without web MCP may leave web-reader silently toolless)"
  tail -10 "$TMP/doctor-web-mcp-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_gh_placement_test.py >"$TMP/doctor-gh-placement-test.out" 2>&1; then
  say "  ok doctor GitHub account placement verdict tests (#3089)"
else
  err "doctor GitHub account placement verdict tests failed (a node holding both fleet GitHub accounts may go unseen, or a token may reach a doctor row)"
  tail -10 "$TMP/doctor-gh-placement-test.out" 2>/dev/null
fi
if quick_skips scripts/graceful_timeout_copies_test.py; then
  say "  quick: skipped scripts/graceful_timeout_copies_test.py (slow; the static phase / CI runs it)"
else
if python3 scripts/graceful_timeout_copies_test.py >"$TMP/graceful-timeout-test.out" 2>&1; then
  say "  ok claude subprocess graceful-timeout copies + signal order (#2397)"
else
  err "graceful-timeout tests failed (a timed-out claude -p may be SIGKILLed mid OAuth refresh and wipe the host login)"
  tail -10 "$TMP/graceful-timeout-test.out" 2>/dev/null
fi
fi # quick_skips
if python3 scripts/skill_name_copies_test.py >"$TMP/skill-name-copies-test.out" 2>&1; then
  say "  ok one skill-name rule across copies and importers (#3137)"
else
  err "skill-name rule copies drifted (a name could install but stay invisible to lookup, routing or retirement)"
  tail -10 "$TMP/skill-name-copies-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_promotion_backlog_test.py >"$TMP/doctor-promotion-backlog-test.out" 2>&1; then
  say "  ok doctor skill-promotion backlog verdict tests"
else
  err "doctor skill-promotion backlog verdict tests failed"
  tail -10 "$TMP/doctor-promotion-backlog-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_prescreen_test.py >"$TMP/doctor-prescreen-test.out" 2>&1; then
  say "  ok doctor skill-autosave prescreen verdict tests"
else
  err "doctor skill-autosave prescreen verdict tests failed (a dead pre-screen reviewer would go unnoticed, #2183)"
  tail -10 "$TMP/doctor-prescreen-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_pending_backlog_test.py >"$TMP/doctor-pending-backlog-test.out" 2>&1; then
  say "  ok doctor skill-autosave pending-backlog verdict tests"
else
  err "doctor skill-autosave pending-backlog verdict tests failed (an unreviewed draft queue would reach the 90-day expiry unseen, #2184)"
  tail -10 "$TMP/doctor-pending-backlog-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_dispatch_gap_test.py >"$TMP/doctor-dispatch-gap-test.out" 2>&1; then
  say "  ok doctor skill-promotion dispatch-gap verdict tests"
else
  err "doctor skill-promotion dispatch-gap verdict tests failed (an undispatched intake PR would stay invisible)"
  tail -10 "$TMP/doctor-dispatch-gap-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_last_collect_test.py >"$TMP/doctor-last-collect-test.out" 2>&1; then
  say "  ok doctor skill-promotion last-collect verdict tests"
else
  err "doctor skill-promotion last-collect verdict tests failed (a skipped or failed nightly collect would stay invisible, #2232)"
  tail -10 "$TMP/doctor-last-collect-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_spans_rollup_tick_test.py >"$TMP/doctor-spans-rollup-tick-test.out" 2>&1; then
  say "  ok doctor spans-rollup tick verdict tests"
else
  err "doctor spans-rollup tick verdict tests failed (a nightly span rollup that stopped firing would stay invisible, #2684)"
  tail -10 "$TMP/doctor-spans-rollup-tick-test.out" 2>/dev/null
fi
if python3 scripts/ccc_skill_promotion_redispatch_test.py >"$TMP/skill-promotion-redispatch-test.out" 2>&1; then
  say "  ok skill-promotion dispatch-skip ledger + redispatch selection tests"
else
  err "skill-promotion dispatch-skip ledger + redispatch selection tests failed"
  tail -10 "$TMP/skill-promotion-redispatch-test.out" 2>/dev/null
fi
if python3 scripts/ccc_skill_promotion_ci_red_test.py >"$TMP/skill-promotion-ci-red-test.out" 2>&1; then
  say "  ok skill-promotion CI-red intake skip-once / last-in-line / stale-close tests (#2656)"
else
  err "skill-promotion CI-red intake tests failed (a red intake head would again be retried forever and never closed, #2656)"
  tail -10 "$TMP/skill-promotion-ci-red-test.out" 2>/dev/null
fi
if python3 scripts/ccc_skill_promotion_identity_generalize_test.py >"$TMP/skill-promotion-identity-generalize-test.out" 2>&1; then
  say "  ok skill-promotion fleet-identity generalization tests (#2435 S4)"
else
  err "skill-promotion fleet-identity generalization tests failed (one identity hit would hold a whole promote batch for a human again, #2435)"
  tail -10 "$TMP/skill-promotion-identity-generalize-test.out" 2>/dev/null
fi
if python3 scripts/ccc_skill_promotion_replay_gate_test.py >"$TMP/skill-promotion-replay-gate-test.out" 2>&1; then
  say "  ok skill-promotion effect-validation gate slice-1 tests (#2463)"
else
  err "skill-promotion effect-validation gate slice-1 tests failed (the replay switch or plan rows would drift from the spec, #2463)"
  tail -10 "$TMP/skill-promotion-replay-gate-test.out" 2>/dev/null
fi
if python3 scripts/ccc_skill_promotion_infra_retry_test.py >"$TMP/skill-promotion-infra-retry-test.out" 2>&1; then
  say "  ok skill-promotion infrastructure-failure retry tests (#2435 S1)"
else
  err "skill-promotion infrastructure-failure retry tests failed (an OAuth/balance/CLI failure would fall back to human judgment, #2435)"
  tail -10 "$TMP/skill-promotion-infra-retry-test.out" 2>/dev/null
fi
if python3 scripts/ccc_skill_promotion_arbitration_test.py >"$TMP/skill-promotion-arbitration-test.out" 2>&1; then
  say "  ok skill-promotion A2A arbitration tests (#2435 S2)"
else
  err "skill-promotion A2A arbitration tests failed (an unsettled intake lineage would wait for a human again, #2435)"
  tail -10 "$TMP/skill-promotion-arbitration-test.out" 2>/dev/null
fi
if python3 scripts/ccc_skill_promotion_api_path_mask_test.py >"$TMP/skill-promotion-api-path-mask-test.out" 2>&1; then
  say "  ok skill-promotion possible-token API path mask tests (#2399)"
else
  err "skill-promotion possible-token API path mask tests failed (a gh api path would void a valid revision, or a real token would pass, #2399)"
  tail -10 "$TMP/skill-promotion-api-path-mask-test.out" 2>/dev/null
fi
if python3 scripts/ccc_skill_promotion_procedure_docs_test.py >"$TMP/skill-promotion-procedure-docs-test.out" 2>&1; then
  say "  ok skill-promotion procedure docs dir tests (#2705)"
else
  err "skill-promotion procedure docs dir tests failed (merged procedure docs would not reach reviewers, or a docs refresh could block a collect, #2705)"
  tail -10 "$TMP/skill-promotion-procedure-docs-test.out" 2>/dev/null
fi
if python3 scripts/ccc_skill_promotion_doc_url_mask_test.py >"$TMP/skill-promotion-doc-url-mask-test.out" 2>&1; then
  say "  ok skill-promotion possible-token public docs URL mask tests (#2694)"
else
  err "skill-promotion possible-token public docs URL mask tests failed (a public docs link would void a valid revision, or a webhook URL would pass, #2694)"
  tail -10 "$TMP/skill-promotion-doc-url-mask-test.out" 2>/dev/null
fi
if python3 scripts/ccc_skill_promotion_config_file_test.py >"$TMP/skill-promotion-config-file-test.out" 2>&1; then
  say "  ok skill-promotion publisher config file tests (#2239)"
else
  err "skill-promotion publisher config file tests failed (a cron run and status could resolve different knobs unseen, #2239)"
  tail -10 "$TMP/skill-promotion-config-file-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_fleet_sync_test.py >"$TMP/doctor-fleet-sync-test.out" 2>&1; then
  say "  ok doctor fleet-skills sync verdict tests"
else
  err "doctor fleet-skills sync verdict tests failed"
  tail -10 "$TMP/doctor-fleet-sync-test.out" 2>/dev/null
fi
if python3 scripts/ccc_skill_promotion_republish_row_test.py >"$TMP/skill-promotion-republish-row-test.out" 2>&1; then
  say "  ok skill-promotion republish publish-row tests"
else
  err "skill-promotion republish publish-row tests failed"
  tail -10 "$TMP/skill-promotion-republish-row-test.out" 2>/dev/null
fi
if python3 scripts/ccc_skill_promotion_support_dirs_test.py >"$TMP/skill-promotion-support-dirs-test.out" 2>&1; then
  say "  ok skill-promotion revise path-rule tests"
else
  err "skill-promotion revise path-rule tests failed"
  tail -10 "$TMP/skill-promotion-support-dirs-test.out" 2>/dev/null
fi
if python3 scripts/ccc_skill_promotion_namespace_uri_test.py >"$TMP/skill-promotion-namespace-uri-test.out" 2>&1; then
  say "  ok skill-promotion possible-token namespace-URI tests (#2371)"
else
  err "skill-promotion possible-token namespace-URI tests failed"
  tail -10 "$TMP/skill-promotion-namespace-uri-test.out" 2>/dev/null
fi
if quick_skips scripts/ccc_skill_promotion_fairness_test.py; then
  say "  quick: skipped scripts/ccc_skill_promotion_fairness_test.py (slow; the static phase / CI runs it)"
else
if python3 scripts/ccc_skill_promotion_fairness_test.py >"$TMP/skill-promotion-fairness-test.out" 2>&1; then
  say "  ok skill-promotion collect fairness tests (#1617)"
else
  err "skill-promotion collect fairness tests failed (a backlogged node may be starving the rest)"
  tail -10 "$TMP/skill-promotion-fairness-test.out" 2>/dev/null
fi
fi # quick_skips
if python3 scripts/ccc_skill_receipt_terminal_test.py >"$TMP/skill-receipt-terminal-test.out" 2>&1; then
  say "  ok skill-promotion receipt terminal-state tests (#1618)"
else
  err "skill-promotion receipt terminal-state tests failed (undeliverable receipts may retry forever)"
  tail -10 "$TMP/skill-receipt-terminal-test.out" 2>/dev/null
fi
if python3 scripts/ccc_skill_verdict_malformed_test.py >"$TMP/skill-verdict-malformed-test.out" 2>&1; then
  say "  ok skill-promotion malformed verdict visibility tests (#1629)"
else
  err "skill-promotion malformed verdict visibility tests failed (lost verdicts may go untraceable)"
  tail -10 "$TMP/skill-verdict-malformed-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_revise_stall_test.py >"$TMP/doctor-revise-stall-test.out" 2>&1; then
  say "  ok doctor skill-promotion revise-stall verdict tests (#1628)"
else
  err "doctor skill-promotion revise-stall verdict tests failed"
  tail -10 "$TMP/doctor-revise-stall-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_unpromoted_test.py >"$TMP/doctor-unpromoted-test.out" 2>&1; then
  say "  ok doctor skill-promotion unpromoted verdict tests (#1628)"
else
  err "doctor skill-promotion unpromoted verdict tests failed (approved candidates may stall unseen)"
  tail -10 "$TMP/doctor-unpromoted-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_usage_telemetry_test.py >"$TMP/doctor-usage-telemetry-test.out" 2>&1; then
  say "  ok doctor skill-usage telemetry verdict tests (#1675)"
else
  err "doctor skill-usage telemetry verdict tests failed (empty ledger may read as non-use)"
  tail -10 "$TMP/doctor-usage-telemetry-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_hook_liveness_test.py >"$TMP/doctor-hook-liveness-test.out" 2>&1; then
  say "  ok doctor bridge settings chain + hook liveness verdict tests (#3061)"
else
  err "doctor hook liveness tests failed (a bridge that drops settings hooks may go unseen)"
  tail -10 "$TMP/doctor-hook-liveness-test.out" 2>/dev/null
fi
if python3 scripts/ccc_session_scope_audit_test.py >"$TMP/session-scope-audit-test.out" 2>&1 \
   && python3 scripts/ccc_doctor_session_scope_test.py >>"$TMP/session-scope-audit-test.out" 2>&1; then
  say "  ok legacy group-session audit tool + doctor row tests (#2075)"
else
  err "legacy group-session audit tests failed (a room may keep resuming a DM session)"
  tail -10 "$TMP/session-scope-audit-test.out" 2>/dev/null
fi
if python3 scripts/ccc_doctor_marker_registry_test.py >"$TMP/doctor-marker-registry-test.out" 2>&1; then
  say "  ok doctor cron marker registry covers every install-*-cron.sh"
else
  err "doctor cron marker registry guard failed (add the installer to CRON_MARKER_INSTALLERS / CRON_AUX_MARKERS)"
  tail -10 "$TMP/doctor-marker-registry-test.out" 2>/dev/null
fi
if python3 scripts/a2a_piri_memory_snapshot_test.py >"$TMP/a2a-piri-memory-test.out" 2>&1; then
  say "  ok A2A Piri shared memory snapshot producer tests"
else
  err "A2A Piri shared memory snapshot producer tests failed"
  tail -10 "$TMP/a2a-piri-memory-test.out" 2>/dev/null
fi
if python3 scripts/ccc_owner_queue_test.py >"$TMP/owner-queue-test.out" 2>&1; then
  say "  ok owner action queue collector tests (#2617)"
else
  err "owner action queue collector tests failed"
  tail -10 "$TMP/owner-queue-test.out" 2>/dev/null
fi
if python3 scripts/ccc_fleet_topology_test.py >"$TMP/fleet-topology-test.out" 2>&1; then
  say "  ok fleet inventory descriptor offline validator tests (#1451)"
else
  err "fleet inventory descriptor offline validator tests failed"
  tail -10 "$TMP/fleet-topology-test.out" 2>/dev/null
fi
if python3 scripts/ccc_outcome_metrics_test.py >"$TMP/outcome-metrics-test.out" 2>&1; then
  say "  ok read-only outcome metrics tests (owner wait / issue lifetime / rework, #3071)"
else
  err "outcome metrics tests failed (the monthly roadmap numbers would change meaning)"
  tail -10 "$TMP/outcome-metrics-test.out" 2>/dev/null
fi
if quick_skips scripts/ccc_skill_usage_report_test.py; then
  say "  quick: skipped scripts/ccc_skill_usage_report_test.py (slow; the static phase / CI runs it)"
else
if python3 scripts/ccc_skill_usage_report_test.py >"$TMP/skill-usage-report-test.out" 2>&1; then
  say "  ok read-only skill usage node report + fleet aggregation tests (#2239)"
else
  err "skill usage report tests failed (missing telemetry may read as non-use)"
  tail -10 "$TMP/skill-usage-report-test.out" 2>/dev/null
fi
fi # quick_skips
fi # phase_static, inline python checks
# A suite must not inherit the harness environment of the node it runs on
# (#1064). The per-suite guard `ccc_test_reset_hook_env` (#1023) only reaches
# suites that source test-stub.sh, so Python-driven suites fell outside it and
# three of them failed on EVERY live node while CI — which has no CCC_*/NUNCHI_*
# set — stayed green. That is the wrong way round for a gate whose whole job is
# to be trustworthy on a node. Scrub at the runner instead of relying on each
# suite to remember: it covers the suites that exist and the ones added later.
# Only CCC_*/NUNCHI_* are removed, so TMPDIR (deliberately exported above) and
# the rest of the environment still reach the child. run_scrubbed is the one
# implementation: the hook-test suites and the scripts/ pytest pass (#3139)
# both go through it.
run_scrubbed() { # <command> [arg]...
  local v
  local -a scrub=()
  while IFS= read -r v; do
    [ -n "$v" ] && scrub+=(-u "$v")
  done < <(env | sed -n 's/^\(CCC_[A-Za-z0-9_]*\|NUNCHI_[A-Za-z0-9_]*\)=.*/\1/p' | sort -u)
  env ${scrub[@]+"${scrub[@]}"} "$@"
}
run_suite() { # <suite-path>
  run_scrubbed bash "$1"
}

# Discovery report (#1484). HARNESS_SUITES is every tracked *.test.sh minus
# HARNESS_EXCLUDE and UMASK_SUITES is the subset carrying UMASK_MARKER — both
# filled by discover_plan above. This replaces the registration guard: a suite
# cannot be "unregistered" any more because there is no register; what CAN go
# wrong (no shebang, stale exclude, marker set empty) was already reported by
# discover_plan through err(), so only summarise here.
if [ "$plan_findings" -eq 0 ]; then
  say "  ok ${#HARNESS_SUITES[@]} tracked *.test.sh suites discovered (${HARNESS_EXCLUDED_N} excluded), all with a shebang; ${#UMASK_SUITES[@]} declare '$UMASK_MARKER'"
else
  err "suite discovery reported $plan_findings finding(s) — see FAIL lines above"
fi
# A suite reports its own tally on a final `PASS=<n> FAIL=<n>` line, which is
# what gets echoed next to its name below. A suite that omits it still shows
# "ok", just with a blank count — so a suite that silently asserted nothing
# would be indistinguishable from one that asserted a hundred things. Six
# suites printed a lowercase `pass=`/`fail=` variant and read as blank here.
# Require the line, so the tally can be trusted as evidence.
suite_summary() { # <output-file> <suite> [label]
  local s; s="$(grep -E '^PASS=[0-9]+ FAIL=[0-9]+$' "$1" | tail -1)"
  if [ -n "$s" ]; then say "  ok $s $2${3:+ $3}"
  else err "no 'PASS=<n> FAIL=<n>' summary line: $2${3:+ $3}"; fi
}

# #1903: a failing suite used to get only `tail -5`, which showed the end of
# its output — for suites that print their `PASS=<n> FAIL=<n>` tally and then
# run python files (ccc-skill-promotion.test.sh runs nine after its tally),
# that window showed the LAST python file's `OK` and buried the real failure
# above it. On failure, surface every assertion/summary marker with line
# numbers plus a wider tail, so a CI log shows WHICH case failed without a
# local rerun.
suite_failure_detail() { # <output-file>
  local hits
  hits="$(grep -nE '^(FAIL:|ERROR:|FAILED|Traceback|PASS=[0-9]+ FAIL=[0-9]+$)' "$1" | head -30 || true)"
  [ -n "$hits" ] && printf '%s\n' "$hits"
  tail -20 "$1"
}

# Umask-0002 variant (#770): the ownership contract fail-closes on
# group/other-writable skill dirs, so the umask-sensitive suites must also
# pass on nodes whose default umask is 0002. CI runs 0022 — run these twice.
# UMASK_SUITES = the suites declaring UMASK_MARKER in their header (discovered).

# Hook-test work list: every discovered suite once, then the umask-0002
# re-runs — one flat list so the shard split below sees both kinds of run.
# Entry shape: "<suite>" or "<suite><TAB>umask0002".
HOOK_RUNS=()
for t in "${HARNESS_SUITES[@]}"; do HOOK_RUNS+=("$t"); done
for t in "${UMASK_SUITES[@]}"; do HOOK_RUNS+=("$t"$'\t'"umask0002"); done
hook_run_suite() { printf '%s' "${1%%$'\t'*}"; }
hook_run_label() { # <run> -> "<suite>" or "<suite> (umask 0002)"
  case "$1" in
    *$'\t'umask0002) printf '%s (umask 0002)' "${1%%$'\t'*}" ;;
    *) printf '%s' "$1" ;;
  esac
}

# Per-run weight in seconds, used only to split the list into shards. Only
# suites measured at >= 20 s are listed; the other ~161 runs averaged ~3 s.
# Re-measured 2026-11-01 (#2610) as the MEDIAN over 10 successful harness-ci
# runs (41251369667 .. 41260394525): per-suite gaps between consecutive `ok`
# lines in the shard logs; both umask variants of a suite share one weight.
# A single-run table drifts — 2026-10-31's (run 41161296547) already had
# ccc-doctor at 95 s against a 115 s median. History: the #1482 table (main
# run 33930573500) ran its shards 656 / 253 / 337 / 600 s against ~267 s
# estimates, because ccc-skill-autosave and ccc-self-update were weighted as
# 3 s suites. Re-measure (median over several runs) when a shard drifts well
# past the others.
hook_run_weight() { # <suite> -> seconds
  case "$1" in
    scripts/setup.test.sh) echo 172 ;;
    scripts/ccc-skill-autosave.test.sh) echo 121 ;;
    scripts/ccc-doctor.test.sh) echo 115 ;;
    scripts/ccc-self-update.test.sh) echo 86 ;;
    scripts/install-nunchi.test.sh) echo 70 ;;
    scripts/termux-restart-frontends.test.sh) echo 53 ;;
    claude/hooks/skill-review/autoinstall.test.sh) echo 51 ;;
    scripts/ccc-memory.test.sh) echo 33 ;;
    scripts/ccc-skill-promotion.test.sh) echo 30 ;;
    scripts/quick-check.test.sh) echo 28 ;;
    scripts/fleet-bridge-watch.test.sh) echo 26 ;;
    claude/hooks/skill-review/curator.test.sh) echo 26 ;;
    bridge/start-lib.test.sh) echo 26 ;;
    claude/hooks/nunchi/nunchi.test.sh) echo 23 ;;
    claude/hooks/nunchi/bench.test.sh) echo 23 ;;
    *) echo 3 ;;
  esac
}

# Shard assignment (CCC_HARNESS_SHARD=<i>/<n>): deterministic greedy
# bin-packing (LPT) — runs are taken heaviest-first (list order breaks
# ties) and each goes to the currently lightest shard, so the two
# setup.test.sh runs, ccc-doctor and install-nunchi land on DIFFERENT shards
# instead of colliding the way index-modulo-n could. Each shard then runs
# its runs in list order. n=1 (the default) puts everything on shard 1,
# i.e. the plain full run, in exactly today's order.
HOOK_RUN_SHARD=()
shard_load=()
for ((s = 1; s <= shard_n; s++)); do shard_load[s]=0; done
while read -r _ idx w; do
  idx=$((10#$idx))
  best=1
  for ((s = 2; s <= shard_n; s++)); do
    [ "${shard_load[s]}" -lt "${shard_load[best]}" ] && best=$s
  done
  HOOK_RUN_SHARD[idx]=$best
  shard_load[best]=$((shard_load[best] + w))
done < <(
  for ((i = 0; i < ${#HOOK_RUNS[@]}; i++)); do
    w="$(hook_run_weight "$(hook_run_suite "${HOOK_RUNS[i]}")")"
    printf '%06d %06d %d\n' "$((999999 - w))" "$i" "$w"
  done | LC_ALL=C sort
)
shard_count() { # <shard> -> number of runs assigned to it
  local i n=0
  for ((i = 0; i < ${#HOOK_RUNS[@]}; i++)); do
    [ "${HOOK_RUN_SHARD[i]}" = "$1" ] && n=$((n + 1))
  done
  echo "$n"
}
shard_list() { # <shard> -> one label per line
  local i
  for ((i = 0; i < ${#HOOK_RUNS[@]}; i++)); do
    [ "${HOOK_RUN_SHARD[i]}" = "$1" ] && say "    $(hook_run_label "${HOOK_RUNS[i]}")"
  done
}

if [ "${CCC_HARNESS_LIST_ONLY:-0}" = 1 ]; then
  say "== hook-test shard assignment (${#HOOK_RUNS[@]} runs, $shard_n shard(s)) =="
  for ((s = 1; s <= shard_n; s++)); do
    say "  shard $s/$shard_n: $(shard_count "$s") runs, est. ${shard_load[s]}s"
    shard_list "$s"
  done
  exit 0
fi

if [ "$phase_hook_tests" = 1 ]; then
if [ "$shard_n" -gt 1 ]; then
  say "  shard $shard_i/$shard_n: $(shard_count "$shard_i") of ${#HOOK_RUNS[@]} hook-test runs (est. ${shard_load[shard_i]}s)"
  shard_list "$shard_i"
fi
for ((i = 0; i < ${#HOOK_RUNS[@]}; i++)); do
  [ "${HOOK_RUN_SHARD[i]}" = "$shard_i" ] || continue
  t="$(hook_run_suite "${HOOK_RUNS[i]}")"
  [ -f "$t" ] || { err "missing test: $t"; continue; }
  case "${HOOK_RUNS[i]}" in
    *$'\t'umask0002)
      if ( umask 0002; run_suite "$t" ) >"$TMP/htest.out" 2>&1; then suite_summary "$TMP/htest.out" "$t" "(umask 0002)";
      else err "test failed (umask 0002): $t"; suite_failure_detail "$TMP/htest.out"; fi ;;
    *)
      if run_suite "$t" >"$TMP/htest.out" 2>&1; then suite_summary "$TMP/htest.out" "$t";
      else err "test failed: $t"; suite_failure_detail "$TMP/htest.out"; fi ;;
  esac
done
fi # phase_hook_tests

# Static phase, part 2 (sections 4b-7).
if [ "$phase_static" = 1 ]; then
# 4b) scripts/ python tests: ONE pytest pass (#3139). Every PYTEST_FILES entry
# (discovered above) goes to a single `python3 -m pytest` with the repo config
# (pyproject.toml: python_files, pythonpath), run through run_scrubbed — the
# CCC_*/NUNCHI_* scrub the hook-test suites get (#1064) and the inline
# `python3 scripts/<x>_test.py` blocks above never had. Those blocks, the
# *.test.sh wrappers and the ci.yml pytest list still run the same files: the
# double run is deliberate (#3139 PR1) and proves the wirings agree before
# PR2-3 delete them. pytest is a CI tool, not a node dependency: when the
# pass's interpreter cannot import it the pass is skipped with a note — except
# under GitHub Actions (GITHUB_ACTIONS=true), where that is a FAIL, so CI can
# never skip it silently. The interpreter is CCC_HARNESS_PYTEST_PYTHON
# (default python3): the validate-harness-static job points it at a separate
# setup-python install that carries pytest, so every OTHER static check keeps
# running on the runner's bare python3, the node-like interpreter it has
# always used.
# Wall time (2026-12-14, 124 files, shared 8-core host): ~380-450 s in one
# process, ~115-180 s on 4 pytest-xdist workers, so xdist is used when
# importable. --dist loadfile keeps every file's tests in one worker, in file
# order — the unit a file had as its own `python3 <file>` process. (Under
# xdist, ccc_codex_memory_test.py's multiprocessing fork draws Python 3.12's
# "multi-threaded, fork() may deadlock" DeprecationWarning; look there first
# if the pass ever hangs. Sequential and reverse-order runs are clean.)
# The quick phase runs only the test files changed since its base (the scope
# rule of its shellcheck pass above): the full pass takes minutes, not seconds.
say "== scripts/ python tests (one pytest pass, #3139) =="
pytest_python="${CCC_HARNESS_PYTEST_PYTHON:-python3}"
PYTEST_RUN=(${PYTEST_FILES[@]+"${PYTEST_FILES[@]}"})
if [ "${phase_quick:-0}" = 1 ]; then
  PYTEST_RUN=()
  if [ "$quick_sc_scoped" = 1 ]; then
    for f in ${PYTEST_FILES[@]+"${PYTEST_FILES[@]}"}; do
      [ -n "${QUICK_CHANGED[$f]+x}" ] && PYTEST_RUN+=("$f")
    done
  fi
fi
if [ "${#PYTEST_FILES[@]}" -eq 0 ]; then
  err "pytest pass scope is empty (discovery failed?)"
elif [ "${#PYTEST_RUN[@]}" -eq 0 ]; then
  if [ "$quick_sc_scoped" = 1 ]; then
    say "  quick: no scripts/ test file changed since the base — pytest pass skipped (the static phase / CI runs all ${#PYTEST_FILES[@]})"
  else
    say "  quick: no base ref resolved — pytest pass skipped (the static phase / CI runs all ${#PYTEST_FILES[@]})"
  fi
elif ! command -v "$pytest_python" >/dev/null 2>&1 \
     || ! "$pytest_python" -c 'import sys, pytest; sys.exit(int(pytest.__version__.split(".")[0]) < 7)' >/dev/null 2>&1; then
  # pytest >= 7: the pass relies on the `pythonpath` ini option (pytest 7.0);
  # an older pytest (e.g. Ubuntu 22.04's python3-pytest 6.2) would false-red.
  if [ "${GITHUB_ACTIONS:-}" = true ]; then
    err "$pytest_python cannot import pytest >= 7 — CI must run the scripts/ pytest pass (#3139); install it in the workflow job"
  else
    say "  ($pytest_python cannot import pytest >= 7 — scripts/ pytest pass skipped on this host; CI runs it)"
  fi
else
  pytest_par=()
  if [ "${phase_quick:-0}" != 1 ] && "$pytest_python" -c 'import xdist' >/dev/null 2>&1; then
    pytest_par=(-n auto --maxprocesses 4 --dist loadfile)
  fi
  if run_scrubbed "$pytest_python" -m pytest -q -p no:cacheprovider -rfE ${pytest_par[@]+"${pytest_par[@]}"} \
       "${PYTEST_RUN[@]}" >"$TMP/pytest-pass.out" 2>&1; then
    say "  ok $(tail -1 "$TMP/pytest-pass.out") — ${#PYTEST_RUN[@]} of ${#PYTEST_FILES[@]} scripts/ test files$([ "${phase_quick:-0}" = 1 ] && printf ' (quick: changed files)'), CCC_*/NUNCHI_* scrubbed"
  else
    err "scripts/ pytest pass failed (#3139) — rerun one file: python3 -m pytest -q <file> with CCC_*/NUNCHI_* unset"
    suite_failure_detail "$TMP/pytest-pass.out"
  fi
fi

# 5) skill + agent frontmatter (must start with --- and carry name: + description:)
say "== frontmatter =="
fm_check() { # <file> — nonzero on any finding so the caller's `&& say ok`
  # line stays truthful (err only sets fail=1 and returns 0, so a bare
  # `return` after it used to print a contradictory "ok" after the FAIL).
  local f="$1" bad=0
  head -1 "$f" | grep -q '^---' || { err "no frontmatter: $f"; return 1; }
  awk 'NR>1 && /^---/{exit} {print}' "$f" | grep -q '^name:'        || { err "no name: in $f"; bad=1; }
  awk 'NR>1 && /^---/{exit} {print}' "$f" | grep -q '^description:' || { err "no description: in $f"; bad=1; }
  return "$bad"
}
for f in skills/*/SKILL.md; do [ -f "$f" ] && fm_check "$f" && say "  ok $f"; done
for f in codex/skills/*/SKILL.md; do [ -f "$f" ] && fm_check "$f" && say "  ok $f"; done
for f in claude/agents/*.md;      do [ -f "$f" ] && fm_check "$f" && say "  ok $f"; done
# A2A subagent cost-tier metadata (#54): advisory only; no hard-coded model routing.
for f in claude/agents/a2a-*.md; do
  [ -f "$f" ] || continue
  fm="$(awk 'NR>1 && /^---/{exit} {print}' "$f")"
  if grep -q '^model_tier:[[:space:]]*\(low-cost\|upper\)$' <<<"$fm"; then say "  ok model_tier $f";
  else err "missing/invalid model_tier in $f (expected low-cost or upper)"; fi
  grep -q '^model_tier_default:[[:space:]]*inherit-parent-unless-overridden$' <<<"$fm" \
    && say "  ok model_tier_default $f" || err "missing safe model_tier_default in $f"
  grep -qi 'cost/token' "$f" \
    && say "  ok cost/token reporting note $f" || err "missing cost/token reporting note in $f"
done
# web-reader isolation (#2892 A, #2985): its whole point is holding no shell,
# file, or agent tool, so every entry on its `tools:` line must be a read-only
# web tool. Allowlist, not denylist: a new built-in tool cannot slip in unseen.
# The fleet browser server is listed by exact tool name (#3106): only its two
# profile-free GET readers qualify; every other tool there drives the logged-in
# browser, so a `mcp__fleet-browser__*` pattern must never be accepted.
web_reader_tools_check() { # <file> — nonzero on any finding
  local f="$1" line t bad=0
  line="$(awk 'NR>1 && /^---/{exit} /^tools:/{sub(/^tools:[[:space:]]*/, ""); print; exit}' "$f")"
  [ -n "$line" ] || { err "web-reader: no tools: line in $f (an absent list inherits every tool)"; return 1; }
  IFS=',' read -ra _wr_tools <<<"$line"
  for t in "${_wr_tools[@]}"; do
    t="${t#"${t%%[![:space:]]*}"}"; t="${t%"${t##*[![:space:]]}"}"
    case "$t" in
      WebSearch|WebFetch|mcp__firecrawl__firecrawl_*|mcp__searxng__*|mcp__context7__*) ;;
      mcp__fleet-browser__web_read_static|mcp__fleet-browser__web_read_rendered) ;;
      *) err "web-reader: non-web tool '$t' in $f (must stay shell/file/agent-free)"; bad=1 ;;
    esac
  done
  return "$bad"
}
if [ -f claude/agents/web-reader.md ]; then
  web_reader_tools_check claude/agents/web-reader.md && say "  ok web-reader tools are web-only"
  # The per-site public-route table (#2985) is duplicated in the shell-free
  # reader and the all-harness skill; both must keep naming the same routes.
  for _wr_route in api.fxtwitter.com/status/ hn.algolia.com/api/v1/items/ \
      arctic-shift.photon-reddit.com/api/posts/ids www.youtube.com/oembed; do
    for _wr_doc in claude/agents/web-reader.md skills/web-routing/SKILL.md; do
      grep -Fq "$_wr_route" "$_wr_doc" || err "public route $_wr_route missing from $_wr_doc (#2985 table drift)"
    done
  done
else
  err "claude/agents/web-reader.md is missing (#2892 A)"
fi
for f in claude/output-styles/*.md; do [ -f "$f" ] && fm_check "$f" && say "  ok $f"; done
# slash commands: frontmatter must carry description: (command name = filename, so no name:)
for f in claude/commands/*.md; do
  [ -f "$f" ] || continue
  head -1 "$f" | grep -q '^---' || { err "no frontmatter: $f"; continue; }
  awk 'NR>1 && /^---/{exit} {print}' "$f" | grep -q '^description:' || err "no description: in $f"
  say "  ok $f"
done

# 6) hooks referenced by settings (base + overlay) must exist on disk
# The character class admits `/` so subdirectory hooks (distill/pending-drain.sh,
# skill-review/curator-bump.sh) are checked too — the old class silently dropped
# them from REFS (#1476). Paths are compared relative to /root/.claude/hooks/, and
# a `..` segment is an error rather than a silent skip.
say "== referenced hooks exist =="
mapfile -t REFS < <(jq -r '.. | .command? // empty' claude/settings.base.json claude/hooks/enforcement-overlay.json 2>/dev/null | grep -oE '/root/.claude/hooks/[A-Za-z0-9_./-]+\.sh' | sort -u)
for r in "${REFS[@]}"; do
  rel="${r#/root/.claude/hooks/}"
  case "/$rel/" in */../*) err "settings hook reference escapes the hook tree: $r"; continue ;; esac
  base="claude/hooks/$rel"
  if [ -f "$base" ]; then say "  ok $base"; else err "settings references missing hook: $r ($base)"; fi
done

# 6a) every referenced hook must ALSO be installed by setup.sh — a hook that exists in the
# repo but is not copied to ~/.claude would be referenced-but-missing on a real install
# (e.g. evidence-gate.sh was added to the Stop hook but initially omitted from setup.sh).
# setup.sh no longer hand-lists hook cps: it deploys the shared hook-tree walk
# (ccc_hook_tree_files, scripts/lib/harness-paths.sh). Derive the expected set from
# the SAME walk so installer and validator share one convention (#569; the 3-way
# hand-list drift behind the #564 mtime-prune miss).
say "== referenced hooks installed by setup.sh (shared hook-tree walk) =="
# shellcheck source=lib/harness-paths.sh
. scripts/lib/harness-paths.sh
if grep -q 'ccc_hook_tree_files "\$SRC"' setup.sh 2>/dev/null; then
  say "  ok setup.sh deploys hooks via the shared ccc_hook_tree_files walk"
else
  err "setup.sh does not deploy hooks via the shared ccc_hook_tree_files walk"
fi
mapfile -t DEPLOYED < <(ccc_hook_tree_files "$ROOT")
[ "${#DEPLOYED[@]}" -gt 0 ] || err "hook-tree walk found no deployable hooks under claude/hooks"
# Consume the full inventory: grep -q may close early, making printf exit
# with SIGPIPE and pipefail falsely report an existing hook as missing (#1548).
for r in "${REFS[@]}"; do
  hook="${r#/root/.claude/hooks/}"  # relative form matches the walk's output (#1476)
  if printf '%s\n' "${DEPLOYED[@]}" | grep -Fx -- "$hook" >/dev/null; then
    say "  ok setup.sh installs $hook"
  else
    err "setup.sh does not install referenced hook: $hook (excluded from the hook-tree walk)"
  fi
done
# Full-tree exclusion parity: every file the walk SKIPS must match a documented
# non-deployable pattern (tests/fixtures, bytecode, docs, settings-compose wiring).
# An accidental new exclusion in ccc_hook_tree_files — or a deployable file that
# a future pattern mistakenly swallows — fails here instead of silently shipping
# an install that is missing the file.
tree_parity_ok=1
while IFS= read -r f; do
  printf '%s\n' "${DEPLOYED[@]}" | grep -Fx -- "$f" >/dev/null && continue
  case "$f" in
    *.test.sh|*.test.py|lib/test-stub.sh|__pycache__/*|*/__pycache__/*|*.pyc|*.md|hooks.json|enforcement-overlay.json)
      : ;;  # documented exclusion
    *)
      tree_parity_ok=0
      err "claude/hooks/$f is not deployed by the hook-tree walk and matches no documented exclusion" ;;
  esac
done < <(cd claude/hooks && find . -type f | sed 's|^\./||' | LC_ALL=C sort)
[ "$tree_parity_ok" = 1 ] && say "  ok hook-tree exclusions all match documented non-deployable patterns"

# 6b) Single-owner invariant: base (node-local) and overlay (portable) must NOT share any
# hook event, or a standalone install would double-register; and the overlay must match the
# plugin's hooks/hooks.json modulo the path prefix (same events, matchers, script basenames),
# so the two registration paths (setup.sh vs plugin) stay in sync.
say "== settings base/overlay/plugin parity =="
shared="$(jq -rn --slurpfile b claude/settings.base.json --slurpfile o claude/hooks/enforcement-overlay.json \
  '($b[0].hooks|keys) as $bk | ($o[0].hooks|keys) as $ok | ($bk - ($bk - $ok)) | .[]' 2>/dev/null)"
[ -z "$shared" ] && say "  ok base/overlay hook events disjoint" \
  || err "base and overlay share hook event(s) — would double-fire standalone: $shared"
# normalize: event -> sorted "matcher|basename(cmd)" set, comparing overlay vs plugin hooks.json
norm() { jq -S '.hooks | to_entries | map({event:.key, items:(.value|map({m:(.matcher//""),
          c:(.hooks|map(.command|capture("/(?<b>[A-Za-z0-9_.-]+\\.sh)").b // .)|sort)})|sort)})' "$1" 2>/dev/null; }
if diff <(norm claude/hooks/enforcement-overlay.json) <(norm claude/hooks/hooks.json) >/dev/null 2>&1; then
  say "  ok overlay ≡ plugin hooks.json (events/matchers/scripts match modulo path)"
else
  err "overlay and plugin hooks/hooks.json diverged — setup.sh and plugin would enforce differently"
fi
# 6c) Rendered standalone settings (base + overlay) must be valid and carry all hook events.
if jq -s '.[0] as $b | .[1] as $o | $b | .hooks = ($b.hooks + $o.hooks)' \
     claude/settings.base.json claude/hooks/enforcement-overlay.json >"$TMP/rendered.json" 2>/dev/null \
   && jq -e '.hooks.SessionStart and .statusLine and .outputStyle' "$TMP/rendered.json" >/dev/null 2>&1; then
  say "  ok rendered standalone settings valid (node-local + portable + statusLine + outputStyle)"
else
  err "rendered standalone settings (base+overlay) invalid or missing expected keys"
fi

# 7) Tier 3: statusline smoke + settings wiring
say "== statusline + settings wiring =="
if [ -f claude/hooks/statusline.sh ]; then
  SAMPLE='{"session_id":"validate-session","model":{"display_name":"T"},"context_window":{"used_percentage":42.5,"total_input_tokens":850,"context_window_size":200000},"cost":{"total_cost_usd":1.2},"rate_limits":{"five_hour":{"used_percentage":12,"resets_at":2000000000}},"exceeds_200k_tokens":true,"output_style":{"name":"ccc-report"},"workspace":{"current_dir":"'"$ROOT"'"}}'
  if out="$(printf '%s' "$SAMPLE" | CCC_NODE=ci CCC_STATE_DIR="$TMP/status-state" CCC_STATUSLINE_USAGE_COLLECTOR="$ROOT/claude/hooks/statusline-usage.py" bash claude/hooks/statusline.sh 2>/dev/null)" && [ -n "$out" ]; then
    say "  ok statusline.sh emits output"
  else err "statusline.sh produced no output / non-zero"; fi
  # The collector runs detached from the render path (its interpreter start
  # must not tax every status-line render), so give its snapshot a bounded
  # moment to land before asserting on it.
  collector_ok=0
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    if find "$TMP/status-state/usage" -type f -name '*.json' -perm 0600 2>/dev/null | grep -q .; then
      collector_ok=1
      break
    fi
    sleep 0.25
  done
  if [ "$collector_ok" = 1 ]; then
    say "  ok statusline usage collector writes owner-only snapshot"
  else err "statusline usage collector did not write owner-only snapshot"; fi
  # empty input must not crash (fail-open to a usable bar)
  printf '%s' '' | CCC_NODE=ci bash claude/hooks/statusline.sh >/dev/null 2>&1 \
    && say "  ok statusline.sh survives empty input" || err "statusline.sh crashed on empty input"
  # git TTL cache must be a valid, non-empty record for a CLEAN repo. The
  # historical regression class: a malformed write truncated the cache so
  # clean repos re-ran git status on every render. The cache is a one-line
  # TSV (ts<TAB>branch<TAB>dirty) read by the bash builtin — statusline.test.sh
  # covers hit/miss behavior; this smoke check pins the persisted shape.
  clean_repo="$TMP/status-clean-repo"
  if git init -q "$clean_repo" 2>/dev/null \
     && git -C "$clean_repo" -c user.email=ci@local -c user.name=ci commit -q --allow-empty -m init 2>/dev/null; then
    printf '{"workspace":{"current_dir":"%s"}}' "$clean_repo" \
      | CCC_NODE=ci HOME="$TMP/status-home" bash claude/hooks/statusline.sh >/dev/null 2>&1 || true
    cache_tsv="$(find "$TMP/status-home/.claude/cache/git-status" -name '*.tsv' 2>/dev/null | head -1)"
    cache_line=""
    [ -n "$cache_tsv" ] && IFS= read -r cache_line < "$cache_tsv" 2>/dev/null
    if [ -n "$cache_line" ] \
       && printf '%s' "$cache_line" | grep -Eq $'^[0-9]+\t[^\t]+\t0$'; then
      say "  ok statusline git cache records a clean repo"
    else err "statusline git cache invalid/empty for a clean repo"; fi
  fi
fi
# settings statusLine command must point at an installed script that exists in-repo
SL_CMD="$(jq -r '.statusLine.command // empty' claude/settings.base.json 2>/dev/null)"
if [ -n "$SL_CMD" ]; then
  base="claude/hooks/$(basename "${SL_CMD##* }")"
  [ -f "$base" ] && say "  ok statusLine -> $base" || err "settings statusLine references missing script: $SL_CMD ($base)"
fi
# settings outputStyle must name a shipped output-style file
OS="$(jq -r '.outputStyle // empty' claude/settings.base.json 2>/dev/null)"
if [ -n "$OS" ]; then
  if grep -rqi "^name:[[:space:]]*$OS\b" claude/output-styles/*.md 2>/dev/null \
     || [ -f "claude/output-styles/$OS.md" ]; then say "  ok outputStyle -> $OS";
  else err "settings outputStyle '$OS' has no matching claude/output-styles/*.md"; fi
fi
fi # phase_static, part 2

say "===================="
if [ "$fail" = "0" ]; then say "HARNESS VALIDATION: PASS"; else say "HARNESS VALIDATION: FAIL"; fi
exit "$fail"
