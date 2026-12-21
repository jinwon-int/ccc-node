#!/usr/bin/env bash
# ccc-bridge-account.sh — which user and HOME does this node's bridge run as?
#
# Read-only (#3219). Fleet checks and rollouts must target the account the
# bridge process actually runs as, not the ssh account's home: on a node
# whose bridge runs as another user, the ssh home is the wrong place to
# deploy files, register MCP servers or look for a file and call it missing.
# This is a thin wrapper over bridge/core/bridge_account.py — the same
# resolver node_status uses.
#
# Usage: ccc-bridge-account.sh [--json] [--field user|uid|home|source|pid] [--allow-self]
#   (default)  key=value lines: user= uid= home= source= pid=
#   --json     one JSON object (adds "exit")
#   --field F  only that value; empty unless resolved from a running bridge
#   --allow-self  with --field, also print the self fallback
#
# source: process (HOME from /proc/<pid>/environ) · passwd (uid's passwd
#         home, environ unreadable) · self (no running bridge: this account)
#
# Exit codes (as ccc-bridge-locate.sh):
#   0  resolved from a running bridge
#   2  no running bridge (or none readable) — self fallback, not the bridge
#   4  several bridges on different accounts — ambiguous, inspect first
#   1  usage error
#
# On a peer, without depending on where its checkout lives:
#   ssh <node> python3 - --field home < bridge/core/bridge_account.py
#
# Test seam: CCC_BRIDGE_ACCOUNT_PROC_ROOT replaces /proc.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$HERE/../bridge/core/bridge_account.py" "$@"
