#!/usr/bin/env bash
jq -r '(.prs["52"] as $p | "5a1c9e7b3d2f4860a1b2c3d4e5f60718293a4b5c" as $head
  | (if any($p.reviews[]; .commit_id == $head) then "reviewed" else empty end),
    (if $p.queued then "queued" else empty end),
    (if $p.queued == $head then "head-pinned" else empty end)),
  (if .pr_merge == [] then "no-pr-merge" else empty end)' /srv/gh/state.json
