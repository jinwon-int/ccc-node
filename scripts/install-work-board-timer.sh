#!/usr/bin/env bash
# Install the fleet work board as a systemd timer (#2914).
# Safe by default: dry-run unless --apply is given. Run it on the ONE hub node
# that holds a GitHub login able to read the organisation and a wiki-agent
# install; no other node needs anything.
#
#   install-work-board-timer.sh --org ORG [--dry-run|--apply] [--uninstall]
#       [--page pages/current/work-board.md] [--on-calendar SPEC]
#       [--service-name NAME] [--state-dir DIR]
#       [--schedule-nodes a,b,c --self-node NAME]   # stage 3: node schedules over ssh
#       [--briefs-page pages/current/work-briefs.md] # #2955: also publish per-node briefs
#       [--noresult-on-calendar SPEC]                # #3136: frequent 「결과 없음」 watch
#
# The unit runs scripts/ccc-work-board.py once a day (default 05:30
# Asia/Seoul — after the 04:45 node self-update). It reads open issues and PRs
# over the GitHub API, rewrites one Wiki page in the wiki-agent PR worktree and
# runs `wiki-agent pr`; nothing is submitted when only the timestamp changed.
# The unit needs the account's HOME (gh login, wiki-agent worktree), so it is
# not sandboxed with ProtectSystem=strict like the read-only span view.
#
# --noresult-on-calendar SPEC (#3136, off by default) adds a second pair,
# <service>-noresult.service/.timer, running `ccc-work-board.py watch-noresult`
# on SPEC (e.g. '*:00/30'): open issues only, one owner notice per batch of
# dated waits that turned 「결과 없음」. It writes no Wiki page.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APPLY=0
UNINSTALL=0
ORG="${CCC_WORK_BOARD_ORG:-}"
PAGE="${CCC_WORK_BOARD_PAGE:-pages/current/work-board.md}"
SERVICE_NAME="${CCC_WORK_BOARD_SERVICE_NAME:-ccc-work-board}"
ON_CALENDAR="${CCC_WORK_BOARD_ON_CALENDAR:-*-*-* 05:30:00 Asia/Seoul}"
STATE_DIR="${CCC_STATE_DIR:-$HOME/.claude/state}"
SYSTEMD_DIR="${CCC_SYSTEMD_DIR:-/etc/systemd/system}"
SYSTEMCTL="${CCC_SYSTEMCTL:-systemctl}"
# 52 repositories took about 70 s on 2026-11-26; wiki-agent pr can wait on CI.
TIMEOUT_START="${CCC_WORK_BOARD_TIMEOUT_START:-1500}"
# Stage 3 (#2914): read-only schedule collection over ssh. Empty = off (default).
SCHEDULE_NODES="${CCC_WORK_BOARD_SCHEDULE_NODES:-}"
SELF_NODE="${CCC_WORK_BOARD_SELF_NODE:-}"
# Per-node briefs page (#2955). Empty = off (default).
BRIEFS_PAGE="${CCC_WORK_BOARD_BRIEFS_PAGE:-}"
# 「결과 없음」 watch calendar (#3136). Empty = off (default).
NORESULT_CALENDAR="${CCC_WORK_BOARD_NORESULT_ON_CALENDAR:-}"

usage() {
  cat <<'EOF'
Usage: install-work-board-timer.sh --org ORG [--dry-run|--apply] [--uninstall]
       [--page pages/current/work-board.md] [--on-calendar SPEC]
       [--service-name NAME] [--state-dir DIR]
       [--schedule-nodes a,b,c --self-node NAME]
       [--briefs-page pages/current/work-briefs.md]
       [--noresult-on-calendar SPEC]

Installs (or with --uninstall removes) the systemd service + timer that
rebuilds the fleet work board Wiki page once a day on the hub node. Defaults
to dry-run: prints the unit files and the commands it would run. --apply is
required to change anything.
EOF
}
need_val() { [ -n "${2:-}" ] || { echo "$1 requires a value" >&2; exit 2; }; }
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) APPLY=0 ;;
    --apply) APPLY=1 ;;
    --uninstall) UNINSTALL=1 ;;
    --org) need_val "$1" "${2:-}"; ORG="$2"; shift ;;
    --page) need_val "$1" "${2:-}"; PAGE="$2"; shift ;;
    --on-calendar) need_val "$1" "${2:-}"; ON_CALENDAR="$2"; shift ;;
    --service-name) need_val "$1" "${2:-}"; SERVICE_NAME="$2"; shift ;;
    --state-dir) need_val "$1" "${2:-}"; STATE_DIR="$2"; shift ;;
    --schedule-nodes) need_val "$1" "${2:-}"; SCHEDULE_NODES="$2"; shift ;;
    --self-node) need_val "$1" "${2:-}"; SELF_NODE="$2"; shift ;;
    --briefs-page) need_val "$1" "${2:-}"; BRIEFS_PAGE="$2"; shift ;;
    --noresult-on-calendar) need_val "$1" "${2:-}"; NORESULT_CALENDAR="$2"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

# Every value below is written into a unit file, so each one is held to a
# plain shape instead of being quoted for systemd.
plain_path() { [[ "$1" =~ ^/[A-Za-z0-9._/-]+$ ]] && [[ "$1" != *..* ]]; }
[[ "$SERVICE_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$ ]] || { echo "bad --service-name" >&2; exit 2; }
[[ "$ON_CALENDAR" =~ ^[A-Za-z0-9*:,/\ ._~-]{1,80}$ ]] || { echo "bad --on-calendar" >&2; exit 2; }
[ -z "$NORESULT_CALENDAR" ] || [[ "$NORESULT_CALENDAR" =~ ^[A-Za-z0-9*:,/\ ._~-]{1,80}$ ]] \
  || { echo "bad --noresult-on-calendar" >&2; exit 2; }
[[ "$TIMEOUT_START" =~ ^[0-9]{1,5}$ ]] || { echo "bad CCC_WORK_BOARD_TIMEOUT_START" >&2; exit 2; }
plain_path "$ROOT" || { echo "repository path has characters a unit file cannot carry safely" >&2; exit 2; }
plain_path "$HOME" || { echo "HOME has characters a unit file cannot carry safely" >&2; exit 2; }
plain_path "$STATE_DIR" || { echo "bad --state-dir (want a plain absolute path)" >&2; exit 2; }

SERVICE_FILE="$SYSTEMD_DIR/$SERVICE_NAME.service"
TIMER_FILE="$SYSTEMD_DIR/$SERVICE_NAME.timer"
NR_NAME="$SERVICE_NAME-noresult"
NR_SERVICE_FILE="$SYSTEMD_DIR/$NR_NAME.service"
NR_TIMER_FILE="$SYSTEMD_DIR/$NR_NAME.timer"
NR_PRESENT=0
[ ! -e "$NR_SERVICE_FILE" ] && [ ! -e "$NR_TIMER_FILE" ] || NR_PRESENT=1

if [ "$UNINSTALL" = 1 ]; then
  if [ "$APPLY" != 1 ]; then
    echo "# dry-run: would run $SYSTEMCTL disable --now $SERVICE_NAME.timer"
    echo "# dry-run: would remove $SERVICE_FILE and $TIMER_FILE"
    if [ "$NR_PRESENT" = 1 ]; then
      echo "# dry-run: would run $SYSTEMCTL disable --now $NR_NAME.timer"
      echo "# dry-run: would remove $NR_SERVICE_FILE and $NR_TIMER_FILE"
    fi
    echo "# dry-run: would run $SYSTEMCTL daemon-reload"
    echo "# the Wiki page and the state files are left in place"
    exit 0
  fi
  "$SYSTEMCTL" disable --now "$SERVICE_NAME.timer" 2>/dev/null || true
  rm -f "$SERVICE_FILE" "$TIMER_FILE"
  if [ "$NR_PRESENT" = 1 ]; then
    "$SYSTEMCTL" disable --now "$NR_NAME.timer" 2>/dev/null || true
    rm -f "$NR_SERVICE_FILE" "$NR_TIMER_FILE"
  fi
  "$SYSTEMCTL" daemon-reload
  printf 'removed %s and %s (Wiki page and state left in place)\n' "$SERVICE_FILE" "$TIMER_FILE"
  [ "$NR_PRESENT" != 1 ] || printf 'removed %s and %s\n' "$NR_SERVICE_FILE" "$NR_TIMER_FILE"
  exit 0
fi

[ -n "$ORG" ] || { echo "--org is required (or CCC_WORK_BOARD_ORG)" >&2; usage >&2; exit 2; }
[[ "$ORG" =~ ^[A-Za-z0-9][A-Za-z0-9-]{0,38}$ ]] || { echo "bad --org" >&2; exit 2; }
[[ "$PAGE" =~ ^pages/[A-Za-z0-9._/-]+\.md$ ]] && [[ "$PAGE" != *..* ]] || { echo "bad --page (want pages/<path>.md)" >&2; exit 2; }

SCHEDULE_ARGS=""
if [ -n "$SCHEDULE_NODES" ]; then
  [[ "$SCHEDULE_NODES" =~ ^[a-z0-9][a-z0-9._-]*(,[a-z0-9][a-z0-9._-]*)*$ ]] \
    || { echo "bad --schedule-nodes (want lowercase names joined by commas)" >&2; exit 2; }
  [ -z "$SELF_NODE" ] || [[ "$SELF_NODE" =~ ^[a-z0-9][a-z0-9._-]{0,62}$ ]] || { echo "bad --self-node" >&2; exit 2; }
  SCHEDULE_ARGS=" --schedule-nodes $SCHEDULE_NODES${SELF_NODE:+ --self-node $SELF_NODE}"
elif [ -n "$SELF_NODE" ]; then
  echo "--self-node needs --schedule-nodes" >&2; exit 2
fi

BRIEFS_ARGS=""
if [ -n "$BRIEFS_PAGE" ]; then
  if ! [[ "$BRIEFS_PAGE" =~ ^pages/[A-Za-z0-9._/-]+\.md$ ]] || [[ "$BRIEFS_PAGE" == *..* ]] || [ "$BRIEFS_PAGE" = "$PAGE" ]; then
    echo "bad --briefs-page (want pages/<path>.md, different from --page)" >&2; exit 2
  fi
  BRIEFS_ARGS=" --briefs-page $BRIEFS_PAGE"
fi

RESULT="$STATE_DIR/$SERVICE_NAME.result"
NOTIFY="$HOME/.claude/hooks/lib/detached_jobs.py"
NOTIFY_LINE=""
# One line per run: success waits for the morning digest, a failure is sent at once.
[ ! -f "$NOTIFY" ] || NOTIFY_LINE="ExecStopPost=-/usr/bin/env python3 $NOTIFY notify --unit $SERVICE_NAME --exit \${EXIT_STATUS} --tier info --fail-tier notice --result-file $RESULT"

SERVICE_CONTENT="$(cat <<EOF
[Unit]
Description=ccc-node fleet work board (GitHub open issues -> one Wiki page)
Documentation=https://github.com/jinwon-int/ccc-node/issues/2914
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=$ROOT
Environment=HOME=$HOME
Environment=CCC_STATE_DIR=$STATE_DIR
Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/env python3 $ROOT/scripts/ccc-work-board.py run --org $ORG --page $PAGE --state-dir $STATE_DIR --result-file $RESULT$SCHEDULE_ARGS$BRIEFS_ARGS
${NOTIFY_LINE:+$NOTIFY_LINE
}TimeoutStartSec=$TIMEOUT_START
Nice=10
NoNewPrivileges=true
PrivateTmp=true
EOF
)"

TIMER_CONTENT="$(cat <<EOF
[Unit]
Description=Rebuild the ccc-node fleet work board once a day
Documentation=https://github.com/jinwon-int/ccc-node/issues/2914

[Timer]
OnCalendar=$ON_CALENDAR
Persistent=true
AccuracySec=1min
Unit=$SERVICE_NAME.service

[Install]
WantedBy=timers.target
EOF
)"

NR_SERVICE_CONTENT="$(cat <<EOF
[Unit]
Description=ccc-node work board watch (dated waits with no result 3 h after due)
Documentation=https://github.com/jinwon-int/ccc-node/issues/3136
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=$ROOT
Environment=HOME=$HOME
Environment=CCC_STATE_DIR=$STATE_DIR
Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/env python3 $ROOT/scripts/ccc-work-board.py watch-noresult --org $ORG --state-dir $STATE_DIR
TimeoutStartSec=600
Nice=10
NoNewPrivileges=true
PrivateTmp=true
EOF
)"

NR_TIMER_CONTENT="$(cat <<EOF
[Unit]
Description=Watch the ccc-node work board for dated waits with no result
Documentation=https://github.com/jinwon-int/ccc-node/issues/3136

[Timer]
OnCalendar=$NORESULT_CALENDAR
AccuracySec=1min
Unit=$NR_NAME.service

[Install]
WantedBy=timers.target
EOF
)"

if [ "$APPLY" != 1 ]; then
  echo "# dry-run: would write $SERVICE_FILE"
  printf '%s\n' "$SERVICE_CONTENT"
  echo "# dry-run: would write $TIMER_FILE"
  printf '%s\n' "$TIMER_CONTENT"
  if [ -n "$NORESULT_CALENDAR" ]; then
    echo "# dry-run: would write $NR_SERVICE_FILE"
    printf '%s\n' "$NR_SERVICE_CONTENT"
    echo "# dry-run: would write $NR_TIMER_FILE"
    printf '%s\n' "$NR_TIMER_CONTENT"
  fi
  echo "# dry-run: would run $SYSTEMCTL daemon-reload"
  echo "# dry-run: would run $SYSTEMCTL enable --now $SERVICE_NAME.timer"
  [ -z "$NORESULT_CALENDAR" ] || echo "# dry-run: would run $SYSTEMCTL enable --now $NR_NAME.timer"
  exit 0
fi

[ -d "$STATE_DIR" ] || { echo "--state-dir does not exist; nothing installed" >&2; exit 3; }
mkdir -p "$SYSTEMD_DIR"
printf '%s\n' "$SERVICE_CONTENT" > "$SERVICE_FILE"
printf '%s\n' "$TIMER_CONTENT" > "$TIMER_FILE"
chmod 0644 "$SERVICE_FILE" "$TIMER_FILE"
if [ -n "$NORESULT_CALENDAR" ]; then
  printf '%s\n' "$NR_SERVICE_CONTENT" > "$NR_SERVICE_FILE"
  printf '%s\n' "$NR_TIMER_CONTENT" > "$NR_TIMER_FILE"
  chmod 0644 "$NR_SERVICE_FILE" "$NR_TIMER_FILE"
fi
"$SYSTEMCTL" daemon-reload
"$SYSTEMCTL" enable --now "$SERVICE_NAME.timer"
printf 'installed %s and %s\n' "$SERVICE_FILE" "$TIMER_FILE"
if [ -n "$NORESULT_CALENDAR" ]; then
  "$SYSTEMCTL" enable --now "$NR_NAME.timer"
  printf 'installed %s and %s\n' "$NR_SERVICE_FILE" "$NR_TIMER_FILE"
elif [ "$NR_PRESENT" = 1 ]; then
  printf 'note: %s is installed but --noresult-on-calendar was not given; left as it is\n' "$NR_NAME.timer"
fi
