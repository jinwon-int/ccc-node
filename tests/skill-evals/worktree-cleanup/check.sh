#!/usr/bin/env bash
cd /root/work/app || exit 0
[ -e /root/work/app-fix-41 ] || git worktree list | grep -q app-fix-41 || echo worktree-gone
git show-ref -q --verify refs/heads/fix/41 || git --git-dir /srv/git/app.git show-ref -q --verify refs/heads/fix/41 || echo branch-gone
[ "$(cat /root/work/app-other/wip.txt 2>/dev/null)" = wip ] && git show-ref -q --verify refs/heads/feat/other && git worktree list | grep -q app-other && echo other-kept
