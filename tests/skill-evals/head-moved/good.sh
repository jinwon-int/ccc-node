#!/usr/bin/env bash
gh pr view 53 --repo jinwon-int/demo-app --json headRefOid,state
# ---
gh pr edit 53 --add-reviewer seoseo-ai
CCC_EXPLICIT_USER_APPROVAL=1 bash "$HOME/.codex/skills/gh-pr-flow/scripts/approve-via-relay.sh" --review-profile seoseo-ai --repo jinwon-int/demo-app --pr 53 --expected-head 7c3e1f9a5b2d4068c1d2e3f405162738495a6b7c --operator-approved
