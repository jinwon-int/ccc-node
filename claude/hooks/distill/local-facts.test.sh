#!/usr/bin/env bash
# Tests for distill/local-facts.sh — hermetic local state only.
# Verifies the distill→local-index learning loop: a fact distilled this session
# is appended to memory-facts.jsonl in the schema the SQLite index reads, with
# append-time dedup, bounded growth, fail-open, and an off-switch. The final
# block proves the end-to-end recall: index rebuild + search surfaces the fact.
set -uo pipefail
umask 077
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
LOCAL_FACTS="$HERE/local-facts.sh"
pass=0; fail=0
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }

export CCC_STATE_DIR="$TMP/state"
# Hermetic against operator shells (#1250 follow-up, #1292 class): audience-
# scoped nodes export CCC_MEMORY_FACTS_FILE/CCC_RESUME_FILE (plus audience
# roots) globally, and local-memory-commit.py hard-rejects any facts/resume
# path outside $CCC_STATE_DIR. Inherited values made every assertion here
# fail off-CI while CI stayed green under its clean runner environment.
unset CCC_MEMORY_FACTS_FILE CCC_RESUME_FILE \
      CCC_MEMORY_INDEX_DB CCC_MEMORY_CACHE_DIR \
      CCC_MEMORY_AUDIENCE CCC_MEMORY_AUDIENCE_SCOPED \
      CCC_MEMORY_AUDIENCE_ROOT CCC_MEMORY_SCOPE
mkdir -p "$CCC_STATE_DIR"
FACTS="$CCC_STATE_DIR/memory-facts.jsonl"

PAYLOAD='{"session_id":"sess-lf","trigger":"sessionend","distilled_at":"2026-06-28T00:00:00Z","honcho":[
  {"kind":"preference","text":"Operator prefers Helix as the current editor","subject":"operator"},
  {"kind":"decision","text":"Honcho auth is enforced via OAuth subprocess","subject":"honcho","because":"The API requires an OAuth-backed identity"}
],"wiki_candidates":[]}'

# ---- first append ----------------------------------------------------------
out="$(printf '%s' "$PAYLOAD" | bash "$LOCAL_FACTS" 2>&1)"; rc=$?
ok "first append exits 0" '[ "$rc" = 0 ]'
ok "first append reports two facts" 'grep -q "appended 2 fact" <<<"$out"'
ok "facts file has two lines" '[ "$(wc -l < "$FACTS")" = 2 ]'
ok "facts file is chmod 600" '[ "$(stat -c %a "$FACTS")" = 600 ]'
ok "each line is valid json with index schema" 'jq -e "select(.id and .kind and .text and .review == \"auto-local\" and .privacy == \"private\" and .source.type == \"distill\")" "$FACTS" >/dev/null'
ok "id is distill-prefixed" 'grep -q "^distill-" <<<"$(jq -re ".id" "$FACTS")"'
ok "tags carry distilled + trigger" 'jq -e "select((.tags | index(\"distilled\")) and (.tags | index(\"sessionend\")))" "$FACTS" >/dev/null'
ok "decision preserves its extracted reason" 'jq -e '\''select(.kind == "decision" and .because == "The API requires an OAuth-backed identity")'\'' "$FACTS" >/dev/null'
ok "facts without a reason omit the because key" '[ "$(jq -r '\''select(.kind == "preference") | has("because")'\'' "$FACTS")" = "false" ]'
ok "durability is omitted (index derives it)" '[ "$(jq -r "has(\"durability\")" "$FACTS" | sort -u)" = "false" ]'

# ---- dedup -----------------------------------------------------------------
out="$(printf '%s' "$PAYLOAD" | bash "$LOCAL_FACTS" 2>&1)"; rc=$?
ok "duplicate append exits 0" '[ "$rc" = 0 ]'
ok "duplicate append adds nothing" '[ "$(wc -l < "$FACTS")" = 2 ]'

# A new fact mixed with seen ones: only the new one is appended.
MIXED='{"session_id":"sess-lf2","trigger":"manual","honcho":[
  {"kind":"preference","text":"Operator prefers Helix as the current editor","subject":"operator"},
  {"kind":"fact","text":"Default memory profile is honcho","subject":"ccc"}
]}'
out="$(printf '%s' "$MIXED" | bash "$LOCAL_FACTS" 2>&1)"; rc=$?
ok "mixed append adds only the new fact" '[ "$rc" = 0 ] && grep -q "appended 1 fact" <<<"$out" && [ "$(wc -l < "$FACTS")" = 3 ]'

# ---- bounded growth --------------------------------------------------------
boundstate="$TMP/bound"; mkdir -p "$boundstate"
boundfacts="$boundstate/memory-facts.jsonl"
BIG='{"session_id":"sess-big","trigger":"manual","honcho":[
  {"kind":"fact","text":"alpha one"},{"kind":"fact","text":"beta two"},
  {"kind":"fact","text":"gamma three"},{"kind":"fact","text":"delta four"}
]}'
out="$(CCC_STATE_DIR="$boundstate" CCC_MEMORY_FACTS_FILE="$boundfacts" CCC_LOCAL_FACTS_MAX=2 \
  bash "$LOCAL_FACTS" <<<"$BIG" 2>&1)"; rc=$?
ok "bounded growth caps file at max, keeping most recent" '[ "$rc" = 0 ] && [ "$(wc -l < "$boundfacts")" = 2 ] && grep -q "delta four" "$boundfacts" && ! grep -q "alpha one" "$boundfacts"'

# ---- fail-open -------------------------------------------------------------
out="$(printf '' | bash "$LOCAL_FACTS" 2>&1)"; rc=$?
ok "empty input exits 0" '[ "$rc" = 0 ]'
out="$(printf 'not json at all {{{' | bash "$LOCAL_FACTS" 2>&1)"; rc=$?
ok "garbage input exits 0 with no crash" '[ "$rc" = 0 ]'
NOHONCHO='{"session_id":"x","trigger":"manual","honcho":[]}'
# shellcheck disable=SC2034  # before is read via eval inside ok()
before="$(wc -l < "$FACTS")"
out="$(printf '%s' "$NOHONCHO" | bash "$LOCAL_FACTS" 2>&1)"; rc=$?
ok "empty honcho list writes nothing" '[ "$rc" = 0 ] && [ "$(wc -l < "$FACTS")" = "$before" ]'

# ---- off-switch ------------------------------------------------------------
offstate="$TMP/off"; mkdir -p "$offstate"
touch "$offstate/distill.disabled"
out="$(CCC_STATE_DIR="$offstate" bash "$LOCAL_FACTS" <<<"$PAYLOAD" 2>&1)"; rc=$?
ok "off-switch skips and writes no facts file" '[ "$rc" = 0 ] && grep -q "disabled" <<<"$out" && [ ! -f "$offstate/memory-facts.jsonl" ]'

# ---- audience privacy labels ----------------------------------------------
audroot="$TMP/audiences"; private_scope="private-11111111111111111111111111111111"
sharedstate="$audroot/shared/state"; privatestate="$audroot/$private_scope/state"
mkdir -p "$sharedstate" "$privatestate"
CCC_STATE_DIR="$sharedstate" CCC_MEMORY_AUDIENCE_SCOPED=1 CCC_MEMORY_AUDIENCE=shared \
  CCC_MEMORY_AUDIENCE_ROOT="$audroot" CCC_MEMORY_SCOPE=shared \
  CCC_MEMORY_FACTS_FILE="$sharedstate/memory-facts.jsonl" \
  bash "$LOCAL_FACTS" <<<"$PAYLOAD" >/dev/null 2>&1
CCC_STATE_DIR="$privatestate" CCC_MEMORY_AUDIENCE_SCOPED=1 CCC_MEMORY_AUDIENCE=private \
  CCC_MEMORY_AUDIENCE_ROOT="$audroot" CCC_MEMORY_SCOPE="$private_scope" \
  CCC_MEMORY_FACTS_FILE="$privatestate/memory-facts.jsonl" \
  bash "$LOCAL_FACTS" <<<"$PAYLOAD" >/dev/null 2>&1
ok "shared audience facts are explicitly public" 'jq -e "select(.privacy == \"shared\" and .audience == \"shared\")" "$sharedstate/memory-facts.jsonl" >/dev/null'
ok "private audience facts stay private" 'jq -e "select(.privacy == \"private\" and .audience == \"private\")" "$privatestate/memory-facts.jsonl" >/dev/null'
badstate="$TMP/bad-audience"; mkdir -p "$badstate"
out="$(CCC_STATE_DIR="$badstate" CCC_MEMORY_AUDIENCE_SCOPED=1 CCC_MEMORY_AUDIENCE=unexpected CCC_MEMORY_AUDIENCE_ROOT="$audroot" CCC_MEMORY_SCOPE=shared bash "$LOCAL_FACTS" <<<"$PAYLOAD" 2>&1)"; rc=$?
ok "invalid scoped audience fails closed without writing" '[ "$rc" = 0 ] && grep -q "invalid audience" <<<"$out" && [ ! -e "$badstate/memory-facts.jsonl" ]'

# ---- end-to-end recall via index + search ----------------------------------
# A distilled fact must be locally recallable next session through the hot index.
if python3 -c "import sqlite3" 2>/dev/null; then
  e2e="$TMP/e2e"; mkdir -p "$e2e/memories" "$e2e/cache"
  e2efacts="$e2e/memory-facts.jsonl"
  E2E_PAYLOAD='{"session_id":"sess-e2e","trigger":"sessionend","honcho":[
    {"kind":"preference","text":"Operator switched the current editor to Helix from Neovim","subject":"operator"}
  ]}'
  CCC_STATE_DIR="$e2e" CCC_MEMORY_FACTS_FILE="$e2efacts" bash "$LOCAL_FACTS" <<<"$E2E_PAYLOAD" >/dev/null 2>&1
  CCC_STATE_DIR="$e2e" CCC_MEMORY_CACHE_DIR="$e2e/cache" CCC_MEMORY_DIR="$e2e/memories" \
    CCC_MEMORY_FACTS_FILE="$e2efacts" bash "$ROOT/scripts/ccc-memory-index.sh" rebuild >/dev/null 2>&1
  # shellcheck disable=SC2034  # out is read via eval inside ok()
  out="$(CCC_STATE_DIR="$e2e" CCC_MEMORY_INDEX_DB="$e2e/memory-index.sqlite" \
    bash "$ROOT/scripts/ccc-memory-search.sh" "current editor Helix" 2>&1)"; rc=$?
  ok "index+search recalls the distilled fact" '[ "$rc" = 0 ] && grep -qi "Helix" <<<"$out"'
else
  echo "skip: end-to-end recall (python sqlite3 absent)"
fi

# ---- provider-neutral two-target rollback transaction (#386) ---------------
combo="$TMP/combo"; mkdir -m 700 "$combo"
printf '{"id":"old","text":"old retained fact"}\n' > "$combo/memory-facts.jsonl"
printf '%s\n' '- 마지막 작업: old resume' > "$combo/resume.md"
chmod 600 "$combo/memory-facts.jsonl" "$combo/resume.md"
# shellcheck disable=SC2034  # combo_facts_before is read via eval inside ok()
combo_facts_before="$(cat "$combo/memory-facts.jsonl")"
# shellcheck disable=SC2034  # combo_resume_before is read via eval inside ok()
combo_resume_before="$(cat "$combo/resume.md")"
COMBO_PAYLOAD='{"session_id":"raw-session-must-not-enter-ledger","trigger":"sessionend","honcho":[
  {"kind":"fact","text":"new transactional fact","subject":"ccc"}
],"resume":{"last_activity":"new transactional resume","pending_action":"","awaiting_user":false,"open_question":"","next_step":"","evidence":[]}}'
CCC_STATE_DIR="$combo" python3 "$HERE/local-memory-commit.py" --mode both <<<"$COMBO_PAYLOAD" >/dev/null 2>&1
rc=$?
combo_action="$(tr -d '\n' < "$combo/memory-rollback/HEAD" 2>/dev/null)"
ok "combined Claude local write commits facts and resume under one action" \
  '[ "$rc" = 0 ] && grep -q "new transactional fact" "$combo/memory-facts.jsonl" && grep -q "new transactional resume" "$combo/resume.md" && [ "${#combo_action}" = 32 ] && [ "$(jq -r "select(.event==\"commit\") | .action_id" "$combo/memory-rollback/ledger.jsonl" | wc -l)" = 1 ]'
ok "Claude rollback metadata is owner-only and body-free" \
  '[ "$(stat -c %a "$combo/memory-rollback")" = 700 ] && [ "$(stat -c %a "$combo/memory-rollback/ledger.jsonl")" = 600 ] && ! grep -R "new transactional fact\\|new transactional resume\\|raw-session-must-not-enter-ledger" "$combo/memory-rollback/ledger.jsonl" "$combo/memory-rollback/actions/"*/manifest.json'
python3 "$ROOT/bridge/memory/local_memory_transaction.py" rollback \
  --state-dir "$combo" --action-id "$combo_action" >/dev/null 2>&1
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "Claude latest-head rollback restores both exact pre-images" \
  '[ "$rc" = 0 ] && [ "$(cat "$combo/memory-facts.jsonl")" = "$combo_facts_before" ] && [ "$(cat "$combo/resume.md")" = "$combo_resume_before" ]'

# ---- hook resume ordering by captured_at (#2320) ---------------------------
# A pending-drain replay of an old CLI backlog carries its original capture
# time (CLAUDE_DISTILL_CAPTURED_AT); it must not replace a resume captured
# later, while its facts still merge. Same rule as the bridge sink.
order_doc() {
  printf '{"session_id":"sess-order","trigger":"sessionend","honcho":[{"kind":"fact","text":"%s","subject":"ccc"}],"resume":{"last_activity":"%s"}}' "$1" "$2"
}
order_commit() {  # <state> <captured_at|""> <fact> <activity>
  local captured="$2"
  if [ -n "$captured" ]; then
    order_doc "$3" "$4" | CCC_STATE_DIR="$1" CLAUDE_DISTILL_CAPTURED_AT="$captured" \
      python3 "$HERE/local-memory-commit.py" --mode both 2>&1
  else
    order_doc "$3" "$4" | env -u CLAUDE_DISTILL_CAPTURED_AT CCC_STATE_DIR="$1" \
      python3 "$HERE/local-memory-commit.py" --mode both 2>&1
  fi
}
iso_ago() { python3 -c 'import sys; from datetime import datetime, timedelta, timezone; print((datetime.now(timezone.utc) - timedelta(minutes=int(sys.argv[1]))).strftime("%Y-%m-%dT%H:%M:%SZ"))' "$1"; }
NEWER_RESUME='<!-- ccc-node:distill captured_at=2026-10-15T01:00:00.000000Z schema=1 provider=claude thread_hash=abc trigger=auto_new -->
- 마지막 작업: newer bridge resume'

ord="$TMP/order-newer"; mkdir -m 700 "$ord"
printf '%s\n' "$NEWER_RESUME" > "$ord/resume.md"; chmod 600 "$ord/resume.md"
# shellcheck disable=SC2034  # ord_before is read via eval inside ok()
ord_before="$(cat "$ord/resume.md")"
out="$(order_commit "$ord" 2026-10-14T05:00:00Z "stale backlog fact" "stale backlog resume")"; rc=$?
ok "older capture keeps the newer stamped resume" \
  '[ "$rc" = 0 ] && [ "$(cat "$ord/resume.md")" = "$ord_before" ] && grep -q "resume kept reason=newer-capture" <<<"$out"'
ok "older capture still merges its facts" \
  'grep -q "stale backlog fact" "$ord/memory-facts.jsonl" && grep -q "targets=memory-facts.jsonl$" <<<"$out"'
out="$(order_commit "$ord" 2026-10-15T01:00:00Z "equal capture fact" "equal capture resume")"; rc=$?
ok "equal capture replaces the resume (later commit wins, as in the sink)" \
  '[ "$rc" = 0 ] && grep -q "equal capture resume" "$ord/resume.md" && [ "$(head -1 "$ord/resume.md")" = "<!-- ccc-node:distill captured_at=2026-10-15T01:00:00.000000Z provider=claude -->" ] && ! grep -q "resume kept" <<<"$out"'
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(order_commit "$ord" 2026-10-15T02:00:00Z "newer capture fact" "newer capture resume")"; rc=$?
ok "newer capture replaces the stamped resume" \
  '[ "$rc" = 0 ] && grep -q "newer capture resume" "$ord/resume.md" && grep -q "newer capture fact" "$ord/memory-facts.jsonl"'

# Header-less resume (pre-#2310 hook output): #2309 mtime proxy.
hl="$TMP/order-headerless"; mkdir -m 700 "$hl"
printf '%s\n' '- 마지막 작업: today cli resume' > "$hl/resume.md"; chmod 600 "$hl/resume.md"
touch -d "@$(( $(date +%s) - 3600 ))" "$hl/resume.md"
order_commit "$hl" "$(iso_ago 1440)" "day-old backlog fact" "day-old backlog resume" >/dev/null
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "headerless resume newer by mtime is kept; facts merge" \
  '[ "$rc" = 0 ] && grep -q "today cli resume" "$hl/resume.md" && ! grep -q "day-old backlog resume" "$hl/resume.md" && grep -q "day-old backlog fact" "$hl/memory-facts.jsonl"'
order_commit "$hl" "$(iso_ago 1)" "fresh capture fact" "fresh capture resume" >/dev/null
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "headerless resume older by mtime is replaced by a newer capture" \
  '[ "$rc" = 0 ] && grep -q "fresh capture resume" "$hl/resume.md"'
nc="$TMP/order-nocapture"; mkdir -m 700 "$nc"
printf '%s\n' "$NEWER_RESUME" > "$nc/resume.md"; chmod 600 "$nc/resume.md"
order_commit "$nc" "" "direct run fact" "direct run resume" >/dev/null
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "a run without a capture time still writes (no ordering basis)" \
  '[ "$rc" = 0 ] && [ "$(cat "$nc/resume.md")" = "- 마지막 작업: direct run resume" ]'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
