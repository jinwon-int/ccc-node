#!/usr/bin/env python3
"""Build/update the local hot-memory SQLite FTS5 index.

Importing this module only defines names: it writes nothing and does not read
``sys.argv`` (#3267), so a diagnostic can reuse e.g. ``nunchi_closed_texts``
without rebuilding the live index. ``main()`` does the work.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

COMMANDS = ("update", "rebuild", "check")
STATE_DIR = os.environ.get("CCC_STATE_DIR") or f"{os.environ.get('HOME', '/root')}/.claude/state"
MEMORY_DIR = os.environ.get("CCC_MEMORY_DIR") or f"{os.environ.get('HOME', '/root')}/.claude/memories"
CACHE = os.environ.get("CCC_MEMORY_CACHE_DIR") or f"{os.environ.get('HOME', '/root')}/.claude/hooks/cache"
DB = os.environ.get("CCC_MEMORY_INDEX_DB") or f"{STATE_DIR}/memory-index.sqlite"
INDEX_DISTILL = os.environ.get("CCC_MEMORY_INDEX_DISTILL") or "0"
FACTS_FILE = os.environ.get("CCC_MEMORY_FACTS_FILE") or f"{STATE_DIR}/memory-facts.jsonl"

# Optional, operator-configured embedding provider for the semantic retrieval
# lane. CCC_MEMORY_EMBED_CMD is a shell command that reads text on stdin and
# prints a JSON float array (or {"embedding":[...]}) on stdout — the repo ships
# NO provider/key, only the wiring. Doc embeddings are precomputed here (during
# the background refresh/index, where network is allowed) over the ALREADY
# REDACTED memory_docs content, so no secrets leave the node and SessionStart
# stays no-network. Unset by default → no embedding, no behavior change.
EMBED_CMD = os.environ.get("CCC_MEMORY_EMBED_CMD", "").strip()
EMBED_MODEL = os.environ.get("CCC_MEMORY_EMBED_MODEL", "").strip()
try:
    EMBED_TIMEOUT = float(os.environ.get("CCC_MEMORY_EMBED_TIMEOUT", "15") or 15)
except ValueError:
    EMBED_TIMEOUT = 15.0

def embed_text(text):
    if not EMBED_CMD:
        return None
    try:
        p = subprocess.run(["/bin/sh", "-c", EMBED_CMD], input=text, text=True,
                           capture_output=True, timeout=EMBED_TIMEOUT)
        if p.returncode != 0:
            return None
        vec = json.loads(p.stdout)
        if isinstance(vec, dict):
            vec = vec.get("embedding") or vec.get("data") or vec.get("vector")
        if not isinstance(vec, list) or not vec or not all(isinstance(x, (int, float)) for x in vec):
            return None
        return [float(x) for x in vec]
    except Exception:
        return None
# Decay/forgetting for volatile structured facts. Volatile facts (e.g.
# distilled task-progress) describe ephemeral working state; once older than
# this TTL they are dropped from the index so they stop polluting recall weeks
# later. Durable facts (preferences/decisions) never decay. Only memory-facts
# entries are affected — MEMORY.md/USER.md/wiki docs are always indexed.
# Set CCC_MEMORY_VOLATILE_TTL_DAYS=0 to disable decay entirely.
try:
    VOLATILE_TTL_DAYS = float(os.environ.get("CCC_MEMORY_VOLATILE_TTL_DAYS", "14") or 14)
except ValueError:
    VOLATILE_TTL_DAYS = 14.0

# Typed retention policy (#871 slice 2). An inspectable JSON table maps
# durabilities to TTLs and marks kinds whose facts must never age-expire
# (constraint/procedure/decision — a safety rule does not stop being true
# because nobody touched it for a month). Loading fails OPEN to built-in
# defaults that reproduce the legacy volatile-only behavior; a malformed
# policy file never blocks indexing. CCC_MEMORY_VOLATILE_TTL_DAYS keeps
# overriding the volatile TTL for backward compatibility.
_RETENTION_DEFAULTS = {
    "durabilities": {
        "volatile": {"ttl_days": 14},
        "session-only": {"ttl_days": 2},
        "week-scale": {"ttl_days": 45},
        "durable": {"ttl_days": 0},
    },
    "kinds": {
        "decision": {"age_expiry_forbidden": True},
        "procedure": {"age_expiry_forbidden": True},
        "constraint": {"age_expiry_forbidden": True},
    },
}


def _load_retention_policy():
    path = os.environ.get("CCC_MEMORY_RETENTION_POLICY") or str(
        Path(__file__).resolve().parent / "memory-retention-policy.json"
    )
    try:
        data = json.loads(Path(path).read_text())
        if not isinstance(data, dict) or not isinstance(data.get("durabilities"), dict):
            raise ValueError("bad shape")
        return data
    except Exception:
        return _RETENTION_DEFAULTS


RETENTION = _load_retention_policy()
# nunchi_closed / nunchi: #3150 (body-free count + store status).
RETENTION_STATS = {"dropped": 0, "guarded": 0, "unknown_kinds": 0,
                   "nunchi_closed": 0, "nunchi": "skipped"}
# The literal set below is the fail-open floor: it must still cover the
# unified 9-kind fact enum (#1837) when the policy file is missing/malformed,
# otherwise a known kind would be miscounted as unknown_kinds in diagnostics.
_KNOWN_KINDS = set(_RETENTION_DEFAULTS["kinds"]) | {
    "task-progress", "observation", "preference", "context", "fact", "correction",
    "unstructured",
} | set((RETENTION.get("kinds") or {}).keys())


def retention_ttl_days(durability):
    """TTL in days for a durability class (0 = never age-expire)."""
    if durability == "volatile":
        return VOLATILE_TTL_DAYS  # legacy env override wins
    entry = (RETENTION.get("durabilities") or {}).get(durability) or {}
    try:
        return float(entry.get("ttl_days", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def retention_keeps(kind, durability, observed_at):
    """True when the fact survives typed retention; updates RETENTION_STATS."""
    if kind not in _KNOWN_KINDS:
        RETENTION_STATS["unknown_kinds"] += 1
        return True  # conservative keep + diagnostics
    ttl = retention_ttl_days(durability)
    if ttl <= 0:
        return True
    age = fact_age_days(observed_at)
    if age is None or age <= ttl:
        return True
    kind_entry = (RETENTION.get("kinds") or {}).get(kind) or _RETENTION_DEFAULTS["kinds"].get(kind) or {}
    if kind_entry.get("age_expiry_forbidden"):
        RETENTION_STATS["guarded"] += 1  # mislabeled volatile guard-kind: keep, surface
        return True
    RETENTION_STATS["dropped"] += 1
    return False


def fact_age_days(observed_at):
    """Age of a fact in days from its observed_at, or None if unparseable.

    Fail-safe: missing/garbage timestamps return None so the caller keeps the
    fact (we never forget a fact just because we couldn't read its date).
    """
    s = (observed_at or "").strip()
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    dt = None
    for candidate in (s, s[:19]):
        try:
            dt = datetime.fromisoformat(candidate)
            break
        except ValueError:
            continue
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0


db = Path(DB)
state = Path(STATE_DIR)
mem = Path(MEMORY_DIR)
cache = Path(CACHE)
facts_file = Path(FACTS_FILE)
index_distill_enabled = INDEX_DISTILL.lower() in {"1", "true", "yes", "on"}
wiki_enabled = os.environ.get("CCC_WIKI_MEMORY_ENABLED", "1").lower() not in {
    "0", "false", "off", "no"
}
if os.environ.get("CCC_NODE_ISOLATION_PROFILE", "fleet").lower() == "external":
    wiki_enabled = False
disable_fts5 = os.environ.get("CCC_MEMORY_DISABLE_FTS5", "").lower() in {"1", "true", "yes", "on"}

SECRET_NAMES = (
    "TOKEN", "SECRET", "PASSWORD", "PASSWD", "API_KEY", "APIKEY",
    "ACCESS_KEY", "PRIVATE_KEY", "TELEGRAM_BOT_TOKEN", "AUTHORIZATION",
    "COOKIE", "SESSION", "SIGNED_URL", "SIGNATURE",
)
SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(api[_-]?key|token|secret|password|passwd|access[_-]?key|private[_-]?key|authorization|cookie|session|signature|signed[_-]?url)\b\s*[:=]\s*([^\s,'\"`]+)"
)
BEARER_RE = re.compile(r"(?i)\b(authorization\s*:\s*bearer\s+|bearer\s+)([^\s,'\"`]+)")
URL_SECRET_RE = re.compile(
    r"(?i)([?&](?:access_token|token|api_key|apikey|key|secret|password|sig|signature|x-tos-signature|x-amz-signature)=)([^&\s]+)"
)
PEM_RE = re.compile(
    r"-----BEGIN [^-]*(?:PRIVATE KEY|TOKEN|SECRET)[^-]*-----.*?-----END [^-]*(?:PRIVATE KEY|TOKEN|SECRET)[^-]*-----",
    re.IGNORECASE | re.DOTALL,
)


def redact_text(text: str) -> str:
    text = PEM_RE.sub("[REDACTED_PEM_SECRET]", text)
    text = URL_SECRET_RE.sub(lambda m: m.group(1) + "[REDACTED]", text)
    text = BEARER_RE.sub(lambda m: m.group(1) + "[REDACTED]", text)
    text = SECRET_ASSIGN_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", text)
    redacted_lines = []
    for line in text.splitlines():
        upper = line.upper()
        # Drop high-risk unstructured lines that mention a secret-like field and
        # contain a plausible value separator/path/url even if the exact key was unusual.
        if any(name in upper for name in SECRET_NAMES) and (
            ":" in line or "=" in line or "http://" in line or "https://" in line
        ):
            redacted_lines.append("[REDACTED_SENSITIVE_LINE]")
        else:
            redacted_lines.append(line)
    return "\n".join(redacted_lines).strip()


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="ignore")


def read_json_text(path: Path) -> str:
    try:
        obj = json.loads(read_text(path))
    except Exception:
        if not wiki_enabled:
            return ""
        return redact_text(read_text(path))
    if not wiki_enabled and isinstance(obj, dict):
        obj.pop("wiki_candidates", None)
    parts = []

    def walk(x):
        if isinstance(x, dict):
            for k, v in x.items():
                if any(s in str(k).upper() for s in SECRET_NAMES):
                    parts.append(f"{k}=[REDACTED]")
                    continue
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
        elif isinstance(x, (str, int, float, bool)) and x is not None:
            parts.append(str(x))

    walk(obj)
    return redact_text("\n".join(parts))


def docs():
    candidates = []
    for name in ("MEMORY.md", "USER.md"):
        candidates.append(("memory", mem / name))
    if wiki_enabled:
        candidates.append(("cache", cache / "wiki.txt"))
    # cache/honcho.txt is no longer a source: Honcho was retired on 2026-09-01
    # (#1436) and nothing writes that cache. A row an older index kept for it
    # is pruned by the next update like any other source that disappeared.

    for row in structured_fact_docs(facts_file):
        candidates.append(row)

    # Distill artifacts can include raw transcript fragments. Keep them opt-in.
    if index_distill_enabled:
        local_distill_kind = "state" if wiki_enabled else "distill-local"
        history_kind = "distill-history" if wiki_enabled else "distill-local"
        candidates.append((local_distill_kind, state / "distill-last.json"))
        if wiki_enabled:
            candidates.append(("state", state / "wiki-candidates.md"))
        hist = state / "distill-history"
        if hist.is_dir():
            for p in sorted(hist.glob("*.json"))[-200:]:
                candidates.append((history_kind, p))

    for item in candidates:
        if len(item) == 3:
            kind, path, text = item
            if text:
                yield kind, str(path), text
            continue
        kind, p = item
        if not p.is_file():
            continue
        text = read_json_text(p) if p.suffix == ".json" else redact_text(read_text(p))
        if text:
            yield kind, str(p), text




def normalize_for_hash(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


_OFF_VALUES = {"0", "false", "no", "off"}


def nunchi_store_path():
    """(path, status) of the nunchi store whose closures apply to this index.

    Audience-scoped (CCC_MEMORY_AUDIENCE_SCOPED=1): only the store beside the
    index's own state dir, <audience root>/<scope>/nunchi/facts.db — the same
    place the bridge's audience routes keep it. Env overrides and the HOME
    default are ignored there: a scoped indexer can inherit a private
    NUNCHI_DB (a private DM's refresh also rebuilds the shared index) or run
    with only HOME (the distill worker), and another audience's closures must
    never shape this one's recall. A state dir outside the audience root
    turns the filter off. Unscoped: CCC_MEMORY_NUNCHI_DB, else NUNCHI_DB,
    else the default nunchi location.
    """
    if str(os.environ.get("CCC_MEMORY_NUNCHI_FILTER", "1")).strip().lower() in _OFF_VALUES:
        return None, "off"
    if str(os.environ.get("CCC_MEMORY_AUDIENCE_SCOPED", "")).strip() == "1":
        root = os.environ.get("CCC_MEMORY_AUDIENCE_ROOT") or ""
        state = Path(os.path.abspath(STATE_DIR))
        if not root or state.name != "state" or state.parent.parent != Path(os.path.abspath(root)):
            return None, "scope-mismatch"
        return state.parent / "nunchi" / "facts.db", None
    return Path(
        os.environ.get("CCC_MEMORY_NUNCHI_DB")
        or os.environ.get("NUNCHI_DB")
        or Path(os.environ.get("HOME", "/root")) / ".nunchi" / "facts.db"
    ), None


def nunchi_closed_texts():
    """Normalized fact texts the paired nunchi store has closed (#3150).

    The distill pipeline writes each fact to both nunchi and the facts cache,
    with no shared key. nunchi later closes facts (supersede, completion,
    owner retire, and observations 7 days after nunchi's own insert time) by
    setting valid_to; the cache row never learns, so the closed fact kept
    surfacing in session-start hot memory. Normalized text is the join
    (measured 999/1000 exact on one node). A text that also has an open row
    stays. Read-only (mode=ro); off, absent or unreadable store -> empty set,
    i.e. fail open, with the status counted.
    """
    path, status = nunchi_store_path()
    if path is None:
        RETENTION_STATS["nunchi"] = status
        return frozenset()
    if not path.is_file():
        RETENTION_STATS["nunchi"] = "absent"
        return frozenset()
    closed, still_open = set(), set()
    try:
        con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
        try:
            for fact, valid_to in con.execute("SELECT fact, valid_to FROM peer_facts"):
                (closed if valid_to else still_open).add(normalize_for_hash(str(fact or "")))
        finally:
            con.close()
    except Exception:
        RETENTION_STATS["nunchi"] = "error"
        return frozenset()
    RETENTION_STATS["nunchi"] = "ok"
    return frozenset(closed - still_open)


def structured_fact_docs(path: Path):
    """Yield reviewed/local structured memory facts as indexable local docs.

    JSONL is optional and local-only. It is intended for distilled facts, not raw
    transcript blobs. Rejected facts are skipped, duplicate normalized text is
    skipped, and all text passes through the same redaction boundary as other
    memory sources.
    """
    if not path.is_file():
        return
    seen_text = set()
    nunchi_closed = nunchi_closed_texts()
    for line_no, raw in enumerate(read_text(path).splitlines(), start=1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except Exception:
            text = redact_text(raw)
            obj = {"id": f"line-{line_no}", "kind": "unstructured", "text": text, "review": "needs-human"}
        if not isinstance(obj, dict):
            continue
        review = str(obj.get("review") or "auto-local").lower()
        # 'superseded' = a near-duplicate consolidated away by ccc-memory-consolidate;
        # kept in the file as an audit trail but not injected.
        if review in ("rejected", "superseded"):
            continue
        kind = str(obj.get("kind") or "fact")
        durability = str(obj.get("durability") or ("volatile" if kind == "task-progress" else "durable")).lower()
        observed_at = str(obj.get("observed_at") or "")
        # Typed retention (#871 slice 2): durability-class TTLs from the
        # policy table, guard kinds never age-expire, unknown kinds are kept
        # conservatively — all counted body-free in the summary diagnostics.
        if not retention_keeps(kind, durability, observed_at):
            continue
        raw_text = str(obj.get("text") or obj.get("summary") or "")
        if nunchi_closed and normalize_for_hash(raw_text) in nunchi_closed:
            RETENTION_STATS["nunchi_closed"] += 1  # closed in nunchi (#3150)
            continue
        text = redact_text(raw_text)
        if not text:
            continue
        norm = normalize_for_hash(text)
        if norm in seen_text:
            continue
        seen_text.add(norm)
        privacy = str(obj.get("privacy") or "private")
        confidence = obj.get("confidence", "")
        valid_from = str(obj.get("valid_from") or "")
        valid_until = str(obj.get("valid_until") or "")
        def listish(name):
            v = obj.get(name) or []
            if isinstance(v, list):
                return ", ".join(redact_text(str(x)) for x in v[:20])
            return redact_text(str(v))
        source = obj.get("source") if isinstance(obj.get("source"), dict) else {}
        source_text = " ".join(str(source.get(k) or "") for k in ("type", "path", "span"))
        content = redact_text("\n".join([
            f"kind: {kind}",
            f"durability: {durability}",
            f"privacy: {privacy}",
            f"review: {review}",
            f"confidence: {confidence}",
            f"observed_at: {observed_at}",
            f"valid_from: {valid_from}",
            f"valid_until: {valid_until}",
            f"entities: {listish('entities')}",
            f"tags: {listish('tags')}",
            f"source: {source_text}",
            f"text: {text}",
        ]))
        fid = str(obj.get("id") or f"line-{line_no}")
        yield "structured", f"{path}#L{line_no}:{fid}", content


def db_sidecars(path: Path):
    return [path, Path(str(path) + "-wal"), Path(str(path) + "-shm"), Path(str(path) + "-journal")]


def secure_db_files(path: Path):
    for p in db_sidecars(path):
        try:
            if p.exists():
                os.chmod(p, 0o600)
        except OSError:
            pass


def remove_existing_db(path: Path):
    # Rebuild is a privacy boundary: old DB free pages may contain pre-redaction
    # plaintext. Delete the DB + sidecars before opening so the new file only
    # contains freshly redacted content.
    for p in db_sidecars(path):
        try:
            if p.exists():
                p.unlink()
        except FileNotFoundError:
            pass


def build_index(cmd: str) -> dict:
    """Create or refresh the index (``check`` only opens and counts it)."""
    fts5_enabled = False
    db.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(db.parent, 0o700)
    except OSError:
        pass

    if cmd == "rebuild":
        remove_existing_db(db)

    con = sqlite3.connect(db)
    try:
        con.execute("PRAGMA journal_mode=DELETE")
        con.execute("PRAGMA secure_delete=ON")
        con.execute("CREATE TABLE IF NOT EXISTS memory_docs (source TEXT NOT NULL, path TEXT PRIMARY KEY, content TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
        if disable_fts5:
            con.execute("DROP TABLE IF EXISTS memory_fts")
        else:
            try:
                con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(path UNINDEXED, source UNINDEXED, content)")
                fts5_enabled = True
            except sqlite3.OperationalError:
                fts5_enabled = False
        if cmd == "rebuild":
            con.execute("DELETE FROM memory_docs")
            if fts5_enabled:
                con.execute("DELETE FROM memory_fts")
        if cmd in ("update", "rebuild"):
            seen = set()
            for source, path, content in docs():
                seen.add(path)
                con.execute(
                    "INSERT INTO memory_docs(source,path,content,updated_at) VALUES(?,?,?,CURRENT_TIMESTAMP) "
                    "ON CONFLICT(path) DO UPDATE SET source=excluded.source, content=excluded.content, "
                    # Only advance updated_at when the content actually changed. The
                    # search-side recency_boost decays over updated_at; bumping it on
                    # every (frequently background-triggered) index run re-timestamped
                    # every doc to ~now, collapsing recency into a uniform constant
                    # that never affected ranking. Preserving it on no-op re-index
                    # keeps recency meaningful (last content change, not last run).
                    "updated_at=CASE WHEN memory_docs.content <> excluded.content "
                    "THEN CURRENT_TIMESTAMP ELSE memory_docs.updated_at END",
                    (source, path, content),
                )
            # Remove documents that disappeared or are no longer indexed under current policy.
            if seen:
                con.executemany(
                    "DELETE FROM memory_docs WHERE path = ?",
                    [(row[0],) for row in con.execute("SELECT path FROM memory_docs").fetchall() if row[0] not in seen],
                )
            else:
                con.execute("DELETE FROM memory_docs")
            if fts5_enabled:
                con.execute("DELETE FROM memory_fts")
                con.execute("INSERT INTO memory_fts(path,source,content) SELECT path,source,content FROM memory_docs")
            con.commit()
            # Optional semantic-lane embeddings, computed incrementally over the
            # redacted memory_docs content. Skipped entirely when CCC_MEMORY_EMBED_CMD
            # is unset; fail-open per doc (a failed embed leaves the doc without a
            # vector, so the semantic lane just has fewer candidates).
            if EMBED_CMD:
                con.execute("CREATE TABLE IF NOT EXISTS memory_vectors (path TEXT PRIMARY KEY, content_hash TEXT, model TEXT, dim INTEGER, vec TEXT)")
                existing = {r[0]: (r[1], r[2]) for r in con.execute("SELECT path, content_hash, model FROM memory_vectors")}
                keep = set()
                for path, content in con.execute("SELECT path, content FROM memory_docs").fetchall():
                    keep.add(path)
                    h = hashlib.sha256((content or "").encode("utf-8")).hexdigest()
                    if existing.get(path) == (h, EMBED_MODEL):
                        continue  # unchanged under the same model -> no re-embed (cost control)
                    vec = embed_text(content or "")
                    if vec is None:
                        continue
                    con.execute(
                        "INSERT INTO memory_vectors(path,content_hash,model,dim,vec) VALUES(?,?,?,?,?) "
                        "ON CONFLICT(path) DO UPDATE SET content_hash=excluded.content_hash, model=excluded.model, dim=excluded.dim, vec=excluded.vec",
                        (path, h, EMBED_MODEL, len(vec), json.dumps(vec)),
                    )
                con.executemany("DELETE FROM memory_vectors WHERE path = ?", [(p,) for p in existing if p not in keep])
                con.commit()
            # Compact after update/rebuild so replaced/deleted plaintext from older
            # index versions is not left in SQLite free pages.
            con.execute("VACUUM")
        count = con.execute("SELECT COUNT(*) FROM memory_docs").fetchone()[0]
    finally:
        con.close()
        secure_db_files(db)

    return {"ok": True, "db": str(db), "documents": count, "distill_indexed": index_distill_enabled, "fts5_enabled": fts5_enabled, "wiki_enabled": wiki_enabled, "retention": RETENTION_STATS}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    cmd = args[0] if args else "update"
    if cmd not in COMMANDS:
        print(f"usage: {Path(sys.argv[0]).name} [update|rebuild|check]", file=sys.stderr)
        return 2
    Path(STATE_DIR).mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(STATE_DIR, 0o700)
    except OSError:
        pass
    os.umask(0o077)
    print(json.dumps(build_index(cmd), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
