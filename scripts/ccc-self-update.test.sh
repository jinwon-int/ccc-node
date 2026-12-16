#!/usr/bin/env bash
# Tests for ccc-self-update.sh — hermetic: fixture git repos + fake systemctl.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
SELFUP="$HERE/ccc-self-update.sh"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$HERE/../claude/hooks/lib/test-stub.sh"
# Fixtures supply every CCC_* input this suite needs; ambient harness variables
# from a live node must not reach them (#1023).
ccc_test_reset_hook_env
pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT

ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }

export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t

# Keep fixtures hermetic when the operator shell exports live self-update
# settings. In particular, a real busy health file must not defer every fixture
# update before the tests install their own health file in section 7. Unsetting
# CCC_SELF_UPDATE_HEALTH_FILE is NOT enough: the script then falls back to the
# node's real ~/.telegram_bot/health.json, and on a node whose bridge is
# actively serving a session every fixture update defers (rc=8) and the suite
# mass-fails. Point it at a nonexistent fixture path instead (fail-open).
# CODEX_HOME must likewise never resolve to the operator's real ~/.codex: the
# artifact snapshot/rollback covers the Codex policy config (#1131), so an
# unset CODEX_HOME would let a FAILED-fixture restore delete the live file.
unset CCC_SELF_UPDATE_BRANCH CCC_SELF_UPDATE_SERVICES
unset CCC_SELF_UPDATE_RESTART_CMD CCC_SELF_UPDATE_HEALTH_CMD
unset CCC_SELF_UPDATE_RESTART_COMMAND_TIMEOUT_SECONDS
unset CCC_SELF_UPDATE_RESTART_CMD_FILE CCC_SELF_UPDATE_HEALTH_CMD_FILE
unset CCC_SELF_UPDATE_HEALTH_FRESH_SECONDS
unset CCC_SELF_UPDATE_BUSY_MAX_SECONDS CCC_SELF_UPDATE_MAX_DEFER_SECONDS
unset CCC_SELF_UPDATE_MIN_DEFER_TICKS
unset CCC_SELF_UPDATE_REAPPLY CCC_SELF_UPDATE_CRONTAB_CMD
unset CODEX_HOME
# The bridge runtime preflight (bridge/runtime_config_check.py) prefers the
# process environment over the fixture bridge/.env. A shell launched by the
# Telegram bridge inherits a valid CLAUDE_PROCESS_TIMEOUT, which masks the
# fixture's invalid value and turns the preflight-rollback cases into false
# FAILs (#2236). Drop both keys the preflight reads.
unset CLAUDE_PROCESS_TIMEOUT CCC_DELEGATED_TASK_STALL_SECONDS
export CCC_SELF_UPDATE_HEALTH_FILE="$TMP/no-such-health.json"
# The commit-provenance gate asks GitHub who authored each incoming commit; these
# fixtures fetch from a local bare repo (not a GitHub remote), so the default
# `enforce` would hold every changed tick. Its behaviour is covered end-to-end
# by scripts/ccc-self-update-provenance.test.sh.
export CCC_SELF_UPDATE_PROVENANCE_MODE=off
# Same for the Matrix frontend's health file (never the node's real ~/.ccc-matrix).
export CCC_SELF_UPDATE_MATRIX_HEALTH_FILE="$TMP/no-such-matrix-health.json"
export CCC_SELF_UPDATE_HANDE_HEALTH_FILE="$TMP/no-such-hande-health.json"
# #2935 C: never read a real ~/.ccc-node pointer; cases below opt in explicitly.
export CCC_SELF_UPDATE_SERVING_POINTER="$TMP/no-such-serving-pointer"
# The pre-restart recheck (#2667) waits one bridge reporting interval when a
# gated health file exists. Sections that leave a fixture health file in place
# would otherwise spend 11 s per changed tick; the #2667 section opts back in.
export CCC_SELF_UPDATE_PRE_RESTART_SETTLE_SECONDS=0
# The post-restart stability window (#2742) watches every restarted unit for
# 15 s by default; the #2742 section opts back in with a short window.
export CCC_SELF_UPDATE_RESTART_STABLE_SECONDS=0
# And for the A2A worker gate (#2138): never read the node's real unit cgroups,
# or a fixture run on a worker node mid-task would defer.
export CCC_SELF_UPDATE_CGROUP_ROOT="$TMP/no-such-cgroup"
# And for the serving-generation check after an external restart (#2142).
export CCC_SELF_UPDATE_SERVING_HEALTH_FILE="$TMP/no-such-serving-health.json"
# And for the installed A2A handler refresh (#2357): never inspect or rewrite
# the node's real /usr/local/sbin copies. The #2357 section also overrides HOME.
export CCC_A2A_HANDLER_SYSTEM_DEST="$TMP/no-such-sbin"
# And for the operator-owned Termux prepare budget file (#2487): never read the
# node's real ~/.config/ccc-node/termux-prepare.env.
export CCC_TERMUX_PREPARE_ENV_FILE="$TMP/no-such-termux-prepare.env"

# Fixture: origin repo with a stub setup.sh, plus a node-side clone.
ORIGIN="$TMP/origin.git"
REPO="$TMP/node/ccc-node"
git init -q --bare "$ORIGIN"
git init -q -b main "$TMP/seed"
cat > "$TMP/seed/setup.sh" <<'SH'
#!/usr/bin/env bash
echo "setup ran at $(git rev-parse --short HEAD)" >> "${SETUP_MARKER:?}"
SH
printf '%s\n' 'bridge/.env' > "$TMP/seed/.gitignore"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm one
git -C "$TMP/seed" remote add origin "$ORIGIN" && git -C "$TMP/seed" push -q origin main
git -C "$ORIGIN" symbolic-ref HEAD refs/heads/main
mkdir -p "$(dirname "$REPO")"
git clone -q "$ORIGIN" "$REPO"

# Fake systemctl records calls; fails units containing "bad". `show` answers
# the #2570 failure-reason lookups: the user manager's MainPID (from a fixture
# file) and a Result/ExecMainStatus fallback (per-unit fixture or a default).
FAKEBIN="$TMP/bin"; mkdir -p "$FAKEBIN"
cat > "$FAKEBIN/fakesystemctl" <<SH
#!/usr/bin/env bash
echo "\$*" >> "$TMP/systemctl.calls"
# #3185: with $TMP/gate3185.bad present, restarting the hande unit fails while
# the checkout's bridge/venv points at a target matching one of its glob lines.
if [ "\$*" = "restart ccc-hande-bridge.service" ] && [ -f "$TMP/gate3185.bad" ]; then
  t="\$(readlink "$REPO/bridge/venv" 2>/dev/null)"
  while IFS= read -r g; do
    [ -n "\$g" ] || continue
    # shellcheck disable=SC2254  # the line is a glob on purpose
    case "\$t" in \$g) exit 1 ;; esac
  done < "$TMP/gate3185.bad"
fi
case "\$*" in
  "show -p MainPID --value user@"*)
    [ -f "$TMP/fake-user-manager.pid" ] && cat "$TMP/fake-user-manager.pid"
    exit 0
    ;;
  *"show -p Result,ExecMainStatus,LoadState "*)
    unit="\${*: -1}"
    if [ -f "$TMP/fake-show/\$unit" ]; then cat "$TMP/fake-show/\$unit"
    else printf '%s\n' Result=exit-code ExecMainStatus=3 LoadState=loaded; fi
    exit 0
    ;;
  *"show -p NRestarts,ActiveEnterTimestampMonotonic "*)
    # #2742 stability marks: the n-th call for a unit prints line n of
    # $TMP/fake-marks/<unit> (the last line repeats), one KEY=VALUE per word.
    # No fixture -> no output, like a unit that has no such properties.
    unit="\${*: -1}"
    if [ -f "$TMP/fake-marks/\$unit" ]; then
      n="\$(cat "$TMP/fake-marks/\$unit.calls" 2>/dev/null || echo 0)"; n=\$((n + 1))
      echo "\$n" > "$TMP/fake-marks/\$unit.calls"
      total="\$(wc -l < "$TMP/fake-marks/\$unit")"; [ "\$n" -gt "\$total" ] && n="\$total"
      sed -n "\${n}p" "$TMP/fake-marks/\$unit" | tr ' ' '\n'
    fi
    exit 0
    ;;
  *"is-active --quiet wobbly"*)
    # #2742: active for the first check only, then gone.
    if [ -e "$TMP/wobbly.seen" ]; then exit 3; fi
    : > "$TMP/wobbly.seen"
    ;;
  *flaky*)
    if [ ! -e "$TMP/flaky.failed" ]; then
      : > "$TMP/flaky.failed"
      exit 1
    fi
    ;;
  *bad*) exit 1 ;;
esac
exit 0
SH
chmod +x "$FAKEBIN/fakesystemctl"

# Fake journalctl (#2570) models journald's AND-of-fields matching: it prints
# $TMP/journal/<_PID>/<UNIT or USER_UNIT> only, so a fixture line filed under
# any other PID (the service's own output) can never be returned.
cat > "$FAKEBIN/fakejournalctl" <<'SH'
#!/usr/bin/env bash
echo "$*" >> "${FAKE_JOURNAL_DIR:?}/../journalctl.calls"
pid=""; unit=""
for a in "$@"; do
  case "$a" in
    _PID=*) pid="${a#_PID=}" ;;
    UNIT=*) unit="${a#UNIT=}" ;;
    USER_UNIT=*) unit="${a#USER_UNIT=}" ;;
  esac
done
[ -n "$pid" ] && [ -n "$unit" ] && [ -f "$FAKE_JOURNAL_DIR/$pid/$unit" ] && cat "$FAKE_JOURNAL_DIR/$pid/$unit"
exit 0
SH
chmod +x "$FAKEBIN/fakejournalctl"
export FAKE_JOURNAL_DIR="$TMP/journal"
mkdir -p "$FAKE_JOURNAL_DIR"

export FAKE_CRON="$TMP/crontab.txt"
: > "$FAKE_CRON"
cat > "$FAKEBIN/crontab" <<'STUB'
#!/usr/bin/env bash
f="${FAKE_CRON:?}"
case "${1:-}" in
  -l) [ -s "$f" ] && cat "$f" || exit 1 ;;
  -)  cat > "$f" ;;
  *)  [ -n "${1:-}" ] && [ -f "$1" ] && cat "$1" > "$f" ;;
esac
STUB
chmod +x "$FAKEBIN/crontab"

CLAUDE="$TMP/claude"
STATE="$CLAUDE/state"
HERMES="$TMP/hermes"
mkdir -p "$STATE" "$CLAUDE" "$HERMES" "$TMP/codex"
export SETUP_MARKER="$TMP/setup.marker"

run_selfup() {
  CCC_CLAUDE_DIR="$CLAUDE" CCC_STATE_DIR="$STATE" CCC_PUSH_SPOOL="$TMP/spool" \
  CCC_HERMES_DIR="$HERMES" CODEX_HOME="${CODEX_HOME:-$TMP/codex}" \
  CCC_SELF_UPDATE_BRIDGE_PROJECT_ROOT="$TMP/project" \
  CCC_SELF_UPDATE_REPO="${REPO_OVERRIDE:-$REPO}" CCC_SELF_UPDATE_SYSTEMCTL="$FAKEBIN/fakesystemctl" \
  CCC_SELF_UPDATE_JOURNALCTL="$FAKEBIN/fakejournalctl" \
  CCC_SELF_UPDATE_CRONTAB_CMD="$FAKEBIN/crontab" CCC_CRONTAB_CMD="$FAKEBIN/crontab" \
  FAKE_CRON="$FAKE_CRON" PATH="$FAKEBIN:$PATH" \
  CCC_SELF_UPDATE_RESTART_WAIT_SECONDS=3 \
  CCC_NODE="${TEST_CCC_NODE-testnode}" bash "$SELFUP" "$@"
}

# --- 1) up-to-date: no setup, no restarts -------------------------------------
out="$(run_selfup run)"; rc=$?
ok "up-to-date exits 0" '[ "$rc" = 0 ] && grep -q "already up to date" <<<"$out"'
ok "up-to-date does not run setup" '[ ! -f "$SETUP_MARKER" ]'

# Reject bad restart budgets even with a held lock, before fetch/setup/actions.
# A pending upstream commit proves invalid input cannot advance the checkout.
echo budget > "$TMP/seed/budget.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm budget && git -C "$TMP/seed" push -q origin main
# shellcheck disable=SC2034  # budget_head is read via eval inside ok()
budget_head="$(git -C "$REPO" rev-parse HEAD)"
mkdir "$STATE/self-update.lock"
for bad_budget in '' 0 -1 01 1.5 1s 901 1800 99999999999999999999 '1+2'; do
  out="$(CCC_SELF_UPDATE_RESTART_COMMAND_TIMEOUT_SECONDS="$bad_budget" run_selfup run --force 2>&1)"; rc=$?
  ok "invalid restart command budget [$bad_budget] exits 2 before lock" '[ "$rc" = 2 ] && grep -q "CCC_SELF_UPDATE_RESTART_COMMAND_TIMEOUT_SECONDS.*1..900" <<<"$out"'
done
ok "invalid restart budgets preserve checkout, setup and lock" '[ "$(git -C "$REPO" rev-parse HEAD)" = "$budget_head" ] && [ ! -f "$SETUP_MARKER" ] && [ -d "$STATE/self-update.lock" ]'
out="$(CCC_SELF_UPDATE_RESTART_COMMAND_TIMEOUT_SECONDS=0 run_selfup status 2>&1)"; rc=$?
ok "status remains available for invalid restart budget" '[ "$rc" = 0 ] && grep -q "external restart command timeout: 0s" <<<"$out"'
rmdir "$STATE/self-update.lock"

# --- 2) new commit on origin: pull + setup + allowlisted restarts -------------
echo change > "$TMP/seed/file.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm two && git -C "$TMP/seed" push -q origin main
printf '%s\n' 'hermes-broker' '# comment line' 'a2a-worker' > "$CLAUDE/self-update.services"
out="$(run_selfup run)"; rc=$?
ok "update exits 0" '[ "$rc" = 0 ] && grep -q "services restarted: 2" <<<"$out"'
ok "repo fast-forwarded" '[ "$(git -C "$REPO" rev-parse HEAD)" = "$(git -C "$TMP/seed" rev-parse HEAD)" ]'
ok "setup.sh ran" '[ -f "$SETUP_MARKER" ]'
ok "only allowlisted services restarted" 'grep -q "restart hermes-broker" "$TMP/systemctl.calls" && grep -q "restart a2a-worker" "$TMP/systemctl.calls" && [ "$(grep -c "^restart " "$TMP/systemctl.calls")" = 2 ]'
ok "system services retain the default system scope in the audit" \
  'grep '"'"'"name":"hermes-broker","ok":true,"scope":"system"'"'"' "$STATE/self-update.log" >/dev/null'
ok "audit record written" 'grep -q "\"result\":\"ok\"" "$STATE/self-update.log"'
ok "owner notification queued" 'ls "$TMP/spool"/*SelfUpdate*.json >/dev/null 2>&1 && jq -r .text "$TMP/spool"/*SelfUpdate*.json | qgrep "self-update 완료"'
ok "successful update removes private recovery snapshot" \
  '! compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'

# --- #910: code changed but NO services allowlist -> degraded (silent drift) --
echo drift > "$TMP/seed/file.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm three && git -C "$TMP/seed" push -q origin main
rm -f "$CLAUDE/self-update.services"   # allowlist missing -> nothing restarted
out="$(run_selfup run 2>&1)"; rc=$?
ok "no-services-file on change exits 11 (degraded)" '[ "$rc" = 11 ]'
ok "no-services-file reported as degraded, not ok" 'grep -q "\"result\":\"degraded-no-services\"" "$STATE/self-update.log"'
ok "degraded run still fast-forwards the repo" '[ "$(git -C "$REPO" rev-parse HEAD)" = "$(git -C "$TMP/seed" rev-parse HEAD)" ]'
ok "degraded notification warns of stale runtime" 'grep -rh "재시작된 서비스 없음" "$TMP/spool" >/dev/null 2>&1'
# restore the allowlist so later sections restart normally
printf '%s\n' 'hermes-broker' 'a2a-worker' > "$CLAUDE/self-update.services"

# --- #971: external restart-cmd runs INSIDE the audit/notify boundary ---------
# (1) changed + no allowlist + restart-cmd succeeds -> ok, not degraded.
echo drift2 > "$TMP/seed/file2.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm four && git -C "$TMP/seed" push -q origin main
rm -f "$CLAUDE/self-update.services"
printf 'touch %s\n' "$TMP/external-restarted.marker" > "$CLAUDE/self-update.restart-cmd"
out="$(run_selfup run 2>&1)"; rc=$?
ok "external restart-cmd on change exits 0 (not degraded 11)" '[ "$rc" = 0 ]'
ok "external restart-cmd actually ran" '[ -f "$TMP/external-restarted.marker" ]'
ok "external restart audited as ok with external scope" \
  'grep -q "\"result\":\"ok\"" "$STATE/self-update.log" && grep -q "\"name\":\"external-restart\",\"ok\":true" "$STATE/self-update.log"'
ok "successful restart audit has no failure_kind" 'grep "^{" "$STATE/self-update.log" | tail -1 | jq -e ".result == \"ok\" and (has(\"failure_kind\") | not)" >/dev/null'

# (2) changed + no allowlist + restart-cmd FAILS -> rc 7 + failure notified,
#     never silently discarded (the daegyo cron `exit 0` bug).
echo drift3 > "$TMP/seed/file3.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm five && git -C "$TMP/seed" push -q origin main
printf '%s\n' 'exit 1' > "$CLAUDE/self-update.restart-cmd"
out="$(run_selfup run 2>&1)"; rc=$?
ok "failing external restart-cmd exits 7" '[ "$rc" = 7 ]'
ok "failing external restart audited as restart-failures" \
  'grep -q "\"result\":\"restart-failures\"" "$STATE/self-update.log" && grep -q "\"name\":\"external-restart\",\"ok\":false" "$STATE/self-update.log"'
ok "failing external restart notifies immediately" 'grep -rh "외부 재시작 명령이 실패" "$TMP/spool" >/dev/null 2>&1'
ok "external restart failure retains recovery snapshot" 'compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'
ok "outcome-less restart failure is classified command-failed (#1868)" \
  'grep "^{" "$STATE/self-update.log" | tail -1 | jq -e ".result == \"restart-failures\" and .failure_kind == \"command-failed\" and .restart_outcome.restart_exit == 1" >/dev/null'
rm -rf "$STATE"/self-update-install-rollback.*

# (2d) #2626: the restart command hands a busy frontend to a detached follower
#      (exit 0 + a `pending` line in the hand-off ledger) and health stays old
#      → deferred activation (14), not a failed restart (7).
echo drift3d > "$TMP/seed/file3d.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm five-d && git -C "$TMP/seed" push -q origin main
cat > "$CLAUDE/self-update.restart-cmd" <<'CMD'
printf '%s pending hande want=main-deadbeef max_wait=3600\n' "$(date +%s)" >> "$CCC_SELF_UPDATE_RESTART_DEFERRED_FILE"; exit 0
CMD
printf '%s\n' 'exit 1' > "$CLAUDE/self-update.health-cmd"
: > "$STATE/self-update.log"; rm -f "$TMP/spool"/*.json
out="$(CCC_SELF_UPDATE_RESTART_WAIT_SECONDS=2 run_selfup run 2>&1)"; rc=$?
ok "follower hand-off exits 14 (deferred), not 7" '[ "$rc" = 14 ] && grep -q "restart deferred to a follower for hande (want=main-deadbeef max_wait=3600)" <<<"$out"'
ok "deferred hand-off keeps a pending record with outcome external-restart-deferred" \
  'jq -e ".outcome == \"external-restart-deferred\" and .target_sha == \"$(git -C "$TMP/seed" rev-parse HEAD)\"" "$STATE/self-update.pending-activation.json" >/dev/null'
ok "deferred hand-off is audited as activation-deferred, never as restart-failures" \
  'grep "^{" "$STATE/self-update.log" | tail -1 | jq -e ".result == \"activation-deferred\" and .deferred_frontends == \"hande (want=main-deadbeef max_wait=3600)\"" >/dev/null && ! grep -q "\"result\":\"restart-failures\"" "$STATE/self-update.log"'
ok "deferred hand-off tells the owner it is a deferral, not a failure" 'cat "$TMP/spool"/*.json 2>/dev/null | jq -r .text | qgrep "분리 follower가 유휴해지면 재시작"'
ok "deferred hand-off retains the recovery snapshot" 'compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'
ok "the ledger is cleared at the start of each run (only one pending line present)" '[ "$(grep -c "pending hande" "$STATE/self-update.restart-deferred")" = 1 ]'
# #2742: the hold notice must not swallow a later failure for the same target.
# The marker records what the owner was told; a hold suppresses only another hold.
# shellcheck disable=SC2034  # hold_target is read via eval inside ok()
hold_target="$(git -C "$TMP/seed" rev-parse HEAD)"
spool_count() { compgen -G "$TMP/spool/*SelfUpdate*.json" | wc -l; }
ok "hold notice marks the target as told-about-a-hold (#2742)" \
  '[ "$(sed -n 1p "$STATE/self-update.activation-notified")" = "$hold_target" ] && [ "$(sed -n 2p "$STATE/self-update.activation-notified")" = hold ] && jq -r .dedup "$TMP/spool"/*SelfUpdate*.json | qgrep "SelfUpdate:deferred-"'
rm -f "$CLAUDE/self-update.health-cmd" "$TMP/spool"/*.json; : > "$STATE/self-update.log"
out="$(run_selfup run 2>&1)"; rc=$?
ok "tick while the follower is still inside its wait stays quiet (#2742)" \
  '[ "$rc" = 14 ] && [ "$(spool_count)" = 0 ] && grep -q "notify=suppressed reason=already-notified target=$hold_target kind=hold" "$STATE/self-update.log"'
# The follower's own wait (max_wait=3600) is over and it never reported done.
printf '%s pending hande want=main-deadbeef max_wait=3600\n' "$(( $(date +%s) - 7200 ))" > "$STATE/self-update.restart-deferred"
: > "$STATE/self-update.log"
out="$(run_selfup run 2>&1)"; rc=$?
ok "an overdue follower turns the hold into a notified failure (#2742)" \
  '[ "$rc" = 14 ] && [ "$(spool_count)" = 1 ] && jq -r .text "$TMP/spool"/*SelfUpdate*.json | qgrep "활성화(재시작) 완료 증거가 없습니다" && [ "$(sed -n 2p "$STATE/self-update.activation-notified")" = failure ]'
: > "$STATE/self-update.log"
out="$(run_selfup run 2>&1)"; rc=$?
ok "the failure is notified once, later ticks stay quiet (#2148 kept)" \
  '[ "$rc" = 14 ] && [ "$(spool_count)" = 1 ] && grep -q "notify=suppressed reason=already-notified target=$hold_target kind=failure" "$STATE/self-update.log"'
# A follower that reported done while the old generation still serves: failure too.
printf '%s\nhold\n' "$hold_target" > "$STATE/self-update.activation-notified"
printf '%s pending hande want=main-deadbeef max_wait=3600\n%s done hande rc=3\n' "$(date +%s)" "$(date +%s)" > "$STATE/self-update.restart-deferred"
rm -f "$TMP/spool"/*.json
out="$(run_selfup run 2>&1)"; rc=$?
ok "a finished follower with no verified activation is notified as a failure (#2742)" \
  '[ "$rc" = 14 ] && [ "$(spool_count)" = 1 ]'
# A marker written before the kind existed (one line) keeps suppressing.
printf '%s\n' "$hold_target" > "$STATE/self-update.activation-notified"
rm -f "$TMP/spool"/*.json
out="$(run_selfup run 2>&1)"; rc=$?
ok "a one-line marker from before #2742 still counts as a notified failure" \
  '[ "$rc" = 14 ] && [ "$(spool_count)" = 0 ]'
printf '%s\n' 'exit 1' > "$CLAUDE/self-update.health-cmd"
# a follower that already reported `done` is no longer a deferral: same hand-off, health still old → genuine failure
echo drift3e > "$TMP/seed/file3e.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm five-e && git -C "$TMP/seed" push -q origin main
cat > "$CLAUDE/self-update.restart-cmd" <<'CMD'
printf '%s pending hande want=main-deadbeef max_wait=3600\n%s done hande rc=3\n' "$(date +%s)" "$(date +%s)" >> "$CCC_SELF_UPDATE_RESTART_DEFERRED_FILE"; exit 0
CMD
rm -f "$STATE/self-update.pending-activation.json" "$STATE/self-update.activation-notified"; : > "$STATE/self-update.log"
out="$(CCC_SELF_UPDATE_RESTART_WAIT_SECONDS=2 run_selfup run 2>&1)"; rc=$?
ok "a follower that already finished unhealthy is a real restart failure (7)" '[ "$rc" = 7 ] && grep "^{" "$STATE/self-update.log" | tail -1 | jq -e ".result == \"restart-failures\" and .failure_kind == \"health-timeout\"" >/dev/null'
rm -f "$CLAUDE/self-update.health-cmd" "$STATE/self-update.pending-activation.json" "$STATE/self-update.activation-notified"
rm -rf "$STATE"/self-update-install-rollback.*

# (2a) #2142: a restart that comes back serving another generation is not an
#      activation. The fake restart command plays a bridge that freezes its
#      startup source head (CCC_TEST_SERVING_HEAD) into health.json.
SERVING_HEALTH="$TMP/serving-health.json"
export CCC_SELF_UPDATE_SERVING_HEALTH_FILE="$SERVING_HEALTH"
# shellcheck disable=SC2034  # PENDING_JSON is read via eval inside ok()
PENDING_JSON="$STATE/self-update.pending-activation.json"
# The health names this test shell as its (live) bridge pid.
cat > "$CLAUDE/self-update.restart-cmd" <<CMD
python3 -c 'import json,sys,datetime as d; json.dump({"process":{"pid":int(sys.argv[3]),"started_at":d.datetime.now(d.timezone.utc).isoformat()},"runtime_generation":{"source_git":{"head":sys.argv[1]}}}, open(sys.argv[2],"w"))' "\$CCC_TEST_SERVING_HEAD" "$SERVING_HEALTH" "$$"
CMD
bump2142() { echo "$1" > "$TMP/seed/$1.txt"; git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm "$1" && git -C "$TMP/seed" push -q origin main; }
bump2142 serving-mismatch
: > "$STATE/self-update.log"; rm -f "$TMP/spool"/*.json
out="$(CCC_TEST_SERVING_HEAD=dbf34652dbf34652dbf34652dbf34652dbf34652 run_selfup run 2>&1)"; rc=$?
ok "restart serving an older generation exits 14, not ok" '[ "$rc" = 14 ] && grep -q "bridge serves dbf3465" <<<"$out"'
ok "serving mismatch keeps a pending record, not activated" \
  'jq -e ".outcome == \"external-restart-serving-mismatch\" and .target_sha == \"$(git -C "$TMP/seed" rev-parse HEAD)\"" "$PENDING_JSON" >/dev/null'
ok "serving mismatch logged and audited as activation-incomplete" \
  'grep -q "reason=serving-mismatch target=$(git -C "$TMP/seed" rev-parse HEAD) serving=dbf34652" "$STATE/self-update.log" && grep "^{" "$STATE/self-update.log" | tail -1 | jq -e ".result == \"activation-incomplete\"" >/dev/null'
ok "serving mismatch notifies the owner" 'cat "$TMP/spool"/*.json 2>/dev/null | jq -r .text | qgrep "이전 세대(dbf3465)를 서빙"'
ok "serving mismatch retains the recovery snapshot" 'compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'
out="$(run_selfup run 2>&1)"; rc=$?
ok "next unchanged tick still refuses to report up-to-date" '[ "$rc" = 14 ] && ! grep -q "already up to date" <<<"$out" && grep -q "reason=serving-mismatch" "$STATE/self-update.log"'
# #2148: the owner heard about this target on the changed tick; the unchanged
# ticks that follow keep the exit code and the log line but do not page again.
ok "unchanged tick does not re-notify the same unresolved target (#2148)" \
  '[ "$(jq -r .dedup "$TMP/spool"/*SelfUpdate*.json 2>/dev/null | grep -c "SelfUpdate:pending-")" = 1 ] && grep -q "pending-activation notify=suppressed reason=already-notified target=$(git -C "$TMP/seed" rev-parse HEAD)" "$STATE/self-update.log"'
ok "once-per-target marker names the notified target" '[ "$(head -n1 "$STATE/self-update.activation-notified")" = "$(git -C "$TMP/seed" rev-parse HEAD)" ]'
# A dead writer's identity proves nothing: back to identity-unknown.
python3 - "$SERVING_HEALTH" <<'PY2142'
import json, sys
p = sys.argv[1]; d = json.load(open(p)); d["process"]["pid"] = 2 ** 22 + 7; json.dump(d, open(p, "w"))
PY2142
: > "$STATE/self-update.log"
out="$(run_selfup run 2>&1)"; rc=$?
ok "dead serving pid is identity-unknown, still incomplete" '[ "$rc" = 14 ] && grep -q "reason=identity-unknown" "$STATE/self-update.log"'
# The operator switches the bridge to the target generation by hand: the next
# unchanged tick reconciles from the live bridge's startup head (#2142).
CCC_TEST_SERVING_HEAD="$(git -C "$TMP/seed" rev-parse HEAD)" bash "$CLAUDE/self-update.restart-cmd"
: > "$STATE/self-update.log"
out="$(run_selfup run 2>&1)"; rc=$?
ok "operator-switched generation reconciles on the next tick" \
  '[ "$rc" = 0 ] && grep -q "pending-activation result=reconciled" "$STATE/self-update.log" && jq -e ".outcome == \"activated\"" "$PENDING_JSON" >/dev/null'
ok "reconciliation clears the once-per-target notice marker (#2148)" '[ ! -e "$STATE/self-update.activation-notified" ]'
rm -rf "$STATE"/self-update-install-rollback.*
bump2142 serving-match
: > "$STATE/self-update.log"
out="$(CCC_TEST_SERVING_HEAD="$(git -C "$TMP/seed" rev-parse HEAD)" run_selfup run 2>&1)"; rc=$?
ok "restart serving the installed target is activated" \
  '[ "$rc" = 0 ] && grep -q "serving=$(git -C "$TMP/seed" rev-parse HEAD) matches target" "$STATE/self-update.log" && jq -e ".outcome == \"activated\"" "$PENDING_JSON" >/dev/null'
# Health from a process that predates the restart proves nothing either way.
printf 'true\n' > "$CLAUDE/self-update.restart-cmd"
printf '{"process":{"started_at":"2026-01-01T00:00:00Z"},"runtime_generation":{"source_git":{"head":"%s"}}}' dbf34652dbf34652dbf34652dbf34652dbf34652 > "$SERVING_HEALTH"
bump2142 serving-stale
: > "$STATE/self-update.log"
out="$(run_selfup run 2>&1)"; rc=$?
ok "pre-restart health keeps the restart+health rule" \
  '[ "$rc" = 0 ] && grep -q "serving-generation unknown" "$STATE/self-update.log" && jq -e ".outcome == \"activated\"" "$PENDING_JSON" >/dev/null'
rm -f "$SERVING_HEALTH"
export CCC_SELF_UPDATE_SERVING_HEALTH_FILE="$TMP/no-such-serving-health.json"

# (2b) #1868: timeout vs start-error failures are distinguishable, and the
#      "Candidate and recovery failed" outcome says whether a bridge serves.
selfup_bump() { echo "$1" > "$TMP/seed/$1.txt"; git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm "$1" && git -C "$TMP/seed" push -q origin main; }
last_audit() { grep "^{" "$STATE/self-update.log" | tail -1; }
: > "$TMP/spool.before"; find "$TMP/spool" -type f 2>/dev/null | sort > "$TMP/spool.before"
new_notification() { find "$TMP/spool" -type f 2>/dev/null | sort | comm -13 "$TMP/spool.before" - | xargs -r cat | jq -r .text; find "$TMP/spool" -type f 2>/dev/null | sort > "$TMP/spool.before"; }
cat > "$CLAUDE/self-update.restart-cmd" <<'CMD'
printf '%s\n' "$CCC_BRIDGE_RESTART_DEADLINE_EPOCH" > "$CCC_TEST_DEADLINE_OUT"; echo 'ccc-restart-outcome: {"schema":"ccc.restart-outcome.v1","candidate":"start-error","candidate_exit":2,"recovery":"not-configured","serving":"available"}'; echo 'ccc-restart-outcome: {"schema":"ccc.restart-outcome.v1","candidate":"timeout","candidate_exit":4,"candidate_window":90,"recovery":"timeout","recovery_exit":4,"recovery_window":180,"serving":"dead","serving_pid":null,"previous_pid":4321,"previous_alive":false}'; exit 8
CMD
export CCC_TEST_DEADLINE_OUT="$TMP/deadline.out"
selfup_bump double-timeout
# shellcheck disable=SC2034  # before_epoch is read via eval inside ok()
before_epoch="$(date -u +%s)"
out="$(CCC_SELF_UPDATE_RESTART_COMMAND_TIMEOUT_SECONDS=240 run_selfup run 2>&1)"; rc=$?
ok "double-timeout restart still exits 7 with result unchanged" '[ "$rc" = 7 ] && last_audit | jq -e ".result == \"restart-failures\"" >/dev/null'
ok "double-timeout failure_kind is timeout" \
  'last_audit | jq -e ".failure_kind == \"timeout\" and .restart_outcome.restart_exit == 8 and .restart_outcome.recovery == \"timeout\" and .restart_outcome.recovery_window == 180 and .restart_outcome.serving == \"dead\" and .restart_outcome.serving_pid == null and .restart_outcome.previous_pid == 4321 and .restart_outcome.previous_alive == false" >/dev/null'
ok "double-timeout logs the classification" 'grep -q "external-restart failure failure_kind=timeout recovery=timeout serving=dead" "$STATE/self-update.log"'
# shellcheck disable=SC2034  # notice is read via eval inside ok()
notice="$(new_notification)"
ok "double-timeout notification says the service is down" \
  'grep -q "후보가 available 대기 시간 초과 90s" <<<"$notice" && grep -q "복구본도 available 대기 시간 초과 180s" <<<"$notice" && grep -q "살아 있는 브리지 프로세스 없음" <<<"$notice"'
# shellcheck disable=SC2034  # deadline is read via eval inside ok()
deadline="$(cat "$TMP/deadline.out" 2>/dev/null)"
ok "restart command receives the outer deadline epoch" \
  '[ -n "$deadline" ] && [ "$deadline" -ge "$((before_epoch + 240))" ] && [ "$deadline" -le "$(( $(date -u +%s) + 240 ))" ]'
rm -rf "$STATE"/self-update-install-rollback.*

cat > "$CLAUDE/self-update.restart-cmd" <<'CMD'
echo 'ccc-restart-outcome: {"schema":"ccc.restart-outcome.v1","candidate":"start-error","candidate_exit":2,"candidate_window":90,"recovery":"start-error","recovery_exit":2,"recovery_window":90,"serving":"available","serving_pid":4242,"previous_pid":4321,"previous_alive":false}'; exit 8
CMD
selfup_bump start-error
out="$(run_selfup run 2>&1)"; rc=$?
ok "start-error failure_kind differs from timeout" \
  '[ "$rc" = 7 ] && last_audit | jq -e ".result == \"restart-failures\" and .failure_kind == \"start-error\" and .restart_outcome.serving == \"available\" and .restart_outcome.serving_pid == 4242" >/dev/null'
# shellcheck disable=SC2034  # notice is read via eval inside ok()
notice="$(new_notification)"
ok "start-error notification names the serving bridge" 'grep -q "후보 기동 오류" <<<"$notice" && grep -q "현재 브리지 PID 4242 서빙 중" <<<"$notice"'
rm -rf "$STATE"/self-update-install-rollback.*

# Outcome values are re-validated, never copied verbatim into audit/notify.
cat > "$CLAUDE/self-update.restart-cmd" <<'CMD'
echo 'ccc-restart-outcome: {"schema":"ccc.restart-outcome.v1","candidate":"$(touch pwned) x","candidate_exit":"4","serving":"available; rm","serving_pid":"12a","previous_alive":"yes"}'; exit 8
CMD
selfup_bump hostile-outcome
out="$(run_selfup run 2>&1)"; rc=$?
ok "hostile outcome values are dropped" \
  '[ "$rc" = 7 ] && last_audit | jq -e ".failure_kind == \"command-failed\" and .restart_outcome.candidate == null and .restart_outcome.candidate_exit == null and .restart_outcome.serving == null and .restart_outcome.serving_pid == null and .restart_outcome.previous_alive == null" >/dev/null'
ok "hostile outcome text never reaches the notification" '! new_notification | qgrep "pwned"'
rm -rf "$STATE"/self-update-install-rollback.*
unset CCC_TEST_DEADLINE_OUT

# (3) up-to-date but runtime DOWN + health/restart-cmd -> recovery restart.
printf '[ -f %s ]\n' "$TMP/runtime-healthy" > "$CLAUDE/self-update.health-cmd"
printf 'touch %s\n' "$TMP/runtime-healthy" > "$CLAUDE/self-update.restart-cmd"
out="$(run_selfup run 2>&1)"; rc=$?
ok "up-to-date with down runtime recovers (rc 0)" '[ "$rc" = 0 ]'
ok "recovery restart ran and runtime is healthy" '[ -f "$TMP/runtime-healthy" ]'
ok "recovery audited as runtime-recovered" 'grep -q "\"result\":\"runtime-recovered\"" "$STATE/self-update.log"'
ok "recovery notified" 'grep -rh "런타임 다운 감지" "$TMP/spool" >/dev/null 2>&1'

# (4) up-to-date and runtime healthy -> no recovery attempt at all.
printf 'touch %s\n' "$TMP/restart-should-not-run" > "$CLAUDE/self-update.restart-cmd"
out="$(run_selfup run 2>&1)"; rc=$?
ok "healthy up-to-date tick exits 0 without recovery" '[ "$rc" = 0 ] && [ ! -e "$TMP/restart-should-not-run" ]'
ok "healthy tick does not audit a second recovery" '[ "$(grep -c "runtime-recovered" "$STATE/self-update.log")" = 1 ]'

# (5) up-to-date, runtime down, recovery FAILS -> rc 7 + notified.
rm -f "$TMP/runtime-healthy"
printf '[ -f %s ]\n' "$TMP/never-healthy" > "$CLAUDE/self-update.health-cmd"
printf '%s\n' 'exit 1' > "$CLAUDE/self-update.restart-cmd"
out="$(run_selfup run 2>&1)"; rc=$?
ok "failed recovery exits 7" '[ "$rc" = 7 ]'
ok "failed recovery audited as runtime-down" 'grep -q "\"result\":\"runtime-down\"" "$STATE/self-update.log"'
ok "failed recovery notifies" 'grep -rh "복구 재시작도 실패" "$TMP/spool" >/dev/null 2>&1'
ok "failed recovery audit carries failure_kind (#1868)" 'grep "^{" "$STATE/self-update.log" | tail -1 | jq -e ".result == \"runtime-down\" and .failure_kind == \"command-failed\"" >/dev/null'
ok "no serving pointer: a failed recovery leaves no same-generation record (#2935 C)" '[ ! -e "$STATE/self-update.recovery-failed" ]'

# (5c) #2935 C — same-generation recovery suppression on a pointer node.
mkdir -p "$TMP/cn/preparations/gen-a" "$TMP/cn/preparations/gen-b"
ln -sfn preparations/gen-a "$TMP/cn/bridge-current"
export CCC_SELF_UPDATE_SERVING_POINTER="$TMP/cn/bridge-current"
printf 'touch %s; exit 3\n' "$TMP/c-restart-ran" > "$CLAUDE/self-update.restart-cmd"
rm -f "$TMP/c-restart-ran"
out="$(run_selfup run 2>&1)"; rc=$?
ok "C: first failed recovery still restarts once (rc 7)" '[ "$rc" = 7 ] && [ -f "$TMP/c-restart-ran" ]'
ok "C: the failed generation is recorded with sha and pointer" 'grep -qx "sha=[0-9a-f]\{40\} pointer=preparations/gen-a" "$STATE/self-update.recovery-failed"'
new_notification > /dev/null
rm -f "$TMP/c-restart-ran"
out="$(run_selfup run 2>&1)"; rc=$?
ok "C: same sha + same pointer does not relaunch (rc 7, no restart)" '[ "$rc" = 7 ] && [ ! -e "$TMP/c-restart-ran" ]'
ok "C: suppression is logged" 'grep -q "recovery restart suppressed reason=same-generation-failed" "$STATE/self-update.log"'
ok "C: suppression is audited as runtime-down with the skip reason" 'last_audit | jq -e ".result == \"runtime-down\" and (.services | map(select(.skipped == \"same-generation-failed\")) | length) == 1" >/dev/null'
ok "C: suppression notifies the operator" 'new_notification | qgrep "같은 판(gen-a)의 복구 재시작이 이전 틱에 이미 실패"'
ln -sfn preparations/gen-b "$TMP/cn/bridge-current"
out="$(run_selfup run 2>&1)"; rc=$?
ok "C: a different pointer target is retried once" '[ "$rc" = 7 ] && [ -f "$TMP/c-restart-ran" ] && grep -q "pointer=preparations/gen-b" "$STATE/self-update.recovery-failed"'
printf '%s\n' 'exit 0' > "$CLAUDE/self-update.health-cmd"
out="$(run_selfup run 2>&1)"; rc=$?
ok "C: a healthy tick clears the record" '[ "$rc" = 0 ] && [ ! -e "$STATE/self-update.recovery-failed" ]'
printf '[ -f %s ]\n' "$TMP/never-healthy" > "$CLAUDE/self-update.health-cmd"
# B outcome wording: a successful pointer rollback is not reported as a failure.
cat > "$CLAUDE/self-update.restart-cmd" <<'CMD'
echo 'ccc-restart-outcome: {"schema":"ccc.restart-outcome.v1","candidate":"start-error","recovery":"pointer-rollback-ok","serving":"available"}'; exit 3
CMD
new_notification > /dev/null
out="$(run_selfup run 2>&1)"; rc=$?
ok "C: pointer-rollback-ok is worded as recovered, without a null PID" 'n="$(new_notification)"; [[ "$n" == *"직전 판으로 포인터를 되돌려 복구됨"* ]] && [[ "$n" != *"복구 실패(pointer-rollback-ok)"* ]] && [[ "$n" != *"PID null"* ]]'
rm -f "$STATE/self-update.recovery-failed" "$TMP/cn/bridge-current"
export CCC_SELF_UPDATE_SERVING_POINTER="$TMP/no-such-serving-pointer"
printf '%s\n' 'exit 1' > "$CLAUDE/self-update.restart-cmd"

# A failed restart cannot be hidden by a stale/overbroad successful probe.
# The Termux incident used pgrep, which matched a launcher instead of the bot.
printf '%s\n' 'exit 4' > "$CLAUDE/self-update.restart-cmd"
printf '%s\n' 'exit 0' > "$CLAUDE/self-update.health-cmd"
echo healthmask > "$TMP/seed/healthmask.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm healthmask && git -C "$TMP/seed" push -q origin main
out="$(run_selfup run 2>&1)"; rc=$?
ok "successful probe cannot mask failed external restart" '[ "$rc" = 7 ]'
ok "masked restart retains recovery snapshot" 'compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'
ok "masked restart audited as failure" 'grep "^{" "$STATE/self-update.log" | tail -1 | qgrep "restart-failures"'

rm -rf "$STATE"/self-update-install-rollback.*

# #1577: the real restart controller refuses a Termux dependency failure
# before the owned service marker is touched. The updater must still retain
# recovery artifacts and report failure even though its health command passes.
mkdir -p "$TMP/gated-venv/bin" "$TMP/gated-project"
write_exec_stub "$TMP/gated-venv/bin/python" <<'SH'
exit 6
SH
write_exec_stub "$TMP/gated-restart" <<'SH'
CCC_START_SH_LIB_ONLY=1 . "$GATE_START" --path "$GATE_PROJECT" >/dev/null
VENV_DIR="$GATE_VENV"
PREFIX=/data/data/com.termux/files/usr
restart_caller_bridge_ancestor() { :; }
bash() { case "$1" in */service-systemd.sh) return 1;; *) exit 99;; esac; }
merge_env_files() { :; }
check_env() { :; }
read_pid() { :; }
read_supervisor_pid() { :; }
find_project_bot_pids() { :; }
do_stop() { echo stopped > "$GATE_PROJECT/stopped"; return 1; }
do_restart
SH
export GATE_START="$ROOT/bridge/start.sh" GATE_PROJECT="$TMP/gated-project" GATE_VENV="$TMP/gated-venv"
printf 'bash "%s"\n' "$TMP/gated-restart" > "$CLAUDE/self-update.restart-cmd"
printf 'test ! -e "%s"\n' "$TMP/gated-project/stopped" > "$CLAUDE/self-update.health-cmd"
echo gated > "$TMP/seed/gated.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm gated && git -C "$TMP/seed" push -q origin main
out="$(run_selfup run 2>&1)"; rc=$?
ok "pre-stop Termux gate retains live service marker" '[ ! -e "$TMP/gated-project/stopped" ]'
ok "pre-stop refusal is still a failed update" '[ "$rc" = 7 ]'
ok "pre-stop refusal retains recovery snapshot" 'compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'
ok "pre-stop refusal logs preparation-required reason" 'grep -q "Termux runtime preparation required" "$STATE/self-update.log"'
ok "pre-stop refusal audited as external failure" 'grep "^{" "$STATE/self-update.log" | tail -1 | jq -e ".result == \"restart-failures\" and .services[0].ok == false" >/dev/null'
rm -rf "$STATE"/self-update-install-rollback.*
unset GATE_START GATE_PROJECT GATE_VENV

# #1523: forcing unchanged source must also reapply external runtime state.
printf 'touch %s\n' "$TMP/forced-runtime" > "$CLAUDE/self-update.restart-cmd"
printf 'test -f %s\n' "$TMP/forced-runtime" > "$CLAUDE/self-update.health-cmd"
out="$(run_selfup run --force 2>&1)"; rc=$?
ok "same-SHA force restarts the external runtime" '[ "$rc" = 0 ] && [ -f "$TMP/forced-runtime" ]'
ok "same-SHA force audits the actual external restart" 'grep "^{" "$STATE/self-update.log" | tail -1 | jq -e ".changed == false and .services[0].scope == \"external\" and .services[0].ok" >/dev/null'
printf '%s\n' 'exit 4' > "$CLAUDE/self-update.restart-cmd"
out="$(run_selfup run --force 2>&1)"; rc=$?
ok "same-SHA force preserves external restart failure" '[ "$rc" = 7 ]'

# External command and subsequent health budgets are independent. Record
# timeout argv and run the actual utility; cap only large fixture budgets so
# reverse-validating the old hard-coded180 cannot hang the suite for3minutes.
REAL_TIMEOUT="$(command -v timeout)"
export CCC_TEST_TIMEOUT_CALLS="$TMP/timeout.calls" CCC_TEST_REAL_TIMEOUT="$REAL_TIMEOUT"
write_exec_stub "$FAKEBIN/timeout" <<'STUB'
printf '%s\n' "$2" >> "$CCC_TEST_TIMEOUT_CALLS"
seconds="$2"
[ "$seconds" -le 5 ] || seconds=5
shift 2
exec "$CCC_TEST_REAL_TIMEOUT" --kill-after=1 "$seconds" "$@"
STUB
printf '%s\n' 'exit 0' > "$CLAUDE/self-update.restart-cmd"
printf '%s\n' 'exit 0' > "$CLAUDE/self-update.health-cmd"
: > "$CCC_TEST_TIMEOUT_CALLS"
# Non-Termux default stays 180 even when this suite itself runs on Termux.
out="$(TERMUX_VERSION='' PREFIX=/usr run_selfup run --force 2>&1)"; rc=$?
ok "default external restart deadline remains180; health stays separate" '[ "$rc" = 0 ] && [ "$(sed -n "1p" "$CCC_TEST_TIMEOUT_CALLS")" = 180 ] && [ "$(sed -n "2p" "$CCC_TEST_TIMEOUT_CALLS")" -le 3 ]'
# #1868 owner decision (option 3): Termux defaults to a 720s command budget so
# the bridge's 180s candidate + 360s recovery windows fit before the watchdog.
: > "$CCC_TEST_TIMEOUT_CALLS"
out="$(TERMUX_VERSION=0.118.0 run_selfup run --force 2>&1)"; rc=$?
ok "Termux (TERMUX_VERSION) default external restart budget is 720" '[ "$rc" = 0 ] && [ "$(sed -n "1p" "$CCC_TEST_TIMEOUT_CALLS")" = 720 ] && [ "$(sed -n "2p" "$CCC_TEST_TIMEOUT_CALLS")" -le 3 ]'
: > "$CCC_TEST_TIMEOUT_CALLS"
out="$(TERMUX_VERSION='' PREFIX=/data/data/com.termux/files/usr run_selfup run --force 2>&1)"; rc=$?
ok "Termux (PREFIX) default external restart budget is 720" '[ "$rc" = 0 ] && [ "$(sed -n "1p" "$CCC_TEST_TIMEOUT_CALLS")" = 720 ]'
: > "$CCC_TEST_TIMEOUT_CALLS"
out="$(TERMUX_VERSION=0.118.0 CCC_SELF_UPDATE_RESTART_COMMAND_TIMEOUT_SECONDS=360 run_selfup run --force 2>&1)"; rc=$?
ok "explicit budget still overrides the Termux default" '[ "$rc" = 0 ] && [ "$(sed -n "1p" "$CCC_TEST_TIMEOUT_CALLS")" = 360 ]'
for budget in 300 900; do
  : > "$CCC_TEST_TIMEOUT_CALLS"
  out="$(CCC_SELF_UPDATE_RESTART_COMMAND_TIMEOUT_SECONDS="$budget" run_selfup run --force 2>&1)"; rc=$?
  ok "configured external restart budget $budget reaches watchdog" '[ "$rc" = 0 ] && [ "$(sed -n "1p" "$CCC_TEST_TIMEOUT_CALLS")" = "$budget" ] && [ "$(sed -n "2p" "$CCC_TEST_TIMEOUT_CALLS")" -le 3 ]'
done

# A real slower command succeeds inside its configured command budget; its
# subsequent health probe still gets the independent three-second budget.
printf '%s\n' 'sleep 2' > "$CLAUDE/self-update.restart-cmd"
: > "$CCC_TEST_TIMEOUT_CALLS"
out="$(CCC_SELF_UPDATE_RESTART_COMMAND_TIMEOUT_SECONDS=4 run_selfup run --force 2>&1)"; rc=$?
ok "slow successful restart uses its own budget" '[ "$rc" = 0 ] && [ "$(sed -n "1p" "$CCC_TEST_TIMEOUT_CALLS")" = 4 ]'

# Both the command shell and its child ignore TERM. The watchdog must kill
# this owned process group; a successful health probe cannot hide the failure.
printf 'trap "" TERM; sleep 20 & child=$!; echo "$child" > "%s"; wait "$child"\n' "$TMP/restart-child.pid" > "$CLAUDE/self-update.restart-cmd"
: > "$CCC_TEST_TIMEOUT_CALLS"
# shellcheck disable=SC2034  # snapshots_before is read via eval inside ok()
snapshots_before="$(find "$STATE" -maxdepth 1 -type d -name 'self-update-install-rollback.*' | wc -l)"
out="$(CCC_SELF_UPDATE_RESTART_COMMAND_TIMEOUT_SECONDS=1 run_selfup run --force 2>&1)"; rc=$?
# shellcheck disable=SC2034  # snapshots_after is read via eval inside ok()
snapshots_after="$(find "$STATE" -maxdepth 1 -type d -name 'self-update-install-rollback.*' | wc -l)"
ok "TERM-resistant restart times out using configured budget" '[ "$rc" = 7 ] && [ "$(cat "$CCC_TEST_TIMEOUT_CALLS")" = 1 ]'
ok "restart timeout retains its new snapshot and releases lock" '[ ! -d "$STATE/self-update.lock" ] && [ "$snapshots_after" -eq "$((snapshots_before + 1))" ]'
ok "restart timeout does not get masked by healthy probe" 'grep "^{" "$STATE/self-update.log" | tail -1 | qgrep "restart-failures"'
ok "watchdog-killed restart is classified command-timeout (#1868)" 'grep "^{" "$STATE/self-update.log" | tail -1 | jq -e ".failure_kind == \"command-timeout\" and (.restart_outcome.restart_exit == 124 or .restart_outcome.restart_exit == 137)" >/dev/null'
# shellcheck disable=SC2034  # child_state is read via eval inside ok()
child_state="$(ps -o stat= -p "$(cat "$TMP/restart-child.pid")" 2>/dev/null || true)"
ok "TERM-resistant restart child is no longer executing" '[[ -z "$child_state" || "$child_state" = Z* ]]'
ok "timing log records elapsed time and configured budget" 'grep -Eq "external-restart exit=[0-9]+ elapsed=[0-9]+s timeout=1s" "$STATE/self-update.log"'

# The up-to-date recovery path uses exactly the same command budget. Initial
# health fails; the restart creates its health marker; the second probe passes.
: > "$CCC_TEST_TIMEOUT_CALLS"
printf 'test -f "%s"\n' "$TMP/budget-recovered" > "$CLAUDE/self-update.health-cmd"
printf 'touch "%s"\n' "$TMP/budget-recovered" > "$CLAUDE/self-update.restart-cmd"
out="$(CCC_SELF_UPDATE_RESTART_COMMAND_TIMEOUT_SECONDS=300 run_selfup run 2>&1)"; rc=$?
# The pending-activation report (#1527) adds one bounded health probe before
# the #971 recovery block re-probes, so assert the configured budget by value
# instead of a fixed call position.
ok "up-to-date recovery gets configured command budget" '[ "$rc" = 0 ] && [ "$(grep -cx 300 "$CCC_TEST_TIMEOUT_CALLS")" = 1 ] && [ -f "$TMP/budget-recovered" ]'
ok "recovery budget preserves runtime-recovered audit" 'grep "^{" "$STATE/self-update.log" | tail -1 | qgrep "runtime-recovered"'
rm -f "$FAKEBIN/timeout"
unset CCC_TEST_TIMEOUT_CALLS CCC_TEST_REAL_TIMEOUT

# A stuck health command must not hold the update lock indefinitely, even if
# it ignores TERM. Its process group is killed within a one-second grace.
printf '%s\n' 'exit 0' > "$CLAUDE/self-update.restart-cmd"
printf 'trap "" TERM; sleep 20; touch %s\n' "$TMP/late-health" > "$CLAUDE/self-update.health-cmd"
probe_started=$SECONDS
out="$(run_selfup run --force 2>&1)"; rc=$?
ok "post-restart health has a real deadline" '[ "$rc" = 7 ] && [ "$((SECONDS - probe_started))" -lt 12 ]'
ok "timeout keeps recovery artifacts and releases the lock" '[ ! -d "$STATE/self-update.lock" ] && compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'
ok "timed-out health cannot report success" 'grep "^{" "$STATE/self-update.log" | tail -1 | qgrep "restart-failures"'
ok "post-restart health timeout is its own failure_kind (#1868)" 'grep "^{" "$STATE/self-update.log" | tail -1 | jq -e ".failure_kind == \"health-timeout\" and .restart_outcome.restart_exit == 0" >/dev/null'
# With unchanged code the initial health probe is bounded too; its failure
# takes the existing one-recovery-attempt path, with a bounded second probe.
printf '%s\n' 'sleep 20' > "$CLAUDE/self-update.health-cmd"
# shellcheck disable=SC2034  # probe_started is read via eval inside ok()
probe_started=$SECONDS
out="$(run_selfup run 2>&1)"; rc=$?
ok "up-to-date precheck and recovery health both have deadlines" '[ "$rc" = 7 ] && [ "$((SECONDS - probe_started))" -lt 12 ]'
ok "unhealthy current runtime is audited honestly" 'grep "^{" "$STATE/self-update.log" | tail -1 | qgrep "runtime-down"'
ok "TERM-resistant probe descendants were stopped" '[ ! -e "$TMP/late-health" ]'

# An unavailable/unsupported timeout implementation must never lead to an
# unbounded fallback. An executable stub also exercises old timeout versions
# that reject --kill-after, without changing the host PATH dependencies.
printf '#!/bin/sh\nexit 125\n' > "$FAKEBIN/timeout"
chmod +x "$FAKEBIN/timeout"
printf 'touch %s\n' "$TMP/unbounded-fallback" > "$CLAUDE/self-update.restart-cmd"
out="$(run_selfup run --force 2>&1)"; rc=$?
ok "unusable timeout fails closed before operator command" '[ "$rc" = 7 ] && [ ! -e "$TMP/unbounded-fallback" ]'
rm -f "$FAKEBIN/timeout"
rm -f "$CLAUDE/self-update.restart-cmd" "$CLAUDE/self-update.health-cmd"
out="$(run_selfup run --force 2>&1)"; rc=$?
ok "force without any restart target is degraded" '[ "$rc" = 11 ]'
rm -rf "$STATE"/self-update-install-rollback.*

# cleanup: restore the allowlist and drop the external-cmd fixtures.

rm -f "$CLAUDE/self-update.restart-cmd" "$CLAUDE/self-update.health-cmd"
printf '%s\n' 'hermes-broker' 'a2a-worker' > "$CLAUDE/self-update.services"

# A target commit must not restart into existing invalid node-local bridge
# timeout settings; it rolls back before systemctl touches the allowlisted unit.
mkdir -p "$TMP/seed/bridge"
cp "$ROOT/bridge/runtime_config_check.py" "$TMP/seed/bridge/runtime_config_check.py"
git -C "$TMP/seed" add bridge/runtime_config_check.py
git -C "$TMP/seed" commit -qm add-bridge-runtime-preflight
git -C "$TMP/seed" push -q origin main
mkdir -p "$REPO/bridge"
printf '%s\n' 'CLAUDE_PROCESS_TIMEOUT=3600' > "$REPO/bridge/.env"
printf '%s\n' 'ccc-telegram-bridge.service' > "$CLAUDE/self-update.services"
OLD_HEAD="$(git -C "$REPO" rev-parse HEAD)"
printf '%s\n' "$OLD_HEAD" > "$STATE/self-update.installed-sha"
: > "$TMP/systemctl.calls"
out="$(run_selfup run 2>&1)"; rc=$?
ok "invalid bridge runtime config aborts before restart" \
  '[ "$rc" = 6 ] && grep -q "preflight failed" <<<"$out" && [ ! -s "$TMP/systemctl.calls" ]'
ok "invalid bridge runtime config rolls repository back" \
  '[ "$(git -C "$REPO" rev-parse HEAD)" = "$OLD_HEAD" ] && grep -q "bridge-config-preflight-failed-rolled-back" "$STATE/self-update.log"'

ok "preflight rollback preserves the previously installed SHA" \
  '[ "$(cat "$STATE/self-update.installed-sha")" = "$OLD_HEAD" ]'

# #3015: a hande-only node (no Telegram unit) must run the same preflight.
printf '%s\n' 'ccc-hande-bridge.service' > "$CLAUDE/self-update.services"
: > "$TMP/systemctl.calls"
out="$(run_selfup run 2>&1)"; rc=$?
ok "hande-only allowlist still runs the bridge preflight" \
  '[ "$rc" = 6 ] && grep -q "preflight failed" <<<"$out" && [ ! -s "$TMP/systemctl.calls" ]'

# #3015: a web MCP mode without its Firecrawl key blocks the restart instead of
# letting the bridge crash-loop on its own startup validation.
printf '%s\n' 'CCC_BRIDGE_WEB_MCP_MODE=searxng-firecrawl' > "$REPO/bridge/.env"
: > "$TMP/systemctl.calls"
out="$(run_selfup run 2>&1)"; rc=$?
ok "web MCP mode without its key aborts before restart" \
  '[ "$rc" = 6 ] && [ ! -s "$TMP/systemctl.calls" ] && grep -q "bridge-web-mcp-mode-requires-firecrawl-key" "$STATE/self-update.log"'
printf '%s\n' 'CLAUDE_PROCESS_TIMEOUT=3600' > "$REPO/bridge/.env"
printf '%s\n' 'ccc-telegram-bridge.service' > "$CLAUDE/self-update.services"

# First deployment with no marker must not invent a completed installation
# when preflight rolls the checkout and artifacts back.
rm -f "$STATE/self-update.installed-sha"
out="$(run_selfup run 2>&1)"; rc=$?
ok "preflight rollback leaves an absent installed marker absent" \
  '[ "$rc" = 6 ] && [ ! -e "$STATE/self-update.installed-sha" ] && [ "$(git -C "$REPO" rev-parse HEAD)" = "$OLD_HEAD" ]'

# Reproduce a hand-pulled checkout after rollback. The old installed marker
# must still trigger setup when HEAD already equals origin on the next tick.
printf '%s\n' "$OLD_HEAD" > "$STATE/self-update.installed-sha"
out="$(run_selfup run 2>&1)"; rc=$?
ok "repeated preflight failure preserves the old installed generation" \
  '[ "$rc" = 6 ] && [ "$(cat "$STATE/self-update.installed-sha")" = "$OLD_HEAD" ]'
git -C "$REPO" merge -q --ff-only origin/main
# --force must not take first-tick bootstrap adoption before its preflight.
# HEAD already equals origin, so this reaches the distinct bootstrap branch.
rm -f "$STATE/self-update.installed-sha"
out="$(run_selfup run --force 2>&1)"; rc=$?
ok "forced same-SHA preflight rollback preserves marker absence" \
  '[ "$rc" = 6 ] && [ ! -e "$STATE/self-update.installed-sha" ] && [ ! -s "$TMP/systemctl.calls" ]'
printf '%s\n' "$OLD_HEAD" > "$STATE/self-update.installed-sha"
# shellcheck disable=SC2034  # marker_setup_count is read via eval inside ok()
marker_setup_count="$(wc -l < "$SETUP_MARKER")"

# Repair the node-local setting; the same target commit must now pass the gate.
printf '%s\n' 'CLAUDE_PROCESS_TIMEOUT=3600' \
  'CCC_DELEGATED_TASK_STALL_SECONDS=1800' > "$REPO/bridge/.env"
out="$(run_selfup run 2>&1)"; rc=$?
ok "valid bridge runtime config permits allowlisted restart" \
  '[ "$rc" = 0 ] && grep -q "restart ccc-telegram-bridge.service" "$TMP/systemctl.calls"'

ok "hand-pulled retry redeploys after preflight rollback" \
  '[ "$(wc -l < "$SETUP_MARKER")" -eq "$((marker_setup_count + 1))" ]'
ok "successful preflight commits the actual installed SHA" \
  '[ "$(cat "$STATE/self-update.installed-sha")" = "$(git -C "$REPO" rev-parse HEAD)" ]'

rm -f "$STATE/self-update.installed-sha"
# shellcheck disable=SC2034  # marker_setup_count is read via eval inside ok()
marker_setup_count="$(wc -l < "$SETUP_MARKER")"
out="$(run_selfup run --force 2>&1)"; rc=$?
ok "forced first deployment commits marker after successful preflight" \
  '[ "$rc" = 0 ] && [ "$(wc -l < "$SETUP_MARKER")" -eq "$((marker_setup_count + 1))" ] && [ "$(cat "$STATE/self-update.installed-sha")" = "$(git -C "$REPO" rev-parse HEAD)" ]'

# --- #3015: full settings load for every allowlisted bridge unit -------------
# The stdlib preflight above checks the rules written into it (timeout order,
# web-MCP pairing since #3110). A .env line that only the bridge's own
# validators reject passes it and would crash-loop the frontend after the
# restart. The updater also asks bridge/settings_load_check.py per allowlisted ccc-*-bridge unit and
# stops before the restart when the settings are rejected. The checker itself
# is covered by bridge/tests/test_settings_load_check.py; here a stand-in
# checker isolates the updater's handling of each outcome.
cat > "$TMP/seed/bridge/settings_load_check.py" <<'PYSTUB'
import json, os, sys
argv = sys.argv[1:]
unit = argv[argv.index("--unit") + 1]
with open(os.environ["FAKE_SETTINGS_CALLS"], "a", encoding="utf-8") as fh:
    fh.write(" ".join(argv) + "\n")
modes = dict(part.split("=", 1) for part in os.environ.get("FAKE_SETTINGS_CHECK", "").split() if "=" in part)
mode = modes.get(unit, "ok")
if mode == "invalid":
    print("noise before the result line")
    print(json.dumps({"ok": False, "code": "settings-invalid", "unit": unit,
                      "names": ["CCC_BRIDGE_FIRECRAWL_API_KEY", "CCC_BRIDGE_WEB_MCP_MODE"]}))
    sys.exit(1)
if mode == "crash":
    sys.exit(2)
if mode == "hang":
    import time
    time.sleep(600)
if mode == "skipped":
    print(json.dumps({"ok": True, "code": "skipped", "unit": unit, "reason": "unit-not-loaded"}))
    sys.exit(0)
print(json.dumps({"ok": True, "code": "ok", "unit": unit}))
PYSTUB
git -C "$TMP/seed" add bridge/settings_load_check.py
git -C "$TMP/seed" commit -qm add-bridge-settings-load-check
git -C "$TMP/seed" push -q origin main
export FAKE_SETTINGS_CALLS="$TMP/settings-check.calls"
export CCC_SELF_UPDATE_BRIDGE_PYTHON; CCC_SELF_UPDATE_BRIDGE_PYTHON="$(command -v python3)"
settings_bump() { echo "$1" > "$TMP/seed/settings-$1.txt"; git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm "settings-$1" && git -C "$TMP/seed" push -q origin main; }
settings_reset() { : > "$TMP/systemctl.calls"; : > "$FAKE_SETTINGS_CALLS"; rm -f "$TMP/spool"/*.json; }
printf '%s\n' 'ccc-telegram-bridge.service' 'user:ccc-hande-bridge' 'fleet-alerts-receiver.service' \
  '# ccc-matrix-bridge.service (retired)' > "$CLAUDE/self-update.services"

# Rejected settings on one unit: roll back before any restart, name the unit
# and the settings (names only) in the log and the owner notice.
OLD_HEAD="$(git -C "$REPO" rev-parse HEAD)"
settings_reset
out="$(FAKE_SETTINGS_CHECK='ccc-hande-bridge.service=invalid' run_selfup run 2>&1)"; rc=$?
ok "rejected bridge settings abort before any restart" \
  '[ "$rc" = 6 ] && grep -q "preflight failed" <<<"$out" && ! grep -q restart "$TMP/systemctl.calls"'
ok "rejected bridge settings roll the repository back" \
  '[ "$(git -C "$REPO" rev-parse HEAD)" = "$OLD_HEAD" ] && grep -q "bridge-config-preflight-failed-rolled-back" "$STATE/self-update.log"'
ok "rejected bridge settings are logged per unit with setting names only" \
  'grep -q "bridge-settings-load unit=ccc-hande-bridge.service scope=user result=invalid names=CCC_BRIDGE_FIRECRAWL_API_KEY,CCC_BRIDGE_WEB_MCP_MODE$" "$STATE/self-update.log" && grep -q "bridge-settings-load unit=ccc-telegram-bridge.service scope=system result=ok$" "$STATE/self-update.log"'
ok "owner notice names the unit and the settings" \
  'jq -r .text "$TMP/spool"/*SelfUpdate*.json | qgrep "ccc-hande-bridge.service: CCC_BRIDGE_FIRECRAWL_API_KEY,CCC_BRIDGE_WEB_MCP_MODE"'
ok "only allowlisted bridge frontends are checked, each in its scope" \
  '[ "$(wc -l < "$FAKE_SETTINGS_CALLS")" = 2 ] && grep -q -- "--unit ccc-telegram-bridge.service " "$FAKE_SETTINGS_CALLS" && ! grep -q -- "--unit ccc-telegram-bridge.service .*--user" "$FAKE_SETTINGS_CALLS" && grep -q -- "--unit ccc-hande-bridge.service .*--user$" "$FAKE_SETTINGS_CALLS"'
ok "the checker is handed the updater's systemctl and project root" \
  'grep -q -- "--systemctl $FAKEBIN/fakesystemctl --project-root $TMP/project --bridge-env $REPO/bridge/.env --json" "$FAKE_SETTINGS_CALLS"'

# A fault in the check (exit 2), an unreadable unit (skipped) and a hung check
# are not evidence about the node's settings: the update proceeds.
settings_reset
out="$(FAKE_SETTINGS_CHECK='ccc-hande-bridge.service=crash ccc-telegram-bridge.service=skipped' run_selfup run 2>&1)"; rc=$?
ok "a broken or skipped settings check does not block the update" \
  '[ "$rc" = 0 ] && grep -q "^restart ccc-telegram-bridge.service$" "$TMP/systemctl.calls" && grep -q "^--user restart ccc-hande-bridge$" "$TMP/systemctl.calls"'
ok "broken and skipped checks are logged as such" \
  'grep -q "bridge-settings-load unit=ccc-hande-bridge.service scope=user result=check-error rc=2$" "$STATE/self-update.log" && grep -q "bridge-settings-load unit=ccc-telegram-bridge.service scope=system result=skipped$" "$STATE/self-update.log"'

# The switch turns the check off without touching the stdlib preflight.
settings_bump off
settings_reset
out="$(CCC_SELF_UPDATE_BRIDGE_SETTINGS_CHECK=0 FAKE_SETTINGS_CHECK='ccc-hande-bridge.service=invalid' run_selfup run 2>&1)"; rc=$?
ok "CCC_SELF_UPDATE_BRIDGE_SETTINGS_CHECK=0 disables the settings check" \
  '[ "$rc" = 0 ] && [ ! -s "$FAKE_SETTINGS_CALLS" ] && grep -q "bridge-settings-load result=disabled" "$STATE/self-update.log"'

# No bridge interpreter (fixture nodes, a checkout without a venv): skipped.
settings_bump nopython
settings_reset
out="$(CCC_SELF_UPDATE_BRIDGE_PYTHON="$TMP/no-such-python" FAKE_SETTINGS_CHECK='ccc-hande-bridge.service=invalid' run_selfup run 2>&1)"; rc=$?
ok "a missing bridge interpreter skips the settings check" \
  '[ "$rc" = 0 ] && [ ! -s "$FAKE_SETTINGS_CALLS" ] && grep -q "bridge-settings-load result=skipped reason=checker-or-interpreter-missing" "$STATE/self-update.log"'

# The stdlib timeout preflight still gates first and still needs no venv.
settings_bump timeouts
settings_reset
printf '%s\n' 'CLAUDE_PROCESS_TIMEOUT=3600' > "$REPO/bridge/.env"
OLD_HEAD="$(git -C "$REPO" rev-parse HEAD)"
out="$(run_selfup run 2>&1)"; rc=$?
ok "an invalid timeout setting still fails the stdlib preflight first" \
  '[ "$rc" = 6 ] && [ ! -s "$FAKE_SETTINGS_CALLS" ] && [ "$(git -C "$REPO" rev-parse HEAD)" = "$OLD_HEAD" ]'
printf '%s\n' 'CLAUDE_PROCESS_TIMEOUT=3600' \
  'CCC_DELEGATED_TASK_STALL_SECONDS=1800' > "$REPO/bridge/.env"
settings_reset
out="$(run_selfup run 2>&1)"; rc=$?
ok "valid settings on every bridge unit permit the restart" \
  '[ "$rc" = 0 ] && [ "$(wc -l < "$FAKE_SETTINGS_CALLS")" = 2 ] && [ "$(git -C "$REPO" rev-parse HEAD)" = "$(git -C "$REPO" rev-parse origin/main)" ]'
unset CCC_SELF_UPDATE_BRIDGE_PYTHON FAKE_SETTINGS_CALLS
rm -f "$TMP/spool"/*.json

# A user-scoped bridge stays inside the same updater transaction: systemctl
# receives --user for both restart and is-active, and the audit names the scope.
printf '%s\n' 'user:ccc-telegram-bridge.service' > "$CLAUDE/self-update.services"
: > "$TMP/systemctl.calls"
out="$(run_selfup run --force 2>&1)"; rc=$?
ok "user-scoped bridge restart succeeds inside self-update" \
  '[ "$rc" = 0 ] && grep -q "^--user restart ccc-telegram-bridge.service$" "$TMP/systemctl.calls" && grep -q "^--user is-active --quiet ccc-telegram-bridge.service$" "$TMP/systemctl.calls"'
ok "user-scoped bridge restart is audited with its effective unit and scope" \
  'grep '"'"'"name":"ccc-telegram-bridge.service","ok":true,"scope":"user"'"'"' "$STATE/self-update.log" >/dev/null'
ok "user-scoped bridge success removes the recovery snapshot" \
  '! compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'

# A transient restart failure gets exactly one retry. If the retry succeeds,
# the update is successful and its recovery snapshot must not become residue.
printf '%s\n' 'flaky-unit' > "$CLAUDE/self-update.services"
rm -f "$TMP/flaky.failed"
: > "$TMP/systemctl.calls"
out="$(run_selfup run --force 2>&1)"; rc=$?
ok "transient restart failure succeeds on one bounded retry" \
  '[ "$rc" = 0 ] && [ "$(grep -c "^restart flaky-unit$" "$TMP/systemctl.calls")" = 2 ]'
ok "successful retry is recorded" \
  'grep -q "service retry name=flaky-unit attempt=1" "$STATE/self-update.log"'
ok "successful retry removes the recovery snapshot" \
  '! compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'
ok "stability window off (0) never reads restart marks (#2742)" \
  '! grep -q "NRestarts" "$TMP/systemctl.calls"'

# --- #2742: active once is not active for good ---------------------------------
# `restart` rc 0 plus one `is-active` only proves the unit forked. A unit that
# systemd has to start again inside the window, or that is no longer active, is
# a restart failure: exit 7, pending record and snapshot kept, no second
# restart, never an `ok` audit.
mkdir -p "$TMP/fake-marks" "$TMP/fake-show" "$FAKE_JOURNAL_DIR/1"
stable_reset() {
  rm -f "$TMP/fake-marks"/*.calls "$TMP/wobbly.seen" "$TMP/spool"/*.json \
    "$STATE/self-update.pending-activation.json" "$STATE/self-update.activation-notified"
  rm -rf "$STATE"/self-update-install-rollback.*
  : > "$TMP/systemctl.calls"
}
last_result() { grep "^{" "$STATE/self-update.log" | tail -1; }
stable_notice() { jq -r .text "$TMP/spool"/*SelfUpdate*.json 2>/dev/null; }

# (a) crash loop: systemd restarted the unit again within the window.
printf '%s\n' 'NRestarts=0 ActiveEnterTimestampMonotonic=100' \
  'NRestarts=1 ActiveEnterTimestampMonotonic=350' > "$TMP/fake-marks/loopy.service"
printf '%s\n' 'loopy.service: Main process exited, code=exited, status=1/FAILURE' \
  > "$FAKE_JOURNAL_DIR/1/loopy.service"
printf '%s\n' 'loopy.service' 'hermes-broker' > "$CLAUDE/self-update.services"
stable_reset
out="$(CCC_SELF_UPDATE_RESTART_STABLE_SECONDS=3 run_selfup run --force 2>&1)"; rc=$?
ok "crash-looping unit fails the run instead of reporting ok (#2742)" \
  '[ "$rc" = 7 ] && ! grep -q "self-update: ok" <<<"$out" && last_result | jq -e ".result == \"restart-failures\"" >/dev/null'
ok "crash loop is audited as unstable with the restart counter (#2742)" \
  'last_result | jq -e ".services[] | select(.name == \"loopy.service\") | .ok == false and .unstable == true and (.reason | contains(\"NRestarts 0→1\")) and (.reason | contains(\"Main process exited, code=exited, status=1/FAILURE\"))" >/dev/null'
ok "a unit that stayed up in the same run is still recorded ok (#2742)" \
  'last_result | jq -e ".services[] | select(.name == \"hermes-broker\") | .ok == true and (has(\"unstable\") | not)" >/dev/null'
ok "crash-looping unit is not restarted a second time (#2742)" \
  '[ "$(grep -c "^restart loopy.service$" "$TMP/systemctl.calls")" = 1 ]'
ok "crash loop keeps the pending-activation record (#2742)" \
  'jq -e ".outcome == \"restart-failed\"" "$STATE/self-update.pending-activation.json" >/dev/null'
ok "crash loop keeps the recovery snapshot (#2742)" \
  'compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'
ok "crash loop notice names the unit and how it fell over (#2742)" \
  'stable_notice | qgrep -F "loopy.service (재시작 후 1초 안에 systemd가 다시 띄움 (NRestarts 0→1); Main process exited" && ! stable_notice | qgrep "self-update 완료"'

# (b) the unit is simply gone a second later.
printf '%s\n' 'wobbly.service' > "$CLAUDE/self-update.services"
stable_reset
out="$(CCC_SELF_UPDATE_RESTART_STABLE_SECONDS=3 run_selfup run --force 2>&1)"; rc=$?
ok "unit inactive inside the window fails the run (#2742)" \
  '[ "$rc" = 7 ] && last_result | jq -e ".result == \"restart-failures\" and (.services[] | select(.name == \"wobbly.service\") | .unstable == true and (.reason | startswith(\"재시작 1초 뒤 active 상태가 아님\")))" >/dev/null'

# (c) no NRestarts property, but the unit entered active again; the Result
# fallback reads "success" because the unit is up at that instant — not a cause.
printf '%s\n' 'ActiveEnterTimestampMonotonic=100' 'ActiveEnterTimestampMonotonic=900' \
  > "$TMP/fake-marks/reenter.service"
printf '%s\n' Result=success ExecMainStatus=0 LoadState=loaded > "$TMP/fake-show/reenter.service"
printf '%s\n' 'reenter.service' > "$CLAUDE/self-update.services"
stable_reset
out="$(CCC_SELF_UPDATE_RESTART_STABLE_SECONDS=3 run_selfup run --force 2>&1)"; rc=$?
ok "a changed active-enter timestamp alone fails the run (#2742)" \
  '[ "$rc" = 7 ] && last_result | jq -e ".services[] | select(.name == \"reenter.service\") | .unstable == true and (.reason | contains(\"active 진입 시각 변경\")) and (.reason | contains(\"result=success\") | not)" >/dev/null'
rm -f "$TMP/fake-show/reenter.service"

# (d) a unit that stays up passes, in user scope too, and leaves no residue.
printf '%s\n' 'NRestarts=0 ActiveEnterTimestampMonotonic=100' > "$TMP/fake-marks/steady.service"
printf '%s\n' 'user:steady.service' 'hermes-broker' > "$CLAUDE/self-update.services"
stable_reset
out="$(CCC_SELF_UPDATE_RESTART_STABLE_SECONDS=2 run_selfup run --force 2>&1)"; rc=$?
ok "a unit that stays up passes the window (#2742)" \
  '[ "$rc" = 0 ] && last_result | jq -e ".result == \"ok\" and all(.services[]; .ok == true)" >/dev/null'
ok "the window polls the unit in its own scope for its whole length (#2742)" \
  'grep -q "^--user show -p NRestarts,ActiveEnterTimestampMonotonic steady.service$" "$TMP/systemctl.calls" && [ "$(grep -c "^--user is-active --quiet steady.service$" "$TMP/systemctl.calls")" = 3 ] && [ "$(grep -c "^is-active --quiet hermes-broker$" "$TMP/systemctl.calls")" = 3 ]'
ok "a passed window records the activation and leaves no snapshot (#2742)" \
  'jq -e ".outcome == \"activated\"" "$STATE/self-update.pending-activation.json" >/dev/null && ! compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'

# (e) the knob is bounded; status stays available and shows it.
stable_reset
for bad_window in -1 01 1.5 abc 121 1000; do
  out="$(CCC_SELF_UPDATE_RESTART_STABLE_SECONDS="$bad_window" run_selfup run --force 2>&1)"; rc=$?
  ok "invalid stability window [$bad_window] exits 2 before any restart (#2742)" \
    '[ "$rc" = 2 ] && grep -q "CCC_SELF_UPDATE_RESTART_STABLE_SECONDS.*0..120" <<<"$out" && [ ! -s "$TMP/systemctl.calls" ]'
done
out="$(CCC_SELF_UPDATE_RESTART_STABLE_SECONDS='' run_selfup status 2>&1)"; rc=$?
ok "status reports the default stability window (#2742)" \
  '[ "$rc" = 0 ] && grep -q "post-restart stability window: 15s" <<<"$out"'
# Back to the fixture state the following sections were written against.
stable_reset
printf '%s\n' 'flaky-unit' > "$CLAUDE/self-update.services"

# A success-path cleanup failure must not be hidden by clearing the snapshot
# variable and continuing to an `ok` audit. Inject an rm that fails only for
# the private recovery directory; all earlier setup/deploy work remains real.
cat > "$FAKEBIN/rm" <<'SH'
#!/usr/bin/env bash
case "$*" in *self-update-install-rollback.*) exit 97 ;; esac
exec /bin/rm "$@"
SH
chmod +x "$FAKEBIN/rm"
rm -f "$TMP/spool"/*.json
out="$(PATH="$FAKEBIN:$PATH" run_selfup run --force 2>&1)"; rc=$?
ok "snapshot cleanup failure exits fail-closed" \
  '[ "$rc" = 10 ] && grep -q "snapshot cleanup failed" <<<"$out"'
ok "snapshot cleanup failure is audited without a false success" \
  'grep -q "\"result\":\"snapshot-cleanup-failed\"" "$STATE/self-update.log" && [ "$(grep "\"result\":" "$STATE/self-update.log" | tail -1 | jq -r .result)" = "snapshot-cleanup-failed" ]'
ok "snapshot cleanup failure retains and reports the recovery path" \
  'compgen -G "$STATE/self-update-install-rollback.*" >/dev/null && grep -q "retained path" <<<"$out" && jq -r .text "$TMP/spool"/*SelfUpdate*.json | qgrep "잔존 경로"'
rm -f "$FAKEBIN/rm"
rm -rf "$STATE"/self-update-install-rollback.*

# Snapshot permission failures must be fail-closed even though the snapshot
# helper is called in an `if ! ...` conditional (where Bash suppresses errexit
# inside the function body).
cat > "$FAKEBIN/chmod" <<'SH'
#!/usr/bin/env bash
case "$*" in *self-update-install-rollback*) exit 98 ;; esac
exec /bin/chmod "$@"
SH
chmod +x "$FAKEBIN/chmod"
setup_count_before="$(wc -l < "$SETUP_MARKER")"
out="$(PATH="$FAKEBIN:$PATH" run_selfup run --force 2>&1)"; rc=$?
ok "snapshot chmod failure is fail-closed before setup" \
  '[ "$rc" = 6 ] && [ "$(wc -l < "$SETUP_MARKER")" = "$setup_count_before" ] && grep -q "artifact-snapshot-failed" "$STATE/self-update.log"'
rm -f "$FAKEBIN/chmod"

ln -s "$TMP/missing-managed-target" "$CLAUDE/settings.json"
# shellcheck disable=SC2034  # setup_count_before is read via eval inside ok()
setup_count_before="$(wc -l < "$SETUP_MARKER")"
out="$(run_selfup run --force 2>&1)"; rc=$?
ok "managed artifact symlink is rejected before setup" \
  '[ "$rc" = 6 ] && [ "$(wc -l < "$SETUP_MARKER")" = "$setup_count_before" ] && grep -q "artifact-snapshot-failed" "$STATE/self-update.log"'
rm -f "$CLAUDE/settings.json"

# The install manifests are snapshotted with the trees they describe (#2742); a
# symlinked one is refused the same way, before setup runs.
ln -s "$TMP/missing-manifest-target" "$STATE/repo-skills.manifest"
# shellcheck disable=SC2034  # setup_count_before is read via eval inside ok()
setup_count_before="$(wc -l < "$SETUP_MARKER")"
out="$(run_selfup run --force 2>&1)"; rc=$?
ok "install manifest symlink is rejected before setup (#2742)" \
  '[ "$rc" = 6 ] && [ "$(wc -l < "$SETUP_MARKER")" = "$setup_count_before" ] && grep -q "artifact-snapshot-failed" "$STATE/self-update.log" && grep -q "refusing install manifest symlink" <<<"$out"'
rm -f "$STATE/repo-skills.manifest"

# --- 3) service restart failure is reported ------------------------------------
echo change3 > "$TMP/seed/file.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm three && git -C "$TMP/seed" push -q origin main
# #2570: besides the original bad-unit (no journal entry -> `systemctl show`
# fallback), fail three units whose reason must come from systemd's own journal
# entries: the 2026-10-27 environment-file failure on one node (with a decoy line
# filed under the service's own PID that must never surface), a hostile overlong
# line with control/bidi characters, and a user-scope unit read via the user
# manager's PID.
printf '%s\n' 'bad-unit' 'bad-hande.service' 'bad-hostile.service' 'user:bad-user.service' 'hermes-broker' > "$CLAUDE/self-update.services"
mkdir -p "$FAKE_JOURNAL_DIR/1" "$FAKE_JOURNAL_DIR/777" "$FAKE_JOURNAL_DIR/4242"
printf '%s\n' \
  'Starting bad-hande.service - hande bridge...' \
  'bad-hande.service: Failed to load environment files: No such file or directory' \
  "bad-hande.service: Failed to run 'start' task: No such file or directory" \
  "bad-hande.service: Failed with result 'resources'." \
  'Failed to start bad-hande.service - hande bridge.' > "$FAKE_JOURNAL_DIR/1/bad-hande.service"
printf '%s\n' 'Failed to obey: DECOY-FROM-SERVICE-STDOUT' > "$FAKE_JOURNAL_DIR/777/bad-hande.service"
printf 'bad-hostile.service: Failed to x \033[31m\342\200\256EVIL\a %s\n' "$(printf 'A%.0s' $(seq 1 400))" \
  > "$FAKE_JOURNAL_DIR/1/bad-hostile.service"
printf '%s\n' '4242' > "$TMP/fake-user-manager.pid"
printf '%s\n' 'bad-user.service: Failed at step EXEC spawning /nope: No such file or directory' \
  > "$FAKE_JOURNAL_DIR/4242/bad-user.service"
: > "$TMP/journalctl.calls"
rm -f "$TMP/spool"/*.json
out="$(run_selfup run 2>&1)"; rc=$?
fail_audit() { grep "^{" "$STATE/self-update.log" | grep '"result":"restart-failures"' | tail -1; }
fail_notice() { jq -r .text "$TMP/spool"/*SelfUpdate*.json 2>/dev/null; }
ok "restart failure exits non-zero" '[ "$rc" = 7 ] && grep -q "failed to restart" <<<"$out"'
ok "restart failure keeps the deployed installed SHA" \
  '[ "$(cat "$STATE/self-update.installed-sha")" = "$(git -C "$REPO" rev-parse HEAD)" ]'
ok "restart failure audit is explicit and names the degraded service" \
  'grep -q "\"result\":\"restart-failures\"" "$STATE/self-update.log" && grep -q "\"name\":\"bad-unit\",\"ok\":false" "$STATE/self-update.log"'
ok "failure notification queued" 'jq -r .text "$TMP/spool"/*SelfUpdate*.json 2>/dev/null | qgrep "재시작 실패"'
ok "failure notice counts failed and restarted services (#2570)" \
  'fail_notice | qgrep -F "서비스 4개 재시작 실패 — " && fail_notice | qgrep -F "(1개 성공, 재시도 후)"'
ok "failure notice names the unit with systemd's root-cause line (#2570)" \
  'fail_notice | qgrep -F "bad-hande.service (Failed to load environment files: No such file or directory)"'
ok "failure reason never comes from a non-manager PID (#2570)" \
  '! fail_notice | qgrep DECOY && ! grep -q DECOY "$STATE/self-update.log"'
ok "journal lookups pin the manager PID and unit field (#2570)" \
  'grep -q -- "_PID=1 UNIT=bad-hande.service" "$TMP/journalctl.calls" && grep -q -- "--since @[0-9]" "$TMP/journalctl.calls" && grep -q -- "_PID=4242 USER_UNIT=bad-user.service" "$TMP/journalctl.calls"'
ok "user-scope failure reason is read via the user manager (#2570)" \
  'fail_notice | qgrep -F "bad-user.service (Failed at step EXEC spawning /nope: No such file or directory)"'
ok "no journal entry falls back to systemctl show result/status (#2570)" \
  'fail_notice | qgrep -F "bad-unit (result=exit-code status=3)"'
ok "hostile reason is sanitized and capped at 160 chars (#2570)" \
  'r="$(fail_audit | jq -r ".services[] | select(.name == \"bad-hostile.service\") | .reason")" && n="$(jq -rn --arg r "$r" "\$r | length")" && [ "$n" -le 160 ] && [ "$n" -ge 100 ] && [[ "$r" == "Failed to x "*EVIL*"…" ]] && ! LC_ALL=C grep -q "[[:cntrl:]]" <<<"$r" && ! grep -q $'"'"'\xe2\x80\xae'"'"' <<<"$r" && ! fail_notice | LC_ALL=C grep -q $'"'"'\x1b'"'"''
ok "audit keeps its shape and adds reason only to failed services (#2570)" \
  'fail_audit | jq -e "(.services | map(select(.ok == false)) | length) == 4 and all(.services[] | select(.ok == false); (.reason | type) == \"string\") and all(.services[] | select(.ok == true); has(\"reason\") | not) and (.services[] | select(.name == \"bad-unit\") | keys) == [\"name\",\"ok\",\"reason\",\"scope\"]" >/dev/null'
# A restart failure is a half-apply (harness on NEW_SHA, service down), so the
# recovery snapshot must SURVIVE for the operator to roll back from. Before
# #869 it was deleted before the restarts even ran, leaving nothing to recover
# with. Retention is deliberate here and only here; drop it afterwards so the
# later "no residue" invariant still means what it says.
ok "restart failure retains the recovery snapshot for rollback" \
  'compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'
ok "restart failure names the retained snapshot to the operator" \
  'grep -q "recovery snapshot" <<<"$out"'
rm -rf "$STATE"/self-update-install-rollback.*
# Fixture-operator reconciliation: after a failed restart the updater keeps a
# pending-activation record (#1527) and later unchanged ticks would honestly
# refuse convergence until it is resolved. Simulate the operator resolving it
# so later sections start from the steady state they were written against.
rm -f "$STATE/self-update.pending-activation.json"

# --- 4) setup.sh failure rolls back --------------------------------------------
OLD_HEAD="$(git -C "$REPO" rev-parse HEAD)"
mkdir -p "$CLAUDE/hooks"
printf '%s\n' 'old-installed-hook' > "$CLAUDE/hooks/installed-hook.sh"
# A leftover legacy ~/.hermes/honcho.json (Honcho retired, #1436) is no longer
# snapshotted or restored (#3137): rollback must leave it exactly as it was.
printf '%s\n' '{"legacyHoncho":true}' > "$HERMES/honcho.json"
# shellcheck disable=SC2034  # HONCHO_INO_BEFORE is read via eval inside ok()
HONCHO_INO_BEFORE="$(stat -c %i "$HERMES/honcho.json")"
printf '%s\n' '{"oldLocal":true}' > "$CLAUDE/settings.local.json"
# The broken setup also rewrites the Codex GitHub policy config the way
# ccc_codex_github_policy.py does (in place, no backup); rollback must put it
# back byte-for-byte (#1131).
printf '%s\n' 'sentinel = "KEEP-ME"' '' '[plugins."github@openai-curated-remote"]' 'enabled = true' > "$TMP/codex/config.toml"
# shellcheck disable=SC2034  # CODEX_CFG_BEFORE is read via eval inside ok()
CODEX_CFG_BEFORE="$(sha256sum "$TMP/codex/config.toml")"
rm -f "$CLAUDE/headless.sh"
# The install manifests under state/ describe the skills/commands/output-styles
# trees. The broken setup rewrites one, creates one that did not exist and
# leaves a half-written temp file; the rollback must undo all three (#2742).
printf '%s\n' 'alpha recorded-v1' > "$STATE/repo-skills.manifest"
rm -f "$STATE/repo-commands.manifest" "$STATE/repo-output-styles.manifest"
# shellcheck disable=SC2034  # INSTALLED_BEFORE is read via eval inside ok()
INSTALLED_BEFORE="$(sha256sum "$CLAUDE/hooks/installed-hook.sh")"
cat > "$TMP/seed/setup.sh" <<'SH'
#!/usr/bin/env bash
printf '%s\n' 'partially-updated-hook' > "${CCC_CLAUDE_DIR:?}/hooks/installed-hook.sh"
printf '%s\n' 'partially-created-headless' > "${CCC_CLAUDE_DIR:?}/headless.sh"
printf '%s\n' 'alpha recorded-v2' > "${CCC_CLAUDE_DIR:?}/state/repo-skills.manifest"
printf '%s\n' 'newcmd recorded-v2' > "${CCC_CLAUDE_DIR:?}/state/repo-commands.manifest"
printf '%s\n' 'half-written' > "${CCC_CLAUDE_DIR:?}/state/repo-output-styles.manifest.tmp"
mkdir -p "${CODEX_HOME:?}"
printf '%s\n' 'enabled = false # rewritten by policy' >> "${CODEX_HOME:?}/config.toml"
exit 1
SH
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm broken-setup && git -C "$TMP/seed" push -q origin main
out="$(run_selfup run 2>&1)"; rc=$?
ok "setup failure exits non-zero and rolls back" '[ "$rc" = 6 ] && [ "$(git -C "$REPO" rev-parse HEAD)" = "$OLD_HEAD" ]'
ok "setup failure restores installed artifacts" '[ "$(sha256sum "$CLAUDE/hooks/installed-hook.sh")" = "$INSTALLED_BEFORE" ]'
ok "setup failure rollback leaves the retired legacy honcho.json untouched (#3137)" \
  '[ "$(stat -c %i "$HERMES/honcho.json")" = "$HONCHO_INO_BEFORE" ] && grep -q "legacyHoncho" "$HERMES/honcho.json"'
ok "rollback notification no longer names the retired honcho.json (#3137)" \
  '! jq -r .text "$TMP/spool"/*SelfUpdate*.json | qgrep -F "honcho.json"'
ok "setup failure restores Codex GitHub policy config byte-for-byte (#1131)" \
  '[ "$(sha256sum "$TMP/codex/config.toml")" = "$CODEX_CFG_BEFORE" ]'
ok "rollback notification names the restored scope honestly (#1131)" \
  'jq -r .text "$TMP/spool"/*SelfUpdate*.json | qgrep "Codex GitHub 정책 설정"'
ok "setup failure keeps managed absent artifact absent" '[ ! -e "$CLAUDE/headless.sh" ]'
ok "setup failure restores the skill manifest of the restored trees (#2742)" \
  '[ "$(cat "$STATE/repo-skills.manifest")" = "alpha recorded-v1" ]'
ok "setup failure removes a manifest the failed run created (#2742)" \
  '[ ! -e "$STATE/repo-commands.manifest" ] && [ ! -e "$STATE/repo-output-styles.manifest.tmp" ]'
# settings.local.json is node-local (unmanaged): self-update's snapshot/deploy/
# rollback lifecycle never touches it, so a node's approvals survive intact (#454).
ok "self-update leaves node-local settings.local.json untouched" \
  'grep -q "oldLocal" "$CLAUDE/settings.local.json"'
ok "rollback audit recorded" 'grep -q "setup-failed-rolled-back" "$STATE/self-update.log"'
ok "successful artifact rollback removes private recovery snapshot" \
  '! compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'

# Same broken run on a node with NO $CODEX_DIR: the failed run creates the
# directory through the policy step, and the rollback must remove it whole
# rather than strand the new policy state (#1131).
rm -rf "$TMP/codex-fresh"
out="$(CODEX_HOME="$TMP/codex-fresh" run_selfup run 2>&1)"; rc=$?
ok "rollback removes a Codex dir the failed run created (#1131)" \
  '[ "$rc" = 6 ] && [ ! -e "$TMP/codex-fresh" ]'

# A failed repository reset must never be reported as a complete rollback.
cat > "$FAKEBIN/git" <<'SH'
#!/usr/bin/env bash
case " $* " in *" reset --hard "*) exit 96 ;; esac
exec /usr/bin/git "$@"
SH
chmod +x "$FAKEBIN/git"
out="$(PATH="$FAKEBIN:$PATH" run_selfup run 2>&1)"; rc=$?
ok "repo reset failure exits 9 and records degraded rollback" \
  '[ "$rc" = 9 ] && [ "$(git -C "$REPO" rev-parse HEAD)" != "$OLD_HEAD" ] && grep -q "repoRollback=false" "$STATE/self-update.log"'
ok "repo reset failure retains recovery snapshot directory" \
  'compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'
rm -f "$FAKEBIN/git"
/usr/bin/git -C "$REPO" reset --hard -q "$OLD_HEAD"
rm -rf "$STATE"/self-update-install-rollback.*

# If extraction itself fails, expose a distinct degraded state and retain the
# validated private snapshot for operator recovery instead of deleting it in
# the EXIT cleanup trap.
cat > "$FAKEBIN/tar" <<'SH'
#!/usr/bin/env bash
[ "${1:-}" = "-xzf" ] && exit 97
exec /usr/bin/tar "$@"
SH
chmod +x "$FAKEBIN/tar"
out="$(PATH="$FAKEBIN:$PATH" run_selfup run 2>&1)"; rc=$?
ok "artifact restore failure exits 9 and records degraded rollback" \
  '[ "$rc" = 9 ] && grep -q "setup-failed-rollback-degraded" "$STATE/self-update.log"'
ok "degraded rollback retains validated private snapshot" \
  'compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'
# shellcheck disable=SC2034  # retained_snapshot is read via eval inside ok()
retained_snapshot="$(compgen -G "$STATE/self-update-install-rollback.*" | head -1)"
ok "retained recovery snapshot is owner-only" \
  '[ "$(stat -c %a "$retained_snapshot")" = 700 ] && [ "$(stat -c %a "$retained_snapshot/claude.tar.gz")" = 600 ] && [ "$(stat -c %a "$retained_snapshot/codex.tar.gz")" = 600 ]'
ok "retained recovery snapshot carries no Hermes archive (#3137)" \
  '[ ! -e "$retained_snapshot/hermes.tar.gz" ]'
rm -f "$FAKEBIN/tar"
rm -rf "$STATE"/self-update-install-rollback.*

# --- 5) fail-closed preconditions -----------------------------------------------
echo dirty > "$REPO/file.txt"
out="$(run_selfup run 2>&1)"; rc=$?
ok "dirty tree aborts" '[ "$rc" = 4 ] && grep -q "not clean" <<<"$out"'
git -C "$REPO" checkout -q -- file.txt
git -C "$REPO" checkout -q -b feature-x
# Auto-recovery (#1328/#1397) would now fix this shape; pin it off to keep the
# fail-closed abort path itself under test.
out="$(CCC_SELF_UPDATE_AUTO_RECOVER=0 run_selfup run 2>&1)"; rc=$?
ok "non-main branch aborts (auto-recover off)" '[ "$rc" = 4 ] && grep -q "expected .main." <<<"$out"'
git -C "$REPO" checkout -q main

# --- 6) status is read-only ------------------------------------------------------
out="$(run_selfup status)"; rc=$?
ok "status reports repo and services" '[ "$rc" = 0 ] && grep -q "repo: $REPO" <<<"$out" && grep -q "services file:" <<<"$out"'

# --- 7) idle gate: defer restarts while the bridge is serving a request --------
HFILE="$TMP/health.json"
export CCC_SELF_UPDATE_HEALTH_FILE="$HFILE"
# Bring the node fully up-to-date so a *proceed* is a clean exit-0 (no side effects).
git -C "$REPO" fetch -q origin main; git -C "$REPO" reset --hard -q origin/main
# ...including the installed-SHA marker (#1422): a bare reset is exactly the
# hand-pulled shape that now triggers a redeploy, and this section tests the
# idle gate, not the deploy path.
git -C "$REPO" rev-parse HEAD > "$STATE/self-update.installed-sha"
now_iso() { python3 -c "from datetime import datetime,timezone as z;print(datetime.now(z.utc).isoformat().replace('+00:00','Z'))"; }
old_iso() { python3 -c "from datetime import datetime,timezone as z,timedelta as d;print((datetime.now(z.utc)-d(seconds=600)).isoformat().replace('+00:00','Z'))"; }
mk_health() { printf '{"updated_at":"%s","workload":{"active_requests":%s,"oldest_request_age_seconds":%s}}' "$1" "$2" "$3" > "$HFILE"; }
clr_defer() { rm -f "$STATE/self-update.deferred-since"; }

clr_defer; mk_health "$(now_iso)" 2 45
out="$(run_selfup run 2>&1)"; rc=$?
ok "busy bridge defers (exit 8)" '[ "$rc" = 8 ] && grep -q "bridge busy" <<<"$out"'
ok "defer marker recorded" '[ -f "$STATE/self-update.deferred-since" ]'
ok "defer writes audit log" 'grep -q "deferred reason=bridge-busy" "$STATE/self-update.log"'

clr_defer; mk_health "$(now_iso)" 0 0
out="$(run_selfup run 2>&1)"; rc=$?
ok "idle bridge proceeds" '[ "$rc" = 0 ]'

clr_defer; mk_health "$(old_iso)" 3 45
out="$(run_selfup run 2>&1)"; rc=$?
ok "stale health proceeds (fail-open)" '[ "$rc" = 0 ]'

clr_defer; mk_health "$(now_iso)" 2 45
out="$(run_selfup run --force 2>&1)"; rc=$?
ok "--force bypasses idle gate" '[ "$rc" != 8 ]'

clr_defer; mk_health "$(now_iso)" 1 99999
out="$(run_selfup run 2>&1)"; rc=$?
ok "task older than busy-max proceeds" '[ "$rc" = 0 ]'

# total-deferral cap: continuous busy must not starve updates forever
mk_health "$(now_iso)" 1 60
echo "$(( $(date +%s) - 7200 ))" > "$STATE/self-update.deferred-since"
echo 2 > "$STATE/self-update.deferred-count"
out="$(run_selfup run 2>&1)"; rc=$?
ok "deferral cap exceeded proceeds despite busy" '[ "$rc" = 0 ]'
ok "deferral marker cleared after proceeding" '[ ! -f "$STATE/self-update.deferred-since" ] && [ ! -f "$STATE/self-update.deferred-count" ]'

# #2742: ticks are an hour or more apart, so the cap in seconds alone meant
# "defer once" — the second busy tick always proceeded. The cap now also needs
# CCC_SELF_UPDATE_MIN_DEFER_TICKS (default 2) deferred ticks.
mk_health "$(now_iso)" 1 60
echo "$(( $(date +%s) - 7200 ))" > "$STATE/self-update.deferred-since"
rm -f "$STATE/self-update.deferred-count"; : > "$STATE/self-update.log"
out="$(run_selfup run 2>&1)"; rc=$?
ok "past the time cap but only the first deferred tick: still defers (#2742)" \
  '[ "$rc" = 8 ] && [ "$(cat "$STATE/self-update.deferred-count")" = 1 ] && grep -q "deferred reason=bridge-busy .* deferrals=1" "$STATE/self-update.log"'
out="$(run_selfup run 2>&1)"; rc=$?
ok "second busy tick past the time cap still defers (#2742)" \
  '[ "$rc" = 8 ] && [ "$(cat "$STATE/self-update.deferred-count")" = 2 ]'
out="$(run_selfup run 2>&1)"; rc=$?
ok "third busy tick: the cap forces the run and says how often it deferred (#2742)" \
  '[ "$rc" = 0 ] && grep -q "proceed reason=defer-cap-exceeded waited=[0-9]*s deferrals=2 " "$STATE/self-update.log" && [ ! -f "$STATE/self-update.deferred-count" ]'
# A count without its marker belongs to an older series and starts over.
clr_defer; echo 9 > "$STATE/self-update.deferred-count"
out="$(run_selfup run 2>&1)"; rc=$?
ok "a new deferral series starts counting at one (#2742)" \
  '[ "$rc" = 8 ] && [ "$(cat "$STATE/self-update.deferred-count")" = 1 ]'
# 0 restores the seconds-only cap.
echo "$(( $(date +%s) - 7200 ))" > "$STATE/self-update.deferred-since"; rm -f "$STATE/self-update.deferred-count"
out="$(CCC_SELF_UPDATE_MIN_DEFER_TICKS=0 run_selfup run 2>&1)"; rc=$?
ok "CCC_SELF_UPDATE_MIN_DEFER_TICKS=0 keeps the seconds-only cap (#2742)" '[ "$rc" = 0 ]'
for bad_ticks in -1 01 1.5 abc 21; do
  out="$(CCC_SELF_UPDATE_MIN_DEFER_TICKS="$bad_ticks" run_selfup run 2>&1)"; rc=$?
  ok "invalid deferred-tick floor [$bad_ticks] exits 2 and releases the lock (#2742)" \
    '[ "$rc" = 2 ] && grep -q "CCC_SELF_UPDATE_MIN_DEFER_TICKS.*0..20" <<<"$out" && [ ! -d "$STATE/self-update.lock" ]'
done
out="$(run_selfup status 2>&1)"
ok "status reports the deferral cap and tick floor (#2742)" \
  'grep -q "busy deferral: cap 3600s, at least 2 deferred tick(s)" <<<"$out"'
clr_defer; rm -f "$STATE/self-update.deferred-count"

# Matrix frontend: its health file gates only when ccc-matrix-bridge is allowlisted.
MHFILE="$TMP/matrix-health.json"
export CCC_SELF_UPDATE_MATRIX_HEALTH_FILE="$MHFILE"
mk_health "$(now_iso)" 0 0
printf '{"updated_at":"%s","workload":{"active_requests":1,"oldest_request_age_seconds":30}}' "$(now_iso)" > "$MHFILE"
clr_defer; rm -f "$CLAUDE/self-update.services"
out="$(run_selfup run 2>&1)"; rc=$?
ok "busy matrix ignored when its unit is not allowlisted" '[ "$rc" = 0 ]'
clr_defer; printf '%s\n' 'system:ccc-matrix-bridge.service' > "$CLAUDE/self-update.services"
out="$(run_selfup run 2>&1)"; rc=$?
ok "busy matrix defers when ccc-matrix-bridge is allowlisted" '[ "$rc" = 8 ] && grep -q "bridge busy (matrix active=1" <<<"$out"'
clr_defer; printf '%s\n' 'ccc-matrix-bridge' > "$CLAUDE/self-update.services"
out="$(run_selfup run 2>&1)"; rc=$?
ok "bare allowlisted unit name also gates on matrix" '[ "$rc" = 8 ]'
clr_defer; printf '{"updated_at":"%s","workload":{"active_requests":0,"oldest_request_age_seconds":0}}' "$(now_iso)" > "$MHFILE"
out="$(run_selfup run 2>&1)"; rc=$?
ok "idle matrix proceeds when allowlisted" '[ "$rc" = 0 ]'
clr_defer; rm -f "$MHFILE" "$CLAUDE/self-update.services"
export CCC_SELF_UPDATE_MATRIX_HEALTH_FILE="$TMP/no-such-matrix-health.json"

# hande frontend (#2380): same gate, keyed on ccc-hande-bridge being allowlisted.
HHFILE="$TMP/hande-health.json"
export CCC_SELF_UPDATE_HANDE_HEALTH_FILE="$HHFILE"
mk_health "$(now_iso)" 0 0
printf '{"updated_at":"%s","workload":{"active_requests":1,"oldest_request_age_seconds":30}}' "$(now_iso)" > "$HHFILE"
clr_defer; rm -f "$CLAUDE/self-update.services"
out="$(run_selfup run 2>&1)"; rc=$?
ok "busy hande ignored when its unit is not allowlisted" '[ "$rc" = 0 ]'
clr_defer; printf '%s\n' 'system:ccc-hande-bridge.service' > "$CLAUDE/self-update.services"
out="$(run_selfup run 2>&1)"; rc=$?
ok "busy hande defers when ccc-hande-bridge is allowlisted" '[ "$rc" = 8 ] && grep -q "bridge busy (hande active=1" <<<"$out"'
clr_defer; printf '{"updated_at":"%s","workload":{"active_requests":0,"oldest_request_age_seconds":0}}' "$(now_iso)" > "$HHFILE"
out="$(run_selfup run 2>&1)"; rc=$?
ok "idle hande proceeds when allowlisted" '[ "$rc" = 0 ]'
clr_defer; rm -f "$HHFILE" "$CLAUDE/self-update.services"
export CCC_SELF_UPDATE_HANDE_HEALTH_FILE="$TMP/no-such-hande-health.json"

# A2A worker gate (#2138): an allowlisted a2a-*worker* unit whose cgroup holds a
# handler child besides the worker defers; the worker alone proceeds.
mk_health "$(now_iso)" 0 0
CG="$TMP/cgroup"
export CCC_SELF_UPDATE_CGROUP_ROOT="$CG"
WPROCS="$CG/system.slice/a2a-hermes-worker.service/cgroup.procs"
mkdir -p "$(dirname "$WPROCS")"
sleep 300 & wmain=$!
sleep 0.3
sleep 300 & whandler=$!
sleep 1.2
printf '%s\n' 'hermes-broker' 'a2a-hermes-worker' > "$CLAUDE/self-update.services"
clr_defer; : > "$STATE/self-update.log"; echo "$wmain" > "$WPROCS"
out="$(run_selfup run 2>&1)"; rc=$?
ok "idle a2a worker (worker pid only) proceeds" '[ "$rc" = 0 ]'
clr_defer; printf '%s\n%s\n' "$wmain" "$whandler" > "$WPROCS"
out="$(run_selfup run 2>&1)"; rc=$?
ok "busy a2a worker defers (exit 8)" '[ "$rc" = 8 ] && grep -q "a2a worker busy (unit=a2a-hermes-worker procs=1 oldest=" <<<"$out"'
ok "worker defer writes audit log" 'grep -q "deferred reason=worker-busy unit=a2a-hermes-worker procs=1" "$STATE/self-update.log"'
ok "worker defer records the shared defer marker" '[ -f "$STATE/self-update.deferred-since" ]'
# Order of pids in cgroup.procs must not matter: the oldest pid is the worker.
clr_defer; printf '%s\n%s\n' "$whandler" "$wmain" > "$WPROCS"
out="$(run_selfup run 2>&1)"; rc=$?
ok "worker identified by age, not cgroup.procs order" '[ "$rc" = 8 ]'
clr_defer
out="$(run_selfup run --force 2>&1)"; rc=$?
ok "--force bypasses the worker gate" '[ "$rc" != 8 ]'
clr_defer
out="$(CCC_SELF_UPDATE_BUSY_MAX_SECONDS=1 run_selfup run 2>&1)"; rc=$?
ok "handler older than busy-max proceeds (hung task)" '[ "$rc" = 0 ]'
# A leftover child older than busy-max must not mask a fresh handler.
sleep 300 & wleft=$!
sleep 4.2
sleep 300 & wfresh=$!
clr_defer; printf '%s\n%s\n%s\n' "$wmain" "$wleft" "$wfresh" > "$WPROCS"
out="$(CCC_SELF_UPDATE_BUSY_MAX_SECONDS=4 run_selfup run 2>&1)"; rc=$?
ok "old leftover child does not mask a fresh handler" '[ "$rc" = 8 ] && grep -q "procs=1 " <<<"$out"'
clr_defer; printf '%s\n%s\n' "$wmain" "$wleft" > "$WPROCS"
out="$(CCC_SELF_UPDATE_BUSY_MAX_SECONDS=4 run_selfup run 2>&1)"; rc=$?
ok "old leftover child alone does not defer" '[ "$rc" = 0 ]'
kill "$wleft" "$wfresh" 2>/dev/null; wait "$wleft" "$wfresh" 2>/dev/null
printf '%s\n%s\n' "$wmain" "$whandler" > "$WPROCS"
echo "$(( $(date +%s) - 7200 ))" > "$STATE/self-update.deferred-since"
echo 2 > "$STATE/self-update.deferred-count"
out="$(run_selfup run 2>&1)"; rc=$?
ok "worker deferral cap exceeded proceeds" '[ "$rc" = 0 ] && [ ! -f "$STATE/self-update.deferred-since" ]'
clr_defer; printf '%s\n' 'hermes-broker' > "$CLAUDE/self-update.services"
out="$(run_selfup run 2>&1)"; rc=$?
ok "busy worker ignored when no a2a worker unit is allowlisted" '[ "$rc" = 0 ]'
# A second worker unit under the user manager.
WUSER="$CG/user.slice/user-$(id -u).slice/user@$(id -u).service/app.slice/a2a-hermes-worker-t1.service/cgroup.procs"
mkdir -p "$(dirname "$WUSER")"; printf '%s\n%s\n' "$wmain" "$whandler" > "$WUSER"
clr_defer; printf '%s\n' 'user:a2a-hermes-worker-t1.service' > "$CLAUDE/self-update.services"
out="$(run_selfup run 2>&1)"; rc=$?
ok "busy user-scope a2a worker defers" '[ "$rc" = 8 ] && grep -q "unit=a2a-hermes-worker-t1" <<<"$out"'
# A handler that exited between listing and inspection is not a task.
kill "$whandler" 2>/dev/null; wait "$whandler" 2>/dev/null
clr_defer; printf '%s\n' 'a2a-hermes-worker' > "$CLAUDE/self-update.services"
printf '%s\n%s\n' "$wmain" "$whandler" > "$WPROCS"
out="$(run_selfup run 2>&1)"; rc=$?
ok "exited handler pid does not defer" '[ "$rc" = 0 ]'
clr_defer; rm -f "$WPROCS"
out="$(run_selfup run 2>&1)"; rc=$?
ok "missing worker cgroup fails open" '[ "$rc" = 0 ]'
kill "$wmain" 2>/dev/null; wait "$wmain" 2>/dev/null
clr_defer; rm -rf "$CG" "$CLAUDE/self-update.services"
export CCC_SELF_UPDATE_CGROUP_ROOT="$TMP/no-such-cgroup"

# Back to the hermetic nonexistent health file (never the node's real one).
rm -f "$HFILE"; export CCC_SELF_UPDATE_HEALTH_FILE="$TMP/no-such-health.json"

# --- 8) #1060: terminal precondition aborts notify the owner ------------------
# A stalled node is invisible without these: the log is local, so before #1060
# the only detector was a human running a fleet-wide probe by hand.
spool_text() { cat "$TMP/spool"/*SelfUpdate*.json 2>/dev/null | jq -r .text 2>/dev/null; }
spool_dedup() { cat "$TMP/spool"/*SelfUpdate*.json 2>/dev/null | jq -r .dedup 2>/dev/null; }

rm -f "$TMP/spool"/*.json
git -C "$REPO" checkout -q -b sidetrack
out="$(CCC_SELF_UPDATE_AUTO_RECOVER=0 run_selfup run 2>&1)"; rc=$?
ok "wrong-branch exits 4 (auto-recover off)" '[ "$rc" = 4 ]'
ok "wrong-branch notifies" 'spool_text | qgrep "self-update 정지" && spool_text | qgrep "sidetrack"'
ok "wrong-branch dedup keys on reason, not SHA" 'spool_dedup | qgrep -x "SelfUpdate:stalled-wrong-branch"'
# The abort line used to record only reason= and repo=, so a later reader could
# not tell a stray feature branch from a misconfigured branch setting (#1328).
ok "wrong-branch abort logs the offending branch and the expected one" \
  'grep -q "abort reason=wrong-branch .*branch=sidetrack expected=main" "$STATE/self-update.log"'
git -C "$REPO" checkout -q main
git -C "$REPO" branch -qD sidetrack

rm -f "$TMP/spool"/*.json
echo dirt > "$REPO/dirt.txt"
out="$(run_selfup run 2>&1)"; rc=$?
ok "dirty-tree exits 4" '[ "$rc" = 4 ]'
ok "dirty-tree notifies" 'spool_dedup | qgrep -x "SelfUpdate:stalled-dirty-tree"'
rm -f "$REPO/dirt.txt"

rm -f "$TMP/spool"/*.json
out="$(REPO_OVERRIDE="$TMP/not-a-repo" run_selfup run 2>&1)"; rc=$?
ok "no-repo exits 4" '[ "$rc" = 4 ]'
ok "no-repo notifies" 'spool_dedup | qgrep -x "SelfUpdate:stalled-no-repo"'

# fetch failure is transient: it must stay quiet until it has burned consecutive
# scheduled ticks, then alert.
rm -f "$TMP/spool"/*.json "$STATE/self-update.fetch-failures"
git -C "$REPO" remote set-url origin "$TMP/gone.git"
out="$(run_selfup run 2>&1)"; rc=$?
ok "fetch-failed exits 5" '[ "$rc" = 5 ]'
ok "first fetch failure stays quiet" '[ -z "$(spool_text)" ]'
ok "first fetch failure counted" '[ "$(cat "$STATE/self-update.fetch-failures")" = 1 ]'
out="$(run_selfup run 2>&1)"; rc=$?
ok "second consecutive fetch failure notifies" 'spool_dedup | qgrep -x "SelfUpdate:stalled-fetch-failed"'
git -C "$REPO" remote set-url origin "$ORIGIN"
rm -f "$TMP/spool"/*.json
out="$(run_selfup run 2>&1)"; rc=$?
ok "successful fetch clears the failure counter" '[ ! -f "$STATE/self-update.fetch-failures" ]'

# The deferral path is NOT terminal — it self-heals next tick and must stay quiet.
rm -f "$TMP/spool"/*.json
export CCC_SELF_UPDATE_HEALTH_FILE="$HFILE"; clr_defer; mk_health "$(now_iso)" 2 45
out="$(run_selfup run 2>&1)"; rc=$?
ok "busy deferral still exits 8" '[ "$rc" = 8 ]'
ok "busy deferral does not notify" '[ -z "$(spool_text)" ]'
rm -f "$HFILE"; export CCC_SELF_UPDATE_HEALTH_FILE="$TMP/no-such-health.json"

# Restore the succeeding stub setup.sh (section 4 replaced it with `exit 1`).
cat > "$TMP/seed/setup.sh" <<'SH'
#!/usr/bin/env bash
echo "setup ran at $(git rev-parse --short HEAD)" >> "${SETUP_MARKER:?}"
SH

# --- 8b) #1961: worktrees INSIDE the managed checkout defer ------------------
# A fleet node, 2026-09-24: four Agent(isolation: worktree) trees under
# <checkout>/.claude/worktrees vanished after a tick fast-forwarded the live
# checkout. The run must DEFER (exit 8) without touching the tree whenever a
# linked worktree lies inside the checkout or .claude/worktrees is non-empty —
# including one hidden from `git status` by .git/info/exclude. Linked
# worktrees OUTSIDE the checkout (~/dev/<slug>, a Matrix runtime source tree)
# are normal across the fleet: they must never defer or notify.
[ -f "$CLAUDE/self-update.services" ] && cp "$CLAUDE/self-update.services" "$TMP/services.pre1961"
printf '%s\n' 'hermes-broker' > "$CLAUDE/self-update.services"
cp "$REPO/.git/info/exclude" "$TMP/exclude.pre1961" 2>/dev/null || : > "$TMP/exclude.pre1961"
printf '%s\n' '.claude/worktrees/' '/wt-inside/' > "$REPO/.git/info/exclude"
echo wt-gate > "$TMP/seed/wt-gate.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm wt-gate && git -C "$TMP/seed" push -q origin main
# shellcheck disable=SC2034  # read via eval inside ok()
wt_before="$(git -C "$REPO" rev-parse HEAD)"
touch "$SETUP_MARKER"
wt_setup_lines="$(wc -l < "$SETUP_MARKER")"
wt_untouched() { # HEAD, setup marker and service restarts all unchanged
  [ "$(git -C "$REPO" rev-parse HEAD)" = "$wt_before" ] \
    && [ "$(wc -l < "$SETUP_MARKER")" = "$wt_setup_lines" ] \
    && [ ! -s "$TMP/systemctl.calls" ]
}
wt_reset() { : > "$TMP/systemctl.calls"; rm -f "$TMP/spool"/*.json; : > "$STATE/self-update.log"; }
wt_notified() { jq -r .dedup "$TMP/spool"/*SelfUpdate*.json 2>/dev/null | qgrep -x "SelfUpdate:deferred-worktrees"; }

# (1) a linked worktree INSIDE the checkout (not under .claude/worktrees).
git -C "$REPO" worktree add -q -b wt-gate-in "$REPO/wt-inside" HEAD
echo wip > "$REPO/wt-inside/wip.txt"
wt_reset
out="$(run_selfup run 2>&1)"; rc=$?
ok "#1961 in-checkout linked worktree defers (rc 8)" '[ "$rc" = 8 ] && grep -q "deferring" <<<"$out"'
ok "#1961 defer message names the in-checkout path" 'grep -qF "$REPO/wt-inside" <<<"$out"'
ok "#1961 in-checkout defer touches nothing" 'wt_untouched && [ -f "$REPO/wt-inside/wip.txt" ]'
ok "#1961 defer is logged with reason and path" \
  'grep "deferred reason=in-checkout-worktrees" "$STATE/self-update.log" | qgrep -F "$REPO/wt-inside"'
ok "#1961 defer notifies the owner with the path" \
  'wt_notified && jq -r .text "$TMP/spool"/*SelfUpdate*.json | qgrep -F "$REPO/wt-inside"'
out="$(run_selfup run --force 2>&1)"; rc=$?
ok "#1961 --force does not bypass the worktree defer" '[ "$rc" = 8 ] && wt_untouched && [ -f "$REPO/wt-inside/wip.txt" ]'
git -C "$REPO" worktree remove --force "$REPO/wt-inside"
git -C "$REPO" branch -qD wt-gate-in

# (1b) added through a symlink that lives OUTSIDE but resolves INSIDE: real
# paths are compared, so it still defers.
ln -s "$REPO" "$TMP/repo-link"
git -C "$REPO" worktree add -q --detach "$TMP/repo-link/wt-inside" HEAD
wt_reset
out="$(run_selfup run 2>&1)"; rc=$?
ok "#1961 symlinked path resolving inside the checkout defers" '[ "$rc" = 8 ] && wt_untouched'
git -C "$REPO" worktree remove --force "$REPO/wt-inside" 2>/dev/null || git -C "$REPO" worktree remove --force "$TMP/repo-link/wt-inside"
rm -f "$TMP/repo-link"

# (1c) a failed worktree listing cannot prove the checkout is safe: defer.
mkdir -p "$TMP/gitfail"
printf '#!/usr/bin/env bash\ncase " $* " in *" worktree list "*) exit 1 ;; esac\nexec %q "$@"\n' "$(command -v git)" > "$TMP/gitfail/git"
chmod +x "$TMP/gitfail/git"
wt_reset
out="$(PATH="$TMP/gitfail:$PATH" run_selfup run 2>&1)"; rc=$?
ok "#1961 failed worktree listing defers (rc 8) and touches nothing" \
  '[ "$rc" = 8 ] && grep -q "cannot list worktrees" <<<"$out" && grep -q "deferred reason=worktree-list-failed" "$STATE/self-update.log" && wt_untouched'
rm -rf "$TMP/gitfail"

# (2) an excluded .claude/worktrees/x holding files (invisible to git status).
mkdir -p "$REPO/.claude/worktrees/x/sub"
echo agent-work > "$REPO/.claude/worktrees/x/sub/wip.txt"
ok "#1961 fixture: excluded agent dir is invisible to git status" '[ -z "$(git -C "$REPO" status --porcelain)" ]'
wt_reset
out="$(run_selfup run 2>&1)"; rc=$?
ok "#1961 excluded .claude/worktrees/x defers (rc 8)" '[ "$rc" = 8 ] && wt_notified'
ok "#1961 defer message names the agent worktree dir" 'grep -qF "$REPO/.claude/worktrees/x" <<<"$out"'
ok "#1961 agent-dir defer touches nothing" 'wt_untouched && [ "$(cat "$REPO/.claude/worktrees/x/sub/wip.txt")" = agent-work ]'
# A real agent worktree there is both a linked worktree and a dir entry: listed once.
git -C "$REPO" worktree add -q --detach "$REPO/.claude/worktrees/agent-1" HEAD
out="$(run_selfup run 2>&1)"; rc=$?
ok "#1961 in-tree agent worktree defers and is named once" \
  '[ "$rc" = 8 ] && [ "$(grep -cF "$REPO/.claude/worktrees/agent-1" <<<"$out")" = 1 ] && wt_untouched'
git -C "$REPO" worktree remove --force "$REPO/.claude/worktrees/agent-1"
rm -rf "$REPO/.claude/worktrees/x"

# (3) external linked worktrees only (a ~/dev/<slug> dev tree, a Matrix-style
# runtime source tree, and a sibling whose name merely shares the checkout's
# prefix) + an EMPTY .claude/worktrees + a stale prunable entry: proceeds,
# no notification, one count-only log line.
git -C "$REPO" worktree add -q -b wt-gate-dev "$TMP/home/dev/x" HEAD
echo wip > "$TMP/home/dev/x/wip.txt"
git -C "$REPO" worktree add -q --detach "$TMP/home/.local/share/ccc-matrix/source" HEAD
git -C "$REPO" worktree add -q --detach "${REPO}-sibling" HEAD
git -C "$REPO" worktree add -q --detach "$TMP/gone-wt" HEAD
rm -rf "$TMP/gone-wt"
wt_reset
out="$(run_selfup run 2>&1)"; rc=$?
ok "#1961 external worktrees + empty agent dir: update proceeds (rc 0)" \
  '[ "$rc" = 0 ] && [ "$(git -C "$REPO" rev-parse HEAD)" = "$(git -C "$TMP/seed" rev-parse HEAD)" ] && [ "$(wc -l < "$SETUP_MARKER")" -gt "$wt_setup_lines" ]'
ok "#1961 external worktrees are never notified" '! wt_notified && ! grep -q "deferring" <<<"$out"'
ok "#1961 external worktrees logged once, count only, no paths" \
  '[ "$(grep -c "external-worktrees=" "$STATE/self-update.log")" = 1 ] && grep -q "worktree-gate ok external-worktrees=3" "$STATE/self-update.log" && ! grep -qF "$TMP/home" "$STATE/self-update.log"'
ok "#1961 external worktree content untouched" '[ -f "$TMP/home/dev/x/wip.txt" ]'
for w in "$TMP/home/dev/x" "$TMP/home/.local/share/ccc-matrix/source" "${REPO}-sibling"; do
  git -C "$REPO" worktree remove --force "$w"
done
git -C "$REPO" branch -qD wt-gate-dev
git -C "$REPO" worktree prune

# (4) fully clean checkout: proceeds and logs no worktree line.
echo wt-gate2 > "$TMP/seed/wt-gate.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm wt-gate2 && git -C "$TMP/seed" push -q origin main
rm -rf "$REPO/.claude"
wt_reset
out="$(run_selfup run 2>&1)"; rc=$?
ok "#1961 clean checkout updates (rc 0) without worktree log noise" \
  '[ "$rc" = 0 ] && [ "$(git -C "$REPO" rev-parse HEAD)" = "$(git -C "$TMP/seed" rev-parse HEAD)" ] && ! grep -q "worktree" "$STATE/self-update.log" && ! wt_notified'
cp "$TMP/exclude.pre1961" "$REPO/.git/info/exclude"
if [ -f "$TMP/services.pre1961" ]; then cp "$TMP/services.pre1961" "$CLAUDE/self-update.services"; else rm -f "$CLAUDE/self-update.services"; fi

# --- #1328: conditional auto-recovery from a wrong-branch stall ----------------
# Safe shape (validated by the yukson 2026-08-27 recovery): stray branch fully
# pushed to origin + clean tree — switching back to main cannot lose anything.
# Every other wrong-branch shape must stay fail-closed.
# This section performs real update runs, so give them the working allowlist
# (section 3 left 'bad-unit', #971 left external restart/health commands) and
# the update path stays clean end-to-end.
printf '%s\n' 'hermes-broker' 'a2a-worker' > "$CLAUDE/self-update.services"
rm -f "$CLAUDE/self-update.restart-cmd" "$CLAUDE/self-update.health-cmd" \
      "$TMP/restart-should-not-run" "$TMP/runtime-healthy"

# (1) recoverable: fully pushed stray branch, clean tree -> back on main, update flows.
rm -f "$TMP/spool"/*.json
git -C "$REPO" checkout -q -b auto-recover-me
git -C "$REPO" push -q origin auto-recover-me
echo recover > "$TMP/seed/file.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm six && git -C "$TMP/seed" push -q origin main
out="$(run_selfup run 2>&1)"; rc=$?
ok "fully-pushed stray branch auto-recovers (rc 0)" '[ "$rc" = 0 ]'
ok "recovery switched back to main" '[ "$(git -C "$REPO" symbolic-ref --short HEAD)" = "main" ]'
ok "recovery kept the update flowing (ff to origin/main)" \
  '[ "$(git -C "$REPO" rev-parse HEAD)" = "$(git -C "$TMP/seed" rev-parse HEAD)" ]'
ok "recovery logged with the stray branch name (kind=pushed)" \
  'grep -q "recover reason=wrong-branch from=auto-recover-me kind=pushed" "$STATE/self-update.log"'
ok "recovery notified the owner" 'grep -rh "자동 복구" "$TMP/spool" >/dev/null 2>&1'
ok "recovery leaves the stray branch ref in place (no destructive cleanup)" \
  'git -C "$REPO" rev-parse --verify --quiet refs/heads/auto-recover-me >/dev/null'

# (2) unpushed stray branch, clean tree (#1397 C): recover, but pin the local-only
# history first. The branch ref survives the switch; refs/ccc-stray/ survives
# even a later branch -D.
rm -f "$TMP/spool"/*.json
git -C "$REPO" checkout -q -b unpushed-work
echo local-only > "$REPO/wip.txt"
git -C "$REPO" add wip.txt && git -C "$REPO" commit -qm wip
# shellcheck disable=SC2034  # wip_sha is read via eval inside ok()
wip_sha="$(git -C "$REPO" rev-parse HEAD)"
out="$(run_selfup run 2>&1)"; rc=$?
ok "unpushed stray branch with clean tree recovers (rc 0)" '[ "$rc" = 0 ]'
ok "unpushed recovery switched back to main" '[ "$(git -C "$REPO" symbolic-ref --short HEAD)" = "main" ]'
ok "unpushed recovery keeps the branch ref and its commit" \
  '[ "$(git -C "$REPO" rev-parse refs/heads/unpushed-work)" = "$wip_sha" ] && git -C "$REPO" cat-file -e "$wip_sha:wip.txt"'
ok "unpushed recovery pins the stray HEAD under refs/ccc-stray/<branch>/" \
  '[ "$(git -C "$REPO" for-each-ref --format="%(objectname)" "refs/ccc-stray/unpushed-work/" | head -1)" = "$wip_sha" ]'
ok "unpushed recovery is logged as kind=unpushed" \
  'grep -q "recover reason=wrong-branch from=unpushed-work kind=unpushed" "$STATE/self-update.log"'
ok "unpushed recovery notice names the preserved refs" 'grep -rh "refs/ccc-stray/unpushed-work" "$TMP/spool" >/dev/null 2>&1'
git -C "$REPO" branch -qD unpushed-work
ok "after branch -D the pinned ref still reaches the commit" 'git -C "$REPO" cat-file -e "$wip_sha:wip.txt"'
git -C "$REPO" for-each-ref --format="%(refname)" "refs/ccc-stray/" | while read -r r; do git -C "$REPO" update-ref -d "$r"; done

# (3) dirty tree on a pushed stray branch: unknown local state -> fail-closed.
rm -f "$TMP/spool"/*.json
git -C "$REPO" checkout -q -b dirty-stray
git -C "$REPO" push -q origin dirty-stray
echo mess > "$REPO/file.txt"
out="$(run_selfup run 2>&1)"; rc=$?
ok "dirty tree on pushed stray branch stays fail-closed (rc 4)" '[ "$rc" = 4 ]'
ok "dirty stray branch still checked out" '[ "$(git -C "$REPO" symbolic-ref --short HEAD)" = "dirty-stray" ]'
git -C "$REPO" checkout -q -- file.txt
git -C "$REPO" checkout -q main
git -C "$REPO" branch -qD dirty-stray

# (4) main held by a linked worktree: git refuses the double checkout -> fail-closed.
git -C "$REPO" checkout -q -b stray-wt
git -C "$REPO" push -q origin stray-wt
git -C "$REPO" worktree add -q "$TMP/held-main" main
out="$(run_selfup run 2>&1)"; rc=$?
ok "main held by a linked worktree keeps fail-closed (rc 4)" '[ "$rc" = 4 ]'
ok "worktree-held main leaves the stray branch checked out" \
  '[ "$(git -C "$REPO" symbolic-ref --short HEAD)" = "stray-wt" ]'
git -C "$REPO" worktree remove --force "$TMP/held-main"
git -C "$REPO" checkout -q main
git -C "$REPO" branch -qD stray-wt

# (5) operator kill-switch restores the unconditional fail-closed abort.
rm -f "$TMP/spool"/*.json
git -C "$REPO" checkout -q -b switch-off
git -C "$REPO" push -q origin switch-off
out="$(CCC_SELF_UPDATE_AUTO_RECOVER=0 run_selfup run 2>&1)"; rc=$?
ok "CCC_SELF_UPDATE_AUTO_RECOVER=0 keeps fail-closed abort (rc 4)" '[ "$rc" = 4 ]'
ok "kill-switch abort notifies as stalled" 'spool_dedup | qgrep -x "SelfUpdate:stalled-wrong-branch"'
git -C "$REPO" checkout -q main
git -C "$REPO" branch -qD switch-off

# (6) #1950: a post-checkout hook that exits nonzero (Termux: a /usr/bin/env
# hook git cannot exec) makes a COMPLETED switch report failure. Recovery must
# judge by where HEAD landed, not by checkout's exit status.
rm -f "$TMP/spool"/*.json
git -C "$REPO" checkout -q -b hook-fails
git -C "$REPO" push -q origin hook-fails
printf '#!%s\nexit 1\n' "$(command -v sh)" > "$REPO/.git/hooks/post-checkout"
chmod 755 "$REPO/.git/hooks/post-checkout"
out="$(run_selfup run 2>&1)"; rc=$?
ok "failing post-checkout hook does not defeat stray-branch recovery (rc 0)" '[ "$rc" = 0 ]'
ok "failing-hook recovery landed on main" '[ "$(git -C "$REPO" symbolic-ref --short HEAD)" = "main" ]'
ok "failing-hook recovery logged as kind=pushed" \
  'grep -q "recover reason=wrong-branch from=hook-fails kind=pushed" "$STATE/self-update.log"'
rm -f "$REPO/.git/hooks/post-checkout"
git -C "$REPO" checkout -q main
git -C "$REPO" branch -qD hook-fails

# --- #1081 phase 2: installer re-apply on gen drift --------------------------
# Plant the real gen-stamp lib + a stub installer in the fixture repo so
# self-update can recompute stamps and invoke a hermetic --apply.
mkdir -p "$TMP/seed/scripts/lib"
cp "$HERE/lib/installer-gen-stamp.sh" "$TMP/seed/scripts/lib/"
cat > "$TMP/seed/scripts/install-fake-cron.sh" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=/dev/null
. "$ROOT/scripts/lib/installer-gen-stamp.sh"
GEN="$(ccc_installer_gen_stamp "$ROOT/scripts/install-fake-cron.sh")"
MARKER="# ccc-node:fake"
CRONTAB="${CCC_CRONTAB_CMD:-crontab}"
APPLY=0; REMOVE=0
for a in "$@"; do
  case "$a" in --apply) APPLY=1 ;; --remove) REMOVE=1 ;; esac
done
[ "$APPLY" = 1 ] || exit 0
: >> "${CCC_TEST_REAPPLY_MARKER:?}"
[ -z "${CCC_TEST_REAPPLY_FAIL:-}" ] || exit 1
current="$("$CRONTAB" -l 2>/dev/null || true)"
without="$(printf '%s\n' "$current" | grep -vF "$MARKER" || true)"
if [ "$REMOVE" = 1 ]; then
  printf '%s\n' "$without" | "$CRONTAB" -
else
  printf '%s\n%s\n' "$without" "* * * * * echo fake $MARKER gen=$GEN" | "$CRONTAB" -
fi
SH
chmod +x "$TMP/seed/scripts/install-fake-cron.sh"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm reapply-plant && git -C "$TMP/seed" push -q origin main
# shellcheck source=/dev/null
. "$HERE/lib/installer-gen-stamp.sh"
fake_gen="$(ccc_installer_gen_stamp "$TMP/seed/scripts/install-fake-cron.sh")"

# matching gen: no replay
printf '%s\n' 'hermes-broker' > "$CLAUDE/self-update.services"
export CCC_TEST_REAPPLY_MARKER="$TMP/reapplied.marker"
rm -f "$CCC_TEST_REAPPLY_MARKER" "$TMP/spool"/*.json
printf '%s\n' '0 4 * * * echo keepme' > "$FAKE_CRON"
jq -nc --arg gen "$fake_gen" \
  '{schema:"ccc.install-record.v1",installer:"scripts/install-fake-cron.sh",marker:"# ccc-node:fake",gen:$gen,argv:["--apply"],applied_at:"2026-01-01T00:00:00Z"}' \
  > "$STATE/install-fake-cron.json"
out="$(run_selfup run)"; rc=$?
ok "matching gen does not re-apply" '[ "$rc" = 0 ] && [ ! -f "$CCC_TEST_REAPPLY_MARKER" ]'
ok "matching-gen tick leaves unrelated crontab lines alone" 'grep -qF "echo keepme" "$FAKE_CRON"'

# drifted gen: replay + stamp + notify
echo drift-reapply > "$TMP/seed/file.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm reapply-drift && git -C "$TMP/seed" push -q origin main
rm -f "$CCC_TEST_REAPPLY_MARKER" "$TMP/spool"/*.json
jq -nc '{schema:"ccc.install-record.v1",installer:"scripts/install-fake-cron.sh",marker:"# ccc-node:fake",gen:"h_000000000000",argv:["--apply"],applied_at:"2026-01-01T00:00:00Z"}' \
  > "$STATE/install-fake-cron.json"
out="$(run_selfup run)"; rc=$?
ok "drifted gen re-applies and exits 0" '[ "$rc" = 0 ] && [ -f "$CCC_TEST_REAPPLY_MARKER" ]'
ok "re-apply stamps the current gen onto the managed line" 'grep -qF "# ccc-node:fake gen=$fake_gen" "$FAKE_CRON"'
ok "re-apply preserves unrelated crontab lines" 'grep -qF "echo keepme" "$FAKE_CRON"'
ok "re-apply is mentioned in the success notify" 'grep -rh "cron 재적용" "$TMP/spool" >/dev/null 2>&1'

# HOME-less launcher (#2275): systemd-run hands the script no HOME; the installer
# it re-applies must still see one (install-nunchi.sh died on `$HOME` under set -u).
cat > "$TMP/seed/scripts/install-fake-home.sh" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=/dev/null
. "$ROOT/scripts/lib/installer-gen-stamp.sh"
GEN="$(ccc_installer_gen_stamp "$ROOT/scripts/install-fake-home.sh")"
MARKER="# ccc-node:fakehome"
CRONTAB="${CCC_CRONTAB_CMD:-crontab}"
printf '%s\n' "$HOME" > "${CCC_TEST_HOME_MARKER:?}"
current="$("$CRONTAB" -l 2>/dev/null || true)"
without="$(printf '%s\n' "$current" | grep -vF "$MARKER" || true)"
printf '%s\n%s\n' "$without" "0 5 * * * echo fakehome $MARKER gen=$GEN" | "$CRONTAB" -
SH
chmod +x "$TMP/seed/scripts/install-fake-home.sh"
echo home-reapply > "$TMP/seed/file.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm reapply-home && git -C "$TMP/seed" push -q origin main
export CCC_TEST_HOME_MARKER="$TMP/home.marker"
rm -f "$CCC_TEST_HOME_MARKER" "$TMP/spool"/*.json
jq -nc '{schema:"ccc.install-record.v1",installer:"scripts/install-fake-home.sh",marker:"# ccc-node:fakehome",gen:"h_000000000000",argv:[],applied_at:"2026-01-01T00:00:00Z"}' \
  > "$STATE/install-fake-home.json"
out="$( (unset HOME; run_selfup run) 2>&1)"; rc=$?
ok "a HOME-less launcher still completes the tick (#2275)" '[ "$rc" = 0 ] && ! grep -q "unbound variable" <<<"$out"'
ok "the re-applied installer inherits a derived HOME (#2275)" \
  '[ -s "$CCC_TEST_HOME_MARKER" ] && [ "$(cat "$CCC_TEST_HOME_MARKER")" != "~" ] && [ "$(cat "$CCC_TEST_HOME_MARKER")" = "$(printf "%s" ~)" ]'
rm -f "$STATE/install-fake-home.json"

# kill-switch file
echo noswitch > "$TMP/seed/file.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm reapply-killfile && git -C "$TMP/seed" push -q origin main
: > "$CLAUDE/self-update.no-reapply"
rm -f "$CCC_TEST_REAPPLY_MARKER" "$TMP/spool"/*.json
jq -nc '{schema:"ccc.install-record.v1",installer:"scripts/install-fake-cron.sh",marker:"# ccc-node:fake",gen:"h_000000000000",argv:["--apply"],applied_at:"2026-01-01T00:00:00Z"}' \
  > "$STATE/install-fake-cron.json"
out="$(run_selfup run)"; rc=$?
ok "operator no-reapply file skips replay" '[ "$rc" = 0 ] && [ ! -f "$CCC_TEST_REAPPLY_MARKER" ]'
rm -f "$CLAUDE/self-update.no-reapply"

# env kill-switch
echo noenv > "$TMP/seed/file.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm reapply-killenv && git -C "$TMP/seed" push -q origin main
rm -f "$CCC_TEST_REAPPLY_MARKER"
out="$(CCC_SELF_UPDATE_REAPPLY=0 run_selfup run)"; rc=$?
ok "CCC_SELF_UPDATE_REAPPLY=0 skips replay" '[ "$rc" = 0 ] && [ ! -f "$CCC_TEST_REAPPLY_MARKER" ]'

# replay failure restores crontab
echo failre > "$TMP/seed/file.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm reapply-fail && git -C "$TMP/seed" push -q origin main
printf '%s\n' '0 4 * * * echo keepme' > "$FAKE_CRON"
rm -f "$CCC_TEST_REAPPLY_MARKER" "$TMP/spool"/*.json
jq -nc '{schema:"ccc.install-record.v1",installer:"scripts/install-fake-cron.sh",marker:"# ccc-node:fake",gen:"h_000000000000",argv:["--apply"],applied_at:"2026-01-01T00:00:00Z"}' \
  > "$STATE/install-fake-cron.json"
out="$(CCC_TEST_REAPPLY_FAIL=1 run_selfup run 2>&1)"; rc=$?
ok "failed re-apply exits 12" '[ "$rc" = 12 ]'
ok "failed re-apply restores the pre-reapply crontab" 'grep -qF "echo keepme" "$FAKE_CRON" && ! grep -qF "ccc-node:fake" "$FAKE_CRON"'
ok "failed re-apply notifies" 'grep -rh "cron 재적용 실패" "$TMP/spool" >/dev/null 2>&1'
# Fixture-operator reconciliation for the pending-activation evidence (#1527)
# the aborted re-apply left behind: later sections test the reconciled
# steady state, so resolve the record the way an operator would.
rm -f "$STATE/self-update.pending-activation.json"

# --- 9) installed-SHA marker (#1422) ------------------------------------------
# 9a) Clean legacy bootstrap has no unresolved recovery evidence. Explicit
# fixture-operator reconciliation removes snapshots from prior failure cases.
rm -rf "$STATE"/self-update-install-rollback.*
# Marker absent on an up-to-date tick: adopt HEAD silently, no setup.
rm -f "$STATE/install-fake-cron.json" "$STATE/self-update.installed-sha" "$SETUP_MARKER" "$TMP/systemctl.calls"
out="$(run_selfup run 2>&1)"; rc=$?
ok "marker-absent tick stays up-to-date" '[ "$rc" = 0 ] && grep -q "already up to date" <<<"$out" && [ ! -f "$SETUP_MARKER" ]'
ok "marker-absent tick adopts HEAD as installed" '[ "$(cat "$STATE/self-update.installed-sha")" = "$(git -C "$REPO" rev-parse HEAD)" ]'
# 9b) another agent git-pulls the checkout by hand: HEAD == origin, but the
#     installed marker lags → the tick must run setup instead of "up-to-date".
echo drift > "$TMP/seed/drift.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm hand-pull && git -C "$TMP/seed" push -q origin main
git -C "$REPO" pull -q --ff-only origin main
# shellcheck disable=SC2034  # LAGGING is read via eval inside ok()
LAGGING="$(cat "$STATE/self-update.installed-sha")"
# Opt-in managed deployments refuse drift before fetch, setup or restart.
# shellcheck disable=SC2034
DRIFT_HEAD="$(git -C "$REPO" rev-parse HEAD)"
: > "$TMP/systemctl.calls"
out="$(CCC_SELF_UPDATE_REQUIRE_MARKER_MATCH=1 run_selfup run --force 2>&1)"; rc=$?
ok "strict marker mismatch fails closed even with force" '[ "$rc" = 4 ] && [ "$(git -C "$REPO" rev-parse HEAD)" = "$DRIFT_HEAD" ] && [ ! -f "$SETUP_MARKER" ] && [ ! -s "$TMP/systemctl.calls" ]'
rm -f "$STATE/self-update.installed-sha"
out="$(CCC_SELF_UPDATE_REQUIRE_MARKER_MATCH=1 run_selfup run 2>&1)"; rc=$?
ok "strict missing marker is not silently adopted" '[ "$rc" = 4 ] && [ ! -e "$STATE/self-update.installed-sha" ]'
printf '%s\n' "$LAGGING" > "$STATE/self-update.installed-sha"
# Reproduce setup failure after an independently advanced checkout. The marker
# must not become the source rollback target; preserve the real pre-run source
# and actual pre-run installed artifact snapshot, even with a stale marker.
printf '%s\n' 'pre-run artifact' > "$CLAUDE/CLAUDE.md"
printf '%s\n' 'ccc-telegram-bridge.service' > "$CLAUDE/self-update.services"
printf '%s\n' 'CLAUDE_PROCESS_TIMEOUT=3600' > "$REPO/bridge/.env"
out="$(run_selfup run 2>&1)"; rc=$?
ok "drift preflight failure keeps actual pre-run checkout" '[ "$rc" = 6 ] && [ "$(git -C "$REPO" rev-parse HEAD)" = "$DRIFT_HEAD" ]'
ok "drift failure restores actual artifacts and preserves stale marker" 'grep -qx "pre-run artifact" "$CLAUDE/CLAUDE.md" && [ "$(cat "$STATE/self-update.installed-sha")" = "$LAGGING" ] && [ ! -s "$TMP/systemctl.calls" ]'
rm -f "$REPO/bridge/.env"
printf '%s\n' 'hermes-broker' > "$CLAUDE/self-update.services"
out="$(run_selfup run 2>&1)"; rc=$?
ok "hand-pulled checkout exits 0" '[ "$rc" = 0 ]'
ok "hand-pulled checkout re-runs setup" '[ -f "$SETUP_MARKER" ] && grep -q "$(git -C "$REPO" rev-parse --short HEAD)" "$SETUP_MARKER"'
ok "hand-pulled checkout logs install-drift" 'grep -q "install-drift installed=$LAGGING checkout=$(git -C "$REPO" rev-parse HEAD)" "$STATE/self-update.log"'
ok "hand-pulled checkout restarts allowlisted services" 'grep -q "restart hermes-broker" "$TMP/systemctl.calls"'
ok "marker advances to HEAD after setup" '[ "$(cat "$STATE/self-update.installed-sha")" = "$(git -C "$REPO" rev-parse HEAD)" ]'
rm -f "$SETUP_MARKER"
out="$(run_selfup run 2>&1)"; rc=$?
ok "following tick is up-to-date again" '[ "$rc" = 0 ] && grep -q "already up to date" <<<"$out" && [ ! -f "$SETUP_MARKER" ]'

# --- 10) checkout owner guard (#1426) -----------------------------------------
# gongmyoung shape: the checkout belongs to the runtime user, but a root ssh
# session ran the tick. The `stat` stub reports a foreign owner only for the
# fixture repo's .git, and only while CCC_TEST_FAKE_REPO_OWNER is set.
cat > "$FAKEBIN/stat" <<SH
#!/usr/bin/env bash
if [ -n "\${CCC_TEST_FAKE_REPO_OWNER:-}" ]; then
  for a in "\$@"; do [ "\$a" = "$REPO/.git" ] && { echo "\$CCC_TEST_FAKE_REPO_OWNER"; exit 0; }; done
fi
exec /usr/bin/stat "\$@"
SH
chmod +x "$FAKEBIN/stat"
rm -f "$SETUP_MARKER" "$TMP/spool"/*.json
echo owner > "$TMP/seed/owner.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm owner && git -C "$TMP/seed" push -q origin main
out="$(CCC_TEST_FAKE_REPO_OWNER=65534 run_selfup run 2>&1)"; rc=$?
ok "foreign-owned checkout aborts (exit 4)" '[ "$rc" = 4 ] && grep -q "owned by uid 65534" <<<"$out"'
ok "foreign-owned checkout does not pull or run setup" '[ ! -f "$SETUP_MARKER" ] && [ "$(git -C "$REPO" rev-parse HEAD)" != "$(git -C "$TMP/seed" rev-parse HEAD)" ]'
ok "foreign-owned checkout logs owner-mismatch with uids" 'grep -q "abort reason=owner-mismatch .*owner=65534 euid=$(id -u)" "$STATE/self-update.log"'
ok "foreign-owned checkout notifies" 'grep -rh "소유" "$TMP/spool" >/dev/null 2>&1'
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(CCC_TEST_FAKE_REPO_OWNER=65534 CCC_SELF_UPDATE_ALLOW_OWNER_MISMATCH=1 run_selfup run 2>&1)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "explicit override proceeds" '[ "$rc" = 0 ] && [ -f "$SETUP_MARKER" ]'
rm -f "$FAKEBIN/stat"

# --- 11) pending-activation evidence (#1527) -----------------------------------
# The installed-SHA marker commits the INSTALLED generation before restarts, so
# a failed activation (the issue's exit-6 restart-cmd refusal while the OLD
# runtime keeps serving healthy) used to make the next ordinary unchanged tick
# report "already up to date" from health alone. The pending-activation record
# must turn that second tick into an explicit incomplete-activation report
# (exit 14) — without retrying, replaying or restarting anything on its own.
PENDING="$STATE/self-update.pending-activation.json"
rm -f "$PENDING" "$PENDING".tmp.* "$TMP/spool"/*.json

# 11a) the repro: restart fails on the changed tick, OLD runtime stays healthy.
echo pending-one > "$TMP/seed/pending-one.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm pending-one && git -C "$TMP/seed" push -q origin main
printf '%s\n' 'bad-unit' > "$CLAUDE/self-update.services"
: > "$TMP/systemctl.calls"
out="$(run_selfup run 2>&1)"; rc=$?
# shellcheck disable=SC2034  # pending_target is read via eval inside ok()
pending_target="$(git -C "$REPO" rev-parse HEAD)"
ok "failed activation exits 7" '[ "$rc" = 7 ]'
ok "installed marker still advanced before the failed restarts (#1527 enabler)" \
  '[ "$(cat "$STATE/self-update.installed-sha")" = "$pending_target" ]'
ok "failed activation persists bounded attempt/target/outcome evidence" \
  'jq -e --arg t "$pending_target" ".schema == \"ccc.self-update.activation.v1\" and .target_sha == \$t and .outcome == \"restart-failed\" and (.services | length) == 1 and (.updated_at | length) > 0" "$PENDING" >/dev/null'
ok "pending record is owner-only" '[ "$(stat -c %a "$PENDING")" = 600 ]'
ok "failed activation retains the recovery snapshot" 'compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'
rm -rf "$STATE"/self-update-install-rollback.*

# The exact false-convergence shape: unchanged second tick, OLD runtime HEALTHY.
printf '%s\n' 'hermes-broker' > "$CLAUDE/self-update.services"
printf 'exit 0\n' > "$CLAUDE/self-update.health-cmd"
: > "$TMP/systemctl.calls"
rm -f "$TMP/spool"/*.json
out="$(run_selfup run 2>&1)"; rc=$?
ok "healthy-old second tick does not report convergence (exit 14)" '[ "$rc" = 14 ]'
ok "healthy-old second tick is audited as activation-incomplete" \
  'grep "^{" "$STATE/self-update.log" | tail -1 | jq -e ".result == \"activation-incomplete\" and .changed == false" >/dev/null'
ok "healthy-old second tick restarts and retries nothing" '[ ! -s "$TMP/systemctl.calls" ]'
ok "healthy-old second tick keeps the pending record" '[ -f "$PENDING" ]'
# #2148: the changed tick already paged the owner about this target (the
# restart-failure notice); the healthy-old tick keeps exit 14, the audit row
# and the log line but does not page again for the same unresolved target.
ok "healthy-old second tick does not page again for the same target (#2148)" \
  '! compgen -G "$TMP/spool/*SelfUpdate*.json" >/dev/null && grep -q "pending-activation notify=suppressed reason=already-notified target=$pending_target" "$STATE/self-update.log"'
ok "healthy-old second tick keeps the once-per-target marker" '[ "$(head -n1 "$STATE/self-update.activation-notified")" = "$pending_target" ]'
# Capture first: under pipefail, `status | grep -q` races — grep exits on the
# match and status's trailing log tail can die of SIGPIPE (141).
ok "status reports the pending activation read-only" \
  'grep -q "pending activation: INCOMPLETE target=${pending_target:0:7}" <<<"$(run_selfup status)"'

# Capture a startup fixture once; probe reads this immutable identity instead of
# relabeling an old process with the current checkout HEAD.
freeze_serving_fixture() {
  python3 - "$TMP/serving.json" "$REPO" "$1" "$$" <<'JSON'
import datetime, json, sys
now = datetime.datetime.now(datetime.timezone.utc).isoformat()
json.dump(dict(schema_version=1, updated_at=now, service=dict(state="available"),
  telegram=dict(state="healthy"), agent=dict(state="healthy"),
  process=dict(pid=int(sys.argv[4]), started_at=now),
  runtime_generation=dict(schema="ccc.runtime-generation.v1", observed_at=now,
    source_dir=sys.argv[2]+"/bridge", source_git=dict(head=sys.argv[3], tracked_changes=False),
    collection_errors=[])), open(sys.argv[1], "w"))
JSON
  printf 'cat %q\n' "$TMP/serving.json" > "$CLAUDE/self-update.serving-generation-cmd"
}

# 11b) exact serving generation (verified outcome) reconciles and clears.
freeze_serving_fixture "$pending_target"
rm -f "$TMP/spool"/*.json
out="$(run_selfup run 2>&1)"; rc=$?
ok "exact serving generation reconciles the pending activation" '[ "$rc" = 0 ]'
ok "reconciled tick clears the pending record" 'jq -e ".outcome == \"activated\"" "$PENDING" >/dev/null'
ok "reconciled tick is audited" 'grep "^{" "$STATE/self-update.log" | tail -1 | jq -e ".result == \"activation-reconciled\"" >/dev/null'
ok "reconciled tick restarts nothing" '[ ! -s "$TMP/systemctl.calls" ]'

# 11c) mismatched serving generation: still pending, still explicit, no restart.
echo pending-two > "$TMP/seed/pending-two.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm pending-two && git -C "$TMP/seed" push -q origin main
printf '%s\n' 'bad-unit' > "$CLAUDE/self-update.services"
out="$(run_selfup run 2>&1)"; rc=$?
# shellcheck disable=SC2034  # pending_target is re-read via eval inside ok()
pending_target="$(git -C "$REPO" rev-parse HEAD)"
ok "second failed activation re-records evidence for the new target" \
  '[ "$rc" = 7 ] && jq -e --arg t "$pending_target" ".target_sha == \$t and .outcome == \"restart-failed\"" "$PENDING" >/dev/null'
rm -rf "$STATE"/self-update-install-rollback.*
freeze_serving_fixture "$(git -C "$REPO" rev-parse HEAD~1)"
printf '%s\n' 'hermes-broker' > "$CLAUDE/self-update.services"
: > "$TMP/systemctl.calls"
out="$(run_selfup run 2>&1)"; rc=$?
ok "mismatched serving generation stays incomplete (exit 14)" '[ "$rc" = 14 ]'
ok "mismatch logs the actual serving identity" \
  'grep -q "reason=identity-unknown target=$pending_target" "$STATE/self-update.log"'
ok "mismatch keeps the pending record and restarts nothing" '[ -f "$PENDING" ] && [ ! -s "$TMP/systemctl.calls" ]'

# 11d) matching identity but an unhealthy runtime: no automatic activation.
freeze_serving_fixture "$pending_target"
printf '%s\n' 'exit 1' > "$CLAUDE/self-update.health-cmd"
: > "$TMP/systemctl.calls"
out="$(run_selfup run 2>&1)"; rc=$?
ok "matching generation with unhealthy runtime stays incomplete (exit 14)" '[ "$rc" = 14 ]'
ok "unhealthy target never triggers an automatic restart" '[ ! -s "$TMP/systemctl.calls" ]'
ok "unhealthy target keeps the pending record" '[ -f "$PENDING" ]'
ok "unhealthy-target outcome is logged" 'grep -q "reason=target-unhealthy target=$pending_target serving=$pending_target" "$STATE/self-update.log"'
rm -f "$CLAUDE/self-update.serving-generation-cmd" "$CLAUDE/self-update.health-cmd"

# 11d2) #2558: a node that retired its Telegram bridge keeps a frozen
# ~/.telegram_bot/health.json (dead pid, old head). The allowlisted Matrix and
# hande frontends identify the serving generation instead, and a frontend left
# on an old generation is a partial serving-mismatch, not identity-unknown.
serving_health_2558() { # <file> <head> <pid>
  python3 - "$1" "$2" "$3" <<'PY2558'
import datetime, json, sys
now = datetime.datetime.now(datetime.timezone.utc).isoformat()
json.dump({"updated_at": now, "process": {"pid": int(sys.argv[3]), "started_at": now},
           "runtime_generation": {"source_git": {"head": sys.argv[2]}}}, open(sys.argv[1], "w"))
PY2558
}
run_2558() {
  (unset CCC_SELF_UPDATE_SERVING_HEALTH_FILE
   CCC_SELF_UPDATE_HEALTH_FILE="$TMP/tg-health-2558.json" \
   CCC_SELF_UPDATE_MATRIX_HEALTH_FILE="$TMP/matrix-health-2558.json" \
   CCC_SELF_UPDATE_HANDE_HEALTH_FILE="$TMP/hande-health-2558.json" \
   run_selfup run 2>&1)
}
cp -p "$PENDING" "$TMP/pending-2558.bak"
[ -e "$STATE/self-update.activation-notified" ] && cp -p "$STATE/self-update.activation-notified" "$TMP/notified-2558.bak"
# shellcheck disable=SC2034  # old2558 is re-read via eval inside ok()
old2558="$(git -C "$REPO" rev-parse HEAD~1)"
serving_health_2558 "$TMP/tg-health-2558.json" "$old2558" $((2 ** 22 + 7))
serving_health_2558 "$TMP/matrix-health-2558.json" "$pending_target" "$$"
serving_health_2558 "$TMP/hande-health-2558.json" "$old2558" "$$"
printf '%s\n' 'ccc-matrix-bridge.service' 'ccc-hande-bridge.service' '# ccc-telegram-bridge retired' > "$CLAUDE/self-update.services"
: > "$TMP/systemctl.calls"; : > "$STATE/self-update.log"
out="$(run_2558)"; rc=$?
ok "#2558 one frontend on an old generation is a partial serving-mismatch, not identity-unknown" \
  '[ "$rc" = 14 ] && grep -q "serving-generation result=partial matrix=${pending_target:0:12} hande=${old2558:0:12}" "$STATE/self-update.log" && grep -q "reason=serving-mismatch target=$pending_target" "$STATE/self-update.log" && ! grep -q "reason=identity-unknown" "$STATE/self-update.log"'
ok "#2558 partial mismatch restarts nothing and keeps the pending record" '[ -f "$PENDING" ] && [ ! -s "$TMP/systemctl.calls" ]'
serving_health_2558 "$TMP/hande-health-2558.json" "$pending_target" "$$"
: > "$STATE/self-update.log"
out="$(run_2558)"; rc=$?
ok "#2558 dead telegram health is ignored; matrix+hande serving the target reconcile" \
  '[ "$rc" = 0 ] && grep -q "pending-activation result=reconciled target=$pending_target serving=$pending_target" "$STATE/self-update.log" && jq -e ".outcome == \"activated\"" "$PENDING" >/dev/null'
ok "#2558 reconciliation restarts nothing" '[ ! -s "$TMP/systemctl.calls" ]'
cp -p "$TMP/pending-2558.bak" "$PENDING"
[ -e "$TMP/notified-2558.bak" ] && cp -p "$TMP/notified-2558.bak" "$STATE/self-update.activation-notified"
rm -f "$TMP"/*-health-2558.json "$TMP/pending-2558.bak" "$TMP/notified-2558.bak"
printf '%s\n' 'hermes-broker' > "$CLAUDE/self-update.services"

# 11e) corrupted / unsafe record shapes fail closed and never auto-delete.
mv "$PENDING" "$TMP/pending.bak"
ln -s "$TMP/pending.bak" "$PENDING"
out="$(run_selfup run 2>&1)"; rc=$?
ok "symlinked pending record is rejected, not followed" \
  '[ "$rc" = 14 ] && grep -q "pending-activation unsafe reason=unsafe-or-interrupted" "$STATE/self-update.log"'
ok "symlinked pending record is not auto-deleted" '[ -L "$PENDING" ]'
rm -f "$PENDING" && mv "$TMP/pending.bak" "$PENDING"
chmod 644 "$PENDING"
out="$(run_selfup run 2>&1)"; rc=$?
ok "group-readable pending record is rejected" \
  '[ "$rc" = 14 ] && grep -q "unsafe reason=unsafe-or-interrupted" "$STATE/self-update.log"'
chmod 600 "$PENDING"
printf '{"schema":"ccc.self-update.activation.v1","target_sha":"trunc' > "$PENDING"
out="$(run_selfup run 2>&1)"; rc=$?
ok "unparsable pending record is rejected" \
  '[ "$rc" = 14 ] && grep -q "unsafe reason=unsafe-or-interrupted" "$STATE/self-update.log"'

# 11f) interrupted write: leftover temp naming the CURRENT target means the
# previous tick may have died between install and restart — refuse convergence.
rm -f "$PENDING"
printf '{"schema":"ccc.self-update.activation.v1","target_sha":"%s","outcome":"pending"}' "$(git -C "$REPO" rev-parse HEAD)" > "$PENDING.tmp.424242"
chmod 600 "$PENDING.tmp.424242"
out="$(run_selfup run 2>&1)"; rc=$?
ok "interrupted activation write refuses convergence" \
  '[ "$rc" = 14 ] && grep -q "unsafe reason=unsafe-or-interrupted" "$STATE/self-update.log"'
# Even old or truncated residue cannot prove where a previous write stopped.
rm -f "$PENDING.tmp.424242"
printf '{"schema":"ccc.self-update.activation.v1","target_sha":"%s","outcome":"pending"}' "0000000000000000000000000000000000000000" > "$PENDING.tmp.424243"
chmod 600 "$PENDING.tmp.424243"
out="$(run_selfup run 2>&1)"; rc=$?
ok "stale interrupted temp also refuses convergence" '[ "$rc" = 14 ]'
rm -f "$PENDING".tmp.*

# 11g) source changes with NO restart target: degraded run (11) records the
# evidence and the next unchanged tick reports it instead of "up to date".
rm -f "$CLAUDE/self-update.services"
echo pending-three > "$TMP/seed/pending-three.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm pending-three && git -C "$TMP/seed" push -q origin main
out="$(run_selfup run 2>&1)"; rc=$?
# shellcheck disable=SC2034  # pending_target is re-read via eval inside ok()
pending_target="$(git -C "$REPO" rev-parse HEAD)"
ok "changed tick with no restart target exits 11 (degraded)" '[ "$rc" = 11 ]'
ok "degraded run records activation evidence" \
  'jq -e --arg t "$pending_target" ".target_sha == \$t and .outcome == \"degraded-no-restart-target\"" "$PENDING" >/dev/null'
out="$(run_selfup run 2>&1)"; rc=$?
ok "unchanged tick after a degraded run stays incomplete (exit 14)" '[ "$rc" = 14 ]'

# 11h) a later successful changed tick clears the record — the matching-
# successful-activation case — and the steady state becomes quiet again.
printf '%s\n' 'hermes-broker' > "$CLAUDE/self-update.services"
echo pending-four > "$TMP/seed/pending-four.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm pending-four && git -C "$TMP/seed" push -q origin main
out="$(run_selfup run 2>&1)"; rc=$?
ok "successful changed tick clears the pending activation record" '[ "$rc" = 0 ] && jq -e ".outcome == \"activated\"" "$PENDING" >/dev/null'
ok "success leaves no interrupted-write residue" '! compgen -G "$PENDING.tmp.*" >/dev/null'
out="$(run_selfup run 2>&1)"; rc=$?
ok "following tick is honestly up to date again" '[ "$rc" = 0 ] && grep -q "already up to date" <<<"$out"'

# 11i) Unsafe transaction names cannot overwrite a symlink target or let the
# installed marker advance; the following healthy-old tick also fails closed.
# shellcheck disable=SC2034  # eval assertion below
old_installed="$(cat "$STATE/self-update.installed-sha")"
printf KEEP > "$TMP/activation-sentinel"
ln -s "$TMP/activation-sentinel" "$PENDING.intent"
echo persistence-one > "$TMP/seed/persistence-one"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm persistence-one && git -C "$TMP/seed" push -q origin main
: > "$TMP/systemctl.calls"
out="$(run_selfup run 2>&1)"; rc=$?
ok "pending publication failure stops before installed marker and restart" \
  '[ "$rc" = 14 ] && [ "$(cat "$STATE/self-update.installed-sha")" = "$old_installed" ] && [ ! -s "$TMP/systemctl.calls" ]'
ok "pending publication failure preserves sentinel and recovery snapshot" \
  '[ "$(cat "$TMP/activation-sentinel")" = KEEP ] && compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'
printf 'exit 0\n' > "$CLAUDE/self-update.health-cmd"
out="$(run_selfup run 2>&1)"; rc=$?
ok "healthy old next tick cannot hide pending publication failure" \
  '[ "$rc" = 14 ] && ! grep -q "already up to date" <<<"$out" && [ ! -s "$TMP/systemctl.calls" ]'
rm "$PENDING.intent"
# Explicit fixture operator reconciliation only.
out="$(run_selfup run 2>&1)"; rc=$?
ok "reconciled fixture can complete new installation" '[ "$rc" = 0 ]'

# 11j) Actual installed-marker publication failure after durable pending state.
rm "$STATE/self-update.installed-sha"
mkdir "$STATE/self-update.installed-sha"
echo persistence-two > "$TMP/seed/persistence-two"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm persistence-two && git -C "$TMP/seed" push -q origin main
: > "$TMP/systemctl.calls"
out="$(run_selfup run 2>&1)"; rc=$?
ok "installed marker failure leaves durable pending and no restart" \
  '[ "$rc" = 14 ] && jq -e ".outcome == \"pending\"" "$PENDING" >/dev/null && [ ! -s "$TMP/systemctl.calls" ]'
# shellcheck disable=SC2034  # eval assertion below
out="$(run_selfup run 2>&1)"; rc=$?
ok "healthy old next tick cannot hide installed marker failure" \
  '[ "$rc" = 14 ] && ! grep -q "already up to date" <<<"$out"'
rmdir "$STATE/self-update.installed-sha"

# 11k) Dangling final state and truncated temp are evidence, even without JSON.
rm "$PENDING"
ln -s "$TMP/no-such-activation" "$PENDING"
run_selfup run > "$TMP/dangling.out" 2>&1; rc=$?
ok "dangling pending final state refuses convergence and is retained" '[ "$rc" = 14 ] && [ -L "$PENDING" ]'
rm "$PENDING"
printf '{' > "$PENDING.tmp.999999"
run_selfup run > "$TMP/truncated.out" 2>&1; rc=$?
ok "truncated interrupted state refuses convergence" "[ \"$rc\" = 14 ]"


# 11l) First install, no installed marker, and failure before even the durable
# intent exists. The retained snapshot must outrank legacy marker bootstrap.
rm "$PENDING.tmp.999999"
rm -f "$PENDING" "$STATE/self-update.installed-sha"
rm -rf "$STATE"/self-update-install-rollback.*
echo markerless > "$TMP/seed/markerless"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm markerless && git -C "$TMP/seed" push -q origin main
real_python="$(command -v python3)"
cat > "$FAKEBIN/python3" <<SH
#!/usr/bin/env bash
if [[ "\$1" == */lib/self-update-activation.py ]] && [ "\$2" = write ]; then exit 2; fi
exec "$real_python" "\$@"
SH
chmod +x "$FAKEBIN/python3"
: > "$TMP/systemctl.calls"
run_selfup run > "$TMP/markerless-first.out" 2>&1; rc=$?
ok "markerless pending publication failure retains only recovery evidence" \
  '[ "$rc" = 14 ] && [ ! -e "$STATE/self-update.installed-sha" ] && [ ! -e "$PENDING" ] && [ ! -e "$PENDING.intent" ] && compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'
rm "$FAKEBIN/python3"
run_selfup run > "$TMP/markerless-next.out" 2>&1; rc=$?
ok "markerless healthy next tick refuses bootstrap and restart" \
  '[ "$rc" = 14 ] && [ ! -e "$STATE/self-update.installed-sha" ] && [ ! -s "$TMP/systemctl.calls" ] && grep -q "missing installed marker with recovery evidence" "$TMP/markerless-next.out"'

# 11m) Unsafe activation evidence is rejected before source/install mutations,
# even with --force or an incoming changed target.
printf '{' > "$PENDING.tmp.unsafe-force"
rm -f "$SETUP_MARKER"
: > "$TMP/systemctl.calls"
run_selfup run --force > "$TMP/unsafe-force.out" 2>&1; rc=$?
ok "unsafe forced tick cannot run setup or restart" \
  '[ "$rc" = 14 ] && [ ! -e "$SETUP_MARKER" ] && [ ! -s "$TMP/systemctl.calls" ] && [ -f "$PENDING.tmp.unsafe-force" ]'
# shellcheck disable=SC2034  # eval assertion below
unsafe_head="$(git -C "$REPO" rev-parse HEAD)"
echo unsafe-change > "$TMP/seed/unsafe-change"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm unsafe-change && git -C "$TMP/seed" push -q origin main
run_selfup run > "$TMP/unsafe-change.out" 2>&1; rc=$?
ok "unsafe changed tick cannot advance source or run setup" \
  '[ "$rc" = 14 ] && [ "$(git -C "$REPO" rev-parse HEAD)" = "$unsafe_head" ] && [ ! -e "$SETUP_MARKER" ]'

# --- foreign regular-file lock (#1945) ----------------------------------------
# An external serializer that opens self-update.lock with O_CREAT + flock
# leaves a regular file; mkdir then fails forever. These cases sit at the end
# so the later exit of each run (whatever the fixture state) is irrelevant —
# they assert only lock acquisition (rc != 3), the audit line, and cleanup.
LOCKP="$STATE/self-update.lock"
rm -rf -- "$LOCKP"
out="$(run_selfup status 2>&1)"
ok "status reports free with no lock" 'grep -q "^lock: free$" <<<"$out"'

# Directory lock held: abort is now logged, not silent.
mkdir "$LOCKP"
out="$(run_selfup run 2>&1)"; rc=$?
ok "held dir lock exits 3 and logs kind=dir" \
  '[ "$rc" = 3 ] && grep -q "lock held (dir)" <<<"$out" && grep -q "abort reason=lock-held kind=dir" "$STATE/self-update.log"'
rmdir "$LOCKP"

if command -v flock >/dev/null 2>&1; then
  # Foreign file actively flocked by another process: fail closed, keep it.
  : > "$LOCKP"
  # exec so the holder PID *is* the fd owner: killing it releases the flock
  # (a plain `flock FILE sleep` leaves the inherited fd alive in the orphan).
  ( exec 9<>"$LOCKP"; flock 9; exec sleep 30 ) &
  holder=$!
  for _ in $(seq 1 50); do flock -n "$LOCKP" true 2>/dev/null || break; sleep 0.1; done
  out="$(run_selfup status 2>&1)"
  ok "status reports a held foreign-file lock" 'grep -q "^lock: FOREIGN-FILE (held" <<<"$out"'
  out="$(run_selfup run 2>&1)"; rc=$?
  ok "held foreign-file lock exits 3, is logged and kept" \
    '[ "$rc" = 3 ] && grep -q "lock held (foreign-file)" <<<"$out" && grep -q "abort reason=lock-held kind=foreign-file" "$STATE/self-update.log" && [ -f "$LOCKP" ]'
  kill "$holder" 2>/dev/null; wait "$holder" 2>/dev/null

  # Same file, nobody holds it: stale — reported, removed, lock acquired.
  # shellcheck disable=SC2034  # out is read via eval inside ok()
  out="$(run_selfup status 2>&1)"
  ok "status reports a stale foreign-file lock" 'grep -q "^lock: FOREIGN-FILE (stale" <<<"$out"'
  run_selfup run >/dev/null 2>&1; rc=$?
  ok "stale foreign-file lock is recovered and logged" \
    '[ "$rc" != 3 ] && grep -q "lock foreign-file stale; removing" "$STATE/self-update.log" && [ ! -e "$LOCKP" ]'
fi

# Without flock(1): a fresh foreign file is held, an old one is stale (30 min).
: > "$LOCKP"
CCC_SELF_UPDATE_FLOCK="$TMP/no-such-flock" run_selfup run >/dev/null 2>&1; rc=$?
ok "no-flock fallback keeps a fresh foreign file" '[ "$rc" = 3 ] && [ -f "$LOCKP" ]'
touch -d '2 hours ago' "$LOCKP"
: > "$STATE/self-update.log"
CCC_SELF_UPDATE_FLOCK="$TMP/no-such-flock" run_selfup run >/dev/null 2>&1; rc=$?
ok "no-flock fallback recovers an old foreign file" \
  '[ "$rc" != 3 ] && grep -q "lock foreign-file stale; removing" "$STATE/self-update.log" && [ ! -e "$LOCKP" ]'

# A symlink at the lock path is never removed.
ln -s "$TMP/elsewhere" "$LOCKP"
run_selfup run >/dev/null 2>&1; rc=$?
ok "symlink at lock path fails closed and survives" '[ "$rc" = 3 ] && [ -L "$LOCKP" ] && grep -q "kind=other" "$STATE/self-update.log"'
rm -f -- "$LOCKP"

# --- notify mode: operator file `none` queues no owner push, only a log line ----
# Fresh claude/state dirs: earlier cases leave activation evidence that makes
# the script (correctly) refuse mutations, which is not what this case tests.
CLAUDE="$TMP/claude-notify"; STATE="$CLAUDE/state"; mkdir -p "$STATE"
printf '%s\n' 'hermes-broker' > "$CLAUDE/self-update.services"
rm -f "$TMP/spool"/*.json 2>/dev/null
printf '%s\n' '# quiet node' 'none' > "$CLAUDE/self-update.notify"
echo notify-none > "$TMP/seed/file.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm notify-none && git -C "$TMP/seed" push -q origin main
run_selfup run >/dev/null 2>&1; rc=$?
ok "notify=none: update still applied" '[ "$(git -C "$REPO" rev-parse HEAD)" = "$(git -C "$TMP/seed" rev-parse HEAD)" ]'
ok "notify=none: no SelfUpdate record queued" '! ls "$TMP/spool"/*SelfUpdate*.json >/dev/null 2>&1'
ok "notify=none: suppression is logged" 'grep -q "notify=suppressed reason=operator-notify-none" "$STATE/self-update.log"'
ok "notify=none: the suppressed success notice is logged with its dedup and class (#2589)" \
  'grep -q "notify=suppressed reason=operator-notify-none dedup=SelfUpdate:ok-.* class=info" "$STATE/self-update.log"'
# env override wins over the file
rm -f "$TMP/spool"/*.json 2>/dev/null
echo notify-env > "$TMP/seed/file.txt"
git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm notify-env && git -C "$TMP/seed" push -q origin main
CCC_SELF_UPDATE_NOTIFY=all run_selfup run >/dev/null 2>&1; rc=$?
ok "CCC_SELF_UPDATE_NOTIFY=all overrides the file" 'ls "$TMP/spool"/*SelfUpdate*.json >/dev/null 2>&1'
rm -f "$CLAUDE/self-update.notify"

# --- #2589: notify modes never swallow failures; node identity is not localhost --
# A node with `none` (2026-10) suppressed five consecutive `prepare-failed rc=3`
# alerts: the owner saw nothing. `none`/`failures` mute success notices only;
# a full mute needs the explicit `silent`, which warns on every run. Each case
# gets fresh claude/state dirs (a failed tick leaves activation evidence) and a
# scratch HOME (never the node's real ~/a2a-broker-worker).
NM_SAVED_CLAUDE="$CLAUDE"
nm_fresh() { # <tag> [notify-mode]
  CLAUDE="$TMP/claude-2589-$1"; STATE="$CLAUDE/state"; mkdir -p "$STATE"
  printf '%s\n' 'hermes-broker' > "$CLAUDE/self-update.services"
  [ -n "${2:-}" ] && printf '%s\n' '# operator choice' "$2" > "$CLAUDE/self-update.notify"
  rm -f "$TMP/spool"/*.json 2>/dev/null
}
nm_bump() { echo "$1" > "$TMP/seed/nm-$1.txt"; git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm "nm-$1" && git -C "$TMP/seed" push -q origin main; }
nm_run() { HOME="$TMP/home-2589" run_selfup "$@"; }
mkdir -p "$TMP/home-2589"
nm_spool_dedup() { cat "$TMP/spool"/*SelfUpdate*.json 2>/dev/null | jq -r .dedup 2>/dev/null; }
nm_spool_node() { cat "$TMP/spool"/*SelfUpdate*.json 2>/dev/null | jq -r .node 2>/dev/null; }

# none + prepare failure (the real incident) -> pushed, and the push is logged.
nm_fresh none-prepare none
printf 'exit 3\n' > "$CLAUDE/self-update.prepare-cmd"
nm_bump none-prepare
nm_run run >/dev/null 2>&1; rc=$?
ok "notify=none: prepare failure still exits 15" '[ "$rc" = 15 ]'
ok "notify=none: prepare failure is still pushed to the owner" 'nm_spool_dedup | qgrep "^SelfUpdate:prepare-fail-"'
ok "notify=none: the pushed alert is logged as overriding the mode" \
  'grep -q "notify=pushed mode=none class=alert dedup=SelfUpdate:prepare-fail-" "$STATE/self-update.log"'
ok "notify=none: the failure is not logged as suppressed" '! grep -q "notify=suppressed reason=operator-notify-none dedup=SelfUpdate:prepare-fail" "$STATE/self-update.log"'

# none + stall (dirty tree) -> pushed.
nm_fresh none-stall none
echo dirt > "$REPO/dirt-2589.txt"
nm_run run >/dev/null 2>&1; rc=$?
ok "notify=none: a stall (dirty tree) is still pushed" '[ "$rc" = 4 ] && nm_spool_dedup | qgrep -x "SelfUpdate:stalled-dirty-tree"'
rm -f "$REPO/dirt-2589.txt"

# failures: explicit name for the same policy — success muted, failure pushed.
nm_fresh failures-ok failures
nm_bump failures-ok
nm_run run >/dev/null 2>&1; rc=$?
ok "notify=failures: a successful update queues nothing" '[ "$rc" = 0 ] && ! ls "$TMP/spool"/*SelfUpdate*.json >/dev/null 2>&1'
ok "notify=failures: the suppressed success is logged" \
  'grep -q "notify=suppressed reason=operator-notify-failures dedup=SelfUpdate:ok-.* class=info" "$STATE/self-update.log"'
echo dirt > "$REPO/dirt-2589.txt"
nm_run run >/dev/null 2>&1; rc=$?
ok "notify=failures: a stall is pushed" '[ "$rc" = 4 ] && nm_spool_dedup | qgrep -x "SelfUpdate:stalled-dirty-tree"'
rm -f "$REPO/dirt-2589.txt"
ok "notify=failures via env overrides an operator file" \
  'rm -f "$TMP/spool"/*.json; printf "%s\n" all > "$CLAUDE/self-update.notify"; nm_bump failures-env; CCC_SELF_UPDATE_NOTIFY=failures nm_run run >/dev/null 2>&1; ! ls "$TMP/spool"/*SelfUpdate*.json >/dev/null 2>&1'

# silent: deliberate full mute — failures suppressed too, logged, warned each run.
nm_fresh silent-prepare silent
printf 'exit 3\n' > "$CLAUDE/self-update.prepare-cmd"
nm_bump silent-prepare
out="$(nm_run run 2>&1)"; rc=$?
ok "notify=silent: prepare failure exits 15 and queues nothing" '[ "$rc" = 15 ] && ! ls "$TMP/spool"/*SelfUpdate*.json >/dev/null 2>&1'
ok "notify=silent: the suppressed failure is logged with its class" \
  'grep -q "notify=suppressed reason=operator-notify-silent dedup=SelfUpdate:prepare-fail-.* class=alert" "$STATE/self-update.log"'
ok "notify=silent: the run logs a full-mute warning" 'grep -q "notify=warning mode=silent" "$STATE/self-update.log"'
ok "notify=silent: the run warns on stderr" 'grep -q "notify mode is .silent." <<<"$out"'
nm_fresh silent-uptodate silent
out="$(nm_run run 2>&1)"; rc=$?
ok "notify=silent: an up-to-date run warns too (every run)" \
  '[ "$rc" = 0 ] && grep -q "notify=warning mode=silent" "$STATE/self-update.log" && grep -q "notify mode is .silent." <<<"$out"'
nm_fresh all-uptodate
out="$(nm_run run 2>&1)"; rc=$?
ok "notify=all: no mute warning" '[ "$rc" = 0 ] && ! grep -q "notify=warning" "$STATE/self-update.log" && ! grep -q "notify mode is" <<<"$out"'
printf '%s\n' none > "$CLAUDE/self-update.notify"
out="$(nm_run status 2>&1)"
ok "status names the notify mode" 'grep -q "^notify mode: none (success notices muted; failures and incomplete activations still pushed)" <<<"$out"'

# Node identity: CCC_NODE > state/node.txt (#2541) > hostname -s, never localhost.
HB_LOCAL="$TMP/hostbin-localhost"; HB_NAMED="$TMP/hostbin-named"; HB_EMPTY="$TMP/hostbin-empty"
mkdir -p "$HB_LOCAL" "$HB_NAMED" "$HB_EMPTY"
printf '#!/usr/bin/env bash\necho localhost\n' > "$HB_LOCAL/hostname"
printf '#!/usr/bin/env bash\necho fixture-host\n' > "$HB_NAMED/hostname"
printf '#!/usr/bin/env bash\nexit 1\n' > "$HB_EMPTY/hostname"
chmod +x "$HB_LOCAL/hostname" "$HB_NAMED/hostname" "$HB_EMPTY/hostname"
nm_node_run() { # <hostbin> <CCC_NODE value> — one dirty-tree stall, prints stderr
  rm -f "$TMP/spool"/*.json; : > "$STATE/self-update.log"
  echo dirt > "$REPO/dirt-2589.txt"
  { PATH="$1:$PATH" TEST_CCC_NODE="$2" nm_run run >/dev/null; } 2>&1
  rm -f "$REPO/dirt-2589.txt"
}
nm_fresh node-id
printf '%s\n' 'node-from-file' > "$STATE/node.txt"
nm_node_run "$HB_LOCAL" env-node >/dev/null
ok "node: CCC_NODE wins over node.txt and hostname" '[ "$(nm_spool_node)" = env-node ]'
nm_node_run "$HB_LOCAL" "" >/dev/null
ok "node: node.txt is used when CCC_NODE is unset" '[ "$(nm_spool_node)" = node-from-file ]'
nm_node_run "$HB_NAMED" localhost >/dev/null
ok "node: CCC_NODE=localhost is not an identity (falls through)" '[ "$(nm_spool_node)" = node-from-file ]'
rm -f "$STATE/node.txt"
nm_node_run "$HB_NAMED" "" >/dev/null
ok "node: hostname -s is the last real source" '[ "$(nm_spool_node)" = fixture-host ]'
printf '%s\n' '  ' > "$STATE/node.txt"
# shellcheck disable=SC2034  # err is read via eval inside ok()
err="$(nm_node_run "$HB_LOCAL" "")"
ok "node: a Termux localhost host never reports node=localhost" '[ "$(nm_spool_node)" = unknown-node ]'
ok "node: the localhost fallback is logged and warned" \
  'grep -q "notify node=unknown-node reason=no-node-identity hostname=localhost" "$STATE/self-update.log" && grep -q "no node identity" <<<"$err"'
nm_node_run "$HB_EMPTY" "" >/dev/null
ok "node: an empty hostname also falls back to unknown-node" \
  '[ "$(nm_spool_node)" = unknown-node ] && grep -q "notify node=unknown-node reason=no-node-identity hostname=empty" "$STATE/self-update.log"'

CLAUDE="$NM_SAVED_CLAUDE"; STATE="$CLAUDE/state"
rm -f "$TMP/spool"/*.json 2>/dev/null

# --- #2207 ③: prepare-cmd runs after setup.sh and before any restart ---------
# Termux serves a prepared generation; the operator's prepare command builds
# the generation for the new SHA and moves the pointer. It must run first, and
# its failure must skip every restart (the old generation keeps serving).
export CCC_SELF_UPDATE_SERVING_HEALTH_FILE="$TMP/no-such-serving-health.json"
unset REPO_OVERRIDE
rm -f "$CLAUDE/self-update.services" "$CLAUDE/self-update.health-cmd" "$CLAUDE/self-update.notify" \
      "$STATE/self-update.pending-activation.json" "$STATE/self-update.activation-notice"*
rm -rf "$STATE"/self-update-install-rollback.*
SEQ="$TMP/prepare-seq.log"; : > "$SEQ"
printf 'echo "prepare target=$CCC_SELF_UPDATE_TARGET_SHA prev=$CCC_SELF_UPDATE_PREVIOUS_SHA repo=$CCC_SELF_UPDATE_REPO_DIR" >> %s\n' "$SEQ" > "$CLAUDE/self-update.prepare-cmd"
printf 'echo restart >> %s\n' "$SEQ" > "$CLAUDE/self-update.restart-cmd"
out="$(run_selfup status 2>&1)"
ok "status names the configured prepare command and its budget" 'grep -q "prepare command: configured (timeout 3600s, source=default)" <<<"$out"'
bump2142 prepare-ok
out="$(run_selfup run 2>&1)"; rc=$?
ok "prepare-cmd runs before the external restart and the tick exits 0" \
  '[ "$rc" = 0 ] && [ "$(sed -n 1p "$SEQ" | cut -d" " -f1)" = prepare ] && [ "$(sed -n 2p "$SEQ")" = restart ]'
ok "prepare-cmd receives the target, previous SHA and checkout" \
  'grep -q "target=$(git -C "$TMP/seed" rev-parse HEAD) prev=" "$SEQ" && grep -q "repo=$REPO" "$SEQ"'

# #2742 lock lease: the lock is stale 30 minutes after its mtime, a prepare may
# run for two hours and nothing refreshed the mtime — the next tick could take
# the lock of a live run. During a bounded long step the holder's lock mtime
# is now + that step's budget; each command below records what it saw.
: > "$SEQ"
printf 'echo "prepare-lease=$(( $(stat -c %%Y %s) - $(date +%%s) ))" >> %s\n' "$STATE/self-update.lock" "$SEQ" > "$CLAUDE/self-update.prepare-cmd"
printf 'echo "restart-lease=$(( $(stat -c %%Y %s) - $(date +%%s) ))" >> %s\n' "$STATE/self-update.lock" "$SEQ" > "$CLAUDE/self-update.restart-cmd"
bump2142 lock-lease
out="$(CCC_SELF_UPDATE_PREPARE_COMMAND_TIMEOUT_SECONDS=5400 run_selfup run 2>&1)"; rc=$?
lease_of() { sed -n "s/^$1-lease=//p" "$SEQ" | head -n1; }
ok "the lock is leased for the prepare budget while prepare runs (#2742)" \
  '[ "$rc" = 0 ] && l="$(lease_of prepare)" && [ "$l" -ge 5390 ] && [ "$l" -le 5400 ]'
ok "the lock is leased for the restart budget plus health wait while the restart command runs (#2742)" \
  'l="$(lease_of restart)" && [ "$l" -ge 173 ] && [ "$l" -le 183 ]'
ok "the lock is released when the run ends (#2742)" '[ ! -e "$STATE/self-update.lock" ]'
# A lease is not immortality: a dead holder's lock is recovered 30 minutes
# after the lease ends, and a live lease still blocks the next tick.
mkdir "$STATE/self-update.lock"
python3 -c 'import os, sys, time; t = time.time() + 600; os.utime(sys.argv[1], (t, t))' "$STATE/self-update.lock"
out="$(run_selfup run 2>&1)"; rc=$?
ok "a lock inside its lease blocks the next tick (#2742)" '[ "$rc" = 3 ] && [ -d "$STATE/self-update.lock" ]'
python3 -c 'import os, sys, time; t = time.time() - 1860; os.utime(sys.argv[1], (t, t))' "$STATE/self-update.lock"
out="$(run_selfup run 2>&1)"; rc=$?
ok "a lock whose lease ended more than 30 minutes ago is taken over (#2742)" '[ "$rc" != 3 ] && [ ! -e "$STATE/self-update.lock" ]'
printf 'echo "prepare target=$CCC_SELF_UPDATE_TARGET_SHA prev=$CCC_SELF_UPDATE_PREVIOUS_SHA repo=$CCC_SELF_UPDATE_REPO_DIR" >> %s\n' "$SEQ" > "$CLAUDE/self-update.prepare-cmd"
printf 'echo restart >> %s\n' "$SEQ" > "$CLAUDE/self-update.restart-cmd"
ok "audit lists prepare ok ahead of the external restart" \
  'grep "^{" "$STATE/self-update.log" | tail -1 | jq -e ".result == \"ok\" and .services[0].name == \"prepare\" and .services[0].ok == true and .services[0].scope == \"external\" and .services[1].name == \"external-restart\"" >/dev/null'
ok "up-to-date tick does not re-run the prepare command" ': > "$SEQ"; run_selfup run >/dev/null 2>&1; [ ! -s "$SEQ" ]'

printf 'exit 3\n' > "$CLAUDE/self-update.prepare-cmd"
: > "$SEQ"
bump2142 prepare-fail
out="$(run_selfup run 2>&1)"; rc=$?
ok "failing prepare-cmd exits 15 and restarts nothing" '[ "$rc" = 15 ] && ! grep -q restart "$SEQ" && grep -q "prepare command failed (rc=3)" <<<"$out"'
ok "prepare failure is audited with its exit code and budget" \
  'grep "^{" "$STATE/self-update.log" | tail -1 | jq -e ".result == \"prepare-failed\" and .prepare_exit == 3 and .prepare_budget_seconds == 3600 and .prepare_budget_source == \"default\" and .services[0].name == \"prepare\" and .services[0].ok == false" >/dev/null'
ok "prepare failure leaves a pending activation and the recovery snapshot" \
  '[ "$(jq -r .outcome "$STATE/self-update.pending-activation.json")" = prepare-failed ] && compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'
ok "prepare failure notifies the owner naming prepare-cmd" 'grep -rh "prepare-cmd" "$TMP/spool" >/dev/null 2>&1'
ok "checkout stayed fast-forwarded (the old generation serving is runtime state)" \
  '[ "$(git -C "$REPO" rev-parse HEAD)" = "$(git -C "$TMP/seed" rev-parse HEAD)" ]'
# `status` is read-only and skips budget validation (as for the restart budget);
# `run` refuses before touching the lock or the checkout.
# shellcheck disable=SC2034  # budget_head is read via eval inside ok()
budget_head="$(git -C "$REPO" rev-parse HEAD)"
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(CCC_SELF_UPDATE_PREPARE_COMMAND_TIMEOUT_SECONDS=9999 run_selfup run 2>&1)"; rc=$?
ok "prepare budget above 7200s is refused by run" '[ "$rc" = 2 ] && grep -q "1..7200" <<<"$out" && [ "$(git -C "$REPO" rev-parse HEAD)" = "$budget_head" ]'
rm -f "$CLAUDE/self-update.prepare-cmd" "$CLAUDE/self-update.restart-cmd" "$STATE/self-update.pending-activation.json"
rm -rf "$STATE"/self-update-install-rollback.*

# --- #2667: the idle gate runs again right before the first restart ----------
# A fleet node, 2026-11-04: the gate passed at 17:51:44, a hande turn was admitted at
# 17:51:50 and the restart at 17:51:57 killed it (worker_gone). The prepare
# command below plays that turn: it runs after the first gate and setup, and
# marks the hande frontend busy just before the restart section.
HH2667="$TMP/hande-health-2667.json"
export CCC_SELF_UPDATE_HANDE_HEALTH_FILE="$HH2667"
PENDING_2667="$STATE/self-update.pending-activation.json"
rm -f "$PENDING_2667" "$STATE/self-update.deferred-since" "$STATE/self-update.activation-notified"
rm -rf "$STATE"/self-update-install-rollback.*
printf '%s\n' 'system:ccc-hande-bridge.service' > "$CLAUDE/self-update.services"
cat > "$TMP/mkbusy-2667.sh" <<SH
#!/usr/bin/env bash
printf '{"updated_at":"%s","workload":{"active_requests":1,"oldest_request_age_seconds":5}}' "\$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$HH2667"
SH
busy_prepare_2667() { printf 'bash %s\n' "$TMP/mkbusy-2667.sh" > "$CLAUDE/self-update.prepare-cmd"; }
mk_idle_2667() { printf '{"updated_at":"%s","workload":{"active_requests":0,"oldest_request_age_seconds":0}}' "$(now_iso)" > "$HH2667"; }
hande_restarts_2667() { grep -c "^restart ccc-hande-bridge.service" "$TMP/systemctl.calls" 2>/dev/null; }

# (a) idle at the first gate, busy right before the restart → defer, no restart.
busy_prepare_2667; mk_idle_2667
bump2142 recheck-2667
# shellcheck disable=SC2034  # read via eval inside ok()
target_2667="$(git -C "$TMP/seed" rev-parse HEAD)"
: > "$TMP/systemctl.calls"; : > "$STATE/self-update.log"; rm -f "$TMP/spool"/*.json
out="$(run_selfup run 2>&1)"; rc=$?
ok "#2667 turn admitted after the first gate defers before restart (exit 8)" \
  '[ "$rc" = 8 ] && grep -q "right before restart" <<<"$out"'
ok "#2667 deferred run restarts nothing" '[ "$(hande_restarts_2667)" = 0 ]'
ok "#2667 defer is logged with its stage and frontend" \
  'grep -q "deferred reason=bridge-busy stage=pre-restart hande active=1" "$STATE/self-update.log"'
ok "#2667 code is installed and the record says restart-deferred-busy with its snapshot" \
  '[ "$(cat "$STATE/self-update.installed-sha")" = "$target_2667" ] && jq -e ".outcome == \"restart-deferred-busy\" and .target_sha == \"$target_2667\" and (.snapshot | length) > 0" "$PENDING_2667" >/dev/null && [ -d "$(jq -r .snapshot "$PENDING_2667")" ]'
ok "#2667 defer is audited as activation-deferred at stage pre-restart" \
  'grep "^{" "$STATE/self-update.log" | tail -1 | jq -e ".result == \"activation-deferred\" and .deferred_stage == \"pre-restart\" and .busy_kind == \"bridge\"" >/dev/null'
ok "#2667 a busy deferral stays quiet (self-heals next tick)" '! ls "$TMP/spool"/*.json >/dev/null 2>&1'
# shellcheck disable=SC2034  # read via eval inside ok()
started_2667="$(jq -r .started_at "$PENDING_2667")"
# shellcheck disable=SC2034  # read via eval inside ok()
snap_2667="$(jq -r .snapshot "$PENDING_2667")"

# (b) next tick (HEAD unchanged): resumes, finds the turn still running, defers
# again — same record start, no extra snapshot left behind.
mk_idle_2667; : > "$TMP/systemctl.calls"; : > "$STATE/self-update.log"
out="$(run_selfup run 2>&1)"; rc=$?
ok "#2667 unchanged tick resumes the deferred restart instead of reporting up-to-date" \
  'grep -q "pending-activation resume reason=restart-deferred-busy target=$target_2667" "$STATE/self-update.log" && ! grep -q "already up to date" <<<"$out"'
ok "#2667 resumed tick still busy defers again without restarting" \
  '[ "$rc" = 8 ] && [ "$(hande_restarts_2667)" = 0 ]'
ok "#2667 repeated deferral keeps the first start time and snapshot (cap accumulates)" \
  '[ "$(jq -r .started_at "$PENDING_2667")" = "$started_2667" ] && [ "$(jq -r .snapshot "$PENDING_2667")" = "$snap_2667" ] && [ "$(compgen -G "$STATE/self-update-install-rollback.*" | wc -l)" = 1 ]'

# (c) next tick idle: the resumed run restarts into the installed generation.
rm -f "$CLAUDE/self-update.prepare-cmd"
mk_idle_2667; : > "$TMP/systemctl.calls"; : > "$STATE/self-update.log"; rm -f "$TMP/spool"/*.json
out="$(run_selfup run 2>&1)"; rc=$?
ok "#2667 idle resumed tick restarts the deferred generation" \
  '[ "$rc" = 0 ] && [ "$(hande_restarts_2667)" = 1 ] && grep -q "deferred restart resumed" <<<"$out"'
ok "#2667 activation verified and every rollback snapshot removed" \
  '[ "$(jq -r .outcome "$PENDING_2667")" = activated ] && ! compgen -G "$STATE/self-update-install-rollback.*" >/dev/null'
ok "#2667 completion notice says the deferred restart finished" \
  'jq -r .text "$TMP/spool"/*SelfUpdate*.json 2>/dev/null | qgrep "보류됐던 재시작 완료"'
ok "#2667 the tick after that is a plain up-to-date" \
  ': > "$TMP/systemctl.calls"; o="$(run_selfup run 2>&1)"; [ "$?" = 0 ] && grep -q "already up to date" <<<"$o" && [ "$(hande_restarts_2667)" = 0 ]'

# (d0) #2742: past the time cap, but the restart of this target was deferred
# fewer than CCC_SELF_UPDATE_MIN_DEFER_TICKS (2) times — defer, counted per target.
busy_prepare_2667; mk_idle_2667; bump2142 recheck-floor-2667
# shellcheck disable=SC2034  # read via eval inside ok()
floor_target="$(git -C "$TMP/seed" rev-parse HEAD)"
: > "$TMP/systemctl.calls"; : > "$STATE/self-update.log"
out="$(CCC_SELF_UPDATE_MAX_DEFER_SECONDS=0 run_selfup run 2>&1)"; rc=$?
ok "#2742 first busy recheck defers even past the time cap" \
  '[ "$rc" = 8 ] && [ "$(hande_restarts_2667)" = 0 ] && [ "$(cat "$STATE/self-update.restart-deferred-count")" = "$floor_target 1" ] && grep -q "stage=pre-restart .* deferrals=1 target=$floor_target" "$STATE/self-update.log"'
mk_idle_2667
out="$(CCC_SELF_UPDATE_MAX_DEFER_SECONDS=0 run_selfup run 2>&1)"; rc=$?
ok "#2742 second busy recheck defers again" \
  '[ "$rc" = 8 ] && [ "$(hande_restarts_2667)" = 0 ] && [ "$(cat "$STATE/self-update.restart-deferred-count")" = "$floor_target 2" ]'
mk_idle_2667; : > "$STATE/self-update.log"
out="$(CCC_SELF_UPDATE_MAX_DEFER_SECONDS=0 run_selfup run 2>&1)"; rc=$?
ok "#2742 third busy recheck: the cap forces the restart" \
  '[ "$rc" = 0 ] && [ "$(hande_restarts_2667)" = 1 ] && grep -q "proceed reason=defer-cap-exceeded stage=pre-restart waited=[0-9]*s deferrals=2 " "$STATE/self-update.log"'
ok "#2742 verified activation drops the per-target deferral count" \
  '[ ! -e "$STATE/self-update.restart-deferred-count" ]'

# (d) busy at the recheck but the activation already waited past the cap → proceed.
busy_prepare_2667; mk_idle_2667; bump2142 recheck-cap-2667
: > "$TMP/systemctl.calls"; : > "$STATE/self-update.log"
out="$(CCC_SELF_UPDATE_MAX_DEFER_SECONDS=0 CCC_SELF_UPDATE_MIN_DEFER_TICKS=0 run_selfup run 2>&1)"; rc=$?
ok "#2667 deferral cap reached at the recheck proceeds with the restart" \
  '[ "$rc" = 0 ] && [ "$(hande_restarts_2667)" = 1 ] && grep -q "proceed reason=defer-cap-exceeded stage=pre-restart" "$STATE/self-update.log"'

# (e) --force bypasses the recheck like the first gate.
mk_idle_2667; bump2142 recheck-force-2667
: > "$TMP/systemctl.calls"; : > "$STATE/self-update.log"
out="$(run_selfup run --force 2>&1)"; rc=$?
ok "#2667 --force bypasses the pre-restart recheck" \
  '[ "$rc" = 0 ] && [ "$(hande_restarts_2667)" = 1 ] && ! grep -q "stage=pre-restart" "$STATE/self-update.log"'

# (f) the settle wait runs only when a gated health file exists; bad values refused.
mk_idle_2667; bump2142 recheck-settle-2667
: > "$TMP/systemctl.calls"
settle_t0=$SECONDS
out="$(CCC_SELF_UPDATE_PRE_RESTART_SETTLE_SECONDS=2 run_selfup run 2>&1)"; rc=$?
# shellcheck disable=SC2034  # settle_elapsed is read via eval inside ok()
settle_elapsed=$((SECONDS - settle_t0))
ok "#2667 settle wait precedes the recheck when the hande health file exists" \
  '[ "$rc" = 8 ] && [ "$settle_elapsed" -ge 2 ] && [ "$(hande_restarts_2667)" = 0 ]'
rm -f "$CLAUDE/self-update.prepare-cmd"; mk_idle_2667
run_selfup run >/dev/null 2>&1
out="$(CCC_SELF_UPDATE_PRE_RESTART_SETTLE_SECONDS=61 run_selfup run 2>&1)"; rc=$?
ok "#2667 settle above 60s is refused" '[ "$rc" = 2 ] && grep -q "PRE_RESTART_SETTLE_SECONDS must be an integer in 0..60" <<<"$out"'
rm -f "$HH2667" "$CLAUDE/self-update.services" "$PENDING_2667" "$STATE/self-update.deferred-since"
rm -rf "$STATE"/self-update-install-rollback.*
export CCC_SELF_UPDATE_HANDE_HEALTH_FILE="$TMP/no-such-hande-health.json"

# --- #2487: one operator-owned per-node prepare timeout file for both scripts --
# The prepare-cmd is the real termux-prepare-generation.sh (--status, read-only,
# fixture state dirs), so the test proves both scripts read the same value:
# the tool timeout T from the file, the self-update budget max(3600, T+300).
OPF="$TMP/termux-prepare-2487.env"
export CCC_TERMUX_PREPARE_ENV_FILE="$OPF"
opfile() { rm -f "$OPF"; printf '%s\n' "$@" > "$OPF"; chmod 600 "$OPF"; }
: > "$SEQ"
printf 'CCC_TERMUX_PREPARE_LOG=%s CCC_TERMUX_CCC_NODE_DIR=%s bash %s --status >> %s 2>&1\n' \
  "$TMP/tp2487.log" "$TMP/tp2487-cn" "$ROOT/scripts/termux-prepare-generation.sh" "$SEQ" > "$CLAUDE/self-update.prepare-cmd"
printf 'echo restart >> %s\n' "$SEQ" > "$CLAUDE/self-update.restart-cmd"
out="$(run_selfup status 2>&1)"
ok "no operator file: default budget, no warning" 'grep -q "prepare command: configured (timeout 3600s, source=default)" <<<"$out" && ! grep -q "prepare budget warning" <<<"$out"'
opfile '# slow node: full native build ~50 min' 'CCC_TERMUX_PREPARE_TIMEOUT=5400'
out="$(run_selfup status 2>&1)"
ok "valid file raises the budget to value+300, source=file" 'grep -q "prepare command: configured (timeout 5700s, source=file, termux_prepare_timeout=5400s)" <<<"$out"'
bump2142 prepare-file-5400
: > "$STATE/self-update.log"
out="$(run_selfup run 2>&1)"; rc=$?
ok "tick logs the file-derived budget at prepare begin" '[ "$rc" = 0 ] && grep -q "prepare begin timeout=5700s source=file termux_prepare_timeout=5400s target=$(git -C "$TMP/seed" rev-parse HEAD)" "$STATE/self-update.log"'
ok "the prepare-cmd (termux-prepare-generation.sh) read the same file value" 'grep -q "timeout=5400s source=file" "$SEQ" && grep -qx restart "$SEQ"'
out="$(CCC_SELF_UPDATE_PREPARE_COMMAND_TIMEOUT_SECONDS=1800 run_selfup status 2>&1)"
ok "explicit env budget overrides the file" 'grep -q "prepare command: configured (timeout 1800s, source=env)" <<<"$out"'
opfile 'CCC_TERMUX_PREPARE_TIMEOUT=1200'
out="$(run_selfup status 2>&1)"
ok "a file value below default-300 keeps the 3600s default (never lowered)" 'grep -q "prepare command: configured (timeout 3600s, source=default, termux_prepare_timeout=1200s)" <<<"$out"'
opfile 'CCC_TERMUX_PREPARE_TIMEOUT=6900'
bump2142 prepare-file-6900
: > "$STATE/self-update.log"; : > "$SEQ"
out="$(run_selfup run 2>&1)"; rc=$?
ok "the 6900s file cap yields exactly the 7200s budget cap and the run proceeds" '[ "$rc" = 0 ] && grep -q "prepare begin timeout=7200s source=file termux_prepare_timeout=6900s" "$STATE/self-update.log" && grep -q "timeout=6900s source=file" "$SEQ"'
opfile 'CCC_TERMUX_PREPARE_TIMEOUT=7000'
out="$(run_selfup status 2>&1)"
ok "too-large file value: default budget + warning in status" 'grep -q "prepare command: configured (timeout 3600s, source=default)" <<<"$out" && grep -q "prepare budget warning: .*not an integer in 1..6900; file ignored" <<<"$out"'
bump2142 prepare-file-bad
: > "$STATE/self-update.log"; : > "$SEQ"
out="$(run_selfup run 2>&1)"; rc=$?
ok "invalid file never aborts the tick: warned, default budget, both scripts on defaults" \
  '[ "$rc" = 0 ] && grep -q "prepare budget warning: .*file ignored" "$STATE/self-update.log" && grep -q "prepare begin timeout=3600s source=default target=" "$STATE/self-update.log" && grep -q "timeout=3300s source=default" "$SEQ"'
opfile 'CCC_TERMUX_PREPARE_TIMEOUT=5400'; chmod 644 "$OPF"
out="$(run_selfup status 2>&1)"
ok "group/world-readable file: default budget + warning" 'grep -q "prepare command: configured (timeout 3600s, source=default)" <<<"$out" && grep -q "has mode 644 (group/world access)" <<<"$out"'
rm -f "$OPF" "$CLAUDE/self-update.prepare-cmd" "$CLAUDE/self-update.restart-cmd" "$STATE/self-update.pending-activation.json"
rm -rf "$STATE"/self-update-install-rollback.*
export CCC_TERMUX_PREPARE_ENV_FILE="$TMP/no-such-termux-prepare.env"

# --- #2357: refresh drifted installed A2A handler copies ----------------------
# The installer copies the handlers; self-update must refresh copies that
# already exist (never install fresh), idempotently, without failing the
# update or restarting anything when the refresh itself fails.
CLAUDE="$TMP/claude-2357"; STATE="$CLAUDE/state"; mkdir -p "$STATE"
printf '%s\n' 'hermes-broker' > "$CLAUDE/self-update.services"
SBIN="$TMP/sbin-2357"; H2357="$TMP/home-2357"; mkdir -p "$SBIN" "$H2357"
cp "$HERE/install-a2a-review-handler.sh" "$TMP/seed/scripts/"
mapfile -t A2A_NAMES < <(bash "$TMP/seed/scripts/install-a2a-review-handler.sh" --list)
for n in "${A2A_NAMES[@]}"; do printf '#!/bin/sh\n# %s v2\n' "$n" > "$TMP/seed/scripts/$n"; done
bump2357() { echo "$1" > "$TMP/seed/a2a-$1.txt"; git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm "a2a-$1" && git -C "$TMP/seed" push -q origin main; }
run2357() { HOME="$H2357" CCC_A2A_HANDLER_SYSTEM_DEST="$SBIN" run_selfup run; }
same_as_checkout() { # <dest>: every listed handler equals the checkout copy
  local n; for n in "${A2A_NAMES[@]}"; do cmp -s "$REPO/scripts/$n" "$1/$n" || return 1; done
}
seed_old_copies() { # <dest>: the 09-10 shape — all files present, one stale
  local n; mkdir -p "$1"
  for n in "${A2A_NAMES[@]}"; do cp "$TMP/seed/scripts/$n" "$1/$n"; done
  printf '#!/bin/sh\n# 09-10\n' > "$1/skills-intake-revise-handler.sh"
}
ok "installer --list names the four handler files" '[ "${#A2A_NAMES[@]}" = 4 ] && printf "%s\n" "${A2A_NAMES[@]}" | qgrep -x a2a-intent-dispatcher.sh'

bump2357 not-installed
: > "$STATE/self-update.log"; : > "$TMP/systemctl.calls"
out="$(run2357 2>&1)"; rc=$?
ok "no installed copies: update ok and nothing is installed fresh" \
  '[ "$rc" = 0 ] && [ -z "$(ls -A "$SBIN")" ] && [ ! -e "$H2357/a2a-broker-worker" ]'
ok "no installed copies: both destinations logged as not-installed" \
  'grep -q "a2a-handlers skip reason=not-installed dest=$SBIN" "$STATE/self-update.log" && grep -q "a2a-handlers skip reason=not-installed dest=$H2357/a2a-broker-worker" "$STATE/self-update.log"'

seed_old_copies "$SBIN"
bump2357 drift
: > "$STATE/self-update.log"; : > "$TMP/systemctl.calls"; rm -f "$TMP/spool"/*.json
out="$(run2357 2>&1)"; rc=$?
ok "drifted copies are reinstalled from the checkout on a changed tick" \
  '[ "$rc" = 0 ] && same_as_checkout "$SBIN" && grep -q "a2a-handlers reinstall begin dest=$SBIN drift=skills-intake-revise-handler.sh" "$STATE/self-update.log" && grep -q "a2a-handlers reinstall ok dest=$SBIN" "$STATE/self-update.log"'
ok "reinstall keeps the installer backup of the stale copy" 'grep -lq "09-10" "$SBIN"/skills-intake-revise-handler.sh.bak-*'
ok "reinstall restarts nothing beyond the allowlisted services" '! grep -qv "hermes-broker" "$TMP/systemctl.calls"'
ok "completion notice and stdout mention the handler refresh" \
  'grep -q "A2A 핸들러 갱신 1곳" <<<"$out" && jq -r .text "$TMP/spool"/*SelfUpdate*.json | qgrep "A2A 핸들러 갱신 1곳"'
ok "drift refresh is not a doctor-visible abort" '! grep -q " abort reason=" "$STATE/self-update.log" && grep "^{" "$STATE/self-update.log" | tail -1 | jq -e ".result == \"ok\"" >/dev/null'

# shellcheck disable=SC2034  # baks_before is read via eval inside ok()
baks_before="$(compgen -G "$SBIN/*.bak-*" | wc -l)"
bump2357 idempotent
: > "$STATE/self-update.log"
out="$(run2357 2>&1)"; rc=$?
ok "current copies are left alone: no reinstall, no new backup" \
  '[ "$rc" = 0 ] && grep -q "a2a-handlers current dest=$SBIN files=4" "$STATE/self-update.log" && ! grep -q "reinstall" "$STATE/self-update.log" && [ "$(compgen -G "$SBIN/*.bak-*" | wc -l)" = "$baks_before" ]'

printf '#!/bin/sh\n# stale\n' > "$SBIN/a2a-intent-dispatcher.sh"
bump2357 opt-out
: > "$STATE/self-update.log"
out="$(CCC_SELF_UPDATE_A2A_HANDLERS=0 run2357 2>&1)"; rc=$?
ok "CCC_SELF_UPDATE_A2A_HANDLERS=0 skips the refresh" \
  '[ "$rc" = 0 ] && grep -q "a2a-handlers skip reason=env-disabled" "$STATE/self-update.log" && grep -q "# stale" "$SBIN/a2a-intent-dispatcher.sh"'
out="$(CCC_SELF_UPDATE_A2A_HANDLERS=0 run_selfup status 2>&1)"
ok "status reports the opt-out" 'grep -q "installed A2A handler refresh: disabled" <<<"$out"'

# Installer failure: a checkout whose installer lists the files but cannot
# install them. The update itself must still succeed and the copy stays put.
cp "$TMP/seed/scripts/install-a2a-review-handler.sh" "$TMP/real-installer-2357.sh"
cat > "$TMP/seed/scripts/install-a2a-review-handler.sh" <<'SH'
#!/usr/bin/env bash
[ "${1:-}" = "--list" ] && { printf '%s\n' a2a-intent-dispatcher.sh danso-review-agent.sh skills-intake-review-handler.sh skills-intake-revise-handler.sh; exit 0; }
echo "simulated install failure" >&2; exit 1
SH
bump2357 installer-fails
: > "$STATE/self-update.log"; : > "$TMP/systemctl.calls"; rm -f "$TMP/spool"/*.json
out="$(run2357 2>&1)"; rc=$?
ok "installer failure does not fail or roll back the update" \
  '[ "$rc" = 0 ] && [ "$(git -C "$REPO" rev-parse HEAD)" = "$(git -C "$TMP/seed" rev-parse HEAD)" ] && grep "^{" "$STATE/self-update.log" | tail -1 | jq -e ".result == \"ok\"" >/dev/null'
ok "installer failure is logged, warned and notified" \
  'grep -q "a2a-handlers reinstall failed dest=$SBIN rc=1" "$STATE/self-update.log" && grep -q "installed A2A handler refresh failed" <<<"$out" && jq -r .text "$TMP/spool"/*SelfUpdate*.json | qgrep "A2A 핸들러 갱신 실패"'
ok "installer failure leaves the installed copy untouched" 'grep -q "# stale" "$SBIN/a2a-intent-dispatcher.sh"'

# A zero exit that did not actually converge the files is still a failure.
cat > "$TMP/seed/scripts/install-a2a-review-handler.sh" <<'SH'
#!/usr/bin/env bash
[ "${1:-}" = "--list" ] && { printf '%s\n' a2a-intent-dispatcher.sh danso-review-agent.sh skills-intake-review-handler.sh skills-intake-revise-handler.sh; exit 0; }
exit 0
SH
bump2357 installer-lies
: > "$STATE/self-update.log"
out="$(run2357 2>&1)"; rc=$?
ok "a no-op installer exit 0 is caught by post-install verification" \
  '[ "$rc" = 0 ] && grep -q "a2a-handlers reinstall failed dest=$SBIN rc=99" "$STATE/self-update.log"'

# Unwritable destination (non-root tick, root-owned /usr/local/sbin): one skip
# log line, no notification, no failure. CI runs non-root, so chmod 0555 is the
# real check there; root ignores the mode, so a root run adds the test seam.
cp "$TMP/real-installer-2357.sh" "$TMP/seed/scripts/install-a2a-review-handler.sh"
chmod 0555 "$SBIN"
unwritable_seam=""
[ "$(id -u)" = 0 ] && unwritable_seam="$SBIN"
bump2357 not-writable
: > "$STATE/self-update.log"; rm -f "$TMP/spool"/*.json
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(CCC_SELF_UPDATE_A2A_HANDLERS_TEST_UNWRITABLE="$unwritable_seam" run2357 2>&1)"; rc=$?
chmod 0755 "$SBIN"
ok "unwritable dest is skipped with one log line and the update stays ok" \
  '[ "$rc" = 0 ] && [ "$(grep -c "a2a-handlers skip dest=$SBIN reason=not-writable" "$STATE/self-update.log")" = 1 ] && ! grep -q "a2a-handlers reinstall" "$STATE/self-update.log" && grep -q "# stale" "$SBIN/a2a-intent-dispatcher.sh"'
ok "unwritable dest raises no warning or notification" \
  '! grep -q "handler refresh failed" <<<"$out" && ! jq -r .text "$TMP/spool"/*SelfUpdate*.json 2>/dev/null | qgrep "A2A 핸들러 갱신 실패"'

# Termux / non-root destination: ~/a2a-broker-worker follows HOME.
rm -f "$SBIN"/*
seed_old_copies "$H2357/a2a-broker-worker"
bump2357 termux-dest
: > "$STATE/self-update.log"
run2357 >/dev/null 2>&1; rc=$?
ok "Termux-style ~/a2a-broker-worker copies are refreshed via HOME" \
  '[ "$rc" = 0 ] && same_as_checkout "$H2357/a2a-broker-worker" && grep -q "a2a-handlers reinstall ok dest=$H2357/a2a-broker-worker" "$STATE/self-update.log"'
ok "refreshing the home dest does not install into the empty system dest" '[ -z "$(ls -A "$SBIN")" ]'

# --- #1460: the same refresh runs on settled up-to-date ticks ------------------
# The tick that first pulls a commit runs the PREVIOUSLY installed script, so
# the first tick that pulled #2357 had no refresh step and every later tick was
# up-to-date: drifted copies stayed until main changed again. Simulate that
# bootstrap: a changed tick without the step (opt-out), then up-to-date ticks.
a2a_fail_notices() { # <sha>: queued handler-failure notices for that SHA
  jq -r .dedup "$TMP/spool"/*SelfUpdate*.json 2>/dev/null | grep -c "^SelfUpdate:a2a-handlers-fail-$1$"
}
seed_old_copies "$SBIN"
bump2357 bootstrap-gap
out="$(CCC_SELF_UPDATE_A2A_HANDLERS=0 run2357 2>&1)"; rc=$?
ok "bootstrap fixture: changed tick without the step leaves the drift" '[ "$rc" = 0 ] && grep -q "# 09-10" "$SBIN/skills-intake-revise-handler.sh"'
# shellcheck disable=SC2034  # setup_runs_before is read via eval inside ok()
setup_runs_before="$(wc -l < "$SETUP_MARKER")"
: > "$STATE/self-update.log"; : > "$TMP/systemctl.calls"; rm -f "$TMP/spool"/*.json
out="$(run2357 2>&1)"; rc=$?
ok "up-to-date tick reinstalls drifted copies (#1460)" \
  '[ "$rc" = 0 ] && grep -q "already up to date" <<<"$out" && same_as_checkout "$SBIN" && grep -q "a2a-handlers reinstall begin dest=$SBIN drift=skills-intake-revise-handler.sh tick=up-to-date" "$STATE/self-update.log" && grep -q "a2a-handlers reinstall ok dest=$SBIN tick=up-to-date" "$STATE/self-update.log"'
ok "up-to-date refresh runs no setup, restarts nothing, notifies nothing" \
  '[ "$(wc -l < "$SETUP_MARKER")" = "$setup_runs_before" ] && [ ! -s "$TMP/systemctl.calls" ] && ! compgen -G "$TMP/spool/*SelfUpdate*.json" >/dev/null'
ok "up-to-date refresh is reported on stdout and the tick still logs done" \
  'grep -q "A2A 핸들러 갱신 1곳" <<<"$out" && grep -q "done result=up-to-date sha=$(git -C "$REPO" rev-parse HEAD)" "$STATE/self-update.log"'

# shellcheck disable=SC2034  # baks_before is read via eval inside ok()
baks_before="$(compgen -G "$SBIN/*.bak-*" | wc -l)"
: > "$STATE/self-update.log"
out="$(run2357 2>&1)"; rc=$?
ok "up-to-date tick leaves current copies alone: no reinstall, no new backup" \
  '[ "$rc" = 0 ] && grep -q "a2a-handlers current dest=$SBIN files=4 tick=up-to-date" "$STATE/self-update.log" && ! grep -q "reinstall" "$STATE/self-update.log" && [ "$(compgen -G "$SBIN/*.bak-*" | wc -l)" = "$baks_before" ]'

rm -rf "${SBIN:?}"/* "$H2357/a2a-broker-worker"
: > "$STATE/self-update.log"
out="$(run2357 2>&1)"; rc=$?
ok "up-to-date tick never installs fresh" \
  '[ "$rc" = 0 ] && [ -z "$(ls -A "$SBIN")" ] && [ ! -e "$H2357/a2a-broker-worker" ] && grep -q "a2a-handlers skip reason=not-installed dest=$SBIN tick=up-to-date" "$STATE/self-update.log"'

seed_old_copies "$SBIN"
: > "$STATE/self-update.log"
out="$(CCC_SELF_UPDATE_A2A_HANDLERS=0 run2357 2>&1)"; rc=$?
ok "up-to-date tick honors CCC_SELF_UPDATE_A2A_HANDLERS=0" \
  '[ "$rc" = 0 ] && grep -q "a2a-handlers skip reason=env-disabled tick=up-to-date" "$STATE/self-update.log" && ! grep -q "a2a-handlers reinstall" "$STATE/self-update.log" && grep -q "# 09-10" "$SBIN/skills-intake-revise-handler.sh"'

# Healthy-runtime branch (health + restart command configured): same step.
printf 'exit 0\n' > "$CLAUDE/self-update.health-cmd"
printf 'touch %s\n' "$TMP/a2a-restart-should-not-run" > "$CLAUDE/self-update.restart-cmd"
: > "$STATE/self-update.log"
out="$(run2357 2>&1)"; rc=$?
ok "healthy-runtime up-to-date tick refreshes without restarting" \
  '[ "$rc" = 0 ] && [ ! -e "$TMP/a2a-restart-should-not-run" ] && same_as_checkout "$SBIN" && grep -q "a2a-handlers reinstall ok dest=$SBIN tick=up-to-date" "$STATE/self-update.log" && grep -q "done result=up-to-date sha=.* runtime=healthy" "$STATE/self-update.log"'

# Recovery branch: runtime down, the one recovery restart succeeds -> settled.
seed_old_copies "$SBIN"
rm -f "$TMP/a2a-runtime-up"
printf '[ -f %s ]\n' "$TMP/a2a-runtime-up" > "$CLAUDE/self-update.health-cmd"
printf 'touch %s\n' "$TMP/a2a-runtime-up" > "$CLAUDE/self-update.restart-cmd"
: > "$STATE/self-update.log"
out="$(run2357 2>&1)"; rc=$?
ok "up-to-date tick refreshes after a successful recovery restart" \
  '[ "$rc" = 0 ] && grep -q "\"result\":\"runtime-recovered\"" "$STATE/self-update.log" && same_as_checkout "$SBIN" && grep -q "a2a-handlers reinstall ok dest=$SBIN tick=up-to-date" "$STATE/self-update.log"'

# Recovery restart FAILS (exit 7): not a settled tick — no refresh.
seed_old_copies "$SBIN"
rm -f "$TMP/a2a-runtime-up"
printf 'exit 1\n' > "$CLAUDE/self-update.restart-cmd"
: > "$STATE/self-update.log"
out="$(run2357 2>&1)"; rc=$?
ok "failed recovery restart (exit 7) does not run the refresh" \
  '[ "$rc" = 7 ] && ! grep -q "a2a-handlers" "$STATE/self-update.log" && grep -q "# 09-10" "$SBIN/skills-intake-revise-handler.sh"'
rm -f "$CLAUDE/self-update.health-cmd" "$CLAUDE/self-update.restart-cmd" "$TMP/a2a-runtime-up"
rm -rf "$STATE"/self-update-install-rollback.*

# A refusing tick (unsafe pending-activation record, exit 14) never refreshes.
A2A_PENDING="$STATE/self-update.pending-activation.json"
[ -e "$A2A_PENDING" ] && mv "$A2A_PENDING" "$TMP/a2a-pending.bak"
printf '{"schema":"ccc.self-update.activation.v1","target_sha":"trunc' > "$A2A_PENDING"; chmod 600 "$A2A_PENDING"
: > "$STATE/self-update.log"
out="$(run2357 2>&1)"; rc=$?
ok "pending-unsafe up-to-date tick (exit 14) does not run the refresh" \
  '[ "$rc" = 14 ] && ! grep -q "a2a-handlers" "$STATE/self-update.log" && grep -q "# 09-10" "$SBIN/skills-intake-revise-handler.sh"'
rm -f "$A2A_PENDING"; [ -e "$TMP/a2a-pending.bak" ] && mv "$TMP/a2a-pending.bak" "$A2A_PENDING"

# A deferred tick (in-checkout worktree gate, exit 8) never refreshes.
mkdir -p "$REPO/.claude/worktrees/a2a-wip"
: > "$STATE/self-update.log"
out="$(run2357 2>&1)"; rc=$?
ok "deferred up-to-date tick (exit 8) does not run the refresh" \
  '[ "$rc" = 8 ] && ! grep -q "a2a-handlers" "$STATE/self-update.log" && grep -q "# 09-10" "$SBIN/skills-intake-revise-handler.sh"'
rm -rf "$REPO/.claude"

# Installer failure on up-to-date ticks: one notice per SHA, not per tick.
cat > "$TMP/seed/scripts/install-a2a-review-handler.sh" <<'SH'
#!/usr/bin/env bash
[ "${1:-}" = "--list" ] && { printf '%s\n' a2a-intent-dispatcher.sh danso-review-agent.sh skills-intake-review-handler.sh skills-intake-revise-handler.sh; exit 0; }
echo "simulated install failure" >&2; exit 1
SH
bump2357 uptodate-installer-fails
CCC_SELF_UPDATE_A2A_HANDLERS=0 run2357 >/dev/null 2>&1
# shellcheck disable=SC2034  # a2a_sha is read via eval inside ok()
a2a_sha="$(git -C "$REPO" rev-parse HEAD)"
: > "$STATE/self-update.log"; rm -f "$TMP/spool"/*.json
out="$(run2357 2>&1)"; rc=$?
ok "up-to-date installer failure: exit 0, logged, warned, notified once" \
  '[ "$rc" = 0 ] && grep -q "a2a-handlers reinstall failed dest=$SBIN rc=1 tick=up-to-date" "$STATE/self-update.log" && grep -q "installed A2A handler refresh failed" <<<"$out" && [ "$(a2a_fail_notices "$a2a_sha")" = 1 ] && jq -r .text "$TMP/spool"/*SelfUpdate*.json | qgrep "A2A 핸들러 갱신 실패"'
: > "$STATE/self-update.log"
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(run2357 2>&1)"; rc=$?
ok "second up-to-date tick at the same SHA does not notify again" \
  '[ "$rc" = 0 ] && grep -q "a2a-handlers reinstall failed dest=$SBIN rc=1 tick=up-to-date" "$STATE/self-update.log" && grep -q "a2a-handlers notify=suppressed reason=already-notified sha=$a2a_sha tick=up-to-date" "$STATE/self-update.log" && [ "$(a2a_fail_notices "$a2a_sha")" = 1 ]'
ok "once-per-SHA marker names the notified SHA" '[ "$(head -n1 "$STATE/self-update.a2a-handlers-notified")" = "$a2a_sha" ]'
cp "$TMP/real-installer-2357.sh" "$TMP/seed/scripts/install-a2a-review-handler.sh"
bump2357 uptodate-installer-fixed
: > "$STATE/self-update.log"
run2357 >/dev/null 2>&1; rc=$?
ok "a clean refresh clears the once-per-SHA marker" \
  '[ "$rc" = 0 ] && same_as_checkout "$SBIN" && [ ! -e "$STATE/self-update.a2a-handlers-notified" ]'

# --- #2791: Termux-native worker serving≠installed is logged, never acted on --
# The native worker is no systemd unit (#2138 gate/restart cannot reach it), so
# a worker older than the dist/worker.js it runs only earns a log line.
cp "$HERE/lib/a2a-native-worker-stale.sh" "$TMP/seed/scripts/lib/"
bump2357 native-worker-stale
NW2791="$TMP/nw-2791/dist/worker.js"; mkdir -p "${NW2791%/*}"; : > "$NW2791"
python3 -c 'import time; time.sleep(600)' "$NW2791" &
NW2791_PID=$!
sleep 0.3
python3 -c 'import os, sys, time; t = time.time() + 120; os.utime(sys.argv[1], (t, t))' "$NW2791"
nw_line() { grep -F "native-worker-stale kind=worker pids=$NW2791_PID " "$STATE/self-update.log" | grep -F "file=$NW2791 tick=$1 action=none (#2791)"; }
: > "$STATE/self-update.log"; rm -f "$TMP/spool"/*.json
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK=1 run2357 2>&1)"; rc=$?
ok "changed tick logs a stale native worker without failing" '[ "$rc" = 0 ] && nw_line changed >/dev/null'
ok "stale native worker is log-only: not on stdout, no notification" \
  '! grep -q "native-worker-stale" <<<"$out" && ! { compgen -G "$TMP/spool/*.json" >/dev/null && grep -l "native-worker" "$TMP/spool"/*.json >/dev/null 2>&1; } && kill -0 "$NW2791_PID"'
: > "$STATE/self-update.log"
TERMUX_VERSION=0.118.0 run2357 >/dev/null 2>&1; rc=$?
ok "auto mode checks on Termux (up-to-date tick)" '[ "$rc" = 0 ] && nw_line up-to-date >/dev/null'
: > "$STATE/self-update.log"
TERMUX_VERSION='' PREFIX=/usr run2357 >/dev/null 2>&1; rc=$?
ok "auto mode stays silent off Termux" '[ "$rc" = 0 ] && ! grep -q "native-worker-stale" "$STATE/self-update.log"'
: > "$STATE/self-update.log"
TERMUX_VERSION=0.118.0 CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK=0 run2357 >/dev/null 2>&1; rc=$?
ok "CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK=0 disables the check" '[ "$rc" = 0 ] && ! grep -q "native-worker-stale" "$STATE/self-update.log"'

# --- #2791 stage 2b: opt-in idle-gated supervisor restart ---------------------
# Only a stale supervise loop of THIS checkout is restarted, only with
# CCC_SELF_UPDATE_NATIVE_SUPERVISOR_RESTART=1, and only through the harness's
# `restart-supervisor --if-idle`. A stale worker.js stays warn-only (its
# restart belongs to the deploy script). The checkout's harness is a recorder.
cat > "$TMP/seed/scripts/a2a-termux-native-worker.sh" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$TMP/nw-harness.calls"
rc="\$(cat "$TMP/nw-harness.rc" 2>/dev/null || echo 0)"
echo "restart-supervisor: result=fake rc=\$rc"
exit "\$rc"
EOF
bump2357 native-supervisor-restart
CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK=0 run2357 >/dev/null 2>&1
NWSUP="$REPO/scripts/a2a-termux-native-worker.sh"
python3 -c 'import time; time.sleep(600)' "$NWSUP" supervise --env-file /x &
NWSUP_PID=$!
sleep 0.3
python3 -c 'import os, sys, time; t = time.time() + 120; os.utime(sys.argv[1], (t, t))' "$NWSUP"
sup_line() { grep -F "native-worker-stale kind=supervise pids=$NWSUP_PID " "$STATE/self-update.log" | grep -F "file=$(realpath "$NWSUP") tick=up-to-date action=$1 (#2791)"; }
: > "$STATE/self-update.log"; rm -f "$TMP/nw-harness.calls" "$TMP/nw-harness.rc"
CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK=1 run2357 >/dev/null 2>&1; rc=$?
ok "stale supervise loop is warn-only by default (no restart call)" \
  '[ "$rc" = 0 ] && sup_line none >/dev/null && [ ! -e "$TMP/nw-harness.calls" ]'
: > "$STATE/self-update.log"
CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK=1 CCC_SELF_UPDATE_NATIVE_SUPERVISOR_RESTART=1 run2357 >/dev/null 2>&1; rc=$?
ok "opt-in: stale supervise loop triggers restart-supervisor --if-idle once" \
  '[ "$rc" = 0 ] && sup_line restart-supervisor >/dev/null && [ "$(cat "$TMP/nw-harness.calls")" = "restart-supervisor --if-idle" ]'
ok "opt-in: the result is logged" \
  'grep -qF "native-supervisor-restart result=ok rc=0 tick=up-to-date detail=restart-supervisor: result=fake rc=0 (#2791)" "$STATE/self-update.log"'
ok "opt-in: a stale worker.js stays action=none (deploy-side restart)" 'nw_line up-to-date >/dev/null'
: > "$STATE/self-update.log"; rm -f "$TMP/nw-harness.calls"; echo 10 > "$TMP/nw-harness.rc"
CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK=1 CCC_SELF_UPDATE_NATIVE_SUPERVISOR_RESTART=1 run2357 >/dev/null 2>&1; rc=$?
ok "opt-in: a busy worker defers the restart without failing the tick" \
  '[ "$rc" = 0 ] && grep -qF "native-supervisor-restart result=deferred-busy rc=10 tick=up-to-date" "$STATE/self-update.log"'
# Owner decision 2026-11-27: the per-node opt-in may also be the operator file
# ~/.claude/self-update.native-supervisor-restart. The env var, when set, wins
# (same precedence as self-update.notify): `0` keeps a node off despite the file.
NWSUP_OPTIN="$CLAUDE/self-update.native-supervisor-restart"
: > "$NWSUP_OPTIN"
: > "$STATE/self-update.log"; rm -f "$TMP/nw-harness.calls" "$TMP/nw-harness.rc"
CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK=1 run2357 >/dev/null 2>&1; rc=$?
ok "opt-in file (env unset): stale supervise loop triggers restart-supervisor --if-idle" \
  '[ "$rc" = 0 ] && sup_line restart-supervisor >/dev/null && [ "$(cat "$TMP/nw-harness.calls")" = "restart-supervisor --if-idle" ]'
: > "$STATE/self-update.log"; rm -f "$TMP/nw-harness.calls"
CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK=1 CCC_SELF_UPDATE_NATIVE_SUPERVISOR_RESTART=0 run2357 >/dev/null 2>&1; rc=$?
ok "env =0 wins over the opt-in file (warn only, no restart call)" \
  '[ "$rc" = 0 ] && sup_line none >/dev/null && [ ! -e "$TMP/nw-harness.calls" ]'
: > "$STATE/self-update.log"; rm -f "$TMP/nw-harness.calls"
CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK=1 CCC_SELF_UPDATE_NATIVE_SUPERVISOR_RESTART='' run2357 >/dev/null 2>&1; rc=$?
ok "an empty env var counts as unset (the opt-in file decides)" \
  '[ "$rc" = 0 ] && sup_line restart-supervisor >/dev/null && [ -e "$TMP/nw-harness.calls" ]'
kill -KILL "$NWSUP_PID" 2>/dev/null || true; wait "$NWSUP_PID" 2>/dev/null || true
# Owner decision 2026-11-27: a changed lib/a2a-supervisor-identity.sh (sourced
# by the supervise script) alone makes the loop stale, and the opt-in restart
# still matches it (changed= sits before file=, which stays last).
mkdir -p "$TMP/seed/scripts/lib"
printf '# fake identity lib\n' > "$TMP/seed/scripts/lib/a2a-supervisor-identity.sh"
bump2357 native-supervisor-identity-lib
CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK=0 run2357 >/dev/null 2>&1
NWLIB="$REPO/scripts/lib/a2a-supervisor-identity.sh"
python3 -c 'import os, sys; [os.utime(p, (946684800, 946684800)) for p in sys.argv[1:]]' "$NWSUP" "$NWLIB"
sleep 1.1
python3 -c 'import time; time.sleep(600)' "$NWSUP" supervise --env-file /x &
NWSUP_PID=$!
sleep 0.3
: > "$STATE/self-update.log"; rm -f "$TMP/nw-harness.calls"
CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK=1 run2357 >/dev/null 2>&1; rc=$?
ok "unchanged script + identity lib: no supervise warning, no restart" \
  '[ "$rc" = 0 ] && ! grep -qF "kind=supervise pids=$NWSUP_PID " "$STATE/self-update.log" && [ ! -e "$TMP/nw-harness.calls" ]'
python3 -c 'import os, sys, time; t = time.time() + 120; os.utime(sys.argv[1], (t, t))' "$NWLIB"
: > "$STATE/self-update.log"; rm -f "$TMP/nw-harness.calls"
CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK=1 run2357 >/dev/null 2>&1; rc=$?
ok "identity lib changed after start: logged with changed=<lib> and restarted under the opt-in file" \
  '[ "$rc" = 0 ] && grep -F "native-worker-stale kind=supervise pids=$NWSUP_PID " "$STATE/self-update.log" | qgrep -F "changed=$(realpath "$NWLIB") file=$(realpath "$NWSUP") tick=up-to-date action=restart-supervisor (#2791)" && [ "$(cat "$TMP/nw-harness.calls")" = "restart-supervisor --if-idle" ]'
rm -f "$NWSUP_OPTIN"
kill -KILL "$NWSUP_PID" 2>/dev/null || true; wait "$NWSUP_PID" 2>/dev/null || true
# A stale supervise loop of another checkout is not ours to restart.
NWOTHER="$TMP/nw-other/scripts/a2a-termux-native-worker.sh"; mkdir -p "${NWOTHER%/*}"; : > "$NWOTHER"
python3 -c 'import time; time.sleep(600)' "$NWOTHER" supervise --env-file /x &
NWOTHER_PID=$!
sleep 0.3
python3 -c 'import os, sys, time; t = time.time() + 120; os.utime(sys.argv[1], (t, t))' "$NWOTHER"
: > "$STATE/self-update.log"; rm -f "$TMP/nw-harness.calls" "$TMP/nw-harness.rc"
CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK=1 CCC_SELF_UPDATE_NATIVE_SUPERVISOR_RESTART=1 run2357 >/dev/null 2>&1; rc=$?
ok "opt-in: another checkout's stale supervise loop is only warned about" \
  '[ "$rc" = 0 ] && grep -F "kind=supervise pids=$NWOTHER_PID " "$STATE/self-update.log" | qgrep "action=none" && [ ! -e "$TMP/nw-harness.calls" ]'
kill -KILL "$NWOTHER_PID" 2>/dev/null || true; wait "$NWOTHER_PID" 2>/dev/null || true
kill -KILL "$NW2791_PID" 2>/dev/null || true; wait "$NW2791_PID" 2>/dev/null || true
rm -f "$CLAUDE/self-update.services"

# --- #3185: a failed restart rolls back the venv generation the prepare switched
# The prepare-cmd is the real scripts/bridge-venv-generation.sh (#3069) with its
# test seams (no-op bootstrap, `pass` smoke, no pip check), so the switch, the
# venv.prev record and `--rollback` are the shipped code. Every bump changes the
# lock, so each changed tick builds a new generation and moves bridge/venv. The
# fake systemctl fails `restart ccc-hande-bridge.service` while bridge/venv
# points at a target matching a line of $TMP/gate3185.bad.
# The settings-load preflight runs bridge/venv/bin/python once that exists; the
# fixture venv is a bare interpreter, so keep that check (covered above) out.
export CCC_SELF_UPDATE_BRIDGE_SETTINGS_CHECK=0
unset REPO_OVERRIDE
rm -f "$CLAUDE/self-update.restart-cmd" "$CLAUDE/self-update.health-cmd" "$CLAUDE/self-update.prepare-cmd"
mkdir -p "$TMP/seed/bridge" "$TMP/seed/scripts"
cp "$ROOT/bridge/.gitignore" "$TMP/seed/bridge/.gitignore"
cp "$ROOT/scripts/bridge-venv-generation.sh" "$TMP/seed/scripts/bridge-venv-generation.sh"
printf 'import sys\nsys.exit(0)\n' > "$TMP/noop-bootstrap-3185.py"
bump3185() { # <tag>: a new commit whose lock differs, so the next prepare builds a generation
  echo "$1" > "$TMP/seed/v3185-$1.txt"
  printf 'pkg==%s\n' "$1" > "$TMP/seed/bridge/requirements.lock.txt"
  git -C "$TMP/seed" add -A && git -C "$TMP/seed" commit -qm "v3185-$1" && git -C "$TMP/seed" push -q origin main
}
reset3185() {
  : > "$TMP/systemctl.calls"; : > "$STATE/self-update.log"; rm -f "$TMP/spool"/*.json
  rm -f "$STATE/self-update.pending-activation.json" "$STATE/self-update.activation-notified"
  rm -rf "$STATE"/self-update-install-rollback.*
}
prep3185() { printf 'CCC_BRIDGE_VENV_BOOTSTRAP=%s CCC_BRIDGE_VENV_SMOKE=pass CCC_BRIDGE_VENV_PIP_CHECK=0 exec bash "$CCC_SELF_UPDATE_REPO_DIR/scripts/bridge-venv-generation.sh"\n' "$TMP/noop-bootstrap-3185.py" > "$CLAUDE/self-update.prepare-cmd"; }
venv3185() { readlink "$REPO/bridge/venv"; }
prev3185() { basename "$(head -n 1 "$REPO/bridge/venv.prev" 2>/dev/null)"; }
hande3185() { grep -c "^restart ccc-hande-bridge.service" "$TMP/systemctl.calls"; }
audit3185() { grep "^{" "$STATE/self-update.log" | tail -1; }
notice3185() { jq -r .text "$TMP/spool"/*SelfUpdate*.json 2>/dev/null; }
printf '%s\n' 'system:ccc-hande-bridge.service' > "$CLAUDE/self-update.services"
rm -f "$TMP/gate3185.bad"
bump3185 base; reset3185
run_selfup run >/dev/null 2>&1; rc=$?
# The checkout now ignores the venv paths; the node's in-place venv appears.
mkdir -p "$REPO/bridge/venv/bin"; ln -s "$(command -v python3)" "$REPO/bridge/venv/bin/python"
ok "#3185 fixture: base tick ok and the in-place venv leaves the tree clean" \
  '[ "$rc" = 0 ] && [ -z "$(git -C "$REPO" status --porcelain)" ] && [ -d "$REPO/bridge/venv" ] && [ ! -L "$REPO/bridge/venv" ]'

# (a) first switch (in-place dir -> venvs/<key>) fails at the restart: rolled back
# to venvs/legacy-*, the hande unit comes back, the update still counts as failed.
prep3185; printf '%s\n' 'venvs/[0-9a-f]*' > "$TMP/gate3185.bad"
bump3185 first; reset3185
run_selfup run >/dev/null 2>&1; rc=$?
ok "#3185 switched venv + failed restart: exit 7, prepare switch logged" \
  '[ "$rc" = 7 ] && grep -q "prepare venv-switched from=in-place to=[0-9a-f]\{12\} (#3185)" "$STATE/self-update.log"'
ok "#3185 bridge/venv points back at the moved in-place venv, the new generation is venv.prev" \
  '[[ "$(venv3185)" == venvs/legacy-* ]] && [[ "$(prev3185)" =~ ^[0-9a-f]{12}$ ]] && [ -f "$REPO/bridge/venvs/$(prev3185)/.ready" ]'
ok "#3185 failed units restarted once more after the rollback (2 failed attempts + 1)" '[ "$(hande3185)" = 3 ]'
ok "#3185 log says recovery=venv-rollback-ok" \
  'grep -q "recovery=venv-rollback-ok restored=legacy-.* failed=[0-9a-f]\{12\} (#3185)" "$STATE/self-update.log"'
ok "#3185 audit: restart-failures with venv_rollback ok and the retried unit marked" \
  'audit3185 | jq -e ".result == \"restart-failures\" and .venv_rollback.result == \"venv-rollback-ok\" and .venv_rollback.previous == \"in-place\" and (.venv_rollback.venv | startswith(\"legacy-\")) and (.venv_rollback.new | test(\"^[0-9a-f]{12}$\")) and ([.services[] | select(.name == \"ccc-hande-bridge.service\")] == [{name:\"ccc-hande-bridge.service\", ok:true, scope:\"system\", venv_rollback:true}])" >/dev/null'
ok "#3185 notice names the rollback and the previous generation serving" \
  'notice3185 | qgrep -F "서비스 1개 재시작 실패" && notice3185 | qgrep -F "직전 세대(legacy-" && notice3185 | qgrep -F "다시 재시작해 복구됨"'
ok "#3185 still a failed activation: pending restart-failed, switch record dropped" \
  '[ "$(jq -r .outcome "$STATE/self-update.pending-activation.json")" = restart-failed ] && [ ! -e "$STATE/self-update.venv-switch" ]'
ok "#3185 the tree stays clean after switch and rollback" '[ -z "$(git -C "$REPO" status --porcelain)" ]'

# (b) a restart failure on a tick whose prepare did not move the venv is not ours.
rm -f "$CLAUDE/self-update.prepare-cmd"; printf '%s\n' '*' > "$TMP/gate3185.bad"
# shellcheck disable=SC2034  # read via eval inside ok()
venv_b="$(venv3185)"
bump3185 noswitch; reset3185
run_selfup run >/dev/null 2>&1; rc=$?
ok "#3185 restart failure without a venv switch: no rollback, nothing recorded" \
  '[ "$rc" = 7 ] && [ "$(venv3185)" = "$venv_b" ] && [ "$(hande3185)" = 2 ] && ! grep -q "venv-rollback\|venv-switched" "$STATE/self-update.log" && audit3185 | jq -e "has(\"venv_rollback\") | not" >/dev/null && ! notice3185 | qgrep -F "venv"'

# (c) rolled back, but the previous generation fails too: left there, reported.
prep3185
bump3185 bothfail; reset3185
run_selfup run >/dev/null 2>&1; rc=$?
ok "#3185 both generations fail: venv-rollback-failed reason=restart, left on the previous one" \
  '[ "$rc" = 7 ] && [ "$(venv3185)" = "$venv_b" ] && [ "$(hande3185)" = 4 ] && grep -q "recovery=venv-rollback-failed reason=restart restored=legacy-" "$STATE/self-update.log" && audit3185 | jq -e ".venv_rollback.result == \"venv-rollback-failed\" and .venv_rollback.reason == \"restart\"" >/dev/null'
ok "#3185 notice says the rollback did not help" 'notice3185 | qgrep -F "되돌렸으나 다시 재시작해도 실패(ccc-hande-bridge.service)"'

# (d) operator switch off: skipped, the new generation stays.
bump3185 disabled; reset3185
CCC_SELF_UPDATE_VENV_ROLLBACK=0 run_selfup run >/dev/null 2>&1; rc=$?
ok "#3185 CCC_SELF_UPDATE_VENV_ROLLBACK=0: skipped reason=disabled, venv stays on the new generation" \
  '[ "$rc" = 7 ] && [[ "$(venv3185)" =~ ^venvs/[0-9a-f]{12}$ ]] && [ "$(hande3185)" = 2 ] && grep -q "recovery=venv-rollback-skipped reason=disabled" "$STATE/self-update.log" && audit3185 | jq -e ".venv_rollback.result == \"venv-rollback-skipped\" and .venv_rollback.reason == \"disabled\"" >/dev/null && notice3185 | qgrep -F "되돌림 건너뜀(꺼짐"'
ok "#3185 status shows the switch" \
  'o="$(CCC_SELF_UPDATE_VENV_ROLLBACK=0 run_selfup status 2>&1)"; grep -q "bridge venv auto-rollback after a failed restart: off" <<<"$o" && o="$(run_selfup status 2>&1)" && grep -q "bridge venv auto-rollback after a failed restart: on" <<<"$o"'

# (e) another bridge frontend came back on the new generation: leave the venv.
printf '%s\n' 'system:ccc-hande-bridge.service' 'system:ccc-telegram-bridge.service' > "$CLAUDE/self-update.services"
bump3185 serving; reset3185
run_selfup run >/dev/null 2>&1; rc=$?
# shellcheck disable=SC2034  # read via eval inside ok()
venv_e="$(venv3185)"
ok "#3185 a frontend serving on the new generation: skipped reason=frontend-serving, no retry" \
  '[ "$rc" = 7 ] && [[ "$venv_e" =~ ^venvs/[0-9a-f]{12}$ ]] && [ "$(hande3185)" = 2 ] && grep -q "recovery=venv-rollback-skipped reason=frontend-serving" "$STATE/self-update.log"'
# A failed unit that is not a bridge frontend does not touch the venv either.
printf '%s\n' 'system:ccc-hande-bridge.service' 'bad-sidecar' > "$CLAUDE/self-update.services"
: > "$TMP/gate3185.bad"
bump3185 sidecar; reset3185
run_selfup run >/dev/null 2>&1; rc=$?
ok "#3185 only a non-bridge unit failed: skipped reason=no-bridge-failed" \
  '[ "$rc" = 7 ] && [ "$(venv3185)" != "$venv_e" ] && grep -q "recovery=venv-rollback-skipped reason=no-bridge-failed" "$STATE/self-update.log" && [ "$(grep -c "^restart bad-sidecar" "$TMP/systemctl.calls")" = 2 ]'
printf '%s\n' 'system:ccc-hande-bridge.service' > "$CLAUDE/self-update.services"

# (f) the switch survives a pre-restart deferral (#2667): the tick that resumes the
# restart rolls back the generation the deferring tick switched to.
HH3185="$TMP/hande-health-3185.json"
export CCC_SELF_UPDATE_HANDE_HEALTH_FILE="$HH3185"
printf '{"updated_at":"%s","workload":{"active_requests":0,"oldest_request_age_seconds":0}}' "$(now_iso)" > "$HH3185"
cat > "$TMP/prep-busy-3185.sh" <<SH
#!/usr/bin/env bash
CCC_BRIDGE_VENV_BOOTSTRAP="$TMP/noop-bootstrap-3185.py" CCC_BRIDGE_VENV_SMOKE=pass CCC_BRIDGE_VENV_PIP_CHECK=0 \
  bash "\$CCC_SELF_UPDATE_REPO_DIR/scripts/bridge-venv-generation.sh" || exit
printf '{"updated_at":"%s","workload":{"active_requests":1,"oldest_request_age_seconds":5}}' "\$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$HH3185"
SH
printf 'bash %s\n' "$TMP/prep-busy-3185.sh" > "$CLAUDE/self-update.prepare-cmd"
# shellcheck disable=SC2034  # read via eval inside ok()
venv_f0="$(venv3185)"
bump3185 deferred; reset3185
run_selfup run >/dev/null 2>&1; rc=$?
venv_f1="$(venv3185)"
ok "#3185 deferring tick: switched, nothing restarted, switch kept for the resume" \
  '[ "$rc" = 8 ] && [ "$venv_f1" != "$venv_f0" ] && [ "$(hande3185)" = 0 ] && [ "$(sed -n "s/^to=//p" "$STATE/self-update.venv-switch")" = "link:$venv_f1" ]'
printf '%s\n' "$venv_f1" > "$TMP/gate3185.bad"
prep3185
printf '{"updated_at":"%s","workload":{"active_requests":0,"oldest_request_age_seconds":0}}' "$(now_iso)" > "$HH3185"
: > "$TMP/systemctl.calls"; : > "$STATE/self-update.log"; rm -f "$TMP/spool"/*.json
run_selfup run >/dev/null 2>&1; rc=$?
ok "#3185 resumed tick: carried switch, rolled back to the deferring tick's previous venv, hande back" \
  '[ "$rc" = 7 ] && grep -q "venv-switch carried from the deferred tick" "$STATE/self-update.log" && [ "$(venv3185)" = "$venv_f0" ] && [ "$(hande3185)" = 3 ] && grep -q "recovery=venv-rollback-ok" "$STATE/self-update.log" && [ ! -e "$STATE/self-update.venv-switch" ]'
rm -f "$HH3185"; export CCC_SELF_UPDATE_HANDE_HEALTH_FILE="$TMP/no-such-hande-health.json"

# (g) external restart command path. A command that already tried the pointer
# rollback (#2935 B) wins: the venv is left alone. Otherwise the venv goes back
# and the command runs once more.
rm -f "$CLAUDE/self-update.services" "$TMP/gate3185.bad"
cat > "$TMP/ext-3185.sh" <<SH
#!/usr/bin/env bash
echo ext >> "$TMP/ext-3185.calls"
t="\$(readlink "$REPO/bridge/venv")"
[ "\$t" = "\$(cat "$TMP/ext-3185.good")" ] && exit 0
[ -f "$TMP/ext-3185.pointer" ] && printf 'ccc-restart-outcome: {"schema":"ccc.restart-outcome.v1","candidate":"start-error","recovery":"pointer-rollback-ok","serving":"available"}\n'
exit 3
SH
printf 'bash %s\n' "$TMP/ext-3185.sh" > "$CLAUDE/self-update.restart-cmd"
venv3185 > "$TMP/ext-3185.good"; : > "$TMP/ext-3185.pointer"; : > "$TMP/ext-3185.calls"
bump3185 ext-pointer; reset3185
run_selfup run >/dev/null 2>&1; rc=$?
ok "#3185 external path after a pointer rollback: skipped reason=pointer-rollback, one command run" \
  '[ "$rc" = 7 ] && [ "$(wc -l < "$TMP/ext-3185.calls")" = 1 ] && grep -q "recovery=venv-rollback-skipped reason=pointer-rollback" "$STATE/self-update.log" && audit3185 | jq -e ".restart_outcome.recovery == \"pointer-rollback-ok\" and .venv_rollback.reason == \"pointer-rollback\"" >/dev/null'
rm -f "$TMP/ext-3185.pointer"; venv3185 > "$TMP/ext-3185.good"; : > "$TMP/ext-3185.calls"
bump3185 ext-retry; reset3185
run_selfup run >/dev/null 2>&1; rc=$?
ok "#3185 external path: rolled back, the command ran again and succeeded" \
  '[ "$rc" = 7 ] && [ "$(wc -l < "$TMP/ext-3185.calls")" = 2 ] && [ "$(venv3185)" = "$(cat "$TMP/ext-3185.good")" ] && audit3185 | jq -e ".failure_kind == \"command-failed\" and .venv_rollback.result == \"venv-rollback-ok\" and ([.services[] | select(.name == \"external-restart\") | .ok] == [false, true])" >/dev/null && notice3185 | qgrep -F "외부 재시작 명령이 실패했습니다" && notice3185 | qgrep -F "다시 재시작해 복구됨"'
rm -f "$CLAUDE/self-update.restart-cmd" "$CLAUDE/self-update.prepare-cmd" "$STATE/self-update.pending-activation.json"
rm -rf "$STATE"/self-update-install-rollback.*
unset CCC_SELF_UPDATE_BRIDGE_SETTINGS_CHECK

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
