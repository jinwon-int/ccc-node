# Outcome metrics (`ccc_outcome_metrics.py`, #3071)

Three numbers for the question "did the work get faster" — the fleet roadmap's
2027Q1 item Q5. Read-only: it queries GitHub through `gh api graphql` and
prints counts and durations. It writes nothing, anywhere.

```bash
python3 scripts/ccc_outcome_metrics.py measure --repo OWNER/REPO [--repo ...]            # JSON
python3 scripts/ccc_outcome_metrics.py measure --repo OWNER/REPO [--repo ...] --markdown # tables for an issue comment
python3 scripts/ccc_outcome_metrics.py measure --repo OWNER/REPO --days 14
```

The window is the last `--days` days (default 30) ending now. Bot-authored
issues and pull requests are left out. A five-repository run takes a few
minutes and a few dozen GraphQL calls.

## Why these three

Pull requests already merge fast once opened (30 days to 2026-12-07, four
repositories, 856 PRs: median 0.5–0.7 h from open to merge), so "time to
merge" has nothing left to show. The time goes before the pull request — whose
turn an issue is waiting on — and into work that is redone.

## 1. Owner wait

How long issues sat in `waiting=owner` ([`status:v1` marker](work-board.md),
`ccc_issue_status.py`).

- The marker is edited in place, but GitHub keeps every revision of a comment
  (time and text). The tool rebuilds the marker's timeline from that edit
  history, across the issue body and all comments; the newest marker revision
  is the issue's state, exactly as `ccc_issue_status.latest()` reads it (an
  invalid marker never replaces a valid one).
- An interval **starts** when the state becomes `owner` and **ends** when it
  becomes anything else or the issue is closed, whichever is first.
  Consecutive `owner` revisions are one interval.
- Reported per repository: `finished_hours` — `n`, `median`, `p90`, `max`,
  `sum` of the intervals that **ended inside the window**; `ended_by`
  (`marker:<state>` / `closed`); `open` — how many are still running and the
  longest; coverage (`issues_with_marker` of `issues_updated`); and
  `marker_history_lost` (a revision deleted from the history — never guessed).
- Auxiliary, under `rework.approval_wait_minutes`: on merged pull requests,
  minutes from the last green check suite to the first approving review, both
  on the merged head.

Limits, to read the number by:

- Wall-clock hours. Nights and weekends count; `p90` and `sum` are dominated
  by them. Compare month to month, not against a working day.
- Only issues that carry a marker are measured — report the coverage with it.
- A marker left on `owner` while a node is already working reads as owner
  wait. The measurement cannot tell; flip the marker when the work starts.
- `sum` adds intervals that ran at the same time. It is not calendar time.

## 2. Issue lifetime

- `closed_hours`: created → closed for issues closed inside the window (`n`,
  `median`, `p90`, `max`), with `closed_not_planned` beside it.
- `open_days`: the age of the issues open now (`n`, `median`, `p90`,
  `over_30d`). Closed issues alone hide the ones that never close.

Long-lived tracking issues and work issues are not told apart (no label to go
by), so read `p90` and `over_30d` together with the median.

## 3. Rework

**The share of merged pull requests whose head was changed after CI had passed
on it** — "done, then changed".

- A commit of the pull request that carries a concluded check suite was a
  pushed head. Its verdict is `green` (every concluded suite succeeded, was
  skipped or neutral), `red` (any other conclusion), or `undecided` (no
  failure, but a run was cancelled — typically by the next push).
- Each later head is classified by what it followed: after green = **rework**;
  after red = a CI fix; after undecided = counted apart. A merge commit is a
  base sync and is never rework.
- `rate` = `prs_changed_after_green` / `merged_prs`. Beside it:
  `pushes_after_green`, `pushes_after_failed_ci`, `pushes_after_undecided`,
  `base_sync_pushes`, `prs_evicted_from_queue` (removed from the merge queue
  for a reason other than merging) and `prs_with_truncated_commits` (more than
  100 commits — only the first 100 were read).

The roadmap first worded this as "re-approved after the head changed". That
cannot be measured: the owner approves in chat and a single review is
submitted afterwards, so 444 merged pull requests in two repositories showed
no second approval (2026-12-09). The redefinition was approved by the owner on
2026-12-09.

Not covered: a defect found after the merge and fixed by a follow-up pull
request — the most expensive rework — is invisible here.

## Output and privacy

One JSON object: `{schema_version, kind, generated_at, window, repos:
{<repo>: {owner_wait, issue_lifetime, rework, search_capped}}, totals}`.
`--markdown` prints the three tables plus the limits, ready for the tracking
issue.

The queries never ask for a title, login, number or URL. Issue and comment
bodies are fetched only to read the marker line and are never stored or
printed. `search_capped` is true when a search exceeded GitHub's 1000-result
cap, i.e. the repository was measured only in part. Failures are a
closed-vocabulary `{ok: false, code}` (exit 2), never a traceback.

## Cadence

First measurement by 2026-12-21 18:00 KST on the tracking issue (#3071), then
the first Monday of each month, with the command and the window quoted beside
the numbers.
