"""
Раздел «Обмен» (swap) — обмен валют через DeDust.

Стейт-машина на юзера: выбор валюты Из/На, ввод суммы Отдать/Получить,
подтверждение и исполнение. Котировки и исполнение — в app.services.swap_service.

Деньги реальные: первый боевой обмен тестируется на мелкой сумме.
"""

from __future__ import annotations

import logging
from decimal import Decimal

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)

from app.bot import pending_state
from app.bot.emoji import coin_cid, with_icon
from app.bot.panel import ack
from app.bot.panel import push_text_panel
from app.db.models import AccountType
from app.db.session import SessionLocal
from app.i18n import display_ticker
from app.localization import t
from app.services import swap_service
from app.services.keyed_lock import keyed_lock
from app.services.ledger_service import LedgerService
from app.services.security import SecretCipher

log = logging.getLogger(__name__)
router = Router(name="swap")
_ledger = LedgerService()
_cipher = SecretCipher()

# uid → {"from": sym, "to": sym, "give": Decimal, "get": Decimal}
_swap: dict[int, dict] = {}
_pending_give: set[int] = set()
_pending_get: set[int] = set()
_pending_to_custom: set[int] = set()

# Валюты, доступные в «На» как быстрые кнопки.
_QUICK_TO = ["USDT", "TON"]
# Быстрые пары обмена (верхний ряд): 2 стандартные (USDT↔GRAM) + 2 популярные
# (USDT↔NOT). Символы внутренние (TON отображается как GRAM через display_ticker).
_QUICK_PAIRS: list[tuple[str, str]] = [
    ("USDT", "TON"),
    ("TON", "USDT"),
    ("USDT", "NOT"),
    ("NOT", "USDT"),
]
_SLIPPAGE = Decimal("0.01")  # 1% защита от проскальзывания


def _fmt(amount: Decimal | None) -> str:
    if amount is None:
        return "—"
    a = Decimal(amount)
    if a == 0:
        return "0"
    q = a.quantize(Decimal("0.0001")) if a >= 1 else a.quantize(Decimal("0.00000001"))
    return format(q.normalize(), "f")


async def _primary_and_coins(uid: int, uname: str | None):
    """Возвращает (primary_account, coins, ton_price) или (None, [], None)."""
    from app.bot.handlers.profile import _fetch_wallet_coins, _current_wallet_idx
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        accounts = await _ledger.get_active_accounts_by_type(
            db, user.id, AccountType.TON_WALLET,
        )
    if not accounts:
        return None, [], None
    primary = next((a for a in accounts if a.is_favorite), None) or accounts[
        max(0, min(_current_wallet_idx.get(uid, 0), len(accounts) - 1))
    ]
    coins, ton_price = await _fetch_wallet_coins(primary)
    return primary, coins, ton_price


def _coin_balance(coins: list[dict], sym: str) -> Decimal:
    for c in coins:
        if (c.get("symbol") or "").upper() == sym.upper():
            return c.get("amount") or Decimal("0")
    return Decimal("0")


def _coin_unit_usd(coins: list[dict], sym: str) -> Decimal | None:
    for c in coins:
        if (c.get("symbol") or "").upper() == sym.upper():
            return c.get("unit_usd")
    return None


# ---------------------------------------------------------------------------
# Главный экран обмена
# ---------------------------------------------------------------------------

async def render_swap_main(*, bot: Bot, chat_id: int, uid: int, uname: str | None):
    st = _swap.setdefault(uid, {})
    frm, to = st.get("from"), st.get("to")
    give, get = st.get("give"), st.get("get")

    from app.bot.handlers.profile import fmt_usd_in_base, swap_fee_schedule_lines
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        base_ccy = user.base_currency.value if user.base_currency else "USD"
    min_base = await fmt_usd_in_base(swap_service.SWAP_MIN_USD, base_ccy)

    lines = [f"<b>{t.SWAP_TITLE}</b>", ""]
    lines.append(t.SWAP_MIN_LINE.format(min=min_base))
    lines.append("")
    lines.append(t.SWAP_FEES)
    lines.extend(await swap_fee_schedule_lines(base_ccy))
    lines.append("")
    if frm and to and (give is not None) and (get is not None):
        lines.append(t.SWAP_NOW_SWAPPING.format(
            give=_fmt(give), frm=display_ticker(frm),
            get=_fmt(get), to=display_ticker(to),
        ))
        lines.append("")
    lines.append(t.SWAP_PICK_HINT)

    from_label = display_ticker(frm) if frm else t.SWAP_LBL_FROM
    to_label = display_ticker(to) if to else t.SWAP_LBL_TO
    give_label = f"{_fmt(give)}" if give is not None else t.SWAP_LBL_GIVE
    get_label = f"{_fmt(get)}" if get is not None else t.SWAP_LBL_GET

    ready = bool(frm and to and give is not None and get is not None)
    # Верхний ряд — быстрые пары: тап выбирает Из/На разом, активная подсвечена.
    pair_row = [
        InlineKeyboardButton(
            text=f"{display_ticker(pf)}/{display_ticker(pt)}",
            callback_data=f"swap:pair:{pf}:{pt}",
            style="success" if (frm == pf and to == pt) else None,
        )
        for pf, pt in _QUICK_PAIRS
    ]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        pair_row,
        [
            InlineKeyboardButton(text=from_label, callback_data="swap:from"),
            InlineKeyboardButton(text=to_label, callback_data="swap:to"),
        ],
        [
            InlineKeyboardButton(text=give_label, callback_data="swap:give"),
            InlineKeyboardButton(text=get_label, callback_data="swap:get"),
        ],
        [InlineKeyboardButton(
            text=t.SWAP_BTN_DO, callback_data="swap:do" if ready else "swap:noop",
            style="success" if ready else None,
        )],
        [InlineKeyboardButton(text=t.BACK, callback_data="crypto:refresh")],
    ])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text="\n".join(lines), reply_markup=kb, parse_mode="HTML",
        disable_web_preview=True,
    )


# ---------------------------------------------------------------------------
# Экран выбора валюты «Из»
# ---------------------------------------------------------------------------

async def _render_pick_from(*, bot, chat_id, uid, uname):
    primary, coins, ton_price = await _primary_and_coins(uid, uname)
    if primary is None:
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"<b>{t.SWAP_TITLE}</b>\n\n{t.SWAP_NO_WALLET}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t.BACK, callback_data="swap:open"),
            ]]),
            parse_mode="HTML",
        )
        return

    # Только swap-поддерживаемые монеты с балансом >= минимума.
    btns: list[InlineKeyboardButton] = []
    for c in coins:
        sym = (c.get("symbol") or "").upper()
        if not swap_service.is_swap_supported(sym):
            continue
        bal = c.get("amount") or Decimal("0")
        unit = c.get("unit_usd")
        if not bal or bal <= 0:
            continue
        # фильтр по минимуму в USD (если знаем цену)
        if unit and unit > 0 and (bal * unit) < swap_service.SWAP_MIN_USD:
            continue
        btns.append(InlineKeyboardButton(callback_data=f"swap:setfrom:{sym}", **with_icon(display_ticker(sym), coin_cid(sym))))

    rows = [btns[i:i + 3] for i in range(0, len(btns), 3)] or [[
        InlineKeyboardButton(text=t.SWAP_NO_COINS, callback_data="swap:noop"),
    ]]
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="swap:open")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=f"<b>{t.SWAP_TITLE}</b>\n\n{t.SWAP_PICK_FROM}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML",
    )


# ---------------------------------------------------------------------------
# Экран выбора валюты «На»
# ---------------------------------------------------------------------------

async def _render_pick_to(*, bot, chat_id, uid, uname):
    st = _swap.setdefault(uid, {})
    frm = st.get("from")
    btns = [
        InlineKeyboardButton(callback_data=f"swap:setto:{sym}", **with_icon(display_ticker(sym), coin_cid(sym)))
        for sym in _QUICK_TO if sym != (frm or "")
    ]
    rows = [btns] if btns else []
    rows.append([InlineKeyboardButton(text=t.SWAP_TO_CUSTOM_BTN, callback_data="swap:to_custom")])
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="swap:open")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=f"<b>{t.SWAP_TITLE}</b>\n\n{t.SWAP_PICK_TO}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML",
    )


# ---------------------------------------------------------------------------
# Пересчёт пар give/get
# ---------------------------------------------------------------------------

async def _recompute_from_give(uid: int, coins: list[dict]):
    """Юзер задал give → считаем get (за вычетом нашей комиссии)."""
    st = _swap[uid]
    frm, to, give = st["from"], st["to"], st["give"]
    unit = _coin_unit_usd(coins, frm)
    fee = swap_service.compute_fee(give, frm, unit)
    st["fee"] = fee
    swap_amt = give - fee
    if swap_amt <= 0:
        st["get"] = Decimal("0")
        return
    q = await swap_service.get_quote(from_symbol=frm, to_symbol=to, amount_in=swap_amt)
    st["get"] = q["amount_out"]


async def _recompute_from_get(uid: int, coins: list[dict]):
    """Юзер задал get → считаем give (вход + наша комиссия)."""
    st = _swap[uid]
    frm, to, get = st["from"], st["to"], st["get"]
    swap_amt = await swap_service.get_reverse_quote(
        from_symbol=frm, to_symbol=to, amount_out=get,
    )
    unit = _coin_unit_usd(coins, frm)
    fee = swap_service.compute_fee(swap_amt, frm, unit)
    st["fee"] = fee
    st["give"] = swap_amt + fee


# ---------------------------------------------------------------------------
# Callback router
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("swap:"))
async def swap_callback(callback: CallbackQuery):
    if not callback.data or not callback.from_user or not callback.message or not callback.bot:
        return
    action = callback.data.split(":", 1)[1]
    bot = callback.bot
    chat_id = callback.message.chat.id
    uid = callback.from_user.id
    uname = callback.from_user.username

    if action == "noop":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        return

    if action == "open":
        _clear_pending(uid)
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await render_swap_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "from":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await _render_pick_from(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "to":
        st = _swap.get(uid, {})
        if not st.get("from"):
            await callback.answer(t.SWAP_PICK_FIRST_FROM, show_alert=True)
            return
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await _render_pick_to(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("pair:"):
        parts = action.split(":")
        pf = parts[1].upper() if len(parts) > 1 else ""
        pt = parts[2].upper() if len(parts) > 2 else ""
        if not (swap_service.is_swap_supported(pf) and swap_service.is_swap_supported(pt)) or pf == pt:
            ack(callback)
            return
        st = _swap.setdefault(uid, {})
        st["from"] = pf
        st["to"] = pt
        st.pop("give", None); st.pop("get", None); st.pop("fee", None)
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await render_swap_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("setfrom:"):
        sym = action.split(":", 1)[1].upper()
        st = _swap.setdefault(uid, {})
        st["from"] = sym
        # Если «На» совпало — сбрасываем его.
        if st.get("to") == sym:
            st.pop("to", None)
        st.pop("give", None); st.pop("get", None); st.pop("fee", None)
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await render_swap_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("setto:"):
        sym = action.split(":", 1)[1].upper()
        st = _swap.setdefault(uid, {})
        if sym == st.get("from"):
            await callback.answer(t.SWAP_ALREADY_FROM, show_alert=True)
            return
        st["to"] = sym
        st.pop("give", None); st.pop("get", None); st.pop("fee", None)
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await render_swap_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "to_custom":
        _clear_pending(uid)
        _pending_to_custom.add(uid)
        pending_state.mark(uid)
        ack(callback)
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"<b>{t.SWAP_TITLE}</b>\n\n{t.SWAP_TO_CUSTOM_PROMPT}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t.BACK, callback_data="swap:open"),
            ]]),
            parse_mode="HTML",
        )
        return

    if action in ("give", "get"):
        st = _swap.get(uid, {})
        if not (st.get("from") and st.get("to")):
            await callback.answer(t.SWAP_PICK_BOTH, show_alert=True)
            return
        ack(callback)
        await _render_amount_prompt(bot=bot, chat_id=chat_id, uid=uid, uname=uname, side=action)
        return

    if action.startswith("give_") or action.startswith("get_"):
        # give_min / give_max / get_min / get_max
        side, which = action.split("_", 1)
        ack(callback)
        await _apply_minmax(bot=bot, chat_id=chat_id, uid=uid, uname=uname, side=side, which=which)
        return

    if action == "do":
        st = _swap.get(uid, {})
        if not (st.get("from") and st.get("to") and st.get("give") is not None and st.get("get") is not None):
            await callback.answer(t.SWAP_FILL_ALL, show_alert=True)
            return
        ack(callback)
        await _render_confirm(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "confirm":
        ack(callback)
        # Serialize per user: a double-tap must not run the swap twice
        # (state is cleared only at the end of _execute).
        async with keyed_lock(f"swap:{uid}"):
            await _execute(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return


def _clear_pending(uid: int):
    _pending_give.discard(uid)
    _pending_get.discard(uid)
    _pending_to_custom.discard(uid)


# Навигация (callback/команда) снимает ожидание ввода суммы/валюты обмена.
pending_state.register_canceler(_clear_pending)


# ---------------------------------------------------------------------------
# Ввод суммы
# ---------------------------------------------------------------------------

async def _render_amount_prompt(*, bot, chat_id, uid, uname, side: str):
    st = _swap[uid]
    frm, to = st["from"], st["to"]
    primary, coins, ton_price = await _primary_and_coins(uid, uname)

    if side == "give":
        sym = frm
        bal = _coin_balance(coins, frm)
        unit = _coin_unit_usd(coins, frm)
        gas_reserve = Decimal("0.18") if frm == "TON" else Decimal("0")
        max_amt = max(Decimal("0"), bal - gas_reserve)
        min_amt = (swap_service.SWAP_MIN_USD / unit) if (unit and unit > 0) else Decimal("0")
        prompt = t.SWAP_AMOUNT_GIVE_PROMPT.format(sym=display_ticker(sym))
        _clear_pending(uid); _pending_give.add(uid); pending_state.mark(uid)
    else:
        sym = to
        # min/max получаемого ≈ котировка min/max отдаваемого
        bal = _coin_balance(coins, frm)
        unit = _coin_unit_usd(coins, frm)
        gas_reserve = Decimal("0.18") if frm == "TON" else Decimal("0")
        give_max = max(Decimal("0"), bal - gas_reserve)
        give_min = (swap_service.SWAP_MIN_USD / unit) if (unit and unit > 0) else Decimal("0")
        try:
            min_amt = (await swap_service.get_quote(
                from_symbol=frm, to_symbol=to, amount_in=give_min)
            )["amount_out"] if give_min > 0 else Decimal("0")
            max_amt = (await swap_service.get_quote(
                from_symbol=frm, to_symbol=to, amount_in=give_max)
            )["amount_out"] if give_max > 0 else Decimal("0")
        except Exception:
            min_amt = max_amt = Decimal("0")
        prompt = t.SWAP_AMOUNT_GET_PROMPT.format(sym=display_ticker(sym))
        _clear_pending(uid); _pending_get.add(uid); pending_state.mark(uid)

    rows = [[
        InlineKeyboardButton(text=t.SWAP_BTN_MIN.format(amt=_fmt(min_amt), sym=display_ticker(sym)), callback_data=f"swap:{side}_min"),
        InlineKeyboardButton(text=t.SWAP_BTN_MAX.format(amt=_fmt(max_amt), sym=display_ticker(sym)), callback_data=f"swap:{side}_max"),
    ], [InlineKeyboardButton(text=t.BACK, callback_data="swap:open")]]

    st["_minmax"] = {"side": side, "min": str(min_amt), "max": str(max_amt)}
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=f"<b>{t.SWAP_TITLE}</b>\n\n{prompt}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML",
    )


async def _apply_minmax(*, bot, chat_id, uid, uname, side: str, which: str):
    st = _swap.get(uid, {})
    mm = st.get("_minmax") or {}
    if mm.get("side") != side:
        await render_swap_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    val = Decimal(mm.get(which, "0"))
    await _set_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname, side=side, value=val)


async def _set_amount(*, bot, chat_id, uid, uname, side: str, value: Decimal):
    st = _swap.setdefault(uid, {})
    _, coins, _ = await _primary_and_coins(uid, uname)
    try:
        if side == "give":
            st["give"] = value
            await _recompute_from_give(uid, coins)
        else:
            st["get"] = value
            await _recompute_from_get(uid, coins)
    except swap_service.SwapError as e:
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"<b>{t.SWAP_TITLE}</b>\n\n❌ {e}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t.BACK, callback_data="swap:open"),
            ]]), parse_mode="HTML",
        )
        return
    except Exception:
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"<b>{t.SWAP_TITLE}</b>\n\n❌ {t.SWAP_QUOTE_FAILED}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t.BACK, callback_data="swap:open"),
            ]]), parse_mode="HTML",
        )
        return
    _clear_pending(uid)
    await render_swap_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)


@router.message(lambda m: bool(
    m.from_user and m.text and not m.text.startswith("/") and (
        m.from_user.id in _pending_give
        or m.from_user.id in _pending_get
        or m.from_user.id in _pending_to_custom
    )
))
async def swap_text_input(message: Message):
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

    if uid in _pending_to_custom:
        sym = text.upper().lstrip("$").strip()
        st = _swap.setdefault(uid, {})
        # Чистим сообщение юзера с тикером, чтобы не засорять чат.
        try:
            await message.delete()
        except Exception:
            pass
        if not swap_service.is_swap_supported(sym):
            await bot.send_message(chat_id, t.SWAP_UNSUPPORTED.format(sym=sym))
            return
        if sym == st.get("from"):
            await bot.send_message(chat_id, t.SWAP_ALREADY_FROM)
            return
        st["to"] = sym
        st.pop("give", None); st.pop("get", None); st.pop("fee", None)
        _clear_pending(uid)
        await render_swap_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    # Ввод суммы.
    side = "give" if uid in _pending_give else "get"
    try:
        value = Decimal(text.replace(",", "."))
    except Exception:
        await message.reply(t.SWAP_ENTER_NUMBER)
        return
    if value <= 0:
        await message.reply(t.SWAP_AMOUNT_POSITIVE)
        return
    await _set_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname, side=side, value=value)


# ---------------------------------------------------------------------------
# Подтверждение + исполнение
# ---------------------------------------------------------------------------

async def _render_confirm(*, bot, chat_id, uid, uname):
    st = _swap[uid]
    frm, to, give, get = st["from"], st["to"], st["give"], st["get"]
    fee = st.get("fee", Decimal("0"))
    text = (
        f"<b>{t.SWAP_TITLE}</b>\n\n"
        f"{t.SWAP_CONFIRM_TITLE}\n"
        f"{t.SWAP_CONFIRM_GIVE.format(give=_fmt(give), frm=display_ticker(frm))}\n"
        f"{t.SWAP_CONFIRM_GET.format(get=_fmt(get), to=display_ticker(to))}\n"
        f"{t.SWAP_CONFIRM_FEE.format(fee=_fmt(fee), frm=display_ticker(frm))}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=t.SWAP_BTN_CONFIRM, callback_data="swap:confirm", style="success"),
            InlineKeyboardButton(text=t.SWAP_BTN_CANCEL, callback_data="swap:open"),
        ],
    ])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=kb, parse_mode="HTML",
    )


async def _execute(*, bot, chat_id, uid, uname):
    st = _swap.get(uid, {})
    frm, to, give, get = st.get("from"), st.get("to"), st.get("give"), st.get("get")
    fee = st.get("fee", Decimal("0"))
    if not (frm and to and give is not None and get is not None):
        await render_swap_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    primary, coins, _ = await _primary_and_coins(uid, uname)
    if primary is None or not primary.encrypted_secret:
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"<b>{t.SWAP_TITLE}</b>\n\n❌ {t.SWAP_NO_PRIMARY}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t.BACK, callback_data="swap:open"),
            ]]), parse_mode="HTML",
        )
        return

    # Валидация баланса, чтобы swap-нога не отвалилась молча из-за нехватки газа.
    # gton — отображаемый тикер TON-монеты (после ребренда → GRAM); сеть остаётся TON.
    gton = display_ticker("TON")
    ton_bal = _coin_balance(coins, "TON")
    err = None
    if frm == "TON":
        # Нужно: give (отдаём) + ~0.18 TON на газ свопа/сети (излишек вернётся).
        need = give + Decimal("0.18")
        if ton_bal < need:
            err = t.SWAP_INSUFFICIENT_TON.format(
                g=gton, need=_fmt(need), bal=_fmt(ton_bal))
    else:
        from_bal = _coin_balance(coins, frm)
        if from_bal < give:
            err = t.SWAP_INSUFFICIENT_FROM.format(
                sym=display_ticker(frm), give=_fmt(give), have=_fmt(from_bal))
        elif ton_bal < Decimal("0.25"):
            err = t.SWAP_INSUFFICIENT_GAS.format(g=gton, bal=_fmt(ton_bal))
    if err:
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"<b>{t.SWAP_TITLE}</b>\n\n❌ {err}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t.BACK, callback_data="swap:open"),
            ]]), parse_mode="HTML",
        )
        return

    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=f"<b>{t.SWAP_TITLE}</b>\n\n{t.SWAP_EXECUTING.format(give=_fmt(give), frm=display_ticker(frm), to=display_ticker(to))}",
        reply_markup=None, parse_mode="HTML",
    )

    # Guard the slippage floor before touching the seed: a non-positive quote
    # would yield min_out=0 and swap with no slippage protection at all.
    if get is None or get <= 0:
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"<b>{t.SWAP_TITLE}</b>\n\n❌ {t.SVC_SWAP_QUOTE_FAILED}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t.BACK, callback_data="swap:open"),
            ]]), parse_mode="HTML",
        )
        return

    try:
        seed = _cipher.decrypt(primary.encrypted_secret)
        min_out = (get * (Decimal("1") - _SLIPPAGE))
        await swap_service.execute_swap(
            seed=seed,
            from_address=primary.external_ref,
            from_symbol=frm, to_symbol=to,
            amount_in=give, fee_in=fee, min_out=min_out,
        )
    except swap_service.SwapError as e:
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"<b>{t.SWAP_TITLE}</b>\n\n❌ {e}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t.BACK, callback_data="swap:open"),
            ]]), parse_mode="HTML",
        )
        return
    except Exception as e:  # noqa: BLE001
        log.exception("swap execute failed: %r", e)
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"<b>{t.SWAP_TITLE}</b>\n\n{t.SWAP_ERROR.format(e=repr(e))}"[:300],
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t.BACK, callback_data="swap:open"),
            ]]), parse_mode="HTML",
        )
        return

    # Успех — карточка с двумя суммами.
    await _send_success(bot=bot, chat_id=chat_id, uid=uid, uname=uname,
                        frm=frm, to=to, give=give, get=get)

    # Реф-награда: 15% от комиссии обмена — рефоводу свапающего (non-fatal).
    try:
        if fee and fee > 0:
            unit = next(
                (c.get("unit_usd") for c in coins
                 if (c.get("symbol") or "").upper() == frm.upper()),
                None,
            )
            if unit and unit > 0:
                from app.services import referral_service, fee_ledger_service
                # Учёт дохода: комиссия обмена.
                await fee_ledger_service.income("swap", fee * unit, note=frm)
                async with SessionLocal() as _rdb:
                    _u = await _ledger.ensure_user(_rdb, uid, uname)
                    await referral_service.accrue_fee_usd(
                        _rdb, _u, fee_usd=fee * unit,
                        share=referral_service.SWAP_FEE_REFERRAL_SHARE,
                        source="swap_fee", fee_currency=frm, fee_amount=fee,
                        bot=bot,
                    )
    except Exception:
        log.exception("swap referral accrue failed (non-fatal)")

    _swap.pop(uid, None)


async def _send_success(*, bot, chat_id, uid, uname, frm, to, give, get):
    text = (
        f"<b>{t.SWAP_DONE_TITLE}</b>\n\n"
        f"{t.SWAP_DONE_GIVEN.format(give=_fmt(give), frm=display_ticker(frm))}\n"
        f"{t.SWAP_DONE_GOT.format(get=_fmt(get), to=display_ticker(to))}\n\n"
        f"{t.SWAP_DONE_ETA}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t.SWAP_BTN_WALLET, callback_data="crypto:refresh")],
    ])
    image_url = None
    try:
        from app.bot.cards import get_swap_card_image_url
        image_url = await get_swap_card_image_url(
            give=give, give_sym=frm, get=get, get_sym=to,
        )
    except Exception as exc:
        log.warning("swap card render failed: %r", exc)

    if image_url:
        from aiogram.types import LinkPreviewOptions
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid, text=text,
            reply_markup=kb, parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(
                url=image_url, prefer_large_media=True, show_above_text=True,
            ),
        )
    else:
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid, text=text,
            reply_markup=kb, parse_mode="HTML", disable_web_preview=True,
        )
