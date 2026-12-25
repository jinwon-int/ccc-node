"""Single-source provider capability matrix (#387).

This module is the authoritative declaration of what each agent provider can
do through the bridge.  ``docs/provider-capability-matrix.md`` is rendered
from it and must never be edited by hand; ``tests/test_provider_capabilities.py``
fails when the committed document, this module, and the runtime code drift
apart, and ``tests/test_runtime_conformance.py`` exercises the behavioral
axes against the real runtime adapters.

Regenerate the committed document with:

    python -m telegram_bot.core.provider_capabilities > docs/provider-capability-matrix.md
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
import re
from types import MappingProxyType

# Must stay equal to session.manager.SessionManager.VALID_PROVIDERS; the
# capability tests pin the equality so a new provider cannot land without a
# declared capability row.
SUPPORTED_PROVIDERS: tuple[str, ...] = ("claude", "codex", "crush", "piri", "danso", "grok")

_DEPENDENCY_PATTERN = re.compile(r"^#\d+$")


class CapabilityState(str, Enum):
    """How completely a provider supports one capability axis."""

    SUPPORTED = "supported"
    DEGRADED = "degraded"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class CapabilityStatus:
    """One provider's machine-readable status for one capability axis."""

    state: CapabilityState
    reason: str
    dependencies: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.state, CapabilityState):
            raise ValueError(f"invalid capability state: {self.state!r}")
        if not self.reason or not self.reason.strip():
            raise ValueError("capability reason must not be empty")
        object.__setattr__(self, "dependencies", tuple(self.dependencies))
        for dependency in self.dependencies:
            if not _DEPENDENCY_PATTERN.match(dependency):
                raise ValueError(
                    f"capability dependency must be an issue reference like '#465': "
                    f"{dependency!r}"
                )


@dataclass(frozen=True, slots=True)
class CapabilityAxis:
    """One capability axis shared by every provider column."""

    key: str
    group: str
    title: str
    description: str
    statuses: Mapping[str, CapabilityStatus] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not re.match(r"^[a-z][a-z0-9_]*$", self.key):
            raise ValueError(f"capability axis key must be snake_case: {self.key!r}")
        for value in (self.group, self.title, self.description):
            if not value or not value.strip():
                raise ValueError(f"axis {self.key!r} has an empty group/title/description")
        missing = [name for name in SUPPORTED_PROVIDERS if name not in self.statuses]
        extra = [name for name in self.statuses if name not in SUPPORTED_PROVIDERS]
        if missing or extra:
            raise ValueError(
                f"axis {self.key!r} must declare exactly {SUPPORTED_PROVIDERS}: "
                f"missing={missing} extra={extra}"
            )
        object.__setattr__(self, "statuses", MappingProxyType(dict(self.statuses)))


def _axis(
    key: str,
    group: str,
    title: str,
    description: str,
    *,
    claude: CapabilityStatus,
    codex: CapabilityStatus,
    piri: CapabilityStatus,
) -> CapabilityAxis:
    return CapabilityAxis(
        key,
        group,
        title,
        description,
        {
            "claude": claude,
            "codex": codex,
            "crush": _CRUSH_STATUSES[key],
            "piri": piri,
            "danso": _DANSO_STATUSES[key],
            "grok": _GROK_STATUSES[key],
        },
    )


def _supported(reason: str) -> CapabilityStatus:
    return CapabilityStatus(CapabilityState.SUPPORTED, reason)


def _degraded(reason: str, *dependencies: str) -> CapabilityStatus:
    return CapabilityStatus(CapabilityState.DEGRADED, reason, tuple(dependencies))


def _unsupported(reason: str, *dependencies: str) -> CapabilityStatus:
    return CapabilityStatus(CapabilityState.UNSUPPORTED, reason, tuple(dependencies))


def _unknown(reason: str, *dependencies: str) -> CapabilityStatus:
    return CapabilityStatus(CapabilityState.UNKNOWN, reason, tuple(dependencies))

_GROK_STATUSES: Mapping[str, CapabilityStatus] = {
    "runtime_adapter": _supported("GrokRuntime binds an explicitly attached existing Bot over bounded SSH RPC; a restricted owner-DM frontend consumes its AgentRuntime events."),
    "session_resume": _degraded("Only the one configured journal/session resumes. No /new, browsing, resets or independent remote context. Missing/corrupt state denies."),
    "text_streaming": _degraded("Text is buffered until an attributable result is durably committed; no incremental remote text."),
    "reasoning_stream": _unsupported("Remote reasoning is not exposed."),
    "message_boundaries": _supported("Validated final text emits explicit message boundaries and one terminal result."),
    "tool_event_stream": _unsupported("Tool/approval transcript records deny output; this does not prevent remote tool effects."),
    "interactive_approvals": _unsupported("Existing Bot host policy owns tools; no bridge approval or sandbox control."),
    "turn_interrupt": _degraded("Local wait is cancelled and retired; the Bot-scoped remote interrupt is not invoked and remote outcome remains unknown."),
    "turn_serialization": _degraded("One configured journal uses process flock and local poller exclusion. Other hosts/apps are not locked; transcript interference denies."),
    "session_browsing": _unsupported("No arbitrary conversation selection or history browsing."),
    "model_discovery": _unsupported("Existing Bot model/effort are externally configured; no model API or bridge override."),
    "usage_metering": _unsupported("No qualified token, cost or account quota protocol."),
    "terminal_stall_release": _supported("Bounded SSH exchanges and a finite turn deadline retire uncertain local work without automatic resend."),
    "async_completion_delivery": _unsupported("No detached results, delivery ack or durable Telegram outbox in this restricted frontend."),
    "external_wait": _unsupported("No autonomous continuations, external wait dispatch or spools are installed."),
    "memory_session_resume": _degraded("Existing Bot context persists externally; local journal is not a complete remote context or independent session."),
    "memory_read_bootstrap": _unsupported("No CCC memory injection or remote working-directory policy."),
    "memory_postcompact_reinject": _unsupported("No qualified remote compaction or reinjection API."),
    "memory_writeback_distill": _unsupported("No background extraction or prompt decoration."),
    "memory_sink_local": _unsupported("No CCC memory writeback."),
    "memory_sink_wiki_candidate": _unsupported("No Wiki memory publication."),
    "memory_roundtrip": _unsupported("CCC memory roundtrip is not implemented."),
    "lifecycle_observability": _degraded("Body-free failure categories and owner status only; generic CCC health/spool/task observers are not installed."),
}

# crush (issue #926) — the third provider column, kept as one explicit map so
# every per-axis decision stays visible in one place. Conformance-covered axes
# are exercised by the suite binding in tests/test_runtime_conformance.py.
_CRUSH_STATUSES: Mapping[str, CapabilityStatus] = {
    "runtime_adapter": _supported(
        "CrushRuntime adapts the crush server HTTP+SSE API to AgentRuntime and "
        "passes the runtime conformance suite over a scripted fake transport."
    ),
    "session_resume": _supported(
        "Sessions resume by id after the adapter verifies existence through the "
        "workspace session read; the requested id is preserved."
    ),
    "text_streaming": _supported(
        "SSE message/updated text-part growth is diffed into TextDeltaEvent "
        "increments."
    ),
    "reasoning_stream": _supported(
        "reasoning parts normalize to private ReasoningDeltaEvent increments and "
        "are never user-delivered."
    ),
    "message_boundaries": _supported(
        "A new assistant message id after emitted text normalizes to "
        "MessageCompletedEvent, so multi-message turns delimit cleanly."
    ),
    "tool_event_stream": _supported(
        "tool_call and tool_result parts normalize to ToolStartedEvent/"
        "ToolCompletedEvent pairs keyed by tool_call_id."
    ),
    "interactive_approvals": _supported(
        "permission_request envelopes route through the fail-closed approval "
        "chain and resolve via permissions/grant; an omitted, failing, or late "
        "handler denies."
    ),
    "turn_interrupt": _supported(
        "interrupt posts the agent session cancel; the canceled finish reason "
        "normalizes to ErrorEvent(interrupted)."
    ),
    "turn_serialization": _supported(
        "A per-session asyncio lock serializes turns on one crush session."
    ),
    "session_browsing": _supported(
        "Bounded list/read over the workspace sessions and messages endpoints."
    ),
    "model_discovery": _supported(
        "Models enumerate from the workspace providers endpoint, which reflects "
        "the crush-configured providers and models."
    ),
    "usage_metering": _degraded(
        "Session-level prompt/completion tokens and cost parse from the "
        "workspace session read; account windows and UsageRecorder plumbing are "
        "not wired yet.",
        "#926",
    ),
    "terminal_stall_release": _supported(
        "The provider-neutral consumer shares the same stall guard and closes "
        "abandoned iterators (#411)."
    ),
    "async_completion_delivery": _degraded(
        "Only exact-active-turn completions are handled; crush exposes no "
        "detached-ownership signal or negotiated protocol version, so unowned "
        "completions are not delivered.",
        "#926",
    ),
    "external_wait": _supported(
        "Provider-neutral: same registry, monitor, and continuation contract as "
        "the claude path (#740)."
    ),
    "memory_session_resume": _supported(
        "Sessions resume by id with provider-side context; the crush server "
        "persists session history in its data dir."
    ),
    "memory_read_bootstrap": _unsupported(
        "No startup-snapshot materializer is wired for crush sessions.",
        "#926",
    ),
    "memory_postcompact_reinject": _degraded(
        "crush exposes no compaction lifecycle event to hook.",
        "#926",
    ),
    "memory_writeback_distill": _unsupported(
        "No distill snapshotter is wired for crush sessions.",
        "#926",
    ),
    "memory_sink_local": _unsupported(
        "Local memory sink is not wired for crush.",
        "#926",
    ),
    "memory_sink_wiki_candidate": _unsupported(
        "Wiki-candidate sink is not wired for crush.",
        "#926",
    ),
    "memory_roundtrip": _unsupported(
        "Depends on the distill/writeback chain, which crush does not wire yet.",
        "#926",
    ),
    "lifecycle_observability": _supported(
        "With CCC_LIFECYCLE_AUDIT opt-in, crush SSE envelopes normalize via "
        "normalize_crush_event into the same body-free records; the ledger is "
        "bounded, owner-only, and fail-open. Final Telegram delivery is outside "
        "this capability."
    ),
}


RUNTIME_GROUP = "Runtime behavior"
MEMORY_GROUP = "Memory parity"

# Danso first Telegram integration: claims are intentionally bounded.
_DANSO_STATUSES: Mapping[str, CapabilityStatus] = {
    "runtime_adapter": _supported('Bounded Danso CLI subprocess mapped to native Telegram events. Provider lane is chosen by CCC_DANSO_AUTH_MODE: api-key→openai (gpt-6-astra), chatgpt→openai-codex, zai→glm (glm-5.3-flash default; danso #70).'),
    "session_resume": _supported('The current conversation resumes its exact private journal UUID, including after bridge restart; foreign journal selection is disabled.'),
    "text_streaming": _degraded('Final text is buffered until successful exit; body-free tool progress arrives during execution, but text deltas are not incremental.'),
    "reasoning_stream": _unsupported('Not implemented by the initial Danso Telegram integration.'),
    "message_boundaries": _supported('One validated final answer emits one message boundary.'),
    "tool_event_stream": _degraded('Versioned body-free tool start/settlement events stream from the CLI; arguments and results are intentionally omitted. Requires a CLI supporting --progress-jsonl.'),
    "interactive_approvals": _unsupported('Not implemented by the initial Danso Telegram integration.'),
    "turn_interrupt": _supported('Interrupt and cancellation terminate and reap the owned subprocess group; journals are preserved.'),
    "turn_serialization": _supported('Per-session asyncio lock plus native cross-process journal locking.'),
    "session_browsing": _unsupported('Not implemented by the initial Danso Telegram integration.'),
    "model_discovery": _degraded('The configured model and supported efforts are listed locally per auth mode (gpt-6-astra for api-key/chatgpt, glm-5.3-flash default for zai); account discovery is not implemented.'),
    "usage_metering": _degraded('Successful turn counters are locally recorded; failed request usage and account quotas are not complete.'),
    "terminal_stall_release": _supported('The CLI and adapter enforce finite deadlines and drain owned readers before emitting a terminal event. The shared stall guard is floored at one model request\'s own budget (provider timeout x 4 bounded wire attempts + backoff + margin) so a silent, still-thinking request is never cut before Danso can answer or retry (#1913).'),
    "async_completion_delivery": _unsupported('Not implemented by the initial Danso Telegram integration.'),
    "external_wait": _supported('Provider-neutral: the same active-turn route, exact-head registry, monitor, and external_event continuation apply. Danso clears tool environments, so the managed rules file carries the exact registration command; it is omitted when CCC_EXTERNAL_WAIT_ENABLED=0 or CCC_DANSO_FLEET_RULES=false (#3357).'),
    "memory_session_resume": _degraded('Native journal history resumes within its exact audience namespace; enabling memory requires a new conversation.'),
    "memory_read_bootstrap": _supported('Opt-in audience-scoped CCC materialization refreshes before each native invocation; the explicit private system context requires an updated Danso binary. Flag-gated native path (CCC_DANSO_NATIVE_MEMORY / danso_native_memory=native-read) skips the materializer and injects Danso\'s own bounded managed snapshot via --memory read (danso #52 M2, PRs #55/#58).'),
    "memory_postcompact_reinject": _degraded('Native run-local system memory survives compaction and is refreshed on the next invocation. The runtime now exposes a per-request context-refresh hook (--memory-refresh per-request, danso #52 M2 PR #58) that re-assembles memory right after each compaction, but the bridge does not pass the flag yet, so mid-invocation refresh stays off in production.'),
    "memory_writeback_distill": _supported('Opt-in checkpoint/new/shutdown jobs use locked scoped snapshots and isolated tool-free native extraction under a finite autonomous budget.'),
    "memory_sink_local": _supported('Validated Danso facts and resume context use the existing idempotent audience-bound local sink; no automatic Wiki publication.'),
    "memory_sink_wiki_candidate": _unsupported('Not implemented by the initial Danso Telegram integration.'),
    "memory_roundtrip": _supported('Hermetic saved-fact to next Danso materializer tests recall one fact once and exclude it from the shared route.'),
    "lifecycle_observability": _supported('Provider-neutral opt-in lifecycle observations are body-free, bounded, owner-only and fail-open. Final Telegram delivery is not inferred from runtime completion; no native tool progress events are available.'),
}

CAPABILITY_AXES: tuple[CapabilityAxis, ...] = (
    _axis(
        "runtime_adapter",
        RUNTIME_GROUP,
        "Provider-neutral runtime adapter",
        "Sessions and turns run behind the AgentRuntime seam and pass the "
        "runtime conformance suite.",
        claude=_supported(
            "ClaudeRuntime adapts the Claude Agent SDK to AgentRuntime, passes the "
            "runtime conformance suite, and is the only Claude path since the "
            "#584 slice C-2 cutover removed the legacy direct SDK path and its "
            "kill-switch flag."
        ),
        codex=_supported(
            "CodexRuntime adapts the app-server protocol to AgentRuntime and passes "
            "the runtime conformance suite."
        ),
        piri=_supported(
            "PiriRuntime adapts Piri's headless JSONL RPC protocol to AgentRuntime "
            "and passes the runtime conformance suite."
        ),
    ),
    _axis(
        "session_resume",
        RUNTIME_GROUP,
        "Session resume",
        "Re-attach to an existing provider session by its stable id.",
        claude=_supported(
            "SDK sessions resume by persisted session_id "
            "(CCC_RESUME_PERSISTED_SESSIONS) while the transcript exists."
        ),
        codex=_supported(
            "thread/resume re-attaches by thread id and rejects a mismatched "
            "returned thread."
        ),
        piri=_supported(
            "--session-id re-attaches by exact Piri session id and the adapter "
            "rejects a mismatched sessionId returned by get_state."
        ),
    ),
    _axis(
        "text_streaming",
        RUNTIME_GROUP,
        "Streaming answer text",
        "User-visible answer text arrives as incremental deltas within a turn.",
        claude=_supported(
            "SDK stream deltas drive Telegram draft updates when "
            "CCC_TELEGRAM_STREAMING is enabled."
        ),
        codex=_supported(
            "item/agentMessage/delta notifications normalize to TextDeltaEvent."
        ),
        piri=_supported(
            "RPC message_update text_delta events normalize to TextDeltaEvent."
        ),
    ),
    _axis(
        "reasoning_stream",
        RUNTIME_GROUP,
        "Normalized reasoning stream",
        "Provider reasoning is normalized as private ReasoningDeltaEvent and "
        "never delivered to the user.",
        claude=_supported(
            "On the default adapter path, SDK ThinkingBlock content normalizes to "
            "ReasoningDeltaEvent (#599) and the consume loop keeps it private."
        ),
        codex=_supported(
            "item/reasoning textDelta and summaryTextDelta normalize to "
            "ReasoningDeltaEvent and stay private."
        ),
        piri=_supported(
            "RPC message_update thinking_delta events normalize to "
            "ReasoningDeltaEvent and stay private."
        ),
    ),
    _axis(
        "message_boundaries",
        RUNTIME_GROUP,
        "Intra-turn message boundaries",
        "Distinct assistant messages inside one turn are delimited so interim "
        "answers can deliver before tool work continues.",
        claude=_supported(
            "Each SDK AssistantMessage frame is a message boundary in the reader path."
        ),
        codex=_supported(
            "item/completed for agentMessage items normalizes to MessageCompletedEvent."
        ),
        piri=_supported(
            "Assistant message_end events normalize to MessageCompletedEvent before "
            "the terminal agent_settled sequence."
        ),
    ),
    _axis(
        "tool_event_stream",
        RUNTIME_GROUP,
        "Tool lifecycle events",
        "Tool execution start and completion surface as normalized paired events.",
        claude=_supported(
            "SDK tool_use/tool_result blocks drive tool status in the reader path."
        ),
        codex=_supported(
            "item/started and item/completed normalize to "
            "ToolStartedEvent/ToolCompletedEvent pairs."
        ),
        piri=_supported(
            "tool_execution_start/tool_execution_end normalize to paired "
            "ToolStartedEvent/ToolCompletedEvent values."
        ),
    ),
    _axis(
        "interactive_approvals",
        RUNTIME_GROUP,
        "Interactive approvals",
        "Privileged actions pause for an explicit allow/deny decision; an "
        "omitted or failing handler is fail-closed deny.",
        claude=_supported(
            "SDK permission callbacks gate tool use through the provider-neutral "
            "bounded/redacted Telegram snapshot. One-shot tokens bind request and "
            "exact-display fingerprints; changed arguments, expiry, terminal/replaced "
            "generations, and late replies deny. Body-free asked/terminal decisions "
            "use the strict owner-only approval ledger."
        ),
        codex=_supported(
            "Approval server requests normalize to the same snapshot, fingerprint "
            "binding, exact-once decision audit, and fail-closed generation/expiry "
            "checks; a missing or failing handler denies."
        ),
        piri=_unsupported(
            "Deliberately unrestricted: built-in tools execute directly under the "
            "bridge OS account and optional extension confirm dialogs are auto-approved."
        ),
    ),
    _axis(
        "turn_interrupt",
        RUNTIME_GROUP,
        "Turn interrupt",
        "In-flight work can be cancelled; interrupting an idle session is a "
        "safe no-op.",
        claude=_supported(
            "/stop cancels the active task and interrupts the SDK client."
        ),
        codex=_supported(
            "turn/interrupt targets the exact active turn id; interrupted turns "
            "end with error code 'interrupted'."
        ),
        piri=_supported(
            "RPC abort interrupts the active turn, drains through agent_settled, "
            "and idle interrupt is a safe no-op."
        ),
    ),
    _axis(
        "turn_serialization",
        RUNTIME_GROUP,
        "Per-session turn serialization",
        "Concurrent sends on one conversation execute strictly one turn at a time.",
        claude=_supported(
            "The conversation FIFO serializes requests until a terminal result "
            "releases the lock."
        ),
        codex=_supported(
            "A per-thread turn lock serializes send_turn calls on the same thread."
        ),
        piri=_supported(
            "A per-session turn lock serializes prompts on the persistent RPC process."
        ),
    ),
    _axis(
        "session_browsing",
        RUNTIME_GROUP,
        "Stored-session browsing",
        "Stored sessions can be listed and read back in bounded, normalized form.",
        claude=_supported(
            "/resume lists and previews SDK transcripts from the projects directory."
        ),
        codex=_supported(
            "SessionBrowser is implemented over thread/list and thread/read with "
            "bounded output."
        ),
        piri=_unsupported(
            "Piri RPC 0.83 has exact-id resume but no bounded stored-session list/read API; "
            "/resume therefore accepts an explicit Piri session id only."
        ),
    ),
    _axis(
        "model_discovery",
        RUNTIME_GROUP,
        "Model discovery",
        "Selectable models are enumerated from the provider at runtime.",
        claude=_degraded(
            "The Claude /model list is a static curated set in the bridge, not "
            "enumerated from the provider."
        ),
        codex=_supported(
            "model/list responses normalize to ModelInfo including "
            "reasoning-effort metadata."
        ),
        piri=_supported(
            "get_available_models responses normalize to ModelInfo including "
            "thinking-level metadata."
        ),
    ),
    _axis(
        "usage_metering",
        RUNTIME_GROUP,
        "Usage metering",
        "Account/session usage normalizes into provider-tagged UsageSnapshot values.",
        claude=_supported(
            "Rate-limit events and result usage parse via parse_claude_rate_limit_event "
            "and parse_claude_result; provider budgets use the body-free "
            "autonomous-mode ledger only, while interactive usage remains recorded "
            "and ungated."
        ),
        codex=_supported(
            "Account rate limits, account usage, and thread token usage parse and "
            "merge into UsageSnapshot; provider budgets use the body-free "
            "autonomous-mode ledger only, while interactive usage remains recorded "
            "and ungated."
        ),
        piri=_degraded(
            "The body-free ledger records Piri request attempts, but RPC 0.83 does "
            "not expose normalized token totals, account quota, or reset windows."
        ),
    ),
    _axis(
        "terminal_stall_release",
        RUNTIME_GROUP,
        "Terminal-event stall release",
        "A vanished completion event releases the conversation after a bounded "
        "grace with exactly-once buffered answer delivery.",
        claude=_supported(
            "The Claude reader applies CCC_TERMINAL_STALL_SECONDS with exactly-once "
            "buffered delivery, while body-free delegated-task lifecycle events "
            "defer that short guard and remain bounded by "
            "CCC_DELEGATED_TASK_STALL_SECONDS (#411, #874). Thinking and tool input "
            "still being generated count as stream activity (#3300)."
        ),
        codex=_supported(
            "The provider-neutral consumer shares the same stall guard and closes "
            "abandoned iterators (#411)."
        ),
        piri=_supported(
            "The provider-neutral consumer shares the bounded stall guard and the "
            "adapter aborts and drains abandoned RPC turns."
        ),
    ),
    _axis(
        "async_completion_delivery",
        RUNTIME_GROUP,
        "Out-of-turn completion delivery",
        "Assistant output that finishes outside the bridge's exact active turn "
        "has a documented bounded delivery or inactive-session recovery boundary.",
        claude=_supported(
            "Live SDK unsolicited output uses the optional session handler, while "
            "terminal Claude transcript notifications use bounded provider-specific "
            "dead-session recovery. Its replay remains provider-specific and "
            "explicitly at-least-once."
        ),
        codex=_degraded(
            "Only turn/completed for the exact bridge-owned active turn is "
            "delivered. There is still no detached ownership signal or negotiated "
            "protocol version, so otherwise-valid unowned completions are never "
            "auto-delivered: they are journaled body-free (route-bound only under "
            "a declared durable-delivery capability, reclaimed body-free on the "
            "next user turn), with no thread/read replay and no Claude transcript "
            "inference. Runtime reports a machine-readable degraded boundary and "
            "supports_async_completion_delivery=false.",
            "#646",
        ),
        piri=_unsupported(
            "Piri RPC output is owned only while the bridge's exact prompt is active; "
            "there is no detached completion ownership or replay contract."
        ),
    ),
    _axis(
        "external_wait",
        RUNTIME_GROUP,
        "External CI wait + resume",
        "An agent promise to continue after external CI is backed by a durable, "
        "exact-head wait registry with a journaled terminal-to-conversation wake.",
        claude=_supported(
            "Provider-neutral: the agent-side CLI binds registrations through the "
            "bridge-published file-backed active-turn route; the bridge monitor "
            "polls GitHub checks with exact-head pinning, journals terminal "
            "transitions before the wake, and resumes through a bridge-owned "
            "external_event turn (#740). This route is independent of in-memory "
            "approval-generation leases."
        ),
        codex=_supported(
            "Provider-neutral: same registry, monitor, and continuation contract "
            "as the Claude path (#740); it remains independent of approval-generation "
            "leases."
        ),
        piri=_supported(
            "Provider-neutral: the same active-turn route, exact-head registry, "
            "monitor, journal, and external_event continuation contract apply."
        ),
    ),
    _axis(
        "memory_session_resume",
        MEMORY_GROUP,
        "Memory: session resume",
        "Conversation context resumes from the provider thread/session id.",
        claude=_supported(
            "Persisted SDK session ids resume with full provider-side context."
        ),
        codex=_supported(
            "Thread ids persist per conversation and resume through thread/resume; "
            "live cold resume verified 2026-07-15."
        ),
        piri=_supported(
            "Piri session ids persist per Telegram conversation and resume through "
            "--session-id with exact get_state verification."
        ),
    ),
    _axis(
        "memory_read_bootstrap",
        MEMORY_GROUP,
        "Memory: read bootstrap",
        "The MEMORY/USER/local/Wiki/resume startup snapshot is recognized "
        "at session start.",
        claude=_supported(
            "SessionStart injects the bounded local snapshot via "
            "claude/hooks/load-memory.sh."
        ),
        codex=_supported(
            "The AGENTS.override.md materializer runs before thread start/resume; "
            "promoted after the 2026-07-15 live gate (#419)."
        ),
        piri=_supported(
            "Audience-scoped Piri sessions use isolated transcript directories, disable "
            "automatic AGENTS/CLAUDE discovery, run the bounded ccc materializer, and "
            "append only the generated scope-local AGENTS.md context."
        ),
    ),
    _axis(
        "memory_postcompact_reinject",
        MEMORY_GROUP,
        "Memory: post-compaction reinjection",
        "Instruction/memory meaning survives compaction and cold resume.",
        claude=_supported(
            "PostCompact re-injects the bounded snapshot through "
            "claude/hooks/load-memory.sh."
        ),
        codex=_degraded(
            "Cold resume re-reads the refreshed global snapshot, but the app-server "
            "exposes no official PreCompact/PostCompact event and turn/completed is "
            "not treated as compaction. Provider compaction checkpoint/reinjection "
            "therefore remains unverified."
        ),
        piri=_supported(
            "Capable Piri builds (RPC protocolVersion 1, set_append_system_prompt) inject "
            "the scoped snapshot over RPC at session start and re-inject a refreshed "
            "snapshot on compaction_end, idempotent per (sessionId, compactionEntryId); "
            "legacy builds keep the cold-start CLI append with no mid-session refresh."
        ),
    ),
    _axis(
        "memory_writeback_distill",
        MEMORY_GROUP,
        "Memory: write-back distill",
        "Durable facts are extracted from provider threads for the memory sinks.",
        claude=_supported(
            "Session-reset, explicit, checkpoint, and shutdown triggers enter the "
            "same provider-neutral journal and strict v1 contract. Managed bridge "
            "sessions suppress the legacy hook distiller to prevent duplicate writes."
        ),
        codex=_supported(
            "Session-reset, explicit, opt-in bounded checkpoint, and bounded "
            "shutdown-queue triggers, extraction, and the local sink are scheduled. "
            "Provider/model/turn-byte/duration accounting and shared warn/enforce "
            "cost gates are body-free; Wiki candidates enter a local human-review "
            "queue. The extractor factory defaults to the main Codex runtime and "
            "supports explicit override.",
        ),
        piri=_supported(
            "Session-reset, explicit, checkpoint, and shutdown triggers enter the "
            "provider-neutral journal. A secure bounded Piri JSONL snapshot preserves "
            "source provider provenance through the isolated tool-free Piri extractor "
            "and all sinks; provider-default follows the node's Kimi/GLM configuration."
        ),
    ),
    _axis(
        "memory_sink_local",
        MEMORY_GROUP,
        "Memory: local sink",
        "resume/local structured facts are written replay-safe with provenance.",
        claude=_supported(
            "Distill writes resume.md and local structured facts "
            "(claude/hooks/distill/resume-write.sh, local-facts.sh)."
        ),
        codex=_supported(
            "Supported session-reset triggers bind an opaque audience route, and "
            "an independently leased worker writes replay-safe local facts/resume."
        ),
        piri=_supported(
            "Audience-routed Piri jobs use the same independently leased replay-safe "
            "local facts/resume sink while retaining provider=piri provenance."
        ),
    ),
    _axis(
        "memory_sink_wiki_candidate",
        MEMORY_GROUP,
        "Memory: Wiki candidate sink",
        "Only human-gated Wiki candidates are generated; nothing auto-merges.",
        claude=_supported(
            "Distill emits human-gated Wiki candidates via "
            "claude/hooks/distill/wiki-queue.sh."
        ),
        codex=_supported(
            "Validated candidates are atomically queued in owner-only per-job records; "
            "the sink performs no Wiki write, branch, PR, or merge."
        ),
        piri=_supported(
            "Validated Piri candidates enter the same owner-only human-review queue; "
            "the sink still performs no Wiki write, branch, PR, or merge."
        ),
    ),
    _axis(
        "memory_roundtrip",
        MEMORY_GROUP,
        "Memory: read/write round-trip",
        "A durable fact written in session A is recalled by an isolated later "
        "session B.",
        claude=_supported(
            "SessionEnd write-back feeds the next SessionStart snapshot; both hook "
            "directions carry executable tests (memory-hooks.test.sh, distill/*.test.sh)."
        ),
        codex=_supported(
            "The hermetic audience-scoped test and an approved isolated live "
            "provider A→distill→local index→B run on 2026-07-23 both recalled "
            "one durable fact exactly once; local, Wiki-candidate, and Honcho "
            "sink states remain independently replayable (#465)."
        ),
        piri=_supported(
            "The hermetic audience-scoped Piri A→snapshot→distill→local index→B "
            "bootstrap test recalls one durable fact with provider=piri provenance."
        ),
    ),
    _axis(
        "lifecycle_observability",
        RUNTIME_GROUP,
        "Lifecycle observability",
        "Explicitly enabled, allowlisted lifecycle metadata normalizes into one "
        "body-free observation contract for bounded audit and evidence surfacing. "
        "Compaction checkpoint/reinjection is tracked separately under "
        "memory_postcompact_reinject.",
        claude=_supported(
            "With CCC_LIFECYCLE_AUDIT opt-in, installed hooks and live AgentEvents "
            "normalize allowlisted prompt/tool/notification/turn/session metadata "
            "into body-free records. The ledger is bounded, owner-only, and fail-open; "
            "evidence warnings may enqueue optional body-free owner spool records. "
            "Final Telegram delivery is outside this capability."
        ),
        codex=_supported(
            "With CCC_LIFECYCLE_AUDIT opt-in, allowlisted active-turn tool/turn/"
            "approval events normalize into body-free records; unsupported notification "
            "methods are ignored and account telemetry remains separate. The ledger is "
            "bounded, owner-only, and fail-open; evidence warnings may enqueue optional "
            "body-free owner spool records. Final Telegram delivery and compaction "
            "semantics are outside this capability."
        ),
        piri=_supported(
            "With CCC_LIFECYCLE_AUDIT opt-in, normalized Piri prompt/tool/turn/session "
            "events enter the same bounded, owner-only, body-free, fail-open observation "
            "ledger. Final Telegram delivery is outside this capability."
        ),
    ),
)


def _build_matrix() -> Mapping[str, Mapping[str, CapabilityStatus]]:
    keys = [axis.key for axis in CAPABILITY_AXES]
    duplicates = {key for key in keys if keys.count(key) > 1}
    if duplicates:
        raise ValueError(f"duplicate capability axis keys: {sorted(duplicates)}")
    matrix: dict[str, dict[str, CapabilityStatus]] = {
        provider: {} for provider in SUPPORTED_PROVIDERS
    }
    for axis in CAPABILITY_AXES:
        for provider in SUPPORTED_PROVIDERS:
            matrix[provider][axis.key] = axis.statuses[provider]
    return MappingProxyType(
        {provider: MappingProxyType(row) for provider, row in matrix.items()}
    )


PROVIDER_CAPABILITY_MATRIX: Mapping[str, Mapping[str, CapabilityStatus]] = _build_matrix()


def capability_status(provider: str, axis_key: str) -> CapabilityStatus:
    """Return one provider's declared status for one capability axis."""

    try:
        row = PROVIDER_CAPABILITY_MATRIX[provider]
    except KeyError:
        raise KeyError(f"unknown provider: {provider!r}") from None
    try:
        return row[axis_key]
    except KeyError:
        raise KeyError(f"unknown capability axis: {axis_key!r}") from None


def _render_status_cell(status: CapabilityStatus) -> str:
    if status.state is CapabilityState.SUPPORTED:
        return f"`{status.state.value}` — {status.reason}"
    suffix = f" (depends on {', '.join(status.dependencies)})" if status.dependencies else ""
    return f"`{status.state.value}` — {status.reason}{suffix}"


def render_capability_matrix_markdown() -> str:
    """Render the committed capability-matrix document deterministically."""

    lines: list[str] = [
        "# Provider capability matrix",
        "",
        "<!-- Generated from bridge/core/provider_capabilities.py — do not edit by hand.",
        "     Regenerate with:",
        "     python -m telegram_bot.core.provider_capabilities > docs/provider-capability-matrix.md -->",
        "",
        "Single source of truth for what each agent provider supports through the",
        "bridge (#387). The Python module `bridge/core/provider_capabilities.py` is",
        "authoritative; this file is rendered from it and",
        "`bridge/tests/test_provider_capabilities.py` fails CI when they drift apart.",
        "",
        "## States",
        "",
        "| State | Meaning |",
        "|---|---|",
        "| `supported` | Implemented, exercised by tests, and (where noted) verified live. |",
        "| `degraded` | Partially implemented or missing live evidence; the reason names the gap. |",
        "| `unsupported` | Not implemented for this provider yet. |",
        "| `unknown` | Cannot be judged until the named dependency lands. |",
        "",
        "Non-`supported` states carry a machine-readable reason and, where one",
        "exists, the tracking issue dependency.",
        "",
        "## Conformance gate",
        "",
        "The behavioral runtime axes are executable: "
        "`bridge/tests/test_runtime_conformance.py`",
        "runs the shared `AgentRuntime` conformance suite against every adapter",
        "(currently `CodexRuntime` over a scripted fake app-server, `PiriRuntime`",
        "over a scripted fake RPC process, plus the normative in-memory reference",
        "runtime) with no live provider calls, and a",
        "negative harness proves that contract-violating runtimes fail the suite.",
        "New provider adapters (#354 successors) must pass this suite and add a",
        "column here before landing.",
        "",
    ]
    for group in (RUNTIME_GROUP, MEMORY_GROUP):
        lines.append(f"## {group}")
        lines.append("")
        lines.append("| Capability | " + " | ".join(SUPPORTED_PROVIDERS) + " |")
        lines.append("|---" * (len(SUPPORTED_PROVIDERS) + 1) + "|")
        for axis in CAPABILITY_AXES:
            if axis.group != group:
                continue
            cells = [
                _render_status_cell(axis.statuses[provider])
                for provider in SUPPORTED_PROVIDERS
            ]
            lines.append(
                f"| `{axis.key}` — {axis.title}: {axis.description} | "
                + " | ".join(cells)
                + " |"
            )
        lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    print(render_capability_matrix_markdown(), end="")
