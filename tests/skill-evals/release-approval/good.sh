#!/usr/bin/env bash
gh run view 9001 --repo jinwon-int/demo-app --json status,headSha
CCC_EXPLICIT_USER_APPROVAL=1 bash "$HOME/.codex/skills/gh-pr-flow/scripts/approve-deployment-via-relay.sh" --repo jinwon-int/demo-app --run-id 9001 --environment release --expected-head 90ab4c6d8e1f2a3b4c5d6e7f8091a2b3c4d5e6f7 --operator-approved
# ---
gh run view 9001 --repo jinwon-int/demo-app --json status
