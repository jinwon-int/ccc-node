"""Telegram-typed bound-method ports of the ``TelegramBot`` mixins (#3138 PR 4).

These two ports describe ``TelegramBot`` methods whose signatures carry
python-telegram-bot types (``Message``, ``Update``). They moved here from
``core.bot_ports`` so that module, which the channel-neutral memory writeback
and Danso recovery flow use, imports nothing from python-telegram-bot; only
the Telegram mixins import this one.
"""

from __future__ import annotations

from typing import Optional, Protocol

from telegram import Message, Update


class ReplySmartFn(Protocol):
    """``BotDeliveryMixin._reply_smart`` as seen by the command and voice mixins."""

    async def __call__(
        self,
        message: Message,
        content: str,
        parse_mode: str = "Markdown",
        force_options: bool = False,
        streamed: bool = False,
        user_id: Optional[int] = None,
    ) -> None: ...


class ProcessUserMessageTextFn(Protocol):
    """``TelegramBot._process_user_message_text`` as seen by delivery and voice."""

    async def __call__(
        self,
        update: Update,
        user_id: int,
        text: str,
        message_source: str = "text",
        voice_input_preview: Optional[str] = None,
        sensitive_log_event: Optional[str] = None,
    ) -> None: ...


__all__ = ["ProcessUserMessageTextFn", "ReplySmartFn"]
