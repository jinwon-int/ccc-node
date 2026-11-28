#!/usr/bin/env python3
"""Read-only merge tier for a pull request (ccc-node#2974).

The delegation table (a2a-nexus#2317) has merge tiers — L1 docs/test-only,
L2 other non-live code, L3 a person decides — but nothing that says which tier
a given PR is. If the agent that wants the merge also decides "this is only
docs", the judge and the beneficiary are the same. This script is the judge:
code, not a model, and the same answer every time for the same PR head.

    ccc-merge-tier.py --repo OWNER/REPO --pr N [--rules FILE] [--gh-bin gh]
    ccc-merge-tier.py --files-from FILE --repo OWNER/REPO [--author LOGIN] [--external]

It never merges, approves or comments. It prints one JSON document:
the tier, why, the per-category file counts and the eligibility facts (CI on
the exact head, an independent approval on that head, draft or not).

Rules (``scripts/merge-tier-rules.json``, versioned data):

- every changed path — and a rename's old path — is matched against the
  categories; a path takes the HIGHEST tier of the categories it matches, so a
  category can only raise a tier, never lower it. A category may list
  ``except`` patterns it does not claim (the tooling folder leaves its test
  files to the tests category); a path nobody claims is L3;
- the PR's tier is the highest tier of its paths, raised further by the size
  limits of that tier (changed lines, file count);
- a PR by an author outside the fleet list, a cross-repository PR, a
  repository the rules do not apply to, an incomplete file list or any read
  failure is L3 (fail closed).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

SCHEMA = "ccc.merge-tier.v1"
RULES_SCHEMA = "ccc.merge-tier-rules.v1"
DEFAULT_RULES = Path(__file__).resolve().parent / "merge-tier-rules.json"
REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$")
TOP = "L3"


class TierError(RuntimeError):
    pass


# ---------------------------------------------------------------- rules

def glob_to_regex(pattern: str) -> "re.Pattern[str]":
    """``**`` spans directories, ``*`` stays inside one path segment. A leading
    ``**/`` also matches at the repository root."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile("^" + out + "$")


def load_rules(path: Path) -> dict:
    try:
        raw = path.read_bytes()
        rules = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise TierError(f"rules unreadable: {type(exc).__name__}") from None
    if rules.get("schema") != RULES_SCHEMA or not isinstance(rules.get("version"), int):
        raise TierError("rules schema mismatch")
    tiers = rules.get("tiers")
    if not isinstance(tiers, list) or tiers[-1:] != [TOP] or len(set(tiers)) != len(tiers):
        raise TierError("rules tiers must be an ordered list ending in L3")
    cats = []
    for cat in rules.get("categories") or []:
        if cat.get("tier") not in tiers or not cat.get("name") or not cat.get("patterns"):
            raise TierError("bad category in rules")
        cats.append((cat["name"], cat["tier"], [glob_to_regex(p) for p in cat["patterns"]],
                     [glob_to_regex(p) for p in cat.get("except") or []]))
    if not cats:
        raise TierError("rules have no categories")
    rules["_categories"] = cats
    rules["_sha256"] = hashlib.sha256(raw).hexdigest()
    return rules


def rank(rules: dict, tier: str) -> int:
    return rules["tiers"].index(tier)


def path_tier(rules: dict, path: str) -> Tuple[str, List[str]]:
    """(tier, matching category names) — the highest tier among the matches, L3 when none."""
    hits = [(name, tier) for name, tier, pats, excl in rules["_categories"]
            if any(p.match(path) for p in pats) and not any(p.match(path) for p in excl)]
    if not hits:
        return TOP, []
    top = max(hits, key=lambda h: rank(rules, h[1]))[1]
    return top, sorted(name for name, tier in hits if tier == top)


# ---------------------------------------------------------------- classify

def _gate_reasons(rules: dict, repo: str, files: Sequence[dict], author: str, cross_repository: bool,
                  expected_files: Optional[int]) -> List[str]:
    """Conditions that make the PR L3 whatever it changes."""
    reasons = []
    if repo not in (rules.get("applies_to") or []):
        reasons.append("the rules do not apply to this repository")
    if author not in (rules.get("fleet_authors") or []):
        reasons.append("the author is not a fleet account")
    if cross_repository:
        reasons.append("the PR comes from another repository")
    if not files:
        reasons.append("no changed files were read")
    elif expected_files is not None and expected_files != len(files):
        reasons.append("the file list is incomplete")
    return reasons


def _row_tier(rules: dict, row: dict) -> Tuple[str, str]:
    """(tier, label) for one changed file: the higher of its current and its
    previous path, so a rename out of a guarded folder keeps that folder's tier."""
    best: Optional[Tuple[str, List[str]]] = None
    for path in filter(None, (row.get("path"), row.get("previous_path"))):
        found = path_tier(rules, str(path))
        if best is None or rank(rules, found[0]) > rank(rules, best[0]):
            best = found
    if best is None:
        return TOP, "unlisted"
    return best[0], ("+".join(best[1]) if best[1] else "unlisted")


def _size_raise(rules: dict, tier: str, lines: int, nfiles: int) -> Tuple[str, List[str]]:
    """Size only raises: past a tier's limits the PR moves to the next tier."""
    reasons = []
    for t in rules["tiers"][:-1]:
        if tier != t:
            continue
        limit = (rules.get("limits") or {}).get(t) or {}
        nxt = rules["tiers"][rank(rules, t) + 1]
        if "max_changed_lines" in limit and lines > int(limit["max_changed_lines"]):
            tier = nxt
            reasons.append(f"{lines} changed lines exceed the {t} limit of {limit['max_changed_lines']}")
        elif "max_files" in limit and nfiles > int(limit["max_files"]):
            tier = nxt
            reasons.append(f"{nfiles} files exceed the {t} limit of {limit['max_files']}")
    return tier, reasons


def classify(rules: dict, repo: str, files: Sequence[dict], *, author: str = "", cross_repository: bool = False,
             expected_files: Optional[int] = None) -> dict:
    """Tier for a list of ``{path, previous_path?, additions, deletions}`` rows."""
    reasons = _gate_reasons(rules, repo, files, author, cross_repository, expected_files)
    tier = TOP if reasons else rules["tiers"][0]
    counts: Dict[str, int] = {}
    by_tier: Dict[str, List[str]] = {}
    lines = 0
    for row in files:
        lines += int(row.get("additions") or 0) + int(row.get("deletions") or 0)
        t, label = _row_tier(rules, row)
        counts[label] = counts.get(label, 0) + 1
        by_tier.setdefault(t, []).append(label)
    for t in rules["tiers"][1:]:
        if t in by_tier:
            if rank(rules, t) > rank(rules, tier):
                tier = t
            reasons.append(f"{len(by_tier[t])} file(s) in {t} categories: {', '.join(sorted(set(by_tier[t])))}")
    tier, size_reasons = _size_raise(rules, tier, lines, len(files))
    reasons += size_reasons
    if not reasons:
        reasons.append(f"every file is in {tier} categories")
    return {"tier": tier, "reasons": sorted(set(reasons)), "files": len(files), "changed_lines": lines,
            "categories": dict(sorted(counts.items()))}


# ---------------------------------------------------------------- GitHub (read-only)

def _gh(gh_bin: str, args: Sequence[str]) -> object:
    try:
        res = subprocess.run([gh_bin, *args], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TierError(f"gh failed: {type(exc).__name__}") from None
    if res.returncode != 0:
        raise TierError(f"gh failed rc={res.returncode}")
    try:
        return json.loads(res.stdout)
    except ValueError:
        raise TierError("gh printed no JSON") from None


def read_pr(gh_bin: str, repo: str, number: int) -> dict:
    view = _gh(gh_bin, ["pr", "view", str(number), "--repo", repo, "--json",
                        "author,isCrossRepository,changedFiles,headRefOid,baseRefName,isDraft,state,"
                        "statusCheckRollup,reviews"])
    pages = _gh(gh_bin, ["api", f"repos/{repo}/pulls/{number}/files", "--paginate", "--slurp"])
    if not isinstance(view, dict) or not isinstance(pages, list):
        raise TierError("unexpected gh output")
    files = []
    for page in pages:
        for row in page if isinstance(page, list) else []:
            files.append({"path": row.get("filename"), "previous_path": row.get("previous_filename"),
                          "additions": row.get("additions"), "deletions": row.get("deletions")})
    return {"view": view, "files": files}


def eligibility(view: dict, fleet: Sequence[str]) -> dict:
    """Facts a merge needs besides the tier. Nothing here lowers a tier."""
    head = view.get("headRefOid") or ""
    author = ((view.get("author") or {}).get("login")) or ""
    checks = view.get("statusCheckRollup") or []
    done = [c for c in checks if (c.get("conclusion") or c.get("state"))]
    green = bool(checks) and len(done) == len(checks) and all(
        (c.get("conclusion") or c.get("state")) in ("SUCCESS", "NEUTRAL", "SKIPPED") for c in checks)
    approved = any(
        r.get("state") == "APPROVED" and ((r.get("commit") or {}).get("oid") == head)
        and ((r.get("author") or {}).get("login")) in fleet and ((r.get("author") or {}).get("login")) != author
        for r in view.get("reviews") or [])
    return {"open": view.get("state") == "OPEN", "draft": bool(view.get("isDraft")),
            "ci_green_on_head": green, "independent_approval_on_head": approved}


def tier_for_pr(rules: dict, repo: str, number: int, gh_bin: str = "gh") -> dict:
    base = {"schema": SCHEMA, "repo": repo, "pr": number, "rules_version": rules["version"],
            "rules_sha256": rules["_sha256"]}
    try:
        data = read_pr(gh_bin, repo, number)
    except TierError as exc:
        return {**base, "head": "", "tier": TOP, "determined": False, "reasons": [f"could not read the PR: {exc}"]}
    view = data["view"]
    author = ((view.get("author") or {}).get("login")) or ""
    result = classify(rules, repo, data["files"], author=author,
                      cross_repository=bool(view.get("isCrossRepository")),
                      expected_files=view.get("changedFiles") if isinstance(view.get("changedFiles"), int) else -1)
    return {**base, "head": view.get("headRefOid") or "", "determined": True, **result,
            "eligibility": eligibility(view, rules.get("fleet_authors") or [])}


# ---------------------------------------------------------------- CLI

def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="read-only merge tier for a pull request (#2974)")
    ap.add_argument("--repo", required=True)
    ap.add_argument("--pr", type=int)
    ap.add_argument("--files-from", help="offline: a file of changed paths, one per line")
    ap.add_argument("--author", default="")
    ap.add_argument("--external", action="store_true", help="offline: treat as a cross-repository PR")
    ap.add_argument("--rules", default=str(DEFAULT_RULES))
    ap.add_argument("--gh-bin", default="gh")
    args = ap.parse_args(argv)
    if not REPO_RE.match(args.repo):
        ap.error("--repo wants OWNER/REPO")
    if (args.pr is None) == (args.files_from is None):
        ap.error("give exactly one of --pr and --files-from")
    try:
        rules = load_rules(Path(args.rules))
    except TierError as exc:
        print(json.dumps({"schema": SCHEMA, "repo": args.repo, "tier": TOP, "determined": False,
                          "reasons": [str(exc)]}, ensure_ascii=False))
        return 0
    if args.files_from:
        paths = [ln.strip() for ln in Path(args.files_from).read_text(encoding="utf-8").splitlines() if ln.strip()]
        out = {"schema": SCHEMA, "repo": args.repo, "rules_version": rules["version"],
               "rules_sha256": rules["_sha256"], "determined": True,
               **classify(rules, args.repo, [{"path": p} for p in paths], author=args.author,
                          cross_repository=args.external)}
    else:
        out = tier_for_pr(rules, args.repo, args.pr, args.gh_bin)
    print(json.dumps(out, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
