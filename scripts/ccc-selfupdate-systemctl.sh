#!/bin/sh
# ccc-selfupdate-systemctl — the `systemctl` that scripts/ccc-self-update.sh calls
# (CCC_SELF_UPDATE_SYSTEMCTL) on a node whose harness account has no direct
# systemctl sudo (the B2 shape of #2892, #3070 scope 2 / P3).
#
# self-update calls "$SYSTEMCTL" as one executable, so a multi-word value such as
# "sudo systemctl" cannot be used; this wrapper is that single executable.
#
#   --user …                       -> systemctl --user … (no privilege; fills
#                                     XDG_RUNTIME_DIR, which cron does not set)
#   show|is-active|is-failed|
#   is-enabled|status|cat|
#   list-units|list-timers …       -> systemctl … (read-only, no privilege)
#   restart|start|stop <one unit>  -> sudo -n ccc-service-control <verb> <unit>
#   anything else                  -> refused (exit 2) with a message naming the
#                                     owner approval window, never `sudo systemctl`
#
# The wrapper grants nothing by itself: it runs as the calling (harness) account,
# and the only privileged path is the root-owned ccc-service-control, which
# rechecks its own allowlist per unit and verb (docs/service-control.md).
# Environment overrides exist for tests; they cannot widen what sudoers allows.
#
# Install (operator, approval window): copy to /usr/local/sbin/ccc-selfupdate-systemctl,
# root:root 0755, and point CCC_SELF_UPDATE_SYSTEMCTL at it in the self-update job.
set -u

me=ccc-selfupdate-systemctl
SYSTEMCTL_BIN="${CCC_SELFUPDATE_SYSTEMCTL_BIN:-/usr/bin/systemctl}"
SUDO_BIN="${CCC_SELFUPDATE_SUDO_BIN:-sudo}"
SERVICE_CONTROL="${CCC_SELFUPDATE_SERVICE_CONTROL:-/usr/local/libexec/ccc-service-control}"

refuse() {
  printf '%s: %s\n' "$me" "$1" >&2
  exit 2
}

if [ "$#" -eq 0 ]; then
  refuse "no arguments"
fi

if [ "$1" = "--user" ]; then
  XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
  export XDG_RUNTIME_DIR
  exec "$SYSTEMCTL_BIN" "$@"
fi

verb="$1"
case "$verb" in
  show|is-active|is-failed|is-enabled|status|cat|list-units|list-timers)
    exec "$SYSTEMCTL_BIN" "$@"
    ;;
  restart|start|stop)
    [ "$#" -eq 2 ] || refuse "$verb takes exactly one unit (got $(($# - 1)))"
    unit="$2"
    case "$unit" in
      ''|-*) refuse "refusing unit '$unit'" ;;
    esac
    if printf '%s' "$unit" | grep -Eqv '^[A-Za-z0-9@._:-]+$'; then
      refuse "refusing unit '$unit' (allowed characters: A-Z a-z 0-9 @ . _ : -)"
    fi
    case "$unit" in
      *.*) ;;
      *) unit="$unit.service" ;;
    esac
    case "$unit" in
      *.service) ;;
      *) refuse "only .service units go through ccc-service-control (got '$unit')" ;;
    esac
    exec "$SUDO_BIN" -n "$SERVICE_CONTROL" "$verb" "$unit"
    ;;
  *)
    refuse "'$verb' is not allowed for system units: use ccc-service-control (restart/start/stop/status) or an owner approval window (#3070)"
    ;;
esac
