# Agent-cron operations

`agent-cron` is the local durable task scheduler surface for ccc-node. It is intentionally conservative: status and planning modes are read-only, and timer installation is a separate explicit step.

## Commands

- `scripts/agent-cron.sh add <task-id> --schedule EXPR --prompt TEXT [flags] [--json]` —
  create a task (validated, atomic write; no execution). See `--help` for flags
  (timezone, notify, allowed-tools, `--success-exit-codes 0,1`, payload `--argv/--cwd/--model/--timeout-sec`,
  `--not-before`, `--max-runs`, `--keep-after-run`, `--disabled`, ...).
- `scripts/agent-cron.sh edit <task-id> [same flags as add] [--json]` — set-only
  partial update (schedule/timezone re-validated; payload flags merge, `--argv`
  replaces the whole argv). No clear semantics — unset by remove+add.
- `scripts/agent-cron.sh remove|enable|disable <task-id> [--json]` — store-only
  mutations; never execute, install timers, or send messages.
- `scripts/agent-cron.sh list [--json]` — inspect configured tasks.
- `scripts/agent-cron.sh due [--at ISO8601] [--json]` — read-only due/retry resolver.
- `scripts/agent-cron.sh status [--at ISO8601] [--json]` — read-only operator rollup for task health, retry wait/exhaustion, lock state, and last run state.
- `scripts/agent-cron.sh run <task-id> --dry-run` — execution-plan preview only.
- `scripts/agent-cron.sh scheduler --dry-run` — one scheduler tick preview.
- `scripts/agent-cron.sh scheduler --execute` — explicit one-shot execution path for an already-approved scheduler unit.

If headless work completes but its run-state commit fails, agent-cron reports
`status=persist-failed` and converts that run's lock into a non-expiring
quarantine. This prevents the next scheduler tick from executing and notifying
the same occurrence again. After repairing the task store, inspect the holder
with `lock <task-id> --action probe --json`, then explicitly clear it with the
matching run id: `lock <task-id> --action release --run-id <run-id> --json`.

## Headless runners

The installer defaults to the existing Claude runner. Use `--runner codex` to
install the ephemeral Codex runner instead. Codex defaults to
`CCC_CODEX_SANDBOX=read-only`, sets non-interactive approval policy to `never`,
and never persists a Codex session. Broader sandboxes require an explicit
`--codex-sandbox` choice at installation time.

Tasks may set `maxRuns` to a positive integer. For those bounded tasks, every
completed headless invocation, successful or failed, increments durable
`runCount`; reaching the limit disables the task and cancels any pending retry.
This makes `maxRuns: 1`
safe for one-time LLM jobs without leaving an annually recurring cron enabled.
Set `notBefore` to the intended UTC activation timestamp so a newly-created
annual cron expression cannot catch up an occurrence from the previous year.
For example, a July 22 one-time job uses its normal five-field schedule,
`notBefore: 2026-07-22T02:27:00Z`, and `maxRuns: 1`.

`add` now does this by default for cron-kind schedules (#2314): when
`--not-before` is not given, it stores `notBefore` = the creation time (UTC
ISO8601, seconds precision; a global `--at ISO8601` before the task id,
`add --at ISO8601 <task-id> …`, overrides the clock like `due`/`run`). The
creation minute itself still counts. So `0 9 15 10 *` added on October 14
waits for this year's October 15 instead of firing last year's occurrence at
once and burning `maxRuns: 1`. An explicit `--not-before` is kept as given.
Interval and `at` one-shot schedules are not stamped and keep their own
never-run rules. Tasks already in the store are unchanged: a legacy cron task
with neither `lastRunAt` nor `notBefore` keeps the 366-day scan floor. To let a
new cron task catch up a past occurrence on purpose, pass an earlier
`--not-before` to `add`, or `edit <task-id> --not-before <earlier ISO8601>`
later; `edit --not-before ''` cannot clear the field (the schema requires a
non-empty string), and remove + add stamps it again.

## Schedule forms

`schedule` accepts four kinds (epic #584-adjacent cron upgrade, referencing the
Hermes and OpenClaw schedulers):

- **Cron:** 5-field expression or `@hourly|@daily|@weekly|@monthly|@yearly`,
  matched in the task's `timezone` (IANA name, e.g. `Asia/Seoul`; default UTC).
  Each field takes `*`, a value, a range, a comma list, and an optional `/S`
  step — `0 9 * * 1-5` (weekdays 09:00), `*/30 9-17 * * *` (half-hourly during
  business hours). Alphabetic names (`MON`, `JAN`) are not supported; use the
  numeric equivalents, with day-of-week `0`/`7` both meaning Sunday.
- **Interval:** `every <N>m|h|d` (min 1 minute, max 366 days). Free-running from
  `lastRunAt`; set `anchorAt` (ISO8601) to phase-anchor occurrences
  (e.g. anchor `..T00:15Z` + `every 1h` fires at :15). A never-run interval task
  with no anchor is due immediately once.
- **One-shot:** `at <ISO8601>` or a bare ISO8601 timestamp. Naive timestamps are
  anchored to the task `timezone`. After a successful run the task is
  auto-disabled unless `keepAfterRun: true`.
- Unknown timezones and malformed expressions fail closed as
  `invalid-schedule` in `due`/`status` output; `due` rows expose `scheduleKind`.

### Nodes without a time zone database (#2815)

IANA names are resolved by Python's `zoneinfo`, which reads the OS database and
falls back to the `tzdata` package. A node with neither — Termux ships none —
resolves **only UTC**, for every schedule form (an interval such as `every 10m`
is rejected too once `--timezone` is given):

```
$ agent-cron.sh add nightly --schedule "0 9 * * *" --timezone Asia/Seoul --prompt …
{"ok": false, "error": "invalid schedule bounds: no time zone database on this node (cannot resolve Asia/Seoul): install the Python `tzdata` package (python3 -m pip install tzdata) or use UTC"}
```

- A wrong name on a node that *has* a database keeps the old message,
  `unknown timezone: <name>`. On a node without one, both a wrong and a valid
  name get the "no time zone database" message — the node cannot tell them apart.
- Until `tzdata` is installed, omit `--timezone` (UTC) and write local-time
  schedules in UTC (`0 9 * * *` KST is `0 0 * * *` UTC).
- `ccc-doctor` reports the same condition as the `timezone database` row
  (`경고`, non-fatal). Both use `agent_cron_lib.tz_database_available()`.

## Payload kinds

Each task runs one payload (default: `prompt`, backward compatible):

- **prompt** (default): the existing headless Claude run of `prompt` via
  `claude/headless.sh`. Optional `payload.model` is passed through as
  `--model` (via `CCC_MODEL`). Wall-clock timeout `payload.timeoutSec`
  (default 3600s) is handed to the runner as `CCC_HEADLESS_TIMEOUT` (an
  explicit value already in the environment wins), so the runner's own
  1500s default no longer caps longer tasks (#2156).
- **command**: `payload.argv` runs directly (no shell interpolation, no LLM
  token spend — watchdog/maintenance jobs). Optional `cwd`,
  `timeoutSec` (default 600s), `outputMaxBytes` (default 64 KiB, capped
  capture). `model` is rejected for command payloads.

A timed-out run records status `timeout` (exit code 124) and consumes the
normal retry policy. Cross-field payload rules (argv required for command,
argv/cwd rejected for prompt) are enforced fail-closed by `validate` and on
load.

By default only exit code `0` counts as success. A watch-type task that
**exits non-zero to signal findings** (e.g. a fleet node is DOWN) would be
mislabeled `failed` → `retry-exhausted`. Set `--success-exit-codes 0,1` so
exit 1 is recorded as a successful run-with-findings; only codes outside the
set (2+, 127, 124-timeout) count as `failed`. `status` shows `lastExitCode`
so an operator can tell `1` (findings) from `127` (command missing) at a
glance. A task that declared **no** `retryPolicy` has no retry concept and is
never labelled `retry-exhausted` — its failures stay plain `failed`.

> **Warning: `--success-exit-codes 0,1` with a `*-on-failure` notify mode
> silences every finding.** Exit 1 is then a success, and `*-on-failure` never
> spools a successful run. The watch can find a node DOWN on every run and
> nobody is told. Use `--success-exit-codes 0,1` only when findings reach a
> person some other way, for example `--notify owner`, which reports
> every run. For a watch whose findings should page, keep the default success
> set and `owner-on-failure`. If a chronic finding would then page on
> every run, make the watch report changes rather than states:
> `fleet-bridge-watch.sh --state-file PATH` exits 1 only for NEW, STILL
> (re-alert due) and RECOVERED events (docs/fleet-watch.md, #2086). Add
> `--failure-alert-after 0` to such a task, because each nonzero exit already
> pages — and, when the event is informational rather than something a person
> must act on, `--failure-tier info` so it lands in the daily digest instead of
> re-notifying, or `--failure-tier notice` when the person should see it at
> once but still has nothing to decide (see "Notify modes").

## Notify modes

Every owner/chat spool record also carries a fleet-alert **tier** (#2413):
`action` for a non-success run and for the consecutive-failure alarm, `info`
for a success notice. The relay prefixes the alert id and records per-channel
receipts; `info` notices are bundled into one digest at 09:00 KST while
`action` ones go out at once and are re-notified once after 15 minutes
(`scripts/fleet-alerts/README.md` "Contract").

`failureTier: info` (`--failure-tier info`, #2559) lowers the tier of a task's
**non-success run notices** to `info`. It is for edge-triggered watches whose
non-zero exit *is* the notice (the `laptop ONLINE` transition of
`laptop-online-watch`, NEW/RECOVERED events of `fleet-bridge-watch`): without
it every such event pages, re-notifies after 15 minutes and waits for an
`ok <id>` reply although nobody has to act. The field changes nothing else —
success notices stay `info`, the consecutive-failure alarm stays `action`
while it fires (so a watch that is itself broken still pages unless it also set
`--failure-alert-after 0`) — only its all-`recovered` "cleared" notice is `info`
(#2565: nothing to decide, so it joins the digest instead of re-notifying) — and
`*-on-failure` still decides *whether* a run
is spooled.

`failureTier: notice` (`--failure-tier notice`, #2654) is the third setting for
the same edge-triggered watches: the event is delivered **at once** to both
rooms like `action`, but like `info` it is never re-notified and is not an
`ok/hold` target (fleet-alerts `notice`, #2628). Use it when the owner wants to
know *when* the transition happened (the `laptop ONLINE` notice arriving the
next morning in the digest was too late, 2026-11-04) but has nothing to decide.
Everything else is as for `info`: success notices stay `info`, the
consecutive-failure alarm is unchanged.

Default `action`; any other value fails validation.


- `none` (default) — no spool writes.
- `owner` — every run writes a short redacted owner-only spool entry.
- `owner-on-failure` — spool only non-success runs (failed/timeout);
  successful runs report `delivery: skipped-success`.
- `telegram-owner` / `telegram-owner-on-failure` — **deprecated aliases** of
  `owner` / `owner-on-failure` (#2426). Still accepted everywhere; stored tasks
  keep their value and are normalized on read (`notification.canonicalPolicy`
  in `run` / `run --dry-run` output shows the canonical name next to the stored
  `policy`). The name was misleading: agent-cron never sends to Telegram, it
  writes a channel-neutral spool record that whichever bridge is active on the
  node delivers — on a node whose Telegram bridge is retired that is the Matrix
  bridge via the fleet relay.
- `telegram-chat` / `telegram-chat-on-failure` (#665) — deliver to a specific
  group/channel chat instead of the owner DM. Requires `--notify-chat-id <id>`
  (numeric group id like `-1001234567890`, or `@channelusername`); the schema
  fails closed if the chat target is set without an id. The chat id must be on
  the **allowlist** `CCC_AGENT_CRON_NOTIFY_ALLOWED_CHATS` (CSV/JSON) — an
  out-of-allowlist target reports `delivery: blocked-not-allowlisted` and writes
  nothing. The spool record adds `recipient: chat` + `chatId`; the same
  spool/redaction/audit path as owner delivery is reused (no per-task token
  handling). The bridge push notifier **re-validates** the chat id against the
  same allowlist on read before sending (defense in depth), so a forged spool
  file can never reach an un-allowlisted chat.

Owner/chat spool text uses the canonical credential patterns from this
checkout's `bridge/utils/redaction.py`, followed by the deliberately broader
agent-cron owner-spool masks for short bearer/assignment/near-token values and
arbitrary long runs. Redaction happens before the display-length cap. If the
canonical module cannot be loaded, task execution and history remain intact but
notification delivery reports `blocked-redaction-unavailable` and writes no
captured output to the spool.

The time on a notice is when the run **finished**: the notice `ts` and the history
entry's `finishedAt` are the tick the run started for plus the elapsed whole seconds
(#3076 — they used to repeat the tick, so the notice of a 50-minute run showed the
scheduled time and read as delivered late). `scheduledAt` and `startedAt` keep the tick.

Full copy of a cut body (#2324): the spool text keeps at most 900 characters
per shown stream. When an owner notice (`recipient: owner`) has to cut a stream,
the same notice with every shown stream uncut, under the same redaction, is first
written to `<store dir>/full-output/<runId>.txt` (default
`~/.claude/state/agent-cron/full-output/`, override
`CCC_AGENT_CRON_FULL_OUTPUT_DIR`). The file is 0600 and written atomically; the
directory is 0700 and is never opened through a symlink. The notice then ends with a
`[body cut at 900 chars per stream; full redacted copy (local, owner-only): PATH]`
line, and the spool record and `notification` result carry `fullOutputPath`. If
the copy cannot be written, the notice says `local full copy not saved: <error
class>`, the result carries `fullOutputError`, and the notice is still spooled.
The newest 200 `.txt` files are kept and older ones are deleted at each write.
The copy is limited to what agent-cron captured (4000 characters per stream,
or `outputMaxBytes` for command tasks). It stays local: agent-cron writes no
results to GitHub or any other remote. Chat recipients get no path and no copy.
The timed-test follow-up scan (`docs/timed-test-deadline-scan.md`) catches a
scheduled check whose result never reached its issue.

For a non-success run, the already-redacted, bounded stdout/stderr are also
checked for the exact line-start fleet diagnostic tokens `DOWN`, `UNREACHABLE`,
`DRIFT`, and `BOOTPATH`. If any are present, the first line identifies a fleet
alert and includes only the validated task id plus deterministic token counts,
followed by the affected node names (#2086), e.g.
`DEGRADED=2 UNVERIFIED=1 (node-a, node-b)`. A name is the field right after a
counted token. It is taken from the already-redacted output and listed only if
it is a hostname-shaped word of at most 32 characters (letters, digits, `-`,
`_`). Up to six names are listed, then `+N more`. Paths, credentials, and the
rest of each diagnostic row remain out of the title. Change-mode rows from
`fleet-bridge-watch.sh --state-file` count under their own keys:
`NEW-<TOKEN>`, `STILL-<TOKEN>` and `RECOVERED`. The non-paging context rows
(`PENDING`, `KNOWN`, `RECOVERING`, `SUMMARY`) are not counted. For a fleet
alert, the body lists the counted rows first, then other lines, then `OK` rows,
before the display cap applies. Failures with no recognized signal keep the
generic status first
line. Generic titles label the **execution status**: success means the runner
completed, not that an audit reported a healthy system. Report line breaks are
preserved; successful runs with stdout omit CLI stderr banners and prompt echoes.
Failed runs, and runs with no stdout, retain stderr diagnostics. The fixed public
code `description_trigger_missing` survives the long-token mask; credential
contexts and all unknown long strings remain redacted. This shared
formatting applies to existing command tasks such as `adapter-fleet-watch` and
`fleet-doctor-sweep` without a task-store field or migration.

## Failure classes and the consecutive-failure alarm (#1821)

Every non-success run gets a bounded `failureClass` — `auth_failed`,
`cli_missing`, `timeout`, `lingering_background`, or `other` — from the exit
code, the runner spawn error, and stderr only (never stdout or the model's
result text). `timeout` is status `timeout` or exit 124.
`lingering_background` (#3076) is the exit-124 case where `ccc-headless` found
a completed non-error result in the output it had captured: the work finished
and reported, but `claude -p` did not exit — it does not while a background
task it started is still running — and was killed at the wall-clock cap. The
runner says so on its first stderr line, and that line is all the classifier
reads. The run is still a failed run (status, exit code and the
consecutive-failure count are unchanged); the class and the first line of the
owner notice say that the work itself was done, so nobody has to re-check
it or re-run it by hand and duplicate it. For the same reason a prompt task's
`lingering_background` run schedules **no backoff retry** even with attempts
left (`retryState.lastStatus: not-retryable`): a retry would repeat work that
was already done, such as a second post. The next regular occurrence still
runs. Unlike `auth_failed` / `cli_missing`, whose skipped retry alerts on the
first failure, it keeps the ordinary consecutive-failure threshold — the run
succeeded in substance, and the task's own notice already says what happened.
`cli_missing` is exit 126/127 or a runner that
could not be spawned; `auth_failed` matches provider login errors on the
runner's own stderr (`authentication_failed`, `Not logged in`, invalid/expired
key, `401 … Unauthorized`), and inside the stdout block that `ccc-headless`
echoes to stderr only an unescaped `"error":"authentication_failed"` field.

**Nothing new is written to `tasks.json`.** The per-run class ledger (`runs`,
bounded to 50), each task's `lastSuccessAt`, and the alarm counters live in
`failure-alarm.json` next to the store (0600, updated under the store lock).
The task store therefore stays valid under the pre-#1821 schema, so reverting
this feature cannot make the scheduler (including the self-update task) refuse
its own store. The only new task field is the operator-set, optional
`failureAlertAfter`. **Before reverting this feature, remove
`failureAlertAfter` from every task in `tasks.json`**: the pre-#1821 schema
rejects it (`additionalProperties: false`) and the scheduler would refuse the
store.

Two counters, each bounded so no pattern of outcomes alerts on every run:

- **Task counter** — the task's own consecutive failures. One owner alarm when
  it reaches N (default 3). Within the same streak it re-alerts only when the
  class changes **to** `auth_failed` or `cli_missing`, at most once per 24h;
  flapping between other classes (exit 1 ↔ 124, timeout ↔ other) stays quiet.
  One "cleared" notice on the next success.
- **Node counter** — consecutive prompt-task failures across tasks. One alarm
  per streak, only when the streak reaches N **and spans at least two distinct
  tasks** (one broken task is the task counter's job); never re-alerts on a
  class change. A success by a task outside the streak does not clear an
  alerted streak; one "cleared" notice when a task that was part of it
  succeeds. The message names the failing tasks. This catches the incident
  shape, where four different one-shot prompt tasks each failed once. On every
  prompt run an alerted streak's task list is pruned to tasks that can still
  run (present, enabled, under `maxRuns`, not a finished one-shot); if none
  remain, nothing could ever send its "cleared" notice, so the counter resets
  **silently** and the next streak can alert again. A streak that has not
  alerted yet is never pruned (finished one-shots are the incident evidence).

A run where both counters fire produces one message. Alarms go to the owner
through the same push spool as `notify=owner`, carry only task ids,
classes, counts and timestamps, and never run output. The state is persisted
with the alert marked sent **before** the spool write: if the state cannot be
written the alert is suppressed with a stderr warning (failing quiet, not once
per run); if the spool write fails after that, the one alert is lost.

**Semantics change:** the alarm fires regardless of the task `notify` setting,
including `notify: none` — the incident was exactly such a silent task. Opt out:

- per task: `failureAlertAfter: 0` (`--failure-alert-after 0`) — the task then
  feeds neither counter. A positive per-task value sets that task's own N
  only; the node counter uses the node-wide default;
- node-wide: `CCC_AGENT_CRON_FAILURE_ALERT_AFTER=0` (a positive value changes
  the default N for both counters).

Upgrade notes: a counter without state is seeded from existing `runHistory`,
so tasks already mid-streak alert on their **first** failure after upgrade (a
one-time burst of at most one message per task plus one node message). Command
tasks count too: e.g. the self-update task accepts exit 0/8/11, so its exit 3
(lock held) and 14 (restart/activation failure) are failures and three in a row
alert once.

`ccc-doctor` reports `agent-cron prompt success` (warning; D = 7 days,
`CCC_DOCTOR_AGENT_CRON_STALE_DAYS`). It resolves the store exactly like
agent-cron (`CCC_AGENT_CRON_STORE`, else `~/.claude/state/agent-cron/tasks.json`)
and reads `lastSuccessAt`/class from `failure-alarm.json`, falling back to
`runHistory`. Two bounded verdicts: an enabled recurring prompt task whose
newest run failed and whose last success is older than D days; and a node
verdict when prompt runs are still being attempted (newest within D days) and
failing with no prompt success anywhere for more than D days. Disabled and
one-shot tasks never get a per-task warning, so nothing warns forever.

## Dead-holder locks and the dead-lock alarm (#2669)

A run lock is never stolen on the same boot, even when its holder process is
gone: a wrong liveness guess must not run a task twice. `lock --action probe`
reports that case as `lockState=held` with `holderAlive=false`. Until someone
releases it the task skips `locked` on every tick, and a skip is not a failure,
so the consecutive-failure alarm above never fires.

Observed 2026-11-05 on one node: `unattended-upgrades` restarted services at
06:21 KST and TERMed `ccc-agent-cron.service` in the middle of a
`fleet-watch-15m` run. The dead run left its lock behind and the fleet watch
skipped 16 due runs over 4.5 hours with no alert of any kind.

`scheduler --execute` now counts, after each tick, every enabled due task it
skipped for a lock whose same-boot holder is gone (`holderAlive=false`):

- once per distinct `scheduledAt` (ticks run more often than most schedules);
- after **3** skipped due runs one owner alarm is spooled (`AgentCronFailureAlarm`,
  reason `dead-lock=threshold`, tier `action`) with the holder run id, pid, and
  the exact release command; a new holder run id restarts the count;
- **or once the lock has been dead for 30 minutes** since the first skipped
  tick, whatever the skip count (#2741). A one-shot `at` task has a single due
  run, so its counter stops at 1 and the count rule alone never alerted for it;
  a daily task needed two more days. The alarm event carries
  `trigger` (`skipped-runs` or `blocked-time`) and `blockedSeconds`, and the
  text says how long the task has been blocked;
- when the task is no longer dead-locked, one `dead-lock=recovered` notice
  (tier `info`).

The alarm ignores the task's `notify` **and** `failureAlertAfter`: the periodic
watches set `failureAlertAfter=0` because their own non-zero exit is the page,
and they are exactly the tasks this catches. Node-wide threshold:
`CCC_AGENT_CRON_DEAD_LOCK_ALERT_AFTER` (default 3, `0` disables the whole alarm);
time trigger: `CCC_AGENT_CRON_DEAD_LOCK_ALERT_AFTER_SEC` (default 1800, `0`
disables only the time trigger). Counters live
in `failure-alarm.json` under `deadLocks`, never in the task store; the dry-run
modes only expose `holderAlive` and write nothing. Nothing is released
automatically.

To release after the alarm, confirm no run of the task is active, then:

```sh
scripts/agent-cron.sh lock <task-id> --action probe --json      # holderAlive=false
scripts/agent-cron.sh lock <task-id> --action release --run-id <holder runId> --json
```

### lockTimeoutSec for periodic watches

`lockTimeoutSec` is the opt-in way to let a lock expire. Give the periodic
watch tasks one so a dead holder costs one timeout, not hours. Rule: **twice
the task's `--timeout-sec`, at least 600 s** — a live run is always killed at its
own timeout first, so the lock can never be taken from a run that is still
going.

| task | `--timeout-sec` | `--lock-timeout-sec` |
|---|---|---|
| `fleet-watch-15m` | 840 | 1800 |
| `a2a-broker-worker-watch` | 120 | 600 |
| `external-github-watch-15m` | 240 | 600 |
| `laptop-online-watch` | 120 | 600 |

The install examples in `fleet-watch.md` and `a2a-broker-worker-watch.md` carry
it. A node that already has the task applies it in place (store edit only, no
restart):

```sh
scripts/agent-cron.sh edit fleet-watch-15m --lock-timeout-sec 1800 --json
scripts/agent-cron.sh edit a2a-broker-worker-watch --lock-timeout-sec 600 --json
```

## Safety boundaries

Read-only/status modes never acquire locks, execute prompts, write bridge spools, install timers, edit crontab/systemd, send Telegram, call providers, or touch remotes. Execution mode may write task history and owner-only redacted spool entries, but still does not install timers or call Telegram/provider APIs directly. `add`/`remove`/`enable`/`disable` mutate only the validated task store via the same atomic private write path.

### Edits during a tick, and per-task lock errors (#2741)

A tick plans from the store it read at start and then runs its due tasks one
after another, so a later task can be edited long before its turn. Every run
therefore re-reads its task from the store **after taking the task's run lock**
(re-planning only that task at the tick's `at`) and decides from that:

- disabled, removed, rescheduled out of the window, or already run for this
  occurrence (for example by a manual `run` while the tick was busy) — the run
  does not start, the lock is released, nothing is recorded. The result carries
  `staleDefinition: true` and `status` `disabled`, `run-limit-reached`,
  `removed` or `not-due`;
- still due — it runs with the fresh definition, and its `runCount`/`runHistory`
  continue from the stored values, so a concurrent manual run is not overwritten;
- the store cannot be read at that point — `status: store-error`, the lock is
  released and the occurrence stays due.

An exception while taking one task's lock (an unreadable guard or lock file, a
directory in its place, a full disk) is that task's result — `status:
lock-error`, `lock.state: error` with the message — and the tick goes on with
its other due tasks. Before, it aborted the whole tick as `scheduler-error`,
dropping the results of tasks already run and never starting the rest.

### Hang guards

A tick that never returns is the failure mode to design against: `Type=oneshot`
defaults to `TimeoutStartSec=infinity`, so one stuck run pins the unit in
`activating` and **the timer never fires again** until an operator intervenes.
Two independent caps exist:

- `TimeoutStartSec=` is always emitted by `install-agent-cron-systemd.sh`
  (default `1800`; override with `--timeout-start SEC` or
  `CCC_AGENT_CRON_TIMEOUT_START`, `infinity` to opt out).
- Both headless runners wrap the provider CLI in `timeout` — `CCC_HEADLESS_TIMEOUT`
  seconds (default `1500`, `0` disables), exiting `124` when tripped. This is the
  only cap on Termux nodes, which have no systemd. agent-cron prompt tasks set
  it to their `timeoutSec` and wait `timeoutSec + 60s` themselves, so the
  runner's kill grace (`-k 30`) fires first and reports the timeout.
- `claude -p` does not exit while a background task it started is still
  running. `ccc-headless` therefore appends a short system-prompt note to runs
  that can use Bash (allow-listed, or `bypassPermissions`) — stop or wait for
  background tasks before the final answer, no wait loop that matches its own
  command line — and reports a run killed after it had already printed a
  completed result as `lingering_background`, not `timeout` (#3076; see
  "Failure classes" above). `CCC_HEADLESS_EXIT_NOTE=0` turns the note off.

The two caps interact: the unit cap (1800 s) is shorter than a prompt task's
default `timeoutSec` (3600 s), and one tick runs its due tasks one after
another, so a long prompt run — or several command tasks that each run to their
own limit — can outlive the unit. systemd then sends SIGTERM. The same signal
arrives when a package upgrade restarts services mid-run (the 2026-11-05
incident above).

Since #2741 a run handles that signal instead of dying with its lock held:

- the task that was running is abandoned (its direct child is killed) and
  recorded as a **failed** run with exit code `143` (128 + SIGTERM) — history
  entry, owner notice per `notify`, retry backoff and `maxRuns` all apply as for
  any failed run;
- its run lock is released, so the next tick is not blocked;
- tasks the tick had not started yet are not started and stay due;
- the scheduler exits `143` and its JSON carries `terminatedBySignal`.

A signal that arrives outside a task's own work (store commit, lock release,
spool write) is only noted and acted on once that write has finished. SIGKILL —
what systemd sends if the process is still there after `TimeoutStopSec` —
cannot be handled; a lock left that way is what the dead-lock alarm is for.
A task whose normal run time exceeds the unit cap should still get a
`timeoutSec` below it, or the unit a larger `--timeout-start`.

Task prompts must not instruct the agent to block on an external condition.
An observed real failure: a task told the agent to wait for a PR to become
mergeable, and it emitted `until state=$(gh api …) && echo "$state" | grep -q
'"m":true\|"m":false'; do sleep 5; done`. The PR was then merged, GitHub began
returning `mergeable: null` for the closed PR, and the exit condition became
unreachable — the loop ran for 11 days. Prefer a bounded number of polls with an
explicit deadline, and treat "condition never became true" as a reportable
outcome rather than something to wait out.

## Source boundaries

- `schemas/agent-cron-task-store.schema.json` is the structural source of truth.
- `scripts/agent_cron_schema.py` applies the schema fail-closed without an optional
  system Python dependency; duplicate task IDs are the only store-level semantic
  rule layered on top.
- `scripts/agent_cron_model.py` owns pure task lookup and prompt-free list projections.
- `scripts/agent_cron_repository.py` owns validated load and private atomic writes.
- `scripts/agent_cron_lib.py` owns pure schedule and retry calculations.
- `scripts/agent_cron_alarm.py` owns pure failure classification and alarm transitions.
- `scripts/agent_cron.py` is an import-safe CLI composition root. Dispatch only runs
  through `main()`; importing it does not parse commands, print, or mutate the
  filesystem or process environment.

Planning functions remain read-only and produce explicit mutation metadata. The
runner applies locks, headless execution, history, retry state, and spool writes only
after an explicit `run` or `scheduler --execute` dispatch.

## Fleet closeout pattern

For fleet operations, collect each node's `status --json` output into evidence blocks and summarize only metadata: node, task id, `lastStatus`, `retryEligibleAt`, retry exhaustion, lock state, and safe error class. Do not collect prompts, memory contents, raw env, tokens, chat IDs, or provider output.
