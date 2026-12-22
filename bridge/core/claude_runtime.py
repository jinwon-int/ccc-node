"""Provider-neutral runtime adapter for the Claude Agent SDK (#584 P3-1).

``ClaudeRuntime`` implements the ``AgentRuntime`` protocol from
``core.agent_runtime`` on top of ``ClaudeSDKClient`` and has been the only
Claude path since the #584 slice C-2 cutover removed the legacy direct SDK
stream path.  The SDK-frame -> event translation carries the legacy reader
loop's semantics (text deltas, message boundaries, tool lifecycle, terminal
results) re-expressed as the normalized ``AgentEvent`` stream that the
runtime conformance suite pins.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
import time
from typing import Any, Protocol
import uuid

from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    Message,
)

from telegram_bot.runtime_config_check import (
    DEFAULT_CLAUDE_MAX_BUFFER_SIZE,
    MAX_CLAUDE_MAX_BUFFER_SIZE,
    MIN_CLAUDE_MAX_BUFFER_SIZE,
)
from .agent_runtime import (
    AgentEvent,
    ApprovalHandler,
    ModelInfo,
    SessionRequest,
)
from .claude_runtime_options import ClaudeRuntimeOptionsMixin
from .claude_session_approvals import (
    ClaudeSessionApprovalMixin,
    _NO_ACTIVE_APPROVAL_ROUTE as _SESSION_NO_ACTIVE_APPROVAL_ROUTE,
    _approval_target_kind as _session_approval_target_kind,
)
from .claude_session_browser import ClaudeSessionBrowserMixin
from .claude_session_delegated_tasks import ClaudeSessionDelegatedTasksMixin
from .claude_session_frame_routing import (
    ClaudeSessionFrameRoutingMixin,
    _HeldResult,
    merged_turn_grace_seconds,
)
from .claude_session_lifecycle import (
    ClaudeSessionLifecycleMixin,
    _STDERR_TAIL_LINES,
    _classify_cli_stderr as _lifecycle_classify_cli_stderr,
    sdk_process_exit_code,
)
from .claude_session_observers import ClaudeSessionObserversMixin
from .claude_session_task_tracking import ClaudeSessionTaskTrackingMixin
from .claude_session_turn_admission import ClaudeSessionTurnAdmissionMixin
from .claude_session_turn_events import (
    ClaudeSessionTurnEventsMixin,
    INTERRUPTED_ERROR_CODE as _TURN_INTERRUPTED_ERROR_CODE,
)
from .tool_policy import (
    EXECUTION_STRICT_PROJECT,
    claude_unrestricted_enabled,
    effective_bash_policy,
    resolve_bash_policy,
    resolve_execution_profile,
    running_as_root,
)
from .turn_stall import register_turn_liveness, unregister_turn_liveness

INTERRUPTED_ERROR_CODE = _TURN_INTERRUPTED_ERROR_CODE

# Private compatibility aliases retained for focused tests and downstream
# diagnostics that already import these helpers from ``claude_runtime``.
_NO_ACTIVE_APPROVAL_ROUTE = _SESSION_NO_ACTIVE_APPROVAL_ROUTE
_approval_target_kind = _session_approval_target_kind
_classify_cli_stderr = _lifecycle_classify_cli_stderr

# The Claude CLI resolves these aliases itself; the bridge's /model surface is
# the same static curated set (model_discovery stays a curated list until the
# SDK exposes provider-side enumeration).
CURATED_CLAUDE_MODELS: tuple[ModelInfo, ...] = (
    ModelInfo(id="fable", display_name="Claude Fable", is_default=True),
    ModelInfo(id="sonnet", display_name="Claude Sonnet"),
    ModelInfo(id="opus", display_name="Claude Opus"),
    ModelInfo(id="haiku", display_name="Claude Haiku"),
)


class SdkClient(Protocol):
    """The subset of ``ClaudeSDKClient`` the runtime adapter depends on."""

    async def connect(self) -> None: ...

    async def query(self, prompt: str) -> None: ...

    def receive_messages(self) -> AsyncIterator[Message]: ...

    async def interrupt(self) -> None: ...

    async def disconnect(self) -> None: ...


SdkClientFactory = Callable[[ClaudeAgentOptions], SdkClient]

# Between-turns delivery seam: async (text, session_id) -> None. Delivers
# assistant output produced outside any ``send_turn`` (for example the CLI
# autonomously continuing after a harness background-task notification).
UnsolicitedHandler = Callable[[str, "str | None"], Awaitable[None]]

# Between-turns lifecycle seam (#2122): async (phase, session_id) -> None with
# phase "start" when an autonomous turn's first frame arrives and "end" after
# its terminal ResultMessage. The bridge publishes the conversation's
# active-turn route for that window so the agent-side external-wait and
# continuation CLIs can bind to it like they do inside a user turn.
UnsolicitedLifecycleHandler = Callable[[str, "str | None"], Awaitable[None]]

# Optional observation-only seam (#584 C-1 follow-up): a synchronous callback
# invoked with every raw SDK frame the session reads — turn-bearing and
# between-turns flows alike — so the bridge can observe the same
# ResultMessage usage/cost payloads and RateLimitEvent windows the direct
# reader loop feeds into its /usage recorders. Fire-and-forget and
# exception-isolated: a broken observer never affects turn processing, and
# runtimes without the seam (Codex) keep their current behavior.
SdkFrameObserver = Callable[[Message], None]
#: ``(phase, task_id)`` with phase ``"start"`` | ``"finish"`` — the body-free
#: background-task transition seam (#2605); synchronous and fail-open.
BackgroundTaskListener = Callable[[str, str], None]


def _default_sdk_client_factory(options: ClaudeAgentOptions) -> SdkClient:
    return ClaudeSDKClient(options=options)


def _resolve_max_buffer_size(settings: Any) -> int:
    """Bytes for ``ClaudeAgentOptions.max_buffer_size``, never ``None``.

    Leaving the option unset hands the SDK its 1 MiB
    ``_DEFAULT_MAX_BUFFER_SIZE``, and one NDJSON line above that raises
    ``SDKJSONDecodeError`` inside the message reader — an unrecoverable
    whole-turn failure (measured 2026-08-03: a 1,056,854-byte line from a
    single screenshot whose base64 the CLI ships in two fields at once). So
    every construction path resolves to a real number here, including bare
    ``ClaudeRuntime()`` without bound settings (unit tests, the conformance
    harness), which would otherwise be the one route back to 1 MiB.

    Out-of-range or non-integer settings degrade to the default rather than
    failing session start: a mistyped buffer bound must not take the bridge
    down, and ``Config`` already validates the operator-facing value.
    """

    raw = getattr(settings, "claude_max_buffer_size", None)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return DEFAULT_CLAUDE_MAX_BUFFER_SIZE
    if raw < MIN_CLAUDE_MAX_BUFFER_SIZE or raw > MAX_CLAUDE_MAX_BUFFER_SIZE:
        return DEFAULT_CLAUDE_MAX_BUFFER_SIZE
    return raw


@dataclass(slots=True)
class _ActiveTurn:
    queue: asyncio.Queue[AgentEvent]
    approval_handler: ApprovalHandler
    generation: int
    finished: bool = False
    interrupt_requested: bool = False
    # Whether assistant text has been emitted since the last message boundary,
    # so a MessageCompletedEvent never leads and empty messages emit none.
    emitted_text: bool = False
    # Whether the current SDK message already streamed via StreamEvent deltas;
    # gates the whole-block fallback so text is never emitted twice.
    streamed_current_message: bool = False
    # Monotonic time of the last StreamActivityEvent: text-free stream frames
    # keep the silence clocks armed at a bounded rate, not one event per token.
    stream_activity_at: float | None = None
    # tool_call_id -> tool_name for started-but-not-completed tools, so the
    # completion event can carry the same name the start event declared.
    open_tools: dict[str, str] = field(default_factory=dict)
    # The Claude SDK can emit an intermediate ResultMessage while delegated
    # local work is still running.  Keep the exact turn/generation alive until
    # those tasks settle and their continuation emits the run-ending result.
    result_deferring_tasks: dict[str, float] = field(default_factory=dict)
    # Terminal lifecycle frames can overtake a buffered start.  This ledger is
    # scoped to one turn, so retaining every validated id until completion is
    # both finite and necessary to prevent a late start from re-opening it.
    result_deferring_terminal_tasks: set[str] = field(default_factory=set)
    completion_deferral_observed: bool = False
    # Whether a CLI run routed to this turn is still owed its ResultMessage.
    # A query opens a run; a ResultMessage (completing or deferred) closes it;
    # a turn-bearing frame after a deferred result opens the continuation run.
    # Abandoning the turn arms the between-turns discard only while a run is
    # open: once its result has been seen, nothing late is left to swallow and
    # a later autonomous run is a new answer that must still deliver.
    result_pending: bool = True


class _LivenessSdkClient:
    """SDK-client wrapper stamping inbound-frame activity (#1741).

    Wraps the per-session ``SdkClient`` so every prompt write and every
    frame the reader consumes timestamps the session for the provider-
    agnostic turn-stall probe. Pure delegation otherwise: connect,
    interrupt, disconnect, and iteration semantics are unchanged, and the
    observation-only ``set_sdk_frame_observer`` seam stays owned by its
    existing callers rather than being chained here.
    """

    def __init__(self, inner: SdkClient, session: ClaudeSession) -> None:
        self._inner = inner
        self._session = session

    def _note_activity(self) -> None:
        self._session._last_activity = time.monotonic()

    async def connect(self) -> None:
        await self._inner.connect()

    async def query(self, prompt: str) -> None:
        self._note_activity()
        await self._inner.query(prompt)

    def receive_messages(self) -> AsyncIterator[Message]:
        return self._receive()

    async def _receive(self) -> AsyncIterator[Message]:
        async for message in self._inner.receive_messages():
            self._note_activity()
            yield message

    async def interrupt(self) -> None:
        await self._inner.interrupt()

    async def disconnect(self) -> None:
        await self._inner.disconnect()


class ClaudeTurnLiveness:
    """Turn-liveness source over a :class:`ClaudeRuntime`'s sessions (#1741).

    Last activity is the session's last SDK frame or prompt write, stamped
    by :class:`_LivenessSdkClient`. The engine verdict stays fail-closed:
    the locally confirmable deaths are the reader task ending while the
    session is open (the CLI transport stream terminated — exactly the
    silent-death shape the probe exists for) and the CLI subprocess having
    exited (#2443). A running process with a running reader proves nothing
    about the turn, so it reports "unknown" — logged, never auto-recovered
    on a guess.
    """

    def __init__(self, runtime: ClaudeRuntime) -> None:
        self._runtime = runtime

    def _session(self, session_id: str) -> ClaudeSession | None:
        for session in tuple(self._runtime._sessions):
            if session._session_id == session_id:
                return session
        return None

    def last_activity(self, session_id: str) -> float | None:
        session = self._session(session_id)
        if session is None:
            return None
        return session._last_activity

    def engine_verdict(self, session_id: str) -> str:
        session = self._session(session_id)
        if session is None or session._closed:
            return "unknown"
        reader = session._reader_task
        if reader is not None and reader.done():
            return "dead"
        # The CLI subprocess having exited is confirmed death even while the
        # reader task has not yet observed the stream end (#2443). Anything
        # less — a running process that is simply silent — stays "unknown".
        if sdk_process_exit_code(session._client) is not None:
            return "dead"
        return "unknown"


class ClaudeSession(
    ClaudeSessionLifecycleMixin,
    ClaudeSessionObserversMixin,
    ClaudeSessionTurnAdmissionMixin,
    ClaudeSessionApprovalMixin,
    ClaudeSessionDelegatedTasksMixin,
    ClaudeSessionTaskTrackingMixin,
    ClaudeSessionFrameRoutingMixin,
    ClaudeSessionTurnEventsMixin,
):
    """One provider-neutral session backed by a dedicated ``ClaudeSDKClient``."""

    def __init__(self, runtime: ClaudeRuntime, requested_session_id: str | None) -> None:
        self._runtime = runtime
        self._session_id: str | None = requested_session_id
        self._session_ready = asyncio.Event()
        self._client: SdkClient | None = None
        # Bounded: a looping CLI must not grow the session. Only the tail is
        # wanted anyway — the last thing the process said before going quiet.
        self._stderr_tail: deque[str] = deque(maxlen=_STDERR_TAIL_LINES)
        self._reader_task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._turn_lock: asyncio.Lock | None = None
        self._active_turn: _ActiveTurn | None = None
        self._turn_generation = 0
        self._approval_counter = 0
        self._closed = False
        # #1045 proposal 1: extra state dirs (audience-scoped route) whose
        # working-state.md is this session's checkpoint contract file.
        self._contract_state_dirs: tuple[str, ...] = ()
        # A shared-audience session may write only its scoped contract file;
        # the node's unscoped checkpoint stays private input (#1155 parity).
        self._contract_include_default = True
        # Between-turns ("unsolicited") frame state (inherited from the
        # retired direct path's stream-state machinery):
        #   * handler — optional delivery route; absent = frames are dropped
        #     exactly as before this seam existed.
        #   * inflight — once a turn-bearing frame arrives without an active
        #     ``send_turn``, the autonomous turn keeps ownership of every
        #     frame through its terminal ResultMessage, even when a new user
        #     turn is submitted in between.
        #   * texts — assistant text buffered until that terminal result so
        #     one autonomous turn delivers as one message.
        #   * discard — a ``send_turn`` abandoned mid-turn (stall release,
        #     timeout, cancellation) may leak its late frames onto the
        #     between-turns listener; swallow them through the next terminal
        #     ResultMessage so an already-owned answer cannot deliver twice
        #     (the adapter counterpart of ``stall_swallow_result``).
        self._unsolicited_handler: UnsolicitedHandler | None = None
        self._unsolicited_inflight = False
        #   * started_at — event-loop time the current autonomous turn began,
        #     so restart gating can report its age (#2305); None outside one.
        self._unsolicited_started_at: float | None = None
        #   * open_tools / ended_at — what a user turn queued behind the
        #     autonomous turn needs to tell work from silence (#3274).
        self._unsolicited_open_tools: set[str] = set()
        self._unsolicited_ended_at: float | None = None
        self._unsolicited_texts: list[str] = []
        self._unsolicited_discard = False
        #   * discarded_chars — body-free size of the text swallowed under
        #     ``discard``, logged with the swallow so a lost answer is visible.
        self._unsolicited_discarded_chars = 0
        #   * lifecycle — optional start/end seam for the autonomous turn
        #     window; ``route_open`` remembers a delivered "start" so exactly
        #     one "end" follows it (#2122).
        self._unsolicited_lifecycle: UnsolicitedLifecycleHandler | None = None
        self._unsolicited_route_open = False
        #   * held_result — the autonomous turn's terminal ResultMessage parked
        #     while a user turn submitted during that turn waits to learn
        #     whether the CLI merged it into the same turn (#2440); the grace
        #     bounds that wait so the user turn can never hang on a frame
        #     that will not come.
        self._held_result: _HeldResult | None = None
        self._merged_turn_grace_seconds = merged_turn_grace_seconds()
        # Claude Code reports run-in-background Bash ownership in the tool
        # result and later closes it with a terminal <task-notification>.  Keep
        # Typed SDK lifecycle frames and the authoritative shell roster carry
        # only validated opaque ids and monotonic start times; no command or
        # output body enters health.json.
        self._background_tasks: dict[str, float] = {}
        # Terminal frames and level-triggered rosters may overtake a buffered
        # start.  Remember finished ids for this provider session so an
        # arbitrary replay window cannot resurrect completed provider work.
        # The session lifecycle, plus the validated 256-byte id bound, owns the
        # storage boundary; correctness must not depend on an eviction count.
        self._background_task_terminal_ids: set[str] = set()
        # Optional body-free transition seam (#2605): the chat handler maps
        # this session to its conversation route and refreshes the status line.
        self._background_task_listener: BackgroundTaskListener | None = None
        self._sdk_frame_observer: SdkFrameObserver | None = None
        # Monotonic timestamp of the session's last SDK frame or prompt
        # write — the provider-agnostic turn-stall probe's last-activity
        # signal (#1741), stamped by the _LivenessSdkClient wrapper.
        self._last_activity: float | None = None

    # -- AgentSession protocol ---------------------------------------------

    @property
    def session_id(self) -> str:
        if self._session_id is None:
            raise RuntimeError("Claude session is not started")
        return self._session_id


class ClaudeRuntime(ClaudeSessionBrowserMixin, ClaudeRuntimeOptionsMixin):
    """AgentRuntime over per-session ``ClaudeSDKClient`` connections."""

    def __init__(
        self,
        *,
        sdk_client_factory: SdkClientFactory | None = None,
        settings: Any = None,
        transcripts_dir: str | Path | None = None,
        session_id_timeout_seconds: float = 30.0,
    ) -> None:
        if session_id_timeout_seconds <= 0:
            raise ValueError("Claude session id timeout must be positive")
        self._sdk_client_factory = sdk_client_factory or _default_sdk_client_factory
        self._transcripts_dir = Path(transcripts_dir) if transcripts_dir is not None else None
        self._session_id_timeout_seconds = session_id_timeout_seconds
        # Execution-profile wiring (#623): with bound bridge settings the
        # adapter regains the boundary the retired direct stream path built
        # from tool_policy / curated_memory / web_mcp. Without settings (bare
        # construction in unit tests and the conformance harness) options
        # carry only the request-derived fields, as before.
        self._settings = settings
        # Resolved once here (not inside the settings-bound branch below) so
        # the bare, settings-free adapter also gets an explicit bound instead
        # of the SDK's 1 MiB fallback.
        self._max_buffer_size = _resolve_max_buffer_size(settings)
        self._execution_profile: str | None = None
        self._bash_policy: str | None = None
        self._claude_unrestricted = False
        if settings is not None:
            self._execution_profile = resolve_execution_profile(
                getattr(settings, "execution_profile", EXECUTION_STRICT_PROJECT),
                allowed_user_ids=getattr(settings, "allowed_user_ids", []),
                require_allowlist=getattr(settings, "require_allowlist", True),
            )
            self._bash_policy = effective_bash_policy(
                resolve_bash_policy(getattr(settings, "bash_policy", None)),
                self._execution_profile,
            )
            self._claude_unrestricted = claude_unrestricted_enabled(
                getattr(settings, "claude_unrestricted", False),
                self._execution_profile,
                is_root=running_as_root(),
            )
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._turn_owners: dict[str, ClaudeSession] = {}
        self._sessions: list[ClaudeSession] = []
        self._closed = False
        # Provider-agnostic turn-stall coverage (#1741): register this
        # runtime's liveness source so the stall probe can see Claude
        # turns. The registry keeps one slot per provider; a newer runtime
        # replaces this registration and the replaced turns read as "no
        # signal" (fail-closed no-op).
        self._turn_liveness = ClaudeTurnLiveness(self)
        register_turn_liveness("claude", self._turn_liveness)

    def _session_lock(self, session_id: str) -> asyncio.Lock:
        return self._session_locks.setdefault(session_id, asyncio.Lock())

    def _forget_session(self, session: ClaudeSession) -> None:
        """Drop a closed conversation session from the runtime registry."""

        try:
            self._sessions.remove(session)
        except ValueError:
            pass
        # Prune the per-id lock so ``/new`` churn cannot grow the map forever
        # (#1479). A held lock (a turn still admitted on it) or one shared
        # with another live session of the same id is left for a later forget.
        session_id = session._session_id
        if session_id is None:
            return
        lock = self._session_locks.get(session_id)
        if lock is None or lock.locked():
            return
        if any(other._session_id == session_id for other in self._sessions):
            return
        self._session_locks.pop(session_id, None)

    # -- AgentRuntime protocol ---------------------------------------------

    async def start_or_resume(self, request: SessionRequest) -> ClaudeSession:
        if self._closed:
            raise RuntimeError("Claude runtime is closed")
        # In streaming-input mode the real SDK does not emit the initial
        # system frame until the first query is written.  The neutral runtime
        # must return a stable session id before ``send_turn`` can be called,
        # so allocate the UUID here and ask Claude Code to use it rather than
        # waiting for a frame that cannot arrive yet.
        session_id = request.session_id or str(uuid.uuid4())
        session = ClaudeSession(self, session_id)
        if request.memory_environment is not None:
            scoped_state_dir = request.memory_environment.get("CCC_STATE_DIR")
            if isinstance(scoped_state_dir, str) and scoped_state_dir.strip():
                session._contract_state_dirs = (scoped_state_dir.strip(),)
            if request.memory_environment.get("CCC_MEMORY_AUDIENCE") == "shared":
                session._contract_include_default = False
        options = self._build_options(
            request,
            session._handle_permission_request,
            stderr=session._record_stderr,
        )
        if request.session_id is None:
            options.session_id = session_id
        client = self._sdk_client_factory(options)
        await session._start(_LivenessSdkClient(client, session), timeout_seconds=self._session_id_timeout_seconds)
        self._sessions.append(session)
        return session

    async def list_models(self) -> Sequence[ModelInfo]:
        return CURATED_CLAUDE_MODELS

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        unregister_turn_liveness("claude", self._turn_liveness)
        sessions = tuple(self._sessions)
        self._sessions.clear()
        for session in sessions:
            await session.close()
