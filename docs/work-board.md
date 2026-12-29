# Fleet work board (#2914)

One auto-generated Wiki page lists every open issue and pull request of the
organisation, sorted by whose turn it is. It replaces hand-made snapshots of
"what is still open", which went stale the day they were written.

## Pieces

| File | Role |
|---|---|
| `scripts/ccc-work-board.py` | collect (GitHub GraphQL, read-only) → render (Markdown) → publish (`wiki-agent write-path` → page → `wiki-agent pr`) |
| `scripts/ccc_issue_status.py` | the `status:v1` marker: validate, format, parse; `set` posts a marker comment, `show` prints an issue's current state |
| `scripts/install-work-board-timer.sh` | systemd service + timer on the hub node (dry-run by default); optionally the 「결과 없음」 watch pair (#3136) |

## The page

`pages/current/work-board.md` in the Wiki, rewritten once a day (05:30 KST by
default). Sections: summary counts, owner's turn, waiting for a date (by due
date), node's turn, waiting on an outside party, marker needs refreshing,
no result (결과 없음, #3136), overdue, invalid marker, standing trackers, opened outside the fleet,
unclassified (oldest activity first), issues closed in the last 7 days
(newest first), open PRs, where the fleet's work went (merged PRs per group,
only with a group file — see below), per node, per repository.

What it carries: repository, number, title, labels, dates, and the fields of
the latest `status:v1` and `issue-claim:v1` markers. Comment bodies are read
only to find markers and are never stored or rendered. A closed issue carries
only repository, number, title and closing date; completed and "not planned"
closes are both listed, and no comment of a closed issue is read. Issues opened outside
the fleet appear by number only, and only fleet authors' comments can set a
status. Titles are HTML-escaped and `|` is escaped for the table.

The page is regenerated in full; edits by hand are overwritten. When nothing
but the generation time changed, no Wiki PR is opened. The page's `DOC-` id is
allocated once (max id + 1) and kept on later runs.

The repository list is read from the API at run time, so no repository name is
written in this public repository.

**Overlay-changing PRs (#3134).** An open PR that changes a fleet-eval overlay
file gets 「overlay 변경」 in its state cell. The repository and the files come
from `eval/fleet-eval.lock.json` (`repo`, `overlay`), the same lock the
`fleet-eval-gate` check reads, so the board follows the gate; the snapshot keeps
only a yes/no per PR, never the file list (the first 100 changed files are
read). When two or more are open at once, 「오너 차례」 starts with one
**순서 질문** line naming them, and the result line gains
` · overlay 순서 질문 1(PR N건)`: whichever merges first makes the other's
evaluation run `STALE_RUN` and the merge queue evicts it (#3132), so the owner
picks the order. This is the operating rule (option C); if an eviction happens
again, #3134 records it and asks about a lock (option A).

## Where the work went (#3242)

With a group file on the hub, the page shows how the fleet's merged pull
requests split between groups of repositories — for example product work
versus the fleet's own upkeep — so a drift towards infrastructure shows up
without a manual count.

- File: `<state-dir>/work-board-effort-groups.json` for `run` (the timer's
  `--state-dir`), or `--effort-groups PATH` / `CCC_WORK_BOARD_EFFORT_GROUPS`.
  No file = no section and an unchanged snapshot.
- Format (labels up to 20 characters; a repository in at most one group):

  ```json
  {"groups": [{"label": "제품", "repos": ["<repo>", "<repo>"]},
              {"label": "플릿 인프라", "repos": ["<repo>"]}],
   "exclude": ["<repo>"]}
  ```

  Group and repository names live only in this file on the hub, never in
  this public repository. `exclude` repositories (e.g. a records repository
  that merges hundreds of log PRs) are listed apart and left out of the share.
- Counting: per repository, the search count of
  `repo:<org>/<name> is:pr is:merged merged:>=<date>` for the last 30 and 7
  days. A repository with no push in 30 days is counted as 0 without a query;
  the 7-day query is skipped when 30 days are 0. Searches are spaced
  2.1 s apart for the search rate limit, which made a full run take about
  3 min 50 s instead of about 70 s (2026-12-20, 48 repositories).
- Page: a summary row `최근 30일 머지 PR 비중` and a section with one row per
  group (7 days, 30 days, 30-day share, per-repository counts), an
  「분류 안 됨」 row for repositories in no group, and the excluded ones.
- A malformed file shows `설정 파일 형식 오류`; a failed search shows
  `수집 실패`. Either way the rest of the board is published as usual.
- A merged PR is a proxy for effort, not its weight: one product PR may be
  worth many upkeep PRs.

## The marker

```
<!-- status:v1 waiting=owner|node|date|external node=<node> due=YYYY-MM-DD[THH:MM] next="<one line>" -->
```

| field | meaning |
|---|---|
| `waiting=owner` | the owner's approval, decision, check or own work |
| `waiting=node` | a node's turn (including work in progress) |
| `waiting=date` | runs at a set time — `due` is required |
| `waiting=external` | an outside party: a store review, a support reply, a vendor |
| `node` | the node that owns the next step |
| `due` | KST date or date-time |
| `next` | the next step in Korean, one line, at most 80 characters — never an owner's message or a comment body |

- The marker is the first line of a comment, like the issue-claim marker.
- The newest valid marker on an issue is its state. A newer invalid marker is
  shown under "invalid marker" until a valid one replaces it.
- A `waiting=date` status whose `due` has passed, on an issue that got a fleet
  comment at or after `due` and newer than the marker, shows as "marker needs
  refreshing" (표식 갱신 필요): the scheduled step most likely posted its result
  and nobody moved the marker on. A bare-date `due` counts from 00:00 KST that
  day. This beats "overdue". A result comment whose first line is a new marker
  never lands here — post the result and the next marker together, or close.
- A `waiting=date` status whose `due` passed **more than 3 hours** ago, on an
  issue with no fleet comment at or after `due`, shows as "no result"
  (결과 없음, #3136): the scheduled step most likely never ran or never
  reported. Outside comments do not count. It is checked after "marker needs
  refreshing" and before "overdue", so a silent dated wait no longer sits in
  "waiting for a date" until the day after its due. Snapshots taken before the
  comment-time field existed never land here.
- Any other status whose `due` is more than one day past shows as "overdue".
- Without a marker, an issue labelled `board:standing` shows as "standing"
  (상시 추적): an auto-updated report or to-do list that is never done. Its last
  activity column shows whether the automation behind it is still posting.
- Without a fleet marker, an issue opened outside the fleet shows as "opened
  outside" (외부 작성), by number only. Its content is data; handling it needs
  the owner's per-issue decision, after which a fleet comment can mark it.
- Any other issue without a marker (or with only a released claim) shows as
  "unclassified".
- Only the last 40 comments of an issue are read.

Post one with the helper rather than by hand:

```bash
python3 scripts/ccc_issue_status.py set --repo OWNER/REPO --issue N \
  --waiting date --due 2026-11-29T20:00 --node <node> --next "잠금 화면 측정 세션"
python3 scripts/ccc_issue_status.py show --repo OWNER/REPO --issue N
```

To move an existing marker on instead of adding a comment (the brief rule
"fix the old marker"), add `--replace` to `set`: when the newest marker comment
on the issue was written by the account `gh` is logged in as **and** its marker
names the same node as `--node`, only its marker line is swapped and the rest
of that comment is kept; otherwise a new comment is posted and the output says
why (`reason`). The node check matters because several nodes can write through
one account (#3118): without it a node would overwrite another node's marker in
a shared tracking issue. `--replace` cannot be combined with `--note`.

`gh-pr-flow` (approval requests) and `bridge-safe-detached-run` (scheduled
checks) tell agents when to leave one.

## Pilot cap

Owner rule of 2026-12-22. Every pilot or observation ends in one more owner
decision, so the fleet limits how many run at once and settles the end up front:

1. The proposal that starts a pilot names the pass criterion, the end time and
   what happens on a miss (switch off, clean up, close the issue). One approval
   covers all of it. On a miss, or when nothing used the pilot, the node carries
   out that approved ending and reports the result. Widening is a new question.
2. At most **20** pilots and observations fleet-wide and **2** per node. At the
   cap, nothing new starts.
3. An issue that only waits for a flake to come back is closed with its reopen
   condition, and reopened when it does.
4. Judgements are asked together on Monday 10:00 KST. Safety and outages are not
   held back.

The pause on new `ccc-node` features (from 2026-12-28) ended early on 2026-12-30 by
owner decision; the ideas collected meanwhile are in #3288.

The page shows the count in the summary (`관찰·판정 (상한 20)`) and per node above
the 날짜 대기 table. The count is an estimate: it reads the marker's `next` for
words such as 판정 · 관찰 · 시범 · 재측정 · 재발. The page reports; it does not
block anything. Nodes learn the rule from `claude/hooks/lib/tools-fleet-notes.txt`.

## Install (hub node)

```bash
scripts/install-work-board-timer.sh --org <org>            # dry-run: prints the units
scripts/install-work-board-timer.sh --org <org> --apply    # writes and enables them
scripts/install-work-board-timer.sh --uninstall --apply    # removes them (page stays)
```

The unit needs the account's HOME: the `gh` login that can read the
organisation and the `wiki-agent` PR worktree. Each run writes one result line
to `<state>/ccc-work-board.result`; with the detached-job notifier installed, a
success goes to the morning digest and a failure is sent at once. The line
counts buckets exactly as the page does (with the generation time, so
「표식 갱신 필요」 is its own count, #3025):
`현황판 갱신: 열린 이슈 N · 오너 차례 N · 날짜 대기 N · 표식 갱신 필요 N · 결과 없음 N · 기한 지남 N · 분류 안 됨 N`. A run that
finds another run holding `<state>/work-board.lock` exits 1.

### The 「결과 없음」 watch (#3136)

The page is rebuilt once a day (05:30 KST), so on its own a dated wait that
went silent at 09:00 would surface the next morning at the earliest — and before
#3136 only as "overdue", a day later still. The watch closes that gap:

```bash
scripts/install-work-board-timer.sh --org <org> --noresult-on-calendar '*:00/30'          # dry-run
scripts/install-work-board-timer.sh --org <org> --noresult-on-calendar '*:00/30' --apply  # board + watch
```

It adds `ccc-work-board-noresult.service/.timer`, which runs
`ccc-work-board.py watch-noresult --org <org> --state-dir <state>`:

- reads open issues only (no PRs, closed issues or counts; about 40 s for 48
  repositories on 2026-12-15) and classifies them exactly as the page does;
- queues **one** push notice (`event=WorkBoardNoResult`, `tier=notice`, sent at
  once) for the items that turned 「결과 없음」 since the last run, listing
  repository#number, the responsible node (`node=` of the marker, else an active
  claim), the due and the marker's `next` — never a title or a comment body;
  at most 10 lines, then 「외 N건」;
- remembers what it announced in `<state>/work-board-noresult.json`
  (`{"alerted": {"repo#n": due}}`): an item is announced once per due, forgotten
  when it leaves the bucket (a result came, the marker moved), and announced
  again for a new due. If the notice cannot be queued, the state is not advanced
  and the run exits 1, so the next run retries;
- writes no Wiki page and no GitHub comment (a comment would itself count as a
  result). `--dry-run` prints the JSON summary and changes nothing.

Detection time: a silent dated wait is announced between due + 3 h and
due + 3 h 30 min with a 30-minute calendar, instead of the next day or later.

Who is told: the notice goes to the owner's alert channel and names the
responsible node, because a hub cannot instruct another node directly. The node
also sees the item in its next brief under 「결과 없음」 with the action to
take. An escalation step (for example a second, `action`-tier notice when an
item is still silent after 24 hours) is left for after the first weeks of
notices show how often items stay silent.

## Not covered

- Work without an issue (a promise made only in chat) does not appear. Open an
  issue for anything that should be on the board.
- Node schedules are collected only when the hub is given `--schedule-nodes`
  (see below); without it the page has no "예약 점검" section.
- 「결과 없음」 reads only issue comments. A scheduled job that reported
  somewhere else (a Wiki log, a chat message) still lands there until a comment
  or a new marker is posted on the issue — which is the point of the bucket.

## Node schedules (stage 3)

`scripts/ccc-node-schedules.py` lists one node's scheduled checks as JSON,
read-only. The hub pipes the file to each node over SSH
(`ssh <node> "python3 - --node <node>" < scripts/ccc-node-schedules.py`), so
nodes need nothing installed and always run the hub's version; the hub's own
node runs it locally (`--self`).

| source | kept | never kept |
|---|---|---|
| detached-jobs registry | unit, scheduled time, summary, durable or not, the exit code the log ends with (`EXIT=<rc>` marker only) — scheduled, not acked rows | log path, log content, argv |
| systemd timers (system, user) | timer unit, next run, transient or not, Description | the service's command |
| crontab | the five schedule fields, the run script's basename, a trailing `# comment` | the command line, arguments, environment assignments |
| agent-cron | id, name, schedule, enabled | the prompt, notify target |

Free text is cut to one line of 120 characters. References written as
`repo#123` (or `#123`) are extracted; only `repo#123` is matched to issues.

```bash
python3 scripts/ccc-work-board.py schedules --nodes "a b c" --self a --out sched.json
python3 scripts/ccc-work-board.py collect --org <org> --out snap.json --schedules sched.json
python3 scripts/ccc-work-board.py run --org <org> --schedule-nodes a,b,c --self-node a   # what the timer runs
scripts/install-work-board-timer.sh --org <org> --schedule-nodes a,b,c --self-node a     # dry-run
```

A node that cannot be reached (or answers with anything but a collector
document) becomes a "수집 실패" row; its stderr is not kept. The page then gets
an "예약 점검" section:

- per node: timers, transient timers (gone after a reboot, #2827), cron lines,
  scheduled jobs, past jobs that finished (`EXIT=0`) but were never acked,
  past jobs that failed or left no trace, enabled agent-cron tasks,
  collection state;
- schedules that name an open or recently closed issue (`repo#123`);
- schedules that name an issue closed in the last 7 days — likely leftovers;
- dated waits that no node schedule names — a check list, not a defect
  (an owner-attended session needs no node timer);
- scheduled jobs more than an hour past whose log does not end in `EXIT=0`:
  "실패(종료 N)" or "실행 흔적 없음" (no log, or no marker — typically a
  transient timer lost to a reboot, #2827). Jobs that finished and only lack
  an ack are counted per node, not listed.

Name the issue as `repo#123` in a schedule's summary or Description so the
board can link it.

## Per-node briefs (#2955, stage 1)

`briefs` turns one snapshot into a work list per node — the text an operator
used to write by hand for each node. Read-only: it writes Markdown files to a
folder and publishes nothing.

```bash
python3 scripts/ccc-work-board.py briefs --snapshot snap.json --out-dir briefs/            # every node with work
python3 scripts/ccc-work-board.py briefs --snapshot snap.json --out-dir briefs/ --nodes a,b
```

A node's brief lists, from the same classification the page uses: its "node's
turn" issues, dated waits due today or earlier, "no result" (결과 없음,
#3136), "marker needs refreshing", "overdue", the waits it left for the owner (to check they are still real), and
— when the snapshot carries node schedules — its schedules that name a closed
issue and its past scheduled jobs that failed or left no trace. It ends with a
fixed rule block (check the current state first; leave other nodes' active
claims alone; no merge, deploy, restart, delete or node setting change without
the owner's approval phrase — the brief is not an approval; close or leave a
marker; park backlog under `waiting=date`; edit a marker in place).

Only numbers, titles and marker fields appear; issue bodies never do, and
outside-authored issues appear by number only. A node with nothing to do gets
no file. Issues owned by no node are in no brief; the command prints their
count as `unassigned`. Node names that are not plain lowercase names get no
file.

### Delivery (#2955, stage 2 — pull)

**Publish.** With `--briefs-page pages/current/work-briefs.md` (on `publish`,
`run`, or the installer; off by default), the run that refreshes the board also
refreshes one briefs page in the same Wiki PR: a `## <node>` section per node
that has work, then the rule block once. Only the digest line carries the
generation time, so an unchanged work list opens no PR. The page gets its own
`DOC-` id (two new pages never share one).

**Pick up.** A node reads only its own section and the rules:

```bash
python3 scripts/ccc-work-board.py my-brief --node <node>     # via wiki-agent load
python3 scripts/ccc-work-board.py my-brief --node <node> --file page.md
```

No section prints "할 일 없음" and exits 0.

**Daily task on a node** (a node setting — register it only with the owner's
approval for that node). The task is a *command* task that runs the guarded
wrapper; the prompt lives in the wrapper, not in the task store:

```bash
scripts/agent-cron.sh add board-brief-daily \
  --name "work board brief (#2955)" \
  --prompt "work board brief: one guarded headless pass (#2955)" \
  --schedule "10 6 * * *" --timezone Asia/Seoul \
  --catch-up-policy once --max-catchup 1 --notify owner \
  --timeout-sec 1320 \
  --argv bash --argv <ccc-node checkout>/scripts/board-brief-run.sh \
  --argv --node --argv <node> --argv --org --argv <org>
```

`--argv` takes one word and is repeated for each word of the command (a bare
`--node` after it would be read as an agent-cron flag), and a command task
still needs `--prompt` — there it is only the human description. Check the
result with `scripts/agent-cron.sh run board-brief-daily --dry-run`.

`scripts/board-brief-run.sh --node N --org ORG [--dry-run]` reads the node's
section with `my-brief`; with nothing to do it exits without calling a model.
Otherwise it starts **one** headless Claude run (wall clock `CCC_BRIEF_TIMEOUT`,
default 1200 s) with the brief on stdin and an allow-list loaded for that run
only (`claude --settings`, so node settings are untouched):

| allowed (one plain command per call) | refused |
|---|---|
| `gh issue view\|list\|comment\|close`, `gh pr view\|list\|checks` — `--repo <org>/<repo>` required, issue/PR by number, listed options only | `gh api`, `gh pr merge\|create\|review`, another organisation, `--body-file`, URLs |
| `python3 <checkout>/scripts/ccc_issue_status.py show\|set`, `ccc-work-board.py my-brief` — listed options only | any other script or option (`--gh-bin`, `--wiki-agent-bin`, `--file`) |
| | every other command (`git`, `ssh`, `systemctl`, `rm`, …), every other tool (Read, Write, Edit, MCP …), and any `;` `&&` `\|` `>` `<` `&` `( )`, backtick, `$` or line break |

The hook is `claude/hooks/lib/brief_allowlist.py` (PreToolUse; unreadable
input is denied). This is what stops a merge, deploy, restart or delete — node
settings may allow every shell command, so the brief's rule text alone does
not. The wrapper refuses to start when the checkout's headless runner cannot
load per-run settings (exit 4) and reports a run in which the hook was never
observed as unguarded (exit 3). It honours the autonomy switches
(`CCC_AUTONOMY=kill` skips, `dry-run` prints the brief only). The run cannot
edit a comment directly (`gh api` stays refused); it moves its own newest
marker with `ccc_issue_status.py set --replace`, which swaps only that marker
line, and only when that marker carries the run's own node. The run cannot read the clock either, so the wrapper puts the current
KST time into the prompt — a due time later that day is not "overdue".

The run is isolated from the node: it loads no user, project or local
settings (`--setting-sources ""`), no MCP servers (`--strict-mcp-config`), and
starts in an empty folder, so a repository's hooks, `env` block or `.mcp.json`
and the node's session-start memory injection do not reach it. The node's
audit hooks are not loaded either, so the allow-list hook keeps its own
decision log — time, tool, allow/deny and the refusal reason, never the
command — in `<state>/board-brief/guard-YYYYMM.jsonl`.

Checked with real headless runs on a node whose settings allow all shell
commands (2026-11-29): `echo` denied, `gh issue view` ran, `gh api` denied,
with and without the isolation. Isolation cut the first-call context from
42.7k to 19.2k tokens and the cost of that three-command test from about 0.75
to 0.34 USD.

agent-cron has no per-task token budget; the limits are one run a day and the
wall-clock `--timeout-sec`. Measure token use afterwards from the node's daily
span rollup.

## Start on `ok` (#2955 follow-up)

The 2955 pilot handed each node its brief once a day and ended on 2026-12-15: it
was safe, but its run could only tidy markers, it called a model every day, and
the owner still pasted prompts into node rooms. `scripts/node_task_start.py`
keeps the same source (the node's section of the briefs page) and changes the
two things that mattered:

- **No model until the owner answers.** A tick is plain Python. It asks about one
  issue with one `action` alert, so the owner sees the issue title, the marker's
  `next` and an `ok` / `hold` card.
- **The `ok` is an approval the node can check.** The reply is parsed by a
  regular expression from the owner's own device and stored on the relay host
  (`scripts/fleet-alerts`, "Receipt read-back"); the node reads the receipt of
  the alert it posted. The run may then go as far as a branch and a pull request.

| step | rule |
|---|---|
| what is asked | the first "node's turn" issue of this node that is open, written by a fleet account, has a `next`, and has no active claim. One question a day, 09:00-20:00 KST (`--max-asks`, `--ask-from`, `--ask-until`) |
| `hold` | not started; asked again only after the marker moves |
| no answer | closed after 24 h; after two such days the issue is left alone until its marker moves |
| `ok` | void when the title, body, marker or state changed after the question, or another claim became active. Otherwise the node claims the issue and starts one run |
| the run | a fresh folder, `claude/headless.sh`, no MCP servers, no relay secret, 90 minutes at most. Its result comes back as one `notice` alert |
| never | merge, queue, review, release, deploy, restart, other hosts, schedules, settings. The `ok` does not cover them; the usual approvals stay |
| one `ok` = one run | a run that died half-way is reported, not repeated |

`claude/hooks/lib/node_task_guard.py` denies those steps during the run. It is a
deny-list over the command text: it stops a mistake or an instruction hidden in
an issue, and it is not a sandbox. A run in which the hook was never seen is
reported as untrusted. Decisions are logged without the command in
`<state>/node-task/guard-YYYYMM.jsonl`; `node_task_start.py status` prints the
open question and the history.

Both GitHub accounts are shared by all nodes, so an issue's text does not prove
which node wrote it. That is why the alert shows the work in full and why the
run stops at a pull request.

**Registering it on a node** is a node setting and needs the owner's approval for
that node. The relay address and secret file are the bridge's own
(`CCC_PUSH_FLEET_RELAY_URL`, `CCC_PUSH_FLEET_RELAY_SECRET_FILE`):

```bash
python3 scripts/node_task_start.py tick --node <node> --org <org> \
  --relay-url <url> --secret-file <file> --dry-run      # shows the question, sends nothing
scripts/agent-cron.sh add node-task-start \
  --name "start a node task on ok" --prompt "node task: ask, or start on ok" \
  --schedule "*/10 * * * *" --timezone Asia/Seoul --catch-up-policy skip \
  --notify none --timeout-sec 5700 \
  --argv python3 --argv <ccc-node checkout>/scripts/node_task_start.py --argv tick \
  --argv --node --argv <node> --argv --org --argv <org> \
  --argv --relay-url --argv <url> --argv --secret-file --argv <file>
```

Turn it off with `scripts/agent-cron.sh disable node-task-start`, or for every
unattended layer with the autonomy kill switch.
