#!/usr/bin/env bash
# Tests for ccc doctor — diagnostic-only harness drift classification.
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# ccc_hook_tree_files — the canonical deployable-hook walk shared with setup.sh.
# shellcheck source=scripts/lib/harness-paths.sh
. "$ROOT/scripts/lib/harness-paths.sh"
DOCTOR="$ROOT/scripts/ccc-doctor.sh"
pass=0; fail=0
# Hermetic default: provider-specific cases below opt in per invocation. A live
# bridge shell may export these and must not turn every generic fixture into a
# provider or extractor-readiness probe. The standalone doctor fixtures model
# harness drift only; extractor readiness has isolated Python verdict tests.
unset CCC_AGENT_PROVIDER CCC_CODEX_CLI_PATH CCC_CODEX_READINESS_TIMEOUT
unset CCC_DOCTOR_CLAUDE_BIN CCC_DOCTOR_DOCKER_BIN CCC_DOCTOR_RUNNER_CLI_PROBE
export CCC_MEMORY_DISTILL_PROVIDER=off
# A worker node's real /etc/default/a2a-hermes-worker (and its claude/docker)
# must not leak into generic fixtures; the CLI floor cases opt in below.
export CCC_DOCTOR_WORKER_ENV_FILE=/nonexistent/ccc-doctor-test/a2a-hermes-worker
# The DNS rows (#2207) read the host's /etc/resolv.conf and resolve a public
# name; generic fixtures must not depend on this host's network. The #2207
# cases below opt in with explicit seams.
export CCC_DOCTOR_TAILSCALE_STATE=/nonexistent/ccc-doctor-test/tailscaled.state
export CCC_DOCTOR_DNS_PROBE_HOST=
# Some hardened runners mount /tmp noexec; the doctor must execute fixture CLIs.
TMP_BASE="${TMPDIR:-$(dirname "$ROOT")}"; mkdir -p "$TMP_BASE"
TMP="$(mktemp -d "$TMP_BASE/ccc-doctor-test.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }

# Apply setup.sh's canonical-path rewrite to a fixture's installed hook and
# output-style trees, through the same module setup.sh and doctor both use.
# Scoped to the trees doctor compares file-for-file; settings.json has its own
# JSON-semantic checks and is left as the templates produced it.
rewrite_installed() { # <fixture-dir>
  local dir="$1" f
  while IFS= read -r -d '' f; do
    python3 "$ROOT/scripts/lib/canonical_paths.py" "$f" \
      "/opt/ccc-node" "$dir/repo" "/root/.claude" "$dir/home/.claude"
  done < <(find "$dir/home/.claude/hooks" "$dir/home/.claude/output-styles" -type f -print0)
}

make_fixture() { # <name> <mode:standalone|plugin>
  local name="$1" mode="$2" dir
  dir="$TMP/$name"
  mkdir -p "$dir/repo/claude/hooks" "$dir/repo/claude/output-styles" "$dir/repo/bridge" \
           "$dir/home/.claude/hooks" "$dir/home/.claude/output-styles"
  cp "$ROOT/claude/settings.base.json" "$dir/repo/claude/settings.base.json"
  cp "$ROOT/claude/settings.local.template.json" "$dir/repo/claude/settings.local.template.json"
  cp "$ROOT/claude/hooks/enforcement-overlay.json" "$dir/repo/claude/hooks/enforcement-overlay.json"
  cp "$ROOT/claude/hooks/hooks.json" "$dir/repo/claude/hooks/hooks.json"
  cp "$ROOT/bridge/runtime_config_check.py" "$dir/repo/bridge/runtime_config_check.py"
  # Deploy the whole hook tree into both sides the way setup.sh does — via the
  # shared walk, not a hand-kept list. The list this replaced named the same 8
  # hooks doctor used to watch, so as hooks were added the fixture drifted with
  # it and a "healthy node" fixture silently stopped resembling a real install.
  while IFS= read -r _rel; do
    [ -n "$_rel" ] || continue
    mkdir -p "$dir/repo/claude/hooks/$(dirname "$_rel")" "$dir/home/.claude/hooks/$(dirname "$_rel")"
    cp "$ROOT/claude/hooks/$_rel" "$dir/repo/claude/hooks/$_rel"
    cp "$ROOT/claude/hooks/$_rel" "$dir/home/.claude/hooks/$_rel"
  done < <(ccc_hook_tree_files "$ROOT")
  cp "$ROOT/claude/output-styles/ccc-report.md" "$dir/repo/claude/output-styles/ccc-report.md"
  cp "$ROOT/claude/output-styles/ccc-report.md" "$dir/home/.claude/output-styles/ccc-report.md"
  # Mirror setup.sh's canonical-path rewrite on the INSTALLED side. Every fixture
  # is a non-canonical install (repo and harness dir live under $TMP), so without
  # this the fixture models an install no node actually has: templates carrying
  # /opt/ccc-node copied in verbatim. Doctor treats such a file as drifted, which
  # is exactly right — the phantom-drift fleet sweep (2026-07-30) came from doctor
  # NOT knowing about this rewrite, and the fixture must exercise the rewritten
  # comparison path rather than only the byte-exact one.
  rewrite_installed "$dir"
  printf '#!/usr/bin/env bash\n[ "$1" = "--status" ] || [ "$3" = "--status" ] || true\necho "🟢 Bot status: available"\n' > "$dir/repo/bridge/start.sh"
  chmod +x "$dir/repo/bridge/start.sh"
  if [ "$mode" = standalone ]; then
    jq -s '.[0] as $b | .[1] as $o | $b | .hooks = ($b.hooks + $o.hooks)' \
      "$ROOT/claude/settings.base.json" "$ROOT/claude/hooks/enforcement-overlay.json" > "$dir/home/.claude/settings.json"
  else
    cp "$ROOT/claude/settings.base.json" "$dir/home/.claude/settings.json"
  fi
  # A configured node has a seeded node-local approvals file (from the template).
  cp "$ROOT/claude/settings.local.template.json" "$dir/home/.claude/settings.local.json"
  printf '%s\n' "$dir"
}

run_doctor() { # <fixture-dir> [args...]
  local dir="$1"; shift
  (
    unset CLAUDE_PROCESS_TIMEOUT CCC_DELEGATED_TASK_STALL_SECONDS
    CCC_DOCTOR_REPO_DIR="$dir/repo" CCC_DOCTOR_CLAUDE_DIR="$dir/home/.claude" \
      CCC_DOCTOR_BRIDGE_PROJECT_ROOT="$dir/home" bash "$DOCTOR" "$@"
  )
}

make_fake_codex() { # <fixture-dir>
  local dir="$1"
  mkdir -p "$dir/bin"
  cat > "$dir/bin/codex" <<'EOF'
#!/usr/bin/env bash
case "${FAKE_CODEX_MODE:-authenticated}:$*" in
  timeout:*) sleep 2; exit 0 ;;
  authenticated:--version) printf 'codex-cli 1.2.3\n' ;;
  authenticated:app-server\ --help) printf 'Usage: codex app-server [OPTIONS]\n' ;;
  authenticated:login\ status) printf 'Logged in using ChatGPT\n' ;;
  unauthenticated:--version) printf 'codex-cli 1.2.3\n' ;;
  unauthenticated:app-server\ --help) printf 'Usage: codex app-server [OPTIONS]\n' ;;
  unauthenticated:login\ status)
    printf 'Not logged in: SENSITIVE_AUTH_MARKER account@example.invalid {"access_token":"SENSITIVE_TOKEN_MARKER"}\n' >&2
    exit 1
    ;;
  malformed:--version) printf 'codex-cli 1.2.3\n' ;;
  malformed:app-server\ --help) printf 'unexpected output\n' ;;
  *) exit 2 ;;
esac
EOF
  chmod +x "$dir/bin/codex"
}

# Provision the repo-shipped managed Codex skills into a fixture (#647) so the
# doctor's managed-skill diagnostics see a fully set-up Codex node.
# Install the commands/skills trees the way setup.sh does, then apply the same
# canonical-path rewrite. Doctor compares these file-for-file (#1037), so a
# fixture whose repo carries them but whose ~/.claude does not is genuinely
# drifted — same reasoning as the hook-tree walk above: the fixture must
# resemble a real install, not a partial one.
#
# The agents tree needs no counterpart: every repo agent is a2a-*, which is
# role-gated, and a fixture has neither CCC_A2A_ROLE nor an a2a-role marker, so
# doctor correctly expects none.
install_managed_trees() { # <fixture-dir>
  local dir="$1" skill_root skill f
  if [ -f "$dir/repo/claude/headless.sh" ]; then
    cp "$dir/repo/claude/headless.sh" "$dir/home/.claude/headless.sh"
    python3 "$ROOT/scripts/lib/canonical_paths.py" "$dir/home/.claude/headless.sh" \
      "/opt/ccc-node" "$dir/repo" "/root/.claude" "$dir/home/.claude"
  fi
  if [ -d "$dir/repo/claude/commands" ]; then
    mkdir -p "$dir/home/.claude/commands"
    cp "$dir/repo/claude/commands/"*.md "$dir/home/.claude/commands/" 2>/dev/null || true
  fi
  # Node-agnostic sub-agents are installed on every node (setup.sh); only the
  # a2a-* worker roster is role-gated. Mirror that, or a provisioned fixture
  # reports the first plain agent (web-reader, #2892) as missing.
  if [ -d "$dir/repo/claude/agents" ]; then
    mkdir -p "$dir/home/.claude/agents"
    for f in "$dir/repo/claude/agents/"*.md; do
      [ -f "$f" ] || continue
      case "$(basename "$f")" in a2a-*) ;; *) cp "$f" "$dir/home/.claude/agents/" ;; esac
    done
  fi
  skill_root="$dir/repo/skills"
  mkdir -p "$dir/home/.claude/skills"
  for skill in "$skill_root"/*/; do
    [ -d "$skill" ] || continue
    rm -rf "$dir/home/.claude/skills/$(basename "$skill")"
    cp -r "$skill" "$dir/home/.claude/skills/$(basename "$skill")"
  done
  for f in "$dir/home/.claude/commands" "$dir/home/.claude/skills"; do
    [ -d "$f" ] || continue
    while IFS= read -r -d '' _target; do
      python3 "$ROOT/scripts/lib/canonical_paths.py" "$_target" \
        "/opt/ccc-node" "$dir/repo" "/root/.claude" "$dir/home/.claude"
    done < <(find "$f" -type f -print0)
  done
}

provision_codex_skills() { # <fixture-dir>
  local dir="$1"
  mkdir -p "$dir/repo/scripts"
  # CODEX_HOME must be owner-only 0700 (managed-skill safety contract).
  mkdir -p "$dir/home/.codex"; chmod 700 "$dir/home/.codex"
  # The compatibility catalog classifies the full claude/ + skills/ + codex/ asset roots,
  # so the provisioner needs them present to validate; overlay the real trees.
  cp -r "$ROOT/claude/." "$dir/repo/claude/"
  cp -r "$ROOT/skills" "$dir/repo/skills"
  cp -r "$ROOT/codex" "$dir/repo/codex"
  cp "$ROOT/scripts/ccc_codex_skills.py" "$dir/repo/scripts/ccc_codex_skills.py"
  python3 "$dir/repo/scripts/ccc_codex_skills.py" apply \
    --repo-root "$dir/repo" --codex-home "$dir/home/.codex" >/dev/null
  # The overlay above gave this fixture's repo the full claude/ + skills/ trees,
  # so the installed side must carry them too or doctor reports real drift.
  install_managed_trees "$dir"
}

# Hermetic empty CODEX_HOME default so Codex managed-skill diagnostics never
# read the runner's real ~/.codex. Provisioned fixtures override it.
export CODEX_HOME="$TMP/codex-empty-home"
mkdir -p "$TMP/codex-empty-home"; chmod 700 "$TMP/codex-empty-home"

clean="$(make_fixture clean standalone)"
out="$(run_doctor "$clean")"; rc=$?
ok "clean standalone exits 0" '[ "$rc" = 0 ]'
ok "clean output reports 정상" 'grep -q "정상" <<<"$out"'
ok "clean output reports standalone mode" 'grep -q "mode.*standalone" <<<"$out"'
ok "clean output reports harness version" 'grep -q "harness version" <<<"$out"'

# --- continuation state and opt-in visibility (#1113 follow-up) ---------------
ct="$(make_fixture continuation-state standalone)"
mkdir -p "$ct/home/.telegram_bot/continuation"
chmod 775 "$ct/home/.telegram_bot/continuation"
out="$(CCC_CONTINUATION_ENABLED=true run_doctor "$ct")"; rc=$?
ok "continuation rejects a group-writable state directory under umask 0002" \
  '[ "$rc" != 0 ] && grep -q "수동필요.*continuation state.*configured=enabled.*unsafe-mode-0775" <<<"$out"'

chmod 700 "$ct/home/.telegram_bot/continuation"
out="$(CCC_CONTINUATION_ENABLED=true run_doctor "$ct")"; rc=$?
ok "continuation reports an enabled owner-only state directory" \
  '[ "$rc" = 0 ] && grep -q "정상.*continuation state.*configured=enabled.*private-0700" <<<"$out"'

# 2026-09-15 fleet default-on rollout: with no explicit env anywhere, the old
# opt-in code reported "disabled (opt-in)"; the default-on code must classify
# the same state as enabled — via the unit environment when present (nodes
# running the bridge) or "enabled (default)" when no unit is involved (CI).
out="$(run_doctor "$ct")"; rc=$?
ok "continuation with unset env is not classified disabled" \
  '[ "$rc" = 0 ] && grep -q "정상.*continuation state.*configured=enabled.*private-0700" <<<"$out"'

# 2026-08-03 dungae regression: a legacy one-hour process timeout combined
# with the new two-hour delegated-task default crash-looped the bridge, while
# doctor called the status merely "readable" and offered no repair boundary.
legacy_timeout="$(make_fixture legacy-timeout standalone)"
printf '%s\n' 'CLAUDE_PROCESS_TIMEOUT=3600' > "$legacy_timeout/repo/bridge/.env"
out="$(run_doctor "$legacy_timeout" 2>&1)"; rc=$?
ok "timeout invariant makes doctor fail closed" '[ "$rc" = 1 ]'
ok "timeout invariant is classified manual without values" \
  'grep -q "bridge runtime config.*delegated-task-stall-not-lower-than-process-timeout" <<<"$out" && grep -q "수동필요" <<<"$out"'
out="$(run_doctor "$legacy_timeout" --fix 2>&1)"; rc=$?
ok "doctor refuses to auto-edit operator bridge env" \
  '[ "$rc" = 1 ] && grep -q "manual items present" <<<"$out"'

# Phantom-drift regression (2026-07-30 fleet sweep). Five correctly installed
# nodes — yukson, gwakga, gongmyoung, gongyung, daegyo — reported 교정가능 for
# hooks/distill.sh and hooks/lifecycle-feed.sh purely because their checkout is
# not /opt/ccc-node, so the installed copies legitimately differ from the
# templates. Doctor must compare through setup.sh's rewrite, and must say that it
# did rather than applying it invisibly.
canon="$(make_fixture canonical standalone)"
out="$(run_doctor "$canon")"; rc=$?
ok "non-canonical install reports no drift for templates carrying canonical paths" \
  '[ "$rc" = 0 ] && ! grep -qE "교정가능.*(lifecycle-feed|distill)\.sh" <<<"$out"'
ok "report names the canonical path rewrite it compared through" \
  'grep -q "canonical path rewrite" <<<"$out" && grep -Fq "/opt/ccc-node -> $canon/repo" <<<"$out"'
ok "installed hook keeps this node's real checkout path" \
  'grep -Fq "$canon/repo/bridge/venv/bin/python" "$canon/home/.claude/hooks/lifecycle-feed.sh"'

# ...and the rewrite must not blind doctor to real drift in the same files.
real_drift="$(make_fixture real-drift standalone)"
printf '# unreviewed local edit\n' >> "$real_drift/home/.claude/hooks/lifecycle-feed.sh"
out="$(run_doctor "$real_drift")"; rc=$?
ok "real drift in a rewritten hook is still caught" \
  '[ "$rc" = 1 ] && grep -q "교정가능.*lifecycle-feed.sh" <<<"$out"'

plugin="$(make_fixture plugin plugin)"
out="$(run_doctor "$plugin")"; rc=$?
ok "plugin base-only settings exits 0" '[ "$rc" = 0 ]'
ok "plugin output reports plugin mode" 'grep -q "mode.*plugin" <<<"$out"'
ok "plugin mode does not require portable hooks in settings.json" '! grep -q "PreToolUse.*교정가능" <<<"$out"'

drift="$(make_fixture drift standalone)"
rm -f "$drift/home/.claude/hooks/statusline.sh"
out="$(run_doctor "$drift")"; rc=$?
ok "missing installed hook exits 1" '[ "$rc" = 1 ]'
ok "missing installed hook classified fixable" 'grep -q "교정가능.*statusline.sh" <<<"$out"'

repair="$(make_fixture repair standalone)"
jq '.outputStyle="plain" | .statusLine.command="bad-statusline" | del(.hooks.PostCompact)' \
  "$repair/home/.claude/settings.json" > "$repair/home/.claude/settings.json.tmp"
mv "$repair/home/.claude/settings.json.tmp" "$repair/home/.claude/settings.json"
before="$(find "$repair" -type f -printf '%P %s %T@\n' | sort)"
out="$(run_doctor "$repair" --fix 2>&1)"; rc=$?
after="$(find "$repair" -type f -printf '%P %s %T@\n' | sort)"
ok "--fix defaults to dry-run plan" '[ "$rc" = 1 ] && grep -q "dry-run" <<<"$out" && grep -q "would repair settings.json" <<<"$out"'
ok "--fix dry-run made no filesystem changes" '[ "$before" = "$after" ]'

backup_fail="$(make_fixture backup-fail standalone)"
jq '.outputStyle="plain"' "$backup_fail/home/.claude/settings.json" > "$backup_fail/home/.claude/settings.json.tmp"
mv "$backup_fail/home/.claude/settings.json.tmp" "$backup_fail/home/.claude/settings.json"
mkdir -p "$backup_fail/bin"
cat > "$backup_fail/bin/tar" <<'EOF'
#!/usr/bin/env bash
case "$1" in
  -czf) printf 'not a tar archive\n' > "$2"; exit 0 ;;
  -tzf) exit 1 ;;
esac
exec /usr/bin/tar "$@"
EOF
chmod +x "$backup_fail/bin/tar"
settings_before="$(cat "$backup_fail/home/.claude/settings.json")"
out="$(PATH="$backup_fail/bin:$PATH" CCC_DOCTOR_REPO_DIR="$backup_fail/repo" CCC_DOCTOR_CLAUDE_DIR="$backup_fail/home/.claude" bash "$DOCTOR" --fix --apply 2>&1)"; rc=$?
settings_after="$(cat "$backup_fail/home/.claude/settings.json")"
ok "--fix --apply fails closed when backup tar validation fails" '[ "$rc" = 1 ] && grep -q "failed to create valid settings backup" <<<"$out" && [ "$settings_before" = "$settings_after" ]'

# --- #1481: every subprocess is bounded; --fix writes are atomic -------------
# A hung `git describe` (stale index lock, credential helper waiting on a tty)
# used to hang the whole diagnosis, and doctor runs under cron/self-update where
# nothing kills it. The shim exec's into sleep so the killed child IS the sleeper
# (no orphaned grandchild holding the stdout pipe open past the bound).
hang="$(make_fixture hang standalone)"
mkdir -p "$hang/bin"
printf '#!/usr/bin/env bash\nexec sleep 20\n' > "$hang/bin/git"
chmod +x "$hang/bin/git"
hang_start="$(date +%s)"
out="$(PATH="$hang/bin:$PATH" CCC_DOCTOR_SUBPROCESS_TIMEOUT=0.3 run_doctor "$hang" 2>&1)"; rc=$?
hang_elapsed=$(( $(date +%s) - hang_start ))
ok "hung git describe is bounded, not a hang" '[ "$hang_elapsed" -lt 10 ]'
ok "bounded git describe reports a timeout diagnostic, exit code unchanged" \
  '[ "$rc" = 0 ] && grep -q "harness version: .unknown (timed out)." <<<"$out" && grep -q "git describe timed out after 0.3s" <<<"$out"'

# The same bound covers the backup tar under --fix --apply: a timeout is a
# failed backup, so the repair fails closed and settings.json is untouched.
tar_hang="$(make_fixture tar-hang standalone)"
jq '.outputStyle="plain"' "$tar_hang/home/.claude/settings.json" > "$tar_hang/home/.claude/settings.json.tmp"
mv "$tar_hang/home/.claude/settings.json.tmp" "$tar_hang/home/.claude/settings.json"
mkdir -p "$tar_hang/bin"
printf '#!/usr/bin/env bash\nexec sleep 20\n' > "$tar_hang/bin/tar"
chmod +x "$tar_hang/bin/tar"
settings_before="$(cat "$tar_hang/home/.claude/settings.json")"
hang_start="$(date +%s)"
out="$(PATH="$tar_hang/bin:$PATH" CCC_DOCTOR_SUBPROCESS_TIMEOUT=0.3 CCC_DOCTOR_REPO_DIR="$tar_hang/repo" CCC_DOCTOR_CLAUDE_DIR="$tar_hang/home/.claude" bash "$DOCTOR" --fix --apply 2>&1)"; rc=$?
# shellcheck disable=SC2034  # hang_elapsed is read via eval inside ok()
hang_elapsed=$(( $(date +%s) - hang_start ))
settings_after="$(cat "$tar_hang/home/.claude/settings.json")"
ok "hung backup tar is bounded and --fix --apply fails closed" \
  '[ "$hang_elapsed" -lt 10 ] && [ "$rc" = 1 ] && grep -q "tar -czf timed out after 0.3s" <<<"$out" && grep -q "failed to create valid settings backup" <<<"$out" && [ "$settings_before" = "$settings_after" ]'
ok "subprocess timeout override below the floor is clamped, not rejected" \
  '[ "$(CCC_DOCTOR_SUBPROCESS_TIMEOUT=0 python3 -c "import sys; sys.path.insert(0, \"$ROOT/scripts\"); import ccc_doctor as m; print(m.subprocess_timeout())")" = "0.1" ]'
ok "unparseable subprocess timeout override falls back to the default" \
  '[ "$(CCC_DOCTOR_SUBPROCESS_TIMEOUT=abc python3 -c "import sys; sys.path.insert(0, \"$ROOT/scripts\"); import ccc_doctor as m; print(m.subprocess_timeout())")" = "30.0" ]'

# settings.json is rewritten atomically (temp + rename in ~/.claude) and keeps
# the live file's mode, so a reader never sees a truncated file and an
# owner-only settings.json never flips to the umask default.
chmod 600 "$repair/home/.claude/settings.json"
out="$(run_doctor "$repair" --fix --apply 2>&1)"; rc=$?
ok "--fix --apply repairs drift" '[ "$rc" = 0 ]'
ok "--fix --apply leaves no settings temp file behind" \
  '! grep -q . <<<"$(find "$repair/home/.claude" -maxdepth 1 -name ".settings.json.*")"'
ok "--fix --apply keeps settings.json mode and valid JSON" \
  '[ "$(stat -c %a "$repair/home/.claude/settings.json")" = 600 ] && jq -e . "$repair/home/.claude/settings.json" >/dev/null'
ok "--fix --apply restores outputStyle" 'jq -e ".outputStyle == \"ccc-report\"" "$repair/home/.claude/settings.json" >/dev/null'
ok "--fix --apply restores statusLine" 'jq -e ".statusLine.command | contains(\"statusline.sh\")" "$repair/home/.claude/settings.json" >/dev/null'
ok "--fix --apply restores PostCompact hook" 'jq -e ".hooks.PostCompact" "$repair/home/.claude/settings.json" >/dev/null'
ok "--fix --apply creates backup tar" 'grep -q . <<<"$(find "$repair/home/.claude/backups" -name "ccc-doctor-*.tar.gz")"'
backup_count_before="$(find "$repair/home/.claude/backups" -name "ccc-doctor-*.tar.gz" | wc -l)"
out="$(run_doctor "$repair" --fix --apply 2>&1)"; rc=$?
backup_count_after="$(find "$repair/home/.claude/backups" -name "ccc-doctor-*.tar.gz" | wc -l)"
ok "--fix --apply is idempotent" '[ "$rc" = 0 ] && [ "$backup_count_before" = "$backup_count_after" ] && grep -q "no repairs needed" <<<"$out"'

before="$(find "$repair" -type f -printf '%P %s %T@\n' | sort)"
out="$(run_doctor "$repair" --rollback 2>&1)"; rc=$?
after="$(find "$repair" -type f -printf '%P %s %T@\n' | sort)"
ok "--rollback defaults to dry-run" '[ "$rc" = 1 ] && grep -q "dry-run" <<<"$out" && grep -q "would restore settings.json" <<<"$out"'
ok "--rollback dry-run made no filesystem changes" '[ "$before" = "$after" ]'

out="$(run_doctor "$repair" --rollback --apply 2>&1)"; rc=$?
ok "--rollback --apply restores previous settings" '[ "$rc" = 0 ]'
ok "--rollback --apply restores previous outputStyle drift" 'jq -e ".outputStyle == \"plain\"" "$repair/home/.claude/settings.json" >/dev/null'
ok "--rollback --apply restores previous statusLine drift" 'jq -e ".statusLine.command == \"bad-statusline\"" "$repair/home/.claude/settings.json" >/dev/null'
ok "--rollback --apply restores missing PostCompact" 'jq -e "has(\"hooks\") and (.hooks | has(\"PostCompact\") | not)" "$repair/home/.claude/settings.json" >/dev/null'
ok "--rollback --apply creates pre-rollback backup" 'grep -q . <<<"$(find "$repair/home/.claude/backups" -name "ccc-doctor-pre-rollback-*.tar.gz")"'

rollback_backup_fail="$(make_fixture rollback-backup-fail standalone)"
jq '.outputStyle="plain"' "$rollback_backup_fail/home/.claude/settings.json" > "$rollback_backup_fail/home/.claude/settings.json.tmp"
mv "$rollback_backup_fail/home/.claude/settings.json.tmp" "$rollback_backup_fail/home/.claude/settings.json"
out="$(run_doctor "$rollback_backup_fail" --fix --apply 2>&1)"; rc=$?
mkdir -p "$rollback_backup_fail/bin"
cat > "$rollback_backup_fail/bin/tar" <<'EOF'
#!/usr/bin/env bash
case "$1:$2" in
  -czf:*ccc-doctor-pre-rollback-*) exit 1 ;;
esac
exec /usr/bin/tar "$@"
EOF
chmod +x "$rollback_backup_fail/bin/tar"
# shellcheck disable=SC2034  # settings_before is read via eval inside ok()
settings_before="$(cat "$rollback_backup_fail/home/.claude/settings.json")"
out="$(PATH="$rollback_backup_fail/bin:$PATH" CCC_DOCTOR_REPO_DIR="$rollback_backup_fail/repo" CCC_DOCTOR_CLAUDE_DIR="$rollback_backup_fail/home/.claude" bash "$DOCTOR" --rollback --apply 2>&1)"; rc=$?
# shellcheck disable=SC2034  # settings_after is read via eval inside ok()
settings_after="$(cat "$rollback_backup_fail/home/.claude/settings.json")"
ok "--rollback --apply refuses to overwrite settings when its recovery backup fails" \
  '[ "$rc" = 1 ] && grep -q "failed to create valid pre-rollback settings backup" <<<"$out" && [ "$settings_before" = "$settings_after" ]'

nobackup="$(make_fixture nobackup standalone)"
out="$(run_doctor "$nobackup" --rollback --apply 2>&1)"; rc=$?
ok "--rollback --apply fails closed without backup" '[ "$rc" = 1 ] && grep -q "no rollback backup found" <<<"$out"'

files="$(make_fixture files standalone)"
rm -f "$files/home/.claude/hooks/statusline.sh"
printf 'drifted output style\n' > "$files/home/.claude/output-styles/ccc-report.md"
before="$(find "$files" -type f -printf '%P %s %T@\n' | sort)"
out="$(run_doctor "$files" --fix --scope=files 2>&1)"; rc=$?
after="$(find "$files" -type f -printf '%P %s %T@\n' | sort)"
ok "--fix --scope=files is dry-run" '[ "$rc" = 1 ] && grep -q "dry-run: would reinstall scoped files" <<<"$out" && [ "$before" = "$after" ]'

out="$(run_doctor "$files" --fix --apply --scope=files 2>&1)"; rc=$?
ok "--fix --apply --scope=files repairs allowlisted files" '[ "$rc" = 0 ] && grep -q "applied scoped file repair" <<<"$out"'
ok "file repair restores missing hook" 'cmp -s "$ROOT/claude/hooks/statusline.sh" "$files/home/.claude/hooks/statusline.sh"'
ok "file repair restores output style drift" 'cmp -s "$ROOT/claude/output-styles/ccc-report.md" "$files/home/.claude/output-styles/ccc-report.md"'
# #1481: hook reinstall is atomic too — no temp residue, source mode carried over.
# The mode source is the doctor's actual repair source, CCC_DOCTOR_REPO_DIR
# (the fixture's repo tree) — not $ROOT. make_fixture's plain `cp` applies the
# running umask, so under a restrictive umask the repo-side copy's mode
# legitimately differs from $ROOT's checkout mode and comparing against $ROOT
# made this test fail on any node whose checkout predates that umask (#2021).
# The repaired file must carry exactly the mode of the tree installed from.
ok "file repair leaves no temp file behind" \
  '! grep -q . <<<"$(find "$files/home/.claude/hooks" "$files/home/.claude/output-styles" -name ".*.tmp")"'
ok "file repair keeps the repo hook mode" \
  '[ "$(stat -c %a "$files/home/.claude/hooks/statusline.sh")" = "$(stat -c %a "$files/repo/claude/hooks/statusline.sh")" ]'
ok "file repair creates scoped backup tar" 'grep -q . <<<"$(find "$files/home/.claude/backups" -name "ccc-doctor-files-*.tar.gz")"'
# shellcheck disable=SC2034  # backup_count_before is read via eval inside ok()
backup_count_before="$(find "$files/home/.claude/backups" -name "ccc-doctor-files-*.tar.gz" | wc -l)"
out="$(run_doctor "$files" --fix --apply --scope=files 2>&1)"; rc=$?
# shellcheck disable=SC2034  # backup_count_after is read via eval inside ok()
backup_count_after="$(find "$files/home/.claude/backups" -name "ccc-doctor-files-*.tar.gz" | wc -l)"
ok "file repair is idempotent" '[ "$rc" = 0 ] && [ "$backup_count_before" = "$backup_count_after" ] && grep -q "no repairs needed" <<<"$out"'

file_backup_fail="$(make_fixture file-backup-fail standalone)"
printf 'drifted output style\n' > "$file_backup_fail/home/.claude/output-styles/ccc-report.md"
mkdir -p "$file_backup_fail/bin"
cat > "$file_backup_fail/bin/tar" <<'EOF'
#!/usr/bin/env bash
case "$1" in
  -czf) printf 'not a tar archive\n' > "$2"; exit 0 ;;
  -tzf) exit 1 ;;
esac
exec /usr/bin/tar "$@"
EOF
chmod +x "$file_backup_fail/bin/tar"
# shellcheck disable=SC2034  # file_before is read via eval inside ok()
file_before="$(cat "$file_backup_fail/home/.claude/output-styles/ccc-report.md")"
out="$(PATH="$file_backup_fail/bin:$PATH" CCC_DOCTOR_REPO_DIR="$file_backup_fail/repo" CCC_DOCTOR_CLAUDE_DIR="$file_backup_fail/home/.claude" bash "$DOCTOR" --fix --apply --scope=files 2>&1)"; rc=$?
# shellcheck disable=SC2034  # file_after is read via eval inside ok()
file_after="$(cat "$file_backup_fail/home/.claude/output-styles/ccc-report.md")"
ok "file repair fails closed when its backup tar is invalid" \
  '[ "$rc" = 1 ] && grep -q "failed to create valid scoped file-repair backup" <<<"$out" && [ "$file_before" = "$file_after" ]'

# Repair must reinstall the way setup.sh installs. A plain copyfile restores the
# canonical template, pointing the hook at /opt/ccc-node — a path that does not
# exist on a /root/ccc-node or Termux node — so doctor's own printed action would
# break the node it just diagnosed.
rewrite_repair="$(make_fixture rewrite-repair standalone)"
printf 'clobbered\n' > "$rewrite_repair/home/.claude/hooks/lifecycle-feed.sh"
out="$(run_doctor "$rewrite_repair" --fix --apply --scope=files 2>&1)"; rc=$?
ok "file repair reinstalls with the canonical-path rewrite applied" \
  '[ "$rc" = 0 ] && grep -Fq "$rewrite_repair/repo/bridge/venv/bin/python" "$rewrite_repair/home/.claude/hooks/lifecycle-feed.sh"'
ok "repaired hook carries no unrewritten canonical checkout path" \
  '! grep -Fq "/opt/ccc-node/bridge/venv/bin/python" "$rewrite_repair/home/.claude/hooks/lifecycle-feed.sh"'
out="$(run_doctor "$rewrite_repair")"; rc=$?
ok "repaired rewritten hook is clean on the next run" \
  '[ "$rc" = 0 ] && grep -q "교정가능: 0" <<<"$out"'

symlink="$(make_fixture symlink standalone)"
rm -f "$symlink/home/.claude/hooks/statusline.sh"
ln -s /tmp/ccc-doctor-symlink-target "$symlink/home/.claude/hooks/statusline.sh"
before="$(find "$symlink" -type f,l -printf '%P %s %T@ %l\n' | sort)"
out="$(run_doctor "$symlink" --fix --apply --scope=files 2>&1)"; rc=$?
after="$(find "$symlink" -type f,l -printf '%P %s %T@ %l\n' | sort)"
ok "file repair refuses destination symlink" '[ "$rc" = 1 ] && grep -q "destination symlink refused" <<<"$out" && [ "$before" = "$after" ]'

plugin_repair="$(make_fixture plugin-repair plugin)"
rm -f "$plugin_repair/home/.claude/hooks/statusline.sh"
out="$(run_doctor "$plugin_repair" --fix --apply --scope=files 2>&1)"; rc=$?
ok "file repair refuses plugin mode" '[ "$rc" = 1 ] && grep -q "double-firing" <<<"$out"'

manual="$(make_fixture manual standalone)"
printf '{not-json}\n' > "$manual/home/.claude/settings.json"
before="$(find "$manual" -type f -printf '%P %s %T@\n' | sort)"
out="$(run_doctor "$manual" --fix --apply 2>&1)"; rc=$?
after="$(find "$manual" -type f -printf '%P %s %T@\n' | sort)"
ok "--fix --apply fails closed on manual settings" '[ "$rc" = 1 ] && grep -q "manual items present" <<<"$out" && [ "$before" = "$after" ]'

missing_settings="$(make_fixture missing-settings standalone)"
rm -f "$missing_settings/home/.claude/settings.json"
# shellcheck disable=SC2034  # before is read via eval inside ok()
before="$(find "$missing_settings" -type f -printf '%P %s %T@\n' | sort)"
out="$(run_doctor "$missing_settings" --fix --apply 2>&1)"; rc=$?
# shellcheck disable=SC2034  # after is read via eval inside ok()
after="$(find "$missing_settings" -type f -printf '%P %s %T@\n' | sort)"
ok "missing settings fails closed instead of claiming repairable" '[ "$rc" = 1 ] && grep -q "수동필요.*settings.json.*missing" <<<"$out" && grep -q "install mode cannot be inferred safely" <<<"$out" && [ "$before" = "$after" ]'

# Keep every human-mode Codex failure probe paired with a JSON non-disclosure assertion.
claude_default="$(make_fixture claude-default standalone)"
# shellcheck disable=SC2034  # out_default is read via eval inside ok()
# Same bridge project root as run_doctor, so the only difference between the
# two runs is CCC_AGENT_PROVIDER — not a live bridge's project .env on the host
# running the suite (the #3015 web MCP row reads it).
out_default="$(env -u CCC_AGENT_PROVIDER \
  CCC_DOCTOR_REPO_DIR="$claude_default/repo" \
  CCC_DOCTOR_CLAUDE_DIR="$claude_default/home/.claude" \
  CCC_DOCTOR_BRIDGE_PROJECT_ROOT="$claude_default/home" \
  bash "$DOCTOR")"
# shellcheck disable=SC2034  # rc_default is read via eval inside ok()
rc_default=$?
# shellcheck disable=SC2034  # out_claude is read via eval inside ok()
out_claude="$(CCC_AGENT_PROVIDER=claude run_doctor "$claude_default")"
# shellcheck disable=SC2034  # rc_claude is read via eval inside ok()
rc_claude=$?
ok "explicit Claude provider preserves default behavior" '[ "$rc_default" = 0 ] && [ "$rc_claude" = 0 ] && [ "$out_default" = "$out_claude" ]'
ok "Claude human output reports provider without a Codex probe" 'grep -q "provider.*claude" <<<"$out_claude" && grep -q "readiness.*not-applicable" <<<"$out_claude"'

codex_absent="$(make_fixture codex-absent standalone)"
out="$(CCC_AGENT_PROVIDER=codex CCC_CODEX_CLI_PATH=definitely-not-a-real-codex-command run_doctor "$codex_absent" 2>&1)"; rc=$?
ok "missing Codex binary fails closed" '[ "$rc" = 1 ] && grep -q "Codex executable.*not found" <<<"$out" && ! grep -q "definitely-not-a-real-codex-command" <<<"$out"'
json_fail="$(CCC_AGENT_PROVIDER=codex CCC_CODEX_CLI_PATH=definitely-not-a-real-codex-command run_doctor "$codex_absent" --json 2>&1)"; json_rc=$?
ok "missing Codex binary JSON does not disclose configured command" '[ "$json_rc" = 1 ] && ! grep -q "definitely-not-a-real-codex-command" <<<"$json_fail"'

codex_nonexec="$(make_fixture codex-nonexec standalone)"
printf '#!/usr/bin/env bash\nexit 0\n' > "$codex_nonexec/codex-cli"
chmod 600 "$codex_nonexec/codex-cli"
out="$(CCC_AGENT_PROVIDER=codex CCC_CODEX_CLI_PATH="$codex_nonexec/codex-cli" run_doctor "$codex_nonexec" 2>&1)"; rc=$?
ok "non-executable Codex binary fails closed without path disclosure" '[ "$rc" = 1 ] && grep -q "Codex executable.*not executable" <<<"$out" && ! grep -Fq "$codex_nonexec/codex-cli" <<<"$out"'
json_fail="$(CCC_AGENT_PROVIDER=codex CCC_CODEX_CLI_PATH="$codex_nonexec/codex-cli" run_doctor "$codex_nonexec" --json 2>&1)"; json_rc=$?
ok "non-executable Codex binary JSON does not disclose path" '[ "$json_rc" = 1 ] && ! grep -Fq "$codex_nonexec/codex-cli" <<<"$json_fail"'

codex_timeout="$(make_fixture codex-timeout standalone)"
make_fake_codex "$codex_timeout"
out="$(FAKE_CODEX_MODE=timeout CCC_CODEX_READINESS_TIMEOUT=0.1 CCC_AGENT_PROVIDER=codex CCC_CODEX_CLI_PATH="$codex_timeout/bin/codex" run_doctor "$codex_timeout" 2>&1)"; rc=$?
ok "Codex probe timeout is bounded and fail-closed" '[ "$rc" = 1 ] && grep -q "Codex version probe.*timed out" <<<"$out"'

codex_auth="$(make_fixture codex-auth standalone)"
make_fake_codex "$codex_auth"
provision_codex_skills "$codex_auth"
export CODEX_HOME="$codex_auth/home/.codex"
out="$(FAKE_CODEX_MODE=authenticated CCC_AGENT_PROVIDER=codex CCC_CODEX_CLI_PATH="$codex_auth/bin/codex" run_doctor "$codex_auth")"; rc=$?
ok "authenticated Codex readiness succeeds" '[ "$rc" = 0 ] && grep -q "provider.*codex" <<<"$out" && grep -q "readiness.*ready" <<<"$out" && grep -q "Codex login.*authenticated" <<<"$out"'
ok "provisioned managed Codex skills report up to date" 'grep -q "정상.*managed Codex skills.*up to date" <<<"$out"'
# shellcheck disable=SC2034  # out_unprov is read via eval inside ok()
out_unprov="$(FAKE_CODEX_MODE=authenticated CCC_AGENT_PROVIDER=codex CCC_CODEX_CLI_PATH="$codex_auth/bin/codex" CODEX_HOME="$TMP/codex-empty-home" run_doctor "$codex_auth")"
# shellcheck disable=SC2034  # rc_unprov is read via eval inside ok()
rc_unprov=$?
ok "unprovisioned managed Codex skills are correctable, not a blocker" '[ "$rc_unprov" = 1 ] && grep -q "교정가능.*managed Codex skills.*provision" <<<"$out_unprov" && grep -q "readiness.*ready" <<<"$out_unprov"'

out="$(FAKE_CODEX_MODE=unauthenticated CCC_AGENT_PROVIDER=codex CCC_CODEX_CLI_PATH="$codex_auth/bin/codex" run_doctor "$codex_auth" 2>&1)"; rc=$?
ok "unauthenticated Codex readiness fails closed" '[ "$rc" = 1 ] && grep -q "Codex login.*not authenticated" <<<"$out"'
ok "Codex diagnostics redact command output" '! grep -Eq "SENSITIVE_AUTH_MARKER|SENSITIVE_TOKEN_MARKER|account@example.invalid|access_token" <<<"$out"'
json_fail="$(FAKE_CODEX_MODE=unauthenticated CCC_AGENT_PROVIDER=codex CCC_CODEX_CLI_PATH="$codex_auth/bin/codex" run_doctor "$codex_auth" --json 2>&1)"; json_rc=$?
ok "unauthenticated Codex JSON redacts command output" '[ "$json_rc" = 1 ] && ! grep -Eq "SENSITIVE_AUTH_MARKER|SENSITIVE_TOKEN_MARKER|account@example.invalid|access_token" <<<"$json_fail"'

out="$(FAKE_CODEX_MODE=malformed CCC_AGENT_PROVIDER=codex CCC_CODEX_CLI_PATH="$codex_auth/bin/codex" run_doctor "$codex_auth" 2>&1)"; rc=$?
ok "malformed app-server probe fails closed" '[ "$rc" = 1 ] && grep -q "Codex app-server probe.*malformed output" <<<"$out" && ! grep -q "unexpected output" <<<"$out"'
# shellcheck disable=SC2034  # json_fail is read via eval inside ok()
json_fail="$(FAKE_CODEX_MODE=malformed CCC_AGENT_PROVIDER=codex CCC_CODEX_CLI_PATH="$codex_auth/bin/codex" run_doctor "$codex_auth" --json 2>&1)"
# shellcheck disable=SC2034  # json_rc is read via eval inside ok()
json_rc=$?
ok "malformed app-server JSON does not disclose raw output" '[ "$json_rc" = 1 ] && ! grep -q "unexpected output" <<<"$json_fail"'

# shellcheck disable=SC2034  # json_out is read via eval inside ok()
json_out="$(FAKE_CODEX_MODE=authenticated CCC_AGENT_PROVIDER=codex CCC_CODEX_CLI_PATH="$codex_auth/bin/codex" run_doctor "$codex_auth" --json)"
rc=$?
ok "Codex JSON output is valid and carries additive readiness fields" '[ "$rc" = 0 ] && jq -e '\''(.provider == "codex") and (.readiness == "ready") and (.mode == "standalone") and (.counts["수동필요"] == 0) and ([.rows[].item] | index("Codex login") != null)'\'' <<<"$json_out" >/dev/null'
ok "Codex JSON output does not disclose executable path" '! grep -Fq "$codex_auth/bin/codex" <<<"$json_out"'

# #404: --json stdout must stay strictly machine-parseable. Capture stdout to a
# file (command substitution would strip trailing whitespace and hide the bug)
# and require json.load — not raw_decode recovery — to accept it every time.
strict_json_ok=1
for _ in 1 2 3 4 5; do
  FAKE_CODEX_MODE=authenticated CCC_AGENT_PROVIDER=codex CCC_CODEX_CLI_PATH="$codex_auth/bin/codex" \
    run_doctor "$codex_auth" --json >"$TMP/strict.json" 2>/dev/null
  # shellcheck disable=SC2034  # strict_json_ok is read via eval inside ok()
  python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$TMP/strict.json" || { strict_json_ok=0; break; }
done
ok "Codex --json stdout is strictly json.load-parseable across repeated runs (#404)" '[ "$strict_json_ok" = 1 ]'

# #404: prove the stdout guard captures the intermittent trailing writer. A
# subclassed diagnose leaks to both sys.stdout (stray print) and fd 1 (a
# descriptor-inheriting subprocess/codex grandchild); emit_json_report must keep
# stdout a single JSON document and divert the leaks to stderr.
cat > "$TMP/guard_leak.py" <<'PY'
import os, sys
from pathlib import Path

sys.path.insert(0, str(Path(os.environ["DOCTOR_PY"]).resolve().parent))
import ccc_doctor as mod


class LeakyDoctor(mod.Doctor):
    def diagnose(self):
        print("STRAY_PRINT_LEAK")          # python-level stray stdout write
        sys.stdout.flush()
        os.write(1, b"RAW_FD1_LEAK")        # descriptor-level leak to the real fd 1
        self.add("정상", "synthetic", "ok", "none")


sys.exit(mod.emit_json_report(LeakyDoctor(Path("."), Path("."), "settings")))
PY
DOCTOR_PY="$ROOT/scripts/ccc_doctor.py" python3 "$TMP/guard_leak.py" >"$TMP/guard.out" 2>"$TMP/guard.err"
ok "stdout guard keeps --json stdout pure JSON despite stray fd1/print leaks (#404)" \
  'python3 -c "import json,sys; json.load(open(sys.argv[1]))" "$TMP/guard.out" && ! grep -Eq "STRAY_PRINT_LEAK|RAW_FD1_LEAK" "$TMP/guard.out"'
ok "stdout guard diverts stray diagnostics to stderr (#404)" \
  'grep -q "STRAY_PRINT_LEAK" "$TMP/guard.err" && grep -q "RAW_FD1_LEAK" "$TMP/guard.err"'

# #404: os.write may consume fewer bytes than requested (partial write); the JSON
# document must not be truncated. Cap every os.write to 7 bytes and require the
# full multi-row report to still land on stdout.
cat > "$TMP/shortwrite.py" <<'PY'
import os, sys
from pathlib import Path

sys.path.insert(0, str(Path(os.environ["DOCTOR_PY"]).resolve().parent))
import ccc_doctor as mod


class TinyDoctor(mod.Doctor):
    def harness_version(self):
        return "test-version"

    def diagnose(self):
        for i in range(20):  # encoded JSON far exceeds a single 7-byte write
            self.add("정상", "synthetic-%02d" % i, "ok", "none")


_real_write = os.write
os.write = lambda fd, data: _real_write(fd, bytes(data)[:7])
try:
    rc = mod.emit_json_report(TinyDoctor(Path("."), Path("."), "settings"))
finally:
    os.write = _real_write
sys.exit(rc)
PY
DOCTOR_PY="$ROOT/scripts/ccc_doctor.py" python3 "$TMP/shortwrite.py" >"$TMP/short.out" 2>"$TMP/short.err"
ok "short os.write does not truncate --json stdout (#404)" \
  'python3 -c "import json,sys; obj=json.load(open(sys.argv[1])); sys.exit(0 if len(obj[\"rows\"]) == 20 else 1)" "$TMP/short.out"'

# --- #771: boot ownership is node-type specific ---------------------------
# The check's real property is "whatever restarts the bridge points at the live
# checkout". systemd is only the Linux implementation of that; Termux nodes
# implement it with ~/.termux/boot. Asking a Termux node for a systemd unit
# reported a correctly-booting node as "nothing restarts the bridge on reboot".
cat > "$TMP/nodetype.py" <<'PY_EOF'
import os, sys
from pathlib import Path

sys.path.insert(0, str(Path(os.environ["DOCTOR_PY"]).resolve().parent))
import ccc_doctor as mod

home = Path(os.environ["FAKE_HOME"])
boot = home / ".termux/boot"
boot.mkdir(parents=True, exist_ok=True)
live = f"{home}/ccc-node"


def doctor(running, script_body=None):
    for stale in boot.glob("*.sh"):
        stale.unlink()
    if script_body is not None:
        (boot / "start-telegram-bridge.sh").write_text(script_body)
    d = mod.Doctor(Path(live), home / ".claude", "settings")
    d.check_bridge_boot_path_termux(running)
    return [r for r in d.rows if r.item == "bridge boot path"][0]


agree = doctor(live, f'setsid -f bash "$HOME/ccc-node/bridge/start.sh" --path "$HOME" -d\n')
drift = doctor(live, 'setsid -f bash "/opt/ccc-node/bridge/start.sh" --path "/root" -d\n')
none_ = doctor(live, None)

results = {
    "agree": agree.klass,
    "drift": drift.klass,
    "none": none_.klass,
    "drift_detail": drift.status,
    "none_advice": none_.action,
    "path_arg": mod.Doctor.bridge_home_of(
        "/x/ccc-node/bridge/venv/bin/python -m telegram_bot --path /data/data/com.termux/files/home"
    ),
}
import json
print(json.dumps(results, ensure_ascii=False))
PY_EOF
nodehome="$TMP/nodehome"; mkdir -p "$nodehome"
nout="$(DOCTOR_PY="$ROOT/scripts/ccc_doctor.py" FAKE_HOME="$nodehome" HOME="$nodehome" python3 "$TMP/nodetype.py" 2>"$TMP/nodetype.err")"
ok "termux boot script agreeing with runtime is 정상" '[ -n "$nout" ] && jq -e ".agree == \"정상\"" <<<"$nout" >/dev/null'
ok "termux boot script pointing elsewhere is 수동필요 (same severity as a stale unit)" 'jq -e ".drift == \"수동필요\"" <<<"$nout" >/dev/null'
ok "termux drift names both checkouts" 'jq -e ".drift_detail | contains(\"/opt/ccc-node\")" <<<"$nout" >/dev/null'
ok "no boot script is 경고 with Termux advice, not systemd advice" 'jq -e ".none == \"경고\" and (.none_advice | contains(\".termux/boot\")) and (.none_advice | contains(\"systemd\") | not)" <<<"$nout" >/dev/null'
ok "bridge --path is read from the live process" 'jq -e ".path_arg == \"/data/data/com.termux/files/home\"" <<<"$nout" >/dev/null'

# harness version: a version script that cannot exec must fall through to git
# describe, not report "unknown". On Termux the `#!/usr/bin/env bash` shebang
# is unresolvable (no /usr/bin/env), which is exactly this path.
cat > "$TMP/version.py" <<'PY_EOF'
import os, subprocess, sys
from pathlib import Path

sys.path.insert(0, str(Path(os.environ["DOCTOR_PY"]).resolve().parent))
import ccc_doctor as mod

repo = Path(os.environ["VER_REPO"])
(repo / "scripts").mkdir(parents=True, exist_ok=True)
script = repo / "scripts/ccc-version.sh"
script.write_text("#!/nonexistent/interpreter\necho never\n")
script.chmod(0o755)
subprocess.run(["git", "init", "-q", str(repo)], check=True)
subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x"], check=True)
print(mod.Doctor(repo, repo / ".claude", "settings").harness_version())
PY_EOF
# shellcheck disable=SC2034  # vout is read via eval inside ok()
vout="$(DOCTOR_PY="$ROOT/scripts/ccc_doctor.py" VER_REPO="$TMP/verrepo" python3 "$TMP/version.py" 2>"$TMP/version.err")"
ok "unrunnable version script falls through to git describe, not 'unknown'" '[ -n "$vout" ] && [ "$vout" != "unknown" ]'

# --- #775: repo scripts are invoked through bash, never bare-exec'd -------
# Class defect, not a one-off: every probe that exec'd a repo `.sh` directly
# failed on Termux, where `#!/usr/bin/env bash` has no /usr/bin/env to resolve.
# The failure is silent — the except arm degrades the probe to "unavailable" or
# "unknown" — so it reads as a real finding rather than a broken probe. This
# test drives each probe against a script whose shebang cannot be resolved
# ANYWHERE, so it fails the same way on Linux CI as it did on the phone.
cat > "$TMP/shebang.py" <<'PY_EOF'
import json, os, subprocess, sys
from pathlib import Path

sys.path.insert(0, str(Path(os.environ["DOCTOR_PY"]).resolve().parent))
import ccc_doctor as mod

repo = Path(os.environ["SHEBANG_REPO"])
claude = repo / ".claude"
(repo / "scripts").mkdir(parents=True, exist_ok=True)
claude.mkdir(parents=True, exist_ok=True)

BAD = "#!/nonexistent/interpreter\n"

mem = repo / "scripts/ccc-memory-check.sh"
mem.write_text(BAD + """printf '%s' '{"wiki":{"status":"ok"},"honcho":{"status":"stale"},"local_index":{"exists":true}}'\n""")
mem.chmod(0o755)

ver = repo / "scripts/ccc-version.sh"
ver.write_text(BAD + "echo v9.9.9-from-script\n")
ver.chmod(0o755)

subprocess.run(["git", "init", "-q", str(repo)], check=True)
subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x"], check=True)

d = mod.Doctor(repo, claude, "settings")
d.check_memory_cache()
row = [r for r in d.rows if r.item == "memory cache"][0]
print(json.dumps({
    "status": row.status,
    "klass": row.klass,
    "version": mod.Doctor(repo, claude, "settings").harness_version(),
}, ensure_ascii=False))
PY_EOF
SHEBANG_REPO="$TMP/shebangrepo"
# shellcheck disable=SC2034  # sout is read via eval inside ok()
sout="$(CCC_HONCHO_MEMORY_ENABLED=1 DOCTOR_PY="$ROOT/scripts/ccc_doctor.py" SHEBANG_REPO="$SHEBANG_REPO" python3 "$TMP/shebang.py" 2>"$TMP/shebang.err")"
ok "memory probe survives an unresolvable shebang (not 'diagnostic unavailable')" \
  '[ -n "$sout" ] && jq -e ".status != \"diagnostic unavailable\"" <<<"$sout" >/dev/null'
ok "memory probe reports the real cache state through bash" \
  'jq -e ".status | contains(\"honcho=stale\") and contains(\"wiki=ok\")" <<<"$sout" >/dev/null'
ok "a stale honcho cache is 경고, not a broken-probe 경고" 'jq -e ".klass == \"경고\"" <<<"$sout" >/dev/null'

# An ABSENT honcho key means the source is retired, not sick. Honcho went out
# fleet-wide on 2026-09-01 (TM-2029 phase 3) and 19158f8 stripped its plumbing
# including 48 lines of ccc-memory-check.sh, adding the `.honcho | not` contract
# in scripts/ccc-memory.test.sh — but it missed this consumer, so the "unknown"
# default made this row permanently 경고 on every node and exited doctor 1 daily
# over a source that no longer exists. The two cases must not collapse into one
# another: absent -> 정상 / disabled, present-but-stale -> 경고.
cat > "$TMP/honcho-absent.py" <<'PY_EOF'
import json, os, sys
from pathlib import Path

sys.path.insert(0, str(Path(os.environ["DOCTOR_PY"]).resolve().parent))
import ccc_doctor as mod

repo = Path(os.environ["ABSENT_REPO"])
claude = repo / ".claude"
(repo / "scripts").mkdir(parents=True, exist_ok=True)
claude.mkdir(parents=True, exist_ok=True)
script = repo / "scripts/ccc-memory-check.sh"

def classify(payload):
    script.write_text("#!/usr/bin/env bash\nprintf '%s' '" + json.dumps(payload) + "'\n")
    script.chmod(0o755)
    d = mod.Doctor(repo, claude, "settings")
    d.check_memory_cache()
    row = [r for r in d.rows if r.item == "memory cache"][0]
    return {"klass": row.klass, "status": row.status}

healthy = {
    "wiki": {"status": "ok"}, "local_index": {"exists": True},
    "nunchi": {"status": "ok"}, "mempalace": {"status": "ok"},
}
print(json.dumps({
    "absent": classify(healthy),
    "stale": classify(dict(healthy, honcho={"status": "stale"})),
    "ok": classify(dict(healthy, honcho={"status": "ok"})),
}, ensure_ascii=False))
PY_EOF
ABSENT_REPO="$TMP/absentrepo"
# shellcheck disable=SC2034  # aout is read via eval inside ok()
aout="$(DOCTOR_PY="$ROOT/scripts/ccc_doctor.py" ABSENT_REPO="$ABSENT_REPO" python3 "$TMP/honcho-absent.py" 2>"$TMP/absent.err")"
ok "an absent honcho key does not hold the row at 경고 forever" \
  '[ -n "$aout" ] && jq -e ".absent.klass == \"정상\"" <<<"$aout" >/dev/null'
ok "absent honcho is reported as disabled (retired), not as unknown" \
  'jq -e ".absent.status | contains(\"honcho=disabled\")" <<<"$aout" >/dev/null'
ok "a present-but-stale honcho still gates the row" \
  'jq -e ".stale.klass == \"경고\" and (.stale.status | contains(\"honcho=stale\"))" <<<"$aout" >/dev/null'
ok "a present-and-ok honcho still passes" 'jq -e ".ok.klass == \"정상\"" <<<"$aout" >/dev/null'
ok "version probe survives the same unresolvable shebang" 'jq -e ".version != \"unknown\"" <<<"$sout" >/dev/null'

# #827: doctor must not call an enabled nunchi/Palace stack healthy merely
# because the legacy Wiki/Honcho cache is healthy.
cat > "$TMP/nunchi-memory.py" <<'PY_EOF'
import json, os, sys
from pathlib import Path

sys.path.insert(0, str(Path(os.environ["DOCTOR_PY"]).resolve().parent))
import ccc_doctor as mod

repo = Path(os.environ["NUNCHI_REPO"])
claude = repo / ".claude"
(repo / "scripts").mkdir(parents=True, exist_ok=True)
claude.mkdir(parents=True, exist_ok=True)
script = repo / "scripts/ccc-memory-check.sh"
script.touch()
script.chmod(0o755)

def classify(nunchi, mempalace, audiences=None):
    nunchi_payload = {"status": nunchi}
    if audiences is not None:
        nunchi_payload["audience_scoped"] = audiences
    payload = {
        "wiki": {"status": "ok"}, "honcho": {"status": "ok"},
        "local_index": {"exists": True},
        "nunchi": nunchi_payload, "mempalace": {"status": mempalace},
    }
    script.write_text("#!/usr/bin/env bash\nprintf '%s' '" + json.dumps(payload) + "'\n")
    d = mod.Doctor(repo, claude, "settings")
    d.check_memory_cache()
    row = d.rows[0]
    return {"klass": row.klass, "status": row.status}

print(json.dumps({
    "healthy": classify("ok", "ok"),
    "degraded": classify("degraded", "ok"),
    "scoped": classify("ok", "ok", {"enabled": True, "root_status": "ok", "invalid_entries": 0, "scope_count": 4, "private_count": 3, "shared_count": 1}),
    "unsafe": classify("ok", "ok", {"enabled": True, "root_status": "unsafe", "invalid_entries": 1, "scope_count": 0, "private_count": 0, "shared_count": 0}),
}, ensure_ascii=False))
PY_EOF
# shellcheck disable=SC2034  # nout is read via eval inside ok()
nout="$(DOCTOR_PY="$ROOT/scripts/ccc_doctor.py" NUNCHI_REPO="$TMP/nunchi-repo" python3 "$TMP/nunchi-memory.py")"
ok "doctor accepts a healthy new memory stack" 'jq -e '\''.healthy.klass == "정상"'\'' <<<"$nout" >/dev/null'
ok "doctor warns when nunchi is degraded despite healthy Honcho" \
  'jq -e '\''.degraded.klass == "경고" and (.degraded.status | contains("nunchi=degraded"))'\'' <<<"$nout" >/dev/null'
ok "doctor reports body-free scoped audience counts and accepts a safe root" \
  'jq -e '\''.scoped.klass == "정상" and (.scoped.status | contains("audiences=4/3/1 root=ok invalid=0"))'\'' <<<"$nout" >/dev/null'
ok "doctor warns for an unsafe scoped audience root" \
  'jq -e '\''.unsafe.klass == "경고" and (.unsafe.status | contains("root=unsafe invalid=1"))'\'' <<<"$nout" >/dev/null'

# #920: doctor surfaces the nunchi MemPalace collection lane (configured provider
# vs runtime CCC_AGENT_PROVIDER DRIFT, source kind/path, MemPalace binary/version,
# last body-free collection state) — non-fatal (경고). Parsing mirrors
# install-nunchi.sh status. Driven through a Python helper that constructs the
# Doctor and calls check_nunchi_collection() directly (same pattern as the
# memory-cache cases above) against fake crontab/mempalace/status fixtures.
nbin="$TMP/nunchi-coll-fakebin"; mkdir -p "$nbin"
cat > "$nbin/crontab" <<'SH'
#!/usr/bin/env bash
[ "${1:-}" = "-l" ] && { [ -f "${CCC_TEST_CRONTAB_STORE:-}" ] && cat "${CCC_TEST_CRONTAB_STORE:-}"; exit 0; }
exit 0
SH
chmod +x "$nbin/crontab"
cat > "$nbin/mempalace" <<'SH'
#!/usr/bin/env bash
[ "${1:-}" = "--version" ] && { printf 'MemPalace 9.9-test\n'; exit 0; }
exit 0
SH
chmod +x "$nbin/mempalace"
nrepo="$TMP/nunchi-coll-repo"
cat > "$TMP/nunchi-collection.py" <<'PY_EOF'
import json, os, sys
from pathlib import Path
sys.path.insert(0, str(Path(os.environ["DOCTOR_PY"]).resolve().parent))
import ccc_doctor as mod
repo = Path(os.environ["NUNCHI_COLL_REPO"])
(repo / "scripts").mkdir(parents=True, exist_ok=True)
(repo / ".claude").mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = os.environ["ND_HOME"]
os.environ["PATH"] = os.environ["ND_PATH"]
os.environ["CCC_AGENT_PROVIDER"] = os.environ["ND_PROVIDER"]
os.environ["CCC_CRONTAB_CMD"] = os.environ["ND_CRONTAB"]
os.environ["CCC_TEST_CRONTAB_STORE"] = os.environ["ND_CRON_STORE"]
store = Path(os.environ["ND_CRON_STORE"]); store.parent.mkdir(parents=True, exist_ok=True)
store.write_text(os.environ.get("ND_CRON", ""))
sfile = Path(os.environ["ND_STATUS"]); sfile.parent.mkdir(parents=True, exist_ok=True)
sj = os.environ.get("ND_STATUS_JSON", "")
if sj:
    sfile.write_text(sj)
elif sfile.exists():
    sfile.unlink()
ifile = sfile.parent / "ingest.status.json"
ij = os.environ.get("ND_INGEST_JSON", "")
if ij:
    ifile.write_text(ij)
elif ifile.exists():
    ifile.unlink()
os.environ["CCC_NUNCHI_MEMPALACE_STATUS"] = str(sfile)
os.environ["NUNCHI_HOME"] = str(sfile.parent)
mp = os.environ.get("ND_MP", "")
if mp:
    os.environ["CCC_NUNCHI_MEMPALACE_CLI"] = mp
else:
    os.environ.pop("CCC_NUNCHI_MEMPALACE_CLI", None)
d = mod.Doctor(repo, repo / ".claude", "settings")
d.check_nunchi_collection()
r = d.rows[0] if d.rows else None
print(json.dumps({"klass": r.klass, "status": r.status, "action": r.action} if r else {"klass": "none", "status": "none"}, ensure_ascii=False))
PY_EOF
run_nc() {  # <provider> <cron-text> <status-json> <mp-path|empty> [path] [ingest-json]
  CCC_DOCTOR_BRIDGE_ENVIRON_FILE="" \
  ND_PROVIDER="$1" ND_CRON="$2" ND_STATUS_JSON="$3" ND_MP="$4" \
  ND_HOME="$TMP/nc-home" ND_PATH="${5:-$nbin:/usr/bin:/bin}" \
  ND_INGEST_JSON="${6:-}" \
  ND_CRONTAB="$nbin/crontab" ND_CRON_STORE="$TMP/nc-cron" ND_STATUS="$TMP/nc-status.json" \
  NUNCHI_COLL_REPO="$nrepo" DOCTOR_PY="$ROOT/scripts/ccc_doctor.py" \
  python3 "$TMP/nunchi-collection.py" 2>/dev/null
}
codex_cron='*/10 * * * * bash /h/.claude/hooks/nunchi/codex-feed.sh >> /log 2>&1 # nunchi:#816
17 * * * * bash /h/.claude/hooks/nunchi/mempalace-refresh.sh codex /h/.codex/sessions >> /log 2>&1 # nunchi:#816'
claude_cron='*/10 * * * * bash /h/.claude/hooks/nunchi/ingest-cron.sh >> /log 2>&1 # nunchi:#816
17 * * * * bash /h/.claude/hooks/nunchi/mempalace-refresh.sh claude /h/.claude/projects >> /log 2>&1 # nunchi:#816'
piri_cron='*/10 * * * * bash /h/.claude/hooks/nunchi/piri-feed.sh >> /log 2>&1 # nunchi:#816
17 * * * * bash /h/.claude/hooks/nunchi/mempalace-refresh.sh piri /h/.piri/agent/sessions >> /log 2>&1 # nunchi:#816'
nc_now="$(date +%s)"
ok_json='{"schema":"ccc.nunchi.mempalace-refresh.v1","provider":"codex","state":"ok","exit_code":0,"started_at":'"$nc_now"',"finished_at":'"$nc_now"'}'
deg_json='{"schema":"ccc.nunchi.mempalace-refresh.v1","provider":"codex","state":"degraded","exit_code":0,"started_at":'"$nc_now"',"finished_at":'"$nc_now"'}'
stale_json='{"schema":"ccc.nunchi.mempalace-refresh.v1","provider":"codex","state":"ok","exit_code":0,"started_at":1,"finished_at":'"$((nc_now - 1200000))"'}'
fresh_ingest='{"schema":"ccc.nunchi.ingest.v1","finished_at":'"$nc_now"',"sources":1,"ingested":0,"retired":0,"deferred":0}'
stale_ingest='{"schema":"ccc.nunchi.ingest.v1","finished_at":'"$((nc_now - 90000))"',"sources":1,"ingested":0,"retired":0,"deferred":0}'

nc="$(run_nc claude "" "" "")"
ok "no managed cron reports nunchi collection not enabled (정상, body-free)" \
  'jq -e ".klass == \"정상\" and (.status | contains(\"not enabled\"))" <<<"$nc" >/dev/null'
nc="$(run_nc codex "$codex_cron" "$ok_json" "$nbin/mempalace")"
ok "codex lane with matching provider and present MemPalace is 정상" \
  'jq -e ".klass == \"정상\" and (.status | contains(\"configured=codex\") and contains(\"runtime=codex\") and contains(\"match=ok\") and contains(\"source=mine\") and contains(\"/h/.codex/sessions\") and contains(\"version=MemPalace 9.9-test\"))" <<<"$nc" >/dev/null'
nc="$(run_nc claude "$claude_cron" "$ok_json" "$nbin/mempalace" "" "$fresh_ingest")"
ok "claude lane uses sweep source and stays 정상 (fresh ingest+sweep ticks)" \
  'jq -e ".klass == \"정상\" and (.status | contains(\"match=ok\") and contains(\"source=sweep\") and contains(\"/h/.claude/projects\") and (contains(\"STALE\") | not))" <<<"$nc" >/dev/null'
nc="$(run_nc piri "$piri_cron" "$ok_json" "$nbin/mempalace")"
ok "piri lane uses the conversation miner (mine) source and stays 정상" \
  'jq -e ".klass == \"정상\" and (.status | contains(\"configured=piri\") and contains(\"runtime=piri\") and contains(\"match=ok\") and contains(\"source=mine\") and contains(\"/h/.piri/agent/sessions\"))" <<<"$nc" >/dev/null'
nc="$(run_nc claude "$codex_cron" "$ok_json" "$nbin/mempalace")"
ok "provider drift (configured codex, runtime claude) is a non-fatal 경고" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"match=DRIFT\"))" <<<"$nc" >/dev/null'
nc="$(run_nc codex "$codex_cron" "$deg_json" "" "/usr/bin:/bin")"
ok "missing MemPalace CLI is a 경고 (peer-facts-only degrade), body-free" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"mempalace=missing\"))" <<<"$nc" >/dev/null'

# #1200: last-success-tick freshness — a frozen pipe keeps its final
# state=ok forever, so the doctor must gate on tick AGE too (실측: 4 nodes
# frozen ~14 days, all 정상 before this check). Non-fatal 경고, body-free.
nc="$(run_nc codex "$codex_cron" "$stale_json" "$nbin/mempalace")"
ok "stale sweep tick (state=ok, ~14 days old) is a 경고 with sweep-tick-stale" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"sweep-tick-stale\"))" <<<"$nc" >/dev/null'
nc="$(run_nc codex "$codex_cron" "" "$nbin/mempalace")"
ok "managed refresh cron with no status file ever written is a 경고 (sweep-status-missing)" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"sweep-status-missing\"))" <<<"$nc" >/dev/null'
nc="$(run_nc claude "$claude_cron" "$ok_json" "$nbin/mempalace")"
ok "claude lane without ingest.status.json is a 경고 (ingest-status-missing)" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"ingest-status-missing\"))" <<<"$nc" >/dev/null'
nc="$(run_nc claude "$claude_cron" "$ok_json" "$nbin/mempalace" "" "$stale_ingest")"
ok "stale ingest tick on the claude lane is a 경고 (ingest-tick-stale)" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"ingest-tick-stale\"))" <<<"$nc" >/dev/null'
# #3339: gotgan on its own while nunchi is off — one line, judged by its last run.
alone_cron='27 * * * * CCC_STATE_DIR=/h/s CCC_NUNCHI_GOTGAN_ONLY=1 NUNCHI_HOME=/h bash /h/.claude/hooks/nunchi/gotgan-refresh.sh danso /var/lib/d >> /log 2>&1 # nunchi:#816'
alone() {  # <runtime provider> <state> <finished_at, "" = no status file>
  rm -f "$TMP/gotgan-refresh.status.json"
  [ -z "$3" ] || printf '{"schema":"ccc.nunchi.gotgan-refresh.v1","provider":"danso","state":"%s","exit_code":0,"started_at":1,"finished_at":%s}\n' "$2" "$3" > "$TMP/gotgan-refresh.status.json"
  run_nc "$1" "$alone_cron" "$ok_json" "" "" ""; rm -f "$TMP/gotgan-refresh.status.json"; }
nc="$(alone danso ok "$(date +%s)")"
ok "gotgan alone with a fresh run is 정상" 'jq -e ".klass == \"정상\" and (.status | contains(\"source=danso /var/lib/d\"))" <<<"$nc" >/dev/null'
nc="$(alone danso ok 1000)"
ok "gotgan alone with an old run is a 경고" 'jq -e ".klass == \"경고\" and (.status | contains(\"STALE\"))" <<<"$nc" >/dev/null'
nc="$(alone danso error "$(date +%s)")"
ok "gotgan alone with a failed run is a 경고" 'jq -e ".klass == \"경고\" and (.status | contains(\"last run error\"))" <<<"$nc" >/dev/null'
nc="$(alone danso ok "")"
ok "gotgan alone that never ran is a 경고" 'jq -e ".klass == \"경고\" and (.status | contains(\"no run recorded\"))" <<<"$nc" >/dev/null'
nc="$(alone claude ok "$(date +%s)")"
ok "gotgan alone for a provider the bridge no longer runs is a 경고" 'jq -e ".klass == \"경고\" and (.status | contains(\"DRIFT\"))" <<<"$nc" >/dev/null'
# #3131: gotgan as the only verbatim store — its refresh is judged in place of
# the MemPalace sweep the installer removed.
gotgan_cron='*/10 * * * * bash /h/.claude/hooks/nunchi/ingest-cron.sh >> /log 2>&1 # nunchi:#816
47 2 * * * bash /h/.claude/hooks/nunchi/gotgan-refresh.sh claude /h/.claude/projects >> /log 2>&1 # nunchi:#816'
printf 'gotgan\n' > "$TMP/verbatim-backend"
go_doc() { printf '{"schema":"ccc.nunchi.gotgan-refresh.v1","provider":"claude","state":"%s","exit_code":0,"started_at":1,"finished_at":%s}\n' "$1" "$2" > "$TMP/gotgan-refresh.status.json"; }
go_doc ok "$nc_now"
nc="$(run_nc claude "$gotgan_cron" "$stale_json" "$nbin/mempalace" "" "$fresh_ingest")"
ok "gotgan-only lane is 정상 and ignores the ageing MemPalace status" \
  'jq -e ".klass == \"정상\" and (.status | contains(\"source=gotgan /h/.claude/projects\"))" <<<"$nc" >/dev/null'
nc="$(run_nc claude "$claude_cron" "$ok_json" "$nbin/mempalace" "" "$fresh_ingest")"
ok "gotgan-only lane with a leftover MemPalace refresh is a 경고" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"refresh-cron-unexpected\"))" <<<"$nc" >/dev/null'
go_doc ok "$((nc_now - 1200000))"
nc="$(run_nc claude "$gotgan_cron" "$ok_json" "$nbin/mempalace" "" "$fresh_ingest")"
ok "gotgan-only lane with an old gotgan run is a 경고 (sweep-tick-stale)" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"sweep-tick-stale\"))" <<<"$nc" >/dev/null'
rm -f "$TMP/gotgan-refresh.status.json"
nc="$(run_nc claude "$gotgan_cron" "$ok_json" "$nbin/mempalace" "" "$fresh_ingest")"
ok "gotgan-only lane that never ran is a 경고 (sweep-status-missing)" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"sweep-status-missing\"))" <<<"$nc" >/dev/null'
rm -f "$TMP/verbatim-backend"
# #1698: a fresh tick is not proof of a working lane. After a provider switch
# the OLD feed keeps running, exits 0 and ticks on schedule against an input
# that never fills again — gongmyoung sat 6 days and soonwook 43 days at
# ingested:0 while every check read 정상. The feeds now state the drift in their
# own tick and the doctor must surface it, plus any skip reason.
danso_cron='*/10 * * * * bash /h/.claude/hooks/nunchi/danso-feed.sh >> /log 2>&1 # nunchi:#816'
nc="$(run_nc danso "$danso_cron" "" "$nbin/mempalace" "" "$fresh_ingest")"
ok "the danso feed lane is recognised (configured=danso, match=ok)" \
  'jq -e ".status | contains(\"configured=danso\") and contains(\"match=ok\")" <<<"$nc" >/dev/null'
nc="$(run_nc danso "$danso_cron" "" "$nbin/mempalace")"
ok "danso lane without ingest.status.json is a 경고 (ingest-status-missing)" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"ingest-status-missing\"))" <<<"$nc" >/dev/null'
mismatch_ingest='{"schema":"ccc.nunchi.ingest.v1","finished_at":'"$nc_now"',"sources":9,"ingested":0,"retired":0,"deferred":0,"feed":"piri","feed_provider":"danso","feed_provider_mismatch":true}'
nc="$(run_nc danso "$piri_cron" "$ok_json" "$nbin/mempalace" "" "$mismatch_ingest")"
ok "a fresh tick that reports feed/provider drift is a 경고, not 정상" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"feed-provider-mismatch(feed=piri provider=danso)\"))" <<<"$nc" >/dev/null'
skipped_ingest='{"schema":"ccc.nunchi.ingest.v1","finished_at":'"$nc_now"',"sources":0,"ingested":0,"retired":0,"deferred":0,"feed":"danso","skipped":"distill-journal-missing"}'
nc="$(run_nc danso "$danso_cron" "$ok_json" "$nbin/mempalace" "" "$skipped_ingest")"
ok "a lane that ticked but skipped its work reports the reason (경고)" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"ingest-skipped(distill-journal-missing)\"))" <<<"$nc" >/dev/null'
nc="$(run_nc claude "$claude_cron" "$ok_json" "$nbin/mempalace" "" "$fresh_ingest")"
ok "a tick with no drift or skip fields stays 정상" \
  'jq -e ".klass == \"정상\" and (.status | contains(\"feed-provider-mismatch\") or contains(\"ingest-skipped\") | not)" <<<"$nc" >/dev/null'

nc="$(CCC_NUNCHI_SWEEP_STALE_MIN=0 run_nc codex "$codex_cron" "$stale_json" "$nbin/mempalace")"
ok "CCC_NUNCHI_SWEEP_STALE_MIN=0 disables the sweep age gate (정상)" \
  'jq -e ".klass == \"정상\" and (.status | contains(\"STALE\") | not)" <<<"$nc" >/dev/null'

# #1202: audience-scoped lanes write status under <root>/<scope>/nunchi/, so
# the top-level file is a legacy leftover — the doctor must prefer the newest
# scoped status (실측: legacy ~14 days old, scoped 5 minutes, lane healthy).
nc_aud="$TMP/nc-aud"; mkdir -p "$nc_aud/private-x/nunchi"
scoped_cron="*/10 * * * * CCC_NUNCHI_AUDIENCE_SCOPED=1 CCC_NUNCHI_AUDIENCE_ROOT=$nc_aud bash /h/.claude/hooks/nunchi/piri-feed.sh >> /log 2>&1 # nunchi:#816
17 * * * * CCC_NUNCHI_AUDIENCE_SCOPED=1 CCC_NUNCHI_AUDIENCE_ROOT=$nc_aud bash /h/.claude/hooks/nunchi/mempalace-refresh.sh piri /h/.piri/agent/sessions >> /log 2>&1 # nunchi:#816"
printf '%s' "$ok_json" > "$nc_aud/private-x/nunchi/mempalace-refresh.status.json"
nc="$(run_nc piri "$scoped_cron" "$stale_json" "$nbin/mempalace")"
ok "audience-scoped lane prefers the newest scoped status — legacy stale top-level ignored (정상)" \
  'jq -e ".klass == \"정상\" and (.status | contains(\"scopes=1\") and (contains(\"STALE\") | not))" <<<"$nc" >/dev/null'
printf '%s' "$stale_json" > "$nc_aud/private-x/nunchi/mempalace-refresh.status.json"
nc="$(run_nc piri "$scoped_cron" "" "$nbin/mempalace")"
ok "audience-scoped lane with a genuinely stale scoped tick is a 경고 (sweep-tick-stale)" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"scopes=1\") and contains(\"sweep-tick-stale\"))" <<<"$nc" >/dev/null'

# #1419: scoped lanes write ingest.status.json under the scope too. A fresh
# scoped ingest tick must win over a stale claude-era top-level file (nosuk
# 2026-09-02: scoped 5 min, top-level 10 h → falsely ingest-tick-stale).
printf '%s' "$ok_json" > "$nc_aud/private-x/nunchi/mempalace-refresh.status.json"
now_s="$(date -u +%s)"
printf '{"schema":"ccc.nunchi.ingest.v1","finished_at":%d,"sources":1,"ingested":1,"retired":0,"deferred":0,"feed":"piri"}' "$now_s" > "$nc_aud/private-x/nunchi/ingest.status.json"
stale_ingest="$(printf '{"schema":"ccc.nunchi.ingest.v1","finished_at":%d,"sources":0,"ingested":0,"retired":0,"deferred":0}' "$((now_s - 36000))")"
nc="$(run_nc piri "$scoped_cron" "$ok_json" "$nbin/mempalace" "" "$stale_ingest")"
ok "scoped fresh ingest tick beats a stale top-level ingest file (정상)" \
  'jq -e ".klass == \"정상\" and (.status | contains(\"scopes=1\") and (contains(\"ingest-tick-stale\") | not))" <<<"$nc" >/dev/null'
printf '{"schema":"ccc.nunchi.ingest.v1","finished_at":%d,"sources":1,"ingested":0,"retired":0,"deferred":0,"feed":"piri"}' "$((now_s - 36000))" > "$nc_aud/private-x/nunchi/ingest.status.json"
# shellcheck disable=SC2034  # nc is read via eval inside ok()
nc="$(run_nc piri "$scoped_cron" "$ok_json" "$nbin/mempalace" "" "")"
ok "genuinely stale scoped ingest tick is a 경고 (ingest-tick-stale)" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"scopes=1\") and contains(\"ingest-tick-stale\"))" <<<"$nc" >/dev/null'
rm -f "$nc_aud/private-x/nunchi/ingest.status.json"

# #1921: an audience-scoped Claude node collects only sessions the bridge has
# mapped through its per-turn session_id -> audience sidecar. With no sidecar
# the lane still ticks on schedule while every transcript is skipped
# (fail-closed) — the doctor must call that a defect, not stay silent.
sed 's/r = d.rows\[0\] if d.rows else None/r = next((x for x in d.rows if x.item == "nunchi claude audience map"), None)/' \
  "$TMP/nunchi-collection.py" > "$TMP/nunchi-audience-map.py"
run_map_env() {  # like run_map, but keeps the caller's CCC_DOCTOR_BRIDGE_ENVIRON_FILE
  CCC_BRIDGE_MEMORY_AUDIENCE_ROOT="${3:-$map_aud}" CCC_DOCTOR_BRIDGE_PROJECT_ROOT="$TMP/nc-home" \
  ND_PROVIDER="$1" ND_CRON="$2" ND_STATUS_JSON="" ND_MP="$nbin/mempalace" \
  ND_HOME="$TMP/nc-home" ND_PATH="$nbin:/usr/bin:/bin" ND_INGEST_JSON="$fresh_ingest" \
  ND_CRONTAB="$nbin/crontab" ND_CRON_STORE="$TMP/nc-cron" ND_STATUS="$TMP/nc-status.json" \
  NUNCHI_COLL_REPO="$nrepo" DOCTOR_PY="$ROOT/scripts/ccc_doctor.py" \
  python3 "$TMP/nunchi-audience-map.py" 2>/dev/null
}
run_map() {  # <provider> <cron-text> [bridge-audience-root]
  CCC_DOCTOR_BRIDGE_ENVIRON_FILE="" \
  CCC_BRIDGE_MEMORY_AUDIENCE_ROOT="${3:-$map_aud}" CCC_DOCTOR_BRIDGE_PROJECT_ROOT="$TMP/nc-home" \
  ND_PROVIDER="$1" ND_CRON="$2" ND_STATUS_JSON="" ND_MP="$nbin/mempalace" \
  ND_HOME="$TMP/nc-home" ND_PATH="$nbin:/usr/bin:/bin" ND_INGEST_JSON="$fresh_ingest" \
  ND_CRONTAB="$nbin/crontab" ND_CRON_STORE="$TMP/nc-cron" ND_STATUS="$TMP/nc-status.json" \
  NUNCHI_COLL_REPO="$nrepo" DOCTOR_PY="$ROOT/scripts/ccc_doctor.py" \
  python3 "$TMP/nunchi-audience-map.py" 2>/dev/null
}
map_aud="$TMP/map-aud"; mkdir -p "$map_aud/shared" "$map_aud/private-0123456789abcdef0123456789abcdef"
claude_scoped_cron="*/10 * * * * CCC_NUNCHI_AUDIENCE_SCOPED=1 CCC_NUNCHI_AUDIENCE_ROOT=$map_aud bash /h/.claude/hooks/nunchi/ingest-cron.sh >> /log 2>&1 # nunchi:#816"
nc="$(run_map claude "$claude_scoped_cron")"
ok "claude audience-scoped lane with no sidecar is flagged as a DEFECT (경고)" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"DEFECT\") and contains(\"unmapped and skipped\") and contains(\"collection is 0\"))" <<<"$nc" >/dev/null'
nc="$(run_map claude "$scoped_cron")"
ok "runtime claude on a scoped piri lane is a DEFECT that names the re-apply command" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"DEFECT\") and contains(\"piri\"))" <<<"$nc" >/dev/null'
mkdir -p "$map_aud/shared/claude/session-map"
map_sid="aaaaaaaa-0000-4000-8000-000000000001"
printf '{}' > "$map_aud/shared/claude/session-map/$map_sid.json"
printf '{}' > "$map_aud/shared/claude/session-map/.aaaaaaaa-0000-4000-8000-000000000002.json.tmp"
nc="$(run_map claude "$claude_scoped_cron")"
ok "sidecar names that never parse as a valid record are still a DEFECT" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"1 unreadable/invalid\"))" <<<"$nc" >/dev/null'
printf '{"schema":"ccc.claude.session-audience.v1","provider":"claude","session_id":"%s","memory_audience":"shared","memory_scope":"shared","updated_at":"x"}' \
  "$map_sid" > "$map_aud/shared/claude/session-map/$map_sid.json"
nc="$(run_map claude "$claude_scoped_cron")"
ok "claude audience-scoped lane with a valid sidecar is 정상 and body-free (count only)" \
  'jq -e ".klass == \"정상\" and .status == \"sidecars=1 valid>=1\"" <<<"$nc" >/dev/null'
nc="$(run_map claude "$claude_scoped_cron" "$TMP/some-other-root")"
ok "cron audience root that differs from the bridge root is a DEFECT naming the bridge root" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"differs from the bridge\"))" <<<"$nc" >/dev/null'
# #3251: on a Danso bridge the Claude lane only ever sees A2A worker sessions
# (no audience, no sidecar). Re-applying or "serve one Claude turn" is wrong
# advice there — docs/memory.md removes such a lane.
nc="$(run_map danso "$claude_scoped_cron")"
ok "scoped claude lane on a danso bridge is a DEFECT that recommends the danso lane, not a bridge update" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"bridge runs '"'"'danso'"'"'\") and contains(\"structurally 0\")) and (.action | contains(\"--apply --danso --audience-scoped $map_aud \") and (contains(\"serve one Claude turn\") | not))" <<<"$nc" >/dev/null'
mkdir -p "$TMP/map-env"
printf 'CCC_AGENT_PROVIDER=danso\0CCC_BRIDGE_MEMORY_MODE=audience-scoped\0' > "$TMP/map-env/bridge-danso"
nc="$(CCC_DOCTOR_BRIDGE_ENVIRON_FILE="$TMP/map-env/bridge-danso" run_map_env claude "$claude_scoped_cron")"
ok "the running bridge's provider (danso) wins over the doctor env (claude) for the audience-map row" \
  'jq -e ".klass == \"경고\" and (.action | contains(\"--apply --danso --audience-scoped\"))" <<<"$nc" >/dev/null'
nc="$(run_map codex "$codex_cron")"
ok "non-claude, non-scoped lanes get no audience-map row" \
  'jq -e ".klass == \"none\"" <<<"$nc" >/dev/null'
nc="$(run_nc claude "$claude_scoped_cron" "" "" "/usr/bin:/bin" "$fresh_ingest")"
ok "claude scoped lane is not faulted for the MemPalace sweep it deliberately lacks" \
  'jq -e ".klass == \"정상\"" <<<"$nc" >/dev/null'
# Refresh/ingest status a previous Piri lane left under the audience root (and
# a node-wide refresh status) only age on the Claude scoped lane — nothing
# refreshes them. They must neither read as sweep-tick-stale nor shadow the
# live top-level ingest tick ingest-cron.sh writes.
mkdir -p "$map_aud/shared/nunchi"
printf '%s' "$stale_json" > "$map_aud/shared/nunchi/mempalace-refresh.status.json"
printf '%s' "$stale_ingest" > "$map_aud/shared/nunchi/ingest.status.json"
nc="$(run_nc claude "$claude_scoped_cron" "$stale_json" "$nbin/mempalace" "" "$fresh_ingest")"
ok "claude scoped lane ignores leftover refresh/ingest status it never writes (정상)" \
  'jq -e ".klass == \"정상\" and (.status | contains(\"collection=not-wired\") and (contains(\"STALE\") | not) and (contains(\"scopes=\") | not))" <<<"$nc" >/dev/null'
nc="$(run_nc claude "$claude_scoped_cron" "$stale_json" "$nbin/mempalace" "" "$stale_ingest")"
ok "claude scoped lane still ages its own top-level ingest tick" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"ingest-tick-stale\"))" <<<"$nc" >/dev/null'
claude_scoped_refresh_cron="$claude_scoped_cron
17 * * * * CCC_NUNCHI_AUDIENCE_SCOPED=1 CCC_NUNCHI_AUDIENCE_ROOT=$map_aud bash /h/.claude/hooks/nunchi/mempalace-refresh.sh claude /h/.claude/projects >> /log 2>&1 # nunchi:#816"
# shellcheck disable=SC2034  # nc is read via eval inside ok()
nc="$(run_nc claude "$claude_scoped_refresh_cron" "$ok_json" "$nbin/mempalace" "" "$fresh_ingest")"
ok "a refresh cron on the claude scoped lane is a 경고 (refresh-cron-unexpected)" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"refresh-cron-unexpected\"))" <<<"$nc" >/dev/null'
rm -f "$map_aud/shared/nunchi/mempalace-refresh.status.json" "$map_aud/shared/nunchi/ingest.status.json"

# #2075: an audience-scoped bridge fed by a NON-scoped nunchi lane mixes owner
# DM and family-room work into one node-wide store while every tick reads
# healthy. The doctor must call that a defect and name the re-scope procedure.
sed 's/r = d.rows\[0\] if d.rows else None/r = next((x for x in d.rows if x.item == "nunchi audience scope"), None)/' \
  "$TMP/nunchi-collection.py" > "$TMP/nunchi-audience-scope.py"
run_scope() {  # <provider> <cron-text> <bridge-memory-mode|empty> [bridge-environ-file|empty]
  CCC_DOCTOR_BRIDGE_ENVIRON_FILE="${4:-}" \
  CCC_BRIDGE_MEMORY_MODE="$3" CCC_BRIDGE_MEMORY_AUDIENCE_ROOT="$map_aud" \
  CCC_DOCTOR_BRIDGE_PROJECT_ROOT="$TMP/nc-home" BOT_DATA_DIR="" \
  ND_PROVIDER="$1" ND_CRON="$2" ND_STATUS_JSON="$ok_json" ND_MP="$nbin/mempalace" \
  ND_HOME="$TMP/nc-home" ND_PATH="$nbin:/usr/bin:/bin" ND_INGEST_JSON="$fresh_ingest" \
  ND_CRONTAB="$nbin/crontab" ND_CRON_STORE="$TMP/nc-cron" ND_STATUS="$TMP/nc-status.json" \
  NUNCHI_COLL_REPO="$nrepo" DOCTOR_PY="$ROOT/scripts/ccc_doctor.py" \
  python3 "$TMP/nunchi-audience-scope.py" 2>/dev/null
}
nc="$(run_scope claude "$claude_cron" audience-scoped)"
ok "audience-scoped bridge with a non-scoped claude lane is a DEFECT naming the re-scope procedure" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"DEFECT\") and contains(\"node-wide store\") and contains(\"claude\"))" <<<"$nc" >/dev/null'
ok "the claude-bridge re-scope advice still names --audience-scoped" \
  'jq -e ".action | contains(\"--claude --audience-scoped\")" <<<"$nc" >/dev/null'
# #3251: the same non-scoped claude lane on a Danso bridge must not be told to
# re-apply --claude --audience-scoped (collection would drop to 0) — the lane
# that fills there is the bridge's own (#3372).
nc="$(run_scope danso "$claude_cron" audience-scoped)"
ok "non-scoped claude lane on a danso bridge: DEFECT that recommends the danso lane, not a scoped claude one" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"DEFECT\")) and (.action | contains(\"--apply --danso --audience-scoped $map_aud \") and (contains(\"--claude\") | not))" <<<"$nc" >/dev/null'
nc="$(run_scope danso "$danso_cron" audience-scoped)"
ok "non-scoped danso lane on a danso bridge is told to re-apply scoped (#3372)" \
  'jq -e ".klass == \"경고\" and (.action | contains(\"--apply --danso --audience-scoped $map_aud;\"))" <<<"$nc" >/dev/null'
nc="$(run_scope claude "$danso_cron" audience-scoped)"
ok "non-scoped danso lane on a claude bridge is told to go" \
  'jq -e ".action | contains(\"install-nunchi.sh --remove\") and (contains(\"--audience-scoped\") | not)" <<<"$nc" >/dev/null'
nc="$(run_nc danso "*/10 * * * * CCC_NUNCHI_AUDIENCE_SCOPED=1 CCC_NUNCHI_AUDIENCE_ROOT=$map_aud bash /h/.claude/hooks/nunchi/danso-feed.sh >> /log 2>&1 # nunchi:#816" "" "" "/usr/bin:/bin" "$fresh_ingest")"
ok "the scoped danso lane is not faulted for the MemPalace sweep it never had (#3372)" \
  'jq -e ".klass == \"정상\"" <<<"$nc" >/dev/null'
nc="$(run_scope codex "$codex_cron" audience-scoped)"
ok "audience-scoped bridge with a non-scoped codex lane is a DEFECT too" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"DEFECT\") and contains(\"codex\"))" <<<"$nc" >/dev/null'
nc="$(run_scope claude "$claude_scoped_cron" audience-scoped)"
ok "audience-scoped bridge with a scoped lane gets no audience-scope row" \
  'jq -e ".klass == \"none\"" <<<"$nc" >/dev/null'
nc="$(run_scope claude "$claude_cron" "")"
ok "a non-scoped lane on a bridge without audience-scoped memory gets no audience-scope row" \
  'jq -e ".klass == \"none\"" <<<"$nc" >/dev/null'
mkdir -p "$TMP/nc-home/.telegram_bot"
printf 'CCC_BRIDGE_MEMORY_MODE="audience-scoped"\n' > "$TMP/nc-home/.telegram_bot/.env"
nc="$(run_scope claude "$claude_cron" "")"
ok "bridge memory mode is read from the bot data dir .env when the process env is unset" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"DEFECT\"))" <<<"$nc" >/dev/null'
rm -f "$TMP/nc-home/.telegram_bot/.env"
# shellcheck disable=SC2034  # nc is read via eval inside ok()
nc="$(run_scope claude "" audience-scoped)"
ok "no managed nunchi cron means nothing is mixed — no audience-scope row" \
  'jq -e ".klass == \"none\"" <<<"$nc" >/dev/null'

# #2845: the audience rows must judge the LIVE configuration. Two false
# DEFECTs were measured on 2026-11-21 (two nodes) whose recommended
# `--audience-scoped` re-apply would have broken a healthy node-global lane:
#   1. a commented-out `#unified-…# … CCC_NUNCHI_AUDIENCE_SCOPED=1 …` crontab
#      line was matched as an active scoped lane (and its SCOPED=1 also made
#      the scope-mismatch check return early, hiding a real mismatch);
#   2. env files said audience-scoped while the running bridge's unit
#      EnvironmentFile made the live mode `off` (and moved BOT_DATA_DIR).
commented_scoped="#unified-20261014# */10 * * * * CCC_NUNCHI_AUDIENCE_SCOPED=1 CCC_NUNCHI_AUDIENCE_ROOT=$TMP/elsewhere-aud bash /h/.claude/hooks/nunchi/ingest-cron.sh >> /log 2>&1 # nunchi:#816
$claude_cron"
nc="$(run_map claude "$commented_scoped" "$map_aud")"
ok "a commented-out scoped cron line is not an active audience lane — no audience-map row" \
  'jq -e ".klass == \"none\"" <<<"$nc" >/dev/null'
nc="$(run_scope claude "$commented_scoped" audience-scoped)"
ok "a commented-out SCOPED=1 line no longer hides a real audience-scope mismatch" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"DEFECT\"))" <<<"$nc" >/dev/null'
mkdir -p "$TMP/nc-home/.telegram_bot"
printf 'CCC_BRIDGE_MEMORY_MODE="audience-scoped"\n' > "$TMP/nc-home/.telegram_bot/.env"
printf 'CCC_BRIDGE_MEMORY_MODE=off\0BOT_DATA_DIR=%s\0TELEGRAM_BOT_TOKEN=never-read\0' "$TMP/nc-home/.telegram_bot" > "$TMP/bridge-environ-off"
nc="$(run_scope claude "$claude_cron" "" "$TMP/bridge-environ-off")"
ok "a live bridge env of off beats an env file that says audience-scoped — no audience-scope row" \
  'jq -e ".klass == \"none\"" <<<"$nc" >/dev/null'
printf 'BOT_DATA_DIR=%s\n' "$TMP/hande-data" > "$TMP/bridge-environ-datadir"
# #3015: Config.load reads <PROJECT_ROOT>/.telegram_bot/.env whatever BOT_DATA_DIR
# says (a hande unit sets BOT_DATA_DIR=~/.ccc-hande and still takes its settings
# from the project file), so the project file's audience-scoped mode is live.
nc="$(run_scope claude "$claude_cron" "" "$TMP/bridge-environ-datadir")"
ok "a live BOT_DATA_DIR elsewhere still reads the project .telegram_bot/.env (Config.load) — DEFECT" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"DEFECT\") and contains(\"source=file\"))" <<<"$nc" >/dev/null'
rm -f "$TMP/nc-home/.telegram_bot/.env"
mkdir -p "$TMP/hande-data"
printf 'CCC_BRIDGE_MEMORY_MODE="audience-scoped"\n' > "$TMP/hande-data/.env"
# shellcheck disable=SC2034  # nc is read via eval inside ok()
nc="$(run_scope claude "$claude_cron" "" "$TMP/bridge-environ-datadir")"
ok "a .env under the live BOT_DATA_DIR is never read by the bridge — no row" \
  'jq -e ".klass == \"none\"" <<<"$nc" >/dev/null'
rm -f "$TMP/hande-data/.env"
printf 'CCC_BRIDGE_MEMORY_MODE="audience-scoped"\n' > "$TMP/nc-home/.telegram_bot/.env"
nc="$(run_scope claude "$claude_cron" "" "$TMP/no-such-environ")"
ok "env-file-only audience-scoped with an unreadable live bridge env is 확인 필요, not a DEFECT" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"확인 필요\") and (contains(\"DEFECT\") | not))" <<<"$nc" >/dev/null'
rm -f "$TMP/nc-home/.telegram_bot/.env"
printf 'CCC_BRIDGE_MEMORY_MODE=audience-scoped\n' > "$TMP/bridge-environ-scoped"
# shellcheck disable=SC2034  # nc is read via eval inside ok()
nc="$(run_scope claude "$claude_cron" "" "$TMP/bridge-environ-scoped")"
ok "a live audience-scoped bridge with a non-scoped lane is still a DEFECT (source=process)" \
  'jq -e ".klass == \"경고\" and (.status | contains(\"DEFECT\") and contains(\"source=process\"))" <<<"$nc" >/dev/null'

# #1081: doctor surfaces installer-managed cron entries frozen at older code.
# One row per known marker (absent = opt-in 정상; gen match = 정상; unstamped
# or mismatched gen = non-fatal 경고) plus unmanaged-marker classification.
# Driven through a Python helper (same pattern as nunchi-collection above)
# against a minimal fixture repo carrying the real installers + gen-stamp lib.
cdrepo="$TMP/cron-drift-repo"
mkdir -p "$cdrepo/scripts/lib" "$cdrepo/.claude"
cp "$ROOT/scripts/lib/installer-gen-stamp.sh" "$cdrepo/scripts/lib/"
cp "$ROOT/scripts/lib/installer-cron-common.sh" "$cdrepo/scripts/lib/"
for s in install-memory-refresh-cron install-pr-status-poll-cron install-skill-autosave-cron install-cost-ledger-cron install-fleet-skills-sync-cron install-tunnel-audit-cron install-agent-trust-audit-cron install-timed-test-deadline-scan-cron install-timed-followup-scan-cron install-timed-relative-scan-cron install-nunchi; do
  cp "$ROOT/scripts/$s.sh" "$cdrepo/scripts/"
done
# shellcheck source=/dev/null
. "$ROOT/scripts/lib/installer-gen-stamp.sh"
gen_mr="$(ccc_installer_gen_stamp_auto "$cdrepo/scripts/install-memory-refresh-cron.sh")"
gen_pp="$(ccc_installer_gen_stamp_auto "$cdrepo/scripts/install-pr-status-poll-cron.sh")"
gen_sa="$(ccc_installer_gen_stamp_auto "$cdrepo/scripts/install-skill-autosave-cron.sh")"
gen_cl="$(ccc_installer_gen_stamp_auto "$cdrepo/scripts/install-cost-ledger-cron.sh")"
gen_fs="$(ccc_installer_gen_stamp_auto "$cdrepo/scripts/install-fleet-skills-sync-cron.sh")"
gen_ta="$(ccc_installer_gen_stamp_auto "$cdrepo/scripts/install-tunnel-audit-cron.sh")"
gen_at="$(ccc_installer_gen_stamp_auto "$cdrepo/scripts/install-agent-trust-audit-cron.sh")"
gen_nu="$(ccc_installer_gen_stamp_auto "$cdrepo/scripts/install-nunchi.sh")"
gen_td="$(ccc_installer_gen_stamp_auto "$cdrepo/scripts/install-timed-test-deadline-scan-cron.sh")"
gen_tf="$(ccc_installer_gen_stamp_auto "$cdrepo/scripts/install-timed-followup-scan-cron.sh")"
gen_tr="$(ccc_installer_gen_stamp_auto "$cdrepo/scripts/install-timed-relative-scan-cron.sh")"
cat > "$TMP/cron-drift.py" <<'PY_EOF'
import json, os, sys
from pathlib import Path
sys.path.insert(0, str(Path(os.environ["DOCTOR_PY"]).resolve().parent))
import ccc_doctor as mod
repo = Path(os.environ["CD_REPO"])
os.environ["CCC_CRONTAB_CMD"] = os.environ["CD_CRONTAB"]
os.environ["CCC_TEST_CRONTAB_STORE"] = os.environ["CD_CRON_STORE"]
store = Path(os.environ["CD_CRON_STORE"]); store.parent.mkdir(parents=True, exist_ok=True)
store.write_text(os.environ.get("CD_CRON", ""))
d = mod.Doctor(repo, repo / ".claude", "settings")
d.check_cron_drift()
print(json.dumps({
    "exit": d.report_exit_code(),
    "rows": [{"item": r.item, "klass": r.klass, "status": r.status, "action": r.action} for r in d.rows],
}, ensure_ascii=False))
PY_EOF
run_cd() {  # <cron-text> [repo-dir]
  CD_CRON="$1" CD_REPO="${2:-$cdrepo}" \
  CD_CRONTAB="$nbin/crontab" CD_CRON_STORE="$TMP/cd-cron" \
  DOCTOR_PY="$ROOT/scripts/ccc_doctor.py" \
  python3 "$TMP/cron-drift.py" 2>/dev/null
}

cd_out="$(run_cd "")"
ok "empty crontab: fourteen opt-in rows, all 정상" \
  'jq -e "[.rows[] | select(.klass != \"정상\")] | length == 0" <<<"$cd_out" >/dev/null && [ "$(jq ".rows | length" <<<"$cd_out")" = 14 ]'
ok "empty crontab: rows are the fourteen known markers" \
  'jq -e "[.rows[].item] == [\"cron gen memory-refresh\", \"cron gen pr-status-poll\", \"cron gen skill-autosave\", \"cron gen cost-ledger\", \"cron gen fleet-skills-sync\", \"cron gen tunnel-audit\", \"cron gen agent-trust-audit\", \"cron gen t2-starvation-observe\", \"cron gen nunchi\", \"cron gen timed-test-deadline-scan\", \"cron gen timed-followup-scan\", \"cron gen timed-relative-scan\", \"cron gen skill-promotion-results\", \"cron gen dns-health-watch\"]" <<<"$cd_out" >/dev/null'

full_cron="# ccc-node:memory-refresh:begin
*/30 * * * * bash -lc 'x' >> /l 2>&1  # ccc-node:memory-refresh gen=$gen_mr
# ccc-node:memory-refresh:end
# ccc-node:pr-status-poll:begin
*/17 * * * * bash -lc 'x' >> /l 2>&1  # ccc-node:pr-status-poll gen=$gen_pp
# ccc-node:pr-status-poll:end
# ccc-node:autosave-schedule:begin
CRON_TZ=Etc/UTC
45 20 * * * bash -lc 'x' >> /l 2>&1  # ccc-node:skill-autosave gen=$gen_sa
# ccc-node:autosave-schedule:end
# ccc-node:cost-ledger:begin
29 3 * * * bash -lc 'x' >> /l 2>&1  # ccc-node:cost-ledger gen=$gen_cl
17 5 * * 1 bash -lc 'w' >> /l 2>&1  # ccc-node:cost-ledger gen=$gen_cl
# ccc-node:cost-ledger:end
# ccc-node:fleet-skills-sync:begin
0 5 * * * bash -lc 'x' >> /l 2>&1  # ccc-node:fleet-skills-sync gen=$gen_fs
# ccc-node:fleet-skills-sync:end
# ccc-node:tunnel-audit:begin
20 6 * * 1 bash -lc 'x' >> /l 2>&1  # ccc-node:tunnel-audit gen=$gen_ta
# ccc-node:tunnel-audit:end
# ccc-node:agent-trust-audit:begin
40 6 * * 1 bash -lc 'x' >> /l 2>&1  # ccc-node:agent-trust-audit gen=$gen_at
# ccc-node:agent-trust-audit:end
*/10 * * * * bash /h/ingest-cron.sh >> /l 2>&1 # nunchi:#816 gen=$gen_nu
17 * * * * bash /h/mempalace-refresh.sh codex /s >> /l 2>&1 # nunchi:#816 gen=$gen_nu
7 8 * * 1 bash /h/bench.sh >> /l 2>&1 # nunchi:#816 gen=$gen_nu"
cd_out="$(run_cd "$full_cron")"
ok "all-stamped current entries: seven 정상 rows" \
  'jq -e "[.rows[] | select(.klass != \"정상\")] | length == 0" <<<"$cd_out" >/dev/null'
ok "nunchi row reports all three lines current" \
  'jq -e ".rows[] | select(.item == \"cron gen nunchi\") | .status | contains(\"lines=3\")" <<<"$cd_out" >/dev/null'
ok "block-wrapped lanes count entries only, not BEGIN/END markers" \
  'jq -e ".rows[] | select(.item == \"cron gen memory-refresh\") | .status | contains(\"lines=1\")" <<<"$cd_out" >/dev/null'
ok "BEGIN/END block markers are not misread as unmanaged" \
  '! jq -e ".rows[] | select(.item == \"cron unmanaged markers\")" <<<"$cd_out" >/dev/null'
ok "cost-ledger daily+weekly lines are counted under their own lane (#1079)" \
  'jq -e ".rows[] | select(.item == \"cron gen cost-ledger\" and .klass == \"정상\") | .status | contains(\"lines=2\")" <<<"$cd_out" >/dev/null'

# The fleet's 2026-09-02 shape: stamped cost-ledger block + hand-written bare
# fleet-skills-sync line. Neither may surface as an unknown unmanaged marker;
# the bare line is an unstamped entry of a known lane instead.
cd_out="$(run_cd "# ccc-node:cost-ledger:begin
29 3 * * * bash -lc 'x' >> /l 2>&1  # ccc-node:cost-ledger gen=$gen_cl
# ccc-node:cost-ledger:end
0 5 * * * bash -lc 'S=x; python3 sync apply --ref \$S' >> /l 2>&1 # ccc-node:fleet-skills-sync")"
ok "stamped cost-ledger block is 정상, not an unknown marker" \
  '! jq -e ".rows[] | select(.item == \"cron unmanaged markers\")" <<<"$cd_out" >/dev/null && jq -e ".rows[] | select(.item == \"cron gen cost-ledger\" and .klass == \"정상\")" <<<"$cd_out" >/dev/null'
ok "hand-installed fleet-skills-sync line is an unstamped 경고 pointing at its installer" \
  'jq -e ".rows[] | select(.item == \"cron gen fleet-skills-sync\" and .klass == \"경고\") | (.status | contains(\"unstamped\")) and (.action | contains(\"install-fleet-skills-sync-cron.sh --apply\"))" <<<"$cd_out" >/dev/null'

cd_out="$(run_cd "*/30 * * * * bash -lc 'x' >> /l 2>&1  # ccc-node:memory-refresh gen=h_000000000000")"
ok "stale gen stamp is a non-fatal 경고 naming both stamps" \
  'jq -e ".rows[] | select(.item == \"cron gen memory-refresh\" and .klass == \"경고\") | .status | contains(\"gen=h_000000000000 != current gen=$gen_mr\")" <<<"$cd_out" >/dev/null'
ok "stale gen action points at the rendering installer" \
  'jq -e ".rows[] | select(.item == \"cron gen memory-refresh\") | .action | contains(\"install-memory-refresh-cron.sh --apply\")" <<<"$cd_out" >/dev/null'
ok "drift 경고 never flips the doctor exit code" \
  'jq -e ".exit == 0" <<<"$cd_out" >/dev/null'

cd_out="$(run_cd "*/10 * * * * bash /h/piri-feed.sh >> /l 2>&1 # nunchi:#816
17 * * * * bash /h/mempalace-refresh.sh piri /s >> /l 2>&1 # nunchi:#816 gen=$gen_nu")"
ok "mixed stamped+unstamped nunchi lines are 경고 unstamped" \
  'jq -e ".rows[] | select(.item == \"cron gen nunchi\" and .klass == \"경고\") | .status | contains(\"unstamped pre-#1081\")" <<<"$cd_out" >/dev/null'

cd_out="$(run_cd "45 4,5 * * * bash -lc 'x' >> /l 2>&1  # ccc-node:self-update
30 4 * * * /x/ccc-live-backups-rotate.sh >/dev/null 2>&1  # ccc-node:live-backups-rotate")"
ok "documented hand-installed markers are 정상 with labels" \
  'jq -e ".rows[] | select(.item == \"cron unmanaged markers\" and .klass == \"정상\") | .status | contains(\"ccc-node:self-update\") and contains(\"live-backups-rotate\")" <<<"$cd_out" >/dev/null'
cd_out="$(run_cd "0 23 * * * bash -lc 'x' >> /l 2>&1  # ccc-node:skill-promotion-collect
30 23 * * 0 python3 x drop-report >> /l 2>&1 # ccc-node:skill-promotion-drop-report
40 22 * * * bash -lc 'x' # ccc-node:gate-sim
*/10 * * * * /x/kimi-mail-cron.sh >> /l 2>&1 # ccc-node:kimi-mail-monitor
0 9 16,17,20,25 * * bash -lc 'x' # ccc-node:wiki-log-rotation-reminder")"
ok "2026-09-02 residual hand-installed lanes are documented 정상, not 경고" \
  '! jq -e ".rows[] | select(.item == \"cron unmanaged markers\" and .klass == \"경고\")" <<<"$cd_out" >/dev/null && jq -e ".rows[] | select(.item == \"cron unmanaged markers\" and .klass == \"정상\") | .status | contains(\"skill-promotion-collect\") and contains(\"gate-sim\") and contains(\"kimi-mail-monitor\") and contains(\"wiki-log-rotation-reminder\")" <<<"$cd_out" >/dev/null'
cd_out="$(run_cd "*/5 * * * * bash /x/ghost.sh  # ccc-node:ghost-lane")"
ok "unknown unmanaged marker is a 경고 with the label" \
  'jq -e ".rows[] | select(.item == \"cron unmanaged markers\" and .klass == \"경고\") | .status | contains(\"ccc-node:ghost-lane\")" <<<"$cd_out" >/dev/null'

# #2324: the deadline and follow-up scans are separate lanes whose markers are
# not prefixes of each other, so each row counts only its own entry and a
# stale follow-up stamp never surfaces under the deadline row.
cd_out="$(run_cd "# ccc-node:timed-test-deadline-scan:begin
20 9,13,19 * * * bash -lc 'x' >> /l 2>&1  # ccc-node:timed-test-deadline-scan gen=$gen_td
# ccc-node:timed-test-deadline-scan:end
# ccc-node:timed-followup-scan:begin
35 9 * * * bash -lc 'y' >> /l 2>&1  # ccc-node:timed-followup-scan gen=h_000000000000
# ccc-node:timed-followup-scan:end")"
ok "timed deadline and follow-up rows each count only their own entry" \
  'jq -e "[.rows[] | select(.item == \"cron gen timed-test-deadline-scan\" or .item == \"cron gen timed-followup-scan\") | .status | contains(\"lines=1\")] == [true, true]" <<<"$cd_out" >/dev/null'
ok "stale follow-up stamp is 경고 on its own row only" \
  'jq -e ".rows[] | select(.item == \"cron gen timed-followup-scan\" and .klass == \"경고\") | .action | contains(\"install-timed-followup-scan-cron.sh --apply\")" <<<"$cd_out" >/dev/null && jq -e ".rows[] | select(.item == \"cron gen timed-test-deadline-scan\" and .klass == \"정상\")" <<<"$cd_out" >/dev/null'
ok "follow-up block markers are known, not unmanaged" \
  '! jq -e ".rows[] | select(.item == \"cron unmanaged markers\")" <<<"$cd_out" >/dev/null'
cd_out="$(run_cd "# ccc-node:timed-followup-scan:begin
35 9 * * * bash -lc 'y' >> /l 2>&1  # ccc-node:timed-followup-scan gen=$gen_tf
# ccc-node:timed-followup-scan:end")"
ok "current follow-up stamp is 정상 and the deadline row stays not-installed" \
  'jq -e ".rows[] | select(.item == \"cron gen timed-followup-scan\" and .klass == \"정상\") | .status | contains(\"current\")" <<<"$cd_out" >/dev/null && jq -e ".rows[] | select(.item == \"cron gen timed-test-deadline-scan\") | .status | contains(\"not installed\")" <<<"$cd_out" >/dev/null'

# #2544: the relative scan is a third lane with its own marker; each row
# counts only its own entry and a stale relative stamp stays on its own row.
cd_out="$(run_cd "# ccc-node:timed-test-deadline-scan:begin
20 9,13,19 * * * bash -lc 'x' >> /l 2>&1  # ccc-node:timed-test-deadline-scan gen=$gen_td
# ccc-node:timed-test-deadline-scan:end
# ccc-node:timed-relative-scan:begin
25 9 * * * bash -lc 'z' >> /l 2>&1  # ccc-node:timed-relative-scan gen=h_000000000000
# ccc-node:timed-relative-scan:end")"
ok "timed deadline and relative rows each count only their own entry" \
  'jq -e "[.rows[] | select(.item == \"cron gen timed-test-deadline-scan\" or .item == \"cron gen timed-relative-scan\") | .status | contains(\"lines=1\")] == [true, true]" <<<"$cd_out" >/dev/null'
ok "stale relative stamp is 경고 on its own row only" \
  'jq -e ".rows[] | select(.item == \"cron gen timed-relative-scan\" and .klass == \"경고\") | .action | contains(\"install-timed-relative-scan-cron.sh --apply\")" <<<"$cd_out" >/dev/null && jq -e ".rows[] | select(.item == \"cron gen timed-test-deadline-scan\" and .klass == \"정상\")" <<<"$cd_out" >/dev/null'
ok "relative block markers are known, not unmanaged" \
  '! jq -e ".rows[] | select(.item == \"cron unmanaged markers\")" <<<"$cd_out" >/dev/null'
cd_out="$(run_cd "# ccc-node:timed-relative-scan:begin
25 9 * * * bash -lc 'z' >> /l 2>&1  # ccc-node:timed-relative-scan gen=$gen_tr
# ccc-node:timed-relative-scan:end")"
ok "current relative stamp is 정상" \
  'jq -e ".rows[] | select(.item == \"cron gen timed-relative-scan\" and .klass == \"정상\") | .status | contains(\"current\")" <<<"$cd_out" >/dev/null'

nolbrepo="$TMP/cron-drift-nolib"
mkdir -p "$nolbrepo/scripts" "$nolbrepo/.claude"
cp "$ROOT/scripts/install-memory-refresh-cron.sh" "$nolbrepo/scripts/"
# shellcheck disable=SC2034  # cd_out is read via eval inside ok()
cd_out="$(run_cd "*/30 * * * * bash -lc 'x' >> /l 2>&1  # ccc-node:memory-refresh gen=$gen_mr" "$nolbrepo")"
ok "incomplete checkout (lib missing) is a 경고, not a silent pass" \
  'jq -e ".rows[] | select(.item == \"cron gen memory-refresh\" and .klass == \"경고\") | .status | contains(\"cannot recompute current stamp\")" <<<"$cd_out" >/dev/null'


# Static backstop: a new probe added later must not reintroduce bare-exec.
ok "no repo script is subprocess-exec'd without an explicit interpreter" \
  '! grep -nE "subprocess\.(run|check_output|Popen)\(\[str\(" "$ROOT/scripts/ccc_doctor.py"'

# --- managed skills/agents/commands drift (#1037) ----------------------------
# setup.sh installs the skills/commands/agents trees; doctor watches them all,
# so a stale skill, agent or slash command is invisible to neither /doctor nor
# self-update's check.sh, which delegates to doctor. These fixtures pin the
# watch and, just as importantly, the cases that must NOT fire.
mt="$(make_fixture managed-trees standalone)"
mkdir -p "$mt/repo/claude/commands" "$mt/repo/skills/demo" "$mt/repo/skills/shared-demo" \
         "$mt/repo/claude/agents"
printf '# demo command\n' > "$mt/repo/claude/commands/demo.md"
printf '# demo skill\n'   > "$mt/repo/skills/demo/SKILL.md"
printf '# shared skill\n' > "$mt/repo/skills/shared-demo/SKILL.md"
install_managed_trees "$mt"

out="$(run_doctor "$mt")"; rc=$?
ok "fully installed managed trees are 정상" \
  '[ "$rc" = 0 ] && grep -q "정상.*commands/demo.md" <<<"$out" && grep -q "정상.*skills/demo/SKILL.md" <<<"$out"'
ok "the second unified-root skill (skills/shared-demo) is watched too" \
  'grep -q "skills/shared-demo/SKILL.md" <<<"$out"'

# A node-local skill setup.sh never installs must never be reported.
mkdir -p "$mt/home/.claude/skills/node-local-only"
printf '# local\n' > "$mt/home/.claude/skills/node-local-only/SKILL.md"
out="$(run_doctor "$mt")"
ok "node-local skills are not reported" '! grep -q "node-local-only" <<<"$out"'

printf '# demo skill drifted\n' > "$mt/home/.claude/skills/demo/SKILL.md"
out="$(run_doctor "$mt")"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "a drifted managed skill is caught" \
  '[ "$rc" != 0 ] && grep -q "교정가능.*skills/demo/SKILL.md.*drifted" <<<"$out"'
# Repair must stay with setup.sh: doctor's --fix path refuses these paths, so
# pointing at it would hand the operator a command that cannot work.
ok "drifted managed files are told to run setup.sh, not doctor --fix" \
  'grep -q "skills/demo/SKILL.md" <<<"$out" && grep -qE "skills/demo/SKILL.md.*setup\.sh" <<<"$out"'
ok "doctor --fix does not claim it can repair managed trees" \
  '! grep -q "skills/demo" <<<"$(run_doctor "$mt" --fix --scope=files)"'

rm -f "$mt/home/.claude/commands/demo.md"
out="$(run_doctor "$mt")"
ok "a missing managed command is caught" \
  'grep -q "교정가능.*commands/demo.md.*missing" <<<"$out"'

# The a2a-* roster is a worker-role capability; a broker/unconfigured node
# deliberately has none, and reporting them missing there is a false alarm.
printf '# worker agent\n' > "$mt/repo/claude/agents/a2a-demo.md"
printf '# plain agent\n'  > "$mt/repo/claude/agents/plain-demo.md"
out="$(run_doctor "$mt")"
ok "role-gated a2a agents are not expected on a non-worker node" \
  '! grep -q "a2a-demo.md" <<<"$out"'
ok "node-agnostic agents are still watched" \
  'grep -q "agents/plain-demo.md.*missing" <<<"$out"'

mkdir -p "$mt/home/.claude/agents"
printf '%s\n' worker > "$mt/home/.claude/a2a-role"
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(run_doctor "$mt")"
ok "the persisted worker marker opts the roster back in" \
  'grep -q "agents/a2a-demo.md.*missing" <<<"$out"'

# --- worker Claude CLI floor (a2a-nexus#2275) ---------------------------------
# End-to-end through the wrapper and --json: a model pin that needs a newer
# Claude Code than the host CLI / runner image surfaces as 경고 rows, never a
# non-zero exit, and never echoes the secret-bearing env file. Verdict details
# live in scripts/ccc_doctor_cli_floor_test.py.
cf="$(make_fixture cli-floor standalone)"
mkdir -p "$cf/bin"
printf '#!/usr/bin/env bash\necho "2.1.274 (Claude Code)"\n' > "$cf/bin/claude"
chmod +x "$cf/bin/claude"
cat > "$cf/worker.env" <<'EOF'
A2A_BROKER_TOKEN=SENSITIVE_WORKER_TOKEN_MARKER
A2A_CLAUDE_MODEL=claude-opus-5-5
A2A_DOCKER_RUNNER_IMAGE=a2a-docker-runner-claude:cf2c218-claude-2.1.236
EOF
cf_json() {
  CCC_DOCTOR_WORKER_ENV_FILE="$cf/worker.env" CCC_DOCTOR_CLAUDE_BIN="$cf/bin/claude" \
    CCC_DOCTOR_DOCKER_BIN="$cf/bin/no-docker" run_doctor "$cf" --json
}
cf_out="$(cf_json)"
# shellcheck disable=SC2034  # cf_rc is read via eval inside ok()
cf_rc=$?
ok "floor unmet on host is a 경고 with the npm hint" \
  'jq -e ".rows[] | select(.item == \"worker claude cli floor (host)\" and .class == \"경고\") | (.status | contains(\"host=2.1.274\")) and (.action | contains(\"@anthropic-ai/claude-code@2.1.280\"))" <<<"$cf_out" >/dev/null'
ok "floor unmet in the runner image tag is a 경고 even without docker" \
  'jq -e ".rows[] | select(.item == \"worker claude cli floor (runner image)\" and .class == \"경고\") | .status | contains(\"runner=2.1.236 via tag\")" <<<"$cf_out" >/dev/null'
ok "CLI floor 경고 does not flip the exit code" '[ "$cf_rc" = 0 ]'
ok "worker env secrets never reach the report" '! grep -q SENSITIVE_WORKER_TOKEN_MARKER <<<"$cf_out"'
# shellcheck disable=SC2034  # cf_out is read via eval inside ok()
cf_out="$(run_doctor "$cf" --json)"
ok "no worker env file is 해당 없음, not a finding" \
  'jq -e ".rows[] | select(.item == \"worker claude cli floor\" and .class == \"정상\") | .status | contains(\"해당 없음\")" <<<"$cf_out" >/dev/null'

# --- dns resolver mode (#2207) ----------------------------------------------
# A tailscale-written /etc/resolv.conf that only lists MagicDNS is the shape
# that turned three fleet reboots into node-wide SERVFAIL (#2207); the doctor
# must warn on it before the reboot, stay 정상 on the resolved stub, and treat
# a node without tailscale state as 해당 없음. The resolution probe is pointed
# at a fake getent so the fixture never touches the network.
dn="$(make_fixture dns-mode standalone)"
mkdir -p "$dn/bin" "$dn/etc/systemd/resolve"
printf '#!/usr/bin/env bash\n[ "$2" = "api.telegram.org" ] && echo "149.154.166.110 api.telegram.org"\n' > "$dn/bin/getent-ok"
printf '#!/usr/bin/env bash\nexit 2\n' > "$dn/bin/getent-fail"
printf '#!/usr/bin/env bash\nprintf "Global: 100.100.100.100 fd7a:115c:a1e0::53\\nLink 2 (eth0): 1.1.1.1 8.8.8.8\\nLink 4 (tailscale0): 100.100.100.100\\n"\n' > "$dn/bin/resolvectl-up"
printf '#!/usr/bin/env bash\nprintf "Global: 100.100.100.100\\nLink 4 (tailscale0): 100.100.100.100\\n"\n' > "$dn/bin/resolvectl-none"
chmod +x "$dn/bin/"*
: > "$dn/tailscaled.state"
printf '# resolv.conf(5) file generated by tailscale\nnameserver 100.100.100.100\nnameserver fd7a:115c:a1e0::53\nsearch tail1546e7.ts.net\n' > "$dn/resolv.tailscale"
printf 'nameserver 127.0.0.53\noptions edns0 trust-ad\n' > "$dn/etc/systemd/resolve/stub-resolv.conf"
ln -s "$dn/etc/systemd/resolve/stub-resolv.conf" "$dn/resolv.stub"
printf 'nameserver 1.1.1.1\nnameserver 8.8.8.8\n' > "$dn/resolv.plain"
dn_json() { # <resolv> <getent> <resolvectl> [state] — probe host re-enabled per case (file default is off)
  CCC_DOCTOR_RESOLV_CONF="$1" CCC_DOCTOR_GETENT_BIN="$2" CCC_DOCTOR_RESOLVECTL_BIN="$3" \
    CCC_DOCTOR_TAILSCALE_STATE="${4:-$dn/tailscaled.state}" \
    CCC_DOCTOR_DNS_PROBE_HOST="${DN_PROBE_HOST-api.telegram.org}" run_doctor "$dn" --json
}
dn_out="$(dn_json "$dn/resolv.tailscale" "$dn/bin/getent-fail" "$dn/bin/resolvectl-up")"
# shellcheck disable=SC2034  # dn_rc is read via eval inside ok()
dn_rc=$?
ok "tailscale-written resolv.conf with MagicDNS only is a 경고 naming the reboot failure" \
  'jq -e ".rows[] | select(.item == \"dns resolver mode\" and .class == \"경고\") | (.status | contains(\"tailscale-written\") and contains(\"SERVFAIL\")) and (.action | contains(\"stub-resolv.conf\") and contains(\"#2207\"))" <<<"$dn_out" >/dev/null'
ok "a failing resolution probe is a 경고 pointing at the mode row" \
  'jq -e ".rows[] | select(.item == \"dns resolution\" and .class == \"경고\") | .action | contains(\"dns resolver mode\")" <<<"$dn_out" >/dev/null'
ok "no upstream row when resolved does not own the file" \
  '! jq -e ".rows[] | select(.item == \"dns upstream\")" <<<"$dn_out" >/dev/null'
ok "dns 경고 does not flip the exit code" '[ "$dn_rc" = 0 ]'
dn_out="$(dn_json "$dn/resolv.stub" "$dn/bin/getent-ok" "$dn/bin/resolvectl-up")"
ok "resolved stub symlink is 정상" \
  'jq -e ".rows[] | select(.item == \"dns resolver mode\" and .class == \"정상\") | .status | contains(\"systemd-resolved stub\")" <<<"$dn_out" >/dev/null'
ok "upstream besides MagicDNS is 정상 and names it" \
  'jq -e ".rows[] | select(.item == \"dns upstream\" and .class == \"정상\") | .status | contains(\"1.1.1.1\")" <<<"$dn_out" >/dev/null'
ok "resolving probe is 정상" \
  'jq -e ".rows[] | select(.item == \"dns resolution\" and .class == \"정상\")" <<<"$dn_out" >/dev/null'
dn_out="$(dn_json "$dn/resolv.stub" "$dn/bin/getent-ok" "$dn/bin/resolvectl-none")"
ok "stub without any upstream besides MagicDNS is a 경고 with the drop-in hint" \
  'jq -e ".rows[] | select(.item == \"dns upstream\" and .class == \"경고\") | .action | contains(\"10-upstream.conf\")" <<<"$dn_out" >/dev/null'
dn_out="$(dn_json "$dn/resolv.plain" "$dn/bin/getent-ok" "$dn/bin/resolvectl-up")"
ok "plain file with a real upstream is 정상" \
  'jq -e ".rows[] | select(.item == \"dns resolver mode\" and .class == \"정상\") | .status | contains(\"1.1.1.1\")" <<<"$dn_out" >/dev/null'
dn_out="$(dn_json "$dn/resolv.tailscale" "$dn/bin/getent-ok" "$dn/bin/resolvectl-up" "$dn/no-such-state")"
ok "no tailscale state is 해당 없음 even on a MagicDNS-only file" \
  'jq -e ".rows[] | select(.item == \"dns resolver mode\" and .class == \"정상\") | .status | contains(\"해당 없음\")" <<<"$dn_out" >/dev/null'
# #2268: /var/lib/tailscale is 0700 root, so a non-root doctor (User=<user> bridge)
# got PermissionError from Path.exists() and the whole run aborted with a
# traceback. A 000 directory reproduces that for a non-root user; root bypasses
# directory permissions, so the case is skipped there.
mkdir -p "$dn/locked" && : > "$dn/locked/tailscaled.state" && chmod 000 "$dn/locked"
if [ "$(id -u)" != 0 ]; then
  dn_out="$(dn_json "$dn/resolv.stub" "$dn/bin/getent-ok" "$dn/bin/resolvectl-up" "$dn/locked/tailscaled.state" 2>"$dn/locked.err")"
  # shellcheck disable=SC2034  # dn_rc is read via eval inside ok()
  dn_rc=$?
  ok "unreadable tailscale state does not abort the doctor (#2268)" \
    '[ "$dn_rc" = 0 ] && ! grep -q Traceback "$dn/locked.err" && jq -e ".rows[] | select(.item == \"dns resolution\")" <<<"$dn_out" >/dev/null'
  ok "unreadable tailscale state with a clean resolv.conf is a 확인 불가 경고" \
    'jq -e ".rows[] | select(.item == \"dns resolver mode\" and .class == \"경고\") | (.status | contains(\"확인 불가\") and contains(\"systemd-resolved stub\")) and (.action | contains(\"#2268\"))" <<<"$dn_out" >/dev/null'
  # shellcheck disable=SC2034  # dn_out is read via eval inside ok()
  dn_out="$(dn_json "$dn/resolv.tailscale" "$dn/bin/getent-ok" "$dn/bin/resolvectl-up" "$dn/locked/tailscaled.state")"
  ok "unreadable tailscale state still flags the #2207 MagicDNS-only shape" \
    'jq -e ".rows[] | select(.item == \"dns resolver mode\" and .class == \"경고\") | (.status | contains(\"tailscale-written\") and contains(\"SERVFAIL\"))" <<<"$dn_out" >/dev/null'
else
  echo "skip: #2268 unreadable-state cases need a non-root user"
fi
chmod 700 "$dn/locked"
# shellcheck disable=SC2034  # dn_out is read via eval inside ok()
dn_out="$(DN_PROBE_HOST='' dn_json "$dn/resolv.stub" "$dn/bin/getent-fail" "$dn/bin/resolvectl-up")"
ok "empty probe host disables the resolution probe" \
  'jq -e ".rows[] | select(.item == \"dns resolution\" and .class == \"정상\") | .status | contains(\"해당 없음\")" <<<"$dn_out" >/dev/null'

# --- timezone database (#2815) ----------------------------------------------
# A node without a time zone database (Termux) rejected `agent-cron add
# --timezone Asia/Seoul` as "unknown timezone". PYTHONTZPATH='' makes Python
# ignore the OS database, which reproduces that node unless the tzdata package
# happens to be installed here. The row must be a non-fatal 경고 that names the
# remedy; with the host's database it is 정상.
tzf="$(make_fixture tz-database standalone)"
# shellcheck disable=SC2034  # tz_out is read via eval inside ok()
tz_out="$(run_doctor "$tzf" --json)"
if python3 -c 'import zoneinfo; zoneinfo.ZoneInfo("Etc/UTC")' 2>/dev/null; then
  ok "timezone database row is 정상 when IANA names resolve" \
    'jq -e ".rows[] | select(.item == \"timezone database\" and .class == \"정상\") | .status == \"zones=available\"" <<<"$tz_out" >/dev/null'
else
  echo "skip: this host has no time zone database (정상 case)"
fi
if PYTHONTZPATH='' python3 -c 'import zoneinfo; zoneinfo.ZoneInfo("Etc/UTC")' 2>/dev/null; then
  echo "skip: the tzdata package is installed; cannot simulate a node without a database"
else
  # shellcheck disable=SC2034  # tz_out is read via eval inside ok()
  tz_out="$(PYTHONTZPATH='' run_doctor "$tzf" --json)"
  ok "missing timezone database is a 경고 naming tzdata and the rejected flag" \
    'jq -e ".rows[] | select(.item == \"timezone database\" and .class == \"경고\") | (.status | contains(\"only UTC resolves\")) and (.action | contains(\"tzdata\") and contains(\"--timezone\"))" <<<"$tz_out" >/dev/null'
fi

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
