---
name: bridge-safe-detached-run
description: Use when a command or wait may outlive the session, a bridge restart, or a turn limit (installs, builds, long tests, fleet polling), a job died on restart, a done job looks failed as its watcher died, or work must start later and just announce its result. systemd unit + EXIT marker + registry.
---

# bridge-safe-detached-run

Session/bridge restarts kill ordinary background children (`&`, harness bg
tasks — ccc-node #822). For any command that may outlive the session, run it as
a **systemd transient unit** owned by PID 1, with a persistent log and an EXIT
marker, then **register it** so the evidence outlives your watcher too. Step 1
formalizes the #822 workaround; Step 2 closes #1258, where the work survived but
the process watching it did not.

## When to Use

- Long installs / package builds / model or corpus mining / migrations / long test suites
- Any command expected to run >2–3 minutes while the session or Telegram bridge might restart
- Re-running a job that previously died with the session ("bg task killed")
- A finished job looks failed because the process watching it died (#1258; Step 2)
- A wait inside an interactive bridge turn (polling fleet self-updates, remote
  builds, deployments across several nodes) could approach the bridge's turn
  ceiling or stall probe — detach it and end the turn instead (Step 2c)
- The bridge already posted a turn-timeout (`⏰ Timed out after …s`), turn-age
  or stall notice and the late final answer never arrived (Step 2c)
- `systemd-run` output mysteriously fails because `HOME` is missing (see the
  `HOME`/`PATH` injection rule in Step 1)
- The work should start later (after a nightly self-update, a deploy window)
  or will run longer than the bridge wait budget (6 h) — `schedule` it; never
  park a sleeping watcher behind a `⏳ Running detached` line (Step 2d, #2636)

## Step 1 — Launch as a transient unit

```bash
LOG=$HOME/.claude/state/<job>.log   # any persistent path; NOT /tmp if /tmp is tight
systemd-run --unit <job> --collect \
  --property=Environment=HOME=$HOME \
  --property=Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin \
  --property=WorkingDirectory=<workdir> \
  bash -c '<command> >> '"$LOG"' 2>&1; echo "EXIT=$?" >> '"$LOG"''
```

Rules:
- `--unit <job>`: pick a unique, descriptive name — collisions fail the launch
  (`reset-failed` first if re-using a name, see Step 4).
- `--collect`: the unit garbage-collects after exit (no lingering failed units to clean).
- **`HOME` injection is mandatory**: systemd-run does NOT inherit your shell env.
  Missing `HOME` breaks anything reading `~/.claude`, `~/.config`, npm, statusline
  hooks, etc. — often as silent misbehavior, not a clean error. Inject `PATH` too
  when the command needs `~/.local/bin` or non-default tool paths.
- **EXIT marker is mandatory**: `echo "EXIT=$?"` appended to the log is the only
  reliable completion signal after `--collect` removes the unit.
- Log to a persistent file (`>> log 2>&1`) — journald alone disappears with `--collect`.

## Step 2 — Register the job so the *next* session can find it

> Since ccc-node #2605 (layer 3) `detached_jobs.py register` also arms a bridge
> **detached-job wait** when it runs inside a bridge turn on a node that has the
> bridge: the conversation's status line shows `⏳ Running detached · <job> — <summary>`
> and the conversation is woken (`[external_event: detached_job terminal=success|failure|lost …]`)
> when the log's `EXIT=` marker appears — no watcher process, survives bridge
> restarts. Outside a turn it prints `bridge wait not armed (route-unavailable)`
> and the job registry entry still stands. Opt out with `--no-wait` or
> `CCC_DETACHED_JOBS_NO_WAIT=1`; arm by hand with
> `(cd <ccc-node checkout> && bridge/venv/bin/python -m telegram_bot.core.external_wait_cli register --source detached-job --unit <job> --log <LOG> --summary "…")`
> (a bare `python` has no such module; `gh-ci-wait` shows how to find the checkout).

**Detaching the work is not enough — the watcher must not be the only record**
(ccc-node #1258). A `Monitor` until-loop or a bounded `for` poll runs as a child
of the session process. When the session restarts, the watcher dies while the
job keeps going, and all you get is `<task-notification status=stopped>`, which
cannot distinguish "the work failed" from "my watcher was lost". On 2026-08-24
that nearly caused a completed 12/12 job to be re-run.

Register the log path immediately after launching, in the same turn:

```bash
python3 ~/.claude/hooks/lib/detached_jobs.py register \
  --unit <job> --log "$LOG" --summary "<one line, body-free>" \
  --expect 90m            # or --until "05:30" — how long the job should take
```

**Danso:** Step 1 works as written, but its tools start with an empty environment
and no `python`. Put `env CCC_EXTERNAL_WAIT_HOME=…`, copied from the command in
the AGENTS.md section "Waiting for CI or a merge queue", in front of this
`register` line; without it no wait is armed (`route-unavailable`). In the
`python -m telegram_bot.core.…` lines of this file replace `python` with that
command's whole prefix (`env … <path>/python`). No SessionStart sweep runs
there: when you come back, read `detached_jobs.py list` yourself. `&`, `nohup`
and `setsid` children die with the tool call, so they are not a fallback.

Inside a bridge turn `register` also arms a `detached-job` wait (#2605 layer
3): `⏳ Running detached · <job>` on the conversation's status line and a wake
when `EXIT=` appears. **That wait has a budget** — the bridge default of 6 h —
and `--expect`/`--until` is how `register` decides whether a wait is honest
(#2636):

| expectation | what `register` does |
|---|---|
| ≤ budget (e.g. `--expect 90m`) | arms the wait, sized to expectation + 30 min (capped at the budget), so "up to …" on the status line is true |
| > budget (e.g. `--expect 20h`, `--until` tomorrow) | **no ⏳ wait**; the row is flagged `notify_on_exit` and stdout tells you to make the unit announce itself (`notify`, or `schedule` in Step 2d) |
| none given | arms with the bridge default and prints a hint — always pass the expectation |

Rule: a ⏳ line is for work **this conversation must resume on, inside the
budget**. A unit that sleeps until a future time, or polls for most of a day,
is not that — it is a scheduled job (Step 2d). Registering it as a wait leaves
an all-day status line that ends `expired` with no result (fleet incident,
2026-11-02).

Now the completion evidence is durable and **stateless to read**: every
SessionStart sweeps the registry and reports each job as `done` (with its real
`EXIT=` code), `running`, or `lost` — no surviving process required. Acknowledge
a job you have acted on so it stops being reported:

```bash
python3 ~/.claude/hooks/lib/detached_jobs.py ack --unit <job>
python3 ~/.claude/hooks/lib/detached_jobs.py list     # all outstanding jobs
```

## Step 2b — Watching inside the current turn (optional)

Polling is still fine when you genuinely expect to stay alive, but it is now an
optimization, not the record:

```bash
# quick check
tail -5 "$LOG"; grep -c '^EXIT=' "$LOG"
# blocking watcher (bounded)
for i in $(seq 1 120); do grep -q '^EXIT=' "$LOG" && break; sleep 10; done
grep '^EXIT=' "$LOG"   # EXIT=0 → success; nonzero → inspect log
```

While the unit is live: `systemctl status <job>.service` / `journalctl -u <job> -n 20`.
Remember `--collect` removes the unit on exit, so once the job succeeds
`systemctl status` says "could not be found" — that is normal and is **not**
evidence of failure. The log's `EXIT=` marker is the only durable proof.

## Step 2c — Long waits inside a bridge turn: detach, checkpoint, end the turn

Polling in-turn is bounded not only by the session but by the **bridge's turn
ceiling**: the Claude path wraps the whole turn in `asyncio.wait_for` on
`CLAUDE_PROCESS_TIMEOUT` (`bridge/runtime_config_check.py`
`DEFAULT_PROCESS_TIMEOUT_SECONDS`; nodes override it in the bridge env file), and
on expiry it posts `⏰ Timed out after <n>s`, claims the request's terminal
state, and drops the agent session — a final answer that arrives afterwards is
discarded (`bridge/core/project_chat_process.py` `_handle_turn_timeout`). Matrix
has its own `turn_timeout_minutes`. Two more watchdogs act on quiet turns:
`CCC_TURN_STALL_PROBE_MIN` (#1112, dead-session recovery on a confirmed-dead
engine) and `CCC_TURN_AGE_NOTIFY_MIN` (#1111, notify-only age note). Read the
live values before a long wait; never quote a remembered number.

1. **Estimate before waiting.** If the wait (remote self-updates, multi-node
   builds, deployments, >2–3 minutes of polling) could approach the ceiling or
   the stall probe, do not poll in the turn.
2. **Detach the wait itself** with Step 1 (the poll loop is the command — it
   writes its result and `EXIT=` to the log) and **register it** with Step 2.
3. **Checkpoint**: record the unit name, log path and the expected result in
   `~/.claude/state/working-state.md` (목표 / 진행 / 다음 단계) so the next turn
   or session can pick it up without the transcript.
4. **End the turn early** with a short status: what was detached, where the
   result lands, and the next check point. Do not wait for the EXIT marker.
5. **In a later turn, read the registry, not memory** — `detached_jobs.py list
   --json` (table in the next section) — then report from the log, not from
   the transcript summary. Confirm reported versions/states on the live node.
6. **Never re-launch while the previous unit may still be alive**; `running`
   means wait, `lost` means investigate first. The after-the-fact question
   "did the cut-off job finish, and is a re-run safe?" is
   `background-task-session-recovery`.
7. **Do not assume a timed-out turn's final answer was delivered.** Say so
   explicitly in the next report, and never restart or interrupt the bridge to
   clear a stuck turn — that is approval-gated and session-killing
   (`bridge-detached-self-restart`).

## Step 2d — Start later / run long: `schedule`, not a sleeping wait

For "run this at 05:00 after the self-update and tell me how it went", or any
job expected to outlive the wait budget, do not launch a unit that sleeps and
register it. Schedule it:

```bash
python3 ~/.claude/hooks/lib/detached_jobs.py schedule \
  --unit <job> --at "2026-11-03 05:00:00 Asia/Seoul" \
  --log "$HOME/.claude/state/<job>.log" --summary "<one line>" \
  -- bash /path/to/check.sh
python3 ~/.claude/hooks/lib/detached_jobs.py schedule ... --print -- <cmd>   # show the systemd-run line only
```

`schedule` builds the Step 1 recipe as a `systemd-run --on-calendar` transient
timer (HOME/PATH injected, output appended to the log, `EXIT=<rc>` last), then
has the wrapper call `detached_jobs.py notify --unit <job> --exit <rc>`: one
body-free spool record the bridge delivers to the owner as `🔔 ccc-node
[DetachedJob]` — **no ⏳ line, no wake**. The registry row carries
`scheduled_at`/`notify_on_exit`; until the timer fires the SessionStart sweep
lists the job as running with its ⏰ time (timer active — whether the log does
not exist yet or still holds an earlier run's output, #2778), not lost.
`--at` takes any systemd calendar spec (`systemd-analyze calendar "<spec>"` to
check it). Hand-written units get the same announcement by appending
`python3 ~/.claude/hooks/lib/detached_jobs.py notify --unit <job> --exit "$rc" --tier notice`
after their `EXIT=` line. Non-systemd nodes (Termux): `schedule` exits 3 —
use the `setsid`/`nohup` fallback with a sleep-until and the same `notify`.

**A reboot erases it (#2827).** The timer is transient: it lives only under
`/run/systemd/transient/` and is gone after any reboot — manual, unattended
`Automatic-Reboot`, a provider maintenance or a power cut — so the job never
runs and the owner's promised check silently does not happen (same property as
#2287 for `systemd-run` timers in general). Use `schedule` for waits that
cannot cross a reboot. For a wait that spans nights or days, use
`schedule --durable` (an absolute future `--at`): it writes the persistent
`.service`/`.timer` pair (`Persistent=true`) with the same `EXIT=`/`notify`
tail and removes it after the run. Writing unit files is a node configuration
change, so it needs the same approval as a hand-written persistent unit;
`--print` shows the files first. A row whose `--at` is a single instant records
`scheduled_epoch`, so the SessionStart sweep keeps it for a week after it was
due (not after it was registered) and a vanished timer shows up as `lost`; a
recurring spec keeps the registration-time week.

**Around a reboot: export, then restore (#2827).** `schedule` saves the exact
`systemd-run` argv it launched in the registry row (`launch_argv`: run time,
command, `Environment=`, `--user`), so the timer can be re-created after the
reboot from what is on disk:

```bash
DJ=~/.claude/hooks/lib/detached_jobs.py; SNAP=~/.claude/state/reboot-$(date +%Y%m%d)/timers.json
python3 $DJ export-timers --out "$SNAP"      # before: snapshot of jobs still waiting; exit 1 = some are not restorable
python3 $DJ restore-timers --from "$SNAP" --dry-run   # after: what would be launched, nothing changed
python3 $DJ restore-timers --from "$SNAP"    # re-create the missing timers and compare with the snapshot
```

- `restore-timers` replays the saved argv, so the job keeps the HOME/PATH it
  was scheduled with, not the restoring shell's. A timer that is still armed
  is `kept`, never launched twice; running it again is a no-op. Without
  `--from` it restores from the registry alone (an unplanned reboot).
- With `--from`, each unit is compared with its pre-reboot `systemctl cat`
  values (time, command, working directory, and `Environment=` by value, so
  one line with two assignments equals two lines); a mismatch is `differs`.
- Exit 1 means something needs a person: `missed` (the one-shot time passed
  while the timer was gone — it is not re-armed for a later time; run it by
  hand if still wanted, then `ack --unit`), `unrestorable` (a row scheduled
  before `launch_argv` existed, or one whose argv does not match its row —
  re-create it by hand from the `live` values in the snapshot), `failed`, or
  `differs`. Run the user-scope restore as that user. Timers made by a bare
  `systemd-run`, outside `schedule`, are not in the registry: list them with
  `ls /run/systemd/transient/*.timer /run/user/*/systemd/transient/*.timer`
  and save each `systemctl cat` yourself.

Two traps, both silent (#2710):

- **Tier.** A notice without a tier is `info`: the fleet receiver holds it for
  the next 09:00 KST digest and never mirrors it to 「한데」 on its own, so a
  job that ends at 09:30 is read the next morning. `schedule` therefore
  defaults to `--tier notice` (delivered at once, mirrored, not re-notified);
  bare `notify` keeps `info` for compatibility — pass `--tier notice` yourself.
  `--fail-tier action` raises only a non-zero exit. Tiers:
  `info|notice|action|critical`.
- **Non-root harness account.** System `systemd-run` fails with
  `Interactive authentication required`; `schedule` then says to retry with
  `--user`. `schedule --user` launches `systemd-run --user …`, records
  `scope=user`, and the sweep asks `systemctl --user` — without that an armed
  user timer reads as **lost** and invites a needless re-run. It warns when
  `loginctl` reports `Linger=no` (the timer dies at logout; `loginctl
  enable-linger` keeps it). A hand-made `systemd-run --user` unit is
  registered with `register --user` for the same reason; `register --user`
  also hands that scope to the bridge ⏳ wait it arms (#2728).
- **A ⏳ wait on a job a timer starts later (#2728).** Do not `register` a
  unit that only a `.timer` will start: use `schedule`, whose completion
  notice needs no wait. Until this was fixed the bridge asked only the system
  `.service`, found it inactive before the timer fired, and reported
  `Detached job lost (no EXIT marker)` within minutes while the job was fine
  (2026-11-09). If the conversation really must resume on such a job, arm the
  wait by hand and say what keeps it alive:

  ```bash
  (cd <ccc-node checkout> && bridge/venv/bin/python -m telegram_bot.core.external_wait_cli register \
    --source detached-job --unit <job> --log "$LOG" \
    --scheduled-at "<when the timer fires>" [--scope user] \
    --summary "<next step>" --timeout-seconds <seconds>)
  ```

  `--scheduled-at` makes the monitor treat an armed `<job>.timer` as "not
  started yet" instead of lost; `--scope user` asks `systemctl --user`. The
  wait budget still applies: above 6 h it is notify-only, with no ⏳ line.

When the scheduled check belongs to a tracked issue, mark the wait on that
issue too, so the fleet work board lists it under "waiting for a date" (#2914):
`python3 <ccc-node checkout>/scripts/ccc_issue_status.py set --repo <owner/repo>
--issue <n> --waiting date --due <YYYY-MM-DDTHH:MM> --node <this node> --next
"<what the check confirms, in Korean>"`.

**Default: a check that settles an issue is scheduled with `--issue
<owner/repo>#<n>` (#3186)** — the board reads issue comments, not notices, so a
check that only notified shows as 「결과 없음」 even when it passed. When the job
ends, `notify` posts a fixed-form verdict on that issue (EXIT, scheduled/actual
time, the `--result-file` line; on a public repo only EXIT and the times) and
the notice says whether it landed. A `register`ed job has no wrapper:
end it with `detached_jobs.py notify --unit <U> --exit $rc --issue <owner/repo>#<n>`.
Leaving `--issue` off a check that settles an issue needs a stated reason.

To put the job's actual outcome in the notice ("7일 중 6일 통과", "설치 완료",
the abort reason), have it write one line to a file and pass
`--result-file <path>`: the last non-empty line is appended as `· 결과: …`,
whitespace-collapsed and capped at 280 characters. Write a result, not a
body — no secrets, no log dumps.

## Receiving `<task-notification status=stopped>` — classify first

The watcher stopping is not the job failing (ccc-node #1267): a session or
bridge restart (#822), a dying poll loop, and a lost child all surface as the
same line. The only wrong move is acting on the notification alone — #1258's
near-miss was a finished 12/12 job about to be re-run because of it. Read the
registry instead; it is stateless, so no surviving watcher is required:

```bash
python3 ~/.claude/hooks/lib/detached_jobs.py list --json  # done/running/lost with real EXIT codes
python3 ~/.claude/hooks/lib/detached_jobs.py sweep        # human-readable, byte-capped
```

| verdict | meaning | action |
|---|---|---|
| `done`, `EXIT=0` | completed successfully | report success; `ack --unit <job>` |
| `done`, nonzero/absent EXIT | the work itself failed | inspect the log tail, then decide |
| `running` | work alive — only the watcher died | nothing to fix; optionally start a fresh watcher |
| `lost` | stale log, no EXIT marker | investigate unit/log before any re-run |

If the job was never registered, fall back to raw evidence: `journalctl -u
<job>.service -n 20` while the unit lives (`--collect` removes it afterwards)
plus the log's `EXIT=` marker — then register it so later notifications
classify cleanly. Re-running stays approval-gated whenever the command is
destructive or non-idempotent; a stopped notification never lowers that gate
by itself.

## Step 3 — Short synchronous variant

For a command you want isolated from the bridge but still want to wait on inline:

```bash
systemd-run --wait --pipe --collect bash -c 'cd <workdir>; <command>'
```

`--wait --pipe` streams output back and returns the real exit code — but your
session must stay alive; use Step 1 for anything long.

## Step 4 — Cleanup / re-run

```bash
systemctl reset-failed <job>.service 2>/dev/null || true   # clear a failed unit before re-using the name
systemctl stop <job>.service                               # abort a running job (approval-gated if the job is destructive)
```

Re-running under the same unit name **and the same log** is safe as long as you
`register` again right after the launch (#2740): a registration starts a new
record (the earlier run's `ack` no longer hides it), and when the log already
ends with the previous run's `EXIT=` line while the unit is running, that line
is recorded as history (`log_offset`) and only a marker written after it ends
the new run. A fresh log per run (`<job>-<date>.log`) is still the simplest way
to keep the evidence of each run apart.

## Safety

- This skill detaches *execution*, not *authority*: destructive or approval-gated
  commands still need owner approval before launch — detaching does not bypass gates.
- Detaching a wait does not license restarting the bridge or the session to
  clear a stuck turn; that stays approval-gated (Step 2c).
- Never put secrets in the unit name, command line, or log (unit cmdlines are
  visible in `systemctl`/journal); read keys inside the script from the node's env file, resolved at run time (`~/.hermes/.env` on most nodes, `/opt/ccc-node/bridge/.env` on others).
- Multi-user/rootless nodes: user services may need lingering
  (`loginctl enable-linger`) for the unit to survive logout; on non-systemd
  nodes (Termux) this skill does not apply — use `nohup`/`setsid` + log + EXIT
  marker as the fallback pattern.

## Verification

- Launch returns `Running as unit: <job>.service`
- Log file grows; `EXIT=0` appears at completion
- The job keeps running across a bridge/session restart (that's the point)
- `detached_jobs.py list` shows the job, and a later SessionStart reports it as
  `done`/`running`/`lost` even if this session is gone
- A `status=stopped` notification is answered from `list --json` without
  restarting or re-running anything
- A long wait was handed to a unit and the turn ended before the bridge's turn
  ceiling; the result was reported in a later turn from the log's `EXIT=` line
- `register --expect 20h` printed `bridge wait not armed … exceeds the wait
  budget` and no `⏳ Running detached` line appeared; `register --expect 90m`
  showed `⏳ … (up to 2h)`
- A `schedule`d job appeared as `🔔 ccc-node [DetachedJob] … EXIT=0` when it
  finished, without a ⏳ line beforehand
