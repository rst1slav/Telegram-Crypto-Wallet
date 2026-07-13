"""Single-message UI panel per (chat_id, user_id, thread_id): edit in place."""

from __future__ import annotations

import asyncio
import logging
from contextvars import ContextVar

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardMarkup, InputMediaPhoto

_log = logging.getLogger(__name__)


def ack(callback: CallbackQuery) -> None:
    """Гасит «часики» на инлайн-кнопке в фоне (fire-and-forget), НЕ блокируя
    рендер. На медленном DC нового бота каждый вызов Bot API ~220мс; раньше
    хендлеры делали `await callback.answer()` ДО рендера — лишний RTT на каждый
    клик. Теперь ack уходит параллельно с рендером. Ошибки (уже отвечено /
    запрос устарел) глушим — это не критично."""
    async def _go() -> None:
        try:
            await callback.answer()
        except Exception:
            pass
    try:
        asyncio.create_task(_go())
    except RuntimeError:
        # нет работающего loop (вне хендлера) — крайне маловероятно
        pass

# Текущий топик в обрабатываемом апдейте. Middleware (см. topics.py)
# подставляет сюда message_thread_id, и все push_text_panel / push_photo_panel
# автоматически шлют в нужный thread без правок call sites.
_current_thread_id: ContextVar[int] = ContextVar("current_thread_id", default=0)


def set_current_thread_id(thread_id: int | None) -> None:
    _current_thread_id.set(int(thread_id or 0))


def get_current_thread_id() -> int:
    return _current_thread_id.get()

# Ключ панели — (chat_id, user_id, message_thread_id). Топик-aware:
# каждый топик в private-чате с ботом получает свою независимую панель,
# корневой чат — отдельную (thread_id=0).
_panel_message_id: dict[tuple[int, int, int], int] = {}


def get_panel_id(chat_id: int, user_id: int, thread_id: int = 0) -> int | None:
    return _panel_message_id.get((chat_id, user_id, thread_id))


def set_panel_id(
    chat_id: int, user_id: int, message_id: int, thread_id: int = 0,
) -> None:
    _panel_message_id[(chat_id, user_id, thread_id)] = message_id


def _premiumize_markup(markup: InlineKeyboardMarkup | None) -> InlineKeyboardMarkup | None:
    """Кастом-эмодзи на кнопках: если текст кнопки начинается с заданного
    эмодзи — переносим его в icon_custom_emoji_id и убираем из текста (иначе
    иконка + эмодзи в тексте дублировались бы). Кнопки без совпадения и без
    заданного id не трогаем. Никогда не роняем отправку — при любой ошибке
    возвращаем исходный markup."""
    if markup is None:
        return None
    try:
        from app.bot.emoji import split_leading_emoji
        rows = markup.inline_keyboard
        changed = False
        new_rows = []
        for row in rows:
            new_row = []
            for btn in row:
                res = None
                if not getattr(btn, "icon_custom_emoji_id", None) and btn.text:
                    res = split_leading_emoji(btn.text)
                # Не оставляем кнопку с пустым текстом (Telegram запрещает).
                if res and res[1].strip():
                    cid, rest = res
                    new_row.append(btn.model_copy(update={"text": rest, "icon_custom_emoji_id": cid}))
                    changed = True
                else:
                    new_row.append(btn)
            new_rows.append(new_row)
        return InlineKeyboardMarkup(inline_keyboard=new_rows) if changed else markup
    except Exception:
        _log.debug("premiumize markup failed", exc_info=True)
        return markup


async def _safe_edit_text(
    bot: Bot,
    chat_id: int,
    message_id: int,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = None,
    disable_web_preview: bool = False,
    link_preview_options=None,
) -> None:
    kwargs: dict = dict(
        chat_id=chat_id,
        message_id=message_id,
        reply_markup=reply_markup,
        parse_mode=parse_mode,
    )
    if link_preview_options is not None:
        kwargs["link_preview_options"] = link_preview_options
    else:
        kwargs["disable_web_page_preview"] = disable_web_preview
    try:
        await bot.edit_message_text(text, **kwargs)
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return
        raise


async def _safe_edit_media(
    bot: Bot,
    chat_id: int,
    message_id: int,
    media: InputMediaPhoto,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = "Markdown",
) -> None:
    try:
        if parse_mode:
            media.parse_mode = parse_mode
        await bot.edit_message_media(
            media=media,
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=reply_markup,
        )
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return
        raise


async def push_text_panel(
    *,
    bot: Bot,
    chat_id: int,
    user_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup,
    parse_mode: str | None = None,
    disable_web_preview: bool = False,
    force_new: bool = False,
    link_preview_options=None,
    message_thread_id: int | None = None,
) -> None:
    if message_thread_id is None:
        message_thread_id = get_current_thread_id()
    # Кастом-эмодзи (Premium): оборачиваем известные эмодзи в <tg-emoji>. Только
    # для HTML-панелей (тег требует HTML). premiumize сам не трогает уже готовые
    # теги. Незаданные id — no-op (обычный эмодзи).
    if parse_mode == "HTML":
        from app.bot.emoji import premiumize
        text = premiumize(text)
    reply_markup = _premiumize_markup(reply_markup)
    thread_key = message_thread_id or 0
    mid = get_panel_id(chat_id, user_id, thread_key)
    if mid and not force_new:
        try:
            await _safe_edit_text(
                bot,
                chat_id,
                mid,
                text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
                disable_web_preview=disable_web_preview,
                link_preview_options=link_preview_options,
            )
            return
        except TelegramBadRequest:
            try:
                await bot.delete_message(chat_id, mid)
            except TelegramBadRequest:
                pass
    send_kwargs: dict = dict(
        reply_markup=reply_markup,
        parse_mode=parse_mode,
    )
    if message_thread_id:
        send_kwargs["message_thread_id"] = message_thread_id
    if link_preview_options is not None:
        send_kwargs["link_preview_options"] = link_preview_options
    else:
        send_kwargs["disable_web_page_preview"] = disable_web_preview
    sent = await bot.send_message(chat_id, text, **send_kwargs)
    set_panel_id(chat_id, user_id, sent.message_id, thread_key)


def _photo_media(photo: str):
    """
    Resolve a photo argument into something send_photo / InputMediaPhoto can take.

    Rules:
      * "https://..." or "http://..." → return the URL as-is (Telegram fetches it).
      * "AgACAg..." / Telegram file_id (no slashes, looks like base64-ish) → as-is.
      * Anything else → treat as a local filesystem path → FSInputFile.
    """
    if isinstance(photo, str) and photo.startswith(("http://", "https://")):
        return photo
    # Telegram file_ids are 30-100+ chars, base64url-ish, no path separators.
    if (
        isinstance(photo, str)
        and "/" not in photo
        and "\\" not in photo
        and "." not in photo
        and 20 <= len(photo) <= 200
    ):
        return photo
    return FSInputFile(photo)


async def push_photo_panel(
    *,
    bot: Bot,
    chat_id: int,
    user_id: int,
    photo_path: str,
    caption: str,
    reply_markup: InlineKeyboardMarkup,
    parse_mode: str | None = "Markdown",
    message_thread_id: int | None = None,
) -> None:
    if message_thread_id is None:
        message_thread_id = get_current_thread_id()
    # Кастом-эмодзи на кнопках карточек (иконки не зависят от parse_mode).
    reply_markup = _premiumize_markup(reply_markup)
    media = _photo_media(photo_path)
    thread_key = message_thread_id or 0
    mid = get_panel_id(chat_id, user_id, thread_key)
    if mid:
        try:
            await _safe_edit_media(
                bot,
                chat_id,
                mid,
                InputMediaPhoto(media=media, caption=caption),
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            )
            return
        except TelegramBadRequest:
            try:
                await bot.delete_message(chat_id, mid)
            except TelegramBadRequest:
                pass
    kwargs: dict = dict(
        caption=caption,
        reply_markup=reply_markup,
        parse_mode=parse_mode,
    )
    if message_thread_id:
        kwargs["message_thread_id"] = message_thread_id
    sent = await bot.send_photo(chat_id, media, **kwargs)
    set_panel_id(chat_id, user_id, sent.message_id, thread_key)


