#!/usr/bin/env bash
# Tests for scripts/ccc-selfupdate-systemctl.sh (#3070 P3).
# Fake systemctl / sudo record their argv, so nothing on the host changes and
# no privilege is needed.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
TOOL="$HERE/ccc-selfupdate-systemctl.sh"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$ROOT/claude/hooks/lib/test-stub.sh"
ccc_test_reset_hook_env
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT
pass=0; fail=0

ok() {
  local name="$1"; shift
  if "$@"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $name"; fi
}

LOG="$TMP/calls"
BIN="$TMP/bin"; mkdir "$BIN"
cat > "$BIN/systemctl" <<'EOF'
#!/bin/sh
printf 'systemctl XDG=%s|%s\n' "${XDG_RUNTIME_DIR:-}" "$*" >> "$CALLS"
exit "${FAKE_RC:-0}"
EOF
cat > "$BIN/sudo" <<'EOF'
#!/bin/sh
printf 'sudo|%s\n' "$*" >> "$CALLS"
exit "${FAKE_RC:-0}"
EOF
chmod +x "$BIN/systemctl" "$BIN/sudo"
SC=/usr/local/libexec/ccc-service-control

run() {
  : > "$LOG"
  CALLS="$LOG" CCC_SELFUPDATE_SYSTEMCTL_BIN="$BIN/systemctl" \
    CCC_SELFUPDATE_SUDO_BIN="$BIN/sudo" CCC_SELFUPDATE_SERVICE_CONTROL="$SC" \
    sh "$TOOL" "$@" > "$TMP/out" 2> "$TMP/err"
}
rc_is()     { [ "$RC" -eq "$1" ]; }
calls_are() { [ "$(cat "$LOG")" = "$1" ]; }
no_calls()  { [ ! -s "$LOG" ]; }
err_has()   { grep -q -- "$1" "$TMP/err"; }

# --user goes straight to the user manager and fills XDG_RUNTIME_DIR.
unset XDG_RUNTIME_DIR
run --user restart ccc-hande-bridge.service; RC=$?
ok "user restart rc" rc_is 0
ok "user restart passthrough" calls_are "systemctl XDG=/run/user/$(id -u)|--user restart ccc-hande-bridge.service"
XDG_RUNTIME_DIR=/run/user/4242 run --user is-active --quiet x.service; RC=$?
ok "user keeps existing XDG" calls_are "systemctl XDG=/run/user/4242|--user is-active --quiet x.service"

# Read-only system calls need no privilege — self-update reads user@UID.service MainPID this way.
run show -p MainPID --value user@1000.service; RC=$?
ok "show rc" rc_is 0
ok "show passthrough, no sudo" calls_are "systemctl XDG=|show -p MainPID --value user@1000.service"
run is-active --quiet a2a-hermes-worker.service; RC=$?
ok "is-active passthrough" calls_are "systemctl XDG=|is-active --quiet a2a-hermes-worker.service"
run status a2a-hermes-worker.service; RC=$?
ok "status passthrough" calls_are "systemctl XDG=|status a2a-hermes-worker.service"

# Mutating verbs on one unit go only through ccc-service-control.
run restart a2a-hermes-worker.service; RC=$?
ok "restart rc" rc_is 0
ok "restart via service-control" calls_are "sudo|-n $SC restart a2a-hermes-worker.service"
run start example-inbox.service; RC=$?
ok "start via service-control" calls_are "sudo|-n $SC start example-inbox.service"
run stop example-inbox; RC=$?
ok "stop appends .service" calls_are "sudo|-n $SC stop example-inbox.service"

# Exit code of the privileged call propagates.
FAKE_RC=3 run restart a2a-hermes-worker.service; RC=$?
ok "rc propagates" rc_is 3

# Refusals: exit 2, nothing executed, message names the approval window where relevant.
for args in "daemon-reload" "enable a.service" "disable a.service" "mask a.service" \
            "reload a.service" "kill a.service" "set-property a.service CPUQuota=1%"; do
  # shellcheck disable=SC2086
  run $args; RC=$?
  ok "refuse '$args' rc" rc_is 2
  ok "refuse '$args' no call" no_calls
done
run daemon-reload; RC=$?
ok "refusal names approval window" err_has "approval window"
run restart a.service b.service; RC=$?
ok "two units refused" rc_is 2
ok "two units no call" no_calls
run restart; RC=$?
ok "no unit refused" rc_is 2
run restart a.timer; RC=$?
ok "non-service refused" rc_is 2
ok "non-service no call" no_calls
run restart -x; RC=$?
ok "option-like unit refused" rc_is 2
run restart 'a;b.service'; RC=$?
ok "metachar unit refused" rc_is 2
ok "metachar unit no call" no_calls
run restart '../x.service'; RC=$?
ok "path unit refused" rc_is 2
run; RC=$?
ok "no args refused" rc_is 2
ok "no args no call" no_calls

# Never a bare `sudo systemctl`.
code_lines() { grep -vE '^[[:space:]]*#' "$TOOL"; }
no_sudo_systemctl() { ! code_lines | grep -Eq 'SUDO_BIN[^#]*SYSTEMCTL_BIN|sudo[^#]*systemctl'; }
ok "wrapper never runs sudo systemctl" no_sudo_systemctl

echo "PASS=$pass FAIL=$fail"
[ "$fail" -eq 0 ]
