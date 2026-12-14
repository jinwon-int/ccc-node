"""Channel-neutral inbound attachment staging helpers (#1795; moved in #3138 PR 3).

Both room frontends stage an inbound attachment as a private local file whose
path goes into the prompt (the Telegram contract, ``core/media.py``): Matrix
after downloading and decrypting it (:mod:`telegram_bot.core.matrix.media`),
「한데」 after taking over the bot's plaintext spool file
(:mod:`telegram_bot.core.hande.attachments`). The parts they share live here,
moved unchanged from ``core/matrix/media.py``, which re-exports them:

* the staging directory name and the stale-file age (``matrix-media`` stays the
  on-disk name, #3138 keeps stored file names);
* :class:`AttachmentError`, the body-free failure with a short reason code;
* :func:`size_limit`, the byte limit from the Telegram settings;
* :func:`staged_name`, the bridge-generated file name, and :func:`remove`.

Nothing here logs file names, URLs or keys.
"""

from __future__ import annotations

from pathlib import Path
import secrets
from typing import Any, Mapping

from telegram_bot.core import media as core_media

STALE_MEDIA_SECONDS = 3600
MEDIA_DIRNAME = "matrix-media"

# Images need a real image suffix: agent runtimes pick their image reader by
# extension, and the document MIME table has no image entries.
IMAGE_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
}


class AttachmentError(RuntimeError):
    """A body-free reason an attachment could not be staged."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def size_limit(attachment: Mapping[str, Any], settings: Any) -> int:
    """Byte limit for this attachment, reusing the Telegram settings.

    Images use ``CCC_TELEGRAM_MAX_IMAGE_BYTES`` when the image context guard is
    on; everything else (and unguarded images) uses ``CCC_MAX_DOCUMENT_SIZE_MB``
    (decimal megabytes, as on Telegram).
    """
    document = int(getattr(settings, "max_document_size_mb", 10)) * 1_000_000
    if attachment.get("kind") == "image" and getattr(settings, "image_context_guard", False):
        return int(getattr(settings, "telegram_max_image_bytes", 5 * 1024 * 1024))
    return document


def staged_name(attachment: Mapping[str, Any]) -> str:
    """A bridge-generated ``document_<hex>.<ext>`` name (the Telegram cleanup pattern)."""
    mimetype = str(attachment.get("mimetype") or "").strip().lower()
    if attachment.get("kind") == "image" and mimetype in IMAGE_EXTENSIONS:
        return f"document_{secrets.token_hex(16)}{IMAGE_EXTENSIONS[mimetype]}"
    return core_media.build_document_file_name(attachment.get("name") or None, mimetype or None)


def remove(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except FileNotFoundError:
        pass


__all__ = [
    "IMAGE_EXTENSIONS",
    "MEDIA_DIRNAME",
    "STALE_MEDIA_SECONDS",
    "AttachmentError",
    "remove",
    "size_limit",
    "staged_name",
]
