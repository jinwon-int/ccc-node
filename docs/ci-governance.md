# CI required-check governance

This document defines the stable check identities for `jinwon-int/ccc-node` and
the boundary between source-controlled workflow policy and live GitHub
protection settings. `.github/required-checks.json` is the reviewable desired
state; GitHub live settings remain the enforcement state.

## Desired checks for `main`

All required checks must come from the GitHub Actions app (`app_id` `15368`)
and strict up-to-date checking remains enabled. `app_id` is the legacy branch
protection API field; rulesets call the analogous field `integration_id`.

| Required context | Workflow |
| --- | --- |
| `validate-harness` | `harness-ci` |
| `python-lint` | `harness-ci` |
| `secret-scan` | `harness-ci` |
| `bridge-tests (3.11)` | `harness-ci` |
| `bridge-tests (3.12)` | `harness-ci` |
| `wheel-smoke` | `harness-ci` |
| `codeql-python` | `codeql` |
| `fleet-eval-gate` | `fleet-eval` |

The first five contexts were already enforced by legacy branch protection.
After the approved #350 post-merge mutation, CodeQL is required under the
stable `codeql-python` name as the sixth context. `wheel-smoke` (issue #349)
is the seventh declared context: it builds the bridge wheel, installs the
hash-locked runtime set plus the wheel into a clean venv, import/config-smokes
the installed package outside the source tree, and runs `pip check` and
`pip-audit` against the runtime lock. Its live required-check addition follows
the same approved post-merge operation pattern as #350: mutate only
`required_status_checks`, verify the readback, and roll back only the check
list on failure. Workflow job names and this manifest are guarded by
`tests/test_ci_required_contexts.py` so a rename cannot silently strand the
live required context.

`fleet-eval-gate` (agent-olympics#325 slice 4f) is the eighth declared context.
It calls no model and no secret; it compares an operator-recorded run of the
PR's overlay with the newest `main` run (`eval/README.md`). Its live
required-check addition follows the same approved post-merge operation:
save the protection and ruleset `18203378` readbacks, add only
`fleet-eval-gate` (app `15368`) to `required_status_checks`, read both back,
and run `scripts/ccc_ci_check_drift.py`. Rollback restores the saved
seven-context list.

`validate-harness` is an aggregator job since #1482: the work runs in
`validate-harness-static` (non-test phases, once) and the
`validate-harness-shard (<n>)` matrix (hook-test suites, bin-packed), and the
`validate-harness` job `needs` both, runs `if: always()`, and exits non-zero
unless every leg reports `success`. The required context therefore keeps its
name and its gate without any branch-protection mutation; the leg jobs are
deliberately NOT declared as required contexts (a matrix leg rename would
strand them, and the aggregator already covers them).

`CCC_HARNESS_PHASE=quick` (#2611) is a **local-only** pre-push phase, entered
through `scripts/quick-check.sh`: the static phase with shellcheck and the
interpreter-call-site scan limited to files changed since a base ref, and the
scripts/ pytest pass limited to the test files changed since that base — or,
without pytest, the python3 fallback minus the measured-slow files on
`QUICK_SKIP_SUITES` (a listed file still runs when it changed). No CI
job runs it and it gates nothing —
`validate-harness-static` keeps running the full static phase.

## validate-harness discovery rules (issue #1484)

`scripts/validate-harness.sh` no longer keeps hand-maintained lists of what
it validates; the plan is discovered from the git index and a few small,
guarded manifests at the top of the script (`# --- manifests (#1484)`). What a
contributor has to know:

| Kind | Discovered as | Manifest / marker | Guard |
| --- | --- | --- | --- |
| hook-test suites | every tracked `*.test.sh`, index (byte) order | `HARNESS_EXCLUDE` — suites deliberately not run (empty today) | no shebang = FAIL; stale exclude = FAIL; git missing = FAIL (fail closed) |
| umask-0002 re-runs | suites whose leading comment block carries the exact line `# harness: umask-rerun` | the marker itself (`UMASK_MARKER`) | empty set = FAIL |
| `py_compile` | every tracked `*.py` outside `PY_COMPILE_EXCLUDE` prefixes | `PY_COMPILE_EXCLUDE=(bridge/)` — bridge has its own pytest/mypy | empty scope = FAIL |
| shellcheck (warning level) | every tracked `*.sh` plus `SC_SCOPE_EXTRA` (suffix-less scripts) — nothing carved out | `SC_SCOPE_EXTRA` only (the `SC_WARN_BASELINE` ratchet was burned down and retired in #1510) | stale entry = FAIL; any warning-level finding in any tracked script = FAIL |
| scripts/ pytest pass (#3139) | every tracked `scripts/**/test_*.py` and `*_test.py` (pyproject `python_files`), run by ONE `pytest` invocation on `CCC_HARNESS_PYTEST_PYTHON` (default `python3`; the `validate-harness-static` job passes a setup-python install kept off PATH, so the rest of the job stays on the runner's bare python3) under the `CCC_*`/`NUNCHI_*` scrub (pytest-xdist `--dist loadfile` when importable) | `PYTEST_EXCLUDE` — files the pass must not collect, each `<path>:<mode>` with a reason comment: `:python3` (run here as `python3 <file>` in every mode — the bare-`main()` cron-marker guard) or `:ci.yml` (a ci.yml pytest step runs it — needs the bridge venv) | stale, no-op or mode-less exclude = FAIL; `:python3` without a `__main__` guard = FAIL; empty scope = FAIL; no pytest >= 7 = the python3 fallback below, FAIL under GitHub Actions |
| python3 fallback (#3139 PR2) | where the pass's interpreter cannot import pytest >= 7 and `GITHUB_ACTIONS` is not `true` (a node): every pytest-pass file with a top-level `if __name__ == "__main__":` guard, each as its own `python3 <file>` process under the same scrub, up to min(4, CPUs) at once, with the pass's `pythonpath` on `PYTHONPATH`; files without the guard are pytest-only and counted in one summary line | `QUICK_SKIP_SUITES` — slow files the quick phase leaves out unless changed, each with its measured seconds | stale or no-op quick-skip entry = FAIL; a failing file = FAIL with its output |

Practical rules:

- A new `*.test.sh` runs as soon as it is tracked (`git add`); there is nothing
  to register. It must start with a shebang and emit a `PASS=<n> FAIL=<n>`
  summary derived from the test results, plus a nonzero exit on failure. A
  Python/unittest wrapper must provide this summary too; exit zero alone
  does not satisfy the harness result contract. If it must also pass under
  umask 0002 (permission-contract suites, #770), put `# harness: umask-rerun`
  on its own line in the header comment block, before the first non-comment line.
- Every tracked `*.sh` is shellcheck-linted at warning level (with the
  harness exclusions `SC2155,SC1090,SC1091`), a new one from its first
  commit. There is no baseline to add a script to: fix the finding, or
  justify a single-line `# shellcheck disable=SCxxxx` next to it. A
  repo-wide error-level sweep with no exclusions runs as a backstop.
- A new `*.py` outside `bridge/` is syntax-compiled automatically.
- A new `scripts/` python test (`test_*.py` / `*_test.py`) runs in the static
  phase's pytest pass as soon as it is tracked, with nothing but python3 +
  pytest (a test that needs the bridge venv goes to `PYTEST_EXCLUDE` as
  `:ci.yml` and a ci.yml python-lint step). Give it an
  `if __name__ == "__main__":` guard so a node without pytest runs it too
  (the python3 fallback), and put what a failure means in its module
  docstring — there is no per-file message in validate-harness.sh any more.
  There is nothing to register anywhere: `tests/test_scripts_test_collection.py`
  (#1528, #3139) asks pytest to collect every discovered file and fails on one
  it collects no test from, and checks that each `PYTEST_EXCLUDE` entry runs its
  declared way (`:python3` in validate-harness, `:ci.yml` in a ci.yml pytest step).
- `bash scripts/validate-harness.sh --dump-plan` prints the discovered plan as
  `<kind><TAB><path>` lines (kinds: `suite`, `umask-rerun`, `py_compile`,
  `shellcheck-warning`, `pytest`, `python3`, `python3-fallback`, `quick-skip`)
  and is the seam for diffing plans across revisions.
  `CCC_HARNESS_LIST_ONLY=1` still prints the shard assignment.

## Dependency lock governance (issue #349)

Two hash locks share one generation source, `bridge/pyproject.toml`, and are
regenerated together by `scripts/ccc-deps-lock.sh`:

1. `.github/requirements/bridge-ci.txt` — CI toolchain (ruff, mypy, build,
   pip-audit, pinned pip) plus the bridge dev extra; every CI `pip install`
   uses `--require-hashes` against it.
2. `bridge/requirements.lock.txt` — the runtime set, compiled with the CI lock
   as a pip constraint so runtime nodes install exactly the versions CI
   tested. `bridge/start.sh` delegates to the standard-library-only
   `bridge/dependency_bootstrap.py`, which installs the lock with
   `--require-hashes` by default and adds the first-party package with
   `--no-deps`, so no unhashed transitive dependency can enter a node.
   `CCC_DEPS_UNLOCKED=1` is the documented escape hatch for hosts that cannot
   build a locked artifact.

`tests/test_runtime_deps_lock.py` enforces that the runtime lock stays a
version-consistent subset of the CI lock, that every pin carries hashes, that
`bridge/requirements.txt` (the `CCC_DEPS_UNLOCKED=1` fallback) mirrors the
runtime pins exactly, and that the wheel-smoke/audit gates stay wired. Lock
refreshes — routine weekly bumps included — are regenerated via the script and
land as one verified PR unit validated by the full required-check matrix; lock
files are never hand-edited. The platform marker/lock policy (single
Linux-compiled lock for glibc Linux, macOS, and Termux; sdist hashes cover
source builds; platform-specific deps require explicit environment markers in
`bridge/pyproject.toml`) is documented in `scripts/ccc-deps-lock.sh`.

## Weekly lock-pair regeneration (issue #1483)

Dependabot **pip version updates are disabled** (`open-pull-requests-limit: 0`
in `.github/dependabot.yml`; the block and its `ignore` entry stay so security
updates keep their configuration). Dependabot cannot run the derivation above
and its `groups` do not span directories, so every pip PR it opened
(#999-#1001, #1453-#1457, #1495) moved a pin in one lock only and failed
`tests/test_runtime_deps_lock.py`, `python-lint` and `wheel-smoke`.
`github-actions` updates are unaffected.

The replacement is the `deps-lock` workflow (`.github/workflows/deps-lock.yml`,
logic in `scripts/ccc-deps-lock-pr.sh`, tested by
`scripts/ccc-deps-lock-pr.test.sh`):

1. runs weekly (Mondays 04:17 UTC) or on demand, checks out `main`, and runs
   `scripts/ccc-deps-lock.sh --upgrade` on CPython 3.11 (or
   `--upgrade-package` per named package when the `upgrade` input is set);
2. if the lock set (`bridge-ci.txt`, `requirements.lock.txt`,
   `bridge/requirements.txt`) is unchanged it exits with "no lock changes";
3. otherwise it commits the set on `deps/lock-pair-<YYYYMMDD>` (bot-owned;
   force-refreshed on a same-day rerun — force-push is confined to that
   prefix), opens or updates the PR against `main` with a per-package pin
   table and `Refs #1483`, and closes any older open `deps/lock-pair-*` PR as
   superseded (its branch is deleted with `git push --delete`);

   **PR writer (#2276).** Since 2026-09-14 the repository setting "Allow
   GitHub Actions to create and approve pull requests" is off
   (`can_approve_pull_request_reviews=false`), and it stays off: the same
   switch would let every workflow's `GITHUB_TOKEN` approve PRs. The PR
   writes (`gh pr list/create/edit/close`) therefore run under a one-hour
   installation token of the org-owned **`jinwon-deps-bot`** GitHub App
   (`pull_requests: write`, `contents: read`, installed on this repository
   only), minted per run by `actions/create-github-app-token` from repo
   variable `DEPS_BOT_APP_CLIENT_ID` and secret `DEPS_BOT_APP_PRIVATE_KEY`
   and handed to the script as `CCC_DEPS_LOCK_PR_GH_TOKEN`. Pushes, branch
   deletes, dispatch and run approval keep `GITHUB_TOKEN`, whose
   `pull-requests` scope is now `read`. Missing credentials fail the run
   with an error naming #2276. Key rotation: generate a new key under the
   App's *Credentials → Key pairs*, `gh secret set DEPS_BOT_APP_PRIVATE_KEY`,
   then delete the old key there;
4. dispatches `ci.yml` and `codeql.yml` on the branch. Pushes and PRs made
   with `GITHUB_TOKEN` never trigger `pull_request`/`push` workflows, but
   `workflow_dispatch` does, and check runs attach to the head SHA under the
   same job names — so the required contexts above gate the bot PR without
   any PAT or GitHub App. `ci.yml` therefore declares `workflow_dispatch` and
   must not key any job `if:` on `github.event_name`;
5. approves the PR's own `pull_request` runs. Observed on the first bot PR
   (#1505, heads `2f66c3f` and `d1dd911`): GitHub still registered
   `pull_request` runs of `harness-ci` and `codeql` for the
   `github-actions[bot]` author and parked them at
   `conclusion=action_required` (workflow-approval gate; repository policy
   `first_time_contributors`). Their check suites counted as incomplete, so
   the PR stayed `mergeStateStatus=BLOCKED` with every dispatched required
   check green and a review in place, until a human approved runs
   33962069430/33962069445 and then 33963658260/33963658264. The script now
   polls (bounded, `CCC_DEPS_LOCK_PR_APPROVE_WAIT`, default 90 s) for
   `pull_request` runs on the new head in `action_required` and POSTs
   `/repos/{owner}/{repo}/actions/runs/{id}/approve` for each with the job's
   `GITHUB_TOKEN` — `actions: write` is already granted for
   `gh workflow run`, no new permission. The step is non-fatal and reports
   per-run outcome (HTTP status) in the job summary.

   Caveats: the approve endpoint is documented for pull requests from public
   forks; whether GitHub lets `GITHUB_TOKEN` approve a same-repository run
   the bot itself triggered was **not verified** at the time of writing — the
   first real dispatch after this change is the evidence (check the job
   summary, record the outcome on #1483). Skipping bot-authored jobs inside
   `ci.yml`/`codeql.yml` is *not* an alternative: an `action_required` run has
   zero jobs (run 33961834862), i.e. the gate fires before any job `if:` is
   evaluated, so the suite would still be created and still block.

Manual fallback when a `deps/lock-pair-*` PR is `BLOCKED` with green
required checks (approval step failed, or the workflow ran before this
step existed):

```sh
gh pr view <n> --json mergeStateStatus,headRefOid
gh run list --branch deps/lock-pair-<date> --event pull_request \
  --json databaseId,name,conclusion,headSha          # conclusion=action_required
gh api -X POST repos/{owner}/{repo}/actions/runs/<id>/approve   # per run
gh run watch <id>                                   # both complete -> CLEAN
```

Then merge as below. `deps/lock-pair-*` PRs are authored by
`github-actions[bot]`, so the required review comes from a non-author
account and the squash merge goes through the relay-held credential
(`codex/skills/gh-pr-flow/SKILL.md`, "Relay-held cross-account review");
never approve or merge from the same account that opened the PR.

Manual runs:

```sh
gh workflow run deps-lock.yml                                  # every pin may move
gh workflow run deps-lock.yml -f upgrade="ruff==0.14.0 mypy"   # only the named packages
```

Review the bot PR like any other: the pin table is the change list, the
dispatched required checks are the evidence, and the deps-lock job summary
shows whether its `pull_request` runs were approved. If a bot PR falls behind `main`
(strict up-to-date checking), update the branch from the PR page — a
human-initiated update triggers `pull_request` normally — or rerun the
workflow, which regenerates on the current `main`. Repository prerequisite:
Actions setting **"Allow GitHub Actions to create and approve pull requests"**
must be ON, or `gh pr create` fails under `GITHUB_TOKEN`.

## CodeQL update atomicity

The CodeQL workflow deliberately has no one-item matrix. GitHub appends matrix
values to check names even when a job has an explicit `name`; a Python-only
matrix would therefore emit `codeql-python (python)` and strand the declared
`codeql-python` required context.

`github/codeql-action/init` and `github/codeql-action/analyze` must use one
identical full commit SHA. Dependabot's `codeql-action-family` group matches
`github/codeql-action/*`, so both action endpoints are updated in one pull
request rather than producing a mixed-version workflow.

## Two protection layers

At the #350 baseline, GitHub exposed two independent protection layers:

1. **legacy branch protection** on `main`: strict required checks, one review,
   dismiss stale reviews, code-owner review, last-push approval, and admin
   enforcement;
2. repository ruleset `18203378`: deletion and non-fast-forward guards plus a
   separate one-review pull-request rule.

GitHub enforces the union. The #350 operation changes only the legacy required
check list. It must not rewrite ruleset `18203378`, change review count, disable
dismiss stale reviews, code-owner review, last-push approval, admin
enforcement, or alter bypass actors. Pull-request conversation resolution
remains disabled; enabling it is a separate governance decision.

## Failure classification

A required check with a started runner and failing test/tool step is a product
or test failure. Fix the source; do not merge.

Known-flaky suites are the bounded exception recorded here until root-caused.
When `validate-harness-shard` fails on `scripts/ccc-skill-promotion.test.sh`
while main and a local rerun are green (#1903), the harness prints the failing
assertion/summary lines from the suite output (`suite_failure_detail`), so the
failing-case evidence must be attached to the tracking issue before the failed
job is rerun once (`gh run rerun --failed`). A second red on the same SHA is
not rerun again; it blocks merge until a source fix lands. This rerun right is
operator-initiated only — no automatic rerun is installed for it.

A run cancelled while jobs have no runner assignment, no `started_at`, and no
executed steps is an **unassigned infrastructure failure**. Preserve the run
URL and job readback, rerun the same SHA once with GitHub's rerun operation,
and do not merge until all required contexts succeed. If the same SHA is again
unassigned, record the provider incident explicitly instead of relabeling it as
a test failure or bypassing protection.

Automatic rerun is intentionally not installed: an Actions-write workflow can
loop or hide a persistent provider failure. The bounded operator action is:

```bash
gh run rerun RUN_ID --repo jinwon-int/ccc-node
```

## Approved post-merge operation

Before mutation, save both of these readbacks as local operator evidence:

```bash
gh api repos/jinwon-int/ccc-node/branches/main/protection
gh api repos/jinwon-int/ccc-node/rulesets/18203378
```

Then update only
`branches/main/protection/required_status_checks`, preserving `strict=true`
and the five existing GitHub Actions checks while adding `codeql-python` with
app ID `15368`. Verify the full branch-protection and ruleset readbacks after
the change.

The no-op boundary is exact set equality with `.github/required-checks.json`.
Do not remove unknown contexts automatically; stop and investigate drift.

## Rollback

If `codeql-python` is not emitted for the merged workflow SHA, rollback only
the required-check list to the pre-change five-context backup. Keep
`strict=true`, all review/admin settings, and ruleset `18203378` unchanged.
The source rename must be reverted in a reviewed PR before retrying the live
addition. Never disable branch protection to unblock a merge.

## Read-only live drift report (#1526)

After `gh auth status`, run:

```bash
python3 scripts/ccc_ci_check_drift.py --repo jinwon-int/ccc-node
```

The command issues GET requests through authenticated `gh` only. It reads
legacy required status checks and the paginated **effective branch rules**
endpoint, including applicable organization rules. It compares their union
with the manifest's context/app bindings and strictness. Other protections
(review counts, bypass actors, etc.) are explicitly outside the report's scope.
Exit codes: 0 = exact match; 1 = missing/additional checks or strictness drift;
2 = incomplete, malformed or unavailable evidence. Missing permission or a 404
is an error, never evidence that no protection exists. Each live query has a
30-second bound; no settings are modified and no unexpected check is removed.

For saved readbacks, pass `--legacy-json required-status-checks.json
--rules-json effective-branch-rules.json` instead of `--repo`. Both snapshots
must come from the same branch; the tool cannot authenticate offline evidence.
The JSON includes collection time, scope, missing/additional context/app pairs,
and effective versus desired strictness. Schedule collection only in a trusted
operator context that already has the necessary read permission.

The bridge matrix additionally runs Python 3.14 at the same coverage floor.
This compatibility job does not change the manifest or live branch protection;
its required-check promotion and Android automation remain tracked in #1525.
At the 2026-09-06 assessment the manifest's wheel-smoke addition remained
unapplied in live settings (#1526). Use a fresh report for current status.

## Merge queue on `main` (live since 2026-09-13)

`main` carries a `merge_queue` rule on ruleset `18203378` (the same ruleset
that enforces deletion, non-fast-forward, and the pull-request rule). PRs
merge by enqueueing (`enqueuePullRequest`); direct merge API calls are
refused ("the merge strategy for main is set by the merge queue"). The queue
re-runs every required context (see Desired checks above) on a speculative
`gh-readonly-queue/main/<pr>-<sha>` group ref — the `merge_group` triggers in
`ci.yml` and `codeql.yml` (added in the same change) make the GitHub Actions
app report its contexts there, so the queue can gate on them exactly as it
does on `pull_request` runs.

Rule parameters: grouping strategy `ALLGREEN` (every PR in the group must
pass its required checks), squash merge method, group size 1–5, no
first-entry wait (`min_entries_to_merge_wait_minutes` 0), check timeout 60
minutes. Legacy branch protection stays untouched — strict up-to-date
checking remains enabled and was validated compatible with the queue
end-to-end on a throwaway repo with identical protection before activation
(2026-09-13; the queued merge landed as a squash commit with strict on).

Ops notes: update a stale PR before enqueueing (the queue builds on current
`main`); a group whose checks fail evicts its PRs for the author to fix, and
the new head re-enters after fresh exact-head approval. The enqueue flow
lives in the `gh-pr-flow` skill. Activation record: the `merge_queue` rule was
applied to ruleset `18203378` on 2026-09-13 after #1715 merged; this file's
own change was the first PR to land through the queue.
