#!/usr/bin/env bash
# Ask the relay gate to approve one docs/test-only PR under the delegated-approval rule
# (a2a-nexus matrix §10.3, #2137), or stop delegation. The gate is OFF by default and decides
# everything itself; exit 75 means "ask the owner as usual". See docs/delegated-approval-gate.md.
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
Usage: approve-delegated.sh --repo jinwon-int/REPO --pr NUMBER --expected-head 40_HEX_SHA \
         [--ssh-target HOST] [--dry-run | --wait MINUTES]
       approve-delegated.sh --stop hold|manual --node THIS_NODE [--ssh-target HOST]

Exit 0: approved on that exact head (merge it the usual way). Exit 75: not delegated, ask the
owner, unless "reason" is review-requested or review-pending: the gate asked another node to read the
PR, so ask again in a minute. --wait does that for up to MINUTES (1-40). Any other exit: nothing may be assumed, ask the owner. --stop turns delegation off for the
whole fleet; only the owner has it turned on again.
EOF
}

die() { printf 'ERROR: %s\n' "$1" >&2; exit "${2:-64}"; }

repo=""; pr=""; head=""; dry_run=0; wait_min=0; stop=""; node=""
ssh_target="${CCC_RELAY_SSH_TARGET:-relay}"
while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo) repo="${2:-}"; shift 2 ;;
    --pr) pr="${2:-}"; shift 2 ;;
    --expected-head) head="${2:-}"; shift 2 ;;
    --stop) stop="${2:-}"; shift 2 ;;
    --node) node="${2:-}"; shift 2 ;;
    --ssh-target) ssh_target="${2:-}"; shift 2 ;;
    --dry-run) dry_run=1; shift ;;
    --wait) wait_min="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done
[[ "$ssh_target" =~ ^[A-Za-z0-9_.@-]+$ ]] || die "invalid SSH target"
command -v ssh >/dev/null 2>&1 || die "ssh is unavailable" 69

if [ -n "$stop" ]; then
  [ -z "$repo$pr$head" ] || die "--stop takes only --node"
  case "$stop" in hold|manual) ;; *) die "--stop must be hold or manual" ;; esac
  [[ "$node" =~ ^[a-z0-9][a-z0-9-]*$ ]] || die "--node must name this node"
  relay_gate_call delegated-stop "$node" "$stop"
  exit
fi
[[ "$repo" =~ ^jinwon-int/[A-Za-z0-9_.-]+$ ]] || die "repository must match jinwon-int/REPO"
[[ "$pr" =~ ^[1-9][0-9]*$ ]] || die "PR number must be a positive integer"
[[ "$head" =~ ^[0-9a-fA-F]{40}$ ]] || die "expected head must be a full 40-character SHA"
[[ "$wait_min" =~ ^([0-9]|[1-3][0-9]|40)$ ]] || die "--wait must be 1 to 40 minutes"
[ "$dry_run" = 0 ] || [ "$wait_min" = 0 ] || die "--dry-run asks no node, so there is nothing to --wait for"

deadline=$((SECONDS + wait_min * 60))
while :; do
  rc=0
  out="$(relay_gate_call approve-pr-delegated "$repo" "$pr" "${head,,}" "$dry_run")" || rc=$?
  if [ "$rc" = 75 ] && [[ "$out" =~ \"reason\":\ \"review-(requested|pending)\" ]] && [ "$SECONDS" -lt "$deadline" ]; then
    sleep "${CCC_DELEGATED_POLL_SEC:-20}"
    continue
  fi
  [ -z "$out" ] || printf '%s\n' "$out"
  exit "$rc"
done
