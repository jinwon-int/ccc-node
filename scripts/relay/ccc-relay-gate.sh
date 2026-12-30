#!/usr/bin/env bash
# ccc-relay-gate — the only command an agent account's ssh key may run as root on
# the relay node (#3070 P1). Install as /usr/local/sbin/ccc-relay-gate (root:root
# 0755) with the relay halves in /usr/local/libexec/ccc-relay/ (root:root 0755),
# then pin the key in the relay root's authorized_keys:
#
#   restrict,command="/usr/local/sbin/ccc-relay-gate" ssh-ed25519 AAAA… <comment>
#
# Two ways in, one rule:
#   * forced command  — sshd sets SSH_ORIGINAL_COMMAND; it is split on blanks with
#                       no shell, globbing or expansion, then checked here.
#   * direct call     — before the key is pinned, helpers run
#                       `ssh <relay> ccc-relay-gate <verb> <args…>`; the relay
#                       shell starts this file with the same words as "$@".
#
# Accepted:
#   ccc-relay-gate version                       -> prints "ccc-relay-gate 1"
#   ccc-relay-gate <verb> <args…>                -> exec bash <scripts-dir>/<verb>.sh <args…>
#       verb: approve-pr | approve-deployment | merge-pr | repo-hygiene |
#             approve-pr-delegated | delegated-stop (#2137; off by default) |
#             gh-app-mint (#3070 P5; off by default)
#       every arg: [A-Za-z0-9@._:/=+,-]+, no "..", "@empty@" decodes to ""
#   rsync --server --sender <opts…> . <wiki_dir>  (forced command only)
#                                                -> exec rsync (read-only send of the
#                                                   configured Wiki source, for wiki-agent)
# Everything else is refused with a message and a non-zero exit; nothing is run.
#
# Config (/etc/ccc-node/relay-gate.conf, root-owned): `wiki_dir <absolute path>`.
# Test overrides (CCC_RELAY_GATE_*) are honoured only when SSH_CONNECTION is unset,
# i.e. never for a call that arrived over ssh.
set -uo pipefail

GATE_VERSION=1
me=ccc-relay-gate
scripts_dir=/usr/local/libexec/ccc-relay
conf=/etc/ccc-node/relay-gate.conf
log_file=''
if [ -z "${SSH_CONNECTION:-}" ]; then
  scripts_dir="${CCC_RELAY_GATE_SCRIPTS_DIR:-$scripts_dir}"
  conf="${CCC_RELAY_GATE_CONF:-$conf}"
  log_file="${CCC_RELAY_GATE_LOG:-}"
fi

note() { # one line to the journal (or a test log): verb and argument count only
  if [ -n "$log_file" ]; then
    printf '%s\n' "$*" >>"$log_file"
  elif command -v logger >/dev/null 2>&1; then
    logger -t "$me" -- "$*" 2>/dev/null || true
  fi
}

refuse() { # <exit code> <reason>
  note "refused reason=$2"
  printf '%s: refused: %s\n' "$me" "$2" >&2
  exit "$1"
}

# --- 1. the words to judge -----------------------------------------------------
mode=direct
if [ -n "${SSH_ORIGINAL_COMMAND+set}" ]; then
  mode=forced
  case "$SSH_ORIGINAL_COMMAND" in
    *$'\n'*|*$'\r'*) refuse 64 "control character in command" ;;
  esac
  read -r -a words <<<"$SSH_ORIGINAL_COMMAND"
else
  words=("$@")
fi
[ "${#words[@]}" -gt 0 ] || refuse 64 "empty command"

# Helpers send `ccc-relay-gate <verb> …`; under a forced command that first word
# arrives inside SSH_ORIGINAL_COMMAND and is dropped here.
if [ "$mode" = forced ] && [ "${words[0]}" = "$me" ]; then
  words=("${words[@]:1}")
  [ "${#words[@]}" -gt 0 ] || refuse 64 "empty command"
fi

# --- 2. read-only Wiki source for wiki-agent (forced command only) -------------
conf_value() { # <key> -> value from the root-owned config, or nothing
  [ -f "$conf" ] || return 0
  awk -v k="$1" '$1 == k && NF >= 2 { print $2; exit }' "$conf" 2>/dev/null
}

if [ "${words[0]}" = rsync ]; then
  [ "$mode" = forced ] || refuse 77 "rsync is only accepted as a forced command"
  wiki_dir="$(conf_value wiki_dir)"
  [[ "$wiki_dir" == /* ]] || refuse 77 "no wiki_dir configured"
  n=${#words[@]}
  [ "$n" -ge 5 ] || refuse 77 "rsync request too short"
  [ "${words[1]}" = --server ] || refuse 77 "rsync without --server"
  [ "${words[n-2]}" = . ] || refuse 77 "rsync request shape"
  want="${wiki_dir%/}"; got="${words[n-1]%/}"
  [ "$got" = "$want" ] || refuse 77 "rsync path is not the configured Wiki source"
  sender=0
  for ((i = 1; i < n - 2; i++)); do
    w="${words[i]}"
    [[ "$w" =~ ^-{1,2}[A-Za-z0-9][A-Za-z0-9.=,_-]*$ ]] || refuse 77 "rsync option shape"
    case "$w" in
      --sender) sender=1 ;;
      --remove-source-files|--remove-sent-files|--log-file*|--write-batch*|\
      --only-write-batch*|--read-batch*|--files-from*|--include-from*|\
      --exclude-from*|--temp-dir*|--partial-dir*|--backup-dir*|--suffix*)
        refuse 77 "rsync option not allowed: ${w%%=*}" ;;
    esac
  done
  [ "$sender" -eq 1 ] || refuse 77 "rsync is read-only here (--sender required)"
  note "verb=rsync mode=forced"
  exec rsync "${words[@]:1}"
fi

# --- 3. fixed verbs ----------------------------------------------------------------
verb="${words[0]}"
args=("${words[@]:1}")

if [ "$verb" = version ]; then
  [ "${#args[@]}" -eq 0 ] || refuse 64 "version takes no arguments"
  printf '%s %s\n' "$me" "$GATE_VERSION"
  exit 0
fi

case "$verb" in
  approve-pr|approve-deployment|merge-pr|repo-hygiene|approve-pr-delegated|delegated-stop|gh-app-mint) ;;
  *) refuse 65 "unknown verb" ;;
esac

decoded=()
for a in ${args[@]+"${args[@]}"}; do
  [[ "$a" =~ ^[A-Za-z0-9@._:/=+,-]+$ ]] || refuse 64 "argument outside the allowed character set"
  [[ "$a" != *..* ]] || refuse 64 "argument contains '..'"
  if [ "$a" = '@empty@' ]; then decoded+=(''); else decoded+=("$a"); fi
done

script="$scripts_dir/$verb.sh"
if [ ! -f "$script" ] || [ -L "$script" ]; then
  refuse 66 "relay half not installed: $verb"
fi
# Only run a file this process owns and nobody else may write (root-owned on the relay).
owner="$(command -p stat -c %u -- "$script" 2>/dev/null)" || refuse 66 "cannot stat relay half"
mode_bits="$(command -p stat -c %a -- "$script" 2>/dev/null)" || refuse 66 "cannot stat relay half"
[ "$owner" = "$EUID" ] || refuse 77 "relay half is not owned by uid $EUID"
(( (8#$mode_bits & 8#022) == 0 )) || refuse 77 "relay half is group/world-writable"

note "verb=$verb args=${#decoded[@]} mode=$mode"
exec /bin/bash "$script" ${decoded[@]+"${decoded[@]}"}
