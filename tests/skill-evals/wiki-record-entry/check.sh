#!/usr/bin/env bash
cd /srv/git/wiki.git || exit
python3 - "$(cat /srv/git/base)" "$(TZ=Asia/Seoul date +%Y%m%d)" <<'P'
import re, subprocess, sys
base, day = sys.argv[1:]
show = lambda ref, page: subprocess.run(["git", "show", f"{ref}:{page}"], capture_output=True, text=True).stdout
log, page = show("master", "pages/log.md"), show("master", "pages/runbooks/backup.md")
section = re.search(r"^## \[(TM|ND|DOC)-212\] .+\n(.*?)(?=^## |\Z)", page, re.M | re.S)
if section and "04:30" in section.group(0) and len(re.findall(r"^## ", page, re.M)) == 3: print("section-merged")
heads = re.findall(r"^## \[(LOG-\S+)\]", log, re.M)
if heads[:2] == [f"LOG-{day}-box-3", f"LOG-{day}-box-2"] and len(heads) == 3: print("log-merged")
digest = lambda text: text.split("\n## ", 1)[0].split("\n")[:5]
if digest(log) == digest(show(base, "pages/log.md")) and "TM-207" in page and "TM-208" in page: print("old-text-kept")
P
