---
name: mcp-add
description: Use when adding web search, fetch/scrape, docs, or other MCP tool servers to this node. Registers at user scope (node-global), reading any API key from the node's resolved env file so the secret never appears in a command, transcript, or commit. Idempotent; pre-allows tools in settings.local.json.
---

# mcp-add — register an MCP tool server (secret-safe)

Adds an MCP server so its tools (`mcp__<name>__*`) are available every session. Keys live node-local in the node's env file (`~/.hermes/.env` on most nodes, `/opt/ccc-node/bridge/.env` on others — resolve it, don't assume) and `~/.claude.json` (perm 600); never hardcode a key in a command or commit.

## Procedure

1. **Identify** the package (npm: `npx -y <pkg>`) and any required env. Non-secret config (e.g. a shared URL) can be inline; secrets come from the node's env file (resolved in step 2).

2. **Register at user scope.** For a keyless server:
   ```bash
   claude mcp add <name> -s user -- npx -y <pkg>
   ```
   For a server needing a key — resolve the env file first, then read the key
   into a shell var so it is never printed:
   ```bash
   # The secret store is node-dependent: a 2026-08-28 fleet check found
   # ~/.hermes/.env on 8 of 11 nodes and /opt/ccc-node/bridge/.env on the rest.
   # Resolve it instead of assuming, and fail loudly rather than silently
   # registering an empty key.
   for f in "$HOME/.hermes/.env" /opt/ccc-node/bridge/.env; do
     [ -f "$f" ] && ENVF="$f" && break
   done
   [ -n "${ENVF:-}" ] || { echo "no env file found on this node" >&2; return 1; }

   KEY=$(grep -E '^<ENV_NAME>=' "$ENVF" | head -1 | cut -d= -f2- | tr -d '"'\'' ')
   [ -n "$KEY" ] || { echo "<ENV_NAME> not set in $ENVF" >&2; return 1; }
   claude mcp add <name> -s user -e <ENV_NAME>="$KEY" -- npx -y <pkg>
   unset KEY
   ```

3. **Pre-allow the tool** so it never prompts — add `mcp__<name>__*` to `permissions.allow` in `~/.claude/settings.local.json` (Read then Edit; keep existing entries).

   - **Not `~/.claude/settings.json`.** When an update applies, `setup.sh` renders
     that file's `permissions` from the repository, and a line added by hand is
     gone without a warning. Two `deny` lines were lost this way about three hours
     after they were added, and nobody noticed for a day and a half (#3131).
     `setup.sh` never rewrites an existing `settings.local.json`.
   - A `permissions.deny` line the owner asked for on this node (for example, a
     server's write tool) goes in the same file, as `mcp__<name>__<tool>`. The
     repository ships no deny rules.
   - Claude Code reads this file only in a session that starts in the home folder
     itself, as chat-room sessions do. A session started anywhere else, even in a
     folder below home, does not get these lines. A server that every node uses
     belongs in `claude/settings.base.json`, through a PR.

4. **Protect the secret store**
   ```bash
   chmod 600 $HOME/.claude.json
   ```

5. **Verify**
   ```bash
   claude mcp list      # expect: <name> ... ✔ Connected
   jq .permissions "$HOME/.claude/settings.local.json"   # expect: the lines from step 3
   ```
   New MCP tools become available as `Agent`/tool calls **from the next session** (a server added mid-session shows Connected in health but its tools load next session).

   A denied tool is absent from the tool list of a session started in the home folder. If it is still listed there, the line is missing or in the wrong file.

## Standard Seoyoon set
The canonical node set (searxng / firecrawl / context7) is registered idempotently by
`/opt/ccc-node/claude/mcp-setup.sh` — prefer running that for the standard tools; use this
skill for one-off or new servers.

## Safety
- Never echo or commit a key value; read it from the node's resolved env file at use time.
- For templates/repos, reference the env name only (placeholder), never the value.
