- **Self-update docs describe both bridge preflights as merged (#3015).**
  `docs/self-update.md` said the first check reads timeout settings only and
  runs when `ccc-telegram-bridge` is allowlisted; since #3110 it also holds the
  web-MCP pairing rule and runs for hande and Matrix frontends. Comments in
  `ccc-self-update.sh`, its test and `settings_load_check.py` say the same.
  No behaviour change.
