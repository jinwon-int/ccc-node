#!/usr/bin/env bash
# Tests for the root-owned, allowlist-bounded read-only wrapper (#2892).
# Dry-run only: nothing is executed, so no privilege is needed.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
WRAPPER="$HERE/ccc-ro.sh"
TMP="$(mktemp -d)"
trap 'chmod -R u+w "$TMP" 2>/dev/null; rm -rf "$TMP"' EXIT
pass=0; fail=0

ok() {
  local name="$1"; shift
  if "$@"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $name"; fi
}

# Tree the "service" owns. In tests the caller uid is a different number, so the
# tester-owned files count as not caller-controlled; one case flips that.
T="$TMP/srv"; mkdir -p "$T/app/sub" "$T/logs" "$T/etc" "$T/other"
printf 'hello\n' > "$T/app/state.json"
printf 'line1\nline2\nneedle here\n' > "$T/logs/run.log"
printf 'API_TOKEN=supersecret\nexport MODEL=x\n# c\nBAD LINE\n' > "$T/etc/worker"
printf 'k\n' > "$T/logs/deploy.env"
printf 'k\n' > "$T/logs/api_token.txt"
printf 'x\n' > "$T/other/x"
ln -s "$T/other/x" "$T/logs/escape"
chmod -R go-w "$T"
T="$(realpath "$T")"

ALLOW="$TMP/ro.allow"
write_allow() { printf '%s\n' "$@" > "$ALLOW"; chmod 600 "$ALLOW"; }
write_allow '# test allowlist' \
  "path $T/app" \
  "read $T/logs" \
  "env  $T/etc/worker" \
  "repo $T/app" \
  'cmd fw' 'cmd cron-root'

CALLER=4242424
run() {
  CCC_RO_ALLOWLIST="$ALLOW" CCC_RO_DRY_RUN=1 CCC_RO_TEST_CALLER_UID="$CALLER" \
    bash "$WRAPPER" "$@"
}
expect_ok()   { run "$@" >"$TMP/out" 2>&1; }
expect_deny() { run "$@" >"$TMP/out" 2>&1; local rc=$?; [ "$rc" -ne 0 ] && ! grep -q '^DRY-RUN:' "$TMP/out"; }

# --- metadata on a path grant
ok "ls under path grant" expect_ok ls "$T/app"
ok "ls dry-run is exact" grep -qx -- "DRY-RUN: /usr/bin/ls -la --time-style=long-iso -- $T/app" "$TMP/out"
ok "stat nested file" expect_ok stat "$T/app/sub"
ok "sha256 file" expect_ok sha256 "$T/app/state.json"
ok "sha256 refuses directory" expect_deny sha256 "$T/app"
ok "du under path grant" expect_ok du "$T/app"
ok "find default depth" expect_ok find "$T/app"
ok "find uses -printf only" grep -q -- "-maxdepth 1 -printf" "$TMP/out"
ok "find depth 4 refused" expect_deny find "$T/app" 4
ok "metadata on read grant also allowed" expect_ok stat "$T/logs/run.log"

# --- content needs a read grant
ok "cat refused on metadata-only grant" expect_deny cat "$T/app/state.json"
ok "cat on read grant" expect_ok cat "$T/logs/run.log"
ok "cat is size-capped head" grep -qx -- "DRY-RUN: /usr/bin/head -c 262144 -- $T/logs/run.log" "$TMP/out"
ok "tail default" expect_ok tail "$T/logs/run.log"
ok "tail 500 ok" expect_ok tail "$T/logs/run.log" 500
ok "tail 501 refused" expect_deny tail "$T/logs/run.log" 501
ok "tail non-number refused" expect_deny tail "$T/logs/run.log" '5;id'
ok "grep on read grant" expect_ok grep 'needle' "$T/logs/run.log"
ok "grep pattern passed with -e" grep -q -- "-n -E -e needle -- $T/logs/run.log" "$TMP/out"
ok "grep empty pattern refused" expect_deny grep '' "$T/logs/run.log"
ok "secret-shaped *.env refused" expect_deny cat "$T/logs/deploy.env"
ok "secret-shaped *token* refused" expect_deny tail "$T/logs/api_token.txt"
ok "env file content refused even if read-granted" bash -c '
  printf "%s\n" "read '"$T"'" "env '"$T"'/etc/worker" > "'"$ALLOW"'"; chmod 600 "'"$ALLOW"'"
  CCC_RO_ALLOWLIST="'"$ALLOW"'" CCC_RO_DRY_RUN=1 CCC_RO_TEST_CALLER_UID='"$CALLER"' bash "'"$WRAPPER"'" cat "'"$T"'/etc/worker" >/dev/null 2>&1; [ $? -ne 0 ]'
write_allow "path $T/app" "read $T/logs" "env  $T/etc/worker" "repo $T/app" 'cmd fw' 'cmd cron-root'

# --- path escapes
ok "path outside grants refused" expect_deny ls "$T/other"
ok "symlink resolving outside grant refused" expect_deny cat "$T/logs/escape"
ok "dotdot escape refused after resolve" expect_deny cat "$T/logs/../other/x"
ok "relative path refused" expect_deny ls srv/app
ok "missing path refused" expect_deny ls "$T/app/nope"
ok "prefix sibling is not inside grant" bash -c 'mkdir -p "'"$T"'/app2"; true'
chmod go-w "$T/app2"
ok "grant /x does not cover /x2" expect_deny ls "$T/app2"

# --- caller-controlled paths
CALLER="$(id -u)"
ok "caller-owned path refused (swap risk)" expect_deny cat "$T/logs/run.log"
CALLER=4242424
chmod o+w "$T/logs"
ok "world-writable non-sticky ancestor refused" expect_deny cat "$T/logs/run.log"
chmod o-w "$T/logs"
chmod g+w "$T/logs/run.log"
ok "group-writable target refused (caller groups unknown)" expect_deny cat "$T/logs/run.log"
G="$(stat -c '%g' "$T/logs/run.log")"
ok "group-writable target refused when caller is in that group" bash -c 'CCC_RO_TEST_CALLER_GIDS="1 '"$G"' 2" CCC_RO_ALLOWLIST="'"$ALLOW"'" CCC_RO_DRY_RUN=1 CCC_RO_TEST_CALLER_UID='"$CALLER"' bash "'"$WRAPPER"'" cat "'"$T"'/logs/run.log" >/dev/null 2>&1; [ $? -ne 0 ]'
ok "group-writable target allowed when caller is not in that group" bash -c 'CCC_RO_TEST_CALLER_GIDS="999998 999999" CCC_RO_ALLOWLIST="'"$ALLOW"'" CCC_RO_DRY_RUN=1 CCC_RO_TEST_CALLER_UID='"$CALLER"' bash "'"$WRAPPER"'" cat "'"$T"'/logs/run.log" 2>&1 | grep -q "^DRY-RUN:"'
chmod o+w "$T/logs/run.log"
ok "world-writable target refused even outside caller groups" bash -c 'CCC_RO_TEST_CALLER_GIDS="999998" CCC_RO_ALLOWLIST="'"$ALLOW"'" CCC_RO_DRY_RUN=1 CCC_RO_TEST_CALLER_UID='"$CALLER"' bash "'"$WRAPPER"'" cat "'"$T"'/logs/run.log" >/dev/null 2>&1; [ $? -ne 0 ]'
chmod o-w "$T/logs/run.log"
chmod g-w "$T/logs/run.log"

# --- env names only
ok "env-names on env grant" expect_ok env-names "$T/etc/worker"
ok "env-names prints names via sed only" grep -q -- "/usr/bin/sed -nE" "$TMP/out"
ok "env-names output is names only" bash -c "sed -nE 's/^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)=.*/\\2/p' '$T/etc/worker' | tr '\n' ' ' | grep -qx 'API_TOKEN MODEL '"
ok "env-names refused without env grant" expect_deny env-names "$T/logs/run.log"

# --- fixed commands
ok "fw allowed when listed" expect_ok fw
ok "fw dry-run lists three fixed queries" test "$(grep -c '^DRY-RUN:' "$TMP/out")" -eq 3
ok "cron-root allowed when listed" expect_ok cron-root
ok "cron-root takes no args" expect_deny cron-root -u gongmyoung
ok "docker-ps refused when not listed" expect_deny docker-ps
ok "proc-env-names refused when not listed" expect_deny proc-env-names 1
write_allow "path $T/app" 'cmd docker-ps' 'cmd proc-env-names'
ok "docker-ps fixed format" expect_ok docker-ps
ok "docker-ps dry-run exact" grep -qF -- "DRY-RUN: /usr/bin/docker ps -a --no-trunc --format {{.Names}}\t{{.Image}}\t{{.Status}}" "$TMP/out"
ok "proc-env-names numeric pid" expect_ok proc-env-names 1
ok "proc-env-names non-numeric refused" expect_deny proc-env-names '1/../self'

# --- git-head
write_allow "repo $T/app"
ok "git-head on repo grant" expect_ok git-head "$T/app"
ok "git-head pins no hooks/fsmonitor" grep -q -- "core.fsmonitor=false -c core.hooksPath=/dev/null" "$TMP/out"
ok "git-head refused outside repo grant" expect_deny git-head "$T/logs"

# --- unknown / malformed
ok "unknown subcommand refused" expect_deny rm "$T/app/state.json"
ok "no subcommand refused" expect_deny
ok "extra argument refused" expect_deny ls "$T/app" "$T/app"
write_allow "path relative/dir"
ok "relative allowlist path fails closed" expect_deny ls "$T/app"
write_allow "path $T/app/../other"
ok "non-normalised allowlist path fails closed" expect_deny ls "$T/other"
ok "non-normalised entry is rejected at parse time" grep -q "must be normalised" "$TMP/out"
write_allow "path /"
ok "allowlist granting / fails closed" expect_deny ls "$T/app"
write_allow "write $T/app"
ok "unknown allowlist kind fails closed" expect_deny ls "$T/app"
write_allow "cmd bash"
ok "unknown allowlist cmd fails closed" expect_deny fw
write_allow "path $T/app"
chmod 666 "$ALLOW"
ok "group/world writable allowlist refused" expect_deny ls "$T/app"
chmod 600 "$ALLOW"
ln -s "$ALLOW" "$TMP/ro.link"
ok "symlinked allowlist refused" bash -c 'CCC_RO_ALLOWLIST="'"$TMP"'/ro.link" CCC_RO_DRY_RUN=1 bash "'"$WRAPPER"'" ls "'"$T"'/app" >/dev/null 2>&1; [ $? -ne 0 ]'

# --- production path ignores overrides
ok "production ignores allowlist override (not root)" bash -c 'CCC_RO_ALLOWLIST="'"$ALLOW"'" bash "'"$WRAPPER"'" ls "'"$T"'/app" >/dev/null 2>&1; [ $? -ne 0 ]'
ok "no sudo exec of caller strings in source" bash -c '! grep -nE "eval |bash -c|sh -c|\\\$\\(\\s*\\\$" "'"$WRAPPER"'"'

echo "----"
echo "PASS=$pass FAIL=$fail"
[ "$fail" -eq 0 ]
