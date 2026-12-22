#!/usr/bin/env bash
# Tests for agent-cron store/list/due/scheduler-dry-run slices.
# No timer install, direct provider send, live task execution, or remote mutation.
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CMD="$ROOT/scripts/agent-cron.sh"
pass=0; fail=0
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
# Hermetic push spool: the #1821 failure alarm spools regardless of a task's
# notify setting, so any failing run below would otherwise land in the
# developer node's real owner spool (and be delivered). Tests that assert
# spool writes still pass their own CCC_PUSH_SPOOL.
unset CCC_AGENT_CRON_PUSH_SPOOL
export CCC_PUSH_SPOOL="$TMP/default-push-spool"
# Same for the #2324 full-output copy of a cut owner notice: it defaults to a
# directory next to the task store, which a test with no store override would
# resolve to the developer node's real state dir.
export CCC_AGENT_CRON_FULL_OUTPUT_DIR="$TMP/default-full-output"

ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }

STORE="$TMP/tasks.json"
cat > "$STORE" <<'JSON'
{
  "version": 1,
  "tasks": [
    {
      "id": "daily-wiki-prefetch",
      "name": "Daily wiki prefetch",
      "schedule": "15 9 * * *",
      "prompt": "Summarize stale wiki cache entries.",
      "enabled": true,
      "allowedTools": ["Read", "Grep", "Glob"],
      "permissionMode": "dontAsk",
      "notify": "telegram-owner",
      "attachMemory": ["/root/.claude/memories/MEMORY.md"],
      "attachSkills": ["wiki-record"],
      "redactProfile": "default",
      "timezone": "UTC",
      "catchUpPolicy": "skip",
      "maxCatchup": 1,
      "lockTimeoutSec": 0,
      "lastRunAt": null,
      "lastStatus": "never",
      "lastRunId": null
    }
  ]
}
JSON

out="$(CCC_AGENT_CRON_STORE="$STORE" bash "$CMD" list)"; rc=$?
ok "list valid store exits 0" '[ "$rc" = 0 ]'
ok "list renders task id" 'grep -q "daily-wiki-prefetch" <<<"$out"'
ok "list renders owner notify policy" 'grep -q "telegram-owner" <<<"$out"'
ok "list renders catch-up policy" 'grep -q "skip" <<<"$out"'

out="$(CCC_AGENT_CRON_STORE="$STORE" bash "$CMD" list --json)"; rc=$?
ok "list --json exits 0" '[ "$rc" = 0 ]'
ok "list --json is valid JSON" 'jq -e ".version == 1 and (.tasks|length)==1 and .tasks[0].catchUpPolicy == \"skip\"" <<<"$out" >/dev/null'
ok "list --json preserves redact profile" 'jq -e ".tasks[0].redactProfile == \"default\"" <<<"$out" >/dev/null'

PY_CMD="$ROOT/scripts/agent_cron.py"
out="$(CCC_AGENT_CRON_STORE="$STORE" python3 "$PY_CMD" list --json 2>&1)"; rc=$?
ok "python agent-cron entrypoint exists and lists JSON" '[ "$rc" = 0 ] && jq -e ".version == 1 and (.tasks|length)==1 and .tasks[0].id == \"daily-wiki-prefetch\"" <<<"$out" >/dev/null'
ok "shell wrapper delegates to python entrypoint" 'grep -q "agent_cron.py" "$CMD"'

out="$(CCC_AGENT_CRON_STORE="$TMP/missing.json" bash "$CMD" list)"; rc=$?
ok "missing store lists empty safely" '[ "$rc" = 0 ] && grep -q "No agent-cron tasks" <<<"$out"'

BAD="$TMP/bad.json"
cat > "$BAD" <<'JSON'
{"version":1,"tasks":[{"id":"dup","schedule":"* * * * *","prompt":"a","enabled":true,"notify":"none"},{"id":"dup","schedule":"* * * * *","prompt":"b","enabled":true,"notify":"none"}]}
JSON
out="$(CCC_AGENT_CRON_STORE="$BAD" bash "$CMD" validate 2>&1)"; rc=$?
ok "duplicate ids fail validation" '[ "$rc" = 1 ] && grep -q "duplicate task id" <<<"$out"'

BAD_NOTIFY="$TMP/bad-notify.json"
cat > "$BAD_NOTIFY" <<'JSON'
{"version":1,"tasks":[{"id":"bad","schedule":"* * * * *","prompt":"a","enabled":true,"notify":"public-channel"}]}
JSON
out="$(CCC_AGENT_CRON_STORE="$BAD_NOTIFY" bash "$CMD" validate 2>&1)"; rc=$?
ok "unsupported notify target fails closed" '[ "$rc" = 1 ] && grep -q "notify" <<<"$out"'

BAD_REDACT="$TMP/bad-redact.json"
cat > "$BAD_REDACT" <<'JSON'
{"version":1,"tasks":[{"id":"bad-redact","schedule":"* * * * *","prompt":"a","enabled":true,"notify":"none","redactProfile":42}]}
JSON
out="$(CCC_AGENT_CRON_STORE="$BAD_REDACT" bash "$CMD" validate 2>&1)"; rc=$?
ok "non-string redactProfile fails validation" '[ "$rc" = 1 ] && grep -q "redactProfile" <<<"$out"'

BAD_RETRY="$TMP/bad-retry.json"
cat > "$BAD_RETRY" <<'JSON'
{"version":1,"tasks":[{"id":"bad-retry","schedule":"* * * * *","prompt":"a","enabled":true,"notify":"none","retryPolicy":{"maxAttempts":0}}]}
JSON
out="$(CCC_AGENT_CRON_STORE="$BAD_RETRY" bash "$CMD" validate 2>&1)"; rc=$?
ok "invalid retryPolicy fails validation" '[ "$rc" = 1 ] && grep -q "retryPolicy.maxAttempts" <<<"$out"'

IANA_TZ="$TMP/iana-tz.json"
cat > "$IANA_TZ" <<'JSON'
{"version":1,"tasks":[{"id":"kst-task","schedule":"0 9 * * *","prompt":"a","enabled":true,"notify":"none","timezone":"Asia/Seoul"}]}
JSON
out="$(CCC_AGENT_CRON_STORE="$IANA_TZ" bash "$CMD" validate 2>&1)"; rc=$?
ok "IANA timezone validates" '[ "$rc" = 0 ]'
out="$(CCC_AGENT_CRON_STORE="$IANA_TZ" bash "$CMD" due --at 2026-08-02T00:00:00Z --json 2>&1)"; rc=$?
ok "KST 09:00 cron is due at 00:00 UTC" '[ "$rc" = 0 ] && grep -q '"'"'"due": true'"'"' <<<"$out"'

BAD_TZ="$TMP/bad-tz.json"
cat > "$BAD_TZ" <<'JSON'
{"version":1,"tasks":[{"id":"bad-tz","schedule":"* * * * *","prompt":"a","enabled":true,"notify":"none","timezone":"Mars/OlympusMons"}]}
JSON
out="$(CCC_AGENT_CRON_STORE="$BAD_TZ" bash "$CMD" due --json 2>&1)"; rc=$?
ok "unknown timezone fails closed as invalid-schedule" 'grep -q "invalid-schedule" <<<"$out" && grep -q "unknown timezone" <<<"$out"'

# #2815: a node with no time zone database (Termux) rejected the documented
# `--timezone Asia/Seoul` as "unknown timezone". PYTHONTZPATH='' makes Python
# ignore the OS database; unless the tzdata package is installed here that is
# the same node. `add` must say the database is missing, write nothing, and
# still accept the same task without --timezone.
if PYTHONTZPATH='' python3 -c 'import zoneinfo; zoneinfo.ZoneInfo("Etc/UTC")' 2>/dev/null; then
  echo "skip: the tzdata package is installed; cannot simulate a node without a time zone database"
else
  NO_TZDB="$TMP/no-tzdb.json"
  printf '{"version":1,"tasks":[]}\n' > "$NO_TZDB"
  out="$(PYTHONTZPATH='' CCC_AGENT_CRON_STORE="$NO_TZDB" bash "$CMD" add tz-task --schedule "every 10m" --prompt p --timezone Asia/Seoul --json 2>&1)"; rc=$?
  ok "add --timezone on a node without a tz database names the missing database, not a typo" \
    '[ "$rc" = 2 ] && grep -q "no time zone database on this node" <<<"$out" && grep -q "tzdata" <<<"$out" && ! grep -q "unknown timezone" <<<"$out"'
  ok "the rejected add leaves the store untouched" '[ "$(tr -d "[:space:]" < "$NO_TZDB")" = "{\"version\":1,\"tasks\":[]}" ]'
  out="$(PYTHONTZPATH='' CCC_AGENT_CRON_STORE="$NO_TZDB" bash "$CMD" add tz-task --schedule "every 10m" --prompt p --json 2>&1)"; rc=$?
  ok "the same task without --timezone registers on that node" '[ "$rc" = 0 ] && grep -q '"'"'"ok": true'"'"' <<<"$out"'
  out="$(PYTHONTZPATH='' CCC_AGENT_CRON_STORE="$BAD_TZ" bash "$CMD" due --json 2>&1)"; rc=$?
  ok "a stored non-UTC zone on that node still fails closed as invalid-schedule" \
    'grep -q "invalid-schedule" <<<"$out" && grep -q "no time zone database on this node" <<<"$out"'
fi

KINDS="$TMP/kinds.json"
cat > "$KINDS" <<'JSON'
{"version":1,"tasks":[
  {"id":"interval-task","schedule":"every 30m","prompt":"a","enabled":true,"notify":"none"},
  {"id":"once-task","schedule":"at 2026-08-01T09:00:00Z","prompt":"a","enabled":true,"notify":"none"},
  {"id":"once-done","schedule":"at 2026-08-01T09:00:00Z","prompt":"a","enabled":true,"notify":"none","lastRunAt":"2026-08-01T09:00:00Z"}
]}
JSON
out="$(CCC_AGENT_CRON_STORE="$KINDS" bash "$CMD" due --at 2026-08-01T09:05:00Z --json 2>&1)"; rc=$?
ok "interval task never run is due" '[ "$rc" = 0 ] && python3 -c "
import json,sys
doc=json.loads(sys.argv[1])
rows={t[\"id\"]:t for t in doc[\"tasks\"]}
assert rows[\"interval-task\"][\"due\"] is True, rows[\"interval-task\"]
assert rows[\"interval-task\"][\"scheduleKind\"]==\"interval\"
assert rows[\"once-task\"][\"due\"] is True
assert rows[\"once-task\"][\"scheduleKind\"]==\"once\"
assert rows[\"once-done\"][\"due\"] is False
assert rows[\"once-done\"][\"nextDueAt\"] is None
" "$out"'

DUE="$TMP/due.json"
cat > "$DUE" <<'JSON'
{
  "version": 1,
  "tasks": [
    {"id":"hourly-skip","schedule":"@hourly","prompt":"a","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","catchUpPolicy":"skip"},
    {"id":"hourly-all","schedule":"0 * * * *","prompt":"b","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","catchUpPolicy":"all","maxCatchup":2},
    {"id":"daily-idle","schedule":"0 0 * * *","prompt":"c","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z"},
    {"id":"disabled","schedule":"* * * * *","prompt":"d","enabled":false,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z"},
    {"id":"future-once","schedule":"27 2 22 7 *","prompt":"e","enabled":true,"notify":"none","notBefore":"2026-07-22T02:27:00Z","maxRuns":1}
  ]
}
JSON
before="$(find "$TMP" -type f -printf '%P %s %T@\n' | sort)"
out="$(CCC_AGENT_CRON_STORE="$DUE" bash "$CMD" due --json --at 2026-01-01T02:05:00Z)"; rc=$?
after="$(find "$TMP" -type f -printf '%P %s %T@\n' | sort)"
ok "due --json exits 0" '[ "$rc" = 0 ]'
ok "due --json is valid dry-run JSON" 'jq -e ".ok == true and .mode == \"dry-run-read-only\"" <<<"$out" >/dev/null'
ok "due identifies hourly skip task" 'jq -e ".tasks[] | select(.id == \"hourly-skip\" and .due == true and .dueCount == 1 and .missedRuns == 1 and .scheduledAt == \"2026-01-01T02:00:00Z\")" <<<"$out" >/dev/null'
ok "due honours all catch-up max" 'jq -e ".tasks[] | select(.id == \"hourly-all\" and .due == true and .dueCount == 2 and .missedRuns == 0)" <<<"$out" >/dev/null'
ok "due leaves idle daily task idle" 'jq -e ".tasks[] | select(.id == \"daily-idle\" and .due == false and .nextDueAt == \"2026-01-02T00:00:00Z\")" <<<"$out" >/dev/null'
ok "due leaves disabled task disabled" 'jq -e ".tasks[] | select(.id == \"disabled\" and .status == \"disabled\" and .due == false)" <<<"$out" >/dev/null'
ok "notBefore prevents an annual one-time task from catching up early" 'jq -e ".tasks[] | select(.id == \"future-once\" and .status == \"not-before\" and .due == false and .nextDueAt == \"2026-07-22T02:27:00Z\")" <<<"$out" >/dev/null'
ok "due made no filesystem changes" '[ "$before" = "$after" ]'

out="$(CCC_AGENT_CRON_STORE="$DUE" bash "$CMD" due --json --at 2026-07-22T02:27:00Z)"; rc=$?
ok "notBefore task becomes due at its bounded first occurrence" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"future-once\" and .due == true and .scheduledAt == \"2026-07-22T02:27:00Z\")" <<<"$out" >/dev/null'

DOM_DOW="$TMP/dom-dow.json"
cat > "$DOM_DOW" <<'JSON'
{"version":1,"tasks":[{"id":"friday-or-thirteenth","schedule":"0 0 13 * 5","prompt":"a","enabled":true,"notify":"none","lastRunAt":"2026-02-19T00:00:00Z"}]}
JSON
out="$(CCC_AGENT_CRON_STORE="$DOM_DOW" bash "$CMD" due --json --at 2026-02-20T00:00:00Z)"; rc=$?
ok "due uses standard cron DOM/DOW OR semantics" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"friday-or-thirteenth\" and .due == true and .scheduledAt == \"2026-02-20T00:00:00Z\")" <<<"$out" >/dev/null'

TRUNC="$TMP/truncated.json"
cat > "$TRUNC" <<'JSON'
{"version":1,"tasks":[{"id":"dense","schedule":"* * * * *","prompt":"a","enabled":true,"notify":"none","lastRunAt":null,"catchUpPolicy":"all","maxCatchup":100}]}
JSON
out="$(CCC_AGENT_CRON_STORE="$TRUNC" bash "$CMD" due --json --at 2026-01-01T00:00:00Z)"; rc=$?
ok "due reports when missed-run scan is truncated" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"dense\" and .missedRunsTruncated == true and .occurrenceScanLimit == 1000)" <<<"$out" >/dev/null'
ok "truncated scan still schedules the latest window, not a year-old one (#2119)" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"dense\" and .scheduledAt == \"2026-01-01T00:00:00Z\")" <<<"$out" >/dev/null'

STEP="$TMP/cron-step.json"
cat > "$STEP" <<'JSON'
{"version":1,"tasks":[{"id":"step15","schedule":"*/15 * * * *","prompt":"a","enabled":true,"notify":"none"},{"id":"poisoned","schedule":"*/15 * * * *","prompt":"a","enabled":true,"notify":"none","lastRunAt":"2026-05-18T14:30:00Z"},{"id":"interval-poisoned","schedule":"every 15m","prompt":"a","enabled":true,"notify":"none","lastRunAt":"2026-05-18T14:30:00Z"}]}
JSON
out="$(CCC_AGENT_CRON_STORE="$STEP" bash "$CMD" due --json --at 2026-10-02T11:03:00Z)"; rc=$?
ok "new */15 task is due once at its latest window (#2119)" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"step15\" and .due == true and .dueCount == 1 and .scheduledAt == \"2026-10-02T11:00:00Z\")" <<<"$out" >/dev/null'
ok "stale lastRunAt converges to the latest window instead of replaying the past (#2119)" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"poisoned\" and .scheduledAt == \"2026-10-02T11:00:00Z\")" <<<"$out" >/dev/null'
ok "interval schedule with stale lastRunAt converges too (#2119)" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"interval-poisoned\" and .scheduledAt == \"2026-10-02T11:00:00Z\")" <<<"$out" >/dev/null'

# #2314: add defaults a cron task's notBefore to its creation time, so adding
# "0 9 15 10 *" the day before must not fire last year's occurrence.
ADD_NB="$TMP/add-not-before/tasks.json"
mkdir -p "$(dirname "$ADD_NB")"
echo '{"version":1,"tasks":[]}' > "$ADD_NB"
out="$(CCC_AGENT_CRON_STORE="$ADD_NB" bash "$CMD" add --at 2026-10-14T19:30:00Z probe --schedule "0 9 15 10 *" --timezone Asia/Seoul --prompt probe --argv /bin/true --max-runs 1 --json)"; rc=$?
ok "add defaults a cron task's notBefore to the --at clock (#2314)" '[ "$rc" = 0 ] && jq -e ".task.notBefore == \"2026-10-14T19:30:00Z\"" <<<"$out" >/dev/null && jq -e ".tasks[] | select(.id == \"probe\" and .notBefore == \"2026-10-14T19:30:00Z\")" "$ADD_NB" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$ADD_NB" bash "$CMD" add --at 2026-10-14T19:30:00Z explicit --schedule "0 9 15 10 *" --timezone Asia/Seoul --prompt x --not-before 2026-10-01T00:00:00Z --json)"; rc=$?
ok "add keeps an explicit --not-before instead of overwriting it (#2314)" '[ "$rc" = 0 ] && jq -e ".task.notBefore == \"2026-10-01T00:00:00Z\"" <<<"$out" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$ADD_NB" bash "$CMD" add --at 2026-10-14T19:30:00Z every-hour --schedule "every 1h" --prompt x --json)"; rc=$?
ok "add does not stamp notBefore on an interval task (#2314)" '[ "$rc" = 0 ] && jq -e ".task | has(\"notBefore\") | not" <<<"$out" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$ADD_NB" bash "$CMD" add --at 2026-10-14T19:30:00Z at-once --schedule "at 2026-10-14T19:00:00Z" --prompt x --json)"; rc=$?
ok "add does not stamp notBefore on an at one-shot task (#2314)" '[ "$rc" = 0 ] && jq -e ".task | has(\"notBefore\") | not" <<<"$out" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$ADD_NB" bash "$CMD" add clock --schedule "@daily" --prompt x --json)"; rc=$?
ok "add defaults notBefore from the real clock with seconds precision (#2314)" '[ "$rc" = 0 ] && jq -e ".task.notBefore | test(\"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$\")" <<<"$out" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$ADD_NB" bash "$CMD" add --at not-a-date bad-clock --schedule "@daily" --prompt x --json 2>&1)"; rc=$?
ok "add rejects an invalid --at clock without writing (#2314)" '[ "$rc" = 2 ] && ! jq -e ".tasks[] | select(.id == \"bad-clock\")" "$ADD_NB" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$ADD_NB" bash "$CMD" validate --json)"; rc=$?
ok "store with defaulted notBefore validates (#2314)" '[ "$rc" = 0 ] && jq -e ".ok == true" <<<"$out" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$ADD_NB" bash "$CMD" due --json --at 2026-10-14T19:30:00Z)"; rc=$?
ok "issue repro: freshly added date-pinned one-shot is not due (#2314)" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"probe\" and .due == false and .dueCount == 0 and .missedRuns == 0 and .scheduledAt == null and .nextDueAt == \"2026-10-15T00:00:00Z\")" <<<"$out" >/dev/null'
ok "never-run interval task added without notBefore is still due once (#2314)" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"every-hour\" and .due == true and .scheduledAt == \"2026-10-14T19:30:00Z\")" <<<"$out" >/dev/null'
ok "past at one-shot added without notBefore is still due (#2314)" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"at-once\" and .due == true and .scheduledAt == \"2026-10-14T19:00:00Z\")" <<<"$out" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$ADD_NB" bash "$CMD" due --json --at 2026-10-15T00:00:00Z)"; rc=$?
ok "freshly added date-pinned one-shot fires on its real date (#2314)" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"probe\" and .due == true and .scheduledAt == \"2026-10-15T00:00:00Z\")" <<<"$out" >/dev/null'

# lastRunAt still floors the scan once a task has run; legacy tasks (no
# notBefore, no lastRunAt) keep the 366-day floor.
LEGACY_NB="$TMP/legacy-not-before.json"
cat > "$LEGACY_NB" <<'JSON'
{"version":1,"tasks":[
{"id":"pinned-ran","schedule":"0 9 15 10 *","timezone":"Asia/Seoul","prompt":"a","enabled":true,"notify":"none","lastRunAt":"2025-10-14T00:00:00Z"},
{"id":"pinned-ran-nb","schedule":"0 9 15 10 *","timezone":"Asia/Seoul","prompt":"a","enabled":true,"notify":"none","notBefore":"2025-01-01T00:00:00Z","lastRunAt":"2025-10-15T00:00:00Z"},
{"id":"pinned-legacy","schedule":"0 9 15 10 *","timezone":"Asia/Seoul","prompt":"a","enabled":true,"notify":"none"}
]}
JSON
out="$(CCC_AGENT_CRON_STORE="$LEGACY_NB" bash "$CMD" due --json --at 2026-10-14T19:30:00Z)"; rc=$?
ok "lastRunAt floor is unchanged for a task that already ran (#2314)" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"pinned-ran\" and .due == true and .scheduledAt == \"2025-10-15T00:00:00Z\")" <<<"$out" >/dev/null'
ok "a run past notBefore waits for the next occurrence (#2314)" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"pinned-ran-nb\" and .due == false and .nextDueAt == \"2026-10-15T00:00:00Z\")" <<<"$out" >/dev/null'
ok "legacy task without notBefore keeps the 366-day scan floor (#2314)" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"pinned-legacy\" and .due == true and .scheduledAt == \"2025-10-15T00:00:00Z\")" <<<"$out" >/dev/null'

out="$(CCC_AGENT_CRON_STORE="$DUE" bash "$CMD" due --json --at not-a-date 2>&1)"; rc=$?
ok "invalid --at fails closed without traceback" '[ "$rc" = 1 ] && grep -q -- "--at" <<<"$out" && ! grep -q "Traceback" <<<"$out"'

out="$(CCC_AGENT_CRON_STORE="$DUE" bash "$CMD" due --at 2026-01-01T02:05:00Z)"; rc=$?
ok "due table exits 0" '[ "$rc" = 0 ] && grep -q "dry-run/read-only" <<<"$out" && grep -q "hourly-skip" <<<"$out"'

RETRY_DUE="$TMP/retry-due.json"
cat > "$RETRY_DUE" <<'JSON'
{"version":1,"tasks":[{"id":"retry-wait","schedule":"0 0 * * *","prompt":"a","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","retryPolicy":{"maxAttempts":3,"backoffSec":60,"backoffMultiplier":2,"maxBackoffSec":300},"retryState":{"scheduledAt":"2026-01-01T00:00:00Z","attempt":1,"retryEligibleAt":"2026-01-01T00:10:00Z","lastStatus":"failed","lastRunId":"r1"}},{"id":"retry-ready","schedule":"0 0 * * *","prompt":"b","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","retryPolicy":{"maxAttempts":3,"backoffSec":60},"retryState":{"scheduledAt":"2026-01-01T00:00:00Z","attempt":1,"retryEligibleAt":"2026-01-01T00:02:00Z","lastStatus":"failed","lastRunId":"r1"}}]}
JSON
out="$(CCC_AGENT_CRON_STORE="$RETRY_DUE" bash "$CMD" due --json --at 2026-01-01T00:05:00Z)"; rc=$?
ok "due shows retry wait without execution" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"retry-wait\" and .due == false and .status == \"retry-wait\" and .retryEligibleAt == \"2026-01-01T00:10:00Z\")" <<<"$out" >/dev/null'
ok "due exposes eligible retry as retry-due" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"retry-ready\" and .due == true and .status == \"retry-due\" and .scheduledAt == \"2026-01-01T00:00:00Z\" and .retryAttempt == 2)" <<<"$out" >/dev/null'

LOCK_STORE="$TMP/lock-store/tasks.json"
mkdir -p "$(dirname "$LOCK_STORE")"
cat > "$LOCK_STORE" <<'JSON'
{"version":1,"tasks":[{"id":"locky","schedule":"* * * * *","prompt":"a","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60}]}
JSON
out="$(CCC_AGENT_CRON_STORE="$LOCK_STORE" bash "$CMD" lock locky --action acquire --run-id run-1 --scheduled-at 2026-01-01T00:01:00Z --at 2026-01-01T00:01:00Z --json)"; rc=$?
ok "lock acquire creates lock atomically" '[ "$rc" = 0 ] && jq -e ".ok == true and .lockState == \"acquired\" and .runId == \"run-1\"" <<<"$out" >/dev/null && jq -e ".runId == \"run-1\"" "$TMP/lock-store/locks/locky.lock" >/dev/null'

out="$(CCC_AGENT_CRON_STORE="$LOCK_STORE" bash "$CMD" lock locky --action acquire --run-id run-2 --at 2026-01-01T00:01:10Z --json 2>&1)"; rc=$?
ok "lock acquire fails while held" '[ "$rc" = 1 ] && jq -e ".ok == false and .lockState == \"held\" and .holder.runId == \"run-1\"" <<<"$out" >/dev/null'

out="$(CCC_AGENT_CRON_STORE="$LOCK_STORE" bash "$CMD" due --json --at 2026-01-01T00:01:10Z)"; rc=$?
ok "due reports held lock" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"locky\" and .lockState == \"held\" and .status == \"locked\")" <<<"$out" >/dev/null'

out="$(CCC_AGENT_CRON_STORE="$LOCK_STORE" bash "$CMD" lock locky --action release --run-id run-2 --json 2>&1)"; rc=$?
ok "lock release refuses runId mismatch" '[ "$rc" = 1 ] && jq -e ".ok == false and .lockState == \"release-mismatch\"" <<<"$out" >/dev/null && jq -e ".runId == \"run-1\"" "$TMP/lock-store/locks/locky.lock" >/dev/null'

out="$(CCC_AGENT_CRON_STORE="$LOCK_STORE" bash "$CMD" lock locky --action release --run-id run-1 --json)"; rc=$?
ok "lock release removes owned lock" '[ "$rc" = 0 ] && jq -e ".ok == true and .lockState == \"released\"" <<<"$out" >/dev/null && [ ! -e "$TMP/lock-store/locks/locky.lock" ]'

mkdir -p "$TMP/lock-store/locks"
cat > "$TMP/lock-store/locks/locky.lock" <<'JSON'
{"taskId":"locky","runId":"old-run","pid":999999,"host":"test","bootId":"old-boot","acquiredAt":"2026-01-01T00:00:00Z","scheduledAt":"2026-01-01T00:00:00Z"}
JSON
out="$(CCC_AGENT_CRON_STORE="$LOCK_STORE" bash "$CMD" due --json --at 2026-01-01T00:02:00Z)"; rc=$?
ok "due reports stale lock using lockTimeoutSec" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"locky\" and .lockState == \"stale\" and .status == \"stale-lock\")" <<<"$out" >/dev/null'

out="$(CCC_AGENT_CRON_STORE="$LOCK_STORE" bash "$CMD" lock locky --action acquire --run-id run-3 --at 2026-01-01T00:02:00Z --json)"; rc=$?
ok "lock acquire reclaims stale lock" '[ "$rc" = 0 ] && jq -e ".ok == true and .lockState == \"acquired\" and .reclaimedStale == true and .runId == \"run-3\"" <<<"$out" >/dev/null && jq -e ".runId == \"run-3\"" "$TMP/lock-store/locks/locky.lock" >/dev/null'

SCHED_STORE="$TMP/scheduler-store/tasks.json"
mkdir -p "$(dirname "$SCHED_STORE")"
cat > "$SCHED_STORE" <<'JSON'
{"version":1,"tasks":[{"id":"sched-due","schedule":"* * * * *","prompt":"Run me","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60},{"id":"sched-retry","schedule":"0 0 * * *","prompt":"Retry me","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","retryPolicy":{"maxAttempts":3,"backoffSec":60},"retryState":{"scheduledAt":"2026-01-01T00:00:00Z","attempt":1,"retryEligibleAt":"2026-01-01T00:02:00Z","lastStatus":"failed","lastRunId":"r1"}},{"id":"sched-disabled","schedule":"* * * * *","prompt":"No","enabled":false,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z"},{"id":"sched-locked","schedule":"* * * * *","prompt":"Locked","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":600}]}
JSON
mkdir -p "$TMP/scheduler-store/locks"
cat > "$TMP/scheduler-store/locks/sched-locked.lock" <<'JSON'
{"taskId":"sched-locked","runId":"held","pid":999999,"host":"test","bootId":"","acquiredAt":"2026-01-01T00:04:00Z","scheduledAt":"2026-01-01T00:04:00Z"}
JSON
before="$(find "$TMP/scheduler-store" -type f -printf '%P %s %T@\n' | sort)"
out="$(CCC_AGENT_CRON_STORE="$SCHED_STORE" bash "$CMD" scheduler --dry-run --json --at 2026-01-01T00:05:00Z)"; rc=$?
after="$(find "$TMP/scheduler-store" -type f -printf '%P %s %T@\n' | sort)"
ok "scheduler --dry-run emits read-only plan" '[ "$rc" = 0 ] && jq -e ".ok == true and .mode == \"scheduler-dry-run-read-only\" and .mutations.lockAcquire == false and .mutations.taskStoreWrite == false and .mutations.headlessExecute == false" <<<"$out" >/dev/null'
ok "scheduler --dry-run plans due and retry-due actions" 'jq -e ".actions[] | select(.taskId == \"sched-due\" and .action == \"would-run\" and .status == \"due\")" <<<"$out" >/dev/null && jq -e ".actions[] | select(.taskId == \"sched-retry\" and .action == \"would-run\" and .status == \"retry-due\" and .retryAttempt == 2)" <<<"$out" >/dev/null'
ok "scheduler --dry-run skips disabled and locked tasks" 'jq -e ".actions[] | select(.taskId == \"sched-disabled\" and .action == \"skip\" and .reason == \"disabled\")" <<<"$out" >/dev/null && jq -e ".actions[] | select(.taskId == \"sched-locked\" and .action == \"skip\" and .reason == \"locked\")" <<<"$out" >/dev/null'
ok "scheduler --dry-run made no filesystem changes" '[ "$before" = "$after" ]'
out="$(CCC_AGENT_CRON_STORE="$SCHED_STORE" bash "$CMD" scheduler --json --at 2026-01-01T00:05:00Z 2>&1)"; rc=$?
ok "scheduler without mode is blocked" '[ "$rc" = 2 ] && grep -q "requires --dry-run or --execute" <<<"$out"'

INSTALLER="$ROOT/scripts/install-agent-cron-systemd.sh"
FAKE_SYSTEMCTL="$TMP/fake-systemctl.sh"
cat > "$FAKE_SYSTEMCTL" <<'SH'
#!/usr/bin/env bash
printf '%s
' "$*" >> "$FAKE_SYSTEMCTL_LOG"
SH
chmod +x "$FAKE_SYSTEMCTL"
export FAKE_SYSTEMCTL_LOG="$TMP/systemctl.log"
SYSTEMD_DIR="$TMP/systemd"
before="$(find "$TMP" -type f -printf '%P %s %T@
' | sort)"
out="$(CCC_SYSTEMD_DIR="$SYSTEMD_DIR" CCC_SYSTEMCTL="$FAKE_SYSTEMCTL" bash "$INSTALLER" --dry-run --service-name ccc-agent-cron-test 2>&1)"; rc=$?
after="$(find "$TMP" -type f -printf '%P %s %T@
' | sort)"
ok "systemd installer dry-run writes nothing" '[ "$rc" = 0 ] && grep -q "dry-run: would write" <<<"$out" && [ "$before" = "$after" ]'
out="$(CCC_SYSTEMD_DIR="$SYSTEMD_DIR" CCC_SYSTEMCTL="$FAKE_SYSTEMCTL" bash "$INSTALLER" --apply --service-name ccc-agent-cron-test --store "$SCHED_STORE" --headless "$TMP/headless.sh" --spool "$TMP/spool" 2>&1)"; rc=$?
ok "systemd installer apply writes service and timer" '[ "$rc" = 0 ] && [ -f "$SYSTEMD_DIR/ccc-agent-cron-test.service" ] && [ -f "$SYSTEMD_DIR/ccc-agent-cron-test.timer" ] && grep -q "scheduler --execute --json" "$SYSTEMD_DIR/ccc-agent-cron-test.service" && grep -q "Persistent=true" "$SYSTEMD_DIR/ccc-agent-cron-test.timer"'
ok "systemd installer apply reloads/enables/restarts timer" 'grep -q "daemon-reload" "$FAKE_SYSTEMCTL_LOG" && grep -q "enable --now ccc-agent-cron-test.timer" "$FAKE_SYSTEMCTL_LOG" && grep -q "restart ccc-agent-cron-test.timer" "$FAKE_SYSTEMCTL_LOG"'

BAD_SCHED="$TMP/bad-schedule.json"
cat > "$BAD_SCHED" <<'JSON'
{"version":1,"tasks":[{"id":"bad-sched","schedule":"0 0 0 0 0 0","prompt":"a","enabled":true,"notify":"none"}]}
JSON
out="$(CCC_AGENT_CRON_STORE="$BAD_SCHED" bash "$CMD" due --json --at 2026-01-01T00:00:00Z 2>&1)"; rc=$?
ok "due fails closed on unsupported schedule" '[ "$rc" = 1 ] && grep -q "unsupported\|5-field" <<<"$out"'

RUN_STORE="$TMP/run-store/tasks.json"
mkdir -p "$(dirname "$RUN_STORE")"
cat > "$RUN_STORE" <<'JSON'
{"version":1,"tasks":[{"id":"runny","schedule":"* * * * *","prompt":"Summarize safely","enabled":true,"notify":"telegram-owner","allowedTools":["Read","Grep"],"permissionMode":"dontAsk","attachMemory":["MEMORY.md"],"attachSkills":["wiki-record"],"redactProfile":"owner","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60}]}
JSON
# shellcheck disable=SC2034  # before is read via eval inside ok()
before="$(find "$TMP" -type f -printf '%P %s %T@\n' | sort)"
out="$(CCC_AGENT_CRON_STORE="$RUN_STORE" CCC_HEADLESS_CMD="$TMP/fake-headless.sh" bash "$CMD" run runny --dry-run --json --at 2026-01-01T00:01:00Z)"; rc=$?
# shellcheck disable=SC2034  # after is read via eval inside ok()
after="$(find "$TMP" -type f -printf '%P %s %T@\n' | sort)"
ok "run --dry-run emits deterministic execution plan JSON" '[ "$rc" = 0 ] && jq -e ".ok == true and .mode == \"run-dry-run-read-only\" and .taskId == \"runny\" and .due == true and .scheduledAt == \"2026-01-01T00:01:00Z\"" <<<"$out" >/dev/null'
ok "run --dry-run includes headless and task policy" '[ "$rc" = 0 ] && jq -e ".headless.command == \"$TMP/fake-headless.sh\" and .headless.permissionMode == \"dontAsk\" and (.headless.allowedTools == [\"Read\",\"Grep\"]) and (.headless.attachMemory == [\"MEMORY.md\"]) and (.headless.attachSkills == [\"wiki-record\"])" <<<"$out" >/dev/null'
ok "run --dry-run previews owner notification without sending" '[ "$rc" = 0 ] && jq -e ".notification.policy == \"telegram-owner\" and .notification.delivery == \"preview-only\" and .notification.redactProfile == \"owner\"" <<<"$out" >/dev/null'
ok "run --dry-run declares no mutations" '[ "$rc" = 0 ] && jq -e ".mutations.lockAcquire == false and .mutations.taskStoreWrite == false and .mutations.historyAppend == false and .mutations.pushSpoolWrite == false and .mutations.schedulerInstall == false" <<<"$out" >/dev/null'
ok "run --dry-run made no filesystem changes" '[ "$before" = "$after" ]'


EXEC_STORE="$TMP/exec-store/tasks.json"
mkdir -p "$(dirname "$EXEC_STORE")"
cat > "$EXEC_STORE" <<'JSON'
{"version":1,"tasks":[{"id":"exec-success","schedule":"* * * * *","prompt":"Run safely","enabled":true,"notify":"none","allowedTools":["Read","Grep"],"permissionMode":"dontAsk","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60},{"id":"exec-fail","schedule":"* * * * *","prompt":"Fail safely","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60},{"id":"exec-disabled","schedule":"* * * * *","prompt":"Disabled","enabled":false,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60},{"id":"exec-not-due","schedule":"0 0 * * *","prompt":"Not due","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60},{"id":"exec-notify","schedule":"* * * * *","prompt":"Notify safely","enabled":true,"notify":"telegram-owner","redactProfile":"owner","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60},{"id":"exec-notify-fail","schedule":"* * * * *","prompt":"Notify Fail secret","enabled":true,"notify":"telegram-owner","redactProfile":"owner","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60},{"id":"exec-history","schedule":"* * * * *","prompt":"History safely","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60,"maxRunHistory":3},{"id":"exec-history-prune","schedule":"* * * * *","prompt":"History prune","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60,"maxRunHistory":2,"runHistory":[{"runId":"old-1","scheduledAt":"2026-01-01T00:00:00Z","startedAt":"2026-01-01T00:00:00Z","finishedAt":"2026-01-01T00:00:00Z","status":"success","exitCode":0,"attempt":1,"notifyState":"none"},{"runId":"old-2","scheduledAt":"2026-01-01T00:01:00Z","startedAt":"2026-01-01T00:01:00Z","finishedAt":"2026-01-01T00:01:00Z","status":"success","exitCode":0,"attempt":1,"notifyState":"none"}]},{"id":"exec-retry","schedule":"* * * * *","prompt":"Fail retry","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60,"retryPolicy":{"maxAttempts":3,"backoffSec":60,"backoffMultiplier":2,"maxBackoffSec":300}},{"id":"exec-retry-success","schedule":"0 0 * * *","prompt":"Run retry success","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60,"retryPolicy":{"maxAttempts":3,"backoffSec":60},"retryState":{"scheduledAt":"2026-01-01T00:00:00Z","attempt":1,"retryEligibleAt":"2026-01-01T00:02:00Z","lastStatus":"failed","lastRunId":"r1"}},{"id":"exec-once","schedule":"* * * * *","prompt":"Once safely","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","maxRuns":1},{"id":"exec-once-fail","schedule":"* * * * *","prompt":"Once Fail","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","maxRuns":1,"retryPolicy":{"maxAttempts":3,"backoffSec":60}}]}
JSON
FAKE_HEADLESS="$TMP/fake-headless-exec.sh"
cat > "$FAKE_HEADLESS" <<'SH'
#!/usr/bin/env bash
set -u
printf 'prompt=%s
allowed=%s
perm=%s
model=%s
' "$1" "${CCC_ALLOWED_TOOLS:-}" "${CCC_PERMISSION_MODE:-}" "${CCC_MODEL:-}" >> "$FAKE_HEADLESS_LOG"
case "$1" in
  *Fail*) echo "fake failure" >&2; exit 7 ;;
  *) echo "fake result for $1 token=abcdefghijklmnopqrstuvwxyz1234567890" ;;
esac
SH
chmod +x "$FAKE_HEADLESS"
export FAKE_HEADLESS_LOG="$TMP/fake-headless.log"

SCHED_EXEC_STORE="$TMP/scheduler-exec-store/tasks.json"
mkdir -p "$(dirname "$SCHED_EXEC_STORE")"
cat > "$SCHED_EXEC_STORE" <<'JSON'
{"version":1,"tasks":[{"id":"sched-exec-success","schedule":"* * * * *","prompt":"Scheduler success","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60},{"id":"sched-exec-fail","schedule":"* * * * *","prompt":"Scheduler Fail","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60}]}
JSON
out="$(CCC_AGENT_CRON_STORE="$SCHED_EXEC_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" scheduler --execute --json --at 2026-01-01T00:01:00Z --max-runs 2)"; rc=$?
ok "scheduler --execute --json prints the tick as one line" '[ "$(printf "%s\n" "$out" | wc -l)" = 1 ]'
ok "scheduler --execute runs due tasks through run path" '[ "$rc" = 0 ] && jq -e ".mode == \"scheduler-execute-one-shot\" and .executedActions == 2 and .mutations.lockAcquire == true and .mutations.taskStoreWrite == true and .mutations.headlessExecute == true and .mutations.historyAppend == true" <<<"$out" >/dev/null'
ok "scheduler --execute records success and failure without keeping locks" 'jq -e ".tasks[] | select(.id == \"sched-exec-success\" and .lastStatus == \"success\" and (.runHistory|length)==1)" "$SCHED_EXEC_STORE" >/dev/null && jq -e ".tasks[] | select(.id == \"sched-exec-fail\" and .lastStatus == \"failed\" and (.runHistory|length)==1)" "$SCHED_EXEC_STORE" >/dev/null && [ ! -e "$TMP/scheduler-exec-store/locks/sched-exec-success.lock" ] && [ ! -e "$TMP/scheduler-exec-store/locks/sched-exec-fail.lock" ]'

ONESHOT_STORE="$TMP/oneshot-store/tasks.json"
mkdir -p "$(dirname "$ONESHOT_STORE")"
cat > "$ONESHOT_STORE" <<'JSON'
{"version":1,"tasks":[
  {"id":"oneshot-run","schedule":"at 2026-01-01T00:01:00Z","prompt":"Run once","enabled":true,"notify":"none"},
  {"id":"oneshot-keep","schedule":"at 2026-01-01T00:01:00Z","prompt":"Run once kept","enabled":true,"notify":"none","keepAfterRun":true}
]}
JSON
out="$(CCC_AGENT_CRON_STORE="$ONESHOT_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" run oneshot-run --json --at 2026-01-01T00:01:00Z)"; rc=$?
ok "one-shot run succeeds and auto-disables" '[ "$rc" = 0 ] && jq -e ".ok == true and .oneShotDisabled == true" <<<"$out" >/dev/null && jq -e ".tasks[] | select(.id == \"oneshot-run\" and .enabled == false and .lastStatus == \"success\")" "$ONESHOT_STORE" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$ONESHOT_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" run oneshot-keep --json --at 2026-01-01T00:01:00Z)"; rc=$?
ok "keepAfterRun one-shot stays enabled" '[ "$rc" = 0 ] && jq -e ".oneShotDisabled == false" <<<"$out" >/dev/null && jq -e ".tasks[] | select(.id == \"oneshot-keep\" and .enabled == true)" "$ONESHOT_STORE" >/dev/null'

CRUD_STORE="$TMP/crud-store/tasks.json"
out="$(CCC_AGENT_CRON_STORE="$CRUD_STORE" bash "$CMD" add daily-report --schedule "0 9 * * *" --prompt "Daily report" --timezone Asia/Seoul --notify telegram-owner-on-failure --allowed-tools Read,Grep --not-before 2026-08-01T00:00:00Z --max-runs 1 --json)"; rc=$?
ok "add creates a bounded task in a fresh store" '[ "$rc" = 0 ] && jq -e ".ok == true and .mutations.taskStoreWrite == true" <<<"$out" >/dev/null && jq -e ".tasks[] | select(.id == \"daily-report\" and .timezone == \"Asia/Seoul\" and .notify == \"telegram-owner-on-failure\" and .notBefore == \"2026-08-01T00:00:00Z\" and .maxRuns == 1 and .enabled == true)" "$CRUD_STORE" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$CRUD_STORE" bash "$CMD" add daily-report --schedule "@daily" --prompt "dup" --json 2>&1)"; rc=$?
ok "add rejects duplicate id" '[ "$rc" = 1 ] && grep -q "already exists" <<<"$out"'
out="$(CCC_AGENT_CRON_STORE="$CRUD_STORE" bash "$CMD" add bad-sched --schedule "not a schedule" --prompt "x" --json 2>&1)"; rc=$?
ok "add rejects invalid schedule without writing" '[ "$rc" = 2 ] && ! jq -e ".tasks[] | select(.id == \"bad-sched\")" "$CRUD_STORE" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$CRUD_STORE" bash "$CMD" add bad-bound --schedule "@daily" --prompt "x" --not-before never --json 2>&1)"; rc=$?
ok "add rejects invalid not-before without writing" '[ "$rc" = 2 ] && ! jq -e ".tasks[] | select(.id == \"bad-bound\")" "$CRUD_STORE" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$CRUD_STORE" bash "$CMD" add watchdog --schedule "every 30m" --prompt "disk watchdog" --argv sh --argv -c --argv "df -h" --timeout-sec 30 --json)"; rc=$?
ok "add creates a command-payload task" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"watchdog\") | .payload.kind == \"command\" and .payload.argv == [\"sh\",\"-c\",\"df -h\"] and .payload.timeoutSec == 30" "$CRUD_STORE" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$CRUD_STORE" bash "$CMD" disable watchdog --json)"; rc=$?
ok "disable toggles enabled off" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"watchdog\" and .enabled == false)" "$CRUD_STORE" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$CRUD_STORE" bash "$CMD" enable watchdog --json)"; rc=$?
ok "enable toggles enabled on" '[ "$rc" = 0 ] && jq -e ".changed == true" <<<"$out" >/dev/null && jq -e ".tasks[] | select(.id == \"watchdog\" and .enabled == true)" "$CRUD_STORE" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$CRUD_STORE" bash "$CMD" edit watchdog --schedule "every 30m" --json)"; rc=$?
ok "edit updates schedule in place" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"watchdog\" and .schedule == \"every 30m\") | .payload.argv == [\"sh\",\"-c\",\"df -h\"]" "$CRUD_STORE" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$CRUD_STORE" bash "$CMD" edit watchdog --timeout-sec 45 --json)"; rc=$?
ok "edit merges payload fields preserving argv" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"watchdog\") | .payload.timeoutSec == 45 and .payload.kind == \"command\"" "$CRUD_STORE" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$CRUD_STORE" bash "$CMD" edit watchdog --schedule "not a schedule" --json 2>&1)"; rc=$?
ok "edit rejects invalid schedule without write" '[ "$rc" = 2 ] && jq -e ".tasks[] | select(.id == \"watchdog\" and .schedule == \"every 30m\")" "$CRUD_STORE" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$CRUD_STORE" bash "$CMD" edit watchdog --json 2>&1)"; rc=$?
ok "edit with no flags is rejected" '[ "$rc" = 2 ] && grep -q "at least one field" <<<"$out"'
out="$(CCC_AGENT_CRON_STORE="$CRUD_STORE" bash "$CMD" edit missing-task --name x --json 2>&1)"; rc=$?
ok "edit unknown id fails" '[ "$rc" = 1 ] && grep -q "not found" <<<"$out"'

out="$(CCC_AGENT_CRON_STORE="$CRUD_STORE" bash "$CMD" remove watchdog --json)"; rc=$?
ok "remove deletes the task" '[ "$rc" = 0 ] && ! jq -e ".tasks[] | select(.id == \"watchdog\")" "$CRUD_STORE" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$CRUD_STORE" bash "$CMD" remove missing-task --json 2>&1)"; rc=$?
ok "remove unknown id fails" '[ "$rc" = 1 ] && grep -q "not found" <<<"$out"'

NOTIFY_FAIL_STORE="$TMP/notify-fail-store/tasks.json"
mkdir -p "$(dirname "$NOTIFY_FAIL_STORE")"
cat > "$NOTIFY_FAIL_STORE" <<'JSON'
{"version":1,"tasks":[
  {"id":"nf-ok","schedule":"* * * * *","prompt":"Quiet when fine","enabled":true,"notify":"telegram-owner-on-failure","lastRunAt":"2026-01-01T00:00:00Z"},
  {"id":"nf-bad","schedule":"* * * * *","prompt":"Loud when Fail","enabled":true,"notify":"telegram-owner-on-failure","lastRunAt":"2026-01-01T00:00:00Z"}
]}
JSON
NF_SPOOL="$TMP/nf-spool"
out="$(CCC_AGENT_CRON_STORE="$NOTIFY_FAIL_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" CCC_PUSH_SPOOL="$NF_SPOOL" bash "$CMD" run nf-ok --json --at 2026-01-01T00:01:00Z)"; rc=$?
ok "on-failure notify skips successful runs" '[ "$rc" = 0 ] && jq -e ".notification.delivery == \"skipped-success\"" <<<"$out" >/dev/null && [ -z "$(ls -A "$NF_SPOOL" 2>/dev/null)" ]'
out="$(CCC_AGENT_CRON_STORE="$NOTIFY_FAIL_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" CCC_PUSH_SPOOL="$NF_SPOOL" bash "$CMD" run nf-bad --json --at 2026-01-01T00:01:00Z 2>&1)"; rc=$?
ok "on-failure notify spools failed runs" '[ "$rc" = 1 ] && jq -e ".notification.delivery == \"spooled\"" <<<"$out" >/dev/null && [ -n "$(ls -A "$NF_SPOOL" 2>/dev/null)" ]'

# --- #2426: channel-neutral owner notify names; legacy telegram-owner* stay as aliases ---
ALIAS_STORE="$TMP/alias-store/tasks.json"
mkdir -p "$(dirname "$ALIAS_STORE")"
cat > "$ALIAS_STORE" <<'JSON'
{"version":1,"tasks":[
  {"id":"al-owner","schedule":"* * * * *","prompt":"Owner every run","enabled":true,"notify":"owner","lastRunAt":"2026-01-01T00:00:00Z"},
  {"id":"al-ok","schedule":"* * * * *","prompt":"Quiet when fine","enabled":true,"notify":"owner-on-failure","lastRunAt":"2026-01-01T00:00:00Z"},
  {"id":"al-bad","schedule":"* * * * *","prompt":"Loud when Fail","enabled":true,"notify":"owner-on-failure","lastRunAt":"2026-01-01T00:00:00Z"},
  {"id":"al-legacy","schedule":"* * * * *","prompt":"Legacy spelling","enabled":true,"notify":"telegram-owner","lastRunAt":"2026-01-01T00:00:00Z"},
  {"id":"al-legacy-fail","schedule":"* * * * *","prompt":"Legacy Fail spelling","enabled":true,"notify":"telegram-owner-on-failure","lastRunAt":"2026-01-01T00:00:00Z"}
]}
JSON
out="$(CCC_AGENT_CRON_STORE="$ALIAS_STORE" bash "$CMD" validate 2>&1)"; rc=$?
ok "#2426 validate accepts owner/owner-on-failure next to legacy telegram-owner*" '[ "$rc" = 0 ]'
out="$(CCC_AGENT_CRON_STORE="$ALIAS_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" run al-owner --dry-run --json --at 2026-01-01T00:01:00Z)"; rc=$?
ok "#2426 dry-run previews notify=owner (canonical) as preview-only" '[ "$rc" = 0 ] && jq -e ".notification.policy == \"owner\" and .notification.canonicalPolicy == \"owner\" and .notification.delivery == \"preview-only\"" <<<"$out" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$ALIAS_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" run al-legacy --dry-run --json --at 2026-01-01T00:01:00Z)"; rc=$?
ok "#2426 dry-run keeps the stored legacy policy and reports canonicalPolicy=owner" '[ "$rc" = 0 ] && jq -e ".notification.policy == \"telegram-owner\" and .notification.canonicalPolicy == \"owner\" and .notification.delivery == \"preview-only\"" <<<"$out" >/dev/null'
AL_SPOOL="$TMP/alias-spool"
out="$(CCC_AGENT_CRON_STORE="$ALIAS_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" CCC_PUSH_SPOOL="$AL_SPOOL" bash "$CMD" run al-owner --json --at 2026-01-01T00:01:00Z)"; rc=$?
ok "#2426 notify=owner spools successful runs with recipient=owner" '[ "$rc" = 0 ] && jq -e ".notification.delivery == \"spooled\" and .notification.canonicalPolicy == \"owner\"" <<<"$out" >/dev/null && [ "$(find "$AL_SPOOL" -maxdepth 1 -type f -name "*.json" | wc -l)" = 1 ] && jq -e ".recipient == \"owner\" and .event == \"AgentCronRun\"" "$(find "$AL_SPOOL" -maxdepth 1 -type f -name "*.json" | head -1)" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$ALIAS_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" CCC_PUSH_SPOOL="$AL_SPOOL" bash "$CMD" run al-ok --json --at 2026-01-01T00:01:00Z)"; rc=$?
ok "#2426 owner-on-failure skips successful runs" '[ "$rc" = 0 ] && jq -e ".notification.delivery == \"skipped-success\" and .notification.canonicalPolicy == \"owner-on-failure\"" <<<"$out" >/dev/null && [ "$(find "$AL_SPOOL" -maxdepth 1 -type f -name "*.json" | wc -l)" = 1 ]'
out="$(CCC_AGENT_CRON_STORE="$ALIAS_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" CCC_PUSH_SPOOL="$AL_SPOOL" bash "$CMD" run al-bad --json --at 2026-01-01T00:01:00Z 2>&1)"; rc=$?
ok "#2426 owner-on-failure spools failed runs" '[ "$rc" = 1 ] && jq -e ".notification.delivery == \"spooled\"" <<<"$out" >/dev/null && [ "$(find "$AL_SPOOL" -maxdepth 1 -type f -name "*.json" | wc -l)" = 2 ]'
out="$(CCC_AGENT_CRON_STORE="$ALIAS_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" CCC_PUSH_SPOOL="$AL_SPOOL" bash "$CMD" run al-legacy-fail --json --at 2026-01-01T00:01:00Z 2>&1)"; rc=$?
ok "#2426 legacy telegram-owner-on-failure still spools failed runs unchanged" '[ "$rc" = 1 ] && jq -e ".notification.policy == \"telegram-owner-on-failure\" and .notification.canonicalPolicy == \"owner-on-failure\" and .notification.delivery == \"spooled\"" <<<"$out" >/dev/null && [ "$(find "$AL_SPOOL" -maxdepth 1 -type f -name "*.json" | wc -l)" = 3 ]'
ok "#2426 stored legacy values are not rewritten by run" 'jq -e "[.tasks[] | select(.id | startswith(\"al-legacy\")) | .notify] == [\"telegram-owner\", \"telegram-owner-on-failure\"]" "$ALIAS_STORE" >/dev/null'
ALIAS_CRUD="$TMP/alias-crud/tasks.json"
out="$(CCC_AGENT_CRON_STORE="$ALIAS_CRUD" bash "$CMD" add alias-add --schedule "0 9 * * *" --prompt "Daily" --notify owner-on-failure --json)"; rc=$?
ok "#2426 add accepts --notify owner-on-failure and stores the canonical spelling" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"alias-add\" and .notify == \"owner-on-failure\")" "$ALIAS_CRUD" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$ALIAS_CRUD" bash "$CMD" add alias-bad --schedule "0 9 * * *" --prompt "Daily" --notify matrix-owner --json 2>&1)"; rc=$?
ok "#2426 unknown channel-prefixed notify name still fails closed" '[ "$rc" = 1 ] && ! jq -e ".tasks[] | select(.id == \"alias-bad\")" "$ALIAS_CRUD" >/dev/null 2>&1'

PAYLOAD_STORE="$TMP/payload-store/tasks.json"
mkdir -p "$(dirname "$PAYLOAD_STORE")"
cat > "$PAYLOAD_STORE" <<'JSON'
{"version":1,"tasks":[
  {"id":"cmd-ok","schedule":"* * * * *","prompt":"echo watchdog","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","payload":{"kind":"command","argv":["sh","-c","echo cmd-stdout-ok"]}},
  {"id":"cmd-fail","schedule":"* * * * *","prompt":"failing command","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","payload":{"kind":"command","argv":["sh","-c","echo boom >&2; exit 3"]}},
  {"id":"cmd-slow","schedule":"* * * * *","prompt":"slow command","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","payload":{"kind":"command","argv":["sleep","5"],"timeoutSec":1}},
  {"id":"model-task","schedule":"* * * * *","prompt":"Model override run","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","payload":{"kind":"prompt","model":"claude-test-model"}}
]}
JSON
out="$(CCC_AGENT_CRON_STORE="$PAYLOAD_STORE" bash "$CMD" run cmd-ok --json --at 2026-01-01T00:01:00Z)"; rc=$?
ok "command payload runs argv without headless" '[ "$rc" = 0 ] && jq -e ".ok == true and .status == \"success\" and .headless.payloadKind == \"command\" and (.headless.stdout | contains(\"cmd-stdout-ok\"))" <<<"$out" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$PAYLOAD_STORE" bash "$CMD" run cmd-fail --json --at 2026-01-01T00:01:00Z 2>&1)"; rc=$?
ok "command payload propagates failure exit code" '[ "$rc" = 1 ] && jq -e ".ok == false and .status == \"failed\" and .headless.exitCode == 3 and (.headless.stderr | contains(\"boom\"))" <<<"$out" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$PAYLOAD_STORE" bash "$CMD" run cmd-slow --json --at 2026-01-01T00:01:00Z 2>&1)"; rc=$?
ok "command payload times out with distinct status" '[ "$rc" = 1 ] && jq -e ".status == \"timeout\" and .headless.exitCode == 124 and .headless.timedOut == true" <<<"$out" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$PAYLOAD_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" run model-task --json --at 2026-01-01T00:01:00Z)"; rc=$?
ok "prompt payload model override reaches headless env" '[ "$rc" = 0 ] && grep -q "model=claude-test-model" "$FAKE_HEADLESS_LOG"'

# --- #911: successExitCodes (watch-type exit 1 = findings, not failure) + lastExitCode ---
SUCCESS_EXIT_STORE="$TMP/success-exit-store/tasks.json"
mkdir -p "$(dirname "$SUCCESS_EXIT_STORE")"
cat > "$SUCCESS_EXIT_STORE" <<'JSON'
{"version":1,"tasks":[
{"id":"watch-findings","schedule":"* * * * *","prompt":"fleet watch","enabled":true,"notify":"none","payload":{"kind":"command","argv":["sh","-c","echo DOWN=1; exit 1"]},"successExitCodes":[0,1]},
{"id":"real-fail","schedule":"* * * * *","prompt":"real failure","enabled":true,"notify":"none","payload":{"kind":"command","argv":["sh","-c","echo boom; exit 2"]}}
]}
JSON
out="$(CCC_AGENT_CRON_STORE="$SUCCESS_EXIT_STORE" bash "$CMD" run watch-findings --json --at 2026-01-01T00:01:00Z)"; rc=$?
ok "watch task exit 1 with successExitCodes[0,1] is success-with-findings" '[ "$rc" = 0 ] && jq -e ".ok == true and .status == \"success\" and .headless.exitCode == 1" <<<"$out" >/dev/null'
ok "watch success records lastStatus success and no retryState" 'jq -e ".tasks[] | select(.id == \"watch-findings\" and .lastStatus == \"success\" and ((has(\"retryState\") | not) or .retryState == null))" "$SUCCESS_EXIT_STORE" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$SUCCESS_EXIT_STORE" bash "$CMD" run real-fail --json --at 2026-01-01T00:01:00Z 2>&1)"; rc=$?
ok "real fail exit 2 with default codes is failed and records no retryState" '[ "$rc" = 1 ] && jq -e ".ok == false and .status == \"failed\" and .headless.exitCode == 2" <<<"$out" >/dev/null && jq -e ".tasks[] | select(.id == \"real-fail\" and .lastStatus == \"failed\" and ((has(\"retryState\") | not) or .retryState == null))" "$SUCCESS_EXIT_STORE" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$SUCCESS_EXIT_STORE" bash "$CMD" status --json --at 2026-01-01T00:02:00Z)"; rc=$?
ok "status exposes lastExitCode derived from runHistory" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"watch-findings\" and .lastExitCode == 1)" <<<"$out" >/dev/null && jq -e ".tasks[] | select(.id == \"real-fail\" and .lastExitCode == 2)" <<<"$out" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$PAYLOAD_STORE" bash "$CMD" run cmd-ok --dry-run --json --at 2026-01-01T00:02:00Z)"; rc=$?
ok "dry-run previews command payload metadata" '[ "$rc" = 0 ] && jq -e ".headless.payloadKind == \"command\" and .headless.argvLen == 3" <<<"$out" >/dev/null'

BAD_PAYLOAD="$TMP/bad-payload.json"
cat > "$BAD_PAYLOAD" <<'JSON'
{"version":1,"tasks":[{"id":"bad-payload","schedule":"* * * * *","prompt":"a","enabled":true,"notify":"none","payload":{"kind":"command"}}]}
JSON
out="$(CCC_AGENT_CRON_STORE="$BAD_PAYLOAD" bash "$CMD" validate 2>&1)"; rc=$?
ok "command payload without argv fails validation" '[ "$rc" = 1 ] && grep -q "argv is required" <<<"$out"'

out="$(CCC_AGENT_CRON_STORE="$EXEC_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" run exec-success --json --at 2026-01-01T00:01:00Z)"; rc=$?
ok "run executes due task with fake headless" '[ "$rc" = 0 ] && jq -e ".ok == true and .status == \"success\" and .mutations.lockAcquire == true and .mutations.taskStoreWrite == true and .mutations.headlessExecute == true" <<<"$out" >/dev/null'
ok "run passes prompt and policy to headless" 'grep -q "prompt=Run safely" "$FAKE_HEADLESS_LOG" && grep -q "allowed=Read,Grep" "$FAKE_HEADLESS_LOG" && grep -q "perm=dontAsk" "$FAKE_HEADLESS_LOG"'
ok "run records last successful state and releases lock" 'jq -e ".tasks[] | select(.id == \"exec-success\" and .lastRunAt == \"2026-01-01T00:01:00Z\" and .lastStatus == \"success\" and (.lastRunId|type == \"string\"))" "$EXEC_STORE" >/dev/null && [ ! -e "$TMP/exec-store/locks/exec-success.lock" ]'

out="$(CCC_AGENT_CRON_STORE="$EXEC_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" run exec-fail --json --at 2026-01-01T00:01:00Z 2>&1)"; rc=$?
ok "run propagates headless failure" '[ "$rc" = 1 ] && jq -e ".ok == false and .status == \"failed\" and .headless.exitCode == 7" <<<"$out" >/dev/null'
ok "run failure records state and releases lock" 'jq -e ".tasks[] | select(.id == \"exec-fail\" and .lastRunAt == \"2026-01-01T00:01:00Z\" and .lastStatus == \"failed\")" "$EXEC_STORE" >/dev/null && [ ! -e "$TMP/exec-store/locks/exec-fail.lock" ]'

out="$(CCC_AGENT_CRON_STORE="$EXEC_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" run exec-once --json --at 2026-01-01T00:01:00Z)"; rc=$?
ok "maxRuns disables a successful one-time task" '[ "$rc" = 0 ] && jq -e ".runLimit.reached == true and .runLimit.runCount == 1 and .runLimit.remainingRuns == 0" <<<"$out" >/dev/null && jq -e ".tasks[] | select(.id == \"exec-once\" and .enabled == false and .runCount == 1)" "$EXEC_STORE" >/dev/null'
# ── dead-holder lock skip alarm (#2669) ──
DL_DIR="$TMP/deadlock-store"; DL_STORE="$DL_DIR/tasks.json"; DL_SPOOL="$TMP/deadlock-spool"
mkdir -p "$DL_DIR/locks" "$DL_SPOOL"
cat > "$DL_STORE" <<'JSON'
{"version":1,"tasks":[{"id":"dl-watch","schedule":"* * * * *","prompt":"Dead lock watch","enabled":true,"notify":"none","failureAlertAfter":0,"lastRunAt":"2026-01-01T00:00:00Z"},{"id":"dl-alive","schedule":"* * * * *","prompt":"Alive holder","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z"}]}
JSON
dl_boot="$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || true)"
sleep 300 & DL_ALIVE_PID=$!
python3 - "$DL_DIR/locks" "$dl_boot" "$DL_ALIVE_PID" <<'PY'
import json, sys, os
d, boot, alive = sys.argv[1], sys.argv[2], int(sys.argv[3])
def w(name, pid, run):
    open(os.path.join(d, name + '.lock'), 'w', encoding='utf-8').write(json.dumps({"taskId": name, "runId": run, "pid": pid, "host": "test", "bootId": boot, "acquiredAt": "2026-01-01T00:00:30Z", "scheduledAt": "2026-01-01T00:00:00Z"}) + chr(10))
w('dl-watch', 999999, 'dl-watch-dead-run')
w('dl-alive', alive, 'dl-alive-run')
PY
dl_tick() { CCC_AGENT_CRON_STORE="$DL_STORE" CCC_PUSH_SPOOL="$DL_SPOOL" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" scheduler --execute --json --at "$1"; }
dl_alarms() { local n=0 f; for f in "$DL_SPOOL"/*-alarm.json; do [ -e "$f" ] && n=$((n+1)); done; echo "$n"; }
dl_tick 2026-01-01T00:01:10Z >/dev/null; out="$(dl_tick 2026-01-01T00:01:40Z)"
ok "dead-lock: two ticks in one scheduled minute count once, no alarm yet" 'jq -e ".deadLockAlarm.state == \"counting\"" <<<"$out" >/dev/null && jq -e ".deadLocks[\"dl-watch\"].skippedRuns == 1" "$DL_DIR/failure-alarm.json" >/dev/null && [ "$(dl_alarms)" = 0 ]'
ok "dead-lock: a live holder is never counted" 'jq -e "(.deadLocks | has(\"dl-alive\")) | not" "$DL_DIR/failure-alarm.json" >/dev/null'
dl_tick 2026-01-01T00:02:10Z >/dev/null; out="$(dl_tick 2026-01-01T00:03:10Z)"
ok "dead-lock: third skipped due run spools one owner alarm (notify=none and failureAlertAfter=0 ignored)" 'jq -e ".deadLockAlarm.state == \"alerted\" and .deadLockAlarm.spooled == 1 and .mutations.pushSpoolWrite == true" <<<"$out" >/dev/null && [ "$(dl_alarms)" = 1 ] && grep -h "dead-lock alarm: task dl-watch skipped 3 consecutive" "$DL_SPOOL"/*-alarm.json >/dev/null && grep -h "\"tier\": \"action\"" "$DL_SPOOL"/*-alarm.json >/dev/null && grep -h -- "--action release --run-id dl-watch-dead-run" "$DL_SPOOL"/*-alarm.json >/dev/null'
dl_tick 2026-01-01T00:04:10Z >/dev/null; dl_tick 2026-01-01T00:05:10Z >/dev/null
ok "dead-lock: further skips do not re-alert" '[ "$(dl_alarms)" = 1 ] && jq -e ".deadLocks[\"dl-watch\"].skippedRuns == 5 and .deadLocks[\"dl-watch\"].alerted == true" "$DL_DIR/failure-alarm.json" >/dev/null'
ok "dead-lock: the task store gains no alarm fields" '! grep -q "deadLock\|skippedRuns" "$DL_STORE"'
rm -f "$DL_DIR/locks/dl-watch.lock"
out="$(dl_tick 2026-01-01T00:06:10Z)"
ok "dead-lock: release clears the counter with one info notice" '[ "$(dl_alarms)" = 2 ] && grep -l "dead-lock alarm cleared: task dl-watch" "$DL_SPOOL"/*-alarm.json | xargs grep -h "\"tier\": \"info\"" >/dev/null && jq -e "(.deadLocks // {}) | has(\"dl-watch\") | not" "$DL_DIR/failure-alarm.json" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$DL_STORE" CCC_PUSH_SPOOL="$DL_SPOOL" bash "$CMD" scheduler --dry-run --json --at 2026-01-01T00:07:10Z)"
ok "dead-lock: scheduler --dry-run exposes holderAlive and writes nothing" 'jq -e ".actions[] | select(.taskId == \"dl-alive\" and .holderAlive == true)" <<<"$out" >/dev/null && [ "$(dl_alarms)" = 2 ]'
kill "$DL_ALIVE_PID" 2>/dev/null || true; wait "$DL_ALIVE_PID" 2>/dev/null || true
DL_OFF_DIR="$TMP/deadlock-off"; mkdir -p "$DL_OFF_DIR/locks" "$TMP/deadlock-off-spool"
cp "$DL_STORE" "$DL_OFF_DIR/tasks.json"
python3 - "$DL_OFF_DIR/locks/dl-watch.lock" "$dl_boot" <<'PY'
import json, sys
open(sys.argv[1], 'w', encoding='utf-8').write(json.dumps({"taskId": "dl-watch", "runId": "dl-off-run", "pid": 999999, "host": "test", "bootId": sys.argv[2], "acquiredAt": "2026-01-01T00:00:30Z", "scheduledAt": "2026-01-01T00:00:00Z"}) + chr(10))
PY
for t in 01 02 03 04; do CCC_AGENT_CRON_DEAD_LOCK_ALERT_AFTER=0 CCC_AGENT_CRON_STORE="$DL_OFF_DIR/tasks.json" CCC_PUSH_SPOOL="$TMP/deadlock-off-spool" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" scheduler --execute --json --at "2026-01-01T00:${t}:10Z" >/dev/null; done
ok "dead-lock: CCC_AGENT_CRON_DEAD_LOCK_ALERT_AFTER=0 turns the alarm off node-wide" '[ -z "$(ls "$TMP/deadlock-off-spool")" ]'

out="$(CCC_AGENT_CRON_STORE="$EXEC_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" run exec-once --json --at 2026-01-01T00:02:00Z)"; rc=$?
ok "disabled one-time task cannot recur" '[ "$rc" = 0 ] && jq -e ".status == \"run-limit-reached\" and .mutations.headlessExecute == false" <<<"$out" >/dev/null'

out="$(CCC_AGENT_CRON_STORE="$EXEC_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" run exec-once-fail --json --at 2026-01-01T00:01:00Z 2>&1)"; rc=$?
ok "maxRuns also bounds failures and cancels retry" '[ "$rc" = 1 ] && jq -e ".status == \"failed\" and .runLimit.reached == true and .retry.cancelledByRunLimit == true" <<<"$out" >/dev/null && jq -e ".tasks[] | select(.id == \"exec-once-fail\" and .enabled == false and .runCount == 1 and (has(\"retryState\") | not))" "$EXEC_STORE" >/dev/null'

mkdir -p "$TMP/exec-store/locks"
boot_id="$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || true)"
python3 - "$TMP/exec-store/locks/exec-success.lock" "$boot_id" <<'PY'
import json, sys
p=sys.argv[1]
boot=sys.argv[2]
open(p,'w',encoding='utf-8').write(json.dumps({"taskId":"exec-success","runId":"other-run","pid":999999,"host":"test","bootId":boot,"acquiredAt":"2026-01-01T00:02:00Z","scheduledAt":"2026-01-01T00:02:00Z"})+chr(10))
PY
out="$(CCC_AGENT_CRON_STORE="$EXEC_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" run exec-success --json --at 2026-01-01T00:02:00Z 2>&1)"; rc=$?
ok "run refuses held lock with nonzero exit" '[ "$rc" = 1 ] && jq -e ".ok == false and .status == \"locked\"" <<<"$out" >/dev/null'
rm -f "$TMP/exec-store/locks/exec-success.lock"

out="$(CCC_AGENT_CRON_STORE="$EXEC_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" run exec-disabled --json --at 2026-01-01T00:02:00Z)"; rc=$?
ok "run skips disabled task without lock" '[ "$rc" = 0 ] && jq -e ".ok == true and .status == \"disabled\" and .mutations.lockAcquire == false" <<<"$out" >/dev/null && [ ! -e "$TMP/exec-store/locks/exec-disabled.lock" ]'

out="$(CCC_AGENT_CRON_STORE="$EXEC_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" run exec-not-due --json --at 2026-01-01T00:02:00Z)"; rc=$?
ok "run skips not-due task without lock" '[ "$rc" = 0 ] && jq -e ".ok == true and .status == \"not-due\" and .mutations.lockAcquire == false" <<<"$out" >/dev/null && [ ! -e "$TMP/exec-store/locks/exec-not-due.lock" ]'

python3 - "$ROOT" <<'PY'
import importlib.util
import json
from pathlib import Path
import re
import sys

root = Path(sys.argv[1])
sys.path.insert(0, str(root / "scripts"))
spec = importlib.util.spec_from_file_location("agent_cron_redaction_test", root / "scripts" / "agent_cron.py")
assert spec and spec.loader
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert module._canonical_redaction is not None
assert Path(module._canonical_redaction.__file__).resolve() == (
    root / "bridge" / "utils" / "redaction.py"
).resolve()

telegram = "123456789:" + "A" * 24
aws = "AKIA" + "B" * 16
github = "ghp_" + "C" * 24
github_pat = "github_pat_" + "D" * 24
openai = "sk-" + "E" * 24
private_key = (
    "-----BEGIN PRIVATE KEY-----\n" + "F" * 80 + "\n-----END PRIVATE KEY-----"
)
truncated_key = "-----BEGIN OPENSSH PRIVATE KEY-----\n" + "G" * 80
short_bearer = "Bearer " + "H" * 10
assignment = "passwd=" + "I" * 8
slack = "xoxb-" + "J" * 20
generic = "K" * 30
cases = (
    telegram,
    aws,
    github,
    github_pat,
    openai,
    private_key,
    truncated_key,
    short_bearer,
    assignment,
    slack,
    generic,
)
for raw in cases:
    redacted = module.redact_for_owner("prefix " + raw + " suffix")
    assert redacted is not None
    assert raw not in redacted
    assert module._canonical_redaction.REDACTION_MARKER in redacted
    assert module.redact_for_owner(redacted) == redacted

boundary = ("safe " * 170) + private_key + "tail"
bounded = module.redact_for_owner(boundary, 900)
assert bounded is not None and private_key not in bounded
assert module._canonical_redaction.REDACTION_MARKER in bounded
json.loads(json.dumps({"text": module.redact_for_owner("safe\0text")}))

# A known error code is readable, but it cannot exempt credential contexts,
# adjacent tokens, unknown diagnostics, or URLs from the hardening boundary.
code = "description_trigger_missing"
assert module.redact_for_owner(code) == code
for raw in ("password=" + code, "Bearer " + code, code + "A" * 24,
            "https://example.test/" + code, "unknown_diagnostic_" + "x" * 30):
    assert module._canonical_redaction.REDACTION_MARKER in module.redact_for_owner(raw)
report = "스킬 점검: 일부 실패\n- " + code + " 2건\n- 동기화 정상"
notice = module.build_owner_text("audit", "run", None, "success", {
    "exitCode": 0, "stdout": report, "stderr": "CLI banner\nfull input prompt"})
assert "execution status=success" in notice and report in notice
assert "stderr:" not in notice and "full input prompt" not in notice
for status, stdout in (("failed", report), ("success", "")):
    notice = module.build_owner_text("audit", "run", None, status, {
        "exitCode": 1 if status == "failed" else 0,
        "stdout": stdout, "stderr": "diagnostic detail"})
    assert "stderr:\ndiagnostic detail" in notice


# Filesystem paths must survive the long-run catch-all. Masking them cost the
# 2026-07-30 fleet-doctor sweep its only diagnostic field: the notification read
# `DRIFT gongmyoung doctor_exit=1 [REDACTED_CREDENTIAL]`, where the marker had
# eaten `runtime=/home/gongmyoung/ccc-node`.
kept = (
    "DRIFT gongmyoung doctor_exit=1 runtime=/home/gongmyoung/ccc-node",
    "DRIFT gongyung doctor_exit=1 runtime=/data/data/com.termux/files/home/ccc-node",
    "DRIFT yukson doctor_exit=1 runtime=/root/ccc-node",
    "drifted: /root/.claude/hooks/lifecycle-feed.sh",
    "OK seoseo (/opt/ccc-node)",
    # GitHub page links (2026-10-24: the external-PR watch alert lost its URL).
    "  - url: https://github.com/jinwon-int/a2a-nexus/pull/2428",
    "see https://github.com/jinwon-int/esp32-iphone-agent/issues/77#issuecomment-6291232321",
    "run https://github.com/jinwon-int/ccc-node/actions/runs/40057236011",
    # name=version pairs (#2620: a CVE recheck alert lost every package version).
    "node-a: libbrotli1=1.1.0-2ubuntu0.1 restart_needed=none",
    "libbrotli1=1.1.0-2build2",
    "libbrotli1=1.1.0-2+deb13u1",
    "openssl=3.0.13-0ubuntu3.6",
    "linux-image=6.8.0-136-generic",
    "nodejs=22.23.4-1nodesource1 chrome=156.0.8078.47-1",
    # container image references (#2624: drift alerts lost which image it was).
    "image=ghcr.io/jinwon-int/a2a-docker-runner:1.2.3",
    "pulled ghcr.io/jinwon-int/a2a-docker-runner:v2026.11.01",
    "image=docker.io/library/postgres:16.4-bookworm",
    "running searxng/searxng:2026.10.30-abc123",
    "quay.io/prometheus/node-exporter:v1.8.2",
    "registry.k8s.io/ingress-nginx/controller:v1.11.2",
    "gcr.io/distroless/static-debian12:nonroot",
    "public.ecr.aws/docker/library/redis:7.4",
    "ghcr.io/jinwon-int/a2a-docker-runner",
)
for raw in kept:
    assert module.redact_for_owner(raw) == raw, raw

# The digest is 64 hex characters, indistinguishable from a token: the path
# stays readable but the digest itself is still masked (#2624).
digest_ref = "ghcr.io/jinwon-int/a2a-docker-runner@sha256:" + "0123456789abcdef" * 4
assert module.redact_for_owner(digest_ref) == (
    "ghcr.io/jinwon-int/a2a-docker-runner@sha256:"
    + module._canonical_redaction.REDACTION_MARKER
), module.redact_for_owner(digest_ref)

# ...without turning the path exemption into a smuggling channel. The invariant:
# no run of _OWNER_LONG_RUN_MIN+ token characters survives, and every preserved
# path segment is shorter than that threshold on its own.
threshold = module._OWNER_LONG_RUN_MIN
masked = (
    "K" * 30,                                   # plain long run
    "/AbCdEfGhIjKlMnOpQrStUvWxYz012/x",         # slashes, but no allowlisted root
    "https://api.example.com/v1/" + "T" * 30,   # URL path is not a filesystem root
    "K" * 30 + "/root/ccc-node",                # blob adjacent to a real path
    "/tmp/ghp_" + "A" * 22,                     # credential inside a path segment
    "secret=/root/" + "C" * 20,                 # assignment wrapping a path
    "/root/" + "D" * 20 + "==",                 # base64 padding breaks the segment
    "/root/" + "E" * 30,                        # over-long leaf segment
    "/root/" + "F" * 30 + "/x",                 # over-long segment mid-path
    "backup=/root/.claude/backups/ccc-doctor-files-20260730-145600.tar.gz",
    "https://github.com/jinwon-int/ccc-node/commit/" + "a" * 40,  # SHA leaf masked
    "https://github.com/" + "T" * 30 + "/x",           # over-long segment
    "https://github.com/o/r?token=" + "U" * 30,         # query string is not kept
    "https://github.com.evil.example/" + "V" * 30,      # look-alike host
    "https://gist.github.com/" + "W" * 30,              # other GitHub host
    "https://github.com/o/" + "X" * 12 + "+" + "Y" * 12,  # base64 char breaks the segment
    # name=version span (#2620) must not open a side channel:
    "x=1.2.3" + "A" * 30,                       # over-long value is not partially kept
    "a" * 20 + "bbbb=1.2.3",                    # over-long name
    "A" * 20 + "aaaa=1.2.3",                    # name glued to a preceding blob
    "K" * 30 + "=1.2.3",                        # blob before the `=`
    "k=1." + "Z" * 30,                          # version-looking prefix, long body
    "pkg=" + "abcdefghijklmnopqrstuvwxyz",      # value does not start with a digit
    "Name=1.2.3.4.5.6.7.8.9.10.11.12",          # uppercase name, over-long value
    "pkg=1.2.3=" + "S" * 30,                    # secret chained after a version
    "token=1.2.3456789012345678901234",         # credential key wins over the span
    # both sides short, so only the version shape keeps these masked:
    "cookie=QWxhZGRpbjpvcGVuIHNl",              # value does not start with a digit
    "sid=1" + "a" * 20,                          # digit start but no `.`
    # image-reference span (#2624) must not open a side channel either:
    "evil.example/jinwon-int/a2a-docker-runner",       # host not allowlisted
    "ghcr.io.evil.example/jinwon-int/runner",          # look-alike host
    "image=evil.ghcr.io/jinwon-int/a2a-runner",        # allowlisted suffix only
    "ghcr.io/jinwon-int/" + "a" * 30,                  # over-long segment
    "ghcr.io/" + "b" * 24 + "/runner",                 # 24-char segment mid-path
    "ghcr.io/Jinwon-Int/A2a-Docker-Runner",            # uppercase segments
    "ghcr.io/o/r" + "ABCDEFGHIJKLMN",                  # uppercase glued to a segment
    "ghcr.io/o/" + "abc+defghijklmnop",                # base64 `+` in a segment
    "docker.io/library/postgres=" + "Q" * 10,          # `=` after the path
    "image=ghcr.io/jinwon-int/a2a-docker-runner/" + "S" * 30,  # trailing blob
    "K" * 30 + "=ghcr.io/jinwon-int/runner",           # blob before the image
)
for raw in masked:
    out = module.redact_for_owner(raw)
    assert module._canonical_redaction.REDACTION_MARKER in out, raw
    residue = out.replace(module._canonical_redaction.REDACTION_MARKER, " ")
    longest = max((len(s) for s in re.findall(r"[A-Za-z0-9_.-]+", residue)), default=0)
    assert longest < threshold, (raw, out, longest)
    assert module.redact_for_owner(out) == out, raw
PY
rc=$?
ok "owner redaction uses exact canonical source and preserves broader hardening" '[ "$rc" = 0 ]'

# --- #829: fleet diagnostics are domain alerts, not generic cron failures ---
out="$(python3 - "$ROOT" "$TMP/fleet-alert-spool" <<'PY'
import importlib.util
import json
import os
from pathlib import Path
import sys

root = Path(sys.argv[1])
spool = Path(sys.argv[2])
sys.path.insert(0, str(root / "scripts"))
spec = importlib.util.spec_from_file_location(
    "agent_cron_fleet_alert_test", root / "scripts" / "agent_cron.py"
)
assert spec and spec.loader
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

task_id = "adapter-fleet-watch"
headless = {
    "exitCode": 1,
    "stdout": (
        "OK healthy-node (/safe/path)\n"
        "DOWN private-node free-form detail\n"
        "UNREACHABLE secret-node credentials=should-not-title\n"
        "DOWN duplicate-node /private/path\n"
        "prefix DRIFT ignored\n"
        " DOWN ignored-leading-space\n"
        "DOWNSTREAM ignored-prefix\n"
    ),
    "stderr": (
        "DRIFT hidden-node doctor_exit=1 runtime=/home/hidden/ccc-node\n"
        "BOOTPATH hidden-node unit=/secret/unit runtime=/secret/runtime\n"
        "DRIFT second-hidden-node api_key=SECRET_LOOKING_VALUE\n"
    ),
}
# #2086: the affected node names follow the counts, in output order and
# deduplicated; the rest of each row (paths, assignments) never does.
expected_title = (
    "agent-cron fleet alert for task adapter-fleet-watch: "
    "DOWN=2 UNREACHABLE=1 DRIFT=2 BOOTPATH=1 "
    "(private-node, secret-node, duplicate-node, hidden-node, second-hidden-node)"
)

failed = module.build_owner_text(
    task_id, "run-failed", "2026-01-01T00:00:00Z", "failed", headless
)
assert failed is not None
failed_lines = failed.splitlines()
assert failed_lines[0] == expected_title, failed_lines[0]
assert "/private/path" not in failed_lines[0]
assert "/secret" not in failed_lines[0]
assert "should-not-title" not in failed_lines[0]
assert "SECRET_LOOKING_VALUE" not in failed_lines[0]
assert "ignored" not in failed_lines[0]
assert "SECRET_LOOKING_VALUE" not in failed

# Every watcher failure category is summarized with its node, not its details.
for category in ('DUALDOMAIN', 'NONCANONICAL', 'DEGRADED', 'UNVERIFIED'):
    result = module.build_owner_text(task_id, 'category', None, 'failed', {
        'exitCode': 1, 'stdout': category + ' private-node /secret/path\n',
        'stderr': category + ' second-node\n' + category + 'SUFFIX ignored\n'})
    assert result.splitlines()[0] == (
        'agent-cron fleet alert for task adapter-fleet-watch: ' + category
        + '=2 (private-node, second-node)'), result.splitlines()[0]
    assert '/secret/path' not in result.splitlines()[0]
combined = module.fleet_diagnostic_title(task_id, 'failed',
    'DOWN phone1\nDOWN phone2\nDUALDOMAIN server details\n', '')
assert combined.endswith('DOWN=2 DUALDOMAIN=1 (phone1, phone2, server)'), combined

# Only short hostname-shaped words become names: a path, dotted name, redaction
# marker, over-long word or bare token contributes a count but no name.
odd = module.fleet_diagnostic_title(task_id, 'failed', (
    'DOWN /root/ccc-node\nDOWN host.example.com\nDOWN [REDACTED_CREDENTIAL]\n'
    'DOWN ' + 'n' * 33 + '\nDOWN\nDOWN node-a\n'), '')
assert odd.endswith(': DOWN=6 (node-a)'), odd
# The list is bounded: six names, then a count of the rest.
many = module.fleet_diagnostic_title(task_id, 'failed',
    ''.join(f'DOWN node{i} detail\n' for i in range(40)), '')
assert many.endswith(': DOWN=40 (node0, node1, node2, node3, node4, node5, +34 more)'), many
assert module.safe_fleet_diagnostic_title(task_id, many) == many
assert module.safe_fleet_diagnostic_title(task_id, combined) == combined
prefix = 'agent-cron fleet alert for task adapter-fleet-watch: '
for forged in (
    prefix + 'DOWN=1 (/root/path)',
    prefix + 'DOWN=1 (a, a)',
    prefix + 'DOWN=1 (a\nspoof)',
    prefix + 'DOWN=1 (a, b',
    prefix + 'DOWN=1 ()',
    prefix + 'DOWN=1 (a, +3 more)',
    prefix + 'DOWN=1 (a, b, c, d, e, f, g)',
    prefix + 'DOWN=1 (a) (b)',
    prefix + 'NEW-OK=1 (a)',
    prefix + 'RECOVERED=1 NEW-DOWN=1 (a)',
):
    assert module.safe_fleet_diagnostic_title(task_id, forged) is None, forged

# Change-mode rows (#2086): NEW/STILL verdicts and RECOVERED are counted under
# their own keys; PENDING/KNOWN/RECOVERING context and SUMMARY never are.
change_out = (
    'NEW DEGRADED node-a channel=telegram reason=health-stale since=2026-10-01T00:00:00Z\n'
    'NEW UNVERIFIED node-a channel=matrix reason=health-pid since=2026-10-01T00:00:00Z\n'
    'STILL DOWN node-b channel=matrix reason=no-process since=2026-09-28T00:00:00Z\n'
    'RECOVERED node-c channel=telegram was=DEGRADED\n'
    'PENDING DEGRADED node-d channel=telegram confirm=1/2\n'
    'KNOWN DEGRADED node-e channel=matrix since=2026-09-28T00:00:00Z\n'
    'RECOVERING node-f channel=telegram was=DOWN confirm=1/2\n'
    'SUMMARY checked=24 ok=18 new=2 still=1 recovered=1 page=yes\n'
)
change_title = module.fleet_diagnostic_title('fleet-watch-15m', 'failed', change_out, '')
assert change_title == (
    'agent-cron fleet alert for task fleet-watch-15m: NEW-DEGRADED=1 NEW-UNVERIFIED=1 '
    'STILL-DOWN=1 RECOVERED=1 (node-a, node-b, node-c)'), change_title
assert module.safe_fleet_diagnostic_title('fleet-watch-15m', change_title) == change_title
context_only = module.build_owner_text('fleet-watch-15m', 'ctx', None, 'failed', {
    'exitCode': 1, 'stdout': 'KNOWN DEGRADED node-e channel=matrix\nSUMMARY page=no\n',
    'stderr': ''})
assert context_only.splitlines()[0].startswith('agent-cron task '), context_only

# The body leads with the counted rows, so a late abnormal row survives the
# ~900-character body cut; plain OK rows go last (#2086).
interleaved = ''.join(
    f'OK node{i} (/opt/ccc-node)\n' + (f'DEGRADED node{i} runtime=/opt/ccc-node reason=x\n'
                                      if i in (3, 11) else '')
    for i in range(12)) + ''.join(
    f'OK node{i} channel=matrix reason=available\n' for i in range(12)
) + 'UNVERIFIED node7 channel=matrix reason=health-pid\n'
ordered = module.build_owner_text('adapter-fleet-watch', 'ordered', None, 'failed',
                                  {'exitCode': 1, 'stdout': interleaved, 'stderr': ''})
body = ordered.split('stdout:\n', 1)[1].splitlines()
assert body[:3] == ['DEGRADED node3 runtime=/opt/ccc-node reason=x',
                    'DEGRADED node11 runtime=/opt/ccc-node reason=x',
                    'UNVERIFIED node7 channel=matrix reason=health-pid'], body[:4]
assert body[3].startswith('OK node0 '), body[3]
assert ordered.splitlines()[0].endswith('DEGRADED=2 UNVERIFIED=1 (node3, node11, node7)')
plain = module.build_owner_text('ordinary-task', 'plain', None, 'failed',
                                {'exitCode': 1, 'stdout': 'OK first\nsecond\n', 'stderr': ''})
assert plain.split('stdout:\n', 1)[1] == 'OK first\nsecond', plain
late_matrix = module.build_owner_text(
    'fleet-doctor-daily', 'run-late-matrix', None, 'failed',
    {'exitCode': 1, 'stdout': 'OK node channel=telegram\n' * 45
     + 'DOWN phone channel=matrix reason=no-process\n', 'stderr': ''})
assert late_matrix is not None
assert late_matrix.splitlines()[0].endswith('DOWN=1 (phone)'), late_matrix.splitlines()[0]
very_late_matrix = module.build_owner_text(
    'fleet-doctor-daily', 'run-very-late-matrix', None, 'failed',
    {'exitCode': 1, 'stdout': 'OK node channel=telegram\n' * 180
     + 'DOWN phone channel=matrix reason=no-process\n', 'stderr': ''})
assert very_late_matrix is not None
assert very_late_matrix.splitlines()[0].endswith('DOWN=1 (phone)')
command_task = {
    'id': 'fleet-doctor-daily',
    'payload': {'kind': 'command', 'argv': [sys.executable, '-c',
        'import sys; sys.stdout.write("OK node channel=telegram\\n" * 180 + '
        '"DOWN phone channel=matrix reason=no-process\\n"); sys.exit(1)']},
}
actual_headless = module.run_headless(command_task)
assert 'DOWN phone' not in actual_headless['stdout']  # ordinary field stays capped
actual_text = module.build_owner_text(
    'fleet-doctor-daily', 'actual-late-matrix', None, 'failed', actual_headless)
assert actual_text is not None and actual_text.splitlines()[0].endswith('DOWN=1 (phone)')
forged_headless = dict(actual_headless, fleetDiagnosticTitle='DOWN secret\nspoofed')
assert module.build_owner_text(
    'fleet-doctor-daily', 'forged', None, 'failed', forged_headless
).splitlines()[0].startswith('agent-cron task ')
for category in module._FLEET_DIAGNOSTIC_TOKENS:
    title = module.fleet_diagnostic_title(task_id, 'failed', (category + '\n') * 1001, '')
    assert title.endswith(category + '=999'), title

# All non-success states use the same alert classification, including timeout.
timed_out = module.build_owner_text(
    "fleet-doctor-sweep", "run-timeout", "2026-01-01T00:00:00Z", "timeout",
    {"exitCode": 124, "stdout": "", "stderr": "UNREACHABLE private-node\n"},
)
assert timed_out is not None
assert timed_out.splitlines()[0] == (
    "agent-cron fleet alert for task fleet-doctor-sweep: UNREACHABLE=1 (private-node)"
)

# A failure without a recognized line-start token retains the existing fallback.
generic = module.build_owner_text(
    "ordinary-task", "run-generic", "2026-01-01T00:00:00Z", "failed",
    {"exitCode": 1, "stdout": "OK node\nprefix DOWN node", "stderr": "ordinary error"},
)
assert generic is not None
assert generic.splitlines()[0] == (
    "agent-cron task ordinary-task finished with execution status=failed"
)
leading_space = module.build_owner_text(
    "ordinary-task", "run-leading", "2026-01-01T00:00:00Z", "failed",
    {"exitCode": 1, "stdout": " DOWN hidden-node\nDRIFTED hidden-node", "stderr": ""},
)
assert leading_space is not None
assert leading_space.splitlines()[0] == (
    "agent-cron task ordinary-task finished with execution status=failed"
)

# Success text is unchanged even if successful output happens to contain a token.
success = module.build_owner_text(
    task_id, "run-success", "2026-01-01T00:00:00Z", "success",
    {"exitCode": 0, "stdout": "DOWN diagnostic-only", "stderr": ""},
)
assert success is not None
assert success.splitlines()[0] == (
    "agent-cron task adapter-fleet-watch finished with execution status=success"
)

# Invalid ids cannot be promoted into the structured domain-alert title.
invalid = module.build_owner_text(
    "bad id\nINJECTED", "run-invalid", "2026-01-01T00:00:00Z", "failed",
    {"exitCode": 1, "stdout": "DOWN hidden-node", "stderr": ""},
)
assert invalid is not None
assert "fleet alert" not in invalid.splitlines()[0]

os.environ["CCC_PUSH_SPOOL"] = str(spool)
owner = module.write_owner_spool(
    {"notify": "telegram-owner-on-failure"}, task_id, "run-owner",
    "2026-01-01T00:00:00Z", "failed", headless, None,
)
assert owner["delivery"] == "spooled"

chat_id = "-1001234567890"
os.environ["CCC_AGENT_CRON_NOTIFY_ALLOWED_CHATS"] = chat_id
chat = module.write_owner_spool(
    {"notify": "telegram-chat-on-failure", "notifyChatId": chat_id},
    task_id, "run-chat", "2026-01-01T00:00:00Z", "failed", headless, None,
)
assert chat["delivery"] == "spooled"

payloads = [
    json.loads(path.read_text(encoding="utf-8"))
    for path in spool.glob("*.json")
]
assert len(payloads) == 2
assert {payload["recipient"] for payload in payloads} == {"owner", "chat"}
for payload in payloads:
    assert payload["text"].splitlines()[0] == expected_title
    assert "SECRET_LOOKING_VALUE" not in payload["text"]
    assert payload["dedup"] == f"agent-cron:{task_id}:{payload['runId']}:failed"
    assert payload["version"] == 1

print(json.dumps({"title": expected_title, "payloads": len(payloads)}, sort_keys=True))
PY
)"; rc=$?
ok "non-success fleet signals produce bounded owner/chat alert titles naming validated nodes, abnormal rows first" \
  '[ "$rc" = 0 ] && jq -e ".payloads == 2 and (.title | contains(\"DOWN=2 UNREACHABLE=1 DRIFT=2 BOOTPATH=1\"))" <<<"$out" >/dev/null'

ISOLATED="$TMP/redaction-unavailable"
mkdir -p "$ISOLATED/scripts" "$ISOLATED/bridge/utils"
cp "$ROOT/scripts"/agent_cron*.py "$ISOLATED/scripts/"
# agent_cron imports its sibling ccc_secure_fs adapter (#1484), which loads
# bridge/utils/secure_fs.py; ship both so only redaction.py is absent here.
cp "$ROOT/scripts/ccc_secure_fs.py" "$ISOLATED/scripts/"
cp "$ROOT/bridge/utils/secure_fs.py" "$ISOLATED/bridge/utils/"
out="$(python3 - "$ISOLATED" "$TMP/redaction-unavailable-spool" <<'PY'
import importlib.util
import json
import os
from pathlib import Path
import sys

root = Path(sys.argv[1])
spool = Path(sys.argv[2])
sys.path.insert(0, str(root / "scripts"))
spec = importlib.util.spec_from_file_location("isolated_agent_cron", root / "scripts" / "agent_cron.py")
assert spec and spec.loader
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert module._canonical_redaction is None
os.environ["CCC_PUSH_SPOOL"] = str(spool)
secret = "ghp_" + "Z" * 24
result = module.write_owner_spool(
    {"notify": "telegram-owner-on-failure"},
    "task",
    "run",
    "2026-01-01T00:00:00Z",
    "failed",
    {"exitCode": 1, "stdout": "DOWN hidden-node " + secret, "stderr": ""},
    None,
)
assert result["delivery"] == "blocked-redaction-unavailable"
assert result["reason"] == "canonical-redaction-unavailable"
assert not spool.exists()
print(json.dumps(result, sort_keys=True))
PY
)"; rc=$?
ok "missing canonical redactor blocks only notification without stale fallback" \
  '[ "$rc" = 0 ] && jq -e ".delivery == \"blocked-redaction-unavailable\" and .redacted == false" <<<"$out" >/dev/null && ! grep -q "ZZZZZZZZ" <<<"$out"'

mkdir -p "$ISOLATED/bridge/utils"
cat > "$ISOLATED/bridge/utils/redaction.py" <<'PY'
raise RuntimeError("broken canonical redaction fixture")
PY
out="$(python3 - "$ISOLATED" "$TMP/broken-redaction-spool" <<'PY'
import importlib.util
import json
import os
from pathlib import Path
import sys

root = Path(sys.argv[1])
spool = Path(sys.argv[2])
sys.path.insert(0, str(root / "scripts"))
spec = importlib.util.spec_from_file_location("broken_redaction_agent_cron", root / "scripts" / "agent_cron.py")
assert spec and spec.loader
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert module._canonical_redaction is None
os.environ["CCC_PUSH_SPOOL"] = str(spool)
secret = "sk-" + "Y" * 24
result = module.write_owner_spool(
    {"notify": "telegram-owner"},
    "task",
    "run",
    "2026-01-01T00:00:00Z",
    "success",
    {"exitCode": 0, "stdout": secret, "stderr": ""},
    None,
)
assert result["delivery"] == "blocked-redaction-unavailable"
assert not spool.exists()
print(json.dumps(result, sort_keys=True))
PY
)"; rc=$?
ok "broken canonical module also blocks notification without body leakage" \
  '[ "$rc" = 0 ] && jq -e ".delivery == \"blocked-redaction-unavailable\"" <<<"$out" >/dev/null && ! grep -q "YYYYYYYY" <<<"$out"'

cp "$ROOT/scripts/agent-cron.sh" "$ISOLATED/scripts/"
mkdir -p "$ISOLATED/schemas"
cp "$ROOT/schemas/agent-cron-task-store.schema.json" "$ISOLATED/schemas/"
cat > "$ISOLATED/tasks.json" <<'JSON'
{"version":1,"tasks":[{"id":"no-redactor","schedule":"* * * * *","prompt":"Safe run","enabled":true,"notify":"telegram-owner","lastRunAt":"2026-01-01T00:00:00Z"}]}
JSON
cat > "$ISOLATED/fake-headless.sh" <<'SH'
#!/usr/bin/env bash
printf 'ghp_%024d\n' 0
SH
chmod +x "$ISOLATED/fake-headless.sh"
out="$(CCC_AGENT_CRON_STORE="$ISOLATED/tasks.json" \
  CCC_HEADLESS_CMD="$ISOLATED/fake-headless.sh" \
  CCC_PUSH_SPOOL="$TMP/redaction-unavailable-spool" \
  bash "$ISOLATED/scripts/agent-cron.sh" run no-redactor \
  --at 2026-01-01T00:01:00Z 2>&1)"; rc=$?
ok "redactor failure preserves task execution and history while suppressing spool" \
  '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"no-redactor\" and .lastStatus == \"success\" and .runHistory[0].notifyState == \"blocked-redaction-unavailable\")" "$ISOLATED/tasks.json" >/dev/null && [ ! -e "$TMP/redaction-unavailable-spool" ] && ! grep -q "00000000000000000000" <<<"$out"'

SPOOL="$TMP/agent-spool"
out="$(CCC_AGENT_CRON_STORE="$EXEC_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" CCC_PUSH_SPOOL="$SPOOL" bash "$CMD" run exec-notify --json --at 2026-01-01T00:03:00Z)"; rc=$?
ok "run writes owner-only redacted spool for successful notify task" '[ "$rc" = 0 ] && jq -e ".ok == true and .notification.policy == \"telegram-owner\" and .notification.delivery == \"spooled\" and .notification.redacted == true and .mutations.pushSpoolWrite == true" <<<"$out" >/dev/null && [ "$(find "$SPOOL" -maxdepth 1 -type f -name "*.json" | wc -l)" = 1 ]'
ok "spool payload is owner-only, canonically redacted, and bridge-compatible" 'f="$(find "$SPOOL" -maxdepth 1 -type f -name "*.json" | head -1)"; jq -e ".event == \"AgentCronRun\" and .recipient == \"owner\" and .taskId == \"exec-notify\" and .status == \"success\" and (.text | contains(\"abcdefghijklmnopqrstuvwxyz1234567890\") | not) and (.text | contains(\"[REDACTED_CREDENTIAL]\") )" "$f" >/dev/null'

out="$(CCC_AGENT_CRON_STORE="$EXEC_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" CCC_PUSH_SPOOL="$SPOOL" bash "$CMD" run exec-notify-fail --json --at 2026-01-01T00:03:00Z 2>&1)"; rc=$?
ok "run writes owner-only spool for failed notify task" '[ "$rc" = 1 ] && jq -e ".ok == false and .status == \"failed\" and .notification.delivery == \"spooled\" and .mutations.pushSpoolWrite == true" <<<"$out" >/dev/null && find "$SPOOL" -maxdepth 1 -type f -name "*.json" -print0 | xargs -0 jq -s -e "any(.[]; .taskId == \"exec-notify-fail\" and .status == \"failed\" and .recipient == \"owner\")" >/dev/null && [ ! -e "$TMP/exec-store/locks/exec-notify-fail.lock" ]'
ok "#2413 spool tier: failed run defaults to action, success notice is info" 'find "$SPOOL" -maxdepth 1 -type f -name "*.json" -print0 | xargs -0 jq -s -e "any(.[]; .taskId == \"exec-notify-fail\" and .tier == \"action\") and any(.[]; .taskId == \"exec-notify\" and .status == \"success\" and .tier == \"info\")" >/dev/null'

# #2559 failureTier: an edge-triggered watch's non-zero exit is the notice, not a page.
TIER_STORE="$TMP/tier-store/tasks.json"
TIER_SPOOL="$TMP/tier-spool"
mkdir -p "$(dirname "$TIER_STORE")"
cat > "$TIER_STORE" <<'JSON'
{"version":1,"tasks":[{"id":"tier-info-fail","schedule":"* * * * *","prompt":"Edge Fail","enabled":true,"notify":"owner-on-failure","failureTier":"info","failureAlertAfter":0,"lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60},{"id":"tier-info-ok","schedule":"* * * * *","prompt":"Edge quiet","enabled":true,"notify":"owner","failureTier":"info","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60},{"id":"tier-explicit-action","schedule":"* * * * *","prompt":"Loud Fail","enabled":true,"notify":"owner-on-failure","failureTier":"action","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60},{"id":"tier-notice-fail","schedule":"* * * * *","prompt":"Edge Fail","enabled":true,"notify":"owner-on-failure","failureTier":"notice","failureAlertAfter":0,"lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60},{"id":"tier-notice-ok","schedule":"* * * * *","prompt":"Edge quiet","enabled":true,"notify":"owner","failureTier":"notice","lastRunAt":"2026-01-01T00:00:00Z","lockTimeoutSec":60}]}
JSON
out="$(CCC_AGENT_CRON_STORE="$TIER_STORE" bash "$CMD" validate --json)"; rc=$?
ok "#2559/#2654 validate accepts failureTier action|info|notice" '[ "$rc" = 0 ] && jq -e ".ok == true" <<<"$out" >/dev/null'
# #2654 failureTier=notice: the event reaches the owner at once (fleet-alerts `notice`: no digest, no re-notify).
out="$(CCC_AGENT_CRON_STORE="$TIER_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" CCC_PUSH_SPOOL="$TIER_SPOOL" bash "$CMD" run tier-notice-fail --json --at 2026-01-01T00:01:00Z 2>&1)"; rc=$?
ok "#2654 failureTier=notice: failed run is spooled as tier=notice" '[ "$rc" = 1 ] && jq -e ".status == \"failed\" and .notification.delivery == \"spooled\"" <<<"$out" >/dev/null && f="$(find "$TIER_SPOOL" -maxdepth 1 -type f -name "*tier-notice-fail*.json" | head -1)" && jq -e ".event == \"AgentCronRun\" and .status == \"failed\" and .tier == \"notice\" and .recipient == \"owner\"" "$f" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$TIER_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" CCC_PUSH_SPOOL="$TIER_SPOOL" bash "$CMD" run tier-notice-ok --json --at 2026-01-01T00:01:00Z 2>&1)"; rc=$?
ok "#2654 failureTier=notice does not touch a success notice (stays info)" '[ "$rc" = 0 ] && f="$(find "$TIER_SPOOL" -maxdepth 1 -type f -name "*tier-notice-ok*.json" | head -1)" && jq -e ".status == \"success\" and .tier == \"info\"" "$f" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$TIER_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" CCC_PUSH_SPOOL="$TIER_SPOOL" bash "$CMD" run tier-info-fail --json --at 2026-01-01T00:01:00Z 2>&1)"; rc=$?
ok "#2559 failureTier=info: failed run is still spooled but as tier=info" '[ "$rc" = 1 ] && jq -e ".status == \"failed\" and .notification.delivery == \"spooled\"" <<<"$out" >/dev/null && f="$(find "$TIER_SPOOL" -maxdepth 1 -type f -name "*tier-info-fail*.json" | head -1)" && jq -e ".event == \"AgentCronRun\" and .status == \"failed\" and .tier == \"info\" and .recipient == \"owner\"" "$f" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$TIER_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" CCC_PUSH_SPOOL="$TIER_SPOOL" bash "$CMD" run tier-info-ok --json --at 2026-01-01T00:01:00Z 2>&1)"; rc=$?
ok "#2559 failureTier does not touch a success notice (stays info)" '[ "$rc" = 0 ] && f="$(find "$TIER_SPOOL" -maxdepth 1 -type f -name "*tier-info-ok*.json" | head -1)" && jq -e ".status == \"success\" and .tier == \"info\"" "$f" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$TIER_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" CCC_PUSH_SPOOL="$TIER_SPOOL" bash "$CMD" run tier-explicit-action --json --at 2026-01-01T00:01:00Z 2>&1)"; rc=$?
ok "#2559 failureTier=action is the explicit default (pages)" '[ "$rc" = 1 ] && f="$(find "$TIER_SPOOL" -maxdepth 1 -type f -name "*tier-explicit-action*.json" | head -1)" && jq -e ".status == \"failed\" and .tier == \"action\"" "$f" >/dev/null'
TIER_CRUD="$TMP/tier-crud/tasks.json"
mkdir -p "$(dirname "$TIER_CRUD")"
out="$(CCC_AGENT_CRON_STORE="$TIER_CRUD" bash "$CMD" add edge-watch --schedule "*/5 * * * *" --prompt "p" --notify owner-on-failure --failure-alert-after 0 --failure-tier info --json 2>&1)"; rc=$?
ok "#2559 add --failure-tier info persists the field" '[ "$rc" = 0 ] && jq -e ".ok == true" <<<"$out" >/dev/null && jq -e ".tasks[] | select(.id == \"edge-watch\") | .failureTier == \"info\"" "$TIER_CRUD" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$TIER_CRUD" bash "$CMD" edit edge-watch --failure-tier action --json 2>&1)"; rc=$?
ok "#2559 edit --failure-tier action flips it back" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"edge-watch\") | .failureTier == \"action\"" "$TIER_CRUD" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$TIER_CRUD" bash "$CMD" edit edge-watch --failure-tier notice --json 2>&1)"; rc=$?
ok "#2654 edit --failure-tier notice persists the field" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"edge-watch\") | .failureTier == \"notice\"" "$TIER_CRUD" >/dev/null'
out="$(CCC_AGENT_CRON_STORE="$TIER_CRUD" bash "$CMD" edit edge-watch --failure-tier loud --json 2>&1)"; rc=$?
ok "#2559 --failure-tier rejects values outside action|info|notice without writing" '[ "$rc" != 0 ] && jq -e ".tasks[] | select(.id == \"edge-watch\") | .failureTier == \"notice\"" "$TIER_CRUD" >/dev/null'

BAD_SPOOL="$TMP/not-a-dir-spool"
printf 'not a directory' > "$BAD_SPOOL"
out="$(CCC_AGENT_CRON_STORE="$EXEC_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" CCC_PUSH_SPOOL="$BAD_SPOOL" bash "$CMD" run exec-notify --json --at 2026-01-01T00:04:00Z)"; rc=$?
ok "spool write failure does not prevent run success or lock release" '[ "$rc" = 0 ] && jq -e ".ok == true and .notification.delivery == \"spool-error\" and .mutations.pushSpoolWrite == false" <<<"$out" >/dev/null && [ ! -e "$TMP/exec-store/locks/exec-notify.lock" ]'


out="$(CCC_AGENT_CRON_STORE="$EXEC_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" run exec-history --json --at 2026-01-01T00:05:00Z)"; rc=$?
ok "run appends durable runHistory entry on success" '[ "$rc" = 0 ] && jq -e ".mutations.historyAppend == true" <<<"$out" >/dev/null && jq -e ".tasks[] | select(.id == \"exec-history\" and (.runHistory|length)==1 and .runHistory[0].status == \"success\" and .runHistory[0].scheduledAt == \"2026-01-01T00:05:00Z\" and .runHistory[0].exitCode == 0 and .runHistory[0].attempt == 1 and .runHistory[0].notifyState == \"none\")" "$EXEC_STORE" >/dev/null'
ok "runHistory keeps lastRun mirror in sync" 'jq -e ".tasks[] | select(.id == \"exec-history\" and .lastRunAt == .runHistory[-1].scheduledAt and .lastStatus == .runHistory[-1].status and .lastRunId == .runHistory[-1].runId)" "$EXEC_STORE" >/dev/null'

out="$(CCC_AGENT_CRON_STORE="$EXEC_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" run exec-fail --json --at 2026-01-01T00:05:00Z 2>&1)"; rc=$?
ok "run appends durable runHistory entry on failure" '[ "$rc" = 1 ] && jq -e ".mutations.historyAppend == true" <<<"$out" >/dev/null && jq -e ".tasks[] | select(.id == \"exec-fail\" and (.runHistory|length)>=1 and .runHistory[-1].status == \"failed\" and .runHistory[-1].exitCode == 7)" "$EXEC_STORE" >/dev/null'

out="$(CCC_AGENT_CRON_STORE="$EXEC_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" run exec-history-prune --json --at 2026-01-01T00:05:00Z)"; rc=$?
ok "runHistory prunes oldest entries using maxRunHistory" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"exec-history-prune\" and (.runHistory|length)==2 and .runHistory[0].runId == \"old-2\" and .runHistory[1].status == \"success\")" "$EXEC_STORE" >/dev/null'

out="$(CCC_AGENT_CRON_STORE="$EXEC_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" run exec-retry --json --at 2026-01-01T00:01:00Z 2>&1)"; rc=$?
ok "run failure schedules retryEligibleAt with bounded policy" '[ "$rc" = 1 ] && jq -e ".status == \"failed\" and .retry.retryEligibleAt == \"2026-01-01T00:02:00Z\" and .retry.attempt == 1" <<<"$out" >/dev/null && jq -e ".tasks[] | select(.id == \"exec-retry\" and .retryState.retryEligibleAt == \"2026-01-01T00:02:00Z\" and .retryState.attempt == 1)" "$EXEC_STORE" >/dev/null'

out="$(CCC_AGENT_CRON_STORE="$EXEC_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" run exec-retry-success --json --at 2026-01-01T00:02:00Z)"; rc=$?
ok "successful retry clears retryState" '[ "$rc" = 0 ] && jq -e ".status == \"success\" and .retry.cleared == true" <<<"$out" >/dev/null && jq -e ".tasks[] | select(.id == \"exec-retry-success\" and ((has(\"retryState\") | not) or .retryState == null))" "$EXEC_STORE" >/dev/null'

STATUS_STORE="$TMP/status-store/tasks.json"
mkdir -p "$(dirname "$STATUS_STORE")"
cat > "$STATUS_STORE" <<'JSON'
{"version":1,"tasks":[{"id":"status-healthy","schedule":"0 0 * * *","prompt":"ok","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","lastStatus":"success"},{"id":"status-failed","schedule":"0 0 * * *","prompt":"bad","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","lastStatus":"failed"},{"id":"status-retry-exhausted","schedule":"0 0 * * *","prompt":"retry","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z","retryPolicy":{"maxAttempts":1},"retryState":{"scheduledAt":"2026-01-01T00:00:00Z","attempt":1,"retryEligibleAt":"2026-01-01T00:01:00Z","lastStatus":"failed","lastRunId":"r1"}}]}
JSON
out="$(CCC_AGENT_CRON_STORE="$STATUS_STORE" CCC_NODE="test-node" bash "$CMD" status --json --at 2026-01-01T00:05:00Z)"; rc=$?
ok "status --json emits read-only operator rollup" '[ "$rc" = 0 ] && jq -e ".mode == \"status-read-only\" and .mutations.lockAcquire == false and .mutations.taskStoreWrite == false and .mutations.pushSpoolWrite == false" <<<"$out" >/dev/null'
ok "status reports failed and retry-exhausted tasks" 'jq -e ".tasks[] | select(.id == \"status-failed\" and .health == \"failed\" and .node == \"test-node\")" <<<"$out" >/dev/null && jq -e ".tasks[] | select(.id == \"status-retry-exhausted\" and .health == \"retry-exhausted\" and .retryExhausted == true)" <<<"$out" >/dev/null'

# --- #665: group/channel (telegram-chat) notify delivery + allowlist ---
CHAT_CRUD="$TMP/chat-crud/tasks.json"
out="$(CCC_AGENT_CRON_STORE="$CHAT_CRUD" bash "$CMD" add chat-report --schedule "0 9 * * *" --prompt "Weekly report" --notify telegram-chat --notify-chat-id -1001234567890 --json)"; rc=$?
ok "add accepts telegram-chat with a chat id" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"chat-report\" and .notify == \"telegram-chat\" and .notifyChatId == \"-1001234567890\")" "$CHAT_CRUD" >/dev/null'

out="$(CCC_AGENT_CRON_STORE="$TMP/chat-crud2/tasks.json" bash "$CMD" add chat-noid --schedule "@daily" --prompt "x" --notify telegram-chat --json 2>&1)"; rc=$?
ok "add rejects telegram-chat without a chat id" '[ "$rc" != 0 ]'

CHAT_STORE="$TMP/chat-store/tasks.json"; mkdir -p "$(dirname "$CHAT_STORE")"
cat > "$CHAT_STORE" <<'JSON'
{"version":1,"tasks":[{"id":"chat-run","schedule":"* * * * *","prompt":"post report","enabled":true,"notify":"telegram-chat","notifyChatId":"-1001234567890","lastRunAt":"2026-01-01T00:00:00Z"}]}
JSON
CHAT_SPOOL="$TMP/chat-spool"
out="$(CCC_AGENT_CRON_STORE="$CHAT_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" CCC_PUSH_SPOOL="$CHAT_SPOOL" CCC_AGENT_CRON_NOTIFY_ALLOWED_CHATS="-1001234567890" bash "$CMD" run chat-run --json --at 2026-01-01T00:01:00Z)"; rc=$?
ok "allowlisted telegram-chat spools with recipient=chat and chatId" '[ "$rc" = 0 ] && jq -e ".notification.delivery == \"spooled\"" <<<"$out" >/dev/null && f="$(find "$CHAT_SPOOL" -maxdepth 1 -type f -name "*.json" | head -1)" && jq -e ".recipient == \"chat\" and .chatId == \"-1001234567890\" and .event == \"AgentCronRun\"" "$f" >/dev/null'

CHAT_SPOOL2="$TMP/chat-spool-blocked"
out="$(CCC_AGENT_CRON_STORE="$CHAT_STORE" CCC_HEADLESS_CMD="$FAKE_HEADLESS" CCC_PUSH_SPOOL="$CHAT_SPOOL2" bash "$CMD" run chat-run --json --at 2026-01-01T00:02:00Z)"; rc=$?
ok "non-allowlisted telegram-chat is blocked, nothing spooled" '[ "$rc" = 0 ] && jq -e ".notification.delivery == \"blocked-not-allowlisted\"" <<<"$out" >/dev/null && [ -z "$(ls -A "$CHAT_SPOOL2" 2>/dev/null)" ]'

# ---- unknown task id: reason, not a traceback -----------------------------
# The failure shapes carry only ok/mode/taskId/error; emit_run read 'at' from
# them, so a typo'd task id produced KeyError: 'at' instead of the reason, and
# text mode never printed the reason even when it survived.
out="$(CCC_AGENT_CRON_STORE="$STORE" bash "$CMD" run no-such-task --at 2026-01-01T00:02:00Z 2>&1)"; rc=$?
ok "unknown task id exits 1" '[ "$rc" = 1 ]'
ok "unknown task id reports the reason" 'grep -q "task id not found" <<<"$out"'
ok "unknown task id does not traceback" '! grep -qE "Traceback|KeyError" <<<"$out"'
ok "unknown task id still names the task" 'grep -q "no-such-task" <<<"$out"'

out="$(CCC_AGENT_CRON_STORE="$STORE" bash "$CMD" run no-such-task --dry-run --at 2026-01-01T00:02:00Z 2>&1)"; rc=$?
ok "unknown task id (dry-run) exits 1" '[ "$rc" = 1 ]'
ok "unknown task id (dry-run) does not traceback" '! grep -qE "Traceback|KeyError" <<<"$out"'

# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(CCC_AGENT_CRON_STORE="$STORE" bash "$CMD" run no-such-task --json --at 2026-01-01T00:02:00Z 2>&1)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "unknown task id --json stays machine-readable" '[ "$rc" = 1 ] && jq -e ".ok == false and .error == \"task id not found\"" <<<"$out" >/dev/null'

# --- #1821: consecutive-failure owner alarm (behaviour is covered in depth by
# agent_cron_alarm_test.py; these pin the CLI surface and store compatibility).
ALARM_DIR="$TMP/alarm"
mkdir -p "$ALARM_DIR/store"
ALARM_HEADLESS="$ALARM_DIR/fake-headless.sh"
cat > "$ALARM_HEADLESS" <<'SH'
echo 'ccc-headless: /usr/bin/claude exited 1' >&2
echo 'ccc-headless: stdout (first 2000B of 64B):' >&2
echo '{"type":"result","is_error":true,"error":"authentication_failed","secret":"sk-ant-oat01-abcdefghijklmnopqrstuvwxyz0123456789"}' >&2
exit 1
SH
ALARM_STORE="$ALARM_DIR/store/tasks.json"
ALARM_SPOOL="$ALARM_DIR/spool"
cat > "$ALARM_STORE" <<'JSON'
{"version":1,"tasks":[{"id":"auth-a","schedule":"* * * * *","prompt":"observe","enabled":true,"notify":"none","lastRunAt":"2026-01-01T00:00:00Z"}]}
JSON
for minute in 01 02 03 04; do
  # The fake runner is invoked through `bash` so this also runs where a
  # `#!/usr/bin/env` shebang does not resolve (Termux).
  out="$(CCC_AGENT_CRON_STORE="$ALARM_STORE" CCC_HEADLESS_CMD="bash $ALARM_HEADLESS" \
    CCC_PUSH_SPOOL="$ALARM_SPOOL" bash "$CMD" run auth-a --json --at "2026-01-01T00:$minute:00Z" 2>/dev/null)"
done
ok "notify=none task alarms once after 3 auth failures, into the configured spool only" '[ "$(find "$ALARM_SPOOL" -name "*-alarm.json" | wc -l | tr -d " ")" = 1 ] && jq -e ".failureAlarm.failureClass == \"auth_failed\" and .failureAlarm.state == \"no-alert\"" <<<"$out" >/dev/null'
ok "alarm spool is owner-only and output-free" 'f="$(find "$ALARM_SPOOL" -name "*-alarm.json" | head -1)"; [ "$(stat -c %a "$f")" = 600 ] && jq -e ".event == \"AgentCronFailureAlarm\" and .recipient == \"owner\" and (has(\"chatId\") | not) and (.text | contains(\"sk-ant\") | not)" "$f" >/dev/null'
ok "task store gains no alarm fields (pre-#1821 schema stays valid)" '! grep -q "failureClass\|lastSuccessAt\|sk-ant" "$ALARM_STORE" && jq -e ".tasks[\"auth-a\"].runs[-1].failureClass == \"auth_failed\"" "$ALARM_DIR/store/failure-alarm.json" >/dev/null'
# shellcheck disable=SC2034  # out and rc are read via eval inside ok()
out="$(CCC_AGENT_CRON_STORE="$ALARM_DIR/crud.json" bash "$CMD" add crud-quiet --schedule "0 0 * * *" --prompt "p" --failure-alert-after 0 --json 2>&1)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "add --failure-alert-after persists the per-task threshold" '[ "$rc" = 0 ] && jq -e ".ok == true" <<<"$out" >/dev/null && jq -e ".tasks[] | select(.id == \"crud-quiet\") | .failureAlertAfter == 0" "$ALARM_DIR/crud.json" >/dev/null'

# ── #2741: a one-shot task behind a dead lock alarms on elapsed time ──
# An `at` task has a single due run, so the skipped-run counter stops at 1 and
# the count rule (3 distinct due runs) could never alert for it.
OS_DIR="$TMP/oneshot-dead-store"; OS_STORE="$OS_DIR/tasks.json"; OS_SPOOL="$TMP/oneshot-dead-spool"
mkdir -p "$OS_DIR/locks" "$OS_SPOOL"
printf '%s\n' '{"version":1,"tasks":[{"id":"os-once","schedule":"at 2026-01-01T00:01:00Z","prompt":"One shot","enabled":true,"notify":"none"}]}' > "$OS_STORE"
os_lock() {  # os_lock <locks-dir>
  python3 - "$1" "$dl_boot" <<'PY'
import json, os, sys
open(os.path.join(sys.argv[1], 'os-once.lock'), 'w', encoding='utf-8').write(json.dumps({"taskId": "os-once", "runId": "os-once-dead-run", "pid": 999999, "host": "test", "bootId": sys.argv[2], "acquiredAt": "2026-01-01T00:01:05Z", "scheduledAt": "2026-01-01T00:01:00Z"}) + chr(10))
PY
}
os_lock "$OS_DIR/locks"
os_tick() { CCC_AGENT_CRON_STORE="$OS_STORE" CCC_PUSH_SPOOL="$OS_SPOOL" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" scheduler --execute --json --at "$1"; }
os_alarms() { local n=0 f; for f in "$OS_SPOOL"/*-alarm.json; do [ -e "$f" ] && n=$((n+1)); done; echo "$n"; }
os_tick 2026-01-01T00:01:10Z >/dev/null; os_tick 2026-01-01T00:15:10Z >/dev/null
# shellcheck disable=SC2034  # read via eval inside ok()
out="$(os_tick 2026-01-01T00:30:10Z)"
ok "#2741 one-shot dead lock: 29 minutes in, one skipped run, no alarm yet" 'jq -e ".deadLockAlarm.state == \"counting\"" <<<"$out" >/dev/null && jq -e ".deadLocks[\"os-once\"].skippedRuns == 1" "$OS_DIR/failure-alarm.json" >/dev/null && [ "$(os_alarms)" = 0 ]'
# shellcheck disable=SC2034  # read via eval inside ok()
out="$(os_tick 2026-01-01T00:31:10Z)"
ok "#2741 one-shot dead lock: alarm once the lock has been dead for 30 minutes" 'jq -e ".deadLockAlarm.state == \"alerted\" and .deadLockAlarm.spooled == 1 and .deadLockAlarm.events[0].trigger == \"blocked-time\" and .deadLockAlarm.events[0].skippedRuns == 1" <<<"$out" >/dev/null && [ "$(os_alarms)" = 1 ] && grep -h "task os-once skipped 1 consecutive due runs (since 2026-01-01T00:01:00Z, blocked 30 min)" "$OS_SPOOL"/*-alarm.json >/dev/null && grep -h -- "--action release --run-id os-once-dead-run" "$OS_SPOOL"/*-alarm.json >/dev/null'
os_tick 2026-01-01T00:45:10Z >/dev/null
ok "#2741 one-shot dead lock: no second alarm" '[ "$(os_alarms)" = 1 ]'
OS_OFF_DIR="$TMP/oneshot-dead-off"; mkdir -p "$OS_OFF_DIR/locks" "$TMP/oneshot-dead-off-spool"
cp "$OS_STORE" "$OS_OFF_DIR/tasks.json"; os_lock "$OS_OFF_DIR/locks"
for t in 01 31 59; do CCC_AGENT_CRON_DEAD_LOCK_ALERT_AFTER_SEC=0 CCC_AGENT_CRON_STORE="$OS_OFF_DIR/tasks.json" CCC_PUSH_SPOOL="$TMP/oneshot-dead-off-spool" CCC_HEADLESS_CMD="$FAKE_HEADLESS" bash "$CMD" scheduler --execute --json --at "2026-01-01T00:${t}:10Z" >/dev/null; done
ok "#2741 CCC_AGENT_CRON_DEAD_LOCK_ALERT_AFTER_SEC=0 turns the time trigger off" '[ -z "$(ls "$TMP/oneshot-dead-off-spool")" ]'

# ── #2741: SIGTERM mid-run releases the lock and records the run ──
# Before, SIGTERM's default action killed the scheduler between acquire and the
# finally that releases the lock (unit TimeoutStartSec, a package upgrade
# restarting services): a dead run lock, no history entry, later tasks unrun.
TERM_DIR="$TMP/term-store"; TERM_STORE="$TERM_DIR/tasks.json"; TERM_SPOOL="$TMP/term-spool"
mkdir -p "$TERM_DIR" "$TERM_SPOOL"
python3 - "$TERM_STORE" "$TERM_DIR/started" <<'PY'
import json, sys
store, marker = sys.argv[1], sys.argv[2]
tasks = [
    {"id": "term-run", "schedule": "* * * * *", "prompt": "long command", "enabled": True, "notify": "none",
     "lastRunAt": "2026-01-01T00:00:00Z",
     "payload": {"kind": "command", "argv": ["sh", "-c", f"echo started > '{marker}'; exec sleep 120"]}},
    {"id": "term-next", "schedule": "* * * * *", "prompt": "next command", "enabled": True, "notify": "none",
     "lastRunAt": "2026-01-01T00:00:00Z",
     "payload": {"kind": "command", "argv": ["sh", "-c", "echo next"]}},
]
open(store, "w", encoding="utf-8").write(json.dumps({"version": 1, "tasks": tasks}))
PY
CCC_AGENT_CRON_STORE="$TERM_STORE" CCC_PUSH_SPOOL="$TERM_SPOOL" bash "$CMD" scheduler --execute --json --at 2026-01-01T00:01:10Z > "$TERM_DIR/out.json" 2>"$TERM_DIR/err.txt" &
TERM_PID=$!
for _ in $(seq 1 100); do [ -s "$TERM_DIR/started" ] && break; sleep 0.1; done
ok "#2741 SIGTERM: the long task is running and holds its lock" '[ -s "$TERM_DIR/started" ] && [ -e "$TERM_DIR/locks/term-run.lock" ]'
term_t0=$(date +%s); kill -TERM "$TERM_PID" 2>/dev/null
# shellcheck disable=SC2034  # read via eval inside ok()
{ wait "$TERM_PID"; term_rc=$?; term_secs=$(( $(date +%s) - term_t0 )); }
ok "#2741 SIGTERM: the scheduler stops promptly with 128+15" '[ "$term_rc" = 143 ] && [ "$term_secs" -lt 30 ]'
ok "#2741 SIGTERM: the run lock is released, not left behind" '[ ! -e "$TERM_DIR/locks/term-run.lock" ]'
ok "#2741 SIGTERM: the interrupted run is recorded as failed with exit 143" 'jq -e ".tasks[] | select(.id == \"term-run\") | .lastStatus == \"failed\" and .lastRunAt == \"2026-01-01T00:01:00Z\" and (.runHistory[-1].exitCode == 143) and (.runHistory[-1].status == \"failed\")" "$TERM_STORE" >/dev/null'
ok "#2741 SIGTERM: the tick reports the signal and the interrupted run" 'jq -e ".ok == false and .terminatedBySignal == 15 and .executedActions == 1 and .results[0].taskId == \"term-run\" and .results[0].terminatedBySignal == 15 and .results[0].lock.release.state == \"released\"" "$TERM_DIR/out.json" >/dev/null'
ok "#2741 SIGTERM: the next task is not started and stays due" 'jq -e ".tasks[] | select(.id == \"term-next\") | .lastRunAt == \"2026-01-01T00:00:00Z\" and ((.runHistory // []) | length) == 0" "$TERM_STORE" >/dev/null && [ ! -e "$TERM_DIR/locks/term-next.lock" ]'
# shellcheck disable=SC2034  # read via eval inside ok()
{ out="$(CCC_AGENT_CRON_STORE="$TERM_STORE" CCC_PUSH_SPOOL="$TERM_SPOOL" bash "$CMD" run term-next --json --at 2026-01-01T00:02:10Z)"; rc=$?; }
ok "#2741 SIGTERM: a later run in a fresh process is unaffected" '[ "$rc" = 0 ] && jq -e ".ok == true and .status == \"success\" and (has(\"terminatedBySignal\") | not)" <<<"$out" >/dev/null'

# ── #2741: a run re-reads its task after taking the lock ──
# A tick plans from the store it read at start, then runs its due tasks one by
# one; a long run gives an operator (or another run) minutes to change a later
# task. Each test's first task is a command that makes that change itself, so
# the race is deterministic: the second task must run from the store as it is
# once its lock is held, not from the tick-start snapshot.
rr_setup() {  # rr_setup <dir> <mutation argv as one shell string>
  mkdir -p "$1"
  python3 - "$1" "$2" "$CMD" <<'PY'
import json, sys
d, mutation, cmd = sys.argv[1], sys.argv[2], sys.argv[3]
store = f'{d}/tasks.json'
tasks = [
    {"id": "rr-mutator", "schedule": "* * * * *", "prompt": "mutate", "enabled": True, "notify": "none",
     "lastRunAt": "2026-01-01T00:00:00Z",
     "payload": {"kind": "command", "argv": ["sh", "-c", f"CCC_AGENT_CRON_STORE='{store}' bash '{cmd}' {mutation} >/dev/null"]}},
    {"id": "rr-victim", "schedule": "* * * * *", "prompt": "victim", "enabled": True, "notify": "none",
     "lastRunAt": "2025-12-31T23:59:00Z", "maxRuns": 5,
     "payload": {"kind": "command", "argv": ["sh", "-c", f"echo ran >> '{d}/victim-ran'"]}},
]
open(store, 'w', encoding='utf-8').write(json.dumps({"version": 1, "tasks": tasks}))
PY
}
rr_tick() { CCC_AGENT_CRON_STORE="$1/tasks.json" CCC_PUSH_SPOOL="$1/spool" bash "$CMD" scheduler --execute --json --at 2026-01-01T00:01:10Z; }
rr_runs() { if [ -e "$1/victim-ran" ]; then wc -l < "$1/victim-ran" | tr -d ' '; else echo 0; fi; }
# shellcheck disable=SC2034  # read via eval inside ok()
victim_q='.results[] | select(.taskId == "rr-victim")'

RR="$TMP/reread-disable"; rr_setup "$RR" "disable rr-victim"
# shellcheck disable=SC2034  # read via eval inside ok()
out="$(rr_tick "$RR")"
ok "#2741 re-read: a task disabled during the tick does not run" '[ "$(rr_runs "$RR")" = 0 ] && jq -e "[$victim_q] | length == 1 and .[0].status == \"disabled\" and .[0].ok == true" <<<"$out" >/dev/null'
ok "#2741 re-read: the disabled task keeps no lock and no run record" '[ ! -e "$RR/locks/rr-victim.lock" ] && jq -e ".tasks[] | select(.id == \"rr-victim\") | .enabled == false and .lastRunAt == \"2025-12-31T23:59:00Z\" and ((.runHistory // []) | length) == 0" "$RR/tasks.json" >/dev/null'

RR="$TMP/reread-remove"; rr_setup "$RR" "remove rr-victim"
# shellcheck disable=SC2034  # read via eval inside ok()
out="$(rr_tick "$RR")"
ok "#2741 re-read: a task removed during the tick does not run" '[ "$(rr_runs "$RR")" = 0 ] && jq -e "[$victim_q] | length == 1 and .[0].status == \"removed\" and .[0].ok == true" <<<"$out" >/dev/null && [ ! -e "$RR/locks/rr-victim.lock" ] && jq -e "[.tasks[] | select(.id == \"rr-victim\")] | length == 0" "$RR/tasks.json" >/dev/null'

RR="$TMP/reread-edit"; rr_setup "$RR" "edit rr-victim --schedule 'at 2027-01-01T00:00:00Z'"
# shellcheck disable=SC2034  # read via eval inside ok()
out="$(rr_tick "$RR")"
ok "#2741 re-read: a task rescheduled out of the window during the tick does not run" '[ "$(rr_runs "$RR")" = 0 ] && jq -e "[$victim_q] | length == 1 and .[0].status == \"not-due\"" <<<"$out" >/dev/null && [ ! -e "$RR/locks/rr-victim.lock" ]'

RR="$TMP/reread-same"; rr_setup "$RR" "run rr-victim --json --at 2026-01-01T00:01:10Z"
# shellcheck disable=SC2034  # read via eval inside ok()
out="$(rr_tick "$RR")"
ok "#2741 re-read: an occurrence already run manually during the tick is not run twice" '[ "$(rr_runs "$RR")" = 1 ] && jq -e "[$victim_q] | length == 1 and .[0].status == \"not-due\"" <<<"$out" >/dev/null && jq -e ".tasks[] | select(.id == \"rr-victim\") | .runCount == 1 and (.runHistory | length) == 1" "$RR/tasks.json" >/dev/null'

RR="$TMP/reread-count"; rr_setup "$RR" "run rr-victim --json --at 2026-01-01T00:00:30Z"
# shellcheck disable=SC2034  # read via eval inside ok()
out="$(rr_tick "$RR")"
ok "#2741 re-read: a run after a concurrent manual run keeps its runCount and history" '[ "$(rr_runs "$RR")" = 2 ] && jq -e "[$victim_q] | .[0].status == \"success\" and .[0].runLimit.runCount == 2" <<<"$out" >/dev/null && jq -e ".tasks[] | select(.id == \"rr-victim\") | .runCount == 2 and ([.runHistory[].scheduledAt] == [\"2026-01-01T00:00:00Z\", \"2026-01-01T00:01:00Z\"])" "$RR/tasks.json" >/dev/null'

# ── #2741: one task's lock error does not abort the tick ──
# acquire_for_run ran outside any handler, so an unreadable lock guard (here a
# directory where the guard file belongs) escaped to scheduler_plan's blanket
# handler: the tick reported `scheduler-error`, dropped the results of tasks it
# had already run and never started the rest.
LE="$TMP/lock-error"; mkdir -p "$LE/locks/le-broken.guard"
python3 - "$LE" <<'PY'
import json, sys
d = sys.argv[1]
tasks = [
    {"id": "le-broken", "schedule": "* * * * *", "prompt": "broken", "enabled": True, "notify": "none",
     "lastRunAt": "2026-01-01T00:00:00Z", "payload": {"kind": "command", "argv": ["sh", "-c", f"echo ran >> '{d}/broken-ran'"]}},
    {"id": "le-good", "schedule": "* * * * *", "prompt": "good", "enabled": True, "notify": "none",
     "lastRunAt": "2026-01-01T00:00:00Z", "payload": {"kind": "command", "argv": ["sh", "-c", f"echo ran >> '{d}/good-ran'"]}},
]
open(f'{d}/tasks.json', 'w', encoding='utf-8').write(json.dumps({"version": 1, "tasks": tasks}))
PY
# shellcheck disable=SC2034  # read via eval inside ok()
out="$(CCC_AGENT_CRON_STORE="$LE/tasks.json" CCC_PUSH_SPOOL="$LE/spool" bash "$CMD" scheduler --execute --json --at 2026-01-01T00:01:10Z)"
ok "#2741 lock error: the tick still completes and runs the other due task" 'jq -e ".mode == \"scheduler-execute-one-shot\" and .executedActions == 2" <<<"$out" >/dev/null && [ -s "$LE/good-ran" ] && jq -e ".tasks[] | select(.id == \"le-good\") | .lastStatus == \"success\"" "$LE/tasks.json" >/dev/null'
ok "#2741 lock error: the broken task is reported, not run, and stays due" 'jq -e ".results[] | select(.taskId == \"le-broken\") | .ok == false and .status == \"lock-error\" and .lock.state == \"error\" and (.lock.error | length) > 0 and .mutations.lockAcquire == false" <<<"$out" >/dev/null && [ ! -e "$LE/broken-ran" ] && jq -e ".tasks[] | select(.id == \"le-broken\") | .lastRunAt == \"2026-01-01T00:00:00Z\"" "$LE/tasks.json" >/dev/null'
# shellcheck disable=SC2034  # read via eval inside ok()
{ out="$(CCC_AGENT_CRON_STORE="$LE/tasks.json" CCC_PUSH_SPOOL="$LE/spool" bash "$CMD" run le-broken --json --at 2026-01-01T00:01:10Z)"; rc=$?; }
ok "#2741 lock error: a manual run reports it as a run-execute lock error" '[ "$rc" = 1 ] && jq -e ".mode == \"run-execute\" and .taskId == \"le-broken\" and .status == \"lock-error\"" <<<"$out" >/dev/null'

# #3102: deadline + tracking issue + end report, through the shell wrapper.
# The engine cases live in agent_cron_deadline_test.py; these pin the operator
# surface: the three flags (the `#` of owner/repo#N must survive the wrapper),
# a tick past the deadline that does not run the payload, disables the task and
# posts one comment through the overridable gh, and a second tick that posts
# nothing. The gh below is a recorder — nothing here reaches GitHub.
DL="$TMP/deadline"; mkdir -p "$DL/gh"
cat > "$DL/gh/gh" <<'GH'
#!/usr/bin/env bash
dir="$(cd "$(dirname "$0")" && pwd)"
printf '%s\n' "$*" >> "$dir/argv.log"
case "$1 $2" in
  "api --paginate") cat "$dir/comments" 2>/dev/null; exit 0 ;;
  "issue comment") cat >> "$dir/comments"; exit 0 ;;
esac
exit 2
GH
chmod 700 "$DL/gh/gh"
dl() { CCC_AGENT_CRON_STORE="$DL/tasks.json" CCC_PUSH_SPOOL="$DL/spool" CCC_AGENT_CRON_GH_BIN="$DL/gh/gh" CCC_NODE=dl-node-zq7 bash "$CMD" "$@"; }
out="$(dl add --at 2026-12-08T14:00:00Z dl-watch --schedule "* * * * *" --prompt "DL-PROMPT-TEXT" --argv sh --argv -c --argv "echo DL-PAYLOAD-OUTPUT; echo ran >> '$DL/ran'" --deadline 2026-12-08T23:59:00+09:00 --tracking-issue "example-org/example-repo#12" --on-end report --json 2>&1)"; rc=$?
ok "#3102 add stores deadline, trackingIssue and onEnd" '[ "$rc" = 0 ] && jq -e ".tasks[] | select(.id == \"dl-watch\") | .deadline == \"2026-12-08T23:59:00+09:00\" and .trackingIssue == \"example-org/example-repo#12\" and .onEnd == \"report\"" "$DL/tasks.json" >/dev/null'
out="$(dl add dl-naive --schedule "* * * * *" --prompt "p" --deadline 2026-12-08T23:59:00 --json 2>&1)"; rc=$?
ok "#3102 add rejects a deadline without a UTC offset and writes nothing" '[ "$rc" != 0 ] && jq -e ".ok == false and (.error | test(\"explicit UTC offset\"))" <<<"$out" >/dev/null && jq -e "[.tasks[] | select(.id == \"dl-naive\")] | length == 0" "$DL/tasks.json" >/dev/null'
# shellcheck disable=SC2034  # read via eval inside ok()
{ out="$(dl add --at 2026-12-08T14:00:00Z dl-silent --schedule "* * * * *" --prompt "p" --deadline 2026-12-08T23:59:00+09:00 --on-end report --json 2>&1)"; rc=$?; }
ok "#3102 add rejects onEnd=report without a tracking issue" '[ "$rc" != 0 ] && jq -e ".ok == false and (.error | test(\"trackingIssue is required\"))" <<<"$out" >/dev/null'
out="$(dl list --json 2>&1)"
ok "#3102 list --json shows the deadline fields" 'jq -e ".tasks[] | select(.id == \"dl-watch\") | .deadline == \"2026-12-08T23:59:00+09:00\" and .trackingIssue == \"example-org/example-repo#12\" and .onEnd == \"report\" and .endedAt == null" <<<"$out" >/dev/null'
out="$(dl scheduler --execute --json --at 2026-12-08T14:59:00Z)"
ok "#3102 a tick at the deadline still runs the task" 'jq -e ".executedActions == 1 and .deadlineEnd.state == \"none\"" <<<"$out" >/dev/null && [ "$(wc -l < "$DL/ran")" = 1 ] && [ ! -e "$DL/gh/argv.log" ]'
out="$(dl scheduler --dry-run --json --at 2026-12-08T15:00:00Z)"
ok "#3102 scheduler --dry-run previews the end without doing it" 'jq -e ".deadlineEnd == {wouldEnd: [\"dl-watch\"], wouldReport: [\"dl-watch\"], deferred: []} and .actions[0].reason == \"deadline-passed\"" <<<"$out" >/dev/null && jq -e ".tasks[0].enabled == true" "$DL/tasks.json" >/dev/null && [ ! -e "$DL/gh/argv.log" ]'
out="$(dl scheduler --execute --json --at 2026-12-08T15:00:00Z)"
ok "#3102 a tick past the deadline skips the payload, disables the task and records the report" 'jq -e ".executedActions == 0 and .deadlineEnd.ended == [\"dl-watch\"] and .deadlineEnd.reports[0].state == \"posted\"" <<<"$out" >/dev/null && [ "$(wc -l < "$DL/ran")" = 1 ] && jq -e ".tasks[0] | .enabled == false and .endedAt == \"2026-12-08T15:00:00Z\" and .endReportedAt == \"2026-12-08T15:00:00Z\"" "$DL/tasks.json" >/dev/null'
ok "#3102 the end report goes to the tracking issue as one gh issue comment" '[ "$(grep -c "^issue comment" "$DL/gh/argv.log")" = 1 ] && grep -qx "issue comment 12 --repo example-org/example-repo --body-file -" "$DL/gh/argv.log"'
ok "#3102 the comment leads with the 종료 보고 heading and carries counts only" '[ "$(head -1 "$DL/gh/comments")" = "## 감시 종료 보고 — dl-watch (실제 종료 2026-12-09 00:00 KST)" ] && grep -qx -- "- 실행 횟수: 1회" "$DL/gh/comments" && ! grep -q "DL-PROMPT-TEXT\|DL-PAYLOAD-OUTPUT\|echo ran" "$DL/gh/comments" "$DL/gh/argv.log"'
ok "#3102 the comment never names the node; the marker carries only a digest of it" '! grep -q "dl-node-zq7\|노드" "$DL/gh/comments" "$DL/gh/argv.log" && grep -qE "^<!-- agent-cron:end-report task=dl-watch origin=[0-9a-f]{12} deadline=2026-12-08T14:59:00Z -->$" "$DL/gh/comments"'
out="$(dl scheduler --execute --json --at 2026-12-08T15:01:00Z)"
ok "#3102 a later tick posts nothing more" 'jq -e ".deadlineEnd.reports == []" <<<"$out" >/dev/null && [ "$(grep -c "^issue comment" "$DL/gh/argv.log")" = 1 ] && [ "$(wc -l < "$DL/ran")" = 1 ]'
# shellcheck disable=SC2034  # read via eval inside ok()
out="$(dl list 2>&1)"
ok "#3102 list shows the deadline table with the end state" 'grep -q "^## Deadlines" <<<"$out" && grep -qF "| \`dl-watch\` | \`2026-12-08T23:59:00+09:00\` | \`example-org/example-repo#12\` | \`report\` | \`2026-12-08T15:00:00Z\` | \`posted\` |" <<<"$out"'

# #3102 stage 2: the reservation comment, through the shell wrapper. The engine
# cases and the deadline-scanner checks live in agent_cron_reservation_test.py;
# these pin the operator surface: add only records the request (no gh call),
# the next tick posts one comment that states the end in KST without the words
# the scanner reads as a verdict, and registering the same task again posts
# nothing. Same recorder gh as above — nothing here reaches GitHub.
RS="$TMP/reservation"; mkdir -p "$RS/gh"
cp "$DL/gh/gh" "$RS/gh/gh"
rs() { CCC_AGENT_CRON_STORE="$RS/tasks.json" CCC_PUSH_SPOOL="$RS/spool" CCC_AGENT_CRON_GH_BIN="$RS/gh/gh" CCC_NODE=rs-node-zq7 bash "$CMD" "$@"; }
rs_add() { rs add --at "$1" rs-watch --schedule "0 0 1 1 *" --prompt "RS-PROMPT-TEXT" --deadline 2026-12-20T23:59:00+09:00 --tracking-issue "example-org/example-repo#12" --on-end report --json 2>&1; }
# shellcheck disable=SC2034  # read via eval inside ok()
{ out="$(rs_add 2026-12-01T00:00:00Z)"; rc=$?; }
ok "#3102 add records the reservation request and calls no gh" '[ "$rc" = 0 ] && jq -e ".reservation.state == \"pending\" and .reservation.requested == true and .task.reservationDeadline == \"2026-12-20T14:59:00Z\" and .task.reservationRequestedAt == \"2026-12-01T00:00:00Z\"" <<<"$out" >/dev/null && [ ! -e "$RS/gh/argv.log" ]'
out="$(rs scheduler --dry-run --json --at 2026-12-01T00:01:00Z)"
ok "#3102 scheduler --dry-run previews the reservation without posting it" 'jq -e ".reservation == {wouldPost: [\"rs-watch\"]}" <<<"$out" >/dev/null && [ ! -e "$RS/gh/argv.log" ]'
out="$(rs scheduler --execute --json --at 2026-12-01T00:01:00Z)"
ok "#3102 the next tick posts the reservation comment on the tracking issue" 'jq -e ".reservation.state == \"handled\" and .reservation.comments[0].state == \"posted\" and .deadlineEnd.state == \"none\"" <<<"$out" >/dev/null && [ "$(grep -c "^issue comment" "$RS/gh/argv.log")" = 1 ] && grep -qx "issue comment 12 --repo example-org/example-repo --body-file -" "$RS/gh/argv.log" && jq -e ".tasks[0] | .enabled == true and .reservationPostedAt == \"2026-12-01T00:01:00Z\" and .reservationAttempts == 1" "$RS/tasks.json" >/dev/null'
ok "#3102 the reservation states the end in KST and is marked for this task and deadline" '[ "$(head -1 "$RS/gh/comments")" = "## 감시 예약 — \`rs-watch\`" ] && grep -qx -- "- 종료 일시: 2026-12-20 23:59 KST" "$RS/gh/comments" && grep -qE "^<!-- agent-cron:reservation task=rs-watch origin=[0-9a-f]{12} until=2026-12-20T14:59:00Z -->$" "$RS/gh/comments"'
ok "#3102 the reservation carries no verdict word, prompt or node name" '! grep -q "종료 보고\|판정\|완료\|RS-PROMPT-TEXT\|rs-node-zq7\|노드" "$RS/gh/comments" "$RS/gh/argv.log"'
rs remove rs-watch >/dev/null 2>&1
rs_add 2026-12-01T00:10:00Z >/dev/null
out="$(rs scheduler --execute --json --at 2026-12-01T00:11:00Z)"
ok "#3102 registering the same task again posts no second comment" 'jq -e ".reservation.comments[0].state == \"already-posted\"" <<<"$out" >/dev/null && [ "$(grep -c "^issue comment" "$RS/gh/argv.log")" = 1 ] && jq -e ".tasks[0].reservationPostedAt == \"2026-12-01T00:11:00Z\"" "$RS/tasks.json" >/dev/null'
out="$(rs scheduler --execute --json --at 2026-12-01T00:12:00Z)"
ok "#3102 a later tick has no reservation left to post" 'jq -e ".reservation == {state: \"none\", comments: []}" <<<"$out" >/dev/null && [ "$(grep -c "^issue comment" "$RS/gh/argv.log")" = 1 ]'
# shellcheck disable=SC2034  # read via eval inside ok()
out="$(rs list 2>&1)"
ok "#3102 list shows the reservation state next to the end state" 'grep -qF "| id | deadline | tracking issue | on end | ended at | end report | reservation |" <<<"$out" && grep -qF "| \`rs-watch\` | \`2026-12-20T23:59:00+09:00\` | \`example-org/example-repo#12\` | \`report\` | \`\` | \`\` | \`posted\` |" <<<"$out"'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
