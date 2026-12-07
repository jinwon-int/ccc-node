# Bridge quality gates and measured baseline (issue #348)

Source-side record of the regression gates added by #348 and the baseline they
were calibrated against. Update this file whenever a gate value changes — the
gates themselves live in config (`pyproject.toml`, `bridge/pyproject.toml`),
this file records the *why* and the measured context.

## Gates

| Gate | Value | Enforced by |
| --- | --- | --- |
| Branch coverage floor | `fail_under = 72` | `bridge/pyproject.toml` `[tool.coverage.report]`, applied to the CI `--cov` run in `bridge-tests` |
| Cyclomatic complexity | `C901`, `max-complexity = 15` | root `pyproject.toml` ruff config, `python-lint` job |
| Type checking | all of `bridge/core` (`disallow_untyped_defs` + `check_untyped_defs` + `disallow_incomplete_defs` with no exemptions; `warn_return_any` with no exemptions since #3004 D5b, #2959; cross-module types checked since #3004, with no error-code exemptions since batch D5d) + contract tests + agent-cron schedule/schema/model/repository modules | root `pyproject.toml` `[tool.mypy]`, `python-lint` job |

## Coverage

Measured on the #348 branch with Python 3.11 (branch coverage enabled — the
gated metric; the earlier 69% in the issue and 77% pre-#348 were *line*
coverage and are not comparable):

- Before the #348 path tests: **74.1%** branch coverage (861 tests).
- Low modules at that point: `bot_status` 25.5%, `bot_commands` 47.7%,
  `bot_delivery` 47.9%, `bot_access` 76.8%.
- After the #348 behavior tests (`test_bot_access_paths`,
  `test_bot_status_callback`, `test_bot_delivery_paths` — targeting exactly
  the deny/error/empty/no-match branches of the access and delivery paths):
  **75.1%** total (899 tests); `bot_access` 93.4%, `bot_status` 97.9%,
  `bot_delivery` 57.1%. `bot_commands` (47.7%) is the next staged target.

**Floor policy**: `fail_under` stays ~2 points under the measured total so
environment noise cannot flake the gate, and is raised in the same PR whenever
a change lifts the measured total by more than that buffer. Staged targets:
72 → 75 → 80 as `bot_commands`/`bot_delivery` gain behavior tests. **80 reached
2026-07-27**: measured branch coverage 81.53% (1,753 tests) after the #346
typed-composition refactor and the behavior-test waves, so the floor ratchets
72 → 80 (1.5pt buffer).
Never lower the floor to admit a regression; lowering requires an issue that
explains why the coverage was lost.

## Complexity baseline (C901 > 15)

New or edited functions above CC 15 fail `python-lint`. The pre-existing
hotspots below are explicitly marked `# noqa: C901 -- #348 baseline hotspot`
at the definition site, so removing or adding a marker is always visible in
review. Refactors should remove markers over time; never add one to new code.

19 baseline markers at introduction: `bot.py::_process_user_message_text` (17),
`bot_delivery.py::_handle_callback` (30), `bot_lifecycle.py::_run_async` (22),
`bot_voice.py::_handle_voice_message` (24), `bot_voice.py::run_task` (20),
`codex_app_server.py::_read_stdout` (16),
`dead_session_recovery.py::recover_dead_session_notifications` (24),
`project_chat.py::_create_user_stream` (16),
`project_chat.py::_disconnect_stream_state` (17),
`project_chat_process.py::_process_agent_message` (41),
`project_chat_process.py::process_message` (20),
`project_chat_reader.py::_reader_loop` (37),
`streaming.py::finalize_draft` (16), `utils/tg_readable.py::_transform` (23),
`scripts/a2a_termux_native_worker.py::validate_env` (18),
`scripts/agent_cron.py::due_plan` (18),
`scripts/ccc_doctor.py::diagnose` (22), `scripts/ccc_doctor.py::main` (16).

Retired since introduction (function deleted with the legacy direct Claude
SDK path, #584 slice C-2): `project_chat.py::_create_user_stream`,
`project_chat.py::_disconnect_stream_state`,
`project_chat_process.py::process_message` (rewritten below the threshold),
`project_chat_process.py::_process_agent_message` (#896 series, marker
removed in PR5 at CC 12),
`project_chat_reader.py::_reader_loop` (module deleted).

Being retired (#896, 2026-09-24 design comment):
`project_chat_process.py::_process_agent_message` is split by pure moves into
same-module helpers, one PR per cut so each is independently revertable.
ruff-mccabe CC with the marker stripped: 100 before the series → 86 after
PR1 (#1974, `_build_streaming_handler` / `_acquire_turn_session`) → 51 after
PR2 (#1975, `_make_turn_callbacks` factories / `_run_turn_stream`) → 28 after
PR3 (#1978, `_resolve_turn_outcome` / `_finish_completed_turn`) → 18 after
PR4 (#1979, `_handle_turn_timeout` / `_handle_turn_exception` /
`_release_turn`) → **12** after PR5 (`_authorize_turn` + the
`_TurnAuthorization` slot, so the `finally` still sees the authorization
flags). The marker was removed in PR5; every helper introduced by the series
is under the threshold and carries no marker.

## Mypy scope

All `bridge/core` modules and the typed agent-cron domain modules are checked
with every error class enabled. The `TelegramBot` mixin modules used to have
`attr-defined` disabled; the last of those overrides was removed in #754
(the mixins now declare the composing class's attributes through typed ports).

Since #2959 every `bridge/core` module must annotate every function
(`disallow_untyped_defs`, via the `core.*` override). mypy skips the body of an
unannotated function, so without this an untyped core helper passed CI
unchecked. Stage 1 listed the modules that still carried unannotated functions
in a second `[[tool.mypy.overrides]]` as a ratchet baseline (25 modules, 240
errors at introduction; 250 in 31 before the stage-1 fixes). Stage 2 emptied
it, and the override was removed in batch 6, so every `bridge/core` module is
now enforced with no exemption. Do not reintroduce a per-module exemption;
annotate the function instead.

While it existed, the baseline override disabled the check for its modules even
when mypy was run with `--disallow-untyped-defs` on the command line (per-module
config wins), so what was left was counted against a copy of `pyproject.toml`
without that override.
Progress: stage 1 listed 25 modules, of which `core.hande.__init__` was already
clean (240 errors in 24). Stage 2, batch 1 annotated nine more and dropped ten,
leaving 15 modules and 222 errors. Annotating a function also makes mypy check
its body. In batch 1 that found `float(RetryAfter.retry_after)` in
`streaming._retry_with_backoff`, which raises `TypeError` when
python-telegram-bot returns a `timedelta` (`PTB_TIMEDELTA`).
Stage 2, batch 2 annotated `danso_memory`, `danso_runtime`,
`project_chat_state`, `bot` and `task_ledger` (30 errors), leaving 10 modules
and 192 errors. The body check that followed raised 30 more errors in `bot`
alone: `_setup_handlers` used the optional `self.application` 28 times without
a `None` guard, `_sdk_conversations_dir` returned `Path` without importing it,
and `_save_session_id` returns nothing. No runtime bug was found.
Stage 2, batch 3 annotated `continuation`, `bot_delivery` and
`danso_progress` (27 errors), leaving 7 modules and 165 errors. The newly
checked bodies raised no further errors.
Stage 2, batch 4 annotated `bot_voice`, `danso_recovery` and `external_wait`
(42 errors), leaving 4 modules and 123 errors. The body check raised 2 more in
`external_wait.mark_resume_started`, where a `None` record was guarded only
through the derived `wake` value. It was restructured to an explicit early
return, which behaves the same.
Stage 2, batch 5 annotated `bot_lifecycle` and `bot_danso_recovery`
(53 errors), leaving 2 modules and 70 errors. The body check raised 12 more in
`bot_lifecycle`: `_run_async` and `_do_graceful_stop` used the optional
`self.application` without narrowing (now `cast`, re-read at each use as
before), and the signal-handler lambda's default argument could not be
inferred (now `add_signal_handler`'s positional arguments). No runtime bug was
found.
Stage 2, batch 6 annotated `danso_worker` and `bot_commands` (70 errors),
emptying the baseline; its override was removed. The body check raised 24 more,
none a runtime bug. In `danso_worker` (21): `asyncio.subprocess.PIPE` streams
are typed optional (narrowed by `_piped`), the spawned process is bound to a
local, `effective_timeout` is a `float` on resume, and the reader results and
queues needed explicit types. In `bot_commands` (3): `_effective_session_id`
and `_offer_danso_recovery_if_failed` were used without a mixin declaration;
both are declared now, which also retires one `type: ignore[attr-defined]`.
Stage 3 turned on `check_untyped_defs` and `disallow_incomplete_defs` for
`core.*`; both were clean at `48760ce3`. `check_untyped_defs` is the one that
adds checking today: a def whose `no-untyped-def` error is silenced with a
`type: ignore` still has its body type-checked, where mypy would otherwise skip
it with only an `annotation-unchecked` note. `disallow_incomplete_defs` is
implied by `disallow_untyped_defs` and only matters if that flag is ever
relaxed for a submodule.
Stage 3, part 2 turned on `warn_return_any` for `core.*` with its own ratchet
baseline: a third `[[tool.mypy.overrides]]` sets it back to false for the 45
modules that still return `Any` from a typed function (145 errors at
`a26f37c1`, all under `bridge/core`, led by `bot_voice` 20, `matrix/bot` 17 and
`bot` 9). A new or already-clean core module is enforced immediately. Remove a
module from that list once it is clean; never add one. As with the stage-1
baseline, count what is left against a copy of `pyproject.toml` without that
override.

Until #3004, mypy read `bridge/` as the source root (`mypy_path = "bridge"`), so
it knew the modules as `core.*`, while the code imports them as
`telegram_bot.core.*`. With `ignore_missing_imports = true`, all 384 such
imports in `bridge/core` were silently `Any`: the mixin bases of `TelegramBot`,
the `bot_ports` Protocols, and every cross-module helper. Most of the 145
`warn_return_any` errors were this artifact. #3004 points `mypy_path` at
`.github/pythonpath`, whose tracked `telegram_bot -> ../../bridge` symlink gives
mypy the same package name the runtime uses, and lists `files` through it. The
`TYPE_CHECKING` dual imports that worked around the old layout
(`core/agent_runtime.py`, `contracts/codex_runtime.py`, five tests; three
other tests only renamed theirs) were
collapsed to their runtime branch. The errors that surfaced, 239 at `a3dcf97e`,
are a ratchet baseline. Each of the 30 modules disables only the error codes it
raises, with the count in a comment next to it, and every other check stays on.
The largest clusters are:
- `danso_worker._execute` (110 `union-attr` on 9 lines): one variable holds both
  event types.
- 38 `no-redef` from `try/except ImportError` fallback imports in the MCP server
  modules.
- 8 `Cannot infer type of lambda` in `bot_delivery`.
The `warn_return_any` baseline shrank from 45 modules to 22, and `bot_approvals`
joined it: before the switch, its returns looked clean only because its imports
were `Any`.
Batch D1 cleared `danso_worker` (114 errors), leaving 124 in 29 modules.
- 110 `union-attr` and 2 `assignment` errors came from `_execute`, which reused
  one variable for both the tool-event and the progress-record queue results.
  The progress branch now has its own `progress` variable, and `last_progress`
  is typed `TaskProgressEvent | None`.
- The other 2 were in `_task_progress`. It now passes the four validated
  counters explicitly instead of `**values`, and casts the already-validated
  `state` to a `_TaskProgressState` Literal. `TASK_PROGRESS_STATES` is built
  from that Literal, so the two cannot drift.
Batch D2 cleared `bot_voice` (5 errors), leaving 119 in 28 modules.
- python-telegram-bot 22.2 types `Voice.duration` as `int | timedelta`. It is
  a `timedelta` under `PTB_TIMEDELTA`, which its next major makes the default.
  On that path the length check `voice.duration > max_voice_duration` would
  raise `TypeError`, and `transcribe_audio` would get a `timedelta`.
- `media.voice_duration_seconds` now turns it into whole seconds once, and both
  uses read that value. An `int` passes through unchanged, which the existing
  Volcengine test and a new Whisper test pin.
- The other two errors came from one `transcriber` variable reused for the
  Whisper and the Volcengine transcriber. Each branch now has its own name.
Batch D3 cleared the 38 `no-redef` errors in 10 modules (`family_ops_server`,
`family_skills_server`, `journal_core`, `dependency_bootstrap` and others),
leaving 81 in 18 modules.
- They are deliberate fallback imports (`try: from telegram_bot… except
  ImportError: from …`, or `if __package__ … else`) for standalone and hook
  installs. The runtime fallbacks stay as they are.
- Each of the 17 fallback statements now carries a line-level
  `# type: ignore[no-redef]`, replacing the module-wide disable.
- Nine of them already had one, written after `# noqa: E402`. mypy only reads a
  `type: ignore` at the start of a comment, so those were never active; they
  now lead the comment.
- `warn_unused_ignores` reports any of them that stops being needed.
Batch D4a declared the port members the mixins already call, leaving 72 errors
in 18 modules.
- `SessionManagerPort` gains `update_session`, `should_start_new_session`,
  `set_last_user_message_at` and `align_active_provider`, with the real
  `SessionManager` signatures.
- `ProjectChatPort.process_message` gains `resume_task` and `dispatch_guard`, in
  the implementation's parameter order.
- `RuntimeDataConfigPort` gains a read-only `danso_model`. It sits there rather
  than on one mixin's slice, so the composed `BotConfigPort` keeps satisfying
  every slice.
- `bot`, `matrix/bot` and `bot_commands` no longer disable `attr-defined`, and
  `bot_commands` no longer disables `call-arg`.
Batch D4b aligned the mixin declarations with the methods they stand for,
leaving 49 errors in 17 modules. It cleared all 18 multiple-inheritance
conflicts in `TelegramBot` and all 5 `override` errors; `core.bot` leaves the
baseline and no module disables `override` any more.
- Eight callable Protocols declared `def __call__(...) -> Awaitable[X]`. An
  `async def` method returns a `Coroutine`, so the declaration was wider than
  the method. They now declare `async def __call__(...) -> X`. Four are in
  `bot_ports` (`ReplySmartFn`, `ProcessUserMessageTextFn`, `EnqueueUserTaskFn`,
  `ClearUserQueueFn`) and four are private to `bot_commands`/`bot_delivery`.
- Nine plain `Callable[...]` attribute declarations had positional-only
  parameters, so they were not a subtype of the named-parameter method. They
  became exact method stubs under `TYPE_CHECKING`, which never exist at
  runtime: `TelegramBot`'s MRO still resolves every name to the implementing
  mixin.
- `_distill_local_sink_worker` was declared with two different single-method
  Protocols. It now uses one `DistillLocalSinkWorkerPort` with both methods.
- `_codex_sandbox_policy` returns `dict[str, AgentJsonValue] | None`, matching
  how it is passed on.
- The five message handlers accept `context: ContextTypes.DEFAULT_TYPE | None`,
  because the durable follow-up replay calls them with `None`.
- Matrix's `_cmd_task_recover`, which deliberately replaces the Telegram
  handler shape, carries a line-level `type: ignore[override]`.
Batch D5a cleared `bot_commands` and `bot_delivery` (15 errors), leaving 34 in
15 modules.
- The `/model` handler used one `models` variable for the runtime `ModelInfo`
  list and for the Claude `(name, label)` tuples. The tuple list is now
  `claude_models`.
- `_deliver_markdown` bound each chunk to a retry factory with default-argument
  lambdas (`lambda p=part: op(p, "HTML")`), whose types mypy cannot infer. They
  are now `functools.partial(op, part, "HTML")`. Arguments are still bound when
  the factory is created, and each call still returns a fresh coroutine, as
  `send_with_retry` requires.
Batch D5c cleared the four test modules (10 errors), leaving 24 in 11 modules.
- `test_codex_runtime` built `CodexThread` fixtures with tuples inside the turn
  payloads. `codex_app_server.JsonValue` is the wire shape (`list`/`dict`, what
  `json.loads` returns), so those values are now lists. The outer `turns` stays
  a tuple, as `CodexThread` declares. The file's 65 tests pass unchanged.
- The two conformance tests imported `tests.runtime_conformance` (and
  `session.manager`) under `TYPE_CHECKING` by the old root name. They now use
  `telegram_bot.*`.
- The contract test that passes an invalid `role` on purpose marks it with
  `cast(Any, "tool")`.
Batch D5b settled the Optional values (18 errors in 9 modules), leaving 6 in 2
modules (`matrix/bot`, `matrix/repin`; batch D5d). It also emptied the
`warn_return_any` baseline (37 `no-any-return` in 22 modules), so that override
is gone and `warn_return_any` now holds for every core module.
- `danso_runtime` read `CCC_DANSO_WORKSPACE` (`Optional[str]`) as `Path(...)` in
  three places after `_configuration` had validated it. The check is now one
  `_danso_workspace()` helper that `_configuration` and those three call sites
  share, with the same error. The memory-context loader binds the narrowed
  `memory_settings` to a local so the closure keeps it.
- `external_wait_monitor` looked up its headline tables with the raw
  `terminal_status` (possibly `None`). It now reads the status once as a string;
  a missing one still falls through to the default headline.
- `distill_worker.AutonomousSpendGate.refund_reservation` took `object`, which
  the real `UsageMeter` (taking `UsageReservation`) could not satisfy because
  parameters are contravariant. It now takes `Any`: the memory package may not
  import the meter's handle type.
- `project_chat._task_ledger` returned `TaskLedger | Literal[True] | None` from
  its `False` sentinel; it now returns the ledger it built.
- The rest are local: a closure narrowing in `matrix/transport`, a reused loop
  variable, an explicit `None` branch for a PR number, a widened `Mapping`
  parameter, `stdout` checked before reading, and two commented `cast`s (a
  frozen Mapping stays a Mapping; the lifecycle mixin's config port is the
  bot's `Settings`).
- The `no-any-return` sites now bind the `Any` value to an annotated local or
  wrap a comparison in `bool(...)`; no runtime value changes.
- `ExternalWaitRegistry._mutate` is generic and honest: it fails open and
  returns `None` when the registry write fails, so it returns `Optional[T]`.
  That made `register()` declare `Optional[str]`; its four CLI callers already
  treat a falsy id as `registry-error`.
Batch D5d cleared the last 6 errors in `matrix/bot` and `matrix/repin`, so the
#3004 per-module baseline is empty: no core module disables an error code.
- `Store.__enter__` was declared `-> Store`, so `with MatrixStore(...) as store`
  lost the subclass and `store.repin` looked missing. It now returns `Self`.
- The two errors at `run_periodic_dead_session_recovery` (`call-arg`, `misc`)
  were not real: `_dead_session_recovery_args()` returned `tuple[Any, ...]`, so
  mypy could not see that the four splatted values leave `stop_event` and
  `on_stats` free. The helper now declares its exact 4-tuple.
- `_write_approval_audit` takes `event: ApprovalAuditEvent` (the `Literal` the
  audit record expects) instead of `str`; both callers already pass a literal.
- `DansoRecoveryMixin._auto_resume_retry_allowed` reads `current` only, so it
  takes a `Mapping`; `_recover_danso_tasks` takes `Application | None` because
  Matrix has no PTB application and the scan never reads it.

## Test time and flakiness baseline

Measured locally (Python 3.11, single process) at #348 introduction:

- Bridge suite with branch coverage: 75.6 s and 76.6 s wall clock across two
  back-to-back runs (899 passed, 2 skipped, 112 subtests each).
- Full repo suite (bridge + root hardening tests, no coverage): ~70 s.
- Flakiness: the two coverage runs produced byte-identical totals and
  identical pass/fail results (zero flaky tests observed; the only failure
  seen during #348 development was build-artifact pollution from a local
  wheel build, not test nondeterminism). CI `bridge-tests` wall-clock
  reference at the time: ~1.5–2 min per matrix leg.

Re-measure and update this section when the suite grows by more than ~20% or
CI runtimes drift noticeably.
