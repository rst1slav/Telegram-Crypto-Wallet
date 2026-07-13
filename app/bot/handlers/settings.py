"""Settings menu: timezone, language, base currency, support contact."""
import html
import re
import time as _time

from aiogram import F, Router
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)

from app.bot.keyboards import (
    integrations_pending_keyboard,
    settings_currency_keyboard,
    settings_keyboard,
    settings_limits_categories_keyboard,
    settings_limits_wallet_keyboard,
    settings_language_keyboard,
    settings_timezone_keyboard,
)
from app.bot import pending_state
from app.bot.emoji import with_icon
from app.bot.panel import ack
from app.bot.panel import push_text_panel
from app.db.models import AccountType, Currency
from app.db.session import SessionLocal
from app.i18n import t
from app.services import notification_service as notif_svc
from app.services.ledger_service import LedgerService

router = Router(name="settings")
ledger = LedgerService()

# ---------------------------------------------------------------------------
# Уведомления — разделы и категории
# ---------------------------------------------------------------------------
# section → список ключей категорий. Заголовок/описание секции берутся из
# i18n по схеме notif.<section>.title/desc, подпись категории — notif.cat.<key>.
_NOTIF_SECTIONS: dict[str, list[str]] = {
    "bcast": ["bcast_news", "bcast_marketing"],
    "ref": ["ref_rewards"],
    "p2p": ["p2p_new_review"],
    "cheque": ["cheque_activations"],
    "subs_created": ["subs_created_new", "subs_created_renew", "subs_created_cancel"],
    "mysubs": ["mysubs_renew", "mysubs_low_balance", "mysubs_cancel"],
}

_NOTIF_WALLETS_PER_PAGE = 3


def _notif_toggle_rows(
    key: str, label: str, state: str, lang: str,
) -> list[list[InlineKeyboardButton]]:
    """Заголовок-категория (не нажимается) + ряд из 3 кнопок состояния.

    off → красная (danger), silent → синяя (primary), on → зелёная (success);
    подсвечивается только текущее состояние."""
    return [
        [InlineKeyboardButton(text=label, callback_data="set:notif:noop")],
        [
            InlineKeyboardButton(
                text=t("notif.toggle.off", lang), callback_data=f"set:notif:tg:{key}:off",
                style="danger" if state == "off" else None,
            ),
            InlineKeyboardButton(
                text=t("notif.toggle.silent", lang), callback_data=f"set:notif:tg:{key}:silent",
                style="primary" if state == "silent" else None,
            ),
            InlineKeyboardButton(
                text=t("notif.toggle.on", lang), callback_data=f"set:notif:tg:{key}:on",
                style="success" if state == "on" else None,
            ),
        ],
    ]


# ключ категории → section (для пере-рендера после переключения).
_NOTIF_KEY_TO_SECTION: dict[str, str] = {
    key: section
    for section, cats in _NOTIF_SECTIONS.items()
    for key in cats
}


async def _render_notif_menu(*, bot, chat_id: int, uid: int, uname: str | None) -> None:
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
    text = (
        f"<b>{t('notif.menu_title', lang)}</b>\n\n"
        f"{t('notif.menu_body', lang)}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t("notif.sec.wallets", lang), callback_data="set:notif:sec:wallets")],
        [
            InlineKeyboardButton(callback_data="set:notif:sec:bcast", **with_icon(t("notif.sec.bcast", lang), "5348564452071483060")),
            InlineKeyboardButton(callback_data="set:notif:sec:ref", **with_icon(t("notif.sec.ref", lang), "5345981153796990296")),
        ],
        [
            InlineKeyboardButton(text=t("notif.sec.p2p", lang), callback_data="set:notif:sec:p2p"),
            InlineKeyboardButton(text=t("notif.sec.cheque", lang), callback_data="set:notif:sec:cheque"),
        ],
        [
            InlineKeyboardButton(callback_data="set:notif:sec:subs_created", **with_icon(t("notif.sec.subs_created", lang), "5346226456559133179")),
            InlineKeyboardButton(callback_data="set:notif:sec:mysubs", **with_icon(t("notif.sec.mysubs", lang), "5345935163287182855")),
        ],
        [InlineKeyboardButton(text=t("back", lang), callback_data="set:open")],
    ])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=text, reply_markup=kb, parse_mode="HTML",
    )


async def _render_notif_section(
    *, bot, chat_id: int, uid: int, uname: str | None, section: str,
) -> None:
    cats = _NOTIF_SECTIONS.get(section)
    if cats is None:
        await _render_notif_menu(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        states = await notif_svc.get_states(db, user.id, cats)
    title = t(f"notif.{section}.title", lang)
    desc = t(f"notif.{section}.desc", lang)
    rows: list[list[InlineKeyboardButton]] = []
    for key in cats:
        rows += _notif_toggle_rows(key, t(f"notif.cat.{key}", lang), states[key], lang)
    rows.append([InlineKeyboardButton(text=t("back", lang), callback_data="set:notif")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=f"<b>{title}</b>\n\n{desc}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML",
    )


async def _render_notif_wallets(
    *, bot, chat_id: int, uid: int, uname: str | None,
    page: int = 0, focus_account_id: int | None = None,
) -> None:
    from sqlalchemy import select as _select
    from app.db.models import OrphanedTopic as _Orphan
    from app.bot.handlers.profile import _ton_display_label
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        accounts = await ledger.get_active_accounts_by_type(
            db, user.id, AccountType.TON_WALLET,
        )
        # Исключаем кошельки с удалённым/закрытым (в карантине) топиком —
        # они не должны висеть в настройках уведомлений.
        orphan_refs = set((await db.execute(
            _select(_Orphan.previous_external_ref).where(_Orphan.user_id == user.id)
        )).scalars().all())
        accounts = [a for a in accounts if a.external_ref not in orphan_refs]
        keys = [f"wallet_{a.id}" for a in accounts]
        states = await notif_svc.get_states(db, user.id, keys)
    per = _NOTIF_WALLETS_PER_PAGE
    pages = max(1, (len(accounts) + per - 1) // per)
    if focus_account_id is not None:
        idx = next((i for i, a in enumerate(accounts) if a.id == focus_account_id), 0)
        page = idx // per
    page = max(0, min(page, pages - 1))
    chunk = accounts[page * per:(page + 1) * per]

    rows: list[list[InlineKeyboardButton]] = []
    for a in chunk:
        key = f"wallet_{a.id}"
        label = _ton_display_label(a)
        rows += _notif_toggle_rows(key, label, states.get(key, "on"), lang)
    if pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="‹", callback_data=f"set:notif:wpage:{page-1}"))
        nav.append(InlineKeyboardButton(text=f"{page+1}/{pages}", callback_data="set:notif:noop"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="›", callback_data=f"set:notif:wpage:{page+1}"))
        rows.append(nav)
    rows.append([InlineKeyboardButton(text=t("back", lang), callback_data="set:notif")])

    text = (
        f"<b>{t('notif.wallets.title', lang)}</b>\n\n"
        f"{t('notif.wallets.body', lang)}"
    )
    if not accounts:
        text += f"\n\n{t('notif.wallets.empty', lang)}"
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML",
    )

# uid → timestamp at which the prompt was shown. Entries older than the TTL are
# treated as expired so a forgotten "Свой..." click stops capturing chat input.
_pending_tz_input: dict[int, float] = {}
_TZ_PENDING_TTL = 120  # 2 minutes


def _is_tz_pending(uid: int) -> bool:
    ts = _pending_tz_input.get(uid)
    if ts is None:
        return False
    if _time.time() - ts > _TZ_PENDING_TTL:
        _pending_tz_input.pop(uid, None)
        return False
    return True


def _clear_tz_pending(uid: int) -> None:
    _pending_tz_input.pop(uid, None)


# Навигация (callback/команда) снимает ожидание ввода таймзоны.
pending_state.register_canceler(_clear_tz_pending)

_LANG_LABELS = {"en": "🇬🇧 English", "ru": "🇷🇺 Русский", "uk": "🇺🇦 Українська"}


async def _wallet_limits_body(lang: str, base_ccy: str) -> str:
    """Тело раздела «Кошелёк» с суммами-лимитами в базовой валюте юзера.

    Лимит отправки и потолок комиссии берём из реальных констант send-флоу
    (profile.py), чтобы витрина не расходилась с фактическими комиссиями.
    """
    from decimal import Decimal as _D
    from app.bot.handlers.profile import (
        fmt_usd_in_base, SEND_MIN_USD, SEND_FEE_CAP_USD,
    )
    return t("settings.limits.wallet.body", lang).format(
        dep=await fmt_usd_in_base(_D("0.01"), base_ccy),
        snd=await fmt_usd_in_base(SEND_MIN_USD, base_ccy),
        cap=await fmt_usd_in_base(SEND_FEE_CAP_USD, base_ccy),
    )

# IANA name like Europe/Kyiv, or UTC offset like +02:00 / -05:30 / +03.
_IANA_RE = re.compile(r"^[A-Za-z]+(?:/[A-Za-z_+-]+)+$")
_OFFSET_RE = re.compile(r"^[+-]\d{1,2}(:\d{2})?$")


async def render_settings_menu(
    *, bot, chat_id: int, telegram_id: int, username: str | None,
    force_new: bool = False,
) -> None:
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, telegram_id, username)
        tz = user.timezone or "Europe/Kyiv"
        lang_code = getattr(user, "language", "ru") or "ru"
        ccy = user.base_currency.value if user.base_currency else "UAH"
    text = (
        f"<b>{t('settings.title', lang_code)}</b>\n\n"
        f"🕒 {t('settings.timezone_label', lang_code)}: <code>{html.escape(tz)}</code>\n"
        f"🌐 {t('settings.language_label', lang_code)}: {_LANG_LABELS.get(lang_code, lang_code)}\n"
        f"💱 {t('settings.currency_label', lang_code)}: <code>{ccy}</code>"
    )
    await push_text_panel(
        bot=bot,
        chat_id=chat_id,
        user_id=telegram_id,
        text=text,
        reply_markup=settings_keyboard(lang_code),
        parse_mode="HTML",
        force_new=force_new,
    )


@router.callback_query(F.data.startswith("set:"))
async def settings_callback(callback: CallbackQuery) -> None:
    if not callback.data or not callback.from_user or not callback.message or not callback.bot:
        return
    bot = callback.bot
    chat_id = callback.message.chat.id
    uid = callback.from_user.id
    uname = callback.from_user.username
    parts = callback.data.split(":", 2)
    action = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""

    # Any settings click (except the one that ASKS for tz input) means the user
    # navigated away — drop pending tz state so subsequent messages aren't
    # mis-interpreted as timezone input.
    if action != "tz_custom":
        _clear_tz_pending(uid)

    if action == "open":
        ack(callback)
        await render_settings_menu(bot=bot, chat_id=chat_id, telegram_id=uid, username=uname)
        return

    if action == "notif":
        ack(callback)
        sub = arg  # "", "noop", "sec:<x>", "wpage:<n>", "tg:<key>:<state>"
        if sub == "" :
            await _render_notif_menu(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        elif sub == "noop":
            pass
        elif sub.startswith("sec:"):
            section = sub[4:]
            if section == "wallets":
                await _render_notif_wallets(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            else:
                await _render_notif_section(
                    bot=bot, chat_id=chat_id, uid=uid, uname=uname, section=section,
                )
        elif sub.startswith("wpage:"):
            page = int(sub[6:]) if sub[6:].isdigit() else 0
            await _render_notif_wallets(
                bot=bot, chat_id=chat_id, uid=uid, uname=uname, page=page,
            )
        elif sub.startswith("tg:"):
            key, _, state = sub[3:].rpartition(":")
            if key:
                async with SessionLocal() as db:
                    user = await ledger.ensure_user(db, uid, uname)
                    await notif_svc.set_state(db, user.id, key, state)
                if key.startswith("wallet_"):
                    try:
                        acc_id = int(key.split("_", 1)[1])
                    except ValueError:
                        acc_id = None
                    await _render_notif_wallets(
                        bot=bot, chat_id=chat_id, uid=uid, uname=uname,
                        focus_account_id=acc_id,
                    )
                else:
                    sect = _NOTIF_KEY_TO_SECTION.get(key)
                    if sect:
                        await _render_notif_section(
                            bot=bot, chat_id=chat_id, uid=uid, uname=uname, section=sect,
                        )
        return

    if action == "limits":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
        ack(callback)
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=(
                f"<b>{t('settings.limits.title', lang)}</b>\n\n"
                f"{t('settings.limits.pick_section', lang)}"
            ),
            reply_markup=settings_limits_categories_keyboard(lang=lang),
            parse_mode="HTML",
        )
        return

    if action == "limits_wallet":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            mode = getattr(user, "fee_payment_mode", "same") or "same"
            base_ccy = user.base_currency.value if user.base_currency else "USD"
        ack(callback)
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=await _wallet_limits_body(lang, base_ccy),
            reply_markup=settings_limits_wallet_keyboard(lang=lang, mode=mode),
            parse_mode="HTML",
        )
        return

    if action == "limits_swap":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            base_ccy = user.base_currency.value if user.base_currency else "USD"
        ack(callback)
        from decimal import Decimal as _D
        from app.bot.handlers.profile import (
            fmt_usd_in_base, swap_fee_schedule_lines,
        )
        swap_min = await fmt_usd_in_base(_D("0.1"), base_ccy)
        fee_lines = "\n".join(await swap_fee_schedule_lines(base_ccy))
        text = (
            f"<b>{t('settings.limits.swap.title', lang)}</b>\n\n"
            + t("settings.limits.swap.body", lang).format(
                swap_min=swap_min, fee_lines=fee_lines,
            )
        )
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t("back", lang), callback_data="set:limits"),
            ]]),
            parse_mode="HTML",
        )
        return

    if action == "limits_misc":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            base_ccy = user.base_currency.value if user.base_currency else "USD"
        ack(callback)
        from decimal import Decimal as _D
        from app.bot.handlers.profile import fmt_usd_in_base
        from app.services.invoice_service import INVOICE_FEE_PCT
        from app.services.sub_service import SUB_FEE_PCT
        cheque_min = await fmt_usd_in_base(_D("0.02"), base_ccy)
        text = (
            f"<b>{t('settings.limits.misc.title', lang)}</b>\n\n"
            + t("settings.limits.misc.body", lang).format(
                cheque_min=cheque_min,
                invoice_fee=f"{float(INVOICE_FEE_PCT) * 100:g}%",
                sub_fee=f"{float(SUB_FEE_PCT) * 100:g}%",
            )
        )
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t("back", lang), callback_data="set:limits"),
            ]]),
            parse_mode="HTML",
        )
        return

    if action == "limits_p2p":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            base_ccy = user.base_currency.value if user.base_currency else "USD"
        ack(callback)
        from app.bot.handlers.profile import fmt_usd_in_base
        from app.services import p2p_service as _p2p
        vol_min = await fmt_usd_in_base(_p2p.P2P_MIN_VOLUME_USD, base_ccy)
        vol_max = await fmt_usd_in_base(_p2p.P2P_MAX_VOLUME_USD, base_ccy)
        text = (
            f"<b>{t('settings.limits.p2p.title', lang)}</b>\n\n"
            + t("settings.limits.p2p.body", lang).format(
                vol_min=vol_min, vol_max=vol_max,
                buy_fee=f"{float(_p2p.P2P_BUY_FEE_PCT) * 100:g}%",
                sell_fee=f"{float(_p2p.P2P_SELL_FEE_PCT) * 100:g}%",
            )
        )
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t("back", lang), callback_data="set:limits"),
            ]]),
            parse_mode="HTML",
        )
        return

    if action == "fee_mode":
        new_mode = arg if arg in {"same", "ton"} else "same"
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            user.fee_payment_mode = new_mode
            await db.commit()
            lang = getattr(user, "language", "ru") or "ru"
            base_ccy = user.base_currency.value if user.base_currency else "USD"
        await callback.answer(t("saved", lang))
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=await _wallet_limits_body(lang, base_ccy),
            reply_markup=settings_limits_wallet_keyboard(lang=lang, mode=new_mode),
            parse_mode="HTML",
        )
        return

    if action == "tz":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            current = user.timezone
            lang = getattr(user, "language", "ru") or "ru"
        tz_show = html.escape(current or t("settings.tz_not_set", lang))
        ack(callback)
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=(
                f"<b>{t('settings.timezone', lang)}</b>\n"
                f"{t('settings.timezone_now', lang, tz=tz_show)}\n\n"
                f"{t('settings.tz_pick_hint', lang)}"
            ),
            reply_markup=settings_timezone_keyboard(current=current, lang=lang),
            parse_mode="HTML",
        )
        return

    if action == "tz_pick":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            user.timezone = arg
            await db.commit()
            lang = getattr(user, "language", "ru") or "ru"
        await callback.answer(t("saved", lang))
        await render_settings_menu(bot=bot, chat_id=chat_id, telegram_id=uid, username=uname)
        return

    if action == "tz_custom":
        _pending_tz_input[uid] = _time.time()
        async with SessionLocal() as db:
            u = await ledger.ensure_user(db, uid, uname)
            lang = getattr(u, "language", "ru") or "ru"
        ack(callback)
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t("settings.tz_input_prompt", lang),
            reply_markup=integrations_pending_keyboard(back_to="set:tz", lang=lang),
            parse_mode="HTML",
        )
        return

    if action == "lang":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            current = getattr(user, "language", "ru")
        ack(callback)
        _lc = current or "ru"
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"<b>{t('settings.language', _lc)}</b>\n\n{t.lang(_lc).SETTINGS_LANGUAGE_BODY}",
            reply_markup=settings_language_keyboard(current=current, lang=_lc),
            parse_mode="HTML",
        )
        return

    if action == "lang_pick":
        if arg not in {"en", "ru", "uk"}:
            ack(callback)
            return
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            user.language = arg
            await db.commit()
        from app.bot.main import invalidate_lang_cache
        invalidate_lang_cache(uid)  # чтобы t.KEY сразу подхватил новый язык
        await callback.answer(t("saved", arg))
        await render_settings_menu(bot=bot, chat_id=chat_id, telegram_id=uid, username=uname)
        return

    if action == "ccy":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            current = user.base_currency.value if user.base_currency else "UAH"
            lang = getattr(user, "language", "ru") or "ru"
        ack(callback)
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=(
                f"<b>{t('settings.currency', lang)}</b>\n\n"
                f"{t('settings.currency_hint', lang)}"
            ),
            reply_markup=settings_currency_keyboard(current=current, lang=lang),
            parse_mode="HTML",
        )
        return

    if action == "ccy_pick":
        try:
            ccy = Currency(arg)
        except ValueError:
            ack(callback)
            return
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            user.base_currency = ccy
            await db.commit()
            lang = getattr(user, "language", "ru") or "ru"
        await callback.answer(t("saved", lang))
        await render_settings_menu(bot=bot, chat_id=chat_id, telegram_id=uid, username=uname)
        return


@router.message(
    lambda m: bool(m.from_user and m.text and _is_tz_pending(m.from_user.id))
)
async def tz_text_input(message: Message) -> None:
    if not message.from_user or not message.text or not message.bot:
        return
    uid = message.from_user.id
    uname = message.from_user.username
    raw = message.text.strip()

    if not (_IANA_RE.match(raw) or _OFFSET_RE.match(raw)):
        async with SessionLocal() as db:
            u = await ledger.ensure_user(db, uid, uname)
            lang = getattr(u, "language", "ru") or "ru"
        await push_text_panel(
            bot=message.bot, chat_id=message.chat.id, user_id=uid,
            text=t("settings.tz_invalid", lang),
            reply_markup=integrations_pending_keyboard(back_to="set:tz", lang=lang),
            parse_mode="HTML",
        )
        return

    _clear_tz_pending(uid)
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, uname)
        user.timezone = raw[:64]
        await db.commit()
    await render_settings_menu(
        bot=message.bot, chat_id=message.chat.id,
        telegram_id=uid, username=uname,
    )
