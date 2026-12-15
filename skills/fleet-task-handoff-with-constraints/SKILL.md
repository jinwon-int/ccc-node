---
name: fleet-task-handoff-with-constraints
description: Use when handing off unfinished multi-node work (mid-pilot, at session end, to another node) or resuming it from a handoff, checkpoint or compaction summary. Classify each item's gate, record where it may NOT run, verify metric counting, name prior errors; on resume, re-measure git state first.
---

# When to Use

- Work is unfinished and someone (another node, another session, another operator)
  must pick it up.
- A pilot or measurement window is running on some nodes while work continues.
- Remaining items have *different* approval gates — some you can delegate, some only
  the owner can do, some are simply not actionable yet.
- You are the successor: picking work up from a handoff note, a compaction or context
  summary, a session restart, or after repeated turn drops. Go to
  **Resuming a handoff or checkpoint** below.

# Core insight

A handoff fails in three specific ways, and each has a specific countermeasure:

| Failure | Countermeasure |
|---|---|
| Successor does the work **on the wrong node** and destroys the measurement | Node constraint, with the mechanism spelled out |
| Successor **waits** on an item nobody can do without the owner | Approval classification |
| Successor **re-derives** a number, gets a different one, and re-decides | Metric method, carried inline |

The expensive one is the first. **Work is itself an input to the metric.** On a node
whose inflow rate is being measured, running a session *generates* the very facts
being counted — so the successor's diligence is indistinguishable from the signal.
That is invisible to the successor unless you write it down.

# Procedure

1. **Enumerate outstanding items** — one line each, numbered, phrased as an action.

2. **Classify each by gate** — exactly one label per item:
   - **owner-only** — needs a secret, an OAuth identity, or a fresh approval decision
     the successor cannot make (per `Fresh Approval Required`).
   - **delegatable** — no blocker; can start now.
   - **time-gated** — blocked on a window or external event; record *when* it unblocks
     and *what* unblocks it.

3. **Attach node constraints to every delegatable item.** Do not write "avoid node X" —
   write the mechanism, or it reads as arbitrary and gets ignored:

   > ③④ must run on a node other than `node-a`. `node-a` and `node-b` are in
   > the pilot cohort and their **inflow rate** is the observed variable. A
   > session on `node-a` runs distill, which writes new review-queue facts — the
   > work would be counted as pilot inflow and the measurement becomes unusable.

4. **Verify every metric before it enters the document.** Run the counting method
   check (see the `metric-counting-method-verification` skill) and carry each figure
   with its predicate inline — `968 (valid_to IS NULL AND review=1)`.

5. **Lead with prior errors, not with status.** List each mistake made during the work,
   the correction, and the evidence. This section goes **first** — it is the only part
   the successor cannot reconstruct from the repo, and it is worth more than the
   status table.

6. **List the DO-NOT-COPY traps** — only when handing off between *phases* of the
   same project. The expensive phase-handoff failure is a successor copying a
   working pattern from the previous phase into one with different semantics. For
   each such pattern write three things, not one:
   - what the prior pattern was, and why it worked *there*;
   - the **specific failure mechanism** if it is copied here (a changed signature,
     a one-shot trigger where this phase is level-triggered, a check that needs a
     real resource where the prior one could stub it);
   - the evidence — a commit SHA, a signature, or the failing result.

   "Be careful, this phase is different" is not a trap entry. Separate
   show-stoppers from optimizations, and label what was *observed* in prior work
   versus what you are *predicting* for this phase — that blur is what makes a
   successor trust a guess.

7. **Mark what you could not verify, explicitly.** Where your own conclusion rests
   on interpretation, say so in the first person and say why you cannot settle it
   — e.g. "I believe this is the right reading, but I cannot verify it
   independently." A confident handoff with a silent guess inside it is worse than
   one that flags the guess, because the successor inherits the confidence too.

8. **Write it to a durable file, then link it.** A handoff that exists only in chat
   dies at the next compaction. Write to a path, then reference that path from the
   issue comment.

   **Check the size before posting.** A GitHub comment caps at roughly 65,000
   characters, and an oversized post can be rejected or silently truncated —
   losing the tail, which is where the next-move section lives. If the document
   is near the limit, keep the file as the source of truth and post a short index
   plus the link rather than the full body.

9. **Close with a single "next move"** — the one action the successor should take
   first, with its node and its command. Ambiguity at step 1 stalls the whole handoff.

**If the handoff will be reviewed:** the reviewer must not have participated in
the earlier phases. A reviewer who was there reconstructs the missing context
from memory and cannot see what the document fails to say — which is the only
thing the review is for.

# Resuming a handoff or checkpoint (receiver side)

A handoff or checkpoint is a claim about the state at the moment it was written.
Measure the live state before acting on it, and treat every earlier conclusion as a
hypothesis until live inspection confirms it again.

1. **Find the single next pending unit in durable notes** — the tracking issue, the
   handoff file, or the working-state file — not in what you remember of the session.

2. **Measure the live repository, read-only, after a fetch.**

   ```sh
   git fetch origin
   git rev-parse --abbrev-ref HEAD
   git rev-parse HEAD
   git status --porcelain
   git rev-list --left-right --count HEAD...origin/<base>   # prints <ahead> <behind>
   ```

   Counts taken before the fetch come from a stale remote-tracking ref; name the base
   explicitly. If the checkpoint recorded the base SHA and
   `git merge-base --is-ancestor <recorded-base-sha> origin/<base>` fails, the base was
   rewritten, not just advanced.

3. **Compare each field with the checkpoint and classify every mismatch** (branch,
   HEAD, working tree, ahead/behind, target code):
   - *expected* — you can explain it; note it and continue.
   - *plan-affecting* — for example the base advanced (rebase, new conflicts, moved
     anchors). Record the plan change before editing and re-derive any code mapping
     made against the old base.
   - *irreconcilable* — stop and show the filled comparison instead of guessing. A
     branch or target symbol that no longer exists belongs here; do not pick a
     substitute.

   The working tree must match the checkpoint's claim, not be clean — a partly done
   task normally has uncommitted edits. Never stash, reset, checkout, restore, or clean
   to make it match; report unexpected changes and leave them in place. If HEAD differs
   on the same branch, read `git log --oneline <checkpoint-sha>..HEAD` (or `git reflog`
   when that SHA is unreachable) before editing.

   ```
   field         checkpoint          live (post-fetch)      classification
   branch        feat/retry-backoff  feat/retry-backoff     match
   HEAD          3f2a9c1             3f2a9c1                match
   working tree  M src/retry.py      M src/retry.py         match
                                     ?? tests/test_retry.py expected: test from the last step
   ahead/behind  2 / 0               2 / 5                  plan-affecting: base advanced 5
   ```

4. **Re-check local constraints the earlier session found** — a repository path that is
   a symlink to a managed location, or one under a freeze or observation window. Work
   in a separate clone instead (refresh an existing stale clone).

5. **Re-read the sources, not the paraphrase.** Read the issue body and every comment
   (designs are revised between sessions), the acceptance criteria verbatim, and the
   tests near the target so new tests match house style. Re-anchor the target code by
   symbol or a distinctive snippet (`git grep -n "def compute_backoff"`), never by the
   checkpoint's line numbers. List every site you will touch (code, tests, doc anchors)
   and confirm each one exists where you re-anchored it.

6. **Skip only what a ledger proves is still valid.** For a task that keeps being
   resumed, keep a *verified ledger* in the checkpoint: one row per confirmed fact with
   the paths it depends on, the HEAD or state it was checked against, and the result
   verbatim (the exact signature, fixture name, or test output line — not "looked
   fine"). On resume, once steps 2–3 match, list the paths changed since the recorded
   HEAD (`git diff --name-only <recorded-head>` plus the untracked paths from
   `git status --porcelain`) and reopen every row whose paths overlap that list; a row
   whose paths are unknown or too broad to judge counts as reopened. The other rows stay
   verified — do not re-read them. A state match skips *repeat* verification, never
   *new* verification: code written since the last checkpoint is untested until a row
   says otherwise.

7. **Do only the next pending step**, reading just what it needs and the ledger does not
   already answer.

8. **Write the next checkpoint from fresh measurements** — branch, HEAD, a porcelain
   summary, ahead/behind with the base name and fetch time, the ledger rows, the steps
   done, and the single next pending step. Never copy old values forward.

Steps 2–5 are read-only (`git fetch` moves only remote-tracking refs). Once ground truth
is verified in the current session, reuse it; measure again only after something that
can move HEAD, the base, or the working tree — a fetch, rebase, merge, pull, or edits
from outside the session.

# Safety

- **Never hand off delegatable work during an active measurement without the node
  constraint.** The successor will comply if they know; they cannot infer it.
- Do not classify an item as delegatable to avoid the awkwardness of an owner-only
  blocker — a mislabeled item burns the successor's time and returns unfinished.
- Verify metrics live at handoff time; a figure inherited from earlier in the same
  session is not independently verified.
- Never inline secrets — record their location and handling rule only.
- On resume, never discard uncommitted changes you did not make in this session, and
  never edit a repository path that is a symlink to a managed location or under a
  freeze or observation window; clone instead.

# Verification

- [ ] Every item carries exactly one gate label.
- [ ] Every delegatable item states where it may run **and why** (mechanism, not fiat).
- [ ] Every time-gated item names its unblock date and its unblock condition.
- [ ] Every metric appears with its counting condition.
- [ ] Prior errors appear before the status table.
- [ ] The document is on disk at a stated path and linked from the tracking issue.
- [ ] A successor reading only this document knows their first command and its node.

On resume (receiver side):

- [ ] Before the first edit, the comparison was filled from post-fetch measurements,
      every mismatch is classified, and no pre-existing uncommitted change was
      discarded.
- [ ] The target code was located by symbol or content, and the issue comments and
      acceptance criteria were read from the source.
- [ ] Each resumed turn makes net-new progress. An item re-verified more than twice has
      a ledger row that is too vague — rewrite it with the verbatim result and the exact
      dependent paths.
