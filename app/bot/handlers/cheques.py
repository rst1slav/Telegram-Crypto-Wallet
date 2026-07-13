"""
UI-обработчик чеков. Поток создания и страница активного чека.

Этап 1 (MVP): создать чек → ссылка → активация по deeplink → удаление.
Этапы 2-4 (описание/медиа/ограничения/inline) — будут добавлены отдельно.
"""

from __future__ import annotations

import html
import logging
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_UP

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery, ChosenInlineResult, InlineKeyboardButton,
    InlineKeyboardMarkup, InlineQueryResultArticle, InputTextMessageContent,
    LinkPreviewOptions, Message,
)

from app.bot import pending_state
from app.bot.panel import ack
from app.bot.panel import push_text_panel
from app.db.models import AccountType, ChequeStatus
from app.db.session import SessionLocal
from app.localization import t
from app.bot.emoji import coin_tg as _coin_tg
from app.i18n import display_ticker, fmt_amount, t
from app.services import cheque_service
from app.services.ledger_service import LedgerService

log = logging.getLogger(__name__)
_ledger = LedgerService()
router = Router(name="cheques")


_STABLE_SYMS = {"USDT", "USDC", "DAI", "BUSD", "TUSD", "USD"}


async def _compute_card_subtitle(
    amount, currency: str, *, base_ccy: str = "USD",
) -> str:
    """Считает «эквивалент в базовой валюте юзера» для подписи под суммой
    на чек-карточке. Поддерживает TON + основные стейблы; для прочих —
    пустая строка (выводим только основную сумму)."""
    from decimal import Decimal as _D
    sym = (currency or "").upper()
    amt = _D(str(amount))
    usd_val: _D | None = None
    if sym in _STABLE_SYMS:
        usd_val = amt
    elif sym == "TON":
        try:
            from app.services.ton_service import TonService
            p = await TonService().ton_price_usd()
            if p:
                usd_val = amt * _D(str(p))
        except Exception:
            usd_val = None
    if usd_val is None or usd_val <= 0:
        return ""
    base_ccy = (base_ccy or "USD").upper()
    if base_ccy == "USD":
        return f"≈ ${usd_val:.2f}"
    if base_ccy == "UAH":
        try:
            from app.services.fx_service import FxService
            async with SessionLocal() as _db:
                rate = await FxService().latest_uah_per_usd(_db)
            if rate:
                uah_val = usd_val * _D(str(rate))
                return f"≈ {uah_val:.2f} UAH"
        except Exception:
            pass
        return f"≈ ${usd_val:.2f}"
    return f"≈ ${usd_val:.2f}"


async def _send_payout_pending(bot, *, chat_id: int, topic_id: int | None) -> int | None:
    """Мгновенная заглушка «идёт получение» — показываем СРАЗУ при клике,
    пока бот шлёт выплату (execute_transfer блокирует несколько секунд).
    Возвращает message_id, чтобы потом заменить её карточкой «получили»."""
    kw = dict(chat_id=chat_id, text=t.CHQH_RECEIVING_SHORT, parse_mode="HTML")
    if topic_id:
        kw["message_thread_id"] = topic_id
    try:
        m = await bot.send_message(**kw)
        return m.message_id if m else None
    except Exception:
        return None


async def _delete_msg(bot, chat_id: int, message_id: int | None) -> None:
    if not message_id:
        return
    try:
        await bot.delete_message(chat_id, message_id)
    except Exception:
        pass


async def _send_payout_received_now(
    *, bot, chat_id: int, uid: int, amt, sym: str, topic_id: int | None,
    pending_message_id: int | None = None,
) -> None:
    """Показывает активатору карточку «получили» сразу после выплаты.

    Если передан `pending_message_id` (заглушка «⏳ Идёт получение…») —
    заменяем её in-place, иначе шлём новое сообщение. Scheduler для
    memo='cheque-payout' уведомление не дублирует."""
    from aiogram.types import LinkPreviewOptions
    from app.bot.cards import get_received_card_image_url
    base_ccy = "USD"
    try:
        async with SessionLocal() as _db:
            u = await _ledger.ensure_user(_db, uid, None)
            if u and u.base_currency:
                base_ccy = u.base_currency.value
    except Exception:
        pass
    try:
        subtitle = await _compute_card_subtitle(amt, sym, base_ccy=base_ccy)
    except Exception:
        subtitle = ""
    caption = t.CHQH_RECEIVED_CAPTION.format(amt=fmt_amount(amt), sym=display_ticker(sym))
    preview = None
    try:
        img_url = await get_received_card_image_url(
            amount=amt, currency=sym, base_label=subtitle,
        )
        if img_url:
            preview = LinkPreviewOptions(
                url=img_url, prefer_large_media=True, show_above_text=True,
            )
    except Exception:
        preview = None

    # 1. Если есть заглушка — пытаемся заменить её на месте (без второго соо).
    if pending_message_id:
        edit_kwargs = dict(
            chat_id=chat_id, message_id=pending_message_id,
            text=caption, parse_mode="HTML",
        )
        if preview is not None:
            edit_kwargs["link_preview_options"] = preview
        try:
            await bot.edit_message_text(**edit_kwargs)
            return
        except Exception as exc:
            log.warning("payout card edit failed (%r) — sending new", exc)
            await _delete_msg(bot, chat_id, pending_message_id)

    # 2. Иначе (или если edit упал) — новое сообщение.
    send_kwargs = dict(chat_id=chat_id, text=caption, parse_mode="HTML")
    if topic_id:
        send_kwargs["message_thread_id"] = topic_id
    if preview is not None:
        send_kwargs["link_preview_options"] = preview
    try:
        await bot.send_message(**send_kwargs)
    except Exception as exc:
        log.warning("instant payout card failed: %r", exc)
        send_kwargs.pop("link_preview_options", None)
        try:
            await bot.send_message(**send_kwargs)
        except Exception:
            pass


def _start_bg_cheque_payout(
    *, bot, chat_id: int, topic_id: int | None,
    payout_params: dict, cheque_id: int, activation_id: int,
) -> None:
    """Ставит выплату по чеку в очередь батч-флашера (#2): вместо отдельной
    транзы treasury→получатель на каждую активацию, флашер собирает их в ОДНУ
    batch-транзу (до 100 получателей). Карточка «получено» уже показана
    оптимистично. Провалы/зависания подхватывает reconcile_pending (ретрай
    поштучно, при giveup — откат слота + уведомление)."""
    cheque_service.enqueue_payout(activation_id=activation_id, **payout_params)


def _start_bg_cheque_funding(
    *, bot, chat_id: int, topic_id: int | None,
    fund_params: dict, cheque_id: int,
) -> None:
    """Фоновое фондирование чека (оптимистичный режим): ссылка уже показана,
    списание creator→treasury идёт фоном. При провале — отмена чека + сообщение."""
    import asyncio as _aio

    async def _bg() -> None:
        try:
            tx = await cheque_service.execute_cheque_funding(**fund_params)
            async with SessionLocal() as _db:
                await cheque_service.mark_cheque_funded(
                    _db, cheque_id=cheque_id, tx_hash=tx,
                )
        except Exception as exc:
            log.warning("cheque funding (bg) failed: %r — cancelling", exc)
            try:
                async with SessionLocal() as _db:
                    await cheque_service.cancel_unfunded_cheque(
                        _db, cheque_id=cheque_id,
                    )
            except Exception:
                log.exception("cancel_unfunded_cheque failed")
            ek = dict(
                chat_id=chat_id,
                text=t.CHQH_CREATE_FAILED,
            )
            if topic_id:
                ek["message_thread_id"] = topic_id
            try:
                await bot.send_message(**ek)
            except Exception:
                pass

    _aio.create_task(_bg())


@router.callback_query(F.data.startswith("cheque:"))
async def _cheque_router(callback: CallbackQuery) -> None:
    if not callback.bot:
        return
    await on_cheque_callback(callback, callback.bot)


@router.message(
    lambda m: bool(
        m.from_user
        and (m.photo or m.animation or m.video or m.document)
        and m.from_user.id in _pending_field
        and _pending_field.get(m.from_user.id, ("", 0))[0] == "media"
    )
)
async def _cheque_media_router(message: Message) -> None:
    if not message.bot or not message.from_user:
        return
    uid = message.from_user.id
    if not pending_state.fresh(uid):
        _cancel_pending(uid)
        pending_state.clear(uid)
        return
    kind, cid = _pending_field.get(uid, ("", 0))
    if kind != "media":
        return
    await _do_cheque_media(message)


@router.message(
    lambda m: bool(
        m.from_user
        and not m.text  # текстовые/ссылки/id ловит _cheque_text_router
        and m.from_user.id in _pending_field
        and _pending_field.get(m.from_user.id, ("", 0))[0] in ("channel_add", "boost_add")
        and (m.forward_from_chat or m.forward_from
             or m.photo or m.video or m.animation or m.document or m.caption)
    )
)
async def _cheque_channel_fwd_router(message: Message) -> None:
    """Пересланный пост канала (фото/видео с подписью) для проверки подписки —
    у него нет m.text, поэтому ловим отдельно и отдаём в общий обработчик."""
    if message.bot and message.from_user:
        uid = message.from_user.id
        if not pending_state.fresh(uid):
            _cancel_pending(uid)
            pending_state.clear(uid)
            return
        await maybe_handle_text(message, message.bot)


async def _do_cheque_media(message: Message) -> None:
    if not message.bot or not message.from_user:
        return
    uid = message.from_user.id
    kind, cid = _pending_field.get(uid, ("", 0))
    if kind != "media":
        return
    # Берём file_id у самого большого фото / GIF / видео / документа.
    file_id = None
    media_type = None
    if message.photo:
        file_id = message.photo[-1].file_id
        media_type = "photo"
    elif message.animation:
        file_id = message.animation.file_id
        media_type = "animation"
    elif message.video:
        file_id = message.video.file_id
        media_type = "video"
    elif message.document:
        file_id = message.document.file_id
        media_type = "document"
    if not file_id:
        return
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, message.from_user.username)
        cheque = await cheque_service.get_cheque_by_id(db, cid)
        if cheque and cheque.creator_user_id == user.id:
            cheque.media_file_id = file_id
            cheque.media_type = media_type
            await db.commit()
    _pending_field.pop(uid, None)
    await _try_delete(message)
    await render_cheque_page(
        bot=message.bot, chat_id=message.chat.id, uid=uid,
        uname=message.from_user.username, cheque_id=cid,
    )


@router.message(
    lambda m: bool(
        m.from_user and m.text and not m.text.startswith("/") and (
            m.from_user.id in _pending_text
            or m.from_user.id in _pending_field
        )
    )
)
async def _cheque_text_router(message: Message) -> None:
    if not message.bot:
        return
    uid = message.from_user.id
    # TTL-guard: если юзер вошёл в pending-state и забил, через 1 час
    # сбрасываем — иначе случайное соо съедается как канал/описание/пароль.
    from app.bot import pending_state
    if not pending_state.fresh(uid):
        _pending_text.pop(uid, None)
        _pending_field.pop(uid, None)
        pending_state.clear(uid)
        return
    log.info(
        "cheque text input: uid=%s step=%s field=%s text=%r",
        uid,
        _pending_text.get(uid),
        _pending_field.get(uid),
        (message.text or "")[:40],
    )
    await maybe_handle_text(message, message.bot)

# In-memory state машин создания чека (по uid).
#   _new_cheque[uid] = {"step": "coin"|"amount"|"activations"|"confirm",
#                       "symbol": "USDT", "unit_usd": Decimal, "amount": Decimal,
#                       "activations": int, "jetton_master": str,
#                       "jetton_decimals": int, "wallet_id": int}
_new_cheque: dict[int, dict] = {}
# uid → step, для которого ждём текстовый ввод (amount/activations/desc).
_pending_text: dict[int, str] = {}
# uid → cheque_id, для которого ждём описание/медиа.
_pending_field: dict[int, tuple[str, int]] = {}


def _set_pending_field(uid: int, value: tuple[str, int]) -> None:
    # Режимы ввода взаимоисключающие: новый сбрасывает прошлый (last wins),
    # иначе stale channel_add/description перехватывает ввод суммы и т.п.
    _pending_text.pop(uid, None)
    _pending_field[uid] = value
    pending_state.mark(uid)


def _set_pending_text(uid: int, value: str) -> None:
    _pending_field.pop(uid, None)
    _pending_text[uid] = value
    pending_state.mark(uid)
# uid → [(msg_id, currency_sym, amount_str)] — «⏳ Идёт получение…» месседжи,
# которые scheduler удалит перед отправкой настоящей deposit-card.
_pending_payout_msgs: dict[int, list[tuple[int, str, str]]] = {}
# uid → slug чека, для которого ждём пароль активации.
_pending_activation_slug: dict[int, str] = {}


def _cancel_pending(uid: int) -> None:
    """Снять все «жду сообщение» состояния чеков (навигация/команда)."""
    _pending_text.pop(uid, None)
    _pending_field.pop(uid, None)
    _pending_activation_slug.pop(uid, None)


pending_state.register_canceler(_cancel_pending)


# ---------------------------------------------------------------------------
# Cipher для seed (тот же, что в основной системе)
# ---------------------------------------------------------------------------

def _get_cipher():
    # Импорт ленивый чтобы не тянуть зависимости при импорте модуля.
    from app.bot.handlers.profile import _cipher
    return _cipher


# ---------------------------------------------------------------------------
# Entry point: "🔖 Чеки"
# ---------------------------------------------------------------------------

async def render_cheques_main(
    *, bot: Bot, chat_id: int, uid: int, uname: str | None,
    force_new: bool = False,
) -> None:
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        active = await cheque_service.list_active_cheques(db, user.id)

    text = (
        f"<b>{t('cheques.title', lang)}</b>\n\n"
        f"{t('cheques.intro', lang)}\n\n"
        f"<i>{t('cheques.inline_hint', lang)}</i>"
    )
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=t("cheques.create_btn", lang), callback_data="cheque:create")],
    ]
    if active:
        rows.append([
            InlineKeyboardButton(
                text=t("cheques.active_btn", lang).format(n=len(active)),
                callback_data="cheque:list",
            ),
        ])
    rows.append([InlineKeyboardButton(
        text=t("back", lang), callback_data=_back_target(),
    )])

    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
        force_new=force_new,
    )


# ---------------------------------------------------------------------------
# Step 1: выбор крипты (доступны те, на которых >= $0.2)
# ---------------------------------------------------------------------------

def _usable_amount(coin: dict) -> Decimal:
    """Сколько монеты реально можно положить в чек. Для TON фондирование
    (creator → treasury) платит газ сам юзер (спонсор докидывает газ только
    жетонам, см. send_service `is_jetton and allow_sponsor`), поэтому резерв
    вычитаем здесь — иначе UI предложит сумму, которую баланс-гейт отвергнет."""
    amt = coin.get("amount") or Decimal("0")
    if (coin.get("symbol") or "").upper() == "TON":
        amt = max(Decimal("0"), amt - cheque_service.TON_FUND_GAS)
    return amt


async def _render_pick_coin(
    *, bot: Bot, chat_id: int, uid: int, uname: str | None,
) -> None:
    from app.bot.handlers.profile import _fetch_wallet_coins, _current_wallet_idx
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        accounts = await _ledger.get_active_accounts_by_type(
            db, user.id, AccountType.TON_WALLET,
        )
    if not accounts:
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t("cheques.no_wallet", lang),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t("back", lang), callback_data="menu:checks"),
            ]]),
            parse_mode="HTML",
        )
        return

    # Топик = кошелёк: чек, создаваемый внутри топика, фондируется с кошелька
    # этого топика. Иначе — основной (is_favorite) или текущий по idx.
    from app.bot.panel import get_current_thread_id
    thread_id = get_current_thread_id()
    acc = None
    if thread_id:
        acc = next(
            (a for a in accounts if getattr(a, "topic_id", None) == thread_id),
            None,
        )
    if acc is None:
        primary = next((a for a in accounts if a.is_favorite), None)
        acc = primary or accounts[
            max(0, min(_current_wallet_idx.get(uid, 0), len(accounts) - 1))
        ]
    coins, ton_price = await _fetch_wallet_coins(acc)
    min_usd = cheque_service.MIN_ACTIVATION_USD

    available = []
    for c in coins:
        # Считаем по доступному остатку (за вычетом газ-резерва для TON), иначе
        # монета попадёт в список, а любой чек по ней упрётся в баланс-гейт.
        usable = _usable_amount(c)
        if usable <= 0:
            continue
        unit = c.get("unit_usd")
        usd_val = (usable * unit) if unit else c.get("usd_value")
        if usd_val is None or usd_val < min_usd:
            continue
        available.append(c)
    available.sort(key=lambda x: x.get("usd_value") or Decimal("0"), reverse=True)

    if not available:
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t("cheques.no_balance", lang).format(min_usd=min_usd),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t("back", lang), callback_data="menu:checks"),
            ]]),
            parse_mode="HTML",
        )
        return

    _new_cheque[uid] = {
        "step": "coin",
        "wallet_id": acc.id,
        "coins": {c["symbol"].upper(): c for c in available},
    }

    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for c in available[:12]:  # 3×4 = 12 на одной странице
        sym = c["symbol"].upper()
        row.append(InlineKeyboardButton(
            text=display_ticker(sym), callback_data=f"cheque:pick_coin:{sym}",
        ))
        if len(row) == 3:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text=t("back", lang), callback_data="menu:checks")])

    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=(
            f"<b>{t('cheques.pick_coin_title', lang)}</b>\n\n"
            f"{t('cheques.pick_coin_body', lang)}"
        ),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )


# ---------------------------------------------------------------------------
# Step 2: ввод суммы одной активации
# ---------------------------------------------------------------------------

async def _render_amount(
    *, bot: Bot, chat_id: int, uid: int, uname: str | None,
) -> None:
    state = _new_cheque.get(uid) or {}
    sym = state.get("symbol")
    coin = state.get("coin")
    if not sym or not coin:
        await render_cheques_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"

    unit_usd = coin.get("unit_usd") or Decimal("1")
    bal = _usable_amount(coin)
    min_usd = cheque_service.MIN_ACTIVATION_USD
    # min/max в валюте чека
    min_amt = (min_usd / unit_usd).quantize(Decimal("0.000001"), rounding=ROUND_UP)
    # max = доступный остаток; ROUND_DOWN, иначе предложим больше, чем есть
    max_amt = bal.quantize(Decimal("0.000001"), rounding=ROUND_DOWN)

    _set_pending_text(uid, "amount")

    text = (
        f"<b>{t('cheques.amount_title', lang)}</b>\n\n"
        + t("cheques.amount_body", lang).format(
            sym=f"<b>{display_ticker(sym)}</b>",
            min_amt=min_amt, min_usd=min_usd, sym_plain=display_ticker(sym),
            max_amt=max_amt, max_usd=(max_amt * unit_usd).quantize(Decimal('0.01')),
        )
    )
    rows = [
        [
            InlineKeyboardButton(
                text=t("cheques.btn_min", lang).format(amt=min_amt, sym=display_ticker(sym)),
                callback_data="cheque:amt_min",
            ),
            InlineKeyboardButton(
                text=t("cheques.btn_max", lang).format(amt=max_amt, sym=display_ticker(sym)),
                callback_data="cheque:amt_max",
            ),
        ],
        [InlineKeyboardButton(text=t("back", lang), callback_data="cheque:create")],
    ]
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )


# ---------------------------------------------------------------------------
# Step 3: количество активаций
# ---------------------------------------------------------------------------

async def _render_activations(
    *, bot: Bot, chat_id: int, uid: int, uname: str | None,
) -> None:
    state = _new_cheque.get(uid) or {}
    sym = state.get("symbol")
    coin = state.get("coin")
    amount = state.get("amount")
    if not sym or not coin or amount is None:
        await render_cheques_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"

    bal = coin["amount"]
    max_acts = int(bal // amount) if amount > 0 else 1
    if max_acts < 1:
        max_acts = 1
    unit_usd = coin.get("unit_usd") or Decimal("1")
    amount_usd = (amount * unit_usd).quantize(Decimal("0.01"))

    _set_pending_text(uid, "activations")

    text = (
        f"<b>{t('cheques.acts_title', lang)}</b>\n\n"
        + t("cheques.acts_body", lang).format(
            amt=amount, sym=display_ticker(sym), amt_usd=amount_usd,
        )
    )
    rows = [
        [
            InlineKeyboardButton(
                text=t("cheques.btn_one_act", lang),
                callback_data="cheque:acts_one",
            ),
            InlineKeyboardButton(
                text=t("cheques.btn_max_acts", lang).format(n=max_acts),
                callback_data="cheque:acts_max",
            ),
        ],
        [InlineKeyboardButton(text=t("back", lang), callback_data="cheque:back_amount")],
    ]
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )


# ---------------------------------------------------------------------------
# Step 4: confirm
# ---------------------------------------------------------------------------

async def _render_confirm(
    *, bot: Bot, chat_id: int, uid: int, uname: str | None,
) -> None:
    state = _new_cheque.get(uid) or {}
    sym = state.get("symbol")
    coin = state.get("coin")
    amount = state.get("amount")
    acts = state.get("activations")
    if not (sym and coin and amount and acts):
        await render_cheques_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"

    total = amount * acts
    unit_usd = coin.get("unit_usd") or Decimal("1")
    total_usd = (total * unit_usd).quantize(Decimal("0.01"))
    amount_usd = (amount * unit_usd).quantize(Decimal("0.01"))

    text = (
        f"<b>{t('cheques.title', lang)}</b>\n\n"
        + t("cheques.confirm_body", lang).format(
            total=fmt_amount(total), sym=display_ticker(sym), total_usd=total_usd,
            acts=acts, one_amt=fmt_amount(amount), one_usd=amount_usd,
        )
    )
    rows = [
        [
            InlineKeyboardButton(text=t("cheques.btn_create", lang), callback_data="cheque:do_create"),
            InlineKeyboardButton(text=t("cheques.btn_cancel", lang), callback_data="menu:checks"),
        ],
    ]
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )


# ---------------------------------------------------------------------------
# Страница активного чека
# ---------------------------------------------------------------------------

def _build_cheque_link(bot_username: str, slug: str) -> str:
    return f"https://t.me/{bot_username}?start=cheque_{slug}"


async def _render_cheque_create_error(
    *, bot: Bot, chat_id: int, uid: int, lang: str, error: str | None = None,
) -> None:
    body = html.escape((error or "").strip() or t.lang(lang).CHQH_ERROR)
    rows = [
        [InlineKeyboardButton(text=t("cheques.create_btn", lang), callback_data="cheque:create")],
        [InlineKeyboardButton(text=t("back", lang), callback_data="menu:checks")],
    ]
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=f"<b>{t.lang(lang).CHQH_ERROR}</b>\n\n{body}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
        disable_web_preview=True,
    )


async def _render_created_cheque_fallback(
    *, bot: Bot, chat_id: int, uid: int, lang: str, cheque_id: int,
) -> None:
    rows = [
        [InlineKeyboardButton(
            text=t("cheques.active_btn", lang).format(n=1),
            callback_data=f"cheque:open:{cheque_id}",
        )],
        [InlineKeyboardButton(text=t("back", lang), callback_data="menu:checks")],
    ]
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=f"<b>{t('cheques.title', lang)}</b>\n\n{t('cheques.creating_panel_sub', lang)}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
        disable_web_preview=True,
    )


def _back_target() -> str:
    """Куда вести back из cheques. В топике — на кошелёк топика; в корне — главное меню."""
    from app.bot.panel import get_current_thread_id
    if get_current_thread_id():
        return "crypto:refresh"
    return "menu:root"


async def render_cheque_page(
    *, bot: Bot, chat_id: int, uid: int, uname: str | None,
    cheque_id: int,
) -> None:
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        cheque = await cheque_service.get_cheque_by_id(db, cheque_id)
    if cheque is None or cheque.creator_user_id != user.id:
        await render_cheques_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    me = await bot.me()
    link = _build_cheque_link(me.username, cheque.slug)
    sym = cheque.currency
    disp = display_ticker(sym)  # TON → GRAM (отображение)
    one = cheque.amount_per_activation
    total = one * cheque.total_activations
    used = cheque.total_activations - cheque.remaining_activations
    is_multi = cheque.total_activations > 1
    title = t("cheques.page.title_multi" if is_multi else "cheques.page.title_single", lang)

    text_lines = [
        f"<b>🔖 {title}</b>",
        "",
        t("cheques.page.total_line", lang).format(total=fmt_amount(total), sym=disp),
        t("cheques.page.one_line", lang).format(one=fmt_amount(one), sym=disp),
        "",
        f"<b>{t('cheques.page.acts_line', lang).format(n=cheque.total_activations)}</b>",
        t("cheques.page.used_line", lang).format(n=used),
        t("cheques.page.left_line", lang).format(n=cheque.remaining_activations),
    ]
    if cheque.description:
        text_lines.append("")
        text_lines.append(f"💬 {html.escape(cheque.description)}")

    # Динамическое описание ограничений.
    if cheque.pinned_username:
        text_lines.append("")
        who = f"@{html.escape(cheque.pinned_username)}"
        text_lines.append(t("cheques.page.pin_line", lang).format(who=who))

    gates: list[str] = []
    if cheque.require_referral:
        gates.append(t("cheques.page.gate_referral", lang))
    if cheque.require_premium:
        gates.append(t("cheques.page.gate_premium", lang))
    channels = _cheque_sub_channels(cheque)
    if channels:
        names = "; ".join(c.get("name", str(c.get("id"))) for c in channels)
        gates.append(t("cheques.page.gate_subs", lang).format(channels=names))
    boost_channels = _cheque_boost_channels(cheque)
    if boost_channels:
        bnames = "; ".join(c.get("name", str(c.get("id"))) for c in boost_channels)
        gates.append(t("cheques_page_gate_boost", lang).format(channels=bnames))
    if gates:
        text_lines.append("")
        text_lines.append(
            t("cheques.page.gates_intro", lang) + " " + ", ".join(gates)
            + t("cheques_gates_outro", lang)
        )

    if cheque.password_hash:
        text_lines.append("")
        text_lines.append(t("cheques.page.password_line", lang))

    text_lines.extend([
        "",
        t("cheques.page.share_hint", lang),
        f"<tg-spoiler>{html.escape(link)}</tg-spoiler>",
        "",
        f"⚠️ {t('cheques.page.warning', lang)}",
    ])
    text = "\n".join(text_lines)

    desc_btn_text = (
        t("cheques.page.btn_add_desc", lang) if not cheque.description
        else t("cheques.page.btn_edit_desc", lang)
    )
    media_btn_text = (
        t("cheques.page.btn_media", lang) if not cheque.media_file_id
        else t("cheques.page.btn_media_edit", lang)
    )
    rows = [
        # Поделиться чеком: открываем chat picker и подставляем
        # инлайн-запрос «share <slug>» — наш inline handler сразу
        # отдаст готовый share-результат с картинкой+кнопкой.
        [InlineKeyboardButton(
            text=t("cheques.page.btn_share", lang),
            switch_inline_query=f"share {cheque.slug}",
        )],
        [
            InlineKeyboardButton(text=desc_btn_text, callback_data=f"cheque:add_desc:{cheque.id}"),
            InlineKeyboardButton(text=media_btn_text, callback_data=f"cheque:media_menu:{cheque.id}"),
        ],
    ]
    # «Закрепить за пользователем» — только для одно-активационных чеков.
    if cheque.total_activations == 1:
        rows.append([InlineKeyboardButton(
            text=t("cheques.page.btn_pin", lang),
            callback_data=f"cheque:pin_menu:{cheque.id}",
        )])
    rows.extend([
        [InlineKeyboardButton(
            text=t("cheques.page.btn_limits", lang),
            callback_data=f"cheque:limits:{cheque.id}",
        )],
        [InlineKeyboardButton(
            text=t("cheques.page.btn_delete", lang),
            callback_data=f"cheque:del_ask:{cheque.id}",
        )],
        [InlineKeyboardButton(text=t("back", lang), callback_data="menu:checks")],
    ])
    markup = InlineKeyboardMarkup(inline_keyboard=rows)

    # Картинка для предпросмотра:
    #   • если юзер загрузил своё медиа → шлём через нужный send_-метод
    #     (photo / animation / video / document), caption = page text.
    #     Старый panel-anchor удаляем — типы media не editable между
    #     собой (photo↔animation), проще пересоздать.
    #   • иначе → авто-карточка с суммой через link_preview.
    if cheque.media_file_id:
        try:
            from app.bot.panel import (
                get_panel_id, set_panel_id, get_current_thread_id,
            )
            thread_key = get_current_thread_id() or 0
            old_mid = get_panel_id(chat_id, uid, thread_key)
            if old_mid:
                try:
                    await bot.delete_message(chat_id, old_mid)
                except Exception:
                    pass
            caption = text[:1024]
            common = dict(
                caption=caption, reply_markup=markup, parse_mode="HTML",
            )
            if thread_key:
                common["message_thread_id"] = thread_key
            mt = (cheque.media_type or "photo").lower()
            if mt == "animation":
                sent = await bot.send_animation(
                    chat_id, cheque.media_file_id, **common,
                )
            elif mt == "video":
                sent = await bot.send_video(
                    chat_id, cheque.media_file_id, **common,
                )
            elif mt == "document":
                sent = await bot.send_document(
                    chat_id, cheque.media_file_id, **common,
                )
            else:
                sent = await bot.send_photo(
                    chat_id, cheque.media_file_id, **common,
                )
            if sent and sent.message_id:
                set_panel_id(chat_id, uid, sent.message_id, thread_key)
            return
        except Exception as exc:
            log.warning(
                "media panel failed for cheque %s: %r — falling back to text",
                cheque.id, exc,
            )

    # Картинку НЕ ждём: если она уже в кэше — берём сразу; иначе показываем
    # страницу мгновенно без превью и дорисовываем картинку фоном (edit).
    from aiogram.types import LinkPreviewOptions
    from app.bot.cards import (
        get_received_card_image_url, peek_received_card_image_url,
    )
    _sub = ""
    image_url = None
    try:
        _sub = await _compute_card_subtitle(
            one, sym, base_ccy=(getattr(user, "base_currency", None).value
                                if getattr(user, "base_currency", None) else "USD"),
        )
        image_url = peek_received_card_image_url(
            amount=one, currency=sym, base_label=_sub,
        )
    except Exception as exc:
        log.warning("cheque card peek failed: %r", exc)

    link_preview = (
        LinkPreviewOptions(url=image_url, prefer_large_media=True, show_above_text=True)
        if image_url else None
    )

    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=markup,
        parse_mode="HTML",
        disable_web_preview=link_preview is None,
        link_preview_options=link_preview,
    )

    # Картинки ещё нет в кэше → рендерим/заливаем фоном и дорисовываем превью.
    if image_url is None:
        from app.bot.panel import get_panel_id, get_current_thread_id
        _thread_key = get_current_thread_id() or 0

        async def _fill_card_image() -> None:
            try:
                url = await get_received_card_image_url(
                    amount=one, currency=sym, base_label=_sub,
                )
                if not url:
                    return
                mid = get_panel_id(chat_id, uid, _thread_key)
                if not mid:
                    return
                await bot.edit_message_text(
                    chat_id=chat_id, message_id=mid, text=text,
                    reply_markup=markup, parse_mode="HTML",
                    link_preview_options=LinkPreviewOptions(
                        url=url, prefer_large_media=True, show_above_text=True,
                    ),
                )
            except Exception as exc:
                log.warning("cheque card bg-fill failed: %r", exc)

        import asyncio as _aio
        _aio.create_task(_fill_card_image())


def _yes_no(lang: str, v: bool) -> str:
    return t("cheques.limits.yes" if v else "cheques.limits.no", lang)


def _on_off(lang: str, v: bool) -> str:
    return t("cheques.limits.on" if v else "cheques.limits.off", lang)


def _cheque_sub_channels(cheque: "cheque_service.Cheque") -> list[dict]:
    """Парсит sub_channels_json → [{id, name}]."""
    import json
    raw = cheque.sub_channels_json or ""
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            return [d for d in data if isinstance(d, dict) and "id" in d]
    except Exception:
        pass
    return []


def _save_sub_channels(cheque, channels: list[dict]) -> None:
    import json
    cheque.sub_channels_json = json.dumps(channels, ensure_ascii=False)


def _cheque_boost_channels(cheque: "cheque_service.Cheque") -> list[dict]:
    """Парсит boost_channels_json → [{id, name}]."""
    import json
    raw = getattr(cheque, "boost_channels_json", None) or ""
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            return [d for d in data if isinstance(d, dict) and "id" in d]
    except Exception:
        pass
    return []


def _save_boost_channels(cheque, channels: list[dict]) -> None:
    import json
    cheque.boost_channels_json = json.dumps(channels, ensure_ascii=False)


def _boost_link(ch_id: int, username: str | None) -> str:
    """Ссылка «забустить» канал/группу: публичный → ?boost, приватный → ?c=<id>."""
    if username:
        return f"https://t.me/{username}?boost"
    raw = str(ch_id)
    if raw.startswith("-100"):
        raw = raw[4:]
    else:
        raw = raw.lstrip("-")
    return f"https://t.me/boost?c={raw}"


async def _render_limits(
    *, bot: Bot, chat_id: int, uid: int, uname: str | None, cheque_id: int,
) -> None:
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        cheque = await cheque_service.get_cheque_by_id(db, cheque_id)
    if cheque is None or cheque.creator_user_id != user.id:
        await render_cheques_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    is_multi = cheque.total_activations > 1
    title = t(
        "cheques.page.title_multi" if is_multi else "cheques.page.title_single",
        lang,
    )
    channels = _cheque_sub_channels(cheque)
    boost_channels = _cheque_boost_channels(cheque)

    rows = [
        [InlineKeyboardButton(
            text=t("cheques.limits.btn_premium", lang).format(
                state=_yes_no(lang, cheque.require_premium),
            ),
            callback_data=f"cheque:lim_toggle:{cheque_id}:premium",
        )],
        [InlineKeyboardButton(
            text=t("cheques.limits.btn_referral", lang).format(
                state=_yes_no(lang, cheque.require_referral),
            ),
            callback_data=f"cheque:lim_toggle:{cheque_id}:referral",
        )],
        [InlineKeyboardButton(
            text=t("cheques.limits.btn_password", lang).format(
                state=_on_off(lang, bool(cheque.password_hash)),
            ),
            callback_data=f"cheque:lim_pw_menu:{cheque_id}",
        )],
        [InlineKeyboardButton(
            text=t("cheques.limits.btn_channels", lang).format(
                state=_on_off(lang, bool(channels)),
            ),
            callback_data=f"cheque:lim_subs_menu:{cheque_id}",
        )],
        [InlineKeyboardButton(
            text=t("cheques_limits_btn_boost", lang).format(
                state=_yes_no(lang, bool(boost_channels)),
            ),
            callback_data=f"cheque:lim_boost_menu:{cheque_id}",
        )],
        [InlineKeyboardButton(
            text=t("back", lang), callback_data=f"cheque:open:{cheque_id}",
        )],
    ]
    text = f"<b>🔖 {title}</b>\n\n" + t("cheques.limits.body", lang)
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )


async def _render_rating_menu(
    *, bot: Bot, chat_id: int, uid: int, uname: str | None, cheque_id: int,
) -> None:
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        cheque = await cheque_service.get_cheque_by_id(db, cheque_id)
    if cheque is None or cheque.creator_user_id != user.id:
        return
    is_multi = cheque.total_activations > 1
    title = t("cheques.page.title_multi" if is_multi else "cheques.page.title_single", lang)
    rating_options = [1, 5, 10, 20, 30, 40, 50, 60, 70]
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for v in rating_options:
        row.append(InlineKeyboardButton(
            text=f"{v}+", callback_data=f"cheque:lim_rating:{cheque_id}:{v}",
            style="success" if cheque.rating_threshold == v else None,
        ))
        if len(row) == 3:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(
        text=t("cheques.limits.btn_rating_off", lang),
        callback_data=f"cheque:lim_rating:{cheque_id}:0",
        style="success" if cheque.rating_threshold <= 0 else None,
    )])
    rows.append([InlineKeyboardButton(
        text=t("back", lang), callback_data=f"cheque:limits:{cheque_id}",
    )])
    text = f"<b>🔖 {title}</b>\n\n" + t("cheques.rating.body", lang)
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )


async def _render_password_menu(
    *, bot: Bot, chat_id: int, uid: int, uname: str | None, cheque_id: int,
) -> None:
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        cheque = await cheque_service.get_cheque_by_id(db, cheque_id)
    if cheque is None or cheque.creator_user_id != user.id:
        return
    is_multi = cheque.total_activations > 1
    title = t("cheques.page.title_multi" if is_multi else "cheques.page.title_single", lang)
    _set_pending_field(uid, ("password", cheque_id))
    rows = []
    if cheque.password_hash:
        rows.append([InlineKeyboardButton(
            text=t("cheques.password.btn_delete", lang),
            callback_data=f"cheque:pw_clear:{cheque_id}",
        )])
    rows.append([InlineKeyboardButton(
        text=t("back", lang), callback_data=f"cheque:limits:{cheque_id}",
    )])
    text = f"<b>🔖 {title}</b>\n\n" + t("cheques.password.body", lang)
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )


async def _render_pin_menu(
    *, bot: Bot, chat_id: int, uid: int, uname: str | None, cheque_id: int,
) -> None:
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        cheque = await cheque_service.get_cheque_by_id(db, cheque_id)
    if cheque is None or cheque.creator_user_id != user.id:
        return
    is_multi = cheque.total_activations > 1
    title = t("cheques.page.title_multi" if is_multi else "cheques.page.title_single", lang)
    _set_pending_field(uid, ("pin", cheque_id))
    rows = []
    if cheque.pinned_username:
        rows.append([InlineKeyboardButton(
            text=t("cheques.pin.btn_clear", lang),
            callback_data=f"cheque:pin_clear:{cheque_id}",
        )])
    rows.append([InlineKeyboardButton(
        text=t("back", lang), callback_data=f"cheque:open:{cheque_id}",
    )])
    text = f"<b>🔖 {title}</b>\n\n" + t("cheques.pin.body", lang)
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )


async def _render_media_menu(
    *, bot: Bot, chat_id: int, uid: int, uname: str | None, cheque_id: int,
) -> None:
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        cheque = await cheque_service.get_cheque_by_id(db, cheque_id)
    if cheque is None or cheque.creator_user_id != user.id:
        return
    is_multi = cheque.total_activations > 1
    title = t("cheques.page.title_multi" if is_multi else "cheques.page.title_single", lang)
    _set_pending_field(uid, ("media", cheque_id))
    rows = []
    if cheque.media_file_id:
        rows.append([InlineKeyboardButton(
            text=t("cheques.media.btn_clear", lang),
            callback_data=f"cheque:media_clear:{cheque_id}",
        )])
    rows.append([InlineKeyboardButton(
        text=t("back", lang), callback_data=f"cheque:open:{cheque_id}",
    )])
    text = f"<b>🔖 {title}</b>\n\n" + t("cheques.media.body", lang)
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )


async def _render_subs_menu(
    *, bot: Bot, chat_id: int, uid: int, uname: str | None, cheque_id: int,
    added_name: str | None = None,
) -> None:
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        cheque = await cheque_service.get_cheque_by_id(db, cheque_id)
    if cheque is None or cheque.creator_user_id != user.id:
        return
    is_multi = cheque.total_activations > 1
    title = t("cheques.page.title_multi" if is_multi else "cheques.page.title_single", lang)
    channels = _cheque_sub_channels(cheque)
    rows: list[list[InlineKeyboardButton]] = []
    # Тоггл: слать ли ссылку на канал неподписавшимся.
    send_link = bool(getattr(cheque, "sub_send_link", True))
    rows.append([InlineKeyboardButton(
        text=t.CHQH_SEND_LINK_TOGGLE.format(state=(t.CHEQUES_LIMITS_YES if send_link else t.CHEQUES_LIMITS_NO)),
        callback_data=f"cheque:sub_link_toggle:{cheque_id}",
    )])
    for ch in channels:
        row = [
            InlineKeyboardButton(
                text=ch.get("name", str(ch.get("id"))),
                callback_data=f"cheque:sub_open:{cheque_id}:{ch.get('id')}",
            ),
            InlineKeyboardButton(
                text="🗑",
                callback_data=f"cheque:sub_del:{cheque_id}:{ch.get('id')}",
            ),
        ]
        rows.append(row)
    # Текстовый ввод (forward / ссылка / username / id) активен пока
    # не достигнут лимит. Отдельной кнопки «Добавить» нет — инструкция
    # есть в теле сообщения.
    if len(channels) < 5:
        _set_pending_field(uid, ("channel_add", cheque_id))
    rows.append([InlineKeyboardButton(
        text=t("back", lang), callback_data=f"cheque:limits:{cheque_id}",
    )])
    head = ""
    if added_name:
        head = t("cheques_channel_added", lang).format(name=html.escape(added_name)) + "\n\n"
    text = head + f"<b>🔖 {title}</b>\n\n" + t("cheques.channels.body", lang)
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML", disable_web_preview=True,
    )


async def _render_boost_menu(
    *, bot: Bot, chat_id: int, uid: int, uname: str | None, cheque_id: int,
    added_name: str | None = None,
) -> None:
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        cheque = await cheque_service.get_cheque_by_id(db, cheque_id)
    if cheque is None or cheque.creator_user_id != user.id:
        return
    is_multi = cheque.total_activations > 1
    title = t("cheques.page.title_multi" if is_multi else "cheques.page.title_single", lang)
    channels = _cheque_boost_channels(cheque)
    rows: list[list[InlineKeyboardButton]] = []
    for ch in channels:
        rows.append([
            InlineKeyboardButton(
                text=ch.get("name", str(ch.get("id"))),
                callback_data=f"cheque:boost_open:{cheque_id}:{ch.get('id')}",
            ),
            InlineKeyboardButton(
                text="🗑",
                callback_data=f"cheque:boost_del:{cheque_id}:{ch.get('id')}",
            ),
        ])
    # Текстовый ввод (forward / ссылка / username / id) активен пока не лимит.
    if len(channels) < 5:
        _set_pending_field(uid, ("boost_add", cheque_id))
    rows.append([InlineKeyboardButton(
        text=t("back", lang), callback_data=f"cheque:limits:{cheque_id}",
    )])
    head = ""
    if added_name:
        head = t("cheques_channel_added", lang).format(name=html.escape(added_name)) + "\n\n"
    text = head + f"<b>🔖 {title}</b>\n\n" + t("cheques_boost_body", lang)
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML", disable_web_preview=True,
    )


async def maybe_consume_bot_added(event) -> bool:
    """Авто-подхват канала/группы для чека при добавлении бота админом.

    Если юзер прямо сейчас на экране «Проверка подписки» / «Только бустерам»
    (есть свежий _pending_field channel_add|boost_add) — добавляем чат, куда
    добавили бота, прямо в чек, без ручного пересыла. Возвращает True, если
    событие обработано (тогда subscriptions.on_bot_membership его не трогает).
    """
    actor = getattr(event, "from_user", None)
    if actor is None or getattr(actor, "is_bot", False):
        return False
    field = _pending_field.get(actor.id)
    if not field or field[0] not in ("channel_add", "boost_add"):
        return False
    if not pending_state.fresh(actor.id):
        return False
    # Бот должен стать именно администратором (для бустов это обязательно).
    new_status = getattr(getattr(event, "new_chat_member", None), "status", None)
    new_status = getattr(new_status, "value", None) or str(new_status or "")
    if new_status != "administrator":
        return False
    chat = getattr(event, "chat", None)
    if chat is None:
        return False
    chat_type = getattr(getattr(chat, "type", None), "value", None) or str(getattr(chat, "type", "") or "")
    if chat_type not in {"channel", "group", "supergroup"}:
        return False

    kind, cid = field
    bot = event.bot
    uid = actor.id
    uname = actor.username
    ch_id = chat.id
    ch_name = getattr(chat, "title", None) or getattr(chat, "username", None) or str(ch_id)
    ch_username = getattr(chat, "username", None)

    added: str | None = None
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        cheque = await cheque_service.get_cheque_by_id(db, cid)
        if cheque is None or cheque.creator_user_id != user.id:
            return False
        if kind == "boost_add":
            channels = _cheque_boost_channels(cheque)
            if len(channels) < 5 and not any(c.get("id") == ch_id for c in channels):
                entry = {"id": ch_id, "name": ch_name, "boost_link": _boost_link(ch_id, ch_username)}
                if ch_username:
                    entry["username"] = ch_username
                channels.append(entry)
                _save_boost_channels(cheque, channels)
                await db.commit()
                added = ch_name
        else:  # channel_add (проверка подписки)
            channels = _cheque_sub_channels(cheque)
            if len(channels) < 5 and not any(c.get("id") == ch_id for c in channels):
                ch_link = f"https://t.me/{ch_username}" if ch_username else None
                if not ch_link:
                    try:
                        inv = await bot.create_chat_invite_link(ch_id)
                        ch_link = getattr(inv, "invite_link", None)
                    except Exception as exc:
                        log.info("auto-add: invite link gen failed %r", exc)
                entry = {"id": ch_id, "name": ch_name}
                if ch_username:
                    entry["username"] = ch_username
                if ch_link:
                    entry["link"] = ch_link
                channels.append(entry)
                _save_sub_channels(cheque, channels)
                await db.commit()
                added = ch_name

    _pending_field.pop(uid, None)
    try:
        if kind == "boost_add":
            await _render_boost_menu(bot=bot, chat_id=uid, uid=uid, uname=uname, cheque_id=cid, added_name=added)
        else:
            await _render_subs_menu(bot=bot, chat_id=uid, uid=uid, uname=uname, cheque_id=cid, added_name=added)
    except Exception as exc:
        log.info("auto-add: render menu failed (user must /start?) %r", exc)
    return True


async def render_active_list(
    *, bot: Bot, chat_id: int, uid: int, uname: str | None,
) -> None:
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        cheques = await cheque_service.list_active_cheques(db, user.id)

    text = (
        f"<b>{t('cheques.list_title', lang)}</b>\n\n"
        + t("cheques.list_body", lang)
    )
    rows: list[list[InlineKeyboardButton]] = []
    for c in cheques:
        used = c.total_activations - c.remaining_activations
        label = (
            f"{fmt_amount(c.amount_per_activation)} {c.currency} · "
            f"{used}/{c.total_activations}"
        )
        rows.append([InlineKeyboardButton(
            text=label, callback_data=f"cheque:open:{c.id}",
        )])
    rows.append([InlineKeyboardButton(text=t("back", lang), callback_data="menu:checks")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )


# ---------------------------------------------------------------------------
# Главный callback-роутер
# ---------------------------------------------------------------------------

async def on_cheque_callback(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.data:
        return
    action = callback.data.removeprefix("cheque:")
    uid = callback.from_user.id
    uname = callback.from_user.username
    chat_id = callback.message.chat.id if callback.message else uid

    try:
        ack(callback)
    except TelegramBadRequest:
        pass

    if action == "create":
        _pending_text.pop(uid, None)
        await _render_pick_coin(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "list":
        await render_active_list(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("pick_coin:"):
        sym = action.split(":", 1)[1].upper()
        state = _new_cheque.setdefault(uid, {})
        coin = state.get("coins", {}).get(sym)
        if not coin:
            await _render_pick_coin(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        state["symbol"] = sym
        state["coin"] = coin
        await _render_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action in ("amt_min", "amt_max"):
        state = _new_cheque.get(uid) or {}
        coin = state.get("coin")
        if not coin:
            await render_cheques_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        unit_usd = coin.get("unit_usd") or Decimal("1")
        if action == "amt_min":
            amt = (cheque_service.MIN_ACTIVATION_USD / unit_usd).quantize(
                Decimal("0.000001"), rounding=ROUND_UP,
            )
        else:
            # ROUND_DOWN: округление вверх дало бы сумму больше баланса и
            # ложный «недостаточно средств» на баланс-гейте при создании.
            amt = _usable_amount(coin).quantize(
                Decimal("0.000001"), rounding=ROUND_DOWN,
            )
        state["amount"] = amt
        _pending_text.pop(uid, None)
        await _render_activations(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action in ("acts_one", "acts_max"):
        state = _new_cheque.get(uid) or {}
        coin = state.get("coin"); amount = state.get("amount")
        if not coin or amount is None:
            await render_cheques_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        if action == "acts_one":
            state["activations"] = 1
        else:
            # Для TON оставляем газ на фондирование, чтобы сумма×активации не
            # съела весь баланс (иначе баланс-гейт даст ложный отказ).
            state["activations"] = max(1, int(_usable_amount(coin) // amount))
        _pending_text.pop(uid, None)
        await _render_confirm(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "back_amount":
        _pending_text.pop(uid, None)
        await _render_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "do_create":
        await _do_create(bot=bot, callback=callback, uid=uid, uname=uname,
                         chat_id=chat_id)
        return

    if action.startswith("open:"):
        try:
            cid = int(action.split(":", 1)[1])
        except ValueError:
            return
        await render_cheque_page(
            bot=bot, chat_id=chat_id, uid=uid, uname=uname, cheque_id=cid,
        )
        return

    if action.startswith("del_ask:"):
        try:
            cid = int(action.split(":", 1)[1])
        except ValueError:
            return
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=(
                f"<b>{t('cheques.delete_ask_title', lang)}</b>\n\n"
                + t("cheques.delete_ask_body", lang)
            ),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text=t("cheques.btn_delete_yes", lang),
                    callback_data=f"cheque:del_yes:{cid}",
                ),
                InlineKeyboardButton(
                    text=t("cheques.btn_delete_no", lang),
                    callback_data=f"cheque:open:{cid}",
                ),
            ]]),
            parse_mode="HTML",
        )
        return

    if action.startswith("del_yes:"):
        try:
            cid = int(action.split(":", 1)[1])
        except ValueError:
            return
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
        # Полная панель «⏳ Удаляем чек…» — заменяет текущий экран.
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"<b>{t('cheques.deleting_panel', lang)}</b>\n\n"
                 + t('cheques.deleting_panel_sub', lang),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
            parse_mode="HTML",
        )
        # Serialize per cheque: a double-tap on "delete" must not refund the
        # remaining balance twice (status flips to CANCELLED only after the
        # on-chain refund).
        from app.services.keyed_lock import keyed_lock
        async with keyed_lock(f"cheque_cancel:{cid}"), SessionLocal() as db:
            try:
                cheque, refund, tx = await cheque_service.cancel_cheque(
                    db, cheque_id=cid, owner=user,
                )
            except cheque_service.ChequeError as exc:
                try:
                    await callback.answer(str(exc), show_alert=True)
                except TelegramBadRequest:
                    pass
                return
        await render_cheques_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    # ----- Ограничения -----
    if action.startswith("limits:"):
        try:
            cid = int(action.split(":", 1)[1])
        except ValueError:
            return
        await _render_limits(bot=bot, chat_id=chat_id, uid=uid, uname=uname, cheque_id=cid)
        return

    if action.startswith("lim_toggle:"):
        parts = action.split(":")
        if len(parts) < 3:
            return
        try:
            cid = int(parts[1])
        except ValueError:
            return
        field = parts[2]
        if field not in {"premium", "referral"}:
            return
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            cheque = await cheque_service.get_cheque_by_id(db, cid)
            if cheque is None or cheque.creator_user_id != user.id:
                return
            if field == "premium":
                cheque.require_premium = not bool(cheque.require_premium)
            elif field == "referral":
                cheque.require_referral = not bool(cheque.require_referral)
            await db.commit()
        await _render_limits(bot=bot, chat_id=chat_id, uid=uid, uname=uname, cheque_id=cid)
        return

    if action.startswith("lim_rating_menu:"):
        try:
            cid = int(action.split(":", 1)[1])
        except ValueError:
            return
        await _render_rating_menu(bot=bot, chat_id=chat_id, uid=uid, uname=uname, cheque_id=cid)
        return

    if action.startswith("lim_rating:"):
        parts = action.split(":")
        if len(parts) < 3:
            return
        try:
            cid = int(parts[1]); new_threshold = int(parts[2])
        except ValueError:
            return
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            cheque = await cheque_service.get_cheque_by_id(db, cid)
            if cheque is None or cheque.creator_user_id != user.id:
                return
            cheque.rating_threshold = max(0, new_threshold)
            await db.commit()
        await _render_rating_menu(bot=bot, chat_id=chat_id, uid=uid, uname=uname, cheque_id=cid)
        return

    if action.startswith("lim_pw_menu:"):
        try:
            cid = int(action.split(":", 1)[1])
        except ValueError:
            return
        await _render_password_menu(bot=bot, chat_id=chat_id, uid=uid, uname=uname, cheque_id=cid)
        return

    if action.startswith("pw_clear:"):
        try:
            cid = int(action.split(":", 1)[1])
        except ValueError:
            return
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            cheque = await cheque_service.get_cheque_by_id(db, cid)
            if cheque and cheque.creator_user_id == user.id:
                cheque.password_hash = None
                await db.commit()
        await _render_password_menu(bot=bot, chat_id=chat_id, uid=uid, uname=uname, cheque_id=cid)
        return

    if action.startswith("lim_subs_menu:"):
        try:
            cid = int(action.split(":", 1)[1])
        except ValueError:
            return
        await _render_subs_menu(bot=bot, chat_id=chat_id, uid=uid, uname=uname, cheque_id=cid)
        return

    if action.startswith("sub_del:"):
        # cheque:sub_del:<cid>:<channel_id>
        parts = action.split(":")
        if len(parts) < 3:
            return
        try:
            cid = int(parts[1]); ch_id = int(parts[2])
        except ValueError:
            return
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            cheque = await cheque_service.get_cheque_by_id(db, cid)
            if cheque and cheque.creator_user_id == user.id:
                channels = [c for c in _cheque_sub_channels(cheque) if c.get("id") != ch_id]
                _save_sub_channels(cheque, channels)
                await db.commit()
        await _render_subs_menu(bot=bot, chat_id=chat_id, uid=uid, uname=uname, cheque_id=cid)
        return

    if action.startswith("sub_link_toggle:"):
        try:
            cid = int(action.split(":")[1])
        except (ValueError, IndexError):
            return
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            cheque = await cheque_service.get_cheque_by_id(db, cid)
            if cheque and cheque.creator_user_id == user.id:
                cheque.sub_send_link = not bool(getattr(cheque, "sub_send_link", True))
                await db.commit()
        await _render_subs_menu(bot=bot, chat_id=chat_id, uid=uid, uname=uname, cheque_id=cid)
        return

    if action.startswith("sub_add_hint:") or action.startswith("sub_open:"):
        # Просто перерисовываем меню (sub_open пока nothing-extra, заглушка).
        try:
            cid = int(action.split(":")[1])
        except (ValueError, IndexError):
            return
        await _render_subs_menu(bot=bot, chat_id=chat_id, uid=uid, uname=uname, cheque_id=cid)
        return

    # ----- Проверка бустов -----
    if action.startswith("lim_boost_menu:"):
        try:
            cid = int(action.split(":", 1)[1])
        except ValueError:
            return
        await _render_boost_menu(bot=bot, chat_id=chat_id, uid=uid, uname=uname, cheque_id=cid)
        return

    if action.startswith("boost_del:"):
        # cheque:boost_del:<cid>:<channel_id>
        parts = action.split(":")
        if len(parts) < 3:
            return
        try:
            cid = int(parts[1]); ch_id = int(parts[2])
        except ValueError:
            return
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            cheque = await cheque_service.get_cheque_by_id(db, cid)
            if cheque and cheque.creator_user_id == user.id:
                channels = [c for c in _cheque_boost_channels(cheque) if c.get("id") != ch_id]
                _save_boost_channels(cheque, channels)
                await db.commit()
        await _render_boost_menu(bot=bot, chat_id=chat_id, uid=uid, uname=uname, cheque_id=cid)
        return

    if action.startswith("boost_open:"):
        # Заглушка: перерисовываем меню.
        try:
            cid = int(action.split(":")[1])
        except (ValueError, IndexError):
            return
        await _render_boost_menu(bot=bot, chat_id=chat_id, uid=uid, uname=uname, cheque_id=cid)
        return

    # Закрепить чек за пользователем.
    if action.startswith("pin_menu:"):
        try:
            cid = int(action.split(":", 1)[1])
        except ValueError:
            return
        await _render_pin_menu(bot=bot, chat_id=chat_id, uid=uid, uname=uname, cheque_id=cid)
        return

    if action.startswith("pin_clear:"):
        try:
            cid = int(action.split(":", 1)[1])
        except ValueError:
            return
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            cheque = await cheque_service.get_cheque_by_id(db, cid)
            if cheque and cheque.creator_user_id == user.id:
                cheque.pinned_username = None
                await db.commit()
        await render_cheque_page(
            bot=bot, chat_id=chat_id, uid=uid, uname=uname, cheque_id=cid,
        )
        return

    # Медиа.
    if action.startswith("media_menu:"):
        try:
            cid = int(action.split(":", 1)[1])
        except ValueError:
            return
        await _render_media_menu(bot=bot, chat_id=chat_id, uid=uid, uname=uname, cheque_id=cid)
        return

    if action.startswith("media_clear:"):
        try:
            cid = int(action.split(":", 1)[1])
        except ValueError:
            return
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            cheque = await cheque_service.get_cheque_by_id(db, cid)
            if cheque and cheque.creator_user_id == user.id:
                cheque.media_file_id = None
                await db.commit()
        await render_cheque_page(
            bot=bot, chat_id=chat_id, uid=uid, uname=uname, cheque_id=cid,
        )
        return

    # Добавить / редактировать описание чека.
    if action.startswith("add_desc:"):
        try:
            cid = int(action.split(":", 1)[1])
        except ValueError:
            return
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            cheque = await cheque_service.get_cheque_by_id(db, cid)
        if cheque is None or cheque.creator_user_id != user.id:
            return
        is_multi = cheque.total_activations > 1
        title = t(
            "cheques.page.title_multi" if is_multi else "cheques.page.title_single",
            lang,
        )
        _set_pending_field(uid, ("description", cid))
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"<b>🔖 {title}</b>\n\n" + t("cheques.add_desc_body", lang),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text=t("back", lang),
                    callback_data=f"cheque:open:{cid}",
                ),
            ]]),
            parse_mode="HTML",
        )
        return


async def _do_create(
    *, bot: Bot, callback: CallbackQuery, uid: int, uname: str | None,
    chat_id: int,
) -> None:
    state = _new_cheque.get(uid) or {}
    sym = state.get("symbol")
    coin = state.get("coin")
    amount = state.get("amount")
    acts = state.get("activations")
    wallet_id = state.get("wallet_id")
    if not (sym and coin and amount and acts and wallet_id):
        await render_cheques_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    cipher = _get_cipher()
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        account = await _ledger.get_account_by_id(db, user.id, wallet_id)
        if not account or not account.encrypted_secret:
            await _render_cheque_create_error(
                bot=bot, chat_id=chat_id, uid=uid, lang=lang,
                error=t("cheques.no_seed", lang),
            )
            _cancel_pending(uid)
            pending_state.clear(uid)
            try:
                await callback.answer(t("cheques.no_seed", lang), show_alert=True)
            except TelegramBadRequest:
                pass
            return
        try:
            seed = cipher.decrypt(account.encrypted_secret)
        except Exception:
            await _render_cheque_create_error(
                bot=bot, chat_id=chat_id, uid=uid, lang=lang,
                error=t("cheques.seed_decrypt_err", lang),
            )
            _cancel_pending(uid)
            pending_state.clear(uid)
            try:
                await callback.answer(t("cheques.seed_decrypt_err", lang), show_alert=True)
            except TelegramBadRequest:
                pass
            return

        log.info(
            "cheque create: uid=%s sym=%s amt=%s × %s from=%s",
            uid, sym, amount, acts, account.external_ref,
        )
        # Баланс проверяется единым гейтом внутри create_cheque_record
        # (raise ChequeError → перехват ниже покажет «недостаточно средств»).
        # Заменяем экран на «⏳ Создаём чек…» — on-chain ~5-10с.
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"<b>{t('cheques.creating_panel', lang)}</b>\n\n"
                 + t('cheques.creating_panel_sub', lang),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
            parse_mode="HTML",
        )
        # Карточку не греем заранее: render_cheque_page показывает страницу
        # мгновенно и дорисовывает картинку фоном (см. _fill_card_image).
        _creator_topic_id = getattr(account, "topic_id", None)
        try:
            cheque, _fund_params = await cheque_service.create_cheque_record(
                db, user=user, source_account=account, source_seed=seed,
                currency=sym, amount_per_activation=amount,
                total_activations=int(acts),
                jetton_master=coin.get("master_address") or None,
                jetton_decimals=coin.get("decimals"),
                creator_topic_id=_creator_topic_id,
            )
            _cheque_id = cheque.id
        except cheque_service.ChequeError as exc:
            log.exception("cheque create failed: %r", exc)
            err_text = str(exc)
            await _render_cheque_create_error(
                bot=bot, chat_id=chat_id, uid=uid, lang=lang,
                error=err_text or t.lang(lang).CHQH_ERROR,
            )
            _cancel_pending(uid)
            pending_state.clear(uid)
            try:
                await callback.answer(
                    f"❌ {err_text}" if err_text else t.CHQH_ERROR,
                    show_alert=True,
                )
            except TelegramBadRequest:
                pass
            return
        except Exception as exc:
            log.exception("cheque create unexpected error: %r", exc)
            await _render_cheque_create_error(
                bot=bot, chat_id=chat_id, uid=uid, lang=lang,
                error=t.lang(lang).CHQH_ERROR,
            )
            _cancel_pending(uid)
            pending_state.clear(uid)
            try:
                await callback.answer(f"❌ {exc!r}"[:180], show_alert=True)
            except TelegramBadRequest:
                pass
            return

    _new_cheque.pop(uid, None)
    _pending_text.pop(uid, None)
    pending_state.clear(uid)
    # Показываем готовый чек СРАЗУ (оптимистично), а списание creator→treasury
    # делаем фоном. При провале фондирования — отменяем чек + сообщаем.
    _start_bg_cheque_funding(
        bot=bot, chat_id=chat_id, topic_id=_creator_topic_id,
        fund_params=_fund_params, cheque_id=_cheque_id,
    )
    try:
        import asyncio as _aio
        await _aio.wait_for(
            render_cheque_page(
                bot=bot, chat_id=chat_id, uid=uid, uname=uname,
                cheque_id=_cheque_id,
            ),
            timeout=15,
        )
    except Exception as exc:
        log.exception("cheque page render failed after create: %r", exc)
        await _render_created_cheque_fallback(
            bot=bot, chat_id=chat_id, uid=uid, lang=lang, cheque_id=_cheque_id,
        )


# ---------------------------------------------------------------------------
# Текстовый ввод (sum / activations)
# ---------------------------------------------------------------------------

async def _try_delete(message: Message) -> None:
    """Удаляет сообщение юзера — игнорируем ошибки (нет прав / уже удалено)."""
    try:
        await message.delete()
    except Exception:
        pass


async def _primary_topic_id(user_internal_id: int) -> int | None:
    """Возвращает topic_id основного (is_favorite=True) TON-кошелька юзера."""
    from sqlalchemy import select as _select
    from app.db.models import Account as _Account, AccountType as _AT
    async with SessionLocal() as db:
        primary = (
            await db.execute(
                _select(_Account).where(
                    _Account.user_id == user_internal_id,
                    _Account.account_type == _AT.TON_WALLET,
                    _Account.is_active.is_(True),
                    _Account.is_favorite.is_(True),
                ).limit(1)
            )
        ).scalar_one_or_none()
        if primary is None:
            primary = (
                await db.execute(
                    _select(_Account).where(
                        _Account.user_id == user_internal_id,
                        _Account.account_type == _AT.TON_WALLET,
                        _Account.is_active.is_(True),
                    ).order_by(_Account.id.asc()).limit(1)
                )
            ).scalar_one_or_none()
    return getattr(primary, "topic_id", None) if primary else None


async def _resolve_activation_recipient(db, user, thread_id: int | None):
    """Кошелёк-получатель выплаты по чеку с учётом топика, где активируют.

    • В топике уже есть кошелёк → он.
    • В топике кошелька нет → создаём новый кошелёк в ЭТОМ топике (раньше деньги
      молча уходили в чужой favorite-кошелёк — «хз куда»).
    • Вне топика → favorite / первый активный; если кошельков нет вообще —
      создаём (чтобы выплата никогда не уходила в никуда).
    Возвращает Account или None при сбое создания.
    """
    from sqlalchemy import select as _select
    from app.db.models import Account as _Account
    from app.bot.handlers.profile import create_wallet_for_topic

    if thread_id:
        acc = await _ledger.get_account_by_topic(db, user.id, thread_id)
        if acc:
            return acc
        return await create_wallet_for_topic(db, user.id, thread_id)

    acc = (await db.execute(
        _select(_Account).where(
            _Account.user_id == user.id,
            _Account.account_type == AccountType.TON_WALLET,
            _Account.is_active.is_(True),
            _Account.is_favorite.is_(True),
        ).limit(1)
    )).scalar_one_or_none()
    if acc is None:
        acc = (await db.execute(
            _select(_Account).where(
                _Account.user_id == user.id,
                _Account.account_type == AccountType.TON_WALLET,
                _Account.is_active.is_(True),
            ).order_by(_Account.id.asc()).limit(1)
        )).scalar_one_or_none()
    if acc is not None:
        return acc
    # Совсем нет кошельков → создаём (favorite, без топика).
    return await create_wallet_for_topic(db, user.id, None, make_favorite=True)


async def maybe_handle_text(message: Message, bot: Bot) -> bool:
    """Returns True if message was consumed by cheque flow."""
    uid = message.from_user.id
    # caption — для пересланных постов канала (фото/видео с подписью).
    raw = (message.text or message.caption or "").strip()
    fwd_chat = getattr(message, "forward_from_chat", None)

    # Описание / пароль / закрепление / канал — отдельная очередь.
    # channel_add принимаем и без текста, если это форвард из чата.
    field = _pending_field.get(uid)
    if field and (raw or (field[0] in ("channel_add", "boost_add") and fwd_chat)):
        kind, cid = field
        if kind == "description":
            if len(raw) > cheque_service.MAX_DESCRIPTION_LEN:
                await message.reply(
                    t.CHQH_DESC_TOO_LONG.format(n=cheque_service.MAX_DESCRIPTION_LEN)
                )
                return True
            async with SessionLocal() as db:
                user = await _ledger.ensure_user(db, uid, message.from_user.username)
                cheque = await cheque_service.get_cheque_by_id(db, cid)
                if cheque and cheque.creator_user_id == user.id:
                    cheque.description = raw
                    await db.commit()
            _pending_field.pop(uid, None)
            await _try_delete(message)
            await render_cheque_page(
                bot=bot, chat_id=message.chat.id, uid=uid,
                uname=message.from_user.username, cheque_id=cid,
            )
            return True

        if kind == "password":
            from app.i18n import t as _t
            async with SessionLocal() as _db:
                _u = await _ledger.ensure_user(_db, uid, message.from_user.username)
                _lang = getattr(_u, "language", "ru") or "ru"
            if len(raw) > 500:
                await message.reply(_t("cheques.password.too_long", _lang))
                return True
            import hashlib
            password_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            async with SessionLocal() as db:
                user = await _ledger.ensure_user(db, uid, message.from_user.username)
                cheque = await cheque_service.get_cheque_by_id(db, cid)
                if cheque and cheque.creator_user_id == user.id:
                    cheque.password_hash = password_hash
                    await db.commit()
            _pending_field.pop(uid, None)
            await _try_delete(message)
            await _render_password_menu(
                bot=bot, chat_id=message.chat.id, uid=uid,
                uname=message.from_user.username, cheque_id=cid,
            )
            return True

        if kind == "pin":
            uname_in = raw.lstrip("@").strip().lower()
            # Поддерживаем forward — берём from_user.username из forward_origin.
            fwd = getattr(message, "forward_from", None)
            if fwd and getattr(fwd, "username", None):
                uname_in = fwd.username.lower()
            if not uname_in or " " in uname_in or "@" in uname_in:
                async with SessionLocal() as _db:
                    _u = await _ledger.ensure_user(_db, uid, message.from_user.username)
                    _lang = getattr(_u, "language", "ru") or "ru"
                await message.reply(t("cheques.pin.invalid", _lang))
                return True
            async with SessionLocal() as db:
                user = await _ledger.ensure_user(db, uid, message.from_user.username)
                cheque = await cheque_service.get_cheque_by_id(db, cid)
                if cheque and cheque.creator_user_id == user.id:
                    cheque.pinned_username = uname_in
                    await db.commit()
            _pending_field.pop(uid, None)
            await _try_delete(message)
            await render_cheque_page(
                bot=bot, chat_id=message.chat.id, uid=uid,
                uname=message.from_user.username, cheque_id=cid,
            )
            return True

        if kind == "activate_pw":
            slug = _pending_activation_slug.pop(uid, None)
            _pending_field.pop(uid, None)
            if not slug:
                return True
            is_premium = bool(getattr(message.from_user, "is_premium", False))
            from app.bot.panel import get_current_thread_id as _gct
            _thread = _gct() or None
            async with SessionLocal() as db:
                user = await _ledger.ensure_user(db, uid, message.from_user.username)
                lang = getattr(user, "language", "ru") or "ru"
                # Получатель: кошелёк топика (создаётся, если в топике его нет).
                _recipient = await _resolve_activation_recipient(db, user, _thread)
                _recipient_id = _recipient.id if _recipient else None
                activator_topic_id_pw = getattr(_recipient, "topic_id", None) if _recipient else None
            # Заглушка «⏳ Идёт получение…» — сразу, до блокирующей выплаты.
            pending_id = await _send_payout_pending(
                bot, chat_id=message.chat.id, topic_id=activator_topic_id_pw,
            )
            # Serialize reservations per cheque: two parallel activations must
            # not both pass the remaining-count / already-activated checks.
            from app.services.keyed_lock import keyed_lock
            async with keyed_lock(f"cheque:{slug}"), SessionLocal() as db:
                user = await _ledger.ensure_user(db, uid, message.from_user.username)
                _rec = await _ledger.get_account_by_id(db, user.id, _recipient_id) if _recipient_id else None
                try:
                    cheque, activation, recipient, _payout_params = await cheque_service.reserve_activation(
                        db, slug=slug, activator=user, is_premium=is_premium,
                        activator_username=message.from_user.username,
                        password_attempt=raw, bot=bot, recipient_account=_rec,
                    )
                    _cheque_id = cheque.id
                    _activation_id = activation.id
                except cheque_service.ChequeError as exc:
                    await _delete_msg(bot, message.chat.id, pending_id)
                    if str(exc) == t.SVC_CHQ_WRONG_PASSWORD:
                        await message.reply(t("cheques.password.wrong", lang))
                    else:
                        await message.reply(f"❌ {exc}")
                    return True
            # Активация прошла — заменяем заглушку карточкой сразу (оптимистично),
            # выплату делаем фоном (scheduler не дублирует, memo='cheque-payout').
            sym = cheque.currency
            amt = cheque.amount_per_activation
            await _send_payout_received_now(
                bot=bot, chat_id=message.chat.id, uid=uid,
                amt=amt, sym=sym, topic_id=activator_topic_id_pw,
                pending_message_id=pending_id,
            )
            _start_bg_cheque_payout(
                bot=bot, chat_id=message.chat.id, topic_id=activator_topic_id_pw,
                payout_params=_payout_params, cheque_id=_cheque_id,
                activation_id=_activation_id,
            )
            await _try_delete(message)
            return True

        if kind == "channel_add":
            async with SessionLocal() as _db:
                _u = await _ledger.ensure_user(_db, uid, message.from_user.username)
                _lang = getattr(_u, "language", "ru") or "ru"

            # Резолвим источник: forward из канала / публичная ссылка /
            # @username / id. Юзеры (forward_from вместо forward_from_chat)
            # сразу отклоняем — чек привязывается ТОЛЬКО к каналам/группам.
            fwd_chat = getattr(message, "forward_from_chat", None)
            fwd_user = getattr(message, "forward_from", None)
            if fwd_user and not fwd_chat:
                await message.reply(t("cheques.channels.not_chat", _lang))
                return True

            chat_obj = None
            if fwd_chat:
                chat_obj = fwd_chat
            else:
                token = raw.split("/")[-1].lstrip("@").strip()
                try:
                    if token.lstrip("-").isdigit():
                        chat_obj = await bot.get_chat(int(token))
                    else:
                        chat_obj = await bot.get_chat(f"@{token}")
                except Exception as exc:
                    log.info("channel add: get_chat failed %r", exc)
                    chat_obj = None

            if not chat_obj:
                await message.reply(t("cheques.channels.invalid", _lang))
                return True

            # Тип должен быть channel/group/supergroup.
            chat_type = getattr(chat_obj, "type", None)
            chat_type_value = getattr(chat_type, "value", None) or str(chat_type or "")
            if chat_type_value not in {"channel", "group", "supergroup"}:
                await message.reply(t("cheques.channels.not_chat", _lang))
                return True

            # Бот должен быть участником/админом — иначе get_chat_member для
            # активатора провалится и юзеру скажут «подпишитесь» при том что
            # бот не сможет проверить. Лучше отказать сразу.
            try:
                me = await bot.me()
                bot_member = await bot.get_chat_member(chat_obj.id, me.id)
                bot_status = getattr(bot_member, "status", None)
                bot_status_value = getattr(bot_status, "value", None) or str(bot_status or "")
                if bot_status_value in {"left", "kicked"}:
                    await message.reply(t("cheques.channels.not_member", _lang))
                    return True
            except Exception as exc:
                log.info("channel add: bot membership check failed %r", exc)
                await message.reply(t("cheques.channels.not_member", _lang))
                return True

            ch_id = chat_obj.id
            ch_name = getattr(chat_obj, "title", None) or getattr(chat_obj, "username", None) or str(ch_id)
            ch_username = getattr(chat_obj, "username", None)
            # Ссылка для неподписавшихся: публичный username → t.me/<user>,
            # иначе пробуем сгенерить invite-ссылку (бот должен быть админом
            # с правом приглашать). Сохраняем, чтобы не дёргать API каждый раз.
            ch_link = None
            if ch_username:
                ch_link = f"https://t.me/{ch_username}"
            else:
                try:
                    inv = await bot.create_chat_invite_link(ch_id)
                    ch_link = getattr(inv, "invite_link", None)
                except Exception as exc:
                    log.info("channel add: invite link gen failed %r", exc)
            async with SessionLocal() as db:
                user = await _ledger.ensure_user(db, uid, message.from_user.username)
                cheque = await cheque_service.get_cheque_by_id(db, cid)
                if cheque and cheque.creator_user_id == user.id:
                    channels = _cheque_sub_channels(cheque)
                    if len(channels) >= 5:
                        await message.reply(t("cheques.channels.limit", _lang))
                        return True
                    if not any(c.get("id") == ch_id for c in channels):
                        entry = {"id": ch_id, "name": ch_name}
                        if ch_username:
                            entry["username"] = ch_username
                        if ch_link:
                            entry["link"] = ch_link
                        channels.append(entry)
                        _save_sub_channels(cheque, channels)
                        await db.commit()
            _pending_field.pop(uid, None)
            await _try_delete(message)
            await _render_subs_menu(
                bot=bot, chat_id=message.chat.id, uid=uid,
                uname=message.from_user.username, cheque_id=cid, added_name=ch_name,
            )
            return True

        if kind == "boost_add":
            async with SessionLocal() as _db:
                _u = await _ledger.ensure_user(_db, uid, message.from_user.username)
                _lang = getattr(_u, "language", "ru") or "ru"

            fwd_chat = getattr(message, "forward_from_chat", None)
            fwd_user = getattr(message, "forward_from", None)
            if fwd_user and not fwd_chat:
                await message.reply(t("cheques.channels.not_chat", _lang))
                return True

            chat_obj = None
            if fwd_chat:
                chat_obj = fwd_chat
            else:
                token = raw.split("/")[-1].lstrip("@").strip()
                try:
                    if token.lstrip("-").isdigit():
                        chat_obj = await bot.get_chat(int(token))
                    else:
                        chat_obj = await bot.get_chat(f"@{token}")
                except Exception as exc:
                    log.info("boost add: get_chat failed %r", exc)
                    chat_obj = None

            if not chat_obj:
                await message.reply(t("cheques.channels.invalid", _lang))
                return True

            chat_type = getattr(chat_obj, "type", None)
            chat_type_value = getattr(chat_type, "value", None) or str(chat_type or "")
            if chat_type_value not in {"channel", "group", "supergroup"}:
                await message.reply(t("cheques.channels.not_chat", _lang))
                return True

            # Для get_user_chat_boosts бот ДОЛЖЕН быть админом канала/группы.
            try:
                me = await bot.me()
                bot_member = await bot.get_chat_member(chat_obj.id, me.id)
                bot_status = getattr(bot_member, "status", None)
                bot_status_value = getattr(bot_status, "value", None) or str(bot_status or "")
                if bot_status_value != "administrator":
                    await message.reply(t("cheques_boost_not_admin", _lang))
                    return True
            except Exception as exc:
                log.info("boost add: bot admin check failed %r", exc)
                await message.reply(t("cheques_boost_not_admin", _lang))
                return True

            ch_id = chat_obj.id
            ch_name = getattr(chat_obj, "title", None) or getattr(chat_obj, "username", None) or str(ch_id)
            ch_username = getattr(chat_obj, "username", None)
            ch_blink = _boost_link(ch_id, ch_username)
            async with SessionLocal() as db:
                user = await _ledger.ensure_user(db, uid, message.from_user.username)
                cheque = await cheque_service.get_cheque_by_id(db, cid)
                if cheque and cheque.creator_user_id == user.id:
                    channels = _cheque_boost_channels(cheque)
                    if len(channels) >= 5:
                        await message.reply(t("cheques.channels.limit", _lang))
                        return True
                    if not any(c.get("id") == ch_id for c in channels):
                        entry = {"id": ch_id, "name": ch_name, "boost_link": ch_blink}
                        if ch_username:
                            entry["username"] = ch_username
                        channels.append(entry)
                        _save_boost_channels(cheque, channels)
                        await db.commit()
            _pending_field.pop(uid, None)
            await _try_delete(message)
            await _render_boost_menu(
                bot=bot, chat_id=message.chat.id, uid=uid,
                uname=message.from_user.username, cheque_id=cid, added_name=ch_name,
            )
            return True

    step = _pending_text.get(uid)
    if not step:
        return False
    if not raw:
        return False
    state = _new_cheque.get(uid) or {}
    coin = state.get("coin")
    if not coin:
        return False

    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, message.from_user.username)
        lang = getattr(user, "language", "ru") or "ru"

    if step == "amount":
        try:
            val = Decimal(raw.replace(",", "."))
        except (InvalidOperation, ValueError):
            await message.reply(t("cheques.parse_err", lang))
            return True
        unit_usd = coin.get("unit_usd") or Decimal("1")
        min_amt = cheque_service.MIN_ACTIVATION_USD / unit_usd
        if val < min_amt:
            await message.reply(
                t("cheques.amount_too_small", lang).format(
                    min_amt=min_amt.quantize(Decimal("0.000001")),
                    sym=state.get("symbol", ""),
                )
            )
            return True
        if val > coin["amount"]:
            await message.reply(
                t("cheques.amount_too_big", lang).format(
                    max_amt=coin["amount"].quantize(Decimal("0.000001")),
                    sym=state.get("symbol", ""),
                )
            )
            return True
        state["amount"] = val.quantize(Decimal("0.000001"))
        _pending_text.pop(uid, None)
        await _try_delete(message)
        await _render_activations(
            bot=bot, chat_id=message.chat.id, uid=uid,
            uname=message.from_user.username,
        )
        return True

    if step == "activations":
        try:
            val = int(raw)
        except ValueError:
            await message.reply(t("cheques.parse_err", lang))
            return True
        if val < 1:
            await message.reply(t("cheques.acts_too_small", lang))
            return True
        amount = state.get("amount")
        max_acts = int(coin["amount"] // amount) if amount else 1
        if val > max_acts:
            await message.reply(
                t("cheques.acts_too_big", lang).format(n=max_acts)
            )
            return True
        state["activations"] = val
        _pending_text.pop(uid, None)
        await _try_delete(message)
        await _render_confirm(
            bot=bot, chat_id=message.chat.id, uid=uid,
            uname=message.from_user.username,
        )
        return True

    return False


# ---------------------------------------------------------------------------
# Активация по deeplink (/start cheque_<slug>)
# ---------------------------------------------------------------------------

async def handle_deeplink_activation(
    *, bot: Bot, message: Message, slug: str,
) -> None:
    uid = message.from_user.id
    uname = message.from_user.username
    full_name = (
        (message.from_user.first_name or "")
        + (" " + message.from_user.last_name if message.from_user.last_name else "")
    ).strip() or (uname or f"user{uid}")

    is_premium = bool(getattr(message.from_user, "is_premium", False))
    from app.bot.panel import get_current_thread_id as _gct
    _thread = _gct() or None
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        _base_ccy_pw = user.base_currency.value if user.base_currency else "USD"
        _ch_pre = await cheque_service.get_cheque_by_slug(db, slug)
        _pw_amt = _ch_pre.amount_per_activation if _ch_pre else None
        _pw_sym = _ch_pre.currency if _ch_pre else None
        # Получатель: кошелёк топика, где активируют (создаётся, если его нет),
        # иначе favorite. Деньги и уведомления идут в этот топик. Кошелёк
        # создаём только для живого чека — чтобы дохлые/дубль-ссылки не плодили
        # пустые кошельки (на ошибке reserve покажет нормальный текст).
        _recipient_id = None
        activator_topic_id = _thread
        if _ch_pre and _ch_pre.status == ChequeStatus.ACTIVE and _ch_pre.remaining_activations > 0:
            _recipient = await _resolve_activation_recipient(db, user, _thread)
            _recipient_id = _recipient.id if _recipient else None
            activator_topic_id = (
                getattr(_recipient, "topic_id", None) if _recipient else _thread
            )
    # Заглушка «⏳ Идёт получение…» — сразу при переходе по ссылке, до
    # блокирующего execute_transfer (он и держал 5-10с).
    pending_id = await _send_payout_pending(
        bot, chat_id=message.chat.id, topic_id=activator_topic_id,
    )
    # Прогреваем карточку «получили» параллельно с выплатой, чтобы замена
    # заглушки на карточку была мгновенной (под базовую валюту активатора).
    if _pw_amt and _pw_sym:
        async def _prewarm_recv_card() -> None:
            try:
                from app.bot.cards import get_received_card_image_url as _gcc
                _s = await _compute_card_subtitle(_pw_amt, _pw_sym, base_ccy=_base_ccy_pw)
                await _gcc(amount=_pw_amt, currency=_pw_sym, base_label=_s)
            except Exception:
                pass
        import asyncio as _aio
        _aio.create_task(_prewarm_recv_card())
    # Serialize reservations per cheque (see password path above).
    from app.services.keyed_lock import keyed_lock
    async with keyed_lock(f"cheque:{slug}"), SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        _rec = await _ledger.get_account_by_id(db, user.id, _recipient_id) if _recipient_id else None
        try:
            cheque, activation, recipient, _payout_params = await cheque_service.reserve_activation(
                db, slug=slug, activator=user, is_premium=is_premium,
                activator_username=uname, bot=bot, recipient_account=_rec,
            )
            _cheque_id = cheque.id
            _activation_id = activation.id
        except cheque_service.ChequeError as exc:
            await _delete_msg(bot, message.chat.id, pending_id)
            if str(exc) == "__PASSWORD_REQUIRED__":
                _set_pending_field(uid, ("activate_pw", 0))
                _pending_activation_slug[uid] = slug
                kwargs = dict(
                    chat_id=message.chat.id,
                    text=t("cheques.password.prompt", lang),
                )
                if activator_topic_id:
                    kwargs["message_thread_id"] = activator_topic_id
                try:
                    await bot.send_message(**kwargs)
                except Exception:
                    await message.reply(t("cheques.password.prompt", lang))
                return
            # parse_mode HTML — в тексте подписки могут быть ссылки <a href>.
            await message.reply(
                f"❌ {exc}", parse_mode="HTML", disable_web_page_preview=True,
            )
            return

    sym = cheque.currency
    amt = cheque.amount_per_activation

    # Подмена кнопки на inline-сообщении чека: «Получить N COIN» →
    # «✅ Получено: N COIN». Делаем только когда чек исчерпан (DEPLETED) —
    # иначе остальные люди в чате не смогут активировать оставшиеся слоты.
    #
    # Важно: используем edit_message_text, а не edit_message_reply_markup —
    # последний на inline-сообщениях стабильно ловит MESSAGE_ID_INVALID,
    # хотя сразу после chosen_inline_result edit_message_text работает.
    # Эндпоинты разные, и у markup-only варианта есть баг в этом сценарии.
    if cheque.inline_message_id and cheque.status == ChequeStatus.DEPLETED:
        try:
            amt_str_short = str(fmt_amount(amt))
            # Текст «получено» собираем сами, чтобы единственным API-вызовом
            # обновить и body, и кнопку. Сохраняем форму оригинала
            # (мультичек / именной / обычный).
            _disp_sym = display_ticker(sym)
            if cheque.pinned_username:
                done_text = t.CHQH_DONE_PINNED.format(amt=amt_str_short, sym=_disp_sym, username=cheque.pinned_username)
            elif cheque.total_activations > 1:
                done_text = t.CHQH_DONE_MULTI.format(amt=amt_str_short, sym=_disp_sym, acts=cheque.total_activations)
            else:
                done_text = t.CHQH_DONE_SINGLE.format(amt=amt_str_short, sym=_disp_sym)
            if cheque.description:
                done_text += f"\n\n💬 {html.escape(cheque.description)}"
            me = await bot.me()
            success_kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text=t.CHQH_DONE_BTN.format(amt=amt_str_short, sym=_disp_sym),
                    url=f"https://t.me/{me.username}",
                ),
            ]])
            # Сохраняем link-preview карточки. Иначе edit_message_text без
            # link_preview_options отключает превью → картинка исчезает.
            edit_kwargs = dict(
                inline_message_id=cheque.inline_message_id,
                text=done_text,
                reply_markup=success_kb,
                parse_mode="HTML",
            )
            try:
                from app.bot.cards import get_received_card_image_url
                from app.db.models import User as _User
                from sqlalchemy import select as _sel
                _creator_base_ccy = "USD"
                async with SessionLocal() as _db3:
                    _creator = (
                        await _db3.execute(
                            _sel(_User).where(_User.id == cheque.creator_user_id).limit(1)
                        )
                    ).scalar_one_or_none()
                if _creator and _creator.base_currency:
                    _creator_base_ccy = _creator.base_currency.value
                _sub = await _compute_card_subtitle(
                    amt, sym, base_ccy=_creator_base_ccy,
                )
                _img_url = await get_received_card_image_url(
                    amount=amt, currency=sym, base_label=_sub,
                )
                if _img_url:
                    from aiogram.types import LinkPreviewOptions
                    edit_kwargs["link_preview_options"] = LinkPreviewOptions(
                        url=_img_url, prefer_large_media=True, show_above_text=True,
                    )
            except Exception:
                pass
            await bot.edit_message_text(**edit_kwargs)
            log.info(
                "cheque %s: edited inline message → success",
                cheque.slug,
            )
        except Exception as exc_edit:
            log.warning(
                "cheque %s: edit inline message failed: %r",
                cheque.slug, exc_edit,
            )

    # Карточку «получили» показываем СРАЗУ (оптимистично) — заменяем заглушку.
    await _send_payout_received_now(
        bot=bot, chat_id=message.chat.id, uid=uid,
        amt=amt, sym=sym, topic_id=activator_topic_id,
        pending_message_id=pending_id,
    )

    # А саму выплату treasury→получатель делаем ФОНОМ — юзер уже не ждёт.
    # При провале откатываем слот и сообщаем (scheduler не дублирует).
    _start_bg_cheque_payout(
        bot=bot, chat_id=message.chat.id, topic_id=activator_topic_id,
        payout_params=_payout_params, cheque_id=_cheque_id,
        activation_id=_activation_id,
    )

    # Уведомляем автора чека — в тот же топик, откуда чек был создан.
    try:
        async with SessionLocal() as db:
            from sqlalchemy import select
            from app.db.models import User as _U
            creator = (
                await db.execute(
                    select(_U).where(_U.id == cheque.creator_user_id)
                )
            ).scalar_one_or_none()
            _send_ok, _silent = True, False
            if creator:
                from app.services import notification_service as _notif
                _send_ok, _silent = await _notif.resolve(
                    db, creator.id, "cheque_activations",
                )
        if creator and _send_ok:
            # Display name (без @) с вшитой ссылкой на профиль — выглядит
            # как имя в Telegram, при клике открывается профиль активатора.
            who = (
                f'<a href="tg://user?id={uid}">'
                f'{html.escape(full_name)}</a>'
            )
            kwargs = dict(
                chat_id=creator.telegram_id,
                text=t("cheques.creator_notify", lang).format(
                    who=who, amt=fmt_amount(amt), sym=display_ticker(sym),
                    ico=_coin_tg(sym, "💵"),
                ),
                parse_mode="HTML",
                disable_web_page_preview=True,
                disable_notification=_silent,
            )
            if cheque.creator_topic_id:
                kwargs["message_thread_id"] = cheque.creator_topic_id
            try:
                await bot.send_message(**kwargs)
            except Exception as inner:
                # Топик мог быть удалён — fallback в корень.
                log.warning(
                    "creator notify to topic %s failed (%s), falling back",
                    cheque.creator_topic_id, inner,
                )
                kwargs.pop("message_thread_id", None)
                await bot.send_message(**kwargs)
    except Exception as exc:
        log.warning("creator notify failed: %s", exc)


# ---------------------------------------------------------------------------
# Inline mode: @SegmnBot <amount> <ccy> [activations|@user] [comment]
# ---------------------------------------------------------------------------

_INLINE_NATIVE_CCY = {"TON", "USDT", "USDC", "NOT"}


def _parse_inline_query(text: str):
    """
    Возвращает dict(amount, currency, activations, pin, comment) или None
    при ошибке разбора.

    Форматы:
      <amt> <ccy>
      <amt> <ccy> <activations:int>
      <amt> <ccy> <activations:int> <comment...>
      <amt> <ccy> @username
      <amt> <ccy> @username <comment...>
      <amt> <ccy> <comment...>
    """
    parts = text.strip().split(maxsplit=3)
    if len(parts) < 2:
        return None
    try:
        amount = Decimal(parts[0].replace(",", "."))
    except (InvalidOperation, ValueError):
        return None
    if amount <= 0:
        return None
    ccy = parts[1].upper().replace("₮", "T")
    if not ccy:
        return None

    activations = 1
    pin = None
    comment = None
    if len(parts) >= 3:
        third = parts[2]
        if third.startswith("@") and len(third) > 1:
            pin = third[1:].lower()
            if len(parts) >= 4:
                comment = parts[3].strip() or None
        elif third.isdigit():
            try:
                activations = max(1, int(third))
            except ValueError:
                pass
            if len(parts) >= 4:
                comment = parts[3].strip() or None
        else:
            comment = " ".join(parts[2:]).strip() or None

    return dict(
        amount=amount, currency=ccy, activations=activations,
        pin=pin, comment=comment,
    )


async def _convert_fiat_to_usdt(amount: Decimal, ccy: str):
    """Фиат → USDT по курсу. None если не поддерживаем."""
    ccy = ccy.upper()
    if ccy in {"USDT", "USDC", "USD"}:
        return amount
    if ccy == "TON":
        return None
    try:
        from app.services.fx_service import FxService
        fx = FxService()
        async with SessionLocal() as db:
            uah_per_usd = await fx.latest_uah_per_usd(db) or None
        if ccy == "UAH" and uah_per_usd:
            return (amount / uah_per_usd).quantize(Decimal("0.0001"))
    except Exception:
        pass
    return None


async def build_share_existing_cheque_result(slug: str, bot=None):
    """
    Возвращает InlineQueryResultArticle для уже созданного чека по slug.
    Используется кнопкой «Поделиться чеком» на странице чека: бот
    подставляет инлайн-запрос `share <slug>`, и юзер просто выбирает чат.
    Никакого on-chain создания тут не происходит — чек уже есть.
    """
    async with SessionLocal() as db:
        cheque = await cheque_service.get_cheque_by_slug(db, slug)
    if cheque is None or cheque.status != ChequeStatus.ACTIVE:
        return None

    sym = cheque.currency
    amt = fmt_amount(cheque.amount_per_activation)
    pin = cheque.pinned_username
    comment = cheque.description
    activations = cheque.total_activations
    amt_str = str(amt)
    _disp = display_ticker(sym)  # TON → GRAM (отображение)

    if pin:
        msg_text = t.CHQH_INLINE_PIN.format(amt=amt_str, sym=_disp, pin=pin)
    elif activations > 1:
        msg_text = t.CHQH_INLINE_MULTI.format(amt=amt_str, sym=_disp, acts=activations)
    else:
        msg_text = t.CHQH_INLINE_SINGLE.format(amt=amt_str, sym=_disp)
    if comment:
        msg_text += f"\n\n\U0001f4ac {html.escape(comment)}"

    bot_username = "SegmnBot"
    if bot is not None:
        try:
            me = await bot.me()
            if me and me.username:
                bot_username = me.username
        except Exception:
            pass
    link = f"https://t.me/{bot_username}?start=cheque_{slug}"

    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=t.CHQH_INLINE_BTN_GET.format(amt=amt_str, sym=_disp), url=link,
        ),
    ]])

    # Кастомное медиа чека (фото/GIF) — прикрепляем его в share-сообщение,
    # вместо авто-карточки. Видео/документы оставляем на авто-карточку.
    media_id = getattr(cheque, "media_file_id", None)
    media_type = getattr(cheque, "media_type", None)
    if media_id and media_type in {"photo", "animation"}:
        from aiogram.types import (
            InlineQueryResultCachedPhoto, InlineQueryResultCachedMpeg4Gif,
        )
        common = dict(
            id=f"share_{slug}"[:60],
            caption=msg_text, parse_mode="HTML", reply_markup=kb,
        )
        if media_type == "photo":
            return InlineQueryResultCachedPhoto(photo_file_id=media_id, **common)
        return InlineQueryResultCachedMpeg4Gif(mpeg4_file_id=media_id, **common)

    # Картинка-превью.
    image_url = None
    try:
        from app.bot.cards import get_received_card_image_url
        # Берём base_ccy создателя чека, чтобы подпись была в его валюте.
        _creator_base_ccy = "USD"
        try:
            from app.db.models import User as _User
            from sqlalchemy import select as _sel
            async with SessionLocal() as _db2:
                _creator = (
                    await _db2.execute(
                        _sel(_User).where(_User.id == cheque.creator_user_id).limit(1)
                    )
                ).scalar_one_or_none()
            if _creator and _creator.base_currency:
                _creator_base_ccy = _creator.base_currency.value
        except Exception:
            pass
        _sub = await _compute_card_subtitle(
            cheque.amount_per_activation, sym, base_ccy=_creator_base_ccy,
        )
        image_url = await get_received_card_image_url(
            amount=cheque.amount_per_activation, currency=sym, base_label=_sub,
        )
    except Exception:
        image_url = None

    if image_url:
        content = InputTextMessageContent(
            message_text=msg_text, parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(
                url=image_url, prefer_large_media=True, show_above_text=True,
            ),
        )
    else:
        content = InputTextMessageContent(
            message_text=msg_text, parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    # Thumbnail — send-иконка, как у создания чека.
    thumb_url = None
    try:
        from app.bot.cards import get_inline_icon_url
        thumb_url = await get_inline_icon_url("send")
    except Exception:
        thumb_url = None

    article_kwargs = dict(
        id=f"share_{slug}"[:60],
        title=t.CHQH_SHARE_TITLE.format(amt=amt_str, sym=_disp),
        description=(
            t.CHQH_SHARE_DESC.format(amt=amt_str, sym=_disp) + (f" × {activations}" if activations > 1 else "")
        ),
        input_message_content=content,
        reply_markup=kb,
    )
    if thumb_url:
        article_kwargs["thumbnail_url"] = thumb_url
        article_kwargs["thumbnail_width"] = 256
        article_kwargs["thumbnail_height"] = 256
    return InlineQueryResultArticle(**article_kwargs)


# account_id → (coins, ts). Короткий TTL: между нажатиями клавиш баланс
# не меняется, а инлайн-запрос прилетает на каждый символ.
_INLINE_BAL_CACHE: dict[int, tuple[list, float]] = {}
_INLINE_BAL_TTL = 15.0


def prune_caches() -> None:
    """Чистка in-memory кэшей чеков (зовётся планировщиком)."""
    import time as _t
    now = _t.time()
    for k in list(_INLINE_BAL_CACHE.keys()):
        ent = _INLINE_BAL_CACHE.get(k)
        if not ent or now - ent[1] > _INLINE_BAL_TTL * 10:
            _INLINE_BAL_CACHE.pop(k, None)


async def _has_sufficient_balance_for_cheque(
    *, uid: int, ccy: str, amount: Decimal, activations: int,
) -> bool:
    """True если на primary-кошельке юзера хватает `amount * activations`
    выбранной валюты + минимальный gas-резерв в TON для перевода в treasury.
    При отсутствии primary / пустом кошельке — False.
    """
    from app.bot.handlers.profile import _fetch_wallet_coins, _current_wallet_idx
    async with SessionLocal() as _db:
        _user = await _ledger.ensure_user(_db, uid, None)
        _accs = await _ledger.get_active_accounts_by_type(
            _db, _user.id, AccountType.TON_WALLET,
        )
    if not _accs:
        return False
    primary = next((a for a in _accs if a.is_favorite), None) or _accs[
        max(0, min(_current_wallet_idx.get(uid, 0), len(_accs) - 1))
    ]
    # Инлайн-запрос летит на КАЖДОЕ нажатие клавиши; тянуть кошелёк из TonAPI
    # синхронно — главный тормоз. Поэтому НЕ блокируем ответ: если баланс в
    # свежем кэше — проверяем по нему; если нет — оптимистично показываем
    # подсказку и греем кэш фоном (реальную нехватку поймает фондирование).
    import time as _t
    _now = _t.time()
    _ce = _INLINE_BAL_CACHE.get(primary.id)
    if not (_ce and _now - _ce[1] < _INLINE_BAL_TTL):
        import asyncio as _aio

        async def _warm_bal(acc) -> None:
            try:
                c, _ = await _fetch_wallet_coins(acc)
                _INLINE_BAL_CACHE[acc.id] = (c, _t.time())
            except Exception:
                pass

        # Кэш холодный. Ждём прогрев чуть-чуть (инлайн-ответ Telegram терпит
        # пару секунд): иначе юзер набирает сумму, останавливается — новых
        # инлайн-запросов нет, и оффер не появляется никогда. Не дождались —
        # оффер не показываем, кэш догреется к следующему нажатию.
        _task = _aio.create_task(_warm_bal(primary))
        try:
            await _aio.wait_for(_aio.shield(_task), timeout=2.0)
        except Exception:
            return False
        _ce = _INLINE_BAL_CACHE.get(primary.id)
        if not _ce:
            return False
    coins = _ce[0]
    sym = ccy.upper()
    needed = amount * Decimal(activations)
    coin = next((c for c in coins if (c.get("symbol") or "").upper() == sym), None)
    if coin is None:
        return False
    have = coin.get("amount") or Decimal("0")
    if sym == "TON":
        # TON: нужна сумма + газ (спонсор нативный TON не докидывает).
        return have >= needed + cheque_service.TON_FUND_GAS
    # Жетон: нужна полная сумма. Газ на перевод жетона докидывает спонсор
    # (send_service: `is_jetton and allow_sponsor`, чеки идут с allow_sponsor),
    # поэтому свой TON юзеру нужен только если пул спонсоров не настроен.
    if have < needed:
        return False
    try:
        from app.services.send_service import _sponsor_pool
        if _sponsor_pool():
            return True
    except Exception:
        pass
    ton_coin = next((c for c in coins if (c.get("symbol") or "").upper() == "TON"), None)
    ton_have = (ton_coin or {}).get("amount") or Decimal("0")
    return ton_have >= Decimal("0.05")


async def build_cheque_inline_result(text: str, *, uid: int | None = None):
    """
    Парсит инлайн-текст и возвращает InlineQueryResultArticle для
    создания чека, либо None если запрос не валидный. Вызывается из
    единого inline_query handler'а в transactions.py — там же лежит
    конвертер и share-профиль, поэтому одно место отдаёт все результаты
    сразу (Telegram показывает их списком в plate).

    Если передан `uid` — дополнительно проверяем баланс primary-кошелька:
    при нехватке валюты подсказку НЕ показываем (юзер не видит чек,
    который заведомо не создастся on-chain).
    """
    parsed = _parse_inline_query(text)
    if not parsed:
        return None

    amount = parsed["amount"]; ccy = parsed["currency"]
    pin = parsed["pin"]; activations = parsed["activations"]

    if ccy not in _INLINE_NATIVE_CCY and ccy != "TON":
        converted = await _convert_fiat_to_usdt(amount, ccy)
        if converted is None:
            return None
        amount = converted
        ccy = "USDT"

    # Pre-flight balance check. Скрываем подсказку, если у юзера
    # нет столько валюты на основном кошельке (или нет TON на gas).
    if uid is not None:
        try:
            if not await _has_sufficient_balance_for_cheque(
                uid=uid, ccy=ccy, amount=amount, activations=activations,
            ):
                return None
        except Exception:
            # При сбое проверки (tonapi 429 / timeout) — НЕ режем UX,
            # лучше показать suggestion и упасть на этапе создания, чем
            # съесть валидный запрос из-за временного флапа сети.
            pass

    _disp = display_ticker(ccy)  # TON → GRAM (отображение)
    title = t.CHQH_OFFER_TITLE.format(amt=fmt_amount(amount), sym=_disp)
    if pin:
        title += f" · @{pin}"
    elif activations > 1:
        title += t.CHQH_OFFER_ACTS_SUFFIX.format(acts=activations)
    if pin:
        desc = t.CHQH_OFFER_DESC_PIN.format(amt=fmt_amount(amount), sym=_disp, pin=pin)
    elif activations > 1:
        desc = t.CHQH_OFFER_DESC_MULTI.format(amt=fmt_amount(amount), sym=_disp, acts=activations)
    else:
        desc = t.CHQH_OFFER_DESC_SINGLE.format(amt=fmt_amount(amount), sym=_disp)
    if parsed["comment"]:
        desc += " · " + parsed["comment"][:60]

    placeholder = t.CHQH_CREATING_PLACEHOLDER.format(amt=fmt_amount(amount), sym=_disp)
    # Иконка plate — общая «send» для всех чеков (а не уникальная карточка
    # с суммой), как и у конвертера/профиля.
    thumb_url = None
    try:
        from app.bot.cards import get_inline_icon_url
        thumb_url = await get_inline_icon_url("send")
    except Exception:
        thumb_url = None

    # КРИТИЧЕСКИ ВАЖНО: к placeholder'у нужен reply_markup, иначе
    # Telegram не присылает chosen_inline_result.inline_message_id и
    # edit_message_text не сможет заменить плашку на финальное соо.
    placeholder_kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=t.CHEQUES_CREATING_TOAST,
            callback_data="cheque:noop",
        ),
    ]])
    article_kwargs = dict(
        id=f"cq_{ccy}_{amount}_{activations}_{pin or ''}"[:60],
        title=title,
        description=desc,
        input_message_content=InputTextMessageContent(
            message_text=placeholder, parse_mode="HTML",
        ),
        reply_markup=placeholder_kb,
    )
    if thumb_url:
        article_kwargs["thumbnail_url"] = thumb_url
        article_kwargs["thumbnail_width"] = 320
        article_kwargs["thumbnail_height"] = 200
    return InlineQueryResultArticle(**article_kwargs)


@router.chosen_inline_result(F.result_id.startswith("cq_"))
async def cheque_chosen_inline(chosen: ChosenInlineResult, bot: Bot) -> None:
    """Юзер выбрал inline cheque-result → создаём чек on-chain и
    editим placeholder на реальное сообщение с кнопкой 'Получить'.

    Декоратор фильтрует по `cq_` префиксу — остальные result_id
    (`conv_*` для конвертера, share/share_*) идут в свои хендлеры.
    """
    if not chosen.inline_message_id:
        log.warning("chosen_inline: inline_message_id missing")
        return
    # Только наш cheque-create путь должен идти дальше. Всё остальное
    # (конвертер/share profile/share existing cheque) — уже самодостаточные
    # inline-сообщения, follow-up не нужен.
    if not (chosen.result_id or "").startswith("cq_"):
        return
    parsed = _parse_inline_query(chosen.query or "")
    if not parsed:
        return
    amount = parsed["amount"]; ccy = parsed["currency"]
    activations = parsed["activations"]; pin = parsed["pin"]
    comment = parsed["comment"]

    if ccy not in _INLINE_NATIVE_CCY and ccy != "TON":
        converted = await _convert_fiat_to_usdt(amount, ccy)
        if converted is None:
            try:
                await bot.edit_message_text(
                    inline_message_id=chosen.inline_message_id,
                    text=t.CHQH_CCY_UNSUPPORTED.format(ccy=ccy),
                )
            except Exception:
                pass
            return
        amount = converted
        ccy = "USDT"

    uid = chosen.from_user.id
    uname = chosen.from_user.username

    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        from sqlalchemy import select as _select
        from app.db.models import Account as _Account
        primary = (
            await db.execute(
                _select(_Account).where(
                    _Account.user_id == user.id,
                    _Account.account_type == AccountType.TON_WALLET,
                    _Account.is_active.is_(True),
                    _Account.is_favorite.is_(True),
                ).limit(1)
            )
        ).scalar_one_or_none()
        if primary is None:
            primary = (
                await db.execute(
                    _select(_Account).where(
                        _Account.user_id == user.id,
                        _Account.account_type == AccountType.TON_WALLET,
                        _Account.is_active.is_(True),
                    ).order_by(_Account.id.asc()).limit(1)
                )
            ).scalar_one_or_none()
        if primary is None or not primary.encrypted_secret:
            try:
                await bot.edit_message_text(
                    inline_message_id=chosen.inline_message_id,
                    text=t.CHQH_NO_PRIMARY,
                )
            except Exception:
                pass
            return
        try:
            cipher = _get_cipher()
            seed = cipher.decrypt(primary.encrypted_secret)
        except Exception:
            try:
                await bot.edit_message_text(
                    inline_message_id=chosen.inline_message_id,
                    text=t.CHQH_SEED_DECRYPT,
                )
            except Exception:
                pass
            return

        # Баланс проверяется единым гейтом внутри create_cheque_record.
        try:
            cheque, _fund_params = await cheque_service.create_cheque_record(
                db, user=user, source_account=primary, source_seed=seed,
                currency=ccy, amount_per_activation=amount,
                total_activations=activations,
                creator_topic_id=getattr(primary, "topic_id", None),
            )
            _cheque_id = cheque.id
            _creator_topic = getattr(primary, "topic_id", None)
            if pin:
                cheque.pinned_username = pin
            if comment:
                cheque.description = comment[:cheque_service.MAX_DESCRIPTION_LEN]
            # Запоминаем inline_message_id чтобы после активации edit'нуть
            # кнопку «Получить …» → «✅ Получено: …».
            if chosen.inline_message_id:
                cheque.inline_message_id = chosen.inline_message_id
            await db.commit()
        except cheque_service.ChequeError as exc:
            log.warning("inline cheque create failed: %r", exc)
            try:
                await bot.edit_message_text(
                    inline_message_id=chosen.inline_message_id,
                    text=f"❌ {exc}",
                )
            except Exception:
                pass
            return
        except Exception as exc:
            log.exception("inline cheque create unexpected: %r", exc)
            try:
                await bot.edit_message_text(
                    inline_message_id=chosen.inline_message_id,
                    text=f"❌ {exc!r}"[:200],
                )
            except Exception:
                pass
            return

    me = await bot.me()
    link = f"https://t.me/{me.username}?start=cheque_{cheque.slug}"
    amt_str = str(fmt_amount(amount))
    _disp = display_ticker(ccy)  # TON → GRAM (отображение)
    if pin:
        msg_text = t.CHQH_INLINE_PIN.format(amt=amt_str, sym=_disp, pin=pin)
    elif activations > 1:
        msg_text = t.CHQH_INLINE_MULTI.format(amt=amt_str, sym=_disp, acts=activations)
    else:
        msg_text = t.CHQH_INLINE_SINGLE.format(amt=amt_str, sym=_disp)
    if comment:
        msg_text += f"\n\n\U0001f4ac {html.escape(comment)}"

    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t.CHQH_INLINE_BTN_GET.format(amt=amt_str, sym=_disp), url=link),
    ]])

    # Мгновенно заменяем плашку «⏳ Создаём…» готовым чеком БЕЗ превью — ни
    # цену (ton_price), ни картинку не ждём. Превью дорисовываем фоном.
    try:
        await bot.edit_message_text(
            inline_message_id=chosen.inline_message_id,
            text=msg_text, reply_markup=kb, parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except Exception as exc:
        log.warning("inline cheque edit failed: %r", exc)

    # Фондирование creator→treasury — фоном (при провале отмена + DM создателю).
    _start_bg_cheque_funding(
        bot=bot, chat_id=uid, topic_id=_creator_topic,
        fund_params=_fund_params, cheque_id=_cheque_id,
    )

    # Картинка-превью — целиком фоном (subtitle+render+upload), затем edit.
    _base = (user.base_currency.value if user.base_currency else "USD")

    async def _fill_inline_card() -> None:
        try:
            from aiogram.types import LinkPreviewOptions
            from app.bot.cards import get_received_card_image_url
            _sub = await _compute_card_subtitle(amount, ccy, base_ccy=_base)
            url = await get_received_card_image_url(
                amount=amount, currency=ccy, base_label=_sub,
            )
            if url:
                await bot.edit_message_text(
                    inline_message_id=chosen.inline_message_id,
                    text=msg_text, reply_markup=kb, parse_mode="HTML",
                    link_preview_options=LinkPreviewOptions(
                        url=url, prefer_large_media=True, show_above_text=True,
                    ),
                )
        except Exception as exc:
            log.warning("inline cheque card bg-fill failed: %r", exc)

    import asyncio as _aio
    _aio.create_task(_fill_inline_card())
