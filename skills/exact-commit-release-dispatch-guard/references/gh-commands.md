# Example commands (GitHub CLI)

These examples use the GitHub CLI. In `gh api` paths, the `{owner}` and `{repo}` placeholders are filled from the current repository. Replace `<...>` values yourself. Never put tokens on the command line.

For flag details, see the GitHub CLI manual entries for `gh run list`, `gh run view`, `gh workflow run`, and `gh api`. For the gate, see the GitHub REST API docs section "Workflow runs", on reviewing pending deployments. Both are on the docs root at cli.github.com and docs.github.com.

## Step 1: dispatch ref head SHA

```sh
gh api repos/{owner}/{repo}/commits/<branch> --jq .sha
# or, without the API:
git ls-remote origin refs/heads/<branch>
```

Compare the full SHA, not an abbreviation.

## Step 2: runs of the workflow for the approved SHA, all statuses

```sh
gh run list --workflow <workflow-file> --commit <APPROVED_SHA> --limit 20 \
  --json databaseId,status,conclusion,event,headSha,displayTitle,createdAt,url
```

- Without a `--status` flag, completed runs are included as well as queued and in-progress ones.
- Run inputs are not returned by the runs API. You can observe them only if the workflow exposes them, for example a `run-name` that includes the inputs (shown as `displayTitle`) or a step that echoes them. If inputs cannot be observed, say so in the record instead of assuming they match.

## Step 3: dispatch with pinned inputs

```sh
gh workflow run <workflow-file> --ref <branch> \
  -f version=<approved-version> -f upload=<approved-flag> -f channel=<approved-channel>
```

Pass every approved input explicitly and nothing else. If the workflow defines its own SHA input and checks out that SHA, and the approval includes that input, pass it too. That narrows the race but does not replace step 5.

## Step 4: identify the new run

```sh
gh run list --workflow <workflow-file> --event workflow_dispatch --limit 5 \
  --json databaseId,headSha,createdAt,status,url
```

Pick the run whose `createdAt` is at or after the noted dispatch time. If more than one fits, stop and ask.

## Step 5 and 8: read a run's SHA, status, and conclusion

```sh
gh run view <RUN_ID> \
  --json databaseId,headSha,headBranch,event,status,conclusion,displayTitle,url,jobs
```

Expected shape (values illustrative):

```json
{
  "databaseId": 123456789,
  "headSha": "<full sha>",
  "headBranch": "main",
  "event": "workflow_dispatch",
  "status": "waiting",
  "conclusion": "",
  "url": "<run url>"
}
```

`headSha` must equal the approved SHA. Anything else is a mismatch and is handled as SKILL.md step 5.

## Step 7 and 8: pending environment gate

```sh
gh api repos/{owner}/{repo}/actions/runs/<RUN_ID>/pending_deployments \
  --jq '.[] | {env: .environment.name, env_id: .environment.id, can_approve: .current_user_can_approve}'
```

Report the environment name to the owner. `can_approve` shows whether the current credential is a configured reviewer. It does not show that the owner has authorized a submission.

## Step 8: submitting the review, only under explicit owner instruction

Use this only when every condition in SKILL.md "Environment gate authority" holds.

```sh
gh api -X POST repos/{owner}/{repo}/actions/runs/<RUN_ID>/pending_deployments \
  -F 'environment_ids[]=<env_id>' -f state=approved \
  -f comment='Approved per owner instruction <approval-ref> for SHA <APPROVED_SHA>'
```

For a rejection, use `state=rejected`. Record the instruction reference in the working-state record.

## Step 9: completion

```sh
gh run watch <RUN_ID> --exit-status
gh run view <RUN_ID> --json conclusion,jobs,url
gh run view <RUN_ID> --log-failed   # on failure; do not paste secret-bearing lines
```

Read the produced build or version number from the job output or the published artifact metadata. Compare it with the approved inputs.
