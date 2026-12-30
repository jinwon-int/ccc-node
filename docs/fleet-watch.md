# Fleet bridge watcher

Run `bash scripts/fleet-bridge-watch.sh` from the installed ccc-node checkout.
Set `CCC_FLEET_DOCTOR=1` to inspect installed harness drift as well. The command
only inspects state; it does not restart a bridge or run scheduled tasks.
During the Telegram-to-Matrix transition, it checks both channels by default.
Set `CCC_FLEET_MATRIX=0` only for a Telegram-only diagnostic run.

The script streams `scripts/fleet_watch_metadata.py` with its Telegram probe
and runs `scripts/fleet-matrix-watch.sh`, which streams
`scripts/fleet_matrix_probe.py`. Keep these files together. A copied script
without its helper reports `UNVERIFIED`.
Do not leave a scheduled task pointing at an old one-file emergency snapshot
after the reviewed fix is integrated into the normal checkout.

## Distinct sources of evidence

- **Availability:** confirmed unavailable/absent is `DOWN`; an alive but
  unmanaged service, or one whose own health snapshot is degraded, is
  `DEGRADED reason=<source>` (`pid-bookkeeping-lost`, `health-stale`,
  `health:telegram-degraded`, …). A degraded node is re-probed once, without
  the doctor, after one shared wait (`CCC_FLEET_DEGRADED_RECHECK_DELAY`,
  default 75s — longer than the bridge's 60s Telegram watchdog). If it has
  healed it is judged on its first answer as `OK (…, recovered-from:<reason>)`;
  otherwise the recheck's answer stands. A recheck that cannot complete keeps
  the first answer with `recheck=unverified`. `CCC_FLEET_DEGRADED_RECHECK=0`
  pages on the first answer. An incomplete or failed inspection is
  `UNVERIFIED`, not evidence of downtime. A successful transport exit and final
  completion marker are required before accepting a result; a truncated doctor
  response cannot become `OK`.
- **Retired channel (#2343, #2348):** a node with no ccc bridge and no Danso
  service that declares its Telegram bridge retired reports
  `RETIRED <node> marker=<source>` instead of `DOWN`. Both declarations are
  read from the home of the account the watcher logs in as, so they are the
  node's own and no node list lives in the watcher:
  - **Canonical — the frontend list `~/.claude/frontends`** (#2342/#2346), the
    same file `ccc-doctor`, `termux-restart-frontends.sh` and
    `install-hande-bridge.sh` read: one name per line, `#` starts a comment,
    names separated by space, tab or comma. When the file exists and does not
    name `telegram`, the node reports `marker=frontends`. When it exists and
    names `telegram`, the channel is declared live and a missing bridge is
    `DOWN` — even if a legacy backup directory is still present.
  - **Legacy — the backup directory
    `~/.claude/state/telegram-retire-<YYYYMMDD>/`**, which the 2026-10-16 fleet
    retirement (Wiki DOC-4014: Telegram bridges stopped and disabled on 11 of
    12 nodes, Matrix is the main channel) left behind as each node's rollback
    backup. It is consulted only when there is no frontend list, and reports
    `marker=<directory name>` (the newest when several exist).

  `CCC_FRONTENDS` / `CCC_FRONTENDS_FILE` are not honoured by the probe: it runs
  in the watcher's or an ssh login's environment, not the bridge's, so only the
  file is a declaration about the probed node. Either marker softens absence
  only: a bridge that is running is judged on its answer, marker or not, so a
  rollback (TM-4018) needs no cleanup and a failing bridge on a once-retired
  node still pages. `RETIRED` is not a failure in plain mode and is folded like
  `OK` in change mode (below). To retire a channel on another node, stop and
  disable the bridge, then write a `~/.claude/frontends` that leaves out
  `telegram` (e.g. `matrix`); to un-retire, add `telegram` back to the list and
  start the bridge — a marker is inert while a bridge runs.

  A retired channel is not a retired harness (#2703). Until then the probe
  answered `RETIRED` and stopped before the doctor, so the 2026-11-06 doctor
  sweep judged 1 of 12 nodes. With `CCC_FLEET_DOCTOR=1` a retired node is now
  inspected as the account the watcher logs in as (there is no bridge account):
  `ccc-doctor` against its `~/.claude` and `ccc-memory-check.sh --json` with
  that dir's state/cache, from the harness its `~/.claude/self-update.repo`
  names (read under the integrity rule of **Installed harness** below: 0644 is
  fine, writable by others or foreign-owned is not). Without a reference the
  first of `~/ccc-node` and `/opt/ccc-node` holding a doctor is used; either
  way the checkout must pass the same ownership/permission check as a prepared
  runtime's install reference, and a reference that fails it is not replaced
  by a guess. Verdicts, same rules and
  per-node budget (110 s) as a serving node:
  - doctor exit ≠ 0 → `DRIFT <node> doctor_exit=<n> retired=<marker>`;
  - memory degraded/error for `CCC_FLEET_MEMORY_CONFIRM` sweeps →
    `DRIFT <node> memory=<state> sweeps=N/M retired=<marker>`;
  - otherwise `RETIRED <node> marker=<marker>`, with
    ` memory-pending:<state> N/M` or ` memory:unknown` appended like an `OK`
    line's note;
  - no usable harness → `RETIRED <node> marker=<marker> doctor:<reason>`
    (`no-harness`, `unverified-reference`, `unverified-harness`), never a
    failure.

  **Declared harness account (#2773).** Some nodes are probed as root while
  their harness, `self-update.repo` and `~/.claude` belong to a non-root
  service account. The root fallback then finds nothing it may run (the
  checkout is not root's), and the node reports `doctor:unverified-harness`
  every day — never inspected, never paged. Name the account in the sweep's
  environment:

  ```
  CCC_FLEET_HARNESS_ACCOUNTS="<node>=<account> [<node>=<account> …]"   # space or comma separated
  ```

  The account and its home (`getent passwd`) then replace the probing login
  above: its reference, else `<home>/ccc-node`, else `/opt/ccc-node`, and the
  doctor and memory check run as it (`su -` from root, `sudo -n` otherwise).
  Because the operator said where the harness is, any way it cannot be
  inspected is a failure, not a note:
  `UNVERIFIED <node> inspection=harness-account:<reason> retired=<marker>`
  (`unknown-account`, `invalid-account`, `unverified-reference`,
  `unverified-harness`, `no-harness`). A malformed declaration (not
  `node=account`, a node twice, or a name outside `[a-z_][a-z0-9_-]*`) fails
  the whole run before any probe as `UNVERIFIED watcher
  inspection=invalid-harness-accounts`: each value reaches a root shell on the
  node. Undeclared nodes are unchanged.

  `retired=` is deliberately not `channel=`: the change-mode tracker reads
  `channel=` as the pair's channel, and the row belongs to the node's Telegram
  pair. Plain and `--light` runs are unchanged (no doctor, the bare `RETIRED`
  line).
- **Matrix availability:** identify the Matrix process by its exact
  `CCC_CHANNEL=matrix` environment or systemd cgroup. Check its private
  `BOT_DATA_DIR/health.json` only when it is fresh and names that PID. An older
  Matrix frontend may leave this file at `starting`; then check the recent
  `meta.health` sync state in the read-only SQLite store named by its config.
  Missing, stale or ambiguous evidence is `UNVERIFIED`. Matrix rows carry
  `channel=matrix`; Telegram rows retain their existing format.
  A node that gives no answer is classified by how the transport ended
  (#2766, the same rule as the hande watch, #2673): `UNREACHABLE <node>
  channel=matrix` only when ssh itself failed (exit 255); `UNVERIFIED <node>
  channel=matrix inspection=probe-timeout` when the 10 s limit expired on a
  node that had accepted the connection (exit 124); `UNVERIFIED …
  inspection=probe-error rc=<n>` when the probe died. Before, every empty
  answer was `UNREACHABLE`, so a far watcher whose ssh session took over 10 s
  twice in a row paged the owner about a healthy node — on 2026-11-11 about a
  Matrix frontend that had been retired for four days. `UNVERIFIED` is
  confirmed over three runs instead of two (below). The limit itself is
  unchanged: raising it to the hande watch's 20 s would put the light-mode
  worst case past the task timeout (see *Scheduling*). Inside a sweep the
  limit no longer has to cover a handshake (next item).
- **One ssh connection per node (#2766):** a sweep used to open three
  connections to every node — Matrix, 「한데」, bridge — each a full key exchange
  and login under that channel's own limit (10 s, 20 s, 30 s). From a far
  watcher the handshake is nearly the whole cost of a probe, and it is the
  part that stalls. Now the first probe of a node opens the connection
  (OpenSSH `ControlMaster=auto`, `ControlPersist=120`) and the other two ride
  it. The 「한데」 watch runs first, so the one handshake gets its 20 s limit and
  the Matrix probe, which had the tightest limit and came first, has 10 s for
  about a second of work. Rules (`scripts/lib/fleet-ssh-reuse.sh`):
  - only the first attempt of a probe opens or rides the shared connection; a
    retry always connects on its own (`ControlPath=none`), as every attempt did
    before, so a shared connection that went stale costs one attempt and never
    the verdict;
  - the sockets live in a directory the run creates under `${TMPDIR:-/tmp}`
    (mode 0700) and removes on exit after closing the connections; a channel
    watch ignores a socket directory that is not its own and private;
  - a node whose name is not a plain file name, or whose socket path would not
    fit a unix socket, is probed without reuse; so is everything when the
    directory cannot be made or the helper file is missing — never an error;
  - `CCC_FLEET_SSH_REUSE=0` turns it off (no option is added to any ssh call).
    `fleet-matrix-watch.sh` and `fleet-hande-watch.sh` run on their own
    connect as before.

  Verdicts, limits and retries are unchanged, and so is the worst-case time
  of the probes: when no shared connection can be opened every probe connects
  by itself as before. Two things differ in a report: the 「한데」 rows now come
  before the Matrix rows, and closing the connections at the end takes about
  0.01 s per node (bounded at 3 s per node should one not answer). Measured
  2026-11-13 from the T2 watcher (medians of 6, seconds):

  | | new connection | shared connection |
  |---|---|---|
  | Matrix probe, three slow-link nodes | 4.2–4.6 | 1.2–1.6 |
  | Matrix probe, eight other nodes | 0.4–2.6 | 0.1–0.7 |
  | ssh time of one run, 11 remote nodes × 3 channels | 82 | 42 |

  In the 740 scheduled 15-minute runs from 2026-11-06 00:00 to 2026-11-13
  17:00 KST the three slow-link nodes produced all 81 unanswered probe rows
  (Matrix 32, 「한데」 27, bridge 22), spread over 55 runs; the others none.
  The health snapshot keeps `service.state=degraded` from one failed agent
  turn until the next turn succeeds, which on a quiet room can be days
  (ccc-node#2098). When that degraded state is explained only by an agent
  failure older than `--stale-error-secs` (default 3600) with no later
  success, and the sync store is `ready`, the row is `OK reason=degraded-stale-error`
  instead of `DEGRADED`; a failure inside the window, a different service
  reason, or a transport retry still reports `DEGRADED`.
- **Runtime source:** read from the worker, or its parent supervisor. Prepared
  launches must bind worker UID, parent PID, project path and interpreter to
  that supervisor. Another project's supervisor cannot supply the source.
- **Separate prepared checkout:** `.ccc-node/checkouts/<commit-prefix>` is
  accepted only when tracked source is clean, the prefix matches HEAD, HEAD
  belongs to the locally recorded `origin/main` history, and the actual prepared
  launcher's read-only validator verifies the private receipt, current source
  seal, editable package, dependency fingerprint and native probes. This is
  local provenance, not a fresh network fetch or an immutability guarantee.
  The existing sibling `preparations/<name>/{source,job}` layout stays supported.
- **Installed harness:** for a prepared launch, use the
  `.claude/self-update.repo` recorded by setup and maintained by the operator.
  The reference is a path, not a secret, so integrity decides, not privacy
  (#2703): a regular file (never a symlink) owned by root or the inspected
  account with no other-write bit, and no group-write bit unless the group
  can hold no account but the file's owner (#2773: a umask-002 service
  account's user-private group — no supplementary member, no other account
  with it as primary group; unknown groups, and Android's missing `grp`
  module, count as shared). The 0644 most nodes carry is accepted, and so is
  0664 under such a private group; 0646/0666, 0664 under a shared group, or a
  foreign owner are not. The same rule applies to every checked ancestor and
  script. Preparation receipts
  stay owner-private. Validate the reference, expected CCC files, imported script tree and their
  ancestor ownership/write permissions (root or the serving owner; Android
  platform ancestors are treated separately); do not search for a checkout
  that happens to pass. Missing, unsafe or unusable references alert as
  `UNVERIFIED`. The reference selects the installation baseline, not the running
  runtime, and cannot authorize a noncanonical runtime.
- **Service manager:** Gongmyoung's process UID does not identify its manager.
  Read the worker cgroup, then check that system or user manager. A system unit
  with `User=gongmyoung` does not need a user unit or user-bus cron variables.
  Numeric systemd User values are compared as UIDs. Unknown domains alert.
- **Silent hook failures (doctor sweep, #3061):** the doctor reports a hande
  bridge whose sessions start with `setting_sources=[]` (`bridge settings
  chain`) and attended prompts that no input hook recorded (`hook liveness`) as
  non-fatal 경고 rows. The sweep keeps the doctor's table (its exit code is
  unchanged) and reduces the two rows to `HOOKS=ok|absent|warn:<chain,liveness>`.
  `warn:…chain…` fails the node at once as `DRIFT <node> hooks=<token>
  runtime=<root>` — a configuration state, not a blip; liveness alone is a note
  on the OK line (`OK <node> (…, hooks:warn:liveness)`); `ok`/`absent` (older
  doctor, no hande bridge) are plain OK. With `--state-file` the DRIFT pages
  only when it appears or clears.
- **Fleet notes (doctor sweep, #3228):** `load-tools.sh` leaves the whole fleet
  notes block out when cheatsheet + notes pass 9,500 B, and the doctor's
  `tools-cheatsheet` row is a non-fatal 경고. The sweep reduces it to
  `CHEAT=ok|absent|warn:<budget,missing,headroom,routing>`. `budget` and
  `missing` mean no session on that node receives the notes, so they fail the
  node as `DRIFT <node> cheat=<token> …`. `headroom` (under 1,000 B left) and
  `routing` (old routing lines still in the cheatsheet) are notes on the OK or
  RETIRED line. `other` is a warning this script does not recognise. To clear
  it, trim the node's own `hooks/tools-cheatsheet.md`.
- **Memory health (doctor sweep, #2659):** the doctor reports a degraded
  nunchi/MemPalace as a non-fatal 경고, so the sweep also runs
  `ccc-memory-check.sh --json` as the runtime owner and reduces it to
  `MEMORY=ok|off|optional|unknown|degraded:<component>.<reasons>|error:…`.
  A degraded/error node fails as `DRIFT <node> memory=<state> sweeps=N/M`
  only after `CCC_FLEET_MEMORY_CONFIRM` consecutive sweeps (default 2; `1`
  pages at once); before that it is `OK (…, memory-pending:<state> 1/2)`.
  `ok`/`off`/`optional` clear the streak; `unknown` (check missing, failing or
  unparseable) neither fails nor clears it. MemPalace's flush-lag `OK` with
  SQLite slightly ahead of HNSW (#2336) is already `ok` in the memory check.
  Streaks are kept per node in `CCC_FLEET_MEMORY_STATE` (default
  `~/.claude/state/fleet-watch/memory-degraded.tsv`, `0600`, replaced
  atomically, entries unseen for 7 days dropped); use one file per scheduled
  task. A streak file that is a symlink, foreign-owned or not writable is
  reported on stderr and degradation then confirms on first sight; a failed
  write adds `UNVERIFIED watcher memory-state=unwritable`. `--light` never
  runs it; with `--state-file` on a full sweep the two confirmations stack
  (`NEW DRIFT` on the third degraded sweep with both defaults).
- **Git access:** check readability, directory write access and existing
  reflog/FETCH_HEAD write access as the updater account. Readable immutable
  root-owned objects alone are not drift. Git inspection errors never mean
  clean. This is a read-only permission screen, not a guarantee that every
  future Git operation will succeed.

The scheduled command's title counts every watcher category (`DOWN`,
`UNREACHABLE`, `DRIFT`, `BOOTPATH`, `DUALDOMAIN`, `NONCANONICAL`, `DEGRADED`,
`UNVERIFIED`) across both channels, then names the affected nodes:
`DEGRADED=2 UNVERIFIED=1 (node-a, node-b)`. A name is listed only when it is a
short hostname-shaped word; at most six are shown, then `+N more`. Paths and
the rest of each row remain in the redacted body. The title uses all captured
rows even when the body is shortened for delivery, and the body lists the
counted rows first and plain `OK` rows last, so an abnormal row is not cut off
by the ~900-character body limit (#2086).

## Change-based alerting and the 15-minute cadence (#2086)

On 2026-10-01 a node lost external DNS for about ten hours. The daily watch did
alert, but eight hours late, under a title with counts only, and on a task that
had already failed every day for days because another node was chronically
`DEGRADED`. Two options address this; both are opt-in, and without them the
script's output and exit codes are unchanged.

- **`--light`** (or `CCC_FLEET_LIGHT=1`) is the cadence mode for frequent runs.
  It runs only the availability, canonical-root and boot-path probes over ssh,
  one node at a time (one ssh session in flight). It never runs the doctor
  (`CCC_FLEET_DOCTOR` is ignored, with a note on stderr), retries a transport
  failure once after 5s instead of twice after 10s, and stops probing new nodes
  600s after the start (`CCC_FLEET_DEADLINE`; the rest report
  `UNVERIFIED <node> inspection=deadline-600s`). The Matrix check keeps its own
  caps (at most 22s per node). Each of these defaults can be overridden by its
  environment variable. The session in flight shares the node's one ssh
  connection with the two channel watches (#2766, above).
- **`--state-file PATH`** (or `CCC_FLEET_WATCH_STATE`) folds each run's
  verdicts into a per-node, per-channel state file
  (`scripts/fleet_watch_state.py`) and exits nonzero only when one of these
  events happens:
  - `NEW <VERDICT> <node> channel=<ch> … since=<first abnormal run>`: a
    pair that was OK or unseen has been abnormal for
    `CCC_FLEET_WATCH_CONFIRM` consecutive runs (default 2). For `UNVERIFIED`,
    a failed inspection, the threshold is `CCC_FLEET_WATCH_CONFIRM_UNVERIFIED`
    (default 3). An alerted pair whose verdict changes to a different
    abnormal verdict is `NEW` again once that verdict is confirmed.
  - `STILL <VERDICT> <node> … for=<age> alerts=<n>`: an alerted pair is
    still abnormal when its re-alert is due. `CCC_FLEET_WATCH_REALERT`
    (default `6h,24h`) means 6h after the first alert, then every 24h. `off`
    disables re-alerts.
  - `RECOVERED <node> channel=<ch> was=<VERDICT> … for=<age>`: an alerted pair
    answered OK for `CCC_FLEET_WATCH_RECOVER_AFTER` consecutive runs
    (default 2). `CCC_FLEET_WATCH_PAGE_RECOVERY=0` still prints this row but
    does not page for it.

  The following rows never page: `PENDING` (abnormal, not yet confirmed),
  `KNOWN` (already alerted, with `next-alert=`) and `RECOVERING`. `OK` rows are
  dropped. A final `SUMMARY` row gives the totals. A `RETIRED` row (#2343) is
  folded like `OK`: a pair that was alerted closes through
  `RECOVERING`/`RECOVERED … was=<VERDICT> now=RETIRED` exactly once (so the
  2026-10-16 retirement's eleven `NEW-DOWN` alerts end in one `RECOVERED=11`
  page rather than a daily `STILL-DOWN`), and a retired pair is otherwise
  silent — counted as `retired=N` in the `SUMMARY`, which keeps its old shape
  when nothing is retired. A node that later runs its bridge again and fails
  is `NEW` like any other. The report is ordered NEW,
  STILL, RECOVERED, PENDING, KNOWN, RECOVERING. A chronic `KNOWN` pair
  therefore never hides a `NEW` one, and the alert title counts only the
  paging rows: `NEW-DEGRADED=1 NEW-UNVERIFIED=1 (node-a)`.

  In this mode the 75s degraded recheck defaults to off
  (`CCC_FLEET_DEGRADED_RECHECK=1` turns it back on), because the consecutive-run
  confirmation already absorbs a one-minute health blip. The recheck is not
  what makes a run slow: it is one shared wait plus one probe per degraded
  node, which is about 2-3 minutes in total for 12 nodes.

  The state file is created `0600` in a `0700` directory if the directory is
  missing. It is replaced atomically under an `flock` on `PATH.lock` and read
  with symlink, owner and mode checks. An unreadable, group- or world-accessible,
  symlinked, non-JSON or wrong-schema file is reported on stderr and replaced by
  empty state. A malformed entry is dropped on its own. The cost is at most one
  repeated alert, never a crash or a missed alert. Pairs not seen for 7 days are
  pruned, and a pair missing from one run (for example, a node removed from
  `CCC_FLEET_NODES`) is left as it is rather than counted as recovered. If the
  state cannot be locked or written, or `python3` is missing, the run prints
  `UNVERIFIED watcher state-file=unusable` followed by the raw verdicts,
  abnormal rows first, and exits 1. It never goes quiet.

State file schema (`ccc.fleet-watch-state.v1`), one entry per
`<node>/<channel>` (`channel` is `telegram` for bridge rows, `matrix` for
Matrix rows):

```json
{"schema": "ccc.fleet-watch-state.v1", "updatedAt": "2026-10-01T00:30:00Z",
 "entries": {"node-a/telegram": {
   "verdict": "DEGRADED", "detail": "runtime=/opt/ccc-node reason=health-stale",
   "streak": 3, "since": "2026-10-01T00:00:00Z", "lastSeen": "2026-10-01T00:30:00Z",
   "abnormalSince": "2026-10-01T00:00:00Z", "alerted": "DEGRADED",
   "alertedAt": "2026-10-01T00:15:00Z", "lastAlertAt": "2026-10-01T00:15:00Z",
   "alertCount": 1}}}
```

### Recipe: 15-minute change watch on the watcher node

Use one state file per task, and do not share it between tasks. Use
`owner-on-failure` (alias `telegram-owner-on-failure`) and do **not** set
`--success-exit-codes 0,1`: in
change mode exit 1 means "a person needs to look". Every nonzero exit already
pages, so turn the consecutive-failure alarm off for this task. The example is
for the watcher node that already runs `adapter-fleet-watch`, with its checkout
at `/root/ccc-node`. Match the path that task uses (`agent-cron.sh list --json`).
This is an example only. Adding it is an operator decision.

```sh
/root/ccc-node/scripts/agent-cron.sh add fleet-watch-15m \
  --name "fleet bridge watch (15 min, change alerts)" \
  --prompt "Fleet bridge health every 15 minutes; pages only on NEW/STILL/RECOVERED (#2086)" \
  --schedule '*/15 * * * *' --timezone Asia/Seoul \
  --notify owner-on-failure --catch-up-policy skip \
  --failure-alert-after 0 --timeout-sec 840 --lock-timeout-sec 1800 \
  --argv bash --argv /root/ccc-node/scripts/fleet-bridge-watch.sh \
  --argv --light --argv --state-file \
  --argv /root/.claude/state/fleet-watch/state.json
/root/ccc-node/scripts/agent-cron.sh run fleet-watch-15m --dry-run --json
```

`--lock-timeout-sec 1800` (twice the run timeout) lets a lock left by a killed
run expire instead of stopping the watch for hours (#2669; see
`agent-cron.md` → Dead-holder locks). `--timeout-sec 840` sits above the light-mode worst case: the Matrix pass is at
most about 264s, and the deadline stops new probes at 600s, after which at most
one in-flight probe (≤ 65s) remains. It also stays below the 15-minute
interval. A measured all-OK run of 12 nodes × 2 channels took about 53s; with
three channels, 88s with a connection per probe and 47s with one shared
connection per node (2026-11-13, #2766 — the worst case is unchanged, since a
node whose shared connection cannot be opened is probed as before). The
first two runs after installation report every already-abnormal pair as
`PENDING`, then `NEW` once. After that, chronic pairs stay `KNOWN` until their
re-alert is due. Keep `fleet-doctor-sweep` daily for harness drift. Once the
15-minute task has proven itself, the daily `adapter-fleet-watch` duplicates it
and can be disabled (`agent-cron.sh disable adapter-fleet-watch`).

## Remote heartbeat watch: a scheduler that stopped (#2428 follow-up)

The bridge watch sees a node's channels, not whether its scheduled jobs still
run. On 2026-07-13 a node's job scheduler stopped and the external GitHub
PR/Issue watch it carried was silent for three months; nothing paged, because
"no new external items" and "the watch is not running" print the same nothing.

`scripts/remote-heartbeat-watch.sh` closes that gap from a **different** node.
It reads the age of a file the watched job rewrites on every successful run
(age is computed on the target, so clock skew cannot fake freshness) and pages
`NEW` once when it goes stale, `STILL` at most every `--remind-hours` (default
6), and `RECOVERED` when it is fresh again. An unreachable target exits 0: that
is the bridge watch's alarm. Same exit-code contract as the change watch above
(exit 1 = a person needs to look), so use `owner-on-failure` and
`--failure-alert-after 0`.

Example (run on the node that already does the reverse check of the watcher
node; adding it is an operator decision):

```sh
agent-cron.sh add external-watch-heartbeat-30m \
  --name "external GitHub watch heartbeat (30 min)" \
  --prompt "Pages when the watcher node's external GitHub watch stops refreshing its state" \
  --schedule 'every 30m' --timezone Asia/Seoul \
  --notify owner-on-failure --catch-up-policy skip --failure-alert-after 0 --timeout-sec 60 \
  --argv bash --argv <checkout>/scripts/remote-heartbeat-watch.sh \
  --argv --target --argv <watcher-node> \
  --argv --path --argv '~/.claude/state/external-github-watch/jinwon_int.json' \
  --argv --max-age-min --argv 60 --argv --label --argv 'external GitHub watch' \
  --argv --state-file --argv /root/.claude/state/fleet-watch/external-watch-heartbeat.json
```

## Updating an existing schedule

Verify the installed checkout contains the reviewed script and helper before
changing a task. Inspect and save the target task's previous definition. Use
`agent-cron.sh edit <id> --argv ...` to change only its command; preserve its
schedule, timezone, notifications, history and other tasks. Preview with
`agent-cron.sh run <id> --dry-run --json`, then run the read-only watcher directly
for verification. Do not replace the whole task store with an old backup or
invoke the scheduler merely to test a detector change.

The watcher is not a reboot test. Its unit-file comparison and the installed
node doctor's boot-path implementation have their own coverage limits;
prepared-runtime acceptance proves neither a Termux:Boot selector nor a future
restart. Inspect the actual boot/recovery entrypoint separately when changing
that entrypoint or migrating a runtime.
