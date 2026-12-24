# Memory subsystem

ccc-node memory starts from a no-network SessionStart snapshot and refreshes caches in the background. The goal is fast startup with bounded context, not exhaustive recall at message time.

## Sources

- Built-in `MEMORY.md` / `USER.md` templates for stable facts.
- Local hot-memory SQLite FTS/fuzzy index.
- Cached Family Wiki prefetch.
- Optional local nunchi snapshot on nodes that explicitly enable nunchi mode.
- Distilled local facts from the Session Distiller pipeline.

## Valid-time semantics (#871)

Structured facts may carry `valid_from` / `valid_until` — a different axis
from `observed_at` (when the system learned the fact). Boundary rule:
`valid_from` is inclusive, `valid_until` is exclusive.

- `ccc-memory-search` defaults to `current` mode: facts whose `valid_from`
  lies in the future are excluded, and expired facts (`valid_until` <= now)
  are partitioned below still-valid ones — demoted, never deleted, so history
  stays retrievable.
- Explicit point-in-time lookup: `ccc-memory-search <query> --as-of <ISO ts>`
  (or `CCC_MEMORY_AS_OF=<ISO ts>`) returns only facts valid at that instant.
- Undated or malformed-window facts are always kept (conservative keep) with
  a body-free `temporal.reason` marker; an unparseable as_of value falls back
  to `current` mode with a summary signal. Parse failure never hides a fact.
- Every result carries a body-safe `temporal` block and the search JSON has a
  top-level `temporal` summary (`mode` / `excluded` / `demoted` / `degraded`).
- Distill write-back derives `durability` from the fact kind
  (`task-progress` → `volatile`, everything else `durable`) instead of
  stamping every fact durable, and the extraction contract's `kind` covers
  `preference|decision|observation|context|task-progress|procedure|constraint`.

## Source isolation

- `CCC_NODE_ISOLATION_PROFILE=external` is the higher-priority external-node placement policy. The bridge validates and exports it to Claude hooks; it forces Family Wiki off (injection, refresh, local indexing, and distill queue writes). It is a **memory-source gate, not an execution boundary**: the node has no PreToolUse policy hook (removed, TM-1306), so path/URL/command/MCP execution is governed by behavioral policy plus the OS-level wrappers documented in [`docs/service-control.md`](service-control.md).
- `CCC_WIKI_MEMORY_ENABLED=0` disables the Family Wiki read and write path: no cache injection, refresh, local indexing, distill candidate generation, or Wiki queue writes. Existing cache files are ignored and removed from the local index on its next update/rebuild. An external isolation profile overrides an attempted `=1`.
- `CCC_MEMORY_USER_LABEL` and `CCC_MEMORY_ASSISTANT_LABEL` set the node-local relationship labels used by memory injection and distill. Defaults preserve the existing Seoyoon fleet behavior.
- Honcho was retired fleet-wide on 2026-09-01 (TM-2029 phase 3) and the Honcho read/write plumbing has been removed (#1436): `CCC_HONCHO_MEMORY_ENABLED` no longer switches anything, and there is no Honcho cache injection/refresh and no Honcho distill sink. Two inert leftovers still read the variable without acting on it — `claude/hooks/distill/pending_journal.py` round-trips it through the pending journal and `scripts/a2a_piri_memory_snapshot.py` stores it in an unused attribute — so a default of `"1"` there is not evidence that Honcho runs (#2744). The `honcho` key in the distill extraction contract survives as a historical field name (`#1436`); node-local `~/.hermes/honcho.json` credential files are pending owner-approved disposal (TM-2029 phase 5).
- `CCC_BRIDGE_MEMORY_MODE` picks the audience **partition**, not whether memory is saved (#2296). While bridge distill runs (`CCC_MEMORY_DISTILL_PROVIDER` is not `off`), the bridge owns extraction and the Claude distill hook stands down (`CCC_BRIDGE_DISTILL_MANAGED=1`), so the bridge's local sink is what saves memory in every mode:
  - `off` (default) — no audience partition; one integrated node-global memory. Extractions land in the node's unscoped state dir (`$CCC_STATE_DIR`, else `<claude-root>/state`): `memory-facts.jsonl`, `resume.md`, and the `ccc-memory-index.sh` index, with the hook path's bounds (`CCC_LOCAL_FACTS_MAX`, `CCC_RESUME_WRITE_MAX_BYTES`). Global nunchi keeps ingesting from the distill journal via `claude/hooks/nunchi/ingest-cron.sh`.
  - `curated` — the same node-global memory, plus the narrow non-owner hook layer. Sessions that run without a settings chain (`setting_sources=[]`: unrestricted owner-operator and non-owner profiles) get that layer instead of `settings.local.json`, so it also carries `nunchi/sessionstart.sh` — but only when the privacy gate below passes, no route audience is attached, and `CCC_NODE_ISOLATION_PROFILE` is `fleet` (#2844). The read and write sides share one gate (`utils/memory_policy.owner_global_memory_gate`), so the owner's node-global nunchi snapshot is never injected into a non-owner session.
  - `audience-scoped` — per-audience partitions (below).
  **Privacy gate:** the node-global memory is the owner's own, so `off`/`curated` persist it only on an `owner-operator` bridge (resolved: exactly one allowlisted owner) whose `CCC_TELEGRAM_SESSION_SCOPE` is not `shared-all`. Strict/disabled/degraded profiles and `shared-all` keep the previous behavior — route-free jobs stay `unroutable` — and the bridge logs once at startup why the global sink was not composed.
  **Replay:** jobs already sitting in the journal as `local_sink_status=unroutable` with extraction output are adopted once by the global sink and then marked `done`; while the global sink exists they are exempt from journal retention until adopted. Known limitation: switching a node from `audience-scoped` to `off` also adopts the route-free jobs left from the audience-scoped period (those were sessions without a resolvable audience) into the node-global memory.
  **Audience-routed work after a mode switch (#2333):** jobs that were routed to an audience while the node was `audience-scoped` (`local_sink_status=pending`, or `retryable_failed`) are **never** adopted into the node-global memory — their content may belong to a non-owner audience, and the global memory is the owner's own. When the node-global sink sees one it closes it as superseded without writing anywhere: `local_sink_status=terminal_failed` with `error_code=local_sink_superseded_route`. Only the status, `error_code` and `updated_at` change; extraction output, route and attempt counters stay in the journal (later Wiki-sink writes keep the marker). This uses no new status value on purpose: an older bridge reached by a rollback parses the record as ordinary terminal work instead of failing the whole journal scan. Switching back to `audience-scoped` makes these marked jobs (and only these, never other terminal failures) claimable again like `pending`, with the attempt counter preserved, so each is written to its original audience exactly once. Without audience routes they age out under journal retention like `done`/`unroutable` (14 days by default); while audience routes exist they are exempt until written. When no node-global sink is composed (privacy gate above), routed work is left `pending` as before. `ccc-memory-check.sh` reports them as `writeback_queue.local_status_counts.superseded_route`, not as pending backlog or degraded.
  **Resume ordering:** the shared `resume.md` is ordered by the bridge-recorded snapshot capture time stamped in its header (`captured_at=`), never by the model-authored `distilled_at` or file mtime; an older capture never replaces a newer bridge resume, and a header-less (hook-path) resume is replaced only when its file mtime is not later than the incoming capture (#2309). The Claude hook's commit (`local-memory-commit.py`) applies the same rule (#2320): a replayed pending-drain backlog whose `CLAUDE_DISTILL_CAPTURED_AT` is older than the current resume's `captured_at` (or, header-less, its mtime) keeps the current resume and still merges its facts; equal times write, and a hook run with no capture time writes as before.
  **Resume ownership (#2319):** ordering alone does not protect the owner's handoff — a *newer* session that is not the owner's conversation (an agent-cron headless run, an A2A review lane, a non-bridge process that re-opened a bridge transcript under a new session id) legitimately wins and the next session resumes cron chatter. The Claude distill hook therefore resolves a per-session policy, `write` (default) or `skip:<reason>`, and in skip mode commits **facts only**: `skip:env` when the caller declares itself automated (`CCC_DISTILL_RESUME_POLICY=skip`; `claude/headless.sh` exports it by default, an explicit caller value wins) and `skip:bridge-owned-transcript` when the transcript (or the hook's session id) is listed in a bridge session store (`~/.telegram_bot/sessions.json`, `~/.ccc-matrix/sessions.json`, or the colon-separated `CCC_BRIDGE_SESSION_STORES`). The verdict is logged (`resume policy=skip reason=…`), stored in the pending journal record (`resume_policy`) so a replayed job keeps it, and honored by `local-memory-commit.py` (`CLAUDE_DISTILL_RESUME_POLICY`). Bridge-spawned sessions never reach the hook (`CCC_BRIDGE_DISTILL_MANAGED=1`), so this only governs sessions the bridge does not own.
  To stop saving bridge memory, set `CCC_MEMORY_DISTILL_PROVIDER=off`. `ccc-memory-check.sh` reports `freshness`: the last nunchi `peer_facts.created_at` (judged while nunchi is on) and, independently, the last write of `memory-facts.jsonl` (a missing file is `unknown`). It turns `stale` when either was not advanced for more than `CCC_MEMORY_STALE_HOURS` (default 72).
- `CCC_BRIDGE_MEMORY_MODE=audience-scoped` partitions local facts and Wiki candidates by an opaque audience scope. Shared routes read and write only the shared workspace; private routes read private, shared, and private-only legacy stores, and the legacy store is never queried by a group/channel route or copied into shared storage. When Wiki memory is enabled, Codex may generate human-review candidates, but the bridge partitions them under an opaque audience scope and labels every record with its `private` or `shared` audience. No candidate is sent to Family Wiki automatically. `CCC_WIKI_MEMORY_ENABLED=0` disables the Wiki path.
- In audience-scoped mode, an authorized user may explicitly run `/memory_promote distill-<12 lowercase hex>` from their private DM. The bridge resolves the caller's opaque private scope, accepts only a validated `auto-local` private fact already stored in that scope, copies a whitelisted fact body into shared local memory, appends a body-free owner-only audit record, and refreshes the shared index. Stable promotion/destination ids and a shared sink lock make retries and concurrent duplicate commands idempotent. Group/channel commands, arbitrary text, model-inferred shareability, private legacy facts, and unvalidated records fail closed. Audit and promoted-source metadata contain hashes and fact ids, never raw Telegram numeric ids or the opaque private scope.

## Codex global snapshot materializer

`scripts/ccc_codex_memory.py materialize` reuses `load-memory.sh SessionStart` and writes only a bounded managed block into the active global Codex instructions file. Codex discovery is resolved under `${CODEX_HOME:-$HOME/.codex}`: the first non-empty `AGENTS.override.md` wins, otherwise `AGENTS.md` is used.

The materializer is local/no-provider and preserves user bytes outside `<!-- ccc-node:codex-memory:begin -->` / `<!-- ccc-node:codex-memory:end -->`. It rejects unsafe owners, writable modes, symlinks, hardlinks, non-regular files, malformed markers, and raced active-file changes. Writes use a private same-directory temporary file, fsync, and atomic replace; unchanged snapshot hashes are no-ops. The body-free `.ccc-codex-memory.json` sidecar is safe for diagnostics.

Configuration:

- `CCC_CODEX_MEMORY_MAX_BYTES` — snapshot body cap (default 8192; hard max 24576).
- `CCC_CODEX_AGENTS_BUDGET_BYTES` — whole active global file budget after preserving user content (default 24576; floor 2048 so the static header always fits; hard max 32768).
- `CCC_CODEX_LOCK_TIMEOUT_SEC` — local materializer lock deadline (default 3 seconds; hard max 10).
- `CCC_CODEX_LOADER_TIMEOUT_SEC` — `load-memory.sh` deadline (default/hard max 14 seconds).
- `CCC_CODEX_MEMORY_LOADER` — explicit trusted loader path. This always wins over automatic nunchi selection.
- `CCC_CODEX_NUNCHI_MAX_BYTES` — nunchi-only contribution cap (default 3072; hard max 8192).
- `CCC_CODEX_NUNCHI_REGEN_TIMEOUT_SEC` — stale nunchi snapshot regeneration deadline (default 2 seconds; hard max 3).
- `CCC_CODEX_NUNCHI_SNAPSHOT_MAX_AGE_SEC` — maximum accepted nunchi snapshot age before bounded regeneration (default 900 seconds; hard max 86400).

The managed block carries two static policy blocks ahead of the untrusted snapshot: the GitHub CLI-first policy and, since #1176, the working-state checkpoint policy (`- working-state-policy: \`working-state-checkpoint-v1\``) that tells Codex/Piri sessions to keep `$CCC_STATE_DIR/working-state.md` (default `~/.claude/state/working-state.md`) updated as objective / progress / next step. The materializer also sets `CCC_MEMORY_INJECT_WORKING_STATE=1` for its `load-memory.sh` run (an explicit operator value wins), so the file's current content lands in the snapshot as `## Working-state checkpoint` right after MEMORY+USER — bounded by `CCC_WORKING_STATE_MAX_BYTES` (default 2048), scanned like every other block, flagged `STALE` past `CCC_CKPT_STALE_DAYS` (default 14), with the #1155 private-audience legacy fallback. Piri re-materializes on `compaction_end`, so this gives Piri/Codex the same post-compaction continuity Claude nodes get from `checkpoint.sh`. On Claude nodes the loader flag defaults to `0` (output byte-identical) and `PostCompact` never emits the block even when opted in, because `checkpoint.sh` owns that re-injection.

Provider lifecycle preservation completes that contract without installing Claude hooks in another runtime. Piri's matching `compaction_start` event copies the current state to `$CCC_STATE_DIR/checkpoints/working-state-YYYYMMDD_HHMMSS.md` and retains the newest 30 files. A conversation-local Piri or Codex session close copies it to `$CCC_STATE_DIR/session-archive/working-state-<digest>.md`, where `<digest>` is the first 24 hex of `sha256("session_end" NUL content)` — the same name Claude's SessionEnd hook (`notify.sh`) uses, so an unchanged working state is stored once and only re-stamped, and the newest `CCC_SESSION_ARCHIVE_KEEP` snapshots (default 200, `0` disables pruning) are kept (#2361); closing a Codex conversation does not close its shared app-server. Both paths are best-effort, atomically write owner-private files, cap the source at 64 KiB by default (`CCC_WORKING_STATE_ARCHIVE_MAX_BYTES`, hard maximum 1 MiB), and can be disabled with `CCC_WORKING_STATE_ARCHIVE=0`. Audience-scoped sessions write only to their scoped state tree; only a scoped private audience may read the #1155 legacy fallback, never a shared audience. Codex has no documented pre-compaction notification, so it archives only at the lifecycle boundary it can prove.

`materialize --json` and `status --json` emit only status, hashes, byte counts, active kind, and durability/metadata state; they never emit memory bodies. `setup.sh` installs the materializer and `scripts/ccc-codex` beside `load-memory.sh` under `${CCC_CLAUDE_DIR:-$HOME/.claude}/hooks`.

### Codex nunchi opt-in and rollback

`setup.sh` also installs the managed `hooks/nunchi/codex-loader.py`. On a Codex
node, `scripts/install-nunchi.sh --apply --codex` writes the owner-local
`${CCC_STATE_DIR:-${CCC_CLAUDE_DIR:-$HOME/.claude}/state}/nunchi.mode` marker as
`on`; the materializer then safely selects the installed nunchi loader without
adding or printing bridge environment variables. The materializer first runs
the canonical `load-memory.sh SessionStart` contract with its full configured
deadline and strictly parses its JSON. Only time left from that deadline may be
used by the managed nunchi post-processor, so slow canonical loads are never
rejected to make room for optional regeneration. The helper can only prepend a bounded, valid UTF-8 local nunchi snapshot to
`additionalContext`; it never replaces the canonical context. Nunchi is the
primary working memory during the gate-3 transition, so the nunchi block
leads: when the whole-snapshot byte cap truncates the merged output, the
canonical tail is sacrificed first instead of silently dropping nunchi.

### Piri nunchi opt-in

Piri (the ccc-node PiriRuntime) has no Session Distiller feed, so a Piri node
runs `hooks/nunchi/piri-feed.sh` instead: it scans new
`~/.piri/agent/sessions/**/*.jsonl` files, asks the configured Piri CLI
(`CCC_PIRI_CLI_PATH`) for distill-style facts in one non-interactive `--print`
run, and ingests them into the nunchi peer_facts DB. The extractor's own
session is isolated under `NUNCHI_HOME/.piri-feed-extractor-sessions` (via
`PIRI_CODING_AGENT_SESSION_DIR`) so it never re-enters the scanned tree.
`scripts/install-nunchi.sh --apply --piri` wires the feed cron, a
`mempalace mine --mode convos --wing piri` refresh over the Piri session tree,
and the weekly bench cron; `--remove` rolls back. Like the Codex lane this
costs one Piri run per new session file (the Claude lane reuses Session
Distiller output at zero LLM cost).

### Danso nunchi opt-in

A Danso node runs `hooks/nunchi/danso-feed.sh`, wired by
`scripts/install-nunchi.sh --apply --danso`. Unlike the Codex and Piri lanes it
is a **mirror, not an extractor**, and costs no LLM call: on a Danso node the
bridge already owns distill and lands the validated result in its own journal
(`<bot-data-dir>/danso-distill-journal`, see `bridge/__main__.py`). Those job
files use the same `DistillJournal` schema as every other provider, so
`bridge-journal.py` adapts them unchanged. Re-extracting the raw native session
journals under `CCC_DANSO_STATE_DIR` would instead need Danso credentials in
cron and would pay again for an extraction that already happened.

The consequence is worth stating plainly: this lane can only mirror what the
bridge extracted. With the shipped default `CCC_MEMORY_DISTILL_PROVIDER=off`
(see `docs/danso-telegram.md`) there is nothing to mirror. That is reported as
`"skipped": "distill-journal-missing"` in the tick and a stderr line naming the
fix — not as a silent `ingested: 0`. To actually collect facts, set
`CCC_MEMORY_DISTILL_PROVIDER=danso` with a non-zero
`CCC_USAGE_BUDGET_TOKENS_DANSO` and `CCC_BRIDGE_MEMORY_MODE=audience-scoped`.
Point `CCC_BRIDGE_DISTILL_JOURNAL` at the journal directory when the bridge's
`PROJECT_ROOT` is not `$HOME`. MemPalace has no verified `danso` wing, so the
daily refresh takes the generic `sweep` and is skipped entirely unless
`CCC_DANSO_STATE_DIR` is set.

### gotgan on a Danso node (#3339)

gotgan reads Danso conversations. A node that keeps nunchi off, as a node with a
Danso bridge does (#3251), installs the conversation store alone:

```bash
install-nunchi.sh --apply --danso --gotgan-only --danso-state-dir /absolute/state/dir
```

- One managed cron line runs `gotgan-refresh.sh danso <state-dir>` every hour.
  `nunchi.mode` stays `off`: no fact feed, no bench, no hook, no model call.
  If nunchi was on, this turns it off. `--gotgan-only` works for the other
  providers too and refuses the flags of the lanes it leaves out.
- The state dir is written into the install record, because a self-update replay
  does not have the bridge's environment. A later `--apply` that would switch
  nunchi on is refused until `--allow-drop-optins` confirms it.
- `ccc-doctor` reports the lane as `gotgan only` and warns when its last run is
  missing, failed, too old, or made for another provider than the bridge runs.
- On a node that does collect facts, `--danso --verbatim-backend gotgan` adds the
  same refresh to the fact mirror, with or without `--audience-scoped`.

What is read, and how rooms are kept apart: [gotgan-search.md](gotgan-search.md#danso-conversations-3339).

### Feed/provider drift

Every lane's `ingest.status.json` tick now carries `feed_provider` and, when the
installed lane disagrees with the runtime `CCC_AGENT_PROVIDER`,
`feed_provider_mismatch: true`. This closes the failure that motivated the Danso
lane (#1698): after a provider switch the *old* feed keeps running, exits 0 and
writes a fresh tick, so `ccc-doctor` saw a healthy lane while the fact DB had
been frozen for 6 days (gongmyoung) and 43 days (soonwook). The provider is
resolved at runtime — process env first, then the bridge's private `.env` —
deliberately **not** pinned into the cron line, since a frozen copy would agree
with the lane forever and could never report the drift. `ccc-doctor` surfaces
both the mismatch and any `skipped` reason as nunchi-collection findings.
`scripts/install-nunchi.sh` auto-detection also consults `CCC_AGENT_PROVIDER`
before probing the bridge, so re-applying fixes the lane.

When the bridge runs `CCC_BRIDGE_MEMORY_MODE=audience-scoped`, enable the
collector with `scripts/install-nunchi.sh --apply --piri --audience-scoped
<absolute-memory-audience-root>`. The feed and MemPalace jobs become bounded
dispatchers over canonical direct children named `shared` or
`private-<32 lowercase hex>`. Every audience gets separate Piri transcripts,
`nunchi/facts.db`, `nunchi/snapshot.md`, seen/lock/status files, and an isolated
`mempalace-home`. Unsafe owners/modes, symlinks, non-canonical names, and
out-of-root transcript inputs fail closed. Provider provenance remains `piri`.

A Claude-provider bridge enables the same scoped collection with
`scripts/install-nunchi.sh --apply --claude --audience-scoped
<absolute-memory-audience-root>` (#1921). Claude transcripts all share
`~/.claude/projects`, so the audience cannot come from where a transcript
lives. Instead, after every successful Claude turn the bridge writes one
body-free sidecar, `<root>/<scope>/claude/session-map/<session_id>.json`
(schema `ccc.claude.session-audience.v1`: `provider`, `session_id`,
`memory_audience`, `memory_scope`, `updated_at` — no message content, no raw
Telegram/Matrix ids; directory 0700, file 0600, atomic rename), using the same
`resolve_memory_audience` route the session store records. Bridge-started
turns that skip the normal session save (external-wait resume, continuation)
resolve their session from the same `(user_id, chat_id)` conversation key an
ordinary turn uses (#2075 — they used to read the sender's DM row and could
continue DM context inside a group), and record the route they ran under too,
so a session reused across surfaces shows up as `ambiguous` rather than being
routed by an older record.

`ingest-cron.sh` then hands off to `claude-audience-feed.py`, which routes each
bridge distill-journal job by its Claude session id into exactly one
`<scope>/nunchi` store. A scope's own `<scope>/state/distill-history` (where
bridge-session hooks write) is ingested only into that scope, and only when the
sidecar maps the session there. The node-wide `~/.claude/state/distill-history`
is **not** read in this mode: bridge-managed distill never writes it, so it
holds only non-bridge sessions (terminal CLI, cron, workers), and routing those
by session id alone would let `claude --resume <room session>` on the
operator's terminal push private facts into the shared store.

A session with no sidecar (`unmapped`), valid sidecars under two scopes
(`ambiguous`), or a malformed, mislabelled, symlinked or group/other-readable
sidecar — or a journal job whose own route is missing or disagrees with it,
or a scope-history item whose sidecar maps elsewhere (`invalid`) — is skipped,
left unseen for a later tick, and counted in `ingest.status.json`; nothing is
ever written to the node-global store in this mode. The cron log only speaks
when those counts change. Sidecars untouched for
`CCC_NUNCHI_CLAUDE_SIDECAR_MAX_AGE_DAYS` (default 90, `0` disables) whose
session has no pending input are pruned; a resumed session gets a fresh one on
its next turn. The verbatim MemPalace sweep has no per-session router, so the
installer does not wire it for this lane. `ccc-memory-check` treats that as
the lane's contract (`nunchi.cron.refresh_contract: absent-by-design`,
`mempalace: optional`) even with the MemPalace CLI installed, and neither it
nor `ccc-doctor` judges refresh or ingest status files a previous Piri lane
left under the audience root — nothing refreshes them any more. A refresh or
legacy sweep line on this lane is still flagged (`refresh-unexpected` /
`legacy-sweep`, doctor `refresh-cron-unexpected`).

`ccc-doctor` reports a `nunchi claude audience map` DEFECT row while the
audience root holds no sidecar that parses as a valid record (the tick also
carries `skipped: no-audience-sidecar`), when the cron's audience root differs
from the bridge's (`CCC_BRIDGE_MEMORY_AUDIENCE_ROOT`, default
`<bot-data-dir>/memory-audiences`), and when the runtime is Claude but the
scoped lane is still another provider's. Codex and Danso remain refused with
`--audience-scoped`.

#### Re-scoping a non-scoped lane

A nunchi lane installed **without** `--audience-scoped` on a bridge running
`CCC_BRIDGE_MEMORY_MODE=audience-scoped` ingests every route's work — owner DM
and family rooms alike — into the one node-wide store (`~/.nunchi/facts.db`,
`snapshot.md`), and every private route reads that node-global snapshot as
legacy input. The lane still ticks healthily, so `ccc-doctor` reports it as a
`nunchi audience scope` DEFECT row (#2075). Re-applying alone does not repair
it: the node-wide `~/.nunchi/ingested-files` seen list carries over, so jobs
already ingested are never re-routed, and the mixed facts stay in the
node-wide store. With fresh approval for the live node:

1. **Re-apply scoped.** Claude/Piri: `scripts/install-nunchi.sh --apply
   --<claude|piri> --audience-scoped <bridge audience root>` (the root the
   doctor row names). Codex/Danso have no scoped lane: `scripts/install-nunchi.sh
   --remove` instead.
   A Claude/Piri lane on a bridge that serves **another** provider — e.g. a
   Danso bridge whose Claude runs only as an A2A worker — is removed too, not
   re-scoped: a scoped Claude lane fills only from sidecars a Claude bridge turn
   writes, and worker sessions carry no audience, so re-scoping leaves
   collection at 0. Those worker sessions are not collected (#3251).
2. **Quarantine the node-wide store.** Move `facts.db`, `snapshot.md` and the
   lane's seen list (`ingested-files`; `piri-seen` on a Piri lane) from
   `~/.nunchi` into an owner-only (0700) quarantine
   directory such as `~/.nunchi/quarantine-<date>/`. Do not merge it into any
   `<scope>/nunchi` store: its facts carry no audience and cannot be split
   after the fact.
3. **Re-route.** Claude: with `ingested-files` moved aside, the next scoped
   tick reconsiders every bridge distill-journal job still on disk. Jobs whose
   session has a valid sidecar are routed into exactly one scope; older jobs
   without one stay `unmapped` and are skipped (fail-closed), as for any scoped
   lane. Piri: the scoped feed reads each scope's own transcripts with its own
   `<scope>/nunchi/piri-seen`, so nothing else needs re-routing.
4. **Verify.** `ccc-doctor` shows no `nunchi audience scope` row, and the next
   `ingest.status.json` tick reports `audience_scoped: true`.

Recall follows one rule across Piri, Claude, and Codex materialization: a
private route may read its own scoped Nunchi snapshot, the shared snapshot, and
the original node-global snapshot as private-only migration input; a shared
route reads only the shared snapshot. It never enumerates or reads another
private scope, and caller-supplied snapshot overrides cannot redirect the
canonical paths. The global, non-scoped installer behavior is unchanged.

Missing, corrupt, or unsafe snapshots fail open to the unmodified canonical
snapshot. A stale snapshot is regenerated within a bounded deadline; a failed
regeneration or a result that remains stale also falls back to canonical memory.
Loader, mode-marker, and snapshot symlinks, hardlinks, non-regular files, unsafe
owners, and writable modes are not trusted. The path defaults derive from
`HOME`, `CCC_CLAUDE_DIR`, and `CCC_STATE_DIR`, so the same contract applies on
Linux and Termux. Existing materializer snapshot and whole-file caps still apply
after the nunchi merge. The optional snapshot is passed through the managed
memory-injection scanner before use; scanner failure drops nunchi and preserves
the canonical snapshot.

`ccc-memory-check.sh --json` reports body-free audience partition counts and
root safety under `nunchi.audience_scoped`; it never reports opaque scope names,
session ids, transcript excerpts, facts, or credentials.

Rollback is immediate and does not require an environment edit:

```bash
scripts/install-nunchi.sh --remove
```

This atomically changes the mode marker to `off` and removes the managed nunchi
cron entries. The nunchi code and local database remain in place, while the next
Codex materialization falls back to canonical `load-memory.sh`. This wiring does
not claim completion of pilot or gate-3 observation.

### Re-applying: opt-in drop guard

`install-nunchi.sh --apply` rewrites every managed cron line from the flags of
that one invocation and stores them in `state/install-nunchi.json`, which
self-update replays. A re-run that leaves out an opt-in the node already had
would remove its cron line and make the reduced flags permanent, with no error
(#2759: two nodes lost their judge cron this way for 17 days).

`--apply` therefore compares the previous record with the opt-ins the new
invocation resolves to (flags and `CCC_NUNCHI_*` environment) before it writes
anything. If one would be dropped it exits 5, changes nothing, and prints the
dropped opt-ins and the command that keeps them.

| Recorded | Dropped when the re-apply has |
|---|---|
| `--judge-apply` | `--judge` only, or no judge flag |
| `--judge` | no judge flag (`--judge-apply` covers it) |
| `--wiki-promote-apply` | `--wiki-promote` only, or neither |
| `--wiki-promote` | neither (`--wiki-promote-apply` covers it) |
| `--conflict-sweep` | no `--conflict-sweep` |
| `--verbatim-backend gotgan\|both`, `--audience-scoped ROOT`, `--gotgan-run-bytes N`, `--gotgan-python PATH`, `--gotgan-vector-url URL`, `--gotgan-only`, `--danso-state-dir PATH` | the flag absent (a different value is an explicit choice, not a drop) |

```bash
scripts/install-nunchi.sh --apply --claude --keep-optins        # carry every recorded opt-in forward
scripts/install-nunchi.sh --apply --claude --allow-drop-optins  # drop the missing ones on purpose
scripts/install-nunchi.sh --claude                              # dry run: prints the same warning, then status
```

Neither switch is stored in the record. Replaying the record (self-update) drops
nothing, so it is never refused. A missing, unreadable or malformed record
blocks nothing. `--remove` is not guarded. `install-termux-mempalace.sh` re-applies
nunchi with `--keep-optins`.

### Piri global snapshot materializer (ccc-piri)

`scripts/ccc-piri` is the node-global Piri counterpart of `scripts/ccc-codex`.
Piri auto-loads `<piri-agent-dir>/AGENTS.md` (`${PIRI_CODING_AGENT_DIR:-~/.piri/agent}`)
as its global context file, and the shared materializer resolves its output as
`<CODEX_HOME>/AGENTS.md`, so the launcher runs the materializer with
`CODEX_HOME` pointed at the Piri agent dir and
`CCC_MEMORY_MATERIALIZER_PROVIDER=piri` before exec'ing the real CLI. Every
node-global Piri launch — interactive, print-mode, or the bridge RPC runtime —
then starts from the same bounded snapshot policy as Claude SessionStart and
the Codex global block, including the managed nunchi merge when nunchi mode is
`on`.

Point `CCC_PIRI_CLI_PATH` at the installed `~/.claude/hooks/ccc-piri` and
`CCC_PIRI_REAL_CLI_PATH` at the real Piri CLI (e.g. a model-selecting shim).
`CCC_PIRI_MEMORY_MATERIALIZER_PATH` and `CCC_PIRI_MEMORY_HOME` override the
materializer and target agent dir. The wrappers read these keys (and
`CCC_PIRI_MEMORY_SKIP`, `CCC_CODEX_REAL_CLI_PATH`,
`CCC_CODEX_MEMORY_MATERIALIZER_PATH`) only from their own process environment,
so the bridge hands exactly this allowlist from its merged settings — process
env, project `.env`, then `bridge/.env` — to every wrapper child it spawns
(readiness probes, provider runtimes, distill and skill-candidate lanes) for
both the Telegram and Matrix frontends. A value already present in the process
environment always wins, and nothing outside the allowlist is exported (#1771). Because the canonical loader output alone
exceeds the 8192-byte materializer default on fleet nodes — which silently
truncated the nunchi block — the launcher defaults
`CCC_CODEX_MEMORY_MAX_BYTES` to `16384` (16 KiB; hard max 24576); an explicit
operator value always wins. The launcher preserves argv, cwd, stdio,
exit status, and signals via a final `exec`, and shares the ccc-codex
fail-closed contract: a refresh failure may proceed on a structurally valid
private last snapshot; otherwise launch exits 78.

Three bypass guards keep non-user runs memory-free:

- `PIRI_CODING_AGENT_SESSION_DIR` under `.piri-feed-extractor-sessions`
  (the nunchi piri-feed extractor) routes straight to the real CLI, so the
  tool-free extractor never receives user memory.
- `CCC_MEMORY_AUDIENCE_SCOPED` truthy skips the node-global bootstrap;
  audience-scoped sessions are bootstrapped by the bridge runtime itself via
  `--no-context-files --append-system-prompt` and must not touch global memory.
- `CCC_PIRI_MEMORY_SKIP=1` is the explicit operator kill-switch.

`setup.sh` installs the launcher beside `ccc-codex` under
`${CCC_CLAUDE_DIR:-$HOME/.claude}/hooks`, and `scripts/ccc-piri.test.sh`
covers the launch surface and all three guards hermetically.

### Managed MemPalace refresh

The nunchi installer schedules `hooks/nunchi/mempalace-refresh.sh` once per
hour. Claude nodes retain MemPalace's message-level `sweep`; Codex nodes use
incremental `mine --mode convos`, the MemPalace 3.6 path that understands
Codex `event_msg` JSONL. The wrapper uses the exact executable and state paths
selected by the installer, prevents overlap with `flock`, and bounds refreshes
to 55 minutes. Invalid, zero, or larger timeout settings default to 3300
seconds so GNU `timeout` cannot be disabled. A node with a local embedding
server can set its own bound, up to 8 hours (`ccc_ef_refresh_timeout`, below).

On Claude (and Danso) lanes the wrapper runs `sweep` through
`hooks/nunchi/mempalace_ef.py`, which corrects it in the running process
(#3273; the installed package is never edited). MemPalace 3.12 keeps one
timestamp cursor per session id and skips every message older than the newest
stored one. Subagent transcripts (`<session>/subagents/*.jsonl`) carry the
parent's session id and sort before `<session>.jsonl`, so once they were stored
the start of the main conversation was skipped — silently, with `state=ok`. On
nine nodes 44% of eleven days of messages were missing; sessions without
subagents were complete. The corrected sweep ignores the cursor, asks the palace
which message ids it holds, and stores exactly the others. That also stops the
daily re-embedding of every session's last message, and an interrupted sweep
resumes where it stopped. Four things to know:

- The first run after the update stores everything that is still missing from
  the transcripts on disk (Claude Code deletes them after `cleanupPeriodDays`,
  30 by default; what is gone cannot be recovered). It can use the whole time
  bound, end as `error` with exit 124 and continue the next night. The sweep
  runs at `nice` 10. Files are read in path order, so until the catch-up is done
  a recent session can wait for a later run.
- The log line now reads `+N new, M already present, 0 skipped (< cursor)`;
  `M` counts every stored message and costs no embedding.
- When the correction cannot run, the stock sweep runs and the log says
  `sweep correction unavailable`: the installed MemPalace no longer has the
  parts it replaces (`mempalace_ef.py --check-sweep`), or its launcher is
  neither a Python script nor the managed Termux wrapper.
- On Termux the wrapper starts MemPalace inside its container. The refresh runs
  the wrapper's own text with only the last word, the guest program, replaced by
  the container's Python and `mempalace_ef.py` (#3282), so the container, the
  home bind and the environment are always the wrapper's. `mine`,
  `repair-status` and `mempalace` typed by hand still go through the wrapper. A
  phone embeds with one CPU thread, so its catch-up can take several nights of
  55 minutes; while it writes, an exact search can fail with `Palace changed
  repeatedly`. Afterwards an idle sweep is shorter than the stock one, which
  scans the palace once per transcript file.

The owner-only status defaults to
`$NUNCHI_HOME/mempalace-refresh.status.json`; set
`CCC_NUNCHI_MEMPALACE_STATUS` to select another path for both the cron writer
and readiness probe. Refresh timestamps may be at most five minutes ahead of
the probe to allow small clock corrections. `ccc-memory-check.sh --json`
reports only body-free status scalars and the read-only `mempalace
repair-status` drawer comparison. Missing, failed, stale, malformed, or
provider-mismatched refreshes and an unknown, `DIVERGED` or malformed index state degrade
readiness even when SQLite is readable and recently touched.

The probe also reports how long the refresh took (#2722 C), because a long
sweep keeps `mempalace search` failing while `status` stays `ok`:
`mempalace.refresh.duration_seconds` (`finished_at - started_at` of a finished
record), `running_seconds` (`now - started_at` while `running`), each `null`
otherwise, and `slow` (that span exceeds
`CCC_NUNCHI_MEMPALACE_REFRESH_SLOW_SEC`, default 600; an unset, non-integer or
non-positive value uses the default). These keys are observability only — they
never change `status` or add a readiness reason.

After a successful refresh the wrapper also runs the read-only `mempalace
repair-status` (bounded by `CCC_NUNCHI_MEMPALACE_REPAIR_STATUS_TIMEOUT_SEC`,
1-120 s, default 30) and records its verdict in the status as
`index_status: {"state": "ok"|"diverged"|"unknown", "sqlite": N, "hnsw": N}`
(#2693), classified by the same `parse_repair_status` in the installed
`hooks/ccc_memory_probe.py`; the report itself is never written. MemPalace's
flush-lag `OK` (#2336) records `ok`. A missing parser, failing or hung
`repair-status`, or unparseable output records `unknown` and never fails the
refresh. The readiness probe projects the field as `mempalace.refresh.index_status`
(`absent` for older records or non-ok runs) and reports a recorded `diverged`
as `index-diverged` when the live read is inconclusive (for example an
`index-timeout` on a large palace) — once, and never over a live `ok`, which is
fresher. The live read itself is bounded by
`CCC_NUNCHI_MEMPALACE_INDEX_PROBE_TIMEOUT_SEC` (1-60 s, default 15; an unset,
non-integer or out-of-range value uses the default) — a fixed 5 s turned a
healthy 3.4 GB palace whose reads take 5-6.4 s into `index-timeout` and a
doctor `DRIFT` (#2870). Audience-scoped Piri lanes have no live per-scope read, so a scope's
recorded `diverged` counts as `refresh_index_diverged` and degrades the lane
with `index-diverged`.

The readiness probe resolves `CCC_STATE_DIR`, `NUNCHI_HOME`, `NUNCHI_DB`, and
`NUNCHI_SNAPSHOT` from the current process first, then from the recognized
managed cron entries. Conflicting managed values fail closed instead of
silently checking a stale default file. On Termux, MemPalace remains optional:
when no CLI and no managed refresh or legacy sweep is present, feed and bench
readiness is evaluated without requiring a refresh. Linux nodes require the
refresh contract by default; `CCC_NUNCHI_MEMPALACE_REQUIRED` remains the
explicit policy override. A node whose only verbatim store is gotgan
(`--verbatim-backend gotgan`) has no MemPalace refresh on purpose: the probe and
the doctor judge its `gotgan-refresh.sh` line and last run instead, and flag a
leftover MemPalace line as `refresh-unexpected`.

Termux nodes can opt into the verbatim layer through a dedicated Linux ARM64
PRoot container instead of attempting unsupported native Android wheels:

```bash
scripts/install-termux-mempalace.sh --preview --codex
scripts/install-termux-mempalace.sh --apply --codex
scripts/install-termux-mempalace.sh --status --json
```

The installer creates `ccc-mempalace` from Debian 12, pins MemPalace 3.12.0 (`CCC_TERMUX_MEMPALACE_VERSION`),
uses `sqlite_exact` with CPU MiniLM and one embedding thread, and installs an
argv-preserving `~/.local/bin/mempalace` wrapper. A managed container whose
venv is already on that pin may catch up a dependency lock that differs only
in the `mempalace==` line, and a container whose venv is on a listed previous pin (`upgradable_from`, currently 3.10.0 and 3.11.0) with that same mempalace-only lock delta is upgraded in place — the guest pip installs the new pin from the managed freeze, `pip freeze` must reproduce it, and exactly one `mempalace-<version>.dist-info` must remain. A lock that is byte-identical to a freeze this checkout shipped earlier (found in the git history of `scripts/termux-mempalace-requirements.txt`, e.g. before a Dependabot security bump) also counts as managed when its `mempalace==` line names the installed dist-info: a previous-pin venv upgrades in place and a venv already on the pin reinstalls the current freeze (#2509). Without readable git history that path is off. The guest setup syncs the venv to the freeze: `pip install -r` never removes a package the freeze dropped, so anything `pip freeze` reports that the freeze no longer lists is uninstalled (never `pip` itself) before the byte-exact check (#2512). If the guest setup fails, the installer says so, records `guest-setup-failed` in its metadata and exits 2 instead of a silent `set -e` exit; a rerun resumes an interrupted upgrade only when the venv is already on the new pin, the lock is still a managed freeze of a listed previous pin, and the input lock left by that attempt is this checkout's freeze. Any other lock or version drift still fails closed. It refuses an empty or
ambiguous transcript source and performs an initial provider-aware refresh
before declaring the installation ready. The refresh also exits 0 without running when another refresh holds its lock, nunchi mode is off, or it degrades, so the installer reads the refresh's own status record and reports `initial refresh completed` only for a refresh that started during this install; otherwise it names the cause and records `initial_refresh` (`ok`, `skipped-busy`, `skipped-mode-off`, `degraded`, `unverified`) in its metadata, whose `state` stays `ready` because the wiring is (#2511). A failed refresh rolls live wiring
back to Termux's `peer_facts-only` behavior while preserving the container for
diagnosis. `--disable` removes only the managed refresh path and wrapper entry;
the nunchi facts DB, container, palace, and dependency lock are retained. This
script intentionally has no destructive container/palace removal mode. The
standard `ccc-memory-check.sh --json` probe recognizes the owner-only Termux
metadata and reports the `sqlite_exact` drawer count and integrity without
reading or returning transcript bodies.

The launcher runs `materialize` before the real Codex CLI and finishes with `exec`, preserving argv, cwd, stdio, exit status, and signals. A refresh error may use a structurally valid private last snapshot; if `status` is not ready, launch fails closed with exit 78. Configure the underlying binary with `CCC_CODEX_REAL_CLI_PATH` (default `codex`), while `CCC_CODEX_CLI_PATH` points to the installed `ccc-codex` wrapper.

The Telegram Codex runtime invokes the same materializer before every `thread/start` or `thread/resume`. In `audience-scoped` mode, the bridge resolves the Telegram route to an opaque scope and owns a separate app-server with `CODEX_HOME` and `CODEX_SQLITE_HOME` fixed at `CCC_MEMORY_AUDIENCE_ROOT/<scope>/codex`. The materializer accepts scoped mode only when those paths, the private/shared scope label, and `CCC_CODEX_AUDIENCE_AUTH_MODE=keyring` all match exactly. Codex credentials must be provisioned in the operating-system keyring; ccc-node never copies `auth.json` or injects an access token. Session browsing remains disabled on the pooled runtime until browsing commands carry a route audience. `CCC_CODEX_MEMORY_MATERIALIZER_PATH` and `CCC_CODEX_MEMORY_BOOTSTRAP_TIMEOUT_SEC` control the thread-boundary bootstrap. `ccc-memory-check.sh --json` exposes the body-free result under `.codex`.

There is no Codex user-session A2A launch path in current ccc-node main. The #478 Codex distill backend is an isolated extraction boundary that intentionally ignores user config/rules and is therefore **not** routed through `ccc-codex`. Any future A2A worker that starts a user-facing Codex session must use the same wrapper/materializer contract.

### MemPalace with a local openai-compat embedding server (#3131)

MemPalace 3.12 can embed through any OpenAI-compatible `/v1/embeddings` server
(`embedding_model: "openai-compat"`, `embedding_api_url`, `embedding_api_model`),
for example a local llama.cpp `llama-server --embedding --pooling last`. Its
client sends up to 64 inputs per request with a fixed 120-second timeout and
sends every input whole. A CPU or small-GPU server cannot answer that in time,
and llama-server rejects an input longer than its context, so `sweep`, `mine`
and `repair` fail on such a palace.

`hooks/nunchi/mempalace_ef.py` runs the MemPalace CLI with that client tuned in
the running process only (the installed package is never edited). A node opts
in through its MemPalace `config.json` (the directory MemPalace resolves, e.g.
`~/.mempalace/config.json`) or the environment, which wins:

| config key | environment | meaning |
|---|---|---|
| `ccc_ef_timeout` | `CCC_MEMPALACE_EF_TIMEOUT` | seconds per embedding request |
| `ccc_ef_batch` | `CCC_MEMPALACE_EF_BATCH` | inputs per embedding request |
| `ccc_ef_max_chars` | `CCC_MEMPALACE_EF_MAX_CHARS` | embed only the first N characters; the stored drawer text is never cut |
| `ccc_ef_sweep_url` | `CCC_MEMPALACE_EF_SWEEP_URL` | a second embedding server used by `sweep` and `mine` only (loopback URL) |
| `ccc_ef_refresh_timeout` | `CCC_MEMPALACE_EF_REFRESH_TIMEOUT` | seconds one `mempalace-refresh.sh` run may take, 1-28800; replaces the 3300 s bound |

When any of them is set, `mempalace-refresh.sh` runs `sweep`, `mine` and
`repair-status` as `<interpreter from the mempalace shebang> -I mempalace_ef.py
…`. A node without these keys runs the stock CLI for `mine` and `repair-status`,
and an untuned but corrected `sweep` (see "Managed MemPalace refresh"). An
invalid value or an unreadable config makes the wrapper exit
2 and the refresh falls back to the stock CLI with a warning on stderr. Search
needs no tuning: a query is one short input. Re-indexing an existing palace is
a separate, one-off step (MemPalace's `repair rebuild-index` uses the same
client and cannot resume).

A CPU server that answers a search in seconds can still be too slow for a day of
transcripts: about 215 characters per second measured with four threads, against
1.0 million newly indexed characters on an average day and 2.2 million at the
peak (1.5 and 3 hours), so most daily sweeps hit the 3300 s bound. A longer
`ccc_ef_refresh_timeout` alone is enough when the node can spend those hours.
`ccc_ef_sweep_url` sends only the bulk work to a faster server that
runs the same model; searches keep using `embedding_api_url`. Transcripts are
private, so the URL must be loopback — reach a remote server through a tunnel you
opened on purpose. Before each sweep the wrapper embeds one fixed sentence on both
servers and switches only when the cosine is at least 0.99. A different model, an
unreachable server or any other doubt keeps the palace server and says so in the
sweep log. If the sweep server dies during a run, the remaining files fail, the
run is recorded as `error`, and the next run continues from each session's cursor.
Raise `ccc_ef_refresh_timeout` as well when several nodes share one sweep server
or when the sweep must be able to finish on the palace server. Mind the clock: a
running refresh counts as healthy for 26 hours, so a run that is still going at
the daily doctor sweep hides how it ends. With the 02:17 start and a 09:00 sweep
that is any run longer than about 6.5 hours.

### Recall hint for the verbatim layer (#3131)

A session can search past conversations (`gotgan.py search`), but agents rarely
choose to: a recall question ("the indexing we ran before — how far did it
get?") is answered from the Wiki and nunchi even when the transcript would
settle it. `hooks/recall-hint.sh` (`UserPromptSubmit`, after the skill router)
is the push side for that one decision. When the operator's own words carry a
recall cue (「지난번」, 「뭐였지」, 「전에 … 했던」, 「어제 … 했는데」, "last
time", …) it injects one line naming the search command. Nothing is searched or
invoked, and the Wiki-first order is unchanged.

It is on only where the gotgan store exists and its managed refresh finished
within the last 48 hours. It stays silent for unattended print runs
(`CLAUDE_CODE_ENTRYPOINT=sdk-cli`, unless `CCC_RECALL_HINT_UNATTENDED=allow`),
external events and fleet notices, text inside a Hande reply quote or a `>`
line, list items (an option sent back from a question card, a pasted work
order), and text over 700 characters.

The cues are conservative: 「배포 전에 확인해」 ("before X"), imperatives such
as 「전에 말해줘」 or 「기억해 둬」, and a bare 「있잖아」 ("that button, you
know") do not fire. They were set on 226 owner prompts that hold a past-tense
word, 27 of them real recall questions: the first version fired on 16 of the 27
and wrongly on 35 others, this one on 26 and wrongly on 2. On 6,022 older
prompts kept out of the tuning (two exclusions were added after reading them),
hints fell from 81 to 37, and about 16 of those were clear recall questions — so
expect roughly every second hint to be unneeded.

Ledgers are body-free: `state/recall-hint/hints.jsonl` (time, session, cue id,
tool kind) and `state/recall-hint/seen.json` (prompts scored per KST day).
`python3 ~/.claude/hooks/lib/recall_hint.py report [days] [--json]` joins them
with the transcripts: hints, search calls (gotgan, and MemPalace while its old
stores remain), calls within 30 minutes after a hint in the same session, and
the (session, time) list for a manual check of whether a result was used.
Sessions listed in `state/recall-hint/exclude-sessions.txt` (tool checks) are
left out. Kill switch: `CCC_RECALL_HINT=0` or `state/recall-hint/off`;
`CCC_RECALL_HINT=force` skips the store check.

Danso runs no Claude hooks, so the bridge does this step for it
(`bridge/core/danso_recall_hint.py`): before each Danso turn it runs the same
installed script on the owner's message and puts the line into that turn's
system-context file, after the question rule. The cues, store check, kill
switches and ledgers are the same; the ledger rows carry the session name
`danso`. The bridge keeps 1 KiB of the context file free for it, and any failure
means a turn without a hint. `report` reads Claude transcripts only, so count a
Danso session's searches from its journals.

### Managed gotgan refresh (#2331 P3-2)

`gotgan` (곳간) is nunchi's own verbatim store (`hooks/nunchi/gotgan.py`,
stdlib sqlite3 + FTS5, no model unless the node opts in to one, see below). How it ranks, how it compares with MemPalace
and how to measure a change: [gotgan-search.md](gotgan-search.md). Which store
the SessionStart dialectic and the weekly bench read is a per-node choice:

```bash
install-nunchi.sh --apply --verbatim-backend both      # MemPalace sweep + gotgan, side by side
install-nunchi.sh --apply --verbatim-backend gotgan    # gotgan only; the MemPalace sweep cron is not installed
install-nunchi.sh --apply                              # mempalace (default) — unchanged pre-#2331 behaviour
```

`CCC_NUNCHI_VERBATIM_BACKEND` in the installer's environment is equivalent to
the flag. `gotgan`/`both` add one managed cron line, hourly at `:27`. (#2850
made both refreshes daily because of MemPalace's cost, 43 to 222 s a run; a
gotgan run with nothing new takes 0.03 to 0.2 s, so #3327 made it hourly again
and left the MemPalace sweep at `02:17`.) It runs
`hooks/nunchi/gotgan-refresh.sh <provider> <transcript-dir>` under the same
discipline as the MemPalace refresh: `nunchi.mode` gate (not with
`--gotgan-only`), single-flight
`flock`, hard `timeout` (`CCC_NUNCHI_GOTGAN_REFRESH_TIMEOUT_SEC`, default
1500 s), owner-only body-free status at `$NUNCHI_HOME/gotgan-refresh.status.json`
(`state`, `exit_code`, `chunks_added`, `bytes_read`, `files_pending`). A
hand-installed `# nunchi:gotgan-shadow` line (the hub node's shadow lane from
2026-10-16) is retired when the managed line is installed; `--remove` and a
re-apply without the flag leave hand lines alone.

The choice is materialized twice so it survives replay and reaches the hook
path: `--verbatim-backend X` is written into the install record (a
self-update replay that omitted it would silently drop the lane), and
`$NUNCHI_HOME/verbatim-backend` holds the value for `nunchi.py`, whose
`verbatim_backend()` resolves env → file → `mempalace`. The bench cron line is
stamped with `CCC_NUNCHI_VERBATIM_BACKEND` so the weekly sheet scores what
SessionStart reads. `install-nunchi.sh` status prints
`verbatim_backend: <value> gotgan_cron=<n> gotgan_db=<bytes>`.

Memory bound: one `gotgan.py index` run consumes at most `GOTGAN_RUN_BYTES`
of new transcript bytes (default 64 MiB, floor 1 MiB; pin a smaller budget on
Termux, where the process RSS ceiling is 2.0 GB, with
`install-nunchi.sh --gotgan-run-bytes N` or `GOTGAN_RUN_BYTES` in the
installer's environment — either way the value is recorded in the install
record, so a self-update replay keeps it, #2475). The per-file byte offset resumes where the previous
run stopped, so a first index on a node with years of rollouts drains across
hourly runs — `files_pending > 0` in the status means the backlog is still
draining, not that the lane is stuck. A transcript that has to be read again
from the start is read whole or not at all: it keeps its stored rows until a
run has room for it, and one larger than a whole budget is read in its turn
anyway, line by line. `CCC_NUNCHI_GOTGAN_PYTHON` (or `--gotgan-python /abs/path`) pins the
interpreter; otherwise `~/.venv-gotgan/bin/python` is used when present, else
the harness `python3`. Any Python 3 with SQLite FTS5 will do: since schema 2
(#3294) gotgan loads no vector model, because the static vectors it used to
store did not improve any measured result.

Vector score (#3326, off by default): on a node that runs an embedding server,
`install-nunchi.sh --gotgan-vector-url http://127.0.0.1:PORT` (with
`--verbatim-backend gotgan|both`) makes the refresh store one vector per
message and a search use it. The value goes to `$NUNCHI_HOME/gotgan-vector-url`
and into the install record. Only an `http://` address of the same machine is
accepted, because transcripts are private. A run embeds until 60% of the
refresh time limit is used and the next run goes on from there. The status file
gains `vectors_added`, `vectors_pending` and `vectors_state` (`ok`,
`no-answer`, `bad-setting`). When the server does not answer, the refresh still
succeeds and searches use words only; the memory check then reports
`gotgan-vectors-error` on a node whose only store is gotgan. Server settings,
cost and measurements: [gotgan-search.md](gotgan-search.md#vector-score-3326-optional).

Index-time exclusions: Codex writes its harness injections into the rollout
as user turns (`# AGENTS.md instructions`, `<codex_internal_context>`,
`<recommended_plugins>`, `<environment_context>`, `<user_instructions>` …);
they are dropped the same way the nunchi feed prompt and the synthesis
self-prompts are. `gotgan.py prune` removes rows an older indexer admitted
and is idempotent — run it once after upgrading a node that already carried a
gotgan store.

## Operating rules

- Startup injection is fail-open and no-network.
- SessionStart local-hot retrieval is read-only and has an inner deadline controlled by `CCC_MEMORY_SEARCH_TIMEOUT_SEC` (default 3 seconds, capped at 10 below the outer 15-second hook limit). A timeout drops only local-hot results; bounded MEMORY/USER/cache/resume blocks still inject.
- Background refresh uses single-flight locking and should not block the interactive session.
- The managed warmer may still run every 30 minutes so Family Wiki stays current.
  A successful or empty Wiki prefetch is reused for `CCC_WIKI_CACHE_MAX_AGE_SEC`
  (default 21600 seconds) while its task query is unchanged; fresh skips do not
  advance `refreshed_at`. `CCC_WIKI_FORCE_REFRESH=1`, a material task change, or
  expiry forces the next prefetch.
- Diagnostics should report counts, statuses, paths, and cache ages only; do not print memory snippets or secrets in fleet reports.
- On Termux, use `${TMPDIR:-$HOME/tmp}` for scratch and keep state under the user's writable home/state directory.

## Local-memory rollback head

Claude and Codex commit `memory-facts.jsonl` plus `resume.md` through the same
local transaction implementation. Each changed state directory keeps one
undoable head under `memory-rollback/`:

- `HEAD` contains an opaque action id.
- `actions/<id>/` contains owner-only (`0700`/`0600`) pre-images and a
  body-free manifest.
- `ledger.jsonl` records bounded actor/tool/target/diff/session-hash metadata;
  memory bodies, raw session/thread ids, and tokens are never copied into it.

Commit recovery is state-machine based. An interrupted prepared commit is
either completed when both targets are already at their post-image, or restored
to both pre-images when the targets are mixed. Interrupted undo resumes from a
durable `undoing` state. An unknown target hash stops recovery without
overwriting either file.

Only the latest committed head is undoable. A newer autonomous action, a manual
edit, an unsafe owner/mode, a symlink/hardlink, a missing/corrupt pre-image, or
any post-image mismatch makes rollback fail closed. A successful repeated
request is an idempotent `already-rolled-back` no-op. A new commit marks the
previous head `superseded` and removes its body-bearing snapshots, so retained
rollback content is bounded to one action per state directory.

The rollback entry point is manual-only; no hook, cron, Telegram command, or
provider call invokes it automatically:

```bash
state="${CCC_STATE_DIR:-$HOME/.claude/state}"
action_id="$(tr -d '\n' < "$state/memory-rollback/HEAD")"
python3 "${CCC_CLAUDE_DIR:-$HOME/.claude}/hooks/ccc_local_memory_transaction.py" \
  rollback --state-dir "$state" --action-id "$action_id"
```

Audience-scoped memory uses a separate state directory and rollback head for
each opaque private/shared scope. The operation affects local memory only; it
does not undo a Wiki candidate.

## Provider-neutral distill contract and extractor backends

The write-back path is intentionally staged. The provider-neutral boundary
accepts an already bounded `CodexTranscriptSnapshot`, redacts credential-like text,
serializes deterministic input, and validates a strict versioned result.
The `CodexTranscriptSnapshot` class and `codex-distill-extraction-v1.schema.json`
filename are retained as compatibility names; their accepted source-provider enum
and runtime composition are provider-neutral.

`CCC_MEMORY_DISTILL_PROVIDER` defaults to `auto`: Claude, Codex, and Piri use
the same runtime family as the main bridge session. Set it to `claude`, `codex`,
or `piri` for an explicit extractor override, or `off` to disable the shared
snapshot/extraction workers. The source runtime remains recorded separately in
provenance; swapping the extractor never rewrites the conversation provider.
Claude and Piri extractors run as ephemeral tool-free CLI processes with session,
extension/skill, prompt-template, and project-context discovery disabled where
the CLI supports those controls. They receive only canonical bounded/redacted JSON
on stdin and must return the same strictly parsed v1 result.

`CCC_MEMORY_DISTILL_CHECKPOINT_TURNS`,
`CCC_MEMORY_DISTILL_CHECKPOINT_BYTES`, and
`CCC_MEMORY_DISTILL_CHECKPOINT_AGE_SECONDS` configure opt-in write-back
checkpoint gates; all default to `0` (disabled). When multiple gates are
enabled, the first boundary reached after a completed turn records a durable
journal job. Snapshot and extraction work remain asynchronous. The older
`CCC_CODEX_DISTILL_CHECKPOINT_*` names remain compatibility fallbacks.

`CCC_MEMORY_DISTILL_MODEL` (default `provider-default`) identifies the isolated
extractor model; for Piri this preserves the node's configured Kimi/GLM default.
For Claude, `provider-default` resolves to the bridge's `ANTHROPIC_MODEL` and
is passed to the extractor as an explicit `--model` (#2723): the extractor's
trimmed environment drops `ANTHROPIC_MODEL`, so without the argument it ran on
`~/.claude/settings.json`'s `model` while the accounting receipt named the
bridge model. Per-model limit wording such as "You've reached your <model>
limit" is classified as `distill_quota_exhausted`, which trips the provider
cooldown instead of spending every attempt as `distill_nonzero_exit`.
`CCC_MEMORY_DISTILL_TIMEOUT_SEC` defaults to 120 seconds and is hard-bounded to
1–600. The older `CCC_CODEX_DISTILL_MODEL` and
`CCC_CODEX_DISTILL_TIMEOUT_SEC` values remain compatibility fallbacks when the
effective extractor is Codex. Each completed provider attempt appends body-free accounting to its
journal record: model, bounded snapshot bytes, duration in milliseconds, and
the conservative maximum-token estimate reserved by the shared #388 usage
meter. This estimate is not actual provider token usage. The provider-specific
`CCC_USAGE_BUDGET_TOKENS_CLAUDE`, `CCC_USAGE_BUDGET_TOKENS_CODEX`, or
`CCC_USAGE_BUDGET_TOKENS_PIRI` value must be finite and greater than zero for
the effective extractor. A zero budget now fails closed for provider-neutral
distill; `CCC_MEMORY_DISTILL_ALLOW_UNBOUNDED=1` is an explicit, discouraged
escape hatch. Enforce defers autonomous extraction before claim/provider
execution without blocking interactive turns.

The Codex/Piri/Danso skill-candidate collector reads the same snapshots and
applies the same gate: without usage metering and a finite
`CCC_USAGE_BUDGET_TOKENS_<PROVIDER>` it is not composed and logs
`Skill-candidate collection disabled: ...` once at startup, unless
`CCC_MEMORY_DISTILL_ALLOW_UNBOUNDED=1`. A provider-started collector attempt
keeps its worst-case reservation even when it fails, so each job is
quarantined after 5 consecutive failed attempts: its body-free
`.retries/<job_id>.json` record (`error_code`, `exit_status`, `attempts`) is
marked `quarantined` and the job is never retried or reserved again. Delete
that record to requeue the job once the underlying failure is fixed.

The legacy and bridge paths share
`${CCC_STATE_DIR:-~/.claude/state}/distill.disabled` as a global off-switch.
Provider stderr is captured only in a bounded owner-only tempfile, classified
as authentication, quota, rate-limit, or model availability, and then deleted;
its body never reaches logs or journals. Those classes trip an owner-only
provider+model cooldown (`CCC_MEMORY_DISTILL_PROVIDER_COOLDOWN_SEC`, default
3600 seconds). Other retryable failures use durable exponential retry-after
from `CCC_MEMORY_DISTILL_RETRY_BACKOFF_BASE_SEC` (300 seconds) up to
`CCC_MEMORY_DISTILL_RETRY_BACKOFF_MAX_SEC` (21600 seconds). Each journal job is
bounded by `CCC_MEMORY_DISTILL_MAX_ATTEMPTS` (5), and each scheduler sweep is
bounded by `CCC_MEMORY_DISTILL_MAX_JOBS_PER_SWEEP` (1).

- `bridge/memory/distill_extraction.py` contains the input/output models,
  `DistillBackend` protocol, privacy gates, canonical input serializer, strict JSON
  parser, and body-free diagnostics.
- `schemas/codex-distill-extraction-v1.schema.json` is the checked-in provider output
  schema. Every object rejects additional properties. Facts are capped at 12
  (historically serialized under the `honcho` key — the name outlived the
  retired Honcho sink, #1436), Wiki candidates at 3, Wiki paths are limited to
  relative `pages/team/...`, `pages/nodes/...`, or `pages/log.md` targets, and
  resume/evidence fields are bounded.
  Each fact carries a required-but-nullable `because` (#1264): extractors set
  it to the transcript-supported one-sentence reason for every `kind=decision` fact
  — a decision without its why gets blindly re-litigated or blindly obeyed (weekly
  bench q7 measured a decision whose reason survived only in the Wiki). The parser
  remains compatible with persisted pre-#1264 output where the key is absent, but
  every live provider backend rejects such a decision, and the provider-neutral
  worker rechecks the contract before any sink. The legacy
  hook/feed path declares `decision_reason_contract=required-v1`; nunchi then skips
  a violating decision with a body-free count instead of adding new G5 review debt.
  Legacy unmarked payloads remain flag-not-reject so old evidence stays readable.
- `CCC_WIKI_MEMORY_ENABLED=0` must be represented to the parser as Wiki-disabled; any
  non-empty `wiki_candidates` result then fails closed.
- Transcript text remains untrusted data. Credential-like content is redacted before
  canonical input serialization, while credential-like or directive-like durable
  output is rejected.
- `bridge/memory/codex_exec_backend.py` implements the isolated provider adapter. It
  launches `codex exec` with `--ephemeral`, `--ignore-user-config`, `--ignore-rules`,
  `--sandbox read-only`, an empty private cwd, checked-in output schema, canonical
  redacted stdin, a minimal allowlisted environment, bounded timeout/cancellation,
  process-group termination, and an owner-only output file. Provider stdout/stderr and
  output bodies are never exposed through errors.
- `bridge/memory/runtime_cli_backend.py` implements equivalent ephemeral,
  tool-free Claude and Piri adapters, while
  `bridge/memory/distill_backend_factory.py` resolves `auto` and explicit
  overrides without changing the contract or sinks.
- `bridge/memory/distill_worker.py` claims only completed snapshots, invokes the
  provider-neutral backend behind a fenced extraction lease, and atomically persists
  one strictly validated result or a body-free retryable/terminal failure. Concurrent
  duplicate workers are idempotent, cancellation remains retryable, and stale leases
  resume at extraction without re-reading the user thread.
- The bridge lifecycle schedules bounded snapshot, extraction, audience-routed
  local/resume, and Wiki-candidate workers from the durable journal. Session reset,
  explicit, opt-in checkpoint, and bounded shutdown triggers are supported. The
  Wiki worker is composed only when the fleet Wiki policy is enabled and writes one
  immutable owner-only record per job. Legacy unscoped jobs remain under
  `${BOT_DATA_DIR}/wiki-candidates/<job-id>.json`; audience-routed jobs are physically
  partitioned under `${BOT_DATA_DIR}/wiki-candidates/<opaque-scope>/<job-id>.json`
  and contain explicit `memory_audience` and opaque `memory_scope` labels. Records
  otherwise contain only the strict candidate fields plus hashed provenance and
  remain `review_status=pending`; raw Telegram identities are never serialized. In
  audience-scoped mode, the worker fails closed on a legacy job with no route instead
  of placing it in the global queue. This
  path never invokes `wiki-agent`, writes a Wiki page, creates a branch/PR, or merges.
  Empty candidate sets complete without a queue record.
- A completed audience-local sink write refreshes that scope's derived SQLite
  index with the installed `ccc-memory-index.sh` before the journal marks the
  local stage done. The bounded subprocess receives only local path/policy
  variables, disables Wiki and optional embedding commands, suppresses
  output bodies, and retries safely after a partial fact commit. This makes a
  newly distilled durable fact available to the immediately following scoped
  Codex materialization without waiting for the next background refresh.
- `scripts/ccc-memory-check.sh --json` reports the journal aggregate under
  `.writeback_queue` without reading any body into its output. It includes queue
  status, valid/pending/invalid counts, journal and snapshot bytes, oldest age,
  retry-attempt counters, and main/local/Wiki status counts. `active` means healthy
  work remains, `settled` means all valid jobs are terminal-successful,
  `degraded` means a retry/failure or unsafe/malformed record was observed, and
  `missing`/`empty` distinguish an uninitialized queue from an initialized queue
  with no jobs. Both memory and distill checks use the shared
  `claude/hooks/lib/distill-journal.sh` selector under
  `${BOT_DATA_DIR:-${PROJECT_ROOT:-$PWD}/.telegram_bot}`: `danso-distill-journal`
  for Danso, `distill-journal` otherwise. Provider selection reads
  `CCC_AGENT_PROVIDER` first, then the bridge `.env` (or `CCC_BRIDGE_ENV_FILE`)
  without sourcing it, using the same resolver as nunchi feeds. Plain and
  `export` assignments are supported; a known source checkout's `bridge/.env`
  supplies the fallback (setup's `self-update.repo` identifies that checkout
  for installed hooks). A nonempty
  `CCC_DISTILL_JOURNAL_DIR` overrides that selection. Memory JSON exposes
  `.journal_selection`; distill JSON exposes path, status and reason under
  `.provider_neutral`. Missing and unsafe roots are reported explicitly;
  diagnostics never initialize the queue.
  Its `.writeback_queue.accounting` aggregate reports accounted attempts,
  turn bytes, duration, conservative maximum-token estimates, and safe model
  counts without emitting transcript, extraction, route, or error bodies.
- **Every channel journal, and orphaned ones (#2720).** The selector above
  sees one journal, and `BOT_DATA_DIR` exists only inside a bridge session. Run
  from ssh, cron or a fleet sweep it falls back to `~/.telegram_bot`, so on a
  node that retired Telegram a failing hande/Matrix journal went unseen.
  `.writeback_journals` therefore lists every `distill-journal` /
  `danso-distill-journal` under `BOT_DATA_DIR`, `~/.telegram_bot`,
  `~/.ccc-matrix`, `~/.ccc-hande` and `$PROJECT_ROOT/.telegram_bot` (the
  locations `ccc_doctor.py` and nunchi `ingest-cron.sh` scan). Each entry has
  `owner`: `live` when the frontend's `health.json` in that data dir is at most
  `CCC_CHECK_JOURNAL_LIVE_SEC` (default 3600) seconds old, `orphaned` when it is
  older or missing, `override` under `CCC_DISTILL_JOURNAL_DIR` (judged like
  live). No bridge retries or prunes an orphaned journal, so its leftovers show
  `status: orphaned` (the raw queue verdict stays in `queue_status`) instead of
  `degraded`; `.writeback_queue` carries the same `owner`/`queue_status`/
  `health_age_seconds` fields. The rollup `.writeback_journals.status` is
  `degraded`/`active` from live journals first, then `orphaned`, `settled`,
  `empty`, `missing`, with `live`, `orphaned`, `live_degraded` and
  `orphaned_with_jobs` counts. Fleet checks should read
  `.writeback_journals.status`. Clear orphaned leftovers with
  `DistillJournal.prune_terminal_jobs` after a backup; the diagnostic itself
  never writes.
  `scripts/ccc-distill-check.sh` uses the same candidate list and owner rule
  (shared `ccc_check_distill_journal_owner` in `distill-journal.sh`):
  `.provider_neutral.journals[]` carries per-journal `owner`,
  `health_age_seconds` and `total`/`ready`/`retryable`/`done`/`terminal`, and
  `.provider_neutral.live_terminal` / `.orphaned_terminal` split terminal
  extraction failures into real write-back loss and orphaned leftovers. The
  single-journal fields (`journal`, `total`, `terminal`, …) are unchanged.

## Useful commands

- `scripts/ccc-memory-check.sh` — body-free read snapshot and write-back queue health.
- `scripts/ccc-memory-index.sh` — local index rebuild/update.
- `scripts/ccc-memory-query.sh` / `scripts/ccc-memory-search.sh` — query/explain recall behavior.
- `scripts/ccc-memory-eval.sh` — no-network smoke/golden/scenario checks.

### Codex feed receipts and transcript compatibility

The nunchi Codex cron feed reads native `response_item` user/assistant text
messages, with legacy `event_msg` fallback, excluding tool output and reasoning.
It reads at most a 4 MiB tail and extracts at most 60 messages/40,000 characters.
Extractor sessions are ephemeral and historical feed prompts are excluded.

`codex-receipts.jsonl` records the source fingerprint only after successful
extraction and ingest (or a successfully read short/empty source). An unchanged
stored file is skipped; appended or replaced files are eligible again. Failures
retry after ten minutes, at most three times per unchanged fingerprint. Source
changes during extraction are not acknowledged. The per-run limit defaults to
three and is capped at twenty. Old `codex-seen` is preserved as historical
evidence: recently modified files are reconsidered for seven days by default;
`NUNCHI_FEED_REPLAY_DAYS` controls that bounded migration window. Older history
is not automatically replayed. Receipts and locks reject symlinks and use 0600.

The Codex-only compatibility/receipt helpers were selected from the broader
PR #1912; this does not adopt its Piri, Danso, journal mirror or Jev review changes.
