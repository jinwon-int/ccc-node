"""Optional vector score for gotgan (#3326). Off unless the node names a server.

A question in other words than the conversation used is what gotgan's word
index cannot find. Where a local embedding server runs (llama.cpp with a Jina
retrieval model), ``gotgan.py index`` also stores one vector per message and a
search adds a fourth signal. Standard library only. Measurements and the way to
switch it on: ``docs/gotgan-search.md``.

Setting: ``$NUNCHI_HOME/gotgan-vector-url``, written by ``install-nunchi.sh
--gotgan-vector-url``; the environment variable ``GOTGAN_VECTOR_URL`` wins, and
``off`` there switches it off. Transcripts are private, so the server must be
on this machine: any address that is not loopback is refused.

A server that is missing, slow or broken never fails a search or an index run.
The search uses words only, and the refresh status says so.

Tables, created by the first run with a server:
  vectors   one row per message: the vector in signed bytes, and its length
  signs     the sign of every dimension, one bit each: a fast first pass
A trigger removes both with the message, whichever version of gotgan deletes it.
"""
import array
import heapq
import http.client
import json
import math
import operator
import os
import time
from urllib.parse import urlsplit

WEIGHT = 0.75            # of the best vector match (measured in docs/gotgan-search.md)
FIRST_PASS = 1000        # messages the sign bits pass on to the exact comparison
ASK_TIMEOUT = 2          # seconds a search waits; an indexing server answers later
PIECE_TIMEOUT = 120      # seconds for one message while indexing
SAME_MODEL = 0.99        # cosine of the probe text; two builds of one model gave 0.9998
DOCUMENT, QUERY = "Document: ", "Query: "      # the prefixes the Jina models were trained with
PROBE = "gotgan: 같은 모델이면 같은 문장의 벡터가 같다."
LOOPBACK = ("127.0.0.1", "::1", "localhost")
_REPLY_MAX = 4 * 1024 * 1024
_sumprod = getattr(math, "sumprod", None) or (lambda a, b: sum(map(operator.mul, a, b)))
_ones = getattr(int, "bit_count", None) or (lambda n: bin(n).count("1"))


class NoAnswer(Exception):
    """The server gave no usable vector."""


class Refused(NoAnswer):
    """The server is up but does not take this text."""


def server():
    """``(host, port, path)`` of the node's server, None when switched off.

    Raises ValueError for a setting that must not be used.
    """
    url = os.environ.get("GOTGAN_VECTOR_URL", "").strip()
    if not url:
        home = os.environ.get("NUNCHI_HOME") or os.path.expanduser("~/.nunchi")
        try:
            with open(os.path.join(home, "gotgan-vector-url"), encoding="utf-8") as fh:
                url = fh.read().strip()
        except FileNotFoundError:
            return None
    return None if url in ("", "off") else loopback(url)


def loopback(url):
    parts = urlsplit(url)
    if (parts.scheme != "http" or parts.hostname not in LOOPBACK or parts.username is not None
            or parts.query or parts.fragment):
        raise ValueError("the vector server must be an http:// address of this machine")
    return parts.hostname, parts.port or 80, parts.path.rstrip("/")


def embed(at, text, timeout):
    """The vector of ``text``, of length 1. http.client: no proxy, no redirect."""
    host, port, path = at
    link = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        link.request("POST", path + "/v1/embeddings", json.dumps({"input": text}),
                     {"Content-Type": "application/json"})
        reply = link.getresponse()
        raw = reply.read(_REPLY_MAX)
        if reply.status != 200:
            raise Refused(f"HTTP {reply.status}")
        vec = [float(x) for x in json.loads(raw)["data"][0]["embedding"]]
    except (OSError, http.client.HTTPException, ValueError, TypeError, LookupError) as exc:
        raise NoAnswer(type(exc).__name__) from None
    finally:
        link.close()
    length = math.sqrt(_sumprod(vec, vec)) if vec else 0.0
    if not length or not math.isfinite(length):
        raise NoAnswer("empty vector")
    return [x / length for x in vec]


def _packed(vec):
    """``(length, bytes, sign bits)`` as stored; a byte per dimension is exact to 0.001."""
    most = max(map(abs, vec))
    small = array.array("b", [round(x * 127 / most) for x in vec])
    return math.sqrt(_sumprod(small, small)), small.tobytes(), _signs(vec)


def _signs(vec):
    bits = "".join(["1" if x > 0 else "0" for x in vec])
    return int(bits, 2).to_bytes((len(bits) + 7) // 8, "big")


def _cosine(vec, length, raw):
    return _sumprod(vec, array.array("b", raw)) / length


def stored(c):
    return c.execute("SELECT 1 FROM sqlite_master WHERE name='signs'").fetchone() is not None


def _tables(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS vectors(id INTEGER PRIMARY KEY, length REAL, vec BLOB);
    CREATE TABLE IF NOT EXISTS signs(id INTEGER PRIMARY KEY, bits BLOB);
    CREATE TRIGGER IF NOT EXISTS vectors_go AFTER DELETE ON chunks BEGIN
        DELETE FROM vectors WHERE id=OLD.id;
        DELETE FROM signs WHERE id=OLD.id;
    END;
    """)


def _keep_one_model(c, at):
    """Vectors of two models cannot be compared: another model starts from nothing."""
    probe = embed(at, DOCUMENT + PROBE, PIECE_TIMEOUT)
    row = c.execute("SELECT v FROM meta WHERE k='vector_probe'").fetchone()
    old = array.array("b", bytes.fromhex(row[0])) if row else []
    if len(old) == len(probe) and _sumprod(probe, old) / math.sqrt(_sumprod(old, old)) >= SAME_MODEL:
        return
    c.execute("DELETE FROM vectors")
    c.execute("DELETE FROM signs")
    c.execute("INSERT OR REPLACE INTO meta VALUES('vector_probe', ?)", (_packed(probe)[1].hex(),))
    c.commit()


def _message_vector(at, body):
    """A text the server finds too long is cut: its start says what it is about."""
    while True:
        try:
            return embed(at, DOCUMENT + body, PIECE_TIMEOUT)
        except Refused:
            if len(body) < 300:
                raise
            body = body[:len(body) // 2]


def index_until(started):
    """When an index run stops embedding: 60% into the time limit of the refresh."""
    try:
        limit = int(os.environ.get("CCC_NUNCHI_GOTGAN_REFRESH_TIMEOUT_SEC") or 1500)
    except ValueError:
        limit = 1500
    return started + limit * 0.6


def index(c, started):
    """Embed messages that have no vector yet, newest first; {} when switched off.

    Every vector is committed by itself, so a run that is cut short loses
    nothing, and no lock is held while the server works.
    """
    try:
        at = server()
    except (ValueError, OSError):
        return {"vectors_state": "bad-setting"}
    if at is None:
        return {}
    _tables(c)
    added, state, until = 0, "ok", index_until(started)
    try:
        _keep_one_model(c, at)
        for rid, digest in c.execute(
                "SELECT id, hash FROM chunks WHERE id NOT IN (SELECT id FROM signs)"
                " ORDER BY id DESC").fetchall():
            if time.monotonic() >= until:
                break
            row = c.execute("SELECT body FROM chunks WHERE id=? AND hash=?", (rid, digest)).fetchone()
            if row is None:
                continue
            length, vec, bits = _packed(_message_vector(at, row[0]))
            # a prune may have removed the message, and its number may be in use again
            still = "FROM chunks WHERE id=? AND hash=?"
            c.execute(f"INSERT OR REPLACE INTO vectors SELECT id, ?, ? {still}", (length, vec, rid, digest))
            c.execute(f"INSERT OR REPLACE INTO signs SELECT id, ? {still}", (bits, rid, digest))
            c.commit()
            added += 1
    except NoAnswer:
        state = "no-answer"
    return {"vectors_added": added, "vectors_pending": missing(c), "vectors_state": state}


def missing(c):
    return c.execute("SELECT COUNT(*) FROM chunks WHERE id NOT IN (SELECT id FROM signs)").fetchone()[0]


def nearest(c, query, limits, most):
    """``{id: 0..1}`` for the ``most`` messages closest in meaning, {} without vectors.

    ``limits`` is gotgan's filter, applied before anything is ranked.
    """
    try:
        at = server()
        if at is None or not stored(c):
            return {}
        asked = embed(at, QUERY + query[:2000], ASK_TIMEOUT)
    except (NoAnswer, ValueError, OSError):
        return {}
    where, args = limits
    bits = int.from_bytes(_signs(asked), "big")
    number = int.from_bytes
    first = heapq.nsmallest(FIRST_PASS, [(_ones(bits ^ number(raw, "big")), rid) for rid, raw in
                                         c.execute(f"SELECT id, bits FROM signs WHERE 1{where}", args)])
    exact = []
    for _apart, rid in first:
        row = c.execute("SELECT length, vec FROM vectors WHERE id=?", (rid,)).fetchone()
        if row and len(row[1]) == len(asked):       # another size: the model was just changed
            exact.append((_cosine(asked, *row), rid))
    exact = heapq.nlargest(most, exact)
    if not exact:
        return {}
    low, span = exact[-1][0], (exact[0][0] - exact[-1][0]) or 1.0
    return {rid: (score - low) / span for score, rid in exact}


def status(c):
    try:
        setting = "on" if server() else "off"
    except (ValueError, OSError):
        setting = "bad-setting"
    have = stored(c)
    return {"setting": setting,
            "stored": c.execute("SELECT COUNT(*) FROM signs").fetchone()[0] if have else 0,
            "missing": missing(c) if have else None}
