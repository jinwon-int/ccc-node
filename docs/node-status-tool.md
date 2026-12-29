# Node status tool — JSON CLI and `family-ops` MCP (#1694)

One aggregated, read-only call replaces several shell probes: serving
checkout state, bridge service/transport health, and scheduler/task
occupancy. Built on the same structure as the skill lookup (#1678): a
stdlib-only common module, a JSON CLI, and an MCP tool sharing one stdio
implementation. This is the first tool from the #1694 roadmap; each further
tool lands separately.

## Components

| Path | Role |
|---|---|
| `bridge/core/node_status.py` | Common collectors + ssh aggregation. stdlib-only. |
| `bridge/core/bridge_account.py` | Bridge account resolver (user · HOME of the bridge process, #3219). stdlib-only; also behind `scripts/ccc-bridge-account.sh`. |
| `bridge/core/family_ops_server.py` | `family-ops` stdio MCP server (`node_status`). |
| `bridge/core/mcp_stdio.py` | Shared MCP stdio framing/protocol (also used by `family-skills`). |
| `scripts/ccc-node-status.py` | JSON CLI; `stdout` results only, `stderr` diagnostics. |

## What one call returns

```json
{
  "observed_at": "2026-09-12T00:00:00Z",
  "node": "<hostname>",
  "repo_root": "/opt/ccc-node",
  "status": "ok",
  "sections": {
    "source":         {"head": "...", "branch": "main", "dirty": 0, "status": "ok", "latency_ms": 12},
    "bridge_process": {"running": true, "pid": 123, "user": "root", "uid": 0, "home": "/root",
                       "home_source": "process", "status": "ok"},
    "service":        {"path": "/root", "bot_status": "available", "service": "available", "telegram": "healthy",
                       "piri": "healthy", "turn_occupancy": "...", "healthy": true, "status": "ok"},
    "scheduler":      {"summary": {"total": 2, "due": 1}, "at": "...", "status": "ok"},
    "model":          {"status": "unknown", "reason": "no structured source"}
  }
}
```

Sources (all read-only, reused — nothing new is probed):

- `scripts/ccc-bridge-locate.sh --json` → serving checkout head/branch/dirty,
  bridge process/pid,
- `bridge/start.sh --path <project> --status` → service, transport
  (Telegram), provider-adjacent health (Piri), turn occupancy (parsed
  text; never request/message bodies),
- `scripts/agent-cron.sh status --json` → task occupancy summary.

### Whose HOME (#3219)

Service and frontend state are judged under the **bridge process's own
account**, not the caller's. Run over ssh as root on a node whose bridge runs
as another user, the old code read root's HOME and reported the bridge as
`unavailable (process not running)` with `frontends: {}`.

- `bridge_process.user` · `uid` · `home` · `home_source` come from the
  located bridge PID: `process` = `HOME` from `/proc/<pid>/environ` (same
  user or root), `passwd` = the uid's passwd home when the environment is not
  readable, `self` = no readable bridge process — judged as before, under this
  process's HOME. Only `HOME`, `USER`, `LOGNAME` and `CCC_FRONTENDS` are read
  from that environment.
- `start.sh --status` gets the bridge's own `--path` (else its HOME);
  `service.path` shows which. The frontend list is the bridge's
  `CCC_FRONTENDS`, else `<bridge HOME>/.claude/frontends` (a `CCC_FRONTENDS`
  set for this process still wins), and each frontend's `health.json` is read
  under the bridge HOME. An explicit project path (`CCC_BRIDGE_DEFAULT_PATH`)
  keeps the old behavior.
- `start.sh` creates `<path>/.telegram_bot/logs` before it reads status. When
  the bridge runs as another user and that directory is missing, the probe is
  skipped (`service.status: unknown`, `error: not probed: …`) rather than
  leave a root-owned directory in that user's HOME.

Rollouts and fleet checks use the same resolver through
`scripts/ccc-bridge-account.sh` (`--field home`; exit 0 resolved · 2 no
running bridge · 4 ambiguous). On a peer, without depending on where its
checkout lives: `ssh <node> python3 - --field home < bridge/core/bridge_account.py`.

To run the same read-only check on several nodes, use
`scripts/ccc_fleet_run.py [--nodes a,b] CHECK.sh` (#3288). It starts the script
on all nodes at once, as each node's bridge account, and passes `NODE`,
`CLAUDE_HOME` and `CCC_REPO`; write those instead of `~` or `/opt/ccc-node`.
Node names come from `--nodes` or the `fleet-ssh-mesh.sh` node table. A node it
could not reach, that timed out, or whose bridge account is unknown is reported
as such and counted in the last line (`== 성공 n/N`), never as "nothing found";
exit 1 means at least one node was not checked. The runner cannot tell a read
from a write: anything that changes a node follows the approval rules.

Every section carries `status: ok|unknown` and, when ok, its latency. A
timeout, nonzero exit, unparseable or oversize output becomes `unknown`
with a short error — a failed collector never fabricates values and never
fails the whole call. Model identity has no structured source yet and is
reported as `unknown` (#1694 principle); it may become a real field when the
bridge exposes one.

## CLI and MCP

```bash
python3 scripts/ccc-node-status.py                  # this node
python3 scripts/ccc-node-status.py --node nosuk    # one peer over ssh
python3 scripts/ccc-node-status.py --node a --node b   # aggregate peers
```

MCP: the `family-ops` server exposes one tool, `node_status` (optional
`node` argument = peer ssh alias). Registered by `claude/mcp-setup.sh`
alongside `family-skills`; tool pattern `mcp__family-ops__*` pre-allowed in
`claude/settings.base.json`; injected by the bridge for the same owner
contexts as `family-skills`.

Remote aggregation preconditions: passwordless `ssh <alias>` to a peer that
runs this repo. The peer's checkout is probed on the peer side —
`CCC_NODE_STATUS_REMOTE_PATH` first when set, then `/opt/ccc-node`,
`/root/ccc-node`, `$HOME/ccc-node` (`scripts/ccc-node-status.py` under each);
a peer with none of them reports `exit 127` with the searched roots in
`stderr_tail`. The ssh command itself can be overridden via
`CCC_NODE_STATUS_SSH`. A failed or unreachable peer is
node-scoped `unknown` — other nodes are unaffected. Host aliases are
validated (no shell metacharacters) and run with `BatchMode` +
`ConnectTimeout`.

## Policy and scope notes

- Same node policy gate as #1678: `external` isolation profiles and
  `shared` audiences are denied at call time from the server process
  environment; tool arguments cannot self-declare a context.
- Strictly read-only: no restarts, updates, scheduled work, or
  configuration changes. Status output informs decisions; it never
  substitutes for approvals or live re-verification at execution time.
- Collector paths can be redirected for tests via `CCC_NODE_STATUS_LOCATE`,
  `CCC_NODE_STATUS_BRIDGE_STATUS`, `CCC_NODE_STATUS_AGENT_CRON`
  (space-separated command strings).
- Remaining #1694 roadmap tools (`task_status`, `pr_readiness`,
  `deployment_diff`, `incident_find`) are intentionally absent here.
