# A2A Claude Code worker lane

`ccc-node` can be used in two layers on the same machine:

1. **Node harness** — Claude Code CLI, hooks, output style, status line, Telegram bridge, and local memory bootstrap.
2. **A2A worker analysis backend** — the broker poller service may keep its historical service name (`a2a-hermes-worker`), while the task analysis adapter is switched to Claude Code through the Nexus bridge script.

The service name is therefore not the source of truth. For A2A classification, verify the worker process environment and the broker `/workers` metadata.

## Reference shape

This is the active pattern used by the `nosuk` lane and the `soonwook` follow-up lane.

| Plane | Expected shape |
|---|---|
| Poller service | `a2a-hermes-worker` may remain the systemd service name |
| Worker root | `/opt/a2a-broker-worker` |
| Claude CLI | `A2A_CLAUDE_CODE_BIN=/usr/bin/claude` |
| Analysis adapter | `claude-a2a-analysis-bridge.mjs` |
| Metadata | `runtime=claude-code`, `harness=claude`, `adapter=claude-a2a-analysis-bridge` |
| Broker team routing | Team1 → Seoseo broker tunnel; Team2 → Gwakga broker tunnel |

Minimal non-secret env overlay:

```text
OPENCLAW_BIN=/opt/a2a-broker-worker/scripts/claude-a2a-analysis-bridge.mjs
A2A_OPENCLAW_ANALYSIS_BIN=/opt/a2a-broker-worker/scripts/claude-a2a-analysis-bridge.mjs
A2A_CLAUDE_CODE_BIN=/usr/bin/claude
WORKER_MODE=persistent
WORKER_METADATA_JSON={"runtime":"claude-code","harness":"claude","nodeId":"<node>","workspaceRoot":"/opt/a2a-broker-worker","adapter":"claude-a2a-analysis-bridge","modelProvider":"anthropic"}
```

Keep existing `WORKER_ID`, `WORKER_ROLE`, `A2A_HOME_BROKER_ID`, `BROKER_URL`, and safe workspace ids unless the migration explicitly changes team routing. If a node already has meaningful workspace ids, add the Claude lane id instead of replacing them, for example:

```text
WORKER_WORKSPACE_IDS=soonwook-claude-code,soonwook-validation,vps6-main
```

## Verification checklist

Run these checks before claiming the lane is converted:

```bash
# Node-side liveness and adapter wiring
systemctl is-active a2a-hermes-worker
PID=$(systemctl show -p MainPID --value a2a-hermes-worker)
tr '\0' '\n' < /proc/$PID/environ \
  | grep -E '^(WORKER_ID|WORKER_METADATA_JSON|WORKER_WORKSPACE_IDS|OPENCLAW_BIN|A2A_OPENCLAW_ANALYSIS_BIN|A2A_CLAUDE_CODE_BIN)='

# Claude CLI is present and authenticated; do not print credentials.
claude --version
claude auth status --text

# Deployed scripts parse.
node --check /opt/a2a-broker-worker/scripts/claude-a2a-analysis-bridge.mjs
node --check /opt/a2a-broker-worker/scripts/a2a-task-handler.mjs
```

Then verify the broker row on the correct broker:

- Team1 workers: Seoseo broker.
- Team2 workers: Gwakga broker.

The row should be online/fresh and expose metadata like:

```json
{
  "status": "online",
  "metadata": {
    "runtime": "claude-code",
    "harness": "claude",
    "adapter": "claude-a2a-analysis-bridge"
  }
}
```

## Termux native worker harness (PR-first slice)

For mobile nodes such as `gongyung` and `daegyo`, the first safe native slice is
additive: validate and launch `a2a-broker-worker/dist/worker.js` with the
Termux/glibc-runner Node wrapper, while keeping the historical proot worker as a
fallback until a later operator-approved cutover. Do not install Termux:Boot,
restart workers, stop proot, or create broker tasks from this repository-only
check.

The repository helper reads a systemd-style env file and fails closed unless the
worker and bridge wiring are explicitly native:

```bash
cp docs/examples/a2a-termux-native-worker.env.example /tmp/a2a-native-worker.env
# Edit /tmp/a2a-native-worker.env on the phone with real node-local paths.

scripts/a2a-termux-native-worker.sh check --env-file /tmp/a2a-native-worker.env
scripts/a2a-termux-native-worker.sh print-command --env-file /tmp/a2a-native-worker.env
```

Required shape:

- `A2A_TERMUX_NATIVE=1` so old proot/systemd env files are rejected.
- `A2A_NATIVE_NODE_BIN` points at the Termux native glibc-runner Node wrapper.
- `A2A_WORKER_ROOT/dist/worker.js` exists and is launched by that native Node.
- `A2A_CLAUDE_CODE_BIN` points at the native Claude wrapper.
- `OPENCLAW_BIN` and `A2A_OPENCLAW_ANALYSIS_BIN` both point at the same file,
  `claude-a2a-analysis-bridge.mjs`, which answers analysis tasks.
- `A2A_PIRI_PATCH_BIN` (optional) points at `claude-a2a-patch-bridge.mjs`, which
  runs GitHub patch tasks. Without it the worker has no bridge for them, and
  `check` prints `patchBridge=none`. To enable the deterministic single-shot
  path, also set `A2A_CLAUDE_CODE_PATCH_MODE=single-shot` (the checker fails
  closed if this is set without the patch bridge).
- No analysis key points at a patch bridge: not the two above, and not
  `A2A_DANSO_ANALYSIS_BIN`, `A2A_PIRI_ANALYSIS_BIN` or `A2A_HERMES_ANALYSIS_BIN`,
  which the task handler tries first. The patch bridge used to answer analysis
  tasks too (a2a-nexus #1021); since a2a-nexus #2621 it refuses them, and a
  worker wired that way stops advertising `canAnalyze`.
- `BROKER_URL=http://127.0.0.1:18790` so the worker uses the local tunnel to the
  broker instead of embedding remote broker details in the launcher.
- `WORKER_MODE=persistent` and `WORKER_METADATA_JSON` includes
  `runtime=claude-code`, `harness=claude`, and
  `adapter=claude-a2a-analysis-bridge` (the analysis bridge, also when a patch
  bridge is wired).
- Env hygiene is enabled:
  `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`, `DISABLE_GROWTHBOOK=1`, and
  `USE_BUILTIN_RIPGREP=0`.

The checker also fails closed when the exec'd wrappers (`A2A_NATIVE_NODE_BIN`,
`A2A_CLAUDE_CODE_BIN`) are not executable, when a `A2A_WORKER_SCRIPT` override
points at a `worker.js` outside `A2A_WORKER_ROOT` (path-escape), and — for
`run` — when the final `exec` itself fails (a bounded error, never a raw
traceback).

Only after review and fresh operator approval should the phone run:

```bash
scripts/a2a-termux-native-worker.sh run --env-file /path/outside/repo/a2a-native-worker.env
```

That command `exec`s native Node in the current process; supervision, the
`18790 -> broker:8787` tunnel, Termux:Boot wiring, and proot cutover remain a
separate live-ops step.

## Canonical supervisor + health check

The same script now owns the SSH tunnel + worker respawn loop that gongyung
and daegyo used to hand-roll under `~/.hermes/scripts/native-worker-supervisor.sh`.
Those local versions let a single Seoseo-broker restart snowball into a
7-supervisor pile-up on gongyung (Wiki ND-1236) because nothing enforced
singleton semantics and orphaned SSH tunnels kept the local port bound.

The canonical version fixes both:

- **Singleton via `flock`.** A second `supervise` invocation exits with
  rc=3 while another supervisor holds `$HOME/.a2a/a2a-native-worker-supervisor.lock`.
- **Orphan-safe cleanup.** `cleanup_orphans` sweeps parent=1 SSH tunnels on
  port 18790 at start; `kill_tree` walks child PIDs recursively at stop so
  the tunnel subshell and its ssh grandchild are torn down together.

```bash
# Foreground supervisor (SSH tunnel + worker respawn loop).
scripts/a2a-termux-native-worker.sh supervise --env-file /path/canonical.env

# Read-only snapshot: supervisor PID, tunnel UP/DOWN, worker count, orphans.
scripts/a2a-termux-native-worker.sh status

# SIGTERM the supervisor holding the lock (KILL fallback + tunnel sweep).
scripts/a2a-termux-native-worker.sh stop
```

Additional env keys the supervisor needs (on top of `check`/`run`):

- `A2A_TUNNEL_SSH_TARGET` — SSH host alias for the remote broker (required).
- `A2A_TUNNEL_REMOTE` — optional; defaults to `127.0.0.1:8787`.

Cron-safe health check (separate script so it doesn't need supervisor state):

```bash
# Default: self-heals by spawning a supervisor via `setsid -f` when none is
# holding the lock.  --no-self-heal makes it strictly read-only.
scripts/a2a-termux-native-worker-health.sh --env-file /path/canonical.env
scripts/a2a-termux-native-worker-health.sh --env-file /path/canonical.env --no-self-heal --json
```

Exit codes are distinct so cron logs are self-explanatory:

| rc | meaning                                                  |
|----|----------------------------------------------------------|
| 0  | healthy, or spawned a fresh supervisor                   |
| 2  | env validation failure / missing `--env-file`            |
| 3  | supervisor up but tunnel DOWN (self-heal can't help)     |
| 4  | supervisor-count-cap exceeded — MANUAL SWEEP (ND-1236)   |
| 5  | self-heal requested but `setsid` returned nonzero        |

The rc=4 path is a direct guard against the ND-1236 pile-up: the checker
counts distinct supervisor-looking processes (both the canonical script AND
the legacy `~/.hermes/scripts/native-worker-supervisor.sh` pattern) and
refuses to self-heal on top of an existing pile-up. `--max-supervisors N`
overrides the default cap of 1.

Serving≠installed warning (#2791): every run also compares the supervise
loop and each `$A2A_WORKER_ROOT/dist/worker.js` worker with the file it runs.
When that file is newer than the process (or gone) the health log gets
`worker-stale: kind=<supervise|worker> pids=… started=… installed=… [changed=…] file=…`,
the `OK` line ends with `stale=<kinds>` (plus a `WARN worker-stale:` line
unless `--quiet`), and `--json` carries `"stale": [...]` (`[]` when current).
It is a warning only — the rc does not change and nothing is restarted; a
redeployed `worker.js` or changed supervise script still needs a manual
supervisor restart. "Newer" is the later of mtime and ctime. The supervise
loop is also stale when the `lib/a2a-supervisor-identity.sh` it sourced changed
after it started; `changed=<lib>` then names it (`file=` stays the script, last
on the line). Process age comes from `CLOCK_BOOTTIME`, because Android
denies `/proc/uptime` and `/proc/stat` to Termux.

Idle-gated restart (#2791 stage 2b). Both commands refuse without `--if-idle`
— there is no unconditional mode, and a busy worker is never killed:

```bash
# SIGTERM only dist/worker.js; the supervise loop relaunches it (tunnel stays up).
scripts/a2a-termux-native-worker.sh restart-worker --if-idle [--dry-run]
# Stop + respawn the whole supervise loop via the health check's --self-heal
# path (needed after a supervise-script change; the tunnel drops briefly).
scripts/a2a-termux-native-worker.sh restart-supervisor --if-idle [--dry-run]
```

"Idle" keeps the #2138 meaning on the worker's process tree instead of a
cgroup: a descendant of the worker pid younger than
`A2A_NATIVE_WORKER_BUSY_MAX_SECONDS` (default `CCC_SELF_UPDATE_BUSY_MAX_SECONDS`
or 1800) is a running task handler; an older one counts as hung and does not
block (it is reported as `hung=N`, never killed). An unreadable process tree
fails closed. After the signal the command waits for a new worker child, a fresh
`registered with` line in the supervisor or health log, a settle window, and a
health check reporting `sup_count=1 workers=1 tunnel=UP`. `--env-file` defaults
to the running supervisor's own; `--dry-run` runs the gate only.

| rc | meaning                                                         |
|----|-----------------------------------------------------------------|
| 0  | restarted and verified (`--dry-run`: would restart)             |
| 2  | usage / env error, or `--if-idle` missing                       |
| 3  | no canonical supervisor, or not exactly one worker child        |
| 10 | busy — a task handler is running; nothing was signaled          |
| 11 | idle state unknown (process tree unreadable); nothing signaled |
| 30 | signaled, but the restart could not be verified                 |

Who restarts what (owner decision 2026-11-27): a redeployed `worker.js` is
restarted by the deploy side (`scripts/a2a-termux-native-worker-deploy.sh`);
self-update only warns about it. Self-update may restart a stale supervise loop
of its own checkout only on nodes that opt in with
`CCC_SELF_UPDATE_NATIVE_SUPERVISOR_RESTART=1` or the operator-owned file
`~/.claude/self-update.native-supervisor-restart` (default off; a set env var
wins over the file, docs/self-update.md). A worker that stays busy is never
force-restarted, and hung children are only reported (`hung=N`).

### Deploying `dist/worker.js` (#2791 stage 3)

`scripts/a2a-termux-native-worker-deploy.sh` is the canonical tar deploy of
the worker artifact. It replaces the per-rollout ad-hoc scripts and owns the
worker restart after a redeploy. It is **dry-run by default**:

```bash
# Plan + pre-restart checks on a temp preview + idle gate; nothing on the node changes.
scripts/a2a-termux-native-worker-deploy.sh --env-file /path/canonical.env \
    --artifact /path/artifact.tgz --target-sha <40-hex>
# Perform it.
scripts/a2a-termux-native-worker-deploy.sh --env-file /path/canonical.env \
    --artifact /path/artifact.tgz --target-sha <40-hex> --apply
```

`--artifact` is a directory or a tar(.gz) whose top level (or one wrapping
directory) holds `dist/worker.js`; tar members with absolute paths, `..`,
device nodes or escaping links are refused.

The dry-run also runs step 4's checks (build revision, the shipped rollout
guard, `--smoke-cmd`) against a preview of the post-deploy root in a private
temp dir under `$TMPDIR`, removed on exit (owner decision 2026-11-27). The
preview is the live root without `node_modules/` and `dist.bak*`, with
`dist/`, `scripts/` and `handlers/` copied dereferenced (a symlinked release
`dist/` is never written through) and the artifact copied over it;
`node_modules/` holds the artifact's packages plus symlinks to the other live
packages, so a smoke command must not write into `node_modules`. A failing
check exits 20 before the idle gate, with nothing changed.

With `--apply` the order is:

1. idle gate — `restart-worker --if-idle --dry-run` (busy → exit 10, nothing changed);
2. backups of the worker root (without `node_modules`) and of each
   `node_modules` package the artifact replaces (default
   `$HOME/a2a-nexus-local-deploy-backups`, `--backup-dir`);
3. copy `dist/`, `scripts/`, `handlers/` (overwrite) and replace the artifact's packages;
4. pre-restart checks: build revision = target, the artifact's own
   `scripts/worker-artifact-rollout-guard.mjs --deployed` when shipped
   (`--no-guard` skips it), then `--smoke-cmd` (run with `A2A_WORKER_ROOT`);
   failure → exact rollback, exit 20, no restart;
5. `restart-worker --if-idle` — verified by `registered with` + health
   `sup_count=1 workers=1 tunnel=UP`. Busy by now → rollback, exit 10 (never
   signaled); not verified → rollback and restart on the old files, exit 30;
6. write `<worker_root>/.deploy-source-sha`.

| rc | meaning                                                              |
|----|----------------------------------------------------------------------|
| 0  | deployed and verified (dry-run: plan + preview checks + gate ok)     |
| 2  | usage, invalid artifact, or revision ≠ `--target-sha`                |
| 3  | no canonical supervisor / worker — nothing changed                   |
| 4  | another deploy holds the lock                                        |
| 10 | busy — nothing changed (or files rolled back before any signal)      |
| 11 | idle state unknown — nothing changed                                 |
| 20 | pre-restart check failed — rolled back, no restart (dry-run: failed on the preview, nothing changed) |
| 30 | restart not verified — rolled back and restarted on the old files    |
| 31 | rollback failed — restore manually from the printed backups          |

Run it from the same checkout the supervisor runs (`restart-worker` only acts
on the supervisor whose script is beside it). Live rollouts still need the
usual per-node approval.

## No-provider adapter smoke

Before any real provider canary, run the bridge with a fake Claude binary so the JSON contract, executable path, and Node runtime are proven without spending provider quota:

```bash
cat > /tmp/fake-claude-a2a <<'SH'
#!/usr/bin/env bash
python3 - <<'PY'
import json
analysis = {
  "status": "done",
  "summary": "fake claude bridge smoke ok",
  "findings": ["fake-cli invoked"],
  "risks": [],
  "recommendations": [],
  "evidenceRefs": ["fake://smoke"],
}
print(json.dumps({"result": json.dumps(analysis)}))
PY
SH
chmod 700 /tmp/fake-claude-a2a

A2A_CLAUDE_CODE_BIN=/tmp/fake-claude-a2a \
  node /opt/a2a-broker-worker/scripts/claude-a2a-analysis-bridge.mjs \
  agent --json --message "read-only fake smoke" --session-id smoke --timeout 5
```

Expected: the outer payload contains inner analysis JSON with `status=done`.

## Approval boundaries

Do **not** perform these as part of a documentation or adapter-wiring check without fresh operator approval:

- provider canary / real Claude send through an A2A task;
- broker task creation if the requested scope is read-only diagnosis;
- DB prune/migration/replay;
- manual ACK/replay;
- release/tag publish;
- secret movement or token printing.

## Worked node notes

- `nosuk`: Team1 lane, broker row `workspaceIds=["nosuk-claude-code"]`, metadata `runtime=claude-code`.
- `soonwook`: Team2 lane, existing validation workspace ids were preserved and `soonwook-claude-code` was added; broker row now reports `runtime=claude-code` while the poller service name remains `a2a-hermes-worker`.
