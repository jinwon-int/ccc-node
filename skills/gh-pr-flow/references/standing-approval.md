# Standing approval for promote PRs

Read this only when you work on the fleet-skills promotion publisher or one of
its PRs.

## Standing approval for mechanical fleet-skills promote PRs (#2239 L3)

Same policy as the codex copy (`codex/skills/gh-pr-flow/SKILL.md`, same
heading); keep both in step. It is the single exception to the
fresh-approval rules in `../SKILL.md` and exists only while the owner has switched it on:

- **Scope:** `jinwon-int/fleet-skills` PRs on `promote/auto-*` branches opened
  by the skill-promotion publisher (`ccc-skill-promotion.py`, ledger kind
  `a2a-promote-pr`), approved by that publisher's own collect sweep with the
  `seoseo-ai` profile (the publisher authors as `jinon86`). An interactive
  session never uses it.
- **Owner switch:** the owner-created `0600` flag file
  the publisher state-dir flag `$CCC_STATE_DIR/skill-promotion.auto-approve` reading `true` on the
  publisher (or `CCC_SKILL_PROMOTION_AUTO_APPROVE=true` in its owner-only
  config file). `dry-run` approves nothing and only records
  `would-approve-promote-pr`. Absent/`off` = no standing approval.
- **Conditions, all on the exact head:** no creation-time identity hits —
  or, narrow re-entry (#2394, owner decision 2026-10-20), a batch with
  creation-time hits that a human marked ready after editing only the flagged
  lines: the change since the recorded generator commit touches only those
  hit lines of the flagged `SKILL.md` (same file, same line numbers, no line
  added or removed, no other file, generator commit still an ancestor), a
  rescan of the exact head finds no identity hit in it, and the decision is
  recorded (`a2a-promote-rescan`); any other edit to such a batch stays human
  review + merge. Then, unchanged for every batch: every
  path in the full PR diff under `approved/<audience>/<staged skill>/`; every
  added line rescanned clean (credentials, home paths, IPs, emails, runtime
  coupling, fleet identities) and `approval.json` in the generator's exact
  shape; checks green and `MERGEABLE`; the helper re-verifies with
  `--expected-head`, and the merge uses `--match-head-commit` (never
  `--admin`).
- **Everything else** — another repository, any non-promote PR, a blocked
  or changed head, a promote PR a check rejected, a merge outside the queue —
  still needs fresh per-PR approval as usual. Each decision is recorded in
  the publisher ledger (`a2a-promote-autoapprove`) and the owner is notified
  afterwards (PR numbers only).
- **Revoke:** delete the flag file or write `off`; the next sweep stops
  approving. No restart.
