# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Telegram bot that integrates with Claude Code SDK to run Claude Code sessions and skills from Telegram. Written in Python 3.11+, fully async.

## Code Style

- All code, comments, variable names, shell messages, and log strings must be in **English**
- Bot preset strings (command responses, status messages, error prompts) should be kept **minimal and in English**
- The LLM (Claude) handles language adaptation naturally based on the user's conversation language — no hardcoded i18n needed

```bash
# Setup
python3 -m venv venv && source venv/bin/activate && pip install -r requirements.txt

# Run (foreground, default)
./start.sh --path /absolute/path/to/project

# Run (daemon/background)
./start.sh --path /absolute/path/to/project -d

# Debug mode (verbose logging + chat file logging)
./start.sh --path /absolute/path/to/project --debug

# Direct Python invocation
python -m telegram_bot --path /absolute/path/to/project --debug

# Lifecycle
./start.sh --path /path --status
./start.sh --path /path --stop
./start.sh --path /path --restart     # atomic stop→start→verify (add -d; exit 3 if managed, 5 if called from the bridge tree)
./start.sh --path /path --install    # macOS launchd auto-start
./start.sh --path /path --uninstall
```

Tests use Python `unittest` under `tests/`.

## Architecture

```
__main__.py          CLI entry → parses --path/--debug → calls bot.run()
    │
core/bot.py          TelegramBot — command handlers, access control,
    │                permission gating, response formatting, message queuing
    │
core/project_chat.py ProjectChatHandler — per-user long-lived Claude SDK
    │                streams, message queueing, tool permission callbacks,
    │                response processing, session history browsing
    │
core/streaming.py    StreamingMessageHandler — progressive draft message updates
    │                for real-time AI response streaming
    │
core/ (helpers)      Pure, directly unit-tested helpers extracted from bot.py /
    │                project_chat.py (the orchestrators stay thin delegators):
    │                  ui.py         — text split, relative time, inline keyboards
    │                  media.py      — voice/image extension+filename, reply-mode
    │                                  + delivery-strategy heuristics
    │                  paths.py      — PROJECT_ROOT scope classification for the
    │                                  permission gate (which paths need approval)
    │                  task_queue.py — UserTaskQueue: per-user bounded run queue +
    │                                  active-task tracking for /stop and /revert
    │                  revert.py     — atomic conversation-JSONL truncation
    │                  sdk_text.py   — SDK error classification, stream-delta
    │                                  extraction, AskUserQuestion formatting
    │
utils/audio_processor.py AudioProcessor — format detection, ffmpeg conversion,
    │                   temp/stale audio cleanup
    │
utils/transcription.py WhisperTranscriber — OpenAI Whisper calls, retry/backoff,
    │                  empty-text validation, cost/duration logging
    │
session/             SessionManager/SessionStore — per-user state in JSON
    │                (PROJECT_ROOT/.telegram_bot/sessions.json)
    │
utils/config.py      Pydantic Settings config from .env
utils/chat_logger.py Per-session debug chat logging
```

### Key data flows

- **User message** → `TelegramBot` handler → access check → `ProjectChatHandler.process_message()` → Claude SDK stream → response back to Telegram
- **Voice message** → `TelegramBot._handle_voice_message()` → download → format detect/convert → Whisper transcription → `🎤 Voice:` preview → same `process_message()` flow as text
- **Document message** → allowlist → size preflight (all file types accepted) → private project-scoped download → agent prompt with local path + sanitized metadata → cleanup after the turn
- **Runtime approval gating**: Provider approval events route through the active runtime's `approval_handler` into `BotApprovalMixin._codex_approval_callback()`. The legacy `permission_callback` argument is accepted but ignored by `ProjectChatHandler`; its former external-path approval seam is not on the turn path.
- **Per-user streams**: Each user gets a persistent `ClaudeSDKClient` connection in `ProjectChatHandler._streams`. Streams are reused across messages and cleared on `/new` or model change.
- **Session state**: Three layers — Telegram-side (SessionStore JSON), SDK-side (~/.claude/projects/{name}/*.jsonl), runtime tracking (_runtime_active_sessions dict).

### Important patterns

- **Progressive streaming**: AI responses are streamed in real-time using Telegram draft messages. Text updates every 150 characters or 1 second. Long messages (>4000 chars) automatically split into multiple drafts.
- **Priority stop command**: `/stop` has priority handling - it bypasses the message queue limit and immediately cancels the currently executing task via `asyncio.Task.cancel()`. This allows users to interrupt runaway executions even when the queue is full.
- **Safe self-restart command**: opt-in `/restart` is accepted only from a
  private chat with the sole allowlisted owner. A delayed `systemd-run`
  transient worker outside the target cgroup restarts only the channel's own
  `ccc-<channel>-bridge*.service` unit — the default derives from
  `CCC_CHANNEL`, and an explicit `CCC_BRIDGE_RESTART_UNIT` must stay inside
  the same channel family — verifies a replacement MainPID plus fresh
  available health, and leaves a private body-free receipt for the new bridge.
  Raw in-tree `start.sh --restart` remains blocked with exit 5.
- **Priority revert command**: `/revert` also has priority handling - bypasses message queue limit, cancels active operations (streaming, voice transcription), and allows users to restore conversation state even during execution.
- **Streaming interruption**: `/stop` and `/new` commands immediately cancel ongoing streaming and delete draft messages. Other commands (`/model`, `/resume`, `/skills`) do not interrupt streaming.
- **Voice interruption**: `/stop` and `/new` cancel active voice transcription tasks and clean temporary audio files.
- **Task cancellation flow**: When `/stop` is invoked, it cancels the active task tracked by the per-conversation `UserTaskQueue` (`core/task_queue.py`), looked up by conversation key (`user_id:chat_id` in groups) with a fallback to the bare `user_id`. The cancelled task raises `asyncio.CancelledError` in `ProjectChatHandler.process_message()`, which triggers cleanup (delete drafts, stop SDK stream) before returning.
- **Revert flow**: `/revert` displays paginated message history (last 50 messages) via inline keyboard. User selects a message, then chooses from 5 modes: (1) Restore code and conversation, (2) Restore conversation only, (3) Restore code only, (4) Summarize from here, (5) Cancel. Revert truncates SDK JSONL file to selected message, clears active stream, cancels pending tasks, and resets session state. Callback data format: `revert:select:{index}`, `revert:page:{page}`, `revert:mode:{index}:{mode}`.
- **Runtime approval UI**: Under the per-call approval policy, a standalone Telegram message offers Allow once or Deny. Opaque `ca:` callback tokens are stored in `_pending_codex_approvals`, resolve once, expire within 60 seconds, and have their buttons removed during cleanup. There is no `_pending_permission_futures` registry on the current runtime path.
- `AskUserQuestion` tool is degraded: converted to plain text with numbered options. By default the user types their choice; set `CCC_TELEGRAM_OPTION_BUTTONS=true` to render the options as tappable Telegram inline keyboard buttons instead.
- Responses with file paths matching a deliverable extension (documents, spreadsheets, presentations, data, archives, audio/video/images — not source code; `html`/`htm` only under an `artifacts/` directory, #2109 C) are auto-sent as Telegram photos/documents. The path must resolve to a real file and be < 50 MB (`_FILE_PATH_RE` / `_SENDABLE_FILE_EXTENSIONS` in `core/bot.py`, `MAX_SEND_FILE_BYTES` in `core/bot_delivery.py`). Files under `PROJECT_ROOT` are sent automatically; files outside it prompt a tap-to-confirm (`_maybe_prompt_outside_files` → `extsend:` callback) instead of being silently dropped, and are skipped when the owner user id is unknown. Right before any file leaves the host, on every channel and after a confirming tap too, `core/credential_files.py` withholds login and secret files by place, name and content (#3309).
- Inbound non-image Telegram documents use allowlist-first validation, returned metadata rechecks, MIME/extension policy, dirfd-relative `O_EXCL`/`O_NOFOLLOW` private storage, bounded writes, executable-magic rejection, and deterministic cleanup before their local path is passed to the active runtime.
- Message queue per user: max 3 concurrent tasks with overflow rejection. Priority commands like `/stop` and `/revert` bypass this limit.
- `start.sh` handles venv creation, dependency caching (MD5-based), log rotation (14 days), auto-restart with crash detection (>5 in 60s).

## Key environment variables

| Variable | Required | Description |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Telegram only | Telegram Bot API token. Required for `CCC_CHANNEL` unset/`telegram`; optional for `matrix`/`hande` (the Grok-on-Matrix route still needs it as its journal identity label) |
| `ALLOWED_USER_IDS` | No | Comma-separated user IDs; `owner-operator` requires exactly one |
| `CCC_REQUIRE_ALLOWLIST` | No | Fail-closed allowlist guard (default: true; required for `owner-operator`) |
| `CCC_BRIDGE_RESTART_HANDOFF` | No | Set `systemd` to enable sole-owner private `/restart` (default: `off`) |
| `CCC_BRIDGE_RESTART_UNIT` | No | Exact allowlisted `ccc-<channel>-bridge*.service` target; defaults to the channel's own unit |
| `CCC_BRIDGE_EXECUTION_PROFILE` | No | `strict-project` (default), `owner-operator`, or `disabled` execution boundary |
| `CCC_BRIDGE_BASH_POLICY` | No | `auto-approve` (default), `auto-review`, `approve-each`, or `disabled`; Codex auto-approve is unrestricted `never + dangerFullAccess` |
| `CCC_BRIDGE_CLAUDE_UNRESTRICTED` | No | Opt-in Codex parity for the Claude path (default **false**, `owner-operator` only — ignored on every other profile). True runs Claude with `permission_mode=bypassPermissions`, no OS sandbox, and no host settings chain, so the node's host hooks/settings are **not** loaded — matching Codex's `never + dangerFullAccess`. Memory context is preserved, and the node's output style (`settings.json` `outputStyle`) is appended to the default system prompt (#2712). Default keeps the node's normal governed path (host settings + audit trail); set per node and reversible. **Ignored under root** (Claude Code refuses `bypassPermissions` with root/sudo) — the flag degrades to the governed path with a logged warning; run the bridge non-root to use it |
| `CCC_CLAUDE_PROGRESS_THINKING` | No | Render the progress-update `thinking` blocks that Claude Fable 5.x / Mythos 5.x / Opus 5.5 / 5.6 return *between tool calls* as user-visible interim text (#2161, default **true**). On those models the between-tool narration no longer arrives as `text` blocks (`thinking.display: "updates"`), so without this every turn looked silent and the `⏳ Working` bubble was never reposted. Non-empty thinking blocks from the allowlisted models take the same interim path a text block does; the API's interrupted-response sentinel is skipped. Set `false` to keep every thinking block private |
| `CCC_CLAUDE_PROGRESS_THINKING_MODELS` | No | Comma-separated model-id prefixes whose non-empty thinking blocks are progress updates (default `claude-fable-5,claude-mythos-5,claude-opus-5-5,claude-opus-5-6`). Models outside the list keep thinking private |
| `CCC_CLAUDE_PROGRESS_LANGUAGE` | No | Expected language of those progress notes (#3109, default `ko`; `off` disables). The notes come from a summarizer that ignores the node's output style, so a note judged to be in another language (deterministic Hangul-share check after code, paths and identifiers are removed; `core/progress_language.py`) is withheld — the `⏳ Working` line keeps running — and only the count is recorded on the turn span as `ccc.progress.language_dropped`. Final answer `text` blocks are never judged |
| `CCC_BRIDGE_BROWSER_MCP_HOST` | No | Opt-in fleet-browser MCP (#2034, default off): plain ssh destination of the browser pilot node (jinwon-int/fleet-mcp). Injected as stdio-over-ssh only into owner sessions that suppress host settings (unrestricted or audience-scoped); never for `external` isolation or shared audiences. Session-material tools (cookies, localStorage, network requests, evaluate, run_code_unsafe, file_upload) are disallowed. Governed owner bridges use `claude/mcp-setup.sh` with `CCC_BROWSER_MCP_HOST` instead |
| `CCC_BRIDGE_BROWSER_MCP_COMMAND` | No | Absolute entrypoint path on the pilot node (default `/opt/fleet-mcp/current/deploy/bin/browser-mcp`; plain path characters only) |
| `CCC_MODEL_LABEL` | No | Display label for the session-start banner's `◆ Model:` line. Precedence: session `/model` choice → `CCC_MODEL_LABEL` → `ANTHROPIC_MODEL` (Claude provider only) → `default`. A persisted Claude model equal to `ANTHROPIC_MODEL` (the `/new` sync) is shown as the label too, so the Matrix and hande bridges of one node print the same line (#2576). Without a `/model` choice the bridge resolves the running model as the CLI does: `ANTHROPIC_MODEL`, then `settings.json` `model` |
| `CLAUDE_CLI_PATH` | No | Absolute path to Claude CLI binary |
| `CLAUDE_PROCESS_TIMEOUT` | No | Whole-turn SDK timeout in seconds (default: 21660 / 6 hours plus 60 seconds; read at process start) |
| `CCC_CLAUDE_MAX_BUFFER_SIZE` | No | Max bytes for one Claude Agent SDK stdout NDJSON line (default: 16777216 / 16 MiB, range 1 MiB–256 MiB). Always sent explicitly: the SDK's own 1 MiB fallback kills the whole turn with `SDKJSONDecodeError` when a tool result carries a large image |
| `CCC_APPROVAL_STALL_SECONDS` | No | Wall-clock deadline for a pending provider approval (default: 120; 0 disables) |
| `CCC_SILENT_TURN_STALL_SECONDS` | No | Release an admitted turn that has never produced answer text once its stream has been completely silent — no tool running, no approval pending, no delegated task — for this many seconds (#2442, default: 900; 0 disables). Thinking and tool input that Claude is still generating count as activity for all three silence bounds, although nothing is shown (#3300). Sits between the admission deadline (satisfied by the first event of any kind) and `CCC_TERMINAL_STALL_SECONDS` (arms only after text); off for Danso. Also bounds a turn submitted while the provider works on an autonomous run: the admission deadline does not cut it while that run shows progress or runs a tool (#3274) |
| `CCC_EXTERNAL_WAIT_STATUS` | No | One silent per-conversation "⏳ Waiting for results" status message for registered CI waits (#2081, default **true**): sent after the turn's reply, edited in place as waits finish (`✅ CI green → continuing`, `❌ CI failed → investigating`, …), deleted once nothing from the last 30 min is left. Since #2605 the same message also shows the session's own run-in-background work: `⏳ Running in background · N background tasks (since HH:MM; resumes automatically when done)` from the body-free task tracker, refreshed to `✅ background task finished → continuing` on the task's terminal frame; `external_wait_cli register --source local-task --task-id <id> --summary …` labels one of them (never polled, no wake, `lost` after a restart). `--source detached-job --unit <job> --log <path>` watches a `bridge-safe-detached-run` systemd unit's `EXIT=` marker instead (local poll, 60 s ceiling) and wakes the conversation like a CI wait — the only background path that survives a bridge restart (#2605 layer 3). `--scope user` and `--scheduled-at <when>` extend the liveness probe to `systemctl --user` and to the unit's `.timer` (an armed timer is "not started", not lost; #2728). A detached wait whose unit is still alive at its deadline is downgraded to notify-only instead of expiring (#2636): off the line, polled every 10 min for up to 48 h more, outcome delivered as one `DetachedJob` push notice, no wake; `--timeout-seconds` above 6 h registers notify-only from the start. Ids live in `.telegram_bot/external-wait/status-messages.json`; fail-open. Matrix too (#2088): the first message is a durable outbox `m.notice` (not `m.text`, so clients do not ping on it) whose event id is recorded on delivery (`jobs.sent_event`), then `m.replace` edits (also `m.notice`) and a redaction. Placement follows the `⏳ Working` bubble (#2288): edited while it is the room's newest event (or its own latest edit is), redacted and re-sent through the outbox once newer events bury it while a wait is still watched (a finished-only line is edited in place) — the outbox `delivered` hook never moves and a status posted <10 s ago is left alone. Set `false` to disable |
| `CCC_WEBHOOK_NUDGE_ENABLED` | No | Opt-in GitHub webhook nudge listener for external waits (#1222, default **false**). A verified delivery only pulls matching waits' next poll forward; state is still read via the authenticated `gh` polling path |
| `CCC_WEBHOOK_NUDGE_SECRET` | Nudge only | HMAC secret for `X-Hub-Signature-256` verification. Required when enabled — missing secret refuses to start the listener (fail-closed) |
| `CCC_WEBHOOK_NUDGE_HOST` / `CCC_WEBHOOK_NUDGE_PORT` | No | Bind address for the nudge listener (default: `127.0.0.1:8791`; public ingress is a separate per-node decision) |
| `CCC_WEBHOOK_NUDGE_MAX_BODY_BYTES` | No | Delivery body cap in bytes (default: 1048576, clamped to [4096, 16777216]) |
| `CCC_ROOM_STARTUP_BANNER` / `CCC_ROOM_STREAMING` / `CCC_ROOM_DRAFT_EDIT_INTERVAL_S` / `CCC_ROOM_ORPHAN_REAPER` / `CCC_ROOM_WEBHOOK_NUDGE_PORT` | Room frontends only | Channel-neutral names (#3138) of the switches the room bot core reads for 「한데」 and Matrix: startup banner (default on), live answer preview (default off) and its edit interval (default 2 s, process env only), orphan reaper (default on), the frontend's own webhook-nudge port. The older `CCC_MATRIX_<same suffix>` names keep working; the `CCC_ROOM_*` name wins wherever it is set (process env or `.env`), the `CCC_MATRIX_*` name applies only when the room name is set nowhere. `CCC_MATRIX_CONFIG_PATH` / `_INITIALIZE` / `_SEND_FILES` stay Matrix-only. See `docs/matrix-frontend.md` "Room switch names" |
| `CCC_OWNER_CONTEXT_FILE` | No | Opt-in owner-context delivery gate (default **off**; jinwon-int/iphone-agent-cast `docs/design/context-server.md`): path of the local `owner-context` state file. When set, `MatrixSpoolNotifier` asks `core/owner_context.py` per spool record whether to deliver now or keep the file for a later cycle (driving / sleep / work focus; `critical` and `info`/untiered records are never held; max hold 3 h / 08:00 KST / 4 h; anything unexpected = send). `CCC_OWNER_CONTEXT_MODE` = `shadow` (default: log `would-hold`, hold nothing) or `hold`; decisions go to `CCC_OWNER_CONTEXT_LOG` (default `~/.claude/state/owner-context-decisions.jsonl`, 0600, 14 days), never to the bridge log |
| `PROXY_URL` | No | HTTP proxy; start.sh auto-configures env vars |
| `PROJECT_ROOT` | Set by start.sh | Base path for all file access validation |
| `DRAFT_UPDATE_MIN_CHARS` | No | Min characters before draft update (default: 150) |
| `DRAFT_UPDATE_INTERVAL` | No | Min seconds between draft updates (default: 1.0) |
| `CCC_TELEGRAM_STREAMING` | No | Master switch for live response streaming / draft editing (default: **false**). Off = replies delivered as complete message(s) when done. Set true to re-enable the live draft |
| `CCC_PARTIAL_STREAMING` | No | Token-level streaming, only when `CCC_TELEGRAM_STREAMING=true` (default: true). Set false for whole-block draft updates |
| `CCC_TELEGRAM_LOOSE_SPACING` | No | Insert a blank line between list items for easier reading (default: true). Prose/tables/code untouched. Set false for compact output |
| `CCC_TELEGRAM_SPACING_LINES` | No | Blank lines per vertical gap (paragraph/section/list-item) in the readable renderer, clamped to [1, 3] (default: 2). Set 1 for the compact single-blank layout |
| `CCC_TELEGRAM_MAX_BUBBLE_CHARS` | No | Max characters per Telegram message; long replies split into multiple bubbles at this size (default: 1200, clamped to [200, 4000]) |
| `CCC_TELEGRAM_OPTION_BUTTONS` | No | Render multiple-choice questions as tappable inline buttons (default: **false**). Off = options shown as text, user types their choice |
| `CCC_TELEGRAM_DANSO_RECOVERY_TEXT` | No | Danso long-task recovery offer as numbered text answered by typing 1/2/3 (default: **true**). Set false for tap-to-select buttons |
| `CCC_TELEGRAM_DANSO_RECOVERY_AUTO_RESUME_ON_FAILURE` | No | Opt-in (#3171, default **false**): after a self-stopped Danso failure (`danso_compaction`, `danso_timeout`, `danso_provider_timeout`) over a `ready`/`paused` + `resume_allowed` journal, resume through the explicit `/task_resume` path after a notice instead of showing the recovery menu. One attempt per journal fingerprint, at most 3 in a row without a successful turn; `/stop`, cooperative pauses and uncertain states keep the menu. A provider rate limit (`danso_provider` with HTTP 429 and no Z.AI quota code, #3194) resumes the same way but only after a cooldown (`retry_after × 4`, 5–15 min): the menu shows the scheduled time, and answering it, `/stop`, `/new` or a new message cancels the timer (process-local; room frontends run it as a self-job) |
| `CCC_DANSO_QUESTION_RULE` | No | Place a short owner-question format rule (the `**[답변 필요]**` card shape, `core/answer_format.py`) first in every Danso system-context file (#3244, default **on**). Its bytes are reserved out of the Danso memory budget, so a full memory snapshot cannot push it out; the optional STE style is what gives way. Set `0` to turn it off |
| `CCC_HANDE_CHOICE_HEADER_FALLBACK` | No | `auto` (default: on for `CCC_AGENT_PROVIDER=danso` only), `on` or `off` (#3244). When on, the Hande transport adds a missing `**[답변 필요]**` header above a final answer that ends with a consecutive `1.`…`N.` list (2–9 items) whose items include one starting with `(권장)` (two or more = `여러 개 선택 가능`), before the question ledger records it. Answers that already have a header, or whose list is not at the end or sits in a code fence, are left as written |
| `CCC_RESUME_PERSISTED_SESSIONS` | No | Auto-resume a persisted session_id after a bridge restart when its SDK transcript still exists on disk (default: **true**). Set false to restore the old never-resume-across-restart behavior |
| `CCC_DEAD_SESSION_WAKEUP` | No | Opt-in dead-session wakeup (#364 P2, default **false**): when a background task completes after its Claude session died, resume the session for one bounded autonomous turn so the CLI processes its pending task notifications. Metered as autonomous spend, gated by the #388 daily autonomous allowance, per-conversation cooldown + per-session attempts cap; count-only skip totals surface in health/status. Claude provider only; requires `CCC_RESUME_PERSISTED_SESSIONS` |
| `CCC_DEAD_SESSION_MAX_REJECTS` | No | Dead-session recovery (#423): consecutive content rejects of one conversation's transcript before it is hard-quarantined and no longer re-parsed (default **3**, minimum 1; an unparseable value uses the default). Read from the process environment on every scan |
| `CCC_USAGE_METER_ENABLED` | No | Durable body-free usage metering per KST day × provider × interactive/autonomous/continuation mode in `.telegram_bot/usage-meter.json` (default: true). Never blocks turns |
| `CCC_SPAN_LEDGER_ENABLED` | No | Body-free per-turn and per-tool-call spans with OTel GenAI attribute names in `.telegram_bot/spans/YYYY-MM-DD.jsonl` (default: true; also off when `CCC_USAGE_METER_ENABLED=false`). Never blocks turns |
| `CCC_SPAN_RETENTION_DAYS` | No | Span day files kept before the once-per-UTC-day prune (default: 14, range 1–366) |
| `CCC_USAGE_BUDGET_TOKENS_CLAUDE` | No | Daily Claude autonomous token allowance (input+output) for the meter; 0 = off (default). Interactive and continuation usage remains metered but does not consume it and is never rejected |
| `CCC_USAGE_BUDGET_TOKENS_CODEX` | No | Daily Codex autonomous token allowance (input+output) for the meter; 0 = off (default). Interactive and continuation usage remains metered but does not consume it and is never rejected |
| `CCC_USAGE_BUDGET_WARN_PERCENT` | No | Early-alarm percentage of a daily token budget (default: 80) |
| `CCC_CODEX_DISTILL_MODEL` | Codex only | Isolated memory extractor model label (default: `provider-default`, preserving the Codex CLI default) |
| `CCC_CODEX_DISTILL_TIMEOUT_SEC` | Codex only | Isolated extractor timeout in seconds, bounded to 1–600 (default: 120) |
| `CCC_CODEX_SKILL_COLLECTOR` | Codex only | Stage skill candidates from distill snapshots (default: **true**). Set `false` for a node-local opt-out; installation still defaults to `approve` |
| `CCC_DANSO_SKILL_COLLECTOR` | Danso only | Stage skill candidates from danso distill snapshots into the shared pending queue (default: **true**; #1662). Set `false` for a node-local opt-out. The installer targets `<CCC_DANSO_STATE_DIR>/home/.pi/agent/skills` via `DANSO_SKILLS_DIR`/`CCC_DANSO_STATE_DIR` (#1659) |
| `CCC_DANSO_DISTILL_RESUME` | Danso only | Each memory distill job reads on from where the thread's last successful extraction ended, in chunks of up to 20 KiB, instead of taking the newest 8 KiB (#3402, default **false**). Read at process start; see `docs/danso-telegram.md` |
| `CCC_CODEX_SKILL_COLLECTOR_MAX_JOBS_PER_SWEEP` | Codex only | Hard cap on provider attempts per collector sweep, bounded to 1–10 (default: 1) |
| `CCC_USAGE_KIMI_5H_REQUEST_LIMIT` | No | Operator-configured Kimi Code 5-hour request limit (from the Kimi Code Console); when set, `/usage` shows `used/limit req · X% used / Y% left` for the synthesized `Kimi 5-hour` window (local estimate). Unset = count-only |
| `CCC_USAGE_KIMI_WEEKLY_TOKEN_LIMIT` | No | Operator-configured Kimi Code weekly token limit (Console shows weekly % only; back-compute the limit once from the meter's 7-day totals). When set, `/usage` adds a `Kimi weekly` percent window (local estimate). Unset = weekly window hidden |
| `CCC_USAGE_PIRI_SERVICE` | Piri only | Names the Piri lane's backing service so the `CCC_USAGE_*_LIMIT` windows above apply to it. The Claude lane infers this from the `ANTHROPIC_BASE_URL` host, but Piri's backend is pinned by the per-node launcher's `--model` argument, which the bridge never sees — so the operator states it here, deliberately next to the limits it selects. Accepts only a known service name (`Kimi Code`, `Z.AI`), case-insensitive; unset or unrecognized leaves `/usage` byte-identical to before. **Set it to match the launcher**: `kimi-coding/*` → `Kimi Code`, `zai/*` → `Z.AI` |
| `CCC_DEPS_UNLOCKED` | No | Set 1 to skip the default hash-locked install (`requirements.lock.txt` via `pip --require-hashes`) and use the legacy lower-bound `requirements.txt` flow. Regenerate locks with `scripts/ccc-deps-lock.sh` |
| `OPENAI_API_KEY` | Voice only | API key for Whisper transcription |
| `OPENAI_BASE_URL` | No | Optional OpenAI-compatible Whisper API base URL |
| `WHISPER_MODEL` | No | Whisper model name (default: `whisper-1`) |
| `MAX_VOICE_DURATION` | No | Max accepted voice duration in seconds (default: 300) |
| `FFMPEG_PATH` | No | Optional absolute ffmpeg path |

## Runtime directories

All bot data writes to `PROJECT_ROOT/.telegram_bot/`:
- `sessions.json` — user session persistence
- `tasks.json` — persistent task ledger (explicit request lifecycle; the
  "⏳ Working" status message is a projection of it, reconciled across restarts)
- `logs/bot.log` — main log (daily rotation)
- `logs/error_YYYYMMDD.log` — error log
- `logs/{user_id}_{session_id}_{date}.log` — debug chat logs

SDK conversation logs: `~/.claude/projects/{PROJECT_DIR_NAME}/*.jsonl`

## Version Release Preference
<!-- github-push-and-release: release -->
This project uses full release mode: CHANGELOG + commit + git tag + GitHub release.
Changelog entries go in `bridge/changelog.d/<issue>-<slug>.md` fragments, not in
`bridge/CHANGELOG.md` directly (#2022; see `CONTRIBUTING.md`).
To force a full release, use `/github-push-and-release release`.

## Git Commit Language Preference
<!-- github-push-and-release-commit-lang: en -->
Git commit messages use English.
