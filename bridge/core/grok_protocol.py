"""Bounded Grok Bot gateway validation, qualified against host 79a3c3e (baseline; f7045c4 observed).

This is the existing Bot protocol, not the xAI model API. Acceptance is not
completion. A caller must durably retain the nonce, prompt and pre-send
baseline, and must not resend an uncertain operation under a fresh nonce.
No response/error body is ever included in a ProtocolError.

The Grok host (``sand-host`` behind the loopback gateway) replaces itself
while idle (``idle-auto-update``), several times a week in practice. The
baseline pin therefore only names the build the contract was qualified
against; deployments widen it with ``CCC_GROK_HOST_VERSIONS`` (a list of
additional ids, or ``any`` to rely on the capability contract alone) — see
:func:`qualified_hosts`.
"""
from __future__ import annotations

import re

from dataclasses import dataclass
import hashlib
import json
import math
import uuid
from typing import Any

HOST_VERSION = "79a3c3e"
HOST_ANY = "any"  # CCC_GROK_HOST_VERSIONS value: capability-qualified, no id pin
MAX_WIRE = 1024 * 1024
MAX_PROMPT = 32768
MAX_ENTRIES = 64
MAX_REPLY = 65536


class ProtocolError(ValueError):
    """Categorical, body-free failure; never an instruction to resend."""


def _text(value: Any, limit: int, code: str) -> str:
    if not isinstance(value, str) or not value or "\0" in value:
        raise ProtocolError(code)
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError:
        raise ProtocolError(code) from None
    if size > limit:
        raise ProtocolError(code)
    return value


def identifier(value: Any) -> str:
    text = _text(value, 256, "invalid_identifier")
    if any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise ProtocolError("invalid_identifier")
    return text


def _uuid(value: Any) -> str:
    text = identifier(value)
    try:
        if str(uuid.UUID(text)) != text:
            raise ValueError
    except ValueError:
        raise ProtocolError("invalid_uuid") from None
    return text


def decode_wire(raw: bytes) -> Any:
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_WIRE:
        raise ProtocolError("invalid_wire_size")

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise ProtocolError("duplicate_json_key")
            result[key] = value
        return result

    def bad_constant(_: str) -> None:
        raise ProtocolError("invalid_json")

    def bounded_integer(value: str) -> int:
        if len(value.lstrip("-")) > 20:
            raise ProtocolError("json_number_limit")
        return int(value)

    def finite_float(value: str) -> float:
        number = float(value)
        if not math.isfinite(number):
            raise ProtocolError("json_number_limit")
        return number

    try:
        result = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs,
                            parse_constant=bad_constant, parse_int=bounded_integer,
                            parse_float=finite_float)
    except ProtocolError:
        raise
    except (UnicodeError, ValueError, RecursionError):
        raise ProtocolError("invalid_json") from None
    _check_structure(result)
    return result


def _check_structure(result: Any) -> None:
    pending = [(result, 0)]
    nodes = 0
    while pending:
        value, depth = pending.pop()
        nodes += 1
        if depth > 32 or nodes > 10000:
            raise ProtocolError("json_structure_limit")
        if isinstance(value, dict):
            pending.extend((child, depth + 1) for child in value.values())
        elif isinstance(value, list):
            pending.extend((child, depth + 1) for child in value)


def host_id(value: Any) -> str:
    """A host build id as the gateway reports it: 7-40 lowercase hex characters."""
    text = _text(value, 40, "unqualified_host_version")
    if len(text) < 7 or any(c not in "0123456789abcdef" for c in text):
        raise ProtocolError("unqualified_host_version")
    return text


def qualified_hosts(spec: Any) -> frozenset[str] | None:
    """Parse ``CCC_GROK_HOST_VERSIONS`` into the accepted host id set.

    Unset/blank keeps the baseline pin; ``any`` returns ``None`` (accept every
    well-formed id whose capabilities satisfy the contract); otherwise a
    comma-separated list of ids, always including the baseline.
    """
    if spec is None or not str(spec).strip():
        return frozenset({HOST_VERSION})
    text = str(spec).strip().lower()
    if text == HOST_ANY:
        return None
    ids = {host_id(part.strip()) for part in text.split(",") if part.strip()}
    if not ids:
        raise ProtocolError("invalid_host_version_list")
    return frozenset(ids | {HOST_VERSION})


def check_host(status: Any, qualified: frozenset[str] | None = frozenset({HOST_VERSION})) -> str:
    """Validate a gateway ``status`` and return the host id it reports.

    ``qualified`` is the accepted id set (default: the baseline pin) or
    ``None`` for capability-only qualification. The capability contract is
    checked in every mode.
    """
    if not isinstance(status, dict):
        raise ProtocolError("unqualified_host_version")
    version = host_id(status.get("hostVersion"))
    if qualified is not None and version not in qualified:
        raise ProtocolError("unqualified_host_version")
    caps = status.get("capabilities")
    if (not isinstance(caps, list) or len(caps) > 64
            or any(not isinstance(v, str) or len(v) > 128 for v in caps)
            or not {"orderedReplicasV1", "sendAcceptanceV1"}.issubset(caps)
            or type(status.get("isBusy")) is not bool):
        raise ProtocolError("host_capability_mismatch")
    return version


def check_idle(health: Any, agent_id: str) -> None:
    if (not isinstance(health, dict) or health.get("ok") is not True
            or health.get("isBusy") is not False
            or health.get("activeAgentId") != agent_id
            or ("busyOnlyAwaitingApproval" in health
                and health["busyOnlyAwaitingApproval"] is not False)):
        raise ProtocolError("host_not_idle_for_target")


def prompt_digest(agent_id: str, nonce: str, prompt: str) -> str:
    _uuid(agent_id)
    _uuid(nonce)
    _text(prompt, MAX_PROMPT, "invalid_prompt")
    # Host canonicalSendInput/sendInputDigest: plain-text, no attachments,
    # richText, reply/fork or automation provenance. JS JSON.stringify UTF-8.
    raw = json.dumps([agent_id, prompt, None, None, False, None, [], []],
                     ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _entries(page: Any) -> list[dict[str, Any]]:
    if not isinstance(page, dict) or not isinstance(page.get("entries"), list):
        raise ProtocolError("invalid_transcript_page")
    rows: list[dict[str, Any]] = page["entries"]
    if len(rows) > MAX_ENTRIES or any(not isinstance(e, dict) for e in rows):
        raise ProtocolError("invalid_transcript_page")
    ids = [identifier(e.get("id")) for e in rows]
    if len(set(ids)) != len(ids):
        raise ProtocolError("duplicate_transcript_id")
    return rows


@dataclass(frozen=True)
class Baseline:
    last_id: str | None
    request_ids: tuple[str, ...]


def capture_baseline(page: Any) -> Baseline:
    rows = _entries(page)
    request_ids = tuple(sorted({identifier(e["requestId"]) for e in rows
                                if e.get("requestId") is not None}))
    return Baseline(rows[-1]["id"] if rows else None, request_ids)


@dataclass(frozen=True)
class AcceptedPrompt:
    agent_id: str
    nonce: str
    digest: str
    echo_id: str


def accepted_prompt(value: Any, agent_id: str, nonce: str, prompt: str) -> AcceptedPrompt:
    digest = prompt_digest(agent_id, nonce, prompt)
    if not isinstance(value, dict) or value.get("outcome") != "found":
        raise ProtocolError("acceptance_uncertain")
    record = value.get("record")
    # Host f7045c4 (2026-09-22) stopped echoing the digest in the acceptance
    # record (``inputDigest: ""``) while still enforcing it at send time; the
    # echo entry's content/nonce binding in :func:`bound_reply` remains the
    # local proof. A present-but-different digest is still a mismatch.
    reported = record.get("inputDigest") if isinstance(record, dict) else None
    if (not isinstance(record, dict) or record.get("accountSlot") != "host"
            or record.get("agentId") != agent_id or record.get("clientNonce") != nonce
            or not isinstance(reported, str) or (reported != "" and reported != digest)):
        raise ProtocolError("acceptance_binding_mismatch")
    if record.get("status") != "accepted":
        raise ProtocolError("acceptance_not_accepted")
    return AcceptedPrompt(agent_id, nonce, digest, identifier(record.get("echoEntryId")))


# The Bot prefaces tool-backed answers with a short promissive row ("서울 오늘
# 날씨 잠깐 확인할게.", "내일(수) 일정 확인할게.") and writes the real answer only
# after the lookup — 2026-09-24 09:36 KST, host 84a5db0: the weather row came
# well after the 10 s quiescence window, so the room got the preface alone
# (#1966). A row that ends this way is not a complete answer; settling waits
# longer for it. Korean promissive/near-future endings plus the few English
# equivalents the Bot uses; punctuation, emoji and closing quotes may follow.
_UNFINISHED_PREFACE = re.compile(
    r"(?:[가-힣]*(?:ㄹ게|을게|할게|볼게|줄게|드릴게|께)(?:요)?"
    r"|잠깐(?:만)?|잠시(?:만)?(?:요)?|확인\s*중|찾아\s*보는\s*중|알아\s*보는\s*중"
    r"|(?:let me|i'll|i will)\s+(?:check|look|see|find|take a look)[^.!?]*|one (?:moment|sec(?:ond)?)|checking|looking (?:it )?up)"
    r"[\s.!…~〜)\]\"'”’]*$",
    re.IGNORECASE,
)
UNFINISHED_PREFACE_MAX_CHARS = 60
_SENTENCE_BREAK = re.compile(r"[.!?。！？]\s+\S")


def unfinished_preface(texts: tuple[str, ...] | list[str]) -> bool:
    """True when the newest reply row reads like a promise to answer next.

    Only the last non-empty row is judged, and only when it is one short
    sentence: an answer that closes with an offer ("… 필요하면 더 알려줄게.")
    is complete and must not wait, so a row with a sentence break before its
    tail, or longer than UNFINISHED_PREFACE_MAX_CHARS, is never a preface.
    """
    for text in reversed(list(texts)):
        row = (text or "").strip()
        if not row:
            continue
        if len(row) > UNFINISHED_PREFACE_MAX_CHARS or "\n" in row or _SENTENCE_BREAK.search(row):
            return False
        return bool(_UNFINISHED_PREFACE.search(row))
    return False


@dataclass(frozen=True)
class BoundReply:
    request_id: str
    entry_ids: tuple[str, ...]
    texts: tuple[str, ...]


def _reply_rows(rows: list[dict[str, Any]], request_id: str) -> tuple[list[str], list[str]]:
    """Collect our run's visible text rows after the echo; see :func:`bound_reply`."""
    texts: list[str] = []
    ids: list[str] = []
    for entry in rows:
        if entry.get("kind") == "event":
            # Host-side automation/system events (f7045c4: ``automation-changed``)
            # carry no requestId and are not conversation output.
            continue
        if entry.get("requestId") != request_id:
            if texts:
                # Our run already produced visible output; a later foreign
                # input (the owner talking to the Bot in another client) ends
                # the bound range instead of retiring a completed reply.
                break
            raise ProtocolError("interleaved_run")
        # First slice accepts only visible text send-message records. Tool,
        # approval and unknown records need separately qualified handling.
        message = entry.get("message")
        if entry.get("kind") == "send-message" and entry.get("isStreaming") is True:
            raise ProtocolError("reply_pending")  # still being generated
        if (entry.get("kind") != "send-message" or not isinstance(message, dict)
                or set(message) != {"type", "content"} or message.get("type") != "text"
                or entry.get("author") is not None
                or ("isStreaming" in entry and entry["isStreaming"] is not False)):
            raise ProtocolError("unsupported_reply_record")
        texts.append(_text(message.get("content"), MAX_REPLY, "invalid_reply_text"))
        ids.append(entry["id"])
    return ids, texts


def bound_reply(accepted: AcceptedPrompt, prompt: str, baseline: Baseline,
                page: Any, health: Any) -> BoundReply:
    """Validate a complete, bounded post-baseline range and an idle observation.

    A missing baseline/echo, foreign input, unsupported output or stale run is
    uncertain, not a reply. Never return the latest unbound assistant message.
    This does not certify external tool effects or prevent another app using
    the Bot; interference instead retires this operation.
    """
    check_idle(health, accepted.agent_id)
    if prompt_digest(accepted.agent_id, accepted.nonce, prompt) != accepted.digest:
        raise ProtocolError("prompt_changed")
    rows = _entries(page)
    if baseline.last_id is not None:
        found = [i for i, e in enumerate(rows) if e["id"] == baseline.last_id]
        if not found:
            raise ProtocolError("baseline_window_lost")
        rows = rows[found[0] + 1:]
    elif len(rows) >= MAX_ENTRIES or page.get("nextBeforeSeq") is not None:
        # With no pre-send anchor a full or paginated tail may have silently
        # dropped a concurrent input before our echo. Do not infer completeness.
        raise ProtocolError("unanchored_range_not_complete")
    echo = next((e for e in rows if e["id"] == accepted.echo_id), None)
    if echo is None:
        # Accepted but the echo has not surfaced in the tail yet (host
        # f7045c4 persists asynchronously): pending, not a mismatch.
        raise ProtocolError("reply_pending")
    if (echo.get("kind") != "message" or echo.get("role") != "user"
            or echo.get("clientNonce") != accepted.nonce or echo.get("content") != prompt
            or echo.get("isStreaming") is not False):
        raise ProtocolError("echo_binding_mismatch")
    request_id = identifier(echo.get("requestId"))
    if request_id in baseline.request_ids:
        raise ProtocolError("reused_request_id")
    if not rows or rows[0]["id"] != accepted.echo_id:
        raise ProtocolError("interleaved_input")
    ids, texts = _reply_rows(rows[1:], request_id)
    if not texts:
        # Echo is there but no visible output yet. Host f7045c4 reports
        # ``isBusy: false`` while the Bot is still generating, so the caller
        # keeps polling the tail within the turn deadline.
        raise ProtocolError("reply_pending")
    if sum(len(t.encode("utf-8")) for t in texts) > MAX_REPLY:
        raise ProtocolError("reply_oversize")
    return BoundReply(request_id, tuple(ids), tuple(texts))
