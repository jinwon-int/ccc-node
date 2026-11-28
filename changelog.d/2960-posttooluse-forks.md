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
