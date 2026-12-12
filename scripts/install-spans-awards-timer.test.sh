#!/usr/bin/env bash
# Hermetic tests for scripts/install-spans-awards-timer.sh (#3125): dry-run by
# default, the unit contents, input gates, apply and uninstall against a temp
# unit folder with a stub systemctl. Nothing here runs the awards.
# shellcheck disable=SC2034  # test variables are read inside the eval'd ok() conditions
set -uo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
I="$DIR/install-spans-awards-timer.sh"
ROOT="$(cd "$DIR/.." && pwd)"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$ROOT/claude/hooks/lib/test-stub.sh"
ccc_test_reset_hook_env
pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }

UNITS="$TMP/units"; LOG="$TMP/systemctl.log"; ST="$TMP/home/.claude/state"
mkdir -p "$TMP/bin" "$ST" "$TMP/home/.claude/hooks/lib"
write_exec_stub "$TMP/bin/systemctl" <<'EOF'
printf '%s\n' "$*" >> "$LOG"
EOF
export LOG
inst() { HOME="$TMP/home" CCC_STATE_DIR="$ST" CCC_SYSTEMD_DIR="$UNITS" CCC_SYSTEMCTL="$TMP/bin/systemctl" \
           CCC_FLEET_NODES='' bash "$I" "$@"; }

# 1. dry-run is the default and changes nothing
out="$(inst --nodes "alpha beta")"; rc=$?
ok "dry-run exits 0, prints both units and writes nothing" \
  '[ "$rc" = 0 ] && grep -q "^# dry-run: would write $UNITS/ccc-spans-awards.service" <<<"$out" && grep -q "^# dry-run: would write $UNITS/ccc-spans-awards.timer" <<<"$out" && [ ! -e "$UNITS" ] && [ ! -e "$LOG" ]'
ok "timer fires Monday 05:40 Asia/Seoul (after the 05:00 weekly summary) and catches up after downtime" \
  'grep -qx "OnCalendar=Mon \*-\*-\* 05:40:00 Asia/Seoul" <<<"$out" && grep -qx "Persistent=true" <<<"$out"'
ok "service runs the awards with --apply from this checkout" \
  'grep -qx "ExecStart=/usr/bin/env python3 $ROOT/scripts/spans-awards.py --apply --state-dir $ST" <<<"$out"'
ok "service is a capped oneshot" 'grep -qx "Type=oneshot" <<<"$out" && grep -qx "TimeoutStartSec=300" <<<"$out"'
ok "no network, read-only system, writable state folder only" \
  'grep -qx "PrivateNetwork=true" <<<"$out" && grep -qx "ProtectSystem=strict" <<<"$out" && grep -qx "ReadWritePaths=$ST" <<<"$out" && grep -qx "NoNewPrivileges=true" <<<"$out"'
ok "node list, state folder and HOME are passed as environment" \
  'grep -qx "Environment=\"CCC_FLEET_NODES=alpha beta\"" <<<"$out" && grep -qx "Environment=CCC_STATE_DIR=$ST" <<<"$out" && grep -qx "Environment=HOME=$TMP/home" <<<"$out"'
ok "no notify line when the notifier is absent, and no blank line left behind" \
  '! grep -q "ExecStopPost" <<<"$out" && ! grep -qx "" <<<"$(sed -n "/^\[Service\]/,/^ReadWritePaths/p" <<<"$out")"'
: > "$TMP/home/.claude/hooks/lib/detached_jobs.py"
out="$(inst --nodes alpha)"
stop="$(grep ^ExecStopPost= <<<"$out")"
ok "with the notifier present only a failed run is sent, at once" \
  '[ -n "$stop" ] && grep -qF "[ \"\$\${EXIT_STATUS:-0}\" = 0 ] || exec" <<<"$stop" && grep -qF "notify --unit ccc-spans-awards --exit \"\$\$EXIT_STATUS\" --tier notice" <<<"$stop" && ! grep -q -- "--tier info" <<<"$stop"'
inst >/dev/null 2>&1; rc=$?
ok "--nodes is required" '[ "$rc" = 2 ]'

# the failure-only gate as the shell sees it once systemd turned $$ into $
gate="$(sed -E "s/^ExecStopPost=-\/bin\/sh -c '(.*)'$/\1/; s/\\\$\\\$/\$/g" <<<"$stop")"
calls="$TMP/notify.calls"
write_exec_stub "$TMP/bin/python3" <<EOF
printf '%s\n' "\$*" >> "$calls"
EOF
gate="${gate//\/usr\/bin\/env python3/$TMP/bin/python3}"
EXIT_STATUS=0 sh -c "$gate"
ok "exit 0 sends nothing" '[ ! -e "$calls" ]'
EXIT_STATUS=2 sh -c "$gate"
ok "a non-zero exit is passed to notify as a notice" 'grep -q -- "--exit 2 --tier notice" "$calls"'

# 2. input gates: every value lands in a unit file
inst --nodes $'alpha\tbeta' >/dev/null 2>&1; rc0=$?
inst --nodes "alpha be/ta" >/dev/null 2>&1; rc1=$?
inst --nodes alpha --on-calendar $'Mon 05:40\nExecStartPre=/bin/x' >/dev/null 2>&1; rc2=$?
inst --nodes alpha --service-name "../x" >/dev/null 2>&1; rc3=$?
inst --nodes alpha --state-dir "/tmp/a b" >/dev/null 2>&1; rc4=$?
(cd "$DIR" && inst --nodes "alpha *") >/dev/null 2>&1; rc5=$?
inst --bogus >/dev/null 2>&1; rc6=$?
ok "bad node, calendar, service name, state dir and unknown flag are refused (exit 2)" \
  '[ "$rc0$rc1$rc2$rc3$rc4$rc5$rc6" = 2222222 ]'
ok "no refused run touched systemd" '[ ! -e "$UNITS" ] && [ ! -e "$LOG" ]'

# 3. --apply
inst --apply --nodes alpha --state-dir "$TMP/no-state" >/dev/null 2>&1; rc=$?
ok "apply refuses a state folder that does not exist and installs nothing" '[ "$rc" = 3 ] && [ ! -e "$UNITS" ] && [ ! -e "$LOG" ]'
out="$(inst --apply --nodes "alpha beta")"; rc=$?
ok "apply writes both units 0644 and enables the timer" \
  '[ "$rc" = 0 ] && [ "$(stat -c %a "$UNITS/ccc-spans-awards.service")" = 644 ] && [ "$(stat -c %a "$UNITS/ccc-spans-awards.timer")" = 644 ] && [ "$(cat "$LOG")" = "daemon-reload
enable --now ccc-spans-awards.timer" ]'
ok "installed service content matches the dry-run" \
  'diff <(inst --nodes "alpha beta" | awk "/^# dry-run: would write .*service/{on=1;next} /^# dry-run/{on=0} on") "$UNITS/ccc-spans-awards.service" >/dev/null'
ok "apply does not run the awards" '[ ! -e "$ST/telegram-spool" ] && [ ! -e "$ST/spans-awards" ]'

# 4. --uninstall
: > "$LOG"
out="$(inst --uninstall)"; rc=$?
ok "uninstall dry-run changes nothing" '[ "$rc" = 0 ] && [ -e "$UNITS/ccc-spans-awards.timer" ] && [ ! -s "$LOG" ] && grep -q "would remove" <<<"$out"'
out="$(inst --uninstall --apply)"; rc=$?
ok "uninstall --apply disables the timer and removes both units" \
  '[ "$rc" = 0 ] && [ ! -e "$UNITS/ccc-spans-awards.service" ] && [ ! -e "$UNITS/ccc-spans-awards.timer" ] && [ "$(cat "$LOG")" = "disable --now ccc-spans-awards.timer
daemon-reload" ]'

echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
