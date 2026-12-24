# Delegated approval gate (docs/test-only PRs)

Stage 1 of the ratified matrix §10.3 (a2a-nexus `docs/specs/delegated-approval-matrix.md`,
ccc-node#2137). **Off by default**: merging or installing this changes nothing until the owner has
the switch set. While it is off every PR approval goes to the owner as before.

The decision is made on the relay node by `scripts/relay/delegated_gate.py`, run as root through
[`ccc-relay-gate`](service-control.md#relay-gate-ccc-relay-gate-3070-p1). The requesting node only
names a PR and a head. The approval itself is the ordinary `approve-pr.sh`.

## When it approves

All of these, read from GitHub or root-owned files at that moment. Anything unreadable is a no.

| Condition | Refusal code |
|---|---|
| Switch on, no kill switch, no stop file, stage 1 | `off` `killed` `stopped` `stage-not-built` |
| Config complete, with a room for owner notices; files owned by root and not writable by others | `config-incomplete` `config-invalid` `no-owner-notice` `unsafe-file` |
| Repository is on the list | `repo-not-listed` |
| Author is a fleet account; the other account reviews; the head is the one asked for | `author-not-fleet` `head-moved` |
| Both rule sets (v0 and the stricter candidate, [shadow recorder](delegated-approval-shadow.md)) say L1: documents and tests only, no agent instruction text, at most 400 lines and 25 files, not a fork | the rule id, e.g. `v1c2.L2.code` |
| Fewer than 5 merged PRs and at most 800 lines for the same issue in 24 hours, approved by anyone | `v0.L3.q2-count` `v0.L3.q2-diff` `merged-list-too-long` |
| The PR body names the node that wrote it, and that node is not a hub | `author-node-unknown` `author-is-hub` |
| A node other than the author's passed this exact head; no node failed it; the comment was never edited | `no-review-from-another-node` `review-failed` |
| Everything `approve-pr.sh` checks: actor, requested reviewer, default branch, every required check | `approve-check-failed` `approve-failed` |
| The last daily list went out | `digest-overdue` |

`error-…` means an answer could not be read, `fault-…` that the gate stopped itself.

Markers, each alone on its line:

```
PR body:           <!-- delegated-approval:v1 author-node=NODE -->
reviewer's comment, first line:
                   <!-- delegated-review:v1 node=NODE head=40_HEX_SHA verdict=pass -->
```

A reviewer reads the diff at that head and posts `verdict=fail` when something is wrong; a failed
head stays refused, so the fix needs a new head and a new review.

**Limit.** All nodes share two GitHub accounts, so the node names in both markers are what the
sessions say they are. Until node keys are pinned (#3070 P2) this is a procedure, not a proof.

## Using it from a node

```bash
approve-delegated.sh --repo jinwon-int/REPO --pr N --expected-head SHA [--dry-run]
```

| Exit | Meaning |
|---|---|
| 0 | Approved on that head. Merge or enqueue it the usual way, pinned to the head |
| 75 | Not delegated. Ask the owner as usual |
| other | Assume nothing. Ask the owner |

`--dry-run` also works while the gate is off; it approves and records nothing.

## Stopping it

The gate turns itself off, tells the owner and sends everything back to a person when

- the owner says so: any node runs `approve-delegated.sh --stop hold --node NODE` as soon as the
  owner answers 「위임 멈춤」 or `hold` to a delegated PR;
- a PR it approved is reverted within 8 days (checked on every request and with the daily list);
- the record cannot be written or read.

It stays off until the stop file is removed, which needs the owner's approval. A revert that
already stopped it does not stop it again.

## Files on the relay node

| Path | What |
|---|---|
| `/etc/ccc-node/delegated-approval.conf` | `root:root 0644`, `KEY=VALUE` lines, below |
| `/etc/ccc-node/delegated-approval.stop` | present = off |
| `/var/lib/ccc-relay/delegated-approval.jsonl` | `0600`, append-only: `intent` before and `approved` after each approval, `stop`, `digest`. An `intent` without `approved` means the answer was lost: the daily list says so, and limits and reverts count it. No PR text |

```
A2A_DELEGATED_APPROVAL=on          # anything else = off
A2A_DELEGATED_APPROVAL_KILL=       # 1 = off whatever the line above says
stage=1
repos=jinwon-int/REPO,…
nodes=NODE,…                       # nodes whose PRs may be approved
hub_nodes=NODE,…                   # may review, never the author
notify_spool=/absolute/path        # the relay node's own notice spool
notify_room=ROOM
```

## Install (operator, each step under its own approval)

1. Install the relay halves as in [service-control](service-control.md#relay-gate-ccc-relay-gate-3070-p1),
   plus `approve-pr-delegated.sh`, `delegated-stop.sh`, `delegated_gate.py` and
   `codex/skills/gh-pr-flow/scripts/delegated_approval_shadow.py` into `/usr/local/libexec/ccc-relay/`.
2. Write the config with the switch off. From a node: `--dry-run` on a real docs PR, and a real
   request that must answer `off`.
3. Schedule `python3 -I /usr/local/libexec/ccc-relay/delegated_gate.py digest` once a day.
4. Test the stop with the switch still off: `--stop manual` creates the file and tells the owner;
   remove it.
5. Switch on. That starts a one-week observation; stage 2 is not built here.

Rollback: set the switch to `off`. Removing the two verb files brings back `relay half not installed`.
