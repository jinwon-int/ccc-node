- **Self-update preflight catches a web MCP mode without its key (#3015).**
  `bridge/runtime_config_check.py` now applies the same curated web MCP rule
  the bridge enforces at startup: `CCC_BRIDGE_WEB_MCP_MODE` must be a known
  mode, an enabled mode needs `CCC_BRIDGE_FIRECRAWL_API_KEY`, and
  `searxng-firecrawl` needs an HTTPS `CCC_BRIDGE_SEARXNG_URL`. The rule is
  single-sourced (`validate_web_mcp_invariant`) and `utils/config.py` calls it.
  The self-update bridge preflight now also runs on nodes whose allowlist has
  only `ccc-hande-bridge` or `ccc-matrix-bridge`; before, it ran only when
  `ccc-telegram-bridge` was listed, so hande-only nodes had skipped it since
  the Telegram retirement. A failing check stops before any restart, so a bad
  `.env` edit no longer turns the next scheduled update into a bridge crash
  loop (2026-12-10 incident: three bridges down for 1 h 43 min).
