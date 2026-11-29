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
