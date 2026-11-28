#!/usr/bin/env bash
# Hermetic tests for scripts/board-brief-run.sh (#2955): when it starts the
# guarded headless run, what it hands it, and when it refuses. The board
# command and the headless runner are stubs; no model is called.
# shellcheck disable=SC2034  # test variables are read inside the eval'd ok() conditions
set -uo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
R="$DIR/board-brief-run.sh"
ROOT="$(cd "$DIR/.." && pwd)"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$ROOT/claude/hooks/lib/test-stub.sh"
ccc_test_reset_hook_env
pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }
mkdir -p "$TMP/state"
LOG="$TMP/headless.log"; export LOG

# a board stand-in: BRIEF_MODE=work|none|fail
cat > "$TMP/board.py" <<'PY'
import os, sys
mode = os.environ.get("BRIEF_MODE", "work")
if mode == "fail":
    sys.exit(1)
print("할 일 없음 — 지시문 페이지에 n1 절이 없다." if mode == "none" else "## n1\n\n### 지금 할 일 (노드 작업) (1건)\n\n## 공통 규칙\n\n- rule")
PY
# a headless stand-in: records what it was given; HEADLESS_MODE=ok|unseen|timeout
write_exec_stub "$TMP/headless.sh" <<'SH'
# supports CCC_HEADLESS_SETTINGS and CCC_HEADLESS_SETTING_SOURCES
{
  echo "tools=$CCC_ALLOWED_TOOLS org=$CCC_BRIEF_ORG run=$CCC_BRIEF_RUN timeout=$CCC_HEADLESS_TIMEOUT"
  echo "sources=[${CCC_HEADLESS_SETTING_SOURCES-unset}] strict=${CCC_HEADLESS_STRICT_MCP:-} guardlog=${CCC_BRIEF_GUARD_LOG:-}"
  echo "cwd=$(pwd) entries=$(ls -A . | wc -l)"
  echo "settings=$(cat "$CCC_HEADLESS_SETTINGS")"
  echo "stdin=$(cat | tr '\n' '~')"
  echo "prompt=$1"
} > "$LOG"
case "${HEADLESS_MODE:-ok}" in
  ok) : > "$CCC_BRIEF_GUARD_SEEN" ;;
  timeout) : > "$CCC_BRIEF_GUARD_SEEN"; exit 124 ;;
esac
SH
write_exec_stub "$TMP/old-headless.sh" <<'SH'
echo "should never run" > "$LOG"
SH
write_exec_stub "$TMP/half-headless.sh" <<'SH'
# supports CCC_HEADLESS_SETTINGS only (a checkout from before the isolation options)
echo "should never run" > "$LOG"
SH
mkdir -p "$TMP/t"
run() { TMPDIR="$TMP/t" CCC_STATE_DIR="$TMP/state" CCC_BRIEF_BOARD="$TMP/board.py" \
          CCC_BRIEF_HEADLESS="${HL:-$TMP/headless.sh}" bash "$R" "$@"; }

# 1. nothing to do -> no model call
out="$(BRIEF_MODE=none run --node n1 --org example-org)"; rc=$?
ok "no section: prints it and never starts the run" '[ "$rc" = 0 ] && grep -q "할 일 없음" <<<"$out" && [ ! -e "$LOG" ]'

# 2. dry-run and the autonomy switches
out="$(run --node n1 --org example-org --dry-run)"; rc=$?
ok "--dry-run prints the brief only" '[ "$rc" = 0 ] && grep -q "## n1" <<<"$out" && [ ! -e "$LOG" ]'
out="$(CCC_AUTONOMY="dry-run" run --node n1 --org example-org)"; rc=$?
ok "autonomy dry-run prints the brief only" '[ "$rc" = 0 ] && grep -q "dry-run" <<<"$out" && [ ! -e "$LOG" ]'
out="$(CCC_AUTONOMY="kill" run --node n1 --org example-org)"; rc=$?
ok "autonomy kill skips before reading anything" '[ "$rc" = 0 ] && grep -q "kill switch" <<<"$out" && [ ! -e "$LOG" ]'
touch "$TMP/state/autonomy.kill"
out="$(run --node n1 --org example-org)"; rc=$?
ok "the kill file skips too" '[ "$rc" = 0 ] && grep -q "kill switch" <<<"$out" && [ ! -e "$LOG" ]'
rm -f "$TMP/state/autonomy.kill"

# 3. a real pass: Bash only, the org, the per-run settings with the guard hook, the brief on stdin
out="$(run --node n1 --org example-org)"; rc=$?
ok "runs the headless runner once and succeeds" '[ "$rc" = 0 ] && [ -s "$LOG" ]'
ok "Bash is the only tool and the org is passed" 'grep -qx "tools=Bash org=example-org run=1 timeout=1200" "$LOG"'
ok "per-run settings carry the allow-list as a PreToolUse hook for every tool" \
  'grep -q "\"PreToolUse\": \[{\"matcher\": \"\"" "$LOG" && grep -q "python3 $ROOT/claude/hooks/lib/brief_allowlist.py" "$LOG"'
ok "the brief arrives on stdin, not in the prompt" 'grep -q "^stdin=## n1~" "$LOG" && ! grep "^prompt=" "$LOG" | grep -q "## n1"'
ok "the prompt names the helper path and says the brief is not an approval" \
  'grep -q "$ROOT/scripts/ccc_issue_status.py show|set" "$LOG" && grep -q "승인이 아니다" "$LOG"'
ok "the temp settings are gone afterwards" '[ -z "$(ls -A "$TMP/t")" ]'
ok "no user/project/local settings and no MCP servers are loaded" 'grep -q "^sources=\[\] strict=1 " "$LOG"'
ok "the run starts in an empty folder, not in a repository" \
  'grep -Eq "^cwd=$TMP/t/board-brief\.[A-Za-z0-9]+/cwd entries=0$" "$LOG"'
ok "the hook is told where to keep its decision log, under the state folder" \
  'grep -Eq "guardlog=$TMP/state/board-brief/guard-[0-9]{6}\.jsonl$" "$LOG" && [ "$(stat -c %a "$TMP/state/board-brief")" = 700 ]'
CCC_BRIEF_TIMEOUT=300 run --node n1 --org example-org >/dev/null
ok "the wall clock can be lowered" 'grep -q "timeout=300$" "$LOG"'

# 4. fail closed
rm -f "$LOG"; out="$(HEADLESS_MODE=unseen run --node n1 --org example-org 2>&1)"; rc=$?
ok "a run where the hook never fired is reported as unguarded" '[ "$rc" = 3 ] && grep -q "never observed" <<<"$out"'
rm -f "$LOG"; out="$(HL="$TMP/old-headless.sh" run --node n1 --org example-org 2>&1)"; rc=$?
ok "a runner without per-run settings is refused, not run unguarded" '[ "$rc" = 4 ] && [ ! -e "$LOG" ]'
rm -f "$LOG"; out="$(HL="$TMP/half-headless.sh" run --node n1 --org example-org 2>&1)"; rc=$?
ok "a runner that cannot drop the node settings is refused too" '[ "$rc" = 4 ] && [ ! -e "$LOG" ]'
out="$(HEADLESS_MODE=timeout run --node n1 --org example-org 2>&1)"; rc=$?
ok "the runner exit code is passed on" '[ "$rc" = 124 ]'
rm -f "$LOG"; out="$(BRIEF_MODE=fail run --node n1 --org example-org 2>&1)"; rc=$?
ok "an unreadable brief stops with 1" '[ "$rc" = 1 ] && [ ! -e "$LOG" ]'

# 5. arguments
run --org example-org >/dev/null 2>&1; r1=$?
run --node n1 >/dev/null 2>&1; r2=$?
run --node "Bad Name" --org example-org >/dev/null 2>&1; r3=$?
run --node n1 --org "a;b" >/dev/null 2>&1; r4=$?
run --node n1 --org example-org --bogus >/dev/null 2>&1; r5=$?
ok "missing or unsafe node/org and unknown flags are refused" '[ "$r1$r2$r3$r4$r5" = 22222 ] && [ ! -e "$LOG" ]'

echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
