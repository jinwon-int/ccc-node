# eval/ — fleet evaluation gate

The Q-set, runner and gate live in
[jinwon-int/agent-olympics](https://github.com/jinwon-int/agent-olympics)
(`docs/fleet-eval.md`, issue #325). This directory only holds what the gate
needs from this repository.

- `fleet-eval.lock.json` — the agent-olympics commit the gate comes from
  (`agentOlympics`), the digest of the CI bundle exported from it
  (`bundleSha256`), the lane (`claude-code-overlay`) and the **overlay**: the
  files the target is given, read from the PR's git ref
  (`claude/output-styles/ccc-report.md`, `claude/CLAUDE.md.template`).
- `fleet-eval/bundle/` — the **CI bundle** (#3124): the gate's scripts, the
  record schemas, a body-free Q-set manifest (item ids, versions and check
  names plus a sha256 per item — no prompt or expected value) and a pruned
  `package.json` / `package-lock.json`. CI runs the gate from here, so it never
  checks out agent-olympics and keeps working if that repository is private.
  Generated — never edit by hand.
- `fleet-eval/runs/<runId>.jsonl` — body-free run records (hashes and check
  outcomes, never the model output). Append-only: a PR may add run files, never
  edit or delete one.

- `fleet-eval/runs/<runId>.manifest.json` and `.manifest.json.sig` — the run's
  signed manifest (#3070 P4, below). Runs from before signing have none.
- `fleet-eval/allowed_signers` — public keys that may sign runs.

## What CI does

`.github/workflows/fleet-eval.yml` (`fleet-eval-gate`) calls no model and uses
no secret. It first checks the bundle with coreutils — its digest must equal the
lock's `bundleSha256` and `BUNDLE.json` must name the lock's `agentOlympics`
commit — then runs the bundled check. It renders the overlay at the base and at the checked-out commit and
reports one of:

| Status | Meaning |
|---|---|
| `not_applicable` | the overlay files did not change and no run was added |
| `candidate_needed` | an overlay file changed; record a run (below) |
| `stale_run` | the added run was recorded for an older overlay |
| `pass` / `fail` | the gate compared the new run with the newest `main` run for the old overlay |

`fleet-eval-gate` is a **required check** (agent-olympics#325 slice 4f, after
two weeks of observation 2026-11-23..12-07: 279 runs, 0 errors, 0 `fail`).
Every non-zero result blocks the PR and its merge-queue group:
`candidate_needed`, `stale_run` and `baseline_needed` until an operator records
a run, `fail` as described below, and an input error (exit 2) until the run
files are fixed. A `merge_group` run reports `stale_run` when another PR changed
an overlay file on `main` after the run was recorded; the queue evicts the PR
and it re-enters after a new run and a fresh exact-head approval.

**A `fail`.** Tolerance stays 0. One re-record is allowed only when the single
drop is one item falling to 1 of 3 attempts (the A/A run showed
`hande-reply-008` doing that). Keep the failing run file in the PR, add one new
run, and name both run ids in a PR comment; the newest run decides. Any other
`fail` is a regression candidate: fix or close the PR, do not re-record again.
CI cannot enforce the one-retry limit — it rests on trust in the recording
nodes, and a run signature does not change that. Full rule: agent-olympics `docs/fleet-eval.md`
"Enforcement (slice 4f)".

## Recording a run

Only an operator node calls the model (43 items × 3 attempts, about 15 minutes),
with the operator helper that lives in agent-olympics (`scripts/operator/`, not
part of this repository):

```
scripts/operator/fleet-eval-pr.sh --repo jinwon-int/ccc-node --pr <n> [--push]
```

It checks out the agent-olympics commit named in the lock and runs the lane
wrapper from that commit, so the lock pins the lane as well as the Q-set and the
runner. It renders the overlay from the PR's merge ref, runs the overlay lane
(`claude -p --safe-mode --append-system-prompt-file <overlay>`, tools, hooks and
MCP off), commits the run file and checks it with the same CI command. `--push`
pushes only when the PR author is the local account; otherwise hand the run file
to the author (pushing to another account's PR leaves nobody able to approve it).

Two operator nodes record, and a run from either one counts, so an overlay PR
does not wait for one node. Start the helper with the node's launcher, which uses
an up-to-date agent-olympics clone and sets the signing key; the lines
`pinned   effort …` and `sign     as recorder-N` confirm that the run records the
effort and the output-token cap and will be signed. When the two nodes' `claude --version` differ, the second
node repeats the cross-node A/A before its run is used. A second node is not a
second try: the one re-record allowed after a `fail` is per PR, not per node.
Full rules: agent-olympics `docs/fleet-eval.md` "Recording nodes".

## Signing a run (#3070 P4)

CI cannot tell who recorded a run: until now only "a fleet account pushed it"
stood behind it. A recorder key closes that gap:

```
scripts/fleet-eval-signature.py sign --run eval/fleet-eval/runs/<runId>.jsonl \
  --key <private key> --recorder recorder-1
```

It writes a manifest (sha256 of the run file, agent-olympics commit, overlay
sha256, model, effort, start times) and an OpenSSH signature over it. The
operator helper does this by itself when `FLEET_EVAL_SIGN_KEY` and
`FLEET_EVAL_RECORDER` are set, as they are on both recording nodes. The lock does
not have to move for that. In CI, `Run signatures` checks every run file the PR
adds, against the `allowed_signers` of the **base** commit, so a PR cannot
register its own key.

- **State: warn only, two recorders registered (2026-12-30).** An unsigned run
  gets a warning and nothing is blocked. Creating a key, registering it, and
  making the workflow step enforcing are separate owner decisions.
- **What it proves:** the holder of that key made this file under these
  conditions and it has not changed. Not that the results are right: a
  compromised recording node can sign a made-up run.
- **Keys:** one ed25519 key per recording node, for this purpose only (never a
  login key), mode 0600, no passphrase. The key never leaves the node. A process
  that runs as that account can read it.
- **Revoking:** delete the key's line. Its earlier runs stay on `main`; find them
  with `grep -l '"recorder": "recorder-1"' eval/fleet-eval/runs/*.manifest.json`.

## Raising the lock

The bundle and the lock move together. On an operator node with an
agent-olympics checkout at the new commit:

```
node <agent-olympics>/scripts/fleet-eval-ci-bundle.js export \
  --out eval/fleet-eval/bundle --ref <new commit> --replace
```

It prints the `bundleSha256` to write into the lock next to the new
`agentOlympics`. Review the bundle diff like code: CI proves the files match the
lock, not that they match the agent-olympics commit (re-export at the same
commit is byte-identical, so a reviewer can re-run the command and diff).

A new agent-olympics commit can carry items at a new version. The gate compares
an item only when both runs scored the same version, so such an item stays out
of the comparison until `main` has a run at the new version. A PR that raises
`agentOlympics` therefore adds **two** runs of the unchanged overlay (suffixes
`base` and `aa`): CI compares the newer one with the newest `main` run on the
items whose version did not change, and the pair is an A/A check of every item
at the new commit (`fleet-eval.js gate --baseline <base run> --candidate <aa run>`,
run locally and reported in the PR). After the merge the newer run is the
baseline for the next overlay PR.
