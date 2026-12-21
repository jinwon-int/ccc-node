#!/usr/bin/env bash
# Tests for ccc-bridge-account.sh (#3219) — the bridge account resolver over a
# fake /proc (CCC_BRIDGE_ACCOUNT_PROC_ROOT seam): root VPS, a bridge running as
# another user than the ssh account, a Termux home, the passwd fallback, the
# self fallback, ambiguity, --field fail-closed, the piped remote form, and
# that no other environment variable is ever printed.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
SUT="$HERE/ccc-bridge-account.sh"
PY="$HERE/../bridge/core/bridge_account.py"
pass=0; fail=0
okc() { if [ "$1" = "$2" ]; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $3 (got=[$1] want=[$2])"; fi; }
okg() { if printf '%s\n' "$1" | grep -qx -- "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $3 (no line [$2] in: $(printf '%s' "$1" | tr '\n' ' '))"; fi; }

command -v python3 >/dev/null 2>&1 || { echo "SKIP: python3 not available"; echo "PASS=0 FAIL=0"; exit 0; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# fake_proc <root> <pid> <uid> <environ: "K=V;K=V" or "-" for unreadable> <argv...>
fake_proc() {
    local root="$1" pid="$2" uid="$3" envs="$4"; shift 4
    mkdir -p "$root/$pid"
    printf 'Name:\tpython\nUid:\t%s\t%s\t%s\t%s\n' "$uid" "$uid" "$uid" "$uid" > "$root/$pid/status"
    printf '%s\0' "$@" > "$root/$pid/cmdline"
    if [ "$envs" != "-" ]; then
        printf '%s' "$envs" | tr ';' '\0' > "$root/$pid/environ"
        printf '\0' >> "$root/$pid/environ"
    fi
}
BRIDGE=(/opt/ccc-node/bridge/venv/bin/python -m telegram_bot --path)

run() { # <proc-root> <args...> → OUT, RC
    local root="$1"; shift
    RC=0
    OUT="$(CCC_BRIDGE_ACCOUNT_PROC_ROOT="$root" bash "$SUT" "$@" 2>&1)" || RC=$?
}

# ── root VPS: bridge runs as the ssh account (root) ─────────────────────────
P="$TMP/root-vps"
fake_proc "$P" 1 0 "HOME=/" /sbin/init
fake_proc "$P" 700 0 "HOME=/root;USER=root;SOME_TOKEN=must-not-leak" "${BRIDGE[@]}" /root
run "$P"
okc "$RC" 0 "root VPS: exit 0"
okg "$OUT" "home=/root" "root VPS: home"
okg "$OUT" "source=process" "root VPS: source"
okg "$OUT" "pid=700" "root VPS: pid"
okg "$OUT" "uid=0" "root VPS: uid"
case "$OUT" in *must-not-leak*|*SOME_TOKEN*) fail=$((fail+1)); echo "FAIL: root VPS: other env leaked" ;; *) pass=$((pass+1)) ;; esac

# ── dual domain: bridge runs as another user than the ssh account ───────────
P="$TMP/dual"
fake_proc "$P" 800 61234 "HOME=/home/bridgeuser;USER=bridgeuser" "${BRIDGE[@]}" /home/bridgeuser
# a root shell whose command string mentions the bridge is not a bridge
fake_proc "$P" 801 0 "HOME=/root" bash -c "pgrep -f 'python -m telegram_bot'"
run "$P"
okc "$RC" 0 "dual: exit 0"
okg "$OUT" "user=bridgeuser" "dual: user"
okg "$OUT" "home=/home/bridgeuser" "dual: home is the bridge user's, not the caller's"
okg "$OUT" "uid=61234" "dual: uid"
okg "$OUT" "pid=800" "dual: the shell is not counted"
run "$P" --field home
okc "$OUT" "/home/bridgeuser" "dual: --field home"

# ── Termux: ssh account = bridge account, app-private home ──────────────────
P="$TMP/termux"
TH=/data/data/com.termux/files/home
fake_proc "$P" 900 10234 "HOME=$TH;PREFIX=/data/data/com.termux/files/usr" python3 -m telegram_bot --path "$TH"
run "$P" --json
okc "$RC" 0 "termux: exit 0"
okc "$(printf '%s' "$OUT" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["home"], d["source"], d["exit"])')" \
    "$TH process 0" "termux: json home/source/exit"

# ── environ unreadable → passwd home of the uid (root's entry exists) ───────
P="$TMP/passwd"
fake_proc "$P" 710 0 - "${BRIDGE[@]}" /root
run "$P" --field source
okc "$RC" 0 "passwd: exit 0"
okc "$OUT" "passwd" "passwd: source"

# ── no running bridge → self fallback, exit 2; --field fails closed ─────────
P="$TMP/none"
fake_proc "$P" 1 0 "HOME=/" /sbin/init
run "$P"
okc "$RC" 2 "none: exit 2"
okg "$OUT" "source=self" "none: source=self"
run "$P" --field home
okc "$RC" 2 "none: --field exit 2"
okc "$OUT" "" "none: --field prints nothing (no silent ssh-home fallback)"
OUT="$(HOME="$TMP/selfhome" CCC_BRIDGE_ACCOUNT_PROC_ROOT="$P" bash "$SUT" --field home --allow-self)"
okc "$OUT" "$TMP/selfhome" "none: --allow-self prints the self home"

# ── two bridges on different accounts → ambiguous, exit 4 ───────────────────
P="$TMP/two"
fake_proc "$P" 700 0 "HOME=/root" "${BRIDGE[@]}" /root
fake_proc "$P" 800 61234 "HOME=/home/bridgeuser" "${BRIDGE[@]}" /home/bridgeuser
run "$P"
okc "$RC" 4 "two: exit 4"
okg "$OUT" "source=ambiguous" "two: ambiguous"
run "$P" --field home
okc "$OUT" "" "two: --field prints nothing"
# two bridges on the same account are one answer
P="$TMP/two-same"
fake_proc "$P" 700 0 "HOME=/root" "${BRIDGE[@]}" /root
fake_proc "$P" 701 0 "HOME=/root" "${BRIDGE[@]}" /root
run "$P" --field home
okc "$RC" 0 "two-same: exit 0"
okc "$OUT" "/root" "two-same: home"

# ── piped remote form: the resolver is self-contained ───────────────────────
P="$TMP/dual"
OUT="$(cd "$TMP" && CCC_BRIDGE_ACCOUNT_PROC_ROOT="$P" python3 - --field user < "$PY")"
okc "$OUT" "bridgeuser" "piped: python3 - --field user < bridge_account.py"

# ── usage error ─────────────────────────────────────────────────────────────
run "$TMP/none" --field password
okc "$RC" 1 "usage: an unknown field is exit 1, never the self-fallback 2"

echo "PASS=$pass FAIL=$fail"
[ "$fail" -eq 0 ]
