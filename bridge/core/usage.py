"""Provider-neutral, bounded usage snapshots for the Telegram bridge."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

from telegram_bot.utils.redaction import contains_credential

MAX_WINDOWS = 16
MAX_MODELS = 16
MAX_DAILY_BUCKETS = 14
MAX_SNAPSHOT_BYTES = 16 * 1024
SNAPSHOT_TTL_SECONDS = 15 * 60
MAX_TELEGRAM_USAGE_LENGTH = 3500
MAX_TOKEN_COUNT = 10**12
KST = timezone(timedelta(hours=9), name="KST")
HIDDEN_CODEX_RATE_LIMIT_MARKERS = ("gpt-5.3-codex-spark",)
# Documented claude-agent-sdk RateLimitStatus literals; anything else is dropped.
RATE_LIMIT_STATUSES = frozenset({"allowed", "allowed_warning", "rejected"})
# Per-window rate-limit maps passed through RateLimitInfo.raw (see
# parse_claude_rate_limit_event): container keys we probe, the strict window
# key shape we accept, and the cap on windows taken from one raw payload.
RAW_WINDOW_CONTAINER_KEYS = ("windows", "rateLimitWindows", "unifiedRateLimits")
RAW_WINDOW_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*$")
MAX_RAW_WINDOW_KEY_LENGTH = 64
MAX_RAW_WINDOWS = 8


@dataclass(frozen=True, slots=True)
class UsageWindow:
    label: str
    # ``None`` marks a count-only local-estimate window (used when a service
    # publishes no quota/percent data at all, e.g. Kimi Code).
    used_percent: float | None
    duration_minutes: int | None = None
    resets_at: float | None = None
    used_count: int | None = None
    count_unit: str | None = None
    count_limit: int | None = None


@dataclass(frozen=True, slots=True)
class DailyUsage:
    date: str
    tokens: int


@dataclass(frozen=True, slots=True)
class ModelUsage:
    """Per-model token/cost totals from one SDK ``model_usage`` mapping."""

    model: str
    input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None


@dataclass(frozen=True, slots=True)
class UsageSnapshot:
    provider: str
    plan_type: str | None = None
    service: str | None = None
    windows: tuple[UsageWindow, ...] = ()
    context_used: int | None = None
    context_window: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    lifetime_tokens: int | None = None
    daily_usage: tuple[DailyUsage, ...] = ()
    total_cost_usd: float | None = None
    models: tuple[ModelUsage, ...] = ()
    overage_status: str | None = None
    overage_resets_at: float | None = None
    observed_at: float | None = None


def _number(value: object, *, maximum: float = 10**18) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0 or number > maximum:
        return None
    return number


def _integer(value: object, *, maximum: int = MAX_TOKEN_COUNT) -> int | None:
    number = _number(value, maximum=maximum)
    return int(number) if number is not None else None


def _percent(value: object) -> float | None:
    return _number(value, maximum=100)


def _text(value: object, *, maximum: int = 80) -> str | None:
    if not isinstance(value, str):
        return None
    clean = " ".join(value.split())[:maximum]
    return clean or None


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


_KNOWN_CLAUDE_SERVICES: tuple[tuple[str, str], ...] = (
    ("kimi.com", "Kimi Code"),
    ("z.ai", "Z.AI"),
)

_HOST_CHARS_RE = re.compile(r"[a-z0-9._:-]+")
_IPV4_RE = re.compile(r"(?:\d{1,3}\.){3}\d{1,3}")
_TLD_RE = re.compile(r"[a-z]{2,63}|xn--[a-z0-9-]{1,59}")


def _looks_like_host(host: str) -> bool:
    """Whether a parsed host is safe to put in a log line.

    ``urlsplit`` reports whatever sat where a host belongs, so a misconfigured
    ``ANTHROPIC_BASE_URL`` holding a bare token parses as a perfectly good
    "hostname". Three gates, cheapest first:

    * DNS shape — charset, total length, and per-label 63 bytes.
    * The repo's credential detector, given the host **as parsed**: its patterns
      are case-sensitive (``eyJ`` for a JWT, ``AKIA`` for AWS), so casefolding
      first would quietly disarm it. It does not cover every shape — a JWT slips
      through ``contains_credential`` today — so it is a gate, not the gate.
    * A real public suffix. This is what actually stops token-shaped values: a
      dotted token like ``eyJhbGciOi....abcdef012345`` is charset-legal and
      label-legal, but its rightmost label carries digits and no TLD does.
      IPv4/IPv6 literals and ``localhost`` are allowed explicitly instead.
    """
    if not host or contains_credential(host):
        return False
    folded = host.casefold()
    if len(folded) > 253 or not _HOST_CHARS_RE.fullmatch(folded):
        return False
    if any(len(label) > 63 for label in folded.split(".")):
        return False
    if ":" in folded or folded == "localhost" or _IPV4_RE.fullmatch(folded):
        return True
    labels = folded.split(".")
    return len(labels) >= 2 and bool(_TLD_RE.fullmatch(labels[-1]))


def detect_claude_service(base_url: object = None) -> str | None:
    """Return a display name for a known third-party Claude-compatible service.

    Reads ``ANTHROPIC_BASE_URL`` when *base_url* is omitted. Returns ``None``
    for the Anthropic default or unknown hosts so rendering stays unchanged.
    Only the URL host is inspected; credentials are never touched.
    """
    raw = base_url if base_url is not None else os.environ.get("ANTHROPIC_BASE_URL")
    text = _text(raw, maximum=200)
    if not text:
        return None
    candidate = text if "://" in text else f"https://{text}"
    try:
        host = urlsplit(candidate).netloc.casefold()
    except ValueError:
        return None
    if not host:
        return None
    for marker, name in _KNOWN_CLAUDE_SERVICES:
        if host == marker or host.endswith(f".{marker}"):
            return name
    return None


def claude_endpoint_host(base_url: object = None) -> str:
    """Host of the configured Claude-compatible endpoint, for diagnostics.

    ``detect_claude_service`` answers "which known vendor is this" and returns
    ``None`` for anything unrecognized — precisely the case a stall report most
    needs to name. This answers "which host did we actually talk to".

    Host only, via ``hostname`` rather than ``netloc``: a base URL may carry
    ``user:pass@`` userinfo and ``netloc`` would keep it, so nothing this
    returns can hold a credential.
    """
    raw = base_url if base_url is not None else os.environ.get("ANTHROPIC_BASE_URL")
    text = _text(raw, maximum=200)
    if not text:
        return "anthropic-default"
    candidate = text if "://" in text else f"https://{text}"
    try:
        host = urlsplit(candidate).hostname or ""
    except ValueError:
        return "unparsable"
    # A malformed value must not become a log line verbatim — the same reason
    # the raw URL is never logged.
    return host.casefold() if _looks_like_host(host) else "unparsable"


def _env_int(name: str, *, maximum: int = 10**9) -> int | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    text = raw.strip()
    if not text.isdigit():
        return None
    value = int(text)
    return value if 0 <= value <= maximum else None


def local_claude_environment_snapshot() -> UsageSnapshot:
    """Base snapshot built from local (non-secret) provider environment config.

    Third-party Claude-compatible services (e.g. Kimi Code) emit no
    rate-limit events, so plan/context would otherwise render "unavailable".
    Only model/effort/context-size identifiers are read — never credentials.
    Unknown/Anthropic-default environments return an empty snapshot so
    existing behavior is byte-identical.
    """
    service = detect_claude_service()
    if service is None:
        return UsageSnapshot(provider="claude")
    parts = [service]
    model = _text(os.environ.get("ANTHROPIC_MODEL"), maximum=80)
    if model:
        parts.append(model)
    effort = _text(os.environ.get("CLAUDE_CODE_EFFORT_LEVEL"), maximum=20)
    if effort:
        parts.append(f"effort {effort}")
    return UsageSnapshot(
        provider="claude",
        service=service,
        plan_type=" · ".join(parts),
        context_window=_env_int("CLAUDE_CODE_MAX_CONTEXT_TOKENS"),
    )


_SERVICE_WINDOW_SPECS: dict[str, tuple[tuple[str, str, str, str], ...]] = {
    # service -> ((label, limit env var, usage source, count unit), ...).
    # Kimi publishes no per-tier limits over its API, so limits come from
    # operator-configured env (read from the Kimi Code Console once). The
    # 5-hour window degrades to count-only without a limit; the weekly
    # window is percent-only and is skipped entirely without one (its 7-day
    # totals are already shown in the meter section).
    "Kimi Code": (
        ("Kimi 5-hour", "CCC_USAGE_KIMI_5H_REQUEST_LIMIT", "rolling", "req"),
        ("Kimi weekly", "CCC_USAGE_KIMI_WEEKLY_TOKEN_LIMIT", "weekly", "tok"),
    ),
    # Z.AI (GLM Coding Plan) publishes no per-tier limits over its API, so
    # limits come from operator-configured env (read from the Z.AI billing
    # console once). Mirrors the Kimi Code shape: a 5-hour request window that
    # degrades to count-only without a limit, and a weekly token window that is
    # percent-only and skipped without one.
    "Z.AI": (
        ("Z.AI 5-hour", "CCC_USAGE_ZAI_5H_REQUEST_LIMIT", "rolling", "req"),
        ("Z.AI weekly", "CCC_USAGE_ZAI_WEEKLY_TOKEN_LIMIT", "weekly", "tok"),
    ),
}


def detect_piri_service(value: object = None) -> str | None:
    """Return the backing service for the Piri lane, or ``None`` if unset.

    The Claude lane infers its service from the ``ANTHROPIC_BASE_URL`` host,
    but Piri talks to its provider directly and exposes no such URL to the
    bridge: the backend is pinned by the per-node launcher's ``--model``
    argument, which the bridge never sees. So the operator names it via
    ``CCC_USAGE_PIRI_SERVICE``, deliberately co-located with the
    ``CCC_USAGE_*_LIMIT`` values it selects — the two are edited together and
    assert the same fact, which keeps them from drifting apart.

    Only a name already known to ``_SERVICE_WINDOW_SPECS`` is accepted, and
    matching is case-insensitive. Unset, unknown, or malformed values return
    ``None`` so Piri rendering stays byte-identical to before this feature.
    """
    raw = value if value is not None else os.environ.get("CCC_USAGE_PIRI_SERVICE")
    text = _text(raw, maximum=40)
    if not text:
        return None
    folded = text.casefold()
    for service in _SERVICE_WINDOW_SPECS:
        if service.casefold() == folded:
            return service
    return None


def local_piri_environment_snapshot() -> UsageSnapshot:
    """Base snapshot naming the Piri lane's backing service, when configured.

    Piri reports no token or quota telemetry, so without this the operator's
    ``CCC_USAGE_KIMI_*``/``CCC_USAGE_ZAI_*`` limits are silently dead on Piri
    nodes: the window synthesis in ``synthesize_service_windows`` is keyed by
    service, and the Piri snapshot never carried one. Naming the service lets
    the existing local-estimate windows render. Returns an empty Piri snapshot
    when unconfigured, preserving current behavior exactly.
    """
    service = detect_piri_service()
    if service is None:
        return UsageSnapshot(provider="piri")
    return UsageSnapshot(provider="piri", service=service, plan_type=service)


def detect_danso_service(value: object = None) -> str | None:
    """Return the backing service for the Danso lane, or ``None`` if unset.

    Mirrors :func:`detect_piri_service`: the operator names the backing
    service via ``CCC_USAGE_DANSO_SERVICE`` (e.g. ``Z.AI``) so the existing
    5-hour/weekly quota windows render for the Danso lane. Unset, unknown,
    or malformed values return ``None`` so rendering stays byte-identical.
    """
    raw = value if value is not None else os.environ.get("CCC_USAGE_DANSO_SERVICE")
    text = _text(raw, maximum=40)
    if not text:
        return None
    folded = text.casefold()
    for service in _SERVICE_WINDOW_SPECS:
        if service.casefold() == folded:
            return service
    return None


def synthesize_service_windows(
    service: str | None,
    rolling: Mapping[str, int] | None,
    weekly: Mapping[str, int] | None = None,
) -> tuple[UsageWindow, ...]:
    """Build count-only local-estimate windows for services without quota APIs.

    *rolling* is the meter's trailing-5h aggregate and *weekly* its trailing
    7-day aggregate (``{"requests": int, "tokens": int}``). Real rate-limit
    data always wins: callers must only synthesize when no observed windows
    exist. When the operator configured a window's limit via env (e.g. from
    the Kimi Code Console), the window carries it so the renderer can show
    used/limit and the used/left percentages.
    """
    if service is None:
        return ()
    windows: list[UsageWindow] = []
    for label, limit_env, source_key, unit in _SERVICE_WINDOW_SPECS.get(service, ()):
        source = rolling if source_key == "rolling" else weekly
        if not source:
            continue
        limit = _env_int(limit_env, maximum=10**7 if unit == "req" else 10**12)
        if source_key == "weekly" and limit is None:
            continue
        field = "requests" if unit == "req" else "tokens"
        used = source.get(field)
        if isinstance(used, bool) or not isinstance(used, int) or used < 0:
            continue
        windows.append(
            UsageWindow(
                label=label,
                used_percent=None,
                used_count=used,
                count_unit=unit,
                count_limit=limit,
            )
        )
    return tuple(windows)


def _window(label: str, value: object) -> UsageWindow | None:
    data = _mapping(value)
    used = _percent(data.get("usedPercent", data.get("used_percentage")))
    if used is None:
        return None
    return UsageWindow(
        label=_text(label) or "limit",
        used_percent=used,
        duration_minutes=_integer(
            data.get("windowDurationMins", data.get("window_minutes")), maximum=525_600
        ),
        resets_at=_number(data.get("resetsAt", data.get("resets_at")), maximum=10**11),
    )


def parse_codex_rate_limits(value: object) -> UsageSnapshot:
    """Parse the documented account/rateLimits/read response defensively."""

    root = _mapping(value)
    snapshots: list[tuple[str, Mapping[str, Any]]] = []
    current = _mapping(root.get("rateLimits"))
    by_id = _mapping(root.get("rateLimitsByLimitId"))
    for raw_id, raw in sorted(by_id.items(), key=lambda item: str(item[0]))[:MAX_WINDOWS]:
        limit_id = str(raw_id)
        if isinstance(raw, Mapping):
            snapshots.append((limit_id, raw))
    if not snapshots and current:
        snapshots.append(("default", current))

    plan_type: str | None = _text(current.get("planType"))
    windows: list[UsageWindow] = []
    seen: set[tuple[str, float | None, int | None, float | None]] = set()
    for fallback, snapshot in snapshots:
        plan_type = plan_type or _text(snapshot.get("planType"))
        limit_name = _text(snapshot.get("limitName")) or _text(snapshot.get("limitId")) or fallback
        for kind in ("primary", "secondary"):
            parsed = _window(f"{limit_name} {kind}", snapshot.get(kind))
            if parsed is None:
                continue
            signature = (
                parsed.label,
                parsed.used_percent,
                parsed.duration_minutes,
                parsed.resets_at,
            )
            if signature in seen:
                continue
            seen.add(signature)
            windows.append(parsed)
            if len(windows) >= MAX_WINDOWS:
                break
        if len(windows) >= MAX_WINDOWS:
            break
    return UsageSnapshot(
        provider="codex",
        plan_type=plan_type,
        windows=tuple(windows),
        observed_at=time.time(),
    )


def parse_codex_account_usage(value: object) -> UsageSnapshot:
    root = _mapping(value)
    summary = _mapping(root.get("summary"))
    buckets: list[DailyUsage] = []
    raw_buckets = root.get("dailyUsageBuckets")
    if isinstance(raw_buckets, Sequence) and not isinstance(raw_buckets, (str, bytes)):
        for raw in raw_buckets[:MAX_DAILY_BUCKETS]:
            data = _mapping(raw)
            date = _text(data.get("startDate"), maximum=32)
            tokens = _integer(data.get("tokens"))
            if date is not None and tokens is not None:
                buckets.append(DailyUsage(date, tokens))
    buckets.sort(key=lambda bucket: bucket.date, reverse=True)
    return UsageSnapshot(
        provider="codex",
        lifetime_tokens=_integer(summary.get("lifetimeTokens")),
        daily_usage=tuple(buckets[:MAX_DAILY_BUCKETS]),
    )


def parse_codex_thread_usage(value: object) -> UsageSnapshot:
    root = _mapping(value)
    token_usage = _mapping(root.get("tokenUsage", root))
    last = _mapping(token_usage.get("last"))
    total = _mapping(token_usage.get("total"))
    return UsageSnapshot(
        provider="codex",
        context_used=_integer(last.get("totalTokens")),
        context_window=_integer(token_usage.get("modelContextWindow")),
        input_tokens=_integer(total.get("inputTokens")),
        output_tokens=_integer(total.get("outputTokens")),
        total_tokens=_integer(total.get("totalTokens")),
        observed_at=time.time(),
    )


def _raw_rate_limit_window(key: object, value: object) -> UsageWindow | None:
    """Validate one strictly window-shaped ``raw`` entry, or drop it.

    Accepted shape (allowlist; anything else returns ``None``): a lowercase
    snake_case key (``^[a-z][a-z0-9_]*$``, bounded length) mapping to a dict
    that carries a numeric ``utilization`` in [0, 1] **and** a numeric
    ``resets_at``/``resetsAt`` epoch timestamp. Booleans, out-of-range or
    non-finite numbers, and non-dict values are all rejected by the shared
    ``_number`` bounds.
    """

    if (
        not isinstance(key, str)
        or len(key) > MAX_RAW_WINDOW_KEY_LENGTH
        or RAW_WINDOW_KEY_RE.fullmatch(key) is None
        or not isinstance(value, Mapping)
    ):
        return None
    utilization = _number(value.get("utilization"), maximum=1)
    resets_at = _number(value.get("resets_at", value.get("resetsAt")), maximum=10**11)
    if utilization is None or resets_at is None:
        return None
    return UsageWindow(
        label=key.replace("_", " "),
        used_percent=min(100.0, utilization * 100),
        resets_at=resets_at,
    )


def _raw_rate_limit_windows(
    raw: object, *, taken_labels: frozenset[str]
) -> tuple[UsageWindow, ...]:
    """Extract additional per-window buckets from ``RateLimitInfo.raw``.

    The CLI's internal unified rate-limit state carries a full per-window map
    (window name -> {utilization, resets_at}) sourced from the
    ``anthropic-ratelimit-unified-*`` headers, and ``RateLimitInfo.raw``
    passes the whole event dict through. Probe the known container keys
    first, then top-level window-shaped entries; every candidate must pass
    the strict ``_raw_rate_limit_window`` allowlist. Windows whose label is
    in ``taken_labels`` (the explicitly-modeled primary window) are skipped —
    primary wins on conflict. At most ``MAX_RAW_WINDOWS`` are returned, in
    sorted-label order, deterministically.
    """

    root = _mapping(raw)
    if not root:
        return ()
    candidates: list[tuple[str, object]] = []
    for container_key in RAW_WINDOW_CONTAINER_KEYS:
        container = root.get(container_key)
        if isinstance(container, Mapping):
            candidates.extend(
                sorted(container.items(), key=lambda item: str(item[0]))
            )
    candidates.extend(
        item
        for item in sorted(root.items(), key=lambda item: str(item[0]))
        if item[0] not in RAW_WINDOW_CONTAINER_KEYS
    )
    accepted: dict[str, UsageWindow] = {}
    for key, value in candidates:
        if len(accepted) >= MAX_RAW_WINDOWS:
            break
        window = _raw_rate_limit_window(key, value)
        if window is None or window.label in taken_labels or window.label in accepted:
            continue
        accepted[window.label] = window
    return tuple(accepted[label] for label in sorted(accepted))


def parse_claude_rate_limit_event(message: object, *, observed_at: float | None = None) -> UsageSnapshot:
    """Parse a Claude Agent SDK ``RateLimitEvent`` from the live message stream.

    The CLI emits this natively (message type ``rate_limit_event``) whenever a
    rate-limit window's status transitions (``allowed`` -> ``allowed_warning``
    -> ``rejected``); no extra flag is required to receive it. This is the only
    source of Claude subscription rate-limit data in headless/SDK-driven
    sessions: the statusLine hook (``load_claude_status_snapshot``'s source)
    only fires from the interactive terminal status bar, which never renders
    here. Each event carries at most one window (``five_hour``/``seven_day``/
    etc.); callers accumulate across events via ``merge_usage``. Distinct
    window types keep distinct labels, so the label-keyed union in
    ``merge_usage`` retains every concurrent bucket (five-hour, weekly, and
    per-model-class weekly windows) instead of last-write-wins.

    Newer CLIs additionally pass their whole internal per-window map through
    ``RateLimitInfo.raw`` (the ``RateLimitEvent`` dataclass itself carries no
    raw payload field — only ``rate_limit_info``/``uuid``/``session_id`` — so
    ``info.raw`` is the sole passthrough source). When strictly window-shaped
    entries are present there (see ``_raw_rate_limit_windows``), each becomes
    an additional bucket so model-class windows (``seven_day_opus`` etc.)
    surface as soon as the data exists, without waiting for the CLI to emit a
    dedicated event of that type. The explicitly-modeled primary window always
    wins on a label conflict, and behavior is unchanged when ``raw`` holds no
    such map.

    ``overage_status``/``overage_resets_at`` (pay-as-you-go state) are also
    captured when present; the status is allowlisted to the documented
    ``RateLimitStatus`` literals so arbitrary strings never render.
    """

    info = getattr(message, "rate_limit_info", None)
    label = _text(getattr(info, "rate_limit_type", None))
    utilization = _number(getattr(info, "utilization", None), maximum=1)
    windows: tuple[UsageWindow, ...] = ()
    if label and utilization is not None:
        windows = (
            UsageWindow(
                label=label.replace("_", " "),
                used_percent=min(100.0, utilization * 100),
                resets_at=_number(getattr(info, "resets_at", None), maximum=10**11),
            ),
        )
    windows += _raw_rate_limit_windows(
        getattr(info, "raw", None),
        taken_labels=frozenset(window.label for window in windows),
    )
    windows = windows[:MAX_WINDOWS]
    overage_status = _text(getattr(info, "overage_status", None))
    if overage_status not in RATE_LIMIT_STATUSES:
        overage_status = None
    overage_resets_at = (
        _number(getattr(info, "overage_resets_at", None), maximum=10**11)
        if overage_status is not None
        else None
    )
    return UsageSnapshot(
        provider="claude",
        windows=windows,
        overage_status=overage_status.replace("_", " ") if overage_status else None,
        overage_resets_at=overage_resets_at,
        observed_at=time.time() if observed_at is None else observed_at,
    )


def _model_usage_entries(model_usage: Mapping[str, Any]) -> tuple[ModelUsage, ...]:
    """Build bounded per-model entries from the SDK ``model_usage`` mapping.

    Only models carrying at least one numeric token count or a cost are kept,
    so identifier-only entries (e.g. a bare ``contextWindow`` mapping) are
    never surfaced. Both the camelCase names the CLI emits and their
    snake_case variants are accepted, matching the fallback sums above.
    """

    entries: list[ModelUsage] = []
    for raw_name, raw in list(model_usage.items())[:MAX_MODELS]:
        name = _text(str(raw_name))
        if name is None:
            continue
        model = _mapping(raw)
        input_tokens = _integer(model.get("inputTokens", model.get("input_tokens"))) or 0
        cache_creation = (
            _integer(
                model.get("cacheCreationInputTokens", model.get("cache_creation_input_tokens"))
            )
            or 0
        )
        cache_read = (
            _integer(model.get("cacheReadInputTokens", model.get("cache_read_input_tokens"))) or 0
        )
        output_tokens = _integer(model.get("outputTokens", model.get("output_tokens"))) or 0
        cost_usd = _number(model.get("costUSD", model.get("cost_usd")), maximum=10**9)
        if not any((input_tokens, cache_creation, cache_read, output_tokens)) and cost_usd is None:
            continue
        entries.append(
            ModelUsage(
                model=name,
                input_tokens=input_tokens,
                cache_creation_input_tokens=cache_creation,
                cache_read_input_tokens=cache_read,
                output_tokens=output_tokens,
                cost_usd=cost_usd,
            )
        )
    return tuple(entries)


def delta_from_snapshots(previous: UsageSnapshot | None, current: UsageSnapshot) -> UsageSnapshot:
    """Per-turn delta between two session-cumulative usage snapshots.

    The SDK's ``ResultMessage`` usage/cost totals are *running totals* for the
    conversation, zeroed when a ``ConversationResetMessage`` arrives (the
    SDK's own docstring: "If you accumulate those totals across a long-lived
    session, snapshot them when this message arrives"). Appending those
    cumulative snapshots directly re-counts every earlier turn in the window
    (measured on dungae 2026-08-21: a 24-row ledger read ~17x the true spend).

    Subtracting the previous cached snapshot converts the stream into true
    per-turn deltas. A reset surfaces either as a *new session key* (no
    previous — the fresh conversation's full first total IS the delta) or as
    ``current < previous`` (totals zeroed under a kept session id) — both
    resolve to "take current as-is". Per-model fields subtract the matching
    model only; a model seen for the first time contributes its full totals.
    """
    if previous is None:
        return current
    cur_total = current.total_cost_usd
    prev_total = previous.total_cost_usd
    if cur_total is None or prev_total is None or cur_total < prev_total:
        return current
    prev_models = {entry.model: entry for entry in previous.models}
    delta_models = []
    for entry in current.models:
        prior = prev_models.get(entry.model)
        if prior is None:
            delta_models.append(entry)
            continue
        cost: float | None
        if entry.cost_usd is None or prior.cost_usd is None:
            cost = entry.cost_usd
        else:
            cost = max(0.0, entry.cost_usd - prior.cost_usd)
        delta_models.append(
            ModelUsage(
                model=entry.model,
                input_tokens=max(0, entry.input_tokens - prior.input_tokens),
                cache_creation_input_tokens=max(
                    0, entry.cache_creation_input_tokens - prior.cache_creation_input_tokens
                ),
                cache_read_input_tokens=max(
                    0, entry.cache_read_input_tokens - prior.cache_read_input_tokens
                ),
                output_tokens=max(0, entry.output_tokens - prior.output_tokens),
                cost_usd=cost,
            )
        )

    def _delta_field(cur: int | None, prev: int | None) -> int | None:
        if cur is None or prev is None:
            return cur
        return max(0, cur - prev)

    return replace(
        current,
        input_tokens=_delta_field(current.input_tokens, previous.input_tokens),
        output_tokens=_delta_field(current.output_tokens, previous.output_tokens),
        total_tokens=_delta_field(current.total_tokens, previous.total_tokens),
        total_cost_usd=round(cur_total - prev_total, 6),
        models=tuple(delta_models),
    )


def parse_claude_totals(total_cost_usd: object, model_usage: object) -> UsageSnapshot:
    """Running totals only (cost + per-model rows), as the CLI saves them in a
    transcript. No context or top-level token fields and no ``observed_at``, so
    the snapshot can serve as a delta baseline but never as a /usage reading."""

    return UsageSnapshot(
        provider="claude",
        total_cost_usd=_number(total_cost_usd, maximum=10**9),
        models=_model_usage_entries(_mapping(model_usage)),
    )


def parse_claude_result(message: object, *, observed_at: float | None = None) -> UsageSnapshot:
    usage = _mapping(getattr(message, "usage", None))
    model_usage = _mapping(getattr(message, "model_usage", None))
    input_tokens = _integer(usage.get("input_tokens"))
    cache_creation = _integer(usage.get("cache_creation_input_tokens"))
    cache_read = _integer(usage.get("cache_read_input_tokens"))
    output_tokens = _integer(usage.get("output_tokens"))
    model_input = model_cache_creation = model_cache_read = model_output = 0
    saw_model_tokens = False
    for raw in list(model_usage.values())[:16]:
        model = _mapping(raw)
        values = (
            _integer(model.get("inputTokens", model.get("input_tokens"))) or 0,
            _integer(
                model.get("cacheCreationInputTokens", model.get("cache_creation_input_tokens"))
            )
            or 0,
            _integer(model.get("cacheReadInputTokens", model.get("cache_read_input_tokens"))) or 0,
            _integer(model.get("outputTokens", model.get("output_tokens"))) or 0,
        )
        if any(values):
            saw_model_tokens = True
        model_input += values[0]
        model_cache_creation += values[1]
        model_cache_read += values[2]
        model_output += values[3]
    if input_tokens is None and saw_model_tokens:
        input_tokens = model_input if model_input <= MAX_TOKEN_COUNT else None
    if cache_creation is None and saw_model_tokens:
        cache_creation = model_cache_creation if model_cache_creation <= MAX_TOKEN_COUNT else None
    if cache_read is None and saw_model_tokens:
        cache_read = model_cache_read if model_cache_read <= MAX_TOKEN_COUNT else None
    if output_tokens is None and saw_model_tokens:
        output_tokens = model_output if model_output <= MAX_TOKEN_COUNT else None
    context_used = None
    if input_tokens is not None:
        total_input = input_tokens + (cache_creation or 0) + (cache_read or 0)
        context_used = total_input if total_input <= MAX_TOKEN_COUNT else None

    # The SDK's model_usage values are version-dependent mappings. Only accept
    # the documented numeric context-window field when present; never render
    # arbitrary keys or account identifiers. Model ids are surfaced only via
    # the per-model section, and only when they carry numeric token/cost data
    # (see _model_usage_entries).
    context_window = None
    for raw in list(model_usage.values())[:16]:
        model = _mapping(raw)
        context_window = _integer(
            model.get("contextWindow", model.get("context_window")), maximum=10**9
        )
        if context_window is not None:
            break
    total_tokens = None
    if context_used is not None or output_tokens is not None:
        combined = (context_used or 0) + (output_tokens or 0)
        total_tokens = combined if combined <= MAX_TOKEN_COUNT else None
    return UsageSnapshot(
        provider="claude",
        context_used=context_used,
        context_window=context_window,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        total_cost_usd=_number(getattr(message, "total_cost_usd", None), maximum=10**9),
        models=_model_usage_entries(model_usage),
        observed_at=time.time() if observed_at is None else observed_at,
    )


def _merge_models(
    older: tuple[ModelUsage, ...], newer: tuple[ModelUsage, ...]
) -> tuple[ModelUsage, ...]:
    """Sum per-model totals across snapshots, keeping first-seen order."""

    merged: dict[str, ModelUsage] = {entry.model: entry for entry in older}
    for entry in newer:
        existing = merged.get(entry.model)
        if existing is None:
            merged[entry.model] = entry
            continue
        cost_usd = None
        if existing.cost_usd is not None or entry.cost_usd is not None:
            cost_usd = (existing.cost_usd or 0.0) + (entry.cost_usd or 0.0)
        merged[entry.model] = ModelUsage(
            model=entry.model,
            input_tokens=existing.input_tokens + entry.input_tokens,
            cache_creation_input_tokens=(
                existing.cache_creation_input_tokens + entry.cache_creation_input_tokens
            ),
            cache_read_input_tokens=(
                existing.cache_read_input_tokens + entry.cache_read_input_tokens
            ),
            output_tokens=existing.output_tokens + entry.output_tokens,
            cost_usd=cost_usd,
        )
    return tuple(merged.values())[:MAX_MODELS]


def merge_usage(*snapshots: UsageSnapshot) -> UsageSnapshot:
    if not snapshots:
        raise ValueError("at least one usage snapshot is required")
    result = snapshots[0]
    for newer in snapshots[1:]:
        if newer.provider != result.provider:
            raise ValueError("cannot merge usage snapshots from different providers")
        windows_by_label = {window.label: window for window in result.windows}
        windows_by_label.update({window.label: window for window in newer.windows})
        result = UsageSnapshot(
            provider=result.provider,
            plan_type=newer.plan_type or result.plan_type,
            service=newer.service or result.service,
            windows=tuple(windows_by_label[key] for key in sorted(windows_by_label))[:MAX_WINDOWS],
            context_used=(
                newer.context_used if newer.context_used is not None else result.context_used
            ),
            context_window=(
                newer.context_window if newer.context_window is not None else result.context_window
            ),
            input_tokens=(
                newer.input_tokens if newer.input_tokens is not None else result.input_tokens
            ),
            output_tokens=(
                newer.output_tokens if newer.output_tokens is not None else result.output_tokens
            ),
            total_tokens=(
                newer.total_tokens if newer.total_tokens is not None else result.total_tokens
            ),
            lifetime_tokens=(
                newer.lifetime_tokens
                if newer.lifetime_tokens is not None
                else result.lifetime_tokens
            ),
            daily_usage=newer.daily_usage or result.daily_usage,
            total_cost_usd=(
                newer.total_cost_usd if newer.total_cost_usd is not None else result.total_cost_usd
            ),
            models=_merge_models(result.models, newer.models),
            overage_status=(
                newer.overage_status if newer.overage_status is not None else result.overage_status
            ),
            overage_resets_at=(
                newer.overage_resets_at
                if newer.overage_status is not None
                else result.overage_resets_at
            ),
            observed_at=(
                newer.observed_at if newer.observed_at is not None else result.observed_at
            ),
        )
    return result


def status_snapshot_name(session_id: str) -> str:
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("session id must not be empty")
    return f"{sha256(session_id.encode('utf-8')).hexdigest()}.json"


def _open_directory_no_symlinks(path: Path) -> int:
    """Open an existing directory by dirfd-walking every path component."""

    absolute = Path(os.path.abspath(os.path.expanduser(str(path))))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
    current_fd = os.open(absolute.anchor or os.sep, flags)
    try:
        for component in absolute.parts[1:]:
            next_fd = os.open(component, flags, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except BaseException:
        os.close(current_fd)
        raise


def load_claude_status_snapshot(
    directory: Path,
    session_id: str,
    *,
    now: float | None = None,
    ttl_seconds: float = SNAPSHOT_TTL_SECONDS,
) -> UsageSnapshot | None:
    """Load one exact-session snapshot with owner/mode/symlink checks."""

    if ttl_seconds <= 0:
        return None
    try:
        name = status_snapshot_name(session_id)
        directory_fd = _open_directory_no_symlinks(directory)
    except (OSError, ValueError):
        return None
    try:
        directory_info = os.fstat(directory_fd)
        if (
            not stat.S_ISDIR(directory_info.st_mode)
            or directory_info.st_uid != os.getuid()
            or directory_info.st_mode & 0o077
        ):
            return None
        try:
            fd = os.open(
                name,
                os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
                dir_fd=directory_fd,
            )
        except OSError:
            return None
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or info.st_mode & 0o077
                or info.st_size > MAX_SNAPSHOT_BYTES
            ):
                return None
            raw = os.read(fd, MAX_SNAPSHOT_BYTES + 1)
        finally:
            os.close(fd)
    finally:
        os.close(directory_fd)
    if len(raw) > MAX_SNAPSHOT_BYTES:
        return None
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    root = _mapping(data)
    observed = _number(root.get("observedAt"), maximum=10**11)
    clock = time.time() if now is None else now
    if observed is None or observed > clock + 60 or clock - observed > ttl_seconds:
        return None

    context = _mapping(root.get("context"))
    raw_windows = root.get("rateLimits")
    windows: list[UsageWindow] = []
    if isinstance(raw_windows, Mapping):
        for key in sorted(str(item) for item in raw_windows)[:MAX_WINDOWS]:
            parsed = _window(key.replace("_", " "), raw_windows.get(key))
            if parsed is not None:
                windows.append(parsed)
    context_used = _integer(context.get("usedTokens"))
    output_tokens = _integer(context.get("outputTokens"))
    total_tokens = None
    if context_used is not None or output_tokens is not None:
        combined = (context_used or 0) + (output_tokens or 0)
        total_tokens = combined if combined <= MAX_TOKEN_COUNT else None
    return UsageSnapshot(
        provider="claude",
        windows=tuple(windows),
        context_used=context_used,
        context_window=_integer(context.get("contextWindow"), maximum=10**9),
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        total_cost_usd=_number(root.get("totalCostUsd"), maximum=10**9),
        observed_at=observed,
    )


def _format_reset(timestamp: float | None) -> str:
    if timestamp is None:
        return "reset unavailable"
    try:
        value = datetime.fromtimestamp(timestamp, tz=KST)
    except (OverflowError, OSError, ValueError):
        return "reset unavailable"
    return value.strftime("%Y-%m-%d %H:%M %Z")


def _tokens(value: int | None) -> str:
    return f"{value:,}" if value is not None else "unavailable"


def _usage_title(snapshot: UsageSnapshot) -> str:
    if snapshot.provider == "danso":
        return "Danso"
    if snapshot.provider == "codex":
        return "Codex"
    if snapshot.provider == "piri":
        return "Piri"
    if snapshot.provider == "crush":
        return "Crush"
    return snapshot.service or "Claude Code"


def _service_quota_note(service: str | None) -> str | None:
    if service == "Kimi Code":
        return (
            "Kimi quota: rolling 5-hour + weekly windows apply — "
            "the meter below is a local estimate only; "
            "remaining quota is shown in the Kimi Code Console"
        )
    return None


def _render_window_line(window: UsageWindow) -> str:
    if window.used_percent is None:
        count = (
            f"{window.used_count:,}" if window.used_count is not None else "unavailable"
        )
        unit = f" {window.count_unit}" if window.count_unit else ""
        line = f"- {window.label}: {count}"
        if window.count_limit:
            percent = min(
                999.0, round((window.used_count or 0) * 1000 / window.count_limit) / 10
            )
            line += (
                f"/{window.count_limit:,}{unit} · {percent:g}% used / "
                f"{max(0.0, 100.0 - percent):g}% left"
            )
        else:
            line += f"{unit} used"
        return f"{line} (local estimate)"
    remaining = max(0.0, 100.0 - window.used_percent)
    duration = (
        f" · {window.duration_minutes}m window"
        if window.duration_minutes is not None
        else ""
    )
    return (
        f"- {window.label}: {window.used_percent:g}% used / "
        f"{remaining:g}% left{duration} · {_format_reset(window.resets_at)}"
    )


def _visible_usage_windows(snapshot: UsageSnapshot) -> tuple[UsageWindow, ...]:
    return tuple(
        window
        for window in snapshot.windows
        if snapshot.provider != "codex"
        or not any(
            marker in window.label.casefold()
            for marker in HIDDEN_CODEX_RATE_LIMIT_MARKERS
        )
    )


def _bounded_usage(lines: list[str]) -> str:
    rendered = "\n".join(lines)
    if len(rendered) <= MAX_TELEGRAM_USAGE_LENGTH:
        return rendered
    return rendered[: MAX_TELEGRAM_USAGE_LENGTH - 2].rstrip() + "…"


def render_usage(snapshot: UsageSnapshot) -> str:
    """Render a deterministic, bounded, Telegram-safe plain-text response."""

    lines = [f"📊 Usage · {_usage_title(snapshot)}", f"Plan: {snapshot.plan_type or 'unavailable'}"]
    visible_windows = _visible_usage_windows(snapshot)
    if visible_windows:
        lines.append("Rate limits:")
        for window in visible_windows[:MAX_WINDOWS]:
            lines.append(_render_window_line(window))
    elif not snapshot.windows:
        lines.append("Rate limits: unavailable")
    if snapshot.overage_status is not None:
        lines.append(
            f"Overage: {snapshot.overage_status} · {_format_reset(snapshot.overage_resets_at)}"
        )
    quota_note = _service_quota_note(snapshot.service)
    if quota_note is not None:
        lines.append(quota_note)

    if snapshot.provider == "piri":
        lines.append("Provider token/quota telemetry: unavailable")
        return _bounded_usage(lines)

    if snapshot.context_used is not None and snapshot.context_window:
        percent = min(100.0, snapshot.context_used * 100 / snapshot.context_window)
        lines.append(
            f"Context: {_tokens(snapshot.context_used)} / "
            f"{_tokens(snapshot.context_window)} ({percent:.1f}%)"
        )
    elif snapshot.context_used is not None:
        lines.append(f"Context: {_tokens(snapshot.context_used)} / unavailable")
    elif snapshot.provider != "codex":
        lines.append("Context: unavailable")
    session_values = (
        snapshot.input_tokens,
        snapshot.output_tokens,
        snapshot.total_tokens,
    )
    if snapshot.provider != "codex" or any(value is not None for value in session_values):
        lines.append(
            "Session tokens: "
            f"input {_tokens(snapshot.input_tokens)} · output {_tokens(snapshot.output_tokens)} "
            f"· total {_tokens(snapshot.total_tokens)}"
        )
    if snapshot.models:
        lines.append("Models:")
        for entry in snapshot.models[:MAX_MODELS]:
            tokens_in = (
                entry.input_tokens
                + entry.cache_creation_input_tokens
                + entry.cache_read_input_tokens
            )
            line = f"  {entry.model} · in {tokens_in:,} · out {entry.output_tokens:,}"
            if entry.cost_usd is not None:
                line += f" · ${entry.cost_usd:.4f}"
            lines.append(line)
    if snapshot.provider != "codex":
        cost = (
            f"${snapshot.total_cost_usd:.4f}"
            if snapshot.total_cost_usd is not None
            else "unavailable"
        )
        lines.append(f"Session cost: {cost}")
    return _bounded_usage(lines)
