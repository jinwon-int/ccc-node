#!/usr/bin/env bash
# harness: umask-rerun
# Tests for setup.sh backup safety.
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SETUP="$ROOT/setup.sh"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$ROOT/claude/hooks/lib/test-stub.sh"
# Fixtures supply every CCC_* input this suite needs; ambient harness variables
# from a live node must not reach them (#1023).
ccc_test_reset_hook_env
pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT

ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }
# Later guard-hook cases need the REAL tar/python/jq: the fake tar above only
# serves the backup-failure cases and would break a full install run.
REAL_PATH="$PATH"

# Route every setup-run systemd interaction away from the live tree (#885).
# A full (non-dry-run) $SETUP run reaches bridge/service-systemd.sh reconcile;
# without this suite-wide seam a root test run rewrites the real
# /etc/systemd/system/ccc-telegram-bridge.service with the case's scratch
# $HOME — observed live on dungae 2026-08-03, where a leaked $TMP/wk-home
# HOME poisoned the node's session storage. Cases that exercise the seam
# explicitly still override these per invocation.
export CCC_SYSTEMD_DIR="$TMP/systemd-seam"
export CCC_SYSTEMD_SCOPE=user
mkdir -p "$CCC_SYSTEMD_DIR"
printf '#!/usr/bin/env bash\nexit 0\n' > "$TMP/systemctl-stub"
chmod +x "$TMP/systemctl-stub"
export CCC_SYSTEMCTL="$TMP/systemctl-stub"

home="$TMP/home"
mkdir -p "$home/.claude" "$TMP/bin"
printf '{"existing":true}\n' > "$home/.claude/settings.json"

cat > "$TMP/bin/tar" <<'EOF'
#!/usr/bin/env bash
case "$1" in
  -czf) printf 'not a tar archive\n' > "$2"; exit 0 ;;
  -tzf) exit 1 ;;
esac
exec /usr/bin/tar "$@"
EOF
chmod +x "$TMP/bin/tar"

# shellcheck disable=SC2034  # settings_before is read via eval inside ok()
settings_before="$(cat "$home/.claude/settings.json")"
out="$(HOME="$home" PATH="$TMP/bin:$PATH" bash "$SETUP" 2>&1)"; rc=$?
settings_after="$(cat "$home/.claude/settings.json")"

ok "setup fails closed when backup tar validation fails" '[ "$rc" = 1 ] && grep -q "Backup validation failed" <<<"$out"'
ok "setup leaves existing settings untouched after failed backup validation" '[ "$settings_before" = "$settings_after" ]'

out="$(HOME="$home" PATH="$TMP/bin:$PATH" bash "$SETUP" --no-backup 2>&1)"; rc=$?
# shellcheck disable=SC2034  # settings_after is read via eval inside ok()
settings_after="$(cat "$home/.claude/settings.json")"
ok "setup validates the private rollback snapshot before installing" \
  '[ "$rc" != 0 ] && [ "$settings_before" = "$settings_after" ]'

nonroot_home="$TMP/nonroot-home"
nonroot_claude="$TMP/custom-claude"
nonroot_hermes="$TMP/custom-hermes"
nonroot_wiki="$TMP/custom-wiki-agent/bin/wiki-agent"
nonroot_bridge="$TMP/nonroot-workspace"
out="$(HOME="$nonroot_home" CCC_CLAUDE_DIR="$nonroot_claude" CCC_HERMES_DIR="$nonroot_hermes" CCC_WIKI_AGENT_BIN="$nonroot_wiki" CCC_BRIDGE_DEFAULT_PATH="$nonroot_bridge" bash "$SETUP" --dry-run 2>&1)"; rc=$?
ok "setup dry-run accepts explicit non-root path overrides" '[ "$rc" = 0 ] && grep -q "$nonroot_claude/CLAUDE.md" <<<"$out" && grep -q "CCC_HERMES_DIR=$nonroot_hermes" <<<"$out" && grep -q "$nonroot_wiki" <<<"$out" && grep -q -- "--path $nonroot_bridge" <<<"$out"'
# shellcheck disable=SC2034  # escaped_hooks is read via eval inside ok()
escaped_hooks="$(printf '%q' "$nonroot_claude/hooks")"
ok "setup dry-run renders the shared argv plan with shell escaping" \
  'grep -Fq -- "[dry-run] mkdir -p $escaped_hooks" <<<"$out"'
ok "setup executor does not evaluate command strings" \
  '! grep -Eq "(^|[[:space:]])eval([[:space:]]|$)" "$SETUP"'
ok "setup non-root dry-run avoids hardcoded root paths in checklist" '! grep -q "/root/.wiki-agent/bin/wiki-agent" <<<"$out" && ! grep -q -- "--path /root" <<<"$out"'
ok "setup non-root dry-run writes nothing to override dirs" '[ ! -e "$nonroot_claude" ] && [ ! -e "$nonroot_hermes" ]'
ok "setup dry-run does not create Codex plugin policy state" '[ ! -e "$nonroot_home/.codex" ]'
ok "setup dry-run reports Codex managed skills without creating CODEX_HOME" \
  '[ "$rc" = 0 ] && grep -Fq "ccc-doctor" <<<"$out" && grep -Fq "create" <<<"$out" && [ ! -e "$nonroot_home/.codex" ]'

# systemd transient units / timers do not export HOME (only User= services get
# it), and ccc-self-update runs setup.sh headless from exactly such contexts —
# with NO CCC_* overrides, so the `${CCC_*:-$HOME/...}` defaults dereference
# $HOME. Overrides must stay absent here: `${VAR:-word}` never evaluates the
# default when VAR is set, which would mask the bug this test pins.
# Regression: gwakga 2026-08-02 — `set -u` aborted at the first $HOME default
# ("setup.sh: line 87: HOME: unbound variable") and self-update rolled back.
out="$(env -u HOME bash "$SETUP" --dry-run 2>&1)"; rc=$?
ok "setup dry-run survives unset HOME (systemd/cron context)" \
  '[ "$rc" = 0 ] && ! grep -q "HOME: unbound variable" <<<"$out"'

# setup/self-update wiring must reach the canonical bridge renderer while
# remaining mutation-free in dry-run. Use only fixture paths and fake systemctl.
setup_sd="$TMP/setup-systemd"
setup_project="$TMP/setup-project"
setup_systemctl="$TMP/setup-systemctl"
setup_systemctl_calls="$TMP/setup-systemctl.calls"
mkdir -p "$setup_project"
printf '#!/usr/bin/env bash\necho "$*" >> "%s"\n' "$setup_systemctl_calls" > "$setup_systemctl"
chmod +x "$setup_systemctl"
HOME="$nonroot_home" CCC_SYSTEMD_DIR="$setup_sd" CCC_SYSTEMD_SCOPE=user \
  CCC_SYSTEMCTL="$setup_systemctl" bash "$ROOT/bridge/service-systemd.sh" \
  install --project-root "$setup_project" >/dev/null 2>&1
setup_unit="$setup_sd/ccc-telegram-bridge.service"
sed -i 's/^Restart=always$/Restart=on-failure/' "$setup_unit"
# shellcheck disable=SC2034  # setup_unit_before is read via eval inside ok()
setup_unit_before="$(sha256sum "$setup_unit")"
: > "$setup_systemctl_calls"
out="$(HOME="$nonroot_home" CCC_CLAUDE_DIR="$nonroot_claude" \
  CCC_HERMES_DIR="$nonroot_hermes" CCC_WIKI_AGENT_BIN="$nonroot_wiki" \
  CCC_SYSTEMD_DIR="$setup_sd" CCC_SYSTEMD_SCOPE=user \
  CCC_SYSTEMCTL="$setup_systemctl" bash "$SETUP" --dry-run 2>&1)"; rc=$?
ok "setup dry-run explicitly detects existing systemd unit drift" \
  '[ "$rc" = 0 ] && grep -q "systemd unit drift detected" <<<"$out"'
ok "setup dry-run leaves systemd unit and daemon untouched" \
  '[ "$(sha256sum "$setup_unit")" = "$setup_unit_before" ] && [ ! -s "$setup_systemctl_calls" ]'

out="$(HOME="$TMP/root-guard-home" CCC_CLAUDE_DIR=/ CCC_HERMES_DIR="$TMP/root-guard-hermes" bash "$SETUP" --dry-run 2>&1)"; rc=$?
ok "setup refuses filesystem-root Claude install target" '[ "$rc" = 2 ] && grep -q "filesystem-root" <<<"$out"'
out="$(HOME="$TMP/root-guard-home" CCC_CLAUDE_DIR="$TMP/root-guard-claude" CCC_HERMES_DIR=/ bash "$SETUP" --dry-run 2>&1)"; rc=$?
ok "setup refuses filesystem-root Hermes install target" '[ "$rc" = 2 ] && grep -q "filesystem-root" <<<"$out"'

out="$(HOME="$TMP/root-guard-home" CCC_CLAUDE_DIR=/tmp/.. CCC_HERMES_DIR="$TMP/root-guard-hermes" bash "$SETUP" --dry-run 2>&1)"; rc=$?
ok "setup refuses normalized filesystem-root aliases" '[ "$rc" = 2 ] && grep -q "filesystem-root" <<<"$out"'

mkdir -p "$TMP/live-claude-target"
ln -s "$TMP/live-claude-target" "$TMP/live-claude-link"
out="$(HOME="$TMP/root-guard-home" CCC_CLAUDE_DIR="$TMP/live-claude-link" CCC_HERMES_DIR="$TMP/root-guard-hermes" bash "$SETUP" --dry-run 2>&1)"; rc=$?
ok "setup refuses install roots with symlink components" '[ "$rc" = 2 ] && grep -q "symlink" <<<"$out"'

managed_link_claude="$TMP/managed-link-claude"
mkdir -p "$managed_link_claude" "$TMP/external-hooks"
ln -s "$TMP/external-hooks" "$managed_link_claude/hooks"
out="$(HOME="$TMP/root-guard-home" CCC_CLAUDE_DIR="$managed_link_claude" CCC_HERMES_DIR="$TMP/root-guard-hermes" bash "$SETUP" --dry-run 2>&1)"; rc=$?
ok "setup refuses managed artifact symlinks before mutation" '[ "$rc" = 2 ] && grep -q "managed artifact symlink" <<<"$out" && [ -z "$(find "$TMP/external-hooks" -mindepth 1 -print -quit)" ]'

hardlink_claude="$TMP/hardlink-claude"
mkdir -p "$hardlink_claude"
printf '%s\n' '{"shared":true}' > "$TMP/shared-settings.json"
ln "$TMP/shared-settings.json" "$hardlink_claude/settings.json"
out="$(HOME="$TMP/root-guard-home" CCC_CLAUDE_DIR="$hardlink_claude" CCC_HERMES_DIR="$TMP/root-guard-hermes" bash "$SETUP" --dry-run 2>&1)"; rc=$?
ok "setup refuses managed artifact hardlinks before mutation" \
  '[ "$rc" = 2 ] && grep -q "managed artifact hardlink" <<<"$out" && grep -q "shared" "$TMP/shared-settings.json"'

# Paths are data, never shell source. The historical run() helper passed these
# values through eval, so a quote plus command separator could execute a second
# command during an otherwise harmless install.
inject_marker="$TMP/setup-command-injection"
inject_claude="$TMP/claude'"$'\n'"; touch '$inject_marker'; #"
out="$(HOME="$TMP/inject-home" CCC_CLAUDE_DIR="$inject_claude" \
  CCC_HERMES_DIR="$TMP/inject-hermes" bash "$SETUP" --no-backup 2>&1)"; rc=$?
ok "setup treats quote and metacharacter paths as literal argv" \
  '[ "$rc" = 0 ] && [ ! -e "$inject_marker" ] && [ -f "$inject_claude/settings.json" ]'

# A failed staging copy must not leave a mixed old/new install. Inject a cp
# failure after setup has begun and compare representative managed artifacts.
txn_claude="$TMP/txn-claude"
txn_hermes="$TMP/txn-hermes"
mkdir -p "$txn_claude/hooks" "$txn_hermes" "$TMP/fail-bin"
printf '%s\n' '{"old":true}' > "$txn_claude/settings.json"
printf '%s\n' 'old-hook' > "$txn_claude/hooks/old-local.sh"
printf '%s\n' '{"oldLocal":true}' > "$txn_claude/settings.local.json"
# shellcheck disable=SC2034  # settings_txn_before is read via eval inside ok()
settings_txn_before="$(sha256sum "$txn_claude/settings.json")"
# shellcheck disable=SC2034  # hook_txn_before is read via eval inside ok()
hook_txn_before="$(sha256sum "$txn_claude/hooks/old-local.sh")"
# shellcheck disable=SC2034  # local_txn_before is read via eval inside ok()
local_txn_before="$(sha256sum "$txn_claude/settings.local.json")"
cat > "$TMP/fail-bin/cp" <<'EOF'
#!/usr/bin/env bash
count_file="${CCC_TEST_CP_COUNT:?}"
count="$(cat "$count_file" 2>/dev/null || echo 0)"
count=$((count + 1)); printf '%s' "$count" > "$count_file"
[ "$count" -eq "${CCC_TEST_CP_FAIL_AT:-3}" ] && exit 91
exec /bin/cp "$@"
EOF
chmod +x "$TMP/fail-bin/cp"
out="$(HOME="$TMP/txn-home" PATH="$TMP/fail-bin:$PATH" CCC_TEST_CP_COUNT="$TMP/cp.count" \
  CCC_CLAUDE_DIR="$txn_claude" CCC_HERMES_DIR="$txn_hermes" \
  bash "$SETUP" --no-backup 2>&1)"; rc=$?
ok "setup injected staging failure exits non-zero" '[ "$rc" != 0 ]'
ok "setup staging failure preserves installed artifacts byte-for-byte" \
  '[ "$(sha256sum "$txn_claude/settings.json")" = "$settings_txn_before" ] && [ "$(sha256sum "$txn_claude/hooks/old-local.sh")" = "$hook_txn_before" ] && [ "$(sha256sum "$txn_claude/settings.local.json")" = "$local_txn_before" ]'

# Hook settings merge is collision-safe at the mechanism layer even though the
# canonical base/overlay event sets remain disjoint by policy. Base hooks run
# first, overlay hooks second, and unrelated top-level settings are preserved.
merge_filter="$ROOT/scripts/merge-settings.jq"
merge_base="$TMP/merge-base.json"
merge_overlay="$TMP/merge-overlay.json"
merge_out="$TMP/merge-out.json"
printf '%s\n' '{"model":"base","hooks":{"SessionStart":[{"hooks":[{"command":"base-start"}]}]}}' > "$merge_base"
printf '%s\n' '{"hooks":{"SessionStart":[{"hooks":[{"command":"overlay-start"}]}],"Stop":[{"hooks":[{"command":"overlay-stop"}]}]}}' > "$merge_overlay"
if [ -f "$merge_filter" ]; then
  jq -s -f "$merge_filter" "$merge_base" "$merge_overlay" > "$merge_out" 2>/dev/null
  merge_rc=$?
else
  # shellcheck disable=SC2034  # merge_rc is read via eval inside ok()
  merge_rc=127
fi
ok "settings merge preserves both sides of a colliding hook event" \
  '[ "$merge_rc" = 0 ] && jq -e '\''(.hooks.SessionStart | length) == 2 and .hooks.SessionStart[0].hooks[0].command == "base-start" and .hooks.SessionStart[1].hooks[0].command == "overlay-start"'\'' "$merge_out" >/dev/null'
ok "settings merge preserves overlay-only events and base top-level settings" \
  'jq -e '\''.model == "base" and .hooks.Stop[0].hooks[0].command == "overlay-stop"'\'' "$merge_out" >/dev/null'

printf '%s\n' '{"model":"base-without-hooks"}' > "$merge_base"
printf '%s\n' '{"hooks":{"Stop":[{"hooks":[{"command":"overlay-stop"}]}]}}' > "$merge_overlay"
missing_base_out="$TMP/merge-missing-base.json"
jq -s -f "$merge_filter" "$merge_base" "$merge_overlay" > "$missing_base_out" 2>/dev/null
# shellcheck disable=SC2034  # missing_base_rc is read via eval inside ok()
missing_base_rc=$?
ok "settings merge accepts a base without hooks" \
  '[ "$missing_base_rc" = 0 ] && jq -e '\''.model == "base-without-hooks" and (.hooks.Stop | length) == 1'\'' "$missing_base_out" >/dev/null'

printf '%s\n' '{"hooks":{"SessionStart":[{"hooks":[{"command":"base-start"}]}]}}' > "$merge_base"
printf '%s\n' '{"permissions":{"allow":[]}}' > "$merge_overlay"
missing_overlay_out="$TMP/merge-missing-overlay.json"
jq -s -f "$merge_filter" "$merge_base" "$merge_overlay" > "$missing_overlay_out" 2>/dev/null
# shellcheck disable=SC2034  # missing_overlay_rc is read via eval inside ok()
missing_overlay_rc=$?
ok "settings merge accepts an overlay without hooks" \
  '[ "$missing_overlay_rc" = 0 ] && jq -e '\''(.hooks.SessionStart | length) == 1'\'' "$missing_overlay_out" >/dev/null'

printf '%s\n' '{"hooks":{"SessionStart":{}}}' > "$merge_base"
printf '%s\n' '{"hooks":{"SessionStart":[]}}' > "$merge_overlay"
jq -s -f "$merge_filter" "$merge_base" "$merge_overlay" > /dev/null 2>&1
# shellcheck disable=SC2034  # invalid_hook_rc is read via eval inside ok()
invalid_hook_rc=$?
ok "settings merge rejects non-array hook event values" '[ "$invalid_hook_rc" != 0 ]'
ok "setup uses the tracked collision-safe settings merge filter" \
  'grep -Fq '\''jq -s -f "$SRC/scripts/merge-settings.jq"'\'' "$SETUP"'

# HOME-path rewriting is source-driven. Existing node-local files outside the
# installed harness must not be scanned or rewritten.
rewrite_claude="$TMP/rewrite-claude"
rewrite_hermes="$TMP/rewrite-hermes"
mkdir -p "$rewrite_claude"
mkdir -p "$TMP/rewrite-home/.piri/agent"
printf '%s\n' 'credential-note=/root/.claude/private' > "$rewrite_claude/.credentials.json"
# shellcheck disable=SC2034  # credential_before is read via eval inside ok()
credential_before="$(sha256sum "$rewrite_claude/.credentials.json")"
out="$(HOME="$TMP/rewrite-home" CCC_CLAUDE_DIR="$rewrite_claude" CCC_HERMES_DIR="$rewrite_hermes" bash "$SETUP" --no-backup 2>&1)"; rc=$?
ok "custom-path rewrite leaves node-local credentials untouched" \
  '[ "$rc" = 0 ] && [ "$(sha256sum "$rewrite_claude/.credentials.json")" = "$credential_before" ]'
ok "setup installs the Codex common managed skill set with provenance" \
  '[ -f "$TMP/rewrite-home/.codex/skills/ccc-doctor/SKILL.md" ] && [ -f "$TMP/rewrite-home/.codex/skills/ccc-node-status/SKILL.md" ] && [ -f "$TMP/rewrite-home/.codex/skills/ccc-security-audit/SKILL.md" ] && [ -f "$TMP/rewrite-home/.codex/skills/ccc-agent-cron/SKILL.md" ] && [ -f "$TMP/rewrite-home/.codex/skills/ccc-self-update/SKILL.md" ] && [ -f "$TMP/rewrite-home/.codex/skills/ccc-wiki-record/SKILL.md" ] && jq -e ".manager == \"ccc-node\"" "$TMP/rewrite-home/.codex/skills/ccc-doctor/.ccc-node-managed.json" >/dev/null'
ok "setup installs the opt-in central skill promoter executable" \
  '[ -x "$rewrite_claude/hooks/ccc-skill-promotion.py" ] && cmp -s "$ROOT/scripts/ccc-skill-promotion.py" "$rewrite_claude/hooks/ccc-skill-promotion.py"'
ok "setup installs the piri session projector beside the sweep (#1652)" \
  '[ -x "$rewrite_claude/hooks/piri-session-normalize.py" ] && cmp -s "$ROOT/scripts/piri-session-normalize.py" "$rewrite_claude/hooks/piri-session-normalize.py"'
ok "setup installs the exact-commit private skill sync executable" \
  '[ -x "$rewrite_claude/hooks/ccc-fleet-skills-sync.py" ] && cmp -s "$ROOT/scripts/ccc-fleet-skills-sync.py" "$rewrite_claude/hooks/ccc-fleet-skills-sync.py"'
# shellcheck disable=SC2034  # rewrite_agent_cron is read via eval inside ok()
rewrite_agent_cron="$rewrite_claude/state/agent-cron/tasks.json"
ok "setup registers the self-update command task against the real agent-cron contract" \
  'jq -e --arg hook "$rewrite_claude/hooks/ccc-self-update.sh" '\''[.tasks[] | select(.id == "self-update" and .enabled == true and .notify == "telegram-owner-on-failure" and .successExitCodes == [0,8,11] and .payload.kind == "command" and .payload.argv == [$hook,"run"] and (.prompt | length > 0))] | length == 1'\'' "$rewrite_agent_cron" >/dev/null'
# --- #1042: reinstall must REPLACE managed files via rename, never truncate the
# installed inode in place. bash reads a running script incrementally by inode,
# so an in-place cp made the cron-run installed self-update hook (which invokes
# setup.sh) crash mid-run with a spurious syntax error — after the repo update
# but before service restart / audit record (silent half-apply, 9/12 fleet
# nodes on 2026-08-07). The staged temp is created while the old inode is still
# linked, so a rename-based install ALWAYS changes the destination inode.
# shellcheck disable=SC2034  # selfupdate_ino_before is read via eval inside ok()
selfupdate_ino_before="$(stat -c '%i' "$rewrite_claude/hooks/ccc-self-update.sh")"
# shellcheck disable=SC2034  # hooktree_ino_before is read via eval inside ok()
hooktree_ino_before="$(stat -c '%i' "$rewrite_claude/hooks/checkpoint.sh")"
HOME="$TMP/rewrite-home" CCC_CLAUDE_DIR="$rewrite_claude" CCC_HERMES_DIR="$rewrite_hermes" \
  bash "$SETUP" --no-backup >/dev/null 2>&1
# --- #1402: node-local settings.json env keys survive a re-render -------------
# Keys the template does not declare (e.g. a node-local experiment flag) are
# node-local and must be re-applied; template keys stay repo-owned (a
# node-local override of one is dropped, by design).
env_home="$TMP/env-home"; env_claude="$env_home/.claude"; env_hermes="$env_home/.hermes"
mkdir -p "$env_claude" "$env_hermes"
HOME="$env_home" CCC_CLAUDE_DIR="$env_claude" CCC_HERMES_DIR="$env_hermes" bash "$SETUP" --no-backup >/dev/null 2>&1
jq '.env.CCC_NODE_LOCAL_EXPERIMENT_FLAG = "off" | .env.CCC_USAGE_BUDGET_TOKENS_CLAUDE = "5000000" | .env.BASH_MAX_TIMEOUT_MS = "1"' \
  "$env_claude/settings.json" > "$TMP/env-seeded.json" && mv "$TMP/env-seeded.json" "$env_claude/settings.json"
out="$(HOME="$env_home" CCC_CLAUDE_DIR="$env_claude" CCC_HERMES_DIR="$env_hermes" bash "$SETUP" --no-backup 2>&1)"
ok "node-local env keys survive setup re-render (#1402)" \
  'jq -e ".env.CCC_NODE_LOCAL_EXPERIMENT_FLAG == \"off\" and .env.CCC_USAGE_BUDGET_TOKENS_CLAUDE == \"5000000\"" "$env_claude/settings.json" >/dev/null'
ok "template-declared env keys stay repo-owned (node override dropped)" \
  '[ "$(jq -r ".env.BASH_MAX_TIMEOUT_MS" "$env_claude/settings.json")" = "$(jq -r ".env.BASH_MAX_TIMEOUT_MS" "$ROOT/claude/settings.base.json")" ]'
ok "env preservation is logged with the key names" 'grep -q "preserved node-local settings env keys: .*CCC_NODE_LOCAL_EXPERIMENT_FLAG" <<<"$out"'
out="$(HOME="$env_home" CCC_CLAUDE_DIR="$env_claude" CCC_HERMES_DIR="$env_hermes" bash "$SETUP" --no-backup --dry-run 2>&1)"
ok "dry-run only announces env preservation" 'grep -q "\[dry-run\] preserve node-local settings env keys" <<<"$out"'
# --- #2011 A: skill-listing policy runs after the merge; its keys survive ----
# setup applies the policy once repo skills are installed: core skills keep
# their description, non-core ones become "name-only", and the budget key is
# set only when absent. A re-render must carry the operator's and the policy's
# skillOverrides / skillListingBudgetFraction / skillListingMaxDescChars.
sl_home="$TMP/sl-home"; sl_claude="$sl_home/.claude"; sl_hermes="$sl_home/.hermes"
mkdir -p "$sl_claude" "$sl_hermes"
HOME="$sl_home" CCC_CLAUDE_DIR="$sl_claude" CCC_HERMES_DIR="$sl_hermes" bash "$SETUP" --no-backup >/dev/null 2>&1
ok "setup applies the skill-listing policy (budget key set when absent)" \
  'jq -e ".skillListingBudgetFraction == 0.02" "$sl_claude/settings.json" >/dev/null && [ -f "$sl_claude/state/skill-listing-policy.json" ]'
ok "core skill keeps its description; non-core repo skill is name-only" \
  'jq -e "(.skillOverrides | has(\"gh-pr-flow\") | not) and .skillOverrides[\"hwp-forge-donor-template-restore-build\"] == \"name-only\"" "$sl_claude/settings.json" >/dev/null'
ok "setup installs the policy and its core list into hooks/" \
  '[ -x "$sl_claude/hooks/ccc-skill-listing-policy.py" ] && [ -f "$sl_claude/hooks/skill-listing-core.txt" ]'
jq '.skillOverrides["gh-pr-flow"] = "off" | .skillListingBudgetFraction = 0.05 | .skillListingMaxDescChars = 500' \
  "$sl_claude/settings.json" > "$TMP/sl-seeded.json" && mv "$TMP/sl-seeded.json" "$sl_claude/settings.json"
out="$(HOME="$sl_home" CCC_CLAUDE_DIR="$sl_claude" CCC_HERMES_DIR="$sl_hermes" bash "$SETUP" --no-backup 2>&1)"
ok "operator skill-listing keys survive setup re-render" \
  'jq -e ".skillOverrides[\"gh-pr-flow\"] == \"off\" and .skillListingBudgetFraction == 0.05 and .skillListingMaxDescChars == 500" "$sl_claude/settings.json" >/dev/null'
ok "policy-owned name-only entries survive setup re-render" \
  'jq -e ".skillOverrides[\"hwp-forge-donor-template-restore-build\"] == \"name-only\"" "$sl_claude/settings.json" >/dev/null'
ok "skill-listing key preservation is logged" 'grep -q "preserved node-local settings keys: .*skillOverrides" <<<"$out"'
ok "setup never writes an off override of its own" \
  '[ "$(jq -r "[.skillOverrides | to_entries[] | select(.value == \"off\") | .key] | join(\",\")" "$sl_claude/settings.json")" = "gh-pr-flow" ]'
# --- #1920: every top-level key the templates do not declare is node-local ---
# effortLevel (set by the CLI's /effort) was the third key lost to a re-render
# after model (#1235) and env keys (#1402). Seed node-local top-level keys of
# several JSON types next to a model pin, a node-local env key and a node-local
# override of a template-declared key, then re-render twice (setup + the next
# self-update tick): the node-local ones survive, the template one is reset.
jq '.effortLevel = "medium" | .alwaysThinkingEnabled = true
    | .modelSettings = {"claude-opus-5": {"effortLevel": "high"}}
    | .model = "claude-fable-5" | .env.CCC_NODE_LOCAL_1920 = "kept"
    | .outputStyle = "node-local-override"' \
  "$sl_claude/settings.json" > "$TMP/tl-seeded.json" && mv "$TMP/tl-seeded.json" "$sl_claude/settings.json"
out="$(HOME="$sl_home" CCC_CLAUDE_DIR="$sl_claude" CCC_HERMES_DIR="$sl_hermes" bash "$SETUP" --no-backup --dry-run 2>&1)"
ok "dry-run announces the node-local top-level keys it would preserve" \
  'grep -q "\[dry-run\] preserve node-local settings keys: .*effortLevel" <<<"$out" && jq -e ".effortLevel == \"medium\"" "$sl_claude/settings.json" >/dev/null'
out="$(HOME="$sl_home" CCC_CLAUDE_DIR="$sl_claude" CCC_HERMES_DIR="$sl_hermes" bash "$SETUP" --no-backup 2>&1)"
HOME="$sl_home" CCC_CLAUDE_DIR="$sl_claude" CCC_HERMES_DIR="$sl_hermes" bash "$SETUP" --no-backup >/dev/null 2>&1
ok "node-local top-level keys survive two re-renders (#1920)" \
  'jq -e ".effortLevel == \"medium\" and .alwaysThinkingEnabled == true and .modelSettings[\"claude-opus-5\"].effortLevel == \"high\"" "$sl_claude/settings.json" >/dev/null'
ok "model pin, node-local env key and skill-listing keys survive alongside" \
  'jq -e ".model == \"claude-fable-5\" and .env.CCC_NODE_LOCAL_1920 == \"kept\" and .skillListingBudgetFraction == 0.05 and .skillOverrides[\"gh-pr-flow\"] == \"off\"" "$sl_claude/settings.json" >/dev/null'
ok "template-declared top-level keys stay repo-owned (node override dropped)" \
  '[ "$(jq -r .outputStyle "$sl_claude/settings.json")" = "$(jq -r .outputStyle "$ROOT/claude/settings.base.json")" ]'
ok "top-level preservation logs the key names, not the model pin" \
  'grep -q "preserved node-local settings keys: .*effortLevel" <<<"$out" && ! grep -Eq "preserved node-local settings keys: (.*,)?model(,|\$)" <<<"$out" && grep -q "preserved node-local model pin: claude-fable-5" <<<"$out"'
# --- #1436: the retired Honcho credential is never resurrected by setup ------
# Two full setup runs above would have re-seeded hermes/honcho.template.json
# on the old behavior; the disposal (slice 5) must stick.
ok "setup does not resurrect the retired honcho.json credential (#1436)" \
  '[ ! -e "$env_hermes/honcho.json" ]'
# --- #1403: the self-update agent-cron task is registered only where the
# ccc-agent-cron timer exists. The fixture systemctl stub above exits 0 for
# every verb, i.e. "timer enabled", which is why the registration test passes.
gate_home="$TMP/gate-home"; gate_claude="$gate_home/.claude"; gate_hermes="$gate_home/.hermes"
mkdir -p "$gate_claude" "$gate_hermes"
printf '#!/usr/bin/env bash\nexit 1\n' > "$TMP/systemctl-no-timer"
chmod +x "$TMP/systemctl-no-timer"
out="$(HOME="$gate_home" CCC_CLAUDE_DIR="$gate_claude" CCC_HERMES_DIR="$gate_hermes" \
  CCC_SYSTEMCTL="$TMP/systemctl-no-timer" bash "$SETUP" --no-backup 2>&1)"
ok "no agent-cron timer: self-update task is NOT registered (#1403)" \
  '{ [ ! -f "$gate_claude/state/agent-cron/tasks.json" ] || [ "$(jq "[.tasks[]? | select(.id == \"self-update\")] | length" "$gate_claude/state/agent-cron/tasks.json")" = 0 ]; }'
ok "no agent-cron timer: setup says why" 'grep -q "agent-cron timer absent" <<<"$out"'
out="$(HOME="$gate_home" CCC_CLAUDE_DIR="$gate_claude" CCC_HERMES_DIR="$gate_hermes" \
  CCC_SYSTEMCTL="$TMP/systemctl-no-timer" CCC_SELF_UPDATE_REGISTER_CRON=force bash "$SETUP" --no-backup 2>&1)"
ok "CCC_SELF_UPDATE_REGISTER_CRON=force bypasses the timer gate" \
  '[ "$(jq "[.tasks[]? | select(.id == \"self-update\")] | length" "$gate_claude/state/agent-cron/tasks.json")" = 1 ]'
ok "setup self-update task registration is idempotent" \
  '[ "$(jq '\''[.tasks[] | select(.id == "self-update")] | length'\'' "$rewrite_agent_cron")" = 1 ]'
ok "reinstall replaces the self-update hook inode (rename, never in-place truncate)" \
  '[ "$(stat -c "%i" "$rewrite_claude/hooks/ccc-self-update.sh")" != "$selfupdate_ino_before" ] && [ -x "$rewrite_claude/hooks/ccc-self-update.sh" ] && grep -Fq "lib/harness-paths.sh" "$rewrite_claude/hooks/ccc-self-update.sh"'
ok "reinstall replaces hook-tree inodes and keeps them executable" \
  '[ "$(stat -c "%i" "$rewrite_claude/hooks/checkpoint.sh")" != "$hooktree_ino_before" ] && [ -x "$rewrite_claude/hooks/checkpoint.sh" ]'
ok "atomic staging leaves no hidden temp files behind" \
  '[ -z "$(find "$rewrite_claude" -name ".*.??????" 2>/dev/null)" ]'
ok "setup installs the Piri web skill when a Piri agent dir exists" \
  '[ -f "$TMP/rewrite-home/.piri/agent/skills/web/SKILL.md" ] && [ -x "$TMP/rewrite-home/.piri/agent/skills/web/web_search.py" ] && [ -x "$TMP/rewrite-home/.piri/agent/skills/web/web_fetch.py" ] && [ -x "$TMP/rewrite-home/.piri/agent/skills/web/web_developer.py" ] && cmp -s "$ROOT/piri/skills/web/web_search.py" "$TMP/rewrite-home/.piri/agent/skills/web/web_search.py"'
# --- #1692: the piri skill-usage extension installs beside the skills --------
ok "setup installs the skill-usage extension into the Piri agent dir" \
  '[ -f "$TMP/rewrite-home/.piri/agent/extensions/skill-usage.ts" ]'
ok "installed extension is byte-identical to the repo source" \
  'cmp -s "$ROOT/piri/extensions/skill-usage.ts" "$TMP/rewrite-home/.piri/agent/extensions/skill-usage.ts"'
ok "setup records the installed extension in its manifest" \
  'grep -q "^skill-usage.ts " "$TMP/rewrite-home/.piri/agent/state/repo-extensions.manifest"'
ok "setup never ships extension test harnesses" \
  '[ ! -e "$TMP/rewrite-home/.piri/agent/extensions/skill-usage.test.ts" ]'
ok "setup without a Piri agent dir installs no extensions" '[ ! -e "$TMP/home/.piri" ]'
# --- #1692: explicit Piri root and same-name user ownership ------------------
ext_home="$TMP/ext-home"; ext_claude="$TMP/ext-claude"; ext_hermes="$TMP/ext-hermes"
ext_agent="$TMP/custom piri agent"; ext_dir="$ext_agent/extensions"
mkdir -p "$ext_dir" "$ext_agent/state" "$ext_claude" "$ext_hermes"
printf 'user-owned bytes\n' > "$ext_dir/user-local.ts"
printf 'node-modified bytes\n' > "$ext_dir/skill-usage.ts"
out="$(HOME="$ext_home" PIRI_CODING_AGENT_DIR="$ext_agent" CCC_CLAUDE_DIR="$ext_claude" CCC_HERMES_DIR="$ext_hermes" bash "$SETUP" --no-backup 2>&1)"; rc=$?
ok "setup honors explicit Piri root with spaces" '[ "$rc" = 0 ] && [ -f "$ext_agent/state/repo-extensions.manifest" ]'
ok "setup keeps node-owned extensions untouched" \
  '[ "$(cat "$ext_dir/user-local.ts")" = "user-owned bytes" ]'
ok "setup preserves a same-name user extension without manifest ownership" \
  '[ "$(cat "$ext_dir/skill-usage.ts")" = "node-modified bytes" ]'
ok "setup never records unowned files in the extension manifest" \
  '[ ! -s "$ext_agent/state/repo-extensions.manifest" ]'
# Repo skills install as refreshed copies from the claude + shared trees, with
# a manifest-driven prune for skills the repo no longer ships. Real dirs only
# — the managed-artifact guard refuses symlinks by design (harness_paths.py).
legacy_home="$TMP/legacy-home"
legacy_claude="$legacy_home/.claude"
mkdir -p "$legacy_claude/skills/wiki-record" "$legacy_claude/skills/node-local-only" \
  "$legacy_claude/skills/ghost-skill" "$legacy_claude/skills/edited-skill" "$legacy_claude/state"
printf 'stale copy\n' > "$legacy_claude/skills/wiki-record/SKILL.md"
printf 'node-local\n' > "$legacy_claude/skills/node-local-only/SKILL.md"
printf 'ghost\n' > "$legacy_claude/skills/ghost-skill/SKILL.md"
printf 'edited\n' > "$legacy_claude/skills/edited-skill/SKILL.md"
# Hash recipe must match skill_tree_hash() exactly, including the LC_ALL=C
# collation pin — the prune verdict compares this recorded hash against one.
ghost_hash="$(cd "$legacy_claude/skills/ghost-skill" && find . -type f -exec sha256sum {} + | LC_ALL=C sort -k2 | sha256sum | awk '{print $1}')"
printf 'ghost-skill %s\nedited-skill %s\n' "$ghost_hash" "deadbeef" > "$legacy_claude/state/repo-skills.manifest"
HOME="$legacy_home" CCC_CLAUDE_DIR="$legacy_claude" CCC_HERMES_DIR="$legacy_home/.hermes" \
  bash "$SETUP" --no-backup >/dev/null 2>&1
ok "setup refreshes repo skill copies from the claude + shared trees" \
  'cmp -s "$legacy_claude/skills/wiki-record/SKILL.md" "$ROOT/skills/wiki-record/SKILL.md" && [ ! -L "$legacy_claude/skills/wiki-record" ] && [ -f "$legacy_claude/skills/gh-pr-flow/SKILL.md" ] && ! grep -q "stale copy" "$legacy_claude/skills/wiki-record/SKILL.md"'
ok "setup prunes repo-removed skills when the copy is unmodified" \
  '[ ! -e "$legacy_claude/skills/ghost-skill" ]'
ok "setup keeps repo-removed skills the node edited locally" \
  '[ -f "$legacy_claude/skills/edited-skill/SKILL.md" ]'
ok "setup leaves node-local skills untouched" \
  'grep -q "node-local" "$legacy_claude/skills/node-local-only/SKILL.md"'
ok "setup records the installed skill set in the manifest" \
  'grep -q "^wiki-record " "$legacy_claude/state/repo-skills.manifest" && grep -q "^gh-pr-flow " "$legacy_claude/state/repo-skills.manifest"'
# Recording the name is not enough: the canonical-path rewrite edits installed
# skill files after they were hashed, so without a re-record every rewritten
# skill (gh-pr-flow, mcp-add, self-update all embed /opt/ccc-node) carries a
# stale hash and the prune above can never fire for it. This case runs on a
# non-canonical CLAUDE_DIR *and* checkout, so the rewrite really does fire.
manifest_hashes_match() { # manifest_hashes_match <claude-dir>
  # setup.sh records hashes with skill_tree_hash(), which pins LC_ALL=C for the
  # path sort. This verifier MUST use the identical recipe or mixed-case file
  # names (gh-pr-flow: SKILL.md vs approve-*.sh) collate differently under a
  # UTF-8 locale and read as drift — the false FAIL of #1292 that only passes
  # on CI because runners run under the C locale.
  local root="$1" sname shash actual
  [ -f "$root/state/repo-skills.manifest" ] || return 1
  while read -r sname shash; do
    [ -n "$sname" ] || continue
    [ -d "$root/skills/$sname" ] || continue
    actual="$(cd "$root/skills/$sname" && find . -type f -exec sha256sum {} + | LC_ALL=C sort -k2 | sha256sum | awk '{print $1}')"
    [ "$actual" = "$shash" ] || { echo "  manifest hash drift: $sname" >&2; return 1; }
  done < "$root/state/repo-skills.manifest"
  return 0
}
ok "setup records manifest hashes matching the installed bytes after the rewrite" \
  'manifest_hashes_match "$legacy_claude"'

# --- #1330: reinstalling a repo-managed skill must never silently destroy
# node edits to the installed copy. Three verdicts at install time, keyed off
# the manifest baseline: node-edited + repo unchanged -> keep the node copy;
# node-edited + both changed -> install the repo copy but preserve the node
# copy under backups/skill-edits/; anything else installs as before.
#
# Unit half: exercise the extracted functions directly so every branch of the
# verdict matrix is reachable without mutating the real repo trees.
unit_functions="$(sed -n \
  -e '/^atomic_install()/,/^}/p' \
  -e '/^skill_tree_hash()/,/^}/p' \
  -e '/^manifest_hash_for()/,/^}/p' \
  -e '/^repo_file_hash()/,/^}/p' \
  -e '/^manifest_entry_hash()/,/^}/p' \
  -e '/^install_repo_files_into()/,/^}/p' \
  -e '/^extension_path_is_safe()/,/^}/p' \
  -e '/^install_repo_extensions_into()/,/^}/p' \
  -e '/^install_repo_skills_into()/,/^}/p' \
  -e '/^refresh_skill_manifest_hashes()/,/^}/p' \
  "$SETUP")"
[ -n "$unit_functions" ]
ok "setup.sh exposes the skill-install functions for unit extraction" '[ -n "$unit_functions" ]'

unit_run() { # unit_run <case-name> <snippet> — sandbox + extracted functions, prints captured output
  local cdir="$TMP/unit/$1" snippet="$2"
  rm -rf "$cdir"; mkdir -p "$cdir/repo-skills" "$cdir/skills" "$cdir/state"
  ( set -uo pipefail
    # shellcheck disable=SC2034  # DRY is read by the setup.sh functions sourced from $unit_functions below
    DRY=0
    run() { "$@"; }
    note() { printf '  - %s\n' "$*"; }
    source /dev/stdin <<<"$unit_functions"
    cd "$cdir" || exit 1
    eval "$snippet"
  ) 2>&1
}
unit_manifest() { printf '%s/state/repo-skills.manifest\n' "$TMP/unit/$1"; }
# identical recipe to skill_tree_hash(); kept outside snippets so quoted awk
# bodies never fight the snippet quoting
tree_hash_of() { (cd "$1" && find . -type f -exec sha256sum {} + | LC_ALL=C sort -k2 | sha256sum | awk '{print $1}'); }

# Case: fresh install (no existing copy) records the repo tree hash.
unit_run fresh '
  mkdir -p repo-skills/skill-a
  printf "repo bytes\n" > repo-skills/skill-a/SKILL.md
  install_repo_skills_into skills state/repo-skills.manifest repo-skills
'
ok "unit: fresh install writes the skill and records its hash" \
  '[ "$(cat "$TMP/unit/fresh/skills/skill-a/SKILL.md")" = "repo bytes" ] && grep -q "^skill-a " "$(unit_manifest fresh)"'

# Case (#2843 2b): a umask-0002 account installs no group/other-writable skill
# files or dirs, fixes a kept node-modified copy, and never moves the verdict.
unit_run umask002 '
  umask 0002
  mkdir -p repo-skills/skill-a/sub repo-skills/skill-b skills/skill-b state
  printf "repo bytes\n" > repo-skills/skill-a/SKILL.md
  printf "x\n" > repo-skills/skill-a/sub/run.sh; chmod 775 repo-skills/skill-a/sub/run.sh
  printf "repo b\n" > repo-skills/skill-b/SKILL.md
  printf "node edits\n" > skills/skill-b/SKILL.md; chmod 664 skills/skill-b/SKILL.md; chmod 775 skills/skill-b
  printf "skill-b %s\n" "$(tree_hash_of repo-skills/skill-b)" > state/repo-skills.manifest
  chmod 775 skills
  install_repo_skills_into skills state/repo-skills.manifest repo-skills
' >/dev/null
# shellcheck disable=SC2034  # u2 is read via eval inside ok()
u2="$TMP/unit/umask002"
ok "unit(#2843): umask 0002 install leaves no group/other-writable file or dir" \
  '[ -z "$(find "$u2/skills" -perm /022 -print)" ]'
ok "unit(#2843): exec bit survives the go-w normalisation" \
  '[ "$(stat -c %a "$u2/skills/skill-a/sub/run.sh")" = 755 ] && [ "$(stat -c %a "$u2/skills/skill-a/SKILL.md")" = 644 ]'
ok "unit(#2843): kept node-modified copy is fixed in place, bytes and baseline intact" \
  '[ "$(cat "$u2/skills/skill-b/SKILL.md")" = "node edits" ] && grep -q "^skill-b $(tree_hash_of "$u2/repo-skills/skill-b")$" "$u2/state/repo-skills.manifest"'
ok "unit(#2843): manifest is not group/other-writable" \
  '[ -z "$(find "$u2/state/repo-skills.manifest" -perm /022 -print)" ]'

# Case: node edited, repo unchanged -> keep the node copy, baseline preserved.
out="$(unit_run keep '
  mkdir -p repo-skills/skill-a skills/skill-a state
  printf "repo bytes\n" > repo-skills/skill-a/SKILL.md
  printf "node edits\n" > skills/skill-a/SKILL.md
  printf "skill-a %s\n" "$(tree_hash_of repo-skills/skill-a)" > state/repo-skills.manifest
  install_repo_skills_into skills state/repo-skills.manifest repo-skills
')"
ok "unit: keep leaves the node copy byte-intact" \
  '[ "$(cat "$TMP/unit/keep/skills/skill-a/SKILL.md")" = "node edits" ]'
ok "unit: keep preserves the manifest baseline instead of re-recording node bytes" \
  'grep -q "skill-a $(tree_hash_of "$TMP/unit/keep/repo-skills/skill-a")" "$(unit_manifest keep)"'
ok "unit: keep announces itself and backs nothing up" \
  'grep -q "kept node-modified skill skill-a" <<<"$out" && [ ! -e "$TMP/unit/keep/backups" ]'

# Case: node edited AND repo changed -> repo copy installs, node copy is
# preserved under backups/skill-edits/, retention keeps the newest 3.
out="$(unit_run conflict '
  mkdir -p repo-skills/skill-a skills/skill-a state
  printf "repo v2\n" > repo-skills/skill-a/SKILL.md
  printf "skill-a deadbeef-v1-baseline\n" > state/repo-skills.manifest
  printf "node edits\n" > skills/skill-a/SKILL.md
  # seed five stale backups so the conflict backup triggers retention (newest 3)
  for i in 1 2 3 4 5; do mkdir -p "backups/skill-edits/skill-a/2026010$i-00000000"; done
  install_repo_skills_into skills state/repo-skills.manifest repo-skills
')"
ok "unit: conflict installs the repo copy" \
  '[ "$(cat "$TMP/unit/conflict/skills/skill-a/SKILL.md")" = "repo v2" ]'
ok "unit: conflict preserves the node copy under backups/skill-edits" \
  'find "$TMP/unit/conflict/backups/skill-edits/skill-a" -path "*/node/SKILL.md" -exec grep -q "node edits" {} +'
ok "unit: conflict is announced" 'grep -q "backed up node-modified skill skill-a" <<<"$out"'
ok "unit: backup retention keeps the newest 3" \
  '[ "$(find "$TMP/unit/conflict/backups/skill-edits/skill-a" -mindepth 1 -maxdepth 1 -type d | wc -l)" -eq 3 ]'
ok "unit: conflict re-records the repo baseline" \
  'grep -q "skill-a $(tree_hash_of "$TMP/unit/conflict/repo-skills/skill-a")" "$(unit_manifest conflict)"'

# Case: node applied the same fix the repo now ships (current == repo) ->
# plain refresh, no backup theatre.
out="$(unit_run converge '
  mkdir -p repo-skills/skill-a skills/skill-a state
  printf "repo v2\n" > repo-skills/skill-a/SKILL.md
  printf "skill-a oldbaseline\n" > state/repo-skills.manifest
  printf "repo v2\n" > skills/skill-a/SKILL.md
  install_repo_skills_into skills state/repo-skills.manifest repo-skills
')"
ok "unit: node copy identical to new repo bytes installs quietly without a backup" \
  '[ ! -e "$TMP/unit/converge/backups" ] && ! grep -q "node-modified" <<<"$out"'

# Case: fleet-installed copy keeps the documented repo > fleet precedence
# (#1344) — absorbed even though it differs from the manifest baseline.
out="$(unit_run fleet '
  mkdir -p repo-skills/skill-a skills/skill-a state
  printf "repo bytes\n" > repo-skills/skill-a/SKILL.md
  printf "skill-a %s\n" "$(tree_hash_of repo-skills/skill-a)" > state/repo-skills.manifest
  printf "fleet bytes\n" > skills/skill-a/SKILL.md
  printf "{}" > skills/skill-a/.ccc-fleet-skill.json
  install_repo_skills_into skills state/repo-skills.manifest repo-skills
')"
ok "unit: fleet copy is absorbed (repo > fleet, #1344) despite differing from baseline" \
  '[ "$(cat "$TMP/unit/fleet/skills/skill-a/SKILL.md")" = "repo bytes" ] && grep -q "absorbing fleet-installed skill skill-a" <<<"$out"'

# Case: the same name from a second source root must not read the copy this
# run just installed as a node edit — last-wins stays the contract.
out="$(unit_run two-roots '
  mkdir -p repo-skills/skill-a state
  printf "repo bytes\n" > repo-skills/skill-a/SKILL.md
  printf "skill-a oldbaseline\n" > state/repo-skills.manifest
  install_repo_skills_into skills state/repo-skills.manifest repo-skills
  mkdir -p repo-skills-2/skill-a
  printf "shared bytes\n" > repo-skills-2/skill-a/SKILL.md
  install_repo_skills_into skills state/repo-skills.manifest repo-skills repo-skills-2
')"
ok "unit: second source root wins without misreading the fresh copy as node-edited" \
  '[ "$(cat "$TMP/unit/two-roots/skills/skill-a/SKILL.md")" = "shared bytes" ] && ! grep -q "node-modified" <<<"$out"'

# Case: refresh_skill_manifest_hashes must not re-baseline a kept copy (#1330)
# — recording the node bytes would make the next run treat them as pristine.
out="$(unit_run refresh-kept '
  mkdir -p skills/skill-a state
  printf "node edits\n" > skills/skill-a/SKILL.md
  printf "skill-a repobaseline\n" > state/repo-skills.manifest
  refresh_skill_manifest_hashes skills state/repo-skills.manifest skill-a
')"
ok "unit: refresh preserves the baseline of a kept node-modified copy" \
  'grep -q "^skill-a repobaseline$" "$(unit_manifest refresh-kept)"'
out="$(unit_run refresh-plain '
  mkdir -p skills/skill-a state
  printf "installed bytes\n" > skills/skill-a/SKILL.md
  printf "skill-a old\n" > state/repo-skills.manifest
  refresh_skill_manifest_hashes skills state/repo-skills.manifest
')"
ok "unit: refresh re-records ordinary installed copies" \
  'grep -q "skill-a $(tree_hash_of "$TMP/unit/refresh-plain/skills/skill-a")" "$(unit_manifest refresh-plain)"'
# Case (#2843): the canonical-path rewrite re-records the manifest after the
# install chmod'ed it; on a umask-0002 lane that rewrite must not leave it 664.
unit_run refresh-umask002 '
  umask 0002
  mkdir -p skills/skill-a state
  printf "installed bytes\n" > skills/skill-a/SKILL.md
  printf "skill-a old\n" > state/repo-skills.manifest; chmod 644 state/repo-skills.manifest
  refresh_skill_manifest_hashes skills state/repo-skills.manifest
' >/dev/null
ok "unit(#2843): refresh keeps the manifest free of group/other write under umask 0002" \
  '[ -z "$(find "$(unit_manifest refresh-umask002)" -perm /022 -print)" ] && grep -q "^skill-a " "$(unit_manifest refresh-umask002)"'

# --- #1692: bounded extension installer ownership and path guards ------------
# These fixtures exercise extracted real setup functions without any service.
out="$(unit_run extensions '
  mkdir -p extensions repo-ext
  printf "repo v1" > repo-ext/skill-usage.ts
  printf "test only" > repo-ext/skill-usage.test.ts
  install_repo_extensions_into extensions state/repo-extensions.manifest repo-ext || exit 1
  cp state/repo-extensions.manifest initial.manifest
  printf "repo v2" > repo-ext/skill-usage.ts
  install_repo_extensions_into extensions state/repo-extensions.manifest repo-ext || exit 1
  cmp repo-ext/skill-usage.ts extensions/skill-usage.ts || exit 1
  printf "node edits" > extensions/skill-usage.ts
  cp state/repo-extensions.manifest baseline.manifest
  install_repo_extensions_into extensions state/repo-extensions.manifest repo-ext || exit 1
')"; rc=$?
ok "unit(extensions): fresh install and tracked exact-digest update succeed" '[ "$rc" = 0 ]'
ok "unit(extensions): archives replaced bytes outside loader directory" \
  '[ "$(cat "$TMP/unit/extensions/state/"retired-extensions.*/skill-usage.ts)" = "repo v1" ]'
ok "unit(extensions): preserves local edits and prior ownership digest" \
  '[ "$(cat "$TMP/unit/extensions/extensions/skill-usage.ts")" = "node edits" ] && cmp -s "$TMP/unit/extensions/baseline.manifest" "$TMP/unit/extensions/state/repo-extensions.manifest"'
ok "unit(extensions): excludes tests and keeps manifest/archives owner-only" \
  '[ ! -e "$TMP/unit/extensions/extensions/skill-usage.test.ts" ] && [ "$(stat -c %a "$TMP/unit/extensions/state/repo-extensions.manifest")" = 600 ] && [ "$(stat -c %a "$TMP/unit/extensions/state/"retired-extensions.*/skill-usage.ts)" = 600 ]'

out="$(unit_run extensions-retire '
  mkdir -p extensions repo-ext
  printf "retire" > extensions/old.ts
  printf "local edit" > extensions/edited.ts
  printf "old.ts %s\nedited.ts %s\n" "$(repo_file_hash extensions/old.ts)" "$(printf baseline | sha256sum | cut -d " " -f1)" > state/repo-extensions.manifest
  install_repo_extensions_into extensions state/repo-extensions.manifest repo-ext
')"; rc=$?
ok "unit(extensions): archives only unmodified retired files" \
  '[ "$rc" = 0 ] && [ ! -e "$TMP/unit/extensions-retire/extensions/old.ts" ] && [ "$(cat "$TMP/unit/extensions-retire/state/"retired-extensions.*/old.ts)" = retire ] && [ "$(cat "$TMP/unit/extensions-retire/extensions/edited.ts")" = "local edit" ]'

out="$(unit_run extensions-traversal '
  mkdir -p extensions repo-ext
  printf "outside" > outside.ts
  printf "repo" > repo-ext/new.ts
  printf "../outside.ts %s\n" "$(repo_file_hash outside.ts)" > state/repo-extensions.manifest
  install_repo_extensions_into extensions state/repo-extensions.manifest repo-ext
')"; rc=$?
ok "unit(extensions): rejects traversal before writes or archive" \
  '[ "$rc" != 0 ] && [ "$(cat "$TMP/unit/extensions-traversal/outside.ts")" = outside ] && [ ! -e "$TMP/unit/extensions-traversal/extensions/new.ts" ]'

for ext_case in manifest target parent source; do
  out="$(unit_run "extensions-link-$ext_case" '
    mkdir -p extensions repo-ext elsewhere
    printf "repo" > repo-ext/new.ts
    printf "sentinel" > elsewhere/sentinel
    case '"$ext_case"' in
      manifest) ln -s ../elsewhere/sentinel state/repo-extensions.manifest ;;
      target) ln -s ../elsewhere/sentinel extensions/new.ts ;;
      parent) rmdir extensions; ln -s elsewhere extensions ;;
      source) rm repo-ext/new.ts; ln -s ../elsewhere/sentinel repo-ext/new.ts ;;
    esac
    install_repo_extensions_into extensions state/repo-extensions.manifest repo-ext
  ')"; rc=$?
  ok "unit(extensions): rejects $ext_case symlink" '[ "$rc" != 0 ] && [ "$(cat "$TMP/unit/extensions-link-'"$ext_case"'/elsewhere/sentinel")" = sentinel ]'
done

out="$(unit_run extensions-dry '
  run() { [ "$DRY" = 1 ] || "$@"; }
  mkdir -p extensions repo-ext
  printf "repo" > repo-ext/new.ts
  DRY=1 install_repo_extensions_into extensions state/repo-extensions.manifest repo-ext
')"; rc=$?
ok "unit(extensions): dry-run creates no installed file or manifest" \
  '[ "$rc" = 0 ] && [ ! -e "$TMP/unit/extensions-dry/extensions/new.ts" ] && [ ! -e "$TMP/unit/extensions-dry/state/repo-extensions.manifest" ]'

out="$(unit_run extensions-locked '
  mkdir -p extensions repo-ext
  printf "repo" > repo-ext/new.ts
  exec 8<state
  flock -n 8 || exit 2
  install_repo_extensions_into extensions state/repo-extensions.manifest repo-ext
')"; rc=$?
ok "unit(extensions): concurrent install fails before manifest mutation" \
  '[ "$rc" != 0 ] && [ ! -e "$TMP/unit/extensions-locked/extensions/new.ts" ] && [ ! -e "$TMP/unit/extensions-locked/state/repo-extensions.manifest" ]'

# --- #1480: flat command/output-style sets share the manifest discipline ----
# install_repo_files_into: atomic per-file install, prune only what a previous
# manifest recorded (and only when unmodified), never touch node-local files.
file_hash_of() { sha256sum "$1" | awk '{print $1}'; }
out="$(unit_run files '
  mkdir -p repo-cmds cmds state
  printf "repo cmd a\n" > repo-cmds/a.md
  printf "repo cmd b\n" > repo-cmds/b.md
  printf "node-local\n" > cmds/local.md
  printf "ghost\n" > cmds/ghost.md
  printf "edited\n" > cmds/edited.md
  printf "ghost.md %s\nedited.md deadbeef\n" "$(sha256sum cmds/ghost.md | awk "{print \$1}")" > state/repo-commands.manifest
  install_repo_files_into cmds state/repo-commands.manifest repo-cmds
')"
ok "unit(files): installs the repo set" \
  '[ "$(cat "$TMP/unit/files/cmds/a.md")" = "repo cmd a" ] && [ "$(cat "$TMP/unit/files/cmds/b.md")" = "repo cmd b" ]'
ok "unit(files): prunes a repo-removed entry the manifest recorded as unmodified" \
  '[ ! -e "$TMP/unit/files/cmds/ghost.md" ] && grep -q "pruned repo-removed cmds entry ghost.md" <<<"$out"'
ok "unit(files): keeps a repo-removed entry the node edited" \
  '[ -f "$TMP/unit/files/cmds/edited.md" ] && grep -q "kept cmds/edited.md" <<<"$out"'
ok "unit(files): never touches a node-local file the manifest never recorded" \
  '[ "$(cat "$TMP/unit/files/cmds/local.md")" = "node-local" ]'
ok "unit(files): records exactly the installed set with content hashes" \
  '[ "$(cat "$TMP/unit/files/state/repo-commands.manifest")" = "$(printf "a.md %s\nb.md %s" "$(file_hash_of "$TMP/unit/files/repo-cmds/a.md")" "$(file_hash_of "$TMP/unit/files/repo-cmds/b.md")")" ]'
ok "unit(files): leaves no staging temp behind" \
  '[ -z "$(find "$TMP/unit/files/cmds" -name ".*.??????" 2>/dev/null)" ]'
out="$(unit_run files-dry '
  mkdir -p repo-cmds cmds state
  printf "repo cmd a\n" > repo-cmds/a.md
  printf "ghost\n" > cmds/ghost.md
  printf "ghost.md %s\n" "$(sha256sum cmds/ghost.md | awk "{print \$1}")" > state/repo-commands.manifest
  # the sandbox run() executes unconditionally; mirror setup.sh DRY rendering
  run() { printf "[dry-run] %s\n" "$*"; }
  DRY=1 install_repo_files_into cmds state/repo-commands.manifest repo-cmds
')"
ok "unit(files): DRY run renders the install and the prune without writing" \
  '[ ! -e "$TMP/unit/files-dry/cmds/a.md" ] && [ -f "$TMP/unit/files-dry/cmds/ghost.md" ] && grep -q "^ghost.md " "$TMP/unit/files-dry/state/repo-commands.manifest"'
# refresh_skill_manifest_hashes re-records flat entries too (the canonical-path
# rewrite edits installed commands after they were hashed).
unit_run refresh-files '
  mkdir -p cmds state
  printf "rewritten bytes\n" > cmds/a.md
  printf "a.md old\n" > state/repo-commands.manifest
  refresh_skill_manifest_hashes cmds state/repo-commands.manifest
' >/dev/null
ok "unit(files): manifest refresh re-records a flat file entry" \
  'grep -q "^a.md $(file_hash_of "$TMP/unit/refresh-files/cmds/a.md")$" "$TMP/unit/refresh-files/state/repo-commands.manifest"'

# Case: DRY run reports the verdicts without touching anything.
out="$(unit_run dry '
  mkdir -p repo-skills/skill-a repo-skills/skill-b skills/skill-a skills/skill-b state
  printf "repo bytes\n" > repo-skills/skill-a/SKILL.md
  printf "repo bytes\n" > repo-skills/skill-b/SKILL.md
  printf "skill-a %s\nskill-b %s\n" "$(tree_hash_of repo-skills/skill-a)" "$(tree_hash_of repo-skills/skill-b)" > state/repo-skills.manifest
  printf "node edits\n" > skills/skill-a/SKILL.md
  DRY=1 install_repo_skills_into skills state/repo-skills.manifest repo-skills
')"
ok "unit: DRY run announces would-keep for the node-edited copy" \
  'grep -q "would KEEP node-modified skill skill-a" <<<"$out"'
ok "unit: DRY run leaves the node copy and manifest untouched" \
  '[ "$(cat "$TMP/unit/dry/skills/skill-a/SKILL.md")" = "node edits" ] && grep -q "^skill-b" "$(unit_manifest dry)"'

# Integration half (the issue's ask): a real setup rerun preserves a node edit
# to an installed repo-managed skill. bridge-yield-continue is a repo skill
# with no canonical-path rewrite targets, so its manifest baseline equals the
# repo bytes on any node and the keep verdict is exact.
disco_home="$TMP/disco-home"
disco_claude="$disco_home/.claude"
HOME="$disco_home" CCC_CLAUDE_DIR="$disco_claude" CCC_HERMES_DIR="$disco_home/.hermes" \
  bash "$SETUP" --no-backup >/dev/null 2>&1
disco_skill="$disco_claude/skills/bridge-yield-continue/SKILL.md"
printf '\nnode-local addendum (#1330 fixture)\n' >> "$disco_skill"
# shellcheck disable=SC2034  # baseline is read via eval inside ok()
baseline="$(awk '$1 == "bridge-yield-continue" { print $2 }' "$disco_claude/state/repo-skills.manifest")"
out="$(HOME="$disco_home" CCC_CLAUDE_DIR="$disco_claude" CCC_HERMES_DIR="$disco_home/.hermes" \
  bash "$SETUP" --dry-run 2>&1)"
ok "setup DRY run flags the node-edited repo skill as would-keep" \
  'grep -q "would KEEP node-modified skill bridge-yield-continue" <<<"$out"'
out="$(HOME="$disco_home" CCC_CLAUDE_DIR="$disco_claude" CCC_HERMES_DIR="$disco_home/.hermes" \
  bash "$SETUP" --no-backup 2>&1)"
ok "setup rerun preserves the node edit to an installed repo skill" \
  'grep -q "node-local addendum (#1330 fixture)" "$disco_skill"'
ok "setup rerun announces the kept skill" \
  'grep -q "kept node-modified skill bridge-yield-continue" <<<"$out"'
ok "setup rerun keeps the manifest baseline for the kept skill" \
  '[ -n "$baseline" ] && [ "$(awk '\''$1 == "bridge-yield-continue" { print $2 }'\'' "$disco_claude/state/repo-skills.manifest")" = "$baseline" ]'
ok "setup rerun still refreshes an unmodified repo skill" \
  'cmp -s "$disco_claude/skills/fleet-disk-constraint-triage/SKILL.md" "$ROOT/skills/fleet-disk-constraint-triage/SKILL.md"'
# Slash commands invoke repo scripts verbatim; installed copies must point at
# THIS checkout, not the canonical /opt/ccc-node (broken on e.g. /root/ccc-node
# nodes). Repo templates stay canonical — only installed copies are rewritten.
ok "setup rewrites the canonical repo path into installed slash commands" \
  'grep -Fq "$ROOT/scripts/ccc-doctor.sh" "$rewrite_claude/commands/doctor.md" && grep -Fq "git -C $ROOT status" "$rewrite_claude/commands/node-status.md"'
if [ "$ROOT" != "/opt/ccc-node" ]; then
  ok "setup leaves no stale /opt/ccc-node reference in installed commands" \
    '! grep -rq "/opt/ccc-node" "$rewrite_claude/commands"'
  # Skills are rewritten too, and this fixture has a Piri agent dir — which is
  # what makes the case load bearing (#1072). install_repo_skills_into runs a
  # second time for Piri, so the rewrite must read a snapshot of the CLAUDE
  # install, not whatever the function last left behind. Without the snapshot
  # the skill rewrite silently targets the Piri set and every canonical path in
  # an installed Claude skill survives, unrewritten, on a non-canonical node.
  ok "setup rewrites the canonical repo path inside installed skills" \
    'grep -Fq "$ROOT" "$rewrite_claude/skills/self-update/check.sh" && ! grep -Fq "/opt/ccc-node" "$rewrite_claude/skills/self-update/check.sh"'
  ok "setup leaves no stale /opt/ccc-node reference in installed skills" \
    '! grep -rq "/opt/ccc-node" "$rewrite_claude/skills"'
fi
# ccc_doctor diagnoses skills from SKILL_SOURCE_ROOTS and applies the SAME
# canonical rewrite before comparing. A root that setup installs from but the
# rewrite never covers therefore reads as permanent phantom drift on every
# non-canonical node — and --fix refuses skill paths, so doctor cannot clear its
# own report. Pin the two lists together the way canonical-paths.test.sh already
# pins the canonical constants across files (#1072).
skill_roots_agree() {
  local declared doctor
  declared="$(grep -oE '"\$SRC/skills"' "$SETUP" | tr -d '"' | sed "s|\$SRC/||" | sort -u | tr '\n' ' ')"
  doctor="$(python3 - "$ROOT/scripts/ccc_doctor.py" <<'PY'
import ast, sys
tree = ast.parse(open(sys.argv[1], encoding="utf-8").read())
for node in tree.body:
    if isinstance(node, ast.Assign) and any(
        getattr(t, "id", "") == "SKILL_SOURCE_ROOTS" for t in node.targets
    ):
        print(" ".join(sorted(ast.literal_eval(node.value))) + " ")
        break
PY
)"
  [ -n "$declared" ] && [ "$declared" = "$doctor" ]
}
ok "setup installs skills from exactly the roots ccc_doctor diagnoses" \
  'skill_roots_agree'
# Non-cascading regression (PR #563 review): a checkout under a path containing
# /root/.claude must keep its freshly inserted $SRC intact — the harness-dir
# pair must not rescan and corrupt the repo-path pair's output.
cascade_src="$TMP/root/.claude/src"
mkdir -p "$cascade_src"
tar -C "$ROOT" --exclude=.git --exclude=bridge/venv --exclude=bridge/logs \
  --exclude=.harness-tmp -cf - . 2>/dev/null | tar -xf - -C "$cascade_src"
cascade_claude="$TMP/cascade-claude"
out="$(HOME="$TMP/cascade-home" CCC_CLAUDE_DIR="$cascade_claude" \
  CCC_HERMES_DIR="$TMP/cascade-hermes" bash "$cascade_src/setup.sh" --no-backup 2>&1)"; rc=$?
ok "setup from a /root/.claude-containing checkout installs commands pointing at that checkout" \
  '[ "$rc" = 0 ] && grep -Fq "$cascade_src/scripts/ccc-doctor.sh" "$cascade_claude/commands/doctor.md"'
ok "cascade regression: installed commands never point into the harness dir" \
  '! grep -Fq "$cascade_claude/scripts" "$cascade_claude/commands/doctor.md"'
# Unsafe checkout paths are rejected up-front (PR #563 review): $SRC is embedded
# verbatim into slash-command shell text, so whitespace/metacharacter paths must
# refuse to install rather than produce broken unquoted commands.
space_src="$TMP/space dir/src"
mkdir -p "$space_src/scripts/lib"
cp "$ROOT/setup.sh" "$space_src/setup.sh"
cp "$ROOT/scripts/lib/harness-paths.sh" "$ROOT/scripts/lib/harness_paths.py" "$space_src/scripts/lib/"
out="$(HOME="$TMP/space-home" CCC_CLAUDE_DIR="$TMP/space-claude" \
  CCC_HERMES_DIR="$TMP/space-hermes" bash "$space_src/setup.sh" --dry-run 2>&1)"; rc=$?
ok "setup refuses a checkout path unsafe for slash-command embedding" \
  '[ "$rc" = 2 ] && grep -q "unsafe for installed slash commands" <<<"$out" && [ ! -e "$TMP/space-claude" ]'
ok "setup deploys the shared path library beside installed self-update" \
  '[ -x "$rewrite_claude/hooks/lib/harness-paths.sh" ] && [ -x "$rewrite_claude/hooks/lib/harness_paths.py" ] && cmp -s "$ROOT/scripts/lib/harness-paths.sh" "$rewrite_claude/hooks/lib/harness-paths.sh" && cmp -s "$ROOT/scripts/lib/harness_paths.py" "$rewrite_claude/hooks/lib/harness_paths.py" && grep -Fq "lib/harness-paths.sh" "$rewrite_claude/hooks/ccc-self-update.sh"'
ok "setup deploys the durable activation helper beside installed self-update" \
  '[ -x "$rewrite_claude/hooks/lib/self-update-activation.py" ] && cmp -s "$ROOT/scripts/lib/self-update-activation.py" "$rewrite_claude/hooks/lib/self-update-activation.py"'
# checkpoint.sh/distill.sh source lib/mtime-prune.sh behind an if-readable
# guard; without deploying it, standalone-node pruning is a silent no-op.
ok "setup deploys the mtime-prune library the pruning hooks source" \
  '[ -x "$rewrite_claude/hooks/lib/mtime-prune.sh" ] && cmp -s "$ROOT/claude/hooks/lib/mtime-prune.sh" "$rewrite_claude/hooks/lib/mtime-prune.sh"'
ok "setup installs the Codex launcher and materializer as executable managed hooks" \
  '[ -x "$rewrite_claude/hooks/ccc-codex" ] && [ -x "$rewrite_claude/hooks/ccc_codex_memory.py" ] && cmp -s "$ROOT/scripts/ccc-codex" "$rewrite_claude/hooks/ccc-codex" && cmp -s "$ROOT/scripts/ccc_codex_memory.py" "$rewrite_claude/hooks/ccc_codex_memory.py"'
ok "setup installs the Piri launcher as an executable managed hook" \
  '[ -x "$rewrite_claude/hooks/ccc-piri" ] && cmp -s "$ROOT/scripts/ccc-piri" "$rewrite_claude/hooks/ccc-piri"'
ok "setup installs the managed nunchi Codex loader" \
  '[ -x "$rewrite_claude/hooks/nunchi/codex-loader.py" ] && cmp -s "$ROOT/claude/hooks/nunchi/codex-loader.py" "$rewrite_claude/hooks/nunchi/codex-loader.py"'
ok "setup installs the nunchi judge verdict schema as a managed hook-tree asset" \
  '[ -x "$rewrite_claude/hooks/nunchi/judge-verdict.schema.json" ] && cmp -s "$ROOT/claude/hooks/nunchi/judge-verdict.schema.json" "$rewrite_claude/hooks/nunchi/judge-verdict.schema.json"'
ok "setup installs the body-free memory readiness probe beside memory-check" \
  '[ -f "$rewrite_claude/hooks/ccc_memory_probe.py" ] && [ ! -x "$rewrite_claude/hooks/ccc_memory_probe.py" ] && cmp -s "$ROOT/scripts/ccc_memory_probe.py" "$rewrite_claude/hooks/ccc_memory_probe.py"'
ok "setup installs the canonical secure-fs helper beside the Codex materializer" \
  '[ -f "$rewrite_claude/hooks/ccc_secure_fs.py" ] && [ ! -x "$rewrite_claude/hooks/ccc_secure_fs.py" ] && cmp -s "$ROOT/bridge/utils/secure_fs.py" "$rewrite_claude/hooks/ccc_secure_fs.py"'
ok "setup installs report-style support beside the Codex materializer" \
  '[ -f "$rewrite_claude/hooks/ccc_report_style.py" ] && cmp -s "$ROOT/bridge/utils/report_style.py" "$rewrite_claude/hooks/ccc_report_style.py"'
ok "setup installs the canonical YAML-safe skill frontmatter helper beside its hook callers (#2032)" \
  '[ -f "$rewrite_claude/hooks/ccc_skill_frontmatter.py" ] && [ ! -x "$rewrite_claude/hooks/ccc_skill_frontmatter.py" ] && cmp -s "$ROOT/bridge/utils/skill_frontmatter.py" "$rewrite_claude/hooks/ccc_skill_frontmatter.py"'
ok "setup installs the canonical journal core for the pending-v1 adapter" \
  '[ -f "$rewrite_claude/hooks/ccc_journal_core.py" ] && [ ! -x "$rewrite_claude/hooks/ccc_journal_core.py" ] && cmp -s "$ROOT/bridge/memory/journal_core.py" "$rewrite_claude/hooks/ccc_journal_core.py" && PYTHONDONTWRITEBYTECODE=1 PYTHONPATH= python3 -S "$rewrite_claude/hooks/distill/pending_journal.py" --help >/dev/null 2>&1'
ok "setup installs one canonical local-memory transaction module for both providers" \
  '[ -f "$rewrite_claude/hooks/ccc_local_memory_transaction.py" ] && [ ! -x "$rewrite_claude/hooks/ccc_local_memory_transaction.py" ] && cmp -s "$ROOT/bridge/memory/local_memory_transaction.py" "$rewrite_claude/hooks/ccc_local_memory_transaction.py"'
ok "installed Codex materializer imports its colocated secure-fs helper" \
  'PYTHONDONTWRITEBYTECODE=1 PYTHONPATH= "$rewrite_claude/hooks/ccc_codex_memory.py" --help >/dev/null 2>&1'
ok "installed local-memory transaction imports its colocated secure-fs helper" \
  'PYTHONDONTWRITEBYTECODE=1 PYTHONPATH= python3 "$rewrite_claude/hooks/ccc_local_memory_transaction.py" --help >/dev/null 2>&1'
ok "source-checkout local-memory transaction imports canonical secure-fs directly" \
  'PYTHONDONTWRITEBYTECODE=1 PYTHONPATH= python3 -S "$ROOT/bridge/memory/local_memory_transaction.py" --help >/dev/null 2>&1'
# shellcheck disable=SC2034  # codex_dry_out is read via eval inside ok()
codex_dry_out="$(HOME="$nonroot_home" CCC_CLAUDE_DIR="$nonroot_claude" CCC_HERMES_DIR="$nonroot_hermes" CCC_WIKI_AGENT_BIN="$nonroot_wiki" CCC_BRIDGE_DEFAULT_PATH="$nonroot_bridge" bash "$SETUP" --dry-run 2>&1)"
# shellcheck disable=SC2034  # codex_dry_rc is read via eval inside ok()
codex_dry_rc=$?
ok "setup non-root dry-run includes all Codex managed launch artifacts" \
  '[ "$codex_dry_rc" = 0 ] && grep -Fq "$nonroot_claude/hooks/ccc-codex" <<<"$codex_dry_out" && grep -Fq "$nonroot_claude/hooks/ccc-piri" <<<"$codex_dry_out" && grep -Fq "$nonroot_claude/hooks/ccc_codex_memory.py" <<<"$codex_dry_out" && grep -Fq "$nonroot_claude/hooks/ccc_secure_fs.py" <<<"$codex_dry_out" && grep -Fq "$nonroot_claude/hooks/ccc_local_memory_transaction.py" <<<"$codex_dry_out"'

# --- #569: hook-tree walk — deploys recursively, excludes tests/bytecode/wiring,
# and dry-run only RENDERS the walk (no copies). rewrite_claude is a real install.
ok "hook-tree walk deploys nested lib/ and distill/ files preserving structure" \
  '[ -x "$rewrite_claude/hooks/lib/hook-common.sh" ] && [ -x "$rewrite_claude/hooks/distill/resume-write.sh" ] && [ -x "$rewrite_claude/hooks/skill-review/autoinstall.sh" ] && [ -x "$rewrite_claude/hooks/skill-review/ownership.py" ] && cmp -s "$ROOT/claude/hooks/distill/resume-write.sh" "$rewrite_claude/hooks/distill/resume-write.sh" && cmp -s "$ROOT/claude/hooks/skill-review/ownership.py" "$rewrite_claude/hooks/skill-review/ownership.py"'
ok "hook-tree walk installs top-level hooks executable including .py collectors" \
  '[ -x "$rewrite_claude/hooks/checkpoint.sh" ] && [ -x "$rewrite_claude/hooks/scan-injection.sh" ] && [ -x "$rewrite_claude/hooks/statusline-usage.py" ]'
ok "hook-tree walk installs lifecycle feed and opaque-ref helper" \
  '[ -x "$rewrite_claude/hooks/lifecycle-feed.sh" ] && [ -x "$rewrite_claude/hooks/lib/lifecycle-common.sh" ]'
ok "installed lifecycle feed points at this checkout bridge venv" \
  'grep -Fq "$ROOT/bridge/venv/bin/python" "$rewrite_claude/hooks/lifecycle-feed.sh"'
ok "hook-tree walk excludes tests, fixtures, bytecode, and settings-compose wiring" \
  '[ ! -e "$rewrite_claude/hooks/redact.test.sh" ] && [ ! -e "$rewrite_claude/hooks/distill/extract.test.sh" ] && [ ! -e "$rewrite_claude/hooks/lib/test-stub.sh" ] && [ ! -e "$rewrite_claude/hooks/__pycache__" ] && [ ! -e "$rewrite_claude/hooks/hooks.json" ] && [ ! -e "$rewrite_claude/hooks/enforcement-overlay.json" ]'
ok "hook-tree walk excludes python tests but ships the nunchi modules they exercise (#3137)" \
  '[ ! -e "$rewrite_claude/hooks/nunchi/pipeline-repair.test.py" ] && [ ! -e "$rewrite_claude/hooks/nunchi/codex-feed.test.py" ] && [ -x "$rewrite_claude/hooks/nunchi/feed-receipt.py" ] && [ -x "$rewrite_claude/hooks/nunchi/session-tail.py" ]'
ok "hook-tree walk dry-run renders nested hook copies without writing anything" \
  '[ "$codex_dry_rc" = 0 ] && grep -Fq "$nonroot_claude/hooks/distill/resume-write.sh" <<<"$codex_dry_out" && grep -Fq "$nonroot_claude/hooks/lib/mtime-prune.sh" <<<"$codex_dry_out" && grep -Fq "$nonroot_claude/hooks/lifecycle-feed.sh" <<<"$codex_dry_out" && [ ! -e "$nonroot_claude" ]'

# --- #454: settings.local.json is node-local — seeded if absent, never clobbered ---
seed_home="$TMP/seed-home"; seed_claude="$TMP/seed-claude"; seed_hermes="$TMP/seed-hermes"
HOME="$seed_home" CCC_CLAUDE_DIR="$seed_claude" CCC_HERMES_DIR="$seed_hermes" \
  bash "$SETUP" --no-backup >/dev/null 2>&1
ok "setup seeds settings.local.json when absent" '[ -f "$seed_claude/settings.local.json" ]'
# Claude Code refuses bypassPermissions under root, so the installed default is
# root-aware: kept when Claude runs non-root, dropped (guard remains) when root.
if [ "$(id -u)" -eq 0 ]; then
  ok "setup drops bypassPermissions default when the setup user is root" \
    'jq -e ".permissions.defaultMode != \"bypassPermissions\"" "$seed_claude/settings.json" >/dev/null'
else
  ok "setup installs Claude bypassPermissions as the native default mode (non-root)" \
    'jq -e ".permissions.defaultMode == \"bypassPermissions\"" "$seed_claude/settings.json" >/dev/null'
fi
ok "seeded settings.local.json carries no broad fleet-wide grants" \
  'jq -e ".permissions.allow == []" "$seed_claude/settings.local.json" >/dev/null'
ok "setup disables the OpenAI-curated GitHub plugin for gh CLI-first operation" \
  'grep -Fq '\''[plugins."github@openai-curated-remote"]'\'' "$seed_home/.codex/config.toml" && grep -Fq '\''enabled = false'\'' "$seed_home/.codex/config.toml"'

policy_home="$TMP/policy-home"
policy_claude="$TMP/policy-claude"
policy_hermes="$TMP/policy-hermes"
policy_codex="$TMP/policy-codex"
mkdir -p "$policy_codex"
chmod 700 "$policy_codex"
printf '%s\n' \
  '# preserve-this-comment' \
  'sentinel = "KEEP"' \
  '' \
  '[plugins."github@openai-curated-remote"]' \
  'enabled = true # connector-first old state' > "$policy_codex/config.toml"
chmod 600 "$policy_codex/config.toml"  # contract-compliant config under any umask (#772)
HOME="$policy_home" CODEX_HOME="$policy_codex" CCC_CLAUDE_DIR="$policy_claude" \
  CCC_HERMES_DIR="$policy_hermes" bash "$SETUP" --no-backup >/dev/null 2>&1
# shellcheck disable=SC2034  # policy_rc is read via eval inside ok()
policy_rc=$?
ok "setup honors CODEX_HOME while preserving unrelated Codex config" \
  '[ "$policy_rc" = 0 ] && grep -Fq '\''sentinel = "KEEP"'\'' "$policy_codex/config.toml" && grep -Fq '\''# preserve-this-comment'\'' "$policy_codex/config.toml" && grep -Fq '\''enabled = false # connector-first old state'\'' "$policy_codex/config.toml"'
ok "setup honors CODEX_HOME for managed skills" \
  '[ -f "$policy_codex/skills/ccc-doctor/SKILL.md" ] && [ "$(stat -c %a "$policy_codex/skills/ccc-doctor/SKILL.md")" = 600 ]'

# --- rollback covers Codex GitHub policy state (#1131) ----------------------
# Fail AFTER the transport policy step has applied (the managed-skills step is
# the next python3 invocation) and assert the install transaction puts
# $CODEX_DIR back exactly: a pre-existing config.toml returns byte-for-byte,
# and a $CODEX_DIR the failed run created disappears again.
mkdir -p "$TMP/fail-skills-bin"
cat > "$TMP/fail-skills-bin/python3" <<EOF
#!/usr/bin/env bash
for a in "\$@"; do
  case "\$a" in *ccc_codex_skills.py) exit 93 ;; esac
done
exec "$(command -v python3)" "\$@"
EOF
chmod +x "$TMP/fail-skills-bin/python3"

codex_txn_codex="$TMP/codex-txn-codex"
mkdir -p "$codex_txn_codex"
chmod 700 "$codex_txn_codex"
printf '%s\n' 'sentinel = "RESTORE-ME"' '' '[plugins."github@openai-curated-remote"]' 'enabled = true' > "$codex_txn_codex/config.toml"
chmod 600 "$codex_txn_codex/config.toml"
# shellcheck disable=SC2034  # codex_txn_cfg_before is read via eval inside ok()
codex_txn_cfg_before="$(sha256sum "$codex_txn_codex/config.toml")"
out="$(HOME="$TMP/codex-txn-home" PATH="$TMP/fail-skills-bin:$PATH" \
  CCC_CLAUDE_DIR="$TMP/codex-txn-claude" CCC_HERMES_DIR="$TMP/codex-txn-hermes" CODEX_HOME="$codex_txn_codex" \
  bash "$SETUP" --no-backup 2>&1)"; rc=$?
ok "setup failure after the Codex policy step exits non-zero" '[ "$rc" != 0 ]'
ok "rollback restores a pre-existing Codex config.toml byte-for-byte (#1131)" \
  '[ "$(sha256sum "$codex_txn_codex/config.toml")" = "$codex_txn_cfg_before" ]'
ok "rollback report names the Codex policy config in the restored scope (#1131)" \
  'grep -Fq "restored previous installed artifacts (Claude harness, Codex GitHub policy config)" <<<"$out"'

codex_new_codex="$TMP/codex-new-codex"
out="$(HOME="$TMP/codex-new-home" PATH="$TMP/fail-skills-bin:$PATH" \
  CCC_CLAUDE_DIR="$TMP/codex-new-claude" CCC_HERMES_DIR="$TMP/codex-new-hermes" CODEX_HOME="$codex_new_codex" \
  bash "$SETUP" --no-backup 2>&1)"; rc=$?
ok "setup failure after the policy step on a codex-less node exits non-zero" '[ "$rc" != 0 ]'
ok "rollback removes a Codex dir the failed run created (#1131)" '[ ! -e "$codex_new_codex" ]'

# --- rollback covers the install manifests (#2742) ---------------------------
# The manifests under state/ record what the repo installed into skills/,
# commands/ and output-styles/. They are not a managed path, so a rollback used
# to restore the trees but leave the manifests of the release it had just
# undone. The next run then saw current(v1) != recorded(v2) with repo(v2) ==
# recorded(v2), read that as "node-modified, repo unchanged" and kept the old
# skill forever; a skill the undone release had removed was restored and never
# pruned again. Three real runs from a repo copy: install release 1, fail
# release 2 after the skills step, then run release 2 again.
mf_repo="$TMP/mf-repo"; mf_home="$TMP/mf-home"; mf_claude="$mf_home/.claude"
mkdir -p "$mf_repo"
tar -C "$ROOT" -cf - --exclude=.git --exclude=bridge/venv --exclude=bridge/tests . \
  | (cd "$mf_repo" && tar -xf -)
mkdir -p "$mf_repo/skills/mf-alpha" "$mf_repo/skills/mf-gone"
printf -- '---\nname: mf-alpha\ndescription: Use when testing manifest rollback.\n---\nalpha v1\n' \
  > "$mf_repo/skills/mf-alpha/SKILL.md"
printf -- '---\nname: mf-gone\ndescription: Use when testing manifest rollback pruning.\n---\ngone v1\n' \
  > "$mf_repo/skills/mf-gone/SKILL.md"
# The Codex compatibility catalog fails closed on an unclassified asset, so the
# fixture skills are classified in the copy (and the removed one unclassified
# again with it in release 2).
mf_classify() { # <skill-name>... — rewrite the copy's catalog with exactly these fixture rules
  local rules='[]' name
  for name in "$@"; do
    rules="$(jq -c --arg p "skills/$name/**" '. + [{pattern:$p, compatibility:"claude-only", audience:"claude", reason:"setup.test.sh fixture"}]' <<<"$rules")"
  done
  jq --argjson add "$rules" \
    '.classifications |= (map(select(.reason != "setup.test.sh fixture")) + $add)' \
    "$mf_repo/codex/compatibility.json" > "$mf_repo/codex/compatibility.json.new" \
    && mv "$mf_repo/codex/compatibility.json.new" "$mf_repo/codex/compatibility.json"
}
mf_classify mf-alpha mf-gone
git -C "$mf_repo" init -q -b main && git -C "$mf_repo" add -A && git -C "$mf_repo" commit -qm release-1
mf_setup() { # [PATH] — one real setup run of the repo copy
  (cd "$mf_repo" && HOME="$mf_home" CCC_CLAUDE_DIR="$mf_claude" CCC_HERMES_DIR="$mf_home/.hermes" \
    CODEX_HOME="$mf_home/.codex" PATH="${1:-$REAL_PATH}" bash "$mf_repo/setup.sh" --no-backup 2>&1)
}
out="$(mf_setup)"; rc=$?
ok "release 1 installs and records both fixture skills (#2742)" \
  '[ "$rc" = 0 ] && grep -q "alpha v1" "$mf_claude/skills/mf-alpha/SKILL.md" && grep -q "^mf-alpha " "$mf_claude/state/repo-skills.manifest" && grep -q "^mf-gone " "$mf_claude/state/repo-skills.manifest"'
# shellcheck disable=SC2034  # mf_manifest_before is read via eval inside ok()
mf_manifest_before="$(sha256sum < "$mf_claude/state/repo-skills.manifest")"
# shellcheck disable=SC2034  # mf_commands_before is read via eval inside ok()
mf_commands_before="$(sha256sum < "$mf_claude/state/repo-commands.manifest")"

# Release 2 changes one skill and removes the other; the run dies at the Codex
# managed-skills step, i.e. after the skills trees and manifests were rewritten.
printf -- '---\nname: mf-alpha\ndescription: Use when testing manifest rollback.\n---\nalpha v2\n' \
  > "$mf_repo/skills/mf-alpha/SKILL.md"
rm -rf "$mf_repo/skills/mf-gone"
mf_classify mf-alpha
git -C "$mf_repo" add -A && git -C "$mf_repo" commit -qm release-2
out="$(mf_setup "$TMP/fail-skills-bin:$REAL_PATH")"; rc=$?
ok "release 2 fails after the skills step and rolls back (#2742)" \
  '[ "$rc" != 0 ] && grep -Fq "restored previous installed artifacts" <<<"$out"'
ok "rollback restores the skill trees of release 1 (#2742)" \
  'grep -q "alpha v1" "$mf_claude/skills/mf-alpha/SKILL.md" && [ -f "$mf_claude/skills/mf-gone/SKILL.md" ]'
ok "rollback restores the install manifests byte-for-byte (#2742)" \
  '[ "$(sha256sum < "$mf_claude/state/repo-skills.manifest")" = "$mf_manifest_before" ] && [ "$(sha256sum < "$mf_claude/state/repo-commands.manifest")" = "$mf_commands_before" ]'
ok "rollback leaves no manifest temp files behind (#2742)" \
  '[ -z "$(find "$mf_claude/state" -maxdepth 1 \( -name "*.manifest.tmp" -o -name ".*.restore.*" \) -print -quit)" ]'

out="$(mf_setup)"; rc=$?
ok "the run after a rollback installs the new skill, not 'kept node-modified' (#2742)" \
  '[ "$rc" = 0 ] && grep -q "alpha v2" "$mf_claude/skills/mf-alpha/SKILL.md" && ! grep -q "kept node-modified skill mf-alpha" <<<"$out"'
ok "the run after a rollback prunes the skill the undone release removed (#2742)" \
  '[ ! -e "$mf_claude/skills/mf-gone" ] && ! grep -q "^mf-gone " "$mf_claude/state/repo-skills.manifest"'

# Root-run Claude would reject --dangerously-skip-permissions, so setup must
# neutralize the bypassPermissions default when the run user is root. Simulate
# root deterministically with the setup test seam, which is accepted only when
# the install target resolves beneath the caller's writable /tmp root.
root_claude="$TMP/root-bypass-claude"
HOME="$TMP/root-bypass-home" CCC_CLAUDE_DIR="$root_claude" CCC_HERMES_DIR="$TMP/root-bypass-hermes" \
  CCC_SETUP_TEST_EUID=0 \
  bash "$SETUP" --no-backup >/dev/null 2>&1
ok "setup neutralizes bypassPermissions default when Claude runs as root" \
  'jq -e ".permissions.defaultMode != \"bypassPermissions\"" "$root_claude/settings.json" >/dev/null'
ok "root-neutralized settings.json still parses with its permissions block intact" \
  'jq -e ".permissions.allow | type == \"array\"" "$root_claude/settings.json" >/dev/null'
# TM-1306 native posture: installed settings must carry NO native deny
# backstop and NO PreToolUse guard wiring (operator decision — the semantic
# guard was removed from the enforcement path).
ok "root-neutralized settings carry no native deny backstop (TM-1306)" \
  'jq -e '\''(.permissions.deny // []) | length == 0'\'' "$root_claude/settings.json" >/dev/null'
ok "root install wires no PreToolUse guard (TM-1306)" \
  'jq -e '\''(.hooks.PreToolUse // []) | length == 0'\'' "$root_claude/settings.json" >/dev/null'

# A node's accumulated/hand-added approvals must survive a re-run (the self-update path).
printf '%s\n' '{"permissions":{"allow":["Bash(node-local-only:*)"]}}' > "$seed_claude/settings.local.json"
# shellcheck disable=SC2034  # local_before is read via eval inside ok()
local_before="$(sha256sum "$seed_claude/settings.local.json")"
HOME="$seed_home" CCC_CLAUDE_DIR="$seed_claude" CCC_HERMES_DIR="$seed_hermes" \
  bash "$SETUP" --no-backup >/dev/null 2>&1
ok "re-run does NOT clobber existing settings.local.json (node-local preserved)" \
  '[ "$(sha256sum "$seed_claude/settings.local.json")" = "$local_before" ] && grep -q "node-local-only" "$seed_claude/settings.local.json"'

# --- A2A worker sub-agent roster is worker-role-gated (nexus-drift fix) ---
# Default / broker: the a2a-* roster is NOT installed, so the only A2A entry
# point stays the nexus/broker flow. Worker nodes opt in via CCC_A2A_ROLE=worker.
a2a_home="$TMP/a2a-home"; a2a_claude="$TMP/a2a-claude"; a2a_hermes="$TMP/a2a-hermes"
HOME="$a2a_home" CCC_CLAUDE_DIR="$a2a_claude" CCC_HERMES_DIR="$a2a_hermes" \
  bash "$SETUP" --no-backup >/dev/null 2>&1
ok "default (broker) install ships no a2a-* worker roster" \
  '[ -z "$(ls "$a2a_claude/agents/"a2a-*.md 2>/dev/null)" ]'

# Broker cleanup: a pre-existing roster is removed on a non-worker install.
mkdir -p "$a2a_claude/agents"; printf 'x\n' > "$a2a_claude/agents/a2a-explorer.md"
HOME="$a2a_home" CCC_CLAUDE_DIR="$a2a_claude" CCC_HERMES_DIR="$a2a_hermes" \
  bash "$SETUP" --no-backup >/dev/null 2>&1
ok "non-worker install removes a stale a2a-* roster" '[ ! -e "$a2a_claude/agents/a2a-explorer.md" ]'

# Worker role: opt in, roster installed, and the choice is persisted to a marker.
wk_home="$TMP/wk-home"; wk_claude="$TMP/wk-claude"; wk_hermes="$TMP/wk-hermes"
HOME="$wk_home" CCC_CLAUDE_DIR="$wk_claude" CCC_HERMES_DIR="$wk_hermes" \
  CCC_A2A_ROLE=worker bash "$SETUP" --no-backup >/dev/null 2>&1
ok "CCC_A2A_ROLE=worker installs the a2a-* roster" \
  '[ -f "$wk_claude/agents/a2a-explorer.md" ] && [ -f "$wk_claude/agents/a2a-verifier.md" ]'
ok "worker role choice is persisted to a node-local marker" \
  '[ "$(cat "$wk_claude/a2a-role" 2>/dev/null)" = worker ]'

# Marker persistence: an unattended self-update (no env) honors the marker.
HOME="$wk_home" CCC_CLAUDE_DIR="$wk_claude" CCC_HERMES_DIR="$wk_hermes" \
  bash "$SETUP" --no-backup >/dev/null 2>&1
ok "env-less re-run keeps the roster via the persisted marker" \
  '[ -f "$wk_claude/agents/a2a-implementer.md" ]'

# #958: setup records the install-source repo path for ccc-self-update.
ok "setup records install-source repo for self-update" \
  '[ "$(cat "$wk_claude/self-update.repo" 2>/dev/null)" = "$ROOT" ]'

# An operator-owned override is never silently rewritten by a later setup run
# from a different checkout. (Copy the WORKING TREE, not a git clone — a clone
# would miss uncommitted changes under test.)
other_checkout="$TMP/other-checkout"
mkdir -p "$other_checkout"
(cd "$ROOT" && tar cf - --exclude=.git .) | (cd "$other_checkout" && tar xf -)
printf '%s\n' '/operator/custom/repo' > "$wk_claude/self-update.repo"
out="$(cd "$other_checkout" && HOME="$wk_home" CCC_CLAUDE_DIR="$wk_claude" CCC_HERMES_DIR="$wk_hermes" bash ./setup.sh --no-backup 2>&1)"; rc=$?
ok "setup preserves a differing operator override with a warning" \
  '[ "$(cat "$wk_claude/self-update.repo")" = "/operator/custom/repo" ] && grep -q "preserving the operator override" <<<"$out"'

# Dry-run records nothing.
dry_claude="$TMP/dry-claude-958"
out="$(HOME="$TMP/dry-home-958" CCC_CLAUDE_DIR="$dry_claude" CCC_HERMES_DIR="$TMP/dry-hermes-958" bash "$SETUP" --dry-run 2>&1)"; rc=$?
ok "setup dry-run does not write self-update.repo" '[ ! -e "$dry_claude/self-update.repo" ]'

# #973: setup installs the versioned live-backups rotate script.
lb_home="$TMP/lb-home-973"; lb_claude="$TMP/lb-claude-973"; lb_hermes="$TMP/lb-hermes-973"
HOME="$lb_home" CCC_CLAUDE_DIR="$lb_claude" CCC_HERMES_DIR="$lb_hermes" \
  bash "$SETUP" --no-backup >/dev/null 2>&1
ok "setup installs the versioned live-backups rotate script" \
  '[ -x "$lb_home/.ccc-node/scripts/ccc-live-backups-rotate.sh" ] && grep -q "CCC_LIVE_BACKUPS_ROOTS" "$lb_home/.ccc-node/scripts/ccc-live-backups-rotate.sh"'
# #968: Termux Rust toolchain handling.
tm_home="$TMP/tm-home"; tm_claude="$TMP/tm-claude"; tm_hermes="$TMP/tm-hermes"; tm_bin="$TMP/tm-bin"
mkdir -p "$tm_bin"
printf '#!/usr/bin/env bash\necho "$@" >> "%s"\nexit 0\n' "$TMP/tm-pkg.calls" > "$tm_bin/pkg"
chmod +x "$tm_bin/pkg"
out="$(HOME="$tm_home" CCC_CLAUDE_DIR="$tm_claude" CCC_HERMES_DIR="$tm_hermes" \
  TERMUX_VERSION=0.118 PATH="$tm_bin:/usr/local/bin:/usr/bin:/bin" bash "$SETUP" --no-backup 2>&1)"; rc=$?
ok "Termux without cargo installs the Rust toolchain via pkg" \
  '[ "$rc" = 0 ] && grep -q "rust rust-std-aarch64-linux-android" "$TMP/tm-pkg.calls"'

printf '#!/usr/bin/env bash\necho "cargo 1.97.1"\nexit 0\n' > "$tm_bin/cargo"
chmod +x "$tm_bin/cargo"
: > "$TMP/tm-pkg.calls"
out="$(HOME="$tm_home" CCC_CLAUDE_DIR="$tm_claude" CCC_HERMES_DIR="$tm_hermes" \
  TERMUX_VERSION=0.118 PATH="$tm_bin:/usr/local/bin:/usr/bin:/bin" bash "$SETUP" --no-backup 2>&1)"; rc=$?
ok "Termux with cargo skips pkg install" \
  '[ "$rc" = 0 ] && [ ! -s "$TMP/tm-pkg.calls" ] && grep -q "Rust toolchain present" <<<"$out"'

rm -f "$tm_bin/cargo"
: > "$TMP/tm-pkg.calls"
out="$(HOME="$tm_home" CCC_CLAUDE_DIR="$tm_claude" CCC_HERMES_DIR="$tm_hermes" \
  TERMUX_VERSION=0.118 PATH="$tm_bin:/usr/local/bin:/usr/bin:/bin" bash "$SETUP" --dry-run 2>&1)"; rc=$?
ok "Termux dry-run prints but does not run pkg install" \
  'grep -q "dry-run. pkg install -y rust rust-std-aarch64-linux-android" <<<"$out" && [ ! -s "$TMP/tm-pkg.calls" ]'

# #1235: settings.json is recomposed from repo templates on every run, so the
# node-local `model` pin has to be carried across explicitly or self-update
# erases it on the next changed tick.
mp_home="$TMP/mp-home-1235"; mp_claude="$TMP/mp-claude-1235"; mp_hermes="$TMP/mp-hermes-1235"
mkdir -p "$mp_claude"
printf '{"model":"claude-fable-5"}\n' > "$mp_claude/settings.json"
out="$(HOME="$mp_home" CCC_CLAUDE_DIR="$mp_claude" CCC_HERMES_DIR="$mp_hermes" \
  bash "$SETUP" --no-backup 2>&1)"; rc=$?
ok "setup preserves the node-local model pin across a rebuild" \
  '[ "$rc" = 0 ] && [ "$(jq -r .model "$mp_claude/settings.json")" = "claude-fable-5" ]'
ok "the rebuilt settings still carry the repo-owned keys" \
  '[ "$(jq -r "has(\"hooks\") and has(\"permissions\")" "$mp_claude/settings.json")" = true ]'

# A second run is the self-update case: the pin must survive repeatedly, not
# just the first rebuild after it was set.
HOME="$mp_home" CCC_CLAUDE_DIR="$mp_claude" CCC_HERMES_DIR="$mp_hermes" \
  bash "$SETUP" --no-backup >/dev/null 2>&1
ok "the model pin survives a repeat (self-update) run" \
  '[ "$(jq -r .model "$mp_claude/settings.json")" = "claude-fable-5" ]'

# No pin present: setup must not invent one.
np_claude="$TMP/np-claude-1235"
HOME="$TMP/np-home-1235" CCC_CLAUDE_DIR="$np_claude" CCC_HERMES_DIR="$TMP/np-hermes-1235" \
  bash "$SETUP" --no-backup >/dev/null 2>&1
ok "setup does not add a model key when the node had none" \
  '[ "$(jq -r "has(\"model\")" "$np_claude/settings.json")" = false ]'

# --with-plugin takes the other install path; it drops the pin too without the fix.
pg_claude="$TMP/pg-claude-1235"
mkdir -p "$pg_claude"
printf '{"model":"claude-opus-5"}\n' > "$pg_claude/settings.json"
HOME="$TMP/pg-home-1235" CCC_CLAUDE_DIR="$pg_claude" CCC_HERMES_DIR="$TMP/pg-hermes-1235" \
  bash "$SETUP" --no-backup --with-plugin >/dev/null 2>&1
ok "plugin-mode install preserves the model pin too" \
  '[ "$(jq -r .model "$pg_claude/settings.json")" = "claude-opus-5" ]'

# Dry-run must not touch the file.
dm_claude="$TMP/dm-claude-1235"
mkdir -p "$dm_claude"
printf '{"model":"claude-opus-5"}\n' > "$dm_claude/settings.json"
# shellcheck disable=SC2034  # dm_before is read via eval inside ok()
dm_before="$(cat "$dm_claude/settings.json")"
out="$(HOME="$TMP/dm-home-1235" CCC_CLAUDE_DIR="$dm_claude" CCC_HERMES_DIR="$TMP/dm-hermes-1235" \
  bash "$SETUP" --dry-run 2>&1)"
ok "dry-run reports the preserved pin without writing" \
  '[ "$dm_before" = "$(cat "$dm_claude/settings.json")" ] && grep -q "preserve node-local model pin" <<<"$out"'

# Graduation precedence (#1344): when a fleet-installed skill graduates into
# the repo, setup.sh absorbs the fleet copy wholesale — repo bytes win, the
# fleet provenance marker disappears, and the absorption is visible in the
# log instead of being yet another silent skill-dir replacement (#1330).
fleet_home="$TMP/fleet-grad-home"
fleet_claude="$fleet_home/.claude"
mkdir -p "$fleet_claude/skills/wiki-record" "$fleet_claude/state"
printf 'fleet-era copy\n' > "$fleet_claude/skills/wiki-record/SKILL.md"
jq -n '{schema_version:1,manager:"ccc-node-fleet-skills",repo:"jinwon-int/fleet-skills",commit:"0123456789abcdef0123456789abcdef01234567",provider:"claude",audience:"shared",name:"wiki-record",tree_sha256:("f"*64),source_candidate_id:"wiki-record-000000000000",source_tree_sha256:("0"*64),reviewed_by:"independent-reviewer"}' > "$fleet_claude/skills/wiki-record/.ccc-fleet-skill.json"
fleet_out="$TMP/fleet-grad-setup.out"
HOME="$fleet_home" CCC_CLAUDE_DIR="$fleet_claude" CCC_HERMES_DIR="$fleet_home/.hermes" \
  bash "$SETUP" --no-backup >"$fleet_out" 2>&1
ok "setup absorbs a fleet-installed copy of a repo skill" \
  'cmp -s "$fleet_claude/skills/wiki-record/SKILL.md" "$ROOT/skills/wiki-record/SKILL.md"'
ok "setup removes the fleet provenance marker on absorption" \
  '[ ! -e "$fleet_claude/skills/wiki-record/.ccc-fleet-skill.json" ]'
ok "setup records the absorbed skill in the repo manifest" \
  'grep -q "^wiki-record " "$fleet_claude/state/repo-skills.manifest"'
ok "fleet absorption is logged, not silent" \
  'grep -q "absorbing fleet-installed skill wiki-record" "$fleet_out"'

# --- #1480: commands/ and output-styles/ are installed like skills ------------
# Integration half: a real setup run prunes an upstream-removed command that a
# previous manifest recorded, keeps a node-local extra file, keeps a removed
# command the node edited, and replaces installed inodes by rename. The
# fixture CLAUDE_DIR is non-canonical, so the path rewrite fires on doctor.md
# and the manifest must still match the bytes on disk afterwards.
cm_home="$TMP/cm-home-1480"; cm_claude="$cm_home/.claude"
mkdir -p "$cm_claude/commands" "$cm_claude/output-styles" "$cm_claude/state"
printf 'node-local command\n' > "$cm_claude/commands/my-local.md"
printf 'ghost command\n' > "$cm_claude/commands/ghost-cmd.md"
printf 'edited command\n' > "$cm_claude/commands/edited-cmd.md"
printf 'ghost style\n' > "$cm_claude/output-styles/ghost-style.md"
printf 'ghost-cmd.md %s\nedited-cmd.md deadbeef\n' "$(file_hash_of "$cm_claude/commands/ghost-cmd.md")" \
  > "$cm_claude/state/repo-commands.manifest"
printf 'ghost-style.md %s\n' "$(file_hash_of "$cm_claude/output-styles/ghost-style.md")" \
  > "$cm_claude/state/repo-output-styles.manifest"
out="$(HOME="$cm_home" CCC_CLAUDE_DIR="$cm_claude" CCC_HERMES_DIR="$cm_home/.hermes" \
  bash "$SETUP" --no-backup 2>&1)"; rc=$?
ok "commands: upstream-removed command recorded in the manifest is pruned (#1480)" \
  '[ "$rc" = 0 ] && [ ! -e "$cm_claude/commands/ghost-cmd.md" ] && grep -q "pruned repo-removed commands entry ghost-cmd.md" <<<"$out"'
ok "commands: node-local extra file survives" \
  '[ "$(cat "$cm_claude/commands/my-local.md")" = "node-local command" ]'
ok "commands: upstream-removed but node-edited command is kept" \
  '[ -f "$cm_claude/commands/edited-cmd.md" ] && grep -q "kept commands/edited-cmd.md" <<<"$out"'
ok "output-styles: upstream-removed style recorded in the manifest is pruned" \
  '[ ! -e "$cm_claude/output-styles/ghost-style.md" ]'
ok "commands/output-styles: repo set installed and recorded" \
  '[ -f "$cm_claude/commands/doctor.md" ] && grep -q "^doctor.md " "$cm_claude/state/repo-commands.manifest" && cmp -s "$cm_claude/output-styles/ccc-report.md" "$ROOT/claude/output-styles/ccc-report.md" && grep -q "^ccc-report.md " "$cm_claude/state/repo-output-styles.manifest"'
flat_manifest_matches() { # <dir> <manifest> — every recorded entry hashes to the installed bytes
  local dir="$1" manifest="$2" name hash
  [ -f "$manifest" ] || return 1
  while read -r name hash; do
    [ -n "$name" ] || continue
    [ -f "$dir/$name" ] || continue
    [ "$(file_hash_of "$dir/$name")" = "$hash" ] || { echo "  manifest hash drift: $name" >&2; return 1; }
  done < "$manifest"
}
ok "commands manifest hashes match the installed bytes after the path rewrite" \
  'flat_manifest_matches "$cm_claude/commands" "$cm_claude/state/repo-commands.manifest"'
# shellcheck disable=SC2034  # consumed via eval in ok()
doctor_ino_before="$(stat -c '%i' "$cm_claude/commands/doctor.md")"
HOME="$cm_home" CCC_CLAUDE_DIR="$cm_claude" CCC_HERMES_DIR="$cm_home/.hermes" \
  bash "$SETUP" --no-backup >/dev/null 2>&1
ok "commands: reinstall replaces the inode (rename, never in-place truncate)" \
  '[ "$(stat -c "%i" "$cm_claude/commands/doctor.md")" != "$doctor_ino_before" ]'
ok "commands: rerun keeps the node-local file and the kept edited copy" \
  '[ -f "$cm_claude/commands/my-local.md" ] && [ -f "$cm_claude/commands/edited-cmd.md" ]'
ok "setup no longer bulk-copies commands or output styles" \
  '! grep -Eq "run cp \"\\\$SRC/claude/(commands|output-styles)/\"" "$SETUP"'

# --- managed-checkout guard hook (#1328) --------------------------------------
# setup.sh installs a post-checkout guard into the MANAGED checkout's .git/hooks
# only. The suite runs setup.sh from $ROOT, which IS a managed checkout — so
# these cases copy the runtime trees into a scratch git repo and run setup.sh
# from THERE; a test must never touch the real checkout's .git.
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t

guard_repo="$TMP/guard-repo-copy"
mkdir -p "$guard_repo"
tar -C "$ROOT" -cf - --exclude=.git --exclude=bridge/venv --exclude=bridge/tests . \
  | (cd "$guard_repo" && tar -xf -)
git -C "$guard_repo" init -q -b main && git -C "$guard_repo" add -A && git -C "$guard_repo" commit -qm fixture

run_setup_in() { # <repo-copy> <home> [extra setup args...]
  local repo="$1" home="$2"; shift 2
  (cd "$repo" && HOME="$home" CCC_CLAUDE_DIR="$home/.claude" CCC_HERMES_DIR="$home/.hermes" \
    PATH="$REAL_PATH" bash "$repo/setup.sh" --no-backup "$@" 2>&1)
}

GUARD_HOOK="$guard_repo/.git/hooks/post-checkout"
guard_home="$TMP/guard-home"
out="$(run_setup_in "$guard_repo" "$guard_home")"
ok "setup installs the managed-checkout guard into the managed repo" \
  '[ -x "$GUARD_HOOK" ] && grep -q "ccc-node:managed-checkout-guard" "$GUARD_HOOK"'
ok "guard install is logged, not silent" 'grep -q "managed-checkout guard installed" <<<"$out"'
ok "setup also installs the guard as pre-commit (#1397 A)" \
  '[ -x "$guard_repo/.git/hooks/pre-commit" ] && grep -q "ccc-node:managed-checkout-guard" "$guard_repo/.git/hooks/pre-commit"'

out="$(run_setup_in "$guard_repo" "$guard_home")"
ok "re-run keeps the guard installed (idempotent update in place)" \
  '[ -x "$GUARD_HOOK" ] && grep -q "ccc-node:managed-checkout-guard" "$GUARD_HOOK"'

# An existing post-checkout hook without our marker is never clobbered.
printf '#!/bin/sh\necho foreign\n' > "$GUARD_HOOK"
out="$(run_setup_in "$guard_repo" "$guard_home")"
ok "foreign post-checkout hook is left untouched" \
  'grep -q "foreign" "$GUARD_HOOK" && grep -q "is not ours — left untouched" <<<"$out"'
rm -f "$GUARD_HOOK"

# When self-update.repo names a DIFFERENT checkout, this checkout is not managed.
other_home="$TMP/guard-other-home"
mkdir -p "$other_home/.claude"
printf '%s\n' "$TMP/some-other-repo" > "$other_home/.claude/self-update.repo"
out="$(run_setup_in "$guard_repo" "$other_home")"
ok "setup skips the guard when another checkout is the managed repo" \
  'grep -q "not the self-update managed repo" <<<"$out" && [ ! -e "$GUARD_HOOK" ]'

# Dry-run announces without installing.
dry_home="$TMP/guard-dry-home"
out="$(run_setup_in "$guard_repo" "$dry_home" --dry-run)"
ok "dry-run reports the guard install without touching .git" \
  'grep -q "would install managed-checkout guard" <<<"$out" && [ ! -e "$GUARD_HOOK" ]'

# --- family-skills / family-ops MCP registration (#2011 D) --------------------
# Only from the managed checkout, through mcp-setup.sh --family-only, with a
# stub `claude` shadowing any real CLI. The suite-wide default (test-stub reset)
# is off, so each case opts in with CCC_SETUP_FAMILY_MCP=1.
fam_bin="$TMP/fam-cli"; mkdir -p "$fam_bin"
fam_log="$TMP/fam-claude.log"
printf '#!%s\necho "$*" >> %q\nexit "${FAM_CLAUDE_RC:-0}"\n' \
  "$(PATH="$REAL_PATH" command -v bash)" "$fam_log" > "$fam_bin/claude"
chmod +x "$fam_bin/claude"
run_setup_fam() { # <home> [extra setup args...] — CCC_SETUP_FAMILY_MCP=1, stub claude first
  local home="$1"; shift
  : > "$fam_log"
  (cd "$guard_repo" && HOME="$home" CCC_CLAUDE_DIR="$home/.claude" CCC_HERMES_DIR="$home/.hermes" \
    CCC_SETUP_FAMILY_MCP=1 PATH="$fam_bin:$REAL_PATH" \
    bash "$guard_repo/setup.sh" --no-backup "$@" 2>&1)
}
fam_home="$TMP/fam-home"
out="$(run_setup_fam "$fam_home")"; rc=$?
ok "family MCP: managed checkout registers family-skills via mcp-setup --family-only" \
  '[ "$rc" = 0 ] && grep -Eq "^mcp add family-skills -s user -- /.*python3 $guard_repo/bridge/core/family_skills_server.py$" "$fam_log" && grep -q "family-skills + family-ops MCP registered" <<<"$out"'
ok "family MCP: family-ops registered, networked/keyed servers untouched" \
  'grep -q "^mcp add family-ops -s user" "$fam_log" && ! grep -Eq "searxng|context7|firecrawl|family-wiki" "$fam_log"'

out="$(run_setup_fam "$other_home")"
ok "family MCP: skipped when another checkout is the managed repo" \
  'grep -q "family MCP registration: not the self-update managed checkout" <<<"$out" && [ ! -s "$fam_log" ]'

out="$(run_setup_fam "$TMP/fam-dry-home" --dry-run)"
ok "family MCP: dry-run announces without calling claude" \
  'grep -q "would register family-skills + family-ops MCP" <<<"$out" && [ ! -s "$fam_log" ]'

out="$(FAM_CLAUDE_RC=1 run_setup_fam "$fam_home")"; rc=$?
ok "family MCP: registration failure is a warning, not a failed install" \
  '[ "$rc" = 0 ] && grep -q "WARNING: family MCP registration failed" <<<"$out"'

: > "$fam_log"
out="$(run_setup_in "$guard_repo" "$fam_home")"
ok "family MCP: CCC_SETUP_FAMILY_MCP=0 opts out" \
  'grep -q "family MCP registration: disabled" <<<"$out" && [ ! -s "$fam_log" ]'

# --- web MCP launch refresh (#2315) -------------------------------------------
# setup.sh runs mcp-setup.sh --web-launch-only from the managed checkout, so a
# web MCP server already registered with the old `npx -y` launch is moved to
# the global install's `node <cli>` with its key kept. Stub `claude` (shared
# log) and a stub `npm` whose global root holds the package; the suite-wide
# default (test-stub reset) is off, so each case passes the value explicitly.
web_bin="$TMP/web-cli"; mkdir -p "$web_bin"
web_groot="$TMP/web-gmodules"; mkdir -p "$web_groot/firecrawl-mcp/dist"
printf '#!/usr/bin/env node\n' > "$web_groot/firecrawl-mcp/dist/cli.js"
printf '{"name":"firecrawl-mcp","bin":{"firecrawl-mcp":"dist/cli.js"}}\n' > "$web_groot/firecrawl-mcp/package.json"
printf '#!%s\n[ "$1 $2" = "root -g" ] && { echo %q; exit 0; }\nexit 1\n' \
  "$(PATH="$REAL_PATH" command -v bash)" "$web_groot" > "$web_bin/npm"
chmod +x "$web_bin/npm"
web_key="fc-FAKE2315-setup-test-key"
web_home="$TMP/web-home"; mkdir -p "$web_home"
write_web_cfg() {
  printf '{"mcpServers":{"firecrawl":{"type":"stdio","command":"npx","args":["-y","firecrawl-mcp"],"env":{"FIRECRAWL_API_KEY":"%s"}}}}\n' \
    "$web_key" > "$web_home/.claude.json"
}
run_setup_web() { # <CCC_SETUP_WEB_MCP_LAUNCH> <home> [extra setup args...]
  local v="$1" home="$2"; shift 2
  : > "$fam_log"
  (cd "$guard_repo" && env -u CLAUDE_CONFIG_DIR HOME="$home" CCC_CLAUDE_DIR="$home/.claude" \
    CODEX_HOME="$home/.codex" \
    CCC_HERMES_DIR="$home/.hermes" CCC_SETUP_WEB_MCP_LAUNCH="$v" PATH="$fam_bin:$web_bin:$REAL_PATH" \
    bash "$guard_repo/setup.sh" --no-backup "$@" 2>&1)
}
# Codex lane (#2543): the same stale `npx -y` registration in CODEX_HOME's
# config.toml is re-pinned by codex/mcp-launch-refresh.py in the same run.
write_web_codex_cfg() {
  mkdir -p "$web_home/.codex" && chmod 700 "$web_home/.codex"
  printf '[mcp_servers.firecrawl]\ncommand = "npx"\nargs = ["-y", "firecrawl-mcp"]\n\n[mcp_servers.firecrawl.env]\nFIRECRAWL_API_KEY = "%s"\n' \
    "$web_key" > "$web_home/.codex/config.toml"
  chmod 600 "$web_home/.codex/config.toml"
}
write_web_cfg
write_web_codex_cfg
out="$(run_setup_web 1 "$web_home")"; rc=$?
ok "web MCP: managed checkout re-registers a stale npx launch as node <cli>, key kept" \
  '[ "$rc" = 0 ] && grep -qxF -- "mcp add firecrawl -s user -e FIRECRAWL_API_KEY=$web_key -- node $web_groot/firecrawl-mcp/dist/cli.js" "$fam_log" && grep -q "web MCP launch registrations checked" <<<"$out"'
ok "web MCP: unregistered servers not added, key never printed" \
  '! grep -Eq "add (searxng|context7)" "$fam_log" && ! grep -qF -- "$web_key" <<<"$out"'
ok "Codex web MCP: stale npx launch re-pinned to node <cli>, env kept, backup written (#2543)" \
  'grep -qxF "command = \"node\"" "$web_home/.codex/config.toml" && grep -qxF "args = [\"$web_groot/firecrawl-mcp/dist/cli.js\"]" "$web_home/.codex/config.toml" && grep -qxF "FIRECRAWL_API_KEY = \"$web_key\"" "$web_home/.codex/config.toml" && ls "$web_home/.claude/state/backups/"codex-config.toml.before-mcp-pin-* >/dev/null 2>&1 && grep -q "Codex web MCP launch registrations checked" <<<"$out" && ! grep -Eq "^\[mcp_servers\.(searxng|context7)\]" "$web_home/.codex/config.toml"'

out="$(run_setup_web 0 "$web_home")"
ok "web MCP: CCC_SETUP_WEB_MCP_LAUNCH=0 opts out (mcp-setup not invoked)" \
  'grep -q "web MCP launch refresh: disabled" <<<"$out" && [ ! -s "$fam_log" ] && ! grep -q "Refreshing web MCP" <<<"$out"'
ok "Codex web MCP: CCC_SETUP_WEB_MCP_LAUNCH=0 opts out too" \
  'grep -q "Codex web MCP launch refresh: disabled" <<<"$out"'

out="$(run_setup_web 1 "$other_home")"
ok "web MCP: skipped when another checkout is the managed repo" \
  'grep -q "web MCP launch refresh: not the self-update managed checkout" <<<"$out" && [ ! -s "$fam_log" ]'

out="$(run_setup_web 1 "$TMP/web-dry-home" --dry-run)"
ok "web MCP: dry-run announces without calling claude" \
  'grep -q "would refresh registered web MCP launch commands" <<<"$out" && [ ! -s "$fam_log" ]'

write_web_cfg
out="$(FAM_CLAUDE_RC=1 run_setup_web 1 "$web_home")"; rc=$?
ok "web MCP: refresh failure is a warning, not a failed install" \
  '[ "$rc" = 0 ] && grep -q "WARNING: web MCP launch refresh failed" <<<"$out" && ! grep -qF -- "$web_key" <<<"$out"'

# #1950: Termux has no /usr/bin/env and git exec()s hooks directly, so a
# verbatim `#!/usr/bin/env bash` hook fails ("cannot exec") and git switch
# exits 1. On Termux the installed copy must carry `#!$PREFIX/bin/bash`, with
# the rest of the file (marker included) byte-identical to the source. The
# fake prefix matches setup.sh's */com.termux/* detection on any CI host.
# shellcheck disable=SC2034  # GUARD_SRC_FILE is read via eval inside ok()
GUARD_SRC_FILE="$guard_repo/scripts/git-hooks/managed-checkout-guard"
fake_prefix="$TMP/fake/com.termux/files/usr"
mkdir -p "$fake_prefix/bin"
ln -sf "$(PATH="$REAL_PATH" command -v bash)" "$fake_prefix/bin/bash"
for t in stat id; do
  tp="$(PATH="$REAL_PATH" command -v "$t" || true)"
  [ -n "$tp" ] && ln -sf "$tp" "$fake_prefix/bin/$t"
done
termux_home="$TMP/guard-termux-home"
out="$(PREFIX="$fake_prefix" TERMUX_VERSION=0.118.3 run_setup_in "$guard_repo" "$termux_home")"
for gh_name in post-checkout pre-commit; do
  ok "Termux: $gh_name guard gets an absolute \$PREFIX/bin/bash shebang" \
    '[ "$(head -1 "$guard_repo/.git/hooks/'"$gh_name"'")" = "#!$fake_prefix/bin/bash" ] && [ -x "$guard_repo/.git/hooks/'"$gh_name"'" ]'
  ok "Termux: $gh_name guard body and marker are unchanged" \
    'cmp -s <(tail -n +2 "$GUARD_SRC_FILE") <(tail -n +2 "$guard_repo/.git/hooks/'"$gh_name"'") && grep -q "ccc-node:managed-checkout-guard" "$guard_repo/.git/hooks/'"$gh_name"'"'
done
ok "Termux: tracked guard source keeps its portable shebang" \
  '[ "$(head -1 "$GUARD_SRC_FILE")" = "#!/usr/bin/env bash" ]'
# #3033: directly executed hook scripts get the same Termux shebang, so the
# documented `~/.claude/hooks/phone-adb.sh <host> …` call works from a
# glibc-runner Claude Code session that has no termux-exec LD_PRELOAD.
for ph in phone-adb.sh phone-browser-mcp.sh; do
  ok "Termux: $ph gets an absolute \$PREFIX/bin/bash shebang (#3033)" \
    '[ "$(head -1 "$termux_home/.claude/hooks/'"$ph"'")" = "#!$fake_prefix/bin/bash" ] && [ -x "$termux_home/.claude/hooks/'"$ph"'" ]'
  ok "Termux: $ph body is unchanged (#3033)" \
    'cmp -s <(tail -n +2 "$guard_repo/scripts/'"$ph"'") <(tail -n +2 "$termux_home/.claude/hooks/'"$ph"'")'
done
ok "Termux: installed phone-adb.sh runs when exec'd directly (#3033)" \
  '"$termux_home/.claude/hooks/phone-adb.sh" --help >/dev/null 2>&1'
# The rewritten hook really runs under git: switching to the branch already
# checked out must exit 0 (it exited 1 before #1950 on a real Termux node).
ok "Termux: git switch with the installed post-checkout hook exits 0" \
  '(cd "$guard_repo" && HOME="$termux_home" PATH="$REAL_PATH" git switch -q main)'

# Termux detected but no executable $PREFIX/bin/bash: install verbatim, loudly.
nobash_prefix="$TMP/fake-nobash/com.termux/files/usr"
mkdir -p "$nobash_prefix/bin"
out="$(PREFIX="$nobash_prefix" TERMUX_VERSION=0.118.3 run_setup_in "$guard_repo" "$termux_home")"
ok "Termux without \$PREFIX/bin/bash warns and installs the guard verbatim" \
  'grep -q "PREFIX/bin/bash is not executable" <<<"$out" && [ "$(head -1 "$GUARD_HOOK")" = "#!/usr/bin/env bash" ]'

# Non-Termux host: byte-identical install, exactly as before #1950.
plain_prefix="$TMP/plain-prefix"
mkdir -p "$plain_prefix/bin"
out="$(PREFIX="$plain_prefix" TERMUX_VERSION='' run_setup_in "$guard_repo" "$termux_home")"
ok "non-Termux: guard hooks are installed byte-identical to the source" \
  'cmp -s "$GUARD_SRC_FILE" "$GUARD_HOOK" && cmp -s "$GUARD_SRC_FILE" "$guard_repo/.git/hooks/pre-commit"'
ok "non-Termux: phone-adb.sh is installed byte-identical to the source (#3033)" \
  'cmp -s "$guard_repo/scripts/phone-adb.sh" "$termux_home/.claude/hooks/phone-adb.sh"'

# TERMUX_VERSION without PREFIX (the #968 Rust cases' env shape): setup must not
# die on set -u nor resolve the shebang to /bin/bash; it warns and installs verbatim.
out="$(unset PREFIX; TERMUX_VERSION=0.118 run_setup_in "$guard_repo" "$termux_home")"; rc=$?
ok "Termux marker without PREFIX: setup succeeds and installs the guard verbatim" \
  '[ "$rc" = 0 ] && grep -q "PREFIX/bin/bash is not executable" <<<"$out" && cmp -s "$GUARD_SRC_FILE" "$GUARD_HOOK"'

# Checkout owner guard (#1426): setup.sh run as a uid that does not own the
# source checkout (gongmyoung root-ssh shape) must abort before touching the
# target. The seam is accepted only under the writable /tmp root, like
# CCC_SETUP_TEST_EUID.
og_claude="$TMP/owner-guard-claude"
out="$(HOME="$TMP/owner-guard-home" CCC_CLAUDE_DIR="$og_claude" CCC_HERMES_DIR="$TMP/owner-guard-hermes" \
  CCC_SETUP_TEST_REPO_OWNER_UID=65534 bash "$SETUP" --no-backup 2>&1)"; rc=$?
ok "foreign-owned checkout aborts setup (exit 2)" '[ "$rc" = 2 ] && grep -q "owned by uid 65534" <<<"$out"'
ok "foreign-owned checkout installs nothing" '[ ! -e "$og_claude/settings.json" ]'
HOME="$TMP/owner-guard-home" CCC_CLAUDE_DIR="$og_claude" CCC_HERMES_DIR="$TMP/owner-guard-hermes" \
  CCC_SETUP_TEST_REPO_OWNER_UID=65534 CCC_SETUP_ALLOW_OWNER_MISMATCH=1 bash "$SETUP" --no-backup --dry-run >/dev/null 2>&1; rc=$?
ok "owner mismatch override proceeds" '[ "$rc" = 0 ]'

# #2323: the opt-out covers the harness install into the running account's home
# only. The bridge unit reconcile and the .git/hooks guard install act on the
# checkout owner's state, so a mismatched opt-out run skips both with a note;
# CCC_SETUP_ALLOW_OWNER_MISMATCH_SHARED_SIDE_EFFECTS=1 forces them. Fixture: a
# private repo copy whose own renderer installed a ccc-generated unit into a
# scratch systemd dir, then drifted, plus a call-recording systemctl stub.
om_repo="$TMP/owner-mismatch-repo"
cp -a "$guard_repo" "$om_repo"
om_home="$TMP/owner-mismatch-home"; mkdir -p "$om_home"
om_sd="$TMP/owner-mismatch-systemd"
om_ctl="$TMP/owner-mismatch-systemctl"; om_calls="$TMP/owner-mismatch-systemctl.calls"
printf '#!/usr/bin/env bash\necho "$*" >> "%s"\n' "$om_calls" > "$om_ctl"; chmod +x "$om_ctl"
om_unit="$om_sd/ccc-telegram-bridge.service"
om_reset() { # drift the unit, drop the guard hooks, clear the systemctl log
  sed -i 's/^Restart=always$/Restart=on-failure/' "$om_unit"
  rm -f "$om_repo/.git/hooks/post-checkout" "$om_repo/.git/hooks/pre-commit"
  : > "$om_calls"
}
om_setup() { # [extra env assignments...] -- [setup args...]
  local -a envs=()
  while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do envs+=("$1"); shift; done
  [ "${1:-}" = "--" ] && shift
  (cd "$om_repo" && env ${envs[@]+"${envs[@]}"} HOME="$om_home" CCC_CLAUDE_DIR="$om_home/.claude" \
    CCC_HERMES_DIR="$om_home/.hermes" CCC_SYSTEMD_DIR="$om_sd" CCC_SYSTEMD_SCOPE=user \
    CCC_SYSTEMCTL="$om_ctl" PATH="$REAL_PATH" bash "$om_repo/setup.sh" --no-backup "$@" 2>&1)
}
mkdir -p "$TMP/owner-mismatch-project"
HOME="$om_home" CCC_SYSTEMD_DIR="$om_sd" CCC_SYSTEMD_SCOPE=user CCC_SYSTEMCTL="$om_ctl" \
  bash "$om_repo/bridge/service-systemd.sh" install --project-root "$TMP/owner-mismatch-project" >/dev/null 2>&1
ok "owner-mismatch fixture: a ccc-generated unit is installed" '[ -f "$om_unit" ] && grep -q "^Restart=always$" "$om_unit"'

# (1) opt-out + mismatch: no unit replace, no daemon-reload, no .git/hooks, notes.
om_reset
# shellcheck disable=SC2034  # om_unit_before is read via eval inside ok()
om_unit_before="$(sha256sum "$om_unit")"
out="$(om_setup CCC_SETUP_TEST_REPO_OWNER_UID=65534 CCC_SETUP_ALLOW_OWNER_MISMATCH=1)"; rc=$?
ok "opt-out mismatch run still installs the harness" '[ "$rc" = 0 ] && [ -d "$om_home/.claude/hooks" ]'
ok "opt-out mismatch run announces the owner-side scope reduction" \
  'grep -q "owner mismatch allowed by CCC_SETUP_ALLOW_OWNER_MISMATCH=1 (checkout owned by uid 65534" <<<"$out"'
ok "opt-out mismatch run leaves the drifted bridge unit untouched" \
  '[ "$(sha256sum "$om_unit")" = "$om_unit_before" ] && ! grep -q "daemon-reload" "$om_calls"'
ok "opt-out mismatch run notes the skipped unit reconcile and how to run it" \
  'grep -q "bridge systemd unit reconcile skipped: owner mismatch" <<<"$out" && grep -q "Run setup.sh as the checkout owner" <<<"$out"'
ok "opt-out mismatch run installs no .git/hooks guard" \
  '[ ! -e "$om_repo/.git/hooks/post-checkout" ] && [ ! -e "$om_repo/.git/hooks/pre-commit" ]'
ok "opt-out mismatch run notes the skipped .git/hooks install" \
  'grep -q "managed-checkout guard: .git/hooks install skipped: owner mismatch" <<<"$out" && ! grep -q "managed-checkout guard installed" <<<"$out"'
out="$(om_setup CCC_SETUP_TEST_REPO_OWNER_UID=65534 CCC_SETUP_ALLOW_OWNER_MISMATCH=1 -- --dry-run)"; rc=$?
ok "opt-out mismatch dry-run reports the skips instead of drift" \
  '[ "$rc" = 0 ] && grep -q "bridge systemd unit reconcile skipped" <<<"$out" && ! grep -q "systemd unit drift detected" <<<"$out" && ! grep -q "would install managed-checkout guard" <<<"$out"'

# (2) opt-out + mismatch + explicit side-effects flag: both steps run.
om_reset
out="$(om_setup CCC_SETUP_TEST_REPO_OWNER_UID=65534 CCC_SETUP_ALLOW_OWNER_MISMATCH=1 \
  CCC_SETUP_ALLOW_OWNER_MISMATCH_SHARED_SIDE_EFFECTS=1)"; rc=$?
ok "side-effects flag: unit reconciled (drift repaired + daemon-reload)" \
  '[ "$rc" = 0 ] && grep -q "^Restart=always$" "$om_unit" && grep -q "daemon-reload" "$om_calls"'
ok "side-effects flag: .git/hooks guard installed" \
  'grep -q "ccc-node:managed-checkout-guard" "$om_repo/.git/hooks/post-checkout" && grep -q "ccc-node:managed-checkout-guard" "$om_repo/.git/hooks/pre-commit"'
ok "side-effects flag: no skip notes" '! grep -q "skipped: owner mismatch" <<<"$out"'

# (3) owner match (no seam): unchanged behaviour, even with the flags set.
om_reset
out="$(om_setup CCC_SETUP_ALLOW_OWNER_MISMATCH=1)"; rc=$?
ok "owner match: unit reconciled and guard installed as before" \
  '[ "$rc" = 0 ] && grep -q "^Restart=always$" "$om_unit" && grep -q "daemon-reload" "$om_calls" && [ -x "$om_repo/.git/hooks/post-checkout" ]'
ok "owner match: no owner-mismatch notes" \
  '! grep -q "owner mismatch" <<<"$out" && grep -q "managed-checkout guard installed" <<<"$out"'
om_reset
out="$(om_setup)"; rc=$?
ok "owner match without opt-out: unit reconciled and guard installed" \
  '[ "$rc" = 0 ] && grep -q "^Restart=always$" "$om_unit" && grep -q "daemon-reload" "$om_calls" && [ -x "$om_repo/.git/hooks/pre-commit" ] && ! grep -q "owner mismatch" <<<"$out"'

# #1480: Termux has no /usr, so the hardcoded /usr/bin/stat and /usr/bin/id
# resolved to nothing and the guard passed silently on empty values. The
# candidate dirs are now resolved like readlink (/usr/bin, /bin, $PREFIX/bin);
# when none has both tools the guard says so. The sysbin seam is accepted only
# under the writable temp root, like the uid seams.
out="$(HOME="$TMP/owner-guard-home" CCC_CLAUDE_DIR="$og_claude" CCC_HERMES_DIR="$TMP/owner-guard-hermes" \
  CCC_SETUP_TEST_SYSBIN_DIRS="$TMP/no-such-bin" bash "$SETUP" --dry-run 2>&1)"; rc=$?
ok "owner guard notes when stat/id resolve from no system dir (#1480)" \
  '[ "$rc" = 0 ] && grep -q "owner guard skipped: stat/id not found" <<<"$out"'
ok "owner guard skip note names the searched dirs" \
  'grep -q "not found under /usr/bin, /bin" <<<"$out"'
# A Termux-shaped layout: the tools live only under $PREFIX/bin.
termux_bin="$TMP/termux-prefix/bin"; mkdir -p "$termux_bin"
ln -s "$(command -v stat)" "$termux_bin/stat"; ln -s "$(command -v id)" "$termux_bin/id"
out="$(HOME="$TMP/owner-guard-home" CCC_CLAUDE_DIR="$og_claude" CCC_HERMES_DIR="$TMP/owner-guard-hermes" \
  CCC_SETUP_TEST_SYSBIN_DIRS="$TMP/no-such-bin $termux_bin" CCC_SETUP_TEST_REPO_OWNER_UID=65534 \
  bash "$SETUP" --no-backup 2>&1)"; rc=$?
ok "owner guard resolves stat/id from a PREFIX-style dir and still aborts on mismatch" \
  '[ "$rc" = 2 ] && grep -q "owned by uid 65534" <<<"$out" && ! grep -q "owner guard skipped" <<<"$out"'
# Outside the writable temp root the seam is ignored: the real system dirs are
# used and the guard runs normally (same uid, so no abort and no skip note).
mkdir -p "$TMP/elsewhere"
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(HOME="$TMP/owner-guard-home" CCC_CLAUDE_DIR="$og_claude" CCC_HERMES_DIR="$TMP/owner-guard-hermes" \
  TMPDIR="$TMP/elsewhere" CCC_SETUP_TEST_SYSBIN_DIRS="$TMP/no-such-bin" bash "$SETUP" --dry-run 2>&1)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "sysbin seam is refused when the install target is outside the temp root" \
  '[ "$rc" = 0 ] && ! grep -q "owner guard skipped" <<<"$out"'

# --------------------------------------------------------------------------
# Rollback snapshot dir when the parent of CLAUDE_DIR rejects the create
# (#1677). gongmyoung's home is root:gongmyoung 0750 by design — the memory
# ancestor-directory check requires a non-group-writable ancestor — so the
# default snapshot location was unwritable for the account that owns the
# harness, and setup.sh aborted before installing anything. The seam forces
# that rejection: this suite runs as root, for whom every directory is
# writable, so a mode-based fixture would silently test nothing.
# --------------------------------------------------------------------------
txn_home="$TMP/txn-home"; mkdir -p "$txn_home/.claude"
out="$(HOME="$txn_home" CCC_CLAUDE_DIR="$txn_home/.claude" CCC_HERMES_DIR="$TMP/txn-hermes" \
  CCC_SETUP_TEST_TXN_PARENT_FAIL="$txn_home" \
  PATH="$REAL_PATH" bash "$SETUP" --no-backup 2>&1)"; rc=$?
ok "setup installs when the CLAUDE_DIR parent rejects the snapshot dir" \
  '[ "$rc" = 0 ] && [ -d "$txn_home/.claude/hooks" ]'
ok "the fallback location is reported, not silent" \
  'grep -q "rollback snapshot in $txn_home/.claude" <<<"$out"'
ok "the fallback snapshot dir is cleaned up on success" \
  '[ -z "$(find "$txn_home/.claude" -maxdepth 1 -name ".ccc-node-setup-rollback.*" -print -quit)" ]'

# Both candidates rejected: a configuration error, not a crash or a silent
# install without a rollback point.
both_home="$TMP/txn-both"; mkdir -p "$both_home/.claude"
out="$(HOME="$both_home" CCC_CLAUDE_DIR="$both_home/.claude" CCC_HERMES_DIR="$TMP/txn-both-hermes" \
  CCC_SETUP_TEST_TXN_PARENT_FAIL="$both_home:$both_home/.claude" \
  PATH="$REAL_PATH" bash "$SETUP" --no-backup 2>&1)"; rc=$?
ok "no usable snapshot dir is a configuration error" \
  '[ "$rc" = 2 ] && grep -q "cannot create the rollback snapshot dir" <<<"$out"'

# An explicit override wins over both candidates.
txn_root="$TMP/txn-explicit"; mkdir -p "$txn_root"
override_home="$TMP/txn-override-home"; mkdir -p "$override_home/.claude"
out="$(HOME="$override_home" CCC_CLAUDE_DIR="$override_home/.claude" \
  CCC_HERMES_DIR="$TMP/txn-override-hermes" CCC_SETUP_TXN_ROOT="$txn_root" \
  PATH="$REAL_PATH" bash "$SETUP" --no-backup 2>&1)"; rc=$?
ok "CCC_SETUP_TXN_ROOT is honoured" '[ "$rc" = 0 ] && [ -d "$override_home/.claude/hooks" ]'

# The default path is unchanged: a writable parent still hosts the snapshot,
# so the other eleven nodes see no behaviour change.
plain_home="$TMP/txn-plain"; mkdir -p "$plain_home/.claude"
# shellcheck disable=SC2034  # out and rc are read via eval inside ok()
out="$(HOME="$plain_home" CCC_CLAUDE_DIR="$plain_home/.claude" CCC_HERMES_DIR="$TMP/txn-plain-hermes" \
  PATH="$REAL_PATH" bash "$SETUP" --no-backup 2>&1)"
# shellcheck disable=SC2034  # read via eval inside ok()
rc=$?
ok "a writable parent still installs normally and needs no fallback" \
  '[ "$rc" = 0 ] && [ -d "$plain_home/.claude/hooks" ] && ! grep -q "rollback snapshot in" <<<"$out"'

# ---- #2541: state/node.txt seeded once from an already-decided identity -----
seed_fn="$(sed -n '/^seed_node_txt()/,/^}/p' "$SETUP")"
ok "setup.sh exposes seed_node_txt for unit extraction" '[ -n "$seed_fn" ]'
seed_run() { # seed_run <case> <crontab-text|-NONE-> [VAR=val ...] — prints note output; node.txt at $TMP/seed/<case>/state
  local cdir="$TMP/seed/$1" tab="$2"; shift 2
  rm -rf "$cdir"; mkdir -p "$cdir/state" "$cdir/bin"
  if [ "$tab" != -NONE- ]; then
    printf '%s\n' "$tab" > "$cdir/crontab.txt"
    printf '#!/bin/sh\n[ "$1" = -l ] && cat "%s"\n' "$cdir/crontab.txt" > "$cdir/bin/crontab"
    chmod +x "$cdir/bin/crontab"
  fi
  ( set -uo pipefail
    env -u CCC_NODE "$@" bash -c '
      set -uo pipefail
      # shellcheck disable=SC2034  # read by the sourced function
      CLAUDE_DIR="$1"; DRY="${SEED_DRY:-0}"; OPT_NODE="${SEED_OPT_NODE:-}"
      note() { printf "  - %s\n" "$*"; }
      source /dev/stdin <<<"$2"
      seed_node_txt' _ "$cdir" "$seed_fn" ) 2>&1
}
seed_val() { cat "$TMP/seed/$1/state/node.txt" 2>/dev/null; }
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(PATH="$TMP/seed/c1/bin:$REAL_PATH" seed_run c1 '15 * * * * CCC_NODE="node-alpha" /x # m
#30 * * * * CCC_NODE="node-old" /y')"
ok "crontab CCC_NODE seeds node.txt; commented lines ignored (#2541)" \
  '[ "$(seed_val c1)" = node-alpha ] && grep -q "from crontab CCC_NODE" <<<"$out" && [ "$(stat -c %a "$TMP/seed/c1/state/node.txt")" = 600 ]'
out="$(PATH="$TMP/seed/c2/bin:$REAL_PATH" seed_run c2 '1 * * * * CCC_NODE="node-alpha" /x
2 * * * * CCC_NODE=node-beta /y')"
ok "several crontab identities are ambiguous — not seeded (#2541)" \
  '[ ! -e "$TMP/seed/c2/state/node.txt" ] && grep -q "several CCC_NODE values" <<<"$out"'
out="$(PATH="$TMP/seed/c3/bin:$REAL_PATH" seed_run c3 '1 * * * * CCC_NODE="node-alpha" /x' SEED_OPT_NODE=node-gamma CCC_NODE=node-beta)"
ok "--node wins over CCC_NODE and crontab (#2541)" '[ "$(seed_val c3)" = node-gamma ]'
out="$(PATH="$TMP/seed/c4/bin:$REAL_PATH" seed_run c4 '1 * * * * CCC_NODE="node-alpha" /x' CCC_NODE=node-beta)"
ok "CCC_NODE wins over crontab (#2541)" '[ "$(seed_val c4)" = node-beta ]'
out="$(PATH="$TMP/seed/c5/bin:$REAL_PATH" seed_run c5 '1 * * * * CCC_NODE="node-alpha" /x' CCC_NODE=node-beta)"
printf 'operator-choice\n' > "$TMP/seed/c5/state/node.txt"
out="$(PATH="$TMP/seed/c5/bin:$REAL_PATH" env CCC_NODE=node-beta bash -c '
  CLAUDE_DIR="$1"; DRY=0; OPT_NODE=""; note() { :; }; source /dev/stdin <<<"$2"; seed_node_txt' _ "$TMP/seed/c5" "$seed_fn" 2>&1)"
ok "an existing node.txt is never rewritten (#2541)" '[ "$(seed_val c5)" = operator-choice ]'
out="$(PATH="$TMP/seed/c6/bin:$REAL_PATH" seed_run c6 -NONE- CCC_NODE="노드")"
ok "non-slug identity is skipped, not guessed (#2541)" \
  '[ ! -e "$TMP/seed/c6/state/node.txt" ] && grep -q "is not a node slug" <<<"$out"'
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(PATH="$TMP/seed/c7/bin:$REAL_PATH" seed_run c7 '1 * * * * CCC_NODE="node-alpha" /x' SEED_DRY=1)"
ok "--dry-run reports the seed without writing (#2541)" \
  '[ ! -e "$TMP/seed/c7/state/node.txt" ] && grep -q "\[dry-run\] seed .* = node-alpha" <<<"$out"'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
