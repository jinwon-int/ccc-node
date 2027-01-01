#!/usr/bin/env bash
# Tests for resource-pressure-guard.sh — specifically that the stale-provider
# reap only fires under actual memory/thermal pressure, not on wall-clock age
# alone (gongyung 2026-08-07: healthy xhigh-effort turns >15min with 2GB+
# free were being SIGTERM'd, surfacing to users as
# "Claude turn failed ... aborted_streaming"). The severe/emergency path
# (kills everything regardless of age) must stay intact as the real safety
# net for genuine low-memory/thermal situations.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
G="$HERE/resource-pressure-guard.sh"
pass=0; fail=0
ok()  { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }
okc() { if [ "$1" = 0 ]; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $2 (rc=$1)"; fi; }

# shellcheck source=claude/hooks/lib/test-stub.sh
. "$HERE/../claude/hooks/lib/test-stub.sh"
ccc_test_reset_hook_env
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT

# ---- portability -------------------------------------------------------------
ok "shebang is env-based (runs on VPS + Termux)" '[ "$(head -1 "$G")" = "#!/usr/bin/env bash" ]'
ok "no hardcoded Termux interpreter path remains" '! grep -q "com.termux/files/usr/bin/bash" "$G"'

run_guard() { # <mem_kb> <thermal_mc> <age_sec> -> prints the JSON summary line
  local n=$1
  CCC_RESOURCE_GUARD_DRY_RUN=1 \
  CCC_RESOURCE_TEST_PIDS="99999" \
  CCC_RESOURCE_TEST_PROVIDER_AGE_SEC="$3" \
  CCC_RESOURCE_SAMPLE_MEM_KB="$1" \
  CCC_RESOURCE_SAMPLE_THERMAL_MC="$2" \
  CCC_RESOURCE_GUARD_ROOT="$TMP/root-$n-$RANDOM" \
  CCC_RESOURCE_GUARD_LOCK_DIR="$TMP/lock-$n-$RANDOM" \
  bash "$G" test
}

# ---- no pressure, provider well past the old 900s / new 1800s threshold -----
# This is the exact false-positive this patch fixes: plenty of free memory,
# normal thermal, but a long-running (healthy) provider used to get reaped.
# shellcheck disable=SC2034  # consumed inside the quoted ok() assertions below
out="$(run_guard 2200000 50000 2000)"
ok "no pressure + stale age: action=none" 'grep -q "\"action\":\"none\"" <<<"$out"'
ok "no pressure + stale age: terminated=0" 'grep -q "\"terminated\":0" <<<"$out"'

# ---- real pressure (low available memory) + same stale age -> still reaped --
# shellcheck disable=SC2034  # consumed inside the quoted ok() assertions below
out="$(run_guard 1200000 50000 2000)"
ok "pressure + stale age: action=terminate-stale-provider" 'grep -q "\"action\":\"terminate-stale-provider\"" <<<"$out"'
ok "pressure + stale age: terminated=1" 'grep -q "\"terminated\":1" <<<"$out"'

# ---- no pressure, provider younger than the (bumped) threshold --------------
# shellcheck disable=SC2034  # consumed inside the quoted ok() assertions below
out="$(run_guard 2200000 50000 1700)"
ok "no pressure + young provider: action=none" 'grep -q "\"action\":\"none\"" <<<"$out"'

# ---- emergency (very low memory) -> the severe path still kills on sight ----
# Independent of provider age: this is the real safety net and must be
# unaffected by the pressure-gate added around the stale-provider branch.
# shellcheck disable=SC2034  # consumed inside the quoted ok() assertions below
out="$(run_guard 600000 50000 60)"
ok "emergency: action=terminate-provider" 'grep -q "\"action\":\"terminate-provider\"" <<<"$out"'
ok "emergency: terminated=1" 'grep -q "\"terminated\":1" <<<"$out"'

# ---- real processes: which pids are providers, and what the severe path ends --
# The bridge runs `ld-linux-*.so.N --library-path DIR .../claude.native ...`; the
# guard only knew `claude.exe.real`, so a live chat was counted as providers=0.
# CCC_RESOURCE_TEST_CANDIDATES keeps the (real) kill inside these fixtures.
gone() { # <pid> -> 0 when it exited (a zombie counts as exited)
  local st; st="$(awk '/^State:/{print $2}' "/proc/$1/status" 2>/dev/null)"
  [ -z "$st" ] || [ "$st" = Z ]
}
wait_file() { local _; for _ in $(seq 50); do [ -s "$1" ] && return 0; sleep 0.1; done; return 1; }
run_guard_real() { # <mem_kb> <dry_run> <pid>...
  local mem="$1" dry="$2"; shift 2
  CCC_RESOURCE_GUARD_DRY_RUN="$dry" CCC_RESOURCE_TEST_CANDIDATES="$*" \
  CCC_RESOURCE_SAMPLE_MEM_KB="$mem" CCC_RESOURCE_SAMPLE_THERMAL_MC=50000 \
  CCC_RESOURCE_GUARD_ROOT="$TMP/root-real-$RANDOM" \
  CCC_RESOURCE_GUARD_LOCK_DIR="$TMP/lock-real-$RANDOM" bash "$G" test
}
mkdir -p "$TMP/bin" "$TMP/real"
bash_bin="$(readlink -f "$(command -v bash)")"
cp "$bash_bin" "$TMP/bin/claude.native"; cp "$bash_bin" "$TMP/bin/claude.exe.real"
# A provider with a command below it, which has a child of its own.
# shellcheck disable=SC2016  # expanded by the fixture shells, not here
tree='echo $$ >"$1.top"; bash -c '\''echo $$ >"$1.cmd"; sleep 300 & echo $! >"$1.leaf"; wait'\'' x "$1" & wait'
loader="$(ls /lib64/ld-linux*.so.* /lib/ld-linux*.so.* "${PREFIX:-/nonexistent}"/glibc/lib/ld-linux*.so.* 2>/dev/null | head -1)"

"$TMP/bin/claude.exe.real" -c "$tree" x "$TMP/real/exe" >/dev/null 2>&1 &
if [ -n "$loader" ] && "$loader" --library-path "${loader%/*}" "$TMP/bin/claude.native" -c : 2>/dev/null; then
  "$loader" --library-path "${loader%/*}" "$TMP/bin/claude.native" -c "$tree" x "$TMP/real/nat" >/dev/null 2>&1 &
else
  echo "note: no usable glibc loader, running claude.native directly"
  "$TMP/bin/claude.native" -c "$tree" x "$TMP/real/nat" >/dev/null 2>&1 &
fi
# Mentions both names in its arguments but runs neither.
bash -c 'echo $$ >"$1"; sleep 300; :' x "$TMP/real/bystander" /x/claude.native claude.exe.real >/dev/null 2>&1 &
disown -a
wait_file "$TMP/real/exe.leaf"; okc $? "fixture: claude.exe.real tree started"
wait_file "$TMP/real/nat.leaf"; okc $? "fixture: claude.native tree started"
wait_file "$TMP/real/bystander"; okc $? "fixture: bystander started"
exe="$(cat "$TMP/real/exe.top")"; nat="$(cat "$TMP/real/nat.top")"; by="$(cat "$TMP/real/bystander")"

# shellcheck disable=SC2034  # consumed inside the quoted ok() assertions below
out="$(run_guard_real 2200000 1 "$exe" "$nat" "$by")"
ok "providers: both Claude binaries count, a mention in arguments does not" \
  'grep -q "\"providers\":2," <<<"$out"'
# shellcheck disable=SC2034  # consumed inside the quoted ok() assertions below
out="$(run_guard_real 1200000 0 "$exe" "$nat" "$by")"
ok "warning pressure alone ends no provider" \
  'grep -q "\"terminated\":0" <<<"$out" && ! gone "$exe" && ! gone "$nat"'
# shellcheck disable=SC2034  # consumed inside the quoted ok() assertions below
out="$(run_guard_real 600000 0 "$exe" "$nat" "$by")"
ok "emergency: both providers and everything below them are signalled" \
  'grep -q "\"terminated\":6" <<<"$out"'
left=""
for f in exe.top exe.cmd exe.leaf nat.top nat.cmd nat.leaf; do gone "$(cat "$TMP/real/$f")" || left="$left $f"; done
ok "emergency: no provider, command or grandchild is left" '[ -z "$left" ]'
ok "emergency: the bystander survives" '! gone "$by"'
# shellcheck disable=SC2046  # one pid per file
kill $(cat "$TMP"/real/*) $(pgrep -P "$by") 2>/dev/null

# ---- single-run lock (#2749) --------------------------------------------------
# The lock is an exclusive create, not mkdir(1): Ubuntu 26.04's uutils mkdir let
# concurrent creators of one path all succeed. `mkstub` models that with a
# mkdir that reports success for the lock path; a held lock must still win.
mkstub="$TMP/mkdir-always-ok"; mkdir -p "$mkstub"
real_mkdir="$(command -v mkdir)"
printf '#!/usr/bin/env bash\nfor a in "$@"; do case "$a" in *.lock) exit 0 ;; esac; done\nexec %q "$@"\n' \
  "$real_mkdir" > "$mkstub/mkdir"
chmod 700 "$mkstub/mkdir"
( exit 0 ) & dead_pid=$!; wait "$dead_pid"
run_guard_lock() { # <lock-path> [PATH prefix] -> the guard's stdout (empty when it yielded)
  PATH="${2:+$2:}$PATH" \
  CCC_RESOURCE_GUARD_DRY_RUN=1 CCC_RESOURCE_TEST_PIDS="99999" \
  CCC_RESOURCE_TEST_PROVIDER_AGE_SEC=60 CCC_RESOURCE_SAMPLE_MEM_KB=2200000 \
  CCC_RESOURCE_SAMPLE_THERMAL_MC=50000 CCC_RESOURCE_GUARD_ROOT="$TMP/root-lock-$RANDOM" \
  CCC_RESOURCE_GUARD_LOCK_DIR="$1" bash "$G" test
}
lk="$TMP/guard-a.lock"
# shellcheck disable=SC2034  # consumed inside the quoted ok() assertions below
out="$(run_guard_lock "$lk")"
ok "lock: a free lock runs and is released as no file is left" '[ -n "$out" ] && [ ! -e "$lk" ]'
printf '%s\n' "$$" > "$lk"
# shellcheck disable=SC2034  # consumed inside the quoted ok() assertions below
{ out="$(run_guard_lock "$lk" "$mkstub")"; rc=$?; }
ok "lock: a live holder's lock yields, even if mkdir(1) always succeeds" \
  '[ "$rc" = 0 ] && [ -z "$out" ] && [ "$(cat "$lk")" = "$$" ]'
printf '%s\n' "$dead_pid" > "$lk"
# shellcheck disable=SC2034  # consumed inside the quoted ok() assertions below
out="$(run_guard_lock "$lk" "$mkstub")"
ok "lock: a dead holder's lock file is reclaimed" '[ -n "$out" ] && [ ! -e "$lk" ]'
lk="$TMP/guard-b.lock"; mkdir -p "$lk"; printf '%s\n' "$$" > "$lk/pid"
# shellcheck disable=SC2034  # consumed inside the quoted ok() assertions below
out="$(run_guard_lock "$lk")"
ok "lock: a legacy lock dir of a live holder yields" '[ -z "$out" ] && [ -d "$lk" ]'
printf '%s\n' "$dead_pid" > "$lk/pid"
# shellcheck disable=SC2034  # consumed inside the quoted ok() assertions below
out="$(run_guard_lock "$lk")"
ok "lock: a legacy lock dir of a dead holder is reclaimed" '[ -n "$out" ] && [ ! -e "$lk" ]'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
