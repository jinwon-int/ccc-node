"""Channel-neutral Danso long-task recovery flow (#1690, #1718, #1880; #3138 PR 4).

Conversation-bound, explicit recovery choices; startup never dispatches work.
The discipline lives here once for every frontend: the evidence-bound offer,
the one-shot claim behind the binding guard, the opt-in restart auto-resume
with its single stale-lock retry, and the shared body of the three choices
(continue / new / view).

A frontend supplies two channel ports:

* :meth:`DansoRecoveryFlowMixin._danso_recovery_notifier` -- where the offer,
  the automatic-resume notices and the choice reports are delivered
  (:class:`DansoRecoveryNotifier`);
* :meth:`DansoRecoveryFlowMixin._continue_danso_recovery` -- how the resumed
  turn is dispatched on that frontend.

The Telegram adapter (``core.bot_danso_recovery.DansoRecoveryMixin``) adds the
inline keyboard, the ``Update``-shaped command/callback/typed-answer handlers
and its ``process_message`` dispatch; the room frontends
(``core.frontend.room_bot.RoomFrontendBot``) deliver through the outbox and
dispatch through their turn path. This module imports nothing from
python-telegram-bot, so the room frontends run without it.

Settings are read from ``self._settings`` on every frontend; ``TelegramBot``
exposes its ``Settings`` (kept in ``_config``) under that name.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import secrets
from typing import TYPE_CHECKING, Any, Mapping, Protocol
from weakref import WeakValueDictionary

from telegram_bot.core.answer_menu import ANSWER_NEEDED_ONE
from telegram_bot.core.bot_ports import ProjectChatPort, SessionManagerPort
from telegram_bot.core.danso_capacity import JOURNAL_NOTIFIED, SESSION_CAPACITY_CODE
from telegram_bot.core.dead_session_recovery import parse_conversation_route
from telegram_bot.core.memory_audience import resolve_memory_audience
from telegram_bot.core.project_chat_types import ChatResponse

if TYPE_CHECKING:
    from telegram_bot.core.danso_recovery import RecoverySnapshot

# Preserve the logger name from before the split: the bridge log format prints
# %(name)s, so the recovery log lines stay byte-identical on every frontend.
logger = logging.getLogger("telegram_bot.core.bot_danso_recovery")
OFFER = 'danso_recovery_offer'
NOTIFIED = 'danso_recovery_notified'
AUTO_RESUMED = 'danso_recovery_auto_resumed'  # journal fingerprint already auto-resumed once

_KST = timezone(timedelta(hours=9))

# [audience.kind, audience.scope] the offer was bound to; None when unresolved.
Route = list[str] | None


class _Report(Protocol):
    """Progress sink shared by the button and typed-answer paths."""

    async def __call__(self, text: str, keyboard_token: str | None = None) -> None: ...


class DansoRecoveryNotifier(Protocol):
    """Where a frontend delivers recovery messages; both raise when undeliverable."""

    async def send(self, chat_id: int, text: str) -> None:
        """A plain notice (the automatic-resume notices)."""
        ...

    async def send_choices(self, chat_id: int, text: str, keyboard_token: str | None) -> None:
        """The offer or a choice report; ``keyboard_token`` asks for the channel's
        choice keyboard bound to that offer token, ``None`` for plain text."""
        ...


# #1718: recovery 제안의 텍스트 모드 — 동일한 세 선택을 콜백 버튼 대신
# 번호 입력으로 답한다. 기본 ON. 버튼으로 되돌리려면
# CCC_TELEGRAM_DANSO_RECOVERY_TEXT=false.
# #2676: answer-needed header right above item 1 → 한데 draws a single-choice card
# (its `N. label` reply is accepted below, like a bare number).
RECOVERY_TEXT_MENU = (
    f'\n\n{ANSWER_NEEDED_ONE}'
    '\n1. 이어서 진행'
    '\n2. 새 작업 시작'
    '\n3. 상태만 확인'
    '\n\n번호로 답해 주세요 (/task_recover 로 이 메뉴를 다시 볼 수 있습니다)'
)
RECOVERY_TEXT_ACTIONS = {'1': 'continue', '2': 'new', '3': 'view'}

# 오너 결정 2026-09-21: 재시작 스캔에서만, 저널이 ready/paused + resume_allowed=true로
# 검증될 때 메뉴 대신 기존 명시적 재개 경로를 자동으로 태운다. 옵트인:
# CCC_TELEGRAM_DANSO_RECOVERY_AUTO_RESUME. 불확실/실패/예산 소진, 실패 후 제안,
# /task_recover 는 그대로 메뉴다.
AUTO_RESUME_STATES = {'ready', 'paused'}
AUTO_RESUME_RETRY_CODE = 'danso_session'  # provider-normalized code of a stale-lock refusal
AUTO_RESUME_RETRY_NOTICE = (
    '자동 재개가 세션 오류로 바로 실패했습니다(모델 요청 없음). 저널이 그대로라 {delay}초 후 1회만 다시 시도합니다.'
)
AUTO_RESUME_NOTICE = (
    '재시작 후 저장된 작업이 재개 가능한 상태({state})로 확인되어 자동으로 이어서 진행합니다 '
    '(CCC_TELEGRAM_DANSO_RECOVERY_AUTO_RESUME). 멈추려면 /stop, 새 작업은 /new.\n'
    '마지막 작업: {task}'
)

# #3171 (owner request 2026-12-15): the post-failure offer may resume on its
# own, opt-in CCC_TELEGRAM_DANSO_RECOVERY_AUTO_RESUME_ON_FAILURE, but only for
# failures where the run stopped by itself. A user /stop (`danso_cancelled`)
# and a cooperative pause (`danso_task_paused`) always keep the menu, as do the
# uncertain states rejected by AUTO_RESUME_STATES/resume_allowed.
AUTO_RESUME_FAILURE_CODES = frozenset({'danso_compaction', 'danso_timeout', 'danso_provider_timeout'})
# Consecutive automatic post-failure resumes without a successful turn in
# between; the next failure falls back to the menu.
AUTO_RESUME_FAILURE_LIMIT = 3
AUTO_RESUME_FAILURE_NOTICE = (
    '작업이 멈췄지만({code}) 저장된 작업이 재개 가능한 상태({state})로 확인되어 '
    '자동으로 이어서 진행합니다 ({count}/{limit}회, '
    'CCC_TELEGRAM_DANSO_RECOVERY_AUTO_RESUME_ON_FAILURE). 멈추려면 /stop, 새 작업은 /new.\n'
    '마지막 작업: {task}'
)

# #3194: a provider 429 that Danso already retried (danso #67 B) and that is a
# short-term rate limit, not an exhausted quota (`provider_rate_limit_retry_after`).
# Resuming right away would hit the same limit, so with the same opt-in the
# post-failure offer shows the menu with a scheduled time and resumes after a
# cooldown — through the same one-shot claim, fingerprint rule and
# AUTO_RESUME_FAILURE_LIMIT as AUTO_RESUME_FAILURE_CODES. A choice, /stop, /new
# or a new message cancels the timer; a restart drops it (process-local).
RATE_LIMIT_FAILURE_CODE = 'danso_provider_rate_limited'
RATE_LIMIT_COOLDOWN_FACTOR = 4
RATE_LIMIT_COOLDOWN_MIN_SECONDS = 300
RATE_LIMIT_COOLDOWN_MAX_SECONDS = 900
RATE_LIMIT_COOLDOWN_NOTE = (
    '\n\n공급자 속도 제한(HTTP 429)으로 멈췄습니다. 약 {minutes}분 뒤({at} KST) 저장된 상태에서 '
    '자동으로 이어서 진행합니다 (CCC_TELEGRAM_DANSO_RECOVERY_AUTO_RESUME_ON_FAILURE). '
    '그 전에 아래에서 고르거나 /stop · /new · 새 메시지를 보내면 예약이 취소됩니다.'
)


def rate_limit_cooldown_seconds(retry_after: int | None) -> int:
    """Wait before resuming a rate-limited long task: a few times what the
    provider asked for (Danso already waited that long three times), at least
    RATE_LIMIT_COOLDOWN_MIN_SECONDS, at most RATE_LIMIT_COOLDOWN_MAX_SECONDS."""
    asked = retry_after if isinstance(retry_after, int) and retry_after > 0 else 0
    return min(max(asked * RATE_LIMIT_COOLDOWN_FACTOR, RATE_LIMIT_COOLDOWN_MIN_SECONDS),
               RATE_LIMIT_COOLDOWN_MAX_SECONDS)


def binding(current: dict[str, Any]) -> dict[str, Any]:
    fields = {'provider', 'session_id', 'new_session', OFFER}
    return {'expected': {k: current[k] for k in fields if k in current},
            'absent_fields': fields - current.keys()}


class DansoRecoveryFlowMixin:
    """The recovery offer/choice discipline shared by every frontend.

    The host provides the collaborators declared below, the access and
    conversation-key helpers, the per-conversation resume epoch, the turn
    queue, and the two channel ports (:meth:`_danso_recovery_notifier`,
    :meth:`_continue_danso_recovery`).
    """

    # The bridge ``Settings`` (``TelegramBot`` exposes its ``_config`` under this name).
    _settings: Any
    _session_manager: SessionManagerPort
    _project_chat: ProjectChatPort
    # Conversation keys whose session this process already resumed/created.
    _runtime_active_sessions: set[Any]

    if TYPE_CHECKING:

        def _active_provider(self) -> str: ...

        def _check_user_access(self, user_id: int) -> bool: ...

        def _conversation_key(self, user_id: int, chat_id: int) -> Any: ...

        def _task_resume_generation(self, session_key: Any) -> int: ...

        def _bump_task_resume_generation(self, session_key: Any) -> int: ...

        async def _enqueue_user_task(self, user_id: Any, run_task: Any, on_overflow: Any) -> bool: ...

    # -- channel ports (each frontend implements them) -------------------------
    def _danso_recovery_notifier(self) -> DansoRecoveryNotifier:
        """Where this frontend delivers recovery messages; may raise when it has no channel."""
        raise NotImplementedError(f'{type(self).__name__} has no Danso recovery notifier')

    async def _continue_danso_recovery(
        self, key: Any, user_id: int, chat_id: int, epoch: int, route: Route,
        current: dict[str, Any], snapshot: RecoverySnapshot, *, auto: bool = False,
    ) -> None:
        """Dispatch the claimed ``continue`` choice as this frontend's turn."""
        raise NotImplementedError(f'{type(self).__name__} cannot continue a Danso recovery')

    # -- settings ---------------------------------------------------------------
    def _danso_recovery_enabled(self) -> bool:
        return (self._active_provider() == 'danso'
                and bool(getattr(self._settings, 'danso_long_task_enabled', False)))

    def _danso_recovery_text_mode(self) -> bool:
        return bool(getattr(self._settings, 'danso_recovery_text_mode', True))

    def _danso_recovery_auto_resume(self) -> bool:
        return bool(getattr(self._settings, 'danso_recovery_auto_resume', False))

    def _danso_recovery_auto_resume_on_failure(self) -> bool:
        return bool(getattr(self._settings, 'danso_recovery_auto_resume_on_failure', False))

    def _danso_failure_auto_resumes(self) -> dict[Any, int]:
        """Per-conversation count of consecutive automatic post-failure resumes (#3171).

        Process-local on purpose: a restart goes through the restart scan,
        which has its own opt-in and per-fingerprint one-shot rule.
        """
        counts: dict[Any, int] | None = self.__dict__.get('_danso_failure_auto_resume_counts')
        if counts is None:
            counts = self.__dict__['_danso_failure_auto_resume_counts'] = {}
        return counts

    def _danso_cooldown_resumes(self) -> dict[Any, asyncio.Task[None]]:
        """Pending #3194 rate-limit resume timers, one per conversation (process-local)."""
        tasks: dict[Any, asyncio.Task[None]] | None = self.__dict__.get('_danso_cooldown_resume_tasks')
        if tasks is None:
            tasks = self.__dict__['_danso_cooldown_resume_tasks'] = {}
        return tasks

    def _cancel_danso_cooldown_resume(self, key: Any) -> None:
        """Drop a scheduled #3194 resume: a choice, /stop, /new or a new message came first."""
        task = self._danso_cooldown_resumes().pop(key, None)
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            logger.info('Danso rate-limit resume cancelled')

    def _schedule_danso_cooldown_resume(
            self, key: Any, user_id: int, chat_id: int, epoch: int, route: Route,
            token: str, delay: int) -> None:
        self._cancel_danso_cooldown_resume(key)

        async def fire() -> None:
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                return
            tasks = self._danso_cooldown_resumes()
            if tasks.get(key) is not asyncio.current_task():
                return
            tasks.pop(key, None)
            try:
                if not self._danso_recovery_guard(key, user_id, chat_id, epoch, route):
                    logger.info('Danso rate-limit resume skipped: conversation moved on')
                    return
                current = await self._session_manager.get_session(key)
                offer = current.get(OFFER)
                if not isinstance(offer, dict) or offer.get('token') != token:
                    logger.info('Danso rate-limit resume skipped: offer answered or replaced')
                    return
                await self._dispatch_danso_cooldown_resume(key, user_id, chat_id)
            except Exception as error:
                logger.warning('Danso rate-limit resume failed: %s', type(error).__name__)

        self._danso_cooldown_resumes()[key] = asyncio.get_running_loop().create_task(
            fire(), name='danso-rate-limit-resume')

    async def _dispatch_danso_cooldown_resume(self, key: Any, user_id: int, chat_id: int) -> None:
        """Run the cooled-down automatic resume. Room frontends override this to
        open a served turn first (their automatic path needs a turn sink)."""
        await self._offer_danso_recovery(
            key, user_id, chat_id, failure_code=RATE_LIMIT_FAILURE_CODE, cooled=True)

    def _danso_recovery_auto_resume_retry_delay(self) -> int:
        try:
            delay = int(getattr(self._settings, 'danso_recovery_auto_resume_retry_delay_seconds', 10))
        except (TypeError, ValueError):
            return 0
        return min(max(delay, 0), 60)

    def _danso_recovery_route(self, user_id: int, chat_id: int) -> Route:
        audience = resolve_memory_audience(self._settings, user_id=user_id, chat_id=chat_id)
        return None if audience is None else [audience.kind, audience.scope]

    def _danso_recovery_guard(
            self, key: Any, user_id: int, chat_id: int, epoch: int, route: Route) -> bool:
        return (self._danso_recovery_enabled() and self._check_user_access(user_id)
                and self._conversation_key(user_id, chat_id) == key
                and self._task_resume_generation(key) == epoch
                and self._danso_recovery_route(user_id, chat_id) == route)

    # -- offers -----------------------------------------------------------------
    def _danso_recovery_menu_lock(self, key: Any) -> asyncio.Lock:
        """One menu at a time per conversation (#3331); an unused lock is dropped."""
        locks: WeakValueDictionary[Any, asyncio.Lock] | None = self.__dict__.get('_danso_recovery_menu_locks')
        if locks is None:
            locks = self.__dict__['_danso_recovery_menu_locks'] = WeakValueDictionary()
        lock = locks.get(key)
        if lock is None:
            lock = locks[key] = asyncio.Lock()
        return lock

    async def _offer_danso_recovery_if_failed(
            self, response: ChatResponse, key: Any, user_id: int, chat_id: int) -> None:
        """#1690: recovery buttons follow a failed Danso turn.

        Called on every interactive input path (normal message, `opt:`
        choice, `/task_resume`) and after every recovery continue, right
        after the failure response is delivered — never instead of it.
        Non-Danso turns offer nothing; a successful turn only resets the
        #3171 consecutive automatic-resume count. `_offer_danso_recovery`
        revalidates the binding. A turn that carries a session notice (#3365)
        delivers it here, with or without long tasks.
        """
        await self._notify_danso_session(response, key, chat_id)
        if not self._danso_recovery_enabled():
            return
        # A newer turn ended: any rate-limit resume still waiting is stale (#3194).
        self._cancel_danso_cooldown_resume(key)
        if response.success:
            self._danso_failure_auto_resumes().pop(key, None)
            return
        # '' (not None) marks the post-failure entry even when the response
        # carries no failure code; such a failure never auto-resumes.
        failure_code = str(getattr(response, 'failure_code', None) or '')
        if failure_code == SESSION_CAPACITY_CODE:
            # #3365: "continue" would be refused again by the same full journal,
            # and the failure text already says to start a new conversation.
            return
        retry_after = None
        if failure_code == 'danso_provider':
            from telegram_bot.core.danso_worker import provider_rate_limit_retry_after
            retry_after = provider_rate_limit_retry_after(getattr(response, 'error', None))
            if retry_after is not None:
                failure_code = RATE_LIMIT_FAILURE_CODE
        await self._offer_danso_recovery(
            key, user_id, chat_id, force=True, failure_code=failure_code, retry_after=retry_after)

    async def _notify_danso_session(self, response: ChatResponse, key: Any, chat_id: int) -> None:
        """Send the turn's session notice once per session (#3365)."""
        notice = getattr(response, 'session_notice', None)
        sid = getattr(response, 'session_id', None)
        if not notice or not sid or not response.success or self._active_provider() != 'danso':
            return
        try:
            current = await self._session_manager.get_session(key)
            if current.get('session_id') != sid or current.get(JOURNAL_NOTIFIED) == sid:
                return
            await self._danso_recovery_notifier().send(chat_id, notice)
            # Only after delivery: a failed send is tried again next turn.
            await self._session_manager.patch_session_if(
                key, expected={'session_id': sid}, updates={JOURNAL_NOTIFIED: sid})
        except Exception as error:
            logger.warning('Danso session notice failed: %s', type(error).__name__)

    def _danso_auto_resume_decision(
            self, key: Any, current: Mapping[str, Any], snapshot: RecoverySnapshot, *, auto: bool,
            failure_code: str | None, retry_after: int | None, cooled: bool,
    ) -> tuple[bool, int]:
        """(resume automatically now, cooldown seconds before a scheduled resume)."""
        if failure_code is not None:
            # #3171: only self-stopped failures, bounded per conversation;
            # #3194: a provider rate limit too, after its cooldown.
            auto_enabled = (self._danso_recovery_auto_resume_on_failure()
                            and (failure_code in AUTO_RESUME_FAILURE_CODES
                                 or failure_code == RATE_LIMIT_FAILURE_CODE)
                            and self._danso_failure_auto_resumes().get(key, 0) < AUTO_RESUME_FAILURE_LIMIT)
        else:
            auto_enabled = auto and self._danso_recovery_auto_resume()
        # One automatic attempt per journal fingerprint: if the resume left the
        # journal byte-identical (immediate crash, restart loop), the next scan
        # falls back to the menu instead of resuming again.
        eligible = (auto_enabled
                    and snapshot.state in AUTO_RESUME_STATES and snapshot.resume_allowed
                    and current.get(AUTO_RESUMED) != snapshot.fingerprint)
        # #3194: a rate limit waits out a cooldown first; the menu carries the
        # scheduled time and the timer re-enters with ``cooled=True``.
        if eligible and failure_code == RATE_LIMIT_FAILURE_CODE and not cooled:
            return False, rate_limit_cooldown_seconds(retry_after)
        return bool(eligible), 0

    async def _offer_danso_recovery(
            self, key: Any, user_id: int, chat_id: int, *, force: bool = False, auto: bool = False,
            failure_code: str | None = None, retry_after: int | None = None, cooled: bool = False,
    ) -> bool:
        """``auto`` is set only by the restart scan; ``failure_code`` only by the
        post-failure entry (#3171). With the matching opt-in on and a
        ready/paused + resume_allowed snapshot either one claims the offer
        through the same one-shot 'continue' path a user choice takes; no
        other state or entry point ever dispatches without an explicit choice.

        #3194: RATE_LIMIT_FAILURE_CODE is eligible like AUTO_RESUME_FAILURE_CODES
        but never right away — the menu goes out with the scheduled time and the
        cooldown timer calls back with ``cooled=True``, which re-runs this whole
        check before it may claim the offer."""
        if not self._danso_recovery_enabled() or not self._check_user_access(user_id):
            return False
        current = await self._session_manager.get_session(key)
        sid = current.get('session_id')
        if current.get('provider') != 'danso' or not sid or current.get('new_session'):
            return False
        epoch = self._task_resume_generation(key)
        route = self._danso_recovery_route(user_id, chat_id)
        try:
            snapshot = await self._project_chat.inspect_danso_recovery(sid, user_id, chat_id)
        except Exception as error:
            logger.info('Danso recovery inspection unavailable: %s', type(error).__name__)
            return False
        if snapshot.state in {'completed', 'not_long_task'}:
            return False
        auto_eligible, cooldown = self._danso_auto_resume_decision(
            key, current, snapshot, auto=auto, failure_code=failure_code,
            retry_after=retry_after, cooled=cooled)
        token = secrets.token_hex(12)
        offer = dict(token=token, session_id=sid, fingerprint=snapshot.fingerprint,
                     user_id=user_id, chat_id=chat_id, route=route)

        def guard() -> bool:
            return self._danso_recovery_guard(key, user_id, chat_id, epoch, route)

        async def save_offer() -> bool:
            saved: bool = guard() and await self._session_manager.patch_session_if(
                key, **binding(current), updates={OFFER: offer}, guard=guard)
            return saved

        # The automatic resume stays outside the menu lock: it runs the whole
        # resumed turn, whose own failure offer comes back here for this key.
        if auto_eligible:
            if not await save_offer():
                return False
            resumed = await self._auto_resume_danso_recovery(
                key, user_id, chat_id, token, epoch, route, snapshot, offer,
                failure_code=failure_code)
            if resumed or failure_code is None:
                return resumed
            # #3171: a failed turn that could not resume automatically still
            # gets the ordinary menu right away instead of nothing.
        # #3331: NOTIFIED is written only after a successful send, so an offer
        # that overlaps one still being sent waits here and then sees its result.
        async with self._danso_recovery_menu_lock(key):
            if not auto_eligible:
                # The menu for this exact journal may already be pending from before the
                # restart (a cooperative pause ends its turn with `danso_task_paused`,
                # which offers immediately). That dedup must not swallow an automatic
                # resume: it suppresses a repeated *menu*, not a different action.
                latest = await self._session_manager.get_session(key)
                if (not force and latest.get(NOTIFIED) == snapshot.fingerprint
                        and isinstance(latest.get(OFFER), dict)
                        and latest[OFFER].get('fingerprint') == snapshot.fingerprint):
                    return False
                # Bound to the session as read before the wait: the save still
                # fails if another offer replaced it in between.
                if not await save_offer():
                    return False
            return await self._deliver_danso_recovery_menu(
                key, user_id, chat_id, epoch, route, snapshot, offer, cooldown)

    async def _deliver_danso_recovery_menu(
        self, key: Any, user_id: int, chat_id: int, epoch: int, route: Route,
        snapshot: RecoverySnapshot, offer: dict[str, Any], cooldown: int,
    ) -> bool:
        """Send the stored offer's menu, then mark it NOTIFIED; the caller holds the menu lock."""
        token = offer['token']
        try:
            offer_text = snapshot.render()
            if cooldown:
                at = datetime.now(_KST) + timedelta(seconds=cooldown)
                offer_text += RATE_LIMIT_COOLDOWN_NOTE.format(
                    minutes=max(1, round(cooldown / 60)), at=at.strftime('%H:%M'))
            if self._danso_recovery_text_mode():
                offer_text += RECOVERY_TEXT_MENU
            await self._danso_recovery_notifier().send_choices(
                chat_id, offer_text, None if self._danso_recovery_text_mode() else token)
        except Exception as error:
            logger.warning('Danso recovery delivery failed: %s', type(error).__name__)
            return False
        await self._session_manager.patch_session_if(
            key, expected={OFFER: offer, 'session_id': offer['session_id'], 'provider': 'danso'},
            updates={NOTIFIED: snapshot.fingerprint},
        )
        if cooldown:
            # Never resume silently: only an offer that reached the owner,
            # with its time on it, gets a timer.
            self._schedule_danso_cooldown_resume(key, user_id, chat_id, epoch, route, token, cooldown)
            logger.info('Danso rate-limit resume scheduled in %ss', cooldown)
        return True

    async def _auto_resume_danso_recovery(
        self, key: Any, user_id: int, chat_id: int, token: str, epoch: int, route: Route,
        snapshot: RecoverySnapshot, offer: dict[str, Any], *, failure_code: str | None = None,
    ) -> bool:
        notifier = self._danso_recovery_notifier()
        marked = await self._session_manager.patch_session_if(
            key, expected={OFFER: offer, 'session_id': offer['session_id'], 'provider': 'danso'},
            updates={AUTO_RESUMED: snapshot.fingerprint},
            guard=lambda: self._danso_recovery_guard(key, user_id, chat_id, epoch, route),
        )
        if not marked:
            return False
        task = snapshot.task[:500] or '요청 요약 없음'
        counts = self._danso_failure_auto_resumes()
        count = counts.get(key, 0) + 1
        if failure_code is None:
            notice = AUTO_RESUME_NOTICE.format(state=snapshot.state, task=task)
        else:
            notice = AUTO_RESUME_FAILURE_NOTICE.format(
                code=failure_code, state=snapshot.state, count=count,
                limit=AUTO_RESUME_FAILURE_LIMIT, task=task)
        try:
            await notifier.send(chat_id, notice)
        except Exception as error:
            # Never resume silently. The offer stays stored, so /task_recover
            # (or the next restart scan) shows the menu instead.
            logger.warning('Danso auto-resume notice failed: %s', type(error).__name__)
            return False
        if failure_code is not None:
            counts[key] = count

        async def report(text: str, keyboard_token: str | None = None) -> None:
            await notifier.send_choices(chat_id, text, keyboard_token)
        await self._apply_danso_recovery_choice(
            key, user_id, chat_id, token, 'continue', epoch, route, report, auto=True)
        return True

    # -- restart scan -------------------------------------------------------------
    async def _recover_danso_tasks(self, application: object | None) -> None:
        # Room frontends have no PTB Application and pass None; the scan never reads it.
        if not self._danso_recovery_enabled():
            return
        try:
            async with asyncio.timeout(10):
                await self._scan_danso_recovery()
        except TimeoutError:
            logger.info('Danso recovery startup budget reached; /task_recover remains available')

    async def _scan_danso_recovery(self) -> None:
        sent = 0
        for raw_key, current in list((await self._session_manager.list_sessions()).items())[:100]:
            if current.get('provider') != 'danso':
                continue
            try:
                key, user_id, chat_id = parse_conversation_route(raw_key)
                # Shared keys without an unambiguous recipient never select a
                # guessed chat. /task_recover remains available in that chat.
                if user_id <= 0 or chat_id == 0 or key != self._conversation_key(user_id, chat_id):
                    continue
                sent += await self._offer_danso_recovery(key, user_id, chat_id, auto=True)
            except Exception as error:
                logger.info('Danso startup recovery skipped: %s', type(error).__name__)
            if sent >= 10:
                break

    # -- choices ------------------------------------------------------------------
    async def _recovery_choice_snapshot(
        self, key: Any, user_id: int, chat_id: int, token: str, epoch: int, route: Route,
    ) -> tuple[dict[str, Any], dict[str, Any], RecoverySnapshot] | None:
        if not self._danso_recovery_guard(key, user_id, chat_id, epoch, route):
            return None
        current = await self._session_manager.get_session(key)
        offer = current.get(OFFER)
        if (not isinstance(offer, dict) or offer.get('token') != token
                or offer.get('user_id') != user_id or offer.get('chat_id') != chat_id
                or offer.get('route') != route or current.get('provider') != 'danso'
                or current.get('new_session') or current.get('session_id') != offer.get('session_id')):
            return None
        snapshot = await self._project_chat.inspect_danso_recovery(
            offer['session_id'], user_id, chat_id)
        if (snapshot.fingerprint != offer.get('fingerprint')
                or not self._danso_recovery_guard(key, user_id, chat_id, epoch, route)):
            return None
        return current, offer, snapshot

    async def _apply_danso_recovery_choice(
        self, key: Any, user_id: int, chat_id: int, token: str, action: str, epoch: int,
        route: Route, report: _Report, *, auto: bool = False,
    ) -> None:
        """버튼 콜백과 타이핑 답변(#1718)의 공용 본문.

        ``report(text, keyboard_token=None)``으로 진행 상황을 전달한다 — 콜백
        경로는 쿼리 편집, 텍스트 경로는 일반 답장. 클레임·가드·디스패치
        규율은 두 입력 경로에서 동일하다.
        """

        # A choice (typed, button or the automatic one) supersedes a pending
        # #3194 rate-limit resume.
        self._cancel_danso_cooldown_resume(key)

        async def run() -> None:
            try:
                found = await self._recovery_choice_snapshot(key, user_id, chat_id, token, epoch, route)
            except Exception:
                found = None
            if found is None:
                await report('작업 상태가 바뀌었거나 만료된 선택입니다. /task_recover 로 다시 확인해 주세요.')
                return
            current, offer, snapshot = found
            if action == 'view':
                await report(snapshot.render(), keyboard_token=token)
                return
            # Claim exactly once, only after queue admission and a fresh read.
            claimed = await self._session_manager.patch_session_if(
                key, **binding(current), remove_fields={OFFER},
                guard=lambda: self._danso_recovery_guard(key, user_id, chat_id, epoch, route),
            )
            if not claimed:
                await report('이미 처리했거나 만료된 선택입니다.')
                return
            if not self._danso_recovery_guard(key, user_id, chat_id, epoch, route):
                return
            if action == 'new':
                changed = await self._start_new_after_recovery(key, user_id, chat_id, route, offer)
                await report(
                    '새 작업을 입력해 주세요. 이전 작업 기록은 보존했습니다.' if changed
                    else '작업 상태가 바뀌었습니다. /task_recover 로 다시 확인해 주세요.')
                return
            await report('선택을 확인했습니다. 저장된 상태에 맞춰 이어서 진행합니다.')
            if not self._danso_recovery_guard(key, user_id, chat_id, epoch, route):
                return
            await self._continue_danso_recovery(
                key, user_id, chat_id, epoch, route, current, snapshot, auto=auto)

        async def overflow() -> None:
            await report('다른 작업을 처리 중입니다. /task_recover 로 다시 확인해 주세요.')
        await self._enqueue_user_task(key, run, overflow)

    async def _start_new_after_recovery(
        self, key: Any, user_id: int, chat_id: int, route: Route, offer: dict[str, Any],
    ) -> bool:
        epoch = self._bump_task_resume_generation(key)
        changed: bool = await self._session_manager.patch_session_if(
            key, expected={'provider': 'danso', 'session_id': offer['session_id']},
            updates={'session_id': None, 'new_session': True}, remove_fields={OFFER, NOTIFIED},
            guard=lambda: self._danso_recovery_guard(key, user_id, chat_id, epoch, route),
        )
        if changed:
            self._runtime_active_sessions.discard(key)
        return changed

    async def _auto_resume_retry_allowed(
        self, key: Any, user_id: int, chat_id: int, epoch: int, route: Route,
        current: Mapping[str, Any], snapshot: RecoverySnapshot, response: ChatResponse,
    ) -> bool:
        delay = self._danso_recovery_auto_resume_retry_delay()
        if (delay <= 0 or response.success
                or getattr(response, 'failure_code', None) != AUTO_RESUME_RETRY_CODE):
            return False
        try:
            await self._danso_recovery_notifier().send(
                chat_id, AUTO_RESUME_RETRY_NOTICE.format(delay=delay))
        except Exception as error:
            logger.warning('Danso auto-resume retry notice failed: %s', type(error).__name__)
            return False
        await asyncio.sleep(delay)
        if not self._danso_recovery_guard(key, user_id, chat_id, epoch, route):
            return False
        live = await self._session_manager.get_session(key)
        if live.get('session_id') != current.get('session_id') or live.get('new_session'):
            return False
        try:
            again = await self._project_chat.inspect_danso_recovery(current['session_id'], user_id, chat_id)
        except Exception as error:
            logger.info('Danso auto-resume retry inspection unavailable: %s', type(error).__name__)
            return False
        # Byte-identical journal proves the failed attempt recorded nothing.
        return (again.fingerprint == snapshot.fingerprint and again.state in AUTO_RESUME_STATES
                and again.resume_allowed)


__all__ = [
    'AUTO_RESUME_FAILURE_CODES',
    'AUTO_RESUME_FAILURE_LIMIT',
    'AUTO_RESUME_FAILURE_NOTICE',
    'AUTO_RESUME_NOTICE',
    'AUTO_RESUME_RETRY_CODE',
    'AUTO_RESUME_RETRY_NOTICE',
    'AUTO_RESUME_STATES',
    'AUTO_RESUMED',
    'DansoRecoveryFlowMixin',
    'DansoRecoveryNotifier',
    'NOTIFIED',
    'OFFER',
    'RATE_LIMIT_COOLDOWN_MAX_SECONDS',
    'RATE_LIMIT_COOLDOWN_MIN_SECONDS',
    'RATE_LIMIT_FAILURE_CODE',
    'RECOVERY_TEXT_ACTIONS',
    'RECOVERY_TEXT_MENU',
    'Route',
    'binding',
    'rate_limit_cooldown_seconds',
]
