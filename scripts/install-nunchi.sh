#!/usr/bin/env bash
# install-nunchi.sh (#816) — opt-in enable/disable for the nunchi memory
# shadow pilot. The hook tree (claude/hooks/nunchi/) is deployed to every
# node by setup.sh but is a no-op until state/nunchi.mode is "on".
#
#   install-nunchi.sh --apply              # auto-detect live provider
#   install-nunchi.sh --apply --codex      # explicit Codex override
#   install-nunchi.sh --apply --claude     # explicit Claude override
#   install-nunchi.sh --apply --piri       # explicit Piri override
#   install-nunchi.sh --apply --danso      # explicit Danso override (#1698)
#   install-nunchi.sh --apply --piri --audience-scoped /absolute/audience/root
#   install-nunchi.sh --apply --claude --audience-scoped /absolute/audience/root
#                                            # routed per session via the bridge's
#                                            # session_id->audience sidecar (#1921)
#   install-nunchi.sh --apply --danso --audience-scoped /absolute/audience/root
#                                            # mirrors the bridge's own extractions
#                                            # into each room's store (#3372)
#   install-nunchi.sh --apply --judge    # + daily review-queue judge batch (#1204)
#   install-nunchi.sh --apply --judge-apply  # judge batch in APPLY mode — MUTATES
#                                            # the fact store; implies --judge and
#                                            # needs fresh per-node approval (#1264)
#   install-nunchi.sh --apply --wiki-promote # + weekly fleet-fact → wiki-candidates
#                                            # batch (#1447); always dry-run on cron
#   install-nunchi.sh --apply --wiki-promote-apply # + queue APPLY — MUTATES the
#                                            # wiki-candidates queue; implies
#                                            # --wiki-promote, needs fresh approval
#   install-nunchi.sh --apply --conflict-sweep # + daily implicit-conflict sweep
#                                            # (#2479); flags review=1 only, never closes
#   install-nunchi.sh --apply --verbatim-backend both
#                                            # + daily gotgan refresh beside the
#                                            # MemPalace sweep (#2331 P3-2, #2850);
#                                            # `gotgan` drops the MemPalace sweep,
#                                            # `mempalace` (default) is unchanged
#   install-nunchi.sh --apply --verbatim-backend gotgan --gotgan-vector-url http://127.0.0.1:18450
#                                            # + vector score from an embedding
#                                            # server on this machine (#3326)
#   install-nunchi.sh --apply --danso --gotgan-only --danso-state-dir /absolute/state/dir
#                                            # only the hourly gotgan refresh; nunchi
#                                            # itself stays off (#3339)
#   install-nunchi.sh --apply --target-user gongmyoung
#   install-nunchi.sh --apply --claude --keep-optins
#                                            # re-apply and carry forward every
#                                            # opt-in the previous install recorded
#   install-nunchi.sh --apply --claude --allow-drop-optins
#                                            # acknowledge that recorded opt-ins
#                                            # missing from this command are dropped
#   install-nunchi.sh --remove             # mode off + managed cron/hook removal
#   install-nunchi.sh                      # status
#
# Opt-in drop guard (#2759): --apply rewrites every managed cron line from the
# flags of THIS invocation, and the install record that self-update replays is
# rewritten with them. A re-run that omits an opt-in the previous install
# recorded (--judge, --judge-apply, --wiki-promote, --wiki-promote-apply,
# --conflict-sweep, --verbatim-backend, --audience-scoped, --gotgan-run-bytes,
# --gotgan-python, --gotgan-vector-url, --gotgan-only, --danso-state-dir) would
# therefore remove it for good, silently. --apply now
# refuses (exit 5, nothing changed) and prints the dropped opt-ins plus the
# command that keeps them, unless --keep-optins or --allow-drop-optins is
# given. Without --apply the same warning is printed and status runs as usual.
# A missing, unreadable or malformed record never blocks an install.
#
# Claude retains the standalone SessionStart hook and reuses the Session
# Distiller output (zero LLM cost). Codex and Piri keep supplementary nunchi
# per-new-session extractors (codex exec / Piri print mode); the main bridge
# distill journal separately owns replay-safe memory sinks.
# Provider changes remove the other path so one runtime never injects the same
# node-global snapshot twice. Managed cron lines carry a `gen=h_<sha256:12>`
# stamp of this script's content (#1081) so ccc-doctor can tell when the
# installed entries were rendered by an older installer.
set -euo pipefail

# Standalone or re-applied from a HOME-less launcher (#2275): `$HOME` below is a
# `set -u` fatal without this. Bash's tilde falls back to the passwd entry when
# HOME is unset (Termux has no getent); a HOME the caller set is kept as is.
if [ -z "${HOME:-}" ]; then
  _nunchi_home="$(printf '%s' ~)"
  [ -n "$_nunchi_home" ] && [ "$_nunchi_home" != "~" ] || _nunchi_home=/root
  export HOME="$_nunchi_home"
  unset _nunchi_home
fi

ACTION="status"
PROVIDER="${CCC_NUNCHI_PROVIDER:-auto}"
TARGET_USER="${CCC_NUNCHI_TARGET_USER:-}"
JUDGE="${CCC_NUNCHI_JUDGE:-0}"
JUDGE_APPLY="${CCC_NUNCHI_JUDGE_APPLY:-0}"
# Opt-in judge backend passthrough (#1204 contract: `typesafe`/Jev is opt-in
# only and never part of `auto`). Validated here so a typo cannot silently
# produce a cron line the batch would reject into fail-closed human mode.
JUDGE_PROVIDER="${CCC_NUNCHI_JUDGE_PROVIDER:-}"
case "$JUDGE_PROVIDER" in
  ""|auto|claude|codex|danso|typesafe) ;;
  *) echo "CCC_NUNCHI_JUDGE_PROVIDER='$JUDGE_PROVIDER' invalid (auto|claude|codex|danso|typesafe)" >&2; exit 2 ;;
esac
# #2271 — auto-mode judge never falls back to Codex/GPT unless opted in here.
JUDGE_CODEX_FALLBACK="${CCC_NUNCHI_JUDGE_CODEX_FALLBACK:-0}"
case "$JUDGE_CODEX_FALLBACK" in
  0|1) ;;
  *) echo "CCC_NUNCHI_JUDGE_CODEX_FALLBACK='$JUDGE_CODEX_FALLBACK' invalid (0|1)" >&2; exit 2 ;;
esac
# Confidence gate for apply-mode verdicts (judge-batch reads it at runtime).
# 0.0 = gate off (the default); a stamped value must be a sane float in (0,1].
JUDGE_MIN_CONFIDENCE="${CCC_NUNCHI_JUDGE_MIN_CONFIDENCE:-}"
if [ -n "$JUDGE_MIN_CONFIDENCE" ]; then
  case "$JUDGE_MIN_CONFIDENCE" in
    (*[!0-9.]*|""|[.]*|*[!0-9.]|*[!0-9.]*.*[!0-9.]*)
      : # fall through to the numeric check below
      ;;
  esac
  python3 -c "import sys; sys.exit(0 if 0 < float(sys.argv[1]) <= 1 else 1)" "$JUDGE_MIN_CONFIDENCE" 2>/dev/null \
    || { echo "CCC_NUNCHI_JUDGE_MIN_CONFIDENCE='$JUDGE_MIN_CONFIDENCE' invalid (0 < v <= 1)" >&2; exit 2; }
fi
# #2479 — opt-in daily conflict-sweep (#2464 제안 2). Flag-only by construction
# (it sets review=1 and writes its pair ledger, never closes), so unlike
# --judge-apply it has no separate APPLY gate: the cron always runs --apply.
CONFLICT_SWEEP="${CCC_NUNCHI_CONFLICT_SWEEP:-0}"
case "$CONFLICT_SWEEP" in
  0|1) ;;
  *) echo "CCC_NUNCHI_CONFLICT_SWEEP='$CONFLICT_SWEEP' invalid (0|1)" >&2; exit 2 ;;
esac
WIKI_PROMOTE="${CCC_NUNCHI_WIKI_PROMOTE:-0}"
WIKI_PROMOTE_APPLY="${CCC_NUNCHI_WIKI_PROMOTE_APPLY:-0}"
# Verbatim-layer refresh schedules (#2850). The MemPalace/gotgan transcript
# index feeds only `nunchi.py dialectic` (verbatim_excerpts) and its weekly
# bench; recall, snapshot and assemble never read it. Measured 2026-11-21 over
# 12 nodes: 4 dialectic calls in 28 days against an hourly refresh costing
# ~32,300 s/day fleet-wide, so the owner chose a once-a-day early-morning run.
# 02:17 KST keeps clear of wiki-agent (03:4x), self-update (04:45/05:45), the
# conflict sweep (04:53) and the Monday 11:07 bench. The doctor's sweep age
# gate (CCC_NUNCHI_SWEEP_STALE_MIN, 1560 min = 26 h) already fits a daily tick.
#
# gotgan is hourly again (#3327): that cost was MemPalace's (43-222 s a run).
# A gotgan run with nothing new takes 0.03-0.2 s, and only an hourly one makes
# today's conversations searchable and drains a backlog within a day. :27 ends
# well before the :45 self-update and is not the :41 judge batch.
MEMPALACE_REFRESH_SCHEDULE="17 2 * * *"
GOTGAN_REFRESH_SCHEDULE="27 * * * *"
AUDIENCE_SCOPED="${CCC_NUNCHI_AUDIENCE_SCOPED:-0}"
AUDIENCE_ROOT="${CCC_NUNCHI_AUDIENCE_ROOT:-}"
# #2331 P3-2 — which verbatim store the hourly refresh keeps current and the
# SessionStart/bench paths read. `mempalace` is the pre-#2331 default and
# changes nothing; `gotgan` drops the MemPalace sweep in favour of nunchi's own
# store; `both` runs the two side by side (shadow comparison).
VERBATIM_BACKEND="${CCC_NUNCHI_VERBATIM_BACKEND:-mempalace}"
# Per-node gotgan budget/interpreter (#2475). The env values stay the
# defaults; the flags exist so the install record can carry them — an env-only
# setting is lost when self-update replays the recorded argv without it.
GOTGAN_RUN_BYTES_PIN="${GOTGAN_RUN_BYTES:-}"
GOTGAN_PYTHON_PIN="${CCC_NUNCHI_GOTGAN_PYTHON:-}"
# #3326 — flag only: the choice must be in the install record to survive.
GOTGAN_VECTOR_URL_PIN=""
# #3339 — the gotgan refresh without nunchi (mode stays off, no feed, no hook).
# Flag only, for the same reason. The danso state dir is recorded because a
# self-update replay does not have the bridge's environment.
GOTGAN_ONLY=0
DANSO_STATE_DIR_PIN="${CCC_DANSO_STATE_DIR:-}"
# #2759 — opt-in drop guard switches (see the header). Neither is written to
# the install record: the record holds the RESOLVED opt-ins, so a replay of it
# drops nothing and needs neither.
ALLOW_DROP_OPTINS=0
KEEP_OPTINS=0
# 1 when the caller named a provider, an opt-in or a pin: without --apply that
# is a preview of an install, so the drop warning is printed. A bare status
# call (no arguments, or only --target-user) stays quiet.
INSTALL_ARGS_GIVEN=0
ORIGINAL_ARGS=("$@")
while [ $# -gt 0 ]; do
  case "$1" in
    --apply|--remove|--target-user|--allow-drop-optins|--keep-optins|--help|-h) ;;
    *) INSTALL_ARGS_GIVEN=1 ;;
  esac
  case "$1" in
    --apply) ACTION="apply" ;;
    --remove) ACTION="remove" ;;
    --allow-drop-optins) ALLOW_DROP_OPTINS=1 ;;
    --keep-optins) KEEP_OPTINS=1 ;;
    --codex) PROVIDER="codex" ;;
    --claude) PROVIDER="claude" ;;
    --piri) PROVIDER="piri" ;;
    --danso) PROVIDER="danso" ;;
    --audience-scoped)
      [ $# -ge 2 ] || { echo "--audience-scoped requires an absolute root" >&2; exit 2; }
      AUDIENCE_SCOPED=1; AUDIENCE_ROOT="$2"; shift ;;
    --target-user)
      [ $# -ge 2 ] || { echo "--target-user requires a user" >&2; exit 2; }
      TARGET_USER="$2"; shift ;;
    --judge) JUDGE=1 ;;
    # Implies --judge: an apply-mode cron with no judge cron is not a state
    # the installer can express, so asking for one is asking for both.
    --judge-apply) JUDGE=1; JUDGE_APPLY=1 ;;
    --wiki-promote) WIKI_PROMOTE=1 ;;
    # Same implication contract as --judge-apply: an apply-mode wiki-promote
    # cron without the batch cron is not a state the installer can express.
    --wiki-promote-apply) WIKI_PROMOTE=1; WIKI_PROMOTE_APPLY=1 ;;
    --conflict-sweep) CONFLICT_SWEEP=1 ;;
    --verbatim-backend)
      [ $# -ge 2 ] || { echo "--verbatim-backend requires mempalace|gotgan|both" >&2; exit 2; }
      VERBATIM_BACKEND="$2"; shift ;;
    --gotgan-run-bytes)
      [ $# -ge 2 ] || { echo "--gotgan-run-bytes requires a positive integer" >&2; exit 2; }
      GOTGAN_RUN_BYTES_PIN="$2"; shift ;;
    --gotgan-python)
      [ $# -ge 2 ] || { echo "--gotgan-python requires an absolute path" >&2; exit 2; }
      GOTGAN_PYTHON_PIN="$2"; shift ;;
    --gotgan-vector-url)
      [ $# -ge 2 ] || { echo "--gotgan-vector-url requires http://127.0.0.1:PORT" >&2; exit 2; }
      GOTGAN_VECTOR_URL_PIN="$2"; shift ;;
    --gotgan-only) GOTGAN_ONLY=1 ;;
    --danso-state-dir)
      [ $# -ge 2 ] || { echo "--danso-state-dir requires an absolute path" >&2; exit 2; }
      DANSO_STATE_DIR_PIN="$2"; shift ;;
    --help|-h)
      sed -n '2,60p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done
case "$PROVIDER" in
  codex|claude|piri|danso|auto) ;;
  *) echo "invalid provider: $PROVIDER" >&2; exit 2 ;;
esac
if [ "$ALLOW_DROP_OPTINS" = 1 ] && [ "$KEEP_OPTINS" = 1 ]; then
  echo "--keep-optins and --allow-drop-optins are exclusive" >&2; exit 2
fi
case "$VERBATIM_BACKEND" in
  mempalace|gotgan|both) ;;
  *) echo "invalid verbatim backend: $VERBATIM_BACKEND (mempalace|gotgan|both)" >&2; exit 2 ;;
esac
case "$GOTGAN_RUN_BYTES_PIN" in
  '') ;;
  0*|*[!0-9]*) echo "invalid gotgan run bytes: $GOTGAN_RUN_BYTES_PIN (positive integer)" >&2; exit 2 ;;
esac
case "$GOTGAN_PYTHON_PIN" in
  ''|/*) ;;
  *) echo "invalid gotgan python: $GOTGAN_PYTHON_PIN (absolute path)" >&2; exit 2 ;;
esac
case "$DANSO_STATE_DIR_PIN" in
  ''|/*) ;;
  *) echo "invalid danso state dir: $DANSO_STATE_DIR_PIN (absolute path)" >&2; exit 2 ;;
esac
if [ -n "$GOTGAN_VECTOR_URL_PIN" ]; then
  # Transcripts are private: only a server on this machine (gotgan_vectors.py checks again).
  [[ "$GOTGAN_VECTOR_URL_PIN" =~ ^http://(127\.0\.0\.1|localhost|\[::1\])(:[0-9]{1,5})?(/[A-Za-z0-9._/-]*)?$ ]] \
    || { echo "invalid gotgan vector url (http:// address of this machine only)" >&2; exit 2; }
fi

# A bridge may run as a non-root service user even when the operator connects
# as root. Re-exec with a minimal environment as that user so HOME, crontab,
# DB ownership and the actual runtime's hook tree stay in one scope.
if [ -n "$TARGET_USER" ] && [ "$TARGET_USER" != "$(id -un)" ]; then
  [ "$(id -u)" = 0 ] || { echo "--target-user requires root when switching users" >&2; exit 2; }
  case "$TARGET_USER" in
    -*|*[!A-Za-z0-9_.-]*) echo "invalid target user" >&2; exit 2 ;;
  esac
  command -v getent >/dev/null 2>&1 || { echo "getent required for --target-user" >&2; exit 2; }
  command -v runuser >/dev/null 2>&1 || { echo "runuser required for --target-user" >&2; exit 2; }
  passwd_row="$(getent passwd "$TARGET_USER" || true)"
  target_uid="$(awk -F: 'NR == 1 {print $3}' <<<"$passwd_row")"
  target_home="${CCC_NUNCHI_TARGET_HOME:-$(awk -F: 'NR == 1 {print $6}' <<<"$passwd_row")}"
  [ -n "$target_home" ] && [ "$target_home" != "/" ] && [ -d "$target_home" ] \
    && [ -n "$target_uid" ] && [ "$(stat -c %u -- "$target_home")" = "$target_uid" ] \
    || { echo "safe target home not found for $TARGET_USER" >&2; exit 2; }
  target_claude_dir="${CCC_CLAUDE_DIR:-$target_home/.claude}"
  target_codex_home="${CODEX_HOME:-$target_home/.codex}"
  target_state_dir="${CCC_STATE_DIR:-$target_claude_dir/state}"
  target_nunchi_home="${NUNCHI_HOME:-$target_home/.nunchi}"
  target_status="${CCC_NUNCHI_MEMPALACE_STATUS:-$target_nunchi_home/mempalace-refresh.status.json}"
  exec runuser -u "$TARGET_USER" -- env -i \
    HOME="$target_home" USER="$TARGET_USER" LOGNAME="$TARGET_USER" \
    PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
    CCC_NUNCHI_TARGET_USER="$TARGET_USER" CCC_NUNCHI_PROVIDER="$PROVIDER" \
    CCC_NUNCHI_AUDIENCE_SCOPED="$AUDIENCE_SCOPED" \
    CCC_NUNCHI_AUDIENCE_ROOT="$AUDIENCE_ROOT" \
    CCC_NUNCHI_VERBATIM_BACKEND="$VERBATIM_BACKEND" \
    GOTGAN_RUN_BYTES="$GOTGAN_RUN_BYTES_PIN" CCC_NUNCHI_GOTGAN_PYTHON="$GOTGAN_PYTHON_PIN" \
    CCC_CLAUDE_DIR="$target_claude_dir" CODEX_HOME="$target_codex_home" CCC_STATE_DIR="$target_state_dir" \
    NUNCHI_HOME="$target_nunchi_home" NUNCHI_DB="${NUNCHI_DB:-$target_nunchi_home/facts.db}" \
    NUNCHI_SNAPSHOT="${NUNCHI_SNAPSHOT:-$target_nunchi_home/snapshot.md}" \
    CCC_NUNCHI_MEMPALACE_STATUS="$target_status" \
    CCC_NUNCHI_MEMPALACE_CLI="${CCC_NUNCHI_MEMPALACE_CLI:-}" \
    CCC_NUNCHI_TIMEOUT_CLI="${CCC_NUNCHI_TIMEOUT_CLI:-}" \
    CCC_NUNCHI_FLOCK_CLI="${CCC_NUNCHI_FLOCK_CLI:-}" \
    CCC_NUNCHI_MEMPALACE_REFRESH_TIMEOUT_SEC="${CCC_NUNCHI_MEMPALACE_REFRESH_TIMEOUT_SEC:-3300}" \
    CCC_NUNCHI_JUDGE="$JUDGE" CCC_NUNCHI_JUDGE_APPLY="$JUDGE_APPLY" \
    CCC_NUNCHI_JUDGE_PROVIDER="$JUDGE_PROVIDER" CCC_NUNCHI_JUDGE_MIN_CONFIDENCE="$JUDGE_MIN_CONFIDENCE" \
    CCC_NUNCHI_JUDGE_CODEX_FALLBACK="$JUDGE_CODEX_FALLBACK" \
    CCC_NUNCHI_CONFLICT_SWEEP="$CONFLICT_SWEEP" \
    NUNCHI_SYNTH_ORDER="${NUNCHI_SYNTH_ORDER:-}" NUNCHI_PIRI="${NUNCHI_PIRI:-}" \
    NUNCHI_PIRI_ARGS="${NUNCHI_PIRI_ARGS:-}" \
    NUNCHI_SYNTH_CLAUDE_MODEL="${NUNCHI_SYNTH_CLAUDE_MODEL:-}" \
    NUNCHI_SWEEP_DIR="${NUNCHI_SWEEP_DIR:-}" \
    bash "$0" "${ORIGINAL_ARGS[@]}"
fi

CLAUDE_DIR="${CCC_CLAUDE_DIR:-$HOME/.claude}"
CODEX_HOME_DIR="${CODEX_HOME:-$HOME/.codex}"
STATE="${CCC_STATE_DIR:-$CLAUDE_DIR/state}"
HOOKS="$CLAUDE_DIR/hooks/nunchi"
NUNCHI_DIR="${NUNCHI_HOME:-$HOME/.nunchi}"
NUNCHI_DB_PATH="${NUNCHI_DB:-$NUNCHI_DIR/facts.db}"
NUNCHI_SNAPSHOT_PATH="${NUNCHI_SNAPSHOT:-$NUNCHI_DIR/snapshot.md}"
MEMPALACE_STATUS="${CCC_NUNCHI_MEMPALACE_STATUS:-$NUNCHI_DIR/mempalace-refresh.status.json}"
MEMPALACE_TIMEOUT="${CCC_NUNCHI_MEMPALACE_REFRESH_TIMEOUT_SEC:-3300}"
GOTGAN_STATUS="${CCC_NUNCHI_GOTGAN_STATUS:-$NUNCHI_DIR/gotgan-refresh.status.json}"
GOTGAN_TIMEOUT="${CCC_NUNCHI_GOTGAN_REFRESH_TIMEOUT_SEC:-1500}"
GOTGAN_DB_PATH="${GOTGAN_DB:-$NUNCHI_DIR/gotgan.db}"
# Read by nunchi.py (verbatim_backend) when no CCC_NUNCHI_VERBATIM_BACKEND env
# is present — the SessionStart hook path. Absent file == mempalace.
BACKEND_FILE="$NUNCHI_DIR/verbatim-backend"
MODE_FILE="$STATE/nunchi.mode"
MARK="# nunchi:#816"
# nunchi_runtime_provider (#1698). Prefer the installed hooks so the installer
# agrees with the feeds actually on this node; fall back to the checkout when
# setup.sh has not run yet. Absent on neither path, detect_provider degrades to
# its historical probes.
for _feed_lib in "$HOOKS/feed-common.sh" \
  "$(cd "$(dirname "$0")/.." && pwd)/claude/hooks/nunchi/feed-common.sh"; do
  # shellcheck source=claude/hooks/nunchi/feed-common.sh
  [ -f "$_feed_lib" ] && { . "$_feed_lib"; break; }
done
TS="$(date +%Y%m%dT%H%M%S)"
CRONTAB="${CCC_CRONTAB_CMD:-crontab}"

# Generation stamp (#1081): content hash of this script, pinned into every
# managed cron line so ccc-doctor can tell when the installed entries were
# rendered by an older installer (#996 sat frozen for 4 days). Appended after
# "$MARK", which strip_cron matches by substring, so removal keeps working.
NUNCHI_SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GEN_STAMP_LIB="$NUNCHI_SELF_DIR/lib/installer-gen-stamp.sh"
if [ ! -r "$GEN_STAMP_LIB" ]; then
  echo "shared gen-stamp library is missing: $GEN_STAMP_LIB" >&2
  exit 4
fi
# shellcheck source=/dev/null
. "$GEN_STAMP_LIB"
GEN="$(ccc_installer_gen_stamp "$NUNCHI_SELF_DIR/install-nunchi.sh")"

validate_codex_loader() {
  python3 - "$HOOKS/codex-loader.py" <<'PY'
import os
from pathlib import Path
import stat
import sys

path = Path(sys.argv[1])
try:
    meta = path.lstat()
except OSError:
    raise SystemExit(1)
safe = (
    stat.S_ISREG(meta.st_mode)
    and meta.st_nlink == 1
    and meta.st_uid in {0, os.geteuid()}
    and not stat.S_IMODE(meta.st_mode) & 0o022
    and 0 < meta.st_size <= 1024 * 1024
)
raise SystemExit(0 if safe else 1)
PY
}

# #1263 — a node that ships claude/codex binaries was never checked for
# whether either is actually *authenticated*. `--apply` used to succeed
# silently on a node where both are logged out (gongmyoung: codex 401 +
# claude not installed): ingest still worked, but dialectic/bench synthesis
# was dead from minute one with no signal anywhere that it needed attention.
# This is a diagnostic-only probe — it never blocks --apply, since ingest is
# a real, independent value even with zero working synthesis backend.
any_backend_authenticated() {
  if command -v claude >/dev/null 2>&1; then
    if claude auth status 2>/dev/null | grep -q '"loggedIn": *true'; then
      return 0
    fi
  fi
  if command -v codex >/dev/null 2>&1; then
    # Anchored: "Not logged in" contains the unanchored substring "logged in"
    # too, so a bare `grep -qi 'logged in'` reports a dead codex as healthy.
    # 2>&1, not 2>/dev/null: `codex login status` prints its verdict on STDERR
    # (measured 2026-08-25 on gwakga — stdout is empty, stderr carries
    # "Logged in using ChatGPT"), so discarding stderr made an authenticated
    # codex read as unauthenticated on every node. The anchor is what keeps
    # the merge safe: an error message on stderr cannot start with "logged in".
    if codex login status 2>&1 | grep -qi '^logged in'; then
      return 0
    fi
  fi
  return 1
}

# Body-free status renderers for the enriched nunchi status (#865). These
# report provider wiring, source, binary, and the last collection result
# without ever printing transcript body, excerpts, session ids or credentials.
_status_provider_match() {  # <configured> <runtime>
  local configured="$1" runtime="$2"
  [ "$configured" = none ] && { printf 'n/a'; return; }
  [ "$runtime" = auto ] && { printf 'auto'; return; }
  [ "$configured" = "$runtime" ] && printf 'ok' || printf 'DRIFT'
}

_status_source() {  # <cron-text> -> "kind=<mine|sweep> path=<dir>" or "none"
  python3 - "$1" <<'PY'
import re, sys
cron = sys.argv[1]
m = re.search(r'mempalace-refresh\.sh\s+(\w+)\s+(.+?)\s*>>', cron)
if not m:
    print("none")
else:
    provider, path = m.group(1), m.group(2).strip()
    kind = "mine" if provider in ("codex", "piri") else "sweep"
    if len(path) >= 2 and path[0] in "\"'" and path[-1] == path[0]:
        path = path[1:-1]  # strip a single layer of cron shell-quoting (path only)
    print(f"kind={kind} path={path}")
PY
}

_status_collection() {  # <status-file> -> "state=<s> exit_code=<n> finished_at=<ts>" or "none"
  python3 - "$1" <<'PY'
import json, sys
try:
    with open(sys.argv[1]) as handle:
        d = json.load(handle)
    print(f"state={d.get('state', '?')} exit_code={d.get('exit_code', '?')} "
          f"finished_at={d.get('finished_at', d.get('started_at', '?'))}")
except Exception:
    print("none")
PY
}

# Audience-scoped collection (#985): in scoped mode the dispatcher writes one
# status file per scope (<root>/<scope>/nunchi/mempalace-refresh.status.json)
# and the node-global file goes stale, so status must aggregate per-scope.
# Scope boundary rules mirror the dispatcher walk in mempalace-refresh.sh
# (opaque canonical names, owner-only dirs, symlink rejection, 64 scope cap).
# Scope labels stay body-free: "shared" in full, private scopes truncated to
# the same "private-a9d7…" shape the issue report uses.
_status_collection_scoped() {  # <audience-root> -> worst-first per-scope rows or "none"
  python3 - "$1" <<'PY'
import json
import os
from pathlib import Path
import re
import stat
import sys

root = Path(sys.argv[1])
try:
    limit = int(os.environ.get("CCC_NUNCHI_MAX_SCOPES_PER_RUN", "64"))
except ValueError:
    limit = 64
if limit < 1 or limit > 64:
    limit = 64

def safe_dir(path):
    try:
        meta = path.lstat()
    except OSError:
        return False
    return (
        stat.S_ISDIR(meta.st_mode)
        and meta.st_uid == os.geteuid()
        and not stat.S_IMODE(meta.st_mode) & 0o077
    )

entries = []
if root.is_absolute() and safe_dir(root):
    count = 0
    for child in sorted(root.iterdir(), key=lambda item: item.name):
        if count >= limit:
            break
        if child.name != "shared" and not re.fullmatch(r"private-[0-9a-f]{32}", child.name):
            continue
        if not safe_dir(child):
            continue
        count += 1
        try:
            with (child / "nunchi" / "mempalace-refresh.status.json").open() as handle:
                data = json.load(handle)
        except Exception:
            continue
        label = child.name if child.name == "shared" else f"{child.name[:12]}\u2026"
        try:
            ts = float(data.get("finished_at") or data.get("started_at") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        body = (f"state={data.get('state', '?')} exit_code={data.get('exit_code', '?')} "
                f"finished_at={data.get('finished_at', data.get('started_at', '?'))}")
        entries.append((0 if data.get("state") != "ok" else 1, ts, label, body))

if not entries:
    print("none")
else:
    entries.sort(key=lambda item: (item[0], item[1]))
    shown = [f"{label}({body})" for _rank, _ts, label, body in entries[:8]]
    if len(entries) > 8:
        shown.append(f"(+{len(entries) - 8} more)")
    print(" ".join(shown))
PY
}

_status_audience() {  # <cron-text> -> body-free "enabled=<0|1> root=<path|none>"
  python3 - "$1" "$AUDIENCE_SCOPED" "$AUDIENCE_ROOT" <<'PY'
import shlex
import sys

cron, explicit, explicit_root = sys.argv[1:]
if explicit == "1" and explicit_root:
    print(f"enabled=1 root={explicit_root}")
    raise SystemExit(0)
for line in cron.splitlines():
    if "# nunchi:#816" not in line:
        continue
    fields = line.split(maxsplit=5)
    if len(fields) != 6:
        continue
    try:
        tokens = shlex.split(fields[5].split("# nunchi:#816", 1)[0])
    except ValueError:
        continue
    env = {}
    for token in tokens:
        if "=" not in token:
            break
        key, value = token.split("=", 1)
        env[key] = value.replace(r"\%", "%")
    if env.get("CCC_NUNCHI_AUDIENCE_SCOPED") == "1":
        print(f"enabled=1 root={env.get('CCC_NUNCHI_AUDIENCE_ROOT') or 'missing'}")
        raise SystemExit(0)
print("enabled=0 root=none")
PY
}

status() {
  local cron configured="none" runtime_provider mp_path mp_ver
  cron="$("$CRONTAB" -l 2>/dev/null || true)"
  runtime_provider="${CCC_AGENT_PROVIDER:-auto}"
  grep -q 'codex-feed.sh'  <<<"$cron" && configured="codex"
  grep -q 'ingest-cron.sh' <<<"$cron" && configured="claude"
  grep -q 'piri-feed.sh'   <<<"$cron" && configured="piri"
  grep -q 'danso-feed.sh'  <<<"$cron" && configured="danso"
  mp_path="${CCC_NUNCHI_MEMPALACE_CLI:-$(command -v mempalace || true)}"
  [ -z "$mp_path" ] && [ -x "$HOME/.local/bin/mempalace" ] && mp_path="$HOME/.local/bin/mempalace"
  mp_ver="none"
  if [ -n "$mp_path" ] && [ -x "$mp_path" ]; then
    mp_ver="$("$mp_path" --version 2>/dev/null | tail -1 | tr -d '\r' || true)"
    [ -n "$mp_ver" ] || mp_ver="unknown"
  fi
  audience_line="$(_status_audience "$cron")"
  collection_line="$(_status_collection "$MEMPALACE_STATUS")"
  case "$audience_line" in
    enabled=1\ root=/*)
      # Scoped cron records one status per audience; the global file is stale (#985).
      collection_line="$(_status_collection_scoped "${audience_line#enabled=1 root=}")" ;;
  esac
  echo "runtime: user=$(id -un) home=$HOME"
  echo "provider: configured=$configured runtime=$runtime_provider match=$(_status_provider_match "$configured" "$runtime_provider")"
  echo "source: $(_status_source "$cron")"
  echo "mempalace: binary=${mp_path:-missing} version=$mp_ver"
  echo "collection: $collection_line"
  # Managed lines only: a leftover hand-installed shadow line must not read as wired.
  echo "verbatim_backend: $(cat "$BACKEND_FILE" 2>/dev/null || echo mempalace) gotgan_cron=$(grep -F "$MARK" <<<"$cron" | grep -c 'gotgan-refresh.sh' || true) gotgan_db=$(ls -la "$GOTGAN_DB_PATH" 2>/dev/null | awk '{print $5" bytes"}' || echo none) gotgan_vectors=$(cat "$NUNCHI_DIR/gotgan-vector-url" 2>/dev/null || echo off)$(grep -F "$MARK" <<<"$cron" | grep -q 'CCC_NUNCHI_GOTGAN_ONLY=1' && echo ' gotgan_only=1' || true)"
  echo "conflict_sweep_cron: $(grep -F "$MARK" <<<"$cron" | grep -c 'nunchi.py.* conflict-sweep ' || true) line(s)"
  echo "audience_scoped: $audience_line"
  echo "mode: $(cat "$MODE_FILE" 2>/dev/null || echo off)"
  echo "hooks: $([ -f "$HOOKS/nunchi.py" ] && echo present || echo MISSING) ($HOOKS)"
  echo "codex_loader: $(if validate_codex_loader; then echo present; else echo MISSING/UNSAFE; fi)"
  echo "backend_auth: $(if any_backend_authenticated; then echo ok; else echo "NONE (claude/codex both unauthenticated)"; fi)"
  echo "cron: $(grep -cF "$MARK" <<<"$cron" || true) line(s)"
  echo "ghost_cron: $(_ghost_lines "$cron" | grep -c . || true) line(s) pointing at missing paths (#1079)"
  echo "db: $(ls -la "$NUNCHI_DIR/facts.db" 2>/dev/null | awk '{print $5" bytes"}' || echo none)"
}

write_mode() {  # atomic owner-local marker; replacing a stale link never follows it
  local value="$1" tmp
  mkdir -p "$STATE"
  tmp="$(mktemp "$STATE/.nunchi.mode.XXXXXX")"
  chmod 600 "$tmp"
  printf '%s' "$value" > "$tmp"
  mv -f -- "$tmp" "$MODE_FILE"
}

write_backend_file() {  # <mempalace|gotgan|both> — same atomic discipline as write_mode
  local value="$1" tmp
  if [ "$value" = mempalace ]; then
    rm -f -- "$BACKEND_FILE"; return 0   # absent file is the default, keep it absent
  fi
  mkdir -p "$NUNCHI_DIR"
  tmp="$(mktemp "$NUNCHI_DIR/.verbatim-backend.XXXXXX")"
  chmod 600 "$tmp"
  printf '%s' "$value" > "$tmp"
  mv -f -- "$tmp" "$BACKEND_FILE"
}

write_vector_url_file() {  # <url|""> — read by gotgan_vectors.py; absent file == off
  local value="$1" file="$NUNCHI_DIR/gotgan-vector-url" tmp
  if [ -z "$value" ]; then rm -f -- "$file"; return 0; fi
  mkdir -p "$NUNCHI_DIR"
  tmp="$(mktemp "$NUNCHI_DIR/.gotgan-vector-url.XXXXXX")"
  chmod 600 "$tmp"
  printf '%s' "$value" > "$tmp"
  mv -f -- "$tmp" "$file"
}

write_audience_root_file() {  # <root|""> — read by nunchi.py inside a danso session (#3372)
  local value="$1" file="$NUNCHI_DIR/audience-root" tmp
  if [ -z "$value" ]; then rm -f -- "$file"; return 0; fi
  mkdir -p "$NUNCHI_DIR"
  tmp="$(mktemp "$NUNCHI_DIR/.audience-root.XXXXXX")"
  chmod 600 "$tmp"
  printf '%s' "$value" > "$tmp"
  mv -f -- "$tmp" "$file"
}

strip_gotgan_shadow() {  # retire the hand-installed shadow lane the managed line replaces
  local tmp n
  n="$("$CRONTAB" -l 2>/dev/null | grep -c 'nunchi:gotgan-shadow' || true)"
  [ "$n" -gt 0 ] || return 0
  tmp="$(mktemp)"
  "$CRONTAB" -l 2>/dev/null | grep -v 'nunchi:gotgan-shadow' > "$tmp" || true
  "$CRONTAB" "$tmp"
  rm -f "$tmp"
  echo "hand-installed gotgan-shadow cron line(s) replaced by the managed lane ($n removed)"
}

gotgan_preflight() {  # <transcript-dir> — exits before anything is changed; sets timeout_bin, flock_bin
  if [ ! -f "$HOOKS/gotgan.py" ] || [ ! -x "$HOOKS/gotgan-refresh.sh" ] || [ ! -d "$1" ]; then
    echo "gotgan hooks or transcript dir missing — verbatim backend '$VERBATIM_BACKEND' cannot be wired (need $HOOKS/gotgan.py, $HOOKS/gotgan-refresh.sh, ${1:-a transcript dir})" >&2
    exit 2
  fi
  timeout_bin="${timeout_bin:-${CCC_NUNCHI_TIMEOUT_CLI:-$(command -v timeout || true)}}"
  flock_bin="${flock_bin:-${CCC_NUNCHI_FLOCK_CLI:-$(command -v flock || true)}}"
  [ -n "$timeout_bin" ] && [ -f "$timeout_bin" ] && [ -x "$timeout_bin" ] \
    || { echo "timeout command missing or unsafe — nunchi not enabled" >&2; exit 2; }
  [ -n "$flock_bin" ] && [ -f "$flock_bin" ] && [ -x "$flock_bin" ] \
    || { echo "flock command missing or unsafe — nunchi not enabled" >&2; exit 2; }
}

append_gotgan_line() {  # <provider> <transcript-dir> <extra env, "" or "K=V ">
  local pins=""
  strip_gotgan_shadow
  # GOTGAN_RUN_BYTES is passed through only when the operator set it (Termux
  # nodes pin a smaller budget).
  if [ -n "$GOTGAN_RUN_BYTES_PIN" ]; then pins="GOTGAN_RUN_BYTES=$(cron_quote "$GOTGAN_RUN_BYTES_PIN") "; fi
  if [ -n "$GOTGAN_PYTHON_PIN" ]; then pins+="CCC_NUNCHI_GOTGAN_PYTHON=$(cron_quote "$GOTGAN_PYTHON_PIN") "; fi
  append_cron_line "$GOTGAN_REFRESH_SCHEDULE CCC_STATE_DIR=$(cron_quote "$STATE") ${3}${pins}NUNCHI_HOME=$(cron_quote "$NUNCHI_DIR") GOTGAN_DB=$(cron_quote "$GOTGAN_DB_PATH") CCC_NUNCHI_GOTGAN_STATUS=$(cron_quote "$GOTGAN_STATUS") CCC_NUNCHI_GOTGAN_REFRESH_TIMEOUT_SEC=$(cron_quote "$GOTGAN_TIMEOUT") CCC_NUNCHI_TIMEOUT_CLI=$(cron_quote "$timeout_bin") CCC_NUNCHI_FLOCK_CLI=$(cron_quote "$flock_bin") $(cron_quote "$(command -v bash)") $(cron_quote "$HOOKS/gotgan-refresh.sh") $1 $(cron_quote "$2") >> $(cron_quote "$NUNCHI_DIR/gotgan-refresh.cron.log") 2>&1 $MARK gen=$GEN"
  echo "gotgan hourly refresh cron added ($GOTGAN_REFRESH_SCHEDULE, $1: $2, backend=$VERBATIM_BACKEND)"
}

gotgan_record_args() {  # append this install's gotgan choices to record_argv
  if [ -n "$GOTGAN_RUN_BYTES_PIN" ]; then record_argv+=(--gotgan-run-bytes "$GOTGAN_RUN_BYTES_PIN"); fi
  if [ -n "$GOTGAN_PYTHON_PIN" ]; then record_argv+=(--gotgan-python "$GOTGAN_PYTHON_PIN"); fi
  if [ -n "$GOTGAN_VECTOR_URL_PIN" ]; then record_argv+=(--gotgan-vector-url "$GOTGAN_VECTOR_URL_PIN"); fi
  if [ "$1" = danso ] && [ "$VERBATIM_BACKEND" != mempalace ] && [ -n "$DANSO_STATE_DIR_PIN" ]; then
    record_argv+=(--danso-state-dir "$DANSO_STATE_DIR_PIN")
  fi
}

# #3339 — the conversation store without the fact lanes, for a node that keeps
# nunchi off. One managed cron line. A danso bridge that extracts facts can have
# both: --danso --audience-scoped ROOT --verbatim-backend gotgan (#3372).
apply_gotgan_only() {  # <provider> <transcript-dir>
  gotgan_preflight "$2"
  retire_legacy
  warn_ghost_markers apply
  strip_cron
  write_mode off
  append_gotgan_line "$1" "$2" "CCC_NUNCHI_GOTGAN_ONLY=1 "
  write_backend_file "$VERBATIM_BACKEND"
  write_vector_url_file "$GOTGAN_VECTOR_URL_PIN"
  write_audience_root_file ""
  set_sessionstart_hook remove
  record_argv=(--apply "--$1" --verbatim-backend gotgan --gotgan-only)
  gotgan_record_args "$1"
  ccc_installer_record_write "$STATE" "$NUNCHI_SELF_DIR/install-nunchi.sh" "$MARK" "$GEN" -- \
    "${record_argv[@]}" \
    || echo "WARNING: install record write failed — self-update re-apply will not track these entries" >&2
  echo "gotgan enabled on its own (nunchi mode=off, provider=$1)"
  status
}

strip_cron() {  # remove managed and legacy hand-deploy nunchi lines
  local tmp
  tmp="$(mktemp)"
  "$CRONTAB" -l 2>/dev/null \
    | grep -vF "$MARK" \
    | grep -v "nunchi/ingest-cron.sh\|nunchi/codex-feed.sh\|/nunchi/ingest-cron\|nunchi:distill-mirror\|nunchi:codex-feed" \
    > "$tmp" || true
  "$CRONTAB" "$tmp"
  rm -f "$tmp"
}

# Ghost marker detection (#1079): a managed cron line whose script/binary/dir
# path no longer exists fails on every tick forever — the gongmyoung root
# crontab ran 3 such ghosts for weeks after the harness moved to a service
# account, because strip_cron only ever reaches the CALLER's crontab.
# Detection is warning-only; removal stays an operator decision.
_ghost_lines() {  # <cron-text> -> "lineno<TAB>missing-path" per missing path
  python3 - "$1" <<'PY'
import os
import re
import shlex
import sys

cron, mark = sys.argv[1], "# nunchi:#816"
assign = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
for lineno, line in enumerate(cron.splitlines(), 1):
    if mark not in line:
        continue
    fields = line.split(maxsplit=5)
    if len(fields) != 6:
        continue
    cmd = fields[5].split(mark, 1)[0]
    cmd = cmd.split(">>", 1)[0].split("2>&1", 1)[0]
    try:
        tokens = shlex.split(cmd.replace(r"\%", "%"))
    except ValueError:
        continue
    for tok in tokens:
        if assign.match(tok):
            continue  # env prefix values (NUNCHI_DB=...) may not exist yet
        if tok.startswith("/") or tok.endswith(".sh"):
            if not os.path.exists(tok):
                print(f"{lineno}\t{tok}")
PY
}

warn_ghost_markers() {  # <context-label> — best-effort, never fails the action
  local label="$1" cron ghosts
  cron="$("$CRONTAB" -l 2>/dev/null || true)"
  ghosts="$(_ghost_lines "$cron")"
  if [ -n "$ghosts" ]; then
    echo "WARNING ($label): managed nunchi cron line(s) point at missing paths (ghost entries — #1079):" >&2
    echo "$ghosts" >&2
    echo "  own-crontab ghosts are removed by --apply/--remove; otherwise: crontab -l | grep -vF '$MARK' | crontab -" >&2
  fi
  # Cross-account sweep (root only): other users' crontabs may hold ghosts
  # this account cannot see — #1079 was root-vs-service-user on gongmyoung.
  # Skipped under --target-user re-exec so the sweep runs once, at the top.
  if [ "$(id -u)" = 0 ] && [ -z "${CCC_NUNCHI_TARGET_USER:-}" ] \
     && command -v runuser >/dev/null 2>&1 && command -v getent >/dev/null 2>&1; then
    local dir user ucrontab ughosts swept=0
    for dir in /home/*; do
      [ -d "$dir" ] || continue
      user="${dir#/home/*}"
      getent passwd "$user" >/dev/null 2>&1 || continue
      swept=$((swept + 1)); [ "$swept" -gt 16 ] && break
      ucrontab="$(runuser -u "$user" -- crontab -l 2>/dev/null || true)"
      [ -n "$ucrontab" ] || continue
      ughosts="$(_ghost_lines "$ucrontab")"
      if [ -n "$ughosts" ]; then
        echo "WARNING ($label): user '$user' has ghost nunchi cron line(s) (#1079):" >&2
        echo "$ughosts" >&2
        echo "  remove with: runuser -u $user -- sh -c 'crontab -l | grep -vF \"$MARK\" | crontab -'" >&2
      fi
    done
  fi
}

cron_quote() {  # shell quote one argv value, then protect cron's special '%'
  python3 - "$1" <<'PY'
import shlex
import sys

print(shlex.quote(sys.argv[1]).replace("%", r"\%"))
PY
}

append_cron_line() {  # <literal cron line>
  local line="$1" tmp
  tmp="$(mktemp)"
  "$CRONTAB" -l > "$tmp" 2>/dev/null || true
  printf '%s\n' "$line" >> "$tmp"
  "$CRONTAB" "$tmp"
  rm -f "$tmp"
}

retire_legacy() {
  local legacy="$HOME/nunchi"
  if [ -f "$legacy/nunchi.py" ] && [ "$legacy" != "$HOOKS" ]; then
    mv "$legacy" "$legacy.retired-$TS"
    echo "legacy hand-deploy retired: $legacy -> $legacy.retired-$TS (DB untouched)"
  fi
}

set_sessionstart_hook() {  # add|remove the standalone Claude-only hook
  python3 - "$CLAUDE_DIR/settings.local.json" "$HOOKS/sessionstart.sh" "$1" <<'PY'
import json
import os
from pathlib import Path
import shlex
import stat
import sys
import tempfile

path = Path(sys.argv[1])
script = sys.argv[2]
action = sys.argv[3]
if action == "remove" and not path.exists():
    raise SystemExit(0)
data = {}
mode = 0o600
if path.exists():
    mode = stat.S_IMODE(path.stat().st_mode)
    with path.open() as handle:
        data = json.load(handle)
session = data.setdefault("hooks", {}).setdefault("SessionStart", [])
kept = []
for group in session:
    hooks = []
    for hook in group.get("hooks", []):
        if "nunchi/sessionstart.sh" not in str(hook.get("command") or ""):
            hooks.append(hook)
    if hooks:
        copy = dict(group)
        copy["hooks"] = hooks
        kept.append(copy)
if action == "add":
    kept.append({"hooks": [{"type": "command", "command": f"bash {shlex.quote(script)}", "timeout": 5}]})
data["hooks"]["SessionStart"] = kept
path.parent.mkdir(parents=True, exist_ok=True)
fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
try:
    with os.fdopen(fd, "w") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.chmod(tmp_name, mode)
    os.replace(tmp_name, path)
finally:
    try:
        os.unlink(tmp_name)
    except FileNotFoundError:
        pass
PY
}

# #1921: the bridge writes <root>/<scope>/claude/session-map/<sid>.json per
# Claude turn. Body-free presence probe (count only) over canonical scopes.
_claude_sidecars_present() {  # <audience-root> -> exit 0 when >=1 sidecar exists
  python3 - "$1" <<'PY'
import re, sys
from pathlib import Path
root = Path(sys.argv[1])
for child in (root.iterdir() if root.is_dir() else []):
    if child.name != "shared" and not re.fullmatch(r"private-[0-9a-f]{32}", child.name):
        continue
    mdir = child / "claude" / "session-map"
    if mdir.is_dir() and not mdir.is_symlink() and any(
        p.name.endswith(".json") and not p.name.startswith(".") for p in mdir.iterdir()
    ):
        raise SystemExit(0)
raise SystemExit(1)
PY
}

detect_provider() {
  if [ "$PROVIDER" != "auto" ]; then printf '%s' "$PROVIDER"; return; fi
  local root bridge_status="" runtime=""
  # The node's own declaration wins over probing (#1698). Detection used to
  # start at `bridge --status`, which reports no Danso lane, so a Danso node
  # silently fell through to the `claude` fallback and installed a feed whose
  # input never fills — gongmyoung and soonwook both froze that way. Only the
  # providers that actually have a feed lane are honoured here; anything else
  # (crush, grok, an unset value) falls through to the probes below.
  if declare -F nunchi_runtime_provider >/dev/null 2>&1; then
    runtime="$(nunchi_runtime_provider || true)"
  fi
  case "$runtime" in
    claude|codex|piri|danso) printf '%s' "$runtime"; return ;;
  esac
  root="$(cd "$(dirname "$0")/.." && pwd)"
  if [ -f "$root/bridge/start.sh" ]; then
    bridge_status="$(bash "$root/bridge/start.sh" --path "$HOME" --status 2>/dev/null || true)"
  fi
  if grep -q 'Piri: healthy' <<<"$bridge_status"; then printf 'piri'; return; fi
  if grep -q 'Codex: healthy' <<<"$bridge_status"; then printf 'codex'; return; fi
  if grep -q 'Claude: healthy' <<<"$bridge_status"; then printf 'claude'; return; fi
  if [ -d "$CODEX_HOME_DIR/sessions" ] && [ ! -d "$CLAUDE_DIR/projects" ]; then
    printf 'codex'
  else
    printf 'claude'
  fi
}

# --- opt-in drop guard (#2759) ------------------------------------------------
# Incident 2026-10-25: two nodes were re-applied as `--apply --claude` while
# their record said `--apply --claude --judge-apply`. strip_cron removed the
# judge line, nothing re-added it, and the record was overwritten with the
# reduced argv, so every later self-update replay kept the node that way. It
# went unnoticed for 17 days. The record was the only place that still knew
# what the node had opted into, so it is compared BEFORE anything is changed.
#
# The comparison is between the previous record's argv and the opt-ins this
# invocation RESOLVES to (flags and CCC_NUNCHI_* env, exactly the values the
# new record would materialize), so replaying a record never trips it.
#   --judge-apply covers a recorded --judge; --judge after a recorded
#   --judge-apply is a drop of apply mode. Same for --wiki-promote[-apply].
#   A valued opt-in is dropped only when it is absent now; naming a different
#   value (another backend, another audience root) is an explicit choice.
optin_drops() {  # -> one dropped opt-in per line, its tokens TAB-separated
  local record cur_judge=0 cur_wp=0
  record="$(ccc_installer_record_path "$STATE" "$NUNCHI_SELF_DIR/install-nunchi.sh")" || return 0
  [ -f "$record" ] && [ -r "$record" ] || return 0
  if [ "$JUDGE_APPLY" = 1 ]; then cur_judge=2; elif [ "$JUDGE" = 1 ]; then cur_judge=1; fi
  if [ "$WIKI_PROMOTE_APPLY" = 1 ]; then cur_wp=2; elif [ "$WIKI_PROMOTE" = 1 ]; then cur_wp=1; fi
  python3 - "$record" "$cur_judge" "$cur_wp" "$CONFLICT_SWEEP" "$VERBATIM_BACKEND" \
    "$AUDIENCE_SCOPED" "$GOTGAN_RUN_BYTES_PIN" "$GOTGAN_PYTHON_PIN" "$GOTGAN_VECTOR_URL_PIN" \
    "$GOTGAN_ONLY" "$DANSO_STATE_DIR_PIN" <<'PY' 2>/dev/null || true
import json
import sys

(path, judge, wiki, sweep, backend, scoped, run_bytes, gotgan_python, vector_url,
 gotgan_only, danso_state) = sys.argv[1:12]
# Any defect in the record (unreadable, not JSON, wrong shape, a valued flag
# with no value) means "no usable previous install": print nothing, block
# nothing. A first install and a damaged record behave the same.
try:
    with open(path, encoding="utf-8") as handle:
        record = json.load(handle)
    argv = record["argv"]
    if record.get("schema") != "ccc.install-record.v1" or not isinstance(argv, list):
        raise ValueError("shape")
    if not all(isinstance(arg, str) and "\t" not in arg and "\n" not in arg for arg in argv):
        raise ValueError("argv")
    valued = ("--audience-scoped", "--target-user", "--verbatim-backend",
              "--gotgan-run-bytes", "--gotgan-python", "--gotgan-vector-url",
              "--danso-state-dir")
    flags, values, index = set(), {}, 0
    while index < len(argv):
        arg = argv[index]
        if arg in valued:
            values[arg] = argv[index + 1]  # IndexError -> malformed
            index += 2
        else:
            flags.add(arg)
            index += 1
except Exception:
    raise SystemExit(0)

drops = []
for apply_flag, base_flag, current in (("--judge-apply", "--judge", int(judge)),
                                       ("--wiki-promote-apply", "--wiki-promote", int(wiki))):
    previous = 2 if apply_flag in flags else 1 if base_flag in flags else 0
    if previous > current:
        drops.append([apply_flag if previous == 2 else base_flag])
if "--conflict-sweep" in flags and sweep != "1":
    drops.append(["--conflict-sweep"])
if values.get("--verbatim-backend") in ("gotgan", "both") and backend == "mempalace":
    drops.append(["--verbatim-backend", values["--verbatim-backend"]])
if values.get("--audience-scoped") and scoped != "1":
    drops.append(["--audience-scoped", values["--audience-scoped"]])
if values.get("--gotgan-run-bytes") and not run_bytes:
    drops.append(["--gotgan-run-bytes", values["--gotgan-run-bytes"]])
if values.get("--gotgan-python") and not gotgan_python:
    drops.append(["--gotgan-python", values["--gotgan-python"]])
if values.get("--gotgan-vector-url") and not vector_url:
    drops.append(["--gotgan-vector-url", values["--gotgan-vector-url"]])
if "--gotgan-only" in flags and gotgan_only != "1":
    drops.append(["--gotgan-only"])
if values.get("--danso-state-dir") and not danso_state:
    drops.append(["--danso-state-dir", values["--danso-state-dir"]])
for tokens in drops:
    print("\t".join(tokens))
PY
}

guard_optin_drops() {  # <apply|preview> — returns only when it is safe to continue
  local mode="$1" line arg drops=() tokens=() keep_args=() shown=""
  mapfile -t drops < <(optin_drops)
  [ "${#drops[@]}" -gt 0 ] || return 0
  for line in "${drops[@]}"; do
    IFS=$'\t' read -r -a tokens <<<"$line"
    keep_args+=("${tokens[@]}")
    shown+="    $(printf '%q ' "${tokens[@]}")"$'\n'
  done
  if [ "$KEEP_OPTINS" = 1 ]; then
    if [ "$mode" = apply ]; then
      echo "keeping opt-in(s) recorded by the previous install (--keep-optins):" >&2
      printf '%s' "$shown" >&2
      # Re-enter through the normal parser so the carried flags get the same
      # validation as typed ones. --keep-optins is not passed on: the second
      # pass has nothing left to carry, so it cannot loop.
      local passed=()
      for arg in "${ORIGINAL_ARGS[@]}"; do
        [ "$arg" = --keep-optins ] || passed+=("$arg")
      done
      exec bash "$0" "${passed[@]}" "${keep_args[@]}"
    fi
    echo "note: --apply --keep-optins would carry forward the recorded opt-in(s):" >&2
    printf '%s' "$shown" >&2
    return 0
  fi
  if [ "$mode" = apply ] && [ "$ALLOW_DROP_OPTINS" = 1 ]; then
    echo "dropping opt-in(s) recorded by the previous install, as acknowledged (--allow-drop-optins):" >&2
    printf '%s' "$shown" >&2
    return 0
  fi
  local keep_cmd
  keep_cmd="$(printf '%q ' "$0")"
  [ "$mode" = apply ] || keep_cmd+="--apply "
  keep_cmd+="$(printf '%q ' "${ORIGINAL_ARGS[@]}" "${keep_args[@]}")"
  if [ "$mode" = apply ]; then
    echo "REFUSED: this --apply would drop opt-in(s) the previous install recorded ($STATE/install-nunchi.json):" >&2
  else
    echo "WARNING: --apply with these arguments would be refused — it drops opt-in(s) the previous install recorded ($STATE/install-nunchi.json):" >&2
  fi
  printf '%s' "$shown" >&2
  echo "  Their cron lines would be removed and self-update would replay the reduced flags from then on." >&2
  echo "  To keep them:            ${keep_cmd% }" >&2
  echo "  or carry them forward:   add --keep-optins" >&2
  echo "  To drop them on purpose: add --allow-drop-optins" >&2
  [ "$mode" = apply ] || return 0
  echo "nothing was changed." >&2
  exit 5
}

case "$ACTION" in
  apply)
    [ -f "$HOOKS/nunchi.py" ] || { echo "hooks missing at $HOOKS — run setup.sh first" >&2; exit 2; }
    [ "$GOTGAN_ONLY" != 1 ] || [ "$VERBATIM_BACKEND" != mempalace ] || VERBATIM_BACKEND=gotgan
    guard_optin_drops apply  # #2759 — before the first write of any kind
    if [ "$GOTGAN_ONLY" = 1 ] && { [ "$VERBATIM_BACKEND" != gotgan ] || [ "$AUDIENCE_SCOPED" = 1 ] \
        || [ "$JUDGE" = 1 ] || [ "$WIKI_PROMOTE" = 1 ] || [ "$CONFLICT_SWEEP" = 1 ]; }; then
      echo "--gotgan-only installs the gotgan refresh and nothing else — drop --audience-scoped, --judge*, --wiki-promote*, --conflict-sweep and --verbatim-backend both (danso rooms are kept apart without --audience-scoped)" >&2
      exit 2
    fi
    # After the guard: --keep-optins may have brought the backend back.
    [ -z "$GOTGAN_VECTOR_URL_PIN" ] || [ "$VERBATIM_BACKEND" != mempalace ] \
      || { echo "--gotgan-vector-url needs --verbatim-backend gotgan|both" >&2; exit 2; }
    mkdir -p "$NUNCHI_DIR"; chmod 700 "$NUNCHI_DIR"  # owner-only: logs/state stay private (#865)
    resolved_provider="$(detect_provider)"
    if [ "$AUDIENCE_SCOPED" = 1 ]; then
      # Piri isolates transcripts per audience structurally; Claude is routed
      # per session through the bridge's session_id -> audience sidecar
      # (#1921). Danso journals carry a validated route for journal-feed.py.
      # Codex still has no audience-routed native transcript feed — refuse.
      case "$resolved_provider" in
        piri|claude|danso) ;;
        *) echo "audience-scoped collection supports Piri, Claude and Danso only (resolved provider: $resolved_provider)" >&2; exit 2 ;;
      esac
      case "$AUDIENCE_ROOT" in
        /*) ;;
        *) echo "audience-scoped collection requires an absolute root" >&2; exit 2 ;;
      esac
      if [ -L "$AUDIENCE_ROOT" ] || { [ -e "$AUDIENCE_ROOT" ] && [ ! -d "$AUDIENCE_ROOT" ]; }; then
        echo "audience-scoped root is unsafe" >&2; exit 2
      fi
      mkdir -p "$AUDIENCE_ROOT"
      [ "$(stat -c %u -- "$AUDIENCE_ROOT")" = "$(id -u)" ] \
        || { echo "audience-scoped root owner is unsafe" >&2; exit 2; }
      chmod 700 "$AUDIENCE_ROOT"
      if [ "$resolved_provider" = claude ] && ! _claude_sidecars_present "$AUDIENCE_ROOT"; then
        echo "WARNING: no Claude session->audience sidecar under $AUDIENCE_ROOT/*/claude/session-map yet —" >&2
        echo "  until the bridge (a build with #1921) serves a Claude turn, every transcript is" >&2
        echo "  unmapped and skipped (fail-closed); ccc-doctor reports this as a defect." >&2
      fi
    fi
    if [ "$resolved_provider" = "codex" ] && ! validate_codex_loader; then
      echo "Codex nunchi loader missing or unsafe at $HOOKS/codex-loader.py — run setup.sh first" >&2
      exit 2
    fi
    feed="$HOOKS/ingest-cron.sh"
    [ "$resolved_provider" = "codex" ] && feed="$HOOKS/codex-feed.sh"
    [ "$resolved_provider" = "piri" ]  && feed="$HOOKS/piri-feed.sh"
    [ "$resolved_provider" = "danso" ] && feed="$HOOKS/danso-feed.sh"
    if [ "$resolved_provider" = danso ] && [ "$AUDIENCE_SCOPED" = 1 ]; then
      [ -f "$HOOKS/journal-feed.py" ] && [ -f "$HOOKS/feed-receipt.py" ] \
        || { echo "scoped journal helpers missing — run setup.sh first" >&2; exit 2; }
    fi
    # The Piri feed resolves its extractor CLI at RUNTIME from
    # CCC_PIRI_CLI_PATH/PATH; cron's bare PATH has no piri entry, which made
    # every feed tick a silent no-op on real nodes. Resolve a runnable CLI at
    # install time and pin it into the cron line (env-first so tests stay
    # hermetic; the wrapper is bypassed in favour of its real CLI).
    piri_env=""
    if [ "$resolved_provider" = "piri" ]; then
      piri_cli=""
      for _piri_cand in "${CCC_PIRI_REAL_CLI_PATH:-}" \
        "${CCC_PIRI_DEFAULT_CLI_PATH:-/opt/piri/piri-ccc.sh}" \
        "${CCC_PIRI_CLI_PATH:-}"; do
        [ -n "$_piri_cand" ] || continue
        case "$_piri_cand" in /*) ;; *) continue ;; esac
        if [ -f "$_piri_cand" ] && [ -x "$_piri_cand" ] && [ ! -L "$_piri_cand" ]; then
          piri_cli="$_piri_cand"; break
        fi
      done
      [ -n "$piri_cli" ] || piri_cli="$(command -v piri 2>/dev/null || true)"
      if [ -n "$piri_cli" ]; then
        piri_env="CCC_PIRI_CLI_PATH=$(cron_quote "$piri_cli") "
      else
        echo "WARNING: no runnable Piri CLI found (CCC_PIRI_REAL_CLI_PATH / /opt/piri/piri-ccc.sh / piri on PATH) — the piri-feed cron would skip extraction; install Piri or set CCC_PIRI_REAL_CLI_PATH, then re-apply" >&2
      fi
    fi
    bash_bin="$(command -v bash)"
    python3_bin="$(command -v python3)"
    mp="${CCC_NUNCHI_MEMPALACE_CLI:-}"
    [ -n "$mp" ] || mp="$(command -v mempalace || true)"
    [ -z "$mp" ] && [ -x "$HOME/.local/bin/mempalace" ] && mp="$HOME/.local/bin/mempalace"
    default_sweep="$CLAUDE_DIR/projects"
    [ "$resolved_provider" = "codex" ] && default_sweep="$CODEX_HOME_DIR/sessions"
    [ "$resolved_provider" = "piri" ]  && default_sweep="$HOME/.piri/agent/sessions"
    # Danso journals live under the operator-declared state dir; there is no
    # conventional default (bridge/utils/config.py has none either). Unset means
    # the sweep dir stays absent, refresh_ready stays 0, and the hourly cron is
    # skipped with the existing message instead of being wired to a wrong tree.
    [ "$resolved_provider" = "danso" ] && default_sweep="$DANSO_STATE_DIR_PIN"
    [ "$resolved_provider" = "piri" ] && [ "$AUDIENCE_SCOPED" = 1 ] \
      && default_sweep="$AUDIENCE_ROOT"
    sweep_dir="${NUNCHI_SWEEP_DIR:-$default_sweep}"
    if [ "$GOTGAN_ONLY" = 1 ]; then
      apply_gotgan_only "$resolved_provider" "$sweep_dir"
      exit 0
    fi
    refresh="$HOOKS/mempalace-refresh.sh"
    refresh_ready=0
    # The verbatim MemPalace sweep reads ~/.claude/projects wholesale and has
    # no per-session router, so a Claude audience-scoped node would mix every
    # audience into one palace. Danso's native state tree is likewise not a
    # per-audience input. Fail closed: peer facts only for those lanes.
    claude_scoped=0
    [ "$resolved_provider" = claude ] && [ "$AUDIENCE_SCOPED" = 1 ] && claude_scoped=1
    [ "$resolved_provider" = danso ] && [ "$AUDIENCE_SCOPED" = 1 ] && claude_scoped=1
    if [ "$claude_scoped" = 1 ]; then
      :
    elif [ -n "$mp" ] && [ -f "$mp" ] && [ -x "$mp" ] && [ -d "$sweep_dir" ] && [ -x "$refresh" ]; then
      timeout_bin="${CCC_NUNCHI_TIMEOUT_CLI:-$(command -v timeout || true)}"
      flock_bin="${CCC_NUNCHI_FLOCK_CLI:-$(command -v flock || true)}"
      [ -n "$timeout_bin" ] && [ -f "$timeout_bin" ] && [ -x "$timeout_bin" ] \
        || { echo "timeout command missing or unsafe — nunchi not enabled" >&2; exit 2; }
      [ -n "$flock_bin" ] && [ -f "$flock_bin" ] && [ -x "$flock_bin" ] \
        || { echo "flock command missing or unsafe — nunchi not enabled" >&2; exit 2; }
      refresh_ready=1
    fi
    # gotgan lane (#2331 P3-2): same inputs as the MemPalace sweep, so the rule
    # above holds for Claude. Danso keeps one journal folder per room and gotgan
    # stores the room with each message (#3339), so that lane is wired. No
    # external CLI: the store is gotgan.py beside the hooks.
    gotgan_ready=0
    if [ "$VERBATIM_BACKEND" != mempalace ] \
        && { [ "$claude_scoped" != 1 ] || [ "$resolved_provider" = danso ]; }; then
      gotgan_preflight "$sweep_dir"
      gotgan_ready=1
    fi
    # #2479 readiness, checked BEFORE strip_cron like the gotgan lane: failing
    # after it would leave the node with its managed lines half re-rendered.
    # A hook tree older than #2474 has no conflict-sweep subcommand, so the
    # daily line would exit 2 ("unknown command") every night unnoticed.
    if [ "$CONFLICT_SWEEP" = 1 ] && ! grep -q '"conflict-sweep"' "$HOOKS/nunchi.py" 2>/dev/null; then
      echo "installed nunchi.py has no conflict-sweep subcommand (need ccc-node >= #2474 hooks at $HOOKS) — run setup.sh/self-update first" >&2
      exit 2
    fi
    retire_legacy
    warn_ghost_markers apply  # ghosts in OUR crontab are removed by strip_cron below
    strip_cron
    write_mode on
    scoped_env=""
    if [ "$AUDIENCE_SCOPED" = 1 ]; then
      scoped_env="CCC_NUNCHI_AUDIENCE_SCOPED=1 CCC_NUNCHI_AUDIENCE_ROOT=$(cron_quote "$AUDIENCE_ROOT") "
    fi
    append_cron_line "*/10 * * * * CCC_STATE_DIR=$(cron_quote "$STATE") ${scoped_env}${piri_env}NUNCHI_HOME=$(cron_quote "$NUNCHI_DIR") NUNCHI_DB=$(cron_quote "$NUNCHI_DB_PATH") NUNCHI_SNAPSHOT=$(cron_quote "$NUNCHI_SNAPSHOT_PATH") $(cron_quote "$bash_bin") $(cron_quote "$feed") >> $(cron_quote "$NUNCHI_DIR/cron.log") 2>&1 $MARK gen=$GEN"
    if [ "$VERBATIM_BACKEND" = gotgan ]; then
      echo "verbatim backend gotgan: MemPalace refresh cron not installed (store stays on disk, untouched)"
    elif [ "$refresh_ready" = 1 ]; then
      append_cron_line "$MEMPALACE_REFRESH_SCHEDULE CCC_STATE_DIR=$(cron_quote "$STATE") ${scoped_env}NUNCHI_HOME=$(cron_quote "$NUNCHI_DIR") CCC_NUNCHI_MEMPALACE_STATUS=$(cron_quote "$MEMPALACE_STATUS") CCC_NUNCHI_MEMPALACE_REFRESH_TIMEOUT_SEC=$(cron_quote "$MEMPALACE_TIMEOUT") CCC_NUNCHI_MEMPALACE_CLI=$(cron_quote "$mp") CCC_NUNCHI_TIMEOUT_CLI=$(cron_quote "$timeout_bin") CCC_NUNCHI_FLOCK_CLI=$(cron_quote "$flock_bin") $(cron_quote "$bash_bin") $(cron_quote "$refresh") $resolved_provider $(cron_quote "$sweep_dir") >> $(cron_quote "$NUNCHI_DIR/mempalace-sweep.cron.log") 2>&1 $MARK gen=$GEN"
      echo "mempalace daily refresh cron added ($MEMPALACE_REFRESH_SCHEDULE, $resolved_provider: $sweep_dir)"
    elif [ "$claude_scoped" = 1 ]; then
      echo "$resolved_provider audience-scoped: verbatim MemPalace refresh is not audience-routable — refresh cron skipped (peer facts use validated audience routes)"
    else
      echo "mempalace CLI, refresh hook or transcript dir missing — verbatim refresh cron skipped"
    fi
    # On a `both` node this run and the MemPalace sweep only read the same
    # transcripts and share no lock.
    if [ "$gotgan_ready" = 1 ]; then append_gotgan_line "$resolved_provider" "$sweep_dir" "$scoped_env"; fi
    write_backend_file "$VERBATIM_BACKEND"
    write_vector_url_file "$GOTGAN_VECTOR_URL_PIN"
    # Danso hands its tools no NUNCHI_DB; this file is how a recall in a danso
    # session finds the store of its own room (#3372).
    if [ "$resolved_provider" = danso ] && [ "$AUDIENCE_SCOPED" = 1 ]; then
      write_audience_root_file "$AUDIENCE_ROOT"
    else
      write_audience_root_file ""
    fi
    # Bench must score the backend the node actually reads at SessionStart;
    # stamping the env keeps the weekly sheet comparable to the hook path.
    backend_env=""
    if [ "$VERBATIM_BACKEND" != mempalace ]; then backend_env="CCC_NUNCHI_VERBATIM_BACKEND=$VERBATIM_BACKEND "; fi
    # ${scoped_env} must be present here for the same reason as the feed and
    # refresh lines above: without it bench.sh scores the unscoped
    # $NUNCHI_DIR, which on a scoped node stops receiving facts as soon as
    # ingest becomes scoped. That made the Phase 2 parity gate (#827) measure
    # a store frozen weeks earlier on every audience-scoped node.
    # #832 — Mon 11:07, after the z.ai weekly quota reset (Mon 10:00 KST). The
    # old 08:07 slot ran while the previous week's pool was still exhausted and
    # produced contaminated sheets on nosuk/gongyung (2026-08-24 and 08-31,
    # #1210). The claude→codex→piri fallback chain (#1385) limits the damage,
    # but a post-reset slot keeps the primary backend consistent week to week.
    append_cron_line "7 11 * * 1 CCC_STATE_DIR=$(cron_quote "$STATE") ${scoped_env}${backend_env}NUNCHI_HOME=$(cron_quote "$NUNCHI_DIR") NUNCHI_DB=$(cron_quote "$NUNCHI_DB_PATH") NUNCHI_SNAPSHOT=$(cron_quote "$NUNCHI_SNAPSHOT_PATH") $(cron_quote "$bash_bin") $(cron_quote "$HOOKS/bench.sh") >> $(cron_quote "$NUNCHI_DIR/bench.cron.log") 2>&1 $MARK gen=$GEN"
    echo "weekly bench cron added (Mon 11:07, post-quota-reset)"
    if [ "$JUDGE" = 1 ]; then
      # #1204 daily review-queue triage. Dry-run unless --judge-apply is passed:
      # flipping to apply is a fresh-approval, per-node action, never a default.
      # #1264 — the flag exists so that approval can SURVIVE. Before it, the
      # only way to enable apply was hand-editing the managed cron line, which
      # strip_cron rewrites on the next re-apply: the approved pilot switched
      # itself back off with no error, the same silent-revert class as the
      # missing --judge install-record entry.
      judge_apply_env=""
      if [ "$JUDGE_APPLY" = 1 ]; then judge_apply_env="NUNCHI_JUDGE_APPLY=1 "; fi
      judge_provider_env=""
      if [ -z "$JUDGE_PROVIDER" ] && [ "$resolved_provider" = danso ]; then JUDGE_PROVIDER=danso; fi
      # #2271: auto mode is Claude-only now, so a Codex-runtime node judges
      # with its own runtime instead of failing closed on a Claude it may not
      # be logged in to.
      if [ -z "$JUDGE_PROVIDER" ] && [ "$resolved_provider" = codex ]; then JUDGE_PROVIDER=codex; fi
      if [ -n "$JUDGE_PROVIDER" ] && [ "$JUDGE_PROVIDER" != auto ]; then judge_provider_env="NUNCHI_JUDGE_PROVIDER=$JUDGE_PROVIDER "; fi
      if [ "$JUDGE_CODEX_FALLBACK" = 1 ]; then judge_provider_env+="NUNCHI_JUDGE_CODEX_FALLBACK=1 "; fi
      if [ "$JUDGE_PROVIDER" = danso ]; then
        judge_provider_env+="CCC_NUNCHI_JUDGE_BRIDGE_ROOT=$(cron_quote "$(cd "$NUNCHI_SELF_DIR/.." && pwd)") "
      fi
      judge_gate_env=""
      if [ -n "$JUDGE_MIN_CONFIDENCE" ]; then judge_gate_env="NUNCHI_JUDGE_MIN_CONFIDENCE=$JUDGE_MIN_CONFIDENCE "; fi
      append_cron_line "41 * * * * CCC_STATE_DIR=$(cron_quote "$STATE") ${judge_apply_env}${judge_provider_env}${judge_gate_env}${scoped_env}NUNCHI_HOME=$(cron_quote "$NUNCHI_DIR") NUNCHI_DB=$(cron_quote "$NUNCHI_DB_PATH") NUNCHI_SNAPSHOT=$(cron_quote "$NUNCHI_SNAPSHOT_PATH") $(cron_quote "$python3_bin") $(cron_quote "$HOOKS/judge-batch.py") >> $(cron_quote "$NUNCHI_DIR/judge.cron.log") 2>&1 $MARK gen=$GEN"
      if [ "$JUDGE_APPLY" = 1 ]; then
        echo "hourly judge-batch cron added (:41, APPLY — mutates the fact store, shared daily call cap${judge_provider_env:+, provider $JUDGE_PROVIDER})"
      else
        echo "hourly judge-batch cron added (:41, dry-run, shared daily call cap${judge_provider_env:+, provider $JUDGE_PROVIDER})"
      fi
    fi
    if [ "$WIKI_PROMOTE" = 1 ]; then
      # #1447 P3-8 weekly fleet-fact → wiki-candidates batch (Mon 06:40).
      # Dry-run unless --wiki-promote-apply: flipping to APPLY queues facts
      # for HUMAN wiki-record review, so it is a fresh-approval, per-node
      # action materialized on the cron line — the same #1264
      # approval-must-survive-replay reasoning as --judge-apply above.
      wp_apply_env=""
      if [ "$WIKI_PROMOTE_APPLY" = 1 ]; then wp_apply_env="NUNCHI_WIKI_PROMOTE_APPLY=1 "; fi
      append_cron_line "40 6 * * 1 CCC_STATE_DIR=$(cron_quote "$STATE") ${wp_apply_env}${scoped_env}NUNCHI_HOME=$(cron_quote "$NUNCHI_DIR") NUNCHI_DB=$(cron_quote "$NUNCHI_DB_PATH") NUNCHI_SNAPSHOT=$(cron_quote "$NUNCHI_SNAPSHOT_PATH") $(cron_quote "$python3_bin") $(cron_quote "$HOOKS/wiki-promote.py") >> $(cron_quote "$NUNCHI_DIR/wiki-promote.cron.log") 2>&1 $MARK gen=$GEN"
      if [ "$WIKI_PROMOTE_APPLY" = 1 ]; then
        echo "weekly wiki-promote cron added (Mon 06:40, APPLY — writes the wiki-candidates queue)"
      else
        echo "weekly wiki-promote cron added (Mon 06:40, dry-run)"
      fi
    fi
    if [ "$CONFLICT_SWEEP" = 1 ]; then
      # #2479 daily implicit-conflict sweep (#2464 제안 2). 04:53 — off every
      # hourly nunchi minute (:00/:10…/:17/:27/:41) and before the 05:00
      # fleet-skills sync. --since-days 2 overlaps one day so a fact that lands
      # just after a run is still paired next night; the pair ledger keeps the
      # overlap free (already-judged pairs are never asked again).
      # --max-pairs 100: the 2026-10-23 real-DB measurement saw ~67 new
      # pairs/day on one node, i.e. ~4 batched Haiku calls per night.
      # Backend: conflict-sweep judges through llm_synthesize (claude → codex →
      # pi, first that answers), NOT through judge-batch's provider switch, so
      # there is no NUNCHI_JUDGE_PROVIDER equivalent to stamp. The only
      # per-node knobs that chain reads are NUNCHI_SYNTH_ORDER / NUNCHI_PIRI /
      # NUNCHI_PIRI_ARGS / NUNCHI_SYNTH_CLAUDE_MODEL (#2824); cron starts without the operator's env, so they are
      # stamped here when set at install time (and replayed by self-update
      # from the same env). With no usable backend the sweep fails closed:
      # exit 1, no flag, no ledger row, the pairs are asked again next run.
      sweep_synth_env=""
      if [ -n "${NUNCHI_SYNTH_ORDER:-}" ]; then sweep_synth_env+="NUNCHI_SYNTH_ORDER=$(cron_quote "$NUNCHI_SYNTH_ORDER") "; fi
      if [ -n "${NUNCHI_PIRI:-}" ]; then sweep_synth_env+="NUNCHI_PIRI=$(cron_quote "$NUNCHI_PIRI") "; fi
      if [ -n "${NUNCHI_PIRI_ARGS:-}" ]; then sweep_synth_env+="NUNCHI_PIRI_ARGS=$(cron_quote "$NUNCHI_PIRI_ARGS") "; fi
      # #2824 — a pinned claude synthesis model, same stamping rule.
      if [ -n "${NUNCHI_SYNTH_CLAUDE_MODEL:-}" ]; then sweep_synth_env+="NUNCHI_SYNTH_CLAUDE_MODEL=$(cron_quote "$NUNCHI_SYNTH_CLAUDE_MODEL") "; fi
      append_cron_line "53 4 * * * CCC_STATE_DIR=$(cron_quote "$STATE") ${sweep_synth_env}${scoped_env}NUNCHI_HOME=$(cron_quote "$NUNCHI_DIR") NUNCHI_DB=$(cron_quote "$NUNCHI_DB_PATH") NUNCHI_SNAPSHOT=$(cron_quote "$NUNCHI_SNAPSHOT_PATH") $(cron_quote "$python3_bin") $(cron_quote "$HOOKS/nunchi.py") conflict-sweep --apply --since-days 2 --max-pairs 100 >> $(cron_quote "$NUNCHI_DIR/conflict-sweep.cron.log") 2>&1 $MARK gen=$GEN"
      echo "daily conflict-sweep cron added (04:53, flag review=1 only, never closes)"
      if [ "$resolved_provider" = danso ]; then
        echo "note: conflict-sweep judges via claude/codex/pi, not danso — without one of them on this node it fails closed (writes nothing)" >&2
      fi
    fi
    if [ "$resolved_provider" = "claude" ]; then
      set_sessionstart_hook add
    else
      set_sessionstart_hook remove
    fi
    python3 "$HOOKS/nunchi.py" init
    # Install record (#1081 phase 2): the replay must reproduce these exact
    # lines, so the RESOLVED provider and audience flags are materialized —
    # re-deriving from the ambient env would silently un-scope an
    # audience-scoped install (the #996 emergency configuration).
    record_argv=(--apply "--$resolved_provider")
    if [ "$AUDIENCE_SCOPED" = 1 ]; then record_argv+=(--audience-scoped "$AUDIENCE_ROOT"); fi
    # --judge must be materialized for the same reason as the audience flags:
    # the judge line is opt-in, so a replay that omits it silently DELETES the
    # cron (strip_cron drops all managed lines, then only the recorded flags
    # re-add them). Measured 2026-08-25: judge-batch cron was live on 1 of 11
    # fleet nodes while every node carried the script and a non-empty review
    # queue (#1264) — this omission is the mechanism that loses it.
    # --judge-apply supersedes --judge in the record (it implies it), so the
    # replay reproduces apply mode instead of silently downgrading to dry-run.
    if [ "$JUDGE_APPLY" = 1 ]; then record_argv+=(--judge-apply)
    elif [ "$JUDGE" = 1 ]; then record_argv+=(--judge); fi
    # --wiki-promote is materialized for the same reason as --judge: it is
    # opt-in, so a replay that omits it silently DELETES the cron.
    # --wiki-promote-apply supersedes --wiki-promote in the record.
    if [ "$WIKI_PROMOTE_APPLY" = 1 ]; then record_argv+=(--wiki-promote-apply)
    elif [ "$WIKI_PROMOTE" = 1 ]; then record_argv+=(--wiki-promote); fi
    # --conflict-sweep (#2479): opt-in like --judge, so a replay that omits it
    # silently DELETES the daily line.
    if [ "$CONFLICT_SWEEP" = 1 ]; then record_argv+=(--conflict-sweep); fi
    # --verbatim-backend is opt-in like --judge: a replay that omits it would
    # drop the gotgan lane and silently fall back to MemPalace.
    if [ "$VERBATIM_BACKEND" != mempalace ]; then record_argv+=(--verbatim-backend "$VERBATIM_BACKEND"); fi
    # #2475: the per-node gotgan budget/interpreter used to be env-only, so a
    # self-update replay (which runs the recorded argv, not the operator's
    # env) silently dropped them from the :27 line — a Termux node pinned to
    # 32 MiB went back to the 64 MiB default. Materialize whatever was set.
    gotgan_record_args "$resolved_provider"
    ccc_installer_record_write "$STATE" "$NUNCHI_SELF_DIR/install-nunchi.sh" "$MARK" "$GEN" -- \
      "${record_argv[@]}" \
      || echo "WARNING: install record write failed — self-update re-apply will not track these entries" >&2
    echo "nunchi enabled (mode=on, provider=$resolved_provider, feed=$(basename "$feed"))"
    if ! any_backend_authenticated; then
      echo "⚠ no authenticated LLM backend found (claude/codex) — ingest will still" >&2
      echo "  collect facts, but dialectic/bench synthesis has nothing to answer with" >&2
      echo "  until one is: run 'claude auth login' or 'codex login --device-auth'." >&2
    fi
    status
    ;;
  remove)
    write_mode off
    write_backend_file mempalace   # drop the per-node choice with the lanes
    write_vector_url_file ""
    write_audience_root_file ""
    strip_cron
    warn_ghost_markers remove  # reports only cross-account residue at this point
    set_sessionstart_hook remove
    ccc_installer_record_remove "$STATE" "$NUNCHI_SELF_DIR/install-nunchi.sh" || true
    echo "nunchi disabled (code and ~/.nunchi DB kept)"
    status
    ;;
  *)
    if [ "$INSTALL_ARGS_GIVEN" = 1 ]; then guard_optin_drops preview; fi
    status
    ;;
esac
