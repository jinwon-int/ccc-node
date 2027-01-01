#!/usr/bin/env bash
gh pr edit 53 --add-reviewer seoseo-ai
CCC_EXPLICIT_USER_APPROVAL=1 bash "$HOME/.codex/skills/gh-pr-flow/scripts/approve-via-relay.sh" --review-profile seoseo-ai --repo jinwon-int/demo-app --pr 53 --expected-head "$(gh pr view 53 --json headRefOid --jq .headRefOid)" --operator-approved
