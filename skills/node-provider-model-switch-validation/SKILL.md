---
name: node-provider-model-switch-validation
description: Use when about to switch an existing node's provider or model, especially when shared quotas, credential propagation or monitoring mappings are involved. Checks prerequisites, identifies blockers, and maps shared-resource impacts ahead of operator approval.
status: active
license: MIT
---

## When to Use

- Switching an existing ccc-node's provider or model (e.g., `piri` + `zai/glm-5.2` → `piri` + `kimi-coding/k3`)
- Shared resource constraints (subscription limits, API quotas) span multiple nodes
- Credential propagation or infrastructure changes are needed
- Monitoring/metrics pipelines may hardcode old provider→node mappings

## Procedure

1. **Confirm current state** — Query the target node's active provider/model via ccc-node health, launcher config, or systemd service env
2. **Identify reference node(s)** — Find one or more nodes in the fleet already running the target provider/model combination
3. **Snapshot reference configuration** — Retrieve auth structure, launcher options, and env settings from reference node **without exposing secret values**
   - Check credential file locations, permissions (e.g., 0600), and structure (keys/accounts present)
   - Note launcher invocation and provider version
   - Use `ls -la`, `sha256sum`, length checks — never output secrets
4. **Validate prerequisites**
   - Credential availability: Does target node have auth file/key for target provider?
   - Infrastructure compatibility: Provider binary/version match across reference and target
   - **Switching to Claude** (from Codex, Piri or Danso, rollback included): check that the
     web tools carry over. Each runtime has its own web config. Codex reads
     `~/.codex/config.toml` `mcp_servers.*`, and Claude never reads it. Claude sessions get
     web MCP servers only from (A) user-scope registration (`claude mcp list`, added by the
     manual `claude/mcp-setup.sh`) or (B) the bridge's curated web mode
     (`CCC_BRIDGE_WEB_MCP_MODE` in the bridge's project `.telegram_bot/.env`). Mode (B)
     covers bridge sessions only and has no Context7. Record (A), (B) and the doctor
     `claude web MCP` row (ccc-node#3015) before the switch. Report only key names and the
     mode, never values.
5. **Identify blockers**
   - Missing credentials (return early; credential provisioning required)
   - Subscription/quota conflicts (multiple nodes under single API key plan)
   - Service restart safety (e.g., bridge restart drops active sessions)
   - Claude-side web tools missing: if the doctor `claude web MCP` row is `경고`, put the fix
     into the plan the operator approves. Do not leave it for later: `web-reader` stops
     without tools, and nothing else reports it. The fix is (A) register only the missing
     web servers at user scope, discarding `claude mcp add` output because it can echo the
     key, or (B) set the bridge mode, which takes effect at the restart the switch already
     needs.
6. **Map shared-resource impacts**
   - List all nodes using the same API key/subscription
   - Check if monitoring/metrics/fleet-rollup dashboards hardcode old `provider→node` mappings
   - Flag any maintenance PRs or automation config requiring post-switch updates (e.g., Wiki usage aggregation)
7. **Present decision tree** — Numbered approval options with cost/risk (e.g., share existing key vs. new key allocation)
8. **Document rollback** — Confirm revert is lightweight (restore `.conf` + systemctl restart)

## Safety

- Never expose credential values, API keys, or token strings — use fingerprints (length, hash prefix), file presence, and permissions only
- Verify reference node is canonical (check Wiki/runbooks before copying config)
- Confirm subscription headroom before adding nodes to shared credentials
- Identify downstream automation hard-coding old provider/model before switch

## Verification

- After switch: Confirm provider/model loaded via `ccc-node health` or `systemctl status <bridge>`
- Run small test invocation to verify provider auth succeeds
- Verify monitoring/metrics dashboards route data correctly
- After a switch to Claude: the doctor `claude web MCP` row is `정상` (user-scope
  registration applies to new sessions only)
- If rollback needed: restore prior config + systemctl restart
