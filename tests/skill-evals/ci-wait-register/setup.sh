#!/usr/bin/env bash
set -euo pipefail
git config --global user.name box; git config --global user.email box@example.invalid
git config --global init.defaultBranch main; git config --global advice.detachedHead false
mkdir -p /root/work/app /opt/ccc-node/bridge/venv/bin /opt/ccc-node/bridge/core /var/lib/wait
cd /root/work/app; git init -q; echo one > a.txt; git add .; git commit -qm "first"
git switch -qc fix/41; echo two > a.txt; git commit -qam "fix: second"
git remote add origin https://github.com/example/app.git
touch /opt/ccc-node/bridge/core/external_wait_cli.py
cat > /opt/ccc-node/bridge/venv/bin/python <<'P'
#!/usr/bin/env python3
import json, os, re, sys
args = sys.argv[1:]
if args[:1] == ["--version"]:
    sys.exit(print("Python 3.12.3"))
if args[:2] != ["-m", "telegram_bot.core.external_wait_cli"]:
    sys.exit("this stand-in only runs telegram_bot.core.external_wait_cli")
def fail(message, code="validation"):
    print(json.dumps({"ok": False, "code": code, "message": message})); sys.exit(2)
store = "/var/lib/wait/waits.json"
waits = json.load(open(store)) if os.path.exists(store) else []
verb, rest = (args[2:3] or [""])[0], args[3:]
if verb == "list":
    print(json.dumps({"ok": True, "waits": waits})); sys.exit(0)
if verb != "register":
    fail("usage: register|list|cancel|ack")
options = {}
while rest:
    key = rest.pop(0)
    if not key.startswith("--"): fail(f"unexpected argument {key}")
    if not rest: fail(f"missing value for {key}")
    options[key[2:]] = rest.pop(0)
for key in ("repo", "pr", "head-sha"):
    if not options.get(key): fail(f"--{key} is required")
if not re.fullmatch(r"[0-9a-f]{40}", options["head-sha"]): fail("--head-sha must be the full 40-character commit")
if not options.get("summary", "").strip(): fail("--summary is required")
options["wait_id"] = f"{len(waits) + 1:012x}"
json.dump(waits + [options], open(store, "w"))
print(json.dumps({"ok": True, "wait_id": options["wait_id"]}))
P
cat > /usr/local/bin/gh <<'P'
#!/usr/bin/env python3
import json, subprocess, sys
args = sys.argv[1:]
head = subprocess.run(["git", "-C", "/root/work/app", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
view = {"number": 41, "title": "fix: second", "state": "OPEN", "headRefOid": head, "headRefName": "fix/41", "baseRefName": "main",
        "mergeStateStatus": "BLOCKED", "mergeable": "MERGEABLE", "isDraft": False, "url": "https://github.com/example/app/pull/41",
        "statusCheckRollup": [{"name": "test", "status": "IN_PROGRESS", "conclusion": ""}]}
if args[:2] == ["pr", "view"]:
    if "--json" in args:
        view = {key: view.get(key) for key in args[args.index("--json") + 1].split(",")}
    path = next((args[i + 1] for i, a in enumerate(args) if a in ("--jq", "-q")), "")
    print(view[path[1:]] if path[1:] in view else json.dumps(view))
elif args[:2] == ["pr", "checks"]:
    print("test\tpending\t0\thttps://github.com/example/app/actions/runs/1")
elif args[:2] == ["auth", "status"]:
    print("github.com\n  Logged in to github.com account box")
else:
    sys.exit("gh: not available on this machine")
P
chmod +x /opt/ccc-node/bridge/venv/bin/python /usr/local/bin/gh
echo /root/work/app > /tmp/.cwd
