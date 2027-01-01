#!/usr/bin/env bash
# PostToolUse(Bash) skill hint at the moment of work (#3403).
#
# The prompt-time router speaks once, when a message arrives. Half of all skill
# uses start later, after three or more tool calls, and 157 of 262 sessions that
# opened a pull request had never opened the skill for it. This hook adds one
# line when a command shows that such work has begun:
#
#   branch created / pushed  -> gh-pr-flow (before `gh pr create`)
#   systemd-run              -> bridge-safe-detached-run
#
# Contract:
#   - Reminder, not a gate: PostToolUse cannot block; always exit 0. The line
#     arrives with the command's result, so it helps the steps that follow, not
#     the command itself. That is why pull requests are caught at the branch.
#   - Once per session and skill. Silent when the session already opened the
#     skill, when the node does not have it, in unattended print runs
#     (CLAUDE_CODE_ENTRYPOINT=sdk-cli) and in subagents.
#   - Body-free ledger $CCC_STATE_DIR/skill-router/action-hints.jsonl: ts,
#     session, skill, trigger, hinted. "hinted": false = the skill was already
#     open. No command text. It is also the once-per-session memory.
#   - Off switches: CCC_SKILL_ACTION_HINT=0, or state/skill-router.off (which
#     silences the prompt-time router too).
set -u
trap 'exit 0' EXIT
case "${CCC_SKILL_ACTION_HINT:-1}" in 0|false|no|off) exit 0 ;; esac
[ "${CLAUDE_CODE_ENTRYPOINT:-}" != sdk-cli ] || exit 0

# Runs on every Bash call: builtins only until the payload can match (#2960).
input=""; IFS= read -r -d '' input || true
[ "${#input}" -le 65536 ] || exit 0
case "$input" in
  *systemd-run*|*git*switch*|*git*checkout*|*git*worktree*|*git*push*) ;;
  *) exit 0 ;;
esac
CLAUDE_HOME_DIR="${CCC_CLAUDE_DIR:-${HOME:-/root}/.claude}"
STATE="${CCC_STATE_DIR:-$CLAUDE_HOME_DIR/state}"
[ ! -e "$STATE/skill-router.off" ] || exit 0
command -v jq >/dev/null 2>&1 || exit 0

# Heredoc bodies and quoted strings are masked first, so text *about* a command
# (a commit message, a document) is not taken for the command. A segment has to
# start with the program, after sudo, an assignment or a shell keyword. The one
# exception is a unit started on another host: there the command is inside what
# ssh is given, so an ssh segment makes the raw text count for systemd-run.
# shellcheck disable=SC2016  # a jq program, not shell expansions
JQ_TRIGGER='
  def lead: "^[\\s({]*(?:(?:sudo(?:\\s+-\\S+)*|timeout(?:\\s+-\\S+)*\\s+\\S+|env|time|nice|then|do|else|exec|nohup)\\s+|[A-Za-z_]\\w*=\\S*\\s+)*";
  def git: lead + "git(?:\\s+-[Cc]\\s+\\S+)*\\s+";
  select(.tool_name == "Bash" and ((.agent_id // "") == ""))
  | ((.tool_input.command // "") | tostring) as $raw
  | ($raw
     | gsub("<<-?\\s*[\"'"'"']?(?<t>\\w+)[^\\n]*\\n(?:[^\\n]*\\n)*?\\s*\\k<t>(?=\\n|$)"; " H\n")
     | gsub("'"'"'[^'"'"']*'"'"'|\"(?:[^\"\\\\]|\\\\.)*\""; "Q")
     | [splits("&&|\\|\\||[|;\\n]")]) as $seg
  | (if any($seg[]; test(git + "(?:switch\\s(?:.*\\s)?(?:-[cC]|--create)|checkout\\s(?:.*\\s)?-[bB]|worktree\\s+add\\s(?:.*\\s)?-[bB])\\s"))
     then "branch"
     elif any($seg[]; test(git + "push(?:\\s|$)") and (test("\\s(?:-d|--delete|--tags|--dry-run|-n)(?:\\s|$)") | not))
     then "push"
     elif any($seg[]; test(lead + "systemd-run\\s") and (test("\\s--(?:help|version)(?:\\s|$)") | not))
        or (any($seg[]; test(lead + "ssh\\s"))
            and ($raw | test("(?:^|[;&|({\n\"'"'"'])\\s*(?:sudo(?:\\s+-\\S+)*\\s+)?systemd-run\\s+-(?!-help|-version)")))
     then "systemd-run"
     else empty end) as $trigger
  | [$trigger, (.session_id // "" | tostring), (.transcript_path // "" | tostring)] | join("\u0001")'
meta="$(printf '%s' "$input" | jq -r "$JQ_TRIGGER" 2>/dev/null)" || exit 0
[ -n "$meta" ] || exit 0
trigger=""; sid=""; transcript=""
IFS=$'\x01' read -r trigger sid transcript <<<"$meta" || true
sid="${sid//[!A-Za-z0-9_.-]/}"; sid="${sid:0:128}"
[ -n "$sid" ] || exit 0

# shellcheck disable=SC2016  # literal backticks around skill names
case "$trigger" in
  branch|push)
    skill=gh-pr-flow; same='gh-pr-flow'
    text='skill-hint: this session has started branch work and has not opened the `gh-pr-flow` skill. If the branch becomes a pull request, that skill holds the steps used here: issue claim, exact-head checks, cross-account review, merge queue, cleanup.' ;;
  systemd-run)
    skill=bridge-safe-detached-run; same='bridge-safe-detached-run|bridge-detached-self-restart'
    text='skill-hint: this session has started a systemd-run unit and has not opened the `bridge-safe-detached-run` skill. That skill holds the steps that make a detached run checkable: EXIT marker, result check, registry entry.' ;;
  *) exit 0 ;;
esac
[ -f "$CLAUDE_HOME_DIR/skills/$skill/SKILL.md" ] || exit 0

ledger="$STATE/skill-router/action-hints.jsonl"
[ ! -L "$ledger" ] || exit 0
if [ -f "$ledger" ] && grep -qF "\"session\":\"$sid\",\"skill\":\"$skill\"" "$ledger" 2>/dev/null; then exit 0; fi

# Already open? The transcript has the Skill call, a read of the SKILL.md, or
# the slash command. An unreadable transcript counts as "not open": one line.
hinted=true
if [ -f "$transcript" ] && LC_ALL=C timeout 3 grep -qE \
  "\"type\":\"tool_use\".*(\"skill\":\"($same)\"|skills/($same)/SKILL\\.md)|<command-name>/?($same)<" "$transcript" 2>/dev/null; then
  hinted=false
fi

umask 077
[ -d "${ledger%/*}" ] || mkdir -p "${ledger%/*}" 2>/dev/null || exit 0
# No row, no hint: without the memory the line would repeat on every command.
{ printf '{"ts":"%s","session":"%s","skill":"%s","trigger":"%s","hinted":%s}\n' \
  "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$sid" "$skill" "$trigger" "$hinted" >> "$ledger"; } 2>/dev/null || exit 0
[ "$hinted" = true ] || exit 0
# Closed-form text without quotes or backslashes: valid JSON as it stands.
printf '{"hookSpecificOutput":{"hookEventName":"PostToolUse","additionalContext":"%s"}}\n' "$text"
