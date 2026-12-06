# Session log search — agent-queryable raw transcripts (design, #3039)

Status: P0 design (#3040) and P1 index (#3041) merged; P2 `session-log` MCP in progress (#3039). P3 pilot and P4 provenance are not started. Default for
every knob below is **off**; the first rollout is a two-week pilot on one
node (a Termux pilot node). Owner approval 2026-12-06: 「ccc-node 이슈 등록 + 1번 설계
PR(초안): gotgan 확장 — 공구 호출·결과 색인(비밀값 필터), 하위 에이전트
포함, 읽기 전용 MCP 4종, 공융 한 노드 시범」 and 「2번: nunchi·distill 사실에
원본 대화 기록 ID·줄 번호 달기 — 1번과 같은 이슈 안 후속 단계」.

## 1. Problem

ccc-node keeps every Claude/Codex/Piri transcript on disk, but an agent
cannot search its own past directly. Memory is weighted toward
**compress-ahead** layers: Session Distiller facts, nunchi judging/journal
feeds, and the bounded SessionStart injection (`docs/memory.md`). The one
raw-transcript index, gotgan (#2331), is read only by `nunchi.py dialectic`,
which agents called 4 times in 28 days across 12 nodes (#2850).

Measured on the pilot node (Termux), 2026-12-06 (`~/.claude/projects`, read-only scan):

| Quantity | Value |
|---|---|
| Transcript files | 164 (41 under `subagents/`) |
| JSONL lines | 83,177 |
| Raw characters | 530 M |
| Conversation text blocks | 11.7 M chars |
| `tool_use` blocks | 9.9 M chars |
| `tool_result` blocks | 207.5 M chars, of which **20.8 M** are text (12,600 results; 1,611 over 3 KB). The rest is mostly image/base64 and JSON framing |
| `thinking` blocks | 18.4 M chars |
| Text if each tool result is capped at 1 / 2 / 3 KB | 6.3 / 9.3 / 11.3 M chars |

**The failure that motivated this (2026-12-06).** A fleet board asked which
node had authored seven draft PRs, all opened by the shared bot
account. No memory layer could answer. The answer came from hand-run `grep`
over the JSONL files, and the decisive evidence (`gh pr create …` commands and
the PR URLs they printed) lived in **tool calls and tool results**, the
part gotgan never indexes. The first grep returned nothing because the
branch names sat inside JSON-escaped strings. Subagent transcripts had to be
located separately.

**External reference.** Hatchery, *The bitter lesson for agent memory*
(2026-12-02, https://hatchery.build/blog/the-bitter-lesson-for-agent-memory)
reports that letting an agent run FTS5 and read-only SQL over its own
immutable event log matched or beat specialised memory systems on
DolphinBench, LongMemEval and BEAM, and that sleep-time wiki consolidation
added nothing on the strongest models (Opus 5.5: −0.011). It proposes a
hierarchy of derived views over the log: L0 hot cache (zero hops), L1 index
of high-scent pointers (one hop), L2 the lossless log. These are
vendor-reported results with no outside replication. This design uses the
direction, not the numbers.

## 2. Mapping onto ccc-node

| Tier | ccc-node today | After this design |
|---|---|---|
| L2 event log | `~/.claude/projects/**/*.jsonl` (+ Codex/Piri rollouts) | unchanged — the transcripts stay the source of truth and are never rewritten |
| L1 index | gotgan v1: text only, dialectic-only reader | **sessions index** (gotgan schema v2): text + tool calls + capped tool results, turn coordinates, subagent lineage, exposed to the agent through MCP |
| L0 hot cache | SessionStart snapshot (MEMORY.md, nunchi, Wiki prefetch, distill facts) | unchanged in this issue; each fact gains a turn pointer back into L2 (P4), so a doubtful fact is one `sessions_read` away from its source |

Compress-ahead layers stay as they are. Whether to slow them down is a
separate decision after the pilot measurements (§8).

## 3. Index (P1) — gotgan schema v2

### 3.1 New file, not an in-place migration

v1 deduplicates on `sha256(path, seq, role, body)` where `seq` counts kept
messages. Adding tool rows changes `seq` for every later message, so an
in-place upgrade would duplicate rows. The v2 index is a **new derived file**
(`$NUNCHI_HOME/sessions.db`, `0600`) built from scratch. It is disposable by
construction: deleting it loses nothing, and the next run rebuilds it from L2.
v1 `gotgan.db` keeps serving dialectic until a later decision retires it.

### 3.2 Schema

```sql
CREATE TABLE sessions(
  session TEXT PRIMARY KEY,       -- Claude sessionId / Codex id / Piri file id
  provider TEXT, path TEXT,       -- transcript file (L2 locator)
  parent_session TEXT,            -- set for subagent transcripts
  agent_id TEXT,                  -- subagents/agent-<id>.jsonl
  cwd TEXT, first_ts TEXT, last_ts TEXT, turns INTEGER);
CREATE TABLE turns(
  id INTEGER PRIMARY KEY,
  session TEXT, line INTEGER,     -- 1-based JSONL line number in `path`
  byte_offset INTEGER,            -- start of that line, for O(1) re-read
  uuid TEXT,                      -- record uuid when the provider has one
  ts TEXT,
  kind TEXT,                      -- text | tool_use | tool_result
  role TEXT,                      -- USER | AGENT | TOOL
  tool_name TEXT,                 -- Bash, Read, mcp__…; NULL for text
  is_error INTEGER,               -- tool_result.is_error
  truncated INTEGER,              -- 1 when the indexed body was capped
  body TEXT,                      -- redacted, capped (§3.3)
  hash TEXT UNIQUE);              -- sha256(session, line, kind, block_index)
CREATE VIRTUAL TABLE turns_tri USING fts5(body, content='turns', content_rowid='id', tokenize='trigram');
CREATE VIRTUAL TABLE turns_bi  USING fts5(grams);   -- Hangul bigrams, same as v1
CREATE INDEX turns_session_line ON turns(session, line);
```

Search reuses v1's ranking unchanged: trigram + Hangul-bigram phrase
lexical ranks, optional model2vec vectors, reciprocal-rank fusion, a small
recency tie-breaker, and particle stripping (`gotgan.terms()`, #2896).

### 3.3 What is indexed

| Block | Indexed body | Why |
|---|---|---|
| user / assistant `text` | full, up to the v1 `MAX_BODY` (4,000 chars) | same as v1 |
| `tool_use` | tool name + compact JSON input, capped at 2,000 chars | commands, paths, branch names and PR numbers are the highest-scent tokens in the log |
| `tool_result` | **head 1,536 + tail 512 chars** of the text part (`truncated=1` when cut); images and binary dropped | URLs, SHAs and exit lines cluster at the ends. The full text stays readable through `sessions_read` from L2 |
| `thinking`, `<system-reminder>`, `isMeta`, harness preambles | **never** | unchanged v1 exclusions |

Estimated index text is about 31 M chars on the pilot node (11.7 M text + 9.9 M
tool calls + 9.3 M capped results). **Measured with P1 (#3041, 2026-12-07,
164 files / 546 MB):** first full build 37.5 s, peak RSS 265 MB, index
109 MB, 28,405 turns (2,138 capped results), incremental refresh 0.1 s,
search ~125 ms. A shape audit of every stored body found 0 raw tokens or
keys.

### 3.4 Secret handling — redact before anything is stored

- Every body passes through the canonical credential patterns of
  `bridge/utils/redaction.py` (`redact_credentials`) **before** insert and
  before it is returned to a caller. Hooks install separately from the
  bridge, so the patterns are vendored next to gotgan, as jev already does
  (`claude/hooks/jev/jevlib/redact.py`). A parity test fails CI if the two
  pattern sets diverge.
- Additional tool-aware drops: a `tool_result` for `Read` on a path that
  matches a new secret-path deny list (`*.env`, `*.secret`, `id_*`,
  `credentials*`, `.netrc`, `/proc/*/environ`) is indexed as the marker
  `[SECRET_PATH_OMITTED]` only.
- Values typed into a device or browser (adb `input text`, CDP
  `insertText`) can be passwords or 2FA codes with no recognisable shape.
  They are replaced by `[TYPED_INPUT]` in both the index and read-backs;
  the surrounding command stays searchable.
- Env-style (`MEMO_PASSWORD=…`) and URL-userinfo secrets keep the variable
  name or user and lose only the value, so "where did I see
  `MEMO_PASSWORD`" still has an answer. The canonical `password[:=]` rule
  misses underscore-joined names.
- `sessions_read` applies the same redaction to L2 text on the way out. The
  raw JSONL is never returned verbatim.
- Nothing leaves the node: local SQLite, no network, no embedding API.

### 3.5 Subagents and lineage

Claude stores subagent runs under
`<project>/<parent-session>/subagents/agent-<id>.jsonl`. The indexer records
`parent_session` and `agent_id` from the path, so a search hit inside a
subagent can be traced to the conversation that spawned it, and
`sessions_list` can show the tree.

### 3.6 Freshness without hourly cost

#2850 moved verbatim refresh to once a day because hourly sweeps cost
~32,300 s/day fleet-wide for 4 reads. v2 keeps the daily cron as a backstop
and adds **catch-up on read**. Before answering, `sessions_search` indexes
unread bytes of recently modified transcripts (per-file byte offsets, as in
v1), capped by `CCC_SESSION_LOG_CATCHUP_BYTES` (default 8 MiB) and
`CCC_SESSION_LOG_CATCHUP_SEC` (default 3 s). The current conversation is
therefore searchable without a background loop, and cost scales with use. The
existing `GOTGAN_RUN_BYTES` bound and single-flight lock apply.

## 4. MCP server (P2) — `session-log`, four read-only tools

A stdlib-only server, `bridge/core/session_log_server.py`, reuses the
`mcp_stdio.py` scaffolding shared by `family-skills` and `family-ops`.

| Tool | Arguments | Returns |
|---|---|---|
| `sessions_list` | `since`, `until`, `provider`, `include_subagents` (default true), `limit` (≤200) | sessions with id, parent, agent id, cwd, first/last ts, turn count |
| `sessions_search` | `query`, `n` (≤20), `session`, `kind` (`text`/`tool_use`/`tool_result`/any), `tool_name`, `since`, `until` | ranked snippets (≤300 chars each) with `session`, `line`, `uuid`, `ts`, `kind`, `tool_name` |
| `sessions_read` | `session`, `from_line`, `to_line` (window ≤80 lines), or `uuid` + `context` | the turns re-read **from L2** by byte offset: redacted, thinking/reminders stripped, each tool result capped at `max_chars` (default 4,000, ≤16,000) |
| `sessions_query` | `sql` | read-only SQL over the `sessions` and `turns` tables (≤500 rows, 2 s) |

`sessions_query` safety:
- Opens the database `mode=ro` with `PRAGMA query_only=ON`.
- An `sqlite3` authorizer denies everything except `SELECT`/`READ` on the
  two tables and their FTS shadows: no `ATTACH`, no `PRAGMA` writes, no
  `load_extension`.
- A progress handler stops queries at the time cap.
- Output is redacted again before return.

Access policy is copied from `family_mcp.py` and is enforced on every
`tools/call` from the server's own environment, never from arguments:
- owner-operator sessions only;
- refused for shared-audience sessions and for
  `CCC_NODE_ISOLATION_PROFILE=external`;
- refused when `CCC_SESSION_LOG_MCP` is not `1`.

Registration uses the same two paths as `family-ops`: a `claude/mcp-setup.sh`
`add_if_changed session-log …` line behind the flag, and explicit injection
in `family_mcp.py` for `setting_sources=[]` owner profiles.

The server stays **discoverable**. #2850 showed that a capability reachable
only through a CLI subcommand goes unused, so these appear in the tool list
of every eligible session. One line in the existing memory system-prompt
block tells the agent to search its own log before saying it doesn't know
something from a past session.

## 5. Provenance (P4) — turn coordinates on stored facts

- **nunchi**: `_source_refs()` (#1264 P1-3) already writes
  `{"type":"session"}` and `{"type":"transcript"}` (5,841 of 6,271 facts on
  the pilot node). P4 adds `{"type":"turn","session":…,"line":…,"uuid":…}` for the
  turn range the extraction read, taken from the same transcript slice the
  extractor was given (no model trust). `_why_refs()` (the existing
  `source_refs` renderer) shows it as `sessions_read <session> <line>`.
- **distill**: `memory-facts.jsonl` carries `source.thread_hash`, which is
  `sha256(session_id)` (`bridge/memory/claude_snapshot.py`). P4 adds
  `source.session_id` and `source.turn_range` at write time. For existing
  facts, `sessions_list` resolves a hash by hashing known session ids.
- Pointers are evidence, not truth: a fact whose source turn says otherwise
  is a contradiction for nunchi's existing review path, not an automatic
  rewrite.

## 6. Configuration

| Variable | Default | Meaning |
|---|---|---|
| `CCC_SESSION_LOG_MCP` | `0` | register/serve the `session-log` MCP |
| `CCC_SESSION_LOG_INDEX` | `0` | build `sessions.db` (daily cron + catch-up on read) |
| `CCC_SESSION_LOG_RESULT_HEAD` / `_TAIL` | `1536` / `512` | tool-result chars kept in the index |
| `CCC_SESSION_LOG_CATCHUP_BYTES` / `_SEC` | `8388608` / `3` | per-call catch-up bound |
| `GOTGAN_RUN_BYTES` | 64 MiB | per-run indexing bound (unchanged) |

`install-nunchi.sh --session-log` records the choice in the install record,
so a self-update replay keeps it (the #2475 lesson).

## 7. Pilot (P3) — one Termux node, two weeks

Turn on both flags on the pilot node only. Status goes to a body-free
`$NUNCHI_HOME/sessions-index.status.json` plus per-call counters (tool,
latency, hit count; no query text).

| Measure | Pass line |
|---|---|
| First full build | finishes within the run-bytes budget over ≤3 daily runs; peak RSS ≤ 300 MB |
| Index size | ≤ 250 MB |
| `sessions_search` latency | p50 ≤ 1 s, p95 ≤ 3 s including catch-up |
| Use | agent-initiated calls ≥ 10 over the pilot (dialectic baseline: 4 in 28 days across 12 nodes) |
| Answerability | the 12-06 authorship question and 5 owner-picked past-session questions answered from the tools alone |
| Secret check | a seeded fake credential in a test transcript never appears in index rows or tool output |

Fleet rollout, retiring v1 gotgan/MemPalace, and slowing distill or nunchi
judging are separate decisions taken with these numbers.

## 8. Not doing

- Deleting or summarising L2 transcripts, or replacing them with facts.
- Indexing full tool-result bodies (207.5 M chars). Capped index plus
  on-demand L2 reads instead.
- Write tools, external embedding APIs, graph databases (same line as #2885).
- Cross-node search. Each node indexes only its own transcripts.
- Changing SessionStart injection in this issue.

## 9. Open questions for review

1. Is head 1,536 + tail 512 the right default, or should `Bash` results
   keep a larger tail (exit status and URLs)?
2. Should Codex `reasoning` summaries (not hidden thinking) be indexed as
   `text`?
3. Does the pilot also need a Codex node, or is a Claude-only pilot enough
   for the go/no-go?
