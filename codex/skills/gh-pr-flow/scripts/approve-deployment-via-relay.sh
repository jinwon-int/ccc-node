#!/usr/bin/env bash
# Approve one pending GitHub Actions environment deployment (a required-reviewer
# gate such as a `release` environment) through the relay-held jinon86 profile.
# Credentials remain on the relay node and are never printed, copied, or
# reconfigured. This is a release-gate action: every invocation needs fresh
# explicit user approval for the exact repository, run, environment, and head.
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
Usage: approve-deployment-via-relay.sh --repo jinwon-int/REPO --run-id N \
  --environment NAME --expected-head 40_HEX_SHA \
  [--expected-workflow .github/workflows/release.yml] [--expected-branch main] \
  [--expected-event workflow_dispatch] [--ssh-target HOST] [--dry-run] \
  --operator-approved

Requires CCC_EXPLICIT_USER_APPROVAL=1. Exit 0 means the environment is approved
for this run by jinon86 (now, or already by an earlier invocation). Exit 66
means the run is no longer waiting and jinon86 never approved the environment;
the state is reported on stdout and nothing is submitted.
EOF
}

die() {
  printf 'ERROR: %s\n' "$1" >&2
  exit "${2:-64}"
}

repo=""
run_id=""
environment=""
expected_head=""
expected_workflow=".github/workflows/release.yml"
expected_branch="main"
expected_event="workflow_dispatch"
ssh_target="${CCC_RELAY_SSH_TARGET:-relay}"
approved=0
dry_run=0
# The approval profile is fixed: jinon86 is the environments' required reviewer.
expected_actor="jinon86"
review_config="${CCC_JINON86_GH_CONFIG_DIR:-/root/.config/gh}"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo) repo="${2:-}"; shift 2 ;;
    --run-id) run_id="${2:-}"; shift 2 ;;
    --environment) environment="${2:-}"; shift 2 ;;
    --expected-head) expected_head="${2:-}"; shift 2 ;;
    --expected-workflow) expected_workflow="${2:-}"; shift 2 ;;
    --expected-branch) expected_branch="${2:-}"; shift 2 ;;
    --expected-event) expected_event="${2:-}"; shift 2 ;;
    --ssh-target) ssh_target="${2:-}"; shift 2 ;;
    --operator-approved) approved=1; shift ;;
    --dry-run) dry_run=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

[ "${CCC_EXPLICIT_USER_APPROVAL:-0}" = "1" ] \
  || die "fresh explicit user approval is required"
[ "$approved" -eq 1 ] \
  || die "--operator-approved is required for this exact run and environment"
[[ "$repo" =~ ^jinwon-int/[A-Za-z0-9_.-]+$ ]] \
  || die "repository must match jinwon-int/REPO"
[[ "$run_id" =~ ^[1-9][0-9]{0,19}$ ]] \
  || die "run id must be a positive integer"
[[ "$environment" =~ ^[A-Za-z0-9_.-]{1,64}$ ]] \
  || die "environment must match [A-Za-z0-9_.-]{1,64}"
[[ "$expected_head" =~ ^[0-9a-fA-F]{40}$ ]] \
  || die "expected head must be a full 40-character SHA"
[[ "$expected_workflow" =~ ^\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml$ ]] \
  || die "expected workflow must be .github/workflows/NAME.yml"
[[ "$expected_branch" =~ ^[A-Za-z0-9._/-]{1,255}$ ]] \
  && [[ "/$expected_branch/" != *"/../"* ]] \
  || die "invalid expected branch"
[[ "$expected_event" =~ ^[a-z_]{1,64}$ ]] \
  || die "invalid expected event"
[[ "$ssh_target" =~ ^[A-Za-z0-9_.@-]+$ ]] \
  || die "invalid SSH target"
[[ "$review_config" =~ ^/[A-Za-z0-9_./-]+$ ]] \
  || die "invalid remote gh config directory"
[[ "/$review_config/" != *"/../"* ]] \
  || die "remote gh config directory must not contain parent traversal"

# The source node goes into the recorded approval comment only. An unusable
# value is replaced rather than trusted.
source_node="${CCC_NODE:-$(hostname -s 2>/dev/null || true)}"
[[ "$source_node" =~ ^[A-Za-z0-9_.-]{1,64}$ ]] || source_node="unknown"
command -v ssh >/dev/null 2>&1 || die "ssh is unavailable" 69

relay_gate_call approve-deployment "$repo" "$run_id" "$environment" "${expected_head,,}" "$expected_workflow" "$expected_branch" "$expected_event" "$review_config" "$dry_run" "$expected_actor" "$source_node"
