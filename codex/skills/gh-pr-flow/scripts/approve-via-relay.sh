#!/usr/bin/env bash
# Submit an exact-head approval through one allowlisted relay-held review profile.
# Credentials remain on the relay node and are never printed, copied, or reconfigured.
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
Usage: approve-via-relay.sh --review-profile seoseo-ai|jinon86 \
  --repo jinwon-int/REPO --pr NUMBER --expected-head 40_HEX_SHA \
  --operator-approved [--base PROMOTION_BRANCH] [--ssh-target HOST] [--dry-run]

--base reviews a PR into a promotion branch (e.g. stable, #2292) instead of
the default branch. It is accepted only when that branch carries the
protected-branch ruleset shape (deletion + non_fast_forward + a pull_request
rule requiring at least one approval); master/main are always refused (#2492).
EOF
}

die() {
  printf 'ERROR: %s\n' "$1" >&2
  exit "${2:-64}"
}

repo=""
pr=""
expected_head=""
review_profile=""
profile_seen=0
ssh_target="${CCC_RELAY_SSH_TARGET:-relay}"
approved=0
dry_run=0
promotion_base=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --review-profile)
      [ "$profile_seen" -eq 0 ] || die "--review-profile may be specified only once"
      review_profile="${2:-}"
      profile_seen=1
      shift 2
      ;;
    --repo) repo="${2:-}"; shift 2 ;;
    --pr) pr="${2:-}"; shift 2 ;;
    --expected-head) expected_head="${2:-}"; shift 2 ;;
    --ssh-target) ssh_target="${2:-}"; shift 2 ;;
    --base) promotion_base="${2:-}"; shift 2 ;;
    --operator-approved) approved=1; shift ;;
    --dry-run) dry_run=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

case "$review_profile" in
  seoseo-ai)
    expected_actor="seoseo-ai"
    expected_author="jinon86"
    review_config="${CCC_SEOSEO_AI_GH_CONFIG_DIR:-/root/.config/gh-seoseo-ai}"
    ;;
  jinon86)
    expected_actor="jinon86"
    expected_author="seoseo-ai"
    review_config="${CCC_JINON86_GH_CONFIG_DIR:-/root/.config/gh}"
    ;;
  *) die "--review-profile must be seoseo-ai or jinon86" ;;
esac

[ "${CCC_EXPLICIT_USER_APPROVAL:-0}" = "1" ] \
  || die "fresh explicit user approval is required"
[ "$approved" -eq 1 ] \
  || die "--operator-approved is required for this exact PR"
[[ "$repo" =~ ^jinwon-int/[A-Za-z0-9_.-]+$ ]] \
  || die "repository must match jinwon-int/REPO"
[[ "$pr" =~ ^[1-9][0-9]*$ ]] \
  || die "PR number must be a positive integer"
[[ "$expected_head" =~ ^[0-9a-fA-F]{40}$ ]] \
  || die "expected head must be a full 40-character SHA"
[[ "$ssh_target" =~ ^[A-Za-z0-9_.@-]+$ ]] \
  || die "invalid SSH target"
# A promotion branch (#2492) is named explicitly; master/main never qualify —
# those are default branches whose approvals go through the ordinary path.
if [ -n "$promotion_base" ]; then
  [[ "$promotion_base" =~ ^[A-Za-z0-9._-]+$ ]] \
    || die "--base must be a plain branch name"
  case "${promotion_base,,}" in
    master|main) die "--base must not be master/main; omit it for default-branch PRs" ;;
  esac
fi
[[ "$review_config" =~ ^/[A-Za-z0-9_./-]+$ ]] \
  || die "invalid remote gh config directory"
[[ "/$review_config/" != *"/../"* ]] \
  || die "remote gh config directory must not contain parent traversal"
command -v ssh >/dev/null 2>&1 || die "ssh is unavailable" 69

# The remote block's stdout is the caller's contract (one JSON line), so it is
# captured and re-emitted unchanged; its exit code is preserved. Nothing below
# the block may write to stdout.
set +e
remote_out="$(relay_gate_call approve-pr "$repo" "$pr" "${expected_head,,}" "$review_config" "$dry_run" "$expected_actor" "$expected_author" "$promotion_base"
)"
remote_rc=$?
set -e
[ -z "$remote_out" ] || printf '%s\n' "$remote_out"
[ "$remote_rc" -eq 0 ] || exit "$remote_rc"

# Delegated-approval Phase 1 SHADOW recorder (a2a-nexus#2317, ccc-node#2137):
# after a real (non-dry-run) approval, record which 전결표 tier the structured
# evidence maps to. Best-effort and quiet on stdout — it never changes or fails
# the approval above. CCC_DELEGATED_SHADOW=0 disables it.
if [ "$dry_run" -eq 0 ] && [ "${CCC_DELEGATED_SHADOW:-1}" != "0" ] \
   && printf '%s' "$remote_out" | jq -e '.ok == true and .approved == true' >/dev/null 2>&1; then
  shadow_py="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/delegated_approval_shadow.py"
  if [ -f "$shadow_py" ] && command -v python3 >/dev/null 2>&1; then
    shadow_args=(record --repo "$repo" --pr "$pr" --head "${expected_head,,}" --approver "$expected_actor")
    [ -z "$promotion_base" ] || shadow_args+=(--promotion)
    python3 "$shadow_py" "${shadow_args[@]}" \
      || echo "delegated-approval shadow: recorder exited $? (approval unaffected)" >&2
  fi
fi
