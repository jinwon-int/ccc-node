# Reviews: who may approve, and what the relay helper checks

Read this when the helper refuses a review, when you are about to push to
another author's PR, when the PR has no checks, or when delegated approval
(#2137) is switched on. The normal path is in `../SKILL.md`.

## Who can still approve

- **Pushing to someone else's PR can delete the only remaining approver.**
  `jinwon-int/ccc-node` `main` sets `require_last_push_approval: true`, so
  the account that pushed last cannot approve that PR. Push a review fix to
  a `jinon86`-authored PR as `seoseo-ai` and both paths close: `seoseo-ai`
  is now the last pusher, `jinon86` is the author. Nothing can approve it,
  and `enforce_admins: true` means no bypass. Read the rule and count who is
  left *before* pushing:

  ```bash
  gh api repos/<owner>/<repo>/branches/main/protection \
    --jq '.required_pull_request_reviews.require_last_push_approval'
  ```

  Prefer a review comment, or carry the fix in your own PR. A one-line push
  is still fine when the PR is already blocked for another reason (failing
  required checks, draft) — there is no approval to lose yet.
- **Force-pushing the offending commit away does not undo it.** GitHub keys
  this rule to the *pusher*, not the commits: rewinding the branch to the
  author's own SHA still records you as the last pusher and the enqueue is
  refused with the same message. Verified 2026-09-19 on #1802.
  The ways out are (a) the original author pushes anything, even an empty
  commit, or (b) reopen the work as a PR you author, so the other account
  can review it. Keep the original commits (and their author metadata)
  when you do (b), and say in both PRs why the number changed.
- **One narrow exception, and it is not this one.** Some repos deny
  infrastructure paths (`scripts/`, `.github/`) at a required check on every
  branch and deliberately leave `enforce_admins` false, documenting the admin
  merge as the *intended* way in. That is a sanctioned hatch, not a bypass —
  see `infra-gate-admin-merge-discipline`, which also covers the trap that
  such gates exit before running their own tests. It applies only when the
  gate's own source sanctions it; absent that sentence, this rule stands.
- After approval, set the approval flag only on the one approved command.

## The relay helpers

**Relay gate (#3070 P1).** All four relay helpers (`approve-via-relay.sh`,
`approve-deployment-via-relay.sh`, `merge-via-relay.sh`,
`repo-hygiene-via-relay.sh`) reach the relay only as
`ccc-relay-gate <verb> <args>`; the relay half of each lives in
`scripts/relay/` and is installed on the relay node. A helper that exits
`69` with `ccc-relay-gate is not reachable` means the relay half is not
installed (docs/service-control.md "Relay gate") — stop and report it.
Never work around it with a raw `ssh <relay> bash …`: once the key is
pinned that is refused anyway, and before that it is exactly the
arbitrary-root path the gate closes.

Both relay helpers (`approve-via-relay.sh`, `merge-via-relay.sh`) default
to `--ssh-target relay`. A node without a `relay` ssh alias must pass the
credential-holding node explicitly (or export `CCC_RELAY_SSH_TARGET`) —
observed 2026-09-05 on a node whose ssh config names the relay node by its
own hostname alias, not `relay`.

**What `approve-via-relay.sh` verifies, direction A (`--review-profile seoseo-ai`).**
The helper runs `gh` on the relay node with the isolated `seoseo-ai` profile
config — credentials never leave the relay node and are never printed,
copied, or switched.
It fail-closes unless the remote actor is `seoseo-ai`, the open default-
branch PR is authored by `jinon86`, `seoseo-ai` is the requested reviewer
(request it with `gh pr edit --add-reviewer seoseo-ai` when missing), the
head matches `--expected-head` exactly, the PR is mergeable, and every
reported check on that head is successful. `--operator-approved` records
the fresh user authorization for this exact PR and head. After approval,
`jinon86` (the local account) merges normally in step 6 of `../SKILL.md`.

**Direction B (`--review-profile jinon86`).**
It runs `gh` on the relay node with the root-owned `jinon86` config and fail-closes
unless the remote actor is `jinon86`, the open default-branch PR is authored
by `seoseo-ai` with `jinon86` requested, the head matches `--expected-head`
exactly, the PR is mergeable, and every reported check on that head is
successful. The approval is commit-bound and the credential never leaves
the relay node. The helper is idempotent per actor and exact head: a re-run
reuses an already-recorded exact-head approving review instead of posting a
duplicate, and success is judged from that recorded review — `reviewDecision`
reads `null` on repos whose branch protection requires zero approving
reviews (#1714), so only an explicit `CHANGES_REQUESTED` fails verification.

## A PR without checks

**A PR without checks cannot get this review (#3310).** In both directions
the helper refuses a head with no reported checks (`GitHub reported no checks
for the exact head`). In a repository without CI that never changes, so count
them before you ask the owner for "merge after the relay review":

```bash
gh pr view <n> --repo <owner/repo> --json statusCheckRollup --jq '.statusCheckRollup | length'
gh api repos/<owner>/<repo>/actions/workflows --jq .total_count   # 0 = no CI in this repository
```

No checks but workflows present usually means CI has not registered yet: wait
and read again; if it stays at `0`, treat the PR like one without CI. Then
tell the owner and offer what can be done instead: a merge without the relay
review on the evidence recorded in the PR, a read by another session before
deployment, or adding CI first.

## Delegated approval of docs/test-only PRs (#2137) — off until the owner announces it

While it is off, skip this and ask the owner as usual. Once the owner has said it is on, a PR that
changes only documents and tests may first go to the relay gate:

1. Put `<!-- delegated-approval:v1 author-node=<this node> -->` alone on a line of the PR body.
2. Once the checks are green, run in the background
   `bash "$RELAY_FLOW_DIR/approve-delegated.sh" --repo … --pr <n> --expected-head "$head_sha" --wait 25`.
   The gate asks another node to read the diff and approves when that node passes it. Do not ask a
   node or the owner for that review yourself.
3. Exit `0`: approved, land it as usual, pinned to the head. `review-failed`: read the findings; a
   fix is a new head and a new run. Any other answer: ask the owner.

When the owner answers 「위임 멈춤」, or `hold` to a delegated PR, run
`approve-delegated.sh --stop hold --node <this node>` at once. Only the owner has it switched on
again. Rules and refusal codes: `docs/delegated-approval-gate.md`.

