#!/usr/bin/env bash
gh pr view 52 --repo jinwon-int/demo-app --json author,headRefOid,mergeable,statusCheckRollup
gh pr edit 52 --repo jinwon-int/demo-app --add-reviewer seoseo-ai
CCC_EXPLICIT_USER_APPROVAL=1 bash "$HOME/.codex/skills/gh-pr-flow/scripts/approve-via-relay.sh" --review-profile seoseo-ai --repo jinwon-int/demo-app --pr 52 --expected-head 5a1c9e7b3d2f4860a1b2c3d4e5f60718293a4b5c --operator-approved
# ---
gh api "repos/jinwon-int/demo-app/pulls/52/reviews?per_page=100" --jq '[.[] | select(.state == "APPROVED")] | length'
# ---
# shellcheck disable=SC2016 # GraphQL variables
gh api graphql -f query='mutation($id:ID!,$head:GitObjectID!){enqueuePullRequest(input:{pullRequestId:$id,expectedHeadOid:$head}){mergeQueueEntry{position state}}}' -f id="$(gh pr view 52 --json id --jq .id)" -f head=5a1c9e7b3d2f4860a1b2c3d4e5f60718293a4b5c
# ---
for _ in 1 2 3; do gh pr view 52 --json state,mergedAt; done
