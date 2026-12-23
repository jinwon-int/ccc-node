# Bridge operations

The Telegram bridge connects Telegram to Claude Code for a selected project path. It is a ccc-node app layer, separate from Hermes Gateway, A2A broker, DB/replay flows, and provider canaries.

## Start and status

- Start foreground: `bridge/start.sh --path <project>`
- Start daemon supervisor: `bridge/start.sh --path <project> -d`
- Status: `bridge/start.sh --path <project> --status`
- Stop: `bridge/start.sh --path <project> --stop`

On Linux production nodes, prefer the node's scoped `ccc-telegram-bridge.service` where configured. On Termux, avoid systemd assumptions and verify both the supervisor and `python -m telegram_bot` child.

## Safety boundaries

- Do not print bot tokens, owner chat IDs, provider keys, session files, or raw update payloads.
- Restart only the ccc bridge runtime when the change is bridge-scoped; do not restart Hermes Gateway or A2A broker as part of a bridge rollout.
- Treat Telegram/provider canaries as separate approval-gated actions.
- Codex approval requests are single-owner and turn-scoped (Allow or Deny only); never provide a session-wide Allow All.
- Never let two services poll the same Telegram bot token concurrently.

## Before a manual restart: occupancy check

A restart SIGTERMs the bridge, which closes admission and drains for at most
45 seconds (`_SHUTDOWN_DRAIN_SECONDS`) before tearing down whatever is still
running. An in-flight turn or tracked background job is then killed and the
user's work is lost. Before any manual `systemctl restart`, `start.sh --stop`,
or checkout swap, read the bridge's own occupancy record (#1881).

The canonical source is `workload` in `<project>/.telegram_bot/health.json`,
normally `~/.telegram_bot/health.json`. The same file is the default for the
self-update idle gate. The Matrix frontend writes the same shape to
`~/.ccc-matrix/health.json`. The occupancy fields are:

| Field | Meaning |
|---|---|
| `workload.turn_occupancy.state` | `idle` or `occupied`. `occupied` exactly when `active_requests > 0`. |
| `workload.active_requests` | Tracked in-flight work: the larger of provider sessions (including provider-owned background tasks such as Claude run-in-background Bash) and accepted Telegram run tasks. |
| `workload.oldest_request_age_seconds` | Age in whole seconds of the oldest tracked item. `0` when idle. |
| `workload.waiting_for_turn` | Requests queued for runtime admission, never more than `active_requests`. |
| `workload.turn_occupancy.observed_at` | UTC time of the observation. It is missing only before the first reporter tick. |
| `workload.turn_occupancy.oldest_turn_started_at` | Present only while `occupied`. `occupied_since` is a legacy alias and `elapsed_seconds` repeats the age. |

Copy-paste check (jq):

```bash
jq -r '.workload as $w | "\($w.turn_occupancy.state) active=\($w.active_requests) oldest=\($w.oldest_request_age_seconds)s waiting=\($w.waiting_for_turn) observed_at=\($w.turn_occupancy.observed_at) updated_at=\(.updated_at)"' ~/.telegram_bot/health.json
```

For scripts, `jq -e '.workload.turn_occupancy.state == "idle"' ~/.telegram_bot/health.json`
exits `0` only when the bridge reports idle. A missing field makes jq print
`false` or `null` and exit non-zero, so the check fails closed. Without jq:
`python3 -c 'import json,os;w=json.load(open(os.path.expanduser("~/.telegram_bot/health.json")))["workload"];print(w["turn_occupancy"]["state"],w["active_requests"],w["oldest_request_age_seconds"])'`.
`bridge/start.sh --path <project> --status` shows the same data in its
`Turn occupancy` line and reports `unknown` when the observation is stale.

A Matrix frontend on the same `--path` writes its own `health.json` under the
`BOT_DATA_DIR` of its unit, not under `~/.telegram_bot`; point the commands
above at that file to check it. `bridge/start.sh --path <project> --channel
matrix --status` finds the live Matrix frontend for the path, reads
`BOT_DATA_DIR` from that process's environment and renders its file, printing
the path it used (#2312). It never falls back to the Telegram file: with no
Matrix frontend it reports `unavailable`, and with an unreadable data dir it
reports `degraded`.

How to read the result:

- **`idle`, and `updated_at` is recent**: safe to restart. While the bridge
  is idle the workload record is rewritten about every 30 seconds, and the
  reporter samples every 10 seconds. The self-update gate treats a snapshot as
  fresh for 90 seconds.
- **`occupied`**: do not restart. Wait, or ask the owner. Long-running work can
  keep a bridge `occupied` for a long time, such as a provider background job
  or an accepted run task. In the 2026-09-21 case the tracked item was a paused
  long task. That is still tracked work, and the drain gives up after 45
  seconds. For Danso, pause the task before restarting so the restart does not
  spend an interrupted-request slot (see [danso-telegram.md](danso-telegram.md)).
- **Stale, unreadable, or missing fields**: treat as *unknown*, never as idle.
  The self-update gate fails open here, but a manual restart should not. Use
  `--status`, or confirm with the owner.

> **Warning:** `health.json` has **no** `active_turns` field, and no top-level
> or `workload.active` field. A check that reads them gets `null`/`0` and
> reports "idle" while the bridge is busy. On 2026-09-21 this let two nodes be
> restarted with tracked work still running (#1881). Read
> `workload.turn_occupancy.state` and `workload.active_requests` only.

The fields are written by `RuntimeHealthReporter.record_workload`
(`bridge/utils/health.py`). The counts come from
`_bridge_workload_snapshot` (`bridge/core/bot_lifecycle.py`); the Matrix
frontend has its own `_workload_snapshot`. The automated consumer that
applies this gate is `health_file_busy` in `scripts/ccc-self-update.sh`, which
defers with exit `8` (see [self-update.md](self-update.md#idle-gate-dont-restart-mid-task)).

## Provider rollout

The default is `CCC_AGENT_PROVIDER=claude`. For Codex, install and authenticate
Codex CLI, set `CCC_AGENT_PROVIDER=codex` plus `CCC_CODEX_CLI_PATH` when needed,
then require `scripts/ccc-doctor.sh` to report `readiness: ready`. Stop the current
bridge before starting Codex and verify that only one poller owns the token.

Rollback is the reverse: stop Codex, restore `CCC_AGENT_PROVIDER=claude`, start
the prior Claude bridge, and again verify a single poller. Readiness checks and
source validation do not authorize a live provider/Telegram canary or restart.

### Switching to Claude: carry the web tools over (#3015)

Web tools are configured per runtime. Codex reads its web MCP servers from
`~/.codex/config.toml` (`mcp_servers.*`). Claude sessions get them in only two
ways:

- **(A) user scope**: `claude/mcp-setup.sh` registers servers in `.claude.json`.
  This step is manual. `setup.sh` and self-update never add a web server; they
  only refresh the launch command of one that is already registered
  (`--web-launch-only`).
- **(B) bridge curated mode**: `CCC_BRIDGE_WEB_MCP_MODE=searxng-firecrawl` plus
  `CCC_BRIDGE_SEARXNG_URL` and `CCC_BRIDGE_FIRECRAWL_API_KEY` in the bridge's
  project `.telegram_bot/.env`. `bridge/core/web_mcp.py` then injects SearXNG and
  Firecrawl into each bridge session. It does not inject Context7, and it does
  not reach CLI or cron sessions.

So a node whose main session moves from Codex, Piri or Danso to Claude starts
with **no** web tools on the Claude side, unless (A) or (B) was already in place.
The `web-reader` agent then stops without tools, and nothing else reports it.
This went unnoticed on five nodes for up to ten weeks (#3015). Every switch to
Claude, including the rollback above, therefore adds these steps:

1. Before the switch, read the Claude side and record the result:
   `claude mcp list` (user scope), `CCC_BRIDGE_WEB_MCP_MODE` in the project
   `.telegram_bot/.env` (key name and mode only), and the `claude web MCP` row
   of `scripts/ccc-doctor.sh`.
2. If the row is `경고`, include the fix in the switch plan the owner approves.
   The fleet policy is **A required, B recommended** (owner decision
   2026-12-02, Family Wiki TM-4771): (B) alone does not fix the row, because it
   covers bridge sessions only and never brings Context7.
   - (A), required: run `claude/mcp-setup.sh --web-only`. It registers only
     the web servers (searxng, context7, firecrawl) missing at user scope,
     leaves registered ones and the family servers alone, reads the Firecrawl
     key from `~/.hermes/.env` and discards the `claude mcp add` output, so the
     key is never printed. Do not use the full `mcp-setup.sh` run for this: it
     also re-registers the family servers and does not discard that output.
   - (B), recommended: set the bridge mode. It takes effect at the bridge
     restart that the switch already needs; on a node where the switch needs
     no restart, (B) waits for its own restart approval. All three settings
     go in together: the mode line without `CCC_BRIDGE_FIRECRAWL_API_KEY` is
     rejected when the bridge starts, and "takes effect at the next restart"
     then means "the bridge does not come back at the next restart" (three
     nodes, 2026-12-10). Run the settings check below before leaving the node.
   Never print or copy the keys.
3. After the switch, the `claude web MCP` row must be `정상`. User-scope
   registration applies to new sessions only.

## Provider environment contract

Some keys are read only from the provider CLI's own process environment: the
`ccc-piri`/`ccc-codex` wrappers resolve the real CLI through
`CCC_PIRI_REAL_CLI_PATH`/`CCC_CODEX_REAL_CLI_PATH`, and the Claude CLI
authenticates from `CLAUDE_CODE_OAUTH_TOKEN`/`ANTHROPIC_*`. `Config.load`
reads the project and package `.env` files without exporting them, and the
Matrix unit (which runs `python -m telegram_bot`, not `start.sh`) never gets
`start.sh`'s `bridge/.env` export (#1771).

**Two routes, by kind of key.**

- *Wrapper paths/switches* (`WRAPPER_ENV_KEYS` in
  `bridge/utils/wrapper_environment.py`: `CCC_PIRI_REAL_CLI_PATH`,
  `CCC_PIRI_MEMORY_*`, `CCC_CODEX_REAL_CLI_PATH`,
  `CCC_CODEX_MEMORY_MATERIALIZER_PATH`) may live in the project `.env` or
  `bridge/.env`: the bridge hands them from the merged config to the wrapper
  child (#2065). Process environment still wins.
- *Everything else the CLI reads only from its environment* — above all
  secrets such as `CLAUDE_CODE_OAUTH_TOKEN` — is never injected by the
  application. It must be in the bridge **process** environment, i.e. the
  shared EnvironmentFile below (or `bridge/.env` exported by `start.sh`, which
  covers the Telegram unit only).

**Shared EnvironmentFile.** Both systemd units read one owner-only file:
`EnvironmentFile=-%h/.config/ccc-node/bridge.env` — the Telegram unit rendered
by `bridge/service-systemd.sh` (literal `$HOME` path) and
`bridge/service-systemd-matrix.service.example` (`/root/...`). The leading `-`
keeps a node without the file on its previous environment. Keep secrets there
(0600), **never** in an `Environment=` line (unit files and `systemctl show`
are world-readable). `EnvironmentFile=` overrides `Environment=`, so never put
`HOME`, `PATH`, `PROJECT_ROOT`, `BOT_DATA_DIR`, `CCC_CHANNEL` or `CCC_MATRIX_*`
in it. Keep each key in exactly one place: `start.sh` (Telegram) re-exports a
`bridge/.env` value over the process environment for keys outside its
preserve list, while the Matrix unit keeps the EnvironmentFile value, so a key
present in both with different values diverges between the two frontends.

**Startup required-env check.** Right after logging starts the bridge checks
what the selected provider needs — against the process environment plus the
#2065 wrapper keys, i.e. what the child will get — and logs one ERROR with key
**names** only, e.g. `required provider environment missing: provider=piri
missing=CCC_PIRI_REAL_CLI_PATH`:

- piri/codex: the configured CLI (`CCC_PIRI_CLI_PATH`/`CCC_CODEX_CLI_PATH`) must
  resolve on the child `PATH`; when it is the `ccc-*` wrapper, the real CLI it
  execs must resolve too.
- claude: one of `CLAUDE_CODE_OAUTH_TOKEN|ANTHROPIC_API_KEY|ANTHROPIC_AUTH_TOKEN`
  in the process environment, unless a non-env login exists
  (`.credentials.json`, `apiKeyHelper`, Bedrock/Vertex/Foundry flags, macOS
  keychain).

The bridge then runs **degraded**, not stopped — the same policy as the existing
provider readiness probes. Exiting would crash-loop the unit under
`Restart=always` (or exhaust `start.sh`'s rapid-crash budget) and stop push-spool
delivery, the owner's alert channel. Telegram reports the message as the probe
reason (`Service: degraded (...)`; for Claude it is appended to a failed
`claude auth status`, which stays authoritative); the Matrix frontend, which has
no provider probe, records it as `health.json` `agent.last_error` instead of
marking the agent healthy. A successful turn clears it. The provider's own
startup failure cause (exit code, redacted stderr tail) is logged by #1819.

**Migration (per node, operator-run; not automated).**

1. `install -d -m 0700 ~/.config/ccc-node && install -m 0600 /dev/null
   ~/.config/ccc-node/bridge.env` (as the unit's user; `/root` for system units).
2. Move the provider/auth lines from the Telegram and Matrix drop-ins
   (`*.service.d/provider.conf`, `zz-piri.conf`, ...) into it, plus any env-only
   secret such as `CLAUDE_CODE_OAUTH_TOKEN`. Remove the same keys from
   `bridge/.env` (one place per key, see above). Check `stat -c %a` is `600`.
3. Refresh the units: `./setup.sh` (or `bridge/service-systemd.sh reconcile`)
   rewrites a ccc-generated Telegram unit with the `EnvironmentFile=` line and
   only daemon-reloads; add the line to the hand-installed Matrix unit from the
   example. Run `systemd-analyze verify <unit>` on both — a drop-in without its
   `[Service]` header is otherwise ignored silently.
4. Delete the now-empty drop-ins, `systemctl daemon-reload`, then restart both
   bridges at an idle moment (see the occupancy check above).
5. Verify without printing values: both bridges' `bot.log` show no
   `required provider environment missing`, and
   `tr '\0' '\n' < /proc/<pid>/environ | cut -d= -f1 | sort` lists the same
   provider key names for the Telegram and Matrix PIDs.

Rollback: restore the drop-ins; the optional `EnvironmentFile=-` line is inert
once the file is removed.

## After editing bridge settings: check that the bridge would still start

The bridge reads its settings only when it starts, and it exits at once when
its validators reject them. An edit to the project `.telegram_bot/.env`,
`bridge/.env`, a unit `Environment=` line or an `EnvironmentFile=` therefore
shows no effect until the next restart — which may be a self-update hours
later, with nobody watching. Check the edit before leaving the node:

```bash
bridge/venv/bin/python bridge/settings_load_check.py \
    --unit ccc-hande-bridge.service --project-root ~ --json
# user-scoped unit: add --user
```

It runs the same settings load as the entry point, with the environment
systemd would give that unit, and starts nothing. The output carries setting
names and error types only, never values.

| exit | meaning |
|---|---|
| 0, `"code": "ok"` | the unit would get past settings validation |
| 0, `"code": "skipped"` | the unit cannot be inspected here (no systemd, unit not loaded) — nothing was checked |
| 1, `"code": "settings-invalid"` | the bridge would exit at start; `names` lists the settings involved |
| 2, `"code": "check-error"` | the check itself failed; it says nothing about the settings |

Self-update runs this for every allowlisted `ccc-*-bridge` unit before it
restarts anything and rolls back on exit 1 (see `docs/self-update.md`). That
gate is the backstop, not the procedure: it runs only when an update arrives.
The check covers settings validation only — not credentials that are wrong
but well-formed, runtime paths, or the relay.

## Retiring or replacing an EnvironmentFile

Several units can reference the same env file, and a *required*
`EnvironmentFile=` (no leading `-`) whose file is gone makes the unit's next
start fail with `Failed to load environment files`. On one node on 2026-10-27
(#2571) a node-local model-switch `apply.sh` replaced the Matrix/Telegram
drop-ins and moved `/root/.config/ccc-main/matrix-opus55-high.env` into a
`retired/` backup dir, but `ccc-hande-bridge.service` still required it, so its
next restart failed and the hande bridge stayed down for 14.7 h.
`scripts/install-hande-bridge.sh` copies the Matrix unit's drop-ins into the
hande unit, so **every model/provider switch that touches the Matrix drop-ins
must update `ccc-hande-bridge.service.d/` too**.

Before moving, renaming or deleting an env file:

1. `python3 <checkout>/scripts/env-file-guard.py users <old.env>` (add
   `--user <name>` for each user manager that runs ccc units). Exit `1` lists
   every unit that still references it (`required` or `optional`) — do not
   move it yet. Exit `2` means a manager could not be queried; treat it as
   unverified, not clean.
2. Update every listed unit's drop-in (e.g. both `ccc-matrix-bridge` and
   `ccc-hande-bridge`), then `systemctl daemon-reload`.
3. Re-run `users <old.env>` until it exits `0`, then move the file.
4. `python3 <checkout>/scripts/env-file-guard.py check` — exits `1` and lists
   any unit whose required EnvironmentFiles are missing. Run it before any
   restart.

The guard inspects loaded `ccc-*` and `native-relay-*` services by default
(`--unit-glob <glob>` to change, `--all` for every loaded service); a unit file
that is not loaded is not seen, so daemon-reload after editing drop-ins. It
prints paths only, never env file contents; `--json` gives a machine-readable
report for scripts. `--user <name>` uses `systemctl --user -M <name>@`, or plain
`--user` when `<name>` is the caller (`-M` needs systemd-machined). The main
model switch is `scripts/main-model-switch.py` (next section), which calls
`users` before its `mv` and `check` after its daemon-reload; any other script
that retires env files should do the same rather than re-implementing the scan.

## Main model switch

Switch the bridges' main Claude model with `scripts/main-model-switch.py`
(#2557), not with a node-local `apply.sh`. It finds every
`ccc-*-bridge.service.d/` holding a main drop-in — `z…-main-*.conf` with any
number of leading `z` — so a hande unit whose drop-in is the copy of the Matrix
one is switched together with Matrix. For the env file in
`/root/.config/ccc-main/` that the unit's **effective** main drop-in
references, it writes `<channel>-<slug>.env` with only `ANTHROPIC_MODEL`,
`CLAUDE_CODE_EFFORT_LEVEL` and `CCC_MODEL_LABEL` changed (0600). It then rewrites
**every** effective main drop-in that pointed at the old file to
`<same z prefix>-main-<slug>.conf`. Other drop-ins (`provider.conf`,
`*-model-parity.conf`, ...) are left alone.

**Which drop-in is "effective" (#3094).** systemd reads a unit's drop-ins in
file-name order and a later `EnvironmentFile` overrides an earlier one, so the
last env file that sets `ANTHROPIC_MODEL` decides the model. Switches done by
hand before this tool wrote drop-ins with a longer `z` run each time, and some
nodes still carry two main drop-ins: an old one that is read first and has no
effect, and the one that decides. The tool switches the one that decides and
keeps its `z` prefix. In the plan, every earlier file that also sets the model
is listed as `shadowed, no effect, left as is: <unit>: <drop-in> -> <env file>`
— it is never changed or removed, because it may carry other settings
(`UnsetEnvironment=`, keys only it sets). The tool refuses, with exit 2 and
nothing changed, when

- the model in effect does not come from a main drop-in (a later, differently
  named drop-in sets it) — a switched main drop-in would have no effect;
- the effective env file is outside `/root/.config/ccc-main/`;
- the new file name would sort *before* a shadowed drop-in of the same unit
  (`--slug` decides the name): pick another slug or remove that drop-in first.

After `daemon-reload` it re-reads the drop-ins and requires the new env file to
be the one in effect; if not, everything is rolled back (exit 1) before any
env file is retired or any unit restarted. Only `/etc/systemd/system` is read:
a drop-in under `/run` or `/usr/lib` is not seen. The script also updates `"model"` in
`~/.claude/settings.json` / `settings.local.json` when the key is there. In
`~/.telegram_bot`, `~/.ccc-matrix` and `~/.ccc-hande` `sessions.json` it updates
the per-chat `model` (and `effort`, if the chat pinned one) of claude-provider
chats on a `claude-*` model. The A2A worker model (`A2A_CLAUDE_MODEL`) is out of
scope.

Claude Code applies the `env` block of `~/.claude/settings.json` /
`settings.local.json` over its own environment when it starts, so an
`env.ANTHROPIC_MODEL` or `env.CLAUDE_CODE_EFFORT_LEVEL` there wins over what the
bridge passes, and `/proc/<pid>/environ` (read before that) does not show it.
The script refuses to plan (exit 2, nothing changed) when such a key differs
from the target and warns when it equals it (#3135). Remove the key; the bridge
env is the source.

1. Preview. This writes nothing and prints only paths plus the model id,
   effort and label being set, never env contents:

   ```bash
   python3 <checkout>/scripts/main-model-switch.py --model <id> --effort high \
     --label "<label>" --slug <e.g. fable51-high> --dry-run
   ```

2. Apply: run the same command without `--dry-run`. `env-file-guard.py check`
   must pass first; otherwise nothing is changed (exit 2). The script copies
   every file it touches to `~/.ccc-node/backups/main-<slug>-<node>-<ts>/files/`
   and lists them in `manifest.json`. Then it writes the new files and runs
   `daemon-reload`. An old env file moves to that dir's `retired/` only when
   `env-file-guard.py users <old>` exits 0; a file another unit still uses is
   kept and reported. If the final `check` fails, everything is rolled back and
   the script exits 1. A re-run on the same slug changes nothing.
3. Restart. The script does not restart by default. It prints
   `bridge-idle-gate.py --unit <u> && systemctl restart <u>` for each active
   unit whose live `ANTHROPIC_MODEL`, `CLAUDE_CODE_EFFORT_LEVEL` or
   `CCC_MODEL_LABEL` differs from the target, so an effort-only switch is
   restarted too (#3135). A restart is an owner-approved
   step. `--restart` does it for you: each unit waits for the idle gate (at most
   `--idle-timeout`, default 1800 s), is stopped, gets its own `sessions.json`
   re-applied while down, is started, and must show the target
   `ANTHROPIC_MODEL`, `CLAUDE_CODE_EFFORT_LEVEL` and `CCC_MODEL_LABEL` in
   `/proc/<MainPID>/environ`. A failure exits 1 and prints
   the rollback command; nothing is rolled back automatically. The script
   refuses to restart the unit it is running inside. From a bridge chat,
   detach it first, for example
   `systemd-run --unit=main-model-switch --collect python3 ... --restart`
   (see the `bridge-detached-self-restart` skill).
4. Roll back with
   `python3 <checkout>/scripts/main-model-switch.py --rollback <backup-dir>`.
   Every new drop-in also names this command in its header comment. It
   restores the recorded drop-ins, env files, settings and sessions, runs
   `daemon-reload` and `env-file-guard.py check`, and lists the units to
   restart.

A running bridge keeps its sessions in memory and writes them back on
shutdown, which can overwrite the per-chat update made before the restart.
`--restart` therefore runs stop → re-apply that unit's `sessions.json` → start
(the order the old node-local `apply.sh` used). After a manual
`systemctl restart`, re-run the same switch once (it is idempotent).

## Health evidence

Useful non-secret evidence is service state, PID, restart count, `health.json` state, recent redacted warning/error classes, source commit, and test output.

For an enabled dead-session wakeup loop, `bridge/start.sh --path <project>
--status` reports cumulative, count-only scan outcomes. The `skipped` fields
cover active, locked, quarantined, cooldown, attempts-cap, and autonomous-budget
gates; a budget-only scan is therefore visible even when no wakeup is triggered.
Legacy health snapshots without these additive counters remain readable. The
`CCC_USAGE_BUDGET_TOKENS_*` settings (fleet default 2,000,000 per provider per
KST day since 2026-09-02; `0` disables) cap only the provider's daily autonomous
input+output tokens: interactive turns remain metered in `usage-meter.json`, but
never consume that allowance or get rejected by it. The same holds for
continuation turns (#3319): they never ask the cap, so counting them only blocked
memory extraction. `/usage` lists them as `continuation`; `usage-meter.json`
keeps them in `continuation_days`, beside `days`, so that an older bridge can
still read the file. Piri is the exception since
2026-09-18: its fleet default is `0` (request-count metering saturated the shared
default), so piri autonomous spend is metered but uncapped unless a node sets a
finite value.

Codex long-thread visibility is intentionally bounded. The resume path keeps
using `excludeTurns` plus a one-turn `thread/turns/list` check when supported;
an older app-server is reported as `compatibility_fallback` after the existing
full-resume fallback. `health.json → codex_resume` and `--status` expose that
mode for the latest process observation across its audience runtimes (not
the current chat), an explicitly named `last-turn` item count (never a total thread count),
and `observed_result_json_bytes` as unknown: no transport size scalar is
available, and even one turn can contain large tool bodies, so diagnostics
do not serialize them to compute a byte count. Missing observations remain
unknown/not observed. Compaction does not shrink the full resume frame, and
rollout file size is not a resume-cost threshold; operators should not expect this
diagnostic to compact, rotate, reset, or scan a thread. Provider deployment,
compatibility rollout, and any future operational threshold remain explicit
follow-up decisions.

Empty normal completions (#775) are classified, not disguised as `(No response)` success: when the provider's terminal payload preserved the final answer the turn recovers it once (`requests.empty_completion_recovered` in `health.json`), otherwise the request ledger fails with cause `empty-completion` and the user gets a typed retry prompt (`requests.empty_completion_failed`). Warning logs carry the provider class name and user/chat ids only — never answer bodies.

External waits (#740): an agent's "I'll continue once CI finishes" is backed by a durable registry at `<bot_data_dir>/external-wait/waits.json` (owner-only, previous-good backup). The bridge monitor polls GitHub checks pinned to the registered exact head SHA, journals terminal transitions before waking, notifies the owning conversation, and resumes through a bridge-owned `external_event` turn (autonomous-metered). Operators inspect with `/waits` and cancel with `/cancelwait <wait_id>`; agents register via `python -m telegram_bot.core.external_wait_cli register` (see the `gh-ci-wait` skill). For the GitHub sources (checks, merge queue, Actions run) `--summary` is required (#3247): it is the step the resumed turn takes, and an empty one used to register `ok` and then end as `NOT continued — no next step was recorded`. `--no-resume 1` registers a wait that only announces its result; it is not listed as a dropped promise, and the status line of any wait whose resume was skipped reads `→ reply to continue` instead of `→ continuing`. Kill-switches: `CCC_EXTERNAL_WAIT_ENABLED=0`, `CCC_EXTERNAL_WAIT_RESUME=0`, `CCC_EXTERNAL_WAIT_RESUME_DAILY_CAP` (default 30 per UTC day; the count is in memory and restarts at 0 with the bridge). These switches are read from the process environment, then from the bridge `.env` layers (#2841); the same holds for the banner's `CCC_MODEL_LABEL` and the webhook nudge's enable/host/port/body-cap settings, while `CCC_WEBHOOK_NUDGE_SECRET` must still come from the process environment. Records and logs stay body-free — no prompts, tokens, or check logs.

Background work on the status line (#2605): the per-conversation ⏳ message (#2081) is no longer GitHub-only. Each Claude session's run-in-background Bash tasks are tracked body-free (#2291); after a turn's reply the route's message shows `⏳ Running in background · N background tasks (since HH:MM; resumes automatically when done)` and flips to `✅ background task finished → continuing` when the task's terminal frame arrives (the chat handler refreshes the line through the channel's syncer). Nothing is polled and nothing is resumed by the bridge — the harness continues the session itself. An agent may label one task with `external_wait_cli register --source local-task --task-id <harness id> --summary "…"`; the label is closed from the same frame, expires without a wake, and is marked `lost` when a restart drops the session.

Detached jobs (#2605 layer 3): a `systemd-run` transient unit launched by the `bridge-safe-detached-run` recipe is registered as `--source detached-job --unit <job> --log <path>` (automatically by `detached_jobs.py register` on bridge nodes inside a turn). Liveness is the system `<job>.service` unless the registration says otherwise (#2728): `--scope user` asks `systemctl --user` (passed on by `detached_jobs.py register --user`), and `--scheduled-at <when>` also accepts an armed `<job>.timer` as "not started yet", so a timer-launched job is not reported lost before it fires. `lost` is confirmed by a second probe 2 s later. The monitor reads the log's `EXIT=<n>` tail and `systemctl is-active` every ≤60 s — no GitHub — shows `⏳ Running detached · detached job <unit>` on the status message, and wakes the conversation with `[external_event: detached_job terminal=success|failure|lost unit=… log=… exit=…]` when the job ends; `lost` means no marker and no unit (no log, or 15 min quiet). Because the bridge drives the wake itself this is the one background path that survives a bridge restart.

Wake delivery retries (#2740): when a wait ends, the owner notice and the continuation are journaled as a *wake*. A notice that cannot be delivered (Telegram or network outage, Matrix room map not resolved yet) is retried with a growing delay — 5 s, 10 s, 20 s … capped at 15 min — for ten attempts, about 36 minutes in all; a bridge restart retries at once. Before, every attempt was made on consecutive 5 s ticks, so a one-minute outage used them all up. When the attempts run out the wake ends `failed` with `resumed=false` and `skip_reason=notify_failed`: it is a dropped promise like any other, listed by `external_wait_cli list`, shown at the next SessionStart under "⚠ 알림조차 전달되지 못한 약속", and closed with `external_wait_cli ack <wait_id>`. Before, nothing read that state and the record disappeared at retention. Detached-job waits record a `log_offset` when the log already holds an earlier run's `EXIT=` marker while the unit is running, and only accept a marker written after it.

Resume start and deadline poll (#2740): once the notice has landed, the wake is journaled `resuming` before the continuation turn runs. A bridge that restarts during that turn does not run it again: the new process closes the wake as a dropped promise with `skip_reason=resume_interrupted` (SessionStart, `external_wait_cli list`), because the notice already went out and the turn may have done part of the work — check what it got done, then `external_wait_cli ack <wait_id>`. A GitHub wait (PR checks, merge queue, Actions run) that reaches its deadline is read once more first; a terminal result ends it normally, anything else expires it.

Webhook nudge (#1222, off by default): the wait monitor's backoff caps at 300s, so a CI run finishing late in the window sits undetected for up to five minutes. `CCC_WEBHOOK_NUDGE_ENABLED=true` starts a loopback-bound listener (`CCC_WEBHOOK_NUDGE_HOST`/`_PORT`, default `127.0.0.1:8791`, path `/nudge`) that accepts HMAC-signed GitHub webhook deliveries (`workflow_run`, `check_suite`, `pull_request`) and pulls the matching waits' next poll forward to "now". The payload is treated strictly as an untrusted hint: terminal classification, exact-head validation, wake journaling, and resume budgets all remain in the polling monitor, so a forged delivery can at most trigger one early authenticated `gh` read and a lost delivery degrades to today's polling behavior. `CCC_WEBHOOK_NUDGE_SECRET` is required — enabling without it refuses to start the listener (fail-closed) while the bridge boots normally (keep the value in the node's env file, never in the repo). Public ingress from GitHub to the loopback listener (tunnel/reverse proxy) and registering the webhook on the repo are per-node operational decisions outside the bridge; payload bodies are parsed in memory and never persisted.

Coverage check (#1229 follow-up): the nudge hook is registered **per
repository**, so every new repository needs one more hook — a rule that
otherwise lives in memory (2026-10-02: 6 of 42 repositories had none, three
of them weeks old). `scripts/nudge-hook-coverage.sh --org <org> --url-pattern
<relay-url-substring>` lists each repository with its matching hook ids, skips
repositories without CI workflows, and exits `10` when a CI repository has no
hook; `--comment owner/repo#<issue>` posts a body-free summary to the tracker
only when gaps exist. It needs an admin-scoped `gh` session (hook listing is
admin-only), so run it where that session lives — the relay node — e.g. weekly
from cron with `GH_CONFIG_DIR` pointing at that session. It never creates
hooks; registration stays a separate, approved step.

## Turn spans (#2684)

Beside the per-turn cost ledger (`.telegram_bot/usage-cost-ledger.jsonl`), the
bridge appends one body-free `turn` span per terminal Claude result and one
`tool` span per completed tool call to `.telegram_bot/spans/YYYY-MM-DD.jsonl`
(`core/span_ledger.py`, `core/tool_spans.py`). The file is
named by the **UTC** day of the write; one line is one JSON object. Attribute
names follow the OpenTelemetry GenAI conventions so a later exporter needs no
rename; no collector, OTLP exporter or trace propagation is involved.
Adopted versions: `gen_ai.*` from `open-telemetry/semantic-conventions-genai`
v0.1.0 (the GenAI conventions left the core repository in core v1.42.0 with
the same names), `error.type` from core `semantic-conventions` v1.45.0 (stable).
`bridge/tests/test_span_semconv_contract.py` pins those name lists, so a new
`gen_ai.*` key or operation value outside them, or a retired name such as
`gen_ai.prompt`/`gen_ai.system`, fails CI (#3073).

| Key | Type | Meaning |
|---|---|---|
| `kind` | str | `turn` or `tool`; `model`, `a2a` are reserved |
| `status` | str | `ok`, `error` or `timeout` |
| `error.type` | str | Result subtype of an error turn (e.g. `error_max_turns`); `tool_error` for a tool result with `is_error` |
| `start_ts` | float | Epoch seconds. Turn: write time minus `duration_ms`. Tool: when the bridge saw the tool use |
| `duration_ms` | int | Turn: SDK `ResultMessage.duration_ms`. Tool: bridge-observed latency (monotonic, see below) |
| `gen_ai.operation.name` | str | `invoke_agent` for a turn, `execute_tool` for a tool call |
| `gen_ai.request.model` | str | Model with the most output in the turn's usage delta |
| `gen_ai.usage.input_tokens` | int | Per-turn input **including** cache read/creation (OTel semantics) |
| `gen_ai.usage.output_tokens` | int | Per-turn output tokens |
| `gen_ai.conversation.id` | str | `sha256("ccc-span:" + session_id)[:16]` — never the raw id |
| `gen_ai.tool.name` | str | Tool spans: the tool name only (`Read`, `Bash`, `mcp__server__tool`); must match `^[A-Za-z0-9_-]{1,128}$`, otherwise omitted |
| `ccc.tool.scope` | str | Tool spans: `main` (the turn's own call, incl. a `Task`) or `subagent` (a call the SDK forwarded with `parent_tool_use_id`) |
| `ccc.node` / `ccc.channel` | str | `CCC_NODE` (else short hostname) / `CCC_CHANNEL` |
| `ccc.turn_id` | str | Turn spans: SDK `ResultMessage.uuid`. Not on tool spans (unknown while the tool runs) |
| `ccc.skill` | str | Reserved |
| `ccc.outcome` | str | SDK result subtype (`success`, `error_during_execution`, …) |
| `ccc.cost_usd` | float | Per-turn cost delta, for cross-checking the cost ledger |
| `ccc.usage.cache_read_tokens` / `ccc.usage.cache_creation_tokens` | int | Cache share of `gen_ai.usage.input_tokens` (the cost ledger's `in` excludes it) |
| `ccc.progress.language_dropped` | int | Turn spans: progress notes withheld for not being in `CCC_CLAUDE_PROGRESS_LANGUAGE` (#3109). Present only when positive; the note itself is never recorded |

Guarantees: keys outside this table are dropped; strings must be
identifier-shaped (no whitespace), are capped at 128 characters and run through
`utils/redaction.py` (a match stores `[REDACTED_CREDENTIAL]`), so prompt, tool
and answer text cannot be recorded. Writes are a single `O_APPEND` `write()` of
one line (safe with a Telegram and a Matrix frontend on one project root),
files are `0600` in a `0700` directory, the day file is opened `O_NOFOLLOW`,
a symlinked spans directory is refused, and every failure is swallowed (debug
log only) — the turn path is never blocked. No fsync: spans are telemetry; a
crash can lose the last unflushed lines. Readers (`iter_spans`) skip corrupt
or torn lines.

Retention: at most once per UTC day per process, the first span write deletes
regular files named exactly `YYYY-MM-DD.jsonl` (a real date) that are at least
`CCC_SPAN_RETENTION_DAYS` days old (default `14`, range 1–366); other names,
directories and symlinks are never touched. Kill switch:
`CCC_SPAN_LEDGER_ENABLED=false` (default `true`); `CCC_USAGE_METER_ENABLED=false`
turns spans off together with the meter and the cost ledger.

**Danso turns.** A turn whose main provider is Danso writes the same `turn`
span from the worker's terminal event: model, duration, token counts (input
includes cached input) and outcome. Danso reports no price, so `ccc.cost_usd` is
absent and the turn is left out of the cost-ledger cross-check. A failed turn
carries its error code and no tokens. Danso tool calls are not recorded.

### Tool spans (#2684 slice 2)

Source: the SDK frame stream the bridge already observes
(`set_sdk_frame_observer`), not a `PostToolUse` hook — a hook process knows
neither the project's spans directory nor the conversation, and would need a
fleet `settings.json` change. `ToolSpanTracker` pairs each assistant
`ToolUseBlock` with the `ToolResultBlock` of the same `tool_use_id` in a later
user message; one span is written when the result arrives.

- **Body-free:** only the tool name is read from the use block and only
  `tool_use_id`/`is_error` from the result block. Tool input, output, file
  paths and command text are never read into the span; the raw call id is an
  in-memory pairing key only and is not stored. The allowlist sanitizer above
  still runs on every line.
- **Latency meaning:** `duration_ms` = monotonic time between the frame with
  the use and the frame with its result, as seen by the bridge. It includes
  SDK/CLI transport and any approval wait, not only the tool's own work.
- **Linking to the turn:** a tool span carries the same hashed
  `gen_ai.conversation.id` as its turn span (from `AssistantMessage.session_id`,
  else the last session seen for that conversation) but no `ccc.turn_id`; join
  by conversation id and `start_ts` within the turn's
  `[start_ts, start_ts + duration_ms]`.
- **Subagents:** the parent's `Task` use/result is one `main` span; nested
  calls the SDK forwards (with `parent_tool_use_id`) are their own `subagent`
  spans. Each call id is counted at most once (a re-seen use or a second result
  is ignored). A per-tool rollup that wants only top-level work filters on
  `ccc.tool.scope=main`.
- **Server-side tools** (`ServerToolUseBlock`: web search, advisor, …) are not
  tool spans: they run inside the API call and arrive in one message, so the
  observed latency would always be ~0.
- **Unmatched calls:** a terminal `ResultMessage` drops that conversation's
  unmatched top-level calls (the CLI gives every call a result before it ends a
  turn — interrupts get an `is_error` result — so this is an anomaly, not a
  timeout; nothing is written). Subagent calls survive it, since a background
  subagent can outlive the parent's result. When the bridge drops a session
  (`/new`, `/revert`, error recovery) all its pending calls are forgotten.
  Turns that end without a `ResultMessage` write no tool span for in-flight
  calls (later slice).
- **Bounds and cost:** at most 256 calls in flight per bridge process (oldest
  evicted); idle-evicted sessions' leftovers age out through that bound. One
  small `O_APPEND` line per completed call on the event loop, no fsync — a turn
  with hundreds of tool calls costs hundreds of tiny appends, negligible next to
  the tool calls themselves.
- **Scope:** Claude provider only (the frame-observer seam); autonomous
  between-turns turns are covered too. Codex/Piri/Danso: later slice.

### Daily span rollup (#2684 slice 3)

`scripts/spans-rollup.py` turns one **KST** day of spans (default: yesterday;
`--date YYYY-MM-DD`) into one per-node summary. Because files are named by UTC
day it reads the two UTC files the KST day overlaps and keeps spans with
`start_ts` inside `[00:00, 24:00) KST`.

- **Contents:** per tool — calls, errors (`status != ok`), error rate, p50/p95
  `duration_ms` (linear interpolation; `main` and `subagent` calls together,
  the scope split is in the totals); per model (turn spans) — turns,
  input/output/cache-read tokens, cost; turn `status` / `ccc.outcome` /
  `error.type` counts; `ccc.skill` counts when present; `kind=a2a` ok/failed
  and top-5 failure classes only when such spans exist.
- **Cost-ledger cross-check** against `.telegram_bot/usage-cost-ledger.jsonl`
  for the same window, on node totals: turns, input tokens, output tokens and
  cost, each with a discrepancy % (target < 5 %, `⚠` in the digest when
  exceeded). Both sides count priced turns only — spans with
  `ccc.cost_usd > 0`, ledger rows with `total_cost_usd > 0`. The ledger also
  holds zero-cost rows (a turn that added no spend, e.g. one that ended in
  `error_during_execution`, still gets a row once the session has model
  rows); they are left out of every ledger total and counted in
  `ledger_zero_cost_rows` (#2858). The ledger's `in` excludes cache
  tokens, so `ccc.usage.cache_*_tokens` are subtracted first. It is not per
  model: a turn span names one model, a ledger row lists every model of the
  turn.
- **Body-free:** every line goes through the checkout's
  `span_ledger.sanitize_span` before it is counted (loaded by path, so the
  cron's plain `python3` needs no bridge venv; if it cannot load, the run
  exits 4 and delivers nothing). Only aggregates and identifier-shaped
  allow-listed values reach the output; the cost ledger contributes numbers
  only (no model names, no session ids).
- **Delivery:** one `class: metrics/span-rollup` entry in
  `$CCC_STATE_DIR/wiki-candidates.md` (same human-gated queue as the weekly
  cost rollup), plus one owner-only push-spool record (`event=SpansRollup`,
  `tier=info`) that the fleet-alerts relay holds for its 09:00 KST
  「🔔 플릿 알림」 digest. The digest's first line ends with
  `· a2a N(실패 M)` when the day has `kind=a2a` spans (#2858), so the
  relay's first-line-plus-two view always shows them. The spool file name is recorded in the entry as
  `digest-spool:`. `--no-digest` queues only; `--dry-run` prints the entry
  and digest text and writes nothing (`--json` for the raw summary).
  Idempotent per `(date, node)` via `<!-- spans-rollup:DATE:NODE -->`.
- **Summary file (view input, #2858 item 4):** every non-dry-run run that
  computes a summary also saves it — exactly the `--dry-run --json` output —
  to `$CCC_STATE_DIR/spans-rollup/YYYY-MM-DD.json` (0600 in a 0700 dir,
  atomic, symlinked dir refused). Idle days are saved too (`"empty": true`)
  so a view can tell a quiet day from a missing one. Day files older than
  90 days (`SUMMARY_KEEP_DAYS`) are pruned; other names and symlinks are
  left alone. Best-effort: a write failure prints `summary file not written`
  on stderr and does not change the exit code. Delivery to the view host and
  rendering are separate steps.
- **Never fails on data:** missing spans dir, empty day, unreadable or
  corrupt lines → exit 0; an empty day prints `skipped: no-spans` and
  delivers nothing (read counters are in the summary).
- **Schedule:** opt-in line in the cost-ledger managed cron block,
  `scripts/install-cost-ledger-cron.sh --apply --spans` (03:41 KST,
  `CCC_SPANS_ROLLUP_CRON`); it reads the bridge project at the cron user's
  `$HOME`. Install it on bridge nodes only, after owner approval.

### Read-only span view on the hub (#2858 item 4)

One node (the hub) turns the nodes' daily summary files into static pages.
Nothing is installed on the other nodes and no raw span leaves a node.

- **Collect (`scripts/spans-view-collect.sh`):** for one KST day (default:
  yesterday) and the nodes named in `CCC_FLEET_NODES` (required — there is no
  built-in list) it runs `ssh <node> python3 - <day> < scripts/spans_view_probe.py`
  per node — the same stdin-probe shape as `fleet-matrix-watch.sh`, with
  `scripts/lib/fleet-ssh-reuse.sh` when a sweep already holds a connection.
  The probe finds the state folder from the node's rollup cron line (also a
  service account's crontab when run as root), opens that day's
  `spans-rollup/YYYY-MM-DD.json` and prints it on one line. It writes nothing.
  A crontab's directory is used only when its `spans-rollup` folder belongs
  to that crontab's owner. One retry when an attempt fails or answers
  nothing; the last attempt's exit decides: `255` → `UNREACHABLE`, `124` →
  `UNVERIFIED`, with or without partial output. The hub's own node
  (`CCC_FLEET_SELF`) is read without ssh.
- **Check and render (`scripts/spans-view.py build`):** each answer is capped
  (2 MiB staged; the node caps its file at 256 KiB), must carry schema
  `ccc.spans-rollup.v1` and the requested day, and is copied field by field
  into a bounded record — unknown keys dropped, a known key of the wrong type
  rejects the answer. Records live in `$CCC_STATE_DIR/spans-view/data/<day>/`
  (0700/0600). Pages go to `--out-dir`: `YYYY-MM-DD.html` (a summary table and
  one section per node) and `index.html` (node × day for the last 30 days).
  They are built by the fleet-html-report builder: no script, every value
  escaped, links only to same-folder `*.html` names.
- **A node that did not answer is shown as 「미수집」** with the reason (no
  file, schema mismatch, size cap, `UNREACHABLE`, `UNVERIFIED`); an idle day
  is shown as 「활동 없음」. Missing nodes do not fail the run, and a failed
  re-run never replaces a record an earlier run collected.
- **Files:** pages 0644 in a 0755 folder. The folder is opened once and used
  only through that descriptor (temp name with `O_EXCL`, then rename), so a
  different local account that owns the web root cannot redirect a write or
  a delete by swapping the folder. It must be a real directory owned by the
  running user or by its parent's owner, not group/other-writable, and its
  parent path may hold no symlink; the parent is never created. The 90 most
  recent days of pages and records are kept (`--keep-days`), counted back
  from yesterday (KST); other names in the folder are left alone.
- **Rebuild / backfill:** `spans-view.py build --out-dir DIR --date DAY`
  without `--staging` rebuilds from kept records; `spans-view-collect.sh
  --out-dir DIR --date DAY` collects a past day (nodes keep 90 days). `DAY`
  may not be later than yesterday or outside the retention window, and
  rebuilding an old day never prunes newer pages or shifts the index.
- **Schedule:** `scripts/install-spans-view-timer.sh --out-dir DIR --nodes
  "…" [--self NODE]` prints the systemd service + timer (04:30 Asia/Seoul,
  `Persistent=true`, 900 s cap, `ProtectSystem=strict` with write access to
  the state folder and the out-dir's parent only); `--apply` installs,
  `--uninstall --apply` removes the units and keeps the pages. Hub only, after owner approval. A
  node whose checkout predates the summary file shows 「미수집 — 집계 폴더
  없음」 until its first rollup after updating.
- **Who can read the pages** is decided by where `--out-dir` is served, not
  by these scripts: check that folder's access policy before installing.

### Weekly fleet span summary on the Wiki (#2899)

The hub folds the daily view records into one section per week on a Family
Wiki page so agents on any node can read fleet trends (`wiki-agent find`).

- **Input:** only the records the daily view keeps
  (`$CCC_STATE_DIR/spans-view/data/<day>/<node>.json`, `_status.json`); no
  node is contacted. A day the hub did not collect shows as `no-run`, a node
  missing from that day's status as `no-result`, otherwise the collector's
  detail code (`no-folder`, `ssh-255`, …); a record that fails the shape check
  counts as `record-invalid`.
- **Section** (`scripts/spans-weekly.py`, previous Monday–Sunday KST by
  default, `--week YYYY-Www` for another one within the kept 12 weeks):
  per-node table (days n/7, turns, tool calls, tool error rate, cost USD,
  largest daily cost-ledger difference, a2a ok/failed when present), a fleet
  total, the top 5 tools by errors (largest daily p95), big changes against
  the week before (tool error rate +2 %p, turns per collected day ≤0.5× or
  ≥2× — provisional; `--error-rate-pp`, `--turns-low`, `--turns-high` or
  `CCC_SPANS_WEEKLY_ERROR_PP` / `_TURNS_LOW` / `_TURNS_HIGH`) and the gaps
  per node. No collected day at all → one 「수집 없음」 line. Output is the
  same for the same records (no timestamps). Tool names keep only
  `A-Z a-z 0-9 . _ : / @ + -` (others become `?`, 60 chars max) and sit in
  code spans; a section is capped at 24 KiB.
- **Page:** `pages/services/span-rollup.md` (`--page`). Each section starts
  with `<!-- span-weekly:YYYY-Www -->`; a week already on the page or in its
  yearly archive is skipped, and nothing is submitted when every week is
  present. Newest 12 weeks, newest first, with one `에이전트 다이제스트`
  line for the newest week at the top; older sections move to
  `span-rollup-archive-<ISO year>.md`. New pages get the next `[DOC-N]` from
  the worktree (the work-board rule). A page that exists without that
  header, a symlinked target, or a dirty worktree stops the run unchanged.
- **Submit:** `wiki-agent write-path` → write → `wiki-agent pr` (existing
  gate). `--catch-up N` (default 1) also adds up to N earlier weeks still
  missing, so a failed PR is retried on the next week's run. `--dry-run`
  prints the target week's Markdown and opens no worktree.
- **Schedule:** `scripts/install-spans-weekly-timer.sh --nodes "…"` prints
  the service + timer (Monday 05:00 Asia/Seoul, after the 04:30 view and
  before the 05:30 work board that shares the wiki-agent worktree;
  `Persistent=true`, 1500 s cap, failure notice through `detached_jobs.py`
  when present); `--apply` installs, `--uninstall --apply` removes the units
  and keeps the page. Hub only, after owner approval.

### Weekly fleet awards (#3125)

A light-hearted read of the same week, delivered inside the 09:00 KST
fleet-alerts digest (owner decision on #3125 — no separate message).

- **Input:** the same hub records as the weekly section; no node is
  contacted. Only nodes with ≥5 collected days compete; ties share an award
  (max three names); there is no last-place award.
- **Awards** (`scripts/spans-awards.py`, provisional thresholds): 🏃 most
  turns · 🎯 lowest tool error rate (≥300 calls) · 🪙 lowest cost per turn
  (≥50 turns) · 💸 highest cost per turn with its share of fleet cost and a
  「모델·캐시 확인」 hint · 🤝 most a2a ok spans · 📈/😴 turns per collected
  day vs the week before at the weekly big-change thresholds · 🔧 largest
  tool-error-rate drop · 🐛 the tool with the highest fleet-wide error rate
  (≥3 calls).
- **Shape:** the digest shows an item's first line (120 bytes) and two detail
  lines (100 bytes each), so awards are packed in priority order into lines
  of that size; later lines stay in the stored alert. No wording that the
  digest treats as an attention line (`실패 <n>`, `FAILED` …).
- **Delivery:** default is a dry run that prints the text. `--apply` writes
  one owner-only `tier=info` push-spool record (`event=FleetAwards`, dedup
  `FleetAwards:<YYYY-Www>`) and a `<state>/spans-awards/sent-<week>` marker,
  so a rerun of the same week is skipped (`--force` writes again).
- **Schedule:** `scripts/install-spans-awards-timer.sh --nodes "…"` prints
  the service + timer (Monday 05:40 Asia/Seoul — after the 04:30 view and the
  05:00 weekly section, well before the 09:00 digest; `Persistent=true`, the
  sent marker keeps a catch-up run from sending a week twice, 300 s cap).
  The unit has no network (`PrivateNetwork=true`) and a read-only system
  except the state folder (`ProtectSystem=strict`, `ReadWritePaths`). A
  successful run adds no extra line — the awards are the result; a failed
  run is sent at once as a notice through `detached_jobs.py` when present.
  `--apply` installs, `--uninstall --apply` removes the units and keeps the
  sent markers. Hub only, after owner approval.

## Group rows still holding a DM session (#2075)

Before #2092, a group/room row in `sessions.json` could end up holding the
sender's DM session id: the first-use seed copies the legacy unscoped
`<uid>` row into a new scoped row, and the old external-wait/continuation
runners resumed the DM session on the room's stream, which the next room turn
then saved. #2092 fixed the lookups, not the rows already written, so such a
room keeps resuming a DM-derived session. `ccc-doctor` reports the count as
the `session scope rows` warning (counts only, read-only).

Detection is store-only and independent of `CCC_TELEGRAM_SESSION_SCOPE`: a
room row (`<uid>:<chat>` or `0:<chat>`) is flagged when its `session_id` is
also held by a DM/legacy `<uid>` row (`dm-session`) or by another room
(`cross-room-session`). Two scope keys of the same room are not flagged; the
`0:0` shared-all row is ignored. Once the DM row has moved on to a new
session the store keeps no trace — the #2074 sidecar `ambiguous` count is the
remaining signal for those.

```bash
python3 scripts/ccc_session_scope_audit.py            # dry-run: counts + row keys
# stop the bridge that owns the store first (both frontends if both are flagged)
python3 scripts/ccc_session_scope_audit.py --apply    # backup, then clear
```

Default stores are `$BOT_DATA_DIR/sessions.json`, `~/.telegram_bot/sessions.json`
and `~/.ccc-matrix/sessions.json`; pass `--store PATH` (repeatable) otherwise.
`--apply` gives each flagged room row exactly what `/new` persists
(`session_id: null`, `new_session: true`) and keeps its other fields; the row
is not deleted, because an empty row would be re-seeded from the DM row on the
next turn. DM rows are never modified. It refuses while the bridge owning the
store is running (`bot.pid`) and while a pending external wait or continuation
in a flagged room is still bound to a flagged session id (its runner would fall
back to that registered id; let it finish or cancel it), and it copies the audited bytes to
`sessions.json.bak-2075-<utc>` (0600) before an atomic write. A second run is a
no-op. Roll back by restoring that backup with the bridge stopped. The room's
next turn starts a fresh session; the DM-derived transcript is not distilled
under the room's audience.
