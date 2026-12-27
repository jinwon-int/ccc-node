#!/usr/bin/env bash
# Hermetic tests for install-fleet-skills-sync-cron.sh.
# Uses a stub crontab (CCC_CRONTAB_CMD) backed by a temp file, so no real
# crontab is touched and the suite is platform-independent (Linux + Termux).
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
INSTALLER="$ROOT/scripts/install-fleet-skills-sync-cron.sh"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/ccc-cron-test.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

export FAKE_CRON="$TMP/crontab.txt"
: > "$FAKE_CRON"

# Stub crontab: `-l` prints the file, `-` overwrites it from stdin.
STUB="$TMP/crontab-stub.sh"
BASH_BIN="$(command -v bash)"
cat > "$STUB" <<STUBEOF
#!$BASH_BIN
f="\${FAKE_CRON:?}"
case "\${1:-}" in
  -l) [ -s "\$f" ] && cat "\$f" || exit 1 ;;
  -)  cat > "\$f" ;;
  *)  exit 2 ;;
esac
STUBEOF
chmod +x "$STUB"
export CCC_CRONTAB_CMD="$STUB"
export CCC_CLAUDE_DIR="$TMP/claude"
export CCC_STATE_DIR="$CCC_CLAUDE_DIR/state"
mkdir -p "$CCC_CLAUDE_DIR/hooks" "$CCC_CLAUDE_DIR/state"
: > "$CCC_CLAUDE_DIR/hooks/ccc-fleet-skills-sync.py"

pass=0; fail=0
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }
marker_count() { grep -E "# ccc-node:fleet-skills-sync gen=h_" "$FAKE_CRON" 2>/dev/null | wc -l | tr -d ' '; }
block_count() { grep -cF "# ccc-node:fleet-skills-sync:begin" "$FAKE_CRON" 2>/dev/null | head -1; }

# dry-run does not mutate the crontab
out="$(bash "$INSTALLER" --dry-run 2>&1)"; rc=$?
ok "dry-run exits 0" '[ "$rc" = 0 ]'
ok "dry-run announces install" 'grep -q "would install" <<<"$out"'
ok "dry-run does not write crontab" '[ "$(marker_count)" = 0 ]'

# apply installs exactly one entry line inside one managed block (#1077)
out="$(bash "$INSTALLER" --apply 2>&1)"; rc=$?
ok "apply exits 0" '[ "$rc" = 0 ]'
ok "apply installs one marker line" '[ "$(marker_count)" = 1 ]'
ok "apply wraps the entry in a managed block" '[ "$(block_count)" = 1 ] && grep -qF "# ccc-node:fleet-skills-sync:end" "$FAKE_CRON"'
ok "installed line carries default schedule" 'grep -qF "0 5 * * *" "$FAKE_CRON"'
ok "installed line loads login PATH via bash -lc" 'grep -qF "bash -lc" "$FAKE_CRON"'
ok "installed line resolves the exact ref at fire time" 'grep -qF "git ls-remote \"https://github.com/jinwon-int/fleet-skills.git\" \"main\" | cut -f1" "$FAKE_CRON"'
ok "installed line applies the resolved ref" 'grep -qF "ccc-fleet-skills-sync.py\" apply --ref \"\$S\"" "$FAKE_CRON"'
ok "installed line applies only a resolved ref (offline)" 'grep -qF "if [ -n \"\$S\" ]; then CCC_CLAUDE_DIR=" "$FAKE_CRON"'
ok "installed line pins CCC_CLAUDE_DIR for the sync" 'grep -qF "CCC_CLAUDE_DIR=\"$CCC_CLAUDE_DIR\" python3" "$FAKE_CRON"'
ok "installed line runs the skill-listing policy after the sync (#2011)" \
  'grep -qF "record-ref-failure; fi; rc=\$?; [ -f \"$CCC_CLAUDE_DIR/hooks/ccc-skill-listing-policy.py\" ] && CCC_CLAUDE_DIR=\"$CCC_CLAUDE_DIR\" python3 \"$CCC_CLAUDE_DIR/hooks/ccc-skill-listing-policy.py\" apply --quiet; exit \$rc" "$FAKE_CRON"'

# Fire-time behavior of the rendered body (#2011): the policy runs even when the
# sync fails, and the entry still reports the SYNC's exit status.
fire_dir="$TMP/fire"; mkdir -p "$fire_dir/bin"
printf '#!/usr/bin/env bash\nprintf "%%s\\trefs/heads/main\\n" 0123456789012345678901234567890123456789\n' > "$fire_dir/bin/git"
chmod +x "$fire_dir/bin/git"
printf 'import sys\nopen(%s, "a").write("sync\\n")\nsys.exit(3)\n' "'$fire_dir/calls'" > "$fire_dir/sync.py"
printf 'open(%s, "a").write("policy\\n")\n' "'$fire_dir/calls'" > "$fire_dir/policy.py"
fire_cron="$TMP/fire.cron"
CCC_FLEET_SKILLS_SYNC_CMD="$fire_dir/sync.py" \
  CCC_SKILL_LISTING_POLICY_CMD="$fire_dir/policy.py" \
  bash "$INSTALLER" --dry-run 2>/dev/null | grep -F "# ccc-node:fleet-skills-sync gen=" > "$fire_cron"
fire_body="$(sed -E "s/^.*bash -lc '(.*)' >> .*$/\\1/" "$fire_cron")"
PATH="$fire_dir/bin:$PATH" bash -c "$fire_body" >/dev/null 2>&1
# shellcheck disable=SC2034  # fire_rc is read via eval inside ok()
fire_rc=$?
ok "fired entry runs sync then policy" '[ "$(tr "\n" " " < "$fire_dir/calls" 2>/dev/null)" = "sync policy " ]'
ok "fired entry keeps the sync exit status" '[ "$fire_rc" = 3 ]'

# #3366: the lookup is retried, and a run that never gets a SHA is recorded.
printf 'import sys\nopen(%s, "a").write(" ".join(sys.argv[1:]) + "\\n")\nsys.exit(2 if sys.argv[1] == "record-ref-failure" else 0)\n' "'$fire_dir/calls'" > "$fire_dir/sync.py"
printf '#!/usr/bin/env bash\necho "sleep $1" >> "%s"\n' "$fire_dir/calls" > "$fire_dir/bin/sleep"
cat > "$fire_dir/bin/git" <<GITEOF
#!/usr/bin/env bash
echo lookup >> "$fire_dir/calls"
[ "\$(grep -c lookup "$fire_dir/calls")" -ge "\${GIT_OK_AT:-99}" ] || exit 128
printf '0123456789012345678901234567890123456789\trefs/heads/main\n'
GITEOF
chmod +x "$fire_dir/bin/sleep" "$fire_dir/bin/git"
fire() { : > "$fire_dir/calls"; PATH="$fire_dir/bin:$PATH" bash -c "$fire_body" >/dev/null 2>&1; }
GIT_OK_AT=2 fire; fire_rc=$?
ok "a lookup that recovers is applied, with no failure recorded" \
  '[ "$fire_rc" = 0 ] && [ "$(tr "\n" "," < "$fire_dir/calls")" = "lookup,sleep 30,lookup,apply --ref 0123456789012345678901234567890123456789,policy," ]'
GIT_OK_AT=99 fire
# shellcheck disable=SC2034  # fire_rc is read via eval inside ok()
fire_rc=$?
ok "a lookup that never succeeds is recorded after three tries" \
  '[ "$fire_rc" = 2 ] && [ "$(tr "\n" "," < "$fire_dir/calls")" = "lookup,sleep 30,lookup,sleep 30,lookup,record-ref-failure,policy," ]'

# generation stamp (#1081)
# shellcheck source=/dev/null
. "$ROOT/scripts/lib/installer-gen-stamp.sh"
# shellcheck disable=SC2034  # want_gen is read via eval inside ok()
want_gen="$(ccc_installer_gen_stamp_auto "$INSTALLER")"
ok "installed line carries gen stamp" 'grep -qE "# ccc-node:fleet-skills-sync gen=h_[0-9a-f]{12}$" "$FAKE_CRON"'
ok "gen stamp matches installer content" 'grep -qF "gen=$want_gen" "$FAKE_CRON"'
ok "gen inputs include the shared cron lib" 'grep -q "lib/installer-cron-common.sh" <<<"$(ccc_installer_gen_inputs "$INSTALLER")"'
ok "BEGIN/END block markers stay unstamped" '! grep -qE "fleet-skills-sync:(begin|end) gen=" "$FAKE_CRON"'

# idempotent: re-apply keeps a single line
bash "$INSTALLER" --apply >/dev/null 2>&1
ok "re-apply stays idempotent (one line)" '[ "$(marker_count)" = 1 ]'
ok "re-apply keeps the same gen stamp" 'grep -qF "gen=$want_gen" "$FAKE_CRON"'

# custom schedule + repo override replace, still single line
CCC_FLEET_SKILLS_REPO="https://example.invalid/x.git" bash "$INSTALLER" --apply --schedule "3 * * * *" >/dev/null 2>&1
ok "custom schedule still single line" '[ "$(marker_count)" = 1 ]'
ok "custom schedule applied" 'grep -qF "3 * * * *" "$FAKE_CRON"'
ok "repo override applied" 'grep -qF "example.invalid/x.git" "$FAKE_CRON"'

# install record (#1081 phase 2)
# shellcheck disable=SC2034  # REC is read via eval inside ok()
REC="$CCC_CLAUDE_DIR/state/install-fleet-skills-sync-cron.json"
ok "apply writes an install record" '[ -f "$REC" ]'
ok "record carries schema/marker/gen" 'jq -e ".schema==\"ccc.install-record.v1\" and .marker==\"# ccc-node:fleet-skills-sync\" and .gen==\"$want_gen\"" "$REC" >/dev/null'
ok "record argv materializes the resolved schedule" 'jq -e ".argv == [\"--apply\",\"--schedule\",\"3 * * * *\"]" "$REC" >/dev/null'
ok "record is owner-only" '[ "$(stat -c %a "$REC")" = 600 ]'

# a pre-existing unrelated cron line is preserved
printf '0 4 * * * echo keepme\n' >> "$FAKE_CRON"
bash "$INSTALLER" --apply >/dev/null 2>&1
ok "unrelated cron line preserved" 'grep -qF "echo keepme" "$FAKE_CRON"'
ok "still one marker line after preserve" '[ "$(marker_count)" = 1 ]'

# remove takes the marker line out, keeps the unrelated one
bash "$INSTALLER" --apply --remove >/dev/null 2>&1
ok "remove deletes marker line" '[ "$(marker_count)" = 0 ]'
ok "remove deletes the block markers too" '! grep -qF "# ccc-node:fleet-skills-sync:begin" "$FAKE_CRON"'
ok "remove keeps unrelated line" 'grep -qF "echo keepme" "$FAKE_CRON"'
ok "remove drops the install record" '[ ! -f "$REC" ]'

# legacy migration (#1077): the fleet's hand-installed bare line (no gen, no
# block — exactly what the 12 nodes carried on 2026-09-02) is folded into a block
printf '%s\n' "0 5 * * * bash -lc 'S=\$(git ls-remote https://github.com/jinwon-int/fleet-skills.git main | cut -f1); for P in \$HOME/ccc-node /opt/ccc-node /root/ccc-node; do [ -f \"\$P/scripts/ccc-fleet-skills-sync.py\" ] && python3 \"\$P/scripts/ccc-fleet-skills-sync.py\" apply --ref \"\$S\" && break; done' >> \$HOME/.claude/state/fleet-skills-sync.cron.log 2>&1 # ccc-node:fleet-skills-sync" '0 4 * * * echo keepme2' > "$FAKE_CRON"
bash "$INSTALLER" --apply >/dev/null 2>&1
ok "legacy hand-installed line is migrated into a block" '[ "$(marker_count)" = 1 ] && [ "$(block_count)" = 1 ]'
ok "legacy checkout-loop body is gone" '! grep -qF "for P in" "$FAKE_CRON"'
ok "migration preserves unrelated lines" 'grep -qF "echo keepme2" "$FAKE_CRON"'
ok "no bare marker line survives migration" '[ "$(grep -cE "# ccc-node:fleet-skills-sync$" "$FAKE_CRON")" = 0 ]'

# corrupt managed block fails closed (#1077)
printf '%s\n' '# ccc-node:fleet-skills-sync:begin' '0 5 * * * dangling  # ccc-node:fleet-skills-sync gen=h_000000000000' > "$FAKE_CRON"
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(bash "$INSTALLER" --apply 2>&1)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "corrupt managed block exits 4" '[ "$rc" = 4 ]'
ok "corrupt managed block is reported" 'grep -q "corrupt managed schedule block" <<<"$out"'

# --- #1705: --danso-state-dir baking, inheritance, validation, record argv ---

# reset state: the corrupt-block test above leaves an unusable crontab
: > "$FAKE_CRON"; rm -f "$REC"

# explicit flag bakes CCC_DANSO_STATE_DIR into the entry
bash "$INSTALLER" --apply --danso-state-dir /var/lib/ccc-danso/node >/dev/null 2>&1
ok "danso flag installs single line" '[ "$(marker_count)" = 1 ]'
ok "danso state dir baked into the entry" 'grep -qF "CCC_DANSO_STATE_DIR=\"/var/lib/ccc-danso/node\" CCC_CLAUDE_DIR" "$FAKE_CRON"'

# record argv materializes the resolved danso state dir (#1081 replay)
ok "record argv carries --danso-state-dir" 'jq -e ".argv == [\"--apply\",\"--schedule\",\"0 5 * * *\",\"--danso-state-dir\",\"/var/lib/ccc-danso/node\"]" "$REC" >/dev/null'

# inheritance: flag unset but env set -> env value baked
CCC_DANSO_STATE_DIR=/var/lib/ccc-danso/inherited bash "$INSTALLER" --apply >/dev/null 2>&1
ok "inherited CCC_DANSO_STATE_DIR baked" 'grep -qF "CCC_DANSO_STATE_DIR=\"/var/lib/ccc-danso/inherited\"" "$FAKE_CRON"'
ok "inherited case also lands in record argv" 'jq -e ".argv[-2:] == [\"--danso-state-dir\",\"/var/lib/ccc-danso/inherited\"]" "$REC" >/dev/null'

# nothing set anywhere -> no danso env in the line, no argv entry
bash "$INSTALLER" --apply >/dev/null 2>&1
ok "no danso env when unset everywhere" '! grep -qF "CCC_DANSO_STATE_DIR=" "$FAKE_CRON"'
ok "default argv has no danso entry" 'jq -e ".argv == [\"--apply\",\"--schedule\",\"0 5 * * *\"]" "$REC" >/dev/null'

# invalid explicit flag fails closed (exit 2, crontab untouched)
out="$(bash "$INSTALLER" --apply --danso-state-dir relative/path 2>&1)"; rc=$?
ok "relative --danso-state-dir exits 2" '[ "$rc" = 2 ]'
ok "relative --danso-state-dir reported" 'grep -q "invalid --danso-state-dir" <<<"$out"'
ok "failed validation leaves crontab intact" '[ "$(marker_count)" = 1 ]'
out="$(bash "$INSTALLER" --apply --danso-state-dir '/tmp/x$(pwd)' 2>&1)"; rc=$?
ok "dollar in --danso-state-dir exits 2" '[ "$rc" = 2 ]'

# invalid inherited value warns, installs, and omits the env
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(CCC_DANSO_STATE_DIR='bad $path' bash "$INSTALLER" --apply 2>&1)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "invalid inherited env still exits 0" '[ "$rc" = 0 ]'
ok "invalid inherited env warns" 'grep -q "ignoring invalid inherited CCC_DANSO_STATE_DIR" <<<"$out"'
ok "invalid inherited env not baked" '! grep -qF "CCC_DANSO_STATE_DIR=" "$FAKE_CRON"'
ok "install after warning stays single line" '[ "$(marker_count)" = 1 ]'

# both quote flavors and backslash are rejected (single quote would break the
# outer bash -lc single-quoted body; backslash is an escape metachar)
bq="/tmp/it's/x"
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(bash "$INSTALLER" --apply --danso-state-dir "$bq" 2>&1)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "single quote in --danso-state-dir exits 2" '[ "$rc" = 2 ]'
bs='/tmp/a\b'
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(bash "$INSTALLER" --apply --danso-state-dir "$bs" 2>&1)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "backslash in --danso-state-dir exits 2" '[ "$rc" = 2 ]'
ok "metachar rejections leave crontab intact" '[ "$(marker_count)" = 1 ]'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
