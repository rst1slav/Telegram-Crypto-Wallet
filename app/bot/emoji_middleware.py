"""
Session-middleware: кастом-эмодзи в ЛЮБОМ исходящем HTML-тексте/подписи.

panel.py оборачивает эмодзи только у своих панелей. Инлайн-сообщения и их
правки (курсы/профиль/чеки/счета), edit_message_text из chosen_inline_result,
пуш-уведомления и т.п. идут мимо panel. Этот middleware ловит КАЖДЫЙ вызов
Bot API и, если у метода parse_mode=HTML, прогоняет text/caption через
`premiumize` — так кастом-эмодзи показываются везде.

Незаданные id — no-op; premiumize tag-aware (готовые <tg-emoji> не трогает),
поэтому двойного оборачивания с panel не происходит. Кнопки (reply_markup)
здесь НЕ трогаем — их иконки ставит panel._premiumize_markup / with_icon.
"""
from __future__ import annotations

import logging

from aiogram import Bot
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.methods import TelegramMethod
from aiogram.methods.base import TelegramType

log = logging.getLogger(__name__)


class PremiumEmojiMiddleware(BaseRequestMiddleware):
    async def __call__(self, make_request, bot: Bot, method: TelegramMethod[TelegramType]):
        try:
            self._apply(method)
        except Exception:
            log.debug("premium emoji middleware apply failed", exc_info=True)
        return await make_request(bot, method)

    @staticmethod
    def _apply(method) -> None:
        # Кнопки (inline-клавиатура) — иконки не зависят от parse_mode, поэтому
        # обрабатываем всегда: ведущий эмодзи подписи → icon_custom_emoji_id.
        # Покрывает кнопки уведомлений (пополнение / чек активирован и т.п.).
        mk = getattr(method, "reply_markup", None)
        if mk is not None and getattr(mk, "inline_keyboard", None):
            from app.bot.panel import _premiumize_markup
            new_mk = _premiumize_markup(mk)
            if new_mk is not mk:
                method.reply_markup = new_mk
        # Текст/подпись — только для HTML (тег <tg-emoji> требует HTML).
        if getattr(method, "parse_mode", None) != "HTML":
            return
        from app.bot.emoji import premiumize
        text = getattr(method, "text", None)
        if text:
            new = premiumize(text)
            if new != text:
                method.text = new
        cap = getattr(method, "caption", None)
        if cap:
            new = premiumize(cap)
            if new != cap:
                method.caption = new
