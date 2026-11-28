# Merge tier of a pull request (#2974)

The delegation table (a2a-nexus#2317) names three merge tiers — **L1** docs
and tests only, **L2** other non-live code, **L3** a person decides — but not
who decides which tier a PR is. `scripts/ccc-merge-tier.py` is that judge:
code, not a model, read-only, and the same answer for the same PR head.

```bash
python3 scripts/ccc-merge-tier.py --repo OWNER/REPO --pr 123
python3 scripts/ccc-merge-tier.py --repo OWNER/REPO --files-from paths.txt --author LOGIN   # offline
```

It prints one JSON document (`ccc.merge-tier.v1`): `tier`, `reasons`,
`categories` (files per category), `files`, `changed_lines`, `head`,
`determined`, the rules version and hash, and `eligibility` — whether the PR is
open, a draft, green on the exact head, and approved on that head by another
fleet account. It never merges, approves or comments, and nothing reads its
output yet: this is stage 1 of #2974. Recording it next to approval requests
(shadow) and opening L1 are later, separate decisions.

## Rules

`scripts/merge-tier-rules.json` is versioned data.

- A changed path — and a rename's old path — takes the **highest** tier of the
  categories that claim it. A category can only raise a tier.
- A category may leave some of its files to another one with `except` (the
  tooling folder leaves its test files to the tests category).
- A path no category claims is **L3**.
- The PR's tier is the highest tier of its paths. Past a tier's size limits
  (changed lines, file count) it moves up one tier.
- **L3 whatever it changes**: an author outside the fleet list, a
  cross-repository PR, a repository the rules do not apply to, an incomplete
  file list, an unreadable PR, unreadable rules.

| tier | categories in this repository |
|---|---|
| L1 | changelog fragments, docs, tests (outside runtime folders) |
| L2 | skill and agent instruction text, `scripts/` tooling, eval, schemas |
| L3 | bridge, hooks, settings, installers, self-update, CI, the approval machinery (this script, its rules and tests, `gh-pr-flow`, the brief-run guard), security files, anything unlisted |

Tests that live in a runtime folder stay L3: a weakened safety test is a
runtime change.

## What the judge says about last week

Run on the 72 PRs merged into this repository from 2026-11-22 to 2026-11-29
(read-only): **L1 3 (4%) · L2 22 (31%) · L3 47 (65%)**, none undetermined.
The L3 PRs touch runtime (33), CI (9), installers (8) and the approval
machinery (8). No PR was raised by size; the largest L2 PR changed 623 lines.
Opening L1 alone would remove about one approval request in twenty-five.

## Changing the rules

The rules file, this script and their tests are themselves L3, so a change to
what counts as low-risk always goes to a person.
