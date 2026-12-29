#!/usr/bin/env bash
# Hermetic tests for claude/hooks/nunchi/danso-feed.sh (#1698) and the shared
# feed-common.sh drift reporting. Danso-provider nodes had no feed lane at all,
# so whichever feed was installed before the provider switch kept ticking
# happily against a dried-up source: gongmyoung 6 days and soonwook 43 days with
# `ingested: 0` and no finding anywhere. These tests pin the two behaviours that
# make that failure visible — a real mirror lane, and a tick that says when the
# lane and the runtime provider disagree.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
FEED="$ROOT/claude/hooks/nunchi/danso-feed.sh"
LIB="$ROOT/claude/hooks/nunchi/feed-common.sh"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$ROOT/claude/hooks/lib/test-stub.sh"
ccc_test_reset_hook_env
pass=0; fail=0
TMP="$(ccc_test_tmpdir)"
trap 'rm -rf "$TMP"' EXIT
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }

STATE="$TMP/state"; NUNCHI_HOME="$TMP/nunchi"; JOURNAL="$TMP/danso-distill-journal"
mkdir -p "$STATE" "$NUNCHI_HOME" "$JOURNAL"
echo on > "$STATE/nunchi.mode"
DB="$TMP/facts.db"; SNAP="$TMP/snapshot.md"
STATUS="$NUNCHI_HOME/ingest.status.json"

# One finished bridge distill job, in the DistillJournal shape bridge-journal.py
# adapts. The danso lane writes the same job files as every other provider
# (bridge/__main__.py only swaps the directory name), which is exactly why this
# lane can mirror instead of paying for a second extraction.
python3 - "$JOURNAL" <<'PY'
import json, os, sys
root = sys.argv[1]
job = {
    "job_id": "job-danso-1",
    "thread_id": "11111111-2222-3333-4444-555555555555",
    "status": "extraction_done",
    "updated_at": "2026-09-12T00:00:00+00:00",
    "trigger": "checkpoint",
    "extraction_output": json.dumps({
        "honcho": [
            {"kind": "fact", "subject": "node",
             "text": "곽가 노드의 nunchi 피드는 danso 저널을 미러링한다."},
        ],
        "provenance": {"distilled_at": "2026-09-12T00:00:00+00:00",
                       "trigger": "checkpoint"},
    }),
}
with open(os.path.join(root, "job-danso-1.json"), "w", encoding="utf-8") as handle:
    json.dump(job, handle, ensure_ascii=False)
# An unfinished job must be deferred, not marked seen.
pending = {"job_id": "job-danso-2", "thread_id": "", "status": "running"}
with open(os.path.join(root, "job-danso-2.json"), "w", encoding="utf-8") as handle:
    json.dump(pending, handle)
PY

run_feed() {  # <extra env assignments...> — journal dir fixed, provider varies
  env CCC_STATE_DIR="$STATE" NUNCHI_HOME="$NUNCHI_HOME" NUNCHI_DB="$DB" \
    NUNCHI_SNAPSHOT="$SNAP" CCC_BRIDGE_DISTILL_JOURNAL="$JOURNAL" \
    "$@" bash "$FEED"
}

# --- 1. the mirror actually ingests, and reports the lane -------------------
run_feed CCC_AGENT_PROVIDER=danso >"$TMP/run1.out" 2>"$TMP/run1.err"
rc1=$?
ok "feed exits 0" "[ $rc1 = 0 ]"
ok "status file written" "[ -f '$STATUS' ]"
ok "tick tagged as the danso lane" \
  "jq -e '.schema == \"ccc.nunchi.ingest.v1\" and .feed == \"danso\" and (.sources|type) == \"number\"' '$STATUS' >/dev/null"
ok "tick is fresh" \
  "[ \$(( \$(date -u +%s) - \$(jq -r .finished_at '$STATUS') )) -lt 600 ]"
ok "the finished job was ingested" "jq -e '.ingested == 1' '$STATUS' >/dev/null"
ok "the in-flight job was deferred, not consumed" \
  "jq -e '.deferred == 1' '$STATUS' >/dev/null"
ok "finished job marked seen" \
  "grep -qxF '$JOURNAL/job-danso-1.json' '$NUNCHI_HOME/danso-seen'"
ok "in-flight job left unseen for a later tick" \
  "! grep -qxF '$JOURNAL/job-danso-2.json' '$NUNCHI_HOME/danso-seen'"
ok "no provider drift reported when lane and provider agree" \
  "! jq -e 'has(\"feed_provider_mismatch\")' '$STATUS' >/dev/null"
ok "matching provider still recorded" \
  "jq -e '.feed_provider == \"danso\"' '$STATUS' >/dev/null"

# --- 2. rerunning is idempotent -------------------------------------------
run_feed CCC_AGENT_PROVIDER=danso >/dev/null 2>&1
ok "second tick re-ingests nothing" "jq -e '.ingested == 0' '$STATUS' >/dev/null"
ok "second tick still sees both job files" "jq -e '.sources == 2' '$STATUS' >/dev/null"

# --- 3. provider drift is reported, not silent ------------------------------
# This is the #1698 failure mode: the lane runs, exits 0, ticks fresh — and is
# the wrong lane. The tick must say so and the run must complain on stderr.
run_feed CCC_AGENT_PROVIDER=piri >/dev/null 2>"$TMP/drift.err"
ok "drift flagged in the tick" \
  "jq -e '.feed_provider_mismatch == true and .feed_provider == \"piri\" and .feed == \"danso\"' '$STATUS' >/dev/null"
ok "drift explained on stderr" "grep -q 'provider drift' '$TMP/drift.err'"

# --- 4. provider resolved from the bridge .env when env is unset ------------
# The value is deliberately read at runtime rather than pinned into cron: a
# frozen copy would agree with the lane forever and never surface the drift.
BOT_DATA="$TMP/botdata"; mkdir -p "$BOT_DATA"
printf 'CCC_AGENT_PROVIDER=codex  # switched\n' > "$BOT_DATA/.env"
run_feed BOT_DATA_DIR="$BOT_DATA" >/dev/null 2>&1
ok "provider read from the bridge .env" \
  "jq -e '.feed_provider == \"codex\" and .feed_provider_mismatch == true' '$STATUS' >/dev/null"

# An unknown provider is not evidence of agreement — it must not be reported as
# a match, and must not be reported as drift either.
rm -f "$BOT_DATA/.env"
run_feed BOT_DATA_DIR="$BOT_DATA" >/dev/null 2>&1
ok "unknown provider omitted rather than guessed" \
  "! jq -e 'has(\"feed_provider\") or has(\"feed_provider_mismatch\")' '$STATUS' >/dev/null"

# --- 4b. the running bridge outranks a leftover .env (#3288) ----------------
# cron has no bridge environment. A bridge that moved to another data dir left
# ~/.telegram_bot/.env naming the old provider, and every tick reported drift.
PHOME="$TMP/proc-home"; PROC="$TMP/proc"; mkdir -p "$PHOME/.telegram_bot"
printf 'CCC_AGENT_PROVIDER=claude\n' > "$PHOME/.telegram_bot/.env"
fake_bridge() {  # <pid> <HOME> <data dir> <provider>
  mkdir -p "$PROC/$1"
  printf '%s\0' /opt/venv/bin/python -m telegram_bot --path / > "$PROC/$1/cmdline"
  printf '%s\0' "HOME=$2" "BOT_DATA_DIR=$3" "CCC_AGENT_PROVIDER=$4" > "$PROC/$1/environ"
}
provider_of() { env -u CCC_AGENT_PROVIDER -u BOT_DATA_DIR -u PROJECT_ROOT -u CCC_BRIDGE_ENV_FILE \
  HOME="$PHOME" CCC_NUNCHI_PROC_ROOT="$PROC" "$@" bash -uc '. "$1"; nunchi_runtime_provider' _ "$LIB"; }
ok "no bridge running: the .env still answers" '[ "$(provider_of)" = claude ]'
mkdir -p "$PROC/7"; printf '%s\0' bash -c 'python -m telegram_bot' > "$PROC/7/cmdline"
printf '%s\0' "HOME=$PHOME" CCC_AGENT_PROVIDER=codex > "$PROC/7/environ"
ok "a shell that mentions the module is not a bridge" '[ "$(provider_of)" = claude ]'
fake_bridge 11 "$PHOME" "$PHOME/.ccc-hande" danso
ok "the running bridge wins over the leftover .env" '[ "$(provider_of)" = danso ]'
ok "an explicit provider still wins over the bridge" '[ "$(provider_of CCC_AGENT_PROVIDER=piri)" = piri ]'
printf 'CCC_AGENT_PROVIDER=codex\n' > "$TMP/explicit.env"
ok "an explicit env file skips the bridge" '[ "$(provider_of CCC_BRIDGE_ENV_FILE="$TMP/explicit.env")" = codex ]'
ok "BOT_DATA_DIR of that bridge matches" '[ "$(provider_of BOT_DATA_DIR="$PHOME/.ccc-hande/")" = danso ]'
ok "BOT_DATA_DIR of another bridge does not" '[ -z "$(provider_of BOT_DATA_DIR="$TMP/other")" ]'
fake_bridge 12 "$TMP/someone-else" "$TMP/someone-else/.ccc-hande" codex
ok "another account's bridge is ignored" '[ "$(provider_of)" = danso ]'
run_feed BOT_DATA_DIR= HOME="$PHOME" CCC_NUNCHI_PROC_ROOT="$PROC" >/dev/null 2>"$TMP/live.err"
ok "the tick reports the live provider and no drift" \
  "jq -e '.feed_provider == \"danso\" and (has(\"feed_provider_mismatch\") | not)' '$STATUS' >/dev/null && ! grep -q 'provider drift' '$TMP/live.err'"
fake_bridge 13 "$PHOME" "$PHOME/.ccc-two" piri
ok "two bridges that disagree give no answer; the .env decides" '[ "$(provider_of)" = claude ]'
rm -rf "$PROC"; mkdir -p "$PROC" "$PHOME/.ccc-hande"
printf 'CCC_AGENT_PROVIDER=danso\n' > "$PHOME/.ccc-hande/.env"
ok "bridge down: the .env beside the audience root comes first" \
  '[ "$(provider_of CCC_NUNCHI_AUDIENCE_SCOPED=1 CCC_NUNCHI_AUDIENCE_ROOT="$PHOME/.ccc-hande/memory-audiences")" = danso ]'

# --- 5. an absent journal is loud, and still a liveness tick ----------------
# A Danso node with bridge distill off (the shipped default) has no journal at
# all. Exiting silently would let ccc-doctor age the lane into ingest-tick-stale
# and bury the real cause.
MISSING="$TMP/nunchi-missing"; mkdir -p "$MISSING"
env CCC_STATE_DIR="$STATE" NUNCHI_HOME="$MISSING" NUNCHI_DB="$TMP/m.db" \
  NUNCHI_SNAPSHOT="$TMP/m.md" CCC_BRIDGE_DISTILL_JOURNAL="$TMP/nope" \
  CCC_AGENT_PROVIDER=danso bash "$FEED" >/dev/null 2>"$TMP/missing.err"
rc5=$?
ok "absent journal still exits 0" "[ $rc5 = 0 ]"
ok "absent journal reported as a skip reason" \
  "jq -e '.skipped == \"distill-journal-missing\" and .feed == \"danso\"' '$MISSING/ingest.status.json' >/dev/null"
ok "absent journal names the fix on stderr" \
  "grep -q 'CCC_MEMORY_DISTILL_PROVIDER=danso' '$TMP/missing.err'"

# --- 5b. a scoped install finds the journal beside its audience root (#3372) --
# The bridge of such a node keeps its data outside ~/.telegram_bot, and cron
# knows only the audience root.
SBOT="$TMP/bot"; SHOME="$TMP/nunchi-scoped"; SCOPE="private-$(printf 'a%.0s' {1..32})"
mkdir -p "$SBOT/danso-distill-journal" "$SBOT/memory-audiences/$SCOPE" "$SHOME" "$TMP/empty-home"
chmod 700 "$SBOT/danso-distill-journal" "$SBOT/memory-audiences" "$SBOT/memory-audiences/$SCOPE" "$SHOME"
jq --arg s "$SCOPE" '. + {memory_audience: "private", memory_scope: $s}' "$JOURNAL/job-danso-1.json" > "$SBOT/danso-distill-journal/job-danso-1.json"
chmod 600 "$SBOT/danso-distill-journal/job-danso-1.json"
scoped_feed() { env -u BOT_DATA_DIR -u PROJECT_ROOT -u CCC_BRIDGE_DISTILL_JOURNAL HOME="$TMP/empty-home" CCC_STATE_DIR="$STATE" \
  NUNCHI_HOME="$SHOME" CCC_NUNCHI_AUDIENCE_SCOPED=1 CCC_NUNCHI_AUDIENCE_ROOT="$SBOT/memory-audiences" "$@" bash "$FEED"; }
scoped_feed BOT_DATA_DIR="$TMP/elsewhere" >/dev/null 2>&1
ok "BOT_DATA_DIR still decides when it is set" "jq -e '.skipped == \"distill-journal-missing\"' '$SHOME/ingest.status.json' >/dev/null"
scoped_feed >/dev/null 2>"$TMP/scoped.err"
ok "the scoped feed reads the journal beside its audience root" "jq -e '.ingested == 1 and (has(\"skipped\") | not)' '$SHOME/ingest.status.json' >/dev/null"
ok "the fact landed in the room's own store" "[ -f '$SBOT/memory-audiences/$SCOPE/nunchi/facts.db' ] && [ ! -e '$TMP/empty-home/.nunchi/facts.db' ]"

# --- 6. disabled mode is a hard no-op --------------------------------------
OFFHOME="$TMP/nunchi-off"; mkdir -p "$OFFHOME"
env CCC_STATE_DIR="$STATE" CCC_NUNCHI_MODE=off NUNCHI_HOME="$OFFHOME" \
  CCC_BRIDGE_DISTILL_JOURNAL="$JOURNAL" bash "$FEED" >/dev/null 2>&1
ok "mode=off writes no tick" "[ ! -e '$OFFHOME/ingest.status.json' ]"

# --- 7. every lane shares one tick writer ----------------------------------
# The four feeds used to each own a copy of the printf, which is how the claude
# lane ended up without a `feed` key and the drift flag reached none of them.
for lane in ingest-cron.sh codex-feed.sh piri-feed.sh danso-feed.sh; do
  ok "$lane uses the shared tick writer" \
    "grep -q 'nunchi_write_status' '$ROOT/claude/hooks/nunchi/$lane'"
  ok "$lane no longer hand-rolls the tick" \
    "! grep -q 'printf .{\"schema\"' '$ROOT/claude/hooks/nunchi/$lane'"
done
ok "the shared writer owns the schema string" \
  "grep -q 'ccc.nunchi.ingest.v1' '$LIB'"

echo "----"
echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
