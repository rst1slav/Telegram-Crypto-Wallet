import time as _time
from typing import Any, Awaitable, Callable

from aiogram import Bot, Dispatcher
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, InlineQuery,
    Message, TelegramObject,
)

from app.bot import pending_state
from app.bot.keyboards import SUPPORT_URL
from app.localization import DEFAULT_LANG, set_current_lang
from app.localization import t
from app.bot.handlers.cheques import router as cheques_router
from app.bot.handlers.history import router as history_router
from app.bot.handlers.profile import router as profile_router
from app.bot.handlers.invoices import router as invoices_router
from app.bot.handlers.p2p import router as p2p_router
from app.bot.handlers.p2p_ads import router as p2p_ads_router
from app.bot.handlers.p2p_market import router as p2p_market_router
from app.bot.handlers.p2p_settings import router as p2p_settings_router
from app.bot.handlers.p2p_trades import router as p2p_trades_router
from app.bot.handlers.settings import router as settings_router
from app.bot.handlers.subscriptions import router as subs_router
from app.bot.handlers.swap import router as swap_router
from app.bot.handlers.tasks import router as tasks_router
from app.bot.handlers.topics import (
    PrivateOnlyMiddleware, ThreadContextMiddleware, TopicRecoveryMiddleware,
    router as topics_router,
)
from app.bot.handlers.transactions import router as tx_router
from app.config import get_settings


_lang_cache: dict[int, tuple[str, float]] = {}
_LANG_TTL = 120  # сек; кэш сохранённого языка юзера, чтобы не дёргать БД на апдейт


def invalidate_lang_cache(telegram_id: int) -> None:
    """Сбросить кэш языка (вызывать при смене языка в настройках)."""
    _lang_cache.pop(telegram_id, None)


class LangMiddleware:
    """Ставит язык юзера апдейта в ContextVar → `t.KEY` отдаёт перевод без
    ручного прокидывания lang. Сообщения ДРУГИМ юзерам — через t.lang(code).KEY."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        uid = getattr(user, "id", None)
        code = DEFAULT_LANG
        if uid is not None:
            cached = _lang_cache.get(uid)
            now = _time.time()
            if cached and now - cached[1] < _LANG_TTL:
                code = cached[0]
            else:
                try:
                    from app.db.session import SessionLocal
                    from app.i18n import get_user_lang
                    async with SessionLocal() as db:
                        code = await get_user_lang(db, uid)
                except Exception:
                    code = getattr(user, "language_code", None) or DEFAULT_LANG
                _lang_cache[uid] = (code, now)
        set_current_lang(code)
        return await handler(event, data)


class CancelPendingMiddleware:
    """Снимает «жду следующее сообщение» при навигации.

    - Любой callback (нажатие inline-кнопки) = юзер ушёл с экрана ввода →
      отменяем ожидание ДО хендлера. Кнопка, которая сама приглашает ввод,
      поставит pending заново уже после отмены (outer-middleware раньше).
    - Команда (текст с «/») = смена контекста → тоже отменяем.
    - Обычное (не-командное) сообщение НЕ трогаем: это и есть ожидаемый ввод,
      его должен поймать соответствующий consume-хендлер.
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        uid = getattr(user, "id", None)
        if uid is not None:
            if isinstance(event, CallbackQuery):
                pending_state.cancel_all(uid)
            elif isinstance(event, Message):
                text = event.text or ""
                if text.startswith("/"):
                    pending_state.cancel_all(uid)
        return await handler(event, data)


def create_dispatcher() -> Dispatcher:
    dp = Dispatcher()
    # Функционал кошелька — только в личке: в группах/каналах глушим всё кроме
    # /whatid. Регистрируем ПЕРВОЙ, чтобы отсечь не-личные апдейты заранее.
    private_mw = PrivateOnlyMiddleware()
    dp.message.middleware(private_mw)
    dp.callback_query.middleware(private_mw)
    # Язык юзера апдейта → ContextVar (для t.KEY). После private-фильтра.
    lang_mw = LangMiddleware()
    dp.message.middleware(lang_mw)
    dp.callback_query.middleware(lang_mw)
    # Переезд бота: на любом приватном апдейте в фоне восстанавливаем топики
    # старых кошельков (идемпотентно).
    recovery_mw = TopicRecoveryMiddleware()
    dp.message.middleware(recovery_mw)
    dp.callback_query.middleware(recovery_mw)
    # Глобальная middleware: подтягивает message_thread_id в ContextVar
    # перед каждым апдейтом, чтобы push_text_panel автоматически шёл в
    # нужный топик private-чата.
    thread_mw = ThreadContextMiddleware()
    dp.message.middleware(thread_mw)
    dp.callback_query.middleware(thread_mw)
    # Отмена pending-input при навигации (callback/команда). Должна стоять до
    # роутеров, чтобы stale-ожидание не съедало случайные сообщения после
    # ухода с экрана ввода.
    cancel_mw = CancelPendingMiddleware()
    dp.message.middleware(cancel_mw)
    dp.callback_query.middleware(cancel_mw)
    # topics_router раньше остальных — он перехватывает forum_topic_* эвенты
    # и узко-таргетированный topic: callback, не мешая остальной маршрутизации.
    dp.include_router(topics_router)
    # swap раньше остальных — его pending-input (ввод суммы/валюты) должен
    # перехватываться до общих текстовых хендлеров profile/tx.
    dp.include_router(swap_router)
    dp.include_router(invoices_router)
    # subs раньше tx/profile — gated connect-input (пересыл/ID канала) и
    # my_chat_member/channel_post должны ловиться до общих хендлеров.
    dp.include_router(subs_router)
    # p2p раньше tx/profile — pending-input (ник/реквизиты/название) ловится
    # до общих текстовых хендлеров.
    dp.include_router(p2p_router)
    dp.include_router(p2p_ads_router)
    dp.include_router(p2p_market_router)
    dp.include_router(p2p_trades_router)
    dp.include_router(p2p_settings_router)
    dp.include_router(tasks_router)
    dp.include_router(tx_router)
    dp.include_router(profile_router)
    dp.include_router(history_router)
    dp.include_router(settings_router)
    dp.include_router(cheques_router)
    return dp


def create_bot() -> Bot:
    bot = Bot(token=get_settings().bot_token)
    # Глобальный троттлинг исходящих API-вызовов + ретрай на FloodWait, чтобы
    # всплески (массовые уведомления/виральные чеки/рассылки) не упирались в
    # лимиты Telegram (~30/с) и не теряли сообщения.
    from app.bot.throttle import ThrottleMiddleware
    bot.session.middleware(ThrottleMiddleware(rate_per_sec=25.0))
    # Кастом-эмодзи в любом исходящем HTML-тексте/подписи (инлайн-правки,
    # уведомления, курсы/чеки/счета) — централизованно, мимо panel.
    from app.bot.emoji_middleware import PremiumEmojiMiddleware
    bot.session.middleware(PremiumEmojiMiddleware())
    return bot
