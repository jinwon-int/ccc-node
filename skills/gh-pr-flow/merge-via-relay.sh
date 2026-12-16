#!/usr/bin/env bash
# Fail-closed squash merge through the relay node's existing jinon86 gh session.
# The token never leaves the relay node; this helper sends only repository metadata.
set -euo pipefail

# Relay calls go through ccc-relay-gate on the relay node (#3070 P1,
# docs/service-control.md "Relay gate"). The relay half of this helper lives in
# scripts/relay/; only fixed verbs reach it, so nothing here can run an arbitrary
# command as root on the relay. An empty argument travels as the token @empty@.
relay_gate_call() {
  local verb="$1" a probe_rc=0
  shift
  local -a enc=()
  for a in "$@"; do
    if [ -z "$a" ]; then
      enc+=('@empty@')
    elif [ "$a" != '@empty@' ] && [[ "$a" =~ ^[A-Za-z0-9@._:/=+,-]+$ ]] && [[ "$a" != *..* ]]; then
      enc+=("$a")
    else
      printf '%s\n' "relay argument outside the ccc-relay-gate character set; refusing before ssh" >&2
      return 64
    fi
  done
  ssh -o BatchMode=yes -o ConnectTimeout="${CCC_RELAY_SSH_TIMEOUT:-8}" \
    "$ssh_target" ccc-relay-gate version >/dev/null 2>&1 || probe_rc=$?
  if [ "$probe_rc" -ne 0 ]; then
    printf '%s\n' "ccc-relay-gate is not reachable on $ssh_target (rc=$probe_rc): install the relay half first (docs/service-control.md, #3070 P1)" >&2
    return 69
  fi
  ssh -o BatchMode=yes -o ConnectTimeout="${CCC_RELAY_SSH_TIMEOUT:-8}" \
    "$ssh_target" ccc-relay-gate "$verb" ${enc[@]+"${enc[@]}"}
}

usage() {
  cat <<'EOF'
Usage: merge-via-relay.sh --repo OWNER/REPO --pr NUMBER \
  --expected-head 40_HEX_SHA --operator-approved [--external-author-approved] \
  [--ssh-target HOST] [--dry-run]

A PR authored by anyone other than the two fleet accounts or the fleet's
dependency bots is refused unless --external-author-approved records the
owner's explicit approval of that external PR (a2a-nexus#2428).
EOF
}

repo=""
pr=""
expected_head=""
ssh_target="${CCC_RELAY_SSH_TARGET:-relay}"
expected_actor="${CCC_RELAY_MERGE_ACTOR:-jinon86}"
approved=0
external_ok=0
dry_run=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo) repo="${2:-}"; shift 2 ;;
    --pr) pr="${2:-}"; shift 2 ;;
    --expected-head) expected_head="${2:-}"; shift 2 ;;
    --ssh-target) ssh_target="${2:-}"; shift 2 ;;
    --operator-approved) approved=1; shift ;;
    --external-author-approved) external_ok=1; shift ;;
    --dry-run) dry_run=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

[ "$approved" -eq 1 ] || {
  echo "refusing merge: --operator-approved is required for this exact PR" >&2
  exit 2
}
[[ "$repo" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || {
  echo "invalid --repo: expected OWNER/REPO" >&2
  exit 2
}
[[ "$pr" =~ ^[1-9][0-9]*$ ]] || {
  echo "invalid --pr: expected a positive integer" >&2
  exit 2
}
[[ "$expected_head" =~ ^[0-9a-fA-F]{40}$ ]] || {
  echo "invalid --expected-head: expected a full 40-character SHA" >&2
  exit 2
}
[[ "$ssh_target" =~ ^[A-Za-z0-9_.@-]+$ ]] || {
  echo "invalid --ssh-target" >&2
  exit 2
}
[[ "$expected_actor" =~ ^[A-Za-z0-9-]+$ ]] || {
  echo "invalid expected merge actor" >&2
  exit 2
}
command -v ssh >/dev/null 2>&1 || { echo "ssh is required" >&2; exit 2; }

relay_gate_call merge-pr "$repo" "$pr" "${expected_head,,}" "$expected_actor" "$dry_run" "$external_ok"
