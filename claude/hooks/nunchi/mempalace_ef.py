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

usage: <mempalace interpreter> -I mempalace_ef.py --check-enabled   # exit 0 = tuning on
       <mempalace interpreter> -I mempalace_ef.py <mempalace args...>
"""

import json
import os
import sys

KEYS = (
    ("timeout", "ccc_ef_timeout", "CCC_MEMPALACE_EF_TIMEOUT"),
    ("batch", "ccc_ef_batch", "CCC_MEMPALACE_EF_BATCH"),
    ("max_chars", "ccc_ef_max_chars", "CCC_MEMPALACE_EF_MAX_CHARS"),
)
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
    """``{name: int}`` for every configured knob; empty when the node did not opt in."""
    data = _file_settings()
    out = {}
    for name, key, env in KEYS:
        raw = os.environ.get(env, "").strip() or data.get(key)
        if raw not in (None, ""):
            out[name] = _positive_int(env if os.environ.get(env, "").strip() else key, raw)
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


def main(argv):
    try:
        conf = settings()
    except SettingError as exc:
        print(f"mempalace_ef: {exc}", file=sys.stderr)
        return 2
    if argv[:1] == ["--check-enabled"]:
        return 0 if conf else 1
    if conf:
        apply(conf)
    from mempalace.cli import main as mempalace_main

    sys.argv = ["mempalace", *argv]
    return mempalace_main()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
