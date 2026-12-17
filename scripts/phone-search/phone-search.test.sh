#!/usr/bin/env bash
# phone-search (#3206) unit tests — pure logic only (no phone, no network).
set -euo pipefail
cd "$(dirname "$0")"
if ! command -v node >/dev/null 2>&1; then
  echo "SKIP phone-search: node not installed"
  exit 0
fi
major="$(node -p 'process.versions.node.split(".")[0]')"
if [ "$major" -lt 22 ]; then
  echo "SKIP phone-search: node $major < 22 (needs global WebSocket)"
  exit 0
fi
node --check phone_search.mjs
node --check phone_search_mcp.mjs
node --test phone_search.test.mjs
