# Delegated-approval shadow recorder (Phase 1)

a2a-nexus#2317 ratified the fleet's 하부위임전결 matrix (L0–L3,
`docs/specs/delegated-approval-matrix.md` in a2a-nexus). Before any approval is
delegated, **Phase 1 only measures**: for every cross-account PR approval a
person actually gives, record which tier the matrix *would* have assigned and
compare. The owner placed the recorder here (2026-10-23) because the real
decision point is `codex/skills/gh-pr-flow/scripts/approve-via-relay.sh`, not
the broker (whose approval flow had zero live uses). Tracking:
jinwon-int/ccc-node#2137.

## What it does — and does not

- `approve-via-relay.sh` runs the relay-held review exactly as before. After a
  **real, successful** approval it calls
  `delegated_approval_shadow.py record …` (same directory, best-effort). The
  recorder appends one line to `~/.claude/state/delegated-approval/shadow.jsonl`
  (0600, dir 0700) and prints one line to **stderr**. Stdout stays the
  approval JSON; a recorder failure never changes or fails the approval.
- It never decides anything, never calls the broker, never reads PR bodies or
  review text (principle 4: structured evidence only — paths, diff totals,
  issue refs from the title — bare `#N` is this repo, `repo#N` shares its owner,
  `owner/repo#N` is kept as written — author/approver, base).
- Off switch: `CCC_DELEGATED_SHADOW=0`. The ratified kill/enable switches
  (`A2A_DELEGATED_APPROVAL_KILL`, `A2A_DELEGATED_APPROVAL`) are only
  **snapshotted** into each row; Phase 1 has no behaviour to switch.

## Tier rules (matrix v0, fail-closed)

| tier | rule_id | when |
|---|---|---|
| L3 | `v0.L3.self-approval` | author == approver |
| L3 | `v0.L3.no-evidence` | no changed files reported |
| L3 | `v0.L3.path` | any path: `.github/workflows/**`, `.github/required-checks.json`, `secret(s)` / `.env*` / token·credential·api-key·password file names, `release*`/`publish*` scripts or workflows, `deploy/**`, the matrix spec itself |
| L3 | `v0.L3.promotion-branch` | approval targeted a promotion branch (`--base`) |
| L3 | `v0.L3.q2-count` / `v0.L3.q2-diff` | Q2 anti-split: ≥5 prior approvals in 24h for the same repo + issue ref, or cumulative diff > 800 lines |
| L1 | `v0.L1.docs-test-only` | every path is docs (`docs/`, `*.md`, `changelog.d/`, `CHANGELOG*`, `README*`, `LICENSE*`, `pages/`) or tests (`*_test.py`, `*.test.sh`, `*.test.mjs`, `tests/`, `fixtures/`, `test_*.py`) |
| L2 | `v0.L2.code` | anything else (non-live repo code PR merge) |

Each approval row also carries `shadow_would` (`delegate` for L1/L2, `escalate`
for L3), `human_decision: approve`, and `agreement`.

## Candidate tier (`v1c2`, recorded next to v0 — #2974)

v0 reads every `*.md` as a document and every path it does not know as code.
That is too wide for a tier that may one day merge without a person, so each
`ask` and `approve` row also carries a **candidate** tier from narrower rules.
It is a second column, not a second judge: the same recorder, the same
evidence, nothing reads it to decide, and v0's fields and metrics are
unchanged. (#2978 had added a standalone judge script for this; it overlapped
this recorder and lacked the Q2, self-approval and promotion-branch rules, so
its rules moved here and the script was removed.)

```json
"candidate": {"version": "v1c2", "rules": "<12-hex digest of the rules>", "rules_source": "builtin",
              "determined": true, "tier": "L2", "rule": "v1c2.L2.code", "files": 3, "changed_lines": 120,
              "categories": {"docs": 1, "tooling": 2}}
```

A changed path — and a rename's old path — takes the **highest** tier of the
categories that claim it, and never a tier below v0's reading of the same path
(labels `v0-l3`, `v0-code`). A category can only raise. A path no category
claims is L3.

| tier | categories (ccc-node) |
|---|---|
| L1 | changelog fragments, `docs/` `architecture/` `research/`, tests (outside guarded folders) |
| L2 | skill and agent instruction text (`skills/**`, `SKILL.md`, `CLAUDE.md`, `AGENTS.md`, agents, output styles, templates), `scripts/` tooling, eval, schemas |
| L3 | bridge, hooks, settings, top-level `codex/` files, installers and self-update, CI, the approval machinery (this recorder, `gh-pr-flow`, the reply hook, agent-cron, the brief-run guard), security files, anything unlisted |

| rule (`v1c2.<tier>.<name>`) | when |
|---|---|
| `L3.self-approval` · `L3.promotion-branch` · `L3.q2-count` · `L3.q2-diff` | the v0 rules, applied unchanged |
| `L3.no-evidence` · `L3.incomplete-files` | no file read, or fewer files read than the PR reports |
| `L3.no-file-list` · `L3.error` | the REST file list could not be read / the candidate failed — `determined: false`, the v0 row is still written |
| `L3.repo-not-covered` | the built-in categories describe ccc-node only; another repository is L3 until it declares its own (below) |
| `L3.repo-rules-unreadable` · `L3.repo-rules-invalid` | the declared file could not be read (not a 404), or does not pass `rules-check` |
| `L3.author` · `L3.cross-repository` | author outside the fleet accounts, or a PR from another repository |
| `L3.path` | any path in an L3 category or unlisted |
| `L3.l2-size` | an L2 PR with more than 60 files |
| `L2.l1-size` | an all-L1 PR over 400 changed lines or 25 files |
| `L2.code` · `L1.docs-test-only` | as in v0, over the categories above |

Tests that live in a guarded folder stay L3: a weakened safety test is a
runtime change. The recorder, its tests and this page are L3 themselves, so a
change to what counts as low-risk always goes to a person.

`gh pr view` shows neither a rename's old path nor more than 100 files, so the
recorder also reads `repos/<repo>/pulls/<n>/files` (one more read-only call per
row).

```bash
python3 "$S" tier --repo jinwon-int/ccc-node --pr 123   # both tiers as JSON; reads the ledger for Q2, records nothing
```

### Categories declared by another repository (`v1c2`, #2974 phase 2)

The built-in categories above are ccc-node's. Another repository declares its
own in **`.github/approval-candidate-rules.json` on its default branch**:

```json
{"schema": "ccc.approval-candidate-rules.v1", "note": "optional free text",
 "categories": [
   {"name": "docs", "tier": "L1", "paths": ["docs/**", "README.md"]},
   {"name": "app", "tier": "L2", "paths": ["src/**"], "except": ["src/payments/**"]},
   {"name": "served", "tier": "L3", "paths": ["public/**", "src/payments/**"]}
 ]}
```

- The recorder reads the file from the PR's **base** ref (`gh api
  repos/<repo>/contents/<file>?ref=<base>`, one more read-only call per row
  outside ccc-node), never from the head: a PR cannot lower its own tier.
- The file lives under `.github/`, so a PR that changes it is L3 — a person
  decides what counts as low-risk, as for ccc-node's own rules.
- The built-in `ci`, `approval-machinery` and `security` categories apply to
  every repository on top of what it declares; the v0 floor (a path is never
  below v0's reading of it — e.g. v0 does not read `*.test.js` as a test) and
  "unlisted is L3" apply unchanged. A declared category can only add.
- The parser fails closed: unknown keys, an unknown tier or schema, a pattern
  outside the plain glob alphabet (`A-Za-z0-9._@+*?/-`), an absolute or `..`
  pattern, more than 40 categories or 80 patterns, or a file over 32 KiB make
  the repository `repo-rules-invalid` (L3). A 404 is `repo-not-covered`.
- ccc-node keeps the built-in set and never reads such a file.
- Candidate rows carry `rules_source` (`builtin` / `repo` / `none`) and a
  `rules` digest of exactly the set used, so windows under different rules can
  be told apart.

Check a file before proposing it (exit 1 when invalid):

```bash
python3 "$S" rules-check --file .github/approval-candidate-rules.json docs/a.md src/x.py public/index.html
```

`summary` gains a `candidate` object: `by_tier`, `by_rule`, `undetermined`,
`versions` and `by_source` (rows per rule source),
`vs_v0` (`same` / `stricter` / `looser` and the moves such as `L1>L2`;
`looser` must stay 0), and `l1_asks` / `upward_misjudgement` counted on the
candidate's L1 instead of v0's. Rows written before this field are skipped
there and counted as before everywhere else.

Replayed read-only over the 77 PRs merged into ccc-node from 2026-11-22 to
2026-11-29 (no Q2 history): v0 **L1 4 · L2 60 · L3 13**, candidate **L1 3 ·
L2 25 · L3 49**, none looser, none undetermined. 35 PRs v0 calls plain code
touch runtime, CI, installers or the approval machinery; the one L1 that moved
was a Markdown file under `claude/hooks/` that is injected into every session.

## Requests and refusals (spec §10.2 5-d, schema v2)

An approval row exists only when a person approved, so a refusal left nothing
behind. The spec's "상향 오판" is **a shadow L1 the person refused**; with
approvals alone it could not be counted (the Phase 1 window had 572 approval
rows and no way to see a refusal). Two more row kinds record the other half.
They are record-only too: nothing here changes whether an approval is submitted.

| Row | Written by | Meaning |
|---|---|---|
| `kind: ask` | `delegated_approval_shadow.py ask --repo … --pr … --head …` | an agent asked the owner to approve this PR at this exact head. Same evidence and tier as an approval row, no approver |
| `kind: decision` | `… decide --repo … --pr … --decision … --source …` | a person's non-approval for that head: `decline` (chose another option), `hold`, `closed-unmerged`. `reply-unclassified` only notes that an answer could not be classified |
| no `kind` / `kind: approve` | `record` (unchanged call from `approve-via-relay.sh`) | the approval. v2 rows add `implicit_ask: true` when no `ask` was recorded for that head |

- **No text is stored.** A decision row holds the class, the source
  (`reply` · `github` · `manual`), the PR and the head. `--detail` accepts a
  short class label (`[a-z0-9-]`), not a sentence. A session is kept as a
  12-character digest.
- **How an ask ended is derived in `summary`, not written**, so it does not
  depend on write order or on a sweep job: the first approval or terminal
  decision on the same head wins; a later ask or approval for the same PR at
  another head means `superseded`; no answer for 24 h (the receipt validity,
  Q4) means `expired`; otherwise `open`. `expired` is not a refusal (owner
  decision 2026-11-12).
- `ask`, `decide` and `record` are best-effort: quiet on stdout, exit 0, one
  line on stderr. `CCC_DELEGATED_SHADOW=0` turns all three off.

`gh-pr-flow` (both runtimes) tells the agent to call `ask` right before it asks
the owner, and `decide` where no reply hook runs. `implicit_ask` shows how
many approvals still had no recorded request.

## Reply hook (opt-in per node)

`claude/hooks/delegated-reply.sh` is a `UserPromptSubmit` hook. When this node
has an open ask and the owner's reply is a clear non-approval, it appends one
`decision` row. **It is off until the node opts in.**

| | |
|---|---|
| Reads | the prompt just sent, the tail of the session transcript (the last `[답변 필요]` block the agent wrote), this node's shadow ledger |
| Writes | one `decision` row — class, source `reply`, PR, head. Never the prompt, never transcript text |
| Output | none: stdout of this hook would be injected into the turn. Always exit 0, 3-second limit |
| Opt in | `touch ~/.claude/state/delegated-approval/reply-hook.on` |
| Opt out | remove that file (next prompt), or `CCC_DELEGATED_SHADOW=0` |
| Costs nothing when | not opted in, or no ask is open (`open-asks` marker next to the ledger, set by `ask`): it exits before starting python |

Rules — when in doubt it is not a refusal:

| The reply… | Row |
|---|---|
| carries the PR's approval phrase (`<n> 승인`), or picks the option that does | none (the approval tool records it) |
| picks a **different option of a single-choice block** that offered the approval | `decline` (`other-option`) |
| says hold / 보류 / 중단 together with the PR number | `hold` |
| leaves the approval unpicked in a multi-choice block, or is free text while the approval was offered | `reply-unclassified` (a note; the ask stays open) |
| relates to a PR number that two open asks share | `reply-unclassified` (`ambiguous-pr`) |
| has nothing to do with an open ask | none |
| arrives inside a distill run (`CCC_AUTO_DISTILL_INFLIGHT` / `CLAUDE_DISTILL_INFLIGHT` set) — the prompt is a transcript, not a reply | none (the hook exits first) |

Limits: Codex sessions have no hooks, so there the `decide` wording in
`gh-pr-flow` and `reconcile` carry the signal. A refusal in free text stays
`reply-unclassified`. If the transcript format changes and the block cannot be
read, the hook can only produce notes, never a wrong `decline`.

## Collect and reconcile (window verdict helpers)

`delegated_approval_reconcile.py` sits next to the recorder. Both commands only
read: one `cat` per node, `gh` list/view calls. They never write a ledger row.

```bash
R=~/.codex/skills/gh-pr-flow/scripts/delegated_approval_reconcile.py
# 1) every node's ledger into one directory (nodes from --node or CCC_FLEET_NODES;
#    CCC_FLEET_SELF is read locally; CCC_FLEET_SSH overrides the ssh command)
python3 "$R" collect --out ./ledgers
# → nodes{status ok|no-ledger|unreachable, rows, dropped, sources}, without_recorder, unreachable, complete
# 2) what GitHub shows for the same window, against those ledgers
python3 "$R" reconcile --since 2026-10-28T04:22:00+09:00 --until 2026-11-11T04:22:00+09:00 \
  $(for f in ./ledgers/*.jsonl; do printf -- '--ledger %s ' "$f"; done)
# → closed{merged, unmerged}, by_tier, l1{total, merged, closed_unmerged, changes_requested,
#   hold_comment, reverted, refused[], approved_as_asked_rate}, coverage{…}, errors, complete
```

- `reconcile` lists every PR merged or closed-unmerged in `[since, until)` in
  the given repositories (default: the repositories in the ledgers) and
  classifies each with the recorder's own path and size rules. A PR on a base
  other than `main`/`master` counts as L3 (promotion branch).
- For the **L1** ones it looks for a refusal a person left on GitHub: closed
  without merging, a `CHANGES_REQUESTED` review, a comment that starts with
  `⛔ hold` (the hold channel in spec Q1), and a merged `Revert …` PR that names
  it within seven days. `l1.approved_as_asked_rate` is spec §10.2 **5-b**;
  `l1.refused` and `l1.reverted_prs` feed **5-c** together with
  `summary`'s `asks.upward_misjudgement`.
- `coverage` says how much of what merged the ledgers saw: `outside_ledger`
  (merged without a recorded approval), `outside_by_bot`, `l1_outside_ledger`.
  `collect` names the nodes without a recorder. Both go into the verdict as
  counts (spec §10.2 "측정 방법").
- A repository that fails after three tries is listed in `errors`, adds nothing
  to the totals, and makes the exit code 1 — a partial report is never passed
  off as complete. Same for an unreachable node in `collect`.
- Nothing textual is kept: titles are read only for the PR number a revert
  names, reviews for their state, comments for the marker.

- **A ledger is in the home of the account that runs the agent**, which need
  not be the account ssh logs in as. `collect` therefore reads the login
  account's own state dir and then every home under `/home/*`, and reports how
  many ledger files it read per node (`sources`). The login account must be
  able to read them. (The first run only looked in the login account's home,
  missed one node's ledger and reported that node as having no recorder.)

Run on 2026-11-12 over the Phase 1 window: 12 nodes collected, all with a
ledger; 572 approval rows; 636 merged and 3 closed-unmerged PRs in 17
repositories, 53 L1, none refused or reverted, 70 merges outside the ledgers
(18 by bots, 9 of them L1).

## Review (Q5)

```bash
S=~/.codex/skills/gh-pr-flow/scripts/delegated_approval_shadow.py
python3 "$S" summary --days 14          # this node, counted back from now
python3 "$S" summary --since 2026-10-28T04:22:00+09:00 --until 2026-11-11T04:22:00+09:00 \
  --ledger nodes/a.jsonl --ledger nodes/b.jsonl   # a fixed window over collected ledgers
# → total, by_tier, by_rule, agreement_rate (= L1+L2 share), escalation_rate, repos, first/last,
#   asks{total, by_resolution, l1, upward_misjudgement, reply_unclassified}, implicit_ask{…}
#   candidate{version, approvals, by_tier, by_rule, undetermined, rules, versions, by_source, vs_v0, l1_asks, upward_misjudgement}
```

A ledger is per node (each node approves from its own checkout). **A window
verdict uses `--since/--until` over every node's ledger**; `--days N` on one
node counts back from the moment it runs and is not a verdict (spec §10.2
"측정 방법"). Window edges need an explicit UTC offset.

The Phase 1 window ran 2026-10-28 04:22 → 2026-11-11 04:22 KST. Its
`agreement_rate` was 0.6783, which says how much of the approved work the
matrix would have delegated, not how often it was wrong: L3 is the person's by
design. The spec was amended on 2026-11-12 (§10.2, a2a-nexus#2549): Phase 2
(real L1 delegation) now needs **5-a** zero misclassified L1, **5-b** L1
approved-as-asked ≥ 95 % with at least 30 samples, **5-c** zero 상향 오판
(`asks.upward_misjudgement`, plus reverts within 7 days), and **5-d** this
refusal path implemented and verified — plus the prerequisites in the spec
(§6, Q7, Q10), none of which this recorder changes. `agreement_rate` and
`escalation_rate` stay in the report but are no longer the gate. The
classification fixture (Q11) is a separate PR fed by these rows.
