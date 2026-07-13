"""
Раздел «Подписки» (subscriptions) — Phase 2.

Автор подключает канал/группу (через добавление бота админом, пересыл
сообщения или ID), управляет списком подключённых каналов. Тарифы, оформление
и оплата — следующие фазы. Callback-префикс `subs:`.
"""

from __future__ import annotations

import html
import logging
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery, ChatJoinRequest, ChatMemberUpdated, InlineKeyboardButton,
    InlineKeyboardMarkup, LinkPreviewOptions, Message,
)

from app.bot import pending_state
from app.bot.emoji import with_icon
from app.bot.panel import push_text_panel
from app.db.models import AccountType
from app.db.session import SessionLocal
from app.i18n import display_ticker
from app.localization import t as L  # алиас: в этом модуле `t` = переменная-тариф
from app.services import sub_service
from app.services.ledger_service import LedgerService
from app.services.security import SecretCipher

log = logging.getLogger(__name__)
router = Router(name="subscriptions")
_ledger = LedgerService()
_cipher = SecretCipher()

# Незавершённое оформление подписки: uid → {channel_id, tariff_id, currency,
# amount, price_usd, period_days, join_chat_id}.
_sub_buy: dict[int, dict] = {}

# Права, которые просим у бота при добавлении в канал/группу: приглашать и
# удалять (ограничивать) участников — нужно для пригласительных ссылок и для
# удаления участников привязанной группы по истечении подписки (фаза 6).
_ADMIN_RIGHTS = "restrict_members+invite_users"

# uid → True: пользователь на экране «Подключить» и ждёт пересыл/ID канала.
_pending_connect: set[int] = set()

# Черновик создаваемого тарифа: uid → {channel_id, period_days, currencies, accept_any, price_usd}.
_tariff_draft: dict[int, dict] = {}
_pending_tprice: set[int] = set()      # uid ждёт ввод цены тарифа (создание)
_pending_trename: dict[int, int] = {}  # uid → tariff_id (ждём новое название)
_pending_offer: dict[int, tuple[str, int]] = {}  # uid → (field, tariff_id): discount|count
_pending_linkgroup: dict[int, int] = {}  # uid → channel_id (ждём ID/пересыл группы)
_pending_tcur: set[int] = set()          # uid ждёт ввод тикера валюты (создание тарифа)


def _cancel_pending(uid: int) -> None:
    """Снять все «жду сообщение» состояния подписок (навигация/команда)."""
    _pending_connect.discard(uid)
    _pending_tprice.discard(uid)
    _pending_tcur.discard(uid)
    _pending_trename.pop(uid, None)
    _pending_offer.pop(uid, None)
    _pending_linkgroup.pop(uid, None)


pending_state.register_canceler(_cancel_pending)

# Пресет валют для тарифа (символы внутренние; показываем через display_ticker).
_TARIFF_COINS = ["USDT", "TON"]


async def _uid_base_ccy(uid: int) -> str:
    """Базовая валюта пользователя (UAH/USD/…) по telegram_id."""
    from app.db.models import User as _User
    from sqlalchemy import select as _sel
    async with SessionLocal() as db:
        u = (await db.execute(_sel(_User).where(_User.telegram_id == uid))).scalars().first()
        return (u.base_currency.value if u and u.base_currency else "USD")


async def _base_ctx(uid: int):
    """(base_ccy, base_per_usd) для конвертации сумм в базовую валюту юзера."""
    from app.bot.handlers.profile import _get_base_per_usd
    base_ccy = await _uid_base_ccy(uid)
    bpu = await _get_base_per_usd(base_ccy)
    return base_ccy, bpu


def _to_base_str(usd, base_ccy: str, bpu) -> str:
    """USD-значение → строка в базовой валюте, напр. '210 UAH' / '5 USD'."""
    from app.bot.handlers.profile import _convert_usd_to_base
    amt, ccy = _convert_usd_to_base(Decimal(str(usd or 0)), base_ccy, bpu)
    return f"{_fmt_usd(amt)} {ccy}"


def _base_to_usd(amount, bpu) -> Decimal:
    """Сумма в базовой валюте → USD (для хранения price_usd)."""
    a = Decimal(str(amount or 0))
    if bpu is None or bpu <= 0:
        return a
    return a / Decimal(str(bpu))


async def _offer_active(tariff_id: int) -> bool:
    async with SessionLocal() as db:
        offer = await sub_service.get_offer_for_tariff(db, tariff_id)
    return bool(offer and offer.is_active)


async def _bot_username(bot: Bot) -> str:
    return (await bot.me()).username or "SegmnBot"


def _kb(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _is_group(chat_type: str | None) -> bool:
    return (chat_type or "") in ("group", "supergroup")


def _kind(chat_type: str | None, case: str = "acc") -> str:
    """Слово 'канал'/'группа' в нужном падеже по типу чата (локализовано).
      nom/acc/prep — падежи (для en/uk вырождаются)."""
    if case not in ("nom", "acc", "prep"):
        case = "acc"
    which = "group" if _is_group(chat_type) else "channel"
    return L(f"sub_kind_{case}_{which}")


def _this_acc(chat_type: str | None) -> str:
    return L.SUB_THIS_GROUP if _is_group(chat_type) else L.SUB_THIS_CHANNEL


def _your_acc(chat_type: str | None) -> str:
    return L.SUB_YOUR_GROUP if _is_group(chat_type) else L.SUB_YOUR_CHANNEL


# ---------------------------------------------------------------------------
# Экраны
# ---------------------------------------------------------------------------

async def render_subs_main(*, bot: Bot, chat_id: int, uid: int, uname: str | None) -> None:
    _pending_connect.discard(uid)
    text = L.SUB_MAIN_BODY
    rows = [
        [InlineKeyboardButton(callback_data="subs:created", **with_icon(L.SUB_BTN_CREATED, "5346226456559133179"))],
        [InlineKeyboardButton(callback_data="subs:my", **with_icon(L.SUB_BTN_MY, "5345935163287182855"))],
        [InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data="menu:home")],
    ]
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


async def render_created(*, bot: Bot, chat_id: int, uid: int, uname: str | None) -> None:
    _pending_connect.discard(uid)
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        channels = await sub_service.list_channels(db, user.id)
    text = L.SUB_CREATED_BODY
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=L.SUB_BTN_CONNECT, callback_data="subs:connect")],
    ]
    for ch in channels:
        rows.append([InlineKeyboardButton(
            text=ch.title or str(ch.chat_id), callback_data=f"subs:ch:{ch.id}",
        )])
    rows.append([InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data="subs:open")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


async def render_connect(*, bot: Bot, chat_id: int, uid: int, uname: str | None) -> None:
    _pending_connect.add(uid)
    pending_state.mark(uid)
    bot_un = await _bot_username(bot)
    text = L.SUB_CONNECT_BODY.format(bot_un=bot_un)
    rows = [
        [InlineKeyboardButton(
            text=L.SUB_BTN_ADD_TO_CHANNEL,
            url=f"https://t.me/{bot_un}?startchannel&admin={_ADMIN_RIGHTS}",
        )],
        [InlineKeyboardButton(
            text=L.SUB_BTN_ADD_TO_GROUP,
            url=f"https://t.me/{bot_un}?startgroup&admin={_ADMIN_RIGHTS}",
        )],
        [InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data="subs:created")],
    ]
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


async def render_channel_detail(
    *, bot: Bot, chat_id: int, uid: int, uname: str | None, channel_id: int,
) -> None:
    _pending_connect.discard(uid)
    async with SessionLocal() as db:
        ch = await sub_service.get_channel(db, channel_id)
        if ch is None or not ch.is_active:
            await render_created(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        stats = await sub_service.channel_stats(db, channel_id)
    bot_un = await _bot_username(bot)
    invite = ch.invite_link
    if not invite:
        invite = await _try_invite_link(bot, ch.chat_id)
        if invite:
            async with SessionLocal() as db:
                c = await sub_service.get_channel(db, channel_id)
                if c is not None:
                    c.invite_link = invite
                    await db.commit()
    invite_disp = invite or L.SUB_INVITE_MISSING
    sub_link = f"t.me/{bot_un}?start=sub{ch.id}"
    base_ccy, bpu = await _base_ctx(uid)
    kind_word = _kind(ch.chat_type, "nom").capitalize()
    text = L.SUB_CH_DETAIL.format(
        kind=kind_word,
        title=html.escape(ch.title or ""),
        active=stats["active"],
        total=stats["total"],
        income=_to_base_str(stats["income_usd"], base_ccy, bpu),
        invite=html.escape(invite_disp),
        sub_link=sub_link,
    )
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=L.SUB_BTN_TARIFFS, callback_data=f"subs:tariffs:{ch.id}")],
    ]
    if ch.chat_type == "channel":
        state = L.SUB_STATE_ON if ch.linked_group_chat_id else L.SUB_STATE_OFF
        rows.append([InlineKeyboardButton(
            text=L.SUB_BTN_LINKED_GROUP.format(state=state),
            callback_data=f"subs:linkgroup:{ch.id}",
        )])
    rows.append([InlineKeyboardButton(
        text=L.SUB_BTN_DISCONNECT, callback_data=f"subs:disconnect:{ch.id}",
    )])
    rows.append([InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data="subs:created")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


async def render_disconnect_confirm(
    *, bot: Bot, chat_id: int, uid: int, channel_id: int,
) -> None:
    async with SessionLocal() as db:
        ch = await sub_service.get_channel(db, channel_id)
    ctype = ch.chat_type if ch else None
    text = L.SUB_DISCONNECT_CONFIRM.format(kind=_kind(ctype, "acc"), this=_this_acc(ctype))
    rows = [[
        InlineKeyboardButton(text=L.SUB_BTN_YES_DISCONNECT, callback_data=f"subs:disc_yes:{channel_id}"),
        InlineKeyboardButton(text=L.SUB_BTN_NO, callback_data=f"subs:ch:{channel_id}"),
    ]]
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


async def render_my_subs(*, bot: Bot, chat_id: int, uid: int, uname: str | None) -> None:
    _pending_connect.discard(uid)
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        subs = await sub_service.list_my_subscriptions(db, user.id)
        titles = {}
        for s in subs:
            ch = await sub_service.get_channel(db, s.channel_id)
            titles[s.id] = ch.title if ch else "—"
    text = L.SUB_MY_BODY
    rows: list[list[InlineKeyboardButton]] = []
    for s in subs:
        dot = "🟢" if (s.status == "active" and s.auto_renew) else "🟡"
        rows.append([InlineKeyboardButton(
            text=f"{dot} {titles.get(s.id, '')}", callback_data=f"subs:sub:{s.id}",
        )])
    rows.append([InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data="subs:open")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


# ---------------------------------------------------------------------------
# Тарифы (Phase 3)
# ---------------------------------------------------------------------------

def _fmt_usd(value) -> str:
    v = Decimal(str(value or 0))
    s = f"{v:.2f}".rstrip("0").rstrip(".")
    return s or "0"


async def render_tariffs(*, bot, chat_id, uid, uname, channel_id: int) -> None:
    _pending_connect.discard(uid)
    async with SessionLocal() as db:
        ch = await sub_service.get_channel(db, channel_id)
        if ch is None or not ch.is_active:
            await render_created(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        tariffs = await sub_service.list_tariffs(db, channel_id)
    text = L.SUB_TARIFFS_BODY.format(title=html.escape(ch.title or ""))
    base_ccy, bpu = await _base_ctx(uid)
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=L.SUB_BTN_NEW_TARIFF, callback_data=f"subs:tnew:{channel_id}")],
    ]
    for t in tariffs:
        name = sub_service.tariff_display_name(t, tariffs)
        label = f"{name} · {sub_service.period_short(t.period_days)} · {_to_base_str(t.price_usd, base_ccy, bpu)}"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"subs:t:{t.id}")])
    rows.append([InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data=f"subs:ch:{channel_id}")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


def _draft(uid: int) -> dict:
    return _tariff_draft.setdefault(uid, {
        "channel_id": 0, "period_days": 30, "currencies": ["TON"],
        "accept_any": False, "price_usd": Decimal("5"),
    })


async def _channel_title(channel_id: int) -> str:
    async with SessionLocal() as db:
        ch = await sub_service.get_channel(db, channel_id)
    return ch.title if ch else ""


async def render_tariff_new(*, bot, chat_id, uid, uname) -> None:
    _pending_tprice.discard(uid)
    _pending_tcur.discard(uid)
    d = _draft(uid)
    title = await _channel_title(d["channel_id"])
    base_ccy, bpu = await _base_ctx(uid)
    cur_label = L.SUB_ANY if d["accept_any"] else ", ".join(
        display_ticker(s) for s in d["currencies"]
    ) or L.SUB_ANY
    text = L.SUB_NEW_TARIFF_H + L.SUB_NEW_TARIFF_SETUP.format(title=html.escape(title))
    rows = [
        [InlineKeyboardButton(
            text=L.SUB_BTN_FREQ.format(freq=sub_service.period_freq(d["period_days"])),
            callback_data="subs:tfreq",
        )],
        [InlineKeyboardButton(text=L.SUB_BTN_PAYMENT.format(cur=cur_label), callback_data="subs:tcur")],
        [InlineKeyboardButton(text=L.SUB_BTN_PRICE.format(price=_to_base_str(d["price_usd"], base_ccy, bpu)), callback_data="subs:tprice")],
        [InlineKeyboardButton(text=L.SUB_BTN_CREATE, callback_data="subs:tcreate")],
        [InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data=f"subs:tariffs:{d['channel_id']}")],
    ]
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


async def render_tariff_freq(*, bot, chat_id, uid) -> None:
    d = _draft(uid)
    text = L.SUB_NEW_TARIFF_H + L.SUB_NEW_TARIFF_FREQ
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for days in sub_service.PERIODS_DAYS:
        long = sub_service.period_long(days)
        label = f"• {long} •" if days == d["period_days"] else long
        row.append(InlineKeyboardButton(text=label, callback_data=f"subs:tfreqset:{days}"))
        if len(row) == 3:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data="subs:tnew")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


async def render_tariff_currency(*, bot, chat_id, uid) -> None:
    d = _draft(uid)
    accept_any = d["accept_any"]
    sel = list(d["currencies"])
    # Пресеты + добавленные кастомные валюты (NOT, жетоны…).
    display = list(dict.fromkeys(_TARIFF_COINS + [s for s in sel if s not in _TARIFF_COINS]))
    text = L.SUB_NEW_TARIFF_H + L.SUB_NEW_TARIFF_CUR
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(display), 2):
        row = []
        for sym in display[i:i + 2]:
            is_sel = (not accept_any) and (sym in sel)
            row.append(InlineKeyboardButton(
                text=display_ticker(sym), callback_data=f"subs:tcurtog:{sym}",
                style="success" if is_sel else None,
            ))
        rows.append(row)
    rows.append([
        InlineKeyboardButton(text=L.SUB_BTN_ADD, callback_data="subs:tcuradd"),
        InlineKeyboardButton(
            text=L.SUB_ANY, callback_data="subs:tcurany",
            style="success" if accept_any else None,
        ),
    ])
    rows.append([InlineKeyboardButton(text=L.SUB_BTN_SAVE, callback_data="subs:tcursave")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


async def render_tariff_currency_add(*, bot, chat_id, uid) -> None:
    _pending_tcur.add(uid)
    pending_state.mark(uid)
    text = L.SUB_NEW_TARIFF_H + L.SUB_NEW_TARIFF_CURADD
    rows = [[InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data="subs:tcur")]]
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


async def render_tariff_price_prompt(*, bot, chat_id, uid) -> None:
    _pending_tprice.add(uid)
    pending_state.mark(uid)
    d = _draft(uid)
    base_ccy, bpu = await _base_ctx(uid)
    text = L.SUB_NEW_TARIFF_H + L.SUB_NEW_TARIFF_PRICE.format(
        ccy=base_ccy,
        period=sub_service.period_long(d["period_days"]),
        price=_to_base_str(d["price_usd"], base_ccy, bpu),
    )
    rows = [[InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data="subs:tnew")]]
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


def _status_block(status: str) -> str:
    return {
        "active": L.SUB_STATUS_ACTIVE,
        "hidden": L.SUB_STATUS_HIDDEN,
        "blocked": L.SUB_STATUS_BLOCKED,
    }.get(status, L.SUB_STATUS_ACTIVE)


async def render_tariff_detail(*, bot, chat_id, uid, uname, tariff_id: int) -> None:
    _pending_trename.pop(uid, None)
    _pending_offer.pop(uid, None)
    _pending_tcur.discard(uid)
    _pending_tprice.discard(uid)
    async with SessionLocal() as db:
        t = await sub_service.get_tariff(db, tariff_id)
        if t is None:
            await render_created(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        ch = await sub_service.get_channel(db, t.channel_id)
        tariffs = await sub_service.list_tariffs(db, t.channel_id)
        count = await sub_service.tariff_subscriber_count(db, tariff_id)
    name = sub_service.tariff_display_name(t, tariffs)
    text = L.SUB_TARIFF_DETAIL.format(
        name=html.escape(name),
        channel=html.escape(ch.title if ch else ""),
        count=count,
        status=_status_block(t.status),
    )
    rows: list[list[InlineKeyboardButton]] = []
    if t.status == "active":
        rows += [
            [InlineKeyboardButton(text=L.SUB_BTN_OFFER, callback_data=f"subs:toffer:{t.id}")],
            [InlineKeyboardButton(text=L.SUB_BTN_REF, callback_data=f"subs:tref:{t.id}")],
            [InlineKeyboardButton(text=L.SUB_BTN_RENAME, callback_data=f"subs:trename:{t.id}")],
            [InlineKeyboardButton(text=L.SUB_BTN_HIDE, callback_data=f"subs:thide:{t.id}")],
            [InlineKeyboardButton(text=L.SUB_BTN_DELETE, callback_data=f"subs:tdel:{t.id}")],
        ]
    elif t.status == "hidden":
        rows += [
            [InlineKeyboardButton(text=L.SUB_BTN_SHOW, callback_data=f"subs:tshow:{t.id}")],
            [InlineKeyboardButton(text=L.SUB_BTN_BLOCK, callback_data=f"subs:tblock:{t.id}")],
            [InlineKeyboardButton(text=L.SUB_BTN_DELETE, callback_data=f"subs:tdel:{t.id}")],
        ]
    else:  # blocked
        rows += [
            [InlineKeyboardButton(text=L.SUB_BTN_UNBLOCK, callback_data=f"subs:tunblock:{t.id}")],
            [InlineKeyboardButton(text=L.SUB_BTN_DELETE, callback_data=f"subs:tdel:{t.id}")],
        ]
    rows.append([InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data=f"subs:tariffs:{t.channel_id}")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


async def render_tariff_rename_prompt(*, bot, chat_id, uid, tariff_id: int) -> None:
    async with SessionLocal() as db:
        t = await sub_service.get_tariff(db, tariff_id)
        if t is None:
            return
        tariffs = await sub_service.list_tariffs(db, t.channel_id)
        cur_name = sub_service.tariff_display_name(t, tariffs)
        is_custom = t.name is not None
    _pending_trename[uid] = tariff_id
    pending_state.mark(uid)
    text = L.SUB_RENAME_BODY.format(cur_name=html.escape(cur_name))
    rows: list[list[InlineKeyboardButton]] = []
    if is_custom:
        rows.append([InlineKeyboardButton(text=L.SUB_BTN_CLEAR_NAME, callback_data=f"subs:tnameclr:{tariff_id}")])
    rows.append([InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data=f"subs:t:{tariff_id}")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


async def render_tariff_delete_confirm(*, bot, chat_id, uid, tariff_id: int) -> None:
    async with SessionLocal() as db:
        t = await sub_service.get_tariff(db, tariff_id)
        if t is None:
            return
        tariffs = await sub_service.list_tariffs(db, t.channel_id)
        name = sub_service.tariff_display_name(t, tariffs)
    text = L.SUB_TARIFF_DEL_CONFIRM.format(name=html.escape(name))
    rows = [[
        InlineKeyboardButton(text=L.SUB_BTN_YES_DELETE, callback_data=f"subs:tdelyes:{tariff_id}"),
        InlineKeyboardButton(text=L.SUB_BTN_NO, callback_data=f"subs:t:{tariff_id}"),
    ]]
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


# ---------------------------------------------------------------------------
# Реферальное привлечение + спецпредложения (Phase 5)
# ---------------------------------------------------------------------------

_REF_PCTS = [0, 5, 10, 15, 20, 30, 40, 50]


async def render_tariff_referral(*, bot, chat_id, uid, tariff_id: int) -> None:
    async with SessionLocal() as db:
        t = await sub_service.get_tariff(db, tariff_id)
        if t is None:
            return
        cur = t.referral_pct
    text = L.SUB_REFERRAL_BODY
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for p in _REF_PCTS:
        row.append(InlineKeyboardButton(
            text=f"{p}%", callback_data=f"subs:trefset:{tariff_id}:{p}",
            style="success" if p == cur else None,
        ))
        if len(row) == 4:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data=f"subs:t:{tariff_id}")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


_OFFER_DISC = [5, 10, 15, 25, 33, 50, 75, 90]
_OFFER_DUR = [1, 3, 7, 14, 30, 60, 90, 180, 365]
_OFFER_COUNT = [10, 25, 50, 100, 250, 500]


def _offer_count_label(n: int | None) -> str:
    return L.SUB_UNLIMITED if n is None else str(n)


def _offer_dur_label(offer) -> str:
    if offer.expires_at is None:
        return L.SUB_PERPETUAL
    from datetime import datetime as _dt
    left = (offer.expires_at - _dt.utcnow()).days
    return L.SUB_DAYS_LEFT.format(days=max(left, 0))


async def render_offer(*, bot, chat_id, uid, tariff_id: int) -> None:
    _pending_offer.pop(uid, None)  # покидаем экраны ввода скидки/количества
    async with SessionLocal() as db:
        t = await sub_service.get_tariff(db, tariff_id)
        if t is None:
            return
        offer = await sub_service.get_or_create_offer(db, tariff_id)
        live = sub_service.offer_is_live(offer)
        disc, dur_lbl, cnt = offer.discount_pct, _offer_dur_label(offer), offer.max_subscribers
        new_only, old_only, is_active = offer.new_only, offer.old_only, offer.is_active
    text = L.SUB_OFFER_BODY
    if is_active:
        text += (L.SUB_OFFER_LIVE if live else L.SUB_OFFER_STALE)
    yn = (L.SUB_YES, L.SUB_NO)
    rows = [
        [InlineKeyboardButton(text=L.SUB_OFFER_DISCOUNT.format(disc=disc), callback_data=f"subs:odisc:{tariff_id}")],
        [InlineKeyboardButton(text=L.SUB_OFFER_DURATION.format(dur=dur_lbl), callback_data=f"subs:odur:{tariff_id}")],
        [InlineKeyboardButton(text=L.SUB_OFFER_COUNT.format(cnt=_offer_count_label(cnt)), callback_data=f"subs:ocount:{tariff_id}")],
        [InlineKeyboardButton(text=L.SUB_OFFER_NEW_ONLY.format(v=yn[0] if new_only else yn[1]), callback_data=f"subs:onew:{tariff_id}")],
        [InlineKeyboardButton(text=L.SUB_OFFER_OLD_ONLY.format(v=yn[0] if old_only else yn[1]), callback_data=f"subs:oold:{tariff_id}")],
        [InlineKeyboardButton(
            text=L.SUB_BTN_OFFER_OFF if is_active else L.SUB_BTN_OFFER_ON,
            callback_data=f"subs:otoggle:{tariff_id}",
        )],
        [InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data=f"subs:t:{tariff_id}")],
    ]
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


async def render_offer_discount(*, bot, chat_id, uid, tariff_id: int) -> None:
    _pending_offer[uid] = ("discount", tariff_id)
    pending_state.mark(uid)
    async with SessionLocal() as db:
        t = await sub_service.get_tariff(db, tariff_id)
    base_ccy, bpu = await _base_ctx(uid)
    price = _to_base_str(t.price_usd, base_ccy, bpu) if t else "0"
    per = sub_service.period_long(t.period_days) if t else ""
    text = L.SUB_ODISC_BODY.format(price=price, per=per)
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for p in _OFFER_DISC:
        row.append(InlineKeyboardButton(text=f"{p}%", callback_data=f"subs:odiscset:{tariff_id}:{p}"))
        if len(row) == 4:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data=f"subs:toffer:{tariff_id}")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


async def render_offer_duration(*, bot, chat_id, uid, tariff_id: int) -> None:
    _pending_offer.pop(uid, None)
    text = L.SUB_ODUR_BODY
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for d in _OFFER_DUR:
        row.append(InlineKeyboardButton(text=L.SUB_DAYS_SHORT.format(d=d), callback_data=f"subs:odurset:{tariff_id}:{d}"))
        if len(row) == 3:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data=f"subs:toffer:{tariff_id}")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


async def render_offer_count(*, bot, chat_id, uid, tariff_id: int) -> None:
    _pending_offer[uid] = ("count", tariff_id)
    pending_state.mark(uid)
    text = L.SUB_OCOUNT_BODY
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for n in _OFFER_COUNT:
        row.append(InlineKeyboardButton(text=str(n), callback_data=f"subs:ocountset:{tariff_id}:{n}"))
        if len(row) == 3:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text=L.SUB_UNLIMITED, callback_data=f"subs:ocountset:{tariff_id}:0")])
    rows.append([InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data=f"subs:toffer:{tariff_id}")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


# ---------------------------------------------------------------------------
# Привязанная группа (Phase 6)
# ---------------------------------------------------------------------------

async def render_linked_group(*, bot, chat_id, uid, channel_id: int, prompt: bool = False) -> None:
    async with SessionLocal() as db:
        ch = await sub_service.get_channel(db, channel_id)
    if ch is None:
        return
    bot_un = await _bot_username(bot)
    linked = ch.linked_group_chat_id
    text = L.SUB_LINKED_BODY.format(title=html.escape(ch.title or ""))
    rows: list[list[InlineKeyboardButton]] = []
    if not linked:
        _pending_linkgroup[uid] = channel_id
        pending_state.mark(uid)
        text += L.SUB_LINKED_HOWTO.format(bot_un=bot_un)
        rows.append([InlineKeyboardButton(
            text=L.SUB_BTN_ADD_TO_GROUP,
            url=f"https://t.me/{bot_un}?startgroup&admin={_ADMIN_RIGHTS}",
        )])
    else:
        _pending_linkgroup.pop(uid, None)
        title = str(linked)
        try:
            lg = await bot.get_chat(linked)
            title = lg.title or title
        except Exception:
            pass
        text += L.SUB_LINKED_CURRENT.format(title=html.escape(title))
        rows.append([InlineKeyboardButton(text=L.SUB_BTN_UNLINK, callback_data=f"subs:lgunlink:{channel_id}")])
    rows.append([InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data=f"subs:ch:{channel_id}")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


# ---------------------------------------------------------------------------
# Оформление подписки (Phase 4)
# ---------------------------------------------------------------------------

def _fmt_coin(v) -> str:
    v = Decimal(str(v or 0))
    if v == 0:
        return "0"
    q = v.quantize(Decimal("0.0001")) if v >= 1 else v.quantize(Decimal("0.00000001"))
    return format(q.normalize(), "f")


def _period_per(days: int) -> str:
    key = f"sub_per_{days}"
    val = L(key)
    if val != key:
        return val
    return L.SUB_PER_FALLBACK.format(period=sub_service.period_long(days))


def _channel_link(ch) -> str:
    return ch.invite_link or (f"https://t.me/{ch.username}" if ch.username else "")


async def render_sub_pick_tariff(
    *, bot, chat_id, uid, uname, channel_id: int, join_chat_id: int | None = None,
) -> None:
    async with SessionLocal() as db:
        ch = await sub_service.get_channel(db, channel_id)
        if ch is None or not ch.is_active:
            await bot.send_message(chat_id, L.SUB_UNAVAILABLE)
            return
        tariffs = [t for t in await sub_service.list_tariffs(db, channel_id) if t.status == "active"]
    _sub_buy[uid] = {"channel_id": channel_id, "join_chat_id": join_chat_id}
    text = L.SUB_BUY_PICK.format(kind=_kind(ch.chat_type, "acc"), title=html.escape(ch.title or ""))
    rows: list[list[InlineKeyboardButton]] = []
    if not tariffs:
        text += L.SUB_BUY_NO_TARIFFS
    all_tariffs = tariffs
    base_ccy, bpu = await _base_ctx(uid)
    for t in tariffs:
        name = sub_service.tariff_display_name(t, all_tariffs)
        label = f"{name} · {sub_service.period_short(t.period_days)} · {_to_base_str(t.price_usd, base_ccy, bpu)}"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"subs:buy:{t.id}")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


async def render_sub_wallets(*, bot, chat_id, uid, uname) -> None:
    """Выбор кошелька для оплаты подписки (как в чеках/счетах)."""
    from app.bot.handlers.profile import _fetch_wallet_coins, _ton_display_label
    st = _sub_buy.get(uid) or {}
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        accs = await _ledger.get_active_accounts_by_type(db, user.id, AccountType.TON_WALLET)
    if not accs:
        await bot.send_message(chat_id, L.SUB_NO_WALLET_PAY)
        return
    base_ccy, bpu = await _base_ctx(uid)
    rows: list[list[InlineKeyboardButton]] = []
    for acc in accs:
        try:
            coins, _ = await _fetch_wallet_coins(acc)
            total = sum((c.get("usd_value") or Decimal("0")) for c in coins)
        except Exception:
            total = Decimal("0")
        label = f"{_ton_display_label(acc)} (~{_to_base_str(total, base_ccy, bpu)})"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"subs:buywallet:{acc.id}")])
    rows.append([InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data=f"subs:buyback:{st.get('channel_id', 0)}")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=L.SUB_BUY_PICK_WALLET,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


async def handle_sub_deeplink(*, bot, message, channel_id: int) -> None:
    """Точка входа из /start sub<channel_id>."""
    if not message.from_user:
        return
    await render_sub_pick_tariff(
        bot=bot, chat_id=message.chat.id, uid=message.from_user.id,
        uname=message.from_user.username, channel_id=channel_id,
    )


_STABLE_PREF = {"USDT": 0, "USDC": 1}


async def _compute_payment(uid: int, uname: str | None, tariff_id: int) -> str | None:
    """Готовит платёж в _sub_buy[uid]. Возвращает None при успехе или текст ошибки."""
    from app.bot.handlers.profile import _fetch_wallet_coins
    from app.db.models import Account as _Acc
    from sqlalchemy import select as _sel
    st = _sub_buy.setdefault(uid, {})
    wallet_id = st.get("wallet_id")
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        tariff = await sub_service.get_tariff(db, tariff_id)
        if tariff is None or tariff.status == "blocked":
            return L.SUB_TARIFF_UNAVAILABLE
        ch = await sub_service.get_channel(db, tariff.channel_id)
        # Кошелёк: выбранный юзером, иначе основной.
        if wallet_id:
            wallet = (await db.execute(_sel(_Acc).where(_Acc.id == wallet_id))).scalars().first()
        else:
            wallet = await sub_service.primary_wallet(db, user.id)
        # Цена с учётом активного спецпредложения (и его new/old-таргетинга).
        price, offer = await sub_service.effective_price(db, tariff, user.id)
        offer_id = offer.id if offer else None
        referral_pct = tariff.referral_pct
        wallet_topic = getattr(wallet, "topic_id", None) if wallet else None
    if ch is None or not ch.is_active:
        return L.SUB_CHANNEL_UNAVAILABLE
    if wallet is None or not wallet.encrypted_secret:
        return L.SUB_NO_WALLET
    st["topic_id"] = wallet_topic
    try:
        coins, _ = await _fetch_wallet_coins(wallet)
    except Exception:
        coins = []
    accepted = sub_service.tariff_accepted_symbols(tariff)
    viable = []
    for c in coins:
        sym = (c.get("symbol") or "").upper()
        unit = c.get("unit_usd")
        bal = c.get("amount") or Decimal("0")
        if not unit or unit <= 0:
            continue
        if accepted is not None and sym not in accepted:
            continue
        if bal * unit >= price:
            viable.append((c, sym, unit, bal))
    if not viable:
        _bc, _bpu = await _base_ctx(uid)
        return L.SUB_NO_FUNDS.format(price=_to_base_str(price, _bc, _bpu))
    viable.sort(key=lambda x: _STABLE_PREF.get(x[1], 9))
    c, sym, unit, _bal = viable[0]
    amount = (price / unit) if unit > 0 else Decimal("0")
    st = _sub_buy.setdefault(uid, {})
    st.update({
        "channel_id": tariff.channel_id, "tariff_id": tariff_id,
        "currency": sym, "amount": amount, "price_usd": price,
        "period_days": tariff.period_days, "unit_usd": unit,
        "wallet_id": wallet.id, "offer_id": offer_id, "referral_pct": referral_pct,
        "master": c.get("master_address") or None, "decimals": c.get("decimals"),
    })
    return None


async def render_sub_confirm(*, bot, chat_id, uid, uname) -> None:
    st = _sub_buy.get(uid) or {}
    async with SessionLocal() as db:
        ch = await sub_service.get_channel(db, st.get("channel_id", 0))
    title = ch.title if ch else ""
    amount = st.get("amount", Decimal("0"))
    usd = st.get("price_usd", Decimal("0"))
    sym = display_ticker(st.get("currency", ""))
    per = _period_per(st.get("period_days", 30))
    kind = _kind(ch.chat_type if ch else None, "nom").capitalize()
    base_ccy, bpu = await _base_ctx(uid)
    text = L.SUB_CONFIRM_BODY.format(
        kind=kind,
        title=html.escape(title),
        coin=_fmt_coin(amount),
        sym=sym,
        base=_to_base_str(usd, base_ccy, bpu),
        per=per,
    )
    rows = [
        [InlineKeyboardButton(text=L.SUB_BTN_BUY_OK, callback_data=f"subs:buyok:{st.get('tariff_id', 0)}")],
        [InlineKeyboardButton(text=L.SUB_BTN_CHANGE_TARIFF, callback_data=f"subs:buyback:{st.get('channel_id', 0)}")],
    ]
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
        message_thread_id=st.get("topic_id"),
    )


async def execute_subscription(*, bot, chat_id, uid, uname) -> None:
    st = _sub_buy.get(uid) or {}
    sym = st.get("currency"); amount = st.get("amount")
    if not sym or not amount:
        await bot.send_message(chat_id, L.SUB_SESSION_EXPIRED)
        return
    usd = Decimal(str(st.get("price_usd") or 0))
    referral_pct = int(st.get("referral_pct") or 0)
    from app.db.models import Account as _Acc, User as _User
    from sqlalchemy import select as _sel
    async with SessionLocal() as db:
        payer = await _ledger.ensure_user(db, uid, uname)
        payer_id, payer_username = payer.id, payer.username
        referred_by = payer.referred_by_user_id
        payer_acc = (await db.execute(_sel(_Acc).where(_Acc.id == st.get("wallet_id")))).scalars().first()
        payer_seed = payer_acc.encrypted_secret if payer_acc else None
        payer_addr = payer_acc.external_ref if payer_acc else None
        tariff = await sub_service.get_tariff(db, st.get("tariff_id", 0))
        tariff_period = tariff.period_days if tariff else 30
        ch = await sub_service.get_channel(db, st.get("channel_id", 0))
        owner_user_id = ch.owner_user_id if ch else None
        ch_title = ch.title if ch else ""
        ch_type = ch.chat_type if ch else None
        ch_link = _channel_link(ch) if ch else ""
        owner_acc = await sub_service.primary_wallet(db, owner_user_id) if owner_user_id else None
        owner_addr = owner_acc.external_ref if owner_acc else None
    if not payer_seed or not payer_addr or tariff is None or ch is None:
        await bot.send_message(chat_id, L.SUB_FAIL_NO_DATA)
        return
    if owner_addr is None:
        await bot.send_message(chat_id, L.SUB_OWNER_NO_WALLET)
        return

    # Комиссия платформы (3%) + реф-привлечение (% рефоводу) — обе ноги в
    # одной fee-ноге на FEE_WALLET; реф-доля кредитуется рефоводу как pending USD.
    apply_ref = bool(referred_by and referral_pct > 0)
    platform_fee = amount * sub_service.SUB_FEE_PCT
    referral_amount = (amount * Decimal(referral_pct) / Decimal(100)) if apply_ref else Decimal("0")
    referral_usd = (usd * Decimal(referral_pct) / Decimal(100)) if apply_ref else Decimal("0")
    total_fee = platform_fee + referral_amount

    topic_id = st.get("topic_id")
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=L.SUB_SENDING.format(coin=_fmt_coin(amount), sym=display_ticker(sym)),
        reply_markup=None, parse_mode="HTML", message_thread_id=topic_id,
    )
    from app.services import send_service
    try:
        seed = _cipher.decrypt(payer_seed)
        await send_service.execute_transfer(
            seed_phrase=seed, from_address=payer_addr,
            to_address=owner_addr, symbol=sym, amount=amount,
            memo="sub-pay",
            fee_amount=total_fee if total_fee > 0 else None,
            fee_symbol=sym if total_fee > 0 else None,
            jetton_master=st.get("master") if sym != "TON" else None,
            jetton_decimals=st.get("decimals") if sym != "TON" else None,
        )
    except Exception as e:
        log.exception("subscription pay failed: %r", e)
        await bot.send_message(chat_id, L.SUB_PAY_ERROR.format(e=repr(e))[:300])
        return

    async with SessionLocal() as db:
        sub = await sub_service.create_subscription(
            db, subscriber_user_id=payer_id, channel_id=ch.id, tariff_id=tariff.id,
            price_usd=usd, currency=sym, amount=amount, period_days=tariff_period,
        )
        sub_id = sub.id
        # Учёт дохода: комиссия подписки (3% платформы), в USD.
        try:
            from app.services import fee_ledger_service
            await fee_ledger_service.income(
                "subscription", usd * sub_service.SUB_FEE_PCT, note=sym,
            )
        except Exception:
            pass
        # Кредитуем рефовода и инкрементим счётчик спецпредложения.
        if apply_ref and referral_usd > 0 and referred_by:
            referrer = (await db.execute(_sel(_User).where(_User.id == referred_by))).scalars().first()
            if referrer is not None:
                referrer.referral_pending_usd = (referrer.referral_pending_usd or Decimal("0")) + referral_usd
                await db.commit()
                from app.services import referral_service as _refsvc
                await _refsvc.notify_referrer_reward(
                    db, bot, referrer, referral_usd, source="sub_fee",
                )
        offer_id = st.get("offer_id")
        if offer_id:
            offer = await sub_service.get_offer_for_tariff(db, tariff.id)
            if offer is not None and offer.id == offer_id:
                await sub_service.update_offer(db, offer.id, used_count=offer.used_count + 1)

    # Аппрув заявки на вступление (если пришёл через join-request).
    join_chat_id = st.get("join_chat_id")
    if join_chat_id:
        try:
            await bot.approve_chat_join_request(join_chat_id, uid)
        except Exception as exc:
            log.info("subs: approve join failed %r", exc)

    # Уведомление владельцу.
    net = amount - total_fee
    net_usd = usd - (usd * sub_service.SUB_FEE_PCT if platform_fee > 0 else Decimal("0")) - referral_usd
    try:
        async with SessionLocal() as db:
            owner = (await db.execute(_sel(_User).where(_User.id == owner_user_id))).scalars().first()
            owner_tid = owner.telegram_id if owner else None
            owner_lang = (getattr(owner, "language", None) or "ru") if owner else "ru"
            _send_ok, _silent = (True, False)
            if owner:
                from app.services import notification_service as _notif
                _send_ok, _silent = await _notif.resolve(db, owner.id, "subs_created_new")
        if owner_tid and _send_ok:
            from app.localization import get_current_lang, set_current_lang
            sub_name = html.escape(uname or payer_username or f"id{uid}")
            link_part = (f" (<a href=\"{ch_link}\">{html.escape(ch_title)}</a>)"
                         if ch_link else f" {html.escape(ch_title)}")
            obc, obpu = await _base_ctx(owner_tid)
            _prev = get_current_lang()
            set_current_lang(owner_lang)  # сообщение в языке владельца канала
            try:
                owner_text = L.SUB_OWNER_NOTIFY.format(
                    sub=sub_name, your=_your_acc(ch_type), link=link_part,
                    coin=_fmt_coin(amount), sym=display_ticker(sym),
                    base=_to_base_str(usd, obc, obpu), per=_period_per(tariff_period),
                    net=_fmt_coin(net), net_base=_to_base_str(net_usd, obc, obpu),
                )
            finally:
                set_current_lang(_prev)
            await bot.send_message(
                owner_tid, owner_text,
                parse_mode="HTML",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                disable_notification=_silent,
            )
    except Exception as exc:
        log.info("subs: owner notify failed %r", exc)

    _sub_buy.pop(uid, None)
    await render_sub_success(
        bot=bot, chat_id=chat_id, uid=uid, channel_id=ch.id, sub_id=sub_id,
        topic_id=topic_id,
    )


async def render_sub_success(*, bot, chat_id, uid, channel_id: int, sub_id: int, topic_id: int | None = None) -> None:
    async with SessionLocal() as db:
        ch = await sub_service.get_channel(db, channel_id)
    title = ch.title if ch else ""
    link = _channel_link(ch) if ch else ""
    kind = _kind(ch.chat_type if ch else None, "acc")
    text = L.SUB_SUCCESS.format(kind=kind, title=html.escape(title))
    rows: list[list[InlineKeyboardButton]] = []
    if link:
        rows.append([InlineKeyboardButton(text=L.SUB_BTN_GOTO.format(kind=kind), url=link)])
    rows.append([InlineKeyboardButton(text=L.SUB_BTN_MANAGE, callback_data=f"subs:sub:{sub_id}")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
        message_thread_id=topic_id,
    )


async def render_my_sub_detail(*, bot, chat_id, uid, uname, sub_id: int) -> None:
    async with SessionLocal() as db:
        sub = await sub_service.get_subscription(db, sub_id)
        if sub is None:
            await render_my_subs(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        ch = await sub_service.get_channel(db, sub.channel_id)
        tariff = await sub_service.get_tariff(db, sub.tariff_id)
    title = ch.title if ch else ""
    link = _channel_link(ch) if ch else ""
    sym = display_ticker(sub.currency or "")
    per = _period_per(tariff.period_days if tariff else 30)
    kind = _kind(ch.chat_type if ch else None, "nom").capitalize()
    base_ccy, bpu = await _base_ctx(uid)
    next_date = sub.next_payment_at.strftime("%d.%m.%Y") if sub.next_payment_at else "—"
    text = L.SUB_DETAIL_BODY.format(
        kind=kind, title=html.escape(title),
        coin=_fmt_coin(sub.amount or 0), sym=sym,
        base=_to_base_str(sub.price_usd, base_ccy, bpu), per=per,
    )
    rows: list[list[InlineKeyboardButton]] = []
    if link:
        rows.append([InlineKeyboardButton(
            text=L.SUB_BTN_GOTO.format(kind=_kind(ch.chat_type if ch else None, "acc")), url=link)])
    if sub.auto_renew and sub.status == "active":
        text += L.SUB_DETAIL_NEXT.format(date=next_date)
        rows.append([InlineKeyboardButton(text=L.SUB_BTN_AUTORENEW_ON, callback_data=f"subs:subauto:{sub.id}")])
        rows.append([InlineKeyboardButton(text=L.SUB_BTN_CANCEL, callback_data=f"subs:subcancel:{sub.id}")])
    else:
        text += L.SUB_DETAIL_NEXT_OFF.format(date=next_date)
        rows.append([InlineKeyboardButton(text=L.SUB_BTN_RESUME, callback_data=f"subs:subrenew:{sub.id}")])
    rows.append([InlineKeyboardButton(text=L.SUB_BTN_BACK, callback_data="subs:my")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=_kb(rows), parse_mode="HTML", disable_web_preview=True,
    )


# ---------------------------------------------------------------------------
# Callback-роутер
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("subs:"))
async def subs_callback(callback: CallbackQuery) -> None:
    if not callback.data or not callback.from_user or not callback.message:
        return
    uid = callback.from_user.id
    uname = callback.from_user.username
    chat_id = callback.message.chat.id
    bot = callback.bot
    parts = callback.data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""
    arg2 = parts[3] if len(parts) > 3 else ""

    async def _ack(text: str | None = None, alert: bool = False) -> None:
        try:
            await callback.answer(text=text, show_alert=alert)
        except TelegramBadRequest:
            pass

    if action == "open":
        await _ack()
        await render_subs_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
    elif action == "created":
        await _ack()
        await render_created(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
    elif action == "connect":
        await _ack()
        await render_connect(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
    elif action == "my":
        await _ack()
        await render_my_subs(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
    elif action == "ch":
        await _ack()
        await render_channel_detail(
            bot=bot, chat_id=chat_id, uid=uid, uname=uname,
            channel_id=int(arg or 0),
        )
    elif action == "disconnect":
        await _ack()
        await render_disconnect_confirm(
            bot=bot, chat_id=chat_id, uid=uid, channel_id=int(arg or 0),
        )
    elif action == "disc_yes":
        async with SessionLocal() as db:
            await sub_service.disconnect_channel(db, int(arg or 0))
        await _ack(L.SUB_TOAST_DISCONNECTED)
        await render_created(bot=bot, chat_id=chat_id, uid=uid, uname=uname)

    # --- Тарифы (Phase 3) ---
    elif action == "tariffs":
        await _ack()
        await render_tariffs(bot=bot, chat_id=chat_id, uid=uid, uname=uname, channel_id=int(arg or 0))
    elif action == "tnew":
        _tariff_draft[uid] = {
            "channel_id": int(arg or 0), "period_days": 30,
            "currencies": ["TON"], "accept_any": False, "price_usd": Decimal("5"),
        }
        await _ack()
        await render_tariff_new(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
    elif action == "tfreq":
        await _ack()
        await render_tariff_freq(bot=bot, chat_id=chat_id, uid=uid)
    elif action == "tfreqset":
        _draft(uid)["period_days"] = int(arg or 30)
        await _ack()
        await render_tariff_new(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
    elif action == "tcur":
        await _ack()
        await render_tariff_currency(bot=bot, chat_id=chat_id, uid=uid)
    elif action == "tcurtog":
        d = _draft(uid)
        d["accept_any"] = False
        cur = d["currencies"]
        if arg in cur:
            cur.remove(arg)
        else:
            cur.append(arg)
        await _ack()
        await render_tariff_currency(bot=bot, chat_id=chat_id, uid=uid)
    elif action == "tcurany":
        d = _draft(uid)
        d["accept_any"] = not d["accept_any"]
        await _ack()
        await render_tariff_currency(bot=bot, chat_id=chat_id, uid=uid)
    elif action == "tcuradd":
        await _ack()
        await render_tariff_currency_add(bot=bot, chat_id=chat_id, uid=uid)
    elif action == "tcursave":
        _pending_tcur.discard(uid)
        await _ack()
        await render_tariff_new(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
    elif action == "tprice":
        await _ack()
        await render_tariff_price_prompt(bot=bot, chat_id=chat_id, uid=uid)
    elif action == "tcreate":
        d = _draft(uid)
        if not d.get("channel_id"):
            await _ack(L.SUB_TOAST_SESSION_NEW, alert=True)
            return
        async with SessionLocal() as db:
            _ch = await sub_service.get_channel(db, d["channel_id"])
        if _ch is None or not _ch.is_active:
            await _ack(L.SUB_TOAST_CH_NEW, alert=True)
            return
        if not d["accept_any"] and not d["currencies"]:
            await _ack(L.SUB_TOAST_PICK_CUR, alert=True)
            return
        if Decimal(str(d["price_usd"] or 0)) <= 0:
            await _ack(L.SUB_TOAST_SET_PRICE, alert=True)
            return
        async with SessionLocal() as db:
            t = await sub_service.create_tariff(
                db, channel_id=d["channel_id"], period_days=d["period_days"],
                price_usd=Decimal(str(d["price_usd"])), currencies=d["currencies"],
                accept_any=d["accept_any"],
            )
            tid = t.id
        _tariff_draft.pop(uid, None)
        _pending_tprice.discard(uid)
        await _ack(L.SUB_TOAST_TARIFF_CREATED)
        await render_tariff_detail(bot=bot, chat_id=chat_id, uid=uid, uname=uname, tariff_id=tid)
    elif action == "t":
        await _ack()
        await render_tariff_detail(bot=bot, chat_id=chat_id, uid=uid, uname=uname, tariff_id=int(arg or 0))
    elif action in ("thide", "tshow", "tblock", "tunblock"):
        new_status = {"thide": "hidden", "tshow": "active", "tblock": "blocked", "tunblock": "hidden"}[action]
        async with SessionLocal() as db:
            await sub_service.set_tariff_status(db, int(arg or 0), new_status)
        await _ack()
        await render_tariff_detail(bot=bot, chat_id=chat_id, uid=uid, uname=uname, tariff_id=int(arg or 0))
    elif action == "trename":
        await _ack()
        await render_tariff_rename_prompt(bot=bot, chat_id=chat_id, uid=uid, tariff_id=int(arg or 0))
    elif action == "tnameclr":
        async with SessionLocal() as db:
            await sub_service.set_tariff_name(db, int(arg or 0), None)
        await _ack(L.SUB_TOAST_NAME_CLEARED)
        await render_tariff_detail(bot=bot, chat_id=chat_id, uid=uid, uname=uname, tariff_id=int(arg or 0))
    elif action == "tdel":
        await _ack()
        await render_tariff_delete_confirm(bot=bot, chat_id=chat_id, uid=uid, tariff_id=int(arg or 0))
    elif action == "tdelyes":
        async with SessionLocal() as db:
            t = await sub_service.get_tariff(db, int(arg or 0))
            channel_id = t.channel_id if t else 0
            await sub_service.delete_tariff(db, int(arg or 0))
        await _ack(L.SUB_TOAST_TARIFF_DELETED)
        await render_tariffs(bot=bot, chat_id=chat_id, uid=uid, uname=uname, channel_id=channel_id)
    # --- Оформление/управление подпиской (Phase 4) ---
    elif action == "buy":
        # Выбран тариф → выбор кошелька для оплаты.
        st = _sub_buy.setdefault(uid, {})
        st["tariff_id"] = int(arg or 0)
        st.pop("wallet_id", None)
        st.pop("topic_id", None)
        await _ack()
        await render_sub_wallets(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
    elif action == "buywallet":
        st = _sub_buy.setdefault(uid, {})
        st["wallet_id"] = int(arg or 0)
        err = await _compute_payment(uid, uname, int(st.get("tariff_id", 0)))
        if err:
            await _ack(err, alert=True)
            await render_sub_wallets(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        await _ack()
        await render_sub_confirm(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
    elif action == "buyback":
        await _ack()
        await render_sub_pick_tariff(
            bot=bot, chat_id=chat_id, uid=uid, uname=uname, channel_id=int(arg or 0),
            join_chat_id=(_sub_buy.get(uid) or {}).get("join_chat_id"),
        )
    elif action == "buyok":
        await _ack()
        await execute_subscription(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
    elif action == "sub":
        await _ack()
        await render_my_sub_detail(bot=bot, chat_id=chat_id, uid=uid, uname=uname, sub_id=int(arg or 0))
    elif action in ("subcancel", "subauto"):
        async with SessionLocal() as db:
            await sub_service.set_auto_renew(db, int(arg or 0), False)
        await _ack(L.SUB_TOAST_AUTORENEW_OFF)
        await render_my_sub_detail(bot=bot, chat_id=chat_id, uid=uid, uname=uname, sub_id=int(arg or 0))
    elif action == "subrenew":
        async with SessionLocal() as db:
            await sub_service.set_auto_renew(db, int(arg or 0), True)
        await _ack(L.SUB_TOAST_RESUMED)
        await render_my_sub_detail(bot=bot, chat_id=chat_id, uid=uid, uname=uname, sub_id=int(arg or 0))

    # --- Реферальное привлечение (Phase 5) ---
    elif action == "tref":
        await _ack()
        await render_tariff_referral(bot=bot, chat_id=chat_id, uid=uid, tariff_id=int(arg or 0))
    elif action == "trefset":
        async with SessionLocal() as db:
            await sub_service.set_tariff_referral(db, int(arg or 0), int(arg2 or 0))
        await _ack(L.SUB_TOAST_SAVED)
        await render_tariff_detail(bot=bot, chat_id=chat_id, uid=uid, uname=uname, tariff_id=int(arg or 0))

    # --- Спецпредложение (Phase 5) ---
    elif action == "toffer":
        await _ack()
        await render_offer(bot=bot, chat_id=chat_id, uid=uid, tariff_id=int(arg or 0))
    elif action in ("odisc", "odiscset", "odur", "odurset", "ocount", "ocountset",
                    "onew", "oold") and await _offer_active(int(arg or 0)):
        # Пока предложение активно — менять его настройки нельзя.
        await _ack(L.SUB_TOAST_OFFER_LOCKED, alert=True)
    elif action == "odisc":
        await _ack()
        await render_offer_discount(bot=bot, chat_id=chat_id, uid=uid, tariff_id=int(arg or 0))
    elif action == "odiscset":
        async with SessionLocal() as db:
            offer = await sub_service.get_or_create_offer(db, int(arg or 0))
            await sub_service.update_offer(db, offer.id, discount_pct=max(5, min(90, int(arg2 or 10))))
        _pending_offer.pop(uid, None)
        await _ack()
        await render_offer(bot=bot, chat_id=chat_id, uid=uid, tariff_id=int(arg or 0))
    elif action == "odur":
        await _ack()
        await render_offer_duration(bot=bot, chat_id=chat_id, uid=uid, tariff_id=int(arg or 0))
    elif action == "odurset":
        from datetime import datetime as _dt, timedelta as _td
        async with SessionLocal() as db:
            offer = await sub_service.get_or_create_offer(db, int(arg or 0))
            await sub_service.update_offer(db, offer.id, expires_at=_dt.utcnow() + _td(days=int(arg2 or 1)))
        await _ack()
        await render_offer(bot=bot, chat_id=chat_id, uid=uid, tariff_id=int(arg or 0))
    elif action == "ocount":
        await _ack()
        await render_offer_count(bot=bot, chat_id=chat_id, uid=uid, tariff_id=int(arg or 0))
    elif action == "ocountset":
        n = int(arg2 or 0)
        async with SessionLocal() as db:
            offer = await sub_service.get_or_create_offer(db, int(arg or 0))
            await sub_service.update_offer(db, offer.id, max_subscribers=(n if n > 0 else None))
        _pending_offer.pop(uid, None)
        await _ack()
        await render_offer(bot=bot, chat_id=chat_id, uid=uid, tariff_id=int(arg or 0))
    elif action in ("onew", "oold"):
        async with SessionLocal() as db:
            offer = await sub_service.get_or_create_offer(db, int(arg or 0))
            field = "new_only" if action == "onew" else "old_only"
            other = "old_only" if action == "onew" else "new_only"
            new_val = not getattr(offer, field)
            fields = {field: new_val}
            if new_val:  # «только новым» и «только старым» взаимоисключающи
                fields[other] = False
            await sub_service.update_offer(db, offer.id, **fields)
        await _ack()
        await render_offer(bot=bot, chat_id=chat_id, uid=uid, tariff_id=int(arg or 0))
    elif action == "otoggle":
        async with SessionLocal() as db:
            offer = await sub_service.get_or_create_offer(db, int(arg or 0))
            await sub_service.update_offer(db, offer.id, is_active=not offer.is_active)
        await _ack()
        await render_offer(bot=bot, chat_id=chat_id, uid=uid, tariff_id=int(arg or 0))

    # --- Привязанная группа (Phase 6) ---
    elif action == "linkgroup":
        await _ack()
        await render_linked_group(bot=bot, chat_id=chat_id, uid=uid, channel_id=int(arg or 0))
    elif action == "lgconnect":
        _pending_linkgroup[uid] = int(arg or 0)
        pending_state.mark(uid)
        await _ack()
        await render_linked_group(bot=bot, chat_id=chat_id, uid=uid, channel_id=int(arg or 0), prompt=True)
    elif action == "lgunlink":
        async with SessionLocal() as db:
            ch = await sub_service.get_channel(db, int(arg or 0))
            if ch is not None:
                ch.linked_group_chat_id = None
                await db.commit()
        _pending_linkgroup.pop(uid, None)
        await _ack(L.SUB_TOAST_GROUP_UNLINKED)
        await render_linked_group(bot=bot, chat_id=chat_id, uid=uid, channel_id=int(arg or 0))

    else:
        await _ack()


# ---------------------------------------------------------------------------
# Подключение через пересыл сообщения / ID
# ---------------------------------------------------------------------------

async def _resolve_chat(bot: Bot, message: Message):
    """Возвращает chat-объект из пересланного сообщения (forward_from_chat ИЛИ
    нового forward_origin) либо из ID/@username в тексте. None если не удалось."""
    fwd_chat = getattr(message, "forward_from_chat", None)
    if fwd_chat is None:
        # aiogram 3.x: у пересланных из канала/группы постов поле теперь
        # forward_origin (MessageOriginChannel.chat / MessageOriginChat.sender_chat).
        origin = getattr(message, "forward_origin", None)
        if origin is not None:
            fwd_chat = getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)
    if fwd_chat is not None:
        return fwd_chat
    raw = (message.text or message.caption or "").strip()
    if not raw:
        return None
    token = raw.split("/")[-1].lstrip("@").strip()
    try:
        if token.lstrip("-").isdigit():
            return await bot.get_chat(int(token))
        return await bot.get_chat(f"@{token}")
    except Exception as exc:
        log.info("subs connect: get_chat failed %r", exc)
        return None


async def _bot_is_admin(bot: Bot, chat_id: int) -> bool:
    try:
        me = await bot.me()
        member = await bot.get_chat_member(chat_id, me.id)
        status = getattr(member, "status", None)
        status = getattr(status, "value", None) or str(status or "")
        return status == "administrator"
    except Exception as exc:
        log.info("subs connect: bot admin check failed %r", exc)
        return False


async def _try_invite_link(bot: Bot, chat_id: int) -> str | None:
    """Ссылка-приглашение с ЗАЯВКОЙ на вступление (creates_join_request) —
    чтобы при переходе по ней бот гейтил вступление через оплату подписки.
    Требует у бота право «Пригласительные ссылки» (can_invite_users)."""
    try:
        link = await bot.create_chat_invite_link(chat_id, creates_join_request=True)
        return link.invite_link
    except Exception as exc:
        log.info("subs: create invite link failed %r", exc)
        return None


@router.message(lambda m: bool(
    m.from_user and m.from_user.id in _pending_connect
    and not (m.text and m.text.startswith("/"))
))
async def connect_input(message: Message) -> None:
    if not message.from_user or not message.bot:
        return
    uid = message.from_user.id
    if not pending_state.fresh(uid):
        _cancel_pending(uid)
        pending_state.clear(uid)
        return
    uname = message.from_user.username
    bot = message.bot

    chat = await _resolve_chat(bot, message)
    if chat is None:
        await message.reply(L.SUB_ERR_NOT_FOUND)
        return

    chat_type = getattr(getattr(chat, "type", None), "value", None) or str(getattr(chat, "type", "") or "")
    if chat_type not in {"channel", "group", "supergroup"}:
        await message.reply(L.SUB_ERR_ONLY_CH_GROUP)
        return

    # Только приватные: публичные (с @username) не подключаем.
    if getattr(chat, "username", None):
        await message.reply(L.SUB_ERR_PUBLIC)
        return

    if not await _bot_is_admin(bot, chat.id):
        await message.reply(L.SUB_ERR_MAKE_ADMIN.format(this=_this_acc(chat_type)))
        return

    invite = await _try_invite_link(bot, chat.id)
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        await sub_service.connect_channel(
            db, owner_user_id=user.id, chat_id=chat.id, chat_type=chat_type,
            title=getattr(chat, "title", None) or str(chat.id),
            username=None, invite_link=invite,
        )
    _pending_connect.discard(uid)
    await message.reply(L.SUB_CONNECTED_OK.format(title=html.escape(getattr(chat, "title", None) or L.SUB_CHAT_WORD)))
    await render_created(bot=bot, chat_id=message.chat.id, uid=uid, uname=uname)


@router.message(lambda m: bool(
    m.from_user and m.from_user.id in _pending_tprice and m.text
))
async def tariff_price_input(message: Message) -> None:
    if not message.from_user or not message.bot:
        return
    uid = message.from_user.id
    if not pending_state.fresh(uid):
        _cancel_pending(uid)
        pending_state.clear(uid)
        return
    raw = (message.text or "").strip().replace(",", ".").replace("$", "").strip()
    try:
        amount = Decimal(raw)
    except (InvalidOperation, ValueError):
        await message.reply(L.SUB_ERR_PRICE_NAN)
        return
    if amount <= 0:
        await message.reply(L.SUB_ERR_PRICE_POSITIVE)
        return
    base_ccy, bpu = await _base_ctx(uid)
    price = _base_to_usd(amount, bpu)  # храним в USD
    if price <= 0 or price > Decimal("100000"):
        await message.reply(L.SUB_ERR_PRICE_BIG)
        return
    _draft(uid)["price_usd"] = price
    _pending_tprice.discard(uid)
    await render_tariff_new(
        bot=message.bot, chat_id=message.chat.id, uid=uid,
        uname=message.from_user.username,
    )


@router.message(lambda m: bool(
    m.from_user and m.from_user.id in _pending_tcur and m.text
))
async def tariff_currency_input(message: Message) -> None:
    if not message.from_user or not message.bot:
        return
    uid = message.from_user.id
    if not pending_state.fresh(uid):
        _cancel_pending(uid)
        pending_state.clear(uid)
        return
    raw = (message.text or "").strip()
    from app.services.invoice_service import resolve_currency
    meta = await resolve_currency(raw)
    if not meta:
        await message.reply(L.SUB_ERR_CUR_UNKNOWN)
        return
    sym = (meta.get("symbol") or "").upper()
    d = _draft(uid)
    d["accept_any"] = False
    if sym and sym not in d["currencies"]:
        d["currencies"].append(sym)
    _pending_tcur.discard(uid)
    await render_tariff_currency(bot=message.bot, chat_id=message.chat.id, uid=uid)


@router.message(lambda m: bool(
    m.from_user and m.from_user.id in _pending_trename and m.text
))
async def tariff_rename_input(message: Message) -> None:
    if not message.from_user or not message.bot:
        return
    uid = message.from_user.id
    if not pending_state.fresh(uid):
        _cancel_pending(uid)
        pending_state.clear(uid)
        return
    name = (message.text or "").strip()[:18]
    if not name:
        await message.reply(L.SUB_ERR_NAME_EMPTY)
        return
    # Удаляем сообщение юзера с новым названием, чтобы не засорять тему.
    try:
        await message.delete()
    except Exception:
        pass
    tariff_id = _pending_trename.pop(uid, 0)
    async with SessionLocal() as db:
        await sub_service.set_tariff_name(db, tariff_id, name)
    await render_tariff_detail(
        bot=message.bot, chat_id=message.chat.id, uid=uid,
        uname=message.from_user.username, tariff_id=tariff_id,
    )


@router.message(lambda m: bool(
    m.from_user and m.from_user.id in _pending_offer and m.text
))
async def offer_input(message: Message) -> None:
    if not message.from_user or not message.bot:
        return
    uid = message.from_user.id
    if not pending_state.fresh(uid):
        _cancel_pending(uid)
        pending_state.clear(uid)
        return
    field, tariff_id = _pending_offer.get(uid, ("", 0))
    raw = (message.text or "").strip().replace("%", "").replace(",", ".").strip()
    try:
        val = int(Decimal(raw))
    except (InvalidOperation, ValueError):
        await message.reply(L.SUB_ERR_SEND_NUMBER)
        return
    async with SessionLocal() as db:
        offer = await sub_service.get_or_create_offer(db, tariff_id)
        if field == "discount":
            await sub_service.update_offer(db, offer.id, discount_pct=max(5, min(90, val)))
        else:
            await sub_service.update_offer(db, offer.id, max_subscribers=(val if val > 0 else None))
    _pending_offer.pop(uid, None)
    await render_offer(bot=message.bot, chat_id=message.chat.id, uid=uid, tariff_id=tariff_id)


@router.message(lambda m: bool(
    m.from_user and m.from_user.id in _pending_linkgroup
    and not (m.text and m.text.startswith("/"))
))
async def linkgroup_input(message: Message) -> None:
    if not message.from_user or not message.bot:
        return
    uid = message.from_user.id
    if not pending_state.fresh(uid):
        _cancel_pending(uid)
        pending_state.clear(uid)
        return
    channel_id = _pending_linkgroup.get(uid, 0)
    bot = message.bot
    chat = await _resolve_chat(bot, message)
    if chat is None:
        await message.reply(L.SUB_ERR_GROUP_NOT_FOUND)
        return
    ctype = getattr(getattr(chat, "type", None), "value", None) or str(getattr(chat, "type", "") or "")
    if ctype not in {"group", "supergroup"}:
        await message.reply(L.SUB_ERR_MUST_BE_GROUP)
        return
    if getattr(chat, "username", None):
        await message.reply(L.SUB_ERR_PUBLIC_GROUP)
        return
    if not await _bot_is_admin(bot, chat.id):
        await message.reply(L.SUB_ERR_MAKE_ADMIN_GROUP)
        return
    async with SessionLocal() as db:
        ch = await sub_service.get_channel(db, channel_id)
        if ch is not None:
            ch.linked_group_chat_id = chat.id
            await db.commit()
    _pending_linkgroup.pop(uid, None)
    await message.reply(L.SUB_GROUP_LINKED_OK.format(title=html.escape(getattr(chat, "title", None) or L.SUB_GROUP_WORD)))
    await render_linked_group(bot=bot, chat_id=message.chat.id, uid=uid, channel_id=channel_id)


# ---------------------------------------------------------------------------
# Авто-детект: бот добавлен админом в канал/группу
# ---------------------------------------------------------------------------

@router.my_chat_member()
async def on_bot_membership(event: ChatMemberUpdated) -> None:
    chat = event.chat
    chat_type = getattr(getattr(chat, "type", None), "value", None) or str(getattr(chat, "type", "") or "")
    if chat_type not in {"channel", "group", "supergroup"}:
        return
    new_status = getattr(getattr(event.new_chat_member, "status", None), "value", None) or str(
        getattr(event.new_chat_member, "status", "") or ""
    )
    # Реагируем только когда бот стал админом.
    if new_status != "administrator":
        return
    actor = event.from_user
    if actor is None or actor.is_bot:
        return
    # Приоритет: если юзер прямо сейчас настраивает проверку подписки/бустов
    # у чека — добавляем чат туда, а не в Подписки.
    try:
        from app.bot.handlers.cheques import maybe_consume_bot_added
        if await maybe_consume_bot_added(event):
            return
    except Exception as exc:
        log.info("subs: cheque auto-add hook failed %r", exc)
    bot = event.bot
    # Это событие не проходит через LangMiddleware → выставляем язык актора вручную.
    from app.localization import set_current_lang
    from app.i18n import get_user_lang as _get_user_lang
    try:
        set_current_lang(await _get_user_lang(actor.id))
    except Exception:
        pass
    # Только приватные каналы/группы (без @username) — публичные отбиваем.
    if getattr(chat, "username", None):
        try:
            await bot.send_message(actor.id, L.SUB_ERR_PUBLIC)
        except Exception:
            pass
        return

    invite = await _try_invite_link(bot, chat.id)
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, actor.id, actor.username)
        await sub_service.connect_channel(
            db, owner_user_id=user.id, chat_id=chat.id, chat_type=chat_type,
            title=getattr(chat, "title", None) or str(chat.id),
            username=None, invite_link=invite,
        )
    _pending_connect.discard(actor.id)
    # Уведомляем владельца в личке и показываем список подключённых.
    try:
        await bot.send_message(
            actor.id,
            L.SUB_CONNECTED_SUBS_OK.format(title=html.escape(getattr(chat, "title", None) or L.SUB_CHAT_WORD)),
        )
        await render_created(
            bot=bot, chat_id=actor.id, uid=actor.id, uname=actor.username,
        )
    except Exception as exc:
        log.info("subs autodetect: DM owner failed %r", exc)


# ---------------------------------------------------------------------------
# Заявка на вступление в подписочный канал/группу → предлагаем оформить
# ---------------------------------------------------------------------------

@router.chat_join_request()
async def on_join_request(event: ChatJoinRequest) -> None:
    chat = event.chat
    user = event.from_user
    if user is None:
        return
    async with SessionLocal() as db:
        ch = await sub_service.get_channel_by_chat(db, chat.id)
    if ch is None or not ch.is_active:
        return  # не подписочный канал — не вмешиваемся
    try:
        await render_sub_pick_tariff(
            bot=event.bot, chat_id=user.id, uid=user.id, uname=user.username,
            channel_id=ch.id, join_chat_id=chat.id,
        )
    except Exception as exc:
        log.info("subs: join-request DM failed (user must /start first) %r", exc)


# ---------------------------------------------------------------------------
# /whatid — узнать ID чата (в группе/канале где добавлен бот)
# ---------------------------------------------------------------------------

@router.message(Command("whatid"))
async def cmd_whatid_message(message: Message) -> None:
    try:
        await message.reply(L.SUB_WHATID_CHAT.format(id=message.chat.id), parse_mode="HTML")
    except Exception:
        pass


@router.channel_post(Command("whatid"))
async def cmd_whatid_channel(message: Message) -> None:
    try:
        await message.reply(L.SUB_WHATID_CHANNEL.format(id=message.chat.id), parse_mode="HTML")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Фоновое обслуживание подписок: напоминания, авто-продление, истечение (Phase 6)
# ---------------------------------------------------------------------------

async def _sub_user_tid(db, user_id: int) -> int | None:
    from app.db.models import User as _User
    from sqlalchemy import select as _sel
    u = (await db.execute(_sel(_User).where(_User.id == user_id))).scalars().first()
    return u.telegram_id if u else None


async def _sub_user_lang(db, user_id: int) -> str:
    """Язык получателя для фоновых пушей (вне LangMiddleware)."""
    from app.db.models import User as _User
    from sqlalchemy import select as _sel
    u = (await db.execute(_sel(_User).where(_User.id == user_id))).scalars().first()
    return (getattr(u, "language", None) or "ru") if u else "ru"


def _ch_label(ch) -> str:
    """«канал <название>» в текущем (выставленном) языке."""
    return f"{_kind(ch.chat_type, 'acc')} {html.escape(ch.title or '')}" if ch else ""


async def _kick_from_linked_group(bot, linked_group_id: int, telegram_id: int) -> None:
    # Бан+разбан = «кик» (даём возможность вернуться позже при новой подписке).
    try:
        await bot.ban_chat_member(linked_group_id, telegram_id)
        await bot.unban_chat_member(linked_group_id, telegram_id)
    except Exception as exc:
        log.info("subs: kick from linked group failed %r", exc)


async def _notify_sub(bot, db, user_id: int, key: str, text: str) -> None:
    """Пуш юзеру (по внутреннему user_id) с учётом настройки уведомлений `key`
    (off → молчим, silent → без звука, on → со звуком)."""
    from app.services import notification_service as _notif
    tid = await _sub_user_tid(db, user_id)
    if not tid:
        return
    send_ok, silent = await _notif.resolve(db, user_id, key)
    if not send_ok:
        return
    try:
        await bot.send_message(
            tid, text, parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            disable_notification=silent,
        )
    except Exception:
        pass


async def _send_expiry_reminder(bot, sub, when_label: str) -> None:
    from app.localization import set_current_lang
    async with SessionLocal() as db:
        ch = await sub_service.get_channel(db, sub.channel_id)
        tid = await _sub_user_tid(db, sub.subscriber_user_id)
        rlang = await _sub_user_lang(db, sub.subscriber_user_id)
        from app.services import notification_service as _notif
        _send_ok, _silent = await _notif.resolve(db, sub.subscriber_user_id, "mysubs_renew")
    if not tid or ch is None or not _send_ok:
        return
    set_current_lang(rlang)
    when = {"12h": L.SUB_WHEN_12H, "1d": L.SUB_WHEN_1D}.get(when_label, when_label)
    try:
        await bot.send_message(
            tid,
            L.SUB_REMIND_EXPIRES.format(
                kind=_kind(ch.chat_type, "acc"),
                title=html.escape(ch.title or ""),
                when=when,
            ),
            reply_markup=_kb([[InlineKeyboardButton(
                text=L.SUB_BTN_MANAGE, callback_data=f"subs:sub:{sub.id}")]]),
            parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            disable_notification=_silent,
        )
    except Exception as exc:
        log.info("subs: reminder send failed %r", exc)


async def _expire_subscription(bot, sub, *, notify_subscriber: bool = True) -> None:
    from app.localization import set_current_lang
    async with SessionLocal() as db:
        await sub_service.set_subscription_status(db, sub.id, "expired")
        ch = await sub_service.get_channel(db, sub.channel_id)
        tid = await _sub_user_tid(db, sub.subscriber_user_id)
        owner_user_id = ch.owner_user_id if ch else None
        # Подписчику — «истекла» (если не подавлено, напр. когда уже отправили
        # отдельное «не хватило средств»). Текст — в языке получателя.
        if notify_subscriber and tid and ch is not None:
            set_current_lang(await _sub_user_lang(db, sub.subscriber_user_id))
            await _notify_sub(
                bot, db, sub.subscriber_user_id, "mysubs_cancel",
                L.SUB_EXPIRED_SUBSCRIBER.format(ch=_ch_label(ch)),
            )
        # Владельцу — что подписка завершилась.
        if owner_user_id and ch is not None:
            set_current_lang(await _sub_user_lang(db, owner_user_id))
            await _notify_sub(
                bot, db, owner_user_id, "subs_created_cancel",
                L.SUB_EXPIRED_OWNER.format(ch=_ch_label(ch)),
            )
    if ch is not None and ch.linked_group_chat_id and tid:
        await _kick_from_linked_group(bot, ch.linked_group_chat_id, tid)


async def _try_auto_renew(bot, sub) -> str:
    """Бот авто-списывает платёж с основного кошелька подписчика.

    Возвращает: 'ok' (продлено, + пуш владельцу), 'low_balance' (не хватило
    средств — подписка истечёт), 'error' (нет данных/ошибка перевода)."""
    from app.bot.handlers.profile import _fetch_wallet_coins
    async with SessionLocal() as db:
        wallet = await sub_service.primary_wallet(db, sub.subscriber_user_id)
        tariff = await sub_service.get_tariff(db, sub.tariff_id)
        ch = await sub_service.get_channel(db, sub.channel_id)
        owner_acc = await sub_service.primary_wallet(db, ch.owner_user_id) if ch else None
        seed_enc = wallet.encrypted_secret if wallet else None
        payer_addr = wallet.external_ref if wallet else None
        owner_addr = owner_acc.external_ref if owner_acc else None
        period = tariff.period_days if tariff else 30
        owner_user_id = ch.owner_user_id if ch else None
        ch_type = ch.chat_type if ch else None
        ch_title = html.escape(ch.title or "") if ch else ""
    if not seed_enc or not payer_addr or not owner_addr or tariff is None or wallet is None:
        return "error"
    price = Decimal(str(sub.price_usd or 0))
    cur = (sub.currency or "TON").upper()
    try:
        coins, _ = await _fetch_wallet_coins(wallet)
    except Exception:
        return "error"
    coin = next((c for c in coins if (c.get("symbol") or "").upper() == cur), None)
    if not coin:
        return "low_balance"
    unit = coin.get("unit_usd"); bal = coin.get("amount") or Decimal("0")
    if not unit or unit <= 0 or bal * unit < price:
        return "low_balance"
    amount = price / unit
    fee = amount * sub_service.SUB_FEE_PCT
    from app.services import send_service
    try:
        seed = _cipher.decrypt(seed_enc)
        await send_service.execute_transfer(
            seed_phrase=seed, from_address=payer_addr, to_address=owner_addr,
            symbol=cur, amount=amount, memo="sub-renew",
            fee_amount=fee if fee > 0 else None, fee_symbol=cur if fee > 0 else None,
            jetton_master=coin.get("master_address") if cur != "TON" else None,
            jetton_decimals=coin.get("decimals") if cur != "TON" else None,
        )
    except Exception as e:
        log.info("subs: auto-renew transfer failed %r", e)
        return "error"
    # Учёт дохода: комиссия продления подписки (3% платформы), в USD.
    try:
        from app.services import fee_ledger_service
        await fee_ledger_service.income(
            "subscription", price * sub_service.SUB_FEE_PCT, note=cur,
        )
    except Exception:
        pass
    async with SessionLocal() as db:
        s = await sub_service.get_subscription(db, sub.id)
        if s is not None:
            base = s.expires_at or datetime.utcnow()
            s.expires_at = base + timedelta(days=period)
            s.next_payment_at = s.expires_at
            s.amount = amount
            s.reminder_stage = 0
            await db.commit()
        # Владельцу — что подписку продлили (он получил оплату). В языке владельца.
        if owner_user_id:
            from app.localization import set_current_lang
            set_current_lang(await _sub_user_lang(db, owner_user_id))
            ch_label = f"{_kind(ch_type, 'acc')} {ch_title}"
            await _notify_sub(
                bot, db, owner_user_id, "subs_created_renew",
                L.SUB_RENEWED_OWNER.format(
                    ch=ch_label, coin=_fmt_coin(amount), sym=display_ticker(cur),
                ),
            )
    return "ok"


async def run_subscription_maintenance(bot) -> None:
    """Вызывается планировщиком: рассылает напоминания (за 1д/12ч если
    автопродление выкл), авто-продлевает или гасит истёкшие подписки."""
    now = datetime.utcnow()
    async with SessionLocal() as db:
        subs = await sub_service.list_active_subscriptions(db)
    for sub in subs:
        if sub.expires_at is None:
            continue
        try:
            if now >= sub.expires_at:
                status = "error"
                if sub.auto_renew:
                    status = await _try_auto_renew(bot, sub)
                if status != "ok":
                    if status == "low_balance" and sub.auto_renew:
                        # Сообщаем подписчику ПРИЧИНУ и подавляем дубль «истекла».
                        from app.localization import set_current_lang
                        async with SessionLocal() as _db:
                            set_current_lang(await _sub_user_lang(_db, sub.subscriber_user_id))
                            await _notify_sub(
                                bot, _db, sub.subscriber_user_id, "mysubs_low_balance",
                                L.SUB_LOW_BALANCE,
                            )
                        await _expire_subscription(bot, sub, notify_subscriber=False)
                    else:
                        await _expire_subscription(bot, sub)
            elif not sub.auto_renew:
                hrs = (sub.expires_at - now).total_seconds() / 3600
                stage = sub.reminder_stage or 0
                label = None
                new_stage = stage
                if hrs <= 12 and stage < 2:
                    label, new_stage = "12h", 2
                elif hrs <= 24 and stage < 1:
                    label, new_stage = "1d", 1
                if label:
                    await _send_expiry_reminder(bot, sub, label)
                    async with SessionLocal() as db:
                        s = await sub_service.get_subscription(db, sub.id)
                        if s is not None:
                            s.reminder_stage = new_stage
                            await db.commit()
        except Exception as exc:
            log.info("subs maintenance: sub %s failed %r", sub.id, exc)
