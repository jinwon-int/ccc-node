# Changelog

- **refactor(bridge): the push-spool notifier moves to `core/frontend/` (#3138, PR 1).** `MatrixSpoolNotifier` and the helpers it needs (`spool_write_dir`, `_record_room`, `DEFAULT_FLEET_RELAY_DIRECT_EVENTS`) now live in the new `telegram_bot.core.frontend.spool_notifier`, the first step of taking the Hande bot core out of `core/matrix/`. It is a pure move: the code is byte-identical, the notifier still logs as `telegram_bot.core.matrix.bot`, and `telegram_bot.core.matrix.bot` re-exports every moved name and keeps every import it had, so all existing import paths resolve to the same objects. The new subpackage is listed for the wheel in `bridge/pyproject.toml`. No behaviour change.
- **Continuation queue: cross-process lock (#3137).** `ContinuationQueue` serialized writers with a per-object `threading.Lock` only, while `continuation_cli register`/`cancel` rewrite `queue.json` from the agent's own process and the bridge's monitor rewrites it from the bridge — two overlapping read-modify-writes let the later `os.replace` drop the earlier change (4 processes × 15 registrations kept 15 of 60 records before this fix). Every mutation now also holds an owner-only `flock` on `queue.json.lock` (0600) through `secure_fs.flock_guard`, the same contract #2730 gave the external-wait registry: a writer waits up to 5 s, and if the lock cannot be opened safely (e.g. a symlink) or the wait times out it logs a warning and writes unlocked, so a lock problem never blocks a registration. The queue file format is unchanged. Taking effect needs a bridge restart (separate per-node approval).
- **Crush: `/usage` works again (#3137 A4).** `CrushRuntime.get_usage` returned a plain mapping while `ProjectChatHandler.get_usage` passes the runtime's value straight to `render_usage`, which reads attributes — so `/usage` on a crush node raised `AttributeError` (outside the command's try block). It now returns a `UsageSnapshot` like every other runtime: session input/output/total tokens when the server reports non-negative integer counts, and the reported cost; booleans, negative or non-numeric values are dropped instead of rendered. The usage title reads `Crush` instead of falling back to `Claude Code`. Taking effect needs a bridge restart (separate per-node approval).
- **Dead-session recovery: `CCC_DEAD_SESSION_MAX_REJECTS` now takes effect (#3137).** `recovery_max_rejects()` (#423) parsed the variable, but nothing called it, so every scan used the built-in bound of 3 consecutive transcript rejects before a hard quarantine. `recover_dead_session_notifications` now reads it on each scan whenever the caller passes no explicit `max_rejects`, which is every bridge caller; unset, the bound stays 3, values below 1 become 1 and an unparseable value falls back to 3. The variable is listed in `bridge/CLAUDE.md`. Also removed, each without a caller: `ACTIONS_RUN_PENDING_STATUSES` and the `ActionsRunTransport` protocol (`external_wait_monitor`) and `ProjectChatHandler.is_draining`. A changed value applies after a bridge restart (separate per-node approval).
- **Skill lookup, slash commands and the candidate inventory use the one skill-name rule (#3137).** `core/skill_lookup.py` (family-skills MCP and `ccc-skill-lookup`), `core/skill_command.py` and `memory/skill_candidate_inventory.py` take `SKILL_NAME_RE` / `is_valid_skill_name` from `utils/skill_frontmatter.py`: lowercase kebab-case, no leading, trailing or doubled hyphen, at most 64 characters — the rule every installer applies. A skill directory such as `a--b` or `trailing-` is no longer listed or read (`invalid_skill_id`) and `/a--b` stays a plain command; the inventory reports a name over 64 characters as `metadata_invalid_name`. `memory/skill_candidate.py` takes the same rule with no change in what it accepts. `utils/skill_frontmatter.py` imports PyYAML on first render instead of at import.
- **Hande open-question ledger (#3120, family-messenger#1039 §10, no bot change):** the Hande transport records each agent question (`[답변 필요]` block or `[직접 답변]` line — kind, item count, a short block fingerprint, turn id, time; no question text or labels) in `.telegram_bot/question-ledger.json` (0600) and closes it when the owner answers or dismisses it, or the agent supersedes it with a `대체: Q<n>` / `대체: 직전` line. A numbered answer is matched by the bot's `[답장 대상 #<seq> · …]` expansion (block fingerprint) or the ReplyQuote v2 summary, which fills the row's `seq`; an unnumbered answer goes to the room's most recent open question. Owner and self-job turns both count; every ledger failure is logged and counted, never raised into the turn. `CCC_QUESTION_LEDGER=0` turns it off. Taking effect needs a bridge restart (separate per-node approval).
- **Bridge numbered menus accept a quoted Hande answer (#3120):** `answer_menu.menu_reply_number` drops leading quote lines and blank lines first, so a card answer that leads with `> name #seq: …` + blank line (or the older one-line quote) still selects its menu item.
- **fleet-browser read tools are classified (#3106).** The two guard-native
  readers `web_read_static` and `web_read_rendered` (GET only, no profile,
  cookies, or login) join the allowed fleet-browser tool list, and the routing
  prompt says they are the fallback after Firecrawl failed on a URL, not a
  first read. Session-material tools stay disallowed.
- **External waits: a notify-only watch no longer keeps a status line alive, and re-registering reports the truth (#3079).** On hande, the re-send loop treated every `monitoring` wait as shown, including notify-only detached watches, so a cancelled wait's outcome line was re-sent every interval for the 30-minute terminal window and a finished turn looked busy. The loop now uses the shared `has_displayed_monitoring` test (`plan_status_update` already excluded notify-only). `external_wait_cli register --source detached-job` on a unit that is already watched now converts the open wait when the new budget exceeds the wait budget (it used to print "watching notify-only" while leaving the wake-capable record and its ⏳ line untouched), and its reply — including `notify_only` — reflects the record the registry holds; asking for a resumable wait on a job already watched notify-only is reported as unchanged.
- **Hande: node material for opinion-only turns (#3059).** A new `opinion_context` config object (default off) lets the bridge attach this node's own reference material to a moderator-called opinion-only turn: the node card `~/.ccc-hande/debate-card.md` and a `nunchi recall` on the moderator's question (`core/hande/opinion_context.py`). The material is read by the bridge from fixed paths before the call and fenced as reference data; tools stay off. Credential-shaped blocks are dropped, any failure falls back to the old prompt, and the log keeps sizes and skip reasons only.
- **Hande: opinion-only turns for a group-room moderator (#3056).** A new `moderated_rooms` config list lets a team group room's moderator bot call this agent (family-messenger #989). A `turn` frame there marked `"via": "moderator"` is admitted from the non-owner moderator sender and runs as one isolated `claude -p` call with every tool off and no session persistence (`core/hande/opinion.py`), never on the owner's provider session that `owner-operator` keeps owner-only (#1955). Optional `agent_name`, `opinion_model` and `opinion_timeout_s` shape that call. Empty list (the default) keeps the old `sender-not-allowed` refusal.
- **Push notices: the trailing timestamp is shown in KST (#3032).** `PushNotifier._format` appended the spool record's `ts` verbatim, so most notices ended in a UTC stamp (`2026-12-03T16:00:04Z`) that reads like the previous day, while node-local writers used `+0900`. Timezone-aware ISO-8601 values are now rendered as `YYYY-MM-DD HH:MM:SS+0900` (fixed +09:00, no tz database needed); naive or unparseable values are left unchanged, and the record's raw `ts` is not rewritten. The fleet digest's bare-timestamp noise filter (`scripts/fleet-alerts/fleet_alerts_policy.py`) now accepts the space-separated form too, so both old and new nodes' stamps stay out of digest lines.
- **Self-update preflight catches a web MCP mode without its key (#3015).**
  `bridge/runtime_config_check.py` now applies the same curated web MCP rule
  the bridge enforces at startup: `CCC_BRIDGE_WEB_MCP_MODE` must be a known
  mode, an enabled mode needs `CCC_BRIDGE_FIRECRAWL_API_KEY`, and
  `searxng-firecrawl` needs an HTTPS `CCC_BRIDGE_SEARXNG_URL`. The rule is
  single-sourced (`validate_web_mcp_invariant`) and `utils/config.py` calls it.
  The self-update bridge preflight now also runs on nodes whose allowlist has
  only `ccc-hande-bridge` or `ccc-matrix-bridge`; before, it ran only when
  `ccc-telegram-bridge` was listed, so hande-only nodes had skipped it since
  the Telegram retirement. A failing check stops before any restart, so a bad
  `.env` edit no longer turns the next scheduled update into a bridge crash
  loop (2026-12-10 incident: three bridges down for 1 h 43 min).
- **`settings_load_check.py`: would this bridge unit start? (#3015)** Runs the
  entry point's settings load with the environment systemd would give a unit
  (`Environment=` plus `EnvironmentFile=`) and starts nothing. Exit 1 means the
  bridge would exit at start; the output lists setting names and error types,
  never values. Run it after editing a bridge `.env` or unit environment;
  self-update runs it before restarting.
- **quality(mypy): `danso_worker` leaves the #3004 baseline (batch D1).** `_execute` reused one variable for both the tool-event queue result (`AgentEvent`) and the progress-record result (`TaskProgressEvent | None`). That produced 110 `union-attr` and 2 `assignment` errors once mypy could see the real types. The progress branch now uses its own `progress` variable, and `last_progress` is typed. `_task_progress` passes its four validated counters explicitly instead of `**values`, and casts the already-validated `state` to a `_TaskProgressState` Literal. `TASK_PROGRESS_STATES` is now built from that Literal, with the same set of values as before. The baseline drops from 238 errors in 30 modules to 124 in 29. No behavior change.
- **fix(voice): accept a `timedelta` voice duration from python-telegram-bot (#3004, batch D2).** python-telegram-bot 22.2 types `Voice.duration` as `int | timedelta`. Under `PTB_TIMEDELTA`, which its next major makes the default, the voice length check (`voice.duration > max_voice_duration`) would raise `TypeError`, and Whisper and Volcengine would receive a `timedelta` as `duration_seconds`. The handler now converts the duration once with the new `media.voice_duration_seconds`, which turns a `timedelta` into whole seconds. Today's integer durations are handled exactly as before; tests pin the integer and timedelta paths. The Whisper and Volcengine branches also stop sharing one `transcriber` variable. `bot_voice` leaves the #3004 mypy baseline, which drops to 119 errors in 28 modules.
- **quality(mypy): fallback imports carry line-level `no-redef` ignores instead of a module-wide disable (#3004, batch D3).** Ten modules import a dependency first from the `telegram_bot` package and fall back to the standalone or hook-install name. They do this with `try/except ImportError` or `if __package__ … else`; examples are `family_ops_server`, `family_skills_server`, `journal_core`, `async_completion_journal` and `dependency_bootstrap`. Once mypy saw the real package, both branches counted as a redefinition (38 errors). The runtime fallbacks are unchanged. Each of the 17 fallback statements now carries `# type: ignore[no-redef]`, and the module-wide `no-redef` disable is removed, so any other redefinition in these modules is reported again. Nine of these ignores already existed but were written after `# noqa: E402`. mypy only honors a `type: ignore` at the start of a comment, so they never applied; they now lead the comment. The #3004 baseline drops from 119 errors in 28 modules to 81 in 18. Comments and config only.
- **quality(mypy): the bot ports declare the members the mixins already call (#3004, batch D4a).** Once mypy could see the real types, 9 calls turned out to go to members the ports did not declare. `SessionManagerPort` now declares `update_session`, `should_start_new_session`, `set_last_user_message_at` and `align_active_provider`, with the `SessionManager` signatures. `ProjectChatPort.process_message` now takes `resume_task` and `dispatch_guard`, in the implementation's order. `RuntimeDataConfigPort` now has a read-only `danso_model`. The implementations already had all of these, so nothing changes at runtime. `bot`, `matrix/bot` and `bot_commands` no longer disable `attr-defined` (and `bot_commands` no longer disables `call-arg`) in the #3004 baseline, which drops from 81 errors to 72 in 18 modules.
- **quality(mypy): the bot mixins declare each other's methods with their real signatures (#3004, batch D4b).** Once mypy could see the real types, `TelegramBot` showed 18 multiple-inheritance conflicts and 5 `override` errors. Each came from a mixin declaring another mixin's method more loosely than the method itself.
  - Eight callable Protocols returned `Awaitable[X]` from a plain `def __call__`; they now use `async def __call__(...) -> X`, matching an `async def` method. Four are shared in `bot_ports`; four are private.
  - Nine `Callable[...]` attributes had positional-only parameters. They are now exact method stubs under `TYPE_CHECKING`, so the runtime MRO is unchanged.
  - The local distill sink worker gets one shared `DistillLocalSinkWorkerPort` instead of two different one-method Protocols.
  - `_codex_sandbox_policy` returns `dict[str, AgentJsonValue] | None`.
  - The five message handlers accept a `None` context, which the durable follow-up replay already passes.
  - Matrix's deliberately different `_cmd_task_recover` keeps a line-level `type: ignore[override]`.
  
  `core.bot` leaves the #3004 baseline, and no module disables `override` any more. The baseline drops from 72 errors in 18 modules to 49 in 17. No behavior change.
- **quality(mypy): `bot_commands` and `bot_delivery` leave the #3004 baseline (batch D5a).** The `/model` handler reused one `models` variable for the runtime `ModelInfo` list and for the Claude `(name, label)` tuples, which caused 7 errors; the tuple list is now `claude_models`. The chunked Telegram send bound each chunk to its retry factory with default-argument lambdas such as `lambda p=part: op(p, "HTML")`. mypy cannot infer their types, which caused 8 errors. They are now `functools.partial(op, part, "HTML")`, which binds the same arguments at the same time and still returns a fresh coroutine per call, as `send_with_retry` requires. The baseline drops from 49 errors in 17 modules to 34 in 15. No behavior change.
- **quality(mypy): Optional values settled and the `warn_return_any` baseline emptied (#3004 batch D5b, #2959).** The 18 Optional-handling errors in 9 core modules are fixed: `danso_runtime` shares one `_danso_workspace()` check for `CCC_DANSO_WORKSPACE`, `external_wait_monitor` reads `terminal_status` as a string before its table lookups, the distill spend-gate Protocol accepts the meter's own reservation handle, and `project_chat._task_ledger` returns the ledger it built instead of its sentinel. The 37 `no-any-return` sites in the 22 `warn_return_any` baseline modules bind the `Any` value to an annotated local, so that override is removed. `ExternalWaitRegistry._mutate` now returns `Optional[T]` because it fails open, and `register()` declares `Optional[str]`, which its CLI callers already handled. No runtime behaviour changes. The per-module baseline drops from 24 errors in 11 modules to 6 in 2 (`matrix/bot`, `matrix/repin`).
- **quality(mypy): the contract and Codex runtime tests leave the #3004 baseline (batch D5c).** `test_codex_runtime` built its `CodexThread` fixtures with tuples inside the turn payloads (7 errors). `codex_app_server.JsonValue` describes the wire shape, the `list`/`dict` values that `json.loads` returns, so those fixture values are now lists. The outer `turns` stays a tuple, as `CodexThread` declares, and the file's 65 tests pass unchanged. `test_provider_capabilities` and `test_runtime_conformance` still imported `tests.runtime_conformance` and `session.manager` by the pre-#3006 root names under `TYPE_CHECKING` (2 errors); they now use `telegram_bot.*`. The contract test that deliberately passes an invalid `role` marks it with `cast(Any, "tool")`. Tests only; no production code changes. The baseline drops from 34 errors in 15 modules to 24 in 11.
- **quality(mypy): the #3004 per-module baseline is empty (batch D5d).** The last 6 errors in `matrix/bot` and `matrix/repin` are fixed: `Store.__enter__` returns `Self`, so `MatrixStore` keeps its `repin`; `_dead_session_recovery_args()` declares its exact 4-tuple, which removes the two false `call-arg`/`misc` errors at `run_periodic_dead_session_recovery`; `_write_approval_audit` takes the `ApprovalAuditEvent` literal; and the shared Danso recovery mixin accepts a read-only `Mapping` session and a `None` application (Matrix has no PTB application). No runtime behaviour changes. With D5b's `warn_return_any` cleanup, no core module disables a mypy error code any more.
- **quality(mypy): mypy checks `bridge/` as the `telegram_bot` package, so cross-module types are checked (#3004).** mypy used to read `bridge/` as the source root, which made it name the modules `core.*`. The code imports them as `telegram_bot.core.*`, and `ignore_missing_imports` turned all 384 of those imports in `bridge/core` into a silent `Any`. That covered the `TelegramBot` mixin bases, the `bot_ports` Protocols and every cross-module helper. `mypy_path` now points at `.github/pythonpath`, whose tracked `telegram_bot` symlink matches the runtime package name, and `files` and the override module names follow it. The `TYPE_CHECKING` dual imports that worked around the old layout are collapsed to their runtime branch: `core/agent_runtime.py`, `contracts/codex_runtime.py`, and five tests; three other tests just rename theirs. The 239 errors that surfaced are a review-visible ratchet baseline. Each of 30 modules disables only the error codes it raises; the biggest single cluster is one reused variable in `danso_worker._execute` (110). The `warn_return_any` baseline shrinks from 45 modules to 22. Config, imports and docs only; no runtime behavior change.
- **fix(bridge): `tg_robust.send_with_retry` waits on a `timedelta` flood-control `retry_after` instead of crashing (#2969).** python-telegram-bot 22 reports `RetryAfter.retry_after` as an int, or as a `datetime.timedelta` when `PTB_TIMEDELTA` is set. Both retry branches called `float()` on it, and `float(timedelta)` raises `TypeError`, so a flood-controlled send failed instead of waiting. The same bug was fixed in `streaming._retry_with_backoff` by #2968. A new `retry_after_seconds()` helper converts int, float, numeric string and `timedelta` values. Each branch keeps its default: the `RetryAfter` branch still waits 1 s when the value is missing or zero, and the generic flood-worded branch waits 1 s only when the value is missing. That branch now also waits 1 s for an unparsable value, which used to raise `ValueError`. Default deployments (int seconds) behave as before.
- **quality(mypy): `bridge/core` must annotate every function (#2959 stage 1).** `disallow_untyped_defs` is now on for `core.*`: mypy skips the body of an unannotated function, so until now an untyped helper added to core passed CI unchecked. The 25 modules that still carry unannotated functions (240 errors) are an explicit ratchet baseline in `pyproject.toml`; a new or already-clean core module is enforced immediately. Seven small modules (`paths`, `usage_cost_ledger`, `bot_shared`, `session_isolation`, `bot_status`, `push_notifier`, `hande/__init__`) were annotated in the same change; no behavior change.
- **quality(mypy): nine more `bridge/core` modules annotate every function (#2959 stage 2, batch 1).** `bot_access`, `bot_callbacks`, `codex_runtime`, `dead_session_recovery`, `external_wait_status`, `project_chat`, `sdk_text`, `streaming` and `task_queue` leave the `disallow_untyped_defs` baseline, along with `hande/__init__`, which was already clean. The baseline drops from 25 modules to 15, with 222 errors left. Annotating these functions made mypy check their bodies, and that check found a latent bug: `streaming._retry_with_backoff` called `float(e.retry_after)`, which raises `TypeError` when python-telegram-bot 22 returns a `timedelta` (with `PTB_TIMEDELTA` set), so a flood-control retry would crash instead of waiting. It now handles both an int and a `timedelta`. Default-argument lambdas passed to it became `functools.partial` with the same binding, and a loop with no retries now returns `None` explicitly. There is no other behavior change.
- **quality(mypy): five more `bridge/core` modules annotate every function (#2959 stage 2, batch 2).** `danso_memory`, `danso_runtime`, `project_chat_state`, `bot` and `task_ledger` leave the `disallow_untyped_defs` baseline, which drops from 15 modules to 10, with 192 errors left. The annotations follow each module's existing contract: `task_ledger` names its record map `_Records`, `danso_runtime.read_session_snapshot` takes the same `TranscriptBounds` and audience/scope arguments as the Claude browser, and the provider-runtime pass-throughs in `project_chat_state` stay `Any` like the runtime they wrap. Checking the newly annotated bodies found no runtime bug. In `bot`, `_setup_handlers` now raises `RuntimeError` when the Telegram application has not been built yet, where it previously failed with `AttributeError` on `None`. Its only caller builds the application on the line before. There is no other behavior change.
- **quality(mypy): three more `bridge/core` modules annotate every function (#2959 stage 2, batch 3).** `continuation`, `bot_delivery` and `danso_progress` leave the `disallow_untyped_defs` baseline, which drops from 10 modules to 7, with 165 errors left. In `continuation`, `_mutate` passes its callback's return type through a `TypeVar`, and the record and counter maps are named `_Records` and `_Counters`. In `bot_delivery`, the interim callbacks return the same `Callable[[str], Awaitable[None]]` that `bot_lifecycle` expects. In `danso_progress`, the decoder's `active` and `final` fields are typed `str | None`, and `read_progress` takes the `StreamReader`, event queue and skill-read observer that `danso_worker` passes. No behavior change.
- **quality(mypy): three more `bridge/core` modules annotate every function (#2959 stage 2, batch 4).** `bot_voice`, `danso_recovery` and `external_wait` leave the `disallow_untyped_defs` baseline, which drops from 7 modules to 4, with 123 errors left. `external_wait` names its record map `_Records`. Its `_mutate` keeps returning `Any`, because it is fail-open and returns `None` when the registry write fails, so each `_do` callback is typed instead. In `danso_recovery`, the read ledger and note lists are declared, and `recovery_detail` accepts the `int | None` exit code its caller passes. The Telegram media helpers in `bot_voice` stay `Any`, matching the module's duck-typed handling, and `_get_document_file` returns `telegram.File`. `external_wait.mark_resume_started` now checks for a missing record with an early return instead of through the derived `wake` value; the result is the same. No behavior change.
- **quality(mypy): `bot_lifecycle` and `bot_danso_recovery` annotate every function (#2959 stage 2, batch 5).** Both leave the `disallow_untyped_defs` baseline, which drops from 4 modules to 2, with 70 errors left. `bot_danso_recovery` names the offer's audience binding `Route` (`list[str] | None`) and types the shared progress sink of the button and typed-answer paths as a `_Report` protocol; snapshots are `RecoverySnapshot` and turn results `ChatResponse`. In `bot_lifecycle` the monitor builders return their `Optional[...]` monitor types and the dead-session wakeup hooks their callable types. The newly checked bodies of `_run_async` and `_do_graceful_stop` narrow the optional `self.application` with `cast` (still read at each use), and the SIGINT/SIGTERM handler passes `stop_event` and the signal as `add_signal_handler` arguments instead of through a lambda default. No behavior change.
- **quality(mypy): every `bridge/core` module annotates every function (#2959 stage 2, batch 6).** `danso_worker` and `bot_commands` leave the `disallow_untyped_defs` baseline, which is now empty, so the baseline override is removed from `pyproject.toml` (2 modules and 70 errors before). `danso_worker` types its runtime and session against the `agent_runtime` contract (`SessionRequest`, `AgentEvent`, `ApprovalHandler`) and its stdout/stderr parsers and diagnostics. Subprocess `PIPE` streams go through a `_piped` narrowing helper, and the spawned process is bound to a local. `bot_commands` handlers return `None`, and the model and effort helpers take `ModelInfo`. The mixin now declares `_effective_session_id` and `_offer_danso_recovery_if_failed`, which retires one `type: ignore[attr-defined]`. No behavior change.
- **quality(mypy): `bridge/core` also runs `check_untyped_defs` and `disallow_incomplete_defs` (#2959 stage 3).** Both options are on for `core.*` and were clean when enabled (0 errors at `48760ce3`). `check_untyped_defs` is the one that adds checking today: when a def's `no-untyped-def` error is silenced with a `type: ignore`, mypy still type-checks its body instead of skipping it with an `annotation-unchecked` note. `disallow_incomplete_defs` is implied by `disallow_untyped_defs` and only matters if that flag is ever relaxed for a submodule. `warn_return_any` is not on (145 errors in 45 files). No code change.
- **quality(mypy): `warn_return_any` on `bridge/core` with a shrinking baseline (#2959 stage 3, part 2).** `core.*` now reports a typed function that returns `Any` (`no-any-return`). 45 modules still do so, with 145 errors at `a26f37c1`, all under `bridge/core`: `bot_voice` 20, `matrix/bot` 17, `bot` 9, and others. They are listed in a new `[[tool.mypy.overrides]]` that sets the option back to false, as a review-visible ratchet baseline. A new or already-clean core module is enforced immediately. Modules leave the list as later batches fix them, and none is added. Config and docs only; no code change.
- **feat(bridge): `send_to_user_tool` defaults to `interim_frames` (#2942, way B).** An unset key now follows `interim_frames` — on wherever interim bubbles are on, off where they are not (the tool would only answer `interim_frames_off` there). An explicit `true`/`false` in the hande config still wins, and the tool stays Claude-provider only. Nodes that already set the key per node are unchanged; it keeps a node whose config is rebuilt from losing the tool silently. Takes effect with each room's next new session.
- **feat(bridge): `send_to_user` tool for verbatim mid-turn delivery (#2942).** On Claude Fable 5.x / Mythos 5.x / Opus 5.5, text the model writes between tool calls comes back as a progress-update `thinking` block once it is longer than a sentence or two, and that block is a short summary (#2161 posts it as the interim bubble). A body the owner had to receive as written — text to paste elsewhere — arrived as two or three lines (measured on a hande node: 5 of 15 mid-turn bubbles, the same body three times in a row); the original text is not returned by the API. Tool inputs are never summarized, so the bridge can now give the model one tool, `mcp__bridge__send_to_user(message)` (`core/send_to_user.py`, an in-process SDK MCP server): the message is posted into the room of the turn being served through the interim path, unchanged apart from ANSI/control characters, and the tool result reports the outcome (`bytes`, `interims_left`) or an error with nothing sent (`too_long`, `interim_limit`, `interim_frames_off`, `no_active_turn`, `send_failed`) — never a silent cut or drop. No room argument and no per-call approval: the destination is the final answer's. Opt-in per frontend config (`send_to_user_tool`, default off; hande: needs `interim_frames`), Claude provider only. A provider session only gets the tool from its first turn — the session record keeps the id it was declared for (`send_to_user_session`) — because adding a tool mid-session invalidates the session's earlier thinking blocks; switching the knob on takes effect with each room's next new session.
- **termux-prepare: readiness now imports the bridge's own frontend entry modules before a generation can be promoted (#2935 A).** The dependency probes (`native_import`, `sdk_import`, `aes_gcm`, `pip_check`, `all-native`) never imported the bridge itself, so #2917's module-level `ZoneInfo("Asia/Seoul")` passed preparation on two Termux nodes without tzdata, the serving pointer switched, and the 한데 bridge crash-looped only after the healthy process was stopped (about 5 h 20 min down until #2920). Every `verify_runtime` pass now ends with a `<stage>-entry-import` of `telegram_bot.core.bot`, and the Matrix extra adds `extra-matrix-entry-imports` (`telegram_bot.core.matrix.bot`, `telegram_bot.core.hande.bot`) after its dependency probe. A failing import fails the preparation, so the pointer stays on the previous generation. The imports need no settings, token or network and write nothing; a reproduction with `PYTHONTZPATH=/nonexistent` fails on `3caacbd8` and passes on this tree.
- Matrix/hande spool: opt-in owner-context delivery gate (`CCC_OWNER_CONTEXT_FILE`, default off). With it set, `MatrixSpoolNotifier` keeps `notice`/`action`/`ApprovalAsk` records in the spool while the owner's iPhone reports driving, sleep or work focus (max hold 3 h / 08:00 KST / 4 h); `critical` and untiered records always go, and a missing or stale state means send. `CCC_OWNER_CONTEXT_MODE` defaults to `shadow` (log only); decisions go to a 0600 14-day JSONL, never to the bridge log (#2917).
- Bridge: fix a start-up crash on nodes without a time zone database (Termux: no system zoneinfo, and the bridge venv does not see a global `tzdata`). `core/owner_context.py` built `ZoneInfo("Asia/Seoul")` at import time, so every Termux bridge crash-looped with `ZoneInfoNotFoundError` from the #2917 build on, even with the gate off; it now falls back to a fixed UTC+9 (exact for Korea, no DST).
- Hande: a turn that starts with the Siri/Shortcuts header `[Siri·질문]` or `[Siri·기록]` (family-messenger#896) now reaches the agent with handling rules in front, like `[화면 위임]`: the text is never an approval or an `[답변 필요]` choice (an option number or approval phrase in it selects nothing), no gated change runs on that turn, a question is read-and-answer only and a record is append-only (#2912).
- **termux-prepare: a cancelled stage no longer hangs while reaping its child (#2903).** A SIGINT/SIGTERM that interrupts the timed `Popen.wait` can raise between the wait's internal lock acquire and the `try` that releases it (reproduced on CPython 3.11, 3.12 and 3.14). The lock stayed held, so the cleanup `child.wait()` after `killpg` blocked forever and the cancelled run never wrote its receipt. `Runner.run` now reaps through `os.waitpid` directly, so it does not depend on that lock. The flaky `test_cancellation_kills_workers_after_group_leader_exits` replaces its fixed sleeps with readiness polling: the driver is stopped (`T`), then the leader is released and exits unreaped (`Z`), then the cancel signal is sent. A deterministic regression test pins the leaked-lock window.
- **Status line while waiting on delegated work and during 「한데」 self-jobs (#2895).** A run whose own work was done but whose sub-agent was still working went silent: `task_progress` frames were ignored, so the heartbeat never moved and flipped to "Waiting for progress". The Claude adapter now turns a tracked task's `task_progress` into a body-free `updated` lifecycle event carrying only the latest tool name (`DelegatedTaskLifecycleEvent.last_tool_name`), and the heartbeat shows `Waiting for N background task(s) (last: <tool> <age> ago) · /stop to cancel` while no tool of the run's own is running. A truly stalled sub-agent still trips the existing stall warning. On 「한데」, a self-job (CI-wait resume, yield-and-continue bundle, Danso resume) used to drop every heartbeat and hold the owner's next message with no frame at all; its heartbeat is now the room's status-v1 line (`⏳ Background job — … · /stop to interrupt`, at most every 10 s), holding an owner turn re-posts it at once with `your message is queued and runs next`, and refusing a further message says `a message is already queued — send again after it runs`. Needs the existing `wait_status_frames` and `notice_frames` knobs; off, nothing changes. Health gains `self_job_status_sent`.
- **Test: `test_restart_receipt_loop_delivers_then_archives_terminal_receipt` no longer depends on an inherited umask (#2895).** It drove `run_turn` directly and passed only when an earlier test on the same xdist worker had left the process umask at `0o077` (as `MatrixBot.run` sets it); under the runner's default `022` the private data-directory check refused the `0o755` directory. It now pins `0o077` for its own duration.
- **Span ledger: allow-list the a2a worker span keys (#2858).** The a2a-nexus worker (jinwon-int/a2a-nexus#2586) appends body-free `kind=a2a` spans (`a2a.claim` / `a2a.dispatch` / `a2a.receipt`) to the same `.telegram_bot/spans/YYYY-MM-DD.jsonl` day file. `sanitize_span` now keeps their five extra keys — `ccc.a2a.task_ref` (salted hash), `ccc.a2a.payload_bytes` / `ccc.a2a.payload_sha256` and `ccc.a2a.result_bytes` / `ccc.a2a.result_sha256` (byte count + 16-hex sha256 prefix; never the body). The rollup's `aggregate_a2a` already counts these spans by `status` / `error.type` / `ccc.outcome`; a contract test pins the worker's exact line format through `sanitize_span` and into the a2a evidence lines, and a hostile a2a span with body text in every field leaves no trace in the `--json` output. Rollup and digest code are unchanged.
- **feat(bridge/hande): a long final answer goes out as page-numbered bubbles (#2856).** The native bot bounds every message it posts at 8 KiB and cut the rest with `…(길어서 줄임)`, so the end of a long briefing never reached the owner. The hande transport now splits a `complete` answer above that bound (`core/hande/reply_split.py`): the first N-1 parts go out as `interim` frames and the last as the `result`, in order, each starting with `(k/N)`. An answer that fits one message is sent exactly as before, unmarked. Cuts prefer a heading, then a blank line, then a list item; a cut inside a code fence closes and reopens it, a cut inside a table repeats the header rows, and the last `[답변 필요]` block stays whole in the last part. No bot change is needed (today's bot posts any non-status interim as a message); part frames carry `kind: "part"`, `part` and `parts` for a bot that later wants to treat them differently. New hande config knobs: `reply_split` (default **on**; needs `interim_frames`), `bot_reply_max_bytes` (8192) and `bot_interim_max` (40), the last two mirroring the bot's own bounds. Because the bot drops interims past its per-turn cap silently, the bridge counts the interims a turn used and leaves the answer unsplit when the pages would not fit (`reply_split_skipped`). Pages stop at the first one the bot does not take (`reply_split_failed`), and with `notice_frames` on the room is told how many arrived. The conversation record keeps the whole answer as one entry. `health_signals()` adds `reply_split`, `replies_split`, `reply_split_skipped` and `reply_split_failed`.
- **Curated memory sessions inject the node-global nunchi snapshot for the owner's own bridge only (#2844).** `setting_sources=[]` Claude sessions (unrestricted owner-operator, audience-scoped, every non-owner profile) never read `settings.local.json`, where `install-nunchi.sh` registers `nunchi/sessionstart.sh`, and the curated `--settings` layer that replaces it carried only `load-memory.sh` and `distill/pending-drain.sh` — so on an unrestricted owner bridge (gongyung, 2026-11-21: 0 of 9 bridge sessions in 7 days had a `## nunchi working memory` block, while governed yukson/daegyo had 12/12) the facts nunchi collected were never read back. `build_curated_memory_settings()` now appends `nunchi/sessionstart.sh` to `SessionStart` when `owner_nunchi_injection_allowed()` holds: `curated` mode, no route audience, `CCC_NODE_ISOLATION_PROFILE=fleet`, and the new `utils/memory_policy.owner_global_memory_gate()` — resolved `owner-operator` (exactly one allowlisted owner) and a session scope other than `shared-all` (alias spellings and the legacy unsafe override included). The node-global write sink (`__main__._build_global_local_sink_worker`) now uses that same gate, unchanged in behavior, so read and write sides cannot drift. Non-owner profiles, `shared-all`, audience routes and external isolation get no nunchi hook; `off` mode still builds no curated layer. Takes effect on a node only after the bridge is redeployed; the observed transcript block on gongyung is recorded on the issue separately.
- **`CCC_MODEL_LABEL`, `CCC_CRUSH_MODEL` and the webhook nudge bind settings honour the bridge `.env` too (#2841 follow-up).** After #2842 the `env_int`/`env_flag` switches read the `.env` layers, but three readers still looked at `os.environ` only, so on Hande / Matrix units (which never go through `start.sh`'s export) a value written only to `.env` was ignored: the session banner's `◆ Model:` label (`core/turn_notices.py`), and the nudge listener's `CCC_WEBHOOK_NUDGE_ENABLED` / `_HOST` / `_PORT` / `_MAX_BODY_BYTES` plus Matrix's `CCC_MATRIX_WEBHOOK_NUDGE_PORT` (`core/webhook_nudge.py`, `core/matrix/lifecycle.py`). They now read the process environment first and then the installed `.env` fallback (`dotenv_fallback.lookup` / new `merged_environ`). `CCC_WEBHOOK_NUDGE_SECRET` is a credential name and never in that fallback, so the listener still needs it in the process environment and stays fail-closed (logged) without it; an explicit `environ=` mapping is read as given. `CCC_CODEX_REAL_CLI_PATH` needed no change: the #1771 wrapper hand-off already gives the wrapper child and the startup preflight the `.env` value. Takes effect only after the bridge is redeployed.
- **External-wait switches honour the bridge `.env`; resume cap default 10 → 30 (#2841).** `ExternalWaitMonitor.env_int` / `env_flag` read only `os.environ`, and the Hande / Matrix entry points (systemd unit, `env -i` Termux wrapper) never pass through `start.sh`'s `.env` export, so values such as `CCC_EXTERNAL_WAIT_RESUME_DAILY_CAP` written to `.env` were silently ignored. `Config.load` now keeps the non-credential `CCC_*` keys of the two `.env` layers (project over package fallback, process values excluded) and `python -m telegram_bot` installs them into `utils/dotenv_fallback`; the helpers consult them only when the process environment lacks the key, so precedence matches every other setting and nothing is exported to child processes. The default daily auto-resume cap rises to 30: at 10 it was exhausted on most nodes by ordinary PR traffic (one PR registers CI, actions-run and merge-queue waits), while nodes already pinned at 30 never reached it.
- **feat(bridge): show the skills an agent uses (#2833).** The `⏳ Working` status line (Telegram, Matrix, and the hande status-v1 bubble) names a loaded skill as `📘 <name>` instead of `Skill` or `Read: …/SKILL.md`. The new `core/skill_display.py` detects a skill from a `Skill` call or a `Read` of `…/skills/[.system/]<name>/SKILL.md`, the same two paths the `skill-usage-log.sh` ledger counts. It returns identifier-shaped names only, never arguments or paths. `TurnEventState` keeps the turn's skills (first-seen order, at most 8). `ChatResponse.skills` and `TurnResult.skills` (default `()`) carry them to the transport. With the new hande knob `skill_frames: true` (default off), a `complete` `result` frame carries `skills: [...]`, which family-messenger#834 draws as chips under the answer. With the knob off, frames are unchanged. `health_signals()` adds `skill_frames` and `skill_results`.
- **Push spool: a record can name one of the bridge's own rooms (#2829).** A local writer (cron job, script) may add `"room": "<room id>"` to a spool record. When that room is in the transport's configured rooms (`policy.rooms`), the record is posted there as plain text (no `🔔 ccc-node [event]` header) — in relay mode too, where it takes the direct-event path instead of the fleet room. A room the bridge does not serve falls back to the normal route (owner room), so a record can never open a new destination; records without `room` are unchanged. `pending_count(relay_only=True)` no longer counts such records as relay-bound. For a 「한데」 alert room the node also needs the room in the bridge `rooms` list and `NATIVE_MLS_BOT_ROOM_FRAMES=1` on the bot.
- **fix(agent-cron): a node without a time zone database no longer calls a valid zone a typo (#2815).** On Termux nodes Python has no IANA database (no OS zoneinfo, no `tzdata` package), so `agent-cron.sh add --timezone Asia/Seoul` — the documented example — failed with `unknown timezone: Asia/Seoul`; a 10-minute watchdog registration was rolled back that way. `resolve_timezone()` now probes the database when a name is not found and says `no time zone database on this node (cannot resolve <name>): install the Python tzdata package … or use UTC`; a wrong name on a node that has a database is still `unknown timezone: <name>`, and both stay fail-closed. `ccc-doctor` gains a non-fatal `timezone database` row from the same probe, and `docs/agent-cron.md` documents the UTC workaround. No node is changed by this: installing `tzdata` remains an operator step.
- **fix(hande): a failed turn shows its real cause instead of "(error)" (#2813).** The family room read `⚠️ 요청(#N)을 끝까지 확인하지 못했습니다(error)` for a Fable usage limit and a Cloudflare 403 alike, although the bridge had logged the cause. `TurnResult` gains an optional `error_detail` (default `None`, kept apart from `text`, which can hold a stalled turn's partial answer); `MatrixBot._finish` fills it from `ChatResponse.error` for a non-complete turn. The hande transport words it with `core/hande/failure_reason.py`: `사용 한도 초과 — <original>`, `Claude API 일시 차단(Cloudflare 403)`, `인증 실패 — …`, `요청 과다·일시 과부하 — …`, else `오류 — <first line>` — one line, control/ANSI characters removed, credentials masked (shared `utils/redaction` set plus long opaque runs), at most 160 characters; with no cause the bare status as before. Machine reasons (`cancelled`, `worker_gone`, `error` from a runner exception) are unchanged, and a failed self-job's notice uses the same line. No bot change needed.
- **fix(hande): steward room-tool approvals name the tool and its arguments in the approval frame (#2810).** The hande bridge asked the owner about a `room_*` tool with `action: "approval"` and empty `arguments`, carrying the tool only inside the description text, so the native bot never drew its target/what/impact approval-card lines (family-messenger #619, which keys them on `action = mcp__steward__room_*`). Hande turn sinks gain `steward_approval_outcome(text, *, action, arguments)` on the same round trip; `_steward_approval` uses it when the sink has it and falls back to `approval_outcome` otherwise. The description, audit ledger, timeout and provider approvals are unchanged; a self-job sink still answers `unavailable` with its notice.
- **A Cloudflare 403 block page is now a transient failure, retried once (#2808).** On 2026-11-13 three nodes failed Claude turns within 30 minutes on `Failed to authenticate. API Error: 403 Attention Required! | Cloudflare`; the bridge logged `retryable=False`, so an automatic follow-up turn (CI/merge-queue wake) ended without an answer although the next turn minutes later succeeded. `sdk_text.is_edge_block_message` matches only a 403 carrying the block page — a plain 403 keeps the old non-retryable path. The Claude runtime now marks that event `retryable=True`, and a turn that failed this way **before producing any answer text, interim text, or tool call** gets the existing bounded retry (`CCC_TURN_ADMISSION_RETRIES`, default 1) after a 30 s pause, under the new `failure_class="edge-block"`. A turn that already reached a tool is never replayed. The user-facing failure line says `❌ Processing failed (temporary edge block): …`. `TurnEventState.tool_started` records whether any tool started in the turn.
- **fix(external-wait): keep polling while a Telegram resume turn runs (#2793).** The monitor polled waits and delivered wakes in one loop, and on Telegram a wake awaits a whole agent turn, so for minutes no other PR-checks, merge-queue, Actions-run or detached-job wait was polled. Polling and wake delivery are now two loops in `ExternalWaitMonitor.run`. Wakes are still delivered one at a time. Same-chat ordering, the `resuming` journal (#2787), the daily resume cap and retry backoff are unchanged, and the poll loop nudges the wake loop so a wake it journals is not held for a 5 s tick. Each loop keeps its own idle fast-path identity. An exception in one loop is logged and the other keeps running. Cancelling `run()` cancels and awaits both loops. Matrix and Hande resumers return immediately and see no behaviour change. Regression tests use a blocking resumer; they fail against the old single loop.
- 선택지의 권장 표시를 항목 맨 앞 `1. (권장) …`로 바꿨다. 권장이 여러 개면 각 항목에 붙인다. 응답 스타일 `ccc-report`, `CLAUDE.md`·`USER` 템플릿, `gh-pr-flow` 문구를 고쳤고, 그대로 보낸 `(권장)` 선택지가 스킬 추천을 띄우지 않음을 라우터 테스트로 고정했다 (#2781).
- **node_status (#2771): a Telegram-retired node is judged by its declared frontends.** `node_status` (CLI / family-ops MCP) read the `service` section only from the Telegram `start.sh --status` text, so every node whose frontend list (#2342: `CCC_FRONTENDS`, else `$HOME/.claude/frontends`) leaves out `telegram` was reported `healthy: false` / `dead (no PID file)` even with a healthy Matrix or 「한데」 bridge. On such a node the section now reports `telegram: "retired (frontend list)"`, adds `telegram_drift: "retired but running"` when the retired bridge is alive again (the ccc-doctor rule), and fills `frontends.<name>` from each declared frontend's body-free `<bridge home>/.ccc-<matrix|hande>/health.json` (`service`/`claude`/`agent` state, `pid`, `age_seconds`, `stale` after 300 s). `healthy` is `true` only when every declared frontend is `available`/`healthy` and fresh, `false` when one is stale or down, and `"unknown"` when a health source is missing or unparseable. Nodes without a frontend list, or that still declare `telegram`, get the same output as before.
- **hande (#2764): agent files and images go to the 「한데」 room as `attachment` frames.** Contract: family-messenger `docs/FLEET-WORKER.md` "나가는 첨부 — `attachment` 출력 프레임" (#761/#762), the mirror of the inbound attachment turn (#2606). With the new `attachment_out_frames` knob on (default `false`; it reuses `attachment_spool_dir`, now required by either attachment knob), the files a final answer names are chosen by the same rule Telegram and Matrix use for auto-send (`core/deliverables.py`: deliverable extension, real file under 50 MiB, inside `PROJECT_ROOT`, direct rooms only), at most 4 per turn (the bot's limit). Each is re-read with the Matrix `read_deliverable` checks and written into the spool as `out-<32 hex>.bin` (`O_CREAT|O_EXCL|O_NOFOLLOW`, fsync; 0600 when the bridge owns the spool, else 0640 in the spool directory's group; an *other*-writable spool is refused), then announced in an `attachment` frame (`v`, `path`, `kind`, sniffed `mime`, `name` unless it has bidi controls, `size`, plaintext `sha256`) **before** `result`. The bridge waits up to 60 s per file for the bot's new `attachment_ack`/`attachment_nack` answers (an older bot that never answers costs one window, not one per file); a nack, a timeout or a local failure appends `📎 첨부를 보내지 못했습니다: <name>(<reason|no_ack>)` to the answer — never a path. Files outside the project root are not sent (the hande port has no confirm step) and the answer says how many were skipped. Leftover `out-*.bin` files of its own are deleted 30 s after `result` and when the bot hangs up. Knob off: no frame, paths stay text, exactly as before. Rollout order: the bot's `NATIVE_MLS_BOT_AGENT_ATTACHMENTS_OUT` first, then this knob. `health_signals()` reports `attachment_out_frames`, `attachments_out_sent`, `attachments_out_acked` and `attachments_out_failed`.
- **test: `test_extractor_cancellation_reaps_child` no longer reads an empty pid file (#2762).** The fake child published its pid with `open(pid, "w").write(...)`, which creates the file before it has content, and the test waited only for the file to exist. A cancel landing in between killed the child before the write and the test then failed with `ValueError: invalid literal for int() with base 10: ''` — once on 2026-11-11, on the Python 3.14 leg of an unrelated PR. The child now writes a temp file and renames it into place, the pattern `test_danso_memory.py` already uses, so the file is complete whenever it is visible. Test fixture only; no product code changes. With a 0.5 s gap forced between create and write, the old fixture fails with that exact error and the new one passes.
- Skill router: match precision (#2748 — on 14 days of real prompts the first thresholds suggested on 3.2 % of prompts and none of the suggestions fitted). Evidence is now counted per prompt *concept* (one word the operator wrote, however many English tokens the synonym map gives it), tokens found in more than 5 % of the installed skills are not evidence, and a candidate needs two distinctive concepts in the skill's name — or four in a prompt that is mostly about them. Coverage is measured against the prompt's six heaviest concepts so a long prompt is no longer out of reach, numbers/ids no skill mentions are ignored, pure questions need one more concept, and health probes and prompts over 3,000 characters are skipped. ASCII synonym surfaces match whole tokens (`pr` no longer fires inside `provider`), one- and two-syllable Korean surfaces only at the start of a word, and `skill-router-synonyms.txt` lost its domain leaps and everyday-word surfaces (`문제`, `체크`, `키`, `감사`). `MIN_SHARED_TOKENS` is replaced by `MIN_SHARED_CONCEPTS` / `MIN_NAME_CONCEPTS` / `MIN_DESCRIPTION_CONCEPTS`; `query --json` rows gain `named`, `name_size` and `focus`.
- Skill router: unattended print runs are skipped and every silent prompt is counted (#2748 — three days after the precision change, 2,483 of the fleet's 2,625 suggestions went to `claude -p` runs started by timers, where nobody picks a skill; one keyword-heavy skill took most of them). `suggest` is now silent when `CLAUDE_CODE_ENTRYPOINT` is in `CCC_SKILL_ROUTER_SKIP_ENTRYPOINTS` (default `sdk-cli`); the interactive CLI, the bridges and SDK agents (`cli`, `sdk-py`, `sdk-ts`) route as before, and a pipeline that wants routing sets `CCC_SKILL_ROUTER_UNATTENDED=allow`. Each prompt that gets no suggestion leaves one body-free row (`reason`, `ts`) in `state/skill-router/skips.jsonl` — `unattended`, `short`, `long`, `slash-command`, `approval`, `choice-echo`, `probe`, or `no-candidates` when it was scored and nothing qualified — capped at 512 KiB. `report` adds `skipped` (by reason), `prompts_scored` and `suggestion_rate`, so the rate finally has a denominator.
- **external-wait: a restart during the continuation turn no longer replays it, and a GitHub wait reads its result once more before expiring (#2740).** (1) The Telegram resumer runs a whole agent turn, and the wake was journaled `done` only after that turn returned, so a bridge restart mid-turn left it `pending` and the next process sent the same notice and ran the same continuation again. The monitor now journals `wake.state = "resuming"` (`ExternalWaitRegistry.mark_resume_started`, a compare-and-set from `pending`) after the notice lands and before the resumer is awaited; `reconcile_on_start` closes a leftover `resuming` wake as `done` with `resumed=false` and `skip_reason=resume_interrupted`, so it is a dropped promise (SessionStart, `external_wait_cli list`/`ack`) instead of a second run. `acknowledge` treats `resuming` like `pending`. Matrix/Hande resumers only enqueue and behave as before. The monitor loop still awaits the Telegram turn; only the duplicate run is fixed here. (2) A PR-checks, merge-queue or Actions-run wait at its deadline was expired before GitHub was asked, so a node that came back (or a loop held up by a long turn) after the deadline missed a result that had arrived meanwhile. The deadline poll now reads GitHub once and a terminal answer ends the wait as usual (and may resume); still pending or a read error expires it as before. Tests: `test_external_wait_monitor.py` +4, `test_external_wait_merge_queue.py` +1, `test_external_wait_actions_run.py` +2; all seven fail on the previous code.
- **external-wait: a short outage no longer uses up a wake, a wake that gives up is a visible dropped promise, and a detached wait ignores the marker an earlier run left in the log (#2740).** (1) The monitor drained every pending wake on every 5 s tick, so the ten delivery attempts were spent in under a minute and a one-minute Telegram/network outage ended the wake `failed`. A failed attempt now schedules the next one with a growing delay (5 s doubling to a 15 min cap, `wake.next_attempt_epoch`; `ExternalWaitRegistry.due_wakes`), so the ten attempts span about 36 minutes; a bridge restart retries at once. (2) Nothing read `wake.state == "failed"` — no notice, no continuation, no SessionStart row, pruned after 24 h. Giving up now records `resumed=false` and `skip_reason=notify_failed` (an existing reason is kept), `dropped_promises()` returns it, and `external_wait_cli ack` closes it. (3) A `detached-job` wait took any `EXIT=` line in the log's last 8 KiB as the result, so re-running a unit with the same appended log ended the new wait on the previous run's exit code within seconds. Registration now records `log_offset` — the log size, when the log already holds a marker while the unit is running — and the monitor reads only what was written after it (a log shorter than the offset is read whole). `external_wait_cli register --source detached-job` measures it or takes `--log-offset`. A job that finished before it was registered (unit not running) is accepted as before. Tests: `test_external_wait.py` +4, `test_external_wait_monitor.py` +1 (two existing retry tests now advance the clock past the delay), `test_detached_job_wait.py` +5; the new cases fail on the previous code.
- **hande: a bot that stops reading its socket is dropped instead of left half-connected (#2740).** When an outbound frame could not be flushed within 5 s, the transport marked the client closed but kept the socket and its read loop. The bot never saw `worker_gone`: the turn in flight ended without a `result`, every later turn it sent on that connection ran and its answer was discarded, `health` reported no bot, and a second connection was accepted next to it — whose turn was then cancelled as `worker_gone` when the first socket finally closed. The transport now aborts the connection on that timeout (the bot restarts and reconnects, as after a bridge restart), and a connection's teardown only abandons a turn that connection sent.
- **Last-resort bridge token lock no longer relies on `mkdir(1)` being exclusive (#2738).** On Ubuntu 26.04, uutils `mkdir` 0.10.0 let several concurrent creators of one path all succeed (11 of 200 rounds of 20 creators on a GitHub runner; GNU `mkdir` and bash noclobber 0 of 200). The token lock's no-flock/no-python tier used `mkdir` for its claim and its sole-reclaimer token, so two contenders could both start — the `start-lib.test.sh` `[mkdir]` race flake that evicted #2736/#2745 from the merge queue (xtrace showed both contenders creating the reclaim token and the claim). The tier now creates both with bash noclobber (`O_CREAT|O_EXCL`, a builtin); paths and the `flock unavailable; using mkdir fallback` line are unchanged, and a directory claim left by an older `start.sh` is reclaimed like any stale claim. A waiting contender also refuses when the claim it lost to was replaced during its wait (inode + ctime via `find -printf`), so it never deletes a fresh claimant's claim before that claimant records its pid. New tests (a `mkdir` that always succeeds, a legacy directory claim, a deterministic replaced-claim case) fail against the old code; `race_diag` prints winners, the pid file and each contender's output when a race miscounts. `start-lib.test.sh` passed 20 of 20 runs on ubuntu-26.04 (the old code failed in roughly 4 of 10).
- **Test-only: remove two bridge-tests timing races (#2731).** The hanging
  loader in `test_interrupt_reaps_real_materializer_and_loader` now publishes
  its pidfile through a temp file and `os.replace`, so the poll on `exists()`
  can no longer read an empty pidfile (`ValueError: ... ''`, 3.14).
  `test_delegated_lifecycle_defers_terminal_guard_until_distinct_limit` now
  keeps the 5 ms terminal guard off until the delegated `started` event has
  reached the turn state, instead of relying on that event being applied
  within 5 ms (3.11 flake); after that the configured bound applies unchanged,
  so a guard left armed during delegated work still fails the test. No bridge
  runtime code changes.
- **external-wait: `external_wait_cli ack` closes a dropped promise fulfilled by hand; PR-less re-registrations supersede; the registry write lock now spans processes (#2730).** A dropped promise (wake delivered, `resumed=false`) had no closing path — `cancel` only touches monitoring waits and `mark_wake` is the bridge's own journal call — so a step an earlier session already carried out (one node, 2026-11-10: a2a-nexus#2532 merge-queue cleanup, a re-run detached job) resurfaced in the SessionStart `⚠ 미완 약속` block until retention pruned it. `ExternalWaitRegistry.acknowledge` / `external_wait_cli ack <wait_id> [--note …]` records `wake.resumed=true` plus a body-free `wake.manual_ack` (time, prior `resumed`, bounded note) and keeps the terminal state and `skip_reason`; monitoring waits, pending wakes and records with no wake journal are refused with a machine-visible outcome, and a repeat ack is a no-op. `list` shows `manual_ack`. The SessionStart renderer (`pending_promises.py`) now also hides a PR-less dropped record (detached job, local task, Actions run) when a later record with the same `source` and summary resumed — the #1408 rule only keyed on `(repo, pr)` — and its dropped header names the ack command. `_mutate` now holds an exclusive `flock` on `<registry>.lock` (0600, 5 s bound, fail-open with a warning) in addition to the per-object thread lock: the bridge builds several registry objects for one file and the CLI writes from its own process, so concurrent read-modify-writes could silently drop each other's change.
- **External wait (#2728): a detached-job wait no longer calls an unfired timer or a `--user` unit lost.** The bridge probed only the system `<unit>.service`, so a job that a transient `.timer` starts later (service inactive until it fires) and a `systemd-run --user` unit (invisible to the system manager) were reported `Detached job lost (no EXIT marker)` — at the first poll when the log did not exist yet, after 15 minutes when it did — while the job was fine; `lost` is never resumed, so the real `EXIT=` then reached nobody. `external_wait_cli register --source detached-job` takes `--scope system|user` (default `system`) and `--scheduled-at <when>`; the wait record stores them as `scope` / `scheduled_at` (the hooks-side registry's names, only when set), the monitor asks `systemctl --user` for a user unit and treats an armed `<unit>.timer` as "not started yet", and the registration baseline (#2740) uses the same probe. `detached_jobs.py register --user` passes `--scope user` to the wait it arms. `lost` is now confirmed by a second probe 2 s later, so a timer handing over to its service or one slow `systemctl` answer does not end the wait. Records without the new fields are probed with the same `systemctl is-active <unit>.service` call and judged as before; a timer that is gone with no marker is still `lost`. Registering an open wait again with `--scope` / `--scheduled-at` updates it. The wait budget and notify-only downgrade (#2636) and the non-systemd path are unchanged.
- **distill: the Claude extractor runs the model its receipt names; per-model limits are a quota failure (#2723).** With `CCC_MEMORY_DISTILL_MODEL=provider-default` the isolated `claude -p` got no `--model`, and its trimmed environment drops `ANTHROPIC_MODEL`, so it ran on `~/.claude/settings.json`'s `model` while `effective_model` (the accounting receipt) reported the bridge's `ANTHROPIC_MODEL`. On 2026-11-03..06 a node moved to Opus after a Fable usage limit kept extracting on Fable; 7 jobs failed and every receipt read Opus. The resolved model (explicit setting, else a valid `ANTHROPIC_MODEL`) is now passed as `--model` for both the distill and skill-candidate Claude lanes, so receipt and process agree; Piri is unchanged. `classify_provider_failure` now maps "You've reached your <model> limit" / "You've hit your limit" to `distill_quota_exhausted`, which trips the provider cooldown instead of burning all attempts as `distill_nonzero_exit`.
- Owner lanes without a settings chain (`CCC_BRIDGE_CLAUDE_UNRESTRICTED`, audience-scoped memory) now append the node's Claude Code output style (`settings.json` `outputStyle` → `output-styles/<name>.md`, owner-only-writable, ≤32 KiB, front matter stripped) to the default system prompt, so they follow the same reporting rules — e.g. the `[답변 필요]` block — as governed lanes; gongyung (the only unrestricted node) never asked in that form. MCP routing hints are appended too instead of being concatenated into a plain-string `system_prompt`, which the CLI treats as a full replacement of the Claude Code prompt (#2712).
- Every completed tool call in a Claude bridge turn now also appends one body-free `tool` span to `.telegram_bot/spans/YYYY-MM-DD.jsonl` (`gen_ai.operation.name=execute_tool`, `gen_ai.tool.name`, hashed `gen_ai.conversation.id`, `ccc.tool.scope` main|subagent, `start_ts`, bridge-observed `duration_ms`, `status` ok|error with `error.type=tool_error`). Spans are derived in-process from the SDK frame stream by pairing `ToolUseBlock`/`ToolResultBlock` ids — no `PostToolUse` hook, no settings change. Tool input, output, paths, command text and raw call ids are never stored; at most 256 calls are tracked in flight, unmatched calls are dropped at turn end or session reset, and every failure is swallowed. Same `CCC_SPAN_LEDGER_ENABLED` / `CCC_USAGE_METER_ENABLED` switches (`core/tool_spans.py`, #2684 slice 2).
- Each terminal Claude turn now also appends one body-free `turn` span to `.telegram_bot/spans/YYYY-MM-DD.jsonl` (UTC day) using OpenTelemetry GenAI attribute names (`gen_ai.request.model`, `gen_ai.usage.input_tokens`/`output_tokens`, hashed `gen_ai.conversation.id`) plus `ccc.node`/`ccc.channel`/`ccc.turn_id`/`ccc.outcome`, `duration_ms` and `status`. Keys are allowlisted, strings must be identifier-shaped, capped and redacted, so no prompt/tool/answer text is stored; writes are one `O_APPEND` line in owner-only files and every failure is swallowed. Day files older than `CCC_SPAN_RETENTION_DAYS` (default 14) are pruned at most once per UTC day; `CCC_SPAN_LEDGER_ENABLED=false` (or `CCC_USAGE_METER_ENABLED=false`) turns it off (`core/span_ledger.py`, #2684 slice 1).
- **Turn span output tokens match the cost ledger (#2684 slice 4).** `turn_span_from_claude_result` now sums per-model `output_tokens` whenever model rows exist, like input tokens and the cost ledger, and uses the SDK's top-level `usage.output_tokens` only as a fallback. The top-level value left out auxiliary/subagent models and, not being session-cumulative, its per-turn delta collapsed to 0 on later turns of a session: on one node on 2026-11-07 six turns recorded 51,279 output tokens in spans against 137,598 in the ledger (−62.7 %); with the fix every turn matches the ledger row. New regression tests cover the auxiliary-model and second-turn cases.
- Bridge numbered menus — Matrix/「한데」 `/resume` (Claude and Codex/Crush), both `/revert` steps, and the Danso recovery offer (Telegram and Matrix) — now carry a plain `[Answer needed] choose one` line (the #2665 header, without markdown) right above item 1, so 한데 renders them as a single-choice card (family-messenger#689 shows cards only for marked blocks). `/resume` lists and `/revert` pages hold at most nine items, and `/resume` time lines are indented so the list stays one block. Every menu still takes a bare number and now also takes the card's single `N. label` line (`core/answer_menu.py`, #2676).
- Agent questions: options the owner must answer now sit under the agent-choices-v2 header `**[Answer needed]** choose one` / `choose any` (family-messenger#671). AskUserQuestion degrades to that block (`multiSelect` → `choose any`) and the AskUserQuestion denial tells the agent to write it, so Hande renders exactly those options as a checkbox card; `choose` keeps v1 Hande apps and the Telegram option detector working. The `ccc-report` output style, CLAUDE/USER templates and `gh-pr-flow` say how to write the Korean `[답변 필요]` block and that an option sent back as is selects/approves it (#2665).
- Skill router: the prompt-time hook now offers only skills the calling runtime can invoke — Claude no longer gets Codex-only names such as `ccc-wiki-record` (the Skill tool cannot resolve them). The index still spans every root and records `runtimes` per skill (a name installed in both roots routes for both); `CCC_SKILL_ROUTER_RUNTIME` selects the runtime (default `claude`, where the hook is registered), an unknown value keeps the hook silent, and operator `CCC_SKILL_ROUTER_EXTRA_ROOTS` stay shared. `check-description` and `index` are unchanged (#2658).
- Skill router: copied option replies no longer get candidate injections — approval replies with an explanation tail ("1. 2651 승인 (권장)", "… 승인 — 설명") are recognised as approvals, and replies starting with an option marker ("1.", "2)") are skipped as choice echoes; numbers that are not option markers still route (#2652).
- `ccc-skill-autosave.sh`: node-local `~/.config/ccc-node/skill-autosave.env` (`CCC_SKILL_AUTOSAVE_ENV_FILE`) for the sweep's throughput knobs — `CCC_SKILL_PRESCREEN_MAX_PER_RUN`, `CCC_SKILL_AUTOSAVE_DAILY_CAP`, `CCC_SKILL_PENDING_EXPIRE_DAYS`. Owner-only regular file, parsed never executed, digits only, process env wins; `status` reports `autosave env file: present|absent|unsafe … applied=…` (#2650).
- Auto-mode post-hoc notice: a gate-blocked draft now reads "사유 해결 전까지 보류, N일 지나면 자동 archive(복원 가능)" (N = pending-expiry days) instead of "승인 대기 유지"; approve mode unchanged (#2650).
- **Bridge empties its own unit cgroup before exiting (#2646).** On stop, systemd 255's `KillMode=mixed` final SIGKILL walks `cgroup.procs` one `pidfd_open` at a time, skips only `ESRCH`, and aborts on anything else; the kernel returns `EINVAL` for a reaped session/process-group leader whose members still live — an in-flight Claude Code tool shell during teardown. systemd then logs `Failed to kill control group …, ignoring: Invalid argument`, does not wait for the cgroup to empty, and the next start reuses it (`Found left-over process …`), so old-generation tool processes overlap the new bridge and memory counters span restarts (#2633; 8 of 10 nodes, 263 survivors in one week). `main()` now ends with `sweep_own_unit_cgroup()` (`bridge/utils/unit_cgroup_sweep.py`): it SIGKILLs every other PID in its own cgroup with plain `kill(2)` and repeats until only itself is left (3 s deadline, fail-open). It runs only for the main process of a `ccc-*bridge*.service` unit — cgroup v2 leaf name, `INVOCATION_ID`, and a `systemd` parent are all required, so a test run or tool shell inside a bridge cgroup never sweeps the live bridge. Opt out with `CCC_BRIDGE_EXIT_CGROUP_SWEEP=0`.
- New `UserPromptSubmit` hook `claude/hooks/skill-router.sh` (+ `lib/skill_router.py`, stdlib): scores the prompt against every installed skill's `name`+`description` (BM25 over a cached index of the claude/codex roots, Korean→English synonyms from `lib/skill-router-synonyms.txt`) and injects up to three candidate skills as `additionalContext`; core-listing skills are excluded, short/approval/slash prompts are skipped, ledgers are body-free (`state/skill-router/`), kill switch `CCC_SKILL_ROUTER=0` / `state/skill-router.off` (#2645).
- `autoinstall.sh gate_lint`: new `description-not-routable` gate — a draft's description must retrieve the draft ahead of every installed skill (self-retrieval via `skill_router.py check-description`) and carry ≥ 6 distinct content tokens; `CCC_SKILL_GATE_ROUTABLE=0` disables (#2645).
- `skill-usage-log.sh` tags each Skill/Read use with `"suggested": true|false` when the router suggested candidates for that session; `skill_router.py report [--days N]` joins the two ledgers (hit rate, used-never-suggested, suggested-never-used) (#2645).
- External waits: a `--source merge-queue` wait no longer reports a PR that just landed as `evicted (dropped)`. Right after a squash-land GitHub drops the queue entry a moment before the PR state flips to `MERGED`; the monitor now re-reads an empty entry on a still-OPEN PR 3 times, 5 s apart (counter persisted on the wait record as `queue_empty_polls`), and ends `merged`/`closed` if a re-read shows it, resets if the entry reappears, and only then declares the eviction with its `failed_run_id` (#2118 contract kept) — the same settle `merge-queue-watch.sh` gained in #2208 (#2640).
- `claude/hooks/lib/detached_jobs.py register` takes the job's expectation (`--expect 90m` / `--until "HH:MM"`) and arms the bridge `⏳ Running detached` wait only when the job can finish inside the wait budget (6 h, `CCC_DETACHED_WAIT_BUDGET_SECONDS`), sizing the wait to the expectation; an over-budget job registers without a wait and is flagged `notify_on_exit` (#2636).
- New `detached_jobs.py schedule --unit U --at "<calendar>" --log P -- <cmd…>`: a `systemd-run --on-calendar` transient timer whose wrapper appends `EXIT=` and emits one body-free spool notice on exit (`--print` shows the command); `detached_jobs.py notify --unit U --exit N` writes that notice for hand-written units. The SessionStart sweep shows a not-yet-fired scheduled job as running with its ⏰ time (#2636).
- `bridge-safe-detached-run` skill: wait-budget rule — ⏳ only for work this conversation resumes on; future-time waits and long polls use `schedule` (#2636).
- External-wait monitor: a `detached-job` wait whose unit is still alive at its deadline is no longer ended `expired` (a wake with no result); it is downgraded to notify-only — off the `⏳` status line, polled at a 10 min ceiling for up to 48 h more — and its eventual `EXIT=` is delivered to the owner as one PushNotifier spool notice (`DetachedJob`, same dedup key as `detached_jobs.py notify`) instead of a conversation wake. A vanished unit still ends `lost` as before. `external_wait_cli register --source detached-job --timeout-seconds` above the 6 h default registers notify-only from the start; `/waits` marks such watches `notify-only` (#2636).
- **Bridge memory guard: per-node limits survive `install` and `memory-guard` reruns (#2633).** Per-node `MemoryHigh`/`MemoryMax` values (#2545) live only in the generated `10-ccc-memory-guard.conf`, and a rerun without `CCC_BRIDGE_MEMORY_HIGH/MAX` silently rewrote them to the 50%/75% defaults. Each unset value is now taken from the existing ccc-generated drop-in (marker-checked; hand-written, symlinked or unparseable values are not carried over), then the default; an explicit env value still wins and `50%`/`75%` passed explicitly resets a node. The run prints `keeping the existing memory guard value(s): …`. Ordering is validated on the merged values before anything is written.
- **Skills: the draft→install human gate becomes a machine gate (#2631).** The prescreen reviewer (#2183) now runs on installed nodes: `prescreen.py` also finds `skills-intake-review-handler.sh` in the ccc-node checkout (`~/.claude/self-update.repo`, `/opt/ccc-node`, `~/ccc-node`) and `setup.sh` installs it beside the hooks (seoseo/daegyo reported `handler-unavailable`), and the reviewer procedure falls back to a bundled verbatim snapshot of a2a-nexus `docs/skills-intake-review.md` (`skill-review/intake_procedure.py`, provenance in `SOURCE`) when no checkout exists (bangtong/gongmyoung reported `procedure-unavailable`); the summary records `procedure_source`. In `auto` mode `autoinstall.sh` installs only drafts the reviewer marked `approve`; `revise`/`reject` drafts leave the queue into `skill-autosave-archive/autoinstall-<verdict>-<date>/` (manifest row, `pending_expire.py restore` brings them back — new `archive` subcommand), unscreened or reviewer-error drafts wait for the next prescreen run; the sweep runs prescreen before the installer. The post-hoc notice reports installs · prescreen archives (revise/reject counts) · unscreened, and no longer asks for approval. `CCC_SKILL_AUTOINSTALL_REQUIRE_PRESCREEN=0` restores the deterministic-gates-only behaviour. Nodes stay in `approve` mode until the owner flips them (`ccc-skill-autosave.sh set-mode auto`, #2011-B reversal).
- **self-update: a restart handed to a detached follower is a deferral, not a failure (#2626).** On Termux the restart command (`termux-restart-frontends.sh`) leaves a busy Matrix/hande frontend to a detached follower and exits 0 — correct — but self-update's 60 s health wait then saw the old generation and recorded `external-restart-failed` (exit 7, owner alarm, pending record kept as "failed" until the next tick) although the follower activated the new generation minutes later (gongyung, 2026-11-01). The restart script now keeps a hand-off ledger (`CCC_SELF_UPDATE_RESTART_DEFERRED_FILE`, default `~/.claude/state/self-update.restart-deferred`: `<epoch> pending <frontend> want=<gen> max_wait=<s>`, followers append `… done <frontend> rc=<n>`), self-update clears it before each run and passes the path to the command; a health-timeout with a frontend still pending there is recorded as `external-restart-deferred` (exit 14, audit `activation-deferred`, one calm owner notice naming the frontend and its wait) and the existing next-tick reconcile clears it once the serving generation matches. A follower that already finished unhealthy stays a real failure (7).
- **termux-prepare: a ready generation built without the Matrix extra no longer wedges the node (#2621).** On a Matrix-frontend Termux node one tick's `--extra` probe (`git show <target>:bridge/termux_prepare.py`) failed transiently, so an extra-less generation was built and refused at the promotion gate — correct — but every later tick re-found that "ready" generation on the repoint path, refused it again and never rebuilt; the node stayed on the old generation until an operator deleted the directory (daegyo, 2026-11-01). `termux-prepare-generation.sh` now skips a ready generation that fails `matrix_extra_present` (kept on disk for diagnosis) and builds a fresh one with `--extra matrix`, and the probe distinguishes a failed `git show` (retried once after 2 s, then exit 3 with the pointer unchanged) from a tool that genuinely lacks `--extra`.
- 「한데」 inbound attachments (#2606) now also work where the native bot and the bridge run as different users (the Linux systemd nodes: bot as `native-relay-bot`, bridge as root or as a member of the bot's group). The bridge still takes the spool file over with a `rename` and verifies it, but it now trusts a file owned by the **spool directory's owner** as well as its own uid, and accepts mode 0600 or 0640 (group-readable for a non-root bridge). A spool directory writable by "other" is refused, so only the bot and its group can place files there. Termux nodes (one uid, 0600) are unchanged.
- The 「한데」 (`CCC_CHANNEL=hande`) bridge can now take inbound photos and documents (#2606), following the frame contract in family-messenger `docs/FLEET-WORKER.md` ("첨부 turn — `attachment`", #637). The native bot decrypts the file-v2/v1 attachment itself, so the per-file key never reaches the bridge, and names the plaintext spool file in a new optional `turn.attachment` object. With the new `attachment_frames` knob on (default `false`) and `attachment_spool_dir` set to the bot's spool path, the bridge validates the object (a malformed one is `rejected` with `invalid-attachment`) and takes the file over by renaming it into `BOT_DATA_DIR/matrix-media`. There it checks regular file, same uid, mode 0600, size, sha256 and the Matrix size limits, then runs the Telegram/Matrix image or document prompt labelled `Hande` and deletes the file when the turn ends; a failed check answers once with the Matrix attachment wording. With the knob off, or for an unknown frame version, the turn runs on its `prompt` as before. `MatrixBot._attachment_prompt` gained a `channel` keyword (Matrix default unchanged). Nothing changes on a node until both this knob and the bot's own attachment switch are on, in that order.
- **⏳ status line now covers the session's own background work (#2605, the #2081 §3 follow-up).** The bridge already tracked each Claude session's run-in-background Bash tasks body-free (#2291/#2305) but only used it for session protection; the per-conversation status message showed registered GitHub waits alone, so a turn that left a 15-minute background job behind looked finished. Layer 1 — automatic, no agent action: after the reply, a route whose live session still owns background tasks gets `⏳ Running in background · N background tasks (since HH:MM; resumes automatically when done)` on the same status message (Telegram, Matrix and hande); when the task's terminal frame arrives the handler refreshes the line to `✅ background task finished → continuing (HH:MM)`, which expires like any other finished line. Counts and clock times only — never a command or output body. Layer 2 — optional label: `external_wait_cli register --source local-task --task-id <harness task id> --summary "…"` names one of those tasks on the line; the record is never polled, is closed from the task's own terminal frame (no second wake — the harness is already continuing the session), expires without a wake at its deadline (`⏰ background task watch expired`), and is closed as `lost` on bridge restart. Sessions without the seam (Codex) are unchanged; every new path is fail-open.
- **Detached systemd jobs are external waits now (#2605 layer 3).** `external_wait_cli register --source detached-job --unit <job> --log <path> --summary …` watches a `bridge-safe-detached-run` transient unit: the monitor polls the log's `EXIT=<n>` marker locally (8 KiB tail read + `systemctl is-active`, no GitHub) with a 60 s backoff ceiling, shows `⏳ Running detached · detached job <unit> — …` on the route's status message, and wakes the conversation like a CI wait when the job ends — `success` for `EXIT=0`, `failure` otherwise (`exit=<n>` in the event and `Exit code: n` in the notice), `lost` when the unit is gone without a marker (no log, or a log quiet for 15 min). The resume prompt names the unit and the log path, never its content. `claude/hooks/lib/detached_jobs.py register` arms this automatically on bridge nodes inside a turn (`--no-wait` / `CCC_DETACHED_JOBS_NO_WAIT=1` opt out; `--registry` never arms), so the recipe's job registry and the bridge's ⏳ line come from one command. This is the one background path that survives a bridge restart.
- **hande (#2602): with `status_frames`, the last `⏳` line is re-posted right after every interim.** status-v1 apps drop the sender's transient status bubble when a normal message from it lands, so on turns that post progress interims the `⏳ Working` line vanished until the next heartbeat (5 s at best). A read-only relay count over 24 h showed the chattiest nodes keeping the line on screen only 67–75 % of turn time (others 86–98 %). `_HandeSink.interim()` now re-sends the turn's last `⏳` text as a `kind:"status"` interim immediately after the interim frame; nothing before the first heartbeat, nothing in `status_interims` mode (a plain-interim status would add room messages), nothing when `interim_frames` is off (no interim went out). `health_signals()` reports `status_resent`.
- **The bridge test suite no longer writes runtime state into the checkout (#2600).** `tests/conftest.py` pins `PROJECT_ROOT` to the bridge checkout, so with `BOT_DATA_DIR` unset the global health reporter and task ledger wrote `health.json`, `tasks.json` and `tasks.json.bak` into `<checkout>/bridge/.telegram_bot` — the live bridge's own files on a node that runs the bridge from that checkout, and a file shared by every pytest-xdist worker. Each test process now gets a private `BOT_DATA_DIR` (a `mkdtemp`, removed at exit) that `_reset_bridge_environment` re-applies around every test; tests that exercise `BOT_DATA_DIR` parsing still set or delete it themselves. `tests/test_hermetic_bot_data_dir.py` guards that `bot_data_dir`, `logs_dir`, `session_store_path` and the ledger/health paths resolve outside the checkout.
- **`health.json` is published through a uniquely named temp file (#2598).** `RuntimeHealthReporter` wrote every snapshot via the fixed `health.json.tmp`, so two writers on one data dir could rename each other's temp away and fail with `FileNotFoundError` (seen as a flaky `test_connection_resilience` failure once the bridge suite ran under pytest-xdist). It now writes a `mkstemp` temp in the same directory and `os.replace`s it, as the task ledger and matrix lifecycle already do; the published file keeps its previous mode (`0o666 & ~umask`) and a failed write leaves no temp behind. Regression test: four reporters × 200 concurrent writes on one data dir.
- **External waits can now watch a GitHub Actions workflow run (#2590).**
  `external_wait_cli register --source actions-run --repo O/R --run-id N`
  registers a durable wait on one run (a dispatched build, a bundle, a release
  upload) instead of a PR. The run is resolved through `gh` at registration
  (an unknown run fails closed); its workflow name, run number and head are
  recorded for display. The monitor polls `repos/{repo}/actions/runs/{id}`,
  backing off to 2 minutes, and ends the wait `success` (conclusion
  `success`/`neutral`), `cancelled`, or `failure` (any other conclusion,
  passed to the resumed turn as `conclusion=<value>`). A run held by an
  environment approval (`status: waiting`) stays open; the wait-status line
  shows `(awaiting approval)` and is refreshed when the live status changes.
  `/waits`, wake notifications and the continuation prompt name the run
  (`repo Actions run <id>`) instead of a PR. `gh` "not found" errors are now
  classified as `not-found` (still bounded: three failed reads end the wait as
  `monitor-error`).
- **hande (#2590 A): `wait_status_frames` shows registered external waits after the turn ends.** Matrix keeps one edited/moved/redacted status message per route (#2088); the hande port has no edit or delete, so `HandeWaitStatusMixin` re-sends the shared renderer's `⏳ Waiting for results · …` text as a `notice` frame with `kind:"status"` — posted by a status-v1 bot as a transient `status-<uuid>` line (bottom of the room and room-list preview in the apps, never history or push). Re-sent on `turn_closed`, on a text change and every `wait_status_interval_s` (default 120, 30..240, under the apps' 5-minute expiry) while a wait is monitored; nothing while a turn runs in that room, while no bot is connected, or once nothing is monitored. Default off; needs `notice_frames` too. Enable only after the node's bot knows `notice` + `kind:"status"`. `health_signals()` reports `wait_status_frames` and `wait_status_sent`.
- Main-session model parity between a node's bridges (#2576): the model a Claude conversation runs on without a `/model` choice is now resolved the way the CLI does — `ANTHROPIC_MODEL` (the unit's main-session env) first, then `~/.claude/settings.json` — in the `/model` table, the `/new` session-model sync (Matrix and Telegram) and the session-start banner. Before, settings.json alone was read, so a bridge whose unit env and settings disagreed showed and persisted one model while its turns ran on another. The banner also prints the operator label (`CCC_MODEL_LABEL`) for a persisted model that merely restates the env-routed one, so the Matrix and hande bridges of one node print the same `◆ Model:` line for the same backend.
- The 「한데」 bridge no longer loses notices raised while the native bot is reconnecting (#2563). The startup banner is posted ~2 s after a restart while the bot reconnects to the responder socket ~10 s later, so every restart logged `hande notice dropped`; a background-task completion or CI-wait result in that gap was lost the same way. With `notice_frames` on, such notices (and self-job output whose send fails) are now held in order and flushed when the bot connects, before waiting self-jobs run — at most 16, oldest dropped first, aged out after 10 minutes. `health_signals` gains `notices_pending`; the drop log line now names its reason (`frame-off`, `held-overflow`, `held-expired`).
- The 「한데」 (`CCC_CHANNEL=hande`) bridge now runs self-jobs like the Matrix frontend (#2561). `HandeTransport` had no `enqueue_self_job`, so the CI-wait resume (the "continue once CI is green" turn), yield-and-continue bundles and the Danso auto-resume were all deferred as "no transport/room" and never ran. Self-jobs now run while the native bot is connected and between bot turns, with the Matrix admission rules (owner by default; a family user only in a family room) and idempotent per key; their reply, progress lines and any refused approval go out as `notice` frames. A bot turn that arrives meanwhile is held instead of `rejected` (which would end the owner's message as `uncertain`), and a held `/stop` or `/cancel` cancels the self-job. Not-yet-started jobs persist in `bot_data_dir/hande-self-jobs.json` (0600) and leave it when they start, so a restart never runs one twice. Self-jobs are refused while `notice_frames` is off — that switch also gates CI-wait results and background-task completion notices, which every hande node dropped (`hande notice dropped`) while it stayed at its `false` default; set `"notice_frames": true` in `/etc/ccc-hande/config.json` on nodes whose `native-mls-bot` speaks the frame (#474) and restart `ccc-hande-bridge` at idle.
- **`memory-guard` now applies the limits to a running bridge unit (#2545).**
  `daemon-reload` alone left an active unit's cgroup at
  `memory.high`/`memory.max` = `max` until its next restart, so the #1877
  guard only changed `OOMPolicy` on live bridges. After writing the drop-in,
  `service-systemd.sh memory-guard` now runs `systemctl set-property --runtime
  <unit> MemoryHigh=<bytes> MemoryMax=<bytes>` on an active unit (percentages
  resolved against `MemTotal`, no restart, MainPID kept) and prints the
  effective `/sys/fs/cgroup/<ControlGroup>/memory.{high,max}`; a cgroup still
  at `max` is reported as not applied and exits 1. Inactive units get no
  runtime change. A rerun on an already-current drop-in still applies the
  runtime step, repairing units guarded by the old reload-only version. New
  `memory-guard --remove [--dry-run]` rolls back: removes the generated
  drop-in, reloads, and clears runtime limits with `MemoryHigh=infinity
  MemoryMax=infinity`. Test seams: `CCC_CGROUP_ROOT`, `CCC_MEMINFO_FILE`.
  ~3 GB-RAM nodes need explicit `CCC_BRIDGE_MEMORY_HIGH/MAX` before a fleet
  rollout (bridge/README.md).
- The 「한데」 (`CCC_CHANNEL=hande`) bridge now exits on SIGTERM while the native bot is still connected (#2535). `HandeTransport.run()` used `async with server`, whose exit awaits `Server.wait_closed()` without a bound — and from Python 3.12 that waits for every open connection, which the native bot never closes on its own. The cancelled serving task therefore never reached the `close()` that hangs up: every systemd stop ran into the 70 s `TimeoutStopSec` and was SIGKILLed (resident `claude` children included), and under Termux runit the unit stayed in `got TERM` indefinitely with health `degraded`. `run()` now closes the transport in its `finally` (client first, bounded server wait), and `close()` is idempotent and cancel-safe so `MatrixBot.serve`'s own `close()` joins the same shutdown.
- **Test-only: widen the timing budgets behind the merge-group flake in
  `tests/test_project_chat_codex.py` (#2446).** `_wait_until` now allows 5 s
  (was 1 s) and the two ordered-stall tests pin the terminal-stall bound at
  1.0 s (was 0.05 s). Three merge-group failures in one week (3.11 ×1, 3.12
  ×2) hit only these budgets on loaded full-suite runners; no bridge runtime
  code changes.
- The turn-stall probe can now confirm a dead Claude SDK session when its CLI subprocess has exited, not only when the reader task has already observed the stream end (#2443): `ClaudeTurnLiveness.engine_verdict` reads the subprocess exit code through the same guarded private-attribute path the transport diagnostics use (`sdk_process_exit_code`, shared), so dead-session recovery runs instead of logging `liveness unknown` forever. A silent turn on a running process still reports "unknown" and is never recovered on a guess; that log line now carries the silence length, which liveness arm judged it, and that `/stop` is the manual release, and every unknown verdict is counted in health as `stall_probe_unknown_recent` (last hour, count only — a long-running tool produces the same shape, so no alert).
- An admitted turn that never produces answer text and then goes completely silent — no tool running, no approval pending, no delegated task — is now released after `CCC_SILENT_TURN_STALL_SECONDS` (default 900; 0 disables) with "⏰ Agent went silent for Ns without producing an answer; the turn was released" instead of holding the conversation until `CLAUDE_PROCESS_TIMEOUT` (#2442). The admission deadline is satisfied by the first event of any kind (an approval request from the running turn is enough) and the terminal-stall guard arms only after text, so nothing bounded that gap; it was the second axis of the 2026-10-21 Matrix owner-node incident (#2440), where the request stayed occupied for 2 h+ with every later message answered by the busy notice. The bound uses the same silence clock as the terminal guard (every accepted event re-arms it), takes the same interrupt → drain → abort → close path, counts as a stalled request in health, and is off for the Danso provider, whose subprocess owns its own deadline.
- A user turn submitted while the Claude CLI was running an autonomous turn (a run-in-background `<task-notification>` continuation) no longer waits forever for a terminal frame when the CLI merges that prompt into the running turn and emits one `ResultMessage` for both (#2440; a Matrix owner node, 2026-10-21 10:26 KST: the request stayed `occupied` for 2 h+ while every later message got the busy notice and the stall probe reported `liveness unknown`). The terminal frame is now parked for `CCC_CLAUDE_MERGED_TURN_GRACE_SECONDS` (default 20, clamped 1–300): a turn-bearing frame within the grace means the CLI ran the user turn separately, so the parked result is delivered on the autonomous route exactly as before and the new frame goes to the user turn; no frame within the grace means the CLI coalesced them, so the parked result completes the user turn (its text arrives as the reply to that message). A parked result whose waiter has already given up, or whose reader died, is still delivered on the autonomous route rather than dropped; closing the session cancels the park before failing the turn. The autonomous-turn lifecycle "end" is announced when the window closes, before the park.
- `TELEGRAM_BOT_TOKEN` is now required only for the Telegram frontend (`CCC_CHANNEL` unset/`telegram`) (#2411). `CCC_CHANNEL=matrix`/`hande` settings load without it, and a blank or placeholder value (`your_bot_token_here`) counts as absent (`telegram_bot_token` is `None`). The Telegram channel still refuses a missing token with the same `TELEGRAM_BOT_TOKEN is not configured` message, which now also covers a key that is missing entirely instead of pydantic's bare `Field required`. The Telegram-only consumers (PTB application build, voice/file download URL) refuse a missing token explicitly instead of building a `botNone` URL; the Grok-on-Matrix route still requires the token as its journal identity label (`grok_telegram_identity_mismatch`). The process env > project `.env` > package `.env` precedence and its placeholder fallback are unchanged.
- New chat frontend `CCC_CHANNEL=hande` (#2380 PR-2, family-messenger #420 ⑥): the bridge serves the family messenger's native E2EE bot as its responder over a unix socket (FLEET-WORKER port). `HandeBot` is `MatrixBot` with the hande config (`CCC_HANDE_CONFIG_PATH`, private JSON; `CCC_HANDE_SOCKET_PATH`/`LISTEN_FDS` for the socket) and `HandeTransport`, so commands, the redacted approval snapshot + audit ledger, session continuity, waits and health work unchanged. Device senders fold into actors (`@owner-pc:hande` → `@owner:hande`); unsolicited notices are counted and dropped until the bot speaks the `notice` frame. Docs: `docs/hande-frontend.md`. Telegram and Matrix behaviour unchanged.
- health.json service reason names the process's chat transport by `CCC_CHANNEL` (`Hande:`/`Matrix:` instead of `Telegram:` on those frontends; Telegram unchanged) (#2380 PR-6). `docs/hande-frontend.md` gains operational notes: the bot bounces once when the hande bridge restarts, health wording, notices counted-not-delivered.
- `scripts/install-hande-bridge.sh` (#2380): per-node installer for the hande frontend on system-unit nodes — clones the node's Matrix unit with the channel substituted (provider/profile drop-ins copied, push/relay/nudge excluded, `CCC_PUSH_ENABLED=false` pinned), writes tmpfiles + config, registers frontends/self-update lists, enables the unit; idempotent, `--dry-run`/`--no-start`, hermetic test. `docs/hande-frontend.md` documents the per-node order (token → bot → enroll → bridge → room).
- **hande (#2380 follow-up, status-v1 — family-messenger#560): `status_frames` forwards the `⏳ Working — Ns | <tool>` heartbeat as `kind:"status"` interim frames.** The real counterpart of the Matrix status bubble: a status-v1 bot posts each line under a `status-<uuid>` client_id (no relay push), and the apps show the newest one per sender as one transient bubble that is replaced on every line and dropped when the reply lands — so the Matrix cadence goes through unthrottled. Default off; independent of `interim_frames`; takes precedence over `status_interims` (the throttled stopgap). Enable only after the node's bot is status-v1 (an older bot posts the frame as a plain interim). `health_signals()` reports `status_frames`.
- **hande (#2380 follow-up): `status_interims` is interval-only.** The first live turn after #2579 (2026-10-28 17:28 KST) posted a `⏳ Working` line every 5 s: the heartbeat's tool label carries the Bash command (60 chars) and changes with every quick tool call, and a label change reopened the window. Now only `status_interim_interval_s` does — the first line at once, then one per interval, the line naming the tool running at that moment. Drop accounting with `interim_frames` off follows the same rule (one per interval).
- **hande (#2380 follow-up): `status_interims` forwards the `⏳ Working — Ns | <tool>` heartbeat as throttled interim frames.** Matrix edits one status bubble in place every 10 s; the hande port has no editable bubble, so `TurnSink.status` was a no-op and a long turn looked silent in 「한데」. With `status_interims: true` (default off; needs `interim_frames`) the heartbeat goes out as an `interim` frame — a new room message each time — throttled to the first line when the heartbeat starts, then only on a tool-label change or after `status_interim_interval_s` (default 60, 10..3600). `None` (clear) sends nothing, answer previews (`🔧 …`/`… ▍`) are never forwarded, and with `interim_frames` off the line is counted in `notices_dropped`. `health_signals()` reports `status_interims`. An in-place status bubble needs an app-layer `status` message kind on the family-messenger side (tracked with the live-preview gap).
- hande steward write tools (`room_create/join/invite/remove/close/mode`) now ask the owner inside the bridge before the `tool` frame is sent (#2380 PR-5): same redacted snapshot and `approval-audit` records as a provider approval, through the hande `approval` frame, independent of the node's SDK permission mode — on a node whose bridge runs `auto-approve` the SDK had let `room_mode` through unconfirmed (gongmyoung, 2026-10-19). All eight `mcp__steward__*` are pre-allowed at the SDK level so `approve-each` nodes do not double-prompt; `steward_tools_approve_all` now means read-only tools ask too.
- The hande frontend serves the native relay bot's steward room tools (#2380 PR-4, parity with the Rust responder): `HandeBot` exposes the eight `room_*` tools as an in-process Claude Agent SDK MCP server and forwards each call as a `tool` frame (`tool-result` settles it; `busy`/`steward_timeout`/`cancelled` as before), read-only `room_status`/`room_members` pre-allowed per #378. `ProjectChatHandler.process_message` gained `mcp_servers`/`mcp_allowed_tools`, bound to the `SessionRequest` when the session is created; Telegram and Matrix pass nothing and are unchanged.
- Operations tooling knows the hande frontend (#2380 PR-3): `start.sh` refuses lifecycle actions from a `CCC_CHANNEL=hande` shell (exit 10, like Matrix), `--channel hande --status` renders that frontend's health, and `--channel telegram` drops inherited `CCC_HANDE_*`; the Telegram watchdog and fleet-watch no longer count a hande bridge as the Telegram bridge; self-update's idle gate reads `~/.ccc-hande/health.json` when `ccc-hande-bridge` is allowlisted; doctor reads `.ccc-hande` session stores and distill journals.
- The turn transport seam (`TurnSink`, `TurnResult`, `TurnRunner`, `TransportPort`) now lives in the channel-neutral `telegram_bot.contracts.transport` (#2380 PR-1, family-messenger #420 ⑥). Pure relocation: `core.matrix.transport` re-exports the same objects, and the duck-typed mirrors in `core.matrix.bot` / `core.grok_matrix_bot` are gone — the contract has no `nio`/`telegram` imports, so those modules keep importing without the Matrix SDK. No behaviour change for Matrix or Telegram.
- Piri/Codex working-state `session_end` archives (#2361) are content-addressed (`sha256("session_end" NUL payload)`, no longer keyed by session id) and share names with the Claude `notify.sh` writer; an identical snapshot is re-stamped instead of duplicated, and the newest `CCC_SESSION_ARCHIVE_KEEP` (default 200, `0` disables) are kept after each write. `pre_compact` checkpoints keep their 30-file retention.
- Tests: the 3.12 full-suite failure of `test_terminal_stall_preserves_interrupt_cancel_abort_close_order` (#2349) is fixed. The terminal-stall grace (0.05 s in the test) counts from the first text event, so on a loaded runner applying that event used up the bound before the next read was scheduled; `_read_bounded_event` then correctly took its expired-bound branch (interrupt → abort, no read to cancel) and the assertion, which expects a pending read, saw `['interrupt', 'abort', 'aclose']`. The observed `Event loop is closed` was an unrelated unraisable warning from `test_danso_runtime`. A new `_pin_terminal_stall_bound` helper fixes the selected TERMINAL_STALL bound so each test exercises one branch deterministically: the order test and `test_cancellation_during_interrupt_reaps_read_before_iterator_close` (same latent assumption) pin 0.05 s, and a new `test_expired_terminal_stall_bound_interrupts_and_aborts_without_a_read` pins 0.0 to cover the no-read branch. No production code changed.
- `SessionRequest.mcp_allowed_tools` (#2345): a caller may pre-approve tools of its *own* `mcp_servers` (`mcp__<server>__<tool>`, server must be one of the request's servers) so they run without the per-call approval round trip; built-in tools and other bundles' tools are rejected at validation. The Claude adapter passes the list as the caller bundle's `allowed_tools`. First consumer: family-messenger's read-only steward tools (`room_status`, `room_members`; jinwon-int/family-messenger#378). Requests without the field are unchanged.
- `SessionRequest.mcp_servers` (#2340): callers can hand caller-scoped MCP servers (SDK `mcp_servers` shape, including in-process SDK servers) to the Claude adapter; `_build_options` merges them after the execution-profile bundles through `merge_mcp_bundle`, so a name collision with a fleet bundle fails closed and no tool allow-list is widened. First consumer: family-messenger's native-mls responder steward tools (jinwon-int/family-messenger#372 P4). Requests that do not set the field are unchanged.
- **Audience-routed distill jobs are closed, not stranded, after a memory-mode switch (#2333).** After a node switches `CCC_BRIDGE_MEMORY_MODE` from `audience-scoped` to `off`/`curated`, audience-routed jobs left at `local_sink_status=pending` (or `retryable_failed`) were never claimed again. The node-global local sink still never adopts them — audience content may belong to a non-owner audience and the global memory is the owner's own — but now closes them as superseded, writing nothing to the global or any audience store. The state is stored rollback-safe with no new status value: `local_sink_status=terminal_failed` plus `error_code=local_sink_superseded_route`, so an older bridge reached by a self-update rollback parses it as plain terminal work instead of failing every `list_jobs()`/`recover_stale_running()` sweep. Only the status, `error_code` and `updated_at` change; extraction output, route and attempt counters are kept, and Wiki-sink writes no longer erase the marker. Switching back to `audience-scoped` makes exactly these marked jobs claimable again like `pending` (attempt counter preserved), so each is written to its original audience once; other terminal failures are never resumed. Superseded jobs age out under journal retention like `done`/`unroutable`, but are exempt while audience routes exist. With no node-global sink composed (privacy gate), routed work stays `pending` as before.
- **fix(memory): Codex distill snapshots read the Codex CLI 0.149+/0.160 item
  format, and a thread with no speech is no longer an empty success (#2316 C).**
  0.160.1 rollouts record no `event_msg/user_message` at all: speech lives in
  `event_msg/item_completed` turn items (`UserMessage`/`AgentMessage` with a
  `content` part list), so the rollout reader returned zero messages and four
  live jobs ended `extraction_done` with `snapshot_bytes=0`. The rollout reader
  now maps both the legacy events and the `item_completed` items (only
  `event_msg` records; `response_item` messages stay ignored), and drops a
  legacy event when an unmatched turn item of the same role carries the same
  text, so one utterance is never counted twice while legacy-only speech is
  kept. `thread/read` mapping (verified against the 0.160.1 app-server v2
  schema: `userMessage{content: UserInput[]}` / `agentMessage{text}`) also
  accepts the PascalCase core spelling and an agent `content` list. Only speech
  counts against `TranscriptBounds.max_items` on both paths, so a tool-heavy
  tail no longer exhausts the budget before any message; the RPC walk is capped
  at 20,000 raw items, and the rollout reader widens once to its 16 MiB byte
  bound when the default tail window holds no speech. A readable thread that
  yields no speech now falls back to the rollout file and otherwise raises the
  retryable `SnapshotUnavailableError`, per the `distill_types` contract.
- **Memory: a distill job is never snapshotted by another provider's reader,
  and a missing Claude transcript no longer counts as an empty conversation
  (#2316 A/B).** The snapshot worker read every journal job with the bridge's
  current runtime, so after a codex->claude switch the departing Codex
  session's `provider_switch` job (a UUID thread id that also passes the
  Claude session-id check) was read by the Claude reader, which returned an
  empty snapshot: the job completed with no memory and nothing reported it.
  The worker now routes each job by its own provider. A Claude job left by a
  claude->codex/piri switch is read from the same served transcripts directory
  `ClaudeRuntime` uses; a Codex/Piri/Danso job with no reader in this bridge
  stays retryable as `snapshot_provider_mismatch` and ends as
  `max_attempts_exceeded` (visible in the journal) instead of a terminal
  `invalid_snapshot_request` or a silent empty success. `read_claude_snapshot`
  now raises `SnapshotUnavailableError` for a missing transcript file, like
  the Codex/Danso/Piri readers.
  The retry window is the snapshot worker's 5 attempts times
  `distill_extraction_poll_interval` (default 300s, about 25 minutes): a
  job left behind by a provider switch is read only if the bridge switches
  back within it; otherwise the loss is now visible instead of silent.
- **`start.sh --channel matrix --status` now shows the Matrix frontend's
  health instead of the Telegram bridge's (#2312).** `--status` always rendered
  `<path>/.telegram_bot/health.json` with the Telegram pid file, whatever the
  requested or inherited channel, so an operator asking whether the Matrix
  frontend was idle saw the Telegram bridge's `Turn occupancy: idle` while a
  Matrix turn was running. For the Matrix channel `--status` now finds the live
  frontend for the path (the same channel-aware match `--stop` uses), reads
  `BOT_DATA_DIR` and `CCC_AGENT_PROVIDER` from that process's environment
  (a relative data dir resolves against the frontend's working directory),
  prints the health path it used and renders that file with a `Matrix`
  transport line. It never falls back to the Telegram file: no frontend reports
  `unavailable`, several frontends or an unreadable data dir report `degraded`.
  The Telegram `--status` output is unchanged. `utils/health_render.py` takes
  an optional fifth `transport_label` argument (default `Telegram`).
- **Restart gating no longer reports a provider autonomous turn as idle
  (#2305).** After a run-in-background task finishes, Claude Code injects its
  `<task-notification>` and continues without a bridge-submitted turn. The
  agent-session registry only counts `send_turn` turns and the finished task had
  already left the background tracker, so `workload_snapshot()` returned 0 and
  `health.json` published `turn_occupancy: idle` — on both the Telegram and
  Matrix reporters — while the CLI was still running tools. Self-update's idle
  gate, `termux-restart-frontends.sh` and the operator check in
  `docs/bridge-ops.md` all trust that value. The #2291 seam
  (`autonomous_turn_inflight`) only reached the session resource guard.
  `ProjectChatHandler.workload_snapshot()` now folds each resident session's
  autonomous turn in, through a new Claude `autonomous_workload_snapshot(now)`
  that ages the turn from its first frame (falling back to the boolean seam with
  age 0 for runtimes that only expose that). A dead reader still clears it.
  `foreground_workload_snapshot()` is unchanged: no bridge `wait_for` bounds an
  autonomous turn, so the request-lifetime alert must not see it.
- **Session guard evicts on RSS only under real host memory pressure (#2298).**
  On a 4 GiB host the RSS watermark sits at its 1024 MiB floor and an idle
  bridge tree (bridge, `claude`, a few stdio MCP servers) already reaches it,
  so `memory_high` fired on almost every guard tick while more than half of
  the host's memory was still available. Each eviction only bought a cold
  start of the CLI and its MCP servers. `CCC_BRIDGE_SESSION_TREE_RSS_LIMIT_MB`
  is now a necessary condition: idle sessions are evicted for RSS (and an
  idle Codex runtime is recycled with `rss-high`) only while `/proc/meminfo`
  `MemAvailable` is also below `max(512 MiB, 15% of MemTotal)`. If
  `MemAvailable` cannot be read (restricted `/proc`, older kernel), the
  watermark alone decides as before, so pressure protection never silently
  disappears. TTL and LRU-cap eviction are unchanged, and busy sessions stay
  spared (#2294). The eviction log line now names the branch and the host
  state, e.g. `reason=rss:1 ... mem_available_mb=256.0` (`ttl` / `lru` /
  `rss`; `n/a` when not probed or unreadable).
- **The Matrix `⏳ Waiting for results` status moves back to the room bottom
  when buried (#2288).** The per-conversation external-wait status (#2088) was
  only ever edited in place, and an `m.replace` keeps the original timeline
  position, so after the owner's next message and the reply it stayed buried
  for good. It now follows the `⏳ Working` bubble's rule: while it is still the
  room's newest event (or its own latest edit is), changes are edits; once
  newer events have landed, the next sync redacts it and posts the current text
  again through the durable outbox (after the reply row, so it lands last) —
  while a wait is still being watched; a line that only shows finished waits
  is edited in place and expires as before (the resume turn's reply already
  announced the result).
  Planner (`plan_status_update`) gains a `move` action behind a `buried` flag
  that only the Matrix projection sets — Telegram keeps editing in place. The
  store entry carries two optional facts, `tail` (latest edit event id, from
  the new `edit_notice_event`) and `posted_epoch`; two guards stop a repost
  loop: the outbox `delivered` hook never moves (the fresh row's `/sync` echo
  is not in yet) and a status posted under `MOVE_MIN_INTERVAL_S` (10 s) ago is
  left alone. Still an `m.notice`, so clients do not notify on the repost.
- readable renderer: list spacing renders the same on telegramify-markdown 1.2.x and 1.3.0+. 1.3.0 stopped eating the blank line after a list ("Blocks after a list keep their blank line"), so the gap filler that compensated for it doubled list gaps (items 1 → 2 blank lines, list end → next block 2 → 3) and failed `test_tg_md`/`test_tg_entities` on the weekly lock PR #2279. Between two list items the gap is now filler lines without a real blank (renders `spacing - 1` on every version); after a list the filler count follows the installed telegramify version (`converter_keeps_list_blank`, `importlib.metadata`), so a node whose venv lags its checkout keeps uniform spacing (#2280).
- Matrix voice replies (`MATRIX_VOICE_REPLY`) are now synthesized in a background task after the turn, so the finished text answer is no longer held back for up to 120 seconds. When synthesis ends, the speech is filed by the parent turn's state in one store transaction: queued behind a recorded answer, held for a still-running turn, or discarded with its file when the turn was stopped, timed out or failed, so no held file is orphaned behind an already-finished turn. `/stop` in the room and bridge shutdown cancel in-flight synthesis and remove its temporary files; synthesis failures only log. The default stays off pending re-review.
- Voice delivery strategy: replies with more than 2000 Hangul syllables stay text-only, matching the existing English-word limit by spoken length (applies to Telegram voice replies too).
- **Self-update notices go to each node's own Matrix room by default (#2242).**
  `CCC_PUSH_FLEET_RELAY_DIRECT_EVENTS` now defaults to `SelfUpdate` (was
  empty), so in fleet relay mode a node's ccc-node self-update notice takes
  the #2227 owner-room path instead of the 🔔 fleet alerts room; every other
  record still goes to the relay. An explicit value replaces the default
  (list `SelfUpdate` to keep it; an empty value sends everything to the
  relay). Nodes with `~/.claude/self-update.notify` = `none` stay silent.
- **Task heartbeat default 10s → 5s (#2233).** The "⏳ Working — …" status
  bubble now appears 5s after a turn starts and refreshes every 5s
  (`CCC_HEARTBEAT_THRESHOLD_SECONDS` / `CCC_HEARTBEAT_UPDATE_INTERVAL_SECONDS`
  defaults; the `project_chat` fallbacks and the Matrix `STATUS_MIN_INTERVAL_S`
  throttle follow). The turn-loop tick (`TYPING_INTERVAL`, shared by typing
  refresh and the heartbeat check) drops 4s → 2.5s so a 5s interval lands on a
  5s tick instead of the next 8s one; typing refresh is now every 2.5s (under
  Telegram's ~5s expiry). Per-node env overrides keep working.
- **Prepared restart no longer refuses a healthy bridge when a health heartbeat
  lands mid-read (#2230).** The serving-generation check rejected `health.json`
  whenever the bot's atomic `os.replace()` swapped it between `open()` and
  `fstat()` (the opened inode then has zero links), so the single-shot pre-stop
  and post-recovery checks failed at random with `serving_generation_unverified`
  (restart rc 6, or 8 after a recovery). Only hardlinked aliases are rejected
  now; owner, mode, regular-file and freshness checks are unchanged.
- **Matrix frontend: fleet-relay mode can keep owner-personal notices in the agent's own room (#2227).** Relay mode (#2182) sent *every* push-spool record to the 🔔 플릿 알림 room, so on a Termux node the important-mail notices (`event: mail`, 24 records), the daily schedule brief and lotto results moved out of the owner's direct room along with the operational alerts. New `CCC_PUSH_FLEET_RELAY_DIRECT_EVENTS` (comma-separated `event` values, default empty = unchanged) routes the listed events to the owner room as the agent — same format, dedup window and rate limit — while everything else still goes to the relay. The early relay notifier (#2207) now receives the opened transport; before that, and on a transient room failure, a listed record waits in the spool (later listed records wait behind it) without blocking relay records, and the transport-failed exit drain counts only relay-bound records. No owner room configured → the listed record goes to the relay rather than nowhere. Relay-mode `run()` no longer looks up the owner room at start, so a failed lookup can no longer take the relay drain down.
- **Task heartbeat default 15s → 10s (#2213).** The "⏳ Working — …" status
  bubble now appears 10s after a turn starts and refreshes at least every 10s
  (`CCC_HEARTBEAT_THRESHOLD_SECONDS` / `CCC_HEARTBEAT_UPDATE_INTERVAL_SECONDS`
  defaults; the `project_chat` fallbacks and the Matrix `STATUS_MIN_INTERVAL_S`
  throttle follow). Per-node env overrides keep working. The refresh loop still
  ticks every 4s (typing refresh), so the observed cadence is 10–14s.
- **Matrix frontend: in fleet-relay mode the push spool drains before — and without — the Matrix session (#2207).** The spool notifier used to start only after `transport.open()`, so on a node whose DNS was down (three reboots across the fleet) the homeserver lookup failed first, the process crash-looped, and the Telegram bridge's own `telegram_init_retry_loop` alerts sat in the spool for 48 min / 10 h although the relay is reachable by tailnet IP. With `CCC_PUSH_FLEET_RELAY_URL` set the notifier now starts ahead of the transport (relay delivery never touches Matrix; `MatrixSpoolNotifier` accepts `transport=None`), and when the open fails the process waits up to `CCC_PUSH_FLEET_RELAY_EXIT_DRAIN` seconds (default 15, 0 = off) for the spool to empty before re-raising. A relay notifier started early is not registered a second time as a task-group leg; room mode (no relay URL) is unchanged.
- **Startup banner stays in the agent's own room; self-update notify mode
  (#2182).** Owner decision 2026-10-09: the Matrix `🟢 … 기동` banner is
  per-agent, so it is posted in the agent's room again even in fleet relay
  mode (reverts the #2192 spool routing). `ccc-self-update.sh` gains
  `~/.claude/self-update.notify` / `CCC_SELF_UPDATE_NOTIFY` (`all` default,
  `none`): `none` queues no owner notification at all and only logs
  `notify=suppressed`, for nodes whose channel must stay quiet on updates.
- **Fleet alert sender prefix (#2182).** The relay receiver prefixes every
  queued alert with `[<agent name>] ` (from the optional `--labels` JSON on
  the relay host, re-read on change; unknown nodes show their id) so the
  owner sees which agent an alert came from in the first line.
- **Matrix spool notifier: fleet alert relay mode (#2182).** With
  `CCC_PUSH_FLEET_RELAY_URL` set, push-spool records (self-update, agent-cron,
  fleet-watch, health alerts) are forwarded to the central fleet alert relay
  as an HMAC-signed POST (`X-Fleet-Node` / `X-Fleet-Timestamp` /
  `X-Fleet-Signature`, secret from the owner-only
  `CCC_PUSH_FLEET_RELAY_SECRET_FILE`) instead of being posted into the owner's
  direct room *as the agent* — the room that also carries the agent's progress
  bubbles. Archive/dedup/rate-limit/fan-out semantics are unchanged; a
  transient relay failure keeps the record for the next cycle, a 4xx refusal
  archives it, and a misconfigured relay (missing or group-readable secret)
  keeps records and logs instead of falling back to the agent room. The owner
  room is not required in relay mode. Telegram delivery is untouched.
- **Fleet alert bot, relay host side (#2182, part 2).** `scripts/fleet-alerts/`
  adds the receiver for the bridge's relay mode (`/v1/alerts`: HMAC
  verification, per-node secret file = allowlist, replay skew, body cap,
  owner-only SQLite queue with a dedup window so a node's retry after a lost
  2xx never doubles a message) and the send-only `@fleet-alerts` Matrix
  sender (ccc-node E2EE transport, inbound admission disabled, stable txn
  ids) that drains the queue into the owner's "🔔 플릿 알림" room, with
  systemd unit examples, a provisioning/rollback runbook and hermetic tests
  including a bridge-client ↔ receiver round trip.
- **Claude: between-tool progress notes are no longer dropped on Fable 5.x / Opus 5.5 (#2161).**
  Since the main sessions moved to `claude-fable-5-1`, every turn went silent:
  no interim narration reached Telegram/Matrix and the `⏳ Working` bubble was
  created once and only edited in place (never buried, never reposted at the
  room bottom). On that model generation the text written between tool calls
  comes back as a signed progress-update `thinking` block right before the
  `tool_use` it introduces (`thinking.display: "updates"`), not as a `text`
  block — a gwakga transcript showed 1 text block against 22 non-empty
  thinking blocks holding the narration verbatim — and the Claude adapter
  routed every thinking block to the private reasoning channel. Non-empty
  thinking blocks from `claude-fable-5*`, `claude-mythos-5*` and
  `claude-opus-5-5*` now take the same interim path a text block does (own
  message boundary, delivered on the next tool start); the API's
  interrupted-response sentinel is skipped and other models keep thinking
  private. `CCC_CLAUDE_PROGRESS_THINKING=false` is the kill switch;
  `CCC_CLAUDE_PROGRESS_THINKING_MODELS` overrides the prefix list.
- **Matrix: a refused attachment is no longer dropped without a word (#2159).**
  A client that sends media inside an encrypted room as a plaintext `url`
  (no `content.file`, e.g. family-chat web before family-messenger#308) made
  matrix-nio return a `BadEvent` — its decrypted `m.file`/`m.image` schema
  requires `file` — and the transport discarded it with no job, no meta and no
  notice; the owner had to ask whether the file arrived. A decrypted media
  `BadEvent` is now routed through `_admit_media()` and recorded body-free as
  `plaintext-attachment-refused` or `malformed-attachment`. A verified, trusted
  allowed sender gets one `📎 첨부를 읽지 못했습니다…` notice per refused event
  (direct rooms, or family rooms that address the bot; 24 h window). The #1795
  policy is unchanged: plaintext or malformed attachments are never run.
- **Danso evidence-first resume hands back what the interrupted run already read (#2157).**
  A long task that only read files before it was interrupted (timeout, compaction
  or provider failure) used to restart from zero: the Continue prompt said
  "inspect first", native compaction had already dropped the reads, and nothing
  was on disk — one lane re-read the same eight files 18–22 times across four
  resumes without writing a line. The recovery summary (`danso_recovery._summarize`,
  the same locked journal read as before) now builds a bounded, redacted
  **read ledger** (up to 40 paths with counts, read/write totals, the last three
  agent notes) and `RecoverySnapshot.continuation()` includes it as
  `read_ledger` / `recent_agent_notes` with guidance not to re-read listed files.
  When the run only read (≥60 reads, 0 writes) the prompt asks for a checkpoint
  file (`NOTES-<task>.md`) and the first deliverable before any further reading;
  a file read ≥5 times adds a milder note. The user-facing recovery summary shows
  the same counts. Both Telegram and Matrix use this prompt; safe `/task_resume`
  (native journal resume) is unchanged. Long-task failures
  (`danso_timeout`/`danso_compaction`/`danso_provider`/`danso_provider_timeout`/
  `danso_adapter_error`) now log the last body-free `DANSO_TASK` checkpoint
  (state/stage/requests/tokens/elapsed) for diagnosis. Mid-turn repeat detection
  stays native (`--task-repeat-limit`); the bridge never sees tool bodies.
- `FleetAlertRelay.get_receipt(key)` reads one alert's receipt view over the signed `GET /v1/receipts/<key>` endpoint (#2137): `None` when the relay knows no such alert of this node, `RelayRejected` for a final refusal or a malformed answer, `RelayError` when unreachable. Helpers `canonical_get`, `receipts_url`, `normalize_alert_key`; constants `ALERTS_PATH`, `RECEIPTS_PATH`, `RECEIPT_SCHEMA`, `ALERT_KEY_RE` now live in `fleet_alert_relay` (the receiver imports them). POST behaviour unchanged.
- **Autonomous between-turns continuations get the conversation route (#2122).**
  When the Claude CLI continued on its own after a background-task
  notification, the bridge's user turn had already ended and cleared its
  active-turn route, so external-wait and continuation registrations in that
  window failed `route-unavailable` and every approval was denied
  `turn=none` — read as a route vanishing mid-turn. The session now announces
  the autonomous window through an optional `set_unsolicited_lifecycle` seam;
  the bridge publishes the route for it under the `autonomous` owner and
  clears it after the terminal result. Route entries carry an `owner` stamp
  (`turn:<generation>` or `autonomous`) and `clear_active_turn` removes only
  its own, so one turn's `finally` can no longer erase a route another turn
  of the same conversation re-published. Approval denials in that window keep
  the same fail-closed decision but log `turn=autonomous` with their own
  message. Both CLIs' `route-unavailable` payloads now include
  `fresh_routes`, `reason` (`none`/`ambiguous`) and `routes_path`.
- **External waits can watch a merge queue (#2118).** A queued PR whose
  speculative group run fails is dropped silently — it stays OPEN with its
  approval and no check or state change — so the check-rollup wait never woke
  on it (ccc-node#2113 sat evicted until the owner noticed). `external_wait_cli
  register --source merge-queue` records a `github_merge_queue` wait that polls
  the PR's `isInMergeQueue`/`state` over GraphQL and ends `merged`, `evicted`,
  or `closed`; a pushed head still supersedes. An eviction looks up the newest
  failed `merge_group` run on the PR's `gh-readonly-queue/…/pr-<n>-` branch and
  carries its id in the wake notice and the resume prompt
  (`[external_event: github_merge_queue terminal=evicted … failed_run=<id>]`).
  A PR never seen in the queue is judged only after a 180 s grace
  (`reason=never-enqueued`). `merged` and `evicted` resume the conversation;
  `closed` notifies only. GraphQL errors retry like other transport errors.
  The status message and `/waits` name the merge queue. The default source and
  its prompt text are unchanged.
- **Single-file HTML reports under an `artifacts/` directory are deliverables (#2109 C).**
  `html`/`htm` stay off the general sendable list — an ordinary coding turn
  that says "I edited `public/index.html`" must not push web source to the
  chat — but a path with an `artifacts` directory component before the file
  name (e.g. `~/.claude/state/artifacts/fleet-matrix.html`) now matches the
  shared `FILE_PATH_RE` and is sent like any document, on Telegram and Matrix
  alike. The gate is in the regex (`ARTIFACT_ONLY_EXTENSIONS`,
  `ARTIFACT_DIR_NAME` in `core/deliverables.py`), so both frontends inherit
  it without further changes; the existing is_file/size/scope checks still
  apply. Pairs with the `fleet-html-report` skill, which writes its reports
  there.
- **External-wait status message on Matrix (#2088, stage 2 of #2081).** The
  Matrix frontend now keeps the same ONE per-conversation `⏳ Waiting for
  results · PR #… CI` status as Telegram, on the shared renderer, planner,
  flag (`CCC_EXTERNAL_WAIT_STATUS`) and `status-messages.json` store. The
  first message is a durable outbox notice queued after the turn's reply row,
  so it always lands below the reply with the outbox's pinning, room gate and
  retry; the sender records the Matrix event id a delivered row became (new
  idempotent `jobs.sent_event` column, written in the same transaction as the
  part acknowledgement) and a `delivered` runner hook adopts it. Later
  changes are `m.replace` edits of that event, the clean-up is a redaction,
  and a refused edit re-posts only while a wait is still monitored.
  Triggers: a new transport `turn_closed` runner hook (every turn, including
  external-wait resume and continuation self-jobs), every terminal transition
  in the monitor (`status_syncer`), Matrix `/cancelwait`, and a bounded
  background reconcile after start. Syncs are serialized per bot.
  Registered as side-effect operation `matrix.external_wait_status`.
- **Telegram: the remaining turn paths refresh the wait status (#2088).** The
  skills prompt, `/task_resume`, the slash `run_task` closures (`/command`,
  skill slash commands) and the numbered-option callback now refresh the
  route's status after their reply, like the main message path (stage-1 gap).
- **The Matrix external-wait status line is an `m.notice` (#2088).** The
  per-conversation `⏳ Waiting for results` message went out as `m.text`, so
  clients could ping or notify on a bot status line. The first send (a durable
  outbox row, marked by `jobs.body = "notice:m.notice"` on a `$notice-` row,
  including the plain-text 413 retry), its `m.replace` edits (`edit_notice`)
  and their `m.new_content` are now all `m.notice`. Assistant replies and every
  other bot notice stay `m.text`. Inbound: the bot's own `m.notice` events now
  count as trusted reply parents (`_trusted_text`), so a reply to the status
  message is quoted with its text after a cache miss or restart, and a
  successful `edit_notice` refreshes the reply cache so a reply quotes the
  current status, not the first one. The bot's own notices and their edits
  are still never admitted, refused or counted as unsupported kinds.
- **Retry-loop alerts repeat while an outage lasts and name its cause
  (#2086).** The Telegram `telegram_init_retry_loop` alert used to fire once
  per outage: during a 10-hour node DNS outage (7,079 failed
  `initialize()` attempts) the owner got one alert at minute one and nothing
  until recovery. A lasting outage is now re-announced 10 min and 1 h after
  it began, then every 6 h, each reminder with the elapsed time and failure
  count and its own spool dedup key (`…:stage<N>`), so a spool consumer
  never collapses it into the first alert. A slow loop that skipped several
  offsets sends one reminder, not a burst. Every alert, and the recovery
  notice (total duration + failure count), names the failure kind —
  `dns`, `tls`, `connection_refused`, `http_error`, `timeout` or `other` —
  and the deciding exception class, found by walking the
  `__cause__`/`__context__` chain (PTB `NetworkError` → `httpx.ConnectError`
  → `socket.gaierror`), never the message text. The Matrix frontend's
  `matrix_crash_loop` alert uses the same schedule and classification
  (`crash-budget.json` gains `streak_started_at`, `alert_stage`,
  `last_cause`). Schedule and classifier are pure functions in
  `utils/health_alerts.py` (`outage_realert_stage`,
  `classify_network_failure`).
- **The Matrix frontend now says when its crash loop is over (#2086).**
  `matrix_crash_loop` alerted when a streak of rapid unclean exits began and
  repeated while it lasted, but the end of the streak reset the record
  silently, so the owner never learned the frontend had recovered. A
  timer started after the start-up back-off now marks the run stable after
  `CCC_PROCESS_CRASH_WINDOW_SECONDS`; if the streak had alerted, one
  `matrix_crash_loop_recovered` notice is spooled with the streak length,
  the outage duration and the last exit's exception class name — a
  constant template, never an exception message. A start that finds the
  previous run outlived the window while the streak was still unannounced
  sends it instead (exactly once either way). A streak that never alerted
  ends silently. An orderly stop is not a recovery: the notice waits for a
  later run that stays up. The notice has its own code and so its own
  spool dedup key, so it is never folded into a crash-loop alert and never
  suppresses a later streak's. `crash-budget.json` gains an optional
  `unrecovered` snapshot; records written by the previous version are read
  as before, and an alerted streak recorded by it is still owed its notice.
- Codex now records successful, matched SKILL.md command reads in the shared skill-usage ledger for Telegram and Matrix. Capture excludes failed reads, path mentions and duplicate completions, preserves audience isolation, and bounds background logger work.
- **External-wait status message (#2081, stage 1 — Telegram).** When a turn
  ends while the conversation still has registered CI waits, the bridge posts
  ONE silent status line per conversation (`⏳ Waiting for results · PR #598
  CI — <next step> (registered 12:34, up to 6h)`, one line per wait,
  chronological, summary credential-redacted) and then edits that same
  message as waits finish (`✅ CI green → continuing`, `❌ CI failed →
  investigating`, `⚠️ CI cancelled`, `🔀 head moved`, `⏰ expired`,
  `🚫 cancelled by owner`). Once no wait is being monitored the message shows
  the outcomes from the last 30 minutes, or is deleted when there are none.
  Exactly one message per route; nothing is sent for a route with no waits.
  Edit/delete failures (`message is not modified`, `message to edit not
  found`, …) are swallowed fail-open and a vanished message is re-sent only
  while something is still watched. Triggers: after the reply on the normal
  user-message path (text, voice, queued follow-ups), after an external-wait
  resume or continuation turn's reply, on every terminal transition inside
  the monitor (new optional `ExternalWaitMonitor(status_syncer=…)`), and
  after `/cancelwait`. A bridge restart reconciles stored messages (refresh,
  finalize, or delete). New `CCC_EXTERNAL_WAIT_STATUS` flag (default on);
  store at `.telegram_bot/external-wait/status-messages.json`; renderer and
  store are channel-neutral in `core/external_wait_status.py` so the Matrix
  frontend can reuse them once its outbox returns event ids (follow-up).
  Registered as side-effect operation `telegram.external_wait_status`.
- Recognize generated CPython caches backed by managed skill sources without hiding source drift; reconcile cached skills atomically so normal helper imports no longer block self-update.
- Matrix replies to encrypted attachments now include the original file or image in provider context. Reply originals are staged separately from new attachments with the existing integrity, size and cleanup checks; an unavailable original is marked explicitly.
- **External-wait resume and continuation turns no longer reuse the sender's
  DM session inside a group (#2075).** Both bridge-started runners looked up
  `get_session(user_id)` — the sender's DM row — and then ran the turn in the
  record's group `chat_id`, so DM context could continue inside a family room
  (and a valid group wait was often skipped as `session_moved`, because the
  guard compared it with the DM session). The Telegram resume, its
  session-moved guard and the continuation runner now resolve the session
  through the same `_conversation_key(user_id, chat_id)` an ordinary turn
  uses, so they honour `CCC_TELEGRAM_SESSION_SCOPE` (`per-user-chat`,
  `shared-groups`, `shared-all`) exactly like a user message. DM records keep
  resolving the DM row. Matrix already used the conversation key and is
  unchanged.
- Skill-candidate collector no longer burns autonomous budget on a persistently failing backend (#2049): a job is quarantined after 5 consecutive failed provider attempts (no more retries or usage reservations; existing over-cap retry records are quarantined on the first sweep), retry records and the sweep warning now carry the body-free provider `exit_status` next to the classified error code, and the collector is only composed with usage metering and a finite autonomous budget — the same gate as distill extraction, sharing its `CCC_MEMORY_DISTILL_ALLOW_UNBOUNDED=1` opt-in.
- **`mcp-setup.sh --browser-only` (#2044).** Repointing `fleet-browser`
  (`CCC_BROWSER_MCP_HOST=<ssh destination>|off ./claude/mcp-setup.sh --browser-only`)
  now touches that one user-scope server only: no family/searxng/context7/
  firecrawl registration and no `claude mcp list` health check. A full run
  still registers everything, which on nodes that get those servers from the
  bridge bundle added them to `~/.claude.json` — Firecrawl key included.
  Missing host exits 2 without changes; `--family-only` and `--browser-only`
  are mutually exclusive. 12 new cases in `claude/mcp-setup.test.sh`.
- **Danso: every session now starts with the fleet merge policy, so Danso stops
  polling indefinitely for PR approvals.** Danso sessions had no merge skill in
  their lane and only a node-local autosaved "wait for the other account's
  approval" skill, so they requested seoseo-ai/jinon86 approval and polled
  without end. The bridge now installs `bridge/core/danso_fleet_rules.md` as
  `<danso HOME>/.pi/agent/AGENTS.md` at every start (Danso reads it at every
  session start in both memory modes): self-serve the cross-account approval
  through `approve-via-relay.sh` when the user asked to merge a PR opened in
  the current task (exact head, green, mergeable, self-reviewed diff), use the
  `gh-pr-flow-danso` skill (fleet-skills#329), bound waiting per phase (30 minutes
  for head CI, 30 after enqueue), and never wait on a human approval. Operator-written files, symlinks
  and group-writable directories are never overwritten. New env
  `CCC_DANSO_FLEET_RULES` (default `true`) (#2040).
- **Opt-in fleet-browser MCP (#2034).** Nodes can reach the fleet browser
  pilot (jinwon-int/fleet-mcp: windowed Chrome + Playwright MCP on the pilot node,
  owner-observable over Tailnet noVNC) as a stdio MCP server over ssh.
  `claude/mcp-setup.sh` registers `fleet-browser` when `CCC_BROWSER_MCP_HOST`
  is set (`off` removes it; not pre-allowed, so governed sessions ask per
  call). The bridge injects the same server via `CCC_BRIDGE_BROWSER_MCP_HOST`
  into owner sessions without a host settings chain, never for external
  isolation or shared audiences, with session-material tools disallowed
  (cookies, localStorage, network requests, evaluate, run_code_unsafe,
  file_upload) and account rules in the routing prompt. Default off
  everywhere; no secrets cross to this side.
- **Skill readers decode YAML-quoted SKILL.md descriptions (#2032).** Autosave
  writers now quote descriptions YAML would misread (fleet-skills#328), so the
  family-skills lookup (`core/skill_lookup.py`), explicit skill commands
  (`core/skill_command.py`), and the skill-candidate inventory decode quoted
  frontmatter values with the new shared `utils/skill_frontmatter.py` instead
  of echoing the quotes.
- **Design only: per-conversation parallel turns for the Matrix frontend
  (#2006).** `docs/matrix-parallel-turns.md` records why the frontend runs one
  turn at a time across every room (a single `work()` loop and single-turn
  transport state; ordering is already per scope), the shared state that a
  parallel runner must first isolate (cross-room sink fallback, approvals,
  `/stop` under `matrix_lock`), and a staged plan that keeps N=1 by default.
  No code or behaviour change.
- Matrix encrypted audio messages now use Whisper transcription, a voice preview and the ordinary agent turn, with declared and actual duration limits, bounded local conversion, cancellation and private-file cleanup. On macOS, eligible replies also use the existing TTS backend and durable encrypted audio outbox after the text answer; other environments retain text replies. Only MSC3245 voice notes are transcribed; other `m.audio` files keep the file path. Voice replies are opt-in (`MATRIX_VOICE_REPLY`, default off) until synthesis moves out of the agent turn.
- **Matrix `/memory_promote` (#2004).** `create_app` never passed the
  `memory_promoter` to `MatrixBot` and the command was not parsed, so on a
  Matrix node `/memory_promote distill-…` reached the agent as plain text. The
  promoter is now wired and the command mirrors Telegram's contract and
  answers: owner-only (#1955), available only in `audience-scoped` memory mode
  with the promoter and local sink present (otherwise a plain "unavailable"
  answer), accepted only in the owner's direct room (the Matrix-routed private
  scope), exactly one `distill-<12 hex>` id, then a shared-index refresh. Logs
  stay body-free.
- **Matrix `/revert` (#2004).** Matrix has no inline keyboard, so Telegram's
  two-step revert is now a numbered text menu: `/revert` lists the last 50 user
  messages (newest first, ten per page via `/revert page <p>`), a bare number
  picks one, a second number picks one of the same five modes;
  `/revert <n> [<mode>]` and `/revert cancel` skip or close the menu. Owner-only
  (#1955), same provider gates and answers as Telegram. HandeBot inherits it.
- A pending menu is per sender per room, in memory, and expires after 5
  minutes. Only a bare number answers it; an ordinary message or another
  command closes it and runs normally, and a number after expiry gets a "menu
  expired" answer instead of reaching the agent.
- The transcript rewrite (path guard plus atomic truncation) moved to the
  shared `revert.revert_conversation`, which Telegram's
  `_execute_conversation_revert` now calls too; the mode labels come from the
  shared `revert.REVERT_MODES`. Telegram behaviour is unchanged.
- **Matrix `/waits` and `/cancelwait` (#2004).** The Matrix frontend has
  polled external CI waits since #1934, but a room could neither list nor
  cancel them. Both commands are now owner-only (#1955) and scoped to the
  requester's own waits (legacy records without `user_id` included, as on
  Telegram); `/cancelwait` never cancels a wait registered by someone else,
  which is tighter than the Telegram form. The listing renderer moved to
  `external_wait.render_waits` and Telegram's `_render_waits` delegates to it,
  so both channels print the same text.
- **Matrix long-reply test waits for the recorded turn (#1976).**
  `test_long_reply_is_delivered_whole_as_budgeted_parts` waited for "`raw()`
  awaited and outbox empty", but `input()` spawns an early typing PUT through
  the same `raw()`, so on a loaded runner the wait could end before the turn
  finished and `last_turn` was still unset (`TypeError: 'NoneType' object is
  not subscriptable`, bridge-tests 3.11). The wait now also requires
  `last_turn`, which `run_turn` writes only after `finish()` queued the reply,
  so the empty outbox means the reply was delivered. Bounded at 5 s; every
  assertion is unchanged. Test-only change.
- **Matrix inbox pruning (#1959).** `inbox.sqlite3` no longer grows without
  bound toward the 128 MiB `pilot-storage-limit` gate. At most hourly the sync
  loop replaces `done` job rows finished more than 48 h ago (outside the 24 h
  admission window) with a body-free tombstone (`pruned_jobs`: event id,
  digest, sent event id) and drops their delivery bookkeeping. Replayed sync
  events, re-queued self-job/notice keys, identity conflicts and wait-status
  event lookups behave as with the full row; queued, running, uncertain and
  ready work is never touched. Rows already done at upgrade start their 48 h
  clock at the first open. No VACUUM: freed pages are reused, so the file
  stops growing rather than shrinking.
- **Matrix transport robustness bundle (#1959).** Retryable homeserver
  statuses now raise `MatrixTemporaryError` carrying the server's requested
  wait (`Retry-After` / 429 `retry_after_ms`, capped at 300 s), and the retry
  loop honours it; a leg that ran ≥ 60 s before failing restarts its backoff
  at 1 s instead of staying at 30 s. `/stop` bounds the runner's graceful
  cancel (10 s) because it runs under `matrix_lock`, so a hung provider no
  longer freezes sync and sending. A 404 on the room's `m.room.encryption`
  state is classified `encrypted-room-required`. A push-spool record that is
  valid JSON but not an object is archived instead of jamming the spool head
  (Matrix and Telegram notifiers). `matrix-ids.json` and
  `matrix-direct-rooms.json` writes fsync the file and directory. The default
  Matrix frontend now withholds nio/aiohttp log bodies like the Grok ones.
  `/skills` uses the shared dispatch path (still provider defaults, fresh
  session). `telegram_bot.core.matrix` is listed for the wheel. Inbox DB
  pruning is not part of this change.
- **Danso: the terminal-stall guard no longer cuts a model request that is
  still thinking (#1913).** A non-streaming Danso model request sends no
  events until it answers, so the shared `CCC_TERMINAL_STALL_SECONDS` guard
  (300s) read long GLM reasoning calls as a vanished completion. On one node
  the guard equalled the 300s provider timeout, so the bridge killed the
  request before Danso could answer or retry (`reason=signal_termination`
  exactly 300s after the request). Auto-resume then repeated the same cut,
  13 times in one day, with 30% turn success against 85–95% on nodes with the
  same model and key. For danso turns the configured grace is now a minimum,
  raised to `CCC_DANSO_PROVIDER_TIMEOUT_SECONDS` × 4 bounded wire attempts
  + 90s (1290s at 300s, 810s at the 180s default). `0` still disables the
  guard, and other providers are unchanged.
- **Docs: occupancy check before a manual bridge restart (#1881).**
  `docs/bridge-ops.md` now names `health.json` →
  `workload.turn_occupancy.state` / `active_requests` /
  `oldest_request_age_seconds` as the canonical pre-restart check, with a
  copy-paste `jq` one-liner, a fail-closed `jq -e` gate, freshness guidance,
  and a warning that `active_turns` / `workload.active` do not exist (an
  automated idle check reading them restarted two busy nodes on 2026-09-21).
  CONTRIBUTING and the Danso guide link to it. No code or behaviour change.
- **systemd bridge units get a memory guard (#1877).** One agent-launched
  child growing to ~27 GB was OOM-killed and, under the default
  `OOMPolicy=stop`, systemd SIGKILLed the whole `ccc-telegram-bridge` unit
  with every in-flight session. `service-systemd.sh install` now also writes
  `<unit>.d/10-ccc-memory-guard.conf` (`MemoryHigh=50%`, `MemoryMax=75%`,
  `OOMPolicy=continue`; override with `CCC_BRIDGE_MEMORY_HIGH` /
  `CCC_BRIDGE_MEMORY_MAX`, skip with `CCC_BRIDGE_MEMORY_GUARD=0`). A new
  `memory-guard [--dry-run]` subcommand adds the same drop-in to an already
  installed unit — including `BRIDGE_SERVICE_NAME=ccc-matrix-bridge` — with
  only a `daemon-reload`. Reconcile leaves it alone, so existing nodes change
  only when an operator runs it; the Matrix unit example carries the same
  lines. Hosts without systemd (Termux) are unaffected.
- **`start.sh --restart`: Termux readiness window 180s, and a longer recovery
  window after a candidate timeout (#1868 owner decision, option 3).** The
  candidate window (`CCC_BRIDGE_RESTART_READY_TIMEOUT`) is a validated
  operator knob (integer 1..3600, refused before stop) whose default is now
  180s on Termux (90s elsewhere, unchanged). When the candidate failed by
  readiness timeout, the one-shot `--recovery-source` attempt waits
  `max(2 × candidate window, 180s)` (360s on Termux, 180s elsewhere) instead of
  the same window, so a slow device no longer fails the candidate and the
  retained recovery for the same reason; after a start error it keeps the
  candidate window. `CCC_BRIDGE_RESTART_RECOVERY_READY_TIMEOUT` overrides it,
  and an exported `CCC_BRIDGE_RESTART_DEADLINE_EPOCH` clamps it to end 60s
  before the outer watchdog (floor 1s), whose process-group kill would take
  the recovery bridge with it. Launch-attempted failures print a
  `ccc-restart-outcome:` JSON line (timeout vs start-error, recovery result,
  and whether any bridge process is serving, alive, or dead).
- **Provider startup failures now leave a trace (#1819).** The Piri RPC client
  keeps a bounded in-memory stderr tail (4 KiB, last 8 lines, 300 chars each,
  credential-redacted) instead of discarding stderr entirely, so a failed
  spawn logs the exit code and the wrapper's last words (e.g. `ccc-piri: real
  CLI unavailable`, exit 127). The user-facing error gains the exit code
  (`Piri runtime failed to start (exit 127)`), and the redacted cause is
  recorded in `health.json` `agent.last_error` until the next successful
  session start. The raw transport exception is still not chained, since it
  may carry credentials; the redacted cause is logged instead.
- The turn `runtime-exception` branch, the Piri memory-bootstrap failure and
  the Matrix transport's turn-error path now log the error type, a redacted
  bounded message and the raise site; before, they left no log line at all.
- **Matrix: follow-ups in a family room need no handle for a while (#1808
  slice B).** After the bot completes a turn for a family member's message,
  that member's next messages in the same room are addressed for
  `conversation_hold_minutes` (Matrix config, default 10, `0` = off, values
  above the 120-minute hard cap are clamped and logged, invalid values stop
  the service). The hold is per sender per room: other members' chatter is
  never admitted by it and never extends it, while each of the sender's own
  completed turns (held follow-ups included) restarts the window. Messages
  whose `m.mentions` name other users but not the bot, and replies to events
  the bot did not send, are not admitted by the hold. Edits, threads and the
  "not read" notices are unchanged. The window stays within
  `AUTO_NEW_SESSION_AFTER_HOURS` (clamped and logged when larger, and each
  hold ends at the opening turn's start + the reset) so a held answer never
  lands in a session about to be reset. The table is in memory only, so a
  restart clears every hold (fail closed). Cancelled, timed-out and uncertain
  turns and agent self-jobs open no hold. Direct rooms are unchanged.
  HandeBot is not affected: its native bot does the room addressing.
- **Matrix: a reply to the bot's own message now addresses it in a family
  room (#1808 slice A).** A message whose `m.in_reply_to` names an event the
  bot sent to that room is admitted without a handle, alias or wake word. The
  transport records every sent message's event id (replies, notices, files,
  the progress bubble — not `m.replace` edits) in a bounded in-memory ring of
  512 ids, oldest evicted, keyed by room. The ring is never persisted, so
  after a restart a reply to a pre-restart message needs a handle again
  (fail closed). Edits stay refused; a thread started on a bot message is
  still not run but now gets the existing thread notice instead of silence.
  Direct rooms are unchanged. HandeBot is not affected: its native bot does
  the room addressing before a turn reaches the bridge.
- **Matrix frontend: opt-in live answer preview (#1796).** With
  `CCC_MATRIX_STREAMING=1` (default off, like `CCC_TELEGRAM_STREAMING`) the
  answer-in-progress grows in the turn's progress bubble (`m.replace` edits,
  throttled by `CCC_MATRIX_DRAFT_EDIT_INTERVAL_S`, default 2 s; tool names
  only, never arguments). It is a preview: completed intermediate messages
  still go out through the durable interim path, the bubble is cleared at the
  end, and the final answer is still delivered through the durable outbox.
  Direct rooms only; heartbeat texts are held back only while the preview
  has moved in the last 60 s, so stall warnings still show.
- **Shared bridge EnvironmentFile + startup required-env check (#1771,
  follow-up to #2065).** Both bridge systemd units now read one owner-only
  `EnvironmentFile=-~/.config/ccc-node/bridge.env` (optional `-` path): the
  Telegram unit renderer (`reconcile` adds the line to existing generated
  units with a daemon-reload only; a foreign `EnvironmentFile=` stays bespoke)
  and `service-systemd-matrix.service.example`, replacing hand-mirrored
  provider drop-ins. Secrets such as `CLAUDE_CODE_OAUTH_TOKEN` reach the
  provider only through this process environment, never via app-level
  injection. Migration steps: `docs/bridge-ops.md` → "Provider environment
  contract".
- At startup the bridge checks what the selected provider needs against the
  environment its child will get (process env + #2065 wrapper keys): the
  piri/codex CLI and the `ccc-*` wrapper's real CLI, or a Claude auth source.
  A gap is logged as one ERROR naming the keys (never values) and the bridge
  runs degraded: Telegram reports it as the readiness reason, and the Matrix
  frontend records it in `health.json` instead of marking the agent healthy
  unconditionally.
- **Wrapper-only keys from the `.env` files now reach the ccc-piri / ccc-codex
  wrappers (#1771).** `CCC_PIRI_REAL_CLI_PATH`, `CCC_PIRI_MEMORY_*`,
  `CCC_CODEX_REAL_CLI_PATH` and `CCC_CODEX_MEMORY_MATERIALIZER_PATH` written to
  the project `.telegram_bot/.env` (or to `bridge/.env` for the Matrix unit,
  which never runs `start.sh`) were loaded into the settings but never handed
  to the wrapper child, so the provider degraded with
  `piri command unavailable` / `Piri runtime failed to start`. The bridge now
  injects exactly this allowlist from its merged settings into the readiness
  probes, the Piri/Codex runtimes and the Piri distill/skill-candidate lanes;
  a value already in the process environment wins and nothing else (no
  secrets) is exported.
- **Turn-stall probe is now on by default at 20 minutes (#1741).**
  `CCC_TURN_STALL_PROBE_MIN` used to default to `0` (off), so the only
  automatic recovery path for a silently-dead turn was opt-in and in practice
  never enabled. Both the Telegram and Matrix frontends now read the same
  shared default (`DEFAULT_STALL_PROBE_MINUTES = 20` in `core/turn_stall.py`).
  What the probe does is unchanged: recovery still runs only on a
  confirmed-dead engine, a quiet-but-alive turn is never touched, and an
  ambiguous liveness verdict only logs. The separate notify-only turn-age
  note (`CCC_TURN_AGE_NOTIFY_MIN`, default 30, #1743) is also unchanged. To
  opt out, set `CCC_TURN_STALL_PROBE_MIN=0` in the bridge `.env` (a negative
  value also disables it; an empty or non-numeric value uses the default).
- **Matrix frontend gains `/restart` and the restart receipt (#2003).**
  Telegram's owner-only safe restart had no Matrix counterpart, and the
  handoff refused to serve it: `restart_handoff.validate_unit` accepted
  `ccc-telegram-bridge*.service` only. The Matrix frontend now registers
  `/restart` (owner, direct room, `CCC_BRIDGE_RESTART_HANDOFF=systemd`
  opt-in): it schedules the same detached `systemd-run` worker — the bridge
  never restarts its own process — and replies with the 8-hex request id, or
  ⛔/❌ when the gate or the scheduling refuses. A new
  `matrix-restart-receipt` background leg (active only under the opt-in)
  polls the request receipt every 2 s like the Telegram lifecycle loop and
  delivers the terminal outcome once to the chat that asked — `✅ … New PID:`
  or `❌ … <reason_code>` — then archives the receipt; an unmappable room or a
  failed delivery keeps it pending, and the `restart-receipt-<request_id>`
  enqueue key dedupes retries. `_deliver_notice`/`enqueue_notice` grew an
  optional idempotency `key` (transports without one fall back). Unit
  allowlist widened to `ccc-matrix-bridge*.service`; `CCC_BRIDGE_RESTART_UNIT`
  still resolves empty to `ccc-<channel>-bridge.service`.
- **Matrix frontend sends the files an answer names (#2001).** Telegram has
  always sent a real deliverable file an answer mentions; Matrix sent nothing.
  The deliverable rule moved to `core/deliverables.py` (Telegram unchanged).
  In a direct room each named file under `PROJECT_ROOT` is AES-256-CTR
  encrypted locally, only the ciphertext is uploaded, and an encrypted
  `m.image`/`m.file` event follows the answer — one durable, idempotent outbox
  row per file. Family rooms get a notice instead; at most 10 files per turn,
  under 50 MB or the homeserver's `m.upload.size`; files outside the project
  root are counted, not sent. `CCC_MATRIX_SEND_FILES=0` disables it.

- **Matrix frontend answers messages it will not read instead of dropping them (#2002).**
  A text over 16 KiB (about 5,400 Hangul characters), an edit (`m.replace`)
  and a thread reply (`m.thread`) used to vanish without a word — the sender
  could not tell a refusal from a slow answer. A new `Policy.rejection` names
  the refusal and the transport answers once (durable idempotent notice; an
  edit once per edited message; family rooms only when addressed). Stickers,
  emotes and `m.notice` from a trusted device get one notice per direct room.
  Every refusal bumps a body-free `ignored_messages` counter in the inbox meta.

- **Matrix health-tick tests wait for ticks instead of a fixed window (#2008).**
  `test_health_tick_survives_reporter_errors_and_missing_snapshots` required
  two `record_workload` ticks inside a fixed 50 ms transport window and failed
  a merge-queue group on a loaded runner (`assert (1 >= 2)`, bridge-tests
  3.11); the sibling serve test used an 80 ms window. Both now keep the
  transport leg alive until the ticks land, bounded at 5 s. A loop that stops
  after a failing tick still fails the test. Test-only change.

- **Matrix approval prompts no longer post raw provider arguments (#1959).**
  The Matrix room sink posted `description + json.dumps(arguments)`, so a
  command carrying a token, password or patch body reached the room verbatim,
  and no audit trail was kept. `MatrixBot` now posts the provider-neutral
  `build_approval_snapshot` text (new `reply_hint=None` omits Telegram's button
  line, so the display fingerprint binds exactly the posted text) through a new
  `approval_outcome()` sink method that reports `allow`/`deny`/`timeout`/
  `unavailable`, and writes body-free `asked`/`answered` rows to the owner-only
  `ApprovalAuditLedger` under `BOT_DATA_DIR/approval-audit` with Telegram's
  reasons. The legacy `approval(description, None)` form no longer appends
  `null`. Telegram prompts are unchanged.

- **Matrix frontend runs the remaining lifecycle background services (#1825).**
  After #1998 the turn-stall probe, health alerts, session resource guard,
  skill-candidate collector, orphan reaper, task-ledger reconciliation,
  rapid-crash policy and webhook nudge still ran on Telegram only. They are
  now rebuilt for Matrix in `core/matrix/lifecycle.py`: a durable
  `crash-budget.json` backs off rapid unclean restarts with the
  `crash-policy.env` numbers (systemd `RestartSec=5` never tripped its start
  limit) and spools one `matrix_crash_loop` alert per streak; stale `working`
  ledger records are closed at startup without message edits; the orphan
  reaper runs at startup and every 15 min (`CCC_MATRIX_ORPHAN_REAPER=0`
  disables); the stall probe is off by default as on Telegram; and the
  webhook nudge listens only on an explicit `CCC_MATRIX_WEBHOOK_NUDGE_PORT`
  distinct from the Telegram port. The health-alert, session-guard and
  skill-collector loops moved to `core/lifecycle_loops.py`, shared by both
  frontends; the Telegram mixin delegates with unchanged behaviour. The
  restart receipt (needs `/restart`) and the "⏳ Working" sweep (no Matrix
  equivalent) are deliberately not ported.

- **Matrix frontend runs auto-continue and dead-session recovery (#1825).**
  `MatrixBot` does not inherit `BotLifecycleMixin`, so a Matrix
  `continuation_cli register` answered `ok`, wrote
  `BOT_DATA_DIR/continuation/queue.json` and nothing ever read it — the
  promised next bundle silently never started. The frontend now runs the shared
  `ContinuationMonitor` over that queue; each bundle is a durable self-job turn
  in its room (requester-bound, `autonomous` usage), and the monitor waits for
  that turn's outcome so the daily cap and the three-failure guard behave as on
  Telegram. `/stop` cancels pending and running bundles (also with no turn
  running, via a new optional `TurnRunner.stop_idle` transport seam), a
  cancelled bundle whose self-job is still queued is skipped, and `/continue`
  re-arms `cap-hold` bundles. The shared dead-session scanner now delivers
  terminal Claude task notices to the room at startup and periodically,
  through the durable outbox.

- **Grok Matrix startup banner stays out of family rooms.** `family_rooms`
  must be listed in `rooms`, so the banner loop announced every restart to the
  family as well (observed 2026-09-25 right after enabling the family room,
  #1982). `_post_banner` now skips `family_rooms`; the family-room admission
  test uses that production config shape.
- **Grok Matrix frontend can serve family rooms (opt-in).** With
  `CCC_GROK_MATRIX_FAMILY_ROOMS=1`, `GrokMatrixBot` accepts a config with
  `family_rooms`/`family_users` and admits mention-gated prompts from the owner
  and the allowlisted family users in the listed family rooms; the reply goes
  back to that room. Every admitted prompt still enters the one owner Grok
  conversation, one turn at a time across rooms, text only. Without the flag a
  family config is refused at startup exactly as before
  (`grok_matrix_direct_room_only`). The static denial text is now room-neutral.
- **Grok multi-row replies are delivered whole.** The Bot answers in several
  transcript rows ("내일 일정 알려줄게", then the list 4-8 s later) and host
  `f7045c4` publishes no end-of-run marker — reply rows carry no `isStreaming`
  and `health.isBusy` never leaves false — so the bridge returned the first row
  and the owner saw a truncated answer. A validated range whose newest row is
  younger than `REPLY_SETTLE_SECONDS` (10 s) is now held until the run stops
  adding rows; an already-older range (reconciliation, replay) is returned at
  once, and any validation failure while settling delivers the range already
  validated.

- **Matrix frontend posts the session-start banner.** The Telegram bridge
  replies with `◐ CCC session started (<reason>) … ◆ Model / ◆ Provider /
  ◆ Context / ◆ Previous session` whenever a turn opens a fresh provider
  stream (bridge restart without a resumable transcript, `/new`, automatic
  reset). The Matrix frontend ran the same session decisions silently, so a
  room could not tell a resumed conversation from a fresh one. `MatrixBot`
  now posts the identical `turn_notices.session_start_notice_text` banner
  through the room's interim path before the turn runs, naming the
  not-resumed previous session on an automatic reset. Delivery is best
  effort — a failed notice is logged and the turn still runs.

- **Grok acceptance `pending` is transient.** Host `f7045c4` reports
  `GrokBotSendStatus.PENDING` (`status: "pending"`) right after a send before
  the record flips to `accepted`; `accepted_prompt` treated it as
  `acceptance_not_accepted` and the turn ended "uncertain" at once. The bounded
  acceptance poll now also waits through `pending` (rejected/mismatched stays
  final). `GrokSession.send_turn` logs the categorical ProtocolError code before
  yielding the generic `grok_outcome_unknown` error event.

- **Grok send response settled by the acceptance record.** On host `f7045c4`
  `sendPrompt` no longer answers `{"accepted": true}` although the prompt is
  accepted and run, so every fresh turn ended as `grok_send_uncertain` right
  after the send (journal stuck at `attempted`; all of 2026-09-22's apparent
  successes were cached replays). The runtime now treats an unconfirmed send
  response as "consult the durable acceptance record" (already polled with a
  bounded window) instead of failing at once; no resend, no fresh nonce. The
  Telegram/Matrix Grok frontends now log the categorical ProtocolError code
  with the retained-state warning so the next drift is diagnosable from the log.

- **Grok reply is awaited when the host reports idle too early.** Host
  `f7045c4` keeps `health.isBusy: false` while the Bot is still writing, so the
  bridge read the tail right after acceptance, found the echo but no output,
  and ended the turn as "uncertain" (2026-09-22 17:43: accepted :41, reply
  :50/:57, bridge gave up :42). `bound_reply` now raises `reply_pending` when the
  echo is missing, has no visible output yet, or a reply row is still
  streaming (oversize is the separate `reply_oversize`), and `GrokSession`
  keeps polling the tail on `reply_pending` within the existing 180 s turn
  deadline. No resend, no change to retained-state semantics.

- **Grok acceptance lookup tolerates persistence lag.** Host `f7045c4` writes
  the send-acceptance record asynchronously, so the lookup issued right after
  `send` could still be `not-found` (observed 2026-09-22: record stamped 328 ms
  before the bridge gave up) and every turn ended as "uncertain" with the
  journal at `attempted`. `GrokSession` now polls the acceptance for up to
  `ACCEPTANCE_SECONDS` (15 s, every 0.5 s) before treating it as uncertain; a
  rejected/mismatched record still fails at once and the nonce is never resent.

- **Grok host f7045c4 tolerance.** The Grok host that self-updated on
  2026-09-22 reports `inputDigest: ""` in `promptAcceptanceStatus` (still
  enforcing the digest at send time) and interleaves `kind: "event"` rows in
  the transcript tail; both made every turn end as "uncertain" with the
  journal stuck at `attempted`. `accepted_prompt` now accepts a blank reported
  digest (the echo entry's content/nonce binding stays the local proof; a
  present-but-different digest is still a mismatch), `bound_reply` ignores
  event rows, and a foreign input that arrives after our run already replied
  (the owner talking to the Bot in another client) ends the bound range
  instead of retiring the reply.

- **Grok on Matrix (owner direct room).** `CCC_AGENT_PROVIDER=grok` with
  `CCC_CHANNEL=matrix` now selects `core/grok_matrix_bot.py` (`GrokMatrixBot`)
  instead of always building the Telegram frontend: the same restricted Grok
  contract (owner only, text only, one committed turn, persisted journal)
  served as the `TurnRunner` of the unchanged E2EE Matrix transport. Family
  rooms/users are refused before the transport opens; the Grok startup gates
  (single local frontend, journal, host version, idle Bot) run after the
  device authenticated. Telegram and Matrix cannot serve the same Bot at once.

- **Grok host version policy: baseline `79a3c3e` + `CCC_GROK_HOST_VERSIONS`.**
  The Grok host (`sand-host` behind `127.0.0.1:1340`) replaces itself while
  idle several times a week, and the fixed `HOST_VERSION` pin plus the
  journal's per-revision `host_version` equality check killed the frontend
  (`unqualified_host_version`) and invalidated the whole journal
  (`grok_history_invalid`) at every update (grok-bot 2026-09-22). The baseline
  pin moves to `79a3c3e`; `CCC_GROK_HOST_VERSIONS` widens it (comma list of
  ids, or `any` for capability-only qualification — `orderedReplicasV1` and
  `sendAcceptanceV1` are still required in every mode). The journal now
  records the id the host actually reported on each revision and only
  rejects malformed ids, so a host update no longer retires the history.

- **Matrix status throttle matches Telegram (15s).** `STATUS_MIN_INTERVAL_S`
  was 60s, so `⏳ Working` on Matrix lagged Telegram's 15s heartbeat. Both
  channels now refresh at 15s. Streaming-progress suppression is unchanged.

- **Telegram `start.sh` no longer treats a Matrix frontend as itself.**
  `find_project_bot_pids` matched any `python -m telegram_bot --path $PROJECT_ROOT`,
  so a second systemd unit on the same project root (`CCC_CHANNEL=matrix`, own
  `BOT_DATA_DIR`) made the Telegram unit crash-loop with "Bot is already running"
  and would have been killed by `--stop` / `reap_competing_pollers` (jingun
  2026-09-18). The oracle now also requires the process `CCC_CHANNEL` to match
  this invocation (unset/empty => telegram).

- **Codex resume diagnostics and the revised long-thread policy (#1722
  follow-up).** The existing bounded resume path now publishes body-free
  metadata to `health.json → codex_resume` and `start.sh --status`: whether the
  latest observation used the lightweight path or the compatibility fallback,
  and the observed item count for the last turn only. Result size remains
  explicitly unobserved: the transport exposes no response-size scalar, and
  serializing even one turn could copy large tool bodies. Before any resume
  observation the mode and item count are explicitly unknown/not observed. The policy
  does not infer thread totals from the one-turn page, use rollout bytes as a
  resume-cost threshold, scan transcripts, or trigger compaction, rotation, or
  reset. Read-only measurement showed compaction does not shrink the full
  resume frame; deployment and old-server rollout decisions remain operator
  work.

- **A dead Codex app-server transport heals itself (#1721).** After the
  reader loop or the process died, the client stayed pinned with a
  connection error and every later message failed in under a second while
  `/status` still said `Codex: healthy` (seoseo 2026-09-13 11:43 KST). The
  runtime now recycles a poisoned client before the next session start,
  retries once when the transport dies under the call itself (never while
  turns are active), logs the first rejected request at WARNING, and reports
  the failure to the agent health state — cleared on the next successful
  session start.

- **Codex `thread/resume` no longer downloads the whole thread (#1720).** The
  runtime resumes with `excludeTurns` and judges the orphaned-tool-call
  recovery from `thread/turns/list` (one turn, full items) — 1.6 KB + ≤ one
  turn instead of a history frame that reached 16.48 MiB on seoseo (#1718).
  App-servers that ignore `excludeTurns` (0.149.1) still return the history
  and are judged as before; ones that reject `thread/turns/list` pin the
  runtime to the full resume after a single fallback.

- **JSONL frames larger than the stream buffer no longer kill the Codex/Piri
  connection (#1718).** `codex app-server` answers `thread/resume` with the
  whole thread in one frame; a 109-turn thread on seoseo measured 16.48 MiB,
  past the 16 MiB `readline` limit from #403, so the reader loop died with
  `Separator is not found, and chunk exceed the limit`, the client stayed
  poisoned for every later request, and nothing was logged. Both transports
  now read frames through `read_jsonl_frame`, which treats the stream limit
  as a chunk size and only fails closed past a 512 MiB per-frame ceiling;
  reader failures are logged at ERROR.

- **Termux startup repairs cryptography libpython linkage.** Native extension
  and SDK imports now fail closed, including on dependency cache hits. Known
  Android link failures are repaired atomically with `patchelf`, retaining the
  original for recovery. A successful health probe can no longer hide a
  failed self-update restart.

- **Audience-scoped Claude bridges can invoke installed skills without
  reopening host settings.** Audience memory isolation intentionally gives the
  Agent SDK `setting_sources=[]`, but that also made Telegram `/skillsuggest`
  reach Claude Code as an unregistered slash command and return `Unknown
  command` even though the skill was installed. Owner-operated bridges now
  resolve explicit direct, `/skill`, and `/command` invocations against an
  owner-owned, not-group/world-writable, non-symlinked `SKILL.md` with matching
  frontmatter, then ask Claude to read that exact file. Unknown commands and
  other providers/profiles retain native behavior; host hooks and unscoped
  memory settings remain disabled.

- **Idle-session RSS watermark now scales to the host's real memory
  (#1277).** The session resource guard closes an idle agent session (and
  kills any background children riding along in its process tree — e.g. an
  ad-hoc `Bash(run_in_background)` job) once the process tree's RSS crosses
  `CCC_BRIDGE_SESSION_TREE_RSS_LIMIT_MB`. The old fixed default (1024 MiB)
  did not fit a fleet spanning VPS and phone nodes: observed on a 22 GiB VPS
  with 20 GiB free, a single idle session with two MCP servers attached
  (searxng, firecrawl) routinely sat at 1.0-1.2 GiB RSS — right at the
  watermark — so the guard fired on almost every idle tick (48 evictions/day
  observed) despite there being no real memory pressure at all, silently
  killing unrelated background work. `utils/session_resource_guard.py` adds
  `system_total_memory_mb()` (reads `/proc/meminfo`, fails open to 0 on
  hardened/non-Linux hosts) and `default_session_tree_rss_limit_mb()`
  (a quarter of total memory, floored at the historical 1024 MiB and capped
  at 8192 MiB); `utils/config.py` wires it in as the field's
  `default_factory` so an explicit `CCC_BRIDGE_SESSION_TREE_RSS_LIMIT_MB`
  still overrides it unchanged. Seven new regression tests cover the scaling
  math and its floor/cap/fallback edges.

- **Webhook nudge listener self-heals a dead accept() socket instead of
  spinning (#1274).** A listening socket can outlive the network interface
  it was bound to — most commonly on a mobile/Termux node whose IP changes
  under the process (wifi/mobile data switch). Every `accept()` then fails
  with the same `OSError` forever, and asyncio's built-in accept callback
  has no backoff for that case: it re-logs and re-arms in a tight loop,
  pinning a CPU core and filling the disk with repeated tracebacks within
  hours (observed: ~44GB of logs in a day on gongyung, which starved disk
  space and tripped the durable follow-up queue's fail-safe pause).
  `WebhookNudgeServer` now runs its own accept loop (`loop.sock_accept`)
  that counts consecutive failures, backs off between retries (50ms,
  doubling, capped at 2s), and — once a run of failures crosses a
  threshold (default 20) — closes and rebinds a fresh socket on the same
  host/port, retrying the rebind itself with a paced backoff before giving
  up and stopping the listener (fail-soft; polling remains the fallback,
  unchanged from a failed initial bind). Three new regression tests drive
  the failure pattern directly: recovery below threshold without a rebind,
  a triggered rebind that keeps serving, and a clean give-up when rebinding
  itself never recovers.

- **Claude session observer seams extracted (#896 slice).** Optional
  `set_unsolicited_handler` / `set_sdk_frame_observer`, `_observe_sdk_frame`,
  and `_content_texts` moved from `core/claude_runtime.py` into the new
  `core/claude_session_observers.py` mixin. Recursive `_content_texts` calls
  now go through the mixin class name. `ClaudeSession` composes the mixin
  (`claude_runtime.py` 404 → 350 lines).

- **Claude session lifecycle extracted (#896 slice).** Session `_start`,
  single-flight `close` / `_begin_close` / `_finish_close`, stderr sink, and
  body-free `transport_diagnostics` moved unchanged from
  `core/claude_runtime.py` into the new `core/claude_session_lifecycle.py`
  mixin. `_classify_cli_stderr` moves with the diagnostics and stays
  importable from `claude_runtime` for existing tests. `ClaudeSession`
  composes the mixin (`claude_runtime.py` 560 → 404 lines).

- **Claude delegated-task ledger extracted (#896 slice).** Result-deferring
  task normalization (`_delegated_task_change`), lifecycle events, and the
  `_observe_result_deferring_task` ledger moved unchanged from
  `core/claude_runtime.py` into the new `core/claude_session_delegated_tasks.py`
  mixin. Background-shell tracking stays in `claude_session_task_tracking.py`;
  the new mixin reuses its `_normalize_task_id` / `_task_update_status` helpers.
  `ClaudeSession` composes the mixin (`claude_runtime.py` 657 → 566 lines).

- **Claude session turn admission extracted (#896 slice).** `send_turn`,
  `interrupt`, and `abort_stalled_turn` moved unchanged from
  `core/claude_runtime.py` into the new `core/claude_session_turn_admission.py`
  mixin. `_ActiveTurn` stays on the runtime module (tests import it there);
  the mixin late-imports that type to avoid a load-time cycle. Session close,
  frame routing, and delegated-task observation remain composed through
  `ClaudeSession` (`claude_runtime.py` 766 → 660 lines).

- **Claude session frame routing extracted (#896 slice).** The SDK reader,
  active-versus-unsolicited frame dispatch, stable session-id observation, and
  between-turn delivery moved unchanged from `core/claude_runtime.py` into the
  new `core/claude_session_frame_routing.py` mixin. The existing runtime log
  channel and composed turn/task hooks remain stable while the runtime surface
  drops from 902 to 766 lines.

- **Claude active-turn event routing extracted (#896 slice).** Stream deltas,
  assistant message boundaries, tool lifecycle pairing, terminal result/error
  normalization, and active-turn failure delivery moved unchanged from
  `core/claude_runtime.py` into the new
  `core/claude_session_turn_events.py` mixin. Reader-loop ownership,
  unsolicited delivery, and background-task observation remain composed
  through `ClaudeSession` while the runtime surface drops from 1055 to 902
  lines.

- **Claude session approval routing extracted (#896 slice).** State-contract
  checkpoint allowances, fail-closed no-route handling, active-turn approval
  dispatch, supersession checks, and body-free decision traces moved unchanged
  from `core/claude_runtime.py` into the new
  `core/claude_session_approvals.py` mixin. `ClaudeSession` retains its method
  and private-symbol compatibility while the runtime composition surface drops
  from 1201 to 1055 lines.

- **Claude runtime option composition extracted (#896 slice).** Request-level
  SDK options, execution-profile tool policy, curated web/MCP wiring, sandbox
  settings, and audience-scoped memory settings moved unchanged from
  `core/claude_runtime.py` into the new `core/claude_runtime_options.py`
  mixin. Runtime initialization still resolves the host profile and retains
  the existing public API (`claude_runtime.py` 1495 → 1335 lines).

- **Claude transcript browsing extracted from claude_runtime.py (#896
  slice).** The provider-neutral SessionBrowser implementation for listing
  transcripts, reading bounded history, and producing distill snapshots moved
  unchanged into `core/claude_session_browser.py`. `ClaudeRuntime` composes the
  mixin while retaining its public API and transcript directory ownership
  (`claude_runtime.py` 1592 → 1495 lines).

- **Durable follow-up queue orchestration extracted from bot.py (#896
  slice).** Queue state initialization, admission, Telegram update replay,
  retry/notification workers, `/stop` clearing, and startup/shutdown hooks
  moved unchanged into the new `core/bot_followup_queue.py` mixin. The mixin
  precedes `BotLifecycleMixin` so cooperative lifecycle ordering is preserved,
  while `core/bot.py` retains its existing handler registrations and internal
  envelope import compatibility (`bot.py` 2092 → 1143 lines).

- **Turn notice composition extracted from bot.py (#896 slice, #348
  hotspot).** The busy notice, session-start reason/banner, and
  history-injection prompt composition moved from `core/bot.py` into the new
  directly unit-tested `core/turn_notices.py`, following the established
  pure-helper pattern (`ui.py`, `media.py`, `sdk_text.py`). `bot.py` keeps
  thin delegators so call sites, behavior, and existing tests are unchanged
  (`bot.py` 2147 → 2093 lines; the `_process_user_message_text` C901
  baseline hotspot loses two inline composition blocks).

- **GitHub webhook nudge for external waits (#1222).** New opt-in
  loopback-bound listener (`CCC_WEBHOOK_NUDGE_ENABLED`, default off) accepts
  HMAC-authenticated GitHub webhook deliveries (`workflow_run`,
  `check_suite`, `pull_request`) and pulls matching monitoring waits'
  `next_poll_epoch` forward, cutting CI terminal-detection latency from the
  300s backoff cap to roughly one monitor tick. Deliveries are untrusted
  hints only — terminal classification, exact-head validation, wake
  journaling, and resume budgets stay in the polling monitor, lost
  deliveries degrade to plain polling, and enabling without
  `CCC_WEBHOOK_NUDGE_SECRET` refuses to start the listener (fail-closed)
  while the bridge boots normally. Payload bodies are never persisted.

- **Explicit Claude SDK stdout buffer bound.** The adapter now always passes
  `ClaudeAgentOptions.max_buffer_size` (new `CCC_CLAUDE_MAX_BUFFER_SIZE`,
  default 16 MiB, accepted range 1 MiB–256 MiB), including on the bare
  settings-free construction path. Previously the option was never set, so the
  SDK applied its own 1 MiB default and a single oversized NDJSON line raised
  `SDKJSONDecodeError` inside the message reader — an unrecoverable whole-turn
  failure. Measured 2026-08-03: a 510 KB PNG read through the Read tool was
  re-encoded to 528,000 base64 chars and shipped twice in one message
  (`message.content[].source.data` and `toolUseResult.file.base64`), producing
  a 1,056,854-byte line, so one image above ~524 KB of base64 was enough.

- **Bridge timeout configuration preflight.** Runtime settings, `ccc-doctor`,
  and self-update now share a body-free guard requiring delegated-task stall
  time to remain below the whole-turn process timeout. Doctor no longer calls
  degraded/unavailable status output healthy merely because it was readable.

- **Bound approval snapshots and decision audit (#870).** Claude and Codex
  `approve-each` requests now show the sole owner a bounded, redacted target
  summary instead of a generic action label. Keyed request fingerprints and an
  exact-display SHA-256 bind each one-shot token; argument drift, stale turns,
  expiry, timeout, and late replay fail closed. A separate strict owner-only,
  bounded JSONL ledger records body-free asked/terminal decisions exactly once
  and exposes action/decision/reason/latency aggregates without raw payloads.

- **Delegated-task-aware terminal stall guard (#874).** Claude
  `local_agent`/`local_workflow` lifecycle now crosses the provider-neutral
  event seam only as body-free active-count/oldest-age/activity snapshots.
  Healthy delegated work no longer trips the ordinary 300-second missing-
  terminal guard; the final task terminal update starts a fresh ordinary
  grace, while `CCC_DELEGATED_TASK_STALL_SECONDS` (default 7200, positive and
  lower than the process timeout) bounds genuinely stuck delegated work.
  Health output exposes only aggregate active/deferred/stall counters.

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed
- **`BotConfigPort` is sliced by `Settings` section; the Codex turn-attempt
  meter write leaves the event loop (#1509, precursor to #896).**
  `core/bot_ports.py` now declares six per-section config slices —
  `RuntimeDataConfigPort` (data dir / project root / token / CLI paths /
  busy-notice threshold), `AccessControlConfigPort` (allowlist, tool policy,
  restart hand-off), `HeartbeatConfigPort`, `MemoryConfigPort`
  (`bridge_memory_mode`), `StreamingConfigPort` (bubble sizing, renderers,
  option buttons) and `VoiceMediaConfigPort` (transcription + inbound media
  caps) — and `BotConfigPort` is their intersection. Each mixin annotates
  `_config` with only the slices it reads (a private per-mixin intersection
  `Protocol`), while `TelegramBot` re-declares `_config: BotConfigPort` so
  the composed class keeps one name and mypy accepts the narrower sibling
  declarations. No behaviour or signature changes. Separately, the one meter
  write #1498 deferred — `record_agent_turn_request`, which `CodexRuntime`
  invokes synchronously once per accepted `turn/start` — is now wired
  through `ProjectChatHandler._record_agent_turn_request`, a wrapper that
  schedules the flock + rewrite via `_schedule_usage_write` behind the same
  per-handler FIFO lock as the thread-usage recorder (so the request count
  and the token deltas still land in issue order); the direct
  `record_agent_turn_request` verb stays synchronous for its other callers.
  Tests: `test_usage_meter_wiring.py` gains off-loop-thread / FIFO and
  no-running-loop assertions for the turn-attempt seam.

- **Bot mixins share one set of structural ports; MRO-shadowed queue methods
  are gone; the remaining `bot_commands` transcript scans leave the event loop
  (#1484, precursor to #896).** `core/bot_ports.py` is now the single home for
  the `Protocol`s describing the objects `TelegramBot.__init__` injects
  (`BotConfigPort` for the validated `Settings`, `SessionManagerPort`,
  `ProjectChatPort`, `ClockPort`) plus the bound-method ports two mixins used
  to duplicate (`ReplySmartFn`, `ProcessUserMessageTextFn`,
  `EnqueueUserTaskFn`, `ClearUserQueueFn`). The seven per-mixin copies had
  drifted (`get_session(key: Any)` vs `get_session(user_id: int)`,
  `bot_data_dir -> Path` vs `Path | None`, and two stubs for
  `get_pending_question` / `clear_pending_question` that no `SessionManager`
  implements); every member is now declared once with the signature of its
  concrete implementation. `BotCommandMixin._enqueue_user_task` and
  `_clear_user_queue`, which `TelegramBot`'s MRO always resolved to
  `BotFollowupQueueMixin` instead, are removed rather than kept as dead code.
  `/resume`'s `list_sessions` and `/history`'s `get_recent_messages` scans are
  awaited via `asyncio.to_thread`, completing the #1479 offload. Config
  defaults re-declared next to `getattr` fallbacks are aligned with their
  `Settings` `Field`: the busy-notice threshold reads
  `busy_notice_min_elapsed_seconds` directly (no literal), and the streaming
  bubble-size fallback (test stubs only) is 1200 like the documented default
  instead of a private 4000.
- **Usage-meter writes, no-op session updates, and the last-assistant
  transcript read leave the event loop (#1479).** `UsageMeter.record()`
  (flock + full reload + atomic rewrite) ran synchronously on the loop from
  the Claude adapter attempt/result sites and the Codex usage-recorder seam;
  the turn loop now awaits those writes through `asyncio.to_thread`, and the
  runtime seam (invoked synchronously by `CodexRuntime`) schedules the write
  as a tracked task drained by `ProjectChatHandler.close()`. All meter writes
  share a per-handler FIFO lock because `record_codex_thread_usage` is a
  non-commutative read-modify-write of its per-thread baseline (`record()`'s
  own counters are plain deltas). `SessionStore.update()` now skips the
  backup + primary commit (four fsyncs) when the merged session is unchanged,
  matching `patch()`; `set_last_user_message_at` stays a separate update
  because it must land before the turn runs and regardless of its outcome.
  `get_session_last_assistant_message` reads the transcript tail-first in
  64 KiB blocks and stops at the first assistant record with text (one block
  on a ~4 MB transcript instead of a full scan); the history-injection
  `get_recent_messages` and the resume-selection last-assistant read are
  awaited via `asyncio.to_thread`. The two `bot_commands.py` transcript scans
  are left for the mixin/Protocol consolidation lane.
- **Ledger and active-turn fsync writes leave the event loop (#1479).** The
  task-ledger `create` / phase projection / `finish` verbs and the
  external-wait `publish_active_turn` / `clear_active_turn` route writes each
  rewrite a JSON file atomically with a file and directory fsync, and ran
  synchronously inside coroutines (`publish_active_turn` even under the
  session guard lock). They now run through `asyncio.to_thread`: ledger
  writes are serialized by a per-handler asyncio lock so projections still
  land in issue order, `RequestProgressCoordinator.start` became async, the
  route publish moved out of the guard lock (nothing under it reads the
  route file, and it is still published before `send_turn`), and a
  cancellation arriving while a route write is in flight is re-raised only
  after the write lands so a turn's clear can never overtake its publish.
  `_clean_response` also compiles its ANSI-escape pattern once at import.
- **Python-owned dependency bootstrap (#584 P3-2).** `start.sh` now delegates
  dependency mode resolution, requirements fingerprint/cache handling,
  hash-lock enforcement, pip argv/execution, and Termux Android API detection
  to a typed standard-library Python CLI. The shell remains responsible for
  creating the virtualenv and preserves process > project `.env` > bridge
  `.env` precedence; only literal `CCC_DEPS_UNLOCKED=1` enables the legacy
  unlocked path. Execution tests use fake local tools only and cover cache and
  failure propagation plus paths containing spaces and shell metacharacters.

### Added
- **Durable external waits for GitHub CI (#740).** When an agent promises
  "I'll continue once CI finishes" it can now register a durable wait
  (`python -m telegram_bot.core.external_wait_cli register --repo … --pr …
  --head-sha …`) that binds the current conversation through the
  bridge-published active-turn route — natural language alone never creates
  a monitor, and failed registrations cannot be mistaken for kept promises.
  The bridge monitor polls GitHub checks pinned to the registered exact
  head SHA (a moved head is `superseded`, never a stale success), journals
  terminal transitions before waking, notifies the owning conversation, and
  resumes through a bridge-owned `external_event` turn metered as
  autonomous spend (session-moved waits are skipped, daily cap 10,
  kill-switches `CCC_EXTERNAL_WAIT_ENABLED` / `CCC_EXTERNAL_WAIT_RESUME`).
  Operators inspect with `/waits` and cancel with `/cancelwait <wait_id>`;
  the `gh-ci-wait` skill teaches agents the registration contract.

### Fixed
- **Test-suite completion waits relaxed to 5s; per-test pytest-timeout cap in
  CI (#1512, #1482).** Eighteen `asyncio.wait_for(..., timeout=1.0)` /
  `timeout=1` waits across `test_skill_candidate_worker`,
  `test_heartbeat_loop`, `test_project_chat_codex`, `test_codex_app_server`
  and `test_external_wait_monitor` only asserted that a task *eventually*
  completes, yet a 1s cap flaked on a loaded CI runner
  (`test_concurrent_collectors_make_one_provider_call`, run 33965158010). The
  cap is now 5s at every completion-gating site; waits that deliberately
  assert a timeout fires (`timeout=0.1` in the heartbeat suite) are
  untouched. `pytest-timeout` joins the CI lock
  (`.github/requirements/bridge-ci.in`; runtime lock unchanged) and
  `[tool.pytest.ini_options] timeout = 120` in `bridge/pyproject.toml` turns
  a genuinely hung test into a fast failure with a stack dump instead of a
  runner stall. The default signal method covers both `asyncio.run` and
  `anyio` tests; local runs without the plugin see one
  `Unknown config option: timeout` warning and are otherwise unaffected.
- **Spawned-task references and session-lock pruning (#1479).** The crush
  permission handler, the webhook nudge per-connection server, and the
  durable Codex completion delivery each spawned a task with a bare
  `asyncio.create_task` and dropped the handle; the event loop keeps only
  weak references, so such a task may be garbage-collected mid-flight. Each
  spawner now keeps the task in a per-instance set until it finishes (the
  pattern `codex_app_server` already used), `CrushRuntime.close()` and
  `WebhookNudgeServer.close()` cancel and join any that are still running,
  and a failed crush `permission_reply` logs a warning with the request id
  instead of passing silently. `ClaudeRuntime._forget_session` also prunes
  the per-session-id turn lock (unless it is held or shared with another
  live session of the same id), so `/new` churn no longer grows the lock map
  without bound.
- **Termux isolated Codex execution (#844).** The distill and skill-candidate
  subprocess environment now prepends an owner-controlled, non-writable
  `PREFIX/bin` when present, so Termux `env sh` wrappers can resolve both
  `sh` and `node` instead of exiting 127. Relative, symlinked, or
  group/world-writable prefix paths remain fail-closed, while `PREFIX` and
  ambient secrets are still excluded from the child environment.
- **Terminal-stall outcome integrity (#840).** A turn that emits partial text
  but never produces its provider terminal event is now recorded as
  `interrupted` with `success=False`, instead of being projected as a
  successful completion. The partial output and explicit retry notice still
  deliver exactly once, while session teardown, conversation FIFO release,
  stalled-request health accounting, and queued follow-up progress retain
  their existing bounded behavior.
- **Autonomous budget isolation and dead-session skip visibility (#798).** The
  existing per-provider daily token settings now gate the already-persisted
  autonomous-mode ledger only, so interactive traffic remains recorded without
  consuming autonomous allowance or being rejected. Budget decisions, alerts,
  and reports name that denominator explicitly while atomic reservations,
  refunds, warning thresholds, and version-1 per-mode ledgers remain compatible.
  Dead-session wakeup health/status now accumulates every bounded `skipped_*`
  category, and skip-only scans emit the existing count-only lifecycle summary.
- **Long Claude delegated-run approval routing (#804).** ClaudeRuntime no longer
  treats an intermediate SDK `ResultMessage` as the end of a run while a
  `local_agent` or `local_workflow` is still in flight. The exact turn and its
  generation-scoped, owner-only approval callback remain live through the
  delegated continuation, regardless of tool count or context pressure, and
  are revoked on the run-ending result, interruption, session replacement, or
  teardown. Stale callbacks cannot bind to the next turn. A body-free log
  records only the count of delegated tasks delaying completion; rejected late
  callbacks now tell the agent to start a new user turn and retry. External-wait
  publication remains a separate active-turn file contract and is not coupled
  to approval-generation revocation.
- **Bounded service-restart drain (#822).** SIGTERM/SIGINT now closes new-turn
  admission and waits up to 45 seconds for active provider work, accepted
  Telegram run tasks, and tracked Claude run-in-background Bash IDs. Canonical
  systemd units use `KillMode=mixed` during the grace period and an explicit
  70-second whole-cgroup SIGKILL fallback, so ordinary/fleet restart preserves
  work when it finishes in-window without detaching process trees or regressing
  #303. Idle restarts remain immediate, a repeated signal is explicit force,
  operator stop remains stopped, and transport reconnects are unchanged.
- **Empty normal completion classification (#775).** A provider turn that
  ends successfully without user-visible text no longer returns
  `(No response)` as a `success=True` answer. When the terminal result
  payload preserves the final answer (Claude adapter `message.result`), the
  turn recovers and delivers it once; otherwise the turn is classified as a
  typed, retryable failure (`empty-completion` ledger cause, session kept).
  Turns whose text already reached the user through streaming or interim
  delivery complete without a placeholder bubble, preserving exactly-once
  delivery. Body-free observability: per-outcome health counters
  (`empty_completion_recovered` / `empty_completion_failed`) and
  provider-labelled warning logs.
- **Bridge test fixtures pin permission-contract perms (#779).** Ten tests
  across the memory-promotion, memory-hook-policy, secure-fs, and
  task-ledger suites failed on umask 0002 nodes because fixtures inherited
  the ambient umask (0775 directories, 0664 files) and tripped the
  fail-closed filesystem contracts before the intended assertions.
  Fixtures now pin 0700 directories / 0600 files explicitly, and CI runs
  the four suites a second time under umask 0002 to hold the line.

### Changed
- **Honcho warmer freshness guard (#777).** The 30-minute memory warmer now
  keeps Family Wiki refreshes independent while reusing successful or empty
  Honcho results for the configured six-hour TTL when the task and non-secret
  config fingerprint are unchanged. Explicit force refresh and successful
  distill push/replay invalidation preserve material task changes and write/read
  round trips without paying for unchanged half-hourly recall.
- **Final Telegram command mypy ratchet (#346).** Removed the last
  `core.bot_commands` `attr-defined` exception after the typed composition
  boundary reached zero package-complete mypy errors.

### Added
- **Typed Telegram command state boundary (#346).** Command handling now
  declares its queue, callback, memory, clock, model, keyboard, and task-state
  dependencies without changing command or runtime behavior.
- **Typed Telegram command provider boundary (#346).** Command handling now
  declares its provider, session, approval, and voice callables without
  changing command or runtime behavior.
- **Typed Telegram command access boundary (#346).** Command handling now
  declares its application, access-check, update projection, and conversation
  key callables without changing authorization or handler behavior.
- **Typed Telegram command project-chat boundary (#346).** Command handling now
  declares its usage, runtime browsing, transcript, and message-processing
  dependencies without changing provider or conversation behavior.
- **Typed Telegram command session boundary (#346).** Command handling now
  declares its session read-and-patch dependency without changing persistence
  behavior or the remaining composition ratchet.
- **Typed Telegram command settings contract (#346).** Command handling now
  declares its read-only restart, data-directory, and Claude settings
  dependencies without changing command behavior or the remaining composition
  ratchet.
- **Typed Telegram lifecycle composition contract (#346).** Lifecycle handling
  now declares its composed configuration, session, polling, distill, push,
  filesystem, and cross-mixin dependencies explicitly, removing the
  `core.bot_lifecycle` mypy exception without changing runtime behavior.
- **Typed Telegram voice composition contract (#346).** Voice handling now
  declares its composed task, media, delivery, access, queue, and Telegram
  dependencies explicitly, removing the `core.bot_voice` mypy exception
  without changing voice, document, image, sticker, or reply behavior.
- **Typed smart-reply source signature (#346).** Delivery now declares its
  Telegram message input and asynchronous `None` result explicitly, enabling
  the next bounded voice-composition contract without changing reply behavior.
- **Typed Telegram voice settings contract (#346).** Voice handling now declares
  its read-only configuration dependency explicitly, removing the settings
  `Any` boundary while the external `BotVoiceMixin` composition exception
  remains separately tracked.
- **Typed Telegram delivery mixin contract (#346).** Delivery now declares its
  composed configuration, session, Telegram, artifact, and queue dependencies,
  removing `core.bot_delivery` from the `attr-defined` mypy exception without
  changing rendering, file handling, resume, or approval behavior.
- **Typed Telegram access mixin contract (#346).** Access and permission
  handling now declares its composed configuration, session, conversation-key,
  and approval-token dependencies explicitly, removing `core.bot_access` from
  the `attr-defined` mypy exception without changing policy behavior.
- **Typed ProjectChat history mixin contract (#346).** Transcript history now
  declares its composed conversation-directory dependency explicitly,
  removing `core.project_chat_history` from the `attr-defined` mypy exception
  without changing transcript parsing, filtering, ordering, or cleanup.
- **Typed Telegram status mixin contract (#346).** The heartbeat status
  callback now declares its read-only configuration dependency explicitly,
  removing `core.bot_status` from the `attr-defined` mypy exception without
  changing heartbeat delivery, persistence, or cleanup behavior.
- **Typed Telegram approval mixin contract (#346).** The approval bridge now
  declares its composed configuration, project-chat approval port, injected
  callables, and bounded pending state explicitly, removing the file-wide
  `attr-defined` suppression without changing approval ownership, timeout,
  replay, race, or cleanup behavior.
- **Typed ProjectChat request-progress coordinator (#346).** Request creation,
  progress-task ownership, bounded reap, heartbeat cleanup, duration logging,
  and task-ledger finish now run through an independently tested typed
  component with a minimal request/task handle. `RequestLifecycle` and its
  caller remain the only terminal and finalization-winner authority; session,
  response, stream, approval, and delivery state stay outside the component.
  Finalization effects remain ordered and exactly-once, independently canceled
  progress tasks are reaped, caller cancellation still propagates, and active
  session tokens now deactivate from an outer `finally` even if a finalization
  callback fails. Duration is sampled after progress reap and heartbeat cleanup
  to preserve the prior elapsed-time boundary. `_process_agent_message` drops
  from CC 64 to 57, and the largest new function is CC 6.
- **Typed provider-neutral turn stream consumer (#346).** Admission waits,
  terminal-stall waits, event sequencing, and the ordered
  interrupt→pending-read drain→stalled-owner abort→iterator-close path now
  live behind one independently tested typed boundary. The consumer returns
  explicit completed/admission-timeout/terminal-stall outcomes instead of
  mutating nested `nonlocal` flags, while lifecycle and approval authority,
  session ownership, ledger finalization, usage metering, output delivery,
  and response construction remain with their existing owners. Direct tests
  cover timeout races, tool/approval suppression, callback failures, cleanup
  order, abort failure, and repeated cancellation. The nested CC 20 consumer
  and its suppression are removed, `_process_agent_message` drops from CC 72
  to 64, and the largest new function is CC 8.
- **Typed provider-neutral turn event state (#346).** ProjectChat now keeps
  admission, attempt metering, approval-pending, tool balance/labels, and the
  current runtime error in one independently tested, I/O-free per-turn state
  object. Typed transitions preserve the existing event order while runtime
  reads, approvals, output delivery, lifecycle authority, session ownership,
  metering effects, and finalization remain with the orchestrator. Tool depth
  is derived from distinct active call IDs, so duplicate starts and unrelated
  completions cannot prematurely enable or indefinitely suppress stall
  recovery. The
  `_process_agent_message` complexity baseline drops from 82 to 72 and its
  nested event consumer from 30 to 20 without adding a new suppression.
- **Typed timeout-preserving ProjectChat event reads (#346).** Bounded
  admission and terminal-stall waits now retain one exact provider
  `__anext__` task without cancelling it on timeout, so ProjectChat can keep
  the established interrupt-before-cancel order. The reader is independently
  tested for late events, repeated timeouts, iterator failures, consumer
  cancellation, and single-consumer ownership while unbounded reads,
  provider policy, lifecycle state, delivery, and iterator closure remain
  with the existing orchestrator.
- **Typed ProjectChat agent-session registry (#346).** Cached wrappers, active
  turn ownership, approval generations, start times, and admission state now
  move through one independently tested registry instead of six parallel
  mixin containers. Exact cache/turn tokens protect stale cleanup and LRU
  eviction, generation high-water survives recycling, health remains
  body-free, and stop/close serialize attachment so an old interrupt cannot
  reach a newly registered turn.
- **Default-on resident session resource guard.** A 60-second body-free sweep
  closes conversation-local runtimes after four idle hours, keeps at most two
  cached sessions with active-turn protection, and applies a 1 GiB bridge-tree
  RSS high-water mark. Codex additionally recycles its idle app-server before
  a third conversation attachment so superseded MCP subprocess generations
  cannot accumulate. Durable provider session ids are never deleted: the next
  message reconnects and resumes the same conversation. Health signals expose
  resident/active counts, RSS, evictions, attachments, and runtime recycles.
- **Fail-closed Codex async-completion capability boundary (#646).** The
  runtime now exposes a body-free degraded diagnostic for otherwise-valid
  `turn/completed` notifications that do not match its exact active turn,
  distinguishing bounded recent-terminal duplicates from other unowned
  completions without retaining provider ids, items, text, errors, or raw
  payloads. Such events remain deliberately undelivered: no Telegram send,
  journal, `thread/read` replay, or Claude transcript inference occurs until
  Codex provides a documented detached-ownership signal. The provider-neutral
  runtime contract now also exposes the executable capability decision,
  including the official `turn/completed` and `thread/read` surfaces, the
  exact-active-turn ownership limit, and the absence of a negotiated protocol
  version; unknown versions remain explicitly degraded.
- **Owner-only external bridge restart handoff (#708).** Linux systemd nodes
  can opt in with `CCC_BRIDGE_RESTART_HANDOFF=systemd` to expose `/restart` in
  private chats. The bridge durably prepares a body-free receipt, asks
  `systemd-run` to create a delayed worker outside the target cgroup, and
  acknowledges only after systemd accepts that worker. The worker revalidates
  the exact `ccc-telegram-bridge*.service` target, restarts it without a shell,
  and requires a replacement MainPID plus fresh `available` health before the
  new bridge reports completion. Empty/multiple-owner allowlists, group chats,
  unsupported managers, duplicate active requests, unsafe receipt files, and
  arbitrary units fail closed. The #706 raw in-tree restart guard remains.

### Fixed
- **Replaced Claude conversations no longer leave their SDK and MCP process
  trees alive until the whole bridge restarts.** Session eviction now closes
  conversation-local runtimes with a bounded, fail-open cleanup; closed Claude
  sessions also remove themselves from the runtime registry. `/new`, model or
  policy changes, runtime failures, stalls, timeouts, and `/revert` therefore
  release the superseded client instead of accumulating hidden child trees.
- **Heartbeat duration samples are recorded again on the provider-neutral
  runtime path.** The Claude adapter cutover had retained ETA reads but dropped
  the terminal write call, leaving `duration.jsonl` stale. Every finalized
  request now appends body-free wall-clock metadata off the event loop,
  including failed, canceled, and timed-out outcomes.
- **A timed-out Claude turn abort could cancel SDK shutdown before it reached
  its bounded subprocess TERM/KILL escalation (#691).** Claude sessions now
  seal synchronously and keep one shielded, joinable cleanup task, so a short
  project-chat abort timeout cannot abandon `disconnect()` or make later
  `close()` calls trust a half-closed flag. Stalled shared-session recovery
  seals the waiter before starting owner cleanup, rechecks that seal after lock
  admission, and rotates the poisoned lock in `finally`; a fresh session can
  proceed while only the old waiter/owner clients finish shutdown.
- **Claude audience-scoped memory now preserves the DM/group privacy boundary.**
  Telegram routes pass an opaque, canonical memory environment into each
  Claude SDK session; the runtime reconstructs and byte-for-byte validates that
  route before installing SessionStart/compact/distill hooks. Groups therefore
  read and write only the shared store, while DMs read their private store plus
  explicitly shared facts and private-only legacy memory. Persisted sessions
  without a matching route label are reset before history access. Claude
  `/resume` and `/revert` controls are disabled in this mode because its global
  transcript directory cannot safely produce audience-filtered previews or
  mutations.
- **An in-turn `start.sh --restart` could stop its own bridge and die before
  relaunching it (#706).** Restart now walks the caller's parent chain before
  any destructive action and refuses with exit 5 when the driver is a
  descendant of the target bot or daemon supervisor. The old bridge remains
  available and the error names the external systemd/unmanaged recovery lanes;
  the guard also covers an installed-but-inactive systemd unit alongside a
  detached serving bridge.
- **A losing concurrent bot instance could delete the surviving instance's pid /
  token-lock files, orphaning a healthy bot (#703).** Root cause of the false
  `degraded`/DOWN race that PR #702 papered over at the reporting layer: a
  newcomer overwrote the shared `bot.pid` in `initialize_process()`, then on
  exit (after losing the Telegram getUpdates conflict) unlinked it because it
  now recorded the newcomer's own pid — leaving the survivor unregistered.
  `_write_pid_locked()` now refuses to clobber a pid file that records a
  *different, live* process, and the token-lock teardown only unlinks a lock
  that still records this pid (or a dead one), mirroring the existing pid-file
  ownership guard. Legitimate reclaim of a dead-pid file and normal cleanup are
  unchanged.
- **`--status` mis-reported a healthy, systemd-managed bridge as `degraded` when
  its pid file was lost to the concurrent-instance race.** When the pid file is
  missing or stale but a live project bot is the active systemd `MainPID`,
  `--status` now reconciles against the service manager and renders the real
  health snapshot (`available`) instead of `degraded (no PID file)`. A new
  `service-systemd.sh main-pid` subcommand exposes the active unit's `MainPID`
  using the same conservative ownership rule as `is-managed`, so `--status`,
  `--restart`, and the fleet watchdogs agree on what "managed" means. Genuinely
  unmanaged orphans (no systemd owner) still report `degraded`.
- **A missing provider terminal event could still pin the next Telegram request
  before its first runtime event (#625).** Requests now enter an explicit
  `waiting-for-turn` ledger/health state and have a separate bounded admission
  timeout (`CCC_TURN_ADMISSION_TIMEOUT_SECONDS`, default 300s). On timeout the
  bridge interrupts the live owner before cancelling its event iterator,
  evicts the poisoned session, and releases the conversation FIFO. The Claude
  adapter additionally tracks the real owner of each shared session lock,
  closes that owner, and rotates only the affected lock so a recreated session
  cannot inherit the dead queue. Long-running tools and approval waits remain
  governed by their existing post-admission lifecycle guards.
- **Telegram bridge memory could cross from DMs into public chats.** The new
  opt-in `CCC_BRIDGE_MEMORY_MODE=audience-scoped` routes public conversations
  to one shared local store and each DM to an opaque HMAC-derived private store;
  DMs can recall shared facts, while groups/channels cannot read DM-private or
  unscoped legacy sources. Resume/checkpoint/distill queues, local facts, caches,
  and indexes inherit the same paths, shared facts carry an explicit privacy
  label, and raw Telegram ids never enter memory paths or hook settings. Global
  Honcho and Family Wiki read/write paths are disabled in this mode until they
  have physical audience sessions/labels. Memory plus `shared-all` now fails closed unless
  an explicit unsafe override restores legacy `curated` behavior.
- **Outbound file delivery covered too few file types.** Replies that referenced
  an agent-produced file only auto-sent it to Telegram when its extension was one
  of nine hardcoded types (`png/jpg/jpeg/gif/webp/mp4/mp3/pdf/zip`), so common
  deliverables like `.csv`, `.md`, `.txt`, `.json`, `.xlsx`, `.docx`, `.pptx`,
  archives, and most audio/video were silently never sent. `_FILE_PATH_RE` is now
  built from a curated `_SENDABLE_FILE_EXTENSIONS` list spanning document, data,
  spreadsheet, presentation, archive, and audio/video/image families (source code
  and executables stay excluded so ordinary coding turns don't push every edited
  file), with an order-independent trailing boundary that prevents partial-suffix
  clipping (e.g. `.json` → `.js`). The auto-send size ceiling is raised from 10 MB
  to the Telegram Bot API's 50 MB document limit (`MAX_SEND_FILE_BYTES`).
- **Files outside `PROJECT_ROOT` were silently dropped on send.** The referenced
  file confirmation flow (`_prompt_outside_file_confirmation` / the `extsend:`
  callback) existed but was never wired into the reply path, so any deliverable
  the agent produced outside the project root simply never arrived. Text,
  voice-only artifact, and send paths now route out-of-project files through
  `_maybe_prompt_outside_files`,
  which offers a one-tap confirm before sending (and is skipped when the owner
  user id is unknown, so callers without one cannot expose out-of-project paths).
  In-root files continue to send automatically.

### Changed
- **Accept all inbound Telegram document types (follow-up to #503/#505).** The
  inbound document path no longer filters by file type: the MIME/extension
  allowlist preflight and the post-download executable-magic-byte rejection are
  removed, so every file an allowlisted user sends is downloaded and forwarded
  to the active agent. The Telegram allowlist remains the trust boundary; all of
  #505's storage hardening is retained (validated owner-owned `0700` dirfd,
  `O_EXCL`/`O_NOFOLLOW`, random server-side names, validated regular-file `0600`
  permissions, bounded writes, metadata/size rechecks), the bridge never
  executes uploads, and agent-side execution stays gated by the Bash tool
  policy. The stored artifact now preserves the sender's real suffix when it is a
  safe token (falling back to a MIME-derived extension, then `.dat`). Size
  enforcement via `CCC_MAX_DOCUMENT_SIZE_MB` is unchanged.
- **Provider-aware bridge health (#481).** Runtime readiness now probes the
  configured agent provider: Claude nodes use `claude auth status --json`,
  while Codex nodes use `codex login status`. `health.json` publishes the
  active provider under `agent`, and `start.sh --status` labels that component
  as Claude or Codex while retaining the legacy `claude` field for schema-v1
  consumers.
- **Unrestricted Codex package default (#415).** The default `auto-approve`
  policy now sends `approvalPolicy=never`, no reviewer, and
  `sandboxPolicy={type: dangerFullAccess}` on every Codex turn regardless of
  execution profile. This supersedes the network-off workspace default added
  in #412: root bridges can now access external/Tailscale networks, host files,
  systemd, SSH, devices, and paths outside the workspace without prompting.
  Every allowlisted Telegram user is part of the effective trust boundary;
  single-owner operation is strongly recommended. Explicit `auto-review`,
  `approve-each`, and `disabled` policies retain their prior behavior.

### Added
- **Provider-neutral read-only `/usage` (#502).** Authorized Telegram users can
  inspect Codex account rate limits/token summaries and exact-thread token
  updates through the official app-server protocol without starting a turn.
  Claude sessions expose already-observed Agent SDK usage/cost plus optional
  documented status-line context and Pro/Max windows via a TTL-bound,
  owner-only, atomic allowlist snapshot. Missing fields remain explicitly
  unavailable; transcripts, credentials, private endpoints, and reset-credit
  consumption are never used.
- **Private inbound Telegram documents (#503).** Non-image `Document` updates now
  pass the allowlist before download, land under the project-scoped bot data
  directory with collision-resistant names, validated dirfd-relative `O_EXCL`/
  `O_NOFOLLOW` creation, and exact `0700`/`0600` permissions. Declared Telegram
  metadata and bounded actual writes are both enforced via
  `CCC_MAX_DOCUMENT_SIZE_MB`; MIME/extension mismatches and executable magic are
  rejected, while queue overflow and download/runtime failures are user-visible
  instead of silently dropped. Sensitive document prompts bypass normal
  chat-input logging in favor of a fixed audit event.
  Temporary files are removed on success, failure, cancellation, and
  stale-startup cleanup.
- **Coverage, mypy, and complexity regression gates (#348).** The CI coverage
  run now measures branch coverage and fails under 72% (measured baseline
  74.1%; staged plan to 80% in `docs/quality-baseline.md`). Ruff gains the
  `C901` complexity gate (`max-complexity = 15`): new functions above CC 15
  fail CI, while the 19 pre-existing hotspots carry explicit per-function
  `# noqa: C901 -- #348 baseline hotspot` markers so the exception list stays
  review-visible. Mypy now checks all 34 `bridge/core` modules — six real
  errors surfaced by the expansion were fixed (lazy-init collaborator
  annotations in `bot_voice`, an `Optional` declaration for
  `_fatal_polling_error` in `bot_lifecycle`, a stale ignore in
  `session_isolation`) — with a single review-visible baseline override
  (`attr-defined` only, mixin modules only) pending the typed-composition
  refactor. New behavior tests cover the deny/error/empty/no-match paths of
  the access and delivery mixins (allowlist denials per update type,
  stale-message drops, Bash per-call approval round-trip incl. digest
  mismatch, outside-path approval round-trip, resume-selection
  mismatch/no-match, pending-question consumption, queue overflow, heartbeat
  status callback send/edit/delete/error fail-open contract).
- **Hash-locked runtime dependency installs + wheel smoke gate (#349).**
  `bridge/requirements.lock.txt` is a new pip-compile `--generate-hashes` lock
  of the runtime dependency set, generated from the same source as the CI lock
  (`bridge/pyproject.toml`) and constrained to it so runtime nodes install
  exactly the versions CI tested. `start.sh` now installs it with
  `pip --require-hashes` by default and adds the first-party bridge package
  with `--no-deps`, so clean installs at the same checkout resolve identical
  versions/hashes and unhashed transitive dependencies are rejected; the
  legacy lower-bound `requirements.txt` flow remains available behind the
  documented `CCC_DEPS_UNLOCKED=1` escape hatch — honored from the process
  environment or, like other bridge settings, from the project/global `.env`
  (the locked path also drops
  the previous unpinned `pip install --upgrade pip`, removing an
  install-time nondeterminism source). Both locks are regenerated together by
  the new `scripts/ccc-deps-lock.sh`, which records the Termux/Linux/macOS
  single-lock marker policy and enforces runtime⊆CI version consistency —
  also guarded in CI by the new `tests/test_runtime_deps_lock.py`. A new
  `wheel-smoke` CI job (declared as a required context in
  `.github/required-checks.json`; the live branch-protection addition follows
  the approved #350 post-merge pattern) builds the bridge wheel with
  `--no-isolation` (the setuptools backend is hash-pinned in the CI lock, so
  the build fetches nothing unhashed), installs the hash-locked runtime set
  plus the wheel with `--no-deps` into a clean venv,
  import/config-smokes the installed package outside the source tree, and
  makes `pip check` and `pip-audit` (over the hash-locked runtime set)
  blocking gates.
- **Runtime health probe + threshold alerts, detection-only (#389).** A new
  periodic lifecycle task exports four structured signals to
  `health.json → signals` every `CCC_HEALTH_ALERTS_INTERVAL_SECONDS` (60):
  session liveness (registered streams whose reader task died), heartbeat age
  vs request lifetime (oldest in-flight request compared to
  `CLAUDE_PROCESS_TIMEOUT` — the #307 "outlived its own lifetime" class),
  pending/dropped notifications (push-spool backlog + cumulative quarantined
  transcripts from #411 B), and orphan node-claude children (read-only #303
  probe). Configurable thresholds fire redaction-safe alerts (constant
  templates + counts only — never tokens, prompts, or paths) that are logged,
  counted in `health.json`, and queued through the owner-only push-notifier
  spool with per-code cooldown — so a real Telegram send additionally requires
  the existing `CCC_PUSH_ENABLED` opt-in and inherits its dedup and rate
  limits. Detection-only by design: no restart, reap, or any remediation.
  Thresholds and their rationale are documented in `.env.example`.
- **End-to-end delivery reliability harness (#385).** `tests/test_e2e_delivery.py`
  boots the real bridge composition — `TelegramBot` → `ProjectChatHandler` with
  the real reader loop, typing keepalive, session store, task ledger, and
  dead-session recovery — over a fake Telegram surface and a scripted Claude
  SDK client (no network, no live provider, no real token). Three round-trips
  execute for real: a solicited user message delivering its reply to the
  Telegram outbound exactly once; an unsolicited background wakeup turn with no
  pending request still delivering exactly once (#364 P1 — the reader used to
  drop these entirely); and a dead session's persisted terminal task
  notification delivered by the recovery pass and deduplicated on the next pass
  (#364 P2 / #372). A negative control re-introduces the pre-#371 reader drop
  behavior and shows the unsolicited round-trip then fails, proving the
  positive test is the tripwire for that regression class. Runs
  deterministically inside the required `bridge-tests` CI gate.
- **Explicit safe Codex default (#412).** The default `auto-approve` policy now
  sends `approvalPolicy=never`, no reviewer, and a network-off `workspaceWrite`
  sandbox on every Codex turn. New clean Codex deployments therefore no longer
  depend on a node-local `config.toml` sandbox default to preserve the intended
  low-friction workspace boundary; explicit node policy overrides remain intact.
- **Codex low-friction auto-review policy (#409).** `CCC_BRIDGE_BASH_POLICY=auto-review`
  now sends the deployed app-server's exact `on-request` approval policy,
  `auto_review` reviewer, and a network-off `workspaceWrite` sandbox on every
  turn. Routine workspace work continues automatically while eligible boundary
  crossings are evaluated by Codex's reviewer agent. The policy is transported
  through the provider-neutral session contract, participates in session-cache
  invalidation, never enables `dangerFullAccess`, and degrades conservatively to
  per-call human approval when the active provider is Claude.
- **Telegram reply-context injection** (`core/bot_shared.build_reply_context_prefix`, #380).
  When a user *replies* to an earlier message, the bridge previously forwarded
  only the new text and dropped the quoted original, so the agent couldn't tell
  which prior message was referenced. Now the replied-to original is prepended as
  a single-line, JSON-encoded context record before the user's text, across the
  text, photo, and voice handlers. The extraction follows the Hermes Agent
  pattern: prefer Telegram's native partial quote (`message.quote`) so replying
  to one selected substring of a multi-section message doesn't inject the whole
  original; otherwise fall back to the replied-to text/caption and cap the
  snippet at 500 chars. Exact bot and owner identities are distinguished;
  different or unknown authors are labeled as untrusted context that is never
  instructions, and quote/newline/control characters cannot escape the record.
  Non-reply messages and text-less media replies are unchanged. 18 helper tests
  plus 3 text/photo/voice wiring tests cover the trust boundary.
- **Persistent task ledger** (`core/task_ledger.py`) — the structural fix for the
  recurring "typing / ⏳ Working stuck after the work is done" class of bugs, ported
  from the Hermes/A2A task-lifecycle model (jinwon-int/a2a-nexus `task-projection.ts`,
  terminal-outbox pattern). Previously the bridge *inferred* request status from
  in-memory stream liveness, so every crash/hang/race left indicators stranded.
  Now every request gets a persisted record with an explicit state
  (`working` / `input-required` → `completed` / `failed` / `canceled` / `timeout` /
  `interrupted`) and the status message is a projection of it:
  - every completion/cancel/timeout/error path is a terminal transition through the
    ledger — an indicator can no longer outlive its task record;
  - a terminal cleanup whose Telegram delete fails leaves a retryable `terminal_op`
    (mini terminal-outbox), drained every 10s and at startup;
  - startup reconciliation marks records from a dead process `interrupted` and edits
    their frozen "⏳ Working" message into a short resend notice
    (`CCC_TASK_INTERRUPTED_NOTICE=false` to delete instead); ledger path override:
    `CCC_TASK_LEDGER_PATH` (default `BOT_DATA_DIR/tasks.json`).
  - 14 new unit/integration tests (`test_task_ledger.py` + heartbeat-loop ledger cases).

### Changed
- **Termux session-store path compatibility.** Ancestor validation now permits the
  current Termux app's exact non-world-writable `.../com.termux/files` root and
  OS-owned Android platform ancestors on validated, current-UID-owned canonical
  Termux data paths. Symlinks, untrusted group/world-writable ancestors,
  missing or spoofed prefixes, and writable final storage directories remain
  fail-closed.
- **Execution profiles (#376).** `CCC_BRIDGE_EXECUTION_PROFILE` now separates the
  SDK execution boundary from `CCC_BRIDGE_BASH_POLICY` approval UX. The package
  default `strict-project` preserves PR #363's fail-closed project-root OS
  sandbox. Explicit `owner-operator` restores normal host-capable Claude Code
  execution and user/project/local settings only when
  `CCC_REQUIRE_ALLOWLIST=true` and `ALLOWED_USER_IDS` resolves to one owner;
  shared/open owner mode refuses startup. `disabled` and unknown/unsafe values
  hard-deny Bash and suppress filesystem settings sources so settings hooks
  cannot retain host execution. Startup logs expose the effective profile, Bash
  policy, and host-scope boolean without logging owner IDs or secrets.
- `CCC_BRIDGE_BASH_POLICY` has three explicit states and defaults to
  `auto-approve`. Bash now runs inside a strict Claude Code OS sandbox with
  unsandboxed fallback/excluded commands disabled, host reads denied by default,
  and SDK startup failing closed when the sandbox is unavailable. The bridge
  ignores user/project/local settings for SDK streams so merged filesystem
  arrays cannot widen the boundary. `approve-each` adds Telegram confirmation
  on top of the same sandbox; `disabled` removes Bash entirely. Unknown values
  fail closed. Linux/WSL2 requires `bubblewrap` and `socat`.

### Fixed
- **Requests whose terminal event never arrives are released within a bounded
  grace instead of blocking the conversation for hours (#411, part C).** When
  the agent produced answer text but the terminal event (Claude
  `ResultMessage` / provider completion) vanished, the request previously
  stayed `working` until the full process timeout (default 21600s), and
  same-conversation serialization blocked every follow-up message with it
  (observed live: a 1,866-char answer written to the transcript, never
  delivered, FIFO stuck for 26+ minutes while all health probes read
  healthy). Both provider paths now share one lifecycle invariant, tuned by
  `CCC_TERMINAL_STALL_SECONDS` (default 300, 0 disables): once answer text is
  the latest meaningful activity — no tool running, no approval pending — and
  the stream stays silent for the grace period, the buffered answer is
  delivered exactly once with an explicit stall notice, the turn is
  interrupted, the task-ledger record terminalizes, and the conversation FIFO
  releases so queued messages proceed. Exactly-once is structural: the Claude
  path tears down the dead stream and swallows at most one late
  `ResultMessage` racing the teardown; the provider-neutral path closes the
  abandoned event iterator so a late completion has no consumer. Long tool
  runs and input-required approval waits are exempt (their silence is
  legitimate), and a fresh stream event restarts the countdown. Released
  requests are counted in `health.json → requests.stalled`.
- **Rejected dead-session transcripts are quarantined instead of rescanned
  forever (#411, part B).** When dead-session recovery rejects a transcript as
  unsafe to replay (`TranscriptRejected`), the bridge previously re-parsed and
  re-warned about the same immutable file on every 60-second tick, with no
  owner notification (observed live: identical rejection warnings every minute
  for over an hour). A rejection now persists a quarantine record in the
  conversation's session state, fingerprinted by session id, constant reason
  code, and the file's dev/inode/size/mtime identity. Subsequent ticks skip the
  parse entirely while the identity is unchanged; the owner gets exactly one
  redacted notice (reason code only — never transcript content or paths)
  explaining that automatic recovery is impossible and the task should be
  re-run if still needed. A failed notice is retried on later ticks without
  re-parsing. Identity drift (operator touch/replace) or session rotation
  triggers a bounded re-evaluation: a repaired transcript resumes normal
  recovery and lifts the quarantine; a still-broken one re-quarantines under
  its new fingerprint. Quarantine state survives restarts (it lives in
  `sessions.json`), retention is one record per conversation by construction,
  and new quarantine events are counted in
  `health.json → recovery.quarantined_transcripts`.
- **Transient Telegram outages no longer cancel in-flight AI turns (#411, part A).**
  A runtime `NetworkError`/`TimedOut` or a watchdog-detected hang previously tore
  down the whole Application lifecycle, taking the in-progress agent turn with it
  (observed live: a ~10s transport blip cancelled a running Claude turn and its
  answer was never delivered). Polling exits are now supervised: the bridge first
  runs a bounded transport-only reconnect (`_RECONNECT_ATTEMPTS`, exponential
  backoff) that restarts only the updater — the Application object, bot request
  pools, conversation FIFO, and every in-flight agent turn survive untouched, so
  a turn finishing mid-outage still delivers exactly once through the surviving
  bot. Escalation to the full teardown/rebuild path happens only when the
  reconnect fails outright or reconnected polling keeps dying within
  `_MIN_UPTIME` (preserving the rapid-crash SystemExit accounting). The polling
  watchdog now stays alive after triggering a restart, since no rebuild recreates
  it after a transport-only reconnect. Reconnects never drop pending updates —
  only the process's very first polling start drops the backlog — so messages
  sent during an outage are no longer lost. Permanent failures (invalid token,
  getUpdates conflict, revoked token) keep their fail-closed SystemExit, and the
  in-flight requests they terminate are now attributed in
  `health.json → transport.cancelled_by_transport`; successful transport-only
  reconnects increment `transport.reconnects`. Both `start_polling` calls now
  register a synchronous `error_callback`: python-telegram-bot retries
  getUpdates errors indefinitely in a background loop with `updater.running`
  still True, so a `Conflict`/`Forbidden` raised *after* polling started would
  otherwise never surface anywhere — the callback flags permanent errors and
  the polling supervisor re-raises them into the fail-closed handlers.
  `InvalidToken` takes a third path: PTB re-raises it inside the retry loop
  *without* invoking the error callback, killing the polling task while
  `updater.running` stays True. The supervisor now also watches the polling
  task itself (defensively, with the get_me watchdog as fallback) and routes
  a task killed by a permanent error into the same fail-closed handlers.
- **Canonical update provenance (#351).** `bridge/start.sh` no longer compares
  the vendored bridge changelog with `terranc/claude-telegram-bot-bridge`
  releases and then pulls whichever checkout happens to be current. `--upgrade`
  now delegates to the hardened `scripts/ccc-self-update.sh` against the
  canonical repository and pinned `main` branch, preserving its exit code;
  `--version`, startup output, doctor, and fleet reports share the
  `scripts/ccc-version.sh` checkout identity. Canonical clone/update docs and a
  fixture-based no-network regression test cover the compatibility entry point.
- **Heartbeat cleanup retry path (#307).** If deleting a stalled `⏳ Working` status
  message fails, the bridge now keeps the message id on the live request so the
  next heartbeat tick retries the cleanup instead of losing the id and leaving a
  dangling status line behind.
- **Self-update restarted the bridge mid-task**, killing in-flight `claude` children
  (SIGTERM → exit 143) and destroying the user's work — the root cause behind the
  frozen heartbeats below and the frequent "resend please" interruptions. The bridge
  now publishes an in-flight `workload` snapshot (active request count + oldest age)
  to `health.json` every 10s, and `ccc-self-update.sh` **defers the whole run (exit 8)
  while the bridge is busy**, retrying on the next scheduled tick. Bounded so it can't
  starve updates (`CCC_SELF_UPDATE_BUSY_MAX_SECONDS` per task, `..._MAX_DEFER_SECONDS`
  total); fail-open and `--force`-bypassable. See `docs/self-update.md`.
- **Dangling `⏳ Working — Nm` heartbeat** left frozen as the last chat message after a
  task was effectively done. Two independent causes, both fixed:
  - **Restart orphans (primary).** When the bridge is SIGTERM-killed mid-request
    (exit 143 — frequent on Android/Termux), the in-flight request dies with the
    process and its heartbeat message is never deleted; the restarted bridge has no
    in-memory record of it. Heartbeat message ids are now persisted to
    `BOT_DATA_DIR/heartbeats.json` (`utils/heartbeat_store.py`) on creation and
    discarded on clean deletion, and the bridge sweeps any survivors on startup
    (`_on_ready`, alongside the orphan-process reaper) — mirroring the process reaper
    but for Telegram messages. Override the path with `CCC_HEARTBEAT_STORE_PATH`.
  - **Live stalls (secondary).** If a still-in-flight request goes silent without
    reaching its terminal `ResultMessage` (hung stream), the heartbeat used to tick up
    until the 6-hour `CLAUDE_PROCESS_TIMEOUT`. The reader loop now stamps
    `_PendingRequest.last_event_at` on every SDK event, and `_maybe_update_heartbeat`
    deletes the heartbeat once the stream has been silent for
    `CCC_HEARTBEAT_STALL_SECONDS` (default 300 s; 0 disables). It reappears if activity
    resumes. A legitimately long single tool call emits no intermediate events, so
    raise this value if you run such tools.
  - 12 new unit tests: 9 for the heartbeat-id store, 3 for stall deletion.
- **Orphaned `node claude` processes** accumulate on Android/Termux when the bridge
  restarts or crashes (jinwon-int/ccc-node#303). Root causes addressed:
  - Added `utils/orphan_reaper.py`: scans `/proc` for PPID=1 `node claude` processes
    older than 30 min and SIGTERMs them. No psutil dependency; works on Linux/Termux.
  - Bridge now sweeps orphans at **startup** (`_on_ready`) to clean up survivors from
    a previous crashed run.
  - A **periodic reaper asyncio task** sweeps every 15 minutes during normal operation.
  - Increased `client.disconnect()` timeout from 3 s → 15 s so the SDK transport has
    enough headroom (5 s EOF wait + 5 s SIGTERM + buffer) to actually kill the subprocess
    before the bridge gives up and potentially orphans it.
- 26 new unit tests cover the reaper utility end-to-end.

## [0.10.1] - 2026-05-31

### Fixed
- Skip empty proxy env vars to avoid httpx parse error

## [0.10.0] - 2026-05-25

### Changed
- Migrate from `claude-code-sdk` to `claude-agent-sdk` (v0.1.72+) for improved Claude API integration
- Add OpenTelemetry dependencies for enhanced observability support

### Added
- System prompt instructions for automatic image/file path detection and delivery
- Application screenshots to README showcasing streaming response, voice message, and code editing features

### Fixed
- Auto-split `/skills` command responses exceeding Telegram's 4096 character limit using `_reply_smart`
- Normalize model name `[1M]` suffix to prevent duplicate suffixes (e.g., `[1M][1m]`)
- Add debug logging for file artifact sending to improve troubleshooting

### Removed
- Redundant proxy environment variable passthrough in daemon supervisor (environment inherits from parent)

## [0.9.5] - 2026-04-10

### Added
- Pass proxy environment variables (`http_proxy`, `https_proxy`, `all_proxy`, `no_proxy`) to launchd plist so bot can connect through proxy in startup service mode
- Wait for bot process to start (up to 5 seconds) after `--install` to ensure `--status` returns valid state immediately

### Fixed
- In launchd mode, mark service state as `starting` instead of `unavailable` during restart windows so status reflects that launchd will respawn the process
- Stop bot process before uninstalling launchd plist to ensure clean removal

### Changed
- Document macOS Full Disk Access requirement for `~/Documents`, `~/Desktop`, and `~/Downloads` project directories in README

### Added
- Add optional Telegram streaming tool call display, controlled by `ENABLE_STREAMING_TOOL_CALLS` and disabled by default

### Fixed
- Preserve streamed tool call prefixes across draft updates, overflow splits, and finalization so displayed tool activity is not lost mid-response
- Align connection resilience test expectations with the current polling connection pool configuration

## [0.9.2] - 2026-03-27

### Changed
- Map existing codebase documentation structure
- General updates and maintenance

## [0.9.1] - 2026-03-22

### Fixed
- Persist structured runtime health to `.telegram_bot/health.json` so `start.sh --status` reports live `starting`, `available`, `degraded`, and `unavailable` states instead of relying on stale logs
- Probe Claude CLI authentication during startup and request handling so status output can distinguish Telegram transport issues from Claude availability issues
- Stop the daemon supervisor before the bot process during `start.sh --stop`, and keep shared token lock files intact when the current bot is not the owner

### Changed
- Expanded health and status regression coverage for runtime cleanup, stale health detection, supervisor shutdown, and component-specific degraded reporting

## [0.9.0] - 2026-03-20

### Added
- Automatically start a new Claude chat when the gap since the previous user message exceeds `AUTO_NEW_SESSION_AFTER_HOURS`, with configuration support and regression tests for session/voice flows

### Fixed
- Make `start.sh --status` report layered bot health so a live process stays `running` even when Telegram networking or Claude SDK calls are degraded
- Treat Claude SDK 403/upstream errors as retryable degraded state in status output instead of incorrectly reporting the bot as unavailable
- Stop the launchd service during `start.sh --stop` so launchd `KeepAlive` no longer immediately respawns the bot and blocks a following `--install`

## [0.8.6] - 2026-03-20

### Fixed
- Use dedicated HTTPX request settings for Telegram polling with HTTP/1.1 and proxy propagation, improving reliability after network changes and proxyed deployments
- Drop stale pending updates on polling restart so the bot resumes with fresh messages after recovery
- Preserve `PATH` and `HOME` in the generated macOS launchd plist so startup service launches reliably outside interactive shells

### Changed
- Updated README documentation for launchd startup behavior and proxy-aware connection recovery

## [0.8.5] - 2026-03-13

### Fixed
- Replace blocking `run_polling()` with low-level async API (`Application.initialize/start/updater.start_polling`) to resolve polling hang where `run_polling()` blocks indefinitely and cannot be interrupted
- Add `getMe()`-based watchdog that probes Telegram API reachability every 60 seconds; after 5 minutes of consecutive failures, stops the updater and restarts polling in-process
- Detect unexpected polling termination and automatically restart without process restart
- Graceful shutdown between restart cycles ensures clean Application teardown

## [0.8.4] - 2026-03-12

### Fixed
- Auto-restart Telegram polling after unexpected exit (e.g. SDK crash triggering graceful shutdown) instead of silently stopping message reception
- Retry transient SDK errors (SIGTERM, SIGKILL, ConnectionRefused) once with automatic reconnection in `process_message`
- NetworkError now retries indefinitely with application rebuild instead of giving up after fixed attempts
- Rapid crash protection: exits only after 5 consecutive polling failures within 30 seconds each

## [0.8.3] - 2026-03-12

### Fixed
- Add network retry logic for connection resilience

## [0.8.2] - 2026-03-10

### Fixed
- Add event loop watchdog that detects zombie state (asyncio loop closed but process alive) and force-exits, allowing start.sh auto-restart to recover
- Enable launchd `KeepAlive` so the service auto-restarts even if start.sh itself exits (e.g. rapid crash limit)

### Changed
- Enhanced `--status` command to detect inactive bots via log mtime checking, reporting detailed diagnostics instead of a misleading "running" status

## [0.8.1] - 2026-03-08

### Fixed
- Volcengine voice transcription now deletes the temporary TOS object after ASR completes, preventing staged voice files from accumulating over time
- TOS cleanup failures are isolated to logs and no longer affect user-facing transcription replies

### Changed
- Extended TOS uploader API to return uploaded object metadata (`object_key` + signed URL) for explicit post-transcription cleanup
- Added tests covering TOS object deletion on both success and failure paths

## [0.8.0] - 2026-03-08

### Added
- macOS voice reply mode with TTS support: bot automatically replies with voice when user sends voice messages, using macOS `say` command + ffmpeg conversion
- Smart voice delivery strategy based on response length (voice-only, text+voice, or text-only fallback)
- `VOICE_REPLY_PERSONA` config for selecting macOS TTS voice persona

### Fixed
- Voice reply mode gracefully falls back to text on non-macOS platforms

### Changed
- Updated README documentation (EN/ZH) with voice reply mode usage guide

## [0.7.0] - 2026-03-08

### Added
- Volcengine ASR support for voice transcription as an alternative to OpenAI Whisper
- TOS (Tencent Object Storage) upload flow for Volcengine ASR integration

### Changed
- Added Star History chart to README files

## [0.6.3] - 2026-03-06

### Changed
- Renamed project from "Telegram Skill Bot" to "Claude Telegram Bot Bridge"
- Updated project name in README.md, README-zh.md, and start.sh
- Changed version display from "Bot version" to "Bridge version"
- Simplified update notification to non-interactive text prompt

## [0.6.2] - 2026-03-06

### Added
- Auto-update check on startup with 1-hour cache to detect new releases
- Interactive upgrade prompt when update is available (upgrade now / skip)
- `--upgrade` command for one-click bot updates via git pull and dependency reinstall
- Version comparison logic to determine if update is needed
- Graceful handling of network failures during update check

### Changed
- Updated README.md and README-zh.md with upgrade command documentation
- Added auto-update feature to Operations section in documentation

## [0.6.1] - 2026-03-05

### Changed
- Simplified bot command descriptions for better user experience in Telegram command menu

## [0.6.0] - 2026-03-05

### Added
- `/revert` command to restore conversation to any previous message state
- 5 revert modes: full restore (code + conversation), conversation only, code only, summarize from point, or cancel
- Paginated history browser showing last 50 messages with inline keyboard navigation
- Priority handling for `/revert`: bypasses message queue limit and cancels active operations
- Interactive mode selection via Telegram inline buttons
- Conversation state restoration by truncating SDK JSONL files to selected message

### Changed
- Updated documentation (README.md, README-zh.md) with `/revert` usage examples
- Improved button text consistency: changed "Never mind" to "Cancel"

## [0.5.0] - 2026-03-05

### Added
- Native Telegram voice message support with automatic transcription via OpenAI Whisper API
- Audio format detection and conversion (OGG/AMR → MP3) using ffmpeg
- Voice message preview in chat: `🎤 Voice: [transcribed text]` before forwarding to Claude
- Priority `/stop` command: immediately cancels running tasks and voice transcription, even when message queue is full
- Comprehensive test coverage for audio processing, transcription, and voice message flow
- Voice configuration options: `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `WHISPER_MODEL`, `MAX_VOICE_DURATION`, `FFMPEG_PATH`
- Automatic cleanup of temporary audio files and stale audio detection
- Retry logic with exponential backoff for Whisper API calls
- Voice message duration validation and cost/duration logging

### Changed
- `/setup` skill now includes optional voice message configuration step
- `.env.example` updated with voice-related configuration options
- Enhanced error handling for voice message processing with user-friendly error messages
- Updated documentation (README, CLAUDE.md) with voice message feature details

## [0.4.0] - 2026-03-04

### Added
- `/setup` skill for conversational, multi-language installation via Claude Code
- Support for installation in any language (English, Chinese, Japanese, Spanish, French, German, etc.)
- Interactive installation wizard with 4-step process (system check, configuration, Python environment, completion)

### Changed
- Renamed `install.sh` to `setup.sh` for consistency with skill naming
- Moved Python virtual environment creation and dependency installation from `start.sh` to `setup.sh`
- `start.sh` now checks for completed installation and provides friendly error message if not installed
- Installation flow now requires running `setup.sh` or `/setup` skill before `start.sh`
- Improved installation prompts with better formatting and clearer instructions
- Fixed color code rendering issues in installation scripts (added `-e` flag to all `echo` commands with color variables)

### Fixed
- Script references in README updated from `install.sh` to `setup.sh`
- Command examples in documentation now reflect new installation flow

## [0.3.0] - 2026-03-03

### Added
- Progressive streaming for AI responses using Telegram draft messages with real-time updates
- Telegram draft API compatibility layer with graceful fallback to regular messages
- Automatic detection of numbered options in responses (not just `AskUserQuestion` tool)
- Streaming configuration via `DRAFT_UPDATE_MIN_CHARS` and `DRAFT_UPDATE_INTERVAL` environment variables

### Fixed
- Duplicate message issue when responses contain option buttons: streamed messages are no longer re-sent
- Improved `AskUserQuestion` denial message with clearer formatting instructions for the AI

### Changed
- Streaming message handler now uses regular `send_message` for initial draft creation to ensure message_id availability
- Large text chunks are split into progressive updates for smoother streaming experience

## [0.2.1] - 2026-03-02

### Added
- Session progress summary: show last assistant message when switching sessions via `/resume`

### Changed
- Remove hardcoded zh-CN language policy; bot preset strings stay minimal English, LLM handles language adaptation naturally

## [0.2.0] - 2026-03-02

### Added
- Long message auto-splitting: responses are split at paragraph/line boundaries (4000-char limit) and sent as multiple messages instead of being truncated
- Typing keepalive loop: background task sends typing indicator at regular intervals during long tool calls to prevent Telegram from dropping the typing status

### Fixed
- Removed 4000-character hard truncation from `_clean_response`; full response content is now preserved
- Inline option keyboard now only appears for `AskUserQuestion` degraded responses (via `force_options` flag), preventing false positives on numbered lists in regular replies

## [0.1.0] - 2026-03-02

### Added
- Telegram bot integration with Claude Code SDK for running Claude sessions from Telegram
- Per-user persistent Claude SDK streams with session history browsing
- Permission gating for file access: auto-allow inside `PROJECT_ROOT`, inline button confirmation for outside
- Message queue per user (max 3 concurrent tasks with overflow rejection)
- `AskUserQuestion` tool degraded to Telegram inline keyboard buttons
- Auto-send media files (photos/documents) when response contains matching file paths
- Session persistence via JSON store (`PROJECT_ROOT/.telegram_bot/sessions.json`)
- Bilingual documentation (English and Chinese)
- `start.sh` lifecycle manager with venv creation, dependency caching, log rotation (14 days), and crash detection
- macOS launchd auto-start support via `--install` / `--uninstall`
- Debug mode with verbose logging and per-session chat file logging
- Proxy support via `PROXY_URL` environment variable
