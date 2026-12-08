"""Span ledger ↔ OpenTelemetry semantic-convention name contract (#3073).

The ledger adopts OTel attribute names so a later exporter needs no rename.
These tests pin *which* convention versions those names come from: every
OTel-namespaced key the ledger accepts, and every ``gen_ai.operation.name``
value the bridge writes, must appear in the name lists of the versions named
by ``OTEL_GENAI_SEMCONV`` / ``OTEL_CORE_SEMCONV``. The lists live in
``fixtures/otel_semconv_names.json`` (offline — no network in CI).

Anything else must be a ``ccc.*`` extension or one of the ledger's own
envelope keys, so adding a new unprefixed key forces an explicit decision.
"""

from __future__ import annotations

import json
from pathlib import Path

from telegram_bot.core import span_ledger
from telegram_bot.core.tool_spans import OPERATION_EXECUTE_TOOL

FIXTURE = Path(__file__).parent / "fixtures" / "otel_semconv_names.json"

#: Ledger envelope keys — ours, not OTel attributes.
ENVELOPE_KEYS = frozenset({"kind", "status", "start_ts", "duration_ms"})
EXTENSION_PREFIX = "ccc."


def _names() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _otel_keys() -> set[str]:
    return {k for k in span_ledger.ALLOWED_KEYS
            if k not in ENVELOPE_KEYS and not k.startswith(EXTENSION_PREFIX)}


def test_fixture_matches_the_adopted_versions() -> None:
    names = _names()
    assert names["genai"]["source"] == span_ledger.OTEL_GENAI_SEMCONV
    assert names["core"]["source"] == span_ledger.OTEL_CORE_SEMCONV
    for part in ("genai", "core", "retired"):
        assert names[part]["attributes"], part
    assert names["genai"]["operation_names"]


def test_fixture_lists_are_disjoint_where_they_must_be() -> None:
    names = _names()
    current = set(names["genai"]["attributes"]) | set(names["core"]["attributes"])
    assert not current & set(names["retired"]["attributes"])


def test_every_otel_key_is_in_the_pinned_versions() -> None:
    names = _names()
    known = set(names["genai"]["attributes"]) | set(names["core"]["attributes"])
    assert _otel_keys(), "expected some OTel-named keys"
    assert _otel_keys() <= known, sorted(_otel_keys() - known)


def test_no_retired_otel_name_is_accepted() -> None:
    retired = set(_names()["retired"]["attributes"])
    assert not span_ledger.ALLOWED_KEYS & retired


def test_operation_values_are_well_known() -> None:
    ops = set(_names()["genai"]["operation_names"])
    assert span_ledger.OPERATION_INVOKE_AGENT in ops
    assert OPERATION_EXECUTE_TOOL in ops


def test_unprefixed_keys_are_exactly_the_envelope() -> None:
    """A new key is either OTel-named (and pinned above), ``ccc.*``, or a
    deliberate change to this set."""
    unprefixed = {k for k in span_ledger.ALLOWED_KEYS
                  if "." not in k}
    assert unprefixed == ENVELOPE_KEYS


def test_otel_namespaces_are_only_gen_ai_and_error() -> None:
    assert {k.split(".", 1)[0] for k in _otel_keys()} <= {"gen_ai", "error"}
