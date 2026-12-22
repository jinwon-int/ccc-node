"""Run the MemPalace CLI with a tuned openai-compat embedding client.

MemPalace 3.12 fixes the openai-compat request at 64 inputs and a 120 s timeout and sends
every input whole. A local llama.cpp embedding server on a CPU or a small GPU cannot answer
a 64-chunk request in 120 s, and it rejects an input longer than its context, so `sweep`,
`mine` and `repair` fail on such a palace. This wrapper changes only the running process —
the installed package is never edited — and then hands over to `mempalace.cli.main`.

Opt-in, per node, through the MemPalace config file (`<config dir>/config.json`, the same
directory MemPalace itself resolves) or the environment (environment wins):

    ccc_ef_timeout    / CCC_MEMPALACE_EF_TIMEOUT    seconds per embedding request
    ccc_ef_batch      / CCC_MEMPALACE_EF_BATCH      inputs per embedding request
    ccc_ef_max_chars  / CCC_MEMPALACE_EF_MAX_CHARS  embed only the first N characters
                                                    (the stored drawer text is never cut)
    ccc_ef_sweep_url  / CCC_MEMPALACE_EF_SWEEP_URL  embedding server for `sweep`/`mine` only
    ccc_ef_refresh_timeout / CCC_MEMPALACE_EF_REFRESH_TIMEOUT
                                                    seconds mempalace-refresh.sh may run
                                                    (1..14400, replaces its 3300 s bound)

The sweep URL lets a node whose own CPU server answers searches but cannot embed a day of
transcripts in time hand the bulk work to a faster server with the same model. Transcripts
are private, so the URL must be loopback (a remote server is reached through a tunnel the
operator opened). Before a sweep the wrapper embeds one fixed sentence on both servers and
switches only when the vectors agree; otherwise the sweep uses `embedding_api_url` as before.

`sweep` is also corrected here, on every node and without any setting (#3273). The stock
sweep skips a message that is older than the newest stored message of its session. Subagent
transcripts carry the parent's session id and are read first, so most of the main
conversation was never stored. This wrapper asks the palace which message ids it holds and
stores exactly the missing ones.

usage: <mempalace interpreter> -I mempalace_ef.py --check-enabled   # exit 0 = tuning on
       <mempalace interpreter> -I mempalace_ef.py --check-sweep     # exit 0 = sweep correction fits
       <mempalace interpreter> -I mempalace_ef.py --refresh-timeout # prints the bound, if set
       <mempalace interpreter> -I mempalace_ef.py <mempalace args...>
"""

import json
import math
import os
import sys
from urllib.parse import urlsplit

KEYS = (
    ("timeout", "ccc_ef_timeout", "CCC_MEMPALACE_EF_TIMEOUT"),
    ("batch", "ccc_ef_batch", "CCC_MEMPALACE_EF_BATCH"),
    ("max_chars", "ccc_ef_max_chars", "CCC_MEMPALACE_EF_MAX_CHARS"),
)
SWEEP_URL = ("sweep_url", "ccc_ef_sweep_url", "CCC_MEMPALACE_EF_SWEEP_URL")
REFRESH_TIMEOUT = (
    "refresh_timeout",
    "ccc_ef_refresh_timeout",
    "CCC_MEMPALACE_EF_REFRESH_TIMEOUT",
)
REFRESH_TIMEOUT_MAX = 14400
BULK_COMMANDS = {"sweep", "mine"}
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
PROBE_TEXT = "ccc-node embedding probe: 같은 모델이면 두 서버의 벡터가 같다."
PROBE_TIMEOUT = 30
PROBE_MIN_COSINE = 0.99
# What the correction replaces or relies on inside mempalace.sweeper.sweep.
SWEEP_NAMES = {"get_collection", "get_palace_cursor", "upsert"}
_STATE = {"max_chars": 0}


class SettingError(ValueError):
    pass


def _positive_int(name, raw):
    if isinstance(raw, bool):
        raise SettingError(f"{name} must be a positive integer")
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise SettingError(f"{name} must be a positive integer") from None
    if value < 1:
        raise SettingError(f"{name} must be a positive integer")
    return value


def _loopback_url(name, raw):
    error = SettingError(f"{name} must be an http(s) loopback URL")
    if not isinstance(raw, str):
        raise error
    try:
        parts = urlsplit(raw.strip())
        host = parts.hostname
        _ = parts.port  # raises ValueError on a malformed port
    except ValueError:
        raise error from None
    if parts.scheme not in {"http", "https"} or host not in LOOPBACK_HOSTS or parts.username:
        raise error
    return raw.strip()


def _file_settings():
    from mempalace import paths

    path = os.path.join(str(paths.config_dir()), "config.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise SettingError(f"cannot read {path}: {type(exc).__name__}") from None
    return data if isinstance(data, dict) else {}


def settings():
    """``{name: value}`` for every configured knob; empty when the node did not opt in."""
    data = _file_settings()
    out = {}
    for name, key, env in (*KEYS, SWEEP_URL, REFRESH_TIMEOUT):
        from_env = os.environ.get(env, "").strip()
        raw = from_env or data.get(key)
        if raw in (None, ""):
            continue
        label = env if from_env else key
        out[name] = _loopback_url(label, raw) if name == "sweep_url" else _positive_int(label, raw)
        if name == "refresh_timeout" and out[name] > REFRESH_TIMEOUT_MAX:
            raise SettingError(f"{label} must be at most {REFRESH_TIMEOUT_MAX}")
    return out


def apply(conf):
    import mempalace.embedding as e

    if "timeout" in conf:
        e._EF_API_TIMEOUT = conf["timeout"]
    if "batch" in conf:
        e._EF_API_BATCH = conf["batch"]
    if "max_chars" in conf:
        _STATE["max_chars"] = conf["max_chars"]
        cls = e.OpenAICompatEmbeddingFunction
        if not getattr(cls, "_ccc_truncating", False):
            original = cls.__call__

            def __call__(self, input):  # noqa: A002 — ChromaDB EF protocol argument name
                limit = _STATE["max_chars"]
                texts = e.as_text_batch(input)
                if limit:
                    texts = [
                        t[:limit] if isinstance(t, str) and len(t) > limit else t for t in texts
                    ]
                return original(self, texts)

            cls.__call__ = __call__
            cls._ccc_truncating = True


def _probe_vector(url, model, key):
    import mempalace.embedding as e

    vector = [float(x) for x in e.OpenAICompatEmbeddingFunction(url, model, key)([PROBE_TEXT])[0]]
    norm = math.sqrt(sum(x * x for x in vector))
    if not vector or not math.isfinite(norm) or norm == 0:
        raise ValueError("unusable probe vector")
    return [x / norm for x in vector]


def use_sweep_url(url):
    """Point this process at ``url`` when it serves the palace's vector space."""
    import mempalace.embedding as e
    from mempalace.config import MempalaceConfig

    cfg = MempalaceConfig()
    base, model, key = cfg.embedding_api_url, cfg.embedding_api_model, cfg.embedding_api_key
    if cfg.embedding_model != "openai-compat" or not base or not model:
        print("mempalace_ef: sweep URL ignored: not an openai-compat palace", file=sys.stderr)
        return False
    saved, e._EF_API_TIMEOUT = e._EF_API_TIMEOUT, PROBE_TIMEOUT
    try:
        home, sweep = _probe_vector(base, model, key), _probe_vector(url, model, key)
        if len(home) != len(sweep):
            raise ValueError("vector sizes differ")
        cosine = sum(a * b for a, b in zip(home, sweep))
        if cosine < PROBE_MIN_COSINE:
            raise ValueError(f"probe cosine {cosine:.4f} < {PROBE_MIN_COSINE}")
    except Exception as exc:  # any doubt keeps the palace's own server
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        print(
            f"mempalace_ef: sweep URL not used ({reason}); using the palace server", file=sys.stderr
        )
        return False
    finally:
        e._EF_API_TIMEOUT = saved
    os.environ["MEMPALACE_EMBEDDING_API_URL"] = url
    print(f"mempalace_ef: sweep URL in use (probe cosine {cosine:.4f})", file=sys.stderr)
    return True


class _MissingOnly:
    """The sweep's collection, except that an upsert writes only ids the palace lacks."""

    def __init__(self, collection):
        self._collection = collection
        self._checked = ((), frozenset())

    def __getattr__(self, name):
        return getattr(self._collection, name)

    def _held(self, ids):
        return frozenset(self._collection.get(ids=list(ids), include=[]).get("ids") or ())

    def get(self, **kwargs):
        result = self._collection.get(**kwargs)
        if kwargs.get("ids") is not None:
            # The sweep asks for a batch's ids right before it upserts that batch.
            self._checked = (tuple(kwargs["ids"]), frozenset(result.get("ids") or ()))
        return result

    def upsert(self, *, ids, documents, metadatas):
        asked, held = self._checked
        if asked != tuple(ids):  # that lookup failed: ask again rather than embed everything
            held = self._held(ids)
        rows = [row for row in zip(ids, documents, metadatas) if row[0] not in held]
        if rows:
            new_ids, new_documents, new_metadatas = (list(column) for column in zip(*rows))
            self._collection.upsert(ids=new_ids, documents=new_documents, metadatas=new_metadatas)


def _code_names(code):
    names = set(code.co_names)
    for const in code.co_consts:
        if isinstance(const, type(code)):
            names |= _code_names(const)
    return names


def sweep_fits():
    """True when this MemPalace's sweep still has the parts the correction replaces."""
    try:
        import mempalace.sweeper as sweeper

        return SWEEP_NAMES <= _code_names(sweeper.sweep.__code__) and all(
            callable(getattr(sweeper, name, None)) for name in SWEEP_NAMES - {"upsert"}
        )
    except (ImportError, AttributeError):
        return False


def store_missing():
    """Make this process's `sweep` store every message the palace does not hold (#3273)."""
    if not sweep_fits():
        print(
            "mempalace_ef: unknown sweeper layout; stock sweep, messages may be skipped (#3273)",
            file=sys.stderr,
        )
        return False
    import mempalace.sweeper as sweeper

    open_collection = sweeper.get_collection
    sweeper.get_palace_cursor = lambda *args, **kwargs: None  # no message is skipped by time
    sweeper.get_collection = lambda *args, **kwargs: _MissingOnly(open_collection(*args, **kwargs))
    return True


def main(argv):
    try:
        conf = settings()
    except SettingError as exc:
        print(f"mempalace_ef: {exc}", file=sys.stderr)
        return 2
    if argv[:1] == ["--check-enabled"]:
        return 0 if conf else 1
    if argv[:1] == ["--check-sweep"]:
        return 0 if sweep_fits() else 1
    if argv[:1] == ["--refresh-timeout"]:
        if "refresh_timeout" in conf:
            print(conf["refresh_timeout"])
        return 0
    if conf:
        apply(conf)
    if "sweep_url" in conf and argv and argv[0] in BULK_COMMANDS:
        use_sweep_url(conf["sweep_url"])
    if argv[:1] == ["sweep"] and store_missing():
        # The first corrected run stores a month of skipped messages; stay out of the way.
        os.nice(10)
    from mempalace.cli import main as mempalace_main

    sys.argv = ["mempalace", *argv]
    return mempalace_main()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
