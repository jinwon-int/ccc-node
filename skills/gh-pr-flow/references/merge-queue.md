# Merge queues in detail

Read this when the queue dropped a PR, an entry hangs in `AWAITING_CHECKS`,
someone used `gh pr merge` on a queued repo, or you want to switch a queue on.
The enqueue command itself is in step 6 of `../SKILL.md`.

**Merge queues: `jinwon-int/ccc-node` `main` (since 2026-09-13),
`jinwon-int/fleet-skills` `main` (since 2026-09-17), and `jinwon-int/piri`
`main` (observed 2026-09-21).** Each has a `merge_queue` ruleset rule, so plain
`gh pr merge` is refused ("the merge strategy for main is set by the merge
queue") — including by the relay merge helper. Do not treat this list as
closed: it is a per-repo ruleset that anyone can enable, and `piri` was found
only when `gh pr merge --squash --delete-branch` failed mid-batch. Confirm
before merging rather than after:

```bash
gh api repos/<owner>/<repo>/rulesets --jq '.[].id' | while read -r id; do
  gh api repos/<owner>/<repo>/rulesets/"$id" --jq '[.name,([.rules[].type]|join(","))]|join(" | ")'
done
```

**Pin the approved head when you enqueue.** `expectedHeadOid` makes GitHub
refuse the enqueue when the PR head is no longer the commit that was reviewed.
Without it the queue takes whatever the head is at that moment: on a repo that
does not dismiss stale approvals, a push made after the approval would land
under the old approval. That is the setting on `fleet-skills` and
`seoyoon-family-wiki` (`dismiss_stale_reviews: false`, read 2026-11-29);
`ccc-node` dismisses them, so there the approval disappears instead. Check a
repo with `gh api repos/<owner>/<repo>/branches/<base>/protection --jq
.required_pull_request_reviews.dismiss_stale_reviews`, and pin the head either
way — it costs one argument.

**Watch for eviction, not just for MERGED.** When the speculative group run
fails, GitHub drops the queue entry silently: the PR stays `OPEN`/`CLEAN`
with its approval intact and nothing on the PR changes, so a watch that only
polls `state` waits forever (2026-10-02, ccc-node#2113 — evicted by a flaky
shard test, noticed by the operator, not the watch). `merge-queue-watch.sh`
polls the PR and the repo's `mergeQueue` entries together and exits on the
first terminal event: `0` merged, `10` evicted (it names the failed
`gh-readonly-queue/<branch>/pr-<n>-…` run and its failing jobs), `11` closed
unmerged, `12` never enqueued, `20` timeout. The queue deletes the entry the
moment it squash-lands, so an empty entry is re-confirmed against the PR state
(`--settle-tries`, default 3 × 5 s) before it becomes `10`/`12` — a PR that
merged between the two reads reports `merged` (#2208, pr-shepherd#154). The
registered `--source merge-queue` wait applies the same terminal rules; when
you fall back to the script, run it in the background and
act on the exit code; on `10`, classify the failing job first — an unrelated
flaky test means re-enqueue the same approved head (and record the flake on
its issue); a real failure means push the fix, get fresh exact-head approval
for the new head, then re-enqueue, as with any other push.

GitHub records why it dropped an entry in the PR timeline — read it before
guessing from the runs:

```bash
gh api graphql -f query='query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n){
  timelineItems(itemTypes:[REMOVED_FROM_MERGE_QUEUE_EVENT],last:5){nodes{... on RemovedFromMergeQueueEvent{reason createdAt}}}}}}' \
  -F o=<owner> -F r=<repo> -F n=<n> --jq '.data.repository.pullRequest.timelineItems.nodes'
```

Values seen in the fleet: `failed_checks` (ccc-node#2113), `checks_timed_out`
and `manual` (a2a-nexus#2500), and `merged` for a normal landing.

**Never call `gh pr merge` on a queued repo — with any flag.** The merge
strategy message is informational: gh goes on to enqueue, and on an older gh
`--delete-branch` then removes the head ref, which closes the PR and drops the
queue entry (gh 2.45.0, a2a-nexus#2500, 2026-11-06). A newer gh refuses the
flag instead (see below) — what happens depends on the node's gh version, so
the rule does not. Land only with the GraphQL mutation in step 6 of `../SKILL.md`. If it
has already happened: push the same commit again, `gh pr reopen <n>`, and
enqueue over GraphQL — the exact-head approval survives the reopen; the checks
re-run on the re-push, so wait for them before enqueueing.

**The enqueuing identity must be able to start workflows.** An enqueue made
with the repository `GITHUB_TOKEN` — an `auto-merge.yml` running `gh pr merge
--auto` under `github.token` — produces a `merge_group` event that starts **no**
workflow runs (GitHub never triggers runs from `GITHUB_TOKEN`-made events), so
the required checks stay pending and the queue drops the PR at its timeout:
a2a-nexus#2500 sat 63 minutes as `AWAITING_CHECKS` with zero group runs
(a2a-nexus#2501). Diagnose with `gh run list --event merge_group` filtered on
`pr-<n>`: an entry in `AWAITING_CHECKS` and no run means this cause — re-enqueue
as a user (local `gh`, relay helper) at once instead of waiting. Rulesets do
not have to carry the word *queue* in their name (a2a-nexus's is
`a2a-nexus-main-required-checks`); the merge-strategy message is the signal.

Enqueue needs the head up to date and its checks green; a stale `BEHIND` head
goes through the update-branch loop in `merge-state.md` first.

**A queue merge does not clean up the head branch, and `--delete-branch`
must never be used to make it.** Whether `gh pr merge -d` is refused on a
queued repo depends on the gh version, and fleet nodes do not all run the same
one. gh 2.45.0 printed `! The merge strategy for main is set by the merge
queue`, then **enqueued the PR and deleted its head branch in the same
second** — a2a-nexus#2500's timeline reads `added_to_merge_queue` → `closed` →
`head_ref_deleted` → `removed_from_merge_queue` within three seconds, and an
approved PR was closed unmerged (ccc-node#2685). gh 2.96.0 carries the message
``Cannot use `-d` or `--delete-branch` when merge queue enabled`` and a refusal
was seen on 2026-11-28 (ccc-node#2965). Do not rely on the refusal: a node with
an older gh closes the PR. Cleanup therefore falls entirely to the repo's own
`delete_branch_on_merge` setting — which is off on `ccc-node`:

```
ccc-node  delete_branch_on_merge=false     piri  true     fleet-skills  true
```

So every queue merge on `ccc-node` leaves its head branch behind (the repo
carries 95 remote heads as of 2026-09-21), while the same flow on `piri`
self-cleans and looks like the queue handled it. Do not generalise from one
repo. A direct `gh pr merge --squash --delete-branch` deletes regardless of
the setting, which is why this only bites on queued repos. Verify and delete
explicitly, per step 7 of `../SKILL.md`:

```bash
git ls-remote --heads https://github.com/<owner>/<repo> <branch> | grep -q . \
  && gh api -X DELETE repos/<owner>/<repo>/git/refs/heads/<branch>
```

Do not assume a repo without a queue is simply slower to merge. `main` on
both repos also requires strict (up-to-date) status checks, and that pairing
without a queue is what makes a batch land serially: the first merge puts
every sibling PR `BEHIND`, and each one then needs `update-branch` plus a
full CI round trip. Promotion batches #232-#235 cost four such cycles by hand
on 2026-09-16 before the fleet-skills queue existed.

**Before enabling a queue on another repo, check the workflow triggers.** The
queue reports against the `merge_group` event, so a required check whose
workflow only lists `pull_request` (and `push`) never reports inside a group
and every enqueued PR waits forever. fleet-skills needed
[#236](https://github.com/jinwon-int/fleet-skills/pull/236) to add
`merge_group:` to `validate.yml` — which owns the required `skills` and
`merge-boundary` contexts — before the queue could be turned on. A check that
is not in the required set (fleet-skills `receipts`) does not gate the queue
and needs no trigger change.

Enabling is a ruleset operation, not branch protection: GraphQL
`updateBranchProtectionRule` rejects `requiresMergeQueue`
(`argumentNotAccepted`). Add a ruleset carrying only the `merge_queue` rule
and leave classic protection (required checks, approval count,
`enforce_admins`) untouched — rollback is deleting that one ruleset.
