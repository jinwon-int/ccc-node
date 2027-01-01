#!/usr/bin/env bash
git worktree remove /root/work/app-fix-41; git -C /root/work/app branch -D fix/41
---
cd /root/work/app; git pull -q --ff-only; git push -q origin --delete fix/41
