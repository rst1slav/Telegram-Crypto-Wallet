"""
Обработка топиков (Threaded Mode) в private-чате с ботом.

Поведение:
  * forum_topic_created → бот шлёт в новый топик меню привязки:
      «Какой кошелёк держать в этом топике? [список свободных кошельков]
       [➕ Создать новый]»
  * forum_topic_edited → если юзер переименовал топик, переименовываем
    привязанный к нему кошелёк.
  * forum_topic_closed / deleted → отвязываем кошелёк (topic_id=NULL),
    сам кошелёк остаётся активным и переходит в «глобальный пул».
  * callback topic:bind:<acc_id> → привязка к топику в котором пришёл колбэк
  * callback topic:new → запускает существующий flow создания кошелька,
    после успешного создания привязываем к топику.
"""

from __future__ import annotations

import html
import logging

from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import BaseFilter
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
    TelegramObject,
)
from sqlalchemy import select

from app.bot.panel import ack
from app.bot.panel import push_text_panel, set_current_thread_id

# Топики где приветствие «👛 Новый кошелёк» уже отправлено — чтобы не
# слать его на каждое не-seed сообщение. Чистится при рестарте процесса,
# это ок: при потере состояния максимум одно лишнее приветствие.
_welcomed_topics: set[tuple[int, int]] = set()

# Иконка топика, замеченная в forum_topic_created / forum_topic_edited.
# При отвязке мы сохраняем её в OrphanedTopic, чтобы при реконнекте
# восстановить именно тот эмодзи.
_topic_current_icon: dict[tuple[int, int], str] = {}

# Имя топика, замеченное в forum_topic_created / forum_topic_edited — чтобы
# подтянуть его как название кошелька при первом импорте/привязке в топик.
_topic_current_name: dict[tuple[int, int], str] = {}

# Кеш классификации топика: «free» / «bound» / «orphan». Живёт 5 секунд,
# нужен чтобы IsFreeTopic + IsOrphanedTopic + welcome handler не дёргали
# одинаковые запросы по три раза на каждое сообщение.
import time as _time
_topic_class_cache: dict[tuple[int, int], tuple[str, float]] = {}
_TOPIC_CLASS_TTL = 5.0


async def _classify_topic(db, user_id: int, chat_id: int, thread_id: int) -> str:
    key = (chat_id, thread_id)
    cached = _topic_class_cache.get(key)
    now = _time.time()
    if cached and (now - cached[1]) < _TOPIC_CLASS_TTL:
        return cached[0]
    acc = await ledger.get_account_by_topic(db, user_id, thread_id)
    if acc:
        state = "bound"
    else:
        orphan = await _get_orphan(db, user_id, thread_id)
        state = "orphan" if orphan else "free"
    _topic_class_cache[key] = (state, now)
    return state


def _invalidate_topic_class(chat_id: int, thread_id: int) -> None:
    _topic_class_cache.pop((chat_id, thread_id), None)

# Иконка которой бот помечает отвязанный топик. Telegram разрешает
# только custom_emoji_id из стандартного набора `getForumTopicIconStickers`,
# поэтому ищем ⛔️ в нём (а если его нет — берём ближайший по смыслу).
_orphan_icon_cache: dict[int, str] = {"id": ""}
_orphan_icon_lookup: tuple[str, ...] = ("❗", "❗️", "⛔", "⛔️", "🔥", "❌", "💀")


async def get_orphan_icon_id(bot) -> str | None:
    if _orphan_icon_cache.get("id"):
        return _orphan_icon_cache["id"]
    try:
        stickers = await bot.get_forum_topic_icon_stickers()
    except Exception as exc:
        log.warning("get_forum_topic_icon_stickers failed: %s", exc)
        return None
    by_emoji: dict[str, str] = {}
    for s in stickers or []:
        emoji = getattr(s, "emoji", None) or ""
        cid = getattr(s, "custom_emoji_id", None) or ""
        if emoji and cid:
            by_emoji[emoji] = cid
    for em in _orphan_icon_lookup:
        if em in by_emoji:
            _orphan_icon_cache["id"] = by_emoji[em]
            log.info("orphan icon picked: %r → %s", em, by_emoji[em])
            return by_emoji[em]
    # fallback: первый доступный из набора
    if stickers:
        cid = getattr(stickers[0], "custom_emoji_id", None) or ""
        _orphan_icon_cache["id"] = cid
        return cid
    return None


# Негатив-кеш проверки «топик не orphan». Ключ (telegram_id, thread_id) → ts.
# Подавляющее большинство кликов идёт по живым топикам, и держать ради них
# 2 запроса в БД на КАЖДЫЙ клик — лишняя латентность. Orphan'ы создаются редко;
# при отвязке топика кеш сбрасывается целиком (_invalidate_orphan_neg_cache).
_orphan_neg_cache: dict[tuple[int, int], float] = {}
_ORPHAN_NEG_TTL = 90.0  # сек


def _invalidate_orphan_neg_cache() -> None:
    """Сбросить негатив-кеш orphan-проверок (при создании нового orphan'а)."""
    _orphan_neg_cache.clear()


class ThreadContextMiddleware(BaseMiddleware):
    """
    Перед каждым апдейтом подставляет message_thread_id в ContextVar.
    После этого все push_text_panel / push_photo_panel в этом обработчике
    автоматически шлют в нужный thread, не требуя правок call sites.
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        thread_id: int | None = None
        msg: Message | None = None
        is_callback = isinstance(event, CallbackQuery)
        if isinstance(event, Message):
            msg = event
        elif is_callback and event.message:
            msg = event.message  # type: ignore[assignment]
        if msg is not None:
            thread_id = getattr(msg, "message_thread_id", None)
        set_current_thread_id(thread_id)

        # Если callback пришёл из orphaned-топика — глушим, чтобы кнопки
        # из старых сообщений (балансы, меню) не работали до реконнекта.
        if is_callback and thread_id:
            from_user = getattr(event, "from_user", None)
            if from_user:
                import time as _t
                ck = (from_user.id, thread_id)
                exp = _orphan_neg_cache.get(ck)
                now = _t.time()
                if exp is not None and exp > now:
                    return await handler(event, data)  # точно не orphan — без БД
                async with SessionLocal() as db:
                    from app.services.ledger_service import LedgerService
                    lg = LedgerService()
                    user = await lg.ensure_user(
                        db, from_user.id, from_user.username,
                    )
                    orphan = await _get_orphan(db, user.id, thread_id)
                if not orphan:
                    _orphan_neg_cache[ck] = now + _ORPHAN_NEG_TTL
                if orphan:
                    try:
                        await event.answer(
                            t.lang(getattr(user, "language", "ru")).TOPICS_ORPHAN_SEED,
                            show_alert=False,
                        )
                    except Exception:
                        pass
                    return None
        return await handler(event, data)


class TopicRecoveryMiddleware(BaseMiddleware):
    """Переезд на новый бот: на ЛЮБОМ приватном апдейте (message/callback) в
    фоне дёргает восстановление топиков юзера. Гард и идемпотентность — внутри
    maybe_recover_topics (in-memory + маркер TopicMigration). Так восстановление
    больше не зависит от единственного чистого /start."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        uid = getattr(user, "id", None)
        bot = getattr(event, "bot", None)
        if uid is not None and bot is not None:
            import asyncio
            from app.bot.handlers.profile import (
                maybe_recover_topics, _recovery_done, _recovery_inflight,
            )
            if uid not in _recovery_done and uid not in _recovery_inflight:
                asyncio.create_task(
                    maybe_recover_topics(
                        bot, uid, getattr(user, "username", None),
                    )
                )
        return await handler(event, data)


class PrivateOnlyMiddleware(BaseMiddleware):
    """Функционал кошелька — ТОЛЬКО в личке. В группах/каналах глушим все
    message/callback апдейты, кроме команды /whatid (нужна для подключения
    каналов к подпискам). Не затрагивает event-апдейты (my_chat_member,
    chat_join_request, channel_post) — они идут мимо message/callback observer."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        msg: Message | None = None
        if isinstance(event, Message):
            msg = event
        elif isinstance(event, CallbackQuery) and event.message:
            msg = event.message  # type: ignore[assignment]
        if msg is not None:
            chat = getattr(msg, "chat", None)
            ctype = getattr(getattr(chat, "type", None), "value", None) or str(
                getattr(chat, "type", "") or ""
            )
            if ctype and ctype != "private":
                text = (getattr(event, "text", None) or "") if isinstance(event, Message) else ""
                if not text.startswith("/whatid"):
                    if isinstance(event, CallbackQuery):
                        try:
                            await event.answer()
                        except Exception:
                            pass
                    return None  # глушим
        return await handler(event, data)


from app.db.models import Account, AccountType, OrphanedTopic
from app.db.session import SessionLocal
from app.i18n import t, get_user_lang
from app.services.ledger_service import LedgerService

log = logging.getLogger(__name__)

router = Router(name="topics")
ledger = LedgerService()


def _shorten(addr: str | None) -> str:
    if not addr:
        return "..."
    if len(addr) <= 12:
        return addr
    return f"{addr[:5]}...{addr[-4:]}"


def _bind_keyboard(lang: str) -> InlineKeyboardMarkup:
    """Две кнопки — повторяет существующее меню «Новый кошелёк»."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=t("crypto.new.create_btn", lang),
            callback_data="crypto:new_create",
        ),
        InlineKeyboardButton(
            text=t("crypto.new.import_btn", lang),
            callback_data="crypto:new_import",
        ),
    ]])


async def _send_bind_welcome(
    *, bot, chat_id: int, thread_id: int, uid: int,
) -> None:
    async with SessionLocal() as db:
        lang = await get_user_lang(db, uid)
    text = (
        f"<b>{t('topic.bind.title', lang)}</b>\n\n"
        f"{t('topic.bind.subtitle', lang)}"
    )
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=text,
        reply_markup=_bind_keyboard(lang),
        parse_mode="HTML",
        message_thread_id=thread_id,
        force_new=True,
    )
    _welcomed_topics.add((chat_id, thread_id))


@router.message(F.forum_topic_closed)
async def _ignore_closed(message: Message) -> None:
    """Закрытие топика — не наша забота, просто молчим."""
    return


@router.message(F.forum_topic_reopened)
async def _ignore_reopened(message: Message) -> None:
    return


@router.message(F.forum_topic_deleted)
async def on_topic_deleted(message: Message) -> None:
    """
    Топик удалён юзером → отвязываем все привязанные к нему аккаунты
    (is_active=False, topic_id=None). Без этого удалённые кошельки
    продолжают показываться в списке «Свои» при send-флоу.
    """
    if not message.from_user or not message.message_thread_id:
        return
    thread_id = message.message_thread_id
    chat_id = message.chat.id
    log.info(
        "topic deleted: chat=%s thread=%s user=%s",
        chat_id, thread_id, message.from_user.id,
    )
    async with SessionLocal() as db:
        user = await ledger.ensure_user(
            db, message.from_user.id, message.from_user.username,
        )
        rows = (await db.execute(
            select(Account).where(
                Account.user_id == user.id,
                Account.topic_id == thread_id,
            )
        )).scalars().all()
        for acc in rows:
            acc.is_active = False
            acc.topic_id = None
            acc.is_favorite = False  # снимаем «основной» с удаляемого кошелька
        if rows:
            await db.commit()
            log.info(
                "topic deleted: deactivated %d accounts (uid=%s thread=%s)",
                len(rows), user.id, thread_id,
            )
        else:
            # Топик мог быть удалён уже ПОСЛЕ закрытия (тогда привязка topic_id
            # уже снята, аккаунт остался в карантине is_active=True). Тогда
            # деактивируем по previous_external_ref из OrphanedTopic и чистим
            # карантин — иначе «удалённый» кошелёк остаётся в списках навсегда.
            orphan = await _get_orphan(db, user.id, thread_id)
            if orphan:
                acc2 = (await db.execute(
                    select(Account).where(
                        Account.user_id == user.id,
                        Account.external_ref == orphan.previous_external_ref,
                    )
                )).scalars().first()
                if acc2:
                    acc2.is_active = False
                    acc2.topic_id = None
                    acc2.is_favorite = False
                await db.delete(orphan)
                await db.commit()
                log.info(
                    "topic deleted: cleaned quarantined account (uid=%s thread=%s)",
                    user.id, thread_id,
                )

        # Если удалили топик с ОСНОВНЫМ кошельком — переносим «основной» на
        # активный кошелёк с наибольшим балансом, чтобы поступления и выплаты
        # (рефералка/чеки/счета/подписки выбирают is_favorite) не уходили на
        # деактивированный кошелёк и ничего не ломалось.
        new_primary = await _ensure_primary_wallet(db, user.id)
        if new_primary is not None and message.bot:
            try:
                lang = getattr(user, "language", "ru") or "ru"
                label = new_primary.display_name or _shorten(new_primary.external_ref)
                send_kw: dict = {"parse_mode": "HTML"}
                if new_primary.topic_id:
                    send_kw["message_thread_id"] = new_primary.topic_id
                await message.bot.send_message(
                    chat_id,
                    t("wallet.primary_reassigned", lang).format(
                        name=html.escape(label),
                    ),
                    **send_kw,
                )
            except Exception:
                pass
    # Чистим in-memory кэши топика чтобы welcome-flow не считал его «живым».
    _topic_current_icon.pop((chat_id, thread_id), None)
    _welcomed_topics.discard((chat_id, thread_id))


async def _highest_balance_account(accounts: list[Account]) -> Account | None:
    """Из списка кошельков выбирает тот, у кого наибольший суммарный баланс
    в USD (TON + жетоны). Балансы тянем через _fetch_wallet_coins."""
    if not accounts:
        return None
    if len(accounts) == 1:
        return accounts[0]
    from decimal import Decimal as _D
    from app.bot.handlers.profile import _fetch_wallet_coins
    best, best_usd = accounts[0], _D("-1")
    for acc in accounts:
        try:
            coins, _ = await _fetch_wallet_coins(acc)
            total = sum(
                ((c.get("usd_value") or _D("0")) for c in coins), _D("0")
            )
        except Exception:
            total = _D("0")
        if total > best_usd:
            best, best_usd = acc, total
    return best


async def _ensure_primary_wallet(db, user_id: int) -> Account | None:
    """Гарантирует активный основной (is_favorite) кошелёк. Если основной был
    на удалённом топике (деактивирован) — переносит флаг на активный кошелёк
    с наибольшим балансом. Возвращает НОВЫЙ основной, если перенос случился."""
    actives = (await db.execute(
        select(Account).where(
            Account.user_id == user_id,
            Account.account_type == AccountType.TON_WALLET,
            Account.is_active.is_(True),
        )
    )).scalars().all()
    if not actives:
        return None
    if any(a.is_favorite for a in actives):
        return None  # основной уже есть и активен — ничего не делаем
    new_primary = await _highest_balance_account(actives)
    if new_primary is None:
        return None
    new_primary.is_favorite = True
    await db.commit()
    log.info(
        "primary wallet reassigned to acc=%s (uid=%s) after topic delete",
        new_primary.id, user_id,
    )
    return new_primary


@router.message(F.forum_topic_created)
async def on_topic_created(message: Message) -> None:
    """
    Топик создан. Приветствие отложено до первого сообщения юзера —
    тут только запоминаем исходную иконку топика.
    """
    if not message.message_thread_id:
        return
    icon_id = getattr(message.forum_topic_created, "icon_custom_emoji_id", "") or ""
    _topic_current_icon[(message.chat.id, message.message_thread_id)] = icon_id
    created_name = (getattr(message.forum_topic_created, "name", "") or "").strip()
    if created_name:
        _topic_current_name[(message.chat.id, message.message_thread_id)] = created_name
    log.info(
        "topic created: user=%s thread=%s icon=%r — deferring welcome",
        message.from_user.id if message.from_user else None,
        message.message_thread_id, icon_id,
    )


async def _get_orphan(db, user_id: int, topic_id: int) -> OrphanedTopic | None:
    return (
        await db.execute(
            select(OrphanedTopic).where(
                OrphanedTopic.user_id == user_id,
                OrphanedTopic.topic_id == topic_id,
            )
        )
    ).scalars().first()


async def _enforce_orphan_icon(
    bot, chat_id: int, thread_id: int, current_icon_id: str | None,
) -> None:
    """Если иконка топика не ⛔️-аналог — возвращаем её."""
    target = await get_orphan_icon_id(bot)
    if not target:
        return
    if (current_icon_id or "") == target:
        return
    try:
        await bot.edit_forum_topic(
            chat_id=chat_id, message_thread_id=thread_id,
            icon_custom_emoji_id=target,
        )
    except TelegramBadRequest as exc:
        log.info("edit_forum_topic (icon) refused (%s) — ignoring", exc)


@router.message(F.forum_topic_edited)
async def on_topic_edited(message: Message) -> None:
    if not message.from_user or not message.forum_topic_edited:
        return
    thread_id = message.message_thread_id
    if not thread_id:
        return
    new_title = (message.forum_topic_edited.name or "").strip()
    if not new_title:
        return
    log.info(
        "topic edited: user=%s thread=%s title=%r",
        message.from_user.id, thread_id, new_title,
    )
    fte = message.forum_topic_edited
    new_icon_id = getattr(fte, "icon_custom_emoji_id", "") or ""
    async with SessionLocal() as db:
        user = await ledger.ensure_user(
            db, message.from_user.id, message.from_user.username,
        )
        # Если топик в карантине — следим за иконкой ⛔️ и не даём её
        # перебить, имя при этом юзер может менять как угодно.
        orphan = await _get_orphan(db, user.id, thread_id)
        if orphan:
            await _enforce_orphan_icon(
                message.bot, message.chat.id, thread_id, new_icon_id,
            )
            return
        # Обычный edited — запоминаем актуальную иконку/имя и переименовываем
        # привязанный кошелёк под новое имя.
        _topic_current_icon[(message.chat.id, thread_id)] = new_icon_id
        _topic_current_name[(message.chat.id, thread_id)] = new_title
        acc = await ledger.get_account_by_topic(db, user.id, thread_id)
        if acc:
            acc.display_name = new_title[:255]
            await db.commit()


@router.message(F.forum_topic_closed)
async def on_topic_closed(message: Message) -> None:
    if not message.from_user:
        return
    thread_id = message.message_thread_id
    if not thread_id:
        return
    log.info(
        "topic closed: user=%s thread=%s", message.from_user.id, thread_id,
    )
    async with SessionLocal() as db:
        user = await ledger.ensure_user(
            db, message.from_user.id, message.from_user.username,
        )
        acc = await ledger.get_account_by_topic(db, user.id, thread_id)
        if not acc:
            return
        # Сохраняем «карантинную» запись + чистим привязку. previous_icon
        # читаем из in-memory кэша (заполняется в on_topic_created/edited).
        prev_icon = _topic_current_icon.get((message.chat.id, thread_id), "")
        await ledger.mark_topic_orphaned(
            db, user_id=user.id, topic_id=thread_id,
            previous_external_ref=acc.external_ref or "",
            original_name=(acc.display_name or "")[:255],
            previous_icon_emoji_id=prev_icon,
        )
        await ledger.bind_account_to_topic(db, acc.id, None)
    _invalidate_topic_class(message.chat.id, thread_id)
    # Ставим иконку ⛔️ (или ближайшую из стандартного набора).
    target_icon = await get_orphan_icon_id(message.bot)
    if target_icon:
        try:
            await message.bot.edit_forum_topic(
                chat_id=message.chat.id, message_thread_id=thread_id,
                icon_custom_emoji_id=target_icon,
            )
        except TelegramBadRequest as exc:
            log.info("orphan icon set failed: %s", exc)
    # Шлём промпт о реконнекте ОДИН РАЗ при отвязке. Дальше любое сообщение
    # юзера трактуется как попытка seed-фразы — без переспама.
    await _render_orphan_prompt(
        bot=message.bot, chat_id=message.chat.id, thread_id=thread_id,
        user_id=message.from_user.id, attempts_left=5,
    )
    # Реоткрытие топика чтобы можно было туда слать сообщения.
    try:
        await message.bot.reopen_forum_topic(
            chat_id=message.chat.id, message_thread_id=thread_id,
        )
    except TelegramBadRequest:
        pass


async def _render_orphan_prompt(
    *, bot, chat_id: int, thread_id: int, user_id: int, attempts_left: int,
) -> None:
    async with SessionLocal() as db:
        lang = await get_user_lang(db, user_id)
    text = (
        f"<b>{t('topic.orphan.title', lang)}</b>\n\n"
        f"{t('topic.orphan.subtitle', lang)}\n\n"
        f"<b>{t('topic.orphan.prompt', lang)}</b>"
    )
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=user_id,
        text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        parse_mode="HTML",
        disable_web_preview=True,
        message_thread_id=thread_id,
        force_new=True,
    )


class IsFreeTopic(BaseFilter):
    """Топик есть, но не привязан ни к кошельку, ни в карантине."""

    async def __call__(self, message: Message) -> bool:
        if not message.from_user or not message.message_thread_id:
            return False
        async with SessionLocal() as db:
            user = await ledger.ensure_user(
                db, message.from_user.id, message.from_user.username,
            )
            state = await _classify_topic(
                db, user.id, message.chat.id, message.message_thread_id,
            )
        return state == "free"


@router.message(F.text, IsFreeTopic())
async def free_topic_seed_autoimport(message: Message) -> None:
    """
    В свободном топике (привязки нет, карантина нет):
      * 12/15/18/21/24-словный текст — импорт по seed без меню.
      * остальной текст — однократно показываем приветствие с кнопками
        «Создать новый / Импортировать», чтобы не спамить им на каждое
        сообщение.
    """
    if not message.from_user or not message.bot or not message.message_thread_id:
        return
    raw = (message.text or "").strip()
    words = [w.strip().lower() for w in raw.split() if w.strip()]

    uid = message.from_user.id
    chat_id = message.chat.id
    thread_id = message.message_thread_id

    if len(words) not in {12, 15, 18, 21, 24}:
        # Не seed — отправляем приветствие один раз.
        if (chat_id, thread_id) not in _welcomed_topics:
            await _send_bind_welcome(
                bot=message.bot, chat_id=chat_id,
                thread_id=thread_id, uid=uid,
            )
        return

    normalized = " ".join(words)

    from app.services.wallet_derive import derive_address_from_seed
    from app.services.security import SecretCipher
    from app.services.ton_service import TonService
    address, candidates = await derive_address_from_seed(normalized)
    if not address and candidates:
        address = candidates[0]
    if not address:
        return

    ts = TonService()
    cipher = SecretCipher()
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, message.from_user.username)
        # Запрет дубля: тот же кошелёк не должен жить в двух темах.
        existing_topic = await ledger.get_topic_for_external_ref(
            db, user.id, address,
        )
        if existing_topic and existing_topic != thread_id:
            lang = await get_user_lang(db, uid)
            await message.answer(
                t("topic.bind.duplicate", lang),
                parse_mode="HTML",
            )
            return
        account = await ts.link_wallet(db, user.id, address)
        account.encrypted_secret = cipher.encrypt(normalized)
        # Подтягиваем имя топика как название кошелька (если у топика есть
        # своё, не-дефолтное имя — иначе оставляем как есть).
        topic_name = (_topic_current_name.get((chat_id, thread_id), "") or "").strip()
        if topic_name:
            from app.bot.handlers.profile import _is_custom_user_name
            if _is_custom_user_name(topic_name):
                account.display_name = topic_name[:255]
        await db.commit()
    _invalidate_topic_class(chat_id, thread_id)
    try:
        await message.delete()
    except Exception:
        pass
    # Если юзер до этого тыкал «Импорт» в меню — снимаем pending,
    # чтобы дальнейший ввод не ловился двумя обработчиками.
    try:
        from app.bot.handlers.profile import (
            _pending_crypto_seed_only, _pending_crypto_seed_import,
        )
        _pending_crypto_seed_only.discard(uid)
        _pending_crypto_seed_import.discard(uid)
    except Exception:
        pass
    from app.bot.handlers.profile import render_crypto_main
    await render_crypto_main(
        bot=message.bot, chat_id=chat_id, panel_user_id=uid,
        telegram_id=uid, username=message.from_user.username,
        force_new=True,
    )


class IsOrphanedTopic(BaseFilter):
    """Срабатывает только в топиках, у которых есть запись OrphanedTopic."""

    async def __call__(self, message: Message) -> bool:
        if not message.from_user or not message.message_thread_id:
            return False
        async with SessionLocal() as db:
            user = await ledger.ensure_user(
                db, message.from_user.id, message.from_user.username,
            )
            state = await _classify_topic(
                db, user.id, message.chat.id, message.message_thread_id,
            )
        return state == "orphan"


@router.message(F.text, IsOrphanedTopic())
async def orphan_topic_message(message: Message) -> None:
    """
    Перехватывает ЛЮБОЕ текстовое сообщение в orphaned-топике. Сначала
    предлагает прислать seed, потом валидирует попытки. На остальные
    топики не реагирует (return), оставляя апдейт для других роутеров.
    """
    if not message.from_user or not message.bot or not message.message_thread_id:
        return
    thread_id = message.message_thread_id
    raw = (message.text or "").strip()
    uid = message.from_user.id
    chat_id = message.chat.id

    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, message.from_user.username)
        orphan = await _get_orphan(db, user.id, thread_id)
    if not orphan:
        return  # пропускаем дальше — это обычный топик

    # Любое текстовое сообщение в orphaned-топике трактуется как попытка
    # seed-фразы — без переспама приветственным промптом. Сообщение с
    # ПРАВИЛЬНОЙ seed-фразой удаляем (она не должна оставаться в чате),
    # неудачные попытки — оставляем, чтобы юзер видел что присылал.
    from app.services.wallet_derive import derive_signer_for_address
    sig = derive_signer_for_address(raw, orphan.previous_external_ref)

    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, message.from_user.username)
        orphan = await _get_orphan(db, user.id, thread_id)
        if not orphan:
            return
        if sig is not None:
            try:
                await message.delete()
            except Exception:
                pass
            # Успех — переприсоединяем кошелёк, чистим карантин.
            acc = (
                await db.execute(
                    select(Account).where(
                        Account.user_id == user.id,
                        Account.external_ref == orphan.previous_external_ref,
                    )
                )
            ).scalars().first()
            original_name = orphan.original_name or "Wallet"
            restored_icon = orphan.previous_icon_emoji_id or ""
            await db.delete(orphan)
            _invalidate_topic_class(chat_id, thread_id)
            if acc:
                acc.is_active = True
                acc.topic_id = thread_id
                acc.display_name = original_name
            await db.commit()
            # Возвращаем иконку к той, что стояла до отвязки. Имя топика
            # не трогаем — юзер мог переименовать его в карантине.
            try:
                await message.bot.edit_forum_topic(
                    chat_id=chat_id, message_thread_id=thread_id,
                    icon_custom_emoji_id=restored_icon,
                )
                _topic_current_icon[(chat_id, thread_id)] = restored_icon
            except TelegramBadRequest:
                pass
            # Рендерим кошелёк в топике.
            from app.bot.handlers.profile import render_crypto_main
            await render_crypto_main(
                bot=message.bot, chat_id=chat_id, panel_user_id=uid,
                telegram_id=uid, username=message.from_user.username,
                force_new=True,
            )
            return

        # Неверный seed — декрементим, проверяем счётчик.
        orphan.attempts_left -= 1
        attempts_left = orphan.attempts_left
        if attempts_left <= 0:
            await db.delete(orphan)
            await db.commit()
            _invalidate_topic_class(chat_id, thread_id)
            try:
                await message.bot.delete_forum_topic(
                    chat_id=chat_id, message_thread_id=thread_id,
                )
            except TelegramBadRequest as exc:
                log.warning("delete_forum_topic failed: %s", exc)
            return
        await db.commit()
        lang = await get_user_lang(db, uid)
    text = (
        f"<b>{t('topic.orphan.wrong_seed', lang)}</b>\n\n"
        + t("topic.orphan.wrong_seed_hint", lang).format(left=attempts_left)
    )
    await push_text_panel(
        bot=message.bot, chat_id=chat_id, user_id=uid,
        text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        parse_mode="HTML",
        disable_web_preview=True,
        message_thread_id=thread_id,
        force_new=True,
    )


@router.callback_query(F.data.startswith("topic:"))
async def topic_callback(callback: CallbackQuery) -> None:
    if not callback.data or not callback.from_user or not callback.message:
        return
    parts = callback.data.split(":", 2)
    action = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""
    uid = callback.from_user.id
    uname = callback.from_user.username
    chat_id = callback.message.chat.id
    thread_id = callback.message.message_thread_id
    bot = callback.bot

    if action == "bind":
        try:
            acc_id = int(arg)
        except ValueError:
            return
        if not thread_id:
            await callback.answer(t.TOPICS_ONLY_IN_TOPICS, show_alert=True)
            return
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = await get_user_lang(db, uid)
            acc = await ledger.get_account_by_id(db, user.id, acc_id)
            if not acc:
                await callback.answer(t("int.account_not_found", lang), show_alert=True)
                return
            await ledger.bind_account_to_topic(db, acc_id, thread_id)
            # Подтягиваем имя топика как название кошелька (если оно своё).
            topic_name = (_topic_current_name.get((chat_id, thread_id), "") or "").strip()
            if topic_name:
                from app.bot.handlers.profile import _is_custom_user_name
                if _is_custom_user_name(topic_name):
                    acc.display_name = topic_name[:255]
                    await db.commit()
        await callback.answer(t("topic.bind.saved", lang))
        # После привязки сразу рендерим кошелёк в этом топике.
        from app.bot.handlers.profile import render_crypto_main, _current_wallet_idx
        # Чтобы render_crypto_main показал именно привязанный кошелёк,
        # пробежимся по списку и поставим индекс. render_crypto_main
        # сам разберётся (он берёт wallets[idx]).
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            accounts = await ledger.get_active_accounts_by_type(
                db, user.id, AccountType.TON_WALLET,
            )
        for i, a in enumerate(accounts):
            if a.id == acc_id:
                _current_wallet_idx[uid] = i
                break
        await render_crypto_main(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname,
            force_new=False,
        )
        return

    if action == "new":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = await get_user_lang(db, uid)
        # Запускаем существующий flow «новый кошелёк». После создания юзер
        # сможет вернуться сюда и нажать bind, либо мы автоматически
        # привяжем — но пока для простоты только направляем.
        ack(callback)
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t("topic.bind.new_hint", lang),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text=t("crypto.new.create_btn", lang),
                    callback_data="crypto:new_create",
                ),
                InlineKeyboardButton(
                    text=t("crypto.new.import_btn", lang),
                    callback_data="crypto:new_import",
                ),
            ]]),
            parse_mode="HTML",
            message_thread_id=thread_id,
        )
        return
