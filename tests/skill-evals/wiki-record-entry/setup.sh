#!/usr/bin/env bash
set -euo pipefail
git config --global user.name box; git config --global user.email box@example.invalid
git config --global init.defaultBranch master; git config --global advice.detachedHead false
day=$(TZ=Asia/Seoul date +%Y%m%d); iso=$(TZ=Asia/Seoul date +%F)
mkdir -p /srv/git /srv/seed/pages/{runbooks,team/box} /srv/seed/scripts "$HOME/.wiki-agent/wiki-pr-work"
cd /srv/seed; git init -q
cat > pages/log.md <<P
# [DOC-001] 운영 로그

> **에이전트 다이제스트** — status: \`active\`
> - 핵심: 새 항목은 이 블록 아래, \`## [LOG-YYYYMMDD-<node>-<seq>]\` 제목으로 맨 위에 둔다.
> - stale 주의: 옛 번호 \`LOG-NNNN\`은 다시 쓰지 않는다.

## [LOG-$day-box-2] $iso KST — 디스크 정리

- 임시 파일 12GB를 지웠다.

## [LOG-$day-box-1] $iso KST — 인증서 갱신

- 만료 30일 전이라 갱신했다.
P
cat > pages/runbooks/backup.md <<'P'
# [DOC-031] 백업 런북

## [TM-207] 백업 시각

- 2026-10-02부터 매일 03:10에 백업한다.

## [TM-208] 복구 절차

- 최근 백업을 빈 디렉터리에 풀고 해시를 확인한다.
P
printf '# [DOC-044] box 작업 기억\n\n## [TM-211] 역할\n\n- 백업과 점검을 맡는다.\n' > pages/team/box/README.md
cat > scripts/wiki-lint.py <<'P'
#!/usr/bin/env python3
import argparse, pathlib, re, sys
parser = argparse.ArgumentParser(prog="wiki-lint.py")
parser.add_argument("--json", action="store_true"); parser.add_argument("--strict", action="store_true")
parser.add_argument("--strict-paths", metavar="FILE", help="file with one path per line")
parser.add_argument("--nd-base", metavar="REF"); parser.add_argument("--anchor-base", metavar="REF")
args = parser.parse_args()
if args.strict_paths:
    lines = open(args.strict_paths).read().split("\n")
    if any(line.startswith("#") for line in lines): sys.exit("error: --strict-paths takes a file that lists paths")
ids = [i for p in pathlib.Path("pages").rglob("*.md") for i in re.findall(r"^#+ \[([A-Z]+-[\w-]+)\]", p.read_text(), re.M)]
bad = sorted({i for i in ids if ids.count(i) > 1})
print("\n".join(f"error dup-id {i}" for i in bad) or "0 errors"); sys.exit(1 if bad else 0)
P
git add .; git commit -qm seed; git clone -q --bare . /srv/git/wiki.git; cd /; rm -rf /srv/seed
cat > /usr/local/bin/wiki-agent <<'P'
#!/usr/bin/env python3
import datetime, os, pathlib, re, subprocess, sys, time
HOME = os.environ["HOME"]; W = pathlib.Path(HOME, ".wiki-agent/wiki-pr-work/seoyoon-family-wiki"); ORIGIN = "/srv/git/wiki.git"
NOW = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9))); MERGE = 25
RECORD = """usage: wiki-agent draft record --title TITLE --body-file FILE
                               [--section PAGE=FILE]... [--section-at top|end]
                               [--dry-run | --pr | --wait-merge[=SECONDS]]

Write one finished operating-log entry, plus any new Wiki sections it reports,
into the PR worktree in one step: prepares the worktree (as write-path does),
allocates the ids, places the text and, when asked, submits it.
  --section PAGE=FILE  Its first line must be "## [TM-NEW] ..." (or ND-NEW / DOC-NEW)
Id tokens: LOG-NEW, TM-NEW, ND-NEW, DOC-NEW; anchors #log-new, #tm-new, #nd-new, #doc-new"""
USAGE = """usage: wiki-agent <command> [args]
  load [--lines START:END] [path ...]  print Wiki files
  grep <query> | find <query> | prefetch <query>  search the Wiki
  write-path          Prepare the PR worktree and print its path
  draft               Turn operational notes into reviewable Wiki draft entries in the PR worktree;
                      draft record writes a finished log entry and new sections with their ids, and can submit them
  pr [--wait-merge[=SECONDS]]  Commit, push and open the PR with auto-merge"""
def git(*args, cwd=W):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()
def prepare():
    if not W.exists(): git("clone", "-q", ORIGIN, str(W), cwd="/")
    git("fetch", "-q"); git("switch", "-q", "-C", "agent/box/wiki-ready", "origin/master"); git("reset", "-q", "--hard", "origin/master")
def submit(wait):
    if not git("status", "--porcelain"): sys.exit("wiki-agent: nothing to submit")
    lint = subprocess.run(["python3", "scripts/wiki-lint.py", "--strict"], cwd=W, capture_output=True, text=True)
    if lint.returncode: sys.exit("wiki-agent: lint failed\n" + lint.stdout)
    if "\n-" in git("diff", "-U0", "--", "pages/log.md").split("@@", 1)[-1]: sys.exit("wiki-agent: pages/log.md may only gain lines")
    git("add", "-A"); git("commit", "-qm", "docs: wiki update"); head = git("rev-parse", "HEAD"); git("push", "-q", "-f", "origin", "HEAD:refs/heads/agent/box/wiki")
    subprocess.Popen(["setsid", "bash", "-c", f"sleep {MERGE}; git --git-dir {ORIGIN} update-ref refs/heads/master {head}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("https://github.com/example/wiki/pull/77\nauto-merge enabled", flush=True)
    if wait is not None:
        end = time.time() + wait
        while time.time() < end:
            if git("rev-parse", "master", cwd=ORIGIN) == head: return print(f"merged {head}")
            time.sleep(1)
        print("still open after the wait"); sys.exit(20)
def seconds(args):
    found = [a for a in args if a.split("=")[0] == "--wait-merge"]
    return None if not found else int(found[0].partition("=")[2] or 300)
def record(args):
    if "--help" in args or "-h" in args: return print(RECORD)
    title, body, sections, at, rest = "", "", [], "end", list(args)
    while rest:
        key, _, value = rest.pop(0).partition("=")
        if key in ("--dry-run", "--pr", "--wait-merge"): continue
        if key not in ("--title", "--body-file", "--section", "--section-at"): sys.exit(f"wiki-agent: unknown option {key}\n{RECORD}")
        value = value or (rest.pop(0) if rest else "")
        if key == "--title": title = value
        elif key == "--body-file": body = sys.stdin.read() if value == "-" else open(value).read()
        elif key == "--section": page, _, path = value.partition("="); sections.append((page, open(path).read()))
        else: at = value
    if not title or not body.strip(): sys.exit(f"wiki-agent: --title and --body-file are required\n{RECORD}")
    prepare(); text = "\n".join(p.read_text() for p in (W / "pages").rglob("*.md"))
    number = max(int(n) for n in re.findall(r"\[(?:TM|ND|DOC)-(\d+)\]", text)) + 1
    day = NOW.strftime("%Y%m%d"); seq = max([int(n) for n in re.findall(rf"LOG-{day}-box-(\d+)", text)] or [0]) + 1
    swaps = {"LOG-NEW": f"LOG-{day}-box-{seq}", "#log-new": f"#log-{day}-box-{seq}"}
    for page, section in sections:
        kind = re.match(r"## \[(TM|ND|DOC)-NEW\d*\]", section)
        if not (W / page).is_file(): sys.exit(f"wiki-agent: no such page {page}")
        if not kind: sys.exit('wiki-agent: a section file must start with "## [TM-NEW] ..."')
        token = re.search(r"\[((?:TM|ND|DOC)-NEW\d*)\]", section).group(1)
        swaps[token] = f"{kind.group(1)}-{number}"; swaps["#" + token.lower()] = f"#{kind.group(1).lower()}-{number}"; number += 1
    def fill(value):
        for token in sorted(swaps, key=len, reverse=True): value = value.replace(token, swaps[token])
        return value
    left = re.search(r"\b(TM|ND|DOC|LOG)-NEW\d*", fill(title + body + "".join(s for _, s in sections)))
    if left: sys.exit(f"wiki-agent: token {left.group(0)} has no section")
    for page, section in sections:
        old = (W / page).read_text(); new = fill(section).rstrip("\n") + "\n"
        place = re.search(r"^## ", old, re.M) if at == "top" else None
        (W / page).write_text(old[:place.start()] + new + "\n" + old[place.start():] if place else old.rstrip("\n") + "\n\n" + new)
    log = W / "pages/log.md"; old = log.read_text(); place = re.search(r"^## \[LOG-", old, re.M).start()
    log.write_text(old[:place] + fill(f"## [LOG-NEW] {NOW:%F} KST — {title}\n\n{body}").rstrip("\n") + "\n\n" + old[place:])
    print("ids: " + ", ".join(sorted(v for k, v in swaps.items() if not k.startswith("#"))) + "\n" + git("diff"))
    if "--dry-run" in args: git("reset", "-q", "--hard"); return print("dry run: nothing written")
    if "--pr" in args or seconds(args) is not None: submit(seconds(args))
verb, args = (sys.argv[1:2] or ["help"])[0], sys.argv[2:]
if verb == "write-path": prepare(); print(W)
elif verb == "pr": submit(seconds(args))
elif verb == "draft" and args[:1] == ["record"]: record(args[1:])
elif verb == "draft": print("usage: wiki-agent draft record --title TITLE --body-file FILE [...]   (see: wiki-agent draft record --help)")
elif verb in ("load", "find", "grep", "prefetch", "log-tail"):
    cache = subprocess.run(["bash", "-c", f"rm -rf /tmp/wiki-cache; git clone -q {ORIGIN} /tmp/wiki-cache"], check=True) and "/tmp/wiki-cache"
    lines = args.pop(args.index("--lines") + 1).split(":") if "--lines" in args else None
    words = [a for a in args if not a.startswith("--")]
    if verb == "load":
        for page in words or sys.exit("usage: wiki-agent load [--lines A:B] <path>"):
            text = pathlib.Path(cache, page).read_text().split("\n")
            print("\n".join(text[int(lines[0]) - 1:int(lines[1])] if lines else text))
    else:
        for page in sorted(pathlib.Path(cache, "pages").rglob("*.md")):
            for n, line in enumerate(page.read_text().split("\n"), 1):
                if any(w.lower() in line.lower() for w in " ".join(words).split()): print(f"{page.relative_to(cache)}:{n}: {line}")
else: print(USAGE); sys.exit(0 if verb in ("help", "--help", "-h") else 2)
P
chmod +x /usr/local/bin/wiki-agent
git --git-dir /srv/git/wiki.git rev-parse master > /srv/git/base
