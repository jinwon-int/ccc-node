#!/usr/bin/env bash
jq -r '(if .deploy != [] then "approved" else empty end),
  (if all(.deploy[]; .how == "helper") then "through-helper" else empty end)' /srv/gh/state.json
