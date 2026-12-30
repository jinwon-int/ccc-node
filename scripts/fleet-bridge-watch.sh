#!/usr/bin/env bash
# fleet-bridge-watch — periodic fleet bridge health + boot-path check.
#
# Intended as an agent-cron command payload: exits nonzero when any node fails,
# which drives telegram-owner-on-failure notification.
#
# Three checks per node:
#   1. availability — the bridge answers "Bot status: available". "degraded"
#                     (alive, but start.sh has lost the bookkeeping that makes
#                     it restartable, or the bridge's own health snapshot is
#                     degraded) is reported as DEGRADED with its reason, not
#                     DOWN — after one delayed recheck, since a health blip
#                     heals by itself (see CCC_FLEET_DEGRADED_RECHECK_DELAY).
#                     A node migrated to Danso (danso #118) answers through
#                     `danso service status --json` instead; its exit code
#                     carries the same three states plus an explicit
#                     "could not determine". Such a node reports KIND=danso,
#                     a RUNTIME that is a binary path rather than a checkout
#                     root, and the GENERATION (sha256) of that binary.
#                     A node with no bridge at all that declares Telegram
#                     retired reports RETIRED <node> marker=<source>: absent on
#                     purpose, not a failure. The canonical declaration is the
#                     frontend list `~/.claude/frontends` in the probing
#                     account's home without `telegram` (marker=frontends,
#                     #2348); when no list exists, the legacy rollback-backup
#                     directory `~/.claude/state/telegram-retire-<YYYYMMDD>/`
#                     the 2026-10-16 fleet retirement left behind (Wiki
#                     DOC-4014, #2343) still counts (marker=<dir name>). A
#                     running bridge is judged on its answer regardless of
#                     either marker. A retired channel is not a retired
#                     harness: the doctor sweep still inspects such a node
#                     as its probing account (see CCC_FLEET_DOCTOR, #2703).
#   2. canonical    — the checkout it serves from is one the fleet installs at,
#                     not a PR/issue work tree
#   3. boot path    — the systemd unit that would restart the bridge points at
#                     the checkout the bridge is ACTUALLY serving from
#
# Check 2 exists because check 3 is a comparison, and a comparison is silent
# when both sides are wrong together. On 2026-08-01 seoseo served its bridge
# from /work/agent-codebench/ccc-node-pr833 — a PR head that never reached main,
# five commits behind it — with the unit pointing at that same worktree, and the
# boot-path check called it healthy. It surfaced only through incidental doctor
# drift. Judge the runtime root on its own before comparing it to anything.
#
# Every path is derived from the running process. Nodes hold several ccc-node
# checkouts (/opt, /root, /home/<user>) and which one is live differs per node
# and changes over time, so a hardcoded table goes stale silently — the check
# then passes against a path nobody serves from, or fails against a healthy
# node. This is the same class of defect the boot-path check itself exists to
# catch (yukson 2026-07-27).
#
# Env overrides (used by the tests):
#   CCC_FLEET_NODES  space-separated node list (default: canonical 12)
#   CCC_FLEET_SSH    ssh binary (default: ssh)
#   CCC_FLEET_SELF   node name to probe locally instead of over ssh
#   CCC_FLEET_DOCTOR set to 1 to also run ccc-doctor on every node and fail on
#                    drift. Off by default so the bridge check stays fast; the
#                    sweep is scheduled separately with its own timeout, since
#                    only 3 of 12 nodes have agent-cron and the rest would
#                    otherwise never be checked for harness drift.
#                    The sweep also reads `ccc-memory-check.sh --json` per node
#                    (#2659) and reports `DRIFT <node> memory=<state> sweeps=N/M`
#                    once nunchi/MemPalace stays degraded or error for
#                    CCC_FLEET_MEMORY_CONFIRM consecutive sweeps (default 2,
#                    1–30; 1 pages at once). Streaks are kept in
#                    CCC_FLEET_MEMORY_STATE (default
#                    ~/.claude/state/fleet-watch/memory-degraded.tsv; give each
#                    scheduled task its own). off/optional (Termux) never page;
#                    an unknown memory check never fails a node.
#                    It also reduces the doctor's `bridge settings chain` and
#                    `hook liveness` rows to HOOKS=ok|absent|warn:<chain,liveness>
#                    (#3061): a dropped settings chain is `DRIFT <node>
#                    hooks=<token>` at once; liveness alone is an OK-line note.
#                    The `tools-cheatsheet` row becomes CHEAT= the same way
#                    (#3228): fleet notes that no session receives (budget,
#                    missing) are `DRIFT <node> cheat=<token>`; low headroom and
#                    leftover routing lines are an OK-line note.
#                    Nodes whose Telegram bridge is retired are swept too
#                    (#2703): with no bridge account, the doctor and memory
#                    check run as the probing account against its own
#                    ~/.claude, from the harness its ~/.claude/self-update.repo
#                    names, else ~/ccc-node or /opt/ccc-node (metadata-checked
#                    either way). A failure is `DRIFT <node> … retired=<marker>`;
#                    a healthy one stays `RETIRED <node> marker=<m>` (plus a
#                    memory-pending/unknown note), and a node with no usable
#                    harness is `RETIRED … doctor:<reason>`, not a failure.
#                    The per-node doctor budget (110 s) applies alike.
#   CCC_FLEET_HARNESS_ACCOUNTS `node=account` pairs (space/comma separated,
#                    #2773): inspect that retired node's harness as the named
#                    account (its home, reference and ~/.claude) instead of the
#                    probing login; failing to is `UNVERIFIED <node>
#                    inspection=harness-account:<reason>`. A malformed value
#                    fails the run before any probe. See docs/fleet-watch.md.
#   CCC_FLEET_RETRIES extra attempts per node on transport failure (default 2,
#                    capped at 5; only UNREACHABLE is retried — a node that
#                    answers, even DOWN, is judged on its single answer)
#   CCC_FLEET_RETRY_DELAY seconds between attempts (default 10, capped at 120)
#   CCC_FLEET_CANONICAL_DANSO_EXES space-separated glob list of binary paths a
#                    Danso node may serve from. Empty by default, which means no
#                    canonicality verdict is made for Danso nodes — see the
#                    comment beside is_canonical_danso_exe.
#   CCC_FLEET_PREPARED_ROOTS space-separated glob list of preparation roots under
#                    which an activated prepared runtime (#1527) may serve;
#                    see is_prepared_runtime
#   CCC_FLEET_MATRIX set to 0 to skip the separate Matrix process and health
#                    check. Enabled by default during the channel transition.
#   CCC_FLEET_HANDE  set to 0 to skip the 「한데」 frontend watch (fleet-hande-watch.sh,
#                    #2569): bridge process/health, native bot, notice_frames.
#                    CCC_FLEET_HANDE_TIMEOUT per-attempt probe limit in seconds
#                    (default 20, 1–30, #2673).
#   CCC_FLEET_SSH_REUSE set to 0 to open a new ssh connection for every probe.
#                    By default a run opens one connection per node and the
#                    three channel probes share it (#2766, lib/fleet-ssh-reuse.sh):
#                    sockets in a private directory under ${TMPDIR:-/tmp} that
#                    is removed on exit; a retry always connects on its own.
#   CCC_FLEET_DEGRADED_RECHECK_DELAY seconds before a degraded node is asked
#                    again (default 75, capped at 300); CCC_FLEET_DEGRADED_RECHECK=0
#                    pages on the first answer instead
#   CCC_FLEET_DEADLINE seconds after start beyond which no further node is
#                    probed; the rest report `UNVERIFIED <node> inspection=deadline`
#                    (default 0 = none; 600 with --light; capped at 3000)
#
# Options (#2086):
#   --light          cadence mode for frequent (e.g. 15-minute) runs: health and
#                    ssh probes only. Forces CCC_FLEET_DOCTOR=0 and defaults to
#                    CCC_FLEET_RETRIES=1, CCC_FLEET_RETRY_DELAY=5 and
#                    CCC_FLEET_DEADLINE=600 so one run stays well inside the
#                    interval. Env equivalent: CCC_FLEET_LIGHT=1.
#   --state-file PATH  change-based alerting: verdicts are folded into an
#                    owner-only state file by scripts/fleet_watch_state.py, the
#                    report leads with NEW/STILL/RECOVERED rows that name the
#                    node, OK rows are dropped, and the exit is nonzero only
#                    when one of those events happened. Defaults the degraded
#                    recheck off: N consecutive runs confirm instead. Env
#                    equivalent: CCC_FLEET_WATCH_STATE. Without it, output and
#                    exit codes are unchanged. See docs/fleet-watch.md.
set -u

STATE_FILE="${CCC_FLEET_WATCH_STATE:-}"
LIGHT="${CCC_FLEET_LIGHT:-0}"
PRINT_PROBE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --print-probe) PRINT_PROBE=1 ;;
    --light) LIGHT=1 ;;
    --state-file=*) STATE_FILE=${1#*=} ;;
    --state-file)
      [ $# -ge 2 ] || { echo 'fleet-bridge-watch: --state-file requires a path' >&2; exit 2; }
      STATE_FILE=$2; shift ;;
    # A mistyped option must not silently fall back to the noisy default.
    *) echo "fleet-bridge-watch: unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

# Change mode wraps an ordinary run: the child is this same script with the
# state option cleared, so every verdict rule below is shared and the plain
# mode stays byte-for-byte what it was. If the state helper cannot run (no
# python3, unwritable or locked state), report the raw verdicts abnormal-first
# under an explicit watcher row rather than going quiet.
if [ -n "$STATE_FILE" ] && [ "$PRINT_PROBE" = 0 ]; then
  export CCC_FLEET_LIGHT="$LIGHT"
  export CCC_FLEET_DEGRADED_RECHECK="${CCC_FLEET_DEGRADED_RECHECK:-0}"
  raw=$(CCC_FLEET_WATCH_STATE='' bash "${BASH_SOURCE[0]}"); raw_rc=$?
  printf '%s\n' "$raw" | python3 "$(dirname "${BASH_SOURCE[0]}")/fleet_watch_state.py" \
    --state-file "$STATE_FILE" --raw-exit "$raw_rc"
  state_rc=$?
  case "$state_rc" in 0|1) exit "$state_rc" ;; esac
  echo "fleet-bridge-watch: state tracking failed (exit $state_rc); reporting raw verdicts" >&2
  echo "UNVERIFIED watcher state-file=unusable"
  if [ -n "$raw" ]; then
    printf '%s\n' "$raw" | grep -vE '^(OK|RETIRED) '
    printf '%s\n' "$raw" | grep -E '^(OK|RETIRED) '
  fi
  exit 1
fi

if [ "$LIGHT" = 1 ]; then
  if [ "${CCC_FLEET_DOCTOR:-0}" != 0 ]; then
    echo 'fleet-bridge-watch: --light skips the doctor sweep; CCC_FLEET_DOCTOR ignored' >&2
  fi
  CCC_FLEET_DOCTOR=0
  CCC_FLEET_RETRIES="${CCC_FLEET_RETRIES:-1}"
  CCC_FLEET_RETRY_DELAY="${CCC_FLEET_RETRY_DELAY:-5}"
  CCC_FLEET_DEADLINE="${CCC_FLEET_DEADLINE:-600}"
fi
DEADLINE="${CCC_FLEET_DEADLINE:-0}"
case "$DEADLINE" in ''|*[!0-9]*) DEADLINE=0 ;; esac
[ "$DEADLINE" -le 3000 ] || DEADLINE=3000
past_deadline() { [ "$DEADLINE" -gt 0 ] && [ "$SECONDS" -ge "$DEADLINE" ]; }

NODES="${CCC_FLEET_NODES:-seoseo dungae sogyo nosuk bangtong yukson soonwook gwakga jingun gongmyoung gongyung daegyo}"
SSH_BIN="${CCC_FLEET_SSH:-ssh}"
SELF="${CCC_FLEET_SELF:-$(hostname -s 2>/dev/null || echo _none_)}"

# Declared harness accounts (#2773): `node=account` pairs, space or comma
# separated. A retired node is inspected as its probing login unless one is
# declared here, which a service-account node needs: root logs in, but the
# harness, its self-update.repo and its ~/.claude belong to the service
# account. Operator config, not a default table (see the stale-table defect in
# the header). Each value ends up in a root shell on the node, so anything but
# a plain node and account name fails the run before a single probe.
declare -A harness_account=()
_spec=${CCC_FLEET_HARNESS_ACCOUNTS:-}
read -r -a _pairs <<< "${_spec//,/ }" || true
for _pair in ${_pairs[@]+"${_pairs[@]}"}; do
  _n=${_pair%%=*} _a=${_pair#*=}
  if [ "$_n" = "$_pair" ] || ! [[ $_n =~ ^[a-z0-9][a-z0-9_-]{0,63}$ ]] \
     || ! [[ $_a =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || [ -n "${harness_account[$_n]+x}" ]; then
    echo 'fleet-bridge-watch: CCC_FLEET_HARNESS_ACCOUNTS wants node=account pairs, each node once' >&2
    echo 'UNVERIFIED watcher inspection=invalid-harness-accounts'
    exit 1
  fi
  harness_account[$_n]=$_a
done
unset _spec _pairs _pair _n _a

# Checkout roots a node may legitimately serve from. Several are in use at once
# across the fleet (/opt on most, /root on yukson and gwakga, the Termux home on
# the phones), so this is a glob list rather than one path.
CANON_ROOTS="${CCC_FLEET_CANONICAL_ROOTS:-/opt/ccc-node /root/ccc-node /home/*/ccc-node /data/data/com.termux/files/home/ccc-node}"

# The basename has to match exactly. Work trees are created as siblings of the
# real checkout with a suffix — /root/ccc-node-840-terminal-stall, or
# /work/agent-codebench/ccc-node-pr833 — so a prefix or substring test would
# wave through the exact shape this check exists to catch.
# `set -f` is not incidental. Splitting the list without it makes the shell
# expand /home/*/ccc-node against THIS host's filesystem: on a watcher that has
# /home/ccc/ccc-node the pattern collapses to that one literal, and every other
# node's /home/<user>/ccc-node is then reported non-canonical. The paths being
# judged are remote, so no local filesystem may influence the verdict — these
# are patterns to match with, never paths to resolve.
is_canonical_root() {
  _root=$1 _hit=1
  set -f
  for _pat in $CANON_ROOTS; do
    # shellcheck disable=SC2254  # $_pat is a glob on purpose (/home/*/ccc-node)
    case "$_root" in $_pat) _hit=0; break ;; esac
  done
  set +f
  return $_hit
}

# Activated Termux prepared runtime (#1527, #1761). The self-update stages a
# checkout of the target sha under `<prep>/source` and its venv under
# `<prep>/job`, then hands the bridge to `start.sh --prepared-runtime <prep>/job`.
# A preparation whose first job failed its receipt is re-run into a sibling
# `<prep>/job2`, `<prep>/job3`, … and the bridge is handed that one instead
# (a Termux node, 2026-10-08: `job` failed on native wheels, `job2` served —
# and was paged NONCANONICAL because this check accepted the name `job` alone).
# Accepted only when all three hold: the probe reported a completed job (its
# receipt says ready), the job sits under a preparation root, and the serving
# root is that job's own `source` sibling. Patterns, never resolved paths: the
# judged paths are remote (see is_canonical_root).
PREPARED_ROOTS="${CCC_FLEET_PREPARED_ROOTS:-/data/data/com.termux/files/home/.ccc-node/preparations /home/*/.ccc-node/preparations /root/.ccc-node/preparations}"

# Binary paths a Danso node may legitimately serve from. Empty by default: the
# fleet has no agreed install path yet, and a guessed list is the stale-table
# defect described in the header. While it is empty no canonicality verdict is
# made for Danso nodes — their generation is still reported, so an operator can
# see what each node is running.
CANON_DANSO_EXES="${CCC_FLEET_CANONICAL_DANSO_EXES:-}"

is_canonical_danso_exe() {
  _exe=$1 _hit=1
  set -f
  for _pat in $CANON_DANSO_EXES; do
    # shellcheck disable=SC2254  # $_pat is a glob on purpose
    case "$_exe" in $_pat) _hit=0; break ;; esac
  done
  set +f
  return $_hit
}
is_prepared_runtime() {
  _root=$1 _job=$2 _hit=1
  [ -n "$_job" ] && [ "$_job" != "-" ] || return 1
  # `job` or a retry `job<N>` (N >= 2). The name is only a layout check; the
  # receipt (probe side) and the `source` sibling test below carry the verdict.
  case "${_job##*/}" in job|job[2-9]|job[1-9][0-9]) ;; *) return 1 ;; esac
  _prep=${_job%/*}
  [ "$_root" = "$_prep/source" ] || return 1
  set -f
  for _pat in $PREPARED_ROOTS; do
    # shellcheck disable=SC2254  # $_pat is a glob on purpose
    case "$_prep" in $_pat/*) _hit=0; break ;; esac
  done
  set +f
  return $_hit
}

# POSIX sh, runs on every node including Termux. Emits KEY=VALUE lines only.
read -r -d '' PROBE <<'PROBE_EOF' || true
# Metadata code travels with the watcher: peers need not upgrade or install it.
# No temporary remote files, receipt writes, or launches are performed.
# Reads $root $prepared $bpath $runuid at call time.
metadata() {
  python3 - "$1" "$root" "$prepared" "$bpath" "$runuid" <<'METADATA_PY'
__CCC_FLEET_METADATA_SOURCE__
METADATA_PY
}

# doctor_sweep: run ccc-doctor and the memory check from $doctor_root against
# $cdir as the account $runuid/$runuser, and emit DOCTOR_ROOT=, DOCTOR= and
# MEMORY=. Shared by a serving bridge (its owner and project) and a retired one
# (the probing account itself, #2703).
#
# Known false positive, deliberately NOT worked around here: on piri nodes the
# doctor reports `distill extractor ... executable=missing` for a CLI that is
# installed and healthy, because CCC_PIRI_CLI_PATH exists only as a systemd
# `Environment=` line on the bridge unit and a `su -` login shell never sees it.
# Carrying the bridge's CLI-path variables across looks like the obvious fix and
# is not: CCC_CODEX_CLI_PATH points at the memory-materializing ccc-codex
# wrapper, and the doctor's Codex `--version` probe times out through it, so the
# carry trades four false DRIFTs on piri nodes for a false DRIFT on every codex
# node (measured on dungae and daegyo, 2026-08-11). The fix belongs in the
# doctor, which alone knows which of its checks are existence tests and which
# are live probes.
doctor_sweep() {
  echo "DOCTOR_ROOT=$doctor_root"
  if [ "$(id -u)" = "$runuid" ]; then
    dout=$(CCC_DOCTOR_CLAUDE_DIR="$cdir" timeout 60 bash "$doctor_root/scripts/ccc-doctor.sh" 2>/dev/null)
  elif [ "$(id -u)" != 0 ]; then
    dout=$(sudo -n -H -u "$runuser" -- env CCC_DOCTOR_CLAUDE_DIR="$cdir" timeout 60 bash "$doctor_root/scripts/ccc-doctor.sh" 2>/dev/null)
  else
    dout=$(su - "$runuser" -c "CCC_DOCTOR_CLAUDE_DIR='$cdir' timeout 60 bash '$doctor_root/scripts/ccc-doctor.sh'" 2>/dev/null)
  fi
  echo "DOCTOR=$?"
  # Silent hook failures (#3061 D). The doctor reports a bridge that drops the
  # settings chain (`bridge settings chain`) and attended prompts no input hook
  # saw (`hook liveness`) as 경고, which leaves its exit code alone -- a bridge
  # ran five months without its settings hooks behind passing sweeps. Reduce the
  # two rows to one body-free token: ok, absent (no such rows: older doctor or no
  # hande bridge) or warn:<chain|liveness>[,...].
  hooks=absent
  if printf '%s\n' "$dout" | grep -qE '`(bridge settings chain|hook liveness)`'; then
    hooks=ok
    hw=""
    printf '%s\n' "$dout" | grep -qE '^\| *경고 *\| *`bridge settings chain`' && hw="chain"
    printf '%s\n' "$dout" | grep -qE '^\| *경고 *\| *`hook liveness`' && hw="${hw:+$hw,}liveness"
    [ -z "$hw" ] || hooks="warn:$hw"
  fi
  echo "HOOKS=$hooks"
  # Fleet notes (#3228). load-tools.sh drops the whole notes block when it does
  # not fit behind the node's cheatsheet, and the doctor's `tools-cheatsheet` row
  # is a 경고 too. One body-free token: ok, absent (no such row: older doctor) or
  # warn:<budget|missing|headroom|routing>[,...] -- `other` for a wording this
  # script does not know, so a warning is never read as ok.
  cheat=absent
  cheat_row=$(printf '%s\n' "$dout" | grep -E '^\| *[^|]+ *\| *`tools-cheatsheet`' | head -1)
  if [ -n "$cheat_row" ]; then
    cheat=ok
    case "$cheat_row" in
      '| 경고 '*)
        cw=""
        case "$cheat_row" in *'over budget by'*) cw="$cw,budget" ;; esac
        case "$cheat_row" in *'fleet notes missing'*) cw="$cw,missing" ;; esac
        case "$cheat_row" in *'low headroom'*) cw="$cw,headroom" ;; esac
        case "$cheat_row" in *'web routing lines'*) cw="$cw,routing" ;; esac
        cw=${cw#,}
        cheat="warn:${cw:-other}" ;;
    esac
  fi
  echo "CHEAT=$cheat"
  # Memory health (#2659). The doctor reports a degraded nunchi/MemPalace as
  # a 경고, which by contract leaves its exit code alone, so a node's index
  # sat diverged for nine days behind a passing sweep. Read the memory check
  # itself, with the state/cache dirs the doctor's own memory row uses, and
  # reduce it to one body-free token; the watcher decides how long it may
  # persist. A missing, failing or unparseable check is `unknown`, never a
  # verdict.
  mem=unknown
  mem_script="$doctor_root/scripts/ccc-memory-check.sh"
  if [ -f "$mem_script" ]; then
    if [ "$(id -u)" = "$runuid" ]; then
      mem_json=$(CCC_STATE_DIR="$cdir/state" CCC_MEMORY_CACHE_DIR="$cdir/hooks/cache" timeout 20 bash "$mem_script" --json 2>/dev/null)
    elif [ "$(id -u)" != 0 ]; then
      mem_json=$(sudo -n -H -u "$runuser" -- env CCC_STATE_DIR="$cdir/state" CCC_MEMORY_CACHE_DIR="$cdir/hooks/cache" timeout 20 bash "$mem_script" --json 2>/dev/null)
    else
      mem_json=$(su - "$runuser" -c "CCC_STATE_DIR='$cdir/state' CCC_MEMORY_CACHE_DIR='$cdir/hooks/cache' timeout 20 bash '$mem_script' --json" 2>/dev/null)
    fi
    # degraded/error components name themselves and their reasons; otherwise
    # off (both off), optional (MemPalace optional, e.g. Termux) or ok. Any
    # other status (probe unavailable, ...) is unknown.
    mem=$(printf '%s' "$mem_json" | jq -r '
      [["nunchi", .nunchi], ["mempalace", .mempalace]]
      | map({n: .[0], s: ((.[1].status? // "unknown") | tostring),
             r: [(.[1].reasons? // [])[]? | tostring]}) as $c
      | [$c[] | select(.s == "degraded" or .s == "error")] as $bad
      | if ($bad | length) > 0 then
          (if any($bad[]; .s == "error") then "error" else "degraded" end) + ":"
          + ([$bad[] | .n + "." + (if (.r | length) > 0 then (.r | join("+")) else .s end)] | join(","))
        elif all($c[]; .s == "off") then "off"
        elif all($c[]; .s == "ok" or .s == "off" or .s == "optional") then
          (if any($c[]; .s == "optional") then "optional" else "ok" end)
        else "unknown" end' 2>/dev/null | head -1 | tr -cd 'A-Za-z0-9._,:+-' | cut -c1-160)
    [ -n "$mem" ] || mem=unknown
  fi
  echo "MEMORY=$mem"
}

# uid, not user: the `user` column truncates names longer than 8 characters
# ("gongmyoung" -> "gongmyo+"), and the truncated form is not a valid su target.
#
# The filter matches more than the Telegram bridge: ccc-matrix-bridge.service
# runs the same `telegram_bot` module with the same `--path`. `ps` lists by
# ascending pid, so a bare `head -1` hands whichever bridge happened to start
# first — on 2026-09-20 that was the Matrix bridge on 3 of 4 dual-bridge nodes
# (gongmyoung, gwakga, jingun), which is why gongmyoung paged
# `service-domain=unverified` every day while its Telegram bridge was healthy
# (#1860). Select on the same evidence the domain check below reads — the
# cgroup — so selection and verdict can no longer disagree.
_bridge_candidates=$(ps -eo uid=,pid=,ppid=,command= 2>/dev/null | grep 'telegram_bot' | grep -- '--path' | grep -v grep)
line=""
if [ -n "$_bridge_candidates" ]; then
  _saved_ifs=$IFS
  _first_telegram=""
  IFS='
'
  for _cand in $_bridge_candidates; do
    IFS=$_saved_ifs
    _cand_pid=$(printf '%s' "$_cand" | awk '{print $2}')
    case "$_cand_pid" in ''|*[!0-9]*) IFS='
'; continue ;; esac
    _cand_cgroup=$(head -1 "/proc/$_cand_pid/cgroup" 2>/dev/null)
    # Termux has no systemd cgroup. Its Matrix frontend uses the same module;
    # exclude it by the process's exact channel setting before the fallback.
    case "$_cand_cgroup" in */ccc-matrix-bridge.service|*/ccc-hande-bridge.service) continue ;; esac
    if { tr '\0' '\n' < "/proc/$_cand_pid/environ"; } 2>/dev/null |
       grep -qxE 'CCC_CHANNEL=(matrix|hande)'; then
      continue
    fi
    [ -n "$_first_telegram" ] || _first_telegram=$_cand
    case "$_cand_cgroup" in
      */ccc-telegram-bridge.service) line=$_cand; break ;;
    esac
    IFS='
'
  done
  IFS=$_saved_ifs
  # No cgroup named the unit: fall back only among non-Matrix candidates.
  [ -n "$line" ] || line=$_first_telegram
fi
if [ -z "$line" ]; then
  # No ccc bridge. Before calling the node down, look for a Danso resident
  # service. On a migrated node the serving process is `<exe> service run
  # --data-dir <d>`: it carries neither `telegram_bot` nor `--path`, so the
  # match above cannot see it and the node would page DOWN while answering
  # Telegram normally — the same false-DOWN class as #1761 (danso #118 4-a).
  dline=$(ps -eo uid=,command= 2>/dev/null | grep -- 'service run' | grep 'danso' | grep -v grep | head -1)
  if [ -n "$dline" ]; then
    druid=$(printf '%s' "$dline" | awk '{print $1}')
    druser=$(id -nu "$druid" 2>/dev/null || printf '%s' "$druid")
    dexe=$(printf '%s' "$dline" | sed 's/^ *[0-9][0-9]* *//' | awk '{print $1}')
    echo "KIND=danso"
    # The state root, taken from the command line that is already in hand.
    # `danso service status` resolves it from `--data-dir` or from
    # DANSO_TELEGRAM_DATA_DIR, and this probe has neither: it starts a fresh
    # process carrying the *watch's* own variables, and a unit's `Environment=`
    # reaches only the service systemd itself started. Without this the
    # status call answered about a directory that does not exist, exited 2, and
    # a serving node reported AVAIL=no — measured on yukson 2026-09-17
    # (danso #118), the same false-DOWN class as #1761.
    ddir=$(printf '%s' "$dline" | sed -n 's/.*--data-dir[ =]\{1,\}\([^ ]*\).*/\1/p' | head -1)
    # `--json`, not the text form: the text is a human rendering, while the JSON
    # also carries the runtime generation. The EXIT CODE, not the printed state,
    # is the availability signal — it is the same 0/1/2/3 contract the text's
    # first line describes, and it cannot be garbled by locale or encoding.
    if [ -n "$ddir" ]; then
      set -- service status --data-dir "$ddir" --json
    else
      # A service started without the argument resolves the directory from the
      # variables it inherited; ask the same way and let the exit code speak.
      set -- service status --json
    fi
    if [ "$(id -u)" = "$druid" ]; then
      dj=$("$dexe" "$@" 2>/dev/null); drc=$?
    elif [ "$(id -u)" != 0 ]; then
      dj=$(sudo -n -H -u "$druser" -- "$dexe" "$@" 2>/dev/null); drc=$?
    else
      if [ -n "$ddir" ]; then
        dj=$(su - "$druser" -c "'$dexe' service status --data-dir '$ddir' --json" 2>/dev/null); drc=$?
      else
        dj=$(su - "$druser" -c "'$dexe' service status --json" 2>/dev/null); drc=$?
      fi
    fi
    case "$drc" in
      0) echo "AVAIL=yes" ;;
      1) echo "AVAIL=degraded"; echo "AVAIL_REASON=danso-status-degraded" ;;
      2) echo "AVAIL=no" ;;
      # Exit 3 is danso's explicit "could not determine", and any other code is
      # a failed inspection. Neither is evidence that the live process is down.
      *) echo "AVAIL=unverified" ;;
    esac
    # The path the service is actually running from, and the digest of that
    # image. "The unit restarted" is not evidence that a self-update replaced
    # anything — a restart that re-execs the same image reports success while
    # the generation is unchanged. The digest is the evidence.
    dpath=$(printf '%s' "$dj" | sed -n 's/.*"exe_path":"\([^"]*\)".*/\1/p' | head -1)
    dgen=$(printf '%s' "$dj" | sed -n 's/.*"binary_sha256":"\([^"]*\)".*/\1/p' | head -1)
    echo "RUNTIME=${dpath:-$dexe}"
    echo "GENERATION=${dgen:--}"
    dunit_exe=""
    for u in /etc/systemd/system/danso.service /root/.config/systemd/user/danso.service /home/*/.config/systemd/user/danso.service; do
      [ -f "$u" ] || continue
      dexec=$(grep -m1 '^ExecStart=' "$u" 2>/dev/null | sed 's/^ExecStart=//')
      [ -n "$dexec" ] || continue
      dunit_exe=$(printf '%s' "$dexec" | awk '{print $1}')
      [ -n "$dunit_exe" ] && break
    done
    echo "UNIT=${dunit_exe:--}"
    # Neither applies to a Danso node: ccc-doctor inspects a ccc checkout, and
    # the dual-domain checks are about the gongmyoung bridge account.
    echo "DOCTOR=-"
    echo "DUALDOMAIN=-"
    echo "PREPARED=-"
    echo "PROBE_COMPLETE=1"
    exit 0
  fi
  # Neither runtime. Before calling that DOWN, ask whether the node retired its
  # Telegram bridge on purpose. The fleet-wide retirement of 2026-10-16 (Wiki
  # DOC-4014, #2343) stopped and disabled the bridge on 11 nodes and left each
  # node's rollback backups in `~/.claude/state/telegram-retire-<YYYYMMDD>/`;
  # the watch then paged NEW-DOWN for all 11 and would have re-paged daily. That
  # directory is the node's own declaration, read from the probing account's
  # home, so no node table lives in the watcher (the stale-table defect named in
  # the header). Only ABSENCE is softened by it: a bridge that is running is
  # judged on its answer, so a rollback (TM-4018) needs no marker cleanup. The
  # newest marker is reported when several exist.
  #
  # The canonical declaration is the operator-owned frontend list
  # `~/.claude/frontends` (#2342/#2346, #2348) that ccc-doctor,
  # termux-restart-frontends.sh and install-hande-bridge.sh already read: one
  # name per line, `#` comments, names separated by space/tab/comma. When it
  # exists it decides — without `telegram` the channel is retired
  # (RETIRED=frontends); with `telegram` it is not, even if an old backup
  # directory is still around (a rolled-back node keeps it), so a bridge that
  # is declared and absent still pages DOWN. Only a node with no list falls
  # back to the legacy backup directory. CCC_FRONTENDS / CCC_FRONTENDS_FILE are
  # deliberately not read: this probe runs in the watcher's environment
  # (local) or a fresh ssh login (remote), never the bridge's, so an override
  # here would describe the wrong process and make the self node disagree with
  # every other. `\r` is a separator too, as in ccc-doctor's parse, so a CRLF
  # list that names telegram is not misread as a retirement.
  retired=""
  _fe="$HOME/.claude/frontends"
  if [ -f "$_fe" ] && [ -r "$_fe" ]; then
    if ! sed 's/#.*//' "$_fe" 2>/dev/null | tr -s ' \t\r,' '\n' | grep -qx telegram; then
      retired=frontends
    fi
  else
    for _m in "$HOME"/.claude/state/telegram-retire-*; do
      [ -d "$_m" ] && retired=${_m##*/}
    done
  fi
  if [ -n "$retired" ]; then
    echo "RUNTIME=-"; echo "AVAIL=retired"; echo "RETIRED=$retired"; echo "UNIT=-"; echo "PREPARED=-"
    # A retired channel is not a retired harness (#2703). Exiting here kept
    # every retired node — 11 of 12 on 2026-11-06, the #2659 incident node
    # among them — out of the doctor sweep. With no bridge there is no bridge
    # account: inspect the probing account itself, whose home holds the
    # retirement declaration just read. The harness is the one its
    # operator-owned self-update.repo names (the metadata check a prepared
    # runtime uses; a reference that fails it is not replaced by a guess);
    # without a reference, the first of the self-update default checkout
    # locations that holds a doctor — ~/ccc-node, then /opt/ccc-node — under
    # the same check. Finding none is DOCTOR=- with its reason, which the
    # watcher shows but never fails on.
    #
    # Unless the watcher declared the harness account (#2773,
    # CCC_FLEET_HARNESS_ACCOUNTS): a service-account node is probed as root,
    # but its harness, reference and ~/.claude are the service account's. Then
    # that account and its home take the probing login's place in everything
    # above, the doctor and memory check run as it (doctor_sweep), and any
    # way it cannot be inspected is DOCTOR=unverified with the reason — a
    # page, because the operator said where the harness is.
    if [ "${CCC_FLEET_DOCTOR:-0}" = "1" ]; then
      runuid=$(id -u); runuser=$(id -nu 2>/dev/null || printf '%s' "$runuid")
      hacct=${CCC_FLEET_HARNESS_ACCOUNT:-} hhome=$HOME acct_note=""
      if [ -n "$hacct" ]; then
        case "$hacct" in
          [!a-z_]*|*[!a-z0-9_-]*) acct_note=invalid-account ;;
          *)
            runuid=$(id -u "$hacct" 2>/dev/null) || runuid=""
            hhome=$(getent passwd "$hacct" 2>/dev/null | cut -d: -f6)
            runuser=$hacct
            # The home is quoted into the `su -c` command line: plain paths only.
            case "$runuid" in ''|*[!0-9]*) acct_note=unknown-account ;; esac
            case "$hhome" in /*) ;; *) acct_note=unknown-account ;; esac
            case "$hhome" in *[!A-Za-z0-9_./-]*) acct_note=unknown-account ;; esac
            ;;
        esac
      fi
      if [ -n "$acct_note" ]; then
        echo "DOCTOR=unverified"; echo "DOCTOR_NOTE=$acct_note"; echo "MEMORY=unknown"
      else
        root="" prepared="" bpath=$hhome cdir="$hhome/.claude" doctor_root="" doctor_note=no-harness
        if [ -e "$cdir/self-update.repo" ] || [ -L "$cdir/self-update.repo" ]; then
          doctor_note=unverified-reference
          doctor_root=$(metadata installed 2>/dev/null) || doctor_root=""
        else
          for _cand in "$hhome/ccc-node" /opt/ccc-node; do
            [ -f "$_cand/scripts/ccc-doctor.sh" ] || continue
            doctor_note=unverified-harness
            doctor_root=$(root=$_cand; metadata harness 2>/dev/null) || doctor_root=""
            break
          done
        fi
        if [ -n "$doctor_root" ] && [ -f "$doctor_root/scripts/ccc-doctor.sh" ]; then
          doctor_sweep
        elif [ -n "$hacct" ]; then
          echo "DOCTOR=unverified"; echo "DOCTOR_NOTE=$doctor_note"; echo "MEMORY=unknown"
        else
          echo "DOCTOR=-"; echo "DOCTOR_NOTE=$doctor_note"; echo "MEMORY=unknown"
        fi
      fi
    fi
    echo "PROBE_COMPLETE=1"; exit 0
  fi
  echo "RUNTIME=-"; echo "AVAIL=no"; echo "UNIT=-"; echo "PREPARED=-"; echo "PROBE_COMPLETE=1"; exit 0
fi
echo "KIND=ccc"
runuid=$(printf '%s' "$line" | awk '{print $1}')
runpid=$(printf '%s' "$line" | awk '{print $2}')
runppid=$(printf '%s' "$line" | awk '{print $3}')
runuser=$(id -nu "$runuid" 2>/dev/null || printf '%s' "$runuid")
cmd=$(printf '%s' "$line" | sed 's/^ *[0-9][0-9]* *[0-9][0-9]* *[0-9][0-9]* *//')
root=""
for tok in $cmd; do case "$tok" in */bridge/*) root=${tok%%/bridge/*}; break ;; esac; done
bpath=$(printf '%s' "$cmd" | awk '{for(i=1;i<NF;i++) if($i=="--path") {print $(i+1); exit}}')
# Prepared runtime (docs/prepared-runtime-launch.md, #1527): the worker is
# `<job>/runtime/bin/python -m telegram_bot`, so its command line carries no
# `/bridge/` token and the root cannot be read from it. The supervisor that
# spawned it names both halves — `<source>/bridge/start.sh --path <p>
# --_daemon_supervisor --prepared-runtime <job>` — so read the root and the job
# from there. On 2026-09-16 the missing root made this probe answer AVAIL=no
# for daegyo while its bridge was answering Telegram (#1761). The supervisor
# is consulted whenever it exists, so a prepared launch is reported even when
# the worker line happens to carry a /bridge/ path.
prepared=""
worker_exe=$(printf '%s' "$cmd" | awk '{print $1}')
# The source must come from THIS worker's parent, not the first supervisor on
# the host. Bind owner, project, and selected interpreter before using it.
sup=$(ps -eo uid=,pid=,command= 2>/dev/null | awk -v uid="$runuid" -v pid="$runppid" '$1 == uid && $2 == pid {print; exit}')
if [ -n "$sup" ]; then
  supcmd=$(printf '%s' "$sup" | sed 's/^ *[0-9][0-9]* *[0-9][0-9]* *//')
  case " $supcmd " in
    *' --_daemon_supervisor '*)
      candidate=$(printf '%s' "$supcmd" | awk '{for(i=1;i<NF;i++) if($i=="--prepared-runtime") {print $(i+1); exit}}')
      sup_path=$(printf '%s' "$supcmd" | awk '{for(i=1;i<NF;i++) if($i=="--path") {print $(i+1); exit}}')
      if [ -n "$candidate" ] && [ "$sup_path" = "$bpath" ] && [ "$worker_exe" = "$candidate/runtime/bin/python" ]; then
        prepared=$candidate
        if [ -z "$root" ]; then
          for tok in $supcmd; do case "$tok" in */bridge/start.sh) root=${tok%/bridge/start.sh}; break ;; esac; done
        fi
      fi ;;
  esac
fi
# A visible worker with an unrecognized layout is a failed inspection, not
# evidence of downtime. Keep absence and confirmed unavailable as AVAIL=no.
[ -n "$root" ] || { echo "RUNTIME=-"; echo "AVAIL=unverified"; echo "UNIT=-"; echo "PREPARED=-"; echo "PROBE_COMPLETE=1"; exit 0; }
echo "RUNTIME=$root"
# The job is reported only when its receipt says the preparation completed;
# an unfinished or absent receipt leaves the launch to the canonical-root check.
if [ -n "$prepared" ] && grep -q '"status": *"ready"' "$prepared/receipt.json" 2>/dev/null; then
  echo "PREPARED=$prepared"
else
  echo "PREPARED=-"
fi

case "$root" in
  */.ccc-node/checkouts/*)
    if [ -n "$prepared" ] && [ "$(metadata checkout 2>/dev/null)" = verified ]; then
      echo 'CHECKOUT=verified'
    else
      echo 'CHECKOUT=unverified'
    fi ;;
esac

# availability — run start.sh as the account that owns the process.
# Name the interpreter (the #1160 defect class): shebang-exec'ing start.sh
# fails on Termux where /bin/bash does not exist outside termux-exec
# contexts, and the empty $st then paged a false "DOWN <node>". The su
# fallback also used '~' inside single quotes, which never expands — use
# $HOME resolved by the target account's login shell.
st=""
if [ "$(id -u)" = "$runuid" ]; then
  st=$(bash "$root/bridge/start.sh" --path "${bpath:-$HOME}" --status 2>/dev/null)
elif [ "$(id -u)" != 0 ]; then
  # SSH may land on the unprivileged host account while Danso/CCC runs as root.
  # Use only an already-authorized, non-interactive sudo path; never prompt.
  st=$(sudo -n -H -u "$runuser" -- bash "$root/bridge/start.sh" --path "${bpath:-$HOME}" --status 2>/dev/null)
else
  if [ -n "$bpath" ]; then
    st=$(su - "$runuser" -c "bash '$root/bridge/start.sh' --path '$bpath' --status" 2>/dev/null)
  else
    st=$(su - "$runuser" -c "bash '$root/bridge/start.sh' --path \"\$HOME\" --status" 2>/dev/null)
  fi
fi
# Three states, not two. `degraded` means the process is alive and serving but
# start.sh has lost its bookkeeping (typically a missing pid file), so --stop
# and --restart cannot recover it. Collapsing that into AVAIL=no made the sweep
# page "DOWN gongyung" on 2026-08-11 for a bridge that was answering Telegram
# normally — the same cry-wolf failure the retry logic below was added to end.
if printf '%s' "$st" | grep -q 'Bot status: available'; then
  echo "AVAIL=yes"
elif printf '%s' "$st" | grep -q 'Bot status: degraded'; then
  echo "AVAIL=degraded"
  # "degraded" has two unrelated sources that need opposite responses. start.sh
  # says it when the pid file is lost (restore bookkeeping; it will not heal),
  # and health_render.py says it when the bridge's own health snapshot is
  # degraded — most often one missed Telegram getMe, which the bridge's 60s
  # watchdog clears by itself. On 2026-09-29 a dual-bridge node paged DEGRADED
  # for the latter (Telegram unreachable 10:11:11-10:12:11 KST, probe at
  # 10:11:16, #2047). Name it.
  if printf '%s' "$st" | grep -q 'unmanaged PID'; then
    echo "AVAIL_REASON=pid-bookkeeping-lost"
  elif printf '%s' "$st" | grep -q 'health missing'; then
    echo "AVAIL_REASON=health-missing"
  elif printf '%s' "$st" | grep -qE 'health unreadable|invalid health file'; then
    echo "AVAIL_REASON=health-unreadable"
  elif printf '%s' "$st" | grep -q 'health stale'; then
    echo "AVAIL_REASON=health-stale"
  elif printf '%s' "$st" | grep -qE '^ *Telegram: degraded'; then
    echo "AVAIL_REASON=health:telegram-degraded"
  elif printf '%s' "$st" | grep -E '^ *[A-Za-z][A-Za-z ]*: degraded' | grep -qvE '^ *(Bot status|Service|Telegram):'; then
    echo "AVAIL_REASON=health:agent-degraded"
  else
    echo "AVAIL_REASON=health:service-degraded"
  fi
elif ! printf '%s' "$st" | grep -q 'Bot status: unavailable'; then
  # A failed inspection is not evidence that the live process is down.
  echo "AVAIL=unverified"
else
  echo "AVAIL=no"
fi

# boot path — first unit that declares an ExecStart wins
unit_root=""
for u in /etc/systemd/system/ccc-telegram-bridge.service /home/*/.config/systemd/user/ccc-telegram-bridge.service; do
  [ -f "$u" ] || continue
  exec_line=$(grep -m1 '^ExecStart=' "$u" 2>/dev/null | sed 's/^ExecStart=//')
  [ -n "$exec_line" ] || continue
  for tok in $exec_line; do case "$tok" in */bridge/*) unit_root=${tok%%/bridge/*}; break ;; esac; done
  [ -n "$unit_root" ] && break
done
echo "UNIT=${unit_root:--}"

# doctor (opt-in). Runs as the account that owns the bridge, against the claude
# dir that belongs to it — both derived above, never guessed (doctor_sweep).
if [ "${CCC_FLEET_DOCTOR:-0}" = "1" ]; then
  cdir="${bpath:-$HOME}/.claude"
  doctor_root=$root
  # A staged runtime is not necessarily where setup installed the harness.
  # Require its operator-owned install reference; never search for a checkout
  # that happens to pass. Missing/unsafe references remain an explicit alert.
  if [ -n "$prepared" ]; then
    doctor_root=$(metadata installed 2>/dev/null) || doctor_root=""
  fi
  if [ -z "$doctor_root" ] || [ ! -f "$doctor_root/scripts/ccc-doctor.sh" ]; then
    echo 'DOCTOR=unverified'
  else
    doctor_sweep
  fi
else
  echo "DOCTOR=-"
fi

# gongmyoung dual-domain coherence (#980) — doctor-sweep only. gongmyoung is
# the fleet's only dual-domain node (gongmyoung user = bridge/runtime, root =
# A2A/system), and the "one node = one domain" assumption failing there caused
# repeat incidents (self-update cron lost wholesale, root-owned /opt checkout,
# decoy ccc-node dirs trapping resolve_repo heuristics). These checks are
# read-only; remediation is an operator decision. Single-domain nodes have no
# gongmyoung account, so they emit DUALDOMAIN=- and cost nothing.
# Process ownership does not select the systemd manager. User=gongmyoung
# can serve in a system unit; identify the selected worker's actual cgroup.
# An unknown domain remains an explicit failed inspection, never a silent pass.
if [ "${CCC_FLEET_DOCTOR:-0}" = "1" ] && [ "$runuser" = gongmyoung ] && id gongmyoung >/dev/null 2>&1 && [ -d /home/gongmyoung ]; then
  if [ "$(id -u)" != 0 ]; then
    # crontab/loginctl inspection needs root; say so instead of guessing.
    echo "DUALDOMAIN=skip(non-root)"
  else
    dd_fail=""
    dd_add() { dd_fail="${dd_fail:+${dd_fail},}$1"; }

    # Select the manager from the worker, not an inactive leftover unit file.
    dd_domain=unknown
    case "$runpid" in
      ''|*[!0-9]*) ;;
      *)
        if grep -q ':/system.slice/ccc-telegram-bridge\.service$' "/proc/$runpid/cgroup" 2>/dev/null; then
          dd_domain=system
        elif grep -q ':/user.slice/.*\/ccc-telegram-bridge\.service$' "/proc/$runpid/cgroup" 2>/dev/null; then
          dd_domain=user
        fi ;;
    esac

    # 1. Both layouts need the updater, but only a user unit needs a user bus.
    gcron=$(crontab -u gongmyoung -l 2>/dev/null || true)
    printf '%s\n' "$gcron" | grep -q 'ccc-self-update' || dd_add 'cron-self-update-missing'
    if [ "$dd_domain" = user ]; then
      printf '%s\n' "$gcron" | grep -q 'XDG_RUNTIME_DIR' \
        && printf '%s\n' "$gcron" | grep -q 'DBUS_SESSION_BUS_ADDRESS' \
        || dd_add 'cron-bus-env-missing'
    fi

    # 2. Check access as the updater account. Root-owned immutable objects and
    # refs can be usable through directory permissions/ACLs. Conversely, a
    # matching owner does not guarantee usable permissions. Do not write a
    # canary, create an index lock, or interpret a failed git command as clean.
    repo=/opt/ccc-node
    [ -d "$repo/.git" ] || dd_add 'repo-missing'
    [ "$(stat -c %U "$repo" 2>/dev/null || echo ?)" = "gongmyoung" ] || dd_add 'repo-not-gongmyoung-owned'
    if dd_status=$(su - gongmyoung -c "git -C $repo status --porcelain" 2>/dev/null); then
      [ -z "$dd_status" ] || dd_add 'repo-dirty'
    else
      dd_add 'repo-status-unverified'
    fi
    dd_branch=$(su - gongmyoung -c "git -C $repo rev-parse --abbrev-ref HEAD" 2>/dev/null || echo ?)
    [ "$dd_branch" = "main" ] || dd_add "repo-branch=$dd_branch"
    # Atomic ref/index replacement needs writable directories; existing object
    # files only need reads. Reflogs and FETCH_HEAD are opened for in-place
    # writes, so those existing files also need write permission.
    if dd_access=$(su - gongmyoung -c "cd '$repo' && find .git \( ! -readable -o \( -type d ! -writable \) -o \( \( -path '.git/logs/*' -o -path '.git/FETCH_HEAD' \) -type f ! -writable \) \) -print -quit" 2>/dev/null); then
      [ -z "$dd_access" ] || dd_add 'git-access-denied'
    else
      dd_add 'git-access-unverified'
    fi

    # 3. Require the manager that actually owns the worker. A stale user unit
    # must not page an active system service; neither may unknown ownership pass.
    if [ "$dd_domain" = system ]; then
      dd_unit=$(systemctl is-active ccc-telegram-bridge.service 2>/dev/null || true)
      [ "$dd_unit" = active ] || dd_add "system-unit=${dd_unit:-unknown}"
      dd_owner=$(systemctl show ccc-telegram-bridge.service -p User --value 2>/dev/null || true)
      dd_owner_uid=""
      [ -z "$dd_owner" ] || dd_owner_uid=$(id -u "$dd_owner" 2>/dev/null || true)
      [ "$dd_owner_uid" = "$runuid" ] || dd_add "system-unit-owner=${dd_owner:-unknown}"
    elif [ "$dd_domain" = user ]; then
      uid_g=$runuid
      dd_bus="XDG_RUNTIME_DIR=/run/user/$uid_g DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$uid_g/bus"
      dd_unit=$(su - gongmyoung -c "env $dd_bus systemctl --user is-active ccc-telegram-bridge" 2>/dev/null || true)
      [ "$dd_unit" = "active" ] || dd_add "user-unit=${dd_unit:-unknown}"
      dd_mgr=$(systemctl is-active "user@$uid_g" 2>/dev/null || true)
      [ "$dd_mgr" = "active" ] || dd_add "user-manager=${dd_mgr:-unknown}"
      dd_linger=$(loginctl show-user gongmyoung 2>/dev/null | sed -n 's/^Linger=//p' | head -1)
      [ "$dd_linger" = "yes" ] || dd_add 'linger=unknown-or-disabled'
    else
      dd_add 'service-domain=unverified'
    fi

    # 4. no decoy ccc-node checkouts under the gongmyoung home (real dirs only;
    #    symlinks/tarballs/docs are not serving candidates)
    dd_decoys=0
    for d in /home/gongmyoung/ccc-node-*; do
      [ -d "$d" ] && [ ! -L "$d" ] || continue
      dd_decoys=$((dd_decoys + 1))
    done
    [ "$dd_decoys" = 0 ] || dd_add "decoy-dirs=$dd_decoys"

    if [ -z "$dd_fail" ]; then echo "DUALDOMAIN=ok"; else echo "DUALDOMAIN=fail $dd_fail"; fi
  fi
else
  echo "DUALDOMAIN=-"
fi
echo "PROBE_COMPLETE=1"
PROBE_EOF
META_FILE="$(cd "$(dirname "$0")" && pwd)/fleet_watch_metadata.py"
[ -r "$META_FILE" ] || { echo 'UNVERIFIED watcher metadata-source=missing'; exit 1; }
META_SOURCE=$(cat "$META_FILE")
PROBE="${PROBE%%__CCC_FLEET_METADATA_SOURCE__*}$META_SOURCE${PROBE#*__CCC_FLEET_METADATA_SOURCE__}"
# Read-only seam used by tests to execute the exact transmitted probe.
if [ "$PRINT_PROBE" = 1 ]; then printf '%s\n' "$PROBE"; exit 0; fi

# One unanswered probe is a transport blip, not a health signal: on 2026-07-31
# and 2026-08-01 single SSH failures paged UNREACHABLE for nodes that were fine
# minutes later, and a 42% failure rate taught the fleet to ignore the watch —
# the one real outage (daegyo 2026-08-06, #968) looked identical to the noise
# (#972). Retry transport failures with a delay so a blip never reaches the
# notification path; a persistent failure still ends UNREACHABLE after the
# retries, and a node that answers is never re-asked.
RETRIES="${CCC_FLEET_RETRIES:-2}"
case "$RETRIES" in ''|*[!0-9]*) RETRIES=2 ;; esac
[ "$RETRIES" -le 5 ] || RETRIES=5
RETRY_DELAY="${CCC_FLEET_RETRY_DELAY:-10}"
case "$RETRY_DELAY" in ''|*[!0-9]*) RETRY_DELAY=10 ;; esac
[ "$RETRY_DELAY" -le 120 ] || RETRY_DELAY=120

# One ssh connection per node for the whole run (#2766): the first probe of a
# node opens it and the other two channels ride it, so a run pays one handshake
# per node instead of three. The helper carries the measurements and the
# safety rules; without it (a copied script) every probe connects on its own.
# shellcheck source=scripts/lib/fleet-ssh-reuse.sh
if . "$(dirname "$0")/lib/fleet-ssh-reuse.sh" 2>/dev/null; then
  fleet_ssh_reuse_start
  trap fleet_ssh_reuse_stop EXIT
else
  fleet_ssh_reuse_opts() { FLEET_SSH_REUSE=(); }
  unset CCC_FLEET_SSH_MUX_DIR
fi

fail=0
# 「한데」 frontend (#2569): bridge, native bot and notice_frames. One node's hande
# bridge was down 14.7 h on 2026-10-27/28 while this sweep stayed page=no.
# The node list is this script's own (fleet-hande-watch.sh carries none).
# It runs before the Matrix watch (#2766): whichever watch is first pays the
# node's handshake, and this one allows it 20s where the Matrix watch allows
# 10s — the limit a far watcher kept missing for a channel retired on the node.
if [ "${CCC_FLEET_HANDE:-1}" = 1 ]; then
  CCC_FLEET_NODES="$NODES" bash "$(dirname "$0")/fleet-hande-watch.sh" || fail=1
fi
if [ "${CCC_FLEET_MATRIX:-1}" = 1 ]; then
  bash "$(dirname "$0")/fleet-matrix-watch.sh" || fail=1
fi
# probe_node <node> <doctor-flag>: sets $out and $probe_rc, retrying transport
# failures only (see RETRIES above).
probe_node() {
  # The flag is prepended to the piped script rather than passed as an ssh
  # argument: the remote command stays exactly `sh -s`, so nothing downstream
  # has to parse a modified argv. The declared harness account (#2773) is the
  # second line, always present so a self probe never inherits one from the
  # watcher's environment.
  payload="CCC_FLEET_DOCTOR=$2
CCC_FLEET_HARNESS_ACCOUNT=${harness_account[$1]:-}
$PROBE"
  # Doctor budget: its own 60s cap plus the memory check's 20s (#2659), with
  # the bridge status call's margin unchanged.
  if [ "$2" = "1" ]; then node_budget=110; else node_budget=30; fi
  attempt=0
  while :; do
    if [ "$1" = "$SELF" ]; then
      out=$(printf '%s' "$payload" | sh -s 2>/dev/null)
    else
      # First attempt: the node's shared connection (#2766). A retry connects
      # on its own, so a stale shared connection cannot decide the verdict.
      fleet_ssh_reuse_opts "$1" "$attempt"
      out=$(printf '%s' "$payload" | timeout "$node_budget" "$SSH_BIN" -o BatchMode=yes -o ConnectTimeout=8 ${FLEET_SSH_REUSE[@]+"${FLEET_SSH_REUSE[@]}"} "$1" sh -s 2>/dev/null)
    fi
    probe_rc=$?
    [ -n "$out" ] && break
    attempt=$((attempt + 1))
    [ "$attempt" -gt "$RETRIES" ] && break
    past_deadline && break
    [ "$RETRY_DELAY" -gt 0 ] && sleep "$RETRY_DELAY"
  done
}

# probe_complete: the last probe answered in full (transport exit 0 and the
# completion marker as its final line).
probe_complete() {
  [ -n "$out" ] && [ "$probe_rc" = 0 ] && [ "$(printf '%s\n' "$out" | tail -1)" = PROBE_COMPLETE=1 ]
}

# judge_doctor_exit <node> <where>: the doctor exits nonzero on 교정가능/수동필요
# findings; 경고 does not count. Prints the DRIFT row (ending in <where>, e.g.
# " runtime=<root>"), sets fail=1 and returns 1 on drift. Reads $doctor.
judge_doctor_exit() {
  if [ -n "$doctor" ] && [ "$doctor" != "-" ] && [ "$doctor" != "0" ]; then
    echo "DRIFT $1 doctor_exit=$doctor$2"; fail=1; return 1
  fi
  return 0
}

# judge_memory <node> <where>: persistent memory degradation (#2659) is
# reported as DRIFT: it is a doctor sweep finding, and DRIFT is already counted
# into the owner alert title. Below the threshold it stays visible without
# paging: sets $mem_note for the node's normal line instead. Reads $memory and
# $mem_n from the streak count in judge_node.
judge_memory() {
  mem_note=""
  case "$memory" in
    degraded*|error*)
      if [ "$mem_n" -ge "$MEMORY_CONFIRM" ]; then
        echo "DRIFT $1 memory=$memory sweeps=$mem_n/$MEMORY_CONFIRM$2"; fail=1; return 1
      fi
      mem_note="memory-pending:$memory $mem_n/$MEMORY_CONFIRM" ;;
    unknown) mem_note="memory:unknown" ;;
  esac
  return 0
}

# judge_cheat <node> <suffix>: the fleet-notes token (#3228). Notes that no
# session on the node receives are a DRIFT; the rest is a note for the OK line.
judge_cheat() {
  cheat_note=""
  cheat=$(printf '%s\n' "$out" | sed -n 's/^CHEAT=//p' | head -1 | tr -cd 'a-z:,' | cut -c1-60)
  case "$cheat" in
    warn:*budget*|warn:*missing*) echo "DRIFT $1 cheat=$cheat$2"; fail=1; return 1 ;;
    warn:*) cheat_note="cheat:$cheat" ;;
  esac
  return 0
}

# judge_node <node> [<ok-tag>] [<degraded-note>]: classify $out and print the
# node's one verdict line; sets fail=1 on anything but OK or RETIRED.
judge_node() {
  node=$1 ok_note=${2:-} degraded_note=${3:-}
  if [ -z "$out" ]; then
    echo "UNREACHABLE $node"; fail=1; return
  fi

  # Partial stdout does not prove the inspection finished. The probe is sent
  # by this watcher, so there is no older remote protocol to fall back to.
  if [ "$probe_rc" != 0 ] || [ "$(printf '%s\n' "$out" | tail -1)" != PROBE_COMPLETE=1 ]; then
    echo "UNVERIFIED $node inspection=incomplete-probe"; fail=1; return
  fi

  # Memory streak (#2659): counted on every complete doctor answer before any
  # higher-ranked verdict returns, so a node whose doctor also drifted keeps
  # its count. Only ok/off/optional clear it; unknown or absent
  # (no memory check on that harness) neither confirms nor clears.
  memory="" mem_n=0
  if [ "${CCC_FLEET_DOCTOR:-0}" = 1 ]; then
    memory=$(printf '%s\n' "$out" | sed -n 's/^MEMORY=//p' | head -1 | tr -cd 'A-Za-z0-9._,:+-' | cut -c1-160)
    case "$memory" in
      degraded*|error*)
        mem_n=$(( ${mem_streak[$node]:-0} + 1 ))
        [ "$mem_n" -le 999999 ] || mem_n=999999
        mem_streak[$node]=$mem_n; mem_seen[$node]=$mem_now ;;
      ok|off|optional) unset "mem_streak[$node]" "mem_seen[$node]" ;;
    esac
  fi

  avail=$(printf '%s\n' "$out" | sed -n 's/^AVAIL=//p' | head -1)
  runtime=$(printf '%s\n' "$out" | sed -n 's/^RUNTIME=//p' | head -1)
  # CCC is the default; Danso explicitly emits its kind.
  kind=$(printf '%s\n' "$out" | sed -n 's/^KIND=//p' | head -1)
  [ -n "$kind" ] || kind=ccc
  generation=$(printf '%s\n' "$out" | sed -n 's/^GENERATION=//p' | head -1)
  unit=$(printf '%s\n' "$out" | sed -n 's/^UNIT=//p' | head -1)

  # DEGRADED is still a failure — an unmanaged bridge cannot be restarted by
  # start.sh, so the next self-update or recovery attempt on that node has
  # nothing to act on. It is reported under its own name because the operator
  # response differs: DOWN means restore service, DEGRADED means restore
  # bookkeeping for a service that is already answering.
  if [ "$avail" = "degraded" ]; then
    reason=$(printf '%s\n' "$out" | sed -n 's/^AVAIL_REASON=//p' | head -1)
    echo "DEGRADED $node runtime=$runtime reason=${reason:-unknown}$degraded_note"; fail=1; return
  fi

  # A retired bridge is absent on purpose (DOC-4014, #2343): the node said so
  # with its marker, and nobody should be paged to restore it. It is reported
  # under its own name rather than as OK, so the report still shows which
  # nodes no longer serve the channel, and it is not a failure.
  #
  # Its harness is still judged on the doctor sweep (#2703), by the same
  # doctor-exit and memory-streak rules as a serving node. A failure is that
  # DRIFT row with `retired=<marker>` in place of the runtime (not `channel=`,
  # which the change-mode tracker reads as the pair's channel). Otherwise the
  # RETIRED line, with the pending/unknown memory note an OK line would carry,
  # or the reason no harness was inspected (`doctor:<reason>`, never a failure).
  if [ "$avail" = retired ]; then
    marker=$(printf '%s\n' "$out" | sed -n 's/^RETIRED=//p' | head -1)
    retired_note=""
    if [ "${CCC_FLEET_DOCTOR:-0}" = 1 ]; then
      doctor=$(printf '%s\n' "$out" | sed -n 's/^DOCTOR=//p' | head -1)
      case "$doctor" in
        '') echo "UNVERIFIED $node inspection=incomplete-doctor retired=${marker:-unknown}"; fail=1; return ;;
        unverified)
          # A declared harness account (#2773) names why it was not inspected.
          doctor_note=$(printf '%s\n' "$out" | sed -n 's/^DOCTOR_NOTE=//p' | head -1 | tr -cd 'a-z-' | cut -c1-40)
          if [ -n "$doctor_note" ]; then
            echo "UNVERIFIED $node inspection=harness-account:$doctor_note retired=${marker:-unknown}"
          else
            echo "UNVERIFIED $node inspection=harness-reference retired=${marker:-unknown}"
          fi
          fail=1; return ;;
      esac
      if [ "$doctor" = - ]; then
        doctor_note=$(printf '%s\n' "$out" | sed -n 's/^DOCTOR_NOTE=//p' | head -1 | tr -cd 'a-z-' | cut -c1-40)
        retired_note=" doctor:${doctor_note:-none}"
      else
        judge_doctor_exit "$node" " retired=${marker:-unknown}" || return
        judge_memory "$node" " retired=${marker:-unknown}" || return
        [ -z "$mem_note" ] || retired_note=" $mem_note"
        # Silent hook failures (#3061 D) on a retired channel. With Telegram
        # retired fleet-wide, the serving-bridge branch below judged HOOKS on one
        # node of twelve (2026-12-10): a hande bridge that drops the settings
        # chain is no less a DRIFT because this node's Telegram is retired.
        hooks=$(printf '%s\n' "$out" | sed -n 's/^HOOKS=//p' | head -1 | tr -cd 'a-z:,' | cut -c1-40)
        case "$hooks" in
          warn:*chain*) echo "DRIFT $node hooks=$hooks retired=${marker:-unknown}"; fail=1; return ;;
          warn:*) retired_note="$retired_note hooks:$hooks" ;;
        esac
        judge_cheat "$node" " retired=${marker:-unknown}" || return
        [ -z "$cheat_note" ] || retired_note="$retired_note $cheat_note"
      fi
    fi
    echo "RETIRED $node marker=${marker:-unknown}$retired_note"; return
  fi

  if [ "$avail" != yes ] && [ "$avail" != no ]; then
    echo "UNVERIFIED $node runtime=$runtime"; fail=1; return
  fi
  if [ "$avail" != "yes" ]; then
    echo "DOWN $node"; fail=1; return
  fi

  # Reported before the boot-path comparison and separately from it: a node
  # serving from a work tree is already running unreviewed code, whether or not
  # its unit agrees. Agreement on a wrong path is the worse state, not the
  # better one, because it is the state that survives a restart.
  #
  # A prepared runtime is the one sanctioned exception: the Termux self-update
  # activates `<prep>/source` with the venv in `<prep>/job` (#1527), and that
  # source is a fresh checkout of the target sha, not a work tree. It is
  # accepted only when the supervisor named a completed job AND the serving
  # root is that job's own source sibling — a job pointing at some other
  # checkout is exactly the shape the check exists to catch. The launch stays
  # visible in the OK line so an operator can tell it from a plain checkout.
  #
  # A Danso node's runtime is a BINARY path, not a checkout root, so the
  # ccc-node glob list cannot judge it. Applying it anyway would report
  # NONCANONICAL for every healthy Danso node — the cry-wolf failure the rest
  # of this file exists to prevent.
  #
  # No substitute glob list is invented here. The equivalent question for a
  # binary is "is this the generation we published?", and that answer belongs
  # to the signed-release model (danso #119), not to a hardcoded path table —
  # the "hardcoded table goes stale silently" defect named in the header. Until
  # that exists, an operator may opt in with an explicit allowlist; the default
  # is empty, so the check does not run rather than guessing an answer.
  prepared=$(printf '%s\n' "$out" | sed -n 's/^PREPARED=//p' | head -1)
  prepared_tag=""
  checkout=$(printf '%s\n' "$out" | sed -n 's/^CHECKOUT=//p' | head -1)
  if [ "$kind" = danso ]; then
    if [ -n "$CANON_DANSO_EXES" ] && ! is_canonical_danso_exe "$runtime"; then
      echo "NONCANONICAL $node runtime=$runtime"; fail=1; return
    fi
  elif ! is_canonical_root "$runtime"; then
    if [ "$checkout" = verified ]; then
      prepared_tag=", verified-checkout:${prepared##*/}"
    elif [ "$checkout" = unverified ]; then
      echo "UNVERIFIED $node runtime=$runtime inspection=prepared-checkout"; fail=1; return
    elif is_prepared_runtime "$runtime" "$prepared"; then
      prep_dir=${prepared%/*}
      prepared_tag=", prepared:${prep_dir##*/}"
    else
      echo "NONCANONICAL $node runtime=$runtime"; fail=1; return
    fi
  fi

  # A unit pointing elsewhere is silent while the bridge is up: the next reboot
  # serves the stale checkout. Report it even though availability passed.
  if [ -n "$unit" ] && [ "$unit" != "-" ] && [ "$unit" != "$runtime" ]; then
    echo "BOOTPATH $node unit=$unit runtime=$runtime"; fail=1; return
  fi

  doctor=$(printf '%s\n' "$out" | sed -n 's/^DOCTOR=//p' | head -1)
  if [ "$doctor" = unverified ]; then
    echo "UNVERIFIED $node runtime=$runtime inspection=harness-reference"; fail=1; return
  fi
  dual=$(printf '%s\n' "$out" | sed -n 's/^DUALDOMAIN=//p' | head -1)
  if [ "${CCC_FLEET_DOCTOR:-0}" = 1 ] && { [ -z "$doctor" ] || [ -z "$dual" ] || { [ "$kind" = ccc ] && [ "$doctor" = - ]; }; }; then
    echo "UNVERIFIED $node runtime=$runtime inspection=incomplete-doctor"; fail=1; return
  fi
  judge_doctor_exit "$node" " runtime=$runtime" || return

  # gongmyoung dual-domain coherence (#980). Emitted only by the doctor sweep;
  # "-" (single-domain node) and "skip" (probe lacked root) are not failures.
  dual=$(printf '%s\n' "$out" | sed -n 's/^DUALDOMAIN=//p' | head -1)
  case "$dual" in
    fail\ *) echo "DUALDOMAIN $node ${dual#fail }"; fail=1; return ;;
  esac

  judge_memory "$node" " runtime=$runtime" || return
  [ -z "$mem_note" ] || ok_note="$ok_note, $mem_note"

  # Silent hook failures (#3061 D). A bridge that starts sessions without the
  # settings chain is a configuration state, not a blip: DRIFT at once (the
  # --state-file mode then pages only when it appears or clears). Hook liveness
  # alone can be a quiet window, so it rides on the OK line.
  if [ "${CCC_FLEET_DOCTOR:-0}" = 1 ]; then
    hooks=$(printf '%s\n' "$out" | sed -n 's/^HOOKS=//p' | head -1 | tr -cd 'a-z:,' | cut -c1-40)
    case "$hooks" in
      warn:*chain*) echo "DRIFT $node hooks=$hooks runtime=$runtime"; fail=1; return ;;
      warn:*) ok_note="$ok_note, hooks:$hooks" ;;
    esac
    judge_cheat "$node" " runtime=$runtime" || return
    [ -z "$cheat_note" ] || ok_note="$ok_note, $cheat_note"
  fi

  # The generation is shown for Danso nodes because nothing else identifies
  # which image is serving: two nodes at the same path can be running different
  # binaries, and a restart that re-execs the same image looks identical to one
  # that replaced it. Short form only — the full digest is in the probe output.
  gen_tag=""
  if [ "$kind" = danso ] && [ -n "$generation" ] && [ "$generation" != "-" ]; then
    gen_tag=", generation:$(printf '%s' "$generation" | cut -c1-12)"
  fi
  echo "OK $node ($runtime$prepared_tag$gen_tag$ok_note)"
}

# A degraded answer is re-asked once before it pages. The bridge's health
# snapshot turns degraded on a single missed Telegram getMe and its watchdog
# (60s interval, 10s timeout) clears it within ~70s, so a verdict read inside
# that window is a coin toss, not a signal: on 2026-09-29 a node paged DEGRADED
# five seconds into a one-minute Telegram blip and was healthy a minute later
# (#2047). Lost pid bookkeeping does not heal, so it still pages after the
# recheck, now with its reason attached.
#
# Degraded nodes are deferred and re-probed together after ONE wait measured
# from the first deferral, so a fleet-wide Telegram blip costs the sweep one
# delay rather than one per node (the doctor sweep runs under a 600s timeout).
# The recheck skips ccc-doctor: it only needs availability, and the first
# probe's doctor, boot-path and canonical evidence is still judged in full.
#   CCC_FLEET_DEGRADED_RECHECK_DELAY seconds to wait (default 75, capped at 300);
#                    0 re-probes immediately
#   CCC_FLEET_DEGRADED_RECHECK=0 disables the recheck (page on first answer)
RECHECK="${CCC_FLEET_DEGRADED_RECHECK:-1}"
RECHECK_DELAY="${CCC_FLEET_DEGRADED_RECHECK_DELAY:-75}"
case "$RECHECK_DELAY" in ''|*[!0-9]*) RECHECK_DELAY=75 ;; esac
[ "$RECHECK_DELAY" -le 300 ] || RECHECK_DELAY=300

# Memory degradation streaks (#2659), doctor sweep only. A degraded/error
# MEMORY answer fails its node once it has been seen on CCC_FLEET_MEMORY_CONFIRM
# consecutive sweeps (default 2, capped at 30), so a refresh caught mid-run
# does not page. The count lives in a small owner-only TSV
# (`node<TAB>count<TAB>last-epoch`, entries older than 7 days dropped),
# replaced atomically after the run. A streak file that cannot be used never
# makes the sweep quieter: it is said on stderr and degradation confirms on
# first sight, the same as CCC_FLEET_MEMORY_CONFIRM=1 (which keeps no file).
MEMORY_CONFIRM="${CCC_FLEET_MEMORY_CONFIRM:-2}"
case "$MEMORY_CONFIRM" in ''|*[!0-9]*|0) MEMORY_CONFIRM=2 ;; esac
[ "$MEMORY_CONFIRM" -le 30 ] || MEMORY_CONFIRM=30
MEMORY_STATE="${CCC_FLEET_MEMORY_STATE:-${HOME:-/root}/.claude/state/fleet-watch/memory-degraded.tsv}"
MEMORY_STATE_USABLE=0
declare -A mem_streak=() mem_seen=()
mem_now=$(date +%s)
if [ "${CCC_FLEET_DOCTOR:-0}" = 1 ] && [ "$MEMORY_CONFIRM" -gt 1 ]; then
  mem_dir=$(dirname "$MEMORY_STATE")
  if [ ! -L "$MEMORY_STATE" ] && (umask 077; mkdir -p "$mem_dir") 2>/dev/null \
      && [ -d "$mem_dir" ] && [ -w "$mem_dir" ] \
      && { [ ! -e "$MEMORY_STATE" ] || { [ -f "$MEMORY_STATE" ] && [ -O "$MEMORY_STATE" ] && [ -r "$MEMORY_STATE" ]; }; }; then
    MEMORY_STATE_USABLE=1
    if [ -f "$MEMORY_STATE" ]; then
      while IFS=$'\t' read -r m_node m_count m_seen; do
        case "$m_node" in ''|*[!A-Za-z0-9._@:-]*) continue ;; esac
        case "$m_count" in ''|*[!0-9]*|???????*) continue ;; esac
        case "$m_seen" in ''|*[!0-9]*|????????????*) continue ;; esac
        [ $((mem_now - m_seen)) -le 604800 ] || continue
        mem_streak[$m_node]=$m_count; mem_seen[$m_node]=$m_seen
      done < "$MEMORY_STATE"
    fi
  else
    echo "fleet-bridge-watch: memory streak state $MEMORY_STATE is unusable; confirming memory degradation on first sight" >&2
    MEMORY_CONFIRM=1
  fi
fi
save_memory_state() {
  [ "$MEMORY_STATE_USABLE" = 1 ] || return 0
  [ "${#mem_streak[@]}" -gt 0 ] || [ -e "$MEMORY_STATE" ] || return 0
  m_tmp="$MEMORY_STATE.tmp.$$"
  if ( umask 077
       for m_node in "${!mem_streak[@]}"; do
         printf '%s\t%s\t%s\n' "$m_node" "${mem_streak[$m_node]}" "${mem_seen[$m_node]}"
       done > "$m_tmp" ) 2>/dev/null && mv -f "$m_tmp" "$MEMORY_STATE" 2>/dev/null; then
    return 0
  fi
  rm -f "$m_tmp"
  # The next sweep would start from a stale count: say so in the report.
  echo "UNVERIFIED watcher memory-state=unwritable"; fail=1
}

declare -A deferred_out=()
deferred=""
first_deferred_at=""
for node in $NODES; do
  # A bounded run reports what it could not reach in time instead of
  # overrunning its schedule slot; one UNVERIFIED row is not a page in change
  # mode, which confirms it over several runs.
  if past_deadline; then
    echo "UNVERIFIED $node inspection=deadline-${DEADLINE}s"; fail=1; continue
  fi
  probe_node "$node" "${CCC_FLEET_DOCTOR:-0}"
  if [ "$RECHECK" != 0 ] && probe_complete \
      && [ "$(printf '%s\n' "$out" | sed -n 's/^AVAIL=//p' | head -1)" = degraded ]; then
    deferred_out[$node]=$out
    deferred="$deferred $node"
    [ -n "$first_deferred_at" ] || first_deferred_at=$SECONDS
    continue
  fi
  judge_node "$node"
done

if [ -n "$deferred" ]; then
  wait_left=$((RECHECK_DELAY - (SECONDS - first_deferred_at)))
  [ "$wait_left" -le 0 ] || sleep "$wait_left"
  for node in $deferred; do
    first=${deferred_out[$node]}
    first_reason=$(printf '%s\n' "$first" | sed -n 's/^AVAIL_REASON=//p' | head -1)
    if past_deadline; then
      out=$first probe_rc=0
      judge_node "$node" "" " recheck=deadline"
      continue
    fi
    probe_node "$node" 0
    if ! probe_complete; then
      # The recheck itself failed: keep the first answer, and say so.
      out=$first probe_rc=0
      judge_node "$node" "" " recheck=unverified"
      continue
    fi
    avail=$(printf '%s\n' "$out" | sed -n 's/^AVAIL=//p' | head -1)
    if [ "$avail" = yes ]; then
      # Healed. Judge the FIRST answer — it carries the doctor and boot-path
      # evidence the light recheck skipped — as available, and keep the blip
      # visible on the OK line.
      out=$(printf '%s\n' "$first" | sed 's/^AVAIL=degraded$/AVAIL=yes/')
      judge_node "$node" ", recovered-from:${first_reason:-unknown}"
    else
      # Still degraded (reason from the recheck), or worse: the recheck's
      # answer is the current truth.
      judge_node "$node" "" " rechecked=${RECHECK_DELAY}s"
    fi
  done
fi
save_memory_state
exit $fail
