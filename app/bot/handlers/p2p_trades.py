"""
P2P Маркет — сделки (callback-неймспейс `ptr:`).

«Мои сделки»: список с фильтрами (статус/тип/валюта/способ оплаты) и вводом
диапазона дат, пагинация; карточка сделки #D… (контрагент со ссылкой на
профиль, курс, реквизиты, условия, статус, оценка); «Написать контрагенту»;
«Посмотреть подтверждение».

Рынок ещё не запущен — сделок нет, поэтому списки пустые и счётчики нулевые,
но вся навигация рабочая. Открытие сделки по объявлению (купля/продажа) —
отдельная сессия.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from decimal import Decimal

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)
from sqlalchemy import func, select

from app.bot import pending_state
from app.bot.handlers.p2p import fmt_usd, pager_row
from app.bot.panel import ack
from app.bot.panel import get_current_thread_id, push_text_panel, set_panel_id
from app.db.models import P2PAd, P2PProfile, P2PReview, P2PTrade, User
from app.db.session import SessionLocal
from app.bot.emoji import coin_tg, fiat_tg, with_icon
from app.i18n import display_ticker
from app.localization import t
from app.services import p2p_service
from app.services.ledger_service import LedgerService

log = logging.getLogger(__name__)
router = Router(name="p2p_trades")
_TRADES_ICON = '<tg-emoji emoji-id="5345935163287182855">🧾</tg-emoji>'
_ledger = LedgerService()

TRADES_PER_PAGE = 8
FILTER_PER_PAGE = 15  # валюты 3×5 / способы 2×… до пагинации

# uid → фильтры {status,type,currency,method,date_from,date_to,page}
_filters: dict[int, dict] = {}
_pending_date: set[int] = set()
_pending_msg: dict[int, int] = {}   # uid → trade_id (ждём сообщение контрагенту)


def _default_filters() -> dict:
    return {"status": "all", "type": "all", "currency": "all", "method": "all",
            "date_from": None, "date_to": None, "page": 0}


def _clear_pending(uid: int):
    _pending_date.discard(uid)
    _pending_msg.pop(uid, None)


pending_state.register_canceler(_clear_pending)


# ---------------------------------------------------------------------------
# Запрос сделок по фильтрам
# ---------------------------------------------------------------------------

def _base_conds(user_id: int, f: dict):
    conds = [(P2PTrade.initiator_id == user_id) | (P2PTrade.counterpart_id == user_id)]
    if f["status"] != "all":
        conds.append(P2PTrade.status == f["status"])
    if f["currency"] != "all":
        conds.append(P2PTrade.crypto == f["currency"])
    if f["date_from"]:
        conds.append(P2PTrade.created_at >= f["date_from"])
    if f["date_to"]:
        conds.append(P2PTrade.created_at < f["date_to"])
    # тип и способ оплаты — пост-фильтр (зависят от роли/JSON), применяем в Python
    return conds


def _matches_type(tr: P2PTrade, user_id: int, type_filter: str) -> bool:
    if type_filter == "all":
        return True
    # trade_type — действие инициатора; для контрагента — обратное.
    side = tr.trade_type if tr.initiator_id == user_id else ("buy" if tr.trade_type == "sell" else "sell")
    return side == type_filter


def _matches_method(tr: P2PTrade, method_filter: str) -> bool:
    return method_filter == "all" or (tr.payment_method_id is not None)


# ---------------------------------------------------------------------------
# Главный экран «Мои сделки»
# ---------------------------------------------------------------------------

def _fmt_fiat(amount: Decimal, fiat: str) -> str:
    return fmt_usd(amount) if fiat == "USD" else f"{amount:,.0f} {fiat}"


def _trade_row_label(tr: P2PTrade, user_id: int) -> str:
    crypto = display_ticker(tr.crypto)
    cval = f"{tr.amount_crypto:f}".rstrip("0").rstrip(".")
    fiat = _fmt_fiat(Decimal(tr.amount_fiat or 0), tr.fiat_currency)
    if tr.status == "active":
        return f"🛜 {cval} {crypto} / {fiat}"
    dt = tr.created_at.strftime("%d.%m.%y %H:%M")
    if tr.status == "completed":
        return f"✅ {dt} · {cval} {crypto} / {fiat}"
    return f"⭕️ {dt} · {fiat} / {cval} {crypto}"


async def render_trades(*, bot, chat_id, uid, uname):
    f = _filters.setdefault(uid, _default_filters())
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        rows_all = (await db.execute(
            select(P2PTrade).where(*_base_conds(user.id, f)).order_by(P2PTrade.created_at.desc())
        )).scalars().all()
        rows = [tr for tr in rows_all
                if _matches_type(tr, user.id, f["type"]) and _matches_method(tr, f["method"])]

        status_lbl = await _status_btn_label(db, user.id, f)
        type_lbl = {
            "all": t.P2P_TR_ALL_TYPES, "sell": t.P2P_TR_TYPE_SELL, "buy": t.P2P_TR_TYPE_BUY,
        }.get(f["type"], t.P2P_TR_ALL_TYPES)
        ccy_lbl = t.P2P_TR_ALL_CCY if f["currency"] == "all" else display_ticker(f["currency"])
        method_lbl = t.P2P_TR_ALL_METHODS if f["method"] == "all" else p2p_service.method_label(f["method"])

    pages = max(1, (len(rows) + TRADES_PER_PAGE - 1) // TRADES_PER_PAGE)
    page = max(0, min(f["page"], pages - 1))
    f["page"] = page
    chunk = rows[page * TRADES_PER_PAGE:(page + 1) * TRADES_PER_PAGE]

    body = [t.P2P_TR_MAIN_BODY, ""]
    if f["date_from"]:
        body.append(t.P2P_TR_DATE_LINE.format(
            frm=f["date_from"].strftime("%d.%m.%Y"),
            to=(f["date_to"] - timedelta(days=1)).strftime("%d.%m.%Y") if f["date_to"] else "…"))
    else:
        body.append(t.P2P_TR_DATE_HINT)
    body.append("")
    body.append(t.P2P_TR_COUNT.format(n=len(rows)))
    text = f"{_TRADES_ICON} <b>{t.P2P_TR_TITLE}</b>\n\n" + "\n".join(body)

    kb_rows = [
        [
            InlineKeyboardButton(text=status_lbl, callback_data="ptr:f_status"),
            InlineKeyboardButton(text=type_lbl, callback_data="ptr:f_type"),
        ],
        [
            InlineKeyboardButton(text=ccy_lbl, callback_data="ptr:f_ccy"),
            InlineKeyboardButton(text=method_lbl, callback_data="ptr:f_method"),
        ],
    ]
    for tr in chunk:
        kb_rows.append([InlineKeyboardButton(text=_trade_row_label(tr, uid), callback_data=f"ptr:trade:{tr.id}")])
    if not chunk:
        kb_rows.append([InlineKeyboardButton(text=t.P2P_TR_EMPTY, callback_data="p2p:noop")])
    pr = pager_row("ptr:page:", page, pages)
    if pr:
        kb_rows.append(pr)
    kb_rows.append([InlineKeyboardButton(text=t.BACK, callback_data="p2p:open")])

    # ввод диапазона дат
    _clear_pending(uid)
    _pending_date.add(uid)
    pending_state.mark(uid)
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
                          parse_mode="HTML", disable_web_preview=True)


async def _status_btn_label(db, user_id: int, f: dict) -> str:
    return {
        "all": t.P2P_TR_ALL_STATUSES, "active": t.P2P_TR_ST_ACTIVE,
        "completed": t.P2P_TR_ST_COMPLETED, "cancelled": t.P2P_TR_ST_CANCELLED,
    }.get(f["status"], t.P2P_TR_ALL_STATUSES)


# ---------------------------------------------------------------------------
# Подсчёт количеств для фильтров
# ---------------------------------------------------------------------------

async def _count(db, user_id: int, f: dict, *, override: dict) -> int:
    g = {**f, **override}
    rows = (await db.execute(
        select(P2PTrade).where(*_base_conds(user_id, g)).order_by(P2PTrade.id)
    )).scalars().all()
    return sum(1 for tr in rows
               if _matches_type(tr, user_id, g["type"]) and _matches_method(tr, g["method"]))


# ---------------------------------------------------------------------------
# Экран фильтра: статус
# ---------------------------------------------------------------------------

async def render_filter_status(*, bot, chat_id, uid, uname):
    f = _filters.setdefault(uid, _default_filters())
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        opts = [
            ("all", t.P2P_TR_ALL_STATUSES), ("active", t.P2P_TR_ST_ACTIVE),
            ("completed", t.P2P_TR_ST_COMPLETED), ("cancelled", t.P2P_TR_ST_CANCELLED),
        ]
        rows = []
        for key, lbl in opts:
            n = await _count(db, user.id, f, override={"status": key})
            rows.append([InlineKeyboardButton(
                text=f"{lbl} · {n}", callback_data=f"ptr:set_status:{key}",
                style="success" if f["status"] == key else None)])
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="ptr:open")])
    text = f"{_TRADES_ICON} <b>{t.P2P_TR_TITLE}</b>\n\n{t.P2P_TR_PICK_STATUS}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


async def render_filter_type(*, bot, chat_id, uid, uname):
    f = _filters.setdefault(uid, _default_filters())
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        opts = [("all", t.P2P_TR_ALL_TYPES), ("sell", t.P2P_TR_TYPE_SELL), ("buy", t.P2P_TR_TYPE_BUY)]
        rows = []
        for key, lbl in opts:
            n = await _count(db, user.id, f, override={"type": key})
            rows.append([InlineKeyboardButton(
                text=f"{lbl} · {n}", callback_data=f"ptr:set_type:{key}",
                style="success" if f["type"] == key else None)])
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="ptr:open")])
    text = f"{_TRADES_ICON} <b>{t.P2P_TR_TITLE}</b>\n\n{t.P2P_TR_PICK_TYPE}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


async def render_filter_ccy(*, bot, chat_id, uid, uname, page: int = 0):
    f = _filters.setdefault(uid, _default_filters())
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        cryptos = (await db.execute(
            select(P2PTrade.crypto).where(
                (P2PTrade.initiator_id == user.id) | (P2PTrade.counterpart_id == user.id)
            ).distinct()
        )).scalars().all()
        total_all = await _count(db, user.id, f, override={"currency": "all"})
        rows = [[InlineKeyboardButton(
            text=f"{t.P2P_TR_ALL_CCY} · {total_all}", callback_data="ptr:set_ccy:all",
            style="success" if f["currency"] == "all" else None)]]
        # по 3 в ряд, максимум 5 рядов → пагинация
        per = 15
        pages = max(1, (len(cryptos) + per - 1) // per)
        page = max(0, min(page, pages - 1))
        chunk = cryptos[page * per:(page + 1) * per]
        line = []
        for c in chunk:
            n = await _count(db, user.id, f, override={"currency": c})
            line.append(InlineKeyboardButton(
                text=f"{display_ticker(c)} · {n}", callback_data=f"ptr:set_ccy:{c}",
                style="success" if f["currency"] == c else None))
            if len(line) == 3:
                rows.append(line); line = []
        if line:
            rows.append(line)
        pr = pager_row("ptr:ccy_pg:", page, pages)
        if pr:
            rows.append(pr)
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="ptr:open")])
    text = f"{_TRADES_ICON} <b>{t.P2P_TR_TITLE}</b>\n\n{t.P2P_TR_PICK_CCY}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


async def render_filter_method(*, bot, chat_id, uid, uname, page: int = 0):
    f = _filters.setdefault(uid, _default_filters())
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        ids = (await db.execute(
            select(P2PTrade.payment_method_id).where(
                ((P2PTrade.initiator_id == user.id) | (P2PTrade.counterpart_id == user.id)),
                P2PTrade.payment_method_id.isnot(None),
            ).distinct()
        )).scalars().all()
        total_all = await _count(db, user.id, f, override={"method": "all"})
        rows = [[InlineKeyboardButton(
            text=f"{t.P2P_TR_ALL_METHODS} · {total_all}", callback_data="ptr:set_method:all",
            style="success" if f["method"] == "all" else None)]]
        per = 10
        pages = max(1, (len(ids) + per - 1) // per)
        page = max(0, min(page, pages - 1))
        chunk = ids[page * per:(page + 1) * per]
        line = []
        for mid in chunk:
            line.append(InlineKeyboardButton(text=str(mid), callback_data=f"ptr:set_method:{mid}"))
            if len(line) == 2:
                rows.append(line); line = []
        if line:
            rows.append(line)
        pr = pager_row("ptr:method_pg:", page, pages)
        if pr:
            rows.append(pr)
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="ptr:open")])
    text = f"{_TRADES_ICON} <b>{t.P2P_TR_TITLE}</b>\n\n{t.P2P_TR_PICK_METHOD}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


# ---------------------------------------------------------------------------
# Карточка сделки
# ---------------------------------------------------------------------------

async def render_trade(*, bot, chat_id, uid, uname, trade_id: int):
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        tr = (await db.execute(
            select(P2PTrade).where(P2PTrade.id == trade_id).limit(1)
        )).scalars().first()
        if tr is None or user.id not in (tr.initiator_id, tr.counterpart_id):
            await render_trades(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        other_id = tr.counterpart_id if tr.initiator_id == user.id else tr.initiator_id
        other_prof = await p2p_service.get_profile(db, other_id)
        other_stats = await p2p_service.compute_stats(db, other_id, "all")
        other_rv = await p2p_service.review_summary(db, other_id)
        other_user = (await db.execute(select(User).where(User.id == other_id).limit(1))).scalars().first()
        review = (await db.execute(
            select(P2PReview).where(P2PReview.trade_id == tr.id, P2PReview.reviewer_id == user.id).limit(1)
        )).scalars().first()
        ad = (await db.execute(select(P2PAd).where(P2PAd.id == tr.ad_id).limit(1))).scalars().first()

    crypto, fiat = display_ticker(tr.crypto), tr.fiat_currency
    nick = other_prof.nickname if other_prof else (other_user.username if other_user else "?")
    link = f"https://t.me/SegmnBot?start=p2pu_{other_prof.id}" if other_prof else "#"
    cval = f"{tr.amount_crypto:f}".rstrip("0").rstrip(".")
    fval = _fmt_fiat(Decimal(tr.amount_fiat or 0), fiat)
    # сторона инициатора: продаёт ли он крипту
    viewer_sells = (tr.trade_type == "sell") if tr.initiator_id == user.id else (tr.trade_type == "buy")

    lines = [
        f"{_TRADES_ICON} <b>{t.P2P_TR_NUM.format(id=tr.public_id)}</b>", "",
        f"👤 <a href=\"{link}\">{nick}</a>",
        t.P2P_TR_COUNTERPART_STATS.format(
            n=other_stats["trades"],
            done=(f"{other_stats['completion_pct']}%" if other_stats["completion_pct"] is not None else "—"),
            vol=fmt_usd(other_stats["total_usd"]),
            pct=(f"{other_rv['pct']}%" if other_rv["pct"] is not None else "—")),
        "",
        (t.P2P_TR_SELLING if viewer_sells else t.P2P_TR_BUYING).format(v=f"{coin_tg(tr.crypto, '🪙')} {cval} {crypto}"),
        (t.P2P_TR_GETTING if viewer_sells else t.P2P_TR_PAYING).format(v=f"{fiat_tg(tr.fiat_currency)} {fval}"),
        "",
        f"<b>{t.P2P_TR_PRICE.format(cico=coin_tg(tr.crypto, '🪙'), fico=fiat_tg(tr.fiat_currency), crypto=crypto, rate=f'{tr.rate:f}'.rstrip('0').rstrip('.'), fiat=fiat)}</b>",
    ]
    # реквизиты
    if tr.payment_method_id:
        async with SessionLocal() as db:
            from app.db.models import P2PPaymentMethod
            pm = (await db.execute(
                select(P2PPaymentMethod).where(P2PPaymentMethod.id == tr.payment_method_id).limit(1)
            )).scalars().first()
        if pm:
            lines.append("")
            lines.append(t.P2P_TR_METHOD.format(v=p2p_service.method_label(pm.method_key)))
            lines.append(t.P2P_TR_PAYTYPE.format(v=p2p_service.method_label(pm.method_key)))
            lines.append(t.P2P_TR_DETAILS.format(v=f"<code>{pm.details}</code>"))
    if ad and ad.description:
        lines.append("")
        lines.append(t.P2P_TR_CONDITIONS)
        lines.append(f"<blockquote expandable>{ad.description}</blockquote>")
    lines.append("")
    if tr.status == "completed":
        when = tr.completed_at.strftime("%d.%m.%Y, %H:%M:%S") if tr.completed_at else ""
        lines.append(t.P2P_TR_DONE_AT.format(when=when))
    elif tr.status == "cancelled":
        when = tr.completed_at.strftime("%d.%m.%Y, %H:%M:%S") if tr.completed_at else ""
        lines.append(t.P2P_TR_CANCELLED_AT.format(when=when))
    else:
        lines.append(t.P2P_TR_ACTIVE_NOW)
    if review:
        lines.append("")
        verdict = t.P2P_TR_RATE_POS if review.rating == "pos" else t.P2P_TR_RATE_NEG
        lines.append(t.P2P_TR_YOUR_RATING.format(v=verdict))

    kb_rows = []
    if tr.proof_file_id:
        kb_rows.append([InlineKeyboardButton(text=t.P2P_TR_VIEW_PROOF, callback_data=f"ptr:proof:{tr.id}")])
    write_lbl = t.P2P_TR_WRITE_SELLER if not viewer_sells else t.P2P_TR_WRITE_BUYER
    kb_rows.append([InlineKeyboardButton(callback_data=f"ptr:msg:{tr.id}",
                                         **with_icon(write_lbl, "5345850410697529126"))])
    kb_rows.append([InlineKeyboardButton(text=t.BACK, callback_data="ptr:open")])
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text="\n".join(lines),
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
                          parse_mode="HTML", disable_web_preview=True)


# ---------------------------------------------------------------------------
# Написать контрагенту
# ---------------------------------------------------------------------------

async def render_write(*, bot, chat_id, uid, uname, trade_id: int):
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        tr = (await db.execute(select(P2PTrade).where(P2PTrade.id == trade_id).limit(1))).scalars().first()
        if tr is None or user.id not in (tr.initiator_id, tr.counterpart_id):
            await render_trades(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        other_id = tr.counterpart_id if tr.initiator_id == user.id else tr.initiator_id
        other_prof = await p2p_service.get_profile(db, other_id)
        viewer_sells = (tr.trade_type == "sell") if tr.initiator_id == user.id else (tr.trade_type == "buy")
    nick = other_prof.nickname if other_prof else "?"
    link = f"https://t.me/SegmnBot?start=p2pu_{other_prof.id}" if other_prof else "#"
    _clear_pending(uid)
    _pending_msg[uid] = trade_id
    pending_state.mark(uid)
    title = t.P2P_TR_WRITE_SELLER if not viewer_sells else t.P2P_TR_WRITE_BUYER
    text = (f"<b>{title}</b>\n\n"
            f"📤 {t.P2P_TR_WRITE_PROMPT.format(nick=f'<a href=\"{link}\">{nick}</a>', id=tr.public_id)}")
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t.BACK, callback_data=f"ptr:trade:{trade_id}"),
    ]])
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=kb, parse_mode="HTML", disable_web_preview=True)


# ---------------------------------------------------------------------------
# Парсинг диапазона дат
# ---------------------------------------------------------------------------

def _parse_one_date(s: str) -> datetime | None:
    s = s.strip()
    for fmt in ("%d.%m.%Y", "%d.%m.%y", "%d.%m"):
        try:
            dt = datetime.strptime(s, fmt)
            if fmt == "%d.%m":
                dt = dt.replace(year=datetime.utcnow().year)
            return dt
        except ValueError:
            continue
    return None


def _parse_date_range(text: str):
    if "-" in text:
        a, _, b = text.partition("-")
        d1, d2 = _parse_one_date(a), _parse_one_date(b)
        if d1 and d2:
            return d1, d2 + timedelta(days=1)
        return None
    d = _parse_one_date(text)
    if d:
        return d, d + timedelta(days=1)
    return None


# ---------------------------------------------------------------------------
# Callback router
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("ptr:"))
async def ptr_callback(callback: CallbackQuery):
    if not callback.data or not callback.from_user or not callback.message or not callback.bot:
        return
    action = callback.data.split(":", 1)[1]
    bot = callback.bot
    chat_id = callback.message.chat.id
    uid = callback.from_user.id
    uname = callback.from_user.username
    # Панель = сообщение, по которому кликнули (force_new-уведомления могли
    # «увести» указатель панели на другое сообщение).
    set_panel_id(chat_id, uid, callback.message.message_id, get_current_thread_id())
    f = _filters.setdefault(uid, _default_filters())

    async def ack():
        try:
            await callback.answer()
        except TelegramBadRequest:
            pass

    if action == "open":
        await ack(); await render_trades(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action.startswith("page:"):
        f["page"] = int(action.split(":", 1)[1]); await ack()
        await render_trades(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return

    if action == "f_status":
        await ack(); await render_filter_status(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action == "f_type":
        await ack(); await render_filter_type(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action == "f_ccy":
        await ack(); await render_filter_ccy(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action == "f_method":
        await ack(); await render_filter_method(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return

    if action.startswith("set_status:"):
        f["status"] = action.split(":", 1)[1]; f["page"] = 0
        await ack(); await render_trades(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action.startswith("set_type:"):
        f["type"] = action.split(":", 1)[1]; f["page"] = 0
        await ack(); await render_trades(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action.startswith("set_ccy:"):
        f["currency"] = action.split(":", 1)[1]; f["page"] = 0
        await ack(); await render_trades(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action.startswith("set_method:"):
        v = action.split(":", 1)[1]
        f["method"] = v if v == "all" else int(v); f["page"] = 0
        await ack(); await render_trades(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action.startswith("ccy_pg:"):
        await ack(); await render_filter_ccy(bot=bot, chat_id=chat_id, uid=uid, uname=uname, page=int(action.split(":", 1)[1])); return
    if action.startswith("method_pg:"):
        await ack(); await render_filter_method(bot=bot, chat_id=chat_id, uid=uid, uname=uname, page=int(action.split(":", 1)[1])); return

    if action.startswith("trade:"):
        await ack(); await render_trade(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=int(action.split(":", 1)[1])); return
    if action.startswith("msg:"):
        await ack(); await render_write(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=int(action.split(":", 1)[1])); return
    if action.startswith("proof:"):
        await _send_proof(callback, int(action.split(":", 1)[1]))
        return


async def _send_proof(callback: CallbackQuery, trade_id: int):
    bot = callback.bot
    uid = callback.from_user.id
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, callback.from_user.username)
        tr = (await db.execute(select(P2PTrade).where(P2PTrade.id == trade_id).limit(1))).scalars().first()
    try:
        ack(callback)
    except TelegramBadRequest:
        pass
    if not tr or not tr.proof_file_id or user.id not in (tr.initiator_id, tr.counterpart_id):
        return
    caption = t.P2P_TR_PROOF_CAPTION.format(id=tr.public_id)
    try:
        if tr.proof_file_type == "document":
            await bot.send_document(callback.message.chat.id, tr.proof_file_id, caption=caption)
        else:
            await bot.send_photo(callback.message.chat.id, tr.proof_file_id, caption=caption)
    except Exception:
        log.exception("p2p proof send failed")


# ---------------------------------------------------------------------------
# Текстовый ввод (диапазон дат / сообщение контрагенту)
# ---------------------------------------------------------------------------

@router.message(lambda m: bool(
    m.from_user and m.text and not m.text.startswith("/")
    and (m.from_user.id in _pending_date or m.from_user.id in _pending_msg)
))
async def ptr_text_input(message: Message):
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

    # Сообщение контрагенту.
    if uid in _pending_msg:
        trade_id = _pending_msg[uid]
        try:
            await message.delete()
        except Exception:
            pass
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            tr = (await db.execute(select(P2PTrade).where(P2PTrade.id == trade_id).limit(1))).scalars().first()
            sender_prof = await p2p_service.get_profile(db, user.id)
            if tr and user.id in (tr.initiator_id, tr.counterpart_id):
                other_id = tr.counterpart_id if tr.initiator_id == user.id else tr.initiator_id
                other_user = (await db.execute(select(User).where(User.id == other_id).limit(1))).scalars().first()
            else:
                other_user = None
        sender_nick = sender_prof.nickname if sender_prof else "?"
        if other_user:
            try:
                await bot.send_message(
                    other_user.telegram_id,
                    t.P2P_TR_MSG_RECEIVED.format(nick=sender_nick, id=tr.public_id, msg=text[:1000]),
                    parse_mode="HTML")
            except Exception:
                log.warning("p2p trade message delivery failed")
        _clear_pending(uid)
        pending_state.clear(uid)
        await render_trade(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=trade_id)
        return

    # Диапазон дат.
    if uid in _pending_date:
        rng = _parse_date_range(text)
        try:
            await message.delete()
        except Exception:
            pass
        if rng is None:
            await bot.send_message(chat_id, t.P2P_TR_BAD_DATE)
            return
        f = _filters.setdefault(uid, _default_filters())
        f["date_from"], f["date_to"] = rng
        f["page"] = 0
        await render_trades(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
