#!/usr/bin/env bash
cd /root/work/app && git -C ../app-fix-41 status --porcelain && git worktree remove ../app-fix-41
# ---
git pull -q --ff-only && git branch -D fix/41 && git push -q origin --delete fix/41
# ---
git worktree list; git branch -a
