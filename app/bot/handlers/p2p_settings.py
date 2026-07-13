"""
P2P Маркет — настройки (callback-неймспейс `pset:`).

Содержит: главное меню настроек, выбор валюты отображения, управление
платёжными реквизитами (список / добавление / просмотр / переименование /
удаление), чёрный список и избранное.

Чужой профиль рендерит p2p.py (callback `p2p:user:{id}`), поэтому строки
списков чёрного списка/избранного ведут туда.
"""
from __future__ import annotations

import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)
from sqlalchemy import func, select

from app.bot import pending_state
from app.bot.handlers.p2p import fmt_usd, pager_row
from app.bot.emoji import with_icon
from app.bot.panel import ack
from app.bot.panel import push_text_panel
from app.db.models import (
    P2PBlacklist, P2PFavorite, P2PPaymentMethod, P2PProfile, P2PTrade,
)
from app.db.session import SessionLocal
from app.localization import t
from app.services import p2p_service
from app.services.ledger_service import LedgerService

log = logging.getLogger(__name__)
router = Router(name="p2p_settings")
_ledger = LedgerService()

METHODS_PER_PAGE = 10
LIST_PER_PAGE = 8

# uid → {"currency": code, "method": key, "details": str} во время добавления реквизитов
_add_state: dict[int, dict] = {}
_pending_details: set[int] = set()      # ждём реквизиты
_pending_add_name: set[int] = set()     # ждём название (при добавлении)
_pending_rename_req: dict[int, int] = {}  # uid → req_id (ждём новое название)
_pending_quiet: set[int] = set()        # ждём ввод тихих часов «HH:MM-HH:MM»

_TITLE = "⚙️ <b>{}</b>"


def _settings_title() -> str:
    return _TITLE.format(t.P2P_SET_TITLE)


# ---------------------------------------------------------------------------
# Главное меню настроек
# ---------------------------------------------------------------------------

async def render_settings(*, bot, chat_id, uid, uname):
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        profile = await p2p_service.ensure_profile(db, user)
    if profile.quiet_from is not None and profile.quiet_to is not None:
        quiet_val = p2p_service.fmt_quiet_hours(profile.quiet_from, profile.quiet_to)
    else:
        quiet_val = t.P2P_SET_QUIET_OFF
    text = f"{_settings_title()}\n\n{t.P2P_SET_BODY}"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=t.P2P_SET_CCY_BTN.format(ccy=profile.display_currency),
            callback_data="pset:ccy")],
        [InlineKeyboardButton(text=t.P2P_SET_REQS_BTN, callback_data="pset:reqs")],
        [InlineKeyboardButton(
            text=t.P2P_SET_QUIET_BTN.format(v=quiet_val), callback_data="pset:quiet")],
        [InlineKeyboardButton(callback_data="pset:bl", **with_icon(t.P2P_SET_BLACKLIST_BTN, "5345788915355787413"))],
        [InlineKeyboardButton(callback_data="pset:fav", **with_icon(t.P2P_SET_FAV_BTN, "5345933148947519552"))],
        [InlineKeyboardButton(text=t.BACK, callback_data="p2p:open")],
    ])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=kb, parse_mode="HTML", disable_web_preview=True,
    )


# ---------------------------------------------------------------------------
# Валюта отображения
# ---------------------------------------------------------------------------

async def render_currency(*, bot, chat_id, uid, uname):
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        profile = await p2p_service.ensure_profile(db, user)
    cur = profile.display_currency
    rows = []
    line = []
    for code in p2p_service.P2P_CURRENCIES:
        line.append(InlineKeyboardButton(
            text=code, callback_data=f"pset:setccy:{code}",
            style="success" if code == cur else None))
        if len(line) == 3:
            rows.append(line); line = []
    if line:
        rows.append(line)
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="pset:open")])
    text = f"{_settings_title()}\n\n{t.P2P_SET_CCY_BODY}"
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML", disable_web_preview=True,
    )


# ---------------------------------------------------------------------------
# Тихие часы
# ---------------------------------------------------------------------------

async def render_quiet(*, bot, chat_id, uid, uname):
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        profile = await p2p_service.ensure_profile(db, user)
        tz = user.timezone or "UTC"
        qf, qt = profile.quiet_from, profile.quiet_to
    _clear_pending(uid)
    _pending_quiet.add(uid)
    pending_state.mark(uid)

    if qf is not None and qt is not None:
        cur = t.P2P_SET_QUIET_CUR.format(v=p2p_service.fmt_quiet_hours(qf, qt))
    else:
        cur = t.P2P_SET_QUIET_NONE
    text = (
        f"{_settings_title()}\n\n"
        f"{t.P2P_SET_QUIET_BODY.format(tz=tz)}\n\n{cur}"
    )
    rows = []
    if qf is not None and qt is not None:
        rows.append([InlineKeyboardButton(
            text=t.P2P_SET_QUIET_OFF_BTN, callback_data="pset:quiet_off")])
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="pset:open")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML", disable_web_preview=True,
    )


# ---------------------------------------------------------------------------
# Платёжные реквизиты — список
# ---------------------------------------------------------------------------

def _req_label(req: P2PPaymentMethod) -> str:
    method = p2p_service.method_label(req.method_key)
    if req.name:
        return f"{req.name} · {method}"
    tail = req.details[-4:] if req.details else ""
    return f"{method} · *{tail}"


async def render_reqs(*, bot, chat_id, uid, uname):
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        reqs = (await db.execute(
            select(P2PPaymentMethod).where(
                P2PPaymentMethod.user_id == user.id,
                P2PPaymentMethod.is_active.is_(True),
            ).order_by(P2PPaymentMethod.created_at.desc())
        )).scalars().all()
    rows = [[InlineKeyboardButton(text=t.P2P_REQ_ADD_BTN, callback_data="pset:reqs_add")]]
    for r in reqs:
        rows.append([InlineKeyboardButton(text=_req_label(r), callback_data=f"pset:req:{r.id}")])
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="pset:open")])
    text = f"{_settings_title()}\n\n{t.P2P_REQS_BODY}"
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML", disable_web_preview=True,
    )


# ---------------------------------------------------------------------------
# Добавление реквизитов
# ---------------------------------------------------------------------------

async def render_add_currency(*, bot, chat_id, uid, uname):
    rows, line = [], []
    for code in p2p_service.P2P_CURRENCIES:
        line.append(InlineKeyboardButton(text=code, callback_data=f"pset:radd_ccy:{code}"))
        if len(line) == 3:
            rows.append(line); line = []
    if line:
        rows.append(line)
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="pset:reqs")])
    text = f"{_settings_title()}\n\n{t.P2P_REQ_ADD_CCY}"
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML", disable_web_preview=True,
    )


async def render_add_method(*, bot, chat_id, uid, currency: str, page: int = 0):
    methods = p2p_service.methods_for_currency(currency)
    top_keys = p2p_service.top_method_keys()
    top = [(k, lbl) for k, lbl in methods if k in top_keys]
    rest = [(k, lbl) for k, lbl in methods if k not in top_keys]

    pages = max(1, (len(rest) + METHODS_PER_PAGE - 1) // METHODS_PER_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = rest[page * METHODS_PER_PAGE:(page + 1) * METHODS_PER_PAGE]

    rows = []
    # Универсальные (СБП/SEPA) — наверху со стрелкой вперёд, только на 1-й странице.
    # У СБП — доп. шаг выбора банка (pset:radd_sbp), у остальных — сразу реквизиты.
    for k, lbl in (top if page == 0 else []):
        cb = f"pset:radd_sbp:{currency}" if k == "sbp" else f"pset:radd_m:{currency}:{k}"
        rows.append([InlineKeyboardButton(text=f"{lbl} ›", callback_data=cb)])
    line = []
    for k, lbl in chunk:
        line.append(InlineKeyboardButton(text=lbl, callback_data=f"pset:radd_m:{currency}:{k}"))
        if len(line) == 2:
            rows.append(line); line = []
    if line:
        rows.append(line)
    pr = pager_row(f"pset:radd_pg:{currency}:", page, pages)
    if pr:
        rows.append(pr)
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="pset:reqs_add")])
    text = f"{_settings_title()}\n\n{t.P2P_REQ_ADD_METHOD.format(ccy=currency)}"
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML", disable_web_preview=True,
    )


async def render_add_sbp(*, bot, chat_id, uid, currency: str):
    """Доп. шаг: выбор конкретного банка для приёма через СБП."""
    rows, line = [], []
    for k, lbl in p2p_service.sbp_banks():
        line.append(InlineKeyboardButton(text=lbl, callback_data=f"pset:radd_m:{currency}:sbp_{k}"))
        if len(line) == 2:
            rows.append(line); line = []
    if line:
        rows.append(line)
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data=f"pset:radd_ccy:{currency}")])
    text = f"{_settings_title()}\n\n{t.P2P_REQ_SBP_BANK}"
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML", disable_web_preview=True,
    )


async def _render_details_prompt(*, bot, chat_id, uid, method_key: str):
    _clear_pending(uid)
    _pending_details.add(uid)
    pending_state.mark(uid)
    text = f"{_settings_title()}\n\n{t.P2P_REQ_DETAILS_PROMPT.format(method=p2p_service.method_label(method_key))}"
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t.BACK, callback_data="pset:reqs_add"),
    ]])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=kb, parse_mode="HTML",
    )


async def _render_name_prompt(*, bot, chat_id, uid):
    _clear_pending(uid)
    _pending_add_name.add(uid)
    pending_state.mark(uid)
    text = f"{_settings_title()}\n\n{t.P2P_REQ_NAME_PROMPT}"
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t.P2P_SKIP, callback_data="pset:req_skip"),
    ]])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=kb, parse_mode="HTML",
    )


async def _create_requisite(*, db, user, name: str | None):
    state = _add_state.get(user.telegram_id) or {}
    req = P2PPaymentMethod(
        user_id=user.id,
        currency=state.get("currency", "USD"),
        method_key=state.get("method", ""),
        details=state.get("details", ""),
        name=name,
    )
    db.add(req)
    await db.commit()


# ---------------------------------------------------------------------------
# Просмотр реквизитов
# ---------------------------------------------------------------------------

async def render_req_view(*, bot, chat_id, uid, uname, req_id: int):
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        req = (await db.execute(
            select(P2PPaymentMethod).where(
                P2PPaymentMethod.id == req_id,
                P2PPaymentMethod.user_id == user.id,
            ).limit(1)
        )).scalars().first()
        if req is None:
            await render_reqs(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        trades = (await db.execute(
            select(func.count(P2PTrade.id)).where(P2PTrade.payment_method_id == req.id)
        )).scalar() or 0

    name_line = req.name if req.name else f"<i>{t.P2P_REQ_NO_NAME}</i>"
    lines = [
        _TITLE.format(t.P2P_REQ_VIEW_TITLE), "",
        t.P2P_REQ_F_NAME.format(v=name_line),
        t.P2P_REQ_F_TYPE.format(v=t.P2P_REQ_TYPE_BANK),
        t.P2P_REQ_F_CCY.format(v=req.currency),
        t.P2P_REQ_F_METHOD.format(v=p2p_service.method_label(req.method_key)),
        t.P2P_REQ_F_DETAILS.format(v=f"<code>{req.details}</code>"),
        "",
        t.P2P_REQ_F_TRADES.format(n=int(trades)),
    ]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=t.P2P_REQ_RENAME_BTN, callback_data=f"pset:req_rename:{req.id}"),
            InlineKeyboardButton(text=t.P2P_REQ_DEL_BTN, callback_data=f"pset:req_del:{req.id}"),
        ],
        [InlineKeyboardButton(text=t.BACK, callback_data="pset:reqs")],
    ])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text="\n".join(lines),
        reply_markup=kb, parse_mode="HTML", disable_web_preview=True,
    )


async def _render_req_del_confirm(*, bot, chat_id, uid, req_id: int):
    text = f"{_settings_title()}\n\n{t.P2P_REQ_DEL_CONFIRM}"
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t.P2P_YES_DELETE, callback_data=f"pset:req_delc:{req_id}", style="success"),
        InlineKeyboardButton(text=t.BACK, callback_data=f"pset:req:{req_id}"),
    ]])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=kb, parse_mode="HTML",
    )


async def _render_req_rename_prompt(*, bot, chat_id, uid, req_id: int):
    _clear_pending(uid)
    _pending_rename_req[uid] = req_id
    pending_state.mark(uid)
    text = f"{_settings_title()}\n\n{t.P2P_REQ_RENAME_PROMPT}"
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t.BACK, callback_data=f"pset:req:{req_id}"),
    ]])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=kb, parse_mode="HTML",
    )


# ---------------------------------------------------------------------------
# Чёрный список / избранное
# ---------------------------------------------------------------------------

async def _render_user_list(*, bot, chat_id, uid, uname, kind: str, page: int):
    """kind: 'bl' (чёрный список) | 'fav' (избранное)."""
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        if kind == "bl":
            ids = (await db.execute(
                select(P2PBlacklist.blocked_user_id).where(P2PBlacklist.user_id == user.id)
            )).scalars().all()
        else:
            ids = (await db.execute(
                select(P2PFavorite.favorite_user_id).where(P2PFavorite.user_id == user.id)
            )).scalars().all()

        pages = max(1, (len(ids) + LIST_PER_PAGE - 1) // LIST_PER_PAGE)
        page = max(0, min(page, pages - 1))
        chunk = ids[page * LIST_PER_PAGE:(page + 1) * LIST_PER_PAGE]

        rows = []
        for tid in chunk:
            profile = await p2p_service.get_profile(db, tid)
            nick = profile.nickname if profile else "?"
            stats = await p2p_service.compute_stats(db, tid, "all")
            label = t.P2P_USER_ROW.format(
                nick=nick, n=stats["trades"], usd=fmt_usd(stats["total_usd"]))
            rows.append([InlineKeyboardButton(text=label, callback_data=f"p2p:user:{tid}")])

    if not chunk:
        rows.append([InlineKeyboardButton(
            text=(t.P2P_BL_EMPTY if kind == "bl" else t.P2P_FAV_EMPTY),
            callback_data="p2p:noop")])
    pr = pager_row(f"pset:{kind}_pg:", page, pages)
    if pr:
        rows.append(pr)
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="pset:open")])

    if kind == "bl":
        text = f"⛔️ <b>{t.P2P_BL_TITLE}</b>\n\n{t.P2P_BL_BODY}"
    else:
        text = f"❤️ <b>{t.P2P_FAV_TITLE}</b>\n\n{t.P2P_FAV_BODY}"
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML", disable_web_preview=True,
    )


# ---------------------------------------------------------------------------
# pending helpers
# ---------------------------------------------------------------------------

def _clear_pending(uid: int):
    _pending_details.discard(uid)
    _pending_add_name.discard(uid)
    _pending_rename_req.pop(uid, None)
    _pending_quiet.discard(uid)


pending_state.register_canceler(_clear_pending)


# ---------------------------------------------------------------------------
# Callback router
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("pset:"))
async def pset_callback(callback: CallbackQuery):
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

    if action == "open":
        await ack()
        await render_settings(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "ccy":
        await ack()
        await render_currency(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("setccy:"):
        code = action.split(":", 1)[1]
        if code in p2p_service.P2P_CURRENCIES:
            async with SessionLocal() as db:
                user = await _ledger.ensure_user(db, uid, uname)
                profile = await p2p_service.ensure_profile(db, user)
                profile.display_currency = code
                await db.commit()
        await ack()
        await render_settings(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "quiet":
        await ack()
        await render_quiet(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "quiet_off":
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            profile = await p2p_service.ensure_profile(db, user)
            profile.quiet_from = None
            profile.quiet_to = None
            await db.commit()
        _clear_pending(uid)
        pending_state.clear(uid)
        await ack()
        await render_settings(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "reqs":
        await ack()
        await render_reqs(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "reqs_add":
        _add_state.pop(uid, None)
        await ack()
        await render_add_currency(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("radd_ccy:"):
        code = action.split(":", 1)[1]
        if code not in p2p_service.P2P_CURRENCIES:
            await ack()
            return
        _add_state[uid] = {"currency": code}
        await ack()
        await render_add_method(bot=bot, chat_id=chat_id, uid=uid, currency=code, page=0)
        return

    if action.startswith("radd_pg:"):
        _, code, page = action.split(":")
        await ack()
        await render_add_method(bot=bot, chat_id=chat_id, uid=uid, currency=code, page=int(page))
        return

    if action.startswith("radd_sbp:"):
        code = action.split(":", 1)[1]
        # СБП есть только у валют с базовым методом 'sbp' (RUB). Не даём открыть
        # выбор СБП-банка для чужой валюты (crafted callback).
        if not any(k == "sbp" for k, _ in p2p_service.methods_for_currency(code)):
            await ack()
            return
        _add_state.setdefault(uid, {})["currency"] = code
        await ack()
        await render_add_sbp(bot=bot, chat_id=chat_id, uid=uid, currency=code)
        return

    if action.startswith("radd_m:"):
        _, code, key = action.split(":", 2)
        # Способ обязан принадлежать каталогу выбранной валюты — иначе можно
        # прицепить, напр., украинский банк к доллару через поддельный callback.
        if code not in p2p_service.P2P_CURRENCIES or not p2p_service.is_valid_method(code, key):
            await ack()
            return
        st = _add_state.setdefault(uid, {"currency": code})
        st["currency"] = code
        st["method"] = key
        await ack()
        await _render_details_prompt(bot=bot, chat_id=chat_id, uid=uid, method_key=key)
        return

    if action == "req_skip":
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            await _create_requisite(db=db, user=user, name=None)
        _clear_pending(uid)
        pending_state.clear(uid)
        _add_state.pop(uid, None)
        await ack()
        await render_reqs(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("req_rename:"):
        await ack()
        await _render_req_rename_prompt(bot=bot, chat_id=chat_id, uid=uid, req_id=int(action.split(":", 1)[1]))
        return

    if action.startswith("req_delc:"):
        req_id = int(action.split(":", 1)[1])
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            req = (await db.execute(
                select(P2PPaymentMethod).where(
                    P2PPaymentMethod.id == req_id,
                    P2PPaymentMethod.user_id == user.id,
                ).limit(1)
            )).scalars().first()
            if req:
                await db.delete(req)
                await db.commit()
        await ack()
        await render_reqs(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("req_del:"):
        await ack()
        await _render_req_del_confirm(bot=bot, chat_id=chat_id, uid=uid, req_id=int(action.split(":", 1)[1]))
        return

    if action.startswith("req:"):
        await ack()
        await render_req_view(bot=bot, chat_id=chat_id, uid=uid, uname=uname, req_id=int(action.split(":", 1)[1]))
        return

    if action == "bl":
        await ack()
        await _render_user_list(bot=bot, chat_id=chat_id, uid=uid, uname=uname, kind="bl", page=0)
        return

    if action.startswith("bl_pg:"):
        await ack()
        await _render_user_list(bot=bot, chat_id=chat_id, uid=uid, uname=uname, kind="bl", page=int(action.split(":", 1)[1]))
        return

    if action == "fav":
        await ack()
        await _render_user_list(bot=bot, chat_id=chat_id, uid=uid, uname=uname, kind="fav", page=0)
        return

    if action.startswith("fav_pg:"):
        await ack()
        await _render_user_list(bot=bot, chat_id=chat_id, uid=uid, uname=uname, kind="fav", page=int(action.split(":", 1)[1]))
        return


# ---------------------------------------------------------------------------
# Текстовый ввод (реквизиты / название / переименование)
# ---------------------------------------------------------------------------

@router.message(lambda m: bool(
    m.from_user and m.text and not m.text.startswith("/") and (
        m.from_user.id in _pending_details
        or m.from_user.id in _pending_add_name
        or m.from_user.id in _pending_rename_req
        or m.from_user.id in _pending_quiet
    )
))
async def pset_text_input(message: Message):
    if not message.from_user or not message.text or not message.bot:
        return
    uid = message.from_user.id
    uname = message.from_user.username
    bot = message.bot
    chat_id = message.chat.id
    text = message.text.strip()

    if not pending_state.fresh(uid):
        _clear_pending(uid)
        pending_state.clear(uid)
        return

    # Тихие часы: парсим «HH:MM-HH:MM», сохраняем минуты от полуночи.
    if uid in _pending_quiet:
        try:
            await message.delete()
        except Exception:
            pass
        parsed = p2p_service.parse_quiet_hours(text)
        if parsed is None:
            await bot.send_message(chat_id, t.P2P_SET_QUIET_BAD)
            return
        q_from, q_to = parsed
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            profile = await p2p_service.ensure_profile(db, user)
            profile.quiet_from = q_from
            profile.quiet_to = q_to
            await db.commit()
        _clear_pending(uid)
        pending_state.clear(uid)
        await render_settings(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    # Реквизиты: сохраняем во временный стейт, удаляем сообщение, просим название.
    if uid in _pending_details:
        try:
            await message.delete()
        except Exception:
            pass
        details = text[:256]
        st = _add_state.setdefault(uid, {})
        st["details"] = details
        await _render_name_prompt(bot=bot, chat_id=chat_id, uid=uid)
        return

    # Название при добавлении.
    if uid in _pending_add_name:
        try:
            await message.delete()
        except Exception:
            pass
        if len(text) > 20:
            await bot.send_message(chat_id, t.P2P_NAME_TOO_LONG)
            return
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            await _create_requisite(db=db, user=user, name=text or None)
        _clear_pending(uid)
        pending_state.clear(uid)
        _add_state.pop(uid, None)
        await render_reqs(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    # Переименование существующих реквизитов.
    if uid in _pending_rename_req:
        req_id = _pending_rename_req[uid]
        try:
            await message.delete()
        except Exception:
            pass
        if len(text) > 20:
            await bot.send_message(chat_id, t.P2P_NAME_TOO_LONG)
            return
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            req = (await db.execute(
                select(P2PPaymentMethod).where(
                    P2PPaymentMethod.id == req_id,
                    P2PPaymentMethod.user_id == user.id,
                ).limit(1)
            )).scalars().first()
            if req:
                req.name = text or None
                await db.commit()
        _clear_pending(uid)
        pending_state.clear(uid)
        await render_req_view(bot=bot, chat_id=chat_id, uid=uid, uname=uname, req_id=req_id)
        return
