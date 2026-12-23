#!/usr/bin/env bash
# Tests for ccc-erasure-planner.py — hermetic fixture tree, READ-ONLY contract.
# Verifies the #873 planner: inventory resolution via env chains, per-request
# target/action mapping, unknown-artifact blockers, and the no-mutation
# guarantee (fixture tree byte-identical before/after every run).
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PLANNER="$ROOT/scripts/ccc-erasure-planner.py"
INV="$ROOT/schemas/memory-artifact-inventory.v1.json"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$ROOT/claude/hooks/lib/test-stub.sh"
ccc_test_reset_hook_env
pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT

ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }

# --- fixture: managed state roots with known + unknown artifacts -------------
FIX="$TMP/fix"
mkdir -p "$FIX/home/.claude/state" "$FIX/home/.nunchi" "$FIX/home/.claude/projects" \
         "$FIX/bot/external-wait" "$FIX/bot/wiki-candidates" \
         "$FIX/aud/private-aud/nunchi" "$FIX/aud/shared-aud/nunchi" \
         "$FIX/home/.mempalace/palace"
export HOME="$FIX/home"
export CCC_STATE_DIR="$FIX/home/.claude/state"
export NUNCHI_DB="$FIX/home/.nunchi/facts.db"
export NUNCHI_HOME="$FIX/home/.nunchi"
export NUNCHI_SNAPSHOT="$FIX/home/.nunchi/snapshot.md"
export CCC_BOT_DATA_DIR="$FIX/bot"
export CCC_MEMORY_AUDIENCE_ROOT="$FIX/aud"
export MEMPALACE_PALACE_PATH="$FIX/home/.mempalace/palace"
# Scheduler-guard sources stay hermetic: a stub crontab (the repo's
# CCC_CRONTAB_CMD seam) that prints $TMP/crontab.txt when it exists.
mkdir -p "$TMP/bin"
printf '#!/bin/sh\n[ -f "%s" ] && cat "%s"\nexit 0\n' "$TMP/crontab.txt" "$TMP/crontab.txt" > "$TMP/bin/crontab"
chmod 700 "$TMP/bin/crontab"
export CCC_CRONTAB_CMD="$TMP/bin/crontab"

printf 'facts' > "$NUNCHI_DB"
printf '{}\n' > "$CCC_STATE_DIR/autonomy-ledger.jsonl"
printf 'wait' > "$FIX/bot/external-wait/w1.json"
printf 'candidate' > "$FIX/bot/wiki-candidates/c1.json"
# Unknown artifact → blocker. ~/.nunchi has no operator-scratch fallback
# (private memory), so it keeps blocking; the state dir would fall back.
printf 'mystery' > "$NUNCHI_HOME/mystery-orphan.bin"
printf 'transcript' > "$FIX/home/.claude/projects/s1.jsonl"

# baseline checksums of the whole fixture tree (READ-ONLY contract)
tree_sum() { find "$FIX" -type f -exec md5sum {} + | sort | md5sum; }

run() { python3 "$PLANNER" --inventory "$INV" "$@"; }

# --- 1) audience-erasure: scoped subpath joined, blocker reported ------------
out="$(run audience-erasure --audience private-aud --json)"; rc=$?
ok "audience-erasure exits 0" '[ "$rc" = 0 ]'
ok "plan schema versioned" 'grep -q "ccc.erasure-plan.v1" <<<"$out"'
ok "scoped root joined with audience name" 'grep -q "private-aud" <<<"$out"'
ok "audience root target present with action" \
  'grep -qF "audience.state_root" <<<"$out" && grep -qF "delete-whole-root" <<<"$out" && grep -qF "\"present\": true" <<<"$out"'
ok "unknown artifact surfaces as blocker" 'grep -qF "mystery-orphan" <<<"$out"'
# shellcheck disable=SC2034  # before is read via eval inside ok()
before="$(tree_sum)"
run audience-erasure --audience private-aud >/dev/null 2>&1
# shellcheck disable=SC2034  # after is read via eval inside ok()
after="$(tree_sum)"
ok "READ-ONLY: fixture tree byte-identical after runs" '[ "$before" = "$after" ]'

# --- 2) node-decommission spans classes, handoffs never delete ---------------
out="$(run node-decommission --json)"
ok "decommission lists nunchi source" 'grep -qF "nunchi.peer_facts" <<<"$out"'
ok "transcript archive is an external handoff, never a target" \
  'grep -qF "\"artifact\": \"upstream.session_transcripts\"" <<<"$out"'
ok "wiki candidates are an external handoff, never a target" \
  'grep -qF "\"artifact\": \"distill.wiki_candidates\"" <<<"$out" && ! grep -qF "\"action\": \"external-handoff\"" <<<"$out"'
ok "append-only audit retained on decommission" \
  'grep -qF "\"artifact\": \"audit.autonomy_ledger\"" <<<"$out" && grep -qF "\"action\": \"retain\"" <<<"$out"'

# --- 3) fact-correction is a pointer, not a cross-store plan ------------------
out="$(run fact-correction 2>&1)"
ok "fact-correction points at nunchi annotate/supersede" 'grep -qF "nunchi-annotate-supersede" <<<"$out"'

# --- 4) usage errors ----------------------------------------------------------
run bogus-request >/dev/null 2>&1; rc=$?
ok "unknown request exits 3" '[ "$rc" = 3 ]'
run audience-erasure >/dev/null 2>&1; rc=$?
ok "audience-erasure without --audience exits 2" '[ "$rc" = 2 ]'
run --inventory /dev/null node-decommission >/dev/null 2>&1
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "schema-mismatched inventory rejected" '[ "$rc" = 2 ]'

# --- 5) extra_paths + pattern classification (#873 step 4) -------------------
# Multi-file classes (managed cron logs, runtime locks) and dated artifacts
# (bench sheets) must classify every file they own — never surface as
# blockers — and must appear as PER-PATH targets in the plan.
printf 'log' > "$NUNCHI_HOME/cron.log"
printf 'log' > "$NUNCHI_HOME/judge.cron.log"
printf 'log' > "$NUNCHI_HOME/wiki-promote.cron.log"
printf 'lock' > "$NUNCHI_HOME/.judge.lock"
printf 'sheet' > "$NUNCHI_HOME/bench-20260803.md"
printf 'sheet' > "$NUNCHI_HOME/bench-20260907.md"
printf 'queue' > "$CCC_STATE_DIR/wiki-candidates.md"
printf '000 000 1 abcdef123456\n' > "$CCC_STATE_DIR/wiki-candidates.seen"
printf 'log' > "$CCC_STATE_DIR/checkpoint.log"
printf '{}' > "$CCC_STATE_DIR/install-test-installer.json"
printf 'facts' > "$CCC_STATE_DIR/memory-facts.jsonl"
printf 'lock' > "$CCC_STATE_DIR/.local-memory-sink.lock"
printf 'audit' > "$CCC_STATE_DIR/audit.jsonl"
printf '150\n' > "$CCC_BOT_DATA_DIR/bot.pid"
out="$(run scan --json)"
# shellcheck disable=SC2034  # scan_unknowns is read via eval inside ok()
scan_unknowns="$(python3 -c 'import json,sys; print("\n".join(u["path"] for u in json.load(sys.stdin)["unknown"]))' <<<"$out")"
ok "locks classified via extra_paths" '! grep -qF ".judge.lock" <<<"$scan_unknowns"'
ok "cron logs classified via extra_paths" '! grep -qF "cron.log" <<<"$scan_unknowns"'
ok "dated bench sheets classified via pattern" \
  '! grep -qF "bench-20260803" <<<"$scan_unknowns" && ! grep -qF "bench-20260907" <<<"$scan_unknowns"'
ok "state-dir wiki queue + seen ledger classified" \
  '! grep -qF "wiki-candidates.md" <<<"$scan_unknowns" && ! grep -qF "wiki-candidates.seen" <<<"$scan_unknowns"'
ok "c-batch: runtime log classified via pattern" '! grep -qF "checkpoint.log" <<<"$scan_unknowns"'
ok "c-batch: installer record classified via pattern" '! grep -qF "install-test-installer.json" <<<"$scan_unknowns"'
ok "c-batch: memory lane + hooks audit + locks classified" \
  '! grep -qF "memory-facts.jsonl" <<<"$scan_unknowns" && ! grep -qF "audit.jsonl" <<<"$scan_unknowns" && ! grep -qF ".local-memory-sink.lock" <<<"$scan_unknowns"'
ok "c-batch: bot runtime state classified" '! grep -qF "bot.pid" <<<"$scan_unknowns"'
ok "mystery orphan still a blocker (fail-closed intact)" 'grep -qF "mystery-orphan" <<<"$scan_unknowns"'
out="$(run node-decommission --json)"
ok "multi-file class emits per-path targets" \
  '[ "$(grep -cF "nunchi.batch_logs" <<<"$out")" -ge 3 ]'
ok "bench pattern targets appear per path" \
  '[ "$(grep -cF "nunchi.bench_sheets" <<<"$out")" -ge 3 ]'

# --- 6) codex-feed runtime lock registered (#1468, partial c-class fix) -----
# codex-feed.sh (#816) flocks $NUNCHI_HOME/.codex-feed.lock on every tick, but
# the nunchi.runtime_locks class never registered it, so a live lock surfaced
# as an unknown-artifact blocker and would stall any apply. The class must
# classify the exact lock via the env-anchored extra_path AND the default-home
# fallback — literal paths only: a lookalike name keeps blocking, and the
# planner still mutates nothing.
printf 'lock' > "$NUNCHI_HOME/.codex-feed.lock"
printf 'lock' > "$NUNCHI_HOME/codex-feed.lock"      # lookalike: no leading dot
FIX2="$TMP/fix2"
mkdir -p "$FIX2/home/.nunchi"
printf 'lock' > "$FIX2/home/.nunchi/.codex-feed.lock"
printf 'lock' > "$FIX2/home/.nunchi/codex-feed.lock" # lookalike under default home
fix2_sum() { find "$FIX" "$FIX2" -type f -exec md5sum {} + | sort | md5sum; }
# shellcheck disable=SC2034  # before2 is read via eval inside ok()
before2="$(fix2_sum)"
out="$(run scan --json)"
# shellcheck disable=SC2034  # scan_unknowns is read via eval inside ok()
scan_unknowns="$(python3 -c 'import json,sys; print("\n".join(u["path"] for u in json.load(sys.stdin)["unknown"]))' <<<"$out")"
ok "codex-feed lock classified via env-anchored extra_path" \
  '! grep -qFx "$NUNCHI_HOME/.codex-feed.lock" <<<"$scan_unknowns"'
ok "codex-feed lock lookalike stays a blocker (no broad glob)" \
  'grep -qFx "$NUNCHI_HOME/codex-feed.lock" <<<"$scan_unknowns"'
out="$(run node-decommission --json)"
ok "codex-feed lock is a per-path decommission target" \
  'grep -qF "$NUNCHI_HOME/.codex-feed.lock" <<<"$out"'
out="$(env -u NUNCHI_HOME HOME="$FIX2/home" python3 "$PLANNER" --inventory "$INV" scan --json)"
# shellcheck disable=SC2034  # scan_unknowns is read via eval inside ok()
scan_unknowns="$(python3 -c 'import json,sys; print("\n".join(u["path"] for u in json.load(sys.stdin)["unknown"]))' <<<"$out")"
ok "codex-feed lock classified via default-home fallback (NUNCHI_HOME unset)" \
  '! grep -qFx "$FIX2/home/.nunchi/.codex-feed.lock" <<<"$scan_unknowns"'
ok "default-home lookalike stays a blocker" \
  'grep -qFx "$FIX2/home/.nunchi/codex-feed.lock" <<<"$scan_unknowns"'
# shellcheck disable=SC2034  # after2 is read via eval inside ok()
after2="$(fix2_sum)"
ok "READ-ONLY: fixture tree byte-identical after codex-feed lock scans" \
  '[ "$before2" = "$after2" ]'

# --- 7) retention classes: group a/b age gate + key-file rule (#1468) --------
# Owner decision 2026-09-29: 30 days, then eligible at the apply boundary; key
# files always kept. Age is max(mtime, ctime): `touch -d` (like cp -p / rsync
# -a) backdates only mtime, so every file here is ctime-fresh and must stay
# RETAINED at the CLI — the eligible path is exercised with a test clock in
# ccc_erasure_retention_test.py. The dry-run lists paths/dates/counts only and
# never mutates the fixture tree.
# Default-home layout (CCC_BOT_DATA_DIR unset, as on real nodes): with that
# env set, two pre-existing non-join dir classes claim the whole bot dir and
# the live-claim guard then retains every backup (fail-safe, not exercised).
FIX3="$TMP/fix3"
BOT3="$FIX3/home/.telegram_bot"
mkdir -p "$BOT3"
printf 'x' > "$BOT3/.env"
printf 'x' > "$BOT3/.env.bak-x"
printf 'x' > "$BOT3/.env.bak-young"
printf 'x' > "$BOT3/memory-audience.key.bak-1"
touch -d '31 days ago' "$BOT3/.env.bak-x"
touch -d '5 days ago' "$BOT3/.env.bak-young"
touch -d '400 days ago' "$BOT3/memory-audience.key.bak-1"
run3() { env -u CCC_BOT_DATA_DIR -u CCC_STATE_DIR -u NUNCHI_DB -u NUNCHI_HOME -u NUNCHI_SNAPSHOT \
  HOME="$FIX3/home" python3 "$PLANNER" --inventory "$INV" "$@"; }
fix3_sum() { find "$FIX3" -type f -exec md5sum {} + | sort | md5sum; }
# shellcheck disable=SC2034  # before3 is read via eval inside ok()
before3="$(fix3_sum)"
out="$(run3 retention --json)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "retention exits 0" '[ "$rc" = 0 ]'
# shellcheck disable=SC2034  # verdicts is read via eval inside ok()
verdicts="$(python3 -c 'import json,sys,os; d=json.load(sys.stdin); print("\n".join(os.path.basename(e["path"])+" "+str(e["eligible"])+" "+e["reason"]+" "+str(e["eligible_at"]) for e in d["entries"])); print("READONLY", d["read_only"])' <<<"$out")"
ok "31-day-mtime but ctime-fresh .env backup is retained (cp -p safe)" \
  'grep -Eq "^.env.bak-x False within-retention [0-9]{4}-" <<<"$verdicts"'
ok "5-day .env backup retained with an eligible date" \
  'grep -Eq "^.env.bak-young False within-retention [0-9]{4}-[0-9]{2}-[0-9]{2}T" <<<"$verdicts"'
ok "key backup retained at any age" 'grep -q "^memory-audience.key.bak-1 False key-file None" <<<"$verdicts"'
ok "retention report is read-only" 'grep -q "^READONLY True" <<<"$verdicts"'
ok "retention report carries no file body" '! grep -q "\"x\"" <<<"$out"'
out="$(run3 retention)"
ok "human retention output names the eligible date" 'grep -q "retained until 20" <<<"$out" && ! grep -q "eligible since" <<<"$out"'
out="$(run3 prune-expired --json)"
# shellcheck disable=SC2034  # actions is read via eval inside ok()
actions="$(python3 -c 'import json,sys; print("\n".join(t["action"] for t in json.load(sys.stdin)["targets"] if t["present"]))' <<<"$out")"
ok "prune-expired plans no delete for ctime-fresh backups" '! grep -qx "delete" <<<"$actions"'
ok "prune-expired plans retain-until for the young backup" 'grep -q "^retain-until:20" <<<"$actions"'
ok "prune-expired plans retain for the key backup" 'grep -qx "retain" <<<"$actions"'
# shellcheck disable=SC2034  # after3 is read via eval inside ok()
after3="$(fix3_sum)"
ok "READ-ONLY: fixture tree byte-identical after retention dry-runs" '[ "$before3" = "$after3" ]'
ok "retention fixtures (python)" 'python3 "$ROOT/scripts/ccc_erasure_retention_test.py" >"$TMP/retention-test.out" 2>&1 || { cat "$TMP/retention-test.out"; false; }'

# --- 8) c-batch-2: harness runtime artifacts + SQLite sidecars (#1468) -------
# The 2026-10-23 fleet scan found the same harness-written files on most nodes
# (nunchi feed status/locks/receipts, gotgan + jev-review stores, autosave and
# self-update state). They classify through the same env chains as their
# component; SQLite -wal/-shm siblings follow their DB; lookalikes and
# operator one-offs keep blocking.
for n in gotgan.db gotgan.db-wal gotgan.db-shm jev-review.db ingest.status.json \
         journal-receipts.jsonl .journal-feed.lock gotgan-refresh.cron.log verbatim-backend gotgan-vector-url \
         facts.db-wal; do printf 'x' > "$NUNCHI_HOME/$n"; done
for n in prescreen-last.json self-update.pending-activation.json repo-commands.manifest \
         skill-listing-policy.json distill.log.1.gz; do printf 'x' > "$CCC_STATE_DIR/$n"; done
printf 'x' > "$NUNCHI_HOME/gotgan.db.old"                 # lookalike
printf 'x' > "$CCC_STATE_DIR/label-restart.sh"            # operator one-off
# shellcheck disable=SC2034  # before8 is read via eval inside ok()
before8="$(tree_sum)"
out="$(run scan --json)"
# shellcheck disable=SC2034  # scan_unknowns is read via eval inside ok()
scan_unknowns="$(python3 -c 'import json,sys; print("\n".join(u["path"] for u in json.load(sys.stdin)["unknown"]))' <<<"$out")"
ok "c-batch-2: nunchi stores, status, receipts, locks, logs classified" \
  '! grep -qE "/(gotgan\.db(-wal|-shm)?|jev-review\.db|ingest\.status\.json|journal-receipts\.jsonl|\.journal-feed\.lock|gotgan-refresh\.cron\.log|verbatim-backend|gotgan-vector-url)$" <<<"$scan_unknowns"'
ok "c-batch-2: live facts.db WAL follows its DB" '! grep -qF "facts.db-wal" <<<"$scan_unknowns"'
ok "c-batch-2: state-dir harness files classified" \
  '! grep -qE "/(prescreen-last\.json|self-update\.pending-activation\.json|repo-commands\.manifest|skill-listing-policy\.json|distill\.log\.1\.gz)$" <<<"$scan_unknowns"'
ok "c-batch-2: nunchi lookalike still blocks" 'grep -qF "gotgan.db.old" <<<"$scan_unknowns"'
ok "operator scratch: state-dir one-off is no longer a blocker" '! grep -qF "label-restart.sh" <<<"$scan_unknowns"'
out="$(run node-decommission --json)"
# shellcheck disable=SC2034  # actions8 is read via eval inside ok()
actions8="$(python3 -c 'import json,sys,os; print("\n".join(os.path.basename(t["path"])+" "+t["action"] for t in json.load(sys.stdin)["targets"] if t["present"]))' <<<"$out")"
ok "c-batch-2: gotgan store + sidecars decommission together" \
  'grep -qx "gotgan.db delete" <<<"$actions8" && grep -qx "gotgan.db-wal delete" <<<"$actions8" && grep -qx "gotgan.db-shm delete" <<<"$actions8"'
ok "c-batch-2: facts.db WAL keeps the DB handoff contract" 'grep -qx "facts.db-wal handoff-or-drop" <<<"$actions8"'
# shellcheck disable=SC2034  # after8 is read via eval inside ok()
after8="$(tree_sum)"
ok "READ-ONLY: fixture tree byte-identical after c-batch-2 scans" '[ "$before8" = "$after8" ]'

# --- 9) operator scratch fallback + scheduler guard (#1468, 2026-10-23) -----
# Unknown files directly under the state dir fall back to operator scratch
# (90 days); a file a scheduler names is kept at any age; an unreadable
# crontab keeps everything; ~/.nunchi keeps blocking.
old_stamp="$(date -d '-120 days' '+%Y%m%d%H%M' 2>/dev/null || date -v-120d '+%Y%m%d%H%M')"
for f in old-one-off.sh cron-watch.sh; do
  printf 'x' > "$CCC_STATE_DIR/$f"; chmod 600 "$CCC_STATE_DIR/$f"; touch -t "$old_stamp" "$CCC_STATE_DIR/$f"
done
printf 'x' > "$CCC_STATE_DIR/fresh-handover.md"; chmod 600 "$CCC_STATE_DIR/fresh-handover.md"
# Not owner-only (umask 022 default): kept, never planned (#1468 option 2).
printf 'x' > "$CCC_STATE_DIR/shared-notes.md"; chmod 644 "$CCC_STATE_DIR/shared-notes.md"
printf '*/5 * * * * bash ~/.claude/state/cron-watch.sh\n' > "$TMP/crontab.txt"
scratch_actions() { python3 -c 'import json,sys,os; d=json.load(sys.stdin); print("\n".join(os.path.basename(t["path"])+" "+t["action"] for t in d["targets"] if t["artifact"]=="state.operator_scratch" and t["present"])); print("guard "+d.get("scheduler_guard",{}).get("status","-")); print("blockers "+" ".join(os.path.basename(b["path"]) for b in d["blockers"]))'; }
# shellcheck disable=SC2034  # read via eval inside ok()
acts9="$(run prune-expired --json | scratch_actions)"
# ctime is now, so even a backdated mtime is within 90 days — the age gate
# is max(mtime, ctime); the Python fixtures cover expiry with a test clock.
ok "scratch: unknown state file planned as operator scratch (retain-until)" \
  'grep -q "^old-one-off.sh retain-until:" <<<"$acts9" && grep -q "^fresh-handover.md retain-until:" <<<"$acts9"'
ok "scratch: a 0644 scratch file is kept as not owner-only" \
  'grep -qx "shared-notes.md retain (not owner-only)" <<<"$acts9"'
ok "scratch: crontab-referenced script retained (scheduler-referenced)" \
  'grep -qx "cron-watch.sh retain (scheduler-referenced)" <<<"$acts9"'
ok "scratch: guard status ok with a readable crontab" 'grep -qx "guard ok" <<<"$acts9"'
ok "scratch: state-dir scratch never a blocker, nunchi orphan still is" \
  '! grep -q "^blockers.*\(old-one-off\|fresh-handover\|cron-watch\)" <<<"$acts9" && grep -q "^blockers.*mystery-orphan.bin" <<<"$acts9"'
printf '#!/bin/sh\necho denied >&2\nexit 2\n' > "$TMP/bin/crontab-broken"; chmod 700 "$TMP/bin/crontab-broken"
# shellcheck disable=SC2034  # read via eval inside ok()
acts9b="$(CCC_CRONTAB_CMD="$TMP/bin/crontab-broken" run prune-expired --json | scratch_actions)"
ok "scratch: unreadable crontab keeps every scratch file + reports why" \
  'grep -qx "guard unavailable" <<<"$acts9b" && grep -qx "old-one-off.sh retain (scheduler references unreadable)" <<<"$acts9b" && ! grep -q " delete$" <<<"$acts9b"'
# shellcheck disable=SC2034  # read via eval inside ok()
human9="$(CCC_CRONTAB_CMD="$TMP/bin/crontab-broken" run prune-expired)"
ok "scratch: human plan names the guard failure, never crontab text" \
  'grep -qF "scheduler guard: crontab: exit 2" <<<"$human9" && ! grep -qF "*/5" <<<"$human9" && ! grep -qF "bash ~/" <<<"$human9"'

echo "----"
echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
