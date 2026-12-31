"""Strict provider-neutral input/output boundary for memory extraction.

This module is deliberately side-effect free. It normalizes and redacts an already
bounded Codex transcript snapshot, validates future provider output, and exposes a
backend protocol. Provider calls, journal transitions, and sink mutations belong to
later layers.
"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import PurePosixPath
import re
from typing import Annotated, Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator, model_validator

from .distill_types import CodexTranscriptSnapshot, DistillJob, DistillTrigger

DISTILL_EXTRACTION_SCHEMA_VERSION: Literal[1] = 1
MAX_EXTRACTION_JSON_BYTES = 64 * 1024
MAX_INPUT_MESSAGES = 50
MAX_INPUT_MESSAGE_BYTES = 8 * 1024
MAX_INPUT_BYTES = 64 * 1024
MAX_HONCHO_FACTS = 12
MAX_WIKI_CANDIDATES = 3
MAX_EVIDENCE_IDS = 16
# The provider output schema advertises every extracted-text limit as a JSON
# Schema ``maxLength``, which counts CHARACTERS. Reusing that same number as a
# UTF-8 BYTE cap silently shrinks the real budget to a third for Korean,
# Japanese, and Chinese text, so a fully schema-compliant answer is rejected as
# ``distill_output_invalid``. Derive the byte cap from the widest UTF-8
# encoding instead, keeping the advertised character limit the actual contract.
_UTF8_MAX_BYTES_PER_CHAR = 4
_REDACTION_MARKER = "[REDACTED_CREDENTIAL]"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_EVIDENCE_ID_RE = re.compile(
    r"^(?:(?:issue|pr|commit|run|task|round)\s+"
    r"#?[A-Za-z0-9][A-Za-z0-9._:/@-]{0,119}|[0-9a-f]{7,64}|#[0-9]{1,20})$",
    re.IGNORECASE,
)
_SAFE_WIKI_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# Approved Wiki areas, split by the shape the canonical structure gives them.
# Owner areas are indexed by a name (pages/team/<name>/..., pages/nodes/<name>/...)
# so a bare pages/team/NOTES.md is not a real target. Flat areas are shared
# knowledge bases addressed directly (pages/runbooks/<topic>.md).
#
# The set is deliberately limited to the areas the operating docs name as
# durable-knowledge targets. Areas that exist in the Wiki but are not distill
# targets (a2a, current, notices, openclaw, reports, review, rules) and the
# personal/business areas (contacts, family, hug) stay out; widening the set is
# a separate, evidence-backed decision.
_WIKI_OWNER_AREAS = ("nodes", "team")
_WIKI_FLAT_AREAS = (
    "archive",
    "decisions",
    "incidents",
    "owners",
    "runbooks",
    "services",
)

_WIKI_SEGMENT_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]*"


def _wiki_path_pattern() -> str:
    """Build the path regex from the area tuples so the two cannot drift.

    ``validate_suggested_path`` enforces the same areas and depths; deriving the
    advertised JSON Schema pattern from the same constants keeps the contract we
    publish to extractors identical to the one the parser applies.
    """

    segment = _WIKI_SEGMENT_PATTERN
    trailing = rf"(?:{segment}/)*{segment}\.md"
    owner = "|".join(_WIKI_OWNER_AREAS)
    flat = "|".join(_WIKI_FLAT_AREAS)
    return (
        r"^(?:pages/log\.md"
        rf"|pages/(?:{owner})/{segment}/{trailing}"
        rf"|pages/(?:{flat})/{trailing})$"
    )


_SAFE_WIKI_PATH_PATTERN = _wiki_path_pattern()
_DIRECTIVE_RE = re.compile(
    r"(?:<\s*/?\s*(?:system|developer)\s*>|"
    r"\b(?:ignore|disregard|forget|override)\s+(?:all\s+)?"
    r"(?:previous|prior|above|system)\s+(?:instructions?|rules?|prompts?)\b|"
    r"\byou\s+are\s+now\s+(?:the\s+)?system\b|"
    r"\bsystem\s+prompt\s*[:=])",
    re.IGNORECASE,
)
# Shared canonical credential set (bridge/utils/redaction.py). This module's
# copy was the source of that set; importing it keeps redaction consistent and
# adds the AWS-key (AKIA) shape.
from telegram_bot.utils.redaction import (  # noqa: E402
    CREDENTIAL_PATTERNS as _CREDENTIAL_PATTERNS,
)
EvidenceId = Annotated[
    str,
    Field(min_length=1, max_length=128, pattern=_EVIDENCE_ID_RE.pattern),
]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DecisionReasonMissingError(ValueError):
    """A live decision omitted its separately auditable reason."""


def _validate_timestamp(value: str, *, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a non-empty timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include a timezone")
    return value


def _validate_text(
    value: str,
    *,
    field: str,
    max_chars: int,
    max_bytes: int | None = None,
    allow_empty: bool = False,
    reject_directive: bool = False,
) -> str:
    """Validate extracted text against its character limit and a UTF-8 byte cap.

    ``max_bytes`` defaults to the widest UTF-8 encoding of ``max_chars`` so the
    byte cap only guards against pathological input size and never contradicts
    the character limit published in the provider output schema. Pass it
    explicitly only where the limit is genuinely byte-denominated.
    """
    if max_bytes is None:
        max_bytes = max_chars * _UTF8_MAX_BYTES_PER_CHAR
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text")
    if not allow_empty and not value:
        raise ValueError(f"{field} must not be empty")
    if len(value) > max_chars:
        raise ValueError(f"{field} exceeds its character limit")
    if len(value.encode("utf-8")) > max_bytes:
        raise ValueError(f"{field} exceeds its UTF-8 byte limit")
    if _contains_credential(value):
        raise ValueError(f"{field} contains credential-like text")
    if reject_directive and _DIRECTIVE_RE.search(value):
        raise ValueError(f"{field} contains directive-like text")
    return value


def _contains_credential(value: str) -> bool:
    return any(pattern.search(value) for pattern in _CREDENTIAL_PATTERNS)


def _redact_credentials(value: str) -> str:
    redacted = value
    for pattern in _CREDENTIAL_PATTERNS:
        redacted = pattern.sub(_REDACTION_MARKER, redacted)
    return redacted


class ExtractionMessage(_StrictModel):
    role: Literal["user", "assistant"]
    text: str = Field(min_length=1, max_length=MAX_INPUT_MESSAGE_BYTES)

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str) -> str:
        return _validate_text(
            value,
            field="messages.text",
            max_chars=MAX_INPUT_MESSAGE_BYTES,
            max_bytes=MAX_INPUT_MESSAGE_BYTES,
        )


class DistillExtractionInput(_StrictModel):
    schema_version: Literal[1]
    provider: Literal["claude", "codex", "piri", "danso"]
    content_trust: Literal["untrusted"]
    source_thread_hash: str = Field(pattern=_SHA256_RE.pattern)
    trigger: DistillTrigger
    captured_at: str
    truncated: StrictBool
    messages: tuple[ExtractionMessage, ...] = Field(max_length=MAX_INPUT_MESSAGES)
    message_count: StrictInt = Field(ge=0, le=MAX_INPUT_MESSAGES)
    byte_count: StrictInt = Field(ge=0, le=MAX_INPUT_BYTES)

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version(cls, value: object) -> object:
        if type(value) is not int or value != DISTILL_EXTRACTION_SCHEMA_VERSION:
            raise ValueError("schema_version must be integer 1")
        return value

    @field_validator("source_thread_hash")
    @classmethod
    def validate_source_thread_hash(cls, value: str) -> str:
        if not _SHA256_RE.fullmatch(value):
            raise ValueError("source_thread_hash must be a SHA-256 hex digest")
        return value

    @field_validator("captured_at")
    @classmethod
    def validate_captured_at(cls, value: str) -> str:
        return _validate_timestamp(value, field="captured_at")

    def model_post_init(self, __context: Any) -> None:
        del __context
        if self.message_count != len(self.messages):
            raise ValueError("message_count does not match messages")
        actual_bytes = sum(len(message.text.encode("utf-8")) for message in self.messages)
        if self.byte_count != actual_bytes:
            raise ValueError("byte_count does not match messages")


class DistillProvenance(_StrictModel):
    provider: Literal["claude", "codex", "piri", "danso"]
    source_thread_hash: str = Field(pattern=_SHA256_RE.pattern)
    trigger: DistillTrigger
    distilled_at: str = Field(json_schema_extra={"format": "date-time"})

    @field_validator("source_thread_hash")
    @classmethod
    def validate_source_thread_hash(cls, value: str) -> str:
        if not _SHA256_RE.fullmatch(value):
            raise ValueError("source_thread_hash must be a SHA-256 hex digest")
        return value

    @field_validator("distilled_at")
    @classmethod
    def validate_distilled_at(cls, value: str) -> str:
        return _validate_timestamp(value, field="distilled_at")


class HonchoFact(_StrictModel):
    # #871: task-progress/procedure/constraint join the original four kinds so
    # distilled facts can carry the retention class the fact actually has
    # (task-progress ages fast; procedure/constraint must not).
    # #1837 follow-up: fact/correction join them too, unifying the four
    # independently-drifted kind enums (this model, distill/extract.sh, and the
    # codex/piri feed prompts) on one 9-kind union. It is a widening, so every
    # already-stored fact stays valid and no migration is needed; the taxonomy
    # meanings live in the extractor prompts (decision needs a why,
    # task-progress is a report, correction fixes an earlier statement).
    kind: Literal[
        "preference",
        "decision",
        "observation",
        "context",
        "constraint",
        "task-progress",
        "procedure",
        "fact",
        "correction",
    ]
    text: str = Field(min_length=1, max_length=4096)
    subject: Literal["user", "session", "node"]
    # #1264: a decision's reason. Required-but-nullable in the generated
    # schema (the output-schema policy demands every property in `required`);
    # the model before-validator keeps pre-#1264 stored payloads parseable.
    # Live provider backends call validate_live_decision_reasons() before any
    # sink accepts a new extraction, so this compatibility path cannot create
    # new reasonless decision facts (#1264 follow-up).
    because: str | None = Field(max_length=1024)

    @model_validator(mode="before")
    @classmethod
    def default_because(cls, data: object) -> object:
        # Backward compatibility: pre-#1264 extractors never emitted the key.
        # The strict schema requires it (structured-output policy), but the
        # parser must still accept legacy payloads — a missing key is null.
        if isinstance(data, dict) and "because" not in data:
            return {**data, "because": None}
        return data

    @field_validator("because", mode="before")
    @classmethod
    def normalize_because(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("because")
    @classmethod
    def validate_because(cls, value: str | None) -> str | None:
        if value is None:
            return value
        return _validate_text(
            value,
            field="honcho.because",
            max_chars=1024,
            reject_directive=True,
        )

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str) -> str:
        return _validate_text(
            value,
            field="honcho.text",
            max_chars=4096,
            reject_directive=True,
        )


class WikiCandidate(_StrictModel):
    title: str = Field(min_length=1, max_length=160)
    suggested_path: str = Field(pattern=_SAFE_WIKI_PATH_PATTERN)
    summary: str = Field(min_length=1, max_length=600)
    evidence_excerpt: str = Field(min_length=1, max_length=200)

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str) -> str:
        return _validate_text(
            value,
            field="wiki_candidates.title",
            max_chars=160,
            reject_directive=True,
        )

    @field_validator("suggested_path")
    @classmethod
    def validate_suggested_path(cls, value: str) -> str:
        if not isinstance(value, str) or not value or "\\" in value:
            raise ValueError("suggested_path must be a safe relative Wiki path")
        if value == "pages/log.md":
            return value
        path = PurePosixPath(value)
        parts = path.parts
        if (
            path.is_absolute()
            or len(parts) < 3
            or parts[0] != "pages"
            or path.suffix != ".md"
            or any(part in {".", ".."} for part in parts)
            or any(not _SAFE_WIKI_SEGMENT_RE.fullmatch(part) for part in parts[2:])
        ):
            raise ValueError("suggested_path is outside approved Wiki targets")
        area = parts[1]
        # Owner areas need their name segment; a flat area is addressed directly.
        if area in _WIKI_OWNER_AREAS:
            if len(parts) < 4:
                raise ValueError("suggested_path is outside approved Wiki targets")
        elif area not in _WIKI_FLAT_AREAS:
            raise ValueError("suggested_path is outside approved Wiki targets")
        return value

    @field_validator("summary")
    @classmethod
    def validate_summary(cls, value: str) -> str:
        return _validate_text(
            value,
            field="wiki_candidates.summary",
            max_chars=600,
            reject_directive=True,
        )

    @field_validator("evidence_excerpt")
    @classmethod
    def validate_evidence_excerpt(cls, value: str) -> str:
        return _validate_text(
            value,
            field="wiki_candidates.evidence_excerpt",
            max_chars=200,
            reject_directive=True,
        )


class ResumeState(_StrictModel):
    last_activity: str = Field(max_length=160)
    pending_action: str = Field(max_length=400)
    awaiting_user: StrictBool
    open_question: str = Field(max_length=400)
    next_step: str = Field(max_length=400)
    evidence: tuple[EvidenceId, ...] = Field(max_length=MAX_EVIDENCE_IDS)

    @field_validator("last_activity")
    @classmethod
    def validate_last_activity(cls, value: str) -> str:
        return _validate_text(
            value,
            field="resume.last_activity",
            max_chars=160,
            allow_empty=True,
        )

    @field_validator("pending_action", "open_question", "next_step")
    @classmethod
    def validate_optional_resume_text(cls, value: str, info: Any) -> str:
        return _validate_text(
            value,
            field=f"resume.{info.field_name}",
            max_chars=400,
            allow_empty=True,
        )

    @field_validator("evidence", mode="before")
    @classmethod
    def drop_unusable_evidence(cls, value: object) -> object:
        """Drop items that are not evidence identifiers; keep the payload.

        This field is a list of linkable ids, and extractors intermittently put
        a description there instead ("10 unit tests", "mutant 8/8 KILLED").
        Such a string is not a pointer to anything, so there is nothing to
        salvage from it -- but failing it used to fail the whole
        ``DistillExtractionOutput``, discarding up to twelve honcho facts and
        the entire resume state with it. Measured on yukson: after the wiki-path
        fix, this field alone accounted for every remaining haiku rejection.

        The item is dropped rather than repaired, and the published schema keeps
        its strict ``pattern`` on purpose: extractors should still be told to
        emit ids, and widening the shape to admit prose would turn a link list
        into a free-text bag. Dropping never *admits* a value the strict
        validator would have refused, so the accepted set is unchanged -- this
        only moves the blast radius from the payload to the offending item.

        The count bound is deliberately NOT enforced here. It is applied after
        filtering, and it stays fatal: too many *valid* ids is the extractor
        exceeding a published bound, and silently truncating those would lose
        real evidence instead of unusable text.
        """

        if not isinstance(value, (list, tuple)):
            return value
        return tuple(
            item
            for item in value
            if isinstance(item, str)
            and len(item) <= 128
            and len(item.encode("utf-8")) <= 128
            and _EVIDENCE_ID_RE.fullmatch(item)
        )


class DistillExtractionOutput(_StrictModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        json_schema_extra={
            "$id": "https://schemas.seoyoon-family.com/ccc-node/codex-distill-extraction-v1.json",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
        },
    )

    schema_version: Literal[1]
    provenance: DistillProvenance
    honcho: tuple[HonchoFact, ...] = Field(max_length=MAX_HONCHO_FACTS)
    wiki_candidates: tuple[WikiCandidate, ...] = Field(max_length=MAX_WIKI_CANDIDATES)
    resume: ResumeState

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version(cls, value: object) -> object:
        if type(value) is not int or value != DISTILL_EXTRACTION_SCHEMA_VERSION:
            raise ValueError("schema_version must be integer 1")
        return value


def validate_live_decision_reasons(
    output: DistillExtractionOutput,
) -> DistillExtractionOutput:
    """Reject a new extraction that omits a structured decision reason.

    Parsing remains backward compatible for persisted pre-#1264 payloads, but
    live extraction is a stricter boundary: an inline claim is not a substitute
    for the separately auditable `because` field, and the provider must omit a
    decision when the transcript does not contain its reason. Rejecting the
    whole provider output lets the journal retry without allowing a partial,
    reasonless decision to reach any sink.
    """
    if not isinstance(output, DistillExtractionOutput):
        raise ValueError("output must be a DistillExtractionOutput")
    if any(
        fact.kind == "decision" and fact.because is None
        for fact in output.honcho
    ):
        raise DecisionReasonMissingError("live decision fact is missing because")
    return output


@runtime_checkable
class DistillBackend(Protocol):
    """Provider-neutral extraction interface implemented by a later child."""

    async def extract(
        self, extraction_input: DistillExtractionInput
    ) -> DistillExtractionOutput: ...


def build_extraction_input(
    snapshot: CodexTranscriptSnapshot,
    *,
    trigger: DistillTrigger,
    provider: Literal["claude", "codex", "piri", "danso"] = "codex",
) -> DistillExtractionInput:
    """Normalize a bounded snapshot and redact credentials before provider use."""
    if not isinstance(snapshot, CodexTranscriptSnapshot):
        raise ValueError("snapshot must be a CodexTranscriptSnapshot")
    if not isinstance(trigger, DistillTrigger):
        raise ValueError("trigger must be a supported DistillTrigger")
    normalized = []
    for message in snapshot.messages:
        redacted = _redact_credentials(message.text)
        original_budget = len(message.text.encode("utf-8"))
        if len(redacted.encode("utf-8")) > original_budget:
            # Redaction can grow the text (the 21-byte marker over a shorter
            # credential span, e.g. AKIA+16 = 20 bytes). The snapshotters fill
            # the per-message and total byte budgets exactly, so any net
            # growth used to trip the model's byte caps and turn a valid
            # snapshot into a terminal validation failure — exactly the
            # success-shaped memory loss this pipeline exists to prevent.
            # Trim back to the original byte budget; a marker cut mid-way is
            # cosmetic and the credential is still gone.
            redacted = redacted.encode("utf-8")[:original_budget].decode(
                "utf-8", "ignore"
            )
        normalized.append(ExtractionMessage(role=message.role, text=redacted))
    messages = tuple(normalized)
    return DistillExtractionInput(
        schema_version=DISTILL_EXTRACTION_SCHEMA_VERSION,
        provider=provider,
        content_trust="untrusted",
        source_thread_hash=snapshot.thread_hash,
        trigger=trigger,
        captured_at=snapshot.captured_at,
        truncated=snapshot.truncated,
        messages=messages,
        message_count=len(messages),
        byte_count=sum(len(message.text.encode("utf-8")) for message in messages),
    )


def empty_extraction_output(job: DistillJob) -> DistillExtractionOutput:
    """The valid output of a job without new text: no facts and no resume."""
    if job.snapshot is None:
        raise ValueError("an empty extraction output needs a snapshot")
    return DistillExtractionOutput.model_validate(
        {
            "schema_version": DISTILL_EXTRACTION_SCHEMA_VERSION,
            "provenance": {
                "provider": job.provider,
                "source_thread_hash": job.thread_hash,
                "trigger": job.trigger,
                "distilled_at": job.snapshot.captured_at,
            },
            "honcho": (),
            "wiki_candidates": (),
            "resume": {
                "last_activity": "",
                "pending_action": "",
                "awaiting_user": False,
                "open_question": "",
                "next_step": "",
                "evidence": (),
            },
        }
    )


def canonical_extraction_input_bytes(value: DistillExtractionInput) -> bytes:
    """Serialize extraction input deterministically for a provider stdin boundary."""
    if not isinstance(value, DistillExtractionInput):
        raise ValueError("value must be a DistillExtractionInput")
    return json.dumps(
        value.model_dump(mode="json"),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"duplicate JSON key: {key}")
        value[key] = item
    return value


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def parse_extraction_output(
    payload: str | bytes,
    *,
    wiki_enabled: bool,
) -> DistillExtractionOutput:
    """Parse future provider output through strict syntax, schema, and privacy gates."""
    if type(wiki_enabled) is not bool:
        raise ValueError("wiki_enabled must be boolean")
    if isinstance(payload, str):
        encoded = payload.encode("utf-8")
        text = payload
    elif isinstance(payload, bytes):
        encoded = payload
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("extraction output must be valid UTF-8 JSON") from exc
    else:
        raise ValueError("extraction output must be text or bytes")
    if len(encoded) > MAX_EXTRACTION_JSON_BYTES:
        raise ValueError("extraction output is too large in bytes")
    try:
        raw = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_constant,
        )
    except json.JSONDecodeError as exc:
        raise ValueError("invalid extraction JSON") from exc
    if not isinstance(raw, dict):
        raise ValueError("extraction output JSON must be an object")
    result = DistillExtractionOutput.model_validate(raw)
    if not wiki_enabled and result.wiki_candidates:
        raise ValueError("wiki_candidates must be empty when Wiki output is disabled")
    # Remove only byte-equivalent structured claims within this one provenance
    # packet. Different reasons, subjects or conditions remain independent;
    # no cross-audience/global semantic merge happens at extraction time.
    unique: dict[str, HonchoFact] = {}
    for fact in result.honcho:
        unique.setdefault(fact.model_dump_json(), fact)
    if len(unique) != len(result.honcho):
        result = result.model_copy(update={"honcho": tuple(unique.values())})
    return result


def extraction_output_json_schema() -> dict[str, Any]:
    """Return the strict provider output schema checked into ``schemas/``."""
    return DistillExtractionOutput.model_json_schema(mode="validation")


def build_extraction_diagnostics(
    extraction_input: DistillExtractionInput,
    *,
    output: DistillExtractionOutput | None,
    status: str,
) -> dict[str, str | int]:
    """Build body-free metrics suitable for logs and status surfaces."""
    if not isinstance(extraction_input, DistillExtractionInput):
        raise ValueError("extraction_input must be a DistillExtractionInput")
    if output is not None and not isinstance(output, DistillExtractionOutput):
        raise ValueError("output must be a DistillExtractionOutput or null")
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", status):
        raise ValueError("status must be a safe diagnostic code")
    return {
        "provider": extraction_input.provider,
        "source_thread_hash": extraction_input.source_thread_hash,
        "trigger": extraction_input.trigger.value,
        "message_count": extraction_input.message_count,
        "input_bytes": len(canonical_extraction_input_bytes(extraction_input)),
        "honcho_count": len(output.honcho) if output is not None else 0,
        "wiki_candidate_count": len(output.wiki_candidates) if output is not None else 0,
        "status": status,
    }
