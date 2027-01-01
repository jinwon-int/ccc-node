# Harness settings and node-local surface

This document covers the Claude Code harness pieces installed by `setup.sh`: settings, hooks, status line, output style, plugin/standalone mode, and non-root path overrides.

## Installed surface

| Path | Purpose |
|---|---|
| `claude/settings.base.json` | Node-local hooks, `statusLine`, and `outputStyle` baseline. |
| `claude/settings.local.template.json` | Local permission allowlist template. |
| `claude/hooks/enforcement-overlay.json` | Portable enforcement/observability hook overlay for standalone installs. |
| `claude/CLAUDE.md.template` | Operating-policy skeleton with placeholders for node/user identity. |
| `claude/hooks/` | Memory loading, tool loading, guard/audit/redact/notify, distill, skill-review, statusline, evidence gate, post-edit lint (`post-edit-lint.sh`: ruff/py_compile after `.py` edits, shellcheck/`bash -n` after `.sh` edits, and the repo's node-name ratchet `scripts/canon-node-name-scan.sh --file` where the checkout has one — #3214) and identical-call streak reminder (`tool-streak.sh`) — both PostToolUse, reminder-only (#2261). `skill-action-hint.sh` (PostToolUse, reminder-only) names the matching skill once per session when a branch is created or pushed, or `systemd-run` is used, and the skill is not open yet; off with `CCC_SKILL_ACTION_HINT=0` or `state/skill-router.off` (#3403). |
| `claude/output-styles/ccc-report.md` | Korean structured-reporting default. |
| `hermes/` | Hermes-side local config templates; real values stay node-local. |

## Standalone vs plugin mode

The portable enforcement/observability hooks must have one owner. Claude Code does not de-duplicate hooks, so avoid double-firing.

| Mode | How to install | Hook owner |
|---|---|---|
| Standalone (default) | `./setup.sh` | `settings.json` = base + enforcement overlay |
| Plugin | `./setup.sh --with-plugin`, then install the plugin | Plugin owns portable hooks; `settings.json` keeps node-local base hooks |

Plugin marketplace:

```text
/plugin marketplace add jinwon-int/ccc-node
/plugin install ccc-node@ccc-node
```

`validate-harness.sh` asserts the overlay and plugin `hooks/hooks.json` stay equivalent.

## Hook python: shared `ccc_secure_fs` import convention

`setup.sh` installs the canonical `bridge/utils/secure_fs.py` verbatim as
`~/.claude/hooks/ccc_secure_fs.py` (`scripts/setup.test.sh` `cmp`-guards the
copy), so every installed hook module shares one implementation of the
owner-only read / JSONL / atomic-replace / flock / clock helpers instead of
re-implementing them (#1484, #1503, #1508).

- Scripts installed directly into `~/.claude/hooks/` (e.g. `ccc-skill-promotion.py`)
  simply `import ccc_secure_fs`: Python puts the script's own directory first
  on `sys.path`.
- Hook modules installed into a subdirectory (`~/.claude/hooks/skill-review/`,
  `~/.claude/hooks/nunchi/`, ...) insert their hooks root —
  `Path(__file__).resolve().parents[1]` — at the front of `sys.path` and then
  `import ccc_secure_fs`. `claude/hooks/ccc_secure_fs.py` is generated at install
  time and does not exist in the repository tree, so the same block falls back
  to loading `bridge/utils/secure_fs.py` (`parents[3]`) under the module name
  `ccc_secure_fs`; repo tests therefore exercise the identical bytes `setup.sh`
  installs. Siblings that already import a converted module (`curator.py` via
  `ownership.py`; `judge-batch.py`/`wiki-promote.py` via `nunchi.py`) rely on
  that registration and use the plain import.
- Keep hook-local wrappers only where the contract differs: the module maps
  `SecureFsError.reason` onto its own error codes (`unsafe_metadata`,
  `unsafe_ownership_ledger`, `ownership_ledger_changed`, ...) rather than leaking
  the shared exception, and directory-descriptor-relative writes go through
  `atomic_write_bytes_at` after the caller has validated the directory.
- The same convention ships `bridge/utils/skill_frontmatter.py` as
  `~/.claude/hooks/ccc_skill_frontmatter.py` (#2032): the YAML-safe single-line
  SKILL.md frontmatter renderer/decoder shared by the autosave writers, the
  promoter, and every line-by-line frontmatter reader. It also owns the one
  skill-name rule (`SKILL_NAME_RE`: kebab-case, at most 64 characters, #3137);
  hook files that do not import it carry a pinned copy that
  `scripts/skill_name_copies_test.py` keeps identical.
  `scripts/ccc_skill_frontmatter.py` re-exports it for repository runs.

## Status line

`hooks/statusline.sh` emits a compact Claude Code status line:

- node label (`CCC_NODE` or `~/.claude/state/node.txt`, fallback short hostname)
- model/git/context/cost information when available
- large-context marker such as `⚠200k`
- A2A marker and output-style cue

It is wired through `settings.json` `statusLine`.

## Output style

`output-styles/ccc-report.md` is the Korean structured-reporting default:

- 확정 / 변경 / 리스크 / 다음
- concise progress narration
- numbered-choice questions

Switch interactively through Claude Code `/config` → Output style when needed.

## Fleet notes in the tool cheatsheet

`hooks/tools-cheatsheet.md` is node-owned: `setup.sh` seeds it once and never
overwrites it, so a line added to the template reaches no installed node.
Guidance every node should have lives in `hooks/lib/tools-fleet-notes.txt`
instead — a repo-managed file the hook-tree walk deploys on each update — and
`load-tools.sh` appends it after the node's cheatsheet (#2858).

- Keep it short: every node pays for it in every session. `ccc-doctor.sh`
  counts it in the `tools-cheatsheet.md` row.
- `CCC_TOOLS_FLEET_NOTES=0` (`false`/`off`/`no`) turns the block off on a node.
- The block is left out when cheatsheet + notes would pass 9,500 bytes: Claude
  Code replaces a hook output over 10,000 characters with a file path and a
  short preview, and a long node cheatsheet must not be pushed over that.
- First entry: where a node's own daily span summary is
  (`<state>/spans-rollup/YYYY-MM-DD.json`), so an agent can read its tool
  error rates and durations without being told.

## Always-on text budget

`CLAUDE.md`, `hooks/tools-cheatsheet.md`, the active output style, the
SessionStart memory snapshot and the nunchi working-memory block load into every session whether the task needs
them or not (on Codex: the global `AGENTS.md`, memory block included).
`ccc-doctor.sh` sizes them per source against a provider cap — Claude 24,000
chars, Codex 8,000 — and names what to cut when the total is over (see
[`doctor.md`](doctor.md#always-on-budget)). Form priority, borrowed from
harness2: skill > script > subagent > hook > always-on prose.

Before adding always-on text:

- [ ] Can it be a **skill** (loaded only when its description matches the task)?
- [ ] Can it be a **script** the agent runs, or that a skill points to?
- [ ] Can it be a **hook** that fires only on the event it is about (PreToolUse, PostToolUse, Stop, ...)?
- [ ] If none fits and it must be always-on: **if you add always-on text, cut something else to pay for it.** Run `scripts/ccc-doctor.sh --always-on-summary` before and after; the total must not grow past the cap.

## Path overrides

`setup.sh` defaults to root-compatible `$HOME` paths but supports explicit non-root paths:

| Variable | Default | Purpose |
|---|---|---|
| `CCC_CLAUDE_DIR` | `$HOME/.claude` | Claude Code harness, hooks, memories, output styles, commands, skills |
| `CCC_HERMES_DIR` | `$HOME/.hermes` | Hermes-side local config templates |
| `CCC_WIKI_AGENT_BIN` | `$HOME/.wiki-agent/bin/wiki-agent` | Printed checklist path for Family Wiki tooling |
| `CCC_BRIDGE_DEFAULT_PATH` | `$HOME` | Suggested Telegram bridge workspace in setup output |
| `CCC_STATE_DIR` | `$CCC_CLAUDE_DIR/state` | State files plus local `memory-index.sqlite` |
| `CCC_MEMORY_CACHE_DIR` | `$CCC_CLAUDE_DIR/hooks/cache` | Wiki cache and refresh metadata |

Example preview:

```bash
HOME=/home/ccc \
CCC_CLAUDE_DIR=/home/ccc/.claude \
CCC_HERMES_DIR=/home/ccc/.hermes \
CCC_WIKI_AGENT_BIN=/home/ccc/.wiki-agent/bin/wiki-agent \
CCC_BRIDGE_DEFAULT_PATH=/home/ccc \
./setup.sh --dry-run
```

## Validation

```bash
bash scripts/validate-harness.sh
scripts/ccc-doctor.sh
scripts/ccc-version.sh
```

For bridge-specific checks, see [`bridge/README.md`](../bridge/README.md) and [`bridge/start.sh --status`](../bridge/start.sh).
