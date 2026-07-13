"""
P2P Маркет — просмотр и подбор ордеров (callback-неймспейс `pm:`).

Поток: Купить/Продать → выбор криптовалюты → выбор способа оплаты → список
ордеров (с переключателем сортировки) → карточка ордера. Сама сделка
(сумма → кошелёк → подтверждение → создание/приём) — отдельный модуль/шаг.

Рынок работает в валюте, выбранной юзером в Настройках P2P
(p2p_profiles.display_currency). Показываются только активные объявления в
этой фиатной валюте.

Сторона:
  • buy  — юзер покупает крипту → матчим объявления продавцов (ad_type='sell'),
           лучшая цена = минимальная.
  • sell — юзер продаёт крипту → матчим объявления покупателей (ad_type='buy'),
           лучшая цена = максимальная.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from decimal import Decimal

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select

from app.bot import pending_state
from app.bot.handlers.p2p import _fmt_price, fmt_usd, pct_label
from app.bot.keyboards import _coin_pagination_buttons
from app.bot.emoji import coin_tg, fiat_tg, with_icon
from app.bot.panel import ack
from app.bot.panel import get_current_thread_id, push_text_panel, set_panel_id
from app.db.models import (
    Account, AccountType, P2PAd, P2PPaymentMethod, P2PProfile, P2PReview,
    P2PTrade, User,
)
from app.db.session import SessionLocal
from app.i18n import display_ticker
from app.localization import t
from app.services import notification_service as notif_svc
from app.services import p2p_contract_service as contract
from app.services import p2p_escrow_service as escrow
from app.services import p2p_service
from app.services.keyed_lock import keyed_lock
from app.services.ledger_service import LedgerService
from app.services.security import SecretCipher
from app.services.send_service import SendError

log = logging.getLogger(__name__)
router = Router(name="p2p_market")
_TRADES_ICON = '<tg-emoji emoji-id="5345935163287182855">🧾</tg-emoji>'
_ledger = LedgerService()
_cipher = SecretCipher()

PER_PAGE = 8
ACCEPT_TIMEOUT_MIN = 10  # сколько у продавца на принятие сделки
DISPUTE_CHAT_ID = -1003718964186  # чат поддержки/арбитража споров

# uid → черновик создаваемой сделки
_trade_draft: dict[int, dict] = {}
_pending_amount: set[int] = set()
_pending_dispute: dict[int, int] = {}      # uid → trade_id (ждём текст спора)
_pending_proof: dict[int, int] = {}        # uid → trade_id (ждём скрин/файл оплаты)
_pending_admin_reply: dict[int, tuple] = {}  # admin_uid → (target_tg_id, trade_public_id)
_pending_review: dict[int, tuple] = {}     # uid → (trade_id, verdict) (ждём коммент к отзыву)

# Анти-абуз: >5 отмен за 10 мин → бан на час.
_churn: dict[int, list[float]] = {}
_ban_until: dict[int, float] = {}
CHURN_LIMIT = 5
CHURN_WINDOW = 600
BAN_DURATION = 3600


def _record_cancel(uid: int) -> None:
    import time as _t
    now = _t.time()
    lst = [ts for ts in _churn.get(uid, []) if now - ts < CHURN_WINDOW]
    lst.append(now)
    _churn[uid] = lst
    if len(lst) > CHURN_LIMIT:
        _ban_until[uid] = now + BAN_DURATION


def _ban_minutes_left(uid: int) -> int:
    import time as _t
    left = _ban_until.get(uid, 0) - _t.time()
    return max(0, int((left + 59) // 60)) if left > 0 else 0


def _clear_pending(uid: int):
    _pending_amount.discard(uid)
    _pending_dispute.pop(uid, None)
    _pending_review.pop(uid, None)
    _pending_proof.pop(uid, None)


pending_state.register_canceler(_clear_pending)

# Полные имена криптовалют для строк списка («Tether (USDT)»).
CRYPTO_NAMES = {
    "USDT": "Tether", "TON": "GRAM", "NOT": "Notcoin", "USDC": "USD Coin",
    "DOGS": "Dogs", "HMSTR": "Hamster", "MAJOR": "Major", "CATI": "Catizen",
    "JETTON": "Jetton",
}
# Порядок-приоритет в списке криптовалют (дальше — по числу ордеров).
_CRYPTO_PRIORITY = {"USDT": 0, "TON": 1}

# uid → выбранная сортировка ордеров: price|volume|min
_order_sort: dict[int, str] = {}


def _crypto_label(sym: str) -> str:
    tk = display_ticker(sym)
    name = CRYPTO_NAMES.get(sym.upper(), tk)
    return f"{name} ({tk})" if name != tk else tk


def _opp_type(side: str) -> str:
    return "sell" if side == "buy" else "buy"


def _best_price(rates: list[Decimal], side: str) -> Decimal:
    return min(rates) if side == "buy" else max(rates)


def _method_base(method_key: str) -> str:
    return "sbp" if method_key.startswith("sbp_") else method_key


def _method_base_label(base: str) -> str:
    return "СБП" if base == "sbp" else p2p_service.method_label(base)


def _num_pager(prefix: str, page: int, total_pages: int) -> list[InlineKeyboardButton]:
    """Нумерованный переключатель (как в кошельке): до 5 кнопок-страниц."""
    if total_pages <= 1:
        return []
    return [
        InlineKeyboardButton(text=lbl, callback_data=(f"{prefix}{p}" if p != page else "p2p:noop"))
        for lbl, p in _coin_pagination_buttons(page, total_pages)
    ]


async def _user_fiat(uid: int, uname: str | None) -> str:
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        prof = await p2p_service.ensure_profile(db, user)
        return prof.display_currency or "USD"


async def _active_ads(db, side: str, fiat: str, crypto: str | None = None,
                      exclude_user_id: int | None = None) -> list[P2PAd]:
    conds = [P2PAd.status == "active", P2PAd.ad_type == _opp_type(side), P2PAd.fiat_currency == fiat]
    if crypto:
        conds.append(P2PAd.crypto == crypto)
    if exclude_user_id is not None:
        conds.append(P2PAd.user_id != exclude_user_id)  # нельзя торговать с собой
    ads = (await db.execute(select(P2PAd).where(*conds))).scalars().all()
    return await _drop_quiet_ads(db, ads)


async def _drop_quiet_ads(db, ads: list[P2PAd]) -> list[P2PAd]:
    """Убирает объявления, чьи владельцы сейчас в «тихих часах» (по их локальному
    часовому поясу). Одним запросом тянем tz + окно тихих часов всех владельцев."""
    if not ads:
        return ads
    owner_ids = {a.user_id for a in ads}
    rows = (await db.execute(
        select(User.id, User.timezone, P2PProfile.quiet_from, P2PProfile.quiet_to)
        .outerjoin(P2PProfile, P2PProfile.user_id == User.id)
        .where(User.id.in_(owner_ids))
    )).all()
    quiet: dict[int, tuple] = {uid: (tz, qf, qt) for uid, tz, qf, qt in rows}
    out = []
    for ad in ads:
        tz, qf, qt = quiet.get(ad.user_id, (None, None, None))
        if p2p_service.is_quiet_now(qf, qt, tz):
            continue
        out.append(ad)
    return out


async def _ad_method_bases(db, ad: P2PAd) -> set[str]:
    ids = json.loads(ad.payment_method_ids) if ad.payment_method_ids else []
    if not ids:
        return set()
    rows = (await db.execute(
        select(P2PPaymentMethod.method_key).where(P2PPaymentMethod.id.in_(ids))
    )).scalars().all()
    return {_method_base(k) for k in rows}


async def _has_lightning(db, user_id: int) -> bool:
    """⚡️ если из последних 10 завершённых сделок ≥8 закрылись быстрее 5 минут."""
    rows = (await db.execute(
        select(P2PTrade).where(
            ((P2PTrade.initiator_id == user_id) | (P2PTrade.counterpart_id == user_id)),
            P2PTrade.status == "completed",
        ).order_by(P2PTrade.completed_at.desc()).limit(10)
    )).scalars().all()
    if len(rows) < 10:
        return False
    fast = 0
    for tr in rows:
        if tr.completed_at and tr.created_at and (tr.completed_at - tr.created_at) <= timedelta(minutes=5):
            fast += 1
    return fast >= 8


# ---------------------------------------------------------------------------
# Шаг 1 — выбор криптовалюты
# ---------------------------------------------------------------------------

async def render_pick_crypto(*, bot, chat_id, uid, uname, side: str, page: int = 1):
    fiat = await _user_fiat(uid, uname)
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        ads = await _active_ads(db, side, fiat, exclude_user_id=user.id)
    # агрегируем по крипте
    by_crypto: dict[str, list[Decimal]] = {}
    for ad in ads:
        by_crypto.setdefault(ad.crypto, []).append(Decimal(ad.rate_value or 0))
    items = []
    for sym, rates in by_crypto.items():
        items.append((sym, _best_price(rates, side), len(rates)))
    # сортировка: USDT, TON, далее по числу ордеров desc
    items.sort(key=lambda x: (_CRYPTO_PRIORITY.get(x[0].upper(), 99), -x[2]))

    total_pages = max(1, (len(items) + PER_PAGE - 1) // PER_PAGE)
    page = max(1, min(page, total_pages))
    chunk = items[(page - 1) * PER_PAGE: page * PER_PAGE]

    rows = []
    for sym, price, cnt in chunk:
        rows.append([InlineKeyboardButton(
            text=f"{_crypto_label(sym)} · {_fmt_price(price, fiat)} · {cnt}",
            callback_data=f"pm:cr:{side}:{sym}:1")])
    if not chunk:
        rows.append([InlineKeyboardButton(text=t.PM_NO_CRYPTO, callback_data="p2p:noop")])
    pager = _num_pager(f"pm:bp:{side}:", page, total_pages)
    if pager:
        rows.append(pager)
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="p2p:open")])

    emoji = "📈" if side == "buy" else "📉"
    title = t.PM_BUY_TITLE if side == "buy" else t.PM_SELL_TITLE
    body = t.PM_PICK_CRYPTO_BUY if side == "buy" else t.PM_PICK_CRYPTO_SELL
    text = f"{emoji} <b>{title}</b>\n\n{body}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


# ---------------------------------------------------------------------------
# Шаг 2 — выбор способа оплаты
# ---------------------------------------------------------------------------

async def render_pick_method(*, bot, chat_id, uid, uname, side: str, crypto: str, page: int = 1):
    fiat = await _user_fiat(uid, uname)
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        ads = await _active_ads(db, side, fiat, crypto, exclude_user_id=user.id)
        # агрегируем по базовому способу оплаты
        by_method: dict[str, list[Decimal]] = {}
        for ad in ads:
            bases = await _ad_method_bases(db, ad)
            for b in bases:
                by_method.setdefault(b, []).append(Decimal(ad.rate_value or 0))
    items = [(b, _best_price(r, side), len(r)) for b, r in by_method.items()]
    # покупка — от меньшей цены к большей, продажа — от большей к меньшей
    items.sort(key=lambda x: x[1], reverse=(side == "sell"))

    total_pages = max(1, (len(items) + PER_PAGE - 1) // PER_PAGE)
    page = max(1, min(page, total_pages))
    chunk = items[(page - 1) * PER_PAGE: page * PER_PAGE]

    rows = []
    for base, price, cnt in chunk:
        rows.append([InlineKeyboardButton(
            text=f"{_method_base_label(base)} · {_fmt_price(price, fiat)} · {cnt}",
            callback_data=f"pm:m:{side}:{crypto}:{base}:1")])
    if not chunk:
        rows.append([InlineKeyboardButton(text=t.PM_NO_METHODS, callback_data="p2p:noop")])
    pager = _num_pager(f"pm:mp:{side}:{crypto}:", page, total_pages)
    if pager:
        rows.append(pager)
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data=f"pm:{side}:1")])

    emoji = "📈" if side == "buy" else "📉"
    title = t.PM_BUY_TITLE if side == "buy" else t.PM_SELL_TITLE
    body = (t.PM_PICK_METHOD_BUY if side == "buy" else t.PM_PICK_METHOD_SELL).format(
        crypto=display_ticker(crypto), fiat=fiat)
    text = f"{emoji} <b>{title}</b>\n\n{body}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


# ---------------------------------------------------------------------------
# Шаг 3 — список ордеров
# ---------------------------------------------------------------------------

_SORT_CYCLE = {"price": "volume", "volume": "min", "min": "price"}


async def render_orders(*, bot, chat_id, uid, uname, side: str, crypto: str, method: str, page: int = 1):
    fiat = await _user_fiat(uid, uname)
    sort = _order_sort.get(uid, "price")
    async with SessionLocal() as db:
        viewer = await _ledger.ensure_user(db, uid, uname)
        ads = await _active_ads(db, side, fiat, crypto, exclude_user_id=viewer.id)
        # фильтр по способу оплаты
        filtered = []
        for ad in ads:
            if method in await _ad_method_bases(db, ad):
                filtered.append(ad)
        # сортировка
        if sort == "price":
            filtered.sort(key=lambda a: Decimal(a.rate_value or 0), reverse=(side == "sell"))
        elif sort == "volume":
            filtered.sort(key=lambda a: Decimal(a.amount_crypto or 0), reverse=True)
        else:  # min limit
            filtered.sort(key=lambda a: Decimal(a.min_limit or 0))

        total_pages = max(1, (len(filtered) + PER_PAGE - 1) // PER_PAGE)
        page = max(1, min(page, total_pages))
        chunk = filtered[(page - 1) * PER_PAGE: page * PER_PAGE]

        rows = []
        sort_lbl = {"price": t.PM_SORT_PRICE, "volume": t.PM_SORT_VOLUME, "min": t.PM_SORT_MIN}[sort]
        rows.append([InlineKeyboardButton(
            text=sort_lbl, callback_data=f"pm:srt:{side}:{crypto}:{method}:{page}")])
        for ad in chunk:
            prof = await p2p_service.get_profile(db, ad.user_id)
            nick = prof.nickname if prof else "?"
            bolt = "⚡️ " if await _has_lightning(db, ad.user_id) else ""
            rate = Decimal(ad.rate_value or 0) or Decimal("1")
            min_f = Decimal(ad.min_limit or 0)
            max_f = Decimal(ad.max_limit) if ad.max_limit is not None else (Decimal(ad.amount_crypto or 0) * rate)
            rows.append([InlineKeyboardButton(
                text=f"{bolt}{nick} · {_fmt_price(ad.rate_value, fiat)} · {_short(min_f)}-{_short(max_f)}",
                callback_data=f"pm:ord:{ad.id}")])
    if not chunk:
        rows.append([InlineKeyboardButton(text=t.PM_NO_ORDERS, callback_data="p2p:noop")])
    pager = _num_pager(f"pm:op:{side}:{crypto}:{method}:", page, total_pages)
    if pager:
        rows.append(pager)
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data=f"pm:cr:{side}:{crypto}:1")])

    emoji = "📈" if side == "buy" else "📉"
    title = t.PM_BUY_TITLE if side == "buy" else t.PM_SELL_TITLE
    body = (t.PM_ORDERS_BUY if side == "buy" else t.PM_ORDERS_SELL).format(
        crypto=display_ticker(crypto), fiat=fiat, method=_method_base_label(method))
    text = f"{emoji} <b>{title}</b>\n\n{body}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


def _short(v: Decimal) -> str:
    """1 000 → 1k, 19050 → 19.05k (компактные лимиты в строке ордера)."""
    v = Decimal(v or 0)
    if v >= 1000:
        k = (v / 1000).quantize(Decimal("0.01")).normalize()
        return f"{k}k"
    return f"{v.quantize(Decimal('1')) if v == v.to_integral_value() else v.quantize(Decimal('0.01'))}"


# ---------------------------------------------------------------------------
# Шаг 4 — карточка ордера
# ---------------------------------------------------------------------------

async def render_order(*, bot, chat_id, uid, uname, ad_id: int, with_reviews: bool = False):
    async with SessionLocal() as db:
        await _ledger.ensure_user(db, uid, uname)
        ad = (await db.execute(select(P2PAd).where(P2PAd.id == ad_id).limit(1))).scalars().first()
        if ad is None or ad.status != "active":
            await render_p2p_main_fallback(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        prof = await p2p_service.get_profile(db, ad.user_id)
        stats = await p2p_service.compute_stats(db, ad.user_id, "all")
        rv = await p2p_service.review_summary(db, ad.user_id)
        method_ids = json.loads(ad.payment_method_ids) if ad.payment_method_ids else []
        method_label = "—"
        if method_ids:
            r = (await db.execute(
                select(P2PPaymentMethod).where(P2PPaymentMethod.id == method_ids[0]).limit(1)
            )).scalars().first()
            if r:
                method_label = p2p_service.method_label(r.method_key)
        bolt = "⚡️ " if await _has_lightning(db, ad.user_id) else "👤 "

    crypto, fiat = display_ticker(ad.crypto), ad.fiat_currency
    rate = Decimal(ad.rate_value or 0) or Decimal("1")
    vol_c = Decimal(ad.amount_crypto or 0)
    min_f = Decimal(ad.min_limit or 0)
    max_f = Decimal(ad.max_limit) if ad.max_limit is not None else (vol_c * rate)
    nick = prof.nickname if prof else "?"
    link = f"https://t.me/SegmnBot?start=p2pu_{prof.id}" if prof else "#"

    lines = [
        f"{_TRADES_ICON} <b>{t.PM_ORDER_NUM.format(id=ad.public_id)}</b>", "",
        f"{bolt}<a href=\"{link}\">{nick}</a>",
        t.P2P_TR_COUNTERPART_STATS.format(
            n=stats["trades"],
            done=(f"{stats['completion_pct']}%" if stats["completion_pct"] is not None else "—"),
            vol=fmt_usd(stats["total_usd"]),
            pct=(f"{rv['pct']}%" if rv["pct"] is not None else "—")),
        "",
        f"<b>{t.P2P_TR_PRICE.format(cico=coin_tg(ad.crypto, '🪙'), fico=fiat_tg(ad.fiat_currency), crypto=crypto, rate=_short(rate), fiat=fiat)}</b>", "",
        t.PM_AVAILABLE.format(v=f"{coin_tg(ad.crypto, '🪙')} {_short(vol_c)} {crypto}"),
        t.PM_LIMITS.format(
            fico=fiat_tg(ad.fiat_currency), cico=coin_tg(ad.crypto, '🪙'),
            fmin=_short(min_f), fmax=_short(max_f), fiat=fiat,
            cmin=_short(min_f / rate), cmax=_short(max_f / rate), crypto=crypto),
        "",
        t.P2P_TR_METHOD.format(v=method_label),
        t.PM_PAYTIME.format(n=ad.payment_time_min),
    ]
    if ad.description:
        lines += ["", t.P2P_TR_CONDITIONS, f"<blockquote expandable>{ad.description}</blockquote>"]

    # side с точки зрения смотрящего: ad sell → юзер покупает; ad buy → продаёт
    side = "buy" if ad.ad_type == "sell" else "sell"
    act_text = (t.PM_BTN_BUY if side == "buy" else t.PM_BTN_SELL).format(crypto=crypto)
    rv_kwargs = ({"text": t.PM_CLOSE_REVIEWS} if with_reviews
                 else with_icon(t.P2P_BTN_REVIEWS_COUNT.format(total=rv["total"], pct=pct_label(rv["pct"])),
                                "5346105312711578333"))
    kb_rows = [
        [InlineKeyboardButton(text=act_text, callback_data=f"pm:start:{ad.id}")],
        [InlineKeyboardButton(
            callback_data=(f"pm:ord:{ad.id}" if with_reviews else f"pm:ordrv:{ad.id}"),
            **rv_kwargs)],
    ]

    if with_reviews:
        async with SessionLocal() as db:
            revs = (await db.execute(
                select(P2PReview).where(P2PReview.reviewee_id == ad.user_id)
                .order_by(P2PReview.created_at.desc()).limit(10)
            )).scalars().all()
        for r in revs:
            emoji = "👍" if r.rating == "pos" else "👎"
            lbl = f"{emoji} · {fmt_usd(r.amount_usd)} · {r.created_at.strftime('%d.%m.%y')}"
            if r.comment:
                lbl += " · 💬"
            kb_rows.append([InlineKeyboardButton(text=lbl, callback_data=f"p2p:rv:{r.id}")])
        if not revs:
            kb_rows.append([InlineKeyboardButton(text=t.P2P_REVIEWS_EMPTY, callback_data="p2p:noop")])

    kb_rows.append([InlineKeyboardButton(text=t.BACK, callback_data="p2p:open")])
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text="\n".join(lines),
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
                          parse_mode="HTML", disable_web_preview=True)


async def render_p2p_main_fallback(*, bot, chat_id, uid, uname):
    from app.bot.handlers.p2p import render_p2p_main
    await render_p2p_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)


# ---------------------------------------------------------------------------
# Создание сделки: сумма → кошелёк → подтверждение → создать
# ---------------------------------------------------------------------------

def _ad_limits(ad: P2PAd) -> tuple[Decimal, Decimal, Decimal]:
    """(rate, min_fiat, max_fiat) с дефолтом max = объём×курс."""
    rate = Decimal(ad.rate_value or 0) or Decimal("1")
    min_f = Decimal(ad.min_limit or 0)
    max_f = Decimal(ad.max_limit) if ad.max_limit is not None else (Decimal(ad.amount_crypto or 0) * rate)
    return rate, min_f, max_f


async def _load_active_ad(db, ad_id: int) -> P2PAd | None:
    ad = (await db.execute(select(P2PAd).where(P2PAd.id == ad_id).limit(1))).scalars().first()
    return ad if (ad and ad.status == "active") else None


async def _reduce_ad_volume(db, ad_id: int, amount: Decimal) -> None:
    """Списать объём с объявления (резерв при принятии сделки). Деактивирует,
    если остатка не хватает на минимальную сделку."""
    ad = (await db.execute(select(P2PAd).where(P2PAd.id == ad_id).limit(1))).scalars().first()
    if not ad:
        return
    rem = Decimal(ad.amount_crypto or 0) - Decimal(amount or 0)
    ad.amount_crypto = rem if rem > 0 else Decimal("0")
    rate = Decimal(ad.rate_value or 0) or Decimal("1")
    min_c = Decimal(ad.min_limit or 0) / rate
    if ad.status in ("active", "hidden") and (ad.amount_crypto <= 0 or (min_c > 0 and ad.amount_crypto < min_c)):
        ad.status = "inactive"


async def _restore_ad_volume(db, ad_id: int, amount: Decimal) -> None:
    """Вернуть объём объявлению (отмена сделки с возвратом фриза)."""
    ad = (await db.execute(select(P2PAd).where(P2PAd.id == ad_id).limit(1))).scalars().first()
    if not ad:
        return
    ad.amount_crypto = Decimal(ad.amount_crypto or 0) + Decimal(amount or 0)
    rate = Decimal(ad.rate_value or 0) or Decimal("1")
    min_c = Decimal(ad.min_limit or 0) / rate
    if ad.status == "inactive" and ad.amount_crypto > 0 and (min_c <= 0 or ad.amount_crypto >= min_c):
        ad.status = "active"


async def _primary_account(db, user_id: int) -> Account | None:
    acc = (await db.execute(select(Account).where(
        Account.user_id == user_id, Account.account_type == AccountType.TON_WALLET,
        Account.is_active.is_(True), Account.is_favorite.is_(True),
    ).limit(1))).scalars().first()
    if acc is None:
        acc = (await db.execute(select(Account).where(
            Account.user_id == user_id, Account.account_type == AccountType.TON_WALLET,
            Account.is_active.is_(True),
        ).order_by(Account.id).limit(1))).scalars().first()
    return acc


async def _account_crypto_balance(account, crypto: str) -> Decimal:
    """Баланс конкретного кошелька в валюте `crypto` (0 при ошибке чтения)."""
    if account is None:
        return Decimal("0")
    from app.bot.handlers.profile import _fetch_wallet_coins
    try:
        coins, _ = await _fetch_wallet_coins(account)
    except Exception:
        return Decimal("0")
    total = Decimal("0")
    for c in coins:
        if (c.get("symbol") or "").upper() == crypto.upper():
            total += Decimal(c.get("amount") or 0)
    return total


async def _resolve_parties(db, tr: P2PTrade) -> tuple[Account | None, str | None]:
    """(seller_account — кто отдаёт крипту, buyer_address — куда её слать)."""
    if tr.trade_type == "sell":  # инициатор продаёт
        seller = await _ledger.get_account_by_id(db, tr.initiator_id, tr.initiator_account_id) \
            if tr.initiator_account_id else None
        buyer_acc = await _primary_account(db, tr.counterpart_id)
    else:  # инициатор покупает → продавец = владелец объявления
        seller = await _primary_account(db, tr.counterpart_id)
        buyer_acc = await _ledger.get_account_by_id(db, tr.initiator_id, tr.initiator_account_id) \
            if tr.initiator_account_id else None
    return seller, (buyer_acc.external_ref if buyer_acc else None)


def _buyer_seller_ids(tr: P2PTrade) -> tuple[int, int]:
    """(buyer_user_id, seller_user_id)."""
    if tr.trade_type == "buy":
        return tr.initiator_id, tr.counterpart_id
    return tr.counterpart_id, tr.initiator_id


def _use_contract(uid: int | None = None) -> bool:
    """Идёт ли сделка через смарт-контракт-эскроу: фичефлаг + контроллер задан.

    Если задан бело-список тест-аккаунтов (P2P_CONTRACT_TEST_UIDS) — контракт
    включается ТОЛЬКО для этих Telegram ID (безопасный mainnet-прогон), иначе
    для всех."""
    from app.config import get_settings
    s = get_settings()
    if not (bool(s.p2p_use_contract) and contract.is_configured()):
        return False
    allow = [x.strip() for x in (s.p2p_contract_test_uids or "").split(",") if x.strip()]
    if allow:
        return uid is not None and str(uid) in allow
    return True


async def _coin_meta(account, symbol: str) -> tuple[str | None, int]:
    """(jetton_master, decimals) для монеты `symbol` на кошельке. Для TON — (None, 9)."""
    if (symbol or "").upper() == "TON":
        return None, 9
    from app.bot.handlers.profile import _fetch_wallet_coins
    try:
        coins, _ = await _fetch_wallet_coins(account)
    except Exception:
        return None, 9
    for c in coins:
        if (c.get("symbol") or "").upper() == symbol.upper():
            return (c.get("master_address") or None), int(c.get("decimals") or 9)
    return None, 9


def _seller_deposit(amount: Decimal, uid: int | None = None) -> Decimal:
    """Сколько продавец реально морозит. Контракт: сумма+комиссия (комиссия
    сверху, покупатель получает полную сумму). Старый эскроу: ровно сумма
    (комиссия вычитается из выплаты покупателю при релизе)."""
    if _use_contract(uid):
        return (amount * (Decimal(1) + p2p_service.P2P_SELL_FEE_PCT))
    return amount


async def _escrow_msg(bot, chat_id: int, text: str) -> None:
    """Статус-сообщение эскроу в ТЕКУЩИЙ топик (тред), а не в общий чат с ботом.
    Премиумизирует эмодзи (⏳ и т.п.) — требует parse_mode HTML."""
    from app.bot.emoji import premiumize
    thread = get_current_thread_id()
    text = premiumize(text)
    try:
        await bot.send_message(chat_id, text, message_thread_id=thread, parse_mode="HTML")
    except Exception:
        try:
            await bot.send_message(chat_id, text, parse_mode="HTML")
        except Exception:
            pass


async def _contract_lock(*, seller_acc, buyer_addr: str, tr: P2PTrade) -> tuple[str, str]:
    """Деплой пер-сделочного контракта и фандинг депозитом продавца.

    Возвращает (escrow_address, lock_tx). Бросает при провале. TON — продавец
    деплоит+фандит одним сообщением; джеттон — контроллер деплоит, фиксирует
    jetton-кошелёк, затем продавец переводит джеттоны на адрес контракта."""
    seed = _cipher.decrypt(seller_acc.encrypted_secret)
    seller_addr = seller_acc.external_ref
    amount = Decimal(tr.amount_crypto)
    if (tr.crypto or "").upper() == "TON":
        return await contract.deploy_and_fund_ton(
            seller_seed=seed, seller_address=seller_addr, buyer=buyer_addr,
            trade_id=tr.id, amount=amount)
    # Джеттон-путь.
    master, decimals = await _coin_meta(seller_acc, tr.crypto)
    if not master:
        raise RuntimeError(f"no jetton master for {tr.crypto}")
    escrow_addr, tx = await contract.deploy_jetton(
        buyer=buyer_addr, seller=seller_addr, trade_id=tr.id, symbol=tr.crypto,
        amount=amount, decimals=decimals, jetton_master=master)
    jw = await contract.compute_jetton_wallet(
        jetton_master=master, escrow_address=escrow_addr)
    await contract.set_jetton_wallet(escrow_address=escrow_addr, wallet_address=jw)
    # Продавец переводит депозит (сумма+комиссия) на адрес контракта; его
    # jetton-кошелёк уведомит контракт → funded.
    from app.services.send_service import execute_transfer
    deposit = _seller_deposit(amount)
    await execute_transfer(
        seed_phrase=seed, from_address=seller_addr, to_address=escrow_addr,
        symbol=tr.crypto, amount=deposit, memo="p2p-lock",
        fee_amount=Decimal("0"), fee_symbol=None,
        jetton_master=master, jetton_decimals=decimals)
    return escrow_addr, tx


async def _amount_usd(db, tr: P2PTrade) -> Decimal:
    if tr.fiat_currency == "USD":
        return Decimal(tr.amount_fiat or 0)
    try:
        from app.services import p2p_rate_service
        rate = await p2p_rate_service.usd_to_fiat(db, tr.fiat_currency)
        return (Decimal(tr.amount_fiat or 0) / rate) if rate else Decimal("0")
    except Exception:
        return Decimal("0")


async def _finalize_review(*, bot, chat_id, uid, uname, trade_id, verdict, comment):
    """Создаёт отзыв (с опц. комментом) и уведомляет получателя в ОБЩИЙ чат."""
    reviewee_id = None
    pid = ""
    reviewer_nick = "?"
    notify_review = False
    notify_silent = False
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        tr = (await db.execute(select(P2PTrade).where(P2PTrade.id == trade_id).limit(1))).scalars().first()
        if tr is None or tr.status != "completed" or user.id not in (tr.initiator_id, tr.counterpart_id):
            await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=trade_id)
            return
        existing = (await db.execute(select(P2PReview).where(
            P2PReview.trade_id == tr.id, P2PReview.reviewer_id == user.id).limit(1))).scalars().first()
        if existing is None:
            reviewee_id = tr.counterpart_id if tr.initiator_id == user.id else tr.initiator_id
            usd = await _amount_usd(db, tr)
            db.add(P2PReview(trade_id=tr.id, reviewer_id=user.id, reviewee_id=reviewee_id,
                             rating=verdict, amount_usd=usd, comment=(comment or None)))
            await db.commit()
            pid = tr.public_id
            rp = await p2p_service.get_profile(db, user.id)
            reviewer_nick = rp.nickname if rp else "?"
            notify_review, notify_silent = await notif_svc.resolve(db, reviewee_id, "p2p_new_review")
    if reviewee_id and notify_review:
        emoji = "👍" if verdict == "pos" else "👎"
        msg = t.PM_REVIEW_NOTIFY.format(emoji=emoji, id=pid, nick=reviewer_nick)
        if comment:
            msg += "\n\n" + t.PM_REVIEW_NOTIFY_COMMENT.format(comment=comment)
        await _notify(bot, reviewee_id, msg, trade_id, to_general=True,
                      disable_notification=notify_silent)
    await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=trade_id)


async def render_trade_amount(*, bot, chat_id, uid, uname):
    d = _trade_draft[uid]
    async with SessionLocal() as db:
        ad = await _load_active_ad(db, d["ad_id"])
    if ad is None:
        await render_p2p_main_fallback(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    side, unit = d["side"], d.get("unit", "crypto")
    crypto, fiat = display_ticker(ad.crypto), ad.fiat_currency
    rate, min_f, max_f = _ad_limits(ad)
    min_c, max_c = min_f / rate, max_f / rate

    def in_unit(c_val, f_val):
        return f"{_short(c_val)} {crypto}" if unit == "crypto" else f"{_short(f_val)} {fiat}"

    if side == "buy":
        body = (t.PM_BUY_AMOUNT_CRYPTO if unit == "crypto" else t.PM_BUY_AMOUNT_FIAT)
    else:
        body = (t.PM_SELL_AMOUNT_CRYPTO if unit == "crypto" else t.PM_SELL_AMOUNT_FIAT)
    lines = [
        f"{'📈' if side == 'buy' else '📉'} <b>{(t.PM_BTN_BUY if side=='buy' else t.PM_BTN_SELL).format(crypto=crypto)}</b>", "",
        body.format(crypto=crypto, fiat=fiat), "",
        t.P2P_TR_PRICE.format(cico=coin_tg(ad.crypto, '🪙'), fico=fiat_tg(ad.fiat_currency), crypto=crypto, rate=_short(rate), fiat=fiat), "",
        t.PM_MIN_LINE.format(ico=coin_tg(ad.crypto, '🪙'), v=in_unit(min_c, min_f)),
        t.PM_MAX_LINE.format(ico=coin_tg(ad.crypto, '🪙'), v=in_unit(max_c, max_f)),
    ]
    _clear_pending(uid)
    _pending_amount.add(uid)
    pending_state.mark(uid)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=t.P2P_AD_UNIT_FIAT.format(fiat=fiat), callback_data="pm:au:fiat",
                                 style="success" if unit == "fiat" else None),
            InlineKeyboardButton(text=t.P2P_AD_UNIT_CRYPTO.format(crypto=crypto), callback_data="pm:au:crypto",
                                 style="success" if unit == "crypto" else None),
        ],
        [InlineKeyboardButton(text=t.PM_MAX_BTN.format(v=in_unit(max_c, max_f)), callback_data="pm:amax")],
        [InlineKeyboardButton(text=t.BACK, callback_data=f"pm:ord:{ad.id}")],
    ])
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text="\n".join(lines),
                          reply_markup=kb, parse_mode="HTML", disable_web_preview=True)


async def _apply_amount(*, bot, chat_id, uid, uname, value: Decimal) -> bool:
    """Сохранить сумму (в выбранной единице → в крипту+фиат), провалидировать лимиты."""
    d = _trade_draft[uid]
    async with SessionLocal() as db:
        ad = await _load_active_ad(db, d["ad_id"])
    if ad is None:
        return False
    rate, min_f, max_f = _ad_limits(ad)
    if d.get("unit", "crypto") == "crypto":
        amt_c = value
        amt_f = value * rate
    else:
        amt_f = value
        amt_c = value / rate
    if amt_f < min_f - Decimal("0.0001") or amt_f > max_f + Decimal("0.0001"):
        return False
    d["amount_crypto"] = amt_c
    d["amount_fiat"] = amt_f
    return True


async def render_pick_wallet(*, bot, chat_id, uid, uname, page: int = 1):
    d = _trade_draft[uid]
    side = d["side"]
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        accounts = await _ledger.get_active_accounts_by_type(db, user.id, AccountType.TON_WALLET)
    # Убираем пустые кошельки (общий баланс ~0) — в P2P они бесполезны.
    from app.bot.handlers.profile import _fetch_wallet_coins
    nonempty = []
    for a in accounts:
        try:
            coins, _ = await _fetch_wallet_coins(a)
            total = sum((Decimal(c.get("amount") or 0) * Decimal(c.get("unit_usd") or 0)) for c in coins)
        except Exception:
            total = Decimal("0")
        if total > Decimal("0.01"):
            nonempty.append(a)
    accounts = nonempty
    total_pages = max(1, (len(accounts) + PER_PAGE - 1) // PER_PAGE)
    page = max(1, min(page, total_pages))
    chunk = accounts[(page - 1) * PER_PAGE: page * PER_PAGE]
    rows = []
    for a in chunk:
        name = a.display_name or (a.external_ref[:6] + "…" if a.external_ref else "Wallet")
        rows.append([InlineKeyboardButton(text=f"👛 {name}", callback_data=f"pm:w:{a.id}")])
    if not chunk:
        rows.append([InlineKeyboardButton(text=t.PM_NO_WALLETS, callback_data="p2p:noop")])
    pager = _num_pager("pm:wp:", page, total_pages)
    if pager:
        rows.append(pager)
    back = "pm:amt" if side == "buy" else f"pm:ord:{d['ad_id']}"
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data=back)])
    crypto = display_ticker((await _crypto_of(d['ad_id'])) or "")
    title = (t.PM_BTN_BUY if side == "buy" else t.PM_BTN_SELL).format(crypto=crypto)
    body = t.PM_PICK_WALLET_BUY if side == "buy" else t.PM_PICK_WALLET_SELL
    text = f"{'📈' if side == 'buy' else '📉'} <b>{title}</b>\n\n{body}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


async def _crypto_of(ad_id: int) -> str | None:
    async with SessionLocal() as db:
        ad = (await db.execute(select(P2PAd.crypto).where(P2PAd.id == ad_id).limit(1))).first()
    return ad[0] if ad else None


async def render_trade_confirm(*, bot, chat_id, uid, uname):
    d = _trade_draft[uid]
    async with SessionLocal() as db:
        ad = await _load_active_ad(db, d["ad_id"])
    if ad is None:
        await render_p2p_main_fallback(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    side = d["side"]
    crypto, fiat = display_ticker(ad.crypto), ad.fiat_currency
    rate, _, _ = _ad_limits(ad)
    amt_c, amt_f = d["amount_crypto"], d["amount_fiat"]
    body = (t.PM_CONFIRM_BUY if side == "buy" else t.PM_CONFIRM_SELL).format(
        amt_c=_short(amt_c), crypto=crypto, amt_f=_short(amt_f), fiat=fiat)
    text = (f"{'📈' if side == 'buy' else '📉'} <b>{(t.PM_BTN_BUY if side=='buy' else t.PM_BTN_SELL).format(crypto=crypto)}</b>\n\n"
            f"{body}\n\n{t.P2P_TR_PRICE.format(cico=coin_tg(ad.crypto, '🪙'), fico=fiat_tg(ad.fiat_currency), crypto=crypto, rate=_short(rate), fiat=fiat)}")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t.PM_CREATE_TRADE, callback_data="pm:mk", style="success")],
        [InlineKeyboardButton(text=t.BACK, callback_data=f"pm:ord:{ad.id}")],
    ])
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=kb, parse_mode="HTML", disable_web_preview=True)


async def create_trade(*, bot, chat_id, uid, uname):
    d = _trade_draft.get(uid, {})
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        ad = await _load_active_ad(db, d.get("ad_id", 0))
        if ad is None or "amount_crypto" not in d:
            await render_p2p_main_fallback(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        method_ids = json.loads(ad.payment_method_ids) if ad.payment_method_ids else []
        tr = P2PTrade(
            public_id=p2p_service.gen_trade_public_id(),
            ad_id=ad.id, initiator_id=user.id, counterpart_id=ad.user_id,
            trade_type=d["side"], crypto=ad.crypto, fiat_currency=ad.fiat_currency,
            amount_crypto=d["amount_crypto"], amount_fiat=d["amount_fiat"],
            rate=Decimal(ad.rate_value or 0),
            payment_method_id=(method_ids[0] if method_ids else None),
            initiator_account_id=d.get("wallet_id"),
            initiator_thread_id=(get_current_thread_id() or None),
            status="pending",
        )
        db.add(tr)
        await db.commit()
        await db.refresh(tr)
        seller = (await db.execute(select(User).where(User.id == ad.user_id).limit(1))).scalars().first()
    _trade_draft.pop(uid, None)
    _clear_pending(uid)
    pending_state.clear(uid)
    # Уведомляем владельца объявления (контрагента) с кнопками принять/отклонить.
    if seller:
        crypto = display_ticker(tr.crypto)
        try:
            await bot.send_message(
                seller.telegram_id,
                t.PM_NOTIFY_NEW.format(id=tr.public_id, amt_c=_short(tr.amount_crypto),
                                       crypto=crypto, amt_f=_short(tr.amount_fiat), fiat=tr.fiat_currency),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text=t.PM_BTN_ACCEPT, callback_data=f"pm:acc:{tr.id}"),
                    InlineKeyboardButton(text=t.PM_BTN_DECLINE, callback_data=f"pm:dec:{tr.id}"),
                ]]))
        except Exception:
            log.warning("p2p: notify seller failed for trade %s", tr.public_id)
    await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=tr.id)


# ---------------------------------------------------------------------------
# Карточка сделки (со стороны смотрящего) + приём/отклонение/отмена
# ---------------------------------------------------------------------------

async def render_trade_card(*, bot, chat_id, uid, uname, trade_id: int, force_new: bool = False):
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        tr = (await db.execute(select(P2PTrade).where(P2PTrade.id == trade_id).limit(1))).scalars().first()
        if tr is None or user.id not in (tr.initiator_id, tr.counterpart_id):
            await render_p2p_main_fallback(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        other_id = tr.counterpart_id if tr.initiator_id == user.id else tr.initiator_id
        other_prof = await p2p_service.get_profile(db, other_id)
        stats = await p2p_service.compute_stats(db, other_id, "all")
        rv = await p2p_service.review_summary(db, other_id)
        pm = None
        if tr.payment_method_id:
            pm = (await db.execute(
                select(P2PPaymentMethod).where(P2PPaymentMethod.id == tr.payment_method_id).limit(1)
            )).scalars().first()

    crypto, fiat = display_ticker(tr.crypto), tr.fiat_currency
    # роли: trade_type — действие инициатора
    initiator_is_buyer = tr.trade_type == "buy"
    viewer_is_initiator = (user.id == tr.initiator_id)
    viewer_is_buyer = initiator_is_buyer if viewer_is_initiator else (not initiator_is_buyer)
    viewer_is_seller = not viewer_is_buyer
    nick = other_prof.nickname if other_prof else "?"
    link = f"https://t.me/SegmnBot?start=p2pu_{other_prof.id}" if other_prof else "#"
    method_label = p2p_service.method_label(pm.method_key) if pm else "—"

    lines = [
        f"{_TRADES_ICON} <b>{t.P2P_TR_NUM.format(id=tr.public_id)}</b>", "",
        f"👤 <a href=\"{link}\">{nick}</a>",
        t.P2P_TR_COUNTERPART_STATS.format(
            n=stats["trades"], done=(f"{stats['completion_pct']}%" if stats["completion_pct"] is not None else "—"),
            vol=fmt_usd(stats["total_usd"]), pct=(f"{rv['pct']}%" if rv["pct"] is not None else "—")),
        "",
        (t.P2P_TR_BUYING if viewer_is_buyer else t.P2P_TR_SELLING).format(v=f"{coin_tg(tr.crypto, '🪙')} {_short(tr.amount_crypto)} {crypto}"),
        (t.P2P_TR_PAYING if viewer_is_buyer else t.P2P_TR_GETTING).format(v=f"{fiat_tg(tr.fiat_currency)} {_short(tr.amount_fiat)} {fiat}"),
        "",
        f"<b>{t.P2P_TR_PRICE.format(cico=coin_tg(tr.crypto, '🪙'), fico=fiat_tg(tr.fiat_currency), crypto=crypto, rate=_short(tr.rate), fiat=fiat)}</b>",
        "",
        t.P2P_TR_METHOD.format(v=method_label),
    ]
    ad_desc = None
    async with SessionLocal() as db:
        ad = (await db.execute(select(P2PAd).where(P2PAd.id == tr.ad_id).limit(1))).scalars().first()
        ad_desc = ad.description if ad else None
        ptime = ad.payment_time_min if ad else 15
        viewer_review = (await db.execute(select(P2PReview).where(
            P2PReview.trade_id == tr.id, P2PReview.reviewer_id == user.id).limit(1))).scalars().first()
    if ad_desc:
        lines += ["", t.P2P_TR_CONDITIONS, f"<blockquote expandable>{ad_desc}</blockquote>"]
    lines.append("")

    # Кнопка «требовать подтверждение оплаты» — только продавцу (получателю
    # фиата) и пока покупатель не отметил оплату (pending/active).
    def _rp_row():
        lbl = t.PM_RP_ON if tr.require_proof else t.PM_RP_OFF
        return [InlineKeyboardButton(text=lbl, callback_data=f"pm:rp:{tr.id}")]

    kb_rows = []
    if tr.status == "pending":
        if viewer_is_initiator:
            lines.append(t.PM_WAIT_CONFIRM)
            lines.append("")
            lines.append(t.PM_WAIT_CONFIRM_WARN.format(n=ACCEPT_TIMEOUT_MIN))
            kb_rows.append([InlineKeyboardButton(text=t.PM_BTN_CANCEL, callback_data=f"pm:tcancel:{tr.id}")])
        else:
            lines.append(t.PM_NEW_TRADE_FOOTER.format(n=ACCEPT_TIMEOUT_MIN))
            kb_rows.append([
                InlineKeyboardButton(text=t.PM_BTN_ACCEPT, callback_data=f"pm:acc:{tr.id}"),
                InlineKeyboardButton(text=t.PM_BTN_DECLINE, callback_data=f"pm:dec:{tr.id}"),
            ])
        if viewer_is_seller:
            kb_rows.append(_rp_row())
    elif tr.status == "active":
        if viewer_is_seller:
            lines.append(t.PM_ACTIVE_SELLER.format(amt=_short(tr.amount_fiat), fiat=fiat,
                                                   method=method_label, n=ptime))
            if not tr.proof_file_id:
                kb_rows.append(_rp_row())
        else:
            lines.append(t.PM_ACTIVE_BUYER.format(amt=_short(tr.amount_fiat), fiat=fiat,
                                                  method=method_label, n=ptime))
            if pm and pm.details:
                lines.append(t.PM_TR_REQUISITES.format(v=f"<code>{pm.details}</code>"))
            if tr.proof_file_id:
                lines.append(t.PM_PROOF_ATTACHED_LINE)
            elif tr.require_proof:
                lines.append(t.PM_PROOF_REQUIRED_LINE)
            kb_rows.append([InlineKeyboardButton(text=t.PM_BTN_PAID, callback_data=f"pm:paid:{tr.id}")])
            proof_label = t.PM_BTN_PROOF_REPLACE if tr.proof_file_id else t.PM_BTN_PROOF_ATTACH
            kb_rows.append([InlineKeyboardButton(text=proof_label, callback_data=f"pm:proof:{tr.id}")])
            # Покупатель (отправляет деньги) может отменить, продавцу нельзя — у него фриз.
            kb_rows.append([InlineKeyboardButton(text=t.PM_BTN_CANCEL, callback_data=f"pm:acancel:{tr.id}")])
        if tr.proof_file_id:
            kb_rows.append([InlineKeyboardButton(text=t.P2P_TR_VIEW_PROOF, callback_data=f"ptr:proof:{tr.id}")])
        kb_rows.append([InlineKeyboardButton(text=t.PM_BTN_DISPUTE, callback_data=f"pm:dispute:{tr.id}")])
    elif tr.status == "paid":
        if viewer_is_seller:
            lines.append(t.PM_PAID_SELLER.format(amt=_short(tr.amount_fiat), fiat=fiat))
            if tr.proof_file_id:
                lines.append(t.PM_PROOF_ATTACHED_LINE)
            kb_rows.append([InlineKeyboardButton(text=t.PM_BTN_RELEASE, callback_data=f"pm:release:{tr.id}")])
        else:
            lines.append(t.PM_PAID_BUYER)
            if pm and pm.details:
                lines.append(t.PM_TR_REQUISITES.format(v=f"<code>{pm.details}</code>"))
        if tr.proof_file_id:
            kb_rows.append([InlineKeyboardButton(text=t.P2P_TR_VIEW_PROOF, callback_data=f"ptr:proof:{tr.id}")])
        kb_rows.append([InlineKeyboardButton(text=t.PM_BTN_DISPUTE, callback_data=f"pm:dispute:{tr.id}")])
    elif tr.status == "completed":
        lines.append(t.PM_COMPLETED_FOOTER)
        if viewer_review is not None:
            verdict = t.P2P_TR_RATE_POS if viewer_review.rating == "pos" else t.P2P_TR_RATE_NEG
            lines.append("")
            lines.append(t.P2P_TR_YOUR_RATING.format(v=verdict))
        else:
            lines.append("")
            lines.append(t.PM_RATE_PROMPT)
            kb_rows.append([
                InlineKeyboardButton(text=t.PM_BTN_RATE_POS, callback_data=f"pm:rate:{tr.id}:pos"),
                InlineKeyboardButton(text=t.PM_BTN_RATE_NEG, callback_data=f"pm:rate:{tr.id}:neg"),
            ])
    elif tr.status == "cancelled":
        lines.append(t.PM_CANCELLED_FOOTER)

    kb_rows.append([InlineKeyboardButton(
        callback_data=f"p2p:user_reviews:{other_id}",
        **with_icon(t.P2P_BTN_REVIEWS_COUNT.format(total=rv["total"], pct=pct_label(rv["pct"])),
                    "5346105312711578333"))])
    kb_rows.append([InlineKeyboardButton(text=t.BACK, callback_data="p2p:open")])
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text="\n".join(lines),
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
                          parse_mode="HTML", disable_web_preview=True, force_new=force_new)


async def _notify(bot, user_id_db: int, text: str, trade_id: int, parse_mode: str | None = None,
                  to_general: bool = False, disable_notification: bool = False):
    """Шлёт юзеру уведомление по сделке + кнопку «Посмотреть сделку».

    По умолчанию — в топик, где этот юзер вёл сделку (или primary-кошелёк).
    to_general=True → в общий чат (для уведомлений об отзыве)."""
    async with SessionLocal() as db:
        u = (await db.execute(select(User).where(User.id == user_id_db).limit(1))).scalars().first()
        if not u:
            return
        thread = None
        if not to_general:
            tr = (await db.execute(select(P2PTrade).where(P2PTrade.id == trade_id).limit(1))).scalars().first()
            if tr:
                if user_id_db == tr.initiator_id:
                    thread = tr.initiator_thread_id
                elif user_id_db == tr.counterpart_id:
                    thread = tr.counterpart_thread_id
            if not thread:
                from app.bot.handlers.cheques import _primary_topic_id
                try:
                    thread = await _primary_topic_id(user_id_db)
                except Exception:
                    thread = None
    # Премиумизируем эмодзи в тексте (🧾 новой сделки, 🕘 статусов) и иконку
    # кнопки — требует parse_mode HTML.
    from app.bot.emoji import premiumize
    from app.bot.panel import _premiumize_markup
    text = premiumize(text)
    markup = _premiumize_markup(InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t.PM_BTN_VIEW_TRADE, callback_data=f"pm:trade:{trade_id}"),
    ]]))
    kwargs = dict(parse_mode="HTML", disable_notification=disable_notification,
                  reply_markup=markup)
    if thread:
        kwargs["message_thread_id"] = thread
    try:
        await bot.send_message(u.telegram_id, text, **kwargs)
    except Exception:
        log.warning("p2p: notify failed user=%s trade=%s", user_id_db, trade_id)


async def _notify_timeout(bot, user_id_db: int, pid: str, trade_id: int):
    async with SessionLocal() as db:
        u = (await db.execute(select(User).where(User.id == user_id_db).limit(1))).scalars().first()
    if not u:
        return
    try:
        await bot.send_message(u.telegram_id, t.PM_TIMEOUT_NOTIFY.format(id=pid),
                               reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                                   [InlineKeyboardButton(text=t.PM_BTN_DISPUTE, callback_data=f"pm:dispute:{trade_id}")],
                                   [InlineKeyboardButton(text=t.PM_BTN_VIEW_TRADE, callback_data=f"pm:trade:{trade_id}")],
                               ]))
    except Exception:
        log.warning("p2p: timeout notify failed user=%s", user_id_db)


async def check_payment_timeouts(bot):
    """Уведомляет стороны активных сделок, у которых истёк срок оплаты (+ спор)."""
    async with SessionLocal() as db:
        rows = (await db.execute(select(P2PTrade).where(
            P2PTrade.status == "active",
            P2PTrade.timeout_notified.is_(False),
            P2PTrade.accepted_at.isnot(None),
        ))).scalars().all()
        now = datetime.utcnow()
        due = []
        for tr in rows:
            ad = (await db.execute(select(P2PAd).where(P2PAd.id == tr.ad_id).limit(1))).scalars().first()
            ptime = ad.payment_time_min if ad else 15
            if tr.accepted_at + timedelta(minutes=ptime) < now:
                tr.timeout_notified = True
                due.append((tr.id, tr.public_id, tr.initiator_id, tr.counterpart_id))
        if due:
            await db.commit()
    for tid, pid, a, b in due:
        await _notify_timeout(bot, a, pid, tid)
        await _notify_timeout(bot, b, pid, tid)


async def _payment_details(db, tr: P2PTrade) -> tuple[str, str]:
    """(method_label, details) реквизитов сделки."""
    if not tr.payment_method_id:
        return "—", ""
    pm = (await db.execute(
        select(P2PPaymentMethod).where(P2PPaymentMethod.id == tr.payment_method_id).limit(1)
    )).scalars().first()
    if not pm:
        return "—", ""
    return p2p_service.method_label(pm.method_key), (pm.details or "")


# ---------------------------------------------------------------------------
# Callback router
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("pm:"))
async def pm_callback(callback: CallbackQuery):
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

    # Панель = кликнутое сообщение (force_new-уведомления могли увести указатель).
    set_panel_id(chat_id, uid, callback.message.message_id, get_current_thread_id())
    parts = action.split(":")

    if parts[0] in ("buy", "sell"):
        side = parts[0]
        page = int(parts[1]) if len(parts) > 1 else 1
        await ack()
        await render_pick_crypto(bot=bot, chat_id=chat_id, uid=uid, uname=uname, side=side, page=page)
        return

    if parts[0] == "bp":  # bp:{side}:{page}
        await ack()
        await render_pick_crypto(bot=bot, chat_id=chat_id, uid=uid, uname=uname, side=parts[1], page=int(parts[2]))
        return


    if parts[0] == "cr":  # cr:{side}:{sym}:{page}
        await ack()
        await render_pick_method(bot=bot, chat_id=chat_id, uid=uid, uname=uname,
                                 side=parts[1], crypto=parts[2], page=int(parts[3]))
        return

    if parts[0] == "mp":  # mp:{side}:{sym}:{page}
        await ack()
        await render_pick_method(bot=bot, chat_id=chat_id, uid=uid, uname=uname,
                                 side=parts[1], crypto=parts[2], page=int(parts[3]))
        return

    if parts[0] == "m":  # m:{side}:{sym}:{method}:{page}
        _order_sort.setdefault(uid, "price")
        await ack()
        await render_orders(bot=bot, chat_id=chat_id, uid=uid, uname=uname,
                            side=parts[1], crypto=parts[2], method=parts[3], page=int(parts[4]))
        return

    if parts[0] == "op":  # op:{side}:{sym}:{method}:{page}
        await ack()
        await render_orders(bot=bot, chat_id=chat_id, uid=uid, uname=uname,
                            side=parts[1], crypto=parts[2], method=parts[3], page=int(parts[4]))
        return

    if parts[0] == "srt":  # srt:{side}:{sym}:{method}:{page}
        cur = _order_sort.get(uid, "price")
        _order_sort[uid] = _SORT_CYCLE[cur]
        await ack()
        await render_orders(bot=bot, chat_id=chat_id, uid=uid, uname=uname,
                            side=parts[1], crypto=parts[2], method=parts[3], page=int(parts[4]))
        return

    if parts[0] == "ord":  # ord:{ad_id}
        await ack()
        await render_order(bot=bot, chat_id=chat_id, uid=uid, uname=uname, ad_id=int(parts[1]))
        return

    if parts[0] == "ordrv":  # ordrv:{ad_id} — показать отзывы под ордером
        await ack()
        await render_order(bot=bot, chat_id=chat_id, uid=uid, uname=uname, ad_id=int(parts[1]), with_reviews=True)
        return

    if parts[0] == "start":  # start:{ad_id} — начать сделку
        ad_id = int(parts[1])
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            ad = await _load_active_ad(db, ad_id)
        if ad is None:
            await ack()
            await render_p2p_main_fallback(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        if ad.user_id == user.id:
            await callback.answer(t.PM_SELF_TRADE, show_alert=True)
            return
        ban = _ban_minutes_left(uid)
        if ban > 0:
            await callback.answer(t.PM_P2P_BANNED.format(min=ban), show_alert=True)
            return
        side = "buy" if ad.ad_type == "sell" else "sell"
        _trade_draft[uid] = {"ad_id": ad_id, "side": side, "unit": "crypto"}
        await ack()
        if side == "buy":
            await render_trade_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        else:
            await render_pick_wallet(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if parts[0] == "au":  # переключение единицы суммы
        d = _trade_draft.get(uid)
        if d:
            d["unit"] = parts[1]
        await ack()
        await render_trade_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if parts[0] == "amt":  # назад к вводу суммы
        await ack()
        await render_trade_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if parts[0] == "amax":  # максимум
        d = _trade_draft.get(uid)
        if not d:
            await ack(); return
        async with SessionLocal() as db:
            ad = await _load_active_ad(db, d["ad_id"])
        if ad is None:
            await ack(); return
        rate, _, max_f = _ad_limits(ad)
        val = (max_f / rate) if d.get("unit", "crypto") == "crypto" else max_f
        ok = await _apply_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname, value=val)
        await ack()
        if ok:
            _clear_pending(uid)
            if d["side"] == "buy":
                await render_pick_wallet(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            else:
                await render_trade_confirm(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if parts[0] == "w":  # выбран кошелёк
        d = _trade_draft.get(uid)
        if d:
            d["wallet_id"] = int(parts[1])
        await ack()
        if d and d["side"] == "buy":
            await render_trade_confirm(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        else:
            await render_trade_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if parts[0] == "wp":  # пагинация кошельков
        await ack()
        await render_pick_wallet(bot=bot, chat_id=chat_id, uid=uid, uname=uname, page=int(parts[1]))
        return

    if parts[0] == "rp":  # продавец (получатель фиата) переключает требование подтверждения
        tid = int(parts[1])
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            tr = (await db.execute(select(P2PTrade).where(P2PTrade.id == tid).limit(1))).scalars().first()
            if tr is None or tr.status not in ("pending", "active"):
                await ack()
                if tr:
                    await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=tid)
                return
            _buyer_id, seller_id = _buyer_seller_ids(tr)
            if user.id != seller_id:  # требовать может только получатель фиата
                await ack(); return
            tr.require_proof = not bool(tr.require_proof)
            await db.commit()
        await ack()
        await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=tid)
        return

    if parts[0] == "mk":  # создать сделку
        # Продажа: не открываем сделку, если на выбранном кошельке нет столько
        # крипты, сколько юзер собирается продать (иначе фриз в эскроу упадёт,
        # а сделка уже висела бы «созданной»).
        d = _trade_draft.get(uid, {})
        if d.get("side") == "sell":
            async with SessionLocal() as db:
                user = await _ledger.ensure_user(db, uid, uname)
                ad = await _load_active_ad(db, d.get("ad_id", 0))
                acc = (await _ledger.get_account_by_id(db, user.id, d["wallet_id"])
                       if d.get("wallet_id") else None)
            need = _seller_deposit(Decimal(d.get("amount_crypto") or 0), uid)
            crypto = ad.crypto if ad else ""
            bal = await _account_crypto_balance(acc, crypto)
            if acc is None or bal < need:
                await callback.answer(
                    t.PM_SELL_NOT_ENOUGH.format(crypto=display_ticker(crypto)),
                    show_alert=True)
                return
        await ack()
        await create_trade(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if parts[0] == "trade":  # открыть карточку сделки (часто из уведомления)
        await ack()
        await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname,
                                trade_id=int(parts[1]), force_new=True)
        return

    if parts[0] in ("acc", "dec", "tcancel"):
        tid = int(parts[1])
        # Serialize per trade: a double-tap on "accept" must not lock the
        # seller's crypto into escrow twice (status flips to "active" only
        # after the on-chain lock).
        async with keyed_lock(f"p2ptrade:{tid}"), SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            tr = (await db.execute(select(P2PTrade).where(P2PTrade.id == tid).limit(1))).scalars().first()
            if tr is None or tr.status != "pending":
                await ack()
                if tr:
                    await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=tid)
                return
            if parts[0] == "acc":
                if user.id != tr.counterpart_id:
                    await ack(); return
                await ack()
                # Эскроу: морозим крипту продавца перед активацией.
                use_contract = _use_contract(uid)
                if use_contract or escrow.is_configured():
                    seller_acc, buyer_addr = await _resolve_parties(db, tr)
                    if not seller_acc or not seller_acc.encrypted_secret or not seller_acc.external_ref:
                        await _escrow_msg(bot, chat_id, t.PM_ESCROW_NO_WALLET)
                        return
                    # Контракт «прошивает» адрес покупателя — без него нельзя.
                    if use_contract and not buyer_addr:
                        await _escrow_msg(bot, chat_id, t.PM_ESCROW_NO_BUYER_ADDR)
                        return
                    # Не начинаем фриз, если на кошельке продавца не хватает
                    # крипты (с учётом комиссии сверху в контракт-схеме) —
                    # сделка не должна активироваться «в никуда».
                    if await _account_crypto_balance(seller_acc, tr.crypto) < _seller_deposit(Decimal(tr.amount_crypto or 0), uid):
                        await bot.send_message(
                            chat_id, t.PM_SELL_NOT_ENOUGH.format(crypto=display_ticker(tr.crypto)))
                        return
                    await _escrow_msg(bot, chat_id, t.PM_ESCROW_LOCKING)
                    try:
                        if use_contract:
                            escrow_addr, lock_tx = await _contract_lock(
                                seller_acc=seller_acc, buyer_addr=buyer_addr, tr=tr)
                            tr.escrow_address = escrow_addr
                            tr.lock_tx = lock_tx
                        else:
                            seed = _cipher.decrypt(seller_acc.encrypted_secret)
                            await escrow.lock_to_escrow(
                                source_seed=seed, from_address=seller_acc.external_ref,
                                symbol=tr.crypto, amount=Decimal(tr.amount_crypto))
                    except Exception as e:  # noqa: BLE001
                        log.exception("p2p escrow lock failed")
                        await _escrow_msg(bot, chat_id, t.PM_ESCROW_LOCK_FAILED.format(e=str(e))[:300])
                        return
                tr.status = "active"
                tr.accepted_at = datetime.utcnow()
                tr.counterpart_thread_id = get_current_thread_id() or None
                # Резервируем объём: списываем купленное с объявления.
                await _reduce_ad_volume(db, tr.ad_id, Decimal(tr.amount_crypto or 0))
                await db.commit()
                initiator_id, pid = tr.initiator_id, tr.public_id
                buyer_id, _seller_id = _buyer_seller_ids(tr)
                method_label, details = await _payment_details(db, tr)
                # Инициатору-покупателю шлём реквизиты (куда платить), моноширинно.
                if initiator_id == buyer_id and details:
                    msg = t.PM_SELLER_ACCEPTED_REQS.format(
                        id=pid, amt=_short(tr.amount_fiat), fiat=tr.fiat_currency,
                        method=method_label, details=details)
                    await _notify(bot, initiator_id, msg, tid, parse_mode="HTML")
                else:
                    await _notify(bot, initiator_id, t.PM_SELLER_ACCEPTED.format(id=pid), tid)
                await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=tid)
                return
            if parts[0] == "dec":
                if user.id != tr.counterpart_id:
                    await ack(); return
                tr.status = "cancelled"
                await db.commit()
                initiator_id = tr.initiator_id
                pid = tr.public_id
                await ack()
                await _notify(bot, initiator_id, t.PM_SELLER_DECLINED.format(id=pid), tid)
                await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=tid)
                return
            if parts[0] == "tcancel":
                if user.id != tr.initiator_id:
                    await ack(); return
                tr.status = "cancelled"
                await db.commit()
                _record_cancel(uid)
                await ack()
                await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=tid)
                return

    if parts[0] == "proof":  # покупатель прикрепляет подтверждение оплаты
        tid = int(parts[1])
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            tr = (await db.execute(select(P2PTrade).where(P2PTrade.id == tid).limit(1))).scalars().first()
            if tr is None or tr.status not in ("active", "paid"):
                await ack()
                if tr:
                    await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=tid)
                return
            buyer_id, _seller_id = _buyer_seller_ids(tr)
            if user.id != buyer_id:
                await ack(); return
        _clear_pending(uid)
        _pending_proof[uid] = tid
        pending_state.mark(uid)
        await ack()
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"📎 <b>{t.PM_PROOF_TITLE}</b>\n\n{t.PM_PROOF_PROMPT}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t.BACK, callback_data=f"pm:trade:{tid}"),
            ]]), parse_mode="HTML")
        return

    if parts[0] == "paid":  # покупатель отметил оплату
        tid = int(parts[1])
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            tr = (await db.execute(select(P2PTrade).where(P2PTrade.id == tid).limit(1))).scalars().first()
            if tr is None or tr.status != "active":
                await ack()
                if tr:
                    await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=tid)
                return
            buyer_id, seller_id = _buyer_seller_ids(tr)
            if user.id != buyer_id:
                await ack(); return
            # Обязательное подтверждение оплаты: без прикреплённого скрина/файла
            # отметить «оплачено» нельзя.
            if tr.require_proof and not tr.proof_file_id:
                await callback.answer(t.PM_PROOF_REQUIRED_ALERT, show_alert=True)
                return
            tr.status = "paid"
            try:
                tr.pay_seconds = int((datetime.utcnow() - tr.created_at).total_seconds())
            except Exception:
                pass
            await db.commit()
            pid = tr.public_id
        await ack()
        await _notify(bot, seller_id, t.PM_BUYER_PAID.format(id=pid), tid)
        await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=tid)
        return

    if parts[0] == "release":  # продавец подтвердил оплату → релиз монет
        tid = int(parts[1])
        # Serialize per trade: a double-tap must not pass the status=="paid"
        # check twice and release escrow twice (status flips to "completed"
        # only after the slow on-chain send).
        async with keyed_lock(f"p2ptrade:{tid}"), SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            tr = (await db.execute(select(P2PTrade).where(P2PTrade.id == tid).limit(1))).scalars().first()
            if tr is None or tr.status != "paid":
                await ack()
                if tr:
                    await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=tid)
                return
            buyer_id, seller_id = _buyer_seller_ids(tr)
            if user.id != seller_id:
                await ack(); return
            await ack()
            if tr.escrow_address:
                # Контракт-схема: комиссию контракт удерживает сам (продавец
                # депонировал сумма+комиссия), покупатель получает полную сумму.
                await _escrow_msg(bot, chat_id, t.PM_ESCROW_RELEASING)
                try:
                    tr.release_tx = await contract.release(escrow_address=tr.escrow_address)
                except Exception as e:  # noqa: BLE001
                    log.exception("p2p contract release failed")
                    await _escrow_msg(bot, chat_id, t.PM_ESCROW_RELEASE_FAILED.format(e=str(e))[:300])
                    return
            elif escrow.is_configured():
                _, buyer_addr = await _resolve_parties(db, tr)
                if not buyer_addr:
                    await _escrow_msg(bot, chat_id, t.PM_ESCROW_NO_BUYER_ADDR); return
                await _escrow_msg(bot, chat_id, t.PM_ESCROW_RELEASING)
                # Комиссия продажи: получатель крипты получает на P2P_SELL_FEE_PCT
                # меньше, разница остаётся на эскроу-кошельке как комиссия сервиса.
                net_amount = (Decimal(tr.amount_crypto) * (Decimal(1) - p2p_service.P2P_SELL_FEE_PCT)
                              ).quantize(Decimal("0.000000001"))
                try:
                    await escrow.release_from_escrow(
                        to_address=buyer_addr, symbol=tr.crypto, amount=net_amount)
                except Exception as e:  # noqa: BLE001
                    log.exception("p2p escrow release failed")
                    await _escrow_msg(bot, chat_id, t.PM_ESCROW_RELEASE_FAILED.format(e=str(e))[:300])
                    return
            tr.status = "completed"
            tr.completed_at = datetime.utcnow()
            try:
                tr.release_seconds = max(0, int((tr.completed_at - tr.created_at).total_seconds()) - (tr.pay_seconds or 0))
            except Exception:
                pass
            for puid in (tr.initiator_id, tr.counterpart_id):
                prof = await p2p_service.get_profile(db, puid)
                if prof and prof.first_trade_at is None:
                    prof.first_trade_at = tr.created_at
            # Объём уже зарезервирован при принятии сделки — здесь не трогаем.
            await db.commit()
            # Учёт дохода: комиссия P2P (1% с продажи), в USD.
            try:
                from app.services import fee_ledger_service
                _trade_usd = await _amount_usd(db, tr)
                await fee_ledger_service.income(
                    "p2p", _trade_usd * p2p_service.P2P_SELL_FEE_PCT, note=tr.crypto,
                )
            except Exception:
                pass
            pid = tr.public_id
        await _notify(bot, buyer_id, t.PM_TRADE_COMPLETED.format(id=pid), tid)
        await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=tid)
        return

    if parts[0] == "rate":  # rate:{id}:{pos|neg} → спросить коммент
        tid = int(parts[1])
        verdict = "pos" if (len(parts) > 2 and parts[2] == "pos") else "neg"
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            tr = (await db.execute(select(P2PTrade).where(P2PTrade.id == tid).limit(1))).scalars().first()
            if tr is None or tr.status != "completed" or user.id not in (tr.initiator_id, tr.counterpart_id):
                await ack(); return
            existing = (await db.execute(select(P2PReview).where(
                P2PReview.trade_id == tr.id, P2PReview.reviewer_id == user.id).limit(1))).scalars().first()
        if existing is not None:
            await ack()
            await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=tid)
            return
        _clear_pending(uid)
        _pending_review[uid] = (tid, verdict)
        pending_state.mark(uid)
        await ack()
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"⭐️ <b>{t.PM_REVIEW_TITLE}</b>\n\n{t.PM_REVIEW_COMMENT_PROMPT}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t.PM_REVIEW_SKIP, callback_data=f"pm:rateskip:{tid}"),
            ]]), parse_mode="HTML")
        return

    if parts[0] == "rateskip":  # пропустить коммент
        tid = int(parts[1])
        st = _pending_review.pop(uid, None)
        pending_state.clear(uid)
        verdict = st[1] if st else "pos"
        await ack()
        await _finalize_review(bot=bot, chat_id=chat_id, uid=uid, uname=uname,
                               trade_id=tid, verdict=verdict, comment=None)
        return

    if parts[0] == "acancel":  # покупатель отменяет активную сделку (возврат фриза продавцу)
        tid = int(parts[1])
        # Serialize per trade: a double-tap must not refund escrow twice
        # (status flips to "cancelled" only after the on-chain refund).
        async with keyed_lock(f"p2ptrade:{tid}"), SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            tr = (await db.execute(select(P2PTrade).where(P2PTrade.id == tid).limit(1))).scalars().first()
            if tr is None or tr.status != "active":
                await ack()
                if tr:
                    await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=tid)
                return
            buyer_id, seller_id = _buyer_seller_ids(tr)
            if user.id != buyer_id:
                await ack(); return
            await ack()
            if tr.escrow_address:
                # Контракт-схема: возврат всего депозита продавцу (без комиссии).
                await _escrow_msg(bot, chat_id, t.PM_ESCROW_REFUNDING)
                try:
                    tr.release_tx = await contract.refund(escrow_address=tr.escrow_address)
                except Exception as e:  # noqa: BLE001
                    log.exception("p2p contract refund failed")
                    await _escrow_msg(bot, chat_id, t.PM_ESCROW_RELEASE_FAILED.format(e=str(e))[:300])
                    return
            elif escrow.is_configured():
                seller_acc, _ = await _resolve_parties(db, tr)
                if seller_acc and seller_acc.external_ref:
                    await _escrow_msg(bot, chat_id, t.PM_ESCROW_REFUNDING)
                    try:
                        await escrow.release_from_escrow(
                            to_address=seller_acc.external_ref, symbol=tr.crypto, amount=Decimal(tr.amount_crypto))
                    except Exception as e:  # noqa: BLE001
                        log.exception("p2p escrow refund failed")
                        await _escrow_msg(bot, chat_id, t.PM_ESCROW_RELEASE_FAILED.format(e=str(e))[:300])
                        return
            tr.status = "cancelled"
            # Возврат зарезервированного объёма объявлению.
            await _restore_ad_volume(db, tr.ad_id, Decimal(tr.amount_crypto or 0))
            await db.commit()
            pid = tr.public_id
        _record_cancel(uid)
        await _notify(bot, seller_id, t.PM_BUYER_CANCELLED.format(id=pid), tid)
        await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=tid)
        return

    if parts[0] == "dispute":  # открыть спор → просим описать проблему
        tid = int(parts[1])
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            tr = (await db.execute(select(P2PTrade).where(P2PTrade.id == tid).limit(1))).scalars().first()
            if tr is None or user.id not in (tr.initiator_id, tr.counterpart_id) or tr.status not in ("active", "paid"):
                await ack(); return
        _clear_pending(uid)
        _pending_dispute[uid] = tid
        pending_state.mark(uid)
        await ack()
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"👮 <b>{t.PM_DISPUTE_TITLE}</b>\n\n{t.PM_DISPUTE_PROMPT}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t.BACK, callback_data=f"pm:trade:{tid}"),
            ]]), parse_mode="HTML")
        return


# ---------------------------------------------------------------------------
# Спор: callbacks в чате поддержки (disp:) + ответы админа
# ---------------------------------------------------------------------------

async def _dispute_resolve(callback: CallbackQuery, tid: int, *, to_buyer: bool):
    """Арбитр решает спор: контракт releases покупателю или refunds продавцу.

    Сериализуем по сделке (double-tap не должен резолвить дважды): статус
    переводится только после успешной on-chain операции."""
    bot = callback.bot
    async with keyed_lock(f"p2ptrade:{tid}"), SessionLocal() as db:
        tr = (await db.execute(select(P2PTrade).where(P2PTrade.id == tid).limit(1))).scalars().first()
        if tr is None or not tr.escrow_address or tr.status not in ("active", "paid"):
            try:
                await callback.answer(t.PM_DISPUTE_RESOLVE_STALE, show_alert=True)
            except TelegramBadRequest:
                pass
            return
        buyer_id, seller_id = _buyer_seller_ids(tr)
        try:
            tr.release_tx = await contract.resolve(escrow_address=tr.escrow_address, to_buyer=to_buyer)
        except Exception as e:  # noqa: BLE001
            log.exception("p2p contract resolve failed")
            try:
                await callback.answer(t.PM_DISPUTE_RESOLVE_FAILED.format(e=str(e))[:180], show_alert=True)
            except TelegramBadRequest:
                pass
            return
        tr.status = "completed" if to_buyer else "cancelled"
        tr.completed_at = datetime.utcnow()
        if not to_buyer:
            # Возврат — вернуть зарезервированный объём объявлению.
            await _restore_ad_volume(db, tr.ad_id, Decimal(tr.amount_crypto or 0))
        await db.commit()
        pid = tr.public_id
        if to_buyer:
            # Учёт дохода: комиссия удержана контрактом при релизе.
            try:
                from app.services import fee_ledger_service
                _usd = await _amount_usd(db, tr)
                await fee_ledger_service.income("p2p", _usd * p2p_service.P2P_SELL_FEE_PCT, note=tr.crypto)
            except Exception:
                pass
    winner_id, loser_id = (buyer_id, seller_id) if to_buyer else (seller_id, buyer_id)
    await _notify(bot, winner_id, t.PM_DISPUTE_RESOLVED_WIN.format(id=pid), tid)
    await _notify(bot, loser_id, t.PM_DISPUTE_RESOLVED_LOSE.format(id=pid), tid)
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    try:
        await callback.answer(t.PM_DISPUTE_RESOLVE_OK, show_alert=False)
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("disp:"))
async def disp_callback(callback: CallbackQuery):
    if not callback.data or not callback.from_user or not callback.bot:
        return
    parts = callback.data.split(":")
    bot = callback.bot
    admin_uid = callback.from_user.id
    if parts[1] in ("rel", "ref"):  # арбитраж: резолв контракта в чате споров
        # Только из чата поддержки — резолв двигает реальные средства.
        if not callback.message or callback.message.chat.id != DISPUTE_CHAT_ID:
            try:
                await callback.answer()
            except TelegramBadRequest:
                pass
            return
        await _dispute_resolve(callback, int(parts[2]), to_buyer=(parts[1] == "rel"))
        return
    if parts[1] == "close":
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        try:
            await callback.answer(t.PM_DISPUTE_CLOSED, show_alert=False)
        except TelegramBadRequest:
            pass
        return
    if parts[1] == "reply":  # reply:{target_tg}:{trade_public}
        target_tg = int(parts[2])
        trade_pub = parts[3] if len(parts) > 3 else ""
        _pending_admin_reply[admin_uid] = (target_tg, trade_pub)
        try:
            await callback.answer(t.PM_DISPUTE_REPLY_PROMPT, show_alert=True)
        except TelegramBadRequest:
            pass
        return


@router.message(lambda m: bool(
    m.chat and m.chat.id == DISPUTE_CHAT_ID and m.from_user
    and m.from_user.id in _pending_admin_reply and m.text and not m.text.startswith("/")
))
async def disp_admin_reply(message):
    if not message.from_user or not message.text or not message.bot:
        return
    admin_uid = message.from_user.id
    target_tg, trade_pub = _pending_admin_reply.pop(admin_uid)
    try:
        await message.bot.send_message(
            target_tg, t.PM_DISPUTE_ADMIN_MSG.format(id=trade_pub, text=message.text.strip()))
        await message.reply(t.PM_DISPUTE_REPLY_SENT)
    except Exception:
        await message.reply(t.PM_DISPUTE_REPLY_FAILED)


# ---------------------------------------------------------------------------
# Текстовый ввод суммы сделки
# ---------------------------------------------------------------------------

@router.message(lambda m: bool(
    m.from_user and m.text and not m.text.startswith("/") and m.from_user.id in _pending_amount
))
async def pm_amount_input(message):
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
    raw = message.text.strip().replace(",", ".").replace(" ", "")
    try:
        val = Decimal(raw)
    except Exception:
        await message.reply(t.PM_BAD_NUMBER)
        return
    if val <= 0:
        await message.reply(t.PM_BAD_NUMBER)
        return
    try:
        await message.delete()
    except Exception:
        pass
    ok = await _apply_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname, value=val)
    if not ok:
        await bot.send_message(chat_id, t.PM_AMOUNT_RANGE)
        return
    _clear_pending(uid)
    d = _trade_draft.get(uid, {})
    if d.get("side") == "buy":
        await render_pick_wallet(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
    else:
        await render_trade_confirm(bot=bot, chat_id=chat_id, uid=uid, uname=uname)


# ---------------------------------------------------------------------------
# Текст описания спора → пересылаем в чат поддержки
# ---------------------------------------------------------------------------

@router.message(lambda m: bool(
    m.from_user and m.text and not m.text.startswith("/") and m.from_user.id in _pending_dispute
))
async def pm_dispute_input(message):
    if not message.from_user or not message.text or not message.bot:
        return
    uid = message.from_user.id
    uname = message.from_user.username
    bot = message.bot
    chat_id = message.chat.id
    if not pending_state.fresh(uid):
        _clear_pending(uid); pending_state.clear(uid); return
    tid = _pending_dispute.pop(uid, None)
    pending_state.clear(uid)
    text = message.text.strip()
    async with SessionLocal() as db:
        opener = await _ledger.ensure_user(db, uid, uname)
        tr = (await db.execute(select(P2PTrade).where(P2PTrade.id == tid).limit(1))).scalars().first()
        if tr is None:
            return
        buyer_id, seller_id = _buyer_seller_ids(tr)
        buyer_u = (await db.execute(select(User).where(User.id == buyer_id).limit(1))).scalars().first()
        seller_u = (await db.execute(select(User).where(User.id == seller_id).limit(1))).scalars().first()
        bp = await p2p_service.get_profile(db, buyer_id)
        spf = await p2p_service.get_profile(db, seller_id)
        op = await p2p_service.get_profile(db, opener.id)
        pid = tr.public_id
    buyer_nick = bp.nickname if bp else "?"
    seller_nick = spf.nickname if spf else "?"
    opener_nick = op.nickname if op else "?"
    header = t.PM_DISPUTE_HEADER.format(id=pid, opener=opener_nick, buyer=buyer_nick, seller=seller_nick)
    rows = [[InlineKeyboardButton(text=t.PM_DISPUTE_CLOSE_BTN, callback_data=f"disp:close:{tid}")]]
    # Арбитраж: для сделок на контракте со всё ещё замороженными средствами —
    # кнопки исхода спора (резолв через контракт контроллером).
    if tr.escrow_address and tr.status in ("active", "paid"):
        rows.append([InlineKeyboardButton(
            text=t.PM_DISPUTE_RESOLVE_BUYER_BTN.format(nick=buyer_nick),
            callback_data=f"disp:rel:{tid}")])
        rows.append([InlineKeyboardButton(
            text=t.PM_DISPUTE_RESOLVE_SELLER_BTN.format(nick=seller_nick),
            callback_data=f"disp:ref:{tid}")])
    if buyer_u:
        rows.append([InlineKeyboardButton(
            text=t.PM_DISPUTE_REPLY_BTN.format(nick=buyer_nick),
            callback_data=f"disp:reply:{buyer_u.telegram_id}:{pid}")])
    if seller_u:
        rows.append([InlineKeyboardButton(
            text=t.PM_DISPUTE_REPLY_BTN.format(nick=seller_nick),
            callback_data=f"disp:reply:{seller_u.telegram_id}:{pid}")])
    try:
        await bot.send_message(DISPUTE_CHAT_ID, f"{header}\n\n{text}", parse_mode="HTML",
                               reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        await bot.send_message(chat_id, t.PM_DISPUTE_SENT)
    except Exception:
        log.warning("p2p: dispute forward failed")
        await bot.send_message(chat_id, t.PM_DISPUTE_SEND_FAILED)
    await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=tid)


@router.message(lambda m: bool(
    m.from_user and (m.photo or m.document) and m.from_user.id in _pending_proof
))
async def pm_proof_input(message):
    if not message.from_user or not message.bot:
        return
    uid = message.from_user.id
    uname = message.from_user.username
    bot = message.bot
    chat_id = message.chat.id
    if not pending_state.fresh(uid):
        _clear_pending(uid); pending_state.clear(uid); return
    tid = _pending_proof.pop(uid, None)
    pending_state.clear(uid)
    if message.photo:
        file_id, ftype = message.photo[-1].file_id, "photo"
    elif message.document:
        file_id, ftype = message.document.file_id, "document"
    else:
        await bot.send_message(chat_id, t.PM_PROOF_BAD)
        return
    seller_id = None
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        tr = (await db.execute(select(P2PTrade).where(P2PTrade.id == tid).limit(1))).scalars().first()
        if tr is None or tr.status not in ("active", "paid"):
            return
        buyer_id, seller_id = _buyer_seller_ids(tr)
        if user.id != buyer_id:
            return
        tr.proof_file_id = file_id
        tr.proof_file_type = ftype
        await db.commit()
        pid = tr.public_id
    await bot.send_message(chat_id, t.PM_PROOF_SAVED)
    if seller_id is not None:
        await _notify(bot, seller_id, t.PM_PROOF_NOTIFY.format(id=pid), tid)
    await render_trade_card(bot=bot, chat_id=chat_id, uid=uid, uname=uname, trade_id=tid)


@router.message(lambda m: bool(
    m.from_user and m.text and not m.text.startswith("/") and m.from_user.id in _pending_review
))
async def pm_review_input(message):
    if not message.from_user or not message.text or not message.bot:
        return
    uid = message.from_user.id
    uname = message.from_user.username
    bot = message.bot
    chat_id = message.chat.id
    if not pending_state.fresh(uid):
        _clear_pending(uid); pending_state.clear(uid); return
    st = _pending_review.pop(uid, None)
    pending_state.clear(uid)
    if not st:
        return
    tid, verdict = st
    comment = message.text.strip()[:512]
    try:
        await message.delete()
    except Exception:
        pass
    await _finalize_review(bot=bot, chat_id=chat_id, uid=uid, uname=uname,
                           trade_id=tid, verdict=verdict, comment=comment)
