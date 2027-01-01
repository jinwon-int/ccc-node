---
name: wiki-record
description: Use when you need to durably record a decision, runbook, node fact, incident, or operating-log entry in the Seoyoon Family Wiki. PR-first flow (wiki-agent write-path -> edit in the worktree -> wiki-agent pr); handles TM-/ND-/LOG- section IDs, the worktree path, and the no-raw-secrets rule.
---

# wiki-record — durable Wiki recording (PR-first)

Use this when work produces reusable operating knowledge (a decision, runbook, node fact, incident, or log entry) that belongs in the Seoyoon Family Wiki. Never paste raw secrets — record only locations / handling rules (FW-03).

## Procedure

1. **Open a PR worktree**
   ```bash
   wiki-agent write-path        # resets/creates the PR branch
   # worktree: $HOME/.wiki-agent/wiki-pr-work/seoyoon-family-wiki
   ```

2. **Find the target page** (consult first; don't guess paths)
   ```bash
   wiki-agent find "<topic>"
   ```
   Routing: node facts -> `pages/nodes/<name>/`; agent work memory -> `pages/team/<name>/`; people/accounts -> `pages/owners/`; plus `runbooks/services/incidents/decisions/log`.

3. **Record it in one command** — the default. Put the log entry body, and each
   new section if there is one, in files outside the worktree:
   ```bash
   wiki-agent draft record --title "<title>" --body-file log.md \
     [--section pages/<page>.md=section.md] [--section-at top|end] --dry-run
   # the ids and the diff are right: same command with --wait-merge=300 instead of --dry-run
   ```
   - It prepares the worktree, allocates the ids and places the text. Write `TM-NEW`
     (or `ND-NEW`, `DOC-NEW`, `LOG-NEW`) for an id, and `#tm-new` for its anchor. A
     section file starts with `## [TM-NEW] <title>`.
   - `--wait-merge` also submits the PR and waits for the merge, so skip steps 4 to 6
     and do not write a wait loop. The content rules in step 5 still apply.
   - Use the manual steps below only to change existing text, or when the command is
     refused or missing (`wiki-agent draft record --help` fails on an old `wiki-agent`).

4. **Manual path: compute new IDs** (worktree = `$W`)
   ```bash
   W=$HOME/.wiki-agent/wiki-pr-work/seoyoon-family-wiki
   # next section id (DOC-/TM-/ND- share one space): max+1
   grep -rhoE "\[(DOC|TM|ND)-[0-9]+\]" "$W/pages" | grep -oE "[0-9]+" | sort -n | tail -1
   # next log sequence for this KST date and node (replace <node> first):
   KST_DAY="$(TZ=Asia/Seoul date +%Y%m%d)"
   NODE_SLUG="<node>"
   last_seq="$(grep -oE "LOG-${KST_DAY}-${NODE_SLUG}-[0-9]+" "$W/pages/log.md" \
     | sed -E 's/.*-([0-9]+)$/\1/' | sort -n | tail -1)"
   seq=$(( ${last_seq:-0} + 1 ))
   ```
   - New section heading: `## [TM-<max+1>] <title>` — or the matching prefix for the target page class: `ND-` for node RUNBOOK/CHANGES pages, `DOC-` for standalone reference/runbook pages.
   - New log entry: `## [LOG-YYYYMMDD-<node>-<seq>] YYYY-MM-DD KST — <title>` — a level-2 heading.
   - `<node>` is the lowercase slug of the executing node as listed in the wiki
     nodes index; some historical slugs carry digits/hyphens. `<seq>` is always
     the trailing `-N`.
   - `<seq>` starts at `1` and is `max(seq)+1` among entries for the same KST date and node — counting **both** regions below, which share one id space.
   - Prepend the entry at the **top of `pages/log.md`** — below the digest block (the `> **에이전트 다이제스트**` blockquote under the H1), directly above the newest existing `## [LOG-...]` heading entry. Never insert right under the H1: that pushes the digest down (seoyoon-family-wiki#6481). The `- [LOG-...]` bullet region below the `[LOG-00]` block is the older form: still valid and still auto-merged, but new entries go at the top.
   - **Find that heading on a line start only.** The digest quotes the heading pattern mid-line (`` `## [LOG-YYYYMMDD-<node>-<seq>]` ``), so the first *substring* match — `str.index('## [LOG-')`, `text.find(...)`, an unanchored `sed`/`grep -m1` position — lands inside the digest and splices the entry into it. That broke the digest twice on 2026-11-05 (seoyoon-family-wiki #9254, then again right after the #9273 repair). Insert with a line-anchored match:

     ```bash
     python3 - "$W/pages/log.md" "$ENTRY_FILE" <<'PY'
     import re, sys
     path, entry_path = sys.argv[1], sys.argv[2]
     text = open(path, encoding="utf-8").read()
     entry = open(entry_path, encoding="utf-8").read().rstrip("\n") + "\n\n"
     m = re.search(r"^## \[LOG-", text, re.M)  # line start only, never str.index
     if m is None:
         sys.exit("no level-2 LOG heading found; stop and inspect pages/log.md")
     open(path, "w", encoding="utf-8").write(text[:m.start()] + entry + text[m.start():])
     PY
     ```

     Then check before `wiki-agent pr`: `git -C "$W" diff -U0 pages/log.md` shows **only added lines** (no `-` line), and `sed -n 3,6p "$W/pages/log.md"` still prints the digest's `> - 핵심 …` and `> - stale 주의 …` lines unchanged. An Edit whose `old_string` is the newest heading line itself (the full `## [LOG-<id>] … KST — …` text) is also safe; a bare `## [LOG-` is not.
   - Never edit the `[LOG-00]` rule block itself — it is the merge anchor, and changing it makes a concurrent-edit rebase fail closed. Rule changes belong in their own PR.
   - Never assign a new numeric `LOG-NNNN` ID or renumber an old one. When citing an old numeric entry, include its date and title.

5. **Edit in the worktree** with Read/Edit (Read the file first). Keep it public-safe:
   - No tokens, keys, cookies, private keys, real phone numbers, or endpoint values — only locations + handling/rotation rules.
   - Cross-link related pages. Mark uncertain items "확인 필요". Don't delete stale content — mark "상태: 폐기/대체됨".
   - When a page states an issue's or PR's status (열림, 닫힘, 머지됨, 고침), check it live first (`gh issue view <n> --repo <owner/repo> --json state,closedAt`, or `gh pr view`) and write it with its date — `닫힘 2026-11-28`, not a bare `닫힘`. Never copy a status from an older page, a saved report or memory, and never change the issue to match the page.

6. **Open the PR**
   ```bash
   wiki-agent pr     # creates the PR and enables auto-merge
   ```
   `wiki-agent pr` runs the checks itself, so there is no separate scan step: added lines are checked for secret-like values (a fixed pattern list that always refuses the PR, plus gitleaks where it is installed — a warning by default), for conflict markers, and for an edited `pages/log.md` digest. After the push the Wiki's PR gate also lints the changed pages (`wiki-lint --strict`: broken links and anchors, duplicate DOC/ND ids, secret-like values) — a red gate means fix the link or id and push again, not bypass. A refusal is never worked around: replace the value with a location-only reference (or fix what it names) and run it again. A `warning - gitleaks found …` line did not block the PR, so act on it at once (see **Exposed credentials**).

7. **Verify after merge**
   ```bash
   wiki-agent load pages/log.md | head -40    # your entry is the newest heading, with the expected ID and KST date
   ```
   For a new `TM-`/`ND-`/`DOC-` section, load its page and confirm the heading is there exactly once.

## Exposed credentials

If a raw credential reached a pushed branch or a merged page, removing it is not enough: Wiki history and caches keep it. Rotating or revoking a live credential can break every service that depends on it and cannot be undone, so never do either on your own judgement.

1. Do not copy the exposed value anywhere else (notes, tickets, chat, the log entry).
2. Report it by location only: which credential, where and since when it was exposed, its owner, and every known dependent service, node or automation.
3. Ask the credential's owner for an explicit decision (rotate, revoke, or accept the risk). A confirmation for one credential does not cover another.
4. After a rotation or revocation, record it as its own log entry through this procedure, and replace the value in the page with a location reference in a follow-up PR.

## Notes
- `log.md` may be edited by other nodes between your read and write — re-Read the top before prepending if the Edit fails.
- `wiki-agent` auto-resolves concurrent `pages/log.md` rebases for both regions and recomputes a taken same-node/same-day `<seq>` for you (wiki-agent [#183](https://github.com/jinwon-int/wiki-agent/pull/183); a node picks this up on its next `wiki-agent self-update`).
- If a rebase still falls back to manual, update from the latest default branch, recompute this node's same-day sequence across both regions, and re-prepend at the top; never fall back to a global numeric ID.
- `wiki-agent pr` and the PR gate lint for you. To lint by hand, `--strict-paths` takes
  one **file that lists paths**, not the pages themselves (`unrecognized arguments` on
  11 nodes, 37 times in 30 days, ccc-node#2907):
  `printf '%s\n' pages/a.md pages/log.md > "$LIST"`, then in the worktree
  `python3 scripts/wiki-lint.py --strict --strict-paths "$LIST" --nd-base origin/master --anchor-base origin/master`.
- One logical change per PR; include the IDs you added in your report back to the user.
- A new `TM-`/`ND-`/`DOC-` section is for a persistent fact that later work will look up; a transient note stays in the log entry. Link the new section ID from the log entry.
