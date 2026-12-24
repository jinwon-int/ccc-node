---
name: gated-pr-approval-merge-and-web-deploy-verification
description: Use when an owner-approved PR must be landed and its change to an existing live static web file (JS, CSS, HTML, JSON, SVG) deployed to the host that serves it directly. Triggers include post-merge deploy, deploy merged change to production, hotfix static asset, swap static file, live file differs from main, and rollback of a static file deploy. Covers exact-head SHA checks before enqueue and after merge, a drift check of the live file against the pre-merge version, a symlink and hardlink guard on the live path, a restricted backup, a syntax check, an atomic replace, post-swap verification, rollback, and a deploy report. Not for files the PR adds or deletes, or for build or pipeline deploys.
status: active
license: MIT
---

# Gated PR Approval, Merge, and Static Web File Deploy

This skill lands one owner-approved PR at an exact head SHA. It then swaps the matching live static file on the serving host so that the file equals the merged source. The swap is guarded by a live-path check, a drift check, a restricted backup, a syntax check, an atomic replace, verification, and a verified rollback.

**Assumed environment:** the `gh` CLI is authenticated for the repo, and a local clone can fetch the base branch. You also have shell access, with GNU coreutils, to the static-file host: the machine whose filesystem the web server reads the file from. One repo path maps to one live path. The live file already exists and the PR modifies it. For multi-file changes, repeat steps 4-7 for each file.

## When to Use
- The owner explicitly approved a specific PR at a specific head SHA. Approval to merge is a separate decision that the owner must also make.
- After merge, the change must reach an existing file served live by a static web server, and no pipeline deploys it automatically.
- You need evidence that the live file equals the merged source, and a way back if it does not.

**Not for:**
- Changes that need a build, reload, or restart to take effect. This skill never restarts anything.
- Hosts managed by a deploy pipeline. Use that pipeline instead.
- PRs that **add** or **delete** the file. The procedure needs a pre-PR version, a merged version, and an existing live file to compare. Placing a new served file or removing one changes which URLs exist, and has no drift baseline to check against. Treat it as a separate owner-approved change. The script exits 2 if any of the three files is missing.
- Live paths that are symlinks or have more than one hard link, unless they are resolved first as described in step 4. The script refuses them with exit 13.

**Related:** `gh-pr-flow` owns PR landing, including merge queues, and can drive steps 1-2. Still run the post-merge checks in step 3 and everything after them from this skill.

## Inputs
| Name | Meaning |
|---|---|
| `PR` | PR number |
| `APPROVED_SHA` | Full head SHA the owner approved |
| `BASE` | Base branch, for example `main` |
| `REPO_PATH` | Path of the file inside the repo |
| `LIVE` | Absolute path of the served file on the host (a regular file, not a symlink) |
| `BACKUP_DIR` | Restricted backup directory on the host (mode 700) |
| `MERGE` | Merge commit SHA. Read it in step 3; do not type it by hand |

## Procedure

### 1. Approve only the exact approved head
```bash
head=$(gh pr view "$PR" --json headRefOid -q .headRefOid)
[ "$head" = "$APPROVED_SHA" ] || { echo "head moved: stop, re-ask owner"; exit 1; }
```
If the head differs, stop and report. Never approve a head the owner has not seen.

### 2. Review and merge or enqueue
- Supply the review that branch protection or fleet policy requires. For example, run `gh pr review "$PR" --approve` from the designated reviewer account, never from the author's account.
- Merge or enqueue only if the owner approved merging. If the owner approved review only, stop here and report that the PR is ready.
- If the base branch uses a merge queue, do not run `gh pr merge` with any flag. Enqueue with the approved head pinned (`enqueuePullRequest` with `expectedHeadOid`) as described in `gh-pr-flow`, then continue at step 3 once the PR is merged.
- Without a merge queue, pin the head so that a later push cannot ride along:
```bash
gh pr merge "$PR" --squash --match-head-commit "$APPROVED_SHA"
# Use the repo's required method (--merge / --squash / --rebase).
# Add --auto for auto-merge.
```

### 3. Post-merge: confirm state, exact head, and base membership
When the merge event arrives, or polling shows the PR merged, read its final state and the merge commit:
```bash
gh pr view "$PR" --json state,headRefOid,mergeCommit,baseRefName
# {"baseRefName":"main","headRefOid":"<sha>","mergeCommit":{"oid":"<sha>"},"state":"MERGED"}
MERGE=$(gh pr view "$PR" --json mergeCommit -q .mergeCommit.oid)
git fetch origin "$BASE"
git merge-base --is-ancestor "$MERGE" "origin/$BASE" && echo on-base
```
Stop before touching the host unless all of the following hold:
- `state` is `MERGED`.
- `headRefOid` equals `APPROVED_SHA`. A mismatch means that commits pushed after approval landed unreviewed. Do not deploy; report to the owner.
- `MERGE` is non-empty and the ancestor check prints `on-base`.

### 4. Extract both versions, check the live path, and check for drift
In the clone:
```bash
work=$(mktemp -d)
git show "$MERGE^1:$REPO_PATH" > "$work/parent"   # pre-PR base
git show "$MERGE:$REPO_PATH"   > "$work/merged"
sha256sum "$work/parent" "$work/merged"
```
On the static-file host:
```bash
stat -c '%F, %h link(s), mode %a, owner %u:%g' "$LIVE"   # expect: regular file, 1 link(s)
sha256sum "$LIVE"
```

- **Pre-PR base.** `MERGE^1` is the pre-PR base for merge commits and for single-commit squash or rebase merges. For a multi-commit rebase merge, use `MERGE~N`, where N is the number of PR commits. Record which one you used.
- **Add or delete.** If either `git show` fails, the PR adds or deletes this file. That case is out of scope (see Not for). Stop and report.
- **Different machines.** If the clone is not on the host, copy `parent` and `merged` to the host and re-check their hashes there.
- **Symlink.** If `stat` reports `symbolic link`, the atomic rename would replace the link itself and silently detach the live path from what it pointed to. Find the target with `readlink -f "$LIVE"`. Confirm that the web server reads that file, and that changing it is intended for every name that points at it. Then use the target as `LIVE`.
- **Hard links.** If the link count is above 1, the rename gives `LIVE` a new inode. The other hard-linked names keep serving the old content. Stop and ask the owner how those names should be handled.

| Observation | Meaning | Action |
|---|---|---|
| parent hash = merged hash | The PR does not change this file | Nothing to deploy; report |
| live = merged | Already deployed | No swap; report a no-op |
| live = parent | Expected pre-deploy state | Continue |
| live matches neither | Drift: undeployed earlier changes or edits made on the host | **Stop.** Report a summary of `diff -u parent LIVE`; do not overwrite |

**Drift from earlier landings, including merge queues.** `MERGE^1` is the base tip just before this PR landed. It therefore includes every PR that landed earlier; with a merge queue, that means the PRs queued ahead of this one. If one of those PRs changed the same file and was never deployed, live matches neither version and the result is drift. This is the safe outcome, not a false alarm. Either deploy the earlier PRs first, in landing order, so that each run leaves live equal to the next PR's parent, or report the drift and let the owner decide.

### 5-7. Backup, syntax check, atomic swap, verify
Run `scripts/swap-static-file.sh` on the static-file host. Do a dry run first, then the real run. The scripts ship without the executable bit, so call them through `bash`:
```bash
DRY_RUN=1 bash scripts/swap-static-file.sh "$LIVE" parent merged "$BACKUP_DIR"
bash scripts/swap-static-file.sh "$LIVE" parent merged "$BACKUP_DIR"
```
The script first repeats the live-path guard and the drift check from step 4. It then runs these steps in order and stops at the first failure:

5. **Backup.** It runs `install -d -m 700 BACKUP_DIR`, then `install -m 600 LIVE BACKUP_DIR/<name>.<UTC timestamp>`. It then confirms that the backup hash equals the live hash.
6. **Check and stage.** It runs the syntax check for the file type on a copy of the merged bytes in a private temp directory. See `references/syntax-checks.md` for how to pick and verify a checker. Set `CHECK_CMD` to override the default, or `CHECK_CMD=none` for types that have no checker. For a `.js` file without `CHECK_CMD`, it first feeds `node --check` a broken ES module; some Node releases (observed: v22.24.0) accept it, which means the default would pass any browser module, so the script stops with exit 20. For a browser module, set `CHECK_CMD="bash <skill-dir>/scripts/check-esm-module.sh"`. It then copies the checked bytes into a temp file **in the same directory as LIVE**. Because the temp file is on the same filesystem, the rename is atomic. The temp file gets the live file's mode and owner. Finally the script re-hashes LIVE and aborts if the file changed after the backup was taken.
7. **Atomic replace and verify.** It runs `mv -f <temp> LIVE`, re-hashes LIVE, and compares the result to the merged hash. If they differ, it rolls back (see Failure handling). Never `cp` over a live file: an in-place copy can serve a truncated file while the write is in progress.

**Temp file visibility.** Between staging and the rename, the temp file sits in the served directory under a hidden name, `.swap.XXXXXX.<name>` (or `.rollback.XXXXXX.<name>` during a rollback), with the live file's mode. It holds only the bytes that are about to go live, and the script removes it on any exit. If the server serves dotfiles and even a short-lived extra URL is unacceptable, raise it with the owner before deploying.

The script never restarts, reloads, or purges anything.

| Exit | Meaning |
|---|---|
| 0 | Swapped and verified (with DRY_RUN=1: checks passed, nothing changed) |
| 2 | Usage error or missing file (includes files the PR adds or deletes) |
| 3 | Live file already equals merged; no-op |
| 4 | The PR does not change this file |
| 10 | Drift: live matches neither parent nor merged; untouched |
| 11 | Live file changed during backup or staging; untouched by the script |
| 12 | Staging failed (copy error or staged hash mismatch); live untouched |
| 13 | LIVE is a symlink or has more than one hard link; untouched |
| 20 | Syntax check failed, no checker chosen, or the default `.js` checker accepted a broken ES module on this Node; live untouched |
| 30 | Post-swap mismatch; rolled back, and live verified equal to parent |
| 31 | Rollback not verified; manual action needed |

### 8. Report
Fill in `templates/deploy-report.md` with: PR, approved SHA, merged head, merge commit and base check, the pre-PR base used, the live-path check, hashes before and after the swap, backup path, syntax check result, script exit code, and the client-side update behavior.

To determine client-side update behavior, check the response headers (for example `curl -sI <page-or-asset-url>` for `Cache-Control`, `ETag`, `Age`). Then state whether clients pick up the change on the next load, need a hard refresh, or must wait for a cache TTL, a CDN purge, or a service-worker update. A CDN purge or a service-worker version bump is a separate outward action; do it only with separate approval.

## Failure handling (symptom -> cause -> counter-step)
| Symptom | Likely cause | Counter-step |
|---|---|---|
| Head differs from APPROVED_SHA before approval | New push after the owner looked | Stop; ask the owner to approve the new head |
| Merged `headRefOid` differs from APPROVED_SHA | Push between enqueue and merge | Do not deploy. Report it; the owner decides between a revert and re-approval |
| Merge commit is not an ancestor of `origin/BASE` | Stale fetch, wrong base, or rewritten base | Re-fetch. If the commit is still absent, stop and report |
| `git show` fails for parent or merged, or exit 2 | The PR adds or deletes the file, or a wrong path | Out of scope. Check `REPO_PATH`; if it is an add or delete, stop and report |
| Exit 10, drift | Earlier landed changes not yet deployed (common with merge queues), or edits made on the host | Do not overwrite. Report the diff summary. Deploy earlier PRs in landing order, or let the owner decide |
| Exit 11 or 12 | Concurrent writer, or a disk or copy problem | Live is untouched by the script. Find the other writer, then re-run from step 4 |
| Exit 13 | LIVE is a symlink or a hard-linked file | Live is untouched. Resolve as in step 4, or stop and ask the owner |
| Exit 20, syntax check failed | Broken merged source, or the wrong checker | Live is untouched. Report the checker output. Fix forward through a new PR, or pick the right checker per `references/syntax-checks.md` |
| Exit 20, "default checker is blind to ES modules" | This Node's `node --check` accepts a broken module saved as `.js` | Live is untouched. Set `CHECK_CMD="bash <skill-dir>/scripts/check-esm-module.sh"` for a module, or `CHECK_CMD="node --check"` for a classic script, and record the probe result in the report |
| Exit 30, live differs from merged after the swap | Non-atomic write, temp file on another filesystem, or a concurrent writer | The script saved the unexpected content as `<backup>.unexpected`, restored the backup atomically, and verified that live equals parent. Report both files; find the cause before retrying |
| Exit 31, rollback not verified | Writer still active, or a problem with the backup | Stop other writers. Restore manually from the backup path with the temp-plus-`mv` method, verify that live equals parent, and escalate |

## Safety
- Approval is per PR and per head SHA. Merging needs its own explicit owner approval; never auto-merge on assumption.
- Never restart or reload a server, proxy, or gateway, and never purge caches, as part of this swap unless separately approved.
- Never overwrite a drifted live file. Report the drift instead.
- Never rename over a symlink or a hard-linked live file without resolving it first.
- Keep backups at mode 600 inside a mode 700 directory, record the backup path, and do not delete backups as part of this procedure.
- Never print tokens, credentials, or host or device identifiers in reports beyond what the report's audience is authorized to see.

## Verification checklist
- [ ] The pre-approval head equals APPROVED_SHA.
- [ ] `state` is MERGED, the merged `headRefOid` equals APPROVED_SHA, `MERGE` was read from `mergeCommit.oid`, and it is on the base branch.
- [ ] Both `git show` extractions succeeded (the PR modifies, not adds or deletes, the file), and the pre-PR base used is recorded.
- [ ] LIVE is a regular file with one link.
- [ ] Before the swap, live equaled parent (or the no-op or nothing-to-deploy case is recorded).
- [ ] The backup exists, has mode 600, and its hash equals the pre-swap live hash.
- [ ] The syntax check passed, or `CHECK_CMD=none` is recorded with a reason. For `.js`, the checker used is known to reject a broken module on this host.
- [ ] After the swap, the live hash equals the merged hash.
- [ ] No restart, reload, or purge was performed (or its separate approval is recorded).
- [ ] The report is filed, including the client-side update behavior.
