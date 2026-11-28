"""Pure SDK-stream / text classification helpers for the project chat handler.

Side-effect-free functions extracted from ``core/project_chat.py``: classifying
SDK errors (shutdown-signal / retryable), pulling text deltas out of raw
streaming events, degrading ``AskUserQuestion`` to plain text, and detecting
numbered-option prompts. They depend on no handler state, so they can be unit
tested directly. ``project_chat`` re-imports these names, so existing call sites
and ``from telegram_bot.core.project_chat import _is_shutdown_signal_error``
imports keep working unchanged.
"""

from __future__ import annotations

import re
from typing import Any, Optional

# Error signatures for a claude subprocess that was killed by a service
# restart/shutdown signal rather than failing on its own. When systemd restarts
# ``ccc-telegram-bridge.service`` it delivers SIGTERM to the whole control group,
# so an in-flight claude child dies with exit 143 (=128+SIGTERM) or 137
# (=128+SIGKILL). That is not a real answer failure — the user message should be
# resent after the restart instead of surfacing a scary "❌ Error: ... exit 143".
_SHUTDOWN_SIGNAL_PATTERNS = (
    "exit code -15",
    "exit code -9",
    "exit code 143",
    "exit code 137",
    "exit status 143",
    "exit status 137",
    "exited with code 143",
    "exited with code 137",
    "exited with status 143",
    "exited with status 137",
    "sigterm",
    "sigkill",
    "stopped by signal",
    "terminated by signal",
)

# User-facing notice shown when an in-flight answer is interrupted by a bridge
# restart, in place of the raw subprocess error string.
RESTART_INTERRUPT_NOTICE = (
    "⏳ The bridge restarted while answering, so the last reply was interrupted. "
    "Please resend your message."
)

# Appended when a turn produced answer text but its terminal event never
# arrived and the bounded stall grace released it (#411 C). The buffered text
# above this notice is delivered exactly once; the turn itself is interrupted.
TERMINAL_STALL_NOTICE = (
    "⚠️ The agent stream stopped after producing partial output (no completion "
    "signal arrived). The turn was interrupted automatically — reply to continue, and "
    "re-send your request if anything seems missing."
)

# Opaque notice used when a task is cancelled with no recorded cause (e.g. an
# explicit /stop). Kept as a shared constant so the disconnect path can detect
# "this is the default" and upgrade it to a specific reason when one is known.
TASK_TERMINATED_NOTICE = "🛑 Task has been terminated."

# How recent (seconds) a recorded stream error must be to be treated as the
# cause of a subsequent cancellation/disconnect.
CANCEL_REASON_WINDOW_S = 30.0

_RESET_HINT_RE = re.compile(r"resets?\s+([^\n().]+)", re.IGNORECASE)
_OVERLOAD_STATUS_RE = re.compile(r"(?<!\d)(?:503|529)(?!\d)")

# Ordered once and consumed by both user-facing cancellation notices and the
# retry classifier. Permanent buckets must win when a message also contains a
# transient-looking status code (for example, "authentication failed: 503").
_SDK_ERROR_TEXT_PATTERNS = {
    "usage_limit": ("hit your limit", "usage limit", "rate limit", "rate_limit"),
    "authentication": ("authenticate", "authentication", "invalid api key", " 401"),
    "overloaded": ("overloaded",),
    "network": (
        "timed out",
        "timeout",
        "connection",
        "network",
        "econnreset",
        "getaddrinfo",
        "refused",
        "unreachable",
    ),
}
_SDK_ERROR_BUCKET_ORDER = ("usage_limit", "authentication", "overloaded", "network")
_RETRYABLE_TEXT_BUCKETS = frozenset(("overloaded", "network"))


def _classify_sdk_error_text(error_text: Optional[str]) -> Optional[str]:
    """Return the ordered semantic bucket for a raw SDK error message."""
    if not error_text:
        return None
    low = error_text.lower()
    for bucket in _SDK_ERROR_BUCKET_ORDER:
        if any(pattern in low for pattern in _SDK_ERROR_TEXT_PATTERNS[bucket]):
            return bucket
        if bucket == "overloaded" and _OVERLOAD_STATUS_RE.search(low):
            return bucket
    return None


def _extract_reset_hint(text: Optional[str]) -> Optional[str]:
    """Pull a human reset hint (e.g. ``Jul 13, 10am``) out of a limit message."""
    if not text:
        return None
    m = _RESET_HINT_RE.search(text)
    if not m:
        return None
    return m.group(1).strip().rstrip(",.") or None


def describe_cancel_reason(error_text: Optional[str]) -> Optional[str]:
    """Map a raw SDK/stream error into a concise, user-facing cancellation reason.

    Returns ``None`` when the text is empty or unrecognised, so the caller can
    fall back to the generic terminated notice (e.g. a genuine ``/stop``).
    """
    bucket = _classify_sdk_error_text(error_text)
    if bucket == "usage_limit":
        reset = _extract_reset_hint(error_text)
        if reset:
            return (
                f"🚦 Claude usage limit reached — resets {reset}. "
                "Please retry after it resets."
            )
        return "🚦 Claude usage limit reached. Please retry after it resets."
    if bucket == "authentication":
        return "🔑 Claude authentication failed — the node's credentials need attention."
    if bucket == "overloaded":
        return "⏳ Claude is temporarily overloaded — please resend in a moment."
    if bucket == "network":
        return "🌐 Connection interrupted — please resend your message."
    return None


def _is_shutdown_signal_error(error_msg: str) -> bool:
    """True when ``error_msg`` reflects a claude subprocess killed by a
    service restart/shutdown signal (SIGTERM=143, SIGKILL=137).

    Used to (1) treat the error as retryable and (2) replace the raw error text
    with a friendly "restarted, please resend" notice rather than leaking the
    exit code to the user.
    """
    low = error_msg.lower()
    return any(pattern in low for pattern in _SHUTDOWN_SIGNAL_PATTERNS)


def _is_retryable_sdk_error(error: Exception) -> bool:
    """Check if the SDK error is transient and worth retrying.

    Returns True for network/timeout errors, False for permanent errors like
    configuration issues, permission errors, or code bugs.
    """
    error_type = type(error).__name__
    error_msg = str(error)

    # A subprocess killed by a restart/shutdown signal is always worth retrying.
    if _is_shutdown_signal_error(error_msg):
        return True

    # Permanent errors that should NOT be retried
    NON_RETRYABLE_PATTERNS = [
        "Invalid token",
        "Permission denied",
        "No such file",
        "Configuration error",
        "AttributeError",
        "KeyError",
        "ValueError",
        "TypeError",
    ]

    # Check if it's a permanent error
    if any(pattern in error_msg for pattern in NON_RETRYABLE_PATTERNS):
        return False

    text_bucket = _classify_sdk_error_text(error_msg)
    if text_bucket in {"usage_limit", "authentication"}:
        return False

    # Retry all timeout and connection errors by default
    RETRYABLE_TYPES = [
        "TimeoutError",
        "ConnectionError",
        "ConnectionRefusedError",
        "ConnectionResetError",
        "BrokenPipeError",
        "OSError",
    ]

    if error_type in RETRYABLE_TYPES:
        return True

    return text_bucket in _RETRYABLE_TEXT_BUCKETS


# agent-choices-v2 header (family-messenger#671 §5): options under it are the answer the user owes.
ANSWER_NEEDED_ONE = "**[Answer needed]** choose one"
ANSWER_NEEDED_MANY = "**[Answer needed]** choose any"


def _format_ask_user_question(tool_input: dict) -> tuple[str, list[str]]:
    """Degrade AskUserQuestion to plain text for bot delivery.

    Returns (formatted_text: str, image_paths: list[str]).
    Extracts question text (which may include post content and image file paths
    as plain text) and numbered options so the bot's _extract_options can build
    an inline keyboard. Images are delivered separately via Read tool interception.
    """
    lines: list = []

    for q in tool_input.get("questions") or []:
        if not isinstance(q, dict):
            continue
        question = q.get("question", "")
        if question:
            lines.append(question)

        options = q.get("options") or []

        if options:
            lines.append("")
            # #2665 / family-messenger#671 (agent-choices-v2): the header marks exactly these options as the
            # answer the user owes, so Hande renders them as a card; `choose` keeps v1 apps detecting them and
            # `one` makes the card single-choice.
            lines.append(ANSWER_NEEDED_MANY if q.get("multiSelect") else ANSWER_NEEDED_ONE)
        for i, opt in enumerate(options, 1):
            label = opt.get("label", "")
            desc = opt.get("description", "")
            lines.append(f"{i}. {label}" + (f" - {desc}" if desc else ""))

    return "\n".join(lines), []


def _extract_stream_text_delta(event: Any) -> Optional[str]:
    """Pull the incremental text from a raw Anthropic streaming event.

    Returns the delta text for ``content_block_delta`` events carrying a
    ``text_delta`` (the per-token text increments), else None. Tool-argument
    deltas (``input_json_delta``), block start/stop, and message-level events
    are ignored — only assistant-visible text drives the live draft.
    """
    if not isinstance(event, dict):
        return None
    if event.get("type") != "content_block_delta":
        return None
    delta = event.get("delta")
    if not isinstance(delta, dict) or delta.get("type") != "text_delta":
        return None
    text = delta.get("text")
    return text if isinstance(text, str) and text else None


def _detect_numbered_options(text: str) -> bool:
    """Detect if text contains numbered options format (e.g., "1. Option A").

    Returns True if the text appears to contain a question with numbered choices
    (at least two numbered items).
    """
    # Look for pattern: number followed by period and text, appearing multiple
    # times. Must have at least 2 numbered items to be considered options.
    pattern = r"^\s*\d+\.\s+.+$"
    matches = re.findall(pattern, text, re.MULTILINE)
    return len(matches) >= 2


# #2808: an HTTP 403 whose body is Cloudflare's "Attention Required!" block
# page. Seen on 2026-11-13 on three nodes within 30 minutes; the same
# conversation's next turn succeeded minutes later, so it is a transient edge
# block, not a revoked credential. A plain 403 without the block page is not
# matched and keeps the old non-retryable path.
_EDGE_BLOCK_RE = re.compile(r"\b403\b.*attention required.*cloudflare", re.IGNORECASE | re.DOTALL)


def is_edge_block_message(message: Optional[str]) -> bool:
    """True for a provider error that is Cloudflare's 403 block page (#2808)."""
    return bool(message) and _EDGE_BLOCK_RE.search(message or "") is not None
