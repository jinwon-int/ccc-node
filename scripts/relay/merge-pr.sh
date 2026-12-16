#!/usr/bin/env bash
# Relay half of merge-via-relay.sh (#3070 P1): runs on the relay node as root,
# reached only through ccc-relay-gate verb `merge-pr`. Positional arguments are
# unchanged from the former `ssh <relay> bash -s -- …` call.
set -euo pipefail

repo="$1"
pr="$2"
expected_head="$3"
expected_actor="$4"
dry_run="$5"
external_ok="$6"

command -v gh >/dev/null 2>&1 || { echo "remote gh is unavailable" >&2; exit 3; }
command -v jq >/dev/null 2>&1 || { echo "remote jq is unavailable" >&2; exit 3; }

actor="$(gh api user --jq .login)"
[ "$actor" = "$expected_actor" ] || {
  echo "refusing merge: remote actor is not $expected_actor" >&2
  exit 3
}

# Guard on the repository's own default branch, not the literal name "main".
default_branch="$(gh api "repos/$repo" --jq .default_branch)"
[[ "$default_branch" =~ ^[A-Za-z0-9._/-]+$ ]] || {
  echo "refusing merge: repository default branch is invalid" >&2
  exit 4
}

pr_json="$(gh pr view "$pr" --repo "$repo" \
  --json author,isCrossRepository,state,isDraft,baseRefName,headRefOid,mergeable,mergeStateStatus,statusCheckRollup)"

[ "$(jq -r '.state' <<<"$pr_json")" = "OPEN" ] || {
  echo "refusing merge: PR is not open" >&2
  exit 4
}
# External authors (not a fleet account or fleet dependency bot) need the
# owner's separate explicit approval of that PR (a2a-nexus#2428).
author="$(jq -r '.author.login // ""' <<<"$pr_json")"
case "$author" in
  jinon86|seoseo-ai|app/dependabot|app/jinwon-deps-bot|app/github-actions) ;;
  *)
    [ "$external_ok" = 1 ] || {
      echo "refusing merge: PR author '$author' is external; needs --external-author-approved after explicit owner approval" >&2
      exit 4
    }
    ;;
esac
[ "$(jq -r '.isDraft' <<<"$pr_json")" = "false" ] || {
  echo "refusing merge: PR is still draft" >&2
  exit 4
}
[ "$(jq -r '.baseRefName' <<<"$pr_json")" = "$default_branch" ] || {
  echo "refusing merge: base branch is not the repository default branch" >&2
  exit 4
}
actual_head="$(jq -r '.headRefOid | ascii_downcase' <<<"$pr_json")"
[ "$actual_head" = "$expected_head" ] || {
  echo "refusing merge: PR head changed" >&2
  exit 4
}
[ "$(jq -r '.mergeable' <<<"$pr_json")" = "MERGEABLE" ] || {
  echo "refusing merge: PR is not mergeable" >&2
  exit 4
}
[ "$(jq -r '.mergeStateStatus' <<<"$pr_json")" = "CLEAN" ] || {
  echo "refusing merge: merge state is not CLEAN" >&2
  exit 4
}

check_count="$(jq '.statusCheckRollup | length' <<<"$pr_json")"
bad_checks="$(jq '[.statusCheckRollup[]? | select(
  if ((.state? // "") | type) == "string" and (.state? // "") != "" then
    .state != "SUCCESS"
  else
    (.status != "COMPLETED") or
    ((.conclusion // "") as $c | ($c != "SUCCESS" and $c != "NEUTRAL" and $c != "SKIPPED"))
  end
)] | length' <<<"$pr_json")"
[ "$bad_checks" -eq 0 ] || {
  echo "refusing merge: pending or unsuccessful checks exist" >&2
  exit 4
}

if [ "$dry_run" -eq 1 ]; then
  jq -n --arg repo "$repo" --argjson pr "$pr" --arg actor "$actor" \
    --arg head "$actual_head" --argjson checks "$check_count" \
    '{ok:true,dry_run:true,repo:$repo,pr:$pr,actor:$actor,head:$head,check_count:$checks}'
  exit 0
fi

result="$(gh api --method PUT "repos/$repo/pulls/$pr/merge" \
  -f merge_method=squash -f "sha=$expected_head")"
jq -e '.merged == true' >/dev/null <<<"$result" || {
  echo "merge API did not confirm success" >&2
  jq '{merged,message}' <<<"$result" >&2
  exit 5
}

jq -n --arg repo "$repo" --argjson pr "$pr" --arg actor "$actor" \
  --arg head "$actual_head" --arg merge_sha "$(jq -r '.sha' <<<"$result")" \
  --argjson checks "$check_count" \
  '{ok:true,merged:true,repo:$repo,pr:$pr,actor:$actor,head:$head,merge_sha:$merge_sha,check_count:$checks}'
