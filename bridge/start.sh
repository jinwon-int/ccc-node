#!/bin/bash

# Telegram Skill Bot startup script

# ${BASH_SOURCE[0]} so the path resolves when this file is sourced for its
# helper definitions too (see the CCC_START_SH_LIB_ONLY seam below); when the
# script is executed normally BASH_SOURCE[0] is exactly $0, so the resolved
# directory -- and everything derived from it -- is unchanged.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
VENV_DIR="$SCRIPT_DIR/venv"
PREPARED_RUNTIME=""
RECOVERY_SOURCE=""
RECOVERY_RUNTIME=""
RECOVERY_REPORT=""
TRANSITION_RUN=""
REQ_FILE="$SCRIPT_DIR/requirements.txt"
ENV_FILE="$SCRIPT_DIR/.env"

# Colors for output
RED='\033[0;31m'
NC='\033[0m'

ensure_venv() {
    if [ -L "$VENV_DIR" ] && [ ! -d "$VENV_DIR" ]; then
        # A generation symlink whose target is gone (#3185): never create a
        # fresh venv through it — repair it with the generation script.
        echo "❌ $VENV_DIR points at a missing venv generation ($(readlink "$VENV_DIR"))."
        echo "   Repair: bash $REPO_ROOT/scripts/bridge-venv-generation.sh --rollback (previous generation)"
        echo "   or bash $REPO_ROOT/scripts/bridge-venv-generation.sh (build for the current lock)."
        exit 1
    fi
    if [ ! -d "$VENV_DIR" ]; then
        echo "📦 Virtual environment not found, creating..."
        if ! python3 -m venv "$VENV_DIR"; then
            echo "❌ Failed to create virtual environment: $VENV_DIR"
            exit 1
        fi
    fi
}

# bridge/venv as a symlink is a generation managed by
# scripts/bridge-venv-generation.sh (#3069): on a node where a systemd bridge
# unit runs the same venv, self-update builds the generation for a changed lock
# next to the serving one and switches before it restarts every bridge. An
# in-place sync here would install into the generation another bridge is
# serving — a failed or interrupted install breaks that bridge too, and the
# directory would no longer hold what its key says, which the automatic venv
# rollback (#3185) relies on. So start.sh never installs into a generation; it
# only reports whether the generation matches this checkout's lock.
report_venv_generation() {
    local gen="$REPO_ROOT/scripts/bridge-venv-generation.sh" status wanted serving_line serving
    status=""
    [ -f "$gen" ] && status="$(bash "$gen" --repo "$REPO_ROOT" --status 2>/dev/null)"
    wanted="$(printf '%s\n' "$status" | sed -n 's/^bridge-venv-generation: wanted //p' | head -n 1)"
    serving_line="$(printf '%s\n' "$status" | sed -n 's/^bridge-venv-generation: serving //p' | head -n 1)"
    serving="${serving_line%% *}"
    if [ -n "$wanted" ] && [ "$serving" = "$wanted" ] && [ "$serving_line" = "$serving (ready)" ]; then
        echo -e "\033[90m✓ bridge venv generation $wanted matches the lock (managed by scripts/bridge-venv-generation.sh)\033[0m"
        return 0
    fi
    echo "⚠️  bridge/venv is a managed generation (${serving:-$(basename "$(readlink "$VENV_DIR")")}) that does not match this checkout's lock${wanted:+ (wants $wanted)}."
    echo "   start.sh does not install into a generation another bridge may be serving (#3185)."
    echo "   Apply the lock: bash $REPO_ROOT/scripts/bridge-venv-generation.sh, then restart every bridge"
    echo "   that uses this venv (self-update does both on its next changed tick). Starting on the current one."
    return 0
}

sync_dependencies() {
    if [ -L "$VENV_DIR" ]; then
        report_venv_generation
        return 0
    fi
    "$VENV_DIR/bin/python" "$SCRIPT_DIR/dependency_bootstrap.py" \
        --bridge-dir "$SCRIPT_DIR" \
        --venv-dir "$VENV_DIR" \
        --project-env "$ENV_FILE" \
        "--process-unlocked=$DEPS_UNLOCKED_PROCESS" || exit $?
}

validate_prepared_runtime() {
    [ -n "$PREPARED_RUNTIME" ] || return 0
    "$VENV_DIR/bin/python" -I -B "$SCRIPT_DIR/prepared_runtime.py" \
        --bridge-dir "$SCRIPT_DIR" --prepared-dir "$PREPARED_RUNTIME" "$@" || {
        echo "❌ Prepared runtime validation failed; no dependency install was attempted."
        return 1
    }
}

get_checkout_version() {
    local version_cmd="$REPO_ROOT/scripts/ccc-version.sh"
    if [ ! -x "$version_cmd" ]; then
        return 1
    fi
    CCC_VERSION_REPO_DIR="$REPO_ROOT" bash "$version_cmd"
}

validate_canonical_origin() {
    local origin
    origin="$(git -C "$REPO_ROOT" remote get-url origin 2>/dev/null)" || return 1
    case "$origin" in
        https://github.com/jinwon-int/ccc-node|\
        https://github.com/jinwon-int/ccc-node.git|\
        git@github.com:jinwon-int/ccc-node|\
        git@github.com:jinwon-int/ccc-node.git|\
        ssh://git@github.com/jinwon-int/ccc-node|\
        ssh://git@github.com/jinwon-int/ccc-node.git)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

check_update() {
    local current
    current="$(get_checkout_version 2>/dev/null || echo unknown)"
    echo -e "\033[90m✓ ccc-node checkout: ${current}\033[0m"
    echo -e "\033[90m  Updates are managed by: scripts/ccc-self-update.sh\033[0m"
}

# Basic repository sanity check
if [ ! -f "$REQ_FILE" ]; then
    echo ""
    echo -e "${RED}❌ requirements.txt not found: $REQ_FILE${NC}"
    echo "Please run this script from the project repository."
    echo ""
    exit 1
fi

ACTION="run"
REQUESTED_CHANNEL=""  # --channel (#2177); empty = inherit CCC_CHANNEL
DAEMON_MODE=0  # Default to foreground mode
PROCESS_MODE="foreground"
RUN_AS_DAEMON_SUPERVISOR=0
INTERNAL_RUN=0
WATCHDOG_INTERVAL=60

# Show help when no arguments are given
if [ $# -eq 0 ]; then
    set -- "--help"
fi

# Parse arguments
while [ $# -gt 0 ]; do
    case "$1" in
        --path)
            # `shift 2` with no value is a no-op (params untouched, status 1),
            # so a bare `--path` used to spin this loop forever with no output.
            [ "$#" -ge 2 ] || { echo "--path requires a value" >&2; exit 2; }
            export PROJECT_ROOT="$2"
            shift 2
            ;;
        --prepared-runtime)
            [ "$#" -ge 2 ] && [ -n "$2" ] || { echo "--prepared-runtime requires a directory" >&2; exit 2; }
            PREPARED_RUNTIME="$2"
            shift 2
            ;;
        --recovery-source|--recovery-runtime)
            [ "$#" -ge 2 ] && [ -n "$2" ] || { echo "$1 requires a directory" >&2; exit 2; }
            if [ "$1" = --recovery-source ]; then RECOVERY_SOURCE="$2"; else RECOVERY_RUNTIME="$2"; fi
            shift 2
            ;;
        --channel)
            [ "$#" -ge 2 ] || { echo "--channel requires telegram, matrix or hande" >&2; exit 2; }
            case "$2" in
                telegram|matrix|hande) REQUESTED_CHANNEL="$2" ;;
                *) echo "--channel must be telegram, matrix or hande (got '$2')" >&2; exit 2 ;;
            esac
            shift 2
            ;;
        --debug)
            export BOT_DEBUG=1
            export LOG_LEVEL=DEBUG
            shift
            ;;
        -d|--daemon)
            DAEMON_MODE=1
            shift
            ;;
        --install)
            ACTION="install"
            shift
            ;;
        --uninstall)
            ACTION="uninstall"
            shift
            ;;
        --install-systemd)
            ACTION="install-systemd"
            shift
            ;;
        --uninstall-systemd)
            ACTION="uninstall-systemd"
            shift
            ;;
        --status)
            ACTION="status"
            shift
            ;;
        --stop)
            ACTION="stop"
            shift
            ;;
        --restart)
            ACTION="restart"
            shift
            ;;
        --upgrade)
            ACTION="upgrade"
            shift
            ;;
        --version)
            ACTION="version"
            shift
            ;;
        --_daemon_supervisor)
            PROCESS_MODE="daemon"
            RUN_AS_DAEMON_SUPERVISOR=1
            INTERNAL_RUN=1
            DAEMON_MODE=0
            shift
            ;;
        --_launchd_child)
            PROCESS_MODE="launchd"
            INTERNAL_RUN=1
            shift
            ;;
        --_reap-competing-pollers)
            # Internal/testing seam: terminate competing project-bot pollers
            # for --path and exit. Exercises the same code path the daemon
            # supervisor runs before an auto-restart (409 self-heal).
            ACTION="reap-competing-pollers"
            INTERNAL_RUN=1
            shift
            ;;
        -h|--help)
            cat <<EOF
Usage: $0 <project_path> [options]
       $0 --path <project_path> [options]

Options:
  -h, --help          Show this help message and exit
  --path <dir>        Set project root directory (required for all actions)
  -d, --daemon        Run bot in background (default: foreground)
  --prepared-runtime <dir>  Use a sealed preparation job without installing dependencies
  --recovery-source <dir>   Previous bridge source for one opt-in recovery attempt
  --recovery-runtime <dir>  Previous preparation job (requires prepared --restart)
  --channel <name>    Channel this command targets: telegram | matrix | hande. Overrides
                      an inherited CCC_CHANNEL and drops the other channel's
                      SESSION_STORE_PATH / CCC_BOT_ENV_FILE / CCC_MATRIX_* / CCC_HANDE_*.
                      start.sh manages only the Telegram bridge: start/stop/
                      restart resolving to matrix or hande (inherited or
                      --channel <name>) exit 10; restart that service instead.
                      --status works for both. See #2177.
  --debug             Enable debug/verbose logging
  --status            Show whether the bot is running
  --stop              Stop the running bot
  --restart           Atomic stop → start → verify-available (add -d to restart
                      into daemon mode). Exits 0 only once --status reports
                      "available"; nonzero with a reason otherwise. Refuses
                      when systemd/launchd manages the bridge (exit 3), or
                      when invoked from inside the target bridge tree (exit 5).
  --upgrade           Update through canonical ccc-self-update and reinstall if changed
  --version           Print the installed ccc-node checkout identity
  --install           Install as macOS launchd startup service
  --uninstall         Remove macOS launchd startup service
  --install-systemd   Install as a Linux systemd startup service (reboot-persistent)
  --uninstall-systemd Remove the Linux systemd startup service
EOF
            exit 0
            ;;
        *)
            # First non-option argument as project path
            # Reject unknown flags loudly. Silently swallowing them turns a
            # typo (or a plausible-but-nonexistent flag like `--start`) into a
            # foreground run whose lifecycle is tied to the invoking shell —
            # observed on daegyo where `--start` was assumed to mean a managed
            # start.
            case "$1" in
                -*)
                    echo "❌ Error: Unknown option: $1"
                    echo "Use --help to list supported options."
                    exit 1
                    ;;
            esac
            if [ -z "$PROJECT_ROOT" ]; then
                export PROJECT_ROOT="$1"
            fi
            shift
            ;;
    esac
done

if [ -n "$PREPARED_RUNTIME" ]; then
    case "$ACTION" in
        run|restart|status|stop) ;;
        *) echo "--prepared-runtime is supported only for run/restart/status/stop" >&2; exit 2 ;;
    esac
    case "$PREPARED_RUNTIME" in /*) ;; *) PREPARED_RUNTIME="$PWD/$PREPARED_RUNTIME" ;; esac
    VENV_DIR="$PREPARED_RUNTIME/runtime"
fi
if [ -n "$RECOVERY_SOURCE$RECOVERY_RUNTIME" ]; then
    if [ "$ACTION" != restart ] || [ -z "$PREPARED_RUNTIME" ] \
        || [ -z "$RECOVERY_SOURCE" ] || [ -z "$RECOVERY_RUNTIME" ] \
        || [ -n "${CCC_BRIDGE_RESTART_SPAWN:-}" ]; then
        echo "Recovery requires prepared --restart, both previous directories, and the default spawn command" >&2
        exit 2
    fi
    case "$RECOVERY_SOURCE" in /*) ;; *) RECOVERY_SOURCE="$PWD/$RECOVERY_SOURCE" ;; esac
    case "$RECOVERY_RUNTIME" in /*) ;; *) RECOVERY_RUNTIME="$PWD/$RECOVERY_RUNTIME" ;; esac
fi

echo "🤖 Claude Telegram Bot Bridge"
echo "================================"

if [ -n "$BOT_DEBUG" ]; then
    echo "🐛 Debug mode enabled"
fi

if [ -z "$PROJECT_ROOT" ]; then
    echo "❌ Error: Please specify project path"
    echo "Usage: $0 <project_path>  or  $0 --path <project_path>"
    exit 1
fi

# Validate project path
PROJECT_ROOT="$(cd "$PROJECT_ROOT" 2>/dev/null && pwd)" || {
    echo "❌ Error: Project path does not exist: $PROJECT_ROOT"
    exit 1
}
export PROJECT_ROOT
echo "📂 Project path: $PROJECT_ROOT"
BOT_DATA_DIR="$PROJECT_ROOT/.telegram_bot"
LOGS_DIR="$BOT_DATA_DIR/logs"
PID_FILE="$BOT_DATA_DIR/bot.pid"
SUPERVISOR_PID_FILE="$BOT_DATA_DIR/supervisor.pid"
HEALTH_FILE="$BOT_DATA_DIR/health.json"
HEALTH_STALE_SECONDS=$((WATCHDOG_INTERVAL * 2 + 30))
ENV_FILE="$BOT_DATA_DIR/.env"
# Capture the inherited setting before merge_env_files exports bridge .env
# fallbacks. The Python dependency bootstrap owns the actual precedence and
# policy resolution; this value only preserves the original process boundary.
DEPS_UNLOCKED_PROCESS="${CCC_DEPS_UNLOCKED:-}"
ENV_EXAMPLE_FILE="$SCRIPT_DIR/.env.example"
PROJECT_SLUG="$(basename "$PROJECT_ROOT" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9' '-' | sed 's/-*$//')"
PLIST_LABEL="com.telegram-skill-bot.${PROJECT_SLUG}"
PLIST_FILE="$HOME/Library/LaunchAgents/${PLIST_LABEL}.plist"
mkdir -p "$LOGS_DIR"

# ── PID utility functions ──

read_pid() {
    [ -f "$PID_FILE" ] && cat "$PID_FILE"
}

read_supervisor_pid() {
    [ -f "$SUPERVISOR_PID_FILE" ] && cat "$SUPERVISOR_PID_FILE"
}

is_running() {
    local pid
    pid="$(read_pid)"
    [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

is_supervisor_running() {
    local pid
    pid="$(read_supervisor_pid)"
    [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

cleanup_pid() {
    rm -f "$PID_FILE" 2>/dev/null || true
}

# True iff /proc/<pid>/cmdline is exactly a telegram_bot bot for THIS project
# root: a `telegram_bot` argv token plus a `--path` token whose immediately
# following argument equals PROJECT_ROOT *literally*. NUL-delimited exact
# comparison — no regex — so paths with ERE metacharacters (. + ( ) space …)
# can neither false-match nor be missed.
_cmdline_is_project_bot() {
    local file="$1" arg has_module=0 path_match=0
    local -a argv=()
    # `2>/dev/null` precedes the input redirection: redirections are applied
    # left to right, so with `< "$file" 2>/dev/null` the shell's "No such file"
    # for an unreadable cmdline is emitted before stderr is silenced and leaks
    # to the caller. A racing process can exit between pgrep and this read, so
    # the miss is expected and must stay quiet. Return value is unchanged.
    while IFS= read -r -d '' arg; do argv+=("$arg"); done 2>/dev/null < "$file"
    local i
    for ((i = 0; i < ${#argv[@]}; i++)); do
        [ "${argv[i]}" = "telegram_bot" ] && has_module=1
        if [ "${argv[i]}" = "--path" ] \
            && [ "$((i + 1))" -lt "${#argv[@]}" ] \
            && [ "${argv[$((i + 1))]}" = "$PROJECT_ROOT" ]; then
            path_match=1
        fi
    done
    [ "$has_module" = 1 ] && [ "$path_match" = 1 ]
}

# /proc-less fallback (e.g. macOS): literal substring match on the ps argv
# string. `case` globs treat PROJECT_ROOT as a literal, so no regex injection;
# the trailing space/end anchor stops `/root` matching `/rootX`.
_ps_argv_is_project_bot() {
    local pid="$1" args
    args="$(ps -o args= -p "$pid" 2>/dev/null)" || return 1
    case "$args" in
        *"-m telegram_bot "*) : ;;
        *) return 1 ;;
    esac
    case "$args" in
        *"--path $PROJECT_ROOT") return 0 ;;
        *"--path $PROJECT_ROOT "*) return 0 ;;
        *) return 1 ;;
    esac
}

# Channel this start.sh invocation owns. Unset/empty/unknown collapse to
# telegram — the historical default, and the systemd Telegram unit does not
# set CCC_CHANNEL. Matrix frontends set CCC_CHANNEL=matrix and a separate
# BOT_DATA_DIR; they share --path but are a different service.
_this_bridge_channel() {
    case "${CCC_CHANNEL:-telegram}" in
        matrix|hande) printf '%s\n' "$CCC_CHANNEL" ;;
        *) printf '%s\n' telegram ;;
    esac
}

# Read CCC_CHANNEL from a NUL-delimited environ file (/proc/<pid>/environ or
# a test fixture). Missing file, empty file, or unset/unknown value => telegram.
_environ_bridge_channel() {
    local file="$1" arg
    while IFS= read -r -d '' arg; do
        case "$arg" in
            CCC_CHANNEL=matrix|CCC_CHANNEL=hande) printf '%s\n' "${arg#CCC_CHANNEL=}"; return 0 ;;
            CCC_CHANNEL=*) printf '%s\n' telegram; return 0 ;;
        esac
    done 2>/dev/null < "$file"
    printf '%s\n' telegram
}

_environ_is_this_channel() {
    [ "$(_environ_bridge_channel "$1")" = "$(_this_bridge_channel)" ]
}

# Print the value of NAME from a NUL-delimited environ file; fails when the file
# is unreadable or NAME is absent. Used to locate a Matrix frontend's data dir,
# which only lives in that process's unit environment (#2312).
_environ_value() { # <environ-file> <NAME>
    local file="$1" name="$2" arg
    [ -r "$file" ] || return 1
    while IFS= read -r -d '' arg; do
        case "$arg" in
            "$name="*) printf '%s\n' "${arg#"$name="}"; return 0 ;;
        esac
    done 2>/dev/null < "$file"
    return 1
}

# PIDs of `python -m telegram_bot --path $PROJECT_ROOT` processes for THIS
# project root AND this CCC_CHANNEL, regardless of pid-file state. Covers
# unmanaged instances whose pid file was lost (pid-file race between concurrent
# instances) or never written — the same fallback the fleet watchdogs already
# use, so --status / --stop and the watchdogs agree on what "running" means.
#
# A Matrix frontend on the same --path is a different service (own data dir,
# own token, CCC_CHANNEL=matrix). Counting it as "already running" blocks the
# Telegram unit from starting, and --stop/reap_competing_pollers would kill it
# (jingun 2026-09-18: Telegram systemd crash-looped with "Bot is already
# running" while Matrix was healthy).
#
# pgrep -f gathers candidates by a metacharacter-free literal prefix; the exact
# owner is then confirmed against /proc/<pid>/cmdline (NUL-delimited), because
# inserting PROJECT_ROOT raw into the pgrep ERE mis-judged metacharacter paths
# and could self-inflict a getUpdates Conflict by launching a second instance.
find_project_bot_pids() {
    local pid
    while IFS= read -r pid; do
        [ -n "$pid" ] || continue
        if [ -r "/proc/$pid/cmdline" ]; then
            _cmdline_is_project_bot "/proc/$pid/cmdline" || continue
            if [ -r "/proc/$pid/environ" ]; then
                _environ_is_this_channel "/proc/$pid/environ" || continue
            fi
            printf '%s\n' "$pid"
        else
            _ps_argv_is_project_bot "$pid" && printf '%s\n' "$pid"
        fi
    done < <(pgrep -f -- "-m telegram_bot --path" 2>/dev/null || true)
}

# Print the direct parent pid of "$1". Linux /proc is preferred because it
# avoids locale/formatting differences; ps keeps the guard available on macOS
# and other /proc-less hosts. Failure is conservative: callers simply fall
# through to the existing lifecycle guards.
_parent_pid_of() {
    local pid="$1" ppid=""
    case "$pid" in
        ''|*[!0-9]*) return 1 ;;
    esac
    if [ -r "/proc/$pid/status" ]; then
        ppid="$(awk '$1 == "PPid:" { print $2; exit }' "/proc/$pid/status" 2>/dev/null)"
    else
        ppid="$(ps -o ppid= -p "$pid" 2>/dev/null | awk 'NR == 1 { print $1 }')"
    fi
    case "$ppid" in
        ''|*[!0-9]*) return 1 ;;
    esac
    printf '%s\n' "$ppid"
}

# True when process "$1" is "$2" or descends from it. Bound the walk so a
# corrupt/test process table cannot loop forever.
_pid_descends_from() {
    local current="$1" ancestor="$2" parent hops=0
    case "$current" in ''|*[!0-9]*) return 1 ;; esac
    case "$ancestor" in ''|*[!0-9]*) return 1 ;; esac
    while [ "$current" -gt 0 ] && [ "$hops" -lt 128 ]; do
        [ "$current" = "$ancestor" ] && return 0
        parent="$(_parent_pid_of "$current")" || return 1
        [ "$parent" = "$current" ] && return 1
        current="$parent"
        hops=$((hops + 1))
    done
    return 1
}

# Print the target bridge ancestor when this start.sh is itself running below
# the live bot/supervisor. An in-turn Claude/Codex Bash call has exactly this
# shape: bridge -> provider -> shell -> start.sh. Letting --restart reach
# do_stop would terminate the restart driver before its start/readiness half,
# leaving Telegram offline (#706).
restart_caller_bridge_ancestor() {
    local caller="${BASHPID:-$$}" pid
    local -a candidates=(
        "$(read_pid 2>/dev/null || true)"
        "$(read_supervisor_pid 2>/dev/null || true)"
    )
    while IFS= read -r pid; do
        candidates+=("$pid")
    done < <(find_project_bot_pids)
    for pid in "${candidates[@]}"; do
        case "$pid" in
            ''|*[!0-9]*) continue ;;
        esac
        kill -0 "$pid" 2>/dev/null || continue
        if _pid_descends_from "$caller" "$pid"; then
            printf '%s\n' "$pid"
            return 0
        fi
    done
    return 1
}

# Terminate competing project-bot pollers for this PROJECT_ROOT and channel —
# other `python -m telegram_bot --path $PROJECT_ROOT` processes on the same
# CCC_CHANNEL that are NOT the pid passed in "$1" (the still-live current child,
# if any) and NOT the supervisor itself. A Matrix frontend on the same path is
# a different channel and must not be reaped. The daemon supervisor calls this
# before an auto-restart: a crash caused by a Telegram getUpdates 409 Conflict
# means a stray/second poller still holds the token, so without clearing it the
# relaunch 409s again and the supervisor burns the rapid-crash budget and gives
# up, leaving the bot down. No-op when no competitor exists (the common case
# for an ordinary crash).
reap_competing_pollers() {
    local keep="${1:-}" pid self_sup
    self_sup="$(read_supervisor_pid 2>/dev/null || true)"
    for pid in $(find_project_bot_pids); do
        [ -n "$keep" ] && [ "$pid" = "$keep" ] && continue
        [ -n "$self_sup" ] && [ "$pid" = "$self_sup" ] && continue
        echo "🧹 Clearing competing bot poller (PID: $pid) to resolve token conflict"
        kill "$pid" 2>/dev/null || true
        for _ in $(seq 1 5); do
            kill -0 "$pid" 2>/dev/null || break
            sleep 1
        done
        kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
    done
    return 0
}

cleanup_supervisor_pid() {
    rm -f "$SUPERVISOR_PID_FILE" 2>/dev/null || true
}

print_component_status() {
    local component="$1"
    local state="$2"
    local detail="$3"
    printf '   %s: %s' "$component" "$state"
    if [ -n "$detail" ]; then
        printf ' (%s)' "$detail"
    fi
    printf '\n'
}

configured_agent_provider() {
    local provider="${CCC_AGENT_PROVIDER:-}"
    if [ -z "$provider" ]; then
        provider="$(read_env_with_fallback "CCC_AGENT_PROVIDER")"
    fi
    if [ "$(printf '%s' "$provider" | tr '[:upper:]' '[:lower:]')" = "codex" ]; then
        echo "codex"
    elif [ "${provider,,}" = "danso" ]; then
        echo "danso"
    elif [ "${provider,,}" = "grok" ]; then
        echo "grok"
    else
        echo "claude"
    fi
}

configured_agent_label() {
    if [ "$(configured_agent_provider)" = "codex" ]; then
        echo "Codex"
    elif [ "$(configured_agent_provider)" = "danso" ]; then
        echo "Danso"
    elif [ "$(configured_agent_provider)" = "grok" ]; then
        echo "Grok (restricted frontend; generic health unsupported)"
    else
        echo "Claude"
    fi
}

render_status_from_health() {
    # The staleness threshold, component state → icon mapping, and elapsed-time
    # formatting are single-sourced in bridge/utils/health_render.py (#455). It
    # is run by path with the system python3 (no venv/import required) so the
    # --status fallback behavior is unchanged.
    python3 "$SCRIPT_DIR/utils/health_render.py" "$1" "$2" "$3" "$4" ${5:+"$5"}
}

render_turn_occupancy_from_health() {
    # Reuse the canonical renderer while selecting only the occupancy line for
    # the alive-but-unmanaged status branch.
    render_status_from_health "$1" "$2" "$3" "$4" \
        | sed -n '/^   Turn occupancy:/p'
}

# ── Action handlers ──

# MainPID of the active systemd service that manages THIS bridge, if any (empty
# when no systemd unit owns it, systemctl is unavailable, or the unit is
# inactive). Delegates the scope/unit-name/ownership rules to service-systemd.sh
# so --status agrees with --restart on what "managed" means.
service_managed_main_pid() {
    local main_pid
    main_pid="$(bash "$SCRIPT_DIR/service-systemd.sh" main-pid 2>/dev/null)" || return 1
    [ -n "$main_pid" ] && [ "$main_pid" != "0" ] || return 1
    printf '%s\n' "$main_pid"
}

# Shared fallback for do_status when the pid file is missing or stale: a bot
# process for this project may still be alive (unmanaged — e.g. its pid file
# was deleted by a dying concurrent instance, or it was started foreground in
# an ssh session). Report it instead of declaring the bot dead.
report_unmanaged_or_dead() {
    local reason="$1" live_pids agent_label managed_pid
    agent_label="$(configured_agent_label)"
    live_pids="$(find_project_bot_pids | tr '\n' ' ' | sed 's/ $//')"
    if [ -n "$live_pids" ]; then
        # Reconcile with the service manager first: if the live project bot is
        # the active systemd MainPID, the bot is genuinely service-managed and
        # healthy — its pid file was merely lost to the concurrent-instance race
        # (see find_project_bot_pids). Report the true health snapshot as
        # "available" instead of "degraded" so fleet watchdogs and operators are
        # not misled by a bookkeeping gap the service manager already covers.
        managed_pid="$(service_managed_main_pid 2>/dev/null || true)"
        if [ -n "$managed_pid" ] && kill -0 "$managed_pid" 2>/dev/null \
            && printf ' %s ' "$live_pids" | grep -q " $managed_pid "; then
            render_status_from_health \
                "$HEALTH_FILE" "$managed_pid" "$HEALTH_STALE_SECONDS" \
                "$(configured_agent_provider)"
            return 0
        fi
        echo "🟡 Bot status: degraded"
        print_component_status "Process" "alive" "unmanaged PID(s): $live_pids ($reason)"
        print_component_status "Service" "degraded" "running without pid file; not recoverable by --status/--stop bookkeeping"
        render_turn_occupancy_from_health \
            "$HEALTH_FILE" "$live_pids" "$HEALTH_STALE_SECONDS" \
            "$(configured_agent_provider)"
        echo "💡 Recover: $0 --path \"$PROJECT_ROOT\" --stop && $0 --path \"$PROJECT_ROOT\" --daemon"
        return 0
    fi
    echo "🔴 Bot status: unavailable"
    print_component_status "Process" "dead" "$reason"
    print_component_status "Service" "unavailable" "process not running"
    print_component_status "Telegram" "unavailable" "process not running"
    print_component_status "$agent_label" "unavailable" "process not running"
}

# --status for the Matrix channel (#2312). start.sh's own state (pid file,
# HEALTH_FILE) is always the Telegram bridge's, so rendering it for
# `--channel matrix` (or an inherited CCC_CHANNEL=matrix) showed Telegram's turn
# occupancy as the Matrix frontend's -- an operator checking "is Matrix idle?"
# saw idle while a Matrix turn ran. The frontend writes health.json under its
# own BOT_DATA_DIR, which only exists in its unit environment, so read it from
# the live process found by the channel-aware find_project_bot_pids. Never fall
# back to the Telegram file: an unknown data dir is reported as such.
do_status_frontend() { # <channel>  (matrix | hande; #2312, #2380)
    local channel="$1" label live_pids pid count data_dir cwd provider
    case "$channel" in hande) label=Hande ;; *) label=Matrix ;; esac
    live_pids="$(find_project_bot_pids | tr '\n' ' ' | sed 's/ $//')"
    count=0
    for pid in $live_pids; do count=$((count + 1)); done
    if [ "$count" -eq 0 ]; then
        echo "🔴 Bot status: unavailable"
        print_component_status "Process" "dead" "no $label frontend for this --path"
        print_component_status "Service" "unavailable" "process not running"
        print_component_status "$label" "unavailable" "process not running"
        echo "💡 $label frontend:  systemctl status ccc-$channel-bridge  (Termux: sv status ccc-$channel-bridge)"
        return 0
    fi
    if [ "$count" -gt 1 ]; then
        echo "🟡 Bot status: degraded"
        print_component_status "Process" "alive" "multiple $label frontends: $live_pids"
        print_component_status "Service" "degraded" "ambiguous $label frontend; inspect each unit"
        return 0
    fi
    pid="$live_pids"
    if ! data_dir="$(_environ_value "/proc/$pid/environ" BOT_DATA_DIR)" || [ -z "$data_dir" ]; then
        echo "🟡 Bot status: degraded"
        print_component_status "Process" "alive" "PID: $pid"
        print_component_status "Service" "degraded" "$label data dir unknown (BOT_DATA_DIR not readable from the frontend environment)"
        return 0
    fi
    case "$data_dir" in
        /*) ;;
        *)
            cwd="$(readlink "/proc/$pid/cwd" 2>/dev/null)" || cwd=""
            data_dir="${cwd:-$PROJECT_ROOT}/$data_dir"
            ;;
    esac
    provider="$(_environ_value "/proc/$pid/environ" CCC_AGENT_PROVIDER 2>/dev/null)" \
        || provider="$(configured_agent_provider)"
    echo "📡 Channel: $channel (health: $data_dir/health.json)"
    render_status_from_health \
        "$data_dir/health.json" "$pid" "$HEALTH_STALE_SECONDS" "$(printf '%s' "${provider:-claude}" | tr '[:upper:]' '[:lower:]')" "$label"
}

do_status() {
    local pid channel
    channel="$(_this_bridge_channel)"
    if [ "$channel" != telegram ]; then
        do_status_frontend "$channel"
        exit 0
    fi
    pid="$(read_pid)"
    if [ -z "$pid" ]; then
        report_unmanaged_or_dead "no PID file"
        exit 0
    fi
    if kill -0 "$pid" 2>/dev/null; then
        render_status_from_health \
            "$HEALTH_FILE" "$pid" "$HEALTH_STALE_SECONDS" "$(configured_agent_provider)"
    else
        cleanup_pid
        report_unmanaged_or_dead "stale PID: $pid"
    fi
    exit 0
}

# One wall-clock grace budget for all stop targets: the Python bridge drains
# for45s, then tears down. Match systemd's70s allowance, not the old10s kill.
# The override is useful for bounded recovery/testing; shorter values explicitly
# shorten the drain allowance. Validate it before signalling any process.
# A zombie has exited and cannot poll or retain open token-lock descriptors,
# even though kill -0 succeeds until its parent reaps it. Unknown state remains
# conservatively live. /proc avoids platform ps differences; macOS uses ps.
_stop_process_state() {
    if [ -r "/proc/$1/status" ]; then
        awk '$1 == "State:" { print $2; exit }' "/proc/$1/status" 2>/dev/null
    else
        LC_ALL=C ps -o stat= -p "$1" 2>/dev/null | awk 'NR == 1 { print $1 }'
    fi
}

stop_pid_alive() {
    kill -0 "$1" 2>/dev/null || return 1
    case "$(_stop_process_state "$1")" in Z*) return 1 ;; esac
    return 0
}

stop_live_targets() {
    local target
    for target in "$@"; do
        stop_pid_alive "$target" && printf '%s\n' "$target"
    done
    return 0
}

do_stop() {
    local pid supervisor_pid upid target known live deadline delegated
    local grace="${CCC_BRIDGE_STOP_GRACE_SECONDS:-70}"
    local stopped_service=0
    local -a targets=() forwarded=()
    if [[ ! "$grace" =~ ^[1-9][0-9]{0,3}$ ]] || [ "$grace" -gt 3600 ]; then
        echo "❌ CCC_BRIDGE_STOP_GRACE_SECONDS must be an integer from1 to3600" >&2
        exit 2
    fi
    supervisor_pid="$(read_supervisor_pid)"
    pid="$(read_pid)"
    # Snapshot before signalling: a supervisor forwards TERM during its EXIT
    # cleanup. Remember its descendants before they can be reparented, so we
    # never send a second TERM (which means force to the Python drain handler).
    for target in "$supervisor_pid" "$pid" $(find_project_bot_pids); do
        [ -n "$target" ] || continue
        stop_pid_alive "$target" || continue
        known=0
        for upid in "${targets[@]}"; do
            [ "$upid" = "$target" ] && known=1
        done
        [ "$known" -eq 1 ] && continue
        targets+=("$target")
        if [ -n "$supervisor_pid" ] && [ "$target" != "$supervisor_pid" ] \
            && stop_pid_alive "$supervisor_pid" \
            && [ "$(_parent_pid_of "$target")" = "$supervisor_pid" ]; then
            forwarded+=("$target")
        fi
    done

    if [ -f "$PLIST_FILE" ]; then
        echo "🛑 Stopping launchd service: $PLIST_LABEL..."
        if ! launchctl bootout "gui/$(id -u)/${PLIST_LABEL}" 2>/dev/null \
            && ! launchctl unload "$PLIST_FILE" 2>/dev/null; then
            echo "❌ Stop failed: launchd unload failed; retaining PID and token-lock files"
            exit 1
        fi
        stopped_service=1
        sleep 1
    fi

    deadline=$((SECONDS + grace))
    for target in "${targets[@]}"; do
        # Successful service unload already requests termination. Repeating it
        # here could turn a still-running service drain into an explicit force.
        [ "$stopped_service" -eq 1 ] && continue
        delegated=0
        for upid in "${forwarded[@]}"; do
            [ "$upid" = "$target" ] && delegated=1
        done
        [ "$delegated" -eq 1 ] && continue
        if [ "$target" = "$supervisor_pid" ]; then
            echo "🛑 Stopping daemon supervisor (PID: $target)..."
        elif [ "$target" = "$pid" ]; then
            echo "🛑 Stopping bot process (PID: $target)..."
        else
            echo "🛑 Stopping unmanaged bot process (PID: $target)..."
        fi
        kill "$target" 2>/dev/null || true
    done
    live="$(stop_live_targets "${targets[@]}")"
    while [ -n "$live" ] && [ "$SECONDS" -lt "$deadline" ]; do
        sleep 1
        live="$(stop_live_targets "${targets[@]}")"
    done
    if [ -n "$live" ]; then
        echo "⚠️  Stop grace expired after ${grace}s; sending SIGKILL to remaining process(es): $live"
        for target in $live; do
            kill -9 "$target" 2>/dev/null || true
        done
        # SIGKILL delivery is asynchronous. Bound the final exit observation
        # separately and retain bookkeeping if the kernel still reports a PID.
        deadline=$((SECONDS + 2))
        live="$(stop_live_targets "${targets[@]}")"
        while [ -n "$live" ] && [ "$SECONDS" -lt "$deadline" ]; do
            sleep 0.1
            live="$(stop_live_targets "${targets[@]}")"
        done
        if [ -n "$live" ]; then
            echo "❌ Stop failed: process refuses to exit (PID(s): $live); retaining PID and token-lock files"
            exit 1
        fi
    fi

    # Rescan before releasing bookkeeping: an unexpected newly discovered bot
    # is not a license to spawn a replacement on top of it.
    live="$(while IFS= read -r target; do
        stop_live_targets "$target"
    done < <(find_project_bot_pids))"
    if [ -n "$live" ]; then
        echo "❌ Stop failed: project process still running (PID(s): $live); retaining PID and token-lock files"
        exit 1
    fi
    cleanup_pid
    cleanup_supervisor_pid
    cleanup_token_lock_if_safe "$supervisor_pid" "$pid"
    if [ "$stopped_service" -eq 1 ] || [ -n "$supervisor_pid" ] || [ -n "$pid" ] || [ "${#targets[@]}" -gt 0 ]; then
        echo "✅ Bot stopped"
    else
        echo "⚪ Bot is not running"
    fi
    exit 0
}

read_env_value() {
    local key="$1"
    local file="${2:-$ENV_FILE}"
    [ -f "$file" ] || return 0
    local line
    line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}[[:space:]]*=" "$file" | tail -n1)"
    [ -n "$line" ] || return 0
    local value="${line#*=}"
    value="$(printf '%s' "$value" | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//')"
    case "$value" in
        \"*\"*)
            # Quoted value, possibly followed by an inline comment: keep the
            # quoted span only. Quotes used to be stripped BEFORE the comment,
            # so `KEY="v" # c` yielded `v"` — a trailing quote that poisoned
            # every key read through this parser (proxy URL included, which
            # then gets baked into systemd units).
            value="${value#\"}"
            value="${value%%\"*}"
            ;;
        \'*\'*)
            value="${value#\'}"
            value="${value%%\'*}"
            ;;
        *)
            # Unquoted: strip the inline comment, then legacy edge trims.
            value="${value%% \#*}"
            value="$(printf '%s' "$value" | sed -E 's/[[:space:]]+$//')"
            value="${value%\"}"
            value="${value#\"}"
            value="${value%\'}"
            value="${value#\'}"
            ;;
    esac
    echo "$value"
}

upsert_env_value() {
    local key="$1"
    local value="$2"
    local file="$3"
    local tmp_file

    tmp_file="$(mktemp "${file}.tmp.XXXXXX")" || return 1

    if awk -v key="$key" -v value="$value" '
        BEGIN { updated = 0 }
        $0 ~ "^[[:space:]]*" key "[[:space:]]*=" {
            if (!updated) {
                print key "=" value
                updated = 1
            }
            next
        }
        { print }
        END {
            if (!updated) {
                print key "=" value
            }
        }
    ' "$file" > "$tmp_file"; then
        mv "$tmp_file" "$file"
        return 0
    fi

    rm -f "$tmp_file"
    return 1
}

_is_valid_token() {
    [ -n "$1" ] && [ "$1" != "your_bot_token_here" ]
}

# Read a config value from project .env, falling back to bot source dir .env
# NOTE: For comprehensive env merging at startup, merge_env_files() is preferred
read_env_with_fallback() {
    local key="$1"
    local value
    value="$(read_env_value "$key")"
    if [ -z "$value" ]; then
        value="$(read_env_value "$key" "$SCRIPT_DIR/.env")"
    fi
    echo "$value"
}

# Merge project .env with global fallback .env
# Project .env values take precedence over global .env
merge_env_files() {
    local project_env="$ENV_FILE"
    local global_env="$SCRIPT_DIR/.env"

    if [ ! -f "$global_env" ]; then
        return
    fi

    # Read all keys from global .env
    local keys key value project_value
    keys=$(grep -E "^[[:space:]]*(export[[:space:]]+)?[A-Za-z_][A-Za-z0-9_]*[[:space:]]*=" "$global_env" 2>/dev/null | \
           sed -E 's/^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*).*/\2/' | sort -u)

    for key in $keys; do
        # Preserve explicit runtime/backend selection across fallback exports.
        case "$key" in
            CCC_AGENT_PROVIDER|CCC_DANSO_CLI_PATH|CCC_DANSO_SANDBOX|CCC_DANSO_AUTH_MODE|DANSO_CHATGPT_AUTH_FILE|DANSO_CHATGPT_BASE_URL|OPENAI_API_KEY|DANSO_OPENAI_BASE_URL)
                if [ "${!key+x}" = x ]; then
                    continue
                fi
                ;;
        esac
        # Check if key exists in project .env
        project_value="$(read_env_value "$key" "$project_env")"
        if [ -z "$project_value" ]; then
            # Not in project .env, get from global and export
            value="$(read_env_value "$key" "$global_env")"
            if [ -n "$value" ]; then
                export "$key=$value"
            fi
        fi
    done
}

# ── Ensure project config exists and validate required settings ──
check_env() {
    if [ ! -f "$ENV_FILE" ]; then
        if [ -f "$ENV_EXAMPLE_FILE" ]; then
            echo "📝 Creating project config file..."
            cp "$ENV_EXAMPLE_FILE" "$ENV_FILE"
            echo "✅ Created: $ENV_FILE"
        else
            echo "❌ Error: config template not found: $ENV_EXAMPLE_FILE"
            exit 1
        fi
    fi

    local bot_token
    bot_token="$(read_env_value "TELEGRAM_BOT_TOKEN")"
    if _is_valid_token "$bot_token"; then
        return
    fi

    # Fallback: check bot source dir .env
    bot_token="$(read_env_value "TELEGRAM_BOT_TOKEN" "$SCRIPT_DIR/.env")"
    if _is_valid_token "$bot_token"; then
        echo "ℹ️  Using TELEGRAM_BOT_TOKEN from $SCRIPT_DIR/.env (fallback)"
        return
    fi

    # No valid token anywhere — guide user
    echo ""
    echo "⚠️  TELEGRAM_BOT_TOKEN is not configured"
    echo "Open Telegram, search @BotFather, send /newbot to create a bot and get the token."
    echo ""
    if [ -t 0 ]; then
        printf "Enter Bot Token: "
        read -r INPUT_TOKEN
        if [ -z "$INPUT_TOKEN" ]; then
            echo "❌ Token cannot be empty. Please re-run and enter a valid token."
            exit 1
        fi
        if ! upsert_env_value "TELEGRAM_BOT_TOKEN" "$INPUT_TOKEN" "$ENV_FILE"; then
            echo "❌ Failed to save token to $ENV_FILE"
            exit 1
        fi
        echo "✅ Token saved to $ENV_FILE"
        echo ""
        echo "💡 To configure optional settings (ALLOWED_USER_IDS, PROXY_URL, etc.), edit:"
        echo "   $ENV_FILE"
        echo ""
    else
        echo "Please edit the config file and set TELEGRAM_BOT_TOKEN:"
        echo "   $ENV_FILE"
        echo ""
        echo "💡 See comments in the file for optional settings. Re-run after configuration."
        exit 1
    fi
}

# ── Startup-service install/uninstall (extracted subcommands, #584 P3-2) ──
# The plist/unit generation and loader machinery lives in service-launchd.sh
# and service-systemd.sh so it is testable in isolation (see
# service-install.test.sh). Pre-flight guards that depend on start.sh state
# (check_env, running-instance and token-lock checks) stay here; the
# subcommands receive everything else via explicit flags/env:
#   --project-root  validated $PROJECT_ROOT
#   --proxy-url     PROXY_URL resolved through read_env_with_fallback (project
#                   .env first, then bot source dir .env — same order as the
#                   previous inline implementation)
#   --caller        $0, so user-facing hints keep the invoked script name
#   CCC_BRIDGE_TOKEN_LOCK_FILE  env: token-lock path from init_token_lock, so
#                   uninstall can clear a stale lock safely

do_install() {
    check_env
    init_token_lock
    # Refuse if an instance is already running (any startup mode)
    if is_running || is_supervisor_running; then
        echo "⚠️  Bot is already running. Use --stop first."
        exit 1
    fi
    if is_token_locked; then
        echo "⚠️  Another instance is already using the same Bot Token (PID: $(cat "$TOKEN_LOCK_FILE")). Stop it first."
        exit 1
    fi
    exec bash "$SCRIPT_DIR/service-launchd.sh" install \
        --project-root "$PROJECT_ROOT" \
        --proxy-url "$(read_env_with_fallback "PROXY_URL")" \
        --caller "$0"
}

do_uninstall() {
    init_token_lock
    export CCC_BRIDGE_TOKEN_LOCK_FILE="$TOKEN_LOCK_FILE"
    exec bash "$SCRIPT_DIR/service-launchd.sh" uninstall \
        --project-root "$PROJECT_ROOT" \
        --caller "$0"
}

# ── Linux systemd startup service (reboot-persistent) ──
# Mirrors do_install for Linux nodes, where `start.sh --install` (launchd)
# does not apply. Unit generation and systemctl handling live in
# service-systemd.sh (see its header for the unit semantics and the
# BRIDGE_SERVICE_NAME / CCC_SYSTEMD_DIR / CCC_SYSTEMCTL contracts).

do_install_systemd() {
    # Keep the systemd-availability hint BEFORE check_env so macOS users get
    # "use --install instead" without being walked through token setup first.
    if ! command -v "${CCC_SYSTEMCTL:-systemctl}" >/dev/null 2>&1; then
        echo "❌ systemctl not found — this host does not use systemd. On macOS use --install instead."
        exit 1
    fi
    check_env
    exec bash "$SCRIPT_DIR/service-systemd.sh" install \
        --project-root "$PROJECT_ROOT" \
        --proxy-url "$(read_env_with_fallback "PROXY_URL")" \
        --caller "$0"
}

do_uninstall_systemd() {
    exec bash "$SCRIPT_DIR/service-systemd.sh" uninstall --caller "$0"
}

do_version() {
    local current
    if ! current="$(get_checkout_version)"; then
        echo "❌ Unable to derive ccc-node checkout identity" >&2
        exit 1
    fi
    echo "ccc-node checkout: $current"
    exit 0
}

do_upgrade() {
    local updater="$REPO_ROOT/scripts/ccc-self-update.sh"
    local current rc

    if [ ! -x "$updater" ]; then
        echo "❌ Canonical updater is missing or not executable: $updater" >&2
        exit 1
    fi
    if ! validate_canonical_origin; then
        echo "❌ Refusing update: checkout origin is not canonical jinwon-int/ccc-node" >&2
        exit 4
    fi

    echo "🔄 Running canonical ccc-node updater..."
    if CCC_SELF_UPDATE_REPO="$REPO_ROOT" \
        CCC_SELF_UPDATE_BRANCH="main" \
        bash "$updater" run; then
        if ! current="$(get_checkout_version)"; then
            echo "❌ Update completed but installed checkout identity is unavailable" >&2
            exit 1
        fi
        echo "✅ Upgrade complete — installed checkout: $current"
        exit 0
    else
        rc=$?
        echo "❌ Canonical updater did not complete (exit $rc)" >&2
        exit "$rc"
    fi
}

# ── Token-based global lock (prevents duplicate instances across different project dirs) ──
# The lock FILE records the holder's pid (read by --status/--stop, the python
# health reporter, and service-launchd.sh: that contract is unchanged). What
# changed (#1480): the CLAIM is atomic. A read-then-write claim let two
# concurrent starts both pass the pre-flight check and both write the file,
# ending in a getUpdates Conflict. acquire_token_lock now holds a kernel flock
# on fd 8 for the holder's lifetime (inherited across `exec python`, so the
# bot itself keeps it), or — where util-linux flock is absent (Termux) — an
# atomic mkdir claim next to the file, with the pid file still deciding
# liveness so a dead holder is reclaimed exactly as before.
TOKEN_LOCK_FILE=""
TOKEN_LOCK_HELD=""

init_token_lock() {
    if [ -n "$TOKEN_LOCK_FILE" ]; then
        return 0
    fi
    local raw_token token_hash
    raw_token="$(read_env_with_fallback "TELEGRAM_BOT_TOKEN")"
    token_hash="$(printf '%s' "$raw_token" | md5 -q 2>/dev/null || printf '%s' "$raw_token" | md5sum | cut -d' ' -f1)"
    TOKEN_LOCK_DIR="$HOME/.telegram-bot-locks"
    TOKEN_LOCK_FILE="$TOKEN_LOCK_DIR/${token_hash}.pid"
    mkdir -p "$TOKEN_LOCK_DIR"
}

is_token_locked() {
    init_token_lock
    [ -f "$TOKEN_LOCK_FILE" ] || return 1
    local lock_pid
    lock_pid="$(cat "$TOKEN_LOCK_FILE")"
    [ -n "$lock_pid" ] && kill -0 "$lock_pid" 2>/dev/null
}

write_token_lock() {
    init_token_lock
    printf '%s\n' "$1" > "$TOKEN_LOCK_FILE"
}

token_lock_holder_pid() {
    cat "$TOKEN_LOCK_FILE" 2>/dev/null || true
}

# flock(1) stand-in: a kernel flock is attached to the OPEN FILE DESCRIPTION,
# which a child inherits, so python locking the inherited fd locks it for this
# shell too and the lock outlives the python child. Nodes without util-linux
# (Termux) still have python3 — the bot cannot run without it.
_flock_fd_via_python() { # <fd>
    python3 - "$1" <<'PY'
import fcntl, sys
try:
    fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    sys.exit(1)
PY
}

_token_lock_refuse() {
    echo "⚠️  Another instance is already using the same Bot Token (PID: $(token_lock_holder_pid)). Stop it first."
    return 1
}

# Exclusive create through bash's noclobber (open O_CREAT|O_EXCL), a builtin.
# mkdir(1) is not a lock on every system: Ubuntu 26.04's uutils mkdir let
# several concurrent creators of one path all succeed (11 of 200 rounds of 20
# creators on a GitHub runner; GNU mkdir and noclobber 0 of 200), which let two
# token-lock contenders win (#2738). A directory left at the path by an older
# start.sh also makes the create fail, so it is reclaimed like a stale claim.
_token_lock_create() { # <path>
    ( set -C; : > "$1" ) 2>/dev/null
}

# Inode + ctime of the last-resort claim; empty when it is missing or find
# lacks -printf. ctime tells a recreated claim apart even if the inode is reused.
_token_lock_claim_id() { # <path>
    find "$1" -maxdepth 0 -printf '%i:%C@' 2>/dev/null || true
}

# Atomically claim the token lock for <pid> (the process that will serve the
# token: the foreground bot after exec, or the daemon supervisor). Returns 0
# with the claim held for this process's lifetime, 1 (after printing why) when
# another live instance holds it. Never falls through to a shared claim.
acquire_token_lock() { # <pid>
    local pid="$1" flock_bin claim reclaim seen
    init_token_lock
    flock_bin="${CCC_FLOCK_CLI:-$(command -v flock || true)}"
    if [ -n "$flock_bin" ] && [ -f "$flock_bin" ] && [ -x "$flock_bin" ]; then
        TOKEN_LOCK_HELD="flock"
    elif command -v python3 >/dev/null 2>&1; then
        TOKEN_LOCK_HELD="python-flock"
    else
        TOKEN_LOCK_HELD="mkdir"
    fi
    if [ "$TOKEN_LOCK_HELD" != mkdir ]; then
        # Append mode: opening must never truncate a live holder's pid. The fd
        # stays open on purpose — closing it releases the lock. A kernel flock
        # dies with its holder, so a stale pid file never blocks a restart.
        if ! { exec 8>>"$TOKEN_LOCK_FILE"; } 2>/dev/null; then
            echo "❌ Error: cannot open token lock file: $TOKEN_LOCK_FILE"
            TOKEN_LOCK_HELD=""
            return 1
        fi
        if [ "$TOKEN_LOCK_HELD" = flock ]; then
            "$flock_bin" -n 8
        else
            _flock_fd_via_python 8
        fi || {
            exec 8>&-
            TOKEN_LOCK_HELD=""
            _token_lock_refuse
            return 1
        }
        write_token_lock "$pid"
        return 0
    fi
    # Last resort (no flock, no python3 — the bot itself cannot start then):
    # an exclusive create of the claim path (historically a mkdir, hence the
    # tier name and the ".d" suffix kept for compatibility). The claim outlives
    # a dead holder, so the pid file keeps deciding liveness — the stale-pid
    # recovery the old check had. The short wait covers a winner that owns the
    # claim but has not recorded its pid yet. Removing a dead holder's claim
    # goes through a sole-reclaimer token so two reclaimers can never delete
    # each other's fresh claim; a token abandoned by a reclaimer killed mid-step
    # is dropped after a minute.
    claim="$TOKEN_LOCK_FILE.d"
    reclaim="$claim.reclaim"
    if ! _token_lock_create "$claim"; then
        # Identity of the claim we lost to. If it is replaced while we wait, a
        # new claimant owns it and may not have recorded its pid yet, so the
        # pid file still names the dead holder; reclaiming it then would let
        # two contenders win (#2738). An unknown identity (no find -printf)
        # keeps the previous behaviour.
        seen="$(_token_lock_claim_id "$claim")"
        sleep 1
        is_token_locked && { TOKEN_LOCK_HELD=""; _token_lock_refuse; return 1; }
        if [ -e "$reclaim" ] && [ -n "$(find "$reclaim" -maxdepth 0 -mmin +1 2>/dev/null)" ]; then
            rm -rf "$reclaim"
        fi
        _token_lock_create "$reclaim" || { TOKEN_LOCK_HELD=""; _token_lock_refuse; return 1; }
        # Re-check under the token: a reclaimer that finished between our
        # first check and this point recorded its pid before releasing it,
        # and a replaced claim belongs to someone else.
        if is_token_locked || [ "$(_token_lock_claim_id "$claim")" != "$seen" ]; then
            rm -f "$reclaim"
            TOKEN_LOCK_HELD=""
            _token_lock_refuse
            return 1
        fi
        rm -rf "$claim"
        if ! _token_lock_create "$claim"; then
            rm -f "$reclaim"
            TOKEN_LOCK_HELD=""
            _token_lock_refuse
            return 1
        fi
        write_token_lock "$pid"
        rm -f "$reclaim"
        echo "🔒 token lock: flock unavailable; using mkdir fallback"
        return 0
    fi
    echo "🔒 token lock: flock unavailable; using mkdir fallback"
    write_token_lock "$pid"
}

cleanup_token_lock() {
    [ -n "$TOKEN_LOCK_FILE" ] || return 0
    # Keep the flock inode stable. If Python is unavailable, retain stale
    # bookkeeping for the next claimant instead of splitting the lock domain.
    command -v python3 >/dev/null 2>&1 || return 0
    python3 -I -B "$SCRIPT_DIR/token_lock.py" --path "$TOKEN_LOCK_FILE" \
        --expected-pid "${1:-$$}" --expected-pid "${2:-0}" --held-fd 8 \
        >/dev/null 2>&1 || true
}

cleanup_token_lock_if_safe() {
    [ -n "$TOKEN_LOCK_FILE" ] || init_token_lock
    # Eligibility and PID reads happen inside the kernel lock, not here.
    cleanup_token_lock "$1" "$2"
}

# ── Atomic restart (--restart) ──
# First-class stop→start→verify so rollouts never depend on ad-hoc
# `--stop && start &` compositions (2026-07-19 fleet rollout: a detached
# restart silently never executed; the wrong checkout's start.sh was invoked;
# pre-flight guards were bypassed so token resolution failed after the stop).
# Reuses the existing code paths only: pre-flight via check_env, stop via
# do_stop, start via THIS checkout's start.sh (which runs the normal start
# guards itself), readiness via the do_status internals.
#
# Exit codes:
#   0  restart verified — --status reports "available"
#   1  stop-failed        (old process refuses to exit within the bound)
#   2  start-failed       (start invocation failed / process died before ready)
#   3  supervisor-managed (systemd/launchd owns the bridge; restart it there)
#   4  not-available-within-timeout
#   5  self-invoked       (caller is inside the target bridge process tree)
#   6  refused before stop (preflight, prepared runtime, invalid window value)
#  10  wrong-channel     (resolves to matrix: start.sh manages only Telegram; #2177)
#
# Operator knobs (#1868; defaults preserve production behavior):
#   CCC_BRIDGE_RESTART_READY_TIMEOUT  seconds to wait for "available" (90;
#       180 on Termux per the #1868 owner decision; integer 1..3600,
#       validated before anything is stopped)
#   CCC_BRIDGE_RESTART_RECOVERY_READY_TIMEOUT  "available" window for the
#       one-shot --recovery-source attempt (integer 1..3600). Unset: when the
#       candidate failed by readiness TIMEOUT the recovery gets
#       max(2 x candidate window, 180s) — the cause is usually a slow device,
#       not a bad head, and recovery exists for service continuity; after a
#       start error it keeps the candidate window (unchanged behavior).
#   CCC_BRIDGE_RESTART_DEADLINE_EPOCH  optional outer watchdog deadline (epoch
#       seconds; ccc-self-update exports it). The recovery window is shrunk to
#       end 60s before it (floor 1s): the watchdog's process-group kill would
#       also take the recovery bridge, an early readiness verdict does not.
# Test seams:
#   CCC_BRIDGE_RESTART_STOP_TIMEOUT   seconds to wait for old-process exit (15)
#   CCC_BRIDGE_RESTART_SPAWN          start command override (this start.sh)
#
# Launch-attempted failures print one machine-readable line for callers such
# as ccc-self-update (#1868):
#   ccc-restart-outcome: {"schema":"ccc.restart-outcome.v1","candidate":...}
# (exactly one per controller run: the nested recovery run is told to stay quiet
# via CCC_BRIDGE_RESTART_SUPPRESS_OUTCOME=1; callers still take the last line)
# candidate/recovery kinds: timeout | start-error | stop-failed | rejected |
# unverified | not-configured | recovered | exit-<n>; serving: available |
# alive (a bridge process lives but is not available) | dead (none alive).

RESTART_OLD_PID=""
RESTART_OLD_SUPERVISOR_PID=""
RESTART_READY_DEFAULT=90
# Owner decision on #1868 (option 3): Termux devices get a 180s default.
RESTART_READY_DEFAULT_TERMUX=180
RESTART_READY_TIMEOUT="$RESTART_READY_DEFAULT"
RESTART_RECOVERY_MIN_WINDOW=180
# Reserve for the recovery's own stop/validation/launch inside an outer deadline.
RESTART_DEADLINE_MARGIN=60

restart_is_termux() {
    [ -n "${TERMUX_VERSION:-}" ] || [[ "${PREFIX:-}" == *"/com.termux/"* ]]
}

restart_window_valid() { # <value> — integer seconds 1..3600, no leading zero
    [[ "$1" =~ ^[1-9][0-9]{0,3}$ ]] && [ "$1" -le 3600 ]
}

# Validate the operator window knobs; called before anything is stopped.
restart_resolve_windows() {
    local default="$RESTART_READY_DEFAULT"
    restart_is_termux && default="$RESTART_READY_DEFAULT_TERMUX"
    RESTART_READY_TIMEOUT="${CCC_BRIDGE_RESTART_READY_TIMEOUT:-$default}"
    if ! restart_window_valid "$RESTART_READY_TIMEOUT"; then
        echo "❌ Restart refused before stop: CCC_BRIDGE_RESTART_READY_TIMEOUT must be an integer in 1..3600 (got '${CCC_BRIDGE_RESTART_READY_TIMEOUT}')."
        return 1
    fi
    if [ -n "${CCC_BRIDGE_RESTART_RECOVERY_READY_TIMEOUT:-}" ] \
        && ! restart_window_valid "$CCC_BRIDGE_RESTART_RECOVERY_READY_TIMEOUT"; then
        echo "❌ Restart refused before stop: CCC_BRIDGE_RESTART_RECOVERY_READY_TIMEOUT must be an integer in 1..3600 (got '${CCC_BRIDGE_RESTART_RECOVERY_READY_TIMEOUT}')."
        return 1
    fi
    return 0
}

# Recovery "available" window after a failed candidate (#1868). A candidate
# that TIMED OUT most likely met a slow device, and the retained recovery would
# fail the same window for the same reason; give it a longer one. Other
# candidate failures keep the candidate window unless the operator set one.
restart_recovery_window() { # <candidate-rc>
    local candidate="$RESTART_READY_TIMEOUT" window deadline remaining
    if [ -n "${CCC_BRIDGE_RESTART_RECOVERY_READY_TIMEOUT:-}" ] \
        && restart_window_valid "$CCC_BRIDGE_RESTART_RECOVERY_READY_TIMEOUT"; then
        window="$CCC_BRIDGE_RESTART_RECOVERY_READY_TIMEOUT"
    elif [ "$1" = 4 ]; then
        window=$((candidate * 2))
        [ "$window" -ge "$RESTART_RECOVERY_MIN_WINDOW" ] || window="$RESTART_RECOVERY_MIN_WINDOW"
    else
        window="$candidate"
    fi
    # Stay inside an outer watchdog. Its kill takes the whole process group —
    # including the freshly spawned recovery bridge — whereas a readiness
    # window that ends early only reports failure and leaves that process
    # running. So the deadline wins, down to a 1s floor.
    deadline="${CCC_BRIDGE_RESTART_DEADLINE_EPOCH:-}"
    if [[ "$deadline" =~ ^[1-9][0-9]{0,11}$ ]]; then
        remaining=$((deadline - $(date -u +%s) - RESTART_DEADLINE_MARGIN))
        if [ "$remaining" -lt "$window" ]; then
            window="$remaining"
            [ "$window" -ge 1 ] || window=1
        fi
    fi
    printf '%s\n' "$window"
}

restart_failure_kind() { # <rc>
    case "$1" in
        1) echo stop-failed ;;
        2) echo start-error ;;
        4) echo timeout ;;
        6) echo rejected ;;
        *) echo "exit-$1" ;;
    esac
}

# Who serves after a launch-attempted failure: "available <pid>", "alive <pid>"
# or "dead". Read-only (never signals, never cleans the PID file).
restart_serving_state() {
    local pid
    pid="$(read_pid)"
    [ -n "$pid" ] || pid="$(find_project_bot_pids 2>/dev/null | head -n1)"
    if [ -n "$pid" ] && stop_pid_alive "$pid"; then
        if [ "$(read_pid)" = "$pid" ] && render_status_from_health "$HEALTH_FILE" "$pid" \
            "$HEALTH_STALE_SECONDS" "$(configured_agent_provider)" 2>/dev/null \
            | grep -q "Bot status: available"; then
            printf 'available %s\n' "$pid"
        else
            printf 'alive %s\n' "$pid"
        fi
    else
        printf 'dead\n'
    fi
}

# <candidate-rc> <candidate-window> <recovery-kind> <recovery-rc|null> <recovery-window|null>
emit_restart_outcome() {
    local serving="" serving_pid="" previous_alive=false
    read -r serving serving_pid < <(restart_serving_state)
    [ -n "$RESTART_OLD_PID" ] && stop_pid_alive "$RESTART_OLD_PID" && previous_alive=true
    case "$serving" in
        available) echo "   Serving now: bridge PID $serving_pid is alive and available." ;;
        alive) echo "   Serving now: bridge PID $serving_pid is alive but NOT available (still starting or stuck)." ;;
        *) echo "   Serving now: NO live bridge process — the service is down." >&2 ;;
    esac
    echo "   Previously serving PID ${RESTART_OLD_PID:-none}: $([ "$previous_alive" = true ] && echo alive || echo dead)."
    # A nested recovery run leaves the one record to its controller.
    [ "${CCC_BRIDGE_RESTART_SUPPRESS_OUTCOME:-}" = 1 ] && return 0
    printf 'ccc-restart-outcome: {"schema":"ccc.restart-outcome.v1","candidate":"%s","candidate_exit":%d,"candidate_window":%d,"recovery":"%s","recovery_exit":%s,"recovery_window":%s,"serving":"%s","serving_pid":%s,"previous_pid":%s,"previous_alive":%s}\n' \
        "$(restart_failure_kind "$1")" "$1" "$2" "$3" "${4:-null}" "${5:-null}" \
        "${serving:-dead}" "${serving_pid:-null}" "${RESTART_OLD_PID:-null}" "$previous_alive"
}

restart_status_snapshot() {
    # do_status exits, so run it in a subshell to reuse it as a probe.
    ( do_status ) 2>/dev/null
}

restart_live_old_pids() {
    local pid
    for pid in "${RESTART_OLD_PID:-}" "${RESTART_OLD_SUPERVISOR_PID:-}"; do
        [ -n "$pid" ] && stop_pid_alive "$pid" && printf '%s\n' "$pid"
    done
    while IFS= read -r pid; do
        stop_live_targets "$pid"
    done < <(find_project_bot_pids)
}

transition_phase() { # <phase> [exit-code]; validated reports arrive on stdin
    [ -n "$TRANSITION_RUN" ] || return 0
    python3 -I -B "$SCRIPT_DIR/prepared_transition.py" advance --run "$TRANSITION_RUN" \
        --phase "$1" --exit-code "${2:-0}" || {
        echo "❌ Transition evidence failed; inspect retained attempt: $TRANSITION_RUN" >&2
        exit 9
    }
}

verify_previous_serving() { # <earliest-process-start>
    local pid
    pid="$(read_pid)"
    [ -n "$pid" ] && stop_pid_alive "$pid" || return 1
    printf '%s\n' "$RECOVERY_REPORT" | python3 -I -B "$SCRIPT_DIR/prepared_serving.py" \
        --health-file "$HEALTH_FILE" --pid "$pid" --not-before "$1" \
        --max-age "$HEALTH_STALE_SECONDS" || return 1
    [ "$(read_pid)" = "$pid" ] && stop_pid_alive "$pid"
}

finish_prepared_restart_failure() { # Only after old stop completed and launch was attempted.
    local candidate_rc="$1" recovery_rc=0 recovery_boundary recovery_window recovery_kind
    if [ -z "$TRANSITION_RUN" ]; then
        emit_restart_outcome "$candidate_rc" "$RESTART_READY_TIMEOUT" not-configured "" ""
        exit "$candidate_rc"
    fi
    transition_phase candidate_failed "$candidate_rc"
    # The retained previous start.sh already honors
    # CCC_BRIDGE_RESTART_READY_TIMEOUT, so the window is passed through the
    # environment rather than a flag the older source may not know.
    recovery_window="$(restart_recovery_window "$candidate_rc")"
    echo "↩️  Candidate failed ($(restart_failure_kind "$candidate_rc")); attempting the explicitly retained previous source/runtime once (available window ${recovery_window}s; candidate had ${RESTART_READY_TIMEOUT}s)."
    recovery_boundary="$(date -u +%s)"
    local recovery_args=(--path "$PROJECT_ROOT" --prepared-runtime "$RECOVERY_RUNTIME" --restart)
    [ "$DAEMON_MODE" -eq 0 ] || recovery_args+=(--daemon)
    CCC_BRIDGE_RESTART_READY_TIMEOUT="$recovery_window" CCC_BRIDGE_RESTART_SUPPRESS_OUTCOME=1 \
        bash "$RECOVERY_SOURCE/start.sh" "${recovery_args[@]}" || recovery_rc=$?
    if [ "$recovery_rc" -eq 0 ] && verify_previous_serving "$recovery_boundary"; then
        transition_phase recovered "$candidate_rc"
        echo "⚠️  Candidate update failed; previous prepared generation restored. Evidence: $TRANSITION_RUN"
        emit_restart_outcome "$candidate_rc" "$RESTART_READY_TIMEOUT" recovered 0 "$recovery_window"
        exit 7
    fi
    if [ "$recovery_rc" -eq 0 ]; then
        recovery_rc=4
        recovery_kind=unverified
    else
        recovery_kind="$(restart_failure_kind "$recovery_rc")"
    fi
    transition_phase recovery_failed "$recovery_rc"
    echo "❌ Candidate and recovery failed; retain both environments and inspect: $TRANSITION_RUN" >&2
    emit_restart_outcome "$candidate_rc" "$RESTART_READY_TIMEOUT" "$recovery_kind" "$recovery_rc" "$recovery_window"
    exit 8
}

do_restart() {
    local stop_timeout="${CCC_BRIDGE_RESTART_STOP_TIMEOUT:-15}"
    # Was 45s; bumped to 90 after gongyung 2026-08-05: a self-update-triggered
    # restart logged "not-available-within-timeout" at 45s while the node was
    # busy with a concurrent Claude worker, even though the supervisor's own
    # respawn brought the bot up healthy ~2min later on its own. The restart
    # call had already reported failure by then, so it read as a stale-code
    # incident until a live check showed the process was fine. The window is
    # RESTART_READY_TIMEOUT, validated by restart_resolve_windows (#1868).
    local spawn_cmd="${CCC_BRIDGE_RESTART_SPAWN:-$SCRIPT_DIR/start.sh}"
    # The spawn target is executed directly, so it depends on its shebang
    # resolving. `start.sh` declares `#!/bin/bash`, and Termux has neither
    # /bin/bash nor /usr/bin/env — exec fails with 126 "bad interpreter", so
    # --restart stops the bridge and never starts it back up (observed on
    # gongyung 2026-07-30: "Bot stopped" followed by start-failed). Changing
    # the shebang does not help there; the fix has to be at the call site.
    # Run the default target through the bash resolved from PATH. An explicit
    # CCC_BRIDGE_RESTART_SPAWN override is left to exec on its own terms.
    local -a spawn_launcher=()
    [ -z "${CCC_BRIDGE_RESTART_SPAWN:-}" ] && spawn_launcher=(bash)
    local waited live ready new_pid spawn_pid="" restart_log="" unit scope_flag
    local caller_ancestor="" daemon_hint=""
    local prepared_report="" serving_report="" launched_after=""

    # Refuse before ANY destructive lifecycle action when this restart driver
    # is a descendant of the bridge it would stop. This is intentionally before
    # the service-manager probe: an installed-but-inactive systemd unit can
    # coexist with a detached serving bridge, which is the exact nosuk incident
    # topology from #706.
    caller_ancestor="$(restart_caller_bridge_ancestor 2>/dev/null || true)"
    if [ -n "$caller_ancestor" ]; then
        unit="${BRIDGE_SERVICE_NAME:-ccc-telegram-bridge}.service"
        scope_flag=""
        [ "$(id -u)" = "0" ] || scope_flag=" --user"
        [ "$DAEMON_MODE" -eq 1 ] && daemon_hint=" -d"
        echo "⚠️  Restart refused: this command is running inside the target bridge process tree."
        echo "   owner=target-bridge caller=descendant action=refused-before-stop target-channel=$(_this_bridge_channel)"
        echo "   Stopping it here would terminate the restart driver before start/readiness verification."
        echo "💡 Re-run from a shell outside the bridge tree:"
        echo "   systemctl${scope_flag} restart $unit    # systemd installation"
        echo "   $0 --path \"$PROJECT_ROOT\" --restart${daemon_hint}    # unmanaged installation"
        exit 5
    fi

    # Supervisor-managed bridges: restarting underneath launchd KeepAlive or
    # systemd Restart=always causes supervisor fights. Conservative check —
    # refuse only when the manager clearly owns it.
    if [ -f "$PLIST_FILE" ]; then
        echo "⚠️  Bridge is managed by launchd ($PLIST_LABEL) — not restarting it here."
        echo "💡 Restart via the service manager: launchctl kickstart -k gui/$(id -u)/$PLIST_LABEL"
        exit 3
    fi
    if bash "$SCRIPT_DIR/service-systemd.sh" is-managed >/dev/null 2>&1; then
        unit="${BRIDGE_SERVICE_NAME:-ccc-telegram-bridge}.service"
        scope_flag=""
        [ "$(id -u)" = "0" ] || scope_flag=" --user"
        echo "⚠️  Bridge is managed by systemd (active unit: $unit) — not restarting it here."
        echo "💡 Restart via the service manager: systemctl${scope_flag} restart $unit"
        exit 3
    fi

    # Pre-flight BEFORE touching the running bot: fail while the old instance
    # is still up rather than after the stop (the 2026-07-19 mode where the
    # bot stayed down because the start half could not resolve its token).
    restart_resolve_windows || exit 6
    if [ -n "$RECOVERY_SOURCE" ]; then
        TRANSITION_RUN="$(python3 -I -B "$SCRIPT_DIR/prepared_transition.py" begin \
            --root "$BOT_DATA_DIR/runtime-transitions" --candidate-source "$SCRIPT_DIR" \
            --candidate-runtime "$PREPARED_RUNTIME" --previous-source "$RECOVERY_SOURCE" \
            --previous-runtime "$RECOVERY_RUNTIME" --launcher-pid "$$")" || exit 6
        echo "📝 Prepared transition evidence: $TRANSITION_RUN"
    fi
    merge_env_files
    if [ -n "$TRANSITION_RUN" ]; then
        if ! (check_env); then transition_phase rejected 6; exit 6; fi
    else
        check_env
    fi
    if [ -n "$PREPARED_RUNTIME" ]; then
        # Pin the exact successful pre-stop identity; never replace it with a
        # later receipt or infer the selected generation from generic status.
        prepared_report="$(validate_prepared_runtime)" || {
            printf '%s\n' "$prepared_report"
            transition_phase rejected 6
            exit 6
        }
        printf '%s\n' "$prepared_report"
    fi
    # Ordinary Termux restarts used to discover incompatible installed wheels
    # only after stopping a healthy bridge (#1577). Observe the selected venv;
    # never install or repair packages underneath the running process.
    if [ -z "$PREPARED_RUNTIME" ] && restart_is_termux; then
        if ! "$VENV_DIR/bin/python" -I -B "$SCRIPT_DIR/restart_preflight.py" \
            --bridge-dir "$SCRIPT_DIR" --venv-dir "$VENV_DIR" --project-env "$ENV_FILE" \
            "--process-unlocked=$DEPS_UNLOCKED_PROCESS"; then
            echo "❌ Restart refused before stop: Termux runtime preparation required."
            echo "   Prepare a compatible environment first; see docs/prepared-runtime-launch.md."
            exit 6
        fi
    fi
    if [ -n "$TRANSITION_RUN" ]; then
        if ! RECOVERY_REPORT="$("$RECOVERY_RUNTIME/runtime/bin/python" -I -B \
            "$RECOVERY_SOURCE/prepared_runtime.py" --bridge-dir "$RECOVERY_SOURCE" \
            --prepared-dir "$RECOVERY_RUNTIME")" || ! verify_previous_serving 1; then
            echo "❌ Previous prepared pair is invalid or does not match the current healthy process." >&2
            transition_phase rejected 6
            exit 6
        fi
        printf '%s\n%s\n' "$prepared_report" "$RECOVERY_REPORT" | transition_phase validated || exit 9
    fi

    RESTART_OLD_PID="$(read_pid)"
    RESTART_OLD_SUPERVISOR_PID="$(read_supervisor_pid)"
    if [ -z "$RESTART_OLD_PID" ]; then
        RESTART_OLD_PID="$(find_project_bot_pids | head -n1)"
    fi
    echo "🔁 Restarting bridge (old PID: ${RESTART_OLD_PID:-none})"

    # Stop: the exact --stop code path (launchd bootout, supervisor, managed
    # and unmanaged processes, token-lock cleanup). Subshell because do_stop
    # exits.
    if ! ( do_stop ); then
        echo "❌ Restart failed: stop-failed (--stop path exited nonzero)"
        transition_phase stop_failed 1
        exit 1
    fi

    # Bounded wait for the old process(es) to actually exit.
    waited=0
    live="$(restart_live_old_pids | tr '\n' ' ' | sed 's/ $//')"
    while [ -n "$live" ] && [ "$waited" -lt "$stop_timeout" ]; do
        sleep 1
        waited=$((waited + 1))
        live="$(restart_live_old_pids | tr '\n' ' ' | sed 's/ $//')"
    done
    if [ -n "$live" ]; then
        echo "❌ Restart failed: stop-failed — old process refuses to exit after ${stop_timeout}s (PID(s): $live)"
        echo "   Not starting a new instance on top of it."
        transition_phase stop_failed 1
        exit 1
    fi

    # Start via the same code paths the plain flags use, pinned to THIS
    # checkout's start.sh (a wrong-checkout start.sh was a 2026-07-19 mode).
    transition_phase launching
    launched_after="$(date -u +%s)"
    local spawn_args=("--path" "$PROJECT_ROOT")
    [ -n "$PREPARED_RUNTIME" ] && spawn_args+=("--prepared-runtime" "$PREPARED_RUNTIME")
    [ -n "$BOT_DEBUG" ] && spawn_args+=("--debug")
    [ -n "$REQUESTED_CHANNEL" ] && spawn_args+=("--channel" "$REQUESTED_CHANNEL")
    if [ "$DAEMON_MODE" -eq 1 ]; then
        # Same path as `start.sh --path <p> --daemon`.
        if ! "${spawn_launcher[@]}" "$spawn_cmd" "${spawn_args[@]}" --daemon; then
            echo "❌ Restart failed: start-failed (daemon start exited nonzero)"
            finish_prepared_restart_failure 2
        fi
    else
        # Same path as a plain foreground `start.sh --path <p>` run (its own
        # pre-flight guards, prepare_runtime, exec into the bot). Detached
        # from this terminal so the verified bridge survives the restart
        # command exiting; output goes to the restart log.
        restart_log="$LOGS_DIR/restart.log"
        nohup "${spawn_launcher[@]}" "$spawn_cmd" "${spawn_args[@]}" >> "$restart_log" 2>&1 &
        spawn_pid=$!
        echo "🚀 Starting bridge (spawn PID: $spawn_pid, log: $restart_log)"
    fi

    # Bounded readiness verification: poll the --status internals until the
    # health snapshot renders "available".
    waited=0
    ready=0
    while [ "$waited" -lt "$RESTART_READY_TIMEOUT" ]; do
        if [ -n "$PREPARED_RUNTIME" ]; then
            new_pid="$(read_pid)"
            if [ -n "$new_pid" ] && [ "$new_pid" != "$RESTART_OLD_PID" ] \
                && stop_pid_alive "$new_pid"; then
                if serving_report="$(printf '%s\n' "$prepared_report" | \
                    "$VENV_DIR/bin/python" -I -B "$SCRIPT_DIR/prepared_serving.py" \
                    --health-file "$HEALTH_FILE" --pid "$new_pid" \
                    --not-before "$launched_after" --max-age "$HEALTH_STALE_SECONDS")" \
                    && [ "$(read_pid)" = "$new_pid" ] && stop_pid_alive "$new_pid"; then
                    ready=1
                    printf '%s\n' "$serving_report"
                    break
                fi
            fi
        elif restart_status_snapshot | grep -q "Bot status: available"; then
            ready=1
            break
        fi
        if [ -n "$spawn_pid" ] && ! kill -0 "$spawn_pid" 2>/dev/null && ! is_running; then
            echo "❌ Restart failed: start-failed (spawned process exited before becoming available; see $restart_log)"
            finish_prepared_restart_failure 2
        fi
        sleep 1
        waited=$((waited + 1))
    done

    if [ "$ready" -ne 1 ]; then
        echo "❌ Restart failed: not-available-within-timeout (${RESTART_READY_TIMEOUT}s)"
        if [ -n "$PREPARED_RUNTIME" ]; then
            echo "   Selected prepared generation was not verified in a fresh serving process."
        fi
        echo "── last status ──"
        restart_status_snapshot
        echo "💡 The new process (if any) was left running — inspect with: $0 --path \"$PROJECT_ROOT\" --status"
        finish_prepared_restart_failure 4
    fi

    new_pid="$(read_pid)"
    echo "✅ Restart verified: bot available (old PID: ${RESTART_OLD_PID:-none} → new PID: ${new_pid:-unknown})"
    echo "── health ──"
    restart_status_snapshot
    transition_phase candidate_available
    exit 0
}

# Spawn this checkout's start.sh detached, naming the interpreter explicitly.
#
# Same call-site constraint do_restart documents above, on the other spawn
# path: executing start.sh directly makes the spawn depend on its `#!/bin/bash`
# shebang resolving, and Termux has neither /bin/bash nor /usr/bin/env. Under
# `nohup ... &` that failure is close to invisible — it leaves only
#   nohup: failed to run command '.../start.sh': No such file or directory
# in the daemon log while the caller prints a PID and exits 0 (#1151, observed
# on gongyung 2026-08-18). It reproduces only from spawning contexts without
# termux-exec's LD_PRELOAD, which is what rewrites the shebang when present, so
# it reads as intermittent. Changing the shebang does not fix it: /usr/bin/env
# is missing there too, and the declared interpreter has to keep working for
# the other nodes. The call site is the only place that can name it.
#
# Sets SPAWNED_PID. nohup execs, so that is the spawned process itself and
# stays a valid liveness handle for the caller.
spawn_start_sh_detached() { # <log> <args...>
    local log="$1"; shift
    nohup bash "$SCRIPT_DIR/start.sh" "$@" >> "$log" 2>&1 &
    SPAWNED_PID=$!
}

# Mask the userinfo of a URL for log output: http://user:pass@host:port/p
# becomes http://<redacted>@host:port/p. In daemon mode stdout lands in
# supervisor.log/restart.log, so the banner must never carry proxy
# credentials (#1480). Only the authority (up to the first '/') is inspected,
# and everything through its LAST '@' is dropped, so a raw '@' inside a
# password can never leak. URLs without userinfo pass through unchanged.
redact_url_userinfo() { # <url>
    local url="$1" head="" authority tail
    case "$url" in *://*) head="${url%%://*}://"; url="${url#*://}" ;; esac
    authority="${url%%/*}"
    tail="${url#"$authority"}"
    case "$authority" in *@*) authority="<redacted>@${authority##*@}" ;; esac
    printf '%s%s%s' "$head" "$authority" "$tail"
}

# ── Unit-test seam (#584 P3-2) ──
#
# Sourcing this file with CCC_START_SH_LIB_ONLY=1 yields the helper definitions
# without dispatching an action, so the process-identification predicates below
# can be unit-tested against fixtures instead of live processes. Everything
# above this point is definitions plus argument parsing; the first side effect
# of a real run is the dispatch immediately below, so no real invocation
# reaches here with the variable set and behaviour is unchanged for all of
# them. `return` succeeds only when sourced; the `exit` keeps a direct
# execution with the variable set from silently falling through to dispatch.
if [ -n "${CCC_START_SH_LIB_ONLY:-}" ]; then
    return 0 2>/dev/null || exit 0
fi

# ── Channel resolution (#2177) ──
# A provider shell spawned by the Matrix frontend inherits CCC_CHANNEL=matrix
# plus that frontend's SESSION_STORE_PATH / CCC_MATRIX_* settings. Running a
# Telegram restart there made start.sh act on the Matrix channel: it stopped
# the live Matrix frontend and launched a second Matrix frontend that crash-
# looped on the MatrixStore lock (a Termux node, 2026-10-08). The Matrix frontend is
# never started through start.sh (systemd/runit exec python directly), so a
# lifecycle action that resolves to matrix (inherited or --channel matrix) is
# refused (exit 10). --channel telegram overrides the inherited channel and
# drops the Matrix-scoped settings so they cannot leak into the started bridge.
_CHANNEL_SCOPED_VARS="SESSION_STORE_PATH CCC_BOT_ENV_FILE"
apply_requested_channel() {
    local inherited var
    [ -n "$REQUESTED_CHANNEL" ] || return 0
    inherited="$(_this_bridge_channel)"
    if [ "$REQUESTED_CHANNEL" != "$inherited" ]; then
        for var in $_CHANNEL_SCOPED_VARS ${!CCC_MATRIX_@} ${!CCC_HANDE_@}; do
            unset "$var"
        done
        echo "🔀 Channel: inherited $inherited -> requested $REQUESTED_CHANNEL (dropped inherited channel settings)"
    fi
    case "$REQUESTED_CHANNEL" in
        matrix|hande) export CCC_CHANNEL="$REQUESTED_CHANNEL" ;;
        *) unset CCC_CHANNEL ;;  # telegram is the default; the Telegram unit never sets it
    esac
}
guard_inherited_channel() {
    local channel source
    [ "$INTERNAL_RUN" -eq 0 ] || return 0
    case "$ACTION" in run|stop|restart) ;; *) return 0 ;; esac
    channel="$(_this_bridge_channel)"
    [ "$channel" != telegram ] || return 0
    source="inherited CCC_CHANNEL=$channel"
    [ "$REQUESTED_CHANNEL" = "$channel" ] && source="--channel $channel"
    # start.sh's state is Telegram's whatever the channel (BOT_DATA_DIR is
    # always <path>/.telegram_bot: pid, supervisor and token-lock files), so
    # acting "as $channel" would stop or shadow the Telegram bridge as well.
    # The same holds for the hande frontend (#2380): its own unit, its own data dir.
    echo "❌ Refused: action=$ACTION target-channel=$channel ($source)."
    echo "   start.sh manages only the Telegram bridge; the $channel frontend runs under its own"
    echo "   service. A provider shell of the $channel bridge inherits CCC_CHANNEL=$channel."
    echo "💡 Telegram bridge:  $0 --path \"$PROJECT_ROOT\" --$( [ "$ACTION" = run ] && echo daemon || echo "$ACTION" ) --channel telegram"
    echo "   $channel frontend:  systemctl restart ccc-$channel-bridge  (Termux: sv restart ccc-$channel-bridge)"
    exit 10
}
apply_requested_channel
guard_inherited_channel

# ── Dispatch action ──

case "$ACTION" in
    status)    do_status ;;
    stop)      do_stop ;;
    restart)   do_restart ;;
    install)           do_install ;;
    uninstall)         do_uninstall ;;
    install-systemd)   do_install_systemd ;;
    uninstall-systemd) do_uninstall_systemd ;;
    upgrade)           do_upgrade ;;
    version)           do_version ;;
    reap-competing-pollers) reap_competing_pollers ""; exit 0 ;;
    run)       ;; # Continue to startup flow below
esac

# Check for updates (skip if running upgrade action)
[ "$ACTION" = "run" ] && [ "$INTERNAL_RUN" -eq 0 ] && check_update

load_optional_env() {
    local env_cli
    env_cli="$(read_env_with_fallback "CLAUDE_CLI_PATH")"
    if [ -n "$env_cli" ] && [ -z "$CLAUDE_CLI_PATH" ]; then
        export CLAUDE_CLI_PATH="$env_cli"
    fi

    local proxy_url
    proxy_url="$(read_env_with_fallback "PROXY_URL")"
    if [ -n "$proxy_url" ]; then
        export http_proxy="$proxy_url"
        export https_proxy="$proxy_url"
        export all_proxy="$proxy_url"
        export no_proxy="localhost,127.0.0.1,192.168.0.0/16,10.0.0.0/8,172.16.0.0/12"
        echo "🌐 Proxy configured: $(redact_url_userinfo "$proxy_url")"
    fi
}

maybe_setup_agent_cli() {
    local provider codex_cli piri_cli danso_cli danso_sandbox
    provider="${CCC_AGENT_PROVIDER:-$(read_env_with_fallback "CCC_AGENT_PROVIDER")}"
    provider="${provider:-claude}"

    case "${provider,,}" in
        grok)
            grok_transport="${CCC_GROK_TRANSPORT:-$(read_env_with_fallback "CCC_GROK_TRANSPORT")}"
            grok_transport="${grok_transport:-local}"
            if [ "${grok_transport,,}" = "local" ]; then
                echo "✅ Grok local transport; poller runs on the Grok computer (no Seoseo hop)"
                export CCC_GROK_TRANSPORT=local
                return
            fi
            if ! command -v ssh >/dev/null 2>&1; then
                echo "❌ Error: Grok SSH transport requires the local SSH client"
                exit 1
            fi
            echo "✅ Grok SSH client available; explicit journal and authenticated startup checks still required"
            return
            ;;
        codex)
            codex_cli="$(read_env_with_fallback "CCC_CODEX_CLI_PATH")"
            codex_cli="${codex_cli:-codex}"
            if [[ "$codex_cli" == */* ]]; then
                if [ ! -f "$codex_cli" ] || [ ! -x "$codex_cli" ]; then
                    echo "❌ Error: configured Codex CLI is not executable"
                    exit 1
                fi
            elif ! command -v "$codex_cli" >/dev/null 2>&1; then
                echo "❌ Error: Codex CLI not found. Install Codex CLI or set CCC_CODEX_CLI_PATH in .env"
                exit 1
            fi
            echo "✅ Codex provider CLI is available"
            return
            ;;
        danso)
            danso_cli="${CCC_DANSO_CLI_PATH:-$(read_env_with_fallback "CCC_DANSO_CLI_PATH")}"
            danso_cli="${danso_cli:-danso}"
            if ! command -v "$danso_cli" >/dev/null 2>&1; then
                echo "❌ Error: Danso CLI unavailable; set CCC_DANSO_CLI_PATH"
                exit 1
            fi
            danso_sandbox="${CCC_DANSO_SANDBOX:-$(read_env_with_fallback "CCC_DANSO_SANDBOX")}"
            danso_sandbox="${danso_sandbox:-host}"
            case "$danso_sandbox" in
                host) ;;
                bubblewrap)
                    if ! command -v bwrap >/dev/null 2>&1; then
                        echo "❌ Error: Danso bubblewrap mode requires bubblewrap"
                        exit 1
                    fi
                    ;;
                *) echo "❌ Error: unsupported CCC_DANSO_SANDBOX"; exit 1 ;;
            esac
            echo "✅ Danso provider CLI is available"
            return
            ;;
        piri)
            piri_cli="$(read_env_with_fallback "CCC_PIRI_CLI_PATH")"
            piri_cli="${piri_cli:-piri}"
            if [[ "$piri_cli" == */* ]]; then
                if [ ! -f "$piri_cli" ] || [ ! -x "$piri_cli" ]; then
                    echo "❌ Error: configured Piri CLI is not executable"
                    exit 1
                fi
            elif ! command -v "$piri_cli" >/dev/null 2>&1; then
                echo "❌ Error: Piri CLI not found. Install Piri or set CCC_PIRI_CLI_PATH in .env"
                exit 1
            fi
            echo "✅ Piri provider CLI is available"
            return
            ;;
        claude)
            ;;
        crush)
            crush_cli="$(read_env_with_fallback "CCC_CRUSH_CLI_PATH")"
            crush_cli="${crush_cli:-crush}"
            if [[ "$crush_cli" == */* ]]; then
                if [ ! -f "$crush_cli" ] || [ ! -x "$crush_cli" ]; then
                    echo "❌ Error: configured crush CLI is not executable"
                    exit 1
                fi
            elif ! command -v "$crush_cli" >/dev/null 2>&1; then
                echo "❌ Error: crush CLI not found. Install crush or set CCC_CRUSH_CLI_PATH in .env"
                exit 1
            fi
            echo "✅ crush provider CLI is available"
            return
            ;;
        *)
            echo "❌ Error: unsupported CCC_AGENT_PROVIDER (expected claude, codex, crush, piri, danso, or grok)"
            exit 1
            ;;
    esac

    if [ -n "$CLAUDE_CLI_PATH" ]; then
        echo "🛠️ Using user-specified CLAUDE_CLI_PATH: $CLAUDE_CLI_PATH"
        return
    fi

    if command -v claude >/dev/null 2>&1; then
        echo "✅ Using system Claude CLI: $(command -v claude)"
    else
        echo "❌ Error: claude command not found. Please install Claude CLI or set CLAUDE_CLI_PATH in .env"
        exit 1
    fi
}

prepare_runtime() {
    load_optional_env
    maybe_setup_agent_cli

    if ! command -v python3 >/dev/null 2>&1; then
        echo "❌ Error: Python 3.11+ is required"
        exit 1
    fi

    if [ -n "$PREPARED_RUNTIME" ]; then
        validate_prepared_runtime --record-dir "$BOT_DATA_DIR/runtime-history" --launcher-pid "$$" || exit 6
    else
        ensure_venv
        sync_dependencies
    fi

    echo "✅ Activating virtual environment"
    . "$VENV_DIR/bin/activate"

    CLEANUP_MARKER="$BOT_DATA_DIR/.last_cleanup"
    if [ -d "$LOGS_DIR" ]; then
        if [ ! -f "$CLEANUP_MARKER" ] || [ -n "$(find "$CLEANUP_MARKER" -mtime +1 2>/dev/null)" ]; then
            echo -e "\033[90m🧹 Cleaning up logs older than 14 days...\033[0m"
            find "$LOGS_DIR" -name "*.log" -mtime +14 -delete 2>/dev/null
            touch "$CLEANUP_MARKER"
        fi
    fi

    # No global `set -e`: an ignored failure here would exec the bot from the
    # wrong working directory (#1480).
    cd "$REPO_ROOT" || {
        echo "❌ Error: cannot enter repo root: $REPO_ROOT"
        exit 1
    }
}

exec_bot_once() {
    export BOT_PROCESS_MODE="$PROCESS_MODE"
    export BOT_TOKEN_LOCK_FILE="$TOKEN_LOCK_FILE"
    export BOT_OWNS_TOKEN_LOCK="1"
    # The token lock was claimed atomically for $$ before prepare_runtime
    # (acquire_token_lock); `exec` keeps the pid AND the lock fd, so the python
    # process is the holder for its whole life.
    # Write PID file so `--status` works in foreground/systemd mode.
    # `exec` replaces the current shell with the Python process, keeping the
    # same PID ($$), so this file stays valid after exec.  do_status() already
    # handles stale PIDs via kill-0 + cleanup_pid, so no extra cleanup is needed.
    # Only the lock holder reaches this write, so it is serialized by the lock.
    echo $$ > "$PID_FILE"

    _acquire_platform_wakelock

    echo ""
    echo "🚀 Starting Telegram Bot..."
    echo "================================"

    if [ -n "$BOT_DEBUG" ]; then
        exec "$VENV_DIR/bin/python" -m telegram_bot --path "$PROJECT_ROOT" --debug
    fi
    exec "$VENV_DIR/bin/python" -m telegram_bot --path "$PROJECT_ROOT"
}

# On Termux (Android), hold a wake lock so Doze / battery optimisation does not
# suspend the process (and its network) when the screen is off. Without it the
# long-lived Claude SDK stream and Telegram polling drop during idle periods and
# sessions end early. Idempotent; a no-op on non-Termux hosts. We only acquire
# (never auto-release) so a lock shared with other Termux services (e.g. sshd via
# ~/.termux/boot) is never dropped when the bridge stops.
_acquire_platform_wakelock() {
    if command -v termux-wake-lock >/dev/null 2>&1; then
        termux-wake-lock >/dev/null 2>&1 || true
        echo "🔒 Termux wake lock held (prevents Doze from suspending the bot)"
    fi
}

run_daemon_supervisor() {
    # Crash/rapid-restart policy — single source shared with the in-process
    # guard (core/bot_lifecycle.py via core/crash_policy.py). Sourcing
    # crash-policy.env keeps this process-supervisor layer and the in-process
    # layer from silently diverging (#445). Inline values below are a documented
    # fallback that mirrors the file for when it is unreadable.
    CCC_MAX_RAPID_CRASHES=5
    CCC_PROCESS_CRASH_WINDOW_SECONDS=60
    CCC_INPROCESS_MIN_UPTIME_SECONDS=30
    CCC_RESTART_DELAY_BASE_SECONDS=3
    CCC_RESTART_DELAY_MAX_SECONDS=30
    if [ -r "$SCRIPT_DIR/crash-policy.env" ]; then
        # shellcheck disable=SC1091
        . "$SCRIPT_DIR/crash-policy.env"
    fi
    # Export so the python child inherits the exact same numbers (env has highest
    # precedence in core.crash_policy).
    export CCC_MAX_RAPID_CRASHES CCC_PROCESS_CRASH_WINDOW_SECONDS \
        CCC_INPROCESS_MIN_UPTIME_SECONDS

    MAX_RAPID_CRASHES="$CCC_MAX_RAPID_CRASHES"
    RAPID_CRASH_WINDOW="$CCC_PROCESS_CRASH_WINDOW_SECONDS"
    RESTART_DELAY_BASE="$CCC_RESTART_DELAY_BASE_SECONDS"
    rapid_crash_count=0
    child_pid=""

    daemon_cleanup() {
        if [ -n "$child_pid" ] && kill -0 "$child_pid" 2>/dev/null; then
            kill "$child_pid" 2>/dev/null || true
            wait "$child_pid" 2>/dev/null || true
        fi
        cleanup_supervisor_pid
        cleanup_token_lock
    }

    # The token lock is already held for $$ (claimed atomically in the dispatch
    # branch before prepare_runtime, so a losing supervisor exits before this
    # trap exists and never removes the winner's lock).
    trap daemon_cleanup EXIT
    trap 'exit 143' TERM INT

    echo $$ > "$SUPERVISOR_PID_FILE"

    # Debug: log environment variables for daemon supervisor
    echo "DEBUG: VENV_DIR=$VENV_DIR" >> "$LOGS_DIR/supervisor.log"
    echo "DEBUG: PROJECT_ROOT=$PROJECT_ROOT" >> "$LOGS_DIR/supervisor.log"

    _acquire_platform_wakelock

    while true; do
        echo ""
        echo "🚀 Starting Telegram Bot..."
        echo "================================"

        start_time=$(date +%s)
        proxy_env_args=()
        [ -n "$http_proxy" ]  && proxy_env_args+=("http_proxy=$http_proxy")
        [ -n "$https_proxy" ] && proxy_env_args+=("https_proxy=$https_proxy")
        [ -n "$all_proxy" ]   && proxy_env_args+=("all_proxy=$all_proxy")
        [ -n "$no_proxy" ]    && proxy_env_args+=("no_proxy=$no_proxy")
        if [ -n "$BOT_DEBUG" ]; then
            BOT_PROCESS_MODE=daemon BOT_TOKEN_LOCK_FILE="$TOKEN_LOCK_FILE" BOT_OWNS_TOKEN_LOCK=0 \
                env "${proxy_env_args[@]}" \
                "$VENV_DIR/bin/python" -m telegram_bot --path "$PROJECT_ROOT" --debug &
        else
            BOT_PROCESS_MODE=daemon BOT_TOKEN_LOCK_FILE="$TOKEN_LOCK_FILE" BOT_OWNS_TOKEN_LOCK=0 \
                env "${proxy_env_args[@]}" \
                "$VENV_DIR/bin/python" -m telegram_bot --path "$PROJECT_ROOT" &
        fi
        child_pid=$!
        wait "$child_pid"
        exit_code=$?
        child_pid=""
        end_time=$(date +%s)

        if [ "$exit_code" -eq 0 ]; then
            echo "✅ Bot exited normally"
            break
        fi

        crash_log="$LOGS_DIR/crash_$(date +%Y%m%d_%H%M%S).log"
        {
            echo "=== Bot crashed ==="
            echo "Time: $(date '+%Y-%m-%d %H:%M:%S')"
            echo "Exit code: $exit_code"
            echo "Uptime: $((end_time - start_time)) seconds"
        } > "$crash_log"
        echo "❌ Bot crashed (exit code: $exit_code), log written to: $crash_log"

        if [ $((end_time - start_time)) -lt $RAPID_CRASH_WINDOW ]; then
            rapid_crash_count=$((rapid_crash_count + 1))
            echo "⚠️  Rapid crash ($rapid_crash_count/$MAX_RAPID_CRASHES)"
            if [ "$rapid_crash_count" -ge "$MAX_RAPID_CRASHES" ]; then
                echo "🛑 Rapid crash limit reached ($MAX_RAPID_CRASHES times), stopping restart"
                exit 1
            fi
        else
            rapid_crash_count=0
        fi

        restart_delay=$((RESTART_DELAY_BASE * (rapid_crash_count + 1)))
        if [ "$restart_delay" -gt "$CCC_RESTART_DELAY_MAX_SECONDS" ]; then
            restart_delay="$CCC_RESTART_DELAY_MAX_SECONDS"
        fi
        # The current child has already exited and been reaped (child_pid=""),
        # so any surviving project-bot poller is a stray/second instance holding
        # the Telegram token. Clear it before relaunching so a getUpdates 409
        # Conflict self-heals instead of crash-looping to the rapid-crash limit.
        reap_competing_pollers ""

        echo "🔄 Auto-restarting in ${restart_delay} seconds..."
        sleep "$restart_delay"
    done
}

# Merge env files before check_env so all config is available
merge_env_files

check_env
init_token_lock

if [ "$DAEMON_MODE" -eq 1 ] && [ "$RUN_AS_DAEMON_SUPERVISOR" -eq 0 ]; then
    if is_supervisor_running || is_running; then
        echo "⚠️  Bot is already running. Use --stop first to restart."
        exit 1
    fi
    if is_token_locked; then
        echo "⚠️  Another instance is already using the same Bot Token (PID: $(cat "$TOKEN_LOCK_FILE")). Stop it first."
        exit 1
    fi

    echo "🌙 Starting in daemon mode..."
    DAEMON_LOG="$LOGS_DIR/supervisor.log"
    SUPERVISOR_ARGS=("--path" "$PROJECT_ROOT" "--_daemon_supervisor")
    [ -n "$PREPARED_RUNTIME" ] && SUPERVISOR_ARGS+=("--prepared-runtime" "$PREPARED_RUNTIME")
    [ -n "$BOT_DEBUG" ] && SUPERVISOR_ARGS+=("--debug")
    spawn_start_sh_detached "$DAEMON_LOG" "${SUPERVISOR_ARGS[@]}"
    SUPERVISOR_PID="$SPAWNED_PID"
    # A spawn that cannot exec dies immediately, so confirm the supervisor is
    # still there before announcing it. Reporting a PID for a process that
    # never ran sent a caller looking for a stale-code or Telegram fault while
    # the bridge had simply not started (#1151). Same belt-and-braces as the
    # restart path's readiness poll: a pid-file check backs up the signal probe
    # in case the spawn has already handed off.
    sleep 1
    if ! kill -0 "$SUPERVISOR_PID" 2>/dev/null && ! is_supervisor_running; then
        echo "❌ Daemon start failed: the spawned supervisor exited immediately"
        echo "📄 Log: $DAEMON_LOG"
        exit 1
    fi
    echo "✅ Bot started in background (PID: $SUPERVISOR_PID)"
    echo "📄 Log: $DAEMON_LOG"
    echo "💡 Use $0 --path \"$PROJECT_ROOT\" --status to check status"
    echo "💡 Use $0 --path \"$PROJECT_ROOT\" --stop to stop"
    exit 0
fi

if [ "$RUN_AS_DAEMON_SUPERVISOR" -eq 1 ]; then
    # Atomic claim FIRST: two `start.sh -d` launched together both pass the
    # parent's advisory pre-check above; exactly one supervisor wins here and
    # the loser exits within the parent's readiness window (#1480).
    acquire_token_lock "$$" || exit 1
    prepare_runtime
    run_daemon_supervisor
    exit $?
fi

# Double-start guard for the plain foreground path (the daemon path above has
# its own). Managed instances are caught via pid files; unmanaged ones (pid
# file lost/never written) via the project-scoped process match — starting a
# second instance anyway ends in a Telegram getUpdates conflict where the
# loser's cleanup can delete the survivor's pid file.
if [ "$INTERNAL_RUN" -eq 0 ]; then
    if is_supervisor_running || is_running || [ -n "$(find_project_bot_pids)" ]; then
        echo "⚠️  Bot is already running. Use --stop first."
        exit 1
    fi
fi

# Atomic claim for the foreground bot: `exec` below keeps $$ and the lock fd,
# so the python process itself is the holder (#1480).
acquire_token_lock "$$" || exit 1

prepare_runtime
exec_bot_once
