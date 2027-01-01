---
name: gh-ci-wait
description: Use when you pushed or opened/updated a PR and would say "I'll continue once CI is green/failed" — register a durable CI wait; the promise is real only with a wait_id. Also use to triage a SessionStart `⚠ 미완 약속` block (never re-register active `⏳` waits; dropped ones branch on skip_reason).
---

# gh-ci-wait — durable GitHub CI wait (#740)

A natural-language "I'll continue once CI finishes" creates **nothing** —
the turn ends and nobody watches GitHub. The promise only becomes real when
you register a durable wait and receive a `wait_id`.

## When to use

- You pushed or opened/updated a PR and the next step depends on the CI
  outcome (merge, address failures, re-review).
- You are about to tell the user "I'll continue when CI finishes".
- You enqueued a PR (`--source merge-queue`) or wait on a build/TestFlight/
  release Actions run (`--source actions-run`).

This is the **default** way to wait, not a fallback (#2603): only a registered
wait shows the `⏳ Waiting for results · …` line in Hande/Matrix (#2590) and
resumes the conversation after the session is gone. Background watchers
(`ci-watch.sh`, `merge-queue-watch.sh`, `gh run watch`) show nothing to the
owner — use them only when registration fails, and never alongside a wait for
the same head (both would continue the work).

Do NOT use it for sleeps/heartbeats inside the current turn, and never for
merge/deploy/release actions themselves — CI green never auto-approves
those; the continuation turn must ask for the usual approvals.

## Register (inside the turn)

**Danso:** use the command in the AGENTS.md section "Waiting for CI or a merge
queue", not the command lines in this file. Danso tools start with an
empty environment, so those lines can fail. The options are
the same, and the same prefix runs `list`, `cancel` and `ack`. If AGENTS.md has
no such section, do not promise to continue by yourself. If registration fails,
keep to the polling limits in AGENTS.md: a background watcher dies with the tool
call.

```bash
for d in /opt/ccc-node "$HOME/ccc-node"; do [ -x "$d/bridge/venv/bin/python" ] && break; done
(cd "$d" && bridge/venv/bin/python -m telegram_bot.core.external_wait_cli register \
  --repo owner/name --pr <number> --head-sha <exact-head-sha> \
  --summary "<one-line next step>")
```

Keep the first line and the venv path. The module is installed only in the
bridge venv, so a bare `python` or `python3` fails with `command not found` or
`No module named 'telegram_bot'` (10 nodes, 84 times in 30 days, #2907).
`list`, `cancel` and `ack` take the same prefix.

- Pin the **exact head SHA** you mean (`git rev-parse HEAD`, or
  `gh pr view <n> --json headRefOid --jq .headRefOid`). A newer push supersedes
  the wait — it will never report stale CI as your result.
- **Never reconstruct the SHA from an abbreviated prefix you saw in output.**
  Read the full 40 hex from the command above. A wait registered against an
  invented SHA is accepted and then never fires, so the promise looks kept and
  silently is not.
- After **every push or PR head update**, re-read `headRefOid` and register a
  new wait for that SHA before promising another continuation. A wait is
  one-shot and exact-head-bound: the old `wait_id` never follows the new head,
  even when the PR number and promised next step are unchanged.
- `--summary` is **required** (#3247): the one-line, body-free next step (no
  secrets, no logs). It becomes the continuation prompt: write it so future-you
  can act on it (e.g. "squash-merge PR #123 when green" or "inspect failing
  checks and fix"). An empty summary is refused with rc `2` — it used to
  register `ok` and then end as `NOT continued — no next step was recorded`.
- **Next step needs an approval? Still write it.** Merging into a repo that
  deploys on merge, a release, an environment approval: the summary names the
  approval you will ask for, e.g. "CI green → ask the owner to approve merging
  PR #123 (deploys on merge)" or "if red, fix; if green, ask for the merge
  approval". The resumed turn asks; CI green never approves anything (above).
  Leaving the summary empty does not make the step safer — it only stops the
  conversation from asking.
- `--no-resume 1` is the explicit opt-out: the result is announced to the
  conversation (`Registered without auto-continue`) and the session is **not**
  resumed. Use it only when nothing should follow (the owner said they will
  take it from there); the summary is then optional and shown as a note.
  A `--no-resume` wait is not a dropped promise at SessionStart.
- Optional `--timeout-seconds` (default 6h).
- **After enqueueing into a merge queue, add `--source merge-queue`.** A queue
  that drops a PR (its speculative group run failed) leaves it OPEN, approved,
  and with unchanged checks, so the default check-rollup wait never wakes on
  it. The merge-queue wait ends `merged`, `evicted` (the wake names the failed
  merge-group run id — `gh run view <id>` it, classify the failing job, and
  re-enqueue an unchanged approved head only for an unrelated flake), or
  `closed`. Register right after the enqueue mutation; a PR never seen in the
  queue is reported `evicted` with `reason=never-enqueued` after a short grace.

On success the CLI prints `{"ok": true, "wait_id": "..."}`.

## Actions run 대기 (#2590)

When the next step waits on a **GitHub Actions workflow run** rather than a
PR — a dispatched build, an AAB/IPA bundle, a TestFlight or release upload —
register the run itself instead of polling it with a background loop that
dies with the turn (and that no status line ever shows):

```bash
for d in /opt/ccc-node "$HOME/ccc-node"; do [ -x "$d/bridge/venv/bin/python" ] && break; done
(cd "$d" && bridge/venv/bin/python -m telegram_bot.core.external_wait_cli register \
  --repo owner/name --source actions-run --run-id <databaseId> \
  --summary "<one-line next step>")
```

- Take the run id from `gh run list --workflow <file> --limit 1 --json databaseId`
  (or the URL `gh workflow run` prints). The CLI resolves the run through `gh`
  and fails closed when it does not exist; workflow name, run number, and head
  are recorded for display. `--head-sha` is optional and must match the run.
- Outcomes: `success` (conclusion `success`/`neutral`), `cancelled`, `failure`
  (any other conclusion — the resumed turn sees `conclusion=<value>`).
- A run held by an environment approval (`status: waiting`) is **not**
  terminal: the wait stays open and the status line reads
  `(awaiting approval)`. Approving the deployment is still a separate,
  fresh-approval release action — the wait never approves anything.
- Polls back off to 2 minutes; the default 6h timeout bounds a run nobody
  approves.

**Re-verify these before relying on them.** Every value above is pinned to the
CLI's source, not to memory — the CLI is a separate component and may move:

| Claim | Check |
|---|---|
| `--timeout-seconds` default 6h | `grep -n 'DEFAULT_TIMEOUT_SECONDS' bridge/core/external_wait_monitor.py` → `6 * 60 * 60` |
| success shape `{"ok": true, "wait_id": ...}` | `grep -n '"wait_id": wait_id' bridge/core/external_wait_cli.py` (the `_emit` block) |
| one-shot, exact-head-bound | `grep -n 'TERMINAL_SUPERSEDED\|head_sha' bridge/core/external_wait_cli.py` — a newer head finishes the old wait as superseded |
| `route-unavailable` token | `grep -n 'route-unavailable' bridge/core/external_wait_cli.py` |
| `--summary` required unless `--no-resume 1` (GitHub sources) | `grep -n 'def _promise_of\|SKIP_NO_RESUME' bridge/core/external_wait_cli.py bridge/core/external_wait_monitor.py` |
| `--source merge-queue` and its `merged`/`evicted`/`closed` outcomes | `grep -n '_SOURCE_ALIASES\|_poll_merge_queue' bridge/core/external_wait_cli.py bridge/core/external_wait_monitor.py` |
| `--source actions-run`, its terminal mapping, `waiting` not terminal | `grep -n 'actions-run\|def actions_run_terminal\|ACTIONS_RUN_' bridge/core/external_wait_cli.py bridge/core/external_wait_monitor.py` |

If a check disagrees with this table, the CLI is authoritative — fix this file,
do not work around it.

## After registering

- Tell the user the `wait_id` and timeout in one short line, then end the
  turn normally. The bridge watches GitHub, notifies the conversation on
  terminal state, and continues with your summary as a bridge-owned
  `external_event` turn.

## After the terminal wake

- The wait resumes exactly one CI-result turn; it does not chain unrelated or
  subsequent work bundles by itself.
- Handle the exact-head result named in the event. If more already-authorized
  work remains afterward, use `$bridge-yield-continue` to register the next
  bundle before ending the wake turn.

## When CI failed

1. Run the read-only summary first. It prints the failed step, test names and
   error lines, and says whether the same test also failed on other branches:

   ```bash
   python3 <ccc-node checkout>/scripts/ccc_ci_fail.py OWNER/REPO --pr <n>   # or --run <id>
   # 0 cause read · 1 no failed job · 3 something could not be read
   ```

   After a queue eviction pass the failed group run with `--run`: the PR's own
   checks are still green.
2. `3`, or an empty log from any other command, means "not read", never "no
   cause". `gh run view --log-failed` prints nothing and exits 0 on some gh
   versions, so do not hide its errors or trust its silence.
3. Do not re-run before you have read the cause. If another branch failed on the
   same test, look for its issue or PR first instead of investigating again.
4. A re-run that needs an approval (a TestFlight or release job) still needs it.

## If a wait does not fire

A `wait_id` proves the wait was **stored**, not that a monitor is polling it.
The CLI never asks the bridge: with `CCC_EXTERNAL_WAIT_ENABLED=0` the monitor
is not started, registration still prints `{"ok": true, ...}`, and nothing
ever fires.

When the checks are visibly terminal and no wake came:

1. Read the wait's `next_poll_epoch` in the registry file (`waits.json`; `list`
   does not print it) twice, more than one poll interval apart — polls back off
   to 5 minutes. If the value moved, the monitor is polling. One read proves
   nothing. (A local-task or notify-only wait keeps its deadline in that field
   and never moves; this test is for PR, merge-queue and Actions-run waits.)
2. If it did not move, look in the bridge log for `External-wait monitor
   disabled` before blaming GitHub. Read the registry file only — never edit it
   (see the `ack` note below).
3. Re-read the live state and act on it yourself. If you register a
   replacement wait from another conversation or route, `cancel` the original
   first: two live waits on one head would both continue the work.

Source: `grep -n 'CCC_EXTERNAL_WAIT_ENABLED' bridge/core/bot_lifecycle.py
bridge/core/matrix/bot.py` (the flag is read where the monitor starts, not in
`external_wait_cli.py`) and `grep -n 'next_poll_epoch' bridge/core/external_wait.py`.

## If registration fails (rc != 0)

Never claim auto-resume anyway. Either:
1. run the deterministic watcher in the background and act on its exit code
   — never a hand-rolled `until … grep` loop:

   ```bash
   # ci-watch.sh ships with the gh-pr-flow skill; <skills-dir> is the directory
   # this skill was installed into (the runtime's skills root).
   bash "<skills-dir>/gh-pr-flow/ci-watch.sh" --repo <owner/repo> --pr <n> --head <exact-head-sha>
   # 0 green · 10 failed (names the checks) · 11 merged · 12 closed · 13 head moved · 20 timeout · 3 gh/API error
   ```

   `20` (timeout) and `3` (gh/API error) are not a verdict on the checks:
   re-read the PR's live state once, then register a wait again or re-run the
   watcher. Never treat either as red or as green.

   Two ad-hoc loops on 2026-10-02 never reported "green": their exit test
   grepped `'"pending":0,"bad":0,"total":N'` in `gh --jq` output, but gh
   sorts object keys alphabetically, so the pattern could not occur and the
   loops reacted to FAILED/MERGED only (#2113, #2120 — the operator noticed
   first). `ci-watch.sh` computes one verdict word inside jq and pins the
   head, so a newer push ends the watch as `superseded` instead of reporting
   a stale rollup. It reports green only once every required context of the
   base branch is present and successful, not merely when nothing is pending
   (#2200). Or
2. say plainly that auto-resume is unavailable and the user should ping you
   when CI ends.

`route-unavailable` means the bridge could not bind this conversation —
do not retry blindly more than once. Source:
`grep -n 'route-unavailable' bridge/core/external_wait_cli.py` (emitted when
`resolve_active_route` returns `None`, i.e. there is no single active route).

When you fall back to a foreground watch, you own the tracking that the wait
would have done for you. Re-read the PR's live state (`gh pr view <n> --json
state,mergeStateStatus`) before any irreversible step — a long watch can end
after the PR already moved, and acting on a stale in-head picture repeats work
that is already done.

## Resuming a dropped promise at SessionStart

The SessionStart hook injects a `⚠ 미완 약속` block after a session timeout,
bridge restart, Telegram reconnect, or multi-bundle work that ended early. It
has two halves, and they need **opposite** actions:

**`⏳ 아직 대기 중`** — registrations that are still live (no `skip_reason`).

- **Do NOT re-register.** The wait is alive; a second registration just creates
  duplicate polling against the same head. This is the counter-default move —
  the instinct on seeing a pending list is to re-arm everything.
- Confirm the condition is genuinely still pending (CI still running).
- If a wait has outlived its plausible window (say >4h), investigate whether the
  external system is stuck rather than registering another one.
- Otherwise leave it alone; it self-resolves on its next poll.

**`⚠ 알림은 갔으나 이어가지 못한`** — the notification fired but the
continuation never ran. Each entry carries a `skip_reason`. Branch on it:

- `session_moved` — the session ended before the condition completed. This says
  nothing about whether the external event succeeded. Open the PR, read the
  **current** CI status, and act on what you find now: if it is green and
  mergeable, proceed manually (subject to the usual approvals); if it is still
  pending, register a fresh wait for the **current** head SHA.
- `no_promise_recorded` — the wait was registered with no next step (before
  `--summary` became required, #3247), so nothing could continue. Read the
  **current** state of the PR or run, do the step the conversation was heading
  for (asking for any approval it needs), then close the row with `ack`.
- any other `skip_reason` (route/provider/user mismatch) — do not re-register
  blindly. Inspect the live registry with `... external_wait_cli list` and
  confirm the route metadata is restorable first. Re-registering onto a broken
  route reproduces the same drop.
- `notify_failed` — listed under its own heading, **`⚠ 알림조차 전달되지 못한`**:
  the result was known but the notification could not be delivered (about 36
  minutes of retries with growing delays, then it gave up), so the owner saw
  nothing and nothing continued. Treat it like `session_moved`: read the
  **current** state of the PR, run or job, act on it, and tell the owner what
  happened — they were never told. Then close the row with `ack`. Do not
  re-register a wait for something that already finished.
- **Already fulfilled** (an earlier session did the promised step by hand) —
  verify the evidence (merge commit, branch deleted, result comment), then close
  the row with `... external_wait_cli ack <wait_id> --note "<evidence id>"`. It
  sets `wake.resumed=true` plus a `manual_ack` stamp and keeps the terminal
  state; it refuses monitoring waits (use `cancel`). Never hand-edit
  `waits.json` — the CLI takes the registry's cross-process lock, a raw edit
  can be overwritten by the running bridge. A PR-less promise (detached job,
  local task) that was **re-registered and resumed** under the same source and
  summary is hidden automatically; no ack needed.

Before acting on any of these entries, remember they are **inherited claims**
written before the session boundary: check each one against the live state
(PR, run, branch) as it is now, not as it was when the entry was written.

**Verification:** the next SessionStart should not re-surface the same promises.
If one does, check whether its `skip_reason` changed or the registry entry
leaked, and audit `external_wait_cli list` against what SessionStart printed.

## User controls

- The user sees waits with `/waits` and cancels with `/cancelwait <wait_id>`.
- You can inspect with `... external_wait_cli list` and cancel with
  `... external_wait_cli cancel <wait_id>` when a wait you own is obsolete.
