- **Self-update no longer restarts a bridge into settings it will reject
  (#3015).** Before restarting, the updater runs the bridge's own settings
  load for every allowlisted `ccc-*-bridge` unit, with that unit's systemd
  environment, and rolls back when the settings are rejected. The earlier
  preflight read two timeout settings only, so a `.env` line the bridge's
  validators refuse passed it and crash-looped three frontends for 1 h 43 min
  on 2026-12-10. A unit that cannot be inspected, a missing bridge venv or a
  fault in the check does not block the update. The owner notice names the
  unit and the settings involved (names only).
  `CCC_SELF_UPDATE_BRIDGE_SETTINGS_CHECK=0` turns it off.
