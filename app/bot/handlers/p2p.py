"""
P2P Маркет — главное меню, профиль (свой и чужой), отзывы.

Callback-неймспейсы (взаимно непрефиксные, чтобы роутеры не перехватывали
чужие апдейты):
  • p2p:    — этот модуль (меню, профиль, отзывы, чужой профиль);
  • pset:   — настройки (app.bot.handlers.p2p_settings);
  • pad:    — объявления (позже);
  • ptr:    — сделки (позже).

Рынок ещё не запущен: купля/продажа/создание объявления/мои сделки/мои
объявления — заглушки (alert «в разработке»). Статистика считается из реальных
таблиц p2p_* и пока нулевая.
"""
from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)
from sqlalchemy import select

from app.bot import pending_state
from app.bot.panel import ack
from app.bot.panel import get_current_thread_id, push_text_panel, set_panel_id
from app.db.models import P2PAd, P2PPaymentMethod, P2PProfile, P2PReview
from app.db.session import SessionLocal
from app.bot.emoji import with_icon
from app.i18n import display_ticker
from app.localization import t
from app.services import p2p_service
from app.services.ledger_service import LedgerService

log = logging.getLogger(__name__)
router = Router(name="p2p")
_ledger = LedgerService()

REVIEWS_PER_PAGE = 10

# uid → выбранный период статистики своего профиля ("30d"|"90d"|"all")
_profile_period: dict[int, str] = {}
# uid → {"filter": "all|pos|neg", "page": int}
_reviews_state: dict[int, dict] = {}
# uid → True (ждём новый ник)
_pending_rename: set[int] = set()


# ---------------------------------------------------------------------------
# Общие UI-хелперы (используются и в других p2p-модулях)
# ---------------------------------------------------------------------------

def pager_row(prefix: str, page: int, pages: int) -> list[InlineKeyboardButton]:
    """Полоса переключения страниц: ‹ · k/n · ›. Пустой список если 1 страница."""
    if pages <= 1:
        return []
    prev_page = page - 1 if page > 0 else pages - 1
    next_page = page + 1 if page < pages - 1 else 0
    return [
        InlineKeyboardButton(text="‹", callback_data=f"{prefix}{prev_page}"),
        InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="p2p:noop"),
        InlineKeyboardButton(text="›", callback_data=f"{prefix}{next_page}"),
    ]


def pct_label(pct: int | None) -> str:
    return f"{pct}%" if pct is not None else t.P2P_NONE_DASH


def _profile_link(p2p_id: int, nickname: str) -> str:
    """Жирный ник со вшитой ссылкой-deeplink на P2P-профиль.

    `p2p_id` — публичный P2P-id (id профиля, выдаётся по порядку входа в
    раздел), а НЕ внутренний user_id — чтобы id был переносим."""
    return f'<a href="https://t.me/SegmnBot?start=p2pu_{p2p_id}"><b>{nickname}</b></a>'


def fmt_usd(amount: Decimal) -> str:
    """$79 / $5,485 — без копеек если целое."""
    a = Decimal(amount or 0)
    if a == a.to_integral_value():
        return f"${int(a):,}"
    return f"${a:,.2f}"


def _period_label(period: str) -> str:
    return {
        "30d": t.P2P_PERIOD_30,
        "90d": t.P2P_PERIOD_90,
        "all": t.P2P_PERIOD_ALL,
    }.get(period, t.P2P_PERIOD_30)


def period_row(prefix: str, selected: str) -> list[InlineKeyboardButton]:
    """30д / 90д / Все — выбранный обрамляется точками (· 30д ·)."""
    opts = [("30d", t.P2P_BTN_30D), ("90d", t.P2P_BTN_90D), ("all", t.P2P_BTN_ALL)]
    row = []
    for key, label in opts:
        text = f"· {label} ·" if key == selected else label
        row.append(InlineKeyboardButton(text=text, callback_data=f"{prefix}{key}"))
    return row


def _months_ago(dt: datetime) -> str:
    months = max(0, (datetime.utcnow().year - dt.year) * 12 + datetime.utcnow().month - dt.month)
    if months < 1:
        return t.P2P_AGO_NEW
    if months < 12:
        return t.P2P_AGO_MONTHS.format(n=months)
    years = months // 12
    return t.P2P_AGO_YEARS.format(n=years)


async def stats_block(db, user_id: int, period: str, *, own: bool) -> str:
    """Текстовый блок статистики (общий для своего и чужого профиля)."""
    st = await p2p_service.compute_stats(db, user_id, period)
    title = t.P2P_PROFILE_STATS_TITLE if own else t.P2P_OTHER_STATS_TITLE
    lines = [
        title.format(period=_period_label(period)),
        t.P2P_STAT_TRADES.format(n=st["trades"]),
        t.P2P_STAT_DONE.format(v=pct_label(st["completion_pct"])),
        t.P2P_STAT_TOTAL.format(v=fmt_usd(st["total_usd"])),
        "",
        t.P2P_PAY_TIME.format(v=p2p_service.fmt_duration(st["avg_pay_seconds"]) or t.P2P_NONE_DASH),
        t.P2P_RELEASE_TIME.format(v=p2p_service.fmt_duration(st["avg_release_seconds"]) or t.P2P_NONE_DASH),
    ]
    if not own and st["first_trade_at"]:
        lines.append("")
        lines.append(t.P2P_FIRST_TRADE.format(
            date=st["first_trade_at"].strftime("%d.%m.%Y"),
            ago=_months_ago(st["first_trade_at"]),
        ))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Главное меню
# ---------------------------------------------------------------------------

async def render_p2p_main(*, bot: Bot, chat_id: int, uid: int, uname: str | None):
    # P2P скрыт от юзеров, пока не включён флаг p2p_enabled — единая точка
    # входа (команда /p2p, кнопка menu:p2p, back-кнопки) упирается сюда.
    from app.config import get_settings
    if not getattr(get_settings(), "p2p_enabled", False):
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"🅿️ <b>{t.P2P_MAIN_TITLE}</b>\n\n{t.P2P_SOON}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t.BACK, callback_data="menu:home")],
            ]), parse_mode="HTML", disable_web_preview=True,
        )
        return
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        await p2p_service.ensure_profile(db, user)

    text = f"🅿️ <b>{t.P2P_MAIN_TITLE}</b>\n\n{t.P2P_MAIN_BODY}"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=t.P2P_BTN_BUY, callback_data="pm:buy:1"),
            InlineKeyboardButton(text=t.P2P_BTN_SELL, callback_data="pm:sell:1"),
        ],
        [InlineKeyboardButton(text=t.P2P_BTN_CREATE_AD, callback_data="pad:create")],
        [
            InlineKeyboardButton(callback_data="ptr:open", **with_icon(t.P2P_BTN_MY_TRADES, "5345935163287182855")),
            InlineKeyboardButton(callback_data="pad:list", **with_icon(t.P2P_BTN_MY_ADS, "5345935163287182855")),
        ],
        [InlineKeyboardButton(text=t.P2P_BTN_SETTINGS, callback_data="pset:open")],
        [InlineKeyboardButton(text=t.P2P_BTN_PROFILE, callback_data="p2p:profile")],
        [InlineKeyboardButton(text=t.BACK, callback_data="menu:home")],
    ])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=kb, parse_mode="HTML", disable_web_preview=True,
    )


# ---------------------------------------------------------------------------
# Свой профиль
# ---------------------------------------------------------------------------

async def render_profile(*, bot, chat_id, uid, uname):
    period = _profile_period.get(uid, "30d")
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        profile = await p2p_service.ensure_profile(db, user)
        block = await stats_block(db, user.id, period, own=True)
        rv = await p2p_service.review_summary(db, user.id)

    text = f"👤 {_profile_link(profile.id, profile.nickname)}\n\n{block}"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        period_row("p2p:pp:", period),
        [InlineKeyboardButton(text=t.P2P_BTN_RENAME, callback_data="p2p:rename")],
        [InlineKeyboardButton(
            callback_data="p2p:reviews",
            **with_icon(t.P2P_BTN_MY_REVIEWS.format(total=rv["total"], pct=pct_label(rv["pct"])),
                        "5346105312711578333"),
        )],
        [InlineKeyboardButton(text=t.BACK, callback_data="p2p:open")],
    ])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=kb, parse_mode="HTML", disable_web_preview=True,
    )


# ---------------------------------------------------------------------------
# Изменение имени
# ---------------------------------------------------------------------------

async def render_rename(*, bot, chat_id, uid, uname):
    _pending_rename.add(uid)
    pending_state.mark(uid)
    text = f"⚙️ <b>{t.P2P_RENAME_TITLE}</b>\n\n{t.P2P_RENAME_BODY}"
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t.BACK, callback_data="p2p:profile"),
    ]])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=kb, parse_mode="HTML",
    )


def _clear_pending(uid: int):
    _pending_rename.discard(uid)


pending_state.register_canceler(_clear_pending)


# ---------------------------------------------------------------------------
# Отзывы
# ---------------------------------------------------------------------------

async def render_reviews(*, bot, chat_id, uid, uname):
    st = _reviews_state.setdefault(uid, {"filter": "all", "page": 0})
    flt, page = st["filter"], st["page"]
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        summary = await p2p_service.review_summary(db, user.id)
        conds = [P2PReview.reviewee_id == user.id]
        if flt in ("pos", "neg"):
            conds.append(P2PReview.rating == flt)
        rows = (await db.execute(
            select(P2PReview).where(*conds).order_by(P2PReview.created_at.desc())
        )).scalars().all()

    pages = max(1, (len(rows) + REVIEWS_PER_PAGE - 1) // REVIEWS_PER_PAGE)
    page = min(page, pages - 1)
    st["page"] = page
    chunk = rows[page * REVIEWS_PER_PAGE:(page + 1) * REVIEWS_PER_PAGE]

    filter_row = [
        InlineKeyboardButton(
            text=t.P2P_RV_FILTER_ALL, callback_data="p2p:rvf:all",
            style="success" if flt == "all" else None),
        InlineKeyboardButton(
            text=f"👍 {summary['pos']}", callback_data="p2p:rvf:pos",
            style="success" if flt == "pos" else None),
        InlineKeyboardButton(
            text=f"👎 {summary['neg']}", callback_data="p2p:rvf:neg",
            style="success" if flt == "neg" else None),
    ]
    kb_rows = [filter_row]
    for r in chunk:
        emoji = "👍" if r.rating == "pos" else "👎"
        date = r.created_at.strftime("%d.%m.%y")
        label = f"{emoji} · {fmt_usd(r.amount_usd)} · {date}"
        if r.comment:
            label += " · 💬"
        kb_rows.append([InlineKeyboardButton(text=label, callback_data=f"p2p:rv:{r.id}")])
    if not chunk:
        kb_rows.append([InlineKeyboardButton(text=t.P2P_REVIEWS_EMPTY, callback_data="p2p:noop")])
    pr = pager_row("p2p:rvp:", page, pages)
    if pr:
        kb_rows.append(pr)
    kb_rows.append([InlineKeyboardButton(text=t.BACK, callback_data="p2p:profile")])

    text = f"⭐️ <b>{t.P2P_REVIEWS_TITLE}</b>"
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
        parse_mode="HTML", disable_web_preview=True,
    )


async def _review_popup(callback: CallbackQuery, review_id: int):
    async with SessionLocal() as db:
        review = (await db.execute(
            select(P2PReview).where(P2PReview.id == review_id).limit(1)
        )).scalars().first()
        if review is None:
            ack(callback)
            return
        reviewer = (await db.execute(
            select(P2PProfile).where(P2PProfile.user_id == review.reviewer_id).limit(1)
        )).scalars().first()
    nick = reviewer.nickname if reviewer else t.P2P_ANON
    text = f"{review.comment}\n\n— {nick}" if review.comment else nick
    await callback.answer(text[:200], show_alert=True)


# ---------------------------------------------------------------------------
# Чужой профиль (используется чёрным списком / избранным / позже сделками)
# ---------------------------------------------------------------------------

async def render_user_profile(*, bot, chat_id, uid, uname, target_id: int, period: str = "30d",
                              force_new: bool = False):
    async with SessionLocal() as db:
        viewer = await _ledger.ensure_user(db, uid, uname)
        profile = await p2p_service.get_profile(db, target_id)
        if profile is None:
            await push_text_panel(
                bot=bot, chat_id=chat_id, user_id=uid,
                text=f"👤 <b>?</b>\n\n{t.P2P_USER_NOT_FOUND}",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text=t.BACK, callback_data="p2p:open"),
                ]]), parse_mode="HTML", force_new=force_new,
            )
            return
        block = await stats_block(db, target_id, period, own=False)
        rv = await p2p_service.review_summary(db, target_id)
        ads = await p2p_service.ad_count(db, target_id, only_active=True)
        blocked = await p2p_service.is_blocked(db, viewer.id, target_id)
        fav = await p2p_service.is_favorite(db, viewer.id, target_id)

    text = f"👤 {_profile_link(profile.id, profile.nickname)}\n\n{block}"
    rows = [
        period_row(f"p2p:up:{target_id}:", period),
        [InlineKeyboardButton(text=t.P2P_BTN_ADS_COUNT.format(n=ads), callback_data=f"p2p:user_ads:{target_id}")],
        [InlineKeyboardButton(
            callback_data=f"p2p:user_reviews:{target_id}",
            **with_icon(t.P2P_BTN_REVIEWS_COUNT.format(total=rv["total"], pct=pct_label(rv["pct"])),
                        "5346105312711578333"))],
    ]
    # Заблокировать / в избранное показываем только для ЧУЖОГО профиля —
    # себя самого блокировать/избирать бессмысленно.
    if target_id != viewer.id:
        block_btn = (
            InlineKeyboardButton(callback_data=f"p2p:unblock:{target_id}",
                                 **with_icon(t.P2P_BTN_UNBLOCK, "5346027715537444036"))
            if blocked else
            InlineKeyboardButton(callback_data=f"p2p:block:{target_id}",
                                 **with_icon(t.P2P_BTN_BLOCK, "5346199462689678341"))
        )
        fav_btn = (
            InlineKeyboardButton(callback_data=f"p2p:unfav:{target_id}",
                                 **with_icon(t.P2P_BTN_FAV_DEL, "5345925989237038326"))
            if fav else
            InlineKeyboardButton(callback_data=f"p2p:fav:{target_id}",
                                 **with_icon(t.P2P_BTN_FAV_ADD, "5345937963605859367"))
        )
        rows.append([block_btn, fav_btn])
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="p2p:open")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=kb, parse_mode="HTML", disable_web_preview=True,
        force_new=force_new,
    )


# ---------------------------------------------------------------------------
# Объявления другого пользователя + открытие объявления
# ---------------------------------------------------------------------------

def _fmt_price(rate, fiat: str) -> str:
    r = Decimal(rate or 0)
    rs = f"{r:f}".rstrip("0").rstrip(".") or "0"
    return f"${rs}" if fiat == "USD" else f"{rs} {fiat}"


async def render_user_ads(*, bot, chat_id, uid, uname, target_id: int):
    async with SessionLocal() as db:
        await _ledger.ensure_user(db, uid, uname)
        prof = await p2p_service.get_profile(db, target_id)
        ads = (await db.execute(
            select(P2PAd).where(
                P2PAd.user_id == target_id, P2PAd.status.in_(["active", "hidden"]),
            ).order_by(P2PAd.created_at.desc())
        )).scalars().all()
    nick = prof.nickname if prof else "?"
    rows = []
    for ad in ads:
        tw = t.P2P_TR_TYPE_SELL if ad.ad_type == "sell" else t.P2P_TR_TYPE_BUY
        rows.append([InlineKeyboardButton(
            text=f"{tw} {display_ticker(ad.crypto)} · {_fmt_price(ad.rate_value, ad.fiat_currency)}",
            callback_data=f"p2p:open_ad:{ad.id}")])
    if not ads:
        rows.append([InlineKeyboardButton(text=t.P2P_AD_LIST_EMPTY, callback_data="p2p:noop")])
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data=f"p2p:user:{target_id}")])
    text = f"👤 <b>{nick}</b>\n\n{t.P2P_USER_ADS_BODY}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


async def render_open_ad(*, bot, chat_id, uid, uname, ad_id: int):
    import json
    from app.bot.handlers.p2p_settings import _req_label
    async with SessionLocal() as db:
        await _ledger.ensure_user(db, uid, uname)
        ad = (await db.execute(select(P2PAd).where(P2PAd.id == ad_id).limit(1))).scalars().first()
        if ad is None:
            await render_p2p_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        ids = json.loads(ad.payment_method_ids) if ad.payment_method_ids else []
        methods = []
        for mid in ids:
            r = (await db.execute(
                select(P2PPaymentMethod).where(P2PPaymentMethod.id == mid).limit(1)
            )).scalars().first()
            if r:
                methods.append(r)
    tw = t.P2P_TR_TYPE_SELL if ad.ad_type == "sell" else t.P2P_TR_TYPE_BUY
    title = f"💸 <b>{tw} {display_ticker(ad.crypto)} · {_fmt_price(ad.rate_value, ad.fiat_currency)}</b>"
    rows = [[InlineKeyboardButton(text=_req_label(r), callback_data=f"p2p:open_method:{ad.id}:{r.id}")]
            for r in methods]
    if not methods:
        rows.append([InlineKeyboardButton(text=t.P2P_AD_NO_REQS, callback_data="p2p:noop")])
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data=f"p2p:user_ads:{ad.user_id}")])
    text = f"{title}\n\n{t.P2P_OPEN_AD_BODY}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


# ---------------------------------------------------------------------------
# Отзывы другого пользователя
# ---------------------------------------------------------------------------

# uid → {"target": id, "filter": "all|pos|neg", "page": int}
_user_reviews_state: dict[int, dict] = {}


async def render_user_reviews(*, bot, chat_id, uid, uname, target_id: int | None = None):
    st = _user_reviews_state.setdefault(uid, {"target": target_id, "filter": "all", "page": 0})
    if target_id is not None:
        st["target"] = target_id
    target = st["target"]
    flt, page = st["filter"], st["page"]
    async with SessionLocal() as db:
        await _ledger.ensure_user(db, uid, uname)
        prof = await p2p_service.get_profile(db, target)
        summary = await p2p_service.review_summary(db, target)
        conds = [P2PReview.reviewee_id == target]
        if flt in ("pos", "neg"):
            conds.append(P2PReview.rating == flt)
        rows_db = (await db.execute(
            select(P2PReview).where(*conds).order_by(P2PReview.created_at.desc())
        )).scalars().all()

    pages = max(1, (len(rows_db) + REVIEWS_PER_PAGE - 1) // REVIEWS_PER_PAGE)
    page = min(page, pages - 1)
    st["page"] = page
    chunk = rows_db[page * REVIEWS_PER_PAGE:(page + 1) * REVIEWS_PER_PAGE]

    filter_row = [
        InlineKeyboardButton(text=t.P2P_RV_FILTER_ALL, callback_data="p2p:urf:all",
                             style="success" if flt == "all" else None),
        InlineKeyboardButton(text=f"👍 {summary['pos']}", callback_data="p2p:urf:pos",
                             style="success" if flt == "pos" else None),
        InlineKeyboardButton(text=f"👎 {summary['neg']}", callback_data="p2p:urf:neg",
                             style="success" if flt == "neg" else None),
    ]
    kb_rows = [filter_row]
    for r in chunk:
        emoji = "👍" if r.rating == "pos" else "👎"
        label = f"{emoji} · {fmt_usd(r.amount_usd)} · {r.created_at.strftime('%d.%m.%y')}"
        if r.comment:
            label += " · 💬"
        kb_rows.append([InlineKeyboardButton(text=label, callback_data=f"p2p:rv:{r.id}")])
    if not chunk:
        kb_rows.append([InlineKeyboardButton(text=t.P2P_REVIEWS_EMPTY, callback_data="p2p:noop")])
    pr = pager_row("p2p:urp:", page, pages)
    if pr:
        kb_rows.append(pr)
    kb_rows.append([InlineKeyboardButton(text=t.BACK, callback_data=f"p2p:user:{target}")])
    nick = prof.nickname if prof else "?"
    text = f"⭐️ <b>{nick}</b>"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
                          parse_mode="HTML", disable_web_preview=True)


# ---------------------------------------------------------------------------
# Callback router
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("p2p:"))
async def p2p_callback(callback: CallbackQuery):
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
    # Панель = кликнутое сообщение (см. p2p_trades).
    set_panel_id(chat_id, uid, callback.message.message_id, get_current_thread_id())

    if action == "soon":
        await callback.answer(t.P2P_SOON, show_alert=True)
        return

    if action in ("buy", "sell"):
        await callback.answer(t.P2P_SOON, show_alert=True)
        return

    if action == "open":
        await ack()
        await render_p2p_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "profile":
        await ack()
        await render_profile(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("pp:"):  # period своего профиля
        _profile_period[uid] = action.split(":", 1)[1]
        await ack()
        await render_profile(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "rename":
        # Анти-абуз: смена ника только при ≥10 сделок и ≥80% выполнения.
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            stats = await p2p_service.compute_stats(db, user.id, "all")
        if stats["trades"] < 10 and (stats["completion_pct"] or 0) < 80:
            await callback.answer(t.P2P_RENAME_BLOCKED, show_alert=True)
            return
        await ack()
        await render_rename(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "reviews":
        _reviews_state[uid] = {"filter": "all", "page": 0}
        await ack()
        await render_reviews(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("rvf:"):  # фильтр отзывов
        st = _reviews_state.setdefault(uid, {"filter": "all", "page": 0})
        st["filter"] = action.split(":", 1)[1]
        st["page"] = 0
        await ack()
        await render_reviews(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("rvp:"):  # страница отзывов
        st = _reviews_state.setdefault(uid, {"filter": "all", "page": 0})
        try:
            st["page"] = int(action.split(":", 1)[1])
        except ValueError:
            st["page"] = 0
        await ack()
        await render_reviews(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("rv:"):  # попап отзыва
        try:
            await _review_popup(callback, int(action.split(":", 1)[1]))
        except ValueError:
            await ack()
        return

    if action.startswith("user_ads:"):  # объявления другого юзера
        await ack()
        await render_user_ads(bot=bot, chat_id=chat_id, uid=uid, uname=uname, target_id=int(action.split(":", 1)[1]))
        return

    if action.startswith("user_reviews:"):  # отзывы другого юзера
        tid = int(action.split(":", 1)[1])
        _user_reviews_state[uid] = {"target": tid, "filter": "all", "page": 0}
        await ack()
        await render_user_reviews(bot=bot, chat_id=chat_id, uid=uid, uname=uname, target_id=tid)
        return

    if action.startswith("urf:"):  # фильтр чужих отзывов
        st = _user_reviews_state.get(uid)
        if st:
            st["filter"] = action.split(":", 1)[1]; st["page"] = 0
        await ack()
        await render_user_reviews(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("urp:"):  # страница чужих отзывов
        st = _user_reviews_state.get(uid)
        if st:
            try:
                st["page"] = int(action.split(":", 1)[1])
            except ValueError:
                st["page"] = 0
        await ack()
        await render_user_reviews(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("open_ad:"):  # открыть объявление → выбор способа оплаты
        await ack()
        await render_open_ad(bot=bot, chat_id=chat_id, uid=uid, uname=uname, ad_id=int(action.split(":", 1)[1]))
        return

    if action.startswith("open_method:"):  # выбран способ → запуск сделки (логика позже)
        await callback.answer(t.P2P_SOON, show_alert=True)
        return

    if action.startswith("user:"):  # открыть чужой профиль
        try:
            target = int(action.split(":", 1)[1])
        except ValueError:
            await ack()
            return
        await ack()
        await render_user_profile(bot=bot, chat_id=chat_id, uid=uid, uname=uname, target_id=target)
        return

    if action.startswith("up:"):  # период чужого профиля: up:{target}:{period}
        parts = action.split(":")
        if len(parts) >= 3:
            await ack()
            await render_user_profile(
                bot=bot, chat_id=chat_id, uid=uid, uname=uname,
                target_id=int(parts[1]), period=parts[2])
        else:
            await ack()
        return

    if action.startswith(("block:", "unblock:", "fav:", "unfav:")):
        verb, _, sid = action.partition(":")
        try:
            target = int(sid)
        except ValueError:
            await ack()
            return
        async with SessionLocal() as db:
            viewer = await _ledger.ensure_user(db, uid, uname)
            if verb in ("block", "unblock"):
                await p2p_service.toggle_block(db, viewer.id, target)
            else:
                await p2p_service.toggle_favorite(db, viewer.id, target)
        await ack()
        await render_user_profile(bot=bot, chat_id=chat_id, uid=uid, uname=uname, target_id=target)
        return


# ---------------------------------------------------------------------------
# Текстовый ввод (новый ник)
# ---------------------------------------------------------------------------

@router.message(lambda m: bool(
    m.from_user and m.text and not m.text.startswith("/")
    and m.from_user.id in _pending_rename
))
async def p2p_text_input(message: Message):
    if not message.from_user or not message.text or not message.bot:
        return
    uid = message.from_user.id
    uname = message.from_user.username
    bot = message.bot
    chat_id = message.chat.id

    if not pending_state.fresh(uid):
        _clear_pending(uid)
        pending_state.clear(uid)
        return

    nick = message.text.strip()
    try:
        await message.delete()
    except Exception:
        pass

    if len(nick) >= 20 or not nick:
        await bot.send_message(chat_id, t.P2P_RENAME_TOO_LONG)
        return

    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        profile = await p2p_service.ensure_profile(db, user)
        taken = (await db.execute(
            select(P2PProfile.id).where(
                P2PProfile.nickname == nick, P2PProfile.user_id != user.id,
            ).limit(1)
        )).first()
        if taken:
            await bot.send_message(chat_id, t.P2P_RENAME_TAKEN)
            return
        profile.nickname = nick
        await db.commit()

    _clear_pending(uid)
    pending_state.clear(uid)
    await render_profile(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
