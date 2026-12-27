# Skill autosave (Hermes-style auto-skillification)

ccc-node learns frequently-repeated procedures as skill drafts automatically.
By default a strict human review gate applies (**review** mode — stored as
`approve`; draft → human review → install). The opt-in **auto mode** (#355)
replaces it with machine gates + after-the-fact notification and rollback,
Hermes-style; since #2011 auto is no longer recommended (see
[Mode migration](#mode-migration--review-is-the-default-2011)). Three layers
cooperate:

| Layer | Trigger | What it does |
|---|---|---|
| `claude/hooks/skill-review.sh` | SessionEnd hook (interactive `claude` sessions) | LLM reviews the session transcript and stages `SKILL.md` drafts under `~/.claude/state/pending-skills/`. In auto mode it then hands fresh drafts to `skill-review/autoinstall.sh`. |
| `scripts/ccc-skill-autosave.sh` | daily cron (this doc) | Covers what hooks cannot: Telegram-bridge / SDK sessions never fire SessionEnd, so the sweep pushes their recent transcripts through the same skill-review pipeline, refreshes the deterministic candidate report (`skillsuggest/scan.sh`), and queues an owner Telegram notification — an approval reminder in approve mode, or the autoinstall install/block notice in auto mode. |
| `/skillsuggest` skill | operator (terminal or Telegram) | approve mode: reviews pending drafts + ranked candidates and installs approved skills into `~/.claude/skills/`. auto mode: post-hoc review — list, audit and roll back auto-installed skills. |
| `scripts/ccc-skill-promotion.py` | daily sweep, explicit opt-in | Every node rescans and stages owner-only local envelopes; only the central publisher collects over SSH and opens bounded **draft intake PRs** in private `jinwon-int/fleet-skills`. It never merges or publishes generated content to ccc-node. |

## Provider support (Claude / Codex / Piri / Danso)

The install/gate/ledger/rollback pipeline (`skill-review/autoinstall.sh`) is
provider-neutral: it screens a `SKILL.md` and installs the passing draft into a
skills directory. Only the **install target** and a **compatibility screen**
differ per provider. `skill-review/provider.sh` resolves both.

| Capability | Claude | Codex | Piri | Danso |
|---|---|---|---|---|
| Install target | `~/.claude/skills/<name>/` (`CLAUDE_SKILLS_DIR`) | `${CODEX_HOME:-~/.codex}/skills/<name>/` (`CODEX_SKILLS_DIR`) | `${PIRI_CODING_AGENT_DIR:-~/.piri/agent}/skills/<name>/` (`PIRI_SKILLS_DIR`) | `${CCC_DANSO_STATE_DIR:-}/home/.pi/agent/skills/<name>/` or `DANSO_SKILLS_DIR` — unset = fail-closed (#1659) |
| Machine gates (secret / node-fact / dedup / lint / claims) | ✅ identical | ✅ identical | ✅ identical | ✅ identical |
| Mode / daily cap / off-switch / ledger / rollback | ✅ identical | ✅ identical | ✅ identical | ✅ identical |
| Runtime-compat screen | n/a | ✅ isolates Claude-only drafts as pending | ✅ same screen (shared non-Claude coupling rules) | ✅ Claude couplings **and** codex couplings (`codex exec`, `~/.codex/`, `CODEX_*`) |
| Secure install dir (0700, no-symlink leaf, fail-closed) | existing dir untouched | ✅ created owner-only | ✅ created owner-only | ✅ created owner-only |
| Candidate **drafting/collection** (SessionEnd → draft) | ✅ (`skill-review.sh` + `extract.sh`) | ✅ v2 create/patch/write_file/noop engine + real `codex exec` backend + Codex-only default-ON collector (`CCC_CODEX_SKILL_COLLECTOR=false` opts out) | ✅ same collector engine over Piri distill jobs via `RuntimeCliSkillCandidateBackend`, default-ON (`CCC_PIRI_SKILL_COLLECTOR=false` opts out) | ✅ danso journal drafting branch (opt-in `CCC_SKILL_DANSO_DRAFTING=1`, #1660) + `DansoSkillCandidateBackend` collector (#1662) |
| Use evidence for the promotion gate (`usage_unproven`, #3169) | `"tool":"Skill"` rows (Read/Bash rows are views, #2881) | Skill rows + `"tool":"Read","runtime":"codex"` rows outside audit bursts | Skill rows + `"runtime":"piri"` Read rows outside audit bursts | Skill rows + `"runtime":"danso"` Read rows outside audit bursts ([danso skill usage](danso-skill-telemetry.md)) |

Select the provider explicitly with `CCC_SKILL_PROVIDER=claude|codex|piri|danso`.
When unset it auto-detects: a node with a Codex home but no `~/.claude` and no
`claude` binary resolves to `codex`; everything else stays `claude`
(back-compatible — existing Claude nodes are unchanged). **Piri and danso are
explicit-only**: bridge nodes commonly carry a `~/.piri/agent` tree or a danso
state dir for A2A workers while their interactive lane stays Claude, so set
`CCC_SKILL_PROVIDER=piri` (or `danso`) in the collector/installer environment
(cron line or systemd drop-in) for those install targets to engage. The danso
target resolves only from `DANSO_SKILLS_DIR` or `CCC_DANSO_STATE_DIR`
(`<state>/home/.pi/agent/skills` — the HOME the bridge fixes for danso,
`bridge/core/danso_runtime.py`); with neither set the danso lane fails closed
instead of guessing the interactive `~/.pi/agent/skills` root, which bridge
danso sessions never read (#1659).

**Danso is a full provider as of #1657 (owner decision B).** Danso already
reads Agent Skills from `$HOME/.pi/agent/skills`, and the bridge fixes danso's
HOME to `<CCC_DANSO_STATE_DIR>/home`, so bridge danso consumes exactly
`<state>/home/.pi/agent/skills` — the install target above. Its journal is
Pi Session JSONL v3 compatible (the piri normalizer projects it), the distill
danso backend is reused for skill-candidate collection, and the a2a review
lane gains a danso reviewer wrapper (#1665). The one danso-side gap — no stdin
prompt — is handled with `--system-context-file` wrappers, never by changing
how verdict packets flow.

The Codex install pipeline (gates, cap, ledger, rollback, concurrency-safe
single-runner lock) is complete and covered by
`claude/hooks/skill-review/codex-autoinstall.test.sh`.

The Codex-native **collection engine** — `bridge/memory/skill_candidate.py`
(#667) — is landed too: a `SkillCandidateOutput` schema deliberately **separate**
from the memory-fact `DistillExtractionOutput` (it reuses only the neutral
`DistillProvenance`/`DistillTrigger`/snapshot transport), a backend `Protocol`,
and an idempotent owner-only `SkillCandidateSink` that stages pending-draft dirs
in the exact contract the installer above consumes. A staged draft installs into
`CODEX_HOME/skills` end-to-end via `CCC_SKILL_PROVIDER=codex` autoinstall
(covered by `bridge/tests/test_skill_candidate.py`). The real `codex exec`
backend (`CodexExecSkillCandidateBackend`) reuses the schema-neutral isolation
runner `run_codex_exec` (factored out of the memory distill backend, behavior
unchanged) with the skill schema/prompt/parser and a redacted stdin payload.

The collector loop is default **on for Codex nodes**
(`CCC_CODEX_SKILL_COLLECTOR=false` opts out).
`SkillCandidateCollectorWorker` reads the distill journal's snapshots
**read-only** (it never claims or mutates a distill job, so memory distill is
unaffected), drafts via the backend, and stages pending drafts through the
idempotent sink for the provider-aware installer. Composition remains
three-guarded (Codex node **and** no explicit opt-out **and** a distill journal),
so Claude startup is unchanged. A sweep attempts one unprocessed job by default
(`CCC_CODEX_SKILL_COLLECTOR_MAX_JOBS_PER_SWEEP`, range 1–10), shares the
autonomous Codex usage meter, takes a non-blocking per-job lease, refunds
reservations abandoned before provider start, and durably backs off failed or
canceled attempts. See
[`codex-skill-collector-activation.md`](codex-skill-collector-activation.md)
for deployment verification and opt-out rollback. This changes candidate
staging only; `CCC_SKILL_AUTOSAVE_MODE` remains `approve` by default.

### Incremental proposals (#751)

The Codex collector now prefers improving an eligible existing skill over
creating a near-duplicate. Its bounded, redacted inventory contains at most
eight unpinned `autosave-managed` skills, four safe files per skill, 16 KiB per
file and 64 KiB total content. Read-only overlap metadata enters model input
only after credential, endpoint, node-fact and prompt-injection sanitization.
Inventory is advisory: apply always reclassifies and reopens the exact target
under the ownership lock.

Each owner-only pending directory contains exactly one `proposal.json` plus
`meta.json`. The action is one of:

- `create`: a complete new `SKILL.md`;
- `patch`: one unique old-text replacement in `SKILL.md` or an allowlisted
  `references/`, `scripts/` or `templates/` file, bound to its exact SHA-256;
- `write_file`: no-replace creation below an allowlisted support directory,
  bound to provenance revision/hash and `expected_absent=true`;
- `noop`: records the job complete without staging a draft.

A `patch` that rewrites the `SKILL.md` `description` must carry trigger
wording too (`incremental_description_trigger_missing`, same shared pattern as
the install lint). Body-only patches to an older skill whose description
predates the rule still apply.

Patch and support-file apply run entirely inside the ownership mutation lock.
The engine rechecks ownership, pin state, hashes, path components, link count,
content gates and support caps. It fsyncs a body-free `prepared` ledger row
before mutation and a terminal row after it. An owner-only backup supports
crash recovery; the existing whole-skill archive rollback remains available
for autosave-created skills. Replay after an interrupted terminal append
reconciles the exact target and marker and records one terminal outcome.
Automatic daily-cap reservation uses this same locked ledger, so concurrent
workers cannot consume the final slot twice. Automatic mutation is limited to
rollback-eligible autosave-created skills; an operator-adopted skill can be
improved through explicit approval but is never changed unattended.
Existing-file updates use a Linux `renameat2(RENAME_NOREPLACE)` claim and
no-replace publish sequence. A non-cooperating same-owner rename can cause a
brief unavailable/conflict state, but its entry is preserved rather than
silently overwritten; recovery then fails closed for operator resolution.

In auto mode a proposal takes the same reviewer gate as a new draft (#3366).
The pre-screen shows the reviewer the whole skill as it would read after the
change (`ownership.py preview-proposal`, the plan the apply step uses) and names
the changed file in `provenance.update`. `approve` applies, `revise`/`reject`
moves the proposal to the restorable archive, and an unscreened one waits. A
proposal whose target has changed since is reported as blocked.

Review and apply a v2 draft without copying files by hand:

```bash
AUTO="${CCC_CLAUDE_DIR:-$HOME/.claude}/hooks/skill-review/autoinstall.sh"
bash "$AUTO" render <draft-id>
bash "$AUTO" apply <draft-id>
```

`render` shows target, expected hashes, provenance and exact diff/content.
`apply` routes through the locked ownership engine and archives the reviewed
draft. A directory containing both legacy `SKILL.md` and v2 `proposal.json`
fails closed. Schema-v1 create-only backend output remains accepted and is
migrated in memory; new backend output uses strict schema v2.

## Codex rollout drafting (#1353, opt-in)

The sweep's main loop drafts only from the Claude transcript tree
(`~/.claude/projects/**.jsonl`). Codex sessions live in
`${CODEX_HOME:-~/.codex}/sessions/YYYY/MM/DD/rollout-*.jsonl` with a different
record shape, so their procedures never reach the drafting brain. When opted
in, the sweep runs a **codex branch** right after the Claude draft loop:

1. `codex-rollout-normalize.py` projects each rollout into the Claude
   transcript shape (user/assistant text rows + Bash `tool_use` rows; the
   `bash -lc` wrapper is unwrapped to the script payload) into a branch-local
   tree at `<CCC_STATE_DIR>/codex-normalized/<encoded-cwd>/<session-id>.jsonl`.
   Injected noise (session_meta/base_instructions, developer-role instruction
   blocks, turn_context/world_state/token_count/reasoning) is discarded.
   Headless rollouts that record the conversation only as `event_msg` fall
   back to those events; when real `response_item` messages exist they are
   skipped so turns are not duplicated.
   The record mapping lives in the shared trajectory adapters
   (`claude/hooks/lib/trajectory_render.py`, #2388); see
   [`trajectory-render.md`](trajectory-render.md).
2. The projected transcript is pushed through the SAME `skill-review.sh`
   pipeline with `CCC_SKILL_PROVIDER=codex` and
   `CLAUDE_PROJECTS_DIR=<normalized tree>` — provider.sh routes installs to
   `$CODEX_HOME/skills`, promotion staging reads the branch provider from
   `.autosave-meta.json`, and `scan.sh` reuses the normalized tree via
   `CLAUDE_PROJECTS_DIR` unchanged. The pending queue and the autoinstall
   daily-cap ledger stay shared (`CCC_SKILL_REVIEW_STATE_DIR`), so install
   counts sum across both branches.
3. A separate regrowth ledger (`skill-autosave.codex-seen`, same 16 KiB
   semantics as the Claude branch) prevents re-processing unchanged rollouts.
   The branch has its **own** `MAX_SESSIONS` per-run budget (not shared with
   the Claude branch, #1824); only the pending queue and the autoinstall
   daily cap are shared. `CCC_SKILL_AUTOSAVE_TOTAL_MAX_SESSIONS` bounds the
   cross-branch sum (default 3 since #1647; explicit `0` = no cap).

**Opt in** with `CCC_SKILL_CODEX_DRAFTING=1` (or `1` in
`<CCC_STATE_DIR>/skill-autosave.codex-drafting`). Default is off: nodes without
the flag pay nothing — the sessions tree is not walked (only a first-hit
recency probe feeds the #1867 `WARN lanes-not-enabled` signal).

Safety rails:

- Sessions with `originator=="codex_exec"` are excluded at projection time —
  machine-driven runs must not self-reference into skill drafts (the same bias
  control as promotion's self-review ban). `CCC_SKILL_CODEX_INCLUDE_EXEC=1`
  (or `--include-exec`) lifts it.
- Projection is capped at 512 KiB per session (`--max-bytes`); the downstream
  tail bounds (extract.sh 500 lines / 60 KiB) apply unchanged.

Canary guidance: enable on the heaviest codex-using (hybrid) node first,
observe 1–2 weeks of draft quality, cost, and zero codex_exec self-reference
before rolling fleet-wide.

## Danso journal drafting (#1660, opt-in)

danso session journals are Pi Session JSONL v3 compatible, so the sweep's
**danso branch** projects them with the same `piri-session-normalize.py` and
pushes them through the same `skill-review.sh` pipeline with
`CCC_SKILL_PROVIDER=danso`. Journals live under
`<CCC_DANSO_STATE_DIR>/{journals,chatgpt-journals,glm-journals}[-audience/<scope>]/`;
the normalized tree replaces the encoded-cwd layout with a project directory
derived from the journal root + audience scope. The projector probes a shared
non-blocking flock and defers journals the danso CLI is actively writing.

**Opt in** with `CCC_SKILL_DANSO_DRAFTING=1` (or `1` in
`<CCC_STATE_DIR>/skill-autosave.danso-drafting`), and provide
`CCC_DANSO_STATE_DIR` in the sweep environment — the cron installer bakes both
(`--danso-drafting` and `--danso-state-dir`; #1655 introduced the baking
mechanism for piri, the #1657 owner-decision-B follow-up extended it to
danso). Default off. Drafts carry `provider: danso` in `meta.json`, so
autoinstall routes them into `<state>/home/.pi/agent/skills` (#1659) and the
regrowth ledger `skill-autosave.danso-seen` prevents re-processing.

Drafting LLM on danso nodes: set `CCC_SKILL_REVIEW_LLM_CMD` to the
`danso-review-agent.sh` wrapper (#1665 — danso has no stdin prompt), e.g.
`CCC_SKILL_REVIEW_LLM_CMD="danso-review-agent.sh --model glm-5.3-flash"` with
`DANSO_GLM_*`/`DANSO_OPENAI_*`/`DANSO_CHATGPT_*` credentials in the worker env.

## One draft per transcript — hook and sweep share the regrowth ledger (#2642)

The sweep records every transcript it processed in
`~/.claude/state/skill-autosave.seen` (`<session>\t<ts>\t<size>`) and drafts it
again only after it grew by `CCC_SKILL_AUTOSAVE_REGROWTH_BYTES` (16 KiB). Until
#2642 the SessionEnd hook neither read nor wrote that file, so one interactive
session produced two drafts: the hook's at session end and the sweep's that
night (or, for a session the sweep caught mid-flight, the sweep's first and the
hook's at the end). On 2026-11-03 that was 17 of 68 weekly pending drafts
across six nodes (25%).

`skill-review.sh` now treats hook triggers (`sessionend`) like a sweep pass:

| moment | behaviour |
|---|---|
| after a hook-triggered review finishes (any staged count; not after an extraction failure) | writes the session's row with the transcript size it drafted from — the sweep's existing check then skips it |
| before a hook-triggered review starts (after the cooldown check) | skips when the ledger holds the session and the transcript grew less than 16 KiB since; log line `skip reason=already-drafted session=… ledger_size=… size=…` |
| `manual` trigger | exempt both ways: the sweep keeps its own row bookkeeping, and an operator's manual call always runs and leaves no row |

`CCC_SKILL_REVIEW_LEDGER_DEDUPE=off` (in the hook's environment) restores the
independent paths. The sweep's loop is unchanged; the Codex / Piri / Danso
branches keep their separate `skill-autosave.<provider>-seen` ledgers because
no hook drafts those transcripts.

## Enable the daily sweep

```bash
# preview (dry-run is the default)
scripts/install-skill-autosave-cron.sh

# install (daily 20:45 UTC / 05:45 KST by default)
scripts/install-skill-autosave-cron.sh --apply

# remove
scripts/install-skill-autosave-cron.sh --remove --apply
```

`setup.sh` installs the sweep script to `~/.claude/hooks/ccc-skill-autosave.sh`
but — consistent with the other cron installers — never schedules it itself.
The installer converts the default `20:45 UTC` target into the host cron
daemon's local timezone when writing the crontab (`45 5` on KST hosts,
`45 20` on UTC hosts), and writes a managed `CRON_TZ` block pinned to that
detected system timezone. Cron implementations that support `CRON_TZ` honor
the pin; implementations that do not continue evaluating the already-local
schedule in the system timezone. An explicit `--schedule` or
`CCC_SKILL_AUTOSAVE_CRON` value is interpreted as a raw host-local cron
schedule.

Provider lane (#1655): `--provider claude|codex|piri|danso` bakes
`CCC_SKILL_PROVIDER=…` into the cron line (default: inherit
`$CCC_SKILL_PROVIDER`, else no provider and the sweep auto-detects as before).
`--piri-drafting` / `--codex-drafting` / `--danso-drafting` bake
`CCC_SKILL_PIRI_DRAFTING=1` / `CCC_SKILL_CODEX_DRAFTING=1` /
`CCC_SKILL_DANSO_DRAFTING=1`, and `--promotion-providers claude,piri` (danso
accepted as a member) bakes `CCC_SKILL_PROMOTION_PROVIDERS` so the scheduled
sweep's promotion staging scans
the same non-default provider roots (without it the promoter default
`claude,codex` applies and non-claude candidates are drafted+installed but not
staged). piri is explicit-only, so a piri node schedules
with `--provider piri --piri-drafting`; a danso node schedules with
`--provider danso --danso-state-dir <state>` (`--danso-state-dir` bakes
`CCC_DANSO_STATE_DIR` — inheritable from the environment — without which the
scheduled danso lane fails closed, #1659); hand-editing the crontab is no longer
needed and does not survive a reinstall. Downstream, drafts staged by each
branch carry their provider in `meta.json`, and autoinstall routes every draft
to its own install root (claude drafts → `~/.claude/skills`, piri drafts →
`~/.piri/agent/skills`) within the same run — the autoinstall summary reports
the routed providers.

Re-runs keep the lane (#1867): a re-run reads the existing managed entry and
carries forward the baked `CCC_SKILL_PROVIDER`,
`CCC_SKILL_{PIRI,CODEX,DANSO}_DRAFTING`, `CCC_DANSO_STATE_DIR` and
`CCC_SKILL_PROMOTION_PROVIDERS` unless an explicit flag (or inherited env)
sets them, printing `NOTICE: kept lane settings …` on stderr. `--reset-lane`
drops them on purpose. The same carry-forward applies to the cross-branch
drafting cap (#1647): `--total-max-sessions N` bakes
`CCC_SKILL_AUTOSAVE_TOTAL_MAX_SESSIONS=N` (inheritable from the environment;
non-negative integer, `0` = no cap), a flagless re-run keeps a baked value —
including a hand-edited one — and `--reset-lane` drops it so the sweep default
(3) applies again. Without it nothing is baked and the sweep default applies.
Every `--apply` appends a row (ts, action, gen, invoked
and rendered argv, preserved keys) to
`<state>/skill-autosave-cron.history.jsonl` (mode 600). At sweep time, a
non-Claude lane that is not enabled — with no explicit
`CCC_SKILL_<LANE>_DRAFTING` value — while its session tree has a session inside
the window logs `WARN lanes-not-enabled lanes=…` (set the value to `0` to mark
a deliberate opt-out).

## Telegram notification

The sweep writes a short, redaction-safe summary file into the bridge push
spool (`~/.claude/state/telegram-spool/`); the bridge `PushNotifier` delivers
it to the owner chat. The sweep never touches the bot token. Delivery requires
the bridge opt-in in the bridge `.env`:

```dotenv
CCC_PUSH_ENABLED=true
# CCC_PUSH_CHAT_ID=<owner chat id>   # optional when ALLOWED_USER_IDS has one entry
```

A notification fires only when the pending-draft count changed since the last
notification, so a quiet node stays quiet.

## Review / approve from Telegram

Ask the bot to run `/skillsuggest` (or "스킬 후보 검토해줘"). It lists pending
drafts and ranked candidates. Legacy create-only drafts retain their existing
review path; v2 proposals are rendered and applied through `autoinstall.sh`
as shown above. In the default approve mode nothing is installed or mutated
without approval.

An owner-operated Claude bridge using audience-scoped memory keeps SDK
`setting_sources=[]` so host hooks and unscoped memory settings stay isolated.
For an explicit `/skillsuggest`, `/skill skillsuggest`, or equivalent
`/command`, the bridge instead resolves only the matching owner-owned,
not-group/world-writable, non-symlinked `SKILL.md` under its trusted skill
roots and asks Claude to read that exact file. Other filesystem settings and
unknown slash commands remain disabled/native respectively.

## Mode migration — review is the default (#2011)

The owner decision in #2011 (2026-09-27) makes **review** the fleet default:
LLM-drafted skills wait in the pending queue until a human reviews them
(`/skillsuggest`), and only then install. `review` is an accepted alias of the
canonical `approve` value — every reader (`ccc-skill-autosave.sh`,
`skill-review/autoinstall.sh`, `skill-review.sh`) treats anything that is not
exactly `auto` as the human gate, so an unset, empty or unknown mode already
fails safe. New nodes therefore start in review mode with no action.

**Existing `auto` nodes are not flipped silently.** A node's mode is a
per-node operator decision recorded in its own state file (the #355 contract
below, and the `/skillsuggest` "ask before changing it" rule); a harness update
does not rewrite node state behind the operator's back. Instead an auto node
now surfaces the change until it is migrated explicitly:

- `ccc-skill-autosave.sh status` prints `mode: auto (source: …)` followed by an
  `advisory:` line with the migration command;
- every sweep logs `mode-advisory mode=auto source=<env|state-file>
  prescreen=off recommended=review` to `~/.claude/state/skill-autosave.log`.

Since #2631 (below) both fire only for auto **with the prescreen reviewer gate
switched off** (`CCC_SKILL_AUTOINSTALL_REQUIRE_PRESCREEN=0`).

Migrate with the explicit, idempotent one-shot command:

```bash
~/.claude/hooks/ccc-skill-autosave.sh set-mode review   # auto -> approve (review)
~/.claude/hooks/ccc-skill-autosave.sh status            # verify: mode: approve (source: state-file)
```

`set-mode review|approve|auto` writes the canonical value atomically and
owner-only (0600) to `~/.claude/state/skill-autosave.mode`, logs
`set-mode from=<old> to=<new>`, and is a no-op (`unchanged`) when the file
already holds the target. It works while the sweep is paused
(`skill-autosave.disabled`), and warns when an env `CCC_SKILL_AUTOSAVE_MODE`
(cron entry or shell profile) would still override the file. Skills that auto
mode already installed stay installed; audit or undo them with
`autoinstall.sh list` / `rollback <name>` (see `/skillsuggest` step 1b).

**Recommendation for remaining auto nodes (#1647, owner decision 2026-09-29).**
Together with the new default cross-branch drafting cap
(`CCC_SKILL_AUTOSAVE_TOTAL_MAX_SESSIONS`, default 3 — see Operations), nodes
still in auto mode are recommended to run `set-mode review`, so drafts reach
the human gate instead of adding unreviewed installs and promotion-staging
inflow. This is a recommendation, not an automatic change: each node's switch
is a separate, per-node operator approval, and the harness never flips the
mode itself. The `status` advisory and the sweep's `mode-advisory` log line are
the hint to act on. The effect of both measures on the staging backlog is
re-measured two weeks after the default change (2026-10-13) to decide whether
#1647 can close.

**Superseded for gated auto (#2631, owner decision 2026-11-03).** #2631 put a
machine reviewer in front of every auto install: the prescreen (#2183, rubric
A–H) must return `approve`; `revise`/`reject` drafts move to a restorable
archive (`pending-restore`); installs stay under the daily cap
(`CCC_SKILL_AUTOSAVE_DAILY_CAP`, default 3). On that basis the owner approved
`set-mode auto` on every node (Family Wiki operations log, 2026-11-03), which reverses
#2011's "migrate auto nodes back to review" for gated auto. So an auto node
with the gate on (the default) shows a factual `gate:` line in `status` and no
advisory, and the sweep logs none; the advisory and its log line remain for
auto with `CCC_SKILL_AUTOINSTALL_REQUIRE_PRESCREEN=0`, which is the #2011
situation (no reviewer before install). The built-in default stays `approve`:
a node with no mode file still starts at the human gate.

## Draft-time gates (#2239)

The drafting hook (`claude/hooks/skill-review.sh`, both the manual verb and the
SessionEnd hook — they share one staging loop) runs three cheap gates over
every model candidate **before** it is written into `pending-skills/`. Until
#2239 a candidate only needed a name and a frontmatter fence to be staged, and
the two defects behind 85%+ of fleet intake "revise" verdicts — missing trigger
wording and duplication — were only caught downstream (auto-mode installer,
intake reviewer, or a human). A candidate is rejected when:

1. **`description-trigger`** — the normalized `description` has no trigger
   wording. Same single pattern as the install and promotion gates
   (`skill-review/description_trigger.py`, the fleet-skills `TRIGGER_RE`
   copy). Unlike those gates this one is a pre-filter, so when the check
   cannot run (no `python3`, helper missing) it logs
   `draft-gate description-trigger unverifiable ... pass-through` and stages
   the draft; the fail-closed gates behind it are unchanged.
2. **`duplicate`** — the name (normalized) or description resembles
   (i) an installed skill in the drafting provider's skills root (the same
   root `autoinstall.sh` routes that draft to; an existing `<root>/<name>` dir
   counts too), at description-token Jaccard ≥ `CCC_SKILL_DEDUP_JACCARD_PCT`
   (default 60, shared with the installer's `dedup` gate), or (ii) an
   undecided draft already in `pending-skills/`, at the **stricter**
   `CCC_SKILL_DEDUP_PENDING_JACCARD_PCT` (default 75 — pending drafts are
   unreviewed variations, so the installed-level threshold would reject too
   many genuinely different follow-ups). `CCC_SKILL_DEDUP_MIN_UNION`
   (default 6) is the minimum token-union size before the Jaccard test
   applies. Tokens drop the shared trigger words, as before. The matched
   skill name is recorded in `reject.json` (`matched`, `match.scope`
   `installed|pending`, `match.kind` `already-exists|name-similar|description-similar`).
3. **`session-cap`** — more than `CCC_SKILL_REVIEW_MAX_CANDIDATES` candidates
   (default **1**; `0` = no cap) have already been staged from this session.
   The quality gates run first, so a capped candidate is one that would
   otherwise have been staged.

Rejected drafts are **never deleted**. Each goes to
`~/.claude/state/skill-autosave-archive/draft-rejected/<id>/` (dirs 0700,
files 0600; `CCC_SKILL_REVIEW_REJECT_DIR` overrides the root) with the
normalized `SKILL.md`, `meta.json` (the candidate record, `status: rejected`)
and `reject.json` `{reason, session, ts, name, id, trigger, provider[, matched,
match]}`; the root keeps a `manifest.jsonl` row per rejection in the
pending-expire shape, so `ccc-skill-autosave.sh pending-restore <id>` moves one
back into the queue for a human second look. The review log gets one line per
rejection, `candidate rejected reason=<reason> name=<name> id=<id> [matched=…]`,
and `skill-review-last.json` carries `staged`, `draft_gates: on|off` and
`rejected: {trigger, duplicate, session_cap}` for the run.

`CCC_SKILL_REVIEW_DRAFT_GATES=off` (also `0|false|no`) bypasses all three gates
for tests and operations; the default is on. A deployed tree that lacks
`skill-review/gates-lib.sh` logs `draft-gates off reason=gates-lib-missing` and
stages as before rather than rejecting blind. The dedup helpers (`norm_name`,
`desc_tokens`, `gate_dedup`, the thresholds) live in that shared lib; the
installer sources it and its `dedup …` verdicts are unchanged.

## Auto mode — unattended install with post-hoc review (#355)

Opt in per node (default stays `approve`/review; existing nodes are unchanged).
**Not recommended since #2011** — prefer review mode:

```bash
export CCC_SKILL_AUTOSAVE_MODE=auto              # env (wins), or
~/.claude/hooks/ccc-skill-autosave.sh set-mode auto   # durable state file
```

Drafting is unchanged. What changes is the gate: instead of a human,
`claude/hooks/skill-review/autoinstall.sh` (installed to
`~/.claude/hooks/skill-review/autoinstall.sh`) runs deterministic machine
gates over each pending draft — the Hermes trust model of a narrow write
surface + enforced authoring standards + after-the-fact visibility:

1. **Secret scan** (hard-fail): the redaction scanner's pattern family — GitHub
   /API/AWS tokens, private keys, bearer tokens, literal credential
   assignments, leaked `[REDACTED]` markers, long token-like strings.
2. **Node-specific facts**: `/home/<user>`-style absolute paths, `/root/`
   paths, non-loopback IPs, `user@host`/emails (git@github.com allowed).
3. **Dedup** against installed skills: existing directory is never
   overwritten; normalized-name and description-similarity matches are blocked.
   The similarity tokens drop the shared trigger words (`use`, `when`,
   `before`, `after`, …) so trigger-first descriptions do not look alike just
   because they all open with "Use when".
4. **Structure lint** (Hermes HARDLINE-style + Agent Skills spec): frontmatter
   with kebab-case `name` (≤64, no leading/trailing/consecutive hyphens),
   routing-friendly `description` (20–1024 chars), non-trivial body with
   headings, and an optional `compatibility` field of at most 500 chars
   (agentskills.io spec).
   The `description` must also carry **trigger wording** — say WHEN to use the
   skill, ideally first ("Use when …", "When …", "Before …", or Korean
   "…할 때 사용" / "… 시 적용"). The agent picks a skill from its description
   alone and the per-turn skill listing truncates it, and fleet-skills
   `scripts/validate.py` ERRORs on approved skills without it
   (fleet-skills#315/#316), so a trigger-less draft would install locally and
   then fail promotion. It is isolated as `lint description-trigger`
   (`lint description-trigger-unverifiable` if `python3` or the helper is
   missing — fail closed). The pattern lives only in
   `claude/hooks/skill-review/description_trigger.py`, a verbatim copy of the
   fleet-skills `TRIGGER_RE`; change fleet-skills first, then copy it there.
   `description-trigger.test.sh` compares the two when
   `CCC_FLEET_SKILLS_VALIDATE=<fleet-skills>/scripts/validate.py` is set.
   The drafting prompts (`skill-review/extract.sh` and the bridge collector)
   ask for exactly this shape: trigger first, then what the skill does, at most
   300 characters, no incident numbers or node names, a general reusable name,
   and an overlap check against the installed skills list before proposing a
   new skill.
   Before any gate runs, the `description` line is re-rendered **YAML-safe**
   (#2032): plain when YAML reads the text back unchanged, otherwise one
   double-quoted line. fleet-skills `validate.py` parses frontmatter with PyYAML
   (fleet-skills#328), and an unquoted `": "` (invalid YAML) or `" #"` (comment
   truncation) fails it. The renderer is `bridge/utils/skill_frontmatter.py`
   (installed as `~/.claude/hooks/ccc_skill_frontmatter.py`; stdlib only, with a
   `yaml.safe_load` round-trip where PyYAML exists); a missing renderer blocks
   the draft as `lint description-yaml-unsafe`. Staging (`skill-review.sh`),
   incremental `SKILL.md` patches (`ownership.py`), the promoter's frontmatter
   autorepair and reviser republish use the same renderer, and the promoter's
   node-side snapshot refuses an unsafe line as `skill_description_yaml_unsafe`
   (an autorepair code). Every line-by-line reader decodes quoted values with
   the matching `unquote_scalar` (shell readers: `lib/skill-frontmatter.sh`).
5. **Body size** (progressive disclosure): a `SKILL.md` over 500 lines is
   isolated as `size oversized-body` — the author splits it into
   `references/` with read-when pointers per the official guidance.
6. **Codex-compat** (Codex provider only): a draft that hard-codes the Claude
   CLI (`claude -p`), the `~/.claude` tree, or `CLAUDE_*` env can't run on a
   Codex node, so it is isolated as pending (`codex-incompat <label>`) instead
   of installed. Prose that merely mentions "Claude Code" is untouched.
7. **Unverified factual claims**: a draft that asserts an exit code, an HTTP
   status, or a pinned version while giving the reader **no way to re-derive
   it** is isolated as pending (`unverified-claim <exit-code|http-status|version-pin>`).
   Any one of a URL, a `file.ext:line` source reference, a shown
   `--help`/`--version` invocation, or a dated "verified" marker satisfies it.
   A cited URL answering 404/410 blocks as `dead-citation http-404`; template
   placeholders (`OWNER`/`REPO`/`NUM`) and private GitHub resources (re-checked
   through `gh`) are exempt, and any network trouble fails **open** so an
   offline cron never blocks on it. Disable with `CCC_SKILL_GATE_CLAIMS=0`;
   skip only the URL probe with `CCC_SKILL_GATE_URLCHECK=0`.

   This gate checks **citability, not truth** — a machine cannot know whether a
   claim is correct, only whether a reader could check it. It is a floor, not a
   guarantee: a fabricated CLI flag, an inverted rule, or a `grep` pattern that
   can never match all pass it. Auto mode still needs periodic factual audit of
   what it has installed.

Passing drafts are installed to `~/.claude/skills/<name>/` immediately and
recorded in the `installed-by=autosave` ledger
(`~/.claude/state/skill-autosave-install.jsonl`) plus an in-dir
owner-only `.autosave-meta.json` v2 provenance marker. Every ledger row
(`install` from the auto and owner-approved paths, and `rollback`) carries the
routed install lane as `provider` (claude|codex|piri|danso) from #1823 on.
Rows written before that change have no `provider` and cannot be backfilled:
per-provider counts over them are inferred (a `rollout-` session_id prefix is
the codex branch; the draft `meta.json` provider exists only for drafts staged
after #1654) and must be labelled as such. Failing drafts are
**never dropped**: they stay
in the pending queue with an `autosave-block.json` reason and keep the normal
human review path. The Telegram push becomes a post-hoc notice ("스킬 자동
설치 N건 …"), not an approval request.

Safety rails:

- **Daily cap**: at most `CCC_SKILL_AUTOSAVE_DAILY_CAP` (default 3) installs
  per UTC day; over-cap drafts stay pending and retry later.
- **Off-switch**: `touch ~/.claude/state/skill-autosave.disabled` also stops
  auto installs.
- **Fleet autonomy guard (#386)**: a single switch above every layer's own
  mode. `CCC_AUTONOMY=kill` (or `touch ~/.claude/state/autonomy.kill`) halts all
  autonomous installs; `CCC_AUTONOMY=dry-run` (or `autonomy.dry-run`) gates and
  reports what *would* install (`dry_run:true`, `would_install:[…]`) but writes
  nothing. Default `active` — existing nodes are unchanged. **The daily sweep
  honours the same switch**: under `kill` it exits before doing anything — no
  deterministic scan, no drafting LLM call, no pending-draft staging, no notify
  (`ccc-skill-autosave.sh status` shows the live `autonomy:` line). `dry-run`
  and `active` let the sweep run so drafts still stage for human review; the
  install layer self-guards, so nothing auto-installs under `dry-run`.
  Every layer that the switch stops or gates (skill-autosave sweep, autoinstall,
  distill) appends one **body-free** line — `{ts, layer, state, detail}`, no
  payload — to a shared fleet ledger at
  `~/.claude/state/autonomy-ledger.jsonl` (owner-only `0600`, newest
  `CCC_AUTONOMY_LEDGER_MAX` lines, default 500), so an operator can see in one
  place what the kill/dry-run switch actually blocked across the node:
  `tail ~/.claude/state/autonomy-ledger.jsonl`.
- **Rollback, always**: every autosave-created install is reversible,
  individually or in bulk — archives to
  `~/.claude/state/skill-autosave-rollback/`, never deletes, and uses the
  shared ownership classifier rather than marker presence alone. Adopted,
  pinned, managed/bundled, conflicting, drifted, and unreadable skills are
  refused:

  ```bash
  ~/.claude/hooks/skill-review/autoinstall.sh list
  ~/.claude/hooks/skill-review/autoinstall.sh rollback <name>
  ~/.claude/hooks/skill-review/autoinstall.sh rollback --all
  ~/.claude/hooks/skill-review/autoinstall.sh status
  ```

- **Node-local by default**: auto mode itself never touches the ccc-node
  template repo. The separate promotion boundary below is explicit opt-in and
  PR-first; without that opt-in every generated skill remains local.
- **Concurrency-safe**: an atomic single-runner lock means the same checkpoint
  processed many times at once installs exactly once — no duplicate
  candidate/ledger/install rows.

## Private central intake through draft PRs

The intake helper closes the fleet-sharing gap without granting generated
content or every node direct GitHub authority. Enable local staging per node
with an owner-only state file:

```bash
printf 'true\n' > ~/.claude/state/skill-promotion.enabled
chmod 600 ~/.claude/state/skill-promotion.enabled
python3 ~/.claude/hooks/ccc-skill-promotion.py status
python3 ~/.claude/hooks/ccc-skill-promotion.py run --dry-run
```

Providers (#1653): staging scans the provider roots selected by
`CCC_SKILL_PROMOTION_PROVIDERS` (default `claude,codex`; `piri` and `danso`
are valid entries). piri nodes opt in explicitly —
`CCC_SKILL_PROMOTION_PROVIDERS=claude,piri` — and the piri root follows the
shared path rule (`$PIRI_CODING_AGENT_DIR` or `~/.piri/agent`, plus `/skills`;
override with `CCC_SKILL_PROMOTION_PIRI_SKILLS_DIR`). danso (#1663) opts in
the same explicit way, and its root resolves
`CCC_SKILL_PROMOTION_DANSO_SKILLS_DIR` → `DANSO_SKILLS_DIR` →
`$CCC_DANSO_STATE_DIR/home/.pi/agent/skills` (#1659/#1662 contract); an
unresolved chain simply omits the entry — a node that does not consume danso
gets no invented root, and selecting `danso` there fails fast with
`provider_root_unresolved`. The publisher's envelope
validation and the fleet-skills intake path accept the same provider set, so a
staged piri candidate publishes as `intake/<node>/piri/<candidate-id>/` — and
a staged danso candidate as `intake/<node>/danso/<candidate-id>/`. The
autorepair/revise LLM command defaults to `claude -p --disallowed-tools *`; on
non-Claude nodes set `CCC_SKILL_REVIEW_LLM_CMD` to that node's neutral LLM
command, otherwise autorepair fails (and the candidate blocks instead of
repairing). For a danso node the neutral command is a thin stdin-saving
wrapper around the distill invocation (`danso --provider glm --model …
--no-tools --max-turns 1 --sandbox host --cwd … --session …
--system-context-file <packet> -p "…"`), since danso takes prompts only via
`--system-context-file` (#1657).

`run` never calls GitHub or SSH. It writes a `0600` content-addressed envelope
under `~/.claude/state/skill-promotion/outbox/`; `export` is a read-only SSH
transport command, and a successful central publication moves the retained
envelope to the owner-only `sent/` directory.

### `usage_unproven`: a draft must prove use before it leaves the node (#2239 L1)

`run` stages an autosave-managed skill only when its origin node has actually
invoked it. The gate counts recorded Skill-tool uses for the name on this node
— the larger of `use_count` in `state/skill-autosave-usage.json`
(`<provider>:<name>`) and the `"tool":"Skill"` rows in
`state/skill-usage/usage.jsonl` (never their sum; a lower bound, read through
the curator's own ledger readers so curator, usage report and this gate cannot
disagree). For a codex, piri or danso draft — runtimes without a Skill tool,
whose loggers record a load as a Read row tagged with the runtime — the
same-runtime `"tool":"Read"` rows outside an audit burst
(`curator.audit_burst_indices`) count too (#3169); a Claude draft still counts
Skill rows only. Fewer than `CCC_SKILL_PROMOTION_MIN_SKILL_USES` (default **1**,
0..100) uses → the candidate is reported in `blocked` as
`{provider, name, code: "usage_unproven", uses: N}` and no envelope is written.
`CCC_SKILL_PROMOTION_REQUIRE_USAGE=false` turns the gate off (default on, env
only, no state-file switch); any other value fails closed with
`require_usage_invalid`. `status` echoes both under `effective`.

A missing or unreadable ledger counts as **0 uses here**. That deliberately
differs from the curator's "missing telemetry is never zero use" rule (#1739):
that rule protects the archive decision, whereas this gate archives nothing —
it only keeps an unproven draft on its node until a session uses it.

Why: the 2026-10-22 twelve-node audit (Family Wiki operating log, 2026-10-22 skill usage audit) found 448
distinct auto-generated skills on the fleet of which 17 had ever been invoked
through the Skill tool, and only 13 of 556 autosave installs were ever used on
the node that produced them — while every staged draft was being replicated to
11 nodes. Owner decision (ccc-node#2239 L1 follow-up): no fleet distribution
without usage evidence from the origin node.

Exactly one central node is separately enabled as publisher. Its collector
file contains canonical SSH aliases, one per line:

```bash
printf 'true\n' > ~/.claude/state/skill-promotion.publisher
printf '%s\n' dungae nosuk soonwook > ~/.claude/state/skill-promotion.collect-nodes
chmod 600 ~/.claude/state/skill-promotion.publisher \
  ~/.claude/state/skill-promotion.collect-nodes
python3 ~/.claude/hooks/ccc-skill-promotion.py collect --dry-run
```

The existing daily skill-autosave cron runs both local staging and collection.
On ordinary nodes `collect` reports `publisher_enabled=false` without GitHub or
SSH access. The central live collector authenticates with `gh`, checks that
`jinwon-int/fleet-skills` is `PRIVATE`, pulls at most a bounded number of
envelopes with batch SSH, and opens at most one draft PR by default
(`CCC_SKILL_PROMOTION_MAX_PRS_PER_RUN`, range 1–8). A public or internal target
fails before any remote export, clone, push, or PR operation.

Only unpinned, rollback-eligible schema-v2 skills with
`created_by=ccc-node`, an exact current ownership hash, safe owner-only paths,
and a bounded UTF-8 file tree are eligible. The envelope includes `SKILL.md` and
only `references/`, `scripts/`, and `templates/`; local provenance markers are
not published. A fresh scan rejects credential-shaped data, node-specific
paths/addresses/accounts, redaction markers, and Claude/Codex runtime coupling.
Runtime-coupled skills stay local for manual adaptation rather than being
misclassified as fleet-shared. The private approved snapshot is also checked
for normalized-name and description-similarity duplicates before a branch is
published.

The node snapshot/outbox and central publisher also require activation wording
in the description, using the same `description_trigger.py` gate as the local
installer. A legacy candidate without it fails with `description_trigger_missing`
before creating an outbox or GitHub branch. Promotion checks the intake's actual
`SKILL.md` before copying any approved files, so an old review cannot bypass this
requirement. Write a meaningful usage condition and rerun the candidate's normal
review path; automation does not invent trigger wording or rewrite signed source
content to make validation pass. The read-only exporter leaves rejected
legacy envelopes in place, reports up to 64 bounded name/code diagnostics, and
applies its export limit to eligible candidates so one blocked head cannot starve
later candidates from the same node. The collector reports those diagnostics in
a separate `blocked` list (`{source, name, code}`) of the collect result — not
in `errors` — so a deliberate skip does not turn the run `failed` (#2285). The
nightly sweep logs them on their own `promotion-collect-blocked count=N [...]`
line, and `ccc-doctor` warns while `last-collect.json` still lists any. Such an
envelope never drains by itself: fix its description through the normal review
path (which stages a new envelope), or move it out of that node's
`skill-promotion/outbox` into a dated `dropped-*` directory. Roll out the exporter change to source
nodes as well as the publisher: an older exporter can still return only its
blocked head, which the publisher reports but cannot look past remotely.

Each proposal writes exactly one candidate under
`intake/<node>/<provider>/<candidate-id>/` on a content-addressed branch. Raw
intake PRs are private and intentionally non-mergeable. An independent reviewer
must generalize and sanitize the candidate, then create a clean PR from current
private `main` under `approved/shared`, `approved/claude`, or `approved/codex`.
Automatic promotion copies a candidate only when the tree hash recomputed over
the fetched intake files equals the reviewed hash (`promote_tree_mismatch`
otherwise) and the `a2a/receipts` status on that same intake commit is
`success`. A gate that has not reported yet is listed under `receipt_waiting`
and retried on the next run; `receipt_gate_closed` and `receipt_gate_unreadable`
are errors for that candidate only (#3366).
No path automatically copies generated content into public ccc-node. If the
same branch and PR already exist, the next sweep reuses it and acknowledges the
local envelope. `CCC_AUTONOMY=dry-run` previews staging/collection and
`CCC_AUTONOMY=kill` stops both with the rest of the autosave sweep.

### Publisher config file (#2239)

The publisher's `CCC_SKILL_PROMOTION_*` knobs (`MAX_PRS_PER_RUN`,
`REVISE_DAILY_CAP`, `REVISE_ROUNDS`, `COLLECT_WINDOW`, `OUTBOX_STALE_HOURS`,
`DISPATCH_CI_WAIT_SEC`, `REMOTE_BROKERS`, `PROVIDERS`, …) can live in one
owner-only file instead of being baked into each cron line:

```bash
mkdir -p ~/.config/ccc-node
cat > ~/.config/ccc-node/skill-promotion.env <<'EOF'
# publisher knobs — KEY=value or export KEY=value, # comments, simple quotes
CCC_SKILL_PROMOTION_COLLECT_WINDOW=64
export CCC_SKILL_PROMOTION_REVISE_DAILY_CAP="4"
EOF
chmod 600 ~/.config/ccc-node/skill-promotion.env
python3 ~/.claude/hooks/ccc-skill-promotion.py status | jq '{config_file, effective}'
```

- **Precedence:** process env > file > built-in default. The file only fills
  knobs the environment leaves unset, so a value baked into a cron line or
  exported by the operator always wins. `CCC_SKILL_PROMOTION_ENV_FILE`
  overrides the path.
- **Whitelist:** only `CCC_SKILL_PROMOTION_*` keys are applied. Anything else
  (an edge secret in the wrong file, `HOME`, `CCC_STATE_DIR`) is counted in
  `config_file.ignored_keys` and dropped; the edge secret stays in
  `~/.a2a-broker-edge.env`.
- **0600:** the file must be a regular file owned by the current user with no
  group/other bits. Otherwise it is ignored — never fatal — and `status`
  reports `config_file.error` (`config_file_unsafe`, `config_file_too_large`,
  `config_file_not_utf8`).
- `status` shows `config_file` (path, present, error, applied/overridden key
  names, ignored count — never a value) and `effective` (the resolved knobs),
  so an interactive status and the scheduled runs cannot disagree silently.
- The nightly sweep sources the same file into its collect child before the
  edge env (owner-only check; the process env's own `CCC_SKILL_PROMOTION_*`
  values are restored afterwards), logs
  `promotion-env file=<path> present=yes|no …`, and `ccc-skill-autosave.sh
  status` lists it next to the `a2a edge env:` line. The 15-minute results
  collector below sources it the same way.

### Drop-recommendation sweep report (#1363)

When the auto-revision gate's reviser answers `outcome: drop_recommendation`,
the publisher records it in its ledger (`kind a2a-revise-result`, status
`drop-recommended`) and leaves the intake PR open. Drop execution is always a
human decision (#1357 open decision (b)); the `drop-report` subcommand is the
read-only periodic sweep over those records:

```bash
python3 ~/.claude/hooks/ccc-skill-promotion.py drop-report
# weekly, optionally with human-processed bookkeeping:
python3 ~/.claude/hooks/ccc-skill-promotion.py drop-report --ack <task-id>
```

Each pending item joins the drop record with its revise dispatch and carries
skill name, author node, provider, intake PR link, revise round,
`dropRecommendation.reason`, and the first recorded time. The summary reports
new items (recorded since the previous sweep), total pending items, pending
lineages, and per-node distribution. The report never deletes a ledger record,
comments, or touches a PR; GitHub automation is intentionally absent.
Two `0600` owner-only state files beside the ledger carry the bookkeeping under
the same safety invariants: `drop-report.acked.jsonl` (task ids a human marked
processed via `--ack`, repeatable and idempotent) and
`drop-report.sweeps.jsonl` (task ids prior sweeps already showed, so `new`
stays accurate). Both reads fail closed on unsafe state, the report stays
viewable under `CCC_AUTONOMY=kill`/`dry-run`, and a failed sweep recording only
degrades the `new` computation (reported as `sweep_recorded: false`). The
publisher node runs the report on a weekly cron (see the deployment record for
the installed schedule).

### Canonical intake review dispatcher/handler

The review lane's node-side runtime is canonical in this repo:
`scripts/a2a-intent-dispatcher.sh` (intent routing) and
`scripts/skills-intake-review-handler.sh` (rubric execution + verdict result
composition), deployed to each worker by
`scripts/install-a2a-review-handler.sh [--dest DIR]` with an automatic backup
of any previous copy. Since #2357 `ccc-self-update.sh` refreshes copies that
already exist when they drift from the checkout, and `ccc-doctor` reports the
drift as an `a2a-handlers` row. Historically these were hand-copied per node and forked;
two 2026-08 fleet bugs trace to that drift: a composer that omitted the
snake_case `head_sha` binding (the publisher discarded every verdict as
malformed) and a hardcoded `claude` invocation (review capacity died with one
provider's quota).

Node configuration lives in the worker env file the handler child inherits:

- `REVIEW_AGENT_BIN` / `REVIEW_AGENT_ARGS` — the reviewer executable and
  arguments (default `claude` / `-p --disallowed-tools *`); a node whose main
  bridge runs another agent pins its own, e.g. a grok node sets
  `REVIEW_AGENT_BIN=/opt/piri/pi-test.sh` and
  `REVIEW_AGENT_ARGS="-p --no-tools --model xai/grok-4.6"`. The tool lock is
  enforced, not just defaulted (#1460). An override must keep
  `--disallowed-tools *` / `--disallowedTools *` (or `=*`) or `--no-tools`,
  or use the `danso-review-agent.sh` wrapper. Otherwise, or with an
  allow-list or permission bypass, the handler exits 1 before the agent runs;
- `REVIEW_TIMEOUT_SEC` — reviewer wall clock (default 480);
  `REVIEW_KILL_GRACE_SEC` — SIGKILL grace after it (default 30). The reviewer
  runs as `timeout -k`, and a TERM/INT/HUP sent to the handler is forwarded
  to it;
- `INTAKE_REVIEW_HANDLER` / `DEFAULT_TASK_HANDLER` — dispatcher routing
  overrides (defaults resolve next to the installed dispatcher);
- reviewer identity resolves once from `WORKER_ID`, then `A2A_WORKER_ID`, then
  `hostname -s`, then `unknown`. The same value appears in the prompt
  bindings, `output.reviewer_node` and `validations[].nodeId`.

Input caps match the publisher: `skillFiles` at most 16 files, 64 KiB each,
256 KiB total. A packet over them fails (exit 1) before any reviewer run.
Raw reviewer output is capped at 1 MiB. The local pre-screen
(`prescreen.py`) skips a draft over the 256 KiB total as `skipped.oversize`
instead of sending it, so it never counts as a reviewer error.

The result contract binds `head_sha` (snake_case) to the dispatched head —
the publisher's `_verdict_from_task` discards unbound outputs as malformed by
design, so the snake_case keys are load-bearing; camelCase mirrors exist only
for older receipts tooling. Negative verdicts (`revise`/`reject`) currently
terminate the broker task as failed without a preserved result
(a2a-nexus#2016), so only approve verdicts reach the publisher until that gap
closes.

### Intake auto-drain (publisher opt-in)

By default `collect` still only opens draft intake PRs and records A2A
verdicts. Four owner-only `0600` flag files on the publisher, all default
OFF, drain the backlog without changing nodes that have not opted in:

```bash
# After an A2A `approve` + verified receipt, open one draft approved/* PR
# from current main (same as `ccc-skill-promotion.py promote`).
printf 'true\n' > ~/.claude/state/skill-promotion.auto-promote
# Mark-ready + squash-merge that PR when CI is green and the batch has no
# fleet-identity hits. Identity-hit batches stay draft for a human.
printf 'true\n' > ~/.claude/state/skill-promotion.auto-merge
# Close an intake PR whose candidate tree is already under approved/
# (hash equality only). Existing flag.
printf 'true\n' > ~/.claude/state/skill-promotion.autoclose
# Close an older OPEN intake PR when a newer tree for the same
# (node, name, provider) lineage has been published. Never closes `reject`.
printf 'true\n' > ~/.claude/state/skill-promotion.supersede-autoclose
chmod 600 ~/.claude/state/skill-promotion.auto-promote \
  ~/.claude/state/skill-promotion.auto-merge \
  ~/.claude/state/skill-promotion.autoclose \
  ~/.claude/state/skill-promotion.supersede-autoclose
```

Env equivalents: `CCC_SKILL_PROMOTION_AUTO_PROMOTE`,
`CCC_SKILL_PROMOTION_AUTO_MERGE`, `CCC_SKILL_PROMOTION_AUTOCLOSE`,
`CCC_SKILL_PROMOTION_SUPERSEDE_AUTOCLOSE`. A `reject` verdict remains an
owner decision and is never auto-closed.

**One open promote batch at a time (#2011).** `promote` (and auto-promote)
first checks the promote PRs it recorded in its ledger, confirming each with a
live `gh pr view`. A PR closed or merged by hand is recorded terminal and never
polled again. If an open promote PR already stages exactly the pending
candidate set (intake PR + reviewed tree, recorded as `candidates`; older rows
fall back to `staged_prs`), the run opens nothing and reports
`promote-pr-already-open` with that PR. A different set opens the new batch
first, then supersedes the older open batch:
- With `supersede-autoclose` on, it is closed only if it is still untouched
  generator output (draft, single commit).
- Otherwise — the flag is off, or a human edited it or marked it ready — it
  gets a pointer comment and stays open for the human, and auto-merge skips it.

If any open promote PR cannot be read, the run opens nothing
(`open-promote-pr-unreadable`). This stops the daily duplicate drafts
(fleet-skills #289/#298/#302/#310/#314 all staged the same 8 skills).

#### Auto-approval of mechanical promote PRs (#2239 L3, default OFF)

`auto-merge` alone cannot land a promote PR: fleet-skills `main` needs one
approving review, and `gh-pr-flow` reserves relay approvals for fresh per-call
user approval. L3 adds one narrow **standing approval** the owner turns on
explicitly — the same exception is written into the `gh-pr-flow` skill
(codex and claude copies), which stays the policy source:

```bash
# off (default/absent) | dry-run | true — owner-created, 0600
printf 'dry-run\n' > ~/.claude/state/skill-promotion.auto-approve
chmod 600 ~/.claude/state/skill-promotion.auto-approve
# true mode also needs the relay ssh alias (no default) — publisher config file:
#   CCC_SKILL_PROMOTION_APPROVE_SSH_TARGET=<relay-ssh-alias>
#   CCC_SKILL_PROMOTION_APPROVE_PROFILE=seoseo-ai     # default
#   CCC_SKILL_PROMOTION_APPROVE_CMD=<path>            # default: managed codex
#                                                     # gh-pr-flow approve-via-relay.sh
```

Env equivalent: `CCC_SKILL_PROMOTION_AUTO_APPROVE` (process env > config file >
flag file). `status` shows `auto_approve: {mode, cmd_present, profile,
ssh_target_set, blocker}` — presence only, never the target or path.

- **Scope:** only `promote/auto-*` PRs this publisher opened (ledger
  `a2a-promote-pr`) in the promotion repo, during the collect / results-only
  sweep with `auto-merge` on. Nothing else gains standing approval.
- **Reviewer:** with the mode not off, `promote` requests the profile's actor
  as reviewer at PR creation (the relay helper refuses non-requested
  reviewers); the sweep re-requests it if missing. Off keeps the `gh pr create`
  call unchanged.
- **Gates, on the exact head:** the head is the recorded `creation_head`
  (`head_not_generator_commit` otherwise, #3366), with one exception below;
  no creation-time identity hits — unless
  (#2394, owner decision 2026-10-20) the only change since the recorded
  `creation_head` is a linear, in-place edit of exactly the flagged lines of
  the flagged SKILL.md (same line numbers, no lines added or removed, no other
  file) and a rescan of the exact head finds no identity hit; that re-entry is
  recorded as an `a2a-promote-rescan` ledger row and still has to pass every
  gate below, and it merges only after an L3 approval of that head; checks green
  and `MERGEABLE`; the full `gh pr diff` touches only
  `approved/<audience>/<staged skill>/…` (binary, symlink, submodule or
  unparseable entries block); every added line in every file passes the intake
  scanner (credentials, home paths, IPv4, email, runtime coupling) and the
  fleet-identity scan; `approval.json` has the generator's exact shape and a
  reviewed tree; the head is unchanged across the diff read. A PR the sweep
  just marked ready waits one sweep (`autoapprove-deferred`).
- **Outcomes:** any failed gate → `needs-human-autoapprove-blocked` with reason
  codes (never values) and today's flow continues. `dry-run` →
  `would-approve-promote-pr` plus one ledger row `a2a-promote-autoapprove`
  `{pr, head_sha, mode: "dry-run", ts}` per head. `true` → runs
  `approve-via-relay.sh --review-profile P --repo R --pr N --expected-head HEAD
  --operator-approved --ssh-target T` with `CCC_EXPLICIT_USER_APPROVAL=1`,
  records `{mode: "approved", profile}`, then `gh pr merge --squash
  --match-head-commit HEAD` (the merge queue enqueues; `--delete-branch` is
  omitted because gh refuses it on a merge-queue branch and the repo deletes
  merged heads itself; never `--admin`) → `promote-pr-merge-requested`; the next
  sweep's live read records `MERGED`. Without an approval of its own (`off` or
  `dry-run`) the sweep does not call `gh pr merge` on a PR whose
  `mergeStateStatus` is `BLOCKED` (branch protection still wants a review) →
  `waiting-review`; on a repo that allows auto-merge gh would otherwise enable
  auto-merge and exit 0, which the sweep once recorded as `MERGED` and then
  opened a duplicate batch every tick (fleet-skills #435–#456, #2264). After any
  merge call the sweep re-reads `state,autoMergeRequest` live and records
  `MERGED` only when GitHub says so; an OPEN result is
  `promote-pr-auto-merge-enabled` / `promote-pr-merge-pending` (row stays OPEN),
  an unreadable one `promote-pr-merge-unverified`. Not configured →
  `approve-not-configured` (`approve_cmd_missing`, `approve_ssh_target_unset`).
  Relay failure → `approve-failed` with an exit code, a ledger row, and today's
  merge attempt; at most 3 failed attempts per head.
- **Owner notice:** a first-time approval (or dry-run would-approve) writes one
  push-spool line `SkillPromoteAutoApprove` with counts and PR numbers only —
  from the promoter itself, so the 15-minute results cron reports too.
  `CCC_SKILL_AUTOSAVE_NOTIFY=0` silences it.
- **Revoke:** delete the flag file (or write `off`); the next sweep is back to
  the pre-L3 flow. No restart.

#### CI-red intake PRs: one skip row, last in line, closed when stale (#2656)

A review round is dispatched only on a green `skills` check. Before #2656 a
red head belonged to no sweep: `_sweep_missing_dispatch` retried it every
15-minute cycle (one `a2a-dispatch-skipped` row each time — 1,098 rows for
three PRs in nine days), it held the oldest-first redispatch slots, nobody
was told, and arbitration skips never-reviewed heads.

- **Classify:** a `dispatch_ci_not_green` skip now names `pr`, `head_sha` and
  `ci` — `failure` (the check completed with any non-success conclusion) or
  `pending` (queued, running, missing, unreadable).
- **Record once:** the same `(pr, head_sha, ci)` is written once; other skip
  codes are still recorded on every attempt.
- **Tell once:** the first `ci=failure` row sends one push-spool line
  `SkillIntakeCiRed` (PR number, node/name; `CCC_SKILL_AUTOSAVE_NOTIFY=0`
  silences it).
- **Last in line:** `_missing_dispatch_prs` sorts known-red heads after every
  other owed PR; they stay eligible, so a re-run that turns green dispatches.
- **Close when stale:** `_sweep_ci_red_intakes` (first in `_collect_drain`)
  closes an open intake PR whose head has a `ci=failure` row older than
  `CCC_SKILL_PROMOTION_CI_RED_CLOSE_DAYS` (default `3`, `0` = off, max 90),
  after re-reading the check once more. It writes
  `a2a-intake-ci-red-closed` (`lifecycle=archived:ci-not-green`) plus the
  `a2a-intake-state` CLOSED row. Age counts from the first `failure` row,
  never from a pending timeout; rows written before #2656 (no `head_sha`) do
  not count. A reviewed head, a changed head, or a head this sweep already
  closed once (the owner may reopen it) is left alone.
- Validation failures such as `secret_possible-token` are never ignored or
  bypassed — the close only ends the wait; a fixed candidate gets a new tree
  and a new intake PR.

#### A2A arbitration of unsettled intake lineages (#2435 S2, default OFF)

Owner decision 2026-10-21: the intake loop's "human judgment" end states are
replaced by one independent A2A arbitration round per skill lineage. Public
graduation to ccc-node (P10) stays an owner decision.

```bash
# off (default/absent) | dry-run | true — owner-created, 0600
printf 'dry-run\n' > ~/.claude/state/skill-promotion.arbitration
chmod 600 ~/.claude/state/skill-promotion.arbitration
# or CCC_SKILL_PROMOTION_ARBITRATION=off|dry-run|true in the publisher config file
```

- **Where:** `_sweep_arbitration` in the collect drain (nightly and the
  15-minute results-only cycle), after the promoted/superseded sweeps.
- **Triggers** (re-derived from the ledger every cycle for every open intake
  PR, so pre-existing backlog is handled the same way; nothing fires while a
  review or revise round for the head is still running):
  `reject` (latest verdict) · `round_limit` (the revise round-limit handoff
  comment) · `drop_recommended` · `revise_failed` (revise result
  failed/invalid/broker-mismatch, and since #2657 publish-failed — the revised
  tree was refused on republish, e.g. `description_trigger_missing` — or
  unchanged) · `review_failed` (malformed verdict after
  the #2435 S1 infrastructure retry) · `revise_stuck` (a revise verdict whose
  revision went nowhere for 24 h).
- **Arbitration round:** a normal skills-intake review dispatch to a reviewer
  that excludes the author and every node that reviewed or revised the
  lineage, with a publisher-authored appendix (metadata-only lineage history:
  dates, nodes, verdicts, status codes — never candidate or finding text)
  appended to the worker procedure. Recorded as `a2a-arbitration` (request)
  and an `a2a-dispatch` row with `arbitration: true`.
- **Applied mechanically:** `approve` → the normal promote path; `revise` →
  one final revise round beyond the round limit (`a2a-revise-dispatch final:
  true`, any trusted substitute may take it), then the next review decides;
  `reject`, an arbitration round with no verdict, or an undeliverable final
  round → the intake PR is closed (`a2a-arbitration-closed`, lifecycle
  `archived:arbiter-closed` / `archived:arbiter-unavailable`).
- **Bounded:** one arbitration per lineage; a lineage unsettled again after it
  closes as `post-arbitration-<trigger>`. A request that cannot be dispatched
  for 48 h closes as `arbiter-unavailable`. At most 4 arbitration dispatches
  per cycle.
- **Reversible:** closing never deletes anything; the owner reopens the PR to
  send it back through the normal review loop.
- **dry-run** records nothing and reports `would-arbitrate`,
  `would-close-after-arbitration` and `would-close-arbiter-unavailable` in the
  collect output.

#### Fleet-identity generalization instead of a human draft (#2435 S4)

Rides the same switch, at `true` only (and only with dispatch on). Before S4 a
single approved candidate whose `SKILL.md` named a fleet node or product
(`_promote_identity_hits`) turned the whole promote batch into a
`needs-human-identity` draft.

- **Hold:** `promote` un-stages such a candidate and records an
  `a2a-identity-hold` row (intake PR, tree, line/kind/match of each hit). The
  rest of the batch is staged without it; a held candidate takes no batch slot,
  and an open batch that still carries hits is never reused (it is superseded
  by the clean one).
- **Generalize:** `_sweep_identity_holds` (every collect) dispatches one
  revise round flagged `identity` to the author (or a trusted substitute), with
  one blocking finding per hit line. It is outside the round limit and the
  final round, once per lineage, and is not an arbitration trigger. A
  republished tree returns as a fresh intake PR — re-gated, re-reviewed and
  re-scanned at the next promote.
- **Infrastructure failures are not a verdict:** a generalization round that
  dies on the reviser node (auth, balance, session/usage limit, timeout) is
  consumed as `infra_failed` and re-dispatched once elsewhere, as S1 does for
  every revise round; it never counts as a close reason.
- **Close:** the round ending in anything but `republished`, a hit surviving
  the lineage's round, or no round dispatchable for 48 h closes the intake PR
  (`a2a-arbitration-closed`, lifecycle `archived:identity-unresolved`). At
  most 4 identity dispatches per cycle.
- **Owner reopen (#2476):** the close comment promises that reopening returns
  the PR to the loop, so once `collect` records the PR OPEN again after the
  close, the sweep grants exactly one more generalization round — rounds
  before the reopen are spent, the dispatch gate sees only rounds after it
  (`lineage_from`), and the new round's outcome settles the hold the same way
  (a second failure closes it again; a second reopen grants one more). A PR
  closed by arbitration and not seen open again is left alone.

#### Effect-validation (replay) gate — slice 1 (#2463, default OFF)

External skill-evolution systems keep a validation gate: a change is kept only
when a replayed task scores at least as well with the skill as without it.
Slice 1 adds the plumbing without changing promotion:

- **Switch:** `~/.claude/state/skill-promotion.replay-gate` (`off` |
  `dry-run` | `true`, owner flag file, 0600) or
  `CCC_SKILL_PROMOTION_REPLAY_GATE`; a typo fails the run (`replay_gate_invalid`).
  `status` reports it as `effective.replay_gate_mode`.
- **Eligibility:** every published intake row records `replay_eligibility`
  (`script-bearing` = the tree has `scripts/`, `tests/` or `*.test.sh`;
  `narrative` otherwise).
- **Plans:** with the switch on, `_sweep_replay_plans` (every collect) writes
  one `a2a-replay-plan` row per approved, unpromoted tree (`planned` for
  script-bearing, `skipped-narrative` otherwise); `true` adds
  `replay_worker_not_deployed` until the worker intent ships. The promote body
  gains a "effect-validation gate" section listing each staged candidate's
  eligibility. Nothing is dispatched and nothing is held.
- **Spec:** a2a-nexus `docs/skills-intake-replay.md`
  (`skills.skill-intake-replay.v1`); slice 2 adds the author-node replay
  handler and the independent judge lane, slice 3 enforces the gate.

### Installing approved private skills

Setup installs the consumer beside the autosave hooks, but does not run it.
After an `approved/*` PR has passed independent review and merged, choose its
exact 40-character commit SHA and preview the node-local transaction:

```bash
SYNC=~/.claude/hooks/ccc-fleet-skills-sync.py
python3 "$SYNC" plan --ref <exact-commit-sha>
python3 "$SYNC" apply --ref <exact-commit-sha>
```

The consumer authenticates read-only, rechecks that `jinwon-int/fleet-skills`
is private, checks out exactly that commit, and independently validates the
approved tree without executing repository-provided code. `shared` installs to
every root the node consumes (claude, codex, plus piri/danso when their roots
resolve); provider-specific audiences install only to that target. The danso
root follows the #1659 env contract — `CCC_FLEET_SKILLS_DANSO_DIR` >
`DANSO_SKILLS_DIR` > `$CCC_DANSO_STATE_DIR/home/.pi/agent/skills` — and joins
the plan only when the bridge-created `<state>/home` exists; apply creates the
chain below it with 0700 modes and never creates `<state>/home` itself
(#1664).
Floating `main`/tags, symlinks, body limits, scanner failures, duplicate names,
invalid approvals, and existing user-owned targets fail closed before any
installation. Managed updates use an atomic replacement with retained local
backup and exact-commit marker. Automatic pruning is intentionally absent.

Applying or changing a fleet pin is a foreground rollout action. The intake
cron never installs a candidate or advances an approved commit on its own.

## Autonomous mutation ownership contract (#750)

This contract establishes who a background curator may modify. The #751
incremental engine above consumes this classification and exact-target
contract. Foreground user-approved installs and the transactional
`ccc_codex_skills.py` setup/self-update path remain separate authority domains
and do not bypass this autonomous write gate.

The classifier uses this fail-closed precedence:

1. unsafe/unreadable path or metadata → `unknown/unreadable`;
2. a valid `.ccc-node-managed.json` → `managed/bundled` (wins over an
   autosave marker; a dual-marker conflict is reported and remains read-only);
3. valid current or legacy `.autosave-meta.json` → `autosave-managed`;
4. a verifiable repository/external marker → `external/repo-installed`;
5. a normal readable skill with no autonomous provenance → `user-owned`;
6. the separate pin control overlays any otherwise valid local class as
   `pinned`.

Only `autosave-managed` and unpinned is eligible for an autonomous write
proposal. Every other row is read-only to autonomous work:

| Base ownership | Unpinned autonomous write | Pinned autonomous write | Authority that may change it |
|---|---:|---:|---|
| `autosave-managed` | exact-read guard required | denied | future autosave curator / explicit owner control |
| `user-owned` | denied | denied | foreground owner; `adopt` may transfer control |
| `managed/bundled` | denied | denied | setup/self-update only |
| `external/repo-installed` | denied | denied | its external installer/foreground owner |
| `unknown/unreadable` | denied | denied | repair provenance/path first |

Operator controls are provider-scoped and return JSON with no skill body or
secret. State lives under `~/.claude/state/` in an owner-only directory:
`skill-autosave-control.json` is the pin overlay and
`skill-autosave-ownership.jsonl` is a `0600` body-free audit ledger.
Every owner-state mutation first fsyncs a `prepared` transaction row before
publishing its marker, control file, or receipt, then records a terminal row.
The prepared row is durable evidence even if a later terminal append is
interrupted, so published ownership state is never created without an audit
record.

```bash
AUTO=~/.claude/hooks/skill-review/autoinstall.sh

$AUTO ownership-status                 # all skills
$AUTO ownership-status <name>          # one skill
$AUTO list-unmanaged
$AUTO adopt <name> --dry-run
$AUTO adopt <name>
$AUTO pin <name> --dry-run
$AUTO pin <name>
$AUTO unpin <name>
```

`adopt` accepts exactly one safe, owner-held, provider-root-local user skill.
It refuses traversal, symlinks, hardlinks, managed/external markers, corrupt
metadata, and unsafe roots. Adoption writes `.autosave-meta.json` v2 with
`created_by=operator-adopt` and `rollback_eligible=false`; rollback can never
archive an adopted user skill. Pin is a separate overlay, so unpin restores
the original ownership rather than guessing it. Dry-run performs the same
classification but does not create state, metadata, receipts, or ledger rows.

### Provenance and legacy migration

New autosave markers have `schema_version=2`,
`manager=ccc-node-skill-autosave`, provider/name/opaque target identity,
`created_by` (`ccc-node` or `operator-adopt`), `skill_sha256`,
`provenance_revision`, `rollback_eligible`, and a timestamp. They are regular,
single-link, owner-held `0600` files. The marker contains no skill body.

Migration is conservative and does not rewrite existing files during status:

- a legacy `installed_by=autosave` marker is recognized as revision `0` only
  when it has no `schema_version`, and its name/path shape and recorded
  SHA-256 match the current `SKILL.md`;
- legacy revision `0` remains visible for migration, but destructive rollback
  requires an explicit v2 `created_by=ccc-node` and
  `rollback_eligible=true` marker;
- unknown/future `schema_version` values never downgrade to the legacy parser;
- legacy SHA drift, corrupt metadata, unsafe permissions, or unreadable files
  become `unknown/unreadable`, never an inferred owner;
- a missing autosave marker on an otherwise safe local skill means
  `user-owned`, not autosave-managed;
- repository/external ownership is classified only from verifiable signals;
  it is never guessed from a name;
- valid bundled provenance remains setup/self-update-owned even if an autosave
  marker is also present.

### Exact read-before-write receipt

The future curator must read every exact file it proposes to change through
the deployed ownership tool. The read returns the content to that review
attempt and stores a short-lived owner-only receipt; only the audit metadata is
body-free:

```bash
OWN=~/.claude/hooks/skill-review/ownership.py

python3 "$OWN" read-target <skill> SKILL.md \
  --attempt-id <review-attempt-id> --operation patch > read.json

python3 "$OWN" guard-proposal --proposal proposal.json
```

`proposal.json` has schema version `1` and copies the receipt's `attempt_id`,
`receipt_id`, operation (`patch`, `edit`, or `write_file`), provider, name,
opaque target id, exact root-relative target, expected SHA-256, and expected
provenance revision/hash. The guard reopens the target no-follow from the
validated skill root and compares file device/inode/size/mtime, content hash,
ownership, pin state, and provenance. Mismatch, expiry, cross-attempt or
cross-operation use, path drift, and replay are denied. Every receipt is
single-use and is consumed on an authorization decision or checked denial.
The successful response is a validation result for the exact proposal, not a
reusable capability. The #751 apply path performs equivalent exact target and
provenance validation again under the mutation lock; it never treats a prior
read or inventory snapshot as write authority.

## Usage telemetry and deterministic lifecycle curator (#752)

`skill-review/curator.py` adds a Hermes-style lifecycle on top of the #750
ownership contract. It manages **only `autosave-managed` skills** — provenance
is declared by the marker contract, never inferred. Everything else
(user-owned, managed/bundled, external/repo-installed, unknown) is observed
for telemetry but can never be transitioned.

**Telemetry (body-free).** `~/.claude/state/skill-autosave-usage.json`
(0600) records per-skill `view_count`, `use_count`, `patch_count`,
`last_*_at` timestamps, lifecycle `state` and `archived_at` — counters and
ISO timestamps only, never content. Sources: a `PostToolUse(Skill)` hook
(`curator-bump.sh`, fail-open — a non-blocking lock degrades the bump instead
of ever stalling a foreground skill call), plus patch/install events
recomputed from the ownership ledger. Pin state stays authoritative in
`skill-autosave-control.json`; reports merge it live. Lifecycle mutations
fail closed when telemetry or provenance is unreadable, and every mutating
command loads the usage store inside the mutation lock so a concurrent bump
can never be silently overwritten.

**Default: two-stage, mark-only (#2011, owner decision #1739).** Unless
`CCC_SKILL_CURATOR_ARCHIVE_ENABLED=true` is set explicitly, `run` never moves
or deletes anything:

1. **Candidate marking** — a skill idle past the stale window (30 d) is marked
   `stale` and stamped `stale_marked_at`. It stays live; `stale` is an
   observation list, nothing more.
2. **Recheck** — a stale skill that is *still* idle once a full recheck window
   (`CCC_SKILL_CURATOR_RECHECK_AFTER_DAYS`, 30 d; effective 60 d total) has
   passed since it was marked is reported as `archive-candidate`
   (`counts.archive_candidates`, and `report` → `lifecycle_candidates[]` with
   `stage: observe|archive-candidate`). This is report-only.

**"Idle" = no use in either usage ledger (owner decision #1739, 2026-09-29).**
The Skill-tool store above cannot see the Read path — how bridge-resolved and
file-invoked skills actually load — so the stale judgement takes the UNION of
`skill-autosave-usage.json` and `state/skill-usage/usage.jsonl` (the
`skill-usage-log.sh` Read|Skill|Bash ledger (Bash = a reader of one `SKILL.md`, #2748), also fed by the Piri extension, [Codex read capture](codex-skill-telemetry.md) and [Danso read capture](danso-skill-telemetry.md); lines
now carry a `runtime` field). A skill with a row in either within the window
stays active, and a fresh `usage.jsonl` row reactivates a stale one. Rows older
than the skill's `created_at` are ignored (an earlier same-name skill).
Fail-safe: a missing `usage.jsonl` falls back to the Skill-tool store; when
neither ledger has recorded any use at all (`usage-ledger-missing`) or
`usage.jsonl` exists but is unsafe/unreadable (`usage-ledger-unreadable`), no
skill is marked stale, promoted, or archived that run. Corrupt or partial
`usage.jsonl` lines are skipped; only the newest 8 MiB is read. `run` and
`report` expose the result as `usage_ledgers: {usage_jsonl, evidence}`.

Fresh activity at any point reactivates the skill and clears the mark. A
record that was already `stale` before the stamp existed restarts its recheck
window (`recheck-window-start`) rather than jumping straight to a candidate.
The archive move itself stays an operator action through the #1739 flow —
PR-first + owner approval — using `curator.py archive <name>` (restorable, never
a delete). Turning on automatic archive (`CCC_SKILL_CURATOR_ARCHIVE_ENABLED=true`)
is a separate rollout decision and should wait for #1648's retirement
preconditions (≥30 days of post-deploy usage data from >3 measured nodes);
with it on, the legacy lifecycle below applies (`archive_after_days`).

**Deterministic lifecycle (archive opt-in).** States are `active → stale → archived` with
reactivation on fresh activity; the anchor is the latest activity timestamp
or the first-sight seed time (never epoch — a newly seen skill gets a full
fresh window). `stale` is display-only; `archived` is an atomic same-filesystem
move into the owner-only `~/.claude/state/skill-autosave-archive/` (the run
fails closed on a cross-device archive root). There is **no permanent delete**
anywhere: every archived skill restores with `restore`, and a restored skill
keeps its old anchor, so pin it if it must stay live. Pinned, non-autosave
provenance, and never-used skills younger than the stale window are always
protected. The first `--auto` run only seeds the interval timer; `--auto`
also skips while any skill activity is newer than `min_idle_hours` (a session
may be live). Every mutation is a prepared→terminal transaction in the
ownership ledger, and a crash mid-move is reconciled on the next locked
command (`prepared` rows are finished `archived`/`restored`/`aborted` or
fail closed as `conflict`).

**Backup / rollback.** A mutating `run` first snapshots every autosave-managed
skill plus usage/control metadata into
`~/.claude/state/skill-autosave-curator-backups/<utc-id>/` (owner-only,
body-free manifest); a systemic backup failure aborts the run. A single
unsafe skill (symlink members, oversized file) is **quarantined** instead:
excluded from the snapshot, never transitioned that run, and reported in the
run's `quarantined` list — repair the member and the next run proceeds.
Retention keeps the newest `backup_keep` snapshots (default 5) — pruning
never touches them. `rollback [--id]` restores a snapshot (usage/control
metadata, skills archived since the backup move back, drifted live content is
restored after staging) and takes a safety snapshot of the current state
first, so a rollback is itself undoable. A rollback that fails mid-plan is
recorded `conflict` with the applied count (never a silent "aborted"), and a
crash-interrupted rollback recovers to `conflict` on the next locked command.
The curator backup is lifecycle insurance and is **separate
from the install rollback ledger** (`autoinstall.sh rollback` reverts a single
install; `curator.py rollback` restores a whole pre-run snapshot — they share
no state and never move each other's files).

**LLM consolidation is not implemented.** The curator never calls a provider;
setting `CCC_SKILL_CURATOR_CONSOLIDATE=true` makes `run` fail closed
(`consolidation_not_implemented`) so a future phase-3 cannot activate by
accident.

```bash
CUR=~/.claude/hooks/skill-review/curator.py
python3 "$CUR" status [name]     # per-skill classification + telemetry (JSON)
python3 "$CUR" report            # aggregate owner-only report
python3 "$CUR" run --dry-run     # preview transitions, writes nothing
python3 "$CUR" run               # operator-explicit transitions (backs up first)
python3 "$CUR" pin <name>        # protect (delegates to the ownership contract)
python3 "$CUR" archive <name> / restore <name>
python3 "$CUR" list-archived
python3 "$CUR" backup --reason manual / list-backups / rollback [--id <id>]
```

**Sweep integration is on by default, mark-only (#2011).** The daily sweep
runs `curator.py run --auto` unless `CCC_SKILL_CURATOR_ENABLED=false` (before
#2011 it was default off). Because automatic archive stays off unless
`CCC_SKILL_CURATOR_ARCHIVE_ENABLED=true`, the default sweep only marks and
reports candidates; `ccc-skill-autosave.sh status` shows
`curator: enabled, archive moves off|ENABLED`. Under autonomy `dry-run` the
sweep passes `--dry-run`; under `kill` the sweep never starts. The sweep log
keeps a name-free `curator {…}` line (top-level keys only; arrays reduced to
their length) plus a fixed `curator-counts ok= changed= [skipped=|code=]
checked= seeded= protected= marked_stale= kept= archive_candidates= archived=
reactivated= [quarantined=] [evidence=]` line; the full result, with skill
names, is on the node only in `skill-autosave-curator-last.json` (0600, #3226).
Tuning (env):
`CCC_SKILL_CURATOR_ENABLED` (true), `CCC_SKILL_CURATOR_ARCHIVE_ENABLED` (false),
`CCC_SKILL_CURATOR_STALE_AFTER_DAYS` (30), `CCC_SKILL_CURATOR_RECHECK_AFTER_DAYS`
(30), `CCC_SKILL_CURATOR_ARCHIVE_AFTER_DAYS` (90, archive opt-in only),
`CCC_SKILL_CURATOR_MIN_IDLE_HOURS` (2), `CCC_SKILL_CURATOR_INTERVAL_HOURS`
(24), `CCC_SKILL_CURATOR_BACKUP_KEEP` (5), `CCC_SKILL_CURATOR_NOW` (test-only
clock pin, UTC). Codex nodes share the same contract (`CCC_SKILL_PROVIDER=codex`);
only the `PostToolUse` bump is Claude-only, so Codex telemetry is ledger-derived
(patch/install events) — the lifecycle math is identical.

## Migration & rollback (Claude ↔ Codex)

Skills are **not** mirrored across providers automatically — the install target
is chosen from the active provider, never both. To move an autosave-installed
skill between providers, roll it back on the source and let the target node
re-draft/install it, or copy the `SKILL.md` by hand (Codex reads the same
frontmatter/dir layout). Rollback is provider-scoped and marker-driven, so it
works identically on either surface and always refuses hand-authored, adopted,
pinned, legacy, or invalid-provenance skills. Eligibility validation and the
archive rename run under the same ownership lock:

```bash
# Codex node (CCC_SKILL_PROVIDER=codex): operates on ${CODEX_HOME}/skills
CCC_SKILL_PROVIDER=codex ~/.claude/hooks/skill-review/autoinstall.sh list
CCC_SKILL_PROVIDER=codex ~/.claude/hooks/skill-review/autoinstall.sh rollback <name>
CCC_SKILL_PROVIDER=codex ~/.claude/hooks/skill-review/autoinstall.sh rollback --all
```

A Claude-authored skill that hard-codes Claude-only couplings is rejected by the
Codex-compat gate on a Codex node (`codex-incompat`) rather than installed —
rework it to be provider-neutral before it can autosave there.

## Operations

```bash
~/.claude/hooks/ccc-skill-autosave.sh status   # mode (+ auto advisory), curator, pending count, ledger, log tail
~/.claude/hooks/ccc-skill-autosave.sh set-mode review  # explicit, idempotent mode migration (#2011)
touch ~/.claude/state/skill-autosave.disabled  # off-switch (sweep)
touch ~/.claude/state/skill-review.disabled    # off-switch (drafting pipeline)
```

Tuning (env): `CCC_SKILL_AUTOSAVE_MAX_SESSIONS` (default 3 transcripts/run
**per drafting branch** — each drafting run is an LLM call; claude, codex, piri
and danso each keep their own counter, so a node with N enabled branches can
draft up to N×3 per run, #1824), `CCC_SKILL_AUTOSAVE_TOTAL_MAX_SESSIONS`
(default 3 since #1647 — the sum over all branches stops at this value;
branches run claude → codex → piri → danso, so on a busy node an earlier
branch can use the whole budget, and a capped branch logs `<branch>
budget-stop reason=total-max-sessions`. An explicit value always wins; an
explicit `0` is the opt-out = no cross-branch cap, the pre-#1647 behavior;
an empty or malformed value falls back to the default 3, never to no cap. The
sweep summary always reports `total_drafted=`, `total_max_sessions=` and
`total_max_source=default|env|default-invalid`, and `status` prints a
`drafting budget:` line. Bake a node-specific value into the cron entry with
`install-skill-autosave-cron.sh --total-max-sessions N`), `CCC_SKILL_AUTOSAVE_WINDOW_DAYS` (2),
`CCC_SKILL_AUTOSAVE_REGROWTH_BYTES` (16384 — a long-lived bridge transcript is
re-reviewed only after growing this much), `CCC_SKILL_AUTOSAVE_NOTIFY` (1),
`CCC_SKILL_AUTOSAVE_SETTLE_SECONDS` (90), `CCC_SKILL_AUTOSAVE_MODE`
(approve|review|auto, default approve = review), `CCC_SKILL_AUTOSAVE_DAILY_CAP` (3 — auto-mode
installs per UTC day), `CCC_SKILL_PROVIDER` (claude|codex|piri, default
auto-detect — selects the install surface), `CODEX_SKILLS_DIR` (Codex install
target override, default `${CODEX_HOME:-~/.codex}/skills`),
`CCC_CODEX_SKILL_COLLECTOR` (Codex-only candidate collection, default true),
`CCC_CODEX_SKILL_COLLECTOR_MAX_JOBS_PER_SWEEP` (default 1, range 1–10).

Budget accounting (#1932): `MAX_SESSIONS` counts only transcripts that were
actually dispatched to the drafting pipeline. The sweep asks `skill-review.sh`
for a distinct exit code (`CCC_SKILL_REVIEW_SKIP_RC`; hooks keep exit 0) when it
skips a transcript as not reviewable (fewer than `CCC_SKILL_REVIEW_MIN_TURNS`
turns). Such transcripts — typically one-turn `claude -p` batch output such as
memory-QA calls or the drafting call itself, which are always the newest files
— are ledgered (so they are not revisited until they grow) and logged as
`review skipped … reason=not-reviewable (no budget used)`, and the sweep
summary reports them as `skipped_unreviewable=N`. `status` prints
`last drafting review:` (mtime of `skill-review-last.json`, written only after
a real drafting LLM call): a stale value while sweeps keep logging `review ok`
means drafting is silently stalled.

Neutral drafting LLM (#1654): `extract.sh` normally drafts through
`claude -p --model haiku`. On nodes without the claude CLI (piri/codex lanes,
non-Anthropic gateways), set `CCC_SKILL_REVIEW_LLM_CMD` to a shell-quoted
command (the same variable the promotion autorepair path reads): extract
shlex-splits it, feeds the prompt on stdin, and reads the strict-JSON response
on stdout. One retry with a strict-JSON reminder follows a malformed response;
the zai fallback below still applies when its env file exists. Unset keeps the
historical claude-only flow byte-identical. The drafting prompt is
runtime-neutral: it labels the category with the active provider and forbids
`claude -p` / `~/.claude/` / `CLAUDE_*`-style couplings in draft bodies so
drafts can pass the non-Claude compatibility screens.

Zai fallback (node-local opt-in): when the haiku path yields no valid JSON,
`claude/hooks/skill-review/extract.sh` retries once against a zai GLM model
(default `glm-5.3-flash`) over the zai Anthropic-compatible endpoint via a
direct `curl` — independent of the claude CLI binary, so a broken or
quota-dead CLI cannot take the fallback down with it. The fallback activates
only when `~/.claude/state/skill-review.zai.env` (regular file, mode 0600,
symlinks rejected) defines `CCC_ZAI_BASE_URL`, `CCC_ZAI_API_KEY`, and
`CCC_ZAI_MODEL`; without that file the pipeline is unchanged.
`CCC_SKILL_REVIEW_ZAI_ENV=off` disables the fallback outright, and the var
also accepts an alternate env-file path. The bearer token is passed to curl
via config-on-stdin (never argv/process list) and no credential value is
logged.

## Dual-broker review dispatch (#2024)

The intake review lane and its R2 revision round are broker-routed:

- **Primary broker** — `CCC_SKILL_PROMOTION_BROKER_URL` (default
  `http://127.0.0.1:8787`) with `A2A_EDGE_SECRET` from the local environment.
  Reviewers are keyring workers minus the author, intersected with the
  broker's online workers. One is then drawn **uniformly at random** from
  that eligible set. Selection used to take the lexicographically first
  candidate, which pinned every round on a single node — on 2026-09-09 that
  node (`bangtong`) had no `REVIEW_AGENT_BIN`, so the handler's default
  `claude` agent hit its kimi gateway, every verdict died as
  `unrecognized_model`, and the intake lane stalled for four days while the
  other keyring workers were never dispatched to. Random draw spreads the
  load and removes the single point of failure. Set
  `CCC_SKILL_PROMOTION_REVIEWER_PIN=<node>` to force one reviewer (useful to
  reproduce a dispatch or to pin a round to a known-good node during an
  incident); the pin is ignored unless the node is already eligible, so it
  cannot bypass author disqualification or the online/keyring intersection.
- **Remote brokers** — optional registry in
  `CCC_SKILL_PROMOTION_REMOTE_BROKERS` (JSON array). Each entry:
  `{"name", "ssh_host", "broker_url", "nexus_dir", "secret_cmd"}` where
  `nexus_dir` is the dispatcher checkout on that host and `secret_cmd` is a
  remote shell command that prints that broker's edge secret. The secret is
  evaluated only on the remote host — dispatch and polling run over SSH
  there, and the value never transits the publisher node.

Review dispatch prefers the primary broker and falls through to the remote
brokers when no eligible reviewer is online there (e.g. a whole-broker outage
or an exhausted reviewer pool). The R2 revision round is dispatched to the
broker where the AUTHOR node is online, so an author homed on the secondary
broker receives its revision task there; when the author is online on no
configured broker the round is skipped with `revise_author_offline` as before.

Verdict and revision-result polling route through the broker recorded on each
ledger row (`"broker": "primary" | <name>`); rows written before #2024
continue to poll the primary broker. Every recorded verdict still lands in
the promotion ledger, so a broker outage delays consumption but loses nothing.

Receipt publication is tracked separately from verdict consumption. A failed
GitHub comment remains pending and is retried on later collections, including
older consumed verdicts whose receipt was never published. Retries have their
own bounded window, rotate failures behind untried tasks, and never dispatch
the revision round again. A retry reads existing PR comments first and matches
the full signed receipt, preventing a duplicate when GitHub accepted a comment
but its response was lost. A failed comment read leaves delivery pending.
Terminal results without signed provenance are recorded as unavailable; they
cannot satisfy the receipt gate. Dry-run reports retries without network calls
or ledger writes.

The rotation tools carry the same dual-broker discipline:

- `scripts/a2a-rescreen-rotation.py` — `probe` also queries each registry
  broker over SSH (secret sourced remotely, never transiting the planner
  node) and tags every worker with its home broker; `plan` carries the
  broker through to each assignment (multi-broker duplicates collapse to
  one reviewer, primary preferred); `manifests --dispatch` builds each
  manifest for the assignment's broker and dispatches remote reviewers via
  the publisher's `_remote_dispatch_round` path. Successful dispatches
  append an `a2a-dispatch` ledger row with the broker recorded, so the
  nightly `collect` consumes rescreen verdicts on the right broker.
- `scripts/rescreen-rotation.py` — the pool already spans primary + registry
  brokers; successful dispatches now append the same `a2a-dispatch` ledger
  row (`"broker"` field, `"rescreen": true`), closing the gap where a
  rescreen verdict landed on the broker but was never collected.

### Rescreen rotation — standard procedure (#2028)

Re-review rounds (e.g. after a reviewer-pool outage or a rubric revision) are
generated by `scripts/rescreen-rotation.py`, never by hand-written rotation
scripts:

```
python3 scripts/rescreen-rotation.py --cases CASES.json [--names a,b] \
  [--dry-run] [--output OUT.json] [--exclude-hours 6]
```

- The reviewer pool is **live broker state**: keyring workers ∩ online
  workers per broker (primary first, then the #2024 remote brokers), minus
  the author node. No hand-maintained healthy lists.
- Nodes with a `task.failed` audit event inside `--exclude-hours` are skipped
  automatically and the exclusion (node, broker, failure count) is recorded
  in the results JSON.
- Assignments are **deterministic** and provider-diverse: the pool rotates
  through provider groups (from `implementationCapability` on the broker
  projection; nodes without it report `unknown`) starting at the case
  ordinal, so identical state produces identical distribution.
- `--dry-run` (or `RESCREEN_DRYRUN=1`) builds the rotation without
  dispatching. Every result entry records the reviewer, broker, provider,
  model tier, rotation reason, and any skipped nodes — the assignment
  rationale is auditable, matching #2027 provenance.

### Dispatcher payload lifetime (#1524)

The intent dispatcher validates JSON and opens a read descriptor before removing
its disposable payload path. It then execs the selected handler with the
original bytes on stdin and closes the extra descriptor. Successful dispatch,
handler failure and handler signals therefore retain no payload pathname.
Missing handlers fail without dispatch; an unlink failure is reported and also
prevents dispatch. The existing handler PID, stdout and exit-status contract is
preserved. This affects review, revise and default routes alike.


### Frequent review-result collection

A publisher runs `ccc-skill-promotion.py collect --results-only` every 15 minutes
with its normal publisher edge environment. Install it with the managed
installer (#2239) rather than a hand-written crontab line:

```bash
scripts/install-skill-promotion-results-cron.sh            # dry-run preview
scripts/install-skill-promotion-results-cron.sh --apply    # publisher only
scripts/install-skill-promotion-results-cron.sh --status
scripts/install-skill-promotion-results-cron.sh --remove --apply
```

The rendered `# ccc-node:skill-promotion-results:begin/end` block carries a
`*/15 * * * *` entry that, inside `bash -lc`, sources the publisher config file
(when it is a regular owner-only file), then the edge env the same way the
sweep's `collect_with_edge_env` does, then runs
`collect --results-only --lock-wait 0` with `CCC_NODE`/`CCC_CLAUDE_DIR` baked
in; output goes to `<state>/skill-promotion.results.cron.log`. The block is
placed directly below the autosave block so it inherits that `CRON_TZ` pin, or
opens with its own `CRON_TZ=Asia/Seoul` when no autosave block exists. The
entry is gen-stamped and recorded like the other cron lanes, and ccc-doctor
knows the marker. `--apply` refuses (exit 5) unless
`<state>/skill-promotion.publisher` reads `true`; removal needs no flag. The
installer also detects the legacy ad-hoc line that pointed at the
`skill-pipeline-repair-20261004/run-results.py` worktree — reported as
`legacy_results_cron: present` — and replaces it only with
`--apply --migrate-legacy` (exit 6 until then, so two collectors never run
side by side).

The results-only collect takes the same promotion lock,
honors publisher opt-in, autonomy kill/dry-run and private-repository validation,
and consumes review/revision results plus the normal promotion drain. It does not
read or acknowledge local/remote outboxes, publish new outbox candidates, or advance
the intake rotation cursor. The daily full collect remains the sole new-outbox
admission schedule. Existing daily revision/lineage budgets and protected PR approval
requirements still apply. A locked run is a clean skip; retry at the next interval.

The installer passes `--lock-wait 0` on purpose (#2232). The sweep's stage and
collect wait up to `CCC_SKILL_PROMOTION_LOCK_WAIT_SEC` (default 120 s, `0` = single
try) for the same lock. If the lock is still held after that, they fail with
`code: lock_timeout` instead of reporting a benign `ok: true, status: "locked"`
skip. The full result is in `skill-promotion/last-collect.json`, and the doctor row
`skill-promotion last collect` warns until the next good cycle overwrites it. The
full collect can hold the lock for several minutes while it waits on intake CI,
so the overlapping results-only run is the one that yields: with a single try it
reports the benign locked skip and the next tick retries.

#### Publisher switches and owner notices (#3149)

The publisher runs on several switch files under `~/.claude/state/` —
`skill-promotion.publisher`, `.dispatch` (A2A intake review rounds), `.revise`
(revision rounds) and `.auto-approve` — each overridable by the matching
`CCC_SKILL_PROMOTION_*` env. In late 2026-11 the publisher, dispatch and revise
files vanished together; only the publisher flag was restored, and two intake
PRs then waited 36 hours unreviewed while every collect still said
`publisher_enabled: true`. Three things now make that visible:

- **Collect result.** Every collect result (and so `last-collect.json`) carries
  `switches`: `dispatch`, `revise`, `auto_approve` and `auto_approve_blocker`
  (booleans and codes only).
- **Doctor rows.** `skill-promotion switches` warns when the publisher is on but
  dispatch or revise is off, or auto-approve is on but blocked; and when a node
  that published within the last 30 days ran its last collect with the publisher
  off (ordinary nodes run the same collect with the publisher off and stay
  `정상`). `skill-promotion dispatch gap` reports `last_skip=dispatch_disabled`
  in that case and ignores skip rows older than its 14-day window.
  `skill-promotion auto-approve` warns while the newest auto-approve row in 14
  days is `approve-failed` or `not-configured`.
- **Owner notices** (push spool, numbers and codes only, deduplicated in the
  ledger because the spool's own dedup window is 5 minutes):
  `SkillIntakeDispatchOff` once per set of owed intake PRs while dispatch is off;
  `SkillPromoteAutoApproveFailed` once per (PR, head, code) for a failed or
  unconfigured auto-approval; `SkillPublisherOff` once per UTC day when a recent
  publisher collects with the publisher off.

To read a relay refusal behind `approve_exit_<rc>`, rerun the promoter's
arguments with `--dry-run` (it sets `CCC_EXPLICIT_USER_APPROVAL=1` itself):
`approve-via-relay.sh --review-profile seoseo-ai --repo <repo> --pr <n>
--expected-head <sha> --operator-approved --ssh-target <target> --dry-run`.
`approve_exit_65` with `isolated gh config directory is unsafe` means the review
profile is missing on `CCC_SKILL_PROMOTION_APPROVE_SSH_TARGET`; point it at the
relay that holds the profile.

#### Ended lineages: `revise stall` and `unpromoted` (#3155)

Both doctor rows read the publisher ledger only. Until #3155 each read one row
kind in isolation, so 68 intake PRs that had long been superseded, promoted,
closed by an arbiter, rejected or closed on GitHub kept counting, aged past 100
days, and `unpromoted` advised rebuilding lineages whose latest verdict was a
reject. Now:

- **`skill-promotion revise stall`** counts a `revise_author_offline` skip only
  while it is still owed: the lineage has not ended (terminal intake state or a
  superseded/promoted/arbitration/CI-red/reject close row), is not decided
  (latest verdict `approve`/`reject`), and has had no revise dispatch since its
  last offline skip. The `정상` status keeps the history size
  (`skipped=0 (history N)`).
- **`skill-promotion unpromoted`** takes the last intake-state row per PR even
  without `approved_at` (close sweeps write CLOSED rows without it), carries
  the earliest `approved_at` forward, and skips lineages that ended by a close
  row or whose latest verdict is not `approve`.
- **Closure reconciliation (promoter).** Only approve lineages were ever polled
  for their GitHub state, so a lineage that left the approve path never got a
  terminal row. `_sweep_intake_states` now also polls, oldest first and inside
  the remaining `CCC_SKILL_PROMOTION_COLLECT_WINDOW`, every PR the ledger shows
  waiting (an offline revise skip, a deferred revision, or a recorded OPEN
  state) with no ending since, and records only a terminal state
  (`a2a-intake-state`, `reconciled: true`, no `approved_at`). An OPEN answer
  writes nothing and is asked again next cycle.

For separate Danso channel journals, install with `--danso-additional-state-dirs
/absolute/channel-state:/absolute/another-state` alongside the existing
`--danso-state-dir` and `--danso-drafting`. The installer preserves this setting on
rerun; `--reset-lane` clears it. Sources share the same total draft budget and primary
install target. Additional roots get distinct projection/seen-ledger namespaces,
so identical journal IDs in two channel roots do not suppress each other.

Staging failures now include a body-free error code in the autosave log. Android
state directory creation uses the same validated app-HOME anchor as read-side checks;
unsafe permissions or symlinks below the anchor still fail closed.
