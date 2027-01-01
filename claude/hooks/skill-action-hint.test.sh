#!/usr/bin/env bash
# Tests for skill-action-hint.sh — the PostToolUse(Bash) skill hint (#3403).
# Hermetic: private HOME, state and transcript. Asserts which commands count,
# once per session and skill, the silent cases, the body-free ledger, fail-open.
# shellcheck disable=SC2034,SC2016  # values are read via eval inside ok(); literal $ in payloads
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
HOOK="$HERE/skill-action-hint.sh"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$HERE/lib/test-stub.sh"
ccc_test_reset_hook_env
pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }

export HOME="$TMP/home" CCC_CLAUDE_DIR="$TMP/home/.claude" CCC_STATE_DIR="$TMP/state"
unset CCC_SKILL_ACTION_HINT CLAUDE_CODE_ENTRYPOINT
SK="$CCC_CLAUDE_DIR/skills"
for s in gh-pr-flow bridge-safe-detached-run; do mkdir -p "$SK/$s"; echo x > "$SK/$s/SKILL.md"; done
LEDGER="$CCC_STATE_DIR/skill-router/action-hints.jsonl"
TR="$TMP/transcript.jsonl"; : > "$TR"
n=0
run() { # run <command> [session] [extra jq] -> $out $rc; a fresh session unless named
  n=$((n+1))
  out="$(jq -nc --arg c "$1" --arg s "${2:-fresh-$n}" --arg t "$TR" \
    "{hook_event_name:\"PostToolUse\", tool_name:\"Bash\", session_id:\$s, transcript_path:\$t, tool_input:{command:\$c}, tool_response:{}} ${3:-}" \
    | bash "$HOOK" 2>"$TMP/err")"; rc=$?
}
hint() { jq -r '.hookSpecificOutput.additionalContext // empty' <<<"$out" 2>/dev/null; }
says() { grep -qF "\`$1\`" <<<"$(hint)"; }

# ---- commands that count -------------------------------------------------------------
while IFS= read -r c; do
  run "$c"; ok "branch work: $c" '[ "$rc" = 0 ] && says gh-pr-flow'
done <<'CMDS'
git switch -c feat/x
git switch --quiet -c feat/x origin/main
git checkout -b feat/x
git -C /srv/repo checkout -q -B feat/x
git worktree add -q -b feat/x /w origin/main
cd /srv/repo && git fetch -q && git switch -c feat/x
git -C "$REPO" switch -c feat/x
if true; then git push -u origin HEAD; fi
GIT_TRACE=0 git push
(git push origin feat/x)
CMDS
while IFS= read -r c; do
  run "$c"; ok "detached run: $c" '[ "$rc" = 0 ] && says bridge-safe-detached-run'
done <<'CMDS'
systemd-run --unit job --collect /bin/true
sudo -n systemd-run --on-active=5m /bin/true
cd /tmp; systemd-run --user --unit "job-$N" bash -c 'echo hi'
ssh -o BatchMode=yes host-a 'chmod 700 /x.sh && systemd-run --unit=job /x.sh'
timeout 60 ssh host-a "systemd-run --unit job /x.sh"
for h in a b; do ssh "$h" "rm -f /l; sudo -n systemd-run --unit=job /x.sh"; done
CMDS
ok "the output names its event and is valid JSON" 'jq -e ".hookSpecificOutput.hookEventName == \"PostToolUse\"" <<<"$out" >/dev/null'

# ---- commands that do not ------------------------------------------------------------
while IFS= read -r c; do
  run "$c"; ok "silent: $c" '[ "$rc" = 0 ] && [ -z "$out" ]'
done <<'CMDS'
git switch main
git checkout -- file.txt
git worktree add --detach /w 0123abc
git worktree list
git push origin --delete feat/x
git push --tags
git push --dry-run
echo "git switch -c feat/x"
git commit -m "docs: run git push; git switch -c feat/x afterwards"
grep -rn systemd-run docs
systemctl status systemd-run-job
systemd-run --help
echo 'git push' | cat
ssh host-a 'journalctl -o cat | grep -E "sudo|systemd-run|drill"'
ssh host-a 'git switch -c feat/x'
echo 'systemd-run --unit job /x.sh'
CMDS
run $'cat > note.md <<\'EOF\'\ngit switch -c feat/x\nsystemd-run --unit a true\nEOF\nls'
ok "silent: a heredoc body that shows the commands" '[ "$rc" = 0 ] && [ -z "$out" ]'
run $'cat > note.md <<EOF\ntext\nEOF\ngit push -u origin HEAD'
ok "a command after a heredoc still counts" 'says gh-pr-flow'
run $'ssh host-a \'bash -s\' <<\'EOF\'\nset -e\nsystemd-run --unit job /x.sh\nEOF'
ok "a script sent to another host over ssh counts" 'says bridge-safe-detached-run'

# ---- once per session and skill ------------------------------------------------------
run 'git switch -c a' s1; ok "first branch in a session: hint" 'says gh-pr-flow'
run 'git switch -c b' s1; ok "second branch: silent" '[ -z "$out" ]'
run 'git push' s1; ok "push after a branch hint: silent" '[ -z "$out" ]'
run 'systemd-run true' s1; ok "another skill in the same session: hint" 'says bridge-safe-detached-run'
run 'git switch -c a' s1x; ok "a session whose id only starts alike is separate" 'says gh-pr-flow'

# ---- the skill is already open -------------------------------------------------------
opened() { # opened <label> <transcript line> <command> <session>
  printf '%s\n' "$2" > "$TR"; run "$3" "$4"
  ok "already open ($1): silent, recorded as hinted=false" \
    '[ -z "$out" ] && jq -se --arg s "'"$4"'" "[.[]|select(.session==\$s)] | length == 1 and .[0].hinted == false" "$LEDGER" >/dev/null'
}
opened "Skill tool" '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"t","name":"Skill","input":{"skill":"gh-pr-flow"}}]}}' 'git switch -c a' o1
opened "SKILL.md read" '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"t","name":"Read","input":{"file_path":"/x/skills/gh-pr-flow/SKILL.md"}}]}}' 'git push' o2
opened "slash command" '{"type":"user","message":{"content":"<command-name>/gh-pr-flow</command-name>"}}' 'git push' o3
opened "sibling skill" '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"t","name":"Skill","input":{"skill":"bridge-detached-self-restart"}}]}}' 'systemd-run true' o4
printf '%s\n' '{"type":"user","message":{"content":"see skills/gh-pr-flow/SKILL.md"}}' \
  '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"t","name":"Skill","input":{"skill":"gh-pr-flow-danso"}}]}}' > "$TR"
run 'git push' o5; ok "a mere mention, or a longer name, is not an open skill" 'says gh-pr-flow'
TR="$TMP/none.jsonl"; run 'git push' o6; ok "a missing transcript still gives the one line" 'says gh-pr-flow'
TR="$TMP/transcript.jsonl"; : > "$TR"

# ---- silent cases --------------------------------------------------------------------
run 'git push' u1 '+ {agent_id:"a1"}'; ok "subagent: silent" '[ -z "$out" ]'
CLAUDE_CODE_ENTRYPOINT=sdk-cli run 'git push' u2; ok "unattended print run: silent" '[ -z "$out" ]'
CLAUDE_CODE_ENTRYPOINT=sdk-py run 'git push' u3; ok "bridge session: hint" 'says gh-pr-flow'
CCC_SKILL_ACTION_HINT=0 run 'git push' u4; ok "env switch: silent" '[ -z "$out" ]'
: > "$CCC_STATE_DIR/skill-router.off"; run 'git push' u5; ok "state/skill-router.off: silent" '[ -z "$out" ]'; rm "$CCC_STATE_DIR/skill-router.off"
mv "$SK/gh-pr-flow" "$TMP/away"; run 'git push' u6; ok "skill not installed: silent" '[ -z "$out" ]'; mv "$TMP/away" "$SK/gh-pr-flow"
ok "none of these left a row" '! grep -qE "\"session\":\"u[12456]\"" "$LEDGER"'

# ---- ledger, fail-open ---------------------------------------------------------------
ok "ledger is body-free and owner-only" \
  'jq -se "all(.[]; keys == [\"hinted\",\"session\",\"skill\",\"trigger\",\"ts\"])" "$LEDGER" >/dev/null && ! grep -q "feat/x" "$LEDGER" && [ "$(stat -c %a "$LEDGER")" = 600 ]'
for p in '' 'not json git push' '{"tool_name":"Bash","tool_input":{"command":"git push"}}' '{"tool_name":"Edit","session_id":"e","tool_input":{"command":"git push"}}' '[1,"git push"]'; do
  out="$(printf '%s' "$p" | bash "$HOOK" 2>&1)"; rc=$?
  ok "malformed or foreign payload is silent: ${p:0:40}" '[ "$rc" = 0 ] && [ -z "$out" ]'
done
CCC_STATE_DIR=/dev/null/x run 'git push' w1
ok "no ledger, no hint: it could not be kept to once" '[ "$rc" = 0 ] && [ -z "$out" ] && [ ! -s "$TMP/err" ]'
mv "$LEDGER" "$TMP/real"; ln -s "$TMP/real" "$LEDGER"; run 'git push' w2
ok "a symlinked ledger is never followed" '[ -z "$out" ] && ! grep -q "\"w2\"" "$TMP/real"'; rm "$LEDGER"; mv "$TMP/real" "$LEDGER"
# ordinary Bash calls must not start a process (#2960)
mkdir -p "$TMP/bin"; for t in jq grep date mkdir timeout; do printf '#!/bin/sh\necho %s >> "%s"\nexit 1\n' "$t" "$TMP/forks" > "$TMP/bin/$t"; chmod +x "$TMP/bin/$t"; done
printf '%s' '{"tool_name":"Bash","session_id":"f","tool_input":{"command":"ls -la && pytest -q"}}' | PATH="$TMP/bin:$PATH" bash "$HOOK"
ok "an ordinary command forks nothing" '[ ! -e "$TMP/forks" ]'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
