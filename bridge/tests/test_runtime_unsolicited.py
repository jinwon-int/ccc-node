"""Between-turns (unsolicited) frame handling for the Claude runtime adapter.

Assistant output produced outside an active turn — for example the CLI
autonomously continuing after a harness background-task notification — must
be delivered (the retired direct SDK path's unsolicited machinery pinned the
same behavior).  ``ClaudeRuntime`` carries it via the optional
``set_unsolicited_handler`` seam: buffer assistant text between
turns, deliver once on the terminal ResultMessage, keep ownership of an
in-flight autonomous turn when a user turn arrives, and never route mid-turn
frames to the unsolicited handler.

Note on the module name: like ``test_runtime_conformance`` this module drives
the real ``ClaudeRuntime`` over real ``claude_agent_sdk`` frame types, so it
must collect AFTER the project_chat modules that inject spec-less SDK stubs
and after ``test_runtime_conformance``'s purge/re-import — otherwise
``core.claude_runtime`` would bind a different import generation of the SDK
classes than the frames the fakes emit, breaking isinstance routing.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator
import sys
import time
import unittest
import uuid


def _purge_injected_sdk_stubs() -> None:
    """Drop spec-less ``claude_agent_sdk`` stubs left by earlier test modules.

    Same guard as ``test_runtime_conformance``: some project_chat test modules
    inject bare stub modules for ``claude_agent_sdk`` and never restore the
    real package.  This module drives the real ``ClaudeRuntime`` over real SDK
    frame types, so spec-less entries must be evicted before importing.
    """

    for name in [
        module_name
        for module_name in sys.modules
        if module_name == "claude_agent_sdk" or module_name.startswith("claude_agent_sdk.")
    ]:
        if getattr(sys.modules[name], "__spec__", None) is None:
            del sys.modules[name]


_purge_injected_sdk_stubs()

from claude_agent_sdk import (  # noqa: E402 -- must follow the stub purge above
    AssistantMessage,
    ClaudeAgentOptions,
    Message,
    PermissionResultAllow,
    PermissionResultDeny,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TaskNotificationMessage,
    TaskProgressMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    TextBlock,
    ToolPermissionContext,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from telegram_bot.core.agent_runtime import (  # noqa: E402
    AgentEvent,
    ApprovalDecision,
    CompletionEvent,
    DelegatedTaskLifecycleEvent,
    ErrorEvent,
    ResultEvent,
    SessionRequest,
    TextDeltaEvent,
)
from telegram_bot.core.claude_runtime import ClaudeRuntime, ClaudeSession  # noqa: E402
from telegram_bot.core.pending_run import PendingRunProgress  # noqa: E402
from telegram_bot.core.project_chat_turn_consumer import (  # noqa: E402
    TurnEventDirective,
    TurnStreamOutcome,
    consume_turn_stream,
)
from telegram_bot.core.project_chat_turn_state import TurnEventState  # noqa: E402


class ManualClaudeSdkClient:
    """Fake SDK client with manual frame emission plus scripted turns.

    ``query`` consumes the next queued script: ``"answer"`` (the default)
    emits one assistant+result pair for the turn, ``"hang"`` emits nothing so
    the test controls every subsequent frame by hand.
    """

    def __init__(self, options: ClaudeAgentOptions) -> None:
        self.options = options
        self.session_id = (
            options.resume or options.session_id or "claude-unsolicited-session"
        )
        self._initialized = False
        self.queries: list[str] = []
        self.turn_scripts: deque[str] = deque()
        self.interrupts = 0
        self._messages: asyncio.Queue[Message | None] = asyncio.Queue()
        self.disconnect_gate: asyncio.Event | None = None
        self.disconnect_started = asyncio.Event()
        self.disconnected = asyncio.Event()
        self.disconnect_calls = 0
        self.disconnect_cancellations = 0

    # -- manual frame emission ---------------------------------------------

    def emit(self, message: Message) -> None:
        self._messages.put_nowait(message)

    def emit_stream_delta(self, text: str) -> None:
        self.emit(
            StreamEvent(
                uuid=str(uuid.uuid4()),
                session_id=self.session_id,
                event={
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": text},
                },
            )
        )

    def emit_assistant(self, text: str) -> None:
        self.emit(
            AssistantMessage(
                content=[TextBlock(text=text)],
                model="claude-test-model",
                session_id=self.session_id,
            )
        )

    def emit_tool_use(self, tool_id: str, *, parent: str | None = None) -> None:
        self.emit(
            AssistantMessage(
                content=[ToolUseBlock(id=tool_id, name="Bash", input={})],
                model="claude-test-model",
                parent_tool_use_id=parent,
                session_id=self.session_id,
            )
        )

    def emit_tool_result(self, tool_id: str, *, parent: str | None = None) -> None:
        self.emit(
            UserMessage(
                content=[ToolResultBlock(tool_use_id=tool_id, content="ok")],
                parent_tool_use_id=parent,
            )
        )

    def emit_result(
        self,
        *,
        result: str | None = None,
        is_error: bool = False,
        usage: dict[str, int] | None = None,
        total_cost_usd: float | None = None,
    ) -> None:
        self.emit(
            ResultMessage(
                subtype="error_during_execution" if is_error else "success",
                duration_ms=5,
                duration_api_ms=3,
                is_error=is_error,
                num_turns=1,
                session_id=self.session_id,
                result=result,
                usage=usage,
                total_cost_usd=total_cost_usd,
            )
        )

    def emit_rate_limit(self, *, utilization: float = 0.5) -> None:
        self.emit(
            RateLimitEvent(
                rate_limit_info=RateLimitInfo(
                    status="allowed_warning",
                    resets_at=1_900_000_000,
                    rate_limit_type="five_hour",
                    utilization=utilization,
                ),
                uuid=str(uuid.uuid4()),
                session_id=self.session_id,
            )
        )

    def emit_task_started(self, task_id: str, task_type: str) -> None:
        data = {
            "type": "system",
            "subtype": "task_started",
            "task_id": task_id,
            "task_type": task_type,
            "description": task_id,
            "uuid": str(uuid.uuid4()),
            "session_id": self.session_id,
        }
        self.emit(
            TaskStartedMessage(
                subtype="task_started",
                data=data,
                task_id=task_id,
                task_type=task_type,
                description=task_id,
                uuid=data["uuid"],
                session_id=self.session_id,
            )
        )

    def emit_task_updated(
        self,
        task_id: str,
        status: str,
        *,
        expose_status: bool = True,
    ) -> None:
        patch = {"status": status}
        data = {
            "type": "system",
            "subtype": "task_updated",
            "task_id": task_id,
            "patch": patch,
            "session_id": self.session_id,
        }
        self.emit(
            TaskUpdatedMessage(
                subtype="task_updated",
                data=data,
                task_id=task_id,
                patch=patch,
                status=status if expose_status else None,  # type: ignore[arg-type]
                session_id=self.session_id,
            )
        )

    def emit_task_progress(
        self,
        task_id: str,
        *,
        last_tool_name: str | None = None,
        typed: bool = True,
    ) -> None:
        data = {
            "type": "system",
            "subtype": "task_progress",
            "task_id": task_id,
            "description": task_id,
            "usage": {"total_tokens": 10, "tool_uses": 1, "duration_ms": 1000},
            "uuid": str(uuid.uuid4()),
            "session_id": self.session_id,
        }
        if last_tool_name is not None:
            data["last_tool_name"] = last_tool_name
        if not typed:
            self.emit(SystemMessage(subtype="task_progress", data=data))
            return
        self.emit(
            TaskProgressMessage(
                subtype="task_progress",
                data=data,
                task_id=task_id,
                description=task_id,
                usage=data["usage"],
                uuid=data["uuid"],
                session_id=self.session_id,
                last_tool_name=last_tool_name,
            )
        )

    def emit_task_notification(self, task_id: str) -> None:
        data = {
            "type": "system",
            "subtype": "task_notification",
            "task_id": task_id,
            "status": "completed",
            "output_file": "",
            "summary": "done",
            "uuid": str(uuid.uuid4()),
            "session_id": self.session_id,
        }
        self.emit(
            TaskNotificationMessage(
                subtype="task_notification",
                data=data,
                task_id=task_id,
                status="completed",
                output_file="",
                summary="done",
                uuid=data["uuid"],
                session_id=self.session_id,
            )
        )

    def pending_frames(self) -> int:
        return self._messages.qsize()

    # -- SdkClient protocol ------------------------------------------------

    async def connect(self) -> None:
        pass

    async def query(self, prompt: str) -> None:
        if not self._initialized:
            self._initialized = True
            self.emit(
                SystemMessage(
                    subtype="init",
                    data={"session_id": self.session_id, "cwd": "/workspace"},
                )
            )
        self.queries.append(prompt)
        script = self.turn_scripts.popleft() if self.turn_scripts else "answer"
        if script == "answer":
            self.emit_assistant("turn answer")
            self.emit_result(result="turn answer")
        elif script == "hang":
            pass  # the test emits this turn's frames (if any) by hand
        elif script == "background":
            tool_id = "toolu-background"
            self.emit(
                AssistantMessage(
                    content=[
                        ToolUseBlock(
                            id=tool_id,
                            name="Bash",
                            input={"command": "validate", "run_in_background": True},
                        )
                    ],
                    model="claude-test-model",
                    session_id=self.session_id,
                )
            )
            self.emit(
                UserMessage(
                    content=[
                        ToolResultBlock(
                            tool_use_id=tool_id,
                            content=[
                                {
                                    "type": "text",
                                    "text": "Command running in background with ID: bg-42",
                                }
                            ],
                            is_error=False,
                        )
                    ]
                )
            )
            self.emit_assistant("validation started")
            self.emit_result(result="validation started")

    async def receive_messages(self) -> AsyncIterator[Message]:
        while True:
            message = await self._messages.get()
            if message is None:
                return
            yield message

    async def interrupt(self) -> None:
        self.interrupts += 1

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.disconnect_started.set()
        try:
            if self.disconnect_gate is not None:
                await self.disconnect_gate.wait()
        except asyncio.CancelledError:
            self.disconnect_cancellations += 1
            raise
        self._messages.put_nowait(None)
        self.disconnected.set()


async def _collect(stream: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [event async for event in stream]


async def _wait_until(predicate, *, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition was not reached in time")
        await asyncio.sleep(0.001)


class ClaudeRuntimeUnsolicitedTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.clients: list[ManualClaudeSdkClient] = []

        def factory(options: ClaudeAgentOptions) -> ManualClaudeSdkClient:
            client = ManualClaudeSdkClient(options)
            self.clients.append(client)
            return client

        self.runtime = ClaudeRuntime(sdk_client_factory=factory)
        self.addAsyncCleanup(self.runtime.close)
        self.delivered: list[tuple[str, str | None]] = []
        self.delivered_event = asyncio.Event()

    async def _handler(self, text: str, session_id: str | None) -> None:
        self.delivered.append((text, session_id))
        self.delivered_event.set()

    async def _start_session(self) -> tuple[ClaudeSession, ManualClaudeSdkClient]:
        session = await self.runtime.start_or_resume(
            SessionRequest(working_directory="/workspace")
        )
        return session, self.clients[-1]

    async def _drain(self, client: ManualClaudeSdkClient) -> None:
        """Wait until the reader task consumed every emitted frame."""

        await _wait_until(lambda: client.pending_frames() == 0)
        # The final frame may still be mid-routing after the queue empties;
        # yield a few times so its (synchronous) routing completes.
        for _ in range(5):
            await asyncio.sleep(0)

    async def test_closed_session_disconnects_and_leaves_runtime_registry(self) -> None:
        session, client = await self._start_session()

        self.assertIn(session, self.runtime._sessions)
        await session.close()

        self.assertEqual(client.disconnect_calls, 1)
        self.assertNotIn(session, self.runtime._sessions)
        await session.close()
        self.assertEqual(client.disconnect_calls, 1)

    # -- between-turns delivery --------------------------------------------

    async def test_between_turns_output_is_delivered_then_turns_still_work(self) -> None:
        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)

        # Autonomous assistant+result pair with NO active turn: the text is
        # buffered and delivered once, on the terminal ResultMessage (the
        # result carries no text of its own, proving accumulation).
        client.emit_assistant("background report")
        client.emit_result(result=None)
        await asyncio.wait_for(self.delivered_event.wait(), timeout=2.0)
        self.assertEqual(self.delivered, [("background report", client.session_id)])

        # A normal turn afterwards still streams through send_turn.
        events = await _collect(session.send_turn("hello"))
        texts = [event.text for event in events if isinstance(event, TextDeltaEvent)]
        self.assertEqual(texts, ["turn answer"])
        self.assertIsInstance(events[-1], CompletionEvent)
        self.assertEqual(len(self.delivered), 1)

    async def test_background_bash_is_tracked_until_terminal_notification(self) -> None:
        session, client = await self._start_session()
        client.turn_scripts.append("background")

        await _collect(session.send_turn("run validation"))
        count, oldest = session.background_workload_snapshot(
            asyncio.get_running_loop().time()
        )
        self.assertEqual(count, 1)
        self.assertGreaterEqual(oldest, 0.0)

        client.emit(
            UserMessage(
                content=(
                    "<task-notification><task-id>bg-42</task-id>"
                    "<status>completed</status><summary>green</summary>"
                    "</task-notification>"
                )
            )
        )
        await _wait_until(
            lambda: session.background_workload_snapshot(
                asyncio.get_running_loop().time()
            )[0]
            == 0
        )
        self.assertEqual(
            session.background_workload_snapshot(asyncio.get_running_loop().time()),
            (0, 0.0),
        )

    async def test_recent_background_task_count_is_per_task(self) -> None:
        """#2291: the guard's age cap applies per task, not to the oldest."""

        session, client = await self._start_session()
        client.turn_scripts.append("background")
        await _collect(session.send_turn("run validation"))
        now = asyncio.get_running_loop().time()
        self.assertEqual(session.recent_background_task_count(now, 60.0), 1)

        # A second, much older task: only the fresh one is within the cap.
        session._background_tasks["bg-forgotten"] = now - 25 * 60 * 60
        self.assertEqual(session.recent_background_task_count(now, 24 * 60 * 60), 1)
        self.assertEqual(session.background_workload_snapshot(now)[0], 2)

    async def test_typed_task_updates_release_only_terminal_background_work(self) -> None:
        session, client = await self._start_session()
        for task_id in ("completed", "killed", "running"):
            client.emit_task_started(task_id, "local_bash")
        await self._drain(client)
        self.assertEqual(
            session.background_workload_snapshot(asyncio.get_running_loop().time())[0],
            3,
        )

        client.emit_task_updated("completed", "completed")
        client.emit_task_updated("killed", "killed")
        client.emit_task_updated("running", "running")
        await self._drain(client)
        self.assertEqual(
            session.background_workload_snapshot(asyncio.get_running_loop().time())[0],
            1,
        )

        # TaskNotificationMessage.status is terminal-only, so notification
        # release does not need a second status allowlist.
        client.emit_task_notification("running")
        await self._drain(client)
        self.assertEqual(
            session.background_workload_snapshot(asyncio.get_running_loop().time()),
            (0, 0.0),
        )

    async def test_patch_only_terminal_update_releases_background_work(self) -> None:
        session, client = await self._start_session()
        client.emit_task_started("patch-only", "local_bash")
        client.emit_task_updated("patch-only", "completed", expose_status=False)
        await self._drain(client)

        self.assertEqual(
            session.background_workload_snapshot(asyncio.get_running_loop().time()),
            (0, 0.0),
        )

    async def test_terminal_and_roster_levels_block_delayed_start_resurrection(
        self,
    ) -> None:
        session, client = await self._start_session()

        # A terminal edge can overtake a buffered start after reconnect/replay.
        client.emit_task_notification("terminal-first")
        client.emit_task_started("terminal-first", "local_bash")
        client.emit(
            SystemMessage(
                subtype="background_tasks_changed",
                data={
                    "tasks": [
                        {"task_id": "terminal-first", "task_type": "local_bash"}
                    ]
                },
            )
        )
        await self._drain(client)
        self.assertEqual(
            session.background_workload_snapshot(asyncio.get_running_loop().time()),
            (0, 0.0),
        )

        # A level-triggered empty roster is also terminal evidence for an id it
        # removed; a delayed duplicate start must not re-add it.
        client.emit_task_started("roster-removed", "local_bash")
        await self._drain(client)
        self.assertEqual(
            session.background_workload_snapshot(asyncio.get_running_loop().time())[0],
            1,
        )
        client.emit(SystemMessage(subtype="background_tasks_changed", data={"tasks": []}))
        client.emit_task_started("roster-removed", "local_bash")
        await self._drain(client)
        self.assertEqual(
            session.background_workload_snapshot(asyncio.get_running_loop().time()),
            (0, 0.0),
        )

    async def test_terminal_ids_survive_more_than_1024_replayed_completions(
        self,
    ) -> None:
        session, client = await self._start_session()

        client.emit_task_notification("old-terminal")
        for index in range(1025):
            client.emit_task_notification(f"newer-terminal-{index}")
        client.emit_task_started("old-terminal", "local_bash")
        await self._drain(client)

        self.assertEqual(
            session.background_workload_snapshot(asyncio.get_running_loop().time()),
            (0, 0.0),
        )

    async def test_generic_system_task_frames_remain_a_compatibility_fallback(
        self,
    ) -> None:
        session, client = await self._start_session()
        client.emit(
            SystemMessage(
                subtype="task_started",
                data={"task_id": "generic-task", "task_type": "local_bash"},
            )
        )
        client.emit(
            SystemMessage(
                subtype="task_updated",
                data={
                    "task_id": "generic-task",
                    "patch": {"status": "completed"},
                },
            )
        )
        await self._drain(client)

        self.assertEqual(
            session.background_workload_snapshot(asyncio.get_running_loop().time()),
            (0, 0.0),
        )

    async def test_background_task_ids_use_one_bounded_normalization_rule(self) -> None:
        session, client = await self._start_session()
        for task_id in ("   ", "bad/id", "x" * 257):
            client.emit_task_started(task_id, "local_bash")
        client.emit_task_started("  valid-id  ", "local_bash")
        await self._drain(client)
        self.assertEqual(set(session._background_tasks), {"valid-id"})

        client.emit_task_notification("valid-id")
        await self._drain(client)
        self.assertEqual(
            session.background_workload_snapshot(asyncio.get_running_loop().time()),
            (0, 0.0),
        )

    async def test_background_roster_preserves_retained_and_adopts_unseen_shells(
        self,
    ) -> None:
        session, client = await self._start_session()
        client.emit_task_started("retained", "local_bash")
        await self._drain(client)
        retained_started = session._background_tasks["retained"]

        client.emit(
            SystemMessage(
                subtype="background_tasks_changed",
                data={
                    "tasks": [
                        {
                            "task_id": "retained",
                            "task_type": "local_bash",
                            "description": "retained shell",
                        },
                        {
                            "task_id": "adopted",
                            "task_type": "local_bash",
                            "description": "unseen shell",
                        },
                        {
                            "task_id": "delegated",
                            "task_type": "local_agent",
                            "description": "delegated run",
                        },
                    ]
                },
            )
        )
        await self._drain(client)

        self.assertEqual(set(session._background_tasks), {"retained", "adopted"})
        self.assertEqual(session._background_tasks["retained"], retained_started)
        self.assertGreater(session._background_tasks["adopted"], retained_started)

        client.emit(
            SystemMessage(
                subtype="background_tasks_changed",
                data={"tasks": []},
            )
        )
        await self._drain(client)
        self.assertEqual(
            session.background_workload_snapshot(asyncio.get_running_loop().time()),
            (0, 0.0),
        )

    async def test_malformed_background_roster_does_not_clear_tracked_work(self) -> None:
        session, client = await self._start_session()
        client.emit_task_started("genuine-shell", "local_bash")
        await self._drain(client)

        client.emit(
            SystemMessage(
                subtype="background_tasks_changed",
                data={"task_ids": []},
            )
        )
        client.emit(
            SystemMessage(
                subtype="background_tasks_changed",
                data={"tasks": [{"task_id": "missing-type"}]},
            )
        )
        client.emit(
            SystemMessage(
                subtype="background_tasks_changed",
                data={"tasks": [{"task_id": "   ", "task_type": "local_bash"}]},
            )
        )
        client.emit(
            SystemMessage(
                subtype="background_tasks_changed",
                data={
                    "tasks": [
                        {"task_id": "x" * 257, "task_type": "local_bash"}
                    ]
                },
            )
        )
        await self._drain(client)
        self.assertEqual(
            session.background_workload_snapshot(asyncio.get_running_loop().time())[0],
            1,
        )

    async def test_result_text_wins_over_buffered_assistant_text(self) -> None:
        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)

        client.emit_stream_delta("partial ")
        client.emit_assistant("interim text")
        client.emit_result(result="final background text")
        await asyncio.wait_for(self.delivered_event.wait(), timeout=2.0)

        # Mirrors the direct path: ``msg.result or joined assistant texts``,
        # and stream partials are never delivered on the unsolicited route.
        self.assertEqual(
            self.delivered, [("final background text", client.session_id)]
        )

    async def test_mid_turn_frames_are_not_routed_to_the_handler(self) -> None:
        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)

        events = await _collect(session.send_turn("hello"))

        texts = [event.text for event in events if isinstance(event, TextDeltaEvent)]
        self.assertEqual(texts, ["turn answer"])
        await self._drain(client)
        self.assertEqual(self.delivered, [])

    async def test_delegated_run_keeps_exact_approval_route_across_intermediate_result(
        self,
    ) -> None:
        """#804: one result may end a model turn while delegated work keeps the run live.

        The locked Agent SDK deliberately keeps its control channel open when
        a local agent/workflow outlives that result.  Reproduce the production
        ordering with many intervening tool cycles, then ask for the identical
        permission again during the delegated continuation.
        """

        session, client = await self._start_session()
        client.turn_scripts.append("hang")
        approvals: list[str] = []

        async def allow(request) -> ApprovalDecision:
            approvals.append(request.request_id)
            return ApprovalDecision.ALLOW

        events_task = asyncio.create_task(
            _collect(session.send_turn("long orchestration", approval_handler=allow))
        )
        await _wait_until(lambda: client.queries == ["long orchestration"])
        client.emit_task_started("delegated-1", "local_agent")
        client.emit_task_started("workflow-completed", "local_workflow")
        client.emit_task_started("workflow-killed", "local_workflow")
        client.emit_task_updated("workflow-completed", "running")
        client.emit_task_updated("workflow-killed", "running")
        # A background shell roster is a separate level-triggered stream. Its
        # empty set must not release delegated-run completion deferral.
        client.emit(
            SystemMessage(
                subtype="background_tasks_changed",
                data={"tasks": []},
            )
        )
        await self._drain(client)

        can_use_tool = client.options.can_use_tool
        self.assertIsNotNone(can_use_tool)
        assert can_use_tool is not None
        early = await can_use_tool(
            "Bash",
            {"command": "same-command"},
            ToolPermissionContext(tool_use_id="approval-early", title="run command"),
        )
        self.assertIsInstance(early, PermissionResultAllow)

        # Tool count and payload size are not route lifetimes.  These frames
        # intentionally add pressure without changing the live run owner.
        for index in range(64):
            tool_id = f"toolu-pressure-{index}"
            client.emit(
                AssistantMessage(
                    content=[
                        ToolUseBlock(
                            id=tool_id,
                            name="Read",
                            input={"file_path": f"fixture-{index}"},
                        )
                    ],
                    model="claude-test-model",
                    session_id=client.session_id,
                )
            )
            client.emit(
                UserMessage(
                    content=[
                        ToolResultBlock(
                            tool_use_id=tool_id,
                            content="ok",
                            is_error=False,
                        )
                    ]
                )
            )

        # This result ends the current model turn, not the SDK run: the local
        # agent is still in flight and will wake a continuation turn.
        client.emit_result(result="delegated work still running")
        await self._drain(client)
        late = await can_use_tool(
            "Bash",
            {"command": "same-command"},
            ToolPermissionContext(tool_use_id="approval-late", title="run command"),
        )

        self.assertIsInstance(late, PermissionResultAllow)
        self.assertFalse(events_task.done())
        self.assertEqual(approvals, ["approval-early", "approval-late"])

        client.emit_task_notification("delegated-1")
        client.emit_task_updated("workflow-completed", "completed")
        client.emit_task_updated("workflow-killed", "killed")
        client.emit_assistant("all delegated work finished")
        client.emit_result(result="all delegated work finished")
        events = await asyncio.wait_for(events_task, timeout=2.0)

        self.assertEqual(
            [event.text for event in events if isinstance(event, TextDeltaEvent)],
            ["all delegated work finished"],
        )
        self.assertIsInstance(events[-1], CompletionEvent)

    async def test_delegated_lifecycle_events_expose_only_aggregate_state(self) -> None:
        session, client = await self._start_session()
        client.turn_scripts.append("hang")
        events_task = asyncio.create_task(
            _collect(session.send_turn("body-free delegated lifecycle"))
        )
        await _wait_until(lambda: client.queries == ["body-free delegated lifecycle"])

        secret_task_id = "private-task-identifier"
        client.emit_task_started(secret_task_id, "local_agent")
        client.emit_task_updated(secret_task_id, "running")
        client.emit_result(result="intermediate result")
        await self._drain(client)
        self.assertFalse(events_task.done())

        client.emit_task_notification(secret_task_id)
        client.emit_assistant("delegated answer")
        client.emit_result(result="delegated answer")
        events = await asyncio.wait_for(events_task, timeout=2.0)

        lifecycle = [
            event for event in events if isinstance(event, DelegatedTaskLifecycleEvent)
        ]
        self.assertEqual(
            [(event.active_count, event.activity) for event in lifecycle],
            [(1, "started"), (1, "updated"), (0, "terminal")],
        )
        self.assertGreaterEqual(lifecycle[0].oldest_age_seconds or 0.0, 0.0)
        self.assertIsNone(lifecycle[-1].oldest_age_seconds)
        self.assertNotIn(secret_task_id, " ".join(map(repr, lifecycle)))
        self.assertIsInstance(events[-1], CompletionEvent)

    async def test_terminal_before_start_does_not_reopen_delegated_work(self) -> None:
        session, client = await self._start_session()
        client.turn_scripts.append("hang")
        events_task = asyncio.create_task(
            _collect(session.send_turn("terminal frames were replayed first"))
        )
        await _wait_until(
            lambda: client.queries == ["terminal frames were replayed first"]
        )

        client.emit_task_notification("typed-agent")
        client.emit_task_updated("typed-workflow", "completed")
        client.emit(
            SystemMessage(
                subtype="task_notification",
                data={"task_id": "generic-agent", "status": "completed"},
            )
        )
        client.emit(
            SystemMessage(
                subtype="task_updated",
                data={
                    "task_id": "generic-workflow",
                    "patch": {"status": "killed"},
                },
            )
        )

        client.emit_task_started("typed-agent", "local_agent")
        client.emit_task_started("typed-workflow", "local_workflow")
        client.emit(
            SystemMessage(
                subtype="task_started",
                data={"task_id": "generic-agent", "task_type": "local_agent"},
            )
        )
        client.emit(
            SystemMessage(
                subtype="task_started",
                data={
                    "task_id": "generic-workflow",
                    "task_type": "local_workflow",
                },
            )
        )
        client.emit_result(result="replayed delegated work is already terminal")

        events = await asyncio.wait_for(events_task, timeout=2.0)
        self.assertIsInstance(events[-1], CompletionEvent)

    async def test_permission_callback_is_not_rebound_across_turn_generation(self) -> None:
        """A callback admitted by turn A must fail closed after turn B takes over."""

        session, client = await self._start_session()
        client.turn_scripts.extend(("hang", "hang"))
        first_started = asyncio.Event()
        release_first = asyncio.Event()

        async def delayed_allow(_request) -> ApprovalDecision:
            first_started.set()
            await release_first.wait()
            return ApprovalDecision.ALLOW

        first_turn = asyncio.create_task(
            _collect(session.send_turn("turn-a", approval_handler=delayed_allow))
        )
        await _wait_until(lambda: client.queries == ["turn-a"])
        can_use_tool = client.options.can_use_tool
        self.assertIsNotNone(can_use_tool)
        assert can_use_tool is not None
        stale_callback = asyncio.create_task(
            can_use_tool(
                "Bash",
                {"command": "turn-a-command"},
                ToolPermissionContext(tool_use_id="turn-a-approval"),
            )
        )
        await asyncio.wait_for(first_started.wait(), timeout=2.0)

        client.emit_result(result="turn a complete")
        await asyncio.wait_for(first_turn, timeout=2.0)

        async def current_allow(_request) -> ApprovalDecision:
            return ApprovalDecision.ALLOW

        second_turn = asyncio.create_task(
            _collect(session.send_turn("turn-b", approval_handler=current_allow))
        )
        await _wait_until(lambda: client.queries == ["turn-a", "turn-b"])
        release_first.set()
        stale = await asyncio.wait_for(stale_callback, timeout=2.0)
        current = await can_use_tool(
            "Bash",
            {"command": "turn-b-command"},
            ToolPermissionContext(tool_use_id="turn-b-approval"),
        )

        self.assertIsInstance(stale, PermissionResultDeny)
        self.assertIsInstance(current, PermissionResultAllow)
        client.emit_result(result="turn b complete")
        await asyncio.wait_for(second_turn, timeout=2.0)

        after_completion = await can_use_tool(
            "Bash",
            {"command": "late-command"},
            ToolPermissionContext(tool_use_id="after-completion"),
        )
        self.assertIsInstance(after_completion, PermissionResultDeny)
        self.assertEqual(
            after_completion.message,
            "No active turn accepts approval requests; start a new user turn and retry",
        )

    async def test_long_lived_task_types_do_not_hold_approval_route_open(self) -> None:
        """Teammates/monitors are not bounded run-completion evidence."""

        session, client = await self._start_session()
        client.turn_scripts.append("hang")
        turn = asyncio.create_task(_collect(session.send_turn("team orchestration")))
        await _wait_until(lambda: client.queries == ["team orchestration"])
        client.emit_task_started("teammate-1", "teammate")
        client.emit_result(result="interactive run complete")
        events = await asyncio.wait_for(turn, timeout=2.0)

        self.assertIsInstance(events[-1], CompletionEvent)
        can_use_tool = client.options.can_use_tool
        self.assertIsNotNone(can_use_tool)
        assert can_use_tool is not None
        late = await can_use_tool(
            "Bash",
            {"command": "late-command"},
            ToolPermissionContext(tool_use_id="after-teammate-result"),
        )
        self.assertIsInstance(late, PermissionResultDeny)

    async def test_without_handler_frames_are_dropped_and_turns_unaffected(self) -> None:
        session, client = await self._start_session()

        client.emit_assistant("orphaned background text")
        client.emit_result(result=None)
        await self._drain(client)

        events = await _collect(session.send_turn("hello"))
        texts = [event.text for event in events if isinstance(event, TextDeltaEvent)]
        self.assertEqual(texts, ["turn answer"])

    async def test_handler_failure_never_breaks_the_reader_or_later_turns(self) -> None:
        session, client = await self._start_session()

        async def broken(text: str, session_id: str | None) -> None:
            raise RuntimeError("delivery route exploded")

        session.set_unsolicited_handler(broken)
        client.emit_assistant("background report")
        client.emit_result(result=None)
        await self._drain(client)

        events = await _collect(session.send_turn("hello"))
        texts = [event.text for event in events if isinstance(event, TextDeltaEvent)]
        self.assertEqual(texts, ["turn answer"])

        # Registration is replaceable: the next autonomous turn delivers.
        session.set_unsolicited_handler(self._handler)
        client.emit_assistant("second report")
        client.emit_result(result=None)
        await asyncio.wait_for(self.delivered_event.wait(), timeout=2.0)
        self.assertEqual(self.delivered, [("second report", client.session_id)])

    # -- autonomous turn route lifecycle (#2122) ----------------------------

    async def test_lifecycle_brackets_each_autonomous_turn_once(self) -> None:
        session, client = await self._start_session()
        phases: list[tuple[str, str | None, int]] = []

        async def lifecycle(phase: str, session_id: str | None) -> None:
            phases.append((phase, session_id, len(self.delivered)))

        session.set_unsolicited_lifecycle(lifecycle)
        session.set_unsolicited_handler(self._handler)

        client.emit_assistant("first chunk")
        client.emit_assistant("second chunk")
        client.emit_result(result=None)
        await asyncio.wait_for(self.delivered_event.wait(), timeout=2.0)
        await self._drain(client)

        # "start" before anything is delivered, exactly one "end" after it.
        self.assertEqual(
            phases,
            [("start", client.session_id, 0), ("end", client.session_id, 1)],
        )

        # A normal user turn never touches the autonomous lifecycle.
        await _collect(session.send_turn("hello"))
        self.assertEqual(len(phases), 2)

    async def test_lifecycle_failure_never_breaks_delivery(self) -> None:
        session, client = await self._start_session()

        async def broken(phase: str, session_id: str | None) -> None:
            raise RuntimeError("route file exploded")

        session.set_unsolicited_lifecycle(broken)
        session.set_unsolicited_handler(self._handler)
        client.emit_assistant("background report")
        client.emit_result(result=None)
        await asyncio.wait_for(self.delivered_event.wait(), timeout=2.0)
        self.assertEqual(self.delivered, [("background report", client.session_id)])
        self.assertFalse(session._unsolicited_route_open)

    async def test_abandoned_turn_swallow_emits_no_unpaired_end(self) -> None:
        session, client = await self._start_session()
        phases: list[str] = []

        async def lifecycle(phase: str, session_id: str | None) -> None:
            phases.append(phase)

        session.set_unsolicited_lifecycle(lifecycle)
        client.turn_scripts.append("hang")
        iterator = session.send_turn("will be abandoned").__aiter__()
        first_event = asyncio.create_task(iterator.__anext__())
        await _wait_until(lambda: client.queries == ["will be abandoned"])
        first_event.cancel()
        await asyncio.gather(first_event, return_exceptions=True)

        client.emit_assistant("late answer")
        client.emit_result(result="late answer")
        await self._drain(client)
        self.assertEqual(phases, [])

    async def test_approval_in_autonomous_turn_is_denied_with_its_own_reason(self) -> None:
        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)
        can_use_tool = client.options.can_use_tool

        client.emit_assistant("autonomous progress")
        await _wait_until(lambda: session._unsolicited_inflight)
        with self.assertLogs("telegram_bot.core.claude_runtime", level="INFO") as logs:
            decision = await can_use_tool(
                "Bash",
                {"command": "autonomous-command"},
                ToolPermissionContext(tool_use_id="autonomous-approval"),
            )
        self.assertIsInstance(decision, PermissionResultDeny)
        self.assertIn("Autonomous between-turns continuation", decision.message)
        self.assertTrue(any("turn=autonomous" in line for line in logs.output))

        client.emit_result(result=None)
        await asyncio.wait_for(self.delivered_event.wait(), timeout=2.0)
        after = await can_use_tool(
            "Bash",
            {"command": "idle-command"},
            ToolPermissionContext(tool_use_id="idle-approval"),
        )
        self.assertIsInstance(after, PermissionResultDeny)
        self.assertEqual(
            after.message,
            "No active turn accepts approval requests; start a new user turn and retry",
        )

    async def test_autonomous_turn_inflight_spans_the_autonomous_turn(self) -> None:
        """#2291: the session-guard busy seam follows the autonomous turn window."""

        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)
        self.assertFalse(session.autonomous_turn_inflight())

        client.emit_assistant("autonomous progress")
        await _wait_until(lambda: session.autonomous_turn_inflight())

        client.emit_result(result=None)
        await asyncio.wait_for(self.delivered_event.wait(), timeout=2.0)
        self.assertFalse(session.autonomous_turn_inflight())

    async def test_autonomous_turn_inflight_clears_when_the_reader_dies(self) -> None:
        """#2291: a dead reader cannot pin its session as busy forever."""

        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)
        client.emit_assistant("autonomous progress")
        await _wait_until(lambda: session.autonomous_turn_inflight())
        self.assertTrue(session.provider_reader_alive())

        client.emit(None)  # stream ends mid autonomous turn, no ResultMessage
        await _wait_until(lambda: not session.provider_reader_alive())
        self.assertTrue(session._unsolicited_inflight)
        self.assertFalse(session.autonomous_turn_inflight())

    async def test_autonomous_workload_snapshot_reports_the_turn_with_its_age(self) -> None:
        """#2305: restart gating sees the autonomous turn, aged from its first frame."""

        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)
        loop = asyncio.get_running_loop()
        self.assertEqual(session.autonomous_workload_snapshot(loop.time()), (0, 0.0))

        before = loop.time()
        client.emit_assistant("autonomous progress")
        await _wait_until(lambda: session.autonomous_turn_inflight())
        count, age = session.autonomous_workload_snapshot(loop.time() + 30.0)
        self.assertEqual(count, 1)
        self.assertGreaterEqual(age, 30.0)
        self.assertLessEqual(age, 30.0 + (loop.time() - before))

        client.emit_result(result=None)
        await asyncio.wait_for(self.delivered_event.wait(), timeout=2.0)
        self.assertEqual(session.autonomous_workload_snapshot(loop.time()), (0, 0.0))
        self.assertIsNone(session._unsolicited_started_at)

    async def test_autonomous_workload_snapshot_clears_when_the_reader_dies(self) -> None:
        """#2305: a dead reader must not pin restart gating busy forever."""

        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)
        client.emit_assistant("autonomous progress")
        await _wait_until(lambda: session.autonomous_turn_inflight())

        client.emit(None)
        await _wait_until(lambda: not session.provider_reader_alive())
        loop = asyncio.get_running_loop()
        self.assertEqual(session.autonomous_workload_snapshot(loop.time()), (0, 0.0))

    # -- ownership across interleaved turns --------------------------------

    async def test_inflight_autonomous_turn_keeps_frames_when_user_turn_arrives(
        self,
    ) -> None:
        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)

        # The autonomous turn establishes ownership before any user turn.
        client.emit_assistant("autonomous progress")
        await _wait_until(lambda: session._unsolicited_inflight)

        # A user turn is submitted mid-autonomous-turn; its own frames are
        # controlled by hand ("hang" script).
        client.turn_scripts.append("hang")
        turn_task = asyncio.create_task(_collect(session.send_turn("user turn")))
        await _wait_until(lambda: client.queries == ["user turn"])

        # The autonomous turn's terminal result arrives AFTER the user turn
        # was submitted — the user turn must not steal it. The adapter cannot
        # yet tell this two-result shape from a CLI-merged single result
        # (#2440), so the result is parked until the user turn's own first
        # frame proves the shape: nothing is delivered yet, and the user turn
        # is still open.
        client.emit_result(result=None)
        await _wait_until(lambda: session._held_result is not None)
        self.assertEqual(self.delivered, [])
        self.assertFalse(turn_task.done())
        self.assertFalse(session._unsolicited_inflight)

        # Only now do the user turn's frames arrive, and they belong to it;
        # the parked autonomous result is delivered first, on its own route.
        client.emit_assistant("user answer")
        await asyncio.wait_for(self.delivered_event.wait(), timeout=2.0)
        self.assertEqual(self.delivered, [("autonomous progress", client.session_id)])
        self.assertIsNone(session._held_result)
        client.emit_result(result="user answer")
        events = await asyncio.wait_for(turn_task, timeout=2.0)
        texts = [event.text for event in events if isinstance(event, TextDeltaEvent)]
        self.assertEqual(texts, ["user answer"])
        self.assertIsInstance(events[-1], CompletionEvent)
        self.assertEqual(len(self.delivered), 1)

    async def test_user_turn_merged_into_autonomous_turn_completes_on_grace(
        self,
    ) -> None:
        """#2440: one ResultMessage ends both turns when the CLI coalesced them.

        Observed 2026-10-21 on a Matrix owner node: a task-notification
        continuation was running when
        the owner's message arrived; the CLI merged that prompt into the
        running turn and emitted a single terminal frame, which the adapter
        attributed to the autonomous turn — the user turn then waited forever.
        """

        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)
        session._merged_turn_grace_seconds = 0.05

        client.emit_assistant("autonomous progress")
        await _wait_until(lambda: session._unsolicited_inflight)

        client.turn_scripts.append("hang")
        turn_task = asyncio.create_task(_collect(session.send_turn("owner question")))
        await _wait_until(lambda: client.queries == ["owner question"])

        # The CLI answers the merged prompt inside the same turn and ends it
        # with one result. No further frame ever follows.
        client.emit_assistant("merged answer")
        client.emit_result(result="merged answer")

        events = await asyncio.wait_for(turn_task, timeout=2.0)
        self.assertIsInstance(events[-1], CompletionEvent)
        result_payloads = [
            event.result for event in events if isinstance(event, ResultEvent)
        ]
        self.assertEqual([payload["result"] for payload in result_payloads], ["merged answer"])
        # The answer reached the user turn, not the autonomous route: no
        # double delivery and no orphaned request.
        self.assertEqual(self.delivered, [])
        self.assertIsNone(session._held_result)
        self.assertIsNone(session._active_turn)
        self.assertFalse(session._unsolicited_inflight)

        # The session is healthy afterwards: a plain turn still round-trips.
        events = await asyncio.wait_for(_collect(session.send_turn("next")), timeout=2.0)
        self.assertIsInstance(events[-1], CompletionEvent)
        self.assertEqual(self.delivered, [])

    async def _consume_behind_autonomous_run(
        self,
        session: ClaudeSession,
        *,
        admission_timeout_seconds: float,
        silent_stall_seconds: float = 0.0,
    ) -> tuple[TurnStreamOutcome, list[AgentEvent]]:
        """Drive a user turn through the same consumer the bridge uses."""

        state = TurnEventState()
        seen: list[AgentEvent] = []

        async def on_event(event: AgentEvent, now: float) -> TurnEventDirective:
            if not state.admitted:
                state.mark_admitted()
            state.observe(event, observed_at=now)
            seen.append(event)
            return TurnEventDirective.CONTINUE

        async def interrupt(_outcome: TurnStreamOutcome) -> None:
            await session.interrupt()

        outcome = await consume_turn_stream(
            session.send_turn("owner question"),
            state=state,
            has_text=lambda: False,
            on_event=on_event,
            interrupt=interrupt,
            abort_stalled_turn=None,
            admission_timeout_seconds=admission_timeout_seconds,
            approval_stall_seconds=0.0,
            terminal_stall_seconds=0.0,
            silent_stall_seconds=silent_stall_seconds,
            interrupt_timeout_seconds=1.0,
            pending_run_probe=session.pending_run_progress,
        )
        return outcome, seen

    async def test_merged_run_longer_than_admission_bound_is_not_interrupted(
        self,
    ) -> None:
        """#3274: the CLI is working on the merged prompt; do not kill it."""

        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)
        session._merged_turn_grace_seconds = 0.05
        client.emit_assistant("autonomous progress")
        client.emit_tool_use("tool-1")
        await _wait_until(lambda: session._unsolicited_open_tools == {"tool-1"})

        client.turn_scripts.append("hang")
        turn = asyncio.create_task(
            self._consume_behind_autonomous_run(
                session, admission_timeout_seconds=0.1, silent_stall_seconds=0.1
            )
        )
        await _wait_until(lambda: client.queries == ["owner question"])
        await asyncio.sleep(0.35)  # several admission bounds, one silent tool
        self.assertFalse(turn.done())
        self.assertEqual(client.interrupts, 0)

        client.emit_tool_result("tool-1")
        client.emit_assistant("merged answer")
        client.emit_result(result="merged answer")
        outcome, seen = await asyncio.wait_for(turn, timeout=2.0)
        self.assertIs(outcome, TurnStreamOutcome.COMPLETED)
        self.assertIsInstance(seen[-1], CompletionEvent)
        self.assertEqual(client.interrupts, 0)
        self.assertEqual(self.delivered, [])

    async def test_answer_queued_as_the_admission_wait_expires_is_delivered(
        self,
    ) -> None:
        """#3274: the grace completes the turn just before its wait expires."""

        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)
        session._merged_turn_grace_seconds = 0.15
        ask = session.pending_run_progress
        stalls = 0

        def ask_then_stall() -> PendingRunProgress | None:
            nonlocal stalls
            if session._held_result is not None and not stalls:
                stalls += 1
                # Blocks the loop once the wait is re-armed, so the grace timer
                # and the later wait timer come due in the same loop pass.
                asyncio.get_running_loop().call_soon(time.sleep, 0.2)
            return ask()

        session.pending_run_progress = ask_then_stall
        client.emit_assistant("autonomous progress")
        await _wait_until(lambda: session._unsolicited_inflight)
        client.turn_scripts.append("hang")
        turn = asyncio.create_task(
            self._consume_behind_autonomous_run(session, admission_timeout_seconds=0.1)
        )
        await _wait_until(lambda: client.queries == ["owner question"])
        client.emit_result(result="merged answer")
        outcome, seen = await asyncio.wait_for(turn, timeout=2.0)
        self.assertEqual(stalls, 1)
        self.assertIs(outcome, TurnStreamOutcome.COMPLETED)
        self.assertIsInstance(seen[-1], CompletionEvent)
        self.assertEqual(client.interrupts, 0)

    async def test_autonomous_run_gone_quiet_still_hits_a_bound(self) -> None:
        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)
        client.emit_assistant("autonomous progress")
        await _wait_until(lambda: session._unsolicited_inflight)
        client.turn_scripts.append("hang")
        outcome, seen = await asyncio.wait_for(
            self._consume_behind_autonomous_run(
                session, admission_timeout_seconds=0.03, silent_stall_seconds=0.12
            ),
            timeout=2.0,
        )
        self.assertIs(outcome, TurnStreamOutcome.ADMISSION_TIMEOUT)
        self.assertEqual(seen, [])
        self.assertEqual(client.interrupts, 1)

    async def test_pending_run_progress_follows_the_autonomous_run(self) -> None:
        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)
        self.assertIsNone(session.pending_run_progress())

        client.emit_assistant("autonomous progress")
        await _wait_until(lambda: session._unsolicited_inflight)
        assert session._last_activity is not None
        session._last_activity -= 100
        progress = session.pending_run_progress()
        assert progress is not None
        self.assertTrue(progress.running)
        self.assertGreaterEqual(progress.quiet_seconds, 100)

        # A running tool produces no frames; it is work, not silence.
        client.emit_tool_use("tool-1")
        await _wait_until(lambda: session._unsolicited_open_tools == {"tool-1"})
        session._last_activity -= 100
        progress = session.pending_run_progress()
        assert progress is not None
        self.assertEqual((progress.running, progress.quiet_seconds), (True, 0.0))
        # A sub-agent's own tools belong to the main-thread tool that runs it.
        client.emit_tool_use("nested", parent="tool-1")
        await self._drain(client)
        self.assertEqual(session._unsolicited_open_tools, {"tool-1"})
        client.emit_tool_result("tool-1")
        await _wait_until(lambda: not session._unsolicited_open_tools)

        # The parked result still counts as running until its grace decides.
        client.turn_scripts.append("hang")
        turn_task = asyncio.create_task(_collect(session.send_turn("owner question")))
        await _wait_until(lambda: client.queries == ["owner question"])
        client.emit_result(result="merged answer")
        await _wait_until(lambda: session._held_result is not None)
        progress = session.pending_run_progress()
        assert progress is not None
        self.assertEqual((progress.running, progress.quiet_seconds), (True, 0.0))

        # The admission bound counts from the end of the park, not of the run.
        assert session._unsolicited_ended_at is not None
        session._unsolicited_ended_at -= 100
        client.emit_assistant("user answer")
        await _wait_until(lambda: session._held_result is None)
        progress = session.pending_run_progress()
        assert progress is not None
        self.assertFalse(progress.running)
        self.assertLess(progress.quiet_seconds, 50)
        client.emit_result(result="user answer")
        await asyncio.wait_for(turn_task, timeout=2.0)

    async def test_pending_run_progress_is_unknown_when_the_reader_dies(self) -> None:
        session, client = await self._start_session()
        client.emit_assistant("autonomous progress")
        await _wait_until(lambda: session._unsolicited_inflight)
        client.emit(None)
        await _wait_until(lambda: not session.provider_reader_alive())
        self.assertIsNone(session.pending_run_progress())

    async def test_merged_result_lifecycle_end_precedes_the_park(self) -> None:
        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)
        session._merged_turn_grace_seconds = 0.05
        phases: list[str] = []

        async def lifecycle(phase: str, session_id: str | None) -> None:
            phases.append(phase)

        session.set_unsolicited_lifecycle(lifecycle)

        client.emit_assistant("autonomous progress")
        await _wait_until(lambda: session._unsolicited_inflight)
        client.turn_scripts.append("hang")
        turn_task = asyncio.create_task(_collect(session.send_turn("owner question")))
        await _wait_until(lambda: client.queries == ["owner question"])
        client.emit_result(result="merged answer")
        # The autonomous window closes as soon as its terminal frame arrives;
        # the park only decides who receives the frame.
        await _wait_until(lambda: phases == ["start", "end"])
        self.assertIsNotNone(session._held_result)
        events = await asyncio.wait_for(turn_task, timeout=2.0)
        self.assertIsInstance(events[-1], CompletionEvent)
        self.assertEqual(phases, ["start", "end"])
        self.assertFalse(session._unsolicited_route_open)

    async def test_parked_result_is_delivered_when_the_waiter_gave_up(self) -> None:
        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)
        session._merged_turn_grace_seconds = 0.05

        client.emit_assistant("autonomous progress")
        await _wait_until(lambda: session._unsolicited_inflight)
        client.turn_scripts.append("hang")
        iterator = session.send_turn("owner question").__aiter__()
        first_event = asyncio.create_task(iterator.__anext__())
        await _wait_until(lambda: client.queries == ["owner question"])
        client.emit_result(result=None)
        await _wait_until(lambda: session._held_result is not None)

        # The waiter is cancelled (stall release) while the result is parked:
        # there is no turn left to complete, but the autonomous answer must
        # not vanish with it.
        first_event.cancel()
        await asyncio.gather(first_event, return_exceptions=True)
        await asyncio.wait_for(self.delivered_event.wait(), timeout=2.0)
        self.assertEqual(self.delivered, [("autonomous progress", client.session_id)])
        self.assertIsNone(session._held_result)

    async def test_parked_result_waits_for_delegated_work_instead_of_completing(
        self,
    ) -> None:
        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)
        session._merged_turn_grace_seconds = 0.05

        client.emit_assistant("autonomous progress")
        await _wait_until(lambda: session._unsolicited_inflight)
        client.turn_scripts.append("hang")
        turn_task = asyncio.create_task(_collect(session.send_turn("owner question")))
        await _wait_until(lambda: client.queries == ["owner question"])
        # The merged turn delegated bounded work before its intermediate
        # result; the run-ending result only comes once that work settles.
        client.emit_task_started("agent-1", "local_agent")
        await _wait_until(
            lambda: session._active_turn is not None
            and "agent-1" in session._active_turn.result_deferring_tasks
        )
        client.emit_result(result="intermediate")
        await _wait_until(lambda: session._held_result is not None)
        await asyncio.sleep(0.15)
        # Grace expired, but the turn stays open for its delegated work.
        self.assertIsNone(session._held_result)
        self.assertFalse(turn_task.done())
        self.assertEqual(self.delivered, [])

        client.emit_task_notification("agent-1")
        client.emit_assistant("final answer")
        client.emit_result(result="final answer")
        events = await asyncio.wait_for(turn_task, timeout=2.0)
        self.assertIsInstance(events[-1], CompletionEvent)
        texts = [event.text for event in events if isinstance(event, TextDeltaEvent)]
        self.assertEqual(texts, ["final answer"])
        self.assertEqual(self.delivered, [])

    async def test_delegated_task_progress_refreshes_a_deferred_turn(self) -> None:
        """#2895: a sub-agent working after the run's result must count as activity.

        Without ``task_progress`` frames the deferred turn emits nothing for
        minutes, so the heartbeat reads "no update" while the sub-agent works.
        """
        session, client = await self._start_session()
        client.turn_scripts.append("hang")
        turn_task = asyncio.create_task(_collect(session.send_turn("owner question")))
        await _wait_until(lambda: client.queries == ["owner question"])
        client.emit_task_started("agent-1", "local_agent")
        await _wait_until(
            lambda: session._active_turn is not None
            and "agent-1" in session._active_turn.result_deferring_tasks
        )
        client.emit_assistant("answer while the review runs")
        client.emit_result(result="answer while the review runs")
        client.emit_task_progress("agent-1", last_tool_name="Bash")
        client.emit_task_progress("agent-1", last_tool_name="Read", typed=False)
        client.emit_task_progress("agent-1")
        client.emit_task_notification("agent-1")
        client.emit_assistant("final answer")
        client.emit_result(result="final answer")
        events = await asyncio.wait_for(turn_task, timeout=2.0)

        delegated = [event for event in events if isinstance(event, DelegatedTaskLifecycleEvent)]
        self.assertEqual(
            [event.activity for event in delegated],
            ["started", "updated", "updated", "updated", "terminal"],
        )
        self.assertEqual(
            [event.last_tool_name for event in delegated if event.activity == "updated"],
            ["Bash", "Read", None],
        )
        self.assertEqual([event.active_count for event in delegated], [1, 1, 1, 1, 0])

    async def test_progress_for_an_untracked_task_is_ignored(self) -> None:
        session, client = await self._start_session()
        client.turn_scripts.append("hang")
        turn_task = asyncio.create_task(_collect(session.send_turn("owner question")))
        await _wait_until(lambda: client.queries == ["owner question"])
        client.emit_task_progress("never-started", last_tool_name="Bash")
        client.emit_assistant("done")
        client.emit_result(result="done")
        events = await asyncio.wait_for(turn_task, timeout=2.0)
        self.assertFalse(any(isinstance(event, DelegatedTaskLifecycleEvent) for event in events))

    async def test_parked_result_is_delivered_when_the_reader_dies(self) -> None:
        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)
        session._merged_turn_grace_seconds = 5.0

        client.emit_assistant("autonomous progress")
        await _wait_until(lambda: session._unsolicited_inflight)
        client.turn_scripts.append("hang")
        turn_task = asyncio.create_task(_collect(session.send_turn("owner question")))
        await _wait_until(lambda: client.queries == ["owner question"])
        client.emit_result(result=None)
        await _wait_until(lambda: session._held_result is not None)

        # The transport stream ends while the result is parked: the user turn
        # fails like any other connection loss, and the parked autonomous
        # answer still reaches its route instead of dying with the stream.
        client.emit(None)
        events = await asyncio.wait_for(turn_task, timeout=2.0)
        self.assertIsInstance(events[-1], ErrorEvent)
        self.assertEqual(events[-1].code, "claude_connection_failed")
        await asyncio.wait_for(self.delivered_event.wait(), timeout=2.0)
        self.assertEqual(self.delivered, [("autonomous progress", client.session_id)])
        self.assertIsNone(session._held_result)

    async def test_closing_the_session_cancels_a_parked_result(self) -> None:
        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)
        session._merged_turn_grace_seconds = 0.05

        client.emit_assistant("autonomous progress")
        await _wait_until(lambda: session._unsolicited_inflight)
        client.turn_scripts.append("hang")
        turn_task = asyncio.create_task(_collect(session.send_turn("owner question")))
        await _wait_until(lambda: client.queries == ["owner question"])
        client.emit_result(result="merged answer")
        await _wait_until(lambda: session._held_result is not None)
        timer = session._held_result.timer

        await session.close()
        events = await asyncio.wait_for(turn_task, timeout=2.0)
        # Exactly one terminal event, the close's own, reached the turn.
        terminal = [
            event for event in events if isinstance(event, (CompletionEvent, ErrorEvent))
        ]
        self.assertEqual(len(terminal), 1)
        self.assertIsInstance(terminal[0], ErrorEvent)
        self.assertEqual(terminal[0].code, "claude_runtime_closed")
        self.assertIsNone(session._held_result)
        await asyncio.sleep(0.1)
        self.assertTrue(timer is None or timer.cancelled() or timer.done())
        self.assertEqual(self.delivered, [])

    async def test_abandoned_turn_frames_are_swallowed_not_redelivered(self) -> None:
        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)

        client.turn_scripts.append("hang")
        iterator = session.send_turn("will be abandoned").__aiter__()
        first_event = asyncio.create_task(iterator.__anext__())
        await _wait_until(lambda: client.queries == ["will be abandoned"])
        first_event.cancel()
        await asyncio.gather(first_event, return_exceptions=True)

        # The abandoned turn's late frames must be discarded through its
        # terminal result (the adapter counterpart of stall_swallow_result)…
        client.emit_assistant("late answer")
        client.emit_result(result="late answer")
        await self._drain(client)
        self.assertEqual(self.delivered, [])

        # …while a genuinely new autonomous turn afterwards still delivers.
        client.emit_assistant("fresh background report")
        client.emit_result(result=None)
        await asyncio.wait_for(self.delivered_event.wait(), timeout=2.0)
        self.assertEqual(
            self.delivered, [("fresh background report", client.session_id)]
        )

    async def test_abandon_after_deferred_result_delivers_continuation(self) -> None:
        """A turn abandoned while its result waits on delegated work owes no
        late frame: the continuation run is a new answer and must deliver."""

        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)

        client.turn_scripts.append("hang")
        turn_task = asyncio.create_task(_collect(session.send_turn("orchestrate")))
        await _wait_until(lambda: client.queries == ["orchestrate"])
        client.emit_task_started("agent-1", "local_agent")
        client.emit_assistant("started the background agent")
        client.emit_result(result="started the background agent")
        await self._drain(client)
        active = session._active_turn
        self.assertIsNotNone(active)
        assert active is not None
        self.assertFalse(active.finished)

        # The frontend drops the turn (client reconnect, stall, cancel) while
        # the result is deferred.
        turn_task.cancel()
        await asyncio.gather(turn_task, return_exceptions=True)
        self.assertFalse(session._unsolicited_discard)

        # The delegated work ends and the CLI runs the continuation: the final
        # report reaches the owner instead of being swallowed.
        client.emit_task_notification("agent-1")
        client.emit_assistant("final report after the background agent")
        client.emit_result(result=None)
        await asyncio.wait_for(self.delivered_event.wait(), timeout=2.0)
        self.assertEqual(
            self.delivered,
            [("final report after the background agent", client.session_id)],
        )

    async def test_abandon_mid_continuation_still_swallows_its_result(self) -> None:
        """After a deferred result, frames of the continuation reopen the run:
        abandoning then must still swallow that run's late result."""

        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)

        client.turn_scripts.append("hang")
        turn_task = asyncio.create_task(_collect(session.send_turn("orchestrate")))
        await _wait_until(lambda: client.queries == ["orchestrate"])
        client.emit_task_started("agent-1", "local_agent")
        client.emit_result(result="waiting on the agent")
        client.emit_task_notification("agent-1")
        client.emit_assistant("continuation already streaming")
        await self._drain(client)

        turn_task.cancel()
        await asyncio.gather(turn_task, return_exceptions=True)
        self.assertTrue(session._unsolicited_discard)

        client.emit_assistant("rest of the continuation")
        client.emit_result(result="continuation already streaming")
        await self._drain(client)
        self.assertEqual(self.delivered, [])
        self.assertFalse(session._unsolicited_discard)

    async def test_discard_clears_when_abandoned_result_reaches_next_turn(self) -> None:
        """An abandoned run's result that lands on the next user turn ends the
        discard window, so a later autonomous answer is not swallowed."""

        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)

        client.turn_scripts.append("hang")
        iterator = session.send_turn("will be abandoned").__aiter__()
        first_event = asyncio.create_task(iterator.__anext__())
        await _wait_until(lambda: client.queries == ["will be abandoned"])
        first_event.cancel()
        await asyncio.gather(first_event, return_exceptions=True)
        self.assertTrue(session._unsolicited_discard)

        client.turn_scripts.append("hang")
        next_turn = asyncio.create_task(_collect(session.send_turn("next question")))
        await _wait_until(
            lambda: client.queries == ["will be abandoned", "next question"]
        )
        # The CLI merged both prompts into one run; its single result reaches
        # the active (second) turn and completes it.
        client.emit_assistant("merged answer")
        client.emit_result(result="merged answer")
        events = await asyncio.wait_for(next_turn, timeout=2.0)
        self.assertIsInstance(events[-1], CompletionEvent)
        self.assertFalse(session._unsolicited_discard)

        client.emit_assistant("later background report")
        client.emit_result(result=None)
        await asyncio.wait_for(self.delivered_event.wait(), timeout=2.0)
        self.assertEqual(
            self.delivered, [("later background report", client.session_id)]
        )

    async def test_abort_stalled_waiter_closes_owner_and_rotates_shared_lock(
        self,
    ) -> None:
        """#625: a waiter on another resumed session must not inherit the
        first session's permanently held turn lock after recovery."""

        owner, owner_client = await self._start_session()
        owner_client.turn_scripts.append("hang")
        owner_task = asyncio.create_task(_collect(owner.send_turn("owner")))
        await _wait_until(lambda: owner_client.queries == ["owner"])

        waiter = await self.runtime.start_or_resume(
            SessionRequest(
                working_directory="/workspace", session_id=owner.session_id
            )
        )
        waiter_client = self.clients[-1]
        waiter_task = asyncio.create_task(_collect(waiter.send_turn("waiter")))
        await asyncio.sleep(0.01)
        self.assertEqual(waiter_client.queries, [])

        await waiter.interrupt()
        waiter_task.cancel()
        await asyncio.gather(waiter_task, return_exceptions=True)
        await waiter.abort_stalled_turn()
        owner_events = await asyncio.wait_for(owner_task, timeout=2.0)

        self.assertEqual(owner_client.interrupts, 1)
        self.assertIsInstance(owner_events[-1], ErrorEvent)
        self.assertEqual(waiter_client.queries, [])

        recovered = await self.runtime.start_or_resume(
            SessionRequest(
                working_directory="/workspace", session_id=owner.session_id
            )
        )
        recovered_client = self.clients[-1]
        recovered_events = await asyncio.wait_for(
            _collect(recovered.send_turn("recovered")), timeout=2.0
        )
        self.assertEqual(recovered_client.queries, ["recovered"])
        self.assertIsInstance(recovered_events[-1], CompletionEvent)

    async def test_abort_timeout_keeps_disconnects_alive_and_rotates_lock(
        self,
    ) -> None:
        """#691: the caller's short abort timeout must not cancel either
        SDK disconnect or leave the shared lock poisoned."""

        owner, owner_client = await self._start_session()
        owner_client.turn_scripts.append("hang")
        owner_task = asyncio.create_task(_collect(owner.send_turn("owner")))
        await _wait_until(lambda: owner_client.queries == ["owner"])

        waiter = await self.runtime.start_or_resume(
            SessionRequest(
                working_directory="/workspace", session_id=owner.session_id
            )
        )
        waiter_client = self.clients[-1]
        waiter_task = asyncio.create_task(_collect(waiter.send_turn("waiter")))
        await asyncio.sleep(0.01)
        self.assertEqual(waiter_client.queries, [])

        owner_client.disconnect_gate = asyncio.Event()
        waiter_client.disconnect_gate = asyncio.Event()
        owner_lock = owner._turn_lock

        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(waiter.abort_stalled_turn(), timeout=0.01)

        await asyncio.wait_for(owner_client.disconnect_started.wait(), timeout=2.0)
        await asyncio.wait_for(waiter_client.disconnect_started.wait(), timeout=2.0)
        self.assertEqual(owner_client.disconnect_cancellations, 0)
        self.assertEqual(waiter_client.disconnect_cancellations, 0)
        self.assertIsNot(self.runtime._session_locks[owner.session_id], owner_lock)
        self.assertNotIn(owner.session_id, self.runtime._turn_owners)

        owner_client.disconnect_gate.set()
        waiter_client.disconnect_gate.set()
        await asyncio.gather(owner.close(), waiter.close())
        owner_events = await asyncio.wait_for(owner_task, timeout=2.0)
        waiter_outcome = await asyncio.wait_for(
            asyncio.gather(waiter_task, return_exceptions=True), timeout=2.0
        )
        self.assertIsInstance(owner_events[-1], ErrorEvent)
        self.assertIsInstance(waiter_outcome[0], RuntimeError)
        self.assertEqual(waiter_client.queries, [])
        self.assertEqual(owner_client.disconnect_calls, 1)
        self.assertEqual(waiter_client.disconnect_calls, 1)
        self.assertTrue(owner_client.disconnected.is_set())
        self.assertTrue(waiter_client.disconnected.is_set())

        recovered = await self.runtime.start_or_resume(
            SessionRequest(
                working_directory="/workspace", session_id=owner.session_id
            )
        )
        recovered_client = self.clients[-1]
        recovered_events = await asyncio.wait_for(
            _collect(recovered.send_turn("recovered")), timeout=2.0
        )
        self.assertEqual(recovered_client.queries, ["recovered"])
        self.assertIsInstance(recovered_events[-1], CompletionEvent)

    # -- raw SDK frame observation seam (#584 C-1 follow-up) ---------------

    async def test_frame_observer_sees_turn_unsolicited_and_rate_limit_frames(
        self,
    ) -> None:
        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)
        frames: list[Message] = []
        session.set_sdk_frame_observer(frames.append)

        # Turn flow: the scripted assistant+result frames must be observed
        # while the turn's normalized event stream stays intact.
        events = await _collect(session.send_turn("hello"))
        texts = [event.text for event in events if isinstance(event, TextDeltaEvent)]
        self.assertEqual(texts, ["turn answer"])

        # Between-turns flow: rate-limit and unsolicited frames observed too.
        client.emit_rate_limit()
        client.emit_assistant("background report")
        client.emit_result(result=None)
        await asyncio.wait_for(self.delivered_event.wait(), timeout=2.0)
        await self._drain(client)

        self.assertEqual(
            [type(frame).__name__ for frame in frames],
            [
                "SystemMessage",  # first-query session initialization
                "AssistantMessage",  # turn flow
                "ResultMessage",  # turn terminal
                "RateLimitEvent",  # account-level, no owning turn
                "AssistantMessage",  # unsolicited flow
                "ResultMessage",  # unsolicited terminal
            ],
        )
        # Observation-only: unsolicited delivery still happened exactly once.
        self.assertEqual(self.delivered, [("background report", client.session_id)])

    async def test_broken_frame_observer_never_affects_turns_or_delivery(
        self,
    ) -> None:
        session, client = await self._start_session()
        session.set_unsolicited_handler(self._handler)

        def broken_observer(_message: Message) -> None:
            raise RuntimeError("observer exploded")

        session.set_sdk_frame_observer(broken_observer)

        events = await _collect(session.send_turn("hello"))
        texts = [event.text for event in events if isinstance(event, TextDeltaEvent)]
        self.assertEqual(texts, ["turn answer"])
        self.assertIsInstance(events[-1], CompletionEvent)

        client.emit_rate_limit()
        client.emit_assistant("background report")
        client.emit_result(result=None)
        await asyncio.wait_for(self.delivered_event.wait(), timeout=2.0)
        self.assertEqual(self.delivered, [("background report", client.session_id)])


if __name__ == "__main__":
    unittest.main()
