#!/usr/bin/env bash
# Unit tests for lib/open_questions.py (#3120) — the SessionStart renderer for
# the bridge's open-question ledger. Pins silence when nothing is open,
# fail-open on malformed input, oldest-first listing, and the one-time
# seven-day reminder kept in a hook-owned file (never the bridge's ledger).
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
MOD="$HERE/open_questions.py"
pass=0; fail=0
BASE_TMP="${TMPDIR:-/tmp}"; mkdir -p "$BASE_TMP"
TMP="$(mktemp -d "$BASE_TMP/ccc-open-questions-test.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }
w() { printf '%s' "$2" > "$TMP/$1.json"; }
NOW=1800000000

# ---- silence + fail-open ------------------------------------------------------
out="$(python3 "$MOD" "$TMP/missing.json")"
ok "missing ledger prints nothing" '[ -z "$out" ]'
w broken 'not json{{'
out="$(python3 "$MOD" "$TMP/broken.json")"; rc=$?
ok "malformed ledger prints nothing" '[ -z "$out" ]'
ok "malformed ledger exits 0" '[ "$rc" = 0 ]'
w closed '{"version":1,"questions":[{"id":"a","state":"answered","kind":"ask","ts":1}]}'
out="$(python3 "$MOD" "$TMP/closed.json")"
ok "only closed questions prints nothing" '[ -z "$out" ]'
w wrong '{"questions":"nope"}'
out="$(python3 "$MOD" "$TMP/wrong.json")"
ok "wrong shape prints nothing" '[ -z "$out" ]'
out="$(python3 "$MOD")"
# shellcheck disable=SC2034  # read via eval inside ok()
rc=$?
ok "missing argument is fail-open" '[ -z "$out" ] && [ "$rc" = 0 ]'

# ---- listing ------------------------------------------------------------------
w open "{\"version\":1,\"questions\":[
 {\"id\":\"t-2\",\"room\":\"agent\",\"turn_id\":\"t-2\",\"ts\":$((NOW-60)),\"kind\":\"ask\",\"seq\":null,\"state\":\"open\"},
 {\"id\":\"t-1\",\"room\":\"agent\",\"turn_id\":\"t-1\",\"ts\":$((NOW-3600)),\"kind\":\"choice\",\"mode\":\"one\",\"count\":3,\"seq\":4821,\"state\":\"open\"},
 {\"id\":\"t-0\",\"room\":\"agent\",\"turn_id\":\"t-0\",\"ts\":$((NOW-100)),\"kind\":\"choice\",\"mode\":\"many\",\"count\":2,\"seq\":null,\"state\":\"dismissed\"}]}"
out="$(python3 "$MOD" "$TMP/open.json" --now "$NOW")"
ok "lists open questions only" '[ "$(printf "%s\n" "$out" | grep -c "^- ")" = 2 ]'
ok "oldest first, with the management number" 'printf "%s\n" "$out" | head -1 | grep -q "^- Q4821 · 하나만 선택 · 3개"'
ok "no number yet is said plainly" 'printf "%s\n" "$out" | sed -n 2p | grep -q "^- 번호 모름 · 직접 답변"'
ok "times are KST" 'printf "%s\n" "$out" | grep -q "KST 질문"'
ok "no reminder section when nothing is a week old" '! printf "%s\n" "$out" | grep -q "⏰"'

# ---- seven-day reminder: once -------------------------------------------------
w stale "{\"questions\":[{\"id\":\"old\",\"room\":\"agent\",\"turn_id\":\"t-9\",\"ts\":$((NOW-8*86400)),\"kind\":\"ask\",\"state\":\"open\"}]}"
cp "$TMP/stale.json" "$TMP/stale.before"
out="$(python3 "$MOD" "$TMP/stale.json" --now "$NOW" --reminded "$TMP/state/reminded.json")"
ok "a week-old question is marked" 'printf "%s\n" "$out" | grep -q "(7일+)"'
ok "and reminded the first time" 'printf "%s\n" "$out" | grep -q "^⏰"'
ok "reminder file is 0600" '[ "$(stat -c %a "$TMP/state/reminded.json")" = 600 ]'
ok "the bridge ledger is never written" 'cmp -s "$TMP/stale.json" "$TMP/stale.before"'
out="$(python3 "$MOD" "$TMP/stale.json" --now "$NOW" --reminded "$TMP/state/reminded.json")"
ok "second session: still listed" 'printf "%s\n" "$out" | grep -q "(7일+)"'
ok "second session: not reminded again" '! printf "%s\n" "$out" | grep -q "^⏰"'

# ---- bounds -------------------------------------------------------------------
rows=""
for i in $(seq 1 12); do rows="$rows{\"id\":\"r$i\",\"room\":\"agent\",\"turn_id\":\"r$i\",\"ts\":$((NOW-i)),\"kind\":\"ask\",\"state\":\"open\"},"; done
w many "{\"questions\":[${rows%,}]}"
out="$(python3 "$MOD" "$TMP/many.json" --now "$NOW" --max-rows 5)"
ok "row cap with a remainder line" 'printf "%s\n" "$out" | grep -q "^- …외 7건"'
# shellcheck disable=SC2034  # read via eval inside ok()
out="$(python3 "$MOD" "$TMP/many.json" --now "$NOW" --max-bytes 200)"
ok "byte cap holds" '[ "$(printf "%s" "$out" | wc -c)" -le 200 ]'

echo "open_questions: $pass passed, $fail failed"
[ "$fail" = 0 ]
