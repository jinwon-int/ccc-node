"""Telegram adapter of the Danso long-task recovery flow (#1690, #1718; #3138 PR 4).

The channel-neutral discipline (offer, one-shot claim, binding guard, restart
auto-resume) lives in :mod:`telegram_bot.core.danso_recovery_flow`. This module
adds what only Telegram has: the inline choice keyboard, the ``Update``-shaped
``/task_recover`` command, ``drecover:`` callback and typed ``1``/``2``/``3``
answer, delivery through the PTB application's bot, and the resumed turn's
``process_message`` dispatch with the Telegram callbacks. The flow's constants
are re-exported here for existing importers.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Optional

from telegram import CallbackQuery, Chat, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update, User
from telegram.ext import Application, ContextTypes

from telegram_bot.core.answer_menu import menu_reply_number
from telegram_bot.core.danso_recovery_flow import (  # noqa: F401 (constants re-exported, #3138)
    AUTO_RESUME_NOTICE,
    AUTO_RESUME_RETRY_CODE,
    AUTO_RESUME_RETRY_NOTICE,
    AUTO_RESUME_STATES,
    AUTO_RESUMED,
    NOTIFIED,
    OFFER,
    RECOVERY_TEXT_ACTIONS,
    RECOVERY_TEXT_MENU,
    DansoRecoveryFlowMixin,
    Route,
    binding,
)
from telegram_bot.core.danso_worker import TASK_RESUME_CONTROL
from telegram_bot.core.project_chat_types import ChatResponse, InterimMessageCallback, StatusCallback

if TYPE_CHECKING:
    from telegram_bot.core.agent_runtime import ApprovalDecision, ApprovalRequestEvent
    from telegram_bot.core.agent_runtime import JsonValue as AgentJsonValue
    from telegram_bot.core.danso_recovery import RecoverySnapshot


def keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton('이어서 진행', callback_data=f'drecover:{token}:continue'),
         InlineKeyboardButton('새 작업 시작', callback_data=f'drecover:{token}:new')],
        [InlineKeyboardButton('상태만 확인', callback_data=f'drecover:{token}:view')],
    ])


class _TelegramRecoveryNotifier:
    """``DansoRecoveryNotifier`` over the PTB application's bot."""

    def __init__(self, bot: Any) -> None:
        self._bot = bot

    async def send(self, chat_id: int, text: str) -> None:
        await self._bot.send_message(chat_id=chat_id, text=text)

    async def send_choices(self, chat_id: int, text: str, keyboard_token: str | None) -> None:
        await self._bot.send_message(
            chat_id=chat_id, text=text,
            reply_markup=keyboard(keyboard_token) if keyboard_token else None)


class DansoRecoveryMixin(DansoRecoveryFlowMixin):
    """``TelegramBot``'s recovery handlers; the flow itself is the neutral base."""

    # Provided by the other TelegramBot mixins. This mixin precedes them in
    # TelegramBot's MRO, so mypy needs each declaration to be a subtype of the
    # implementation: the ones with parameters are exact method stubs.
    _require_application: Callable[[], Application[Any, Any, Any, Any, Any, Any]]
    _require_message: Callable[[Update], Message]
    _require_user: Callable[[Update], User]
    _require_chat: Callable[[Update], Chat]
    _require_callback_query: Callable[[Update], CallbackQuery]
    _codex_approval_policy: Callable[[], str]
    _codex_approvals_reviewer: Callable[[], str | None]
    if TYPE_CHECKING:

        async def _check_access(self, update: Update) -> bool: ...

        def _codex_sandbox_policy(self) -> dict[str, AgentJsonValue] | None: ...

        def _make_status_callback(self, bot: Any, chat_id: int) -> StatusCallback: ...

        def _make_interim_send_callback(self, chat_id: int) -> InterimMessageCallback: ...

        async def _codex_approval_callback(
            self, chat_id: int, user_id: int, event: ApprovalRequestEvent, generation: int
        ) -> ApprovalDecision: ...

        async def _send_smart(
            self,
            chat_id: int,
            content: str,
            user_id: Optional[int] = None,
            force_options: bool = False,
            streamed: bool = False,
        ) -> None: ...

    def _danso_recovery_notifier(self) -> _TelegramRecoveryNotifier:
        return _TelegramRecoveryNotifier(self._require_application().bot)

    async def _cmd_task_recover(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._check_access(update):
            return
        user_id, chat_id = self._require_user(update).id, self._require_chat(update).id
        shown = await self._offer_danso_recovery(
            self._conversation_key(user_id, chat_id), user_id, chat_id, force=True,
        )
        if not shown:
            await self._require_message(update).reply_text(
                '현재 복구할 작업이 없거나 실행 중이라 기록을 읽을 수 없습니다. 잠시 후 다시 확인해 주세요.')

    async def _handle_danso_recovery(self, update: Update, data: str) -> None:
        query = self._require_callback_query(update)
        parts = data.split(':')
        if len(parts) != 3 or parts[2] not in {'continue', 'new', 'view'}:
            return
        _, token, action = parts
        user_id, chat_id = self._require_user(update).id, self._require_chat(update).id
        key = self._conversation_key(user_id, chat_id)
        epoch, route = self._task_resume_generation(key), self._danso_recovery_route(user_id, chat_id)

        async def report(text: str, keyboard_token: str | None = None) -> None:
            await query.edit_message_text(
                text, reply_markup=keyboard(keyboard_token) if keyboard_token else None)

        await self._apply_danso_recovery_choice(
            key, user_id, chat_id, token, action, epoch, route, report)

    async def _maybe_answer_danso_recovery_text(
            self, update: Update, user_id: int, text: str | None) -> bool:
        """텍스트 모드(#1718): 대기 중 제안에 1/2/3 한 글자로 답한다.

        기본 ON. 버튼으로 되돌리려면 CCC_TELEGRAM_DANSO_RECOVERY_TEXT=false.
        선택 숫자가 아니면 False를 반환하고 본래대로 일반 턴으로 흘러간다 —
        이때 제안 무효화 규칙도 기존과 동일하게 유지되므로 아무것도
        암묵적으로 답하지 않는다.
        접근 검사는 호출부(_process_user_message_text) 게이트에서 이미
        통과했고, 선택 클레임은 스냅샷 가드가 사용자/채팅/라우트 결합을
        다시 검증한다(버튼 경로와 동일).
        """
        if not self._danso_recovery_text_mode():
            return False
        number = menu_reply_number(text or '')  # bare digits or `N. label` (#2676)
        action = None if number is None else RECOVERY_TEXT_ACTIONS.get(str(number))
        if action is None:
            return False
        chat_id = self._require_chat(update).id
        key = self._conversation_key(user_id, chat_id)
        current = await self._session_manager.get_session(key)
        offer = current.get(OFFER)
        if not isinstance(offer, dict) or not offer.get('token'):
            return False
        epoch, route = self._task_resume_generation(key), self._danso_recovery_route(user_id, chat_id)

        async def report(text: str, keyboard_token: str | None = None) -> None:
            await self._require_message(update).reply_text(text)

        await self._apply_danso_recovery_choice(
            key, user_id, chat_id, offer['token'], action, epoch, route, report)
        return True

    async def _continue_danso_recovery(
        self, key: Any, user_id: int, chat_id: int, epoch: int, route: Route,
        current: dict[str, Any], snapshot: RecoverySnapshot, *, auto: bool = False,
    ) -> None:
        app = self._require_application()
        safe_resume = snapshot.resume_allowed
        prompt = TASK_RESUME_CONTROL if safe_resume else snapshot.continuation()
        def guard() -> bool:
            return self._danso_recovery_guard(key, user_id, chat_id, epoch, route)

        async def dispatch() -> ChatResponse:
            response: ChatResponse = await self._project_chat.process_message(
                user_message=prompt, user_id=user_id, chat_id=chat_id,
                session_id=current['session_id'] if safe_resume else None,
                new_session=not safe_resume, resume_task=safe_resume, dispatch_guard=guard,
                model=current.get('model'), effort=current.get('effort'),
                approval_policy=self._codex_approval_policy(),
                approvals_reviewer=self._codex_approvals_reviewer(),
                sandbox_policy=self._codex_sandbox_policy(), approval_callback=self._codex_approval_callback,
                status_callback=self._make_status_callback(app.bot, chat_id),
                bot=app.bot, notification_bot=app.bot, sensitive_log_event='danso-recovery',
                interim_message_callback=self._make_interim_send_callback(chat_id),
            )
            return response
        response = await dispatch()
        if auto and safe_resume and await self._auto_resume_retry_allowed(
                key, user_id, chat_id, epoch, route, current, snapshot, response):
            # #1880: the forced teardown can leave a stale journal lock for a
            # moment, so the very first resume after restart is refused with a
            # session error before any model request. The journal is unchanged
            # (same fingerprint, still resumable), so one delayed retry of the
            # identical explicit-resume dispatch is safe; a second failure gets
            # the ordinary menu like any other failed automatic resume.
            response = await dispatch()
        # Session identity was persisted by the guarded start recorder before
        # dispatch. Do not overwrite a later /new with a post-turn save.
        await self._send_smart(chat_id, response.content)
        # #3171: the shared post-failure entry (menu, or a bounded automatic
        # resume when opted in); a success resets the consecutive count.
        await self._offer_danso_recovery_if_failed(response, key, user_id, chat_id)
