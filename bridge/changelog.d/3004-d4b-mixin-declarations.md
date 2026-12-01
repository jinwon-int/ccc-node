- **quality(mypy): the bot mixins declare each other's methods with their real signatures (#3004, batch D4b).** Once mypy could see the real types, `TelegramBot` showed 18 multiple-inheritance conflicts and 5 `override` errors. Each came from a mixin declaring another mixin's method more loosely than the method itself.
  - Eight callable Protocols returned `Awaitable[X]` from a plain `def __call__`; they now use `async def __call__(...) -> X`, matching an `async def` method. Four are shared in `bot_ports`; four are private.
  - Nine `Callable[...]` attributes had positional-only parameters. They are now exact method stubs under `TYPE_CHECKING`, so the runtime MRO is unchanged.
  - The local distill sink worker gets one shared `DistillLocalSinkWorkerPort` instead of two different one-method Protocols.
  - `_codex_sandbox_policy` returns `dict[str, AgentJsonValue] | None`.
  - The five message handlers accept a `None` context, which the durable follow-up replay already passes.
  - Matrix's deliberately different `_cmd_task_recover` keeps a line-level `type: ignore[override]`.
  
  `core.bot` leaves the #3004 baseline, and no module disables `override` any more. The baseline drops from 72 errors in 18 modules to 49 in 17. No behavior change.
