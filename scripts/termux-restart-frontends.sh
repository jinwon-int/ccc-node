#!/usr/bin/env bash
# termux-restart-frontends.sh — self-update restart-cmd for Termux nodes that
# run BOTH frontends from the prepared generation behind
# ~/.ccc-node/bridge-current: the Telegram bridge (start.sh, idle-gated by its
# own restart controller) and the runit Matrix frontend (ccc-matrix-bridge,
# launched by run-matrix through the same pointer).
#
#   1. Restart Telegram through the pointer launcher — the node's
#      ~/.ccc-node/scripts/bridge-current.sh when present, else the repo's
#      scripts/termux-bridge-current.sh (CCC_TERMUX_LAUNCHER overrides) —
#      with --restart -d (verified by the bridge's own controller; its exit
#      status is this script's unless the Matrix step below fails). When the
#      LIVE Telegram process (~/.telegram_bot/health.json runtime_generation)
#      serves a different generation than the pointer, that generation is
#      armed as start.sh's one-shot recovery (--recovery-source/--recovery-
#      runtime). If start.sh then exits 7 (candidate failed, previous
#      generation verified restored) the pointer is moved BACK to the restored
#      generation and the failed target is recorded in
#      ~/.ccc-node/bridge-current.rolledback-<ts>, so pointer, serving process
#      and the Matrix step below agree (CCC_TERMUX_RECOVERY=0 disables).
#   2. Make the Matrix frontend follow bridge-current: restart it only when the
#      generation it is RUNNING differs from the pointer, idle-gated on
#      ~/.ccc-matrix/health.json workload.active_requests. If it stays busy
#      until the restart deadline, a detached follower keeps waiting (max 60
#      min) instead of killing a turn.
#   3. After a Matrix restart, PROVE the new process survives (ccc-node#2175,
#      DOC-3768 ④): the 2026-10-09 switches crash-looped Matrix
#      (`ModuleNotFoundError: aiohttp`, 30 s backoff) while this step reported
#      `matrix restarted: running=<gen> want=<gen>` — it compared the
#      generation name in the cmdline and never asked whether the process was
#      alive. Now the step waits for the bridge's own health.json to show a
#      process started at/after the restart, with the wanted generation under
#      runtime_generation.python_prefix, then holds for
#      CCC_MATRIX_SURVIVE_SECONDS (60) and requires: same pid the whole
#      window, `sv status` uptime >= window for that pid (runit resets it on
#      every crash), and service.state == available. Anything else → exit 3,
#      so self-update records the restart as failed and notifies instead of
#      `activated`. The pointer is NOT rolled back here (Telegram is serving the
#      same generation; that call is the operator's — the previous target is in
#      ~/.ccc-node/bridge-current.prev-<ts>).
#   4. 「한데」 frontend (#2526): when the runit service ccc-hande-bridge exists
#      (install-hande-bridge-termux.sh) — or the frontend list names `hande` —
#      steps 2–3 run again for it with its own health file (~/.ccc-hande/
#      health.json) and service name, after the Matrix step. Before this the
#      hande bridge kept serving the previous generation after every
#      self-update (one Termux node, 2026-10-28: two days on 192aef5 behind f43b29a).
#      A busy hande bridge gets its own detached follower (--hande-only).
#   5. Pointer rollback when nothing is left serving (#2935 B): when every
#      followed frontend (Matrix if enabled, hande if present) failed the
#      survival check (exit 3) AND no other frontend is serving — Telegram
#      retired or not alive, no frontend verified on the new generation — the
#      pointer goes back ONCE to the newest ~/.ccc-node/bridge-current.prev-*
#      target (it must exist and differ from the current one), the frontends
#      are restarted once more and judged with the same rule. The move is
#      recorded in ~/.ccc-node/bridge-current.autorollback-<ts>
#      (failed=<target> / restored=<target>); a pointer that an earlier
#      auto-rollback restored is never rolled back again, and a restored
#      generation that also fails is left as it is. The log gets
#      recovery=pointer-rollback-ok|pointer-rollback-failed|pointer-rollback-
#      skipped and stdout one `ccc-restart-outcome:` line for self-update; the
#      exit stays 3 either way, so self-update still records the update as not
#      activated and notifies. A live Telegram keeps today's behaviour
#      (operator decision). CCC_TERMUX_POINTER_ROLLBACK=0 disables. The 2026-11-
#      27 outage on two Termux nodes (5h20m, hande-only, left on a generation
#      that crashed at start) is the case this covers.
#   Telegram-retired nodes (#2342): when the operator-owned frontend list
#      (CCC_FRONTENDS, else ~/.claude/frontends — one name per line, `#`
#      comments) exists and does NOT name `telegram`, step 1 is skipped
#      entirely (no restart, no recovery arming) so a self-update never
#      revives a retired Telegram bridge; steps 2–3 run unchanged. No list at
#      all keeps the legacy behaviour (Telegram runs).
#   Matrix-retired nodes (Matrix → 「한데」 cut-over): the same list rule
#      applies to `matrix` — a declared list that does not name it skips the
#      Matrix step (no `sv restart`, no follower, no --verify judgement), so a
#      self-update never revives a stopped Matrix bridge (`sv restart` starts a
#      service that was `sv down`). The hande step still runs. No list at all
#      keeps the legacy behaviour (Matrix runs).
#
# Usage: termux-restart-frontends.sh            (default: both frontends)
#        termux-restart-frontends.sh --matrix-only [wait_seconds]
#        termux-restart-frontends.sh --hande-only [wait_seconds]
#        termux-restart-frontends.sh --verify [survive_seconds]   (read-only:
#            judge the CURRENT Matrix (and hande, when present) process with
#            the same rule; no restart)
#        termux-restart-frontends.sh --dry-run                    (read-only)
# Env:   CCC_TERMUX_CCC_NODE_DIR (~/.ccc-node), CCC_TERMUX_LAUNCHER (see 1.),
#        CCC_TERMUX_TELEGRAM_HEALTH (~/.telegram_bot/health.json),
#        CCC_TERMUX_RECOVERY (1), CCC_TERMUX_POINTER_ROLLBACK (1, see 5.), CCC_TERMUX_MATRIX_DIR
#        (~/.ccc-matrix), CCC_TERMUX_MATRIX_SERVICE (ccc-matrix-bridge),
#        CCC_TERMUX_HANDE_DIR (~/.ccc-hande), CCC_TERMUX_HANDE_SERVICE
#        (ccc-hande-bridge), SVDIR ($PREFIX/var/service), CCC_TERMUX_RESTART_LOG
#        (~/.claude/state/restart-frontends.log), CCC_MATRIX_SURVIVE_SECONDS
#        (60), CCC_MATRIX_START_SECONDS (90: budget for health.json to report
#        the new process), CCC_MATRIX_POLL_SECONDS (5), CCC_MATRIX_BUSY_POLL_SECONDS
#        (15), CCC_MATRIX_MIN_WINDOW_SECONDS (20), CCC_TERMUX_FOLLOWER_WAIT_SECONDS
#        (3600), CCC_BRIDGE_RESTART_DEADLINE_EPOCH (set by self-update; the Matrix
#        step keeps 30 s of it in reserve and truncates the survival window to
#        what is left, never below 20 s), CCC_FRONTENDS / CCC_FRONTENDS_FILE
#        (~/.claude/frontends; see "Telegram-retired nodes").
#        CCC_SELF_UPDATE_RESTART_DEFERRED_FILE (default
#        ~/.claude/state/self-update.restart-deferred; ccc-node#2626): when a busy
#        frontend is handed to a detached follower this file gets a line
#        `<epoch> pending <frontend> want=<gen> max_wait=<s>`, and the follower
#        appends `<epoch> done <frontend> rc=<n>` when it finishes. self-update
#        reads it after its own health wait so a hand-off is recorded as
#        "deferred" (verified on the next tick) instead of a failed restart.
# Exit:  0 ok (or a busy frontend → follower detached) · <telegram rc> when the
#        Telegram restart failed · 3 Matrix or hande did not come up / did not
#        survive the window on the wanted generation · 2 usage.
set -u

H="${HOME:?}"
CN="${CCC_TERMUX_CCC_NODE_DIR:-$H/.ccc-node}"
POINTER="$CN/bridge-current"
MDIR="${CCC_TERMUX_MATRIX_DIR:-$H/.ccc-matrix}"
HEALTH="$MDIR/health.json"
SVC="${CCC_TERMUX_MATRIX_SERVICE:-ccc-matrix-bridge}"
LABEL="matrix"   # log/report prefix of the frontend the follow functions act on
HANDE_DIR="${CCC_TERMUX_HANDE_DIR:-$H/.ccc-hande}"
HANDE_SVC="${CCC_TERMUX_HANDE_SERVICE:-ccc-hande-bridge}"
SVDIR_="${SVDIR:-${PREFIX:-/usr}/var/service}"
LOG="${CCC_TERMUX_RESTART_LOG:-$H/.claude/state/restart-frontends.log}"
TG_HEALTH="${CCC_TERMUX_TELEGRAM_HEALTH:-$H/.telegram_bot/health.json}"
SURVIVE="${CCC_MATRIX_SURVIVE_SECONDS:-60}"
START_WAIT="${CCC_MATRIX_START_SECONDS:-90}"
POLL="${CCC_MATRIX_POLL_SECONDS:-5}"
BUSY_POLL="${CCC_MATRIX_BUSY_POLL_SECONDS:-15}"
MIN_WINDOW="${CCC_MATRIX_MIN_WINDOW_SECONDS:-20}"
FOLLOWER_WAIT="${CCC_TERMUX_FOLLOWER_WAIT_SECONDS:-3600}"
DEFERRED_FILE="${CCC_SELF_UPDATE_RESTART_DEFERRED_FILE:-$H/.claude/state/self-update.restart-deferred}"
FRONTENDS_FILE="${CCC_FRONTENDS_FILE:-$H/.claude/frontends}"
POINTER_ROLLBACK="${CCC_TERMUX_POINTER_ROLLBACK:-1}"

# Operator-owned frontend list (#2342). Absent = legacy default: Telegram runs.
telegram_enabled() {
  local list
  if [ -n "${CCC_FRONTENDS:-}" ]; then
    list="$CCC_FRONTENDS"
  elif [ -f "$FRONTENDS_FILE" ]; then
    list="$(sed 's/#.*//' "$FRONTENDS_FILE" 2>/dev/null)"
  else
    return 0
  fi
  printf '%s\n' "$list" | tr -s ' \t,' '\n' | grep -qx telegram
}

# Same rule for Matrix (Matrix → 「한데」 cut-over). Absent list = legacy: Matrix runs.
matrix_enabled() {
  local list
  if [ -n "${CCC_FRONTENDS:-}" ]; then list="$CCC_FRONTENDS"
  elif [ -f "$FRONTENDS_FILE" ]; then list="$(sed 's/#.*//' "$FRONTENDS_FILE" 2>/dev/null)"
  else return 0; fi
  printf '%s\n' "$list" | tr -s ' \t,' '\n' | grep -qx matrix
}

# #2526: the hande frontend is followed when its runit service dir exists or the
# frontend list names it (either is how install-hande-bridge-termux.sh leaves a node).
hande_present() {
  [ -e "$SVDIR_/$HANDE_SVC" ] && return 0
  local list
  if [ -n "${CCC_FRONTENDS:-}" ]; then list="$CCC_FRONTENDS"
  elif [ -f "$FRONTENDS_FILE" ]; then list="$(sed 's/#.*//' "$FRONTENDS_FILE" 2>/dev/null)"
  else return 1; fi
  printf '%s\n' "$list" | tr -s ' \t,' '\n' | grep -qx hande
}
# as_hande <fn args...> — run a follow/verify function against the hande frontend
# (service, health file and log label swapped in, restored afterwards).
as_hande() {
  local _svc="$SVC" _mdir="$MDIR" _health="$HEALTH" _label="$LABEL" rc
  SVC="$HANDE_SVC"; MDIR="$HANDE_DIR"; HEALTH="$MDIR/health.json"; LABEL="hande"
  "$@"; rc=$?
  SVC="$_svc"; MDIR="$_mdir"; HEALTH="$_health"; LABEL="$_label"
  return "$rc"
}

now() { date +%s; }
# Hand-off ledger for self-update (#2626): one line per event, no JSON, no body.
note_deferred() { # <pending|done> <frontend> [k=v ...]
  mkdir -p "$(dirname "$DEFERRED_FILE")" 2>/dev/null || :
  printf '%s %s %s %s\n' "$(now)" "$1" "$2" "${*:3}" >> "$DEFERRED_FILE" 2>/dev/null || :
}
log() { mkdir -p "$(dirname "$LOG")" 2>/dev/null || :; printf '%s %s\n' "$(date -Is)" "$*" 2>/dev/null >> "$LOG" || :; }
want() { basename "$(readlink -f "$POINTER" 2>/dev/null)"; }

# health.json → "pid started_epoch state generation" ("-" for anything unknown).
# The bridge rewrites this file itself; a stale copy from a dead process is
# filtered by the pid liveness check in have()/survives().
health_fields() {
  python3 - "$HEALTH" <<'PY' 2>/dev/null || printf -- '- - - -\n'
import json, re, sys
from datetime import datetime
pid = started = state = gen = "-"
try:
    h = json.load(open(sys.argv[1], encoding="utf-8"))
    p = h.get("process") or {}
    if type(p.get("pid")) is int and p["pid"] > 1:
        pid = str(p["pid"])
    s = p.get("started_at")
    if isinstance(s, str):
        started = str(int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()))
    st = (h.get("service") or {}).get("state")
    if isinstance(st, str) and re.fullmatch(r"[a-z_-]{1,32}", st):
        state = st
    prefix = (h.get("runtime_generation") or {}).get("python_prefix")
    if isinstance(prefix, str):
        m = re.search(r"/preparations/([^/]+)/", prefix)
        if m:
            gen = m.group(1)
except Exception:
    pass
print(pid, started, state, gen)
PY
}
alive() { [ "${1:-}" != "-" ] && [ -n "${1:-}" ] && kill -0 "$1" 2>/dev/null; }
have() { # generation the LIVE Matrix process runs, or empty
  local pid started state gen
  read -r pid started state gen < <(health_fields)
  alive "$pid" && [ "$gen" != "-" ] && printf '%s' "$gen"
}
busy() {
  python3 -c 'import json,sys
try: h=json.load(open(sys.argv[1])); print(int((h.get("workload") or {}).get("active_requests") or 0))
except Exception: print(0)' "$HEALTH" 2>/dev/null || echo 0
}
sv_run() { # "pid uptime_seconds" of the supervised run process, or empty
  local line
  line="$(SVDIR="$SVDIR_" sv status "$SVC" 2>/dev/null | head -n 1)"
  line="${line%%;*}"   # cut before "; run: log: ..." — the log pid is not the bridge
  printf '%s' "$line" | sed -nE "s/^run: ${SVC}: \(pid ([0-9]+)\) ([0-9]+)s.*/\1 \2/p"
}

# survives <restart_epoch> <deadline_epoch|0> — judge the Matrix process that
# started at/after <restart_epoch>. Returns 0 only when it ran the wanted
# generation for the whole survival window.
survives() {
  local since="$1" deadline="${2:-0}" w pid started state gen t0 window spid sup
  w="$(want)"
  t0=$(now)
  # phase 1: the bridge must report a NEW process on the wanted generation
  while :; do
    read -r pid started state gen < <(health_fields)
    if [ "$started" != "-" ] && [ "$started" -ge $((since - 2)) ] && alive "$pid" && [ "$gen" = "$w" ]; then break; fi
    if [ $(( $(now) - t0 )) -ge "$START_WAIT" ]; then
      log "$LABEL NOT up after ${START_WAIT}s: health pid=${pid} started=${started} gen=${gen} want=${w} (since=${since})"
      return 3
    fi
    sleep "$POLL"
  done
  # phase 2: hold the window — same pid, runit uptime growing, no crash
  window="$SURVIVE"
  if [ "$deadline" -gt 0 ]; then
    local left=$(( deadline - $(now) ))
    if [ "$left" -lt "$window" ]; then
      window=$(( left < MIN_WINDOW ? MIN_WINDOW : left ))
      log "$LABEL survival window truncated to ${window}s by restart deadline"
    fi
  fi
  local end=$(( $(now) + window ))
  while [ "$(now)" -lt "$end" ]; do
    if ! alive "$pid"; then log "$LABEL pid $pid died inside the ${window}s window (gen=$w)"; return 3; fi
    read -r spid sup < <(sv_run)
    if [ -n "${spid:-}" ] && [ "$spid" != "$pid" ]; then log "$LABEL supervised pid changed $pid -> $spid inside the window (crash/restart, gen=$w)"; return 3; fi
    sleep "$POLL"
  done
  read -r spid sup < <(sv_run)
  read -r pid2 _ state gen2 < <(health_fields)
  if ! alive "$pid" || [ "$pid2" != "$pid" ] || [ "$gen2" != "$w" ]; then
    log "$LABEL changed at the end of the window: pid=$pid now=$pid2 gen=$gen2 want=$w"; return 3
  fi
  if [ -z "${spid:-}" ] || [ "$spid" != "$pid" ] || [ "${sup:-0}" -lt $(( window - POLL )) ]; then
    log "$LABEL sv status disagrees: run pid=${spid:--} uptime=${sup:--}s want pid=$pid uptime>=$((window - POLL))s (gen=$w)"; return 3
  fi
  if [ "$state" != "available" ]; then
    log "$LABEL service.state=$state after ${window}s (want available, gen=$w)"; return 3
  fi
  log "$LABEL verified: gen=$w pid=$pid uptime=${sup}s state=$state window=${window}s"
  return 0
}

launcher() { # the pointer launcher this node uses for the Telegram frontend
  if [ -n "${CCC_TERMUX_LAUNCHER:-}" ]; then printf '%s' "$CCC_TERMUX_LAUNCHER"; return; fi
  if [ -f "$CN/scripts/bridge-current.sh" ]; then printf '%s' "$CN/scripts/bridge-current.sh"; return; fi
  printf '%s' "$(cd "$(dirname "$0")" && pwd)/termux-bridge-current.sh"
}

# Telegram health.json → "pid source_dir runtime_dir" of the LIVE process
# ("-" for anything unknown). source_dir is the generation's source/bridge,
# runtime_dir its job dir (parent of python_prefix = <job>/runtime).
telegram_fields() {
  python3 - "$TG_HEALTH" <<'PY' 2>/dev/null || printf -- '- - -\n'
import json, os, sys
pid = src = job = "-"
try:
    h = json.load(open(sys.argv[1], encoding="utf-8"))
    p = h.get("process") or {}
    if type(p.get("pid")) is int and p["pid"] > 1:
        pid = str(p["pid"])
    rg = h.get("runtime_generation") or {}
    s = rg.get("source_dir"); pre = rg.get("python_prefix")
    if isinstance(s, str) and s.startswith("/") and " " not in s:
        src = s
    if isinstance(pre, str) and pre.startswith("/") and " " not in pre:
        job = os.path.dirname(pre.rstrip("/"))
except Exception:
    pass
print(pid, src, job)
PY
}

# arm_recovery → sets RECOVERY_GEN + RECOVERY_ARGS when the live Telegram
# process serves another (retained) generation than the pointer: that is the
# generation start.sh may fall back to once if the candidate fails.
RECOVERY_GEN=""; RECOVERY_ARGS=()
arm_recovery() {
  [ "${CCC_TERMUX_RECOVERY:-1}" = 1 ] || return 0
  local pid src job gen cur
  read -r pid src job < <(telegram_fields)
  alive "$pid" || return 0
  [ "$src" != "-" ] && [ "$job" != "-" ] || return 0
  gen="$(readlink -f "$src/../..")"; cur="$(readlink -f "$POINTER" 2>/dev/null)"
  [ -n "$gen" ] && [ -n "$cur" ] && [ "$gen" != "$cur" ] || return 0
  [ -f "$src/start.sh" ] && [ -x "$job/runtime/bin/python" ] || { log "recovery not armed: live generation $gen lacks start.sh or runtime"; return 0; }
  RECOVERY_GEN="$gen"; RECOVERY_ARGS=(--recovery-source "$src" --recovery-runtime "$job")
  log "recovery armed: candidate=$(basename "$cur") previous=$(basename "$gen")"
}

rollback_pointer() { # after start.sh exit 7: the previous generation is serving again
  local failed target ts
  failed="$(readlink "$POINTER" 2>/dev/null)"; ts="$(date +%Y%m%dT%H%M%S)"
  case "$RECOVERY_GEN" in "$CN"/*) target="${RECOVERY_GEN#"$CN"/}" ;; *) target="$RECOVERY_GEN" ;; esac
  printf '%s\n' "$failed" > "$CN/bridge-current.rolledback-$ts" 2>/dev/null || :
  if ln -sfn "$target" "$POINTER" && [ "$(readlink -f "$POINTER")" = "$RECOVERY_GEN" ]; then
    log "telegram candidate failed, previous generation restored by start.sh (rc=7): pointer rolled back $failed -> $target (failed target in bridge-current.rolledback-$ts)"
  else
    log "telegram candidate failed (rc=7) but the pointer could NOT be rolled back to $target — pointer=$(readlink "$POINTER" 2>/dev/null), operator decision"
  fi
}

# --- #2935 B: pointer rollback when nothing is left serving ------------------
# prev_target → the newest bridge-current.prev-* target as recorded (relative
# to $CN or absolute), or empty when there is none, it is gone, or it is the
# current target.
prev_target() {
  local rec t abs cur
  rec="$(compgen -G "$CN/bridge-current.prev-*" | sort -r | head -n 1)"
  [ -n "$rec" ] || return 0
  t="$(head -n 1 "$rec" 2>/dev/null)"
  [ -n "$t" ] || return 0
  case "$t" in /*) abs="$t" ;; *) abs="$CN/$t" ;; esac
  abs="$(readlink -e "$abs" 2>/dev/null)" || return 0
  [ -d "$abs" ] || return 0
  cur="$(readlink -e "$POINTER" 2>/dev/null)"
  [ "$abs" != "$cur" ] || return 0
  printf '%s' "$t"
}
# already_rolled_back → 0 when the current pointer is what the newest
# auto-rollback restored (a rolled-back pointer is never rolled back again).
already_rolled_back() {
  local rec
  rec="$(compgen -G "$CN/bridge-current.autorollback-*" | sort -r | head -n 1)"
  [ -n "$rec" ] && grep -qxF "restored=$(readlink "$POINTER" 2>/dev/null)" "$rec"
}
telegram_alive() { # an enabled Telegram frontend whose process is alive
  telegram_enabled || return 1
  local pid src job; read -r pid src job < <(telegram_fields); alive "$pid"
}
outcome_line() { # <recovery> <serving> — one line for self-update's record_restart_failure
  printf 'ccc-restart-outcome: {"schema":"ccc.restart-outcome.v1","candidate":"start-error","recovery":"%s","serving":"%s"}\n' "$1" "$2"
}
# pointer_rollback <failed frontends> → 0 restored generation verified · 1 not
pointer_rollback() {
  local failed target ts deadline mrc=0 hrc=0
  failed="$(readlink "$POINTER" 2>/dev/null)"
  if [ "$POINTER_ROLLBACK" != 1 ]; then
    log "recovery=pointer-rollback-skipped reason=disabled (CCC_TERMUX_POINTER_ROLLBACK=$POINTER_ROLLBACK) pointer=$failed failed=$1: operator decision"
    outcome_line pointer-rollback-skipped none; return 1
  fi
  if already_rolled_back; then
    log "recovery=pointer-rollback-skipped reason=already-rolled-back pointer=$failed failed=$1: the restored generation failed too — left as it is, operator decision"
    outcome_line pointer-rollback-skipped none; return 1
  fi
  target="$(prev_target)"
  if [ -z "$target" ]; then
    log "recovery=pointer-rollback-skipped reason=no-previous pointer=$failed failed=$1: no usable bridge-current.prev-* — operator decision"
    outcome_line pointer-rollback-skipped none; return 1
  fi
  ts="$(date +%Y%m%dT%H%M%S)"
  if ! { ln -sfn "$target" "$POINTER" && [ "$(readlink "$POINTER" 2>/dev/null)" = "$target" ]; }; then
    log "recovery=pointer-rollback-failed reason=repoint pointer=$(readlink "$POINTER" 2>/dev/null) target=$target: operator decision"
    outcome_line pointer-rollback-failed none; return 1
  fi
  printf 'failed=%s\nrestored=%s\n' "$failed" "$target" > "$CN/bridge-current.autorollback-$ts" 2>/dev/null || :
  log "pointer rolled back $failed -> $target: no frontend serving after the restart (failed=$1), record bridge-current.autorollback-$ts"
  deadline=$(( $(now) + START_WAIT + SURVIVE + 60 ))
  if matrix_enabled; then matrix_follow "$deadline"; mrc=$?; fi
  if hande_present; then as_hande matrix_follow "$deadline"; hrc=$?; fi
  if [ "$mrc" = 0 ] && [ "$hrc" = 0 ]; then
    log "recovery=pointer-rollback-ok restored=$target failed=$failed"
    outcome_line pointer-rollback-ok available; return 0
  fi
  log "recovery=pointer-rollback-failed restored=$target failed=$failed matrix_rc=$mrc hande_rc=$hrc: left on $target, operator decision"
  outcome_line pointer-rollback-failed none; return 1
}

matrix_follow() { # <until_epoch> → 0 ok · 2 busy until deadline · 3 unhealthy
  local w h restart_epoch rc; w="$(want)"; h="$(have)"
  if [ "$h" = "$w" ]; then log "$LABEL up to date ($h)"; return 0; fi
  while [ "$(busy)" != 0 ]; do
    [ "$(now)" -ge "$1" ] && { log "$LABEL busy until deadline (running=${h:-none} want=$w)"; return 2; }
    sleep "$BUSY_POLL"
  done
  restart_epoch=$(now)
  SVDIR="$SVDIR_" sv restart "$SVC" >> "$LOG" 2>&1
  log "$LABEL restart issued: running=${h:-none} want=$w"
  survives "$restart_epoch" "$1"; rc=$?
  [ "$rc" = 0 ] || log "$LABEL restarted but NOT healthy (rc=$rc): pointer unchanged, operator decision — previous target in $CN/bridge-current.prev-*"
  return "$rc"
}

verify_current() { # read-only judgement of the CURRENT process of $SVC/$HEALTH
  local pid started state gen rc
  read -r pid started state gen < <(health_fields)
  [ "$started" != "-" ] || { echo "$LABEL: no health.json / started_at" >&2; return 3; }
  survives "$started" 0; rc=$?
  tail -n 1 "$LOG"; return "$rc"
}
dry_run_line() { # one frontend's dry-run fields
  local w="$1" h spid sup; h="$(have)"
  read -r spid sup < <(sv_run)
  printf '%s_running=%s %s_busy=%s sv_pid=%s sv_uptime=%ss' "$LABEL" "${h:-none}" "$LABEL" "$(busy)" "${spid:--}" "${sup:--}"
  [ "$h" = "$w" ] && printf ' -> no-op' || printf ' -> would-restart-%s-then-verify' "$LABEL"
}

case "${1:-}" in
  --dry-run)
    w="$(want)"
    if matrix_enabled; then mline="$(dry_run_line "$w")"; else mline="matrix=retired"; fi
    line="bridge-current=$w $mline survive=${SURVIVE}s telegram=$(telegram_enabled && echo enabled || echo retired)"
    if hande_present; then line="$line | $(as_hande dry_run_line "$w")"; else line="$line | hande=absent"; fi
    pt="$(prev_target)"; line="$line | pointer_rollback=${pt:-none}"
    [ "$POINTER_ROLLBACK" = 1 ] || line="$line(disabled)"
    already_rolled_back && line="$line(already-rolled-back)"
    echo "$line"
    exit 0 ;;
  --verify)
    [ -z "${2:-}" ] || SURVIVE="$2"
    rc=0
    if matrix_enabled; then verify_current; rc=$?; else echo "matrix: retired (frontend list)"; fi
    if hande_present; then as_hande verify_current; hrc=$?; [ "$rc" = 0 ] && rc=$hrc; fi
    exit "$rc" ;;
  --matrix-only)
    # A follower detached before the list retired Matrix must not revive it.
    if ! matrix_enabled; then
      log "matrix retired on this node (frontend list has no matrix): follower skipped"
      note_deferred "done" matrix "rc=0 retired"; exit 0
    fi
    matrix_follow $(( $(now) + ${2:-3600} )); frc=$?; note_deferred "done" matrix "rc=$frc"; exit "$frc" ;;
  --hande-only) as_hande matrix_follow $(( $(now) + ${2:-3600} )); frc=$?; note_deferred "done" hande "rc=$frc"; exit "$frc" ;;
  "") ;;
  *) echo "termux-restart-frontends: unknown argument $1" >&2; exit 2 ;;
esac

if telegram_enabled; then
  arm_recovery
  bash "$(launcher)" --path "$H" --restart -d ${RECOVERY_ARGS[@]+"${RECOVERY_ARGS[@]}"}; rc=$?
  log "telegram restart rc=$rc${RECOVERY_GEN:+ (recovery armed to $(basename "$RECOVERY_GEN"))}"
  [ "$rc" = 7 ] && [ -n "$RECOVERY_GEN" ] && rollback_pointer
else
  rc=0
  log "telegram retired on this node (frontend list has no telegram): restart skipped"
fi
deadline_m=$(( ${CCC_BRIDGE_RESTART_DEADLINE_EPOCH:-$(( $(now) + 300 ))} - 30 ))
m=0
if matrix_enabled; then
  matrix_follow "$deadline_m"; m=$?
else
  log "matrix retired on this node (frontend list has no matrix): restart skipped"
fi
if [ "$m" = 2 ]; then
  note_deferred pending matrix "want=$(want) max_wait=$FOLLOWER_WAIT"
  ( nohup setsid bash "$0" --matrix-only "$FOLLOWER_WAIT" > /dev/null 2>&1 < /dev/null & )
  log "matrix follower detached (waits up to ${FOLLOWER_WAIT}s for idle)"
  m=0
fi
# #2526: the hande frontend follows bridge-current the same way (own health file,
# own service, own follower). A missing hande service is not an error.
hn=0
if hande_present; then
  as_hande matrix_follow "$deadline_m"; hn=$?
  if [ "$hn" = 2 ]; then
    note_deferred pending hande "want=$(want) max_wait=$FOLLOWER_WAIT"
    ( nohup setsid bash "$0" --hande-only "$FOLLOWER_WAIT" > /dev/null 2>&1 < /dev/null & )
    log "hande follower detached (waits up to ${FOLLOWER_WAIT}s for idle)"
    hn=0
  fi
fi
# #2935 B: every followed frontend failed and nothing else is serving → roll the
# pointer back once to the previous generation (see 5.). Exit stays 3.
if [ "$m" = 3 ] || [ "$hn" = 3 ]; then
  failed_fe=""; serving_fe=""
  if matrix_enabled; then [ "$m" = 3 ] && failed_fe="$failed_fe matrix" || serving_fe="$serving_fe matrix"; fi
  if hande_present; then [ "$hn" = 3 ] && failed_fe="$failed_fe hande" || serving_fe="$serving_fe hande"; fi
  telegram_alive && serving_fe="$serving_fe telegram"
  if [ -z "$serving_fe" ]; then
    pointer_rollback "${failed_fe# }" || :
  else
    log "recovery=none: failed=${failed_fe# } still serving=${serving_fe# } — pointer unchanged, operator decision"
  fi
fi
[ "$rc" != 0 ] && exit "$rc"
[ "$m" != 0 ] && exit "$m"
exit "$hn"
