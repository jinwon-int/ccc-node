# Skill lookup — JSON CLI and `family-skills` MCP (#1678)

One deterministic, fail-closed implementation serves skill search and read to
every consumer: the JSON CLI, the `family-skills` stdio MCP server, and the
CCC Claude bridge injection. Wiki access reuses the existing `family-wiki`
server (`wiki-agent mcp-serve`) and is never reimplemented here.

## Components

| Path | Role |
|---|---|
| `bridge/core/skill_lookup.py` | Common search/read logic. stdlib-only; runs under any python3, inside or outside the bridge venv. |
| `bridge/core/family_skills_server.py` | `family-skills` stdio MCP server (JSON-RPC 2.0, newline-delimited). stdlib-only. |
| `bridge/core/family_mcp.py` | Bridge-side explicit injection for owner profiles; merges with the curated web MCP without overwriting it. |
| `scripts/ccc-skill-lookup.py` | JSON CLI. `stdout` carries results only; diagnostics go to `stderr`. |
| `claude/mcp-setup.sh` | Idempotent user-scope registration of `family-skills` and `family-wiki` for Claude CLI; `--family-only` registers just the in-repo `family-skills`/`family-ops` servers. |
| `setup.sh` | Runs `claude/mcp-setup.sh --family-only` from the self-update managed checkout, so installs and self-updates register `family-skills` automatically (#2011 D), then `--web-launch-only` to refresh the launch of already-registered web MCP servers (#2315). |

## Sources, ids, and revisions

Approved roots only; no other OS user's home is scanned:

- **repo** — `skills/registry.json` (CI-enforced truth), sources under
  `skills/`, `codex/skills/`, `piri/skills/`. The registry is a derived view,
  so every read re-validates the actual files. The same skill *name* may exist
  under two sources, so repo ids carry the source path:
  `repo:skills/gh-pr-flow`, `repo:codex/skills/gh-pr-flow`.
- **installed** — `~/.claude/skills`, `${CODEX_HOME:-~/.codex}/skills`,
  `~/.piri/agent/skills`. Ids are `<runtime>:<name>` (e.g. `claude:gh-pr-flow`).

Search results advertise a `revision`: the registry tree hash (recomputed from
the worktree with the registry's own git-first enumeration) for repo entries,
the SKILL.md sha256 for installed entries. `skill_read` re-verifies path
containment, symlinks, ownership, permission bits, size (≤128 KiB), UTF-8 and
frontmatter/name agreement, and returns `stale_revision` instead of silently
serving content that no longer matches the advertised revision.

Search order is deterministic: repo sources (sorted) first, then installed
runtimes in `claude`, `codex`, `piri` order. Deprecated/non-active entries are
excluded from search but remain readable by exact id. Match is all-tokens,
case-insensitive, against name + description.

## Tool / CLI contract

| Interface | Input | Result |
|---|---|---|
| `skill_search` | `query` (1..256 chars, required), `runtime` (optional: `repo|claude|codex|piri`), `limit` (optional, 1..50, default 10) | `results[]` of `skill_id`, `name`, `description`, `runtime`, `audience`, `source`, `active`, `revision`; plus `truncated` |
| `skill_read` | `skill_id` (required), `revision` (optional expected 64-hex) | `skill_id`, `name`, `runtime`, `source`, `revision`, `description`, `bytes`, `body` |
| JSON CLI | same inputs (`search --query … [--runtime …] [--limit …]`, `read --id … [--revision …]`) | JSON on stdout; structured `{"error": {code, message, …}}` with exit 1 on failure |

Structured error codes: `policy_denied`, `invalid_query`, `invalid_skill_id`,
`invalid_revision`, `not_found`, `stale_revision`, `unsafe_skill`,
`invalid_content`, `registry_invalid`, `unknown_tool`.

CLI examples:

```bash
python3 scripts/ccc-skill-lookup.py search --query "pr flow" --limit 3
python3 scripts/ccc-skill-lookup.py read --id repo:skills/gh-pr-flow
```

MCP server (registration happens in `claude/mcp-setup.sh`):

```bash
claude mcp add family-skills -s user -- python3 /opt/ccc-node/bridge/core/family_skills_server.py
claude mcp add family-wiki   -s user -- wiki-agent mcp-serve
```

Automatic registration (#2011 D). Until #2011 only the optional manual
`claude/mcp-setup.sh` registered the server, so a node that never re-ran it
after #1695 (seen 2026-09-27) had no `mcp__family-skills__*` tools. `setup.sh`
now calls `claude/mcp-setup.sh --family-only` on every run, which registers only
the local, stdlib-only, secret-free `family-skills` and `family-ops` servers
(absolute `python3` + this checkout's server path):

- only when setup runs from the **self-update managed checkout** (normal
  checkout, not a linked worktree or secondary clone) — a dev worktree must not
  repoint the user-scope server at unreviewed code (#842);
- only when the `claude` CLI is on `PATH`; `--dry-run` only announces it;
- an identical existing registration (same command/args, no env) is left
  untouched, so `~/.claude.json` is not rewritten on every update; a stale path
  (e.g. an old checkout) is removed and re-added;
- failure is a warning, never a failed install; `CCC_SETUP_FAMILY_MCP=0`
  opts a node out.

`family-wiki` (external `wiki-agent`) and the networked/keyed `searxng`,
`context7` and `firecrawl` servers stay manual via `./claude/mcp-setup.sh`.
To add only the missing web servers (searxng, context7, firecrawl) without
re-registering anything else, run `./claude/mcp-setup.sh --web-only` (#3015);
it discards the `claude mcp add` output so the Firecrawl key is not printed.

Web MCP launch refresh (#2315). Registering the web servers stays an operator
choice, but once registered their launch must follow `mcp-setup.sh`: #2300
moved them from `npx -y <pkg>` to the global install's `node <cli>`, and a
node that registered them earlier kept a resident `npm exec` wrapper per
server per session until someone re-ran the script. After the family step,
`setup.sh` therefore runs `claude/mcp-setup.sh --web-launch-only`:

- it only looks at `searxng`, `context7` and `firecrawl` entries **already**
  in the user-scope config; an unregistered server is never added;
- an entry is re-registered as `node <cli>` only when its launch is a form the
  script produced (`npx -y <pkg>`, the package bin, or `node` with an older
  cli path) and differs from the current global install; an identical entry is
  left untouched (no `~/.claude.json` rewrite) and any other launch (other
  command, extra args, non-stdio, extra fields) is treated as custom and kept;
- the entry's `env` (SearXNG URL, Firecrawl key) is passed back unchanged, and
  the key is never printed: `~/.hermes/.env` is not read and the `claude`
  CLI's own output is discarded. If the re-add fails, the previous launch is
  restored;
- nothing is installed: a server whose package has no global install
  (`npm root -g`) is skipped with a log line, so such a node stays on `npx -y`
  until `npm install -g <pkg>` is run there;
- no `claude mcp list` health check; same managed-checkout and `claude` CLI
  guards as the family step; `--dry-run` only announces it; failure is a
  warning, never a failed install; `CCC_SETUP_WEB_MCP_LAUNCH=0` opts a node
  out.

Codex counterpart (#2543): right after that step `setup.sh` runs
`codex/mcp-launch-refresh.py` against `$CODEX_HOME/config.toml` (skipped when
the file is absent). It rewrites only `[mcp_servers.searxng|firecrawl|context7]`
tables that are exactly `command = "npx"` + `args = ["-y", "<pkg>[@ver]"]` to
`command = "node"` + `args = ["<cli>"]`, and only when the runtime user's
global install exists (`bin` from the package's `package.json`, as
`global_cli()`; `npm root -g` resolved for the config owner's HOME, then
`~/.local/lib/node_modules`; `--npm-root` overrides). Just those two lines
change; the result is re-parsed with `tomllib` and must equal the original
document apart from them before and after the write (otherwise rollback), a
backup goes to `~/.claude/state/backups/codex-config.toml.before-mcp-pin-<date>`,
and config/env values are never printed. Custom launches, other servers and
`env` tables are untouched and nothing is added or installed; `--dry-run`
names the servers that would change. Same opt-out, managed-checkout guard and
non-fatal handling as the Claude step.

Codex, Piri and Danso registration remains out of scope (see below). A running
Claude session sees a new user-scope server only after it restarts; the
bridge's owner-profile injection is unchanged.

Protocol flow: `initialize` (echoes a supported protocol version) →
`tools/list` → `tools/call`. Results are returned as a single JSON text
content block; domain failures are `isError: true` tool results, not
transport errors. Frames over 1 MB and undecodable lines are answered with
JSON-RPC protocol errors. Diagnostics on stderr contain tool names, ids and
counts only — never queries, arguments, or skill bodies.

## Access policy

Decided from the process environment of the server/CLI (never from tool
arguments, so a caller cannot self-declare an audience), re-checked at every
`tools/call`:

| Context | family-skills | family-wiki (bridge injection + mcp-setup) |
|---|---|---|
| owner (`fleet` profile, no audience or `private`) | allowed | allowed when `wiki_memory_enabled` and `wiki-agent` installed |
| `CCC_MEMORY_AUDIENCE=shared` | denied | not injected |
| `CCC_NODE_ISOLATION_PROFILE=external` | denied | not injected |

Because the server re-checks the same environment at call time, a user-scope
registration or a direct stdio connection cannot bypass the node's isolation
profile. The bridge injects the servers only for owner-operator profiles with
`setting_sources=[]` (unrestricted or audience-scoped-private); plain owner
sessions keep the host settings chain and see the user-scope registration
natively. Shared-audience and non-owner profiles get neither server.

Tool permissions `mcp__family-skills__*` and `mcp__family-wiki__*` are
pre-allowed in `claude/settings.base.json`.

## Danso (and other bash-capable runtimes)

Danso consumes the JSON CLI through its permitted bash tool:

```bash
python3 "${CCC_NODE_ROOT:-/opt/ccc-node}/scripts/ccc-skill-lookup.py" \
  search --query "incident" --limit 5
```

This is a CLI integration only. Danso has no MCP client support today; do not
represent native MCP connectivity for Danso (or Codex/Piri) as done — those
are separate, later work items.

## Uninstall / teardown

```bash
claude mcp remove family-skills -s user
claude mcp remove family-wiki -s user
```

The servers are plain repo files; deleting the checkout removes them. On
failure the CLI/MCP return structured errors and exit — no partial results,
no silent truncation (an over-limit file is an error, not a truncated body).

## Scope notes

- First implementation covers skill search/read + wiki reuse + Claude CLI and
  CCC Claude bridge consumption. Node status, task recovery, PR readiness,
  deployment diff and incident search are follow-up roadmap items tracked in
  separate issues.
- Wiki tools come verbatim from `wiki-agent mcp-serve` (read-only `wiki_find`,
  `wiki_load`, `wiki_prefetch`); no wiki logic lives in this repo.
- Skill bodies are reference documentation. Nothing here executes skills or
  grants approvals, merges, restarts, or credential access.
