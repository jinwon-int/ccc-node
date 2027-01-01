# Nunchi recurring automation

The review flag is an unresolved question, not a count of automatic failures.
`judge.status.json` beside each facts DB distinguishes eligible work, unchanged
human holds, transient retry waits, missing decision reasons, and duplicate
proposals. The existing review report and audit retain the actionable details.
No memory is deleted or automatically merged by this scheduler.

## Review scheduling

`install-nunchi.sh --apply --judge-apply` installs an hourly `:41` run. Each run
handles at most `NUNCHI_JUDGE_CAP` (default 10). Every actual provider invocation,
including a fallback and a dry-run invocation, reserves one slot from
`NUNCHI_JUDGE_DAILY_CAP` (default 50, maximum 1000). All channels and audience
children MUST use the same node-local `CCC_STATE_DIR`: the counter is stored at
`$CCC_STATE_DIR/nunchi-judge/calls.json`, locked across processes and dated in KST.
Corrupt or unsafe counters stop provider calls. Historical daily counts remain.

Apply runs record body-free state in `nunchi_review_state` in the same audience
DB. Unchanged human/conflict results wait seven days; provider failures retry
after 15 minutes with exponential backoff capped at 24 hours. Never-reviewed
items precede due rechecks. Changes to a fact, reason, source rank, evidence,
or the set/content of its live conflict peers immediately invalidate the hold.
A mutation-time recheck under SQLite's write lock prevents applying a verdict
against evidence changed during the model call. SQLite backups include WAL data.
An apply (this run, or `merge-proposals --apply`) first copies the DB to
`$NUNCHI_HOME/backup/facts-prejudge-<UTC>-<random>.db`, then keeps the newest
`NUNCHI_JUDGE_BACKUP_KEEP` of those copies (default 14, 1 to 1000; any other
value means 14). Other files there, and symlinks, are never pruned (#3318).
Missing reasons and near-duplicate proposals remain owner work outside the cap.
Dry runs spend bounded model calls but do not advance persistent dispositions.

## Age sweeps

`snapshot` and `assemble` close facts by age in one opportunistic step (skipped,
never blocking, when another writer holds the lock):

| Kind | Variable | Default | Never closed |
|---|---|---|---|
| `observation` | `NUNCHI_OBSERVATION_TTL_DAYS` | 7 (`<=0` disables) | — |
| `task-progress` | `NUNCHI_TASK_PROGRESS_TTL_DAYS` | **0 = off** (#2759) | user-stated (`source_rank` 3), review-flagged, already reopened once |
| `constraint` on a `session:*` peer, session idle | `NUNCHI_SESSION_CONSTRAINT_TTL_DAYS` | **0 = off** (#2838) | node/person constraints, user-stated (`source_rank` 3), review-flagged, already reopened once |

The task-progress and session-constraint sweeps are opt-in per node. Closing sets `valid_to` only and is
recorded in the body-free `ttl_close` ledger; see
[nunchi-curation-authority.md](nunchi-curation-authority.md#task-progress-ttl-2759)
for the rules, the undo statement and the `metrics` counters.

## Danso cron authentication

The installer selects the native judge for `--danso`; other providers retain
Claude/Codex selection, and Jev remains explicitly opt-in. It uses the bridge
venv and the same tool-free, one-turn isolated Danso subprocess as extraction.
Model output is untrusted verdict data; no tools or persistent sessions are used.

Configure `~/.config/ccc-node/nunchi-judge.json` (owned by the runtime user, 0600)
with **references to existing protected service environment files**, in their
normal precedence order. Do not copy credentials into this manifest:

```json
{"environment_files":["/home/agent/.config/provider/runtime.env","/home/agent/.config/provider/pinned-cli.env"]}
```

The helper reads only Danso settings, the provider key, and project-root fields;
process settings take precedence. Both the manifest and referenced files reject
symlinks and group/other access. Runtime user/home must match the service owner.
Without a manifest, `CCC_NUNCHI_JUDGE_ENV_FILE` can select one file; its default
is `~/.config/ccc-node/bridge.env`. Missing configuration fails closed. Verify
an actual verdict from the exact cron identity/environment before rollout.

## Extraction accounting and recovery

Admission still reserves the conservative complete-request bound before work
starts. Matching `DANSO_USAGE` and `PIRI_USAGE` CLI diagnostics supply trusted
actual usage; input includes cache read/write tokens. Model-authored usage is
ignored. The reservation is replaced exactly once, on its original KST day,
under the shared meter lock. Actual overages are recorded in full. Missing,
invalid, failed or cancelled provider results retain the conservative charge.
The journal separately reports estimated bounds and actual observed usage.

`CCC_USAGE_RECOVERY_RESERVE_PERCENT` (0 by default, 0–50 allowed) partitions an
existing finite per-provider autonomous cap. A 25% reserve of a 1,000,000-token
cap permits 750,000 routine and 250,000 recovery tokens, with a shared 1,000,000
aggregate ceiling. Recovery workers explicitly use `budget_purpose="recovery"`;
normal scheduled workers remain routine. A recovery request without a positive
finite reserved allowance is rejected. Both bridge channels must use the same
meter and policy. A crash or unknown usage stays charged; never reset historical
counters to manufacture capacity. Each partition must fit one maximal request.

## SessionStart constraint block

`nunchi.py assemble` (the SessionStart path) renders open constraints ahead of
facts under their own byte budget, `CCC_NUNCHI_CONSTRAINT_BUDGET` (default
12000; 0 = unbounded): hint matches first, then owner-stated rules
(`source_rank` 3) within two thirds of the block, then newest (#3413), with a
`- [제약] N건 생략 …` tail pointing at `nunchi.py constraints` (#2216).
`nunchi.py snapshot` (`snapshot.md`, read by the `CCC_NUNCHI_ASSEMBLE=0` /
fallback `head -c 3000` path and by `codex-loader.py`) renders the same block
with no hint — same order, same budget, same fold and tail (#2739); before,
it wrote every open constraint unbounded.

Re-extracted copies of one rule fold to **one line per cluster** in two stages:
the case/whitespace-normalised first 40 characters (#2216), then token Jaccard
between those groups (#2384). For similarity only, parenthetical notes such as
`(반복 강조)` are dropped; tokens are the `constraints-triage` tokens
(lowercase, punctuation and quotes stripped, one trailing Korean particle
removed) with each Hangul run cut to its first two syllables, so a qualifier,
a verb ending (`표기할`/`명시하라`) or a provenance note no longer splits a rule.
The threshold is `CCC_NUNCHI_CONSTRAINT_FOLD_JACCARD` (default 0.46; 0 =
prefix stage only), measured on one node's open constraints: variants of the
same rule scored >= 0.50 against their representative, distinct rules with a
shared opening <= 0.42. Character bigrams and IDF weighting were measured and
did not separate the two.
Rules naming disjoint issue/PR numbers never merge, and clustering is greedy
rather than transitive. The kept line is the first in display order (hint
match, else newest); `(+N 유사)` counts members folded by either stage. A
cluster holding an owner-stated member takes the owner's place in the order.
Folding changes only the injected text — `nunchi.py constraints` still lists
every row, and `constraints-triage` is the reversible way to close duplicates
in the DB.

### Character ceiling (#2884)

The budgets above are bytes, but Claude Code caps each hook output string at
10,000 **characters** and replaces a longer one with a file path and a
~2,000-character preview — the session then starts with a fraction of the
block. 15,000 bytes is about 5,000 characters of Hangul and 15,000 of ASCII,
so the byte budgets cannot hold that line. `sessionstart.sh` therefore passes
`--max-chars` (`CCC_NUNCHI_INJECT_MAX_CHARS`, default 9500; 0 = off) to
`assemble`, counted in UTF-16 code units, the cap's own unit:

- a block that is inside the ceiling under its byte budgets is printed as it
  was — nothing is set aside until something has to give;
- when it is over, the fact block keeps 20% of the ceiling (or what it needs,
  if that is less), the constraint block takes the rest, and facts fill what
  the constraints left; both keep their byte budgets;
- rows that do not fit are counted in the same `N건 생략` tail, which names
  the bound that left them out (`예산 12000B`, `예산 7500자`, or both);
- a constraint larger than the whole ceiling is left out and counted like any
  other. No line is ever cut before the injection scanner runs: a credential
  split by a cut would no longer match the scanner's patterns;
- the injection scanner re-applies the ceiling after redaction, because a
  redaction marker can be longer than the text it replaces.

`load-memory.sh` has the same ceiling for its own output
(`CCC_MEMORY_MAX_CHARS`, default 9500; 0 = off) next to `CCC_MEMORY_MAX_BYTES`.
Its blocks are laid out in priority order, so the cut falls on the tail (the
Wiki prefetch) first. The Codex/Piri materializer turns the loader's ceiling
off: it writes a file under its own byte caps and is not a Claude Code hook.

## Acceptance after deployment

Stage one runtime/channel, then all nodes. Capture per audience: source input
timestamp, active versus terminal extraction jobs, local sink completion and
source provenance, snapshot freshness, review status, provider failures and
actual/unknown usage. Terminal recovered jobs are historical receipts, not new
active work; missing source material is an explicit unrecoverable exception.

Observe natural scheduled execution for 24–48 hours without manual queue
draining. Require new input to reach the correct DB and snapshot, no unmatched
completed extraction, no repeated auth failure, no unchanged-row starvation,
and spending within configured admission limits. Human holds need disposition,
not forced flag clearing. A channel with no real input remains unverified until
its first natural input. Jev quality requires actual production decisions and
must not be inferred from filtered-event volume.
