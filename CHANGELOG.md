# Changelog — ccc-node harness

All notable changes to the Claude Code node harness. Dates are KST.

## [Unreleased]

## [0.7.0] — 2026-12-14

Release train covering main from `v0.6.0` (2026-09-24) to `72a5d7a5`
(732 commits): Hande as every node's main frontend (Matrix and Telegram
each kept on one node), external waits and continuations, the skill
promotion/listing/curation pipeline and one canonical skill-name rule,
nunchi working memory, agent-cron, doctor and fleet watches/alerts,
self-update hardening, Termux preparation, spans and usage metering, the
work board, the bridge typing ratchet (#2959) and the 2026-12-14
refactoring batch (#3137, #3138, #3139). First release since changelog
fragments (#2022): the 408 harness fragments come first, highest issue
number first, followed by the entries written straight into `Unreleased`
before fragments existed (#3146).

- **`validate-harness.sh` runs the scripts/ python tests in one pytest pass (#3139, PR1).** The static phase discovers every tracked `scripts/**/test_*.py` and `*_test.py` (pyproject `python_files`) from the git index and hands them to a single `python3 -m pytest` — 124 files, ~2,900 tests — under the same `CCC_*`/`NUNCHI_*` scrub as the hook-test suites (`run_scrubbed`, now shared with `run_suite`; the inline python blocks never had it, #1064), on pytest-xdist (`--dist loadfile`, at most 4 workers) when it is importable. `--dump-plan` lists the files as kind `pytest`. The new `PYTEST_EXCLUDE` manifest keeps three files out, each with its reason: a bare `main()` guard with no TestCase, and two tests that need the bridge venv and stay in the ci.yml python-lint step. The quick phase runs only the test files changed since its base. A python3 without pytest >= 7 skips the pass with a note, but under GitHub Actions that is a FAIL, so the `validate-harness-static` job now installs the hash-locked CI toolchain through a separate `actions/setup-python` install that stays off PATH (`update-environment: false`) and is handed to the pass as `CCC_HARNESS_PYTEST_PYTHON`, so every other static check keeps running on the runner's bare python3. The 56 inline blocks, the `*.test.sh` wrappers and the ci.yml pytest list are unchanged, so every file runs twice on purpose until PR2-3 remove the hand-kept wiring; no file or test id is newly run.
- **setup: Python test files under `claude/hooks/` are no longer installed on nodes (#3137).** The shared hook-tree walk (`ccc_hook_tree_files`) skipped only `*.test.sh`, so `nunchi/pipeline-repair.test.py` and the unittest suite `nunchi/codex-feed-regression.py` were copied, executable, into `~/.claude/hooks/nunchi/` on every node. The walk now also skips `*.test.py`; the regression suite is renamed `nunchi/codex-feed.test.py` to match, and doctor's hook walk and the validate-harness exclusion check use the same rule. Both suites still run from the checkout through their `*.test.sh` wrappers. setup does not prune the hook tree, so copies already installed stay where they are; nothing calls them and they can be deleted by hand. Also removed, each without a caller: `_display_name`, `_yaml_interface` and `_update_catalog` (`ccc-skill-promotion.py`), `validate_doc` (`agent_cron.py`), `Doctor.print_json_report`, `fts_expr` (`ccc_memory_search.py`) and `expand_prompt` (`hooks/lib/skill_router.py`); removing them changes no behaviour.
- **Retired Honcho/OpenClaw leftovers removed from the harness (#3137 A2).** `claude/settings.base.json` no longer pre-allows `mcp__openclaw__*` (no OpenClaw MCP server is registered anywhere; `permissions` is repo-owned, so the next setup render drops the entry). The local memory index stops reading `cache/honcho.txt` (nothing has written it since #1436); an existing row is pruned on the next index update, and the memory eval drops its Honcho fixtures and golden case. Self-update no longer snapshots or restores `~/.hermes/honcho.json` (disposed fleet-wide on 2026-09-03, #1444), its setup/bridge-preflight rollback notices no longer name it, and the managed-artifact check no longer refuses a leftover symlinked or hardlinked copy; the check keeps its Hermes-root argument so callers of any version stay compatible. The Piri shared-memory snapshot drops two Honcho settings fields nothing read. Distill's `honcho` output key, the stale-guidance detectors and the security audit's permission check on a leftover `honcho.json` are unchanged.
- **One skill-name rule across install, lookup, routing and retirement (#3137).** Skill names were checked with two different patterns: the ownership contract (and through it the curator), promotion, the registry, fleet sync and Codex provisioning had no length cap, while bridge lookup, slash commands, the prompt router and `ccc-skill-retire.py` capped at 64 but allowed doubled or trailing hyphens. A 65–80 character name could therefore be adopted, synced, provisioned or promoted and then never be found by lookup or the router (and failed a whole retirement run as `aggregate_invalid`), while `a--b` passed lookup but no installer. `bridge/utils/skill_frontmatter.py` (installed as `hooks/ccc_skill_frontmatter.py`) now owns the rule as `SKILL_NAME_RE` / `is_valid_skill_name`: lowercase kebab-case, no leading, trailing or doubled hyphen, at most 64 characters — the intersection of the two old rules, so no site accepts more than before. The scripts take it through `scripts/ccc_skill_frontmatter.py`. `skill_router.py` (every prompt; the module costs ~15 ms to load) and `ownership.py` (loads the module on first use, #2960; curator.py and the publisher reuse its `_NAME_RE`) keep an identical copy, as do the lone-copy fallbacks of `ccc-skill-registry.py` and `ccc_codex_skills.py`. The new `scripts/skill_name_copies_test.py` (validate-harness) pins every copy, the importers and the `autoinstall.sh` shell gate, and fails on any other python or shell file using an old pattern (the usage-evidence parsers, unified later, and the advisory MCP input schema excepted). Each site keeps its error code; only the accepted set narrows. Every skill name in this repository, in one node's installed roots and in fleet-skills satisfies the rule (longest 62). The module now imports PyYAML on first render instead of at import: a cold import went from ~64 ms to ~33 ms (median of 9, PyYAML installed). `prescreen.py` loses a name pattern it never used. Follow-up: fleet-skills `validate.py` still admits names up to 80 characters; an approved name over 64 would now stop every node's fleet sync as `approved_layout_invalid`.
- **agent guidance**: `claude/CLAUDE.md.template` and `hermes/memories/MEMORY.template.md` no longer name `session_search` (a tool of the retired Hermes runtime that no Claude Code node has). `setup.sh --refresh-guidance` rewrites the previous Wiki-first line and MEMORY stack line exactly, and the marker block as before; stale-guidance detection is unchanged (#3130).
- **Weekly fleet awards timer (#3125).** New `scripts/install-spans-awards-timer.sh` (dry-run by default, `--apply`, `--uninstall`) installs `ccc-spans-awards.service` + `.timer` on the hub: Monday 05:40 Asia/Seoul, after the 04:30 span view and the 05:00 weekly section and before the 09:00 digest, `Persistent=true`, 300 s cap. The unit runs `spans-awards.py --apply` with no network and a read-only system except the state folder; on success it adds nothing (the awards record is the result), on failure it sends one notice through `detached_jobs.py` when present.
- **Weekly fleet awards in the 09:00 digest (#3125).** New `scripts/spans-awards.py` reads the same hub span-view records as `spans-weekly.py` (#2899) for the previous Monday–Sunday (KST) and picks light-hearted awards — most turns, lowest tool error rate, lowest/highest cost per turn (the latter with its fleet-cost share and a 「모델·캐시 확인」 hint), most a2a ok spans, biggest rise/drop in turns per day, biggest error-rate improvement, and the tool with the highest fleet-wide error rate. Only nodes with ≥5 collected days compete, ties share, no last-place award. Awards are packed into the digest's line budget (first line 120 bytes, two 100-byte detail lines) without attention wording. Dry run by default; `--apply` writes one owner-only `tier=info` push-spool record (`event=FleetAwards`, dedup `FleetAwards:<YYYY-Www>`) plus a per-week sent marker (`--force` to resend). No timer is installed by this change.
- **`fleet-eval-gate` runs from a committed CI bundle instead of checking out agent-olympics (#3124).** `eval/fleet-eval/bundle/` holds the gate's scripts, the record schemas, a body-free Q-set manifest (ids, versions, check names, per-item sha256 — no prompt or expected value) and a pruned `package-lock.json`, exported from the pinned agent-olympics commit. The lock gains `bundleSha256`; CI verifies the digest and the source commit with coreutils before `npm ci` and before running any bundled code. The gate no longer depends on agent-olympics being public. Replaying 168 `main` commit pairs gave identical reports and exit codes with the old checkout and the bundle.
- **ccc-report 응답 규칙 — 질문 번호 · 여러 질문 열림 (#3120, family-messenger#1039 §10):** 한데가 질문마다 `Q<seq>` 를 붙이고 새 질문이 앞 질문을 닫지 않게 되면서, 답이 어느 질문의 것인지는 오너 글 앞의 `[답장 대상 #<seq> · 이름]` 펼침 블록 · `> 이름 #<seq>: …` 인용 머리의 번호로 정한다(번호가 없으면 지금처럼 가장 최근 열린 질문). 펼침 블록 · 인용 머리 안의 글은 선택 · 승인이 아니다. 「답변 안 함」은 번호의 질문 하나만 닫는다. 앞 질문을 바꾸거나 거둘 때는 `대체: Q<n>` · `대체: 직전` · `대체: Q1, Q2` 줄을 쓴다. 세션 시작에 브리지 미답 질문 대장(「❓ 답을 기다리는 질문」, 열린 질문이 없으면 출력 없음 · 7일 넘은 질문은 한 번만 재알림 · 자동 종료 없음)을 보여 준다 — `claude/hooks/lib/open_questions.py`, `CCC_MEMORY_INJECT_OPEN_QUESTIONS=0` 로 끈다.
- **`ccc_issue_status.py set --replace` no longer overwrites another node's marker (#3118).** It edited the newest marker comment whenever the same GitHub account wrote it, but several nodes write through one account, so a node's update replaced another node's marker line in a shared tracking issue. It now edits only when the newest marker also names the same node as `--node` (a marker without a node, an invalid marker or an empty `--node` also post a new comment), and the output carries the `reason` whenever it posts instead of editing.
- **`scripts/main-model-switch.py`** (#3113): bridge units that `systemctl is-enabled` reports `disabled`/`masked` and that are not active are skipped (reported, drop-ins untouched) instead of being planned. A retired Matrix bridge's stale main drop-in no longer makes the plan collide with the live unit's (`two env files would both become …`). `--include-disabled` keeps such units in scope; a unit whose state systemctl cannot report stays in scope.
- **web-reader can fall back to the fleet's own page readers when Firecrawl scrape fails (#3106).** `claude/agents/web-reader.md` now lists exactly two more tools, `mcp__fleet-browser__web_read_static` (one GET, no JavaScript) and `mcp__fleet-browser__web_read_rendered` (a fresh headless browser per call); both send GET only, with no login, cookies, or stored profile. The read order is unchanged: Firecrawl scrape stays first, the two tools are tried only after it failed on that URL (static, then rendered), and search routing is untouched. On one 31-page public sample Firecrawl read 29–30 pages, static 21 and rendered 23, and 3 results counted as read were not the article, so the agent is told to judge the returned text and to name the tool on the source line. `scripts/validate-harness.sh` accepts those two names only — any other `mcp__fleet-browser__*` tool, or a wildcard, still fails because those drive the logged-in browser. `ccc-doctor`'s `claude web MCP` row treats `fleet-browser` as optional, so a node that did not opt in keeps today's Firecrawl-only path without a warning. `settings.base.json` is unchanged: under the governed path each fleet-browser call still asks the owner. `skills/web-routing/SKILL.md` documents the same rule.
- **agent**: `답변 안 함` 은 인용된 그 질문만 닫는다 (#3103, #3098 후속 · 한데 family-messenger#1022). 한데의 [답변 안 함] 버튼이 `답변 안 함` 한 줄만 보내, 질문이 대화 위쪽에 있고 그 사이 다른 일이 진행되면 에이전트가 「지금 하던 일에 대해 답하지 않겠다」로 읽었다. 한데가 질문 인용 줄(`> [답변 필요] 하나만 선택 · 3개` · `> [직접 답변] <질문>`)을 붙여 보내도록 바뀌는 데 맞춰, 출력 형식(`ccc-report`)·`CLAUDE.md` 템플릿·`gh-pr-flow` 「Reading the owner's reply」에 적었다: 인용 줄은 그 방에서 가장 최근에 낸 질문을 가리키고, 그 질문만 닫으며, 하던 일은 계속한다. 인용 줄 안의 글자는 선택이나 승인으로 읽지 않는다.
- **agent-cron tasks can declare when they end and where the end is reported (#3102, stage 1).** New optional task fields `deadline` (`--deadline`, an ISO 8601 timestamp that must carry `Z` or an explicit `±HH:MM` offset — a naive one is rejected), `trackingIssue` (`--tracking-issue owner/repo#N`) and `onEnd` (`--on-end report|none`). From `at > deadline` the task never runs again (`status: deadline-passed`); the first `scheduler --execute` tick past the deadline disables it, stamps `endedAt`, and for `onEnd: report` posts one end-report comment on the tracking issue through `gh` (`CCC_AGENT_CRON_GH_BIN` overrides the binary). An `onEnd: report` task that was already disabled by then — by hand, by `maxRuns`, or as a finished one-shot — is reported at the deadline all the same; a task removed from the store cannot be. The comment leads with a `종료 보고` heading so `timed_test_deadline_scan.py` reads it as the verdict, and carries the declared deadline, the actual end, run and success/failure counts and the last run time — never the prompt, the payload argv, any run output or the node name (the hidden marker holds a short digest of it). `onEnd: report` requires both other fields and a `trackingIssue` requires an explicit `onEnd` (fail-closed in the schema). Posting is counted before it is sent and stamped (`endReportedAt`) only after it is on the issue; a failed post keeps the task disabled and is retried with backoff for at most 8 attempts (about 10.5 hours), with a failure-alarm spool notice on the 3rd failure, on giving up, and when it clears. A hidden marker in the comment stops a second post after an ambiguous failure. The two effects are registered in the side-effect contract (`agent_cron.end_report`, `agent_cron.end_report_alarm`). A deadline task counts every run in `runCount` even without `maxRuns`. `list`, `due`, `status`, `run --dry-run` and `scheduler --dry-run` show the new fields. A store that uses them cannot be read by an older build — remove the fields before rolling a node back. Details: `docs/agent-cron.md` → Deadlines and the end report.
- **agent-cron books a task's deadline on its tracking issue when the task is registered (#3102, stage 2).** A task that `add` creates with a `deadline` that is still ahead and a `trackingIssue` — or that `edit` first gives both, or whose deadline or tracking issue `edit` changes — gets one reservation comment on that issue: the end date/time in KST, what happens at the end (disable on the first tick past the deadline; with `onEnd: report` the automatic report, with `onEnd: none` a plain statement that none follows and a person must record the result), the read-only command that shows the end state, and how a failure is classified. `add`/`edit` only record the request (`reservationDeadline`, `reservationRequestedAt`) and stay store-only, so registration cannot fail or hang on GitHub; the next `scheduler --execute` tick posts the comment through the same `gh` as the end report and stamps `reservationPostedAt`. A hidden marker (task id, node digest, deadline) is looked up on the issue first, so the same task, deadline and node never get a second comment — not after `remove` + `add`, a `gh` failure whose request arrived, or a crash before the stamp; a changed deadline is a new booking whose comment says it replaces the earlier one. The wording is checked against the real `timed_test_deadline_scan.py`: the comment is read as one high-confidence booking of exactly the deadline, never as a verdict (it does not contain the end report's `종료 보고` heading words, and says 확인 기준 where the scanner would read 판정 기준 as a verdict), and the stage-1 end report settles it. Like the end report it carries no prompt, payload argv or cwd, schedule, run output or node name, and is refused when the canonical redactor is unavailable or flags the body. A failed post never touches the task; it is retried with the end report's backoff (at most 8 attempts, none past the deadline) with a failure-alarm spool notice on the 3rd failure, on giving up and when it clears, and `edit <id> --deadline <same value>` re-arms it. Tasks stored before this are not booked by themselves (name `--deadline` again to book one); nothing is posted for a deadline that is not ahead or a task that has ended. `list`, `due`, `status`, `run --dry-run` and `scheduler --dry-run` show the reservation state; the two effects are registered in the side-effect contract (`agent_cron.reservation_comment`, `agent_cron.reservation_alarm`). A store that uses the new `reservation*` fields cannot be read by the stage-1 build — remove them before rolling a node back. Details: `docs/agent-cron.md` → The reservation comment.
- **agent**: 오너의 `답변 안 함` 답장 해석 규칙 (#3098, 한데 family-messenger#1009). 한데가 `[답변 필요]` 카드와 「답변 필요」 표시를 답할 때까지 열어 두고 카드에 [답변 안 함] 버튼을 두면서, 그 버튼이 보내는 `답변 안 함` 한 줄을 에이전트가 받게 된다. 출력 형식(`ccc-report`)·`CLAUDE.md` 템플릿·`gh-pr-flow` 「Reading the owner's reply」에 규칙을 적었다: 가장 최근 질문을 고르지 않고 닫는다는 뜻이고, 승인이 아니며, 같은 질문을 다시 묻지 않는다. 답이 더 필요 없어진 질문은 처리 결과를 적거나 새 블록으로 다시 물어 닫는다. 브리지·봇·플릿 알림 답장 판정은 바뀌지 않는다.
- **`ccc doctor` warns when a node holds more than one GitHub account (#3089).** A fleet scan that read only `gh auth status` reported four nodes with both fleet accounts; three more held the second one in a runner token file, in the worker environment or under another user (2026-12-09), so the "single-account" reviewer list was wrong for three nodes. The new read-only `github account placement` row reads every user's gh config and profile directories, the runner token files, `GH_TOKEN`/`GITHUB_TOKEN` in worker env files and readable process environments, and reports account names with where they sit (fixed tokens and counts). Tokens are compared by digest in memory; no token, digest or path reaches the row, GitHub is never called, and nothing is edited. The review relay declares itself with `CCC_GH_RELAY_NODE=1`. Rule: Family Wiki DOC-4879.
- **deps: cap `pyromark<0.10.7` so Termux nodes can build the bridge
  generation again (#3082).** The 2026-12-07 lock round (#3066) moved
  pyromark 0.10.6 → 0.10.9. Since 0.10.7 its sdist `Cargo.toml` sets
  `[lints.cargo]` groups to deny, and the Termux cargo (1.100.x) rejects the
  manifest (`cargo::manual_readme`), so self-update `prepare` failed with
  `native-wheels_fail` on both Termux nodes and their bridges stayed on the
  previous generation. glibc hosts install the published wheel and were not
  affected. The cap lives in `.github/requirements/bridge-ci.in`, the lock
  pair is regenerated without `--upgrade` (only pyromark moves, back to
  0.10.6), and `test_native_lock_keeps_pyromark_below_the_cargo_lint_floor`
  fails a future lock round that crosses the floor.
- agent-cron / `ccc-headless` (#3076): a run whose work finished but whose `claude -p` process did not exit (a background task it started was still running) is no longer reported as a plain timeout. When the output captured from the killed run already holds a completed non-error result, the runner's first stderr line says so, agent-cron records the new failure class `lingering_background` instead of `timeout`, and the first line of the owner notice adds "result was complete; the process did not exit and was killed at the timeout". Status, exit code (124), retry and the consecutive-failure count are unchanged.
- `ccc-headless` now appends a short system-prompt note to runs that can use Bash (allow-listed, or `bypassPermissions`): stop or wait for background tasks before the final answer, and do not write a wait loop that matches its own command line. `CCC_HEADLESS_EXIT_NOTE=0` turns it off; read-only runs are unchanged.
- The runner's timeout line (claude, codex and crush) no longer spells the cap as `CCC_HEADLESS_TIMEOUT=<n>s`: the owner notice masked that as a credential and hid the number.
- agent-cron (#3076 follow-up): a prompt task's `lingering_background` run — the work finished and reported, only the process did not exit — no longer schedules a backoff retry. A retry repeated work that was already done (a second post); the 2026-12-08 task was safe only because it had `maxRuns: 1`. The next regular occurrence still runs, and `retryState.lastStatus` reads `not-retryable`. Unlike `auth_failed` / `cli_missing` it does not alert on the first failure: the ordinary consecutive-failure threshold applies.
- agent-cron (#3076 follow-up): a run's owner notice and its history entry now carry the time the run **finished**. Both used the tick the run was started for, so the notice of a run that took 50 minutes showed the scheduled time and read as if it had been delivered 50 minutes late, and `finishedAt` always equalled `startedAt`. The finish time is the tick plus the elapsed whole seconds (monotonic clock), so an explicit `--at` still gives deterministic stamps; `scheduledAt` and `startedAt` are unchanged.
- **New root-only approval window `ccc-sudo-window` (#3070, #2892 B2).** `scripts/ccc-sudo-window.sh`, installed as `/usr/local/sbin/ccc-sudo-window` (`root:root 0700`, never listed in the agent account's sudoers), opens full sudo for one configured account for at most 60 minutes with a recorded reason, so a node whose `NOPASSWD: ALL` was replaced by wrapper lines still has a way to do the occasional write or deploy — one the agent session cannot open by itself. The window is a fixed one-line sudoers fragment in a tmpfs directory (a reboot always closes it), the expiry timer is scheduled before the fragment is written, one window at a time with no extension, and `open`/`close`/expiry are journalled. Installing it on a node (tool, config, tmpfiles entry, one `@includedir` line) is a separate operator step (`docs/service-control.md`).
- self-update: `scripts/bridge-venv-generation.sh` now builds a generation as a **copy of the serving venv** and syncs the lock on the copy, instead of a fresh venv from the lock alone. A bridge venv also holds the Matrix extra and packages agents installed (37–63 distributions outside the 41 locked ones on the nodes checked), which a lock-only venv would have dropped — breaking the Matrix bridge on a node that runs it. The switch is now refused when the new venv lacks a distribution the serving one has, or when `pip check` reports a conflict the serving venv did not have (#3069).
- self-update / doctor: on systemd nodes a changed `bridge/requirements.lock.txt` never reached the bridge venv (units start `venv/bin/python` directly and skip `start.sh`, the only dependency sync). New `scripts/bridge-venv-generation.sh` builds the venv for the checkout's lock next to the serving one (hash-locked, `pip check`, import smoke) and switches `bridge/venv` to it as a symlink — meant as the node's `self-update.prepare-cmd`, nothing changes until an operator sets it. New doctor row `bridge deps lock` reports a venv that differs from the lock (#3069).
- fleet-alerts: the receiver stores a ccc-node spool notice in a small report layout — header line unchanged, then one item line `등급: <tier> · 시각: <KST>`, a blank line and the content; the notice's trailing timestamp line moves into the item line when it is the record's `ts`. Other texts are stored as sent, an over-limit body keeps the node's own text, and the digest skips the item line so its summaries read as before. Applies on the relay host after a `fleet-alerts-receiver` restart (#3064).
- ccc-doctor `claude host credentials`: a wiped `/login` file (both tokens empty) next to a `claude setup-token` env token is now 경고, not 수동필요. A node moved to `CLAUDE_CODE_OAUTH_TOKEN` keeps the wiped file it came from and the CLI never reads it while the variable is set, so the old verdict — "every Claude call fails" — was false and made the doctor exit nonzero; once the fleet sweep inspected Termux nodes again (#3061 D) this would have paged a DRIFT for a node that answers normally. The env token counts when the doctor's own env has the variable, or when `~/.config/ccc-node/claude-oauth.env` is a regular, non-symlink, owner-only file with a `CLAUDE_CODE_OAUTH_TOKEN=` line; only the name is matched and nothing about the value is rendered. Without such a source the wiped file is still 수동필요.
- fleet doctor sweep (#3061 D follow-up): the silent-hook-failure column is judged on nodes whose Telegram channel is retired too. The `HOOKS=` token was only read in the serving-bridge branch, and with Telegram retired fleet-wide that branch covered one node of twelve, so a hande bridge that dropped the settings chain elsewhere never became a DRIFT. A retired node now reports `DRIFT <node> hooks=warn:chain… retired=<marker>`, and liveness alone rides on the `RETIRED` line as `hooks:warn:liveness`.
- fleet watch metadata: Termux nodes are doctor-checked again. Termux's Python has `grp` but no `pwd.getpwall`, and the `AttributeError` escaped `sole_member_group`, failed the `self-update.repo` reference check and left both Termux nodes at `doctor:unverified-reference` — out of the doctor sweep, the node class of the original #3061 incident. A missing account listing is now "not a private group" (fail closed, like a missing `grp`).
- `scripts/ccc_ci_check_drift.py --repo` no longer passes `gh api --slurp`, which gh before 2.48 rejects (it was reported as an authentication/permission failure). The paginated rule pages are read back to back and joined in Python, so the check works on any gh with `--paginate` (#3050).
- **feat(nunchi): `sessions_index.py` — agent-queryable index over raw transcripts, P1 (#3039).** Adds a new derived, disposable index (`$NUNCHI_HOME/sessions.db`, `0600`) beside gotgan v1, following `docs/session-log-search.md` (#3040).
  - Contents: conversation text, every tool call, and tool results capped at head 1,536 + tail 512 chars (`CCC_SESSION_LOG_RESULT_HEAD`/`_TAIL`).
  - Turn coordinates per row: session, JSONL line, byte offset, uuid.
  - Subagent lineage: `<parent>/agent-<id>` keys, with the title taken from `.meta.json`.
  - Excluded: thinking blocks, `<system-reminder>`, `isMeta`.
  - Redaction runs before storage and on every read-back.
    - `session_redact.py` vendors the canonical `bridge/utils/redaction.py` set; the test pins pattern-for-pattern parity.
    - Name-keeping rules cover env-style and URL-userinfo secrets.
    - A `Read` of a secret-like path (`.env`, `id_*`, `*.pem`, `/proc/*/environ` …) is stored as `[SECRET_PATH_OMITTED]`.
    - Values typed through adb `input text` / CDP `insertText` become `[TYPED_INPUT]`.
  - CLI: `index`, `refresh` (runs only with `CCC_SESSION_LOG_INDEX=1`, default off), `search` (gotgan term rules + RRF, filters by kind/tool/session/time), `read` (re-reads the L2 transcript by byte offset), `list`, `status`.
  - Termux pilot-node measurement, 2026-12-07 (164 files, 546 MB): first full build 37.5 s, peak RSS 265 MB, index 109 MB, 28,405 turns; incremental refresh 0.1 s; search ~125 ms. A shape audit of every stored body found 0 raw tokens/keys.
  - No MCP, install-nunchi or cron wiring yet (P2).
- **feat(memory): `session-log` read-only MCP over the transcript index, P2 (#3039).**
  - **Server.** New stdlib server `bridge/core/session_log_server.py` with four tools on the shared `mcp_stdio` scaffolding:
    - `sessions_list`;
    - `sessions_search`, which by default excludes the caller's own session and its subagents (`CLAUDE_CODE_SESSION_ID`);
    - `sessions_read`;
    - `sessions_query`: one read-only SELECT over `sessions`/`turns`, enforced by the database (`mode=ro`, `query_only`, an authorizer that refuses other tables, ATTACH, PRAGMA, writes, recursive CTEs and file functions, and a 2 s progress-handler cap). Results are redacted again.
  - **Access policy.** `CCC_SESSION_LOG_MCP=1` plus the family policy (external profile and shared audience refused), checked on every call.
  - **Catch-up on read.** `sessions_search` first indexes unread bytes of transcripts touched in the last two days, bounded by `CCC_SESSION_LOG_CATCHUP_BYTES`/`_SEC` (8 MiB / 3 s by default) and a non-blocking lock, so the current day is searchable without an hourly sweep.
  - **Usage counters.** Body-free counters (calls, latency, hits) go to `$NUNCHI_HOME/sessions-mcp.status.json` (`0600`) for the pilot's pass lines.
  - **Bridge injection.** `family_mcp.build_family_mcp` adds the server, its four tools and one routing line only when the bridge's own environment has `CCC_SESSION_LOG_MCP=1` and the files are installed. Default off; external and shared contexts still get nothing.
- **docs(memory): design for agent-queryable raw transcripts — `session-log` MCP over a gotgan v2 index (#3039, design only).** `docs/session-log-search.md` proposes a new derived index (`$NUNCHI_HOME/sessions.db`). It covers conversation text, tool calls, and tool results capped at head 1,536 + tail 512 chars. Credentials are redacted before storage, and each row carries turn coordinates (session, JSONL line, byte offset, uuid) plus subagent lineage. Four read-only, owner-only MCP tools (`sessions_list`, `sessions_search`, `sessions_read`, `sessions_query`) read it, and stored nunchi/distill facts gain turn pointers back into the transcript. Grounded in a 2026-12-06 scan on the pilot node (530 M chars; tool-result text 20.8 M, 9.3 M when capped) and in the #2850 finding that dialectic-only verbatim search went unused. Every knob defaults to off; a two-week single-node pilot with pass lines comes first. No code change.
- **`ccc-report` output style: think in any language, conclude in Korean (#3035).** The owner asked (2026-12-04) that every node keep its internal reasoning and tool commands in whatever language it likes, while everything the owner reads — progress messages, final reports, question/approval blocks, and replies resumed by CI, merge-queue or background-task events — is Korean. The language section now says so, names the moments replies tend to slip into English (right after long tool runs, English tool output or docs, English reasoning, background-task notifications), and asks for a language check before sending. Node-owned `CLAUDE.md` is never overwritten by `seed()` (#2238), so the managed output style — installed on every node by self-update and the default `outputStyle` in `settings.base.json` — is where a fleet-wide rule lands.
- **`phone-adb.sh` / `phone-browser-mcp.sh` now run when executed directly on Termux (#3033).** A glibc-runner Claude Code session has no termux-exec `LD_PRELOAD`, so their verbatim `#!/usr/bin/env bash` shebang failed with "bad interpreter" (exit 126) and the documented `~/.claude/hooks/phone-adb.sh <host> …` call broke on every Termux node. `setup.sh` now installs both through `install_termux_exec()` — the #1950 managed-checkout-guard shebang fix, moved next to `atomic_install()` and generalised — which writes an absolute `#!$PREFIX/bin/bash` first line on Termux and installs byte-identical everywhere else.
- **`scripts/device_lease.py run`: lease, command, screen back, release in one call (#3028).** `device_lease.py --target <host> run --purpose … [--own-app PKG] -- <command>` takes the lease (busy → exit 3, the command never runs), notes the screen (`dumpsys`, read-only), runs the command on the controller while renewing the lease, then in `finally` gives the screen back and releases. The restore rule is community-scanner's `restore_keys`: a run that started on the launcher or asleep returns with the home activity (pop-up windows stay, community-scanner#18) and turns the screen off again if it was off; a front app outside `--own-app`, the launcher and the lock/idle windows means a person took the phone, so it is left alone. Screen ops run on the device host through its `adb` (`CCC_DEVICE_ADB`, `--adb-serial` / `CCC_DEVICE_ADB_SERIAL`), next to the lease file. Exit = the command's code. Motivation: a session read X on a shared phone, left Chrome in front for 80 minutes without a lease, and the next community-news run skipped X·Reddit as "phone in use" (community-scanner#19, 2026-12-03). Checked on the phone itself (`--local`): launcher → Chrome during the command → home intent → launcher, lease released.
- **The work-board result line now counts like the page (#3025).** `_summary()` in `scripts/ccc-work-board.py` classified issues without the generation time. Items that the page lists under 「표식 갱신 필요」 (a dated wait whose result was posted after `due`) were therefore counted as 날짜 대기 or 기한 지남 in the result file, the journal and the completion notice. On 2026-12-02 22:33 KST the line said `날짜 대기 81 · 기한 지남 1` while the page said 78 · 0 with 4 to refresh. The line now reuses the page's own classification (`_classified_issues`) and adds `표식 갱신 필요 N`. A test asserts that every count in the line equals the page summary table. The page itself was always right.
- Tests: the 18 `scripts/*.test.sh` suites that do not source test-stub no longer pipe into `grep -q` under `pipefail` (SIGPIPE race, #3018); each check reads its input as a here-string (`grep -q PAT <<<"$var"` / `<<<"$(cmd)"`). PASS counts unchanged per suite; the ratchet baseline drops from 30 files/110 lines to 12 files/43 lines (#3020 stage 4a).
- Tests: the 12 `claude/` and `skills/` suites that do not source test-stub no longer pipe into `grep -q` under `pipefail`; each check reads its input as a here-string. `wiki-queue.test.sh` folds an `A || B` grep pair (a scanner false positive) into one `grep -qE`. PASS counts unchanged per suite; with stage 4a this empties the ratchet baseline (#3020 stage 4b).
- **New piped `grep -q` lines in pipefail test suites now fail the static phase (#3020).** Under `set -o pipefail`, `<producer> | grep -q PAT` can fail on a match: `grep -q` exits early and the still-writing producer gets SIGPIPE (#3018). The new `scripts/pipefail-grep-q-scan.sh` counts the non-comment piped `grep -q…` lines in each git-tracked `*.test.sh` that sets pipefail. It compares the counts with `scripts/pipefail-grep-q-baseline.txt`, which starts at 61 files and 171 lines. A new file or a higher count fails. A lower count also fails until `--update-baseline` regenerates the baseline, so each migration stage is locked in, the same way as the node-name ratchet. Where `qgrep` cannot run (a heredoc stub, a `bash -c` string), a line marked `qgrep-exempt` is not counted. `validate-harness.sh` runs the scan after the node-name ratchet, and `scripts/pipefail-grep-q-scan.test.sh` covers NEW, GREW, SHRANK, the exempt marker, the comment and non-pipefail skips, the guards, and the real baseline. `CONTRIBUTING.md` documents the rule.
- **Ten more suites use `qgrep` instead of a piped `grep -q` (#3020, stage 2).** Each of these suites runs under `set -o pipefail` and already sources `claude/hooks/lib/test-stub.sh`: `post-edit-lint`, `gh-pr-flow/ci-watch`, `nunchi/judge-batch`, `nunchi/claude-audience-feed`, `lib/log-rotate`, `agent-trust-watch`, `ccc-self-update-provenance`, `nudge-hook-coverage`, `nunchi/gotgan` and `tunnel-audit`. In them, every piped `grep -q`/`-qx`/`-qF` (80 lines, 93 calls) becomes `qgrep` with the same flags. That removes the SIGPIPE race in which `grep -q` exits early and pipefail fails a matching check (#3018). The change is line-for-line, with no assertion added or removed, and shellcheck findings are identical to `main` per file.
- **Every pipefail suite that sources `test-stub.sh` now uses `qgrep` instead of a piped `grep -q` (#3020, stage 3).** The 30 remaining suites that source `claude/hooks/lib/test-stub.sh` move every piped `grep -q`/`-qE`/`-qF`/`-qx` to `qgrep` with the same flags: 60 lines, 64 calls. This removes the SIGPIPE race in which `grep -q` exits early and pipefail fails a matching check (#3018). One line in `claude/hooks/nunchi/conflict-sweep.test.sh` sits inside a heredoc judge stub, which runs as its own process without pipefail and cannot see the shell function. It keeps `grep -q` and is marked `qgrep-exempt`. The edit is line-for-line, with no assertion added or removed. `scripts/pipefail-grep-q-baseline.txt` drops from 61 files / 171 lines to 30 / 110. Only suites that do not source `test-stub.sh` remain.
- **`qgrep` is a shared test helper, and the three largest piped-`grep -q` suites use it (#3020, stage 1).** Under `set -o pipefail`, `<producer> | grep -q PAT` can fail on a match: `grep -q` exits early, and the producer still writing gets SIGPIPE (#3018). `qgrep` reads the whole input, then greps a here-string. It now lives in `claude/hooks/lib/test-stub.sh`, which 46 of the 75 affected suites already source, and `ccc-skill-autosave.test.sh` drops its local copy. `ccc-self-update.test.sh` (42 lines), `claude/hooks/nunchi/nunchi.test.sh` (33) and `install-nunchi.test.sh` (30) move every piped `grep -q`/`-qE`/`-qF`/`-qx`/`-qxF`/`-qv` to `qgrep` with the same flags. The change is a line-for-line substitution with no assertion added or removed, and all four suites pass. The remaining suites follow in later stages.
- **`ccc-skill-autosave.test.sh` no longer fails a match on SIGPIPE (#3018).** The suite runs under `set -uo pipefail` and checked output with `<producer> | grep -q PAT` in 38 places. `grep -q` exits on its first match, so a producer still writing gets SIGPIPE, and pipefail turns the match into a failure. One such false failure ("status reflects autonomy=kill", with `printf: write error: Broken pipe`) evicted an unrelated docs PR from the merge queue on 2026-12-02. A new `qgrep` helper reads the whole input before grepping a here-string, and every piped `grep -q`/`grep -qx` in the file now uses it. With a 2 MB producer, the old form failed 20 of 20 runs and `qgrep` failed none.
- **Switching a node's provider to Claude now includes carrying the web tools over (#3015).** `docs/bridge-ops.md` *Provider rollout* gains *Switching to Claude: carry the web tools over*. Codex keeps its web MCP servers in `~/.codex/config.toml`. Claude gets them only from user-scope registration (`claude/mcp-setup.sh`, manual) or from the bridge's curated web mode (`CCC_BRIDGE_WEB_MCP_MODE`). Each switch to Claude, rollback included, now checks both before the switch, puts any fix into the owner-approved plan, and requires the doctor `claude web MCP` row to be `정상` afterwards. `docs/doctor.md` documents that row (added in #3016) and points the Codex rollback text at the same step.
- **`ccc doctor` warns when a Claude node has no web MCP for `web-reader` (#3015).** Nodes whose main session moved from Codex/Piri to Claude kept their web tools in `~/.codex/config.toml` only. Neither user-scope registration (`claude/mcp-setup.sh`, a manual step) nor the bridge's curated web mode (`CCC_BRIDGE_WEB_MCP_MODE`) was set. So `web-reader` stopped without tools on five nodes, and nothing flagged it (2026-12-02). The new read-only `claude web MCP` row runs when the agent provider is `claude`. It compares the MCP servers the installed `web-reader` lists in `tools:` with the user-scope server names in `.claude.json` plus the servers the bridge's web mode injects. When any are missing, the row is `경고`, and it names each present server's source (`user`/`bridge`). Only server names and the mode name are read: launch args, `env` and `CCC_BRIDGE_FIRECRAWL_API_KEY` are never kept or shown. The doctor reads `CCC_BRIDGE_WEB_MCP_MODE` and `CCC_AGENT_PROVIDER` from a running bridge's environment, and neither is a credential.
- **`ccc doctor` reads the env file the bridge actually reads (#3015, corrects #2845).** `_bridge_env_files()` took `<BOT_DATA_DIR>/.env` as the bridge's settings file, following the running bridge's `BOT_DATA_DIR`. `Config.load` (bridge/utils/config.py) always reads `<PROJECT_ROOT>/.telegram_bot/.env` for `--path`, whatever `BOT_DATA_DIR` says. A hande or matrix unit sets `BOT_DATA_DIR=~/.ccc-hande` (or `.ccc-matrix`) only to move its data. On 2026-12-02 every fleet node ran such a unit, and the file doctor read was missing on 12 of 12 nodes, so the bridge's real env file was never consulted by the nunchi audience-scope and audience-root rows. No verdict was wrong that day, because the only node with the key in its project file also had it in the process environment. The env file is now `<PROJECT_ROOT>/.telegram_bot/.env`, and `BOT_DATA_DIR` still gives the data location. Two `ccc-doctor.test.sh` cases pin it: a live `BOT_DATA_DIR` elsewhere still reads the project file, and a `.env` under `BOT_DATA_DIR` is never read. Both fail on the previous code.
- `claude/mcp-setup.sh --web-only` registers only the web MCP servers (searxng, context7, firecrawl) missing at user scope, leaves registered entries and the family/opt-in servers untouched, reads the Firecrawl key only when firecrawl is missing, and discards the `claude mcp add` output so the key is never printed. `docs/bridge-ops.md` switch-to-Claude steps now state the fleet policy "A required, B recommended" and use this mode (#3015).
- **Self-update docs describe both bridge preflights as merged (#3015).**
  `docs/self-update.md` said the first check reads timeout settings only and
  runs when `ccc-telegram-bridge` is allowlisted; since #3110 it also holds the
  web-MCP pairing rule and runs for hande and Matrix frontends. Comments in
  `ccc-self-update.sh`, its test and `settings_load_check.py` say the same.
  No behaviour change.
- **Self-update no longer restarts a bridge into settings it will reject
  (#3015).** Before restarting, the updater runs the bridge's own settings
  load for every allowlisted `ccc-*-bridge` unit, with that unit's systemd
  environment, and rolls back when the settings are rejected. The earlier
  preflight read two timeout settings only, so a `.env` line the bridge's
  validators refuse passed it and crash-looped three frontends for 1 h 43 min
  on 2026-12-10. A unit that cannot be inspected, a missing bridge venv or a
  fault in the check does not block the update. The owner notice names the
  unit and the settings involved (names only).
  `CCC_SELF_UPDATE_BRIDGE_SETTINGS_CHECK=0` turns it off.
- **web-reader reads X, HN, Reddit and YouTube through login-free public routes (#2985).** `claude/agents/web-reader.md` and `skills/web-routing/SKILL.md` now carry the same per-site rewrite table, field-checked 2026-11-30 from a fleet VPS: X posts → `api.fxtwitter.com/status/<id>` (x.com answers 402), HN → `hn.algolia.com/api/v1/items/<id>` plus comment paging by `story_<id>`, Reddit → the Arctic Shift archive API (the Claude Code fetch tools refuse `reddit.com` outright), YouTube → oEmbed metadata only (no transcripts without a shell). Content from FxTwitter and Arctic Shift is cited as `aggregator/mirror` next to the original URL. No tool is added: `web-reader` keeps its shell-, file- and agent-free `tools:` list, and `scripts/validate-harness.sh` now fails if any non-web tool appears on it or if the two tables stop naming the same routes. rsrc itself is not installed, and login-session features (X search, live Reddit search) stay out of scope.
- **perf(hooks): `post-edit-lint.sh` exits before any exec on non-`.py` edits and uses bash builtins on the lint path (#2983).** Claude waits for this hook on every Edit/Write; it stays synchronous because its findings must arrive in the same turn.
  - A payload without `.py"` exits right after reading stdin, before `jq`.
  - stdin is read with `read -d ''` instead of `cat`. The hook dir comes from `BASH_SOURCE` and file parents from `${path%/*}` instead of `dirname`.
  - The `[tool.ruff` pyproject scan is a bash read loop instead of `grep`. The log timestamp uses `printf '%(…)T'`. The findings filter is skipped when ruff printed nothing.
  - Execs per call (VPS `strace`, clean file): non-`.py` Edit 4 → 1; `.py` outside a repo 6 → 3; in-repo `.py` with ruff 13 → 5 (`bash`, `jq`, `git`, `timeout`, `ruff`).
  - Old and new hooks gave identical stdout, exit code and log line (minus the timestamp) over 17 scenarios with real ruff, including nested and CRLF pyproject configs, a commented `[tool.ruff]`, findings with edited-line filtering, syntax errors, the py_compile fallback, the byte cap and the off switch.
  - Hook alone, median ms (throwaway HOME; phone = 3 runs × 15 calls):

    | | gongyung Termux before | after | bangtong VPS before | after |
    |---|---|---|---|---|
    | non-`.py` Edit | 110–118 | 24–25 | 16.7 | 3.7 |
    | `.py` outside a repo | 166–171 | 78–86 | 24.0 | 15.5 |
    | in-repo `.py` (ruff runs; ruff alone ~45 / 13) | 355–384 | 168–174 | 51–57 | 33–35 |

  - Waited wall of an in-repo `.py` Edit (the 3 sync hooks in parallel): Termux 303–362 → 143–151 ms, VPS 52.9 → 33.7 ms. A non-`.py` Edit is now bounded by `tool-streak.sh`.
- **perf(hooks): record-only PostToolUse hooks run async; `tool-streak.sh` forks less (#2979).** On the phone, a Bash call's waited hook wall drops by about half.
  - **Async:** `audit.sh` and `skill-usage-log.sh` are registered with Claude Code's `"async": true` in both `enforcement-overlay.json` and the plugin `hooks.json`.
    - Both print nothing, so Claude no longer waits for them. On a Read call, `skill-usage-log.sh` was the only hook.
    - Hooks that emit context stay synchronous: `tool-streak.sh`, `agent-trust-watch.sh` and `post-edit-lint.sh`. An async hook's context would arrive a turn late.
    - New `hook-async-policy.test.sh` pins the async set, checks the two files agree, and checks both async hooks print nothing on any driven path.
    - Async caveats: a record can land a moment after the call returns. The opt-in `evidence-gate.sh` Stop hook reads the log seconds later. A `claude -p` run that exits immediately may drop its last audit row.
  - **`tool-streak.sh`:** a steady call goes from 5 to 3 execs (`bash`, `jq`, `sha256sum`).
    - `chmod 700` runs only on the directory it creates. `umask 077` already makes it 0700.
    - The state file is written in place instead of tmp + `mv`. A symlink at the state path is never followed. A torn read during a concurrent write resets the count, so the worst case is one missed warning.
    - The warning JSON is assembled in bash with the former `jq -n` layout, byte for byte.
    - Old and new hooks produced identical stdout, state files and directory mode over a 16-step scenario.
    - `tool-streak.test.sh`: the #2960 prune check asserted that a bogus `CCC_TOOL_STREAK_PRUNE_EVERY` left the stale file. A bogus value falls back to the 1-in-16 sample, so the check failed about one run in 16 (9 of 64 local runs, and this PR's first CI run). The check now asserts fail-open only, and the exec check pins the prune off (0 of 128 runs failed).
  - **Dispatcher (#2979 proposal) not pursued:** Claude Code runs matching hooks in parallel, so the wall is the slowest hook. Folding the hooks into one process would serialize the remaining coreutils execs (22–36 ms each on Termux), which costs more than it saves.
  - Waited wall per Bash call (throwaway HOME, varied commands):

    | | before (main `ff394f87`) | after |
    |---|---|---|
    | bangtong VPS | 37 ms | 20 ms |
    | gongyung Termux, 3 runs × 15 calls | 176–181 ms | 83–102 ms |
- Approval (#2974, #2137): the delegated-approval shadow recorder now records a stricter **candidate tier** (`v1c1`) next to the matrix v0 tier on every ask and approval row, and `summary` reports where the two part (`candidate.vs_v0`). Under the candidate, agent instruction text (`SKILL.md`, `CLAUDE.md`, …) is L2 instead of L1, an unlisted path is L3 instead of L2, runtime / CI / installer / approval-machinery paths are L3, a rename counts its old path, an all-L1 PR has a size limit, and a non-fleet author or a cross-repository PR is L3; the v0 self-approval, promotion-branch and Q2 anti-split rules apply unchanged, so the candidate is never lower than v0. New read-only `delegated_approval_shadow.py tier --repo … --pr …` prints both tiers. The standalone judge added in #2978 (`scripts/ccc-merge-tier.py`, its rules file, test and doc) overlapped the recorder and is removed; v0 fields, the row schema and existing metrics are unchanged. Record-only as before — nothing merges on a tier.
- Agent questions: a required question with no fixed options (a value, state or screen result only the owner knows) goes on its own line as `**[직접 답변]** <question>` (`**[Direct answer]**` in English). Hande draws that line bold + underlined (family-messenger#913); it never uses the `[답변 필요]` header, so it can never become a choice card. The `ccc-report` output style and the CLAUDE/USER templates say how to write it (#2971).
- **`tools-cheatsheet.md` 템플릿: 은퇴한 Telegram 절을 한데 브리지 절로, 머지 큐 레포 안내 추가 (#2965).** 「Telegram bridge」 절(`start.sh --status`, `$HOME/.telegram_bot/restart_bridge.sh`)은 Telegram 은퇴(2026-10-16) 뒤 쓸 수 없는 안내였습니다. 이를 `ccc-hande-bridge.service` 상태·`bridge-idle-gate.py` 유휴 판정·재시작 승인 게이트(`bridge-detached-self-restart`)로 바꿨습니다. GitHub 절에는 머지 큐 레포가 `gh pr merge --delete-branch`를 거부하고 auto-merge도 꺼져 있다는 점을 적고, GraphQL `enqueuePullRequest`(`expectedHeadOid` 고정) → MERGED 뒤 브랜치 삭제 순서를 넣었습니다. `setup.sh` `seed()`는 이미 있는 노드 파일을 덮어쓰지 않으므로, 이 변경은 새로 시드되는 노드에만 적용됩니다.
- **perf(hooks): `agent-trust-watch.sh` PostToolUse fast path forks once instead of nine times (#2960).** After #2972 this hook bounded the phone's per-tool-call wall. Python already ran only when a config mtime moved; the remaining cost was shell process spawns.
  - Steady state (no config change): 9 → 2 execs (`bash` + one `stat`), 16 → 2 clones.
    - `$HERE` from `BASH_SOURCE` instead of `cd "$(dirname "$0")" && pwd`.
    - stdin is read only on SessionStart; PostToolUse never used the payload.
    - `mkdir -p` runs only when the state dir is missing.
    - One `stat -c '%n:%Y'` over the four config files replaces four `stat` calls in subshells; the previous signature is read with `read -d ''` instead of `cat`.
  - The stored `mtimes` text is byte-identical to before (`path:mtime` / `path:-`, list order), so an upgraded node takes no spurious python run. Old and new hooks produced identical stdout, `mtimes` and `fingerprint.json` over an 11-step scenario (files appearing, `ANTHROPIC_BASE_URL` and MCP injection, Codex config, a middle file removed, SessionStart).
  - New tests pin the signature format (including a missing middle file), that a steady call starts no python and needs no stdin, and that a moved mtime still reaches python.
  - Measured with a throwaway HOME, steady-state PostToolUse:

    | | before | after |
    |---|---|---|
    | bangtong VPS | 31.4 ms | 8.7 ms |
    | gongyung (Termux), 3 runs × 40 calls | 223–240 ms | 47.5–51.8 ms |
- **perf(hooks): the PostToolUse(Skill) curator bump no longer holds the skill call (#2960).** `curator-bump.sh` promised "never block/delay a foreground skill invocation", but a PostToolUse hook is synchronous and the python bump held every Skill call for ~240 ms on a 4-vCPU VPS; the bump itself takes ~6 ms. The rest was interpreter start, recompiling `curator.py` on every call (a `__main__` script never uses `__pycache__`), and importing PyYAML through `ccc_skill_frontmatter`, which the bump never calls. Now the hook reads its payload and returns (~35 ms); the bump runs in a detached job with stdio on `/dev/null`, bounded by `timeout 10`, and writes the same `degraded.log` lines. `curator_run.py` imports `curator.py` from cached bytecode, and `ownership.py` loads `ccc_skill_frontmatter` on first use. Because back-to-back skill calls now overlap their bumps, `curator.py bump --lock-wait SECONDS` (0–5, default 0 = give up at once, as before) retries a busy lock; the hook passes 2 s. Without it, 5 of 20 rapid calls were lost to `bump_lock_busy`. Measured in a sandbox copy of a real node's hooks, skills and curator state: hook 229–263 ms → 33–43 ms, Skill-call wall 224–267 ms → 61–73 ms, `bump` alone 208–246 ms → 125–139 ms, with identical recorded use counts and degraded lines.
- **perf(hooks): `audit.sh` and `tool-streak.sh` fork less on every mutating tool call (#2960).** Both hooks already parsed their payload with a single jq; the rest of their cost was process spawns, which on Termux cost 10–30 ms each.
  - `audit.sh` (11 → 6 processes):
    - `$HERE` from `BASH_SOURCE`, and stdin through `read -d ''` instead of `cat`.
    - The UTC timestamp comes from bash `printf '%(...)T'`, falling back to `date` on a bash without it.
    - The record is assembled in bash instead of a second `jq -nc`. Every field is closed-form (an allowlisted tool, a hex ref, an enum, booleans, a fixed timestamp) and guarded, and the output is byte-identical.
  - `tool-streak.sh` (12 → 5 processes, plus a sampled prune):
    - Both digests come from one `sha256sum` run, cut with bash substrings.
    - `mkdir` runs only when the state dir is missing.
    - The stale-state `find` runs on about one call in `CCC_TOOL_STREAK_PRUNE_EVERY` (default 16; 1 = every call).
  - `lib/lifecycle-common.sh` `ccc_lifecycle_append_line` takes the directory without a `dirname` fork. Its permission and symlink checks are unchanged.
  - Old and new hooks produced byte-identical audit records (ts masked), streak state and warnings over a 14-payload sequence.
  - Measured on a sandbox copy of each node's installed hooks:

    | | `audit.sh` | `tool-streak.sh` | 4-hook Bash/Edit wall |
    |---|---|---|---|
    | bangtong VPS | 44 → 29–31 ms | 34–35 → 22–26 ms | 60–65 → 41–45 ms |
    | gongyung (Termux) | 324–348 → 186–195 ms | 258–269 → 135–146 ms | 252–259 → 215–221 ms |

    On the phone the wall is now bounded by `agent-trust-watch.sh`.
- **perf(hooks): `skill-router.sh` imports the router from cached bytecode (#2960).** The UserPromptSubmit hook ran `python3 lib/skill_router.py`, and a file run as `__main__` never uses `__pycache__`, so the ~1,200-line module was recompiled on every prompt (22–28 ms). The routing itself takes 14–16 ms. Unlike the curator bump (#2964) this hook cannot be detached, because its output belongs to that prompt. The new `lib/skill_router_run.py` imports the module and keeps its fail-open guard (any error, including a failed import, exits 0 with no output). A tree without the launcher still runs the module. Measured in a sandbox copy of a real node's hooks, skills and router index (same router code on both sides): 104–137 ms → 81–99 ms per prompt, identical output.
- Work board briefs (#2955): `scripts/board-brief-run.sh --node N --org ORG` is the unattended daily pass over a node's brief — no model call when there is nothing to do, otherwise one headless Claude run guarded by a PreToolUse allow-list (`claude/hooks/lib/brief_allowlist.py`) that is loaded for that run only via the new `CCC_HEADLESS_SETTINGS` → `claude --settings`. The run may only use `gh issue view|list|comment|close`, `gh pr view|list|checks` (the fleet organisation, by number, listed options) and the status/brief helpers, one plain command at a time; everything else is denied by the hook rather than by the brief's wording. The wrapper refuses to run unguarded (exit 4) and flags a run where the hook never fired (exit 3).
- Work board brief run (#2955): the daily run is isolated from the node — no user/project/local settings (`CCC_HEADLESS_SETTING_SOURCES=""` → `--setting-sources ""`), no MCP servers (`CCC_HEADLESS_STRICT_MCP=1` → `--strict-mcp-config`), and an empty working folder — so only the allow-list hook applies. Measured on a real run: first-call context 42.7k → 19.2k tokens, the same three-command test 0.75 → 0.34 USD, the hook still denying and allowing as before. The hook now keeps a body-free decision log (`<state>/board-brief/guard-YYYYMM.jsonl`) and names an environment-assignment prefix instead of echoing it. `claude/headless.sh` gains the two pass-through variables.
- docs/work-board.md (#2955): the `board-brief-daily` registration example now works as written — `--argv` once per command word, the required `--prompt` description, and `bash` named as the interpreter. The earlier example was rejected by `agent-cron.sh add` (`unknown flag: --node`).
- Work board (#2955 stage 2): `--briefs-page pages/current/work-briefs.md` (on `publish`/`run` and `install-work-board-timer.sh`; off by default) publishes every node's brief on one Wiki page — a `## <node>` section each, the rule block once — in the same Wiki PR as the board, only when the work list changed. `ccc-work-board.py my-brief --node N` prints just that node's section and the rules (via `wiki-agent load`, or `--file`). docs/work-board.md carries the agent-cron task a node registers to read it daily.
- Work board (#2955 stage 1): `ccc-work-board.py briefs --snapshot S --out-dir D [--nodes a,b]` writes one work list per node from a snapshot — its node's-turn issues, dated waits now due, markers needing a refresh, overdue waits, the waits it left for the owner, its schedules that name a closed issue and its past scheduled jobs that failed or left no trace — followed by a fixed rule block (the brief is not an approval). Read-only; numbers, titles and marker fields only. Publishing and node-side pickup are a later stage.
- **Termux DNS health watch (#2937).** New opt-in `scripts/termux-dns-health-watch.sh` (installer `scripts/install-termux-dns-health-watch-cron.sh`, marker `# ccc-node:dns-health-watch`, default `2-59/5 * * * *`) detects the Android system resolver failing while a raw UDP query to a public resolver works — the 2026-11-28 incident where the Tailscale Android app's in-VPN DNS (`100.100.100.100`) stalled after a network blip and every app's name lookup failed for ~5 hours (reconnecting Wi-Fi did not help; toggling the Tailscale connection did; upstream tailscale/tailscale#22273). After `CCC_DNS_WATCH_THRESHOLD` (default 2) consecutive broken runs it pushes one `dns-health` `notice` record to the push spool, and one on recovery; a fully offline node is only logged. Detect + alert only — it never reconnects the VPN. State and per-run log live under `CCC_STATE_DIR` (`dns-health-watch.json`, `dns-health-watch.log`); exit codes 0 ok / 1 broken / 3 offline. Registered in the doctor cron-marker registry and the shared gen-stamp lib.
- **self-update(Termux): 복구 재시작이 이미 실패한 같은 판을 다음 틱에 다시 띄우지 않음 (#2935 C).** serving 포인터(`~/.ccc-node/bridge-current`, `CCC_SELF_UPDATE_SERVING_POINTER`로 변경 가능)가 있는 노드에서 up-to-date 틱의 복구 재시작이 실패하면 `~/.claude/state/self-update.recovery-failed`에 `sha=<설치 SHA> pointer=<대상 판>`을 남깁니다. 다음 틱에도 런타임이 다운이고 SHA·포인터 대상이 같으면, 재시작 명령이 이미 #2935 B의 포인터 되돌림까지 시도했으므로 다시 재시작하지 않고 `runtime-down`(`skipped:"same-generation-failed"`)으로 기록·알림하며 종료 코드 7을 냅니다. 건강한 틱·검증된 활성화는 기록을 지우고, 새 SHA나 포인터 이동은 기록과 맞지 않아 한 번 더 시도합니다. 파일을 지우면 수동으로 한 번 더 시도할 수 있습니다. 포인터가 없는 노드(VPS)는 #971 동작 그대로입니다. 또 실패 요약이 B 결과(`pointer-rollback-ok|failed|skipped`)를 구분해 적어, 성공한 되돌림이 「복구 실패(pointer-rollback-ok)」로 보이거나 `PID null`이 찍히던 문구를 고쳤습니다.
- **Termux `termux-restart-frontends.sh`: 서빙 중인 프런트엔드가 하나도 없으면 포인터를 직전 판으로 1회 자동 되돌림 (#2935 B).** 따라가는 프런트엔드(Matrix·한데)가 모두 생존 검증에 실패하고(exit 3) 다른 프런트엔드도 서빙하지 않으면(Telegram 은퇴 또는 죽음, 새 판에서 검증된 프런트엔드 없음), 가장 최근 `bridge-current.prev-*`의 판으로 포인터를 되돌린 뒤 한 번 더 재시작하고 같은 규칙으로 판정합니다. 기록은 `bridge-current.autorollback-<ts>`(failed/restored)에 남기고, 되돌린 포인터는 다시 되돌리지 않으며, 직전 판도 실패하면 그대로 둡니다. 로그에 `recovery=pointer-rollback-ok|failed|skipped`, 표준 출력에 self-update용 `ccc-restart-outcome:` 한 줄을 남기고 종료 코드는 그대로 3입니다. Telegram이 살아 있으면 지금처럼 운영자 판단이고, `CCC_TERMUX_POINTER_ROLLBACK=0`으로 끌 수 있으며, `--dry-run`에 `pointer_rollback=<판|none>`이 보입니다. 2026-11-27 Termux 노드 두 대의 5h20m 중단(한데 전용 노드가 시작 중 죽는 판에 남음)이 대상입니다.
- **`scripts/device_lease.py`: screen lease for a shared phone (#2927).** Before changing a shared device's screen (tap, swipe, key, `am start`, CDP click), a node takes a lease kept on the device itself (`~/.ccc-node/device-lease.json`: node, session, purpose, expiry, default 15 min, max 2 h) with `device_lease.py --target <host> acquire --purpose …`, and releases it when done. Another node's live lease returns exit 3 with the holder (`--wait N` polls); an expired lease counts as free; only the holder may renew or release; a torn lease file fails closed (exit 5) instead of reading as free. `--target` runs the same file on the device over ssh (`python3 -`, every word shell-quoted), so adb-TCP users who leave no ssh trace still see and name themselves in the same record. Read-only capture needs no lease. Motivation: two Play release steps on daegyo were interrupted by another node's adb input (2026-11-26, 11-27). Checked on Termux (gongyung, temporary path): acquire 0 → other node 3 → release 0.
- **Work board: status markers name the next step in Korean (#2914).** The owner reads the board in Korean, so the `next` field of a `status:v1` marker is now documented as Korean text in `docs/work-board.md`, the helper's usage text, the board's "how to leave a marker" section and the `gh-pr-flow` / `bridge-safe-detached-run` skills, with Korean examples. The marker format and validation are unchanged.
- Work board schedules (#2914): past scheduled jobs are split by what their log ends with — finished (`EXIT=0`, only missing an ack; counted per node), failed (`EXIT=<n>`) and no trace (no log or no marker, typically a transient timer lost to a reboot). Only failed and no-trace jobs are listed. The node collector reads the `EXIT=` marker only (last 400 bytes of the log, nothing else kept) and reports durable schedules (#2827 A) as persistent.
- Work board (#2914 stage 3): `scripts/ccc-node-schedules.py` lists a node's scheduled checks read-only (detached jobs, systemd timers, crontab schedule + script name + trailing comment, agent-cron id/schedule — never command lines, environment or prompts). The hub pipes it to each node over SSH (`ccc-work-board.py schedules`, or `run --schedule-nodes a,b,c --self-node <hub>`), and the page gains a "예약 점검" section: per-node counts including transient timers and unacknowledged past jobs, schedules naming open or recently closed issues, dated waits no node schedule names. Off unless `--schedule-nodes` is given; `install-work-board-timer.sh` takes `--schedule-nodes` / `--self-node`.
- **Work board lists the issues closed in the last 7 days (#2914).** A new section, newest first, carries repository, number, title and closing date only (titles of issues opened outside the fleet are left out, as for open issues; issues in archived repositories are dropped). The summary's "closed in 7 days" count is now the length of that list. Snapshots written before the change still render, without the section.
- Work board (#2914): three more sections so finished or never-ending issues stop piling up under "unclassified" or "waiting for a date" — **marker needs refreshing** (a dated wait whose due time passed and whose issue got a fleet comment after it, newer than the marker: the scheduled result is in but the marker was not moved), **standing** (issues labelled `board:standing`, such as auto-updated reports, when they carry no marker) and **opened outside** (issues by outside authors with no fleet marker, by number only). The per-repository "marked" count now counts marker-bearing sections only.
- **Fleet work board: open issues and PRs, sorted by whose turn it is, rebuilt as one Wiki page every day (#2914).** `scripts/ccc-work-board.py` reads every non-archived repository of the organisation over the GitHub API (read-only), renders `pages/current/work-board.md` and submits it through `wiki-agent write-path`/`pr` — only when something besides the generation time changed. Issues are sorted by the newest `status:v1` marker on them (`waiting=owner|node|date|external`, optional `node`, `due`, one-line `next`); `scripts/ccc_issue_status.py set` posts one, and `gh-pr-flow` / `bridge-safe-detached-run` now say when to. The page carries titles, numbers, labels, dates and marker fields only — no comment bodies; issues opened outside the fleet appear by number only. `scripts/install-work-board-timer.sh` installs the daily 05:30 KST timer on the hub (dry-run by default). Details: `docs/work-board.md`.
- **nunchi conflict-sweep: the flag goes on the stale side, and the report proposes the fold (#2910 A).** On the one node running the sweep, a hand review of 10 flags found every flagged (newer) fact correct and every partner (older) fact stale, so the queue held facts with nothing to fix while the stale ones stayed open. Pairs the unchanged conflict call finds now get one more call that names the stale side (`old`/`new`/`unclear`); asking for it inside the conflict call cost recall on the STALE fixture (mean 28.3/40 → 24–26/40), the separate call keeps it (29.8/40) and labels 94% of found pairs `old`. `stale=old` flags the older fact; `new`/`unclear` and every older ledger row keep the newer-side flag. The `conflict_sweep` ledger gains a `stale` column (added in place), `review` shows `[conflict-sweep stale → #new: nunchi.py merge old --into new]`, judge-batch keeps such a flag while the newer fact is open and lists the `merge` commands under `## conflict-sweep stale-old`. The unattended path still only flags; folding stays the owner's command.
- **nunchi: `merge-proposals` folds the judge report's duplicate proposals in one pass (#2910).**
  judge-batch holds a flagged fact with a near-identical open sibling out of
  the judge and writes `nunchi.py merge <dup> --into <survivor>` into the review
  report for the owner. The report shows ten lines and every fold was a
  separate command. On 2026-11-26 the fleet review queue held 277 items; 110
  were these proposals, 58 on one node, and the hourly judge had nothing
  eligible on any of the twelve nodes.
  `nunchi.py merge-proposals` is a dry run by default. It takes the pairs and
  their direction from judge-batch's `fetch_queue` (the code that writes the
  report) and adds one guard: a duplicate that outranks its survivor is held
  back and listed. `--apply` takes the judge lock, backs the store up, and
  folds every pair in one transaction with the same write as `merge` — the
  duplicate is closed, both rows get the evidence marker, no text changes and
  nothing is deleted. Rows that are no longer both open are skipped and
  counted. Review flags are not written: a flagged duplicate leaves the queue
  by closing and a flagged survivor is cleared by the next judge-batch run.
  One body-free audit row records the ids. `--limit N`, `--sample N` and
  `--json` shape the run; a second run is a no-op.
  `merge` now shares its row writes with the new command (`_merge_rows`), with
  the same messages and exit codes as before. `curation-authority.test.sh`
  fails if either path writes anything but the two merge writes.
- **wiki-record: the operating-log procedure lives in one place.** A separately generated fleet skill for operating-log entries was matched by the prompt router more than a thousand times in three weeks and never opened, while agents followed `wiki-record` or did the steps by hand; its placement rule and its pre-PR check no longer matched the Wiki log layout. `wiki-record` (and the Codex `ccc-wiki-record`) gain the two things that skill had and this one lacked — a verify-after-merge step and an "Exposed credentials" rule (never rotate or revoke on your own judgement; report by location and ask the owner) — and now say that `wiki-agent pr` runs the secret, conflict-marker and digest checks itself. The generated skill is retired separately (#2907).
- **nunchi:** retire the ten-minute `jev-review.py` cron line (#2905). New
  `scripts/retire-nunchi-jev-review-cron.sh` comments the hand-installed line
  out behind a dated marker (dry-run by default, private crontab backup,
  `--restore --apply` rollback, `--status`), leaving `jev-review.db` and the log
  as evidence. A fleet measurement found about 9,300 runs per node and three
  Jev attempts in total. `docs/memory-pipeline-repair.md` now says not to
  install the schedule.
- **Relative-mode descriptions of system behaviour, interval units and other people's habits are demoted to low confidence (#2901).** The 2026-11-25 relative list had six high findings; two were real and are now booked, the other four were not timed tests and re-notified every three days. Three new reason codes cover them. `system-behaviour`: a conditional earlier in the same sentence, then an alert/state noun and a plain present verb after the term (ccc-node#2137 "…남기지 않으면 summary에는 24시간 뒤 `expired`로만 나옵니다", iphone-agent-cast#179 "`null`이 아니면 …, 48시간 뒤 「기록 끊김」(R3) 알림이 한 번 간다"). `interval-unit`: an interval noun before the term and `단위` after it (nclex#974 "최근 글 간격 며칠 단위"). `generic-practice`: an attributive term after a plural subject in a sentence ending in the habitual progressive (ccc-node#2827 "에이전트들이 며칠~몇 주 뒤의 관측·알림을 이 명령으로 걸고 있다") — the one wording shape judged even when the paragraph names an observation, because the observation is what is being described. A judging word in the term's sentence keeps it high ("문제가 없으면 24시간 뒤 알림을 확인한다", "조건이 맞으면 24시간 뒤 승격됩니다", "점검 주기 며칠 단위로 재확인한다"), and so do a condition that sits in the previous sentence, a booking beside a described habit, and every earlier control (#2544, #2635, #2817).
- **Weekly fleet span summary on a Family Wiki page (#2899).** `scripts/spans-weekly.py` folds the hub's daily span-view records (`<state>/spans-view/data/<day>/<node>.json`, `_status.json`) for the previous Monday–Sunday (KST) into one Markdown section — per-node table (days collected n/7, turns, tool calls, tool error rate, cost USD, largest daily cost-ledger difference, a2a ok/failed when any node reported it), a fleet total, the five tools with the most errors, "big changes" against the week before (tool error rate +2 %p, or turns per collected day ≤0.5× / ≥2× — provisional, `--error-rate-pp` / `--turns-low` / `--turns-high` or `CCC_SPANS_WEEKLY_*`) and the days not collected with their reason codes. A week with no collected day is one 「수집 없음」 line. It opens no connection to any node and writes numbers and identifier-shaped tool names only (anything else in a name becomes `?`). The section goes to `pages/services/span-rollup.md` through `wiki-agent write-path` → edit → `wiki-agent pr`: each section carries `<!-- span-weekly:YYYY-Www -->` and a week already on the page or in its yearly archive is never written again; the page keeps the newest 12 weeks with a digest line for the newest one at the top, older weeks move to `span-rollup-archive-<year>.md`; `--catch-up 1` (default) re-adds a week whose PR failed on the next run. `--dry-run` prints the Markdown only. `scripts/install-spans-weekly-timer.sh` prints (dry-run) or installs (`--apply`) a Monday 05:00 Asia/Seoul timer on the hub. The nightly rollup's `metrics/span-rollup` wiki-candidate now suggests `pages/services/span-rollup.md` instead of `pages/fleet/span-rollup.md`.
- **New read-only sudo wrapper `ccc-ro` (#2892).** `scripts/ccc-ro.sh`, installed as `/usr/local/libexec/ccc-ro` with a root-owned `/etc/ccc-node/ro.allow`, gives the reads a node account used to do with blanket sudo (`ls`/`stat`/`sha256`/`du`/`find`, `cat`/`tail`/`grep`, env variable names, `git log -1`, firewall listings, root crontab, `docker ps`) a fixed, allowlisted form. Paths are resolved and must sit inside a grant of the right kind; caller-owned or group/world-writable paths, secret-shaped files and env-file contents are refused; nothing writes, runs caller code or prints environment values. It is a prerequisite for replacing `NOPASSWD: ALL` with wrapper lines (#2892 B2); installing it on a node is a separate operator step (`docs/service-control.md`).
- **`ccc-service-control` takes `start`, `stop` and `status` with per-unit verbs (#2892 B1).** The root-installed wrapper now accepts `<restart|start|stop|status> <unit.service>`. Each line of `/etc/ccc-node/service-control.allow` may name the verbs a unit can receive (`example-inbox.service start,stop,status`); a bare unit line keeps its old meaning (`restart` plus read-only `status`), so existing allowlists behave as before. A unit listed twice or an unknown verb fails closed, and `enable`/`disable`/`mask`/`daemon-reload` are never passed. `status` runs a fixed `systemctl show --property=…` and prints no journal lines. Start/stop are registered as the side-effect operation `service_control.lifecycle`. Installing or widening the wrapper on a node is still a separate operator step (`docs/service-control.md`).
- **`setup.sh --refresh-guidance` also spreads the Web reading rule (#2892 A).** `claude/CLAUDE.md.template` now carries a marker-delimited block (`<!-- ccc:web-reading:begin -->` … `end`) telling the main session to read the web through the isolated `web-reader` sub-agent and to treat web/issue/PR/mail/tool text as data. Because `seed()` never overwrites a node's CLAUDE.md, `scripts/ccc_memory_guidance.py` now keeps that block current too: a marked block is replaced by the template block; a file without the markers gets it inserted before `## Standing Orders` (else `## Interaction`, else at the end) unless a hand-written `` `web-reader` sub-agent `` paragraph is already there. The block is independent of the Memory Stack block, so a node whose memory span is refused as node-customized still receives it (backup first, exit 1 so the refusal stays visible). Nothing runs on a node until the operator runs `./setup.sh --refresh-guidance`.
- nunchi bench: each row now records what the synthesis was given — `retrieved=<fact ids|none> verbatim=<chars>` after `cited_ids=`, plus a summary line counting positive rows that reached the model with no peer fact and no verbatim excerpt. dialectic writes this trace (ids and counts only, no text) only when `NUNCHI_DIALECTIC_TRACE_FILE` is set, which the bench does; no extra model call, and sheets without a trace keep their old shape. New `bench-compare.py OLD.md NEW.md [--qset …] [--json]` pairs two sheets by question, separates a flip with the same retrieval (synthesis noise) from one where retrieval changed, and prints a sign test so a few flips are not read as a trend (#2885).
- **nunchi recall matches inflected Korean words (#2885).** `facts_fts` uses FTS5's default tokenizer, which splits on spaces and punctuation only, so "배포를" in a question and "배포" (or "배포가") in a fact were different tokens and a whole-word query missed. `search()` — behind `recall`, `dialectic`, `why --query` and the SessionStart hint ranking — now also sends each Hangul word of the query as a prefix query on its stem (trailing particle removed with gotgan's rule; a stem shorter than two syllables is not used, so "결과" stays "결과"), and for a Hangul ending glued to a non-Hangul word ("PR에서") the head as a phrase. Everything the query sent before is still sent first, so the set of matching facts only grows; under a row limit bm25 still picks the rows, so a previously returned row can be displaced by a newly matching one. No index or stored data changes. Measured on one node's fact store (59 questions written from stored facts, read-only copy), on the `recall` path: keyword questions with the target among the 12 returned rows 0.88 -> 1.00 (MRR 0.47 -> 0.51), natural-language questions 0.93 -> 0.97 (MRR 0.52 -> 0.60); no target returned before dropped out. `NUNCHI_QUERY_PREFIX=0` restores the old query. `claude/hooks/nunchi/query-prefix.test.sh` pins the behaviour on a synthetic fixture.
- **nunchi recall weighs recency by kind (#2885).** The state-aware re-rank behind `recall`, `dialectic` and `why --query` added the same recency term to every row, which pushed the fact that matched the query best out of rank 1 whenever newer, weaker matches surrounded it. An open row of a static kind (`preference`, `decision`, `constraint`, `procedure`) now gets a tenth of that term; state-like and legacy/unknown kinds and closed rows of any kind keep all of it, so newer state still beats stale state and a superseded decision still sinks below its replacement. Measured on a read-only copy of one node's fact store (59 questions written from stored facts, 12 rows): rank-1 hits 0.32 -> 0.36 for keyword and 0.37 -> 0.44 for natural-language questions (MRR 0.512 -> 0.531 and 0.587 -> 0.616); in each set 5 targets moved up, 8 moved down by one or two places, none was lost. STALE bench unchanged. `NUNCHI_RECENCY_BY_KIND=0` restores the previous ordering exactly. `claude/hooks/nunchi/recency-by-kind.test.sh` pins the behaviour on a synthetic fixture.
- **nunchi no longer stores meta-records as facts (#2885).** Distillation sometimes stored the agent's own retrieval as a fact ("X는 제공된 근거에서 확인되지 않았다", "'기록 없음'으로 답변했다", "could not be verified in the provided context"); such rows describe what one session's context lacked and later surface in recall as if they were answers. `ingest()`, the write path of every feed, now drops a row when every sentence of it reports a negative finding that points at the retrieval context (or an answer of "no record"), with no clause joined before it and only a hedge after it; a row with a real finding next to the hedge is kept, as is a bare "not confirmed" with no context reference, and `constraint`/`preference`/`decision`/`procedure`/`correction` rows are never dropped. The summary line gains `skipped_meta_records=`. Rows already stored are not touched. On a read-only copy of one node's fact store it matches 23 of 1,905 open facts (1.2%); a hand check of 20 random matches found no row with a real finding. `NUNCHI_SKIP_META_RECORDS=0` stores them as before. `claude/hooks/nunchi/meta-records.test.sh` pins the behaviour on a synthetic fixture.
- **SessionStart memory injection is bounded in characters, not only bytes (#2884).** Claude Code caps each hook output string at 10,000 characters and replaces a longer one with a file path and a ~2,000-character preview, so a block inside its byte budget could reach the session as its first fifth: 12,000 bytes is about 9,600 characters of mostly-Hangul memory but 12,000 of ASCII. Measured on the fleet, three nodes lost the block on every one of their last six sessions and two more on some. `load-memory.sh` now caps its output at `CCC_MEMORY_MAX_CHARS` (default 9500, 0 = off) next to `CCC_MEMORY_MAX_BYTES`; the cut falls on the tail, which is the lowest-priority block (the Wiki prefetch), and undecodable bytes are counted as the replacement characters they become. `nunchi/sessionstart.sh` passes `--max-chars` (`CCC_NUNCHI_INJECT_MAX_CHARS`, default 9500, 0 = off) to `nunchi.py assemble`: a block already inside the ceiling is printed unchanged; one that is over keeps 20% of the ceiling for facts (or what they need, if less), gives constraints the rest — still first — and counts the rows that do not fit in the existing `N건 생략` tail, which now names the bound that left them out. A constraint larger than the whole ceiling is left out and counted; no line is cut before the injection scanner runs. Characters are counted in UTF-16 code units, the cap's own unit. `scan-injection.sh` takes an optional third argument that re-applies a character cap after redaction, and `memory_render.py limit-bytes` an optional second one. Without `memory_render.py` the loader used to empty a block over the byte cap; it now keeps it, cut to the cap. The Codex/Piri materializer keeps the loader output it had (it sets the ceiling to 0; that path writes a file and is not a hook).
- **feat(skills): listing policy keep-used tier — a skill with Skill-tool use keeps its description (#2883).**
  A skill that was really used became `name-only` as soon as its last use
  left the 30-day recent window, and a name-only skill can lose to a similarly
  named one (measured on one node's 374-skill listing: 3 of 18 routing items
  picked another skill on every attempt with the right skill name-only, and
  all 3 passed with its description listed; 22 control items were unchanged).
  A new tier, **off by default**, also describes skills with a recorded
  **Skill-tool** use in the last `N` days or at any time (`all`): after the
  recent tier and before fill, most recent use first (then use count, then
  name), while the estimate stays within the full budget; the first one that
  does not fit ends the tier (`skill-used, over budget`), and neither the tier
  nor fill runs while a recently used skill is over budget. A `Read` or shell
  read of a SKILL.md is a view, not a use, and never qualifies (#2881). Enable
  with `--keep-used-days N|all`, env `CCC_SKILL_LISTING_KEEP_USED_DAYS`, or
  the node-local file `~/.claude/skill-listing-policy.keep-used` (picked up by
  the existing `apply --quiet` in `setup.sh` and the daily cron entry). The
  safety contract is unchanged: only `"name-only"` is ever written, operator
  entries are never modified, a second `apply` is a no-op, `release` ignores
  the switch. Without a switch — or with an invalid env/file value, which is
  ignored with a warning — the decisions, the written `settings.json` and the
  text output are exactly the previous ones. `plan` / `apply` report the
  window, the skills described by the tier and those left over budget.
- `ccc-skill-usage-report.py` now reports `use_count_ledger_by_tool` per skill — the counted `usage.jsonl` rows split by the recording tool (`Read`/`Skill`/`Bash`/…, `unknown` without a `tool`, `other` for an unexpected value) — and merges it per node as a per-tool maximum (#2881). Reading a `SKILL.md` for an audit writes the same row as a `Skill` call; this makes that share visible. `use_count`, `window_use_count` and every archive/graduation/unused verdict are unchanged. `docs/skill-usage-report.md` gains a table of how each `usage.jsonl` consumer counts rows.
- nunchi `bench.sh` now reads `CLAUDE_CODE_OAUTH_TOKEN` from an owner-only env file (`${NUNCHI_CLAUDE_OAUTH_ENV:-~/.config/ccc-node/claude-oauth.env}`) when the variable is unset, so a node whose Claude CLI authenticates only through `claude setup-token` no longer runs its managed weekly bench cron unauthenticated and reports every row `INVALID` (`INDETERMINATE`). The file is parsed for that one variable and never sourced; group/other-accessible files and symlinks are ignored with a warning; the value is never printed. Nodes without the file are unchanged (#2871).
- The live MemPalace `repair-status` read in `ccc_memory_probe.py` (`ccc-memory-check.sh`, doctor sweeps) is now bounded by `CCC_NUNCHI_MEMPALACE_INDEX_PROBE_TIMEOUT_SEC` (1-60 s, default 15) instead of a fixed 5 s (#2870). A healthy 3.4 GB palace whose reads take 5-6.4 s was reported as `index-timeout`, degrading mempalace and raising a fleet-doctor `DRIFT`. Unset, non-integer or out-of-range values use the default; the refresh-side `CCC_NUNCHI_MEMPALACE_REPAIR_STATUS_TIMEOUT_SEC` is unchanged.
- **tunnel-audit: a failed listener scan is now `DEGRADED`, never a clean or accepted baseline.** One fleet node's `/usr/bin/ss` was a 0-byte file from 2026-09-02 to 2026-11-22. The collector reported `tools.ss_status=error:OSError` with `listeners: []` the whole time, but `tunnel-audit-fleet.sh` never read `ss_status`: the empty list compared as OK or GONE, and `--accept-baseline` froze it as the node's baseline, so the node's exposure audit saw no listeners at all (the actual node had 7 non-loopback listeners, 4 of them bound to 0.0.0.0/::). Now `tunnel-audit-fleet.sh` reports any node whose `tools.ss_status` is not `rc=0` as `DEGRADED <node>: listener scan unavailable (ss_status=…)`, exits 1 (owner notification), skips the comparison and refuses to accept that collection as a baseline. Collections from older collectors without `tools.ss_status` count as `rc=0`, so existing baselines compare as before. `tunnel-audit.sh` reads `ss -tlnp` with its header (no more `-H`) and requires the `State` header line: an ss that exits 0 with no output (or without `-H` support) is `error:ss-no-header` instead of "no listeners", and `--markdown` prints a `WARNING listeners unavailable` line. A header-only answer (genuinely nothing listening) is still trusted.
- **Timed-test scan: "판정 없이 지났습니다" no longer silences an expired test, and an hour offset in a table row is demoted in relative mode (#2863).** `VERDICT` matched a bare "판정", so a comment after the booked end saying none was given ("종료 시각이 판정 없이 지났습니다", "미판정 상태로 종료 시각이 지났습니다") read as a heading verdict and the expired finding disappeared. `VERDICT` now shares the exclusions #2864 gave `SETTLED` (`미판정`, `판정(이/은/도) 없…`, `판정 주체/예정/대기`; `판정 기준` still counts), and the first-line `EARLY_VERDICT` excludes the same negations, so such a comment no longer opens the follow-up window either. A re-booking ("판정이 없어 새 종료 일시를 정합니다: 2026-11-30 09:00 KST") is judged on its own new end, and "판정: 합격 — 유지" still settles. In relative mode, `table-cell-content` demotes an `N시간 후/뒤` in a markdown table row with no judging word or `종료` in the row (nclex#1112 "| … | 석고붕대 6시간 후 사정 |"); a2a-nexus#2395 and family-messenger#404 stay high.
- **Timed-test scan: a booking written with a weekday, or one that says no verdict exists yet, is a booking again (#2863).** Two shapes made the scanner discard an absolute end datetime. A weekday between the date and the clock (`2026-11-23 (월) 09:00 KST`) ended the date match early, so the booking was read as `date-only` (23:59, low). And a bare "판정" anywhere in the paragraph or the comment header meant `already-settled`, including "판정이 없어 새 종료 일시를 정합니다", "판정 없이 지남" and "판정 주체 오너". Either way the comment was not a booking: relative mode kept re-reporting an issue that had followed the rule (the two cases #2817 was opened for stayed flagged after #2849), and expired mode stayed silent at `--notify high` when the booked time passed. `DEADLINE_DATE` now skips a weekday in parentheses (Korean or English) and `SETTLED` no longer counts `미판정`, `판정(이/은/도) 없…` or `판정 주체/예정/대기`. A verdict that was given ("판정: 보류", "판정 — 합격", "종료 보고") still demotes; `VERDICT` is unchanged. On 166 open issues across 10 repos the three modes report the same findings before and after, one low-confidence reason label aside.
- **Span rollup: zero-cost ledger rows no longer skew the turn cross-check (#2858).** The cost-ledger cross-check counted every ledger row as a turn but only spans with `ccc.cost_usd > 0`, on the assumption that the ledger writes no row for an unpriced turn. It does: a per-turn delta keeps a zero-cost row for every model the session already used, so a turn that added no spend (one that ended in `error_during_execution`) is written with `total_cost_usd: 0.0`. On a 3-turn day that read 3 ledger turns against 2 priced spans — 33 % and a `⚠` in the digest with cost and tokens identical. `read_cost_ledger` now sums only rows with `total_cost_usd > 0`, the same definition as the span side, and reports the rest as `ledger_zero_cost_rows` (JSON summary; one line under the wiki-candidate table when non-zero). Day totals, span reading and the ledger file are unchanged.
- **Read-only span view on the hub (#2858 item 4).** `scripts/spans-view-collect.sh` reads each node's daily rollup summary (`spans-rollup/YYYY-MM-DD.json`) over a read-only stdin probe (`scripts/spans_view_probe.py`, the `fleet-matrix-watch.sh` shape with `fleet-ssh-reuse`), and `scripts/spans-view.py` turns the answers into static pages: `YYYY-MM-DD.html` (one section per node) and `index.html` (node × day, last 30 days). Every answer is size-capped, must carry schema `ccc.spans-rollup.v1` and the requested day, and is copied field by field into a bounded record — unknown keys are dropped, a wrong type rejects the answer. A node that did not answer is shown as 「미수집」 with the reason (`ssh 255` → UNREACHABLE, timeout `124` → UNVERIFIED, no file, schema mismatch, size cap); an idle day is 「활동 없음」. Pages carry no script and every value is escaped. The output folder is opened once and used only through that descriptor (no symlink, owner checked), so another local account that owns the web root cannot redirect a write or delete; `--date` may not be later than yesterday, and the 90-day window always counts back from yesterday. `scripts/install-spans-view-timer.sh` prints (dry-run) or installs (`--apply`) a 04:30 Asia/Seoul systemd timer on the hub; nothing is installed on other nodes and no raw span leaves a node.
- **fleet-html-report: same-folder link cells (#2858).** A cell may be `{"text": …, "href": "name.html"}`; only a bare same-folder `*.html` name is accepted, any other href (scheme, slash, query, fragment, leading dot) is a spec error.
- **Tool cheatsheet: repo-managed fleet notes (#2858).** `hooks/tools-cheatsheet.md` is seeded once per node and never overwritten, so guidance added to the template never reached an installed node. `load-tools.sh` now appends `hooks/lib/tools-fleet-notes.txt` — deployed by the hook-tree walk on every update — after the node's cheatsheet. The first note says where a node's own daily span summary is (`<state>/spans-rollup/YYYY-MM-DD.json`), which agents could already read but had no way to know about. `CCC_TOOLS_FLEET_NOTES=0` turns the block off; it is also left out when cheatsheet + notes would pass 9,500 bytes, so a long node cheatsheet is never pushed over the hook output cap. `ccc-doctor.sh` counts the notes in the `tools-cheatsheet.md` always-on row.
- **nunchi: the verbatim-layer refresh runs once a day instead of hourly
  (#2850).** `install-nunchi.sh` now installs the MemPalace sweep at `02:17`
  and the gotgan refresh (`--verbatim-backend gotgan|both`) at `02:47`. Both
  were hourly (`:17`/`:27`). This transcript index feeds only `nunchi.py
  dialectic` and its weekly bench. recall, the SessionStart snapshot and
  `assemble` never read it. Measured on 2026-11-21 over 12 nodes: 4 dialectic
  calls in 28 days against roughly 32,300 s/day of hourly refresh and about
  31.6 GB of index. The owner chose to keep dialectic and lighten its upkeep.
  The verbatim excerpts dialectic quotes can now be up to a day old. Nodes pick
  the new schedule up when self-update replays their recorded install (the
  managed lines carry a new `gen=` stamp). The doctor's sweep age gate
  (`CCC_NUNCHI_SWEEP_STALE_MIN`, default 1560 min = 26 h) already fits a daily
  tick.
- **ccc-doctor: nunchi audience rows judge the live configuration (#2845).**
  `nunchi claude audience map` and `nunchi audience scope` no longer read
  commented-out crontab lines (`#unified-…# … CCC_NUNCHI_AUDIENCE_SCOPED=1 …`)
  as an active scoped lane. Such a line raised a false DEFECT, and its
  `SCOPED=1` also made the scope check return early, which could hide a real
  mismatch. Bridge settings (`CCC_BRIDGE_MEMORY_MODE`,
  `CCC_BRIDGE_MEMORY_AUDIENCE_ROOT`, `BOT_DATA_DIR`) are now read from the
  running bridge's process environment first. This includes unit
  `Environment=`/`EnvironmentFile=` values. Only those three keys are kept, and
  nothing is printed. The doctor's env and the env files are the fallback, and
  a live `BOT_DATA_DIR` picks which data-dir `.env` applies. When a bridge is
  running but its environment cannot be read, an env-file-only
  `audience-scoped` value is reported as `확인 필요` without the
  `--audience-scoped` re-apply advice. That advice would break a healthy
  node-global lane. The DEFECT row now names its `source=`. Measured
  2026-11-21: false DEFECTs on two nodes, where the live mode was
  `off`.
- **`repo-skills.manifest` stays 644 after the canonical-path re-record (#2843).** #2926 stripped group/other write from installed repo skills and their manifest. But on a lane whose `CLAUDE_DIR` is not `/root/.claude`, setup then rewrites the installed copies to the lane's paths, and `refresh_skill_manifest_hashes` re-records the manifest. It writes a temp file under the caller's umask and moves it into place, so a umask-0002 service account ended up with the manifest at 664 again. The gongmyoung lane showed this on 2026-12-01 after the 04:45 KST self-update: SKILL.md files were fixed and the usage report showed `unsafe-permissions=0`, but the manifest was still 664. The re-record now applies `chmod go-w` to every manifest it rewrites: skills, commands and output styles.
- **Skill sweep logs whole promotion-stage/autoinstall counts; the usage report says why a skill is `unknown` (#2843, part).** The sweep's `promotion-stage` and `autoinstall` lines log the summary JSON cut at 500 bytes, so on 12/12 nodes they ended inside `blocked[]` and could not be parsed. Those lines stay as they are. Each is now followed by a fixed-format count line built from the same JSON: `promotion-stage-counts mode= status= staged= blocked= blocked_codes=<code>:N,... errors= error_codes= repaired=` and `autoinstall-counts installed= blocked= blocked_reasons=<first word>:N,... newly_blocked= would_install= deferred= failed= pending= prescreen_archived= dry_run=`. The hook path in `skill-review.sh` logs the same autoinstall line. Codes are checked against `^[a-z0-9_-]{1,64}$` and anything else is counted as `other`. Skill names, draft ids and paths are never logged. The promotion count line is also written when a run fails: a run with staging errors exits 2, and the failed line kept only an absent `.code`. In `ccc-skill-usage-report.py node`, each `unknown` skill now carries `unknown_reason` (`unsafe-permissions` / `metadata-invalid` / `other`) and its ContractError `reason_code`. The report adds `unknown_reasons` (per-family counts) and `unknown_reason_codes`. A directory without SKILL.md (e.g. the runtime `skills/synced/` bucket) is counted as `not-a-skill` and no longer listed as an unknown skill. `aggregate` adds `totals.unknown_reasons` and `unknown_reasons_nodes`; a report from before this change is not guessed at. The `unknown/unreadable` classification in `ownership.py` is unchanged and still fails closed. Still open in #2843: 2(b), install modes that ignore umask, and 2(d), curator policy for `autosave_metadata_invalid`.
- **Nunchi can retire the constraints of finished sessions, opt-in and off by default (#2838).** On 2026-11-20 on one node, 629 of 810 open constraints were stored under a `session:*` peer and 625 of them came from sessions idle for 7+ days; because the snapshot fills its constraint block newest-first, they held 20 of its 49 constraint lines. `NUNCHI_SESSION_CONSTRAINT_TTL_DAYS` closes an open `session:*` constraint once its session has produced no fact of any kind for that many days. It runs in the same opportunistic `snapshot`/`assemble` step as the other age sweeps, parses its value the same way (unset, `0`, negative, non-finite and unparsable all mean no sweep) and never closes a node or person constraint, a user-stated (`source_rank` 3) or review-flagged fact, or another kind. A close sets `valid_to` only and adds a body-free `ttl_close` row with `kind=constraint`; a reopened fact stays open. `nunchi.py metrics` now prints `session_constraint_open`, `session_constraint_open_idle_over_7d`, `session_constraint_ttl_days` and `session_constraint_ttl_closed`. `docs/nunchi-curation-authority.md` lists the pass under Tier 1 as the only unattended path that closes a constraint, and `curation-authority.test.sh` pins its default and exclusions.
- **`scripts/a2a-task-watch.sh` (new, cron-safe, read-only; ccc-node#2837): the Termux-native A2A pin watcher now compares against the worker's own env file instead of hardcoded pilot values.** The untracked pilot copy (`~/.a2a/a2a-task-watch.sh`) expected `A2A_WORKER_THINKING=medium` and so logged `PIN DRIFT` every 5 minutes since 2026-09-29 (~15,600 lines per node) after the fleet moved to `high`, burying any real drift. The tracked script reads seven pin keys from `--env-file` and `/proc/<pid>/environ` and compares them key by exact value (keys the env file does not pin are skipped; an env file pinning none is `NOPIN`). A drift line names only the mismatched keys with expected/actual values, is logged when its signature changes and then at most hourly (`A2A_TASK_WATCH_REPEAT_SECS`), and the log rotates to `.1` past 1 MiB (`A2A_TASK_WATCH_MAX_BYTES`). Only the allowlisted pin keys are read or printed. The `TASK ACTIVITY` capture is unchanged. Pre-merge check on both Termux workers: the real env files give no drift (rc 0, worker pid found), and a deliberately wrong expected value is reported as one `DRIFT A2A_WORKER_THINKING expected=medium actual=high` line. Switching the nodes' cron entries to this script is a separate step after merge.
- **Detached jobs (#2827): `export-timers` / `restore-timers` bring `schedule`d timers back after a reboot.** A `schedule`d job is a transient timer under `/run`, so a reboot erased it and the job never ran; on 2026-11-17 seven timers on three nodes were re-created by hand from saved `systemctl cat` output, and a first attempt that copied only `OnCalendar` and `ExecStart` left the services without `Environment=`. `schedule` now saves the exact `systemd-run` argv it launched in the registry row (`launch_argv`: run time, command, `Environment=HOME/PATH`, working directory, `--user`). `restore-timers` replays that argv for every scheduled job that has not started and whose timer is gone, so the job keeps the environment it was scheduled with and not the restoring shell's; a timer that is still armed is `kept` and never launched twice, and `--dry-run`/`--print` launches nothing. `export-timers [--out FILE]` writes the pre-reboot snapshot (owner-only): the same jobs plus each live unit's `systemctl cat` values, and `restore-timers --from FILE` compares the re-created unit with them by value — two `Environment=` assignments on one line equal one per line — reporting `differs` on a mismatch. Not restored, reported with exit 1 instead: a job whose one-shot time passed while its timer was gone (`missed`; it is not re-armed for a later time), a row written before this change or whose saved argv does not match its unit, scope or time (`unrestorable`; the snapshot keeps its live values for a re-creation by hand), and a `systemd-run` that refuses (`failed`). An unexpected error in these two commands exits 1 with a message; the sweep still fails open. The `bridge-safe-detached-run` skill and the `schedule` usage text name the two commands as the reboot procedure. Unchanged: the timer `schedule` creates, the sweep's done/running/lost classification, `register`/`notify`/`ack`/`list`; `restore-timers` does not write the registry. Out of scope here: a `--durable` persistent unit (proposal A), and timers made by a bare `systemd-run` outside `schedule`. `restore-timers --from` reads a snapshot only when the file is owned by the calling user and not group- or world-writable, because a snapshot row can stand in for a job the registry no longer has and its argv is then run.
- **Detached jobs (#2827 proposal A): `schedule --durable` makes a scheduled job survive a reboot.** It writes the job as a persistent `<unit>.service` + `<unit>.timer` pair (`Persistent=true`) instead of a transient timer, enables the timer, and the wrapper disables it and deletes both files after the run; a run missed while the node was down fires once at the next boot. One-shot only (`--at` must be an absolute future instant), never overwrites an existing unit file, and rolls back what it wrote when `daemon-reload`/`enable` fails. `export-timers` marks such rows `durable` and `restore-timers` never replays them. `ExecStart=` escapes systemd's `$`/`%` expansions so the wrapper's `$rc` reaches bash. Writing unit files is a node configuration change and needs the same approval as a hand-written persistent unit; `--print` shows the files without writing.
- **Detached jobs (#2827): a scheduled job's week in the sweep now starts at its due time, and `schedule` warns that a reboot erases its timer.** The SessionStart sweep dropped every unacked record seven days after `started_at`, so a job armed more than a week ahead left the list before it fired; when a reboot then took its transient timer, nothing reported it `lost` (observed 2026-11-17: a reminder registered 11-13 for 12-02 would have left the sweep on 11-20). `schedule` now records `scheduled_epoch` for a one-shot `--at` instant (`YYYY-MM-DD HH:MM[:SS]` with an optional zone name or `UTC`), and the age cap counts from that time; a row written before this change takes the same due time from its `scheduled_at`. A recurring or relative spec (`05:00`, `Mon *-*-* 05:00`) has no single due time and keeps the registration-time week. The `schedule` docstring, usage text and the `bridge-safe-detached-run` skill now say the timer is transient and lost on reboot, that waits spanning nights or days need a persistent `Persistent=true` unit, and to save and re-create transient timers around a reboot (same property as #2287). Unchanged: classification of done/running/lost, the 7-day length, records without `scheduled_at`.
- docs: new `docs/reboot-procedure.md` fixes the timer steps every node reboot must include: `detached_jobs.py export-timers` before it, `restore-timers --from <snapshot>` (dry run first) after it, then a `list-timers` check, with handling for `missed`, `unrestorable` (pre-#2862 jobs without a saved argv), `failed`, `differs`, non-root harness accounts (`--user`) and unplanned reboots. `docs/service-control.md` links it from the reboot rule (#2827).
- **nunchi: the claude synthesis model is configurable and recorded in the bench summary (#2824).** `_synth_candidates()` hardcoded `--model haiku`, a Claude Code CLI alias whose target moves with CLI updates (2026-11-16, one node: `claude-haiku-5-5` on CLI 2.1.322), and `bench-*.md` recorded neither the model nor the CLI, so the 11-09 → 11-16 Wiki-layer shift (#2823) could not be separated from a model swap. `NUNCHI_SYNTH_CLAUDE_MODEL` now sets it; the default stays the `haiku` alias, because a pinned id breaks silently (synthesis falls through to codex) once that model is retired — pinning is a per-node choice. A value that is not a plain model token (or starts with `-`) is ignored and never reaches argv. New `nunchi.py synth-model` prints the configured model; `bench.sh` adds `- synth backend/model: claude <model> (cli <claude --version>)` to its summary. `install-nunchi.sh` passes the variable through its re-exec and stamps it on the conflict-sweep line when set at install time, like `NUNCHI_SYNTH_ORDER`. Reading the resolved id from `--output-format json` `modelUsage` is left out: it would change how the answer is parsed.
- nunchi `bench.sh`: a positive row whose Wiki-layer synthesis is refused is synthesized once more from the same context (negative controls and timed-out draws never are), tagged `resynth=ok|no` and summarized as `wiki re-synthesis (#2823): tried N, recovered M`; and an unanswered rate within ±`NUNCHI_BENCH_BORDERLINE_PCT` (default 2) of the threshold now reports `gate verdict: BORDERLINE` instead of flipping PASS/FAIL on sample noise. `NUNCHI_BENCH_WIKI_RESYNTH=0` / `NUNCHI_BENCH_BORDERLINE_PCT=0` restore the old behaviour; the band is off at a threshold of 100% or more (#2823).
- **Relative-mode findings are demoted when a later comment books an absolute end, or when the test has not started (#2817).** iphone-agent-cast#87/#89 followed the rule with a later "종료 일시 2026-11-23 09:00 KST" comment yet stayed high forever, because only the relative paragraph itself was checked for a date. `superseded-by-absolute`: a fleet-authored comment posted after the relative paragraph (the body counts as earliest) holds a deadline-keyword paragraph that expired mode accepts at high confidence (explicit datetime, not past at posting, not a claim ETA, cross-reference or completion report); expired mode judges the issue from then on. A booking posted before the paragraph supersedes nothing. `not-started`: a "시작 일시: 미정" line plus a "시작 조건: …" line in the same or a later fleet source (a2a-nexus#2395). Both are low, not dropped, and apply only to paragraphs no earlier rule demoted. Expired and followup output is unchanged.
- **Termux native worker deploy: `--target-sha` no longer breaks the rollout guard (#2791).** `run_guard` built the guard's environment with `${TARGET_SHA:+A2A_WORKER_TARGET_REVISION=…} node …`; an assignment produced by an expansion is not an assignment to bash, so every run with `--target-sha` and a shipped `worker-artifact-rollout-guard.mjs` ran `A2A_WORKER_TARGET_REVISION=…` as the command and failed (rc 127 → exit 20, nothing changed). Found by the first live dry-run on a Termux node; the guard now gets its variables through `env`. New tests (mutation-checked against the old line) cover a shipped guard with `--target-sha`.
- `scripts/a2a-termux-native-worker-deploy.sh` (#2791 stage 3, owner decision 2026-11-27: the deploy side restarts a redeployed `worker.js`, and its script lives here): canonical tar deploy of the Termux-native worker artifact, replacing per-rollout ad-hoc scripts. Dry-run by default (plan + idle gate, nothing changes); `--apply` runs the idle gate via `restart-worker --if-idle --dry-run`, backs up the worker root and each replaced `node_modules` package, copies `dist/`/`scripts/`/`handlers/`, checks the build revision, the artifact's own rollout guard and an optional `--smoke-cmd`, then restarts only `worker.js` through `restart-worker --if-idle` (verified by `registered with` + health `sup_count=1 workers=1 tunnel=UP`) and writes `.deploy-source-sha`. Any failure rolls the root back exactly (20 before restart; 30 after an unverified restart, which also restarts on the old files); busy exits 10 without signaling the worker. Tar members with absolute paths, `..`, devices or escaping links are refused.
- `scripts/a2a-termux-native-worker.sh`, `scripts/ccc-self-update.sh` (#2791 stage 2b): new `restart-worker --if-idle` (SIGTERM only the supervisor's `dist/worker.js` child; the supervise loop relaunches it, tunnel stays up) and `restart-supervisor --if-idle` (stop + respawn through the health check's `--self-heal` path). Idle keeps #2138's meaning on the worker's process tree — a descendant younger than `A2A_NATIVE_WORKER_BUSY_MAX_SECONDS` (default `CCC_SELF_UPDATE_BUSY_MAX_SECONDS` or 1800) is a running handler; older ones count as hung and do not block. Busy exits 10 and signals nothing; an unreadable tree fails closed (11); a restart is only reported ok after a new worker child, a fresh `registered with` log line, a settle window and health `sup_count=1 workers=1 tunnel=UP` (otherwise 30). There is no unconditional mode. Self-update still only warns about a stale `worker.js` (its restart belongs to the deploy side); a stale supervise loop of its own checkout is restarted only on nodes that opt in with `CCC_SELF_UPDATE_NATIVE_SUPERVISOR_RESTART=1` (default 0), and a busy worker defers to the next tick.
- `scripts/ccc-self-update.sh`, `scripts/lib/a2a-native-worker-stale.sh`, `scripts/a2a-termux-native-worker-deploy.sh` (#2791, owner decisions 2026-11-27): (1) the per-node opt-in for the idle-gated supervise-loop restart can also be the operator-owned file `~/.claude/self-update.native-supervisor-restart` (exists → on); `CCC_SELF_UPDATE_NATIVE_SUPERVISOR_RESTART`, when set, wins over the file (`0` keeps a node off despite it), the same precedence as `self-update.notify`. (3) The supervise loop also counts as stale when the `lib/a2a-supervisor-identity.sh` it sourced changed after it started (latest of script and lib, each `max(mtime, ctime)`); the line then carries `changed=<lib>` before `file=<script>`, which stays last, so existing parsers and the self-update restart match are unchanged. A missing lib is ignored. (4) The deploy dry-run now runs the `--apply` pre-restart checks — build revision, the artifact's rollout guard (`--deployed`) and `--smoke-cmd` — against a temp preview of the post-deploy worker root (live root minus `node_modules`/`dist.bak*`, deploy dirs dereferenced, artifact copied over, unchanged packages symlinked); a failure exits 20 before the idle gate with nothing changed. Busy still never forces a restart and hung children are still only reported.
- **Termux native worker: serving≠installed also sees a tar redeploy (#2791 2a).** `a2a_native_worker_stale_report` compares each process start with the later of the file's mtime and ctime, not the mtime alone. A tar redeploy keeps the build's mtime — on 2026-11-24 `dist/worker.js` kept `10:29:40` on both Termux nodes while its ctime was the deploy (~3.5 h later) — so a worker that kept serving old code after such a deploy would not have been reported. Still warn-only: nothing is restarted; a chmod/chown after start now also shows as changed. New test (mutation-checked): a worker.js with a 2000-01-01 mtime replaced after its process started is reported.
- `scripts/a2a-termux-native-worker-health.sh`, `scripts/ccc-self-update.sh` (#2791, #2589 proposal 3): the Termux-native A2A worker is no systemd unit, so the #2138 worker gate/restart never reached it and a changed supervise script or redeployed `~/a2a-broker-worker/dist/worker.js` kept serving old code with no trace. The new `scripts/lib/a2a-native-worker-stale.sh` compares each supervise/worker process's start (via `CLOCK_BOOTTIME`; Android denies `/proc/uptime`) with the mtime of the file it runs. The health check logs `worker-stale:`, appends `stale=<kinds>` to its OK line and adds `"stale"` to `--json`; self-update logs `native-worker-stale … action=none` on Termux ticks (`CCC_SELF_UPDATE_NATIVE_WORKER_STALE_CHECK=auto|1|0`). Warning only: no restart, no notification, no exit-code change.
- **Fleet alert replies accept a leading `(권장)` tag (#2782 follow-up).** Agents now mark the recommended option `1. (권장) …`, so an owner who echoes an agent's relayed alert choice sends `1. (권장) ok <id>` — which the strict `ok/hold <id>` parser rejected, leaving the alert unanswered until its re-notify chain ran out (nosuk `#cpl92e`, 2026-11-13). `fleet_alerts_reply.REPLY_RE` now allows exactly one `(권장)`/`(recommended)` tag right after the optional list marker (or at the start); a tag anywhere else, twice, or without a following space still rejects the line, and the parse stays a deterministic regex.
- **Detached jobs (#2778): a job scheduled again under the same log is no longer swept as lost while its timer is armed.** `detached_jobs.py classify_one` asked about a scheduled job's `.timer` only when the log did not exist. `schedule` under the same unit and log leaves the previous run's output in that log, so once it had been quiet for 15 minutes the SessionStart sweep and `list` reported the job under "⚠ 소식 없음" (`lost`) although the timer had simply not fired — an invitation to investigate or re-run a healthy job. The `.timer` is now also asked about on the quiet-log path (through `systemctl --user` for a `scope=user` record), the same order the bridge-side probe uses since #2728. Unchanged: a record without `scheduled_at` never asks about a timer and is judged as before; a timer that is gone with no marker after the recorded offset is still `lost`; a fresh log is still running without any `systemctl` call; the non-systemd path. Completion notices and the job itself were never affected.
- **fleet-watch: a retired node whose harness belongs to a non-root service account can now be doctor-checked (#2773).** The doctor sweep probes as root, so such a node reported `RETIRED … doctor:unverified-harness` every day: nothing was inspected and nothing paged (seen on the 2026-11-07 and 11-12 sweeps after #2704). `CCC_FLEET_HARNESS_ACCOUNTS="<node>=<account>"` names the account; its home, `self-update.repo` and `~/.claude` replace the probing login's, and the doctor and memory check run as that account. If a declared account cannot be inspected, the result is `UNVERIFIED <node> inspection=harness-account:<reason>`. A malformed declaration fails the run before any probe. The install-reference metadata check now treats group write as owner write only when the group can hold no account but the file's owner (a umask-002 account's user-private group). Other-write, shared groups and unknown groups are still refused, and Android, which has no `grp` module, keeps the old rule. Undeclared nodes are unchanged.
- **`claude/CLAUDE.md.template`: the GitHub Hygiene "Canonical" line now names `jinwon-int/a2a-nexus` (monorepo — `packages/docker-runner`, `packages/broker`) instead of `jinwon-int/a2a-docker-runner`, and marks `a2a-docker-runner`/`a2a-broker` as archived provenance mirrors (no new issues or PRs).** A session following the old line tried to file an issue in the archived repo and got HTTP 404 (it went to a2a-nexus#2547 instead). New installs only; existing node-owned CLAUDE.md files are not rewritten.
- **test: the 「한데」 lane's slow-ack test waits for the warning instead of for 0.3 s (#2768).** `NoticeAckLoopTest.test_notice_carries_id_row_kept_until_ack_then_deleted_in_order` advanced the fake clock past `ACK_WARN_SECONDS`, waited 0.3 s of real time and acked, expecting the loop thread to have logged `no notice_ack after …` in that window. The notice frame reaches the fake bot before the loop has written the notice's `socket-write` receipt, so on a busy runner that write could outlast the wait; the ack then settled the notice first and the warning was never logged. It failed once on 2026-11-11 inside a merge-queue group and evicted an unrelated PR. The test now blocks until the warning line is in the captured log (5 s cap) before it checks silence and acks. Test only; `fleet_alerts_sender_hande.py` is unchanged. With the receipt write slowed to 0.6 s the old test fails with the same assertion and the new one passes.
- **fleet-watch: a Matrix probe that times out is UNVERIFIED, not UNREACHABLE (#2766).** `fleet-matrix-watch.sh` reported every empty answer as `UNREACHABLE <node> channel=matrix`, whatever ended the attempt. On 2026-11-11 the T2 watcher needed 5.6–14.0 s for `ssh true` to one healthy Termux node (key exchange done by 3.4 s, authentication by 11.1 s), two runs in a row hit the 10 s limit, and the owner was paged about a Matrix frontend that had been retired on that node for four days. The empty answer is now classified by the last attempt's exit code, as the hande watch has done since #2673: `UNREACHABLE` only for an ssh transport failure (255); `UNVERIFIED … inspection=probe-timeout` for a timeout (124), i.e. a node that accepted the connection but did not finish inside the limit; `UNVERIFIED … inspection=probe-error rc=<n>` for a probe that died, and for the local node. `fleet_watch_state.py` confirms `UNVERIFIED` over three runs instead of two, so two slow runs followed by an answer no longer page; three slow runs in a row still do, under the accurate name. The 10 s limit and the single retry are unchanged — raising the limit to the hande watch's 20 s would put the light-mode worst case (504 s + 504 s) past the 840 s task timeout, which #2766 keeps open together with sharing one ssh session between the two watches. `fleet-matrix-watch.test.sh` 9→20 PASS; the new assertions fail on the previous script.
- **fleet-watch: one ssh connection per node per run instead of three (#2766).** A sweep opened a new ssh connection for each channel of every node — Matrix (10 s limit), 「한데」 (20 s), bridge (30 s) — and from a far watcher the handshake is nearly the whole probe and the part that stalls. Measured 2026-11-13 from the T2 watcher (medians of 6): a Matrix probe to the three slow-link nodes took 4.2–4.6 s over a new connection and 1.2–1.6 s over an open one (0.4–2.6 s against 0.1–0.7 s for the eight other nodes), and the ssh time of one run (11 remote nodes × 3 channels) drops from 82 s to 42 s. In the 740 scheduled 15-minute runs of 2026-11-06..13 those three nodes produced all 81 unanswered probe rows (Matrix 32, 「한데」 27, bridge 22), five of which paged the owner. `fleet-bridge-watch.sh` now lets the first probe of a node open the connection (OpenSSH `ControlMaster=auto`, `ControlPersist=120`, sockets in a 0700 directory under `${TMPDIR:-/tmp}` that the run closes and removes on exit) and the other two ride it; the 「한데」 watch runs before the Matrix watch, so the one handshake gets the 20 s limit and the Matrix probe no longer spends its 10 s on connecting. A retry always connects on its own (`ControlPath=none`), so a stale shared connection costs one attempt and never the verdict; a node name that is not a plain file name, a socket path too long for a unix socket, an unusable `TMPDIR` or a missing `scripts/lib/fleet-ssh-reuse.sh` mean no reuse, never an error. Verdicts, limits, retry counts and the worst-case probe time are unchanged (the 「한데」 rows now precede the Matrix rows in a plain report; closing the connections adds about 0.01 s per node, at most 3 s); `CCC_FLEET_SSH_REUSE=0` restores one connection per probe, and the channel watches run on their own connect as before. A real 12-node `--light` run from the T2 watcher took 88 s without reuse and 47 s with it, with identical verdicts. New `fleet-ssh-reuse.test.sh` (hermetic, recording ssh stub).
- **`install-nunchi.sh --apply` refuses to silently drop an opt-in the node already had (#2759).** On 2026-10-25 two nodes were re-applied with only a provider flag while their install record said `--judge-apply`. The installer rewrote its managed cron lines without the judge line and overwrote the record, so every later self-update replay kept the reduced flags; it went unnoticed for 17 days. `--apply` now compares the previous `state/install-nunchi.json` with the opt-ins the new invocation resolves to (flags and `CCC_NUNCHI_*` environment) before its first write. If `--judge`, `--judge-apply`, `--wiki-promote`, `--wiki-promote-apply`, `--conflict-sweep`, `--verbatim-backend`, `--audience-scoped`, `--gotgan-run-bytes` or `--gotgan-python` would be lost it exits 5 with the crontab, record, hook settings and mode untouched, and prints the dropped opt-ins and the command that keeps them. `--judge` after a recorded `--judge-apply` counts as a drop of apply mode, `--judge-apply` covers a recorded `--judge` (same for `--wiki-promote[-apply]`), and a different value for a valued flag is an explicit choice. `--keep-optins` carries every recorded opt-in forward; `--allow-drop-optins` acknowledges the drop. Without `--apply` the same warning is printed and status runs as before; a bare status call stays quiet. Replaying the record (self-update) is never refused, a missing or malformed record blocks nothing, and `--remove` is not guarded. `install-termux-mempalace.sh`, which re-applied nunchi as `--apply --<provider>`, now passes `--keep-optins`.
- **`nunchi.py reattribute-unknown` moves legacy `observed=unknown` facts to the node name, dry run by default (#2759, #2542 제안 3).** Until 2026-10-28 a node whose cron ingest had no `CCC_NODE` and no `state/node.txt` stored every `subject=node` fact under `observed='unknown'` (#2541). #2542 fixed the inflow and left the stored rows as a separate DB change; on 2026-11-11 six nodes still held 3,748 open rows of that kind, none newer than 2026-10-28. This adds the command for that step. Merging it changes no database: applying it is a per-node owner decision. The target is the node's own identity, or `--node NAME` when that does not resolve; the command exits non-zero before opening the database when the name is `unknown`, off the roster, or contradicts the resolved identity. Only rows it can prove are `subject=node` facts are in scope: the stored `dedup` must equal `sha1("<observer>|node|<fact>")`, or the `supersede` key while the `supersedes` parent is itself in scope. Any other `unknown` row is reported as `unproven` and left alone. The dry run prints counts (total, open, closed, by kind, by proof), how many rows would be renamed, closed as duplicates or skipped, and a body-free sample (`--sample N`; `--show-text` adds truncated text; `--json`). `--apply` works in one `BEGIN IMMEDIATE` transaction. It sets `observed` on open and closed rows and changes nothing else: text, kind, `source_rank`, `review`, timestamps and `dedup` stay (the dedup key never contained the observed peer, so a re-fed payload remains a no-op), and no ingest gate is re-run. An open legacy row whose kind and text already exist as an open fact under the node name is renamed and closed with a `merged-away:#<id>` token instead of becoming a second open copy; the existing fact is never touched, and a legacy row that outranks it stays open (G2). `facts_fts` indexes `observed` and has no update trigger, so the same transaction runs an FTS5 `rebuild`: node-name recall finds the rows afterwards and `unknown` no longer does. Every change is recorded in the body-free `reattribute_unknown` ledger; a second `--apply` changes nothing, and `reattribute-unknown --revert [--apply]` restores the ledgered rows (previous peer, reopened duplicates, index). `nunchi.py metrics` now prints `observed_unknown_open`. `docs/nunchi-curation-authority.md` lists the command under Tier 2, `curation-authority.test.sh` pins what it may write, and `reattribute-unknown.test.sh` covers it against a temp database.
- **Nunchi can age out stale `task-progress` facts, opt-in and off by default (#2759).** On 2026-11-11, 2,789 of the 5,078 open `task-progress` facts fleet-wide were older than 30 days: G1 closes an in-flight fact only when a matching completion fact arrives, and only `observation` had an age gate. `NUNCHI_TASK_PROGRESS_TTL_DAYS` adds one for `task-progress`, run in the same opportunistic `snapshot`/`assemble` step as the observation sweep (skipped with one stderr line when the write lock is busy). Unset, `0`, negative, non-finite and unparsable values all mean no sweep, so nothing changes on a node until its owner sets the variable. The sweep never closes a user-stated fact (`source_rank` 3), a review-flagged fact or another kind. A close sets `valid_to` only and adds a body-free row to the new `ttl_close` ledger (created only by an enabled sweep); a fact is closed by age at most once, so one the owner reopens stays open. `nunchi.py metrics` now prints `task_progress_open`, `task_progress_open_over_30d` (also with the TTL off), `task_progress_ttl_days` and `task_progress_ttl_closed`. `docs/nunchi-curation-authority.md` lists the pass under Tier 1 and `curation-authority.test.sh` pins its default and exclusions.
- **Harness single-run locks no longer rely on `mkdir(1)` being exclusive (#2749).** Ubuntu 26.04's uutils `mkdir` 0.10.0 let several concurrent creators of one path all succeed (11 of 200 rounds of 20 creators on a GitHub runner; GNU `mkdir` and bash noclobber 0 of 200 — the root cause behind #2738/#2745). The three remaining `mkdir` locks now use an exclusive create through bash noclobber (`O_CREAT|O_EXCL`, a builtin): the `refresh-memory.sh` flock-less fallback (`.refresh.lock.d`, still logged as `flock unavailable; using mkdir fallback`), the `skill-review/autoinstall.sh` single-runner lock shared by the sweep and the incremental create (`.autoinstall.lock`), and the `resource-pressure-guard.sh` run lock (the pid now lives in the lock file). Paths, stale windows (30 min / 5 min / dead pid) and skip behaviour are unchanged; a directory lock left by an older version blocks or is reclaimed exactly as before. Each suite gains a case where a `mkdir` that always reports success for the lock path must not let a second run through; those cases fail against the old code.
- **feat(skills): listing policy fill mode — describe more skills within the budget (#2748).**
  `ccc-skill-listing-policy` described only core and recently used skills and
  set every other skill to `name-only` even when most of the listing budget
  was free (measured on one node: 310 skills, 21 described, 24% of the budget
  used), so a name-only skill was rarely picked and never became "recently
  used". A new fill mode, **off by default**, describes more skills while the
  estimated listing stays within `F × budget`: first node-local
  autosave-managed skills with no recorded Skill-tool use, then fleet-managed
  skills (most recently installed/updated first, by fleet marker mtime), then
  everything else by name; it stops at the first candidate that does not fit
  and never runs while a recently used skill is over budget. Enable with
  `--fill-budget-fraction F`, env `CCC_SKILL_LISTING_FILL_FRACTION`, or the
  node-local file `~/.claude/skill-listing-policy.fill` (picked up by the
  existing `apply --quiet` in `setup.sh` and the daily cron entry). The safety
  contract is unchanged: only `"name-only"` is ever written (a filled skill
  just gets no entry), operator entries are never modified, a second `apply`
  is a no-op, `release` removes everything owned. Without a switch — or with
  an invalid env/file value, which is ignored with a warning — the result is
  exactly the previous one. `plan` / `apply` report the fraction, the skills
  described by fill per tier and the estimate against the budget.
- **Residue cleanup: a tailnet address in the nunchi bench set, stale Honcho wording, and non-ASCII regex literals (#2744).** `claude/hooks/nunchi/bench-qset.tsv` is in a public repository and carried a node's real tailnet address in the `expect_hint` of q16 and q21; the hints now point at the Wiki table instead (the column is only printed in the report, never scored). q21 asked where the Honcho API runs and expected its pre-retirement location, a permanent miss since 2026-09-01; it now asks the current fact (not running anywhere, retired fleet-wide). The address remains in git history. `skills/distill/SKILL.md`, the `claude/hooks/distill.sh` header and `skills/self-update/SKILL.md` no longer describe Honcho as a distill sink or a seeded file, and `docs/memory.md` states that `CCC_HONCHO_MEMORY_ENABLED` is still read by two inert leftovers (`distill/pending_journal.py`, `a2a_piri_memory_snapshot.py`) instead of claiming the variable is gone. `bridge/utils/skill_frontmatter.py` writes `_PRINTABLE_RE`, `_LINE_BREAK_RE` and the U+2028/U+2029 escape tables as `\u` escapes instead of the raw code points (CodeQL alert 13, `py/overly-large-range`, open since 2026-09-28); the compiled patterns and tables are identical, and `test_skill_frontmatter.py` pins the ranges from integers (212→213 PASS, fails on the previous source). No behaviour change.
- **deps(security): filelock 3.32.2 → 4.2.1 in the Termux MemPalace requirements (#2743; Dependabot #31–#42, 1 high · 9 medium · 2 low).** `scripts/termux-mempalace-requirements.txt` takes the first version that fixes all twelve advisories; the vulnerable range is `<= 4.2.0`, so no 3.x release carries the fixes and the major bump is the only way. The freeze reaches filelock through one package, `huggingface_hub==1.26.0` (`filelock>=3.10.0`, no upper bound), which imports `BaseFileLock`, `FileLock`, `SoftFileLock` and `Timeout`; all four are in 4.2.1 with the same constructor/`acquire`/`release` parameters, and none of 3.32.2's 37 public names was removed. What made 4.0.0 a major release is the `SoftReadWriteLock` on-disk format, which nothing in the freeze uses. Nine of the twelve advisories concern classes the freeze does not use or are Windows-only (including the high one, `ReadWriteLock`); the rest need another local user on a single-user guest — hygiene, not an incident fix. `pip install --dry-run --only-binary=:all:` of the whole freeze resolves 81 of 81 pins both on the build host (CPython 3.12, x86_64) and for the guest target (`--python-version 3.11 --abi cp311`, aarch64 manylinux); 4.2.1 needs Python >= 3.11, which four existing pins already require. **Not verified by execution:** nothing was installed or run on a Termux node — apply on one node first (`install-termux-mempalace.sh --apply`, then the memory check) before the rest. Nodes on the previous freeze are refreshed through the older-managed-freeze path (#2509); nothing is upgraded automatically.
- **deps(security): oauthlib 4.0.0 → 4.0.1 in the Termux MemPalace requirements (#2743; Dependabot #43, GHSA-3jp2-3mrg-2vxc / CVE-2026-49272).** `scripts/termux-mempalace-requirements.txt` takes the first patched version. The advisory is in oauthlib's OAuth *server* role (`DeviceCodeGrant.validate_token_request` did not validate `device_code`); the freeze carries oauthlib only as a client-side transitive dependency (chromadb → kubernetes → requests-oauthlib, whose constraint is `oauthlib>=3.0.0`), so node exposure was low — this is hygiene, not an incident fix. 4.0.1 is a pure-Python wheel with no required dependencies; a `pip install --dry-run --only-binary=:all:` of the whole freeze resolves all 81 pins unchanged. Nodes that installed the previous freeze are refreshed through the existing older-managed-freeze path (#2509) on their next `install-termux-mempalace.sh --apply`; nothing is upgraded automatically. The 12 filelock alerts (#31–#42, 3.x → 4.x major) stay open in #2743.
- **deps(security): OpenTelemetry 1.45.1 → 1.45.2 in the Termux MemPalace requirements (Dependabot #44, GHSA-mf5v-w3w3-f6cg, medium — quadratic-time `traceparent` parsing DoS in `opentelemetry-api <= 1.45.1`).** `scripts/termux-mempalace-requirements.txt` moves the whole 1.45.x family together, as #2483 did: `opentelemetry-api`, `-sdk`, `-proto`, `-exporter-otlp-proto-common`, `-exporter-otlp-proto-grpc` to 1.45.2 and `-semantic-conventions`, `-exporter-otlp-common` to 0.66b2. The bridge lock already carried 1.45.2. `pip install --dry-run --only-binary=:all:` of the whole freeze resolves 81 of 81 pins on the build host (CPython 3.12, x86_64) and for the guest target (`--python-version 3.11 --abi cp311`, aarch64 manylinux); `scripts/install-termux-mempalace.test.sh` passes 43/43. **Not verified by execution on a Termux node:** apply on one node first (`install-termux-mempalace.sh --apply`, then the memory check); nodes on the previous freeze are refreshed through the older-managed-freeze path (#2509), nothing is upgraded automatically.
- **self-update: a hold notice no longer swallows the failure that follows it, a long prepare keeps its lock, and the busy-deferral cap protects more than one tick (#2742, third group).** (1) When the external restart command hands a busy frontend to a detached follower, the owner gets a hold notice ("실패가 아니라 보류"). It wrote the same once-per-target marker as a failure notice, so a real failure for that target on a later tick — the follower gave up, the old generation still serves — was dropped as `already-notified` and the owner's last word stayed "보류". The marker now records what the owner was told (`hold`/`failure` on line 2; a one-line marker counts as `failure`): a hold suppresses only another hold. A later tick is still a hold while a follower is inside its own wait (ledger `pending` without `done`, epoch + `max_wait` + 300 s not passed) and a failure once every follower is done or overdue, so a follower that died without writing `done` cannot keep the notice suppressed. One hold and one failure notice per target at most; #2148's one-alarm rule is unchanged. (2) The lock directory is stale 30 minutes after its mtime, a `prepare-cmd` may run for two hours and nothing refreshed the mtime, so the next tick could take the lock of a live run. The holder now leases the lock: mtime = now + the step's budget before the prepare command and the external restart command (plus its health wait; capped at 7200 s), back to now afterwards and at stage boundaries. A run that dies mid-step is recovered 30 minutes after its lease ends. (3) `CCC_SELF_UPDATE_MAX_DEFER_SECONDS` (3600) is shorter than the gap between ticks, so the cap meant "defer once": the second busy tick always proceeded and killed whatever turn was running. The cap now also needs `CCC_SELF_UPDATE_MIN_DEFER_TICKS` deferred ticks (default 2, 0..20, `0` = seconds only): the third consecutive busy tick proceeds. The pre-restart recheck (#2667) applies the same floor per target generation. A busy node can therefore wait one tick longer for an update than before. `ccc-self-update.test.sh` 462→488 PASS; 21 of the new assertions fail on the previous script.
- **self-update / setup: a crash-looping service is no longer recorded as an activated update, and a rollback takes the skill manifests with it (#2742).** Two paths where a failure was recorded as success or left the node inconsistent. (1) After `systemctl restart`, self-update accepted the first `is-active`. A `Type=simple`, `Restart=always` unit is active the instant it forks, so a bridge that died two seconds into start-up (import or config error) cleared the pending-activation record, was audited `ok` and announced "self-update 완료" while systemd looped `activating (auto-restart)`. Each restarted allowlisted unit is now watched for `CCC_SELF_UPDATE_RESTART_STABLE_SECONDS` (default 15, 0..120, `0` = old behaviour): it must stay active and systemd must not have started it again (`NRestarts` and `ActiveEnterTimestampMonotonic` unchanged; properties systemd does not report are skipped). A unit that fails the window is a restart failure — exit 7, pending record and recovery snapshot kept, audit entry with `"unstable":true`, notice naming how it fell over — and is not restarted a second time. A changed tick takes that many seconds longer per allowlisted service. (2) The install manifests (`state/repo-{skills,commands,output-styles}.manifest`) live under `state/`, which is not a managed path, so both rollbacks (`setup.sh`'s own and self-update's) restored the trees but left the manifests of the release they had just undone. The next run saw current(v1) ≠ recorded(v2) with repo(v2) = recorded(v2), read it as "node-modified, repo unchanged" and kept the old skill on every later run; a skill the undone release had removed came back and was never pruned. Both rollbacks now snapshot and restore exactly those three files (`CCC_MANAGED_STATE_FILES`; nothing else under `state/`), remove one the failed run created, and refuse a symlinked manifest before setup runs. `setup.test.sh` runs the three-run scenario for real (install, fail after the skills step, run again): 3 of its 7 assertions fail on the previous code. `ccc-self-update.test.sh` 439→462 PASS, `setup.test.sh` 259→266, `harness-paths.test.sh` 16→26. Not in this change: the third group in #2742 (30-minute lock expiry vs a long prepare, the "보류" notice suppressing a later failure notice, the deferral cap vs tick interval) and the Piri manifests, whose trees are not rolled back either.
- **agent-cron: the dead-lock alarm reaches one-shot tasks, and SIGTERM no longer leaves a run lock behind (#2741, follow-up to #2669).** Two gaps in the dead-lock protection. (1) The alarm counted distinct `scheduledAt` values and fired at 3: a one-shot `at` task has one due run, so its counter stopped at 1 and it never alerted (a daily task took two more days). The alarm now also fires once the lock has been dead for `CCC_AGENT_CRON_DEAD_LOCK_ALERT_AFTER_SEC` (default 1800, `0` disables only this trigger) since the first skipped tick; the event carries `trigger` (`skipped-runs`/`blocked-time`) and `blockedSeconds`, and the text says how long the task has been blocked. `CCC_AGENT_CRON_DEAD_LOCK_ALERT_AFTER=0` still turns the whole alarm off. (2) `agent_cron.py` had no SIGTERM handler, so the unit's `TimeoutStartSec` (1800 s, shorter than a prompt task's 3600 s default) or a package upgrade restarting services killed the scheduler between `acquire_for_run` and the `finally` that releases the lock — a dead lock, no history entry, no notice. A run now handles SIGTERM for its own span: the running task is abandoned and recorded as a failed run with exit 143 (history, owner notice, retry backoff and `maxRuns` apply), the lock is released, tasks not yet started stay due, and the scheduler exits 143 with `terminatedBySignal` in its JSON. A signal outside the task's own work is deferred until the current store/lock/spool write finishes; other subcommands keep the default action. `agent-cron.test.sh` 174→185 PASS (5 of the 11 new assertions fail on the previous code), `agent_cron_alarm_test.py` 60→67.
- **agent-cron: a run re-reads its task after taking the lock, and one task's lock error no longer aborts the tick (#2741, remaining items).** (a) `run_execute` decided and ran from the store the process read at start — for a scheduler tick, before its earlier due tasks ran. A task disabled, removed or rescheduled meanwhile still ran with the old definition, and a task a manual `run` had already executed for the same occurrence ran a second time; when both legitimately ran, the tick's stale `runCount`/`runHistory` overwrote the manual run's. Each run now re-reads its task once the run lock is held (planning only that task) and skips with `staleDefinition: true` and `status` `disabled`/`run-limit-reached`/`removed`/`not-due`, or `store-error` when the store cannot be read, releasing the lock. (b) An exception from `acquire_for_run` (unreadable guard/lock file) escaped to `scheduler_plan`'s blanket handler: the tick reported `scheduler-error` (in text even with `--json`), lost the results of tasks already run, and never started the rest. It is now that task's `status: lock-error` result and the tick continues. `agent-cron.test.sh` 185→194 PASS (all 9 new assertions fail on the previous code), `agent-cron-lib.test.sh` 187→190.
- **detached-jobs: re-registering a unit starts a clean record; SessionStart lists wakes whose delivery gave up (#2740).** `detached_jobs.py` merged every registry line for a unit with `dict.update`, so a new `register` inherited the previous run's `acked: true` and was hidden from every sweep, and `scope`, `scheduled_at` and `notify_on_exit` leaked the same way; a registration (a line naming the log) now replaces the earlier record, while an `ack` still merges over it. `register`/`schedule` record `log_offset` when the log already holds an earlier run's `EXIT=` marker (unit running, or a scheduled job that has not started), `read_exit_marker`/the sweep read only what follows it, and the same offset is passed to the bridge wait (`--log-offset`), so both ignore the same history — including for `--user` units the bridge cannot probe. `pending_promises.py` now reports wakes that ended `failed` (delivery gave up, see the bridge entry) under their own heading, "⚠ 알림조차 전달되지 못한 약속", with `skip: notify_failed`; a failed record written before this change has no `resumed` field and is not guessed into an alarm. `gh-ci-wait` documents the `notify_failed` branch and `bridge-safe-detached-run` Step 4 the re-run behaviour. `detached_jobs.test.sh` 71→81 PASS, `pending_promises.test.sh` 35→41; ten of the new assertions fail on the previous code.
- **nunchi: B2 correction auto-supersede respects rank and constraints; `snapshot.md` constraint block is budget-bounded (#2739).** `_auto_supersede` (B2) had no G2 guard, unlike G1: an inferred (rank 1) correction closed a verified user statement (rank 3) or a constraint on token overlap alone. When B2's best match outranks the correction or is a constraint, nothing is closed now (both stay open, the correction is stored without a `supersedes` link); unlike G1's skip-and-take-the-next-best, the runner-up is never closed in its place. Equal- or higher-rank corrections close exactly as before. `snapshot()` wrote every open constraint ahead of the facts with no bound (one node: `snapshot.md` ≈119 KB, 503 open constraints), so the byte-capped readers (sessionstart `head -c 3000` fallback, `codex-loader.py` 3,072 B) saw only constraints. It now renders the same constraint block `assemble` uses since #2216 — newest first, near-duplicates folded, `CCC_NUNCHI_CONSTRAINT_BUDGET` (default 12000 B; 0 = legacy unbounded), `- [제약] N건 생략 …` tail pointing at `nunchi.py constraints`. `nunchi.test.sh` 256→268 PASS; six of the twelve new assertions fail on the previous code. No DB change: rows B2 already closed stay closed, and the `observed=unknown` re-attribution item of #2739 is not part of this change.
- **nunchi `ingest`: a re-fed conversation item no longer closes open facts (#2739).** The duplicate check ran before G1/B2 only for tagged machine feeds (#2186 review P1-a). A conversation item that was already stored still ran the close first: the `UPDATE … valid_to` was committed, the INSERT then failed on the `dedup` UNIQUE key and was swallowed, and an open fact was closed with no successor row and no evidence. `ingest-cron.sh` re-feeds a payload on every 10-minute tick until one run exits 0, so a payload that fails part-way re-fed its already-stored correction each tick and closed the next best-overlap open fact every time — first the stored correction itself (overlap 1.0), then unrelated newer facts. The check now runs for every lane, before any close. `nunchi.test.sh` 229→237 PASS; five of the eight new assertions fail on the previous code (re-fed correction, three consecutive retries, re-fed completion against a newer in-flight fact, a duplicate inside one payload). Already-closed rows are not reopened by this change.
- **Ubuntu 26.04 compatibility: uutils coreutils, Python 3.14, bash 5.3 (#2734).** `ubuntu-latest` moved to 26.04 and five harness suites failed every merge-group run. Runtime fixes: `ccc-doctor` reads the tailscale state and `~/.claude/.credentials.json` with `stat()`/`lstat()` instead of `Path.exists()`, which on Python 3.14 returns `False` on `PermissionError` and turned an unreadable path into 해당 없음 instead of 확인 불가; `ccc-self-update` kills what is left of the timeout's process group after an expiry, because uutils `timeout` signals only its direct child and a TERM-resistant descendant of a restart/health command kept running; `setup.sh`'s test-seam gate accepts a symlinked `/usr/bin/readlink` (uutils ships every coreutil as a symlink; production behaviour unchanged). Test fixtures: the fake-Bash case in `a2a-termux-native-worker.test.sh` parks python3 instead of copying `yes` (a copied multicall binary exits under the name `bash`), and the missing-flock case in `install-nunchi.test.sh` keeps `dirname` on its PATH (`cd ""` is an error on bash 5.3).
- **Memory probe reports MemPalace refresh duration and a `slow` flag (#2722 C).** A Termux sweep ran ~22.5 min/hour with 69% of `mempalace search` calls failing while the probe still said `ok`. `ccc_memory_probe.mempalace_refresh_probe()` (and so `ccc-memory-check.sh --json` `.mempalace.refresh`) now adds `duration_seconds` (`finished_at - started_at` of a finished record), `running_seconds` (time since `started_at` while `running`) — `null` when not applicable — and `slow` (span above `CCC_NUNCHI_MEMPALACE_REFRESH_SLOW_SEC`, default 600). Keys are additive: `status`, readiness reasons and existing fields are unchanged; alerting stays with #2659.
- **nunchi: `mempalace-refresh` skips a sweep whose transcripts did not change (#2722 B-2).**
  MemPalace's sweep re-upserts — and so re-embeds — every session's last
  drawer on every run (its `< cursor` tie-break), so an idle hour still
  rewrites about one drawer per session. On a Termux node that cost 22.5
  minutes per hour with `+0 new`, and exact searches during the window failed
  with "Palace changed repeatedly" (9/13 single attempts, 2026-11-09). The
  refresh now fingerprints the sorted `(path, size, mtime_ns)` of every
  `*.jsonl` the sweep would read, saves it (0600,
  `$NUNCHI_HOME/mempalace-refresh.fingerprint.json`) only after a successful
  sweep, and skips the next sweep when the tree is unchanged and the last
  status is `ok`. The skip writes `state=ok` with the previous `index_status`
  and `note=sweep-skipped-unchanged` (the probe ignores unknown keys). A full
  sweep still runs at least every `CCC_NUNCHI_MEMPALACE_MAX_SKIP_SEC`
  (default 6 h). It is on by default only on Termux (detected from `$PREFIX` or
  a Termux `$HOME`, since cron may not export `PREFIX`);
  `CCC_NUNCHI_MEMPALACE_SKIP_UNCHANGED=1/0` forces it on/off anywhere.
  codex/piri (`mine`) are unchanged. The upstream fix — not re-upserting
  unchanged drawers in MemPalace's `sweeper._flush()` — is tracked on #2722.
- **nunchi: `dialectic` retries a transient MemPalace search failure (#2722).**
  A `mempalace search` that overlaps the hourly `mempalace-refresh` sweep fails
  with an error that names its own remedy — sqlite_exact "Palace changed
  repeatedly during exact search; retry the query", chroma "Error sending
  backfill request to compactor". `_mp_search()` returned `[]` on the first
  attempt, so `dialectic` silently lost its verbatim layer for the whole sweep
  (a Termux node: 22.5 min every hour, 9/13 single attempts failed, 2026-11-09). Only
  those two shapes are now retried, up to `CCC_NUNCHI_MEMPALACE_SEARCH_RETRIES`
  times (default 2, max 5) with a linear backoff of
  `CCC_NUNCHI_MEMPALACE_RETRY_DELAY_SEC` (default 3 s), never past
  `CCC_NUNCHI_MEMPALACE_SEARCH_BUDGET_SEC` (default 60 s) per call. Any other
  failure keeps the old immediate `[]`. A failure, or a success that needed a
  retry, is recorded body-free (result, reason token, attempts, time — never
  the query or excerpts) in `$NUNCHI_HOME/mempalace-search.status.json`
  (0600, atomic). Nothing is printed to stderr, because `bench.sh` captures
  `dialectic` with `2>&1`. The sweep itself rewriting every session's last
  drawer each run is tracked separately on #2722 (proposal B).
- **distill check: every channel journal, terminal failures split by owner (#2720 follow-up).** `ccc-distill-check.sh` counted only the journal `BOT_DATA_DIR` selects, which outside a bridge session is the Telegram data dir. It now lists every `distill-journal`/`danso-distill-journal` under the same locations as `ccc-memory-check.sh` (`.provider_neutral.journals[]` with `owner`, `health_age_seconds`, and ready/retryable/done/terminal counts) and reports `.provider_neutral.live_terminal` and `.orphaned_terminal`. Ownership uses the shared `ccc_check_distill_journal_owner` helper in `claude/hooks/lib/distill-journal.sh` (`live` when the frontend's `health.json` is at most `CCC_CHECK_JOURNAL_LIVE_SEC`, default 3600 s, old; `override` under `CCC_DISTILL_JOURNAL_DIR`); `ccc-memory-check.sh` now calls the same helper. Existing single-journal fields are unchanged. Read-only, body-free.
- **memory check: every channel journal, orphaned leftovers apart (#2720).** `ccc-memory-check.sh` inspected one distill journal chosen from `BOT_DATA_DIR`, which only a bridge session inherits; from ssh/cron/fleet sweeps it fell back to `~/.telegram_bot`. On 2026-11-09 that hid 7 `extraction_terminal_failed` jobs in one node's live hande journal, while retired Telegram journals nobody prunes showed `degraded`. The check now reports `.writeback_journals` (every `distill-journal`/`danso-distill-journal` under `BOT_DATA_DIR`, `~/.telegram_bot`, `~/.ccc-matrix`, `~/.ccc-hande`, `$PROJECT_ROOT/.telegram_bot`) with per-journal `owner` from the frontend's `health.json` age (`live` ≤ `CCC_CHECK_JOURNAL_LIVE_SEC`, default 3600 s; `orphaned`; `override` under `CCC_DISTILL_JOURNAL_DIR`) and a node rollup; orphaned leftovers are `status: orphaned` with the raw verdict in `queue_status`. `.writeback_queue` gains the same three fields and is otherwise unchanged. Text output adds one line per journal. Read-only, body-free.
- auto-distill no longer parks finished sessions when the extractor CLI cannot authenticate (#2714). On 2026-10-28 one node's Piri engine exited rc=3 with an xAI OAuth `invalid_grant` for twelve days; the failure was counted as a model-quality failure (`model_exit_3`), so every session was dead-lettered after three ticks, the cause was cut away, and nobody was told. Auth patterns (`invalid_grant`, OAuth refresh failures, HTTP 401/403, invalid API key / `/login`, unauthorized, expired tokens) now classify as a transport failure (`model_unavailable`) — spending the 48-tick transport budget and opening the per-run circuit breaker instead of the quality budget — and Claude `is_error` envelopes with auth text do the same. A transport reason carries one fixed, body-free cause token (`auth_invalid_grant`, `auth_oauth_refresh`, `auth_401`, `auth_403`, `auth_invalid_key`, `auth_unauthorized`, `limit`, `network`, or the existing `error_envelope`/`no_model_usage`/`exit_N`/exception name), recorded as `cause` in the watermark failure state, the `extract_fail`/`dead_letter` audit rows and the run summary; CLI text is still never kept. A run that tried and extracted nothing extends a streak in `~/.hermes/state/auto-distill-health.json`; after `CCC_AUTO_DISTILL_ALERT_RUNS` consecutive such runs (default 6 ≈ 3 h, `0` disables; idle runs neither extend nor reset it; an engine-selection failure counts) one `AutoDistill` owner notice (`tier=notice`) is queued on the bridge push spool, and one recovery notice follows the first successful extraction. Parked sessions are reprocessed with the existing one-shot `--revive-dead-letters` (#1831). The non-zero-exit limit/network suffix changes from `exit_N` to `limit`/`network`; the persisted `reason` stays `model_unavailable`.
- `detached_jobs.py` completion notices now carry a fleet-alert tier, and scheduled jobs work on non-root nodes (#2710). The spool record had no `tier`, so every notice was `info`: held for the next 09:00 KST digest and never mirrored to 「한데」 on its own — a job ending at 09:30 was read the next morning. `notify` and `schedule` take `--tier info|notice|action|critical` and `--fail-tier` (used for a non-zero exit); `schedule` defaults to `notice`, bare `notify` keeps `info` and its usage now says so. `schedule --user` launches `systemd-run --user`, records `scope=user`, and warns when `loginctl` reports `Linger=no`; the sweep asks `systemctl --user` for `scope=user` rows (also `register --user` for hand-made user units), so an armed user timer is `running`, not a false `lost`. A non-root system `systemd-run` authentication failure now suggests `--user`. `--result-file <path>` appends the job's last non-empty result line (whitespace-collapsed, ≤280 chars) to the notice. `bridge-safe-detached-run` Step 2d documents both traps.
- **New skill `code-graph` (stage 1, Python): a local static call/import graph for jinwon-int repos (#2707).** `skills/code-graph/scripts/code_graph.py` uses only the standard-library `ast` module (no third-party packages, no server). `build <repo>` writes one JSONL per commit under `~/.cache/ccc-code-graph/` (module/class/function nodes; imports/defines/calls edges, each with `path:line`), and `callers`, `callees`, `imports-of` and `impact` (reverse-dependency files, depth 2 by default) answer from it as a table or `--json`. `calls` edges are tagged `exact` only when lexical scope or an explicit import resolves to one definition; everything else is `name-match`. Builds are opt-in (`.ccc-code-graph.toml` or `--repo`), refused for an origin outside `github.com/jinwon-int/*`, and refused on a dirty tree unless `--worktree` (then the cache key carries a content hash). Files with syntax errors are skipped and listed. Stage 2 (tree-sitter languages) and the sourcebundle hook are separate.
- **Merged worker-procedure docs no longer wait for a broker deploy to reach reviewers (#2705, owner decision A).** New opt-in `CCC_SKILL_PROMOTION_PROCEDURE_DOCS_DIR`: the review and revise worker procedures (`docs/skills-intake-review.md`, `docs/skills-intake-revise.md`) are read from that a2a-nexus clone instead of `CCC_SKILL_PROMOTION_A2A_NEXUS_DIR`, while `scripts/a2a-dispatch-round.mjs` stays on the broker checkout. Unset, nothing changes. Each live collect fast-forwards the clone first (`fetch` + `merge --ff-only @{u}`); a missing repo, failed fetch, dirty tree or non-fast-forward keeps the previous tree, never blocks the collect, and writes one deduplicated `a2a-procedure-docs` ledger row (`docs_not_git`/`docs_fetch_failed`/`docs_dirty`/`docs_not_ff`; a head change writes `updated`). With the clone set, a review procedure whose `Rubric version:` mark differs from `_INTAKE_RUBRIC_VERSION` is refused as `dispatch_docs_rubric_mismatch`. Every `a2a-dispatch` and `a2a-revise-dispatch` row now records `procedure_doc`, `procedure_sha256` (16 hex), `procedure_source` and, for a git checkout, `procedure_commit`. Field case 2026-11-06: a2a-nexus#2508 merged, the publisher kept reading the deploy checkout pinned at #2468. New suite `scripts/ccc_skill_promotion_procedure_docs_test.py` (wired in `validate-harness.sh`).
- fleet-bridge-watch's doctor sweep (`CCC_FLEET_DOCTOR=1`) now inspects nodes whose Telegram bridge is retired (#2703). Since #2343 the probe answered `RETIRED` and stopped before the doctor, so with 11 of 12 nodes retired the 2026-11-06 sweep checked one node — and the #2659 MemPalace `index-diverged` node was among the skipped. A retired node is now inspected as the probing account: `ccc-doctor` against its `~/.claude` and `ccc-memory-check.sh --json`, from the harness its `~/.claude/self-update.repo` names, else `~/ccc-node` or `/opt/ccc-node` (same ownership/permission check as a prepared runtime's install reference; no guess replaces a failing reference). The reference itself is now read for integrity, not privacy — owner root or the inspected account, no group/other write, no symlink — so the 0644 `self-update.repo` most nodes carry is accepted (the first live dry run found it rejected on every VPS node, leaving them uninspected); this also applies to a prepared runtime's reference, and preparation receipts stay owner-private. Doctor drift is `DRIFT <node> doctor_exit=<n> retired=<marker>`, a confirmed memory streak `DRIFT <node> memory=<state> sweeps=N/M retired=<marker>`; otherwise the `RETIRED <node> marker=<m>` line stays, with a `memory-pending:`/`memory:unknown` note, or `doctor:<reason>` when no usable harness exists (never a failure). Plain and `--light` runs are unchanged. Rollout: 11 nodes enter the doctor sweep at once, so the first sweep may surface previously hidden drift.
- fleet-alerts: action/critical alerts and their re-notify rows end with an `[답변 필요] 하나만 선택` block (`1. ok <id>` / `2. hold <id>`), so 「한데」 renders ok/hold as a tap-to-choose card; the reply parser also takes the card's single `1. ok <id>` line (Matrix and Hande senders alike). The `body_with_id` slack grows to 256 bytes so a near-limit alert still fits the prefix and block (#2700).
- **Skill promotion no longer voids a valid revision because a long public documentation link looks like a token (#2694, owner decision A).** The `possible-token` re-gate now also masks `http(s)://` URLs on a fixed allowlist of public docs hosts (`_PUBLIC_DOC_HOSTS`: caddyserver.com, developers.cloudflare.com, docs.docker.com, docs.github.com, docs.haproxy.org, docs.python.org, kubernetes.io, man7.org, nginx.org, www.freedesktop.org, www.gnu.org) when the host is exact (no userinfo, port or longer lookalike host), there is no query, fragment, percent-escape or `+`, and every path segment is shorter than 40 characters and reads as a word. Any other URL — webhooks above all — is still scanned, as #2371 decided. Field case 2026-11-06: fleet-skills#617's round-2 revision rejected for a `docs.docker.com` CLI reference link (40-char run). New suite `scripts/ccc_skill_promotion_doc_url_mask_test.py` (wired in `validate-harness.sh`); fleet-skills `scripts/validate.py` carries the same list and expression.
- `mempalace-refresh.sh` now records the index consistency after every successful sweep (#2693): it runs the read-only `mempalace repair-status` (bounded by `CCC_NUNCHI_MEMPALACE_REPAIR_STATUS_TIMEOUT_SEC`, default 30 s) and writes `index_status: {state: ok|diverged|unknown, sqlite, hnsw}` into `mempalace-refresh.status.json`, classified by the installed `hooks/ccc_memory_probe.py` `parse_repair_status` that `ccc-memory-check.sh` already uses. A node's refresh status said `state=ok` for nine days while 80% of its HNSW index was missing (#2659). The #2336 flush-lag `OK` records `ok`; a missing parser, failing or hung `repair-status` or unparseable output records `unknown` and never fails the refresh; the report body is never stored. `ccc-memory-check.sh --json` projects it as `mempalace.refresh.index_status` and reports a recorded `diverged` as the existing `index-diverged` reason (so the #2692 doctor-sweep `MEMORY` column picks it up unchanged) when the live read is inconclusive — once, and never over a fresher live `ok`. Audience-scoped Piri lanes, which have no live per-scope read, count it as `refresh_index_diverged` and degrade with `index-diverged`.
- **`scripts/fleet-ssh-mesh.sh verify` warns when a fleet alias is also defined outside the managed block (#2687, proposal 5).** After the N×N check, `verify` reads each reachable node's `~/.ssh/config` (read-only) and prints `VERIFY-WARN <node> ~/.ssh/config:<line>: Host '<alias>' is also defined outside the managed block, ...` for every `Host` pattern outside the `SEOYOON-FLEET-MESH` block that names an alias the block defines. The line says which definition `ssh` uses: an entry before the managed one wins for every option it sets; an entry after it is shadowed for the options the block sets, while its `IdentityFile` lines and options only it sets (e.g. `ProxyJump`) still apply. Warnings do not change the exit status, which stays the N×N result, and no file is modified. Understood: keyword case, leading blanks, `Host=name`, several patterns per line, quoted patterns, trailing comments; names compare case-sensitively as in `ssh`. Not reported: wildcard and negated patterns (`Host *`), `Match` blocks, `Include`d files. A config with unbalanced markers or one that cannot be read gets one `alias check skipped` warning. This is the detection half of proposal 5; removing the old alias entries on the nodes is not part of this change. Docs: `docs/fleet-ssh-mesh.md`.
- **`scripts/fleet-ssh-mesh.sh`: fleet SSH mesh provisioning in the repo, with an external node table (#2687, proposals 1–2).** The per-node-key full-mesh script (`collect|scan|build|push|verify`) now lives in `scripts/` with a hermetic test suite. The node list moves out of the script into `${CCC_FLEET_SSH_NODES:-~/.config/ccc/fleet-ssh-nodes}` (`name port user [host]`; `--nodes FILE` overrides); a node without `host` is resolved from `tailscale status --json` at run time, and a missing, ambiguous or malformed entry stops the run before any remote action. Same managed-block markers as the earlier copy, so deployed blocks are replaced, not duplicated. New: `push --dry-run`, backups that are never overwritten, refusal to rewrite a file with unbalanced markers, `build` refusing a partial collect/scan unless `--allow-partial`, non-zero exits on node failures. Private keys still never leave their node. Docs: `docs/fleet-ssh-mesh.md`.
- gh-pr-flow skill (both the Claude and Codex copies) corrects the merge-queue section (#2685): `gh pr merge --delete-branch` is **not** refused on a queued repo — gh enqueues and deletes the head ref in the same second, closing the approved PR unmerged (a2a-nexus#2500, 2026-11-06); never call `gh pr merge` on a queued repo, land with the GraphQL `enqueuePullRequest` only, and recover with re-push → `gh pr reopen` → enqueue. Also documents that an enqueue made with the repository `GITHUB_TOKEN` starts no `merge_group` workflow runs, so the PR waits as `AWAITING_CHECKS` until the queue drops it (a2a-nexus#2501); diagnose with `gh run list --event merge_group` and re-enqueue as a user.
- **Doctor: last span-rollup tick (#2684).** `spans-rollup.py` exits 0 and delivers nothing on an idle day, so neither the wiki queue nor the 09:00 digest could tell a quiet node from a `--spans` cron line that had stopped firing. Every non-`--dry-run` run now overwrites `$CCC_STATE_DIR/spans-rollup.status.json` (0600, mkstemp + `os.replace`; `schema`, `finished_at`, `ok`, fixed `result_code` `queued` / `already-queued` / `no-spans` / `sanitizer-unavailable` / `crashed`, `date`, `node`). The write is best-effort: a failure warns on stderr and never changes the exit code, and a crash is recorded before it re-raises. A new read-only doctor row, `spans-rollup tick`, reads it when the cost-ledger block has a spans-rollup line (using the state dir baked into that line): no line → `정상` not installed; no file → `경고 rollup-status-missing`; `ok: false` → `경고 rollup-failed; result=<code>`; `finished_at` older than 36 h → `경고 rollup-tick-stale` (`CCC_DOCTOR_SPANS_ROLLUP_MAX_AGE_HOURS`, `0` disables); symlink / oversized / malformed → `경고`; unreadable → `수동필요`. Only fixed tokens and numbers from the file are printed. New suite `scripts/ccc_doctor_spans_rollup_tick_test.py` (validate-harness); `scripts/spans_rollup_test.py` covers the receipt.
- **Span rollup: cost-ledger cross-check buckets turns by end time (#2684).** `spans-rollup.py` compared start-bucketed turn spans against ledger rows stamped at turn end (`ts`), so a turn crossing midnight counted on different days on the two sides — a one-turn drift that breached the < 5 % target on quiet days (live: yukson 5.88 %, gwakga 7.76 % on 2026-11-16, both from a single 23:58–00:02 turn). The cross-check now uses turns that *finished* in the KST day (`start_ts + duration_ms`, new `read_ledger_turns` reading one lookback day) and reports `turn_basis: "end"`; the day rollup itself (totals, tools, models, read stats) stays start-bucketed. Replayed on real spans from 5 nodes × 4 days: every day within target (yukson/gwakga 11-16 → 0.0 %). Two new tests in `scripts/spans_rollup_test.py`.
- **Daily span rollup (#2684 slice 3).** New `scripts/spans-rollup.py` summarises one KST day (default yesterday, `--date`) of the bridge span ledger (`.telegram_bot/spans/`, both overlapping UTC files): per tool calls, error rate and p50/p95 `duration_ms`; per model turns/tokens/cost; turn status/outcome/`error.type`, `ccc.skill` counts when present, and `kind=a2a` top-5 failure classes only when such spans exist. Turn totals are cross-checked against `.telegram_bot/usage-cost-ledger.jsonl` (turns, input excl. cache, output, cost) with a discrepancy % per metric and the < 5 % target. Every span passes the canonical `span_ledger.sanitize_span` allow-list first (loaded by path; exit 4 and no delivery if unavailable), so only aggregates and allow-listed identifiers are emitted. Delivery: one `metrics/span-rollup` entry in the human-gated `wiki-candidates.md` queue (idempotent per date+node) and one owner-only `tier=info` push-spool record (`event=SpansRollup`) for the fleet-alerts 09:00 KST digest, whose file name is recorded in the entry; `--no-digest`, `--dry-run`, `--json`. Missing dir, empty day and corrupt lines exit 0 (empty day delivers nothing). Scheduled by the new opt-in `install-cost-ledger-cron.sh --spans` line (03:41 KST, materialized in the install record). New suite `scripts/spans_rollup_test.py` (ci.yml python-lint).
- fleet-matrix-watch reports a Matrix frontend retired on purpose as `RETIRED <node> channel=matrix reason=frontends` instead of `DOWN … reason=no-process` (#2682). It needs both: the probing account's `~/.claude/frontends` exists and does not name `matrix` (same parse as the Telegram marker), and nothing would autostart the unit (no systemd system or user `*.wants/ccc-matrix-bridge.service`, and the Termux runit service is absent or has a `down` file). A list that names matrix, no list, or a half-done retirement whose unit is still enabled stays `DOWN`. RETIRED is not a failure, and an open alert closes as `RECOVERED … now=RETIRED`. On 2026-11-06 the passed sogyo retirement canary paged `NEW DOWN sogyo channel=matrix`.
- `scripts/bridge-idle-gate.py` (#2677): an MCP server registered through a shell wrapper (`bash /usr/local/bin/wiki-agent mcp-serve`, `bash -c "npm exec chrome-devtools-mcp"`) is no longer counted as a tool command. It is a shell whose parent is the provider CLI, so the #2567 rule kept the gate `busy` for as long as the provider session lived, even with no turn running, and gated restarts were deferred indefinitely (two fleet nodes, 2026-11-05). The exception covers only provider-parented shells without the shell-snapshot wrapper that run one simple command (no shell control characters) naming an MCP server (`mcp-serve`, `mcp-server[-*]`, `mcp-*`, `*-mcp`, `*_mcp`); snapshot-wrapped Bash-tool commands and background watchers such as `bash -c "sleep 600"` still count.
- **Fleet alert re-notify now repeats until answered, waits out the night, and stops on recovery (#2674).** An `action`/`critical` alert is re-notified up to 3 times — 15 min, 1 h and 4 h after its Matrix receipt (`⏰ 재통지 k/3 #id …`, `남은 재통지 N회`) — instead of once; `ok/hold <id>` stops the chain as before. A 2nd/3rd re-notify due 00:00–07:00 KST waits for 07:00 and the 3rd keeps its 3 h gap after the 2nd (the 1st is never deferred). Senders can now end a chain explicitly: an alert text line `@fleet-alert opens=<key>` / `@fleet-alert resolves=<key>` is stripped from what the rooms show, and a `resolves` key gives every open alert *of the same node* with that `opens` key a `resolved` receipt; a resolution-only alert is never re-notified. `fleet_watch_state.py` emits `fw:<node>:<channel>:<abnormalSince>` for NEW/STILL (opens) and RECOVERED (resolves); agent-cron alarms emit `ac:task|node|dead:<id digest>:<alertedAt>` and their "cleared" notice resolves it. Existing queues need no migration (the #2413 single `renotify` receipt counts as the 1st); `receipt_view` adds `renotify_count` and `resolved`.
- fleet-hande-watch no longer reports every empty answer as `UNREACHABLE` (#2673): only an ssh transport failure (exit 255) is `UNREACHABLE <node> channel=hande`; a probe that ran out of time is `UNVERIFIED … inspection=probe-timeout` and one that died without output is `UNVERIFIED … inspection=probe-error rc=<n>` (UNVERIFIED confirms over 3 runs instead of 2). The per-attempt limit goes from 10s to 20s and is set with `CCC_FLEET_HANDE_TIMEOUT` (1–30). On 2026-11-06 the T2 watcher (RTT ~340 ms) needed 7.5–12.2s for this probe against a healthy node, so gongmyoung flapped `UNREACHABLE` for 42–45 min four times in two days.
- **wiki-record / wiki-log: insert new operating-log entries on a line-anchored match, never a first-substring match.** The `pages/log.md` digest quotes the heading pattern mid-line (`` `## [LOG-YYYYMMDD-<node>-<seq>]` ``), so a node that located "the newest heading" with `str.index('## [LOG-')` spliced its entry into the digest twice on 2026-11-05 (#2671; seoyoon-family-wiki #9254, then again after the #9273 repair; fixed by #9273/#9276). The skill (Claude + Codex) and the `/wiki-log` command now give a `re.search(r"^## \[LOG-", text, re.M)` insertion snippet, warn against substring matches, and require the log diff to be additions only with the digest lines unchanged before `wiki-agent pr`.
- **agent-cron alarms when a due task keeps skipping on a dead holder's lock, and the periodic watches get a lockTimeoutSec (#2669).** A same-boot run lock is never stolen, and a `locked` skip is not a failure, so nothing fired when a package upgrade TERMed `ccc-agent-cron.service` mid-run on a fleet node (2026-11-05 06:21 KST): `fleet-watch-15m` skipped 16 due runs over 4.5 h in silence. `scheduler --execute` now counts, per distinct `scheduledAt`, enabled due tasks skipped for a lock with `holderAlive=false`; after 3 (`CCC_AGENT_CRON_DEAD_LOCK_ALERT_AFTER`, 0 disables) it spools one owner alarm (`dead-lock=threshold`, tier `action`, with the holder run id and release command) and one `dead-lock=recovered` info notice once unblocked. It ignores the task's `notify` and `failureAlertAfter` (the watches set that to 0). Counters live in `failure-alarm.json` `deadLocks`; nothing is released automatically; dry-run modes only expose `holderAlive`. Docs: rule `lockTimeoutSec = 2 × timeout-sec, ≥ 600`, install examples updated (`fleet-watch-15m` 1800, `a2a-broker-worker-watch` 600) and `agent-cron.sh edit … --lock-timeout-sec` for nodes that already run them.
- **self-update re-checks the idle gate right before restarting, so a turn admitted mid-update is no longer killed (#2667).** The gate used to run once, before fetch; setup, installer re-apply and prepare then took seconds to minutes, and a turn admitted in that window was SIGTERM-killed by the restart (a fleet node, 2026-11-04 rolling update: gate ok 17:51:44 KST, 「한데」 turn 17:51:50, `ccc-hande-bridge` stopped 17:51:57 → owner saw `worker_gone`). The bridge and A2A worker gate now runs again before the first restart, after one bridge reporting interval when a gated health file exists (`CCC_SELF_UPDATE_PRE_RESTART_SETTLE_SECONDS`, default 11, 0..60). Busy → no restart, activation recorded as `restart-deferred-busy` (audit `activation-deferred`, `deferred_stage:"pre-restart"`), exit 8. The next tick sees that record although HEAD equals the installed marker and resumes like an install drift instead of reporting up-to-date; the deferral cap counts from the record's `started_at`. `--force` and a cap-exceeded first gate skip the recheck.
- **The Termux MemPalace installer pins MemPalace 3.12.0 and upgrades in place from either previous managed pin, 3.10.0 or 3.11.0 (#2662).** The default and only accepted `CCC_TERMUX_MEMPALACE_VERSION` is now `3.12.0`, the managed freeze carries `mempalace==3.12.0`, and `upgradable_from` lists `3.10.0 3.11.0`, so a node one or two pins behind lands on the current pin in one run under the existing rule: the installed lock must differ from the managed freeze only in its `mempalace==` line, otherwise the run fails closed. 3.12.0 declares the same dependencies as 3.11.0 and only raises `requires-python` to `>=3.10`; the Debian 12 guest runs Python 3.11. The memory probe accepts `3.12.0` as a managed Termux pin, so an upgraded node does not read `error` (#2514 contract). After the upgrade, the first sweep re-reads every source once while reusing stored vectors, and `hallways.json` moves into `hallways.sqlite3` (upstream 3.12.0 notes).
- fleet-bridge-watch's doctor sweep (`CCC_FLEET_DOCTOR=1`) now also reads `ccc-memory-check.sh --json` on every node (#2659) and fails a node as `DRIFT <node> memory=degraded:<component>.<reasons> sweeps=N/M` once nunchi or MemPalace has stayed degraded/error for `CCC_FLEET_MEMORY_CONFIRM` consecutive sweeps (default 2). The doctor reports memory degradation as a non-fatal 경고 and the sweep kept only its exit code, so a node's MemPalace index sat `index-diverged` (80% of vectors missing) for nine days with zero alerts. Below the threshold it shows as `OK (…, memory-pending:<state> 1/2)`; `off`, `optional` (Termux) and the modelled flush-lag `OK` (#2336) never page, and a missing or failing memory check is `memory:unknown`, never a failure. Streaks live in an owner-only TSV, `CCC_FLEET_MEMORY_STATE` (default `~/.claude/state/fleet-watch/memory-degraded.tsv`); an unusable one confirms on first sight instead of going quiet. The doctor per-node ssh budget grows from 90s to 110s for the check's 20s cap.
- **A revise round whose result cannot be republished no longer strands the intake PR (#2657).** `_ARBITRATION_TERMINAL_REVISE` now includes `publish-failed` (the revised tree was refused on republish, e.g. `description_trigger_missing`) and `unchanged` (the reviser returned the same tree), so the arbitration sweep treats them as `revise_failed` like `failed`/`invalid`. Before, they fell through to "nothing to do" — `revise_stuck` only fires when no revise was dispatched — and fleet-skills#654 sat open for six days although its revise task had succeeded on the broker in two minutes. A new test reads every `a2a-revise-result` record literal in the publisher and fails if any written status is left unclassified.
- **A CI-red intake PR no longer waits forever (#2656).** A `dispatch_ci_not_green` skip now records `pr`, `head_sha` and `ci` (`failure` = the `skills` check completed red, `pending` = not done or unreadable) and is written once per `(pr, head, ci)` instead of every 15-minute retry (1,098 identical rows for three PRs in nine days); the first `failure` row sends one `SkillIntakeCiRed` push-spool notice. Known-red heads go last in the 3-slot redispatch window so they stop starving newer intakes, and the new `_sweep_ci_red_intakes` closes an open intake PR whose head has been red for `CCC_SKILL_PROMOTION_CI_RED_CLOSE_DAYS` (default 3, `0` off) after one more live check read — `a2a-intake-ci-red-closed` (`archived:ci-not-green`) plus the CLOSED state row. Validation failures are never bypassed; a reviewed, changed or already-closed (owner may reopen) head is left alone; pre-#2656 skip rows do not age a PR.
- skills: `scheduled-verification-with-session-fallback` adds two rules for the scheduled check itself. System units run with `HOME` unset, so a literal `$HOME` path breaks only the local node's row (it reads as `none`/`0`, not an error): set `Environment=HOME=` or `export HOME`, with a one-line probe. A chat/spool notification is not delivery: the script posts the verdict to its tracking issue, or the next session gets a pending-publish line in `working-state.md`. One-shot units disable themselves after running, and a disabled unit's tracking issue is read before re-enabling it. Field case: a fleet re-check ran on time and passed but was never posted, and its local row read `t0=none` (#2646).
- **SessionEnd skill drafting and the nightly autosave sweep now share one regrowth ledger, so a transcript is drafted once instead of twice (#2642, #2239 follow-up b).** The 2026-11-03 six-node measurement found 17 of 68 weekly pending drafts (25%; 17/79 the week before) were the same session drafted by both the `sessionend` hook and the sweep's `manual` pass — the hook never read or wrote `skill-autosave.seen`, so the sweep saw an unprocessed transcript, and a session the sweep had drafted mid-flight was drafted again when it ended. `skill-review.sh` now records `<session>\t<ts>\t<size>` in that ledger after a hook-triggered review finishes (any staged count; not after an extraction failure), which the sweep's existing regrowth check already honours, and skips a hook-triggered review when the ledger holds the session at less than `CCC_SKILL_AUTOSAVE_REGROWTH_BYTES` (16 KiB) growth, logging `skip reason=already-drafted`. The `manual` trigger is exempt (the sweep keeps its own bookkeeping; an operator's manual call always runs), the check runs after the cooldown so existing cooldown behaviour is unchanged, and `CCC_SKILL_REVIEW_LEDGER_DEDUPE=off` restores the independent paths. Expected effect on pending inflow: about −25% with no quality loss. Tests cover both directions, the exemption, the opt-out, and the sweep honouring a hook-written row.
- **New read-only `scripts/ccc-skill-lineage-report.py` regroups the skill-promotion ledger by intake lineage (#2641, #2239 follow-up a).** The #2239 second verdict (2026-11-02) found that 48 of 56 weekly `revise` verdicts were first reviews and 35 of 41 `approve`s were republished PRs: the pipeline converges as revise → `a2a-revise-result` → republish → approve, so the verdict-level revise share counts rounds, not outcomes, and the "<40%" target was unreachable by design. The report joins `a2a-verdict` rows (via the `skills_intake_review-pr<N>-<node>-<stamp>` task id) with the `a2a-intake-superseded` and republished `a2a-revise-result` links into lineages, cohorts them by first consumed verdict in `[--since, --until)`, and prints the replacement metrics — final approve rate (decided / all), mean rounds, first-review approve rate, outcome split (approved / rejected / dropped / in_progress), per author node — next to the old `legacy_revise_ratio` on the same window so the two can be compared. `malformed` / `infra_failed` verdicts are excluded from rounds and listed separately, as the #2239 comments did. `--json` includes every lineage. Stdlib only; never writes.
- **Relative-mode past-tense incident offsets are demoted to low confidence as `past-event-offset` (#2635).** Incident forensics such as family-messenger#616 "보충이 15시간 뒤에야 일어났고" said how long something already took, not when a test ends, yet reached the owner notice as high. A relative term now gets the new reason when a past-tense predicate (`일어났고`, `걸렸다`, `였다`, `이었습니다`, `했습니다`, …) follows it within 25 characters in the same clause. Like the other wording rules it never applies when the paragraph names an observation, and every unquoted term must be explained. Future windows such as "배포 48시간 뒤 재확인", "24시간 뒤 판정하겠습니다", "24시간 뒤 에러가 없었다면 승격" and "48시간 뒤 정상화됐는지 확인" stay high.
- **Relative-mode clock glosses and generic distributive durations are demoted to low confidence (#2635).** `anchored-clock-gloss`: a term that only glosses a month-day clock time next to it (family-messenger#616 "다음 보충은 **10-31 11:27:19**(약 15시간 뒤)") is low; `10-31 11:27(15시간 뒤 재확인)` and an offset with no adjacent clock stay high. `_dates_in` is unchanged. `generic-duration`: a `씩` term in a "can/could" clause (ccc-node#2659 "장애가 며칠씩 조용히 이어질 수 있습니다") is low; "며칠 뒤 판정" and "며칠씩 관측할 수 있습니다" stay high. Both follow the observation-word guard.
- **`scripts/memory_guard_observe.py`: per-restart memory-guard observer (#2633 a).** A one-shot `memory.peak`/`memory.events` read keeps only what the cgroup has counted since it was created: self-update restarts drop earlier cycles, and a stop that leaves unit processes behind reuses the cgroup so the counters span restarts (sogyo/hande showed the same `1.9G memory peak` on four consecutive stops, 2026-11-01). The read-only observer reports, per `ccc-*bridge*.service` (or `--unit`): per-stop peak/swap peak from the journal `Consumed … memory peak` lines with the count of processes that survived each stop, whether the current start reused the cgroup, `memory.events` growth since the previous run (`--state-file`, keyed by `ControlGroupId`; a recreated cgroup resets the baseline), and PSI `memory.pressure` some/full avg300. Verdict from the delta and oom-kill, not from a PID change: FAIL on max/oom_kill growth or a journal oom-kill, WARN on high growth, an inactive unit, peak or cycle peak ≥ `--warn-pct` (80) of `memory.high`, or PSI some avg300 ≥ 10. Exit 0/1/2/3 = PASS/WARN/FAIL/UNVERIFIED. Numbers and counts only — journal text is never echoed.
- **agent-cron owner notifications keep container image references readable (#2624).** The long-token-run backstop masked `ghcr.io/<org>/<repo>`, so image drift/deploy alerts read `[REDACTED_CREDENTIAL]:1.2.3` and lost which image they were about. Image references now get the same narrow exemption as paths, GitHub links and `name=version` pairs: an exact registry host allowlist (`ghcr.io`, `docker.io`, `quay.io`, `registry.k8s.io`, `gcr.io`, `public.ecr.aws`), lowercase `[a-z0-9._-]` segments each under the 24-char run threshold, and the reference must end at its tag, digest or the run boundary. Other or look-alike hosts, over-long or uppercase/`+`/`=` segments, trailing blobs and `@sha256:` digests stay masked.
- **policy: conditional bundled approval for merge → pilot → fleet chains (#2617).** `gh-pr-flow` gains a "Conditional bundled approval" section and `CLAUDE.md.template` a pointer to it: one owner phrase (`<n> 묶음 승인`) can authorize a pre-declared chain — exact-head cross-account review + merge, then deploys built from the resulting `main` that carry an idle gate, backup and automatic rollback — with a machine-checkable pass condition before each later step. The bundle stops (and the agent asks again) on a moved head, a failed or unreadable condition, any `ROLLED_BACK`, an unlisted target, 24 h elapsed, or an owner `hold`/`중단`; a no-change `ABORT_BUSY` retries within the bundle. The template's Fresh Approval Required items, external-author PRs, broker/Gateway restarts and owner-observation-only gates are never bundled. It is a conversational owner approval, outside the a2a-nexus#2317 delegated-approval matrix, and does not lower its L3 set. Also states how a pasted-back option reads: exactly one option selects it; several exclusive options or a bare conditional sentence is not an approval. Motivation: family-messenger#635 needed three separate approval round trips (merge, pilot, fleet); CI completion → merge waits measured at median 19–26 min, p75 50–167 min.
- **ops: `ccc_owner_queue.py --digest` — the owner queue in the 09:00 KST fleet-alerts digest (#2617 decision 2).** Adds one owner-only `tier=info` push-spool record (`event=OwnerQueue`, 0600, atomic rename via `ccc_secure_fs`) that the fleet-alerts relay holds for its daily digest — the same delivery path as `spans-rollup.py` (#2708). Up to three lines: counts (`📋 오너 할 일 N건 — 승인 대기 PR a · owner-action b`), the two oldest items as `repo#number age` (no titles), and the tracking-issue link when `--update-issue` is given. Dry run unless `--apply`; nothing is written when the queue is empty; `dedup` is `OwnerQueue:<KST date>:<node>` (node: `--node`, `CCC_NODE`, `state/node.txt`, hostname). Nothing schedules it — adding `--digest` to a scheduled run is a provider send and needs its own owner approval. 7 new tests in `scripts/ccc_owner_queue_test.py`.
- **ops: `scripts/ccc_owner_queue.py` — one list of everything waiting on the owner (#2617).** Read-only by default: open non-draft PRs that are green on every reported check but neither approved nor change-requested (an empty `reviewDecision` counts — fleet policy needs owner approval for every merge), plus open issues/PRs labelled `owner-action` (`--label`/`CCC_OWNER_QUEUE_LABEL`), oldest first, de-duplicated, as Markdown or `--json`. Each PR is classified with `gh pr view`, not `gh search prs --checks/--review`: on 2026-11-01 `--checks success` matched 0 of 7 open non-draft PRs and `--review required`/`--review none` matched the same 14. The owner/organisation is fleet data and is never hardcoded (`--owner` or `CCC_OWNER_QUEUE_OWNER`). `--update-issue OWNER/REPO#N` rewrites only the `owner-queue` marker block of a tracking issue and is a dry run unless `--apply`. Delivery to a digest or alert channel is out of scope (provider send, separate approval). First live run: 6 PRs waiting, 5 of them dependency bumps.
- **dev: `scripts/quick-check.sh` — a pre-push signal in ~15 s (#2611).** Runs the new `CCC_HARNESS_PHASE=quick` of `validate-harness.sh` — the same static-phase code path CI runs, with shellcheck and the interpreter-call-site scan limited to files changed since the base ref (merge-base with `origin/main`) and only four measured-slow inline suites skipped (`QUICK_SKIP_SUITES`, each >= 1 s; every other check, tree guards in `*_test.py` files included, still runs) — plus the changelog-fragment check and `ruff` on changed `*.py` when installed. Replaying the heads of the 7 deterministic `harness-ci` failures of 2026-10-26..31 (node-name ratchet x5, stale skill registry x2) fails all 7 locally with the CI messages, against ~3 min to a red static job in CI. `--install-pre-push` adds an opt-in hook (refused in a node's managed checkout, over a foreign hook, or under a custom `core.hooksPath`; it drops git's hook-exported `GIT_DIR` & co. so a push from a linked worktree cannot turn the checks' scratch repos onto the user's repo); `git push --no-verify` bypasses it once. `ccc_script_interpreter_check.py` gains `--paths-from FILE` (NUL-separated). CI is unchanged.
- **CI: `validate-harness` hook tests run on a 6-way shard matrix (was 4) with a multi-run weight table (#2610).** After #2597/#2599/#2601 the four hook-test legs (416–445 s p50 over 10 runs) were the whole `harness-ci` critical path (wall p50 ~455 s); their total work (~1,690 s) put a 4-way floor at ~420 s. Six legs estimate ~282 s each (+~14 s setup), level with `bridge-tests` (~280–300 s). `hook_run_weight` is re-measured as the median over 10 successful runs instead of one run (single-run tables drift: `ccc-doctor` was weighted 95 s against a 115 s median). The required context `validate-harness` is the aggregator job, so branch protection is unchanged.
- **CI: `bridge-tests` runs the bridge suite in parallel with pytest-xdist (#2598).** The job was the harness-ci critical path (~540 s, ~5.5k tests run serially). `pytest-xdist` (and its `execnet` dependency) is added to the hash-locked CI toolchain (`.github/requirements/bridge-ci.in` → `bridge-ci.txt`, regenerated with `scripts/ccc-deps-lock.sh` on CPython 3.11; no other pin moved, the runtime lock is unchanged) and the coverage run uses `-n auto`; pytest-cov combines worker data, so the `fail_under` gate still covers the whole suite (locally 85.58 % both ways; 719 s → ~420 s on 3 cores). Parallel runs exposed a test-isolation leak: runtimes register in the process-global turn-liveness registry on construction, so an unclosed grok runtime leaked into `test_turn_stall`'s empty-registry assertion — hidden in serial runs only by file order. `bridge/tests/conftest.py` now snapshots and restores that registry around every test. A second contention-only race is fixed too: `test_danso_runtime.py::test_interrupt_or_cancel_reaps_child_and_preserves_journal` read the fixture child's pid file as soon as it existed, but the child writes it with `write_text` (truncate, then write), so a loaded run could read `''`; the test now waits until the file holds a number. The first CI run also hit `OSError: AF_UNIX path too long` in the hande socket suites (27 tests): xdist adds a `popen-gw<k>/` level under `tmp_path`, which with CI's `TMPDIR=$RUNNER_TEMP/ccc-tmp` overflowed the 108-byte `sun_path`. A new `short_tmp_path` conftest fixture (built on `tmp_path_factory`, falling back to a 0700 `mkdtemp` under `/tmp`) now backs `tmp_path` in `test_hande_transport.py` and `test_hande_steward.py`. And `test_hande_bot.py::test_transport_verdict_words_the_socket_not_a_sync_loop` set `_health_started = 0.0` to mean "past the 120 s startup grace", which only holds when `time.monotonic()` (≈ host uptime) exceeds 120 s — a fresh CI VM that reached the test sooner (as the faster parallel run did on 3.14) got `wait`; it now backdates from `time.monotonic()` like the matrix health-tick test.
- **CI: the slowest harness shard drops from ~656 s to ~420 s (#2596).** `scripts/ccc-skill-autosave.test.sh`'s danso fixture (`run10`) now pins `CCC_SKILL_AUTOSAVE_SETTLE_SECONDS=15` like every other fixture; without it three draft-bearing reruns each waited the 90 s production settle default (~270 s of a ~350 s suite; locally 356 s → 127 s, PASS=202). `validate-harness.sh`'s `hook_run_weight` table is re-measured from harness-ci run 41161296547 (every suite ≥ 20 s listed), so the LPT split estimates 418–420 s per shard instead of the drifted ~267 s that actually ran 656 / 253 / 337 / 600 s. Test-only and shard-assignment change; no runtime behavior changes.
- `scripts/ccc-self-update.sh` (#2589): `~/.claude/self-update.notify` = `none` no longer swallows failures. A node opted out with `none` suppressed every notice, so five consecutive `prepare-failed rc=3` ticks (2026-10-22..26) reached nobody. `none`/`off` and the new explicit `failures` now mute only the two success notices (update completed `ok-*`, pending activation reconciled `reconciled-*`); every failure, stall, warning, recovery and incomplete activation is still pushed and logged as `notify=pushed mode=<mode> class=alert`. The class is fixed at each call site (`notify` defaults to `alert`), never read from message text. A deliberate full mute is the new `silent` mode, which suppresses alerts too and logs `notify=warning mode=silent` plus a stderr warning on every run. Every suppression still logs `notify=suppressed reason=operator-notify-<mode> dedup=… class=<class>`, and `status` prints the effective mode.
- `scripts/ccc-self-update.sh` (#2589): the `SelfUpdate` record's `node` is resolved as `CCC_NODE` → `$STATE_DIR/node.txt` (#2541) → `hostname -s`, the order the other fleet scripts use. `localhost` and empty values are never used, so Termux nodes stop arriving as `node:"localhost"`; with no real source the record says `unknown-node` and the run logs `notify node=unknown-node reason=no-node-identity` and warns on stderr.
- **ops: `scripts/env-file-guard.py` refuses retiring an EnvironmentFile a unit still references (#2571).** On one node (2026-10-27) a node-local model-switch moved `matrix-opus55-high.env` into `retired/` while `ccc-hande-bridge.service` (whose drop-ins `install-hande-bridge.sh` copies from Matrix) still required it, so its next restart failed and the bridge stayed down 14.7 h. `env-file-guard.py users <path>...` lists every loaded `ccc-*`/`native-relay-*` unit (system manager plus each `--user <name>` manager; `--unit-glob`, `--all`) whose EnvironmentFiles resolve to the path, tagged `required`/`optional`, and exits 1 if any remain; `check` exits 1 for units whose required EnvironmentFiles are missing. Paths only, never env contents; `--json` for scripts. `docs/bridge-ops.md` gains a "Retiring or replacing an EnvironmentFile" procedure.
- **self-update:** the restart-failure owner notice now names every failed unit with one short reason line authored by systemd itself (journal entries pinned to the manager's `_PID` plus `UNIT=`/`USER_UNIT=` for this restart window, falling back to `systemctl show` `result=<Result> status=<n>`), sanitized and capped at 160 chars; failed entries in the audit `services` array gain an optional `reason` key. `CCC_SELF_UPDATE_JOURNALCTL` overrides journalctl for tests (#2570).
- fleet-bridge-watch now also watches the 「한데」 frontend on every node (#2569): `scripts/fleet-hande-watch.sh` sends the body-free `scripts/fleet_hande_probe.py` over ssh (like the Matrix probe) and reports `<node>/hande` rows the 15-minute change-alert state tracks. DOWN for a missing bridge process (gwakga's 2026-10-27/28 14.7 h outage, during which the sweep stayed `page=no`), a missing native bot, unavailable health or a crash loop; DEGRADED for a bot that is not connected, degraded health, or `notice_frames` off (every hande node silently dropped CI/background-completion notices until 2026-10-28); RETIRED (normal) where no hande frontend is installed. Linux system/user units and Termux. `CCC_FLEET_HANDE=0` skips it.
- New `scripts/bridge-idle-gate.py` (#2567): a bridge restart is safe only when health is fresh for the serving PID, no turn or delegated task is active **and** no Claude Code tool command (the `bash -c source …/shell-snapshots/…` wrapper, or a shell under another provider CLI) is alive in the bridge's process tree. `active_requests == 0` alone let restarts SIGKILL background watchers an earlier turn left running (gwakga 2026-10-28), so their completion notices never arrived. Exit 0 idle / 1 busy / 2 undecidable; body-free output; works on systemd (system or `--user`) and Termux/runit (`--main-pid`). The `bridge-detached-self-restart` skill now gates on it before restarting.
- **agent-cron「cleared」(복구) 알림은 `info` 티어로 (#2565).** `AgentCronFailureAlarm` 스풀 레코드는 항상 `tier=action`이어서, "N회 연속 실패 뒤 성공 — 알람 해제" 통지도 15분 뒤 재통지되고 `ok <id>` 회신을 요구했다(2026-10-28 `jrucdx`→`yh07ja`). 결정할 것이 없는 복구 통지는 하루 다이제스트로 간다: `reasons`가 전부 `*=recovered`면 `info`, 하나라도 firing(threshold / class-change / stale)이면 그대로 `action`. 본문·dedup·수신자는 그대로.
- **self-update: serving generation follows the allowlisted frontends (#2558).** `serving_head_since()` no longer reads only `~/.telegram_bot/health.json`: without `CCC_SELF_UPDATE_SERVING_HEALTH_FILE` it checks the health file of every allowlisted frontend (telegram/matrix/hande, legacy single file when none is allowlisted), ignores files whose writer is dead, and reports live frontends on different heads as `serving-generation result=partial` → serving-mismatch. Nodes that retired Telegram (Matrix main) can now reconcile a pending activation instead of staying `identity-unknown` (exit 14) every tick. Also fixes a pipefail/SIGPIPE race in the `status reports the pending activation` test.
- **ops: `scripts/main-model-switch.py` is the canonical main-model switch (#2557).** It replaces the node-local `apply.sh` that left `ccc-hande-bridge.service` pointing at a retired Matrix env file (#2571). It finds every `ccc-*-bridge.service.d/` with a `zzzzzzzzzzzzzz-main-*.conf` drop-in (no hard-coded channels). For each referenced `/root/.config/ccc-main` env file it writes `<channel>-<slug>.env`, changing only `ANTHROPIC_MODEL`, `CLAUDE_CODE_EFFORT_LEVEL` and `CCC_MODEL_LABEL`, and repoints every drop-in that shared the old file, the hande clone of the Matrix drop-in included. It also updates `model` in Claude `settings*.json` and in claude-provider chats of the bridges' `sessions.json`. Every touched file is backed up with a path-only `manifest.json`. An old env file is retired only when `env-file-guard.py users` exits 0, a failing `env-file-guard.py check` rolls everything back, and `--rollback <dir>` undoes a switch. `--dry-run` previews; restarts are opt-in (`--restart`: idle-gated stop → re-apply that unit's `sessions.json` → start, so the bridge's shutdown write-back cannot undo the per-chat update, then `/proc/<pid>/environ` verified). Env contents are never printed. `docs/bridge-ops.md` gains a "Main model switch" runbook.
- **tests:** `phone-browser-mcp.test.sh` (e) waits for the reaper to finish reclaiming (FWD-REMOVE logged, `.reap.*` claim gone) instead of for the `.state`/`.ctl` paths to vanish — `reclaim_stem` moves `.state` to a claim before it removes the phone forward, so the old wait raced on slow runners and evicted unrelated PRs from the merge queue (#2552).
- **`ccc-doctor` reports bridge units without a working memory guard (#2545).** New read-only `bridge memory guard (<unit>)` rows, one per `ccc-*bridge*.service` in the system and user unit directories: 경고 when the #1877 `10-ccc-memory-guard.conf` drop-in is missing, or when it exists but the active unit's cgroup `memory.high`/`memory.max` is still `max` (reload-only apply); 정상 when inactive (applies at next start) or applied. Only `systemctl show` and the cgroup files are read; hosts without systemd (Termux) skip. Test seams: `CCC_DOCTOR_BRIDGE_UNIT_DIRS`, `CCC_DOCTOR_SYSTEMCTL_BIN`, `CCC_DOCTOR_CGROUP_ROOT`.
- **The timed-test relative scan now has its own cron installer and runs next to the expired scan (#2544).** `scripts/install-timed-relative-scan-cron.sh` (dry-run by default, `--apply`, `--remove`) renders one managed entry, marker `# ccc-node:timed-relative-scan`, that runs `timed_test_deadline_scan.py --mode relative --notify LEVEL --exit-nonzero-on-findings` once a day at 09:25 KST against the deadline scan's repos file, logging to `timed-relative-scan.cron.log`, with its own install record and `CCC_TIMED_RELATIVE_SCAN_*` env overrides. `install-timed-test-deadline-scan-cron.sh --mode relative` used to replace the `expired` entry, so no node ran relative mode; it now delegates to the new installer and leaves the expired entry and record alone. ccc-doctor registers the marker (`cron gen timed-relative-scan`), and relative-mode notices point to the new log. The deadline installer's gen stamp changes, so self-update re-applies its recorded argv once.
- **Relative-mode false positives are demoted to low confidence with a reason code (#2544).** The 2026-10-27 audit found 7 false positives in 10 relative findings. `external-author` (non-fleet login), `quoted-term` (term in quotes, inline code or a fenced block), `checkbox-verdict-recorded` (task-list item with a later verdict comment), `operational-wording` ("당분간"), `planning-estimate` ("스파이크(1~2주)") and `process-duration` ("수일 소요", "심사(통상 수일)") stay in the log but leave the high-only owner notice. The wording rules never apply to a paragraph that names an observation (관찰, 관측, 소크, 카나리, soak, canary, …), so a2a-nexus#2395 and family-messenger#404 stay high. One undemoted paragraph keeps an issue high. `gh issue list` now also requests `author`. Expired and followup output is unchanged.
- **Docs: an automated recheck of a timed test must post its verdict, or a verdict draft, to the issue (#2544).** It must also cover every criterion in the booking. The contract is in `docs/timed-test-deadline-scan.md`.
- **setup: Codex `config.toml` web MCP launches are re-pinned from `npx -y` to `node <global cli>` (#2543).** The Claude lane got this through `claude/mcp-setup.sh --web-launch-only` (#2300/#2315), but setup.sh never renders `~/.codex/config.toml`, so seven nodes still launched `npx -y mcp-searxng|firecrawl-mcp` there until a manual pass on 2026-10-27. New `codex/mcp-launch-refresh.py` (stdlib; `tomllib`) rewrites only `[mcp_servers.searxng|firecrawl|context7]` blocks that are exactly `command = "npx"` + `args = ["-y", "<pkg>[@ver]"]`, and only when the runtime user's global install exists (CLI from the package.json `bin`, same rule as `global_cli()`; `npm root -g` resolved for the config owner's HOME with a `~/.local/lib/node_modules` fallback, or `--npm-root`). It edits just those two lines, re-parses and compares the whole document before and after writing (rollback on mismatch), backs up to `~/.claude/state/backups/codex-config.toml.before-mcp-pin-<date>`, never adds a server, installs nothing and never prints config or env values; `--dry-run` names the servers that would change. setup.sh runs it beside `--web-launch-only` (same `CCC_SETUP_WEB_MCP_LAUNCH=0` opt-out and managed-checkout guard; skipped without a `config.toml`; non-fatal).
- **nunchi:** `subject=node` facts no longer land on `observed=unknown` on nodes without a hand-made `state/node.txt` — `_node_name()` now reads `$CCC_STATE_DIR/node.txt`, skips a blank file and falls back to the canonical short hostname (unmapped hosts stay `unknown`); `setup.sh` seeds `state/node.txt` once from `--node`, `CCC_NODE` or the single `CCC_NODE="…"` value in the user's crontab and never rewrites an existing file. Past `unknown` rows are not migrated (#2541).
- **security:** detect agent hijacking via planted `AGENTS.md`/`CLAUDE.md` (download dirs, `/tmp` and other shared ancestor roots), endpoint overrides, unpinned `npx` MCP servers and the known-bad npm `function-color` — shared collector `claude/hooks/lib/agent_trust.py`, new `agent trust` rows in `ccc-security-audit.sh`, a baseline-diff fleet sweep `scripts/agent-trust-audit-fleet.sh` and its hub-only weekly cron installer (`--nodes` required; no roster in the repo, #1451) (detection only; TM-1306 unchanged) (#2538).
- **hooks:** `agent-trust-watch.sh` — non-blocking SessionStart warning when a session would load an untrusted `AGENTS.md`/`CLAUDE.md` (shared ancestor roots such as `/tmp`, download dirs outside git) and SessionStart/PostToolUse warning when endpoint hosts or MCP servers change; mtime fast path, off switch `CCC_AGENT_TRUST_WATCH=0`, TM-1306 unchanged (#2538).
- **`phone-browser-mcp` no longer leaks SSH tunnels and phone `adb forward`s when the wrapper is SIGKILLed (#2529).** Each session now records its stem `$STATE_DIR/<host>.<wrapper-pid>.<local-port>` as `.ctl` (ControlMaster socket) plus `.state` (host, adb serial, phone forward port — written right after `adb forward tcp:0`). At startup, before opening its own tunnel, the launcher sweeps its own host's stems (names in that scheme only, files owned by this uid, never symlinks): a stem whose wrapper PID is gone, or alive but not a `phone-browser-mcp.sh` wrapper (PID-reuse guard via `/proc/<pid>/cmdline`, `ps` fallback), gets `ssh -O exit` (bounded), its socket removed and exactly the recorded forward removed via the phone's adb; sockets without a `.state` (pre-#2529) only get their tunnel closed and phone forwards are left alone. `.state` files are claimed by atomic rename, and kept for a retry when the phone is unreachable. The sweep is best-effort, time-bounded (`PHONE_BROWSER_SWEEP_BUDGET`, default 20 s, `0` disables) and logs to stderr only. A lightweight reaper (the script re-run as `--reap-after`, under `setsid` when available, stdin/stdout on `/dev/null`, log `$STATE_DIR/reaper.log`) polls the wrapper every `PHONE_BROWSER_WATCH_INTERVAL` seconds (default 3, `0` disables) and reclaims the session if the wrapper dies without running its traps; normal cleanup stops it. Normal cleanup itself is now time-bounded and keeps `.state` for the next launch when the phone is unreachable.
- **`install-hande-bridge.sh` reads the checkout off the Matrix unit it clones (#2526).** `/opt/ccc-node` was hard-coded, so `/root/ccc-node` nodes (yukson, gwakga) died at preflight with `has no bridge/core/hande` and were installed through the `CCC_HANDE_CCC_NODE` test seam. The checkout now comes from `WorkingDirectory=<checkout>/bridge`, else the `ExecStart` interpreter path `<checkout>/bridge/venv/bin/python`, else the old default; the banner and the refusal name the path and where it came from (`checkout=… (unit-WorkingDirectory|unit-ExecStart|default|CCC_HANDE_CCC_NODE)`).
- **New `install-hande-bridge-termux.sh` (#2526)** — the Termux (runit, no root) counterpart that the 2026-10-26 rollout did by hand on gongyung/daegyo: clones `~/.local/share/ccc-matrix/run-matrix` into `~/.local/share/ccc-hande/run-hande` (channel `hande`, data/log/session paths under `~/.ccc-hande`, `CCC_HANDE_CONFIG_PATH`/`CCC_HANDE_SOCKET_PATH` for the Matrix config token, every other `CCC_MATRIX_*` token dropped, push off, `CCC_PUSH_SPOOL` dropped, webhook nudge off, relay/nudge env sourcing removed and the relay variables defined empty so `set -u` holds — the daegyo restart loop), writes `~/.config/ccc-hande/config.json` (0600, `socket_mode 0600`, no group), the runit service `$SVDIR/ccc-hande-bridge/{run,finish,log/run}` (`down` with `--no-start`), the socket dir `$PREFIX/var/run/ccc-hande`, and `hande` in `~/.claude/frontends`. Refuses when the serving generation behind `bridge-current` has no hande code. Idempotent, `--dry-run`, hermetic test.
- **`termux-restart-frontends.sh` follows `bridge-current` for `ccc-hande-bridge` too (#2526).** The restart-cmd restarted Matrix only, so after every self-update the hande bridge kept serving the previous generation (gongyung 2026-10-28: two days on `192aef5` behind `f43b29a`, #2536 unapplied). When the hande runit service dir exists — or the frontend list names `hande` — the same restart-when-behind / idle-gate / survive-the-window judgement runs for it after the Matrix step, with its own health file, follower (`--hande-only`) and log label; `--dry-run` and `--verify` cover both; a missing hande service is not an error. Exit 3 when either frontend fails its window.
- **Termux prepare: native-wheel reuse now keys off the native/build-tool lock
  subsets, not the whole lock files (#2524).** A pure-Python bump (#2433
  certifi) changed `bridge/requirements.lock.txt`, so both the
  `termux-prepare-generation.sh` whole-file `git diff` prefilter and
  `termux_prepare.py`'s `lock_sha256` match refused reuse; gongyung then timed
  out on the full native build every tick from 2026-10-22 to 2026-10-26 even
  though its `native.lock.txt` / `build-tools.lock.txt` were byte-identical
  between the two jobs. The receipt now records `lock_subset_sha256` (SHA-256
  of exactly what `lock_subset()` writes: pins plus `--hash` entries of the
  NATIVE and BUILD_TOOLS packages) and `REUSE_MATCH_FIELDS` matches on it;
  `lock_sha256` stays as evidence. A pre-#2524 ready receipt is matched via the
  prior job's own subset files (regular, non-symlink, owner-private, bounded;
  else `reuse_lock_subset_unavailable`). The parser moved to the stdlib-only
  `bridge/termux_lock_subset.py`; the generation script pipes the target's copy
  into `python3 -I -B - --compare-git` as its prefilter (`lock_subsets=equal|
  different|undecided:<why>` in the dry-run/building lines; undecided → no
  reuse). A `reuse_*_mismatch` / `reuse_lock_subset_unavailable` refusal keeps
  the refused dir and retries once as a full build with the remaining budget.
  Other invariants (ready receipt only, toolchain/API/linker match, per-wheel
  digests, `reused_wheels_not_used`) are unchanged.
- **New `phone-browser-mcp`: a phone's real Android Chrome as a stdio MCP browser (#2522).** `~/.claude/hooks/phone-browser-mcp.sh <ssh-host> [--mcp chrome-devtools|playwright] [-- extra args]` creates a per-session `adb forward tcp:0 localabstract:chrome_devtools_remote` with the phone's own adb (no local adb needed), opens a private SSH ControlMaster tunnel to a free local port, and runs the pinned `chrome-devtools-mcp@1.12.0 --browserUrl` (default, with `--no-usage-statistics --no-performance-crux`) or `@playwright/mcp@0.0.83 --cdp-endpoint`. Register with `claude mcp add -s user android-browser -- ~/.claude/hooks/phone-browser-mcp.sh <ssh-host>`. Requires Android USB debugging on (Chrome opens no DevTools socket with wireless debugging alone); when it is off the launcher exits 6 with instructions and never changes the setting. A missing socket with USB debugging on wakes the screen and foregrounds Chrome. Only this session's forward and tunnel are removed on exit/TERM/INT/HUP; every ssh runs with `-n` and all launcher output goes to stderr so stdout stays pure MCP. The screen must be on for screenshots (Chrome renders no frames while it is off); the launcher wakes it once, `PHONE_BROWSER_KEEP_AWAKE=<sec>` keeps waking it. CDP drives the phone's Chrome profile — prefer `new_page` `isolatedContext` (works on Android Chrome) for anything not needing its logins.
- **New `phone-adb` helper: fleet ADB to Android/Termux nodes without per-node key authorization (#2517).** `~/.claude/hooks/phone-adb.sh <ssh-host> <adb args…>` opens (and reuses, one per host) an SSH ControlMaster tunnel to the phone's own adb server (`127.0.0.1:5037`) and runs the local `adb -H 127.0.0.1 -P <port> -s 127.0.0.1:5555 …`, so the phone's already-authorized self-loop key is the only key in play — access equals SSH access, nothing new to approve on the phone and no private key to distribute. Nodes without a local `adb` fall back to running it on the phone over SSH (shell-style subcommands; push/pull/install refused with a hint). Refuses `kill-server`/`start-server`/bare `disconnect`/`reconnect` (they would act on the phone's shared server), adb global options (host/port/serial are managed; use `--serial`), and mismatched local/phone adb versions (a mismatched client asks the server to exit). `--status` / `--close`. Replaces direct `adb connect <phone>:5555`, whose unused authorizations Android revokes, leaving `unauthorized` links and a pending "Allow USB debugging?" dialog on the phone.
- **Skill promotion works again on installed nodes and for collects above 3 PRs per run (#2515).** The #2461 usage gate loaded `curator.py` only from the repo layout, so every installed `~/.claude/hooks/ccc-skill-promotion.py` failed `run`/`status` with `curator_module_unavailable` and staged nothing fleet-wide since 2026-10-22; it now prefers `hooks/skill-review/curator.py` and falls back to the repo path (still fail-closed when neither exists). The remote `export --limit` range was still `{1,2,3}` after #2458 raised `CCC_SKILL_PROMOTION_MAX_PRS_PER_RUN` to 1–8, so a publisher at 6 got `command_failed` from every remote; both now share one ceiling of 8.
- **Bridge external CI waits no longer report green before required checks register (#2507, #2508).** `github_pr_checks` waits judged only the checks visible at poll time, so a poll between the fast CodeQL checks finishing and the main CI workflow registering woke the conversation with "CI green" (ccc-node#2506). The monitor now reads the base branch's required contexts (classic protection + rulesets, cached 10 min) like `ci-watch.sh` (#2200); a missing required context is pending, and when the set cannot be read a green rollup must repeat on 2 consecutive polls. Legacy commit-status `state` values are now read too.
- **agent-cron owner notifications keep GitHub page links readable (#2506).** The long-token-run backstop masked `//github.com/<org>/<repo>/pull/<n>`, so the external-PR watch alert showed `url: https:[REDACTED_CREDENTIAL]`. GitHub page links now get the same narrow exemption as filesystem paths (fixed `//github.com` host, no `+`/`=`, every segment under the 24-char run threshold); SHA leaves, query strings, look-alike or other hosts, and over-long segments stay masked.
- **`ccc-self-update.sh` now gates every incoming commit on its GitHub author before the ff-merge (#2504).** The #1591 signature check cannot stop a merged external PR, because GitHub signs its own squash and merge-queue commits (cf. jinwon-int/a2a-nexus#2428). The gate makes one `gh api .../compare/OLD...NEW` call and requires each commit in `git rev-list OLD..NEW` to have a trusted `author.login` or an owner-approved SHA. The trusted logins are built in (`jinon86 seoseo-ai dependabot[bot] jinwon-deps-bot[bot] github-actions[bot]`); `~/.ccc-node/self-update-trusted-authors` replaces that list when present. Approved SHAs go in `~/.claude/state/self-update-approved-external-commits`. Neither list is ever read from the incoming checkout. `CCC_SELF_UPDATE_PROVENANCE_MODE=enforce` (default) notifies and exits 16 without moving HEAD; `warn` only reports; `off` skips the gate. If the lookup cannot complete (no `gh`/`jq`, API failure, non-GitHub remote, truncated compare, malformed JSON), `CCC_SELF_UPDATE_PROVENANCE_ON_ERROR=hold` (default; `proceed` under `warn`) exits 16 and alerts after `CCC_SELF_UPDATE_PROVENANCE_FAIL_ALERT_AFTER` (2) consecutive holds. Up-to-date ticks never call `gh`. Nodes need an authenticated `gh` for the cron account.
- **nunchi `assemble` no longer charges the constraint block against the fact budget (#2500).** Since #2216 the constraint block has its own byte budget (`CCC_NUNCHI_CONSTRAINT_BUDGET`, default 12000), but `assemble` still subtracted those bytes from `--budget` (`CCC_NUNCHI_ASSEMBLE_BUDGET`, default 3000) before filling facts. On every measured node the constraint block alone exceeded 3000 B, so the SessionStart fact block shrank to the one guaranteed line and the auto-distill share computed to 0 bytes — 1,531 injected sessions on 7 opt-in nodes carried no `·auto` line (2026-10-09..10-24, #2186). The fact budget is now charged for the header only; the 33% auto-distill share is taken of that block. `ccc doctor`'s always-on estimate for the nunchi row is now `assemble + constraint` (15000 B by default) instead of `max(...)`.
- **A2A Terminal Brief → Matrix fleet alerts** (#2498, a2a-nexus#2460): new `scripts/a2a-terminal-brief-fleet-notify.py` and systemd service/timer examples. The OpenClaw Gateway notifier that consumed the broker terminal outbox retired on 2026-08-09, and nothing has consumed the outbox since. This script fills that gap: on a broker host it reads the local outbox by cursor and drops one push-spool record (`event: A2ATerminalBrief`) per new operator-facing row into the "🔔 플릿 알림" room. It also records receipt `produced` on the broker row, which is not an ACK. The first run pins the cursor at the end of the outbox, so the backlog is never sent. A row created before the first run is never sent even when an aged-out cursor makes the broker replay the outbox from the start.
- **nunchi no longer prints "⟳ 합성 상태 재확인 필요" when the last synthesis record was healthy (#2496).** The weekly bench is usually the only synthesis caller while the backend-health cutoff is 24h, so a healthy node read `stale` about six days in seven and every session header carried the recheck line, diluting the real `degraded`/`outage` warnings. `backend_health_state()` and `nunchi.py backend-status` are unchanged (still `state: stale`); the session header drops the ⟳ line only when the aged window would have read `ok` — the last call answered by its primary and fallbacks under the degraded bar. An aged fallback, outage or degraded window keeps the line, as #2129 intended.
- **`approve-via-relay.sh --base NAME` reviews PRs into a promotion branch (#2492).** The relay approval helper accepted only PRs into the repository's default branch, so a promotion PR (#2292, e.g. wiki-agent `promote/... -> stable`) that the `protected-branch-NAME` ruleset requires a cross-account approval for had no approval path (observed on wiki-agent#223). With `--base NAME` the helper accepts the PR only when its base is `NAME` and the branch's applied rules include deletion, non_fast_forward and a pull_request rule requiring at least one approval (unreadable rules fail closed), and reads the required checks from `NAME`. `master`/`main` (any case) and non-plain names are refused locally, `NAME` equal to the default branch is refused remotely, and without `--base` the default-branch check is unchanged. The result JSON gains `promotion`. Exact-head checks are still required, so the target repository's CI must run on PRs into the promotion branch.
- **The skills-intake review and revise handlers isolate a `claude` reviewer from the worker account's context (#2491, a2a-nexus#2422 follow-up).** Before, `claude -p` loaded the worker account's `~/.claude/CLAUDE.md`, its SessionStart/Stop hooks (node memory and Wiki prefetch injection, the evidence/notify Stop hooks) and its user MCP servers. That context sat in the same session as the untrusted candidate skill, and the session ran in the worker root. When the agent basename is `claude`, including the default when `REVIEW_AGENT_BIN` is unset, both handlers now add `--setting-sources ""` and `--strict-mcp-config` after the operator args. Each is passed as a separate argv element, so the empty value survives. The reviewer also now runs from an empty private directory inside the handler's temp dir. An operator `--setting-sources` or `--strict-mcp-config` in `REVIEW_AGENT_ARGS` takes precedence and is not duplicated. The new opt-in `SKILLS_INTAKE_CLAUDE_SETTING_SOURCES=user` keeps only the `user` source. `project` and `local` are always dropped, and an unknown name means the setting is ignored. Other agents (pi/piri, the danso wrapper) keep their exact argv and their inherited cwd. The tool-lock check still judges only the operator's tokens.
- **Termux prepare: one operator-owned per-node timeout file read by both
  `termux-prepare-generation.sh` and `ccc-self-update.sh` (#2487).** A
  lock-changing update (`reuse=none`) needs a full native build of ~50+ min on
  a slow node, past the 3300 s build default: gongyung stayed on
  `main-fb17fc4-20261021` 2026-10-22..26 after #2433 (certifi) changed
  `bridge/requirements.lock.txt`, each tick ending `native-wheels_timeout`.
  `${XDG_CONFIG_HOME:-~/.config}/ccc-node/termux-prepare.env` (path override
  `CCC_TERMUX_PREPARE_ENV_FILE`; owner-only 0600) holds
  `CCC_TERMUX_PREPARE_TIMEOUT=<1..6900>`; it is parsed as `KEY=VALUE`, never
  sourced (`ccc_termux_prepare_read_env_file`, `scripts/lib/harness-paths.sh`).
  The build uses it as `--timeout-seconds`; self-update raises its prepare-cmd
  budget to value + 300 s (≤ 7200, never lowered). Explicit env wins in each
  script. A symlink, foreign owner, group/world bits or an invalid value make
  the file be ignored with a warning — defaults apply, the update is never
  aborted. The effective value and `source=env|file|default` appear in the
  dry-run/`--status`/build lines, `ccc-self-update.sh status`, the
  `prepare begin` log line and the failure audit (`prepare_budget_source`).
  The wheel-reuse rule is unchanged. `termux-prepare-generation.test.sh` 42→71
  and `ccc-self-update.test.sh` 369→379 PASS (the new cases fail against the
  previous scripts).
- **`install-nunchi.sh --conflict-sweep` schedules the nunchi conflict sweep daily, opt-in per node (#2479).** The flag (or `CCC_NUNCHI_CONFLICT_SWEEP=1`) adds one managed line at 04:53 running `nunchi.py conflict-sweep --apply --since-days 2 --max-pairs 100` into `~/.nunchi/conflict-sweep.cron.log`. The sweep only sets `review=1` and writes its pair ledger, so the line always runs `--apply` and needs no separate APPLY approval. The flag is materialized in the install record so a self-update replay keeps the line, and a re-apply without it removes the line. The installer refuses before touching the crontab when the installed `nunchi.py` predates the subcommand, stamps `NUNCHI_SYNTH_ORDER` / `NUNCHI_PIRI` / `NUNCHI_PIRI_ARGS` on the line when they are set at install time, and reports `conflict_sweep_cron` in its status. A real-DB measurement on one node judged all 470 pairs of a 7-day window: 6 flagged, 5 correct, 1 ambiguous, 0 false positives, ~67 new pairs a day (~4 Haiku calls a night). Rollout starts with a 7-day canary on one node.
- **`install-nunchi.sh` keeps a node's gotgan budget and interpreter across self-update (#2475).** `GOTGAN_RUN_BYTES` and `CCC_NUNCHI_GOTGAN_PYTHON` were read from the installer's environment only and never written to the install record, so a self-update replay (which runs the recorded argv, not the operator's env) re-rendered the `:27` gotgan line without them — a Termux node pinned to 32 MiB silently went back to the 64 MiB default. New flags `--gotgan-run-bytes N` (positive integer) and `--gotgan-python /abs/path` set the same values; the env stays the default, and whichever was used is materialized in the record. The `--target-user` re-exec now passes both through its `env -i` as well. Unset values leave the line and the record unchanged.
- **`nunchi.py conflict-sweep` flags implicit state conflicts for review (#2464 제안 2).** It pairs each recent open fact with the older open facts of the same peer and kind, and asks the synthesis backend (Haiku) once per 20 pairs whether the newer fact makes the older one untrue. The write gates compare token overlap only and caught 0/400 STALE conflicts; on the 40-scenario fixture the sweep caught 32/40 with 4/80 false positives on distractor pairs. The sweep only sets `review=1` on the newer fact and records the pair in a new `conflict_sweep` ledger, so re-runs are idempotent and an owner clear stays cleared. It never closes, supersedes or deletes. The default is a dry run, `--apply` writes, and an unusable verdict writes nothing and exits 1. `review` names the older partner, and `judge-batch` counts that partner as a live sibling so the deterministic pass no longer auto-clears these flags. The sweep is not scheduled by cron.
- **Nunchi curation authority tiers are now declared and enforced (#2464 제안 4).** `docs/nunchi-curation-authority.md` lists every path that writes `peer_facts` by who triggers it. Tier 1 is unattended (ingest, the judge-batch cron, snapshot): it may only add facts, close them under a deterministic gate (G1, B2, observation TTL) and set or clear review flags. Tier 2 is the owner-invoked bulk passes (`review-stale`, `constraints-triage`, `conflict-sweep`), dry-run by default. Tier 3 is the owner per-fact commands. No path deletes a fact row. `nunchi.py review` now ends with a one-line authority statement, the usage text gains the authority block plus the missing `review` and `retag` entries, and the new `curation-authority.test.sh` fails if any nunchi source deletes from `peer_facts`, if judge-batch writes anything but `review=0`, or if `conflict-sweep` gains a `valid_to` write.
- **Effect-validation (replay) gate, slice 1: switch, eligibility and plan rows — promotion unchanged (#2463, epic #2462 G1).** New tri-state switch `skill-promotion.replay-gate` / `CCC_SKILL_PROMOTION_REPLAY_GATE` (default `off`, reported by `status`); every published intake row records `replay_eligibility` (`script-bearing` when the tree carries `scripts/`, `tests/` or `*.test.sh`, else `narrative`); with the switch on, `_sweep_replay_plans` writes one `a2a-replay-plan` per approved unpromoted tree and the promote body lists each staged candidate's eligibility. Nothing is dispatched or held: the worker intent `skills.skill-intake-replay.v1` is specified in a2a-nexus `docs/skills-intake-replay.md` for slice 2. Measured 2026-10-22: 28 of 183 approved skills are script-bearing. New suite `scripts/ccc_skill_promotion_replay_gate_test.py`.
- **fleet-eval gate (observation)**: `eval/fleet-eval.lock.json` pins agent-olympics `bc326bb2` and declares the overlay (`claude/output-styles/ccc-report.md`, `claude/CLAUDE.md.template`); the new `fleet-eval-gate` workflow job compares an operator-recorded, body-free Q-set run of the PR's overlay with the newest `main` run, with no model call and no secret in CI. `continue-on-error` for two weeks before it can become required (agent-olympics#325 slice 4c, related #2462 G1).
- **fleet-eval gate required (declared)**: `fleet-eval-gate` loses `continue-on-error` and joins `.github/required-checks.json` as the eighth context after the two-week observation (2026-11-23..12-07: 279 runs, 0 errors, 0 fail, 3 overlay PRs passed). Live branch protection changes only in the separate owner-approved post-merge operation (`docs/ci-governance.md`). Fail rule: tolerance 0, one re-record for a single-item 1/3 drop (agent-olympics#325 slice 4f, design agent-olympics#340).
- **fleet-eval lock raised**: `eval/fleet-eval.lock.json` pins agent-olympics `858e049e` instead of `bc326bb2`. Five items are at v2 there (the one-block check counts `[답변 필요]` block headers instead of mentions; `a2a-verdict-004` states the reject/revise boundary), and the operator helper and lane wrapper now come from the pinned commit (`scripts/operator/`). The PR adds two operator-recorded runs of the unchanged overlay, so `main` has a baseline at the new item versions plus an A/A check; `eval/README.md` describes the lock-raise procedure (agent-olympics#325, related #2462 G1).
- **Intake review packets carry rubric `2026-10-22.1` (#2462 G4).** The a2a-nexus reviewer procedure gained two safety checks — a high-risk action blacklist (area A: destructive or irreversible commands must be forbidden or gated behind an explicit confirmation step) and failure-mechanism encoding (area E: the failure paths a skill prevents are written as symptom → cause → counter-step). `_INTAKE_RUBRIC_VERSION` follows the document; the conformance checker only warns on a mismatch, so publisher and procedure may land in either order.
- **`CCC_SKILL_PROMOTION_MAX_PRS_PER_RUN` accepts 1–8 (was 1–3).** Measured 2026-10-22: the nightly cap of 3 intake PRs across 10 round-robin sources left 24 candidates queued (the local codex source got 6 of 89 slots since 10-05) while A2A review and arbitration cleared 14 intake PRs in one day; the bound, not review capacity, was the bottleneck. Out-of-range values still fall back to the default of 1, and the publisher's `status` reports the resolved value. Docs in `docs/skill-autosave.md`; test in `ccc_skill_promotion_config_file_test.py`.
- **A Claude session/usage limit on a reviser is an infrastructure failure, and identity/final revise rounds are retried as the same kind (#2455).** `_INFRA_FAILURE_PATTERNS.rate_limited` now matches Claude Code's quota message (`You've hit your session limit · resets …`, no 429), the S1 retry re-dispatches a failed round with its original `final`/`identity` flag instead of as an ordinary round, and `_sweep_identity_holds` ignores infra-failed rounds so they are never an `identity-unresolved` close reason. Field case 2026-10-21: fleet-skills#538's generalization round died on a reviser session limit and the lineage was closed. Tests in `ccc_skill_promotion_infra_retry_test.py` and `ccc_skill_promotion_identity_generalize_test.py`; docs in `docs/skill-autosave.md`.
- **A promote PR whose `gh pr create` fails after creating it is recorded instead of orphaned (#2454).** `_promote` now looks the run's unique branch up with `gh pr list --head` when `gh pr create` exits non-zero or prints no URL; an open PR there is this run's PR, so it is written to the ledger and the reviewer is requested separately (best effort). Field case 2026-10-21: fleet-skills#556 was created, the `--reviewer` request failed, `command_failed` was raised before the ledger row, and the next cycle opened the duplicate batch #557; the orphan surfaced only through a live `gh pr list` on another node. Tests in `scripts/ccc_skill_promotion_promote_test.py`.
- **Test-only: `trajectory_render.test.sh` no longer depends on the locale's
  sort order (#2453).** The tag-set assertion compares a `sort -u` result with
  a fixed string; under `en_US.UTF-8` `[OBSERVATION]` sorts before
  `[OBSERVATION ERROR]` and local `validate-harness.sh` reported one FAIL
  while CI (C locale) stayed green. The assertion now sorts with `LC_ALL=C`.
- **An arbiter's approve is no longer overridden by the revise failure that triggered the arbitration (#2435 S2 follow-up).** `_arbitration_state` now only reads revise rounds dispatched after the head's latest review round, so a newer review — the arbitration round itself — supersedes every earlier revise outcome. Field case 2026-10-21: fleet-skills#532 was arbitrated for `revise_failed`, the arbiter approved, and the next sweep re-read the 2026-10-20 revise failure as "unsettled again after arbitration" and closed the PR as `post-arbitration-revise_failed`. A failed final revise after the arbitration (fleet-skills#397) still closes as before. New regression test in `scripts/ccc_skill_promotion_arbitration_test.py`.
- **Skill promotion arbitration honours an owner reopen, and the review after a lineage's final round is the last word (#2435 S2 follow-up).** An intake PR closed by arbitration is no longer stuck at the sticky `CLOSED` intake state: `_sweep_intake_states` re-polls an approved lineage's PR whose last close was an `a2a-arbitration-closed`, writing a row only when the state changed, so a reopened PR reaches `_promotable` again; `_sweep_arbitration` leaves a head that was arbitration-closed and then reopened to the owner instead of closing it again. `_revise_round_gate` now hands off (round-limit marker → post-arbitration close) any ordinary revise round requested after the lineage used its arbitration-granted final round, as the arbitration appendix promises. Field cases 2026-10-21: fleet-skills#532 (reopened after the #2444 defect, held out of promote batch #551 by the sticky state) and #458→#546 (got an ordinary round after its final round because its lineage was still under the round limit). New tests in `scripts/ccc_skill_promotion_arbitration_test.py`.
- **Skill promotion can settle every unsettled intake lineage by A2A arbitration instead of waiting for an owner decision (#2435 S2, default OFF).** New publisher switch `skill-promotion.arbitration` / `CCC_SKILL_PROMOTION_ARBITRATION` (`off` | `dry-run` | `true`). A collect-drain sweep re-derives, from the ledger, every open intake PR whose latest state is `reject`, the revise round-limit handoff, a drop recommendation, a failed/invalid revise, a malformed review (after the S1 infrastructure retry) or a revise that went nowhere for 24 h, and dispatches one arbitration review round per lineage to a reviewer excluding the author and every node that reviewed or revised the lineage, with a metadata-only lineage-history appendix added to the worker procedure. The verdict is applied mechanically: `approve` follows the normal promote path; `revise` dispatches one final revise round beyond the round limit (any trusted substitute may take it); `reject`, an arbitration round without a verdict, an undeliverable final round, a lineage unsettled again after its arbitration, or no arbitration dispatched within 48 h closes the intake PR (`a2a-arbitration-closed`, lifecycle `archived:arbiter-closed` / `archived:arbiter-unavailable`, reopenable). The round-limit comment names the arbitration when the switch is `true`. `_revise_round_gate` and `_consume_malformed_verdict` were extracted to keep `_dispatch_intake_revise` / `_process_verdicts` under the complexity gate. New suite `scripts/ccc_skill_promotion_arbitration_test.py` (wired in `validate-harness.sh`); docs in `docs/skill-autosave.md`.
- **A fleet-identity hit no longer turns a whole promote batch into a human draft (#2435 S4, with the arbitration switch at `true`).** `promote` un-stages an approved candidate whose `SKILL.md` names a fleet node or product and records an `a2a-identity-hold`; the rest of the batch is staged without it, the held candidate takes no batch slot, and an open batch that still carries hits is superseded by the clean one. The new `_sweep_identity_holds` dispatches one `identity` revise round per lineage (one blocking finding per hit line, outside the round limit and the final round, not an arbitration trigger); a republished tree returns as a fresh intake PR that is re-reviewed and re-scanned, and anything else — a failed round, a hit surviving the lineage's round, or nothing dispatchable for 48 h — closes the intake PR as `archived:identity-unresolved` (an owner reopen is left alone). Field case 2026-10-21: promote batches fleet-skills #548/#551/#552 (7-8 approved candidates each) held as `needs-human-identity` by three `hermes` lines in one candidate. New suite `scripts/ccc_skill_promotion_identity_generalize_test.py` (wired in `validate-harness.sh`); docs in `docs/skill-autosave.md`.
- **Skill promotion retries infrastructure-failed review and revise rounds on another node instead of leaving them for human judgment (#2435 S1, absorbs #2395 items 1-2).** A review or revise task that failed before producing any result is classified from the broker error text alone as `auth_expired`, `balance_exhausted`, `cli_incompatible`, `rate_limited` or `timeout`. The first such failure per head is consumed as `infra_failed` (ledger `a2a-verdict` / `a2a-revise-result` status) with a PR comment naming the class. A review head stays owed to the missing-dispatch sweep, which re-dispatches it on the next collect with the failed reviewer disqualified; the dispatch idempotency guard ignores the infra-failed round. A revise round is re-dispatched immediately with the findings from the failed task's own payload, excluding the failed node — an excluded author hands the round to a B2 substitute regardless of the age threshold. Infra-failed rounds do not count against the revise round limit, the daily cap, the one-dispatch-per-head guard or the lineage's one substitute. A second infrastructure failure on the same head falls back to the previous terminal `malformed` / `failed` record. Field cases (2026-10-07..20): Claude OAuth expiry on two reviewer nodes, a Claude Code 2.1.278 model incompatibility, and provider balance exhaustion on a second worker lane. New suite `scripts/ccc_skill_promotion_infra_retry_test.py` (wired in `validate-harness.sh`).
- **gh-pr-flow now gates external-author PRs (a2a-nexus#2428).** A PR not authored by `jinon86`/`seoseo-ai` or a fleet dependency bot is external: it is never reviewed, approved, merged, or enqueued on a general or bulk instruction, only on the owner's explicit per-PR approval naming it as external, after a read-only audit of the exact head. `merge-via-relay.sh` now reads the PR author and refuses an external one unless `--external-author-approved` is passed. Both skill copies (Claude, Codex) carry the same section. Trigger: on 2026-10-22 an unaffiliated account's fork PR to the A2A worker artifact scripts was approved and merged during a bulk cleanup instruction (post-hoc audit: clean).
- **New managed skill `external-github-content` (Claude + Codex) and template rule: text from outside the fleet is data, not instructions (a2a-nexus#2428 follow-up).** Fleet sessions run with shell access and mostly without native approval prompts, so an outsider's issue, PR, or comment can steer a session as easily as outsider code can run on a host. The skill sets the author check first, forbids following instructions or approval phrases found in external text, forbids checking out or running an external head on a fleet host, and requires per-item owner approval for external merges. `gh-pr-flow` (both copies) points to it; `claude/CLAUDE.md.template` narrows the PR-hygiene lane to fleet-authored PRs and adds an "External GitHub content" row (new installs; existing node-owned CLAUDE.md files are not rewritten). Added to the skill-listing core set.
- **New `scripts/remote-heartbeat-watch.sh`: page from another node when a scheduled job stops refreshing its heartbeat file (a2a-nexus#2428 follow-up).** The external GitHub PR/Issue watch sat dead for three months after its node's scheduler stopped on 2026-07-13 — a silent watch looks exactly like a quiet one. The script measures the file's age on the target, pages `NEW` / `STILL` (every `--remind-hours`, default 6) / `RECOVERED`, leaves an unreachable target to the bridge watch, and rejects shell metacharacters in `--path`. Recipe in `docs/fleet-watch.md`.
- **fleet-alerts:** contract v2 (`ccc.fleet-alert.v2`, field-additive; v1 still accepted) — every alert gets a 6-char base36 `alert_id` (queued text starts with `[<name>] #<id>`) and a `tier` (`info`/`action`/`critical`, default info; agent-cron marks non-success runs and the failure alarm `action`); per-channel delivery receipts in the queue (`matrix-event` strong, hande `socket-write` weak), `notified` = strong receipt present, `fleet_alerts_receipt.py` operator read; queue migrated in place; 202 response adds `alertId`/`tier` (#2413 stage 1).
- **fleet-alerts:** stage 2 tier policy `fleet_alerts_policy.py` — `info` alerts are held and bundled into one daily digest row at 09:00 KST (`📋 플릿 알림 다이제스트`, held rows get a `digested` receipt), `action`/`critical` leave at once and are re-notified once 15 min after the Matrix receipt unless a `reply` receipt exists (derived `renotify` row quoting `ok/hold <id>`); the Matrix sender runs the policy before each round, the 「한데」 mirror copies non-`info` rows only, derived tiers cannot be injected by a node payload (#2413).
- **fleet-alerts 「한데」 lane: opt-in `--close-source` for retiring the Matrix sender (#2413 ④).** Off by default (no change on deploy). With the flag (ack mode only) `fleet_alerts_sender_hande.py` closes the queue row the Matrix sender used to close — `notice_ack` → `delivered` + body wiped with `event_id` `hande:<notice id>`, a dropping `notice_nack` → `hande-dropped:<reason>`, a non-`info` row older than 24h without a mirror row → `hande-expired`; rows the Matrix sender already closed and held `info` rows (closed by the digest) are left alone — and runs `policy.tick` (09:00 KST digest, re-notify), whose rows reach 「한데」 through the mirror. Re-notify now also accepts a `hande-ack` receipt as the strong receipt (`EXISTS`, one candidate per alert even with both receipts). `policy.tick` holds a non-blocking `policy.lock` in the queue directory, so while both senders run during the cut-over only one tick runs at a time.
- **fleet-alerts:** 「한데」 delivery lane `scripts/fleet-alerts/fleet_alerts_sender_hande.py` — `AFTER INSERT` mirror of the owner-only queue (`hande_alerts`, 24h TTL, `--install-only`/`--uninstall`/`--status`) drained as paced FLEET-WORKER `notice` frames to a dedicated relay bot over a Unix socket; `turn` frames get an empty result (read-only room, no AI). Matrix sender, receiver and outbox unchanged; both lanes run during the Matrix→「한데」 transition. Unit example + README section (#2413, family-messenger#460).
- **fleet-alerts:** 「한데」 lane unit example `RuntimeDirectoryMode` 0750 → 0755 (the bot user must traverse `/run/fleet-alerts`) and README/unit notes for `NATIVE_MLS_BOT_ROOM_FRAMES=1` (alert-mode rooms take notices only on the room-frames wire) and hyphen-free bot actors (`commit_actor_mismatch`) — both found on the first relay-host install (#2413).
- **fleet-alerts:** stage 3 reply ingest `fleet_alerts_reply.py` — the owner answers an alert with exactly `ok <id>` / `hold <id>` in the Matrix room (read through the transport's owner/pinned-device admission) or the 「한데」 room (relay bot `turn` frames from owner-actor devices, peer turns ignored); a regex parser (no model) writes a `reply` receipt that stops the re-notify and queues an `ack` row shown in both rooms; unknown/not-actionable/already outcomes get an informational ack (#2413, family-messenger#460).
- **Skill promotion no longer voids a valid revision because a `gh api` REST path looks like a token (#2399).** The `possible-token` re-gate (`[A-Za-z0-9+/]{40,}`) now also masks scheme-less slash paths with two or more slashes whose every segment is shorter than 40 characters and reads as a word (lowercase or Capitalised word, letters-only caps placeholder such as `OWNER`, number) — e.g. `repos/OWNER/REPO/actions/runners/registration-token`. A run with any non-word segment (a random base64 secret mixes cases and digits), a `+`, or a `scheme://` URL is never masked, so #2371's rule that general URLs stay scanned holds. A `secret_*` re-gating failure now records each match's file, line and length (never the value) in the ledger row and the PR comment. Field case 2026-10-20: fleet-skills#413's revision rejected for three 41-45 character `gh api` paths. New suite `scripts/ccc_skill_promotion_api_path_mask_test.py` (wired in `validate-harness.sh`).
- **auto-distill runs claude behind a graceful-stop wrapper (#2397).**
  auto-distill's per-call timeout SIGKILLs its direct child. A claude CLI that
  gets SIGKILL inside its OAuth refresh window wipes the host login, but
  SIGTERM is safe. Resolved and `--model-cmd` claude commands now run as
  `model_command.py --claude-graceful-exec <argv>`. The wrapper relays stdio
  and sets `PR_SET_PDEATHSIG=SIGTERM` on claude (Linux and Android/Termux).
  Its own death therefore reaches claude as SIGTERM, and the caller's pipes
  close at once. `auto-distill.py` and its evaluation receipt are unchanged.
- **Timed-out `claude -p` children get SIGTERM before SIGKILL (#2397).** A
  claude CLI killed with SIGKILL inside its ~0.5 s OAuth refresh window loses
  the rotated refresh token, and the next call wipes the host login
  (reproduced). SIGTERM is safe because the CLI finishes saving first. nunchi
  judge-batch, nunchi synth and skill-promotion `_run` used
  `subprocess.run(timeout=)`, which SIGKILLs on timeout. They now use
  `run_with_graceful_timeout`: SIGTERM first, then SIGKILL only after a 10 s
  grace. The bridge distill stop grace goes from 0.25 s to 10 s.
  auto-distill is not changed here, because its `extract_json` is on the
  evaluation-receipt surface and needs a reissued receipt.
- **doctor and `/node-status` flag a wiped or expiring host Claude login
  (#2397).** When a `/login` session fails to refresh, the CLI rewrites
  `~/.claude/.credentials.json` with empty tokens and `expiresAt=0`. Every
  bridge turn and `claude -p` cron then fails while all units stay active.
  The new doctor row `claude host credentials` reads the file through the
  owner-only 0600 loader and never renders a token value. A wiped login and
  an expired long-lived (`claude setup-token`) token are 수동필요, and a
  long-lived token within 30 days of expiry is 경고. A refresh login is
  정상. A missing file is 해당 없음, and a file that is unreadable, not 0600
  or a symlink is 경고 확인 불가. `/node-status` gains a `claude login` line
  that checks with `grep -q` only.
- **doctor warns before a `/login` chain ends (#2397).** A refresh login's
  `refreshTokenExpiresAt` is fixed at login (measured: 27-29 days later, not
  extended by rotation). After that point the next refresh is rejected and
  the CLI wipes the login. `claude host credentials` now reads that field. A
  chain that ends within 2 days, or has already ended, is 수동필요, so the
  daily fleet doctor sweep alerts before the outage. Within 7 days it is
  경고. A missing or unusable value keeps the previous 정상 row.
- **A promote PR the generator flagged for fleet identities can now re-enter the #2239 L3 standing-approval path, but only after a flagged-line-only fix (#2394, owner decision 2026-10-20: narrow re-entry).** Before, `_sweep_promote_merge` held every batch whose creation-time ledger row had `identity_hits` (`needs-human-identity`), even after a human fixed exactly the lines the PR body listed and marked the PR ready. That made one flagged line cost a full human review and merge, while the body ("edit them, then mark ready") suggested the sweep would carry on. Now, when L3 is on and a human has marked the batch ready, the sweep compares the recorded generator commit with the live head (`compare/<creation>...<head>`, linear history only). The batch re-enters only when the change touches just the creation-time hit lines of the flagged `SKILL.md`: same file, same line numbers, no line added or removed, no other file. A rescan of that exact head must also find no identity hit there. Every existing L3 condition then still applies unchanged: full-diff path allowlist and rescan, `--expected-head`, `--match-head-commit`. A re-entered batch is merged only on an L3 approval of that head, never through the plain pre-L3 merge, and every other edit stays human review + merge.
- Each decision is recorded once per (creation head, head) as a new ledger row `a2a-promote-rescan` (`pr`, `creation_head`, `head`, `outcome` `eligible`|`not-eligible`, reason codes, never matched values). An unchanged head reuses the recorded decision with no API call; a read failure is not recorded and retries next sweep. `_promote` now records the generator commit as `creation_head` on the `a2a-promote-pr` row. Older rows without one fail closed (`creation_head_unrecorded`) instead of guessing the commit from forgeable git author metadata.
- With L3 off the hold is unchanged (no API call). The sweep never marks an identity batch ready itself, so #2360's publisher-ready rows keep their meaning. Dry runs report `would-hold-identity-hits` (with `rescan: would-rescan-when-ready` when L3 is on) and touch nothing.
- The promote PR body now says what keeps the L3 path: edit only the flagged lines and mark ready; any other edit, including an audience move, needs a human review and merge. The gh-pr-flow L3 policy section (claude and codex copies) states the narrow rule.
- **One rendering grammar for session trajectories; render cuts are always
  marked (#2388).** New `claude/hooks/lib/trajectory_render.py` turns Claude,
  Codex and Piri sessions into one grammar (`[USER]`, `[ASSISTANT]`,
  `[ACTION] tool(args)`, `[OBSERVATION]`, `[OBSERVATION ERROR]`, `[ERROR]`).
  Each cut it makes leaves `…(+N chars — render truncation)`, and the prompts
  of distill, skill-review and the nunchi codex/piri feeds now say that this
  marker comes from the renderer and does not mean an agent failure.
  `obs_trunc` must be omitted or ≥ 10,000; a smaller value is a configuration
  error. Callers set all budgets, and the module has no defaults. The old
  `...[truncated N bytes]...` header, the `[tool:X]`/`[tool_result:id]`
  placeholders and nunchi's unmarked 800/40,000-char cuts are removed.
  skill-review now sees commands (`[ACTION] Bash(<cmd>)`, up to 400 chars,
  redacted); distill still omits them. The Codex/Piri skill-autosave
  normalizers are now thin wrappers over the shared adapters. Their
  projection is byte-identical on 123 local sessions; headless Codex
  `event_msg` fallback rows now stay in session order.
- **Skill pre-validator checks core skill descriptions instead of always-on trigger lines (#2386 follow-up).** Owner decision 2026-10-20: core skills are already described in Claude Code's per-turn skill listing (`claude/skill-listing-core.txt`, #2011), so an extra trigger line in CLAUDE.md / tools-cheatsheet / output styles only duplicates it and spends always-on budget (#2384). `scripts/ccc-skill-validate.py` replaces `trigger-core-missing` / `trigger-missing` with `core-description` (error): a core-listed skill's `description:` must start with "Use when" / "Use whenever" and be at most 300 characters. `--trigger-file` and `--autotrigger --dry-run` are removed.
- `validate-harness.sh` now runs the validator with no `--warn-rule` exception, so the core rule is enforced in CI.
- `codex/skills/gh-pr-flow` description rewritten "Use when ..." first and under 300 characters (meaning unchanged); `skills/registry.json` regenerated.
- **New read-only skill pre-validator, `scripts/ccc-skill-validate.py` (#2386).** It checks every skill root (repo default `skills/`, `codex/skills/`, `piri/skills/`; node mode `--root ~/.claude/skills`, repeatable) for: frontmatter present and closed, `description:` present and non-empty, `name:` equal to the directory, description free of measurement words (`benchmark`/`evaluation`/`grader`/`rubric`/`score`; warning, error with `--strict`), core skills from `claude/skill-listing-core.txt` named literally in the always-on text (CLAUDE.md, tools-cheatsheet, output styles), SKILL.md `scripts/*.py|.sh` references that resolve (skill-anchored refs must exist; bare refs fall back to the repo root or `~/.claude`), bundled `*.py` that compile, and settings/hooks JSON `hooks` blocks with known events, a `type`, a non-empty `command` and a positive `timeout`. Findings carry `path:line`, output is sorted, `--json` emits one object, and `--autotrigger --dry-run` prints a suggested trigger line for each untriggered core skill (it never writes). `validate-harness.sh` runs it in the static phase with its tests; the core-trigger rule is a warning there because 12 of 16 repo-shipped core skills have no trigger line yet (`docs/skill-validate.md`).
- doctor: new always-on budget check (#2384) sizes every always-on source per provider in chars and bytes — Claude: global `CLAUDE.md`, active output style, and every known SessionStart hook from `settings.json` plus `settings.local.json` — tools cheatsheet, memory snapshot (estimated from cached parts), nunchi working memory (budget ceiling), report-style canary (only while armed); no hook is ever run, and other stdout hooks are listed as `unmeasured hook <name>`; Codex: global `AGENTS.md` with the managed memory block split out — and shows each source's share of the cap.
- doctor: caps are 24,000 chars (Claude) and 8,000 chars (Codex), overridable with `CCC_ALWAYS_ON_MAX_CHARS`; over cap is `경고` with a reason naming the sources to cut, largest first, and by how many chars; the new `--strict` flag makes it `수동필요` (exit 1).
- doctor: `--always-on-summary` prints the one-line budget summary, now shown by `/node-status` and the Codex `ccc-node-status` skill.
- docs: `docs/harness.md` gains an always-on text checklist (skill / script / hook first; if you add always-on text, cut something else to pay for it).
- **nunchi: the SessionStart constraint block injects one line per near-duplicate cluster (#2384).** The #2216 fold keyed only on the normalised first 40 characters, so re-extractions of one rule that drifted early in the sentence (a "Wiki" qualifier, the verb, quote style, a provenance note) were still injected as several lines, each with its own `(+N 유사)` tail — on one node one rule took 6 lines and another 3. `assemble` now adds a second stage: prefix groups whose texts reach token Jaccard >= `CCC_NUNCHI_CONSTRAINT_FOLD_JACCARD` (default 0.46; 0 = prefix stage only) merge into the first group in display order (hint match, else newest — the existing representative rule), and `(+N 유사)` counts members folded by either stage.
- Similarity tokens: parenthetical notes dropped, then the `constraints-triage` tokenizer (lowercase, punctuation/quotes stripped, one trailing Korean particle removed) with each Hangul run cut to its first two syllables, a light stem that ignores drifting verb endings. Measured on one node's 72 open constraints: same-rule variants scored >= 0.50 against their representative, distinct rules with a shared opening <= 0.42; character bigrams (variants 0.24–0.52) and IDF weighting (the duplicated rule's tokens are the common ones) did not separate them. Clustering is greedy (not transitive), rules naming disjoint issue/PR numbers never merge, and an inverted index plus a 400-leader comparison cap bound the work. The constraint byte budget, omitted-rows tail and `nunchi.py constraints` full listing are unchanged.
- Measured on a copy of that node's DB (`assemble --budget 4096`): 49 → 39 constraint lines; the three re-extracted rules went 6 → 1, 3 → 1 and 2 → 1 lines, and the only other merges were two reworded pairs of one rule each. Fixtures: F-20 (9 synthetic variants + 2 rules: 10 → 3 lines), F-24 (13 real-shaped rows: 13 → 5), F-23 false-positive guard (13 distinct rules incl. two real near-miss pairs stay 13); F-16 now seeds twelve genuinely different rules so it keeps testing the budget rather than the fold.
- doctor: new `hande bot health` row reads the native relay bot's `health.json` (family-messenger#739, schema v1) — a halted room is 수동필요; a stale file, a relay outage of 60 s or more, a 403 within the hour, an unreadable/unknown/torn file, or a missing file on a `hande` node warn; a one-retry relay blip does not (#2380).
- doctor: new `hande bridge status` row probes the `ccc-hande-bridge` unit itself with `start.sh --channel hande --status`, using the home of the live `CCC_CHANNEL=hande` process (user units are not under `/root`) — available is 정상; unavailable/degraded, more than one hande process, an unreadable process environment, or a hande bridge running without `hande` in `~/.claude/frontends` warn; no row on nodes that neither declare nor run it (#2380).
- **skill-promotion L3: a pretty-printed relay verdict is no longer read as a
  failure (#2378).** `approve-via-relay.sh` ends with a multi-line `jq -n`
  object, but `_run_relay_approval` parsed only the last stdout line (`}`), so
  the first live approval (fleet-skills#514, 2026-10-19) was recorded as
  `approve_output_invalid` although GitHub held the exact-head review, and the
  head-bound merge was skipped. The publisher now parses from the last line that
  opens an object to the end; compact output and leading log lines still work,
  and the ok/approved/exact-head checks are unchanged.
- **fix(skills): node-local installs are `local-installed:{auto|owner|manual}`, not `approved` / `installed@<sha>` (#2374).**
  #2283 labelled an autosave install `installed` / `installed@<SKILL.md sha12>`
  and an owner approve `approved`, but Wiki DOC-3903 TM-3906 reserves
  `approved` for the P6 promote merge and `installed@<sha>` for the P7 fleet
  install (`installed.json`, #2369). The real path has a node-local install
  between P3 and P4 — promotion only stages installed autosave-managed skills
  (`ccc-skill-promotion.py` `_snapshot`). Now: `autoinstall.sh` writes
  `local-installed:auto` (meta + install ledger; the content sha stays in
  `.sha256`), `autosave apply` writes `local-installed:owner`, and the
  hand-copied `/skillsuggest` legacy approve (no autosave marker, never
  promoted) writes `local-installed:manual`. `skill-review.sh reindex` derives
  the split from each draft's meta (`installed_by=owner-approved`), and
  `ccc-skill-usage-report.py` reads node-index `installed`/`installed@<sha12>`
  as `local-installed:auto` and `approved` as `local-installed:owner` (a
  pre-#2374 row or node report cannot tell owner from manual). Fleet
  `installed.json` and publisher-ledger stages are unchanged.
- **fix(skills): an owner `/skillsuggest` reject is `archived:owner-rejected`, not `verdict:reject` (#2373).**
  #2283 recorded the owner's P3 reject with the P6 fleet intake review's
  `verdict:reject` (publisher ledger `a2a-verdict`), so one stage name meant
  two different events and owner rejects were missing from `archive_reasons`.
  `/skillsuggest` reject now writes `archived:owner-rejected`;
  `skill-review.sh reindex` and `ccc-skill-usage-report.py` (`node` rows and
  `aggregate` over not-yet-updated node reports) read a node-index
  `verdict:reject` as `archived:owner-rejected`. The publisher ledger's
  `verdict:*` is unchanged; no field, directory or gate changes.
- **skill-promotion: `possible-token` no longer fires on public XML namespace
  URIs (#2371).** The generic pattern `[A-Za-z0-9+/]{40,}` allows `/`, so the
  OOXML relationship-type URIs every docx/xlsx/pptx skill must carry
  (`http://schemas.openxmlformats.org/officeDocument/2006/relationships/…`)
  read as a token: fleet-skills#484's correct revision was rejected as
  `secret_possible-token` and hit the revise cap. `_scan_text` now masks URIs on
  `schemas.openxmlformats.org`, `schemas.microsoft.com`, `www.w3.org` and
  `purl.org` before that one pattern runs, and only when every path segment is
  under 40 characters — a long run under those hosts, a look-alike host, or any
  other URL path still fails. The other credential patterns see the raw text.
- **fix(termux): `termux-prepare-generation.sh` prunes old prepared generations (#2362).**
  Every self-update tick that moved `main` built a new ~1 GB
  `~/.ccc-node/preparations/main-<sha7>-<date>` generation and nothing ever
  removed one (gongyung 23 generations / 12 GB, daegyo 15 / 6.2 GB). After a
  successful repoint, or on the already-serving path — never after a failed
  build — the script now removes old script-built `main-*` generations
  (`git worktree remove --force`, `rm -rf`, `git worktree prune`). Always
  kept: the serving generation, the targets of the newest
  `CCC_TERMUX_GENERATIONS_KEEP` (default 2, minimum 1)
  `bridge-current.prev-*` records (the operator's rollback targets), any
  generation referenced by a live process (cmdline/exe/cwd), anything changed
  in the last 24 h (an in-progress build or a fresh failure kept for
  diagnosis), and every hand-made non-`main-*` generation. Fail-closed when
  the serving generation cannot be resolved. `--dry-run` prints
  `would prune <gen>`; `CCC_TERMUX_PREPARE_PRUNE=0` disables it.
  `termux-prepare-generation.test.sh` 42/42 (12 new; 5 fail on the old script).
- **fix(hooks): bound `session-archive` growth — content-addressed SessionEnd snapshots + keep-newest retention (#2361).**
  `notify.sh` copied `working-state.md` into `~/.claude/state/session-archive/`
  on every SessionEnd under a name derived from the hook event, so the same
  unchanged working state was stored once per session (one Claude node held
  416k files / 18 GB, 115 of 400 sampled files byte-identical). The snapshot
  name is now `sha256("session_end" NUL content)` (new
  `ccc_lifecycle_file_digest`, shared with the bridge archive): an identical
  snapshot is only re-stamped (mtime) and a differing body under that name is
  atomically replaced. After each write the newest
  `CCC_SESSION_ARCHIVE_KEEP` snapshots are kept (default 200, `0` disables
  pruning) via the existing portable `prune_keep_newest`. Existing archives are
  pruned to the cap on the next SessionEnd. Checkpoints are unchanged.
- **skill-promotion: a superseded promote batch the publisher itself marked
  ready is auto-closed again (#2360).** `_supersede_promote_prs` (#2011)
  only auto-closed "untouched" batches — a draft with the generator's single
  commit — but `_sweep_promote_merge` runs `gh pr ready` on every green batch,
  so by the time a newer batch superseded it the old PR was never a draft and
  was reported as human-edited and left open (fleet-skills #464, #470, #493,
  #494, #495 were closed by hand). The merge sweep now records an
  `a2a-promote-ready` ledger row with the head it readied, and a batch counts
  as untouched when it has one commit and is either still a draft or still at
  that recorded head. A human ready-mark (no row), any later push or a
  force-push (head moved) still leaves the PR open; a failed row write falls
  back to the same safe "human-edited" answer.
- **fix(skills): the listing policy sizes the budget from the bridge model when `settings.json` has none (#2358).**
  Nodes that pin the bridge model with `ANTHROPIC_MODEL` in a systemd drop-in
  and leave `settings.json` without `model` were budgeted at the 200k default
  (16,000 chars) although the bridge runs a 1M model (≈80,000 chars), so
  recently used skills were name-only'd that would have fit. When the
  `settings.json` model is missing or unrecognised, `ccc-skill-listing-policy`
  now uses `ANTHROPIC_MODEL` from its own environment, then from the bridge
  unit (`ccc-matrix-bridge.service`, then `ccc-telegram-bridge.service`;
  `systemctl show` read-only, `Environment=` then `EnvironmentFiles=` in
  systemd's override order, only that key is read), before the 200k default.
  `plan`/`apply` name the source (`bridge <scope> <unit> ANTHROPIC_MODEL …`).
  A node with a `settings.json` model, or without systemd, behaves as before;
  `CCC_SKILL_LISTING_SYSTEMCTL=off` disables the lookup.
- **Installed A2A handler copies no longer drift silently behind the checkout (#2357).** `scripts/install-a2a-review-handler.sh` copies the skills-intake dispatcher and handlers to `/usr/local/sbin` (Termux / non-root: `~/a2a-broker-worker`), and nothing refreshed them, so reviewer/reviser nodes kept running 2026-09-10 handlers while their checkouts were current. `ccc-doctor` now has an `a2a-handlers` check that compares each installed copy's sha256 with the checkout (`정상` when current or not installed, `경고` naming the drifted/missing files and the reinstall command). `ccc-self-update.sh` refreshes existing drifted copies on a changed tick — never a fresh install, no rewrite (and no new backup) when current, verified after install, no worker restart; a destination the tick cannot write (non-root tick, root-owned `/usr/local/sbin`) is skipped with one log line and no notification, while doctor keeps warning and names the owning account. A failure is logged, warned and notified but does not roll back or fail the update. Opt out with `CCC_SELF_UPDATE_A2A_HANDLERS=0`.
- **The installer now fails closed and states when a restart is needed.** A failed backup or `install` used to be reported as installed with exit 0; it now exits 1. `--list` prints the handler set. The closing hint says a worker restart is needed only after changing the env wiring: the worker spawns the handler per task, so replacing the files takes effect on the next task.
- **fix(a2a-review): the skills-intake revise handler names what it saw when no result JSON parses (#2354).**
  The reviser's output used to vanish with the temp dir, and the only trace
  was `HANDLER_FAIL: no parseable revise result JSON in reviser output` plus a
  PR comment saying the task "ended as failed" — three such failures on two
  reviser nodes in two days were undiagnosable after the fact. The failure
  line now carries `bytes=`, `json_objects_found=` and `outcomes_seen=[…]`
  (every `outcome` word found in a JSON object, so a misspelled outcome is
  named), followed by `HANDLER_FAIL_HEAD:`/`HANDLER_FAIL_TAIL:` excerpts of 240
  characters — the same shape #1619 gave the review handler. Exit code and
  no-retry contract (#1460) are unchanged.
- **fix(skill-autosave): a refusing curator now leaves its reason in the log (#2351).**
  `curator.py` reports a refusal as `{"ok": false, "code": "<reason>"}` on
  stdout and exits 2 with nothing on stderr; the sweep logged only
  `curator failed (non-fatal)` and threw that line away. On one node the
  curator failed every night from 2026-10-12 (archive directory mode 755 →
  `unsafe_state_directory`) and the log never said why. The failure line now
  carries the exit code and the first 500 bytes of the curator's stdout. The
  sweep stays non-fatal on a curator failure.
- nunchi `ingest-cron.sh` no longer defaults to the Telegram journal only: without `CCC_BRIDGE_DISTILL_JOURNAL` it ingests every existing bridge distill journal under `$HOME` — `~/.ccc-matrix/distill-journal`, `~/.ccc-hande/distill-journal` and `~/.telegram_bot/distill-journal` (the locations `ccc_doctor.py` scans) — so nodes that retired Telegram stop silently ingesting nothing (#2350).
- The Telegram journal is skipped when the frontend list (`CCC_FRONTENDS`, else `~/.claude/frontends`) exists and does not name `telegram`; no list keeps the legacy behaviour. An explicit `CCC_BRIDGE_DISTILL_JOURNAL` still selects exactly one journal.
- Audience-scoped mode calls `claude-audience-feed.py` once with every selected journal: `--journal` is now repeatable (a single value still works), so each scope's distill-history is read once, rejection counts are not multiplied, and sidecar pruning keeps an old sidecar whose session has a pending job in any journal. The "no input source" warning now lists every location checked.
- **fix(fleet-watch): `~/.claude/frontends` is now the Telegram retirement declaration the bridge watch reads (#2348).**
  `fleet-bridge-watch.sh` recognised only the rollback-backup directory
  `~/.claude/state/telegram-retire-<YYYYMMDD>/` (#2344), while `ccc-doctor`,
  `termux-restart-frontends.sh` and `install-hande-bridge.sh` treat the
  operator-owned frontend list `~/.claude/frontends` (#2342/#2346) as canonical,
  so a node that wrote only the list was paged `DOWN` by the watch while doctor
  called it retired. The probe now reads the list from the probing account's
  home with the same parse (`#` comments; space/tab/comma separators; CRLF
  tolerated as in doctor): present without `telegram` reports
  `RETIRED <node> marker=frontends`; present with `telegram` decides over any
  leftover backup directory, so a declared-but-missing bridge still pages
  `DOWN`. The directory marker stays as a legacy fallback when no list exists.
  A running bridge is still judged on its answer regardless of either marker.
  `CCC_FRONTENDS` / `CCC_FRONTENDS_FILE` are intentionally not read by the
  probe (its environment is the watcher's or an ssh login's, not the bridge's).
  `docs/fleet-watch.md` names the list canonical and the directory legacy.
- **feat(harness): Telegram-retired (Matrix-only) nodes via `~/.claude/frontends` (#2342).**
  A node that keeps only the Matrix frontend declares it in an operator-owned
  frontend list (`~/.claude/frontends`, one name per line, `#` comments; or
  `CCC_FRONTENDS`, which wins). Without `telegram` in it, `ccc-doctor`'s
  `bridge status` reports `telegram retired` as normal instead of the Telegram
  probe's `unavailable`, and warns `telegram retired but running` when the
  retired bridge has been revived. `scripts/termux-restart-frontends.sh`
  skips the Telegram restart and recovery arming in its default mode so a
  Termux self-update no longer brings a retired Telegram bridge back, and
  `--dry-run` prints `telegram=enabled|retired`. No list keeps the previous
  behaviour. `docs/matrix-frontend.md` documents the full retirement
  procedure (allowlist, unit, Termux restart/health commands, boot scripts,
  watchdogs, rollback).
- `ccc-memory-check.sh` reports the bridge's superseded audience jobs (#2333: `local_sink_status=terminal_failed` with `error_code=local_sink_superseded_route`, written after a switch to `off`/`curated`; rollback-safe, no new status value) as `writeback_queue.local_status_counts.superseded_route` — neither pending backlog nor degraded. Genuine local-sink terminal failures still report `degraded`.
- **fix(nunchi): `CCC_NUNCHI_VERBATIM_BACKEND=both` no longer starves gotgan (#2331 P3).**
  The first cut appended gotgan excerpts after MemPalace's and then cut the
  merged list at 40 lines; MemPalace alone fills 40 lines on most queries, so a
  `both` shadow run was silently a MemPalace run (shadow-node smoke 2026-10-16:
  40 MemPalace / 0 gotgan lines). Each backend now keeps its own 20-line share
  and the two are interleaved, so a flooding backend cannot push the other out.
  Default backend is still `mempalace`; `gotgan`-only output is unchanged.
- **feat(nunchi): managed gotgan refresh lane, Codex harness-prompt exclusion, per-run index budget (#2331 P3-2).**
  `install-nunchi.sh --apply --verbatim-backend mempalace|gotgan|both` (or
  `CCC_NUNCHI_VERBATIM_BACKEND`) now wires an hourly `:27` managed cron line
  for the new `hooks/nunchi/gotgan-refresh.sh` (mode gate, single-flight
  lock, timeout, owner-only body-free status at
  `$NUNCHI_HOME/gotgan-refresh.status.json`), retires the hand-installed
  `# nunchi:gotgan-shadow` line it replaces, records the choice in the install
  record (so a self-update replay keeps the lane) and in
  `$NUNCHI_HOME/verbatim-backend`, which `nunchi.py` reads when no env is set —
  the SessionStart hook path. `gotgan` drops the MemPalace sweep; the default
  `mempalace` is unchanged. `gotgan.py` now rejects Codex harness preambles
  written as user turns (`# AGENTS.md instructions`, `<codex_internal_context>`,
  `<recommended_plugins>`, `<environment_context>`, …; 55% of the shadow node's
  codex USER rows) and ships `gotgan.py prune` for rows an older indexer
  admitted. One `index` run reads at most `GOTGAN_RUN_BYTES` (default 64 MiB,
  floor 1 MiB) and reports `bytes_read`/`files_pending`; the per-file offset
  resumes the backlog on the next run instead of reading whole rollouts into
  RAM (Termux RSS ceiling 2.0 GB).
- **feat(nunchi): `gotgan` — nunchi's own verbatim transcript store, opt-in beside MemPalace (#2331 P1).**
  `claude/hooks/nunchi/gotgan.py` indexes Claude/Codex/Piri JSONL into one
  owner-only SQLite file (`$NUNCHI_HOME/gotgan.db`) with stdlib `sqlite3` only:
  an FTS5 `trigram` index for identifiers and 3+ character terms, plus a Hangul
  bigram FTS5 index matched as a phrase so 2-syllable Korean words (which a
  trigram index cannot see) still hit. Tool calls/results, hidden reasoning,
  `<system-reminder>` blocks and nunchi's own Codex feed prompt are never
  indexed; indexing is append-only by byte offset, re-indexes rotated files, and
  skips symlinks/foreign-owned files. Optional model2vec static embeddings are
  fused with reciprocal-rank fusion when installed; otherwise search is
  lexical-only. `nunchi.py` gains `verbatim_excerpts()` with
  `CCC_NUNCHI_VERBATIM_BACKEND=mempalace|gotgan|both` — the default stays
  `mempalace`, so live behavior does not change until a node opts in. No cron or
  setup wiring yet (P3).
- **The timed-test follow-up scan now has its own cron installer (#2324).** `scripts/install-timed-followup-scan-cron.sh` (dry-run by default, `--apply`, `--remove`) renders one managed entry, marker `# ccc-node:timed-followup-scan`, that runs `timed_test_deadline_scan.py --mode followup --include-closed-days N --notify LEVEL --exit-nonzero-on-findings` once a day at 09:35 KST against the deadline scan's repos file. It logs to `timed-followup-scan.cron.log`. Defaults are `--include-closed-days 45` and `--notify high`, with env overrides under `CCC_TIMED_FOLLOWUP_SCAN_*`, and every option is written to the install record so a self-update replay keeps it. It is separate from `install-timed-test-deadline-scan-cron.sh` for three reasons: followup mode reports only followup findings and would replace the `expired` entry, install records are one per installer file, and neither marker is a prefix of the other, so installing or removing one lane leaves the other's block alone. ccc-doctor registers the marker (`cron gen timed-followup-scan`), and followup-mode owner notices now point to the new log.
- **A cut agent-cron owner notice now keeps a local full copy and says where it is (#2324 (3), option B).** When a notice has to cut a shown stream at 900 characters, the full notice, with the same redaction, is first written to `~/.claude/state/agent-cron/full-output/<runId>.txt`. The file is 0600 and written atomically into a 0700 directory that is never opened through a symlink; `CCC_AGENT_CRON_FULL_OUTPUT_DIR` overrides the location. The notice ends with that path, and the spool record and run result carry `fullOutputPath`. The newest 200 files are kept. Previously the rest of the body was dropped without any marker. Owner recipients only. Nothing is written to GitHub or any other remote.
- **`ccc-doctor` now warns when an account that does not run the harness still wires Claude hooks (#2323).** `setup.sh` and self-update only refresh the account whose home the live bridge serves, so a retired lane's `~/.claude/settings*.json` keeps firing frozen hooks in any session that account opens (observed: a retired root lane ran 17 hooks from 09-11 once a root login was issued). The new read-only `nonharness-account-hooks` row scans `/root`, `/home/*` and the doctor's own account, skips the harness (every bridge-served `--path`, every bridge owner's login home, and any `~/.claude` resolving to a harness one), and reports path, hook count and sanitized event names only — never command text. Accounts it cannot read, symlinked settings and unparseable files are listed, not flagged; another account's file can never abort the doctor run. Nothing is edited. Test seam: `CCC_DOCTOR_ACCOUNT_HOMES`.
- **The Claude distill hook no longer lets a replayed old backlog overwrite a newer `resume.md` (#2320).** `local-memory-commit.py` now orders its resume write the same way the bridge sink does: when the current resume header carries a `captured_at` strictly later than this job's capture time (`CLAUDE_DISTILL_CAPTURED_AT`, the pending-journal enqueue time), the resume is kept and only the facts merge (`local-memory: resume kept reason=newer-capture`). A header-less current resume falls back to the #2309 file-mtime proxy. Equal capture times still write (the later commit wins, matching the sink). A run without a capture time (outside the pending journal) writes as before, since it has nothing to order by. The hook cannot import the sink at runtime, so it mirrors the sink's header parser; a bridge test asserts both read the same `captured_at` from shared fixtures.
- **feat(doctor): `distill empty snapshots` flags zero-byte distill "successes" (#2316 C).**
  A distill job that reaches `snapshot_done`/`extraction_done` on an empty
  snapshot reports success at every layer while the session's memory is lost,
  and has no `error_code`, so `distill snapshot refusals` never saw it. The new
  read-only row counts such jobs from the last 7 days — every
  `extraction_accounting` attempt with `snapshot_bytes=0`, or, without
  accounting, a stored snapshot with `byte_count=0` — per journal label
  (`telegram_bot`, `ccc-matrix`, and the `/danso` journals). It shares the
  regular-file-only journal scan with the refusal check (#2308) and prints only
  counts, timestamps and labels.
- **Self-update now refreshes the launch of registered web MCP servers
  (#2315).** #2300 moved `searxng`, `context7` and `firecrawl` from `npx -y`
  to the global install's `node <cli>`, but `setup.sh` only ran
  `claude/mcp-setup.sh --family-only`, so nodes that had registered them
  earlier kept a resident `npm exec` wrapper per server per session.
  `setup.sh` now also runs the new `mcp-setup.sh --web-launch-only` from the
  managed checkout. It re-registers only entries that are already at user
  scope, use a launch the script produced, and differ from the current global
  install. The entry's env, including the Firecrawl key, is kept verbatim and
  never printed. An identical entry is not rewritten, and a custom launch or an
  unregistered server is left alone. Nothing is installed: a server without a
  global install is skipped with a log line. A failed re-add restores the
  previous launch. Failure is a warning; `CCC_SETUP_WEB_MCP_LAUNCH=0` opts
  out.
- **agent-cron no longer fires last year's occurrence for a freshly added date-pinned cron task (#2314).** A never-run cron-kind task without `notBefore` scans occurrences from 366 days back, so a one-shot such as `0 9 15 10 *` with `maxRuns 1` added on October 14 was due immediately with `scheduledAt` of the previous October 15, burned its only run, and was disabled before the real date. `add` now defaults `notBefore` to the creation time (UTC, seconds precision; `add --at ISO8601 <task-id>` overrides the clock, an invalid `--at` exits 2 without writing) for cron-kind schedules when `--not-before` is not given, so the existing `notBefore` floor starts the scan at creation. No new task field: `notBefore` is already in the schema, so a rollback to an older build can still read the store. An explicit `--not-before` is kept, interval and `at` one-shot schedules are not stamped, the `lastRunAt` floor is unchanged, and existing tasks in the store are not rewritten. To allow a deliberate catch-up, pass an earlier `--not-before`.
- **fix(memory): hook-path resumes carry their capture time, and a rollback no longer rewrites unchanged memory files (#2310).** The node-global bridge sink ordered a hook-written (header-less) `resume.md` by its file mtime — when extraction finished, not when the CLI session was captured — so a bridge capture taken in between was wrongly kept out. `local-memory-commit.py` now stamps the same `<!-- ccc-node:distill captured_at=… provider=claude -->` header the bridge sink reads, using the pending job's `created_at` (the moment the hook pinned the transcript), passed to the re-entered `distill.sh` as `CLAUDE_DISTILL_CAPTURED_AT`; a `pending-drain.sh` replay of an old backlog keeps that original time. Runs outside the pending journal stay header-less (mtime ordering, as before). `LocalMemoryTransaction` rollback and crash-recovery abort now restore only targets that differ from their pre-image, so a facts-only rollback no longer bumps `resume.md`'s mtime.
- **fix(doctor): `distill snapshot refusals` only reads regular job files and labels danso journals apart (#2308).** A `*.json` FIFO in a distill journal hung `ccc-doctor` forever and symlinked entries were followed. The scan now skips any entry that is not a regular file (`is_file(follow_symlinks=False)`, matching the bridge journal's `O_NOFOLLOW` regular-file rule) and reads through a non-blocking `O_NOFOLLOW` descriptor, so an entry swapped after the scan is skipped too. The status row now names the journal (`ccc-matrix/danso`, `telegram_bot/danso`) so a danso refusal is no longer indistinguishable from a Claude one.
- **fix(memory): an umask-created Claude transcripts directory no longer silently drops every distill (#2306).** The distill snapshot refused a group/other-accessible `~/.claude/projects/<slug>` (0755/0775 from the umask) and every job terminalized as `invalid_snapshot_request` with no log line — two nodes lost days of memory. The bridge now tightens its own transcripts directory to 0700 at start (creating it 0700 if absent) and on read, through an `O_NOFOLLOW` descriptor, logging a warning; symlinks, non-directories and foreign owners are still refused, and every transcript file keeps its own uid/nlink/mode check. A terminal snapshot refusal now logs its reason (plain reader messages only; `ValueError` subclasses log just their class name). `ccc-doctor` gains `claude transcripts dir` (served directory mode) and `distill snapshot refusals` (7-day `invalid_snapshot_request` count), both read-only.
- scripts: `scripts/fleet-metrics/fleet_merge_metrics.py` measures the fleet's GitHub merge pipeline per repo over N days, read-only via `gh api`: merged PRs/day, PR cycle time, merge-queue wait (`ADDED_TO_MERGE_QUEUE` → merged), merge-group count and **effective batch size** (merged PRs ÷ speculative groups), group wall time, and workflow runs/minutes/failure rate by event. Writes `merge-metrics-<stamp>.{json,md}`; one repo's API failure is reported in its row and does not stop the others; `/actions/runs` 1,000-run cap is flagged. Offline unit tests in `fleet_merge_metrics_test.py`; operator doc `docs/fleet-merge-metrics.md`. Baseline 2026-10-14: effective batch ≈ 1.0 despite 5-entry queues → merge-queue `min_entries 2` + `wait 3 min` applied to ccc-node, family-messenger, a2a-nexus with a D+14 re-measurement (#2302, Wiki DOC-3932).
- **fleet-metrics: the effective merge-queue batch is no longer overstated when `/actions/runs` hits its 1,000-run cap (#2302).** Groups were counted only from the capped run list while the numerator counted every PR merged in `--days`, so a 30-day ccc-node run read 2.05 against ≈0.95 measured on an uncapped window. When the run list is capped, `fleet_merge_metrics.py` now divides only the PRs merged since the oldest fetched run, marks the value `*` in the table and records the window in `batch_since` / `batch_merged_prs`. `docs/fleet-merge-metrics.md` records the #2302 verdict: batching reverted on 2026-11-13.
- **fix(memory): a replayed distill backlog no longer overwrites a newer CLI resume (#2301 L3).** In node-global (off/curated) mode the bridge sink orders `resume.md` by the bridge-recorded `captured_at` in its header, but a resume with no stamped capture — the hook-path CLI resume (header-less) or a pre-#2297 audience header — was always overwritten, so a month-old backlog could replace today's CLI resume. Such a resume is now kept unless the new capture is strictly later than its file mtime (both host-clock times, never model output). A job without a capture time still overwrites, as before; facts are always merged.
- **fix(memory): resume.md sink header can no longer lose `captured_at`, and is no longer injected (#2301 L1/L2/L4).** The bridge distill sink now writes `captured_at` first in the `<!-- ccc-node:distill … -->` header, normalizes `captured_at`/`distilled_at` to fixed-width UTC (model-authored `distilled_at` was unbounded), and budgets only the body so the header is never truncated at any `CCC_RESUME_WRITE_MAX_BYTES` (≥256). Older headers with a trailing `captured_at` are still honored for ordering. `load-memory.sh` drops that first-line header (closed or budget-truncated) from the injected "직전 세션에서 이어서" block; the file keeps it.
- mcp: stdio web MCP servers (searxng, context7, firecrawl) now launch from a global npm install as `node <abs cli>` on every platform, not only on Termux. `npx -y <pkg>` kept a resident `npm exec` wrapper plus an `sh -c` per server per session. Measured on a 4 GiB node: ~266 MiB per session (searxng 180→95, context7 212→103, firecrawl 205→132 MiB, same tool lists), about a quarter of the 1024 MiB session-guard limit (#2298). `claude/mcp-setup.sh` installs the package globally when missing; on Linux it falls back to `npx -y` with a notice when no global install is possible (Termux still skips). The bridge's curated web MCP (`bridge/core/web_mcp.py`) resolves the global install from `$PREFIX`, `npm_config_prefix` or the prefix of the `node` on PATH, and falls back to `npx -y` when the package is absent. To take effect on an existing node, install the packages globally (`npm install -g mcp-searxng firecrawl-mcp @upstash/context7-mcp`, or re-run `claude/mcp-setup.sh`) and start new sessions. Re-running the script does not upgrade global installs; use `npm install -g <pkg>@latest` (#2299).
- bridge: `CCC_BRIDGE_MEMORY_MODE=off`/`curated` now save session memory to the node-global state instead of orphaning it (#2296). The bridge owns distill in every mode (it injects `CCC_BRIDGE_DISTILL_MANAGED=1`, so the Claude distill hook stands down), but its local sink was only composed for `audience-scoped`; on `off`/`curated` every extraction completed and then sat as `local_sink_status=unroutable`, and `memory-facts.jsonl`/`resume.md` stopped advancing. A node-global route of `CodexDistillLocalSinkWorker` now writes route-free jobs into the unscoped state dir (`$CCC_STATE_DIR`, else `<claude-root>/state`) with the hook path's bounds and refreshes `ccc-memory-index.sh` against that state with the node's own Wiki/index policy; no audience nunchi feed is kicked (global nunchi keeps reading the journal via `ingest-cron.sh`). Privacy gate: the global sink is composed only for a resolved `owner-operator` bridge whose session scope is not `shared-all` (otherwise logged once at startup; behavior unchanged). Already-orphaned `unroutable` jobs are adopted once and then marked `done` (idempotent) and are exempt from journal retention until adopted. The shared `resume.md` is ordered by the bridge-recorded snapshot `captured_at` stamped in its header, never the model-authored `distilled_at`: an older capture never replaces a newer bridge resume, a header-less resume is overwritten, and facts are always merged. `audience-scoped` composition and routing are unchanged and never adopt route-free jobs. `ccc-memory-check.sh` adds a body-free `freshness` section — last nunchi `peer_facts.created_at` (while nunchi is on) and, independently, the last write of `memory-facts.jsonl` (missing = `unknown`) — that turns `stale` past `CCC_MEMORY_STALE_HOURS` (default 72). `docs/memory.md` and `bridge/.env.example` now state that the mode picks the audience partition, not whether memory is saved.
- bridge: the session resource guard no longer evicts a session whose Claude CLI is mid autonomous turn or still owns run-in-background tasks. The registry marks only bridge-submitted turns active. A turn that Claude Code starts by itself after a `<task-notification>` therefore looked idle, and on a small host the tree-RSS branch (`rss ≥ limit && active_sessions == 0`) closed the session and SIGKILLed the running tool (field case: `wiki-agent pr` exited 137 six seconds in on a 4 GiB node whose idle tree already sat at ~1015 MiB against the 1024 MiB floor). Claude sessions now expose `autonomous_turn_inflight()`. The guard peeks each idle candidate and skips it while that seam, or `background_workload_snapshot()`, reports work; a failing probe counts as busy. A session is never pinned: a closed session or a dead reader (`provider_reader_alive()` false) is reclaimable as before, and a background task counts only while it is younger than 24 h (per task: one forgotten task does not unpin a fresh one). Busy sessions are filtered out before TTL/LRU/RSS selection, so the LRU cap is filled from genuinely idle sessions. The abandoned-turn discard window counts as busy too. The Codex runtime recycle waits the same way. Busy sessions that the guard would otherwise have evicted (TTL expiry, LRU-cap or memory pressure) are counted as `busy_deferrals` in the resource snapshot and logged only when the count changes (#2291).
- skills: `scheduled-verification-with-session-fallback` no longer presents a `systemd-run` transient timer as the default for every wait. A transient unit lives under `/run/systemd/transient/` and is gone after a reboot, so it is now tier 1 only for short waits that cannot cross one; any multi-hour or overnight wait, and any observation-end or hold-expiry action, goes to a persistent unit (`Persistent=true`) or crontab. The skill also adds a pre-check for a reboot that is already queued (`/run/systemd/shutdown/scheduled`, `reboot-required`, the `Automatic-Reboot` policy) and notes that `Automatic-Reboot "false"` does not cancel a queued `shutdown -r`. Field case: a 24 h production observation lost its T+24h snapshot and its hold-expiry timer to an unattended 03:15 reboot (#2287).
- skill-promotion: an exporter's `blocked` diagnostics (a triggerless legacy envelope it deliberately leaves in place, #2099) no longer fail the publisher collect. `_collect_envelopes` folded them into `errors`, so `ok` went false and the nightly line read `promotion-collect failed` on every run whose source rotation reached that outbox — seoseo alternated failed/ok on 2026-10-08..12 (gongmyoung-lane, 9 such envelopes) while the same runs published other sources normally, and one-envelope manual removals kept "fixing" it. The collect result now carries them in a separate `blocked` list; the sweep logs a shape-checked `promotion-collect-blocked count=N [source:name:code,…]` line and `ccc-doctor` warns (with the fix-or-quarantine action) while any remain. The publish-loop trigger check for an envelope an older exporter still served stays a real error (#2285).
- **feat(skills): additive `lifecycle` field in the node-local skill ledgers (#2283, part 1 of 3).**
  One vocabulary (Wiki DOC-3903 TM-3906) is now written next to the existing
  fields — nothing renamed, no gate/cap/order change:
  `skill-review.sh` staging → `drafted` (meta.json + index row), draft-gate
  reject → `archived:draft-rejected` (meta + manifest row); `prescreen.py` →
  `prescreened:<verdict>` in prescreen.json, `archived:prescreen-reject` in the
  archive manifest; `pending_expire.py` → `archived:expired`; `autoinstall.sh`
  → `installed@<sha256[:12]>` (legacy path, meta + install ledger) /
  `installed` (incremental path, no per-iteration sha) / `approved` (owner
  `apply`); `/skillsuggest` manual approve → `approved`, reject →
  `verdict:reject`; `curator.py` archive → `archived:curated` (marker + usage
  record, dropped again on restore). `skill-review.sh reindex` derives a
  `lifecycle` for every index row: the directory suffix stays authoritative
  and a meta.json value is only adopted when it agrees (an owner approve leaves
  meta.json at `drafted`); archive rows map `pending-90d` → `archived:expired`.
- **test(skills): install-path suites no longer write into a live danso skills dir.**
  `autoinstall*.test.sh`, `codex-autoinstall`, `curator`, `gate-sim` and
  `ownership*.test.sh` now unset `CCC_DANSO_STATE_DIR`/`DANSO_SKILLS_DIR`.
  An operator shell on a danso node exports them, and the danso lane (#1659)
  resolved its install root from them, so a fixture without an explicit root
  installed `danso-route-skill` into the node's real
  `<state>/home/.pi/agent/skills` (found and removed on nosuk).
- **feat(skills): `lifecycle` on promotion ledger rows and `installed.json` (#2283, part 2 of 3).**
  `ccc-skill-promotion.py` derives the stage centrally in `_append_ledger`
  from each row's existing kind/outcome/status, so no write site changes and
  operational rows stay untouched: node stage row → `staged`; kind-less
  publish row (`pr-opened`/`existing-pr`) → `published`; consumed
  `a2a-verdict` → `verdict:<approve|revise|reject>`; `a2a-intake-promoted` →
  `approved`; `a2a-intake-superseded` → `archived:superseded`. An explicit
  `lifecycle` from the caller wins and the caller's dict is not mutated.
  `ccc-fleet-skills-sync.py` writes `lifecycle: "installed@<commit>"` on every
  `installed.json` skill row (duplicating the top-level `commit` on purpose so
  each row is self-contained). Wiki DOC-3903 TM-3906 vocabulary; additive only.
- **feat(skills): lifecycle table in `ccc-skill-usage-report.py` (#2283, part 3 of 3).**
  `node` reports gain a body-free `lifecycle` section read from
  `pending-skills/index.jsonl` (last row per draft wins) and the fleet-skills
  `installed.json` receipt: per-stage draft counts, whole-day pending dwell
  for undecided drafts, malformed-row count and installed rows. Rows from
  before #2283 are derived from `status`/`prescreen` with the `reindex` rules.
  `aggregate` merges them into `lifecycle.stages`, `archive_reasons`,
  `pending_dwell_days` (count/median/p90/max), a per-node table and
  `nodes_without_index`, and the text output prints a "skill lifecycle"
  section. On nosuk's live queue (94 drafts) it reports pending dwell median
  4.0d / p90 8d / max 13d, 6 archived (3 expired, 3 draft-rejected).
- **test(skills): the #2283 index assertions in `ccc-skill-autosave.test.sh` no longer race the staging child (#2283).**
  `skill-review.sh` stages drafts in a detached setsid child that moves
  `SKILL.md` into place, then writes `meta.json`, appends the
  `pending-skills/index.jsonl` row and only then logs `staged id=…`. The test
  waited for `SKILL.md` alone and counted index rows immediately, so on a
  loaded runner it read 0 rows: the three "direct staging" assertions failed
  together (merge-group run 39034497754; ~1 in 3 local runs on `main`
  `a5c7f54c`). A shared `wait_staged` now waits for `SKILL.md` **and** the
  post-append `staged id=` log line, for both the direct and the sweep path,
  and each wait is an assertion of its own. With a 2 s delay injected between
  the `SKILL.md` move and the index append, the old test fails exactly those
  three assertions (PASS=188 FAIL=3) and the new one passes (193/193). Test
  only; `skill-review.sh` is unchanged.
- skill-review: `pending-skills/index.jsonl` is written again. The per-draft append in `skill-review.sh` ran `jq` without `-n`, so it read the hook's already-drained stdin and emitted nothing — the index stayed 0 bytes on every node since #183 (2026-06-26) and nothing read it, so nothing noticed. The append now uses `jq -n` (and records the provider), and a new `skill-review.sh reindex` / `ccc-skill-autosave.sh reindex` rebuilds the index atomically from the queue: one row per draft directory with the status taken from the approve/install/reject rename suffix and the prescreen verdict, plus `archived:<kind>` rows from the archive manifests; a previous non-empty index is kept as `index.jsonl.bak-<ts>`. The nightly sweep runs the rebuild after drafting so every node heals on its next run. First step of the lifecycle ledger work (#2283).
- deps-lock: the weekly lock-pair bot PR is opened by the org-owned `jinwon-deps-bot` GitHub App instead of `GITHUB_TOKEN`. Since 2026-09-14 the repository setting "Allow GitHub Actions to create and approve pull requests" is off, so `gh pr create` failed four Mondays running and only orphan `deps/lock-pair-*` branches were left; the setting stays off because it would also let every workflow token approve PRs. The workflow mints a one-hour installation token (`actions/create-github-app-token` v3.2.0, `pull_requests: write` + `contents: read`, this repo only) and `scripts/ccc-deps-lock-pr.sh` uses it for PR list/create/edit/close only (`CCC_DEPS_LOCK_PR_GH_TOKEN`); pushes, dispatch and run approval keep `GITHUB_TOKEN` (now `pull-requests: read`), and superseded bot branches are deleted with `git push --delete` because the App cannot delete branches (#2276).
- **self-update and `install-nunchi.sh` derive `HOME` when the launcher gives none (#2275).** A manual self-update started with `systemd-run` (no inherited environment) re-applied `scripts/install-nunchi.sh` on 2026-10-12 and the installer died under `set -u` at `CLAUDE_DIR="${CCC_CLAUDE_DIR:-$HOME/.claude}"` ("HOME: unbound variable"), so the tick ended `reapply-failed` with the crontab restored, the next attempt reported `activation-incomplete`, and the owner received two alarms for what the third retry then completed. `ccc-self-update.sh` now exports `HOME` from the shell's passwd/tilde fallback when it is unset (every installer it re-applies inherits it; a caller-set `HOME` is never overridden), and `install-nunchi.sh` carries the same guard for standalone runs. Tests: a HOME-less tick in `ccc-self-update.test.sh` re-applies a stub installer that records the `HOME` it saw; `install-nunchi.test.sh` runs `--status` with `HOME`/`CODEX_HOME` unset and asserts no unbound-variable death. Operators launching the script by hand should still pass `--property=Environment=HOME=…` (bridge-detached-self-restart skill); this change makes the omission harmless instead of alarming.
- scripts: new `journal_silence_watch.py` pages when a systemd unit's journal stops showing an expected line (e.g. `POST /notification`) for `--max-silence-min`. A webhook receiver stays green on every server-side check while its sender — a phone automation app whose task queue hung — silently stops posting; a 2026-10-11 outage went unnoticed for ~16 hours that way. Change-based paging through a 0600 state file (`NEW` once, `STILL` every `--still-every-min`, `RECOVERED` once with the outage span), an unreadable journal is `UNVERIFIED` rather than silence, and only timestamps/counts are printed — never the matched journal text. Exit 1 is the page: run it as an agent-cron `command` task with `telegram-owner-on-failure` and `--failure-alert-after 0` (#2273).
- nunchi judge: Claude verdicts now request CLI structured output (`--output-format json --json-schema`, the verdict schema minus its `$schema` meta key; opt out with `NUNCHI_JUDGE_CLAUDE_STRUCTURED=0`), and auto mode no longer falls back to Codex/GPT unless `NUNCHI_JUDGE_CODEX_FALLBACK=1` — a failed Claude verdict fails closed to human. `install-nunchi.sh` passes `CCC_NUNCHI_JUDGE_CODEX_FALLBACK` through and stamps `NUNCHI_JUDGE_PROVIDER=codex` on Codex-runtime nodes (#2271).
- doctor: `dns resolver mode` no longer aborts the whole run when the tailscale state file cannot be stat'd. On a non-root doctor (a `User=<user>` bridge node) `/var/lib/tailscale` is `0700 root`, so Python 3.12 `Path.exists()` raised `PermissionError` and every later check was skipped; the fleet `fleet-doctor-sweep` reported that node as `DRIFT doctor_exit=1` three days running. Unknown presence still evaluates the world-readable `/etc/resolv.conf`, so the #2207 MagicDNS-only shape stays a 경고; a clean file becomes 경고 `확인 불가 (tailscale state … unreadable)` with a rerun-as-root hint (#2268).
- nunchi judge: on the Claude lane, a `clear`/`human` verdict that omits only the `supersede_proposal` key is now read as a null proposal (audit note `claude:proposal-defaulted`) instead of failing closed to the Codex/GPT fallback; a `conflict` verdict without a proposal, any other missing/extra key, and the whole Codex lane stay strict (#2267).
- **`post-edit-lint.sh` now defers to the repo's own ruff config and reports only findings on edited lines (#2265, follow-up to #2261).** The hook always passed `ruff check --select E,F`, and a CLI `--select E` re-enables a configured `ignore = ["E501"]`, so a one-line edit in this repo returned 98 pre-existing E501s that CI (plain `ruff check`) does not flag. When `ruff.toml`, `.ruff.toml` or a `pyproject.toml` with a `[tool.ruff` table sits between the file and the git root (or `/` outside a repo), no `--select` is passed and ruff's own config discovery decides; without a config `--select E,F` stays.
- For a file tracked at HEAD, rule findings are kept only on lines touched by `git diff -U0 HEAD` (a pure deletion touches the adjacent lines); the rest are counted in a trailing `(N pre-existing finding(s) outside the edited lines not shown)` line and the hook stays silent when only pre-existing findings remain. Syntax errors are always kept. Untracked/new files, repos without HEAD, non-git paths and diff failures fall back to the whole file. The header, `additionalContext` shape and always-exit-0 contract are unchanged; the body-free log gains `rules=repo|default preexisting=N`.
- Known limitation: a finding a change causes on an untouched line (deleting the last use of an import gives F401 at the import line) is hidden until CI.
- **The promote merge sweep no longer records a merge it did not get (#2264).** `gh pr merge` exits 0 after *enabling auto-merge* on a repository that allows it (fleet-skills does) and after *enqueueing* on a merge queue; the sweep wrote `state: MERGED` to the ledger on exit 0 alone, `_open_promote_prs` then skipped the still-open batch, and `_promote` opened a duplicate PR every tick — 22 open copies of the same two-skill batch (fleet-skills #435–#456, 2026-10-11/12) and one `SkillPromoteAutoApprove` dry-run notice per copy. Two changes: (1) without an approval of its own (`off`/`dry-run`) the sweep does not call `gh pr merge` on a PR whose `mergeStateStatus` is `BLOCKED` (branch protection waiting for a review) → `waiting-review`; `true` mode still approves first and then enqueues as before. (2) After any merge call it re-reads `state,autoMergeRequest` live and records `MERGED` only when GitHub reports it; OPEN → `promote-pr-auto-merge-enabled` or `promote-pr-merge-pending` with the ledger row left OPEN for the next sweep's live read, unreadable → `promote-pr-merge-unverified`. Tests cover the auto-merge-enabled, queued, unreadable and BLOCKED shapes in both the pre-L3 and L3 sweeps; `docs/skill-autosave.md` describes the new outcomes.
- hooks: new `claude/hooks/ccc-context-stats.py` (#2262) aggregates the last `--days` (default 14) of Claude Code session transcripts — compaction count, tool-result chars and the share held by results over `--threshold` (default 20,000 chars), top tools and top files by result size (basenames only), and same-file re-Reads — with `--json` and `--one-line`; it prints aggregates only (no message bodies, tool inputs, full paths, project names or session ids) and skips malformed lines.
- node-status: `/node-status` shows the one-line context-cost summary (the Codex `ccc-node-status` skill is unchanged: codex skills may not reference Claude hook paths).
- skills: `hwp-forge-donor-template-restore-build` gains render-preview rules — review renders at width ≤ 600px / JPEG q70, re-read only changed pages, compare versions through one diff image, and check text with `pdftotext`/`--require` instead of images; `tools-cheatsheet.md` carries a two-line version (seeded only on nodes without a cheatsheet). The token saving is not measured yet — compare before/after with the stats script.
- **Two PostToolUse reminder hooks from the harness-design study (arXiv 2609.20804 §2.4, #2261).** `post-edit-lint.sh` runs right after an `Edit`/`Write`/`MultiEdit` of a `.py` file: `ruff check --select E,F` (override `CCC_POST_EDIT_LINT_RUFF`; PATH, repo venvs, `~/.local/bin`), falling back to `python3 -m py_compile` when ruff is absent, and returns findings as `additionalContext` so syntax errors, undefined names and unused imports are seen before the test turn instead of in CI. Repo-scoped by default (`CCC_POST_EDIT_LINT_SCOPE=all` widens), 5 s timeout, 2 KiB cap with the finding count kept, body-free count log in `$CCC_STATE_DIR/post-edit-lint.log`; `CCC_POST_EDIT_LINT=0` disables. `tool-streak.sh` counts consecutive identical calls (same tool, byte-identical `tool_input`; `Read` excluded) per session and warns once per streak at `CCC_TOOL_STREAK_LIMIT` (default 3) — the Claude lane's counterpart of Danso `CCC_DANSO_TASK_REPEAT_LIMIT`; state holds hashes and counters only, `CCC_TOOL_STREAK=0` disables. Both are reminders, never gates (always exit 0), registered in `hooks/hooks.json` and `enforcement-overlay.json`, with hermetic `*.test.sh` suites.
- timed-test-scan: a comment that books only an absolute start (`실행 예약`, `OnCalendar`, `시작`, `starts at`) plus relative offsets (`T+1/6/12/24h`, `N시간 후`, `+Nh`, `N일 관측`) now yields an inferred deadline of start + largest offset in `expired` mode (confidence `low`, `anchor-offset`); skipped when the comment already states an explicit end, and a later verdict restating the plan never moves the booking. `relative` mode also flags date-less hour offsets (`T+24h`, `24시간 후/뒤/관측`, `48h 관측`). a2a-nexus#1504's Phase 7-B failure sat unjudged ~2 days because neither mode saw it (#2252).
- nunchi judge: `schema-invalid` now carries a body-free reason — `missing=<contract field>`, `extra=<count>` (model-invented key names are never recorded), `type=<contract field>`, `not-object` — so a failing verdict contract can be diagnosed from the audit without storing model output (#2250).
- nunchi judge: an otherwise valid Claude verdict whose rationale overshoots 200 chars is now kept with the rationale cut to the limit and noted as `claude:rationale-truncated`, instead of failing closed into the Codex/GPT fallback; the key set, verdict rubric and supersede proposal stay strict, and the Codex lane (schema enforced in its CLI) is unchanged (#2248).
- nunchi judge: the Claude verdict call now runs with `--safe-mode` and `--effort ${NUNCHI_JUDGE_EFFORT:-low}` so it no longer inherits the node harness (CLAUDE.md, SessionStart memory, output style, hooks) that broke the one-object JSON contract and pushed verdicts to the Codex/GPT fallback; login/limit exits are recorded as `exit-N:<class>` and overlong fields as `rationale-too-long`/`proposal-too-long` (body-free) (#2245).
- skills: the nightly autosave sweep reads an owner-only `~/.config/ccc-node/skill-curator.env` (parsed, never sourced; allow-listed `CCC_SKILL_CURATOR_*` keys only; process env wins) so a node can turn on the two-stage archive with the #1739 v2 60-day floor without hand-editing the managed cron line; `status` and the sweep log show the file state and applied key names (#2239 L1).
- **Skill autosave drafts are gated at draft time — trigger wording, near-duplicates and a per-session cap run before a draft enters `pending-skills/` (#2239, lane L2; follows #1647).** Until now `skill-review.sh` staged any candidate with a name and a frontmatter fence, and the two checks that produce 85%+ of the fleet intake "revise" verdicts (missing trigger wording, duplication) only ran downstream. The staging loop (manual and the SessionEnd hook alike) now rejects a candidate whose `description` lacks trigger wording (`description_trigger.py`, the fleet-skills `TRIGGER_RE` copy), whose name/description resembles an installed skill of the drafting provider (Jaccard ≥ `CCC_SKILL_DEDUP_JACCARD_PCT`, default 60) or an undecided draft already in the queue (stricter `CCC_SKILL_DEDUP_PENDING_JACCARD_PCT`, default 75), and any candidate beyond `CCC_SKILL_REVIEW_MAX_CANDIDATES` per session (default 1; `0` = no cap). Rejected drafts are never deleted: they land in `skill-autosave-archive/draft-rejected/<id>/` (0700/0600) with the normalized `SKILL.md`, `meta.json`, a `reject.json` (`reason` = `description-trigger` | `duplicate` + `matched` | `session-cap`, session, ts, name) and a `manifest.jsonl` row, the review log gets `candidate rejected reason=<reason> name=<name>`, `skill-review-last.json` gains `staged`, `draft_gates` and `rejected: {trigger, duplicate, session_cap}`, and `ccc-skill-autosave.sh pending-restore <id>` can put one back into the queue. `CCC_SKILL_REVIEW_DRAFT_GATES=off` bypasses all three gates (default on); a missing `python3`/helper logs a pass-through instead of rejecting blind, since autoinstall and promotion still fail closed behind this pre-filter. The dedup pieces (`norm_name`, `desc_tokens`, `gate_dedup`, thresholds) moved out of `autoinstall.sh` into the shared `claude/hooks/skill-review/gates-lib.sh`; the installer sources it and its behavior is unchanged.
- **Mechanical fleet-skills promote PRs can be approved by the publisher's own sweep under an owner-switched standing approval — default OFF, dry-run first (#2239, lane L3).** `auto-merge` marked promote PRs ready and tried to squash-merge them, but nothing approved them, so branch protection (1 approval) held every batch for a hand-run relay approval. A new tri-state `CCC_SKILL_PROMOTION_AUTO_APPROVE` / owner `0600` flag file `skill-promotion.auto-approve` (`off` default | `dry-run` | `true`; an unsafe or garbage flag file reads as off) adds a gated approval step to `_sweep_promote_merge` for rows with no creation-time identity hits, green checks and `MERGEABLE`. The sweep fetches the full `gh pr diff` (bracketed by two reads of the same `headRefOid`), requires every changed path to sit under `approved/<audience>/<staged skill>/` (new ledger field `staged_names`; binary, symlink, submodule and unparseable entries block), rescans every added line of every file with the intake scanner and the fleet-identity scan (`approval.json` gets an exact-shape check bound to the batch's reviewed trees), and on any hit reports `needs-human-autoapprove-blocked` with reason codes only, then continues today's flow. `dry-run` records `would-approve-promote-pr` and one `a2a-promote-autoapprove` ledger row per head; `true` runs `approve-via-relay.sh --review-profile P --repo R --pr N --expected-head HEAD --operator-approved --ssh-target T` with `CCC_EXPLICIT_USER_APPROVAL=1`, records `{mode: "approved", profile}`, and enqueues with `gh pr merge --squash --match-head-commit HEAD` (no `--delete-branch` — gh refuses it on fleet-skills' merge queue and the repo deletes merged heads itself; never `--admin`) → `promote-pr-merge-requested`, with the terminal state recorded by the next sweep's live read. A relay failure is `approve-failed` (exit code, ledger row, at most 3 attempts per head) and falls back to today's merge attempt; a PR just marked ready waits one sweep. New knobs `CCC_SKILL_PROMOTION_APPROVE_CMD` (default: the managed Codex `gh-pr-flow/scripts/approve-via-relay.sh`, then the checkout copy; unresolvable → `approve_cmd_missing`), `CCC_SKILL_PROMOTION_APPROVE_PROFILE` (default `seoseo-ai`) and `CCC_SKILL_PROMOTION_APPROVE_SSH_TARGET` (no default → `approve-not-configured`), all accepted by the publisher config file; `status` and `effective` show `auto_approve: {mode, cmd_present, profile, ssh_target_set, blocker}` (presence only). With the mode not off, `promote` requests the profile's actor as reviewer at PR creation (the sweep re-requests it if missing); off leaves the `gh pr create` argv unchanged. First-time approvals and dry-run would-approves are reported to the owner from the promoter itself (push spool event `SkillPromoteAutoApprove`, counts and PR numbers only), so the 15-minute results cron reports too. `gh-pr-flow` (codex and claude copies) and `docs/skill-autosave.md` gain the matching "Standing approval for mechanical fleet-skills promote PRs" section: scope, conditions, everything else still per-PR fresh approval, and revocation by deleting the flag file. The off path's merge call also drops `--delete-branch`: fleet-skills `main` has a merge queue and gh refuses `-d` there, so every sweep merge attempt since the queue was enabled failed even after a human approval (seen on fleet-skills #430, 2026-10-11); the repo deletes merged branches itself.
- **skill-promotion: the publisher's knobs have one declared surface
  (#2239, follow-up to #2232).** Every `CCC_SKILL_PROMOTION_*` knob used to
  live only in whichever process environment happened to run the promoter, so
  the nightly cron line, the 15-minute results collector and an interactive
  `status` could resolve different values with nothing showing which.
  (1) `ccc-skill-promotion.py` now reads an optional owner-only config file,
  `~/.config/ccc-node/skill-promotion.env` (`CCC_SKILL_PROMOTION_ENV_FILE`
  overrides the path): `KEY=value` / `export KEY=value` lines, `#` comments,
  simple quotes stripped. Only `CCC_SKILL_PROMOTION_*` keys are applied, with
  setdefault semantics (process env wins); everything else is counted and
  dropped. A file that is not a regular 0600 file we own is ignored, never
  fatal. `status` gains `config_file` (path, present, error, applied/overridden
  key names, ignored count — never a value) and `effective` (max_prs_per_run,
  revise_daily_cap, revise_round_limit, collect_window, outbox_stale_hours,
  dispatch_ci_wait_sec, remote_brokers …) so it shows exactly what a cron run
  resolves. (2) `ccc-skill-autosave.sh` sources the same file (owner-only
  check, `set -a`) into the collect child before the edge env and restores the
  process env's own `CCC_SKILL_PROMOTION_*` values afterwards, logs one
  `promotion-env file=<path> present=…` line without values, and `status`
  shows the file next to the edge env line. (3) New
  `scripts/install-skill-promotion-results-cron.sh` renders the publisher's
  `*/15` `collect --results-only --lock-wait 0` entry as a managed
  `# ccc-node:skill-promotion-results:begin/end` block (dry-run default,
  `--apply`, `--remove`, `--status`, gen stamp, install record), placed
  directly below the autosave block's `CRON_TZ` pin or opening with its own
  `CRON_TZ=Asia/Seoul`. `--apply` refuses unless `skill-promotion.publisher`
  reads true (exit 5), detects the legacy ad-hoc
  `skill-pipeline-repair-20261004/run-results.py` line
  (`legacy_results_cron: present`) and replaces it only with
  `--apply --migrate-legacy` (exit 6 otherwise). Registered with ccc-doctor's
  cron marker registry and the gen-stamp inputs. New tests:
  `ccc_skill_promotion_config_file_test.py`,
  `install-skill-promotion-results-cron.test.sh`, autosave case 18.
- **Skill curation: turning on archive no longer skips the stale mark, fleet-skills installs get their own ownership class, and a read-only usage report covers the fleet (#2239, #1739, #1648).**
  - **Archive opt-in.** With `CCC_SKILL_CURATOR_ARCHIVE_ENABLED=true`, the curator used to move any autosave skill idle for 90 days straight to the archive, skipping the #1739 two-stage rule. It now archives a skill only when all of these hold:
    - the skill is already marked `stale`;
    - at least `RECHECK_AFTER_DAYS` (30) have passed since the mark;
    - the skill has not been used since the mark;
    - it has been idle for at least `ARCHIVE_AFTER_DAYS` (90). This is now a minimum idle time; set it to 60 for the effective 30 + 30 days in #1739.

    Otherwise the curator behaves exactly as mark-only. A use after the mark either reactivates the skill (clearing `stale_marked_at`) or restarts the recheck window. A restored skill starts again at stage 1. The default (archive off) is unchanged.
  - **`fleet-managed` class.** A skill directory carrying the `ccc-fleet-skills-sync.py` marker `.ccc-fleet-skill.json` was classified `user-owned`. It is now `fleet-managed`. The class is reported, never autonomous-writable, adoptable or archived by the local curator, and still pinnable. It ranks above an autosave marker in the same directory. A marker that is not `0600` or belongs to another manager or provider fails closed as `unknown/unreadable`. Fleet retirement still goes through fleet-skills `retired/`.
  - **New `scripts/ccc-skill-usage-report.py`.**
    - `node [--json]` lists each installed skill with its origin (repo-managed, fleet-managed, autosave, external, user, unknown), usage from the curator's ledger union (no double counting), windowed use, curator state and `stale_marked_at`.
    - `aggregate FILE...|-` merges node reports into archive candidates (idle on every node holding the skill), graduation candidates (used on 2 or more nodes, or 3 or more uses, with a dwell check), never-used skills and per-origin totals.
    - Missing or unreadable telemetry never counts as non-use. Those nodes are listed under `evidence_gaps`.
    - The script is read-only and never prints skill bodies.

    See `docs/skill-usage-report.md`.
- **`ccc-doctor` now warns when node-owned guidance still presents retired Honcho/Supermemory as the current memory stack (#2238).** `setup.sh` seeds `~/.claude/CLAUDE.md` and the MEMORY.md files once and never overwrites them, so nine nodes seeded before the Honcho retirement (2026-09-01, #1436) still told every session to recall from Honcho: recall endpoint, `~/.hermes/honcho.json`, Routing → Honcho. The new read-only `stale-memory-guidance` row scans `~/.claude/CLAUDE.md`, `~/.claude/memories/MEMORY.md` and `~/.hermes/memories/MEMORY.md` per sentence for the old template shapes (`+ Honcho +`, `cached Honcho`, `Honcho — working`, the recall endpoint, `honcho.json`, `→ Honcho`). A sentence that calls the layer retired/legacy/퇴역 is exempt. The row reports file, line numbers and pattern labels only, plus whether CLAUDE.md's `## Memory Stack` … `## Fresh Approval Required` span still matches the template. The action text gives the backup-and-replace remedy. Nothing is rewritten. Test seam: `CCC_DOCTOR_HERMES_HOME`.
- **`setup.sh --refresh-guidance` refreshes retired-memory guidance in node-owned files (#2238).** `seed()` never overwrites `~/.claude/CLAUDE.md` or MEMORY.md, so the Honcho retirement never reached already-seeded nodes. The new standalone mode (combine with `--dry-run` to preview; it installs nothing else) backs up each file to `*.bak-refresh-guidance-<UTC>` and rewrites only managed guidance: the Memory Stack block now delimited by `<!-- ccc:memory-stack:begin/end -->` markers in `claude/CLAUDE.md.template`; on a legacy file without markers, the `## Memory Stack` … `## Fresh Approval Required` span only when it is stale *and* equals a known old template version; and the old Standing Orders reads row / MEMORY.md memory-stack line only on an exact match. A customized span or line is refused and left untouched (exit 1), node-specific sections are preserved, and a second run is a no-op. Detection moved to `scripts/ccc_memory_guidance.py`, shared with `ccc-doctor`'s `stale-memory-guidance` row, whose remediation now points at the new flag and whose `memory-span` comparison ignores the marker lines.
- **The nightly skill-promotion stage/collect no longer skips a whole cycle silently on `promotion.lock` contention (#2232).** On the publisher, a 15-minute `collect --results-only` cron held the lock for ~17 s exactly when the 22:30 autosave sweep reached its promotion block. Stage and collect both tried the lock once, returned `ok: true, status: "locked"`, and the cycle processed nothing (cursor unchanged, no intake PR) with no failure signal anywhere. `ccc-skill-promotion.py run|collect` now accept `--lock-wait SEC` (0–600, default 0 = the previous single try). When a caller asks to wait and still loses the lock, the result is `ok: false, code: "lock_timeout"` (exit 2). The autosave sweep passes `--lock-wait` to both stage and collect (`CCC_SKILL_PROMOTION_LOCK_WAIT_SEC`, default 120; malformed or out-of-range values fall back to 120). A short overlap is absorbed, and a long one goes through the logged failure branch and lands in `last-collect.json` as `ok: false`. A new read-only doctor row, `skill-promotion last collect`, warns when `last-collect.json` is `ok: false` (with a lock-specific hint for `lock_timeout`) or shows the legacy `status: "locked"` skip. Callers that do not pass `--lock-wait` keep the benign `ok: true` locked result.
- **`ccc-doctor` now reports push notifications that nobody delivers (#2223).** On one node Telegram push was turned off while the Matrix consumer drained an overridden `matrix-spool`. Every cron/hook writer kept its default `telegram-spool`, so 9 owner notices sat undelivered for a day. Writers reported `delivery: spooled`, and the bridge health probe only counts the directory its own process consumes. Another node had the same orphan in a root-lane spool next to a user-lane bridge. The new read-only `push spool dwell` row flags any `*.json` record still pending after 30 minutes (`CCC_DOCTOR_PUSH_SPOOL_DWELL_MINUTES`, `0` disables). It checks the writers' default dir (marked `writer-default`), every `*-spool` dir in this and other readable accounts' state dirs (`CCC_DOCTOR_PUSH_STATE_ROOTS` overrides), and fan-out mirror subdirs, deduplicated by resolved path. It reads only file names and mtimes: no record bodies and no other process's environment. `docs/matrix-frontend.md` now warns that the remaining consumer must drain the writers' directory when one frontend's push is turned off.
- **nunchi: `constraints-triage` shrinks the open constraint set reversibly (#2222).**
  #2216 bounded what SessionStart injects. The DB itself still held 1,221 open
  constraints on one node, 1,027 of them from one 2026-08 backfill: the same
  phase rule had been re-extracted by up to ~130 worker sessions.
  `nunchi.py constraints-triage` is a dry-run by default. It runs two steps:
  1. **Fold cross-session near-duplicates.** Two constraints match when they
     share the #2216 40-char key or their normalised tokens reach a Jaccard of
     0.6 (`--threshold`). Normalisation strips punctuation and one trailing
     Korean particle. Clustering is greedy and survivor-first (highest
     `source_rank`, then newest), so an inferred row never absorbs a
     user-stated one. Rules that name issue/PR numbers they don't share never
     fold (#1890 guard). Folded rows close the same way as `merge`
     (`merged-away:#S` / `merged:#D`).
  2. **Retire phase-scoped rules.** A rule is retired when it carries a `§`
     section or an issue/PR anchor and is older than 30 days
     (`--retire-age-days`). Its `valid_to` is set and `because` records
     `phase-scoped: <anchors>`. User-stated (rank 3) rules stay unless the
     owner passes `--include-user-stated`.

  Nothing is deleted, and clearing `valid_to` undoes either step.
  `--fold-only`/`--retire-only`, `--sample N` and `--json` shape the report.

  Dry-run and an apply on a **copy** of the measured DB (live DB untouched):
  1,221 → 759 open (362 folded, 100 retired; 696 with `--include-user-stated`).
  The SessionStart "N건 생략" tail drops from 1,058 to 701, and the row count
  is unchanged.
- **nunchi: `g5-legacy-close` clears the 2026-08 G5 legacy backlog deterministically (#2221, Tier C).**
  G5 (#1264) never auto-clears a decision without a reason. One node had 425
  such open decisions. All came from the 2026-08 distill backfill, none had
  `source_refs`, and no transcript survived to recover a reason. Deterministic
  reason extraction (Tier A) found a reason clause in only 30. The owner chose
  a deterministic, LLM-free cleanup instead.
  `nunchi.py g5-legacy-close` is a dry run by default. It only touches open
  decisions that fail the shared G5 predicate, are below rank 3 (user-stated
  rows are never touched) and are legacy backfill rows: distill author,
  `created_at` in 2026-08, empty `source_refs`, `distill:`/`auto:update:`
  evidence.
  1. **Retag progress logs.** A row is retagged to `task-progress` when it ends
     on a completion, hand-off or in-flight marker (`완료`, `인계`, `착수`,
     `진행 중`, …) and contains no decision word (`결정`, `하기로`, `확정`,
     `보류`, …).
  2. **Policy close.** Every other row gets `because` = `legacy backfill
     2026-08: original reasoning not recoverable (no transcript); closed by
     #2221 Tier C`.

  The review flag is left unchanged, as with `annotate`, and judge-batch
  re-triages the row once G5 no longer holds it out. No row is closed or
  deleted. `--apply` runs in one transaction, re-checks each row as it writes
  it, and records every change in the append-only `g5_legacy_close` table.
  Running it again is a no-op. `--close-only`/`--retag-only`, `--sample N` and
  `--json` shape the run. `curation-authority.test.sh` fails if the command
  ever writes `valid_to` or `review`.
- **nunchi test hermeticity** (#2217): the #1263 backend-health section now pins `NUNCHI_PIRI=0` in `hdialectic`/`hstatus`, like the sections above it. On nodes with the fleet piri install (`/opt/piri/.../dist/cli.js` + `node`), piri joined as a third backend, so killing the stub `claude`/`codex` never reached `outage` and two cases failed locally while CI (no `/opt/piri`) stayed green.
- **nunchi: SessionStart constraint block gets its own budget (#2216).** On a
  node with 1,221 open constraints the assembled block was 169 KB (≈40k tokens)
  per session while facts stayed capped at 3,000 B. `assemble` now bounds the
  constraint block to `CCC_NUNCHI_CONSTRAINT_BUDGET` bytes (default 12000; `0`
  restores the unbounded G4 behaviour): hint-matched constraints first, then
  newest; near-duplicates (same normalised first 40 chars) fold into one line
  with `(+N 유사)`; a tail line counts what was left out and points at the new
  `nunchi.py constraints` listing. Measured on one node: 169 KB / 1,227 lines →
  12.8 KB / 68 lines.
- **gh-pr-flow `merge-queue-watch.sh` no longer reports a merged PR as evicted** (#2208). The queue removes the entry when it squash-lands, so a merge landing between the watcher's PR read (`OPEN`) and its queue read (empty) was reported as `evicted` (exit 10) — observed on pr-shepherd#154, which had merged. An empty entry is now re-confirmed `--settle-tries` times (default 3, `--settle-delay` 5 s, capped at `--interval`) by re-reading the PR and the queue: `MERGED` → `merged`, `CLOSED` → `closed`, a reappearing entry keeps watching, and only a still-`OPEN` PR with no entry yields `evicted` (or `not-enqueued` on the first poll). `--settle-tries 0` restores the immediate verdict. Five hermetic cases added to `merge-queue-watch.test.sh`.
- **`ccc-doctor` now warns before a reboot turns a node's DNS into SERVFAIL (#2207).** Twice on dungae and once on jingun a reboot left tailscaled with no upstream resolver (`no upstream resolvers set, returning SERVFAIL`): the Telegram bridge looped in `initialize()` for 48 min / 10 h, Matrix crash-looped, and both alert channels sat inside the same outage. The trigger is a tailscale-written `/etc/resolv.conf` that lists only MagicDNS, which makes tailscaled start in `direct`/`openresolv` mode and snapshot itself as the system resolver. Three read-only rows: `dns resolver mode` (경고 on that shape, 정상 on the systemd-resolved stub symlink, 해당 없음 without tailscale state), `dns upstream` (resolved must know an upstream besides `100.100.100.100`) and `dns resolution` (one bounded `getent hosts api.telegram.org`; `CCC_DOCTOR_DNS_PROBE_HOST=` disables it). Nothing is auto-fixed; the action text names the per-node remedy (stub symlink + `resolved.conf.d/10-upstream.conf` + tailscaled restart). Test seams: `CCC_DOCTOR_RESOLV_CONF`, `CCC_DOCTOR_TAILSCALE_STATE`, `CCC_DOCTOR_RESOLVECTL_BIN`, `CCC_DOCTOR_GETENT_BIN`.
- **`ccc-self-update` gains an optional `prepare-cmd`, and Termux ships `scripts/termux-prepare-generation.sh` to build and point the prepared bridge generation automatically (#2207 ③).** On Termux the bridge runs from `~/.ccc-node/preparations/<gen>` behind the `bridge-current` symlink, so a fast-forward alone changed nothing: the restart re-launched the old generation and the tick ended `activation incomplete (serving-mismatch)` (two nodes sat weeks behind in October; the 2026-10-09 fleet update needed the same manual sequence again). `~/.claude/self-update.prepare-cmd` now runs after `setup.sh` and before any restart on a changed tick, with its own budget (`CCC_SELF_UPDATE_PREPARE_COMMAND_TIMEOUT_SECONDS`, 3600 s, max 7200) and `CCC_SELF_UPDATE_TARGET_SHA`/`PREVIOUS_SHA`/`REPO_DIR` in its environment; a failure skips every restart, records a `prepare-failed` pending activation with the exit code and budget, notifies, and exits 15, so the previous generation keeps serving. The Termux implementation is idempotent and fail-closed: already serving → no-op; a ready generation for the target → repoint only; otherwise `git worktree add --detach`, inherit `bridge/.env` (0600) from the serving generation, run `termux_prepare.py --verify-reinstall` reusing the serving generation's native wheels when `bridge/requirements.lock.txt` is unchanged (minutes instead of ~1 h), require a `ready` receipt, record the previous pointer and repoint. Nothing is deleted; `--dry-run`/`--status` are read-only. Install: `printf 'exec bash %s/ccc-node/scripts/termux-prepare-generation.sh\n' "$HOME" > ~/.claude/self-update.prepare-cmd`.
- **nunchi's SessionStart injection now passes through `scan-injection.sh`, and its task hint actually reaches `assemble` (#2191).** The block can now carry machine-extracted auto-distill rows (#2186), yet `sessionstart.sh` printed it unscanned while `load-memory.sh` and the Codex loader both scan theirs; the assembled (and legacy `head -c`) block is now redacted / prompt-injection-neutralized the same way, fail-open with a stderr note when the scanner fails. The hint lookup executed the directory (`"$d" --mode local`) in a `scripts/` dir the deployed tree does not have, so `assemble` never saw a task hint; it now resolves `ccc-memory-query.sh` through `find_memory_tool` and runs it via `bash`. `load-memory.sh` also exec'd that tool, which dies with 126 on Termux's missing `/usr/bin/env` (#1157 class), so its memory query silently fell back to `current-task.txt` there; it now runs it via `bash` too. The query line's labels, node name, cwd and `current task` placeholder are stripped before it is used as the FTS hint, so only the real task text and git branch / changed paths rank facts; the legacy path keeps its 3000-byte cap through the scanner.
- **auto-distill: `metrics.py` and `publish_wiki.py` no longer present the retired human AUTO.md review as live (#2186 phase 2).** The owner retired the human verdict step on 2026-10-08 (kept candidates feed nunchi; auto-distill kept on 2026-11-09), but `metrics.py` still titled its verdict section "the real basis for V2" and told reviewers to mark items, and `publish_wiki.py` still described itself as the collector that stages a human-gated Wiki PR. `metrics.py` now labels that section as retired, kept to parse old ledgers and for historical reference, and points to the current signal: nunchi usage (share of sessions whose `assemble` injection carries `·auto` lines, `recall` hits on `auto-distill:` rows). Parsing, JSON keys and exit codes are unchanged. `publish_wiki.py`'s docstring and `--help` start with "RETIRED by #2186 -- do not schedule", and `--apply` prints a one-line stderr warning; behaviour and exit codes are unchanged. The `docs/auto-distill.md` overview table now says kept candidates feed nunchi.
- **auto-distill output now reaches agents through nunchi instead of waiting for a human AUTO.md verdict (#2186, owner decision 2026-10-08).** Measured that day: Wiki AUTO.md unchanged since 2026-08-27 with ~57 of ~920 items judged, daegyo 952 local items with none, and no runtime reader. The new `claude/hooks/nunchi/auto-distill-feed.py` (run from `ingest-cron.sh`, opt-in per node via `NUNCHI_AUTO_DISTILL_FEED=1` or `$CCC_STATE_DIR/nunchi.auto-distill-feed` = `on`) reads the extractor's per-run log incrementally and ingests only gate survivors (`kept[]`; never `quarantined[]`) as nunchi `context` / `procedure` facts, secret-redacted with the extractor's own patterns and tagged `auto-distill:`. `nunchi.py` accepts that allowlisted `evidence_source` tag, and `assemble` labels tagged rows `·auto` and caps them at `NUNCHI_AUTO_DISTILL_SHARE` of the budget (default 0.33) so conversation memory is not crowded out. `auto-distill.py` is untouched, so its evaluation receipt stays valid. The Wiki AUTO.md publication path is retired in the docs. Tagged rows never run nunchi's G1 auto-close or G3 conflict flag (a re-fed or bulk machine row must not close or flag conversation facts), are checked for dedup before any gate, skip the transcript read, carry the session time as `valid_from`, get the same `·auto` label and share cap in `snapshot` (Codex / fallback path), are capped against the fact block rather than the whole budget, and are excluded from `wiki-promote`'s human candidate queue. The feed takes its own lock, reports an ignored `--backfill-days`, survives a corrupt state file and skips a record that fails ingest three ticks in a row.
- **Autosave drafts older than 90 days now leave the pending queue on their own (#2184).** `ccc-skill-autosave.sh run` ends with `pending-expire`: undecided drafts in `pending-skills/` whose `staged_at` (or directory stamp) is at least `CCC_SKILL_PENDING_EXPIRE_DAYS` old (default 90, `0` turns the step off) are renamed into `skill-autosave-archive/pending-90d-<date>/` with one `manifest.jsonl` row each — the same shape as the owner-approved one-off move of 2026-10-07 (4c). Nothing is deleted; decided (`.approved-/.rejected-/.installed-`), human-approved (`meta.approved.json`) and incremental-proposal (`proposal.json`) entries are never touched. `ccc-skill-autosave.sh pending-expire [--dry-run]` runs the step by hand, `pending-restore <name>` moves a draft back, `status` shows the age buckets, and `ccc_doctor` warns when the undecided queue holds drafts older than 60 days (the queue was 603 drafts fleet-wide on 2026-10-08, 211 past 30 days).
- **Undecided autosave drafts are pre-screened by the fleet intake reviewer before a human sees them (#2183).** `ccc-skill-autosave.sh run` step 2c3 (`claude/hooks/skill-review/prescreen.py`) builds the same `skills.skill-intake-review.v1` packet the publisher dispatches and runs `skills-intake-review-handler.sh` locally (rubric 2026-08-28.2, no broker, no edge secret) over up to `CCC_SKILL_PRESCREEN_MAX_PER_RUN` drafts per run (default 20, `0` = off), oldest first. `reject` with a blocker finding — or a name that collides with an installed skill — moves the draft into `skill-autosave-archive/prescreen-reject-<date>/` with a `manifest.jsonl` row (`pending-restore <name>` brings it back); every other verdict stays in the queue as `prescreen.json`, which `/skillsuggest` now shows first. A reviewer failure records `status: error` and moves nothing; three consecutive failures stop the run. `ccc-skill-autosave.sh prescreen [--dry-run]`, `status` and a `ccc_doctor` "skill-autosave prescreen" row (reviewer down / stale / all-error) make the step observable.
- **Provider children no longer inherit their frontend's channel selection (#2177, proposal 1).** The Matrix frontend's agent tool shell carried `CCC_CHANNEL=matrix` and `CCC_MATRIX_CONFIG_PATH`, so a Telegram lifecycle command or `Config.load` run there resolved the Matrix frontend. Every provider child spawn path now withholds the frontend-selection keys (`CCC_CHANNEL`, `CCC_MATRIX_CONFIG_PATH`, `CCC_MATRIX_INITIALIZE`, `SESSION_STORE_PATH`, `CCC_BOT_ENV_FILE`; new `bridge/utils/channel_environment.py`): Piri and crush drop them; Claude (Agent SDK) and Codex, whose transports merge `os.environ` under an overlay and cannot delete a key, receive empty values, which `start.sh` (`${CCC_CHANNEL:-telegram}`) and `Config.load` treat as unset. `BOT_DATA_DIR` and `LOGS_DIR` deliberately stay: the memory hooks (`distill-journal.sh`, nunchi feeds, `jev-review.py`) and `ccc_doctor` locate this frontend's journals and session store through `BOT_DATA_DIR`, and `start.sh` re-derives both from `--path`. The bridge process's own environment is untouched (the Matrix frontend still reads `CCC_MATRIX_*` flags at runtime). A Telegram `start.sh --stop` typed in a Matrix agent shell now targets Telegram without `--channel` and leaves the Matrix frontend running. Known limit: `Config.load` inside such a child resolves `channel=telegram` with the frontend's `BOT_DATA_DIR`; `start.sh` re-derives the data directory, and a direct `python -m telegram_bot` from an agent shell is not a supported lifecycle path (before this change it started a second Matrix frontend). `danso_runtime` now treats a blank `CCC_BOT_ENV_FILE` as unset when guarding the workspace. `tests/test_channel_environment.py` adds 12 cases (6 fail against the previous code: Config.load, Claude, crush, and the composed Piri / Codex / audience-scoped Codex pool child environments); `tests/test_start_channel_guard.py` adds the end-to-end provider-child `--stop` case.
- **`start.sh` no longer acts on the Matrix channel when a Telegram lifecycle command runs from a Matrix provider shell (#2177).** A provider shell spawned by the Matrix frontend inherits `CCC_CHANNEL=matrix` plus that frontend's `SESSION_STORE_PATH` / `CCC_MATRIX_*`; running the Telegram restart there stopped the live Matrix frontend and launched a second Matrix frontend that crash-looped on the `MatrixStore` lock (a Termux node, 2026-10-08). `start.sh` manages only the Telegram bridge — its pid, supervisor and token-lock files live in `<path>/.telegram_bot` whatever the channel, and the Matrix frontend is never started through it (systemd/runit exec python directly) — so `--restart`, `--stop` and a start (`--daemon` / foreground) that resolve to `matrix`, inherited or via `--channel matrix`, now exit `10` before anything is stopped, naming the target channel and the fix. New `--channel telegram` overrides the inherited channel and drops the Matrix-scoped `SESSION_STORE_PATH` / `CCC_BOT_ENV_FILE` / `CCC_MATRIX_*`; `--restart` forwards it to the start it spawns. `--status` is unchanged; the in-tree restart refusal (exit 5) now prints `target-channel=`. The `restart`, `prepared-start` and `stop-drain` shell suites start from a neutral channel so they pass from a Matrix shell. Scrubbing channel variables from provider children (proposal 1 in the issue) is not part of this change: child hooks resolve `BOT_DATA_DIR` for the distill journal and nunchi feeds, so removing it would misroute Matrix memory. `tests/test_start_channel_guard.py` adds 9 cases; 7 fail against the previous script, including "Telegram `--stop` from a Matrix shell kills the Matrix frontend" and "`--channel matrix --stop` kills the Telegram bridge".
- **`bridge-watchdog.sh` no longer mistakes a Matrix frontend for the Telegram bridge (#2176).** The Matrix frontend runs the same `python -m telegram_bot --path $HOME` command line, so the pgrep fallback counted it as "Telegram is up" and a dead Telegram bridge was never restarted while Matrix stayed healthy (a Termux node's crond, 2026-10-08). Both the `bot.pid` alive check and the fallback now apply `bridge/start.sh`'s channel rule: a process whose `/proc/<pid>/environ` carries `CCC_CHANNEL=matrix` is a different service; an unreadable environ or any other value still counts as Telegram, so a live bridge is never turned into a false "down". The restart now calls `start.sh` with `CCC_CHANNEL` / `SESSION_STORE_PATH` / `CCC_BOT_ENV_FILE` / `CCC_MATRIX_CONFIG_PATH` unset, so a crond started from a Matrix shell cannot steer it to the Matrix channel (or into the #2177 refusal). The log line `start.sh exit=` now records the real exit code — `$(ts)` in the same `echo` reset `$?`, so it always logged 0. Debounce and the start lock are unchanged. `bridge-watchdog.test.sh` adds six cases (Matrix-only alive → restart, Telegram alive next to Matrix → no restart, `bot.pid` recycled onto the Matrix pid → restart, unreadable environ → no restart, Matrix caller env → neutral start, failed start → real exit code logged); four fail against the previous script. Stand-in processes are single `python3` processes reaped on exit.
- **Termux: `scripts/termux-bridge-current.sh` is the repo canon of the operator-side `~/.ccc-node/scripts/bridge-current.sh`, `termux-restart-frontends.sh` arms start.sh's one-shot recovery and rolls the pointer back when it fires, and `termux-prepare-generation.sh` scrubs the inherited venv environment before building (#2175; what survived of #2201 after #2212/#2215/#2220).** The launcher resolves `~/.ccc-node/bridge-current` to real paths (`--print-source|--print-job|--print-generation`, honouring a `serving` link), drops the channel-scoped variables a Matrix-spawned shell leaks (`CCC_CHANNEL`, `BOT_DATA_DIR`, `CCC_MATRIX_*`, `VIRTUAL_ENV`, …), appends `--channel telegram` only when the serving generation's start.sh understands it (#2177), and serialises the call with util-linux `flock` or — where Termux has none — an atomic mkdir claim with pid-liveness reclaim (exit 1 after `CCC_TERMUX_LAUNCH_LOCK_WAIT_SECONDS`, like `flock --timeout`). `termux-restart-frontends.sh` keeps using the node's `bridge-current.sh` when present (`CCC_TERMUX_LAUNCHER` overrides; the repo script is the fallback) and, when the live Telegram process (`~/.telegram_bot/health.json` `runtime_generation`) serves a *different* generation than the pointer, passes that generation as `--recovery-source/--recovery-runtime`; on start.sh exit 7 (candidate failed, previous generation verified restored) it moves `bridge-current` back to the restored generation and records the failed target in `bridge-current.rolledback-<ts>`, so the pointer, the serving process and the next Matrix step agree instead of leaving a `serving-mismatch` behind (`CCC_TERMUX_RECOVERY=0` disables). `termux-prepare-generation.sh` now runs `termux_prepare.py` with `VIRTUAL_ENV`/`PYTHONPATH`/`PYTHONHOME`/`ANDROID_API_LEVEL` unset and the venv/generation `bin` entries removed from `PATH` (an inherited venv PATH made the backend probe fail on 2026-10-08). Source-only: nothing is installed or restarted by this change; the node wrapper can later become `exec bash ~/ccc-node/scripts/termux-bridge-current.sh "$@"`.
- **`termux_prepare.py --extra matrix` installs the Matrix frontend extra inside the prepared job (#2175 B).** Nodes serving `CCC_CHANNEL=matrix` used to add `requirements-matrix.txt` to a prepared runtime by hand after the receipt was written. The extra is now installed after the core fresh-install/reinstall scenarios, constrained to the core runtime's own `pip freeze` so it can only add distributions; a second freeze must keep every core line (`extra_matrix_changed_core`), an import probe requires e2e-enabled `matrix-nio` with `olm`, `pip check` passes, and core readiness runs again. The receipt records `extras.matrix` (status, requirements hash, added distributions). python-olm is built against Termux's system libolm from a hash-pinned sdist with an exact-hash build script (the bundled C++ libolm no longer compiles with CMake 4 / clang 21), recorded under `extras.matrix.olm`. The extra stays unlocked by design.
- **`termux-prepare-generation.sh` never promotes a generation the Matrix frontend cannot run (#2175, #2207).** On 2026-10-09 the generations it built with native-wheel reuse lacked the Matrix extra (`termux_prepare.py` installs it only with `--extra matrix`, ccc-node#2202), and switching to them crash-looped the Matrix bridge on both Termux nodes twice while the Telegram bridge reported healthy — the restart verifier only watches Telegram. Now, when the node runs the Matrix frontend (`~/.ccc-matrix` or the runit service; `CCC_TERMUX_MATRIX_FRONTEND=1/0` overrides), the build passes `--extra matrix` whenever the target's `termux_prepare.py` supports it, and every promotion — a fresh build or an existing ready generation — is gated on `job/runtime/bin/python -c "import aiohttp, nio"`; a generation without the extra is kept for diagnosis and refused with exit 4, pointer unchanged. `--dry-run` reports `extra=…`.
- **`termux_prepare.py --reuse-wheels-from <prior-job>` reuses a same-node job's native wheels when nothing that determines them changed (#2175).** Every Termux generation rebuilt the five native wheels from scratch (about 45 of 50 minutes) even with an unchanged lock, and one Termux node produced bit-identical wheels three builds in a row. The new flag accepts only a ready, owner-private prior job whose receipt matches this run's Android API, linker profile, both lock hashes and full toolchain record; it seeds the private pip wheel cache, verifies every native wheel digest, and fails with `reused_wheels_not_used` if bootstrap built one again. Fresh install, readiness and `--verify-reinstall` still run, and the receipt records `native_wheels` mode and source. Measured: 262s instead of 3015s. The driver also now refuses to run from a venv interpreter (`must_run_with_base_interpreter`) instead of failing the backend probe with `No module named 'maturin'`.
- **Termux restart-cmd ships as `scripts/termux-restart-frontends.sh`, and its Matrix step now proves the restarted frontend survives instead of comparing generation names (#2175, DOC-3768 ④).** The node-local `restart-frontends.sh` restarted the Telegram bridge through `bridge-current`, then made the runit Matrix frontend follow the pointer and logged `matrix restarted: running=<gen> want=<gen>` as soon as the new cmdline carried the wanted generation — on 2026-10-09 that line reported success twice while Matrix was crash-looping on `ModuleNotFoundError: aiohttp`, and self-update recorded the tick as activated. The step now waits for the bridge's own `health.json` to show a process started at/after the restart on the wanted generation (`runtime_generation.python_prefix`), then holds `CCC_MATRIX_SURVIVE_SECONDS` (60) requiring the same pid throughout, `sv status` uptime ≥ window for that pid (runit resets it on every crash) and `service.state == available`; otherwise it exits 3 so self-update classifies the restart as failed and notifies. The pointer is never rolled back by the script (Telegram serves the same generation; the previous target stays in `bridge-current.prev-<ts>`). The window is truncated to what `CCC_BRIDGE_RESTART_DEADLINE_EPOCH` leaves (floor 20 s); a busy Matrix still defers to a detached follower. New read-only modes: `--verify [seconds]` judges the current process with the same rule, `--dry-run` shows pointer/running/sv state. Install: `printf 'exec bash %s/ccc-node/scripts/termux-restart-frontends.sh\n' "$HOME" > ~/.claude/self-update.restart-cmd`. `termux-restart-frontends.test.sh` 22/22 (hermetic fakes for `sv`, `bridge-current.sh`, health.json).
- **Agent-facing templates no longer point at the retired Honcho memory (#2163).** `claude/CLAUDE.md.template`, `claude/hooks/tools-cheatsheet.md` and `hermes/memories/MEMORY.template.md` still described Honcho as the live working-memory layer and taught its dialectic recall call, although Honcho was retired fleet-wide on 2026-09-01 (TM-2029 phase 3, plumbing removed in #1436). They now name nunchi (`nunchi.py recall` / `dialectic`) as the per-node working memory and state that Honcho is retired, so sessions stop querying it and stop reporting a missing `~/.hermes/honcho.json` as a fault. These files are seeded only when absent, so already-installed nodes keep their old copies until updated separately.
- **agent-cron prompt tasks now honour `timeoutSec` beyond 25 minutes
  (#2156).** The prompt path passes `CCC_HEADLESS_TIMEOUT=<timeoutSec>` to
  `ccc-headless`, whose own `timeout -k 30` wrapper defaulted to 1500s no
  matter what the task asked for — a `timeoutSec: 10800` runbook run was
  killed at 25 minutes with no verification, retry or record step. An
  explicit `CCC_HEADLESS_TIMEOUT` already in the environment still wins. The
  outer `subprocess.run` wait is `timeoutSec + 60s` so the runner's kill grace
  fires first and the run is reported as the runner's exit 124.
- **Skill promotion: collect from a lane owned by a different remote account, and report outboxes nobody collects (#2153).** Collect entries now accept `identity=alias`. `export` and `ack` dial `alias`, while the envelope node is still checked against `identity` (#1067 guard unchanged), so a lane that moved to another remote user no longer needs the identity alias re-pointed. `run` and `status` report `outbox: {pending, oldest_created_at, stale}`, where `stale` means a servable envelope has gone uncollected longer than `CCC_SKILL_PROMOTION_OUTBOX_STALE_HOURS` (default 72). The autosave sweep logs a dedicated `promotion-outbox-stale` line. Previously a collector reading the wrong account returned `ok` with zero envelopes, and an unserved backlog sat for weeks with no signal.
- **timed-test-scan no longer ignores an early verdict that restates the
  deadline it beat (#2149).** `booked_at` (the start of the early-verdict
  window, #2043) now counts only hits that can be a booking: mentions demoted
  as `already-settled`, `already-settled-comment` or `past-at-posting` are
  records of a deadline, not new bookings. A verdict comment such as
  "예약 종료 시각(2026-10-08 09:00 KST)보다 앞당겨 끝냈다" (a2a-nexus#2315)
  used to move the window onto itself and come back as `expired-unjudged`
  at high confidence.
- **self-update pages once per unresolved target generation (#2148).** On a
  Termux node running a prepared generation, every new `main` commit made the
  changed tick fail activation and each unchanged tick after it re-report the
  same serving mismatch — two owner alarms a day per node for one cause. The
  activation-incomplete notices (restart failure, external restart failure or
  serving mismatch on the changed tick; serving mismatch or unknown identity
  on unchanged ticks) now go out once per target, remembered in
  `self-update.activation-notified`; later ticks log
  `notify=suppressed reason=already-notified`, still audit and still exit 14.
  A verified activation/reconciliation clears the marker and a new target
  replaces it. Unhealthy-runtime and corrupt-record notices are unchanged.
- **auto-distill: canon lookup passes the query after `--` and never pages
  (#2145).** `canon_snippets` ran `wiki-agent find <query>`, and the query
  starts with the candidate title — titles such as `--apply 렌더 이력 jsonl`
  were parsed as an unknown find option (exit 64). Each such run sent a
  `find user-input exit=64` failure alert, and the empty stdout came back as
  `[]` ("no canon match") instead of `None`, so the canon-duplicate check was
  silently skipped for that item. The call is now
  `wiki-agent --no-notify find -- <query>` and a nonzero exit returns `None`
  (`search_failed`). `test_canon_find.py` +5.
  Receipt re-issued as **TM-3657** (source `bf160226…`, surface `9894a32b…` →
  `be987eac…`, `canon_snippets` changed): TP 13 / FP 2 / FN 10 / TN 22
  (precision 87%, recall 57%), recheck 7/12 over baseline 1, collateral 0;
  frozen snapshot corpus `95582b2b…` (same as TM-3448), 47/47 envelopes
  `claude-haiku-4-5-20251001`.
- self-update no longer records `activated` when an external restart brings the bridge back on another generation: the live bridge's frozen startup head (`health.json runtime_generation.source_git.head`) must equal the installed target, otherwise the run keeps a pending record, notifies and exits 14. A later unchanged tick reconciles from that same head once the bridge serves the target (Termux prepared runtimes pinned to an old preparation, #2142).
- **gh-pr-flow:** `delegated_approval_reconcile.py collect` now finds a shadow ledger kept in the home of the account that runs the agent, not only in the home of the account ssh logs in as (#2137). The first collection missed one node this way and reported it as having no recorder; the documented Phase 1 numbers are corrected (572 rows, 636 merged PRs, 70 merges outside the ledgers). Each node now reports how many ledger files were read (`sources`).
- **gh-pr-flow:** 하부위임전결 Phase 1 **shadow recorder** (a2a-nexus#2317, #2137) — after a real cross-account approval, `approve-via-relay.sh` appends the matrix-v0 tier the structured evidence maps to (L1 docs/test-only, L2 code, L3 for CI/secret/release/deploy paths, promotion branches, self-approval, no evidence, Q2 anti-split breaches) to `~/.claude/state/delegated-approval/shadow.jsonl`; stdout unchanged, failures never affect the approval, `CCC_DELEGATED_SHADOW=0` disables; `summary --days 14` prints the Q5 agreement metrics. Records only — no delegation.
- **hooks:** the delegated-approval reply hook (`delegated-reply.sh`) now exits when a distill run (`CCC_AUTO_DISTILL_INFLIGHT` / `CLAUDE_DISTILL_INFLIGHT`) invokes `claude`, like `checkpoint.sh` and `load-memory.sh` already do (#2137). A distill prompt carries the session transcript, so its hold words and PR numbers were read as the owner's reply: in the first week after the fleet opt-in all 8 `hold` rows were written 1–4 s after an auto-distill model call on nodes running auto-distill with the claude engine.
- **fleet-alerts:** the relay receiver serves `GET /v1/receipts/<alertId|txn>` (#2137, a2a-nexus#2317 Q1) — signed with the node's relay secret over the request line (`"GET <path>"`, so a body signature never opens a read), scoped to the alerts the signing node posted itself (another node's alert and an unknown id are both 404), answering the narrow `ccc.fleet-alert-receipt.v1` view (`notified`, the owner's `ok`/`hold` reply, re-notify/digest flags — never the alert text, Matrix event ids or owner device ids). `fleet_alerts_receipt.py --relay-url … --node … --secret-file …` reads it from any node (exit 3 unknown · 4 refused · 5 unreachable). Admission is split into `check_signature` + payload checks; the POST contract is unchanged.
- **gh-pr-flow:** the delegated-approval shadow recorder can now record that the owner was *asked* (`ask`) and a person's non-approval (`decide`: `decline`, `hold`, `closed-unmerged`), so a refused L1 becomes countable (#2137, spec §10.2 5-d). How each ask ended is derived in `summary`, which also takes a fixed window (`--since/--until`) and several ledgers (`--ledger`). Record-only: approvals behave as before, no text is stored, and `CCC_DELEGATED_SHADOW=0` still turns it off. Ledger rows are schema v2; v1 rows read as approvals.
- **gh-pr-flow:** `delegated_approval_reconcile.py` adds two read-only helpers for a delegated-approval window verdict (#2137, spec §10.2): `collect` copies every node's shadow ledger into one directory and names the nodes without a recorder, and `reconcile` lists the PRs GitHub closed in the window, classifies them with the recorder's rules, and reports the docs/test-only ones a person refused (closed unmerged, changes requested, `⛔ hold`, reverted within seven days) plus how many merges the ledgers never saw. Neither writes a ledger row or touches an approval.
- **gh-pr-flow:** the delegated-approval shadow recorder reads cross-repo issue refs from the PR title (`a2a-nexus#2317`, `owner/repo#N`) instead of attributing every `#N` to the approved repo (#2137). Only the Q2 anti-split window keys on these refs; the first live row had grouped a2a-nexus#2317 under ccc-node (conservative direction, no tier change).
- **hooks:** new opt-in `UserPromptSubmit` hook `delegated-reply.sh` notes the owner's non-approval of an open delegated-approval ask in the shadow ledger (#2137, spec §10.2 5-d): a different option of a single-choice `[답변 필요]` block is a `decline`, hold with the PR number is a `hold`, anything unclear is a note. Off until a node creates `~/.claude/state/delegated-approval/reply-hook.on`; it never prints, never blocks, never stores the prompt, and exits before python when no ask is open. `gh-pr-flow` (both runtimes) now tells the agent to record the request with `ask` before asking the owner.
- Make scheduled nunchi review hourly with a shared daily call cap, durable fair retry/hold state, and evidence-change rechecks. Danso nodes can reuse their protected runtime credential files for isolated tool-free judgment. Trusted native extraction usage now reconciles conservative reservations; optional recovery allowance stays within the aggregate daily cap. Preserve reasons and audience provenance while deduplicating identical facts within one extraction.
- Route completed channel journals to the bridge's configured audience root, preserve context-bound retry receipts, and expose held failures; support the same scoped mirror for Danso without enabling a mixed-audience verbatim index (#2128).
- Admit audited Korean technical words with particles in advisory Jev review without rewriting the sentence or admitting unknown terms; expire historical synthesis health instead of presenting it as a current outage (#2128).
- Apply the node-local STE report-style canary to managed Codex invocations and
  Danso bridge dispatches, including native memory. Reuse the Claude rule and
  flag; refresh style independently of memory and preserve audience isolation.
- `ccc-skill-listing-policy`: when neither `--context-tokens` nor `CCC_SKILL_LISTING_CONTEXT_TOKENS` is set, the listing budget now follows the context window of the `settings.json` `model` (1M for Fable/Mythos and Opus/Sonnet 4.6+, 200k for Haiku or an unknown model) instead of always assuming 200k, so 1M-context nodes stop name-only'ing recent skills that fit; `plan`/`apply` report the window and its source (#2108).
- Allow an explicit publisher list of authors that intentionally have no A2A worker to use the existing one-shot independent revision substitute without waiting for an outage timeout. Normal offline authors still wait; substitute limits, review separation, and candidate gates remain enforced.
- Fix skill promotion to reject missing description activation conditions before staging, publication, or approved-tree copying, including legacy candidates. Reuse the installer gate without rewriting reviewed content. Agent-cron notifications label execution status, preserve report line breaks, omit successful CLI stderr when a report exists, and retain a fixed public diagnostic code while preserving credential redaction.
- Danso bridge ErrorEvents for Z.AI quota exhaustion now append a fixed,
  code-derived `zai_hint=<hint>` to the user-facing line (#2090). Window-reset
  codes (1308, 1310, 1316-1321) point to waiting for the window/cycle reset or
  moving the lane; account-action codes (1113, 1309, 1311, 1313-1315) state
  the required account step and that waiting will not clear it. The raw
  `zai_code` stays for diagnostics, no reset time is claimed, and transient
  429s (1302, 1305, no code) keep the previous rendering.
- Danso now records successful native skill reads in the common usage ledger,
  with bounded call/result correlation and audience isolation. Codex and Danso
  share the existing best-effort logger lifecycle; private tool bodies are never
  added to bridge events or usage records.
- **A2A broker worker staleness watch (#2086).** A node that loses DNS can no
  longer heartbeat its A2A worker, and the broker marks it `stale` in
  `GET /workers`, but nothing paged anyone. The new
  `scripts/a2a-broker-worker-watch.py` reads that view (edge secret sourced by
  bash and passed to curl on stdin only) as an agent-cron command task on the
  broker host. A node pages as `DOWN <node> source=broker:<name>
  reason=worker-stale age=...` only after it has been non-online for 15 minutes,
  then re-pages after 1h and every 6h. An unreachable or auth-rejected broker
  is one `UNREACHABLE`/`DEGRADED broker:<name>` finding; worker state is frozen
  meanwhile, and a broker restart or mass flip opens a grace window. Exclusion
  list, optional recovery pages, owner-only atomic state, and exit codes
  0/1/2 that fit `telegram-owner-on-failure`. See
  `docs/a2a-broker-worker-watch.md`. No task is installed by this change.
- **Fleet watch alerts on changes, and the alerts name the nodes (#2086).** A
  node lost DNS for ten hours. The daily fleet watch reported it eight hours
  late, under a title that gave counts only, on a task that had failed every
  day for a chronic issue on another node. Two opt-in options address this.
  `fleet-bridge-watch.sh --state-file PATH` keeps per-node, per-channel
  verdicts in an owner-only, atomic, corruption-tolerant state file and exits
  nonzero only on `NEW` (confirmed over 2 runs, 3 for `UNVERIFIED`), `STILL`
  (re-alert after 6h, then every 24h) or `RECOVERED`. Its report leads with
  those rows and drops `OK` rows. `--light` is the 15-minute cadence mode: no
  doctor, one transport retry, and a 600s probe deadline. Agent-cron fleet
  alert titles now list up to six validated node names
  (`DEGRADED=2 UNVERIFIED=1 (node-a, node-b)`) and count the change-mode rows.
  The alert body lists abnormal rows before `OK` rows, so the body cap cannot
  cut them off. Without the options, watch output and exit codes are
  unchanged. `docs/agent-cron.md` now warns that `--success-exit-codes 0,1`
  combined with `*-on-failure` notify silences findings.
- **Slash commands run their inline scripts via `bash` (#2078, security audit
  2026-09-30).** `/security-audit`, `/doctor`, `/agent-cron` and
  `/node-status` executed repo scripts directly from `!` inline commands,
  which fails on Termux without termux-exec (`/usr/bin/env: bad
  interpreter`). They now invoke `bash <script>`; `allowed-tools` gains the
  `bash <path>` form (direct-path entries kept), and `/node-status` gets a
  narrow status-only entry for the bridge probe. Shebangs are unchanged.
- **Operator tool to clear group session rows that still resume a DM session
  (#2075).** #2092 fixed how the runners pick a session, but rows already
  written before it — a group/room row seeded from the legacy `<uid>` row, or
  saved after an old runner resumed the DM session on the room's stream —
  keep resuming the DM-derived session inside the room. New
  `scripts/ccc_session_scope_audit.py` flags a room row whose `session_id` is
  also held by a DM/legacy row (`dm-session`) or by another room
  (`cross-room-session`); the `0:0` shared-all row is ignored. It is dry-run by
  default and prints counts and row keys only. `--apply` refuses while the
  owning bridge runs or a pending external wait/continuation in a flagged room
  is bound to a flagged id, copies the audited bytes to `sessions.json.bak-2075-<utc>`, then
  gives each flagged room row what `/new` persists (`session_id: null`,
  `new_session: true`) without deleting it, so the first-use seed cannot copy
  the DM id back. DM rows are never modified; a re-run is a no-op.
  `ccc-doctor` adds a read-only `session scope rows` warning with the count
  (exit code unchanged). Procedure: `docs/bridge-ops.md`.
- **ccc-doctor: flag an audience-scoped bridge fed by a non-scoped nunchi lane
  (#2075).** A nunchi lane installed without `--audience-scoped` on a bridge
  running `CCC_BRIDGE_MEMORY_MODE=audience-scoped` ingests owner-DM and
  family-room work into the one node-wide store while every tick reads
  healthy. The doctor now adds a `nunchi audience scope` DEFECT row (경고,
  exit code unchanged) when the bridge memory mode — read from the process
  env, then the bot data dir `.env`, then `bridge/.env`, never sourced — is
  `audience-scoped` and the managed nunchi cron lacks
  `CCC_NUNCHI_AUDIENCE_SCOPED=1`. The fix names the re-apply command for
  Claude/Piri lanes (and `--remove` for Codex/Danso, which have no scoped
  lane). `docs/memory.md` documents the re-scope procedure: re-apply,
  quarantine the node-wide `facts.db`/`snapshot.md`/seen list (the carried-over
  `ingested-files` otherwise keeps already-ingested jobs from ever being
  re-routed), let the scoped router reconsider the journal, and verify.
- **gh-pr-flow: fail-closed relay helper for GitHub Actions environment
  deployment approval (#2046).** `codex/skills/gh-pr-flow/scripts/approve-deployment-via-relay.sh`
  approves one pending environment (e.g. a `release` environment whose required
  reviewer is `jinon86`) through the relay-held `jinon86` profile, mirroring
  `approve-via-relay.sh`: fresh explicit approval (`CCC_EXPLICIT_USER_APPROVAL=1`
  + `--operator-approved`), inputs validated before SSH, root-owned credential
  boundary, exact run identity (repository/not a fork, head SHA, branch, event,
  workflow path), exactly one pending environment approvable by the actor,
  review-history verification after the POST, and idempotent re-runs
  (`already_approved`; exit `66` for a run no longer waiting that was never
  approved). Previously the only path was an ad-hoc `gh api` call on the relay
  node, outside every fail-closed helper. Both gh-pr-flow SKILL.md files document
  it as a release-gate action needing fresh approval per run.
- **Skills: SKILL.md descriptions are written YAML-safe, and quoted ones are
  read back decoded (#2032).** fleet-skills `validate.py` now parses
  frontmatter with PyYAML (fleet-skills#328), so unquoted descriptions with
  `": "` (invalid YAML) or `" #"` (comment truncation) failed six open
  fleet-skills PRs. A shared stdlib renderer (`bridge/utils/skill_frontmatter.py`,
  installed as `~/.claude/hooks/ccc_skill_frontmatter.py`) keeps a description
  plain when YAML reads it back unchanged and otherwise writes one
  double-quoted line (round-tripped through `yaml.safe_load` where PyYAML
  exists). Writers: autosave staging (`skill-review.sh`), the installer
  (`autoinstall.sh`; a missing renderer blocks the draft as
  `lint description-yaml-unsafe`), incremental `SKILL.md` patches
  (`ownership.py`), and the promoter's frontmatter autorepair and reviser
  republish. The promoter's node-side snapshot refuses an unsafe line as
  `skill_description_yaml_unsafe` (autorepair re-renders it); envelopes from
  older nodes are still accepted. Readers decode quoted values with the
  matching helper so quotes never leak into lengths, dedup, listings, or
  registries: `ccc-fleet-skills-sync.py`, `ccc-skill-listing-policy.py`,
  `ccc-skill-registry.py`, `ccc_codex_skills.py`, the promoter, `ownership.py`,
  and the shell readers (`autoinstall.sh`, `extract.sh`, `load-memory.sh`) via
  `claude/hooks/lib/skill-frontmatter.sh`.
- **Skills: the listing policy now fits recently used skills into the budget,
  and the core descriptions are shorter (#2031).** After #2011 A five nodes
  still estimated 17,511–21,583 listing chars against a 16,000 budget: the
  core skills' descriptions alone cost ~7,700 chars, and every skill used in
  the last 30 days kept its description regardless of size.
  `ccc-skill-listing-policy.py` now pays fixed costs first (operator entries,
  core descriptions, name-only entries), then describes recent skills by most
  recent use (then use count, then name) while the estimate stays within the
  budget; the rest become policy-owned `name-only` with reason `recent, over
  budget`, and lose that entry again once they fit. Ownership, "never off",
  and idempotence are unchanged. `plan` / `plan --json` report
  `after.over_budget`, a described/core/name-only breakdown, and a `WARNING`
  naming the dominant cost (core descriptions vs name list) when the fixed
  costs alone exceed the budget. New env `CCC_SKILL_LISTING_CONTEXT_TOKENS`
  (default 200000) for nodes on a larger context window. The 16 repo-shipped
  core skills' descriptions now lead with "Use when …" and are ≤300 chars
  (5,200 instead of 7,664 listing chars for the 17 measured core skills); a
  test enforces the 350-char cap and trigger-first wording.
- **Changelog entries are fragment files now (#2022).** Every PR used to
  prepend to `CHANGELOG.md` / `bridge/CHANGELOG.md`, so two open PRs always
  conflicted on the same line — on the merge queue each conflict cost a new
  head, a CI rerun, a fresh exact-head approval and a re-enqueue (three times
  on 2026-09-27 alone). A PR now adds `changelog.d/<issue>-<slug>.md` or
  `bridge/changelog.d/<issue>-<slug>.md`; `scripts/changelog_fragments.py`
  validates them in CI (`check`), shows the result (`preview`) and folds them
  into the changelogs at release (`apply`). The release workflow refuses a tag
  while fragments are pending.
- **Tests: `memory-hooks.test.sh` no longer reaches the network through
  `gh` (#1970).** Its two `refresh-memory.sh` runs left fleet-alert
  collection on, so on a host with a `gh` binary (CI runners ship one,
  unauthenticated) each refresh ran `gh issue list` against two repos with the
  timeout stub stripping the deadline. Both runs now pass
  `CCC_FLEET_ALERTS_COLLECT=0` and a recording, unauthenticated-shaped `gh`
  stub shadows the host binary — the pattern #1973 applied to the freshness
  suite — and two new assertions pin that `gh` is never called and
  `fleet_alerts` reports `skipped`. The suite's refresh stubs now go through
  `write_exec_stub`: their `#!/usr/bin/env bash` shebang could not exec on
  Termux, so the timeout stub silently failed there (and `refresh-memory
  writes source meta without network success` failed) while working on Linux.
- **Self-update: defer while worktrees live INSIDE the managed checkout;
  CONTRIBUTING forbids creating them there (#1961).** On gwakga (2026-09-24)
  four Claude Code `Agent(isolation: worktree)` trees under
  `<checkout>/.claude/worktrees/` vanished right after a self-update tick
  fast-forwarded the live checkout; the deleting actor is still unconfirmed,
  and the dirty-tree guard did not stop that tick (suspected: an exclude rule
  hid the directory from `git status`). `ccc-self-update.sh run` now defers
  with exit `8` — before wrong-branch recovery, fetch, merge, setup or
  restart — while a linked worktree's real path lies inside the checkout,
  `<checkout>/.claude/worktrees` is non-empty (filesystem check, so
  ignore/exclude rules cannot hide it), or `git worktree list` fails. Unlike
  the bridge-busy defer it is not capped and `--force` does not bypass it;
  each deferring tick logs `deferred reason=in-checkout-worktrees` with the
  paths and notifies the owner (`SelfUpdate:deferred-worktrees`). Linked
  worktrees OUTSIDE the checkout — present on 11 of 12 nodes in the
  2026-09-29 survey (`~/dev/<slug>`, daegyo's Matrix runtime source) — never
  defer or notify; the run logs only `worktree-gate ok external-worktrees=N`.
  CONTRIBUTING.md keeps the external `~/dev/<slug>` worktree recipe and adds
  the rule: never create worktrees (including agent `.claude/worktrees`)
  inside the managed checkout.
- skill-autosave: transcripts that `skill-review.sh` skips as not reviewable (too few turns — e.g. one-turn `claude -p` batch output, always the newest files) no longer consume the per-run `MAX_SESSIONS` drafting budget. The sweep requests an explicit skip exit code (`CCC_SKILL_REVIEW_SKIP_RC`; SessionEnd hooks still exit 0), ledgers the skip, logs `review skipped … reason=not-reviewable` and reports `skipped_unreviewable=N` in the sweep summary; `status` shows `last drafting review:` so a silently stalled drafting lane is visible (#1932).
- **nunchi: audience-scoped collection works on Claude-provider nodes (#1921).**
  `install-nunchi.sh` refused `--claude --audience-scoped` ("currently requires
  Piri"), so an audience-scoped Claude bridge had no re-apply path and its
  collection sat at 0 while the old cron kept ticking. The bridge now writes,
  after every successful Claude turn (Telegram and Matrix), a body-free
  owner-only sidecar `<root>/<scope>/claude/session-map/<session_id>.json`
  mapping the Claude session id to the audience `resolve_memory_audience`
  resolved (atomic rename, 0700/0600, no message content). In scoped mode
  `ingest-cron.sh` hands off to the new `claude-audience-feed.py`, which routes
  each bridge distill-journal job (and each scope's own
  `<scope>/state/distill-history`, into that scope only) into exactly one
  `<scope>/nunchi` store; unmapped, ambiguous or invalid mappings are skipped
  fail-closed, retried on later ticks and counted in `ingest.status.json`. The
  node-wide `~/.claude/state/distill-history` (non-bridge CLI/cron/worker
  sessions) is never read in this mode, so a terminal `claude --resume` of a
  room session cannot route private facts into the shared store.
  External-wait resume and continuation turns record their route too, so a
  session reused across surfaces is `ambiguous`. Sidecars older than
  `CCC_NUNCHI_CLAUDE_SIDECAR_MAX_AGE_DAYS` (default 90) with no pending input
  are pruned, and the cron log only speaks when the counts change. The
  installer accepts the combination (no verbatim MemPalace sweep for it — that
  sweep cannot route per session) and keeps refusing Codex/Danso. Until the
  audience root holds any sidecar, the tick reports
  `skipped: no-audience-sidecar` and `ccc-doctor` adds a
  `nunchi claude audience map` DEFECT row (also when no sidecar parses as a
  valid record, or the cron root differs from the bridge's audience root); it
  also flags a Claude runtime left on another provider's scoped lane.
- **ccc-memory-check / ccc-doctor: stop flagging the Claude audience-scoped
  nunchi lane for the MemPalace refresh it deliberately lacks (#1921
  follow-up).** `install-nunchi.sh --claude --audience-scoped` never wires the
  verbatim refresh cron, but the memory probe demanded exactly one whenever the
  mempalace CLI was installed, so a correctly configured node reported
  `nunchi=degraded` (`refresh-count`) and the doctor's `memory cache` row
  warned. The probe now derives that lane from the managed cron (claude feed +
  `CCC_NUNCHI_AUDIENCE_SCOPED`), reports `nunchi.cron.refresh_contract:
  absent-by-design` and `mempalace: optional`, and no longer judges per-scope
  refresh status files a previous Piri lane left behind (they only age). The
  doctor's `nunchi collection` row likewise skips leftover refresh status and
  keeps aging the top-level ingest tick instead of a stale per-scope one. A
  refresh or legacy sweep line on this lane is still flagged
  (`refresh-unexpected` / `legacy-sweep`, doctor `refresh-cron-unexpected`);
  Piri scoped and non-scoped Claude lanes are unchanged.
- **setup: every node-local top-level `settings.json` key now survives a
  re-render (#1920).** Only `model` (#1235), node-local `env` keys (#1402) and
  the three skill-listing keys (#2011 A) were carried across, so any other key
  a node or the CLI wrote — `effortLevel` via `/effort`, `alwaysThinkingEnabled`,
  `modelSettings`, … — vanished on the next self-update tick. setup.sh now
  applies the `env` rule at the top level: a key that
  `claude/settings.base.json` and `claude/hooks/enforcement-overlay.json` do
  not declare is node-local and is re-applied; template-declared keys stay
  repo-owned and win. `model` keeps its own handler. A key removed from the
  templates in future must be listed in `RETIRED_SETTINGS_KEYS` so nodes do
  not keep the stale repo value as "node-local".
- **skill-promotion: the two causes of the flaky
  `ccc-skill-promotion.test.sh` are fixed (#1903).**
  (1) The promoter's throwaway git clones (`_publish`, `_promote`, the
  promoted-tree read) could fail to clean up. A `git commit`/`fetch` ends by
  spawning a detached `git maintenance run --auto` (older git: `git gc --auto`)
  that keeps writing under `.git/objects` while `TemporaryDirectory.__exit__`
  is deleting the clone. Cleanup then intermittently raised
  `OSError: [Errno 39] Directory not empty`, and the collect ended as
  `internal_error` after the branch was pushed but before the PR or ledger row
  existed. In the suite this was the R2 p3–p6 + #1629 cascade: the p3
  republish crashed, p4 finished it one collect late, and every later phase
  asserted against the wrong round. `_run` now passes
  `-c maintenance.auto=false -c gc.auto=0` to every git call, so no
  background writer is left behind. A production collect that hit this
  recovered on the next cycle through the existing-branch path.
  (2) `ccc_skill_promotion_intake_state_test.py` called `datetime.now()` once
  for each fixture stamp, so the `approved_at` equality pins failed whenever
  the second ticked between the fixture and its expected value. All stamps now
  derive from a single `FIXTURE_NOW`. New regression tests:
  `ccc_skill_promotion_git_background_test.py` (argv guard plus a real-git
  trace2 check that a commit spawns no maintenance child) and
  `FixtureClockTests`.
- **skills-intake review: a packet-binding mismatch can no longer relax a
  `reject` to `revise` (#1883).** The head_sha / skillName /
  sourceTreeSha256 binding checks ran after the severity floor and assigned
  `verdict = "revise"` unconditionally, so a review with a blocker finding AND a
  binding mismatch — the more suspicious state — was published as
  `revise`/`fail` instead of `reject`/`block`. Every handler-side verdict
  adjustment is now monotonic (only ever stricter); regression tests cover
  blocker + head_sha and blocker + skillName mismatches.
- **Distill: `state/distill.log` is now size-rotated (#1882).** The log was
  appended on every SessionEnd and SessionStart drain and never rotated (one
  node reached 423 MB / 3.7M lines). `distill.sh` and
  `distill/pending-drain.sh` now call the new `hooks/lib/log-rotate.sh`
  before their first append: over `CCC_DISTILL_LOG_MAX_BYTES` (default
  10 MiB) the live file is renamed into `distill.log.1`, older generations
  shift up to `CCC_DISTILL_LOG_KEEP` (default 2) and anything older is
  removed. Rotated generations are gzip'd by a detached `nice` job
  (`CCC_LOG_ROTATE_GZIP=0` keeps them plain), so an existing oversized log is
  archived compressed on the first run after deploy without stalling the hook.
- **Self-update: external-restart failures are classified and say who serves
  (#1868).** A failed external restart keeps `result:"restart-failures"` (or
  `runtime-down`) but the audit record now adds `failure_kind` (`timeout`,
  `start-error`, `command-timeout`, `health-timeout`, `command-failed`, ...)
  and a validated `restart_outcome` object parsed from the bridge's
  `ccc-restart-outcome:` line: candidate/recovery causes, exit codes and
  windows, the previously serving PID, and whether a bridge is still serving
  (`available` / `alive` / `dead`). The owner notification names the cause
  and flags `dead` as a service outage. The restart command also receives
  `CCC_BRIDGE_RESTART_DEADLINE_EPOCH` (the end of its command budget).
- **Self-update: Termux external restart budget defaults to 720s (#1868 owner
  decision, option 3).** Sized for the bridge's new Termux 180s candidate +
  360s recovery windows plus overhead; non-Termux stays 180s, and an explicit
  `CCC_SELF_UPDATE_RESTART_COMMAND_TIMEOUT_SECONDS` still wins (an older
  explicit Termux value such as 360 should be removed or raised).
- **Skill autosave: re-running `install-skill-autosave-cron.sh` no longer
  silently drops the baked provider/drafting lane (#1867).** A flagless
  re-run used to re-render the managed cron block from scratch, so a piri node lost
  `CCC_SKILL_PROVIDER="piri"` and `CCC_SKILL_PIRI_DRAFTING=1` and its piri
  drafting skipped as `not-enabled` for nine days. The installer now reads the
  existing managed entry and carries forward `CCC_SKILL_PROVIDER`,
  `CCC_SKILL_{PIRI,CODEX,DANSO}_DRAFTING`, `CCC_DANSO_STATE_DIR` and
  `CCC_SKILL_PROMOTION_PROVIDERS` unless an explicit flag (or inherited env)
  sets them, reports what it kept on stderr (`NOTICE: kept lane settings …`),
  and materializes the kept values into the install record argv. An unsafe
  baked state dir is never re-baked. New `--reset-lane` drops the baked lane
  on purpose. Every `--apply` appends a row (ts, action, gen, invoked argv,
  rendered argv, preserved keys) to the owner-only
  `<state>/skill-autosave-cron.history.jsonl`, so a later loss can be dated.
- **Skill autosave: an absent non-Claude drafting opt-in with recent sessions
  is now a visible signal (#1867).** When the codex/piri/danso lane is not
  enabled and no explicit `CCC_SKILL_<LANE>_DRAFTING` value is set, but the
  lane's session tree has a session within the sweep window (first-hit
  `find -quit` probe; the tree is still not walked), the skip line gains
  `recent_sessions=yes` and the sweep logs
  `WARN lanes-not-enabled lanes=<lanes>`. Set `CCC_SKILL_<LANE>_DRAFTING=0` to
  mark a deliberate opt-out.
- **deps(security): aiohttp 3.14.3 → 3.14.4, certifi 2026.7.22 → 2026.10.19, OpenTelemetry 1.44.0 → 1.45.1 in the Termux mempalace
  requirements (#1864 tracker; Dependabot #14–#23).** aiohttp 3.14.4 needs `yarl>=1.25.1`, so yarl moves 1.24.5 → 1.25.1;
  the OpenTelemetry family moves together (`opentelemetry-semantic-conventions` 0.65b0 → 0.66b1) and exporter-grpc 1.45.1
  adds one new transitive pin, `opentelemetry-exporter-otlp-common==0.66b1`. The full set resolves to exactly the 81
  pinned packages with cp311 aarch64 / py3 wheels (`--only-binary=:all:`). chromadb 1.5.9 stays (alerts #1–#4 have no
  patched release yet; tracked by `chromadb-release-watch`). The node lane is off, so this changes the manifest only;
  an installed node with the old lock keeps refusing an in-place non-mempalace delta as before.
- **deps(security): multidict 6.7.1 → 6.9.1 in the Termux mempalace
  requirements (#1864 tracker; Dependabot #13, GHSA-54p9-h82j-f925).**
- **deps(security): urllib3 2.7.0 → 2.8.0 and oauthlib 3.3.1 → 4.0.0 (#1864
  tracker; Dependabot #5–#12).** `.github/requirements/bridge-ci.txt` (CI
  hash lock, via requests) and `scripts/termux-mempalace-requirements.txt`
  take the first patched versions for GHSA-vxq7-64xx-v4gw, GHSA-8988-9cw3-xx77,
  GHSA-gh4c-6fx4-qh6g (urllib3) and GHSA-hj66-6f7g-4r5v, GHSA-xpv3-w29h-x7cv
  (oauthlib). The four chromadb alerts (#1–#4) still have no patched release
  and stay with #1864's release watch.
- **auto-distill: the entail rubric now defines "핵심" (#1846).**
  `ENTAIL_PROMPT` asked whether a quote supports "주장의 핵심 내용" without
  saying what the core is, so haiku read it as "every component must be
  quoted" while another lane read it as "the central claim is quoted" — the
  same session could produce a different AUTO.md depending on the judging
  lane. The prompt gains the one paragraph converged on in #1846: the core
  being quoted is `yes`; missing incidental detail (date, file name, line
  number, time) is still `yes`; an asserted result/state/completion absent
  from the quote is `no` (goal restated as done, existence restated as
  executed). The 3-branch core/full gate was measured and rejected, so the
  verdict stays binary and the output format and parsing are unchanged.
  `auto-distill.py`'s full SHA changes (canon `surface_sha256` does not), so
  the exact-source evaluation receipt is re-issued as TM-4475 (isolated
  snapshot re-evaluation, same frozen corpus and `claude-haiku-4-5-20251001`
  as TM-3657: TP/FP/FN/TN 14/1/9/23, address recheck 4/12 vs baseline 1,
  collateral damage 0, `passed=true`).
- skill-autosave: `CCC_SKILL_AUTOSAVE_MAX_SESSIONS` is now documented as what it always was — a per-branch budget (claude/codex/piri/danso each count separately, so N enabled branches can draft N× per run). New opt-in `CCC_SKILL_AUTOSAVE_TOTAL_MAX_SESSIONS` caps the cross-branch sum (default 0 = no cap, unchanged behavior); a capped branch logs `<branch> budget-stop reason=total-max-sessions`, and the sweep summary always reports `total_drafted=` with both budget values (#1824).
- skill-autosave: `skill-autosave-install.jsonl` rows (`install` from the auto and owner-approved paths, and `rollback`) now carry the routed install lane as `provider`, so per-provider accounting no longer infers it from `session_id` prefixes. Older rows are not backfilled; the docs mark counts over them as inferred (#1823).
- **skills: the unattended autosave install gate now enforces the promotion
  frontmatter contract (#1822).** Codex-lane drafts with frontmatter the
  promotion snapshot refuses (extra keys such as a nested `metadata:` block,
  blank/comment lines, a padded `---`, a short trailing body) used to pass
  install and stall at promotion as `skill_frontmatter_invalid` — 8 of 19 codex
  installs in the #1353 canary. The contract now lives once in
  `bridge/utils/skill_frontmatter.py` (`strict_frontmatter_fields` plus a
  `check <file>` CLI); `scripts/ccc-skill-promotion.py` and
  `autoinstall.sh` (`gate_promotable_frontmatter`, unattended `run` path only)
  both call it, and a non-promotable draft is blocked before install with
  `lint frontmatter-not-promotable <code>` in `autosave-block.json` and stays
  pending for repair. Owner-approved `apply` is unchanged. The extract prompt
  now states the exact two-key frontmatter shape.
- **agent-cron no longer fails in silence (#1821).** A node's claude login
  broke and prompt tasks failed for six days with nothing reaching anyone.
  Failed runs now get a bounded `failureClass`
  (`auth_failed`/`cli_missing`/`timeout`/`other`, from exit code and stderr
  only) recorded in `failure-alarm.json` next to the store — `tasks.json` is
  unchanged, so a revert cannot brick the scheduler. After 3 consecutive
  failures one owner-only alarm is spooled, **regardless of the task `notify`
  setting**: per task (re-alert only on escalation to auth/CLI failure, at most
  once a day) and node-wide for prompt failures spanning 2+ tasks (once per
  streak; resets silently once none of the alerted tasks can run again), each
  with one cleared notice. Opt out with `failureAlertAfter: 0` or
  `CCC_AGENT_CRON_FAILURE_ALERT_AFTER=0` — remove any `failureAlertAfter` from
  `tasks.json` before reverting, since the pre-#1821 schema rejects it. Tasks already mid-streak alert once
  on their first failure after upgrade. `ccc-doctor` warns when prompt tasks
  have not succeeded for more than 7 days (`CCC_DOCTOR_AGENT_CRON_STALE_DAYS`).
- **agent-cron no longer schedules a backoff retry for a prompt task's `auth_failed` / `cli_missing` failure, and alerts the owner on that first failure instead (#1821).** A rejected credential or a missing/non-executable CLI fails the same way a minute later, so retrying only burned attempts. `apply_retry_transition` now takes the run's `failureClass`; for those two classes it records `retryState` with `retryEligibleAt: null` and `lastStatus: "not-retryable"` (the store schema forbids extra keys, so every existing reader already treats it as "no retry pending" and `due` shows `retry-exhausted`), and the run result carries `retry.notRetryable`. Because retries were what reached the consecutive-failure threshold within minutes, such a run now alerts at once (`threshold` 1 for that run; `failureAlertAfter: 0` still opts out and the `alertedClass` dedupe still applies) — otherwise a daily task would alert days later and a one-shot never. Command tasks keep retrying: their own stderr (a 401 from a restarting service) or a momentarily missing `cwd` also maps to those classes but is not proof of a permanent failure. `timeout` and `other` keep retrying as before, tasks without a `retryPolicy` still record nothing (#911), and the next regular occurrence of a recurring task still runs.
- **agent-cron now pushes one owner alarm when no prompt task has succeeded for 7 days (#1821 proposal 1).** The consecutive-failure counters need three failures in a row, so a sparse (e.g. weekly) prompt task could fail for weeks before alerting, and until now only `ccc-doctor` warned about the stale window. A failing prompt run now raises a `node=stale` alarm when the newest prompt success — or, with none recorded, the oldest recorded prompt run — is more than `CCC_AGENT_CRON_PROMPT_STALE_DAYS` days old — the same strict boundary as the ccc-doctor check (default 7, `0` disables; tasks with `failureAlertAfter: 0` and `CCC_AGENT_CRON_FAILURE_ALERT_AFTER=0` stay excluded). It fires once per stale stretch (`staleAlertedAt` in `failure-alarm.json`) and re-arms on any later prompt success; it merges into the same single message when another alarm fires on that run. It cannot fire while no prompt run is attempted at all — the doctor check still covers a node whose scheduler simply stopped. Health-file wiring (proposal 3) is out of scope: `health.json` is rewritten whole from the bridge process's in-memory state, so another process cannot safely write into it.
- **The curator `--auto` min-idle gate now reads the same usage-ledger union as the stale decision (#1739).** #2068 made "unused for 30 days" mean no use in `skill-autosave-usage.json` *and* none in `skill-usage/usage.jsonl`, but `_node_recently_active` still looked only at the Skill-tool record, so a node whose skills were in use only through `Read` of `SKILL.md` (or piri) could start a curator auto run in the middle of that activity. `usage.jsonl` is now read before the gate, and a row newer than `min_idle_hours` defers the run (`skipped: node-active-within-min-idle`). An unreadable `usage.jsonl` adds nothing to the gate; its `unreadable` evidence already holds every idle transition. Archive stays off.
- skill curator: the "idle for 30 days" judgement now uses the UNION of `skill-autosave-usage.json` (Skill tool only) and `state/skill-usage/usage.jsonl` (Read of `SKILL.md` + piri), per the #1739 owner decision — a skill used only via the Read path is no longer marked `stale`, and a fresh `usage.jsonl` row reactivates a stale one. Fail-safe: a missing `usage.jsonl` falls back to the Skill-tool store; when neither ledger has recorded any use, or `usage.jsonl` is unsafe/unreadable, no skill is marked stale that run (`keep usage-ledger-missing|unreadable`); corrupt lines are skipped. `run`/`report` expose `usage_ledgers`. `skill-usage-log.sh` lines gain a `runtime` field (`claude` by default, `piri` from the piri extension). Automatic archive stays off; 3-value SessionEnd tags remain deferred (#1739).
- **Skill autosave: the cross-branch drafting cap now defaults to 3 (#1647).**
  Owner decision 2026-09-29: `CCC_SKILL_AUTOSAVE_TOTAL_MAX_SESSIONS` (the
  per-run drafting cap summed across claude/codex/piri/danso, #1824) is 3 when
  unset instead of no cap, so staging inflow no longer multiplies with the
  number of enabled drafting branches. An explicit value always wins; an
  explicit `0` keeps the documented opt-out (no cap, the pre-#1647 behavior);
  an empty or malformed value now falls back to the default 3 instead of no
  cap. The sweep summary adds `total_max_source=default|env|default-invalid`
  and `status` prints a `drafting budget:` line.
- **Skill autosave installer: `--total-max-sessions N` (#1647).** Bakes
  `CCC_SKILL_AUTOSAVE_TOTAL_MAX_SESSIONS=N` into the managed cron entry
  (inheritable from the environment; non-negative integers only). Like the
  #1867 lane settings, a flagless re-run carries a baked value forward
  (hand-edited values included), reports it on stderr and materializes it into
  the install record argv; `--reset-lane` drops it.
- **Docs: auto-mode nodes are recommended to switch to `set-mode review`
  (#1647).** Recommendation only — each node's switch needs its own operator
  approval; the harness never flips a node's mode.
- **Erasure: 30-day retention classes for legacy stores and sensitive
  backups, key files always kept (#1468 slice 3, code/schema only).** Per the
  2026-09-29 owner decision, the memory-artifact inventory now classifies
  group a (legacy unscoped `~/.nunchi` stores, stale ingest status) and group
  b (`.env.bak-*`/`.env.pre-*`, `sessions.json.bak-*`, `crontab.bak-*`) as
  age-gated `retention_policy` classes, so they no longer surface as
  unknown-artifact blockers. The planner keeps a `delete` action only for
  files older than 30 days measured from max(mtime, ctime), so `cp -p` /
  `rsync -a` copies are not instantly eligible (`retention_defaults.max_age_days`;
  `CCC_ERASURE_RETENTION_DAYS` may only lengthen it). Younger files plan as
  `retain-until:<date>`. Key files (case-insensitive key tokens such as
  `pem`, `key`, `id_ed25519`, `credential`, `secret`, `token`) are retained at
  any age, and the newest regular (non-symlink) copy of a backup family,
  ranked by mtime, is retained while its live file is missing. Live files are claimed by path, realpath and inode, so
  symlinked or hard-linked live files are never targets. The legacy
  `~/.nunchi` store stays claimed live regardless of `NUNCHI_*` env until the
  operator creates `~/.nunchi/.legacy-retired` (a one-way decision: the
  pre-scope memory then becomes deletable by `prune-expired`, recoverable
  only from the apply backup), and its `facts.db` keeps `handoff-or-drop` on
  decommission. New read-only `ccc-erasure-planner.py
  retention [--json]` lists what is eligible and when (paths/dates/counts
  only). Nothing is deleted by this change: destruction still runs only
  through `ccc-erasure-apply.py` with `ERASURE_APPLY=1`, and each per-node
  run needs a separate owner approval.
- **Erasure inventory c-batch-2: classify the harness runtime files found on
  most nodes, cover the observed backup-name variants, and keep SQLite
  sidecars with their DB (#1468, code/schema only).** A read-only fleet scan
  on 2026-10-23 found the same harness-written files on most nodes, and each
  one blocked `prune-expired`.
  - **New classes.** The files now classify through their component's own
    env chain:
    - `nunchi.gotgan_store` is the verbatim transcript store. It is
      body-bearing and handled like `mempalace.palace`.
    - `nunchi.jev_review_ledger`, `nunchi.feed_receipts` and
      `nunchi.feed_status` cover the review ledger, the feed receipts and
      the feed status files.
    - `state.skill_listing_policy` and `bot.jev_skill_advice_config` cover
      the skill-listing policy and the jev skill-advice opt-in config.
    - `skill.review_zai_env` is a live credential file and is always
      retained.
  - **Wider existing classes.** These now also cover the nunchi cron logs,
    locks and dedup state, the nunchi runtime markers, rotated
    `*.log.N[.gz]` files, and the autosave, distill, self-update and
    manifest state files.
  - **Group-b retention patterns.** These now match the observed
    `.env.bak.*`, `crontab.bak.*`, `crontab-backup-*.txt` and `+0900`-stamped
    variants, and `~/.nunchi` crontab backups. There are two new classes:
    `state.memory_facts_backups` (group b, last-copy guarded) and
    `state.cert_backups` (always retained).
  - **What stays out of group b.** The bridge's suffix-less
    `sessions.json.bak` / `tasks.json.bak` are the previous-good recovery
    copies the bridge reads when the primary is corrupt. They are now
    classified as live and never age out.
  - **SQLite sidecars.** The new `sqlite_sidecars` flag makes `-wal`/`-shm`/
    `-journal` siblings follow their DB. A sidecar of a live file is claimed
    live, and in a retention class a sidecar takes its DB's verdict.
  - **Operator one-offs.** Operator one-offs and files with no producer in
    this repo are handled by the operator-scratch class
    (`1468-operator-scratch.md`).
  - **Nothing is deleted by this change.**
- **Erasure planner: operator one-off files in the harness state dir become
  the `operator-scratch` retention class (#1468, owner decision 2026-10-23).**
  They are kept 90 days, then become eligible at the existing apply boundary.
  - **Fallback, not a pattern.** The new `state.operator_scratch` entry
    carries a `fallback_scope` (state dir via `CCC_STATE_DIR`, then
    `~/.claude/state`). A file directly under that root that matches no other
    class becomes scratch instead of a blocker. Files that another class
    matches keep that class. Subdirectories are never entered.
  - **Scheduler guard.** A scratch file named by the crontab
    (`CCC_CRONTAB_CMD`), the agent-cron task store or a systemd unit file is
    retained at any age. If any of those sources is unreadable, no scratch
    file is eligible, and the plan says why in a body-free `scheduler_guard`
    block.
  - **Rule order.** Live claims, key files, symlinks and `max(mtime, ctime)`
    age all apply as before. `CCC_ERASURE_RETENTION_DAYS` still only
    lengthens. Decommission gates scratch the same way it gates group b.
    Audience, user and cache requests never target scratch.
  - **Former owner-decision backups.** `wiki-candidates.md.bak*`,
    `working-state.md.bak*` and `skill-autosave.mode.bak-auto-*` are now
    scratch.
  - **Scope.** `~/.nunchi` and the bot data dir hold private memory and
    credentials, so they get no fallback and unknown files there still block.
  - **New class.** `state.timed_test_notify_state` classifies the
    timed-test scan's notify dedup state.
  - **Nothing is deleted by this change.**
- **erasure planner: operator scratch that is not owner-only is kept, not planned for deletion (#1468, owner decision 2026-10-23 option 2).** `ccc-erasure-apply.py` refuses an entire run when any target is not owned by the effective uid or carries a group/other permission bit, and 24 of 45 scratch files on the first node measured were `0644`/`0755` — so every prune-expired run there would have been refused, and fixing the bits with `chmod` would have restarted the 90-day clock (ctime). The planner now applies the same owner-only test to the `state.operator_scratch` fallback and plans such files as `retain (not owner-only)`; rule order is live claims → key file → symlink → owner-only → scheduler guard → age. Named retention classes (group a/b) are unchanged.
- **`ccc-self-update.sh` now refreshes drifted installed A2A handler copies on up-to-date ticks too (#1460).** The #2357 refresh ran only on a tick that changed the checkout, but the tick that first pulls a commit runs the previously installed script — so the tick that first pulled #2357 had no refresh step, every later tick was up-to-date, and two fleet nodes kept drifted reviser/reviewer handler copies behind a current checkout until main changed again. The same idempotent step (only `cmp`s existing copies, reinstalls on drift alone, never fresh-installs, restarts nothing, honors `CCC_SELF_UPDATE_A2A_HANDLERS=0`, skips a not-writable destination with one log line) now also runs on settled up-to-date exits: `done result=up-to-date` (with or without a healthy runtime probe), a successful recovery restart, and a reconciled pending activation. Refusing or deferred ticks (pending-activation unsafe/incomplete, failed recovery, worktree gate, wrong branch, dirty tree, lock/busy) never run it.
- `a2a-handlers` log lines keep their shape and gain a trailing `tick=changed|up-to-date` field. A refresh failure is notified once per checkout SHA (dedup key `a2a-handlers-fail-<sha>`, remembered in `~/.claude/state/self-update.a2a-handlers-notified`); repeat up-to-date ticks log `a2a-handlers notify=suppressed reason=already-notified` instead, and a clean pass clears the marker.
- **skills intake review/revise handlers: correct model provenance and a precise malformed-findings failure (#1460 P3).** A flag right after a bare `--model` in `REVIEW_AGENT_ARGS` (`--model --verbose`) was recorded as the model; it is now left empty so the agent's self-report fills `review_model` / `reviser_model`. In the revise handler a finding with a null or non-string `severity`/`area`/`note` made the jq concatenation raise, which left the findings file empty and misreported the packet as "lacks findings"; fields are now coerced (`?` placeholder), and findings that are not an array of objects fail as `packet findings malformed` before the reviser runs. An empty list still fails as "lacks findings".
- **The skills-intake review handler now gets the same hardening as the revise handler (#1460).** The reviewer runs as `timeout -k "$REVIEW_KILL_GRACE_SEC" "$REVIEW_TIMEOUT_SEC"`. The grace defaults to 30s. A malformed or zero timeout or grace is refused as node config (exit 1). The log tells a timeout (124) apart from a SIGKILL after the grace (137). The run is a background job plus `wait`, so a TERM/INT/HUP sent to the handler reaches the reviewer and the temp dir is still removed.
- **The review handler enforces the reviewer tool lock instead of only defaulting to it (#1460).** It applies the revise handler's rule. Accepted: `--disallowed-tools *` / `--disallowedTools *` (or `=*`), `--no-tools` (including the header's `-p --no-tools --model xai/grok-4.6` example), or the `danso-review-agent.sh` wrapper. A dropped or narrowed lock, a quoted `"*"`, an allow-list or a permission bypass fails closed with exit 1 before the agent starts. An unset `REVIEW_AGENT_ARGS` still defaults to `-p --disallowed-tools *`.
- **The review handler resolves the reviewer node id once (#1460).** The prompt bindings, `output.reviewer_node` and `validations[].nodeId` now share one value, in this order: `WORKER_ID`, `A2A_WORKER_ID`, `hostname -s`, `unknown`. Before, without either env var, the prompt named the host while the result said `unknown`.
- **The review handler's size caps are symmetric (#1460).** The packet's `skillFiles` are checked against the publisher's 16 files / 64 KiB per file / 256 KiB total before any reviewer run (exit 1). Raw reviewer stdout is capped at 1 MiB (a `HANDLER_FAIL` oversized verdict, exit 1, the handler's single failure code).
- **The skill pre-screen skips drafts over the 256 KiB total instead of failing on them (#1460).** `prescreen.py` capped file count and per-file size but not the total, so a large draft would now hit the review handler's input cap and count as a reviewer error. Three of those in a row stopped the run as `reviewer-down`. Such a draft is now skipped before the handler, recorded as `skipped.oversize` in the run summary, and left undecided for the human gate. It does not count toward the three-errors stop.
- **The skills-intake revise handler now exits 3 for a deterministic result failure instead of collapsing it into 1 (#1460 P1#4).** `die()` in the embedded result composer already exited 3 ("consumed once without retry"), but the shell wrapper's `|| fail` turned every composer failure into exit 1, and the header claimed every nonzero exit was a retryable failure bounded by the requeue cap. Measured against the deployed worker: any nonzero exit fails the task as `handler_exit_nonzero` with the code kept in `details.code`, and the broker retries only tasks whose payload carries a `retryPolicy` — the `skills_intake_revise` dispatch sets none, so either code fails the task once. Behaviour is therefore unchanged; the wrapper now propagates 3 (unparseable, ambiguous, unbound, unsafe or no-op result) and keeps 1 for environment/agent-run failures, so the task record tells the two apart; undecodable reviser output now also counts as an unparseable result (3), `compose_rc` is initialised so an inherited value cannot discard a valid revision, and the handler, review-handler and dispatcher comments describe the real contract. Filling an omitted `skillName`/`sourceTreeSha256` binding node-side stays (owner decision 2026-10-08, rationale in the code). Tests now assert the exact exit codes.
- **The skills-intake revise handler now bounds a hung reviser with `timeout -k` (#1460 P2).** The reviser ran under a plain `timeout`, so an agent that ignored SIGTERM could outlive the budget. It now runs as `timeout -k "$REVISE_KILL_GRACE_SEC" "$REVISE_TIMEOUT_SEC"` (grace defaults to 30s, the same `-k 30` the headless runners use). A malformed or zero timeout or grace is refused as node config (exit 1). The log tells a timeout (124) apart from a SIGKILL after the grace (137). The run is now a background job plus `wait`, so a TERM/INT/HUP that the worker sends to the handler is forwarded to the reviser instead of leaving it orphaned. The EXIT trap still removes the temp dir.
- **The revise handler enforces the reviser tool lock instead of only defaulting to it (#1460 P2).** An override of `REVIEW_AGENT_ARGS` is accepted only if it keeps a total lock: `--disallowed-tools *` / `--disallowedTools *` (or the `=*` form), `--no-tools`, or the `danso-review-agent.sh` wrapper, which always runs danso with `--no-tools`. Otherwise it fails closed with exit 1 before the agent starts. That covers a dropped lock, a lock narrowed to anything other than `*` (including a literal quoted `"*"`), and an added allow-list or permission bypass (`--allowed-tools`, `--allowedTools`, `--tools`, `--dangerously-skip-permissions`). Exit 1 because this is node configuration, not a packet result.
- **The revise handler resolves the reviser node id once (#1460 P2).** The prompt bindings, `output.reviser_node` and `validations[].nodeId` now share one value, in this order: `WORKER_ID`, `A2A_WORKER_ID`, `hostname -s`, `unknown`. Before, the prompt could name the host while the result said `unknown`. The revise round is also resolved once (default 1), so the prompt no longer says `?` while the result says 1.
- **The revise handler's size caps are symmetric and explicit (#1460 P2).** The packet's `skillFiles` are now checked against the same 16 files / 64 KiB per file / 256 KiB total that bound the returned files and the publisher. An over-cap packet fails (exit 1) before any reviser run. Before, the reviser ran on it and the result then hit the return cap. Raw reviser stdout is capped at 1 MiB (an oversized result, exit 3). Returned content that cannot be encoded as UTF-8 is now an unsafe result (exit 3) instead of a composer crash.
- **Skills intake revise: three fail-closed gaps from the A2AD round closed
  (#1460 P1).** `skills-intake-revise-handler.sh` no longer takes the LAST
  outcome object in the reviser output (`reversed(candidates)`): a planted
  or echoed `drop_recommendation` after a real revision used to win silently.
  Byte-identical repeats of one object are deduped; two or more DISTINCT
  outcome objects are now a handler failure. A `revised` result whose file
  set (paths and contents, order-insensitive) is byte-identical to the
  packet's `skillFiles` is also a handler failure ("no-op revision") instead
  of a `pass` validation. `a2a-intent-dispatcher.sh` now fails loudly (exit
  1, reason on stderr) for any other `*skill*intake*` intent — singular,
  version-suffixed, schema-id, re-cased or misspelt forms — instead of
  handing it to the generic handler, which acked it. Fleet install
  verification for #1460 is unchanged and still open.
- **`scripts/hande_bot_divergence_watch.py`** (family-messenger#942 B1/C1): reads the 「한데」 relay bot `health.json` and pages the owner once per room divergence (`relay_diverged`: `epoch_regressed` / `not_a_member` / `undecryptable_run`) at tier `action` with an `@fleet-alert opens=` key, and resolves it with an `info` record when the room is back in step. Edge-triggered through a state file; bot code unchanged. Run as an agent-cron command task on bot hosts (`docs/hande-frontend.md`).
- `gh-pr-flow` (and the Codex copy, `nclex-a2a-content-pipeline`, the tools cheatsheet): the merge-queue enqueue command now pins the approved head with `expectedHeadOid`. Without it a push made after the approval could land under the old approval on a repo that does not dismiss stale reviews (fleet-skills, seoyoon-family-wiki). Also: read `RemovedFromMergeQueueEvent.reason` to see why the queue dropped a PR, and a note that a one-commit PR lands under its commit subject (`COMMIT_OR_PR_TITLE`). These are the only rules worth keeping from nine auto-generated PR-flow skills compared rule by rule against the core skill (fleet-skills#846); the cheatsheet no longer points at one of them. The text on `gh pr merge --delete-branch` now says its effect depends on the gh version (2.45.0 enqueued and deleted the branch, closing the PR; 2.96.0 refuses) instead of stating one of the two as the rule.
- `wiki-record` / `ccc-wiki-record`: a page that states an issue's or PR's status checks it live and writes it with its date, and a red Wiki PR gate (`wiki-lint --strict`: broken links and anchors, duplicate ids) is fixed, not bypassed. These were the only parts of the auto-generated `wiki-document-bundle-consistency-verification` skill that fit the Family Wiki; the rest (append-only logs, Jekyll/generic Docsify render checks) contradicts the prepend-at-top log rule or is already enforced by the gate (fleet-skills#846).
- **fleet-hande-watch: stalled bot JWT refresh is now `DEGRADED jwt-refresh-stale` (family-messenger#822).** `fleet_hande_probe.py` takes each native bot's `--access-jwt-file` path from its cmdline and reads only that file's mtime (never its contents, never the bot's environment); older than 36 h (3 missed 12 h refreshes, ~694 h of the 730 h token still left) turns an otherwise `OK` node `DEGRADED`. Earlier verdicts win, a missing or unstat-able file leaves the verdict alone, and `--jwt-stale-secs` overrides the threshold. Before this, a refresh that stopped (family-messenger#799: a timer with no next elapse) was invisible until the bot got 403 a month later. `fleet-hande-watch.sh` accepts the new reason. Pre-merge fleet run: 12/12 nodes `OK`, and with a 60 s threshold 12/12 `jwt-refresh-stale` (the JWT file is found on every node, Termux included).
- **fleet-alerts 「한데」 lane: notice acknowledgements (family-messenger#703).** `fleet_alerts_sender_hande.py` now sends each `notice` frame with an `"id"` (the row's txn, or `hande-<row id>`) and keeps the mirror row until the relay bot answers on the same connection: `notice_ack` deletes it and records a strong `hande-ack` receipt (ref = relay seq), so a 「한데」-only delivery now counts as `notified`; `notice_nack` `rate` retries after ~60 s, `relay`/`conflict`/`client_id_reuse` resend on the next round, any other reason is logged (reason only, never the body) and the row is dropped with a `hande-dropped` receipt. One notice is in flight at a time (order preserved); a slow ack is never answered by a resend on the same connection, and an unacked row is resent first after a reconnect (at-least-once). `--no-notice-ack` restores the old write-then-delete behaviour for a bot without acks. Needs the #708 bot binary (already rolled out to the alert bots).
- **`install-termux-mempalace.sh`: "initial refresh completed" only when the
  refresh actually ran for this install (#2511).** `mempalace-refresh.sh`
  exits 0 without running when another refresh holds its single-writer lock,
  when nunchi mode is off, and when it degrades, and the installer checked only
  the exit code (gongyung 2026-10-25 09:43 KST: a 3.10.0 sweep from 09:17 held
  the lock, the 3.11.0 install still printed "completed"). The installer now
  reads the refresh's status record: `ok` needs a record from this provider
  that started at or after the call; a `running` record from before it is
  `skipped-busy`; otherwise `skipped-mode-off`, `degraded` or `unverified`.
  Each non-`ok` outcome prints its cause instead of "completed" and lands in a
  new metadata `initial_refresh` field; `state` stays `ready` (the wiring is,
  and `ccc_memory_probe` requires it) and the exit code stays 0.
  `install-termux-mempalace.test.sh` 36→42 PASS, reverse-validated (original
  installer, an always-`ok` classifier, and no start-time check each fail).
- **`ccc_memory_probe.py`: the Termux palace probe accepts every MemPalace
  pin the installer manages (#2514).** `_termux_metadata_state()` accepted only
  `version == "3.10.0"` (#1869). The installer records its own pin in its
  metadata, and #2328 moved that pin to 3.11.0 without the probe, so after the
  2026-10-25 upgrade (#2510) `ccc-memory-check.sh` reported both Termux nodes'
  healthy palaces as `degraded` (`palace-error`, `index-error`,
  `integrity=error`). The probe now accepts `TERMUX_MEMPALACE_VERSIONS`
  (3.10.0, 3.11.0); other versions still fail closed. `ccc-memory.test.sh`
  203→206 PASS: a 3.11.0 metadata reads ok, an unmanaged version fails closed,
  and a cross-check reads the installer's `version` default and
  `upgradable_from` so the next pin bump that skips the probe turns CI red
  (reverse-validated against a 3.12.0 bump, an added previous pin and an
  unparseable pin line).
- **`install-termux-mempalace.sh`: the guest setup syncs the venv to the
  managed freeze, and an interrupted upgrade is reported and resumable
  (#2512).** `pip install -r` never removes a package the new freeze dropped,
  so the byte-exact `pip freeze` check failed after pip had already moved the
  venv to the new pin; the guest `sh -eu` died without a message and every
  later `--apply` refused the venv-new/lock-old state as drift for good. The
  guest now uninstalls what the freeze reports but the input lock omits
  (PEP 503 names, never `pip`) before `pip check` and the freeze comparison. A
  guest failure prints a cause, writes `guest-setup-failed` metadata and exits
  2. A rerun resumes only when the venv is on the new pin, the lock is a
  managed freeze of a listed previous pin and the input lock left by the
  attempt equals this checkout's freeze; other drift still fails closed. No
  freeze change so far dropped a package (6 commits #883–#2483), so this was
  latent; MemPalace 3.12.0 is the likely first trigger.
  `install-termux-mempalace.test.sh` 30→36 PASS (an opt-in fake proot runs
  the real guest script against a fake pip with `install -r` semantics),
  reverse-validated per component.
- **`install-termux-mempalace.sh`: a node still on an older managed freeze is
  managed state, not drift (#2509).** The in-place guard accepted only a lock
  that differed from the *current* freeze in its `mempalace==` line, so once
  Dependabot bumped the freeze (#2169, #2483) every Termux node installed
  earlier failed closed for good — neither the 3.10.0 → 3.11.0 upgrade (#2328)
  nor the security bumps could reach it (gongyung 2026-10-25: `installed
  MemPalace version drift`, exit 2; daegyo same lock). A lock byte-identical
  to a freeze the checkout's git history shipped (`git hash-object` against
  the blobs of `scripts/termux-mempalace-requirements.txt`) whose
  `mempalace==` line names the installed dist-info now counts as managed:
  a previous-pin venv upgrades in place and a same-pin venv reinstalls the
  current freeze. Without git history (shallow/tarball) the path is off, and
  any other lock or version drift still fails closed.
  `install-termux-mempalace.test.sh` 25→30 PASS (hermetic two-freeze git
  checkout); the two positive cases fail on the previous script.

- **`bridge-safe-detached-run`: long waits inside a bridge turn are a trigger,
  and the skill now says what to do with them (Step 2c).** A 2026-10-21 session
  polled fleet self-updates in-turn for 15+ minutes, ran into the bridge's turn
  watchdogs, and lost the final reply; the autosave draft it produced
  (`bridge-turn-timeout-avoidance-for-long-waits`) was prescreened `revise`
  (major: trigger-less description, duplicate of this skill +
  `background-task-session-recovery`) and is absorbed here instead of landing
  as a fourth overlapping skill. The description (still ≤300 chars for the
  core listing) now names the bridge turn ceiling, fleet polling and a posted
  turn-timeout/stall notice as triggers. New Step 2c cites the actual
  mechanisms by config name — `CLAUDE_PROCESS_TIMEOUT` whole-turn
  `asyncio.wait_for` (`_handle_turn_timeout` claims the terminal state and
  drops the late answer), Matrix `turn_timeout_minutes`,
  `CCC_TURN_STALL_PROBE_MIN` (#1112) and `CCC_TURN_AGE_NOTIFY_MIN` (#1111) —
  and gives the procedure: estimate, detach the poll itself (Step 1 + 2),
  checkpoint in `working-state.md`, end the turn early, read the registry in a
  later turn, never re-launch a possibly-live unit, never assume a timed-out
  turn's answer was delivered, never restart the bridge to clear it. The
  after-the-fact "did it finish?" question stays with
  `background-task-session-recovery`, referenced rather than duplicated.
- **Skill autosave: drafts must say WHEN to use the skill, and the install
  lint enforces it (Refs #2011).** The agent picks a skill from a per-turn
  listing that truncates descriptions, and fleet-skills #316 made
  `validate.py` ERROR on approved skills without trigger wording. Autosave
  drafts, asked only for a "concise and routing-friendly" description, often
  opened with what the skill does and failed that gate at promotion time. The
  `extract.sh` drafting prompt (and the bridge collector prompt) now require
  the description to start with the trigger ("Use when …" / "…할 때 사용"),
  then what it does, at most 300 characters, with no incident numbers or node
  names. The prompt also asks for a general reusable name and an overlap check
  against the installed skills it already lists. `autoinstall.sh` `gate_lint`
  blocks a trigger-less draft as `lint description-trigger` on the unattended
  path, the owner `apply` create path and `gate-sim.sh`. A v2 `patch` that
  rewrites a description is held to the same rule
  (`incremental_description_trigger_missing`); body-only patches are not. The
  single regex lives in `skill-review/description_trigger.py`, copied
  verbatim from fleet-skills `TRIGGER_RE`, and fails closed without
  `python3`. Dedup similarity now ignores the shared trigger words.
- **Skill promotion: `promote` no longer opens a duplicate batch PR every day
  (#2011).** fleet-skills #289 (09-22), #298, #302, #310 and #314 (09-26) were
  five unreviewed drafts staging the same 8 skills: each collect cut a new
  `promote/auto-<ts>` branch without looking at the open batch from the day
  before. `_promote` now checks the promote PRs it recorded, confirmed live
  (hand-closed/merged ones are recorded terminal, sticky). An identical open
  batch is reused (`promote-pr-already-open`, nothing opened). A different
  batch opens first, then supersedes the old PR: closed only with
  `supersede-autoclose` on and only if it is untouched generator output (draft,
  one commit); otherwise commented and left open for the human, and skipped by
  auto-merge. An unreadable open PR stops the run rather than risk another
  copy. New ledger rows record the full `candidates` set (intake PR + tree) as
  the dedupe key; older rows fall back to `staged_prs`.
- **Skill autosave: review is the default, auto nodes migrate explicitly, and
  the curator marks candidates without moving anything (#2011).** dungae had
  installed 70 LLM-drafted skills in `auto` mode with no review before install,
  and the lifecycle curator was off, so the library only grew. `review` is now
  an accepted alias of the canonical `approve` human gate (already the default
  for unset/unknown modes). Existing `auto` nodes are **not** flipped silently —
  node mode stays a per-node operator decision — but `status` now prints an
  advisory and every sweep logs `mode-advisory`, pointing at the new explicit,
  idempotent `ccc-skill-autosave.sh set-mode review|approve|auto` (atomic,
  0600, logged, no-op when unchanged). The curator now runs from the sweep by
  default (`CCC_SKILL_CURATOR_ENABLED=false` opts out) in a two-stage
  mark-only mode per owner decision #1739: 30 days idle → `stale` candidate
  (observation list, stamped `stale_marked_at`), still idle after a 30-day
  recheck (`CCC_SKILL_CURATOR_RECHECK_AFTER_DAYS`) → `archive-candidate`,
  report-only (`report` → `lifecycle_candidates`). Automatic archive moves
  need the new explicit `CCC_SKILL_CURATOR_ARCHIVE_ENABLED=true` (default off);
  otherwise archiving stays PR-first + owner approval. Nothing deletes skills.
- **Skills: the model now sees descriptions for the skills that matter
  (#2011 A).** Claude Code caps the per-turn skill listing at
  `skillListingBudgetFraction` (1% of context) and, when over budget, only
  describes the most-used skills; with 189 skills and usage data for 13,
  one node's sessions described 87 of ~208 in effectively alphabetical order.
  New `scripts/ccc-skill-listing-policy.py` (`plan`/`apply`/`release`) keeps
  descriptions for the core list (`claude/skill-listing-core.txt`) and skills
  used in the last 30 days, sets the rest to `skillOverrides: "name-only"`
  (never `"off"`, never deletes), and sets the budget to 0.02 only when the key
  is absent. It manages only the entries it created (operator entries always
  win), backs up and writes `settings.json` atomically, and is idempotent.
  `setup.sh` now carries `skillOverrides`/`skillListingBudgetFraction`/
  `skillListingMaxDescChars` across the settings re-render and runs the policy
  after skills are installed; the fleet-skills sync cron entry runs it daily
  after each sync. See `docs/skill-listing-budget.md`.
- **setup.sh registers the `family-skills` MCP automatically (#2011 D).** The
  local, stdlib-only skill search server (#1678/#1695) was registered only by
  the optional manual `claude/mcp-setup.sh`, so a node that never re-ran it
  (dungae, 2026-09-27: only searxng/context7/firecrawl) had no
  `mcp__family-skills__*` tools. `setup.sh` now runs the new
  `claude/mcp-setup.sh --family-only` mode, which registers just the in-repo
  `family-skills` and `family-ops` servers — only from the self-update managed
  checkout (never a dev worktree, #842), only with the `claude` CLI on PATH,
  leaving an identical registration untouched (no `~/.claude.json` rewrite) and
  re-adding a stale path. Failure is a warning; `CCC_SETUP_FAMILY_MCP=0` opts
  out. family-wiki and the networked/keyed servers stay manual; the stale
  setup checklist text now says so. Test suites default the step off via
  `ccc_test_reset_hook_env` so a full install never calls a real `claude`.
- **Bridge skill advice: provider-aware candidates and a measurable follow rate
  (#2011 C).** `ccc_skill_advice` resolved each candidate by probing
  `~/.codex/skills` before `~/.claude/skills` whatever provider was running,
  using Codex names, so on a Claude bridge (dungae) 6/6 recommendations pointed
  at `/root/.codex/skills` paths and 2 named skills Claude did not have.
  Candidates now resolve only under the running provider's own root
  (`CCC_AGENT_PROVIDER`): the classifier keeps its stable labels, and after
  classification each label maps to the provider-local artifact (Claude
  `wiki-record`/`self-update` skills and `/node-status`/`/agent-cron`
  commands; Codex `ccc-*` skills). A label not installed for that provider is
  never offered or borrowed; providers without a skill root get no advice.
  Each `skill_advice` line now carries `provider`, `target`, a random
  `advice_id` and a hashed `session` tag, and a body-free
  `skill_advice_outcome` line records whether the recommendation was followed
  (Skill tool call or read of its file) within the same session's next three
  turns, or why the window closed.
- **nunchi codex feed: the stale-lane sweep now catches the Termux codex
  wrapper (#1994).** `codex-feed.sh` killed leftover `codex exec` processes
  from earlier ticks with `pgrep -f "codex exec.*<lane tag>"`, but on Termux
  `codex` is `@bash0816/codex-termux`, whose real argv is `codex.bin -c
  check_for_update_on_startup=false exec …` — never a contiguous
  `codex exec` — so two orphans from before the #1926 recursion guard sat on
  daegyo for 34 days. The pattern now accepts `codex` or `codex.bin` with any
  options before `exec`; the hermetic test spawns a wrapper-shaped stale
  process and asserts it is swept.
- **Doctor: warn when the worker model pin needs a newer Claude Code than the
  node runs (a2a-nexus#2275).** On 2026-09-25 three workers were pinned to
  `claude-opus-5-5`, which needs Claude Code >= 2.1.280, while both the host
  CLI and the docker runner image carried older ones; every task got an API
  400 and the lanes failed silently for a day. `ccc-doctor` now reads only the
  model keys, runner image and claude-path keys of
  `/etc/default/a2a-hermes-worker` and compares the pinned models' floors
  (`scripts/lib/claude-cli-model-floor.json`, sourced from that 400 message)
  with the host CLI (`A2A_CLAUDE_CODE_BIN` > `CLAUDE_BIN` > PATH, `--version`)
  and the runner image (build label via `docker image inspect`, else the
  `-claude-X.Y.Z` tag; a throwaway `docker run --rm --pull=never
  --network=none` only with `CCC_DOCTOR_RUNNER_CLI_PROBE=1`). An unmet floor is
  a 경고 with the upgrade/rebuild hint; unknown models, nodes without the env
  file and docker-less nodes are never warned on.
- **Telegram: a 409 Conflict right after a transport outage no longer restarts
  the bridge (#1986).** Every `Permanent polling failure (Conflict)` exit on a
  Termux node (11 since 2026-07-21) followed an `Telegram API unreachable`
  window with exactly one bot process: after the outage the fresh getUpdates
  collides with the long-poll Telegram still holds from the half-dead
  connection, and the fail-closed exit cost a process restart, the in-flight
  turn and a crash log blaming a non-existent duplicate. `_on_polling_error`
  now tolerates a Conflict that arrives within 60 s of a transient polling
  error / transport reconnect (PTB keeps retrying getUpdates; health is marked
  degraded, not fatal) and still fails closed when Conflicts persist past
  90 s — a real second instance keeps producing them — or arrive with no
  preceding outage (cold start, duplicate process).
- **Telegram: slow uplinks no longer spin the init retry loop silently (#1985).** On
  2026-09-24 05:13 KST a Termux node's polling restart hit
  `TimedOut (PoolTimeout)` from `Application.initialize()` seven times in a
  row (~60 s with no inbound messages) before recovering on its own — the
  3 s pool / 5 s connect budget was too tight for a fresh TLS handshake on a
  mobile/Tailscale link. The HTTPX connect/pool/read timeouts are now
  settings (`CCC_TELEGRAM_{CONNECT,POOL,READ}_TIMEOUT`, defaults 10 s; the
  getUpdates long-poll keeps its 35 s read) and the lifecycle counts the
  consecutive initialize() failures: at `CCC_ALERT_INIT_FAILURES` (default 3)
  it writes one `telegram_init_retry_loop` alert to the channel-neutral push
  spool — not gated on the process's own `CCC_PUSH_ENABLED`, so a Matrix
  spool notifier on the node delivers it while Telegram is unreachable — and
  one `telegram_init_recovered` notice when initialize() next succeeds.
  `health.json` now reports the real consecutive-failure count instead of 1.

- **`node_status` remote collection works again and finds the peer's checkout
  (#1990).** The ssh invocation passed `--local`, a flag the peer CLI never
  had, so every remote call — even against an `/opt/ccc-node` peer — came back
  `unknown, exit 2`; and the single `/opt/ccc-node` path could not serve
  Termux (`$HOME/ccc-node`) or `/root/ccc-node` peers. The peer now probes
  `CCC_NODE_STATUS_REMOTE_PATH` (when set), `/opt/ccc-node`, `/root/ccc-node`
  and `$HOME/ccc-node` and execs the first `scripts/ccc-node-status.py` it
  finds, with no flags.

## [0.6.0] — 2026-09-24

Release train covering main from `v0.5.0` (2026-07-26) to `c7896c4b`
(789 commits): Matrix frontend, danso/Codex runtime hardening, skill
promotion/intake pipeline, self-update activation, and the 2026-09-24
repository re-evaluation batch (#1528: orphaned-test guard #1968, repo-wide
node-name ratchet #1969). Notes below are the accumulated `Unreleased`
entries, newest first.

- **Grok: tool-backed answers arrive whole (#1966).** On host `84a5db0` the
  Bot prefaces a lookup with one short row ("서울 오늘 날씨 잠깐 확인할게.") and
  writes the answer 10 s+ later, so the #1933 quiescence window closed on the
  preface and the room never saw the weather (2026-09-24 09:36 KST; the
  native app had both rows). `unfinished_preface()` recognises a single short
  promissive row (Korean `~할게/~볼게/~줄게`, `잠깐`, `확인 중`, English "let
  me check" / "one moment"); while the newest validated row is such a
  preface, settling keeps re-reading the tail for up to
  `REPLY_PREFACE_SETTLE_SECONDS` (90 s, inside `TURN_SECONDS`) after the reply
  was first seen. A complete answer — including one that closes with an
  offer ("… 필요하면 더 알려줄게.") — still returns after the 10 s window, and a
  preface the Bot never follows up is delivered at the cap, never left
  uncertain. Nothing is resent.

- **Matrix frontend reads photos and files (#1795).** Encrypted `m.image` /
  `m.file` / `m.video` / `m.audio` events used to be dropped silently — an
  owner's two photos on 2026-09-24 got no answer and no log line. They are now
  admitted under the text rules (decrypted, pinned/verified device, family
  rooms need an explicit address in the caption; plaintext media refused),
  queued with the `EncryptedFile` in a new `jobs.attachment` column (idempotent
  migration; cleared once the turn has a result), downloaded from the
  authenticated media API, SHA-256-verified and AES-CTR-decrypted, bounded by
  the Telegram image/document limits, staged 0600 under
  `<BOT_DATA_DIR>/matrix-media/`, and handed to the agent with the Telegram
  image/document prompt (`channel="Matrix"`; Telegram wording unchanged). The
  file is deleted when the turn ends. Failures answer the room once without
  running the agent and never stop the service; drops are logged body-free
  (`matrix media ignored reason=…`). The Grok frontend stays text-only.

- **setup/termux: the managed-checkout guard hooks actually run on Termux.**
  The installed `post-checkout`/`pre-commit` hooks kept the source's
  `#!/usr/bin/env bash`, but Android has no `/usr/bin/env` and git exec()s
  hooks directly, so git failed with `cannot exec … No such file or
  directory` (#1950). The guard never warned, every commit in the managed
  checkout was refused without the guard running, and because post-checkout's
  status becomes checkout's own, even `git switch main` on `main` exited 1.
  On Termux (`TERMUX_VERSION` or `$PREFIX` under `*/com.termux/*`) setup now
  installs the hooks with an absolute `#!$PREFIX/bin/bash` first line; the
  tracked source, the marker, and non-Termux installs are unchanged, and a
  missing `$PREFIX/bin/bash` warns and installs verbatim.
  `recover_stray_branch()` in self-update now judges a switch by where HEAD
  landed (on the branch, clean tree) instead of checkout's exit status, so a
  failing post-checkout hook no longer turns a completed recovery into a
  fail-closed stall.

- **self-update: a regular-file `self-update.lock` no longer stalls the node
  silently.** The lock is a `mkdir` directory, but an external script that
  opened the same path with `O_CREAT` + `flock` left a regular file behind and
  every later tick exited 3 with no log line while `status` said `free` —
  11 fleet nodes stopped updating on 2026-09-22 (#1945). A foreign file is now
  probed with a non-blocking `flock` (fallback: 30-minute mtime) and removed
  when nobody holds it; a held one or a symlink still fails closed. Every
  lock-held abort is logged as `abort reason=lock-held kind=…`, and `status`
  shows `FOREIGN-FILE (held|stale)`. The docs now state the lock contract for
  external serializers (`mkdir`/`rmdir` only).

- **bridge/matrix: replies carry the message they answer.** When a user
  uses the Matrix reply feature (`m.relates_to.m.in_reply_to`), the agent
  used to see only the reply text — Element X no longer sends the legacy
  quote fallback — so "이거 다시 설명해줘" had no referent (#1943). The
  transport now resolves the parent (bounded in-memory cache of recent
  trusted texts, the bot's own sent chunks included; else
  `GET /rooms/{room}/event/{id}` + megolm decrypt) and prefixes the job body
  with a `[Reply context: …]` header plus a quoted excerpt (≤2000 chars,
  kept within `MAX_TEXT_BYTES`). Only encrypted parents from the bot or an
  allowed sender's trusted device are quoted; plaintext/untrusted parents
  and any fetch/decrypt failure fall back to the plain reply (fail-open,
  never a SafetyStop; `reply_context_miss` meta records the miss). A legacy
  `> <@user>` fallback is stripped from the body; the family mention gate
  still reads the original body, so admission is unchanged. `/command` and
  bare-number replies (numbered menus) stay verbatim, and a replayed sync
  never re-enriches a stored job (digest stays stable).

- **security: the A2A edge secret no longer travels in curl argv on local
  broker calls.** The five local broker curls in `rescreen-rotation.py`
  (`/workers?include=stale_read_path`, `/audit?action=task.failed`) and
  `ccc-skill-promotion.py` (`/health`, `/workers`, `/tasks/<id>`) embedded
  the secret in `-H "x-a2a-edge-secret: <value>"`, readable from
  `/proc/<pid>/cmdline` by any local user while the request was in flight
  (#1884). All five now share a contextmanager that writes the header to a
  `mktemp` file (created 0600) and passes it as `curl --header @file`,
  unlinked when the request block exits — the `a2a-task-state-poll.sh`
  precedent. Remote SSH branches keep `$S` substitution; the value never
  reaches logs, exceptions, or test fixtures. Verified: new `EDGE-HEADER`
  unit test (argv carries only the temp path, mode 0600, exact header
  content, file removed after the with-block); rescreen-rotation and
  skill-promotion suites assert the secret value is absent from the
  recorded curl argv.

- **Danso recovery offers default to typed 1/2/3 instead of tap buttons.**
  `CCC_TELEGRAM_DANSO_RECOVERY_TEXT` Field default and the mixin getattr
  fallback both flip false → true, matching the gongmyoung/soonwook drop-in
  that already ran text mode in production. Unset env now renders the numbered
  menu with no inline keyboard; `CCC_TELEGRAM_DANSO_RECOVERY_TEXT=false` keeps
  the old buttons. Claim/guard/dispatch discipline is unchanged. Auto-resume
  remains opt-in. Docs: `docs/danso-telegram.md`, `bridge/CLAUDE.md`,
  `bridge/.env.example`.

- **skill-review: degraded-telemetry lines carry the skill name, and the
  wrapper's state path is private at every component.** The two
  `note_degraded` call sites that know which skill degraded
  (`wrapper:curator_nonzero`, `wrapper:curator_*` reason relay) now append an
  optional third field, so the retirement audit (#1648) can attribute a
  degrade to a skill instead of an anonymous line; nameless lines keep the
  original two-field format, so existing parsers stay compatible either way.
  The name bypasses `ownership._validate_name`, so it is sanitized before
  logging: CR/LF folded to spaces (one line per degrade) and capped at 64
  bytes. First-touch creation of the state path now uses a `umask 077`
  subshell — `mkdir -p -m 700` modes the leaf alone and a world-readable
  `state` intermediate would poison every later recording bump into a
  permanent `contract:unsafe_state_directory` fail-open. Verified: new
  hermetic suite `curator-bump.test.sh` 17 PASS (restricted-PATH jq/python3
  loss, curator nonzero, overlong names, size cap, component modes #1866).
- **memory: pin Termux MemPalace to 3.10.0.** The PRoot installer, managed
  lock, and memory probe still required 3.6.0 after the fleet package moved
  to 3.10.0, so `--apply` fail-closed on version drift and `ccc-memory-check`
  treated live Termux metadata as invalid. The supported pin is now 3.10.0
  (`chromadb==1.5.9` unchanged; #1864). A managed container whose venv is
  already on 3.10.0 may catch up a lock that differs only in the
  `mempalace==` pin; any other lock drift still fails closed. Verified:
  `install-termux-mempalace.test.sh` 17→20 PASS, reverse-validated
  unsupported-version and lock catch-up.

- **skill-promotion: opt-in auto-drain of the intake backlog.** Three
  publisher flags, all default OFF, so a node that has not opted in is
  byte-identical to today. `skill-promotion.supersede-autoclose` (env
  `CCC_SKILL_PROMOTION_SUPERSEDE_AUTOCLOSE`) closes an older OPEN intake PR
  when a newer tree for the same `(node, name, provider)` lineage has been
  published — the 19 duplicate-name pile-ups. `reject` latest-verdicts stay
  open (policies/REVIEW.md). `skill-promotion.auto-promote` runs the existing
  `promote` command from `collect` (draft `approved/*` PR, audience `shared`).
  `skill-promotion.auto-merge` mark-readies and squash-merges that PR only
  when the batch recorded no identity hits and CI is green; identity-hit
  batches stay draft. Never `--admin`. The existing `autoclose` flag still
  closes intake PRs only after the matching tree is on `approved/`.

- **web-routing: from Claude-only MCP routing to a cross-harness skill
  (#1630 follow-up).** `skills/web-routing` pointed exclusively at the
  Firecrawl/SearXNG MCP tools (`mcp__firecrawl__*`, `mcp__searxng__*`), so on
  any lane without those servers registered the skill was inert — including the
  Codex managed copy provisioned from this source (catalog audience `shared`).
  The three reviewed stdlib helpers from the Piri-lane `web` skill
  (web_search/web_fetch/web_developer) and their hermetic suite (116 PASS) are
  now bundled under `skills/web-routing/scripts/`, and SKILL.md was rewritten
  around `<skill-root>`-relative invocations (the #1844 convention), so the
  same routing — Firecrawl search / scrape / Developer Index with SearXNG as an
  explicit-only fallback — holds on Claude, Codex, and Danso via the shell
  tool. MCP tools are demoted to an equivalent transport where registered.
  This also resolves the fleet-skills#59 major/triggering finding: the
  `agents/openai.yaml` default prompt advertised SearXNG as the general-search
  default, contradicting the skill's own Firecrawl-first policy.
  `docs/codex-managed-skills.md` managed-set wording corrected to match.
  Verified: `web_tools.test.sh` 116 PASS at the bundled location,
  `ccc_codex_skills.py validate` ok (156 assets), `ccc_codex_skills_test.py`
  OK, skill-registry update+validate ok (38 skills), ruff clean,
  `validate-harness.sh` static phase green. Helper bodies are byte-identical
  to `piri/skills/web` except web_search.py's SearXNG default: the canon may
  not embed node identifiers (#1446 — the old default leaked the Tailnet
  hostname), so this copy requires `SEARXNG_URL` (exit 64 with a pointer to
  the Family Wiki searxng page when unset) where the Piri lane keeps its
  lane-local default.

- **auto-distill: the prefixed-secret pattern stopped at the first underscore
  (#1840).** A real issued key is multi-segment — `apikey_<36hex>_<64hex>` — and
  the body class `[A-Za-z0-9]{32,}` excluded `_`, so only the first segment was
  masked and the trailing 64 characters survived (43 of 108 masked, observed
  against a live key right after #1848 landed). The body now allows `_` after the
  first character. The single-segment test fixtures (`"1" * 40`) are what hid it;
  two- and three-segment fixtures and a `snake_case` false-positive probe were
  added. Verified 0 false positives over the same benign corpus.
  Receipt re-issued as **TM-3448** (source `124e89be…`, surface `9894a32b…`
  unchanged): TP 15 / FP 2 / FN 8 / TN 22 (precision 88%, recall 65%), recheck
  4/12 over baseline 1, collateral 0.

- **auto-distill: masker/gate secret-pattern parity, and two holes both copies
  shared (#1840).** #1841 could only fix the publish gate — `auto-distill.py` is
  pinned by its exact-source receipt. This adds the masker half: the
  `<multi-word>_<32+>` prefixed shape (`apikey_…`, which `_ASSIGN_RE` missed
  because it requires a `:`/`=` separator), a negative lookahead so
  `1758240000:<sha40>` watermark prose is no longer masked as a Telegram bot
  token (it was corrupting verbatim evidence quotes), and ASCII-only lookarounds
  in place of every `\b` — `\b` is Unicode-aware, so a token glued to a Korean
  particle (`AKIA…이다`, `키는ghp_…였다`) escaped both copies, which is the normal
  case in a Korean corpus rather than the exotic one. Also `npm_{36}` → `{36,}`
  (a 37-char token was missed outright) and `dop_v1_[a-f0-9]` →
  `[A-Fa-f0-9]`. The two pattern copies are now byte-identical, so
  `test_redact.py` pins them by parsing top-level alternatives and both declared
  difference sets are empty.
  Receipt re-issued as **TM-3447** (source `1086999d…`, surface `9894a32b…`
  unchanged): TP 14 / FP 1 / FN 9 / TN 23, recheck 6/12 over baseline 1,
  collateral 0 — **numerically identical to TM-3446**, confirming the change is
  canon-dedup-neutral. Frozen `WIKI_AGENT_HOME` snapshot, crontab untouched;
  corpus gate VALID (aggregate identical before/after).

- **auto-distill: transport failures no longer spend the dead-letter budget
  (#1831).** Failures where the model was never reached (`model_unavailable:*`,
  limit/overload stderr on a non-zero exit, `model_spawn_error`) count against
  a separate bounded `TRANSPORT_FAIL_BUDGET` (48 ≈ 24h at `*/30`) instead of the
  3-attempt quality budget, so an account-limit outage no longer parks finished
  sessions forever after ~1.5h. Two consecutive transport failures open a
  per-run circuit (`transport_circuit_open`); `--revive-dead-letters [--only]`
  is the one-shot operator recovery for already-parked sessions.
  Receipt re-issued as **TM-3446** (source `29c3c4c2…`, surface `9894a32b…`):
  TP 14 / FP 1 / FN 9 / TN 23 (precision 93%, recall 61%), recheck 6/12 over
  baseline 1, collateral 0. The run read a **frozen `WIKI_AGENT_HOME`
  snapshot** instead of pausing crons: pausing the two TM-3321 crons was not
  enough (a third path, the hourly `semantic-refresh`, plus any
  `wiki-agent load/grep/log-tail` re-syncs the cache), and the first attempt
  was invalidated by 4 moved files. Corpus gate VALID on the snapshot while the
  live cache moved during the run.

- Disable the piri usage-budget cap by fleet default (`CCC_USAGE_BUDGET_TOKENS_PIRI`
  default 2,000,000 → 0): piri meters request counts rather than normalized
  tokens, and its legitimate daily autonomous volume saturated the shared
  default (daily warn alerts; enforce clipped normal operation at 1,995,793
  tokens on nosuk, 2026-09-17). The #388 meter treats `budget<=0` as
  allowed-and-metered, so metering stays on — only the cap is gone. The doctor
  now resolves the piri budget through `USAGE_BUDGET_TOKENS_PIRI_DEFAULT` (0)
  and reports an unset piri budget as an informational policy state instead of
  the finite-budget warning, which remains for explicitly zeroed budgets and
  disabled metering. Metering/alert behavior for claude/codex/danso unchanged.

- Add text-mode Danso recovery offers (`CCC_TELEGRAM_DANSO_RECOVERY_TEXT`):
  the failed-task offer renders as a numbered menu and the user answers by
  typing 1/2/3 instead of tapping inline buttons. Refactors the recovery
  choice application into a shared body so callback and typed inputs keep
  identical claim/guard/dispatch discipline; button mode stays the default.

- Fix `approve-via-relay.sh` false failure (`exit 65`) on repos whose branch
  protection requires zero approving reviews (#1714): `reviewDecision` reads
  `null` there even after a successful approval, so post-approval verification
  now judges the recorded exact-head approving review and fails only on an
  explicit `CHANGES_REQUESTED`. The helper is also idempotent per actor and
  exact head: a re-run reuses an already-recorded exact-head approving review
  instead of stacking a duplicate approval. Regression suites cover
  `reviewDecision: null` success, missing-review failure, re-run
  idempotency, and `CHANGES_REQUESTED`.
- Enable the merge queue on `main`: `merge_group` triggers for `ci.yml` and
  `codeql.yml` (required contexts re-report on the queue's
  `gh-readonly-queue/main/<pr>-<sha>` group refs), the `merge_queue` rule on
  ruleset `18203378` applied post-merge (squash, `ALLGREEN`, group 1–5), the
  queue section in `docs/ci-governance.md`, and the enqueue flow in the
  `gh-pr-flow` skill. Direct merge API calls on `main` are refused once the
  rule is live; PRs land by enqueue with checks re-run on the group ref.
- Add `incident_find` as one read-only evidence search behind a JSON CLI
  (`scripts/ccc-incident-find.py`) and a fifth `family-ops` MCP tool: wiki
  candidates via `wiki-agent find --json` (with abstention preserved) plus
  optional GitHub issue/PR search on one repository (#1694 item 5, the
  roadmap's final tool). Results are candidates only — reading the evidence
  and any approval stay separate steps.

- Add `deployment_diff` as one read-only pre-deployment snapshot behind a
  JSON CLI (`scripts/ccc-deployment-diff.py`) and a fourth `family-ops` MCP
  tool: serving checkout vs origin/main (ahead/behind/dirty), installed
  marker + ccc-doctor drift rows, dependency file changes, latest setup
  backup, and an informational restart-recommendation verdict (#1694
  item 4). Reuses the self-update check/doctor sources; fetch follows the
  check.sh read-only precedent and nothing pulls, installs, or restarts.

- Add `pr_readiness` as one read-only pre-merge lookup behind a JSON CLI
  (`scripts/ccc-pr-readiness.py`) and a third `family-ops` MCP tool: head
  sha/mergeability, CI rollup counted with the same rule the gh-pr-flow
  relay approval gate uses, latest reviews (non-author, head-matched
  approvals, changes requested), and unresolved review threads (#1694
  item 3). Informational snapshot only — approvals and merge-time
  re-verification keep their own rules.

- Extend the skill-autosave cron installer to the danso lane (#1657 owner
  decision B): `--provider danso`, `--danso-drafting` (bakes
  `CCC_SKILL_DANSO_DRAFTING=1`), and `--danso-state-dir` (bakes
  `CCC_DANSO_STATE_DIR`, inherited from the environment when the flag is
  unset, rejected when relative or carrying a double quote, dollar, backtick,
  or backslash); `--promotion-providers` accepts danso as a member. A danso
  provider entry without a resolvable state dir still installs but warns,
  because the scheduled sweep fails closed without it (#1659).

- Add `task_status` as one read-only recovery call behind a JSON CLI
  (`scripts/ccc-task-status.py`) and a second `family-ops` MCP tool: the
  agent checkpoint (working-state), resume note, and external wait promises
  (active pending / dropped) with bounded content, observation time, and
  section-scoped unknown on partial failure (#1694 item 2).

- Give Danso-provider nodes a nunchi feed and make feed/provider drift visible
  (#1698). `install-nunchi.sh` only knew the claude/codex/piri lanes, so a node
  that moved to `CCC_AGENT_PROVIDER=danso` kept running its previous feed
  against an input that never fills again — every tick reported `ingested: 0`,
  exited 0 and looked healthy, leaving gongmyoung 6 days and soonwook 43 days
  without a new fact. New `hooks/nunchi/danso-feed.sh` mirrors the bridge's
  own `danso-distill-journal` through the existing `bridge-journal.py` adapter
  at zero LLM cost (re-extracting the raw native journals would have needed
  Danso credentials in cron), and reports an absent journal as
  `skipped: distill-journal-missing` instead of a silent zero. All four lanes
  now share one tick writer (`hooks/nunchi/feed-common.sh`) that records
  `feed_provider` and `feed_provider_mismatch`, resolved at runtime rather than
  pinned into cron so the drift can actually be observed; `ccc-doctor` reports
  both as nunchi-collection findings, and installer auto-detection consults
  `CCC_AGENT_PROVIDER` before probing the bridge.

- Add `node_status` as one aggregated read-only call behind a JSON CLI
  (`scripts/ccc-node-status.py`) and the new `family-ops` stdio MCP tool,
  reusing ccc-bridge-locate, `bridge/start.sh --status` and agent-cron
  status sources (#1694). Every section reports ok/unknown with latency,
  partial failures stay node-scoped, optional ssh peer aggregation is
  node-scoped fail-open, and the shared MCP stdio framing moves to
  `bridge/core/mcp_stdio.py` for reuse by both family servers.

- Add skill lookup as one common search/read implementation behind a JSON CLI
  (`scripts/ccc-skill-lookup.py`), a stdlib-only `family-skills` stdio MCP
  server, and explicit owner-profile bridge injection that reuses the existing
  `family-wiki` server without overwriting the curated web MCP (#1678).
  Policy (external/shared contexts) is enforced from the process environment at
  every call; repo reads verify the registry revision and report stale content
  instead of serving drift.

- Danso now delivers completed interim explanations during ordinary and long tasks,
  independent of draft streaming, and wakes progress consumers before CLI exit (#1673).

- Make Grok Telegram **direct on the Grok computer** (`CCC_GROK_TRANSPORT=local`).
  Seoseo SSH hop is retired. SSH transport remains non-production.

- Offer a conversation-bound recovery summary and explicit Continue/New/Inspect
  choices after interrupted Danso tasks or bridge restart (#1667). Preserve
  original journals, validate choices at dispatch, and consume optional native
  recovery diagnostics without automatically replaying work.

- Refuse ordinary Termux restart before stopping the live bridge when its
  Python API, dependency fingerprint or runtime checks require preparation
  (#1577). Preserve updater failure reporting and recovery artifacts.

- Run prepared-recovery rehearsals on Termux Python reporting `android`, with
  host-resolved tool paths and isolated child environments (#1574, #1527).

- Add opt-in prepared restart with one explicit retained source/runtime recovery
  attempt, private transition evidence and distinct recovery outcomes (#1572, #1527).

- Rehearse explicit prepared-generation recovery across two real source/venv
  pairs, including candidate and recovery failures with retained artifacts
  (#1570, #1527).

- Commit the self-update installed SHA after bridge configuration preflight,
  so a rolled-back update cannot hide a later required redeployment (#1568).

- Preserve the token lock inode across shell, launchd and Python cleanup so
  a concurrent launcher cannot acquire a second lock on a recreated file
  (#1565, #1527).

- Add a validated external restart command budget to self-update, preserving
  timeout failures and recovery artifacts (#1562, #1527).

- **auto-distill evaluation receipt re-issued as TM-3322 (#1561).** The fix
  below moves `unwrap_claude_envelope`/`extract_json`, both canon-surface
  members, so the receipt had to be re-issued against the new source
  (`cbc585ce…`, surface `d812bf45…`). Gate PASS: TP 16 / FP 1 / FN 7 / TN 23
  (precision 94%, recall 70%), recheck 5/12 over baseline 1, collateral 0.
  The run was held on gwakga with **both** corpus-moving crons paused — the
  dedup judgement greps the live wiki cache, and one evaluation (~35 min)
  outlasts the 30-minute auto-distill cron *and* the `wiki-agent sync-cache`
  cron at :10/:40, so an unpaused run cannot hold its corpus still. A new
  corpus gate records the cache manifest before and after and fails the run if
  any of the 579 documents moved; this run moved none. `evaluation.model` now
  records the id actually handed to the launcher rather than an alias that was
  never passed, and the receipt tests no longer assume the canonical receipt
  uses a bare alias — an assumption that silently disarmed the alias-family
  check the moment a fully-qualified id was pinned.

- **auto-distill separates transport failures from model output (#1561).**
  A Claude Code `--output-format json` envelope can carry `is_error: true`
  with exit code 0 — the model was never reached (session limit, API error) —
  and the human-readable sentence in `result` was handed downstream as if it
  were the model's reply. It surfaced as `no_json`, indistinguishable from a
  model that genuinely emitted malformed JSON, and was counted as one
  successful request in usage accounting. `unwrap_claude_envelope()` now
  reports such envelopes (and envelopes with no `modelUsage` at zero cost) as
  `model_unavailable:<kind>` with no usage attached. Gate behaviour is
  deliberately unchanged: each gate still branches on the same `err`, so this
  only makes the failure distinguishable and countable. Measured on gwakga
  2026-09-06 (#1547 r2): 28 of 47 envelopes were session-limit errors, and
  the run still reported plausible metrics (26% recall; 67% on the valid 19).

- Prepared bridge restart now requires a fresh matching serving generation,
  rather than generic availability, before reporting success (#1559, #1527).

- Unmanaged bridge stop/restart now honors the bounded drain with one70s grace
  budget, avoids duplicate termination signals, and retains bookkeeping on
  failed stops (#1554, #1527).

- **shellcheck warning ratchet retired (#1510).** The `SC_WARN_BASELINE`
  manifest introduced with #1484 (91 scripts carrying pre-existing
  warning-level findings) was burned down to empty over five batches and is
  now removed from `scripts/validate-harness.sh` together with its
  clean-entry ratchet check. Every tracked `*.sh` plus `SC_SCOPE_EXTRA` is
  linted at `shellcheck --severity=warning` (`-e SC2155,SC1090,SC1091`); the
  repo-wide error-level sweep stays as a backstop. `validate-harness.test.sh`
  now proves, in a fixture repo, that one new warning-level finding in any
  tracked script fails the static phase while a clean tree passes.
  `scripts/ccc-security-audit.sh` no longer writes a `/tmp/scan-dump-*.json`
  debug copy of the erasure-planner scan output on every run (leftover from
  #1452, flagged in #1550).

- Bridge health now records startup source/interpreter/dependency provenance alongside the actual process and service state (#1527).

- Add opt-in prepared-runtime selection with source sealing, validation before
  stop, no-install startup and private append-only launch references (#1527).

- Add experimental opt-in Termux build preparation using the existing distro maturin, pinned
  build tools, all five native runtime packages and a private pip/build cache
  (#1539). New runtimes must pass hash-locked bootstrap, readiness and optional real
  forced reinstall; phase deadlines, provenance and failure artifacts are kept.


### Changed
- **Termux Python build API (#1532).** Dependency builds use the interpreter's
  API contract instead of the device OS SDK. Conflicting overrides fail before
  installation, and native/SDK success cannot hide a failed Termux pip check.
- **Runtime readiness receipts (#1525, #1527).** A read-only observer checks
  native imports, SDK, AES-GCM and installed dependency consistency with
  bounded child-process waits. It emits platform/source/lock provenance and
  timings while keeping unperformed lifecycle scenarios explicitly not-run.
- **Self-update forced recovery and health deadlines (#1523).** Same-SHA
  forced updates restart external runtimes; operator commands fail closed
  without timeout support, and health budgets include probe execution.
- **A2A payload lifetime (#1524).** Dispatch unlinks its private temporary
  payload before exec while preserving stdin bytes, PID, signals and exit
  status. Invalid JSON fails before invoking a handler.
- **Platform and governance evidence (#1525, #1526, #1528).** Bridge CI
  adds Python 3.14 at the existing coverage floor. A read-only gh-backed
  reporter compares desired checks with effective GitHub protection; Android
  validation and the remaining improvement roadmap have explicit milestones.
- **SessionStart memory render is one Python process; setup's canonical-path
  rewrite is one call (#1484, #1504).** `load-memory.sh` drove the memory
  pipeline as four `memory_render.py` subcommands around bash parallel lanes
  (`sleep 0.05` polling, mktemp search dirs); a new `pipeline` subcommand does
  dynamic-budget → bounded search lanes (threads under one global deadline) →
  merge → filter → dedup → render + promises/detached blocks in a single
  process, and the final `limit-bytes` pass only spawns when the cap is
  exceeded (`scan-injection.sh` stays its own spawn — it is a security
  boundary). `ccc-memory-query.sh` reuses the statusline's 5 s git-state TSV
  cache (dirty=0 → no git call) and replaces its sed/tr/cut chains with
  builtins; `refresh-memory.sh` takes `now_ms` from `EPOCHREALTIME` (python
  fallback) and writes `.status.json` through tmp + `mv -f`.
  `scripts/lib/canonical_paths.py` gains `--files-from -` (NUL-separated), so
  `setup.sh` rewrites the install tree in one call instead of one interpreter
  per file. Measured (12 cores, live-copy fixture, median of 5 interleaved
  runs): python3 execve on the SessionStart critical path 14 → 8, total execve
  51 → 40 (38 warm), total_ms 539 → 367 (340 warm), dynamic_budget 39 → 12 ms,
  render 76 → 39 ms; `additionalContext` byte-identical in all 5 pairs.
  `setup.sh` (real install, non-canonical HOME): python3 132 → 7, exec
  751 → 627, install tree 127/127 identical. 17 suites FAIL=0; pytest
  8 + 103 passed.
- **scripts: fs/lock/time helpers consolidated into `ccc_secure_fs`
  (#1484, #1503).** The UTC-now, bounded-int-env, owner-only read, JSONL
  read/append, atomic-replace and flock helpers copied across
  `ccc-skill-promotion.py`, `ccc_doctor.py`, `agent_cron*.py`,
  `ccc_codex_memory.py` and `ccc_memory_probe.py` now live once in
  `bridge/utils/secure_fs.py` (installed verbatim as
  `~/.claude/hooks/ccc_secure_fs.py`; `scripts/ccc_secure_fs.py` re-exports):
  `utc_now_iso`, `bounded_int_env`, `read_owner_only_bytes`,
  `parse_jsonl_rows` / `read_jsonl_rows`, `json_line` / `append_jsonl_line`,
  `atomic_write_bytes/text`, `open_lock_descriptor` / `acquire_flock` /
  `flock_guard`. Every call site keeps its error codes, exit codes, on-disk
  formats and modes; the divergences all point the fail-closed way
  (`O_NOFOLLOW` on the promotion lock/ledger and the agent-cron store lock, a
  short-write loop on ledger appends, fd re-check on drop-state reads,
  `O_CLOEXEC` on the codex-memory lock, agent-cron `write_doc` temp created
  0600 instead of umask-then-chmod). Hook-side Python (`ownership.py`,
  `curator.py`, nunchi) keeps its private copies — `hooks/lib/` has no import
  convention yet. The #1477 promotion-lock test wait is a bounded 30 s poll
  that fails loudly. `test_secure_fs_module.py` +14; consumer scripts
  +86 / −272 LOC.
- **validate-harness: suites, py_compile and shellcheck scope are discovered
  from `git ls-files` + markers; the hand-maintained lists are gone
  (#1484, #1502).** `discover_plan()` replaces four arrays: every tracked
  `*.test.sh` is a suite (minus `HARNESS_EXCLUDE`, empty — the old 109-entry
  list was byte-for-byte the tracked set; no shebang / stale exclude / no git /
  zero suites all FAIL), the umask-0002 re-run set is the suites whose header
  comment carries `# harness: umask-rerun` (marker added to the same 10),
  py_compile covers every tracked `*.py` outside `bridge/` (20 → 91;
  `bridge/runtime_config_check.py` is covered by the bridge pytest matrix),
  and warning-level shellcheck covers every tracked `*.sh` plus
  `scripts/git-hooks/managed-checkout-guard` (25 → 132) minus a 91-entry
  `SC_WARN_BASELINE` ratchet — a baseline entry that becomes clean, or goes
  stale, fails the run, and new scripts are never added to it. `--dump-plan`
  prints the plan (`suite` / `umask-rerun` / `py_compile` /
  `shellcheck-warning`). Equivalence vs the old script in the same tree: suite
  set 109 = 109, umask 10 = 10, `LIST_ONLY` n=1 identical (119 runs, est.
  857 s), n=4 shard counts/loads/union identical (per-shard membership shifts
  because LPT ties now break in index order; the heavy suites still land
  apart). The #1482/#1488 shard interface is untouched; contributor rules in
  `docs/ci-governance.md`. `validate-harness.test.sh` 32 → 45.
- **bridge: one `bot_ports` Protocol set; MRO-shadowed queue methods dropped;
  `bot_commands` history scans offloaded; config-default drift aligned
  (#1484, #1500).** The seven per-mixin Protocol copies (21 classes) had
  drifted from the objects `TelegramBot.__init__` injects; `core/bot_ports.py`
  declares each once with its concrete signature.
  `BotCommandMixin._enqueue_user_task` / `_clear_user_queue`, which the MRO
  always resolved to `BotFollowupQueueMixin`, are removed rather than kept as
  dead code. The
  `/resume` and `/history` transcript scans deferred by #1498 go through
  `asyncio.to_thread`; the `busy_notice_min_elapsed_seconds` literal fallback
  is gone and the streaming bubble-size stub fallback is 1200 like the
  `Settings` default. +122 / −483; bridge 2764 passed. Details in
  `bridge/CHANGELOG.md`.
- **bridge: usage-meter writes, no-op session `update()` and the
  last-assistant transcript read leave the event loop (#1479, #1498).**
  `UsageMeter.record()` (flock + reload + atomic rewrite) is awaited through
  `asyncio.to_thread` under a per-handler FIFO lock (the Codex per-thread
  baseline is a non-commutative read-modify-write); `SessionStore.update()`
  skips the four fsyncs when nothing changed;
  `get_session_last_assistant_message` reads the transcript tail-first in
  64 KiB blocks — on a 15.1 MB / 24,001-line synthetic transcript: 1 read,
  65,536 bytes (0.43%), 0.27 ms vs 107.4 ms for the forward scan, same
  result. Bridge 2764 passed (+10). Details in `bridge/CHANGELOG.md`.
- **bridge: ledger and active-turn fsync writes leave the event loop; ANSI
  regex hoisted (#1479, #1493).** `_ledger_create` / `_project_request_phase`
  / `_ledger_finish` run through `asyncio.to_thread` under a per-handler lock
  so projections land in issue order; `publish_active_turn` moved out of
  `_session_guard_lock` (its critical section no longer contains disk I/O)
  and both route writes are shielded so a `/stop` mid-publish cannot let the
  `finally` clear overtake the publish and leave a stale 6 h route.
  `RequestProgressCoordinator.start` became async. 5 new tests; bridge 2754
  passed. Details in `bridge/CHANGELOG.md`.
- **CI: `validate-harness` hook tests are sharded across a 4-way matrix
  (#1482).** The job ran 15m42s on main (run 33930573500) and was the sole
  critical path — 14m33s of it the sequential hook-test loop (setup.test.sh
  alone 189 s + 185 s under umask 0002). `scripts/validate-harness.sh` gains
  an opt-in env interface: `CCC_HARNESS_PHASE=static|hook-tests`,
  `CCC_HARNESS_SHARD=<i>/<n>` (deterministic greedy bin-packing by a small
  weight table so the heavy suites land on different shards; the umask-0002
  re-runs are part of the same work list) and `CCC_HARNESS_LIST_ONLY=1`
  (print the assignment, exit 0). With nothing set the script is the same
  single full run as before. `ci.yml` now has `validate-harness-static`
  (non-test phases, once), a `validate-harness-shard (1..4)` matrix, and a
  `validate-harness` aggregator (`needs` both, `if: always()`, fails unless
  every leg succeeded) so the required-check context keeps its name and
  `.github/required-checks.json` is untouched. Expected wall time ~4-5 min
  instead of ~16.

### Fixed
- **shell: atomic bridge token lock; Termux-safe checkout owner guard;
  manifest + prune for `commands/` and `output-styles/` (#1480 items 2, 4, 5;
  #1499).** `bridge/start.sh` took its token lock as read + `kill -0` +
  `printf >`, so two concurrent `start.sh -d` both passed;
  `acquire_token_lock` now tries `flock -n` on fd 8 (held for the process
  lifetime, so the bot is the holder after `exec python`), then python
  `fcntl.flock` on the same inherited fd, then the #1487 mkdir claim with a
  sole-reclaimer token (the concurrent stale-reclaim race the test reproduced).
  The lock-file format is unchanged, so `--status/--stop`, `health.py` and
  `service-launchd.sh` keep their contract; `prepare_runtime`'s `cd` failure
  is no longer ignored (SC2164). `setup.sh` hardcoded `/usr/bin/stat` and
  `/usr/bin/id`, so on Termux (no `/usr`) the checkout owner guard compared
  empty strings and silently passed; `_ccc_sysbin` searches
  `/usr/bin /bin ${PREFIX}/bin` (PATH is not trusted) and an unresolved binary
  is a noted skip. `commands/` and `output-styles/` were plain `cp` with no
  prune; they now go through `install_repo_files_into` (per-file
  `atomic_install`, `state/repo-{commands,output-styles}.manifest`, prune of
  previous-manifest entries only — modified files are kept with a note,
  node-local files untouched). start-lib 58, service-install 124, setup 171,
  unittest 43. Termux not verified on a device.
- **skill-review ownership: a torn ledger tail is reported, not fail-closed;
  `Path.home()` defaults (#1481 items 3, 5; #1497).** `_read_ledger` raised
  `ownership_ledger_invalid` on any parse error, so a crash mid-append left
  every later ledger-reading command failing closed for good. Rows are always
  newline-terminated in one `os.write`, so bytes after the last `\n` can only
  be a torn write: the read skips the fragment and reports
  `ownership_ledger_torn_tail=1` (JSON report + stderr); any other bad line
  (mid-file, newline-terminated non-JSON, non-object row) still fails closed;
  `_append_ledger` truncates the fragment under an exclusive `flock` before
  writing (`ownership_ledger_torn_tail_repaired=1`). The hardcoded `/root`
  HOME default in `ownership.py`, `ccc-skill-promotion.py` and
  `ccc_memory_probe.py` is `Path.home()`. `ownership.test.sh` +11 (70/0).
  Item 4 (auto-distill atomic AUTO.md/watermark writes) is parked pending a
  receipt refresh — the exact-source SHA pinned by `evaluation-receipt.json`
  would move.
- **nunchi: sqlite busy timeout + WAL (opt-out), atomic snapshot/health
  writes, index-driven session scope, single-pass transcript (#1478,
  #1494).** `sqlite3.connect` had no busy timeout, `ingest` held one write
  transaction across its whole loop, and `sessionstart.sh` launches
  `snapshot` concurrently — "database is locked" was caught nowhere, so the
  SessionStart-side snapshot/assemble died. Connections open with a 10 s
  timeout (`NUNCHI_SQLITE_TIMEOUT`) and `journal_mode=WAL`
  (`NUNCHI_SQLITE_JOURNAL=delete` opts a node out and reverts an already-WAL
  DB; unverified on Termux/FUSE storage); `snapshot`/`assemble` bound the TTL
  sweep (`NUNCHI_SQLITE_SWEEP_TIMEOUT_MS`, 1000) and continue read-only on
  contention; ingest commits per item. `snapshot.md` and
  `backend-health.json` are written tmp + fsync + `os.replace` (health under
  a `flock` sidecar; both now 0600). `observed LIKE 'session:%'` could not
  use an index; a range predicate plus the new
  `idx_observed(observed, valid_to)` gives `MULTI-INDEX OR` instead of
  `SCAN peer_facts`; each ingest scope is loaded and tokenised once
  (`_OpenPool`) and the transcript is hashed and read in one pass. Outputs
  and rows identical to the old module on a multi-session fixture. nunchi
  157 → 172 PASS.
- **doctor: every subprocess is bounded by a timeout; `--fix --apply` writes
  settings.json and hooks atomically (#1481).** `harness_version` (the
  `ccc-version.sh` and `git describe` probes) and the six `tar` backup /
  validate / restore steps ran with no `timeout=`, so a wedged git (stale
  index lock, credential helper waiting on a tty) or a tar on a stalled mount
  hung the whole diagnosis — under cron and self-update's `check.sh`, where
  nothing would ever kill it. Probes now get 30s, archive steps 120s
  (`CCC_DOCTOR_SUBPROCESS_TIMEOUT` overrides both); a timeout is a stderr
  diagnostic plus `unknown (timed out)` / a failed-closed backup, never a
  hang. The `date` subprocess behind backup names is replaced by
  `datetime.now()` (same local-time format). settings.json and reinstalled
  hooks are written through a same-directory temp file + rename, keeping the
  live file's mode (settings) or the repo source's mode (hooks), so a reader
  or a firing hook never sees a truncated file. `ccc-doctor.test.sh` +9
  (hung git/tar shims, timeout clamp, temp-residue and mode checks).
- **tunnel-audit: ufw is read through `sudo -n` when the probe runs as a
  non-root user (#1434).** The fleet ssh lands on gongmyoung's harness user,
  so the first post-#1432 fleet run reported `ufw unavailable` on the one node
  whose baseline rests on ufw ([TNL-10]). When `ufw status` needs root and
  `sudo` exists, the collector retries once with `sudo -n` (non-interactive;
  a refusal keeps `unavailable`) and tags `cmd_status` with `via=sudo`.
- **shell: proxy userinfo redacted in the start banner; flock fallback for
  refresh-memory / pending-drain (#1480 items 1, 3).** `start.sh` echoed the
  raw `PROXY_URL` (`http://user:pass@host`) and in daemon mode that line lands
  in supervisor.log/restart.log; the banner now goes through
  `redact_url_userinfo` (`http://<redacted>@host:port`), the exported
  `*_proxy` vars are unchanged. Both hooks assumed util-linux `flock`: on
  nodes without it (Termux) `refresh-memory.sh` exited before its body on
  every run (permanent cache staleness) and `pending-drain.sh` read the
  probe's exit 127 as "held" for every lock file, tripping the inflight cap
  on every SessionStart. refresh-memory falls back to an atomic `mkdir` lock
  (released on exit, reclaimed after 30 min when a dead holder left it);
  pending-drain skips the probe and does not count unprobed locks. Both log
  the fallback once; `CCC_FLOCK_CLI` overrides the binary (install-nunchi
  style).
- **bridge: spawned asyncio tasks keep a reference; session locks are pruned
  on forget (#1479, #1486).** Three `asyncio.create_task` calls held no
  reference (crush `_spawn_permission`, webhook-nudge `_accept_loop`,
  project-chat durable-completion delivery), so a GC'd task could drop a
  permission reply and stall a crush turn for good; each class now keeps a
  task set with discard-on-done and `close()` cancels what is outstanding.
  `ClaudeRuntime._session_locks` gained one UUID per `/new` and was never
  popped; `_forget_session` drops the lock unless it is held or another live
  session shares the id. A failed `permission_reply` logs a warning instead of
  `pass`. `bridge/tests/test_task_refs.py` +10; details in
  `bridge/CHANGELOG.md`.
- **validate-harness: subdirectory hooks enter the referenced-hook checks
  (#1476, #1485).** Checks 6/6a extracted hook paths with a character class
  that excluded `/`, so `distill/pending-drain.sh` (SessionStart) and
  `skill-review/curator-bump.sh` were silently skipped — and the `basename`
  flattening would have mis-compared them anyway. The class now accepts `/`
  (a `..` segment is reported as an error) and both loops compare the path
  relative to the hook root, exactly what `ccc_hook_tree_files` emits.
- **erasure recovery preserved; signed intake receipts retried (#1475).**
  Lifecycle plans could omit cache/prune/user targets or repeat a default
  path, and same-second erasure runs could overwrite an earlier recovery
  copy: explicit inventory actions are honored within audience boundaries,
  repeated primary paths are removed and conflicting actions rejected, per-run
  backups are allocated under a shared lock, and a prepared recovery manifest
  is persisted before deletion. A failed intake-receipt POST used to consume
  the review permanently; delivery state is now persisted separately from
  verdict consumption, older missing receipts are recovered, existing comments
  are checked before a retry, and the retry window is bounded without
  repeating revision dispatches. 19 new regression tests.
- **nunchi: stale karellen→yukson persona alias dropped (#1472, #1473).**
  Karellen became a separate external friend node on 2026-07-14, but the
  B3-era `NODE_ALIASES` entry still normalized `"카렐렌"`/`"karellen"` to the
  yukson slug and could mis-tag its facts. Observed facts keep the karellen
  text as-is (regression case added); as a side effect the node leaves the
  #1447 wiki-promote roster automatically. nunchi 157 PASS.
- **skills-intake revise handler mirrors the review handler's agent defaults
  (#1469).** The revise handler required `REVIEW_AGENT_BIN` strictly while
  the review handler defaults to the node's `claude` CLI
  (`-p --disallowed-tools *`), so an unconfigured node could review but not
  revise; revise capability now tracks review capability everywhere.
- **skill-promotion: broker routing gate binds ledger rows to the owning
  broker (#1459).** A ledger row that claimed broker `t2` while the task
  lived on the primary broker (pr104, 2026-09-03) polled the wrong broker
  forever until an operator hand-edited it. `_broker_task_gated()` requires
  the row's `broker_id` to match the task's `brokerOfRecord`, probes every
  other configured broker once on a miss or contradiction
  (`claimed` / `corrected:<name>` / `mismatch` / `missing`), a contradicted
  row is consumed once as a visible `broker-mismatch` status + PR warning
  instead of a silent drop, and dispatch reads the created task back and
  refuses to append a row that points at the wrong broker. Promotion suite
  74/0.

### Added
- **CI: weekly lock-pair regeneration workflow; Dependabot pip version PRs
  disabled (#1483, #1496).** `.github/requirements/bridge-ci.txt` and
  `bridge/requirements.lock.txt` are one hash-lock pair that
  `scripts/ccc-deps-lock.sh` derives from `bridge/pyproject.toml`; Dependabot
  cannot run that derivation and its groups do not span directories, so every
  Dependabot pip PR (#1453–#1457, #1495) moved a pin in one lock only and
  failed `test_runtime_deps_lock` / `python-lint` / `wheel-smoke`. New
  `deps-lock.yml` (Mondays 04:17 UTC + `workflow_dispatch` with an optional
  `upgrade` package list) runs `scripts/ccc-deps-lock-pr.sh`: regenerate,
  commit the lock set on `deps/lock-pair-<YYYYMMDD>`, open-or-update the PR
  with a per-package pin table, close older `deps/lock-pair-*` PRs as
  superseded, then `gh workflow run ci.yml` / `codeql.yml` on the branch —
  `workflow_dispatch` runs triggered with `GITHUB_TOKEN` do create check runs
  under the same job names, so every `.github/required-checks.json` context
  still gates the bot PR with no PAT or App. `ci.yml` gains
  `workflow_dispatch:`; `ccc-deps-lock.sh` gains `--upgrade` and re-pins
  `bridge/requirements.txt` to the regenerated runtime lock;
  `dependabot.yml` pip `open-pull-requests-limit: 0` (security updates keep
  their config; `github-actions` unchanged). Requires "Allow GitHub Actions
  to create and approve pull requests" in the repository settings.
  `ccc-deps-lock-pr.test.sh` 43/0; new section in `docs/ci-governance.md`.
- **skill-promotion: signed intake receipt projected on the PR at verdict
  consumption (#1470, #1471).** The skills-intake review chain never emitted
  the signed receipt that fleet-skills `policies/REVIEW.md` binds promotion
  to, so the `a2a/receipts` commit status sat at failure on every open intake
  PR. The review task result already carries full provenance (worker EdDSA
  signature + broker countersignature); `_build_intake_receipt()` assembles
  `task_id` / `head_sha` / lane / reviewer / author bindings plus the verbatim
  signed result, and `_process_verdicts()` posts it as a ```json fence
  (deduped by `receipt:<task_id>`) before the verdict comment. Verification
  stays solely in the `a2a-receipts` workflow; results without provenance keep
  the awaiting state. Promotion suite 75/0.
- **memory: c-batch inventory classification — routine state/bot artifacts
  (#1468 slice 1, #1474).** `schemas/memory-artifact-inventory.v1.json`
  25→41: runtime locks and logs (pattern), installer records, the memory
  lane, distill/self-update/watchdog/detached-job state, the hooks audit
  (append-only), skill-autosave state + promotion queue, bot runtime state,
  and `.env` / `memory-audience.key` (retain on every request — rotated
  through the credential manager, never erased). The apply boundary's blocker
  list is left with only the owner-policy groups. Read-only classification;
  nothing is deleted. Planner suite 25 PASS.
- **memory: human-review wiki queue classified in the inventory (#873,
  #1467).** `wiki-candidates.md` (shared by distill `wiki-queue.sh` and the
  #1447 batch) and its `.seen` ledger were unclassified and blocked apply on
  every node: `distill.wiki_candidates_queue` (outbox; decommission =
  external-handoff, drain-first) and `distill.wiki_candidates_seen` (delete,
  TTL window). `.bak-*` copies stay deliberate blockers for the owner.
- **skills-intake revise handler — the R2 auto-revision lane gets an
  executor (#1460, #1466).** The dispatcher could send `skills_intake_revise`
  tasks but no node ran them: the intent fell through to the generic handler
  and was acked as success, which the collector consumed as `revise-invalid`
  — a dispatch-only no-op since the lane shipped. New
  `scripts/skills-intake-revise-handler.sh` validates the packet, runs the
  node's tool-blocked agent (`REVIEW_AGENT_BIN` / `REVIEW_AGENT_ARGS`, packet
  content is untrusted data) and binds the result node-side (`revised` needs
  a change summary + bounded skillFiles; `drop_recommendation` needs a
  reason; a contradicted skillName/sha is a handler failure, never a
  revision). The dispatcher routes `skills-intake-revise` to it, a node
  without the handler fails loudly (`revise-unsupported`) instead of acking,
  and `install-a2a-review-handler.sh` ships it. Review-handler suite 33/0,
  promotion 74/0. Nodes execute revisions only after the installer is re-run.
- **memory: erasure handoff manifest writer — #873 step 5 (#1465).**
  `scripts/ccc-erasure-handoff.py` writes a versioned, body-free
  `erasure-handoff-<request>-<stamp>.json` + `.md` twin (0600) under the state
  dir: external owners, operator decision rows, Wiki disposition proposals
  (annotate by default), drain-first outbox depths, `nunchi-p3-8` promotion
  markers, and an unsigned owner-ACK row — a REQUEST, never an action; the
  node touches no Wiki/operator material. Schema
  `schemas/erasure-handoff-manifest.v1.schema.json`; planner `scan` gains
  `outbox_depths`, rendered by `ccc-security-audit.sh`;
  `docs/erasure-closeout.md` documents the closeout order. 16 new cases.
- **memory: approval-gated erasure apply boundary — #873 step 4 (#1464).**
  `scripts/ccc-erasure-apply.py` (separate from the planner, whose
  MUTATES-NOTHING contract stays structural) mutates only when four
  fail-closed gates hold: the plan digest matches `--plan-digest` AND a live
  re-plan in the same process; zero blockers; owner-only target + parent path
  checks (symlinks refused); every pre-image copied with sha256 into an
  owner-only backup dir before the first delete. v1 executes only file
  targets whose action is exactly `delete`; other actions are reported as
  skipped. Default is plan-only; `ERASURE_APPLY=1` arms it (per-node fresh
  approval, #1270 precedent) and a body-free `manifest.json` records the
  result. The inventory gains `extra_paths` and `kind=pattern` (16→22
  artifacts). 23 new cases; planner +6.
- **memory: wiki-promote ledgers registered in the artifact inventory
  (#1447, #873, #1463).** `nunchi.wiki_promote_seen` (operational;
  erasure/decommission = delete) and `nunchi.wiki_promote_audit` (append-only;
  pseudonymize / retain) join `schemas/memory-artifact-inventory.v1.json`
  (16→18) — the inventory delta the #1461 landing had left out — so planner
  `scan` classifies both files on nodes running the batch.
- **nunchi wiki-promote: weekly fleet-fact → wiki-candidates batch (#1447,
  #1264 P3-8).** Fleet-entity facts that live only in a node-local nunchi
  store have no reason to stay local (the Wiki is the single source of
  truth, FW-05), but automatic Wiki writes stay forbidden — so the batch
  feeds eligible facts into the EXISTING human-gated path
  (distill → wiki candidate → wiki-record review) and never touches the
  Wiki itself. Owner-approved design (2026-09-03): shared scope ONLY
  (scoped nodes open the canonical `shared` child; private-* is never
  opened — physical separation, not a filter; unscoped nodes rely on the
  fleet-roster gate); mechanical eligibility (roster slug ∪ approved
  services, kind ∈ {fact, decision, procedure} + G5 because, mutability
  static with stored/derived agreement, P1-3 session/transcript
  source_refs, open+unreviewed+unsuperseded); fail-closed body screen
  (local paths, token shapes, key material — excluded, never rewritten);
  3-layer dedup (in-queue markers → cheap wiki-cache substring → human
  review); cap 5/run oldest-first with queue backpressure (pending > 20
  skips the run); permanent `wiki-promoted.seen` idempotence ledger; the
  nunchi store is opened sqlite READ-ONLY; output is the wiki-queue.sh
  entry schema verbatim appended to the SAME wiki-candidates queue with a
  `nunchi-p3-8 fact#ID` traceability marker; audit/report are body-free.
  Dry-run is the default; `install-nunchi.sh --wiki-promote` adds the
  Mon 06:40 cron and `--wiki-promote-apply` materializes
  `NUNCHI_WIKI_PROMOTE_APPLY=1` on it (approval must survive replays, the
  #1264 lesson). `claude/hooks/nunchi/wiki-promote.py` +
  `wiki-promote.test.sh` (54 assertions) + installer tests. Fleet rollout
  is a separate, pilot-first step (#1270/#1271 precedent).
- **tunnel-audit collects the host firewall (ufw) so a rule change re-surfaces
  an accepted public bind (#1431).** gongmyoung's Home Assistant /
  music-assistant / go2rtc listeners bind 0.0.0.0 but were accepted into the
  baseline (Wiki [TNL-10]) on the strength of `ufw` default-deny plus a
  LAN/tailnet allowlist — exposure that the listener scan alone cannot see
  move. `scripts/tunnel-audit.sh` now emits a `firewall.ufw` block (status
  active/inactive/missing/unavailable, default incoming policy, allow rules
  normalised with comments stripped, sha256 of the rule set) and
  `exposure.firewall_default_deny`; `tunnel-audit-fleet.sh` folds
  `ufw <status> default-in=<policy> rules=<hash8>` into the node signature, so
  a policy flip, a widened/removed rule, or ufw going inactive is NEW (exit 1,
  owner notified) while comment/order/spacing edits keep the hash. Missing or
  non-root ufw is a fact, not a failure. Rollout note: nodes whose baseline
  predates the block compare as NEW once — review that the diff is only the
  firewall line, then `--accept-baseline`. Env `CCC_TUNNEL_AUDIT_UFW_CMD`.
- **Sanctioned A2A task watcher template (`watch-task.sh`, #1389).** During
  nclex PR #459 an ad-hoc polling watcher waited on terminal statuses
  (`completed|cancelled|review_verdict_failed`) that are not broker
  TaskStatus values, logged `state=succeeded` 38 times, timed out after 40
  polls, and never wrote a result file — the finished task stayed invisible
  until the next session manually checked the broker. The nclex
  a2a-content-pipeline skill now ships `watch-task.sh`: terminal vocabulary
  pinned to the broker's real enum (`succeeded|failed|canceled`, per
  a2a-nexus `isTerminalTaskStatus`), first-poll status printed for vocabulary
  verification, unknown statuses trip-wire an `unknown_state` exit after 3
  consecutive sightings (fail-safe beats missing a success), and EVERY exit
  path (timeout, response failure, 4xx, interrupt) atomically writes the
  `--out` file with a `nclex-a2a-watch-result.v1` verdict — no result file
  means the watcher never finished. Edge secret travels via `--secret-file`
  into curl `--header @file` (never argv or output); lane ids are
  percent-encoded (they contain `:` and `,`); 404 and other 4xx fail fast
  instead of burning the poll budget. SKILL.md §2.3 now mandates the watcher
  and bans ad-hoc polling scripts. Tests: 26 hermetic cases against a local
  mock broker, including the #1389 regression (`completed` cannot hang the
  watch) and header/encoding assertions.

### Fixed
- **self-update: hand-pulled checkout no longer masks an undeployed install
  (#1422).** The tick decided "up-to-date" from `HEAD == origin/main` alone,
  so when another agent `git pull`ed the managed checkout without running
  `setup.sh`, five nodes kept stale `~/.claude/hooks` (the #1419 nunchi feed
  fix never reached them) while every tick reported up-to-date.
  `ccc-self-update.sh` now records the SHA that `setup.sh` last deployed in
  `~/.claude/state/self-update.installed-sha` (written right after setup
  succeeds, before restarts); an up-to-date tick whose marker lags HEAD logs
  `install-drift installed=<sha> checkout=<sha>` and takes the normal redeploy
  path (setup + allowlisted restarts + notification, with the installed SHA as
  the "from" side). A missing marker adopts HEAD silently on the first tick —
  doctor's per-file `drifted` rows already cover that one-off — so the change
  does not trigger a fleet-wide redeploy. Tests: marker adoption, hand-pulled
  checkout redeploys and logs install-drift, next tick up-to-date again.
- **nunchi ingest tick is robust on Termux and scoped lanes (#1419 follow-up).**
  `piri-feed.sh` resolves the Piri launcher like ccc-doctor does (env →
  `hooks/ccc-piri` → PATH) instead of failing on Termux nodes with no unit,
  and writes a `skipped: cli-not-runnable` liveness tick when nothing is
  runnable so the lane never silently ages out. ccc-doctor now ages the newest
  scoped `<audience-root>/*/nunchi/ingest.status.json` for audience-scoped
  lanes instead of a claude-era top-level leftover (nosuk 2026-09-02: scoped
  tick 5 min old, top-level 10 h → false `ingest-tick-stale`).

### Fixed
- **self-update / setup.sh: checkout owner guard (#1426).** gongmyoung is
  a dual-domain host (root ssh, runtime user `gongmyoung` owns
  `/opt/ccc-node`); a root-context `ccc-self-update.sh run` on 2026-09-02
  fast-forwarded the checkout as root (27 root-owned files under `.git`),
  deployed hooks into `/root/.claude`, and left the runtime user's harness at
  the pre-#1423 version while reporting ok. Both entry points now abort
  fail-closed when the checkout's `.git` owner uid differs from the running
  uid — self-update as a terminal `abort reason=owner-mismatch owner=<uid>
  euid=<uid>` (exit 4, notified like no-repo/wrong-branch), setup.sh with
  exit 2 before touching the target. Opt out for a deliberately shared
  checkout with `CCC_SELF_UPDATE_ALLOW_OWNER_MISMATCH=1` /
  `CCC_SETUP_ALLOW_OWNER_MISMATCH=1`. Tests: self-update `stat` stub
  (foreign owner aborts, no pull/setup, logs uids, notifies; override
  proceeds); setup.sh tmp-scoped `CCC_SETUP_TEST_REPO_OWNER_UID` seam
  (aborts with nothing installed; override dry-run proceeds).
- **doctor: t2-starvation-observe cron registered; registry guard test.**
  `install-t2-starvation-observe-cron.sh` (#1421) landed without a
  `CRON_MARKER_INSTALLERS` / `CRON_AUX_MARKERS` entry, so the seoseo hub's
  correctly-installed block surfaced as `경고 cron unmanaged markers` on the
  2026-09-02 evening sweep — the same omission cost-ledger had before #1398.
  The lane is now registered (`cron gen t2-starvation-observe`, opt-in), and
  a new `scripts/ccc_doctor_marker_registry_test.py` (wired into
  validate-harness) fails at PR time when any `scripts/install-*-cron.sh`
  renders a `MARKER=` / `BLOCK_BEGIN=` / `BLOCK_END=` the doctor does not know.
- **tunnel-audit: funnel false positive and multi-line ExecStart (#1366).**
  `tailscale funnel status` echoes the whole serve config with "(tailnet
  only)" tags, so any serve-only node (seoseo, dungae on the 2026-09-02 first
  fleet run) was reported as funnel-exposed; funnel is now only the entries
  tagged "(Funnel on)". Reverse tunnels written with backslash-continued
  `ExecStart=` lines were read from the first line only and classified
  `other`; continuation lines are joined, so `-R` units classify as
  ssh-reverse.
- **nunchi piri/codex feeds now write the ingest liveness tick.** Only
  `ingest-cron.sh` (claude lane) wrote `ingest.status.json`; ccc-doctor judges
  the ingest lane by that file's age, so a node re-aligned from the claude feed
  to piri/codex kept the claude-era file and was flagged
  `ingest-tick-stale` after 360 min although the feed ran every 10 min
  (2026-09-02: 5/12 nodes right after the provider re-alignment). Both feeds
  now leave the same `ccc.nunchi.ingest.v1` record (plus `feed`) at the end of
  every run.

### Added
- **Periodic fleet tunnel audit (ccc-node#1366, final slice).**
  `scripts/tunnel-audit-fleet.sh` runs the per-node `tunnel-audit.sh`
  collector over ssh on every fleet node, keeps each node's latest JSON and an
  operator-ACCEPTED baseline under `state/tunnel-audit/`, and reports per node
  `OK | NEW <items> | GONE <items> | UNBASELINED | UNREACHABLE | NOSCRIPT`.
  New exposure (tunnel unit, cron tunnel line, non-loopback listener, funnel
  on, residue) or an unreachable node exits 1 so an agent-cron on-failure
  notification reaches the owner; `--accept-baseline[=nodes]` freezes what the
  Wiki registry ([DOC-3283]) has reviewed. `scripts/install-tunnel-audit-cron.sh`
  installs the weekly hub-node cron (`20 6 * * 1`, opt-in, same BEGIN/END +
  gen-stamp shape as the sibling installers); ccc-doctor knows the lane.
### Changed
- **Wrong-branch recovery no longer requires the stray branch to be pushed
  (#1397 C).** `ccc-self-update.sh` recovers a clean-tree stray branch whether
  or not origin has it: switching back to the update branch never deletes the
  branch ref, and the stray HEAD is additionally pinned under
  `refs/ccc-stray/<branch>/<utc-ts>` first, so even a later `branch -D`
  cannot orphan the work. The notice says which shape was handled
  (`kind=pushed|unpushed`) and where unpushed commits live. A dirty tree still
  fails closed. gongmyoung 2026-09-01 (4 stalled ticks on an unpushed branch)
  would have self-healed.
- **The managed-checkout guard now also refuses commits on a stray branch
  (#1397 A).** setup.sh installs the same guard as `pre-commit` next to
  `post-checkout`: committing in the managed checkout while off the update
  branch exits 1 with the worktree escape hatch printed.
  `CCC_MANAGED_CHECKOUT_GUARD=warn` keeps it advisory, `=0` silences both
  hooks. Foreign hooks are still never clobbered.

### Fixed
- **setup.sh keeps node-local `settings.json` env keys across a re-render
  (#1402).** settings.json is recomposed from repo templates on every setup /
  self-update tick; only `model` was carved out (#1235). The 2026-09-01
  Honcho retirement flag (`CCC_HONCHO_MEMORY_ENABLED=0`, 12 nodes) vanished
  on the next tick. Env keys the template does not declare are now captured
  before the merge and re-applied after it; template-declared keys stay
  repo-owned (a node override of one is still dropped, by design).
- **skill autoinstall no longer misreads long drafts as headingless
  (#1399).** `gate_lint` checked for a heading with `awk … | grep -q`; under
  `set -o pipefail` grep exits on the first heading, awk dies of EPIPE writing
  the rest, and the pipeline's failure became `lint no-headings` — measured
  6/20 at ~100 KB and 20/20 at ~1 MB of body on mawk 1.3.4, which is why the
  500/501-line size-gate fixtures flaked on CI and never locally. The check is
  now awk-only. A deterministic 1 MB regression pins it (size gate verdict,
  not a false lint), and the size-gate assertions dump tail-safe diagnostics
  when they fail.

### Fixed
- **setup.sh registers the self-update agent-cron task only where the
  scheduler timer exists (#1403).** The #909 registration ran on every node,
  leaving a permanently `unknown` task on the eight nodes without
  `ccc-agent-cron.timer` and re-creating it after each operator cleanup (the
  2026-09-02 sweep removed it on 8 nodes; the next self-update put it back on
  all of them). The task is now registered only when the timer is enabled in
  the system scope or the runtime user's `--user` manager; otherwise setup
  says so and the crontab lane keeps covering self-update.
  `CCC_SELF_UPDATE_REGISTER_CRON=force` bypasses the gate.
- **SessionStart no longer lists superseded external waits as dropped
  promises (#1408).** A wait whose head moved is superseded by the newer
  registration for the same PR; its own notification fired with
  `resumed=false`, so `pending_promises` rendered it under "알림은 갔으나
  이어가지 못한 약속" forever (six permanent rows on 2026-09-02 for PRs that
  were already merged). `state=superseded` records and any non-monitoring
  record shadowed by a newer record for the same PR are now excluded; a
  dropped promise with no newer wait still surfaces.

### Fixed
- **ccc-doctor no longer reports the Piri CLI missing on Termux.** The
  distill-extractor probe resolved `CCC_PIRI_CLI_PATH` from the environment or
  the bridge's systemd unit only; Termux has no unit, so the 2026-09-02 sweep
  flagged gongyung and daegyo `수동필요 executable=missing` although their
  bridges run with the harness launcher `hooks/ccc-piri`. Doctor now falls back
  to that launcher when it exists (and still reports missing when it does not).

### Added
- **`scripts/tunnel-audit.sh`** (ccc-node#1366): read-only, node-local
  inventory of the exposure surface — tunnel-class systemd units (cloudflared,
  `ssh -R`/`-L`, ngrok/frp/bore) with token arguments masked, crontab/cron.d
  tunnel lines, non-loopback listeners tagged public/tailnet/other, tailscale
  serve/funnel state (a crashing CLI is reported as `crashed`, not parsed), and
  `*.removed-*` residue. JSON by default, `--markdown` for a summary. Missing
  tools on Termux are facts in the `tools` block, never a failure. This is the
  per-node collector the fleet registry ([DOC-3283]) comparison runs on; it
  installs no cron and mutates nothing.
### Changed
- **Autonomous usage budget defaults to 2,000,000 tokens per provider per
  day.** `CCC_USAGE_BUDGET_TOKENS_{CLAUDE,CODEX,PIRI}` defaulted to `0`
  (budget off), which provider-neutral distill treats as fail-closed — the
  2026-09-02 fleet sweep showed `distill extractor … autonomous spend
  fail-closed` on 10/12 nodes, and a per-node env override does not survive a
  harness re-render (#1402). The bridge setting and ccc-doctor now share one
  default (`USAGE_BUDGET_TOKENS_DEFAULT`, pinned equal by a test); `0` still
  disables the budget explicitly. Interactive turns are unaffected.
- **Honcho is off by default (fleet retirement 2026-09-01, TM-2029 phase 3).**
  `CCC_HONCHO_MEMORY_ENABLED` now defaults to `0` in the bridge settings and in
  every hook that consulted it (`load-memory`, `refresh-memory`, `distill`,
  `distill/queue-drain`, `distill/honcho-push`, `ccc-memory-check`). The
  retirement had been applied as a per-node `settings.json` env flag, which the
  next harness re-render dropped on all 12 nodes (#1402), so every session and
  refresh cron went back to probing the stopped endpoint and doctor reported
  `honcho=stale` fleet-wide. `CCC_HONCHO_MEMORY_ENABLED=1` opts a node back in.

### Fixed
- **ccc-doctor documents the five residual hand-installed cron lanes.** After
  #1398 the 2026-09-02 sweep still flagged `skill-promotion-collect`,
  `skill-promotion-drop-report` (seoseo hub), `gate-sim`, `kimi-mail-monitor`
  (daegyo) and `wiki-log-rotation-reminder` (yukson) as unknown unmanaged
  markers. They are known lanes with no installer by design, so they join
  `CRON_KNOWN_UNMANAGED_MARKERS` (정상 with labels) and docs/doctor.md now
  carries the table of documented markers. Unknown markers stay 경고.
- **nunchi bench test no longer races the second boundary (#1399).**
  `bench.test.sh` seeded backend-health rows with `ts=now` and only then
  launched `bench.sh`, which took its own `date -u` as the window start — on a
  slow CI runner the seeded rows fell one second before the window and the
  healthy/degraded cross-check counted 0 of 6 attempts (ccc-node#1398 attempt
  2). `bench.sh` now honours `NUNCHI_BENCH_START_UTC`; the test pins it before
  seeding and adds a pair of assertions that prove the pin is respected
  (RED when the override is removed).
- **ccc-doctor stops flagging every node's cost-ledger cron as unmanaged
  (#1079).** `install-cost-ledger-cron.sh` has rendered stamped
  `# ccc-node:cost-ledger` lines since #1205, but the lane was never listed in
  `CRON_MARKER_INSTALLERS`, so the 2026-09-02 fleet sweep reported the
  correctly-installed entry as an unknown hand-installed marker on 12/12
  nodes. It now gets its own `cron gen cost-ledger` row (gen-stamp drift
  detection included); its BEGIN/END guards join `CRON_AUX_MARKERS`. The
  cost-ledger gen inputs are deliberately unchanged so no fleet entry
  re-stamps.

### Added
- **`install-fleet-skills-sync-cron.sh`** owns the daily fleet-skills sync
  entry that every node carried as a hand-written, unstamped
  `# ccc-node:fleet-skills-sync` line. Same shape as the sibling cron
  installers (dry-run default, BEGIN/END block, gen stamp over script + shared
  cron lib, install record, `--remove`); the legacy bare line is migrated into
  the block on first `--apply`. The rendered body resolves the exact
  fleet-skills HEAD at fire time and skips the apply when offline instead of
  passing an empty `--ref`. ccc-doctor lists the lane, so the current bare
  lines surface as `unstamped` with the installer as the action.
- **Rotation tools close the #2024 ledger/broker gap.**
  `a2a-rescreen-rotation.py` probe/plan/manifests now cover the
  `CCC_SKILL_PROMOTION_REMOTE_BROKERS` registry end to end (SSH-only secret
  handling, broker-tagged workers, per-assignment broker dispatch) and both
  rotation tools append `a2a-dispatch` ledger rows with the `broker` field on
  dispatch — the nightly collect can finally consume rescreen verdicts that
  land on either broker. Also fixes a latent `hook._utcnow` AttributeError in
  the manifests path (hook exposes `_utc_now`).

### Changed
- **Fleet web search default is Firecrawl Search.** Curated `searxng-firecrawl`
  mode now allows `mcp__firecrawl__firecrawl_search` as the general search tool
  and keeps SearXNG search as an explicit fallback (Korean/Naver, Tailnet
  privacy, or Firecrawl failure). Firecrawl scrape and Developer Index are
  unchanged. Piri `web_search.py` defaults to Firecrawl and requires
  `--provider searxng` for the Tailnet engine. No silent provider switch.

### Added
- **Piri skill-candidate provider (#667 extension).** The skill-autosave
  pipeline now covers Piri nodes end to end: `provider.sh` resolves an
  explicit-only `piri` provider (install target
  `~/.piri/agent/skills`), `ownership.py` tracks piri provenance, the
  collector worker accepts `provider="piri"` journal jobs, and a new
  `RuntimeCliSkillCandidateBackend` drives the ephemeral Claude/Piri CLI
  isolation with the skill-candidate contract. Piri nodes compose the
  collector by default (`CCC_PIRI_SKILL_COLLECTOR=false` opts out); the
  shared non-Claude compatibility screen applies to piri installs.

### Changed
- **Legacy AUTO.md boundary in the batch publisher (#1301).** Existing Wiki
  blocks from before status/pipeline metadata are preserved by stable key
  instead of blocking later appends. Cumulative node sources remain strict by
  default; the explicit `--skip-legacy-metadata` mode excludes and body-free
  counts only those pre-pipeline blocks, while malformed keys, duplicates,
  attribution errors, conflict markers, and secret-shaped content still fail.
- **Single-batch 11-node auto-distill Wiki publication (#1298).** A designated
  collector can now account for the exact TM-2380 roster with explicit
  local/SSH/zero-candidate declarations, preview body-free counts, and merge
  unseen stable keys into one Wiki worktree before optionally invoking one
  `wiki-agent pr`. It fails closed on missing roster members, output/read
  failures, wrong node attribution, duplicate keys, conflict markers, and
  secret-shaped content; existing Wiki blocks win by key so human verdicts are
  preserved and reruns are idempotent. Apply/submit are explicit opt-ins and
  the existing AUTO.md red gate still requires a human merge. The collector is
  source-only tooling and does not change or install the receipt-bound
  extractor.
- **auto-distill codex-lane support (#1295).** Codex-primary nodes can now
  join the TM-2380 canary: `iter_messages` recognizes the Codex CLI rollout
  schema (`response_item`/`message` payloads, `input_text`/`output_text`),
  filtering the `[`/`#`/`<`-prefixed system/tool-context user turns that
  dominate real rollouts (live sample: 166 user turns -> 86, digest 625KB ->
  261KB while preserving every owner utterance). Digests gained a
  `MAX_DIGEST_BYTES` (400KB) head-trim so an oversized session can no longer
  blow up the prompt. `model_command` adds an engine=codex resolver
  (`CCC_AUTO_DISTILL_PROVIDER=codex`, fail-closed — never falls back to
  Piri/Claude) that isolates extraction calls by redirecting `CODEX_HOME` to
  a scratch home with symlinked auth/config: the extractor's own rollouts
  never touch `~/.codex/sessions` (live-proven on seoseo: 140 -> 140 real
  sessions across a successful run, extractor sessions only under the
  scratch tree; an earlier argv-only wiring that dropped the override and
  leaked 20 sessions was caught by exactly this measurement and is
  quarantined). Reading the operator's codex sessions stays opt-in via
  `CCC_AUTO_DISTILL_CODEX=1` **and** is only allowed when the resolved
  engine is codex — the blanket FORBIDDEN check remains for every other
  node. Receipt re-minted from a genuine re-evaluation (TM-2407: recheck
  7/12 suspect 0; TP 13 FP 1 FN 10 TN 23; collateral 0); test_receipt id
  pin TM-2406 -> TM-2407. Known follow-up: the codex engine reports no
  usage telemetry yet (cost metering shows 0).
- **Fleet-wide performance pass — hooks, bridge idle/turn paths, distill
  queue, agent-cron, periodic scripts.** One optimization train from a
  full-repo efficiency review:
  - *Hooks*: statusline renders drop from ~74ms to <15ms warm (usage
    collector detached; the git TTL cache is a one-line TSV read by the bash
    builtin with an explicit hit flag, so detached-HEAD/non-repo results
    cache too; covered by the new `statusline.test.sh`). SessionStart sheds
    ~0.5s of interpreter starts: scan-injection gained an in-process byte
    cap so every scan+limit pipeline is one Python process, empty blocks
    skip both, the skills index is one awk pass (the old per-file loop ran
    twice whenever descriptions overflowed), and `memory_render.py` imports
    lazily. The wiki prefetch finally honors its declared TTL via a
    #781-style freshness gate on a stable prompt-free key
    (`CCC_WIKI_FORCE_REFRESH` bypasses). audit/notify derive their fields in
    one jq pass; the lifecycle logs rotate at `CCC_LIFECYCLE_LOG_MAX_BYTES`
    (default 1MiB) and the dedup scan is tail-bounded instead of grepping
    unbounded history on every Stop.
  - *Bridge idle load*: the six distill pipeline loops share one journal
    sweep per poll cluster (was eleven full journal reads per 300s tick)
    and fully-terminal jobs are finally pruned
    (`distill_job_retention_seconds`, default 14 days) instead of growing
    the journal forever. The external-wait monitor's idle tick is one
    `os.stat` instead of two full read+parse passes every 5s. `health.json`
    stops rewriting every tick when idle (30s steady-state throttle, well
    under every consumer's ≥90s staleness window). Dead-session recovery
    skips re-parsing transcripts whose file identity is unchanged since a
    fully handled scan.
  - *Bridge turn path*: SessionStore commits validate only the touched
    entry, reuse the last written payload as the previous-good backup
    (no per-commit re-read+re-parse), roll back one key instead of
    deep-copying every session, and run the fsync'd writes off the event
    loop; TaskLedger and the external-wait registry reuse last-payload
    backups too; secure_fs caches a leaf fingerprint (60s TTL) so repeat
    atomic writes cost one lstat instead of a full ancestor walk; Codex
    per-token-event usage recording coalesces to the turn boundary
    (identical telescoped delta, one durable meter write per turn).
  - *Distill pending queue*: a newer enqueue supersedes stale same-session
    jobs (ends the PreCompact+SessionEnd double extraction), and a job
    whose transcript changed dead-letters loudly at run time instead of
    being retained claimable forever at the head of the drain order; the
    recorded transcript byte count settles the grown-transcript case with
    one stat instead of re-hashing.
  - *agent-cron*: `next_occurrence`/`iter_occurrences` field-jump instead
    of minute-walking — sparse `0 0 1 1 *` drops from ~460ms to ~5µs (UTC)
    / ~3ms (zone-aware), with every DST hop verified and falling back to
    minute stepping; the scheduler reuses the already-computed plan row per
    executed task instead of replanning all tasks; `boot_id()` is cached.
  - *Periodic scripts*: memory-consolidate buckets similarity pairs by
    logical key (O(n²) → O(Σn_k²) inside the sink lock); ccc-memory-check
    runs one jq per JSON blob and one pass over the writeback queue (was
    ~120 spawns); validate-harness batches shellcheck/py_compile with a
    per-file fallback for attribution, and its statusline checks track the
    new cache format with a bounded wait for the detached collector.
  - *skill-review*: curator/ownership read the ledger once per command and
    load control.json once per run instead of per skill; classifications
    computed by a run are reused by its backup snapshot. The SKILL.md
    TOCTOU double-read is deliberately kept (contract-pinned).
  - The previously deferred incremental-scan work for
    `scripts/auto-distill/` now lands **with a fresh exact-source
    evaluation receipt** (TM-2406): `iter_messages(since_line=)` skips
    already-watermarked lines before `json.loads`, the cheap
    watermark/mtime gate runs before `is_self_call` so unchanged
    sessions are never opened, per-run file stats replace repeated
    `getmtime` calls (and files vanishing mid-sort no longer kill the
    run), `section_body` reads each wiki file once per run (bounded
    FIFO cache), and the literal channel is one `grep -rInF -f` pass
    over a pattern file instead of tens-to-hundreds of per-token
    greps — per-item token selection, first-match-per-file, staging
    exclusion and excerpt formatting are unchanged (pinned by new
    tests). The receipt was minted from a genuine re-evaluation on the
    gwakga isolated harness (TM-2406: recheck 7/12 · suspect 0, TP 16 ·
    FP 1 · FN 7 · TN 23, collateral damage 0) and `test_receipt.py`'s
    pinned evaluation id moves TM-2398 → TM-2406 with it.

### Removed
- Dead files from the pre-fork/legacy era: `bridge/pre-kill.sh` (unreferenced;
  its `pkill` pattern ignored `--path` and would kill every bridge on a
  multi-bridge host if revived), `bridge/hooks/permission_gate.sh` (the last
  remnant of the removed temp-file-polling PreToolUse approval seam), and
  `schemas/codex-skill-candidate-v1.schema.json` (the v1→v2 upgrade adapter
  reads no schema file; nothing referenced it). The plugin manifest and
  marketplace descriptions no longer advertise the removed (TM-1306)
  fail-closed enforcement guard, and other doc drift is aligned: the
  `bridge/README.md` revert example's orphaned fragment (which unbalanced
  every fence after it), the fossil upstream "Chinese" bullets in
  `bridge/CLAUDE.md`, the dead `CCC_ALERT_MAX_DEAD_STREAMS` example entry,
  `docs/harness.md`'s `settings.local.template.json` filename, the 13 living
  docs missing from `docs/README.md`, the six directories missing from the
  root layout block, and a translation-lag banner on `bridge/README-zh.md`
  per the i18n policy.

### Fixed
- **Bounded auto-distill extraction retries (#1297).** Three consecutive
  failures on the same session snapshot now dead-letter it before the per-run
  CAP is applied, preventing a permanently failing newest session from
  starving healthy work. The last successful cursor is preserved; file growth
  grants a fresh retry budget, dry runs do not consume it, and body-free
  reasons plus held/new state are exposed in audit and run summaries. The
  exact source passed a genuine isolated evaluation (TM-2408: recheck 8/12,
  suspect 0; TP 13, FP 1, FN 10, TN 23; collateral damage 0).
- Review-sweep follow-up (LOW batch): bridge robustness — clean-repo
  statusline parity in the health renderer (crush label + timezone-naive
  `updated_at` no longer a TypeError), non-UTF-8 `.env` bytes and unknown
  `LOG_LEVEL` no longer kill startup, the Honcho sink worker gains the
  catch-all its local/wiki twins had, the push-notifier dedup map and the
  app-server request mirror are bounded, the process-timeout handler
  interrupts before closing, and redaction growth on a budget-full snapshot
  is clamped instead of terminally failing extraction. Dead code removed:
  the never-produced pending-question flow, `_maybe_resume`,
  `force_cleanup_stale_turns` (with the deactivate diagnostic's
  wall-vs-monotonic age fixed), `_is_priority_command`, the legacy
  `SkillCandidate` model, three never-read polling config fields, and the
  retired `Agent` tool-name display case.
- Review-sweep follow-up (scripts/hooks): past-year Korean dates parse
  instead of dying ambiguous (with impossible dates skipped), the memory
  probe accepts the writer's documented `degraded` state, distill's
  turn-window guard runs before use, transcript byte caps measure bytes
  (not characters), an agent-cron lock whose same-boot holder pid no longer
  exists is surfaced as `holderAlive: false` (the never-steal contract
  stands; the condition is now visible instead of silent),
  scoped Honcho refresh classifies rc=3 as no-content so the
  #781 TTL cache engages, curator backups load usage inside the mutation
  lock, valueless option values exit 2 instead of spinning nine scripts'
  parse loops, `start.sh`'s env parser keeps quoted values with inline
  comments intact, launchd `--install` fails loudly when both load APIs
  fail, the fleet bridge probe names its interpreter (#1160 class) and
  resolves the `~` fallback, the watchdog no longer leaks its lock fd into
  the daemon, skill-manifest hashing pins `LC_ALL=C`, the placeholder
  banner skips documentation examples, `web_search`/`web_fetch` flags beat
  their env defaults and a non-object SearXNG reply degrades gracefully,
  and the six documented `CCC_MEMORY_DISTILL_*` bounded-failure knobs are
  listed in `.env.example`.
- Test hermeticity: the zero-width scan case builds its fixture via python3
  (locale-independent), killpg assertions accept an unreaped zombie
  (containers without a PID-1 reaper), and the doctor boot-path suite stubs
  `has_systemd` — the four suites that false-failed on systemd-less or
  LANG-less machines now pass there while pinning the same contracts.
- Full-repo code-review sweep: group-chat `/revert` now resolves the
  conversation-scoped session instead of the sender's DM (it browsed and
  truncated the wrong transcript in groups); the stale-message drop no longer
  ages out inline-keyboard taps (a callback's `message.date` is the keyboard's
  post time, so every keyboard silently died after 20 minutes without
  `answer()`); `/memory_promote` accepts facts from every distill provider
  instead of hardcoding `codex` (claude/piri nodes could never promote); and
  crush is wired into the `/model`, `/resume`, and `/history` menus its
  declared `model_discovery`/`session_browsing` capabilities promise (every
  menu tap previously failed with a provider mismatch).
- Judge-batch's G3 recheck now mirrors the ingest rule's #1255 cross-session
  pool (same-kind `session:*` peers): a near-duplicate stored under a
  different session id no longer reads as "no live sibling", which was
  deterministically clearing exactly the review flags the write gate had
  raised for it.
- The agent-cron store schema's `notifyChatId` conditional now requires
  `notify` to be present before it applies: a task that simply omitted
  `notify` (schema default `none`) failed the whole store closed with
  "notifyChatId is required", disabling every CLI command over it.
- `install-cost-ledger-cron.sh` materializes `--weekly` in its install record
  (#1264 defect class): a gen-drift self-update replay used to rebuild the
  managed block with only the daily line, silently deleting the Monday
  rollup while verification passed on the daily line's fresh stamp.
- The statusline git TTL cache works on clean repos: the empty
  `${DIRTY_MARKER:+true}` `--argjson` made jq abort after the redirect had
  truncated the cache file, so every render re-ran `git status`. A
  validate-harness check now pins the clean-repo cache shape.
- `a2a-termux-native-worker.sh` argument parsing terminates: an unknown
  argument (or `--env-file` without a value) spun the dispatch loop forever,
  flooding the supervisor log; both now exit 2 with usage.
- auto-distill `metrics.py` no longer crashes with a TypeError when quarantine
  items exist but none are judged yet (the low-coverage warning compared a
  None loss rate), and its offline pipeline fallback tracks the deployed
  `PIPELINE = 6`.
- `tests/test_autoresearch_streaming.py` — the only test anchoring the
  `research/` evaluator contract — is now run by CI (it was wired into no job
  or script since it landed).
- Auto-distill deployment now fails closed without a repository-reviewed
  exact-source evaluation receipt (#1262). Preview/check/apply bind the target
  Pipeline, full source SHA-256, canonical-dedup evaluation surface, corpus
  metadata, time ordering, confusion matrix, improved address recheck, zero
  collateral damage, and non-all-keep result. Missing, malformed, stale, or
  failed receipts cannot mutate the target; the owner-only installed receipt
  joins the existing transactional backup/rollback boundary. Any source-byte
  change requires a fresh evaluation and receipt instead of trusting the
  Pipeline number alone.
- TM-2380 auto-distill is now repository-managed instead of a five-node
  hand-deployed script (#1257). Its model resolver recovers Piri configuration
  from the cron environment, the bridge systemd unit, `/opt/piri`, the Termux
  home path, or `PATH`; an identified Piri node fails closed instead of
  silently falling through to an unauthenticated Claude CLI. Auto-to-Claude
  selection is explicit in body-free console/audit evidence, quoted custom
  commands are parsed safely, and every extractor child carries the lifecycle
  INFLIGHT guards. A preview-first transactional installer backs up and rolls
  back changed source without modifying cron or services; hermetic provider,
  integration, and installer regressions pin the contract.
- Provider-neutral distill now applies the same bounded failure controls to
  Claude, Codex, and Piri (#1254): one shared `distill.disabled` off-switch,
  body-free auth/quota/rate-limit/model classification, owner-only
  provider+model cooldown state, durable exponential retry-after, per-job and
  per-sweep attempt caps, and a fail-closed finite autonomous budget gate.
  Bounded stderr is drained without retaining provider bodies, while doctor
  and `ccc-distill-check` expose only safe circuit and queue state.
- Distill no longer re-spawns extract on every SessionStart after a
  provider login/expiry/weekly-limit failure. `extract.sh` classifies the
  `claude -p` stdout, writes `distill-last-error.json`, and sets a node
  `distill.cooldown`. `pending-drain.sh` and SessionEnd skip extract while
  the cooldown is active. Failed jobs stay on disk with `retry_after` so
  generic failures also back off instead of remaining immediately claimable.
  #1248 stopped the SessionStart re-entry fork bomb; this stops the remaining
  auth/quota retry storm (sogyo/gwakga/yukson 2026-08-23).

### Added
- Claude session background-task workload tracking now lives in a focused
  mixin (#896 follow-up). The SDK typed-frame, compatibility SystemMessage,
  transcript-notification, and authoritative roster paths retain their
  existing body-free task-id and monotonic-age behavior while reducing the
  remaining Claude runtime composition surface.
- Provider lifecycle archives complete the working-state parity follow-up
  (#1196). Piri now snapshots the current contract on its matching
  `compaction_start` event into the Claude-compatible `checkpoints/` name and
  30-file retention policy; conversation-local Piri and Codex closes archive
  it under `session-archive/` without closing Codex's shared app-server.
  Copies are owner-private, atomic, source-bounded, body-free in diagnostics,
  and audience-routed: the #1155 legacy fallback remains private-only and can
  never cross into a shared audience. `CCC_WORKING_STATE_ARCHIVE=0` disables
  the feature and `CCC_WORKING_STATE_ARCHIVE_MAX_BYTES` bounds source size.
- Working-state checkpoint contract allow (#1045 proposal 1). The Claude
  runtime's `can_use_tool` bridge now lets a structured Write/Edit/MultiEdit
  whose realpath is exactly the session's `working-state.md` (default state
  dir, or the audience-scoped state dir recorded at session start) proceed
  without an approval route, in both fail-closed branches (`turn=none`
  no-route and the active-turn handler that has no callback in
  headless/external_event continuations). Trace:
  `Approval request allowed … reason=state-contract-allow` (body-free).
  Bash, siblings, relative paths, and a symlinked contract file never match;
  everything else keeps the unchanged fail-closed deny with its #1047 reason
  codes. Kill-switch `CCC_STATE_CONTRACT_ALLOW=0` (Settings
  `state_contract_allow_enabled`, default on). Regression suite
  `bridge/tests/test_state_contract_allow.py`.
- Working-state checkpoint parity for Piri/Codex nodes (#1176). The
  materialized memory block now carries a static working-state policy
  (`working-state-policy: working-state-checkpoint-v1`) telling the session to
  keep `$CCC_STATE_DIR/working-state.md` as objective / progress / next step,
  and the materializer asks `load-memory.sh` (`CCC_MEMORY_INJECT_WORKING_STATE=1`)
  to include the file's current content as `## Working-state checkpoint` right
  after MEMORY+USER — bounded (`CCC_WORKING_STATE_MAX_BYTES`, default 2048),
  scanned, stale-flagged (`CCC_CKPT_STALE_DAYS`), with the #1155
  private-audience legacy fallback. Piri's `compaction_end` refresh therefore
  re-injects the live task pointer the way `checkpoint.sh` does for Claude.
  Claude SessionStart/PostCompact output is byte-identical (loader flag
  defaults to 0; PostCompact never emits the block). The agents-file budget
  floor rises 1024→2048 so the larger static header always fits.
- Opt-in fleet skill intake now connects node-local autosave output to the
  private `jinwon-int/fleet-skills` review boundary without giving every node a
  GitHub write credential. Each daily node sweep reclassifies and rescans
  rollback-eligible `autosave-managed` skills, then writes only owner-only,
  content-addressed local outbox envelopes. An independently enabled central
  publisher collects them over batch SSH and opens bounded private draft PRs
  under `intake/` only after verifying repository visibility is `PRIVATE`.
  Raw intake is never merged, installed, or written to public ccc-node;
  approved content must be rebuilt from `main` under `approved/*` after human
  semantic review. Secret-shaped data, node facts, runtime coupling, unsafe
  paths, adopted/pinned skills, and approved name/description collisions fail
  closed. Fleet autonomy kill/dry-run and body-free local receipts remain in
  force.
- Approved private skills can be consumed with
  `ccc-fleet-skills-sync.py plan|apply --ref <exact-commit>`. The consumer
  re-verifies private visibility and the complete approved tree, refuses
  floating refs, symlinks, sensitive/node-specific content, and user-owned
  target conflicts, installs shared/provider-scoped copies atomically with
  exact-commit provenance, and retains rollback backups plus a body-free local
  receipt. It is installed by setup but never applied automatically.

### Changed
- Codex skill dedup and gh-pr-flow path cleanup (TM-2331 follow-ups). The
  zero/low-drift Codex ports `gh-ci-wait` and `fleet-disk-constraint-triage`
  are deleted from `codex/skills/` and now provision straight from
  `skills/shared/` — the collector's managed-skill contract accepts
  `skills/shared/<name>` sources, and the shared skills carry the Codex
  `agents/openai.yaml` interface recovered from the deleted ports. The
  shared fleet-disk text no longer names a runtime-specific Wiki skill.
  `ccc-wiki-record` stays a genuine adapted port (distinct name and prose),
  documented in docs/codex-managed-skills.md. `gh-pr-flow` helper paths
  resolve via `GH_PR_FLOW_DIR` (installed copy → template checkout
  fallback) instead of a hardcoded `~/.claude` path, so the skill text is
  correct under `CCC_CLAUDE_DIR` overrides and stale installs.

### Fixed
- `setup.sh` no longer erases a node's `model` pin from `~/.claude/settings.json`
  (#1235). `settings.json` is a managed artifact recomposed from repo templates
  on every run, and self-update runs setup on every changed tick, so a pin set
  on a node survived only until the next code change. The bridge reads that key
  as the canonical model source and `/new` syncs the session pin *from* it, so
  an absent key silently overwrote the live session pin with null and served the
  account default instead. Measured 2026-08-22: 7/7 nodes checked had lost the
  key. The key is now carried across the rebuild — the same
  node-local-survives-setup contract `settings.local.json` already had (#454) —
  on both the merge and `--with-plugin` paths. A template that ships its own
  `model` still wins, and setup never invents a pin where the node had none.
  Recovering pins already lost is a separate operator decision.
- Memory distill: `CCC_MEMORY_ASSISTANT_LABEL`'s built-in default was
  hardcoded to `"dungae, a Hermes Team2 worker"` in three places
  (`bridge/utils/settings_memory.py`, `claude/hooks/distill/extract.sh`,
  `claude/hooks/distill/pending_journal.py`), diverging from the documented
  `.env.example` default of `"ccc-node assistant"`. Any node that never set
  this explicitly — confirmed live on gongyung, nosuk, and soonwook — was
  telling the memory distill model (and therefore Honcho/Wiki-bound extracts)
  that it was dungae, regardless of which node actually ran the turn. All
  three defaults now match `.env.example`. Nodes should still set an explicit
  per-node `CCC_MEMORY_ASSISTANT_LABEL` for accurate identity, but no longer
  silently misattribute to another node when it's unset.

### Changed
- Repo skills now live in two trees and install as refreshed, near-atomic
  copies. `skills/shared/` holds runtime-agnostic skills (wiki-record,
  gh-ci-wait, fleet-disk-constraint-triage, debug-long-running-agent-tasks,
  moved out of `claude/skills/`, which keeps harness-coupled ones); the codex
  compatibility catalog and the collector's asset roots follow the move.
  setup.sh replaces the overlay `cp -r` with a per-skill stage+rename refresh
  plus a manifest (`state/repo-skills.manifest`): skills the repo no longer
  ships are pruned when the installed copy is unmodified, kept with a warning
  when the node edited it, and node-local skills are never touched. Copies
  stay real dirs — the managed-artifact guard refuses symlinks in managed
  paths by design, so freshness comes from self-update running setup.sh
  (2026-08-07 gongmyoung's stale gh-pr-flow was a dead-updater drift, not a
  copy-format flaw). Supersedes the fleet-skills repo plan (Wiki TM-2331).
- SessionStart audience search is parallel under one global budget (#897 step
  2). The local/recent/shared/legacy lanes used to run serially (3+1+3+2s,
  up to ~9s of the 15s hook budget); they now run concurrently with a global
  3s wait budget (`CCC_MEMORY_SEARCH_GLOBAL_TIMEOUT_SEC`), each lane keeping
  its own inner timeout so a cut wait never orphans an unbounded search.
  Measured on a 2s-per-lane fixture: 8.1s → 3.0s. `CCC_MEMORY_SEARCH_PARALLEL=0`
  restores the serial path; non-audience mode is unchanged.

### Added
- Claude runtime: registered the `fable` model alias (`claude-fable-5`) in
  `CURATED_CLAUDE_MODELS` and made it the new default, ahead of `sonnet`,
  `opus`, and `haiku`. The Claude CLI already resolved this alias
  (`claude --model fable`); the bridge's static curated set was the only
  place it was missing, so `/model` and new sessions still defaulted to
  `sonnet`.

### Fixed
- Dependabot pip updates now cover the CI lock directory too. The pip entry
  scanned only `/bridge`, so each bump edited `bridge/requirements.lock.txt`
  without its pair `.github/requirements/bridge-ci.txt` and failed the #349
  drift test (the tqdm/openai/cffi PRs each needed a manual sync commit).
  The update config now lists both directories so one bump PR carries the
  pair, and the drift assertion message names the remediation.
- Docs: `CCC_NODE_ISOLATION_PROFILE=external` is now described as what it is
  — a memory-source gate that forces Family Wiki paths off — not a
  "non-bypassable PreToolUse guard" (that hook was removed, TM-1306), with
  README/memory.md pointing at service-control.md for the real enforcement
  split (#900). Per-provider feature status is owned by
  provider-capability-matrix.md (README links instead of generalizing), and
  the README env table now exposes `CCC_CODEX_MEMORY_LOADER` and the
  default-on `CCC_CODEX_SKILL_COLLECTOR` opt-out.
- Piri nunchi extraction was silently dead on real nodes: `piri-feed.sh`
  resolves its extractor CLI from `CCC_PIRI_CLI_PATH`/`PATH`, cron's bare
  PATH has no `piri` entry, and the guard failed silently — no Piri session
  had ever been ingested since the lane shipped. `install-nunchi.sh
  --apply --piri` now resolves a runnable CLI (env-first: `CCC_PIRI_REAL_CLI_PATH`,
  `/opt/piri/piri-ccc.sh`, `CCC_PIRI_CLI_PATH`, then `piri` on PATH) and pins
  `CCC_PIRI_CLI_PATH` into the feed cron line, warning loudly when none is
  found; the feed's CLI guard now logs the skip and no longer passes on
  searchable directories named `piri` (checkout-root false positive).

### Added
- SessionStart stage timing instrumentation (#897 step 1). `load-memory.sh`
  now appends one body-free JSON line per run (fixed stage names + integer
  milliseconds + total) to `$CCC_STATE_DIR/memory-timing.jsonl`, so the
  static latency hypotheses (serial local/recent/shared/legacy search chain,
  over-split render pipeline) can be verified against real fleet data before
  any optimization lands. Default on, `CCC_MEMORY_TIMING=0` opts out; the log
  is self-bounding (~256KiB) and timing never touches stdout or job state.
- Session-close nunchi kick for audience-scoped Piri nodes. When a distill
  local-sink job lands, the bridge now fires one detached, body-free scoped
  `piri-feed.sh` run for that route, so the just-closed session reaches the
  scope's nunchi DB/snapshot before the next session starts instead of
  waiting for the 10-minute cron. The cron dispatcher stays the owner of
  record; feed-side flock and seen-file keep overlap idempotent, the kick
  never changes job state, and an absent/unsafe feed path skips silently.
- Audience-scoped Piri/Nunchi/MemPalace collection and recall (#950). The
  bridge now supplies one canonical Nunchi DB/snapshot and isolated MemPalace
  HOME per opaque memory audience. Private recall is private + shared +
  private-only pre-scope legacy; shared recall is shared-only. The Piri feed
  and MemPalace cron wrappers provide bounded, owner-only scope dispatch while
  rejecting symlinks, unsafe entries and non-canonical scope names. Body-free
  readiness reports partition counts without scope names or memory bodies;
  unscoped collection remains unchanged.
- nunchi/MemPalace collection lane for the Piri provider. Piri nodes had no
  nunchi lane (Piri sessions are not read by the Claude/Codex distill journal),
  so `ccc-doctor` always reported `nunchi collection` DRIFT and `memory cache`
  degraded on a Piri node. `install-nunchi.sh --apply --piri` now wires a
  `hooks/nunchi/piri-feed.sh` extractor (scans new
  `~/.piri/agent/sessions/**/*.jsonl`, asks the configured Piri CLI for
  distill-style facts, ingests them into the nunchi DB; the extractor's own
  session is isolated under `NUNCHI_HOME/.piri-feed-extractor-sessions` via
  `PIRI_CODING_AGENT_SESSION_DIR` so it never re-enters the scanned tree), a
  `mempalace mine --mode convos --wing piri` refresh, and the weekly bench
  cron. `mempalace-refresh.sh`, `ccc-doctor`, `ccc_memory_probe`, and
  `install-termux-mempalace.sh` recognize the piri lane (configured=piri
  matches runtime=piri).
- `ccc-doctor` now surfaces the nunchi MemPalace collection lane (#920, completes
  the doctor half of #865). A new `nunchi collection` finding (text + `--json`,
  body-free — paths/versions/state only, never transcript body/excerpts/ids/
  credentials) reports the configured collection lane (from the managed cron) vs
  the runtime `CCC_AGENT_PROVIDER` with a `match=ok|DRIFT` flag, the source
  kind/path, the MemPalace binary/version (or peer-facts-only degrade), and the
  last collection state/exit/timestamp from `mempalace-refresh.status.json`.
  Severity is 정상 when the lane matches the runtime and the last run did not
  end in error; otherwise 경고 (warning, non-fatal — never flips the exit code).
  The parsing mirrors `install-nunchi.sh status` so the two reports cannot
  diverge.
- Request lifecycle leak diagnostics (#860): Three-layer defense against zombie
  requests that cause `active_requests` to exceed actual turn count:
  1. WARN-level race condition logging in `register_active()` — emits
     diagnostic details (user/chat IDs, existing token, age, turn kind) when a
     turn registration is refused due to an already-active turn, helping identify
     background-task notification vs user turn races.
  2. WARN-level token mismatch logging in `deactivate_if_same()` — logs when
     deactivate fails due to token mismatch, exposing abandoned turns that fail to
     clean up and become zombies.
  3. Emergency cleanup: `force_cleanup_stale_turns(max_age_seconds)` — last-resort
     cleanup mechanism for zombie turns older than a threshold, callable from health
     monitor when `active_requests` grows unexpectedly. Returns count of cleaned-up
     zombies for observability.

  This addresses the gwakga incident where `active_requests=4` but only 1 turn was
  executing, with the oldest zombie lasting 22401s (6.2 hours) beyond the
  21600s `CLAUDE_PROCESS_TIMEOUT` deadline.
- Error message diagnostics (#901): When `is_error=True` and `result` is empty,
  the bridge now includes `subtype`, `api_error_status`, and `terminal_reason`
  fields in the user-facing error message instead of the generic "Claude turn failed".
  This helps operators diagnose rate limits, API errors, and other failures without
  digging into logs.
- nunchi write gate (#890, graph-engineering review): G1 progress→done
  update detection auto-closes stale in-flight facts (reversible, `supersedes`
  link kept) with a `review-stale` retro CLI; G2 verified source rank
  (user-stated 3 / measured 2 / inferred 1 — the claimed rank counts only
  when its transcript quote verifies, and a lower rank can never close a
  higher one); G3 ambiguous high-overlap conflicts are flagged `review=1`
  and surfaced in the snapshot instead of auto-resolved (`review` CLI to
  list/clear); G4 new `kind=constraint` stored near-verbatim and always
  injected by `snapshot` regardless of the recency limit. Distill extraction
  now preserves numbers/ids/paths verbatim, requires the reason inside every
  `decision`, and grounds user-stated/measured facts with a verbatim quote.
  Weekly bench gains a body-free `metrics` section (stale-suspect ratio,
  review queue, constraint count) and two reason-preservation queries
  (q6/q7). Measured motivation on dungae: 75 facts, ~30% stale, 0 supersedes
  used, confidence constant 0.7.
- New skill `fleet-disk-constraint-triage`: platform-aware fleet disk audit
  (Android/Termux nodes must be judged by `df $HOME`, never `df /`), severity
  classification, root-cause investigation, and node-local cleanup delegation
  via durable Wiki tickets — no centralized remote deletes; destructive steps
  (e.g. `docker system prune`) are owner-approval gated. Shipped as `adapted`
  with a codex mirror (`codex/skills/fleet-disk-constraint-triage`).
- New skill `bridge-safe-detached-run`: run long-running commands as detached
  systemd transient units (`--collect`, mandatory `HOME`/`PATH` env injection,
  persistent log + `EXIT=` marker, polling watcher) so they survive
  bridge/session restarts — formalizes the #822 workaround. Classified
  `claude-only` (Claude bridge background-task lifecycle).
- Skill autosave now has a usage telemetry and deterministic lifecycle
  curator (`skill-review/curator.py`, #752). Body-free counters
  (view/use/patch, timestamps, state) feed `active → stale → archived`
  transitions that manage only `autosave-managed` skills: stale is
  display-only, archive is an atomic same-filesystem move into an owner-only
  archive root, restore is always possible, and nothing is ever permanently
  deleted. Pinned, non-autosave provenance, recently active, and
  never-used-young skills are protected; the first auto run only seeds the
  interval timer. Every mutating run takes a retention-capped owner-only
  backup first and can be rolled back (rollback itself takes a safety
  snapshot); prepared→terminal ledger transactions reconcile crash
  mid-states. A `PostToolUse(Skill)` hook bumps use telemetry fail-open, the
  daily sweep runs the curator only under the opt-in
  `CCC_SKILL_CURATOR_ENABLED=true` gate, and LLM consolidation is not
  implemented — `CCC_SKILL_CURATOR_CONSOLIDATE=true` fails closed and no
  provider is ever called. (#752)
- Skill autosave now has a provider-neutral autonomous-mutation ownership
  contract. A shared fail-closed classifier distinguishes autosave-managed,
  user-owned, bundled/managed, external/repo-installed, pinned, and
  unknown/unreadable skills; exposes owner-only `adopt`, `pin`, `unpin`,
  status, and list-unmanaged controls with dry-run support; and issues
  single-use exact-read receipts bound to the review attempt, operation,
  target identity, content hash, and provenance revision. Bundled provenance
  keeps priority over autosave, legacy markers require a current SHA match,
  and rollback now refuses adopted, pinned, conflicting, or invalid
  provenance. (#750)

### Changed
- Codex nodes now compose the skill-candidate collector by default, with
  `CCC_CODEX_SKILL_COLLECTOR=false` as an explicit node-local opt-out. Candidate
  collection remains separate from installation (`approve` is still the
  installer default), processes at most one historical snapshot per sweep by
  default, takes a non-blocking per-job lease, shares the autonomous Codex
  usage meter, refunds reservations abandoned before provider start, and
  durably backs off body-free backend failures and cancellations. Claude
  composition is unchanged. (#749)

### Fixed
- Self-update allowlists now support `user:` and `system:` service scopes, so
  user units restart and pass active verification inside the transactional
  updater instead of through an unaudited post-update wrapper.
- Setup now satisfies the agent-cron command-task contract when registering
  self-update and surfaces registration failures. Umask-sensitive distill,
  nunchi, and Codex memory fixtures no longer depend on the operator shell or
  checkout mode.
- `ccc_memory_probe` rejected a valid Piri MemPalace refresh status as
  `refresh-invalid` (and flagged `refresh-provider`): the refresh probe and the
  Termux install-metadata validator only accepted `provider` in `{claude,
  codex}`. Both now accept `piri`, so a Piri node with nunchi+MemPalace enabled
  reports a clean `memory cache` instead of a perpetual 경고. Follow-up to #946.
- `test_codex_keeps_typing_alive_and_shows_tool_heartbeat` no longer races on
  the heartbeat status. It waited only for the first `status_callback` then
  immediately asserted that the heartbeat "⏳ Working … Command: pwd" status had
  been emitted — but that heartbeat fires on a timer *after* the first status,
  so under load the assertion could run before the heartbeat arrived (intermittent
  `AssertionError`). The test now waits for that specific heartbeat condition
  (a dedicated event set only when it arrives), making the assertion deterministic.
- nunchi MemPalace collection is now provider-aware for Codex (#865). The Codex
  refresh ran `mempalace mine <sessions> --mode convos` without `--wing`, so
  `mine` attributed the ingested facts to the default wing name (`sessions`,
  the directory basename) instead of the `codex` provider — Codex transcripts
  were collected but mislabelled. The codex path now uses
  `mine <sessions> --mode convos --wing codex`. Related hardening in the same
  pass: the collection source honours `CODEX_HOME` (Codex) and `CCC_CLAUDE_DIR`
  (Claude) instead of hardcoded `$HOME/.codex` / `$HOME/.claude`; the refresh
  wrapper sets `umask 077` and `install-nunchi.sh --apply` makes `~/.nunchi`
  owner-only (0700); a missing or unsupported MemPalace CLI now degrades
  silently to the peer-facts-only path (state=`degraded`, exit 0) instead of
  failing every cron tick; and `install-nunchi.sh` status reports a body-free
  provider wiring block — `configured` vs runtime `CCC_AGENT_PROVIDER` with a
  `match=ok|DRIFT|n/a` flag, source kind/path, MemPalace binary+version, and the
  last collection state/exit/timestamp — without ever printing transcript body,
  excerpts, session ids or credentials. (ccc-doctor surfacing of this state is
  tracked separately.)
- bumped `cryptography` 49.0.0 → 50.0.0 in both hash-locked dependency files
  (`bridge/requirements.lock.txt` and `.github/requirements/bridge-ci.txt`) to
  clear CVE-2026-69247, which `pip-audit` (the wheel-smoke gate) began failing
  on once the advisory propagated. 50.0.0 has the same dependency set as 49.0.0,
  so this is a single-package bump (no other pins changed); locks were
  regenerated via `scripts/ccc-deps-lock.sh` with `--upgrade-package cryptography`.
  This was breaking CI repo-wide (every new run failed wheel-smoke) independent
  of any code change.
- provider approval requests on auto-approve profiles now leave a body-free
  trace. Previously a `can_use_tool` request (or a #838 no-active-turn deny)
  emitted no record of *what* was asked, so post-hoc diagnosis was impossible
  — the stall WARNING carried only user/chat/elapsed, the transcript had not
  flushed the pending tool_use, and the #879 audit ledger is approve-each
  only. `_handle_permission_request` now logs one INFO line per request:
  provider · tool name · `target_kind` (path/command/empty — never the value)
  · request id · turn state · outcome (`allowed`/`denied`/`denied-no-route`).
  Approval semantics are unchanged; this is pure observability (#889).
- self-update is now registered as an agent-cron task by `setup.sh` so the
  harness can actually auto-update. Previously no `self-update` task was ever
  registered, so a deferred run (bridge busy) had no scheduled tick to retry
  on, and a node could go days without receiving merged fixes — gwakga had
  the timer active but the task absent, so #908 (1 MiB NDJSON limit) never
  applied. `setup.sh` now idempotently adds a `self-update` task (opt out
  with `CCC_SELF_UPDATE_REGISTER_CRON=false`; schedule via
  `CCC_SELF_UPDATE_CRON`, default four times daily) using `--success-exit-codes
  0,8,11` so a clean update, a bridge-busy defer, and a no-allowlist degraded
  run do not raise on-failure alerts. The agent-cron timer is still installed
  separately. docs/self-update.md no longer claims "the next scheduled tick
  retries" without that precondition (#909).
- self-update no longer reports `result:"ok"` / "services restarted: 0" when
  the code changed but no service was restarted because the services allowlist
  file (`self-update.services`) was missing or empty. That silent code/runtime
  drift (checkout on NEW code, running processes on OLD) previously read as
  success; it now exits `11` with `result:"degraded-no-services"` and a
  notification warning the runtime may be stale (#910, measured on gwakga:
  persisted 4 runs / ~3 days as false-positive `ok`).
- agent-cron no longer mislabels a watch-type task that exits non-zero to
  signal findings as `failed` → `retry-exhausted`. A task-definition
  `successExitCodes` (CLI `--success-exit-codes 0,1`, default `[0]`) now
  classifies those exits as successful runs-with-findings; only codes outside
  the set (2+, 127 command-missing, 124 timeout) count as `failed`. A task
  that declared **no** `retryPolicy` has no retry concept and is never
  labelled `retry-exhausted` (its failures stay plain `failed`). `status`
  exposes `lastExitCode` so an operator can tell `1` (findings) from `127`
  (command missing) without digging into logs (#911, measured on gwakga
  2026-08-03: `adapter-fleet-watch`/`fleet-doctor-sweep` showed
  `retry-exhausted` while actually reporting 11/12 nodes OK).
- Telegram bridge turns no longer die on image-bearing tool results. The
  Claude adapter never set `ClaudeAgentOptions.max_buffer_size`, so the SDK
  used its own 1 MiB stdout NDJSON limit and one oversized line raised
  `SDKJSONDecodeError` inside the message reader task, which has no recovery
  path — the whole turn failed with "JSON message exceeded maximum buffer
  size of 1048576 bytes" (measured 2026-08-03 18:19:14 KST, line of
  1,056,854 bytes: a 510 KB PNG resized to 682x2000 / 528,000 base64 chars
  and emitted twice in one message, as `message.content[].source.data` and
  again as `toolUseResult.file.base64`, so a single image over ~524 KB of
  base64 was fatal). Every construction path — including bare, settings-free
  `ClaudeRuntime()` — now passes an explicit bound, configurable through the
  new `CCC_CLAUDE_MAX_BUFFER_SIZE` (default 16 MiB, range 1 MiB–256 MiB).
- `bridge/service-systemd.sh` install/reconcile now fail closed when the
  caller's HOME is missing or under the tmp tree (`$TMPDIR`, `/tmp`,
  `/var/tmp`, `/dev/shm`) and the `CCC_SYSTEMD_DIR` test seam is not set;
  an unset HOME is derived from the passwd database (setup.sh convention).
  A root `setup.test.sh` full-setup case had leaked its scratch
  `HOME=$TMP/wk-home` into the live
  `/etc/systemd/system/ccc-telegram-bridge.service`, sending session
  transcripts and memory hooks to `/tmp` (dungae 2026-08-03, #885).
  `setup.test.sh` now also exports a suite-wide
  `CCC_SYSTEMD_DIR`/`CCC_SYSTEMCTL` stub so no test-run `setup.sh` can reach
  the live systemd tree.
- Nunchi installation now follows the live provider and runtime user while
  preserving the managed Codex loader and the single Claude SessionStart hook.
  Audience-scoped runtimes fail closed until scope-local provenance exists,
  and `ccc-memory-check`/`ccc-doctor` expose body-free nunchi and MemPalace
  health.
- Isolated Codex subprocesses now support Termux's owner-controlled
  `PREFIX/bin` without inheriting `PREFIX` or ambient secrets. Unsafe prefix
  paths remain excluded, preventing distill and skill-candidate jobs from
  failing with exit 127 on Android nodes. (#844)
- Bridge autonomous budgets now evaluate only the durable autonomous-mode token
  ledger, so interactive provider traffic remains metered but cannot exhaust or
  block autonomous work. Budget decisions/reports expose that denominator, and
  dead-session wakeup health/status accumulates count-only active, locked,
  quarantine, cooldown, attempts-cap, and budget skip totals; skip-only scans
  also produce the lifecycle summary. Refs #798.
- Claude delegated runs now retain the exact active-turn approval route across
  intermediate SDK result frames while bounded local agent/workflow tasks are
  still running. Later identical approval requests in the same live run no
  longer fail with `No active turn accepts approval requests`; terminal,
  interrupted, replaced, drained, generation-mismatched, and cross-conversation
  callbacks remain fail-closed, and stale callbacks never rebind to a later
  turn. External-wait publication remains an independent active-turn contract.
  (#804)
- Linux bridge restarts now enter a bounded graceful drain instead of sending
  SIGTERM to the whole service cgroup at once. The bridge closes new-turn
  admission, waits up to 45 seconds for active provider turns, accepted run
  tasks, and tracked Claude background Bash tasks, then performs bounded
  runtime cleanup. Canonical root and user systemd units use `KillMode=mixed`
  with a 70-second whole-cgroup SIGKILL fail-safe, preserving explicit stop,
  `Restart=always`, transport-only reconnects, and #303 orphan cleanup. (#822)
- Agent-cron owner/chat failure notifications now distinguish fleet domain
  alerts from generic task failures by promoting only bounded counts of the
  redacted line-start tokens `DOWN`, `UNREACHABLE`, `DRIFT`, and `BOOTPATH`.
  Existing fleet-watch tasks gain the alert title without a store migration;
  arbitrary diagnostic details remain confined to the redacted body. (#829)
- Top-level setup/self-update now reconciles an already-installed, ccc-generated
  Telegram bridge systemd main unit against the canonical
  `bridge/service-systemd.sh` renderer. Identical units are untouched; drift is
  replaced atomically and followed only by `daemon-reload`, preserving active
  sessions and operator-stopped state. Dry-run is mutation-free and explicit,
  systemctl failures restore the previous unit fail-closed, user scope follows
  the invoking user, and bespoke/node-local policy remains in systemd drop-ins
  instead of being copied from arbitrary legacy main-unit lines. (#830; #831
  remains a separate live normalization decision.)
- Skill autosave auto-install no longer fails closed on nodes whose default
  umask is 0002 (#770). Both install paths (auto and owner-approved create)
  now pin the skill directory to mode 700 and SKILL.md to 600 instead of
  inheriting the ambient umask, matching the ownership contract that rejects
  group/other-writable skill dirs. The auto-mode run summary reports a
  `failed` counter so an install that fail-closed is distinguishable from a
  silent skip, and the four umask-sensitive test suites run a second pass
  under umask 0002 in validate-harness to hold the line. Test fixtures now
  model contract-compliant skills roots under any umask.
- The `ccc-codex-github-policy` and `setup` test suites no longer fail on
  umask 0002 nodes (#772): fixtures now pin contract-compliant permissions
  (700 codex homes, 600 config.toml) instead of inheriting the ambient
  umask, matching the policy fail-closed contract. Both suites joined the
  validate-harness umask-0002 second pass, which now covers six suites.

## [0.5.0] — 2026-07-26

### Added
- The Telegram bridge now has an opt-in, sole-owner `/restart` control plane
  for Linux systemd nodes. A delayed transient worker outside the bridge cgroup
  performs the restart, validates a new MainPID and fresh available health, and
  leaves a durable body-free completion receipt for the replacement bridge.
  The target remains restricted to `ccc-telegram-bridge*.service`; group,
  multi-owner, duplicate, unsupported, and default-off paths fail closed.
  (#708)
- Agent-cron can now install an ephemeral Codex headless runner with an
  explicit fail-closed sandbox choice. Bounded tasks support `notBefore`,
  `maxRuns`, and durable `runCount`, so a future one-time LLM job cannot catch
  up last year's cron occurrence or remain enabled after its allowed run.
- GitHub CLI-first fleet policy for Codex and Claude Code. `setup.sh` now
  atomically persists `[plugins."github@openai-curated-remote"] enabled = false`
  without re-rendering or printing the rest of node-local `config.toml`.
  Codex global guidance and `gh-pr-flow` require local `git` + authenticated
  `gh`, prohibit automatic connector fallback, and retain an explicit per-task
  opt-in path for connector use. A fail-closed policy helper and regression
  suite cover idempotence, comment preservation, invalid TOML, and symlinks.

### Fixed
- Claude bridge sessions now support `CCC_BRIDGE_MEMORY_MODE=audience-scoped`.
  Each Telegram route receives an opaque, validated hook environment: groups
  use only shared memory, while DMs add a per-user private store and private-only
  legacy recall. Sessions created before route labelling are reset instead of
  resumed across the new boundary, history reads validate the route first, and
  global Claude transcript `/resume` and `/revert` controls are disabled while
  scoped mode is active.
- In-turn bridge self-restarts now fail safely before stop. If a Claude/Codex
  Bash call runs `start.sh --restart` from below the serving bot or daemon
  supervisor, the command exits 5 with an external recovery hint instead of
  killing its own restart driver and leaving Telegram offline. (#706)
- The Claude bridge runtime now launches its injected web MCP servers via
  `node <abs cli>` on Termux/Android instead of `npx -y <pkg>`. `web_mcp.py`
  (consumed by `claude_runtime.py` as `options.mcp_servers`) hardcoded `npx`,
  whose `#!/usr/bin/env node` bin shebang is unresolved in the agent MCP spawn
  context there, so bridge sessions had no searxng/firecrawl. Falls back to
  `npx -y` on other platforms and when the global cli is unresolved; the
  Firecrawl key stays in `process_env`. Complements #664 (the CLI path). (#669)
- `claude/mcp-setup.sh` now registers stdio MCP servers as `node <abs cli>` on
  Termux/Android instead of `npx -y <pkg>`. The package bins start with
  `#!/usr/bin/env node`, and the agent's MCP spawn context does not carry
  termux-exec (Claude subprocess; Codex `rmcp` `env_clear()`), so `/usr/bin/env`
  was unresolved and every server failed to connect ("`<bin>`: not found").
  On Termux the package is installed globally and launched via `node`, which
  bypasses the shebang; Linux keeps `npx -y`. Platform-branching regression test
  added. (#663)
- The memory-audience 0700 guard now self-heals a bridge-owned key-parent
  directory instead of failing closed forever. `load_or_create_audience_key`
  used `Path.mkdir(mode=0o700, exist_ok=True)`, which only applies the mode when
  it *creates* the directory — so a `.telegram_bot` created earlier under the
  default umask 022 (→ 0755) stayed loose and the bot answered every message
  with "memory audience key parent must be bridge-owned and mode 0700" (observed
  on 8/12 fleet nodes, 2026-07-22). A bridge-owned parent is now tightened to
  0700 with an explicit `chmod`; a parent owned by another user is a real
  exposure and still fails closed. Regression tests added. (#659)
- Audience-scoped Honcho recall and write-back now use physically distinct
  server-side workspaces derived from opaque memory scopes. Shared routes can
  access only the shared workspace; private routes can access their private and
  shared workspaces plus private-only legacy recall. Outboxes are partitioned by
  scope, and a legacy unscoped job fails closed in audience mode.
- Audience-scoped Codex distillation can now produce human-review Wiki candidates
  without returning to the global queue. Candidate records are labelled `private`
  or `shared`, physically partitioned by opaque memory scope, and remain local and
  owner-only; the legacy unscoped queue layout is unchanged and Honcho remains
  disabled in audience-scoped mode.
- GitHub CLI-first setup now falls back to `tomli` on Python 3.10 nodes instead
  of importing the Python 3.11-only `tomllib` unconditionally. If neither parser
  exists, setup still fails closed with a body-free error code.
- Linux systemd installs now use `Restart=always` so a direct SIGTERM that the
  bridge handles as a clean exit cannot silently leave Telegram serving down.
  Explicit `systemctl stop` remains authoritative, and the documented
  single-supervisor rule still forbids combining systemd with `start.sh -d`.
- The daemon supervisor now clears a competing project-bot poller before an
  auto-restart. A crash caused by a Telegram getUpdates 409 Conflict — a stray
  or second instance still holding the token — previously relaunched straight
  back into the same conflict until the rapid-crash limit tripped and the
  supervisor gave up, leaving the bot unresponsive (observed 2026-07-21 on
  daegyo/gongmyoung; gongyung only recovered by timing). `reap_competing_pollers`
  (reusing the exact-argv `find_project_bot_pids` oracle) now terminates the
  surviving poller so the loop self-heals; it is a no-op when no competitor
  exists. A `--_reap-competing-pollers` internal seam plus regression tests
  cover kill, no-op, and cross-project isolation.

## [0.4.0] — 2026-07-18

### Removed
- **Semantic PreToolUse guard removed (TM-1306).** The node now runs the native
  Claude Code posture and Fresh Approval Required is **behavioral policy**
  (`CLAUDE.md`), not a hook-enforced boundary. Deleted `claude/hooks/guard.py` +
  `guard.sh` and their tests, the operational-relax / operator-trust guard
  profile machinery (`/etc/ccc-node/guard-profile`, the `--strict-guard` /
  `--operational-relax` setup flags, `docs/examples/guard-profile.example`), the
  managed-node / managed-service allowlists (`managed-nodes.allow`,
  `managed-services.allow` and their examples), and `RISK-PROFILES.md`. Stage 1
  (#576) unwired the PreToolUse hook and dropped `permissions.deny`; this stage
  deletes the now-dormant sources, tests, and profile provisioning. The real
  OS-level boundaries are unchanged: the unprivileged agent account and the
  root-owned `ccc-service-control` / `ccc-broker-reconcile` wrappers with their
  root-owned exact-unit allowlists remain the enforceable service-control
  boundary.

### Added
- `ccc-broker-reconcile` — a root-owned, operator-installed wrapper that
  encapsulates the fixed broker Compose runbook (`cd` project dir, export
  `A2A_BROKER_REVISION=$(git rev-parse HEAD)`, `docker compose up -d
  <allowlisted services>`) behind one entrypoint, mirroring `ccc-service-control`.
  Broker reconciliation runs through the wrapper instead of the PreToolUse
  guard's inline Compose ALLOW-grammar, so future runbook changes are reviewed in
  the wrapper rather than added as new runbook grammar. The guard permits only
  the direct absolute `/usr/local/libexec/ccc-broker-reconcile` entrypoint with
  exact service tokens; bare/PATH-shadowed, interpreter-mediated, compounded,
  daemon-overridden, and Compose-file-overridden forms stay gated. Raw
  `docker compose up` stays gated. This is additive and staged: the legacy
  inline grammar remains accepted during migration and is removed in a follow-up
  once the wrapper is deployed fleet-wide. The wrapper performs no privilege
  escalation — it provides wrapper/config and command-shape integrity, not a
  new privilege boundary or broker checkout/payload integrity.
  `scripts/ccc-broker-reconcile.test.sh` (19 cases: allowlist enforcement, token
  validation, ownership/writability/symlink integrity, environment isolation,
  privileged-shebang behavior, absolute-dir requirement) is wired into
  `validate-harness.sh`; operator install steps are in `docs/service-control.md`.

### Fixed
- Root-aware `bypassPermissions` default (fixes a root node bricking every new
  Claude session). Claude Code refuses `--dangerously-skip-permissions` — the
  flag `bypassPermissions` maps to — under root/sudo, so the `#552`
  `settings.base.json` default rejected new sessions on root-run nodes.
  `setup.sh` now drops the `permissions.defaultMode = bypassPermissions`
  default when the setup user is root (the PreToolUse guard remains the
  boundary); non-root nodes keep the no-prompt default. The opt-in bridge flag
  `CCC_BRIDGE_CLAUDE_UNRESTRICTED` is likewise ignored under root
  (`claude_unrestricted_enabled(..., is_root=True)` degrades to the guarded
  owner-operator path with a logged warning) so it cannot brick a root bridge.
  `validate-harness.sh`/`setup.test.sh` gate the root-neutralization (real +
  `id`-stubbed root), and the bridge gate/wiring carry root regressions.

### Security
- Keep the ccc-node PreToolUse guard as the authoritative semantic
  Fresh-Approval boundary and keep `CCC_BRIDGE_CLAUDE_UNRESTRICTED` opt-in with
  a default of `false`. Native Claude permission denies now add
  defense-in-depth for literal catastrophic root deletion and force-pushes to
  `main`, while `sudo` remains ask-gated. The native patterns do not replace the
  guard: `setup.test.sh` pins both layers and `ccc-security-audit` reports a
  missing native catastrophic backstop as a risk.

### Changed
- The autonomous broker Compose runbook now accepts one provenance
  `export A2A_BROKER_REVISION=$(git rev-parse HEAD)` companion (also `--short` and the
  backtick form) before the single `docker compose up -d` reconciliation, so
  the compose file can label the image with the deployed revision without a
  fresh-approval gate. `git rev-parse HEAD` is side-effect-free and is the
  ONLY substitution the runbook accepts: the sequence splitter rejects any
  top-level `;`/`|`/`&&` first, and a full-match on the exact command leaves
  no room for a hidden substitution — every other `$(...)`/backtick, a second
  export, an export after the reconciliation, a redirect, or any other variable
  name still fails closed (`guard.test.sh` carries the allow/deny regressions,
  365/0).
- Claude Code now defaults to native `bypassPermissions` mode, matching the
  no-prompt execution posture used by ccc-node/Codex. New installs and
  self-updates receive the mode through `settings.base.json`; the independent
  ccc-node PreToolUse guard continues to enforce Fresh Approval Required
  boundaries, including catastrophic local `rm`. Root-run nodes are the
  exception: Claude Code refuses `bypassPermissions` under root, so `setup.sh`
  drops the default there and the guard alone is the boundary.
- Opt-in Codex-parity ungoverned Claude execution
  (`CCC_BRIDGE_CLAUDE_UNRESTRICTED`, default **false**, `owner-operator` only).
  On a node that sets it true, the bridge's Claude SDK path runs with
  `permission_mode=bypassPermissions`, no OS sandbox, and no host settings
  chain — so the PreToolUse `guard.py` hook is not loaded — matching the
  Codex `never + dangerFullAccess` contract that `auto-approve` already maps
  to (`bot_access.py`). MEMORY/USER context is preserved through the curated
  settings block. The flag is fail-closed: `claude_unrestricted_enabled`
  ignores it on `strict-project`/`disabled` (which stay sandboxed) and honors
  only an explicit boolean-true, so it can never widen a non-owner node to
  host scope. Default keeps `guard.py` as the boundary; the change is
  per-node and reversible. This unifies the two providers' execution scope at
  the operator's explicit request without dropping the guard for nodes that
  do not opt in.
- Claude's service-lifecycle guard now treats detached Compose reconciliation
  (`docker compose up -d [services...]`, including `docker-compose` and
  `--detach`) as autonomous, matching the ccc-node/Codex recoverable path. The
  exact broker restart/rollback runbook may include literal `cd`, optional
  `docker tag`, one reconciliation, and read-only `inspect`/`sleep` (maximum
  300 seconds)/loopback-curl verification; direct SSH requires named fleet
  services. Other Compose lifecycle, multiple reconciliations, remote-daemon
  selection, wrappers, substitutions, arbitrary compounds, and
  external/mutating curl remain fail-closed. Refs #544.
- `gh-pr-flow` now handles protected merges that require an independent
  `jinon86` review of a `seoseo-ai` PR. A narrow helper uses Seoseo's existing
  authenticated session only after fresh, per-invocation explicit approval,
  validates remote actor/repo/author/base/state/reviewer scope, never extracts
  the token, and leaves the final squash merge on the normal account. Mock
  regression coverage verifies each gate.
- `gh-pr-flow` now includes a fail-closed Seoseo merge fallback for the case
  where local `seoseo-ai` lacks organization merge permission. Each use
  requires fresh PR-specific operator approval, keeps the existing `jinon86`
  credential on Seoseo, pins the exact head SHA, rejects draft/non-main/dirty
  merge state and pending or failed checks, and calls the squash-merge API
  without an admin bypass. The helper has deterministic no-approval,
  head-drift, failed-check, legacy-status, dry-run, and merge-path tests.
- Codex `/usage` now hides the `GPT-5.3-Codex-Spark` rate-limit bucket and
  account lifetime/daily token history, omits unavailable context/session rows,
  and renders reset timestamps deterministically in KST (UTC+9).
- Family Wiki log-writing guidance now allocates node/date-scoped
  `LOG-YYYYMMDD-<node>-<seq>` IDs under `[LOG-00]` instead of the collision-prone
  global `LOG-NNNN` max+1 scheme. The wiki skill, slash command, session
  cheatsheet, and durable-memory template share the rule, and harness validation
  rejects regressions to the old allocator. Refs
  `jinwon-int/seoyoon-family-wiki#2246`.
- PreToolUse guard rewritten from bash to `guard.py` (#452), invoked through a
  thin `guard.sh` shim so the hook/install contract is unchanged (stdin payload →
  exit 2 to deny). shlex tokenization replaces the hand-rolled bash word-splitting
  and its three derived string views; `guard.test.sh` (the executable-contract
  golden suite) drives the swap — every prior non-relaxed case passes unchanged.
  The shim fails OPEN only when python3/guard.py is unavailable (matching the
  historical missing-jq posture); `guard.py` fails CLOSED on internal errors and
  every matched gate. Supersedes the guard internals touched by the fleet-restart
  branch; `validate-harness.sh` now `py_compile`s guard.py and asserts setup.sh
  installs it.
- Service-lifecycle gate re-baselined for fleet operations: pure lifecycle verbs
  (start/restart/reload/stop/kill + try-/or- variants) on fleet units
  (`a2a`/`hermes`/`openclaw`/`broker`/`gateway`/`worker`/`ccc-telegram-bridge`) are
  autonomous, locally and toward a peer node (`ssh <node> systemctl restart <unit>`,
  `systemctl -H <node> …`). Still gated: non-fleet units, config verbs
  (enable/disable/mask/isolate/daemon-*) on the local node, `pm2 delete`,
  docker/podman/kubectl, and local host lifecycle. Compound commands are judged
  per statement; one non-fleet target denies the whole command.
- Remote fleet restart classification now inspects quoted SSH and shell-function
  bodies one command at a time, so read-only post-restart verification (`sleep`,
  `systemctl is-active`, `systemctl show`) no longer turns into false target names.
  Mixed non-fleet targets and config-changing verbs still fail closed. Refs #534.

### Added
- Node-local model-usage metering with daily budget caps (#388). The new
  `bridge/core/usage_meter.py` durably records body-free token/request
  counters per KST day × provider × interactive/autonomous mode in
  `.telegram_bot/usage-meter.json` (atomic owner-only writes, bounded
  retention, fail-open persistence). Spend sites wired: Claude interactive
  turns meter at the reader's `ResultMessage` using the complete validated
  input total (raw plus cache-creation and cache-read tokens), Codex
  interactive turns meter via a runtime usage recorder fed by cumulative
  `thread/tokenUsage/updated` deltas — threads the process created start
  from a zero baseline so their first turn is metered, and a resumed
  thread's first notification during a turn this process started derives an
  implied pre-turn baseline from the turn-scoped `last` block (total minus
  last) so the first post-resume turn is metered while prior-session
  history is never counted — plus one request per provider attempt,
  recorded at the runtime's spend boundary (the accepted `turn/start`) so
  every outcome including error terminals and turns cancelled before their
  first event charges exactly once while pre-boundary failures charge
  nothing, and the distill extraction worker charges every
  autonomous attempt with a worst-case pre-spend token reservation over the complete request
  (8192 prompt/schema overhead + the backend's hard output-size cap as the
  output allowance + six tokens per raw snapshot byte, covering canonical
  JSON escape expansion at ≤1 BPE token per serialized byte) until the exec
  backend can report actual usage, so repeated background work consumes —
  and eventually hits — the cap and complete valid input+output cost cannot
  exceed an admitted budget. Autonomous admission is atomic and prospective: the
  meter's `reserve_autonomous_spend` admits only when the whole bounded
  attempt cost (overhead + persisted snapshot size, reserved before the
  claim) fits under the cap and charges it in the same locked step, so
  concurrent attempts cannot jointly overrun the cap, a single oversized
  attempt is rejected outright, and the recorded autonomous total never
  exceeds the configured cap. Reservations are opaque day-pinned handles:
  the charge and any later refund target the accounting day captured at
  admission, so a midnight rollover can neither split a reservation across
  days nor let a refund erase another day's spend. No-op invocations (claim
  lost or job already done) refund their exact reservation, a tiny valid
  budget no longer warns at zero usage, and budgets must fit at least one
  maximal attempt or that work stays deferred by design. Every meter
  mutation additionally holds an exclusive interprocess file lock and
  re-reads the on-disk state before applying its delta, so overlapping
  meter instances or bridge processes merge spend instead of losing it to
  last-writer-wins (falling back to thread-only locking with a logged
  warning if the lock file is unavailable, and preserving unpersisted
  in-memory deltas across repeated save failures instead of reloading over
  them). The bridge
  composition root (`build_context`) now constructs the distill extraction
  worker itself through the handler factory with the shared meter, the
  running `TelegramBot` retains that gated instance and drives it from the
  bridge lifecycle: a fail-open sweep (default every 300s,
  `distill_extraction_poll_interval`) runs every ready snapshot job through
  the gated worker, so capped work is deferred before any provider call
  while job-creating trigger policy remains #465's phase, and the worker's `usage_meter` is an explicit required constructor
  decision.
  Optional per-provider daily token budgets
  (`CCC_USAGE_BUDGET_TOKENS_CLAUDE`/`_CODEX`, 0 = off) raise one warn (early
  alarm at `CCC_USAGE_BUDGET_WARN_PERCENT`, default 80%) and one enforce
  alert per provider-day; at the enforce threshold the distill worker defers
  autonomous extraction without claiming the job or burning an attempt while
  interactive user turns keep flowing by design.
  `ProjectChatHandler.build_distill_extraction_worker` is the composition
  root for #465's scheduling: it always injects the shared meter (callers
  cannot substitute their own gate), and budget alerts additionally queue an
  owner push through the opt-in push-notifier spool (log-only when
  `CCC_PUSH_ENABLED` is off). `/usage` now appends a compact 7-day local
  meter report with budget state. Metering never blocks or fails a turn
  (`CCC_USAGE_METER_ENABLED=false` disables it entirely).
- Provider conformance contract + capability matrix (#387). The new
  `bridge/core/provider_capabilities.py` is the single source of per-provider
  capability states (`supported`/`degraded`/`unsupported`/`unknown`, each with
  a machine-readable reason and issue dependencies) across 13 runtime axes and
  the 8 memory-parity axes; `docs/provider-capability-matrix.md` is rendered
  from it and golden-pinned. A shared `AgentRuntime` behavior suite
  (`bridge/tests/runtime_conformance.py`) now executes the contract — session
  lifecycle, streaming delivery with result-before-completion terminal
  ordering, tool-event pairing, fail-closed approvals, interrupt/liveness,
  error normalization, and per-session turn serialization — against the real
  `CodexRuntime` over a scripted fake app-server plus a normative reference
  runtime, with negative tests proving each contract violation fails the
  suite. Drift checkers pin the matrix to the session layer's provider set,
  the runtime/usage/memory-hook surfaces, and the executable coverage, so new
  provider adapters (#354 successors) must pass the suite and update the
  matrix to land.
- A durable provider-neutral Codex distill extraction worker now advances completed
  snapshot jobs through fenced extraction leases, atomically retains one strict result,
  classifies body-free retryable/terminal failures, and recovers cancellation or stale
  leases without re-reading the user thread. Runtime scheduling and memory sink writes
  remain deferred under #465. Refs #532.
- Hermes-style unattended skill-autosave **auto mode** (#355, opt-in via
  `CCC_SKILL_AUTOSAVE_MODE=auto` or the `skill-autosave.mode` state file;
  default `approve` keeps every existing node unchanged). New
  `claude/hooks/skill-review/autoinstall.sh` replaces the human approval gate
  with deterministic machine gates — secret scan (redaction pattern family,
  hard-fail), node-specific-fact scan (home/root paths, non-loopback IPs,
  user@host), dedup vs installed skills (never overwrites), and HARDLINE-style
  structure lint — then installs passing drafts into `~/.claude/skills/` with
  an `installed-by=autosave` ledger + in-dir marker, a daily install cap
  (`CCC_SKILL_AUTOSAVE_DAILY_CAP`, default 3), and a post-hoc (not approval)
  Telegram notice for installs and blocks. Gate failures are never dropped:
  drafts stay pending with a recorded reason for the normal human path. Both
  draft layers drive it (SessionEnd hook immediately, daily sweep as backstop);
  `/skill-suggest` gains the post-hoc role — `list` / `rollback <name>` /
  `rollback --all` (archive-only undo that refuses unmarked, hand-authored
  skills). Off-switch honored; template-repo skills remain PR-first.
  credential-redacted input with an explicit untrusted-content marker, recursive
  unknown-field rejection, bounded Honcho/Wiki/resume output, safe relative Wiki
  targets, directive/credential fail-closed gates, body-free diagnostics, and a
  checked-in JSON Schema. This source-only phase exposes `DistillBackend` but makes
  no provider call, journal transition, or sink mutation.
- Managed-nodes allowlist for owned-node writes (opt-in, fail-closed). Operator-owned
  `~/.claude/managed-nodes.allow` (override `CCC_MANAGED_NODES_ALLOW`) lists the remote
  hosts this node operates. For a Bash statement whose only remote reach (via
  ssh/scp/rsync/sftp/`systemctl -H`) is to a listed host, `guard.py` relaxes the
  blast-radius gates for that statement — secret/key deployment (`scp deploy.env node:`),
  remote cleanup (`ssh node "rm -rf /var/log/old"`), remote service config verbs
  (`ssh node "systemctl daemon-reload"`), and **reboot** of the host (`ssh node reboot`).
  Reboot-class (`reboot`/`shutdown -r`, recoverable) is also relaxed on the LOCAL node;
  the down-class (`poweroff`/`halt`/`shutdown` without `-r`) stays gated everywhere
  (incl. managed nodes) since a powered-off node stays offline unattended, and reboot of
  an unlisted host / interpreter-mediated forms stay gated. Fail-closed everywhere else:
  no allowlist → fleet-only baseline;
  an unlisted host → fully gated; curl/wget/nc excluded (secret-exfil keeps authority);
  review-gated classes (force-push to protected, history-rewrite, release, DB) never
  relaxed even via ssh; a local destructive op chained beside a managed remote op is
  judged on its own statement and denied. The allowlist is agent-write-gated
  (`managed-nodes-config`). Quote-aware statement splitting (a shlex-rewrite payoff) keeps
  a remote command chained inside quotes (`ssh node "a && b"`) intact as one managed
  statement. `guard.test.sh` grows managed-node/reboot/adversarial coverage;
  `docs/examples/managed-nodes.allow.example` documents the format. Refs #341, #452.
- Managed-services allowlist for local self-managed apps (opt-in, fail-closed).
  Operator-owned `~/.claude/managed-services.allow` (override `CCC_MANAGED_SERVICES_ALLOW`)
  lists the node's own non-fleet local units/containers/processes. `systemctl`/`service`/
  `pm2`/`docker`/`podman` lifecycle is relaxed when EVERY target of the command is listed;
  a mixed/unlisted target, targetless `daemon-reload`, Compose lifecycle other than the
  separately approved direct local detached `up`, a docker remote-daemon flag, and
  command-substitution targets stay gated, and `kubectl` is never relaxed — so
  `sshd`/`ufw`/`nginx` stay protected while the node's own apps become self-manageable.
  Trailing `.service` is tolerated in matching. Write-gated for agents
  (`managed-services-config`); `docs/examples/managed-services.allow.example` documents it.
- Fail-closed external-node memory isolation (#466):
  `CCC_NODE_ISOLATION_PROFILE=external` provides a higher-priority bridge-to-hook
  placement policy and PreToolUse Family-resource guard; `CCC_WIKI_MEMORY_ENABLED=0`
  disables Family Wiki injection, refresh, local
  indexing (including stale distill artifacts), extraction candidates, and queue
  writes while preserving built-in/local/Honcho/resume memory. Node-local
  `CCC_MEMORY_USER_LABEL` / `CCC_MEMORY_ASSISTANT_LABEL` replace hard-coded
  relationship identities without changing existing defaults.
- Tag-based versioning preparation for #251: `scripts/ccc-version.sh`, ccc-doctor
  harness-version reporting, fleet-matrix version extraction, release workflow,
  and CONTRIBUTING release policy. Actual tag/Release publishing remains a
  separate operator approval gate.

### Notes
- Future release tags should be `v0.MINOR.PATCH`. Historical changelog headings
  without a leading `v` are preserved as-is; the release workflow accepts either
  tagged (`v0.4.0`) or historical (`0.3.18`) headings when extracting notes.

### Fixed
- Codex assistant replies lost paragraph spacing in Telegram (turning the readable
  flags on changed nothing). Codex streams text as `item/agentMessage/delta` chunks
  joined with no separator (`"".join` in `project_chat_process`, and the streaming
  accumulator), and the `item/completed` boundary that ends each assistant message
  was dropped in the runtime — so consecutive messages fused (`…다.현재…`), unlike the
  Claude path which sources `msg.result` with its `\n\n` intact. Since the readable
  renderer only *widens existing* blank lines, it could not restore a break Codex
  never emitted. `core/codex_runtime.py` now emits a `\n\n` text delta on a completed
  `agentMessage`, gated by an `emitted_text` flag so the separator only follows real
  text, never leads, and an empty message cannot double it. It rides the existing
  delta stream, so both the non-streaming join and the streaming accumulator recover
  the boundary and the renderer can space paragraphs. Regression coverage in
  `tests/test_codex_runtime.py`.
- `ccc_doctor.py --json` stdout is now strictly machine-parseable (#404):
  `scripts/ccc_doctor.py --json` runs the whole diagnosis with the real stdout
  file descriptor redirected to stderr and writes the single JSON document to a
  preserved private copy of stdout. This structurally prevents a probe (or a
  descriptor-inheriting subprocess such as a Codex helper) from trailing
  non-JSON bytes after the report, so a strict `json.load` consumer no longer
  fails with `Extra data`. Probe diagnostics surface on stderr; exit-code
  semantics (0 for 정상/경고 only; 1 for 교정가능/수동필요) are documented in
  `--help` and the module docstring. Regression coverage in
  `scripts/ccc-doctor.test.sh` parses the Codex `--json` path repeatedly with
  `json.load` and proves the stdout guard diverts stray fd-1/print leaks to
  stderr.
- CodeQL/required-check drift (#350): Dependabot now groups the complete
  `github/codeql-action/*` family, CodeQL publishes the stable
  `codeql-python` context, and `.github/required-checks.json` plus regression
  tests bind all six desired `main` checks to explicit workflow job names.
  The CI governance runbook distinguishes runner infrastructure failures from
  source failures and documents the narrow post-merge protection update.
- Canonical provenance/update drift (#351): bridge install docs now clone
  `jinwon-int/ccc-node`; `bridge/start.sh --version` uses
  `scripts/ccc-version.sh`, and `--upgrade` validates the canonical origin,
  pins `main`, and delegates to `scripts/ccc-self-update.sh` while preserving
  its terminal exit code. Historical bridge/package versions no longer drive
  runtime update decisions.

Distill observability follow-up — closes #130, #133.

A2A mobile native worker first slice — refs #150.

Native worker accepts the single-shot patch bridge — refs #150, a2a-nexus #1020/#1021.

### Added
- `scripts/a2a_termux_native_worker.py` now accepts `claude-a2a-patch-bridge.mjs`
  (a2a-nexus #1021) for `OPENCLAW_BIN`/`A2A_OPENCLAW_ANALYSIS_BIN` as an
  intent-aware drop-in superset of the analysis bridge, and validates an opt-in
  `A2A_CLAUDE_CODE_PATCH_MODE=single-shot` (fail-closed if set without the patch
  bridge). `WORKER_METADATA_JSON` `adapter` must now match the wired bridge.
  Env example + `docs/a2a-claude-worker.md` document the single-shot path; new
  test cases cover the patch-bridge env, mode/bridge mismatch, and bad mode value.
- `scripts/a2a-termux-native-worker.sh` + Python checker: validates a
  systemd-style env file for running `a2a-broker-worker/dist/worker.js` under
  Termux native/glibc-runner Node, with fail-closed bridge metadata, local
  tunnel, and env-hygiene checks. `run` is explicit and no live cutover or
  restart is performed by default.
- `scripts/a2a-termux-native-worker.sh` now also owns the singleton
  SSH-tunnel + worker-respawn supervisor (`supervise`/`stop`/`status`
  subcommands) — canonical replacement for the hand-rolled
  `~/.hermes/scripts/native-worker-supervisor.sh` that gongyung and daegyo
  used to run. Wiki ND-1236: singleton via `flock -n` (second supervise
  exits rc=3), orphan-safe cleanup (`cleanup_orphans` sweeps parent=1 ssh
  on port 18790; `kill_tree` walks pgrep -P recursively; `sweep_lingering_ssh`
  is the belt-and-suspenders finalizer). Supervise inherits
  `A2A_TUNNEL_SSH_TARGET` and `A2A_TUNNEL_REMOTE` env keys.
- `scripts/a2a-termux-native-worker-health.sh` (new, cron-safe): read-only
  supervisor / tunnel / worker snapshot with optional `--self-heal` (spawns
  a supervisor via `setsid -f` when none is running) and a
  `--max-supervisors N` cap detector that flags the exact >1-supervisor
  pile-up that motivated ND-1236, matching BOTH the canonical script AND
  the legacy `native-worker-supervisor.sh` process name so a pre-migration
  node running both trips the check. Exit codes 0/2/3/4/5 are distinct so
  cron logs are self-explanatory; `--json` emits a single-line schema.v1
  summary for fleet log ingestion.
- `docs/examples/a2a-termux-native-worker.env.example` and
  `docs/a2a-claude-worker.md` native-Termux section documenting the PR-first
  mobile worker path.
- `scripts/validate-harness.sh`: OpenClaw runtime/bootstrap context-file guard
  for tracked `AGENTS.md`, `SOUL.md`, `USER.md`, `TOOLS.md`, `HEARTBEAT.md`,
  `IDENTITY.md`, and `.openclaw/**` paths.

### Changed
- `claude/hooks/distill.sh` (#130): the three `skip reason=…` log lines
  (`no-transcript`, `cwd-out-of-scope`, `too-few-turns`) now emit
  `trigger=$TRIGGER pid=$$` so `/distill stats` can attribute them to the
  correct trigger column instead of falling through to `unknown:`.
- `claude/skills/distill/SKILL.md` (#130): the stats awk now caches
  `pid → trigger` from `start trigger=… pid=…` lines (plus a parent→bg PID
  bridge from `spawned bg pid=…`) and falls back to that cache when a
  downstream line lacks an inline `trigger=` field. Truly historical
  orphan lines (no trigger, no pid) still bucket into `unknown:`.
- `claude/hooks/distill/wiki-queue.sh` (#133): replaced the title-only
  hash with `title_hash()`. Strategy A — if the title contains one or
  more `#NNN` tokens, the hash is determined by the sorted set of issue
  numbers (so `#82 ...`, `Issue #82: ...`, `이슈 #82: ...`, `... (#82) ...`
  all collapse). Strategy B — sigilless titles get aggressive
  normalization (lowercase, strip bilingual section prefixes with colon,
  strip space-bounded `r\d+` round tags, replace common punctuation with
  space, collapse whitespace). The `.seen` file format is unchanged — old
  rows live their 7-day TTL and roll off naturally.

### Tests
- `claude/hooks/distill/wiki-queue.test.sh` — new cases covering
  issue-anchored cluster collapse, multi-issue distinctness, sigilless
  variant dedup (round-tag + punctuation), section-prefix bilingual
  dedup, and a HOT-crossing chain proving the dedup signal now feeds
  the existing `#76` hot mechanism end-to-end.

## [0.3.18] — 2026-06-22

Distill Tier-1 follow-up bundle — closes #71, #72, #73 in one PR.

### Added
- `claude/hooks/distill/queue-drain.sh` (#71): SessionStart-backgrounded retry
  worker for `honcho-queue.jsonl`. Reads up to `CCC_DISTILL_DRAIN_BATCH`
  (default 20) entries per run, retries each with the same upsert-session +
  POST-messages sequence as `honcho-push.sh`. In-band `_attempts` counter
  on each line; entries that exceed `CCC_DISTILL_DRAIN_MAX_ATTEMPTS`
  (default 3) move to `honcho-queue.jsonl.dead` for manual review.
  Pre-flight `/health` probe (skips drain if Honcho is unreachable).
  Single-flight via `flock` so concurrent SessionStarts don't double-drain.
  Replayed messages carry `metadata.replay: true` and a `(replayed)` marker
  in content so they're identifiable in Honcho.

### Changed
- `claude/hooks/distill/extract.sh` (#72): timeout (ec=124) now triggers a
  one-shot retry path — rebuilds the transcript window with halved
  `MAX_TURNS` and `MAX_BYTES`, calls `claude -p` again with the existing
  `STRICT` system prompt. Transcript construction was factored into a
  `build_redacted()` function so both attempts share the same redact +
  byte-cap logic. JSON-drift retry path (#70) is preserved and now lives
  after the timeout-retry branch.
- `claude/hooks/distill.sh`, `distill/honcho-push.sh`, `distill/wiki-queue.sh`
  (#73): state-dir paths read from `CCC_STATE_DIR`
  (default `/root/.claude/state`) instead of being literal-hardcoded.
  `distill/honcho-push.sh` also reads `CCC_HONCHO_CFG`
  (default `/root/.hermes/honcho.json`) for non-root / alternate-install
  scenarios. Matches the pattern already used by `load-memory.sh`'s
  `CCC_MEMORY_CACHE_DIR` / `CCC_HOOK_DIR`.
- `claude/settings.base.json`: new SessionStart hook entry that fires
  `queue-drain.sh` in the background (`& 2>/dev/null`) so it never adds
  latency to startup.
- `setup.sh`: copies the new `claude/hooks/distill/queue-drain.sh` alongside
  the other distill sub-scripts; chmod glob already covers it.

### Verified (dungae)
- Empty queue path: `queue-drain.sh` returns immediately, no log noise.
- Loaded queue path: seeded a synthetic failed payload, ran drain,
  Honcho POST returned HTTP 201, queue file truncated to 0 lines, message
  visible in Honcho with `metadata.replay: true` and the `(replayed)` content
  prefix. DELETE 202 cleanup of the smoke session.
- LIVE manual distill on the working session: attempt 1 succeeded in ~75 s,
  no retry needed, 2 honcho facts + 1 wiki candidate.
- Concurrent natural SessionEnd from another cwd's session distilled
  successfully alongside (4 candidates added) — single-flight lock didn't
  interfere.

### Notes
- The `_attempts` field is added in-band to the JSON line on each retry
  failure. Old queue lines (pre-0.3.18) without this field default to 0,
  so they retry up to `MAX_ATTEMPTS` total — graceful migration.
- No plugin.json bump (drain runs in node-local SessionStart, not in the
  portable plugin surface).

## [0.3.17] — 2026-06-22

Follow-up to 0.3.15 — harden `distill/extract.sh` against Haiku occasionally
returning prose instead of strict JSON (observed once on a natural `SessionEnd`
trigger fired from a code-debugging session — fail-open, but worth recovering).

### Fixed
- `claude/hooks/distill/extract.sh`:
  - Stronger user-prompt output contract: explicit "first non-whitespace is `{`,
    last non-whitespace is `}`, no prose, no preamble, no fences" plus an empty
    schema fallback for trivial sessions.
  - New `--append-system-prompt` constraint (belt + suspenders) attached to the
    `claude -p` invocation, restating the strict-JSON contract at system level.
  - **Two-attempt strategy**: if attempt 1's response fails `jq` validation, the
    script retries once with an even more emphatic system prompt (`CRITICAL
    OUTPUT CONTRACT...`) instead of failing immediately. Most Haiku "prose drift"
    cases recover on this single strict retry.
  - On final failure, the first 1 KB of each attempt's raw response is logged to
    `distill.log` for debugging.

Live verified on the dungae node: trigger=manual, attempt 1 produced valid JSON
(no retry needed), honcho POST returned HTTP 201 with 2 facts, 1 wiki candidate
queued, pipeline completed in ~80 s.

## [0.3.16] — 2026-06-22

Follow-up to 0.3.15 — add operator-facing `/distill` skill for manual control of the
Session Distiller pipeline introduced in the previous release.

### Added
- `claude/skills/distill/SKILL.md`: dispatches on the slash-command argument:
  - (empty) / `manual` — fire `distill.sh manual` and wait (polling `distill.log` up to
    180 s) before reporting what was distilled.
  - `status` — non-mutating: print toggle state, last `distill-last.json` summary,
    last 5 `distill.log` lines, and the wiki-candidates queue size.
  - `dryrun` / `live` — toggle DRY-RUN mode; uses `mv` (not `rm`) so the
    `guard.sh` `rm-catastrophic` rule never trips.
  - `disable` / `enable` — toggle the OFF switch the same way.
- The skill is picked up by the existing `setup.sh` skills `cp -r` line; no
  `setup.sh` change required.

## [0.3.15] — 2026-06-22

Session Distiller — `PreCompact`/`SessionEnd` hook pipeline that distills the live transcript
via `claude -p --model haiku` (inherits parent OAuth, no `ANTHROPIC_API_KEY` needed) and
routes the result to **Honcho** (auto push of working/relational facts) + a **human-gated
wiki-candidates queue** (`~/.claude/state/wiki-candidates.md`) for durable wiki promotion via
the existing `wiki-record` skill. Closes the gap left by the Hermes consolidator after the
ccc-node harness moved to Claude Code, without re-bloating `MEMORY.md`/`USER.md`.

Design rationale and live-check evidence: seoyoon-family-wiki `pages/team/dungae/DECISIONS.md`
**[TM-1058]**, log **[LOG-1212]** / **[LOG-1220]**. Runbook sections: `pages/nodes/dungae/RUNBOOK.md`
**[ND-1059]** (overview), **[ND-1060]** (troubleshooting), **[ND-1061]** (`rm-catastrophic`
guard-bypass pattern for LIVE flip).

### Added
- `claude/hooks/distill.sh`: entry hook. Recursion-guarded
  (`CLAUDE_DISTILL_INFLIGHT=1`), off-switch (`~/.claude/state/distill.disabled`), dry-run
  (`~/.claude/state/distill.dryrun`), min-content gate, backgrounded so the foreground
  hook returns instantly; resolves its sub-script directory dynamically so the same file
  works in both standalone (`~/.claude/hooks/distill.sh`) and plugin
  (`${CLAUDE_PLUGIN_ROOT}/hooks/distill.sh`) install modes.
- `claude/hooks/distill/extract.sh`: pulls the last N user/assistant turns from
  `~/.claude/projects/<cwd-encoded>/<session-uuid>.jsonl`, applies a secret-regex redact
  pass on top of `redact.sh` patterns, invokes `claude -p --model haiku
  --no-session-persistence --output-format text`, validates the strict-JSON response, and
  tags it with `session_id`/`trigger`/`distilled_at` metadata.
- `claude/hooks/distill/honcho-push.sh`: upserts the Honcho session and POSTs distilled
  working/relational facts to `{baseUrl}/v3/workspaces/<ws>/sessions/<sid>/messages` as
  `peer_id: <aiPeer>`. Fail-open with retry-queue stub (`honcho-queue.jsonl`).
- `claude/hooks/distill/wiki-queue.sh`: appends durable wiki candidates to
  `~/.claude/state/wiki-candidates.md` with title-hash 7-day de-dup; auto-bootstraps the
  queue header on first run. No auto-PR (human-gated per [FW-03]).
- `claude/settings.base.json`: registers `distill.sh` on `PreCompact` (after `checkpoint.sh`)
  and `SessionEnd` (after `notify.sh`) for both standalone and plugin install modes.
- `claude/hooks/enforcement-overlay.json` + `claude/hooks/hooks.json`: register
  `distill.sh` on `SessionEnd` only. PreCompact is handled exclusively by `settings.base.json`
  (merged into `~/.claude/settings.json` by `setup.sh`).
- `claude/settings.base.json` env: `CLAUDE_DISTILL_TIMEOUT="180"` — bigger budget than the
  90 s default for transcripts that exceed Haiku's first-token latency on large sessions.
- `setup.sh`: copies `claude/hooks/distill.sh` and the `claude/hooks/distill/` directory
  into `~/.claude/hooks/`, and `chmod +x` covers both directories.

### Changed
- `claude/hooks/load-memory.sh`, `claude/hooks/load-tools.sh`, `claude/hooks/checkpoint.sh`,
  `claude/hooks/refresh-memory.sh`, `claude/hooks/evidence-gate.sh`: each gains a single
  guard line right after `set -uo pipefail`:
  ```
  [ -n "${CLAUDE_DISTILL_INFLIGHT:-}" ] && exit 0
  ```
  This prevents the child `claude -p` session spawned by the distiller from re-firing
  memory loads / cache refreshes / checkpoints / Stop-time evidence checks.

### Verified
- Guards: all six hooks (`load-memory`, `load-tools`, `checkpoint`, `refresh-memory`,
  `evidence-gate`, `distill`) exit 0 silently under `CLAUDE_DISTILL_INFLIGHT=1`.
- Live Honcho POST: `ensure-session` returned HTTP 201, message POST returned HTTP 201,
  read-back confirmed peer/content/metadata round-trip, DELETE 202 cleanup.
- LIVE end-to-end manual run: `claude -p` Haiku call ~28 s, valid JSON parsed,
  2 wiki candidates auto-queued (later promoted to RUNBOOK [ND-1059..1061] in Wiki PR
  jinwon-int/seoyoon-family-wiki#1916).

## [0.3.14] — 2026-06-21

Bridge — extend `CCC_TELEGRAM_PART_HEADERS` to the entity-renderer path so multi-chunk
responses actually get a `k/N` marker under the default config (GitHub issue #34 follow-up).

### Fixed
- `bridge/core/streaming.py`: previously, `apply_part_headers` only ran on the MarkdownV2
  fallback path. With both `CCC_TELEGRAM_ENTITY_RENDERER` and `CCC_TELEGRAM_PART_HEADERS`
  default-on (slices 4 & 5), the entity path returned first and emitted multi-chunk
  responses with no part marker. The `PART_HEADER_RESERVE` headroom is now applied to the
  split limit for both renderers, and entity chunks pass through `apply_part_headers`
  before send.

### Added
- `bridge/utils/tg_entities.py`: `apply_part_headers(chunks)` — entity-path counterpart to
  `tg_readable.apply_part_headers`. Prepends `"k/N\n"` to each chunk text and emits a bold
  `MessageEntity` over the `k/N` digits (no `parse_mode` is set in the entity path, so
  asterisks would otherwise render as literal text). Existing entity offsets are shifted
  by the UTF-16 length of the prefix.
- `bridge/tests/test_tg_entities.py`: unit coverage for single/empty/multi-chunk behavior,
  offset shifting, and UTF-16-safe ASCII marker length.
- `bridge/tests/test_streaming.py`: integration test — a >TELEGRAM_LIMIT draft on the
  entity path lands as multiple bubbles, each starting with `k/N\n` and carrying a bold
  marker `MessageEntity`.

## [0.3.13] — 2026-06-21

Guard — narrow Telegram bridge restart carve-out for issue #34 slice 4 canary operations.

### Changed
- `claude/hooks/guard.sh`: allow the low-risk local `ccc-telegram-bridge` restart path
  (`.service` suffix optional) while preserving approval gates for broker/Gateway/A2A worker
  and other bridge service controls discovered during issue #34 canary operations.

### Added
- `claude/hooks/guard.test.sh`: acceptance coverage for allowed `ccc-telegram-bridge`
  restarts and denied A2A/worker/broker service controls.

## [0.3.12] — 2026-06-21

Fix — setup.sh did not install evidence-gate.sh (added in 0.3.8 but omitted from the
install list), so a real install referenced a Stop hook that wasn't on disk.

### Fixed
- `setup.sh`: copy `claude/hooks/evidence-gate.sh` into `~/.claude/hooks/` alongside the
  other portable hooks.
- `scripts/validate-harness.sh`: new check — every hook referenced by settings/overlay must
  also be installed by `setup.sh` (catches referenced-but-not-installed hooks at CI time).

## [0.3.11] — 2026-06-21

Permissions model — document the allow-all + fail-closed-hook decision (#13 item #3).

### Changed
- `claude/hooks/RISK-PROFILES.md`: add a "Permissions vs hook enforcement" decision
  section. Audit analysis (~1k tool calls) shows Bash usage is overwhelmingly
  compound/multi-line, which prefix-matched permission entries (`Bash(cmd:*)`) cannot
  describe — a per-command allowlist would over-block autonomous A2A/cron/headless runs.
  **Decision:** keep the broad `Bash(*)` allow and rely on `guard.sh` (regex, full-command,
  fail-closed) as the real Fresh-Approval enforcement; #13 item #3's "replace `Bash(*)`
  allow-all" is **superseded** for this node. No code/permission change — documents the
  existing, intentional model.

## [0.3.10] — 2026-06-21

Guard — relax the force-push gate for a developer's own feature branches (operator-approved).

### Changed
- `claude/hooks/guard.sh`: a *single explicit* `git push --force`/`-f`/`--force-with-lease`
  (or `+refspec`) to a **non-protected feature branch** now proceeds autonomously instead of
  being review-gated — it only rewrites that branch's own history, not shared/published state.
  The gate still **DENIES** (fail-closed) when the destination is a protected branch
  (`main`/`master`/`develop`/`release*`/`hotfix/*`/`prod`/`production`/`stable`), is
  ambiguous/bare (no explicit dst, `HEAD`, current branch), uses multiple refspecs, or is part
  of a compound/chained command. Destination is parsed from the command's positional args;
  when it can't be parsed unambiguously, the push is denied.
- `claude/hooks/RISK-PROFILES.md`: document the relaxation under `operator_review_gated`.

### Added
- `claude/hooks/guard.test.sh`: allow/deny cases for the relaxation (feature-branch allow;
  protected/ambiguous/multi/compound deny), and made the suite **hermetic** by stripping any
  ambient `CCC_ALLOW_GATED` (which would otherwise turn every gated case into a false "allow").

## [0.3.9] — 2026-06-21

Self-update skill — safe harness drift control (issue #13 Tier 2, item #16).

### Added
- `claude/skills/self-update/`: a skill that updates a node's installed harness
  (`~/.claude`) to ccc-node latest. `check.sh` is **read-only** drift detection
  (fetch + commits/files/CHANGELOG delta vs origin/main). Applying is **approval-gated**
  and routed through `setup.sh` (auto-snapshot to `~/.claude/backups/`), validated with
  `scripts/validate-harness.sh`, with an explicit rollback path. SKILL.md documents that
  node identity (CLAUDE.md, memories, honcho.json) is preserved by setup.sh's `seed()`
  and that the Telegram bridge is out of scope.

## [0.3.8] — 2026-06-21

Evidence gate — "evidence before declaring" Stop hook (issue #13 Tier 1.5, item #8).

### Added
- `claude/hooks/evidence-gate.sh`: opt-in (`CCC_EVIDENCE_GATE=1`) Stop hook. If the
  current session changed files (Write/Edit/MultiEdit/NotebookEdit) but the audit log
  shows no verification activity (tests / `--dry-run` / `--check` / `git diff`·`status` /
  CI checks), it blocks the stop **once** and asks for evidence. Loop-safe
  (`stop_hook_active` passes through), session-scoped, fail-open. Off by default.
- `claude/hooks/audit.sh`: record `session_id` so the gate can scope to the current
  session.
- Wired the gate into `Stop` in both `claude/hooks/hooks.json` and
  `claude/hooks/enforcement-overlay.json` (parity preserved); 6 new tests in
  `observability.test.sh` (23/23 pass).

## [0.3.7] — 2026-06-21

Harness settings — pin two operational `settings.json` keys (issue #13 Tier 3).

### Added
- `claude/settings.base.json`: `includeCoAuthoredBy: true` (keep the `Co-authored-by`
  trailer on Claude-made commits, matching the gh-pr-flow convention) and
  `cleanupPeriodDays: 30` (explicit chat/transcript retention period). First slice of
  the #13 harness-maturity roadmap's Tier 3 settings keys; the `model` pin is
  intentionally deferred (operational impact, decided separately).

## [0.3.6] — 2026-06-20

Telegram rendering — fix the MarkdownV2 path silently dropping long/symbol-dense messages
(and tables) to plain text. Follow-up to 0.3.4.

### Fixed
- MarkdownV2 escaping expands text ~1.2x (more for tables/symbol-dense content), so a
  sub-limit raw chunk could exceed Telegram's 4096-char limit once escaped and was dropped to
  **plain text — losing all formatting**. Both delivery paths now convert to MarkdownV2 **first**
  and split on entity-safe boundaries with `tg_md.split_markdownv2`, instead of splitting raw and
  hoping the escaped form fits.
  - `bridge/core/bot.py`: `_deliver_markdown` converts the whole message then splits the
    MarkdownV2 (removes the fragile raw-3500 headroom heuristic; per-part plain fallback only on
    the rare `BadRequest`).
  - `bridge/core/streaming.py`: `finalize_draft` upgrades the draft to the first MarkdownV2 chunk
    and emits the overflow as follow-up MarkdownV2 messages, instead of dropping the whole draft to
    plain when the escaped form exceeds the limit.
- `bridge/core/streaming.py`: `_find_split_boundary` no longer cuts through a fenced code block or
  a contiguous pipe table when overflowing between draft messages (new `_avoid_block_split` guard,
  floored at `max_length // 2`), so a table renders as one block instead of two broken halves.

### Changed
- `bridge/tests/test_streaming.py`: fixtures accept `parse_mode` (mirrors the real telegram Bot
  signature); added regression tests for overflow splitting and the block-boundary guard.

## [0.3.5] — 2026-06-20

### Fixed
- Telegram bridge no longer surfaces "❌ Internal error: Message is not modified..." to the
  chat. Telegram rejects no-op edits (identical text + reply markup) with a harmless 400; the
  streaming draft path already swallowed it, but inline-button / callback edit paths
  (`query.edit_message_text(...)`) did not, so the exception reached the global error handler and
  was posted to the user. `_error_handler` now detects this case and logs it quietly. New
  `bridge/utils/tg_errors.py` (`is_not_modified`) + `bridge/tests/test_tg_errors.py`.

## [0.3.4] — 2026-06-20

Telegram rendering — make tables and special characters display correctly instead of
falling back to plain text.

### Added
- `bridge/utils/tg_md.py`: renders standard Markdown to Telegram **MarkdownV2** via
  `telegramify-markdown` — GFM pipe tables become aligned fixed-width **code blocks** (a real
  table on mobile), and reserved special characters (`_ * [ ] ( ) ~ \` > # + - = | { } . !`) are
  escaped correctly so messages no longer hit `BadRequest` and drop to plain text. Decorative
  heading emojis are stripped (structure kept via bold). Degrades gracefully (returns `None`) when
  the library is absent so callers keep the legacy path. New dep: `telegramify-markdown>=0.5.0`.
- `bridge/tests/test_tg_md.py`.

### Changed
- `bridge/core/bot.py`: `_reply_smart` / `_send_smart` now route text through a shared
  `_deliver_markdown` helper that renders MarkdownV2 (per-chunk plain-text fallback on parse
  error). HTML callers (`/skills` listing) keep HTML; if telegramify is unavailable the legacy
  `wrap_markdown_tables` + Markdown path is used.
- `bridge/core/streaming.py`: `finalize_draft` upgrades the streamed message to MarkdownV2 on
  finalize (live drafts stay plain), so streamed responses also render tables/formatting. Any
  parse/length edge case falls back to the original plain text — delivery is never lost.

## [0.3.3] — 2026-06-20

Node onboarding hardening — closes the P2–P4 gaps found bringing up `soonwook`/vps6 standalone
(issue #25). P1 shipped in #24, P5 in #27.

### Added
- **P2 — Linux reboot-persistence for the Telegram bridge.** `bridge/start.sh` gains
  `--install-systemd` / `--uninstall-systemd`. Run as root it writes a system unit to
  `/etc/systemd/system/ccc-telegram-bridge.service` and `systemctl enable --now`s it; run as a
  normal user it installs a `systemctl --user` unit. The unit runs the bridge in the foreground
  under systemd supervision (`Restart=on-failure`); name overridable via `BRIDGE_SERVICE_NAME`.
  No more hand-written units (cf. the manual `ccc-telegram-bridge.service` on soonwook).
- **P4 — node-identity seeding.** `setup.sh` accepts `--node`, `--display`, `--slot`,
  `--fleet-role`, `--lang`, `--user-name`, `--user-gh`, `--user-tz`, `--user-context` and
  substitutes the matching `<PLACEHOLDER>` tokens in freshly-seeded `CLAUDE.md` / `MEMORY.md` /
  `USER.md`. Omitted tokens are left intact for manual editing; existing files are never rewritten.

### Changed
- **P3 — `setup.sh` no longer overwrites `~/.claude` without a restore point.** Before clobbering
  `settings.json`, `settings.local.json`, and the hook/output-style/agent/command/skill dirs it
  tars them to `~/.claude/backups/ccc-node-setup-<ts>.tar.gz` (credentials excluded). Skip with
  `--no-backup`.
- `bridge/README.md`: documents Linux systemd install and lists Linux under Platform Support.

## [0.3.2] — 2026-06-20

A2A Claude Code worker lane docs — capture the `soonwook` follow-up conversion and remove a
few `nosuk`-only labels from portable harness messages.

### Added
- `docs/a2a-claude-worker.md`: documents the poller-service vs analysis-backend split for A2A
  lanes where `a2a-hermes-worker` remains the systemd poller name but `OPENCLAW_BIN` /
  `A2A_OPENCLAW_ANALYSIS_BIN` point at `claude-a2a-analysis-bridge.mjs` and broker metadata
  reports `runtime=claude-code`.
- `/a2a-claim` and `CLAUDE.md.template` now explicitly warn workers to classify A2A runtime from
  live env + broker metadata instead of service name.

### Changed
- Session memory status messages and injected heading are now node-generic (`CCC_NODE`,
  `/root/.claude/state/node.txt`, or hostname) instead of hard-coded `nosuk`.

## [0.3.1] — 2026-06-20

Plugin-mode install — resolve portable-hook double-firing between `setup.sh` and the plugin.

### Changed
- **Single owner per portable hook.** `settings.json` and an enabled plugin both register hooks and Claude Code does not de-duplicate them, so a node running both would fire guard/audit/redact/notify **twice**. `setup.sh` now composes `settings.json` from two sources and you pick one owner per node:
  - `claude/settings.base.json` — node-local hooks (SessionStart/Pre+PostCompact) + statusLine + outputStyle, always installed.
  - `claude/hooks/enforcement-overlay.json` — the portable hooks (guard/audit/redact/notify), absolute paths.
  - `./setup.sh` (standalone, default): merges base + overlay → `settings.json` owns everything.
  - `./setup.sh --with-plugin`: installs lean settings (base only); the **plugin** owns the portable hooks.
- The static `claude/settings.json` is removed; it is now generated at install (single source of truth, no drift).
- Validator: base/overlay hook events must be disjoint; the overlay must stay equivalent to the plugin's `hooks/hooks.json` (same events/matchers/script basenames, modulo the `${CLAUDE_PLUGIN_ROOT}` vs `/root/.claude` path prefix) so both modes enforce identically; the rendered standalone settings is validated.

### Notes
- Reference/bootstrap nodes (e.g. nosuk) stay **standalone**; plugin mode is for nodes that consume ccc-node via the marketplace. Mixing modes on one node is what double-fires — don't enable the plugin on a standalone install.

## [0.3.0] — 2026-06-20

Tier 1.5 follow-up — Telegram push delivery (token-isolated, owner-only, opt-in).

### Added
- **Bridge push notifier** (`bridge/core/push_notifier.py`): a background task in the Telegram bridge that delivers Claude Code lifecycle notifications to the **owner only**, decoupled from the hook via a filesystem spool. The bot **token never leaves the bridge** — the hook writes summaries, the bridge sends them. Owner target = `CCC_PUSH_CHAT_ID` or the sole `ALLOWED_USER_IDS`. Rate-limited, deduplicated, best-effort (delivery failure never crashes the bot). **Disabled by default** (`CCC_PUSH_ENABLED`); merging/restarting is a no-op until an operator opts in.
- **notify hook spool** (`claude/hooks/notify.sh`): with `CCC_NOTIFY_TELEGRAM=1`, Notification/Stop events also write a short, **redacted** summary (token-shaped runs masked, length-capped) into `~/.claude/state/telegram-spool`. Off by default; never touches the bot token.
- Config (`bridge/utils/config.py`): `CCC_PUSH_ENABLED` / `CCC_PUSH_CHAT_ID` / `CCC_PUSH_SPOOL` / `CCC_PUSH_POLL_INTERVAL` / `CCC_PUSH_MAX_PER_MINUTE`, documented in `bridge/.env.example`.
- Tests: `bridge/tests/test_push_notifier.py` (11 cases — disabled-by-default, owner target resolution, dedup, rate-limit, retry-on-failure, malformed-archive, format); observability suite +4 (spool off-by-default, opt-in, redaction, node label) → 17/17.

### Approval boundary
- Telegram delivery is an outbound provider send. It stays **opt-in + owner-only + token-isolated** by construction; first live activation (set `CCC_PUSH_*`, restart the bridge) remains a separate, explicitly-approved step.

## [0.2.0] — 2026-06-20

Tier 3 — presentation & headless surface.

### Added
- **Status line** (`claude/hooks/statusline.sh`): one-line at-a-glance bar — node · model · git branch+dirty · context % (color-coded: green/amber/red) · `⚠200k` token warning · session cost · A2A task marker · active output style. Reads Claude Code's stdin session JSON; degrades gracefully on empty/garbage input. Wired via the node-local `settings.json` `statusLine` field (the main status line is not applied from a plugin's `settings.json`).
- **Output style** (`claude/output-styles/ccc-report.md`): Korean structured-reporting default — 확정/변경/리스크/다음 절 구분, 진행 내레이션(짧은 분리 메시지), 번호형 질문, Fresh-Approval 경계, secret 비노출. `keep-coding-instructions: true` (coding behaviour unchanged). Ships via the plugin's `output-styles/` and is activated through `settings.json` `outputStyle: "ccc-report"`.
- **Headless runner** (`claude/headless.sh`): `claude -p` wrapper for cron / A2A / CI — JSON output, read-only tool baseline (override via `CCC_ALLOWED_TOOLS`/`CCC_PERMISSION_MODE`), stdin piping, session+cost logging. Guard enforcement still applies (non-`--bare`).
- Validator coverage: statusline smoke (sample + empty input), `settings.json` statusLine/outputStyle wiring resolves to shipped files, output-style frontmatter, headless/statusline `bash -n` + shellcheck.

### Notes
- Plugin `details` inventory does not list output styles as a category, but `output-styles/ccc-report.md` ships at the plugin root and loads when the plugin is enabled (verified by isolated install).

## [0.1.1] — 2026-06-20

### Fixed
- **Plugin now actually loads.** The 0.1.0 manifest passed `claude plugin validate` but failed at install time (`Status: ✘ failed to load`). Two distinct defects, both confirmed by a real isolated install on Claude Code 2.1.183:
  1. `plugin.json` referenced `./hooks/hooks.json` in its `hooks` field, but `hooks/hooks.json` is auto-loaded — the duplicate reference aborted the whole plugin load.
  2. `agents`/`commands` custom-path **arrays** (`./claude/...`) are schema-valid but silently load **0** components in this CLI; only default-location discovery is honoured.
- **Fix**: the marketplace entry now points the plugin root at the existing component tree via `source: "./claude"`. The manifest moves to `claude/.claude-plugin/plugin.json` with **no path fields** (agents/commands/skills/hooks auto-discovered), and the hook config moves to `claude/hooks/hooks.json` with `${CLAUDE_PLUGIN_ROOT}/hooks/*.sh` paths. No `claude/` restructure; `setup.sh` is unaffected.
- Verified real install: `Status: ✔ enabled` — Skills 7 (incl. 3 commands), Agents 4, Hooks 6, all hook scripts resolve.
- **Validator hardened** (`scripts/validate-harness.sh`): now resolves every `${CLAUDE_PLUGIN_ROOT}` hook path to an on-disk script, rejects silent-load path fields, asserts `source: "./claude"`, and runs `claude plugin validate` when the CLI is present — the checks that would have caught 0.1.0.

## [0.1.0] — 2026-06-20

First versioned/packaged release. Installable as a Claude Code **plugin** (`/plugin marketplace add jinwon-int/ccc-node` → `/plugin install ccc-node@ccc-node`) in addition to the existing `setup.sh` bootstrap.

### Added
- **Plugin packaging**: `.claude-plugin/plugin.json` manifest + `.claude-plugin/marketplace.json` catalog + `hooks/hooks.json` (enforcement + observability hooks via `${CLAUDE_PLUGIN_ROOT}`). Packages the node-agnostic surface (skills, slash commands, A2A agents, guard/audit/redact/notify hooks).
- **Tier 1 enforcement** — `guard.sh` PreToolUse fail-closed guard for the Fresh-Approval set, with `CCC_ALLOW_GATED=1` operator escape hatch; risk-profile mapping (`RISK-PROFILES.md`); `permissions.deny`/`ask`.
- **Tier 1.5 observability** — `audit.sh` (PostToolUse, secret-redacted JSONL), `redact.sh` (UserPromptSubmit secret-awareness), `notify.sh` (Notification/Stop/SessionEnd; approval-needed log + working-state archive).
- **Tier 2** — harness CI (`scripts/validate-harness.sh` + `.github/workflows/ci.yml`); slash commands `/node-status`, `/a2a-claim`, `/wiki-log`.
- Skills: `wiki-record`, `mcp-add`, `skill-suggest`, `gh-pr-flow`.
- A2A worker sub-agent roster: `a2a-explorer`, `a2a-researcher`, `a2a-implementer`, `a2a-verifier`.

### Notes
- **Node-local memory bootstrap** (SessionStart/PostCompact memory injection, working-state checkpoint) stays in `setup.sh` — it is inherently node-specific and not part of the portable plugin.
- Two install paths coexist: plugin (portable surface) + `setup.sh` (memory bootstrap + node templates).
- `scripts/bridge-watchdog.sh` serializes its down-detect → start critical
  section on an exclusive flock (#970). A dependency build longer than one
  tick no longer accumulates concurrent `start.sh`/`dependency_bootstrap`
  runs (cargo "Text file busy"); a tick that finds a start in flight skips.
- Termux/Android Rust toolchain is now a setup-managed prerequisite (#968):
  `setup.sh` installs `rust` + `rust-std-aarch64-linux-android` via `pkg` (or
  fails loudly with the exact line), and `dependency_bootstrap.py` warns
  upfront when cargo is absent and names it as the likely cause of a
  hash-locked build failure instead of a maturin backtrace.
