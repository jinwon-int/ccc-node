#!/usr/bin/env bash
# Root-only, time-boxed sudo approval window (#3070, #2892 B2).
# See docs/service-control.md ("Time-boxed approval window: ccc-sudo-window").
#
# Once an agent account's blanket `NOPASSWD: ALL` is replaced by wrapper lines,
# the rare write/deploy/ad-hoc root task needs a way back in that the agent
# session cannot open by itself. This tool opens that window for at most 60
# minutes, for one configured account, with a recorded reason.
#
# Install root:root 0700 as /usr/local/sbin/ccc-sudo-window and NEVER list it
# in the agent account's sudoers: a session that can open its own window has
# no boundary. The operator (or another admin host's root acting on the
# operator's direct instruction) runs it.
#
#   ccc-sudo-window open <minutes 1-60> <reason>
#   ccc-sudo-window close
#   ccc-sudo-window status
#
# Config /etc/ccc-node/sudo-window.conf (root-owned, not group/world writable):
#   account <name>     the one account the window grants to
#
# The window is a sudoers fragment in /run/ccc-sudo-window, which sudoers
# includes once (`@includedir /run/ccc-sudo-window`). That directory must be on
# tmpfs, so a reboot always closes the window even if the expiry timer failed.
set -uo pipefail

die() { printf 'ccc-sudo-window: %s\n' "$*" >&2; exit 2; }

usage='usage: ccc-sudo-window <open <minutes 1-60> <reason> | close | status>'
[ "$#" -ge 1 ] || die "$usage"
sub="$1"; shift

PROD_CONF='/etc/ccc-node/sudo-window.conf'
PROD_DIR='/run/ccc-sudo-window'
UNIT='ccc-sudo-window-close'
MAX_MINUTES=60
MAX_REASON_BYTES=360   # about 120 three-byte UTF-8 characters

script_path="$(readlink -f -- "$0" 2>/dev/null)" || die 'cannot resolve tool path'
[ -f "$script_path" ] && [ ! -L "$0" ] || die 'tool must be a regular non-symlink file'
script_uid="$(stat -c '%u' -- "$script_path" 2>/dev/null)" || die 'cannot stat tool'
script_mode="$(stat -c '%a' -- "$script_path" 2>/dev/null)" || die 'cannot stat tool mode'
(( ((10#$script_mode / 10) % 10 & 2) == 0 && (10#$script_mode % 10 & 2) == 0 )) \
  || die 'tool is group/world writable'

# Overrides are honoured only in dry-run mode so tests can exercise the state
# machine without privilege. Dry-run records external effects (systemd, visudo,
# logger) instead of running them, and refuses the production directory, so it
# can never produce a fragment that sudoers reads.
dry_run="${CCC_SUDO_WINDOW_DRY_RUN:-0}"
if [ "$dry_run" = 1 ]; then
  conf="${CCC_SUDO_WINDOW_CONF:-$PROD_CONF}"
  dir="${CCC_SUDO_WINDOW_DIR:-}"
  [ -n "$dir" ] || die 'dry-run needs CCC_SUDO_WINDOW_DIR'
  case "$dir" in /*) ;; *) die 'dry-run directory must be absolute' ;; esac
  real_dir="$(realpath -m -- "$dir" 2>/dev/null)" || die 'cannot resolve dry-run directory'
  case "$real_dir" in
    "$PROD_DIR"|"$PROD_DIR"/*|/etc/sudoers.d|/etc/sudoers.d/*|/etc/sudoers)
      die 'dry-run refuses a directory that sudoers may read' ;;
  esac
  now="${CCC_SUDO_WINDOW_TEST_NOW:-}"
  fstype_override="${CCC_SUDO_WINDOW_TEST_FSTYPE:-}"
  fail_at="${CCC_SUDO_WINDOW_TEST_FAIL:-}"
  actions="${CCC_SUDO_WINDOW_TEST_ACTIONS:-/dev/null}"
else
  conf="$PROD_CONF"; dir="$PROD_DIR"
  now=''; fstype_override=''; fail_at=''; actions=''
  [ "$(id -u)" -eq 0 ] || die 'must run as root (do not add this tool to an agent sudoers)'
  [ "$script_uid" -eq 0 ] || die 'production tool must be owned by root'
fi
[ -n "$now" ] || now="$(date +%s)"
case "$now" in ''|*[!0-9]*) die 'clock value is not a number' ;; esac
owner_uid="$script_uid"

# --- config: exactly one `account <name>` line
[ -e "$conf" ] || die "config missing: $conf"
[ ! -L "$conf" ] || die 'config must not be a symlink'
[ -f "$conf" ] || die 'config must be a regular file'
conf_uid="$(stat -c '%u' -- "$conf" 2>/dev/null)" || die 'cannot stat config'
[ "$conf_uid" = "$owner_uid" ] || die 'config owner must match the installed tool owner'
conf_mode="$(stat -c '%a' -- "$conf" 2>/dev/null)" || die 'cannot stat config mode'
(( ((10#$conf_mode / 10) % 10 & 2) == 0 && (10#$conf_mode % 10 & 2) == 0 )) \
  || die 'config is group/world writable'

account=''
while IFS= read -r line || [ -n "$line" ]; do
  line="${line%%#*}"
  line="${line#"${line%%[![:space:]]*}"}"
  line="${line%"${line##*[![:space:]]}"}"
  [ -n "$line" ] || continue
  key="${line%%[[:space:]]*}"
  val="${line#"$key"}"; val="${val#"${val%%[![:space:]]*}"}"
  [ -n "$val" ] && [ "$key" != "$line" ] || die 'config contains an invalid entry'
  case "$key" in
    account)
      [ -z "$account" ] || die 'config names more than one account'
      account="$val" ;;
    *) die "config contains an unknown key: $key" ;;
  esac
done < "$conf"
[ -n "$account" ] || die 'config names no account'
# No dot: sudoers skips include files whose name contains one, and the state
# files below rely on that.
plain_account() { local LC_ALL=C; [[ "$1" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]]; }
plain_account "$account" || die 'config account is not a plain account name'
account_uid="$(id -u -- "$account" 2>/dev/null)" || die "config account does not exist: $account"
[ "$account_uid" != 0 ] || die 'config account must not be root'

# --- window directory: root-owned, not writable by others, volatile
[ -e "$dir" ] || die "window directory missing: $dir"
[ ! -L "$dir" ] || die 'window directory must not be a symlink'
[ -d "$dir" ] || die 'window directory must be a directory'
dir_uid="$(stat -c '%u' -- "$dir" 2>/dev/null)" || die 'cannot stat window directory'
[ "$dir_uid" = "$owner_uid" ] || die 'window directory owner must match the installed tool owner'
dir_mode="$(stat -c '%a' -- "$dir" 2>/dev/null)" || die 'cannot stat window directory mode'
(( ((10#$dir_mode / 10) % 10 & 2) == 0 && (10#$dir_mode % 10 & 2) == 0 )) \
  || die 'window directory is group/world writable'
fstype="$fstype_override"
[ -n "$fstype" ] || fstype="$(stat -f -c '%T' -- "$dir" 2>/dev/null)" || die 'cannot read window directory filesystem'
case "$fstype" in
  tmpfs|ramfs) ;;
  *) die "window directory must be on tmpfs so a reboot closes the window (found: $fstype)" ;;
esac

win="$dir/$account"            # the only file sudoers reads (no dot in the name)
meta="$dir/$account.meta"      # dotted names are skipped by sudoers @includedir
tmp="$dir/$account.tmp"
lock="$dir/.lock"
rule="$account ALL=(ALL) NOPASSWD: ALL"

# ext <label> <command...> — an external effect. Dry-run records the command
# line and can be told to fail one label; production runs it.
ext() {
  local label="$1"; shift
  if [ "$dry_run" = 1 ]; then
    printf '%s\n' "$*" >> "$actions"
    [ "$fail_at" != "$label" ] || return 1
    return 0
  fi
  "$@"
}
log() { ext log /usr/bin/logger -t ccc-sudo-window -- "$*" >/dev/null 2>&1 || true; }
stop_timer() {
  ext stop /usr/bin/systemctl stop "$UNIT.timer" "$UNIT.service" >/dev/null 2>&1 || true
  ext reset /usr/bin/systemctl reset-failed "$UNIT.service" >/dev/null 2>&1 || true
}

take_lock() {
  # Serialise open/close. Dry-run tolerates a host without flock.
  if [ -x /usr/bin/flock ]; then
    exec 9>"$lock" || die 'cannot create lock file'
    /usr/bin/flock -w 10 9 || die 'another ccc-sudo-window run holds the lock'
  elif [ "$dry_run" != 1 ]; then
    die 'flock is required'
  fi
}

m_opened=''; m_expires=''; m_minutes=''; m_opener=''; m_reason=''
load_meta() {
  local k v
  m_opened=''; m_expires=''; m_minutes=''; m_opener=''; m_reason=''
  [ -f "$meta" ] && [ ! -L "$meta" ] || return 1
  while IFS='=' read -r k v || [ -n "$k" ]; do
    case "$k" in
      opened) m_opened="$v" ;;
      expires) m_expires="$v" ;;
      minutes) m_minutes="$v" ;;
      opener_uid) m_opener="$v" ;;
      reason) m_reason="$v" ;;
    esac
  done < "$meta"
  case "$m_opened" in ''|*[!0-9]*) return 1 ;; esac
  case "$m_expires" in ''|*[!0-9]*) return 1 ;; esac
  case "$m_minutes" in ''|*[!0-9]*) return 1 ;; esac
  return 0
}

# read_state sets st: closed | open | stale (expired but still present) |
# unexpected. It runs in this shell (not a subshell) so the metadata it loads
# stays available to the caller.
st=''
read_state() {
  st=unexpected
  if [ ! -e "$win" ] && [ ! -L "$win" ]; then st=closed; return; fi
  [ -f "$win" ] && [ ! -L "$win" ] || return
  [ "$(cat -- "$win" 2>/dev/null)" = "$rule" ] || return
  load_meta || return
  if [ "$now" -ge "$m_expires" ]; then st=stale; else st=open; fi
}

# No pipes in validation: under pipefail a piped `grep -q` can lose a match.
has_cntrl() { local LC_ALL=C; case "$1" in *[[:cntrl:]]*) return 0 ;; esac; return 1; }
byte_len() { local LC_ALL=C; printf '%s' "${#1}"; }

remove_window() {
  rm -f -- "$win" "$meta" "$tmp" 2>/dev/null
  [ ! -e "$win" ] && [ ! -L "$win" ] || die 'could not remove the window file — remove it by hand NOW'
}

fmt_time() { date -d "@$1" '+%Y-%m-%dT%H:%M:%S%z' 2>/dev/null || printf '%s' "$1"; }

case "$sub" in
  open)
    [ "$#" -ge 2 ] || die "$usage"
    minutes="$1"; shift
    reason="$*"
    case "$minutes" in [0-9]|[0-9][0-9]) ;; *) die "minutes must be 1-$MAX_MINUTES" ;; esac
    minutes=$((10#$minutes))
    [ "$minutes" -ge 1 ] && [ "$minutes" -le "$MAX_MINUTES" ] || die "minutes must be 1-$MAX_MINUTES"
    reason="${reason#"${reason%%[![:space:]]*}"}"
    reason="${reason%"${reason##*[![:space:]]}"}"
    [ -n "$reason" ] || die 'a reason is required'
    case "$reason" in *$'\n'*|*$'\r'*) die 'reason must be a single line' ;; esac
    ! has_cntrl "$reason" || die 'reason must not contain control characters'
    [ "$(byte_len "$reason")" -le "$MAX_REASON_BYTES" ] || die "reason is longer than $MAX_REASON_BYTES bytes"

    take_lock
    read_state
    case "$st" in
      open) die "a window is already open until $(fmt_time "$m_expires") — close it first" ;;
      unexpected) die 'the window file is not in the expected shape — run close, then open again' ;;
      stale)
        remove_window
        log "close account=$account kind=stale" ;;
    esac

    opener_uid="${SUDO_UID:-$(id -u)}"
    case "$opener_uid" in ''|*[!0-9]*) opener_uid="$(id -u)" ;; esac
    expires=$((now + minutes * 60))

    # Timer first: a window must never exist without its expiry scheduled.
    stop_timer
    ext timer /usr/bin/systemd-run --quiet --collect --unit="$UNIT" \
      --description='ccc-sudo-window expiry' --on-active="${minutes}m" \
      --timer-property=AccuracySec=1s -- "$script_path" close expired >/dev/null 2>&1 \
      || die 'could not schedule the expiry timer — window not opened'

    umask 077
    if ! printf '%s\n' "$rule" > "$tmp" || ! chmod 0440 "$tmp"; then
      rm -f -- "$tmp" 2>/dev/null; stop_timer
      die 'could not write the window file — window not opened'
    fi
    if ! ext visudo /usr/sbin/visudo -cf "$tmp" >/dev/null 2>&1; then
      rm -f -- "$tmp" 2>/dev/null; stop_timer
      die 'sudoers syntax check failed — window not opened'
    fi
    if ! printf '%s\n' "opened=$now" "expires=$expires" "minutes=$minutes" \
         "opener_uid=$opener_uid" "reason=$reason" > "$meta" \
       || ! mv -f -- "$tmp" "$win"; then
      rm -f -- "$tmp" "$meta" "$win" 2>/dev/null; stop_timer
      die 'could not place the window file — window not opened'
    fi
    log "open account=$account minutes=$minutes opener_uid=$opener_uid reason=$reason"
    printf 'state=open account=%s minutes=%s expires=%s\n' "$account" "$minutes" "$(fmt_time "$expires")"
    ;;

  close)
    [ "$#" -le 1 ] || die "$usage"
    kind=manual
    if [ "$#" -eq 1 ]; then
      [ "$1" = expired ] || die "$usage"
      kind=expired
    fi
    take_lock
    read_state; was="$st"
    remove_window
    # The expiry unit calls `close expired`; it must not stop itself.
    [ "$kind" = expired ] || stop_timer
    log "close account=$account kind=$kind was=$was"
    printf 'state=closed account=%s was=%s\n' "$account" "$was"
    ;;

  status)
    [ "$#" -eq 0 ] || die "$usage"
    read_state
    case "$st" in
      closed) printf 'state=closed account=%s\n' "$account" ;;
      open)
        printf 'state=open account=%s remaining_s=%s expires=%s minutes=%s opener_uid=%s\n' \
          "$account" "$((m_expires - now))" "$(fmt_time "$m_expires")" "$m_minutes" "${m_opener:-unknown}"
        printf 'reason=%s\n' "$m_reason" ;;
      stale)
        printf 'state=stale account=%s expired=%s — the expiry timer did not remove it; run close\n' \
          "$account" "$(fmt_time "$m_expires")"
        exit 1 ;;
      *)
        printf 'state=unexpected account=%s — window file or metadata is not in the expected shape; run close\n' "$account"
        exit 1 ;;
    esac
    ;;

  *) die "unsupported subcommand: $sub ($usage)" ;;
esac
