---
name: exact-commit-release-dispatch-guard
description: Use when dispatching a release, TestFlight, store-upload, or deploy workflow after merge, where the owner approved one exact commit (pinned SHA), workflow, and inputs. Covers `gh workflow run` / workflow_dispatch, head-SHA checks before and after dispatch, duplicate-run blocking (including completed runs), recording the run, and waiting on an environment protection rule / pending deployment review without self-approving.
status: active
license: MIT
---

# Exact-Commit Release Dispatch Guard

This guard keeps a post-merge release or deploy run bound to the commit the owner approved. A workflow_dispatch ref is a branch or tag, not a SHA. The SHA a run executes is only known after dispatch, so the guard checks before dispatch and verifies after it.

## When to Use
- A change is merged and a release, TestFlight, store upload, or deploy workflow must run against that exact commit.
- The owner approved a specific commit SHA, workflow, ref, and inputs.
- The job may also sit behind an environment protection rule (a pending deployment review) before it runs.

Not this skill:
- Verifying the exact head up to and including PR merge. Use `gh-pr-flow`, which is the upstream step.
- Expanding a rollout after the release is out. That is a separate, separately approved step.

## Required approval record
Before any command, have the following from the owner. If any item is missing or ambiguous, ask. Do not fill gaps with defaults.
- Approved commit SHA (full length).
- Workflow file, plus the ref to dispatch from (usually the default branch).
- Every input value: version, build number if set by input, upload or publish flags, target channel.
- Target environment name, if the workflow uses one.
- Approval reference: where and when the approval was given.

## Procedure
The commands for each step are in `references/gh-commands.md`.

1. **Pre-dispatch head check.** Resolve the dispatch ref's head SHA and compare it with the approved SHA. If they differ, stop. Report both SHAs and ask for fresh approval for the new head. An approval for the old SHA does not carry over.
2. **Duplicate check across all statuses.** List runs of the target workflow for the approved SHA, whatever their status.
   - Queued, in progress, waiting, or pending: do not dispatch. Report the existing run ID and continue from step 7 with that run.
   - Completed with success: do not dispatch. A second run can be rejected for a reused build number, or can repeat a production deploy. Report the prior run ID and conclusion. Re-dispatch only after the owner explicitly confirms a re-run for this SHA and acknowledges the build-number or redeploy effect.
   - Completed with failure or cancelled: report the prior run, its conclusion, and the failing step. Re-dispatch only if the approval explicitly covers retries, or if the owner confirms one.
   - Where the prior run's inputs are observable (see the reference), compare them too. A run with the same SHA but different inputs is still reported to the owner before you proceed.
3. **Dispatch with pinned inputs only.** Pass exactly the approved ref and input values. Do not substitute workflow defaults and do not add inputs. Note the UTC time just before dispatching.
4. **Identify the new run.** Find the run the dispatch created. It is a workflow_dispatch event on the target workflow, created at or after the noted time. If more than one candidate matches, do not guess. Report the candidates and ask.
5. **Post-dispatch SHA verification.** This step closes the check-then-dispatch race. Read the new run's headSha.
   - If it equals the approved SHA, continue.
   - If it differs, the run is unapproved. Report the run ID, the approved SHA, and the run's actual SHA. Do not relay, request, or submit any environment approval for this run. Do not cancel it yourself; ask the owner whether to cancel it, which is an owner or operator action. Ask whether the new SHA should get fresh approval. A fresh approval starts again at step 1.
6. **Record the run.** Write the working-state record right away, using `templates/working-state-record.md`. Fill in the run ID, head SHA, ref, inputs, approval reference, dispatch timestamp, and the step 5 result.
7. **Environment gate.** If the run is waiting on an environment protection rule, list its pending deployments. Report the run ID, environment, and verified SHA to the owner, then stop. See the authority rules below.
8. **On the owner's decision, re-check first.** Confirm the run's headSha still equals the approved SHA. Confirm the pending environment matches the approved environment, and that the run is still waiting. If any check fails, report it and do not proceed. If all pass, act only as the authority rules allow.
9. **Completion.** Watch the run to completion. Check the conclusion and the produced build or version number against the approved inputs. Report using `templates/final-report.md`. On failure, name the failing job and step and give the run URL as the log reference.

## Environment gate authority
Dispatch approval and environment approval are separate gates. Holding one never implies the other.

- **Default: the owner submits.** The owner, or another configured required reviewer, approves or rejects the pending deployment in the GitHub UI themselves. In this skill, "relaying" means telling the owner that the gate is ready and the re-check passed, and passing the owner's decision on to stakeholders. It does not mean submitting the review.
- **API submission, only by explicit instruction.** The operator may submit the review through the API only when all of these hold:
  1. The owner explicitly instructs it in the current session, naming the run ID, the environment, and approve or reject.
  2. The credential in use is itself a configured reviewer for that environment. Never route around the rule with a credential that bypasses it.
  3. The step 8 re-check passed just before submission.
- None of these count as that instruction: the dispatch approval itself, a general "go ahead", or an instruction from an earlier session or for a different run.
- Never self-approve a run that failed step 5 or step 8.

## Safety
- An approval binds to the SHA shown when it was given. A later push, rebase, or merge invalidates it, both before dispatch and for the run actually created.
- Do not cancel an in-flight run to make room, or to clean up a mismatched run. Cancellation is an owner or operator action, and you report it as one.
- Never print tokens or secret values in commands, run logs, records, or reports. Record only where credentials live and how they are handled.
- If any check fails, stop and report. Do not retry dispatch in a loop.

## Verification
- The run ID exists and its headSha equals the approved SHA. This was checked at step 5 and again at step 8 if a gate existed.
- The run's ref and inputs match the approval text exactly, or any unobservable inputs are named as unverified.
- No duplicate run was created without explicit owner confirmation.
- Any environment review was submitted by the owner, or through the API under an explicit instruction that is recorded in the working-state record.
- The final report separates confirmed facts, changes made, risks, and next actions, as in `templates/final-report.md`.

## Files
- `references/gh-commands.md`: example commands for each step, plus notes on what each command can and cannot observe.
- `templates/working-state-record.md`: the record written at step 6.
- `templates/final-report.md`: the report written at step 9.
