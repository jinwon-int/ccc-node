#!/usr/bin/env bash
# ccc-skill-autosave — Hermes-style "auto-skillification" sweep for ccc-node.
#
# The SessionEnd hook wiring (skill-review.sh) only covers interactive `claude`
# sessions: Telegram-bridge / SDK sessions never fire hooks, and their
# persistent streams rarely "end" at all — yet their transcripts land in the
# same ~/.claude/projects/*.jsonl tree. This sweep closes that gap: run it from
# cron (see install-skill-autosave-cron.sh) and it
#   1. refreshes the deterministic skill-candidate report (skillsuggest/scan.sh),
#   2. pushes recent, not-yet-reviewed transcripts (bridge sessions included)
#      through the existing skill-review.sh drafting pipeline, and
#   3. queues an owner-only Telegram notification when skill drafts are waiting
#      for approval (delivered by the bridge PushNotifier — token never touched).
#
# Safety (same contract as the hooks it orchestrates):
#   - Always exits 0; every step is best-effort and logged.
#   - approve mode (default; `review` is an accepted alias, #2011): never
#     installs or overwrites ~/.claude/skills — drafts stay in the human-gated
#     pending-skills queue (/skillsuggest) until an operator reviews them.
#   - auto mode (#355, opt-in via CCC_SKILL_AUTOSAVE_MODE=auto or `auto` in
#     ~/.claude/state/skill-autosave.mode): after drafting, the machine-gated
#     installer (hooks/skill-review/autoinstall.sh) installs passing drafts and
#     queues a post-hoc Telegram notice; gate failures stay pending for humans.
#     Since #2631 an auto install needs the prescreen reviewer's `approve`
#     (revise/reject are archived, restorable), and the owner set every node
#     to auto on that basis (2026-11-03). The #2011 advisory ("migrate back to
#     review") now fires only when that reviewer gate is switched off
#     (CCC_SKILL_AUTOINSTALL_REQUIRE_PRESCREEN=0); `set-mode review` still
#     moves a node back to the human gate — explicitly, never silently.
#   - Off-switch: touch ~/.claude/state/skill-autosave.disabled
#     (skill-review's own skill-review.disabled off-switch is honored too).
#   - Cost-bounded: at most CCC_SKILL_AUTOSAVE_MAX_SESSIONS transcripts are
#     drafted per run PER BRANCH (claude/codex/piri/danso each have their own
#     counter, #1824); CCC_SKILL_AUTOSAVE_TOTAL_MAX_SESSIONS caps the sum
#     across branches (default 3 since #1647; explicit 0 = no cap). A ledger
#     prevents re-drafting a transcript that has not grown since it was last
#     processed. The SessionEnd hook writes and reads the same ledger
#     (skill-autosave.seen, #2642), so a session drafted at session end is not
#     drafted again here, and vice versa.
set -uo pipefail

CLAUDE_DIR="${CCC_CLAUDE_DIR:-${HOME:-/root}/.claude}"
STATE_DIR="${CCC_STATE_DIR:-$CLAUDE_DIR/state}"
PROJECTS_DIR="${CLAUDE_PROJECTS_DIR:-$CLAUDE_DIR/projects}"
PENDING_DIR="$STATE_DIR/pending-skills"
LOG="$STATE_DIR/skill-autosave.log"
LEDGER="$STATE_DIR/skill-autosave.seen"
NOTIFIED="$STATE_DIR/skill-autosave.notified"
SPOOL="${CCC_PUSH_SPOOL:-$STATE_DIR/telegram-spool}"

REVIEW="${CCC_SKILL_REVIEW_CMD:-$CLAUDE_DIR/hooks/skill-review.sh}"
SCAN="${CCC_SKILL_SCAN_CMD:-$CLAUDE_DIR/skills/skillsuggest/scan.sh}"
AUTOINSTALL="${CCC_SKILL_AUTOINSTALL_CMD:-$CLAUDE_DIR/hooks/skill-review/autoinstall.sh}"
CURATOR="${CCC_SKILL_CURATOR_CMD:-$CLAUDE_DIR/hooks/skill-review/curator.py}"
# #2184: 90-day expiry of undecided drafts (rename into the archive root with a
# manifest row; never deletes). CCC_SKILL_PENDING_EXPIRE_DAYS=0 turns it off.
PENDING_EXPIRE="${CCC_SKILL_PENDING_EXPIRE_CMD:-$CLAUDE_DIR/hooks/skill-review/pending_expire.py}"
# #2183: pre-screen undecided drafts with the fleet intake reviewer (local
# handler call, no broker). Only `reject`+blocker leaves the queue (archived
# with a manifest row); everything else stays and /skillsuggest shows the
# verdict. CCC_SKILL_PRESCREEN_MAX_PER_RUN=0 turns the step off.
PRESCREEN="${CCC_SKILL_PRESCREEN_CMD:-$CLAUDE_DIR/hooks/skill-review/prescreen.py}"
PROMOTER="${CCC_SKILL_PROMOTION_CMD:-$CLAUDE_DIR/hooks/ccc-skill-promotion.py}"
# Publisher edge env (#1766): the env file that exports A2A_EDGE_SECRET for the
# intake review dispatch in block 2d. HOME-relative default — no node-specific
# absolute path lives in this repo — and only the publisher actually has one.
EDGE_ENV="${CCC_A2A_EDGE_ENV:-${HOME:-/root}/.a2a-broker-edge.env}"
# #2239: optional publisher config file for the CCC_SKILL_PROMOTION_* knobs.
# The promoter reads it itself (whitelist, process env wins); the collect
# subshell exports it too so the child sees the same values the 15-minute
# results cron bakes in. Sourced only when it is a regular, owner-only file we
# own — anything else is left alone and shows up in the promoter's status as
# `config_file.error`. Logged by presence, never by content.
PROMOTION_ENV="${CCC_SKILL_PROMOTION_ENV_FILE:-${HOME:-/root}/.config/ccc-node/skill-promotion.env}"
promotion_env_file_ok() { # regular file, owned by us, no group/other bits
  [ -f "$PROMOTION_ENV" ] && [ ! -L "$PROMOTION_ENV" ] && [ -O "$PROMOTION_ENV" ] || return 1
  case "$(stat -c %a "$PROMOTION_ENV" 2>/dev/null)" in [0-7]00) return 0 ;; esac
  return 1
}
promotion_env_file_state() { # present | absent | unsafe (presence only, #1766 rule)
  if promotion_env_file_ok; then echo present
  elif [ -e "$PROMOTION_ENV" ] || [ -L "$PROMOTION_ENV" ]; then echo unsafe
  else echo absent; fi
}

# Curator settings file (#2239 L1). The curator is configured by environment
# only and the managed autosave cron line has no curator options, so a node's
# owner-approved lifecycle choice (e.g. archive on, 60-day floor = #1739 v2)
# lives in this owner-only file. It is PARSED, never sourced: only the
# allow-listed CCC_SKILL_CURATOR_* keys with a short [A-Za-z0-9._-] value are
# taken, and a value already in the environment (cron line, operator export)
# wins. Same file-safety rule as the promotion env above. The curator still
# validates every value itself and fails closed on garbage.
CURATOR_ENV="${CCC_SKILL_CURATOR_ENV_FILE:-${HOME:-/root}/.config/ccc-node/skill-curator.env}"
CURATOR_ENV_KEYS="ENABLED ARCHIVE_ENABLED ARCHIVE_AFTER_DAYS STALE_AFTER_DAYS RECHECK_AFTER_DAYS BACKUP_KEEP"
CURATOR_ENV_APPLIED=""
curator_env_file_ok() { # regular file, owned by us, no group/other bits
  [ -f "$CURATOR_ENV" ] && [ ! -L "$CURATOR_ENV" ] && [ -O "$CURATOR_ENV" ] || return 1
  case "$(stat -c %a "$CURATOR_ENV" 2>/dev/null)" in [0-7]00) return 0 ;; esac
  return 1
}
curator_env_file_state() { # present | absent | unsafe (presence only)
  if curator_env_file_ok; then echo present
  elif [ -e "$CURATOR_ENV" ] || [ -L "$CURATOR_ENV" ]; then echo unsafe
  else echo absent; fi
}
load_curator_env() {
  curator_env_file_ok || return 0
  local line key value short
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|'#'*) continue ;; esac
    line="${line#export }"
    key="${line%%=*}"; value="${line#*=}"
    [ "$key" != "$line" ] || continue
    short="${key#CCC_SKILL_CURATOR_}"
    [ "$short" != "$key" ] || continue
    case " $CURATOR_ENV_KEYS " in *" $short "*) ;; *) continue ;; esac
    [[ "$value" =~ ^[A-Za-z0-9._-]{1,16}$ ]] || continue
    [ -z "${!key+x}" ] || continue
    export "$key=$value"
    CURATOR_ENV_APPLIED="${CURATOR_ENV_APPLIED:+$CURATOR_ENV_APPLIED,}$short"
  done < "$CURATOR_ENV"
}
load_curator_env

# Sweep throughput knobs (#2650): a node-local file for the few numeric limits
# an operator tunes per node — how many drafts the pre-screen reviews per night,
# the auto-mode daily install cap, the pending-expiry age. Same file-safety rule
# and precedence as the curator file (owner-only regular file; a value already
# in the environment wins); only these full key names, digits only. Parsed,
# never executed. The consumers (prescreen.py, autoinstall.sh, pending_expire)
# still bound every value themselves.
AUTOSAVE_ENV="${CCC_SKILL_AUTOSAVE_ENV_FILE:-${HOME:-/root}/.config/ccc-node/skill-autosave.env}"
AUTOSAVE_ENV_KEYS="CCC_SKILL_PRESCREEN_MAX_PER_RUN CCC_SKILL_AUTOSAVE_DAILY_CAP CCC_SKILL_PENDING_EXPIRE_DAYS"
AUTOSAVE_ENV_APPLIED=""
autosave_env_file_ok() {
  [ -f "$AUTOSAVE_ENV" ] && [ ! -L "$AUTOSAVE_ENV" ] && [ -O "$AUTOSAVE_ENV" ] || return 1
  case "$(stat -c %a "$AUTOSAVE_ENV" 2>/dev/null)" in [0-7]00) return 0 ;; esac
  return 1
}
autosave_env_file_state() { # present | absent | unsafe (presence only)
  if autosave_env_file_ok; then echo present
  elif [ -e "$AUTOSAVE_ENV" ] || [ -L "$AUTOSAVE_ENV" ]; then echo unsafe
  else echo absent; fi
}
load_autosave_env() {
  autosave_env_file_ok || return 0
  local line key value
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|'#'*) continue ;; esac
    line="${line#export }"
    key="${line%%=*}"; value="${line#*=}"
    [ "$key" != "$line" ] || continue
    case " $AUTOSAVE_ENV_KEYS " in *" $key "*) ;; *) continue ;; esac
    [[ "$value" =~ ^[0-9]{1,3}$ ]] || continue
    [ -z "${!key+x}" ] || continue
    export "$key=$value"
    AUTOSAVE_ENV_APPLIED="${AUTOSAVE_ENV_APPLIED:+$AUTOSAVE_ENV_APPLIED,}${key#CCC_SKILL_}"
  done < "$AUTOSAVE_ENV"
}
load_autosave_env

# Fleet-wide autonomy guard (#386): a single kill-switch/dry-run above every
# no-approval write. The installed layout keeps the lib under the claude tree;
# the repo checkout keeps it beside this script's ../claude. Sourced fail-open —
# a missing lib leaves ccc_autonomy_state undefined and the sweep runs as today.
AUTOSAVE_SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || echo .)"
for _autonomy_lib in \
  "$CLAUDE_DIR/hooks/lib/autonomy-guard.sh" \
  "$AUTOSAVE_SELF_DIR/../claude/hooks/lib/autonomy-guard.sh"; do
  if [ -f "$_autonomy_lib" ]; then
    # shellcheck source=claude/hooks/lib/autonomy-guard.sh
    . "$_autonomy_lib" 2>/dev/null || true
    break
  fi
done
unset _autonomy_lib

MAX_SESSIONS="${CCC_SKILL_AUTOSAVE_MAX_SESSIONS:-3}"
WINDOW_DAYS="${CCC_SKILL_AUTOSAVE_WINDOW_DAYS:-2}"
# A processed transcript becomes eligible again only after growing by this many
# bytes (persistent bridge streams keep appending to one jsonl for days).
REGROWTH_BYTES="${CCC_SKILL_AUTOSAVE_REGROWTH_BYTES:-16384}"
NOTIFY="${CCC_SKILL_AUTOSAVE_NOTIFY:-1}"
case "$MAX_SESSIONS" in ''|*[!0-9]*) MAX_SESSIONS=3 ;; esac
# #2232: bounded wait for promotion.lock in block 2d. Another holder (a
# frequent `collect --results-only` cron, a manual collect) used to make stage
# and collect return `status: locked` with ok=true, so the nightly cycle was
# skipped without any failure signal. Now both wait up to this many seconds
# and, if still locked, fail (`code=lock_timeout`) through the failure branch.
# Non-numeric or out-of-range values fall back to the default; 0 restores the
# single try (and the benign ok=true locked result).
PROMOTION_LOCK_WAIT="${CCC_SKILL_PROMOTION_LOCK_WAIT_SEC:-120}"
case "$PROMOTION_LOCK_WAIT" in ''|*[!0-9]*) PROMOTION_LOCK_WAIT=120 ;; esac
[ "${#PROMOTION_LOCK_WAIT}" -le 3 ] && [ "$PROMOTION_LOCK_WAIT" -le 600 ] || PROMOTION_LOCK_WAIT=120
# #1824: MAX_SESSIONS is a per-branch budget, so N enabled branches can draft
# up to N x MAX_SESSIONS per run. This cross-branch cap bounds the sum;
# branches run in the fixed order claude, codex, piri, danso and each stops
# once the sum reaches it. #1647 (owner decision 2026-09-29): unset now means
# a cap of 3 so staging inflow no longer multiplies with enabled branches. An
# explicit value always wins; an explicit 0 is the documented opt-out (no cap,
# the pre-#1647 behavior). Empty or malformed values fall back to the default,
# like MAX_SESSIONS does, so a typo can never silently remove the cap.
TOTAL_MAX_SESSIONS_DEFAULT=3
TOTAL_MAX_SESSIONS="${CCC_SKILL_AUTOSAVE_TOTAL_MAX_SESSIONS:-}"
TOTAL_MAX_SOURCE="env"
case "$TOTAL_MAX_SESSIONS" in
  '') TOTAL_MAX_SESSIONS=$TOTAL_MAX_SESSIONS_DEFAULT; TOTAL_MAX_SOURCE=default ;;
  *[!0-9]*) TOTAL_MAX_SESSIONS=$TOTAL_MAX_SESSIONS_DEFAULT; TOTAL_MAX_SOURCE=default-invalid ;;
esac
case "$WINDOW_DAYS" in ''|*[!0-9]*) WINDOW_DAYS=2 ;; esac
case "$REGROWTH_BYTES" in ''|*[!0-9]*) REGROWTH_BYTES=16384 ;; esac
# #1932: skill-review.sh returns this code (CCC_SKILL_REVIEW_SKIP_RC) when it
# skips a transcript as not reviewable (too few turns). Such a skip is ledgered
# so it is not revisited, but it never counts against MAX_SESSIONS: one-turn
# `claude -p` batch transcripts (memory QA, the drafting call itself) are the
# newest files every evening and used to fill the whole budget silently.
REVIEW_SKIP_RC=3

mkdir -p "$STATE_DIR" "$PENDING_DIR" 2>/dev/null
ts() { date -u +%Y-%m-%dT%H:%M:%SZ; }
log() { printf '%s %s\n' "$(ts)" "$*" 2>/dev/null >> "$LOG" || :; }

# #2843: the `autoinstall` / `promotion-stage` lines log the summary JSON cut
# at 500 bytes, which on every node ended mid-`blocked[]` (537-char lines,
# unparseable). These fixed-format count lines are derived from the same JSON
# and cannot be cut mid-meaning: counts plus code tallies only. Codes are
# re-validated by shape (anything else tallies as `other`) and skill names,
# ids and paths never appear — the log is shipped off-node. Prints nothing
# when the input is not the expected summary object.
# The autoinstall filter is duplicated in claude/hooks/skill-review.sh (hook
# path); scripts/ccc-skill-autosave.test.sh pins both to the same output.
autoinstall_counts() { # <summary-json>
  printf '%s' "$1" | jq -r '
    def n: if type == "array" then length else 0 end;
    def num: if type == "number" and . >= 0 then floor else 0 end;
    def code: if type == "string" and test("^[a-z0-9_-]{1,64}$") then . else "other" end;
    def tally: [.[]? | (if type == "object" then (.reason // "" | tostring | split(" ")[0]) else "" end) | code]
      | group_by(.) | map("\(.[0]):\(length)") | join(",") | if . == "" then "-" else . end;
    select(type == "object" and (.installed | type) == "array")
    | "installed=\(.installed | n) blocked=\(.blocked | n) blocked_reasons=\(.blocked | tally) newly_blocked=\(.newly_blocked | n) would_install=\(.would_install | n) deferred=\(.deferred | num) failed=\(.failed | num) pending=\(.pending | num) prescreen_archived=\(.prescreen_archived | n) dry_run=\(.dry_run == true)"
  ' 2>/dev/null | head -n 1
}

promotion_stage_counts() { # <summary-json>
  printf '%s' "$1" | jq -r '
    def n: if type == "array" then length else 0 end;
    def code: if type == "string" and test("^[a-z0-9_-]{1,64}$") then . else "other" end;
    def tally: [.[]? | (if type == "object" then .code else null end) | code]
      | group_by(.) | map("\(.[0]):\(length)") | join(",") | if . == "" then "-" else . end;
    select(type == "object" and (.staged | type) == "array")
    | "mode=\(.mode // "none" | code) status=\(.status // "none" | code) staged=\(.staged | n) blocked=\(.blocked | n) blocked_codes=\(.blocked | tally) errors=\(.errors | n) error_codes=\(.errors | tally) repaired=\(.repaired | n)"
  ' 2>/dev/null | head -n 1
}

# #3226: the `curator` line logged the run JSON cut at 500 bytes. Its
# `decisions[]` list (one entry per skill, with the skill name) comes before
# `counts`, so every real run was cut mid-list: the counts were lost and skill
# names reached a log that is shipped off-node (see #2843 above). The line now
# keeps only name-free top-level keys, in the curator's own order; every string
# is re-validated by shape (anything else becomes `other`) and any array is
# reduced to its length. The full result stays on the node in
# skill-autosave-curator-last.json (0600).
curator_digest() { # <summary-json>
  printf '%s' "$1" | jq -c '
    def safe:
      if type == "string" then (if test("^[A-Za-z0-9_.:+-]{0,64}$") then . else "other" end)
      elif type == "object" then with_entries(select(.key | test("^[a-z_]{1,32}$")) | .value |= safe)
      elif type == "array" then length
      else . end;
    ["ok", "command", "auto", "dry_run", "now", "changed", "skipped", "code", "config", "counts", "usage_ledgers"] as $keep
    | select(type == "object")
    | with_entries(select(.key as $k | $keep | index($k)))
    | safe
  ' 2>/dev/null | head -n 1
}

# #3226: fixed-format counts for the curator, the #2843 counterpart of
# `promotion-stage-counts`. Numbers and shape-checked codes only; a skipped run
# (interval, idle gate, disabled) or a refusal still gets one line.
curator_counts() { # <summary-json>
  printf '%s' "$1" | jq -r '
    def code: if type == "string" and test("^[a-z0-9_-]{1,64}$") then . else "other" end;
    def num: if type == "number" then floor else 0 end;
    select(type == "object" and ((.counts | type) == "object" or has("skipped") or has("code")))
    | [ "ok=\(.ok == true)", "changed=\(.changed == true)",
        (if has("skipped") then "skipped=\(.skipped | code)" else empty end),
        (if has("code") then "code=\(.code | code)" else empty end),
        (if (.counts | type) == "object"
         then (.counts as $c
               | ["checked", "seeded", "protected", "marked_stale", "kept", "archive_candidates", "archived", "reactivated"][]
               | "\(.)=\($c[.] | num)")
         else empty end),
        (if has("quarantined") then "quarantined=\(.quarantined | if type == "array" then length else 0 end)" else empty end),
        (if (.usage_ledgers | type) == "object" then "evidence=\(.usage_ledgers.evidence | code)" else empty end)
      ] | join(" ")
  ' 2>/dev/null | head -n 1
}

# #3226: the full curator result (skill names included) stays readable on the
# node, like last-collect.json for the publisher. Only a JSON object is
# written, so an empty or garbled child output never clobbers the last result.
persist_curator_summary() { # <summary-json>
  printf '%s' "$1" | jq -e 'type == "object"' >/dev/null 2>&1 || return 0
  (umask 077; printf '%s\n' "$1" > "$STATE_DIR/skill-autosave-curator-last.json") 2>/dev/null || :
}

pending_count() {
  find "$PENDING_DIR" -mindepth 1 -maxdepth 1 -type d 2>/dev/null \
    | grep -Ev '\.(approved|rejected|installed)-[0-9]+$' | wc -l | tr -d '[:space:]'
}

MODE_FILE="$STATE_DIR/skill-autosave.mode"

# approve (default; `review` is its alias, #2011) keeps the human gate; auto
# (#355) hands passing drafts to the machine-gated installer. Env wins over the
# state file. Anything that is not exactly `auto` is the human gate, so an
# unset, empty or unknown value fails safe (autoinstall.sh resolves the same).
resolve_mode() {
  local m="${CCC_SKILL_AUTOSAVE_MODE:-}"
  if [ -z "$m" ] && [ -f "$MODE_FILE" ]; then
    m="$(head -1 "$MODE_FILE" 2>/dev/null | tr -d '[:space:]')"
  fi
  case "$m" in auto) printf 'auto' ;; *) printf 'approve' ;; esac
}

# Where the effective mode came from — env, state file, or the built-in default.
mode_source() {
  if [ -n "${CCC_SKILL_AUTOSAVE_MODE:-}" ]; then printf 'env'
  elif [ -f "$MODE_FILE" ]; then printf 'state-file'
  else printf 'default'
  fi
}

# #2011 advised auto nodes back to review because auto installed LLM-drafted
# skills with no reviewer before install. #2631 put the prescreen reviewer in
# front of every auto install (approve only; revise/reject archived; daily
# cap), and the owner then set every node to auto (2026-11-03, #2631 item 4).
# So an auto node with that gate gets a factual `gate:` line; the advisory is
# kept for auto with the gate switched off, which is the #2011 case again.
# Same switch and parsing as skill-review/autoinstall.sh, which the sweep runs
# as a child with this environment.
auto_prescreen_gate() { # 0 when auto installs need a prescreen `approve`
  case "${CCC_SKILL_AUTOINSTALL_REQUIRE_PRESCREEN:-1}" in 0|false|no|off) return 1 ;; *) return 0 ;; esac
}
auto_gate_info() {
  local cap="${CCC_SKILL_AUTOSAVE_DAILY_CAP:-3}"
  case "$cap" in ''|*[!0-9]*) cap=3 ;; esac
  printf 'auto installs only prescreen-approved drafts (revise/reject archived, restorable via pending-restore; daily cap %s) — fleet setting since 2026-11-03 (#2631)' "$cap"
}
AUTO_ADVISORY="auto mode with CCC_SKILL_AUTOINSTALL_REQUIRE_PRESCREEN=0 installs LLM-drafted skills with no reviewer before install (#2011). Restore the prescreen gate, or migrate explicitly: ccc-skill-autosave.sh set-mode review"

# Run the central promoter with the publisher edge env loaded (#1766). Sourced
# inside a subshell so A2A_EDGE_SECRET reaches exactly the child that dispatches
# the intake review round and nothing else — not this script's environment, not
# any other step, never a log line. The file's own output is discarded and a
# malformed file is swallowed: a broken env file must not fail the sweep, and
# nothing it prints may reach the log. `set -a` covers both `KEY=value` and
# `export KEY=value` files; `set +u` keeps one that reads an unset variable from
# aborting the subshell under this script's `set -u`.
collect_with_edge_env() {
  (
    # #2239: the publisher config file goes first so the edge env (next) and
    # the process env (restored below) both win over it. `set -a` sourcing
    # would otherwise let the file clobber a knob the cron line baked or the
    # operator exported, so every CCC_SKILL_PROMOTION_* value already in the
    # environment is remembered and re-exported afterwards — the same
    # precedence the promoter's own loader applies.
    if promotion_env_file_ok; then
      _keep=()
      for _k in $(compgen -e CCC_SKILL_PROMOTION_ 2>/dev/null || true); do
        _keep+=("$_k=${!_k}")
      done
      set +u
      set -a
      # shellcheck disable=SC1090
      . "$PROMOTION_ENV" >/dev/null 2>&1 || :
      set +a
      set -u
      [ "${#_keep[@]}" -eq 0 ] || export "${_keep[@]}"
      unset _keep _k
    fi
    if [ -f "$EDGE_ENV" ]; then
      set +u
      set -a
      # shellcheck disable=SC1090
      . "$EDGE_ENV" >/dev/null 2>&1 || :
      set +a
      set -u
    fi
    python3 "$PROMOTER" "$@" 2>>"$LOG"
  )
}

# #2203: keep the full collect result readable after the fact, success or not.
# Only a JSON object is written, so a crashed child (empty or traceback-free
# stdout) never clobbers the previous result with garbage.
persist_collect_summary() { # <summary-json>
  [ -d "$STATE_DIR/skill-promotion" ] || return 0
  printf '%s' "$1" | jq -e 'type == "object"' >/dev/null 2>&1 || return 0
  (umask 077; printf '%s\n' "$1" > "$STATE_DIR/skill-promotion/last-collect.json") 2>/dev/null || :
}

# #2203: a failed collect used to log one fixed line and drop the summary, so
# the 2026-10-08 publisher failure cause was unrecoverable. Emit a shape-checked
# digest: the top-level `code` and up to 8 `source:code` error pairs. Anything
# that does not match the expected label/code charset is dropped, not logged.
collect_failure_digest() { # <summary-json>
  printf '%s' "$1" | jq -r '
    def safe_code: if type == "string" and test("^[a-z0-9_]{1,64}$") then . else "unknown" end;
    def safe_source: if type == "string" and test("^[A-Za-z0-9._:-]{1,64}$") then . else "-" end;
    [ (if has("code") then " code=\(.code | safe_code)" else empty end),
      (if (.errors | type) == "array" and (.errors | length) > 0
       then " errors=\(.errors | length)[\([.errors[:8][] | select(type == "object")
              | "\(.source | safe_source):\(.code | safe_code)"] | join(","))]"
       else empty end)
    ] | join("")' 2>/dev/null || :
}

# #2285: exporter skip diagnostics (a triggerless legacy envelope left in place
# at its source) are reported in `blocked`, separate from `errors`, so they no
# longer turn the collect line into `failed`. Keep them visible on their own
# line: count plus up to 8 shape-checked `source:name` pairs.
collect_blocked_digest() { # <summary-json>
  printf '%s' "$1" | jq -r '
    def safe_source: if type == "string" and test("^[A-Za-z0-9._:-]{1,64}$") then . else "-" end;
    def safe_name: if type == "string" and test("^[a-z0-9][a-z0-9-]{0,79}$") then . else "-" end;
    def safe_code: if type == "string" and test("^[a-z0-9_]{1,64}$") then . else "unknown" end;
    select((.blocked | type) == "array" and (.blocked | length) > 0)
    | "count=\(.blocked | length) [\([.blocked[:8][] | select(type == "object")
        | "\(.source | safe_source):\(.name | safe_name):\(.code | safe_code)"] | join(","))]"
  ' 2>/dev/null || :
}

# Curator switches (#2011). The curator itself validates the exact values and
# fails closed on garbage; the sweep only needs the off-switch direction.
curator_enabled() {
  case "$(printf '%s' "${CCC_SKILL_CURATOR_ENABLED:-true}" | tr '[:upper:]' '[:lower:]')" in
    0|false|no|off) return 1 ;;
    *) return 0 ;;
  esac
}
curator_archive_state() {
  case "$(printf '%s' "${CCC_SKILL_CURATOR_ARCHIVE_ENABLED:-false}" | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|on) printf 'ENABLED' ;;
    *) printf 'off' ;;
  esac
}

MODE="${1:-run}"

# --- set-mode: explicit, idempotent mode migration (#2011) -------------------
# The only supported way to move an existing node between modes. It writes the
# canonical value (`review` is stored as `approve`, which every reader —
# this sweep, autoinstall.sh, skill-review.sh — already treats as the human
# gate) atomically, owner-only, and logs the transition. Re-running with the
# same target is a no-op. Runs before the off-switch/autonomy gates on purpose:
# moving TO the human gate must work even while the sweep is paused.
if [ "$MODE" = "set-mode" ]; then
  want="${2:-}"
  case "$want" in
    review|approve) target="approve" ;;
    auto) target="auto" ;;
    *)
      echo "usage: ccc-skill-autosave.sh set-mode review|approve|auto" >&2
      exit 2
      ;;
  esac
  current=""
  [ -f "$MODE_FILE" ] && current="$(head -1 "$MODE_FILE" 2>/dev/null | tr -d '[:space:]')"
  if [ -f "$MODE_FILE" ] && [ "$current" = "$target" ]; then
    echo "set-mode: unchanged ($MODE_FILE already '$target')"
  else
    tmp="$MODE_FILE.tmp.$$"
    if ( umask 077; printf '%s\n' "$target" > "$tmp" ) 2>/dev/null && mv -f "$tmp" "$MODE_FILE" 2>/dev/null; then
      log "set-mode from=${current:-unset} to=$target"
      echo "set-mode: $MODE_FILE ${current:-unset} -> $target"
    else
      rm -f "$tmp" 2>/dev/null
      echo "set-mode: failed to write $MODE_FILE" >&2
      exit 1
    fi
  fi
  if [ -n "${CCC_SKILL_AUTOSAVE_MODE:-}" ] && [ "$(resolve_mode)" != "$target" ]; then
    echo "set-mode: WARNING env CCC_SKILL_AUTOSAVE_MODE=${CCC_SKILL_AUTOSAVE_MODE} overrides the state file; unset it (cron entry / shell profile) for '$target' to take effect" >&2
  fi
  echo "effective mode: $(resolve_mode) (source: $(mode_source))"
  exit 0
fi

# --- pending-expire / pending-restore: manual entry points for #2184 ----------
# Same helper the sweep runs in step 2c2. `pending-expire` honours --dry-run
# and CCC_SKILL_PENDING_EXPIRE_DAYS; `pending-restore <name>` moves one
# archived draft back into the queue (and logs a manifest row). Both print
# the helper's JSON and exit with its code, so an operator sees exactly what
# the nightly sweep would do.
if [ "$MODE" = "pending-expire" ] || [ "$MODE" = "pending-restore" ]; then
  if [ ! -f "$PENDING_EXPIRE" ] || ! command -v python3 >/dev/null 2>&1; then
    echo "$MODE: helper unavailable ($PENDING_EXPIRE / python3)" >&2
    exit 1
  fi
  if [ "$MODE" = "pending-expire" ]; then
    pe_args="run"
    case "${2:-}" in
      --dry-run) pe_args="run --dry-run" ;;
      '') ;;
      *) echo "usage: ccc-skill-autosave.sh pending-expire [--dry-run]" >&2; exit 2 ;;
    esac
    # shellcheck disable=SC2086  # pe_args is a fixed word list built above
    out="$(CCC_SKILL_REVIEW_STATE_DIR="$STATE_DIR" python3 "$PENDING_EXPIRE" $pe_args)"; rc=$?
    log "pending-expire manual $(printf '%s' "$out" | head -c 500)"
  else
    [ -n "${2:-}" ] || { echo "usage: ccc-skill-autosave.sh pending-restore <draft-dir-name>" >&2; exit 2; }
    out="$(CCC_SKILL_REVIEW_STATE_DIR="$STATE_DIR" python3 "$PENDING_EXPIRE" restore "$2")"; rc=$?
    log "pending-restore manual $(printf '%s' "$out" | head -c 500)"
  fi
  printf '%s\n' "$out"
  exit "$rc"
fi

# --- reindex: manual entry point for #2283 -------------------------------------
# Same rebuild the sweep runs in step 2a'. Prints the JSON summary and exits
# with the helper's code so an operator can heal a node's index on demand.
if [ "$MODE" = "reindex" ]; then
  if [ ! -f "$REVIEW" ]; then
    echo "reindex: helper unavailable ($REVIEW)" >&2
    exit 1
  fi
  out="$(CCC_SKILL_REVIEW_STATE_DIR="$STATE_DIR" bash "$REVIEW" reindex)"; rc=$?
  log "reindex manual $(printf '%s' "$out" | head -c 300)"
  printf '%s\n' "$out"
  exit "$rc"
fi

# --- prescreen: manual entry point for #2183 -----------------------------------
# Same helper the sweep runs in step 2c3. `--dry-run` lists the drafts the
# next sweep would hand to the reviewer without calling it.
if [ "$MODE" = "prescreen" ]; then
  if [ ! -f "$PRESCREEN" ] || ! command -v python3 >/dev/null 2>&1; then
    echo "prescreen: helper unavailable ($PRESCREEN / python3)" >&2
    exit 1
  fi
  ps_args="run"
  case "${2:-}" in
    --dry-run) ps_args="run --dry-run" ;;
    '') ;;
    *) echo "usage: ccc-skill-autosave.sh prescreen [--dry-run]" >&2; exit 2 ;;
  esac
  # shellcheck disable=SC2086  # ps_args is a fixed word list built above
  out="$(CCC_SKILL_REVIEW_STATE_DIR="$STATE_DIR" CCC_NODE="${CCC_NODE:-$(hostname -s 2>/dev/null || echo node)}" python3 "$PRESCREEN" $ps_args)"; rc=$?
  log "prescreen manual $(printf '%s' "$out" | head -c 500)"
  printf '%s\n' "$out"
  exit "$rc"
fi

if [ "$MODE" = "status" ]; then
  echo "mode: $(resolve_mode) (source: $(mode_source); approve/review = human review before install [default], auto = machine gate + post-hoc notify)"
  if [ "$(resolve_mode)" = "auto" ]; then
    if auto_prescreen_gate; then echo "gate: $(auto_gate_info)"; else echo "advisory: $AUTO_ADVISORY"; fi
  fi
  echo "off-switch: $([ -f "$STATE_DIR/skill-autosave.disabled" ] && echo ON || echo off)"
  echo "autonomy: $(declare -f ccc_autonomy_state >/dev/null 2>&1 && ccc_autonomy_state || echo active) (kill = skip whole sweep, dry-run = draft/report only)"
  if curator_enabled; then
    echo "curator: enabled, archive moves $(curator_archive_state) (default mark-only: stale = observation list, archive-candidate = report only; #2011/#1739. CCC_SKILL_CURATOR_ENABLED=false turns it off; first auto run only seeds the interval timer)"
  else
    echo "curator: disabled (CCC_SKILL_CURATOR_ENABLED=${CCC_SKILL_CURATOR_ENABLED:-})"
  fi
  # #1647: the effective drafting budget and where the total cap came from, so
  # the 2-week re-measurement can tell default-capped nodes from opt-outs.
  if [ "$TOTAL_MAX_SESSIONS" -gt 0 ]; then _total_desc="$TOTAL_MAX_SESSIONS"; else _total_desc="0 (no cap)"; fi
  echo "drafting budget: per-branch max=$MAX_SESSIONS, total max=$_total_desc (source: $TOTAL_MAX_SOURCE; CCC_SKILL_AUTOSAVE_TOTAL_MAX_SESSIONS, default 3, explicit 0 = no cap; #1824/#1647)"
  echo "pending skill drafts: $(pending_count)"
  # #2184: age profile of the undecided queue and the expiry setting, so a
  # backlog is visible before doctor's 60-day warning fires.
  if [ -f "$PENDING_EXPIRE" ] && command -v python3 >/dev/null 2>&1; then
    _pe="$(CCC_SKILL_REVIEW_STATE_DIR="$STATE_DIR" python3 "$PENDING_EXPIRE" status 2>/dev/null)" \
      && echo "pending expiry: $(printf '%s' "$_pe" | jq -r '"days=\(.expire_days // "off") undecided=\(.undecided) <7d=\(.buckets.lt7d) 7-30d=\(.buckets.d7_30) 30-60d=\(.buckets.d30_60) 60-90d=\(.buckets.d60_90) >=90d=\(.buckets.ge90d) oldest=\(.oldest_days // "-")d archived=\(.archived)"' 2>/dev/null) (CCC_SKILL_PENDING_EXPIRE_DAYS; pending-expire [--dry-run] / pending-restore <name>; #2184)"
  fi
  # #2183: what the pre-screen did last and how much of the queue carries a verdict.
  if [ -f "$PRESCREEN" ] && command -v python3 >/dev/null 2>&1; then
    _ps="$(CCC_SKILL_REVIEW_STATE_DIR="$STATE_DIR" python3 "$PRESCREEN" status 2>/dev/null)" \
      && echo "prescreen: $(printf '%s' "$_ps" | jq -r '"last=\(.last.ts // "never") status=\(.last.status // "-") reviewed=\(.last.reviewed // 0) archived=\((.last.archived // []) | length) errors=\(.last.errors // 0) | queue approve=\(.queue.approve) revise=\(.queue.revise) reject=\(.queue.reject) error=\(.queue.error) unscreened=\(.queue.unscreened) | max/run=\(.max_per_run // "off")"' 2>/dev/null) (CCC_SKILL_PRESCREEN_MAX_PER_RUN; prescreen [--dry-run]; #2183)"
  fi
  # #1932: sweeps can report drafted_sessions>0 every day while no transcript
  # ever reaches the drafting LLM. skill-review-last.json is written only after
  # a real drafting call, so its age is the honest "is drafting alive" signal.
  last_review="never"
  if [ -f "$STATE_DIR/skill-review-last.json" ]; then
    last_review="$(date -u -r "$STATE_DIR/skill-review-last.json" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo unknown)"
  fi
  echo "last drafting review: $last_review (skill-review-last.json; stale while sweeps log 'review ok' = drafting is stalled, #1932)"
  # Presence only, never the value (#1766): absent on a publisher is exactly the
  # wiring gap that stalled six intake PRs, so it has to be visible at a glance.
  echo "a2a edge env: $([ -f "$EDGE_ENV" ] && echo present || echo absent) ($EDGE_ENV — exports A2A_EDGE_SECRET for the 2d intake review dispatch; publisher only)"
  # #2239: same presence-only rule. `unsafe` = exists but is not a regular
  # owner-only file we own, so neither the sweep nor the promoter reads it.
  echo "promotion env file: $(promotion_env_file_state) ($PROMOTION_ENV — CCC_SKILL_PROMOTION_* knobs for the 2d collect and the results cron; process env wins; python3 \"$PROMOTER\" status shows config_file/effective)"
  echo "autosave env file: $(autosave_env_file_state) ($AUTOSAVE_ENV — CCC_SKILL_PRESCREEN_MAX_PER_RUN / CCC_SKILL_AUTOSAVE_DAILY_CAP / CCC_SKILL_PENDING_EXPIRE_DAYS, digits only; process env wins; #2650) applied=${AUTOSAVE_ENV_APPLIED:-none}"
  echo "curator env file: $(curator_env_file_state) ($CURATOR_ENV — allow-listed CCC_SKILL_CURATOR_* keys; process env wins) applied=${CURATOR_ENV_APPLIED:-none} archive_after_days=${CCC_SKILL_CURATOR_ARCHIVE_AFTER_DAYS:-90(default)}"
  echo "candidates report: $(ls -la "$STATE_DIR/skill-candidates.md" 2>/dev/null || echo none)"
  echo "-- ledger (last 5) --";      tail -5 "$LEDGER" 2>/dev/null
  echo "-- autosave installs (last 5) --"; tail -5 "$STATE_DIR/skill-autosave-install.jsonl" 2>/dev/null
  echo "-- log (last 10) --";        tail -10 "$LOG" 2>/dev/null
  exit 0
fi

if [ "$MODE" != "run" ]; then
  echo "usage: ccc-skill-autosave.sh [run|status|set-mode review|approve|auto|pending-expire [--dry-run]|pending-restore <name>|prescreen [--dry-run]|reindex]" >&2
  exit 0
fi

if [ -f "$STATE_DIR/skill-autosave.disabled" ]; then
  log "skip reason=disabled pid=$$"
  exit 0
fi

# Fleet-wide autonomy guard (#386). kill halts the whole sweep: no drafting LLM
# call, no pending-draft staging, no notify — nothing this sweep does is an
# approved write. dry-run/active proceed here; the install layer (autoinstall)
# self-guards, so under dry-run drafts still stage for human review but nothing
# auto-installs. Fail-open: undefined guard (missing lib) => active.
AUTONOMY_STATE="active"
if declare -f ccc_autonomy_state >/dev/null 2>&1; then
  AUTONOMY_STATE="$(ccc_autonomy_state 2>/dev/null || echo active)"
fi
if [ "$AUTONOMY_STATE" = "kill" ]; then
  log "skip reason=autonomy-kill pid=$$"
  declare -f ccc_autonomy_record >/dev/null 2>&1 \
    && CCC_STATE_DIR="$STATE_DIR" ccc_autonomy_record skill-autosave kill sweep
  exit 0
fi

# ccc-side-effect: skill_autosave.sweep
# --- 1) refresh the deterministic candidate report (best-effort) -------------
if [ -f "$SCAN" ]; then
  if bash "$SCAN" >/dev/null 2>>"$LOG"; then
    log "scan ok out=$STATE_DIR/skill-candidates.md"
  else
    log "scan failed (non-fatal)"
  fi
else
  log "scan skipped reason=no-scanner path=$SCAN"
fi

# --- 2) draft skills from recent, unprocessed transcripts --------------------
drafted=0
codex_drafted=0
piri_drafted=0
danso_drafted=0
skipped_unreviewable=0
# #1824: true once the optional cross-branch cap is spent; logs which branch
# stopped so a capped run is distinguishable from an idle one.
total_budget_spent() { # <branch-label>
  [ "$TOTAL_MAX_SESSIONS" -gt 0 ] || return 1
  [ $((drafted + codex_drafted + piri_drafted + danso_drafted)) -ge "$TOTAL_MAX_SESSIONS" ] || return 1
  log "$1 budget-stop reason=total-max-sessions total_max=$TOTAL_MAX_SESSIONS"
  return 0
}
if [ ! -f "$REVIEW" ]; then
  log "review skipped reason=no-skill-review path=$REVIEW"
elif [ -f "$STATE_DIR/skill-review.disabled" ]; then
  log "review skipped reason=skill-review-disabled"
else
  touch "$LEDGER" 2>/dev/null
  before="$(pending_count)"
  while IFS= read -r transcript; do
    [ "$drafted" -ge "$MAX_SESSIONS" ] && break
    total_budget_spent review && break
    [ -f "$transcript" ] || continue
    sid="$(basename "$transcript" .jsonl)"
    size="$(wc -c < "$transcript" 2>/dev/null | tr -d '[:space:]')"
    case "$size" in ''|*[!0-9]*) size=0 ;; esac
    last_size="$(awk -F'\t' -v s="$sid" '$1==s {sz=$3} END {print sz+0}' "$LEDGER" 2>/dev/null)"
    case "$last_size" in ''|*[!0-9]*) last_size=0 ;; esac
    if [ "$last_size" -gt 0 ] && [ $((size - last_size)) -lt "$REGROWTH_BYTES" ]; then
      continue
    fi
    # skill-review.sh derives cwd/project from the transcript path itself; the
    # "manual" trigger bypasses its hook cooldown (this sweep budgets itself).
    review_rc=0
    jq -nc --arg sid "$sid" --arg tp "$transcript" \
        '{session_id:$sid, transcript_path:$tp}' 2>/dev/null \
        | CCC_SKILL_REVIEW_STATE_DIR="$STATE_DIR" CCC_SKILL_REVIEW_SKIP_RC="$REVIEW_SKIP_RC" \
            bash "$REVIEW" manual >>"$LOG" 2>&1 || review_rc=$?
    if [ "$review_rc" = 0 ] || [ "$review_rc" = "$REVIEW_SKIP_RC" ]; then
      tmp="$LEDGER.tmp.$$"
      { awk -F'\t' -v s="$sid" '$1!=s' "$LEDGER" 2>/dev/null;
        printf '%s\t%s\t%s\n' "$sid" "$(ts)" "$size"; } > "$tmp" 2>/dev/null \
        && mv "$tmp" "$LEDGER" 2>/dev/null
    fi
    if [ "$review_rc" = 0 ]; then
      drafted=$((drafted + 1))
      log "review ok session=$sid size=$size"
    elif [ "$review_rc" = "$REVIEW_SKIP_RC" ]; then
      skipped_unreviewable=$((skipped_unreviewable + 1))
      log "review skipped session=$sid size=$size reason=not-reviewable (no budget used)"
    else
      log "review failed session=$sid (non-fatal)"
    fi
  done < <(find "$PROJECTS_DIR" -name '*.jsonl' -type f -mtime -"$WINDOW_DAYS" -print0 2>/dev/null \
             | xargs -0 -r ls -t 2>/dev/null)

  # #1867: a non-Claude lane whose opt-in is simply absent (not an explicit
  # CCC_SKILL_<LANE>_DRAFTING=0) while its session tree holds recent sessions is
  # the signature of lost cron baking — a piri node's lane logged the ordinary
  # "not-enabled" skip for nine days. Probe with -quit (first hit only) and
  # surface it as a WARN line below instead of a routine skip.
  lanes_not_enabled=""
  lane_has_recent_sessions() { # <sessions-dir>...
    local _dir
    for _dir in "$@"; do
      [ -d "$_dir" ] || continue
      [ -n "$(find "$_dir" -name '*.jsonl' -type f -mtime -"$WINDOW_DAYS" -print -quit 2>/dev/null)" ] && return 0
    done
    return 1
  }
  note_lane_not_enabled() { # <lane> <explicit-opt-in-value> <sessions-dir>... -> $lane_hint
    local lane="$1" explicit="$2"
    shift 2
    lane_hint=""
    [ -z "$explicit" ] || return 0
    lane_has_recent_sessions "$@" || return 0
    lanes_not_enabled="${lanes_not_enabled:+$lanes_not_enabled,}$lane"
    lane_hint=" recent_sessions=yes"
  }

  # --- 2a) codex branch (#1353, opt-in) --------------------------------------
  # Codex sessions live in $CODEX_HOME/sessions/**/rollout-*.jsonl with a
  # different record shape, so the drafting brain above never sees them. When
  # opted in, each rollout is projected into the Claude transcript shape
  # (codex-rollout-normalize.py) into a branch-local tree, then pushed through
  # the SAME skill-review.sh pipeline with CCC_SKILL_PROVIDER=codex — provider.sh
  # then routes installs to $CODEX_HOME/skills, promotion staging reads the
  # branch provider from .autosave-meta.json, and scan.sh reuses the normalized
  # tree via CLAUDE_PROJECTS_DIR — all unchanged downstream.
  # Default OFF (CCC_SKILL_CODEX_DRAFTING=1, or state file
  # skill-autosave.codex-drafting): nodes without the flag pay nothing — the
  # sessions tree is not walked (only a -quit recency probe, #1867).
  # Machine-driven codex_exec sessions are excluded at projection time
  # (self-reference bias, same as promotion's self-review ban);
  # CCC_SKILL_CODEX_INCLUDE_EXEC=1 lifts it.
  codex_drafted=0
  codex_opt_in="${CCC_SKILL_CODEX_DRAFTING:-}"
  if [ -z "$codex_opt_in" ] && [ -f "$STATE_DIR/skill-autosave.codex-drafting" ]; then
    codex_opt_in=1
  fi
  codex_home="${CODEX_HOME:-${HOME:-/root}/.codex}"
  codex_normalizer="${CCC_SKILL_CODEX_NORMALIZE_CMD:-}"
  if [ -z "$codex_normalizer" ]; then
    for _codex_norm in "$CLAUDE_DIR/hooks/codex-rollout-normalize.py" \
                       "$AUTOSAVE_SELF_DIR/codex-rollout-normalize.py" \
                       "$AUTOSAVE_SELF_DIR/../scripts/codex-rollout-normalize.py"; do
      [ -f "$_codex_norm" ] && { codex_normalizer="$_codex_norm"; break; }
    done
    unset _codex_norm
  fi
  if [ "$codex_opt_in" != "1" ]; then
    note_lane_not_enabled codex "${CCC_SKILL_CODEX_DRAFTING:-}" "$codex_home/sessions"
    log "codex skipped reason=not-enabled$lane_hint"
  elif [ ! -f "$codex_normalizer" ]; then
    log "codex skipped reason=no-normalizer"
  elif [ ! -d "$codex_home/sessions" ]; then
    log "codex skipped reason=no-sessions-tree path=$codex_home/sessions"
  else
    codex_tree="$STATE_DIR/codex-normalized"
    codex_ledger="$STATE_DIR/skill-autosave.codex-seen"
    mkdir -p "$codex_tree" 2>/dev/null
    touch "$codex_ledger" 2>/dev/null
    codex_record_ledger() {
      local tmp="$codex_ledger.tmp.$$"
      { awk -F'\t' -v s="$1" '$1!=s' "$codex_ledger" 2>/dev/null;
        printf '%s\t%s\t%s\n' "$1" "$(ts)" "$2"; } > "$tmp" 2>/dev/null \
        && mv "$tmp" "$codex_ledger" 2>/dev/null
    }
    while IFS= read -r rollout; do
      [ "$codex_drafted" -ge "$MAX_SESSIONS" ] && break
      total_budget_spent codex && break
      [ -f "$rollout" ] || continue
      sid="$(basename "$rollout" .jsonl)"
      size="$(wc -c < "$rollout" 2>/dev/null | tr -d '[:space:]')"
      case "$size" in ''|*[!0-9]*) size=0 ;; esac
      last_size="$(awk -F'\t' -v s="$sid" '$1==s {sz=$3} END {print sz+0}' "$codex_ledger" 2>/dev/null)"
      case "$last_size" in ''|*[!0-9]*) last_size=0 ;; esac
      if [ "$last_size" -gt 0 ] && [ $((size - last_size)) -lt "$REGROWTH_BYTES" ]; then
        continue
      fi
      norm_args=("--out-dir" "$codex_tree")
      [ "${CCC_SKILL_CODEX_INCLUDE_EXEC:-0}" = "1" ] && norm_args+=("--include-exec")
      summary="$(python3 "$codex_normalizer" "$rollout" "${norm_args[@]}" 2>>"$LOG")" || {
        log "codex normalize failed session=$sid (non-fatal)"
        continue
      }
      excluded="$(printf '%s' "$summary" | jq -r '.excluded // false' 2>/dev/null)"
      empty="$(printf '%s' "$summary" | jq -r '.empty // false' 2>/dev/null)"
      out_path="$(printf '%s' "$summary" | jq -r '.out_path // empty' 2>/dev/null)"
      if [ "$excluded" = "true" ]; then
        codex_record_ledger "$sid" "$size"
        log "codex excluded session=$sid reason=codex_exec"
        continue
      fi
      if [ "$empty" = "true" ] || [ -z "$out_path" ] || [ ! -f "$out_path" ]; then
        codex_record_ledger "$sid" "$size"
        log "codex empty projection session=$sid"
        continue
      fi
      # Scoped branch env: provider.sh resolves the codex install target
      # ($CODEX_HOME/skills) from CCC_SKILL_PROVIDER, skill-review.sh re-roots
      # its project discovery at the normalized tree, and the shared
      # CCC_SKILL_REVIEW_STATE_DIR keeps the pending queue and the autoinstall
      # daily-cap ledger summed across both branches (#1353).
      review_rc=0
      jq -nc --arg sid "$sid" --arg tp "$out_path" \
          '{session_id:$sid, transcript_path:$tp}' 2>/dev/null \
          | env CCC_SKILL_PROVIDER=codex \
                CLAUDE_PROJECTS_DIR="$codex_tree" \
                CCC_SKILL_REVIEW_STATE_DIR="$STATE_DIR" \
                CCC_SKILL_REVIEW_SKIP_RC="$REVIEW_SKIP_RC" \
                bash "$REVIEW" manual >>"$LOG" 2>&1 || review_rc=$?
      if [ "$review_rc" = 0 ]; then
        codex_drafted=$((codex_drafted + 1))
        codex_record_ledger "$sid" "$size"
        log "codex review ok session=$sid size=$size"
      elif [ "$review_rc" = "$REVIEW_SKIP_RC" ]; then
        skipped_unreviewable=$((skipped_unreviewable + 1))
        codex_record_ledger "$sid" "$size"
        log "codex review skipped session=$sid size=$size reason=not-reviewable (no budget used)"
      else
        log "codex review failed session=$sid (non-fatal)"
      fi
    done < <(find "$codex_home/sessions" -name '*.jsonl' -type f -mtime -"$WINDOW_DAYS" -print0 2>/dev/null \
               | xargs -0 -r ls -t 2>/dev/null)
    log "codex sweep done drafted_sessions=$codex_drafted"
  fi

  # --- 2b) piri branch (opt-in, mirrors the #1353 codex branch) ---------------
  # Piri (pi) sessions live in $PIRI_CODING_AGENT_DIR/sessions/**/*.jsonl with a
  # different record shape, so the drafting brain above never sees them. When
  # opted in, each session is projected into the Claude transcript shape
  # (piri-session-normalize.py) into a branch-local tree, then pushed through
  # the SAME skill-review.sh pipeline with CCC_SKILL_PROVIDER=piri — provider.sh
  # then routes installs to the piri skills dir, promotion staging reads the
  # branch provider from .autosave-meta.json, and scan.sh reuses the normalized
  # tree via CLAUDE_PROJECTS_DIR — all unchanged downstream.
  # Default OFF (CCC_SKILL_PIRI_DRAFTING=1, or state file
  # skill-autosave.piri-drafting): nodes without the flag pay nothing — the
  # sessions tree is not walked (only a -quit recency probe, #1867).
  piri_drafted=0
  piri_opt_in="${CCC_SKILL_PIRI_DRAFTING:-}"
  if [ -z "$piri_opt_in" ] && [ -f "$STATE_DIR/skill-autosave.piri-drafting" ]; then
    piri_opt_in=1
  fi
  piri_home="${PIRI_CODING_AGENT_DIR:-${HOME:-/root}/.piri/agent}"
  piri_normalizer="${CCC_SKILL_PIRI_NORMALIZE_CMD:-}"
  if [ -z "$piri_normalizer" ]; then
    for _piri_norm in "$CLAUDE_DIR/hooks/piri-session-normalize.py" \
                       "$AUTOSAVE_SELF_DIR/piri-session-normalize.py" \
                       "$AUTOSAVE_SELF_DIR/../scripts/piri-session-normalize.py"; do
      [ -f "$_piri_norm" ] && { piri_normalizer="$_piri_norm"; break; }
    done
    unset _piri_norm
  fi
  if [ "$piri_opt_in" != "1" ]; then
    note_lane_not_enabled piri "${CCC_SKILL_PIRI_DRAFTING:-}" "$piri_home/sessions"
    log "piri skipped reason=not-enabled$lane_hint"
  elif [ ! -f "$piri_normalizer" ]; then
    log "piri skipped reason=no-normalizer"
  elif [ ! -d "$piri_home/sessions" ]; then
    log "piri skipped reason=no-sessions-tree path=$piri_home/sessions"
  else
    piri_tree="$STATE_DIR/piri-normalized"
    piri_ledger="$STATE_DIR/skill-autosave.piri-seen"
    mkdir -p "$piri_tree" 2>/dev/null
    touch "$piri_ledger" 2>/dev/null
    piri_record_ledger() {
      local tmp="$piri_ledger.tmp.$$"
      { awk -F'\t' -v s="$1" '$1!=s' "$piri_ledger" 2>/dev/null;
        printf '%s\t%s\t%s\n' "$1" "$(ts)" "$2"; } > "$tmp" 2>/dev/null \
        && mv "$tmp" "$piri_ledger" 2>/dev/null
    }
    while IFS= read -r session; do
      [ "$piri_drafted" -ge "$MAX_SESSIONS" ] && break
      total_budget_spent piri && break
      [ -f "$session" ] || continue
      sid="$(basename "$session" .jsonl)"
      size="$(wc -c < "$session" 2>/dev/null | tr -d '[:space:]')"
      case "$size" in ''|*[!0-9]*) size=0 ;; esac
      last_size="$(awk -F'\t' -v s="$sid" '$1==s {sz=$3} END {print sz+0}' "$piri_ledger" 2>/dev/null)"
      case "$last_size" in ''|*[!0-9]*) last_size=0 ;; esac
      if [ "$last_size" -gt 0 ] && [ $((size - last_size)) -lt "$REGROWTH_BYTES" ]; then
        continue
      fi
      summary="$(python3 "$piri_normalizer" "$session" --out-dir "$piri_tree" 2>>"$LOG")" || {
        log "piri normalize failed session=$sid (non-fatal)"
        continue
      }
      empty="$(printf '%s' "$summary" | jq -r '.empty // false' 2>/dev/null)"
      out_path="$(printf '%s' "$summary" | jq -r '.out_path // empty' 2>/dev/null)"
      if [ "$empty" = "true" ] || [ -z "$out_path" ] || [ ! -f "$out_path" ]; then
        piri_record_ledger "$sid" "$size"
        log "piri empty projection session=$sid"
        continue
      fi
      # Scoped branch env: provider.sh resolves the piri install target
      # (~/.piri/agent/skills) from CCC_SKILL_PROVIDER, skill-review.sh re-roots
      # its project discovery at the normalized tree, and the shared
      # CCC_SKILL_REVIEW_STATE_DIR keeps the pending queue and the autoinstall
      # daily-cap ledger summed across all branches (codex #1353 precedent).
      review_rc=0
      jq -nc --arg sid "$sid" --arg tp "$out_path" \
          '{session_id:$sid, transcript_path:$tp}' 2>/dev/null \
          | env CCC_SKILL_PROVIDER=piri \
                CLAUDE_PROJECTS_DIR="$piri_tree" \
                CCC_SKILL_REVIEW_STATE_DIR="$STATE_DIR" \
                CCC_SKILL_REVIEW_SKIP_RC="$REVIEW_SKIP_RC" \
                bash "$REVIEW" manual >>"$LOG" 2>&1 || review_rc=$?
      if [ "$review_rc" = 0 ]; then
        piri_drafted=$((piri_drafted + 1))
        piri_record_ledger "$sid" "$size"
        log "piri review ok session=$sid size=$size"
      elif [ "$review_rc" = "$REVIEW_SKIP_RC" ]; then
        skipped_unreviewable=$((skipped_unreviewable + 1))
        piri_record_ledger "$sid" "$size"
        log "piri review skipped session=$sid size=$size reason=not-reviewable (no budget used)"
      else
        log "piri review failed session=$sid (non-fatal)"
      fi
    done < <(find "$piri_home/sessions" -name '*.jsonl' -type f -mtime -"$WINDOW_DAYS" -print0 2>/dev/null \
               | xargs -0 -r ls -t 2>/dev/null)
    log "piri sweep done drafted_sessions=$piri_drafted"
  fi

  # --- 2c) danso branch (opt-in, #1660; mirrors the codex/piri branches) ------
  # Danso session journals are Pi Session JSONL v3 compatible, so the same
  # projector works; the journal tree (<CCC_DANSO_STATE_DIR>/{journals,
  # chatgpt-journals, glm-journals}[-audience/<scope>]/<uuid>.jsonl) replaces
  # piri's encoded-cwd layout, so --project-enc is derived from the journal
  # root + audience scope. Locked journals (danso writes them exclusively) are
  # deferred to a later sweep via the normalizer's shared-lock probe.
  danso_drafted=0
  danso_opt_in="${CCC_SKILL_DANSO_DRAFTING:-}"
  if [ -z "$danso_opt_in" ] && [ -f "$STATE_DIR/skill-autosave.danso-drafting" ]; then
    danso_opt_in=1
  fi
  danso_state="${CCC_DANSO_STATE_DIR:-}"
  if [ "$danso_opt_in" != "1" ]; then
    lane_hint=""
    if [ -n "$danso_state" ]; then
      note_lane_not_enabled danso "${CCC_SKILL_DANSO_DRAFTING:-}" \
        "$danso_state/journals" "$danso_state/journals-audience" \
        "$danso_state/chatgpt-journals" "$danso_state/chatgpt-journals-audience" \
        "$danso_state/glm-journals" "$danso_state/glm-journals-audience"
    fi
    log "danso skipped reason=not-enabled$lane_hint"
  elif [ -z "$danso_state" ]; then
    log "danso skipped reason=no-state-dir"
  else
    danso_normalizer="${CCC_SKILL_DANSO_NORMALIZE_CMD:-}"
    if [ -z "$danso_normalizer" ]; then
      for _danso_norm in "$CLAUDE_DIR/hooks/piri-session-normalize.py" \
                         "$AUTOSAVE_SELF_DIR/piri-session-normalize.py" \
                         "$AUTOSAVE_SELF_DIR/../scripts/piri-session-normalize.py"; do
        [ -f "$_danso_norm" ] && { danso_normalizer="$_danso_norm"; break; }
      done
      unset _danso_norm
    fi
    if [ ! -f "$danso_normalizer" ]; then
      log "danso skipped reason=no-normalizer"
    else
      # Additional channel roots share the same draft budget and install target.
      danso_sources=("$danso_state")
      IFS=: read -r -a _danso_extra <<< "${CCC_SKILL_DANSO_ADDITIONAL_STATE_DIRS:-}"
      for _source in "${_danso_extra[@]}"; do
        case "$_source" in /*) ;; *) continue ;; esac
        [[ "$_source" != *$'\n'* ]] || continue
        _source="${_source%/}"
        _duplicate=0
        for _known in "${danso_sources[@]}"; do
          [ "${_known%/}" = "$_source" ] && _duplicate=1
        done
        [ "$_duplicate" = 1 ] || danso_sources+=("$_source")
      done
      danso_tree="$STATE_DIR/danso-normalized"
      danso_ledger="$STATE_DIR/skill-autosave.danso-seen"
      mkdir -p "$danso_tree" 2>/dev/null
      touch "$danso_ledger" 2>/dev/null
      danso_record_ledger() {
        local tmp="$danso_ledger.tmp.$$"
        { awk -F'\t' -v s="$1" '$1!=s' "$danso_ledger" 2>/dev/null;
          printf '%s\t%s\t%s\n' "$1" "$(ts)" "$2"; } > "$tmp" 2>/dev/null \
          && mv "$tmp" "$danso_ledger" 2>/dev/null
      }
      while IFS= read -r journal; do
        [ "$danso_drafted" -ge "$MAX_SESSIONS" ] && break
        total_budget_spent danso && break
        [ -f "$journal" ] || continue
        journal_state=""
        source_tag=""
        # A channel root can be nested under the primary; use the most
        # specific match so identical UUIDs retain separate ledger keys.
        for _source in "${danso_sources[@]}"; do
          case "$journal" in "${_source%/}"/*)
            if [ "${#_source}" -gt "${#journal_state}" ]; then journal_state="$_source"; fi ;;
          esac
        done
        if [ "${journal_state%/}" != "${danso_state%/}" ]; then
          source_tag="$(printf '%s' "$journal_state" | sha256sum | cut -c1-12)-"
        fi
        jid="$source_tag$(basename "$journal" .jsonl)"
        size="$(wc -c < "$journal" 2>/dev/null | tr -d '[:space:]')"
        case "$size" in ''|*[!0-9]*) size=0 ;; esac
        last_size="$(awk -F'\t' -v s="$jid" '$1==s {sz=$3} END {print sz+0}' "$danso_ledger" 2>/dev/null)"
        case "$last_size" in ''|*[!0-9]*) last_size=0 ;; esac
        if [ "$last_size" -gt 0 ] && [ $((size - last_size)) -lt "$REGROWTH_BYTES" ]; then
          continue
        fi
        rel="${journal#"${journal_state%/}"/}"
        project_enc="$(printf '%s' "$source_tag${rel%/*}" | sed -E 's|[^A-Za-z0-9._]|-|g' | cut -c1-96)"
        summary="$(python3 "$danso_normalizer" "$journal" --out-dir "$danso_tree" --lock --project-enc "$project_enc" 2>>"$LOG")" || {
          log "danso normalize failed session=$jid (non-fatal)"
          continue
        }
        locked="$(printf '%s' "$summary" | jq -r '.locked // false' 2>/dev/null)"
        if [ "$locked" = "true" ]; then
          log "danso journal locked session=$jid (deferred)"
          continue
        fi
        empty="$(printf '%s' "$summary" | jq -r '.empty // false' 2>/dev/null)"
        out_path="$(printf '%s' "$summary" | jq -r '.out_path // empty' 2>/dev/null)"
        if [ "$empty" = "true" ] || [ -z "$out_path" ] || [ ! -f "$out_path" ]; then
          danso_record_ledger "$jid" "$size"
          log "danso empty projection session=$jid"
          continue
        fi
        # Scoped branch env: provider.sh resolves the danso install target
        # (DANSO_SKILLS_DIR / CCC_DANSO_STATE_DIR contract, #1659) from
        # CCC_SKILL_PROVIDER; the shared CCC_SKILL_REVIEW_STATE_DIR keeps the
        # pending queue and the autoinstall daily-cap ledger summed across all
        # branches (codex #1353, piri #1652 precedent).
        review_rc=0
        jq -nc --arg sid "$jid" --arg tp "$out_path" \
            '{session_id:$sid, transcript_path:$tp}' 2>/dev/null \
            | env CCC_SKILL_PROVIDER=danso \
                  CLAUDE_PROJECTS_DIR="$danso_tree" \
                  CCC_SKILL_REVIEW_STATE_DIR="$STATE_DIR" \
                  CCC_SKILL_REVIEW_SKIP_RC="$REVIEW_SKIP_RC" \
                  bash "$REVIEW" manual >>"$LOG" 2>&1 || review_rc=$?
        if [ "$review_rc" = 0 ]; then
          danso_drafted=$((danso_drafted + 1))
          danso_record_ledger "$jid" "$size"
          log "danso review ok session=$jid size=$size"
        elif [ "$review_rc" = "$REVIEW_SKIP_RC" ]; then
          skipped_unreviewable=$((skipped_unreviewable + 1))
          danso_record_ledger "$jid" "$size"
          log "danso review skipped session=$jid size=$size reason=not-reviewable (no budget used)"
        else
          log "danso review failed session=$jid (non-fatal)"
        fi
      done < <(
        for _source in "${danso_sources[@]}"; do
          for _danso_root in "$_source/journals" "$_source/journals-audience" \
                              "$_source/chatgpt-journals" "$_source/chatgpt-journals-audience" \
                              "$_source/glm-journals" "$_source/glm-journals-audience"; do
            find "$_danso_root" -name '*.jsonl' -type f -mtime -"$WINDOW_DAYS" -print0 2>/dev/null
          done
        done | xargs -0 -r ls -t 2>/dev/null
      )
      log "danso sweep done drafted_sessions=$danso_drafted"
    fi
  fi

  if [ -n "$lanes_not_enabled" ]; then
    log "WARN lanes-not-enabled lanes=$lanes_not_enabled (recent sessions exist but drafting is off; lost cron baking? reinstall with the lane flags or set CCC_SKILL_<LANE>_DRAFTING=0 if deliberate, #1867)"
  fi

  # skill-review.sh stages drafts from a detached background pipeline; give it
  # a bounded window to settle so this run's notification (step 3) can already
  # count fresh drafts. A quiet pipeline (no reusable procedure found) simply
  # times out and the next scheduled run picks up whatever landed later.
  SETTLE="${CCC_SKILL_AUTOSAVE_SETTLE_SECONDS:-90}"
  case "$SETTLE" in ''|*[!0-9]*) SETTLE=90 ;; esac
  # #1652: the piri branch shares the same pending queue, so a piri-only run
  # must also settle before the notification counts fresh drafts.
  if [ $((drafted + codex_drafted + piri_drafted + danso_drafted)) -gt 0 ] && [ "$SETTLE" -gt 0 ]; then
    waited=0
    while [ "$waited" -lt "$SETTLE" ]; do
      [ "$(pending_count)" != "$before" ] && break
      sleep 5; waited=$((waited + 5))
    done
  fi
  after="$(pending_count)"
  log "sweep done drafted_sessions=$drafted codex_drafted=$codex_drafted piri_drafted=$piri_drafted danso_drafted=$danso_drafted pending_before=$before pending_after=$after skipped_unreviewable=$skipped_unreviewable total_drafted=$((drafted + codex_drafted + piri_drafted + danso_drafted)) max_sessions_per_branch=$MAX_SESSIONS total_max_sessions=$TOTAL_MAX_SESSIONS total_max_source=$TOTAL_MAX_SOURCE"
fi

# --- 2a') index rebuild (#2283) ----------------------------------------------
# pending-skills/index.jsonl was 0 bytes fleet-wide (the per-draft append had
# no `jq -n`). Rebuilding it from the queue every sweep heals every node on
# its next nightly run without a manual visit and keeps the index honest
# about approve/install/reject renames, which never touched it. Deterministic,
# no provider call, non-fatal.
if [ -f "$REVIEW" ] && [ ! -f "$STATE_DIR/skill-review.disabled" ]; then
  summary="$(CCC_SKILL_REVIEW_STATE_DIR="$STATE_DIR" bash "$REVIEW" reindex 2>>"$LOG")" \
    && log "reindex $(printf '%s' "$summary" | head -c 300)" \
    || log "reindex failed (non-fatal) $(printf '%s' "$summary" | head -c 200)"
fi

# --- 2a'') pre-screen undecided drafts (#2183; before autoinstall since #2631) -----
# The same independent reviewer the fleet-skills intake uses (rubric A-H)
# reads each undecided draft before a human does: reject+blocker is archived
# under skill-autosave-archive/prescreen-reject-<date>/ (manifest row,
# restorable), everything else stays with its verdict in prescreen.json for
# /skillsuggest. Runs the handler locally — no broker, no edge secret. A
# reviewer failure never moves a draft (fail-open toward the human gate), and
# three consecutive failures stop the run. Bounded per run; nothing installs
# here — but in auto mode the installer below only takes `approve` verdicts
# (#2631), so this stage runs first in the sweep.
if [ -f "$PRESCREEN" ] && command -v python3 >/dev/null 2>&1; then
  prescreen_args="run"
  [ "$AUTONOMY_STATE" = "dry-run" ] && prescreen_args="run --dry-run"
  # shellcheck disable=SC2086  # prescreen_args is a fixed word list built above
  summary="$(CCC_SKILL_REVIEW_STATE_DIR="$STATE_DIR" CCC_NODE="${CCC_NODE:-$(hostname -s 2>/dev/null || echo node)}" python3 "$PRESCREEN" $prescreen_args 2>>"$LOG")" \
    && log "prescreen $(printf '%s' "$summary" | head -c 600)" \
    || log "prescreen failed (non-fatal) $(printf '%s' "$summary" | head -c 300)"
else
  log "prescreen skipped reason=missing-runtime"
fi

# --- 2b) auto mode (#355): machine-gate + install passing drafts -------------
# autoinstall.sh no-ops unless mode=auto; it owns the gates, the daily cap, the
# installed-by=autosave ledger and the post-hoc Telegram notice for installs,
# blocks and (#2631) prescreen archives, so the sweep just invokes it and
# records the summary. It installs only drafts the prescreen stage above
# marked `approve`; revise/reject leave the queue into a restorable archive.
EFFECTIVE_MODE="$(resolve_mode)"
if [ "$EFFECTIVE_MODE" = "auto" ]; then
  # #2631: only auto without the prescreen reviewer gate is advised back.
  auto_prescreen_gate \
    || log "mode-advisory mode=auto source=$(mode_source) prescreen=off recommended=review (#2011) migrate='ccc-skill-autosave.sh set-mode review'"
  if [ -f "$AUTOINSTALL" ]; then
    # autoinstall.sh anchors its queue to CCC_SKILL_REVIEW_STATE_DIR, never to
    # CCC_STATE_DIR (which the bridge scopes per memory audience). Hand it the
    # sweep's resolved state dir so both layers read the same queue.
    summary="$(CCC_SKILL_REVIEW_STATE_DIR="$STATE_DIR" CCC_SKILL_AUTOSAVE_TRIGGER=sweep bash "$AUTOINSTALL" run 2>>"$LOG")" \
      && log "autoinstall $(printf '%s' "$summary" | head -c 500)" \
      || log "autoinstall failed (non-fatal)"
    counts_line="$(autoinstall_counts "$summary")"
    [ -n "$counts_line" ] && log "autoinstall-counts $counts_line"
  else
    # Fall back to the approve-mode reminder below rather than going silent.
    EFFECTIVE_MODE="approve"
    log "autoinstall skipped reason=missing path=$AUTOINSTALL"
  fi
fi

# --- 2c) curator lifecycle (#752; mark-only by default, #2011) -----------------
# Deterministic lifecycle for autosave-managed skills. ON by default since
# #2011, but only its candidate-marking stage: skills idle past the stale
# window are marked `stale` (observation list) and, after a full recheck
# window, reported as archive candidates — nothing is moved or deleted. The
# archive move stays PR-first + owner approval (#1739) unless
# CCC_SKILL_CURATOR_ARCHIVE_ENABLED=true is set explicitly (not recommended
# before #1648's fleet measurement preconditions hold).
# CCC_SKILL_CURATOR_ENABLED=false turns the curator off. The curator self-
# gates (first-run deferral, interval, min-idle) and never calls a provider.
# Under autonomy dry-run it reports only; kill already exited above.
if ! curator_enabled; then
  log "curator skipped reason=disabled"
else
  if [ ! -f "$CURATOR" ]; then
    log "curator skipped reason=missing path=$CURATOR"
  elif ! command -v python3 >/dev/null 2>&1; then
    log "curator skipped reason=no-python3"
  else
    curator_args="run --auto"
    [ "$AUTONOMY_STATE" = "dry-run" ] && curator_args="run --auto --dry-run"
    log "curator config file=$(curator_env_file_state) applied=${CURATOR_ENV_APPLIED:-none} archive=$(curator_archive_state) archive_after_days=${CCC_SKILL_CURATOR_ARCHIVE_AFTER_DAYS:-90}"
    curator_rc=0
    summary="$(python3 "$CURATOR" $curator_args 2>>"$LOG")" || curator_rc=$?
    persist_curator_summary "$summary"
    curator_line="$(curator_digest "$summary" | head -c 1000)"
    [ -n "$curator_line" ] || curator_line="(no-json-output)"
    if [ "$curator_rc" = 0 ]; then
      log "curator $curator_line"
    else
      # curator.py refuses with `{"ok": false, "code": "<reason>"}` on STDOUT
      # and exit 2 — stderr stays empty. Logging only "failed" threw that
      # reason away: on one node the curator failed every night from
      # 2026-10-12 (archive directory mode 755 -> `unsafe_state_directory`)
      # and nothing in the log said why until someone re-ran it by hand.
      log "curator failed (non-fatal) rc=$curator_rc $curator_line"
    fi
    curator_counts_line="$(curator_counts "$summary")"
    [ -n "$curator_counts_line" ] && log "curator-counts $curator_counts_line"
  fi
fi

# --- 2c2) pending-draft expiry (#2184) ---------------------------------------
# The human gate keeps every draft until someone reviews it, so the queue only
# grew (603 drafts fleet-wide on 2026-10-08, 211 past 30 days). Drafts older
# than CCC_SKILL_PENDING_EXPIRE_DAYS (default 90) are renamed into
# skill-autosave-archive/pending-90d-<date>/ with a manifest row — the same
# move the owner approved by hand on 2026-10-07 (4c). Decided, human-approved
# and incremental-proposal entries are never touched; nothing is deleted;
# `pending-restore <name>` brings a draft back. Under autonomy dry-run the
# helper only reports. Failure is non-fatal: the queue simply keeps the draft.
if [ -f "$PENDING_EXPIRE" ] && command -v python3 >/dev/null 2>&1; then
  expire_args="run"
  [ "$AUTONOMY_STATE" = "dry-run" ] && expire_args="run --dry-run"
  # shellcheck disable=SC2086  # expire_args is a fixed word list built above
  summary="$(CCC_SKILL_REVIEW_STATE_DIR="$STATE_DIR" python3 "$PENDING_EXPIRE" $expire_args 2>>"$LOG")" \
    && log "pending-expire $(printf '%s' "$summary" | head -c 500)" \
    || log "pending-expire failed (non-fatal) $(printf '%s' "$summary" | head -c 300)"
else
  log "pending-expire skipped reason=missing-runtime"
fi

# --- 2d) private skill intake (explicit opt-in) ------------------------------
# Every enabled node only stages owner-only local envelopes. A separately
# enabled central publisher may then collect local/SSH outboxes and open bounded
# draft PRs after verifying that fleet-skills is PRIVATE. Non-publisher nodes
# perform no GitHub operation. Fleet autonomy dry-run covers both boundaries.
if [ -f "$PROMOTER" ] && command -v python3 >/dev/null 2>&1; then
  promotion_args="run --lock-wait $PROMOTION_LOCK_WAIT"
  [ "$AUTONOMY_STATE" = "dry-run" ] && promotion_args="run --dry-run"
  # shellcheck disable=SC2086  # promotion_args is a fixed word list built above
  summary="$(python3 "$PROMOTER" $promotion_args 2>>"$LOG")" \
    && log "promotion-stage $(printf '%s' "$summary" | head -c 500)" \
    || log "promotion-stage failed (non-fatal) code=$(printf '%s' "$summary" | jq -r '(.code // "unknown") | if test("^[a-z0-9_]+$") then . else "unknown" end' 2>/dev/null)"
  # #2843: whole counts and code tallies, also on the failed path — a run with
  # staging errors exits 2 and the line above keeps only `.code` (absent there).
  counts_line="$(promotion_stage_counts "$summary")"
  [ -n "$counts_line" ] && log "promotion-stage-counts $counts_line"
  # #2153: the promotion-stage line above is cut at 500 chars, so a stranded
  # outbox (collector dialling the wrong account, node dropped from the collect
  # list, dead publisher) gets its own line. Values are re-validated by shape
  # before logging; anything unexpected is simply not logged.
  stale_line="$(printf '%s' "$summary" | jq -r 'select(.outbox.stale == true) | "pending=\(.outbox.pending) oldest=\(.outbox.oldest_created_at) after_hours=\(.outbox.stale_after_hours)"' 2>/dev/null)"
  case "$stale_line" in
    pending=[0-9]*" oldest="[0-9][0-9][0-9][0-9]-*Z" after_hours="[0-9]*) log "promotion-outbox-stale $stale_line" ;;
  esac
  collect_args="collect --lock-wait $PROMOTION_LOCK_WAIT"
  [ "$AUTONOMY_STATE" = "dry-run" ] && collect_args="collect --dry-run"
  # #1766: only `collect` dispatches the A2A intake review round, and that needs
  # A2A_EDGE_SECRET. The dedicated intake cron sources the publisher edge env
  # first; this sweep did not, so the promoter's dispatch silently returned
  # dispatch_secret_missing — the intake PR opened and then sat on a2a/receipts
  # FAILURE forever. Load the env for the collect child only (staging never
  # dispatches). Absent file stays non-fatal: an ordinary node has none and
  # reports publisher_enabled=false anyway.
  if [ -f "$EDGE_ENV" ]; then edge_state=loaded; else edge_state=absent; fi
  # #2239: one presence line for the publisher config file (path and state,
  # never a value). `unsafe` means it exists but was not sourced.
  case "$(promotion_env_file_state)" in
    present) log "promotion-env file=$PROMOTION_ENV present=yes sourced=yes" ;;
    unsafe) log "promotion-env file=$PROMOTION_ENV present=yes sourced=no reason=not-owner-only" ;;
    *) log "promotion-env file=$PROMOTION_ENV present=no" ;;
  esac
  # The cron log keeps a truncated digest; the full collect result goes to
  # skill-promotion/last-collect.json (0600) so dispatch skip codes are
  # readable after the fact — the 500-byte cut hid `dispatch_broker_unreachable`
  # for three days (2026-10-05~07) while nine intake PRs waited unreviewed.
  # #2203: the failure branch persists the summary too and logs a shape-checked
  # code/errors digest instead of a bare "failed" line.
  # shellcheck disable=SC2086  # collect_args is a fixed word list built above
  if summary="$(collect_with_edge_env $collect_args)"; then
    persist_collect_summary "$summary"
    log "promotion-collect edge-env=$edge_state $(printf '%s' "$summary" | head -c 1500)"
  else
    persist_collect_summary "$summary"
    log "promotion-collect failed (non-fatal) edge-env=$edge_state$(collect_failure_digest "$summary")"
  fi
  blocked_line="$(collect_blocked_digest "$summary")"
  if [ -n "$blocked_line" ]; then log "promotion-collect-blocked $blocked_line"; fi
else
  log "promotion skipped reason=missing-runtime"
fi

# --- 3) owner-only Telegram notification via the bridge spool ----------------
# Same token-isolation contract as notify.sh: this script never touches the bot
# token; it writes a short summary file that the bridge PushNotifier (opt-in,
# CCC_PUSH_ENABLED) delivers to the owner chat. In auto mode this approval
# reminder is replaced by autoinstall's own post-hoc install/block notice.
pending="$(pending_count)"
last_notified="$(cat "$NOTIFIED" 2>/dev/null || printf 0)"
case "$last_notified" in ''|*[!0-9]*) last_notified=0 ;; esac
if [ "$EFFECTIVE_MODE" = "approve" ] && [ "$NOTIFY" = "1" ] && [ "$pending" -gt 0 ] && [ "$pending" != "$last_notified" ]; then
  if mkdir -p "$SPOOL" 2>/dev/null; then
    node="${CCC_NODE:-$(hostname -s 2>/dev/null || echo node)}"
    text="스킬 초안 ${pending}건 승인 대기 중 — '/skillsuggest'로 검토/승인하세요."
    now="$(ts)"
    fname="$SPOOL/$(printf '%s' "$now" | tr ':' '-')-SkillAutosave-$$.json"
    if jq -nc --arg ts "$now" --arg node "$node" --arg text "$text" --arg n "$pending" \
        '{ts:$ts, event:"SkillAutosave", node:$node, text:$text,
          dedup:("SkillAutosave:"+$n)}' > "$fname" 2>/dev/null; then
      printf '%s\n' "$pending" > "$NOTIFIED" 2>/dev/null
      log "notify queued pending=$pending spool=$fname"
    else
      rm -f "$fname" 2>/dev/null
      log "notify failed (non-fatal)"
    fi
  fi
fi

exit 0
