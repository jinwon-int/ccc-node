#!/usr/bin/env bash
# Shared nunchi feed helpers (#1698) — sourced, never executed.
#
# Every feed lane writes the same ccc.nunchi.ingest.v1 liveness tick, and every
# lane can be installed on a node whose runtime provider has since moved on.
# That drift used to be invisible: the wrong lane still ran, still exited 0 and
# still wrote a fresh tick, so ccc-doctor saw a healthy lane while the fact DB
# had been frozen for weeks (gongmyoung 6 days, soonwook 43 days). The tick now
# carries the runtime provider and an explicit mismatch flag.

# Provider the running bridge was started with, or '' when that is not known.
#
# Only a bridge of this account counts (same HOME), and when the caller knows
# its data dir (BOT_DATA_DIR) only the bridge that owns it. Two matching bridges
# that disagree give no answer. Read-only: four named variables are compared,
# nothing else of the process environment is kept or printed. Test seam:
# CCC_NUNCHI_PROC_ROOT replaces /proc.
nunchi_bridge_process_provider() {
  local proc="${CCC_NUNCHI_PROC_ROOT:-/proc}" cmdline environ item prev python bridge
  local home data root provider found=''
  while IFS= read -r cmdline; do
    environ="${cmdline%/cmdline}/environ"
    [ -r "$cmdline" ] && [ -r "$environ" ] || continue
    # `<…python…> -m telegram_bot` as argv tokens, as bridge_account.py matches
    # it: a shell whose command string only mentions the module is no bridge.
    prev=''; python=0; bridge=0
    while IFS= read -r -d '' item; do
      if [ "$prev" = -m ] && [ "$item" = telegram_bot ] && [ "$python" = 1 ]; then bridge=1; break; fi
      case "${item##*/}" in *python*) python=1 ;; esac
      prev="$item"
    done 2>/dev/null < "$cmdline"
    [ "$bridge" = 1 ] || continue
    home=''; data=''; root=''; provider=''
    while IFS= read -r -d '' item; do
      case "$item" in
        HOME=*) home="${item#*=}" ;;
        BOT_DATA_DIR=*) data="${item#*=}" ;;
        PROJECT_ROOT=*) root="${item#*=}" ;;
        CCC_AGENT_PROVIDER=*) provider="${item#*=}" ;;
      esac
    done 2>/dev/null < "$environ"
    [ -n "$provider" ] && [ "$home" = "${HOME:-}" ] || continue
    if [ -n "${BOT_DATA_DIR:-}" ]; then
      data="${data:-${root:-$home}/.telegram_bot}"
      [ "${data%/}" = "${BOT_DATA_DIR%/}" ] || continue
    fi
    if [ -n "$found" ] && [ "$found" != "$provider" ]; then return 0; fi
    found="$provider"
  done < <(grep -lsa telegram_bot "$proc"/[0-9]*/cmdline 2>/dev/null)
  printf '%s' "$found"
}

# Resolve the node's runtime agent provider, or '' when it cannot be determined.
#
# Process env first (an operator or test can state it outright), then the
# running bridge process, then the bridge's private .env. The process comes
# before the file because the file can be a leftover: a bridge that moved to
# another data dir keeps running on its service environment while the old
# ~/.telegram_bot/.env still names the previous provider, and cron, which has
# no bridge environment, reported a drift that was not there (#3288). An
# explicit CCC_BRIDGE_ENV_FILE is the operator's choice and skips the process
# lookup. The value is
# deliberately NOT pinned into the cron line at install time: a frozen copy
# would agree with the lane forever and could never report the drift this
# function exists to detect.
# shellcheck disable=SC2120 # Optional fallback is used by external diagnostic callers.
nunchi_runtime_provider() {
  local value="${CCC_AGENT_PROVIDER:-}" env_file beside='' candidate
  if [ -z "$value" ] && [ -z "${CCC_BRIDGE_ENV_FILE:-}" ]; then
    value="$(nunchi_bridge_process_provider)"
  fi
  if [ -z "$value" ]; then
    env_file="${CCC_BRIDGE_ENV_FILE:-${BOT_DATA_DIR:-${PROJECT_ROOT:-$HOME}/.telegram_bot}/.env}"
    # A scoped install knows the bridge's data dir: its audience root sits in it
    # by default, next to the journal the danso feed already finds that way.
    if [ -z "${CCC_BRIDGE_ENV_FILE:-}${BOT_DATA_DIR:-}" ] \
      && [ "${CCC_NUNCHI_AUDIENCE_SCOPED:-0}" = 1 ] && [ -n "${CCC_NUNCHI_AUDIENCE_ROOT:-}" ]; then
      beside="$(dirname -- "$CCC_NUNCHI_AUDIENCE_ROOT")/.env"
    fi
    # Diagnostics may supply the known checkout bridge/.env as a fallback.
    for candidate in "$beside" "$env_file" "${1:-}"; do
      [ -z "$value" ] || break
      [ -n "$candidate" ] || continue
      if [ -f "$candidate" ] && [ ! -L "$candidate" ]; then
      # Last assignment wins, mirroring dotenv. Quotes and inline comments are
      # stripped; the file is never sourced, so no credential is expanded.
      value="$(sed -En 's/^[[:space:]]*(export[[:space:]]+)?CCC_AGENT_PROVIDER[[:space:]]*=[[:space:]]*//p' \
        "$candidate" 2>/dev/null | tail -1 | sed -e 's/[[:space:]]*#.*$//' \
        -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/" | tr -d '[:space:]')"
      fi
    done
  fi
  printf '%s' "$(printf '%s' "$value" | tr '[:upper:]' '[:lower:]')"
}

# nunchi_write_status <status-file> <feed> <sources> <ingested> <retired> <deferred> [extra-json]
#
# Atomic (tmp + rename) so a reader never sees a half-written tick, matching the
# behaviour every lane already had. extra-json is a caller-supplied fragment of
# already-formed "key":value pairs appended verbatim, e.g. '"skipped":"..."'.
nunchi_write_status() {
  local status="$1" feed="$2" sources="$3" ingested="$4" retired="$5" deferred="$6"
  local extra="${7:-}" provider mismatch='' tmp
  provider="$(nunchi_runtime_provider)"
  # Report drift only when the runtime provider is actually known. An unknown
  # provider is not evidence of agreement, so it stays absent from the tick
  # rather than being reported as a match.
  if [ -n "$provider" ]; then
    extra="${extra:+$extra,}\"feed_provider\":\"$provider\""
    if [ "$provider" != "$feed" ]; then
      mismatch=",\"feed_provider_mismatch\":true"
      # Not "$feed-feed:" — the claude lane's script is ingest-cron.sh, so that
      # would name a file that does not exist.
      echo "nunchi $feed lane: provider drift — the installed feed is '$feed' but the runtime provider is '$provider'; this lane is ingesting from a source that no longer fills. Re-run scripts/install-nunchi.sh --apply" >&2
    fi
  fi
  tmp="$status.$$"
  if printf '{"schema":"ccc.nunchi.ingest.v1","finished_at":%d,"sources":%d,"ingested":%d,"retired":%d,"deferred":%d,"feed":"%s"%s%s}\n' \
      "$(date -u +%s)" "${sources:-0}" "${ingested:-0}" "${retired:-0}" "${deferred:-0}" \
      "$feed" "${extra:+,$extra}" "$mismatch" > "$tmp" 2>/dev/null; then
    mv -f "$tmp" "$status" 2>/dev/null || rm -f "$tmp"
  else
    rm -f "$tmp" 2>/dev/null
  fi
}
