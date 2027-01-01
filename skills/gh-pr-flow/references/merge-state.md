# Merge state, auto-merge, and PRs that fall behind

Read this when `mergeable` stays `UNKNOWN`, `--auto` or `update-branch` is
refused, several PRs wait under strict up-to-date checks, or `gh-ci-wait`
cannot register a wait.

**`mergeable: UNKNOWN` is "not computed yet", not "blocked".** GitHub builds
a throwaway test merge commit in a background job; until it finishes the
GraphQL enum reads `UNKNOWN` ("The mergeability of the pull request is still
being calculated") and REST `mergeable` reads `null`, which the REST docs
tell you to resolve by resubmitting the request. Closed and merged PRs also
report `UNKNOWN`, so it is never by itself evidence of a problem. Re-read
until it settles instead of reaching for a workaround:

```bash
for i in $(seq 1 30); do
  read -r m s <<<"$(gh pr view <n> --repo <owner/repo> \
    --json mergeable,mergeStateStatus --jq '"\(.mergeable) \(.mergeStateStatus)"')"
  [ "$m" = UNKNOWN ] || { echo "mergeable=$m mergeStateStatus=$s"; break; }
  sleep 10
done
```

Then act on `mergeStateStatus`, not on the merge command's failure text:
`CLEAN` merge; `UNSTABLE`/`BLOCKED` means checks or required reviews are the
real gate — fix those; `DIRTY` is a genuine conflict (see
`github-merge-state-conflict-diagnosis`); `BEHIND` means the base moved.

Two failures here look like merge problems but are repository settings, and
neither justifies `--admin`, weaker protection, or a credential escalation:

`gh pr view --json` exposes neither capability flag — it only carries
`autoMergeRequest`. Read them over GraphQL before attempting either command:

```bash
gh api graphql -f query='
query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n){
  viewerCanEnableAutoMerge viewerCanUpdateBranch}}}' \
  -F o=<owner> -F r=<repo> -F n=<n> --jq .data.repository.pullRequest
```

- `gh pr merge --auto` fails when the repo has `allow_auto_merge: false`
  (`viewerCanEnableAutoMerge: false`; also `gh api repos/<owner>/<repo> --jq
  .allow_auto_merge`). The observed message is roughly `Auto merge is not
  allowed for this repository` — match it loosely, since GitHub does not
  document the string and a configured merge queue can produce it too.
  Enabling the setting is a repository-settings change and a separate
  approval; without it, watch and merge in the foreground instead — with
  `ci-watch.sh` (below), not a hand-rolled loop.
- **Waiting on CI: register first (#2603).** When the next step depends on
  this PR's checks, register a durable wait with the `gh-ci-wait` skill
  (`external_wait_cli register --repo … --pr <n> --head-sha <full sha>
  --summary "…"`) and end the turn on the `wait_id`. The registered wait is
  what shows the `⏳ Waiting for results · PR #<n> CI` line in Hande/Matrix
  and resumes the conversation even if this session is gone; a background
  watcher shows nothing and dies with the session (2026-11-01: 0 of 11 nodes
  had registered a wait in 24 h, so the line never appeared). Do not also run
  a watcher for the same head — both would continue the work.
- **Watching checks without the bridge wait** (fallback only): when `gh-ci-wait`
  registration fails (`route-unavailable`), run
  `bash "$HOME/.claude/skills/gh-pr-flow/ci-watch.sh" --repo <owner/repo> --pr <n> --head <sha>`
  in the background and branch on its exit code (`0` green · `10` failed,
  names the checks · `11` merged · `12` closed · `13` head moved · `20`
  timeout). It derives the verdict inside jq; two ad-hoc loops on
  2026-10-02 grepped `gh --jq` output for a key order gh never produces
  and silently missed "green" twice (#2113, #2120). Green also requires
  every required context of the base branch (branch protection plus
  rulesets) to be present and successful: right after a push or
  `update-branch` only CodeQL had registered, "nothing pending" held, and
  an older version reported green on a head whose required check later
  failed (#2200). When the required set cannot be read it falls back to
  green on `--settle` (default 2) consecutive polls; `--required-context`
  pins the set explicitly. `approve-via-relay.sh` refuses a head with a
  required check not yet reported, for the same reason.
- `gh pr update-branch` only does something when the head is genuinely
  behind. Gate it on `viewerCanUpdateBranch`, which GitHub documents as
  `false` when the head is already up to date. The REST endpoint answers
  `202 Accepted` with `"Updating pull request branch."` — an async
  acknowledgement, not proof a commit was created — so confirm by comparing
  `headRefOid` before and after rather than trusting the success line.

**Several PRs under strict up-to-date protection.** Once one merges, every
sibling flips to `BEHIND`. Refresh each over REST — older `gh` builds have
no `gh pr update-branch` subcommand, the endpoint works on any build:

```bash
gh api -X PUT repos/<owner>/<repo>/pulls/<n>/update-branch
```

Then wait for CI on the new head and re-run the relay approval: approvals
are commit-bound to `--expected-head`, so the pre-refresh approval no
longer counts.

