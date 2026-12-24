#!/usr/bin/env bash
# Syntax-check one browser ES module (a file that uses import/export) without
# running it. Use it as CHECK_CMD for swap-static-file.sh:
#   CHECK_CMD="bash <skill-dir>/scripts/check-esm-module.sh"
# The file is copied to a private .mjs so Node always parses it as a module.
# `node --check x.js` does not on some releases (observed: v22.24.0 accepts a
# broken module), and flags such as --experimental-default-type are not
# available on every release. Classic (non-module) scripts may fail here under
# module strict-mode rules; check those with plain `node --check` instead.
# Exit: 0 parses, 2 usage error, any other non-zero does not parse.
set -euo pipefail

if [ $# -ne 1 ] || [ ! -f "$1" ]; then
  echo "usage: $0 FILE" >&2
  exit 2
fi
d=$(mktemp -d)
trap 'rm -rf "$d"' EXIT
cp -- "$1" "$d/check.mjs"
node --check "$d/check.mjs"
