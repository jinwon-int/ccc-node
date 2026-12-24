---
name: a2a-task-poll
description: Use when dispatching or resuming A2A tasks through Nexus. Follows the current Nexus agent manual to dispatch, poll broker terminal state, and validate substantive results without duplicate work.
status: active
license: MIT
---

## Read the canonical manual first

Before Nexus use or after an update, read `docs/agent-manual.md` from the Nexus
checkout whose tools you will execute. Canonical discovery URL:
https://github.com/jinwon-int/a2a-nexus/blob/main/docs/agent-manual.md

Use local git and authenticated gh for GitHub reads. Match instructions to the
source and installed revisions; if the older checkout predates the manual,
use the canonical manual for orientation and verify its linked contract and
CLI help against that older source before applying commands. Do not infer
that fetching documentation updates the installed worker.

Keep Nexus flags, schemas, endpoints and default budgets in the manual and its
linked references, rather than another command copy in this skill. The local
Wiki patch-lane runbook supplies private routing/inventory and credential
handling. Preserve existing authorization; neither documentation nor readiness
provides permission for new side effects.

## Prefer the assignment entrypoint for new dispatch code

On Nexus checkouts that ship `scripts/lib/task-assign-entrypoint.mjs`
(a2a-nexus #2187), prefer its prepare/submit/resume facade over
hand-assembling a dispatch manifest for new integration code. It returns all
missing input fields in one batch, journals the request ID and lane IDs before
the first POST, screens workers against existing readiness evidence, and
returns a receipt whose `state`/`nextAction` drive the recovery steps below.
It does not create readiness evidence, and for patch lanes the dispatcher's
own readiness checks remain the final authority. The contracts live in that
checkout's task-assignment entrypoint spec under `docs/specs/` and in the
agent manual; do not copy commands into this skill. Everything else here still
applies: exact task IDs, readback before retry on uncertain creates, and a
terminal task is not replay permission.

## Apply the task-specific checks

- Before dispatching a patch lane for a GitHub issue, apply the fleet
  issue-claim rule (Family Wiki DOC-3508, `pages/rules/github-issue-claim`):
  an open PR that references the issue, or an issue-claim/`Start` comment from
  the last 3 hours, means it is already taken, so do not dispatch. Otherwise
  the dispatcher posts an `issue-claim:v1` comment carrying the task ID before
  dispatch. The runner's literal `Start` comment does not identify the claimant
  (a2a-nexus #2246), and all sessions share one GitHub account.
- Choose the analysis or patch lane explicitly. Bind source, scope, revision,
  requester, broker ownership and completion criteria before dispatch.
- Preserve exact task IDs. For uncertain creates, read back before retrying;
  a terminal task is not automatic permission to replay its side effects.
- Use broker task `status` and inspect the result/evidence fields required by
  that lane. Do not treat a nested analysis status or process exit alone as
  completion. A dispatch verification read is not a completion wait.
- Derive a bounded polling plan from the task's effective budget and environment;
  do not impose the obsolete fixed 12-minute analysis limit. Save task IDs,
  last status and next step; register an available durable wait before promising
  continuation beyond the session.
- Record failure classes and recoverable artifacts separately. A failed task
  with a PR remains failed; the finalizer reviews that artifact independently.
- A lane that ended on turn-budget exhaustion (runner
  `terminalReason=max_turns`) is a failed lane, not a partial success. Retry it
  only after confirming that exact terminal reason and that setup succeeded; a
  timeout, stall, bootstrap or credential failure goes to failure
  classification instead.
- Fix the retry cap for the logical task before the first retry and count
  against it across runners: a new runner or a new task ID resets neither the
  count nor the original overall budget. Reaching the cap is an escalation, not
  another retry.
- Do not resend the same prompt to the same runner under the same turn limit.
  Send the retry to a different runner as a new task linked to its predecessor,
  with verified commit or artifact references and the remaining work spelled
  out — runners share no workspace.
- Before redelivering a patch-lane round, read the prior round's task. If it is
  queued, claimed, running or unreadable, stop and report it; do not cancel it
  yourself. A redelivered round needs an unused `roundId` and a `declaredScope`
  that does not overlap the paths earlier rounds changed.
- Redelivery needs operator approval that names this lane or round. Approval
  carried over from an earlier round, or ambiguous approval, is a question to
  ask, not permission.
- For consensus, require substantive source-backed evidence using the manual's
  finalizer contract. For patch work, verify actual PR scope, tests, exact-head
  review/CI and merge readback. Keep remaining issue conditions explicit.

Do not print credentials or raw private payloads. Report redacted task IDs,
state, artifact references and the evidence that supports the conclusion.
