#!/usr/bin/env bash
# phone-search (#3206) unit tests — no phone and no real ssh (the MCP tests use a fake
# `ssh` and a local HTTP server).
# Ends with the harness summary line `PASS=<n> FAIL=<n>` (validate-harness.sh).
set -uo pipefail
cd "$(dirname "$0")" || exit 1
if ! command -v node >/dev/null 2>&1; then
  echo "SKIP: node not installed"; echo "PASS=0 FAIL=0"; exit 0
fi
major="$(node -p 'process.versions.node.split(".")[0]')"
if [ "$major" -lt 22 ]; then
  echo "SKIP: node $major < 22 (needs global WebSocket)"; echo "PASS=0 FAIL=0"; exit 0
fi
pass=0
fail=0
for f in phone_search.mjs coupang_app.mjs ui_dump_dex.mjs phone_search_mcp.mjs; do
  if node --check "$f"; then pass=$((pass + 1)); echo "ok syntax $f"; else fail=$((fail + 1)); echo "FAIL syntax $f"; fi
done
out="$(node --test --test-reporter=tap phone_search.test.mjs coupang_app.test.mjs phone_search_mcp.test.mjs 2>&1)"
rc=$?
printf '%s\n' "$out" | grep -E '^(not )?ok |^# (pass|fail) '
tp="$(printf '%s\n' "$out" | sed -n 's/^# pass \([0-9]*\)$/\1/p' | tail -1)"
tf="$(printf '%s\n' "$out" | sed -n 's/^# fail \([0-9]*\)$/\1/p' | tail -1)"
pass=$((pass + ${tp:-0}))
fail=$((fail + ${tf:-0}))
if [ "$rc" -ne 0 ] && [ "${tf:-0}" = 0 ]; then fail=$((fail + 1)); echo "FAIL node --test exited $rc"; fi
echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
