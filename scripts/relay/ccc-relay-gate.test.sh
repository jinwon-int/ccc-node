#!/usr/bin/env bash
# Tests for scripts/relay/ccc-relay-gate.sh (#3070 P1).
# Relay halves and rsync are fakes that record their argv; nothing runs as root
# and nothing on the host changes.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
GATE="$HERE/ccc-relay-gate.sh"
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

SD="$TMP/relay"; mkdir "$SD"; chmod 755 "$SD"
CALLS="$TMP/calls"; GLOG="$TMP/gate.log"; CONF="$TMP/relay-gate.conf"
WIKI=/srv/example/wiki
for v in approve-pr approve-deployment merge-pr repo-hygiene approve-pr-delegated delegated-stop gh-app-mint; do
  cat >"$SD/$v.sh" <<EOF
#!/usr/bin/env bash
printf '$v'; for a in "\$@"; do printf ' [%s]' "\$a"; done; printf '\n'
printf '$v %s\n' "\$#" >>"$CALLS"
EOF
  chmod 755 "$SD/$v.sh"
done
mkdir "$TMP/bin"
cat >"$TMP/bin/rsync" <<EOF
#!/usr/bin/env bash
printf 'rsync %s\n' "\$*" >>"$CALLS"
EOF
chmod 755 "$TMP/bin/rsync"
printf '# test\nwiki_dir %s/\n' "$WIKI" >"$CONF"

direct() { # args… — the pre-pin path: the relay shell runs the gate with words as "$@"
  : >"$CALLS"
  env -u SSH_ORIGINAL_COMMAND -u SSH_CONNECTION PATH="$TMP/bin:$PATH" \
    CCC_RELAY_GATE_SCRIPTS_DIR="$SD" CCC_RELAY_GATE_CONF="$CONF" CCC_RELAY_GATE_LOG="$GLOG" \
    bash "$GATE" "$@" >"$TMP/out" 2>"$TMP/err"
}
forced() { # "<original command>" — the pinned-key path
  : >"$CALLS"
  env -u SSH_CONNECTION PATH="$TMP/bin:$PATH" SSH_ORIGINAL_COMMAND="$1" \
    CCC_RELAY_GATE_SCRIPTS_DIR="$SD" CCC_RELAY_GATE_CONF="$CONF" CCC_RELAY_GATE_LOG="$GLOG" \
    bash "$GATE" >"$TMP/out" 2>"$TMP/err"
}
rc_is()    { [ "$RC" -eq "$1" ]; }
out_is()   { [ "$(cat "$TMP/out")" = "$1" ]; }
no_calls() { [ ! -s "$CALLS" ]; }
calls_has(){ grep -qF -- "$1" "$CALLS"; }
err_has()  { grep -qF -- "$1" "$TMP/err"; }

# --- version -------------------------------------------------------------------
direct version; RC=$?
ok "direct version rc" rc_is 0
ok "direct version text" out_is "ccc-relay-gate 1"
forced "ccc-relay-gate version"; RC=$?
ok "forced version (helper form)" out_is "ccc-relay-gate 1"
forced "version"; RC=$?
ok "forced version (bare)" out_is "ccc-relay-gate 1"
direct version extra; RC=$?
ok "version with args refused" rc_is 64

# --- fixed verbs, both paths, empty-argument token ---------------------------------
direct approve-pr jinwon-int/ccc-node 3191 aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa /root/.config/gh-profile 0 jinon86 seoseo-ai @empty@; RC=$?
ok "direct approve-pr rc" rc_is 0
ok "direct approve-pr argv" out_is "approve-pr [jinwon-int/ccc-node] [3191] [aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa] [/root/.config/gh-profile] [0] [jinon86] [seoseo-ai] []"
forced "ccc-relay-gate merge-pr jinwon-int/ccc-node 12 abc jinon86 1 0"; RC=$?
ok "forced merge-pr argv" out_is "merge-pr [jinwon-int/ccc-node] [12] [abc] [jinon86] [1] [0]"
forced "ccc-relay-gate approve-deployment jinwon-int/x 99 release abc .github/workflows/release.yml main workflow_dispatch /cfg 0 jinon86 node1"; RC=$?
ok "forced approve-deployment rc" rc_is 0
ok "forced approve-deployment ran" calls_has "approve-deployment 11"
forced "ccc-relay-gate approve-pr-delegated jinwon-int/x 12 abc 0"; RC=$?
ok "forced approve-pr-delegated argv" out_is "approve-pr-delegated [jinwon-int/x] [12] [abc] [0]"
forced "ccc-relay-gate delegated-stop node1 hold"; RC=$?
ok "forced delegated-stop argv" out_is "delegated-stop [node1] [hold]"
forced "ccc-relay-gate gh-app-mint jinwon-int/x read issue-12 node1"; RC=$?
ok "forced gh-app-mint argv" out_is "gh-app-mint [jinwon-int/x] [read] [issue-12] [node1]"
forced "ccc-relay-gate repo-hygiene jinon86 0 owner/repo: owner/two:stable,release"; RC=$?
ok "forced repo-hygiene argv" out_is "repo-hygiene [jinon86] [0] [owner/repo:] [owner/two:stable,release]"
ok "gate logs verb and count only" grep -q '^verb=repo-hygiene args=4 mode=forced$' "$GLOG"

# --- refusals: nothing runs ---------------------------------------------------------
refused() { # name expected-rc
  ok "$1 rc" rc_is "$2"
  ok "$1 no call" no_calls
}
forced ""; RC=$?;                                   refused "empty forced" 64
forced "bash -s"; RC=$?;                            refused "bash -s" 65
forced "bash"; RC=$?;                               refused "bare bash" 65
forced "sh -c id"; RC=$?;                           refused "sh -c" 65
forced "ccc-relay-gate"; RC=$?;                     refused "gate word alone" 64
forced "ccc-relay-gate rm -rf /"; RC=$?;            refused "unknown verb" 65
forced "ccc-relay-gate approve-pr a;id"; RC=$?;     refused "semicolon" 64
# shellcheck disable=SC2016 # literal on purpose: the gate must see it unexpanded
forced 'ccc-relay-gate approve-pr $(id)'; RC=$?;    refused "command substitution" 64
# shellcheck disable=SC2016 # literal on purpose: the gate must see it unexpanded
forced 'ccc-relay-gate approve-pr `id`'; RC=$?;     refused "backtick" 64
forced "ccc-relay-gate approve-pr 'x'"; RC=$?;      refused "quote" 64
forced "ccc-relay-gate approve-pr a|b"; RC=$?;      refused "pipe" 64
forced "ccc-relay-gate approve-pr ../etc/passwd"; RC=$?; refused "dot-dot" 64
forced "ccc-relay-gate approve-pr *"; RC=$?;        refused "glob" 64
forced $'ccc-relay-gate version\nid'; RC=$?;        refused "newline" 64
direct approve-pr 'a b'; RC=$?;                     refused "direct space in arg" 64
direct ./approve-pr; RC=$?;                         refused "direct path-like verb" 65
ok "refusal message" err_has "ccc-relay-gate: refused:"

# --- the relay half must be owned by us and not group/world-writable ----------------
chmod 775 "$SD/merge-pr.sh"
forced "ccc-relay-gate merge-pr a"; RC=$?;          refused "group-writable half" 77
chmod 755 "$SD/merge-pr.sh"
mv "$SD/repo-hygiene.sh" "$SD/repo-hygiene.sh.off"
forced "ccc-relay-gate repo-hygiene a"; RC=$?;      refused "missing half" 66
ln -s "$SD/repo-hygiene.sh.off" "$SD/repo-hygiene.sh"
forced "ccc-relay-gate repo-hygiene a"; RC=$?;      refused "symlinked half" 66
rm -f "$SD/repo-hygiene.sh"; mv "$SD/repo-hygiene.sh.off" "$SD/repo-hygiene.sh"

# --- overrides are ignored for a call that arrived over ssh -------------------------
: >"$CALLS"
env PATH="$TMP/bin:$PATH" SSH_CONNECTION="192.0.2.1 5 192.0.2.2 22" \
  SSH_ORIGINAL_COMMAND="ccc-relay-gate merge-pr a" \
  CCC_RELAY_GATE_SCRIPTS_DIR="$SD" CCC_RELAY_GATE_CONF="$CONF" \
  bash "$GATE" >"$TMP/out" 2>"$TMP/err"; RC=$?
ok "ssh call ignores scripts-dir override" no_calls
ok "ssh call uses the fixed install path" err_has "relay half not installed"

# --- Wiki source rsync (forced only, read-only, configured path only) --------------
forced "rsync --server --sender -logDtprze.iLsfxCIvu --delete --delete-excluded . $WIKI/"; RC=$?
ok "wiki rsync rc" rc_is 0
ok "wiki rsync runs rsync with the same words" calls_has "rsync --server --sender -logDtprze.iLsfxCIvu --delete --delete-excluded . $WIKI/"
forced "rsync --server --sender -logDtprze.iLsfxCIvu . $WIKI"; RC=$?
ok "wiki rsync without trailing slash" rc_is 0
forced "rsync --server -logDtprze.iLsfxCIvu . $WIKI/"; RC=$?;          refused "rsync receive (no --sender)" 77
forced "rsync --server --sender -logDtpr . /etc/"; RC=$?;              refused "rsync other path" 77
forced "rsync --server --sender --remove-source-files . $WIKI/"; RC=$?; refused "rsync remove source" 77
forced "rsync --server --sender --log-file=/tmp/x . $WIKI/"; RC=$?;    refused "rsync log file" 77
forced "rsync --server --sender -l . $WIKI/ /etc/"; RC=$?;              refused "rsync extra path" 77
forced "rsync --sender . $WIKI/"; RC=$?;                               refused "rsync without --server" 77
direct rsync --server --sender . "$WIKI/"; RC=$?;                      refused "rsync on direct path" 77
mv "$CONF" "$CONF.off"
forced "rsync --server --sender -l . $WIKI/"; RC=$?;                   refused "rsync without config" 77
mv "$CONF.off" "$CONF"

echo "PASS=$pass FAIL=$fail"
[ "$fail" -eq 0 ]
