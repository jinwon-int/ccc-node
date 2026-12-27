#!/usr/bin/env bash
# harness: umask-rerun
# Hermetic installer coverage: provider routing, managed Codex loader safety,
# cron idempotence, Claude hook ownership, rollback and target-user isolation.
set -uo pipefail
# Managed loader fixtures are owner-only by contract; do not inherit a 0002
# operator umask and accidentally create executable fixtures as 0775.
umask 077
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$ROOT/claude/hooks/lib/test-stub.sh"
# Inherited installer env aborts this suite outright on a live node -- it never
# reaches its summary, so all 60 assertions are lost (#1023).
ccc_test_reset_hook_env

pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; echo "  cond: $2"; fi; }

home="$TMP/home"
claude_dir="$home/.claude"
hooks="$claude_dir/hooks"
state="$claude_dir/state"
codex_home="$home/.codex"
nunchi_home="$home/.nunchi"
fake_bin="$TMP/bin"
cron_store="$TMP/crontab"
piri_sessions="$home/.piri/agent/sessions"
mkdir -p "$hooks/nunchi" "$state" "$codex_home/sessions" "$piri_sessions" \
  "$home/.claude/projects" "$home/.local/bin" "$nunchi_home" "$fake_bin"
cp "$ROOT"/claude/hooks/nunchi/{codex-loader.py,nunchi.py,judge-batch.py,wiki-promote.py,judge-verdict.schema.json,codex-feed.sh,session-tail.py,feed-receipt.py,journal-feed.py,piri-feed.sh,danso-feed.sh,ingest-cron.sh,bridge-journal.py,feed-common.sh,bench.sh,bench-qset.tsv,sessionstart.sh,mempalace-refresh.sh,gotgan.py,gotgan_vectors.py,session_redact.py,gotgan-refresh.sh} "$hooks/nunchi/"
cp "$ROOT/claude/hooks/scan-injection.sh" "$hooks/scan-injection.sh"
# session-tail.py and the feed prompts use the shared trajectory renderer that
# setup.sh's hook-tree walk deploys under hooks/lib/ (#2388).
mkdir -p "$hooks/lib"
cp "$ROOT/claude/hooks/lib/trajectory_render.py" "$hooks/lib/trajectory_render.py"
# setup.sh installs bridge/utils/secure_fs.py verbatim as hooks/ccc_secure_fs.py;
# nunchi.py/judge-batch.py/wiki-promote.py import it from the hooks root (#1508),
# so the fixture must ship it the same way a real node does.
cp "$ROOT/bridge/utils/secure_fs.py" "$hooks/ccc_secure_fs.py"
chmod 644 "$hooks/ccc_secure_fs.py"
chmod 700 "$hooks/nunchi/codex-loader.py" "$hooks/nunchi/nunchi.py" "$hooks/scan-injection.sh"
chmod 755 "$hooks/nunchi"/*.sh

cat > "$hooks/load-memory.sh" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' '{"hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":"INSTALLER_BASE_SENTINEL"}}'
EOF
chmod 700 "$hooks/load-memory.sh"

cat > "$claude_dir/settings.local.json" <<JSON
{"hooks":{"SessionStart":[
  {"hooks":[{"type":"command","command":"bash /root/nunchi/sessionstart.sh"}]},
  {"hooks":[{"type":"command","command":"bash $hooks/nunchi/sessionstart.sh"}]},
  {"hooks":[{"type":"command","command":"bash $hooks/load-memory.sh"}]}
]}}
JSON

write_exec_stub "$home/.local/bin/mempalace" <<'SH'
[ -z "${CCC_TEST_MEMPALACE_CAPTURE:-}" ] || printf '%s\n' "$*" > "$CCC_TEST_MEMPALACE_CAPTURE"
exit 0
SH
write_exec_stub "$fake_bin/crontab" <<'SH'
store="${CCC_TEST_CRONTAB_STORE:?}"
if [ "${1:-}" = "-l" ]; then
  [ -f "$store" ] && cat "$store"
  exit 0
fi
if [ "${1:-}" = "-" ]; then
  cat > "$store.tmp"
  mv "$store.tmp" "$store"
else
  cp "$1" "$store"
fi
SH

common_env=(
  HOME="$home"
  CCC_CLAUDE_DIR="$claude_dir"
  CCC_STATE_DIR="$state"
  CODEX_HOME="$codex_home"
  NUNCHI_HOME="$nunchi_home"
  NUNCHI_DB="$nunchi_home/facts.db"
  NUNCHI_SNAPSHOT="$nunchi_home/snapshot.md"
  CCC_TEST_CRONTAB_STORE="$cron_store"
  CCC_CRONTAB_CMD="$fake_bin/crontab"
)

run_install() {
  env "${common_env[@]}" bash "$ROOT/scripts/install-nunchi.sh" "$@"
}

out="$(run_install --apply --codex 2>&1)"; rc=$?
ok "--apply --codex enables an owner-only mode marker" \
  '[ "$rc" = 0 ] && [ "$(cat "$state/nunchi.mode")" = on ] && [ "$(stat -c %a "$state/nunchi.mode")" = 600 ]'
ok "Codex apply writes one feed, managed refresh and bench cron" \
  '[ "$(grep -c "nunchi:#816" "$cron_store")" = 3 ] && grep -q "codex-feed.sh" "$cron_store" && grep -q "mempalace-refresh.sh codex $codex_home/sessions" "$cron_store"'
ok "Codex apply removes standalone nunchi hooks but preserves the canonical loader" \
  '! grep -q "nunchi/sessionstart.sh" "$claude_dir/settings.local.json" && grep -q "load-memory.sh" "$claude_dir/settings.local.json"'

# --- generation stamp (#1081): every managed line carries the content hash of
# install-nunchi.sh, so ccc-doctor can detect entries frozen at an older
# installer. Appended after the marker; strip_cron matches by substring.
# shellcheck source=/dev/null
. "$ROOT/scripts/lib/installer-gen-stamp.sh"
# shellcheck disable=SC2034  # want_gen is read via eval inside ok()
want_gen="$(ccc_installer_gen_stamp "$ROOT/scripts/install-nunchi.sh")"
ok "all three managed cron lines carry the gen stamp" \
  '[ "$(grep -cE "nunchi:#816 gen=h_[0-9a-f]{12}$" "$cron_store")" = 3 ]'
ok "gen stamp matches installer content" \
  '[ "$(grep -cF "gen=$want_gen" "$cron_store")" = 3 ]'

# --- install record (#1081 phase 2): self-update replay material. The record
# must materialize the RESOLVED provider, not the ambient env.
# shellcheck disable=SC2034  # nrec is read via eval inside ok()
nrec="$state/install-nunchi.json"
ok "apply writes an install record with resolved provider argv" \
  'jq -e ".schema==\"ccc.install-record.v1\" and .marker==\"# nunchi:#816\" and .gen==\"$want_gen\" and .argv==[\"--apply\",\"--codex\"]" "$nrec" >/dev/null'
ok "install record is owner-only" '[ "$(stat -c %a "$nrec")" = 600 ]'
refresh_capture="$TMP/codex-refresh.args"
CCC_TEST_MEMPALACE_CAPTURE="$refresh_capture" HOME="$home" \
  PATH="/usr/bin:/bin" CCC_STATE_DIR="$state" NUNCHI_HOME="$nunchi_home" \
  CCC_NUNCHI_MEMPALACE_CLI="$home/.local/bin/mempalace" \
  bash "$hooks/nunchi/mempalace-refresh.sh" codex "$codex_home/sessions" >/dev/null 2>&1; rc=$?
ok "Codex refresh uses the native incremental conversation miner with --wing codex" \
  '[ "$rc" = 0 ] && grep -qx "mine $codex_home/sessions --mode convos --wing codex" "$refresh_capture" && jq -e '\'' .provider == "codex" and .state == "ok" and .exit_code == 0 '\'' "$nunchi_home/mempalace-refresh.status.json" >/dev/null'

# --- Judge batch cron (#1204): opt-in via --judge, a 4th managed line that is
# dry-run by design (no NUNCHI_JUDGE_APPLY — flipping to apply is a fresh,
# per-node approval, never an installer default).
out="$(run_install --apply --codex --judge 2>&1)"; rc=$?
ok "--judge adds a managed hourly judge-batch cron alongside feed/refresh/bench" \
  '[ "$rc" = 0 ] && [ "$(grep -c "nunchi:#816" "$cron_store")" = 4 ] && grep "judge-batch.py" "$cron_store" | qgrep "^41 \\* \\* \\* \\* "'
ok "judge cron is dry-run only (no APPLY env) and keeps the gen stamp" \
  '! grep "judge-batch.py" "$cron_store" | qgrep "NUNCHI_JUDGE_APPLY" && grep "judge-batch.py" "$cron_store" | qgrep -E "gen=h_[0-9a-f]{12}$"'
# The install record is what self-update replays. If --judge is not
# materialized there, the replay runs a plain --apply, strip_cron drops every
# managed line, and only the recorded flags re-add them — so the judge cron
# disappears with no error. Measured 2026-08-25 (#1264): live on 1 of 11 fleet
# nodes although every node had the script and a non-empty review queue.
ok "install record materializes --judge so a self-update replay keeps the cron" \
  'jq -e ".argv==[\"--apply\",\"--codex\",\"--judge\"]" "$nrec" >/dev/null'
ok "replaying the recorded argv preserves the judge cron line" \
  'run_install --apply --codex --judge >/dev/null 2>&1 && [ "$(grep -c "judge-batch.py" "$cron_store")" = 1 ]'
# A re-apply that genuinely drops --judge is opt-OUT, not replay: the line is
# removed on purpose. This asserts the removal path, which the previous
# revision of this case claimed to be survival while asserting a count of 0.
# Since #2759 a drop has to be acknowledged (--allow-drop-optins) — an
# unacknowledged one is refused, see the opt-in drop guard section at the
# end. Every later case that steps an opt-in down on purpose passes it too.
ok "a deliberate re-apply without --judge removes the judge cron" \
  'run_install --apply --codex --allow-drop-optins >/dev/null 2>&1 && [ "$(grep -c "judge-batch.py" "$cron_store")" = 0 ]'
ok "opting out also drops --judge from the install record" \
  'jq -e ".argv==[\"--apply\",\"--codex\"]" "$nrec" >/dev/null'

# --- Judge provider passthrough: NUNCHI_JUDGE_PROVIDER lands in the managed
# cron line so strip_cron/replay cannot silently revert the opted-in backend,
# and an invalid value is a hard installer error (not a fail-closed cron).
out="$(CCC_NUNCHI_JUDGE_PROVIDER=typesafe run_install --apply --codex --judge 2>&1)"; rc=$?
ok "CCC_NUNCHI_JUDGE_PROVIDER=typesafe lands in the judge cron line" \
  '[ "$rc" = 0 ] && grep "judge-batch.py" "$cron_store" | qgrep "NUNCHI_JUDGE_PROVIDER=typesafe"'
ok "provider passthrough is reported by the installer" \
  'grep -q "provider typesafe" <<<"$out"'
ok "replay with the same env keeps exactly one provider-stamped judge line" \
  'CCC_NUNCHI_JUDGE_PROVIDER=typesafe run_install --apply --codex --judge >/dev/null 2>&1 && [ "$(grep -c "NUNCHI_JUDGE_PROVIDER=typesafe.*judge-batch.py\|judge-batch.py.*NUNCHI_JUDGE_PROVIDER=typesafe" "$cron_store")" = 1 ]'
out="$(CCC_NUNCHI_JUDGE_PROVIDER=bogus run_install --apply --codex --judge 2>&1)"; rc=$?
ok "invalid provider value is a hard error (exit 2), cron untouched" \
  '[ "$rc" = 2 ] && ! grep -q "NUNCHI_JUDGE_PROVIDER=bogus" "$cron_store"'

# --- Judge confidence gate passthrough: the gate only matters in apply mode
# (dry-run never mutates), but the env must survive strip_cron/replay exactly
# like the provider stamp, and a non-numeric or out-of-range value must be a
# hard installer error rather than a silently gate-less apply cron.
out="$(CCC_NUNCHI_JUDGE_PROVIDER=typesafe CCC_NUNCHI_JUDGE_MIN_CONFIDENCE=0.5 run_install --apply --codex --judge-apply 2>&1)"; rc=$?
ok "MIN_CONFIDENCE=0.5 lands alongside APPLY + provider in the judge cron line" \
  '[ "$rc" = 0 ] && grep "judge-batch.py" "$cron_store" | qgrep "NUNCHI_JUDGE_APPLY=1.*NUNCHI_JUDGE_PROVIDER=typesafe.*NUNCHI_JUDGE_MIN_CONFIDENCE=0.5\|NUNCHI_JUDGE_PROVIDER=typesafe.*NUNCHI_JUDGE_MIN_CONFIDENCE=0.5.*NUNCHI_JUDGE_APPLY=1\|NUNCHI_JUDGE_MIN_CONFIDENCE=0.5.*NUNCHI_JUDGE_PROVIDER=typesafe.*NUNCHI_JUDGE_APPLY=1"'
ok "replay with the same env keeps exactly one gate-stamped judge line" \
  'CCC_NUNCHI_JUDGE_PROVIDER=typesafe CCC_NUNCHI_JUDGE_MIN_CONFIDENCE=0.5 run_install --apply --codex --judge-apply >/dev/null 2>&1 && [ "$(grep -c "NUNCHI_JUDGE_MIN_CONFIDENCE=0.5.*judge-batch.py\|judge-batch.py.*NUNCHI_JUDGE_MIN_CONFIDENCE=0.5" "$cron_store")" = 1 ]'
for bad in 0 1.5 abc -0.5; do
  out="$(CCC_NUNCHI_JUDGE_MIN_CONFIDENCE=$bad run_install --apply --codex --judge 2>&1)"; rc=$?
  # shellcheck disable=SC2034  # rc/out are read via eval inside ok()
  ok "MIN_CONFIDENCE=$bad is a hard error (exit 2), cron untouched" \
    '[ "$rc" = 2 ] && ! grep -q "NUNCHI_JUDGE_MIN_CONFIDENCE=$bad " "$cron_store"'
done

# --- #2271: auto-mode judge is Claude-only; the GPT fallback is opt-in -------
out="$(run_install --apply --codex --judge --allow-drop-optins 2>&1)"; rc=$?
ok "a Codex-runtime node stamps NUNCHI_JUDGE_PROVIDER=codex on the judge line" \
  '[ "$rc" = 0 ] && grep "judge-batch.py" "$cron_store" | qgrep "NUNCHI_JUDGE_PROVIDER=codex "'
out="$(run_install --apply --claude --judge 2>&1)"; rc=$?
ok "a Claude node keeps auto (no provider stamp) and no Codex fallback" \
  '[ "$rc" = 0 ] && ! grep "judge-batch.py" "$cron_store" | qgrep "NUNCHI_JUDGE_PROVIDER=" && ! grep "judge-batch.py" "$cron_store" | qgrep "NUNCHI_JUDGE_CODEX_FALLBACK"'
out="$(CCC_NUNCHI_JUDGE_CODEX_FALLBACK=1 run_install --apply --claude --judge 2>&1)"; rc=$?
ok "CCC_NUNCHI_JUDGE_CODEX_FALLBACK=1 opts the judge line into the Codex fallback" \
  '[ "$rc" = 0 ] && grep "judge-batch.py" "$cron_store" | qgrep "NUNCHI_JUDGE_CODEX_FALLBACK=1 "'
out="$(CCC_NUNCHI_JUDGE_CODEX_FALLBACK=yes run_install --apply --claude --judge 2>&1)"; rc=$?
ok "an invalid CCC_NUNCHI_JUDGE_CODEX_FALLBACK is a hard error (exit 2)" '[ "$rc" = 2 ]'
run_install --apply --codex --judge >/dev/null 2>&1

# --- APPLY mode (#1264): dry-run is the default and apply is opt-in per node.
# The flag exists so an approved apply pilot SURVIVES a re-apply — before it,
# the only way to enable apply was hand-editing the managed cron line, which
# strip_cron rewrites, silently switching the pilot back off.
out="$(run_install --apply --codex --judge-apply 2>&1)"; rc=$?
ok "--judge-apply puts NUNCHI_JUDGE_APPLY=1 on the judge cron line" \
  '[ "$rc" = 0 ] && grep "judge-batch.py" "$cron_store" | qgrep "NUNCHI_JUDGE_APPLY=1"'
ok "--judge-apply implies --judge (one judge line, not zero or two)" \
  '[ "$(grep -c "judge-batch.py" "$cron_store")" = 1 ]'
ok "--judge-apply announces that it mutates the store" 'grep -q "APPLY — mutates the fact store" <<<"$out"'
ok "install record materializes --judge-apply, not the weaker --judge" \
  'jq -e ".argv==[\"--apply\",\"--codex\",\"--judge-apply\"]" "$nrec" >/dev/null'
ok "replaying the recorded argv keeps APPLY (no silent downgrade to dry-run)" \
  'run_install --apply --codex --judge-apply >/dev/null 2>&1 && grep "judge-batch.py" "$cron_store" | qgrep "NUNCHI_JUDGE_APPLY=1"'
# Stepping back down to plain --judge must actually disarm the cron.
out="$(run_install --apply --codex --judge --allow-drop-optins 2>&1)"; rc=$?
ok "re-applying with plain --judge disarms APPLY on the cron line" \
  '[ "$rc" = 0 ] && grep -q "judge-batch.py" "$cron_store" && ! grep "judge-batch.py" "$cron_store" | qgrep "NUNCHI_JUDGE_APPLY"'
ok "stepping down also rewrites the install record to --judge" \
  'jq -e ".argv==[\"--apply\",\"--codex\",\"--judge\"]" "$nrec" >/dev/null'
run_install --apply --codex --allow-drop-optins >/dev/null 2>&1

# --- Wiki-promote batch (#1447): opt-in via --wiki-promote, a 5th managed line
# that is ALWAYS dry-run on the cron by design — APPLY queues fleet facts for
# human wiki-record review, so flipping it is a fresh, per-node approval.
out="$(run_install --apply --codex --wiki-promote 2>&1)"; rc=$?
ok "--wiki-promote adds a managed weekly wiki-promote cron alongside feed/refresh/bench" \
  '[ "$rc" = 0 ] && [ "$(grep -c "nunchi:#816" "$cron_store")" = 4 ] && grep -q "wiki-promote.py" "$cron_store" && ! grep -q "judge-batch.py" "$cron_store"'
ok "wiki-promote cron is weekly Mon 06:40, dry-run only, with the gen stamp" \
  'grep "wiki-promote.py" "$cron_store" | qgrep -E "^40 6 \\* \\* 1 " && ! grep "wiki-promote.py" "$cron_store" | qgrep "NUNCHI_WIKI_PROMOTE_APPLY" && grep "wiki-promote.py" "$cron_store" | qgrep -E "gen=h_[0-9a-f]{12}$"'
# Same silent-revert class as --judge (#1264): the record must materialize the
# flag or a self-update replay deletes the cron with no error.
ok "install record materializes --wiki-promote so a self-update replay keeps the cron" \
  'jq -e ".argv==[\"--apply\",\"--codex\",\"--wiki-promote\"]" "$nrec" >/dev/null'
ok "replaying the recorded argv preserves the wiki-promote cron line" \
  'run_install --apply --codex --wiki-promote >/dev/null 2>&1 && [ "$(grep -c "wiki-promote.py" "$cron_store")" = 1 ]'
ok "a deliberate re-apply without --wiki-promote removes the wiki-promote cron" \
  'run_install --apply --codex --allow-drop-optins >/dev/null 2>&1 && [ "$(grep -c "wiki-promote.py" "$cron_store")" = 0 ]'
ok "opting out also drops --wiki-promote from the install record" \
  'jq -e ".argv==[\"--apply\",\"--codex\"]" "$nrec" >/dev/null'

# --- Wiki-promote APPLY mode: same approval-must-survive-replay contract as
# --judge-apply (#1264) — the flag materializes NUNCHI_WIKI_PROMOTE_APPLY=1 on
# the cron line so an approved pilot cannot be silently switched back off.
out="$(run_install --apply --codex --wiki-promote-apply 2>&1)"; rc=$?
ok "--wiki-promote-apply puts NUNCHI_WIKI_PROMOTE_APPLY=1 on the cron line" \
  '[ "$rc" = 0 ] && grep "wiki-promote.py" "$cron_store" | qgrep "NUNCHI_WIKI_PROMOTE_APPLY=1"'
ok "--wiki-promote-apply implies --wiki-promote (one line, not zero or two)" \
  '[ "$(grep -c "wiki-promote.py" "$cron_store")" = 1 ]'
ok "--wiki-promote-apply announces that it writes the queue" 'grep -q "APPLY — writes the wiki-candidates queue" <<<"$out"'
ok "install record materializes --wiki-promote-apply, not the weaker flag" \
  'jq -e ".argv==[\"--apply\",\"--codex\",\"--wiki-promote-apply\"]" "$nrec" >/dev/null'
ok "replaying the recorded argv keeps APPLY (no silent downgrade to dry-run)" \
  'run_install --apply --codex --wiki-promote-apply >/dev/null 2>&1 && grep "wiki-promote.py" "$cron_store" | qgrep "NUNCHI_WIKI_PROMOTE_APPLY=1"'
out="$(run_install --apply --codex --wiki-promote --allow-drop-optins 2>&1)"; rc=$?
ok "re-applying with plain --wiki-promote disarms APPLY on the cron line" \
  '[ "$rc" = 0 ] && grep -q "wiki-promote.py" "$cron_store" && ! grep "wiki-promote.py" "$cron_store" | qgrep "NUNCHI_WIKI_PROMOTE_APPLY"'
ok "stepping down also rewrites the install record to --wiki-promote" \
  'jq -e ".argv==[\"--apply\",\"--codex\",\"--wiki-promote\"]" "$nrec" >/dev/null'
run_install --apply --codex --allow-drop-optins >/dev/null 2>&1

# --- Conflict-sweep (#2479): opt-in daily line. Flag-only by construction
# (review=1 + pair ledger, never closes), so the cron always runs --apply and
# there is no separate APPLY flag. Same replay contract as --judge (#1264).
unset NUNCHI_SYNTH_ORDER NUNCHI_PIRI NUNCHI_PIRI_ARGS NUNCHI_SYNTH_CLAUDE_MODEL CCC_NUNCHI_CONFLICT_SWEEP
ok "plain --apply installs no conflict-sweep line (opt-in)" \
  '! grep -q " conflict-sweep " "$cron_store"'
out="$(run_install --apply --codex --conflict-sweep 2>&1)"; rc=$?
ok "--conflict-sweep adds a 4th managed line, daily 04:53" \
  '[ "$rc" = 0 ] && [ "$(grep -c "nunchi:#816" "$cron_store")" = 4 ] && grep " conflict-sweep " "$cron_store" | qgrep -E "^53 4 \\* \\* \\* "'
ok "conflict-sweep line runs the installed nunchi.py with the exact args, log and gen stamp" \
  'grep -qE "nunchi/nunchi\\.py conflict-sweep --apply --since-days 2 --max-pairs 100 >> [^ ]*/\\.nunchi/conflict-sweep\\.cron\\.log 2>&1 # nunchi:#816 gen=h_[0-9a-f]{12}$" "$cron_store"'
ok "conflict-sweep line carries the store env like the judge line" \
  'grep " conflict-sweep " "$cron_store" | qgrep "CCC_STATE_DIR=$state NUNCHI_HOME=$nunchi_home NUNCHI_DB=$nunchi_home/facts.db NUNCHI_SNAPSHOT=$nunchi_home/snapshot.md "'
ok "--conflict-sweep announces flag-only behaviour" 'grep -q "daily conflict-sweep cron added (04:53, flag review=1 only, never closes)" <<<"$out"'
ok "status counts the conflict-sweep line" 'grep -q "^conflict_sweep_cron: 1 line(s)" <<<"$out"'
ok "install record materializes --conflict-sweep so a self-update replay keeps it" \
  'jq -e ".argv==[\"--apply\",\"--codex\",\"--conflict-sweep\"]" "$nrec" >/dev/null'
ok "replaying the recorded argv keeps exactly one conflict-sweep line" \
  'run_install --apply --codex --conflict-sweep >/dev/null 2>&1 && [ "$(grep -c " conflict-sweep " "$cron_store")" = 1 ]'
# The rendered argv must be one the subcommand accepts. Run it LLM-free
# (--judge none, no --apply) against the fixture DB the apply just initialised.
# shellcheck disable=SC2034  # sweep_argv is read via eval inside ok()
sweep_argv="$(grep " conflict-sweep " "$cron_store" | python3 -c '
import shlex, sys
toks = shlex.split(sys.stdin.read().split(" # nunchi:#816")[0].split(None, 5)[5])
i = next(n for n, t in enumerate(toks) if "=" not in t)
cmd = toks[i:toks.index(">>")]
print(" ".join(cmd[2:]))')"
ok "rendered argv is conflict-sweep --apply --since-days 2 --max-pairs 100" \
  '[ "$sweep_argv" = "conflict-sweep --apply --since-days 2 --max-pairs 100" ]'
env HOME="$home" NUNCHI_HOME="$nunchi_home" NUNCHI_DB="$nunchi_home/facts.db" NUNCHI_SNAPSHOT="$nunchi_home/snapshot.md" \
  python3 "$hooks/nunchi/nunchi.py" conflict-sweep --since-days 2 --max-pairs 100 --judge none >/dev/null 2>&1; rc=$?
ok "the installed subcommand accepts those args (LLM-free dry run exits 0)" '[ "$rc" = 0 ]'
ok "a deliberate re-apply without --conflict-sweep removes the line" \
  'run_install --apply --codex --allow-drop-optins >/dev/null 2>&1 && [ "$(grep -c " conflict-sweep " "$cron_store")" = 0 ]'
ok "opting out also drops --conflict-sweep from the install record" \
  'jq -e ".argv==[\"--apply\",\"--codex\"]" "$nrec" >/dev/null'
out="$(CCC_NUNCHI_CONFLICT_SWEEP=1 run_install --apply --codex 2>&1)"; rc=$?
ok "CCC_NUNCHI_CONFLICT_SWEEP=1 enables the line without the flag" \
  '[ "$rc" = 0 ] && [ "$(grep -c " conflict-sweep " "$cron_store")" = 1 ]'
ok "the env form is materialized as --conflict-sweep in the record" \
  'jq -e ".argv==[\"--apply\",\"--codex\",\"--conflict-sweep\"]" "$nrec" >/dev/null'
cp "$cron_store" "$TMP/cron.before"
out="$(CCC_NUNCHI_CONFLICT_SWEEP=yes run_install --apply --codex 2>&1)"; rc=$?
ok "an invalid CCC_NUNCHI_CONFLICT_SWEEP exits 2 and leaves the crontab untouched" \
  '[ "$rc" = 2 ] && grep -q "CCC_NUNCHI_CONFLICT_SWEEP=.yes. invalid (0|1)" <<<"$out" && cmp -s "$TMP/cron.before" "$cron_store"'
out="$(NUNCHI_SYNTH_ORDER="piri,claude" NUNCHI_PIRI_ARGS="--provider openai-codex --model gpt-x" run_install --apply --codex --conflict-sweep 2>&1)"; rc=$?
ok "per-node synthesis knobs set at install time are stamped on the sweep line" \
  '[ "$rc" = 0 ] && grep " conflict-sweep " "$cron_store" | qgrep "NUNCHI_SYNTH_ORDER=piri,claude NUNCHI_PIRI_ARGS='"'"'--provider openai-codex --model gpt-x'"'"' "'
ok "synthesis knobs stay off the other managed lines" \
  '[ "$(grep -c "NUNCHI_SYNTH_ORDER" "$cron_store")" = 1 ]'
out="$(NUNCHI_SYNTH_CLAUDE_MODEL=claude-haiku-5-5 run_install --apply --codex --conflict-sweep 2>&1)"; rc=$?
ok "#2824 a pinned claude synthesis model is stamped on the sweep line" \
  '[ "$rc" = 0 ] && grep " conflict-sweep " "$cron_store" | qgrep "NUNCHI_SYNTH_CLAUDE_MODEL=claude-haiku-5-5 "'
# A hook tree older than #2474 has no subcommand: refuse BEFORE strip_cron so
# the node keeps its previous managed lines instead of a half re-render.
cp "$hooks/nunchi/nunchi.py" "$TMP/nunchi.py.keep"
sed 's/"conflict-sweep"/"conflict-sweep-gone"/' "$TMP/nunchi.py.keep" > "$hooks/nunchi/nunchi.py"
cp "$cron_store" "$TMP/cron.before"
out="$(run_install --apply --codex --conflict-sweep 2>&1)"; rc=$?
ok "stale hooks without the subcommand: exit 2, crontab untouched" \
  '[ "$rc" = 2 ] && grep -q "has no conflict-sweep subcommand" <<<"$out" && cmp -s "$TMP/cron.before" "$cron_store"'
cp "$TMP/nunchi.py.keep" "$hooks/nunchi/nunchi.py"
run_install --apply --codex --allow-drop-optins >/dev/null 2>&1

# --- Piri lane: Piri has no distill feed, so its lane runs a per-session
# extractor (piri-feed.sh) and mines transcripts with the conversation miner
# attributed to the piri wing (--wing piri), mirroring the Codex lane.
out="$(run_install --apply --piri 2>&1)"; rc=$?
ok "--apply --piri enables an owner-only mode marker" \
  '[ "$rc" = 0 ] && [ "$(cat "$state/nunchi.mode")" = on ] && [ "$(stat -c %a "$state/nunchi.mode")" = 600 ]'
ok "Piri apply writes feed, refresh and bench cron and atomically drops the codex lane" \
  '[ "$(grep -c "nunchi:#816" "$cron_store")" = 3 ] && grep -q "piri-feed.sh" "$cron_store" && grep -q "mempalace-refresh.sh piri $piri_sessions" "$cron_store" && ! grep -q "codex-feed.sh" "$cron_store"'
ok "Piri apply keeps the standalone nunchi hook removed (no Claude SessionStart path)" \
  '! grep -q "nunchi/sessionstart.sh" "$claude_dir/settings.local.json"'

# --- Piri feed extractor CLI wiring: cron's bare PATH has no piri entry, so
# an unpinned feed cron was a silent no-op on real nodes. The installer must
# resolve a runnable CLI and pin CCC_PIRI_CLI_PATH into the cron line.
write_exec_stub "$fake_bin/piri-real.sh" <<'SH'
exit 0
SH
out="$(CCC_PIRI_REAL_CLI_PATH="$fake_bin/piri-real.sh" run_install --apply --piri 2>&1)"; rc=$?
ok "Piri apply pins the resolved extractor CLI into the feed cron" \
  '[ "$rc" = 0 ] && grep -q "CCC_PIRI_CLI_PATH=$fake_bin/piri-real.sh" "$cron_store"'
ok "Piri apply with a resolvable CLI does not warn" \
  '! grep -q "no runnable Piri CLI" <<<"$out"'
out="$(CCC_PIRI_REAL_CLI_PATH='' CCC_PIRI_CLI_PATH='' CCC_PIRI_DEFAULT_CLI_PATH="$fake_bin/absent.sh" PATH="$fake_bin:/usr/bin:/bin" run_install --apply --piri 2>&1)"; rc=$?
ok "Piri apply without any runnable CLI warns loudly instead of installing a dead cron" \
  '[ "$rc" = 0 ] && grep -q "no runnable Piri CLI" <<<"$out"'
ok "Piri apply without a CLI leaves the feed cron unpinned" \
  '! grep -q "CCC_PIRI_CLI_PATH" "$cron_store"'
out="$(env -i HOME="$home" PATH="/usr/bin:/bin" CCC_STATE_DIR="$state" NUNCHI_HOME="$nunchi_home" NUNCHI_DB="$nunchi_home/facts.db" NUNCHI_SNAPSHOT="$nunchi_home/snapshot.md" bash "$hooks/nunchi/piri-feed.sh" 2>&1)"; rc=$?
ok "piri-feed without a runnable CLI still exits 0 but now says so" \
  '[ "$rc" = 0 ] && grep -q "Piri CLI not runnable" <<<"$out"'
mkdir -p "$TMP/piri-dir-cwd/piri"
out="$(cd "$TMP/piri-dir-cwd" && env -i HOME="$home" PATH="/usr/bin:/bin" CCC_STATE_DIR="$state" NUNCHI_HOME="$nunchi_home" NUNCHI_DB="$nunchi_home/facts.db" NUNCHI_SNAPSHOT="$nunchi_home/snapshot.md" bash "$hooks/nunchi/piri-feed.sh" 2>&1)"; rc=$?
ok "piri-feed guard rejects an executable ./piri directory (checkout-root false positive)" \
  '[ "$rc" = 0 ] && grep -q "Piri CLI not runnable" <<<"$out"'
piri_refresh_capture="$TMP/piri-refresh.args"
CCC_TEST_MEMPALACE_CAPTURE="$piri_refresh_capture" HOME="$home" \
  PATH="/usr/bin:/bin" CCC_STATE_DIR="$state" NUNCHI_HOME="$nunchi_home" \
  CCC_NUNCHI_MEMPALACE_CLI="$home/.local/bin/mempalace" \
  bash "$hooks/nunchi/mempalace-refresh.sh" piri "$piri_sessions" >/dev/null 2>&1; rc=$?
ok "Piri refresh uses the conversation miner attributed to the piri wing" \
  '[ "$rc" = 0 ] && grep -qx "mine $piri_sessions --mode convos --wing piri" "$piri_refresh_capture" && jq -e '\''.provider == "piri" and .state == "ok" and .exit_code == 0 '\'' "$nunchi_home/mempalace-refresh.status.json" >/dev/null'
out="$(run_install 2>&1)"; rc=$?
ok "non-scoped status keeps reading the node-global collection status file" \
  '[ "$rc" = 0 ] && grep -q "^collection: state=ok exit_code=0 finished_at=" <<<"$out"'

# Danso lane (#1698). Before this, --danso did not exist and auto-detection
# never consulted CCC_AGENT_PROVIDER, so a Danso node silently kept whichever
# feed predated the switch — gongmyoung 6 days, soonwook 43 days at ingested:0.
out="$(run_install --apply --danso 2>&1)"; rc=$?
ok "--apply --danso installs the danso feed lane" \
  '[ "$rc" = 0 ] && grep -q "danso-feed.sh" "$cron_store" && ! grep -q "piri-feed.sh\|codex-feed.sh\|ingest-cron.sh" "$cron_store"'
ok "danso status reports the configured lane" \
  'grep -q "^provider: configured=danso " <<<"$(run_install 2>&1)"'
# CCC_DANSO_STATE_DIR is unset here, so the sweep dir is absent and the hourly
# refresh is skipped rather than wired to a wrong tree.
ok "danso apply skips the mempalace refresh without a declared state dir" \
  '! grep -q "mempalace-refresh.sh danso" "$cron_store"'
# mempalace-refresh must still ACCEPT danso, or a node that does declare a state
# dir would fail `usage` every hour.
CCC_TEST_MEMPALACE_CAPTURE="$TMP/danso-refresh.args" HOME="$home" \
  PATH="/usr/bin:/bin" CCC_STATE_DIR="$state" NUNCHI_HOME="$nunchi_home" \
  CCC_NUNCHI_MEMPALACE_CLI="$home/.local/bin/mempalace" \
  bash "$hooks/nunchi/mempalace-refresh.sh" danso "$piri_sessions" >/dev/null 2>&1; rc=$?
ok "danso refresh is accepted and takes the generic sweep (no verified wing)" \
  '[ "$rc" = 0 ] && grep -qx "sweep $piri_sessions" "$TMP/danso-refresh.args"'

# Auto-detection must honour the node's own declaration before probing.
out="$(env "${common_env[@]}" CCC_AGENT_PROVIDER=danso \
  bash "$ROOT/scripts/install-nunchi.sh" --apply 2>&1)"; rc=$?
ok "auto-detection resolves the danso lane from CCC_AGENT_PROVIDER" \
  '[ "$rc" = 0 ] && grep -q "danso-feed.sh" "$cron_store"'
out="$(env "${common_env[@]}" CCC_AGENT_PROVIDER=piri \
  bash "$ROOT/scripts/install-nunchi.sh" --apply 2>&1)"; rc=$?
ok "re-applying after a provider switch moves the lane" \
  '[ "$rc" = 0 ] && grep -q "piri-feed.sh" "$cron_store" && ! grep -q "danso-feed.sh" "$cron_store"'
# A provider with no feed lane must not be mistaken for one; detection falls
# through to the historical probes instead of inventing a grok-feed.sh.
out="$(env "${common_env[@]}" CCC_AGENT_PROVIDER=grok \
  bash "$ROOT/scripts/install-nunchi.sh" --apply 2>&1)"; rc=$?
ok "a provider without a feed lane falls through to probing" \
  '[ "$rc" = 0 ] && ! grep -q "grok" "$cron_store"'
run_install --apply --piri >/dev/null 2>&1

# Audience-scoped Piri collection: canonical opaque direct children only,
# with one Nunchi store and one MemPalace HOME per audience.
audience_root="$TMP/audiences"
first_scope="$audience_root/private-11111111111111111111111111111111"
second_scope="$audience_root/private-22222222222222222222222222222222"
shared_scope="$audience_root/shared"
invalid_scope="$audience_root/private-raw-934719283"
mkdir -p "$first_scope/piri/sessions" "$second_scope/piri/sessions" \
  "$shared_scope/piri/sessions" "$invalid_scope/piri/sessions"
chmod 700 "$audience_root" "$first_scope" "$second_scope" "$shared_scope" "$invalid_scope"
chmod 700 "$first_scope/piri/sessions" "$second_scope/piri/sessions" \
  "$shared_scope/piri/sessions" "$invalid_scope/piri/sessions"
for scope_dir in "$first_scope" "$second_scope" "$shared_scope" "$invalid_scope"; do
  printf '%s\n' '{"type":"message","message":{"role":"user","content":"short"}}' \
    > "$scope_dir/piri/sessions/1_test.jsonl"
  chmod 600 "$scope_dir/piri/sessions/1_test.jsonl"
done
long_text="$(printf 'x%.0s' {1..260})"
printf '%s\n' "{\"type\":\"message\",\"message\":{\"role\":\"user\",\"content\":\"$long_text\"}}" \
  > "$first_scope/piri/sessions/1_test.jsonl"
chmod 600 "$first_scope/piri/sessions/1_test.jsonl"
out="$(env "${common_env[@]}" bash "$ROOT/scripts/install-nunchi.sh" \
  --apply --piri --audience-scoped "$audience_root" 2>&1)"; rc=$?
# All three managed lines must carry the scope, not just feed and refresh.
# This assertion previously expected 2 and so encoded the #827 defect: the
# bench cron ran unscoped, which made bench.sh grade $HOME/.nunchi — a store
# that stops receiving facts the moment ingest becomes scoped.
ok "scoped Piri install persists the exact audience dispatcher root in managed cron" \
  '[ "$rc" = 0 ] && [ "$(grep -c "CCC_NUNCHI_AUDIENCE_SCOPED=1" "$cron_store")" = 3 ] && [ "$(grep -c "CCC_NUNCHI_AUDIENCE_ROOT=$audience_root" "$cron_store")" = 3 ] && grep -q "audience_scoped: enabled=1 root=$audience_root" <<<"$out"'
ok "the weekly bench cron is scoped alongside the feed and refresh lines" \
  'grep "bench.sh" "$cron_store" | qgrep "CCC_NUNCHI_AUDIENCE_SCOPED=1 CCC_NUNCHI_AUDIENCE_ROOT=$audience_root"'
ok "scoped apply materializes provider and audience flags into the install record" \
  'jq -e --arg root "$audience_root" ".argv==[\"--apply\",\"--piri\",\"--audience-scoped\",\$root]" "$nrec" >/dev/null'
out="$(run_install 2>&1)"; rc=$?
ok "later installer status recovers scoped mode and root from managed cron" \
  '[ "$rc" = 0 ] && grep -q "audience_scoped: enabled=1 root=$audience_root" <<<"$out"'
write_exec_stub "$fake_bin/piri" <<'SH'
printf '%s\n' '{"honcho":[{"kind":"fact","text":"SCOPED_PROVIDER_PROVENANCE","subject":"session"}]}'
SH
HOME="$home" PATH="$fake_bin:/usr/bin:/bin" CCC_STATE_DIR="$state" \
  CCC_PIRI_CLI_PATH="$fake_bin/piri" CCC_NUNCHI_AUDIENCE_SCOPED=1 \
  CCC_NUNCHI_AUDIENCE_ROOT="$audience_root" \
  bash "$hooks/nunchi/piri-feed.sh" >/dev/null 2>&1; rc=$?
ok "scoped Piri feed creates independent seen/snapshot state for canonical audiences" \
  '[ "$rc" = 0 ] && [ -f "$first_scope/nunchi/piri-seen" ] && [ -f "$second_scope/nunchi/piri-seen" ] && [ -f "$shared_scope/nunchi/piri-seen" ]'
ok "scoped Piri feed ignores non-opaque audience names" \
  '[ ! -e "$invalid_scope/nunchi" ]'
ok "scoped Piri facts retain Piri provider provenance in their session evidence" \
  'python3 - "$first_scope/nunchi/facts.db" <<'"'"'PY'"'"'
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
assert db.execute("SELECT COUNT(*) FROM peer_facts WHERE fact=? AND evidence LIKE ?", ("SCOPED_PROVIDER_PROVENANCE", "distill:piri:%")).fetchone()[0] == 1
PY'

scoped_mp_capture="$TMP/scoped-mempalace.args"
write_exec_stub "$fake_bin/scoped-mempalace" <<'SH'
printf '%s|%s\n' "$HOME" "$*" >> "${CCC_TEST_MEMPALACE_CAPTURE:?}"
exit 0
SH
HOME="$home" PATH="$fake_bin:/usr/bin:/bin" CCC_STATE_DIR="$state" \
  CCC_NUNCHI_AUDIENCE_SCOPED=1 CCC_NUNCHI_AUDIENCE_ROOT="$audience_root" \
  CCC_NUNCHI_MEMPALACE_CLI="$fake_bin/scoped-mempalace" \
  CCC_TEST_MEMPALACE_CAPTURE="$scoped_mp_capture" \
  bash "$hooks/nunchi/mempalace-refresh.sh" piri "$audience_root" >/dev/null 2>&1; rc=$?
ok "scoped MemPalace refresh uses a distinct HOME and target for each audience" \
  '[ "$rc" = 0 ] && [ "$(wc -l < "$scoped_mp_capture")" = 3 ] && grep -q "^$first_scope/mempalace-home|mine $first_scope/piri/sessions --mode convos --wing piri$" "$scoped_mp_capture" && grep -q "^$second_scope/mempalace-home|mine $second_scope/piri/sessions --mode convos --wing piri$" "$scoped_mp_capture" && grep -q "^$shared_scope/mempalace-home|mine $shared_scope/piri/sessions --mode convos --wing piri$" "$scoped_mp_capture"'
ok "scoped MemPalace refresh never creates state for an invalid audience" \
  '[ ! -e "$invalid_scope/mempalace-home" ] && [ -f "$first_scope/nunchi/mempalace-refresh.status.json" ] && [ -f "$shared_scope/nunchi/mempalace-refresh.status.json" ]'

# #985: scoped status must aggregate per-scope refresh results — the global
# status file goes stale once the audience dispatcher owns collection.
out="$(run_install 2>&1)"; rc=$?
ok "scoped status collection row aggregates per-scope results instead of the stale global file" \
  '[ "$rc" = 0 ] && grep -q "^collection: .*shared(state=ok exit_code=0 finished_at=" <<<"$out" && grep -q "private-1111…(state=ok" <<<"$out" && grep -q "private-2222…(state=ok" <<<"$out" && ! grep -q "^collection: state=" <<<"$out"'
ok "scoped collection row never lists non-canonical audience names" \
  '! grep -q "private-raw" <<<"$out"'
printf '%s\n' '{"provider":"piri","schema":1,"state":"error","exit_code":124,"started_at":1786000000,"finished_at":1786000001}' \
  > "$second_scope/nunchi/mempalace-refresh.status.json"
chmod 600 "$second_scope/nunchi/mempalace-refresh.status.json"
out="$(run_install 2>&1)"; rc=$?
ok "scoped collection row sorts the worst state first" \
  '[ "$rc" = 0 ] && grep -q "^collection: private-2222…(state=error exit_code=124 finished_at=1786000001) " <<<"$out"'

# #1921: Claude audience-scoped collection. The installer used to refuse
# `--claude --audience-scoped` outright ("currently requires Piri"), leaving an
# audience-scoped Claude node with no re-apply path and collection frozen at 0.
# It now wires the per-session sidecar router; other scoped combos still fail.
# shellcheck disable=SC2034  # cron_before is read via eval inside ok()
cron_before="$(cat "$cron_store")"
out="$(env "${common_env[@]}" bash "$ROOT/scripts/install-nunchi.sh" \
  --apply --codex --audience-scoped "$audience_root" 2>&1)"; rc=$?
ok "codex + audience-scoped is still refused, crontab untouched" \
  '[ "$rc" = 2 ] && grep -q "supports Piri, Claude and Danso only" <<<"$out" && [ "$(cat "$cron_store")" = "$cron_before" ]'
out="$(env "${common_env[@]}" bash "$ROOT/scripts/install-nunchi.sh" \
  --apply --danso --audience-scoped "$audience_root" 2>&1)"; rc=$?
ok "danso scoped mirror is installed without a mixed-audience refresh" \
  '[ "$rc" = 0 ] && grep -q "danso-feed.sh" "$cron_store" && grep -q "CCC_NUNCHI_AUDIENCE_SCOPED=1" "$cron_store" && ! grep -q "mempalace-refresh.sh" "$cron_store"'
ok "danso scoped install leaves the audience root for recall in a danso session (#3372)" \
  '[ "$(cat "$nunchi_home/audience-root")" = "$audience_root" ] && [ "$(stat -c %a "$nunchi_home/audience-root")" = 600 ]'
out="$(env "${common_env[@]}" bash "$ROOT/scripts/install-nunchi.sh" \
  --apply --claude --audience-scoped "$audience_root" 2>&1)"; rc=$?
ok "another lane takes it away again" '[ ! -e "$nunchi_home/audience-root" ]'
ok "claude + audience-scoped is accepted" \
  '[ "$rc" = 0 ] && grep -q "provider=claude, feed=ingest-cron.sh" <<<"$out"'
ok "claude scoped feed cron carries the audience flag and root" \
  'grep "ingest-cron.sh" "$cron_store" | qgrep "CCC_NUNCHI_AUDIENCE_SCOPED=1 CCC_NUNCHI_AUDIENCE_ROOT=$audience_root"'
ok "claude scoped install wires no unroutable verbatim MemPalace sweep" \
  '! grep -q "mempalace-refresh.sh" "$cron_store" && grep -q "verbatim MemPalace refresh is not audience-routable" <<<"$out"'
ok "claude scoped install warns while no sidecar exists yet" \
  'grep -q "no Claude session->audience sidecar" <<<"$out"'
ok "claude scoped apply materializes provider and audience flags into the install record" \
  'jq -e --arg root "$audience_root" ".argv==[\"--apply\",\"--claude\",\"--audience-scoped\",\$root]" "$nrec" >/dev/null'
mkdir -p "$shared_scope/claude/session-map"
chmod 700 "$shared_scope/claude" "$shared_scope/claude/session-map"
printf '{}\n' > "$shared_scope/claude/session-map/aaaaaaaa-0000-4000-8000-000000000001.json"
out="$(env "${common_env[@]}" bash "$ROOT/scripts/install-nunchi.sh" \
  --apply --claude --audience-scoped "$audience_root" 2>&1)"; rc=$?
ok "claude scoped install stops warning once a sidecar exists" \
  '[ "$rc" = 0 ] && ! grep -q "no Claude session->audience sidecar" <<<"$out"'
rm -rf "$shared_scope/claude"
run_install --apply --piri --audience-scoped "$audience_root" >/dev/null 2>&1

edge_status="$TMP/edge-refresh.status.json"
timeout_capture="$TMP/timeout.args"
write_exec_stub "$fake_bin/timeout" <<'SH'
printf '%s\n' "$*" > "${CCC_TEST_TIMEOUT_CAPTURE:?}"
exit "${CCC_TEST_TIMEOUT_RC:-0}"
SH
run_edge_refresh() {
  env HOME="$home" PATH="$fake_bin:/usr/bin:/bin" CCC_STATE_DIR="$state" \
    NUNCHI_HOME="$nunchi_home" CCC_NUNCHI_MEMPALACE_STATUS="$edge_status" \
    CCC_NUNCHI_MEMPALACE_CLI="$home/.local/bin/mempalace" \
    CCC_TEST_TIMEOUT_CAPTURE="$timeout_capture" "$@" \
    bash "$hooks/nunchi/mempalace-refresh.sh" codex "$codex_home/sessions"
}
run_edge_refresh CCC_NUNCHI_MEMPALACE_REFRESH_TIMEOUT_SEC=0 >/dev/null 2>&1
# shellcheck disable=SC2034  # rc_zero is read via eval inside ok()
rc_zero=$?
# shellcheck disable=SC2034  # zero_args is read via eval inside ok()
zero_args="$(cat "$timeout_capture")"
run_edge_refresh CCC_NUNCHI_MEMPALACE_REFRESH_TIMEOUT_SEC=99999 >/dev/null 2>&1
# shellcheck disable=SC2034  # rc_large is read via eval inside ok()
rc_large=$?
# shellcheck disable=SC2034  # large_args is read via eval inside ok()
large_args="$(cat "$timeout_capture")"
ok "zero and oversized refresh timeouts cannot disable the 3300-second bound" \
  '[ "$rc_zero" = 0 ] && [ "$rc_large" = 0 ] && [[ "$zero_args" == "-k 30s 3300 "* ]] && [[ "$large_args" == "-k 30s 3300 "* ]]'

run_edge_refresh CCC_TEST_TIMEOUT_RC=124 >/dev/null 2>&1; rc=$?
ok "timeout exit 124 is recorded atomically without a body" \
  '[ "$rc" = 124 ] && [ "$(stat -c %a "$edge_status")" = 600 ] && jq -e '\'' .state == "error" and .exit_code == 124 and keys == ["exit_code","finished_at","provider","schema","started_at","state"] '\'' "$edge_status" >/dev/null'
run_edge_refresh CCC_TEST_TIMEOUT_RC=137 >/dev/null 2>&1; rc=$?
ok "timeout kill exit 137 is recorded without sleeping" \
  '[ "$rc" = 137 ] && jq -e '\'' .state == "error" and .exit_code == 137 '\'' "$edge_status" >/dev/null'

write_exec_stub "$fake_bin/flock" <<'SH'
exit "${CCC_TEST_FLOCK_RC:-0}"
SH
printf '%s\n' '{"schema":"ccc.nunchi.mempalace-refresh.v1","provider":"codex","state":"running","exit_code":-1,"started_at":10,"finished_at":0}' > "$edge_status"
run_edge_refresh CCC_TEST_FLOCK_RC=75 CCC_NUNCHI_MEMPALACE_CLI="$TMP/missing-mempalace" >/dev/null 2>&1; rc=$?
ok "real lock contention is a no-op before provider preflight" \
  '[ "$rc" = 0 ] && jq -e '\'' .state == "running" and .started_at == 10 '\'' "$edge_status" >/dev/null'
run_edge_refresh CCC_TEST_FLOCK_RC=64 >/dev/null 2>&1; rc=$?
ok "flock errors cannot overwrite the active lock owner's state" \
  '[ "$rc" = 2 ] && jq -e '\'' .state == "running" and .started_at == 10 '\'' "$edge_status" >/dev/null'
rm -f "$fake_bin/flock"

noflock_bin="$TMP/no-flock-bin"
mkdir -p "$noflock_bin"
# dirname too: without it script_dir becomes `cd ""`, a no-op on bash 5.2 but an
# error ("null directory") on Ubuntu 26.04's bash, which exited 1 before the
# flock check this case is about (#2734).
for tool in cat date dirname mkdir python3 timeout; do
  ln -s "$(command -v "$tool")" "$noflock_bin/$tool"
done
printf '%s\n' '{"schema":"ccc.nunchi.mempalace-refresh.v1","provider":"codex","state":"ok","exit_code":0,"started_at":1,"finished_at":2}' > "$edge_status"
HOME="$home" PATH="$noflock_bin" CCC_STATE_DIR="$state" NUNCHI_HOME="$nunchi_home" \
  CCC_NUNCHI_MEMPALACE_STATUS="$edge_status" \
  CCC_NUNCHI_MEMPALACE_CLI="$home/.local/bin/mempalace" \
  /bin/bash "$hooks/nunchi/mempalace-refresh.sh" codex "$codex_home/sessions" >/dev/null 2>&1; rc=$?
ok "missing flock fails closed without writing unlocked status" \
  '[ "$rc" = 2 ] && jq -e '\'' .state == "ok" and .started_at == 1 and .finished_at == 2 '\'' "$edge_status" >/dev/null'

printf '%s\n' '{"schema":"ccc.nunchi.mempalace-refresh.v1","provider":"codex","state":"ok","exit_code":0,"started_at":1,"finished_at":2}' > "$edge_status"
run_edge_refresh CCC_NUNCHI_MEMPALACE_CLI="$TMP/missing-mempalace" >/dev/null 2>&1; rc=$?
ok "missing CLI after mode-on degrades to peer-facts-only silently" \
  '[ "$rc" = 0 ] && jq -e '\'' .state == "degraded" and .exit_code == 0 '\'' "$edge_status" >/dev/null'
printf '%s\n' '{"schema":"ccc.nunchi.mempalace-refresh.v1","provider":"codex","state":"ok","exit_code":0,"started_at":1,"finished_at":2}' > "$edge_status"
env HOME="$home" PATH="$fake_bin:/usr/bin:/bin" CCC_STATE_DIR="$state" \
  NUNCHI_HOME="$nunchi_home" CCC_NUNCHI_MEMPALACE_STATUS="$edge_status" \
  CCC_NUNCHI_MEMPALACE_CLI="$home/.local/bin/mempalace" \
  bash "$hooks/nunchi/mempalace-refresh.sh" codex "$TMP/missing-target" >/dev/null 2>&1; rc=$?
ok "missing target after mode-on replaces a stale success" \
  '[ "$rc" = 2 ] && jq -e '\'' .state == "error" and .exit_code == 2 '\'' "$edge_status" >/dev/null'

printf '%s' 'INSTALLER_NUNCHI_SENTINEL' > "$nunchi_home/snapshot.md"
chmod 600 "$nunchi_home/snapshot.md"
env "${common_env[@]}" python3 "$ROOT/scripts/ccc_codex_memory.py" materialize --json \
  > "$TMP/materialize-on.json" 2> "$TMP/materialize-on.err"; rc=$?
ok "Codex materializer auto-selects the installed managed nunchi loader" \
  '[ "$rc" = 0 ] && grep -q "INSTALLER_BASE_SENTINEL" "$codex_home/AGENTS.md" && grep -q "INSTALLER_NUNCHI_SENTINEL" "$codex_home/AGENTS.md" && ! grep -q "INSTALLER_NUNCHI_SENTINEL" "$TMP/materialize-on.json" "$TMP/materialize-on.err"'

unrelated_sweep='43 4 * * * /opt/operator/mempalace sweep /srv/operator-archive'
printf '%s\n' "$unrelated_sweep" >> "$cron_store"
out="$(run_install --apply --codex --allow-drop-optins 2>&1)"; rc=$?
ok "Codex reapply is cron-idempotent" \
  '[ "$rc" = 0 ] && [ "$(grep -c "nunchi:#816" "$cron_store")" = 3 ]'
ok "managed cron rewrites preserve unrelated operator MemPalace jobs" \
  'grep -qxF "$unrelated_sweep" "$cron_store"'
ok "reapply keeps the same gen stamp on all managed lines" \
  '[ "$(grep -cF "gen=$want_gen" "$cron_store")" = 3 ]'

termux_root="$TMP/data/data/com.termux/files/home/space 'quote %;false"
weird_state="$termux_root/state dir"
weird_nunchi="$termux_root/nunchi ' %; dir"
weird_status="$termux_root/status ' %; file.json"
weird_sweep="$termux_root/codex sessions ' %;"
weird_mp_dir="$termux_root/bin ' %;"
weird_mp="$weird_mp_dir/mempalace"
mkdir -p "$weird_state" "$weird_nunchi" "$weird_sweep" "$weird_mp_dir"
cp "$home/.local/bin/mempalace" "$weird_mp"
chmod 755 "$weird_mp"
weird_capture="$TMP/weird-cron.args"
out="$(env "${common_env[@]}" PATH="$weird_mp_dir:/usr/bin:/bin" \
  CCC_STATE_DIR="$weird_state" NUNCHI_HOME="$weird_nunchi" \
  NUNCHI_DB="$weird_nunchi/facts.db" NUNCHI_SNAPSHOT="$weird_nunchi/snapshot.md" \
  CCC_NUNCHI_MEMPALACE_STATUS="$weird_status" NUNCHI_SWEEP_DIR="$weird_sweep" \
  bash "$ROOT/scripts/install-nunchi.sh" --apply --codex 2>&1)"; rc=$?
refresh_line="$(grep 'mempalace-refresh.sh' "$cron_store")"
# shellcheck disable=SC2034  # feed_line is read via eval inside ok()
feed_line="$(grep 'codex-feed.sh' "$cron_store")"
# shellcheck disable=SC2034  # bench_line is read via eval inside ok()
bench_line="$(grep 'bench.sh' "$cron_store")"
runtime_cmd="$(cut -d ' ' -f 6- <<<"$refresh_line")"
runtime_cmd="${runtime_cmd% \# nunchi:#816 gen=h_*}"
runtime_cmd="${runtime_cmd% \# nunchi:#816}"
# crond removes the escape that protects each literal percent before /bin/sh.
runtime_cmd="${runtime_cmd//\\%/%}"
env -i HOME="$home" PATH="/usr/bin:/bin" CCC_TEST_MEMPALACE_CAPTURE="$weird_capture" \
  /bin/sh -c "$runtime_cmd" >/dev/null 2>&1
  # shellcheck disable=SC2034  # cron_rc is read via eval inside ok()
  cron_rc=$?
ok "generated refresh cron preserves restricted-PATH custom and Termux-style paths" \
  '[ "$rc" = 0 ] && [ "$cron_rc" = 0 ] && grep -q "CCC_NUNCHI_MEMPALACE_CLI=" <<<"$refresh_line" && grep -qx "mine $weird_sweep --mode convos --wing codex" "$weird_capture" && jq -e '\'' .provider == "codex" and .state == "ok" '\'' "$weird_status" >/dev/null && [ "$(stat -c %a "$weird_status")" = 600 ]'
ok "generated cron protects quotes, percent and semicolon from splitting or injection" \
  'grep -q '\''\\%'\'' <<<"$refresh_line" && [ "$(grep -c "mempalace-refresh.sh" "$cron_store")" = 1 ]'
ok "generated feed and bench cron retain the installed state and nunchi paths" \
  'for line in "$feed_line" "$bench_line"; do grep -q "CCC_STATE_DIR=" <<<"$line" && grep -q "NUNCHI_HOME=" <<<"$line" && grep -q "NUNCHI_DB=" <<<"$line" && grep -q "NUNCHI_SNAPSHOT=" <<<"$line" || exit 1; done'

# Restore the ordinary fixture before provider-switch assertions.
out="$(run_install --apply --codex 2>&1)"; rc=$?
ok "ordinary paths remain idempotent after custom-path installation" \
  '[ "$rc" = 0 ] && [ "$(grep -c "nunchi:#816" "$cron_store")" = 3 ]'

out="$(run_install --apply --claude 2>&1)"; rc=$?
ok "provider change atomically rewires feed and sweep to Claude" \
  '[ "$rc" = 0 ] && grep -q "ingest-cron.sh" "$cron_store" && grep -q "mempalace-refresh.sh claude $home/.claude/projects" "$cron_store" && ! grep -q "codex-feed.sh" "$cron_store"'
# #2850: the verbatim-layer refresh is daily at 02:17, never hourly again.
ok "MemPalace refresh is installed once a day at 02:17 (#2850)" \
  'grep -q "^17 2 \* \* \* .*mempalace-refresh.sh claude $home/.claude/projects" "$cron_store" && ! grep -qE "^[0-9]+ \* \* \* \* .*mempalace-refresh\.sh" "$cron_store"'
ok "Claude apply owns exactly one standalone nunchi hook" \
  '[ "$(grep -c "$hooks/nunchi/sessionstart.sh" "$claude_dir/settings.local.json")" = 1 ] && grep -q "load-memory.sh" "$claude_dir/settings.local.json"'
refresh_capture="$TMP/claude-refresh.args"
CCC_TEST_MEMPALACE_CAPTURE="$refresh_capture" HOME="$home" \
  PATH="/usr/bin:/bin" CCC_STATE_DIR="$state" NUNCHI_HOME="$nunchi_home" \
  CCC_NUNCHI_MEMPALACE_CLI="$home/.local/bin/mempalace" \
  bash "$hooks/nunchi/mempalace-refresh.sh" claude "$home/.claude/projects" >/dev/null 2>&1; rc=$?
ok "Claude refresh retains message-granular sweep" \
  '[ "$rc" = 0 ] && grep -qx "sweep $home/.claude/projects" "$refresh_capture" && jq -e '\'' .provider == "claude" and .state == "ok" and .exit_code == 0 '\'' "$nunchi_home/mempalace-refresh.status.json" >/dev/null'

rm -rf "$home/.claude/projects"
out="$(run_install --apply 2>&1)"; rc=$?
ok "auto provider fallback recognizes a Codex-only transcript tree" \
  '[ "$rc" = 0 ] && grep -q "provider=codex" <<<"$out" && grep -q "codex-feed.sh" "$cron_store" && ! grep -q "nunchi/sessionstart.sh" "$claude_dir/settings.local.json"'
mkdir -p "$home/.claude/projects"

out="$(run_install --remove 2>&1)"; rc=$?
env "${common_env[@]}" python3 "$ROOT/scripts/ccc_codex_memory.py" materialize --json \
  > "$TMP/materialize-off.json" 2> "$TMP/materialize-off.err"
  # shellcheck disable=SC2034  # materialize_rc is read via eval inside ok()
  materialize_rc=$?
ok "--remove immediately rolls Codex back to canonical memory" \
  '[ "$rc" = 0 ] && [ "$materialize_rc" = 0 ] && [ "$(cat "$state/nunchi.mode")" = off ] && grep -q "INSTALLER_BASE_SENTINEL" "$codex_home/AGENTS.md" && ! grep -q "INSTALLER_NUNCHI_SENTINEL" "$codex_home/AGENTS.md"'
ok "--remove strips managed cron and standalone hook state while retaining the DB" \
  '[ "$(grep -c "nunchi:#816" "$cron_store" || true)" = 0 ] && grep -qxF "$unrelated_sweep" "$cron_store" && ! grep -q "nunchi/sessionstart.sh" "$claude_dir/settings.local.json" && [ -s "$nunchi_home/facts.db" ]'
ok "--remove drops the install record (no resurrection via re-apply)" '[ ! -f "$nrec" ]'

# shellcheck disable=SC2034  # cron_before_dependency_failure is read via eval inside ok()
cron_before_dependency_failure="$(cat "$cron_store")"
out="$(env "${common_env[@]}" CCC_NUNCHI_TIMEOUT_CLI="$TMP/missing-timeout" \
  bash "$ROOT/scripts/install-nunchi.sh" --apply --codex 2>&1)"; rc=$?
ok "refresh dependency failure leaves mode and existing cron untouched" \
  '[ "$rc" = 2 ] && [ "$(cat "$state/nunchi.mode")" = off ] && [ "$(cat "$cron_store")" = "$cron_before_dependency_failure" ]'

rm -f "$hooks/nunchi/codex-loader.py"
out="$(run_install --apply --codex 2>&1)"; rc=$?
ok "Codex opt-in refuses a missing managed loader before enabling mode" \
  '[ "$rc" = 2 ] && [ "$(cat "$state/nunchi.mode")" = off ] && grep -q "loader missing or unsafe" <<<"$out"'

printf '%s\n' 'KEEP_EXISTING_CRON' > "$cron_store"
cp "$ROOT/claude/hooks/nunchi/codex-loader.py" "$hooks/nunchi/codex-loader.py"
chmod 722 "$hooks/nunchi/codex-loader.py"
out="$(run_install --apply --codex 2>&1)"; rc=$?
ok "Codex opt-in rejects a writable loader before state or cron mutation" \
  '[ "$rc" = 2 ] && [ "$(cat "$state/nunchi.mode")" = off ] && [ "$(cat "$cron_store")" = KEEP_EXISTING_CRON ]'

rm -f "$hooks/nunchi/codex-loader.py"
cp "$ROOT/claude/hooks/nunchi/codex-loader.py" "$hooks/nunchi/loader-source.py"
ln "$hooks/nunchi/loader-source.py" "$hooks/nunchi/codex-loader.py"
out="$(run_install --apply --codex 2>&1)"; rc=$?
ok "Codex opt-in rejects a hardlinked loader before state or cron mutation" \
  '[ "$rc" = 2 ] && [ "$(cat "$state/nunchi.mode")" = off ] && [ "$(cat "$cron_store")" = KEEP_EXISTING_CRON ]'

rm -f "$hooks/nunchi/codex-loader.py" "$hooks/nunchi/loader-source.py"
: > "$hooks/nunchi/codex-loader.py"
chmod 700 "$hooks/nunchi/codex-loader.py"
out="$(run_install --apply --codex 2>&1)"; rc=$?
ok "Codex opt-in rejects an empty loader before state or cron mutation" \
  '[ "$rc" = 2 ] && [ "$(cat "$state/nunchi.mode")" = off ] && [ "$(cat "$cron_store")" = KEEP_EXISTING_CRON ]'

python3 - "$hooks/nunchi/codex-loader.py" <<'PY'
from pathlib import Path
import sys
Path(sys.argv[1]).write_bytes(b"x" * (1024 * 1024 + 1))
PY
chmod 700 "$hooks/nunchi/codex-loader.py"
out="$(run_install --apply --codex 2>&1)"; rc=$?
ok "Codex opt-in rejects an oversized loader before state or cron mutation" \
  '[ "$rc" = 2 ] && [ "$(cat "$state/nunchi.mode")" = off ] && [ "$(cat "$cron_store")" = KEEP_EXISTING_CRON ]'

target_home="$TMP/target-home"
mkdir -p "$target_home"
target_uid="$(stat -c %u "$target_home")"
write_exec_stub "$fake_bin/id" <<'SH'
case "${1:-}" in -un) echo root ;; -u) echo 0 ;; *) exit 2 ;; esac
SH
write_exec_stub "$fake_bin/getent" <<SH
[ "\${1:-}" = passwd ] && [ "\${2:-}" = worker ] || exit 2
echo 'worker:x:${target_uid}:0::${target_home}:/bin/bash'
SH
write_exec_stub "$fake_bin/runuser" <<'SH'
printf '%s\n' "$@" > "${CCC_TEST_RUNUSER_CAPTURE:?}"
SH
capture="$TMP/runuser.args"
target_mp="$TMP/target-tools/mempalace"
target_timeout="$TMP/target-tools/timeout"
target_flock="$TMP/target-tools/flock"
out="$(HOME="$home" PATH="$fake_bin:/usr/bin:/bin" CCC_TEST_RUNUSER_CAPTURE="$capture" \
  CCC_NUNCHI_MEMPALACE_CLI="$target_mp" CCC_NUNCHI_TIMEOUT_CLI="$target_timeout" \
  CCC_NUNCHI_FLOCK_CLI="$target_flock" GH_TOKEN=DO_NOT_FORWARD \
  bash "$ROOT/scripts/install-nunchi.sh" --apply --target-user worker --codex 2>&1)"; rc=$?
ok "target-user re-exec uses a minimal environment and never forwards ambient credentials" \
  '[ "$rc" = 0 ] && grep -qx -- "-i" "$capture" && grep -q "HOME=$target_home" "$capture" && ! grep -q "DO_NOT_FORWARD\|GH_TOKEN" "$capture"'
ok "target-user re-exec preserves explicit refresh tool paths" \
  'grep -qx "CCC_NUNCHI_MEMPALACE_CLI=$target_mp" "$capture" && grep -qx "CCC_NUNCHI_TIMEOUT_CLI=$target_timeout" "$capture" && grep -qx "CCC_NUNCHI_FLOCK_CLI=$target_flock" "$capture"'

out="$(HOME="$home" PATH="$fake_bin:/usr/bin:/bin" bash "$ROOT/scripts/install-nunchi.sh" --apply --target-user bad/user 2>&1)"; rc=$?
ok "target-user rejects unsafe account names before re-exec" \
  '[ "$rc" = 2 ] && grep -q "invalid target user" <<<"$out"'

# ---- #865: provider-aware collection hardening (env paths, umask, status, drift) ----
# Restore a valid managed loader: the safety cases above leave it removed/oversized.
cp "$ROOT/claude/hooks/nunchi/codex-loader.py" "$hooks/nunchi/codex-loader.py"
chmod 700 "$hooks/nunchi/codex-loader.py"
custom_codex="$TMP/custom-codex-home"; mkdir -p "$custom_codex/sessions"
out="$(env "${common_env[@]}" CODEX_HOME="$custom_codex" bash "$ROOT/scripts/install-nunchi.sh" --apply --codex 2>&1)"; rc=$?
ok "apply routes codex collection source through a custom CODEX_HOME" \
  '[ "$rc" = 0 ] && grep -q "mempalace-refresh.sh codex $custom_codex/sessions" "$cron_store" && grep -q "source: kind=mine path=$custom_codex/sessions" <<<"$out"'
ok "apply makes the nunchi home owner-only (0700)" \
  '[ "$(stat -c %a "$nunchi_home")" = 700 ]'

out="$(env "${common_env[@]}" CCC_AGENT_PROVIDER=codex bash "$ROOT/scripts/install-nunchi.sh" 2>&1)"; rc=$?
ok "status reports provider match=ok, source, mempalace and collection (body-free)" \
  '[ "$rc" = 0 ] && grep -q "provider: configured=codex runtime=codex match=ok" <<<"$out" && grep -q "source: kind=mine path=$custom_codex/sessions" <<<"$out" && grep -q "mempalace: binary=" <<<"$out" && grep -q "^collection: " <<<"$out"'

out="$(env "${common_env[@]}" CCC_AGENT_PROVIDER=claude bash "$ROOT/scripts/install-nunchi.sh" 2>&1)"; rc=$?
ok "status flags provider drift when runtime CCC_AGENT_PROVIDER differs" \
  '[ "$rc" = 0 ] && grep -q "provider: configured=codex runtime=claude match=DRIFT" <<<"$out"'

n865_status="$TMP/n865.status.json"
HOME="$home" PATH="/usr/bin:/bin" CCC_STATE_DIR="$state" NUNCHI_HOME="$nunchi_home" \
  CCC_NUNCHI_MEMPALACE_STATUS="$n865_status" CCC_NUNCHI_MEMPALACE_CLI="$home/.local/bin/mempalace" \
  bash "$hooks/nunchi/mempalace-refresh.sh" codex "$custom_codex/sessions" >/dev/null 2>&1; rc=$?
ok "refresh wrapper umask 077 keeps lock and status owner-only" \
  '[ "$rc" = 0 ] && [ "$(stat -c %a "$nunchi_home/mempalace-refresh.lock")" = 600 ] && [ "$(stat -c %a "$n865_status")" = 600 ]'

# --- ghost marker detection (#1079): a managed line whose paths no longer
# exist fails on every tick forever (gongmyoung root ran 3 for weeks).
# --apply strips our own ghosts (strip_cron) but must WARN first; status
# reports the count; a clean crontab stays quiet.
: > "$cron_store"
printf '%s\n' \
  '*/10 * * * * bash /nonexistent-ghost-home/.claude/hooks/nunchi/ingest-cron.sh >> /nonexistent-ghost-home/.nunchi/cron.log 2>&1 # nunchi:#816' \
  > "$cron_store"
out="$(run_install --apply --codex 2>&1)"; rc=$?
ok "apply warns about ghost cron lines whose paths are missing (#1079)" \
  '[ "$rc" = 0 ] && grep -q "WARNING (apply): managed nunchi cron line(s) point at missing paths" <<<"$out" && grep -q "nonexistent-ghost-home" <<<"$out"'
ok "apply still strips the ghost line from our own crontab" \
  '! grep -q "nonexistent-ghost-home" "$cron_store" && [ "$(grep -c "nunchi:#816" "$cron_store")" = 3 ]'

out="$(run_install 2>&1)"; rc=$?
ok "status reports ghost_cron=0 after a clean apply" \
  '[ "$rc" = 0 ] && grep -q "^ghost_cron: 0 line(s)" <<<"$out"'

printf '%s\n' \
  '7 8 * * 1 bash /gone/.claude/hooks/nunchi/bench.sh >> /gone/.nunchi/bench.cron.log 2>&1 # nunchi:#816' \
  >> "$cron_store"
out="$(run_install 2>&1)"; rc=$?
ok "status counts ghost lines pointing at missing paths" \
  '[ "$rc" = 0 ] && grep -q "^ghost_cron: 1 line(s)" <<<"$out"'

out="$(run_install --remove 2>&1)"; rc=$?
ok "remove cleans our ghosts silently (no cross-account residue in tests)" \
  '[ "$rc" = 0 ] && ! grep -q "ghost entries" <<<"$out" && [ "$(grep -c "nunchi:#816" "$cron_store" || true)" = 0 ]'

# ---- #1263: --apply must diagnose "no authenticated LLM backend" instead of
# silently succeeding with a dialectic/bench synthesis that can never answer.
# `run_install` inherits the caller's real PATH (no override in common_env),
# so a real claude/codex on the host running this suite would otherwise leak
# into the check — auth_bin is prepended ahead of it so the stub always wins,
# keeping this hermetic regardless of the host's actual login state.
auth_bin="$TMP/bin-auth"; mkdir -p "$auth_bin"
cat > "$auth_bin/claude" <<'EOF'
#!/usr/bin/env bash
[ "$1" = auth ] && [ "$2" = status ] && echo '{"loggedIn": false}'
EOF
cat > "$auth_bin/codex" <<'EOF'
#!/usr/bin/env bash
# Real `codex login status` writes its verdict to STDERR, not stdout (measured
# 2026-08-25). The stub must do the same or the probe is tested against
# behaviour the CLI does not have — which is exactly how the 2>/dev/null bug
# survived: an authenticated codex read as unauthenticated fleet-wide.
[ "$1" = login ] && [ "$2" = status ] && echo "Not logged in" >&2
EOF
chmod +x "$auth_bin/claude" "$auth_bin/codex"
out="$(PATH="$auth_bin:$PATH" run_install --apply --codex 2>&1)"; rc=$?
ok "apply warns when neither claude nor codex is authenticated" \
  '[ "$rc" = 0 ] && grep -q "no authenticated LLM backend" <<<"$out"'
out="$(PATH="$auth_bin:$PATH" run_install 2>&1)"; rc=$?
ok "status reports backend_auth=NONE when neither backend is authenticated" \
  '[ "$rc" = 0 ] && grep -q "^backend_auth: NONE" <<<"$out"'

# codex alone authenticated (claude still logged out): the verdict arrives on
# stderr, so this is the case the old `2>/dev/null` probe silently failed.
cat > "$auth_bin/codex" <<'EOF'
#!/usr/bin/env bash
[ "$1" = login ] && [ "$2" = status ] && echo "Logged in using ChatGPT" >&2
EOF
chmod +x "$auth_bin/codex"
out="$(PATH="$auth_bin:$PATH" run_install 2>&1)"; rc=$?
ok "backend_auth=ok when only codex is authenticated (verdict on stderr)" \
  '[ "$rc" = 0 ] && grep -q "^backend_auth: ok" <<<"$out"'
# The anchor must still reject a logged-out codex whose message merely
# contains "logged in".
cat > "$auth_bin/codex" <<'EOF'
#!/usr/bin/env bash
[ "$1" = login ] && [ "$2" = status ] && echo "Not logged in" >&2
EOF
chmod +x "$auth_bin/codex"
out="$(PATH="$auth_bin:$PATH" run_install 2>&1)"; rc=$?
ok "a logged-out codex is not rescued by merging stderr" \
  '[ "$rc" = 0 ] && grep -q "^backend_auth: NONE" <<<"$out"'

cat > "$auth_bin/claude" <<'EOF'
#!/usr/bin/env bash
[ "$1" = auth ] && [ "$2" = status ] && echo '{"loggedIn": true}'
EOF
chmod +x "$auth_bin/claude"
out="$(PATH="$auth_bin:$PATH" run_install --apply --codex 2>&1)"; rc=$?
ok "apply stays quiet once claude is authenticated" \
  '[ "$rc" = 0 ] && ! grep -q "no authenticated LLM backend" <<<"$out"'
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(PATH="$auth_bin:$PATH" run_install 2>&1)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "status reports backend_auth=ok once a backend is authenticated" \
  '[ "$rc" = 0 ] && grep -q "^backend_auth: ok" <<<"$out"'

run_install --remove >/dev/null 2>&1

# --- #2331 P3-2: --verbatim-backend wires the managed gotgan refresh lane and
# records the choice for the SessionStart path; the hand-installed shadow line
# (`# nunchi:gotgan-shadow`, hub node 2026-10-16) is retired by the managed one.
# shellcheck disable=SC2034  # backend_file is read via eval inside ok()
backend_file="$nunchi_home/verbatim-backend"
printf '%s\n' '27 * * * * /usr/bin/bash /root/.config/ccc-node/gotgan-refresh.sh # nunchi:gotgan-shadow hub #2331' > "$cron_store"
# shellcheck disable=SC2034
out="$(run_install --apply --codex 2>&1)"; rc=$?
ok "default apply keeps mempalace: no gotgan cron, no backend file, shadow line untouched" \
  '[ "$rc" = 0 ] && ! grep -q "gotgan-refresh.sh codex" "$cron_store" && [ ! -e "$backend_file" ] && grep -q "nunchi:gotgan-shadow" "$cron_store"'
ok "default status reports verbatim_backend=mempalace and does not count the shadow line" \
  'st="$(run_install 2>&1)"; grep -q "^verbatim_backend: mempalace gotgan_cron=0" <<<"$st"'
# shellcheck disable=SC2034
out="$(run_install --apply --codex --verbatim-backend both 2>&1)"; rc=$?
ok "--verbatim-backend both adds an hourly :27 gotgan refresh (#3327) beside the MemPalace sweep (4 managed lines)" \
  '[ "$rc" = 0 ] && [ "$(grep -c "nunchi:#816" "$cron_store")" = 4 ] && grep -q "^27 \* \* \* \* .*gotgan-refresh.sh codex $codex_home/sessions .*nunchi:#816 gen=$want_gen$" "$cron_store" && grep -q "mempalace-refresh.sh codex" "$cron_store"'
ok "gotgan line carries db/status/timeout/flock pins" \
  'grep "gotgan-refresh.sh" "$cron_store" | qgrep "GOTGAN_DB=$nunchi_home/gotgan.db CCC_NUNCHI_GOTGAN_STATUS=$nunchi_home/gotgan-refresh.status.json CCC_NUNCHI_GOTGAN_REFRESH_TIMEOUT_SEC=1500 CCC_NUNCHI_TIMEOUT_CLI="'
ok "both: hand-installed gotgan-shadow line is retired" \
  '! grep -q "nunchi:gotgan-shadow" "$cron_store" && grep -q "gotgan-shadow cron line(s) replaced" <<<"$out"'
ok "both: bench line scores the chosen backend" 'grep "bench.sh" "$cron_store" | qgrep "CCC_NUNCHI_VERBATIM_BACKEND=both "'
ok "both: owner-only backend file records the choice for SessionStart" \
  '[ "$(cat "$backend_file")" = both ] && [ "$(stat -c %a "$backend_file")" = 600 ]'
ok "both: install record materializes --verbatim-backend" \
  'jq -e ".argv==[\"--apply\",\"--codex\",\"--verbatim-backend\",\"both\"]" "$nrec" >/dev/null'
ok "status reports the backend and the gotgan cron" \
  'st="$(run_install 2>&1)"; grep -q "^verbatim_backend: both gotgan_cron=1" <<<"$st"'
ok "nunchi.py resolves the backend from the file when no env is set" \
  '[ "$(env -u CCC_NUNCHI_VERBATIM_BACKEND NUNCHI_HOME="$nunchi_home" python3 -c "import sys; sys.path.insert(0, \"$hooks/nunchi\"); import nunchi; print(nunchi.verbatim_backend())")" = both ]'
ok "env still wins over the file" \
  '[ "$(CCC_NUNCHI_VERBATIM_BACKEND=gotgan NUNCHI_HOME="$nunchi_home" python3 -c "import sys; sys.path.insert(0, \"$hooks/nunchi\"); import nunchi; print(nunchi.verbatim_backend())")" = gotgan ]'
# The managed line runs end to end: a codex rollout in the sweep dir lands in
# the gotgan store and the body-free status records the run counters.
mkdir -p "$codex_home/sessions/2026/10/18"
printf '%s\n' '{"type":"response_item","timestamp":"2026-10-18T00:00:00Z","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"곳간 관리 레인 확인 질문"}]}}' \
  > "$codex_home/sessions/2026/10/18/rollout-x.jsonl"
rc=0
HOME="$home" PATH="/usr/bin:/bin" CCC_STATE_DIR="$state" NUNCHI_HOME="$nunchi_home" GOTGAN_EMBED=off \
  GOTGAN_DB="$nunchi_home/gotgan.db" CCC_NUNCHI_GOTGAN_STATUS="$nunchi_home/gotgan-refresh.status.json" \
  bash "$hooks/nunchi/gotgan-refresh.sh" codex "$codex_home/sessions" >/dev/null 2>&1 || rc=$?
ok "gotgan-refresh.sh indexes the sweep dir and writes a body-free ok status" \
  '[ "$rc" = 0 ] && jq -e '\''.schema=="ccc.nunchi.gotgan-refresh.v1" and .provider=="codex" and .state=="ok" and .exit_code==0 and .chunks_added==1 and .files_pending==0'\'' "$nunchi_home/gotgan-refresh.status.json" >/dev/null && ! grep -q "곳간" "$nunchi_home/gotgan-refresh.status.json"'
ok "gotgan status file is owner-only" '[ "$(stat -c %a "$nunchi_home/gotgan-refresh.status.json")" = 600 ]'
ok "refresh honours the mode gate (mode off -> exit 0, status untouched)" \
  'before="$(cat "$nunchi_home/gotgan-refresh.status.json")"; printf off > "$state/nunchi.mode"; HOME="$home" CCC_STATE_DIR="$state" NUNCHI_HOME="$nunchi_home" bash "$hooks/nunchi/gotgan-refresh.sh" codex "$codex_home/sessions"; r=$?; printf on > "$state/nunchi.mode"; [ "$r" = 0 ] && [ "$(cat "$nunchi_home/gotgan-refresh.status.json")" = "$before" ]'
# Replay of the recorded argv (self-update path) keeps the lane; a deliberate
# re-apply without the flag steps back to mempalace and clears the file.
mapfile -t rec_argv < <(jq -r '.argv[]' "$nrec")
run_install "${rec_argv[@]}" >/dev/null 2>&1
ok "replaying the install record keeps exactly one gotgan line" \
  '[ "$(grep -c "gotgan-refresh.sh codex" "$cron_store")" = 1 ] && [ "$(cat "$backend_file")" = both ]'
# shellcheck disable=SC2034
out="$(run_install --apply --codex --verbatim-backend gotgan 2>&1)"; rc=$?
ok "--verbatim-backend gotgan drops the MemPalace sweep, keeps feed/gotgan/bench (3 managed lines)" \
  '[ "$rc" = 0 ] && [ "$(grep -c "nunchi:#816" "$cron_store")" = 3 ] && ! grep -q "mempalace-refresh.sh" "$cron_store" && grep -q "gotgan-refresh.sh codex" "$cron_store" && grep -q "MemPalace refresh cron not installed" <<<"$out" && [ "$(cat "$backend_file")" = gotgan ]'
run_install --apply --codex --allow-drop-optins >/dev/null 2>&1
ok "re-apply without the flag returns to mempalace (gotgan line and file gone)" \
  '! grep -q "gotgan-refresh.sh" "$cron_store" && [ ! -e "$backend_file" ] && grep -q "mempalace-refresh.sh codex" "$cron_store" && jq -e ".argv==[\"--apply\",\"--codex\"]" "$nrec" >/dev/null'
# --- #2475: the per-node gotgan budget/interpreter survive a self-update
# replay. Set via env (the documented Termux path) the values used to reach
# only the :27 line, so replaying the record without that env dropped them.
GOTGAN_RUN_BYTES=33554432 CCC_NUNCHI_GOTGAN_PYTHON=/usr/bin/python3 \
  run_install --apply --codex --verbatim-backend both >/dev/null 2>&1; rc=$?
ok "env-pinned gotgan budget/interpreter reach the :27 line" \
  '[ "$rc" = 0 ] && grep "gotgan-refresh.sh" "$cron_store" | qgrep "GOTGAN_RUN_BYTES=33554432 CCC_NUNCHI_GOTGAN_PYTHON=/usr/bin/python3 "'
ok "install record materializes --gotgan-run-bytes / --gotgan-python" \
  'jq -e ".argv==[\"--apply\",\"--codex\",\"--verbatim-backend\",\"both\",\"--gotgan-run-bytes\",\"33554432\",\"--gotgan-python\",\"/usr/bin/python3\"]" "$nrec" >/dev/null'
mapfile -t rec_argv < <(jq -r '.argv[]' "$nrec")
env -u GOTGAN_RUN_BYTES -u CCC_NUNCHI_GOTGAN_PYTHON "${common_env[@]}" \
  bash "$ROOT/scripts/install-nunchi.sh" "${rec_argv[@]}" >/dev/null 2>&1
ok "replaying the record without the env keeps the pinned budget on exactly one :27 line" \
  '[ "$(grep -c "gotgan-refresh.sh codex" "$cron_store")" = 1 ] && grep "gotgan-refresh.sh" "$cron_store" | qgrep "GOTGAN_RUN_BYTES=33554432 CCC_NUNCHI_GOTGAN_PYTHON=/usr/bin/python3 "'
run_install --apply --codex --verbatim-backend both --gotgan-run-bytes 16777216 --allow-drop-optins >/dev/null 2>&1
ok "the flag sets the budget directly and wins over nothing in env" \
  'grep "gotgan-refresh.sh" "$cron_store" | qgrep "GOTGAN_RUN_BYTES=16777216 " && ! grep "gotgan-refresh.sh" "$cron_store" | qgrep "CCC_NUNCHI_GOTGAN_PYTHON=" && jq -e ".argv==[\"--apply\",\"--codex\",\"--verbatim-backend\",\"both\",\"--gotgan-run-bytes\",\"16777216\"]" "$nrec" >/dev/null'
run_install --apply --codex --verbatim-backend both --allow-drop-optins >/dev/null 2>&1
ok "unset budget leaves the line and the record unchanged (no pin)" \
  '! grep "gotgan-refresh.sh" "$cron_store" | qgrep "GOTGAN_RUN_BYTES=" && jq -e ".argv==[\"--apply\",\"--codex\",\"--verbatim-backend\",\"both\"]" "$nrec" >/dev/null'
rc=0; run_install --apply --codex --gotgan-run-bytes 0 >/dev/null 2>&1 || rc=$?
ok "--gotgan-run-bytes rejects zero" '[ "$rc" = 2 ]'
rc=0; run_install --apply --codex --gotgan-run-bytes 32M >/dev/null 2>&1 || rc=$?
ok "--gotgan-run-bytes rejects a non-integer" '[ "$rc" = 2 ]'
rc=0; run_install --apply --codex --gotgan-python python3 >/dev/null 2>&1 || rc=$?
ok "--gotgan-python rejects a relative path" '[ "$rc" = 2 ]'
# --- #3339: the gotgan refresh on its own, for a node that keeps nunchi off
danso_state="$TMP/danso-state"; mkdir -p "$danso_state/glm-journals"
printf '%s\n' '{"type":"message","timestamp":"2026-12-20T00:00:00Z","message":{"role":"user","content":"단소 대화 한 줄"}}' > "$danso_state/glm-journals/s1.jsonl"
# shellcheck disable=SC2034  # read via eval inside ok()
cron_before="$(cat "$cron_store")"
rc=0
run_install --apply --danso --gotgan-only --danso-state-dir "$TMP/absent" --allow-drop-optins >/dev/null 2>&1 || rc=$?
ok "--gotgan-only without a transcript dir changes nothing" '[ "$rc" = 2 ] && [ "$(cat "$cron_store")" = "$cron_before" ] && [ "$(cat "$state/nunchi.mode")" = on ]'
for extra in "--judge" "--conflict-sweep" "--verbatim-backend both" "--audience-scoped $TMP/aud-only"; do
  rc=0
  # shellcheck disable=SC2086  # word splitting is the point
  run_install --apply --danso --gotgan-only --danso-state-dir "$danso_state" --allow-drop-optins $extra >/dev/null 2>&1 || rc=$?
  ok "--gotgan-only refuses $extra, crontab untouched" '[ "$rc" = 2 ] && [ "$(cat "$cron_store")" = "$cron_before" ]'
done
out="$(run_install --apply --danso --gotgan-only --danso-state-dir "$danso_state" --allow-drop-optins 2>&1)"; rc=$?
ok "--gotgan-only leaves one managed line, nunchi off, no hook" \
  '[ "$rc" = 0 ] && [ "$(grep -c "nunchi:#816" "$cron_store")" = 1 ] && grep "gotgan-refresh.sh danso $danso_state " "$cron_store" | qgrep "CCC_NUNCHI_GOTGAN_ONLY=1 " && [ "$(cat "$state/nunchi.mode")" = off ] && [ "$(cat "$backend_file")" = gotgan ] && ! grep -q "nunchi/sessionstart.sh" "$claude_dir/settings.local.json" && grep -q "gotgan_only=1" <<<"$out"'
ok "its install record carries the state dir" \
  'jq -e --arg d "$danso_state" ".argv==[\"--apply\",\"--danso\",\"--verbatim-backend\",\"gotgan\",\"--gotgan-only\",\"--danso-state-dir\",\$d]" "$nrec" >/dev/null'
only_line="$(grep "gotgan-refresh.sh" "$cron_store")"
mapfile -t rec_argv < <(jq -r '.argv[]' "$nrec")
env -u CCC_DANSO_STATE_DIR "${common_env[@]}" bash "$ROOT/scripts/install-nunchi.sh" "${rec_argv[@]}" >/dev/null 2>&1
ok "a self-update replay writes the same line" '[ "$(grep "gotgan-refresh.sh" "$cron_store")" = "$only_line" ] && [ "$(cat "$state/nunchi.mode")" = off ]'
rm -f "$nunchi_home/gotgan-refresh.status.json"
bash -c "$(sed -E 's/^([^ ]+ ){5}//; s/ # nunchi:#816.*//' <<<"$only_line")"
ok "the cron line runs although nunchi is off" \
  'jq -e ".provider==\"danso\" and .state==\"ok\" and .chunks_added==1" "$nunchi_home/gotgan-refresh.status.json" >/dev/null'
rc=0; run_install --apply --danso >/dev/null 2>&1 || rc=$?
ok "a plain re-apply that would switch nunchi on is refused" '[ "$rc" = 5 ] && [ "$(cat "$state/nunchi.mode")" = off ]'
out="$(run_install --apply --danso --verbatim-backend gotgan --danso-state-dir "$danso_state" --audience-scoped "$TMP/aud-danso" --allow-drop-optins 2>&1)"; rc=$?
ok "the full danso lane gets gotgan too, rooms included" \
  '[ "$rc" = 0 ] && grep -q "danso-feed.sh" "$cron_store" && grep -q "gotgan-refresh.sh danso $danso_state" "$cron_store" && ! grep -q "CCC_NUNCHI_GOTGAN_ONLY" "$cron_store" && ! grep -q "mempalace-refresh.sh" "$cron_store"'
run_install --remove >/dev/null 2>&1
run_install --apply --codex --verbatim-backend both --allow-drop-optins >/dev/null 2>&1
# --- #3326: the vector server is opt-in, on this machine only, and survives a replay
vector_file="$nunchi_home/gotgan-vector-url"; vector_url=http://127.0.0.1:18450
ok "no vector server unless asked for" '[ ! -e "$vector_file" ] && run_install | qgrep "gotgan_vectors=off"'
run_install --apply --codex --verbatim-backend both --gotgan-vector-url "$vector_url" >/dev/null 2>&1; rc=$?
ok "--gotgan-vector-url writes an owner-only setting and the install record" \
  '[ "$rc" = 0 ] && [ "$(cat "$vector_file")" = "$vector_url" ] && [ "$(stat -c %a "$vector_file")" = 600 ] && jq -e ".argv==[\"--apply\",\"--codex\",\"--verbatim-backend\",\"both\",\"--gotgan-vector-url\",\"$vector_url\"]" "$nrec" >/dev/null && run_install | qgrep "gotgan_vectors=$vector_url"'
out="$(run_install --apply --codex --verbatim-backend both 2>&1)"; rc=$?
ok "omitting a recorded --gotgan-vector-url is refused" \
  '[ "$rc" = 5 ] && grep -qx "    --gotgan-vector-url $vector_url " <<<"$out" && [ -e "$vector_file" ]'
rm -f "$vector_file"; mapfile -t rec_argv < <(jq -r '.argv[]' "$nrec")
run_install "${rec_argv[@]}" >/dev/null 2>&1
ok "replaying the record brings the setting back" '[ "$(cat "$vector_file")" = "$vector_url" ]'
for bad in http://192.0.2.1:18450 https://127.0.0.1:18450 http://127.0.0.1.example.com:1 http://user@127.0.0.1:1 "http://127.0.0.1:1/ x"; do
  rc=0; run_install --apply --codex --verbatim-backend both --gotgan-vector-url "$bad" >/dev/null 2>&1 || rc=$?
  ok "--gotgan-vector-url refuses $bad" '[ "$rc" = 2 ] && [ "$(cat "$vector_file")" = "$vector_url" ]'
done
cp "$nrec" "$TMP/nrec.before-no-backend"
rc=0; run_install --apply --codex --allow-drop-optins --gotgan-vector-url "$vector_url" >/dev/null 2>&1 || rc=$?
ok "--gotgan-vector-url needs the gotgan backend, nothing changed" '[ "$rc" = 2 ] && cmp -s "$nrec" "$TMP/nrec.before-no-backend"'
run_install --apply --codex --verbatim-backend both --allow-drop-optins >/dev/null 2>&1
ok "an acknowledged drop removes the setting" '[ ! -e "$vector_file" ]'
rc=0; run_install --apply --codex --keep-optins --gotgan-vector-url "$vector_url" >/dev/null 2>&1 || rc=$?
ok "--keep-optins brings the recorded backend for a new --gotgan-vector-url" \
  '[ "$rc" = 0 ] && [ "$(cat "$vector_file")" = "$vector_url" ] && [ "$(cat "$backend_file")" = both ]'
run_install --apply --codex --verbatim-backend both --allow-drop-optins >/dev/null 2>&1
run_install --apply --codex --verbatim-backend both >/dev/null 2>&1
run_install --remove >/dev/null 2>&1
ok "--remove clears the backend file with the lanes" '[ ! -e "$backend_file" ] && ! grep -q "nunchi:#816" "$cron_store"'
cp "$cron_store" "$TMP/cron.before-bad-backend" 2>/dev/null || :
rc=0
# shellcheck disable=SC2034
out="$(run_install --apply --codex --verbatim-backend bogus 2>&1)" || rc=$?
ok "an invalid backend is a hard error (exit 2), cron untouched" \
  '[ "$rc" = 2 ] && grep -q "invalid verbatim backend" <<<"$out" && cmp -s "$cron_store" "$TMP/cron.before-bad-backend"'
rc=0
# shellcheck disable=SC2034
out="$(CCC_NUNCHI_VERBATIM_BACKEND=both run_install --apply --codex 2>&1)" || rc=$?
ok "CCC_NUNCHI_VERBATIM_BACKEND env selects the backend like the flag" \
  '[ "$rc" = 0 ] && grep -q "gotgan-refresh.sh codex" "$cron_store" && [ "$(cat "$backend_file")" = both ]'
rm -f "$hooks/nunchi/gotgan-refresh.sh"
rc=0
# shellcheck disable=SC2034
out="$(run_install --apply --codex --verbatim-backend both 2>&1)" || rc=$?
ok "missing gotgan hooks fail closed (exit 2) instead of a silent mempalace-only install" \
  '[ "$rc" = 2 ] && grep -q "gotgan hooks or transcript dir missing" <<<"$out"'
cp "$ROOT/claude/hooks/nunchi/gotgan-refresh.sh" "$hooks/nunchi/"; chmod 755 "$hooks/nunchi/gotgan-refresh.sh"
run_install --remove >/dev/null 2>&1

# --- #2275: a HOME-less launcher (systemd-run without Environment=HOME) used
# to kill the installer at `CODEX_HOME_DIR="${CODEX_HOME:-$HOME/.codex}"` with
# "HOME: unbound variable" and fail the whole self-update re-apply. The guard
# derives HOME from the passwd entry; only the absence of the crash is asserted.
no_home_env=()
for kv in "${common_env[@]}"; do
  case "$kv" in HOME=*|CODEX_HOME=*) ;; *) no_home_env+=("$kv") ;; esac
done
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=0
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(env -u HOME -u CODEX_HOME "${no_home_env[@]}" bash "$ROOT/scripts/install-nunchi.sh" 2>&1)" || rc=$?
ok "status (no args) without HOME in the environment does not die on an unbound HOME (#2275)" \
  '! grep -q "unbound variable" <<<"$out" && [ "$rc" = 0 ]'

# --- #2693: after a successful refresh the status records the read-only
# `repair-status` index consistency as `index_status`, so `state=ok` with an
# 80%-missing HNSW index (#2659) is no longer invisible. The layout is the one
# setup.sh installs: hooks/nunchi/mempalace-refresh.sh beside
# hooks/ccc_memory_probe.py (+ hooks/ccc_secure_fs.py), whose real
# parse_repair_status classifies the output. Fixtures mirror #2336/#2692.
ix_home="$TMP/ix-home"
ix_hooks="$ix_home/.claude/hooks"
ix_state="$ix_home/.claude/state"
ix_nunchi="$ix_home/.nunchi"
ix_status="$ix_nunchi/mempalace-refresh.status.json"
ix_calls="$TMP/ix-calls"
mkdir -p "$ix_hooks/nunchi" "$ix_state" "$ix_nunchi" "$ix_home/sessions" "$ix_home/bin"
printf 'on' > "$ix_state/nunchi.mode"
cp "$ROOT/claude/hooks/nunchi/mempalace-refresh.sh" "$ix_hooks/nunchi/"
chmod 755 "$ix_hooks/nunchi/mempalace-refresh.sh"
cp "$ROOT/scripts/ccc_memory_probe.py" "$ix_hooks/ccc_memory_probe.py"
cp "$ROOT/bridge/utils/secure_fs.py" "$ix_hooks/ccc_secure_fs.py"
chmod 644 "$ix_hooks/ccc_memory_probe.py" "$ix_hooks/ccc_secure_fs.py"
write_exec_stub "$ix_home/bin/mempalace" <<'SH'
printf '%s\n' "$*" >> "${IX_CALLS:?}"
case "${1:-}" in
  repair-status)
    [ -z "${IX_REPAIR_SLEEP:-}" ] || sleep "$IX_REPAIR_SLEEP"
    printf '%b\n' "${IX_REPAIR_TEXT:-}"
    exit "${IX_REPAIR_RC:-0}" ;;
  *) exit "${IX_SWEEP_RC:-0}" ;;
esac
SH
ix_refresh() { # [env...] — one hermetic claude refresh into $ix_status
  : > "$ix_calls"; rm -f "$ix_status"
  env -i PATH="/usr/bin:/bin" HOME="$ix_home" CCC_STATE_DIR="$ix_state" \
    NUNCHI_HOME="$ix_nunchi" CCC_NUNCHI_MEMPALACE_CLI="$ix_home/bin/mempalace" \
    IX_CALLS="$ix_calls" "$@" \
    bash "$ix_hooks/nunchi/mempalace-refresh.sh" claude "$ix_home/sessions" >/dev/null 2>&1
}
ix_diverged='  [drawers]\n    sqlite count:   56,690\n    hnsw count:     11,392\n    divergence:     45,298\n    status:         DIVERGED\n\n  [closets]\n    IX_SECRET_BODY'
ix_flush_lag='  [drawers]\n    sqlite count:   303,009\n    hnsw count:     302,895\n    divergence:     114\n    status:         OK\n    note: HNSW 302,895 / sqlite 303,009 (within flush-lag tolerance)\n\n  [closets]'

ix_refresh IX_REPAIR_TEXT="$ix_diverged"; rc=$?
ok "refresh success + DIVERGED repair-status records index_status=diverged (#2693)" \
  '[ "$rc" = 0 ] && jq -e '\''.schema == "ccc.nunchi.mempalace-refresh.v1" and .state == "ok" and .exit_code == 0
    and .index_status == {state:"diverged", sqlite:56690, hnsw:11392}'\'' "$ix_status" >/dev/null'
ok "index_status is read with a read-only repair-status after the sweep" \
  '[ "$(cat "$ix_calls")" = "sweep $ix_home/sessions"$'\''\n'\''"repair-status" ]'
ok "index_status stays body-free and the status owner-only" \
  '! grep -q "IX_SECRET_BODY\|closets" "$ix_status" && [ "$(stat -c %a "$ix_status")" = 600 ]'

ix_refresh IX_REPAIR_TEXT="$ix_flush_lag"; rc=$?
ok "#2336 flush-lag (OK + SQLite slightly ahead) records index_status=ok" \
  '[ "$rc" = 0 ] && jq -e '\''.state == "ok" and .index_status == {state:"ok", sqlite:303009, hnsw:302895}'\'' "$ix_status" >/dev/null'

ix_refresh IX_REPAIR_TEXT="$ix_diverged" IX_REPAIR_RC=3; rc=$?
ok "failing repair-status records index_status=unknown and the refresh stays ok" \
  '[ "$rc" = 0 ] && jq -e '\''.state == "ok" and .exit_code == 0 and .index_status == {state:"unknown", sqlite:-1, hnsw:-1}'\'' "$ix_status" >/dev/null'

ix_refresh IX_REPAIR_TEXT='no drawers section here'; rc=$?
ok "unparseable repair-status records index_status=unknown" \
  '[ "$rc" = 0 ] && jq -e '\''.state == "ok" and .index_status.state == "unknown"'\'' "$ix_status" >/dev/null'

ix_t0="$(date +%s)"
ix_refresh IX_REPAIR_TEXT="$ix_diverged" IX_REPAIR_SLEEP=30 CCC_NUNCHI_MEMPALACE_REPAIR_STATUS_TIMEOUT_SEC=1; rc=$?
# shellcheck disable=SC2034  # ix_elapsed is read via eval inside ok()
ix_elapsed=$(( $(date +%s) - ix_t0 ))
ok "a hung repair-status is time-bounded: index_status=unknown, refresh ok" \
  '[ "$rc" = 0 ] && [ "$ix_elapsed" -lt 10 ] && jq -e '\''.state == "ok" and .index_status.state == "unknown"'\'' "$ix_status" >/dev/null'

ix_refresh IX_REPAIR_TEXT="$ix_diverged" IX_SWEEP_RC=7; rc=$?
ok "a failed sweep records state=error without index_status and never runs repair-status" \
  '[ "$rc" = 7 ] && jq -e '\''.state == "error" and .exit_code == 7 and (has("index_status") | not)'\'' "$ix_status" >/dev/null && ! grep -q repair-status "$ix_calls"'

mv "$ix_hooks/ccc_memory_probe.py" "$ix_hooks/ccc_memory_probe.py.off"
ix_refresh IX_REPAIR_TEXT="$ix_diverged"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "without the installed probe parser the refresh records unknown and skips repair-status" \
  '[ "$rc" = 0 ] && jq -e '\''.state == "ok" and .index_status.state == "unknown"'\'' "$ix_status" >/dev/null && ! grep -q repair-status "$ix_calls"'
mv "$ix_hooks/ccc_memory_probe.py.off" "$ix_hooks/ccc_memory_probe.py"

# --- #2759: opt-in drop guard. Incident 2026-10-25: a re-run as
# `--apply --claude` on nodes recorded as `--apply --claude --judge-apply`
# removed the judge cron and overwrote the record, so self-update replayed the
# reduced argv from then on (unnoticed for 17 days). --apply now refuses before
# its first write unless the drop is acknowledged or carried forward.
# shellcheck disable=SC2034  # the snapshots below are read via eval inside ok()
guard_snap() {  # freeze everything a refused --apply must leave untouched
  cp "$cron_store" "$TMP/guard.cron"; cp "$nrec" "$TMP/guard.rec"
  cp "$claude_dir/settings.local.json" "$TMP/guard.settings"; cp "$state/nunchi.mode" "$TMP/guard.mode"
}
guard_untouched() {
  cmp -s "$TMP/guard.cron" "$cron_store" && cmp -s "$TMP/guard.rec" "$nrec" \
    && cmp -s "$TMP/guard.settings" "$claude_dir/settings.local.json" && cmp -s "$TMP/guard.mode" "$state/nunchi.mode"
}
guard_argv() { jq -c '.argv' "$nrec"; }
run_install --remove >/dev/null 2>&1
out="$(run_install --apply --codex 2>&1)"; rc=$?
ok "#2759 first install (no previous record) is never blocked" \
  '[ "$rc" = 0 ] && ! grep -q "REFUSED" <<<"$out" && [ "$(guard_argv)" = "[\"--apply\",\"--codex\"]" ]'
out="$(run_install --apply --codex --judge-apply --conflict-sweep 2>&1)"; rc=$?
ok "#2759 adding opt-ins to an existing install proceeds" \
  '[ "$rc" = 0 ] && ! grep -q "REFUSED" <<<"$out" && [ "$(guard_argv)" = "[\"--apply\",\"--codex\",\"--judge-apply\",\"--conflict-sweep\"]" ]'

# the incident: same command minus the opt-ins
guard_snap
out="$(run_install --apply --codex 2>&1)"; rc=$?
ok "#2759 re-apply that omits recorded opt-ins is refused with a non-zero exit" \
  '[ "$rc" = 5 ] && grep -q "^REFUSED: " <<<"$out" && grep -q "nothing was changed" <<<"$out"'
ok "#2759 refusal lists every opt-in that would be dropped" \
  'grep -qx "    --judge-apply " <<<"$out" && grep -qx "    --conflict-sweep " <<<"$out"'
ok "#2759 refusal prints the exact command that keeps them and names both switches" \
  'grep -q "To keep them: .*install-nunchi.sh --apply --codex --judge-apply --conflict-sweep$" <<<"$out" && grep -q -- "--keep-optins" <<<"$out" && grep -q -- "--allow-drop-optins" <<<"$out"'
ok "#2759 refused apply leaves crontab, install record, hook settings and mode untouched" 'guard_untouched'
ok "#2759 refused apply keeps the judge APPLY and conflict-sweep cron lines" \
  'grep "judge-batch.py" "$cron_store" | qgrep "NUNCHI_JUDGE_APPLY=1" && [ "$(grep -c " conflict-sweep " "$cron_store")" = 1 ]'

# self-update reapply replays the recorded argv verbatim: must never be refused
mapfile -t rec_argv < <(jq -r '.argv[]' "$nrec")
out="$(env "${common_env[@]}" bash "$ROOT/scripts/install-nunchi.sh" "${rec_argv[@]}" 2>&1)"; rc=$?
ok "#2759 replaying the recorded argv (self-update reapply) proceeds, record and lines unchanged" \
  '[ "$rc" = 0 ] && ! grep -q "REFUSED\|WARNING: --apply" <<<"$out" && [ "$(guard_argv)" = "[\"--apply\",\"--codex\",\"--judge-apply\",\"--conflict-sweep\"]" ] && grep "judge-batch.py" "$cron_store" | qgrep "NUNCHI_JUDGE_APPLY=1" && [ "$(grep -c " conflict-sweep " "$cron_store")" = 1 ]'
out="$(CCC_NUNCHI_JUDGE=1 CCC_NUNCHI_JUDGE_APPLY=1 CCC_NUNCHI_CONFLICT_SWEEP=1 run_install --apply --codex 2>&1)"; rc=$?
ok "#2759 opt-ins resolved from CCC_NUNCHI_* env count as present" \
  '[ "$rc" = 0 ] && ! grep -q "REFUSED" <<<"$out" && [ "$(guard_argv)" = "[\"--apply\",\"--codex\",\"--judge-apply\",\"--conflict-sweep\"]" ]'

# implied flags: --judge-apply implies --judge
guard_snap
out="$(run_install --apply --codex --judge --conflict-sweep 2>&1)"; rc=$?
ok "#2759 --judge after a recorded --judge-apply is a drop of apply mode" \
  '[ "$rc" = 5 ] && grep -qx "    --judge-apply " <<<"$out" && ! grep -qx "    --conflict-sweep " <<<"$out" && guard_untouched'
out="$(run_install --apply --codex --judge --conflict-sweep --allow-drop-optins 2>&1)"; rc=$?
ok "#2759 --allow-drop-optins proceeds and says what it dropped" \
  '[ "$rc" = 0 ] && ! grep -q "REFUSED" <<<"$out" && grep -q "as acknowledged (--allow-drop-optins)" <<<"$out" && grep -qx "    --judge-apply " <<<"$out"'
ok "#2759 acknowledged drop updates the record and disarms APPLY on the cron line" \
  '[ "$(guard_argv)" = "[\"--apply\",\"--codex\",\"--judge\",\"--conflict-sweep\"]" ] && [ "$(grep -c "judge-batch.py" "$cron_store")" = 1 ] && ! grep "judge-batch.py" "$cron_store" | qgrep "NUNCHI_JUDGE_APPLY"'
ok "#2759 the acknowledgement is never written to the install record" '! grep -q "allow-drop-optins\|keep-optins" "$nrec"'
out="$(run_install --apply --codex --judge-apply --conflict-sweep 2>&1)"; rc=$?
ok "#2759 --judge-apply alone covers a recorded --judge (upgrade, not a drop)" \
  '[ "$rc" = 0 ] && ! grep -q "REFUSED" <<<"$out" && [ "$(guard_argv)" = "[\"--apply\",\"--codex\",\"--judge-apply\",\"--conflict-sweep\"]" ]'
out="$(run_install --apply --codex --judge-apply --conflict-sweep --wiki-promote-apply 2>&1)"; rc=$?
ok "#2759 adding --wiki-promote-apply proceeds" '[ "$rc" = 0 ] && grep -q "wiki-promote-apply" "$nrec"'
guard_snap
out="$(run_install --apply --codex --judge-apply --conflict-sweep --wiki-promote 2>&1)"; rc=$?
ok "#2759 --wiki-promote after a recorded --wiki-promote-apply is a drop of apply mode" \
  '[ "$rc" = 5 ] && grep -qx "    --wiki-promote-apply " <<<"$out" && ! grep -qx "    --judge-apply " <<<"$out" && guard_untouched'

# dry-run (no --apply): same warning, exit and status output as before
guard_snap
out="$(run_install --codex 2>&1)"; rc=$?
ok "#2759 dry-run prints the drop warning and still exits 0 with the status block" \
  '[ "$rc" = 0 ] && grep -q "^WARNING: --apply with these arguments would be refused" <<<"$out" && grep -qx "    --judge-apply " <<<"$out" && grep -qx "    --wiki-promote-apply " <<<"$out" && grep -q "^mode: on" <<<"$out" && grep -q "^cron: " <<<"$out"'
ok "#2759 dry-run keep command includes --apply" \
  'grep -q "To keep them: .*install-nunchi.sh --apply --codex --judge-apply --wiki-promote-apply --conflict-sweep$" <<<"$out"'
ok "#2759 dry-run changes nothing" 'guard_untouched'
out="$(run_install 2>&1)"; rc=$?
ok "#2759 bare status (no install arguments) stays quiet" \
  '[ "$rc" = 0 ] && ! grep -q "WARNING: --apply\|REFUSED" <<<"$out" && grep -q "^mode: on" <<<"$out"'

# --keep-optins carries the recorded opt-ins forward instead of refusing
out="$(run_install --codex --keep-optins 2>&1)"; rc=$?
ok "#2759 dry-run with --keep-optins reports what would be carried, no warning" \
  '[ "$rc" = 0 ] && ! grep -q "WARNING: --apply\|REFUSED" <<<"$out" && grep -q "would carry forward" <<<"$out" && guard_untouched'
out="$(run_install --apply --codex --keep-optins 2>&1)"; rc=$?
ok "#2759 --apply --keep-optins re-applies with every recorded opt-in" \
  '[ "$rc" = 0 ] && ! grep -q "REFUSED" <<<"$out" && grep -q "keeping opt-in(s) recorded by the previous install" <<<"$out" && [ "$(guard_argv)" = "[\"--apply\",\"--codex\",\"--judge-apply\",\"--wiki-promote-apply\",\"--conflict-sweep\"]" ]'
ok "#2759 --keep-optins keeps the opt-in cron lines armed" \
  'grep "judge-batch.py" "$cron_store" | qgrep "NUNCHI_JUDGE_APPLY=1" && grep "wiki-promote.py" "$cron_store" | qgrep "NUNCHI_WIKI_PROMOTE_APPLY=1" && [ "$(grep -c " conflict-sweep " "$cron_store")" = 1 ]'
guard_snap
out="$(run_install --apply --codex --keep-optins --allow-drop-optins 2>&1)"; rc=$?
ok "#2759 --keep-optins and --allow-drop-optins are exclusive" \
  '[ "$rc" = 2 ] && grep -q "exclusive" <<<"$out" && guard_untouched'

# valued opt-ins: dropped when absent, a different value is an explicit choice
out="$(run_install --apply --codex --keep-optins --verbatim-backend both --gotgan-run-bytes 16777216 2>&1)"; rc=$?
ok "#2759 adding a verbatim backend and a gotgan pin proceeds" \
  '[ "$rc" = 0 ] && jq -e ".argv | index(\"--verbatim-backend\") and index(\"--gotgan-run-bytes\") and index(\"--judge-apply\")" "$nrec" >/dev/null'
guard_snap
out="$(run_install --apply --codex --judge-apply --wiki-promote-apply --conflict-sweep 2>&1)"; rc=$?
ok "#2759 omitting a recorded --verbatim-backend / --gotgan-run-bytes is refused, values shown" \
  '[ "$rc" = 5 ] && grep -qx "    --verbatim-backend both " <<<"$out" && grep -qx "    --gotgan-run-bytes 16777216 " <<<"$out" && guard_untouched'
out="$(run_install --apply --codex --judge-apply --wiki-promote-apply --conflict-sweep --verbatim-backend gotgan --gotgan-run-bytes 33554432 2>&1)"; rc=$?
ok "#2759 naming a different value for a valued opt-in is not a drop" \
  '[ "$rc" = 0 ] && ! grep -q "REFUSED" <<<"$out" && jq -e ".argv | index(\"gotgan\") and index(\"33554432\")" "$nrec" >/dev/null'
run_install --remove >/dev/null 2>&1
out="$(run_install --apply --piri --audience-scoped "$audience_root" 2>&1)"; rc=$?
guard_snap
out="$(run_install --apply --piri 2>&1)"
# shellcheck disable=SC2034  # rc2 is read via eval inside ok()
rc2=$?
ok "#2759 omitting a recorded --audience-scoped root is refused (no silent un-scoping)" \
  '[ "$rc" = 0 ] && [ "$rc2" = 5 ] && grep -qxF "    --audience-scoped $audience_root " <<<"$out" && guard_untouched'

# a missing, unreadable-as-JSON or malformed record never blocks an install
guard_bad_rc=0
# shellcheck disable=SC2034  # guard_bad_rc is read via eval inside ok()
for bad in '{not json' '' '[]' '{"schema":"ccc.install-record.v1","argv":"--judge-apply"}' \
  '{"schema":"ccc.install-record.v1","argv":["--apply","--codex","--judge-apply",7]}' \
  '{"schema":"ccc.install-record.v1","argv":["--apply","--codex","--judge-apply","--verbatim-backend"]}' \
  '{"schema":"something-else","argv":["--apply","--codex","--judge-apply"]}' \
  '{"schema":"ccc.install-record.v1"}'; do
  printf '%s' "$bad" > "$nrec"
  bad_out="$(run_install --apply --codex 2>&1)" || guard_bad_rc=1
  grep -q "REFUSED" <<<"$bad_out" && guard_bad_rc=1
  [ "$(guard_argv 2>/dev/null)" = '["--apply","--codex"]' ] || guard_bad_rc=1
done
ok "#2759 a malformed previous record (8 shapes) never blocks --apply and is replaced by a valid one" '[ "$guard_bad_rc" = 0 ]'
rm -f "$nrec"
out="$(run_install --apply --codex --judge 2>&1)"; rc=$?
ok "#2759 a missing record with live cron lines proceeds (nothing to compare against)" \
  '[ "$rc" = 0 ] && ! grep -q "REFUSED" <<<"$out" && [ "$(guard_argv)" = "[\"--apply\",\"--codex\",\"--judge\"]" ]'
# shellcheck disable=SC2034  # out/rc are read via eval inside ok()
out="$(run_install --help 2>&1)"
# shellcheck disable=SC2034
rc=$?
ok "#2759 --help documents the guard and both switches" \
  '[ "$rc" = 0 ] && grep -q -- "--keep-optins" <<<"$out" && grep -q -- "--allow-drop-optins" <<<"$out" && grep -q "Opt-in drop guard (#2759)" <<<"$out" && grep -q "never blocks an install" <<<"$out"'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
