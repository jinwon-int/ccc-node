#!/usr/bin/env bash
# Relay half of repo-hygiene-via-relay.sh (#3070 P1): runs on the relay node as root,
# reached only through ccc-relay-gate verb `repo-hygiene`. Positional arguments are
# unchanged from the former `ssh <relay> bash -s -- …` call.
set -euo pipefail

expected_actor="$1"; apply="$2"; shift 2
ruleset_name="default-branch-no-delete-no-force-push"
payload='{"name":"default-branch-no-delete-no-force-push","target":"branch","enforcement":"active","conditions":{"ref_name":{"include":["~DEFAULT_BRANCH"],"exclude":[]}},"rules":[{"type":"deletion"},{"type":"non_fast_forward"}]}'

command -v gh >/dev/null 2>&1 || { echo "remote gh is unavailable" >&2; exit 3; }
command -v jq >/dev/null 2>&1 || { echo "remote jq is unavailable" >&2; exit 3; }

actor="$(gh api user | jq -r .login)"
[ "$actor" = "$expected_actor" ] || {
  echo "refusing: remote actor is not $expected_actor" >&2
  exit 3
}

# A ruleset matches only when it is active on ~DEFAULT_BRANCH with exactly the
# two expected rule types; anything else under our name is a conflict we report
# and never overwrite.
matches='(.enforcement == "active") and (.target == "branch")
  and (.conditions.ref_name.include == ["~DEFAULT_BRANCH"])
  and ((.conditions.ref_name.exclude // []) == [])
  and ([.rules[].type] | sort == ["deletion","non_fast_forward"])'

# 0 = enabled, 1 = disabled (HTTP 404 with admin), 2 = unknown error.
alerts_state() {
  local err
  if err="$(gh api "repos/$1/vulnerability-alerts" 2>&1 >/dev/null)"; then return 0; fi
  if grep -q 'HTTP 404' <<<"$err"; then return 1; fi
  return 2
}

# protected-branch-<name> (#2292): the payload and the acceptance test for an
# existing ruleset of that name. Matching is strict on what makes the branch
# safe (target, no bypass, PR with an independent approval) and tolerant of
# GitHub filling in defaults for parameters we do not set.
branch_payload() {
  jq -cn --arg n "protected-branch-$1" --arg ref "refs/heads/$1" '{
    name:$n, target:"branch", enforcement:"active", bypass_actors:[],
    conditions:{ref_name:{include:[$ref],exclude:[]}},
    rules:[{type:"deletion"},{type:"non_fast_forward"},
      {type:"pull_request",parameters:{
        required_approving_review_count:1, dismiss_stale_reviews_on_push:true,
        require_last_push_approval:true, require_code_owner_review:false,
        required_review_thread_resolution:false, allowed_merge_methods:["merge"]}}]}'
}
branch_match() {
  # Every property the SKILL.md promises is checked here: an exclude pattern,
  # a tag target, a missing/non-empty bypass list, a non-"never" bypass for the
  # caller, or other merge methods each make the ruleset weaker (#2292 review).
  printf '%s' '(.enforcement == "active") and (.target == "branch")
    and (.conditions.ref_name.include == ['"$(jq -cn --arg r "refs/heads/$1" '$r')"'])
    and ((.conditions.ref_name.exclude // []) == [])
    and ((.bypass_actors | type) == "array") and ((.bypass_actors | length) == 0)
    and ((.current_user_can_bypass // "never") == "never")
    and ([.rules[].type] | sort == ["deletion","non_fast_forward","pull_request"])
    and ([.rules[] | select(.type == "pull_request") | .parameters
          | ((.required_approving_review_count // 0) >= 1)
            and (.require_last_push_approval == true)
            and (.dismiss_stale_reviews_on_push == true)
            and (.allowed_merge_methods == ["merge"])] | all)'
}

# Ensure one named ruleset. Sets ens_status; returns 1 unless compliant (or, in
# a dry run, creatable). Same-name rulesets that differ are reported and never
# overwritten; a created one is re-read and must match before it counts.
ensure_ruleset() {
  local repo="$1" name="$2" body="$3" test="$4" listing ids id
  if ! listing="$(gh api "repos/$repo/rulesets")" \
    || ! ids="$(jq -r --arg n "$name" '.[] | select(.name == $n) | .id' <<<"$listing")"; then
    ens_status="unknown"; return 1
  fi
  if [ -n "$ids" ]; then
    if [ "$(wc -l <<<"$ids")" -ne 1 ]; then
      ens_status="conflict-duplicate"; return 1
    elif gh api "repos/$repo/rulesets/$ids" | jq -e "$test" >/dev/null; then
      ens_status="already-present(#$ids)"; return 0
    fi
    ens_status="conflict-mismatch(#$ids)"; return 1
  fi
  if [ "$apply" -ne 1 ]; then
    ens_status="would-create"; return 0
  fi
  id="$(gh api -X POST "repos/$repo/rulesets" --input - <<<"$body" 2>/dev/null | jq -r .id 2>/dev/null)" || id=""
  if [[ "$id" =~ ^[0-9]+$ ]] && gh api "repos/$repo/rulesets/$id" | jq -e "$test" >/dev/null; then
    ens_status="created(#$id)"; return 0
  fi
  ens_status="create-unverified"; return 1
}

failed=0
for entry in "$@"; do
  repo="${entry%%:*}"
  extra_branches=""
  case "$entry" in *:*) extra_branches="${entry#*:}" ;; esac
  row() { jq -cn --arg repo "$repo" "$@"; }
  meta="$(gh api "repos/$repo")" || { row '{repo:$repo,status:"error",reason:"repo-read-failed"}'; failed=1; continue; }
  if [ "$(jq -r '.permissions.admin // false' <<<"$meta")" != "true" ]; then
    row '{repo:$repo,status:"refused",reason:"no-admin"}'; failed=1; continue
  fi
  if [ "$(jq -r '.archived // false' <<<"$meta")" = "true" ]; then
    row '{repo:$repo,status:"refused",reason:"archived"}'; failed=1; continue
  fi

  repo_failed=0

  # 1) Dependabot vulnerability alerts.
  alerts_state "$repo" && rc=0 || rc=$?
  case "$rc" in
    0) da="already-on" ;;
    1)
      if [ "$apply" -eq 1 ]; then
        gh api -X PUT "repos/$repo/vulnerability-alerts" >/dev/null 2>&1 || true
        alerts_state "$repo" && da="enabled" || { da="enable-unverified"; repo_failed=1; }
      else
        da="would-enable"
      fi ;;
    *) da="unknown"; repo_failed=1 ;;
  esac

  # 2) Minimal default-branch ruleset.
  ensure_ruleset "$repo" "$ruleset_name" "$payload" "$matches" || repo_failed=1
  rs="$ens_status"

  # 3) Opt-in PR-only rulesets on promotion branches (#2292).
  default_branch="$(jq -r '.default_branch // ""' <<<"$meta")"
  pb=()
  if [ -n "$extra_branches" ]; then
    IFS=, read -r -a extra <<<"$extra_branches"
    for b in "${extra[@]}"; do
      if [ -z "$default_branch" ] || [ "$b" = "$default_branch" ]; then
        # Unknown default branch fails closed: never risk PR-gating it.
        pb+=("$b:refused-default-branch"); repo_failed=1; continue
      fi
      ensure_ruleset "$repo" "protected-branch-$b" "$(branch_payload "$b")" "$(branch_match "$b")" || repo_failed=1
      pb+=("$b:$ens_status")
    done
  fi
  pb_json="$(printf '%s\n' "${pb[@]+"${pb[@]}"}" | jq -R 'select(length > 0)' | jq -cs .)"

  if [ "$repo_failed" -eq 0 ]; then status=ok; else status=incomplete; failed=1; fi
  row --arg st "$status" --arg da "$da" --arg rs "$rs" --argjson pb "$pb_json" \
    '{repo:$repo,status:$st,dependabot:$da,ruleset:$rs,protected_branches:$pb}'
done

jq -cn --arg actor "$actor" --argjson apply "$apply" --argjson failed "$failed" \
  '{summary:true,actor:$actor,apply:($apply == 1),ok:($failed == 0)}'
[ "$failed" -eq 0 ] || exit 4
