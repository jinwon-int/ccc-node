# Other relay operations: merge fallback, repository settings, deployment approval

Each of these is a privileged credential use on the relay node and needs its own
fresh owner approval. Read the section you need in full before you run anything.
`GH_PR_FLOW_DIR` and `RELAY_FLOW_DIR` are set as in step 5 of `../SKILL.md`.

## Relay-held `jinon86` exact-head merge fallback

Use this only when all of the following are true:

- The operator explicitly approved merging this specific repository and PR in
  the current task. Approval does not carry to another PR or a changed head.
- The local identity cannot merge it, while the relay node already has the
  authorized `jinon86` GitHub session.
- The PR is non-draft, targets `main`, is `MERGEABLE`/`CLEAN`, has all required
  reviews, and its exact head has passing GitHub checks or documented equivalent
  validation.

Capture the exact head locally, then call the fail-closed helper:

```bash
head_sha="$(gh pr view <n> --repo <owner/repo> --json headRefOid --jq .headRefOid)"
bash "$GH_PR_FLOW_DIR/merge-via-relay.sh" \
  --repo <owner/repo> --pr <n> --expected-head "$head_sha" \
  --operator-approved
```

The helper verifies actor `jinon86`, re-reads the PR on the relay node, requires the
same head SHA and clean merge state, rejects pending or failed checks, and uses
GitHub's merge API with the SHA precondition. It never uses an admin bypass. A
PR with no reported checks is allowed only when exact-head equivalent evidence
is already recorded and the operator is told that GitHub reported no checks.

Delete the contributor branch using the identity that owns it. If cleanup
permission is unavailable, report it rather than moving a credential.

## Relay-held `jinon86` owner-repo hygiene

The merge helper above cannot change repository settings, and running an ad-hoc
`gh api` as `jinon86` on the relay node is a credential use outside any
fail-closed helper. For the one sanctioned settings change — Dependabot
vulnerability alerts plus a minimal default-branch ruleset
(`default-branch-no-delete-no-force-push`: blocks deletion and force-push, no
review or PR requirement) — use `repo-hygiene-via-relay.sh`. The target
repositories come from a node-local allowlist (one `OWNER/REPO` per line,
default `~/.config/ccc/repo-hygiene-allowlist`, override with
`CCC_REPO_HYGIENE_ALLOWLIST` or `--allowlist`); repository names are fleet
data, so they never live in this canon file.

```bash
# dry run (no mutation) — still a relay credential use, so still approved
bash "$GH_PR_FLOW_DIR/repo-hygiene-via-relay.sh" --operator-approved
# apply after the operator approves the dry-run result
bash "$GH_PR_FLOW_DIR/repo-hygiene-via-relay.sh" --operator-approved --apply
```

`--repo OWNER/REPO` (repeatable) narrows the run; a name outside the allowlist
is refused. The helper verifies actor `jinon86` and per-repo admin, never
overwrites a same-name ruleset whose rules differ (reported as
`conflict-mismatch`), re-reads every change it makes, and exits non-zero unless
every selected repository ends compliant. Widening the ruleset is a code change
through this skill's PR flow; editing the allowlist is an operator decision
recorded with the run's approval.

**Promotion branches (#2292).** A branch that nodes deploy from — for example a
`stable` ref that a scheduled self-update follows while the default branch is
auto-merged — must not be movable by a plain push. Opt a repository in with
`protect-branch=NAME` tokens on its allowlist line
(`OWNER/REPO protect-branch=NAME [protect-branch=NAME2]`). For each name the
helper ensures a `protected-branch-NAME` ruleset on `refs/heads/NAME`:
deletion and force-push blocked, plus a pull request with one approval from
someone other than the last pusher (stale approvals dismissed, merge commits
only, no bypass actors). Promotion then becomes a PR into that branch,
reviewed cross-account like any other: `approve-via-relay.sh` takes
`--base NAME` for it (#2492) and accepts the PR only when its base is `NAME`
and `NAME` really carries that shape (deletion + non_fast_forward + a
pull_request rule requiring an approval; an unreadable rule set fails closed),
evaluating required checks against `NAME`; without `--base` a non-default base
is still refused, and `master`/`main` are never a valid `--base`. The promoted
head still needs exact-head checks, so the repository's CI must run on PRs into
`NAME`. The hygiene helper refuses `master`/`main` (any
case) locally and the repository's actual default branch remotely, because a
PR requirement there would break node automation; an unknown default branch
fails closed the same way. An existing ruleset of that name is accepted only
if it is active, targets branches, includes exactly `refs/heads/NAME` with no
exclude, has an empty bypass list (and `current_user_can_bypass` `never`), and
carries exactly those three rules with those pull-request parameters; anything
weaker is a `conflict-mismatch` and is left untouched. Each repository row
reports `protected_branches` as `NAME:<state>` entries. The helper needs bash
4+ locally and validates names in the C locale; repository and branch lists
travel to the relay as shell-inert `OWNER/REPO:b1,b2` arguments, because ssh
re-parses the remote command line with the relay's login shell.

## Environment deployment approval

A workflow job gated by a GitHub Actions environment with required reviewers
(for example a `release` environment whose reviewer is `jinon86`) waits in
`pending_deployments` until that reviewer approves. Approving it is a
**release-gate action**: it needs fresh explicit user approval for that exact
repository, run, environment, and head, every time — an earlier release
approval or a PR merge approval does not carry over. Never approve it with an
ad-hoc `gh api` call on the relay node; use the fail-closed helper, which ships
with the managed Codex skills next to `approve-via-relay.sh` (resolve
`RELAY_FLOW_DIR` as in step 5 of `../SKILL.md`):

```bash
CCC_EXPLICIT_USER_APPROVAL=1 \
  bash "$RELAY_FLOW_DIR/approve-deployment-via-relay.sh" \
  --repo jinwon-int/<repo> --run-id <run-id> --environment release \
  --expected-head <full-40-char-sha> --operator-approved
# optional: --expected-workflow .github/workflows/release.yml (default)
#           --expected-branch main (default) --expected-event workflow_dispatch
#           (default) --ssh-target <relay-alias> --dry-run
```

The helper runs `gh` on the relay node with the root-owned `jinon86` config and
fail-closes unless the actor is `jinon86`, the run belongs to the repository
(not a fork), its head SHA, branch, event, and workflow path match exactly, and
exactly one environment — the named one — is pending with
`current_user_can_approve: true`. It records the approval with a comment naming
the operator approval and the source node, then verifies it from the run's
review history. It is idempotent: when the environment is no longer pending (or
the run is no longer waiting) and `jinon86` already approved it, it reports
`already_approved` without posting again; a run that is no longer waiting and
was never approved exits `66` with its state and submits nothing. Approving the
deployment authorizes only that job to proceed — not a re-run, another
environment, or a follow-up release.

To wait for the run's result (build, TestFlight or release upload), register
it instead of a background `gh run watch` (#2603): `external_wait_cli register
--repo <owner/repo> --source actions-run --run-id <id> --summary "…"` (see
`gh-ci-wait`). Before dispatching, check `gh run list --workflow <file>` for a
run another session already started on the same head — two sessions on one
node dispatched duplicate TestFlight builds on 2026-10-31; the duplicate was
cancelled before its environment approval.
