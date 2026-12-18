#!/usr/bin/env bash
# Tests for ccc-skill-autosave.sh + install-skill-autosave-cron.sh — hermetic,
# no provider/network calls (claude is stubbed like in skill-review.test.sh).
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
AUTOSAVE="$HERE/ccc-skill-autosave.sh"
INSTALLER="$HERE/install-skill-autosave-cron.sh"
REVIEW="$HERE/../claude/hooks/skill-review.sh"
AUTOINSTALL="$HERE/../claude/hooks/skill-review/autoinstall.sh"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$HERE/../claude/hooks/lib/test-stub.sh"
# Fixtures supply every CCC_* input this suite needs; ambient harness variables
# from a live node must not reach them (#1023).
ccc_test_reset_hook_env
pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT

# Sandbox every fallback path. These scripts resolve their state dir from
# CCC_SKILL_REVIEW_STATE_DIR/CCC_CLAUDE_DIR/HOME; if a fixture forgets one, the
# fallback must land in TMP and never in the real node queue. A run of this
# suite once archived live drafts out of ~/.claude/state/pending-skills because
# an unset anchor fell through to the operator's home.
export HOME="$TMP/home"
export CCC_CLAUDE_DIR="$TMP/home/.claude"
# #2631: these cases pin the deterministic gates; the prescreen-verdict gate has its own section.
export CCC_SKILL_AUTOINSTALL_REQUIRE_PRESCREEN=0
# #2645: the routability gate needs a real installed-roots index; legacy suites run with it off.
export CCC_SKILL_GATE_ROUTABLE=0
mkdir -p "$CCC_CLAUDE_DIR/state" "$CCC_CLAUDE_DIR/skills"
chmod 700 "$CCC_CLAUDE_DIR/state" "$CCC_CLAUDE_DIR/skills"

ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }
# qgrep (SIGPIPE-safe piped grep -q, #3018) comes from claude/hooks/lib/test-stub.sh.

make_transcript() {
  local path="$1" turns="${2:-6}"
  mkdir -p "$(dirname "$path")"
  : > "$path"
  for i in $(seq 1 "$turns"); do
    printf '{"type":"user","message":{"content":"please automate recurring release checklist %s"}}\n' "$i" >> "$path"
    printf '{"type":"assistant","message":{"content":[{"type":"text","text":"step %s"},{"type":"tool_use","name":"Bash","input":{"command":"git status --short"}}]}}\n' "$i" >> "$path"
  done
}

# --- fixture: fake claude CLI (drafting model), fake scanner, fake crontab ---
mkdir -p "$TMP/bin"
cat > "$TMP/bin/claude" <<'SH'
#!/usr/bin/env bash
cat >/dev/null
cat <<'JSON'
{"skill_candidates":[{"name":"release-checklist","category":"ops","summary":"Capture the recurring release checklist.","reason":"Transcript repeats a release flow.","evidence_excerpt":"automate recurring release checklist","skill_md":"---\nname: release-checklist\ndescription: Use when capturing release checklist procedures.\n---\n\n# Release Checklist\n\n## When to Use\n- Recurring release verification.\n\n## Procedure\n1. Inspect git state.\n\n## Safety\n- No raw secrets.\n\n## Verification\n- Output recorded.\n"}]}
JSON
SH
chmod +x "$TMP/bin/claude"
PATH="$TMP/bin:$PATH"

SCAN="$TMP/scan.sh"
printf '#!/usr/bin/env bash\necho scanned > "$SCAN_TOUCH"\n' > "$SCAN"
chmod +x "$SCAN"

PROMOTER="$TMP/promoter.py"
cat > "$PROMOTER" <<'PY'
#!/usr/bin/env python3
import os
from pathlib import Path
import sys
args = " ".join(sys.argv[1:])
with Path(os.environ["PROMOTION_TOUCH"]).open("a", encoding="utf-8") as handle:
    handle.write(args + "\n")
# #1766: record whether the publisher edge secret reached this child — the
# presence flag only, never the value, so a leak in the fixture cannot become a
# leak in the suite output.
secret_touch = os.environ.get("PROMOTION_SECRET_TOUCH")
if secret_touch:
    state = "present" if os.environ.get("A2A_EDGE_SECRET") else "absent"
    with Path(secret_touch).open("a", encoding="utf-8") as handle:
        handle.write(args + " secret=" + state + "\n")
# #2239: record the values of named probe variables as seen by this child —
# fixture-only names, so the sourcing order (promotion env file < edge env <
# process env) can be asserted without ever echoing a real secret.
probe_touch = os.environ.get("PROMOTION_PROBE_TOUCH")
if probe_touch:
    names = os.environ.get("PROMOTION_PROBE_VARS", "").split()
    with Path(probe_touch).open("a", encoding="utf-8") as handle:
        handle.write(args + "".join(f" {n}={os.environ.get(n, '<unset>')}" for n in names) + "\n")
# #2203: a collect child can be told to fail with a given stdout and exit code.
if sys.argv[1:2] == ["collect"] and "PROMOTION_COLLECT_RC" in os.environ:
    sys.stdout.write(os.environ.get("PROMOTION_COLLECT_OUT", ""))
    sys.exit(int(os.environ["PROMOTION_COLLECT_RC"]))
# #2843: a run child can be handed a canned summary (file) and exit code.
if sys.argv[1:2] == ["run"] and "PROMOTION_RUN_OUT" in os.environ:
    sys.stdout.write(Path(os.environ["PROMOTION_RUN_OUT"]).read_text(encoding="utf-8"))
    sys.exit(int(os.environ.get("PROMOTION_RUN_RC", "0")))
print('{"ok":true}')
PY
chmod +x "$PROMOTER"

STATE="$TMP/state"
PROJECTS="$TMP/projects"
SPOOL="$TMP/spool"
TRANS="$PROJECTS/-root--work/bridge-sess-1.jsonl"
make_transcript "$TRANS" 6
mkdir -p "$STATE"

run_autosave() {
  CCC_STATE_DIR="$STATE" CLAUDE_PROJECTS_DIR="$PROJECTS" CCC_PUSH_SPOOL="$SPOOL" \
  CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" SCAN_TOUCH="$TMP/scan.touched" \
  CCC_SKILL_PROMOTION_CMD="$PROMOTER" PROMOTION_TOUCH="$TMP/promotion.touched" \
  CLAUDE_SKILLS_DIR="$TMP/skills" CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 \
  CCC_NODE=testnode bash "$AUTOSAVE" run
}

# --- 1) full sweep: scan + draft + ledger + spool notification ---------------
# Staging runs in a detached setsid child: it moves SKILL.md into place, then
# writes meta.json, appends the index row, and only then logs `staged id=`.
# Waiting for SKILL.md alone raced the index append on loaded runners (#2283
# flake: 0 index rows read). Wait for the post-append log line instead.
wait_staged() { # <state-dir>
  for _ in $(seq 1 80); do
    find "$1/pending-skills" -name SKILL.md 2>/dev/null | qgrep . \
      && grep -q "staged id=" "$1/skill-review.log" 2>/dev/null && return 0
    sleep 0.25
  done
  return 1
}
run_autosave; rc=$?
ok "autosave exits 0" '[ "$rc" = 0 ]'
ok "scanner invoked" '[ -f "$TMP/scan.touched" ]'
ok "active sweep invokes central promoter in live mode" 'grep -qx "run --lock-wait 120" "$TMP/promotion.touched"'
ok "#2283: sweep staging finished (staged id= logged after the index append)" 'wait_staged "$STATE"'
ok "draft staged from bridge transcript" 'find "$STATE/pending-skills" -name SKILL.md 2>/dev/null | qgrep .'
ok "draft not installed as live skill" '[ ! -e "$TMP/skills/release-checklist/SKILL.md" ]'
ok "ledger records session" 'grep -q "^bridge-sess-1	" "$STATE/skill-autosave.seen"'
ok "owner notification queued in spool" 'ls "$SPOOL"/*SkillAutosave*.json >/dev/null 2>&1'
ok "notification counts pending drafts" 'jq -r ".text" "$SPOOL"/*SkillAutosave*.json 2>/dev/null | qgrep "1건"'
ok "notification has dedup key" 'jq -r ".dedup" "$SPOOL"/*SkillAutosave*.json 2>/dev/null | qgrep "SkillAutosave:1"'

# --- 1a) #2283: the index is written (jq -n) and rebuilt by the sweep ---------
# Before #2283 the per-draft append emitted nothing (jq read a drained stdin),
# so index.jsonl was 0 bytes on every node. The sweep now also rebuilds the
# index, so the append itself is asserted in isolation first: drive
# skill-review.sh directly (no sweep, no rebuild) into a fresh state dir and
# require exactly one row, keyed by the draft directory, written by the
# staging site (a rebuilt row would carry `reindexed_at`). Dropping `-n` at
# the staging site makes these three fail; the sweep assertions below do not.
STATE_IDX="$TMP/state-idx"
mkdir -p "$STATE_IDX"
make_transcript "$PROJECTS/-root--idx/direct-sess-1.jsonl" 6
jq -nc --arg tp "$PROJECTS/-root--idx/direct-sess-1.jsonl" '{session_id:"direct-sess-1", transcript_path:$tp}' \
  | CCC_SKILL_REVIEW_STATE_DIR="$STATE_IDX" CLAUDE_SKILLS_DIR="$TMP/skills" bash "$REVIEW" manual >/dev/null 2>&1
ok "#2283: direct staging finished (staged id= logged after the index append)" 'wait_staged "$STATE_IDX"'
# shellcheck disable=SC2034  # read inside the ok() eval strings below
idx_direct_dir="$(find "$STATE_IDX/pending-skills" -mindepth 1 -maxdepth 1 -type d ! -name '.*' 2>/dev/null | head -1)"
ok "#2283: direct staging appends exactly one index row" \
  '[ -n "$idx_direct_dir" ] && [ "$(wc -l < "$STATE_IDX/pending-skills/index.jsonl" 2>/dev/null | tr -d "[:space:]")" = 1 ]'
ok "#2283: direct index row id equals the draft directory name" \
  'jq -r ".id" "$STATE_IDX/pending-skills/index.jsonl" 2>/dev/null | qgrep -x "$(basename "$idx_direct_dir")"'
ok "#2283: direct index row came from the staging site (status=pending, provider set, not a rebuild)" \
  'jq -e "select(.status == \"pending\" and (.provider // \"\") != \"\" and (has(\"reindexed_at\") | not))" "$STATE_IDX/pending-skills/index.jsonl" >/dev/null 2>&1'
ok "#2283 lifecycle: staging writes lifecycle=drafted to the index row and meta.json" \
  'jq -e "select(.lifecycle == \"drafted\")" "$STATE_IDX/pending-skills/index.jsonl" >/dev/null 2>&1 && jq -e ".lifecycle == \"drafted\" and .status == \"pending\"" "$idx_direct_dir/meta.json" >/dev/null 2>&1'

# Sweep path: one row per staged draft whose id is the draft directory name,
# and the rebuild step ran.
# shellcheck disable=SC2034  # read inside the ok() eval strings below
staged_dir="$(find "$STATE/pending-skills" -mindepth 1 -maxdepth 1 -type d ! -name '.*' 2>/dev/null | head -1)"
ok "#2283: index.jsonl is non-empty after staging" '[ -s "$STATE/pending-skills/index.jsonl" ]'
ok "#2283: index row id equals the draft directory name" \
  'jq -r ".id" "$STATE/pending-skills/index.jsonl" 2>/dev/null | qgrep -x "$(basename "$staged_dir")"'
ok "#2283: index row carries status=pending and a provider" \
  'jq -e "select(.status == \"pending\" and (.provider // \"\") != \"\")" "$STATE/pending-skills/index.jsonl" >/dev/null 2>&1'
ok "#2283: sweep logged the index rebuild" 'grep -q "^[0-9T:Z-]* reindex {\"status\":\"reindexed\"" "$STATE/skill-autosave.log"'

# Manual rebuild: a renamed (installed) draft, a prescreened one and an
# archived one are all represented; the previous index is kept as .bak.
IDX_INST="20260102-000000-sess-idx-installed-skill.installed-20260103000000"
mkdir -p "$STATE/pending-skills/$IDX_INST"
printf -- '---\nname: idx-installed-skill\ndescription: Use when testing reindex.\n---\n# x\n' > "$STATE/pending-skills/$IDX_INST/SKILL.md"
printf '{"name":"idx-installed-skill","staged_at":"2026-01-02T00:00:00Z","status":"pending","provider":"claude","session_id":"sess"}\n' > "$STATE/pending-skills/$IDX_INST/meta.json"
printf '{"verdict":"revise","status":"ok"}\n' > "$STATE/pending-skills/$IDX_INST/prescreen.json"
mkdir -p "$STATE/skill-autosave-archive/pending-90d-20260401"
printf '{"ts":"2026-04-01T00:00:00Z","node":"testnode","from":"%s","name":"20260101-000000-sess-idx-expired-skill","reason":"test expiry"}\n' "$STATE/pending-skills" \
  > "$STATE/skill-autosave-archive/pending-90d-20260401/manifest.jsonl"
# #2283 lifecycle: an owner-approved draft whose meta.json still says "drafted"
# (the manual approve writes meta.approved.json), a rejected one, and a pending
# one with only a prescreen verdict.
IDX_APPR="20260104-000000-sess-idx-approved-skill.approved-20260105000000"
IDX_REJ="20260106-000000-sess-idx-rejected-skill.rejected-20260107000000"
IDX_PRE="20260108-000000-sess-idx-prescreened-skill"
# #2373: an owner reject recorded before #2373 carries meta lifecycle
# verdict:reject; reindex must read it as archived:owner-rejected.
IDX_REJ_OLD="20260109-000000-sess-idx-rejected-old-skill.rejected-20260110000000"
# #2374: an owner `autosave apply` recorded before #2374 (meta lifecycle
# approved + installed_by owner-approved) and an autosave install recorded
# before #2374 (meta installed@<sha12>) are node-local installs.
IDX_APPLY_OLD="20260111-000000-sess-idx-applied-old-skill.approved-20260112000000"
IDX_INST_OLD="20260113-000000-sess-idx-installed-old-skill.installed-20260114000000"
for d in "$IDX_APPR" "$IDX_REJ" "$IDX_PRE" "$IDX_REJ_OLD" "$IDX_APPLY_OLD" "$IDX_INST_OLD"; do
  mkdir -p "$STATE/pending-skills/$d"
  printf -- '---\nname: x\ndescription: Use when testing reindex.\n---\n# x\n' > "$STATE/pending-skills/$d/SKILL.md"
  printf '{"name":"x","status":"pending","lifecycle":"drafted"}\n' > "$STATE/pending-skills/$d/meta.json"
done
printf '{"verdict":"approve","status":"ok"}\n' > "$STATE/pending-skills/$IDX_PRE/prescreen.json"
printf '{"name":"x","status":"rejected","lifecycle":"verdict:reject"}\n' > "$STATE/pending-skills/$IDX_REJ_OLD/meta.json"
printf '{"name":"x","status":"approved","lifecycle":"approved","installed_by":"owner-approved"}\n' > "$STATE/pending-skills/$IDX_APPLY_OLD/meta.json"
printf '{"name":"x","status":"installed","lifecycle":"installed@0123456789ab","installed_by":"autosave"}\n' > "$STATE/pending-skills/$IDX_INST_OLD/meta.json"
# shellcheck disable=SC2034  # read inside the ok() eval strings below
reindex_rc=0
# shellcheck disable=SC2034  # read inside the ok() eval strings below
reindex_out="$(CCC_STATE_DIR="$STATE" CCC_SKILL_REVIEW_CMD="$REVIEW" bash "$AUTOSAVE" reindex 2>/dev/null)" || reindex_rc=$?
ok "#2283: manual reindex exits 0 with a summary" '[ "$reindex_rc" = 0 ] && printf "%s" "$reindex_out" | jq -e ".status == \"reindexed\" and .installed == 2 and .archived == 1" >/dev/null'
ok "#2283: installed draft row has status=installed, id without the suffix and the prescreen verdict" \
  'jq -e "select(.dir == \"$IDX_INST\" and .status == \"installed\" and .id == \"20260102-000000-sess-idx-installed-skill\" and .prescreen == \"revise\")" "$STATE/pending-skills/index.jsonl" >/dev/null 2>&1'
ok "#2283: archived draft row has status=archived:pending-90d" \
  'jq -e "select(.status == \"archived:pending-90d\" and .id == \"20260101-000000-sess-idx-expired-skill\")" "$STATE/pending-skills/index.jsonl" >/dev/null 2>&1'
ok "#2283: previous non-empty index kept as .bak" 'ls "$STATE/pending-skills/index.jsonl.bak-"* >/dev/null 2>&1'
ok "#2283/#2374 lifecycle: installed row -> local-installed:auto, expired archive row -> archived:expired" \
  'jq -e "select(.dir == \"$IDX_INST\") | .lifecycle == \"local-installed:auto\"" "$STATE/pending-skills/index.jsonl" >/dev/null 2>&1 && jq -e "select(.id == \"20260101-000000-sess-idx-expired-skill\") | .lifecycle == \"archived:expired\"" "$STATE/pending-skills/index.jsonl" >/dev/null 2>&1'
ok "#2283 lifecycle: the directory suffix wins over a stale meta.json lifecycle" \
  'jq -e "select(.dir == \"$IDX_APPR\") | .lifecycle == \"local-installed:manual\"" "$STATE/pending-skills/index.jsonl" >/dev/null 2>&1 && jq -e "select(.dir == \"$IDX_REJ\") | .lifecycle == \"archived:owner-rejected\"" "$STATE/pending-skills/index.jsonl" >/dev/null 2>&1'
ok "#2373 lifecycle: a pre-#2373 owner reject (meta verdict:reject) -> archived:owner-rejected" \
  'jq -e "select(.dir == \"$IDX_REJ_OLD\") | .lifecycle == \"archived:owner-rejected\"" "$STATE/pending-skills/index.jsonl" >/dev/null 2>&1'
ok "#2374 lifecycle: a pre-#2374 owner apply (meta approved, installed_by=owner-approved) -> local-installed:owner" \
  'jq -e "select(.dir == \"$IDX_APPLY_OLD\") | .lifecycle == \"local-installed:owner\"" "$STATE/pending-skills/index.jsonl" >/dev/null 2>&1'
ok "#2374 lifecycle: a pre-#2374 autosave install (meta installed@<sha12>) -> local-installed:auto" \
  'jq -e "select(.dir == \"$IDX_INST_OLD\") | .lifecycle == \"local-installed:auto\"" "$STATE/pending-skills/index.jsonl" >/dev/null 2>&1'
ok "#2374 lifecycle: the node index never carries the P6/P7 approved/installed vocabulary" \
  '! jq -e "select((.lifecycle // \"\") as \$l | \$l == \"approved\" or \$l == \"installed\" or (\$l | startswith(\"approved:\") or startswith(\"installed@\")))" "$STATE/pending-skills/index.jsonl" >/dev/null 2>&1'
ok "#2373 lifecycle: the node index never carries the P6 verdict:* vocabulary" \
  '! jq -e "select((.lifecycle // \"\") | startswith(\"verdict:\"))" "$STATE/pending-skills/index.jsonl" >/dev/null 2>&1'
ok "#2283 lifecycle: a pending draft with a prescreen verdict -> prescreened:<verdict>" \
  'jq -e "select(.dir == \"$IDX_PRE\") | .lifecycle == \"prescreened:approve\"" "$STATE/pending-skills/index.jsonl" >/dev/null 2>&1'
ok "#2283: no temp file left behind" '! ls "$STATE/pending-skills/.index.jsonl."* >/dev/null 2>&1'
rm -rf "$STATE/pending-skills/$IDX_INST" "$STATE/pending-skills/$IDX_APPR" "$STATE/pending-skills/$IDX_REJ" "$STATE/pending-skills/$IDX_PRE" "$STATE/pending-skills/$IDX_REJ_OLD" "$STATE/pending-skills/$IDX_APPLY_OLD" "$STATE/pending-skills/$IDX_INST_OLD" "$STATE/skill-autosave-archive/pending-90d-20260401"

# --- 1b) #2184: the sweep expires a 90-day-old undecided draft, keeps the fresh one
OLD_DRAFT="20260101-000000-00000000-0000-0000-0000-000000000000-ancient-draft"
mkdir -p "$STATE/pending-skills/$OLD_DRAFT"
printf -- '---\nname: ancient\ndescription: Use when testing expiry.\n---\n# ancient\n' > "$STATE/pending-skills/$OLD_DRAFT/SKILL.md"
printf '{"name":"ancient","staged_at":"2026-01-01T00:00:00Z","status":"pending"}\n' > "$STATE/pending-skills/$OLD_DRAFT/meta.json"
CCC_SKILL_PENDING_EXPIRE_CMD="$HERE/../claude/hooks/skill-review/pending_expire.py" run_autosave
ok "#2184: sweep logs the expiry step" 'grep -q "pending-expire {" "$STATE/skill-autosave.log"'
ok "#2184: ancient draft left the queue" '[ ! -e "$STATE/pending-skills/$OLD_DRAFT" ]'
ok "#2184: ancient draft sits in the dated archive with a manifest row" \
  'ls -d "$STATE/skill-autosave-archive/pending-90d-"*/"$OLD_DRAFT"/SKILL.md >/dev/null 2>&1 && grep -q "\"name\": \"$OLD_DRAFT\"" "$STATE/skill-autosave-archive/pending-90d-"*/manifest.jsonl'
ok "#2184: fresh draft still pending" 'find "$STATE/pending-skills" -name SKILL.md 2>/dev/null | qgrep .'
ok "#2184: status shows the age profile" 'CCC_STATE_DIR="$STATE" CCC_SKILL_PENDING_EXPIRE_CMD="$HERE/../claude/hooks/skill-review/pending_expire.py" bash "$AUTOSAVE" status 2>&1 | grep "^pending expiry: days=90 undecided=1 " >/dev/null'
ok "#2184: dry-run entry point moves nothing and exits 0" \
  'CCC_STATE_DIR="$STATE" CCC_SKILL_PENDING_EXPIRE_CMD="$HERE/../claude/hooks/skill-review/pending_expire.py" bash "$AUTOSAVE" pending-expire --dry-run | jq -e ".status == \"clean\"" >/dev/null'
ok "#2184: pending-restore brings the draft back" \
  'CCC_STATE_DIR="$STATE" CCC_SKILL_PENDING_EXPIRE_CMD="$HERE/../claude/hooks/skill-review/pending_expire.py" bash "$AUTOSAVE" pending-restore "$OLD_DRAFT" | jq -e ".status == \"restored\"" >/dev/null && [ -f "$STATE/pending-skills/$OLD_DRAFT/SKILL.md" ]'
rm -rf "$STATE/pending-skills/$OLD_DRAFT"

# --- 2) rerun without transcript growth: no re-draft, no duplicate notify ----
# shellcheck disable=SC2034  # before_drafts is read via eval inside ok()
before_drafts="$(find "$STATE/pending-skills" -name SKILL.md 2>/dev/null | wc -l | tr -d '[:space:]')"
# shellcheck disable=SC2034  # before_spool is read via eval inside ok()
before_spool="$(ls "$SPOOL" 2>/dev/null | wc -l | tr -d '[:space:]')"
run_autosave
sleep 1
# shellcheck disable=SC2034  # after_drafts is read via eval inside ok()
after_drafts="$(find "$STATE/pending-skills" -name SKILL.md 2>/dev/null | wc -l | tr -d '[:space:]')"
# shellcheck disable=SC2034  # after_spool is read via eval inside ok()
after_spool="$(ls "$SPOOL" 2>/dev/null | wc -l | tr -d '[:space:]')"
ok "unchanged transcript not re-drafted" '[ "$after_drafts" = "$before_drafts" ]'
ok "no duplicate notification for same pending count" '[ "$after_spool" = "$before_spool" ]'

# --- 2a) #2642: a session the SessionEnd hook drafted is not drafted again ---
# The hook writes the same `<sid>\t<ts>\t<size>` row this sweep reads, so a
# transcript reviewed at session end is skipped here unless it regrows 16 KiB.
HOOK_TRANS="$PROJECTS/-root--work/hook-sess-2.jsonl"
make_transcript "$HOOK_TRANS" 6
jq -nc --arg sid hook-sess-2 --arg tp "$HOOK_TRANS" '{session_id:$sid, transcript_path:$tp, cwd:"/root/work"}' \
  | CCC_SKILL_REVIEW_STATE_DIR="$STATE" CLAUDE_SKILLS_DIR="$TMP/skills" CCC_SKILL_REVIEW_COOLDOWN_SECONDS=0 \
    bash "$REVIEW" sessionend >/dev/null 2>&1
for _ in $(seq 1 40); do
  grep -q "ledger recorded session=hook-sess-2" "$STATE/skill-review.log" 2>/dev/null && break
  sleep 0.1
done
ok "#2642 hook run left a ledger row the sweep reads" \
  'awk -F"\t" "\$1==\"hook-sess-2\" && \$3+0>0 {f=1} END {exit !f}" "$STATE/skill-autosave.seen"'
# shellcheck disable=SC2034  # read via eval inside ok()
hook_drafts_before="$(find "$STATE/pending-skills" -name SKILL.md 2>/dev/null | wc -l | tr -d '[:space:]')"
run_autosave
sleep 1
# shellcheck disable=SC2034  # read via eval inside ok()
hook_drafts_after="$(find "$STATE/pending-skills" -name SKILL.md 2>/dev/null | wc -l | tr -d '[:space:]')"
ok "#2642 sweep does not re-draft the hook-drafted session" \
  '! grep -q "review ok session=hook-sess-2" "$STATE/skill-autosave.log" && [ "$hook_drafts_after" = "$hook_drafts_before" ]'

# --- 3) off-switch skips everything ------------------------------------------
touch "$STATE/skill-autosave.disabled"
rm -f "$TMP/scan.touched"
run_autosave
ok "off-switch skips scan" '[ ! -f "$TMP/scan.touched" ]'
rm -f "$STATE/skill-autosave.disabled"

# --- 4) status mode is read-only ----------------------------------------------
out="$(CCC_STATE_DIR="$STATE" bash "$AUTOSAVE" status 2>&1)"
ok "status reports pending count" 'printf "%s" "$out" | qgrep "pending skill drafts:"'

# --- 5) auto mode (#355): sweep drives machine gate + unattended install -------
STATE2="$TMP/state2"; SPOOL2="$TMP/spool2"
# shellcheck disable=SC2034  # SKILLS2 is read via eval inside ok()
SKILLS2="$TMP/skills2"
PROJECTS2="$TMP/projects2"
make_transcript "$PROJECTS2/-root--work/bridge-sess-2.jsonl" 6
mkdir -p "$STATE2"
chmod 700 "$STATE2"
CCC_STATE_DIR="$STATE2" CLAUDE_PROJECTS_DIR="$PROJECTS2" CCC_PUSH_SPOOL="$SPOOL2" \
  CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" SCAN_TOUCH="$TMP/scan2.touched" \
  CLAUDE_SKILLS_DIR="$TMP/skills2" CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 \
  CCC_SKILL_AUTOINSTALL_CMD="$AUTOINSTALL" CCC_SKILL_AUTOSAVE_MODE=auto \
  CCC_NODE=testnode bash "$AUTOSAVE" run
ok "auto mode installs the drafted skill unattended" '[ -f "$SKILLS2/release-checklist/SKILL.md" ]'
# Both layers may legitimately win the install: the sweep's own autoinstall
# pass (trigger=sweep) or the staging pipeline it spawned (trigger=hook-manual).
ok "auto mode records installed-by=autosave ledger" 'jq -e "select(.event==\"install\") | .installed_by == \"autosave\" and (.trigger == \"sweep\" or .trigger == \"hook-manual\")" "$STATE2/skill-autosave-install.jsonl" >/dev/null'
ok "auto mode queues post-hoc install notice" 'ls "$SPOOL2"/*SkillAutoInstall*.json >/dev/null 2>&1'
ok "auto mode suppresses the approval reminder" '! ls "$SPOOL2"/*SkillAutosave-*.json >/dev/null 2>&1'
ok "installed draft archived out of pending queue" 'ls -d "$STATE2/pending-skills/"*.installed-* >/dev/null 2>&1'
out="$(CCC_STATE_DIR="$STATE2" bash "$AUTOSAVE" status 2>&1)"
ok "status reports mode" 'printf "%s" "$out" | qgrep "^mode: approve"'
out="$(CCC_STATE_DIR="$STATE2" CCC_SKILL_AUTOSAVE_MODE=auto bash "$AUTOSAVE" status 2>&1)"
ok "status reflects auto mode from env" 'printf "%s" "$out" | qgrep "^mode: auto"'

# --- 6) cron installer: dry-run default, idempotent marker line ---------------
CRONFILE="$TMP/crontab.txt"
: > "$CRONFILE"
cat > "$TMP/bin/fakecrontab" <<SH
#!/usr/bin/env bash
if [ "\${1:-}" = "-l" ]; then cat "$CRONFILE"; exit 0; fi
if [ "\${1:-}" = "-" ]; then cat > "$CRONFILE"; exit 0; fi
exit 2
SH
chmod +x "$TMP/bin/fakecrontab"

out="$(CCC_CRONTAB_CMD="$TMP/bin/fakecrontab" CCC_CLAUDE_DIR="$TMP/claude" bash "$INSTALLER" 2>&1)"; rc=$?
ok "installer dry-run exits 0" '[ "$rc" = 0 ]'
ok "installer dry-run does not write crontab" '! grep -q skill-autosave "$CRONFILE"'
ok "installer dry-run previews entry" 'printf "%s" "$out" | qgrep "ccc-node:skill-autosave"'

CCC_CRONTAB_CMD="$TMP/bin/fakecrontab" CCC_CLAUDE_DIR="$TMP/claude" bash "$INSTALLER" --apply >/dev/null 2>&1
ok "installer --apply writes marker line" 'grep -q "ccc-node:skill-autosave" "$CRONFILE"'
CCC_CRONTAB_CMD="$TMP/bin/fakecrontab" CCC_CLAUDE_DIR="$TMP/claude" bash "$INSTALLER" --apply >/dev/null 2>&1
ok "installer is idempotent (single line)" '[ "$(grep -c "ccc-node:skill-autosave" "$CRONFILE")" = 1 ]'
CCC_CRONTAB_CMD="$TMP/bin/fakecrontab" CCC_CLAUDE_DIR="$TMP/claude" bash "$INSTALLER" --remove --apply >/dev/null 2>&1
ok "installer --remove clears entry" '! grep -q "ccc-node:skill-autosave" "$CRONFILE"'

# --- 7) fleet autonomy guard (#386): kill halts the whole sweep ---------------
# kill must stop everything BEFORE the deterministic scan runs — no scan, no
# drafting LLM call, no pending-draft staging — while dry-run/active proceed so
# drafts still stage for human review (the install layer self-guards).
STATE3="$TMP/state3"; PROJECTS3="$TMP/projects3"; SPOOL3="$TMP/spool3"
make_transcript "$PROJECTS3/-root--work/bridge-sess-3.jsonl" 6
mkdir -p "$STATE3"
run_autosave3() {
  CCC_STATE_DIR="$STATE3" CLAUDE_PROJECTS_DIR="$PROJECTS3" CCC_PUSH_SPOOL="$SPOOL3" \
  CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" SCAN_TOUCH="$TMP/scan3.touched" \
  CCC_SKILL_PROMOTION_CMD="$PROMOTER" PROMOTION_TOUCH="$TMP/promotion3.touched" \
  CLAUDE_SKILLS_DIR="$TMP/skills3" CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 \
  CCC_NODE=testnode "$@" bash "$AUTOSAVE" run
}

# 7a) kill via env var
rm -f "$TMP/scan3.touched"
rm -f "$TMP/promotion3.touched"
run_autosave3 env CCC_AUTONOMY=kill
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "autonomy=kill exits 0" '[ "$rc" = 0 ]'
ok "autonomy=kill skips scan" '[ ! -f "$TMP/scan3.touched" ]'
ok "autonomy=kill skips central promoter" '[ ! -f "$TMP/promotion3.touched" ]'
ok "autonomy=kill stages no draft" '! find "$STATE3/pending-skills" -name SKILL.md 2>/dev/null | qgrep .'
ok "autonomy=kill logs reason" 'grep -q "reason=autonomy-kill" "$STATE3/skill-autosave.log"'
ok "autonomy=kill records to shared fleet ledger" 'grep -q "\"layer\":\"skill-autosave\"" "$STATE3/autonomy-ledger.jsonl" && grep -q "\"state\":\"kill\"" "$STATE3/autonomy-ledger.jsonl"'

# 7b) kill via state file
rm -f "$TMP/scan3.touched"
touch "$STATE3/autonomy.kill"
run_autosave3
ok "autonomy.kill file skips scan" '[ ! -f "$TMP/scan3.touched" ]'
rm -f "$STATE3/autonomy.kill"

# 7c) dry-run does NOT halt the sweep (drafting/human-gate path still runs)
rm -f "$TMP/scan3.touched"
rm -f "$TMP/promotion3.touched"
run_autosave3 env CCC_AUTONOMY=dry-run
ok "autonomy=dry-run still runs the sweep (scan invoked)" '[ -f "$TMP/scan3.touched" ]'
ok "autonomy=dry-run previews central promotion" 'grep -qx "run --dry-run" "$TMP/promotion3.touched"'

# 7d) status surfaces the autonomy state
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(CCC_STATE_DIR="$STATE3" CCC_AUTONOMY=kill bash "$AUTOSAVE" status 2>&1)"
ok "status reflects autonomy=kill" 'printf "%s" "$out" | qgrep "^autonomy: kill"'

# --- 8) codex drafting branch (#1353, opt-in, default off) -------------------
# Rollouts are projected by the REAL codex-rollout-normalize.py (no stub — the
# mapping is the contract), then dispatched through the SAME real skill-review.sh
# with CCC_SKILL_PROVIDER=codex and the normalized tree as CLAUDE_PROJECTS_DIR.
CODEX_HOME4="$TMP/codex"
CODEX_SESS="$CODEX_HOME4/sessions/2026/08/31"
mkdir -p "$CODEX_SESS"
cat > "$CODEX_SESS/rollout-2026-08-31T09-00-00-aaaa-bbbb.jsonl" <<'EOF'
{"timestamp":"2026-08-31T00:00:00Z","type":"session_meta","payload":{"session_id":"codexsess-1","cwd":"/root/app","originator":"codex_cli"}}
{"timestamp":"2026-08-31T00:00:01Z","type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"deployment health check please"}]}}
{"timestamp":"2026-08-31T00:00:02Z","type":"response_item","payload":{"type":"message","role":"assistant","content":[{"type":"output_text","text":"checking service status"}]}}
{"timestamp":"2026-08-31T00:00:03Z","type":"response_item","payload":{"type":"function_call","name":"shell","arguments":"{\"command\":[\"bash\",\"-lc\",\"systemctl status app --no-pager\"]}"}}
{"timestamp":"2026-08-31T00:00:04Z","type":"response_item","payload":{"type":"message","role":"assistant","content":[{"type":"output_text","text":"service is active"}]}}
EOF
cat > "$CODEX_SESS/rollout-2026-08-31T09-05-00-cccc-dddd.jsonl" <<'EOF'
{"timestamp":"2026-08-31T00:05:00Z","type":"session_meta","payload":{"session_id":"machinesess-1","cwd":"/root/app","originator":"codex_exec"}}
{"timestamp":"2026-08-31T00:05:01Z","type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"machine driven run"}]}}
EOF

STATE4="$TMP/state4"; PROJECTS4="$TMP/projects4"; SPOOL4="$TMP/spool4"
mkdir -p "$STATE4" "$PROJECTS4"
chmod 700 "$STATE4"

# 8a) default OFF: the sessions tree is not even walked.
run4() {
  env CCC_STATE_DIR="$STATE4" CLAUDE_PROJECTS_DIR="$PROJECTS4" CCC_PUSH_SPOOL="$SPOOL4" \
    CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" \
    CCC_SKILL_PROMOTION_CMD="$PROMOTER" PROMOTION_TOUCH="$TMP/promotion4.touched" \
    CCC_SKILL_CODEX_NORMALIZE_CMD="$HERE/codex-rollout-normalize.py" \
    CODEX_HOME="$CODEX_HOME4" CLAUDE_SKILLS_DIR="$TMP/skills4" \
    CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 CCC_NODE=testnode \
    bash "$AUTOSAVE" run
}
run4
ok "codex branch default off logs not-enabled" 'grep -q "codex skipped reason=not-enabled" "$STATE4/skill-autosave.log"'
ok "default off walks no sessions (no normalized tree)" '[ ! -d "$STATE4/codex-normalized" ]'

# 8b) opt-in via state file: projection + dispatch + shared-state ledger.
printf '1\n' > "$STATE4/skill-autosave.codex-drafting"
run4
# shellcheck disable=SC2034  # proj4 is read via eval inside ok()
proj4="$STATE4/codex-normalized/-root-app/codexsess-1.jsonl"
ok "opt-in projects the rollout into the branch-local tree" '[ -f "$proj4" ]'
ok "projection lands in the Claude shape (Bash tool_use)" \
  'grep -q "\"type\": \"tool_use\", \"name\": \"Bash\"" "$proj4"'
excluded_ledgered=0
while IFS=$'\t' read -r key _rest; do
  # shellcheck disable=SC2034  # excluded_ledgered is read via eval inside ok()
  [ "$key" = "rollout-2026-08-31T09-05-00-cccc-dddd" ] && excluded_ledgered=1
done < "$STATE4/skill-autosave.codex-seen"
ok "codex_exec session excluded and ledgered" \
  'grep -q "codex excluded session=rollout-2026-08-31T09-05-00-cccc-dddd reason=codex_exec" "$STATE4/skill-autosave.log" && [ "$excluded_ledgered" = 1 ]'
ok "excluded session produced no normalized file" '[ ! -e "$STATE4/codex-normalized/-root-app/machinesess-1.jsonl" ]'
ok "codex dispatch through real skill-review logged ok" 'grep -q "codex review ok session=rollout-2026-08-31T09-00-00-aaaa-bbbb" "$STATE4/skill-autosave.log"'
drafted_ledgered=0
while IFS=$'\t' read -r key _rest; do
  # shellcheck disable=SC2034  # drafted_ledgered is read via eval inside ok()
  [ "$key" = "rollout-2026-08-31T09-00-00-aaaa-bbbb" ] && drafted_ledgered=1
done < "$STATE4/skill-autosave.codex-seen"
ok "codex sweep summary counted one draft" \
  '[ "$drafted_ledgered" = 1 ]'

# 8c) rerun without growth: regrowth ledger prevents re-normalization/re-draft.
# shellcheck disable=SC2034  # log_before is read via eval inside ok()
log_before="$(grep -c "codex review ok" "$STATE4/skill-autosave.log")"
run4
# shellcheck disable=SC2034  # log_after is read via eval inside ok()
log_after="$(grep -c "codex review ok" "$STATE4/skill-autosave.log")"
ok "unchanged rollout not re-drafted" '[ "$log_after" = "$log_before" ]'

# 8d) opt-in on a node without codex sessions is a clean no-op.
STATE5="$TMP/state5"; mkdir -p "$STATE5"; chmod 700 "$STATE5"
printf '1\n' > "$STATE5/skill-autosave.codex-drafting"
env CCC_STATE_DIR="$STATE5" CLAUDE_PROJECTS_DIR="$TMP/projects5" CCC_PUSH_SPOOL="$TMP/spool5" \
  CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" \
  CCC_SKILL_PROMOTION_CMD="$PROMOTER" PROMOTION_TOUCH="$TMP/promotion5.touched" \
  CCC_SKILL_CODEX_NORMALIZE_CMD="$HERE/codex-rollout-normalize.py" \
  CODEX_HOME="$TMP/no-codex-home" CLAUDE_SKILLS_DIR="$TMP/skills5" \
  CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 CCC_NODE=testnode bash "$AUTOSAVE" run
ok "missing sessions tree is a clean skip" 'grep -q "codex skipped reason=no-sessions-tree" "$STATE5/skill-autosave.log"'

# 8d) opt-in on a node without codex sessions is a clean no-op.
STATE5="$TMP/state5"; mkdir -p "$STATE5"; chmod 700 "$STATE5"
printf '1\n' > "$STATE5/skill-autosave.codex-drafting"
env CCC_STATE_DIR="$STATE5" CLAUDE_PROJECTS_DIR="$TMP/projects5" CCC_PUSH_SPOOL="$TMP/spool5" \
  CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" \
  CCC_SKILL_PROMOTION_CMD="$PROMOTER" PROMOTION_TOUCH="$TMP/promotion5.touched" \
  CCC_SKILL_CODEX_NORMALIZE_CMD="$HERE/codex-rollout-normalize.py" \
  CODEX_HOME="$TMP/no-codex-home" CLAUDE_SKILLS_DIR="$TMP/skills5" \
  CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 CCC_NODE=testnode bash "$AUTOSAVE" run
ok "missing sessions tree is a clean skip" 'grep -q "codex skipped reason=no-sessions-tree" "$STATE5/skill-autosave.log"'

# --- 9) piri drafting branch (opt-in, default off; mirrors the codex branch) --
# Sessions are projected by the REAL piri-session-normalize.py (no stub — the
# mapping is the contract), then dispatched through the SAME real skill-review.sh
# with CCC_SKILL_PROVIDER=piri and the normalized tree as CLAUDE_PROJECTS_DIR.
PIRI_HOME4="$TMP/piri-agent"
PIRI_SESS="$PIRI_HOME4/sessions/-home-gongmyoung--"
mkdir -p "$PIRI_SESS"
cat > "$PIRI_SESS/2026-09-05T09-00-00-1111-2222.jsonl" <<'EOF'
{"type":"session","version":3,"id":"pirisess-1","timestamp":"2026-09-05T09:00:00.000Z","cwd":"/home/gongmyoung"}
{"type":"message","id":"u1","timestamp":"2026-09-05T09:00:01.000Z","message":{"role":"user","content":[{"type":"text","text":"백업 상태 확인해줘"}]}}
{"type":"message","id":"a1","timestamp":"2026-09-05T09:00:02.000Z","message":{"role":"assistant","content":[{"type":"thinking","text":"noise"}]}}
{"type":"message","id":"a2","timestamp":"2026-09-05T09:00:03.000Z","message":{"role":"assistant","content":[{"type":"toolCall","id":"c1","name":"bash","arguments":{"command":"ls -la /var/backups | head"}}]}}
{"type":"message","id":"a3","timestamp":"2026-09-05T09:00:04.000Z","message":{"role":"assistant","content":[{"type":"text","text":"백업 정상입니다"}]}}
{"type":"message","id":"a4","timestamp":"2026-09-05T09:00:05.000Z","message":{"role":"assistant","content":[{"type":"text","text":"검증 결과를 기록했습니다"}]}}
EOF
# (a4 lifts the projection to MIN_TURNS=4: since #1932 a shorter session is
# a no-budget "not-reviewable" skip, not a "review ok" dispatch.)

run9() {
  env CCC_STATE_DIR="$STATE9" CLAUDE_PROJECTS_DIR="$PROJECTS9" CCC_PUSH_SPOOL="$SPOOL9" \
    CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" \
    CCC_SKILL_PROMOTION_CMD="$PROMOTER" PROMOTION_TOUCH="$TMP/promotion9.touched" \
    CCC_SKILL_PIRI_NORMALIZE_CMD="$HERE/piri-session-normalize.py" \
    PIRI_CODING_AGENT_DIR="$PIRI_HOME4" CLAUDE_SKILLS_DIR="$TMP/skills9" \
    CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 CCC_NODE=testnode \
    bash "$AUTOSAVE" run
}
STATE9="$TMP/state9"; PROJECTS9="$TMP/projects9"; SPOOL9="$TMP/spool9"
mkdir -p "$STATE9" "$PROJECTS9"
chmod 700 "$STATE9"

# 9a) default OFF: the sessions tree is not even walked.
run9
ok "piri branch default off logs not-enabled" 'grep -q "piri skipped reason=not-enabled" "$STATE9/skill-autosave.log"'
ok "default off walks no piri sessions (no normalized tree)" '[ ! -d "$STATE9/piri-normalized" ]'
# #1867: an absent opt-in with recent piri sessions is the lost-cron-baking
# signature (a piri node saw nine days of routine "not-enabled" skips), so it is surfaced
# as a WARN line instead of blending into the ordinary skip.
ok "#1867: absent piri opt-in with recent sessions is hinted on the skip line" \
  'grep -q "piri skipped reason=not-enabled recent_sessions=yes" "$STATE9/skill-autosave.log"'
ok "#1867: absent piri opt-in with recent sessions logs WARN lanes-not-enabled" \
  'grep -qE "WARN lanes-not-enabled lanes=([a-z]+,)*piri(,|[[:space:]])" "$STATE9/skill-autosave.log"'
# An explicit CCC_SKILL_PIRI_DRAFTING=0 is a deliberate opt-out: no WARN.
mv "$STATE9/skill-autosave.log" "$STATE9/skill-autosave.log.9a"
CCC_SKILL_PIRI_DRAFTING=0 run9
ok "#1867: explicit piri opt-out keeps the plain skip line" \
  'grep -q "piri skipped reason=not-enabled$" "$STATE9/skill-autosave.log"'
ok "#1867: explicit piri opt-out raises no WARN" '! grep -q "WARN lanes-not-enabled" "$STATE9/skill-autosave.log"'

# 9b) opt-in via state file: projection + dispatch + shared-state ledger.
printf '1\n' > "$STATE9/skill-autosave.piri-drafting"
run9
# shellcheck disable=SC2034  # proj9 is read via eval inside ok()
proj9="$STATE9/piri-normalized/-home-gongmyoung/pirisess-1.jsonl"
ok "opt-in projects the piri session into the branch-local tree" '[ -f "$proj9" ]'
ok "projection lands in the Claude shape (Bash tool_use)" \
  'grep -q "\"type\": \"tool_use\", \"name\": \"Bash\"" "$proj9" && grep -q "ls -la /var/backups" "$proj9"'
ok "thinking noise is not projected" '! grep -q "noise" "$proj9"'
ok "piri dispatch through real skill-review logged ok" 'grep -q "piri review ok session=2026-09-05T09-00-00-1111-2222" "$STATE9/skill-autosave.log"'
piri_ledgered=0
while IFS=$'\t' read -r key _rest; do
  # shellcheck disable=SC2034  # piri_ledgered is read via eval inside ok()
  [ "$key" = "2026-09-05T09-00-00-1111-2222" ] && piri_ledgered=1
done < "$STATE9/skill-autosave.piri-seen"
ok "piri sweep summary counted one draft" '[ "$piri_ledgered" = 1 ]'
# #1652: the sweep summary must count piri drafts so the settle window (and the
# notification step) sees a piri-only run as draft-bearing.
ok "sweep summary logs piri_drafted" 'grep -q "sweep done drafted_sessions=0 codex_drafted=0 piri_drafted=1" "$STATE9/skill-autosave.log"'

# 9c) rerun without growth: regrowth ledger prevents re-normalization/re-draft.
# shellcheck disable=SC2034  # log_before9 is read via eval inside ok()
log_before9="$(grep -c "piri review ok" "$STATE9/skill-autosave.log")"
run9
# shellcheck disable=SC2034  # log_after9 is read via eval inside ok()
log_after9="$(grep -c "piri review ok" "$STATE9/skill-autosave.log")"
ok "unchanged piri session not re-drafted" '[ "$log_after9" = "$log_before9" ]'

# --- 10) danso drafting branch (opt-in, #1660; mirrors the piri branch) ------
# Journal tree: <CCC_DANSO_STATE_DIR>/{journals,chatgpt-journals,glm-journals}
# [-audience/<scope>]/<uuid>.jsonl. A Pi-v3-compatible fixture (plus the danso
# custom operation row) is projected by the REAL piri-session-normalize.py and
# dispatched through skill-review.sh with CCC_SKILL_PROVIDER=danso.
DANSO_STATE_FIX="$TMP/danso-state-fixture"
JROOT="$DANSO_STATE_FIX/journals-audience/private-b3362e2106be28b2f3221f38d9624b84"
mkdir -p "$JROOT" && chmod 700 "$JROOT"
cat > "$JROOT/1e0a9d2e-0000-4000-8000-000000000001.jsonl" <<'EOF'
{"type":"session","version":3,"id":"dansosess-1","timestamp":"2026-09-11T08:00:00.000Z","cwd":"/home/gongmyoung"}
{"type":"custom","customType":"danso.operation.v1","payload":{"op":"checkpoint"}}
{"type":"message","id":"u1","timestamp":"2026-09-11T08:00:01.000Z","message":{"role":"user","content":[{"type":"text","text":"매일 백업 검증 절차를 밟아줘"}]}}
{"type":"message","id":"a1","timestamp":"2026-09-11T08:00:02.000Z","message":{"role":"assistant","content":[{"type":"thinking","text":"noise"}]}}
{"type":"message","id":"a2","timestamp":"2026-09-11T08:00:03.000Z","message":{"role":"assistant","content":[{"type":"toolCall","id":"c1","name":"bash","arguments":{"command":"ls -la /var/backups | head"}}]}}
{"type":"message","id":"a3","timestamp":"2026-09-11T08:00:04.000Z","message":{"role":"assistant","content":[{"type":"text","text":"백업 정상입니다"}]}}
{"type":"message","id":"a4","timestamp":"2026-09-11T08:00:05.000Z","message":{"role":"assistant","content":[{"type":"text","text":"검증 결과를 기록했습니다"}]}}
EOF
run10() {
  # Pin the settle window like every other fixture: without it the sweep falls
  # back to the 90 s production default, and the three draft-bearing reruns
  # whose pending count never changes (regrowth/duplicate cases) each waited
  # the full 90 s — ~270 s of a ~350 s suite, the slowest harness shard in CI.
  env CCC_STATE_DIR="$STATE_DANSO" CLAUDE_PROJECTS_DIR="$PROJECTS_DANSO" CCC_PUSH_SPOOL="$SPOOL_DANSO" \
    CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" \
    CCC_SKILL_PROMOTION_CMD="$PROMOTER" PROMOTION_TOUCH="$TMP/promotion10.touched" \
    CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 \
    CCC_NODE=testnode CCC_DANSO_STATE_DIR="$DANSO_STATE_FIX" \
    bash "$AUTOSAVE" run
}
STATE_DANSO="$TMP/state-danso10"; PROJECTS_DANSO="$TMP/projects10d"; SPOOL_DANSO="$TMP/spool10d"
mkdir -p "$STATE_DANSO" "$PROJECTS_DANSO"
chmod 700 "$STATE_DANSO"

# 10a) default OFF.
run10
ok "danso branch default off logs not-enabled" 'grep -q "danso skipped reason=not-enabled" "$STATE_DANSO/skill-autosave.log"'
ok "default off walks no danso journals (no normalized tree)" '[ ! -d "$STATE_DANSO/danso-normalized" ]'

# 10b) opt-in via state file: projection + dispatch with provider=danso.
printf '1\n' > "$STATE_DANSO/skill-autosave.danso-drafting"
run10
ok "opt-in projects the danso journal into the branch-local tree" \
  '[ -f "$STATE_DANSO/danso-normalized/journals-audience-private-b3362e2106be28b2f3221f38d9624b84/dansosess-1.jsonl" ]'
ok "danso custom operation rows are not projected" \
  '! grep -q "danso.operation" "$STATE_DANSO/danso-normalized/journals-audience-private-b3362e2106be28b2f3221f38d9624b84/dansosess-1.jsonl"'
ok "danso dispatch through real skill-review logged ok" \
  'grep -q "danso review ok session=1e0a9d2e-0000-4000-8000-000000000001" "$STATE_DANSO/skill-autosave.log"'
ok "sweep summary logs danso_drafted" \
  'grep -q "sweep done drafted_sessions=0 codex_drafted=0 piri_drafted=0 danso_drafted=1" "$STATE_DANSO/skill-autosave.log"'
# shellcheck disable=SC2034  # read via eval inside ok()
danso_meta="$(find "$STATE_DANSO/pending-skills" -name meta.json 2>/dev/null | head -1)"
ok "danso pending draft meta records provider=danso" \
  '[ -n "$danso_meta" ] && jq -e ".provider == \"danso\"" >/dev/null "$danso_meta"'

# 10c) no CCC_DANSO_STATE_DIR is a clean skip.
rm -rf "$STATE_DANSO/danso-normalized" "$STATE_DANSO/skill-autosave.danso-seen"
: > "$STATE_DANSO/skill-autosave.log"
env CCC_STATE_DIR="$STATE_DANSO" CLAUDE_PROJECTS_DIR="$PROJECTS_DANSO" CCC_PUSH_SPOOL="$SPOOL_DANSO" \
  CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" \
  CCC_SKILL_PROMOTION_CMD="$PROMOTER" CCC_NODE=testnode \
  CCC_SKILL_DANSO_DRAFTING=1 bash "$AUTOSAVE" run
ok "opt-in without CCC_DANSO_STATE_DIR logs no-state-dir" \
  'grep -q "danso skipped reason=no-state-dir" "$STATE_DANSO/skill-autosave.log"'

# 10d) regrowth ledger prevents re-drafting an unchanged journal.
run10
# shellcheck disable=SC2034  # read via eval inside ok()
before10="$(grep -c "danso review ok" "$STATE_DANSO/skill-autosave.log")"
run10
# shellcheck disable=SC2034  # read via eval inside ok()
after10="$(grep -c "danso review ok" "$STATE_DANSO/skill-autosave.log")"
ok "unchanged danso journal not re-drafted" '[ "$after10" = "$before10" ]'

# Extra channel root with the same journal UUID must not collide with primary.
DANSO_EXTRA="$DANSO_STATE_FIX/matrix"
mkdir -p "$DANSO_EXTRA/journals"
cp "$JROOT/1e0a9d2e-0000-4000-8000-000000000001.jsonl" "$DANSO_EXTRA/journals/1e0a9d2e-0000-4000-8000-000000000001.jsonl"
CCC_SKILL_DANSO_ADDITIONAL_STATE_DIRS="$DANSO_EXTRA:$DANSO_STATE_FIX" run10
ok "second channel same UUID is independently ledgered" '[ "$(wc -l < "$STATE_DANSO/skill-autosave.danso-seen")" = 2 ]'
# shellcheck disable=SC2034  # used by the eval-based assertion
extra_count="$(grep -c "danso review ok" "$STATE_DANSO/skill-autosave.log")"
CCC_SKILL_DANSO_ADDITIONAL_STATE_DIRS="$DANSO_EXTRA:$DANSO_STATE_FIX" run10
ok "channel rerun and duplicate root do not redraft" '[ "$(grep -c "danso review ok" "$STATE_DANSO/skill-autosave.log")" = "$extra_count" ]'
# Existing shared budget applies across both roots.
rm "$STATE_DANSO/skill-autosave.danso-seen"
CCC_SKILL_DANSO_ADDITIONAL_STATE_DIRS="$DANSO_EXTRA" CCC_SKILL_AUTOSAVE_TOTAL_MAX_SESSIONS=1 run10
ok "channel roots share the total budget" '[ "$(wc -l < "$STATE_DANSO/skill-autosave.danso-seen")" = 1 ]'

# 9d) opt-in on a node without piri sessions is a clean no-op.
STATE10="$TMP/state10"; mkdir -p "$STATE10"; chmod 700 "$STATE10"
printf '1\n' > "$STATE10/skill-autosave.piri-drafting"
env CCC_STATE_DIR="$STATE10" CLAUDE_PROJECTS_DIR="$TMP/projects10" CCC_PUSH_SPOOL="$TMP/spool10" \
  CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" \
  CCC_SKILL_PROMOTION_CMD="$PROMOTER" PROMOTION_TOUCH="$TMP/promotion10.touched" \
  CCC_SKILL_PIRI_NORMALIZE_CMD="$HERE/piri-session-normalize.py" \
  PIRI_CODING_AGENT_DIR="$TMP/no-piri-home" CLAUDE_SKILLS_DIR="$TMP/skills10" \
  CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 CCC_NODE=testnode bash "$AUTOSAVE" run
ok "missing piri sessions tree is a clean skip" 'grep -q "piri skipped reason=no-sessions-tree" "$STATE10/skill-autosave.log"'

# --- 11) #1766: block 2d loads the publisher edge env before `collect` --------
# The intake review round is dispatched by `collect` and needs A2A_EDGE_SECRET.
# The autosave cron never sourced the edge env file, so every intake PR opened
# and then stalled on a2a/receipts FAILURE with a silent dispatch_secret_missing
# (fleet-skills #183 #205 #212 #217 #221 #225). These cases pin the three halves
# of the fix: the secret reaches the collect child, it reaches nothing else, and
# a node without an edge env file still sweeps successfully.
STATE11="$TMP/state11"; mkdir -p "$STATE11"; chmod 700 "$STATE11"
EDGE_ENV_FILE="$TMP/edge.env"
# `export`-style, like the real publisher file; the value is a fixture-only
# sentinel so the leak assertions below can grep for it.
printf 'export A2A_EDGE_SECRET=edge-secret-fixture-1766\n' > "$EDGE_ENV_FILE"
chmod 600 "$EDGE_ENV_FILE"

run11() { # $1 = CCC_A2A_EDGE_ENV value (may point at a missing file)
  env CCC_STATE_DIR="$STATE11" CLAUDE_PROJECTS_DIR="$TMP/projects11" \
    CCC_PUSH_SPOOL="$TMP/spool11" CCC_SKILL_REVIEW_CMD="$REVIEW" \
    CCC_SKILL_SCAN_CMD="$SCAN" SCAN_TOUCH="$TMP/scan11.touched" \
    CCC_SKILL_PROMOTION_CMD="$PROMOTER" PROMOTION_TOUCH="$TMP/promotion11.touched" \
    PROMOTION_SECRET_TOUCH="$TMP/promotion11.secret" CCC_A2A_EDGE_ENV="$1" \
    CLAUDE_SKILLS_DIR="$TMP/skills11" CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 \
    CCC_NODE=testnode bash "$AUTOSAVE" run
}

# 11a) edge env file present: the collect child sees the secret.
run11 "$EDGE_ENV_FILE"; rc=$?
ok "#1766: sweep with an edge env file still exits 0" '[ "$rc" = 0 ]'
ok "#1766: collect child sees A2A_EDGE_SECRET" \
  'grep -qx "collect --lock-wait 120 secret=present" "$TMP/promotion11.secret"'
ok "#1766: staging child is left alone (only collect dispatches)" \
  'grep -qx "run --lock-wait 120 secret=absent" "$TMP/promotion11.secret"'
ok "#1766: edge-env state is logged without the secret value" \
  'grep -q "promotion-collect edge-env=loaded" "$STATE11/skill-autosave.log"'
ok "#1766: the secret value never reaches the autosave log" \
  '! grep -q "edge-secret-fixture-1766" "$STATE11/skill-autosave.log"'
ok "#1766: the secret value never reaches the notification spool" \
  '! grep -rq "edge-secret-fixture-1766" "$TMP/spool11" 2>/dev/null'
# shellcheck disable=SC2034  # read via eval inside ok()
status11="$(CCC_STATE_DIR="$STATE11" CCC_A2A_EDGE_ENV="$EDGE_ENV_FILE" bash "$AUTOSAVE" status 2>&1)"
ok "#1766: status reports the edge env as present, never its value" \
  'printf "%s" "$status11" | qgrep "^a2a edge env: present" && ! printf "%s" "$status11" | qgrep "edge-secret-fixture-1766"'
# shellcheck disable=SC2034  # read via eval inside ok()
status11b="$(CCC_STATE_DIR="$STATE11" CCC_A2A_EDGE_ENV="$TMP/no-such-edge.env" bash "$AUTOSAVE" status 2>&1)"
ok "#1766: status reports a missing edge env as absent" \
  'printf "%s" "$status11b" | qgrep "^a2a edge env: absent"'

# 11b) autonomy dry-run keeps the preview lane and still loads the env.
: > "$TMP/promotion11.secret"
env CCC_AUTONOMY=dry-run CCC_STATE_DIR="$STATE11" CLAUDE_PROJECTS_DIR="$TMP/projects11" \
  CCC_PUSH_SPOOL="$TMP/spool11" CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" \
  SCAN_TOUCH="$TMP/scan11.touched" CCC_SKILL_PROMOTION_CMD="$PROMOTER" \
  PROMOTION_TOUCH="$TMP/promotion11.touched" PROMOTION_SECRET_TOUCH="$TMP/promotion11.secret" \
  CCC_A2A_EDGE_ENV="$EDGE_ENV_FILE" CLAUDE_SKILLS_DIR="$TMP/skills11" \
  CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 CCC_NODE=testnode bash "$AUTOSAVE" run
ok "#1766: dry-run collect keeps --dry-run and still loads the edge env" \
  'grep -qx "collect --dry-run secret=present" "$TMP/promotion11.secret"'

# 11c) absent edge env file: non-fatal, collect still runs, nothing pretends.
STATE11B="$TMP/state11b"; mkdir -p "$STATE11B"; chmod 700 "$STATE11B"
: > "$TMP/promotion11.secret"
env CCC_STATE_DIR="$STATE11B" CLAUDE_PROJECTS_DIR="$TMP/projects11" \
  CCC_PUSH_SPOOL="$TMP/spool11" CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" \
  SCAN_TOUCH="$TMP/scan11.touched" CCC_SKILL_PROMOTION_CMD="$PROMOTER" \
  PROMOTION_TOUCH="$TMP/promotion11.touched" PROMOTION_SECRET_TOUCH="$TMP/promotion11.secret" \
  CCC_A2A_EDGE_ENV="$TMP/no-such-edge.env" CLAUDE_SKILLS_DIR="$TMP/skills11" \
  CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 CCC_NODE=testnode bash "$AUTOSAVE" run
rc=$?
ok "#1766: a missing edge env file is non-fatal" '[ "$rc" = 0 ]'
ok "#1766: collect still runs without an edge env file" \
  'grep -qx "collect --lock-wait 120 secret=absent" "$TMP/promotion11.secret"'
ok "#1766: the absent edge env is logged as such" \
  'grep -q "promotion-collect edge-env=absent" "$STATE11B/skill-autosave.log"'

# 11d) an unreadable/broken edge env file must not break the sweep or leak.
BROKEN_ENV="$TMP/broken-edge.env"
printf 'echo leaked-edge-secret-1766\nthis is ( not ) valid shell\n' > "$BROKEN_ENV"
STATE11C="$TMP/state11c"; mkdir -p "$STATE11C"; chmod 700 "$STATE11C"
: > "$TMP/promotion11.secret"
env CCC_STATE_DIR="$STATE11C" CLAUDE_PROJECTS_DIR="$TMP/projects11" \
  CCC_PUSH_SPOOL="$TMP/spool11" CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" \
  SCAN_TOUCH="$TMP/scan11.touched" CCC_SKILL_PROMOTION_CMD="$PROMOTER" \
  PROMOTION_TOUCH="$TMP/promotion11.touched" PROMOTION_SECRET_TOUCH="$TMP/promotion11.secret" \
  CCC_A2A_EDGE_ENV="$BROKEN_ENV" CLAUDE_SKILLS_DIR="$TMP/skills11" \
  CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 CCC_NODE=testnode bash "$AUTOSAVE" run
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "#1766: a malformed edge env file is non-fatal" '[ "$rc" = 0 ]'
ok "#1766: a malformed edge env file still runs collect" \
  'grep -qx "collect --lock-wait 120 secret=absent" "$TMP/promotion11.secret"'
ok "#1766: edge env output never reaches the summary or the log" \
  '! grep -rq "leaked-edge-secret-1766" "$STATE11C" 2>/dev/null'

# --- 12) #2011: review is the default, auto nodes migrate only explicitly ------
# The owner moved the fleet default to review (draft -> human review ->
# install). An unset mode already resolves to the human gate; an existing
# `auto` node is never flipped silently — it gets an advisory and migrates via
# the explicit, idempotent `set-mode` command.
# The suite exports CCC_SKILL_AUTOINSTALL_REQUIRE_PRESCREEN=0 (top), so the
# section 5 auto sweep ran with the reviewer gate off: the #2011 case.
ok "#2631: an auto sweep with the prescreen gate off still logs the #2011 advisory" \
  'grep -q "mode-advisory mode=auto source=env prescreen=off recommended=review" "$STATE2/skill-autosave.log"'
STATE12B="$TMP/state12b"; mkdir -p "$STATE12B" "$TMP/projects12b"; chmod 700 "$STATE12B"
CCC_STATE_DIR="$STATE12B" CLAUDE_PROJECTS_DIR="$TMP/projects12b" CCC_PUSH_SPOOL="$TMP/spool12b" \
  CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" SCAN_TOUCH="$TMP/scan12b.touched" \
  CLAUDE_SKILLS_DIR="$TMP/skills12b" CCC_SKILL_AUTOINSTALL_CMD="$AUTOINSTALL" \
  CCC_SKILL_AUTOSAVE_MODE=auto CCC_SKILL_AUTOINSTALL_REQUIRE_PRESCREEN=1 \
  CCC_NODE=testnode bash "$AUTOSAVE" run >/dev/null 2>&1
ok "#2631: an auto sweep with the prescreen gate logs no review advisory" \
  '[ -s "$STATE12B/skill-autosave.log" ] && ! grep -q "mode-advisory" "$STATE12B/skill-autosave.log"'
STATE12="$TMP/state12"; mkdir -p "$STATE12"; chmod 700 "$STATE12"
out="$(CCC_STATE_DIR="$STATE12" bash "$AUTOSAVE" status 2>&1)"
ok "#2011: unset mode resolves to the human gate (default source)" \
  'printf "%s" "$out" | qgrep "^mode: approve (source: default"'
ok "#2011: default mode prints no auto advisory" '! printf "%s" "$out" | qgrep "^advisory:"'
printf 'review\n' > "$STATE12/skill-autosave.mode"
out="$(CCC_STATE_DIR="$STATE12" bash "$AUTOSAVE" status 2>&1)"
ok "#2011: 'review' in the state file is the human gate" \
  'printf "%s" "$out" | qgrep "^mode: approve (source: state-file"'
printf 'auto\n' > "$STATE12/skill-autosave.mode"
out="$(CCC_STATE_DIR="$STATE12" CCC_SKILL_AUTOINSTALL_REQUIRE_PRESCREEN=1 bash "$AUTOSAVE" status 2>&1)"
ok "#2011: an auto node keeps auto until migrated (no silent flip)" \
  'printf "%s" "$out" | qgrep "^mode: auto (source: state-file"'
ok "#2631: an auto node with the prescreen gate shows the gate, not the advisory" \
  'printf "%s" "$out" | qgrep "^gate: auto installs only prescreen-approved drafts .*daily cap 3.*(#2631)" && ! printf "%s" "$out" | qgrep "^advisory:"'
out="$(CCC_STATE_DIR="$STATE12" CCC_SKILL_AUTOINSTALL_REQUIRE_PRESCREEN=1 CCC_SKILL_AUTOSAVE_DAILY_CAP=5 bash "$AUTOSAVE" status 2>&1)"
ok "#2631: the gate line reports the configured daily cap" 'printf "%s" "$out" | qgrep "daily cap 5"'
out="$(CCC_STATE_DIR="$STATE12" CCC_SKILL_AUTOINSTALL_REQUIRE_PRESCREEN=0 bash "$AUTOSAVE" status 2>&1)"
ok "#2011: auto with the prescreen gate off shows the actionable migration advisory" \
  'printf "%s" "$out" | qgrep "^advisory: .*REQUIRE_PRESCREEN=0.*set-mode review" && ! printf "%s" "$out" | qgrep "^gate:"'
out="$(CCC_STATE_DIR="$STATE12" bash "$AUTOSAVE" set-mode review 2>&1)"; rc=$?
ok "#2011: set-mode review migrates an auto node" \
  '[ "$rc" = 0 ] && printf "%s" "$out" | qgrep "auto -> approve" && [ "$(cat "$STATE12/skill-autosave.mode")" = approve ]'
ok "#2011: set-mode writes the mode file owner-only" \
  '[ "$(stat -c %a "$STATE12/skill-autosave.mode")" = 600 ]'
ok "#2011: set-mode logs the transition" \
  'grep -q "set-mode from=auto to=approve" "$STATE12/skill-autosave.log"'
out="$(CCC_STATE_DIR="$STATE12" bash "$AUTOSAVE" status 2>&1)"
ok "#2011: migrated node reports the human gate without advisory" \
  'printf "%s" "$out" | qgrep "^mode: approve" && ! printf "%s" "$out" | qgrep "^advisory:"'
out="$(CCC_STATE_DIR="$STATE12" bash "$AUTOSAVE" set-mode review 2>&1)"; rc=$?
ok "#2011: set-mode is idempotent" \
  '[ "$rc" = 0 ] && printf "%s" "$out" | qgrep "unchanged" && [ "$(grep -c "set-mode from=" "$STATE12/skill-autosave.log")" = 1 ]'
out="$(CCC_STATE_DIR="$STATE12" bash "$AUTOSAVE" set-mode yolo 2>&1)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "#2011: set-mode rejects an unknown mode and leaves the file alone" \
  '[ "$rc" = 2 ] && [ "$(cat "$STATE12/skill-autosave.mode")" = approve ]'
out="$(CCC_STATE_DIR="$STATE12" CCC_SKILL_AUTOSAVE_MODE=auto bash "$AUTOSAVE" set-mode review 2>&1)"
ok "#2011: set-mode warns when an env override would mask the change" \
  'printf "%s" "$out" | qgrep "WARNING env CCC_SKILL_AUTOSAVE_MODE=auto overrides"'
touch "$STATE12/skill-autosave.disabled"
rm -f "$STATE12/skill-autosave.mode"
CCC_STATE_DIR="$STATE12" bash "$AUTOSAVE" set-mode review >/dev/null 2>&1
ok "#2011: set-mode works while the sweep is paused" \
  '[ "$(cat "$STATE12/skill-autosave.mode" 2>/dev/null)" = approve ]'
rm -f "$STATE12/skill-autosave.disabled"

# --- 13) #2011: curator runs by default, mark-only unless archive is opted in --
CURATOR_STUB="$TMP/curator-stub.py"
cat > "$CURATOR_STUB" <<'PY'
#!/usr/bin/env python3
import os
import sys
from pathlib import Path
line = " ".join(sys.argv[1:]) + " archive=" + os.environ.get("CCC_SKILL_CURATOR_ARCHIVE_ENABLED", "unset")
with Path(os.environ["CURATOR_TOUCH"]).open("a", encoding="utf-8") as handle:
    handle.write(line + "\n")
# The real curator reports a refusal on stdout and exits 2 (stderr empty).
if os.environ.get("CURATOR_FAIL"):
    print('{"code":"unsafe_state_directory","ok":false}')
    sys.exit(2)
if os.environ.get("CURATOR_GARBAGE"):
    print("not json")
    sys.exit(0)
if os.environ.get("CURATOR_BIG"):
    # #3226: the real run puts one decision per skill (with its name) before
    # `counts`, so a real summary is far past the old 500-byte cut.
    import json
    decisions = [{"name": "zz-private-skill-%03d" % i, "action": "protect", "reason": "fleet-managed"} for i in range(40)]
    decisions.append({"name": "zz-private-autosave", "action": "keep", "reason": "recently-used"})
    print(json.dumps({"auto": True, "changed": False, "command": "run",
                      "config": {"archive_after_days": 60, "archive_enabled": True, "min_idle_hours": 2,
                                 "recheck_after_days": 30, "stale_after_days": 30},
                      "decisions": decisions,
                      "counts": {"archive_candidates": 0, "archived": 0, "checked": 41, "kept": 1,
                                 "marked_stale": 0, "protected": 40, "reactivated": 0, "seeded": 0},
                      "dry_run": False, "now": "2026-12-18T13:30:09Z", "ok": True,
                      "quarantined": ["zz-private-quarantined"],
                      "usage_ledgers": {"evidence": "ok", "usage_jsonl": "present"}}, sort_keys=True))
    sys.exit(0)
print('{"ok":true,"command":"run"}')
PY
STATE13="$TMP/state13"; mkdir -p "$STATE13"; chmod 700 "$STATE13"
run13() {
  env CCC_STATE_DIR="$STATE13" CLAUDE_PROJECTS_DIR="$TMP/projects13" \
    CCC_PUSH_SPOOL="$TMP/spool13" CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" \
    SCAN_TOUCH="$TMP/scan13.touched" CCC_SKILL_PROMOTION_CMD="$PROMOTER" \
    PROMOTION_TOUCH="$TMP/promotion13.touched" CCC_SKILL_CURATOR_CMD="$CURATOR_STUB" \
    CURATOR_TOUCH="$TMP/curator13.touched" CLAUDE_SKILLS_DIR="$TMP/skills13" \
    CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 CCC_NODE=testnode "$@" bash "$AUTOSAVE" run
}
run13
ok "#2011: the sweep runs the curator by default" 'grep -qx "run --auto archive=unset" "$TMP/curator13.touched"'
ok "#2011: the curator summary is logged" 'grep -q "curator {\"ok\":true" "$STATE13/skill-autosave.log"'
: > "$TMP/curator13.touched"
run13 CCC_SKILL_CURATOR_ENABLED=false
ok "#2011: CCC_SKILL_CURATOR_ENABLED=false skips the curator" '[ ! -s "$TMP/curator13.touched" ]'
ok "#2011: the curator off-switch is logged" 'grep -q "curator skipped reason=disabled" "$STATE13/skill-autosave.log"'
run13 CCC_AUTONOMY=dry-run
ok "#2011: autonomy dry-run keeps the curator report-only" 'grep -qx "run --auto --dry-run archive=unset" "$TMP/curator13.touched"'
# A refusing curator must leave its reason in the log. The real curator prints
# {"ok": false, "code": ...} on stdout and exits 2 with nothing on stderr; a
# bare "failed" line hid a nightly unsafe_state_directory refusal for days.
run13 CURATOR_FAIL=1
ok "curator refusal is logged with its exit code and reason" \
  'grep -q "curator failed (non-fatal) rc=2 {\"code\":\"unsafe_state_directory\",\"ok\":false}" "$STATE13/skill-autosave.log"'
ok "curator refusal does not fail the sweep" 'run13 CURATOR_FAIL=1'
ok "#3226: a curator refusal also gets a counts line" \
  'grep -q "curator-counts ok=false changed=false code=unsafe_state_directory" "$STATE13/skill-autosave.log"'
# #3226: a real-size summary (names in decisions[] before counts) must leave
# whole counts and no skill name in the off-node log; the full result stays
# on the node, owner-only.
: > "$STATE13/skill-autosave.log"
run13 CURATOR_BIG=1
ok "#3226: curator-counts keeps the whole tally of a large run" \
  'grep -q "curator-counts ok=true changed=false checked=41 seeded=0 protected=40 marked_stale=0 kept=1 archive_candidates=0 archived=0 reactivated=0 quarantined=1 evidence=ok" "$STATE13/skill-autosave.log"'
ok "#3226: the curator line is whole JSON, not cut mid-list" \
  'grep -E "Z curator \{" "$STATE13/skill-autosave.log" | tail -1 | sed "s/^[^{]*//" | jq -e ".counts.checked == 41 and (has(\"decisions\") | not)" >/dev/null'
ok "#3226: no skill name reaches skill-autosave.log" '! grep -q "zz-private" "$STATE13/skill-autosave.log"'
ok "#3226: the full curator result is kept on the node, owner-only" \
  '[ "$(stat -c %a "$STATE13/skill-autosave-curator-last.json")" = 600 ] && grep -q "zz-private-autosave" "$STATE13/skill-autosave-curator-last.json"'
run13 CURATOR_GARBAGE=1
ok "#3226: non-JSON curator output is marked, not logged raw" \
  'grep -q "curator (no-json-output)" "$STATE13/skill-autosave.log" && ! grep -q "not json" "$STATE13/skill-autosave.log"'
ok "#3226: non-JSON output never clobbers the kept result" \
  'grep -q "zz-private-autosave" "$STATE13/skill-autosave-curator-last.json"'
out="$(CCC_STATE_DIR="$STATE13" bash "$AUTOSAVE" status 2>&1)"
ok "#2011: status reports curator enabled with archive moves off" \
  'printf "%s" "$out" | qgrep "^curator: enabled, archive moves off"'
out="$(CCC_STATE_DIR="$STATE13" CCC_SKILL_CURATOR_ARCHIVE_ENABLED=true bash "$AUTOSAVE" status 2>&1)"
ok "#2011: status makes an archive opt-in visible" \
  'printf "%s" "$out" | qgrep "^curator: enabled, archive moves ENABLED"'
# shellcheck disable=SC2034  # read via eval inside ok()
out="$(CCC_STATE_DIR="$STATE13" CCC_SKILL_CURATOR_ENABLED=off bash "$AUTOSAVE" status 2>&1)"
ok "#2011: status reports a disabled curator" 'printf "%s" "$out" | qgrep "^curator: disabled"'

# --- 14) #1932: unreviewable one-turn transcripts do not consume the budget ---
# Four one-turn `claude -p` batch transcripts are the newest files; the real
# multi-turn session is older. Before #1932 the three newest skips filled
# MAX_SESSIONS=3 and the real session was never drafted.
STATE14="$TMP/state14"; PROJECTS14="$TMP/projects14"
mkdir -p "$STATE14"; chmod 700 "$STATE14"
make_transcript "$PROJECTS14/-root/real-work.jsonl" 6
touch -d '-2 hours' "$PROJECTS14/-root/real-work.jsonl"
for n in 1 2 3 4; do
  make_transcript "$PROJECTS14/-root/batch-$n.jsonl" 1
  touch -d "-$((5 - n)) minutes" "$PROJECTS14/-root/batch-$n.jsonl"
done
run14() {
  env CCC_STATE_DIR="$STATE14" CLAUDE_PROJECTS_DIR="$PROJECTS14" CCC_PUSH_SPOOL="$TMP/spool14" \
    CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" SCAN_TOUCH="$TMP/scan14.touched" \
    CCC_SKILL_PROMOTION_CMD="$PROMOTER" PROMOTION_TOUCH="$TMP/promotion14.touched" \
    CLAUDE_SKILLS_DIR="$TMP/skills14" CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 \
    CCC_SKILL_AUTOSAVE_MAX_SESSIONS=3 CCC_NODE=testnode bash "$AUTOSAVE" run
}
out="$(CCC_STATE_DIR="$STATE14" bash "$AUTOSAVE" status 2>&1)"
ok "#1932: status shows no drafting review yet" 'printf "%s" "$out" | qgrep "^last drafting review: never"'
run14
ok "#1932: the older real session is drafted past the batch transcripts" \
  'grep -q "review ok session=real-work " "$STATE14/skill-autosave.log"'
ok "#1932: every one-turn transcript is skipped, not drafted" \
  '[ "$(grep -c "review skipped session=batch-[1-4] .*reason=not-reviewable" "$STATE14/skill-autosave.log")" = 4 ] && ! grep -q "review ok session=batch-" "$STATE14/skill-autosave.log"'
ok "#1932: sweep summary separates drafts from skips" \
  'grep -q "sweep done drafted_sessions=1 .*skipped_unreviewable=4" "$STATE14/skill-autosave.log"'
ok "#1932: skipped transcripts are ledgered so they are not revisited" \
  '[ "$(grep -c "^batch-[1-4]	" "$STATE14/skill-autosave.seen")" = 4 ]'
for _ in $(seq 1 40); do [ -f "$STATE14/skill-review-last.json" ] && break; sleep 0.25; done
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(CCC_STATE_DIR="$STATE14" bash "$AUTOSAVE" status 2>&1)"
ok "#1932: status reports the last real drafting review" \
  'printf "%s" "$out" | grep -Eq "^last drafting review: [0-9]{4}-[0-9]{2}-[0-9]{2}T"'
: > "$STATE14/skill-autosave.log"
run14
ok "#1932: a rerun revisits neither skips nor drafts" \
  '! grep -Eq "review (ok|skipped) session=" "$STATE14/skill-autosave.log"'

# --- 15) #1824: MAX_SESSIONS is per branch; the optional total cap bounds the sum
PROJECTS15="$TMP/projects15"
make_transcript "$PROJECTS15/-root--work/sess-a.jsonl" 6
make_transcript "$PROJECTS15/-root--work/sess-b.jsonl" 6
run15() { # <state> [env...]
  local st="$1"; shift
  mkdir -p "$st"; chmod 700 "$st"
  env CCC_STATE_DIR="$st" CLAUDE_PROJECTS_DIR="$PROJECTS15" CCC_PUSH_SPOOL="$TMP/spool15" \
    CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" \
    CCC_SKILL_PROMOTION_CMD="$PROMOTER" PROMOTION_TOUCH="$TMP/promotion15.touched" \
    CCC_SKILL_CODEX_NORMALIZE_CMD="$HERE/codex-rollout-normalize.py" CCC_SKILL_CODEX_DRAFTING=1 \
    CODEX_HOME="$CODEX_HOME4" CLAUDE_SKILLS_DIR="$TMP/skills15" \
    CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=0 CCC_SKILL_AUTOSAVE_MAX_SESSIONS=3 CCC_NODE=testnode \
    "$@" bash "$AUTOSAVE" run
}
run15 "$TMP/state15a" CCC_SKILL_AUTOSAVE_TOTAL_MAX_SESSIONS=0
ok "#1824/#1647: an explicit 0 opts out of the total cap (every branch keeps its own budget)" \
  'grep -q "sweep done drafted_sessions=2 codex_drafted=1 .*total_drafted=3 max_sessions_per_branch=3 total_max_sessions=0 total_max_source=env" "$TMP/state15a/skill-autosave.log" && ! grep -q "budget-stop" "$TMP/state15a/skill-autosave.log"'
run15 "$TMP/state15b" CCC_SKILL_AUTOSAVE_TOTAL_MAX_SESSIONS=2
ok "#1824: the total cap stops later branches once the sum is spent" \
  'grep -q "sweep done drafted_sessions=2 codex_drafted=0 .*total_drafted=2 .*total_max_sessions=2" "$TMP/state15b/skill-autosave.log"'
ok "#1824: a capped branch says so instead of looking idle" \
  'grep -q "codex budget-stop reason=total-max-sessions total_max=2" "$TMP/state15b/skill-autosave.log"'
ok "#1824: the capped rollout is not ledgered (drafted on a later run)" \
  '! grep -q "^rollout-2026-08-31T09-00-00-aaaa-bbbb	" "$TMP/state15b/skill-autosave.codex-seen" 2>/dev/null'

# #1647 (owner decision 2026-09-29): unset now means a combined cap of 3. Four
# eligible transcripts (3 claude + 1 codex) would draft 4 without it.
PROJECTS15D="$TMP/projects15d"
make_transcript "$PROJECTS15D/-root--work/sess-a.jsonl" 6
make_transcript "$PROJECTS15D/-root--work/sess-b.jsonl" 6
make_transcript "$PROJECTS15D/-root--work/sess-c.jsonl" 6
run15 "$TMP/state15d" CLAUDE_PROJECTS_DIR="$PROJECTS15D"
ok "#1647: unset total cap defaults to 3 across branches" \
  'grep -q "sweep done drafted_sessions=3 codex_drafted=0 .*total_drafted=3 .*total_max_sessions=3 total_max_source=default" "$TMP/state15d/skill-autosave.log"'
ok "#1647: the default cap stops the later branch visibly" \
  'grep -q "codex budget-stop reason=total-max-sessions total_max=3" "$TMP/state15d/skill-autosave.log"'
run15 "$TMP/state15e" CLAUDE_PROJECTS_DIR="$PROJECTS15D" CCC_SKILL_AUTOSAVE_TOTAL_MAX_SESSIONS=0
ok "#1647: the same fixture drafts 4 when the operator opts out with 0 (the default is what capped it)" \
  'grep -q "sweep done drafted_sessions=3 codex_drafted=1 .*total_drafted=4 .*total_max_sessions=0 total_max_source=env" "$TMP/state15e/skill-autosave.log"'
run15 "$TMP/state15f" CLAUDE_PROJECTS_DIR="$PROJECTS15D" CCC_SKILL_AUTOSAVE_TOTAL_MAX_SESSIONS=4
ok "#1647: an explicit value above the default wins" \
  'grep -q "sweep done drafted_sessions=3 codex_drafted=1 .*total_drafted=4 .*total_max_sessions=4 total_max_source=env" "$TMP/state15f/skill-autosave.log" && ! grep -q "budget-stop" "$TMP/state15f/skill-autosave.log"'
run15 "$TMP/state15g" CLAUDE_PROJECTS_DIR="$PROJECTS15D" CCC_SKILL_AUTOSAVE_TOTAL_MAX_SESSIONS=1
ok "#1647: an explicit value below the default wins" \
  'grep -q "sweep done drafted_sessions=1 codex_drafted=0 .*total_drafted=1 .*total_max_sessions=1 total_max_source=env" "$TMP/state15g/skill-autosave.log"'
run15 "$TMP/state15c" CLAUDE_PROJECTS_DIR="$PROJECTS15D" CCC_SKILL_AUTOSAVE_TOTAL_MAX_SESSIONS=garbage
ok "#1647: a malformed total cap falls back to the default cap, never to no cap" \
  'grep -q "total_drafted=3 .*total_max_sessions=3 total_max_source=default-invalid" "$TMP/state15c/skill-autosave.log"'
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(CCC_STATE_DIR="$TMP/state15d" bash "$AUTOSAVE" status 2>&1)"
ok "#1647: status shows the effective drafting budget and its source" \
  'printf "%s" "$out" | qgrep "^drafting budget: per-branch max=3, total max=3 (source: default;"'
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(CCC_STATE_DIR="$TMP/state15d" CCC_SKILL_AUTOSAVE_TOTAL_MAX_SESSIONS=0 bash "$AUTOSAVE" status 2>&1)"
ok "#1647: status names the explicit opt-out" \
  'printf "%s" "$out" | qgrep "^drafting budget: per-branch max=3, total max=0 (no cap) (source: env;"'

# --- 16) #2203: a failed collect keeps its summary and logs why -------------
# The bare "promotion-collect failed (non-fatal)" line made the 2026-10-08
# publisher failure unrecoverable. These cases pin the digest, the charset guard,
# the persisted last-collect.json, and that a crashed child clobbers nothing.
run16() { # <state> [env...]
  local state="$1"; shift
  mkdir -p "$state/skill-promotion"; chmod 700 "$state" "$state/skill-promotion"
  env "$@" CCC_STATE_DIR="$state" CLAUDE_PROJECTS_DIR="$TMP/projects16" \
    CCC_PUSH_SPOOL="$TMP/spool16" CCC_SKILL_REVIEW_CMD="$REVIEW" \
    CCC_SKILL_SCAN_CMD="$SCAN" SCAN_TOUCH="$TMP/scan16.touched" \
    CCC_SKILL_PROMOTION_CMD="$PROMOTER" PROMOTION_TOUCH="$TMP/promotion16.touched" \
    CCC_A2A_EDGE_ENV="$TMP/no-such-edge.env" CLAUDE_SKILLS_DIR="$TMP/skills16" \
    CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 CCC_NODE=testnode bash "$AUTOSAVE" run
}
STATE16="$TMP/state16"
FAIL16='{"ok":false,"mode":"collect","published":[],"errors":[{"source":"node-a","code":"remote_export_failed"},{"source":"bad source; rm -rf","code":"Weird Code $(id)"},{"source":"collect-cursor","code":"collect_cursor_unsafe"}]}'
run16 "$STATE16" PROMOTION_COLLECT_RC=2 PROMOTION_COLLECT_OUT="$FAIL16"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "#2203: a failed collect stays non-fatal" '[ "$rc" = 0 ]'
ok "#2203: the failure line carries the shape-checked error digest" \
  'grep -q "promotion-collect failed (non-fatal) edge-env=absent errors=3\[node-a:remote_export_failed,-:unknown,collect-cursor:collect_cursor_unsafe\]$" "$STATE16/skill-autosave.log"'
ok "#2203: off-charset source/code values never reach the log" \
  '! grep -q "rm -rf\|Weird\|(id)" "$STATE16/skill-autosave.log"'
ok "#2203: the failed summary is persisted to last-collect.json (0600)" \
  'jq -e ".ok == false and (.errors | length) == 3" "$STATE16/skill-promotion/last-collect.json" >/dev/null && [ "$(stat -c %a "$STATE16/skill-promotion/last-collect.json")" = 600 ]'

STATE16B="$TMP/state16b"
run16 "$STATE16B" PROMOTION_COLLECT_RC=2 PROMOTION_COLLECT_OUT='{"ok":false,"code":"gh_auth_failed"}'
ok "#2203: a top-level failure code is logged" \
  'grep -q "promotion-collect failed (non-fatal) edge-env=absent code=gh_auth_failed$" "$STATE16B/skill-autosave.log"'

# #2285: exporter skip diagnostics live in `blocked`, not `errors`. An ok
# collect keeps its normal line and adds one shape-checked blocked digest line.
STATE16C="$TMP/state16c"
BLOCKED16='{"ok":true,"mode":"collect","published":[],"errors":[],"blocked":[{"source":"peer-lane","name":"legacy-skill","code":"description_trigger_missing"},{"source":"bad source; rm -rf","name":"Weird $(id)","code":"x"}]}'
run16 "$STATE16C" PROMOTION_COLLECT_RC=0 PROMOTION_COLLECT_OUT="$BLOCKED16"
ok "#2285: an ok collect with blocked envelopes is not logged as failed" \
  '! grep -q "promotion-collect failed" "$STATE16C/skill-autosave.log" && grep -q "promotion-collect edge-env=absent " "$STATE16C/skill-autosave.log"'
ok "#2285: blocked envelopes get their own shape-checked digest line" \
  'grep -q "promotion-collect-blocked count=2 \[peer-lane:legacy-skill:description_trigger_missing,-:-:x\]$" "$STATE16C/skill-autosave.log"'
ok "#2285: off-charset blocked values never reach the blocked line" \
  'grep "promotion-collect-blocked" "$STATE16C/skill-autosave.log" | qgrep . && ! grep "promotion-collect-blocked" "$STATE16C/skill-autosave.log" | qgrep "rm -rf\|Weird\|(id)"'
STATE16D="$TMP/state16d"
run16 "$STATE16D" PROMOTION_COLLECT_RC=0 PROMOTION_COLLECT_OUT='{"ok":true,"mode":"collect","published":[],"errors":[],"blocked":[]}'
ok "#2285: no blocked line when nothing is blocked" \
  '! grep -q "promotion-collect-blocked" "$STATE16D/skill-autosave.log"'

# A crashed child (no JSON on stdout) keeps the previous result and the bare line.
printf '{"ok":true,"published":[]}\n' > "$STATE16B/skill-promotion/last-collect.json"
run16 "$STATE16B" PROMOTION_COLLECT_RC=1 PROMOTION_COLLECT_OUT=''
ok "#2203: a crashed collect logs the bare failure line" \
  '[ "$(grep -c "promotion-collect failed (non-fatal) edge-env=absent$" "$STATE16B/skill-autosave.log")" = 1 ]'
ok "#2203: a crashed collect does not clobber last-collect.json" \
  'jq -e ".ok == true" "$STATE16B/skill-promotion/last-collect.json" >/dev/null'

# Success still persists and logs exactly as before.
STATE16C="$TMP/state16c"
run16 "$STATE16C"
ok "#2203: a successful collect still persists last-collect.json" \
  'jq -e ".ok == true" "$STATE16C/skill-promotion/last-collect.json" >/dev/null'
ok "#2203: a successful collect still logs the summary line" \
  'grep -q "promotion-collect edge-env=absent {\"ok\":true}" "$STATE16C/skill-autosave.log"'

# --- 17) #2232: stage/collect wait for promotion.lock, then fail visibly ------
# A frequent results-only collect held promotion.lock for ~17 s exactly when the
# nightly sweep reached block 2d; both children returned ok=true/status=locked
# and the cycle vanished. The sweep now passes a bounded --lock-wait to both,
# and a lock_timeout result goes through the failure branch.
run17() { # <state> <touch> [env...]
  local state="$1" touch="$2"; shift 2
  mkdir -p "$state/skill-promotion"; chmod 700 "$state" "$state/skill-promotion"
  env "$@" CCC_STATE_DIR="$state" CLAUDE_PROJECTS_DIR="$TMP/projects17" \
    CCC_PUSH_SPOOL="$TMP/spool17" CCC_SKILL_REVIEW_CMD="$REVIEW" \
    CCC_SKILL_SCAN_CMD="$SCAN" SCAN_TOUCH="$TMP/scan17.touched" \
    CCC_SKILL_PROMOTION_CMD="$PROMOTER" PROMOTION_TOUCH="$touch" \
    CCC_A2A_EDGE_ENV="$TMP/no-such-edge.env" CLAUDE_SKILLS_DIR="$TMP/skills17" \
    CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 CCC_NODE=testnode bash "$AUTOSAVE" run
}
run17 "$TMP/state17a" "$TMP/promotion17a.touched" CCC_SKILL_PROMOTION_LOCK_WAIT_SEC=30
ok "#2232: an explicit lock wait reaches stage and collect" \
  'grep -qx "run --lock-wait 30" "$TMP/promotion17a.touched" && grep -qx "collect --lock-wait 30" "$TMP/promotion17a.touched"'
run17 "$TMP/state17b" "$TMP/promotion17b.touched" CCC_SKILL_PROMOTION_LOCK_WAIT_SEC=garbage
ok "#2232: a malformed lock wait falls back to the default" \
  'grep -qx "run --lock-wait 120" "$TMP/promotion17b.touched" && grep -qx "collect --lock-wait 120" "$TMP/promotion17b.touched"'
run17 "$TMP/state17c" "$TMP/promotion17c.touched" CCC_SKILL_PROMOTION_LOCK_WAIT_SEC=99999
ok "#2232: an out-of-range lock wait falls back to the default" \
  'grep -qx "collect --lock-wait 120" "$TMP/promotion17c.touched"'
run17 "$TMP/state17f" "$TMP/promotion17f.touched" CCC_SKILL_PROMOTION_LOCK_WAIT_SEC=601
ok "#2232: one past the promoter's 600 s bound falls back to the default" \
  'grep -qx "collect --lock-wait 120" "$TMP/promotion17f.touched"'
run17 "$TMP/state17d" "$TMP/promotion17d.touched" CCC_SKILL_PROMOTION_LOCK_WAIT_SEC=0
ok "#2232: 0 keeps the single-try lock" \
  'grep -qx "collect --lock-wait 0" "$TMP/promotion17d.touched"'
STATE17E="$TMP/state17e"
run17 "$STATE17E" "$TMP/promotion17e.touched" PROMOTION_COLLECT_RC=2 \
  PROMOTION_COLLECT_OUT='{"ok":false,"mode":"collect","status":"locked","code":"lock_timeout","lock_wait_sec":120,"published":[],"errors":[]}'
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "#2232: a lock_timeout collect stays non-fatal" '[ "$rc" = 0 ]'
ok "#2232: a lock_timeout collect takes the failure branch with its code" \
  'grep -q "promotion-collect failed (non-fatal) edge-env=absent code=lock_timeout$" "$STATE17E/skill-autosave.log"'
ok "#2232: the lock_timeout result is persisted as ok=false" \
  'jq -e ".ok == false and .code == \"lock_timeout\" and .status == \"locked\"" "$STATE17E/skill-promotion/last-collect.json" >/dev/null'

# --- 18) #2239: the publisher config file is sourced before the edge env ------
# Block 2d loads <CCC_SKILL_PROMOTION_ENV_FILE> into the collect child first,
# then the edge env, and restores whatever the process env already carried —
# so the order is file < edge env < process env, the file reaches collect only
# (never the staging child), and a file that is not owner-only is left alone.
PENV18="$TMP/promotion18.env"
EDGE18="$TMP/edge18.env"
printf 'export CCC_SKILL_PROMOTION_ORDER_PROBE="file"\nCCC_SKILL_PROMOTION_COLLECT_WINDOW=7\nCCC_SKILL_PROMOTION_FILE_ONLY=from-file\n' > "$PENV18"
chmod 600 "$PENV18"
printf 'export A2A_EDGE_SECRET=edge-secret-fixture-2239\nexport CCC_SKILL_PROMOTION_ORDER_PROBE=edge\n' > "$EDGE18"
chmod 600 "$EDGE18"
run18() { # <state> <probe-touch> [env...]
  local state="$1" touch="$2"; shift 2
  mkdir -p "$state/skill-promotion"; chmod 700 "$state" "$state/skill-promotion"
  env "$@" CCC_STATE_DIR="$state" CLAUDE_PROJECTS_DIR="$TMP/projects18" \
    CCC_PUSH_SPOOL="$TMP/spool18" CCC_SKILL_REVIEW_CMD="$REVIEW" \
    CCC_SKILL_SCAN_CMD="$SCAN" SCAN_TOUCH="$TMP/scan18.touched" \
    CCC_SKILL_PROMOTION_CMD="$PROMOTER" PROMOTION_TOUCH="$TMP/promotion18.touched" \
    PROMOTION_PROBE_TOUCH="$touch" \
    PROMOTION_PROBE_VARS="CCC_SKILL_PROMOTION_ORDER_PROBE CCC_SKILL_PROMOTION_COLLECT_WINDOW CCC_SKILL_PROMOTION_FILE_ONLY A2A_EDGE_SECRET" \
    CLAUDE_SKILLS_DIR="$TMP/skills18" CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 \
    CCC_NODE=testnode bash "$AUTOSAVE" run
}
# 18a) file + edge env + a process-env value: edge env wins over the file, the
# process env wins over both, file-only keys reach the collect child.
STATE18A="$TMP/state18a"
run18 "$STATE18A" "$TMP/probe18a" CCC_SKILL_PROMOTION_ENV_FILE="$PENV18" CCC_A2A_EDGE_ENV="$EDGE18" \
  CCC_SKILL_PROMOTION_COLLECT_WINDOW=9
rc=$?
ok "#2239: sweep with a promotion env file exits 0" '[ "$rc" = 0 ]'
ok "#2239: file is sourced before the edge env (edge wins the shared key) and the process env wins the baked knob" \
  'grep -qx "collect --lock-wait 120 CCC_SKILL_PROMOTION_ORDER_PROBE=edge CCC_SKILL_PROMOTION_COLLECT_WINDOW=9 CCC_SKILL_PROMOTION_FILE_ONLY=from-file A2A_EDGE_SECRET=edge-secret-fixture-2239" "$TMP/probe18a"'
ok "#2239: the staging child sees neither file (only collect loads them)" \
  'grep -qx "run --lock-wait 120 CCC_SKILL_PROMOTION_ORDER_PROBE=<unset> CCC_SKILL_PROMOTION_COLLECT_WINDOW=9 CCC_SKILL_PROMOTION_FILE_ONLY=<unset> A2A_EDGE_SECRET=<unset>" "$TMP/probe18a"'
ok "#2239: presence line is logged with the path and without values" \
  'grep -q "promotion-env file=$PENV18 present=yes sourced=yes" "$STATE18A/skill-autosave.log" && ! grep -q "from-file" "$STATE18A/skill-autosave.log"'
ok "#2239: the edge secret still never reaches the log" '! grep -q "edge-secret-fixture-2239" "$STATE18A/skill-autosave.log"'
# 18b) file only (no edge env): the file's own value shows, proving it was sourced.
STATE18B="$TMP/state18b"
run18 "$STATE18B" "$TMP/probe18b" CCC_SKILL_PROMOTION_ENV_FILE="$PENV18" CCC_A2A_EDGE_ENV="$TMP/no-such-edge.env"
ok "#2239: without an edge env the file value stands" \
  'grep -qx "collect --lock-wait 120 CCC_SKILL_PROMOTION_ORDER_PROBE=file CCC_SKILL_PROMOTION_COLLECT_WINDOW=7 CCC_SKILL_PROMOTION_FILE_ONLY=from-file A2A_EDGE_SECRET=<unset>" "$TMP/probe18b"'
# 18c) a group/other-readable file is not sourced and the log says so.
PENV18C="$TMP/promotion18c.env"; cp "$PENV18" "$PENV18C"; chmod 644 "$PENV18C"
STATE18C="$TMP/state18c"
run18 "$STATE18C" "$TMP/probe18c" CCC_SKILL_PROMOTION_ENV_FILE="$PENV18C" CCC_A2A_EDGE_ENV="$TMP/no-such-edge.env"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "#2239: a 0644 promotion env file is non-fatal" '[ "$rc" = 0 ]'
ok "#2239: a 0644 promotion env file is not sourced" \
  'grep -qx "collect --lock-wait 120 CCC_SKILL_PROMOTION_ORDER_PROBE=<unset> CCC_SKILL_PROMOTION_COLLECT_WINDOW=<unset> CCC_SKILL_PROMOTION_FILE_ONLY=<unset> A2A_EDGE_SECRET=<unset>" "$TMP/probe18c"'
ok "#2239: the unsafe file is logged as present but not sourced" \
  'grep -q "promotion-env file=$PENV18C present=yes sourced=no reason=not-owner-only" "$STATE18C/skill-autosave.log"'
# 18d) absent file: logged as present=no; status shows presence next to the edge env line.
STATE18D="$TMP/state18d"
run18 "$STATE18D" "$TMP/probe18d" CCC_SKILL_PROMOTION_ENV_FILE="$TMP/no-such-promotion.env" CCC_A2A_EDGE_ENV="$TMP/no-such-edge.env"
ok "#2239: an absent promotion env file is logged as present=no" \
  'grep -q "promotion-env file=$TMP/no-such-promotion.env present=no" "$STATE18D/skill-autosave.log"'
# shellcheck disable=SC2034  # read via eval inside ok()
status18="$(CCC_STATE_DIR="$STATE18A" CCC_SKILL_PROMOTION_ENV_FILE="$PENV18" CCC_A2A_EDGE_ENV="$EDGE18" bash "$AUTOSAVE" status 2>&1)"
ok "#2239: status reports the promotion env file as present next to the edge env line, never its content" \
  'printf "%s" "$status18" | qgrep "^promotion env file: present" && printf "%s" "$status18" | qgrep "^a2a edge env: present" && ! printf "%s" "$status18" | qgrep "from-file"'
# shellcheck disable=SC2034  # read via eval inside ok()
status18c="$(CCC_STATE_DIR="$STATE18C" CCC_SKILL_PROMOTION_ENV_FILE="$PENV18C" bash "$AUTOSAVE" status 2>&1)"
ok "#2239: status reports a 0644 promotion env file as unsafe" \
  'printf "%s" "$status18c" | qgrep "^promotion env file: unsafe"'

# --- 19) #2239 L1: owner-only curator settings file, parsed not sourced ----
CURATOR_STUB19="$TMP/curator-stub19.py"
cat > "$CURATOR_STUB19" <<'PY19'
#!/usr/bin/env python3
import os
from pathlib import Path
keys = ("ARCHIVE_ENABLED", "ARCHIVE_AFTER_DAYS", "NOW", "CONSOLIDATE")
line = " ".join(k + "=" + os.environ.get("CCC_SKILL_CURATOR_" + k, "unset") for k in keys)
line += " FOO=" + os.environ.get("FOO19", "unset")
Path(os.environ["CURATOR_TOUCH"]).write_text(line + "\n", encoding="utf-8")
print('{"ok":true,"command":"run"}')
PY19
STATE19="$TMP/state19"; mkdir -p "$STATE19"; chmod 700 "$STATE19"
CENV19="$TMP/skill-curator19.env"
run19() {
  env CCC_STATE_DIR="$STATE19" CLAUDE_PROJECTS_DIR="$TMP/projects19" \
    CCC_PUSH_SPOOL="$TMP/spool19" CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" \
    SCAN_TOUCH="$TMP/scan19.touched" CCC_SKILL_PROMOTION_CMD="$PROMOTER" \
    PROMOTION_TOUCH="$TMP/promotion19.touched" CCC_SKILL_CURATOR_CMD="$CURATOR_STUB19" \
    CURATOR_TOUCH="$TMP/curator19.touched" CLAUDE_SKILLS_DIR="$TMP/skills19" \
    CCC_SKILL_CURATOR_ENV_FILE="$CENV19" \
    CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 CCC_NODE=testnode "$@" bash "$AUTOSAVE" run
}
cat > "$CENV19" <<EOF19
# owner decision: archive on, #1739 v2 floor
CCC_SKILL_CURATOR_ARCHIVE_ENABLED=true
export CCC_SKILL_CURATOR_ARCHIVE_AFTER_DAYS=60
CCC_SKILL_CURATOR_NOW=2030-01-01T00:00:00Z
CCC_SKILL_CURATOR_CONSOLIDATE=true
FOO19=leak
CCC_SKILL_CURATOR_STALE_AFTER_DAYS=\$(touch $TMP/injected19)
CCC_SKILL_CURATOR_RECHECK_AFTER_DAYS=30;touch $TMP/injected19b
EOF19
chmod 600 "$CENV19"
run19
ok "#2239: curator env file sets allow-listed keys for the curator" \
  'grep -q "ARCHIVE_ENABLED=true ARCHIVE_AFTER_DAYS=60 " "$TMP/curator19.touched"'
ok "#2239: curator env file never sets a non-allow-listed key" \
  'grep -q "NOW=unset CONSOLIDATE=unset FOO=unset" "$TMP/curator19.touched"'
ok "#2239: curator env file is parsed, never executed" \
  '[ ! -e "$TMP/injected19" ] && [ ! -e "$TMP/injected19b" ]'
ok "#2239: the sweep logs which curator keys the file applied (names only)" \
  'grep -q "curator config file=present applied=ARCHIVE_ENABLED,ARCHIVE_AFTER_DAYS archive=ENABLED archive_after_days=60" "$STATE19/skill-autosave.log"'
run19 CCC_SKILL_CURATOR_ARCHIVE_AFTER_DAYS=90
ok "#2239: a value already in the environment wins over the file" \
  'grep -q "ARCHIVE_ENABLED=true ARCHIVE_AFTER_DAYS=90 " "$TMP/curator19.touched"'
# shellcheck disable=SC2034  # read via eval inside ok()
out19="$(CCC_STATE_DIR="$STATE19" CCC_SKILL_CURATOR_ENV_FILE="$CENV19" bash "$AUTOSAVE" status 2>&1)"
ok "#2239: status shows the curator env file and the effective floor" \
  'printf "%s" "$out19" | qgrep "^curator env file: present .*applied=ARCHIVE_ENABLED,ARCHIVE_AFTER_DAYS archive_after_days=60" && printf "%s" "$out19" | qgrep "^curator: enabled, archive moves ENABLED"'
chmod 644 "$CENV19"
run19
ok "#2239: a group/other-readable curator env file is ignored" \
  'grep -q "ARCHIVE_ENABLED=unset ARCHIVE_AFTER_DAYS=unset " "$TMP/curator19.touched"'
# shellcheck disable=SC2034  # read via eval inside ok()
status19b="$(CCC_STATE_DIR="$STATE19" CCC_SKILL_CURATOR_ENV_FILE="$CENV19" bash "$AUTOSAVE" status 2>&1)"
ok "#2239: status reports a 0644 curator env file as unsafe" \
  'printf "%s" "$status19b" | qgrep "^curator env file: unsafe"'

# ---- #2650: skill-autosave.env — per-node sweep throughput knobs -------------
AENV="$TMP/skill-autosave52.env"
PS_STUB52="$TMP/prescreen-stub52.py"
cat > "$PS_STUB52" <<'PY52'
import json, os
print(json.dumps({"stub": True,
                  "max_per_run": os.environ.get("CCC_SKILL_PRESCREEN_MAX_PER_RUN", "unset"),
                  "daily_cap": os.environ.get("CCC_SKILL_AUTOSAVE_DAILY_CAP", "unset"),
                  "expire_days": os.environ.get("CCC_SKILL_PENDING_EXPIRE_DAYS", "unset"),
                  "mode": os.environ.get("CCC_SKILL_AUTOSAVE_MODE", "unset")}))
PY52
cat > "$AENV" <<EOF52
# operator: drain the prescreen backlog faster for a while
CCC_SKILL_PRESCREEN_MAX_PER_RUN=40
export CCC_SKILL_PENDING_EXPIRE_DAYS=60
CCC_SKILL_AUTOSAVE_DAILY_CAP=5x
CCC_SKILL_AUTOSAVE_MODE=auto
FOO52=leak
CCC_SKILL_PRESCREEN_MAX_PER_RUN2=\$(touch $TMP/injected52)
EOF52
chmod 600 "$AENV"
ps52() { CCC_STATE_DIR="$STATE19" CCC_SKILL_AUTOSAVE_ENV_FILE="$AENV" CCC_SKILL_PRESCREEN_CMD="$PS_STUB52" "$@" bash "$AUTOSAVE" prescreen 2>&1 | tail -1; }
# shellcheck disable=SC2034  # read via eval inside ok()
out52="$(ps52 env)"
ok "#2650: allow-listed digit values from the file reach the sweep's helpers" \
  'jq -e ".max_per_run == \"40\" and .expire_days == \"60\"" <<<"$out52" >/dev/null'
ok "#2650: non-digit values and non-allow-listed keys are ignored; the file is parsed, never executed" \
  'jq -e ".daily_cap == \"unset\" and .mode == \"unset\"" <<<"$out52" >/dev/null && [ ! -e "$TMP/injected52" ]'
# shellcheck disable=SC2034  # read via eval inside ok()
out52b="$(ps52 env CCC_SKILL_PRESCREEN_MAX_PER_RUN=7)"
ok "#2650: a value already in the environment wins over the file" \
  'jq -e ".max_per_run == \"7\" and .expire_days == \"60\"" <<<"$out52b" >/dev/null'
# shellcheck disable=SC2034  # read via eval inside ok()
st52="$(CCC_STATE_DIR="$STATE19" CCC_SKILL_AUTOSAVE_ENV_FILE="$AENV" bash "$AUTOSAVE" status 2>&1)"
ok "#2650: status shows the autosave env file and the keys it applied (names only)" \
  'printf "%s" "$st52" | qgrep "^autosave env file: present .*applied=PRESCREEN_MAX_PER_RUN,PENDING_EXPIRE_DAYS$"'
chmod 644 "$AENV"
# shellcheck disable=SC2034  # read via eval inside ok()
out52c="$(ps52 env)"
# shellcheck disable=SC2034  # read via eval inside ok()
st52c="$(CCC_STATE_DIR="$STATE19" CCC_SKILL_AUTOSAVE_ENV_FILE="$AENV" bash "$AUTOSAVE" status 2>&1)"
ok "#2650: a group/other-readable autosave env file is ignored and reported unsafe" \
  'jq -e ".max_per_run == \"unset\"" <<<"$out52c" >/dev/null && printf "%s" "$st52c" | qgrep "^autosave env file: unsafe .*applied=none"'

# ---- #2843: untruncatable promotion-stage / autoinstall count lines ----------
# The raw summary lines are cut at 500 bytes (unparseable on every node); the
# count lines carry whole counts and shape-checked code tallies, never names.
STATE53="$TMP/state53"; mkdir -p "$STATE53"; chmod 700 "$STATE53"
PROMO53="$TMP/promotion53.json"
python3 - "$PROMO53" <<'PY53'
import json, sys
blocked = [{"provider": "claude", "name": f"private-skill-name-{i:02d}", "code": "usage_unproven", "uses": 0} for i in range(20)]
blocked += [{"provider": "claude", "name": f"private-skill-name-{i:02d}", "code": "description_trigger_missing"} for i in range(20, 29)]
blocked += [{"provider": "claude", "name": "private-skill-name-29", "code": "Bad Code/../x"}]
summary = {"ok": False, "mode": "run", "enabled": True, "autonomy": "active",
           "staged": [{"outcome": "staged", "transport_id": "t1", "provider": "claude", "name": "private-skill-name-staged"}],
           "blocked": blocked, "repaired": [{"provider": "claude", "name": "private-skill-name-r", "code": "frontmatter"}],
           "errors": [{"provider": "claude", "name": "private-skill-name-e1", "code": "publish_failed"},
                      {"provider": "claude", "name": "private-skill-name-e2", "code": "publish_failed"}],
           "outbox": {"stale": False}}
open(sys.argv[1], "w", encoding="utf-8").write(json.dumps(summary))
PY53
AI53="$TMP/autoinstall-stub53.sh"
cat > "$AI53" <<'SH53'
#!/usr/bin/env bash
# Canned autoinstall summary: 12 blocked drafts (long enough to be cut at 500).
python3 - <<'PY'
import json
blocked = [{"id": f"draft-private-{i:02d}", "reason": r} for i, r in enumerate(
    ["dedup private-skill-name-x"] * 5 + ["lint description-yaml-unsafe"] * 4 + ["proposal mixed-payload", "already-exists private-skill-name-y", "Weird/Reason x"])]
print(json.dumps({"mode": "auto", "autonomy": "active", "providers": ["claude"], "provider": "claude",
                  "installed": ["private-skill-name-installed"], "blocked": blocked,
                  "newly_blocked": ["draft-private-00", "draft-private-11"], "would_install": [],
                  "dry_run": False, "deferred": 3, "failed": 0, "pending": 14,
                  "require_prescreen": True, "unscreened": 0, "prescreen_archived": [{"id": "draft-private-z", "verdict": "reject"}]}))
PY
SH53
chmod +x "$AI53"
run53() { # <promotion-rc>
  CCC_STATE_DIR="$STATE53" CLAUDE_PROJECTS_DIR="$TMP/projects53" CCC_PUSH_SPOOL="$TMP/spool53" \
    CCC_SKILL_REVIEW_CMD="$REVIEW" CCC_SKILL_SCAN_CMD="$SCAN" SCAN_TOUCH="$TMP/scan53.touched" \
    CCC_SKILL_PROMOTION_CMD="$PROMOTER" PROMOTION_TOUCH="$TMP/promotion53.touched" \
    PROMOTION_RUN_OUT="$PROMO53" PROMOTION_RUN_RC="$1" \
    CCC_SKILL_AUTOINSTALL_CMD="$AI53" CCC_SKILL_AUTOSAVE_MODE=auto \
    CLAUDE_SKILLS_DIR="$TMP/skills53" CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15 \
    CCC_NODE=testnode bash "$AUTOSAVE" run >/dev/null 2>&1
}
run53 2
LOG53="$STATE53/skill-autosave.log"
ok "#2843: a failing promotion run (staging errors, rc=2) still logs whole counts and code tallies" \
  'grep -q " promotion-stage-counts mode=run status=none staged=1 blocked=30 blocked_codes=description_trigger_missing:9,other:1,usage_unproven:20 errors=2 error_codes=publish_failed:2 repaired=1$" "$LOG53"'
ok "#2843: the existing failed line is unchanged" 'grep -q " promotion-stage failed (non-fatal) code=unknown$" "$LOG53"'
: > "$LOG53"
run53 0
ok "#2843: the raw promotion-stage line is kept (cut at 500) alongside the count line" \
  'grep -q " promotion-stage {" "$LOG53" && grep -q " promotion-stage-counts mode=run .* blocked=30 " "$LOG53"'
ok "#2843: autoinstall count line — counts plus first-word reason tallies" \
  'grep -q " autoinstall-counts installed=1 blocked=12 blocked_reasons=already-exists:1,dedup:5,lint:4,other:1,proposal:1 newly_blocked=2 would_install=0 deferred=3 failed=0 pending=14 prescreen_archived=1 dry_run=false$" "$LOG53"'
ok "#2843: count lines never carry skill names or draft ids" \
  '! grep -E " (promotion-stage|autoinstall)-counts " "$LOG53" | qgrep "private"'
ok "#2843: count lines fit one short line" \
  '[ "$(grep -E " (promotion-stage|autoinstall)-counts " "$LOG53" | awk "length > 400" | wc -l)" = 0 ]'
# The hook path (skill-review.sh) carries its own copy of the autoinstall filter;
# both copies must stay identical so the two producers log the same format.
# shellcheck disable=SC2034  # read via eval inside ok()
filter_sweep="$(sed -n '/^autoinstall_counts()/,/^}/p' "$AUTOSAVE" | sed -n '/def n:/,/dry_run ==/p' | sed 's/^ *//')"
# shellcheck disable=SC2034  # read via eval inside ok()
filter_hook="$(sed -n '/counts_line="$(printf/,/head -n 1)"/p' "$REVIEW" | sed -n '/def n:/,/dry_run ==/p' | sed 's/^ *//')"
ok "#2843: sweep and hook autoinstall count filters are identical" \
  '[ -n "$filter_sweep" ] && [ "$filter_sweep" = "$filter_hook" ]'

echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
