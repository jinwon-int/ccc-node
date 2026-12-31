#!/usr/bin/env python3
"""gotgan (곳간) — nunchi's own verbatim transcript store (#2331).

A dependency-light replacement candidate for the MemPalace verbatim layer
(#816). stdlib sqlite3 only: no model, no server, nothing to install. A node
that runs an embedding server can add a vector score (#3326, off by default).

Index layout (one file, default ``$NUNCHI_HOME/gotgan.db``), schema 2:
  chunks       one row per user/assistant message; a long message is split
               into pieces, never cut (tool results, hidden reasoning and
               <system-reminder> blocks are dropped)
  tok          contentless FTS5 over ``tokens()``: Hangul character bigrams,
               identifiers and their parts, in one list, so a Korean word and
               a PR number in the same question add up in one BM25 score
  stok, convs  the same tokens with one row per conversation
  tokv         fts5vocab over ``tok`` (document frequency per token)
  dirty        conversations whose ``stok`` row waits for a rebuild
  files        per-transcript byte offset for append-only incremental indexing
  vectors, signs   only on a node with an embedding server: gotgan_vectors.py

Search scores a message by four signals, each scaled to 0..1: BM25 of the
message, BM25 of its conversation, the share of the question's words (weighted
by rarity) the message really contains, and the share it holds close together.
Near-copies are folded and
one conversation holds at most ``PER_SESSION`` places. ``--also`` adds up the
scores of several wordings; the best hit of the question itself stays first.
Output lines mirror the excerpt lines nunchi.py already feeds to dialectic, so
the caller is backend-agnostic. The part of the caller's own conversation that is still in
its context is left out (``--own`` brings it back). A danso bridge that keeps
a journal folder per room gets the same split here: a search from one room does
not show another room's text (#3339). How these were chosen, and
what was tried and dropped: ``docs/gotgan-search.md``.

Usage:
  gotgan.py index <claude|codex|piri> <transcript-dir> [--scope S]
  gotgan.py index danso <danso-state-dir>          # its journal folders only
  gotgan.py search <query> [--also WORDS]... [-n N] [--since T] [--until T]
                   [--role user|agent] [--width N] [--scope S] [--own] [--json]
  gotgan.py show <number> [-B N] [-A N] [--json]   # the messages around a hit
  gotgan.py status
  gotgan.py prune            # drop already-indexed harness/self-prompt rows

Memory bound (P3-2): one ``index`` run reads at most ``GOTGAN_RUN_BYTES`` of
transcript bytes (default 64 MiB, floor 1 MiB) and stops; the per-file byte
offset means the next run resumes where this one left off, so a backlog
(first index on a node with years of rollouts) drains across hourly runs
instead of pulling whole files into RAM at once — the Termux RSS ceiling is
2.0 GB and the previous unbounded ``read()`` of a multi-hundred-MB rollout
sat on top of the lexical+bigram inserts of the same file.
"""
import argparse
import hashlib
import json
import math
import mmap
import os
import re
import sqlite3
import stat
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gotgan_vectors  # noqa: E402
import session_redact  # noqa: E402

SCHEMA_VERSION = 2
MAX_BODY = 4000          # sessions_index.py's cap per text block; gotgan v1's cut
PIECE = 2000             # a longer message is stored in pieces of about this size
MAX_PIECES = 40          # ... at most this many (80,000 characters of one message)
EXCERPT = 300            # characters shown around the best match, unless the caller asks for more
CLI_EXCERPT = 900        # what the search command shows: 300 often cut the answer off (#3326)
RRF_K = 60               # sessions_index.py's fusion constant
RECENCY_DAYS = 90.0      # half-weight horizon for the recency boost
RECENCY_WEIGHT = 0.004   # small: a tie-breaker, never outranks a better match
# --- schema 2 ranking (values measured in docs/gotgan-search.md)
TOKEN_MAX = 64           # a longer identifier is indexed by its parts only
QUERY_TOKENS = 12        # rarest tokens of the question that are looked up ...
QUERY_ROWS = 3000        # ... while they match no more messages than this together
QUERY_LEAST = 3          # ... but always this many, however common they are
CANDIDATES = 100         # messages scored per search
CONVERSATIONS = 60       # conversations that can lend their score to a message
WORD_SHARE = 1.5         # weight of the share of question words a message holds
NEAR = 120               # characters within which question words count as said together
NEAR_SHARE = 1.0         # weight of the share of question words said together
PER_SESSION = 2          # places one conversation may hold in the result
RECENCY_SHARE = 0.02     # the same tie-breaker on the schema 2 scale (0..4)
PROVIDERS = ("claude", "codex", "piri", "danso")
# Danso keeps one journal folder per login kind (``glm-journals`` ...), and with
# audience-scoped memory ``<that>-audience/<scope>/``. Its state folder holds
# other JSONL files too (tool caches), so nothing else in there is read.
_DANSO_JOURNALS = re.compile(r"([a-z0-9]+-)?journals(-audience)?")
_AUDIENCE = "-audience"
_AUDIENCE_SCOPE = re.compile(r"shared|private-[0-9a-f]{32}")
# The caller's own conversation: the id its shell carries, and the transcript
# record that says "everything before this left the context" (#3327). Inside a
# JSON string the quotes are escaped, so quoted text never looks like one.
_OWN_ENV = ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")
_OWN_ID = re.compile(r"[0-9A-Za-z-]{8,64}")
_COMPACTED = (b'"subtype":"compact_boundary"', b'"type":"compacted"',
              b'"customType":"danso.compaction.v1"')

_HANGUL_RUN = re.compile(r"[가-힣]+")
_TOKEN = re.compile(r"[A-Za-z0-9_.\-/#]+|[가-힣]+")
_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
_CMD_NOISE = re.compile(r"^\s*<(command-|local-command-|bash-|task-notification)", re.S)
_ADVICE = re.compile(r"<ccc_skill_advice>.*?</ccc_skill_advice>", re.S)
# Bridge/harness events and interrupts are not conversation.
_NOISE_PREFIX = ("[external_event:", "[Request interrupted", "[SYSTEM NOTIFICATION",
                 # bridge/core/danso_recovery.py, sent when a paused task is continued
                 "The user selected Continue for an interrupted task.")
# nunchi's own synthesis prompts (dialectic / synthesize-stdin). A session that
# opens with one is a synthesis call, not a conversation: indexing it makes
# every later query retrieve its own echoed prompt (#2331 shadow: 16% of the
# the shadow node index). Keep in sync with nunchi.py's prompt openings.
_SELF_PROMPTS = (
    "아래는 peer 메모리(요약 사실)와 MemPalace",
    "아래는 Family Wiki에서 검색한 근거다",
)
# Codex writes its own harness injections into the rollout as *user* turns:
# the AGENTS.md/loader preamble, internal goal context, plugin and environment
# blocks. They are prompt plumbing, not something the owner said, and they are
# the four most frequent "USER" bodies in the shadow node's index (2026-10-18:
# 419 / 324 / 170 / 55 rows of 17,487 codex chunks). A USER message that opens
# with one is dropped whole; the session itself stays indexed.
_CODEX_HARNESS_PREFIXES = (
    "# AGENTS.md instructions",
    "<codex_internal_context",
    "<recommended_plugins",
    "<environment_context",
    "<user_instructions",
    "<permissions instructions",
    "<apps_instructions",
    "<turn_aborted",
)
# Automation working dirs whose transcripts are pipeline I/O, not dialogue.
_SKIP_DIR_MARKERS = ("ccc-claude-distill", "nunchi-audit-synth")
RUN_BYTES_DEFAULT = 64 * 1024 * 1024
RUN_BYTES_FLOOR = 1024 * 1024


def run_bytes_budget():
    """Transcript bytes one ``index`` run may consume (``GOTGAN_RUN_BYTES``)."""
    raw = os.environ.get("GOTGAN_RUN_BYTES", "").strip()
    try:
        n = int(raw) if raw else RUN_BYTES_DEFAULT
    except ValueError:
        n = RUN_BYTES_DEFAULT
    return max(n, RUN_BYTES_FLOOR)
_STOP = {
    "the", "a", "an", "of", "to", "in", "and", "or", "is", "are", "was", "were",
    "what", "which", "how", "when", "where", "who", "why", "did", "do", "does",
    "무엇", "어떻게", "어디", "어느", "언제", "누가", "왜", "그리고", "또는",
    "있다", "없다", "한다", "했다", "된다", "됐다", "기억나", "알려줘", "말해줘",
}
_PARTICLE = re.compile(
    r"(에서는|에서|으로|이라|이란|인가|인지|한다|했다|합니까|입니까"
    r"|은|는|이|가|을|를|의|에|로|와|과|도|만)$")


# --------------------------------------------------------------------------- db
def db_path():
    explicit = os.environ.get("GOTGAN_DB")
    if explicit:
        return explicit
    home = os.environ.get("NUNCHI_HOME") or os.path.expanduser("~/.nunchi")
    return os.path.join(home, "gotgan.db")


def connect(path=None):
    path = path or db_path()
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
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
        inode INTEGER, indexed_at REAL, skip INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS chunks(
        id INTEGER PRIMARY KEY, provider TEXT, scope TEXT, session TEXT,
        path TEXT, seq INTEGER, ts TEXT, role TEXT, body TEXT,
        hash TEXT UNIQUE);
    CREATE INDEX IF NOT EXISTS chunks_path ON chunks(path);
    CREATE INDEX IF NOT EXISTS chunks_scope ON chunks(scope);
    """)
    if _outdated(c):
        _upgrade(c)
    c.commit()   # never leave a write transaction open across calls
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return c


def _has(c, table):
    return c.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone() is not None


def _outdated(c):
    # v1 tables beside the new ones: an older gotgan.py ran on this store in between
    return _has(c, "chunks_tri") or not _has(c, "tok")


def _token_table(c, name):
    words = "tokenize=\"unicode61 remove_diacritics 0 tokenchars '._-/#'\""
    try:
        c.execute(f"CREATE VIRTUAL TABLE {name} USING"
                  f" fts5(t, content='', contentless_delete=1, {words})")
    except sqlite3.OperationalError:     # SQLite < 3.43 cannot delete from a contentless table
        c.execute(f"CREATE VIRTUAL TABLE {name} USING fts5(t, {words})")


def _upgrade(c):
    """Create the schema 2 index, from the stored rows where there are any.

    One transaction: a run killed halfway leaves the v1 store as it was, and
    ``search`` keeps reading that until the next run finishes the job. Files
    with a message v1 cut at 4,000 characters are marked as replaced, so
    ``index_file`` reads each again in full while its transcript still exists;
    until then, and for good where it does not, the stored rows stay.
    Credentials v1 stored are replaced by the redaction marker.
    """
    c.execute("BEGIN IMMEDIATE")
    if not _outdated(c):                 # another process upgraded while this one waited
        c.rollback()
        return
    try:
        for table in ("tokv", "tok", "stok", "convs", "dirty"):
            c.execute(f"DROP TABLE IF EXISTS {table}")
        _token_table(c, "tok")
        _token_table(c, "stok")
        c.execute("CREATE VIRTUAL TABLE tokv USING fts5vocab('tok', 'row')")
        c.execute("CREATE TABLE convs(id INTEGER PRIMARY KEY, session TEXT UNIQUE)")
        c.execute("CREATE TABLE dirty(session TEXT PRIMARY KEY) WITHOUT ROWID")
        c.execute("CREATE INDEX IF NOT EXISTS chunks_session ON chunks(session)")
        c.execute("UPDATE files SET inode=-1 WHERE path IN"
                  " (SELECT path FROM chunks WHERE length(body)=?)", (MAX_BODY,))
        last = 0
        while True:
            rows = c.execute("SELECT id, session, body FROM chunks WHERE id>? ORDER BY id LIMIT 500",
                             (last,)).fetchall()
            if not rows:
                break
            clean = [(rid, session_redact.redact(body)) for rid, _s, body in rows]
            c.executemany("UPDATE chunks SET body=? WHERE id=?",
                          [(new, rid) for (rid, new), (_r, _s, old) in zip(clean, rows) if new != old])
            c.executemany("INSERT INTO tok(rowid, t) VALUES(?,?)",
                          [(rid, " ".join(tokens(body))) for rid, body in clean])
            c.executemany("INSERT OR IGNORE INTO dirty VALUES(?)", {(s or "",) for _r, s, _b in rows})
            last = rows[-1][0]
        _rebuild_conversations(c)
        for old in ("chunks_tri", "chunks_bi", "vecs"):
            c.execute(f"DROP TABLE IF EXISTS {old}")
        c.execute("INSERT OR REPLACE INTO meta VALUES('schema', ?)", (str(SCHEMA_VERSION),))
        c.commit()
    except BaseException:
        c.rollback()
        raise


def _rebuild_conversations(c):
    """Rewrite the conversation row of every session a change marked dirty."""
    for (session,) in c.execute("SELECT session FROM dirty").fetchall():
        c.execute("INSERT OR IGNORE INTO convs(session) VALUES(?)", (session,))
        cid = c.execute("SELECT id FROM convs WHERE session=?", (session,)).fetchone()[0]
        c.execute("DELETE FROM stok WHERE rowid=?", (cid,))
        text = " ".join(" ".join(tokens(body)) for (body,) in c.execute(
            "SELECT body FROM chunks WHERE COALESCE(session, '')=?", (session,)))
        if text:
            c.execute("INSERT INTO stok(rowid, t) VALUES(?,?)", (cid, text))
        else:
            c.execute("DELETE FROM convs WHERE id=?", (cid,))
        c.execute("DELETE FROM dirty WHERE session=?", (session,))


def connect_ro(path=None):
    """Read-only connection for search/status: takes no write lock, so a
    long-lived caller (dialectic, bench) can never block a concurrent indexer
    or another reader."""
    path = path or db_path()
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)


def bigrams(text):
    """Hangul runs → space-separated character bigrams (single syllables kept)."""
    out = []
    for run in _HANGUL_RUN.findall(text or ""):
        if len(run) == 1:
            out.append(run)
        else:
            out.extend(run[i:i + 2] for i in range(len(run) - 1))
    return " ".join(out)


_IDENT = re.compile(r"[a-z0-9]+(?:[._\-/#][a-z0-9]+)*")
_ALNUM = re.compile(r"[a-z0-9]+")
_LETTERS = re.compile(r"[^\W\d_a-z]+")          # any other script, Hangul included
_HEX = re.compile(r"(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}")


def tokens(text):
    """Index and query tokens of ``text``, in order, duplicates kept.

    Hangul (and any other non-ASCII script) becomes character bigrams, so a
    word matches whatever particle follows it. An identifier is kept whole and
    also split, so ``ccc-node#2331`` is found by itself, by ``2331`` and by
    ``ccc-node``. Two-letter words (PR, CI) count: v1 dropped them because a
    trigram index cannot hold them.
    """
    text = unicodedata.normalize("NFC", text or "").lower()
    out = []
    for run in _LETTERS.findall(text):
        if len(run) == 1:
            out.append(run)
        else:
            out.extend(run[i:i + 2] for i in range(len(run) - 1))
    for word in _IDENT.findall(text):
        if 1 < len(word) <= TOKEN_MAX:
            out.append(word)
        parts = _ALNUM.findall(word)
        if len(parts) > 1:
            out.extend(p for p in parts if 1 < len(p) <= TOKEN_MAX)
    return out


# ------------------------------------------------------------------- parsing
def _text_blocks(content, allowed):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return " ".join(
        b.get("text", "") for b in content
        if isinstance(b, dict) and b.get("type") in allowed and isinstance(b.get("text"), str))


def _clean(text):
    text = unicodedata.normalize("NFC", _ADVICE.sub("", _REMINDER.sub("", text or ""))).strip()
    if not text or _CMD_NOISE.match(text) or text.startswith(_NOISE_PREFIX):
        return ""
    return session_redact.redact(text)      # a credential never reaches the store


def pieces(text, size=PIECE, most=MAX_PIECES):
    """``text`` cut at paragraph, line or word ends into parts of ``size``.

    v1 kept the first 4,000 characters and lost the rest: on one node the
    review packets and long reports of worker sessions kept 22% of their text.
    """
    out, start = [], 0
    while start < len(text) and len(out) < most:
        end = min(len(text), start + size)
        if end < len(text):
            for mark in ("\n\n", "\n", ". ", " "):
                cut = text.rfind(mark, start + size // 2, end)
                if cut > 0:
                    end = cut + len(mark)
                    break
        part = text[start:end].strip()
        if part:
            out.append(part)
        start = end
    return out


def parse_line(provider, d):
    """One JSONL record → (role, text, ts, session) or None.

    Only human-visible conversation text is kept: tool calls/results and
    hidden reasoning never enter the index (same exclusion as session-tail).
    """
    if not isinstance(d, dict):
        return None
    if provider == "claude":
        if d.get("type") not in ("user", "assistant") or d.get("isMeta"):
            return None
        msg = d.get("message") or {}
        if not isinstance(msg, dict):
            return None
        content = msg.get("content")
        if isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        role = "USER" if d["type"] == "user" else "AGENT"
        text = _text_blocks(content, {"text"})
        return role, text, d.get("timestamp"), d.get("sessionId")
    if provider == "codex":
        return _parse_codex(d)
    if provider in ("piri", "danso"):    # the same record shape; danso's state is type=custom
        if d.get("type") != "message":
            return None
        item = d.get("message") or {}
        if not isinstance(item, dict):
            return None
        role = {"user": "USER", "assistant": "AGENT"}.get(str(item.get("role")))
        if not role:
            return None
        return role, _text_blocks(item.get("content"), {"text"}), d.get("timestamp"), None
    return None


def _parse_codex(d):
    item = d.get("payload") or {}
    if not isinstance(item, dict):
        return None
    if d.get("type") != "response_item" or item.get("type") != "message":
        return None
    role = {"user": "USER", "assistant": "AGENT"}.get(str(item.get("role")))
    if not role:
        return None
    text = _text_blocks(item.get("content"), {"input_text", "output_text"})
    if role == "USER" and text.rstrip().endswith("[nunchi-codex-feed-816]"):
        return None   # nunchi's own feed prompt, not conversation
    if role == "USER" and text.lstrip().startswith(_CODEX_HARNESS_PREFIXES):
        return None   # harness-injected preamble, not the owner speaking
    return role, text, d.get("timestamp"), None


def _safe_regular(path, root):
    """Owned regular file under root, no symlink on the way (session-tail rule)."""
    p = Path(path).absolute()
    if not p.is_relative_to(Path(root).absolute()):
        return None
    for part in [p, *p.parents]:
        if part.is_symlink():
            return None
    try:
        st = os.stat(p, follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
        return None
    return st


# ------------------------------------------------------------------- indexing
def _insert(c, provider, scope, session, path, seq, ts, role, body):
    h = hashlib.sha256(f"{path}\0{seq}\0{role}\0{body}".encode()).hexdigest()
    cur = c.execute(
        "INSERT OR IGNORE INTO chunks(provider,scope,session,path,seq,ts,role,body,hash)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (provider, scope, session, path, seq, ts, role, body, h))
    if cur.rowcount != 1:
        return 0
    rid = cur.lastrowid
    c.execute("INSERT INTO tok(rowid, t) VALUES(?,?)", (rid, " ".join(tokens(body))))
    c.execute("INSERT OR IGNORE INTO dirty VALUES(?)", (session or "",))
    return 1


def _drop_chunk(c, rid):
    c.execute("INSERT OR IGNORE INTO dirty SELECT COALESCE(session, '') FROM chunks WHERE id=?",
              (rid,))
    c.execute("DELETE FROM tok WHERE rowid=?", (rid,))
    c.execute("DELETE FROM chunks WHERE id=?", (rid,))


def _drop_path(c, path):
    for (rid,) in list(c.execute("SELECT id FROM chunks WHERE path=?", (path,))):
        _drop_chunk(c, rid)


def _message(provider, raw):
    """parse_line for one raw transcript line; None when it is not JSON."""
    try:
        d = json.loads(raw)
    except ValueError:
        return None
    return parse_line(provider, d)


def index_file(c, provider, path, root, scope, max_bytes=None, run_bytes=None):
    """Index the unread tail of one transcript.

    Returns ``(chunks_added, bytes_consumed, pending)``; ``pending`` is True
    when ``max_bytes`` stopped the read before EOF, i.e. the file still has
    unread complete lines for the next run.

    A transcript to be read again from the start is read whole or not at all.
    Its stored rows are the only copy once it expires, so they stay until a run
    has room for the file; one larger than ``run_bytes``, a whole run, is read
    in its turn all the same.
    """
    st = _safe_regular(path, root)
    if st is None:
        return 0, 0, False
    key = str(Path(path).absolute())
    row = c.execute("SELECT size, offset, inode, skip FROM files WHERE path=?",
                    (key,)).fetchone()
    offset = 0
    skip = 1 if any(m in key for m in _SKIP_DIR_MARKERS) else 0
    if row:
        _size, prev_off, inode, prev_skip = row
        if inode != st.st_ino or st.st_size < prev_off:
            if max_bytes is not None and max_bytes < st.st_size <= (run_bytes or 0):
                return 0, 0, True
            _drop_path(c, key)          # rewritten/rotated → reindex from scratch
            max_bytes = None
        else:
            offset = prev_off
            skip = skip or (prev_skip or 0)
    if offset == st.st_size and row:
        return 0, 0, False
    seq0 = c.execute("SELECT COALESCE(MAX(seq), -1) FROM chunks WHERE path=?",
                     (key,)).fetchone()[0] + 1
    added = used = 0
    pending = False
    session_default = Path(key).stem
    seq = seq0
    with open(key, "rb") as fh:
        fh.seek(offset)
        for raw in fh:                   # line by line: memory stays flat for any file size
            if not raw.endswith(b"\n"):
                break                    # a half-written tail waits for the next run
            # The first line is read even if it is longer than the budget:
            # otherwise the offset would never move past it.
            if max_bytes is not None and used and used + len(raw) > max_bytes:
                pending = True
                break
            used += len(raw)
            parsed = _message(provider, raw)
            if not parsed:
                continue
            role, text, ts, session = parsed
            if skip:
                continue
            if role == "USER" and (text or "").lstrip().startswith(_SELF_PROMPTS):
                skip = 1                 # synthesis session: drop it whole
                _drop_path(c, key)
                continue
            body = _clean(text)
            if not body:
                continue
            for part in pieces(body):
                added += _insert(c, provider, scope, session or session_default, key, seq,
                                 ts, role, part)
                seq += 1
    if not used:
        return 0, 0, False
    c.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?,?)",
              (key, provider, st.st_size, offset + used, st.st_ino, time.time(), skip))
    return (0 if skip else added), used, pending


def _transcripts(provider, root, scope=""):
    """``[(path, scope)]`` of the transcripts below ``root``, in a fixed order."""
    root = Path(root)
    if provider != "danso":
        return [(p, scope) for p in sorted(root.rglob("*.jsonl"))]
    out = []
    for folder in sorted(root.glob("*journals*")):
        if not _DANSO_JOURNALS.fullmatch(folder.name):
            continue
        if folder.name.endswith(_AUDIENCE):
            out += [(p, p.parent.name) for p in sorted(folder.glob("*/*.jsonl"))
                    if _AUDIENCE_SCOPE.fullmatch(p.parent.name)]
        else:
            out += [(p, scope) for p in sorted(folder.glob("*.jsonl"))]
    return out


def index_dir(provider, root, scope="", run_bytes=None):
    if provider not in PROVIDERS:
        raise SystemExit(f"provider must be one of {PROVIDERS}")
    root = os.path.abspath(os.path.expanduser(root))
    started = time.monotonic()
    c = connect()
    budget = run_bytes_budget() if run_bytes is None else max(int(run_bytes), RUN_BYTES_FLOOR)
    remaining = budget
    total = files = bytes_read = pending_files = 0
    paths = _transcripts(provider, root, scope)
    _rebuild_conversations(c)            # left over when an earlier run was cut short
    c.commit()
    for i, (p, room) in enumerate(paths):
        if remaining <= 0:
            # Budget spent: everything not yet visited waits for the next run.
            # Count only files that actually have unread bytes so a drained
            # tree reports 0 pending even when the loop stopped early.
            pending_files += sum(1 for q, _room in paths[i:] if _has_unread(c, q, root))
            break
        n, used, pending = index_file(c, provider, p, root, room, remaining, budget)
        c.commit()
        total += n
        files += 1 if n else 0
        bytes_read += used
        remaining -= used
        if pending:
            pending_files += 1
    _rebuild_conversations(c)
    c.execute("INSERT OR REPLACE INTO meta VALUES('last_index', ?)",
              (datetime.now(timezone.utc).isoformat(timespec="seconds"),))
    c.commit()
    _give_back_space(c)
    vectors = gotgan_vectors.index(c, started)      # last: the words are safe by now
    c.close()
    return {"provider": provider, "files_changed": files, "chunks_added": total,
            "bytes_read": bytes_read, "run_bytes": budget, "files_pending": pending_files, **vectors}


def _give_back_space(c):
    """Shrink the file after the upgrade dropped the v1 indexes (half of it)."""
    free, pages = (c.execute(f"PRAGMA {p}").fetchone()[0] for p in ("freelist_count", "page_count"))
    if free * 4 > pages:
        try:
            c.execute("VACUUM")
        except sqlite3.Error:            # no room for the copy, or a reader holds on: next run
            pass


def _has_unread(c, path, root):
    st = _safe_regular(path, root)
    if st is None:
        return False
    row = c.execute("SELECT offset, inode FROM files WHERE path=?",
                    (str(Path(path).absolute()),)).fetchone()
    if not row:
        return st.st_size > 0
    return row[1] != st.st_ino or row[0] < st.st_size


def prune():
    """Drop rows an older indexer admitted that the current filters reject.

    Index-time exclusion only protects new rows; the shadow index already
    carried ~970 codex harness preambles and the nunchi synthesis prompts.
    Scans USER bodies only (the filters are USER-side) and removes each
    matching chunk with its index rows. Idempotent; reports counts.
    """
    p = db_path()
    if not os.path.exists(p):
        return {"state": "absent", "db": p, "pruned": 0}
    c = connect()
    pruned = {"codex_harness": 0, "self_prompt": 0}
    for rid, provider, body in list(c.execute(
            "SELECT id, provider, body FROM chunks WHERE role='USER'")):
        head = (body or "").lstrip()
        if provider == "codex" and head.startswith(_CODEX_HARNESS_PREFIXES):
            pruned["codex_harness"] += 1
        elif head.startswith(_SELF_PROMPTS):
            pruned["self_prompt"] += 1
        else:
            continue
        _drop_chunk(c, rid)
    _rebuild_conversations(c)
    c.commit()
    c.close()
    return {"state": "ok", "db": p, "pruned": sum(pruned.values()), **pruned}


# ------------------------------------------------------------------- search
def terms(query, max_terms=8):
    out = []
    for tok in _TOKEN.findall(query or ""):
        base = _PARTICLE.sub("", tok) if _HANGUL_RUN.fullmatch(tok) else tok
        if base.lower() in _STOP or base in _STOP or base in out:
            continue
        if _HANGUL_RUN.fullmatch(base):
            if len(base) >= 2:
                out.append(base)
        elif len(base) >= 3:
            out.append(base)
    return out[:max_terms]


def _fts_quote(s):
    return '"' + s.replace('"', '""') + '"'


def _lex_rank(c, query, scope, limit):
    ts = terms(query)
    hangul = [t for t in ts if _HANGUL_RUN.fullmatch(t)]
    other = [t for t in ts if not _HANGUL_RUN.fullmatch(t)]
    ranks = []
    scope_sql = " AND k.scope=?" if scope else ""
    scope_arg = (scope,) if scope else ()
    if other:
        q = " OR ".join(_fts_quote(t) for t in other)
        ranks.append([r[0] for r in c.execute(
            "SELECT t.rowid FROM chunks_tri t JOIN chunks k ON k.id=t.rowid"
            f" WHERE chunks_tri MATCH ?{scope_sql} ORDER BY bm25(chunks_tri) LIMIT ?",
            (q, *scope_arg, limit))])
    if hangul:
        q = " OR ".join(_fts_quote(bigrams(t)) for t in hangul)
        ranks.append([r[0] for r in c.execute(
            "SELECT b.rowid FROM chunks_bi b JOIN chunks k ON k.id=b.rowid"
            f" WHERE chunks_bi MATCH ?{scope_sql} ORDER BY bm25(chunks_bi) LIMIT ?",
            (q, *scope_arg, limit))])
    return ranks, ts


def _recency(ts):
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - t).total_seconds() / 86400.0
        return RECENCY_WEIGHT * (1.0 / (1.0 + max(age, 0.0) / RECENCY_DAYS))
    except (TypeError, ValueError):
        return 0.0


def _excerpt(body, ts):
    low = body.lower()
    pos = -1
    for t in ts:
        pos = low.find(t.lower())
        if pos >= 0:
            break
    start = max(0, (pos if pos >= 0 else 0) - EXCERPT // 3)
    piece = body[start:start + EXCERPT].replace("\n", " ")
    return ("…" if start else "") + piece + ("…" if start + EXCERPT < len(body) else "")


def _last_compaction(path):
    """Time of the last context compaction in a transcript, "" when it has none."""
    try:
        with open(path, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as text:
            at = max(text.rfind(mark) for mark in _COMPACTED)
            if at < 0:
                return ""
            end = text.find(b"\n", at)
            line = text[text.rfind(b"\n", 0, at) + 1:end if end >= 0 else len(text)]
        return str(json.loads(line).get("timestamp") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def _danso_journal(pid=None):
    """The journal of the danso session this process runs under, or None.

    Danso starts its tools with PATH and HOME only, so the environment does not
    say who asks. Its own command line does: ``danso ... --session <journal>``.
    """
    pid = pid or os.getppid()
    for _step in range(32):
        try:
            argv = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", "replace").split("\0")
            stat_line = Path(f"/proc/{pid}/stat").read_text(errors="replace")
            parent = int(stat_line.rpartition(")")[2].split()[1])
        except (OSError, ValueError, IndexError):
            return None
        if os.path.basename(argv[0]) == "danso" and "--session" in argv[1:-1]:
            return Path(argv[argv.index("--session", 1) + 1])
        if parent <= 1:
            return None
        pid = parent
    return None


def _rooms(journal):
    """The scopes a danso session may see, or None for all of them.

    A private room also sees what was stored without a scope, a shared one does
    not (the rule of the bridge's own memory). This keeps rooms apart in the
    answers; it is no access control: a tool that runs on the host can open the
    store and the journals themselves.
    """
    if journal is None or not journal.parent.parent.name.endswith(_AUDIENCE):
        return None
    return _room_scopes(journal.parent.name)


def _room_scopes(scope):
    return ("", scope) if scope.startswith("private-") else (scope,)


def _asking_rooms(journal):
    """``_rooms``, or the room ``GOTGAN_ROOM`` names when no danso session asks.

    The weekly bench grades one room from cron, where no session says which. A
    danso session keeps its own room whatever the variable says, and a value
    that is not a room finds nothing instead of every room.
    """
    rooms, asked = _rooms(journal), os.environ.get("GOTGAN_ROOM")
    if rooms is not None or asked is None:
        return rooms
    return _room_scopes(asked) if _AUDIENCE_SCOPE.fullmatch(asked) else ()


def _own_talk(c, journal=None):
    """``(session, since)`` of the caller's own conversation, or None.

    What was said after ``since`` is still in the caller's context, so finding
    it again only takes places away from older conversations (#3327). What a
    compaction took out of the context stays searchable.
    """
    own = next((os.environ[k] for k in _OWN_ENV if os.environ.get(k)),
               journal.stem if journal else "")
    if not _OWN_ID.fullmatch(own):
        return None
    # a Codex conversation is stored under its file name, which ends in the id
    row = c.execute("SELECT session FROM convs WHERE session=? OR session LIKE ?",
                    (own, f"%-{own}")).fetchone()
    if row is None:
        return None
    paths = [p for (p,) in c.execute("SELECT DISTINCT path FROM chunks WHERE session=?", row)]
    main = next((p for p in paths if Path(p).stem == row[0]), "")
    return row[0], _last_compaction(main)


_AGO = re.compile(r"(\d{1,4})([hdw])")
_DAYS = {"today": 0, "오늘": 0, "yesterday": 1, "어제": 1}


def when(text, end=False):
    """``2026-12-20`` · ``today`` · ``yesterday`` · ``12h`` · ``2d`` · ``1w`` as a UTC time.

    A day is a day of this machine's clock; with ``end`` it is its last moment.
    Raises ValueError for anything else.
    """
    text = text.strip().lower()
    now = datetime.now().astimezone()
    ago = _AGO.fullmatch(text)
    if ago:
        unit = {"h": "hours", "d": "days", "w": "weeks"}[ago.group(2)]
        moment = now - timedelta(**{unit: int(ago.group(1))})
    else:
        day = (now - timedelta(days=_DAYS[text])).date() if text in _DAYS else \
            datetime.strptime(text, "%Y-%m-%d").date()
        moment = datetime(day.year, day.month, day.day)
        moment = (moment + timedelta(days=1) if end else moment).astimezone()
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _limits(scope="", own=None, since=None, until=None, role=None, rooms=None):
    """SQL that keeps a message out of the ranking, and its parameters."""
    asked = [(col, val) for col, val in (("scope=?", scope), ("ts>=?", since), ("ts<?", until),
                                         ("role=?", (role or "").upper())) if val]
    args = [val for _col, val in asked]
    if rooms is not None:
        asked.append((f"COALESCE(scope, '') IN ({','.join('?' * len(rooms))})", None))
        args += rooms
    sql = ""
    if asked:
        # "+": a bare rowid makes FTS5 run the MATCH again for every id in the list (a minute on a large store)
        sql = f" AND +rowid IN (SELECT id FROM chunks WHERE {' AND '.join(col for col, _v in asked)})"
    if own:
        sql += " AND rowid NOT IN (SELECT id FROM chunks WHERE session=? AND COALESCE(ts, '9') > ?)"
        args += own
    return sql, args


def search(query, n=3, scope="", path=None, width=EXCERPT, own=False, also=(), **asked):
    """The ``n`` best messages. ``own`` also searches what the caller still has in context.

    ``also`` holds the same question in other words: every wording is searched
    and a message's scores are added up (#3401).
    ``asked`` narrows the search before anything is ranked: ``since`` and
    ``until`` (UTC times, see ``when``) and ``role`` (user or agent).
    """
    if not os.path.exists(path or db_path()):
        return []
    c = connect_ro(path)
    try:
        return _search(c, query, n, scope, width, own, also, **asked)
    finally:
        c.close()


def _search(c, query, n, scope, width, own=False, also=(), **asked):
    also = [text for text in dict.fromkeys(also) if text.strip() and text != query]
    if not _has(c, "tok"):
        if also or any(asked.values()):
            raise SystemExit("gotgan: 옛 형식 저장소는 거르기와 여러 표현 찾기를 지원하지 않습니다. 다음 갱신 때 새 형식으로 바뀝니다.")
        return _search_v1(c, query, n, scope)
    total = c.execute("SELECT MAX(id) FROM chunks").fetchone()[0]
    if not total:
        return []
    journal = _danso_journal()
    mine = None if own else _own_talk(c, journal)
    limits = _limits(scope, mine, rooms=_asking_rooms(journal), **asked)
    hidden = mine[0] if mine and not mine[1] else None
    # the vector score is for the question as asked: it needs no other wording
    alike = gotgan_vectors.nearest(c, query, limits, CANDIDATES)
    scores, rows, words = _scored(c, query, total, limits, hidden, alike)
    order = sorted(rows, key=lambda k: -scores[k])
    if also:
        # a message one wording dropped (no whole word) brings no score from it
        first, words, fused = order[:1], dict(words), {rid: scores[rid] for rid in rows}
        for text in also:
            more, found, other = _scored(c, text, total, limits, hidden, {})
            rows.update(found)
            words.update(other)
            for rid in found:
                fused[rid] = fused.get(rid, 0.0) + more[rid]
        scores, words = fused, list(words.items())
        # the best answer to the question as asked keeps its place
        order = first + sorted(rows.keys() - set(first), key=lambda k: (-scores[k], k))
    out, held, copies = [], {}, set()
    for rid in order:
        _id, provider, session, ts, role, body = rows[rid]
        copy = " ".join(body[:400].split())
        if held.get(session, 0) >= PER_SESSION or copy in copies:
            continue
        held[session] = held.get(session, 0) + 1
        copies.add(copy)
        out.append({"id": rid, "provider": provider, "session": session, "ts": ts,
                    "role": role, "score": round(scores[rid], 5),
                    "excerpt": _best_excerpt(session_redact.mask_personal(body), words, width)})
        if len(out) == n:
            break
    return out


def _scored(c, query, total, limits, hidden, alike):
    """``(scores, rows, words)`` of the candidates for one wording of a question."""
    seen = {}                                   # token -> messages that hold it
    for tok in dict.fromkeys(_query_tokens(query)):
        row = c.execute("SELECT doc FROM tokv WHERE term=?", (tok,)).fetchone()
        if row:
            seen[tok] = row[0]
        elif _HEX.fullmatch(tok):               # may still start a longer commit id
            seen[tok] = 1
    picked = _picked(seen)
    words = _word_weights(query, seen, total)
    scores = _message_scores(c, picked, limits)
    for rid, value in alike.items():
        scores[rid] = scores.get(rid, 0.0) + gotgan_vectors.WEIGHT * value
    if not scores:
        return {}, {}, words
    rows = {r[0]: r for r in c.execute(
        f"SELECT id, provider, session, ts, role, body FROM chunks WHERE id IN "
        f"({','.join('?' * len(scores))})", tuple(scores))}
    talk = _conversation_scores(c, picked, hidden) if picked else {}
    whole = sum(weight for _forms, weight in words) or 1.0
    for rid, r in list(rows.items()):
        body = r[5].lower()
        share = sum([w for forms, w in words if any([f in body for f in forms])]) / whole
        if not share and rid not in alike:   # shares syllables with the question, not a word
            del rows[rid]
            continue
        near, _at, held = _together(_marks(body, words), NEAR)
        scores[rid] += (talk.get(r[2] or "", 0.0) + WORD_SHARE * share
                        + (NEAR_SHARE * near / whole if held > 1 else 0.0)
                        + RECENCY_SHARE * _recency(r[3]) / RECENCY_WEIGHT)
    return scores, rows, words


def _short_ids(word):
    """The abbreviations a full commit id may have been written as."""
    return [word[:k] for k in (12, 10, 9, 8, 7)] if len(word) > 12 and _HEX.fullmatch(word) else []


def _query_tokens(query):
    out = tokens(query)
    return out + [short for tok in out for short in _short_ids(tok)]


def _picked(seen):
    """The rarest tokens of the question, up to ``QUERY_ROWS`` matches in all.

    A token most messages hold costs the most to look up and says the least.
    The bound keeps the time of a search flat as the store grows.
    """
    out, rows = [], 0
    for tok in sorted(seen, key=seen.get)[:QUERY_TOKENS]:
        rows += seen[tok]
        if len(out) >= QUERY_LEAST and rows > QUERY_ROWS:
            break
        out.append(tok)
    return out


def _match(picked):
    # an abbreviated commit id also finds the longer forms it starts
    return " OR ".join(_fts_quote(tok) + ("*" if _HEX.fullmatch(tok) else "") for tok in picked)


def _scaled(rows):
    best = rows[0][1] if rows else 0.0
    return {key: score / best for key, score in rows} if best > 0 else {k: 0.0 for k, _ in rows}


def _message_scores(c, picked, limits):
    if not picked:
        return {}
    where, args = limits
    return _scaled(c.execute(
        f"SELECT rowid, -rank FROM tok WHERE tok MATCH ?{where} ORDER BY rank LIMIT ?",
        (_match(picked), *args, CANDIDATES)).fetchall())


def _conversation_scores(c, picked, hidden=None):
    # the best conversation sets the scale, so a hidden one must not be ranked
    ranked = _scaled(c.execute(
        "SELECT rowid, -rank FROM stok WHERE stok MATCH ?"
        " AND rowid NOT IN (SELECT id FROM convs WHERE session=?) ORDER BY rank LIMIT ?",
        (_match(picked), hidden, CONVERSATIONS)).fetchall())
    names = dict(c.execute(
        f"SELECT id, session FROM convs WHERE id IN ({','.join('?' * len(ranked))})", tuple(ranked)))
    return {names[cid]: score for cid, score in ranked.items() if cid in names}


def _word_weights(query, seen, total):
    """``[(forms, weight)]`` for the words of the question the index knows.

    The weight is the rarity of the word's rarest token. A Hangul word also
    counts without its particle, so 「승인을」 is found in 「승인 완료」, and a
    commit id counts in its longer and shorter forms.
    """
    out = {}
    for word in _TOKEN.findall(unicodedata.normalize("NFC", query or "")):
        word = word.lower().strip("._-/#")
        known = [seen[tok] for tok in tokens(word) if tok in seen]
        forms = [word]
        if _HANGUL_RUN.fullmatch(word):
            base = _PARTICLE.sub("", word)
            forms += [base] if 2 <= len(base) < len(word) else []
        elif _HEX.fullmatch(word):
            forms += [short for short in _short_ids(word) if short in seen]
        if len(word) < 2 or not known or word in _STOP:
            continue
        n = min(known)
        out[tuple(forms)] = math.log(1 + (max(total - n, 0) + 0.5) / (n + 0.5))
    return list(out.items())


def _marks(low, words, most=40):
    """``[(position, word, weight)]`` of the question's words in a lower-cased message."""
    marks = []
    for forms, weight in words:
        word = forms[-1]
        at, found = low.find(word), 0
        while at >= 0 and found < most:
            marks.append((at, word, weight))
            at, found = low.find(word, at + len(word)), found + 1
    return sorted(marks)


def _together(marks, span):
    """``(weight, start, words)`` of the ``span`` characters that hold the most weight."""
    best = (0.0, 0, 0)
    for i, (at, _word, _weight) in enumerate(marks):
        held = {}
        for pos, word, weight in marks[i:]:
            if pos + len(word) > at + span:
                break
            held[word] = weight
        value = sum(held.values())
        if value > best[0]:
            best = (value, at, len(held))
    return best


def _best_excerpt(body, words, width):
    """The ``width`` characters of ``body`` that hold the most weight of ``words``."""
    if len(body) <= width:
        return body.replace("\n", " ")
    _value, at, _held = _together(_marks(body.lower(), words), width * 3 // 4)
    start = min(max(0, at - width // 4), len(body) - width)
    piece = body[start:start + width].replace("\n", " ")
    return ("…" if start else "") + piece + ("…" if start + width < len(body) else "")


def _search_v1(c, query, n, scope):
    """A store the next ``index`` run will upgrade: the v1 ranking of its word indexes."""
    ranks, ts = _lex_rank(c, query, scope, max(n * 10, 30))
    scores = {}
    for rank in ranks:
        for i, rid in enumerate(rank):
            scores[rid] = scores.get(rid, 0.0) + 1.0 / (RRF_K + i + 1)
    if not scores:
        return []
    rows = {r[0]: r for r in c.execute(
        f"SELECT id, provider, session, ts, role, body FROM chunks WHERE id IN "
        f"({','.join('?' * len(scores))})", tuple(scores))}
    for rid, r in rows.items():
        scores[rid] += _recency(r[3])
    return [{"id": rid, "provider": rows[rid][1], "session": rows[rid][2], "ts": rows[rid][3],
             "role": rows[rid][4], "score": round(scores[rid], 5),
             "excerpt": _excerpt(session_redact.mask_personal(session_redact.redact(rows[rid][5])), ts)}
            for rid in sorted(scores, key=lambda k: -scores[k])[:n]]


def show(rid, before=2, after=4, path=None):
    """The message ``rid`` with its neighbours in the same transcript, in order."""
    if not os.path.exists(path or db_path()):
        return []
    c = connect_ro(path)
    try:
        at = c.execute("SELECT path, seq, COALESCE(scope, '') FROM chunks WHERE id=?", (rid,)).fetchone()
        rooms = _asking_rooms(_danso_journal())
        if at is None or (rooms is not None and at[2] not in rooms):
            return []
        at = at[:2]
        cols = "SELECT id, provider, session, ts, role, body FROM chunks WHERE path=?"
        rows = c.execute(f"{cols} AND seq<? ORDER BY seq DESC LIMIT ?", (*at, max(before, 0))).fetchall()[::-1]
        rows += c.execute(f"{cols} AND seq>=? ORDER BY seq LIMIT ?", (*at, max(after, 0) + 1)).fetchall()
    finally:
        c.close()
    return [{"id": r[0], "provider": r[1], "session": r[2], "ts": r[3], "role": r[4],
             "text": session_redact.mask_personal(session_redact.redact(r[5]))} for r in rows]


def _local(ts, form="%Y-%m-%d"):
    """A stored UTC time on this machine's clock, the clock ``--since`` is read with."""
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone().strftime(form)
    except ValueError:
        return str(ts or "")[:10]


def format_lines(hits, numbers=False):
    return [(f"#{h['id']} " if numbers else "")
            + f"[{h['provider']} {_local(h['ts'])}] {h['role']}: {h['excerpt']}" for h in hits]


def format_talk(rows, rid):
    return [f"{'▶' if r['id'] == rid else ' '} #{r['id']} [{r['provider']} {_local(r['ts'], '%Y-%m-%d %H:%M')}]"
            f" {r['role']}: {r['text']}" for r in rows]


def status(path=None):
    p = path or db_path()
    if not os.path.exists(p):
        return {"state": "absent", "db": p}
    c = connect_ro(p)
    try:
        return _status(c, p)
    finally:
        c.close()


def _status(c, p):
    meta = dict(c.execute("SELECT k, v FROM meta"))
    return {
        "state": "ok", "db": p, "bytes": os.path.getsize(p),
        "chunks": c.execute("SELECT COUNT(*) FROM chunks").fetchone()[0],
        "files": c.execute("SELECT COUNT(*) FROM files").fetchone()[0],
        "by_provider": dict(c.execute("SELECT provider, COUNT(*) FROM chunks GROUP BY provider")),
        "integrity": c.execute("PRAGMA quick_check").fetchone()[0],
        "fts_rows": c.execute(
            f"SELECT COUNT(*) FROM {'tok' if _has(c, 'tok') else 'chunks_tri'}").fetchone()[0],
        "last_index": meta.get("last_index"), "schema": meta.get("schema"),
        "vectors": gotgan_vectors.status(c),
    }


def _time(end):
    def read(text):
        try:
            return when(text, end)
        except (ValueError, OverflowError):
            raise argparse.ArgumentTypeError(
                f"{text!r}: 2026-12-20, today, yesterday, 12h, 2d, 1w") from None
    return read


def _width(text):
    if not text.isdecimal() or not int(text):
        raise argparse.ArgumentTypeError("a number of characters, 1 or more")
    return int(text)


def _parser():
    ap = argparse.ArgumentParser(prog="gotgan")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("index")
    a.add_argument("provider")
    a.add_argument("dir")
    a.add_argument("--scope", default="")
    s = sub.add_parser("search")
    s.add_argument("query")
    s.add_argument("--also", action="append", default=[], metavar="WORDS",
                   help="the same question in other words; repeat it, 2 to 4 help most")
    s.add_argument("-n", type=int, default=3)
    s.add_argument("--scope", default="")
    s.add_argument("--since", type=_time(False), help="2026-12-20, today, yesterday, 12h, 2d, 1w")
    s.add_argument("--until", type=_time(True), help="the same; a day counts to its end")
    s.add_argument("--role", choices=("user", "agent"))
    s.add_argument("--width", type=_width, default=CLI_EXCERPT, metavar="N",
                   help=f"characters shown of each message (default {CLI_EXCERPT})")
    s.add_argument("--own", action="store_true",
                   help="also search the part of this conversation still in context")
    s.add_argument("--json", action="store_true")
    w = sub.add_parser("show")
    w.add_argument("number", type=lambda text: int(text.lstrip("#")))
    w.add_argument("-B", "--before", type=int, default=2)
    w.add_argument("-A", "--after", type=int, default=4)
    w.add_argument("--json", action="store_true")
    sub.add_parser("status")
    sub.add_parser("prune")
    return ap


def main(argv=None):
    args = _parser().parse_args(argv)
    if args.cmd == "index":
        print(json.dumps(index_dir(args.provider, args.dir, args.scope), ensure_ascii=False))
    elif args.cmd == "search":
        hits = search(args.query, args.n, args.scope, width=args.width, own=args.own, also=args.also,
                      since=args.since, until=args.until, role=args.role)
        print(json.dumps(hits, ensure_ascii=False) if args.json else "\n".join(format_lines(hits, True)))
        if hits and not args.json:
            print(f"앞뒤 대화 보기: gotgan.py show {hits[0]['id']}", file=sys.stderr)
    elif args.cmd == "show":
        rows = show(args.number, args.before, args.after)
        print(json.dumps(rows, ensure_ascii=False) if args.json else "\n".join(format_talk(rows, args.number)))
        return 0 if rows else 1
    elif args.cmd == "prune":
        print(json.dumps(prune(), ensure_ascii=False))
    else:
        print(json.dumps(status(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
