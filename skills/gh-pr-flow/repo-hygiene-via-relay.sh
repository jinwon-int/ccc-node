#!/usr/bin/env bash
# Fail-closed owner-repo hygiene through the relay node's existing jinon86 gh session.
#
# Enables Dependabot vulnerability alerts and creates one minimal ruleset
# (block deletion + force-push on the default branch) on the repositories named
# in a node-local allowlist file. That default-branch ruleset never requires PRs
# or reviews, so no node automation breaks.
#
# Opt-in per repository (#2292): `protect-branch=NAME` tokens after the repo
# name also ensure a `protected-branch-NAME` ruleset on refs/heads/NAME —
# deletion + force-push blocked AND a pull request with one approval from
# someone other than the last pusher (stale approvals dismissed, merge commits
# only, no bypass actors). Meant for promotion branches that nodes deploy from
# (e.g. a `stable` ref a scheduled self-update follows), so moving them needs a
# reviewed PR. The default branch, master and main are refused: requiring PRs
# there would break node automation that pushes or auto-merges.
#
# The allowlist is node-local config, not canon: repository and branch names
# are fleet data (#1446). One `OWNER/REPO [protect-branch=NAME]...` per line;
# blank lines and # comments ignored.
#
# The token never leaves the relay node; this helper sends only repository
# names. Dry-run is the default; --apply mutates. Both need --operator-approved
# because every use of the relay-held credential is a privileged action.
set -euo pipefail

# Relay calls go through ccc-relay-gate on the relay node (#3070 P1,
# docs/service-control.md "Relay gate"). The relay half of this helper lives in
# scripts/relay/; only fixed verbs reach it, so nothing here can run an arbitrary
# command as root on the relay. An empty argument travels as the token @empty@.
relay_gate_call() {
  local verb="$1" a probe_rc=0
  shift
  local -a enc=()
  for a in "$@"; do
    if [ -z "$a" ]; then
      enc+=('@empty@')
    elif [ "$a" != '@empty@' ] && [[ "$a" =~ ^[A-Za-z0-9@._:/=+,-]+$ ]] && [[ "$a" != *..* ]]; then
      enc+=("$a")
    else
      printf '%s\n' "relay argument outside the ccc-relay-gate character set; refusing before ssh" >&2
      return 64
    fi
  done
  ssh -o BatchMode=yes -o ConnectTimeout="${CCC_RELAY_SSH_TIMEOUT:-8}" \
    "$ssh_target" ccc-relay-gate version >/dev/null 2>&1 || probe_rc=$?
  if [ "$probe_rc" -ne 0 ]; then
    printf '%s\n' "ccc-relay-gate is not reachable on $ssh_target (rc=$probe_rc): install the relay half first (docs/service-control.md, #3070 P1)" >&2
    return 69
  fi
  ssh -o BatchMode=yes -o ConnectTimeout="${CCC_RELAY_SSH_TIMEOUT:-8}" \
    "$ssh_target" ccc-relay-gate "$verb" ${enc[@]+"${enc[@]}"}
}
# Name checks below are bracket regexes; under a UTF-8 locale [A-Za-z] can
# match non-ASCII letters (#2292 review), so pin the C locale.
export LC_ALL=C
# declare -A and ${var,,} below; refuse rather than misparse on bash 3.
[ "${BASH_VERSINFO[0]:-0}" -ge 4 ] || { echo "refusing: bash >= 4 is required" >&2; exit 2; }

usage() {
  cat <<'EOF'
Usage: repo-hygiene-via-relay.sh --operator-approved [--apply] \
  [--repo OWNER/REPO]... [--allowlist FILE] [--ssh-target HOST]

Default is a dry run. The allowlist defaults to $CCC_REPO_HYGIENE_ALLOWLIST or
~/.config/ccc/repo-hygiene-allowlist; each line is
`OWNER/REPO [protect-branch=NAME]...`. --repo narrows it; a name outside the
allowlist is refused. Exit 0 only when every selected repository ends
compliant (or, in a dry run, is admin-reachable with no conflicting ruleset).
EOF
}

ssh_target="${CCC_RELAY_SSH_TARGET:-relay}"
expected_actor="${CCC_RELAY_MERGE_ACTOR:-jinon86}"
allowlist_file="${CCC_REPO_HYGIENE_ALLOWLIST:-${XDG_CONFIG_HOME:-$HOME/.config}/ccc/repo-hygiene-allowlist}"
approved=0
apply=0
selected=()

while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo) selected+=("${2:-}"); shift 2 ;;
    --allowlist) allowlist_file="${2:-}"; shift 2 ;;
    --ssh-target) ssh_target="${2:-}"; shift 2 ;;
    --operator-approved) approved=1; shift ;;
    --apply) apply=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

[ "$approved" -eq 1 ] || {
  echo "refusing: --operator-approved is required for any relay credential use" >&2
  exit 2
}
[[ "$ssh_target" =~ ^[A-Za-z0-9_.@-]+$ ]] || { echo "invalid --ssh-target" >&2; exit 2; }
[[ "$expected_actor" =~ ^[A-Za-z0-9-]+$ ]] || { echo "invalid expected actor" >&2; exit 2; }

[ -f "$allowlist_file" ] || { echo "refusing: allowlist file not found: $allowlist_file" >&2; exit 2; }
allowlist=()
declare -A protect_branches=()
while IFS= read -r line || [ -n "$line" ]; do
  read -r -a raw_fields <<<"$line"
  # '#' starts a comment only at a field boundary (or inside the repo field,
  # which cannot contain it); a '#' inside a branch token is kept and then
  # refused below instead of silently truncating the name (#2292 review).
  fields=()
  for f in "${raw_fields[@]+"${raw_fields[@]}"}"; do
    [[ "$f" == '#'* ]] && break
    if [ "${#fields[@]}" -eq 0 ] && [[ "$f" == *'#'* ]]; then fields+=("${f%%#*}"); break; fi
    fields+=("$f")
  done
  [ "${#fields[@]}" -gt 0 ] && [ -n "${fields[0]}" ] || continue
  repo_entry="${fields[0]}"
  [[ "$repo_entry" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || {
    echo "refusing: invalid allowlist entry (expected OWNER/REPO): ${line//[[:space:]]/ }" >&2
    exit 2
  }
  branches="${protect_branches[$repo_entry]:-}"
  for tok in "${fields[@]:1}"; do
    case "$tok" in
      protect-branch=*) b="${tok#protect-branch=}" ;;
      *) echo "refusing: invalid allowlist token for $repo_entry (expected protect-branch=NAME): $tok" >&2; exit 2 ;;
    esac
    # A plain branch name: no refs/ prefix, no '..', no leading '-' or '/'.
    if ! [[ "$b" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*$ ]] \
      || [[ "$b" == *..* || "$b" == refs/* || "$b" == *.lock ]]; then
      echo "refusing: invalid protect-branch name for $repo_entry: $b" >&2; exit 2
    fi
    case "${b,,}" in
      master|main|head)
        echo "refusing: protect-branch=$b for $repo_entry — PR-only rules on master/main would break node automation" >&2; exit 2 ;;
    esac
    case ",$branches," in *",$b,"*) ;; *) branches="${branches:+$branches,}$b" ;; esac
  done
  case " ${allowlist[*]-} " in *" $repo_entry "*) ;; *) allowlist+=("$repo_entry") ;; esac
  protect_branches[$repo_entry]="$branches"
done < "$allowlist_file"
[ "${#allowlist[@]}" -gt 0 ] || { echo "refusing: allowlist is empty: $allowlist_file" >&2; exit 2; }

if [ "${#selected[@]}" -eq 0 ]; then
  selected=("${allowlist[@]}")
else
  for r in "${selected[@]}"; do
    found=0
    for a in "${allowlist[@]}"; do [ "$r" = "$a" ] && { found=1; break; }; done
    [ "$found" -eq 1 ] || { echo "refusing: repository not in allowlist: $r" >&2; exit 2; }
  done
fi
command -v ssh >/dev/null 2>&1 || { echo "ssh is required" >&2; exit 2; }

# Remote arguments are `OWNER/REPO:b1,b2` (nothing after ':' = no extra
# branch). ssh joins its arguments into ONE string that the relay's login shell
# re-parses, so the separators must be shell-inert: ':' and ',' are, and
# neither can occur in a validated repo or branch name. ('|' was a pipe there —
# #2292 review.) Every name was validated above against a strict ASCII set.
remote_args=()
for r in "${selected[@]}"; do remote_args+=("$r:${protect_branches[$r]:-}"); done

relay_gate_call repo-hygiene "$expected_actor" "$apply" "${remote_args[@]}"
