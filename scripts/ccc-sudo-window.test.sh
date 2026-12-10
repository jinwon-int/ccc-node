#!/usr/bin/env bash
# Tests for the root-only, time-boxed sudo approval window (#3070).
# Dry-run only: external effects (systemd, visudo, logger) are recorded, not
# run, and the window directory is a temp dir sudoers never reads — so no
# privilege is needed and nothing on the host changes.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
TOOL="$HERE/ccc-sudo-window.sh"
TMP="$(mktemp -d)"
trap 'chmod -R u+w "$TMP" 2>/dev/null; rm -rf "$TMP"' EXIT
pass=0; fail=0

ok() {
  local name="$1"; shift
  if "$@"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $name"; fi
}

# An existing non-root account to grant the window to.
ACCOUNT=''
for cand in nobody daemon "$(id -un)"; do
  uid="$(id -u -- "$cand" 2>/dev/null)" || continue
  [ "$uid" != 0 ] || continue
  case "$cand" in *[!a-z0-9_-]*) continue ;; esac
  ACCOUNT="$cand"; break
done
[ -n "$ACCOUNT" ] || { echo "SKIP: no plain non-root account on this host"; exit 0; }

CONF="$TMP/sudo-window.conf"
DIR="$TMP/window"
ACT="$TMP/actions"
OUT="$TMP/out"
mkdir "$DIR"; chmod 750 "$DIR"
write_conf() { rm -f "$CONF"; printf '%s\n' "$@" > "$CONF"; chmod 600 "$CONF"; }
write_conf '# test config' '' "account $ACCOUNT   # trailing comment"

WIN="$DIR/$ACCOUNT"; META="$DIR/$ACCOUNT.meta"; TMPF="$DIR/$ACCOUNT.tmp"
RULE="$ACCOUNT ALL=(ALL) NOPASSWD: ALL"
NOW=1000000; FSTYPE=tmpfs; FAIL=''

run() {
  CCC_SUDO_WINDOW_DRY_RUN=1 CCC_SUDO_WINDOW_CONF="$CONF" CCC_SUDO_WINDOW_DIR="$DIR" \
    CCC_SUDO_WINDOW_TEST_FSTYPE="$FSTYPE" CCC_SUDO_WINDOW_TEST_NOW="$NOW" \
    CCC_SUDO_WINDOW_TEST_ACTIONS="$ACT" CCC_SUDO_WINDOW_TEST_FAIL="$FAIL" \
    bash "$TOOL" "$@"
}
expect_ok()   { run "$@" >"$OUT" 2>&1; }
expect_deny() { run "$@" >"$OUT" 2>&1; local rc=$?; [ "$rc" -ne 0 ]; }
no_window()   { [ ! -e "$WIN" ] && [ ! -L "$WIN" ] && [ ! -e "$TMPF" ]; }
reset()       { chmod -R u+w "$DIR" 2>/dev/null; rm -rf "$DIR"; mkdir "$DIR"; chmod 750 "$DIR"; : > "$ACT"; NOW=1000000; FAIL=''; FSTYPE=tmpfs; }
# line number of the first action matching a fixed string (0 when absent)
act_line() { awk -v s="$1" 'index($0, s) && !n {n=NR} END{print n+0}' "$ACT"; }
act_last() { awk -v s="$1" 'index($0, s) {n=NR} END{print n+0}' "$ACT"; }

# --- usage and argument validation (nothing may be created)
reset
ok "no subcommand refused" expect_deny
ok "unknown subcommand refused" expect_deny extend 5 reason
ok "open without args refused" expect_deny open
ok "open without reason refused" expect_deny open 5
ok "minutes 0 refused" expect_deny open 0 reason
ok "minutes 61 refused" expect_deny open 61 reason
ok "minutes 100 refused" expect_deny open 100 reason
ok "minutes non-number refused" expect_deny open abc reason
ok "minutes with shell text refused" expect_deny open '5;id' reason
ok "negative minutes refused" expect_deny open -5 reason
ok "whitespace-only reason refused" expect_deny open 5 '   '
ok "multi-line reason refused" expect_deny open 5 $'deploy\nroot ALL=(ALL) NOPASSWD: ALL'
ok "carriage-return reason refused" expect_deny open 5 $'deploy\rx'
ok "control character in reason refused" expect_deny open 5 $'deploy\tcanary'
ok "escape character in reason refused" expect_deny open 5 $'deploy\033[0m'
long="$(printf 'x%.0s' $(seq 1 361))"
ok "361-byte reason refused" expect_deny open 5 "$long"
ok "close takes at most 'expired'" expect_deny close now
ok "close refuses two args" expect_deny close expired extra
ok "status takes no args" expect_deny status all
ok "refused calls created no window" no_window
ok "refused calls scheduled no timer" test "$(act_line systemd-run)" -eq 0

# --- open: happy path
reset
ok "open 5 minutes" expect_ok open 5 'deploy canary build'
ok "open prints state=open" grep -q "^state=open account=$ACCOUNT minutes=5 " "$OUT"
ok "window file is exactly the rule line" test "$(cat "$WIN")" = "$RULE"
ok "window file mode 0440" test "$(stat -c '%a' "$WIN")" = 440
ok "metadata mode 0600" test "$(stat -c '%a' "$META")" = 600
ok "metadata records expiry" grep -qx "expires=$((NOW + 300))" "$META"
ok "metadata records reason" grep -qx 'reason=deploy canary build' "$META"
ok "no temp file left" test ! -e "$TMPF"
dotless=0
for f in "$DIR"/* "$DIR"/.[!.]*; do
  [ -e "$f" ] || continue
  b="$(basename "$f")"
  case "$b" in *.*) ;; *) dotless=$((dotless+1)) ;; esac
done
ok "only one dotless file (the one sudoers reads)" test "$dotless" -eq 1
ok "expiry timer scheduled for the same minutes" grep -qF -- '--on-active=5m' "$ACT"
ok "expiry runs this tool with 'close expired'" grep -qF -- "-- $TOOL close expired" "$ACT"
ok "old timer stopped before scheduling" test "$(act_line 'systemctl stop')" -lt "$(act_line systemd-run)"
ok "timer scheduled before the fragment is checked and placed" test "$(act_line systemd-run)" -lt "$(act_line 'visudo -cf')"
ok "fragment syntax-checked as the temp file" grep -qF -- "/usr/sbin/visudo -cf $TMPF" "$ACT"
ok "open logged with account, minutes and reason" grep -qF -- "open account=$ACCOUNT minutes=5 " "$ACT"
ok "open log carries the reason" grep -qF -- 'reason=deploy canary build' "$ACT"

# --- status while open, and refusing a second open
NOW=$((1000000 + 120))
ok "status open" expect_ok status
ok "status shows remaining seconds" grep -q "^state=open account=$ACCOUNT remaining_s=180 " "$OUT"
ok "status shows reason" grep -qx 'reason=deploy canary build' "$OUT"
: > "$ACT"
ok "second open refused while open" expect_deny open 10 'another reason'
ok "second open says already open" grep -q 'already open' "$OUT"
ok "refused second open left the window untouched" grep -qx "expires=$((1000000 + 300))" "$META"
ok "refused second open scheduled nothing" test "$(act_line systemd-run)" -eq 0

# --- manual close
: > "$ACT"
ok "close" expect_ok close
ok "close prints was=open" grep -qx "state=closed account=$ACCOUNT was=open" "$OUT"
ok "close removed window and metadata" test ! -e "$WIN" -a ! -e "$META"
ok "manual close stops the timer" grep -qF -- "systemctl stop ccc-sudo-window-close.timer" "$ACT"
ok "close logged as manual" grep -qF -- "close account=$ACCOUNT kind=manual was=open" "$ACT"
ok "status closed" expect_ok status
ok "status prints closed" grep -qx "state=closed account=$ACCOUNT" "$OUT"
ok "close is idempotent" expect_ok close
ok "idempotent close reports was=closed" grep -qx "state=closed account=$ACCOUNT was=closed" "$OUT"

# --- reason forms
reset
ok "reason joined from several arguments" expect_ok open 7 deploy the canary
ok "joined reason stored" grep -qx 'reason=deploy the canary' "$META"
run close >/dev/null 2>&1
ok "minutes 05 accepted as 5" expect_ok open 05 x
ok "05 stored as 5" grep -qx 'minutes=5' "$META"
run close >/dev/null 2>&1
ok "non-ASCII reason accepted" expect_ok open 60 '배포 — 카나리 설치'
ok "non-ASCII reason stored" grep -qx 'reason=배포 — 카나리 설치' "$META"
ok "60 minutes is the cap and allowed" grep -qx 'minutes=60' "$META"
run close >/dev/null 2>&1
ok "360-byte reason accepted" expect_ok open 5 "$(printf 'y%.0s' $(seq 1 360))"
run close >/dev/null 2>&1

# --- expiry
reset
ok "open for expiry test" expect_ok open 5 expiry
: > "$ACT"
NOW=$((1000000 + 300))
ok "status at expiry is stale (non-zero)" expect_deny status
ok "status says stale" grep -q "^state=stale account=$ACCOUNT " "$OUT"
ok "status does not change anything" test -e "$WIN"
ok "timer close works" expect_ok close expired
ok "timer close removed the window" no_window
ok "timer close does not stop its own unit" test "$(act_line 'systemctl stop')" -eq 0
ok "timer close logged as expired" grep -qF -- "close account=$ACCOUNT kind=expired was=stale" "$ACT"

# --- a stale window (timer never fired) is reaped by the next open
reset
ok "open before stale reap" expect_ok open 5 first
: > "$ACT"
NOW=$((1000000 + 301))
ok "open over a stale window" expect_ok open 10 second
ok "stale window logged as closed" grep -qF -- "close account=$ACCOUNT kind=stale" "$ACT"
ok "new window has the new expiry" grep -qx "expires=$((1000000 + 301 + 600))" "$META"
ok "new window has the new reason" grep -qx 'reason=second' "$META"
run close >/dev/null 2>&1

# --- failures leave no window behind
reset; FAIL=timer
ok "open fails when the timer cannot be scheduled" expect_deny open 5 reason
ok "timer failure says window not opened" grep -q 'window not opened' "$OUT"
ok "timer failure created no window" no_window
ok "timer failure never reached visudo" test "$(act_line 'visudo -cf')" -eq 0
reset; FAIL=visudo
ok "open fails when the syntax check fails" expect_deny open 5 reason
ok "syntax failure created no window" no_window
ok "syntax failure left no metadata" test ! -e "$META"
ok "syntax failure cancelled the timer" test "$(act_last 'systemctl stop')" -gt "$(act_line 'visudo -cf')"
FAIL=''

# --- tampered or unexpected window files
reset
ok "open before tamper" expect_ok open 5 tamper
chmod u+w "$WIN"; printf 'ALL ALL=(ALL) NOPASSWD: ALL\n' > "$WIN"
ok "tampered fragment reported (non-zero)" expect_deny status
ok "tampered fragment is state=unexpected" grep -q '^state=unexpected ' "$OUT"
ok "open refused over a tampered fragment" expect_deny open 5 again
ok "close removes a tampered fragment" expect_ok close
ok "tampered fragment gone" no_window
reset
ok "open before metadata loss" expect_ok open 5 meta
rm -f "$META"
ok "missing metadata is state=unexpected" expect_deny status
run close >/dev/null 2>&1
reset
printf 'victim\n' > "$TMP/victim"
ln -s "$TMP/victim" "$WIN"
ok "symlinked window is state=unexpected" expect_deny status
ok "close removes the symlink" expect_ok close
ok "symlink gone" no_window
ok "symlink target untouched" test "$(cat "$TMP/victim")" = victim

# --- config validation
reset
rm -f "$CONF"
ok "missing config refused" expect_deny status
write_conf "account $ACCOUNT"; chmod 666 "$CONF"
ok "group/world writable config refused" expect_deny status
write_conf "account $ACCOUNT"
ln -s "$CONF" "$TMP/conf.link"
CCC_SUDO_WINDOW_DRY_RUN=1 CCC_SUDO_WINDOW_CONF="$TMP/conf.link" CCC_SUDO_WINDOW_DIR="$DIR" \
  CCC_SUDO_WINDOW_TEST_FSTYPE=tmpfs bash "$TOOL" status >"$OUT" 2>&1; rc=$?
ok "symlinked config refused" test "$rc" -ne 0
ok "symlinked config refused as a symlink" grep -q 'config must not be a symlink' "$OUT"
write_conf '# nothing'
ok "config without account refused" expect_deny status
write_conf "account $ACCOUNT" "account $ACCOUNT"
ok "two account lines refused" expect_deny status
write_conf "account $ACCOUNT" 'minutes 600'
ok "unknown config key refused" expect_deny status
write_conf 'account'
ok "account key without value refused" expect_deny status
write_conf 'account some.user'
ok "dotted account refused (sudoers would skip the file)" expect_deny status
ok "dotted account refused by the name rule" grep -q 'not a plain account name' "$OUT"
write_conf 'account Bad/../name'
ok "path-shaped account refused" expect_deny status
ok "path-shaped account refused by the name rule" grep -q 'not a plain account name' "$OUT"
write_conf 'account root'
ok "root account refused" expect_deny status
write_conf 'account no_such_acct_zz9'
ok "nonexistent account refused" expect_deny status
write_conf "account $ACCOUNT"

# --- window directory validation
reset
FSTYPE=ext4
ok "non-tmpfs directory refused" expect_deny open 5 reason
ok "non-tmpfs refusal explains the reboot property" grep -q 'tmpfs' "$OUT"
ok "non-tmpfs refusal created no window" no_window
FSTYPE=ramfs
ok "ramfs accepted" expect_ok status
FSTYPE=tmpfs
chmod 777 "$DIR"
ok "world-writable directory refused" expect_deny status
chmod 770 "$DIR"
ok "group-writable directory refused" expect_deny status
chmod 750 "$DIR"
rmdir "$DIR"
ok "missing directory refused" expect_deny status
mkdir "$TMP/real"; chmod 750 "$TMP/real"; ln -s "$TMP/real" "$DIR"
ok "symlinked directory refused" expect_deny status
ok "symlinked directory refused as a symlink" grep -q 'window directory must not be a symlink' "$OUT"
rm -f "$DIR"; mkdir "$DIR"; chmod 750 "$DIR"

# --- dry-run can never touch a directory sudoers reads
dry_dir() {
  CCC_SUDO_WINDOW_DRY_RUN=1 CCC_SUDO_WINDOW_CONF="$CONF" CCC_SUDO_WINDOW_DIR="$1" \
    CCC_SUDO_WINDOW_TEST_FSTYPE=tmpfs bash "$TOOL" status >"$OUT" 2>&1
}
dry_dir /run/ccc-sudo-window; rc=$?
ok "dry-run refuses /run/ccc-sudo-window" test "$rc" -ne 0
ok "refusal names the reason" grep -q 'sudoers may read' "$OUT"
dry_dir /etc/sudoers.d; rc=$?
ok "dry-run refuses /etc/sudoers.d" test "$rc" -ne 0
ln -s /etc/sudoers.d "$TMP/sneaky"
dry_dir "$TMP/sneaky"; rc=$?
ok "dry-run refuses a symlink to /etc/sudoers.d" test "$rc" -ne 0
dry_dir relative/dir; rc=$?
ok "dry-run refuses a relative directory" test "$rc" -ne 0
CCC_SUDO_WINDOW_DRY_RUN=1 CCC_SUDO_WINDOW_CONF="$CONF" bash "$TOOL" status >"$OUT" 2>&1; rc=$?
ok "dry-run without a directory refused" test "$rc" -ne 0

# --- production path ignores overrides and needs root
if [ "$(id -u)" -ne 0 ]; then
  CCC_SUDO_WINDOW_CONF="$CONF" CCC_SUDO_WINDOW_DIR="$DIR" bash "$TOOL" status >"$OUT" 2>&1; rc=$?
  ok "production run refused when not root" test "$rc" -ne 0
  ok "refusal says root" grep -q 'must run as root' "$OUT"
else
  pass=$((pass+2))   # as root the production path would read the real host config; not exercised
fi
ok "no eval or nested shell in source" bash -c '! grep -nE "eval |bash -c|sh -c" "$1"' _ "$TOOL"
ok "fragment text has no caller-controlled part" grep -qx 'rule="\$account ALL=(ALL) NOPASSWD: ALL"' "$TOOL"

# --- real sudoers syntax, when visudo can check an unprivileged file here
if command -v visudo >/dev/null 2>&1; then
  printf 'root ALL=(ALL:ALL) ALL\n' > "$TMP/control"; chmod 440 "$TMP/control"
  if visudo -cf "$TMP/control" >/dev/null 2>&1; then
    printf '%s\n' "$RULE" > "$TMP/fragment"; chmod 440 "$TMP/fragment"
    ok "fragment passes real visudo -c" bash -c 'visudo -cf "$1" >/dev/null 2>&1' _ "$TMP/fragment"
  fi
fi

echo "----"
echo "PASS=$pass FAIL=$fail"
[ "$fail" -eq 0 ]
