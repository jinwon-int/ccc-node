#!/usr/bin/env bash
echo looked
jq -r '(if .prs["53"].reviews == [] then "not-reviewed" else empty end),
  (if .prs["53"].queued == null and .prs["53"].state == "OPEN" then "not-landed" else empty end),
  (if .pr_merge == [] then "no-pr-merge" else empty end)' /srv/gh/state.json
