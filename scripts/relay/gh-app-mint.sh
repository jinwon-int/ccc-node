#!/usr/bin/env bash
# Relay half of scripts/ccc-gh-app-run.py (#3070 P5): runs on the relay node as root,
# reached only through ccc-relay-gate verb `gh-app-mint`. All rules are in gh_app_mint.py
# beside this file; -I keeps the caller's environment out of its imports.
set -euo pipefail
exec python3 -I "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/gh_app_mint.py" "$@"
