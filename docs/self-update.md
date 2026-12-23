# Self-update (pre-approved node maintenance)

A fleet node must be able to pick up ccc-node updates and restart its own
services. Direct service control (`restart`/`start`/`reload`/`stop`/`kill`) of
worker units is autonomous behavioral policy on a fleet node; broker/Gateway
units need fresh approval ([`service-control.md`](service-control.md)).
This script is still the **pre-approved, audited way to do it as one
atomic step** — pull → `setup.sh` → restart the operator-allowlisted set with
fail-closed preconditions and rollback — which an agent may invoke as a whole
rather than composing the steps ad hoc.

## The procedure

`~/.claude/hooks/ccc-self-update.sh run` (installed by setup.sh):

1. lock; resolve the repo (`CCC_SELF_UPDATE_REPO` > `~/.claude/self-update.repo`
   > script location > `~/ccc-node`). See *Lock contract* below.
2. fail-closed preconditions: clean working tree, on the expected branch
   (`CCC_SELF_UPDATE_BRANCH`, default `main`); Claude/Hermes/state/repository
   paths must be absolute, normalized, non-root, non-overlapping, and free of
   symlink components; managed artifacts must not be symlinks or hardlinks.
   A wrong-branch stall self-recovers only when the stray branch is fully
   pushed (origin has it at the exact local SHA) and the tree is clean —
   switching back then cannot lose anything (#1328; opt out with
   `CCC_SELF_UPDATE_AUTO_RECOVER=0`). Every other wrong-branch shape stays
   fail-closed and notifies. The checkout's `.git` must be owned by the uid
   running the tick (`abort reason=owner-mismatch`, #1426): on a dual-domain
   host such as gongmyoung (root ssh, runtime user owns `/opt/ccc-node`) a
   root-context run would fast-forward the repo as root and deploy hooks into
   the wrong home. Run the tick as the owner (`sudo -u <owner>` with the user
   bus env) or set `CCC_SELF_UPDATE_ALLOW_OWNER_MISMATCH=1` for a deliberately
   shared checkout; `setup.sh` applies the same guard
   (`CCC_SETUP_ALLOW_OWNER_MISMATCH=1`). That opt-out only covers the harness
   install into the running account's home: the bridge systemd unit reconcile
   and the `.git/hooks` guard install belong to the checkout owner and are
   skipped with a note unless
   `CCC_SETUP_ALLOW_OWNER_MISMATCH_SHARED_SIDE_EFFECTS=1` (#2323).
   "The user bus env" is two variables, `XDG_RUNTIME_DIR=/run/user/<uid>` and
   `DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/<uid>/bus`, and they go on the
   command itself (`sudo -u <owner> env XDG_RUNTIME_DIR=… DBUS_SESSION_BUS_ADDRESS=… <command>`):
   sudo's `env_reset` drops values exported in the calling shell, and
   `systemctl --user` then cannot reach the owner's bus. If `/run/user/<uid>`
   does not exist, the owner has no user manager running;
   `loginctl enable-linger <owner>` starts one at boot, and that is a node
   configuration change that needs owner approval. Do not `chown -R` the
   checkout to get past the guard — the guard exists because the owner, not
   the caller, must run it
3. `git fetch` + `merge --ff-only` (never rewrites local history; diverged →
   abort)
4. if HEAD changed (or `run --force`): snapshot the managed Claude artifacts
   and the three install manifests that describe them
   (`state/repo-{skills,commands,output-styles}.manifest`, #2742 — without
   them a rollback restored the old skills but kept the new release's
   manifest, and the next run kept the old skills as "node-modified"), then
   let `./setup.sh` redeploy the harness; a setup failure verifies rollback of both the
   repository SHA and installed artifacts before reporting success
5. if any `~/.claude/state/install-*.json` record's generation stamp drifted
   against the current checkout: snapshot crontab, replay the recorded argv
   (the resolved `--apply --schedule …` the installer materialized), verify
   the new stamp. On failure the crontab is restored and the run exits 12.
   Kill-switch: operator-owned `~/.claude/self-update.no-reapply`, or
   `CCC_SELF_UPDATE_REAPPLY=0`. Re-apply runs only when HEAD changed (or
   `--force`) — an up-to-date tick cannot have installer-content drift.
5b. refresh installed A2A handler copies (#2357).
   `scripts/install-a2a-review-handler.sh` *copies* the skills-intake
   dispatcher and handlers (the names come from its `--list`) to
   `/usr/local/sbin`, or to `~/a2a-broker-worker` on Termux / non-root nodes.
   `setup.sh` never touches those copies, so they used to drift for weeks
   behind a current checkout. On a changed (or `--force`) tick **and on every
   settled up-to-date tick** (#1460, see below), each of the two
   destinations that **already holds at least one copy** is compared with
   the checkout's `scripts/`; when a file differs or is missing the installer
   runs with `--dest <that dir>` (old copies backed up as `*.bak-<ts>`) and
   every file is verified afterwards. A destination with no copies is never
   installed fresh, and a current one is not rewritten (no new backup), so
   the step is idempotent. A destination this account cannot write (a
   non-root tick with root-owned `/usr/local/sbin`) is skipped with a single
   `a2a-handlers skip dest=… reason=not-writable` log line — no notification,
   no failure; `ccc-doctor` keeps reporting that drift and names the owning
   account. It is advisory: a failure (installer error, unverified result) is
   logged
   (`a2a-handlers reinstall failed dest=… rc=…`), printed as a warning and
   notified, but rolls nothing back and does not change the exit code. It
   restarts nothing — the worker spawns `WORKER_HANDLER_COMMAND` as a new
   process per task, so the next task runs the new files, and `install`
   replaces the inode so a task already running keeps its old copy. Opt out
   with `CCC_SELF_UPDATE_A2A_HANDLERS=0`. `ccc-doctor` reports the same drift
   as an `a2a-handlers` row (docs/doctor.md).

   *Why up-to-date ticks too (#1460).* The tick that first pulls a commit runs
   the **previously installed** copy of this script, so the tick that first
   pulled #2357 had no refresh step, and every later tick was up-to-date — two
   fleet nodes kept drifted handler copies behind a current checkout until main
   changed again. The up-to-date step is cheap: it only `cmp`s existing copies
   and reinstalls on drift alone (same rules: never fresh-installs, no restart,
   opt-out honored, not-writable dest is one skip log line). It runs on the
   up-to-date exits that represent a settled tick: `done result=up-to-date`
   (with or without a healthy runtime probe), a successful #971 recovery
   restart, and a reconciled pending activation. It does **not** run on
   refusing or deferred ticks (pending-activation unsafe/incomplete or
   interrupted, failed recovery restart, worktree gate, wrong branch, dirty
   tree, lock/busy deferral). Log lines are the same as on a changed tick and
   carry a trailing `tick=changed|up-to-date` field. A failure is notified
   once per checkout SHA (dedup key `a2a-handlers-fail-<sha>`, remembered in
   `~/.claude/state/self-update.a2a-handlers-notified` so twice-daily
   up-to-date ticks log `a2a-handlers notify=suppressed reason=already-notified`
   instead of re-paging); a clean pass clears the marker.
5c. warn when the Termux-native A2A worker serves older code than installed
   (#2791). That worker (`a2a-termux-native-worker.sh supervise` +
   `~/a2a-broker-worker/dist/worker.js`) is no systemd unit, so step 6 and the
   #2138 worker gate never reach it. On the same ticks as 5b (changed and
   settled up-to-date), `scripts/lib/a2a-native-worker-stale.sh` compares each
   such process's start time with the mtime of the file it actually runs and
   logs `native-worker-stale kind=<supervise|worker> pids=… started=…
   installed=<UTC|missing> file=… tick=… action=none (#2791)` when the file is
   newer or gone. **Log-only**: no restart, no notification, no exit-code
   change. Default `auto` checks only on Termux; force with
   `CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK=1`, disable with `0`. The
   5-minute `a2a-termux-native-worker-health.sh` cron reports the same state
   (docs/a2a-claude-worker.md). A stale `worker.js` is never restarted here —
   that belongs to the deploy side (`scripts/a2a-termux-native-worker-deploy.sh`).
   For the supervise loop, "the file it runs" also covers the
   `lib/a2a-supervisor-identity.sh` it sourced at start-up: a changed lib alone
   makes the loop stale, and the line then names it as `changed=<lib>` before
   `file=<script>` (owner decision 2026-11-27).
   Opt-in per node: with `CCC_SELF_UPDATE_NATIVE_SUPERVISOR_RESTART=1`, or the
   operator-owned file `~/.claude/self-update.native-supervisor-restart`
   (exists → on; the env var, when set, wins — `0` keeps the node off despite
   the file, the same precedence as `self-update.notify`), a stale
   supervise loop running this checkout's own script is restarted through
   `a2a-termux-native-worker.sh restart-supervisor --if-idle` (line
   `action=restart-supervisor`, then `native-supervisor-restart result=<ok|deferred-busy|deferred-unknown|failed> rc=…`).
   A busy worker defers to the next tick; the tick never fails.
6. restarts each service listed in the operator allowlist, verifies it is
   active again, and then watches it for a stability window (#2742,
   `CCC_SELF_UPDATE_RESTART_STABLE_SECONDS`, default 15 s per service). One
   `is-active` right after `restart` only proves the unit forked: a
   `Type=simple`, `Restart=always` bridge that dies two seconds into start-up
   is "active" at that instant, so the run used to clear the pending record
   and announce completion while systemd looped `activating (auto-restart)`.
   During the window the unit must stay active and systemd must not have
   started it again (`NRestarts` and `ActiveEnterTimestampMonotonic`
   unchanged; a property systemd does not report is skipped). A unit that
   fails the window is a restart failure — exit 7, pending-activation record
   and recovery snapshot kept, the audit entry carries `"unstable":true` and
   the notice says how it fell over — and it is not restarted a second time,
   except once after the automatic bridge venv rollback when this activation's
   prepare switched the venv and no bridge frontend came back (#3185, see
   "Automatic venv rollback after a failed restart")
7. appends a JSONL audit record (`~/.claude/state/self-update.log`) and queues
   an owner Telegram notification via the push spool (token never touched;
   delivery needs the bridge `CCC_PUSH_ENABLED=true` opt-in)

The installed-SHA marker (`~/.claude/state/self-update.installed-sha`)
records the generation committed by setup and the bridge runtime-config
preflight. A rejected preflight preserves the previous marker, including its
absence, while the existing rollback restores source and managed artifacts.
This keeps a later manual checkout fast-forward from hiding a required
redeployment when an earlier installed marker exists. A successful preflight
commits the new marker before installer reapply and service restart: failure
in those later phases does not mean setup was rolled back. The marker does
not attest runtime health or the bridge venv. A missing marker on an otherwise
up-to-date, unforced first tick still adopts HEAD under the existing bootstrap
policy. Per-file doctor checks remain necessary for that case. Forced first
deployments commit only after setup and preflight. Degraded rollback
continues to require inspection of its audit and retained recovery snapshot.

### Bridge preflight before restarts

Two checks run after `setup.sh` and before any allowlisted unit is restarted.
Either one failing rolls the checkout and installed artifacts back to the
previous SHA, restarts nothing, and exits 6 (`bridge-config-preflight-failed-rolled-back`).

1. **Named rules** (`bridge/runtime_config_check.py`, standard library only) —
   the timeout order and the web-MCP pairing rule (#3110: an enabled
   `CCC_BRIDGE_WEB_MCP_MODE` needs its Firecrawl key, and `searxng-firecrawl`
   an HTTPS SearXNG URL). Runs once per update when `ccc-telegram-bridge`,
   `ccc-hande-bridge` or `ccc-matrix-bridge` is allowlisted. It reads the
   project and package `.env` files and needs neither systemd nor the bridge
   venv, so it also covers Termux nodes.
2. **Full settings load** (`bridge/settings_load_check.py`, #3015) — for every
   allowlisted `ccc-*-bridge` unit, system or user scope, runs the bridge's own
   settings load with the environment systemd would give that unit. The first
   check knows the rules written into it; the bridge validates every setting
   when it starts, so any other rejected line passes check 1 and would
   crash-loop the frontend after the restart. Only a rejection (checker exit 1) stops the update. A
   unit that cannot be inspected, a missing bridge venv, a timeout (60 s) or a
   fault in the checker is logged and the update carries on — a broken check
   is not evidence about the node's settings. The owner notice names the unit
   and the settings involved (names only).

Log lines: `bridge-settings-load unit=<unit> scope=<scope> result=ok|skipped|invalid|check-error`.
`CCC_SELF_UPDATE_BRIDGE_SETTINGS_CHECK=0` turns the second check off;
`CCC_SELF_UPDATE_BRIDGE_PYTHON` overrides its interpreter
(default `<repo>/bridge/venv/bin/python`).

A rollback does not repair the settings. The running bridge keeps the values
it loaded at its last start, and every later update is rolled back the same
way until the settings are fixed — check them with the command in
`docs/bridge-ops.md` ("After editing bridge settings"). Not covered: on nodes
without systemd check 2 reports `skipped`, so only the rules in check 1 apply
there; restarts that do not come from self-update pass neither check.

### Reconciled-generation gate (opt-in)

`CCC_SELF_UPDATE_REQUIRE_MARKER_MATCH=1` refuses a missing or mismatched
installed-SHA marker with exit 4 before the normal fetch/merge, even with
`run --force`. Default behavior is unchanged. This check follows the existing
idle gate and branch recovery; it is not a read-only inspection guarantee.
Reconcile source and installed artifacts using a verified deployment before
retrying; merely rewriting the marker does not reconcile an installation.
This option does not authorize root execution, bypass ownership guards, or
provide an atomic request-drain/restart handoff.

Rollback always restores the **actual pre-run checkout SHA** and the actual
pre-run managed artifact snapshot. A lagging marker triggers redeployment
under the default policy, but must never select a historical source rollback
target. Source and artifact generations may already differ before the run;
restoring that snapshot does not assert they match or restore a bridge venv.

`ccc-self-update.sh status` is the read-only inspection mode.

## Why this preserves "separation of approval from execution"

- The **procedure** is approved once, by humans, in PR review — not by chat
  pressure at 2am. An agent can trigger the whole audited pipeline but cannot
  compose its steps differently.
- The **blast radius** is bounded by `~/.claude/self-update.services` (one
  `[user:|system:]unit` per line, `#` comments; omitted scope means `system`).
  This file is operator-owned — the agent
  must not edit it — so only the operator decides which units the procedure may
  ever restart.
- Direct `systemctl restart|start|reload|stop|kill` of worker units is
  autonomous behavioral policy — a node manages its own service lifecycle
  so it can update and recover unattended. Broker/Gateway units need fresh
  approval; listing one in the operator-owned allowlist above is the operator's
  approval for this procedure only. This bundled procedure remains the
  audited way to do "update **and** restart the allowlisted set" atomically.

## Operator setup (once per node)

```bash
# after git pull && ./setup.sh — write the allowlist YOURSELF (agents cannot):
cat > ~/.claude/self-update.services <<'EOF'
system:hermes-broker
system:a2a-worker
user:ccc-telegram-bridge.service
EOF
```

From then on, "이 노드 업데이트하고 재시작해줘" over Telegram (or an agent-cron /
A2A fleet rollout) resolves to the guarded, audited
`~/.claude/hooks/ccc-self-update.sh run` — no `CCC_ALLOW_GATED` needed and no
per-restart approval friction.

## Lock contract

The lock is the **directory** `$STATE_DIR/self-update.lock` (default
`~/.claude/state/self-update.lock`), taken with `mkdir` and released with
`rmdir`. A directory older than 30 minutes is treated as stale and replaced.

**Lock lease (#2742).** "Older than 30 minutes" is measured from the
directory's mtime, and nothing used to refresh it — while a `prepare-cmd` may
run for up to two hours. The next tick could therefore take the lock of a run
that was still alive. The holder now moves the mtime to *now + the step's
budget* before a bounded long step (the prepare command; the external restart
command plus its health wait; capped at 7200 s), back to *now* when the step
ends, and refreshes it at stage boundaries. A future mtime is simply "not
older than 30 minutes" until 30 minutes after it has passed, so a run that
dies mid-step is still recovered — 30 minutes after its lease ends. An
external script that follows the `mkdir`/`rmdir` contract needs no change.

An external script that wants to serialize with the updater must follow the
same contract — `mkdir` the directory before its work and `rmdir` it after.
**Never create a file at that path.** Opening it with `O_CREAT` + `flock`
leaves a regular file behind, and before #1945 every later `mkdir` failed
forever: on 2026-09-22 an ad-hoc repair script did exactly that and silently
stalled self-update on 11 fleet nodes (no log line, `status` said `free`).

Since #1945 the updater recovers from that shape instead of stalling:

- a regular file at the lock path is a *foreign* lock. If `flock(1)` is
  available and a non-blocking `flock` on it succeeds (nobody holds it), the
  file is stale: the run logs `lock foreign-file stale; removing mtime=… size=…`,
  removes it and takes the directory lock. If someone holds it (or the probe
  errors) the run aborts, fail-closed. Without `flock(1)` the 30-minute mtime
  rule applies (`CCC_SELF_UPDATE_FLOCK` overrides the binary).
- a symlink or any other file type is never removed (`kind=other`).
- every `lock held` abort (exit 3) now writes
  `abort reason=lock-held kind=<dir|foreign-file|other|absent>` to
  `self-update.log`, so a stalled node is visible in the log.
- `status` reports `HELD`, `FOREIGN-FILE (held by another process)`,
  `FOREIGN-FILE (stale; next run removes it)`, `BLOCKED (…)` or `free`.

## External bridge restart and health commands

For a Termux daemon, the operator-owned `~/.claude/self-update.restart-cmd`
can invoke `bash "$HOME/ccc-node/bridge/start.sh" --path "$HOME" --restart -d`.
Use the actual bridge status in `~/.claude/self-update.health-cmd`:

```bash
bash "$HOME/ccc-node/bridge/start.sh" --path "$HOME" --status 2>/dev/null | grep -Fq "Bot status: available"
```

Avoid `pgrep -f telegram_bot`: it can match the health-check shell or a
launcher while the bot is dead. `unavailable` must not match `available`.
A restart's nonzero exit is always reported as failure, even if the health
command succeeds. After a successful restart, a configured health command
must also pass. Failure retains the recovery snapshot and notification;
a later healthy tick can confirm recovery without erasing the failed attempt.

## Bridge dependencies on systemd nodes (#3069)

A systemd bridge unit starts `<checkout>/bridge/venv/bin/python -m telegram_bot`
directly. Dependencies are synced only by `bridge/start.sh`, which such a unit
never runs, and a self-update tick fast-forwards the checkout and restarts the
services without a package step. A changed `bridge/requirements.lock.txt`
therefore did **not** reach the venv: on 2026-12-08 nine of ten server nodes
still ran the packages installed on 2026-10-12 while CI tested the current lock.

`scripts/bridge-venv-generation.sh` closes that gap as the node's `prepare-cmd`
(runs after `setup.sh`, before any restart; a failure skips the restart and the
previous environment keeps serving — exit 15):

```bash
printf 'exec bash %s/scripts/bridge-venv-generation.sh\n' "<checkout>" \
  > ~/.claude/self-update.prepare-cmd
```

- It builds `bridge/venvs/<key>` **next to** the serving venv as a **copy of
  it** (`cp -a`, entry-point shebangs rewritten to the copy), runs the same
  hash-locked sync `start.sh` does (`dependency_bootstrap.py`, always locked)
  on the copy, verifies it, and only then turns `bridge/venv` into a symlink to
  the new generation. Unit files keep their `ExecStart` path. The key is the
  sha256 of `requirements.txt`, `requirements.lock.txt`, `pyproject.toml` and
  the base Python minor version, so a tick whose lock did not change returns in
  well under a second.
- Why a copy and not a fresh venv: a bridge venv holds far more than the lock
  names — the Matrix extra (`matrix-nio`, `aiohttp`, `python-olm`) where that
  frontend runs, and whatever agents installed for their work (2026-12-08: 37
  to 63 distributions outside the 41 locked ones). A venv built from the lock
  alone would drop them and break the Matrix bridge without failing the smoke.
- Verification before the switch: no distribution of the serving venv is
  missing in the new one, `pip check` reports no conflict the serving venv did
  not already have, and the bridge package imports.
- A failed or interrupted install never touches the serving venv.
- The first run moves the real `bridge/venv` directory to
  `bridge/venvs/legacy-<date>`; the previous target is recorded in
  `bridge/venv.prev`. Current + previous are kept, older generations pruned
  (one venv is about 0.5 GB).
- `--status` prints the wanted key, the serving generation and the previous
  one. `--rollback` points `bridge/venv` back at `venv.prev`; restart the
  bridge afterwards. Self-update does this by itself when the restart that
  follows a switch fails — see the next section (#3185).
- Termux nodes are refused: they run prepared generations
  (`scripts/termux-prepare-generation.sh`).

### Automatic venv rollback after a failed restart (#3185)

A generation that passed the checks above can still fail at the real start
or the health check. Self-update then points `bridge/venv` back once and
restarts again, under these conditions:

- **Only when this activation's prepare moved `bridge/venv`.** Self-update
  reads the state of `bridge/venv` (symlink target, in-place directory, or
  missing) before and after the prepare command. A failed restart on a tick
  whose prepare left the venv alone (lock unchanged, no prepare-cmd) is not a
  venv problem and nothing is touched or reported. A restart that the
  pre-restart recheck deferred (#2667) belongs to the same activation: the
  switch is kept in `~/.claude/state/self-update.venv-switch` (keyed by the
  target commit) for the tick that resumes it, and only that tick uses it.
- **Only when no bridge frontend serves on the new generation.** If an
  allowlisted `ccc-telegram-bridge`, `ccc-matrix-bridge` or `ccc-hande-bridge`
  unit came back, the venv stays where it is (`reason=frontend-serving`):
  moving the shared venv under a working bridge could break it. Failures of
  non-bridge units alone do not move it either (`reason=no-bridge-failed`). On
  the external restart path it is skipped when the restart outcome says a
  bridge is still `available` (`reason=bridge-available`). This is the same
  "nothing left serving" rule as the Termux pointer rollback (#2935 B).
- **Order with the pointer rollback (#2935 B): pointer first.** The pointer
  rollback runs inside the restart command (`termux-restart-frontends.sh`),
  before self-update gets the result back, and it replaces the whole prepared
  generation — code and its own venv. When the outcome reports
  `pointer-rollback-ok` or `pointer-rollback-failed`, the venv is left alone
  (`reason=pointer-rollback`): one rollback per tick, so the two never compound.
  The two do not meet on one node today — the generation script refuses
  Termux, and systemd nodes have no `bridge-current` pointer — so this is a
  guard, not a common path.
- **What happens:** `bridge-venv-generation.sh --rollback` points `bridge/venv`
  at `venv.prev` (the generation the prepare switched away from; on the first
  switch the moved `venvs/legacy-*` directory). The result must be exactly that
  target. Then the units that failed are restarted **once** more (on the
  external path the restart command runs once more). The failed generation stays
  on disk as the new `venv.prev`.
- **Result:** the log gets `recovery=venv-rollback-ok`, `venv-rollback-failed
  reason=repoint|restart` or `venv-rollback-skipped reason=…`; the audit record
  of the tick (`restart-failures`) carries a `venv_rollback` object (`result`,
  `reason`, `previous`, `new`, `venv`), the retried units' entries are replaced
  by their second result with `venv_rollback: true`, and the failure notice gets
  one sentence. A rolled-back venv whose restart fails again is left there
  (operator decision), like `pointer-rollback-failed`.
- **The update still counts as not activated** (exit 7, pending record kept,
  failure notice), as with `pointer-rollback-ok`. After a successful rollback the
  new code serves on the previous dependency set; `bridge-venv-generation.sh
  --status` then shows `wanted` ≠ `serving`. The next changed tick builds or
  re-selects the wanted generation and tries again, so a lock that keeps
  failing is reported once per new commit until the lock (or the code) is fixed.
- `CCC_SELF_UPDATE_VENV_ROLLBACK=0` turns it off (logged as
  `venv-rollback-skipped reason=disabled`); `self-update status` shows the
  setting. `CCC_SELF_UPDATE_VENV_ROLLBACK_TIMEOUT_SECONDS` bounds the
  `--rollback` command (default 120).

The doctor's `bridge deps lock` row compares the serving venv's `*.dist-info`
names with the lock (read-only) and warns when they differ, so a node that has
no `prepare-cmd` yet is visible.

### `start.sh` and a generation venv (#3185)

On a node where a bridge started by `bridge/start.sh` shares `bridge/venv`
with a systemd bridge unit, `start.sh` would otherwise sync dependencies **in
place** through the symlink — into the generation the other bridge is serving.
Once `bridge/venv` is a symlink, `start.sh` no longer installs anything:

- it runs `bridge-venv-generation.sh --status` and prints
  `✓ bridge venv generation <key> matches the lock` when the serving generation
  is the one the checkout's lock wants (the normal case: prepare ran before the
  restart);
- otherwise it warns that the generation does not match (naming the wanted
  key) and how to apply the lock — `bash scripts/bridge-venv-generation.sh`,
  then restart every bridge that uses the venv; self-update does both on its
  next changed tick — and starts on the current generation. That is the case of
  a bridge restarted by hand on a checkout whose lock changed without a
  prepare;
- a symlink whose target is gone stops start-up with the repair commands
  instead of creating a fresh venv through it.

Why not install in place, or build a generation from `start.sh`: an in-place
install modifies a generation another bridge is running (a failed or
interrupted install breaks that bridge too) and leaves a directory whose
contents no longer match its key, which the automatic venv rollback (#3185) relies
on; building and switching from `start.sh` would move the shared venv under
the systemd bridge without restarting it, and add a minutes-long build to a
manual start. The switch belongs to the self-update prepare step, which every
restart follows. A real `bridge/venv` directory keeps the in-place sync.

New systemd nodes get the prepare-cmd from `scripts/install-hande-bridge.sh`
when they have none (see `docs/hande-frontend.md`, deployment step 4).

## Idle gate (don't restart mid-task)

`systemctl restart` SIGTERMs the whole service cgroup. For the telegram bridge
that kills the in-flight `claude` child (exit 143) and destroys the user's work —
so a self-update that lands while the bridge is busy silently interrupts a
running task. To avoid that, the run **defers before touching anything** while
the bridge is serving a request:

- the bridge publishes an in-flight `workload` snapshot to its `health.json`;
- if that snapshot is fresh and shows `active_requests > 0`, the run logs a
  `deferred reason=bridge-busy` audit line and exits `8` — nothing is fetched or
  restarted, and the next scheduled tick retries. **A tick only exists if a
  `self-update` agent-cron task is registered** (see *Scheduling* below);
  otherwise a deferred run is never retried automatically. Note also that
  requesting an update from inside a live bridge conversation marks that very
  conversation busy, so such a request almost always self-defers — let the
  scheduled task apply it, or use `--force`;
- bounded so it can't starve updates: a single task older than
  `CCC_SELF_UPDATE_BUSY_MAX_SECONDS` no longer blocks, and total deferral is
  capped at `CCC_SELF_UPDATE_MAX_DEFER_SECONDS` — but the cap forces a busy
  run only after `CCC_SELF_UPDATE_MIN_DEFER_TICKS` deferred ticks (default 2,
  #2742). Ticks are an hour or more apart, so the cap in seconds alone meant
  "defer once": the second busy tick always proceeded and killed whatever turn
  was running then. With the default, the third consecutive busy tick
  proceeds; `0` restores the seconds-only cap. The pre-restart recheck below
  applies the same floor, counted per target generation;
- fail-open (missing / unreadable / stale `health.json` → proceed) and
  `--force` bypasses the gate entirely.

### Pre-restart recheck (#2667)

The gate above runs once, before fetch. A changed tick then spends seconds
(setup, installer re-apply) to minutes (Termux `prepare-cmd`) before the first
restart, and a turn admitted in that window used to be killed by the restart.
Observed on a fleet node 2026-11-04 during a fleet rolling update: gate ok at
17:51:44 KST, an owner's 「한데」 message admitted at 17:51:50, `ccc-hande-bridge`
stopped at 17:51:57 — the owner saw `worker_gone`.

So the same gate (bridge frontends and A2A workers) runs **again right before
the first restart**:

- bridges publish their workload every 10 s, so when a gated health file
  exists the recheck first waits one reporting interval
  (`CCC_SELF_UPDATE_PRE_RESTART_SETTLE_SECONDS`, default `11`, `0` = off). A
  turn admitted shortly before the restart is then visible, or already done;
- busy → nothing is restarted and the previous generation keeps serving. The
  code and harness are already installed, so the run records the activation as
  `restart-deferred-busy` (audit `activation-deferred`, `deferred_stage:
  "pre-restart"`), keeps the pre-update recovery snapshot with that record, and
  exits `8` (quiet, like any busy deferral);
- the next tick sees HEAD equal to the installed marker. Instead of reporting
  up-to-date (or only reporting the pending activation, which never restarts on
  its own, #1527) it logs `pending-activation resume reason=restart-deferred-busy`
  and resumes like an install drift: re-deploy, the recheck, the restart. The
  completion notice ends with `(보류됐던 재시작 완료)`;
- the deferral cap counts from the record's `started_at` (first install of that
  target), so a frontend that is busy at every recheck still gets restarted once
  `CCC_SELF_UPDATE_MAX_DEFER_SECONDS` has passed and its restart was deferred
  `CCC_SELF_UPDATE_MIN_DEFER_TICKS` times (#2742; the count lives in
  `self-update.restart-deferred-count`, keyed by target, and is dropped on
  verified activation); `--force` and a first gate that already proceeded on
  the cap skip the recheck.

This narrows the window to the bridge's reporting lag; it does not close it.
An admission handshake before stop is #1608.

## Worktree gate (#1961)

On a fleet node (2026-09-24) four Claude Code `Agent(isolation: worktree)` trees,
created at `<checkout>/.claude/worktrees/agent-*` inside the live managed
checkout, disappeared right after a self-update tick fast-forwarded that
checkout and re-ran setup; the four agents stopped with "File does not exist".
**Which process deleted them is still unconfirmed** — no code path in
`setup.sh` or this script is known to remove them. The dirty-tree precondition
did not stop that tick; the suspected (unproven) reason is that the directory
was hidden from `git status` by an exclude rule.

Independently of the root cause, the run now **defers before touching the
tree** (before wrong-branch recovery, fetch, merge, setup, restart) while the
managed checkout has either:

- a **linked worktree inside the checkout** — a `git worktree list
  --porcelain` entry (other than the main worktree) whose real path, with
  symlinks resolved, is the checkout or lies under it; or
- a **non-empty `.claude/worktrees`** inside the checkout (Claude Code's agent
  worktree location). This is a filesystem check, so `.gitignore` /
  `.git/info/exclude` cannot hide it. An empty directory does not block.

If `git worktree list` itself fails, the run defers too (it cannot prove the
checkout is safe).

**Linked worktrees outside the checkout never defer and never notify.** A
read-only fleet survey on 2026-09-29 found them on 11 of 12 nodes (up to 66
entries on one node) — the documented `~/dev/<slug>` dev recipe, and on one
node the Matrix runtime source tree is itself a linked worktree — and an update
of the main worktree does not touch them. The run logs only their count, one
line per run (`worktree-gate ok external-worktrees=N`), with no paths. An entry
git marks `prunable` whose directory is already gone is ignored.

The defer uses the same contract as the idle gate: exit `8`, a
`deferred reason=in-checkout-worktrees ... paths=...` log line, nothing
fetched, merged, installed or restarted, and the next scheduled tick retries.
The differences are deliberate: it is **not capped** by
`CCC_SELF_UPDATE_MAX_DEFER_SECONDS` and **`--force` does not bypass it**
(forcing through is exactly the shape that lost work). Because the scheduled
task treats exit 8 as success, every deferring tick also queues an owner
notification (dedup `SelfUpdate:deferred-worktrees`) that names the offending
paths, so a forgotten worktree cannot stall a node silently.

To unblock: finish the work, then `git -C <checkout> worktree remove <path>`
(or delete the `.claude/worktrees/<name>` directory once nothing needs it)
and let the next tick apply. Create agent and dev worktrees outside the
managed checkout — see CONTRIBUTING.md.

## Scheduling

Self-update does **not** schedule itself. It runs only when invoked — either
manually (`ccc-self-update.sh run`) or by an agent-cron task. `setup.sh`
registers a `self-update` agent-cron task idempotently (opt out with
`CCC_SELF_UPDATE_REGISTER_CRON=false`), but the **agent-cron timer must be
installed separately** (`scripts/install-agent-cron-systemd.sh`); without it
the registered task never fires. (Before #909 the task was never registered,
so a deferred run had no tick to retry on.)

The default schedule is `17 4,10,16,22 * * *` (four times daily, off-zero
minute); override with `CCC_SELF_UPDATE_CRON`. The task uses
`--success-exit-codes 0,8,11`, so a clean update (0), a bridge-busy or
worktree-gate defer (8),
and a no-services-allowlist degraded run (11) do not raise on-failure alerts —
only real aborts do. To verify registration: `agent-cron.sh list | grep
self-update`.

### External restart command (#971)

Hosts where systemd cannot restart the bridge (Termux `start.sh`, user-scoped
units) previously chained `start.sh --restart` off the cron line with a
trailing `exit 0` — a failed restart was detected, reported to a log file,
and then thrown away (daegyo 2026-08-06: 4h15m silent outage). The supported
replacement is two operator-owned files:

```sh
cat > ~/.claude/self-update.restart-cmd <<'EOF'
bash "$HOME/ccc-node/bridge/start.sh" --path "$HOME" --restart -d
EOF
cat > ~/.claude/self-update.health-cmd <<'EOF'
bash "$HOME/ccc-node/bridge/start.sh" --path "$HOME" --status 2>/dev/null | grep -Fq "Bot status: available"
EOF
```

With a restart command configured, the degraded path (code changed, no
allowlisted service) runs it inside the script: the outcome is audited,
notified, and a failure exits `7` with the recovery snapshot retained. With a
health probe also configured, every up-to-date tick verifies runtime health
and attempts one recovery restart when the runtime is down — the second daily
slot can therefore recover an updated-but-down node. The cron line becomes a
plain `ccc-self-update.sh run` with no shell chaining.

### Budget the complete external command

`CCC_SELF_UPDATE_RESTART_COMMAND_TIMEOUT_SECONDS` bounds the entire external
restart command (default 180 seconds, integer 1..900). It applies to both a
changed-source restart and an up-to-date runtime recovery. Invalid values,
including an explicitly empty value, exit 2 before acquiring the update lock,
fetching or installing code, or restarting anything. `status` remains usable
and shows the configured command and health budgets.

For a prepared restart, account for pre-stop validation, old-process drain,
launch and candidate readiness together. The existing probe budget (60s),
stop grace (70s) and readiness wait (90s) can exceed 180s in combination.
An operator can set a measured budget such as 300 seconds in the updater's
invocation environment. Setting it only inside `self-update.restart-cmd`
cannot change the parent updater's watchdog. This setting does not select a
prepared runtime or implement a promotion/rollback controller.

`CCC_SELF_UPDATE_RESTART_WAIT_SECONDS` is a **separate** budget: it covers the
initial health probe on an up-to-date tick and, separately, health polling
only after a successful restart command. Raising it does not extend the
restart command. Each timed command may use one extra second to kill
TERM-resistant descendants. Neither setting bounds setup or the entire tick;
size any outer scheduler deadline for the complete procedure. Inner polling
limits and filesystem/scheduler delays also require measurement, so 300s is
an example rather than a guarantee for every prepared transition.

A command timeout remains a restart failure (exit 7), with the existing audit,
notification and any install recovery snapshot retained. A later successful
health check cannot override it. The log records command budget, elapsed time
and exit code; no command body is added to these timing fields. This snapshot
still does not include a complete previous dependency environment.

## Knobs

| Env | Default | Meaning |
|---|---|---|
| `CCC_SELF_UPDATE_REPO` | auto | repo path override (or `~/.claude/self-update.repo`, operator-owned; recorded automatically by setup.sh since #958, existing different values are preserved) |
| `CCC_SELF_UPDATE_BRANCH` | `main` | branch the node must be on |
| `CCC_SELF_UPDATE_SERVICES` | `~/.claude/self-update.services` | allowlist path |
| `CCC_SELF_UPDATE_SYSTEMCTL` | `systemctl` | service manager command (tests inject a fake). A node whose agent account has only the `ccc-service-control` sudo lines points this at the installed `ccc-selfupdate-systemctl` front ([service-control.md](service-control.md#self-update-systemctl-front-ccc-selfupdate-systemctl-3070)) |
| `CCC_SELF_UPDATE_RESTART_CMD` | `~/.claude/self-update.restart-cmd` | external restart command for hosts where systemd cannot reach the bridge (Termux, user-scoped). Runs inside the audit/notify boundary (#971) |
| `CCC_SELF_UPDATE_HEALTH_CMD` | `~/.claude/self-update.health-cmd` | runtime health probe (exit 0 = healthy); with a restart command configured, an up-to-date tick that finds the runtime down attempts one recovery restart |
| `CCC_SELF_UPDATE_RESTART_COMMAND_TIMEOUT_SECONDS` | `180` | complete external restart command budget (integer 1..900 seconds), shared by update and recovery; timeout remains a failure |
| `CCC_SELF_UPDATE_PREPARE_COMMAND_TIMEOUT_SECONDS` | `3600` | budget for the optional `prepare-cmd` (integer 1..7200 seconds); when unset, an operator file `~/.config/ccc-node/termux-prepare.env` with `CCC_TERMUX_PREPARE_TIMEOUT=<T>` raises it to `T + 300` (never lowers it; see [Termux build preparation](termux-build-preparation.md#per-node-preparation-timeout-operator-file), #2487). `status` and the `prepare begin` log line show the value and `source=env\|file\|default` |
| `CCC_SELF_UPDATE_RESTART_WAIT_SECONDS` | `60` | wall-time budget for the up-to-date health probe and, separately, post-restart polling (integer 1..86400 seconds); includes command execution and sleeps |
| `CCC_SELF_UPDATE_RESTART_STABLE_SECONDS` | `15` | how long each restarted allowlisted service must stay up before the restart counts (integer 0..120; `0` = accept the first `is-active`, the pre-#2742 behaviour). Adds that many seconds per allowlisted service to a changed tick |
| `CCC_SELF_UPDATE_HEALTH_FILE` | `~/.telegram_bot/health.json` | bridge health file the idle gate reads |
| `CCC_SELF_UPDATE_SERVING_HEALTH_FILE` | unset: every allowlisted frontend's health file (#2558) | when set, the single bridge health file whose `runtime_generation.source_git.head` (from a live process started after the restart) must equal the installed target after an external restart (#2142); point it at the bridge's `<project>/.telegram_bot/health.json` when `start.sh --path` is not `$HOME`, or at a nonexistent path to opt out. When unset, the serving generation is read from each allowlisted frontend — `ccc-telegram-bridge` → `CCC_SELF_UPDATE_HEALTH_FILE`, `ccc-matrix-bridge` → `CCC_SELF_UPDATE_MATRIX_HEALTH_FILE`, `ccc-hande-bridge` → `CCC_SELF_UPDATE_HANDE_HEALTH_FILE` (falling back to `CCC_SELF_UPDATE_HEALTH_FILE` when none is allowlisted); files whose writer is dead are ignored, so a retired Telegram bridge's frozen health no longer makes every tick `identity-unknown`. Live frontends on different heads log `serving-generation result=partial <frontend>=<head>…` and count as a serving-mismatch |
| `CCC_SELF_UPDATE_HEALTH_FRESH_SECONDS` | `90` | max age of `health.json` for its workload to count |
| `CCC_SELF_UPDATE_BUSY_MAX_SECONDS` | `1800` | never defer for a task older than this |
| `CCC_SELF_UPDATE_MAX_DEFER_SECONDS` | `3600` | cap total deferral so continuous load can't starve updates |
| `CCC_SELF_UPDATE_MIN_DEFER_TICKS` | `2` | deferred ticks required before that cap may force a busy run (integer 0..20; `0` = seconds only, the pre-#2742 behaviour). Applies to the first gate and, per target generation, to the pre-restart recheck |
| `CCC_SELF_UPDATE_PRE_RESTART_SETTLE_SECONDS` | `11` | wait before the pre-restart idle recheck when a gated health file exists, so a just-admitted turn reaches `health.json` (integer 0..60; `0` = recheck immediately, #2667) |
| `CCC_SELF_UPDATE_REAPPLY` | `1` | set to `0` to skip installer cron re-apply; equivalent operator file: `~/.claude/self-update.no-reapply` |
| `CCC_SELF_UPDATE_A2A_HANDLERS` | `1` | set to `0` to skip refreshing drifted installed A2A handler copies (#2357) |
| `CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK` | `auto` | Termux-native A2A worker serving≠installed log line (step 5c, #2791): `auto` = Termux only, `1` = always, `0` = off. Never restarts or notifies |
| `CCC_SELF_UPDATE_NATIVE_SUPERVISOR_RESTART` | unset (off) | Opt-in (step 5c, #2791 stage 2b): `1` restarts a stale supervise loop of this checkout via `restart-supervisor --if-idle`; busy defers. Never restarts for a stale `worker.js`. Equivalent operator file: `~/.claude/self-update.native-supervisor-restart` (exists → on, used only while the env var is unset/empty; `0` overrides it) |
| `CCC_SELF_UPDATE_NATIVE_SUPERVISOR_RESTART_TIMEOUT` | `300` | Seconds the opt-in supervisor restart may take before it is killed (the health cron respawns a missing supervisor) |
| `CCC_A2A_HANDLER_SYSTEM_DEST` | `/usr/local/sbin` | system destination of the installed A2A handlers checked by the refresh step and by `ccc-doctor` (tests point it at a temp dir); the home destination is always `$HOME/a2a-broker-worker` |
| `CCC_SELF_UPDATE_NOTIFY` | `all` | which owner notices are queued (#2589). `all` (also any unknown value): every notice. `failures`, and `none`/`off` (same behaviour): only the success notices — update completed (`ok-*`) and pending activation reconciled (`reconciled-*`) — are muted, each logged as `notify=suppressed reason=operator-notify-<mode> dedup=… class=info`; every failure, stall, warning, recovery and incomplete activation (e.g. `prepare-fail-*`, `fail-*`, `pending-*`, `stalled-*`) is still pushed and logged as `notify=pushed mode=<mode> class=alert`. `silent`: deliberate full mute — alerts are suppressed too (`class=alert` in the log line) and every run logs `notify=warning mode=silent` and warns on stderr. `status` prints the effective mode. Equivalent operator file: `~/.claude/self-update.notify` (first non-comment line) |
| `CCC_NODE` | unset | node name in the queued `SelfUpdate` record. Resolution: `CCC_NODE` → first line of `$STATE_DIR/node.txt` (seeded by `setup.sh`, #2541) → `hostname -s`. `localhost` (what Termux reports) and empty values are never used; with no real source the record says `unknown-node` and the run logs `notify node=unknown-node reason=no-node-identity` and warns on stderr (#2589) |
| `CCC_SELF_UPDATE_CRONTAB_CMD` | `crontab` | crontab binary (tests inject a stub) |
| `CCC_SELF_UPDATE_FLOCK` | `flock` | flock(1) binary used to probe a foreign regular-file lock; missing → 30-minute mtime rule (#1945) |
| `CCC_SELF_UPDATE_SIGNATURE_MODE` | `warn` | tip signature policy: `warn` (verify + report, still apply), `enforce` (refuse an unverified tip, exit 13), `off` (skip) |
| `CCC_SELF_UPDATE_SIGNATURE_KEYRING` | `scripts/trusted-keys/github-web-flow.gpg` | keyring holding the permitted signing keys |
| `CCC_SELF_UPDATE_TRUSTED_FPRS` | GitHub web-flow fingerprints | newline-separated full fingerprints allowed to sign the tip |
| `CCC_SELF_UPDATE_PROVENANCE_MODE` | `enforce` | commit-author policy for incoming commits: `enforce` (refuse when any incoming commit's GitHub author is untrusted, exit 16), `warn` (report, still apply), `off` (skip). Unknown values mean `enforce`. See "Commit provenance gate" |
| `CCC_SELF_UPDATE_PROVENANCE_ON_ERROR` | `hold` (`proceed` under `warn`) | when the author lookup cannot complete (no `gh`/`jq`, API failure, non-GitHub remote, truncated compare, malformed JSON): `hold` (exit 16, nothing merged) or `proceed` |
| `CCC_SELF_UPDATE_PROVENANCE_FAIL_ALERT_AFTER` | `2` | consecutive held (unverifiable) ticks before the owner is notified; counter in `~/.claude/state/self-update.provenance-failures` |
| `CCC_SELF_UPDATE_TRUSTED_AUTHORS_FILE` | `~/.ccc-node/self-update-trusted-authors` | node-local trusted GitHub logins, one per line, `#` comments; when the file exists it **replaces** the built-in list (`jinon86 seoseo-ai dependabot[bot] jinwon-deps-bot[bot] github-actions[bot]`) |
| `CCC_SELF_UPDATE_APPROVED_COMMITS_FILE` | `~/.claude/state/self-update-approved-external-commits` | owner-approved exceptions: full 40-hex commit SHAs, one per line, accepted even when their author is untrusted |

Exit codes: 0 ok/up-to-date · 3 lock held · 4 precondition failed · 5 fetch/ff
failed · 6 setup/snapshot failed (repo and managed artifacts were verified
rolled back, or setup never started) · 7 service restart failure, external
restart-cmd failure, or failed runtime recovery · 8 deferred
(bridge busy, or worktrees inside the managed checkout — retry next tick;
see "Worktree gate") · 9 repository or installed-artifact rollback
was degraded · 10 successful-update recovery snapshot cleanup failed ·
11 degraded — code updated but no allowlisted service restarted (services
file missing/empty); running processes may still hold the old code, so this
is reported as non-ok to surface silent drift rather than `result:"ok"`.
12 installer re-apply failed — crontab was restored from the pre-reapply
snapshot; the repo/harness stay at the new SHA (setup already succeeded).
13 incoming tip signature could not be verified and
`CCC_SELF_UPDATE_SIGNATURE_MODE=enforce` — nothing was merged, so the node
stays on its current SHA (see "Tip signature verification" below).
14 activation incomplete (#1527) — the installed generation was never verified
serving; also (#2142) an external restart succeeded but the bridge came back
serving a different `runtime_generation.source_git.head` (e.g. a Termux launcher
pinned to an older prepared generation). Switch the bridge to a preparation of
the target commit; the next tick reconciles from the live bridge's startup
head, or a new upstream commit retries.
16 commit provenance gate held the tick — an incoming commit by an untrusted
author under `enforce` (log `abort reason=external-author`), or an author
lookup that could not complete under `CCC_SELF_UPDATE_PROVENANCE_ON_ERROR=hold`
(log `abort reason=provenance-unverifiable`). Nothing was merged in either
case; see "Commit provenance gate" below. Kept distinct from 14 so a held
update is never read as an activation problem.
On exit 9, the validated private recovery snapshot is retained under
`~/.claude/state/self-update-install-rollback.*/` (`0700` directory containing
`0600` Claude and Codex policy archives and a `manifests/` directory with the
install manifests, #2742) for local operator
recovery only; do not share it because it may contain settings and memory
files. Exit 10 likewise reports and retains the path rather than recording a
false success. Normal success and successful rollback remove it automatically.

`setup.sh` independently exits `70` when its own local artifact rollback is
degraded and prints the retained private transaction directory. The outer
self-update layer must still verify its own repository + Claude + Codex policy
rollback rather than treating that exit as a complete restore.

### Tip signature verification (#1591)

Before the ff-merge, the incoming `origin/$BRANCH` tip is checked for a good
signature from a pinned key. Order is load-bearing: verifying after the merge
would already have moved the checkout onto unverified code, and `setup.sh` runs
*from that checkout* as root.

The keyring is imported into a private throwaway `GNUPGHOME` built from key
material vendored at `scripts/trusted-keys/github-web-flow.gpg`, so the verdict
never depends on — and never mutates — the node's own gpg keyring.

**The keyring must be deployed, not just committed (#1599).** The hook resolves
its keyring relative to *itself*, so on a node it reads
`~/.claude/hooks/trusted-keys/github-web-flow.gpg`, not the repo copy;
`setup.sh` installs it there. When the first version shipped without that
install step, every deployed node logged `no-keyring` on every tick — fail-closed
and correct as a verdict, but it meant verification could never go green and
`enforce` would have stopped the whole fleet. If a node reports `no-keyring`,
re-run `setup.sh` before looking anywhere else. Trust is
pinned by **full fingerprint**; a `GOODSIG` from some other key the keyring
happens to hold is rejected. `gpg` missing, keyring missing, bad signature, and
unpinned signer all resolve to "not verified" (never to a silent pass).

**What this does and does not prove.** GitHub signs every squash-merge made
through its UI/API, so a commit pushed straight to the branch with a stolen
deploy key carries no such signature and is caught. It does *not* attest which
human authored the change — branch protection, required checks and CODEOWNERS
remain the author control. This closes the "stolen push credential" path, not
the "compromised reviewer" path.

**Why the default is `warn`, not `enforce`.** This script is delivered by the
very mechanism it gates. Landing `enforce` as the default would strand any node
that cannot verify — on the commit that would have fixed it, with no self-update
path back. So the rollout is two-stage: ship `warn`, collect evidence from
`~/.claude/state/self-update.log` across the fleet, then flip the default in a
separate change. Nodes can opt in early with
`CCC_SELF_UPDATE_SIGNATURE_MODE=enforce`.

**Every tick verifies, including up-to-date ones (#1597).** Verification is not
skipped when the tip already equals HEAD, so each scheduled tick doubles as a
capability probe — "can this node's gpg and keyring verify the current tip?" —
and the log line records which case it was:

```
signature ok rev=<sha> changed=no  mode=warn     # probe: nothing to merge
signature ok rev=<sha> changed=yes mode=warn     # a real incoming tip
signature no-gpg rev=<sha> changed=no mode=warn proceeding
```

The `changed=` label exists because the two cases were previously
indistinguishable: an up-to-date tick short-circuited to `ok` without running
gpg at all and logged the same line as a real verification. On this fleet most
ticks are up-to-date (40 of 51 successful ticks on one node), so the log was
dominated by lines that a node without gpg would have produced identically —
useless as readiness evidence, and actively misleading for the flip decision.

**`enforce` refuses only an actually-new tip.** A failed probe on an up-to-date
tick is logged and the tick proceeds: that code is already checked out and
running, so refusing protects nothing while cutting the node off from the update
that would fix it.

Flip criteria: every node in the fleet logging non-`ok` **zero** times for seven
consecutive days, plus at least one `changed=yes` success somewhere in the fleet
so the real update path — not just the probe — is known to pass.

### Commit provenance gate

The signature gate cannot stop a merged pull request from an unaffiliated
GitHub account: GitHub signs its own squash and merge-queue commits, so such a
merge is "verified" (a benign one was merged in jinwon-int/a2a-nexus#2428).
Merged to `main`, it would run as root on every node through `setup.sh` within
one daily tick. So after the signature gate and before the ff-merge, the
script asks GitHub **who authored** every incoming commit:

1. Runs only when `origin/$BRANCH` differs from HEAD. An up-to-date tick never
   calls `gh`. The vetted set is the local `git rev-list HEAD..origin/$BRANCH`,
   so the check covers exactly what the merge would bring in.
2. `owner/repo` comes from `git remote get-url origin`
   (`https://github.com/O/R(.git)` or `git@github.com:O/R(.git)`; any other
   remote is a lookup error).
3. It makes one call, `gh api repos/O/R/compare/<HEAD>...<tip>`. Every local SHA
   must appear in the response. `total_commits` greater than the commits
   returned (compare caps at 250) counts as an incomplete lookup.
4. A commit passes when its `author.login` is trusted (case-insensitive) or its
   full SHA is in the approved-commits file. A `null` login (author email
   linked to no account) is untrusted.

Trust inputs come only from the **already-installed script** and **node-local
files**, never from the incoming checkout. Otherwise the change could vouch for
itself. The built-in list is `jinon86 seoseo-ai dependabot[bot]
jinwon-deps-bot[bot] github-actions[bot]`. If `~/.ccc-node/self-update-trusted-authors`
exists, it replaces that list. If it exists and is empty, nobody is trusted.

When untrusted commits are found under `enforce`, the owner is notified (dedup
`stalled-external-author`, up to three `login sha12` pairs), nothing is merged,
and the run exits 16. To let a reviewed commit through, add its full SHA to
`~/.claude/state/self-update-approved-external-commits`. The next tick then
proceeds. `warn` logs `provenance untrusted ... proceeding` and applies anyway.

A lookup that cannot complete is held by default (`ON_ERROR=hold`). The run
logs `abort reason=provenance-unverifiable detail=<reason> consecutive=N` and
exits 16. The owner is notified only after
`CCC_SELF_UPDATE_PROVENANCE_FAIL_ALERT_AFTER` (2) consecutive holds, which
mirrors the fetch-failure rule. A lookup that succeeds clears the counter.
Under `warn`, an unset `ON_ERROR` means `proceed`, so `warn` never blocks a
node.

```
provenance ok rev=<sha> commits=3 approved=0 mode=enforce
abort reason=external-author repo=... rev=<sha> untrusted=1 commits=1 authors=someone:0123456789ab
abort reason=provenance-unverifiable repo=... rev=<sha> detail=no-gh consecutive=1 mode=enforce
```

**Prerequisite.** The account that runs the cron must have an authenticated
`gh` (`gh auth status`). On a node without one, `enforce` holds every changed
tick. Escape hatches for that node: `CCC_SELF_UPDATE_PROVENANCE_ON_ERROR=proceed`
or `CCC_SELF_UPDATE_PROVENANCE_MODE=warn|off`.

**Limit.** `author.login` is GitHub's mapping of the commit's author email.
For a squash merge, GitHub sets the author to the PR author's account, which
cannot be spoofed. A merge-commit or rebase merge keeps the PR's own commits,
and their author email can be forged. Squash-only merging keeps this gate
meaningful.

### Forced reapply and bounded operator commands (#1523)

`run --force` reapplies and restarts the external runtime even when source and
installed SHA are identical. With no allowlisted services or external restart
command it reports degraded (exit 11), rather than claiming a runtime refresh.

External commands require coreutils-compatible `timeout` with `--kill-after`.
An unavailable or incompatible timeout fails closed; the command is never run
without a deadline. The restart command has a 180-second budget. Each health
probe receives the remaining health budget, including execution and retry
sleeps. The initial up-to-date probe has a separate health budget; an unhealthy
result permits the existing single recovery attempt. A TERM-resistant command
may use one additional second before its process group is killed. A command
that deliberately starts a new session escapes this group boundary and must
provide its own bounded cleanup; health probes should remain synchronous.

Timeouts follow the existing failure audit, notification and recovery-snapshot
retention path. This change does not turn health success into permission to
ignore a failed restart.
