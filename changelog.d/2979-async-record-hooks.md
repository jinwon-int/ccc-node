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
