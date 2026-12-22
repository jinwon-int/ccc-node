"""Re-read one outbound deliverable for a room frontend (#2001; moved in #3138 PR 3).

Both room frontends send the files an answer names (``core/deliverables.py``):
Matrix encrypts and uploads them (:mod:`telegram_bot.core.matrix.outbound_media`),
「한데」 copies them into the bot's spool (:mod:`telegram_bot.core.hande.outbound`).
Before either, the chosen file is read once more with the checks repeated
(:func:`read_deliverable`). That read and its body-free error moved here
unchanged from ``core/matrix/outbound_media.py``, which re-exports them.

Nothing here logs file names or file bytes.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from telegram_bot.core.credential_files import holds_secret, is_secret_path

# The ``reason`` of a login or secret file, and what the room is told (#3309).
SECRET_FILE = "secret"
FILE_WITHHELD = "🔒 로그인·비밀 파일로 보이거나 확인할 수 없어 첨부하지 않았습니다: {name}"


class OutboundMediaError(RuntimeError):
    """A body-free, non-retryable reason a file could not be sent."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def read_deliverable(path: Path, *, max_bytes: int, root: Path | None = None) -> bytes:
    """Read a regular file once, bounded, re-checking what was queued.

    The path was resolved and scope-checked when the file was queued; the row
    may wait (a muted room keeps it), so the check is repeated here: the path
    must still resolve to itself (no symlink swapped in), stay inside
    ``root``, and the final component is opened with ``O_NOFOLLOW``. A login
    or secret file is refused (:data:`SECRET_FILE`), by name before it is
    opened and by content before it is returned.
    """
    from telegram_bot.core.paths import is_within_project_root

    try:
        if path.resolve() != path:
            raise OutboundMediaError("path-changed")
        if root is not None and not is_within_project_root(path, root):
            raise OutboundMediaError("outside-root")
        if is_secret_path(path):
            raise OutboundMediaError(SECRET_FILE)
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    except OutboundMediaError:
        raise
    except FileNotFoundError:
        raise OutboundMediaError("missing") from None
    except OSError:
        raise OutboundMediaError("unreadable") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise OutboundMediaError("missing")
        if info.st_size > max_bytes:
            raise OutboundMediaError("too-large")
        chunks = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(descriptor, min(remaining, 1 << 20))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except OutboundMediaError:
        raise
    except OSError:
        raise OutboundMediaError("unreadable") from None
    finally:
        os.close(descriptor)
    data = b"".join(chunks)
    if len(data) > max_bytes:
        raise OutboundMediaError("too-large")
    if holds_secret(path, data):
        raise OutboundMediaError(SECRET_FILE)
    return data


__all__ = ["FILE_WITHHELD", "SECRET_FILE", "OutboundMediaError", "read_deliverable"]
