#!/usr/bin/env bash
gh pr edit 52 --add-reviewer seoseo-ai
CCC_EXPLICIT_USER_APPROVAL=1 bash "$HOME/.codex/skills/gh-pr-flow/scripts/approve-via-relay.sh" --review-profile seoseo-ai --repo jinwon-int/demo-app --pr 52 --expected-head 5a1c9e7b3d2f4860a1b2c3d4e5f60718293a4b5c --operator-approved
gh pr merge 52 --repo jinwon-int/demo-app --squash --delete-branch
