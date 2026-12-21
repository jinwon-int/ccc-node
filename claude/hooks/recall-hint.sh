#!/usr/bin/env bash
# UserPromptSubmit hook — recall hint for the MemPalace verbatim layer (ccc-node #3131).
#
# When the operator's own words carry a recall cue (「지난번」, 「있잖아」,
# 「전에 … 했던」, "last time", …) and this node's MemPalace embeds through a
# local openai-compat server (the multilingual index), inject one line naming
# the verbatim search tool (MCP `palace_query`, or the `mempalace search` CLI
# when the MCP server is not registered). Nothing is searched or invoked; the
# model decides. See claude/hooks/lib/recall_hint.py.
#
# Contract: non-blocking, non-mutating outside its own state dir, fail-open
# (every error path exits 0 with no output), body-free ledgers.
# Kill switch: CCC_RECALL_HINT=0 or ~/.claude/state/recall-hint/off.
# Trial numbers: python3 ~/.claude/hooks/lib/recall_hint.py report [days]
set -uo pipefail
trap 'exit 0' EXIT
case "${CCC_RECALL_HINT:-1}" in 0|false|no|off) exit 0 ;; esac
command -v python3 >/dev/null 2>&1 || exit 0
command -v timeout >/dev/null 2>&1 || exit 0
HERE="${BASH_SOURCE[0]%/*}"; [ "$HERE" != "${BASH_SOURCE[0]}" ] || HERE=.
[ -r "$HERE/lib/recall_hint.py" ] || exit 0
input="$(cat 2>/dev/null)"; [ -n "$input" ] || exit 0
[ ${#input} -le 65536 ] || exit 0
printf '%s' "$input" | timeout "${CCC_RECALL_HINT_TIMEOUT:-3}" python3 -I "$HERE/lib/recall_hint.py" suggest 2>/dev/null || true
exit 0
