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
