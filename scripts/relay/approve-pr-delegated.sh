#!/usr/bin/env bash
# Relay half of approve-delegated.sh (#2137, matrix §10.3): runs on the relay node as
# root, reached only through ccc-relay-gate verb `approve-pr-delegated`. All rules are in
# delegated_gate.py beside this file; -I keeps the caller's environment out of its imports.
set -euo pipefail
exec python3 -I "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/delegated_gate.py" approve "$@"
