"""Keep logins, keys and files that hold one out of the chat (#3309).

The bridge attaches the files an answer names (``core/deliverables.py``). An
answer often names a login file only to say where it is, so being named is not
a request to be sent. Right before a file's bytes leave the host —
``core/frontend/outbound_media.read_deliverable`` for Matrix and 「한데」,
``BotDeliveryMixin._send_file_paths`` for Telegram — these checks withhold:

* a place or name that exists to hold a login (:func:`is_secret_path`);
* text with a credential-shaped value, or that is nothing but one opaque
  string: a token saved on its own (:func:`holds_secret`);
* a zip or tar archive with a member of such a name (:func:`holds_secret`).

This is a guard against accidents, not against a determined leak: images,
PDFs, office documents, 7z/rar archives and the text inside archives are not
read. Nothing here logs or returns what matched.
"""

from __future__ import annotations

import io
import lzma
import re
import tarfile
import zipfile
import zlib
from pathlib import Path, PurePath

from telegram_bot.utils.redaction import CREDENTIAL_PATTERNS

# Directories that exist to hold logins: nothing below one is a deliverable.
_SECRET_DIRS = frozenset(
    {
        ".aws", ".azure", ".docker", ".gnupg", ".kube", ".password-store", ".secrets", ".ssh",
        "credentials", "gcloud", "secrets",
    }
)
# ``~/.config/gh`` and per-account siblings (``~/.config/gh-<account>``).
_GH_CONFIG_DIR_RE = re.compile(r"gh(?:-.+)?")
# Data files only: a document *about* credentials (``credential-rotation.md``)
# is a report and is judged by its content. ``auth`` counts only as the last
# word (``auth.json``, ``x-auth.json``), so ``auth-flow-notes.txt`` is not one.
# ``token`` is left out on purpose: here it mostly means model usage, and a
# token file is recognised by its content.
_SECRET_NAME_RE = re.compile(
    r"(?:.*[._-])?(?:o?auth"
    r"|(?:credentials?|creds|secrets?|passwords?|passwd|cookies?|service[._-]account|storage[._-]state)"
    r"(?:[._-].*)?)"
    r"\.(?:json|jsonl|ndjson|ya?ml|xml|txt|csv|tsv|log)"
)
_COMPRESSION_SUFFIX_RE = re.compile(r"\.(?:gz|bz2|xz)$")
# Login and key files that are no deliverable on their own (``.env``, a private
# key) but travel inside an archive of a project or a home directory.
_SECRET_MEMBER_RE = re.compile(
    r"\.env(?:\.(?!example$|sample$|template$|dist$).+)?"
    r"|\.netrc|\.git-credentials|\.pgpass|\.pypirc|credentials|id_(?:rsa|dsa|ecdsa|ed25519)"
    r"|.+\.(?:pem|key|p12|pfx|jks|keystore)"
)

_TEXT_SUFFIXES = frozenset(
    {
        ".txt", ".md", ".markdown", ".rtf", ".tex", ".csv", ".tsv", ".json", ".jsonl", ".ndjson",
        ".xml", ".yaml", ".yml", ".ics", ".log", ".svg", ".html", ".htm",
    }
)
_ARCHIVE_SUFFIXES = frozenset({".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz"})

# Text above this is withheld unread: the scan costs about a second per MB, and
# real text deliverables are far smaller.
MAX_SCAN_BYTES = 8 * 1024 * 1024
# How far into a tar the member names are followed (unpacked position).
MAX_UNPACKED_BYTES = 256 * 1024 * 1024
# ``re`` holds the GIL for a whole search, so a large file is searched in
# windows to keep the event loop running. The overlap is longer than any match
# that matters (a JWT with a large payload).
_WINDOW = 64 * 1024
_OVERLAP = 4 * 1024

# The shared patterns were written for prose and logs, where a key is bare
# (``api_key: …``). JSON quotes the key. The value needs a digit, so
# placeholders ("your-api-key-here") and form labels do not count.
_QUOTED_KEY_RE = re.compile(
    r"(?:token|api[_-]?key|secret(?:[_-]?key)?|private[_-]?key|passw(?:or)?d)"
    r"[\"']\s*:\s*[\"'](?=[^\s\"']{0,512}[0-9])[A-Za-z0-9][^\s\"'<>{}]{15,}[\"']",
    re.IGNORECASE,
)
_PATTERNS = (*CREDENTIAL_PATTERNS, _QUOTED_KEY_RE)
# A whole file that is one opaque string with letters and digits in it.
_LONE_TOKEN_RE = re.compile(
    r"(?=[^0-9]*[0-9])(?=[^A-Za-z]*[A-Za-z])[A-Za-z0-9][A-Za-z0-9._+/=~-]{19,511}"
)


def is_secret_path(path: PurePath) -> bool:
    """True for a place or a file name that exists to hold a login or key."""
    parts = [part.lower() for part in path.parts]
    if not parts:
        return False
    for parent, directory in zip(["", *parts], parts[:-1], strict=False):
        if directory in _SECRET_DIRS:
            return True
        if parent == ".config" and _GH_CONFIG_DIR_RE.fullmatch(directory):
            return True
    name = _COMPRESSION_SUFFIX_RE.sub("", parts[-1])
    return bool(_SECRET_NAME_RE.fullmatch(name) or _SECRET_MEMBER_RE.fullmatch(name))


def holds_secret(path: PurePath, data: bytes) -> bool:
    """True when the content of *path* (*data*) must stay on the host."""
    suffix = path.suffix.lower()
    if suffix in _TEXT_SUFFIXES:
        return _text_holds_secret(data)
    if suffix in _ARCHIVE_SUFFIXES:
        return _archive_holds_secret(suffix, data)
    return False


def is_secret_file(path: Path) -> bool:
    """Both checks for a caller that has not read the file itself."""
    return is_secret_path(path) or holds_secret(path, path.read_bytes())


def _text_holds_secret(data: bytes) -> bool:
    if len(data) > MAX_SCAN_BYTES:
        return True
    text = data.decode("utf-8", "replace")
    if len(text) <= _WINDOW and _LONE_TOKEN_RE.fullmatch(text.strip()):
        return True
    # ``pos``/``endpos`` rather than slices: ``\b`` still sees the character
    # before the window, so "task-…" is never read as an "sk-…" key.
    return any(
        pattern.search(text, max(0, start - _OVERLAP), start + _WINDOW)
        for start in range(0, len(text), _WINDOW)
        for pattern in _PATTERNS
    )


def _archive_holds_secret(suffix: str, data: bytes) -> bool:
    """Judge an archive by its member names; one that cannot be opened has none."""
    try:
        if suffix == ".zip":
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                return any(is_secret_path(PurePath(name)) for name in archive.namelist())
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
            for member in archive:
                if is_secret_path(PurePath(member.name)):
                    return True
                if member.offset_data + member.size > MAX_UNPACKED_BYTES:
                    return True
    except (EOFError, OSError, ValueError, lzma.LZMAError, tarfile.TarError, zipfile.BadZipFile, zlib.error):
        return False
    return False


__all__ = ["MAX_SCAN_BYTES", "MAX_UNPACKED_BYTES", "holds_secret", "is_secret_file", "is_secret_path"]
