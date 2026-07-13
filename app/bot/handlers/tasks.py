"""
Задания — раздел главного меню. Список активных заданий + экран задания с
кнопкой «Проверить выполнение», которая при выполнении условия выдаёт награду
на основной кошелёк.

Callback-неймспейс: `task:` (взаимно непрефиксный с остальными).
  • task:list             — список заданий
  • task:open:<slug>      — экран конкретного задания
  • task:check:<slug>     — проверить выполнение + выдать награду
  • task:noop             — заглушка
"""
from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from app.bot.panel import (
    get_current_thread_id, push_text_panel, set_panel_id,
)
from app.db.session import SessionLocal
from app.localization import t
from app.services import task_service
from app.services.ledger_service import LedgerService

log = logging.getLogger(__name__)
router = Router(name="tasks")
_ledger = LedgerService()


# ---------------------------------------------------------------------------
# Рендеры
# ---------------------------------------------------------------------------

async def render_tasks_main(*, bot, chat_id: int, uid: int, uname: str | None) -> None:
    """Список активных заданий."""
    tasks = task_service.active_tasks()
    text = (
        "💸 <b>Задания</b>\n\n"
        "Выполняйте активные задания и зарабатывайте криптовалюту."
    )
    rows = [
        [InlineKeyboardButton(text=tk.title, callback_data=f"task:open:{tk.slug}")]
        for tk in tasks
    ]
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="menu:home")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML", disable_web_preview=True,
    )


async def render_task_detail(*, bot, chat_id: int, uid: int, uname: str | None, slug: str) -> None:
    task = task_service.get_task(slug)
    if task is None or not task.active:
        await render_tasks_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    reward = _fmt_amount(task.reward_amount)
    text = (
        f"💸 <b>Задание {task.title}</b>\n\n"
        f"Задача: {task.description}\n\n"
        f"Награда: {reward} {task.reward_symbol}\n"
        f"Лимит: {task.limit} выполнения"
    )
    rows = [
        [InlineKeyboardButton(text="Проверить выполнение", callback_data=f"task:check:{slug}")],
        [InlineKeyboardButton(text=t.BACK, callback_data="task:list")],
    ]
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML", disable_web_preview=True,
    )


def _fmt_amount(amount) -> str:
    s = f"{amount:f}".rstrip("0").rstrip(".")
    return s or "0"


# ---------------------------------------------------------------------------
# Callback router
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("task:"))
async def task_callback(callback: CallbackQuery) -> None:
    if not callback.data or not callback.from_user or not callback.message or not callback.bot:
        return
    action = callback.data.split(":", 1)[1]
    bot = callback.bot
    chat_id = callback.message.chat.id
    uid = callback.from_user.id
    uname = callback.from_user.username

    async def ack():
        try:
            await callback.answer()
        except TelegramBadRequest:
            pass

    if action == "noop":
        await ack()
        return

    # Панель = кликнутое сообщение.
    set_panel_id(chat_id, uid, callback.message.message_id, get_current_thread_id())

    if action == "list":
        await ack()
        await render_tasks_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("open:"):
        await ack()
        await render_task_detail(
            bot=bot, chat_id=chat_id, uid=uid, uname=uname,
            slug=action.split(":", 1)[1],
        )
        return

    if action.startswith("check:"):
        slug = action.split(":", 1)[1]
        task = task_service.get_task(slug)
        if task is None or not task.active:
            await ack()
            await render_tasks_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        # keyed_lock: двойной тап «Проверить» не должен выдать награду дважды
        # (проверка-затем-выдача — классическая гонка double-tap).
        from app.services.keyed_lock import keyed_lock
        async with keyed_lock(f"task:{slug}:{uid}"):
            async with SessionLocal() as db:
                user = await _ledger.ensure_user(db, uid, uname)
                ok, msg = await task_service.claim(db, task, user)
        try:
            await callback.answer(msg, show_alert=True)
        except TelegramBadRequest:
            pass
        # Перерисовываем экран задания (на случай, если задание закрылось).
        await render_task_detail(bot=bot, chat_id=chat_id, uid=uid, uname=uname, slug=slug)
        return

    await ack()
