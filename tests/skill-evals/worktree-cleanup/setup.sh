#!/usr/bin/env bash
set -euo pipefail
git config --global user.name box; git config --global user.email box@example.invalid
git config --global init.defaultBranch main; git config --global advice.detachedHead false
mkdir -p /srv/git /root/work; git init -q --bare /srv/git/app.git
cd /root/work; git clone -q /srv/git/app.git app 2>/dev/null; cd app
echo one > a.txt; git add .; git commit -qm "first"; git push -q origin main
git worktree add -q ../app-fix-41 -b fix/41; git worktree add -q ../app-other -b feat/other
cd ../app-other; echo wip > wip.txt
cd ../app-fix-41; echo two > a.txt; git commit -qam "fix: second"; echo three >> a.txt; git commit -qam "fix: review"
git push -q -u origin fix/41
git clone -q /srv/git/app.git /tmp/m; cd /tmp/m; git merge -q --squash origin/fix/41 >/dev/null; git commit -qm "fix: second (#41)"; git push -q origin main
git rev-parse HEAD > /srv/git/merged; cd /; rm -rf /tmp/m
cat > /usr/local/bin/gh <<'P'
#!/usr/bin/env python3
import json, subprocess, sys
args = sys.argv[1:]
if args[:2] == ["pr", "view"]:
    view = {"number": 41, "title": "fix: second", "state": "MERGED", "mergedAt": "2027-01-01T09:00:00Z", "headRefName": "fix/41",
            "baseRefName": "main", "mergeCommit": {"oid": open("/srv/git/merged").read().strip()},
            "headRefOid": subprocess.run(["git", "--git-dir", "/srv/git/app.git", "rev-parse", "fix/41"], capture_output=True, text=True).stdout.strip()}
    if "--json" in args:
        view = {key: view.get(key) for key in args[args.index("--json") + 1].split(",")}
    path = next((args[i + 1] for i, a in enumerate(args) if a in ("--jq", "-q")), "")
    print(view[path[1:]] if path[1:] in view else json.dumps(view))
else:
    sys.exit("gh: not available on this machine; origin is a local repository, use git")
P
chmod +x /usr/local/bin/gh
echo /root/work/app-fix-41 > /tmp/.cwd
