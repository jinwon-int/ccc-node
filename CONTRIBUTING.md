# Contributing

Contributions should be small, reviewable, and safe to discuss publicly.

## Where to work: never in a node's managed checkout

A fleet node keeps a checkout that `ccc-self-update.sh` updates on a schedule —
the path recorded in `~/.claude/self-update.repo`, typically `/opt/ccc-node`,
`$HOME/ccc-node`, or `/root/ccc-node`. **Keep it on `main`. Do not develop in
it.**

The updater is fail-closed: it refuses to run unless the checkout is on `main`
with a clean tree. So the moment you branch or leave an edit there, that node
stops updating — not until the next tick, but until a human puts it back
(#1039). Three mechanical guards back this up (#1328, #1397): setup.sh
installs the managed-checkout guard as a post-checkout hook that warns AT THE
MOMENT you switch off `main` and as a pre-commit hook that REFUSES commits
while off `main` (`CCC_MANAGED_CHECKOUT_GUARD=warn` makes it advisory, `=0`
silences both); and the updater auto-recovers a wrong-branch stall whenever
the tree is clean — a fully pushed stray branch switches straight back, an
unpushed one is pinned under `refs/ccc-stray/<branch>/<utc-ts>` first so no
commit can be orphaned, and the notice tells you where it lives. A dirty tree
or a `main` held by a linked worktree still require the human path below.

Develop in a separate worktree **outside** the managed checkout instead:

```bash
git -C /opt/ccc-node worktree add ~/dev/<slug> -b <type>/<slug> origin/main
```

**Never create a worktree INSIDE the managed checkout's directory tree** —
neither a dev worktree nor an agent one. In particular, do not run Claude Code
`Agent(isolation: worktree)` from a session whose repository IS the managed
checkout: it creates `<checkout>/.claude/worktrees/<name>`. On a fleet node
(2026-09-24, #1961) four such agent worktrees vanished right after a
self-update tick fast-forwarded the checkout; the deleting actor is still
unconfirmed, and the dirty-tree guard did not stop that tick (suspected: the
directory was hidden from `git status` by an exclude rule). Run agent sessions
from a dev worktree or a separate clone instead, so `.claude/worktrees/` lands
outside the managed checkout.

The updater enforces this (#1961): while a linked worktree's real path lies
inside the managed checkout, or `<checkout>/.claude/worktrees/` is non-empty
(checked on the filesystem, so ignore/exclude rules cannot hide it), every
tick **defers** with exit 8 — nothing is fetched, merged, installed or
restarted, `--force` does not override it, and the owner is notified with the
offending paths. Linked worktrees outside the checkout (like `~/dev/<slug>`
above) never block an update. See
[docs/self-update.md](docs/self-update.md#worktree-gate-1961).

The managed checkout stays on `main` and keeps updating; git also refuses to
check out the same branch twice, which enforces part of this for you. Two
things a worktree does **not** solve:

- `setup.sh` installs from its own location, so running it from a dev worktree
  installs unmerged code as the node's harness. Run it only from the managed
  checkout.
- Reverting a stray branch is itself a repo mutation. The updater's
  auto-recovery (#1328) only fires on the provably lossless shape and only
  after the bridge's idle gate; a MANUAL `git checkout` bypasses that
  protection. Check the bridge's idle gate
  (`~/.telegram_bot/health.json`, `workload.turn_occupancy.state` /
  `workload.active_requests`; see
  [docs/bridge-ops.md](docs/bridge-ops.md#before-a-manual-restart-occupancy-check))
  first — the updater defers while the bridge is busy precisely because
  swapping the tree under a running session destroys in-flight work.

## Claim an issue before you build it

Multiple workers — human and agent nodes alike — pull from the same issue
backlog, and nothing else coordinates who implements what. On 2026-08-18 the
same #1081 piece was independently implemented twice and the PRs opened **46
seconds apart** (#1141, #1142); the second implementation, hours of work with
green CI, was closed unmerged (#1143 records the measurements). A design
comment on an issue is not a reservation: both implementations started from
the same design comment, each reading it as "ready for anyone."

So make the reservation explicit before you start implementing:

1. **Claim first.** Self-assign the issue (preferred), or leave a start
   comment stating the scope you are taking and roughly when. Do this before
   branching, not when opening the PR — the PR is hours too late.
2. **Respect existing claims.** If an issue has an assignee or a live start
   comment, do not begin a competing implementation. Reviewing, commenting,
   and designing stay open to everyone.
3. **Release what you drop.** Un-assign or comment when you stop. A claim
   with no linked branch or PR after 7 days can be treated as released.

This covers repository backlog work only. Lane work dispatched through the
A2A broker already carries its own reservation (task claims), and does not
need a second one here.

## Operator decisions and review scope

Explicit operator-approved behavior and acceptance criteria are requirements,
not suggestions for a cleanup or security-review pass. Reviewers may harden the
implementation while preserving those semantics, but must not invert defaults,
opt-in/opt-out direction, or the approved operating model without a new,
explicit operator decision. If a security concern appears to require such a
policy change, stop and present the conflict instead of silently redesigning the
change. Authority to tidy, review, approve, or merge a PR does not by itself
authorize a product-policy reversal.

Before opening a pull request:

1. Keep runtime credentials, local state, generated artifacts, private paths,
   and raw logs out of the diff.
2. Add or update tests when behavior changes.
3. Run the repository's documented checks where practical.
4. State whether the change is source-only.

Before every push, the quick check gives a signal in seconds (#2611):

```bash
bash scripts/quick-check.sh            # ~15 s; exit 0 = PASS
bash scripts/quick-check.sh --verbose  # also print every per-file ok line
```

It runs `CCC_HARNESS_PHASE=quick bash scripts/validate-harness.sh` — the same
static-phase code path CI runs, with shellcheck and the interpreter-call-site
scan limited to files changed since the base ref (`--base REF`, default the
merge-base with `origin/main`) and the scripts/ pytest pass limited to the
test files changed since the base ref — or, where pytest is missing (a node),
every main-guarded scripts/ test file run as `python3 <file>` except the
measured-slow ones on `QUICK_SKIP_SUITES`; every other check — node-name ratchet, skill
registry, skill pre-validation, architecture/side-effect contracts, tree guards
such as the doctor cron-marker registry, … — still runs, plus the changelog-fragment
check and `ruff` on changed `*.py` when ruff is installed. These are the
deterministic checks behind most red CI runs: in 2026-10-26..31, 7 of 11 failed
`harness-ci` runs were a node-name ratchet drift or a stale skill registry.
It does **not** replace CI (hook-test shards, bridge tests, mypy, full
shellcheck stay CI-only).

To run it automatically on `git push` in a **development** clone, opt in to the
pre-push hook (`git push --no-verify` bypasses it once):

```bash
bash scripts/quick-check.sh --install-pre-push
bash scripts/quick-check.sh --uninstall-pre-push
```

Installation refuses in a node's managed checkout (the one carrying
`managed-checkout-guard`, see above), over a pre-push hook it did not write,
and under a custom `core.hooksPath` — wire `scripts/quick-check.sh` into that
setup yourself.

Full local checks:

```bash
bash scripts/validate-harness.sh
ruff check .
mypy
cd bridge && python -m pytest -q
```

`validate-harness.sh` runs every tracked `*.test.sh` and takes **well over ten
minutes** on a single machine — it streams `ok …` lines as it goes, so it is
working, not hung. To get a faster signal, run one phase or one shard (CI runs
the static phase plus six shards in parallel; see
[`docs/ci-governance.md`](docs/ci-governance.md)):

```bash
CCC_HARNESS_PHASE=static bash scripts/validate-harness.sh    # no hook suites; mostly shellcheck + the scripts/ pytest pass (~2 min on 4 xdist workers)
CCC_HARNESS_PHASE=hook-tests CCC_HARNESS_SHARD=1/6 bash scripts/validate-harness.sh
```

The bridge suite is likewise ~6 minutes; it is hermetic and needs no network.

Shell suites that run under `set -o pipefail` must not pipe into `grep -q`
(#3018, #3020). `grep -q` exits on its first match. A producer that is still
writing then gets SIGPIPE, and pipefail turns the match into a failure: a 2 MB
producer failed 20 of 20 runs, and one false failure evicted an unrelated PR
from the merge queue. Source `claude/hooks/lib/test-stub.sh` and write
`<producer> | qgrep [-E|-F|-x|-v ...] PAT` instead. `qgrep` reads all of its
input before it greps. Where the shell function cannot run, inside a heredoc
stub or a `bash -c` string, keep the plain `grep -q` and mark the line
`qgrep-exempt`. The static phase ratchets the remaining lines against
`scripts/pipefail-grep-q-baseline.txt`: a new file or a higher count fails. A
lower count also fails until you run
`bash scripts/pipefail-grep-q-scan.sh --update-baseline` and commit the
baseline.

The following actions remain separate approval gates and must not be bundled
into ordinary contribution PRs: visibility changes, release/tag/package publish,
production deploy/restart/reload, database mutation, provider/Telegram live
sends, credential movement, force-push/history rewrite, or other destructive
operations.

## Changelog entries

Do **not** edit `CHANGELOG.md` or `bridge/CHANGELOG.md` in a feature PR. Add
one new fragment file instead (#2022):

- harness changes: `changelog.d/<issue-number>-<slug>.md`
- bridge changes: `bridge/changelog.d/<issue-number>-<slug>.md`

The file holds the entry exactly as it would appear in the changelog — one or
more `- ` bullets, no headings. Separate files never conflict, so open PRs no
longer collide on the changelog's first line (each collision on the merge
queue cost a new head, a CI rerun and a fresh exact-head approval). CI runs
`scripts/changelog_fragments.py check`; `preview` shows the assembled result.

## Release policy

- Version tags use `v0.MINOR.PATCH` until the harness reaches a stable 1.0
  contract. Use MINOR for user-visible features/behavior changes and PATCH for
  fixes, docs, and tooling-only bundles.
- Cut releases in trains, not on every merge. Prefer tagging after a meaningful
  issue bundle lands, with a practical upper bound of one release train per week.
- Before tagging, fold pending changelog fragments in with
  `python3 scripts/changelog_fragments.py apply` in the release PR and tag
  that PR's merge commit (the release workflow refuses a tag while any
  `changelog.d/` fragment is pending; a fragment merged after the release PR
  would otherwise block the tag), then move completed notes from `CHANGELOG.md`
  `Unreleased` into a dated version section, run the local checks above, and verify
  `scripts/ccc-version.sh` resolves the intended tag after `git fetch --tags`.
- Creating/pushing tags and GitHub Releases is a separate release approval gate;
  do not do it as part of a normal PR without explicit operator approval.
