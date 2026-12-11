#!/usr/bin/env bash
# board-brief-run.sh — one guarded, unattended pass over this node's work-board brief (#2955).
#
#   board-brief-run.sh --node NODE --org ORG [--dry-run]
#
# Meant as an agent-cron *command* task (the prompt lives here, not in the task
# store). It reads the node's section of the briefs page, and only when there is
# work starts ONE headless Claude run whose every tool call goes through the
# allow-list hook claude/hooks/lib/brief_allowlist.py — loaded for this run alone
# with `claude --settings`, so node settings are not touched. The run can
# inspect issues and PRs of ORG, comment, close issues and set status markers;
# everything else (merge, deploy, restart, delete, edits, ssh, git, gh api) is
# denied by the hook, not merely discouraged by the brief. The run loads no
# user, project or local settings and no MCP servers, and starts in an empty
# folder; the hook logs each decision (no command text) under
# <state>/board-brief/guard-YYYYMM.jsonl.
#
# Exit: 0 done or nothing to do · 1 brief unreadable · 2 usage · 3 the guard hook
# was never observed (treat the run as unguarded) · 4 this checkout's headless
# runner cannot load per-run settings · otherwise the headless runner's exit code.
#
# Env: CCC_BRIEF_TIMEOUT wall clock in seconds (default 1200) · CCC_AUTONOMY /
# state-dir switches of autonomy-guard.sh (kill: skip; dry-run: print the brief only).
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
NODE=""; ORG=""; DRY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --node) NODE="${2:-}"; shift ;;
    --org) ORG="${2:-}"; shift ;;
    --dry-run) DRY=1 ;;
    -h|--help) sed -n '2,5p' "$0"; exit 0 ;;
    *) echo "board-brief-run: unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done
[[ "$NODE" =~ ^[a-z0-9][a-z0-9._-]{0,62}$ ]] || { echo "board-brief-run: --node NODE is required (lowercase name)" >&2; exit 2; }
[[ "$ORG" =~ ^[A-Za-z0-9][A-Za-z0-9-]{0,38}$ ]] || { echo "board-brief-run: --org ORG is required" >&2; exit 2; }

HEADLESS="${CCC_BRIEF_HEADLESS:-$ROOT/claude/headless.sh}"
GUARD="$ROOT/claude/hooks/lib/brief_allowlist.py"
BOARD="${CCC_BRIEF_BOARD:-$ROOT/scripts/ccc-work-board.py}"
STATUS="$ROOT/scripts/ccc_issue_status.py"

# shellcheck source=claude/hooks/lib/autonomy-guard.sh
. "$ROOT/claude/hooks/lib/autonomy-guard.sh"
state="$(ccc_autonomy_state)"
if [ "$state" = kill ]; then
  echo "board-brief-run: autonomy kill switch is on — skipped"
  exit 0
fi

brief="$(python3 "$BOARD" my-brief --node "$NODE")" || { echo "board-brief-run: could not read the brief" >&2; exit 1; }
case "$brief" in
  "할 일 없음"*|"") echo "${brief:-할 일 없음}"; exit 0 ;;
esac
if [ "$DRY" = 1 ] || [ "$state" = dry-run ]; then
  echo "board-brief-run: dry-run — the brief below would be handed to a guarded headless run"
  printf '%s\n' "$brief"
  exit 0
fi

# Fail closed: without per-run settings the allow-list would not be loaded at all.
if ! grep -q 'CCC_HEADLESS_SETTINGS' "$HEADLESS" 2>/dev/null || ! grep -q 'CCC_HEADLESS_SETTING_SOURCES' "$HEADLESS" 2>/dev/null \
   || [ ! -r "$GUARD" ]; then
  echo "board-brief-run: headless runner or guard hook missing per-run settings support — refusing to run unguarded" >&2
  exit 4
fi

TMP="$(mktemp -d "${TMPDIR:-/tmp}/board-brief.XXXXXX")" || exit 1
trap 'rm -rf "$TMP"' EXIT
chmod 700 "$TMP"
python3 - "$GUARD" "$TMP/settings.json" <<'PY' || exit 1
import json, shlex, sys
guard, out = sys.argv[1], sys.argv[2]
doc = {"hooks": {"PreToolUse": [{"matcher": "", "hooks": [
    {"type": "command", "command": "python3 " + shlex.quote(guard), "timeout": 10}]}]}}
open(out, "w", encoding="utf-8").write(json.dumps(doc))
PY

# The run cannot read the clock (no `date` on the allow-list), so it is told the
# time: without it, a brief read at 06:10 took an item due at 09:00 that day for
# overdue and pushed it a day (#2955 pilot, day 1).
NOW_KST="$(TZ=Asia/Seoul date '+%Y-%m-%dT%H:%M')"
PROMPT="너는 ${NODE} 노드의 현황판 지시문을 사람 없이 처리하는 일일 실행이다. 표준 입력에 네 지시문(네 노드 절과 「공통 규칙」)이 있다.
- 지금 시각은 ${NOW_KST} KST이다. 기한(due)은 날짜와 시각을 함께 이 시각과 비교한다. 아직 오지 않은 기한은 지난 것으로 보지 않고, 미루는 표식도 남기지 않는다.
- 건마다 지금 상태를 먼저 확인하고(gh issue view / gh pr view), 「공통 규칙」대로 처리한다. 이 지시문은 승인이 아니다.
- 이 실행에서 쓸 수 있는 것은 Bash 한 줄 명령뿐이고 다음만 통과한다: gh issue view|list|comment|close, gh pr view|list|checks (모두 --repo ${ORG}/<저장소>, 이슈·PR은 번호로), python3 ${STATUS} show|set, python3 ${BOARD} my-brief --node ${NODE}. 옵션 사용법을 보려고 --help를 붙이지 않는다(거부된다). 파이프·세미콜론·리다이렉션·백틱·\$ 기호·줄바꿈이 있으면 거부된다. 코멘트는 한 줄로 쓴다.
- 표식은 python3 ${STATUS} set --replace 로 남긴다: 이슈의 가장 최근 표식이 이 계정의 것이고 node=${NODE}이면 그 표식 줄만 고치고, 아니면 새 코멘트로 남긴다. --note는 --replace와 함께 쓸 수 없다. next는 한국어 80자 이하, node=${NODE}.
- 머지·배포·재시작·삭제·코드 수정이 필요한 건은 하지 말고, 표식을 waiting=owner 로 남겨 무엇을 승인받아야 하는지 next에 적는다.
- 거부된 명령을 다른 방법으로 우회하지 않는다. 할 수 없는 건은 그대로 두고 요약에 적는다.
- 끝에 건마다 한 줄로 요약한다: 확인한 것과 바꾼 것."

export CCC_BRIEF_RUN=1 CCC_BRIEF_ORG="$ORG" CCC_BRIEF_GUARD_SEEN="$TMP/guard.seen"
export CCC_ALLOWED_TOOLS="Bash" CCC_HEADLESS_SETTINGS="$TMP/settings.json"
export CCC_HEADLESS_TIMEOUT="${CCC_BRIEF_TIMEOUT:-1200}"
# Isolation (#2955): load no user/project/local settings and no MCP servers, and
# run from an empty folder, so the run sees only the allow-list hook above —
# not a repository's hooks, env block or .mcp.json, and not the node's
# session-start memory injection (measured: first-call context 42.7k -> 19.2k
# tokens). The node's audit hooks are not loaded either, so the allow-list hook
# keeps its own body-free decision log.
export CCC_HEADLESS_SETTING_SOURCES="" CCC_HEADLESS_STRICT_MCP=1
LOG_DIR="$(ccc_autonomy_state_dir)/board-brief"
if mkdir -p "$LOG_DIR" 2>/dev/null && chmod 700 "$LOG_DIR" 2>/dev/null; then
  CCC_BRIEF_GUARD_LOG="$LOG_DIR/guard-$(date +%Y%m).jsonl"
  export CCC_BRIEF_GUARD_LOG
fi
mkdir -p "$TMP/cwd" && cd "$TMP/cwd" || exit 1
printf '%s\n' "$brief" | bash "$HEADLESS" "$PROMPT"
rc=$?
if [ "$rc" = 0 ] && [ ! -e "$TMP/guard.seen" ]; then
  echo "board-brief-run: the allow-list hook was never observed during the run — treat it as unguarded and check --settings support" >&2
  exit 3
fi
exit "$rc"
