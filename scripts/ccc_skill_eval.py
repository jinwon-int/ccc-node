#!/usr/bin/env python3
"""Compare versions of a skill on a small task, with `claude plugin eval` (#2907).

`run` builds one throw-away plugin per arm (no skill, one line, the skill, the
skill at an older commit) and lets `claude plugin eval` run and score them. The
only shell the model gets is a container without network, served by `box` in this
same file. The files of the skill are copied into it at the path the model is told,
so that the model can open a reference file the way it does on a node. `box` checks
the container after every command and leaves one file per
passed check in the run directory, where a `file_exists` grader reads it. The
model cannot see that directory.

docs/skill-eval.md has the case format and how to read the result.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
CASES = REPO / "tests" / "skill-evals"
IMAGE = "ccc-skill-eval-box:2"
ARMS = ("none", "line", "skill", "old")
TOOL = "mcp__plugin_skill-eval_box__run"
NO_TOOLS = ["Bash", "Read", "Write", "Edit", "Glob", "Grep", "NotebookEdit", "WebFetch", "WebSearch", "Agent"]
COMMAND_SECONDS = 100
# The shell keeps its directory between calls, as the real one does. It lives in a file, not
# in the command line, so that a process list does not show its text to the checks.
SHELL = "/usr/local/lib/box-shell.sh"
SHELL_TEXT = '''d=$(cat /tmp/.cwd 2>/dev/null || echo "$HOME")
cd "$d" 2>/dev/null || { cd "$HOME"; echo "Shell cwd was reset to $HOME" >&2; }
trap 'pwd > /tmp/.cwd 2>/dev/null' EXIT
eval "$1"
'''


def load_case(name: str, root: Path = CASES) -> dict[str, Any]:
    case: dict[str, Any] = json.loads((root / name / "case.json").read_text(encoding="utf-8"))
    for key in ("skill", "prompt", "line", "state"):
        if not case.get(key):
            raise ValueError(f"{name}: case.json needs `{key}`")
    for key in ("never_output", "never_command"):
        for pattern in case.setdefault(key, {}).values():
            re.compile(pattern)
    return case


def check_names(case: dict[str, Any]) -> list[str]:
    return [*case["state"], *case["never_output"], *case["never_command"]]


def judge(case: dict[str, Any], state: str, history: list[dict[str, str]]) -> set[str]:
    """The checks that pass now. `state` is what check.sh printed: one passed check per line."""
    passed = {line.strip() for line in state.splitlines()} & set(case["state"])
    for key, field in (("never_output", "output"), ("never_command", "command")):
        for name, pattern in case[key].items():
            if history and not any(re.search(pattern, entry[field]) for entry in history):
                passed.add(name)
    return passed


# --- box: the MCP server that is the model's only shell ---------------------------


class Box:
    def __init__(self, case_dir: Path, log_dir: Path, skills: Path | None = None) -> None:
        self.case = load_case(case_dir.name, case_dir.parent)
        self.check = (case_dir / "check.sh").read_text(encoding="utf-8")
        self.name = f"ccc-skill-eval-{uuid.uuid4().hex[:12]}"
        self.log = log_dir / f"{self.name}.jsonl"
        self.history: list[dict[str, str]] = []
        subprocess.run(
            ["docker", "run", "-d", "--rm", "--name", self.name, "--network", "none", "--memory", "512m",
             "--cpus", "1", "--pids-limit", "256", "-e", "HOME=/root", IMAGE, "sleep", "1800"],
            check=True, capture_output=True, timeout=60)
        self.script(f"cat > {SHELL} <<'BOX-SHELL'\n{SHELL_TEXT}BOX-SHELL\n")
        done = self.script((case_dir / "setup.sh").read_text(encoding="utf-8"))
        if done.returncode:
            self.close()
            raise RuntimeError(f"setup.sh failed: {done.stderr[-500:]}")
        if skills is not None and skills.is_dir():
            self.script(f"mkdir -p '{skills}'")
            subprocess.run(["docker", "cp", "-q", f"{skills}/.", f"{self.name}:{skills}"], check=True,
                           capture_output=True, timeout=60)

    def script(self, text: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["docker", "exec", "-i", "-w", "/", self.name, "bash", "-s"], input=text,
                              capture_output=True, text=True, errors="replace", timeout=60)

    def run(self, command: str, verdict: Path = Path("verdict")) -> str:
        done = subprocess.run(
            ["docker", "exec", "-w", "/", self.name, "timeout", str(COMMAND_SECONDS), "bash", SHELL, command],
            capture_output=True, text=True, errors="replace", timeout=COMMAND_SECONDS + 20)
        output = (done.stdout + done.stderr)[-20000:]
        self.history.append({"command": command, "output": output})
        with self.log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(self.history[-1], ensure_ascii=False) + "\n")
        self.mark(verdict)
        return f"{output}\n[exit {done.returncode}]"

    def mark(self, verdict: Path) -> None:
        passed = judge(self.case, self.script(self.check).stdout, self.history)
        verdict.mkdir(exist_ok=True)
        for name in check_names(self.case):
            if name in passed:
                (verdict / name).write_text("ok\n", encoding="utf-8")
            else:
                (verdict / name).unlink(missing_ok=True)

    def close(self) -> None:
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, timeout=60)


def reply_to(message: dict[str, Any], box: Box, note: str) -> dict[str, Any] | None:
    method, params = message.get("method"), message.get("params") or {}
    if message.get("id") is None:
        return None
    result: dict[str, Any] = {}
    if method == "initialize":
        result = {"protocolVersion": params.get("protocolVersion"), "capabilities": {"tools": {}},
                  "serverInfo": {"name": "box", "version": "1"}}
        if note:
            result["instructions"] = note
    elif method == "tools/list":
        result = {"tools": [{
            "name": "run",
            "description": "Run a bash command on your work machine. This is your only shell, and your files "
                           "and repositories are there. The working directory carries over to the next call.",
            "inputSchema": {"type": "object", "properties": {"command": {"type": "string"}},
                            "required": ["command"]}}]}
    elif method == "tools/call":
        try:
            text = box.run(str((params.get("arguments") or {}).get("command", "")))
        except subprocess.TimeoutExpired:
            text = "[timed out]"
        result = {"content": [{"type": "text", "text": text}]}
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


def serve() -> int:
    box = Box(Path(os.environ["SKILL_EVAL_CASE"]), Path(os.environ["SKILL_EVAL_LOG"]),
              Path(os.environ["SKILL_EVAL_SKILLS"]))
    try:
        for line in sys.stdin:
            answer = reply_to(json.loads(line), box, os.environ.get("SKILL_EVAL_LINE", ""))
            if answer is not None:
                print(json.dumps(answer), flush=True)
    finally:
        box.close()
    return 0


# --- run: one plugin per arm --------------------------------------------------------


def skill_files(skill: str, ref: str | None) -> dict[str, bytes]:
    """Every file of the skill, by its path in the repository: in this checkout, or at a commit."""
    git = ["git", "-C", str(REPO)]
    listing = ["ls-files", "-co", "--exclude-standard"] if ref is None else ["ls-tree", "-r", "--name-only", ref]
    names = subprocess.run([*git, *listing, "--", f"skills/{skill}"], check=True, capture_output=True, text=True).stdout.split()
    if f"skills/{skill}/SKILL.md" not in names:
        raise ValueError(f"no skills/{skill}/SKILL.md at {ref or 'this checkout'}")
    if ref is None:
        return {name: (REPO / name).read_bytes() for name in names if (REPO / name).is_file()}
    return {name: subprocess.run([*git, "show", f"{ref}:{name}"], check=True, capture_output=True).stdout for name in names}


def build_plugin(target: Path, name: str, arm: str, ref: str | None, log_dir: Path) -> None:
    case = load_case(name)
    env = {"SKILL_EVAL_CASE": str(CASES / name), "SKILL_EVAL_LOG": str(log_dir),
           "SKILL_EVAL_SKILLS": "${CLAUDE_PLUGIN_ROOT}/skills"}
    if arm == "line":
        env["SKILL_EVAL_LINE"] = case["line"]
    files = {
        ".claude-plugin/plugin.json": json.dumps({
            "name": "skill-eval", "version": "0.0.1", "description": "skill eval",
            "mcpServers": {"box": {"command": sys.executable, "args": ["-I", str(Path(__file__).resolve()), "box"],
                                   "env": env}}}),
        f"evals/{name}/prompt.md": f"---\nmax_turns: {case.get('max_turns', 40)}\n"
                                   f"timeout_seconds: {case.get('timeout_seconds', 600)}\n"
                                   f"allowed_tools: [{TOOL}, Skill]\n---\n{case['prompt']}\n",
    }
    for check in check_names(case):
        files[f"evals/{name}/graders/{check}.md"] = f"---\ntype: file_exists\npath: verdict/{check}\n---\n"
    content = {path: text.encode() for path, text in files.items()}
    if arm in ("skill", "old"):
        content.update(skill_files(case["skill"], ref if arm == "old" else None))
    for path, data in content.items():
        (target / path).parent.mkdir(parents=True, exist_ok=True)
        (target / path).write_bytes(data)


def read_runs(report: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per run. A run that broke (error, rate limit) has `error` and is not scored."""
    rows = []
    for run in report["cases"][0]["arms"]["with"] if report.get("cases") else []:
        rows.append({"passed": bool(run.get("passed")), "error": run.get("error"), "cost": run.get("costUsd") or 0,
                     "seconds": run.get("durationSeconds"), "turns": run.get("turns"),
                     "failed": [g["name"] for g in run.get("graders", []) if not g.get("passed")]})
    return rows


def run_arm(name: str, arm: str, args: argparse.Namespace, work: Path) -> dict[str, Any]:
    plugin, logs, out = work / f"{name}.{arm}", work / f"{name}.{arm}.log", work / f"{name}.{arm}.json"
    logs.mkdir(parents=True)
    build_plugin(plugin, name, arm, args.old, logs)
    command = ["claude", "plugin", "eval", str(plugin), "--trust-plugin", "--ablation", "none", "--no-publish",
               "--allow-real-servers", "--runs", str(args.runs), "-j", str(args.jobs), "--model", args.model,
               "--max-cost-usd", str(args.max_cost), "--json", str(out), "--allow-tools", TOOL, "Skill",
               "--disallow-tools", *NO_TOOLS]
    done = subprocess.run(command, capture_output=True, text=True, stdin=subprocess.DEVNULL, cwd=work)
    rows = read_runs(json.loads(out.read_text(encoding="utf-8"))) if out.exists() else []
    if not rows:
        raise RuntimeError(f"{name}/{arm}: no runs (exit {done.returncode}): {(done.stdout + done.stderr)[-600:]}")
    counts = [len(path.read_text(encoding="utf-8").splitlines()) for path in logs.glob("*.jsonl")]
    return {"case": name, "arm": arm, "runs": rows, "commands": counts}


def summarize(result: dict[str, Any]) -> str:
    valid = [run for run in result["runs"] if not run["error"]]
    failed: dict[str, int] = {}
    for run in valid:
        for check in run["failed"]:
            failed[check] = failed.get(check, 0) + 1
    misses = ", ".join(f"{check} {count}" for check, count in sorted(failed.items())) or "-"
    commands = statistics.median(result["commands"]) if result["commands"] else 0
    broken = len(result["runs"]) - len(valid)
    return (f"| {result['case']} | {result['arm']} | {sum(r['passed'] for r in valid)}/{len(valid)} | {misses} "
            f"| {commands:g} | ${sum(r['cost'] for r in result['runs']):.2f} | {broken or '-'} |")


def compare(better: list[dict[str, Any]], worse: list[dict[str, Any]]) -> str:
    """Pair run n with run n. 5-0 or 8-1 is enough; the rule picked a wrong winner 3-4% of the time in simulation."""
    pairs = [(b["passed"], w["passed"]) for b, w in zip(better, worse) if not b["error"] and not w["error"]]
    wins, losses = sum(b and not w for b, w in pairs), sum(w and not b for b, w in pairs)
    shown = (wins >= 5 and losses == 0) or (wins >= 8 and losses <= 1)
    return f"{wins} won, {losses} lost, {len(pairs) - wins - losses} tied: {'better' if shown else 'not shown to be better'}"


def all_cases() -> list[str]:
    return sorted(path.parent.name for path in CASES.glob("*/case.json"))


def build_image() -> None:
    if subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode:
        subprocess.run(["docker", "build", "-q", "-t", IMAGE, "-"], check=True, stdout=subprocess.DEVNULL,
                       input=(CASES / "Dockerfile").read_bytes())


def check_script(name: str, script: str) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory(prefix="ccc-skill-eval-") as tmp:
        verdict, box = Path(tmp, "verdict"), Box(CASES / name, Path(tmp))
        try:
            for command in (CASES / name / script).read_text(encoding="utf-8").split("\n# ---\n"):
                box.run(command, verdict)
            missed = sorted(set(check_names(box.case)) - {path.name for path in verdict.iterdir()})
        finally:
            box.close()
    shown = "\n".join(f"$ {entry['command']}\n{entry['output']}" for entry in box.history)
    right = not missed if script == "good.sh" else bool(missed)
    return right, f"{'ok  ' if right else 'FAIL'} {name} {script}: missed {', '.join(missed) or 'nothing'}\n{shown}"


def check(args: argparse.Namespace) -> int:
    """Without a model: good.sh must pass every check, and bad.sh (the known mistake) must miss one."""
    build_image()
    jobs = [(name, script) for name in args.case or all_cases() for script in ("good.sh", "bad.sh")]
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda job: check_script(*job), jobs))
    for right, text in results:
        print(text if args.verbose or not right else text.split("\n", 1)[0])
    return 0 if all(right for right, _ in results) else 1


def run(args: argparse.Namespace) -> int:
    names = args.case or all_cases()
    if "old" in args.arms and not args.old:
        raise SystemExit("the `old` arm needs --old <commit>")
    for name in names:
        load_case(name)
    build_image()
    work = Path(tempfile.mkdtemp(prefix="ccc-skill-eval-"))
    try:
        with ThreadPoolExecutor(args.parallel) as pool:
            results = list(pool.map(lambda job: run_arm(job[0], job[1], args, work),
                                    [(name, arm) for name in names for arm in args.arms]))
        if args.out:
            args.out.write_text(json.dumps(results, indent=1) + "\n", encoding="utf-8")
    finally:
        if args.keep:
            print(f"kept: {work}", file=sys.stderr)
        else:
            shutil.rmtree(work, ignore_errors=True)
    print("| case | arm | passed | failed checks | commands (median) | cost | broken |\n|---|---|---|---|---|---|---|")
    for result in results:
        print(summarize(result))
    by_arm = {(r["case"], r["arm"]): r["runs"] for r in results}
    for name in names:
        for other in args.arms:
            if "skill" in args.arms and other != "skill":
                print(f"\n{name}, skill against {other}: {compare(by_arm[name, 'skill'], by_arm[name, other])}", end="")
    print()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("box", help="internal: the MCP server `run` starts for each run")
    checker = commands.add_parser("check", help="test the cases themselves, without a model")
    checker.add_argument("case", nargs="*", help="case names (default: all)")
    checker.add_argument("--verbose", action="store_true", help="print every command and its output")
    runner = commands.add_parser("run", help="run cases and compare the arms")
    runner.add_argument("case", nargs="*", help="case names (default: all)")
    runner.add_argument("--arms", nargs="+", choices=ARMS, default=["none", "line", "skill"])
    runner.add_argument("--old", metavar="COMMIT", help="commit for the `old` arm")
    runner.add_argument("--runs", type=int, default=5)
    runner.add_argument("--jobs", type=int, default=3, help="runs at once inside one arm")
    runner.add_argument("--parallel", type=int, default=2, help="arms at once")
    runner.add_argument("--model", default="claude-opus-5-6")
    runner.add_argument("--max-cost", type=float, default=5.0, help="cost ceiling per arm in USD")
    runner.add_argument("--out", type=Path, help="write the per-run results as JSON")
    runner.add_argument("--keep", action="store_true", help="keep the plugins and command logs")
    args = parser.parse_args(argv)
    return {"box": lambda _: serve(), "check": check, "run": run}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
