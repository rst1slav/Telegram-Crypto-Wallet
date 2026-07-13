"""
P2P Маркет — объявления (callback-неймспейс `pad:`).

Создание объявления (FSM: тип → крипта → фиат → курс fixed/float → сумма →
лимиты → время оплаты → реквизиты (мультивыбор) → описание), список «Мои
объявления», карточка управления (активация/курс/сумма/лимиты/реквизиты/
описание/время/ограничения/закрытие, активация и шаринг).

Курс берётся из p2p_rate_service. Сама купля/продажа (открытие сделки по
объявлению) — отдельная сессия.
"""
from __future__ import annotations

import json
import logging
from decimal import Decimal, InvalidOperation

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)
from sqlalchemy import select

from app.bot import pending_state
from app.bot.handlers.p2p import fmt_usd, pager_row  # noqa: F401 (общие хелперы)
from app.bot.panel import ack
from app.bot.panel import push_text_panel
from app.db.models import AccountType, P2PAd, P2PPaymentMethod, User
from app.db.session import SessionLocal
from app.i18n import display_ticker
from app.localization import t
from app.services import p2p_rate_service, p2p_service
from app.services.ledger_service import LedgerService

log = logging.getLogger(__name__)
router = Router(name="p2p_ads")
_ledger = LedgerService()

ADS_PER_PAGE = 8
_RATE_MIN_PCT, _RATE_MAX_PCT = 80, 120
_TIME_OPTIONS = [10, 15, 20]
_MIN_VOL_USD = p2p_service.P2P_MIN_VOLUME_USD  # минимальный объём объявления (USD)
_MAX_BUY_USD = p2p_service.P2P_MAX_VOLUME_USD  # потолок объёма объявления (USD)

# uid → черновик объявления (или редактируемое: с ключом edit_id)
_draft: dict[int, dict] = {}
_pending_rate: set[int] = set()
_pending_amount: set[int] = set()
_pending_min: set[int] = set()
_pending_max: set[int] = set()
_pending_desc: set[int] = set()
_pending_crypto: set[int] = set()

_TITLE = "💸 <b>{}</b>"


def _clear_pending(uid: int):
    for s in (_pending_rate, _pending_amount, _pending_min, _pending_max,
              _pending_desc, _pending_crypto):
        s.discard(uid)


pending_state.register_canceler(_clear_pending)


def _fmt_num(v: Decimal | None) -> str:
    if v is None:
        return "—"
    v = Decimal(v)
    q = v.quantize(Decimal("0.01")) if v == v.to_integral_value() or v >= 1 else v.quantize(Decimal("0.00000001"))
    return format(q.normalize(), "f")


# ---------------------------------------------------------------------------
# Шаг 1 — тип объявления
# ---------------------------------------------------------------------------

async def render_create_type(*, bot, chat_id, uid, uname):
    _draft[uid] = {}
    _clear_pending(uid)
    text = f"{_TITLE.format(t.P2P_AD_CREATE_TITLE)}\n\n{t.P2P_AD_PICK_TYPE}"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=t.P2P_BTN_BUY, callback_data="pad:type:buy"),
            InlineKeyboardButton(text=t.P2P_BTN_SELL, callback_data="pad:type:sell"),
        ],
        [InlineKeyboardButton(text=t.BACK, callback_data="p2p:open")],
    ])
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=kb, parse_mode="HTML", disable_web_preview=True)


# ---------------------------------------------------------------------------
# Шаг 2 — выбор крипты
# ---------------------------------------------------------------------------

async def render_pick_crypto(*, bot, chat_id, uid, uname):
    d = _draft.setdefault(uid, {})
    ad_type = d.get("type", "buy")
    syms = ["USDT", "TON"]
    if ad_type == "sell":
        try:
            from app.bot.handlers.swap import _primary_and_coins
            _, coins, _ = await _primary_and_coins(uid, uname)
            for c in coins or []:
                sym = (c.get("symbol") or "").upper()
                unit = c.get("unit_usd")
                bal = c.get("amount") or Decimal("0")
                if sym and sym not in syms and unit and bal and bal * unit >= 3:
                    syms.append(sym)
        except Exception:
            pass

    emoji = "📈" if ad_type == "buy" else "📉"
    body = t.P2P_AD_PICK_CRYPTO_BUY if ad_type == "buy" else t.P2P_AD_PICK_CRYPTO_SELL
    rows, line = [], []
    for sym in syms:
        line.append(InlineKeyboardButton(text=display_ticker(sym), callback_data=f"pad:crypto:{sym}"))
        if len(line) == 3:
            rows.append(line); line = []
    if line:
        rows.append(line)
    rows.append([InlineKeyboardButton(text=t.P2P_AD_CRYPTO_CUSTOM, callback_data="pad:crypto_custom")])
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="pad:create")])
    text = f"{emoji} <b>{t.P2P_AD_CREATE_TITLE}</b>\n\n{body}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


# ---------------------------------------------------------------------------
# Шаг 3 — выбор фиата
# ---------------------------------------------------------------------------

async def render_pick_fiat(*, bot, chat_id, uid, uname):
    d = _draft[uid]
    ad_type = d.get("type", "buy")
    emoji = "📈" if ad_type == "buy" else "📉"
    crypto = display_ticker(d["crypto"])
    body = (t.P2P_AD_PICK_FIAT_BUY if ad_type == "buy" else t.P2P_AD_PICK_FIAT_SELL).format(crypto=crypto)
    rows, line = [], []
    for code in p2p_service.P2P_CURRENCIES:
        line.append(InlineKeyboardButton(text=code, callback_data=f"pad:fiat:{code}"))
        if len(line) == 3:
            rows.append(line); line = []
    if line:
        rows.append(line)
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="pad:type:" + ad_type)])
    text = f"{emoji} <b>{t.P2P_AD_CREATE_TITLE}</b>\n\n{body}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


# ---------------------------------------------------------------------------
# Шаг 4 — курс (fixed / float)
# ---------------------------------------------------------------------------

async def render_rate(*, bot, chat_id, uid, uname):
    d = _draft[uid]
    crypto, fiat = d["crypto"], d["fiat"]
    rate_type = d.get("rate_type", "fixed")
    async with SessionLocal() as db:
        market = await p2p_rate_service.exchange_rate(db, crypto, fiat)
    market = market or Decimal("0")
    d["_market"] = str(market)
    disp_c = display_ticker(crypto)

    head = [
        _TITLE.format(t.P2P_AD_CREATE_TITLE), "",
        t.P2P_AD_RATE_FIXED_DESC,
        t.P2P_AD_RATE_FLOAT_DESC, "",
        t.P2P_AD_MARKET_RATE.format(rate=_fmt_num(market), fiat=fiat), "",
    ]
    if rate_type == "fixed":
        current = d.get("rate_value")
        cur_txt = _fmt_num(current) if current is not None else _fmt_num(market)
        head.append(t.P2P_AD_CURRENT_RATE.format(rate=cur_txt, fiat=fiat))
        head.append("")
        head.append(t.P2P_AD_RATE_FIXED_PROMPT.format(crypto=disp_c, fiat=fiat))
        _arm(uid, _pending_rate)
    else:
        pct = d.get("rate_pct", 100)
        current = market * Decimal(pct) / 100
        head.append(t.P2P_AD_CURRENT_RATE_PCT.format(rate=_fmt_num(current), fiat=fiat, pct=pct))
        head.append("")
        lo = market * Decimal(_RATE_MIN_PCT) / 100
        hi = market * Decimal(_RATE_MAX_PCT) / 100
        head.append(t.P2P_AD_RATE_FLOAT_PROMPT.format(
            lo_pct=_RATE_MIN_PCT, lo=_fmt_num(lo), hi_pct=_RATE_MAX_PCT, hi=_fmt_num(hi), fiat=fiat))
        _arm(uid, _pending_rate)

    type_row = [
        InlineKeyboardButton(text=t.P2P_AD_RT_FIXED, callback_data="pad:rt:fixed",
                             style="success" if rate_type == "fixed" else None),
        InlineKeyboardButton(text=t.P2P_AD_RT_FLOAT, callback_data="pad:rt:float",
                             style="success" if rate_type == "float" else None),
    ]
    rows = [type_row]
    if rate_type == "fixed":
        rows.append([InlineKeyboardButton(
            text=t.P2P_AD_MARKET_BTN.format(rate=_fmt_num(market), fiat=fiat),
            callback_data="pad:rate_market")])
    else:
        rows.append([
            InlineKeyboardButton(text=f"{p}%", callback_data=f"pad:rpct:{p}")
            for p in (80, 90, 100, 110, 120)
        ])
    back = f"pad:ad:{d['edit_id']}" if d.get("edit_id") else f"pad:crypto:{crypto}"
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data=back)])
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text="\n".join(head),
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


def _arm(uid: int, which: set):
    _clear_pending(uid)
    which.add(uid)
    pending_state.mark(uid)


def _set_rate_value(d: dict):
    """Зафиксировать rate_value из rate_type/pct/market."""
    if d.get("rate_type") == "float":
        market = Decimal(d.get("_market", "0"))
        d["rate_value"] = market * Decimal(d.get("rate_pct", 100)) / 100


# ---------------------------------------------------------------------------
# Шаг 5 — сумма
# ---------------------------------------------------------------------------

async def render_amount(*, bot, chat_id, uid, uname):
    d = _draft[uid]
    ad_type = d.get("type", "buy")
    crypto, fiat = display_ticker(d["crypto"]), d["fiat"]
    unit = d.get("amount_unit", "crypto")
    if ad_type == "buy":
        key = t.P2P_AD_AMOUNT_BUY_CRYPTO if unit == "crypto" else t.P2P_AD_AMOUNT_BUY_FIAT
    else:
        key = t.P2P_AD_AMOUNT_SELL_CRYPTO if unit == "crypto" else t.P2P_AD_AMOUNT_SELL_FIAT
    body = key.format(crypto=crypto, fiat=fiat)
    # Диапазон объёма $2–$5000 — показываем в выбранной единице (крипта/фиат).
    async with SessionLocal() as db:
        usd_fiat = await p2p_rate_service.usd_to_fiat(db, d["fiat"])
    min_fiat = _MIN_VOL_USD * usd_fiat
    max_fiat = _MAX_BUY_USD * usd_fiat
    if unit == "crypto":
        rate = Decimal(d.get("rate_value") or 0) or Decimal("1")
        min_v = f"{_fmt_num(min_fiat / rate)} {crypto}"
        max_v = f"{_fmt_num(max_fiat / rate)} {crypto}"
    else:
        min_v = f"{_fmt_num(min_fiat)} {fiat}"
        max_v = f"{_fmt_num(max_fiat)} {fiat}"
    body = f"{body} {t.P2P_AD_RANGE_HINT.format(lo=min_v, hi=max_v)}"
    rows = [[
        InlineKeyboardButton(text=t.P2P_AD_UNIT_CRYPTO.format(crypto=crypto), callback_data="pad:amt_unit:crypto",
                             style="success" if unit == "crypto" else None),
        InlineKeyboardButton(text=t.P2P_AD_UNIT_FIAT.format(fiat=fiat), callback_data="pad:amt_unit:fiat",
                             style="success" if unit == "fiat" else None),
    ]]
    back = f"pad:ad:{d['edit_id']}" if d.get("edit_id") else "pad:rate_back"
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data=back)])
    _arm(uid, _pending_amount)
    text = f"{_TITLE.format(t.P2P_AD_CREATE_TITLE)}\n\n{body}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


# ---------------------------------------------------------------------------
# Шаг 6 — лимиты
# ---------------------------------------------------------------------------

async def render_limits(*, bot, chat_id, uid, uname):
    d = _draft[uid]
    crypto, fiat = display_ticker(d["crypto"]), d["fiat"]
    unit = d.get("limit_unit", "fiat")
    rate = Decimal(d.get("rate_value") or 0) or Decimal("1")

    def in_unit(fiat_val: Decimal | None, unlimited: bool = False) -> str:
        if fiat_val is None:
            return t.P2P_AD_UNLIMITED
        if unit == "crypto":
            return f"{_fmt_num(fiat_val / rate)} {crypto}"
        return f"{_fmt_num(fiat_val)} {fiat}"

    min_v = d.get("min_fiat")
    max_v = d.get("max_fiat")
    rows = [[
        InlineKeyboardButton(text=t.P2P_AD_UNIT_CRYPTO.format(crypto=crypto), callback_data="pad:lim_unit:crypto",
                             style="success" if unit == "crypto" else None),
        InlineKeyboardButton(text=t.P2P_AD_UNIT_FIAT.format(fiat=fiat), callback_data="pad:lim_unit:fiat",
                             style="success" if unit == "fiat" else None),
    ], [
        InlineKeyboardButton(text=t.P2P_AD_MIN_BTN.format(v=in_unit(min_v if min_v is not None else Decimal("1"))),
                             callback_data="pad:lim_min"),
    ], [
        InlineKeyboardButton(text=t.P2P_AD_MAX_BTN.format(v=in_unit(max_v)),
                             callback_data="pad:lim_max"),
    ], [
        InlineKeyboardButton(text=t.P2P_NEXT, callback_data="pad:lim_next"),
    ], [
        InlineKeyboardButton(text=t.BACK, callback_data=(f"pad:ad:{d['edit_id']}" if d.get("edit_id") else "pad:amount_back")),
    ]]
    text = f"{_TITLE.format(t.P2P_AD_CREATE_TITLE)}\n\n{t.P2P_AD_LIMITS_PROMPT}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


def _unit_str(d: dict, fiat_val: Decimal | None) -> str:
    """Сумма в выбранной единице лимитов (крипта/фиат); None → без ограничений."""
    if fiat_val is None:
        return t.P2P_AD_UNLIMITED
    if d.get("limit_unit", "fiat") == "crypto":
        rate = Decimal(d.get("rate_value") or 0) or Decimal("1")
        return f"{_fmt_num(Decimal(fiat_val) / rate)} {display_ticker(d['crypto'])}"
    return f"{_fmt_num(Decimal(fiat_val))} {d['fiat']}"


def _unit_sym(d: dict) -> str:
    return display_ticker(d["crypto"]) if d.get("limit_unit", "fiat") == "crypto" else d["fiat"]


async def _render_min_prompt(*, bot, chat_id, uid):
    d = _draft[uid]
    _arm(uid, _pending_min)
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t.P2P_AD_MIN_BTN.format(v=_unit_str(d, d.get("min_fiat") or Decimal("1"))),
                             callback_data="pad:lim_back"),
    ]])
    text = f"{_TITLE.format(t.P2P_AD_CREATE_TITLE)}\n\n{t.P2P_AD_MIN_PROMPT.format(unit=_unit_sym(d))}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=kb, parse_mode="HTML")


async def _render_max_prompt(*, bot, chat_id, uid):
    d = _draft[uid]
    _arm(uid, _pending_max)
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t.P2P_AD_MAX_BTN.format(v=_unit_str(d, d.get("max_fiat"))),
                             callback_data="pad:lim_back"),
    ]])
    text = f"{_TITLE.format(t.P2P_AD_CREATE_TITLE)}\n\n{t.P2P_AD_MAX_PROMPT.format(unit=_unit_sym(d))}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=kb, parse_mode="HTML")


# ---------------------------------------------------------------------------
# Шаг 7 — время оплаты
# ---------------------------------------------------------------------------

async def render_time(*, bot, chat_id, uid, uname):
    d = _draft[uid]
    body = t.P2P_AD_TIME_BUY if d.get("type") == "buy" else t.P2P_AD_TIME_SELL
    rows = [[
        InlineKeyboardButton(text=t.P2P_AD_MINUTES.format(n=m), callback_data=f"pad:time:{m}")
        for m in _TIME_OPTIONS
    ], [
        InlineKeyboardButton(text=t.BACK, callback_data=(f"pad:ad:{d['edit_id']}" if d.get("edit_id") else "pad:lim_back")),
    ]]
    text = f"{_TITLE.format(t.P2P_AD_CREATE_TITLE)}\n\n{body}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


# ---------------------------------------------------------------------------
# Шаг 8 — реквизиты (мультивыбор)
# ---------------------------------------------------------------------------

async def render_pick_reqs(*, bot, chat_id, uid, uname):
    from app.bot.handlers.p2p_settings import _req_label
    d = _draft[uid]
    chosen = set(d.get("req_ids", []))
    ad_fiat = d.get("fiat")
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        reqs = (await db.execute(
            select(P2PPaymentMethod).where(
                P2PPaymentMethod.user_id == user.id,
                P2PPaymentMethod.is_active.is_(True),
            ).order_by(P2PPaymentMethod.created_at.desc())
        )).scalars().all()
    # Показываем только реквизиты в валюте объявления — нельзя прицепить,
    # напр., украинский банк (UAH) к долларовому (USD) объявлению.
    if ad_fiat:
        reqs = [r for r in reqs if r.currency == ad_fiat]
    rows = []
    for r in reqs:
        mark = "✅ " if r.id in chosen else ""
        rows.append([InlineKeyboardButton(
            text=f"{mark}{_req_label(r)}", callback_data=f"pad:req_toggle:{r.id}",
            style="success" if r.id in chosen else None)])
    if not reqs:
        rows.append([InlineKeyboardButton(text=t.P2P_AD_NO_REQS, callback_data="pset:reqs_add")])
    if chosen:
        rows.append([InlineKeyboardButton(text=t.P2P_NEXT, callback_data="pad:req_next")])
    rows.append([InlineKeyboardButton(
        text=t.BACK, callback_data=(f"pad:ad:{d['edit_id']}" if d.get("edit_id") else "pad:time_back"))])
    text = f"{_TITLE.format(t.P2P_AD_CREATE_TITLE)}\n\n{t.P2P_AD_PICK_REQS}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


# ---------------------------------------------------------------------------
# Шаг 9 — описание
# ---------------------------------------------------------------------------

async def render_desc(*, bot, chat_id, uid, uname):
    d = _draft[uid]
    _arm(uid, _pending_desc)
    rows = [[InlineKeyboardButton(text=t.P2P_SKIP, callback_data="pad:desc_skip")]]
    if d.get("edit_id"):
        rows.insert(0, [InlineKeyboardButton(text=t.P2P_AD_DESC_DELETE, callback_data=f"pad:e_desc_del:{d['edit_id']}")])
        rows.append([InlineKeyboardButton(text=t.BACK, callback_data=f"pad:ad:{d['edit_id']}")])
    else:
        rows.append([InlineKeyboardButton(text=t.BACK, callback_data="pad:reqs_back")])
    text = f"{_TITLE.format(t.P2P_AD_CREATE_TITLE)}\n\n{t.P2P_AD_DESC_PROMPT}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML")


# ---------------------------------------------------------------------------
# Создание объявления в БД
# ---------------------------------------------------------------------------

async def _finalize_create(*, bot, chat_id, uid, uname):
    d = _draft.get(uid, {})
    _set_rate_value(d)
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        ad = P2PAd(
            public_id=p2p_service.gen_ad_public_id(),
            user_id=user.id,
            ad_type=d.get("type", "buy"),
            crypto=d.get("crypto", "USDT"),
            fiat_currency=d.get("fiat", "USD"),
            rate_type=d.get("rate_type", "fixed"),
            rate_value=Decimal(d.get("rate_value") or 0),
            rate_pct=(d.get("rate_pct") if d.get("rate_type") == "float" else None),
            amount_crypto=Decimal(d.get("amount_crypto") or 0),
            min_limit=Decimal(d.get("min_fiat") or 0),
            max_limit=(Decimal(d["max_fiat"]) if d.get("max_fiat") else None),
            payment_time_min=d.get("time", 15),
            payment_method_ids=json.dumps(list(d.get("req_ids", []))),
            description=d.get("description"),
            status="inactive",
        )
        db.add(ad)
        await db.commit()
        await db.refresh(ad)
    _draft.pop(uid, None)
    _clear_pending(uid)
    pending_state.clear(uid)
    await render_ad_view(bot=bot, chat_id=chat_id, uid=uid, uname=uname, ad_id=ad.id)


# ---------------------------------------------------------------------------
# Карточка объявления (управление)
# ---------------------------------------------------------------------------

async def _owner_has_crypto(user_id: int, crypto: str, amount: Decimal) -> bool:
    """True если на активных кошельках юзера суммарно ≥ amount крипты `crypto`."""
    from app.bot.handlers.profile import _fetch_wallet_coins
    async with SessionLocal() as db:
        accounts = await _ledger.get_active_accounts_by_type(db, user_id, AccountType.TON_WALLET)
    total = Decimal("0")
    for a in accounts:
        try:
            coins, _ = await _fetch_wallet_coins(a)
        except Exception:
            continue
        for c in coins:
            if (c.get("symbol") or "").upper() == crypto.upper():
                total += Decimal(c.get("amount") or 0)
    return total >= Decimal(amount or 0)


async def deactivate_underfunded_ads(bot) -> None:
    """Деактивирует sell-объявления, под которые на кошельках владельца больше
    не хватает крипты (например, после вывода/отвязки кошелька)."""
    async with SessionLocal() as db:
        ads = (await db.execute(select(P2PAd).where(
            P2PAd.status.in_(["active", "hidden"]), P2PAd.ad_type == "sell",
        ))).scalars().all()
        notify = []
        for ad in ads:
            if not await _owner_has_crypto(ad.user_id, ad.crypto, Decimal(ad.amount_crypto or 0)):
                ad.status = "inactive"
                u = (await db.execute(select(User).where(User.id == ad.user_id).limit(1))).scalars().first()
                if u:
                    notify.append((u.telegram_id, ad.public_id, ad.crypto))
        if notify:
            await db.commit()
    for tg, pid, crypto in notify:
        try:
            await bot.send_message(tg, t.P2P_AD_DEACTIVATED_LOW.format(id=pid, crypto=display_ticker(crypto)))
        except Exception:
            log.warning("p2p: deactivate notify failed for %s", pid)


async def _load_ad(db, uid_db: int, ad_id: int) -> P2PAd | None:
    return (await db.execute(
        select(P2PAd).where(P2PAd.id == ad_id, P2PAd.user_id == uid_db).limit(1)
    )).scalars().first()


def _ad_status_line(ad: P2PAd) -> str:
    return {
        "inactive": t.P2P_AD_ST_INACTIVE,
        "hidden": t.P2P_AD_ST_HIDDEN,
        "active": t.P2P_AD_ST_ACTIVE,
        "closed": t.P2P_AD_ST_CLOSED,
    }.get(ad.status, t.P2P_AD_ST_INACTIVE)


async def _ad_text(ad: P2PAd) -> str:
    crypto, fiat = display_ticker(ad.crypto), ad.fiat_currency
    rate = Decimal(ad.rate_value or 0)
    amount_c = Decimal(ad.amount_crypto or 0)
    amount_f = amount_c * rate
    is_buy = ad.ad_type == "buy"
    head = t.P2P_AD_HEAD_BUY if is_buy else t.P2P_AD_HEAD_SELL
    lines = [
        f"📃 <b>{t.P2P_AD_NUM.format(id=ad.public_id)}</b>", "",
        head.format(crypto=f"<b>{crypto}</b>", fiat=f"<b>{fiat}</b>"), "",
        t.P2P_AD_F_RATE.format(rate=f"<b>{_fmt_num(rate)} {fiat}</b>"),
    ]
    if ad.rate_type == "float" and ad.rate_pct is not None:
        lines.append(t.P2P_AD_F_PCT.format(pct=f"<b>{ad.rate_pct}%</b>"))
    lines.append("")
    side_c = t.P2P_AD_F_BUYING if is_buy else t.P2P_AD_F_SELLING
    side_f = t.P2P_AD_F_GIVING if is_buy else t.P2P_AD_F_GETTING
    lines.append(side_c.format(v=f"<b>{_fmt_num(amount_c)} {crypto}</b>"))
    lines.append(side_f.format(v=f"<b>{_fmt_num(amount_f)} {fiat}</b>"))
    lines.append("")
    rate_nz = rate or Decimal("1")
    min_f = Decimal(ad.min_limit or 0)
    max_f = Decimal(ad.max_limit) if ad.max_limit is not None else None
    max_f_txt = _fmt_num(max_f) if max_f is not None else t.P2P_AD_UNLIMITED
    max_c_txt = _fmt_num(max_f / rate_nz) if max_f is not None else t.P2P_AD_UNLIMITED
    lines.append(t.P2P_AD_F_LIMITS.format(
        v=f"<b>{_fmt_num(min_f)} ~ {max_f_txt} {fiat} · {_fmt_num(min_f / rate_nz)} ~ {max_c_txt} {crypto}</b>"))
    lines.append("")
    lines.append(t.P2P_AD_F_TIME.format(v=f"<b>{ad.payment_time_min} {_minutes_word(ad.payment_time_min)}</b>"))
    lines.append("")
    lines.append(t.P2P_AD_F_METHODS)
    method_ids = json.loads(ad.payment_method_ids) if ad.payment_method_ids else []
    if method_ids:
        from app.bot.handlers.p2p_settings import _req_label
        async with SessionLocal() as db:
            for mid in method_ids:
                r = (await db.execute(
                    select(P2PPaymentMethod).where(P2PPaymentMethod.id == mid).limit(1)
                )).scalars().first()
                if r:
                    lines.append(f"·  {_req_label(r)}")
    if ad.description:
        lines.append("")
        lines.append(f"<blockquote expandable>{ad.description}</blockquote>")
    lines.append("")
    lines.append(f"<b>{_ad_status_line(ad)}</b>")
    return "\n".join(lines)


def _minutes_word(n: int) -> str:
    # 10/15/20 минут — для них всегда «минут»
    return t.P2P_MINUTES_WORD


async def render_ad_view(*, bot, chat_id, uid, uname, ad_id: int, mode: str = "normal"):
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        ad = await _load_ad(db, user.id, ad_id)
    if ad is None:
        await render_my_ads(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    text = await _ad_text(ad)

    if mode == "confirm_activate":
        text = text.rsplit("\n", 1)[0] + f"\n<b>{t.P2P_AD_ACTIVATE_LINE}</b>"
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=t.P2P_AD_CONFIRM, callback_data=f"pad:act_confirm:{ad.id}", style="success"),
            InlineKeyboardButton(text=t.P2P_AD_DECLINE, callback_data=f"pad:ad:{ad.id}"),
        ]])
    elif ad.status in ("active", "hidden"):
        show_hide = (
            InlineKeyboardButton(text=t.P2P_AD_HIDE_BTN, callback_data=f"pad:hide:{ad.id}")
            if ad.status == "active" else
            InlineKeyboardButton(text=t.P2P_AD_SHOW_BTN, callback_data=f"pad:show:{ad.id}")
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t.P2P_AD_SHARE_BTN, switch_inline_query=f"ad {ad.public_id}")],
            [show_hide],
            [InlineKeyboardButton(text=t.P2P_AD_DEACTIVATE_BTN, callback_data=f"pad:deactivate:{ad.id}")],
            [InlineKeyboardButton(text=t.BACK, callback_data="pad:list")],
        ])
    else:  # inactive / closed
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t.P2P_AD_ACTIVATE_BTN, callback_data=f"pad:activate:{ad.id}")],
            [
                InlineKeyboardButton(text=t.P2P_AD_E_RATE, callback_data=f"pad:e_rate:{ad.id}"),
                InlineKeyboardButton(text=t.P2P_AD_E_AMOUNT, callback_data=f"pad:e_amount:{ad.id}"),
            ],
            [
                InlineKeyboardButton(text=t.P2P_AD_E_LIMITS, callback_data=f"pad:e_limits:{ad.id}"),
                InlineKeyboardButton(text=t.P2P_AD_E_REQS, callback_data=f"pad:e_reqs:{ad.id}"),
            ],
            [
                InlineKeyboardButton(text=t.P2P_AD_E_DESC, callback_data=f"pad:e_desc:{ad.id}"),
                InlineKeyboardButton(text=t.P2P_AD_E_TIME, callback_data=f"pad:e_time:{ad.id}"),
            ],
            [InlineKeyboardButton(text=t.P2P_AD_RESTRICT_BTN, callback_data=f"pad:restrict:{ad.id}")],
            [InlineKeyboardButton(text=t.P2P_AD_CLOSE_BTN, callback_data=f"pad:close:{ad.id}")],
            [InlineKeyboardButton(text=t.BACK, callback_data="pad:list")],
        ])
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=kb, parse_mode="HTML", disable_web_preview=True)


# ---------------------------------------------------------------------------
# Ограничения
# ---------------------------------------------------------------------------

_RESTRICT_TRADES = [1, 5, 10, 25, 50, 100, 250, 500, 1000]
_RESTRICT_VOL = [5, 10, 25, 50, 100, 250, 500, 1000, 5000]
_RESTRICT_RATING = [100, 80, 60, 40]


async def render_restrict(*, bot, chat_id, uid, uname, ad_id: int):
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        ad = await _load_ad(db, user.id, ad_id)
    if ad is None:
        await render_my_ads(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    trades = f"{ad.req_trades}" if ad.req_trades else t.P2P_AD_ANY
    vol = f"{ad.req_volume}" if ad.req_volume else t.P2P_AD_ANY_M
    rating = f"{ad.req_rating}%" if ad.req_rating else t.P2P_AD_ANY_M
    text = f"📃 <b>{t.P2P_AD_NUM.format(id=ad.public_id)}</b>\n\n{t.P2P_AD_RESTRICT_BODY}"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t.P2P_AD_RT_TRADES.format(v=trades), callback_data=f"pad:r_trades:{ad.id}")],
        [InlineKeyboardButton(text=t.P2P_AD_RT_VOL.format(v=vol), callback_data=f"pad:r_vol:{ad.id}")],
        [InlineKeyboardButton(text=t.P2P_AD_RT_RATING.format(v=rating), callback_data=f"pad:r_rating:{ad.id}")],
        [InlineKeyboardButton(text=t.BACK, callback_data=f"pad:ad:{ad.id}")],
    ])
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=kb, parse_mode="HTML", disable_web_preview=True)


async def _render_restrict_pick(*, bot, chat_id, uid, ad_id: int, kind: str):
    if kind == "trades":
        body, opts, any_lbl = t.P2P_AD_RT_TRADES_BODY, _RESTRICT_TRADES, t.P2P_AD_ANY
        cb = "set_trades"
    elif kind == "vol":
        body, opts, any_lbl = t.P2P_AD_RT_VOL_BODY, _RESTRICT_VOL, t.P2P_AD_ANY_M
        cb = "set_vol"
    else:
        body, opts, any_lbl = t.P2P_AD_RT_RATING_BODY, _RESTRICT_RATING, t.P2P_AD_ANY_M
        cb = "set_rating"
    suffix = "%" if kind == "rating" else ""
    btns = [InlineKeyboardButton(text=f"{o}{suffix}", callback_data=f"pad:{cb}:{ad_id}:{o}") for o in opts]
    rows = [btns[i:i + 5] for i in range(0, len(btns), 5)]
    rows.append([InlineKeyboardButton(text=any_lbl, callback_data=f"pad:{cb}:{ad_id}:0")])
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data=f"pad:restrict:{ad_id}")])
    async with SessionLocal() as db:
        ad = (await db.execute(select(P2PAd).where(P2PAd.id == ad_id).limit(1))).scalars().first()
    pid = ad.public_id if ad else ""
    text = f"📃 <b>{t.P2P_AD_NUM.format(id=pid)}</b>\n\n{body}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


# ---------------------------------------------------------------------------
# Мои объявления
# ---------------------------------------------------------------------------

async def render_my_ads(*, bot, chat_id, uid, uname, page: int = 0):
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        ads = (await db.execute(
            select(P2PAd).where(P2PAd.user_id == user.id, P2PAd.status != "closed")
            .order_by(P2PAd.created_at.desc())
        )).scalars().all()
    pages = max(1, (len(ads) + ADS_PER_PAGE - 1) // ADS_PER_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = ads[page * ADS_PER_PAGE:(page + 1) * ADS_PER_PAGE]
    rows = []
    for ad in chunk:
        emoji = {"active": "🎾", "hidden": "🏐", "inactive": "🏀"}.get(ad.status, "🏀")
        crypto, fiat = display_ticker(ad.crypto), ad.fiat_currency
        rate = _fmt_num(Decimal(ad.rate_value or 0))
        min_f = _fmt_num(Decimal(ad.min_limit or 0))
        max_f = _fmt_num(Decimal(ad.max_limit)) if ad.max_limit is not None else "∞"
        label = f"{emoji} {crypto} / {fiat} · {rate} · {min_f}-{max_f}"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"pad:ad:{ad.id}")])
    if not chunk:
        rows.append([InlineKeyboardButton(text=t.P2P_AD_LIST_EMPTY, callback_data="p2p:noop")])
    pr = pager_row("pad:list_pg:", page, pages)
    if pr:
        rows.append(pr)
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="p2p:open")])
    text = f"📃 <b>{t.P2P_MY_ADS_TITLE}</b>\n\n{t.P2P_MY_ADS_BODY}"
    await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                          parse_mode="HTML", disable_web_preview=True)


# ---------------------------------------------------------------------------
# Редактирование существующего объявления — старт
# ---------------------------------------------------------------------------

async def _start_edit(*, bot, chat_id, uid, uname, ad_id: int, field: str):
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        ad = await _load_ad(db, user.id, ad_id)
    if ad is None:
        await render_my_ads(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    d = {
        "edit_id": ad.id, "type": ad.ad_type, "crypto": ad.crypto, "fiat": ad.fiat_currency,
        "rate_type": ad.rate_type, "rate_value": Decimal(ad.rate_value or 0), "rate_pct": ad.rate_pct or 100,
        "amount_crypto": Decimal(ad.amount_crypto or 0), "amount_unit": "crypto",
        "min_fiat": Decimal(ad.min_limit or 0),
        "max_fiat": (Decimal(ad.max_limit) if ad.max_limit is not None else None),
        "limit_unit": "fiat", "time": ad.payment_time_min,
        "req_ids": json.loads(ad.payment_method_ids) if ad.payment_method_ids else [],
        "description": ad.description,
    }
    _draft[uid] = d
    if field == "rate":
        await render_rate(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
    elif field == "amount":
        await render_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
    elif field == "limits":
        await render_limits(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
    elif field == "reqs":
        await render_pick_reqs(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
    elif field == "time":
        await render_time(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
    elif field == "desc":
        await render_desc(bot=bot, chat_id=chat_id, uid=uid, uname=uname)


async def _save_edit_and_view(*, bot, chat_id, uid, uname):
    """Сохранить отредактированные поля черновика в существующее объявление."""
    d = _draft.get(uid, {})
    ad_id = d.get("edit_id")
    if not ad_id:
        return
    _set_rate_value(d)
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        ad = await _load_ad(db, user.id, ad_id)
        if ad:
            ad.rate_type = d.get("rate_type", ad.rate_type)
            ad.rate_value = Decimal(d.get("rate_value") or 0)
            ad.rate_pct = d.get("rate_pct") if d.get("rate_type") == "float" else None
            ad.amount_crypto = Decimal(d.get("amount_crypto") or 0)
            ad.min_limit = Decimal(d.get("min_fiat") or 0)
            ad.max_limit = Decimal(d["max_fiat"]) if d.get("max_fiat") else None
            ad.payment_time_min = d.get("time", ad.payment_time_min)
            ad.payment_method_ids = json.dumps(list(d.get("req_ids", [])))
            ad.description = d.get("description")
            await db.commit()
    _draft.pop(uid, None)
    _clear_pending(uid)
    pending_state.clear(uid)
    await render_ad_view(bot=bot, chat_id=chat_id, uid=uid, uname=uname, ad_id=ad_id)


# ---------------------------------------------------------------------------
# Callback router
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("pad:"))
async def pad_callback(callback: CallbackQuery):
    if not callback.data or not callback.from_user or not callback.message or not callback.bot:
        return
    action = callback.data.split(":", 1)[1]
    bot = callback.bot
    chat_id = callback.message.chat.id
    uid = callback.from_user.id
    uname = callback.from_user.username
    d = _draft.setdefault(uid, {})

    async def ack():
        try:
            await callback.answer()
        except TelegramBadRequest:
            pass

    # ---- создание ----
    if action == "create":
        await ack(); await render_create_type(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action == "list":
        await ack(); await render_my_ads(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action.startswith("list_pg:"):
        await ack(); await render_my_ads(bot=bot, chat_id=chat_id, uid=uid, uname=uname, page=int(action.split(":", 1)[1])); return

    if action.startswith("type:"):
        d["type"] = action.split(":", 1)[1]
        await ack(); await render_pick_crypto(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return

    if action.startswith("crypto:"):
        d["crypto"] = action.split(":", 1)[1].upper()
        await ack(); await render_pick_fiat(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return

    if action == "crypto_custom":
        _arm(uid, _pending_crypto)
        await ack()
        await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid,
                              text=f"{_TITLE.format(t.P2P_AD_CREATE_TITLE)}\n\n{t.P2P_AD_CRYPTO_CUSTOM_PROMPT}",
                              reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                  InlineKeyboardButton(text=t.BACK, callback_data="pad:type:" + d.get("type", "buy"))]]),
                              parse_mode="HTML")
        return

    if action.startswith("fiat:"):
        d["fiat"] = action.split(":", 1)[1].upper()
        await ack(); await render_rate(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return

    if action.startswith("rt:"):
        d["rate_type"] = action.split(":", 1)[1]
        await ack(); await render_rate(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return

    if action == "rate_market":
        d["rate_type"] = "fixed"
        d["rate_value"] = Decimal(d.get("_market", "0"))
        await ack()
        if d.get("edit_id"):
            await _save_edit_and_view(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        else:
            await render_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("rpct:"):
        d["rate_type"] = "float"
        d["rate_pct"] = int(action.split(":", 1)[1])
        _set_rate_value(d)
        await ack()
        if d.get("edit_id"):
            await _save_edit_and_view(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        else:
            await render_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "rate_back":
        await ack(); await render_rate(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action == "amount_back":
        await ack(); await render_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action == "time_back":
        await ack(); await render_time(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action == "reqs_back":
        await ack(); await render_pick_reqs(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return

    if action.startswith("amt_unit:"):
        d["amount_unit"] = action.split(":", 1)[1]
        await ack(); await render_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return

    if action.startswith("lim_unit:"):
        d["limit_unit"] = action.split(":", 1)[1]
        await ack(); await render_limits(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action == "lim_min":
        await ack(); await _render_min_prompt(bot=bot, chat_id=chat_id, uid=uid); return
    if action == "lim_max":
        await ack(); await _render_max_prompt(bot=bot, chat_id=chat_id, uid=uid); return
    if action == "lim_back":
        await ack(); await render_limits(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action == "lim_next":
        await ack()
        if d.get("edit_id"):
            await _save_edit_and_view(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        else:
            await render_time(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("time:"):
        d["time"] = int(action.split(":", 1)[1])
        await ack()
        if d.get("edit_id"):
            await _save_edit_and_view(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        else:
            await render_pick_reqs(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("req_toggle:"):
        rid = int(action.split(":", 1)[1])
        cur = list(d.get("req_ids", []))
        if rid in cur:
            cur.remove(rid)
        else:
            # Прицепить можно только СВОЙ активный реквизит И только в валюте
            # объявления (защита от чужого req_id / кросс-валюты через callback).
            async with SessionLocal() as db:
                user = await _ledger.ensure_user(db, uid, uname)
                r = (await db.execute(
                    select(P2PPaymentMethod).where(
                        P2PPaymentMethod.id == rid,
                        P2PPaymentMethod.user_id == user.id,
                        P2PPaymentMethod.is_active.is_(True),
                    ).limit(1)
                )).scalars().first()
            if r is None or (d.get("fiat") and r.currency != d.get("fiat")):
                await ack(); return
            cur.append(rid)
        d["req_ids"] = cur
        await ack(); await render_pick_reqs(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action == "req_next":
        await ack()
        if d.get("edit_id"):
            await _save_edit_and_view(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        else:
            await render_desc(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "desc_skip":
        await ack()
        if d.get("edit_id"):
            await _save_edit_and_view(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        else:
            await _finalize_create(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    # ---- управление ----
    if action.startswith("ad:"):
        await ack(); await render_ad_view(bot=bot, chat_id=chat_id, uid=uid, uname=uname, ad_id=int(action.split(":", 1)[1])); return

    if action.startswith("activate:"):
        await ack(); await render_ad_view(bot=bot, chat_id=chat_id, uid=uid, uname=uname, ad_id=int(action.split(":", 1)[1]), mode="confirm_activate"); return

    if action.startswith(("act_confirm:", "show:", "hide:", "deactivate:")):
        verb, _, sid = action.partition(":")
        ad_id = int(sid)
        new_status = {"act_confirm": "hidden", "show": "active", "hide": "hidden", "deactivate": "inactive"}[verb]
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            ad = await _load_ad(db, user.id, ad_id)
            if ad:
                # Активация sell-объявления — только если на кошельках хватает крипты.
                if verb in ("act_confirm", "show") and ad.ad_type == "sell":
                    if not await _owner_has_crypto(user.id, ad.crypto, Decimal(ad.amount_crypto or 0)):
                        await callback.answer(
                            t.P2P_AD_NOT_ENOUGH_CRYPTO.format(crypto=display_ticker(ad.crypto)),
                            show_alert=True)
                        return
                ad.status = new_status
                await db.commit()
        await ack(); await render_ad_view(bot=bot, chat_id=chat_id, uid=uid, uname=uname, ad_id=ad_id); return

    if action.startswith("close:"):
        ad_id = int(action.split(":", 1)[1])
        await ack()
        async with SessionLocal() as db:
            ad = (await db.execute(select(P2PAd).where(P2PAd.id == ad_id).limit(1))).scalars().first()
        pid = ad.public_id if ad else ""
        text = f"📃 <b>{t.P2P_AD_NUM.format(id=pid)}</b>\n\n{t.P2P_AD_CLOSE_CONFIRM}"
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=t.P2P_AD_CLOSE_YES, callback_data=f"pad:close_confirm:{ad_id}", style="success"),
            InlineKeyboardButton(text=t.BACK, callback_data=f"pad:ad:{ad_id}"),
        ]])
        await push_text_panel(bot=bot, chat_id=chat_id, user_id=uid, text=text, reply_markup=kb, parse_mode="HTML")
        return
    if action.startswith("close_confirm:"):
        ad_id = int(action.split(":", 1)[1])
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            ad = await _load_ad(db, user.id, ad_id)
            if ad:
                ad.status = "closed"
                await db.commit()
        await ack(); await render_my_ads(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return

    # ---- ограничения ----
    if action.startswith("restrict:"):
        await ack(); await render_restrict(bot=bot, chat_id=chat_id, uid=uid, uname=uname, ad_id=int(action.split(":", 1)[1])); return
    if action.startswith("r_trades:"):
        await ack(); await _render_restrict_pick(bot=bot, chat_id=chat_id, uid=uid, ad_id=int(action.split(":", 1)[1]), kind="trades"); return
    if action.startswith("r_vol:"):
        await ack(); await _render_restrict_pick(bot=bot, chat_id=chat_id, uid=uid, ad_id=int(action.split(":", 1)[1]), kind="vol"); return
    if action.startswith("r_rating:"):
        await ack(); await _render_restrict_pick(bot=bot, chat_id=chat_id, uid=uid, ad_id=int(action.split(":", 1)[1]), kind="rating"); return
    if action.startswith(("set_trades:", "set_vol:", "set_rating:")):
        verb, sid, val = action.split(":")
        ad_id, v = int(sid), int(val)
        field = {"set_trades": "req_trades", "set_vol": "req_volume", "set_rating": "req_rating"}[verb]
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            ad = await _load_ad(db, user.id, ad_id)
            if ad:
                setattr(ad, field, v or None)
                await db.commit()
        await ack(); await render_restrict(bot=bot, chat_id=chat_id, uid=uid, uname=uname, ad_id=ad_id); return

    # ---- редактирование ----
    if action.startswith("e_rate:"):
        await ack(); await _start_edit(bot=bot, chat_id=chat_id, uid=uid, uname=uname, ad_id=int(action.split(":", 1)[1]), field="rate"); return
    if action.startswith("e_amount:"):
        await ack(); await _start_edit(bot=bot, chat_id=chat_id, uid=uid, uname=uname, ad_id=int(action.split(":", 1)[1]), field="amount"); return
    if action.startswith("e_limits:"):
        await ack(); await _start_edit(bot=bot, chat_id=chat_id, uid=uid, uname=uname, ad_id=int(action.split(":", 1)[1]), field="limits"); return
    if action.startswith("e_reqs:"):
        await ack(); await _start_edit(bot=bot, chat_id=chat_id, uid=uid, uname=uname, ad_id=int(action.split(":", 1)[1]), field="reqs"); return
    if action.startswith("e_time:"):
        await ack(); await _start_edit(bot=bot, chat_id=chat_id, uid=uid, uname=uname, ad_id=int(action.split(":", 1)[1]), field="time"); return
    if action.startswith("e_desc:"):
        await ack(); await _start_edit(bot=bot, chat_id=chat_id, uid=uid, uname=uname, ad_id=int(action.split(":", 1)[1]), field="desc"); return
    if action.startswith("e_desc_del:"):
        ad_id = int(action.split(":", 1)[1])
        d["description"] = None
        await ack(); await _save_edit_and_view(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return


# ---------------------------------------------------------------------------
# Текстовый ввод (курс / сумма / мин / макс / описание / кастом-крипта)
# ---------------------------------------------------------------------------

def _parse_dec(text: str) -> Decimal | None:
    try:
        v = Decimal(text.replace(",", ".").replace(" ", ""))
        return v if v > 0 else None
    except (InvalidOperation, ValueError):
        return None


@router.message(lambda m: bool(
    m.from_user and m.text and not m.text.startswith("/") and m.from_user.id in (
        _pending_rate | _pending_amount | _pending_min | _pending_max | _pending_desc | _pending_crypto
    )
))
async def pad_text_input(message: Message):
    if not message.from_user or not message.text or not message.bot:
        return
    uid = message.from_user.id
    uname = message.from_user.username
    bot = message.bot
    chat_id = message.chat.id
    text = message.text.strip()
    d = _draft.setdefault(uid, {})

    if not pending_state.fresh(uid):
        _clear_pending(uid)
        pending_state.clear(uid)
        return

    # Кастомная крипта.
    if uid in _pending_crypto:
        try:
            await message.delete()
        except Exception:
            pass
        d["crypto"] = text.upper().lstrip("$")
        _clear_pending(uid)
        await render_pick_fiat(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    # Курс.
    if uid in _pending_rate:
        try:
            await message.delete()
        except Exception:
            pass
        if d.get("rate_type") == "float":
            try:
                pct = int(Decimal(text.replace(",", ".").replace("%", "").strip()))
            except (InvalidOperation, ValueError):
                await bot.send_message(chat_id, t.P2P_AD_BAD_NUMBER); return
            if not (_RATE_MIN_PCT <= pct <= _RATE_MAX_PCT):
                await bot.send_message(chat_id, t.P2P_AD_PCT_RANGE.format(lo=_RATE_MIN_PCT, hi=_RATE_MAX_PCT)); return
            d["rate_pct"] = pct
            _set_rate_value(d)
        else:
            v = _parse_dec(text)
            if v is None:
                await bot.send_message(chat_id, t.P2P_AD_BAD_NUMBER); return
            d["rate_value"] = v
        _clear_pending(uid)
        if d.get("edit_id"):
            await _save_edit_and_view(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        else:
            await render_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    # Сумма.
    if uid in _pending_amount:
        try:
            await message.delete()
        except Exception:
            pass
        v = _parse_dec(text)
        if v is None:
            await bot.send_message(chat_id, t.P2P_AD_BAD_NUMBER); return
        rate = Decimal(d.get("rate_value") or 0) or Decimal("1")
        amount_crypto = v if d.get("amount_unit", "crypto") == "crypto" else (v / rate)
        # Объём в USD-эквиваленте должен быть в диапазоне $2–$5000.
        async with SessionLocal() as db:
            usd_fiat = await p2p_rate_service.usd_to_fiat(db, d["fiat"]) or Decimal("1")
        vol_usd = (amount_crypto * rate) / usd_fiat
        if vol_usd < _MIN_VOL_USD or vol_usd > _MAX_BUY_USD:
            await bot.send_message(chat_id, t.P2P_AD_VOL_RANGE.format(
                lo=f"${_fmt_num(_MIN_VOL_USD)}", hi=f"${_fmt_num(_MAX_BUY_USD)}"))
            await render_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        d["amount_crypto"] = amount_crypto
        _clear_pending(uid)
        if d.get("edit_id"):
            await _save_edit_and_view(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        else:
            await render_limits(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    # Минимум.
    if uid in _pending_min:
        try:
            await message.delete()
        except Exception:
            pass
        v = _parse_dec(text)
        if v is None:
            await bot.send_message(chat_id, t.P2P_AD_BAD_NUMBER); return
        rate = Decimal(d.get("rate_value") or 0) or Decimal("1")
        d["min_fiat"] = v if d.get("limit_unit", "fiat") == "fiat" else (v * rate)
        _clear_pending(uid)
        await render_limits(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    # Максимум.
    if uid in _pending_max:
        try:
            await message.delete()
        except Exception:
            pass
        v = _parse_dec(text)
        if v is None:
            await bot.send_message(chat_id, t.P2P_AD_BAD_NUMBER); return
        rate = Decimal(d.get("rate_value") or 0) or Decimal("1")
        d["max_fiat"] = v if d.get("limit_unit", "fiat") == "fiat" else (v * rate)
        _clear_pending(uid)
        await render_limits(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    # Описание.
    if uid in _pending_desc:
        try:
            await message.delete()
        except Exception:
            pass
        desc = text[:512]
        d["description"] = desc
        _clear_pending(uid)
        if d.get("edit_id"):
            await _save_edit_and_view(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        else:
            await _finalize_create(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
