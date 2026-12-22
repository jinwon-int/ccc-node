"""Back-compatible import shim for the provider-neutral runtime contracts.

The contracts themselves moved to :mod:`telegram_bot.contracts.agent_runtime`
(#1756) so the seam every provider adapter codes against no longer lives inside
``core``, the package that also holds the adapters and the Telegram-facing
orchestration. Nothing about the contracts changed in that move.

This module stays because ``from telegram_bot.core.agent_runtime import ...``
(and the in-package ``from .agent_runtime import ...``) appears throughout the
bridge, and a rename-everything commit would have buried a pure relocation in
call-site churn. Every public name is re-exported by ``import``, not
re-declared, so ``core.agent_runtime.TextDeltaEvent`` and
``contracts.agent_runtime.TextDeltaEvent`` are the *same class object*:
``isinstance`` checks and dataclass identity hold across either import path.

New code should import from ``telegram_bot.contracts``. See
``bridge/contracts/README.md`` for the stability policy.
"""

from __future__ import annotations


# mypy reads the source as the ``telegram_bot`` package (``mypy_path =
# ".github/pythonpath"`` in the repository pyproject.toml, #3004), the same name
# the installed distribution uses, so this re-export is typed directly. An
# earlier ``bridge/``-rooted layout needed a TYPE_CHECKING import under the
# root-relative ``contracts.*`` name to avoid silently degrading to ``Any``.
from telegram_bot.contracts.agent_runtime import (
    AgentEvent,
    AgentRuntime,
    AgentSession,
    ApprovalDecision,
    ApprovalHandler,
    ApprovalRequestEvent,
    ApprovalResolvedEvent,
    AsyncCompletionCapability,
    AsyncCompletionRuntime,
    CompletionEvent,
    DelegatedTaskLifecycleEvent,
    ErrorEvent,
    JsonValue,
    MessageCompletedEvent,
    ModelInfo,
    ReasoningDeltaEvent,
    ResultEvent,
    SessionBrowser,
    SessionHistory,
    SessionHistoryMessage,
    SessionRequest,
    SessionSummary,
    StreamActivityEvent,
    TaskProgressEvent,
    TextDeltaEvent,
    ToolCompletedEvent,
    ToolStartedEvent,
    approval_target_kind,
    deny_approval,
    freeze_json,
)

__all__ = [
    "AgentEvent",
    "AgentRuntime",
    "AgentSession",
    "ApprovalDecision",
    "ApprovalHandler",
    "ApprovalRequestEvent",
    "ApprovalResolvedEvent",
    "AsyncCompletionCapability",
    "AsyncCompletionRuntime",
    "CompletionEvent",
    "DelegatedTaskLifecycleEvent",
    "ErrorEvent",
    "JsonValue",
    "MessageCompletedEvent",
    "ModelInfo",
    "ReasoningDeltaEvent",
    "ResultEvent",
    "SessionBrowser",
    "SessionHistory",
    "SessionHistoryMessage",
    "SessionRequest",
    "SessionSummary",
    "StreamActivityEvent",
    "TaskProgressEvent",
    "TextDeltaEvent",
    "ToolCompletedEvent",
    "ToolStartedEvent",
    "approval_target_kind",
    "deny_approval",
    "freeze_json",
]
