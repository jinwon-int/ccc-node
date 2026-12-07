#!/usr/bin/env bash
# Root-installed, allowlist-bounded READ-ONLY sudo wrapper (#2892 B2 prep).
# See docs/service-control.md ("Read-only wrapper: ccc-ro").
# Do not grant sudo to a mutable checkout copy.
#
# Replaces ad-hoc `sudo cat|ls|stat|grep|tail|crontab -l|docker ps|...` so a
# node account's blanket `NOPASSWD: ALL` can shrink to a few wrappers. Every
# subcommand is fixed; nothing here writes, execs a caller-supplied program or
# follows a caller-controlled path.
#
# Allowlist /etc/ccc-node/ro.allow (root-owned, not group/world writable):
#   path <abs-dir-or-file>   ls, stat, sha256, du, find under this tree (metadata)
#   read <abs-dir-or-file>   cat, tail, grep under this tree (content; also metadata)
#   env  <abs-file>          env-names: variable NAMES only, never values
#   repo <abs-dir>           git-head: commit/branch of a checkout
#   cmd  <fw|cron-root|docker-ps|proc-env-names>   fixed system queries
set -uo pipefail

die() { printf 'ccc-ro: %s\n' "$*" >&2; exit 2; }

usage='usage: ccc-ro <ls|stat|sha256|du|find|cat|tail|grep|env-names|proc-env-names|git-head|cron-root|docker-ps|fw> [args]'
[ "$#" -ge 1 ] || die "$usage"
sub="$1"; shift

MAX_BYTES=262144   # cat cap
MAX_LINES=500      # tail / grep / find output cap

script_path="$(readlink -f -- "$0" 2>/dev/null)" || die 'cannot resolve wrapper path'
[ -f "$script_path" ] && [ ! -L "$0" ] || die 'wrapper must be a regular non-symlink file'
script_uid="$(stat -c '%u' -- "$script_path" 2>/dev/null)" || die 'cannot stat wrapper'
script_mode="$(stat -c '%a' -- "$script_path" 2>/dev/null)" || die 'cannot stat wrapper mode'
(( ((10#$script_mode / 10) % 10 & 2) == 0 && (10#$script_mode % 10 & 2) == 0 )) \
  || die 'wrapper is group/world writable'

# The allowlist / caller overrides are honoured only in dry-run mode so tests
# can validate policy without privilege; dry-run never executes anything.
dry_run="${CCC_RO_DRY_RUN:-0}"
if [ "$dry_run" = 1 ]; then
  allowlist="${CCC_RO_ALLOWLIST:-/etc/ccc-node/ro.allow}"
  caller_uid="${CCC_RO_TEST_CALLER_UID:-${SUDO_UID:-}}"
  caller_gids="${CCC_RO_TEST_CALLER_GIDS-unset}"
else
  allowlist='/etc/ccc-node/ro.allow'
  caller_uid="${SUDO_UID:-}"
fi
case "$caller_uid" in ''|*[!0-9]*) caller_uid='' ;; esac
# Groups the caller belongs to.  'unknown' (lookup failed) makes every
# group-writable path count as caller-writable — the conservative answer.
if [ "${caller_gids:-unset}" = unset ]; then
  if [ -z "$caller_uid" ]; then caller_gids=''
  else caller_gids="$(id -G -- "$caller_uid" 2>/dev/null)" || caller_gids=unknown
  fi
fi

[ -e "$allowlist" ] || die "allowlist missing: $allowlist"
[ ! -L "$allowlist" ] || die 'allowlist must not be a symlink'
[ -f "$allowlist" ] || die 'allowlist must be a regular file'
allow_uid="$(stat -c '%u' -- "$allowlist" 2>/dev/null)" || die 'cannot stat allowlist'
[ "$allow_uid" = "$script_uid" ] || die 'allowlist owner must match installed wrapper owner'
allow_mode="$(stat -c '%a' -- "$allowlist" 2>/dev/null)" || die 'cannot stat allowlist mode'
(( ((10#$allow_mode / 10) % 10 & 2) == 0 && (10#$allow_mode % 10 & 2) == 0 )) \
  || die 'allowlist is group/world writable'

grants_path=(); grants_read=(); grants_env=(); grants_repo=(); grants_cmd=()
while IFS= read -r line || [ -n "$line" ]; do
  line="${line%%#*}"
  line="${line#"${line%%[![:space:]]*}"}"
  line="${line%"${line##*[![:space:]]}"}"
  [ -n "$line" ] || continue
  kind="${line%%[[:space:]]*}"
  val="${line#"$kind"}"; val="${val#"${val%%[![:space:]]*}"}"
  [ -n "$val" ] && [ "$kind" != "$line" ] || die 'allowlist contains an invalid entry'
  case "$kind" in
    path|read|env|repo)
      printf '%s' "$val" | grep -Eq '^/[A-Za-z0-9_.@:+/-]*$' || die "allowlist path is not a plain absolute path: $val"
      case "/$val/" in *'/../'*|*'/./'*) die "allowlist path must be normalised: $val" ;; esac
      [ "$val" != / ] || die 'allowlist must not grant /'
      val="${val%/}"
      case "$kind" in
        path) grants_path+=("$val") ;;
        read) grants_read+=("$val") ;;
        env) grants_env+=("$val") ;;
        repo) grants_repo+=("$val") ;;
      esac ;;
    cmd)
      case "$val" in fw|cron-root|docker-ps|proc-env-names) grants_cmd+=("$val") ;;
        *) die "allowlist names an unknown cmd: $val" ;; esac ;;
    *) die "allowlist contains an unknown kind: $kind" ;;
  esac
done < "$allowlist"

# under <resolved> <grant...> — true when resolved is a grant or inside one.
under() {
  local p="$1" g; shift
  for g in "$@"; do
    [ "$p" = "$g" ] && return 0
    case "$p" in "$g"/*) return 0 ;; esac
  done
  return 1
}

# A path the caller could rename or re-point between our check and the read
# would let them swap in /etc/shadow.  Refuse any resolved path whose file or
# ancestor is owned by the caller, world writable, or group writable by a group
# the caller is in (or whose membership is unknown) — sticky ancestors excepted.
in_caller_group() {
  [ "$caller_gids" = unknown ] && return 0
  case " $caller_gids " in *" $1 "*) return 0 ;; esac
  return 1
}
caller_controlled() {
  local p="$1" uid gid mode writable
  while :; do
    uid="$(stat -c '%u' -- "$p" 2>/dev/null)" || return 0
    gid="$(stat -c '%g' -- "$p" 2>/dev/null)" || return 0
    mode="$(stat -c '%a' -- "$p" 2>/dev/null)" || return 0
    [ -n "$caller_uid" ] && [ "$uid" = "$caller_uid" ] && return 0
    writable=0
    (( (10#$mode % 10 & 2) != 0 )) && writable=1
    (( (10#$mode % 1000 / 10 % 10 & 2) != 0 )) && in_caller_group "$gid" && writable=1
    if [ "$writable" = 1 ]; then
      # sticky (1xxx) directories such as /tmp are fine for ancestors only
      [ -d "$p" ] && [ "$p" != "$1" ] && (( 10#$mode / 1000 % 10 & 1 )) || return 0
    fi
    [ "$p" = / ] && return 1
    p="$(dirname -- "$p")"
  done
}

# Content reads refuse secret-shaped files even when a tree is granted.
secret_shaped() {
  local b; b="$(basename -- "$1")"
  case "$1" in /etc/sudoers|/etc/sudoers.d/*|/etc/shadow|/etc/gshadow|/proc/*) return 0 ;; esac
  case "$b" in
    *.env|*.env.*|*.pem|*.key|*.p12|*.pfx|id_*|*.credentials*|*secret*|*token*|*passw*|*.kdbx|authorized_keys|known_hosts) return 0 ;;
  esac
  return 1
}

# content_ok <resolved> — dies on secret-shaped files and on anything under an
# `env` grant (env files are listed so their NAMES can be read, never values).
content_ok() {
  secret_shaped "$1" && die "refusing secret-shaped file: $1"
  under "$1" "${grants_env[@]+"${grants_env[@]}"}" && die "refusing env file content (use env-names): $1"
  return 0
}

# resolve <arg> <kind-label> <grant...> → prints resolved path or dies.
resolve() {
  local arg="$1" label="$2" r; shift 2
  case "$arg" in /*) ;; *) die "path must be absolute: $arg" ;; esac
  r="$(realpath -e -- "$arg" 2>/dev/null)" || die "path does not exist: $arg"
  under "$r" "$@" || die "path is not allowlisted for $label: $r"
  caller_controlled "$r" && die "path is writable or owned by the caller: $r"
  printf '%s' "$r"
}

need_args() { [ "$2" -eq "$1" ] || die "$usage"; }

meta_grants=("${grants_path[@]+"${grants_path[@]}"}" "${grants_read[@]+"${grants_read[@]}"}")
has_cmd() { local c; for c in "${grants_cmd[@]+"${grants_cmd[@]}"}"; do [ "$c" = "$1" ] && return 0; done; return 1; }

cmd=(); post=''   # post: optional output cap applied after the command
case "$sub" in
  ls)     need_args 1 $#; p="$(resolve "$1" metadata "${meta_grants[@]+"${meta_grants[@]}"}")" || exit 2
          cmd=(/usr/bin/ls -la --time-style=long-iso -- "$p") ;;
  stat)   need_args 1 $#; p="$(resolve "$1" metadata "${meta_grants[@]+"${meta_grants[@]}"}")" || exit 2
          cmd=(/usr/bin/stat -c '%A %a %U:%G %s %y %n' -- "$p") ;;
  sha256) need_args 1 $#; p="$(resolve "$1" metadata "${meta_grants[@]+"${meta_grants[@]}"}")" || exit 2
          [ -f "$p" ] || die "not a regular file: $p"
          cmd=(/usr/bin/sha256sum -- "$p") ;;
  du)     need_args 1 $#; p="$(resolve "$1" metadata "${meta_grants[@]+"${meta_grants[@]}"}")" || exit 2
          cmd=(/usr/bin/du -sh -- "$p") ;;
  find)   [ "$#" -eq 1 ] || [ "$#" -eq 2 ] || die "$usage"
          depth="${2:-1}"; case "$depth" in [1-3]) ;; *) die 'find depth must be 1-3' ;; esac
          p="$(resolve "$1" metadata "${meta_grants[@]+"${meta_grants[@]}"}")" || exit 2
          [ -d "$p" ] || die "not a directory: $p"
          cmd=(/usr/bin/find "$p" -maxdepth "$depth" -printf '%M %u:%g %s %TY-%Tm-%Td %p\n'); post=lines ;;
  cat)    need_args 1 $#; p="$(resolve "$1" content "${grants_read[@]+"${grants_read[@]}"}")" || exit 2
          [ -f "$p" ] || die "not a regular file: $p"
          content_ok "$p"
          cmd=(/usr/bin/head -c "$MAX_BYTES" -- "$p") ;;
  tail)   [ "$#" -eq 1 ] || [ "$#" -eq 2 ] || die "$usage"
          n="${2:-50}"; printf '%s' "$n" | grep -Eq '^[0-9]{1,3}$' && [ "$n" -ge 1 ] && [ "$n" -le "$MAX_LINES" ] \
            || die "tail lines must be 1-$MAX_LINES"
          p="$(resolve "$1" content "${grants_read[@]+"${grants_read[@]}"}")" || exit 2
          [ -f "$p" ] || die "not a regular file: $p"
          content_ok "$p"
          cmd=(/usr/bin/tail -n "$n" -- "$p") ;;
  grep)   need_args 2 $#; pat="$1"
          [ "${#pat}" -ge 1 ] && [ "${#pat}" -le 200 ] || die 'pattern must be 1-200 chars'
          p="$(resolve "$2" content "${grants_read[@]+"${grants_read[@]}"}")" || exit 2
          [ -f "$p" ] || die "not a regular file: $p"
          content_ok "$p"
          cmd=(/usr/bin/grep -n -E -e "$pat" -- "$p"); post=lines ;;
  env-names)
          need_args 1 $#; p="$(resolve "$1" env "${grants_env[@]+"${grants_env[@]}"}")" || exit 2
          [ -f "$p" ] || die "not a regular file: $p"
          cmd=(/usr/bin/sed -nE 's/^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)=.*/\2/p' -- "$p") ;;
  proc-env-names)
          need_args 1 $#; has_cmd proc-env-names || die 'proc-env-names is not allowlisted'
          printf '%s' "$1" | grep -Eq '^[1-9][0-9]{0,8}$' || die 'pid must be a number'
          [ -r "/proc/$1/environ" ] || [ "$dry_run" = 1 ] || die "no such pid: $1"
          cmd=(/usr/bin/sed -zE 's/=.*//' -- "/proc/$1/environ"); post=nul ;;
  git-head)
          need_args 1 $#; p="$(resolve "$1" repo "${grants_repo[@]+"${grants_repo[@]}"}")" || exit 2
          [ -d "$p" ] || die "not a directory: $p"
          # rev-parse/log run no hooks, filters or fsmonitor; pin that anyway.
          cmd=(/usr/bin/git -c "safe.directory=$p" -c core.fsmonitor=false -c core.hooksPath=/dev/null
               -C "$p" log -1 --no-color --format='%H %cI %D') ;;
  cron-root)
          need_args 0 $#; has_cmd cron-root || die 'cron-root is not allowlisted'
          cmd=(/usr/bin/crontab -l -u root) ;;
  docker-ps)
          need_args 0 $#; has_cmd docker-ps || die 'docker-ps is not allowlisted'
          cmd=(/usr/bin/docker ps -a --no-trunc --format '{{.Names}}\t{{.Image}}\t{{.Status}}') ;;
  fw)     need_args 0 $#; has_cmd fw || die 'fw is not allowlisted' ;;
  *)      die "unsupported subcommand: $sub ($usage)" ;;
esac

if [ "$dry_run" = 1 ]; then
  if [ "$sub" = fw ]; then
    printf 'DRY-RUN: %s\n' '/usr/sbin/ufw status verbose' '/usr/sbin/iptables -S' '/usr/sbin/nft list ruleset'
  else
    printf 'DRY-RUN: %s\n' "${cmd[*]}"
  fi
  exit 0
fi

[ "$(id -u)" -eq 0 ] || die 'production run must be root via the installed wrapper'
[ "$script_uid" -eq 0 ] || die 'production wrapper must be owned by root'
/usr/bin/logger -t ccc-sudo -- "ccc-ro $sub caller_uid=${caller_uid:-none}" 2>/dev/null || true

if [ "$sub" = fw ]; then
  rc=0
  for c in '/usr/sbin/ufw status verbose' '/usr/sbin/iptables -S' '/usr/sbin/nft list ruleset'; do
    printf '== %s\n' "$c"
    # shellcheck disable=SC2086  # fixed literal commands, word-split on purpose
    $c || rc=1
  done
  exit "$rc"
fi

case "$post" in
  lines) "${cmd[@]}" | /usr/bin/head -n "$MAX_LINES"; exit "${PIPESTATUS[0]}" ;;
  nul)   "${cmd[@]}" | /usr/bin/tr '\0' '\n'; exit "${PIPESTATUS[0]}" ;;
  *)     exec "${cmd[@]}" ;;
esac
