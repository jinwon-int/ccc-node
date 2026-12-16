#!/usr/bin/env bash
# ccc-self-update — the PRE-APPROVED node maintenance procedure.
#
# Problem this solves: a fleet node needs to pick up ccc-node updates and
# restart its own services unattended, but service restarts are otherwise
# fresh-approval behavioral policy. This script IS the standing approval: a
# fixed, code-reviewed, audited procedure (mirroring the ccc-telegram-bridge
# restart carve-out rationale) that an agent may invoke as a whole. The blast
# radius stays operator-controlled because the ONLY services it will ever touch
# are the ones listed in an operator-owned allowlist file the agent must not
# write:
#   ~/.claude/self-update.services   ([user:|system:]unit per line, # comments)
#   ~/.claude/self-update.repo       (optional: absolute repo path override)
#   ~/.claude/self-update.restart-cmd (optional: one external restart command
#      for hosts where systemd cannot reach the bridge, e.g. Termux
#      `bridge/start.sh --path "$HOME" --restart -d`. Runs INSIDE this script's
#      audit/notify boundary so its failure can never be discarded the way the
#      hand-chained cron `... ; exit 0` discarded it on daegyo (#971).)
#   ~/.claude/self-update.prepare-cmd (optional: one runtime-preparation command
#       run after setup.sh and before any restart on a changed tick — #2207 ③;
#       env CCC_SELF_UPDATE_TARGET_SHA/PREVIOUS_SHA/REPO_DIR are passed to it.
#       When it moved `bridge/venv` (bridge-venv-generation.sh, #3069) and the
#       restart then fails with no bridge left serving, the venv is pointed
#       back once and the failed units restarted again — #3185, see "bridge
#       venv rollback" below; CCC_SELF_UPDATE_VENV_ROLLBACK=0 disables.)
#   ~/.claude/self-update.health-cmd  (optional: one runtime health probe, exit
#      0 = healthy. With both files present, an up-to-date tick that finds the
#      runtime DOWN attempts one recovery restart — so the second daily slot
#      can recover an updated-but-down node (#971).)
#   ~/.claude/self-update.serving-generation-cmd (optional: one read-only
#      command that prints existing bridge health JSON with the full frozen
#      startup identity. It is the only supported way to reconcile a pending
#      activation record on an unchanged tick; without it
#      the serving identity is unknown and stays pending (#1527).)
#   ~/.claude/self-update.notify (optional: `all` (default), `failures`,
#      `none`/`off` or `silent`. `failures` and `none` mute only the success
#      notices (update completed, pending activation reconciled); every failure,
#      stall, warning and incomplete activation is still pushed (#2589).
#      `silent` is the deliberate full mute and warns on every run. Each
#      suppressed notice logs `notify=suppressed`; the audit log and status are
#      unchanged. Env override: CCC_SELF_UPDATE_NOTIFY. Unknown values mean `all`.)
#   ~/.claude/self-update.no-reapply (optional: operator kill-switch; when this
#      file exists, installer-managed cron is never rewritten. Env override:
#      CCC_SELF_UPDATE_REAPPLY=0. Agent must not write the file.)
#   ~/.claude/self-update.native-supervisor-restart (optional: per-node opt-in,
#      #2791 — when this file exists, a stale Termux-native supervise loop of
#      this checkout is restarted via `restart-supervisor --if-idle`. Env
#      override: CCC_SELF_UPDATE_NATIVE_SUPERVISOR_RESTART (1 on, 0 off even
#      with the file). Agent must not write the file.)
#
# Procedure (run):
#   1. take a lock; resolve the repo (env > repo file > script location > ~/ccc-node)
#   2. preconditions: .git present, clean working tree, on the expected branch.
#      A wrong-branch stall self-recovers when the tree is clean (#1397 C:
#      unpushed history is pinned under refs/ccc-stray/ first); it stays
#      fail-closed on a dirty tree. Historically it recovered ONLY when fully
#      pushed (origin has it at the exact local SHA) and the tree is clean —
#      switching back then cannot lose anything (#1328). Every other
#      wrong-branch shape stays fail-closed and notifies.
#   3. git fetch, tip signature check (#1591), commit-provenance gate (every
#      incoming commit's GitHub author must be trusted or owner-approved), then
#      merge --ff-only (never rewrites local history)
#   4. if HEAD changed (or --force): snapshot Claude + Hermes managed artifacts
#      and the Codex GitHub policy config, run ./setup.sh, validate bridge
#      runtime config when its service is allowlisted, then verify repo SHA
#      and artifact rollback on failure
#   5. if any install record's gen stamp drifted: snapshot crontab, replay
#      the recorded argv, verify the new gen; on failure restore crontab and
#      abort (exit 12). Kill-switch: self-update.no-reapply or
#      CCC_SELF_UPDATE_REAPPLY=0. Only runs when HEAD changed (or --force).
#   5b. refresh installed A2A handler copies (/usr/local/sbin,
#      ~/a2a-broker-worker) that already exist and drifted from the checkout
#      (#2357; advisory — a failure warns but never aborts; no worker restart).
#      Also runs on every settled up-to-date tick (#1460: the first tick that
#      pulls a commit runs the previously installed script, so a node could
#      stay drifted until main changed again). Opt out: CCC_SELF_UPDATE_A2A_HANDLERS=0.
#   6. restart each allowlisted service, verify it is active again and that it
#      STAYS up for the stability window (#2742)
#   7. append a JSONL audit record and queue an owner Telegram notification
#      (spool only — this script never touches the bot token)
#
# Modes: run [--force] | status
# Env: CCC_SELF_UPDATE_REPO, CCC_SELF_UPDATE_BRANCH (default main),
#      CCC_SELF_UPDATE_AUTO_RECOVER (default 1; 0 restores the unconditional
#      wrong-branch fail-closed abort, #1328),
#      CCC_SELF_UPDATE_SYSTEMCTL (default systemctl; tests inject a fake),
#      CCC_SELF_UPDATE_BRIDGE_SETTINGS_CHECK (default 1; 0 skips the full bridge
#      settings load that gates restarts, #3015),
#      CCC_SELF_UPDATE_BRIDGE_PYTHON (default <repo>/bridge/venv/bin/python; the
#      interpreter that runs bridge/settings_load_check.py),
#      CCC_SELF_UPDATE_JOURNALCTL (default journalctl; tests inject a fake —
#      read only to name systemd's own reason for a failed restart, #2570),
#      CCC_SELF_UPDATE_RESTART_COMMAND_TIMEOUT_SECONDS (180, 720 on Termux;
#      integer 1..900. Termux: the #1868 owner decision gives the bridge a 180s
#      candidate window and a 360s recovery window after a candidate timeout;
#      720 = both plus stop/validation overhead and the 60s recovery margin),
#      CCC_SELF_UPDATE_RESTART_WAIT_SECONDS (60; separate health-probe budget),
#      The restart command receives CCC_BRIDGE_RESTART_DEADLINE_EPOCH (this
#      budget's end) so a bridge recovery attempt can size itself to fit
#      (#1868), and CCC_SELF_UPDATE_RESTART_DEFERRED_FILE (default
#      ~/.claude/state/self-update.restart-deferred, cleared before each run):
#      a command that hands a busy frontend to a detached follower appends
#      `<epoch> pending <frontend> …` there (and the follower `… done <frontend>
#      rc=<n>`); a health-timeout with such a line pending is recorded as
#      `external-restart-deferred` (exit 14), not as a failed restart (#2626). Bridge "available" windows are the bridge's own knobs
#      (CCC_BRIDGE_RESTART_READY_TIMEOUT / _RECOVERY_READY_TIMEOUT); put them
#      in the restart-cmd line when a slow device needs more than the default.
#      CCC_STATE_DIR, CCC_PUSH_SPOOL, CCC_NODE,
#      CCC_SELF_UPDATE_FLOCK (flock(1) probe for a foreign regular-file lock, #1945).
#      Pending-activation evaluation (#1527): CCC_SELF_UPDATE_SERVING_GENERATION_CMD
#      (env override for the operator's serving-generation probe file) and
#      CCC_SELF_UPDATE_SERVING_GEN_FILE (file-path override).
# Idle gate: before touching anything the run defers (exit 8) while the telegram
#      bridge is serving a request, so a restart cannot SIGTERM-kill an in-flight
#      `claude` child (exit 143) mid-task. Reads the bridge's health.json.
#      CCC_SELF_UPDATE_HEALTH_FILE (default ~/.telegram_bot/health.json),
#      CCC_SELF_UPDATE_MATRIX_HEALTH_FILE (default ~/.ccc-matrix/health.json;
#      consulted only when ccc-matrix-bridge is in the services allowlist),
#      CCC_SELF_UPDATE_HEALTH_FRESH_SECONDS (90), CCC_SELF_UPDATE_BUSY_MAX_SECONDS
#      (1800 — never defer a task older than this), CCC_SELF_UPDATE_MAX_DEFER_SECONDS
#      (3600 — cap total deferral so continuous load can't starve updates),
#      CCC_SELF_UPDATE_MIN_DEFER_TICKS (2; 0..20 — the cap may force a busy run
#      only after this many deferred ticks, #2742: ticks are an hour or more
#      apart, so a cap in seconds alone meant "defer once" — the second busy
#      tick always proceeded and killed whatever turn was running; 0 = seconds
#      only, the previous behaviour).
#      Fail-open (missing/unreadable/stale health → proceed); --force bypasses.
#      It also defers while an allowlisted A2A worker unit (a2a-*worker*) runs
#      a task — its cgroup holds a handler child besides the worker (#2138);
#      CCC_SELF_UPDATE_CGROUP_ROOT (/sys/fs/cgroup). Same caps and --force.
#      Pre-restart recheck (#2667): the gate above runs once, before fetch, and
#      a changed tick then spends seconds to minutes in setup/reapply/prepare. A
#      turn admitted in that window was SIGTERM-killed by the restart (a fleet node
#      2026-11-04: gate ok 17:51:44, hande turn 17:51:50, restart 17:51:57 →
#      worker_gone). So the same gate runs again right before the first
#      restart. Bridges publish workload every 10 s, so when a gated health
#      file exists the recheck first waits one reporting interval,
#      CCC_SELF_UPDATE_PRE_RESTART_SETTLE_SECONDS (11; 0..60, 0 = off). Busy →
#      nothing is restarted (the previous generation keeps serving), the
#      activation record gets outcome `restart-deferred-busy` and the run exits
#      8. The next tick sees HEAD == installed marker but that record, and
#      resumes like an install drift (re-deploy + restart) instead of reporting
#      up-to-date. The deferral cap counts from the record's started_at, so a
#      frontend that is busy at every recheck cannot starve the activation;
#      CCC_SELF_UPDATE_MIN_DEFER_TICKS applies here too, counted per target.
# Lock lease (#2742): the lock directory is stale 30 minutes after its mtime,
#      but a prepare command may run for up to two hours and nothing refreshed
#      the mtime, so the next tick could take the lock of a run that was still
#      alive. Before a bounded long step the holder moves the directory's mtime
#      to now + that step's budget (capped at 7200 s) and back to now when the
#      step ends; stage boundaries refresh it. A run that dies mid-step is
#      still recovered: the lock goes stale 30 minutes after the lease ends.
# Stability window (#2742): `restart` rc 0 plus one `is-active` only proves the
#      unit forked — a Type=simple/Restart=always bridge that dies two seconds
#      into start-up (import or config error) is "active" at that instant, so
#      the run cleared the pending record and announced completion while
#      systemd looped `activating (auto-restart)`. Each restarted unit is
#      therefore watched for CCC_SELF_UPDATE_RESTART_STABLE_SECONDS (15; 0..120,
#      0 = off): it must stay active, and systemd must not have started it
#      again (NRestarts and ActiveEnterTimestampMonotonic unchanged). A unit
#      that fails the window is a restart failure (exit 7, pending record and
#      recovery snapshot kept, audit entry carries "unstable":true); it is not
#      restarted a second time.
# Exit: 0 = up-to-date or updated cleanly; 7 = a restart (allowlisted service
#      or external restart-cmd) or a recovery attempt failed; 8 = deferred
#      (bridge busy, or — #1961, uncapped and not bypassed by --force — a
#      linked worktree lies INSIDE the managed checkout or its
#      .claude/worktrees is non-empty; external worktrees never defer);
#      11 = degraded (code updated but nothing restarted and no
#      restart-cmd configured); 12 = installer re-apply failed (crontab was
#      restored); 15 = prepare-cmd failed (#2207): the
#      runtime-preparation command (self-update.prepare-cmd, e.g. a Termux
#      prepared-generation build) exited non-zero or hit
#      CCC_SELF_UPDATE_PREPARE_COMMAND_TIMEOUT_SECONDS (3600, max 7200;
#      without it the budget is raised to the operator file's
#      CCC_TERMUX_PREPARE_TIMEOUT + 300 s, #2487) —
#      nothing was restarted, the previous generation keeps serving;
#      14 = activation incomplete (#1527): the installed generation
#      was never verified active — a pending-activation record exists (or its
#      bookkeeping failed) and the tick refuses to report convergence from
#      health alone, or (#2142) an external restart came back serving a
#      generation other than the installed target, or (#2626) the restart
#      command handed a busy frontend to a detached follower (outcome
#      `external-restart-deferred`, verified on the next tick), or the commit-provenance
#      gate refused (untrusted incoming author under enforce, or an author
#      lookup that could not complete under ON_ERROR=hold — nothing merged);
#      other non-zero = aborted
#      (reason logged).
# Audit records keep `result` unchanged; an external restart failure adds
#      `failure_kind` (timeout | start-error | stop-failed | rejected |
#      command-timeout | health-timeout | command-failed | ...) and a
#      `restart_outcome` object (candidate/recovery kinds, exit codes, windows,
#      and whether a bridge is still serving: available | alive | dead) (#1868).
set -uo pipefail

# A launcher that does not inherit the shell environment (systemd-run without
# --property=Environment=HOME=…, some supervisors) hands us no HOME. Every path
# default below and every installer re-applied by this script assumes one and
# dies under `set -u` otherwise (#2275: install-nunchi.sh line 149 on a fleet node,
# 2026-10-12). Derive it from the shell's own tilde fallback (bash consults the
# passwd entry when HOME is unset; Termux has no getent) and export it so the
# children inherit the same value. Never override a HOME the caller did set.
if [ -z "${HOME:-}" ]; then
  _ccc_home="$(printf '%s' ~)"
  [ -n "$_ccc_home" ] && [ "$_ccc_home" != "~" ] || _ccc_home=/root
  export HOME="$_ccc_home"
  unset _ccc_home
fi

CLAUDE_DIR="${CCC_CLAUDE_DIR:-${HOME:-/root}/.claude}"
HERMES_ROOT="${CCC_HERMES_DIR:-${HOME:-/root}/.hermes}"
CODEX_DIR="${CODEX_HOME:-${HOME:-/root}/.codex}"
STATE_DIR="${CCC_STATE_DIR:-$CLAUDE_DIR/state}"
LOG="$STATE_DIR/self-update.log"
LOCK="$STATE_DIR/self-update.lock"
SPOOL="${CCC_PUSH_SPOOL:-$STATE_DIR/telegram-spool}"
SERVICES_FILE="${CCC_SELF_UPDATE_SERVICES:-$CLAUDE_DIR/self-update.services}"
REPO_FILE="$CLAUDE_DIR/self-update.repo"
RESTART_CMD_FILE="${CCC_SELF_UPDATE_RESTART_CMD_FILE:-$CLAUDE_DIR/self-update.restart-cmd}"
HEALTH_CMD_FILE="${CCC_SELF_UPDATE_HEALTH_CMD_FILE:-$CLAUDE_DIR/self-update.health-cmd}"
# Optional runtime-preparation command (#2207 ③, Termux prepared generations):
# runs after setup.sh and BEFORE any restart on a changed tick, bounded by its
# own budget (builds take minutes; a full native build up to ~1 h). A failure
# skips every restart so the old generation keeps serving, records a
# `prepare-failed` pending activation and exits 15. Ships with
# scripts/termux-prepare-generation.sh as the Termux implementation.
# Budget precedence (#2487): explicit CCC_SELF_UPDATE_PREPARE_COMMAND_TIMEOUT_SECONDS
# > the operator-owned per-node termux-prepare.env (its CCC_TERMUX_PREPARE_TIMEOUT
# + 300 s, when that exceeds the default; the same file termux-prepare-generation.sh
# reads, see ccc_termux_prepare_read_env_file in lib/harness-paths.sh) > 3600 s.
PREPARE_CMD_FILE="${CCC_SELF_UPDATE_PREPARE_CMD_FILE:-$CLAUDE_DIR/self-update.prepare-cmd}"
PREPARE_COMMAND_TIMEOUT_DEFAULT=3600
PREPARE_COMMAND_TIMEOUT_SECONDS="${CCC_SELF_UPDATE_PREPARE_COMMAND_TIMEOUT_SECONDS:-$PREPARE_COMMAND_TIMEOUT_DEFAULT}"
PREPARE_BUDGET_SOURCE=default
[ -n "${CCC_SELF_UPDATE_PREPARE_COMMAND_TIMEOUT_SECONDS:-}" ] && PREPARE_BUDGET_SOURCE="env"
PREPARE_BUDGET_NOTE=""
PREPARE_BUDGET_WARNINGS=()
RESTART_WAIT_SECONDS="${CCC_SELF_UPDATE_RESTART_WAIT_SECONDS:-60}"
RESTART_STABLE_SECONDS="${CCC_SELF_UPDATE_RESTART_STABLE_SECONDS:-15}"
# Hand-off ledger written by the external restart command (#2626): a busy
# frontend it could not restart inside the budget is left to a detached
# follower, and that is a deferral, not a failure. Cleared before each run.
RESTART_DEFERRED_FILE="${CCC_SELF_UPDATE_RESTART_DEFERRED_FILE:-$STATE_DIR/self-update.restart-deferred}"
RESTART_DEFERRED_SUMMARY=""
RESTART_COMMAND_TIMEOUT_DEFAULT=180
if [ -n "${TERMUX_VERSION:-}" ] || [[ "${PREFIX:-}" == *"/com.termux/"* ]]; then
  RESTART_COMMAND_TIMEOUT_DEFAULT=720
fi
RESTART_COMMAND_TIMEOUT_SECONDS="${CCC_SELF_UPDATE_RESTART_COMMAND_TIMEOUT_SECONDS-$RESTART_COMMAND_TIMEOUT_DEFAULT}"
BRANCH="${CCC_SELF_UPDATE_BRANCH:-main}"
SYSTEMCTL="${CCC_SELF_UPDATE_SYSTEMCTL:-systemctl}"
JOURNALCTL="${CCC_SELF_UPDATE_JOURNALCTL:-journalctl}"

# Commit-signature verification of the incoming tip (#1591).
#   warn    — verify and report, but still apply (rollout default)
#   enforce — verify and refuse to merge an unverified tip (fail-closed)
#   off     — skip verification entirely (escape hatch)
# The default is deliberately `warn` for the first fleet rollout: this script is
# itself delivered by the mechanism it gates, so an enforce-by-default landing
# would strand every node that cannot verify on the very commit that would fix
# it. Flipping the default to `enforce` is a separate, evidence-gated change.
SIGNATURE_MODE="${CCC_SELF_UPDATE_SIGNATURE_MODE:-warn}"
SIGNATURE_KEYRING="${CCC_SELF_UPDATE_SIGNATURE_KEYRING:-}"

# Commit-provenance gate: WHO authored the incoming commits.
#   enforce — refuse to merge while any incoming commit's GitHub author is not
#             trusted (default; unknown values also mean enforce)
#   warn    — report untrusted authors, but still apply
#   off     — skip the lookup entirely (escape hatch)
# The signature gate above cannot stop a merged external PR: GitHub signs its
# own squash/merge-queue commits, so a PR from an unaffiliated account that gets
# merged (a benign one did, jinwon-int/a2a-nexus#2428) is "verified" and would
# run as root on every node via setup.sh within one daily tick. This gate asks
# GitHub who authored each incoming commit instead.
# Trust inputs come ONLY from this already-installed script and node-local files,
# never from the incoming checkout (that would let the change vouch for itself):
#   built-in list below, REPLACED (not merged) by the trusted-authors file when
#   it exists (one login per line, `#` comments); owner-approved exceptions are
#   full 40-hex SHAs, one per line, in the approved-commits file.
# A lookup that cannot complete (no gh/jq, API failure, non-GitHub remote,
# truncated compare, malformed JSON) is governed by ON_ERROR: `hold` (enforce
# default: exit 14, alert after FAIL_ALERT_AFTER consecutive ticks) or
# `proceed`. Under `warn` an unset ON_ERROR defaults to `proceed`, so warn never
# blocks a node.
PROVENANCE_MODE="${CCC_SELF_UPDATE_PROVENANCE_MODE:-enforce}"
case "$PROVENANCE_MODE" in enforce|warn|off) ;; *) PROVENANCE_MODE=enforce ;; esac
if [ "$PROVENANCE_MODE" = warn ]; then PROVENANCE_ON_ERROR_DEFAULT=proceed; else PROVENANCE_ON_ERROR_DEFAULT=hold; fi
PROVENANCE_ON_ERROR="${CCC_SELF_UPDATE_PROVENANCE_ON_ERROR:-$PROVENANCE_ON_ERROR_DEFAULT}"
case "$PROVENANCE_ON_ERROR" in hold|proceed) ;; *) PROVENANCE_ON_ERROR=hold ;; esac
PROVENANCE_TRUSTED_DEFAULT="jinon86 seoseo-ai dependabot[bot] jinwon-deps-bot[bot] github-actions[bot]"
PROVENANCE_TRUSTED_FILE="${CCC_SELF_UPDATE_TRUSTED_AUTHORS_FILE:-${HOME:-/root}/.ccc-node/self-update-trusted-authors}"
PROVENANCE_APPROVED_FILE="${CCC_SELF_UPDATE_APPROVED_COMMITS_FILE:-$STATE_DIR/self-update-approved-external-commits}"
PROVENANCE_FAIL_FILE="$STATE_DIR/self-update.provenance-failures"
PROVENANCE_FAIL_ALERT_AFTER="${CCC_SELF_UPDATE_PROVENANCE_FAIL_ALERT_AFTER:-2}"
case "$PROVENANCE_FAIL_ALERT_AFTER" in ''|*[!0-9]*) PROVENANCE_FAIL_ALERT_AFTER=2 ;; esac
PROVENANCE_API_TIMEOUT_SECONDS=60

SELF_UPDATE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd)"
HARNESS_PATHS_LIB="$SELF_UPDATE_DIR/lib/harness-paths.sh"
if [ ! -r "$HARNESS_PATHS_LIB" ]; then
  printf '%s\n' "self-update: shared harness path library is missing: $HARNESS_PATHS_LIB" >&2
  exit 4
fi
# shellcheck source=/dev/null
. "$HARNESS_PATHS_LIB"

ccc_validate_self_update_roots "$CLAUDE_DIR" "$HERMES_ROOT" "$STATE_DIR" || exit 4
mkdir -p "$STATE_DIR" 2>/dev/null
INSTALL_SNAPSHOT_DIR=""
CLAUDE_SNAPSHOT=""
CODEX_SNAPSHOT=""
KEEP_INSTALL_SNAPSHOT=0

ts() { date -u +%Y-%m-%dT%H:%M:%SZ; }
log() { printf '%s %s\n' "$(ts)" "$*" 2>/dev/null >> "$LOG" || :; }
say() { printf '%s\n' "$*"; }

# Operator file → prepare budget (#2487). Never fatal: a missing helper or a
# bad file leaves the default; the warnings are reported by `status` and at
# `prepare begin`.
if [ "$PREPARE_BUDGET_SOURCE" = default ] && declare -F ccc_termux_prepare_read_env_file >/dev/null; then
  ccc_termux_prepare_read_env_file
  PREPARE_BUDGET_WARNINGS=("${CCC_TERMUX_PREPARE_FILE_WARNINGS[@]}")
  if [ -n "$CCC_TERMUX_PREPARE_FILE_TIMEOUT" ]; then
    PREPARE_BUDGET_NOTE="termux_prepare_timeout=${CCC_TERMUX_PREPARE_FILE_TIMEOUT}s"
    _need=$((CCC_TERMUX_PREPARE_FILE_TIMEOUT + CCC_TERMUX_PREPARE_BUDGET_MARGIN))
    if [ "$_need" -gt "$PREPARE_COMMAND_TIMEOUT_SECONDS" ]; then
      PREPARE_COMMAND_TIMEOUT_SECONDS="$_need"; PREPARE_BUDGET_SOURCE="file"
    fi
    unset _need
  fi
fi

# --- lock inspection (#1945) --------------------------------------------------
# The lock contract is a DIRECTORY created with mkdir. An external serializer
# that instead opens the same path with O_CREAT + flock leaves a regular FILE
# behind, and every later mkdir fails with EEXIST forever — on 2026-09-22 that
# silently stalled self-update on 11 fleet nodes (no log line, status said
# "free", and the rmdir-only stale branch could never clear it).
LOCK_FLOCK_CMD="${CCC_SELF_UPDATE_FLOCK:-flock}"

lock_kind() { # -> absent | dir | foreign-file | other
  if [ -L "$LOCK" ]; then echo other
  elif [ -d "$LOCK" ]; then echo dir
  elif [ -f "$LOCK" ]; then echo foreign-file
  elif [ -e "$LOCK" ]; then echo other
  else echo absent
  fi
}

# True when a regular-file lock is provably abandoned. With flock(1) available
# the file is stale only if a non-blocking flock succeeds (nobody holds it);
# conflict or any error is treated as held (fail-closed). Without flock(1) fall
# back to the same 30-minute mtime rule the directory lock uses.
foreign_lock_stale() {
  if command -v "$LOCK_FLOCK_CMD" >/dev/null 2>&1; then
    "$LOCK_FLOCK_CMD" -n -E 75 "$LOCK" true 2>/dev/null
    return $?
  fi
  [ -n "$(find "$LOCK" -maxdepth 0 -mmin +30 2>/dev/null)" ]
}

lock_status() {
  case "$(lock_kind)" in
    dir) echo HELD ;;
    foreign-file)
      if foreign_lock_stale; then echo "FOREIGN-FILE (stale; next run removes it)"
      else echo "FOREIGN-FILE (held by another process)"; fi ;;
    other) echo "BLOCKED (unexpected file type at $LOCK)" ;;
    *) echo free ;;
  esac
}

acquire_lock() {
  mkdir "$LOCK" 2>/dev/null && return 0
  local kind
  kind="$(lock_kind)"
  case "$kind" in
    dir)
      # Stale after 30 minutes.
      if [ -n "$(find "$LOCK" -maxdepth 0 -mmin +30 2>/dev/null)" ]; then
        rmdir "$LOCK" 2>/dev/null
        mkdir "$LOCK" 2>/dev/null && return 0
      fi
      ;;
    foreign-file)
      if foreign_lock_stale; then
        log "lock foreign-file stale; removing mtime=$(date -u -r "$LOCK" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo '?') size=$(wc -c < "$LOCK" 2>/dev/null | tr -d ' ')"
        rm -f -- "$LOCK" 2>/dev/null && mkdir "$LOCK" 2>/dev/null && return 0
      fi
      ;;
  esac
  log "abort reason=lock-held kind=$kind"
  say "self-update: lock held ($kind); aborting" >&2
  return 1
}

# Lock lease (#2742) — see the header paragraph. Only the holder calls this,
# after acquire_lock. A future mtime is "not older than 30 minutes" to the
# stale test above until 30 minutes after it has passed. Fail-open: a lease
# that cannot be written leaves the previous mtime, i.e. the old behaviour.
LOCK_LEASE_MAX_SECONDS=7200
lock_lease() { # [seconds-from-now, default 0 = refresh]
  local extra="${1:-0}"
  case "$extra" in ''|*[!0-9]*) extra=0 ;; esac
  [ "$extra" -le "$LOCK_LEASE_MAX_SECONDS" ] || extra="$LOCK_LEASE_MAX_SECONDS"
  [ -d "$LOCK" ] && [ ! -L "$LOCK" ] || return 0
  python3 -c 'import os, sys, time
t = time.time() + int(sys.argv[2])
os.utime(sys.argv[1], (t, t))' "$LOCK" "$extra" 2>/dev/null \
    || log "warn lock lease not written seconds=$extra"
  return 0
}

resolve_repo() {
  if [ -n "${CCC_SELF_UPDATE_REPO:-}" ]; then printf '%s' "$CCC_SELF_UPDATE_REPO"; return; fi
  if [ -f "$REPO_FILE" ]; then head -1 "$REPO_FILE" | tr -d '[:space:]'; return; fi
  local here
  here="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd)"
  case "$here" in
    */scripts) printf '%s' "${here%/scripts}"; return ;;
  esac
  printf '%s' "${HOME:-/root}/ccc-node"
}

# Notify modes (#2182, #2589) — env CCC_SELF_UPDATE_NOTIFY, else operator file:
#   all      (default; unknown values too) push every notice
#   failures push alerts only; success notices are logged as suppressed
#   none|off same as `failures`. The opt-out meant "no update notices in this
#            channel"; silently dropping failures was the harm (#2589: five
#            consecutive prepare-failed rc=3 ticks reached nobody)
#   silent   deliberate full mute: alerts are suppressed too (logged), and
#            every run logs + prints a warning so the mute is never forgotten
# The class is decided by the call site, never by message text: notify()
# defaults to `alert`; only the two pure success notices pass `info`.
notify_mode() {
  local m="${CCC_SELF_UPDATE_NOTIFY:-}"
  [ -n "$m" ] || m="$(read_operator_cmd "$CLAUDE_DIR/self-update.notify" 2>/dev/null || true)"
  case "$m" in
    none|off) printf none ;;
    failures) printf failures ;;
    silent) printf silent ;;
    *) printf all ;;
  esac
}

notify_mode_describe() { # <mode> — one line for `status` and the silent warning
  case "$1" in
    all) printf 'all (every notice pushed)' ;;
    failures|none) printf '%s (success notices muted; failures and incomplete activations still pushed)' "$1" ;;
    silent) printf 'silent (FULL MUTE: failures and incomplete activations are NOT pushed, only logged)' ;;
  esac
}

warn_if_notify_silent() { # once per run, after the lock
  [ "$(notify_mode)" = silent ] || return 0
  log "notify=warning mode=silent reason=operator-notify-silent detail=failure-and-activation-incomplete-alerts-not-pushed"
  say "self-update: warning — notify mode is 'silent': failure and activation-incomplete alerts are NOT pushed, only logged. Use 'none' or 'failures' to mute success notices only." >&2
}

# Fleet identity for the spool record's `node` (#2589). Same order the other
# fleet scripts use (load-memory.sh, statusline.sh, install-skill-*-cron.sh):
# CCC_NODE, then $STATE_DIR/node.txt (seeded once by setup.sh, #2541), then
# `hostname -s`. `localhost` is never an identity — Termux reports it, so every
# Termux node used to arrive as node "localhost" — and neither is an empty
# value; with no real source the record says `unknown-node` and the run warns.
NOTIFY_NODE=""
node_identity_usable() { # <candidate>
  case "${1,,}" in ''|localhost|localhost.*) return 1 ;; esac
  return 0
}
resolve_notify_node() { # sets NOTIFY_NODE (resolved once per run)
  [ -n "$NOTIFY_NODE" ] && return 0
  local v host
  v="$(printf '%s' "${CCC_NODE:-}" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  if node_identity_usable "$v"; then NOTIFY_NODE="$v"; return 0; fi
  v="$(head -n1 "$STATE_DIR/node.txt" 2>/dev/null | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  if node_identity_usable "$v"; then NOTIFY_NODE="$v"; return 0; fi
  host="$(hostname -s 2>/dev/null | head -n1 | tr -d '[:space:]')" || host=""
  if node_identity_usable "$host"; then NOTIFY_NODE="$host"; return 0; fi
  NOTIFY_NODE="unknown-node"
  log "notify node=unknown-node reason=no-node-identity hostname=${host:-empty} hint=set-CCC_NODE-or-$STATE_DIR/node.txt"
  say "self-update: warning — no node identity (CCC_NODE unset, $STATE_DIR/node.txt missing/empty, hostname '${host:-}'); notices say node=unknown-node. Write the fleet node name to $STATE_DIR/node.txt." >&2
}

notify() { # <text> <dedup-suffix> [class: alert (default) | info]
  local class="${3:-alert}" mode
  mode="$(notify_mode)"
  case "$mode:$class" in
    failures:info|none:info|silent:*)
      # Operator opted this node out of these pushes (e.g. a node whose
      # channel must stay quiet). The decision is still auditable here.
      log "notify=suppressed reason=operator-notify-$mode dedup=SelfUpdate:$2 class=$class"
      return 0
      ;;
    failures:alert|none:alert)
      log "notify=pushed mode=$mode class=alert dedup=SelfUpdate:$2"
      ;;
  esac
  mkdir -p "$SPOOL" 2>/dev/null || return 0
  local node now fname
  resolve_notify_node
  node="$NOTIFY_NODE"
  now="$(ts)"
  # $RANDOM in the name: one run can legitimately emit TWO notifies (e.g. the
  # #1328 wrong-branch recovery notice followed by the completion notice), and
  # a second-resolution timestamp + pid alone made the second file silently
  # overwrite the first.
  fname="$SPOOL/$(printf '%s' "$now" | tr ':' '-')-SelfUpdate-$$_$RANDOM.json"
  jq -nc --arg ts "$now" --arg node "$node" --arg text "$1" --arg d "$2" \
    '{ts:$ts, event:"SelfUpdate", node:$node, text:$text, dedup:("SelfUpdate:"+$d)}' \
    > "$fname" 2>/dev/null || rm -f "$fname" 2>/dev/null
}

audit() { # <result> <old> <new> <changed> <setup_ok> <services-json> [extra-object-json]
  # The optional extra object only ADDS keys (e.g. failure_kind, #1868); the
  # base fields always win so existing consumers of `result` keep working.
  local extra="${7:-}"
  [ -n "$extra" ] || extra='{}'
  jq -nc --arg ts "$(ts)" --arg result "$1" --arg old "$2" --arg new "$3" \
    --argjson changed "$4" --argjson setup_ok "$5" --argjson services "$6" \
    --argjson extra "$extra" \
    '(if ($extra|type) == "object" then $extra else {} end)
     + {ts:$ts, result:$result, old:$old, new:$new, changed:$changed, setup_ok:$setup_ok, services:$services}' \
    2>/dev/null >> "$LOG" || :
}

read_operator_cmd() { # <file> — first non-comment, non-blank line (operator-owned)
  [ -f "$1" ] || return 1
  local line
  while IFS= read -r line; do
    line="${line%%#*}"
    line="$(printf '%s' "$line" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
    [ -n "$line" ] && { printf '%s' "$line"; return 0; }
  done < "$1"
  return 1
}

resolve_restart_cmd() {
  if [ -n "${CCC_SELF_UPDATE_RESTART_CMD:-}" ]; then printf '%s' "$CCC_SELF_UPDATE_RESTART_CMD"; return 0; fi
  read_operator_cmd "$RESTART_CMD_FILE"
}

resolve_health_cmd() {
  if [ -n "${CCC_SELF_UPDATE_HEALTH_CMD:-}" ]; then printf '%s' "$CCC_SELF_UPDATE_HEALTH_CMD"; return 0; fi
  read_operator_cmd "$HEALTH_CMD_FILE"
}

resolve_prepare_cmd() {
  if [ -n "${CCC_SELF_UPDATE_PREPARE_CMD:-}" ]; then printf '%s' "$CCC_SELF_UPDATE_PREPARE_CMD"; return 0; fi
  read_operator_cmd "$PREPARE_CMD_FILE"
}

# --- pending-activation evidence (#1527) --------------------------------------
# The installed-SHA marker commits the INSTALLED generation before restarts, so
# a failed activation (e.g. a restart-cmd exiting 6 while the OLD runtime keeps
# serving healthy) used to let the next unchanged tick report convergence from
# "marker == HEAD" plus a passing health probe alone. The small pending-
# activation record below persists the attempt (target generation, outcome,
# bounded evidence) and is cleared ONLY on verified activation: every
# allowlisted restart came back active, an external/recovery restart succeeded
# with its health probe, or the operator-provided serving-generation probe
# supplies existing health JSON with the full frozen startup identity.
# Health alone or a live checkout HEAD probe never clears it. Completed
# receipts remain on disk as outcome=activated to preserve durable evidence.
PENDING_ACTIVATION_FILE="$STATE_DIR/self-update.pending-activation.json"
# #2935 C: same-generation recovery suppression. On a node whose bridge runs a
# prepared generation behind a serving pointer (Termux ~/.ccc-node/bridge-current),
# an up-to-date tick whose ONE recovery restart already failed for this installed
# SHA and this pointer target does not relaunch the same generation again — the
# restart command already tried the pointer rollback (#2935 B) and nothing new is
# known. It notifies instead. A node without the pointer keeps the #971 behaviour.
SERVING_POINTER="${CCC_SELF_UPDATE_SERVING_POINTER:-${CCC_TERMUX_CCC_NODE_DIR:-$HOME/.ccc-node}/bridge-current}"
RECOVERY_FAILED_FILE="$STATE_DIR/self-update.recovery-failed"
serving_pointer_target() { [ -L "$SERVING_POINTER" ] || return 1; readlink "$SERVING_POINTER" 2>/dev/null; }
recovery_failed_key() { local t; t="$(serving_pointer_target)" || return 1; [ -n "$t" ] || return 1; printf 'sha=%s pointer=%s' "$NEW_SHA" "$t"; }
note_recovery_failed() { local k; k="$(recovery_failed_key)" || return 0; printf '%s\n' "$k" > "$RECOVERY_FAILED_FILE" 2>/dev/null || :; }
clear_recovery_failed() { rm -f "$RECOVERY_FAILED_FILE" 2>/dev/null || :; }
same_generation_recovery_failed() { local k; [ -f "$RECOVERY_FAILED_FILE" ] || return 1; k="$(recovery_failed_key)" || return 1; [ "$(head -n 1 "$RECOVERY_FAILED_FILE" 2>/dev/null)" = "$k" ]; }
SERVING_GEN_FILE="${CCC_SELF_UPDATE_SERVING_GEN_FILE:-$CLAUDE_DIR/self-update.serving-generation-cmd}"

ACTIVATION_HELPER="$SELF_UPDATE_DIR/lib/self-update-activation.py"
activation_state() { python3 "$ACTIVATION_HELPER" "$1" "$STATE_DIR" "${@:2}"; }
write_pending_activation() {
  if ! activation_state write "$NEW_SHA" "$OLD_SHA" "$1" "$2" "${3:-$INSTALL_SNAPSHOT_DIR}"; then
    KEEP_INSTALL_SNAPSHOT=1
    log "pending-activation persistence failed; recovery snapshot=$INSTALL_SNAPSHOT_DIR"
    return 1
  fi
}
clear_pending_activation() { activation_state clear "$NEW_SHA" && clear_activation_notice && clear_restart_defer_count; }

# One owner notice per unresolved target generation (#2148). A Termux bridge
# runs a prepared generation that self-update cannot rebuild, so after an
# operator aligns it, every new main commit makes the next changed tick fail
# activation and every unchanged tick after it re-report the same mismatch —
# two alarms a day per node for one cause, outside the notifier's 300s dedup
# window. The marker below records the target the owner was already told
# about; later ticks for that target only log and keep exiting 14. A new
# target, or a verified activation/reconciliation, starts over.
#
# The marker also records WHAT the owner was told (#2742): line 2 is `hold`
# for the "not a failure, a follower will restart it" notice and `failure` for
# everything else. A hold notice used to write the same marker, so a real
# failure for that target on a later tick (serving mismatch, restart failure)
# was dropped as already-notified and the owner's last word stayed "보류". A
# hold now suppresses only another hold; a failure suppresses both. A marker
# without line 2 (written before this) counts as failure.
ACTIVATION_NOTIFIED_FILE="$STATE_DIR/self-update.activation-notified"
activation_notice_kind() { # <target-sha> — prints hold|failure when the marker names this target
  local kind
  [ -n "$1" ] && [ -f "$ACTIVATION_NOTIFIED_FILE" ] \
    && [ "$(head -n1 "$ACTIVATION_NOTIFIED_FILE" 2>/dev/null)" = "$1" ] || return 1
  kind="$(sed -n 2p "$ACTIVATION_NOTIFIED_FILE" 2>/dev/null)"
  [ "$kind" = hold ] || kind=failure
  printf '%s' "$kind"
}
activation_notice_sent() { # <target-sha> <hold|failure>
  local have
  have="$(activation_notice_kind "$1")" || return 1
  [ "$have" = failure ] || [ "${2:-failure}" = hold ]
}
mark_activation_notice() { # <target-sha> <hold|failure>
  printf '%s\n%s\n' "$1" "${2:-failure}" > "$ACTIVATION_NOTIFIED_FILE" 2>/dev/null || :
}
clear_activation_notice() { rm -f "$ACTIVATION_NOTIFIED_FILE" 2>/dev/null || :; }
notify_activation_incomplete() { # <target-sha> <text> <dedup-suffix> [hold|failure]
  local kind="${4:-failure}"
  [ "$kind" = hold ] || kind=failure
  if activation_notice_sent "$1" "$kind"; then
    log "pending-activation notify=suppressed reason=already-notified target=$1 kind=$kind"
    return 0
  fi
  notify "$2" "$3"
  mark_activation_notice "$1" "$kind"
}

# Restart deferrals for one target, counted for CCC_SELF_UPDATE_MIN_DEFER_TICKS
# (#2742). Keyed by target SHA, so a count left by an older target is ignored.
RESTART_DEFER_COUNT_FILE="$STATE_DIR/self-update.restart-deferred-count"
restart_defer_count() { # <target-sha> — prints the count (0 when none)
  local sha="" n=""
  [ -f "$RESTART_DEFER_COUNT_FILE" ] && read -r sha n < "$RESTART_DEFER_COUNT_FILE" 2>/dev/null
  case "$n" in ''|*[!0-9]*) n=0 ;; esac
  [ "$sha" = "$1" ] || n=0
  printf '%s' "$n"
}
clear_restart_defer_count() { rm -f "$RESTART_DEFER_COUNT_FILE" 2>/dev/null || :; }
load_pending_activation() {
  local rec rc
  PENDING_TARGET_SHA=""; PENDING_OUTCOME=""; PENDING_SERVICES='[]'
  PENDING_PREVIOUS_SHA=""; PENDING_SNAPSHOT=""; PENDING_STARTED_EPOCH=""
  rec="$(activation_state load "${NEW_SHA:-}")"; rc=$?
  if [ "$rc" != 0 ]; then
    [ "$rc" = 1 ] || log "pending-activation unsafe reason=unsafe-or-interrupted"
    return "$rc"
  fi
  PENDING_TARGET_SHA="$(printf '%s' "$rec" | jq -r .target_sha)"
  PENDING_OUTCOME="$(printf '%s' "$rec" | jq -r .outcome)"
  PENDING_SERVICES="$(printf '%s' "$rec" | jq -c .services)"
  PENDING_PREVIOUS_SHA="$(printf '%s' "$rec" | jq -r .previous_sha)"
  PENDING_SNAPSHOT="$(printf '%s' "$rec" | jq -r .snapshot)"
  # started_at survives every rewrite for the same target (helper `write`), so
  # it is the moment this generation was first installed (#2667 defer cap).
  PENDING_STARTED_EPOCH="$(printf '%s' "$rec" | python3 -c '
import json, sys
from datetime import datetime
try:
    print(int(datetime.fromisoformat(json.load(sys.stdin)["started_at"].replace("Z", "+00:00")).timestamp()))
except Exception:
    pass
' 2>/dev/null)"
}
detect_interrupted_pending_write() { activation_state residue; }
resolve_serving_generation() {
  local cmd
  if [ -n "${CCC_SELF_UPDATE_SERVING_GENERATION_CMD:-}" ]; then
    cmd="$CCC_SELF_UPDATE_SERVING_GENERATION_CMD"
  elif ! cmd="$(read_operator_cmd "$SERVING_GEN_FILE")"; then
    return 1
  fi
  activation_state probe "$REPO" "$cmd" "$RESTART_WAIT_SECONDS"
}
serving_generation_matches() { [ "$1" = "$2" ] && [ "$2" = "$NEW_SHA" ]; }

# Explicitly re-evaluate an incomplete activation on an unchanged tick. This
# NEVER restarts anything by itself (a pending record must not trigger an
# automatic retry or replay, and a healthy old runtime stays untouched) and
# NEVER accepts health-only evidence as convergence. Returns:
#   0 = reconciled against the exact serving generation and cleared
#   2 = still incomplete — caller reports and exits 14
#   3 = runtime is DOWN — caller defers to the existing #971 recovery policy
report_pending_activation() {
  local serving hcmd notice_kind=failure
  # Still the hold the owner was told about, or a failure by now (#2742).
  if [ "${PENDING_OUTCOME:-}" = "external-restart-deferred" ] && restart_follower_waiting; then
    notice_kind=hold
  fi
  # Operator probe first; else the live bridge's frozen startup source head
  # (#2142) — generation provenance from the running process, not health
  # availability, so the health-only rule below still holds.
  if serving="$(resolve_serving_generation)" || serving="$(serving_head_since 0)"; then
    if ! serving_generation_matches "$serving" "$PENDING_TARGET_SHA"; then
      log "pending-activation result=incomplete reason=serving-mismatch target=$PENDING_TARGET_SHA serving=$serving outcome=${PENDING_OUTCOME:-unknown}"
      audit "activation-incomplete" "$OLD_SHA" "$NEW_SHA" false true "$PENDING_SERVICES"
      notify_activation_incomplete "$PENDING_TARGET_SHA" "self-update: ${PENDING_TARGET_SHA:0:7} 세대 활성화가 아직 완료되지 않았습니다 — 서빙 세대($(printf '%.7s' "$serving"))가 설치 목표와 다릅니다. 건강한 구버전 런타임을 임의로 재시작하지 않습니다; 확인 후 수동 개입이 필요합니다. 로그: ~/.claude/state/self-update.log" "pending-$PENDING_TARGET_SHA" "$notice_kind"
      say "self-update: activation incomplete — serving ${serving:0:7} != installed target ${PENDING_TARGET_SHA:0:7}; not reporting up-to-date" >&2
      return 2
    fi
    if hcmd="$(resolve_health_cmd)" && ! run_bounded_operator_cmd "$RESTART_WAIT_SECONDS" "$hcmd"; then
      log "pending-activation result=unhealthy reason=target-unhealthy target=$PENDING_TARGET_SHA serving=$serving"
      return 3
    fi
    if ! clear_pending_activation; then
      KEEP_INSTALL_SNAPSHOT=1
      log "pending-activation result=clear-failed target=$PENDING_TARGET_SHA"
      audit "activation-clear-failed" "$OLD_SHA" "$NEW_SHA" false true "$PENDING_SERVICES"
      say "self-update: activation verified (${PENDING_TARGET_SHA:0:7} serving) but the pending record could not be cleared; not reporting up-to-date — inspect $PENDING_ACTIVATION_FILE" >&2
      return 2
    fi
    log "pending-activation result=reconciled target=$PENDING_TARGET_SHA serving=$serving"
    audit "activation-reconciled" "$OLD_SHA" "$NEW_SHA" false true "$PENDING_SERVICES"
    notify "self-update: 이전에 실패했던 ${PENDING_TARGET_SHA:0:7} 세대 활성화가 서빙 세대 일치로 확인됐습니다 — 보류 기록을 정리했습니다." "reconciled-$PENDING_TARGET_SHA" info
    say "self-update: pending activation reconciled — runtime verified serving ${PENDING_TARGET_SHA:0:7}"
    return 0
  fi
  # Serving identity unknown: health alone never proves activation (#1527).
  if hcmd="$(resolve_health_cmd)" && ! run_bounded_operator_cmd "$RESTART_WAIT_SECONDS" "$hcmd"; then
    log "pending-activation result=unhealthy reason=identity-unknown target=$PENDING_TARGET_SHA outcome=${PENDING_OUTCOME:-unknown}"
    return 3
  fi
  log "pending-activation result=incomplete reason=identity-unknown target=$PENDING_TARGET_SHA outcome=${PENDING_OUTCOME:-unknown}"
  audit "activation-incomplete" "$OLD_SHA" "$NEW_SHA" false true "$PENDING_SERVICES"
  notify_activation_incomplete "$PENDING_TARGET_SHA" "self-update: ${PENDING_TARGET_SHA:0:7} 세대 설치는 완료됐지만 활성화(재시작) 완료 증거가 없습니다(마지막 시도: ${PENDING_OUTCOME:-unknown}). 구버전 런타임이 건강해 보여도 수렴으로 보지 않습니다 — 서빙 세대 확인 또는 self-update.serving-generation-cmd 설정이 필요합니다. 로그: ~/.claude/state/self-update.log" "pending-$PENDING_TARGET_SHA" "$notice_kind"
  say "self-update: activation incomplete — ${PENDING_TARGET_SHA:0:7} installed but never verified active (outcome=${PENDING_OUTCOME:-unknown}); not reporting up-to-date" >&2
  return 2
}

# Commands run in timeout's process group; kill a TERM-resistant probe after
# one additional second. Never fall back to an unbounded operator command.
# GNU timeout signals that whole group on expiry; uutils timeout (Ubuntu 26.04)
# signals only its direct child, so a TERM-resistant descendant kept running
# (#2734). After an expiry, kill what is left of the group timeout leads. A
# command that finishes in time keeps its background children, as before.
run_bounded_operator_cmd() { # <seconds> <command>
  local pid rc
  if ! command -v timeout >/dev/null 2>&1; then
    log "operator-command unavailable=timeout"
    return 125
  fi
  # Explicit <&0: a background job would otherwise get /dev/null as stdin.
  timeout --kill-after=1 "$1" bash -c "$2" >>"$LOG" 2>&1 <&0 &
  pid=$!
  wait "$pid"
  rc=$?
  case "$rc" in
    124|137) kill -KILL -- "-$pid" 2>/dev/null || : ;;
  esac
  return "$rc"
}

RESTART_FAILURE_JSON=""

# Classify a failed external restart (#1868). Timeouts and start errors used to
# be indistinguishable in the audit (both only `result:"restart-failures"`).
# The bridge restart controller prints one `ccc-restart-outcome:` JSON line on
# launch-attempted failures; any other restart command falls back to the
# watchdog/exit-code classes. Values are re-validated, never trusted verbatim.
record_restart_failure() { # <rc> <log-offset-bytes> [health-timeout]
  local rc="$1" offset="$2" kind outcome
  case "$rc" in
    124|137) kind="command-timeout" ;;
    125) kind="command-unavailable" ;;
    *) kind="command-failed" ;;
  esac
  [ "${3:-}" = "health-timeout" ] && kind="health-timeout"
  outcome="$(tail -c +"$((offset + 1))" "$LOG" 2>/dev/null \
    | sed -n 's/^ccc-restart-outcome: //p' | tail -n 1)"
  RESTART_FAILURE_JSON="$(jq -nc --argjson rc "$rc" --arg kind "$kind" --arg outcome "$outcome" '
    def tok: if type == "string" and test("^[a-z0-9-]{1,32}$") then . else null end;
    def int: if type == "number" and . >= 0 and . == floor then . else null end;
    (try ($outcome | fromjson) catch null) as $o
    | if ($o | type) == "object" and $o.schema == "ccc.restart-outcome.v1" then
        {failure_kind: (if $kind == "command-timeout" or $kind == "health-timeout" then $kind
                        else (($o.candidate | tok) // $kind) end),
         restart_outcome: {restart_exit: $rc,
           candidate: ($o.candidate | tok), candidate_exit: ($o.candidate_exit | int),
           candidate_window: ($o.candidate_window | int),
           recovery: ($o.recovery | tok), recovery_exit: ($o.recovery_exit | int),
           recovery_window: ($o.recovery_window | int),
           serving: ($o.serving | tok), serving_pid: ($o.serving_pid | int),
           previous_pid: ($o.previous_pid | int),
           previous_alive: (if ($o.previous_alive | type) == "boolean" then $o.previous_alive else null end)}}
      else
        {failure_kind: $kind, restart_outcome: {restart_exit: $rc}}
      end' 2>/dev/null)" || RESTART_FAILURE_JSON=""
  [ -n "$RESTART_FAILURE_JSON" ] || RESTART_FAILURE_JSON="$(jq -nc --argjson rc "$rc" --arg kind "$kind" \
    '{failure_kind: $kind, restart_outcome: {restart_exit: $rc}}' 2>/dev/null)"
  log "external-restart failure $(printf '%s' "$RESTART_FAILURE_JSON" | jq -r '
    "failure_kind=\(.failure_kind) recovery=\(.restart_outcome.recovery // "unknown") serving=\(.restart_outcome.serving // "unknown") serving_pid=\(.restart_outcome.serving_pid // "none")"' 2>/dev/null)"
}

# Korean one-liner for the notification: cause, recovery result, and — the
# operator's first question — whether any bridge is still serving.
restart_failure_summary() {
  [ -n "$RESTART_FAILURE_JSON" ] || return 0
  printf '%s' "$RESTART_FAILURE_JSON" | jq -r --arg budget "$RESTART_COMMAND_TIMEOUT_SECONDS" '
    .restart_outcome as $r
    | def win(w): if w == null then "" else " \(w)s" end;
    ([ (if .failure_kind == "timeout" then "원인: 후보가 available 대기 시간 초과\(win($r.candidate_window))"
        elif .failure_kind == "start-error" then "원인: 후보 기동 오류(available 전 프로세스 종료/기동 실패)"
        elif .failure_kind == "command-timeout" then "원인: 재시작 명령이 전체 제한시간 \($budget)s 초과로 중단됨"
        elif .failure_kind == "health-timeout" then "원인: 재시작 후 health 확인 시간 초과"
        else "원인: \(.failure_kind) (종료 코드 \($r.restart_exit))" end),
       (if $r.recovery == null or $r.recovery == "not-configured" then empty
        elif $r.recovery == "recovered" then "직전 세대 복구됨"
        elif $r.recovery == "timeout" then "복구본도 available 대기 시간 초과\(win($r.recovery_window))"
        elif $r.recovery == "pointer-rollback-ok" then "직전 판으로 포인터를 되돌려 복구됨(되돌린 판 서빙 중)"
        elif $r.recovery == "pointer-rollback-failed" then "직전 판으로 되돌렸으나 그 판도 실패"
        elif $r.recovery == "pointer-rollback-skipped" then "포인터 되돌림 건너뜀(직전 판 없음·이미 되돌림·꺼짐 — 로그 확인)"
        else "복구 실패(\($r.recovery))" end),
       (if $r.serving == "available" then "현재 브리지\(if $r.serving_pid == null then "" else " PID \($r.serving_pid)" end) 서빙 중(available)"
        elif $r.serving == "alive" then "브리지 PID \($r.serving_pid) 살아 있으나 available 아님"
        elif $r.serving == "dead" then "살아 있는 브리지 프로세스 없음 — 서비스 중단 상태"
        else "서빙 상태 미확인" end)
     ] | join("; "))' 2>/dev/null
}

# Run the operator's external restart command INSIDE the audit/notify boundary.
# Restart must succeed, then health-cmd must pass within a wall-time budget.
# RESTART_WAIT_SECONDS includes probe execution and retry sleeps; timeout may
# use one extra second to kill TERM-resistant descendants in its process group.
# --- serving generation after an external restart (#2142) ----------------------
# A restart command that exits 0 and a health probe that says "available" do
# not prove the NEW code serves: on Termux the bridge runs a prepared
# generation (~/.ccc-node/preparations/<gen>/source) chosen by the restart
# command, so a launcher pinned to an older preparation restarts the old code
# and the run used to record outcome=activated anyway (two nodes, 2026-10-02
# and again 2026-10-04: target 03b5590, serving dbf3465). The bridge freezes
# its startup source identity into health.json runtime_generation.source_git;
# when a live process started at/after the restart reports one, it must equal
# the installed target. Unknown (no fresh identity) keeps the restart+health
# rule. The same identity lets a later unchanged tick reconcile the pending
# record once the operator has switched the bridge to the target generation
# (report_pending_activation), because the operator probe's checkout-path
# rule can never match a prepared runtime's source directory.
#
# Which health files identify the serving generation (#2558): every
# allowlisted frontend's own file — telegram (HEALTH_FILE), matrix
# (MATRIX_HEALTH_FILE), hande (HANDE_HEALTH_FILE) — mirroring the busy gate.
# A node that retired its Telegram bridge keeps a frozen ~/.telegram_bot/
# health.json with a dead pid; reading only that file made every tick
# identity-unknown while Matrix already served the target. With no allowlist,
# or none of the three frontends allowlisted (Termux external-restart nodes),
# the single legacy HEALTH_FILE is used as before.
#   CCC_SELF_UPDATE_SERVING_HEALTH_FILE (explicit override: that one file only)
RESTART_BEGIN_EPOCH=0
serving_health_files() { # print "<label> <path>" lines
  if [ -n "${CCC_SELF_UPDATE_SERVING_HEALTH_FILE:-}" ]; then
    printf 'serving %s\n' "$CCC_SELF_UPDATE_SERVING_HEALTH_FILE"
    return 0
  fi
  local any=0
  if service_allowlisted ccc-telegram-bridge; then printf 'telegram %s\n' "$HEALTH_FILE"; any=1; fi
  if service_allowlisted ccc-matrix-bridge; then printf 'matrix %s\n' "$MATRIX_HEALTH_FILE"; any=1; fi
  if service_allowlisted ccc-hande-bridge; then printf 'hande %s\n' "$HANDE_HEALTH_FILE"; any=1; fi
  [ "$any" = 1 ] || printf 'telegram %s\n' "$HEALTH_FILE"
}
# <epoch>: print the full serving head, or return 1 when unknown. Only files
# written by a live process started at/after <epoch> with a full 40-hex head
# count. When the live frontends disagree (one unit still on an old
# generation) this logs `serving-generation result=partial` naming each one
# and prints the distinct heads comma-joined, which never equals a target, so
# callers report serving-mismatch instead of identity-unknown.
serving_head_since() {
  local label path out first
  local -a args=()
  while read -r label path; do
    [ -n "$label" ] && [ -n "$path" ] && args+=("$label" "$path")
  done < <(serving_health_files)
  [ "${#args[@]}" -gt 0 ] || return 1
  out="$(python3 - "$1" "${args[@]}" <<'PY_SERVING'
import json, os, sys
from datetime import datetime
since = float(sys.argv[1])
pairs = sys.argv[2:]

def serving_head(path):
    try:
        if os.path.getsize(path) > 1024 * 1024:
            return None
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        started = datetime.fromisoformat(
            str(data["process"]["started_at"]).replace("Z", "+00:00")
        ).timestamp()
        head = data["runtime_generation"]["source_git"]["head"]
        pid = data["process"]["pid"]
        if type(pid) is not int or pid <= 1:
            return None
        try:
            os.kill(pid, 0)  # the writer must still be the live bridge
        except PermissionError:
            pass
    except Exception:
        return None
    if (
        started < since - 2
        or not isinstance(head, str)
        or len(head) != 40
        or any(c not in "0123456789abcdef" for c in head)
    ):
        return None
    return head

found = []
for i in range(0, len(pairs) - 1, 2):
    head = serving_head(pairs[i + 1])
    if head:
        found.append((pairs[i], head))
if not found:
    sys.exit(1)
heads = sorted({head for _, head in found})
if len(heads) == 1:
    print(heads[0])
else:
    print("partial " + " ".join("%s=%s" % (label, head[:12]) for label, head in found))
    print(",".join(heads))
PY_SERVING
)" || return 1
  first="${out%%$'\n'*}"
  case "$first" in
    partial\ *)
      log "serving-generation result=partial ${first#partial }"
      printf '%s\n' "${out#*$'\n'}"
      ;;
    *) printf '%s\n' "$first" ;;
  esac
}

run_external_restart() {
  local rcmd hcmd rc deadline remaining pause started log_offset
  RESTART_FAILURE_JSON=""
  RESTART_BEGIN_EPOCH="$(date -u +%s)"
  rcmd="$(resolve_restart_cmd)" || return 1
  hcmd="$(resolve_health_cmd || true)"
  # Command budget plus the health wait that follows it (#2742 lock lease).
  lock_lease "$(( RESTART_COMMAND_TIMEOUT_SECONDS + RESTART_WAIT_SECONDS ))"
  started=$SECONDS
  log_offset="$(wc -c < "$LOG" 2>/dev/null | tr -cd '0-9')"
  [ -n "$log_offset" ] || log_offset=0
  log "external-restart begin timeout=${RESTART_COMMAND_TIMEOUT_SECONDS}s"
  rm -f "$RESTART_DEFERRED_FILE" 2>/dev/null || :
  CCC_BRIDGE_RESTART_DEADLINE_EPOCH="$(( $(date -u +%s) + RESTART_COMMAND_TIMEOUT_SECONDS ))" \
  CCC_SELF_UPDATE_RESTART_DEFERRED_FILE="$RESTART_DEFERRED_FILE" \
    run_bounded_operator_cmd "$RESTART_COMMAND_TIMEOUT_SECONDS" "$rcmd"
  rc=$?
  log "external-restart exit=$rc elapsed=$((SECONDS - started))s timeout=${RESTART_COMMAND_TIMEOUT_SECONDS}s"
  if [ "$rc" -ne 0 ]; then
    record_restart_failure "$rc" "$log_offset"
    return "$rc"
  fi
  if [ -n "$hcmd" ]; then
    started=$SECONDS
    deadline=$((started + RESTART_WAIT_SECONDS))
    while :; do
      remaining=$((deadline - SECONDS))
      [ "$remaining" -gt 0 ] || break
      if run_bounded_operator_cmd "$remaining" "$hcmd"; then
        log "external-restart healthy waited=$((SECONDS - started))s"
        return 0
      fi
      remaining=$((deadline - SECONDS))
      [ "$remaining" -gt 0 ] || break
      pause=3
      [ "$remaining" -ge "$pause" ] || pause=$remaining
      sleep "$pause"
    done
    log "external-restart health-timeout waited=$((SECONDS - started))s"
    if restart_deferred_pending; then
      # The command finished (exit 0) but handed a busy frontend to a detached
      # follower; the old generation still answers health. Not a failure:
      # the next tick verifies the serving generation (#2626).
      log "external-restart deferred follower-pending=$RESTART_DEFERRED_SUMMARY"
      return 2
    fi
    record_restart_failure 0 "$log_offset" health-timeout
    return 1
  fi
  return 0
}

# True while the ledger names a frontend handed to a follower that has not
# reported `done` yet; RESTART_DEFERRED_SUMMARY lists them for the notice.
restart_deferred_pending() {
  local pending finished name rest
  RESTART_DEFERRED_SUMMARY=""
  [ -r "$RESTART_DEFERRED_FILE" ] || return 1
  pending="$(awk '$2 == "pending" { print $3 }' "$RESTART_DEFERRED_FILE" 2>/dev/null | sort -u)"
  finished="$(awk '$2 == "done" { print $3 }' "$RESTART_DEFERRED_FILE" 2>/dev/null | sort -u)"
  [ -n "$pending" ] || return 1
  for name in $pending; do
    printf '%s\n' "$finished" | grep -qx "$name" && continue
    rest="$(awk -v n="$name" '$2 == "pending" && $3 == n { for (i = 4; i <= NF; i++) printf "%s%s", (i > 4 ? " " : ""), $i }' "$RESTART_DEFERRED_FILE" 2>/dev/null | tail -n1)"
    RESTART_DEFERRED_SUMMARY="${RESTART_DEFERRED_SUMMARY:+$RESTART_DEFERRED_SUMMARY, }$name${rest:+ ($rest)}"
  done
  [ -n "$RESTART_DEFERRED_SUMMARY" ]
}

# True while a follower that was handed a frontend (#2626) is still inside its
# own wait: a `pending` ledger line with no `done`, whose epoch + max_wait
# (+ grace) has not passed. A later tick that still sees the old generation is
# then the SAME hold the owner already heard about. Once every follower is done
# or overdue, an unverified activation is a failure — a follower that died
# without writing `done` must not keep the notice suppressed forever (#2742).
RESTART_FOLLOWER_GRACE_SECONDS=300
restart_follower_waiting() {
  [ -r "$RESTART_DEFERRED_FILE" ] || return 1
  awk -v now="$(date +%s)" -v grace="$RESTART_FOLLOWER_GRACE_SECONDS" '
    $2 == "done" { fin[$3] = 1 }
    $2 == "pending" && $1 ~ /^[0-9]+$/ {
      wait = 3600
      for (i = 4; i <= NF; i++) if ($i ~ /^max_wait=[0-9]+$/) wait = substr($i, 10)
      limit[$3] = $1 + wait + grace
    }
    END {
      found = 0
      for (n in limit) if (!(n in fin) && now <= limit[n]) found = 1
      exit(found ? 0 : 1)
    }
  ' "$RESTART_DEFERRED_FILE" 2>/dev/null
}

snapshot_installed_artifacts() {
  local existing=() item
  ccc_validate_managed_artifacts "self-update:" "$CLAUDE_DIR" "$HERMES_ROOT" "${CCC_MANAGED_PATHS[@]}" || return 1
  INSTALL_SNAPSHOT_DIR="$(mktemp -d "$STATE_DIR/self-update-install-rollback.XXXXXX")" || return 1
  chmod 700 "$INSTALL_SNAPSHOT_DIR" || return 1
  CLAUDE_SNAPSHOT="$INSTALL_SNAPSHOT_DIR/claude.tar.gz"
  CODEX_SNAPSHOT="$INSTALL_SNAPSHOT_DIR/codex.tar.gz"
  for item in "${CCC_MANAGED_PATHS[@]}"; do
    { [ -e "$CLAUDE_DIR/$item" ] || [ -L "$CLAUDE_DIR/$item" ]; } && existing+=("$item")
  done
  if [ "${#existing[@]}" -gt 0 ]; then
    (umask 077; tar -czf "$CLAUDE_SNAPSHOT" -C "$CLAUDE_DIR" "${existing[@]}") || return 1
  else
    (umask 077; tar -czf "$CLAUDE_SNAPSHOT" --files-from /dev/null) || return 1
  fi
  chmod 600 "$CLAUDE_SNAPSHOT" || return 1
  tar -tzf "$CLAUDE_SNAPSHOT" >/dev/null || return 1
  # The Codex GitHub policy state lives outside $CLAUDE_DIR and setup.sh
  # replaces config.toml with no backup of its own (#1131); capture it so a
  # rollback does not strand the new policy while claiming a full restore.
  ccc_snapshot_codex_policy_state "$CODEX_DIR" "$INSTALL_SNAPSHOT_DIR" || return 1
  chmod 600 "$CODEX_SNAPSHOT" || return 1
  # The install manifests under state/ describe the skills/commands/
  # output-styles trees archived above. Restoring the trees without them made
  # the next run keep the old skills as "node-modified" (#2742).
  ccc_snapshot_install_manifests "$CLAUDE_DIR" "$INSTALL_SNAPSHOT_DIR" || return 1
  python3 - "$CLAUDE_SNAPSHOT" "$CODEX_SNAPSHOT" "${CCC_MANAGED_PATHS[*]}" <<'PY' || return 1
import pathlib
import sys
import tarfile

claude_archive, codex_archive, allowed_text = sys.argv[1:]
for archive, allowed in (
    (claude_archive, set(allowed_text.split())),
    (codex_archive, {"config.toml"}),
):
    with tarfile.open(archive, "r:gz") as tf:
        for member in tf.getmembers():
            path = pathlib.PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] not in allowed:
                raise SystemExit(f"unsafe snapshot member: {member.name}")
            if member.issym() or member.islnk():
                raise SystemExit(f"unsafe snapshot link member: {member.name}")
PY
}

restore_installed_artifacts() {
  local item failed=0
  for item in "${CCC_MANAGED_PATHS[@]}"; do
    rm -rf -- "${CLAUDE_DIR:?}/$item" || failed=1
  done
  mkdir -p "$CLAUDE_DIR" "$HERMES_ROOT" || failed=1
  tar -xzf "$CLAUDE_SNAPSHOT" -C "$CLAUDE_DIR" || failed=1
  ccc_restore_codex_policy_state "$CODEX_DIR" "$INSTALL_SNAPSHOT_DIR" || failed=1
  ccc_restore_install_manifests "$CLAUDE_DIR" "$INSTALL_SNAPSHOT_DIR" || failed=1
  [ "$failed" = 0 ]
}

cleanup() {
  if [ "$KEEP_INSTALL_SNAPSHOT" != 1 ] && [ -n "$INSTALL_SNAPSHOT_DIR" ]; then
    rm -rf -- "$INSTALL_SNAPSHOT_DIR"
  fi
  rmdir "$LOCK" 2>/dev/null
}

reset_repo_to_old_sha() {
  git -C "$REPO" reset --hard "$OLD_SHA" >/dev/null 2>&1 || return 1
  [ "$(git -C "$REPO" rev-parse HEAD 2>/dev/null)" = "$OLD_SHA" ] || return 1
  [ -z "$(git -C "$REPO" status --porcelain 2>/dev/null)" ]
}

# Lossless wrong-branch recovery (#1328): switch back to $BRANCH only when
# nothing could possibly be lost. Three conditions, ALL verified; any failure
# keeps the fail-closed abort:
#   1. clean working tree — nothing uncommitted to strand
#   2. origin already has the stray branch at the exact local HEAD — every
#      commit is safe on the remote, so checking out $BRANCH loses nothing
#      (the yukson 2026-08-27 recovery validated exactly this shape)
#   3. local $BRANCH exists and the switch actually lands on it (a linked
#      worktree holding $BRANCH makes git refuse — that state needs a human)
# The stray branch ref itself is deliberately left in place: deleting refs is
# a mutation beyond recovery's mandate.
# #1397 (proposal C): an UNPUSHED stray branch is recoverable too. Switching
# the checkout back to $BRANCH never deletes the stray branch ref, so the
# commits stay reachable; the fail-closed rule existed for the dirty-tree
# case, not for unpushed history. Belt and braces: before switching, the
# stray HEAD is pinned under refs/ccc-stray/<branch>/<utc-ts> so even a later
# `git branch -D` by an operator cannot orphan it. RECOVERY_KIND reports
# which shape was handled (pushed | unpushed) for the notice and the audit.
RECOVERY_KIND=""
recover_stray_branch() { # <stray-branch>
  [ -n "${1:-}" ] || return 1
  [ -z "$(git -C "$REPO" status --porcelain 2>/dev/null)" ] || return 1
  git -C "$REPO" fetch origin >/dev/null 2>&1 || return 1
  local remote_sha head_sha
  head_sha="$(git -C "$REPO" rev-parse HEAD 2>/dev/null)" || return 1
  remote_sha="$(git -C "$REPO" rev-parse --verify --quiet "refs/remotes/origin/$1" 2>/dev/null || true)"
  git -C "$REPO" rev-parse --verify --quiet "refs/heads/$BRANCH" >/dev/null 2>&1 || return 1
  if [ "$remote_sha" = "$head_sha" ]; then
    RECOVERY_KIND="pushed"
  else
    # Unpushed (or partially pushed) history: pin it before touching HEAD.
    git -C "$REPO" update-ref "refs/ccc-stray/$1/$(date -u +%Y%m%dT%H%M%SZ)" "$head_sha" >/dev/null 2>&1 || return 1
    RECOVERY_KIND="unpushed"
  fi
  # #1950: a post-checkout hook's exit status becomes checkout's own, so a
  # switch that fully completed can still exit nonzero (e.g. Termux, where a
  # `#!/usr/bin/env` hook cannot even be exec()d). Decide by the resulting
  # state instead: HEAD must be on $BRANCH with a clean tree. A genuinely
  # refused checkout (worktree-held branch, conflicts) leaves HEAD where it
  # was, so it still fails closed below.
  git -C "$REPO" checkout -q "$BRANCH" >/dev/null 2>&1 || true
  [ "$(git -C "$REPO" symbolic-ref --short HEAD 2>/dev/null)" = "$BRANCH" ] || return 1
  [ -z "$(git -C "$REPO" status --porcelain 2>/dev/null)" ]
}

# Return 0 when the allowlist names <unit> (with or without .service, any scope).
service_allowlisted() {
  local want="${1%.service}" svc
  [ -f "$SERVICES_FILE" ] || return 1
  while IFS= read -r svc; do
    svc="${svc%%#*}"
    svc="$(printf '%s' "$svc" | tr -d '[:space:]')"
    case "$svc" in
      user:*) svc="${svc#user:}" ;;
      system:*) svc="${svc#system:}" ;;
    esac
    [ "${svc%.service}" = "$want" ] && return 0
  done < "$SERVICES_FILE"
  return 1
}

# Any bridge channel unit reads the same bridge config; hande-only nodes
# (Telegram retired 2026-10-16) skipped this preflight entirely until #3015.
bridge_service_allowlisted() {
  service_allowlisted ccc-telegram-bridge \
    || service_allowlisted ccc-hande-bridge \
    || service_allowlisted ccc-matrix-bridge
}

bridge_runtime_config_preflight() {
  local checker project_root
  checker="$REPO/bridge/runtime_config_check.py"
  project_root="${CCC_SELF_UPDATE_BRIDGE_PROJECT_ROOT:-${HOME:-/root}}"
  [ -f "$checker" ] || {
    log "bridge-config-preflight result=missing-checker"
    return 1
  }
  if python3 "$checker" --project-root "$project_root" \
      --bridge-env "$REPO/bridge/.env" --json >>"$LOG" 2>&1; then
    log "bridge-config-preflight result=ok"
    return 0
  fi
  log "bridge-config-preflight result=invalid"
  return 1
}

# Allowlisted bridge frontends, one "<system|user> <unit>.service" per line.
allowlisted_bridge_units() {
  local svc scope
  [ -f "$SERVICES_FILE" ] || return 0
  while IFS= read -r svc; do
    svc="${svc%%#*}"
    svc="$(printf '%s' "$svc" | tr -d '[:space:]')"
    [ -n "$svc" ] || continue
    scope=system
    case "$svc" in
      user:*) scope=user; svc="${svc#user:}" ;;
      system:*) svc="${svc#system:}" ;;
    esac
    svc="${svc%.service}"
    case "$svc" in
      ccc-*-bridge) printf '%s %s.service\n' "$scope" "$svc" ;;
    esac
  done < "$SERVICES_FILE"
}

# Full settings load for every allowlisted bridge unit (#3015). The stdlib
# preflight above checks the rules written into it (timeout order, web-MCP
# pairing); the bridge validates everything when it starts, so any other
# rejected .env line would pass here and crash-loop the frontend after the
# restart. bridge/settings_load_check.py runs the bridge's
# own Config.load with the unit's systemd environment, without starting it.
#   exit 1 (settings rejected)        -> stop before the restart (return 1)
#   anything else (ok, skipped, a fault in the check, timeout) -> carry on:
#   a broken check is not evidence about the node's settings.
# CCC_SELF_UPDATE_BRIDGE_SETTINGS_CHECK=0 turns the check off.
BRIDGE_SETTINGS_DETAIL=""
bridge_settings_load_preflight() {
  local checker py project_root scope unit out last rc names invalid=0
  local -a args runner=()
  BRIDGE_SETTINGS_DETAIL=""
  if [ "${CCC_SELF_UPDATE_BRIDGE_SETTINGS_CHECK:-1}" = "0" ]; then
    log "bridge-settings-load result=disabled"
    return 0
  fi
  checker="$REPO/bridge/settings_load_check.py"
  py="${CCC_SELF_UPDATE_BRIDGE_PYTHON:-$REPO/bridge/venv/bin/python}"
  project_root="${CCC_SELF_UPDATE_BRIDGE_PROJECT_ROOT:-${HOME:-/root}}"
  if [ ! -f "$checker" ] || [ ! -x "$py" ]; then
    log "bridge-settings-load result=skipped reason=checker-or-interpreter-missing"
    return 0
  fi
  command -v timeout >/dev/null 2>&1 && runner=(timeout --kill-after=5 60)
  while read -r scope unit; do
    [ -n "$unit" ] || continue
    args=(--unit "$unit" --systemctl "$SYSTEMCTL" --project-root "$project_root"
      --bridge-env "$REPO/bridge/.env" --json)
    [ "$scope" = user ] && args+=(--user)
    # </dev/null: the loop's stdin is the unit list; a child must not read it.
    out="$(${runner[@]+"${runner[@]}"} "$py" "$checker" "${args[@]}" 2>/dev/null </dev/null)"
    rc=$?
    last="${out##*$'\n'}"
    case "$rc" in
      0)
        case "$last" in
          *'"code": "skipped"'*) log "bridge-settings-load unit=$unit scope=$scope result=skipped" ;;
          *) log "bridge-settings-load unit=$unit scope=$scope result=ok" ;;
        esac
        ;;
      1)
        # Setting names only; the checker never prints values, and the filter
        # keeps nothing but name characters even if its output were unexpected.
        names="$(printf '%s' "$last" | python3 -c 'import json,sys
try:
    print(",".join(str(n) for n in json.load(sys.stdin).get("names", [])))
except Exception:
    pass' 2>/dev/null | tr -cd 'A-Z0-9_,')"
        log "bridge-settings-load unit=$unit scope=$scope result=invalid names=${names:-unknown}"
        BRIDGE_SETTINGS_DETAIL="${BRIDGE_SETTINGS_DETAIL:+$BRIDGE_SETTINGS_DETAIL; }${unit}: ${names:-설정 이름 확인 불가}"
        invalid=1
        ;;
      *)
        log "bridge-settings-load unit=$unit scope=$scope result=check-error rc=$rc"
        ;;
    esac
  done < <(allowlisted_bridge_units)
  [ "$invalid" = 0 ]
}

# Both bridge gates that must pass before any allowlisted unit is restarted.
bridge_restart_preflight() {
  if bridge_service_allowlisted && ! bridge_runtime_config_preflight; then
    return 1
  fi
  bridge_settings_load_preflight
}

MODE="${1:-run}"
FORCE=0
[ "${2:-}" = "--force" ] && FORCE=1

if [ "$MODE" = "status" ]; then
  REPO="$(resolve_repo)"
  say "repo: $REPO (branch $BRANCH)"
  say "head: $(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo '?')"
  say "lock: $(lock_status)"
  say "services file: $SERVICES_FILE $([ -f "$SERVICES_FILE" ] && echo "($(grep -cv '^[[:space:]]*\(#\|$\)' "$SERVICES_FILE" 2>/dev/null || true) services)" || echo '(missing)')"
  say "external restart command timeout: ${RESTART_COMMAND_TIMEOUT_SECONDS}s"
  say "prepare command: $(resolve_prepare_cmd >/dev/null 2>&1 && echo "configured (timeout ${PREPARE_COMMAND_TIMEOUT_SECONDS}s, source=${PREPARE_BUDGET_SOURCE}${PREPARE_BUDGET_NOTE:+, $PREPARE_BUDGET_NOTE})" || echo none)"
  for _w in "${PREPARE_BUDGET_WARNINGS[@]}"; do say "prepare budget warning: $_w (budget stays ${PREPARE_COMMAND_TIMEOUT_SECONDS}s)"; done
  say "bridge venv auto-rollback after a failed restart: $([ "${CCC_SELF_UPDATE_VENV_ROLLBACK:-1}" = 1 ] && echo "on (only when this activation's prepare moved bridge/venv, #3185)" || echo "off (CCC_SELF_UPDATE_VENV_ROLLBACK=${CCC_SELF_UPDATE_VENV_ROLLBACK})")"
  say "post-restart health budget: ${RESTART_WAIT_SECONDS}s"
  say "post-restart stability window: ${RESTART_STABLE_SECONDS}s per allowlisted service"
  say "busy deferral: cap ${CCC_SELF_UPDATE_MAX_DEFER_SECONDS:-3600}s, at least ${CCC_SELF_UPDATE_MIN_DEFER_TICKS:-2} deferred tick(s) before the cap forces a run"
  say "notify mode: $(notify_mode_describe "$(notify_mode)")"
  say "installed A2A handler refresh: $([ "${CCC_SELF_UPDATE_A2A_HANDLERS:-1}" = "0" ] && echo "disabled (CCC_SELF_UPDATE_A2A_HANDLERS=0)" || echo "enabled (existing copies only)")"
  pending_rc=0
  load_pending_activation || pending_rc=$?
  case "$pending_rc" in
    0) say "pending activation: INCOMPLETE target=$(printf '%.7s' "$PENDING_TARGET_SHA") outcome=${PENDING_OUTCOME:-unknown}" ;;
    2) say "pending activation: unreadable/unsafe ($PENDING_ACTIVATION_FILE)" ;;
    *) say "pending activation: none" ;;
  esac
  say "-- log (last 5) --"
  tail -5 "$LOG" 2>/dev/null
  exit 0
fi

if [ "$MODE" != "run" ]; then
  say "usage: ccc-self-update.sh [run [--force]|status]" >&2
  exit 2
fi

# Keep timeout/deadline arithmetic finite and reject zero (timeout disables
# its deadline at zero). Status remains available for invalid configuration.
if [[ ! "$RESTART_WAIT_SECONDS" =~ ^[1-9][0-9]{0,4}$ ]] || [ "$RESTART_WAIT_SECONDS" -gt 86400 ]; then
  say "self-update: CCC_SELF_UPDATE_RESTART_WAIT_SECONDS must be an integer in 1..86400" >&2
  exit 2
fi

# Per-service observation after an allowlisted restart (#2742). Bounded so a
# long allowlist cannot push one tick toward the lock's stale threshold.
if [[ ! "$RESTART_STABLE_SECONDS" =~ ^(0|[1-9][0-9]{0,2})$ ]] || [ "$RESTART_STABLE_SECONDS" -gt 120 ]; then
  say "self-update: CCC_SELF_UPDATE_RESTART_STABLE_SECONDS must be an integer in 0..120" >&2
  exit 2
fi

# A separate command budget covers preflight + drain + candidate readiness.
# Cap at 15 minutes; never disable timeout or extend one restart past the
# lock's 30-minute stale threshold. This is not a deadline for the whole tick.
if [[ ! "$RESTART_COMMAND_TIMEOUT_SECONDS" =~ ^[1-9][0-9]{0,2}$ ]] || [ "$RESTART_COMMAND_TIMEOUT_SECONDS" -gt 900 ]; then
  say "self-update: CCC_SELF_UPDATE_RESTART_COMMAND_TIMEOUT_SECONDS must be an integer in 1..900" >&2
  exit 2
fi
# The prepare budget is separate: a native wheel build on Termux can take up
# to ~1 h (a slow node more: the operator file raises it, #2487). It is still
# capped at 2 h so one tick cannot run away; the file's 6900 s cap + 300 s fits.
if [[ ! "$PREPARE_COMMAND_TIMEOUT_SECONDS" =~ ^[1-9][0-9]{0,3}$ ]] || [ "$PREPARE_COMMAND_TIMEOUT_SECONDS" -gt 7200 ]; then
  say "self-update: CCC_SELF_UPDATE_PREPARE_COMMAND_TIMEOUT_SECONDS must be an integer in 1..7200" >&2
  exit 2
fi

# --- lock (stale after 30 minutes; foreign regular file recovered, #1945) ------
acquire_lock || exit 3
trap cleanup EXIT
warn_if_notify_silent

# Unsafe or interrupted activation evidence blocks every run, including forced
# and changed ticks, before repository recovery, fetch, setup or restart.
ACTIVATION_PREFLIGHT=0
activation_state load >/dev/null || ACTIVATION_PREFLIGHT=$?
if [ "$ACTIVATION_PREFLIGHT" != 0 ] && [ "$ACTIVATION_PREFLIGHT" != 1 ]; then
  log "pending-activation unsafe reason=unsafe-or-interrupted"
  say "self-update: unsafe activation evidence; refusing mutations" >&2
  exit 14
fi

# --- idle gate: never restart the bridge while it is serving a request --------
# The bridge writes an in-flight workload snapshot to its health.json. Restarting
# it mid-request SIGTERM-kills the in-flight `claude` child (exit 143) and destroys
# the user's work. When the bridge is busy we defer the WHOLE run (nothing fetched
# or restarted) and let the next scheduled tick retry — bounded so a hung/very-long
# request, or continuous load, cannot starve updates forever.
HEALTH_FILE="${CCC_SELF_UPDATE_HEALTH_FILE:-${HOME:-/root}/.telegram_bot/health.json}"
# The Matrix frontend (ccc-matrix-bridge, BOT_DATA_DIR=~/.ccc-matrix) writes the
# same workload snapshot to its own data dir. It is consulted only when that unit
# is allowlisted: a busy Matrix turn is only at risk when the Matrix unit itself
# is in the restart set. Allowlisted A2A worker units get their own gate below.
MATRIX_HEALTH_FILE="${CCC_SELF_UPDATE_MATRIX_HEALTH_FILE:-${HOME:-/root}/.ccc-matrix/health.json}"
# The hande frontend (ccc-hande-bridge, BOT_DATA_DIR=~/.ccc-hande, #2380) writes
# the same snapshot; consulted under the same allowlist rule.
HANDE_HEALTH_FILE="${CCC_SELF_UPDATE_HANDE_HEALTH_FILE:-${HOME:-/root}/.ccc-hande/health.json}"
FRESH_SECONDS="${CCC_SELF_UPDATE_HEALTH_FRESH_SECONDS:-90}"
BUSY_MAX_SECONDS="${CCC_SELF_UPDATE_BUSY_MAX_SECONDS:-1800}"
MAX_DEFER_SECONDS="${CCC_SELF_UPDATE_MAX_DEFER_SECONDS:-3600}"
DEFER_MARK="$STATE_DIR/self-update.deferred-since"
# How many busy ticks have been deferred since DEFER_MARK was written (#2742).
DEFER_COUNT_FILE="$STATE_DIR/self-update.deferred-count"
MIN_DEFER_TICKS="${CCC_SELF_UPDATE_MIN_DEFER_TICKS:-2}"
if [[ ! "$MIN_DEFER_TICKS" =~ ^(0|[1-9][0-9]?)$ ]] || [ "$MIN_DEFER_TICKS" -gt 20 ]; then
  say "self-update: CCC_SELF_UPDATE_MIN_DEFER_TICKS must be an integer in 0..20" >&2
  exit 2
fi
PRE_RESTART_SETTLE_SECONDS="${CCC_SELF_UPDATE_PRE_RESTART_SETTLE_SECONDS:-11}"
if [[ ! "$PRE_RESTART_SETTLE_SECONDS" =~ ^(0|[1-9][0-9]?)$ ]] || [ "$PRE_RESTART_SETTLE_SECONDS" -gt 60 ]; then
  say "self-update: CCC_SELF_UPDATE_PRE_RESTART_SETTLE_SECONDS must be an integer in 0..60" >&2
  exit 2
fi
# Set when the first gate let a busy run through because the total deferral cap
# was exceeded; the pre-restart recheck then honours the same decision.
IDLE_GATE_CAP_PROCEEDED=0

# Echo a reason and return 0 when the bridge is busy; return 1 (fail-open) when
# idle, unknown, stale, or over the per-task cap.
health_file_busy() {
  [ -f "$1" ] || return 1
  python3 - "$1" "$FRESH_SECONDS" "$BUSY_MAX_SECONDS" <<'PY'
import json, sys
from datetime import datetime, timezone
path, fresh_window, busy_max = sys.argv[1], float(sys.argv[2]), float(sys.argv[3])
try:
    d = json.load(open(path, encoding="utf-8"))
except Exception:
    sys.exit(1)  # unreadable -> fail-open (treat as idle)
wl = d.get("workload") or {}
try:
    active = int(wl.get("active_requests") or 0)
    oldest = float(wl.get("oldest_request_age_seconds") or 0)
except Exception:
    sys.exit(1)
ua = d.get("updated_at")
fresh = False
if ua:
    try:
        t = datetime.fromisoformat(str(ua).replace("Z", "+00:00"))
        fresh = (datetime.now(timezone.utc) - t).total_seconds() <= fresh_window
    except Exception:
        fresh = False
if fresh and active > 0 and oldest < busy_max:
    print("active=%d oldest=%ds" % (active, int(oldest)))
    sys.exit(0)  # busy
sys.exit(1)  # idle / stale / over-cap -> proceed
PY
}

bridge_is_busy() {
  local r
  if r="$(health_file_busy "$HEALTH_FILE")"; then
    printf '%s\n' "$r"
    return 0
  fi
  if service_allowlisted ccc-matrix-bridge && r="$(health_file_busy "$MATRIX_HEALTH_FILE")"; then
    printf 'matrix %s\n' "$r"
    return 0
  fi
  if service_allowlisted ccc-hande-bridge && r="$(health_file_busy "$HANDE_HEALTH_FILE")"; then
    printf 'hande %s\n' "$r"
    return 0
  fi
  return 1
}

# --- A2A worker gate (#2138) ---------------------------------------------------
# An allowlisted A2A worker unit (a2a-*worker*, e.g. a2a-hermes-worker) is
# restarted by this script too, and the worker's stop() neither drains nor
# waits for its active task: a restart inside a 10-25 min patch lane kills the
# task's handler. The worker spawns that handler as a child process, so while a
# task runs the unit's cgroup holds more than the worker's own process (idle
# worker = exactly one pid). The gate reads the cgroup directly — no broker
# call, no systemctl invocation — and defers like a busy bridge. A handler
# older than CCC_SELF_UPDATE_BUSY_MAX_SECONDS counts as hung and does not
# defer; the shared CCC_SELF_UPDATE_MAX_DEFER_SECONDS cap still applies.
# Fail-open: unit cgroup not found/unreadable → proceed.
#   CCC_SELF_UPDATE_CGROUP_ROOT (default /sys/fs/cgroup; v1 uses its systemd/ subtree)
CGROUP_ROOT="${CCC_SELF_UPDATE_CGROUP_ROOT:-/sys/fs/cgroup}"

# Print the cgroup.procs path of <scope> <unit>; return 1 when none is readable.
worker_cgroup_procs() {
  local scope="$1" unit="$2" uid f
  case "$unit" in *.service) ;; *) unit="$unit.service" ;; esac
  if [ "$scope" = user ]; then
    uid="$(id -u)"
    for f in "$CGROUP_ROOT"/user.slice/user-"$uid".slice/user@"$uid".service/*/"$unit"/cgroup.procs \
             "$CGROUP_ROOT"/systemd/user.slice/user-"$uid".slice/user@"$uid".service/*/"$unit"/cgroup.procs; do
      [ -r "$f" ] && { printf '%s\n' "$f"; return 0; }
    done
  else
    for f in "$CGROUP_ROOT/system.slice/$unit/cgroup.procs" \
             "$CGROUP_ROOT/systemd/system.slice/$unit/cgroup.procs"; do
      [ -r "$f" ] && { printf '%s\n' "$f"; return 0; }
    done
  fi
  return 1
}

# Echo "procs=N oldest=Ss" and return 0 when the cgroup holds at least one
# handler child (any pid but the longest-lived one, the worker itself) younger
# than the busy-max; return 1 otherwise. Every child is judged on its own: a
# long-lived leftover (an orphaned helper from an earlier task) must neither
# mask a fresh handler nor keep the gate busy past the busy-max. N and S cover
# only the children under the busy-max.
worker_cgroup_busy() {
  python3 - "$1" "$BUSY_MAX_SECONDS" <<'PY'
import os, sys
path, busy_max = sys.argv[1], float(sys.argv[2])
try:
    pids = [int(x) for x in open(path, encoding="ascii").read().split()]
    uptime = float(open("/proc/uptime", encoding="ascii").read().split()[0])
    tick = os.sysconf("SC_CLK_TCK")
except Exception:
    sys.exit(1)
ages = []
for pid in pids:
    try:
        stat = open("/proc/%d/stat" % pid, encoding="ascii", errors="replace").read()
        start = int(stat.rsplit(")", 1)[1].split()[19])  # field 22: starttime
    except Exception:
        continue  # exited between the two reads
    ages.append(uptime - start / tick)
ages.sort(reverse=True)
live = [age for age in ages[1:] if age < busy_max]
if not live:
    sys.exit(1)
print("procs=%d oldest=%ds" % (len(live), int(max(live))))
PY
}

worker_is_busy() {
  local svc scope procs r
  [ -f "$SERVICES_FILE" ] || return 1
  while IFS= read -r svc; do
    svc="${svc%%#*}"; svc="$(printf '%s' "$svc" | tr -d '[:space:]')"
    scope=system
    case "$svc" in
      user:*) scope=user; svc="${svc#user:}" ;;
      system:*) svc="${svc#system:}" ;;
    esac
    case "${svc%.service}" in a2a-*worker*) ;; *) continue ;; esac
    printf '%s' "$svc" | grep -Eq '^[A-Za-z0-9@._:-]+$' || continue
    procs="$(worker_cgroup_procs "$scope" "$svc")" || continue
    if r="$(worker_cgroup_busy "$procs")"; then
      printf 'unit=%s %s\n' "${svc%.service}" "$r"
      return 0
    fi
  done < "$SERVICES_FILE"
  return 1
}

busy_kind=""
if [ "$FORCE" != "1" ]; then
  if busy_reason="$(bridge_is_busy)"; then
    busy_kind=bridge
  elif busy_reason="$(worker_is_busy)"; then
    busy_kind=worker
  fi
fi
if [ -n "$busy_kind" ]; then
  busy_label="bridge"; [ "$busy_kind" = worker ] && busy_label="a2a worker"
  now_epoch="$(date +%s)"
  since="$(cat "$DEFER_MARK" 2>/dev/null)"
  case "$since" in ''|*[!0-9]*) since="" ;; esac
  deferrals="$(cat "$DEFER_COUNT_FILE" 2>/dev/null)"
  case "$deferrals" in ''|*[!0-9]*) deferrals=0 ;; esac
  # The count belongs to the marker: a new deferral series starts at zero.
  [ -n "$since" ] || { since="$now_epoch"; deferrals=0; printf '%s' "$now_epoch" > "$DEFER_MARK" 2>/dev/null; }
  waited=$(( now_epoch - since ))
  # The cap needs BOTH the time and the tick floor (#2742): with ticks an hour
  # or more apart, time alone forced the run on the second busy tick.
  if [ "$waited" -lt "$MAX_DEFER_SECONDS" ] || [ "$deferrals" -lt "$MIN_DEFER_TICKS" ]; then
    deferrals=$((deferrals + 1))
    printf '%s' "$deferrals" > "$DEFER_COUNT_FILE" 2>/dev/null
    log "deferred reason=${busy_kind}-busy $busy_reason waited=${waited}s deferrals=$deferrals"
    say "self-update: $busy_label busy ($busy_reason) — deferring, will retry next tick"
    exit 8
  fi
  log "proceed reason=defer-cap-exceeded waited=${waited}s deferrals=$deferrals $busy_reason"
  say "self-update: $busy_label busy but deferred ${waited}s ≥ ${MAX_DEFER_SECONDS}s cap after $deferrals deferred tick(s) — proceeding"
  IDLE_GATE_CAP_PROCEEDED=1
fi
# Not busy (or forced, or cap exceeded) → clear any deferral marker and continue.
rm -f "$DEFER_MARK" "$DEFER_COUNT_FILE" 2>/dev/null

REPO="$(resolve_repo)"

ccc_validate_self_update_repo "$REPO" "$CLAUDE_DIR" "$HERMES_ROOT" || exit 4

# --- preconditions ------------------------------------------------------------
# A precondition abort is TERMINAL: nothing about it self-heals on the next tick,
# so the node stops updating until a human intervenes. Before #1060 these paths
# only wrote to the local log — the operator learned about the stall by manually
# probing the fleet, and seoseo sat 23h behind main with no alert. Every terminal
# abort therefore notifies. The dedup key is the reason, not a SHA: the SHA not
# moving IS the failure, so a SHA-keyed alert would describe a different incident
# each time it fired. push_notifier drops repeats inside a 300s window, so the
# scheduled 04:45/05:45 ticks yield at most one alert apiece.
# The optional third argument appends `key=value` detail to the log line only.
# It exists because the abort line recorded the reason but not the offending
# value, so a later reader could see `reason=wrong-branch` without learning
# which branch — the one fact needed to judge whether the stall is a stray
# feature branch or a misconfigured CCC_SELF_UPDATE_BRANCH. Keep it out of the
# notification text, which already spells the value out in prose.
notify_stalled() { # <reason> <text> [log-detail]
  log "abort reason=$1 repo=$REPO${3:+ $3}"
  notify "$2 ~/.claude/state/self-update.log" "stalled-$1"
}

# Verify that <rev> carries a good signature from a pinned trusted key.
#
# The keyring is built in a private, throwaway GNUPGHOME from key material
# vendored in the repo, so the result never depends on (and never mutates) the
# node's own gpg keyring. Trust is pinned by full fingerprint: a GOODSIG alone
# is not enough, because any key the keyring happens to hold would satisfy it.
#
# Prints one of: ok | bad-signature | no-gpg | no-keyring | unverified
verify_commit_signature() { # <rev>
  local rev="$1" keyring gnupghome raw rc=0
  command -v gpg >/dev/null 2>&1 || { printf 'no-gpg'; return 1; }

  keyring="$SIGNATURE_KEYRING"
  [ -n "$keyring" ] || keyring="$SELF_UPDATE_DIR/trusted-keys/github-web-flow.gpg"
  [ -r "$keyring" ] || { printf 'no-keyring'; return 1; }

  gnupghome="$(mktemp -d 2>/dev/null)" || { printf 'no-gpg'; return 1; }
  chmod 700 "$gnupghome" 2>/dev/null || :
  raw="$(GNUPGHOME="$gnupghome" gpg --batch --quiet --import "$keyring" 2>/dev/null \
    && GNUPGHOME="$gnupghome" git -C "$REPO" verify-commit --raw "$rev" 2>&1)" || rc=$?
  rm -rf "$gnupghome" 2>/dev/null || :

  case "$raw" in
    *VALIDSIG*)
      # Pin the fingerprint, not just "some good signature".
      local fpr
      fpr="$(printf '%s\n' "$raw" | sed -n 's/.*VALIDSIG \([A-F0-9]\{40\}\).*/\1/p' | head -1)"
      if printf '%s\n' "$TRUSTED_SIGNING_FPRS" | grep -qxF "$fpr"; then
        printf 'ok'; return 0
      fi
      printf 'unverified'; return 1 ;;
    *BADSIG*) printf 'bad-signature'; return 1 ;;
    *) [ "$rc" -eq 0 ] && { printf 'unverified'; return 1; }
       printf 'unverified'; return 1 ;;
  esac
}

# Full fingerprints permitted to sign the update tip. GitHub signs every
# squash-merge performed through its UI/API with these keys, so a commit pushed
# directly to the branch with a stolen deploy key does NOT carry one.
# NOTE: this proves the commit was created through GitHub, not which human
# authored it; branch protection and CODEOWNERS remain the author control.
TRUSTED_SIGNING_FPRS="${CCC_SELF_UPDATE_TRUSTED_FPRS:-968479A1AFF927E37D1A566BB5690EEEBB952194
5DE3E0509C47EA3CF04A42D34AEE18F83AFDEB23}"

# Read one-entry-per-line files: drop `#` comments and surrounding whitespace.
provenance_list_entries() { # <file>
  sed -e 's/#.*//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e '/^$/d' "$1"
}

# Ask GitHub who authored every commit in <old>..<incoming>.
#
# The set that is vetted is the LOCAL `git rev-list <old>..<incoming>` — exactly
# what the ff-merge is about to bring in. GitHub's compare must account for
# every one of those SHAs; a SHA it does not return is a lookup error, never a
# pass. One API call: compare caps its commit list at 250, and a truncated list
# (total_commits > returned) is also a lookup error.
#
# Sets PROV_RESULT (ok | untrusted | error), PROV_DETAIL (error reason),
# PROV_COMMITS, PROV_APPROVED, PROV_UNTRUSTED_N and PROV_UNTRUSTED (newline-
# separated "<login|unlinked> <sha12>"). Returns 0 ok, 2 untrusted, 1 error.
verify_commit_provenance() { # <old> <incoming>
  local old="$1" new="$2" url slug local_shas raw rc=0 parsed total returned
  local sha login entry
  local -a tprefix=()
  local -A author=() trusted=() approved=()
  PROV_RESULT=error PROV_DETAIL="" PROV_COMMITS=0 PROV_APPROVED=0
  PROV_UNTRUSTED="" PROV_UNTRUSTED_N=0

  local_shas="$(git -C "$REPO" rev-list "$old..$new" 2>/dev/null)" \
    || { PROV_DETAIL="rev-list-failed"; return 1; }
  if [ -z "$local_shas" ]; then
    # The tip is already contained in HEAD: nothing new would be merged.
    PROV_RESULT=ok; return 0
  fi

  url="$(git -C "$REPO" remote get-url origin 2>/dev/null)" || url=""
  case "$url" in
    https://github.com/*) slug="${url#https://github.com/}" ;;
    git@github.com:*) slug="${url#git@github.com:}" ;;
    *) PROV_DETAIL="non-github-remote"; return 1 ;;
  esac
  slug="${slug%.git}"
  if ! [[ "$slug" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
    PROV_DETAIL="non-github-remote"; return 1
  fi

  command -v gh >/dev/null 2>&1 || { PROV_DETAIL="no-gh"; return 1; }
  command -v jq >/dev/null 2>&1 || { PROV_DETAIL="no-jq"; return 1; }

  # Trust lists are read before the network call so an unreadable file fails
  # closed without spending an API request.
  if [ -e "$PROVENANCE_TRUSTED_FILE" ]; then
    [ -r "$PROVENANCE_TRUSTED_FILE" ] || { PROV_DETAIL="trusted-authors-unreadable"; return 1; }
    while IFS= read -r entry; do trusted["${entry,,}"]=1; done \
      < <(provenance_list_entries "$PROVENANCE_TRUSTED_FILE")
  else
    for entry in $PROVENANCE_TRUSTED_DEFAULT; do trusted["${entry,,}"]=1; done
  fi
  if [ -e "$PROVENANCE_APPROVED_FILE" ]; then
    [ -r "$PROVENANCE_APPROVED_FILE" ] || { PROV_DETAIL="approved-commits-unreadable"; return 1; }
    while IFS= read -r entry; do
      entry="${entry,,}"
      [[ "$entry" =~ ^[0-9a-f]{40}$ ]] && approved["$entry"]=1
    done < <(provenance_list_entries "$PROVENANCE_APPROVED_FILE")
  fi

  command -v timeout >/dev/null 2>&1 \
    && tprefix=(timeout --kill-after=5 "$PROVENANCE_API_TIMEOUT_SECONDS")
  raw="$(GH_PROMPT_DISABLED=1 GH_NO_UPDATE_NOTIFIER=1 NO_COLOR=1 \
    ${tprefix[@]+"${tprefix[@]}"} gh api "repos/$slug/compare/$old...$new" 2>/dev/null)" || rc=$?
  [ "$rc" -eq 0 ] || { PROV_DETAIL="api-failed rc=$rc"; return 1; }

  # Line 1: total_commits, line 2: returned count, then "<sha> <login|->".
  parsed="$(printf '%s' "$raw" | jq -r '
    if (.total_commits | type) == "number" and (.commits | type) == "array"
    then (.total_commits | tostring), (.commits | length | tostring),
         (.commits[] | "\(.sha // "") \(.author.login // "-")")
    else error("malformed") end' 2>/dev/null)" || { PROV_DETAIL="malformed-json"; return 1; }
  total="$(printf '%s\n' "$parsed" | sed -n 1p)"
  returned="$(printf '%s\n' "$parsed" | sed -n 2p)"
  case "$total$returned" in ''|*[!0-9]*) PROV_DETAIL="malformed-json"; return 1 ;; esac
  if [ "$total" -gt "$returned" ]; then
    PROV_DETAIL="incomplete total=$total returned=$returned"; return 1
  fi
  while read -r sha login; do
    [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || { PROV_DETAIL="malformed-json"; return 1; }
    author["$sha"]="$login"
  done < <(printf '%s\n' "$parsed" | sed -n '3,$p')

  while IFS= read -r sha; do
    [ -n "${author[$sha]+set}" ] || { PROV_DETAIL="commit-missing-from-compare sha=${sha:0:12}"; return 1; }
    PROV_COMMITS=$((PROV_COMMITS + 1))
    login="${author[$sha]}"
    # A null author.login (commit email not linked to any account) is untrusted.
    if [ "$login" != "-" ] && [ -n "${trusted[${login,,}]+set}" ]; then
      continue
    fi
    if [ -n "${approved[$sha]+set}" ]; then
      PROV_APPROVED=$((PROV_APPROVED + 1)); continue
    fi
    [ "$login" = "-" ] && login=unlinked
    PROV_UNTRUSTED_N=$((PROV_UNTRUSTED_N + 1))
    PROV_UNTRUSTED="${PROV_UNTRUSTED:+$PROV_UNTRUSTED
}$login ${sha:0:12}"
  done <<<"$local_shas"

  if [ "$PROV_UNTRUSTED_N" -gt 0 ]; then PROV_RESULT=untrusted; return 2; fi
  PROV_RESULT=ok; return 0
}

if [ ! -d "$REPO/.git" ]; then
  notify_stalled no-repo "self-update 정지: $REPO 에 git 저장소가 없습니다. 이 노드는 복구 전까지 갱신되지 않습니다."
  say "self-update: no git repo at $REPO (set CCC_SELF_UPDATE_REPO or $REPO_FILE)" >&2
  exit 4
fi
# Checkout owner guard (#1426): on a dual-domain host (gongmyoung — root ssh,
# runtime user owns /opt/ccc-node) a root-context tick fast-forwards the repo as
# root, leaves .git objects root-owned, and deploys hooks into the WRONG home
# while the runtime user's harness silently stays stale. Nothing about that
# self-heals, so it is a terminal abort like no-repo/wrong-branch. Opt out only
# for a deliberately shared checkout: CCC_SELF_UPDATE_ALLOW_OWNER_MISMATCH=1.
REPO_OWNER_UID="$(stat -c %u "$REPO/.git" 2>/dev/null || echo '')"
EUID_NOW="$(id -u 2>/dev/null || echo '')"
if [ -n "$REPO_OWNER_UID" ] && [ -n "$EUID_NOW" ] && [ "$REPO_OWNER_UID" != "$EUID_NOW" ] \
   && [ "${CCC_SELF_UPDATE_ALLOW_OWNER_MISMATCH:-0}" != "1" ]; then
  notify_stalled owner-mismatch "self-update 정지: $REPO 체크아웃 소유자(uid $REPO_OWNER_UID)와 실행 계정(uid $EUID_NOW)이 다릅니다. 소유자 계정으로 실행하거나(예: sudo -u <owner>) 공유 체크아웃이 의도라면 CCC_SELF_UPDATE_ALLOW_OWNER_MISMATCH=1 을 설정하세요." "owner=$REPO_OWNER_UID euid=$EUID_NOW"
  say "self-update: checkout $REPO is owned by uid $REPO_OWNER_UID but running as uid $EUID_NOW; aborting (fail-closed, #1426)" >&2
  exit 4
fi
# --- in-checkout worktree gate (#1961) ----------------------------------------
# On a fleet node (2026-09-24) four Claude Code `Agent(isolation: worktree)` trees
# under <checkout>/.claude/worktrees/ vanished right after a self-update tick
# fast-forwarded the live checkout and reran setup. The deleting actor is still
# unconfirmed. The dirty-tree guard below did not stop that run — suspected
# (not proven) because an exclude rule hid those directories from
# `git status --porcelain`. Whatever the actor, work living INSIDE the managed
# checkout's directory tree must never share a tick with the update. So before
# ANY tree mutation (wrong-branch recovery, merge, setup, rollback reset) the
# run DEFERS — exit 8, same contract as the bridge-busy gate: nothing fetched,
# merged, installed or restarted; the next scheduled tick retries — while
#   - a linked worktree's real path is the checkout or lies under it, or
#   - <checkout>/.claude/worktrees is non-empty (checked on the filesystem, so
#     git ignore/exclude rules cannot hide it), or
#   - `git worktree list` fails (cannot prove the checkout is safe).
# Unlike the busy gate this defer is NOT capped and --force does NOT bypass it:
# forcing through is exactly the shape that lost the work. Because cron treats
# exit 8 as success, every deferring tick also notifies the owner with the
# offending paths so a forgotten worktree cannot stall the node silently.
# Linked worktrees OUTSIDE the checkout (the sanctioned ~/dev/<slug> recipe, a
# Matrix runtime source tree, ...) are common across the fleet and are not
# touched by an update of the main worktree: they never defer or notify; the
# run only logs their count. A `prunable` entry whose directory is gone holds
# nothing and is ignored.
AGENT_WORKTREE_DIRS=(".claude/worktrees")
# Hazards accumulate newline-separated in WORKTREE_HAZARDS (deduplicated).
# Paths containing a newline are not supported.
WORKTREE_HAZARDS=""
EXTERNAL_WORKTREES=0
add_worktree_hazard() {
  case "
$WORKTREE_HAZARDS
" in
    *"
$1
"*) return 0 ;;
  esac
  WORKTREE_HAZARDS="${WORKTREE_HAZARDS:+$WORKTREE_HAZARDS
}$1"
}
# Physical path of an existing directory (symlinks resolved); fails otherwise.
physical_dir() { (cd -P -- "$1" 2>/dev/null && pwd -P); }
# <porcelain>: every block after the first (the main worktree) is a linked
# worktree. Classify each existing one as inside (hazard) or external (count).
collect_linked_worktrees() {
  local line path="" prunable=0 blocks=0 repo_real p real
  local -a linked=()
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      "worktree "*)
        if [ "$blocks" -gt 1 ] && { [ "$prunable" = 0 ] || [ -e "$path" ]; }; then linked+=("$path"); fi
        blocks=$((blocks + 1)); path="${line#worktree }"; prunable=0 ;;
      prunable|"prunable "*) prunable=1 ;;
    esac
  done <<<"$1"
  if [ "$blocks" -gt 1 ] && { [ "$prunable" = 0 ] || [ -e "$path" ]; }; then linked+=("$path"); fi
  [ "${#linked[@]}" -gt 0 ] || return 0
  repo_real="$(physical_dir "$REPO")" || repo_real="$REPO"
  for p in "${linked[@]}"; do
    # Lexical match first (no fork); resolve symlinks only when needed. A
    # directory that cannot be resolved (missing, unreadable) is judged by its
    # recorded path alone.
    case "$p/" in
      "$REPO"/*|"$repo_real"/*) add_worktree_hazard "$p"; continue ;;
    esac
    if real="$(physical_dir "$p")"; then
      case "$real/" in
        "$repo_real"/*) add_worktree_hazard "$p"; continue ;;
      esac
    fi
    EXTERNAL_WORKTREES=$((EXTERNAL_WORKTREES + 1))
  done
}
collect_agent_worktree_dirs() { # each entry of a non-empty known agent dir
  local rel entry
  for rel in "${AGENT_WORKTREE_DIRS[@]}"; do
    [ -d "$REPO/$rel" ] || continue
    for entry in "$REPO/$rel"/* "$REPO/$rel"/.[!.]* "$REPO/$rel"/..?*; do
      if [ -e "$entry" ] || [ -L "$entry" ]; then add_worktree_hazard "$entry"; fi
    done
  done
}
if ! WT_PORCELAIN="$(git -C "$REPO" worktree list --porcelain 2>/dev/null)"; then
  # Cannot prove there is no in-checkout worktree: defer rather than guess.
  log "deferred reason=worktree-list-failed repo=$REPO"
  say "self-update: cannot list worktrees of $REPO — deferring, will retry next tick (#1961)" >&2
  notify "self-update 보류: $REPO 의 git worktree 목록을 읽지 못해 갱신을 미뤘습니다(#1961). ~/.claude/state/self-update.log" "deferred-worktree-list-failed"
  exit 8
fi
collect_linked_worktrees "$WT_PORCELAIN"
collect_agent_worktree_dirs
if [ -n "$WORKTREE_HAZARDS" ]; then
  hazard_count="$(printf '%s\n' "$WORKTREE_HAZARDS" | wc -l | tr -d ' ')"
  hazard_inline="$(printf '%s\n' "$WORKTREE_HAZARDS" | paste -sd ',' -)"
  hazard_notify="$(printf '%s\n' "$WORKTREE_HAZARDS" | awk 'NR <= 10 { printf "%s%s", (NR > 1 ? ", " : ""), $0 }')"
  [ "$hazard_count" -gt 10 ] && hazard_notify="$hazard_notify, … (총 ${hazard_count}개)"
  log "deferred reason=in-checkout-worktrees repo=$REPO count=$hazard_count paths=$hazard_inline external-worktrees=$EXTERNAL_WORKTREES"
  say "self-update: worktrees inside the managed checkout $REPO — deferring, will retry next tick (#1961):" >&2
  printf '%s\n' "$WORKTREE_HAZARDS" | sed 's/^/  /' >&2
  say "self-update: finish or remove them (git -C $REPO worktree remove <path>); create worktrees OUTSIDE the managed checkout — see CONTRIBUTING.md" >&2
  notify "self-update 보류: 관리 체크아웃 $REPO 안쪽에 worktree가 있어 갱신을 미뤘습니다(#1961) — ${hazard_notify}. 작업을 마치고 제거하면 다음 틱에 적용됩니다. worktree는 관리 체크아웃 바깥 경로(예: ~/dev/<slug>)에 만드세요." "deferred-worktrees"
  exit 8
fi
[ "$EXTERNAL_WORKTREES" -gt 0 ] && log "worktree-gate ok external-worktrees=$EXTERNAL_WORKTREES"
CUR_BRANCH="$(git -C "$REPO" symbolic-ref --short HEAD 2>/dev/null || echo '?')"
if [ "$CUR_BRANCH" != "$BRANCH" ]; then
  # #1328 proposal 2: a stray branch that is fully pushed with a clean tree is
  # a stall the node can fix itself — switching back cannot lose anything.
  # Anything else (unpushed commits, dirty tree, missing/double-checked-out
  # '$BRANCH') must keep failing closed: auto-mutating around those could
  # destroy the only copy of someone's work. This runs AFTER the bridge-busy
  # gate above, so recovery never swaps the tree under a live session.
  # Opt out with CCC_SELF_UPDATE_AUTO_RECOVER=0.
  if [ "${CCC_SELF_UPDATE_AUTO_RECOVER:-1}" = "1" ] && recover_stray_branch "$CUR_BRANCH"; then
    log "recover reason=wrong-branch from=$CUR_BRANCH kind=$RECOVERY_KIND sha=$(git -C "$REPO" rev-parse HEAD 2>/dev/null)"
    if [ "$RECOVERY_KIND" = "unpushed" ]; then
      notify "self-update: 관리 체크아웃이 '$CUR_BRANCH' 브랜치에 있어 '$BRANCH'로 자동 복구했습니다(clean tree). 이 브랜치에는 원격에 없는 커밋이 있습니다 — 브랜치 ref와 refs/ccc-stray/$CUR_BRANCH/* 에 보존됐으니 worktree에서 이어서 푸시하세요. ~/.claude/state/self-update.log" "wrong-branch-recovered"
      say "self-update: recovered from stray branch '$CUR_BRANCH' (unpushed commits preserved on the branch + refs/ccc-stray) — back on '$BRANCH'"
    else
      notify "self-update: 관리 체크아웃이 '$CUR_BRANCH' 브랜치에 있었으나 커밋이 전부 원격에 있어(동일 SHA, clean tree) '$BRANCH'로 자동 복구했습니다. 브랜치 작업은 git worktree로 분리하세요. ~/.claude/state/self-update.log" "wrong-branch-recovered"
      say "self-update: recovered from stray branch '$CUR_BRANCH' (fully pushed, clean tree) — back on '$BRANCH'"
    fi
  else
    notify_stalled wrong-branch "self-update 정지: 레포가 '$CUR_BRANCH' 브랜치에 있습니다 (기대: '$BRANCH'). 이 노드는 복구 전까지 갱신되지 않습니다 — 관리 체크아웃은 '$BRANCH' 고정, 개발은 git worktree로 분리하세요." "branch=$CUR_BRANCH expected=$BRANCH"
    say "self-update: repo is on '$CUR_BRANCH', expected '$BRANCH'; aborting (fail-closed)" >&2
    exit 4
  fi
fi
if [ -n "$(git -C "$REPO" status --porcelain 2>/dev/null)" ]; then
  notify_stalled dirty-tree "self-update 정지: $REPO 작업 트리에 미커밋 변경이 있습니다. 이 노드는 복구 전까지 갱신되지 않습니다."
  say "self-update: working tree not clean; aborting (fail-closed)" >&2
  exit 4
fi

OLD_SHA="$(git -C "$REPO" rev-parse HEAD 2>/dev/null)"

# Managed installations can require an explicitly reconciled generation.
# Check BEFORE fetch/merge: a stale marker is evidence of drift, never authority
# to reset a serving checkout to some historical commit. Missing markers also
# fail closed in this opt-in mode, including --force.
INSTALLED_SHA_FILE="$STATE_DIR/self-update.installed-sha"
INSTALLED_SHA="$(tr -d '[:space:]' 2>/dev/null < "$INSTALLED_SHA_FILE" || :)"
if [ "${CCC_SELF_UPDATE_REQUIRE_MARKER_MATCH:-0}" = "1" ] && [ "$INSTALLED_SHA" != "$OLD_SHA" ]; then
  log "abort reason=installed-marker-mismatch installed=${INSTALLED_SHA:-missing} checkout=$OLD_SHA"
  say "self-update: installed marker does not match checkout; reconcile deployment before retrying" >&2
  exit 4
fi

# ccc-side-effect: self_update.apply
# --- fetch + ff-only merge ----------------------------------------------------
# fetch failure is the one precondition that DOES self-heal (transient network),
# so it alerts only once it has burned consecutive scheduled ticks.
FETCH_FAIL_FILE="$STATE_DIR/self-update.fetch-failures"
FETCH_FAIL_ALERT_AFTER="${CCC_SELF_UPDATE_FETCH_FAIL_ALERT_AFTER:-2}"
if ! git -C "$REPO" fetch origin "$BRANCH" >/dev/null 2>&1; then
  fetch_fails="$(cat "$FETCH_FAIL_FILE" 2>/dev/null)"
  case "$fetch_fails" in ''|*[!0-9]*) fetch_fails=0 ;; esac
  fetch_fails=$(( fetch_fails + 1 ))
  printf '%s' "$fetch_fails" > "$FETCH_FAIL_FILE" 2>/dev/null || :
  log "abort reason=fetch-failed repo=$REPO consecutive=$fetch_fails"
  if [ "$fetch_fails" -ge "$FETCH_FAIL_ALERT_AFTER" ]; then
    notify "self-update 정지: git fetch가 ${fetch_fails}회 연속 실패했습니다. 이 노드는 복구 전까지 갱신되지 않습니다. ~/.claude/state/self-update.log" "stalled-fetch-failed"
  fi
  say "self-update: git fetch failed" >&2
  exit 5
fi
rm -f "$FETCH_FAIL_FILE" 2>/dev/null || :

# --- verify the incoming tip BEFORE it becomes HEAD (#1591) -------------------
# Order matters: verifying after the merge would already have moved the working
# checkout onto unverified code, and setup.sh runs from that checkout.
if [ "$SIGNATURE_MODE" != "off" ]; then
  INCOMING_SHA="$(git -C "$REPO" rev-parse "origin/$BRANCH" 2>/dev/null)"
  # Verify on EVERY tick, including up-to-date ones (#1597). An up-to-date tick
  # used to short-circuit to `ok` without running gpg at all, and logged a line
  # indistinguishable from a real verification — so a node with no gpg produced
  # the same "signature ok" as a node that actually verified. On this fleet most
  # ticks are up-to-date (40 of 51 successful ticks on one node), which made the
  # log useless as readiness evidence for flipping the default to `enforce`.
  # Verifying anyway costs ~50ms and turns each daily tick into a capability
  # probe: "can this node's gpg + keyring verify the current tip?".
  if [ "$INCOMING_SHA" = "$OLD_SHA" ]; then SIG_CHANGED=no; else SIG_CHANGED=yes; fi
  SIG_RESULT="$(verify_commit_signature "origin/$BRANCH" || :)"
  if [ "$SIG_RESULT" = "ok" ]; then
    log "signature ok rev=${INCOMING_SHA:-?} changed=$SIG_CHANGED mode=$SIGNATURE_MODE"
  elif [ "$SIGNATURE_MODE" = "enforce" ] && [ "$SIG_CHANGED" = yes ]; then
    # Enforce only against an actually-new tip. Refusing an up-to-date tick would
    # protect nothing — that code is already checked out and running — while
    # cutting the node off from the update that would fix it.
    notify_stalled unverified-signature \
      "self-update 정지: origin/$BRANCH 최신 커밋의 서명을 신뢰할 수 없습니다 ($SIG_RESULT). 이 노드는 복구 전까지 갱신되지 않습니다." \
      "rev=${INCOMING_SHA:-?} result=$SIG_RESULT"
    say "self-update: refusing unverified tip ${INCOMING_SHA:-?} ($SIG_RESULT); aborting (fail-closed)" >&2
    exit 13
  else
    log "signature $SIG_RESULT rev=${INCOMING_SHA:-?} changed=$SIG_CHANGED mode=$SIGNATURE_MODE proceeding"
    say "self-update: WARNING unverified tip ${INCOMING_SHA:-?} ($SIG_RESULT, changed=$SIG_CHANGED); proceeding because mode=$SIGNATURE_MODE" >&2
  fi
fi

# --- verify WHO authored the incoming commits BEFORE they become HEAD ---------
# A valid GitHub signature only proves the commit went through GitHub's merge
# path; a merged PR from an unaffiliated account is signed exactly like ours.
# So every incoming commit's GitHub author must be on the node-local trust list
# (or be an owner-approved SHA) before the ff-merge lets setup.sh run it as root.
# Same ordering rule as the signature gate: after the merge it is too late.
# Unlike the signature probe this runs only when the tip moved — an up-to-date
# tick has nothing new to vet, and skipping it keeps gh off the daily path.
if [ "$PROVENANCE_MODE" != "off" ]; then
  PROV_INCOMING="$(git -C "$REPO" rev-parse "origin/$BRANCH" 2>/dev/null)"
  if [ "$PROV_INCOMING" != "$OLD_SHA" ]; then
    if [ -z "$PROV_INCOMING" ]; then
      PROV_RESULT=error PROV_DETAIL="no-incoming-tip"
    else
      verify_commit_provenance "$OLD_SHA" "$PROV_INCOMING" || :
    fi
    case "$PROV_RESULT" in
      ok)
        rm -f "$PROVENANCE_FAIL_FILE" 2>/dev/null || :
        log "provenance ok rev=$PROV_INCOMING commits=$PROV_COMMITS approved=$PROV_APPROVED mode=$PROVENANCE_MODE"
        ;;
      untrusted)
        # The lookup itself worked, so the unverifiable-streak counter resets.
        rm -f "$PROVENANCE_FAIL_FILE" 2>/dev/null || :
        prov_list="$(printf '%s\n' "$PROV_UNTRUSTED" | awk 'NR <= 3 { printf "%s%s", (NR > 1 ? ", " : ""), $0 }')"
        [ "$PROV_UNTRUSTED_N" -gt 3 ] && prov_list="$prov_list, … (총 ${PROV_UNTRUSTED_N}개)"
        prov_inline="$(printf '%s\n' "$PROV_UNTRUSTED" | tr ' ' ':' | paste -sd ',' -)"
        if [ "$PROVENANCE_MODE" = enforce ]; then
          notify_stalled external-author \
            "self-update 정지: origin/$BRANCH 새 커밋에 외부 작성자 코드가 있습니다 ($prov_list). 오너 확인 전까지 이 노드는 갱신되지 않습니다. 승인 시 SHA를 $PROVENANCE_APPROVED_FILE 에 추가." \
            "rev=$PROV_INCOMING untrusted=$PROV_UNTRUSTED_N commits=$PROV_COMMITS authors=$prov_inline"
          say "self-update: refusing origin/$BRANCH ${PROV_INCOMING:0:12}: $PROV_UNTRUSTED_N incoming commit(s) by untrusted authors ($prov_list); add approved SHAs to $PROVENANCE_APPROVED_FILE; aborting (fail-closed)" >&2
          exit 16
        fi
        log "provenance untrusted rev=$PROV_INCOMING untrusted=$PROV_UNTRUSTED_N commits=$PROV_COMMITS authors=$prov_inline mode=$PROVENANCE_MODE proceeding"
        say "self-update: WARNING $PROV_UNTRUSTED_N incoming commit(s) by untrusted authors ($prov_list); proceeding because mode=$PROVENANCE_MODE" >&2
        ;;
      *)
        # Cannot tell who wrote the incoming code. Like a fetch failure this can
        # be transient (API outage, expired gh auth), so hold the node but alert
        # only once it has burned consecutive scheduled ticks.
        if [ "$PROVENANCE_ON_ERROR" = proceed ]; then
          log "provenance unverifiable rev=$PROV_INCOMING detail=$PROV_DETAIL mode=$PROVENANCE_MODE on_error=proceed proceeding"
          say "self-update: WARNING cannot verify incoming commit authors ($PROV_DETAIL); proceeding because CCC_SELF_UPDATE_PROVENANCE_ON_ERROR=proceed" >&2
        else
          prov_fails="$(cat "$PROVENANCE_FAIL_FILE" 2>/dev/null)"
          case "$prov_fails" in ''|*[!0-9]*) prov_fails=0 ;; esac
          prov_fails=$(( prov_fails + 1 ))
          printf '%s' "$prov_fails" > "$PROVENANCE_FAIL_FILE" 2>/dev/null || :
          log "abort reason=provenance-unverifiable repo=$REPO rev=$PROV_INCOMING detail=$PROV_DETAIL consecutive=$prov_fails mode=$PROVENANCE_MODE"
          if [ "$prov_fails" -ge "$PROVENANCE_FAIL_ALERT_AFTER" ]; then
            notify "self-update 정지: origin/$BRANCH 새 커밋의 작성자를 ${prov_fails}회 연속 확인하지 못했습니다 ($PROV_DETAIL). 확인 전까지 이 노드는 갱신되지 않습니다. ~/.claude/state/self-update.log" "stalled-provenance-unverifiable"
          fi
          say "self-update: cannot verify incoming commit authors ($PROV_DETAIL); holding (CCC_SELF_UPDATE_PROVENANCE_ON_ERROR=hold)" >&2
          exit 16
        fi
        ;;
    esac
  fi
fi

if ! git -C "$REPO" merge --ff-only "origin/$BRANCH" >/dev/null 2>&1; then
  notify_stalled non-ff "self-update 정지: 로컬 브랜치가 origin/$BRANCH 와 분기했습니다 (non-ff). 이 노드는 복구 전까지 갱신되지 않습니다."
  say "self-update: local branch diverged from origin/$BRANCH (non-ff); aborting (fail-closed)" >&2
  exit 5
fi
NEW_SHA="$(git -C "$REPO" rev-parse HEAD 2>/dev/null)"

CHANGED=false
[ "$OLD_SHA" != "$NEW_SHA" ] && CHANGED=true

# Installed-SHA marker (#1422): the checkout SHA alone cannot tell whether
# setup.sh ever deployed it. When another agent `git pull`s the managed
# checkout by hand, HEAD already equals origin, so the pre-#1422 tick said
# "up-to-date" forever while ~/.claude/hooks stayed at the older commit.
# The marker records the last SHA setup.sh installed; a lagging marker turns
# an "up-to-date" tick into a normal redeploy. OLD_SHA remains the actual
# pre-run checkout: artifact rollback restores the actual pre-run snapshot,
# not artifacts from the historical installed marker. A missing marker
# (first tick after this change) adopts HEAD silently — doctor's per-file
# drift rows still cover that one-off case — instead of a fleet-wide redeploy.
INSTALLED_SHA_FILE="$STATE_DIR/self-update.installed-sha"
INSTALLED_SHA="$(tr -d '[:space:]' 2>/dev/null < "$INSTALLED_SHA_FILE" || :)"
if [ "$CHANGED" = "false" ] && [ -n "$INSTALLED_SHA" ] && [ "$INSTALLED_SHA" != "$NEW_SHA" ]; then
  log "install-drift installed=$INSTALLED_SHA checkout=$NEW_SHA reason=checkout-advanced-without-setup"
  CHANGED=true
elif [ "$CHANGED" = "false" ] && [ -z "$INSTALLED_SHA" ] && [ "$FORCE" != "1" ]; then
  # A failed first installation may be unable to create even its activation
  # intent. Its retained recovery snapshot still proves this is not a clean
  # legacy bootstrap. Never turn that failure into a successful HEAD adoption.
  for recovery_evidence in "$STATE_DIR"/self-update-install-rollback.*; do
    if [ -e "$recovery_evidence" ] || [ -L "$recovery_evidence" ]; then
      log "pending-activation result=incomplete reason=markerless-recovery-evidence"
      say "self-update: missing installed marker with recovery evidence; refusing to report up-to-date" >&2
      exit 14
    fi
  done
  # Only an ordinary no-change tick without recovery evidence adopts HEAD. A
  # forced first deployment waits for setup and its config preflight.
  printf '%s\n' "$NEW_SHA" > "$INSTALLED_SHA_FILE" 2>/dev/null || log "warn installed-sha marker write failed path=$INSTALLED_SHA_FILE"
fi

# Resume a restart the pre-restart recheck deferred (#2667). The previous run
# installed NEW_SHA and then found a frontend busy, so it restarted nothing:
# HEAD and the installed marker already match and the unchanged-tick path
# below would only REPORT the pending activation (it never restarts on its
# own, #1527). `restart-deferred-busy` is the one outcome where no restart was
# ever attempted, so finishing it is the original action, not a retry; it
# resumes exactly like an install drift. The first gate above has already
# confirmed idle (or the cap), and the recheck before the restart runs again.
RESUME_DEFERRED_RESTART=0
if [ "$CHANGED" = "false" ] && [ "$FORCE" != "1" ] && load_pending_activation \
   && [ "$PENDING_OUTCOME" = "restart-deferred-busy" ] \
   && [ "$PENDING_TARGET_SHA" = "$NEW_SHA" ] && [ "$INSTALLED_SHA" = "$NEW_SHA" ]; then
  RESUME_DEFERRED_RESTART=1
  RESUME_SNAPSHOT="$PENDING_SNAPSHOT"
  log "pending-activation resume reason=restart-deferred-busy target=$NEW_SHA previous=$PENDING_PREVIOUS_SHA"
  CHANGED=true
fi

# --- installed A2A handler refresh (#2357, #1460) -----------------------------
# scripts/install-a2a-review-handler.sh COPIES the skills-intake dispatcher and
# handlers to /usr/local/sbin (Termux / non-root: ~/a2a-broker-worker). setup.sh
# never touches those copies, so a node kept running weeks-old handlers while
# its checkout was current. Refresh them, but only where copies already
# exist (never a fresh install) and only when one is missing or differs from
# the checkout (idempotent: a current dest is not rewritten, so no new .bak).
# Runs on a changed (or --force) tick AND on every settled up-to-date tick
# (#1460): the tick that first pulls a commit runs the PREVIOUSLY installed
# copy of this script, so the first tick that pulled #2357 had no refresh step
# and every later tick was up-to-date — two fleet nodes kept drifted handler
# copies with a current checkout until main changed again. On an up-to-date
# tick the step only `cmp`s existing copies; it reinstalls on drift alone.
# Advisory: a failure is logged and notified but neither rolls anything back
# nor changes the exit code. No restart: the worker spawns the handler per
# task, so the next task runs the new files; `install` replaces the inode, so
# a task already running keeps the old one. Opt out: CCC_SELF_UPDATE_A2A_HANDLERS=0.
# CCC_A2A_HANDLER_SYSTEM_DEST overrides the system destination (tests).
# A destination this account cannot write (non-root tick, root-owned
# /usr/local/sbin) is skipped with one log line and no notification: it is not
# this tick's to fix, and ccc-doctor keeps reporting the drift with the
# owning-account hint. CCC_SELF_UPDATE_A2A_HANDLERS_TEST_UNWRITABLE is a test
# seam only (colon-separated dirs treated as unwritable — root ignores 0555).
# A failure notice is sent once per checkout SHA (dedup key
# a2a-handlers-fail-<sha>; the marker below outlives the notifier's short
# dedup window, so twice-daily up-to-date ticks do not re-page the owner).
A2A_HANDLER_NOTE=""
A2A_HANDLER_FAILED_DESTS=""
A2A_HANDLER_NOTIFIED_FILE="$STATE_DIR/self-update.a2a-handlers-notified"
a2a_dest_writable() { # <dir>
  case ":${CCC_SELF_UPDATE_A2A_HANDLERS_TEST_UNWRITABLE:-}:" in *":$1:"*) return 1 ;; esac
  [ -d "$1" ] && [ -w "$1" ]
}
a2a_handlers_refresh() { # <tick: changed|up-to-date>
  local installer="$REPO/scripts/install-a2a-review-handler.sh" t=" tick=$1"
  local names dest name present drift rc refreshed=0 failed="" seen=" "
  if [ "${CCC_SELF_UPDATE_A2A_HANDLERS:-1}" = "0" ]; then
    log "a2a-handlers skip reason=env-disabled$t"; return 0
  fi
  [ -f "$installer" ] || { log "a2a-handlers skip reason=no-installer$t"; return 0; }
  if ! names="$(bash "$installer" --list 2>>"$LOG" </dev/null)" || [ -z "$names" ] \
     || grep -qvE '^[A-Za-z0-9][A-Za-z0-9._-]*$' <<<"$names"; then
    log "a2a-handlers failed reason=list-failed$t"
    A2A_HANDLER_FAILED_DESTS="(installer --list)"; return 0
  fi
  for dest in "${CCC_A2A_HANDLER_SYSTEM_DEST:-/usr/local/sbin}" "$HOME/a2a-broker-worker"; do
    case "$seen" in *" $dest "*) continue ;; esac
    seen="$seen$dest "
    present=0; drift=""
    while IFS= read -r name; do
      [ -n "$name" ] || continue
      if [ -f "$dest/$name" ]; then
        present=$((present + 1))
        cmp -s "$REPO/scripts/$name" "$dest/$name" || drift="$drift${drift:+,}$name"
      else
        drift="$drift${drift:+,}$name(missing)"
      fi
    done <<<"$names"
    if [ "$present" -eq 0 ]; then
      log "a2a-handlers skip reason=not-installed dest=$dest$t"; continue
    fi
    if [ -z "$drift" ]; then
      log "a2a-handlers current dest=$dest files=$present$t"; continue
    fi
    if ! a2a_dest_writable "$dest"; then
      log "a2a-handlers skip dest=$dest reason=not-writable drift=$drift$t"; continue
    fi
    log "a2a-handlers reinstall begin dest=$dest drift=$drift$t"
    rc=0
    bash "$installer" --dest "$dest" >>"$LOG" 2>&1 </dev/null || rc=$?
    # Verify rather than trust the exit code: every file must now match.
    if [ "$rc" -eq 0 ]; then
      while IFS= read -r name; do
        [ -n "$name" ] || continue
        cmp -s "$REPO/scripts/$name" "$dest/$name" || { rc=99; break; }
      done <<<"$names"
    fi
    if [ "$rc" -ne 0 ]; then
      log "a2a-handlers reinstall failed dest=$dest rc=$rc$t"
      failed="$failed${failed:+ }$dest"
      continue
    fi
    log "a2a-handlers reinstall ok dest=$dest$t"
    refreshed=$((refreshed + 1))
  done
  A2A_HANDLER_FAILED_DESTS="$failed"
  [ "$refreshed" -gt 0 ] && A2A_HANDLER_NOTE=", A2A 핸들러 갱신 ${refreshed}곳"
  return 0
}
# Termux-native A2A worker serving≠installed warning (#2791). That worker is
# not a systemd unit, so the #2138 gate/restart never reaches it: after a
# changed supervise script (this repo) or a redeployed
# ~/a2a-broker-worker/dist/worker.js it keeps serving the old code. Log-only —
# no notification, never fails the tick. A stale worker.js is never restarted
# here: that restart belongs to the deploy side
# (scripts/a2a-termux-native-worker-deploy.sh, owner decision 2026-11-27).
# Only a stale supervise loop running THIS checkout's script may be restarted,
# and only when the node opted in: `restart-supervisor --if-idle` (busy → it
# refuses and the next tick retries; a busy worker is never killed).
#   CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK          auto (default: Termux only) | 1 | 0
#   CCC_SELF_UPDATE_NATIVE_SUPERVISOR_RESTART          unset (default: the file below decides) | 1 on | 0 off
#   ~/.claude/self-update.native-supervisor-restart    operator-owned opt-in file: exists → on when
#                                                      the env var is unset/empty (env wins, like
#                                                      self-update.notify). Agent must not write it.
#   CCC_SELF_UPDATE_NATIVE_SUPERVISOR_RESTART_TIMEOUT  seconds (default 300)
NATIVE_SUPERVISOR_RESTART_FILE="$CLAUDE_DIR/self-update.native-supervisor-restart"
native_supervisor_restart_enabled() { # env set → only `1` is on; unset/empty → the operator file
  local v="${CCC_SELF_UPDATE_NATIVE_SUPERVISOR_RESTART:-}"
  if [ -n "$v" ]; then
    [ "$v" = 1 ]
    return
  fi
  [ -f "$NATIVE_SUPERVISOR_RESTART_FILE" ]
}
native_worker_stale_check() { # <tick>
  local mode="${CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK:-auto}" lib report line
  local harness own action restart_due=0 restart_on=0
  case "$mode" in
    0) return 0 ;;
    1) ;;
    *) [ -n "${TERMUX_VERSION:-}" ] || [[ "${PREFIX:-}" == *"/com.termux/"* ]] || return 0 ;;
  esac
  lib="$REPO/scripts/lib/a2a-native-worker-stale.sh"
  [ -r "$lib" ] || return 0
  # shellcheck source=scripts/lib/a2a-native-worker-stale.sh
  . "$lib"
  report="$(a2a_native_worker_stale_report)"
  [ -n "$report" ] || return 0
  harness="$REPO/scripts/a2a-termux-native-worker.sh"
  own="$(realpath "$harness" 2>/dev/null || printf '%s' "$harness")"
  native_supervisor_restart_enabled && restart_on=1
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    action=none
    if [ "$restart_on" = 1 ]; then
      case "$line" in
        "kind=supervise "*" file=$own") action=restart-supervisor; restart_due=1 ;;
      esac
    fi
    log "native-worker-stale $line tick=$1 action=$action (#2791)"
  done <<<"$report"
  [ "$restart_due" = 1 ] && native_supervisor_restart "$1" "$harness"
  return 0
}

native_supervisor_restart() { # <tick> <harness> — opt-in, idle-gated, log-only
  local out rc result limit="${CCC_SELF_UPDATE_NATIVE_SUPERVISOR_RESTART_TIMEOUT:-300}"
  case "$limit" in ''|*[!0-9]*) limit=300 ;; esac
  if command -v timeout >/dev/null 2>&1; then
    out="$(timeout --kill-after=5 "$limit" bash "$2" restart-supervisor --if-idle </dev/null 2>&1)"; rc=$?
  else
    out="$(bash "$2" restart-supervisor --if-idle </dev/null 2>&1)"; rc=$?
  fi
  case "$rc" in
    0) result=ok ;;
    10) result=deferred-busy ;;
    11) result=deferred-unknown ;;
    *) result=failed ;;
  esac
  out="$(printf '%s\n' "$out" | tail -n 1)"
  log "native-supervisor-restart result=$result rc=$rc tick=$1 detail=${out:-none} (#2791)"
  return 0
}

a2a_handlers_tick() { # <tick: changed|up-to-date> — refresh + once-per-SHA failure notice
  local tick="$1" short context
  native_worker_stale_check "$tick"
  A2A_HANDLER_FAILED_DESTS=""; A2A_HANDLER_NOTE=""
  a2a_handlers_refresh "$tick"
  if [ -z "$A2A_HANDLER_FAILED_DESTS" ]; then
    # A clean pass ends the episode: a later failure is news again.
    rm -f "$A2A_HANDLER_NOTIFIED_FILE" 2>/dev/null || :
    return 0
  fi
  short="$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null)"
  if [ "$tick" = "up-to-date" ] \
     && [ "$(head -n1 "$A2A_HANDLER_NOTIFIED_FILE" 2>/dev/null)" = "$NEW_SHA" ]; then
    log "a2a-handlers notify=suppressed reason=already-notified sha=$NEW_SHA tick=$tick"
  else
    context="업데이트는 계속 진행되며"
    [ "$tick" = "up-to-date" ] && context="코드는 최신 상태이나"
    notify "self-update ${short} 경고: 설치된 A2A 핸들러 갱신 실패 (${A2A_HANDLER_FAILED_DESTS}) — ${context} 구버전 핸들러가 남아 있을 수 있습니다. 수동: bash scripts/install-a2a-review-handler.sh --dest <dir>. 로그: ~/.claude/state/self-update.log" "a2a-handlers-fail-$NEW_SHA"
    printf '%s\n' "$NEW_SHA" > "$A2A_HANDLER_NOTIFIED_FILE" 2>/dev/null || :
  fi
  say "self-update: warning — installed A2A handler refresh failed (${A2A_HANDLER_FAILED_DESTS}); continuing" >&2
}

if [ "$CHANGED" = "false" ] && [ "$FORCE" != "1" ]; then
  # Pending-activation evidence (#1527) outranks every up-to-date shortcut: an
  # installed-but-unverified generation must be reported, never papered over by
  # "marker == HEAD" plus a healthy OLD runtime. The report path itself never
  # restarts or retries anything.
  PENDING_STATE=0
  PENDING_HEALTH_FAILED=0
  load_pending_activation || PENDING_STATE=$?
  if [ "$PENDING_STATE" = "2" ]; then
    log "pending-activation result=unsafe refusing-up-to-date target=${PENDING_TARGET_SHA:-none}"
    audit "activation-incomplete" "$OLD_SHA" "$NEW_SHA" false true "[]"
    notify "self-update: 활성화 시도 기록(~/.claude/state/self-update.pending-activation.json)이 손상됐거나 안전하지 않습니다. 확인 전까지 이 노드를 최신 상태로 보고하지 않습니다. 로그: ~/.claude/state/self-update.log" "pending-unsafe"
    say "self-update: pending-activation record is corrupt or unsafe; refusing to report up-to-date (inspect $PENDING_ACTIVATION_FILE)" >&2
    exit 14
  fi
  if [ "$PENDING_STATE" = "0" ]; then
    report_pending_activation
    pending_report_rc=$?
    # Reconciled: the installed generation is verified serving and the record
    # is cleared — a settled tick, so the handler refresh runs (#1460).
    if [ "$pending_report_rc" = "0" ]; then a2a_handlers_tick up-to-date; exit 0; fi
    if [ "$pending_report_rc" = "2" ]; then exit 14; fi
    # rc 3: the runtime is DOWN. That is the pre-existing #971 recovery shape
    # (an updated-but-down node), not a healthy-old-runtime masquerade, so the
    # default recovery policy below still applies. PENDING_HEALTH_FAILED keeps
    # that path honest when no recovery restart target is configured.
    PENDING_HEALTH_FAILED=1
  fi
  if detect_interrupted_pending_write; then
    audit "activation-incomplete" "$OLD_SHA" "$NEW_SHA" false true "[]"
    notify "self-update: 활성화 기록 저장이 중단된 흔적이 있습니다 — 마지막 갱신이 재시작 전에 끊겼을 수 있습니다. 서빙 세대 확인이 필요합니다. 로그: ~/.claude/state/self-update.log" "pending-interrupted-$NEW_SHA"
    say "self-update: interrupted pending-activation write detected; refusing to report up-to-date" >&2
    exit 14
  fi
  # Second-slot runtime recovery (#971): code is current, but an earlier
  # chained restart may have failed and left the runtime down. When the
  # operator configured both a health probe and an external restart command,
  # verify runtime health and attempt ONE recovery restart — with the outcome
  # audited and notified, never discarded.
  if hcmd="$(resolve_health_cmd)" && resolve_restart_cmd >/dev/null 2>&1; then
    if run_bounded_operator_cmd "$RESTART_WAIT_SECONDS" "$hcmd"; then
      clear_recovery_failed
      a2a_handlers_tick up-to-date
      log "done result=up-to-date sha=$NEW_SHA runtime=healthy"
      say "self-update: already up to date ($(git -C "$REPO" rev-parse --short HEAD))${A2A_HANDLER_NOTE}"
      exit 0
    fi
    SHORT_CUR="$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null)"
    if same_generation_recovery_failed; then
      SAME_GEN_PTR="$(serving_pointer_target)"
      log "runtime unhealthy at up-to-date tick; recovery restart suppressed reason=same-generation-failed sha=$NEW_SHA pointer=$SAME_GEN_PTR (#2935 C)"
      audit "runtime-down" "$OLD_SHA" "$NEW_SHA" "$CHANGED" true '[{"name":"external-restart","ok":false,"scope":"external","skipped":"same-generation-failed"}]'
      notify "self-update ${SHORT_CUR} 경고: 코드는 최신이나 런타임이 다운 상태입니다. 같은 판(${SAME_GEN_PTR##*/})의 복구 재시작이 이전 틱에 이미 실패해(포인터 되돌림 시도 포함) 다시 띄우지 않았습니다 — 수동 확인 필요. 해제: 새 커밋 반영, 포인터 변경, 또는 ~/.claude/state/self-update.recovery-failed 삭제. 로그: ~/.claude/state/self-update.log" "runtime-down-same-gen-$NEW_SHA"
      say "self-update: code up to date but runtime is DOWN; recovery restart of the same generation already failed — not relaunching it (remove $RECOVERY_FAILED_FILE to retry)" >&2
      exit 7
    fi
    log "runtime unhealthy at up-to-date tick; attempting recovery restart"
    if run_external_restart; then
      clear_recovery_failed
      # A verified successful restart IS activation of the installed
      # generation: a pending record may finally be cleared (no-op if absent).
      if ! clear_pending_activation; then
        KEEP_INSTALL_SNAPSHOT=1
        audit "activation-clear-failed" "$OLD_SHA" "$NEW_SHA" false true "[]"
        notify "self-update ${SHORT_CUR}: 복구 재시작은 성공했지만 활성화 기록 정리에 실패했습니다. 보존된 활성화 기록과 복구 자료를 유지하고 운영자가 원인을 확인해 조정해야 합니다." "pending-clear-fail-$NEW_SHA"
        say "self-update: recovery restart succeeded but the pending-activation record could not be cleared" >&2
        exit 14
      fi
      audit "runtime-recovered" "$OLD_SHA" "$NEW_SHA" "$CHANGED" true '[{"name":"external-restart","ok":true,"scope":"external"}]'
      notify "self-update ${SHORT_CUR}: 코드는 최신이나 런타임 다운 감지 — 외부 재시작으로 복구 완료. ~/.claude/state/self-update.log" "recovered-$NEW_SHA"
      say "self-update: code up to date but runtime was down; recovered via external restart"
      # Recovered and verified healthy: settled up-to-date tick (#1460).
      a2a_handlers_tick up-to-date
      exit 0
    fi
    if [ "$PENDING_STATE" = "0" ]; then
      # Refine the retained evidence with the failed recovery attempt.
      write_pending_activation "recovery-restart-failed" '[{"name":"external-restart","ok":false,"scope":"external"}]' "" || exit 14
    fi
    note_recovery_failed
    audit "runtime-down" "$OLD_SHA" "$NEW_SHA" "$CHANGED" true '[{"name":"external-restart","ok":false,"scope":"external"}]' "$RESTART_FAILURE_JSON"
    FAILURE_SUMMARY="$(restart_failure_summary)"
    notify "self-update ${SHORT_CUR} 경고: 코드는 최신이나 런타임이 다운 상태이며 복구 재시작도 실패했습니다${FAILURE_SUMMARY:+ (${FAILURE_SUMMARY})}. 브리지가 남아있는지 즉시 확인 필요. ~/.claude/state/self-update.log" "runtime-down-$NEW_SHA"
    say "self-update: code up to date but runtime is DOWN and the recovery restart failed" >&2
    exit 7
  fi
  if [ "${PENDING_HEALTH_FAILED:-0}" = "1" ]; then
    audit "activation-incomplete" "$OLD_SHA" "$NEW_SHA" false true "$PENDING_SERVICES"
    notify "self-update: ${PENDING_TARGET_SHA:0:7} 세대 활성화가 확인되지 않은 상태에서 런타임이 건강하지 않고 복구 재시작 대상도 없습니다. 수동 확인 필요. 로그: ~/.claude/state/self-update.log" "pending-$PENDING_TARGET_SHA"
    say "self-update: activation incomplete and runtime unhealthy with no recovery restart configured; not reporting up-to-date" >&2
    exit 14
  fi
  a2a_handlers_tick up-to-date
  log "done result=up-to-date sha=$NEW_SHA"
  say "self-update: already up to date ($(git -C "$REPO" rev-parse --short HEAD))${A2A_HANDLER_NOTE}"
  exit 0
fi

# --- redeploy harness ---------------------------------------------------------
lock_lease   # gate, fetch and reconcile are behind us; restart the 30-minute clock
SETUP_OK=true
if ! snapshot_installed_artifacts; then
  if reset_repo_to_old_sha; then
    audit "artifact-snapshot-failed" "$OLD_SHA" "$NEW_SHA" "$CHANGED" false '[]'
    notify "self-update 실패: 설치본 rollback snapshot 생성 실패. repo는 이전 SHA로 복구했습니다. 로그: ~/.claude/state/self-update.log" "snapshot-fail-$NEW_SHA"
    say "self-update: installed-artifact snapshot failed; repository rolled back before setup" >&2
    exit 6
  fi
  audit "artifact-snapshot-failed-repo-rollback-degraded" "$OLD_SHA" "$NEW_SHA" "$CHANGED" false '[]'
  notify "self-update 중대 실패: snapshot 생성과 repo rollback이 모두 실패했습니다. 로그를 즉시 확인하세요." "snapshot-repo-degraded-$NEW_SHA"
  say "self-update: snapshot failed and repository rollback was degraded" >&2
  exit 9
fi
if ! (cd "$REPO" && bash setup.sh >>"$LOG" 2>&1); then
  SETUP_OK=false
  REPO_ROLLBACK_OK=true
  ARTIFACT_ROLLBACK_OK=true
  reset_repo_to_old_sha || REPO_ROLLBACK_OK=false
  restore_installed_artifacts || ARTIFACT_ROLLBACK_OK=false
  if [ "$REPO_ROLLBACK_OK" = true ] && [ "$ARTIFACT_ROLLBACK_OK" = true ]; then
    audit "setup-failed-rolled-back" "$OLD_SHA" "$NEW_SHA" "$CHANGED" false '[]'
    notify "self-update 실패: setup.sh 오류 — repo와 설치본(Claude 하네스·Codex GitHub 정책 설정)을 ${OLD_SHA:0:7} 상태로 롤백했습니다. 로그: ~/.claude/state/self-update.log" "fail-$NEW_SHA"
    say "self-update: setup.sh failed; rolled back repo and installed artifacts (Claude harness, Codex GitHub policy config) to ${OLD_SHA:0:7}" >&2
    exit 6
  fi
  audit "setup-failed-rollback-degraded" "$OLD_SHA" "$NEW_SHA" "$CHANGED" false '[]'
  KEEP_INSTALL_SNAPSHOT=1
  log "recovery snapshot=$INSTALL_SNAPSHOT_DIR repoRollback=$REPO_ROLLBACK_OK artifactRollback=$ARTIFACT_ROLLBACK_OK"
  notify "self-update 중대 실패: setup.sh 오류 뒤 rollback이 불완전합니다. 로그를 즉시 확인하세요." "rollback-degraded-$NEW_SHA"
  say "self-update: setup failed and rollback was degraded; recovery snapshot retained at $INSTALL_SNAPSHOT_DIR" >&2
  exit 9
fi
if ! bridge_restart_preflight; then
  SETUP_OK=false
  REPO_ROLLBACK_OK=true
  ARTIFACT_ROLLBACK_OK=true
  reset_repo_to_old_sha || REPO_ROLLBACK_OK=false
  restore_installed_artifacts || ARTIFACT_ROLLBACK_OK=false
  if [ "$REPO_ROLLBACK_OK" = true ] && [ "$ARTIFACT_ROLLBACK_OK" = true ]; then
    audit "bridge-config-preflight-failed-rolled-back" "$OLD_SHA" "$NEW_SHA" "$CHANGED" false '[]'
    notify "self-update 실패: bridge runtime config preflight 오류${BRIDGE_SETTINGS_DETAIL:+(브리지가 시작을 거부할 설정 — $BRIDGE_SETTINGS_DETAIL)} — repo와 설치본(Claude 하네스·Codex GitHub 정책 설정)을 ${OLD_SHA:0:7} 상태로 롤백했습니다. 로그: ~/.claude/state/self-update.log" "bridge-config-fail-$NEW_SHA"
    say "self-update: bridge runtime config preflight failed; rolled back before service restart" >&2
    exit 6
  fi
  audit "bridge-config-preflight-failed-rollback-degraded" "$OLD_SHA" "$NEW_SHA" "$CHANGED" false '[]'
  KEEP_INSTALL_SNAPSHOT=1
  log "recovery snapshot=$INSTALL_SNAPSHOT_DIR repoRollback=$REPO_ROLLBACK_OK artifactRollback=$ARTIFACT_ROLLBACK_OK"
  notify "self-update 중대 실패: bridge runtime config 오류 뒤 rollback이 불완전합니다. 로그를 즉시 확인하세요." "bridge-config-rollback-degraded-$NEW_SHA"
  say "self-update: bridge runtime config preflight failed and rollback was degraded" >&2
  exit 9
fi
# Commit the installed generation only after setup AND its rollback-capable
# config preflight succeed. Otherwise rollback leaves a rejected NEW_SHA in
# the marker and a later hand-pulled checkout can incorrectly skip redeploy.
# Keep this before restarts: a runtime failure does not undo installed assets.
# Durable pending evidence precedes advancing the installed marker. On any
# persistence uncertainty stop before restart and keep the recovery snapshot.
if ! write_pending_activation "pending" '[]' "$INSTALL_SNAPSHOT_DIR"; then
  say "self-update: activation evidence could not be persisted; recovery snapshot retained" >&2
  exit 14
fi
if ! printf '%s\n' "$NEW_SHA" > "$INSTALLED_SHA_FILE"; then
  KEEP_INSTALL_SNAPSHOT=1
  say "self-update: installed marker publication failed; activation remains pending" >&2
  exit 14
fi
# The recovery snapshot deliberately outlives setup and the runtime-config
# preflight: a service that fails to come back is exactly when rollback
# material is needed, and deleting it here left that path with nothing to
# restore from. It is removed once the restarts have succeeded (below), so the
# success path keeps its no-residue behavior.

# --- installer re-apply (cron drift repair, #1081 phase 2) --------------------
# Runs only on a changed (or --force) tick: an up-to-date node has the same
# installer bytes it last applied, so gen cannot drift. Doctor still surfaces
# unstamped/legacy entries on every run; the next code change repairs them.
REAPPLY_COUNT=0
REAPPLY_NOTE=""
CRONTAB_CMD="${CCC_SELF_UPDATE_CRONTAB_CMD:-crontab}"
NO_REAPPLY_FILE="$CLAUDE_DIR/self-update.no-reapply"
CRONTAB_SNAP=""
reapply_skip() { log "reapply skipped reason=$1"; }
if [ "${CCC_SELF_UPDATE_REAPPLY:-1}" = "0" ]; then
  reapply_skip env-disabled
elif [ -f "$NO_REAPPLY_FILE" ]; then
  reapply_skip operator-file
elif ! command -v "${CRONTAB_CMD%% *}" >/dev/null 2>&1; then
  reapply_skip no-crontab
elif [ ! -r "$REPO/scripts/lib/installer-gen-stamp.sh" ]; then
  reapply_skip lib-missing
else
  # shellcheck source=/dev/null
  . "$REPO/scripts/lib/installer-gen-stamp.sh"
  for rec in "$STATE_DIR"/install-*.json; do
    [ -f "$rec" ] || continue
    installer="$(jq -r '.installer // empty' "$rec" 2>/dev/null)" || installer=""
    marker="$(jq -r '.marker // empty' "$rec" 2>/dev/null)" || marker=""
    old_gen="$(jq -r '.gen // empty' "$rec" 2>/dev/null)" || old_gen=""
    schema="$(jq -r '.schema // empty' "$rec" 2>/dev/null)" || schema=""
    case "$schema" in ccc.install-record.v1) ;; *) log "reapply skip reason=bad-schema path=$rec"; continue ;; esac
    case "$installer" in
      scripts/install-[A-Za-z0-9._-]*\.sh) ;;
      *) log "reapply skip reason=bad-installer installer=$installer"; continue ;;
    esac
    [ -n "$marker" ] && [ -n "$old_gen" ] && [ -f "$REPO/$installer" ] || {
      log "reapply skip reason=incomplete-record path=$rec"
      continue
    }
    current="$(ccc_installer_gen_stamp_auto "$REPO/$installer" 2>/dev/null)" || current=""
    [ -n "$current" ] || { log "reapply skip reason=stamp-failed installer=$installer"; continue; }
    if [ "$current" = "$old_gen" ]; then
      log "reapply skip reason=current installer=$installer gen=$current"
      continue
    fi
    if [ -z "$CRONTAB_SNAP" ]; then
      CRONTAB_SNAP="$INSTALL_SNAPSHOT_DIR/crontab.before-reapply"
      "$CRONTAB_CMD" -l >"$CRONTAB_SNAP" 2>/dev/null || : >"$CRONTAB_SNAP"
    fi
    mapfile -t rec_argv < <(jq -r '.argv[]' "$rec" 2>/dev/null) || rec_argv=()
    log "reapply begin installer=$installer old=$old_gen new=$current"
    if ! CCC_CRONTAB_CMD="$CRONTAB_CMD" bash "$REPO/$installer" "${rec_argv[@]}" >>"$LOG" 2>&1; then
      "$CRONTAB_CMD" "$CRONTAB_SNAP" >>"$LOG" 2>&1 || true
      KEEP_INSTALL_SNAPSHOT=1
      write_pending_activation "reapply-aborted" '[]' "$INSTALL_SNAPSHOT_DIR" || exit 14
      audit "reapply-failed" "$OLD_SHA" "$NEW_SHA" "$CHANGED" "$SETUP_OK" '[]'
      notify "self-update $(git -C "$REPO" rev-parse --short HEAD): cron 재적용 실패 ($installer) — crontab 복원됨. ~/.claude/state/self-update.log" "reapply-fail-$NEW_SHA"
      say "self-update: installer re-apply failed ($installer); crontab restored" >&2
      exit 12
    fi
    if ! "$CRONTAB_CMD" -l 2>/dev/null | grep -F "$marker" | grep -qF "gen=$current"; then
      "$CRONTAB_CMD" "$CRONTAB_SNAP" >>"$LOG" 2>&1 || true
      KEEP_INSTALL_SNAPSHOT=1
      write_pending_activation "reapply-verify-aborted" '[]' "$INSTALL_SNAPSHOT_DIR" || exit 14
      audit "reapply-verify-failed" "$OLD_SHA" "$NEW_SHA" "$CHANGED" "$SETUP_OK" '[]'
      notify "self-update $(git -C "$REPO" rev-parse --short HEAD): cron 재적용 검증 실패 ($installer) — crontab 복원됨. ~/.claude/state/self-update.log" "reapply-verify-$NEW_SHA"
      say "self-update: installer re-apply did not stamp $marker with $current; crontab restored" >&2
      exit 12
    fi
    REAPPLY_COUNT=$((REAPPLY_COUNT + 1))
    log "reapply ok installer=$installer old=$old_gen new=$current"
  done
  [ "$REAPPLY_COUNT" -gt 0 ] && REAPPLY_NOTE=", cron 재적용 ${REAPPLY_COUNT}건"
fi

# --- installed A2A handler refresh (#2357) ------------------------------------
# Defined above the up-to-date block (#1460), which runs the same step.
a2a_handlers_tick changed

# --- bridge venv rollback (#3185) ----------------------------------------------
# On a systemd node the prepare-cmd is scripts/bridge-venv-generation.sh (#3069):
# it builds the bridge venv for the new lock next to the serving one, verifies
# it (no distribution lost, pip check, import smoke) and points `bridge/venv`
# at it. A generation that passes those checks can still fail at the real start
# or the health check, and the bridge then stayed down until someone ran
# `bridge-venv-generation.sh --rollback` by hand. Now, when a restart fails:
#   - only if THIS activation's prepare moved `bridge/venv` — its state (link
#     target / in-place directory / none) is compared before and after the
#     prepare command. A restart the pre-restart recheck deferred (#2667) is the
#     same activation: the switch is kept in self-update.venv-switch (keyed by
#     target) for the tick that resumes it, and only for that tick;
#   - only if no bridge frontend serves on the new generation: an allowlisted
#     ccc-{telegram,matrix,hande}-bridge unit that came back stays as it is
#     (moving the shared venv under it could break a working bridge), and the
#     external restart path is skipped when its outcome says a bridge is still
#     `available`. Same rule as the Termux pointer rollback (#2935 B);
#   - order with #2935 B: the pointer rollback runs first, inside the restart
#     command; when its outcome reports pointer-rollback-ok/-failed the pointer
#     (code + its own venv) was already moved, so the venv is left alone (one
#     rollback per tick). The two do not meet on one node today: the generation
#     script refuses Termux, and systemd nodes have no bridge-current pointer;
#   - `--rollback` points `bridge/venv` back at venv.prev, then the failed units
#     (or the external restart command) are restarted ONCE more. A rolled-back
#     generation is never rolled back again in the same tick, and a second
#     failure leaves it there (operator decision, like pointer-rollback-failed).
# The result is logged as `recovery=venv-rollback-ok|venv-rollback-failed|
# venv-rollback-skipped reason=…`, added to the audit record as `venv_rollback`
# and to the failure notice. The update still counts as NOT activated (exit 7,
# pending record kept), as with pointer-rollback-ok: the new code then serves on
# the previous dependency set, and the next changed tick builds/switches again.
#   CCC_SELF_UPDATE_VENV_ROLLBACK (1; 0 = off, logged as skipped reason=disabled)
#   CCC_SELF_UPDATE_VENV_ROLLBACK_TIMEOUT_SECONDS (120; the --rollback command)
VENV_SWITCH_FILE="$STATE_DIR/self-update.venv-switch"
VENV_ROLLBACK_TIMEOUT_SECONDS="${CCC_SELF_UPDATE_VENV_ROLLBACK_TIMEOUT_SECONDS:-120}"
case "$VENV_ROLLBACK_TIMEOUT_SECONDS" in ''|*[!0-9]*|0) VENV_ROLLBACK_TIMEOUT_SECONDS=120 ;; esac
VENV_SWITCHED=0; VENV_SWITCH_FROM=""; VENV_SWITCH_TO=""
VENV_ROLLBACK_RESULT=""; VENV_ROLLBACK_REASON=""; VENV_ROLLBACK_NOW=""; VENV_ROLLBACK_FAILED_NAMES=""
bridge_venv_state() { # link:<target> | dir | none
  local v="$REPO/bridge/venv"
  if [ -L "$v" ]; then printf 'link:%s' "$(readlink "$v" 2>/dev/null)"
  elif [ -d "$v" ]; then printf 'dir'
  else printf 'none'; fi
}
venv_label() { # <state> — short name for logs and notices
  case "$1" in
    link:*) local t="${1#link:}"; printf '%s' "${t##*/}" ;;
    dir) printf 'in-place' ;;
    *) printf '%s' "$1" ;;
  esac
}
venv_switch_forget() { rm -f "$VENV_SWITCH_FILE" 2>/dev/null || :; }
venv_switch_note() { # <state before the prepare command>
  local before="$1" after
  after="$(bridge_venv_state)"
  [ "$after" != "$before" ] && [ "${after#link:}" != "$after" ] || return 0
  VENV_SWITCHED=1; VENV_SWITCH_FROM="$before"; VENV_SWITCH_TO="$after"
  printf 'target=%s\nfrom=%s\nto=%s\n' "$NEW_SHA" "$before" "$after" > "$VENV_SWITCH_FILE" 2>/dev/null || :
  log "prepare venv-switched from=$(venv_label "$before") to=$(venv_label "$after") (#3185)"
}
venv_switch_carry() { # resumed deferred restart (#2667): the deferring tick moved the venv
  local t f to
  [ "$VENV_SWITCHED" = 0 ] && [ "$RESUME_DEFERRED_RESTART" = 1 ] && [ -f "$VENV_SWITCH_FILE" ] || return 0
  t="$(sed -n 's/^target=//p' "$VENV_SWITCH_FILE" 2>/dev/null | head -n 1)"
  f="$(sed -n 's/^from=//p' "$VENV_SWITCH_FILE" 2>/dev/null | head -n 1)"
  to="$(sed -n 's/^to=//p' "$VENV_SWITCH_FILE" 2>/dev/null | head -n 1)"
  [ "$t" = "$NEW_SHA" ] && [ -n "$f" ] && [ -n "$to" ] && [ "$(bridge_venv_state)" = "$to" ] || return 0
  VENV_SWITCHED=1; VENV_SWITCH_FROM="$f"; VENV_SWITCH_TO="$to"
  log "venv-switch carried from the deferred tick from=$(venv_label "$f") to=$(venv_label "$to") (#3185)"
}
is_bridge_frontend() { case "${1%.service}" in ccc-telegram-bridge|ccc-matrix-bridge|ccc-hande-bridge) return 0 ;; esac; return 1; }
# venv_rollback_repoint <skip-reason or empty> → 0 repointed (caller restarts
# once more and calls venv_rollback_finish) · 1 not (skipped, failed, or this
# activation did not move the venv — then nothing is recorded at all).
venv_rollback_repoint() {
  local skip="$1" tool="$REPO/scripts/bridge-venv-generation.sh" now after rc
  [ "$VENV_SWITCHED" = 1 ] || return 1
  if [ -z "$skip" ] && [ "${CCC_SELF_UPDATE_VENV_ROLLBACK:-1}" != 1 ]; then skip=disabled; fi
  if [ -z "$skip" ] && [ ! -f "$tool" ]; then skip=no-tool; fi
  now="$(bridge_venv_state)"
  if [ -z "$skip" ] && [ "$now" != "$VENV_SWITCH_TO" ]; then skip=venv-moved; fi
  VENV_ROLLBACK_NOW="$now"
  if [ -n "$skip" ]; then
    VENV_ROLLBACK_RESULT=venv-rollback-skipped; VENV_ROLLBACK_REASON="$skip"
    log "recovery=venv-rollback-skipped reason=$skip venv=$(venv_label "$now") (#3185)"
    return 1
  fi
  lock_lease "$VENV_ROLLBACK_TIMEOUT_SECONDS"
  run_bounded_operator_cmd "$VENV_ROLLBACK_TIMEOUT_SECONDS" "$(printf 'bash %q --rollback --repo %q' "$tool" "$REPO")"; rc=$?
  lock_lease
  after="$(bridge_venv_state)"
  VENV_ROLLBACK_NOW="$after"
  # The previous target must be what the prepare left behind: the old link
  # target, or (first switch) the in-place directory moved to venvs/legacy-*.
  if [ "$rc" -ne 0 ] || [ "$after" = "$now" ] || [ "${after#link:}" = "$after" ] \
     || { [ "${VENV_SWITCH_FROM#link:}" != "$VENV_SWITCH_FROM" ] && [ "$after" != "$VENV_SWITCH_FROM" ]; }; then
    VENV_ROLLBACK_RESULT=venv-rollback-failed; VENV_ROLLBACK_REASON=repoint
    log "recovery=venv-rollback-failed reason=repoint rc=$rc venv=$(venv_label "$after") expected=$(venv_label "$VENV_SWITCH_FROM"): operator decision (#3185)"
    return 1
  fi
  log "venv rolled back $(venv_label "$now") -> $(venv_label "$after"): restarting once more (#3185)"
  return 0
}
venv_rollback_finish() { # <0 = the restart after the rollback succeeded> [failed names]
  if [ "$1" = 0 ]; then
    VENV_ROLLBACK_RESULT=venv-rollback-ok; VENV_ROLLBACK_REASON=""
    log "recovery=venv-rollback-ok restored=$(venv_label "$VENV_ROLLBACK_NOW") failed=$(venv_label "$VENV_SWITCH_TO") (#3185)"
  else
    VENV_ROLLBACK_RESULT=venv-rollback-failed; VENV_ROLLBACK_REASON=restart; VENV_ROLLBACK_FAILED_NAMES="${2:-}"
    log "recovery=venv-rollback-failed reason=restart restored=$(venv_label "$VENV_ROLLBACK_NOW") failed=$(venv_label "$VENV_SWITCH_TO"): left on $(venv_label "$VENV_ROLLBACK_NOW"), operator decision (#3185)"
  fi
}
venv_rollback_json() { # audit extra object ({} when nothing was decided)
  [ -n "$VENV_ROLLBACK_RESULT" ] || { printf '{}'; return 0; }
  jq -nc --arg r "$VENV_ROLLBACK_RESULT" --arg why "$VENV_ROLLBACK_REASON" \
    --arg prev "$(venv_label "$VENV_SWITCH_FROM")" --arg new "$(venv_label "$VENV_SWITCH_TO")" \
    --arg now "$(venv_label "$VENV_ROLLBACK_NOW")" \
    '{venv_rollback: ({result: $r, previous: $prev, new: $new, venv: $now}
       + (if $why == "" then {} else {reason: $why} end))}' 2>/dev/null || printf '{}'
}
venv_rollback_summary() { # Korean phrase for the failure notice (empty when nothing was decided)
  local new now why
  new="$(venv_label "$VENV_SWITCH_TO")"; now="$(venv_label "$VENV_ROLLBACK_NOW")"
  case "$VENV_ROLLBACK_REASON" in
    disabled) why="꺼짐(CCC_SELF_UPDATE_VENV_ROLLBACK=0)" ;;
    no-tool) why="세대 스크립트 없음" ;;
    venv-moved) why="prepare 뒤 venv가 다시 바뀜" ;;
    frontend-serving) why="새 세대로 떠 있는 브리지가 있음" ;;
    bridge-available) why="브리지가 아직 서빙 중" ;;
    no-bridge-failed) why="실패한 유닛이 브리지가 아님" ;;
    pointer-rollback) why="재시작 명령이 포인터 되돌리기를 이미 시도함" ;;
    *) why="$VENV_ROLLBACK_REASON" ;;
  esac
  case "$VENV_ROLLBACK_RESULT" in
    venv-rollback-ok) printf '브리지 venv를 이번에 바뀐 세대(%s)에서 직전 세대(%s)로 되돌려 다시 재시작해 복구됨 — 새 코드가 직전 의존성으로 서빙 중' "$new" "$now" ;;
    venv-rollback-failed)
      if [ "$VENV_ROLLBACK_REASON" = restart ]; then
        printf '브리지 venv를 직전 세대(%s)로 되돌렸으나 다시 재시작해도 실패%s — 직전 세대에 둔 채 멈춤' "$now" "${VENV_ROLLBACK_FAILED_NAMES:+(${VENV_ROLLBACK_FAILED_NAMES})}"
      else
        printf '브리지 venv 되돌리기 실패 — venv는 %s' "$now"
      fi ;;
    venv-rollback-skipped) printf '브리지 venv 되돌림 건너뜀(%s) — venv는 %s 그대로' "$why" "$now" ;;
  esac
}

# --- runtime preparation (#2207 ③) --------------------------------------------
# Termux serves a prepared generation (~/.ccc-node/preparations/<gen>), so a
# fast-forward of the checkout changes nothing until a generation for the new
# SHA is built and the bridge-current pointer moves. The operator's prepare
# command does exactly that (scripts/termux-prepare-generation.sh); it must
# succeed before anything is restarted, or the restart would re-launch the OLD
# generation and the tick would end `activation incomplete (serving-mismatch)`.
PREPARE_JSON='[]'
# #3185: only the tick that resumes a deferred restart may use a recorded switch.
[ "$RESUME_DEFERRED_RESTART" = 1 ] || venv_switch_forget
if { [ "$CHANGED" = "true" ] || [ "$FORCE" = "1" ]; } && pcmd="$(resolve_prepare_cmd)"; then
  venv_before="$(bridge_venv_state)"
  prepare_started=$SECONDS
  for _w in "${PREPARE_BUDGET_WARNINGS[@]}"; do log "prepare budget warning: $_w (budget stays ${PREPARE_COMMAND_TIMEOUT_SECONDS}s)"; done
  log "prepare begin timeout=${PREPARE_COMMAND_TIMEOUT_SECONDS}s source=${PREPARE_BUDGET_SOURCE}${PREPARE_BUDGET_NOTE:+ $PREPARE_BUDGET_NOTE} target=$NEW_SHA"
  prepare_rc=0
  # The budget can be two hours; without a lease the next tick took the lock
  # of this still-running prepare after 30 minutes (#2742).
  lock_lease "$PREPARE_COMMAND_TIMEOUT_SECONDS"
  CCC_SELF_UPDATE_TARGET_SHA="$NEW_SHA" CCC_SELF_UPDATE_PREVIOUS_SHA="$OLD_SHA" CCC_SELF_UPDATE_REPO_DIR="$REPO" \
    run_bounded_operator_cmd "$PREPARE_COMMAND_TIMEOUT_SECONDS" "$pcmd" || prepare_rc=$?
  lock_lease
  log "prepare exit=$prepare_rc elapsed=$((SECONDS - prepare_started))s"
  if [ "$prepare_rc" -ne 0 ]; then
    SHORT_NEW="$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null)"
    PREPARE_JSON='[{"name":"prepare","ok":false,"scope":"external"}]'
    KEEP_INSTALL_SNAPSHOT=1
    write_pending_activation "prepare-failed" "$PREPARE_JSON" "$INSTALL_SNAPSHOT_DIR" || exit 14
    audit "prepare-failed" "$OLD_SHA" "$NEW_SHA" "$CHANGED" "$SETUP_OK" "$PREPARE_JSON" \
      "$(jq -nc --argjson rc "$prepare_rc" --argjson budget "$PREPARE_COMMAND_TIMEOUT_SECONDS" --arg src "$PREPARE_BUDGET_SOURCE" '{prepare_exit:$rc, prepare_budget_seconds:$budget, prepare_budget_source:$src}')"
    log "recovery snapshot=$INSTALL_SNAPSHOT_DIR oldSha=$OLD_SHA reason=prepare-failure"
    notify_activation_incomplete "$NEW_SHA" "self-update ${SHORT_NEW}: 런타임 준비 명령(prepare-cmd)이 실패해(rc=${prepare_rc}) 재시작을 건너뜁니다. 이전 세대가 계속 서빙되며 롤백 자료는 ${INSTALL_SNAPSHOT_DIR}에 있습니다. ~/.claude/state/self-update.log 확인 필요." "prepare-fail-$NEW_SHA"
    say "self-update: prepare command failed (rc=$prepare_rc); restarts skipped, previous generation keeps serving; recovery snapshot retained at $INSTALL_SNAPSHOT_DIR" >&2
    exit 15
  fi
  PREPARE_JSON='[{"name":"prepare","ok":true,"scope":"external"}]'
  venv_switch_note "$venv_before"
fi
venv_switch_carry

# --- failed-restart reason (#2570) ---------------------------------------------
# A restart-failure notice that only says "1 service failed" left the owner
# unable to tell which bridge was down (one node, 2026-10-27: 「한데」 stayed down
# 14.7 h). Name each failed unit plus ONE short line saying why — authored by
# the service manager itself, never the service's own stdout/stderr (which can
# carry anything). The journal match pins the trusted, journald-set `_PID` to
# the manager (PID 1, or the user manager's MainPID) AND the unit field that
# manager stamps on its own messages (UNIT= / USER_UNIT=), limited to this
# restart window. Falls back to `systemctl show` (result=<Result>
# status=<ExecMainStatus>) when the journal yields nothing. Every lookup is
# time-bounded and the line is sanitized (control/format chars dropped,
# whitespace collapsed) and capped, so a hostile unit description cannot
# reshape the notice.
SERVICE_REASON_MAX_CHARS=160
SERVICE_REASON_TIMEOUT_SECONDS=5
# shellcheck disable=SC2016  # Python source, not shell expansions
SERVICE_REASON_PY='
import re, sys, unicodedata
unit, cap, mode = sys.argv[1], int(sys.argv[2]), sys.argv[3]
data = sys.stdin.buffer.read(65536).decode("utf-8", "replace")
def clean(s):
    s = "".join(" " if unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp", "Co", "Cs") else c for c in s)
    return " ".join(s.split())
pick = ""
if mode == "plain":
    pick = clean(data)
else:
    best = {}
    for raw in data.splitlines():
        line = clean(raw)
        if line.startswith(unit + ": "):
            line = line[len(unit) + 2:].strip()
        if not line:
            continue
        # Rank 1 is a specific cause ("Failed to load environment files: ..."):
        # the FIRST one in the window is the root cause, later ones are its
        # consequences ("Failed to run start task"). Lower ranks are
        # generic outcomes, where the latest line is the current state.
        if line.startswith("Failed to start "):
            rank = 4
        elif line.startswith("Failed with result"):
            rank = 3
        elif line.startswith("Failed to run "):
            rank = 2
        elif re.search(r"\b[Ff]ailed (to|at) ", line):
            rank = 1
        elif re.search(r"Main process exited|Start request repeated|[Tt]imed out|[Tt]imeout|[Ee]rror|[Dd]enied|[Nn]ot found|[Ff]atal", line):
            rank = 2
        else:
            continue
        if rank != 1 or rank not in best:
            best[rank] = line
    for rank in (1, 2, 3, 4):
        if rank in best:
            pick = best[rank]
            break
if len(pick) > cap:
    pick = pick[: cap - 1].rstrip() + "\u2026"
sys.stdout.write(pick)
'
sanitize_service_reason() { # <unit> <journal|plain>  (stdin: raw text)
  python3 -c "$SERVICE_REASON_PY" "$1" "$SERVICE_REASON_MAX_CHARS" "$2" 2>/dev/null || :
}
service_failure_reason() { # <unit> <system|user> <since-epoch>
  local unit="$1" scope="$2" since="$3" raw="" reason="" mgr_pid="" key val
  local result="" status="" load=""
  local -a tprefix=() sargs=() match=()
  command -v timeout >/dev/null 2>&1 \
    && tprefix=(timeout --kill-after=1 "$SERVICE_REASON_TIMEOUT_SECONDS")
  if [ "$scope" = user ]; then
    sargs=(--user)
    mgr_pid="$(${tprefix[@]+"${tprefix[@]}"} "$SYSTEMCTL" show -p MainPID --value "user@$(id -u).service" 2>/dev/null | head -n1)"
    [[ "$mgr_pid" =~ ^[1-9][0-9]*$ ]] && match=("_PID=$mgr_pid" "USER_UNIT=$unit")
  else
    match=(_PID=1 "UNIT=$unit")
  fi
  if [ "${#match[@]}" -gt 0 ]; then
    raw="$(${tprefix[@]+"${tprefix[@]}"} "$JOURNALCTL" --no-pager --quiet -o cat \
      --since "@$since" -n 20 "${match[@]}" 2>/dev/null | head -c 65536)"
    [ -n "$raw" ] && reason="$(printf '%s\n' "$raw" | sanitize_service_reason "$unit" journal)"
  fi
  if [ -z "$reason" ]; then
    while IFS='=' read -r key val; do
      case "$key" in
        Result) result="$val" ;;
        ExecMainStatus) status="$val" ;;
        LoadState) load="$val" ;;
      esac
    done < <(${tprefix[@]+"${tprefix[@]}"} "$SYSTEMCTL" ${sargs[@]+"${sargs[@]}"} show \
      -p Result,ExecMainStatus,LoadState "$unit" 2>/dev/null | head -n 10)
    if [ -n "$result$status" ]; then
      raw="result=${result:-?} status=${status:-?}"
      [ -n "$load" ] && [ "$load" != loaded ] && raw="load=$load $raw"
      reason="$(printf '%s' "$raw" | sanitize_service_reason "$unit" plain)"
    fi
  fi
  printf '%s' "$reason"
}

# --- post-restart stability window (#2742) --------------------------------------
# See the header "Stability window" paragraph. Properties systemd does not
# report (a non-service unit, an old systemd) are skipped, so the window then
# degrades to the is-active poll instead of failing a healthy unit.
service_restart_marks() { # <unit> <system|user> — prints "<NRestarts>|<ActiveEnterTimestampMonotonic>"
  local unit="$1" scope="$2" key val n="" t=""
  local -a sargs=()
  [ "$scope" = user ] && sargs=(--user)
  while IFS='=' read -r key val; do
    case "$key" in
      NRestarts) n="$val" ;;
      ActiveEnterTimestampMonotonic) t="$val" ;;
    esac
  done < <("$SYSTEMCTL" ${sargs[@]+"${sargs[@]}"} show \
    -p NRestarts,ActiveEnterTimestampMonotonic "$unit" 2>/dev/null | head -n 10)
  printf '%s|%s' "$n" "$t"
}
# 0 = the unit stayed up for the whole window (or the window is off);
# 1 = it did not, and RESTART_UNSTABLE_REASON says how.
service_restart_stable() { # <unit> <system|user>
  local unit="$1" scope="$2" marks base_n base_t n t i=0
  local -a sargs=()
  RESTART_UNSTABLE_REASON=""
  [ "$RESTART_STABLE_SECONDS" -gt 0 ] || return 0
  [ "$scope" = user ] && sargs=(--user)
  marks="$(service_restart_marks "$unit" "$scope")"
  base_n="${marks%%|*}"; base_t="${marks#*|}"
  while [ "$i" -lt "$RESTART_STABLE_SECONDS" ]; do
    sleep 1
    i=$((i + 1))
    if ! "$SYSTEMCTL" ${sargs[@]+"${sargs[@]}"} is-active --quiet "$unit" 2>/dev/null; then
      RESTART_UNSTABLE_REASON="재시작 ${i}초 뒤 active 상태가 아님"
      return 1
    fi
    marks="$(service_restart_marks "$unit" "$scope")"
    n="${marks%%|*}"; t="${marks#*|}"
    if [[ "$base_n" =~ ^[0-9]+$ ]] && [[ "$n" =~ ^[0-9]+$ ]] && [ "$n" -gt "$base_n" ]; then
      RESTART_UNSTABLE_REASON="재시작 후 ${i}초 안에 systemd가 다시 띄움 (NRestarts ${base_n}→${n})"
      return 1
    fi
    if [[ "$base_t" =~ ^[1-9][0-9]*$ ]] && [[ "$t" =~ ^[1-9][0-9]*$ ]] && [ "$t" != "$base_t" ]; then
      RESTART_UNSTABLE_REASON="재시작 후 ${i}초 안에 다시 시작됨 (active 진입 시각 변경)"
      return 1
    fi
  done
  return 0
}

# --- pre-restart idle recheck (#2667) ------------------------------------------
# The first gate ran before fetch; everything since (setup, reapply, prepare)
# took time in which a new turn may have been admitted. Look again right before
# the first restart. See the header "Pre-restart recheck" paragraph.
gated_health_file_present() {
  [ -f "$HEALTH_FILE" ] && return 0
  service_allowlisted ccc-matrix-bridge && [ -f "$MATRIX_HEALTH_FILE" ] && return 0
  service_allowlisted ccc-hande-bridge && [ -f "$HANDE_HEALTH_FILE" ] && return 0
  return 1
}
pre_restart_idle_recheck() {
  local kind="" reason label now since waited deferrals
  [ "$FORCE" = "1" ] && return 0
  [ "$IDLE_GATE_CAP_PROCEEDED" = "1" ] && return 0
  if [ "$PRE_RESTART_SETTLE_SECONDS" -gt 0 ] && gated_health_file_present; then
    # One bridge reporting interval, so a turn admitted just before this point
    # has reached health.json (or already finished).
    sleep "$PRE_RESTART_SETTLE_SECONDS"
  fi
  if reason="$(bridge_is_busy)"; then
    kind=bridge
  elif reason="$(worker_is_busy)"; then
    kind=worker
  fi
  [ -n "$kind" ] || return 0
  label="bridge"; [ "$kind" = worker ] && label="a2a worker"
  now="$(date +%s)"
  since=""
  load_pending_activation && since="$PENDING_STARTED_EPOCH"
  case "$since" in ''|*[!0-9]*) since="$now" ;; esac
  waited=$(( now - since ))
  deferrals="$(restart_defer_count "$NEW_SHA")"
  if [ "$waited" -ge "$MAX_DEFER_SECONDS" ] && [ "$deferrals" -ge "$MIN_DEFER_TICKS" ]; then
    log "proceed reason=defer-cap-exceeded stage=pre-restart waited=${waited}s deferrals=$deferrals $reason"
    say "self-update: $label busy before restart but activation waited ${waited}s ≥ ${MAX_DEFER_SECONDS}s cap after $deferrals deferred restart(s) — proceeding"
    return 0
  fi
  deferrals=$((deferrals + 1))
  printf '%s %s\n' "$NEW_SHA" "$deferrals" > "$RESTART_DEFER_COUNT_FILE" 2>/dev/null
  # Code and harness are installed; only the restart is postponed. Keep the
  # recovery snapshot with the record so the resumed tick can still roll back.
  KEEP_INSTALL_SNAPSHOT=1
  write_pending_activation "restart-deferred-busy" "$PREPARE_JSON" "$INSTALL_SNAPSHOT_DIR" || exit 14
  # The record keeps the FIRST attempt's snapshot for a target (helper
  # `write`). A resumed run's own snapshot (taken of already-new artifacts) is
  # then referenced by nothing; let the EXIT trap remove it instead of leaking
  # one directory per repeated deferral.
  if load_pending_activation && [ -n "$PENDING_SNAPSHOT" ] \
     && [ "$PENDING_SNAPSHOT" != "$INSTALL_SNAPSHOT_DIR" ]; then
    KEEP_INSTALL_SNAPSHOT=0
  fi
  log "deferred reason=${kind}-busy stage=pre-restart $reason waited=${waited}s deferrals=$deferrals target=$NEW_SHA"
  audit "activation-deferred" "$OLD_SHA" "$NEW_SHA" "$CHANGED" "$SETUP_OK" "$PREPARE_JSON" \
    "$(jq -nc --arg k "$kind" '{deferred_stage:"pre-restart", busy_kind:$k}')"
  say "self-update: $label busy ($reason) right before restart — restart deferred; ${NEW_SHA:0:7} is installed and the next tick restarts into it"
  exit 8
}
pre_restart_idle_recheck

# --- restart allowlisted services ----------------------------------------------
lock_lease
SERVICES_JSON="$PREPARE_JSON"
FAILED_NAMES=""
FAILED=0
RESTARTED=0
FAILED_ENTRIES=()      # "<scope>:<unit>" of each failed unit (#3185 restarts them again)
OK_FRONTENDS=""; FAILED_FRONTENDS=""
restart_service_entry() { # <allowlist line> — restart one unit and record the result
  local svc="$1" scope=system ok attempt restart_since i unstable reason
  local -a systemctl_scope_args=()
  svc="${svc%%#*}"; svc="$(printf '%s' "$svc" | tr -d '[:space:]')"
  [ -n "$svc" ] || return 0
  case "$svc" in
    user:*) scope=user; svc="${svc#user:}" ;;
    system:*) svc="${svc#system:}" ;;
  esac
  if [ -z "$svc" ] || ! printf '%s' "$svc" | grep -Eq '^[A-Za-z0-9@._:-]+$'; then
    log "service skipped reason=invalid-name name=$svc"
    return 0
  fi
  [ "$scope" = user ] && systemctl_scope_args+=(--user)
  ok=false
  attempt=0
  restart_since="$(date +%s)"
  while [ "$attempt" -lt 2 ]; do
    attempt=$((attempt + 1))
    if "$SYSTEMCTL" "${systemctl_scope_args[@]}" restart "$svc" >>"$LOG" 2>&1; then
      ok=true
      i=0
      until "$SYSTEMCTL" "${systemctl_scope_args[@]}" is-active --quiet "$svc" 2>/dev/null; do
        i=$((i + 1)); [ "$i" -ge 10 ] && { ok=false; break; }
        sleep 1
      done
    fi
    [ "$ok" = "true" ] && break
    [ "$attempt" -lt 2 ] && log "service retry name=$svc attempt=$attempt scope=$scope"
  done
  # Active once is not active for good (#2742). A unit that falls over inside
  # the window is not restarted again: a second restart of a crash-looping
  # unit only repeats the outage.
  unstable=""
  if [ "$ok" = "true" ] && ! service_restart_stable "$svc" "$scope"; then
    ok=false
    unstable="$RESTART_UNSTABLE_REASON"
    log "service unstable name=$svc scope=$scope window=${RESTART_STABLE_SECONDS}s detail=$unstable"
  fi
  if [ "$ok" = "true" ]; then
    RESTARTED=$((RESTARTED + 1))
    is_bridge_frontend "$svc" && OK_FRONTENDS="${OK_FRONTENDS:+$OK_FRONTENDS }$svc"
    SERVICES_JSON="$(printf '%s' "$SERVICES_JSON" | jq -c --arg n "$svc" --arg s "$scope" --argjson ok "$ok" '. + [{name:$n, ok:$ok, scope:$s}]')"
    log "service name=$svc ok=$ok scope=$scope"
  else
    FAILED=$((FAILED + 1))
    FAILED_ENTRIES+=("$scope:$svc")
    is_bridge_frontend "$svc" && FAILED_FRONTENDS="${FAILED_FRONTENDS:+$FAILED_FRONTENDS }$svc"
    reason="$(service_failure_reason "$svc" "$scope" "$restart_since")"
    if [ -n "$unstable" ]; then
      # The unit may be up again at this instant, so the Result/ExecMainStatus
      # fallback can read "success" — that is not the cause; keep the journal
      # line when there is one.
      case "$reason" in result=success*) reason="" ;; esac
      reason="${unstable}${reason:+; $reason}"
    fi
    SERVICES_JSON="$(printf '%s' "$SERVICES_JSON" | jq -c --arg n "$svc" --arg s "$scope" --argjson ok "$ok" --arg r "$reason" --arg u "$unstable" '. + [{name:$n, ok:$ok, scope:$s} + (if $r == "" then {} else {reason:$r} end) + (if $u == "" then {} else {unstable:true} end)]')"
    log "service name=$svc ok=$ok scope=$scope reason=${reason:-unknown}"
    FAILED_NAMES="${FAILED_NAMES:+$FAILED_NAMES, }${svc} (${reason:-사유 미확인})"
  fi
}
if [ -f "$SERVICES_FILE" ]; then
  while IFS= read -r svc; do
    restart_service_entry "$svc"
  done < "$SERVICES_FILE"
else
  log "restart skipped reason=no-services-file path=$SERVICES_FILE"
fi

# #3185: this activation moved bridge/venv and a unit did not come back. With no
# bridge frontend serving, point the venv back once and restart the failed units
# once more. The first pass decides the outcome (still a failed activation); the
# retried units' audit entries are replaced by their second-pass result.
if [ "$FAILED" -gt 0 ] && [ "$VENV_SWITCHED" = 1 ]; then
  venv_skip=""
  if [ -z "$FAILED_FRONTENDS" ]; then venv_skip=no-bridge-failed
  elif [ -n "$OK_FRONTENDS" ]; then venv_skip=frontend-serving
  fi
  if venv_rollback_repoint "$venv_skip"; then
    first_json="$SERVICES_JSON"; first_failed=$FAILED; first_names="$FAILED_NAMES"; first_restarted=$RESTARTED
    retry_entries=("${FAILED_ENTRIES[@]}")
    SERVICES_JSON='[]'; FAILED=0; FAILED_NAMES=""; FAILED_ENTRIES=()
    for entry in "${retry_entries[@]}"; do restart_service_entry "$entry"; done
    venv_rollback_finish "$FAILED" "$(printf '%s' "$FAILED_NAMES" | sed 's/ ([^)]*)//g')"
    SERVICES_JSON="$(jq -nc --argjson a "$first_json" --argjson b "$SERVICES_JSON" \
      '($b | map(.name)) as $r | ($a | map(select(.ok or ((.name as $n | $r | index($n)) == null)))) + ($b | map(. + {venv_rollback: true}))' 2>/dev/null)" \
      || SERVICES_JSON="$first_json"
    FAILED=$first_failed; FAILED_NAMES="$first_names"; RESTARTED=$first_restarted
  fi
fi

SHORT_NEW="$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null)"
if [ "$FAILED" -gt 0 ]; then
  # Half-apply: the harness is on NEW_SHA but a service did not come back.
  # Rolling the fleet back automatically is an operator policy decision, not
  # this script's to make, so keep the recovery snapshot and name it — the
  # previous code deleted it before the restarts ran, leaving nothing to
  # recover from. The one automatic step is the bridge venv generation this
  # activation switched (#3185, above); the code stays on NEW_SHA either way.
  KEEP_INSTALL_SNAPSHOT=1
  venv_switch_forget
  write_pending_activation "restart-failed" "$SERVICES_JSON" "$INSTALL_SNAPSHOT_DIR" || exit 14
  audit "restart-failures" "$OLD_SHA" "$NEW_SHA" "$CHANGED" "$SETUP_OK" "$SERVICES_JSON" "$(venv_rollback_json)"
  log "recovery snapshot=$INSTALL_SNAPSHOT_DIR oldSha=$OLD_SHA reason=restart-failure"
  VENV_SUMMARY="$(venv_rollback_summary)"
  notify_activation_incomplete "$NEW_SHA" "self-update ${SHORT_NEW}: 서비스 ${FAILED}개 재시작 실패 — ${FAILED_NAMES} (${RESTARTED}개 성공, 재시도 후).${VENV_SUMMARY:+ ${VENV_SUMMARY}.} 롤백 자료 보존: ${INSTALL_SNAPSHOT_DIR}. ~/.claude/state/self-update.log 확인 필요." "fail-$NEW_SHA"
  say "self-update: updated to $SHORT_NEW but $FAILED service(s) failed to restart; recovery snapshot retained at $INSTALL_SNAPSHOT_DIR" >&2
  exit 7
fi
# Per #910: code changed but NO service was restarted (services allowlist file
# missing or empty). With an operator-configured external restart command
# (#971, e.g. Termux start.sh), run it HERE — inside the audit/notify boundary
# — instead of letting a hand-chained cron line discard its failure. Success
# falls through to the shared snapshot-cleanup/ok path; failure keeps the
# recovery snapshot, notifies, and exits non-zero. Without a configured
# command, report degraded (not ok) and exit non-zero so it cannot read as
# success.
if { [ "$CHANGED" = "true" ] || [ "$FORCE" = "1" ]; } && [ "$RESTARTED" -eq 0 ]; then
  if resolve_restart_cmd >/dev/null 2>&1; then
    run_external_restart; restart_rc=$?
    if [ "$restart_rc" -eq 2 ]; then
      # Hand-off to a detached follower (#2626): code is installed, part of the
      # runtime still serves the old generation until the frontend is idle.
      # Record it as deferred — the next tick reconciles against the serving
      # generation (#1527) — and tell the owner once, without the failure alarm.
      KEEP_INSTALL_SNAPSHOT=1
      SERVICES_JSON="$(printf '%s' "$SERVICES_JSON" | jq -c '. + [{"name":"external-restart","ok":false,"scope":"external","deferred":true}]')"
      write_pending_activation "external-restart-deferred" "$SERVICES_JSON" "$INSTALL_SNAPSHOT_DIR" || exit 14
      log "pending-activation result=deferred reason=follower-pending target=$NEW_SHA frontends=$RESTART_DEFERRED_SUMMARY"
      audit "activation-deferred" "$OLD_SHA" "$NEW_SHA" "$CHANGED" "$SETUP_OK" "$SERVICES_JSON" "$(jq -nc --arg f "$RESTART_DEFERRED_SUMMARY" '{deferred_frontends: $f}')"
      notify_activation_incomplete "$NEW_SHA" "self-update ${SHORT_NEW}: 코드 갱신·재시작 명령은 끝났고, 작업 중이던 프런트엔드(${RESTART_DEFERRED_SUMMARY})는 분리 follower가 유휴해지면 재시작합니다. 실패가 아니라 보류이며 다음 틱이 서빙 세대로 확인합니다. 롤백 자료: ${INSTALL_SNAPSHOT_DIR}" "deferred-$NEW_SHA" hold
      say "self-update: updated to $SHORT_NEW; restart deferred to a follower for $RESTART_DEFERRED_SUMMARY — activation is verified on the next tick" >&2
      exit 14
    fi
    if [ "$restart_rc" -eq 0 ]; then
      RESTARTED=1
      SERVICES_JSON="$(printf '%s' "$SERVICES_JSON" | jq -c '. + [{"name":"external-restart","ok":true,"scope":"external"}]')"
      if serving_head="$(serving_head_since "$RESTART_BEGIN_EPOCH")"; then
        if [ "$serving_head" != "$NEW_SHA" ]; then
          KEEP_INSTALL_SNAPSHOT=1
          write_pending_activation "external-restart-serving-mismatch" "$SERVICES_JSON" "$INSTALL_SNAPSHOT_DIR" || exit 14
          log "pending-activation result=incomplete reason=serving-mismatch target=$NEW_SHA serving=$serving_head"
          audit "activation-incomplete" "$OLD_SHA" "$NEW_SHA" "$CHANGED" "$SETUP_OK" "$SERVICES_JSON"
          log "recovery snapshot=$INSTALL_SNAPSHOT_DIR oldSha=$OLD_SHA reason=serving-mismatch"
          notify_activation_incomplete "$NEW_SHA" "self-update ${SHORT_NEW}: 외부 재시작은 성공했지만 재시작된 브리지가 이전 세대(${serving_head:0:7})를 서빙 중입니다 — 설치 목표 ${SHORT_NEW}와 다릅니다. 재시작 명령이 고정된 prepared 런타임 세대를 띄우는지 확인하고, 새 세대를 준비(termux_prepare)·전환해야 합니다. 활성화로 기록하지 않았습니다. 로그: ~/.claude/state/self-update.log" "pending-$NEW_SHA"
          say "self-update: external restart succeeded but the bridge serves ${serving_head:0:7}, not ${SHORT_NEW}; activation incomplete" >&2
          exit 14
        fi
        log "external-restart serving=$serving_head matches target"
      else
        log "external-restart serving-generation unknown (no fresh runtime_generation in health); accepted on restart+health"
      fi
      log "external-restart ok; proceeding to cleanup"
    else
      KEEP_INSTALL_SNAPSHOT=1
      SERVICES_JSON="$(printf '%s' "$SERVICES_JSON" | jq -c '. + [{"name":"external-restart","ok":false,"scope":"external"}]')"
      # #3185: the restart command's own recovery (#2935 B pointer rollback)
      # ran first; leave the venv alone when it moved the pointer or a bridge
      # still answers, otherwise point the venv back and run the command once more.
      if [ "$VENV_SWITCHED" = 1 ]; then
        first_failure_json="$RESTART_FAILURE_JSON"
        venv_skip=""
        case "$(printf '%s' "$RESTART_FAILURE_JSON" | jq -r '.restart_outcome.recovery // ""' 2>/dev/null)" in
          pointer-rollback-ok|pointer-rollback-failed) venv_skip=pointer-rollback ;;
        esac
        if [ -z "$venv_skip" ] && [ "$(printf '%s' "$RESTART_FAILURE_JSON" | jq -r '.restart_outcome.serving // ""' 2>/dev/null)" = available ]; then
          venv_skip=bridge-available
        fi
        if venv_rollback_repoint "$venv_skip"; then
          run_external_restart; retry_rc=$?
          venv_rollback_finish "$retry_rc" "external-restart rc=$retry_rc"
          SERVICES_JSON="$(printf '%s' "$SERVICES_JSON" | jq -c --argjson ok "$([ "$retry_rc" = 0 ] && echo true || echo false)" '. + [{"name":"external-restart","ok":$ok,"scope":"external","venv_rollback":true}]')"
        fi
        RESTART_FAILURE_JSON="$first_failure_json"
      fi
      venv_switch_forget
      write_pending_activation "external-restart-failed" "$SERVICES_JSON" "$INSTALL_SNAPSHOT_DIR" || exit 14
      failure_extra="$RESTART_FAILURE_JSON"
      [ -n "$failure_extra" ] || failure_extra='{}'
      failure_extra="$(jq -nc --argjson a "$failure_extra" --argjson b "$(venv_rollback_json)" '$a + $b' 2>/dev/null)" \
        || failure_extra="$RESTART_FAILURE_JSON"
      audit "restart-failures" "$OLD_SHA" "$NEW_SHA" "$CHANGED" "$SETUP_OK" "$SERVICES_JSON" "$failure_extra"
      log "recovery snapshot=$INSTALL_SNAPSHOT_DIR oldSha=$OLD_SHA reason=external-restart-failure"
      FAILURE_SUMMARY="$(restart_failure_summary)"
      VENV_SUMMARY="$(venv_rollback_summary)"
      FAILURE_SUMMARY="${FAILURE_SUMMARY}${FAILURE_SUMMARY:+${VENV_SUMMARY:+; }}${VENV_SUMMARY}"
      notify_activation_incomplete "$NEW_SHA" "self-update ${SHORT_NEW}: 코드 갱신 후 외부 재시작 명령이 실패했습니다${FAILURE_SUMMARY:+ (${FAILURE_SUMMARY})} — 브리지가 남아있는지 즉시 확인 필요. 롤백 자료 보존: ${INSTALL_SNAPSHOT_DIR}. ~/.claude/state/self-update.log" "fail-$NEW_SHA"
      say "self-update: updated to $SHORT_NEW but the external restart command failed; recovery snapshot retained at $INSTALL_SNAPSHOT_DIR" >&2
      exit 7
    fi
  else
    KEEP_INSTALL_SNAPSHOT=1
    write_pending_activation "degraded-no-restart-target" "$SERVICES_JSON" "$INSTALL_SNAPSHOT_DIR" || exit 14
    audit "degraded-no-services" "$OLD_SHA" "$NEW_SHA" "$CHANGED" "$SETUP_OK" "$SERVICES_JSON"
    notify "self-update ${SHORT_NEW}: 코드 갱신됐으나 재시작된 서비스 없음 (허용목록 누락/비어있음 의심). 실행 중 프로세스가 옛 코드일 수 있음 — self-update.services 확인 필요. ~/.claude/state/self-update.log" "degraded-$NEW_SHA"
    say "self-update: degraded — ${OLD_SHA:0:7} → ${SHORT_NEW}, services restarted: 0 (no allowlisted services; runtime may be stale)" >&2
    exit 11
  fi
fi

# Verified activation (#1527): every allowlisted restart came back active, or
# the operator's external restart command and its health probe passed. The
# attempt record was evidence until proven; only now may it be cleared. A
# failed clear is fail-closed — the next unchanged tick would otherwise
# re-report an activation that actually completed.
clear_recovery_failed
venv_switch_forget
if ! clear_pending_activation; then
  KEEP_INSTALL_SNAPSHOT=1
  audit "activation-clear-failed" "$OLD_SHA" "$NEW_SHA" "$CHANGED" "$SETUP_OK" "$SERVICES_JSON"
  notify "self-update ${SHORT_NEW}: 활성화는 완료됐지만 시도 기록 정리에 실패했습니다. 보존된 활성화 기록과 복구 자료를 유지하고 운영자가 원인을 확인해 조정해야 합니다." "pending-clear-fail-$NEW_SHA"
  say "self-update: activation completed but the pending-activation record could not be cleared; not reporting clean success" >&2
  exit 14
fi

if ! rm -rf -- "$INSTALL_SNAPSHOT_DIR"; then
  # Do not turn a failed private-snapshot cleanup into a reported success.
  # Keep the path available to the operator (and prevent the EXIT trap from
  # hiding the original failure with an unobserved second attempt).
  KEEP_INSTALL_SNAPSHOT=1
  audit "snapshot-cleanup-failed" "$OLD_SHA" "$NEW_SHA" "$CHANGED" "$SETUP_OK" "$SERVICES_JSON"
  log "recovery snapshot=$INSTALL_SNAPSHOT_DIR oldSha=$OLD_SHA reason=cleanup-failure"
  notify "self-update ${SHORT_NEW}: 서비스 재시작은 완료됐으나 복구 스냅샷 정리에 실패했습니다. 잔존 경로: ${INSTALL_SNAPSHOT_DIR}. ~/.claude/state/self-update.log 확인 필요." "snapshot-cleanup-fail-$NEW_SHA"
  say "self-update: recovery snapshot cleanup failed; retained path: $INSTALL_SNAPSHOT_DIR" >&2
  exit 10
fi
INSTALL_SNAPSHOT_DIR=""
# A resumed deferred restart (#2667) also owns the snapshot the deferring run
# kept (taken before that run's setup, i.e. the real pre-update artifacts).
# Activation is verified, so it is no longer needed. Only a private rollback
# directory of this state dir is ever removed.
RESUME_NOTE=""
if [ "$RESUME_DEFERRED_RESTART" = "1" ]; then
  RESUME_NOTE=" (보류됐던 재시작 완료)"
  case "$RESUME_SNAPSHOT" in
    "$STATE_DIR"/self-update-install-rollback.*)
      if [ -d "$RESUME_SNAPSHOT" ] && [ ! -L "$RESUME_SNAPSHOT" ]; then
        rm -rf -- "$RESUME_SNAPSHOT" || log "warn deferred-restart snapshot cleanup failed path=$RESUME_SNAPSHOT"
      fi
      ;;
  esac
fi

audit "ok" "$OLD_SHA" "$NEW_SHA" "$CHANGED" "$SETUP_OK" "$SERVICES_JSON"
if [ "$CHANGED" = "true" ]; then
  notify "self-update 완료: ${OLD_SHA:0:7} → ${SHORT_NEW}, 서비스 ${RESTARTED}개 재시작${REAPPLY_NOTE}${A2A_HANDLER_NOTE}${RESUME_NOTE}." "ok-$NEW_SHA" info
fi
say "self-update: ok (${OLD_SHA:0:7} → ${SHORT_NEW}, services restarted: $RESTARTED${REAPPLY_NOTE}${A2A_HANDLER_NOTE}${RESUME_NOTE:+, deferred restart resumed})"
exit 0
