#!/usr/bin/env python3
"""sessions_index — agent-queryable index over raw transcripts (ccc-node#3039 P1).

A derived, disposable L1 index over the L2 transcripts
(``docs/session-log-search.md``). Unlike gotgan v1 it keeps tool calls and
capped tool results, records turn coordinates (session, JSONL line, byte
offset, uuid) and subagent lineage, and redacts credentials **before**
anything is stored. Deleting the file loses nothing; the next run rebuilds it.

stdlib only. Lexical ranking reuses gotgan's term rules (trigram + Hangul
bigram phrases, particle stripping, RRF, recency tie-break).

Index file: ``$SESSIONS_DB`` or ``$NUNCHI_HOME/sessions.db`` (0600).

Usage:
  sessions_index.py index <claude|codex|piri> <transcript-dir>
  sessions_index.py refresh            # claude ~/.claude/projects; gated
  sessions_index.py search <query> [-n N] [--kind K] [--tool T] [--session S]
                                     [--since ISO] [--until ISO] [--json]
                                     [--exclude S] [--catch-up ROOT]
  sessions_index.py query <sql> [--max-rows N]   # read-only SELECT on sessions/turns
  sessions_index.py read <session> [--from L] [--to L] [--max-chars N] [--json]
  sessions_index.py list [--since ISO] [--until ISO] [--no-subagents] [--json]
  sessions_index.py status

``refresh`` runs only when ``CCC_SESSION_LOG_INDEX=1`` (default off). The
other subcommands work on whatever index exists.
"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gotgan  # noqa: E402  (term rules, bigrams, safe-path, noise filters)
import session_redact  # noqa: E402

SCHEMA_VERSION = 2
TEXT_MAX = gotgan.MAX_BODY            # 4000 chars per text block
TOOL_USE_MAX = 2000
EXCERPT = 300
READ_WINDOW_MAX = 80
READ_CHARS_DEFAULT = 4000
READ_CHARS_MAX = 16000
OMITTED_PATH_MARKER = "[SECRET_PATH_OMITTED]"
# Reading these paths puts raw secrets into a tool result; index the marker only.
_GUARDED_PATH = re.compile(
    r"(^|/)(\.env(\.[^/]*)?|[^/]*\.env|[^/]*\.secret|id_[a-z0-9_]+(?<!\.pub)|"
    r"credentials[^/]*|\.netrc|\.pgpass|[^/]*\.pem|[^/]*\.key)$"
    r"|^/proc/[^/]+/environ$", re.I)
_GUARDED_PATH_TOOLS = {"Read", "NotebookRead"}
_SUBAGENT = re.compile(r"/([^/]+)/subagents/agent-([A-Za-z0-9]+)\.jsonl$")


def _int_env(name, default, floor=0):
    try:
        return max(int(os.environ.get(name, "").strip() or default), floor)
    except ValueError:
        return default


def result_caps():
    return (_int_env("CCC_SESSION_LOG_RESULT_HEAD", 1536, 64),
            _int_env("CCC_SESSION_LOG_RESULT_TAIL", 512, 0))


# --------------------------------------------------------------------------- db
def db_path():
    explicit = os.environ.get("SESSIONS_DB")
    if explicit:
        return explicit
    home = os.environ.get("NUNCHI_HOME") or os.path.expanduser("~/.nunchi")
    return os.path.join(home, "sessions.db")


def connect(path=None):
    path = path or db_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    old = os.umask(0o077)
    try:
        c = sqlite3.connect(path, timeout=30)
    finally:
        os.umask(old)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    c.executescript("""
    CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE IF NOT EXISTS files(
        path TEXT PRIMARY KEY, provider TEXT, size INTEGER, offset INTEGER,
        lines INTEGER, inode INTEGER, indexed_at REAL, skip INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS sessions(
        session TEXT PRIMARY KEY, provider TEXT, path TEXT,
        parent_session TEXT, agent_id TEXT, title TEXT, cwd TEXT,
        first_ts TEXT, last_ts TEXT, turns INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS turns(
        id INTEGER PRIMARY KEY, session TEXT, line INTEGER, byte_offset INTEGER,
        uuid TEXT, ts TEXT, kind TEXT, role TEXT, tool_name TEXT, call_id TEXT,
        is_error INTEGER, truncated INTEGER, guarded_path INTEGER DEFAULT 0,
        body TEXT, hash TEXT UNIQUE);
    CREATE INDEX IF NOT EXISTS turns_session_line ON turns(session, line);
    CREATE INDEX IF NOT EXISTS turns_call ON turns(call_id);
    CREATE VIRTUAL TABLE IF NOT EXISTS turns_tri USING fts5(
        body, content='turns', content_rowid='id', tokenize='trigram');
    CREATE VIRTUAL TABLE IF NOT EXISTS turns_bi USING fts5(grams);
    """)
    c.execute("INSERT OR IGNORE INTO meta VALUES('schema', ?)", (str(SCHEMA_VERSION),))
    c.commit()
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return c


def connect_ro(path=None):
    return sqlite3.connect(f"file:{path or db_path()}?mode=ro", uri=True, timeout=30)


# ------------------------------------------------------------------- parsing
def _strip(text):
    text = gotgan._ADVICE.sub("", gotgan._REMINDER.sub("", text or ""))
    return text.strip()


def _cap_head_tail(text, head, tail):
    if len(text) <= head + tail:
        return text, 0
    return text[:head] + " …[truncated]… " + (text[-tail:] if tail else ""), 1


def _result_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text"
                         and isinstance(b.get("text"), str))
    return ""


# Text typed into a device or browser (adb `input text`, CDP `insertText`)
# can be a password or 2FA code with no recognisable shape, so the typed
# value never enters the index or a read-back; the command around it stays.
TYPED_MARKER = "[TYPED_INPUT]"
_TYPED_QUOTED = re.compile(r"""(input\s+text\s+|insertText\b[^\n]{0,120}?\btext['"]?\s*[:=,]\s*)(\\?['"])(.*?)(\2)""", re.S)
_TYPED_BARE = re.compile(r"(input\s+text\s+)(?!\[TYPED_INPUT\])([^\s'\";|&)]+)")


def _mask_typed(text):
    if not isinstance(text, str) or ("input" not in text and "insertText" not in text):
        return text
    text = _TYPED_QUOTED.sub(lambda m: m.group(1) + m.group(2) + TYPED_MARKER + m.group(4), text)
    return _TYPED_BARE.sub(lambda m: m.group(1) + TYPED_MARKER, text)


def _mask_values(v):
    if isinstance(v, str):
        return _mask_typed(v)
    if isinstance(v, dict):
        return {k: _mask_values(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_mask_values(x) for x in v]
    return v


def _tool_input(name, inp):
    inp = _mask_values(inp)
    try:
        s = json.dumps(inp, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        s = str(inp)
    return f"{name} {s}"


def _is_guarded_path(name, inp):
    if name not in _GUARDED_PATH_TOOLS or not isinstance(inp, dict):
        return False
    p = str(inp.get("file_path") or inp.get("path") or inp.get("notebook_path") or "")
    return bool(p and _GUARDED_PATH.search(p))


def claude_blocks(d):
    """One Claude JSONL record → list of block dicts (kind, role, …) or []."""
    if not isinstance(d, dict) or d.get("isMeta"):
        return []
    if d.get("type") not in ("user", "assistant"):
        return []
    msg = d.get("message") or {}
    if not isinstance(msg, dict):
        return []
    content = msg.get("content")
    role_text = "USER" if d["type"] == "user" else "AGENT"
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []
    out = []
    for i, b in enumerate(content):
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text" and isinstance(b.get("text"), str):
            text = b["text"]
            if gotgan._CMD_NOISE.match(text) or text.lstrip().startswith(gotgan._NOISE_PREFIX):
                continue
            out.append({"i": i, "kind": "text", "role": role_text, "text": text})
        elif t == "tool_use":
            name = str(b.get("name") or "")
            out.append({"i": i, "kind": "tool_use", "role": "AGENT", "tool": name,
                        "call_id": b.get("id"), "input": b.get("input"),
                        "guarded": _is_guarded_path(name, b.get("input"))})
        elif t == "tool_result":
            out.append({"i": i, "kind": "tool_result", "role": "TOOL",
                        "call_id": b.get("tool_use_id"),
                        "is_error": 1 if b.get("is_error") else 0,
                        "text": _result_text(b.get("content"))})
        # thinking / redacted_thinking / image / document: never indexed
    return out


def other_blocks(provider, d):
    parsed = gotgan.parse_line(provider, d)
    if not parsed:
        return []
    role, text, _ts, _sid = parsed
    return [{"i": 0, "kind": "text", "role": role, "text": text or ""}]


# ------------------------------------------------------------------- indexing
def _session_key(provider, path, d):
    m = _SUBAGENT.search(path)
    if provider == "claude" and m:
        parent = (d or {}).get("sessionId") or m.group(1)
        return f"{parent}/agent-{m.group(2)}", parent, m.group(2)
    sid = (d or {}).get("sessionId") if provider == "claude" else None
    return sid or Path(path).stem, None, None


def _subagent_title(path):
    meta = Path(path).with_suffix(".meta.json")
    try:
        if meta.is_file() and not meta.is_symlink():
            data = json.loads(meta.read_text(encoding="utf-8")[:65536])
            return session_redact.redact(str(data.get("description") or ""))[:200] or None
    except (OSError, ValueError):
        pass
    return None


def _insert(c, row):
    h = hashlib.sha256(
        f"{row['session']}\0{row['line']}\0{row['kind']}\0{row['i']}".encode()).hexdigest()
    cur = c.execute(
        "INSERT OR IGNORE INTO turns(session,line,byte_offset,uuid,ts,kind,role,tool_name,"
        "call_id,is_error,truncated,guarded_path,body,hash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (row["session"], row["line"], row["byte_offset"], row.get("uuid"), row.get("ts"),
         row["kind"], row["role"], row.get("tool"), row.get("call_id"),
         row.get("is_error"), row.get("truncated", 0), 1 if row.get("guarded") else 0,
         row["body"], h))
    if cur.rowcount != 1:
        return 0
    rid = cur.lastrowid
    c.execute("INSERT INTO turns_tri(rowid, body) VALUES(?,?)", (rid, row["body"]))
    grams = gotgan.bigrams(row["body"])
    if grams:
        c.execute("INSERT INTO turns_bi(rowid, grams) VALUES(?,?)", (rid, grams))
    return 1


def _drop_path(c, key):
    sess = [r[0] for r in c.execute("SELECT session FROM sessions WHERE path=?", (key,))]
    for s in sess:
        for (rid, body) in c.execute("SELECT id, body FROM turns WHERE session=?", (s,)).fetchall():
            c.execute("INSERT INTO turns_tri(turns_tri, rowid, body) VALUES('delete', ?, ?)", (rid, body))
            c.execute("DELETE FROM turns_bi WHERE rowid=?", (rid,))
        c.execute("DELETE FROM turns WHERE session=?", (s,))
        c.execute("DELETE FROM sessions WHERE session=?", (s,))
    c.execute("DELETE FROM files WHERE path=?", (key,))


def _body_for(c, blk, caps, guarded_calls):
    kind = blk["kind"]
    if kind == "text":
        body = _strip(blk["text"])[:TEXT_MAX]
        return session_redact.redact(body), 0
    if kind == "tool_use":
        if blk.get("guarded") and blk.get("call_id"):
            guarded_calls.add(blk["call_id"])
        body = _strip(_tool_input(blk["tool"], blk.get("input")))[:TOOL_USE_MAX]
        return session_redact.redact(body), 0
    # tool_result
    cid = blk.get("call_id")
    if cid and (cid in guarded_calls or c.execute(
            "SELECT 1 FROM turns WHERE call_id=? AND kind='tool_use' AND guarded_path=1",
            (cid,)).fetchone()):
        return OMITTED_PATH_MARKER, 0
    text = session_redact.redact(_strip(blk.get("text") or ""))
    return _cap_head_tail(text, *caps)


def index_file(c, provider, path, root, max_bytes=None):
    """Index the unread tail of one transcript → (turns_added, bytes, pending)."""
    st = gotgan._safe_regular(path, root)
    if st is None:
        return 0, 0, False
    key = str(Path(path).absolute())
    row = c.execute("SELECT size, offset, lines, inode, skip FROM files WHERE path=?",
                    (key,)).fetchone()
    offset, lines = 0, 0
    skip = 1 if any(m in key for m in gotgan._SKIP_DIR_MARKERS) else 0
    if row:
        _size, prev_off, prev_lines, inode, prev_skip = row
        if inode != st.st_ino or st.st_size < prev_off:
            _drop_path(c, key)
        else:
            offset, lines = prev_off, prev_lines or 0
            skip = skip or (prev_skip or 0)
    if row and offset == st.st_size:
        return 0, 0, False
    with open(key, "rb") as fh:
        fh.seek(offset)
        data = fh.read() if max_bytes is None else fh.read(max_bytes)
        if max_bytes is not None and data and b"\n" not in data:
            data += fh.readline()
    pending = offset + len(data) < st.st_size
    end = data.rfind(b"\n")
    if end < 0:
        return 0, 0, False
    consumed = data[:end + 1]
    caps = result_caps()
    guarded_calls = set()
    added = 0
    pos = offset
    title = _subagent_title(key) if _SUBAGENT.search(key) else None
    for raw in consumed.split(b"\n")[:-1]:
        lines += 1
        line_off = pos
        pos += len(raw) + 1
        if skip:
            continue
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        blocks = claude_blocks(d) if provider == "claude" else other_blocks(provider, d)
        if not blocks:
            continue
        if any(b["kind"] == "text" and b["role"] == "USER" and
               b["text"].lstrip().startswith(gotgan._SELF_PROMPTS) for b in blocks):
            skip = 1
            _drop_path(c, key)
            continue
        session, parent, agent = _session_key(provider, key, d)
        ts = d.get("timestamp") if isinstance(d, dict) else None
        c.execute("INSERT OR IGNORE INTO sessions(session,provider,path,parent_session,agent_id,"
                  "title,cwd,first_ts,last_ts,turns) VALUES(?,?,?,?,?,?,?,?,?,0)",
                  (session, provider, key, parent, agent, title,
                   (d.get("cwd") if isinstance(d, dict) else None), ts, ts))
        n_line = 0
        for blk in blocks:
            body, truncated = _body_for(c, blk, caps, guarded_calls)
            if not body:
                continue
            blk.update(session=session, line=lines, byte_offset=line_off, ts=ts,
                       uuid=(d.get("uuid") if isinstance(d, dict) else None),
                       body=body, truncated=truncated)
            n_line += _insert(c, blk)
        if n_line:
            added += n_line
            c.execute("UPDATE sessions SET turns=turns+?, last_ts=COALESCE(?, last_ts),"
                      " first_ts=COALESCE(first_ts, ?) WHERE session=?",
                      (n_line, ts, ts, session))
    c.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?,?,?)",
              (key, provider, st.st_size, offset + len(consumed), lines, st.st_ino,
               time.time(), skip))
    return (0 if skip else added), len(consumed), pending


def index_dir(provider, root, run_bytes=None, path=None):
    if provider not in gotgan.PROVIDERS:
        raise SystemExit(f"provider must be one of {gotgan.PROVIDERS}")
    root = os.path.abspath(os.path.expanduser(root))
    c = connect(path)
    budget = gotgan.run_bytes_budget() if run_bytes is None else max(int(run_bytes), 1)
    remaining = budget
    total = files = bytes_read = pending_files = 0
    paths = sorted(Path(root).rglob("*.jsonl"))
    for i, p in enumerate(paths):
        if remaining <= 0:
            pending_files += sum(1 for q in paths[i:] if _has_unread(c, q, root))
            break
        n, used, pending = index_file(c, provider, p, root, remaining)
        c.commit()
        total += n
        files += 1 if n else 0
        bytes_read += used
        remaining -= used
        pending_files += 1 if pending else 0
    c.execute("INSERT OR REPLACE INTO meta VALUES('last_index', ?)",
              (datetime.now(timezone.utc).isoformat(timespec="seconds"),))
    c.commit()
    c.close()
    return {"provider": provider, "files_changed": files, "turns_added": total,
            "bytes_read": bytes_read, "run_bytes": budget, "files_pending": pending_files}


def _has_unread(c, path, root):
    st = gotgan._safe_regular(path, root)
    if st is None:
        return False
    row = c.execute("SELECT offset, inode FROM files WHERE path=?",
                    (str(Path(path).absolute()),)).fetchone()
    return st.st_size > 0 if not row else (row[1] != st.st_ino or row[0] < st.st_size)


# ------------------------------------------------------------------- reading
def _filters(kind, tool, session, since, until, exclude_session=None):
    sql, args = [], []
    if kind and kind != "any":
        sql.append("k.kind=?")
        args.append(kind)
    if tool:
        sql.append("k.tool_name=?")
        args.append(tool)
    if session:
        sql.append("(k.session=? OR k.session LIKE ?)")
        args += [session, session + "/agent-%"]
    if since:
        sql.append("k.ts>=?")
        args.append(since)
    if until:
        sql.append("k.ts<?")
        args.append(until)
    if exclude_session:
        # the caller's own conversation (and its subagents) is already in context
        sql.append("k.session<>? AND k.session NOT LIKE ?")
        args += [exclude_session, exclude_session + "/agent-%"]
    return ("".join(" AND " + s for s in sql)), tuple(args)


def search(query, n=5, kind=None, tool=None, session=None, since=None, until=None, path=None,
           exclude_session=None):
    if not os.path.exists(path or db_path()):
        return []
    c = connect_ro(path)
    try:
        ts = gotgan.terms(query)
        hangul = [t for t in ts if gotgan._HANGUL_RUN.fullmatch(t)]
        other = [t for t in ts if not gotgan._HANGUL_RUN.fullmatch(t)]
        fsql, fargs = _filters(kind, tool, session, since, until, exclude_session)
        limit = max(n * 10, 30)
        ranks = []
        if other:
            q = " OR ".join(gotgan._fts_quote(t) for t in other)
            ranks.append([r[0] for r in c.execute(
                "SELECT t.rowid FROM turns_tri t JOIN turns k ON k.id=t.rowid"
                f" WHERE turns_tri MATCH ?{fsql} ORDER BY bm25(turns_tri) LIMIT ?",
                (q, *fargs, limit))])
        if hangul:
            q = " OR ".join(gotgan._fts_quote(gotgan.bigrams(t)) for t in hangul)
            ranks.append([r[0] for r in c.execute(
                "SELECT b.rowid FROM turns_bi b JOIN turns k ON k.id=b.rowid"
                f" WHERE turns_bi MATCH ?{fsql} ORDER BY bm25(turns_bi) LIMIT ?",
                (q, *fargs, limit))])
        scores = {}
        for rank in ranks:
            for i, rid in enumerate(rank):
                scores[rid] = scores.get(rid, 0.0) + 1.0 / (gotgan.RRF_K + i + 1)
        if not scores:
            return []
        rows = {r[0]: r for r in c.execute(
            "SELECT id, session, line, uuid, ts, kind, role, tool_name, truncated, body"
            f" FROM turns WHERE id IN ({','.join('?' * len(scores))})", tuple(scores))}
        for rid, r in rows.items():
            scores[rid] += gotgan._recency(r[4])
        out = []
        for rid in sorted(scores, key=lambda k: -scores[k])[:n]:
            _id, sess, line, uuid, t, k, role, tool_name, trunc, body = rows[rid]
            out.append({"session": sess, "line": line, "uuid": uuid, "ts": t, "kind": k,
                        "role": role, "tool_name": tool_name, "truncated": bool(trunc),
                        "score": round(scores[rid], 5),
                        "excerpt": gotgan._excerpt(body, ts)})
        return out
    finally:
        c.close()


def read(session, from_line=None, to_line=None, max_chars=READ_CHARS_DEFAULT, path=None):
    """Re-read turns from the L2 transcript by byte offset, redacted on the way out."""
    if not os.path.exists(path or db_path()):
        return {"error": "no_index"}
    c = connect_ro(path)
    try:
        row = c.execute("SELECT path, provider FROM sessions WHERE session=?", (session,)).fetchone()
        if not row:
            return {"error": "unknown_session"}
        tpath, provider = row
        lo, hi = c.execute("SELECT MIN(line), MAX(line) FROM turns WHERE session=?",
                           (session,)).fetchone()
        if lo is None:
            return {"error": "empty_session"}
        start = max(int(from_line or lo), 1)
        end = int(to_line or start + 19)
        end = min(end, start + READ_WINDOW_MAX - 1)
        off = c.execute("SELECT MIN(byte_offset), MIN(line) FROM turns WHERE session=? AND line>=?",
                        (session, start)).fetchone()
    finally:
        c.close()
    if off[0] is None:
        return {"session": session, "turns": [], "lines": [lo, hi]}
    max_chars = min(max(int(max_chars or READ_CHARS_DEFAULT), 200), READ_CHARS_MAX)
    root = str(Path(tpath).parent)
    if gotgan._safe_regular(tpath, root) is None:
        return {"error": "transcript_unavailable"}
    turns = []
    line = off[1]
    with open(tpath, "rb") as fh:
        fh.seek(off[0])
        for raw in fh:
            if line > end:
                break
            try:
                d = json.loads(raw)
            except ValueError:
                line += 1
                continue
            blocks = claude_blocks(d) if provider == "claude" else other_blocks(provider, d)
            for b in blocks:
                if b["kind"] == "tool_use":
                    text = _tool_input(b["tool"], b.get("input"))
                else:
                    text = b.get("text") or ""
                text = session_redact.redact(_strip(text))
                if b["kind"] == "tool_result" and b.get("call_id"):
                    text = _guarded_result(tpath, b["call_id"], text, path)
                if len(text) > max_chars:
                    text = text[:max_chars] + " …[truncated]"
                turns.append({"line": line, "uuid": d.get("uuid"), "ts": d.get("timestamp"),
                              "kind": b["kind"], "role": b["role"],
                              "tool_name": b.get("tool"), "body": text})
            line += 1
    return {"session": session, "lines": [lo, hi], "window": [start, end], "turns": turns}


def _guarded_result(tpath, call_id, text, path):
    c = connect_ro(path)
    try:
        hit = c.execute("SELECT 1 FROM turns WHERE call_id=? AND kind='tool_use' AND guarded_path=1",
                        (call_id,)).fetchone()
    finally:
        c.close()
    return OMITTED_PATH_MARKER if hit else text


def list_sessions(since=None, until=None, subagents=True, limit=50, path=None):
    if not os.path.exists(path or db_path()):
        return []
    c = connect_ro(path)
    try:
        sql, args = [], []
        if since:
            sql.append("last_ts>=?")
            args.append(since)
        if until:
            sql.append("first_ts<?")
            args.append(until)
        if not subagents:
            sql.append("parent_session IS NULL")
        where = (" WHERE " + " AND ".join(sql)) if sql else ""
        return [dict(zip(("session", "provider", "parent_session", "agent_id", "title",
                          "cwd", "first_ts", "last_ts", "turns"), r))
                for r in c.execute(
                    "SELECT session, provider, parent_session, agent_id, title, cwd, first_ts,"
                    f" last_ts, turns FROM sessions{where} ORDER BY last_ts DESC LIMIT ?",
                    (*args, min(int(limit), 200)))]
    finally:
        c.close()


def status(path=None):
    p = path or db_path()
    if not os.path.exists(p):
        return {"db": p, "exists": False}
    c = connect_ro(p)
    try:
        q = lambda s: c.execute(s).fetchone()[0]  # noqa: E731
        kinds = dict(c.execute("SELECT kind, COUNT(*) FROM turns GROUP BY kind").fetchall())
        return {"db": p, "exists": True, "bytes": os.path.getsize(p),
                "schema": q("SELECT v FROM meta WHERE k='schema'"),
                "last_index": (c.execute("SELECT v FROM meta WHERE k='last_index'").fetchone() or [None])[0],
                "files": q("SELECT COUNT(*) FROM files"),
                "sessions": q("SELECT COUNT(*) FROM sessions"),
                "subagent_sessions": q("SELECT COUNT(*) FROM sessions WHERE parent_session IS NOT NULL"),
                "turns": kinds, "truncated_results": q("SELECT COUNT(*) FROM turns WHERE truncated=1"),
                "guarded_path_results": q("SELECT COUNT(*) FROM turns WHERE guarded_path=1")}
    finally:
        c.close()


# ------------------------------------------------------- catch-up on read (P2)
CATCHUP_BYTES_DEFAULT = 8 * 1024 * 1024
CATCHUP_SEC_DEFAULT = 3.0
CATCHUP_RECENT_SEC = 2 * 86400


def catch_up(root, max_bytes=None, max_sec=None, path=None):
    """Index unread bytes of recently modified transcripts, bounded.

    Runs before a search so the current day is searchable without an
    hourly sweep. Never blocks: if another indexer holds the lock, it
    returns ``{"skipped": "locked"}`` and the search uses what exists.
    """
    import fcntl
    max_bytes = _int_env("CCC_SESSION_LOG_CATCHUP_BYTES", CATCHUP_BYTES_DEFAULT, 1) \
        if max_bytes is None else max(int(max_bytes), 1)
    try:
        max_sec = float(os.environ.get("CCC_SESSION_LOG_CATCHUP_SEC", "") or CATCHUP_SEC_DEFAULT) \
            if max_sec is None else float(max_sec)
    except ValueError:
        max_sec = CATCHUP_SEC_DEFAULT
    root = os.path.abspath(os.path.expanduser(root))
    if not os.path.isdir(root):
        return {"skipped": "no_root"}
    db = path or db_path()
    os.makedirs(os.path.dirname(db) or ".", exist_ok=True)
    lock = open(db + ".lock", "a")
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return {"skipped": "locked"}
        t0 = time.time()
        now = t0
        cands = []
        for p in Path(root).rglob("*.jsonl"):
            try:
                mt = p.stat().st_mtime
            except OSError:
                continue
            if now - mt <= CATCHUP_RECENT_SEC:
                cands.append((mt, p))
        cands.sort(reverse=True)
        c = connect(db)
        try:
            added = used_total = 0
            remaining = max_bytes
            for _mt, p in cands:
                if remaining <= 0 or time.time() - t0 > max_sec:
                    break
                if not _has_unread(c, p, root):
                    continue
                n, used, _pending = index_file(c, "claude", p, root, remaining)
                c.commit()
                added += n
                used_total += used
                remaining -= used
            return {"turns_added": added, "bytes_read": used_total,
                    "seconds": round(time.time() - t0, 3)}
        finally:
            c.close()
    finally:
        lock.close()


# ------------------------------------------------------------- read-only SQL
QUERY_MAX_ROWS = 500
QUERY_MAX_SEC = 2.0
QUERY_CELL_MAX = 2000
_QUERY_TABLES = ("sessions", "turns")


class QueryError(ValueError):
    pass


def _query_authorizer(action, arg1, _arg2, _db, _trigger):
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ:
        table = arg1 or ""
        if table in _QUERY_TABLES or table.startswith(("turns_tri", "turns_bi")):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION:
        name = (_arg2 or "").lower()
        if name in ("load_extension", "readfile", "writefile", "edit", "fts5_source_id"):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def query(sql, max_rows=QUERY_MAX_ROWS, max_sec=QUERY_MAX_SEC, path=None):
    """Run one read-only SELECT over the sessions/turns tables.

    Enforced by the database, not by parsing: ``mode=ro`` + ``query_only``,
    an authorizer that allows only SELECT/READ on the two tables (and their
    FTS shadows) and denies ATTACH, PRAGMA, writes and file functions, and a
    progress handler that stops the statement at ``max_sec``. String cells
    are redacted again and capped before they are returned.
    """
    if not isinstance(sql, str) or not sql.strip():
        raise QueryError("empty query")
    if len(sql) > 4000:
        raise QueryError("query too long")
    if not os.path.exists(path or db_path()):
        raise QueryError("no index")
    c = connect_ro(path)
    deadline = time.time() + float(max_sec)
    try:
        c.execute("PRAGMA query_only=ON")
        c.set_authorizer(_query_authorizer)
        c.set_progress_handler(lambda: 1 if time.time() > deadline else 0, 10000)
        try:
            cur = c.execute(sql)
            cols = [d[0] for d in (cur.description or [])]
            rows = cur.fetchmany(max(1, min(int(max_rows), QUERY_MAX_ROWS)) + 1)
        except sqlite3.DatabaseError as e:
            msg = str(e)
            if "interrupted" in msg:
                raise QueryError("query timed out") from None
            if "not authorized" in msg or "prohibited" in msg:
                raise QueryError("query not allowed: read-only SELECT on sessions/turns only") from None
            raise QueryError(msg[:200]) from None
    finally:
        c.close()
    limit = max(1, min(int(max_rows), QUERY_MAX_ROWS))
    out = []
    for r in rows[:limit]:
        cells = []
        for v in r:
            if isinstance(v, str):
                v = session_redact.redact(_mask_typed(v))
                if len(v) > QUERY_CELL_MAX:
                    v = v[:QUERY_CELL_MAX] + " …[truncated]"
            elif isinstance(v, bytes):
                v = f"<{len(v)} bytes>"
            cells.append(v)
        out.append(cells)
    return {"columns": cols, "rows": out, "truncated": len(rows) > limit}


# ----------------------------------------------------------------------- main
def _out(obj, as_json):
    if as_json or not isinstance(obj, list):
        print(json.dumps(obj, ensure_ascii=False, indent=None if isinstance(obj, list) else 1))
        return
    for h in obj:
        if "excerpt" in h:
            print(f"[{h['session']}:{h['line']} {str(h['ts'] or '')[:16]} {h['kind']}"
                  f"{'/' + h['tool_name'] if h.get('tool_name') else ''}] {h['excerpt']}")
        else:
            print(json.dumps(h, ensure_ascii=False))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="sessions_index.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("index")
    p.add_argument("provider")
    p.add_argument("root")
    sub.add_parser("refresh")
    p = sub.add_parser("search")
    p.add_argument("query")
    p.add_argument("-n", type=int, default=5)
    p.add_argument("--kind")
    p.add_argument("--tool")
    p.add_argument("--session")
    p.add_argument("--since")
    p.add_argument("--until")
    p.add_argument("--json", action="store_true")
    p.add_argument("--exclude", help="session to leave out (with its subagents)")
    p.add_argument("--catch-up", metavar="ROOT", help="index recent unread bytes under ROOT first")
    p = sub.add_parser("query")
    p.add_argument("sql")
    p.add_argument("--max-rows", type=int, default=50)
    p = sub.add_parser("read")
    p.add_argument("session")
    p.add_argument("--from", dest="from_line", type=int)
    p.add_argument("--to", dest="to_line", type=int)
    p.add_argument("--max-chars", type=int, default=READ_CHARS_DEFAULT)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("list")
    p.add_argument("--since")
    p.add_argument("--until")
    p.add_argument("--no-subagents", action="store_true")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--json", action="store_true")
    sub.add_parser("status")
    a = ap.parse_args(argv)
    if a.cmd == "index":
        print(json.dumps(index_dir(a.provider, a.root), ensure_ascii=False))
    elif a.cmd == "refresh":
        if os.environ.get("CCC_SESSION_LOG_INDEX", "0").strip() != "1":
            print(json.dumps({"ok": True, "skipped": "CCC_SESSION_LOG_INDEX!=1"}))
            return 0
        root = os.environ.get("CCC_SESSION_LOG_CLAUDE_ROOT") or os.path.expanduser("~/.claude/projects")
        t0 = time.time()
        res = index_dir("claude", root)
        res.update(ok=True, seconds=round(time.time() - t0, 1))
        print(json.dumps(res, ensure_ascii=False))
    elif a.cmd == "search":
        if a.catch_up:
            catch_up(a.catch_up)
        _out(search(a.query, a.n, a.kind, a.tool, a.session, a.since, a.until,
                    exclude_session=a.exclude), a.json)
    elif a.cmd == "query":
        try:
            _out(query(a.sql, a.max_rows), True)
        except QueryError as e:
            _out({"error": str(e)}, True)
            return 2
    elif a.cmd == "read":
        _out(read(a.session, a.from_line, a.to_line, a.max_chars), True)
    elif a.cmd == "list":
        _out(list_sessions(a.since, a.until, not a.no_subagents, a.limit), a.json)
    elif a.cmd == "status":
        print(json.dumps(status(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
